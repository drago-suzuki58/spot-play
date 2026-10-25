#!/usr/bin/env python3
"""spot-play Runner。

SlotをS3から復元してゲームを起動し、停止時にstateをS3へ保存してインスタンスを終了する。
AL2023標準のPython 3.9で動くよう、標準ライブラリとAWS CLIだけを使う。
"""

from __future__ import annotations

import argparse
import fcntl
import json
import logging
import math
import os
import pwd
import shutil
import signal
import subprocess
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import IO

from runtime_report import Reporter, SystemStats, now_iso, wall_time
from slot_contract import SlotError, load_slot_json
from traffic import TrafficCounters

CONF_FILE = Path("/etc/spot-play/runner.env")
CACHE_ROOT = Path("/var/lib/spot-play")
WORK_ROOT = Path("/srv/spot-play")
RUN_DIR = Path("/run/spot-play")
STOP_LOCK = RUN_DIR / "stop.lock"  # 停止処理の多重実行を防ぐ
STATE_LOCK = RUN_DIR / "state.lock"  # checkpointとfinalの書き込みを排他する
READY_FLAG = RUN_DIR / "ready"  # 起動が完了した
STOPPING_FLAG = (
    RUN_DIR / "stopping"
)  # 停止処理を始めた（以後idle判定とcheckpointをしない）。中身は停止理由
STOP_RESULT = RUN_DIR / "stop-result"  # stop.shの結果。再試行時に引き継ぐ
RUNTIME_FILE = RUN_DIR / "runtime.json"  # 報告の書き込み元

GAME_USER = "spotplay"
EVENT_SOURCE = "spot-play.runner"
REQUIRED_SCRIPTS = ("restore.sh", "start.sh", "stop.sh", "archive.sh")
CLI_STOP_REASONS = ("user", "idle", "max_uptime", "spot_interruption")
MONITOR_INTERVAL_SECONDS = 5
PLAYERS_INTERVAL_SECONDS = 30
PLAYERS_TIMEOUT_SECONDS = 20
STOP_TIMEOUT_SECONDS = 600
CHECKPOINT_TIMEOUT_SECONDS = 600
SPOT_DEADLINE_SECONDS = 100  # 中断通知から保存を諦めるまで
SPOT_STOP_TIMEOUT_SECONDS = 30
SAVE_FAILED_GRACE_SECONDS = 3600  # 保存失敗後、max_hoursを超えて人間の判断を待つ時間
UPLOAD_ATTEMPTS = 3
RUNTIME_INTERVAL_SECONDS = 60
RUNTIME_PUT_TIMEOUT_SECONDS = 30
# RunnerProgressイベントを送る起動の段階（readyはRunnerReadyで知らせる）
PROGRESS_PHASES = ("preparing", "setup", "restoring", "starting")
SCRIPT_PATH = "/usr/local/bin:/usr/bin:/bin:/usr/local/sbin:/usr/sbin:/sbin"

log = logging.getLogger("spot-play-runner")


class StartError(RuntimeError):
    """restore/startが失敗した。"""


def parse_env(text: str) -> dict[str, str]:
    """KEY=VALUE形式を辞書にする。シェルとしては評価しない。"""
    values = {}
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        key, sep, value = line.partition("=")
        if not sep or not key.strip():
            raise ValueError(f"invalid line: {line!r}")
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
            value = value[1:-1]
        values[key.strip()] = value
    return values


class Monitor:
    """監視ループの判定。時刻（秒）と観測値を受け取り、次にすべきことを返す。"""

    def __init__(self, lifecycle: dict, started: float) -> None:
        self.idle_seconds = lifecycle["idle_minutes"] * 60
        self.max_seconds = lifecycle["max_hours"] * 3600
        self.checkpoint_seconds = lifecycle["checkpoint_minutes"] * 60
        self.started = started
        self.last_checkpoint = started
        self.idle_since: float | None = None

    def observe_players(self, now: float, count: int | None) -> None:
        # 人数が不明なときはアイドルとみなさない
        if count == 0:
            if self.idle_since is None:
                self.idle_since = now
        else:
            self.idle_since = None

    def schedule(self) -> dict[str, float | None]:
        """表示用の予定（time.monotonic基準）。無人でなければ idle_stop_at はNone。"""
        return {
            "idle_since": self.idle_since,
            "idle_stop_at": None
            if self.idle_since is None
            else self.idle_since + self.idle_seconds,
            "max_uptime_at": self.started + self.max_seconds,
            "next_checkpoint_at": self.last_checkpoint + self.checkpoint_seconds,
        }

    def next_action(self, now: float, stopping: bool) -> str | None:
        """ "shutdown" / "max_uptime" / "idle" / "checkpoint" / None を返す。"""
        uptime = now - self.started
        if uptime >= self.max_seconds + SAVE_FAILED_GRACE_SECONDS:
            return "shutdown"
        if stopping:
            return None
        if uptime >= self.max_seconds:
            return "max_uptime"
        if self.idle_since is not None and now - self.idle_since >= self.idle_seconds:
            return "idle"
        if now - self.last_checkpoint >= self.checkpoint_seconds:
            self.last_checkpoint = now
            return "checkpoint"
        return None


def imds(path: str) -> str:
    token_request = urllib.request.Request(
        "http://169.254.169.254/latest/api/token",
        method="PUT",
        headers={"X-aws-ec2-metadata-token-ttl-seconds": "60"},
    )
    with urllib.request.urlopen(token_request, timeout=5) as response:
        token = response.read().decode()
    request = urllib.request.Request(
        f"http://169.254.169.254/latest/meta-data/{path}",
        headers={"X-aws-ec2-metadata-token": token},
    )
    with urllib.request.urlopen(request, timeout=5) as response:
        return response.read().decode()


def aws(*args: str, timeout: float | None = None) -> str:
    result = subprocess.run(
        ["aws", *args], check=True, stdout=subprocess.PIPE, text=True, timeout=timeout
    )
    return result.stdout


def mem_mb() -> int:
    for line in Path("/proc/meminfo").read_text().splitlines():
        if line.startswith("MemTotal:"):
            return int(line.split()[1]) // 1024
    raise RuntimeError("MemTotal not found")


def arch() -> str:
    machine = os.uname().machine
    return {"aarch64": "arm64"}.get(machine, machine)


def remaining(deadline: float | None) -> float | None:
    return None if deadline is None else max(deadline - time.monotonic(), 0)


def try_lock(path: Path, wait_until: float | None = None) -> IO | None:
    """排他ロックを取る。wait_untilまで（Noneなら待たずに）取れなければNone。"""
    RUN_DIR.mkdir(parents=True, exist_ok=True)
    lock = open(path, "w")  # noqa: SIM115  呼び出し側が保持・解放する
    while True:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return lock
        except BlockingIOError:
            if wait_until is None or time.monotonic() >= wait_until:
                lock.close()
                return None
            time.sleep(1)


def shutdown() -> None:
    log.info("shutting down")
    subprocess.run(["shutdown", "-h", "now"], check=True)


class Runner:
    def __init__(self) -> None:
        conf = parse_env(CONF_FILE.read_text())
        self.bucket = conf["SP_BUCKET"]
        self.slot = conf["SP_SLOT"]
        os.environ.setdefault("AWS_DEFAULT_REGION", conf["AWS_DEFAULT_REGION"])
        self.instance_id = imds("instance-id")
        self.cache_dir = CACHE_ROOT / self.slot
        self.scripts_dir = self.cache_dir / "scripts"
        self.out_dir = self.cache_dir / "out"
        self.work_dir = WORK_ROOT / self.slot
        self._stop_lock: IO | None = None
        # 稼働状況の報告。daemon（run）だけが送り、stopコマンドのプロセスでは送らない
        self.reporter: Reporter | None = None
        self.system = SystemStats()
        self.runtime: dict = {"slot": self.slot, "instance_id": self.instance_id}
        self.players: int | None = None
        self.players_at: str | None = None
        self.last_checkpoint_at: str | None = None
        self.last_checkpoint_ok: bool | None = None

    @property
    def state_key(self) -> str:
        return f"slots/{self.slot}/state.tar.zst"

    def slot_config(self) -> dict:
        return load_slot_json((self.cache_dir / "slot.json").read_text())

    # --- 起動 ---

    def run(self) -> None:
        """daemon本体。起動に失敗した場合は保存せずに終了する。"""
        for flag in (READY_FLAG, STOPPING_FLAG, STOP_RESULT):
            flag.unlink(missing_ok=True)
        self.reporter = Reporter(self.put_runtime)
        self.reporter.start()
        try:
            self.enter_phase("preparing")
            self.prepare()
            config = self.slot_config()
            traffic = TrafficCounters(config["ports"])
            traffic.setup()
            self.start(config["lifecycle"]["start_timeout_minutes"] * 60)
        except Exception as e:
            log.exception("start failed")
            self.report(phase="start_failed", error=str(e))
            self.stop("start_failed", message=str(e))
            return

        RUN_DIR.mkdir(parents=True, exist_ok=True)
        READY_FLAG.touch()
        self.report(phase="running", phase_started_at=now_iso())
        self.put_event("RunnerReady")
        self.monitor(config, traffic)

    def prepare(self) -> None:
        """Slotの設定・スクリプト・base・stateを取得する。"""
        shutil.rmtree(self.cache_dir, ignore_errors=True)
        self.cache_dir.mkdir(parents=True)
        aws(
            "s3", "cp", "--recursive", "--only-show-errors", "--exclude", "lock",
            f"s3://{self.bucket}/slots/{self.slot}/", str(self.cache_dir),
        )  # fmt: skip
        self.slot_config()
        missing = [s for s in REQUIRED_SCRIPTS if not (self.scripts_dir / s).is_file()]
        if missing:
            raise SlotError(f"missing scripts: {missing}")

        for path in (self.work_dir, self.out_dir):
            path.mkdir(parents=True, exist_ok=True)
            shutil.chown(path, GAME_USER, GAME_USER)

    def start(self, timeout: float) -> None:
        deadline = time.monotonic() + timeout
        self.enter_phase("setup")
        if self.run_script("setup.sh", as_root=True) not in (None, 0):
            raise StartError("setup.sh failed")

        files = {}
        for key, name in (("SP_BASE_FILE", "base.tar.zst"), ("SP_STATE_FILE", "state.tar.zst")):
            path = self.cache_dir / name
            if path.is_file():
                files[key] = str(path)

        self.enter_phase("restoring")
        if self.run_script("restore.sh", extra_env=files, timeout=remaining(deadline)) != 0:
            raise StartError("restore.sh failed")
        for path in files.values():
            os.unlink(path)  # 展開後は不要

        self.enter_phase("starting")
        if self.run_script("start.sh", timeout=remaining(deadline)) != 0:
            raise StartError("start.sh failed")

    # --- 監視 ---

    def monitor(self, config: dict, traffic: TrafficCounters) -> None:
        # このプロセスが終了するとsystemdがゲームごと止めてしまうため、戻らない
        monitor = Monitor(config["lifecycle"], time.monotonic())
        has_checkpoint = (self.scripts_dir / "checkpoint.sh").is_file()
        next_players = 0.0
        next_report = 0.0
        checkpoint_thread: threading.Thread | None = None
        while True:
            try:
                now = time.monotonic()
                stopping = STOPPING_FLAG.exists()
                if not stopping and self.spot_interruption_scheduled():
                    log.warning("spot interruption notice received")
                    self.stop("spot_interruption", deadline=now + SPOT_DEADLINE_SECONDS)
                    continue

                if not stopping and now >= next_players:
                    next_players = now + PLAYERS_INTERVAL_SECONDS
                    try:
                        traffic.sample()
                    except Exception:
                        log.exception("failed to sample traffic")
                    self.players = self.count_players()
                    self.players_at = now_iso()
                    monitor.observe_players(now, self.players)

                # 別プロセスのstopコマンドが停止を始めたら、すぐに知らせる
                newly_stopping = stopping and self.runtime.get("phase") != "stopping"
                if now >= next_report or newly_stopping:
                    next_report = now + RUNTIME_INTERVAL_SECONDS
                    self.report_status(monitor, now, stopping, has_checkpoint)

                action = monitor.next_action(now, stopping)
                if action == "shutdown":
                    log.error("save did not complete by max_hours + grace; shutting down")
                    self.put_event("RunnerError", message="shutdown without saving")
                    shutdown()
                elif action == "checkpoint":
                    if checkpoint_thread is None or not checkpoint_thread.is_alive():
                        checkpoint_thread = threading.Thread(target=self.checkpoint, daemon=True)
                        checkpoint_thread.start()
                elif action is not None:
                    self.stop(action)
            except Exception:
                log.exception("monitor error")
            time.sleep(MONITOR_INTERVAL_SECONDS)

    def report_status(
        self, monitor: Monitor, now: float, stopping: bool, has_checkpoint: bool
    ) -> None:
        wall = time.time()
        schedule = {k: wall_time(v, now, wall) for k, v in monitor.schedule().items()}
        if not has_checkpoint:
            schedule["next_checkpoint_at"] = None
        fields = {
            **schedule,
            "players": self.players,
            "players_updated_at": self.players_at,
            "last_checkpoint_at": self.last_checkpoint_at,
            "last_checkpoint_ok": self.last_checkpoint_ok,
        }
        if stopping and self.runtime.get("phase") != "stopping":
            reason = STOPPING_FLAG.read_text().strip() if STOPPING_FLAG.exists() else ""
            fields.update(phase="stopping", phase_started_at=now_iso(), stop_reason=reason or None)
        self.report(**fields)

    def spot_interruption_scheduled(self) -> bool:
        try:
            imds("spot/instance-action")
            return True
        except urllib.error.HTTPError as e:
            if e.code != 404:
                log.warning("failed to check spot interruption: %s", e)
            return False
        except OSError as e:
            log.warning("failed to check spot interruption: %s", e)
            return False

    def count_players(self) -> int | None:
        """players.shの人数。スクリプトがない・失敗した・解釈できない場合はNone。"""
        proc = self._spawn("players.sh", stdout=subprocess.PIPE)
        if proc is None:
            return None
        try:
            out, _ = proc.communicate(timeout=PLAYERS_TIMEOUT_SECONDS)
        except subprocess.TimeoutExpired:
            os.killpg(proc.pid, signal.SIGKILL)
            proc.wait()
            log.warning("players.sh timed out")
            return None
        if proc.returncode != 0:
            return None
        try:
            return int(out.strip())
        except ValueError:
            log.warning("players.sh printed non-integer: %r", out)
            return None

    def checkpoint(self) -> None:
        """稼働中のstateを保存する。停止処理と重なる場合は何もしない。"""
        if not (self.scripts_dir / "checkpoint.sh").is_file():
            return
        state_lock = try_lock(STATE_LOCK)
        if state_lock is None:
            return
        archive = self.out_dir / "checkpoint.tar.zst"
        try:
            if STOPPING_FLAG.exists():
                return
            archive.unlink(missing_ok=True)
            rc = self.run_script(
                "checkpoint.sh", [str(archive)], timeout=CHECKPOINT_TIMEOUT_SECONDS
            )
            if rc != 0 or not archive.is_file():
                self.checkpoint_done(ok=False)
                self.put_event("CheckpointFailed", message=f"checkpoint.sh failed (exit {rc})")
                return
            metadata = {
                "kind": "checkpoint",
                "clean": "false",
                "reason": "checkpoint",
                "instance-id": self.instance_id,
            }
            version_id = self.upload_state(archive, metadata)
            self.checkpoint_done(ok=version_id is not None)
            if version_id is None:
                self.put_event("CheckpointFailed", message="upload failed")
            else:
                self.put_event("CheckpointSaved", reason="checkpoint", version_id=version_id)
        finally:
            archive.unlink(missing_ok=True)
            state_lock.close()

    def checkpoint_done(self, ok: bool) -> None:
        # 監視ループの報告に載せる（checkpointは別スレッドで動く）
        self.last_checkpoint_at = now_iso()
        self.last_checkpoint_ok = ok

    # --- 停止 ---

    def stop(
        self,
        reason: str,
        force: bool = False,
        message: str | None = None,
        deadline: float | None = None,
    ) -> bool:
        """停止経路。多重に呼ばれても同時に処理するのは1つだけ。

        保存に失敗した場合はshutdownせずFalseを返す（再実行できる）。
        deadline（time.monotonic基準）を過ぎたら保存を諦めてshutdownする。
        """
        lock = try_lock(STOP_LOCK)
        if lock is None:
            log.info("stop already in progress")
            return True
        self._stop_lock = lock
        RUN_DIR.mkdir(parents=True, exist_ok=True)
        STOPPING_FLAG.write_text(reason)
        self.report(phase="stopping", phase_started_at=now_iso(), stop_reason=reason)

        log.info("stopping: reason=%s force=%s", reason, force)
        if reason == "start_failed":
            self.put_event("RunnerError", reason=reason, message=message)
        self.put_event("RunnerStopping", reason=reason)

        if force:
            log.warning("force stop: skip saving")
        elif not READY_FLAG.exists():
            # 起動途中の状態でstateを上書きしない
            log.warning("runner is not ready: skip saving")
        elif not self.save_final(reason, deadline) and deadline is None:
            self._stop_lock = None
            lock.close()
            return False

        shutdown()
        return True

    def save_final(self, reason: str, deadline: float | None) -> bool:
        # 進行中のcheckpointが終わるのを待つ
        state_lock = try_lock(STATE_LOCK, wait_until=math.inf if deadline is None else deadline)
        if state_lock is None:
            self.put_event("SaveFailed", reason=reason, message="checkpoint did not finish in time")
            return False
        try:
            if STOP_RESULT.exists():
                clean = STOP_RESULT.read_text() == "clean"
                log.info("reuse previous stop.sh result: clean=%s", clean)
            else:
                timeout = STOP_TIMEOUT_SECONDS
                if deadline is not None:
                    timeout = min(SPOT_STOP_TIMEOUT_SECONDS, remaining(deadline))
                clean = self.run_script("stop.sh", timeout=timeout) == 0
                STOP_RESULT.write_text("clean" if clean else "unclean")

            archive = self.out_dir / "state.tar.zst"
            archive.unlink(missing_ok=True)
            rc = self.run_script("archive.sh", [str(archive)], timeout=remaining(deadline))
            if rc != 0 or not archive.is_file():
                self.put_event(
                    "SaveFailed", reason=reason, message=f"archive.sh failed (exit {rc})"
                )
                return False

            metadata = {
                "kind": "final",
                "clean": "true" if clean else "false",
                "reason": reason,
                "instance-id": self.instance_id,
            }
            version_id = self.upload_state(archive, metadata, deadline)
            if version_id is None:
                self.put_event("SaveFailed", reason=reason, message="upload failed")
                return False

            self.put_event("StateSaved", reason=reason, version_id=version_id)
            return True
        finally:
            state_lock.close()

    def upload_state(
        self, path: Path, metadata: dict[str, str], deadline: float | None = None
    ) -> str | None:
        """stateをアップロードし、書き込みを確認できたらVersionIdを返す。

        途中で打ち切った場合も、既存のオブジェクトは置き換わらない。
        """
        url = f"s3://{self.bucket}/{self.state_key}"
        meta_arg = ",".join(f"{k}={v}" for k, v in metadata.items())
        for attempt in range(1, UPLOAD_ATTEMPTS + 1):
            try:
                aws(
                    "s3", "cp", "--only-show-errors", "--metadata", meta_arg, str(path), url,
                    timeout=remaining(deadline),
                )  # fmt: skip
                head_args = [
                    "s3api",
                    "head-object",
                    "--bucket",
                    self.bucket,
                    "--key",
                    self.state_key,
                ]
                head = json.loads(aws(*head_args, timeout=remaining(deadline)))
                if head.get("Metadata", {}).get("instance-id") == self.instance_id:
                    log.info(
                        "state saved: kind=%s version_id=%s", metadata["kind"], head["VersionId"]
                    )
                    return head["VersionId"]
                log.error("uploaded state has unexpected metadata: %s", head.get("Metadata"))
            except subprocess.TimeoutExpired:
                log.error("upload timed out at the deadline")
                return None
            except subprocess.CalledProcessError as e:
                log.error("upload attempt %d failed: %s", attempt, e)
            left = remaining(deadline)
            if attempt < UPLOAD_ATTEMPTS and left != 0:
                time.sleep(5 * attempt if left is None else min(5 * attempt, left))
        return None

    # --- 共通 ---

    def script_env(self, as_root: bool) -> dict[str, str]:
        home = "/root" if as_root else pwd.getpwnam(GAME_USER).pw_dir
        env = {"PATH": SCRIPT_PATH, "LANG": "C.UTF-8", "HOME": home}
        slot_env = self.cache_dir / "slot.env"
        if slot_env.is_file():
            env.update(parse_env(slot_env.read_text()))
        env.update(
            SP_SLOT=self.slot,
            SP_WORK_DIR=str(self.work_dir),
            SP_MEM_MB=str(mem_mb()),
            SP_ARCH=arch(),
        )
        return env

    def _spawn(
        self,
        name: str,
        args: list[str] | None = None,
        extra_env: dict[str, str] | None = None,
        as_root: bool = False,
        stdout: int | None = None,
    ) -> subprocess.Popen | None:
        path = self.scripts_dir / name
        if not path.is_file():
            return None
        env = self.script_env(as_root)
        env.update(extra_env or {})
        user = {} if as_root else {"user": GAME_USER, "group": GAME_USER, "extra_groups": []}
        return subprocess.Popen(
            ["/bin/bash", str(path), *(args or [])],
            cwd=self.work_dir,
            env=env,
            stdout=stdout,
            text=True,
            start_new_session=True,
            **user,
        )

    def run_script(
        self,
        name: str,
        args: list[str] | None = None,
        extra_env: dict[str, str] | None = None,
        as_root: bool = False,
        timeout: float | None = None,
    ) -> int | None:
        """Slotスクリプトを実行して終了コードを返す。スクリプトがなければNone、タイムアウトは124。"""
        proc = self._spawn(name, args, extra_env, as_root)
        if proc is None:
            return None
        log.info("running %s", name)
        try:
            rc = proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            log.error("%s timed out", name)
            os.killpg(proc.pid, signal.SIGKILL)
            proc.wait()
            return 124
        log.info("%s exited with %d", name, rc)
        return rc

    def report(self, **fields: object) -> None:
        """稼働状況を更新して送る（書き込みは別スレッド）。stopコマンドのプロセスでは何もしない。"""
        if self.reporter is None:
            return
        self.runtime.update(fields)
        self.runtime["updated_at"] = now_iso()
        try:
            self.runtime["system"] = self.system.sample()
        except Exception:
            log.exception("failed to sample system stats")
        self.reporter.submit(self.runtime)

    def enter_phase(self, phase: str) -> None:
        self.report(phase=phase, phase_started_at=now_iso())
        if phase in PROGRESS_PHASES:
            self.put_event("RunnerProgress", phase=phase)

    def put_runtime(self, report: dict) -> None:
        RUN_DIR.mkdir(parents=True, exist_ok=True)
        RUNTIME_FILE.write_text(json.dumps(report))
        aws(
            "s3api", "put-object", "--bucket", self.bucket, "--key", f"runtime/{self.slot}.json",
            "--body", str(RUNTIME_FILE), "--content-type", "application/json",
            timeout=RUNTIME_PUT_TIMEOUT_SECONDS,
        )  # fmt: skip

    def put_event(self, detail_type: str, **fields: str | None) -> None:
        """Runnerイベントを送る。失敗しても停止処理などは続ける。"""
        detail = {"slot": self.slot, "instance_id": self.instance_id}
        detail.update({k: v for k, v in fields.items() if v is not None})
        entry = {"Source": EVENT_SOURCE, "DetailType": detail_type, "Detail": json.dumps(detail)}
        try:
            result = json.loads(aws("events", "put-events", "--entries", json.dumps([entry])))
            if result.get("FailedEntryCount"):
                log.error("put-events failed: %s", result)
            else:
                log.info("event sent: %s", detail_type)
        except subprocess.CalledProcessError as e:
            log.error("put-events failed: %s", e)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="spot-play-runner")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("run", help="Slotを復元してゲームを起動する（systemdから起動）")
    stop = commands.add_parser("stop", help="stateを保存してインスタンスを終了する")
    stop.add_argument("--reason", choices=CLI_STOP_REASONS, default="user")
    stop.add_argument("--force", action="store_true", help="保存せずに終了する")
    args = parser.parse_args(argv)

    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    if os.geteuid() != 0:
        parser.error("must be run as root")

    runner = Runner()
    if args.command == "run":
        runner.run()
        return 0
    return 0 if runner.stop(args.reason, force=args.force) else 1


if __name__ == "__main__":
    raise SystemExit(main())

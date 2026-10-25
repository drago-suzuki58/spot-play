"""Runnerの稼働状況の報告（s3://…/runtime/<slot>.json）。

discord Lambdaが状態表示に使う。書き込みは別スレッドで行い、監視ループ（Spot中断の確認）を止めない。
AL2023標準のPython 3.9で動くよう、標準ライブラリだけを使う。
"""

from __future__ import annotations

import logging
import shutil
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

log = logging.getLogger("spot-play-runner")


def wall_time(monotonic_at: float | None, now_monotonic: float, now_wall: float) -> str | None:
    """time.monotonic() 基準の時刻を、UTCのISO形式の実時刻にする。"""
    if monotonic_at is None:
        return None
    wall = now_wall - (now_monotonic - monotonic_at)
    return datetime.fromtimestamp(wall, timezone.utc).isoformat(timespec="seconds")


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def parse_cpu_times(stat_text: str) -> tuple[int, int]:
    """/proc/stat の先頭行から (アイドル時間, 合計時間) を返す。iowaitはアイドルに含める。"""
    fields = [int(v) for v in stat_text.splitlines()[0].split()[1:]]
    idle = fields[3] + (fields[4] if len(fields) > 4 else 0)
    return idle, sum(fields[:8])


def cpu_percent(previous: tuple[int, int] | None, current: tuple[int, int]) -> float | None:
    if previous is None:
        return None
    idle = current[0] - previous[0]
    total = current[1] - previous[1]
    if total <= 0:
        return None
    return round(100 * (1 - idle / total), 1)


def parse_memory(meminfo_text: str) -> tuple[int, int]:
    """/proc/meminfo から (使用中MB, 合計MB) を返す。使用中は MemTotal - MemAvailable。"""
    values = {}
    for line in meminfo_text.splitlines():
        key, _, rest = line.partition(":")
        if key in ("MemTotal", "MemAvailable"):
            values[key] = int(rest.split()[0]) // 1024
    return values["MemTotal"] - values["MemAvailable"], values["MemTotal"]


class SystemStats:
    """OS全体のCPU・メモリ・ディスク。CPUは前回の取得からの平均。"""

    def __init__(self, disk_path: str = "/") -> None:
        self.disk_path = disk_path
        self._previous_cpu: tuple[int, int] | None = None

    def sample(self) -> dict:
        current = parse_cpu_times(Path("/proc/stat").read_text())
        cpu = cpu_percent(self._previous_cpu, current)
        self._previous_cpu = current
        mem_used, mem_total = parse_memory(Path("/proc/meminfo").read_text())
        disk = shutil.disk_usage(self.disk_path)
        return {
            "cpu_percent": cpu,
            "mem_used_mb": mem_used,
            "mem_total_mb": mem_total,
            "disk_used_gb": round(disk.used / 1024**3, 1),
            "disk_total_gb": round(disk.total / 1024**3, 1),
        }


class Reporter:
    """最新の報告を別スレッドで書き込む。書き込み中に届いた報告は、最新のものだけを次に書く。"""

    def __init__(self, publish: Callable[[dict], None]) -> None:
        self._publish = publish
        self._pending: dict | None = None
        self._condition = threading.Condition()
        self._thread = threading.Thread(target=self._run, daemon=True)

    def start(self) -> None:
        self._thread.start()

    def submit(self, report: dict) -> None:
        with self._condition:
            self._pending = dict(report)
            self._condition.notify()

    def _take(self) -> dict:
        with self._condition:
            while self._pending is None:
                self._condition.wait()
            report, self._pending = self._pending, None
            return report

    def _run(self) -> None:
        while True:
            report = self._take()
            try:
                self._publish(report)
            except Exception:
                log.exception("failed to publish runtime report")
            # 失敗が続いても書き込みを詰めすぎない
            time.sleep(1)

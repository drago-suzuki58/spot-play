"""spot-playのdiscord Lambda。

入口は3つ:
- Function URL: Discord Interactions（署名検証・認可のあと、時間のかかる処理は自身を非同期invoke）
- 自身からの非同期invoke: コマンド・ボタンの処理と応答
- EventBridge: Runnerイベントの通知、稼働記録の更新、EC2終了時のlock解放と料金の確定
"""

from __future__ import annotations

import base64
import json
import logging
import os
import re
import time
from datetime import datetime, timedelta, timezone

import boto3
import discord_api
import ed25519
import pricing
import views
from controller import (
    AlreadyRunning,
    BackupError,
    Controller,
    InstanceTypeError,
    LaunchError,
    RestoreError,
    SlotNotFound,
    UpdateConflict,
)
from pricing import Pricing
from sessions import Sessions, parse_time
from slot_contract import SlotError

APPLICATION_ID = os.environ["DISCORD_APPLICATION_ID"]
GUILD_ID = os.environ["DISCORD_GUILD_ID"]
OPERATOR_ROLE_ID = os.environ.get("DISCORD_OPERATOR_ROLE_ID", "")
NOTIFY_CHANNEL_ID = os.environ["DISCORD_NOTIFY_CHANNEL_ID"]
BOT_TOKEN_PARAMETER = os.environ["BOT_TOKEN_PARAMETER"]
PUBLIC_KEY_PARAMETER = os.environ["PUBLIC_KEY_PARAMETER"]
SIGNATURE_MAX_AGE_SECONDS = 300

# Interaction types / callback types
PING, APPLICATION_COMMAND, MESSAGE_COMPONENT, AUTOCOMPLETE = 1, 2, 3, 4
PONG, CHANNEL_MESSAGE, DEFERRED_MESSAGE, DEFERRED_UPDATE, AUTOCOMPLETE_RESULT = 1, 4, 5, 6, 8
# autocompleteの候補の名前と値の最大長
CHOICE_MAX_LENGTH = 100

logger = logging.getLogger()
logger.setLevel(logging.INFO)

ssm = boto3.client("ssm")
s3 = boto3.client("s3")
ec2 = boto3.client("ec2")
lambda_client = boto3.client("lambda")
ctl = Controller(
    s3=s3,
    ec2=ec2,
    ssm=ssm,
    bucket=os.environ["BUCKET"],
    launch_template_id=os.environ["LAUNCH_TEMPLATE_ID"],
    vpc_id=os.environ["VPC_ID"],
    subnet_ids=os.environ["SUBNET_IDS"].split(","),
    max_vcpus=int(os.environ["INSTANCE_TYPE_MAX_VCPUS"]),
    max_memory_gib=float(os.environ["INSTANCE_TYPE_MAX_MEMORY_GIB"]),
)
session_store = Sessions(s3, os.environ["BUCKET"])
# Price List APIはus-east-1のエンドポイントを使う
prices = Pricing(
    ec2=ec2,
    pricing=boto3.client("pricing", region_name="us-east-1"),
    region=boto3.session.Session().region_name,
)
# 入力候補でSpot単価の取得を諦める経過時間（autocompleteは3秒以内に応答する）
SUGGEST_PRICE_BUDGET_SECONDS = 1.5
HISTORY_COUNT = 10
# /spot config で指定できるインスタンスタイプの数（タイプ×AZ×購入方法を順に試すため）
MAX_CONFIG_INSTANCE_TYPES = 8
_secrets: dict[str, str] = {}


def secret(name: str) -> str:
    if name not in _secrets:
        response = ssm.get_parameter(Name=name, WithDecryption=True)
        _secrets[name] = response["Parameter"]["Value"]
    return _secrets[name]


def handler(event: dict, context) -> dict | None:
    if "requestContext" in event:
        return handle_http(event, context)
    if event.get("kind") == "interaction":
        return process_interaction(event["interaction"])
    if event.get("source") == "spot-play.runner":
        return handle_runner_event(event)
    if event.get("source") == "aws.ec2":
        return handle_ec2_event(event)
    logger.warning("unknown event: %s", json.dumps(event)[:500])
    return None


# --- Function URL ---


def _http(status: int, body: dict) -> dict:
    return {
        "statusCode": status,
        "headers": {"Content-Type": "application/json"},
        "body": json.dumps(body),
    }


def verify_request(signature: str, timestamp: str, body: bytes) -> bool:
    try:
        signature_bytes = bytes.fromhex(signature)
        if abs(time.time() - int(timestamp)) > SIGNATURE_MAX_AGE_SECONDS:
            return False
    except ValueError:
        return False
    public_key = bytes.fromhex(secret(PUBLIC_KEY_PARAMETER))
    return ed25519.verify(public_key, timestamp.encode() + body, signature_bytes)


def handle_http(event: dict, context) -> dict:
    headers = {k.lower(): v for k, v in (event.get("headers") or {}).items()}
    body = event.get("body") or ""
    raw = base64.b64decode(body) if event.get("isBase64Encoded") else body.encode()
    if not verify_request(
        headers.get("x-signature-ed25519", ""), headers.get("x-signature-timestamp", ""), raw
    ):
        return _http(401, {"error": "invalid request signature"})
    return _http(200, respond(json.loads(raw), context))


def authorize(interaction: dict) -> str | None:
    """操作を許可しない場合は理由を返す。"""
    if interaction.get("guild_id") != GUILD_ID:
        return "このサーバーからは操作できません。"
    roles = (interaction.get("member") or {}).get("roles", [])
    if OPERATOR_ROLE_ID and OPERATOR_ROLE_ID not in roles:
        return "操作する権限がありません。"
    return None


def respond(interaction: dict, context) -> dict:
    kind = interaction["type"]
    if kind == PING:
        return {"type": PONG}
    denied = authorize(interaction)
    if kind == AUTOCOMPLETE:
        choices = [] if denied else autocomplete(interaction)
        return {"type": AUTOCOMPLETE_RESULT, "data": {"choices": choices}}
    if denied:
        data = views.error(denied)
        data["flags"] |= views.EPHEMERAL
        return {"type": CHANNEL_MESSAGE, "data": data}
    if kind in (APPLICATION_COMMAND, MESSAGE_COMPONENT):
        lambda_client.invoke(
            FunctionName=context.invoked_function_arn,
            InvocationType="Event",
            Payload=json.dumps({"kind": "interaction", "interaction": interaction}).encode(),
        )
        return {"type": DEFERRED_MESSAGE if kind == APPLICATION_COMMAND else DEFERRED_UPDATE}
    data = views.error("未対応の操作です")
    data["flags"] |= views.EPHEMERAL
    return {"type": CHANNEL_MESSAGE, "data": data}


def _subcommand(interaction: dict) -> tuple[str, dict]:
    sub = interaction["data"]["options"][0]
    return sub["name"], {o["name"]: o for o in sub.get("options", [])}


def autocomplete(interaction: dict) -> list[dict]:
    _, options = _subcommand(interaction)
    focused = next((name for name, o in options.items() if o.get("focused")), "slot")
    if focused in ("instance_type", "instance_types"):
        return instance_type_choices(options, focused)
    if focused == "backup":
        return restore_choices(options)
    return slot_choices(options)


def restore_choices(options: dict) -> list[dict]:
    """復元元の候補。名前付きバックアップと、現行以外のstateの版。"""
    slot = options.get("slot", {}).get("value")
    typed = str(options["backup"].get("value", "")).lower()
    if not slot:
        return []
    try:
        backups = ctl.list_backups(slot, details=False)
        versions = ctl.list_state_versions(slot, details=False)
    except Exception:
        logger.exception("failed to list restore sources")
        return []
    choices = [views.restore_option(slot, b=b) for b in backups]
    choices += [views.restore_option(slot, v=v) for v in versions if not v["is_latest"]]
    return [
        {"name": c["label"][:CHOICE_MAX_LENGTH], "value": c["value"]}
        for c in choices
        if typed in c["label"].lower() or typed in c["value"]
    ][:25]


def instance_type_choices(options: dict, focused: str) -> list[dict]:
    """instance_types（カンマ区切り）は最後の要素を補う。"""
    started = time.monotonic()
    value = str(options[focused].get("value", "")).lower().replace(" ", "")
    prefix, typed = "", value
    if focused == "instance_types":
        head, sep, typed = value.rpartition(",")
        prefix = head + sep
    slot = options.get("slot", {}).get("value")
    try:
        slot_types = ctl.load_slot(slot)["instance_types"] if slot else None
        infos = ctl.suggest_instance_types(slot_types, typed)
    except Exception:
        # 候補が出せなくても手入力はできる
        logger.exception("failed to suggest instance types")
        return []
    chosen = set(prefix.split(","))
    infos = [
        i
        for i in infos
        if i["InstanceType"] not in chosen and len(prefix + i["InstanceType"]) <= CHOICE_MAX_LENGTH
    ][:25]
    spot = {}
    if infos and time.monotonic() - started < SUGGEST_PRICE_BUDGET_SECONDS:
        try:
            spot = prices.spot_prices_now([i["InstanceType"] for i in infos])
        except Exception:
            logger.exception("failed to get spot prices for autocomplete")
    choices = []
    for info in infos:
        value = prefix + info["InstanceType"]
        name = f"{value} · {views.instance_type_spec(info)}"
        if info["InstanceType"] in spot:
            name += f" · Spot {views.hourly_text(spot[info['InstanceType']])}"
        # 長いときは末尾（今回補うタイプと仕様）を残す
        choices.append({"name": name[-CHOICE_MAX_LENGTH:], "value": value})
    return choices


def slot_choices(options: dict) -> list[dict]:
    typed = str(options.get("slot", {}).get("value", "")).lower()
    slots = [s for s in ctl.list_slots() if typed in s][:25]
    try:
        alive = ctl.alive_slots()
    except Exception:
        # 状態が取れなくても候補は返す
        logger.exception("failed to get slot states for autocomplete")
        return [{"name": s, "value": s} for s in slots]
    return [
        {"name": f"{s}（{views.STATES.get(alive.get(s), '停止中')}）", "value": s} for s in slots
    ]


# --- 非同期処理 ---

JST = timezone(timedelta(hours=9), "JST")


def _user(interaction: dict) -> dict:
    """操作した人のIDと表示名。"""
    user = (interaction.get("member") or {}).get("user") or interaction.get("user") or {}
    name = user.get("global_name") or user.get("username") or "unknown"
    return {"id": user.get("id"), "name": name}


def process_interaction(interaction: dict) -> None:
    """コマンドは元の応答を編集し、ボタンは新しいメッセージで応答する。"""
    token = interaction["token"]
    is_command = interaction["type"] == APPLICATION_COMMAND
    if is_command:
        name, options = _subcommand(interaction)
        values = {k: o.get("value") for k, o in options.items()}
    else:
        # custom_idは "<操作>:<slot>" または "<操作>:<slot>:<対象>"。
        # 選択メニューでは選ばれた値が対象になる
        name, _, rest = interaction["data"]["custom_id"].partition(":")
        slot, _, target = rest.partition(":")
        selected = interaction["data"].get("values") or []
        values = {"slot": slot, "target": selected[0] if selected else target}

    try:
        reply = run_command(name, values, _user(interaction))
    except Exception:
        logger.exception("failed to process interaction")
        reply = views.error("エラーが発生しました", "詳細はLambdaのログを確認してください。")

    if is_command:
        discord_api.edit_original(APPLICATION_ID, token, reply)
    else:
        # 状態の確認は押した人にだけ見せる
        if name == "status":
            reply["flags"] |= views.EPHEMERAL
        discord_api.followup(APPLICATION_ID, token, reply)


def run_command(name: str, options: dict, user: dict) -> dict:
    """コマンドを実行し、Discordに返すメッセージを作る。"""
    try:
        if name == "start":
            instance_type = (options.get("instance_type") or "").strip().lower() or None
            return start(options["slot"], user, options.get("market"), instance_type)
        if name == "config":
            return configure(options["slot"], options["instance_types"])
        if name == "stop":
            if options.get("force"):
                return confirm_force_stop(options["slot"])
            return stop(options["slot"], user)
        if name == "stop-confirm":
            return confirmed_stop(options["slot"], options["target"], user)
        if name == "force-stop":
            return force_stop(options["slot"], options["target"], user)
        if name == "backups":
            return backup_list(options["slot"])
        if name == "restore":
            return confirm_restore(options["slot"], options["backup"])
        if name == "restore-select":
            return confirm_restore(options["slot"], options["target"])
        if name == "restore-run":
            return run_restore(options["slot"], options["target"], user)
        if name == "status":
            slot = options.get("slot")
            slots = [slot] if slot else ctl.list_slots()
            if slot:
                ctl.load_slot(slot)  # 存在確認
            return views.status_message(
                [slot_status(s) for s in slots[: views.STATUS_LIMIT]], len(slots)
            )
        if name == "list":
            slots = ctl.list_slots()
            entries = [slot_entry(s) for s in slots[: views.LIST_LIMIT]]
            return views.slot_list(entries, len(slots))
        if name == "history":
            slot = options["slot"]
            ctl.load_slot(slot)  # 存在確認
            records = session_store.latest(slot, HISTORY_COUNT)
            return views.history(slot, [(r, record_cost(r)) for r in records])
        if name == "cost":
            return cost_report(options.get("month"))
        if name == "backup":
            slot = options["slot"]
            backup_name = options.get("name") or datetime.now(JST).strftime("%Y%m%d-%H%M%S")
            note = (options.get("note") or "").strip() or None
            return views.backup_saved(slot, backup_name, ctl.backup(slot, backup_name, note))
    except SlotNotFound as e:
        return views.error("Slotが見つかりません", f"`{e}`")
    except SlotError as e:
        return views.error("Slotの設定が正しくありません", f"`{e}`")
    except BackupError as e:
        return views.error("バックアップできませんでした", str(e))
    except RestoreError as e:
        return views.error("復元できませんでした", str(e))
    except InstanceTypeError as e:
        return views.error("このインスタンスタイプは使えません", str(e))
    except UpdateConflict:
        return views.error(
            "slot.jsonを更新できませんでした",
            "読み込んでから書き込むまでの間に別の更新がありました。もう一度実行してください。",
        )
    return views.error("未対応のコマンドです", f"`{name}`")


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _safe(label: str, fetch, default=None):
    """表示用の補足情報。取れなくても他の項目は表示する。"""
    try:
        return fetch()
    except Exception:
        logger.exception("failed to get %s", label)
        return default


def _config(slot: str) -> dict | None:
    try:
        return ctl.load_slot(slot)
    except (SlotNotFound, SlotError):
        return None


def record_cost(record: dict) -> float | None:
    """稼働1回分の料金。稼働中ならここまでの概算。終了を記録できていないものは不明（None）。"""
    if record.get("cost_usd"):
        return record["cost_usd"]["total"]
    if record.get("terminated_at"):
        return None
    if ctl.instance_state(record["instance_id"]) not in ("pending", "running"):
        return None
    cost = pricing.session_cost(
        record.get("hourly_usd") or {}, None, parse_time(record["launched_at"]), _now()
    )
    return cost["total"] if cost else None


def _current_or_last_session(slot: str, instance: dict | None) -> dict | None:
    if instance:
        return session_store.get(slot, instance["InstanceId"])
    latest = session_store.latest(slot, 1)
    return latest[0] if latest else None


# この時間より古い報告は、表示はしても判断（stopの確認）には使わない
RUNTIME_FRESH_SECONDS = 180


def runtime_of(slot: str, instance: dict | None) -> dict | None:
    """稼働中のインスタンスの報告。別のインスタンスの報告は使わない。古ければ stale=True。"""
    if instance is None:
        return None
    runtime = _safe("runtime", lambda: ctl.runtime(slot))
    if not runtime or runtime.get("instance_id") != instance["InstanceId"]:
        return None
    updated = parse_time(runtime.get("updated_at"))
    age = (_now() - updated).total_seconds() if updated else None
    return {**runtime, "stale": age is None or age > RUNTIME_FRESH_SECONDS}


def slot_status(slot: str) -> dict:
    """status表示用。稼働中なら今回の記録と報告、停止中なら前回の記録を添える。"""
    status = ctl.status(slot)
    status["config"] = _config(slot)
    status["runtime"] = runtime_of(slot, status["instance"])
    status["session"] = _safe("session", lambda: _current_or_last_session(slot, status["instance"]))
    if status["session"]:
        status["session_cost"] = _safe("session cost", lambda: record_cost(status["session"]))
    return status


def slot_entry(slot: str) -> dict:
    """一覧の1行分。slot.jsonが壊れていても他の項目は表示する。"""
    config = _config(slot)
    instance = ctl.running_instance(slot)
    session = _safe("session", lambda: _current_or_last_session(slot, instance))
    month = _now().strftime("%Y%m")
    month_records = _safe(
        "month sessions",
        lambda: session_store.read_many(session_store.keys(f"sessions/{slot}/{month}")),
        [],
    )
    costs = [_safe("session cost", lambda r=r: record_cost(r)) for r in month_records]
    return {
        "slot": slot,
        "running": instance is not None,
        "instance": instance,
        "dns": config["dns"] if config else None,
        "next_type": config["instance_types"][0] if config else None,
        "state": ctl.last_state(slot),
        "session": session,
        "session_cost": _safe("session cost", lambda: record_cost(session)) if session else None,
        "month_usd": sum(c for c in costs if c is not None),
        "runtime": runtime_of(slot, instance),
    }


def cost_report(month: str | None) -> dict:
    """月（UTC）ごとのSlot別の合計。稼働中の回はここまでの概算を含める。"""
    if month:
        if not re.fullmatch(r"\d{4}-\d{2}", month):
            return views.error("月の指定が正しくありません", "`2026-10` の形で指定してください。")
        key = month.replace("-", "")
    else:
        key = _now().strftime("%Y%m")
    rows: dict[str, dict] = {}
    for record in session_store.month(key):
        row = rows.setdefault(record["slot"], {"usd": 0.0, "hours": 0.0, "count": 0, "unknown": 0})
        cost = record_cost(record)
        end = parse_time(record.get("terminated_at")) or _now()
        row["count"] += 1
        row["hours"] += pricing.hours_between(parse_time(record["launched_at"]), end)
        if cost is None:
            row["unknown"] += 1
        else:
            row["usd"] += cost
    return views.cost_report(f"{key[:4]}-{key[4:]}", rows)


def start(
    slot: str, user: dict, market: str | None = None, instance_type: str | None = None
) -> dict:
    """instance_typeを指定した場合は、slot.jsonを変えずにその回だけそのタイプで起動する。"""
    config = ctl.load_slot(slot)
    if instance_type:
        # lockを作る前に確認し、使えないタイプで起動処理中の状態を作らない
        ctl.check_requested_types(config["instance_types"], [instance_type])
    try:
        lock_version = ctl.acquire_lock(slot, user["name"], user["id"])
    except AlreadyRunning as e:
        if e.instance_id:
            return views.already_running(slot_status(slot))
        if e.purpose == "restore":
            return views.restoring(slot)
        return views.launch_in_progress(slot)
    try:
        security_group_id = ctl.sync_security_group(slot, config["ports"])
        launched = ctl.launch(slot, config, security_group_id, market, instance_type)
    except LaunchError as e:
        ctl.delete_lock_version(slot, lock_version)
        logger.error("launch failed: %s", e)
        return views.error(
            f"{slot} を起動できませんでした", f"容量不足などで起動できませんでした。\n`{e}`"
        )
    except Exception:
        ctl.delete_lock_version(slot, lock_version)
        raise
    ctl.record_instance(slot, lock_version, launched["instance_id"])
    record = record_session(slot, config, launched, user)
    post_progress(slot, launched["instance_id"], record)
    return views.starting(slot, launched, user["name"], overridden=bool(instance_type))


def record_session(slot: str, config: dict, launched: dict, user: dict) -> dict:
    """稼働の記録を作る。失敗しても起動は続ける（料金が出ないだけ）。"""
    hourly = _safe(
        "hourly prices",
        lambda: prices.hourly(
            launched["instance_type"],
            launched["market"],
            launched["availability_zone"],
            config["disk_gb"],
        ),
        {},
    )
    record = {
        "slot": slot,
        "instance_id": launched["instance_id"],
        "instance_type": launched["instance_type"],
        "market": launched["market"],
        "availability_zone": launched["availability_zone"],
        "disk_gb": config["disk_gb"],
        "requested_by": user["name"],
        "requested_by_id": user["id"],
        "launched_at": launched["launched_at"].isoformat(),
        "hourly_usd": hourly,
    }
    _safe("session record", lambda: session_store.create(record))
    return record


def post_progress(slot: str, instance_id: str, record: dict) -> None:
    """起動の進捗を通知チャンネルに出す。以後RunnerProgressで同じメッセージを編集する。"""
    sent = _safe("progress message", lambda: notify(views.progress(slot, record)))
    if sent and sent.get("id"):
        update_session(slot, instance_id, progress_message_id=sent["id"])


def refresh_progress(slot: str, record: dict | None) -> None:
    if record and record.get("progress_message_id"):
        _safe(
            "progress edit",
            lambda: discord_api.edit_message(
                secret(BOT_TOKEN_PARAMETER),
                NOTIFY_CHANNEL_ID,
                record["progress_message_id"],
                views.progress(slot, record),
            ),
        )


def update_session(slot: str, instance_id: str | None, **fields) -> dict | None:
    return change_session(slot, instance_id, lambda r: {**r, **fields})


def change_session(slot: str, instance_id: str | None, change) -> dict | None:
    if not instance_id:
        return None
    return _safe("session update", lambda: session_store.update(slot, instance_id, change))


def parse_instance_types(value: str) -> list[str]:
    """カンマ区切りの指定を、重複を除いて順に並べる。"""
    types = [t.strip().lower() for t in value.split(",") if t.strip()]
    types = list(dict.fromkeys(types))
    if not types:
        raise InstanceTypeError("インスタンスタイプを1つ以上指定してください。")
    if len(types) > MAX_CONFIG_INSTANCE_TYPES:
        raise InstanceTypeError(f"指定できるのは{MAX_CONFIG_INSTANCE_TYPES}個までです。")
    return types


def configure(slot: str, value: str) -> dict:
    result = ctl.update_instance_types(slot, parse_instance_types(value))
    running = ctl.running_instance(slot) is not None
    return views.config_updated(slot, result["old"], result["new"], running)


def stop(slot: str, user: dict) -> dict:
    """接続人数が0人と分かっているときだけすぐに止め、それ以外（接続中・不明）は確認する。"""
    ctl.load_slot(slot)  # 存在確認
    instance = ctl.running_instance(slot)
    if instance is None:
        return views.not_running(slot)
    runtime = runtime_of(slot, instance)
    players = None if runtime is None or runtime["stale"] else runtime.get("players")
    if players != 0:
        return views.confirm_stop(slot, instance["InstanceId"], players)
    ctl.request_stop(instance["InstanceId"], False)
    return views.stopping(slot, False, user["name"])


def confirmed_stop(slot: str, instance_id: str, user: dict) -> dict:
    ctl.load_slot(slot)  # 存在確認
    instance = ctl.running_instance(slot)
    if instance is None or instance["InstanceId"] != instance_id:
        return views.stop_target_gone(slot)
    ctl.request_stop(instance_id, False)
    return views.stopping(slot, False, user["name"])


def confirm_force_stop(slot: str) -> dict:
    """保存しない停止は、すぐに実行せず確認ボタンを返す。"""
    ctl.load_slot(slot)  # 存在確認
    instance = ctl.running_instance(slot)
    if instance is None:
        return views.not_running(slot)
    return views.confirm_force_stop(slot, instance["InstanceId"])


def force_stop(slot: str, instance_id: str, user: dict) -> dict:
    ctl.load_slot(slot)  # 存在確認
    instance = ctl.running_instance(slot)
    if instance is None or instance["InstanceId"] != instance_id:
        return views.stop_target_gone(slot)
    ctl.request_stop(instance_id, True)
    update_session(slot, instance_id, forced=True)
    return views.stopping(slot, True, user["name"])


def backup_list(slot: str) -> dict:
    ctl.load_slot(slot)  # 存在確認
    running = ctl.running_instance(slot) is not None
    return views.backup_list(slot, ctl.list_backups(slot), ctl.list_state_versions(slot), running)


def confirm_restore(slot: str, source: str) -> dict:
    """復元はすぐに実行せず、復元元を示して確認ボタンを返す。"""
    target = ctl.restore_source(slot, source)
    if ctl.running_instance(slot) is not None:
        raise RestoreError("稼働中は復元できません。停止してから実行してください。")
    if len(views.restore_run_id(slot, source)) > views.CUSTOM_ID_MAX_LENGTH:
        raise RestoreError("バックアップ名が長すぎるため、Discordから復元できません。")
    return views.confirm_restore(slot, target)


def run_restore(slot: str, source: str, user: dict) -> dict:
    backup_name = "pre-restore-" + datetime.now(JST).strftime("%Y%m%d-%H%M%S")
    try:
        result = ctl.restore(slot, source, user["name"], backup_name)
    except AlreadyRunning as e:
        reason = "復元中" if e.purpose == "restore" else "稼働中か起動処理中"
        raise RestoreError(f"{reason}のため復元できません。") from e
    return views.restored(slot, result, user["name"])


# --- EventBridge ---


def notify(message: dict) -> dict:
    return discord_api.send_message(secret(BOT_TOKEN_PARAMETER), NOTIFY_CHANNEL_ID, message)


def requested_by_id(slot: str, instance_id: str | None) -> str | None:
    """このインスタンスを起動した人のDiscordユーザーID。分からなければNone。"""
    try:
        current = ctl.read_lock(slot)
    except Exception:
        # メンションできなくても通知は送る
        logger.exception("failed to read lock for mention")
        return None
    if current is None or not instance_id or current[0].get("instance_id") != instance_id:
        return None
    return current[0].get("requested_by_id")


def _event_time(event: dict) -> datetime:
    return parse_time(event["time"]) if event.get("time") else _now()


def handle_runner_event(event: dict) -> None:
    detail = event["detail"]
    detail_type = event["detail-type"]
    slot = detail["slot"]
    instance_id = detail.get("instance_id")
    at = _event_time(event).isoformat()

    if detail_type == "RunnerProgress":
        phase = {"phase": detail.get("phase", ""), "at": at}
        record = change_session(
            slot, instance_id, lambda r: {**r, "phases": [*r.get("phases", []), phase]}
        )
        refresh_progress(slot, record)
    elif detail_type == "RunnerReady":
        record = update_session(slot, instance_id, ready_at=at)
        try:
            dns = ctl.load_slot(slot)["dns"]
        except (SlotNotFound, SlotError):
            dns = "?"
        # 編集ではメンションが鳴らないため、進捗のメッセージは消して新しく通知する
        if record and record.get("progress_message_id"):
            _safe(
                "progress delete",
                lambda: discord_api.delete_message(
                    secret(BOT_TOKEN_PARAMETER), NOTIFY_CHANNEL_ID, record["progress_message_id"]
                ),
            )
        notify(views.ready(slot, dns, requested_by_id(slot, instance_id), record))
    elif detail_type == "RunnerStopping":
        reason = detail.get("reason", "")
        update_session(slot, instance_id, stopping_at=at, stop_reason=reason)
        notify(views.runner_stopping(slot, reason))
    elif detail_type == "StateSaved":
        update_session(slot, instance_id, saved_at=at)
        notify(views.state_saved(slot))
    elif detail_type in views.WARNINGS:
        if detail_type == "RunnerError" and detail.get("reason") == "start_failed":
            record = update_session(slot, instance_id, start_error=detail.get("message", ""))
            refresh_progress(slot, record)
        notify(views.warning(slot, detail_type, detail.get("message", "")))
    else:
        logger.info("ignored runner event: %s", detail_type)


def handle_ec2_event(event: dict) -> None:
    instance_id = event["detail"]["instance-id"]
    instance = ctl.describe(instance_id)
    if instance is None:
        return
    tags = {t["Key"]: t["Value"] for t in instance.get("Tags", [])}
    if tags.get("ManagedBy") != "spot-play" or "Slot" not in tags:
        return
    slot = tags["Slot"]
    ctl.release_lock(slot, instance_id)
    record = _safe("session finish", lambda: finish_session(slot, instance_id, _event_time(event)))
    if record and not record.get("ready_at"):
        refresh_progress(slot, record)
    notify(views.terminated(slot, record))


def finish_session(slot: str, instance_id: str, terminated_at: datetime) -> dict | None:
    """終了時刻と料金を記録する。Spotはその間の価格履歴を積分する。"""
    record = session_store.get(slot, instance_id)
    if record is None or record.get("terminated_at"):
        return record
    launched_at = parse_time(record["launched_at"])
    instance_usd = _safe(
        "spot price history", lambda: prices.instance_cost(record, launched_at, terminated_at)
    )
    cost = pricing.session_cost(
        record.get("hourly_usd") or {}, instance_usd, launched_at, terminated_at
    )
    return session_store.update(
        slot,
        instance_id,
        lambda r: {**r, "terminated_at": terminated_at.isoformat(), "cost_usd": cost},
    )

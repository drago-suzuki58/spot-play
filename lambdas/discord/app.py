"""spot-playのdiscord Lambda。

入口は3つ:
- Function URL: Discord Interactions（署名検証・認可のあと、時間のかかる処理は自身を非同期invoke）
- 自身からの非同期invoke: コマンド・ボタンの処理と応答
- EventBridge: Runnerイベントの通知、EC2終了時のlock解放
"""

from __future__ import annotations

import base64
import json
import logging
import os
import time
from datetime import datetime, timedelta, timezone

import boto3
import discord_api
import ed25519
import views
from controller import (
    AlreadyRunning,
    BackupError,
    Controller,
    InstanceTypeError,
    LaunchError,
    SlotNotFound,
    UpdateConflict,
)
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
lambda_client = boto3.client("lambda")
ctl = Controller(
    s3=boto3.client("s3"),
    ec2=boto3.client("ec2"),
    ssm=ssm,
    bucket=os.environ["BUCKET"],
    launch_template_id=os.environ["LAUNCH_TEMPLATE_ID"],
    vpc_id=os.environ["VPC_ID"],
    subnet_ids=os.environ["SUBNET_IDS"].split(","),
    max_vcpus=int(os.environ["INSTANCE_TYPE_MAX_VCPUS"]),
    max_memory_gib=float(os.environ["INSTANCE_TYPE_MAX_MEMORY_GIB"]),
)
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
    return slot_choices(options)


def instance_type_choices(options: dict, focused: str) -> list[dict]:
    """instance_types（カンマ区切り）は最後の要素を補う。"""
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
    choices = []
    for info in infos:
        value = prefix + info["InstanceType"]
        if info["InstanceType"] in chosen or len(value) > CHOICE_MAX_LENGTH:
            continue
        name = f"{value} · {views.instance_type_spec(info)}"
        # 長いときは末尾（今回補うタイプと仕様）を残す
        choices.append({"name": name[-CHOICE_MAX_LENGTH:], "value": value})
    return choices[:25]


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
        # custom_idは "<操作>:<slot>" または "<操作>:<slot>:<instance_id>"
        name, _, rest = interaction["data"]["custom_id"].partition(":")
        slot, _, instance_id = rest.partition(":")
        values = {"slot": slot, "instance_id": instance_id}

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
        if name == "force-stop":
            return force_stop(options["slot"], options["instance_id"], user)
        if name == "status":
            slot = options.get("slot")
            slots = [slot] if slot else ctl.list_slots()
            if slot:
                ctl.load_slot(slot)  # 存在確認
            return views.status_message([ctl.status(s) for s in slots])
        if name == "list":
            slots = ctl.list_slots()
            entries = [slot_entry(s) for s in slots[: views.LIST_LIMIT]]
            return views.slot_list(entries, len(slots))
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
    except InstanceTypeError as e:
        return views.error("このインスタンスタイプは使えません", str(e))
    except UpdateConflict:
        return views.error(
            "slot.jsonを更新できませんでした",
            "読み込んでから書き込むまでの間に別の更新がありました。もう一度実行してください。",
        )
    return views.error("未対応のコマンドです", f"`{name}`")


def slot_entry(slot: str) -> dict:
    """一覧の1行分。slot.jsonが壊れていても他の項目は表示する。"""
    try:
        dns = ctl.load_slot(slot)["dns"]
    except (SlotNotFound, SlotError):
        dns = None
    return {
        "slot": slot,
        "running": ctl.running_instance(slot) is not None,
        "dns": dns,
        "state": ctl.last_state(slot),
    }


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
            return views.already_running(ctl.status(slot))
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
    return views.starting(slot, launched, user["name"], overridden=bool(instance_type))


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
    ctl.load_slot(slot)  # 存在確認
    instance = ctl.running_instance(slot)
    if instance is None:
        return views.not_running(slot)
    ctl.request_stop(instance["InstanceId"], False)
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
        return views.force_stop_target_gone(slot)
    ctl.request_stop(instance_id, True)
    return views.stopping(slot, True, user["name"])


# --- EventBridge ---


def notify(message: dict) -> None:
    discord_api.send_message(secret(BOT_TOKEN_PARAMETER), NOTIFY_CHANNEL_ID, message)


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


def handle_runner_event(event: dict) -> None:
    detail = event["detail"]
    detail_type = event["detail-type"]
    slot = detail["slot"]

    if detail_type == "RunnerReady":
        try:
            dns = ctl.load_slot(slot)["dns"]
        except (SlotNotFound, SlotError):
            dns = "?"
        notify(views.ready(slot, dns, requested_by_id(slot, detail.get("instance_id"))))
    elif detail_type == "RunnerStopping":
        notify(views.runner_stopping(slot, detail.get("reason", "")))
    elif detail_type == "StateSaved":
        notify(views.state_saved(slot))
    elif detail_type in views.WARNINGS:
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
    notify(views.terminated(slot))

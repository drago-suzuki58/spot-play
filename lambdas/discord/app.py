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

import boto3
import discord_api
import ed25519
import views
from controller import AlreadyRunning, BackupError, Controller, LaunchError, SlotNotFound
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
)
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
    typed = str(options.get("slot", {}).get("value", "")).lower()
    slots = [s for s in ctl.list_slots() if typed in s]
    return [{"name": s, "value": s} for s in slots[:25]]


# --- 非同期処理 ---


def _user(interaction: dict) -> str:
    user = (interaction.get("member") or {}).get("user") or interaction.get("user") or {}
    return user.get("global_name") or user.get("username") or "unknown"


def process_interaction(interaction: dict) -> None:
    """コマンドは元の応答を編集し、ボタンは新しいメッセージで応答する。"""
    token = interaction["token"]
    is_command = interaction["type"] == APPLICATION_COMMAND
    if is_command:
        name, options = _subcommand(interaction)
        values = {k: o.get("value") for k, o in options.items()}
    else:
        name, _, slot = interaction["data"]["custom_id"].partition(":")
        values = {"slot": slot}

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


def run_command(name: str, options: dict, user: str) -> dict:
    """コマンドを実行し、Discordに返すメッセージを作る。"""
    try:
        if name == "start":
            return start(options["slot"], user)
        if name == "stop":
            return stop(options["slot"], bool(options.get("force")), user)
        if name == "status":
            slot = options.get("slot")
            slots = [slot] if slot else ctl.list_slots()
            if slot:
                ctl.load_slot(slot)  # 存在確認
            return views.status_message([ctl.status(s) for s in slots])
        if name == "list":
            slots = ctl.list_slots()
            return views.slot_list([(s, ctl.running_instance(s) is not None) for s in slots])
        if name == "backup":
            slot, backup_name = options["slot"], options["name"]
            return views.backup_saved(slot, backup_name, ctl.backup(slot, backup_name))
    except SlotNotFound as e:
        return views.error("Slotが見つかりません", f"`{e}`")
    except SlotError as e:
        return views.error("Slotの設定が正しくありません", f"`{e}`")
    except BackupError as e:
        return views.error("バックアップできませんでした", str(e))
    return views.error("未対応のコマンドです", f"`{name}`")


def start(slot: str, user: str) -> dict:
    config = ctl.load_slot(slot)
    try:
        lock_version = ctl.acquire_lock(slot, user)
    except AlreadyRunning as e:
        return views.already_running(slot, e.instance_id)
    try:
        security_group_id = ctl.sync_security_group(slot, config["ports"])
        launched = ctl.launch(slot, config, security_group_id)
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
    return views.starting(slot, launched, user)


def stop(slot: str, force: bool, user: str) -> dict:
    ctl.load_slot(slot)  # 存在確認
    instance = ctl.running_instance(slot)
    if instance is None:
        return views.not_running(slot)
    ctl.request_stop(instance["InstanceId"], force)
    return views.stopping(slot, force, user)


# --- EventBridge ---


def notify(message: dict) -> None:
    discord_api.send_message(secret(BOT_TOKEN_PARAMETER), NOTIFY_CHANNEL_ID, message)


def handle_runner_event(event: dict) -> None:
    detail = event["detail"]
    detail_type = event["detail-type"]
    slot = detail["slot"]

    if detail_type == "RunnerReady":
        try:
            dns = ctl.load_slot(slot)["dns"]
        except (SlotNotFound, SlotError):
            dns = "?"
        notify(views.ready(slot, dns))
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

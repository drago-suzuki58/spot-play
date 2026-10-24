import json
import os
import time
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

os.environ.update(
    AWS_DEFAULT_REGION="ap-northeast-1",
    DISCORD_APPLICATION_ID="app",
    DISCORD_GUILD_ID="guild",
    DISCORD_OPERATOR_ROLE_ID="",
    DISCORD_NOTIFY_CHANNEL_ID="channel",
    BOT_TOKEN_PARAMETER="/spot-play/discord/bot_token",
    PUBLIC_KEY_PARAMETER="/spot-play/discord/public_key",
    BUCKET="bucket",
    LAUNCH_TEMPLATE_ID="lt-1",
    VPC_ID="vpc-1",
    SUBNET_IDS="subnet-a,subnet-c",
)

import app
import controller as ctl

PRIVATE = Ed25519PrivateKey.generate()
PUBLIC_HEX = PRIVATE.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw).hex()
CONTEXT = SimpleNamespace(invoked_function_arn="arn:aws:lambda:ap-northeast-1:1:function:x")


@pytest.fixture(autouse=True)
def setup(monkeypatch):
    monkeypatch.setattr(
        app, "_secrets", {app.PUBLIC_KEY_PARAMETER: PUBLIC_HEX, app.BOT_TOKEN_PARAMETER: "bot"}
    )
    monkeypatch.setattr(app, "OPERATOR_ROLE_ID", "")


@pytest.fixture
def invoked(monkeypatch):
    calls = []
    monkeypatch.setattr(app.lambda_client, "invoke", lambda **kw: calls.append(kw))
    return calls


@pytest.fixture
def sent(monkeypatch):
    messages = []
    monkeypatch.setattr(app.discord_api, "send_message", lambda token, ch, m: messages.append(m))
    monkeypatch.setattr(
        app.discord_api, "edit_original", lambda a, t, m: messages.append(("edit", m))
    )
    monkeypatch.setattr(
        app.discord_api, "followup", lambda a, t, m: messages.append(("followup", m))
    )
    return messages


def _http_event(body, timestamp=None, private=PRIVATE):
    raw = json.dumps(body)
    timestamp = str(int(time.time()) if timestamp is None else timestamp)
    signature = private.sign(timestamp.encode() + raw.encode()).hex()
    return {
        "requestContext": {"http": {"method": "POST"}},
        "headers": {"X-Signature-Ed25519": signature, "X-Signature-Timestamp": timestamp},
        "body": raw,
        "isBase64Encoded": False,
    }


def _command(name, options=None, guild="guild", roles=()):
    sub = {"name": name, "options": [{"name": k, "value": v} for k, v in (options or {}).items()]}
    interaction = {
        "type": app.APPLICATION_COMMAND,
        "token": "tok",
        "data": {"name": "spot", "options": [sub]},
        "member": {"roles": list(roles), "user": {"username": "alice"}},
    }
    if guild:
        interaction["guild_id"] = guild
    return interaction


def _body(response):
    return json.loads(response["body"])


def _text(message):
    """Components V2のメッセージに含まれるテキストをつなげる。"""
    assert message["flags"] & app.views.IS_COMPONENTS_V2
    assert "content" not in message
    found = []

    def walk(component):
        if component.get("type") == 10:
            found.append(component["content"])
        for child in component.get("components", []):
            walk(child)

    for component in message["components"]:
        walk(component)
    return "\n".join(found)


def _custom_ids(message):
    found = []

    def walk(component):
        if "custom_id" in component:
            found.append(component["custom_id"])
        children = component.get("components", [])
        if "accessory" in component:
            children = [*children, component["accessory"]]
        for child in children:
            walk(child)

    for component in message["components"]:
        walk(component)
    return found


def test_ping():
    response = app.handler(_http_event({"type": app.PING}), CONTEXT)
    assert response["statusCode"] == 200
    assert _body(response) == {"type": app.PONG}


def test_invalid_signature_is_rejected():
    response = app.handler(_http_event({"type": 1}, private=Ed25519PrivateKey.generate()), CONTEXT)
    assert response["statusCode"] == 401


def test_old_timestamp_is_rejected():
    response = app.handler(_http_event({"type": 1}, timestamp=int(time.time()) - 3600), CONTEXT)
    assert response["statusCode"] == 401


def test_command_is_deferred_and_invoked_async(invoked):
    response = app.handler(_http_event(_command("start", {"slot": "mc"})), CONTEXT)
    assert _body(response) == {"type": app.DEFERRED_MESSAGE}
    (call,) = invoked
    assert call["InvocationType"] == "Event"
    assert json.loads(call["Payload"])["kind"] == "interaction"


def test_button_is_deferred_update(invoked):
    interaction = {
        "type": app.MESSAGE_COMPONENT,
        "guild_id": "guild",
        "token": "tok",
        "data": {"custom_id": "stop:mc"},
        "member": {"roles": []},
    }
    assert _body(app.handler(_http_event(interaction), CONTEXT)) == {"type": app.DEFERRED_UPDATE}
    assert len(invoked) == 1


@pytest.mark.parametrize("guild", [None, "other"])
def test_other_guild_and_dm_are_rejected(invoked, guild):
    body = _body(app.handler(_http_event(_command("list", guild=guild)), CONTEXT))
    assert body["type"] == app.CHANNEL_MESSAGE
    assert body["data"]["flags"] & app.views.EPHEMERAL
    assert "操作できません" in _text(body["data"])
    assert invoked == []


def test_operator_role(invoked, monkeypatch):
    monkeypatch.setattr(app, "OPERATOR_ROLE_ID", "role-op")
    body = _body(app.handler(_http_event(_command("list", roles=["other"])), CONTEXT))
    assert body["type"] == app.CHANNEL_MESSAGE
    body = _body(app.handler(_http_event(_command("list", roles=["role-op"])), CONTEXT))
    assert body["type"] == app.DEFERRED_MESSAGE


def test_autocomplete(monkeypatch):
    monkeypatch.setattr(app.ctl, "list_slots", lambda: ["mc-create", "mc-vanilla", "valheim"])
    interaction = _command("start", {"slot": "mc"})
    interaction["type"] = app.AUTOCOMPLETE
    body = _body(app.handler(_http_event(interaction), CONTEXT))
    assert body["type"] == app.AUTOCOMPLETE_RESULT
    assert [c["value"] for c in body["data"]["choices"]] == ["mc-create", "mc-vanilla"]


class FakeController:
    def __init__(self, already=None, launch_error=False):
        self.already = already
        self.launch_error = launch_error
        self.deleted = []
        self.recorded = []
        self.stopped = []
        self.released = []

    def load_slot(self, slot):
        if slot == "missing":
            raise ctl.SlotNotFound(slot)
        return {"ports": [], "dns": f"{slot}.play.example.org"}

    def acquire_lock(self, slot, user):
        if self.already is not None:
            raise ctl.AlreadyRunning(self.already or None)
        return "v1"

    def sync_security_group(self, slot, ports):
        return "sg-1"

    def launch(self, slot, config, sg):
        if self.launch_error:
            raise ctl.LaunchError("spot/m9g.large/subnet-a: InsufficientInstanceCapacity")
        return {"instance_id": "i-1", "instance_type": "m9g.large", "market": "spot"}

    def record_instance(self, slot, version, instance_id):
        self.recorded.append((slot, version, instance_id))

    def delete_lock_version(self, slot, version):
        self.deleted.append((slot, version))

    def running_instance(self, slot):
        return {"InstanceId": "i-1"} if slot == "mc" else None

    def request_stop(self, instance_id, force):
        self.stopped.append((instance_id, force))

    def describe(self, instance_id):
        tags = [{"Key": "ManagedBy", "Value": "spot-play"}, {"Key": "Slot", "Value": "mc"}]
        return {"InstanceId": instance_id, "Tags": tags} if instance_id == "i-1" else None

    def release_lock(self, slot, instance_id):
        self.released.append((slot, instance_id))
        return True


def test_process_start(monkeypatch, sent):
    fake = FakeController()
    monkeypatch.setattr(app, "ctl", fake)
    app.handler({"kind": "interaction", "interaction": _command("start", {"slot": "mc"})}, CONTEXT)
    assert fake.recorded == [("mc", "v1", "i-1")]
    ((kind, message),) = sent
    assert kind == "edit"
    assert "m9g.large" in _text(message)


def test_process_start_already_running(monkeypatch, sent):
    monkeypatch.setattr(app, "ctl", FakeController(already="i-9"))
    app.handler({"kind": "interaction", "interaction": _command("start", {"slot": "mc"})}, CONTEXT)
    assert "すでに起動" in _text(sent[0][1])


def test_process_start_launch_error_releases_lock(monkeypatch, sent):
    fake = FakeController(launch_error=True)
    monkeypatch.setattr(app, "ctl", fake)
    app.handler({"kind": "interaction", "interaction": _command("start", {"slot": "mc"})}, CONTEXT)
    assert fake.deleted == [("mc", "v1")]
    assert "起動できませんでした" in _text(sent[0][1])


def test_process_unknown_slot(monkeypatch, sent):
    monkeypatch.setattr(app, "ctl", FakeController())
    app.handler(
        {"kind": "interaction", "interaction": _command("start", {"slot": "missing"})}, CONTEXT
    )
    assert "見つかりません" in _text(sent[0][1])


def test_process_stop_button(monkeypatch, sent):
    fake = FakeController()
    monkeypatch.setattr(app, "ctl", fake)
    interaction = {"type": app.MESSAGE_COMPONENT, "token": "tok", "data": {"custom_id": "stop:mc"}}
    app.handler({"kind": "interaction", "interaction": interaction}, CONTEXT)
    assert fake.stopped == [("i-1", False)]
    assert sent[0][0] == "followup"


def test_process_stop_not_running(monkeypatch, sent):
    monkeypatch.setattr(app, "ctl", FakeController())
    app.handler(
        {"kind": "interaction", "interaction": _command("stop", {"slot": "other", "force": True})},
        CONTEXT,
    )
    assert "起動していません" in _text(sent[0][1])


def test_status_card():
    instance = {
        "State": {"Name": "running"},
        "InstanceType": "m9g.large",
        "InstanceLifecycle": "spot",
        "LaunchTime": datetime(2026, 10, 24, tzinfo=timezone.utc),
        "Tags": [{"Key": "DnsName", "Value": "mc.play.example.org"}],
    }
    state = {"saved_at": datetime(2026, 10, 23, tzinfo=timezone.utc), "kind": "final"}
    running = app.views.status_message([{"slot": "mc", "instance": instance, "state": state}])
    text = _text(running)
    assert (
        "稼働中" in text and "Spot" in text and "mc.play.example.org" in text and "停止時" in text
    )
    assert _custom_ids(running) == ["stop:mc", "status:mc"]
    stopped = app.views.status_message([{"slot": "mc", "instance": None, "state": None}])
    assert "停止中" in _text(stopped)
    assert _custom_ids(stopped) == ["start:mc", "status:mc"]


def test_slot_list(monkeypatch, sent):
    fake = FakeController()
    fake.list_slots = lambda: ["mc", "other"]
    monkeypatch.setattr(app, "ctl", fake)
    app.handler({"kind": "interaction", "interaction": _command("list")}, CONTEXT)
    ((_, message),) = sent
    assert "mc" in _text(message) and "稼働中" in _text(message) and "停止中" in _text(message)
    assert _custom_ids(message) == ["status:mc", "status:other"]


def test_status_button_reply_is_ephemeral(monkeypatch, sent):
    fake = FakeController()
    fake.status = lambda slot: {"slot": slot, "instance": None, "state": None}
    monkeypatch.setattr(app, "ctl", fake)
    interaction = {
        "type": app.MESSAGE_COMPONENT,
        "token": "tok",
        "data": {"custom_id": "status:mc"},
    }
    app.handler({"kind": "interaction", "interaction": interaction}, CONTEXT)
    ((kind, message),) = sent
    assert kind == "followup"
    assert message["flags"] & app.views.EPHEMERAL


def _runner_event(detail_type, **detail):
    return {
        "source": "spot-play.runner",
        "detail-type": detail_type,
        "detail": {"slot": "mc", **detail},
    }


def test_runner_ready_notifies_with_buttons(monkeypatch, sent):
    monkeypatch.setattr(app, "ctl", FakeController())
    app.handler(_runner_event("RunnerReady"), CONTEXT)
    (message,) = sent
    assert "mc.play.example.org" in _text(message)
    assert _custom_ids(message) == ["stop:mc", "status:mc"]


def test_runner_events(monkeypatch, sent):
    monkeypatch.setattr(app, "ctl", FakeController())
    app.handler(_runner_event("RunnerStopping", reason="idle"), CONTEXT)
    app.handler(_runner_event("SaveFailed", reason="user", message="upload failed"), CONTEXT)
    app.handler(_runner_event("CheckpointSaved", reason="checkpoint"), CONTEXT)
    assert "無人状態" in _text(sent[0])
    assert "保存に失敗しました" in _text(sent[1])
    assert sent[1]["components"][0]["accent_color"] == app.views.RED
    assert len(sent) == 2


def test_ec2_terminated_releases_lock(monkeypatch, sent):
    fake = FakeController()
    monkeypatch.setattr(app, "ctl", fake)
    event = {"source": "aws.ec2", "detail": {"instance-id": "i-1", "state": "terminated"}}
    app.handler(event, CONTEXT)
    assert fake.released == [("mc", "i-1")]
    assert len(sent) == 1
    app.handler({**event, "detail": {"instance-id": "i-unmanaged", "state": "terminated"}}, CONTEXT)
    assert len(sent) == 1


def test_edit_original_retries_unknown_webhook(monkeypatch):
    calls = []

    def fake_request(method, path, body=None, bot_token=None):
        calls.append(method)
        if len(calls) < 3:
            raise app.discord_api.DiscordError(method, 404, '{"code": 10015}')

    monkeypatch.setattr(app.discord_api, "request", fake_request)
    monkeypatch.setattr(app.discord_api.time, "sleep", lambda s: None)
    app.discord_api.edit_original("app", "tok", {})
    assert calls == ["PATCH"] * 3


def test_edit_original_raises_other_errors(monkeypatch):
    def fake_request(method, path, body=None, bot_token=None):
        raise app.discord_api.DiscordError(method, 400, '{"code": 50035}')

    monkeypatch.setattr(app.discord_api, "request", fake_request)
    with pytest.raises(app.discord_api.DiscordError):
        app.discord_api.edit_original("app", "tok", {})


def test_backup_response(monkeypatch, sent):
    fake = FakeController()
    calls = []

    def backup(slot, name):
        calls.append((slot, name))
        return {"saved_at": datetime(2026, 10, 24, tzinfo=timezone.utc), "kind": "checkpoint"}

    fake.backup = backup
    monkeypatch.setattr(app, "ctl", fake)
    app.process_interaction(_command("backup", {"slot": "mc", "name": "before-update"}))
    assert calls == [("mc", "before-update")]
    assert "before-update" in _text(sent[0][1])
    assert "checkpoint" in _text(sent[0][1])


def test_backup_error_response(monkeypatch, sent):
    def backup(*_):
        raise ctl.BackupError("同じ名前のバックアップが既にあります。")

    monkeypatch.setattr(app.ctl, "backup", backup)
    app.process_interaction(_command("backup", {"slot": "mc", "name": "test"}))
    assert "同じ名前" in _text(sent[0][1])

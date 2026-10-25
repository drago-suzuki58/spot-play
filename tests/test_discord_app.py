import json
import os
import re
import time
from datetime import datetime, timedelta, timezone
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
    INSTANCE_TYPE_MAX_VCPUS="8",
    INSTANCE_TYPE_MAX_MEMORY_GIB="64",
)

import app
import controller as ctl
from slot_contract import load_slot_json

PRIVATE = Ed25519PrivateKey.generate()
PUBLIC_HEX = PRIVATE.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw).hex()
CONTEXT = SimpleNamespace(invoked_function_arn="arn:aws:lambda:ap-northeast-1:1:function:x")


class FakeSessions:
    """稼働記録を (slot, instance_id) ごとにメモリに置く。"""

    def __init__(self):
        self.records = {}

    def create(self, record):
        self.records[(record["slot"], record["instance_id"])] = record

    def get(self, slot, instance_id):
        return self.records.get((slot, instance_id))

    def _sorted(self, slot=None):
        records = [r for (s, _), r in self.records.items() if slot in (None, s)]
        return sorted(records, key=lambda r: r["launched_at"])

    def latest(self, slot, count):
        return list(reversed(self._sorted(slot)[-count:]))

    def keys(self, prefix):
        _, slot, month = prefix.split("/")
        return [
            r for r in self._sorted(slot) if r["launched_at"].replace("-", "").startswith(month)
        ]

    def read_many(self, keys):
        return keys  # keysが返すのは記録そのもの

    def month(self, month):
        return [r for r in self._sorted() if r["launched_at"].replace("-", "").startswith(month)]

    def update(self, slot, instance_id, change):
        record = self.get(slot, instance_id)
        if record is None:
            return None
        self.records[(slot, instance_id)] = change(dict(record))
        return self.records[(slot, instance_id)]


class FakePricing:
    def __init__(self):
        self.spot_now = {"m8g.large": 0.0412}
        self.history_cost = 0.5

    def hourly(self, instance_type, market, availability_zone, disk_gb):
        return {"instance": 0.1, "ebs": 0.004, "ipv4": 0.005}

    def instance_cost(self, record, start, end):
        return self.history_cost if record["market"] == "spot" else None

    def spot_prices_now(self, instance_types):
        return {t: p for t, p in self.spot_now.items() if t in instance_types}


@pytest.fixture(autouse=True)
def setup(monkeypatch):
    monkeypatch.setattr(
        app, "_secrets", {app.PUBLIC_KEY_PARAMETER: PUBLIC_HEX, app.BOT_TOKEN_PARAMETER: "bot"}
    )
    monkeypatch.setattr(app, "OPERATOR_ROLE_ID", "")
    monkeypatch.setattr(app, "session_store", FakeSessions())
    monkeypatch.setattr(app, "prices", FakePricing())


@pytest.fixture
def invoked(monkeypatch):
    calls = []
    monkeypatch.setattr(app.lambda_client, "invoke", lambda **kw: calls.append(kw))
    return calls


@pytest.fixture
def sent(monkeypatch):
    messages = []

    def send(token, channel, message):
        messages.append(message)
        return {"id": f"msg-{len(messages)}"}

    monkeypatch.setattr(app.discord_api, "send_message", send)
    monkeypatch.setattr(
        app.discord_api,
        "edit_message",
        lambda token, ch, message_id, m: messages.append(("edit_message", message_id, m)),
    )
    monkeypatch.setattr(
        app.discord_api,
        "delete_message",
        lambda token, ch, message_id: messages.append(("delete_message", message_id)),
    )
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


def _autocomplete(monkeypatch, alive):
    monkeypatch.setattr(app.ctl, "list_slots", lambda: ["mc-create", "mc-vanilla", "valheim"])
    monkeypatch.setattr(app.ctl, "alive_slots", alive)
    interaction = _command("start", {"slot": "mc"})
    interaction["type"] = app.AUTOCOMPLETE
    body = _body(app.handler(_http_event(interaction), CONTEXT))
    assert body["type"] == app.AUTOCOMPLETE_RESULT
    return body["data"]["choices"]


def test_autocomplete_shows_state(monkeypatch):
    choices = _autocomplete(monkeypatch, lambda: {"mc-vanilla": "running", "valheim": "pending"})
    assert choices == [
        {"name": "mc-create（停止中）", "value": "mc-create"},
        {"name": "mc-vanilla（稼働中）", "value": "mc-vanilla"},
    ]


def test_autocomplete_without_state_on_error(monkeypatch):
    def fail():
        raise RuntimeError("boom")

    choices = _autocomplete(monkeypatch, fail)
    assert choices == [
        {"name": "mc-create", "value": "mc-create"},
        {"name": "mc-vanilla", "value": "mc-vanilla"},
    ]


def _type_info(name, vcpus, memory_gib):
    return {
        "InstanceType": name,
        "VCpuInfo": {"DefaultVCpus": vcpus},
        "MemoryInfo": {"SizeInMiB": memory_gib * 1024},
    }


def _instance_type_autocomplete(monkeypatch, sub, options, focused):
    calls = []

    def suggest(slot_types, typed):
        calls.append((slot_types, typed))
        return [_type_info("m8g.large", 2, 8), _type_info("m8g.xlarge", 4, 16)]

    monkeypatch.setattr(
        app.ctl, "load_slot", lambda slot: {"instance_types": ["m9g.large"], "dns": "x"}
    )
    monkeypatch.setattr(app.ctl, "suggest_instance_types", suggest)
    interaction = _command(sub, options)
    for option in interaction["data"]["options"][0]["options"]:
        option["focused"] = option["name"] == focused
    interaction["type"] = app.AUTOCOMPLETE
    body = _body(app.handler(_http_event(interaction), CONTEXT))
    return calls, body["data"]["choices"]


def test_autocomplete_instance_type_with_spec(monkeypatch):
    calls, choices = _instance_type_autocomplete(
        monkeypatch, "start", {"slot": "mc", "instance_type": "M8G"}, "instance_type"
    )
    assert calls == [(["m9g.large"], "m8g")]
    # Spot単価が取れたタイプにだけ単価を付ける
    assert choices == [
        {"name": "m8g.large · 2 vCPU / 8 GiB · Spot $0.0412/h", "value": "m8g.large"},
        {"name": "m8g.xlarge · 4 vCPU / 16 GiB", "value": "m8g.xlarge"},
    ]


def test_autocomplete_instance_type_without_price_on_error(monkeypatch):
    def fail(types):
        raise RuntimeError("boom")

    monkeypatch.setattr(app.prices, "spot_prices_now", fail)
    _, choices = _instance_type_autocomplete(
        monkeypatch, "start", {"slot": "mc", "instance_type": ""}, "instance_type"
    )
    assert [c["name"] for c in choices] == [
        "m8g.large · 2 vCPU / 8 GiB",
        "m8g.xlarge · 4 vCPU / 16 GiB",
    ]


def test_autocomplete_instance_types_completes_last_item(monkeypatch):
    calls, choices = _instance_type_autocomplete(
        monkeypatch, "config", {"slot": "mc", "instance_types": "m8g.large, m8"}, "instance_types"
    )
    assert calls == [(["m9g.large"], "m8")]
    assert choices == [
        {"name": "m8g.large,m8g.xlarge · 4 vCPU / 16 GiB", "value": "m8g.large,m8g.xlarge"}
    ]


def test_autocomplete_instance_type_on_error(monkeypatch):
    def fail(slot):
        raise ctl.SlotNotFound(slot)

    monkeypatch.setattr(app.ctl, "load_slot", fail)
    interaction = _command("start", {"slot": "missing", "instance_type": ""})
    interaction["data"]["options"][0]["options"][1]["focused"] = True
    interaction["type"] = app.AUTOCOMPLETE
    assert _body(app.handler(_http_event(interaction), CONTEXT))["data"]["choices"] == []


RUNNING = {
    "InstanceId": "i-1",
    "State": {"Name": "running"},
    "InstanceType": "m9g.large",
    "InstanceLifecycle": "spot",
    "LaunchTime": datetime(2026, 10, 24, tzinfo=timezone.utc),
    "Tags": [{"Key": "DnsName", "Value": "mc.play.example.org"}],
}


class FakeController:
    def __init__(self, already=None, launch_error=False, lock=None, runtime=None):
        self.already = already
        self.runtime_report = runtime
        self.launch_error = launch_error
        self.lock = lock
        self.locked_by = []
        self.launched_markets = []
        self.launched_types = []
        self.checked = []
        self.updated = []
        self.deleted = []
        self.recorded = []
        self.stopped = []
        self.released = []

    def load_slot(self, slot):
        if slot == "missing":
            raise ctl.SlotNotFound(slot)
        if slot == "broken":
            raise ctl.SlotError("dns is required")
        return load_slot_json(
            json.dumps(
                {
                    "instance_types": ["m9g.large"],
                    "dns": f"{slot}.play.example.org",
                    "ports": [{"proto": "tcp", "from": 25565, "to": 25565}],
                }
            )
        )

    def acquire_lock(self, slot, user, user_id=None):
        if self.already is not None:
            raise ctl.AlreadyRunning(self.already or None)
        self.locked_by.append((user, user_id))
        return "v1"

    def runtime(self, slot):
        return self.runtime_report if slot == "mc" else None

    def read_lock(self, slot):
        return (self.lock, "v2") if self.lock else None

    def sync_security_group(self, slot, ports):
        return "sg-1"

    def check_requested_types(self, slot_types, requested):
        self.checked.append(requested)
        if "m8a.xlarge" in requested:
            raise ctl.InstanceTypeError("このSlotは arm64 です。")

    def update_instance_types(self, slot, types):
        self.check_requested_types(["m9g.large"], types)
        self.updated.append((slot, types))
        return {"old": ["m9g.large"], "new": types, "version_id": "v3"}

    def launch(self, slot, config, sg, market=None, instance_type=None):
        self.launched_markets.append(market)
        self.launched_types.append(instance_type)
        if self.launch_error:
            raise ctl.LaunchError("spot/m9g.large/subnet-a: InsufficientInstanceCapacity")
        return {
            "instance_id": "i-1",
            "instance_type": "m9g.large",
            "market": "spot",
            "availability_zone": "ap-northeast-1a",
            "launched_at": datetime.now(timezone.utc) - timedelta(hours=2),
        }

    def instance_state(self, instance_id):
        return "running" if instance_id == "i-1" else None

    def status(self, slot):
        return {"slot": slot, "instance": self.running_instance(slot), "state": None}

    def last_state(self, slot):
        if slot != "mc":
            return None
        return {"saved_at": datetime(2026, 10, 23, tzinfo=timezone.utc), "size": 3 * 1024**2}

    def record_instance(self, slot, version, instance_id):
        self.recorded.append((slot, version, instance_id))

    def delete_lock_version(self, slot, version):
        self.deleted.append((slot, version))

    def running_instance(self, slot):
        return RUNNING if slot == "mc" else None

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
    interaction = _command("start", {"slot": "mc"})
    interaction["member"]["user"]["id"] = "u-1"
    app.handler({"kind": "interaction", "interaction": interaction}, CONTEXT)
    assert fake.recorded == [("mc", "v1", "i-1")]
    assert fake.locked_by == [("alice", "u-1")]
    assert fake.launched_markets == [None]
    # 通知チャンネルの進捗メッセージと、コマンドへの応答
    progress, (kind, message) = sent
    assert "を起動しています" in _text(progress)
    assert kind == "edit"
    assert "m9g.large" in _text(message)


def test_process_start_on_demand(monkeypatch, sent):
    fake = FakeController()
    monkeypatch.setattr(app, "ctl", fake)
    app.process_interaction(_command("start", {"slot": "mc", "market": "on-demand"}))
    assert fake.launched_markets == ["on-demand"]


def test_process_start_with_instance_type(monkeypatch, sent):
    fake = FakeController()
    monkeypatch.setattr(app, "ctl", fake)
    app.process_interaction(_command("start", {"slot": "mc", "instance_type": " R8G.2xlarge "}))
    assert fake.checked == [["r8g.2xlarge"]]
    assert fake.launched_types == ["r8g.2xlarge"]
    assert "今回だけ" in _text(sent[-1][1])


def test_process_start_rejected_instance_type_does_not_lock(monkeypatch, sent):
    fake = FakeController()
    monkeypatch.setattr(app, "ctl", fake)
    app.process_interaction(_command("start", {"slot": "mc", "instance_type": "m8a.xlarge"}))
    assert fake.locked_by == []
    assert fake.launched_types == []
    assert "使えません" in _text(sent[0][1])


def test_config_updates_instance_types(monkeypatch, sent):
    fake = FakeController()
    monkeypatch.setattr(app, "ctl", fake)
    app.process_interaction(
        _command("config", {"slot": "mc", "instance_types": "m8g.xlarge, M9G.large,m8g.xlarge"})
    )
    assert fake.updated == [("mc", ["m8g.xlarge", "m9g.large"])]
    text = _text(sent[0][1])
    assert "`m8g.xlarge`, `m9g.large`" in text
    assert "次回の起動から反映" in text  # mcは稼働中


@pytest.mark.parametrize("value", [" , ", ",".join(f"t{i}.large" for i in range(9))])
def test_config_rejects_invalid_list(monkeypatch, sent, value):
    fake = FakeController()
    monkeypatch.setattr(app, "ctl", fake)
    app.process_interaction(_command("config", {"slot": "mc", "instance_types": value}))
    assert fake.updated == []
    assert "使えません" in _text(sent[0][1])


def test_config_conflict(monkeypatch, sent):
    fake = FakeController()

    def conflict(slot, types):
        raise ctl.UpdateConflict(slot)

    fake.update_instance_types = conflict
    monkeypatch.setattr(app, "ctl", fake)
    app.process_interaction(_command("config", {"slot": "mc", "instance_types": "m8g.xlarge"}))
    assert "もう一度" in _text(sent[0][1])


def test_process_start_already_running_shows_status(monkeypatch, sent):
    monkeypatch.setattr(app, "ctl", FakeController(already="i-1"))
    app.handler({"kind": "interaction", "interaction": _command("start", {"slot": "mc"})}, CONTEXT)
    message = sent[0][1]
    assert "すでに起動" in _text(message)
    assert "mc.play.example.org" in _text(message)
    assert _custom_ids(message) == ["stop:mc", "status:mc"]
    assert message["components"][1]["accent_color"] == app.views.GREEN


def test_process_start_launch_in_progress(monkeypatch, sent):
    monkeypatch.setattr(app, "ctl", FakeController(already=""))
    app.process_interaction(_command("start", {"slot": "mc"}))
    assert "起動処理中" in _text(sent[0][1])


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


def _runtime(**fields):
    report = {
        "slot": "mc",
        "instance_id": "i-1",
        "updated_at": datetime.now(timezone.utc).isoformat(),
        "phase": "running",
        "phase_started_at": (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat(),
        "players": 0,
        "players_updated_at": datetime.now(timezone.utc).isoformat(),
        "max_uptime_at": (datetime.now(timezone.utc) + timedelta(hours=11)).isoformat(),
        "next_checkpoint_at": (datetime.now(timezone.utc) + timedelta(minutes=10)).isoformat(),
        "system": {
            "cpu_percent": 23.5,
            "mem_used_mb": 6246,
            "mem_total_mb": 15770,
            "disk_used_gb": 12.1,
            "disk_total_gb": 29.4,
        },
    }
    return {**report, **fields}


def _progress_event(phase, at):
    event = _runner_event("RunnerProgress", instance_id="i-1", phase=phase)
    event["time"] = at.isoformat()
    return event


def test_startup_progress_is_edited_then_replaced_by_ready(monkeypatch, sent):
    monkeypatch.setattr(app, "ctl", FakeController())
    interaction = _command("start", {"slot": "mc"})
    interaction["member"]["user"]["id"] = "u-1"
    app.process_interaction(interaction)
    record = app.session_store.get("mc", "i-1")
    assert record["progress_message_id"] == "msg-1"
    launched = datetime.fromisoformat(record["launched_at"])

    # 届く順が前後しても時刻で並べる
    app.handler(_progress_event("setup", launched + timedelta(seconds=80)), CONTEXT)
    app.handler(_progress_event("preparing", launched + timedelta(seconds=60)), CONTEXT)
    kind, message_id, message = sent[-1]
    assert (kind, message_id) == ("edit_message", "msg-1")
    text = _text(message)
    assert "インスタンスの起動　完了 · 1分" in text
    assert "Slotの取得　完了 · 20秒" in text
    assert "setup（OSの準備）　実行中" in text
    assert "restore（データの展開）　待機" in text

    app.handler(_progress_event("restoring", launched + timedelta(minutes=3)), CONTEXT)
    app.handler(_progress_event("starting", launched + timedelta(minutes=4)), CONTEXT)
    ready = _runner_event("RunnerReady", instance_id="i-1")
    ready["time"] = (launched + timedelta(minutes=6)).isoformat()
    monkeypatch.setattr(app.ctl, "lock", {"instance_id": "i-1", "requested_by_id": "u-1"})
    app.handler(ready, CONTEXT)
    assert sent[-2] == ("delete_message", "msg-1")
    text = _text(sent[-1])
    assert "<@u-1>" in text
    assert (
        "起動まで 6分（インスタンス 1分 · Slotの取得 20秒 · setup 1分 · restore 1分 · start 2分）"
        in text
    )


def test_startup_failure_updates_progress(monkeypatch, sent):
    monkeypatch.setattr(app, "ctl", FakeController())
    app.process_interaction(_command("start", {"slot": "mc"}))
    launched = datetime.fromisoformat(app.session_store.get("mc", "i-1")["launched_at"])
    app.handler(_progress_event("restoring", launched + timedelta(minutes=1)), CONTEXT)
    app.handler(
        _runner_event(
            "RunnerError", instance_id="i-1", reason="start_failed", message="restore.sh failed"
        ),
        CONTEXT,
    )
    edits = [m for m in sent if isinstance(m, tuple) and m[0] == "edit_message"]
    text = _text(edits[-1][2])
    assert "起動できませんでした" in text and "restore.sh failed" in text
    assert "restore（データの展開）　失敗" in text


def test_progress_shows_stopped_when_terminated_before_ready(monkeypatch, sent):
    monkeypatch.setattr(app, "ctl", FakeController())
    app.process_interaction(_command("start", {"slot": "mc"}))
    app.handler(
        {"source": "aws.ec2", "detail": {"instance-id": "i-1", "state": "terminated"}}, CONTEXT
    )
    edits = [m for m in sent if isinstance(m, tuple) and m[0] == "edit_message"]
    assert "起動前に停止しました" in _text(edits[-1][2])


def test_status_shows_runtime_report(monkeypatch, sent):
    now = datetime.now(timezone.utc)
    runtime = _runtime(
        players=0,
        idle_since=(now - timedelta(minutes=5)).isoformat(),
        idle_stop_at=(now + timedelta(minutes=10)).isoformat(),
        last_checkpoint_at=(now - timedelta(minutes=20)).isoformat(),
        last_checkpoint_ok=False,
    )
    monkeypatch.setattr(app, "ctl", FakeController(runtime=runtime))
    app.process_interaction(_command("status", {"slot": "mc"}))
    text = _text(sent[0][1])
    assert "**段階**　稼働中" in text
    assert "**接続**　0人" in text and "から無人" in text and "に停止" in text
    assert "**最大稼働**" in text
    assert "（失敗）" in text
    assert "CPU 23.5% · メモリ 6.1 / 15.4 GB · ディスク 12.1 / 29.4 GB" in text
    assert "古い報告" not in text


def test_status_marks_stale_runtime(monkeypatch, sent):
    runtime = _runtime(updated_at="2026-10-01T00:00:00+00:00", phase="restoring")
    monkeypatch.setattr(app, "ctl", FakeController(runtime=runtime))
    app.process_interaction(_command("status", {"slot": "mc"}))
    text = _text(sent[0][1])
    assert "起動中（restore（データの展開））" in text and "古い報告" in text


def test_status_of_all_slots_fits_in_one_message(monkeypatch, sent):
    fake = FakeController(runtime=_runtime(players=12, idle_stop_at=None))
    fake.list_slots = lambda: ["mc"] * 10
    monkeypatch.setattr(app, "ctl", fake)
    app.session_store.create(_session())
    app.process_interaction(_command("status"))
    assert len(_text(sent[0][1])) <= 4000


def test_list_shows_players(monkeypatch, sent):
    fake = FakeController(runtime=_runtime(players=3))
    fake.list_slots = lambda: ["mc"]
    monkeypatch.setattr(app, "ctl", fake)
    app.process_interaction(_command("list"))
    assert "**mc**　稼働中 · m9g.large Spot · 3人" in _text(sent[0][1])


def test_process_stop_button_stops_when_nobody_is_connected(monkeypatch, sent):
    fake = FakeController(runtime=_runtime(players=0))
    monkeypatch.setattr(app, "ctl", fake)
    interaction = {"type": app.MESSAGE_COMPONENT, "token": "tok", "data": {"custom_id": "stop:mc"}}
    app.handler({"kind": "interaction", "interaction": interaction}, CONTEXT)
    assert fake.stopped == [("i-1", False)]
    assert sent[0][0] == "followup"


@pytest.mark.parametrize(
    ("runtime", "title"),
    [
        (_runtime(players=3), "3人が接続中"),
        (_runtime(players=None), "接続人数が分かりません"),
        (None, "接続人数が分かりません"),
        # 古い報告・別のインスタンスの報告は使わない
        (_runtime(updated_at="2026-10-01T00:00:00+00:00"), "接続人数が分かりません"),
        (_runtime(instance_id="i-old"), "接続人数が分かりません"),
    ],
)
def test_stop_asks_unless_nobody_is_known_to_be_connected(monkeypatch, sent, runtime, title):
    fake = FakeController(runtime=runtime)
    monkeypatch.setattr(app, "ctl", fake)
    app.process_interaction(_command("stop", {"slot": "mc"}))
    assert fake.stopped == []
    assert title in _text(sent[0][1])
    assert _custom_ids(sent[0][1]) == ["stop-confirm:mc:i-1"]

    app.process_interaction(_button("stop-confirm:mc:i-1"))
    assert fake.stopped == [("i-1", False)]
    app.process_interaction(_button("stop-confirm:mc:i-old"))
    assert fake.stopped == [("i-1", False)]
    assert "停止しませんでした" in _text(sent[-1][1])


def test_process_stop_not_running(monkeypatch, sent):
    monkeypatch.setattr(app, "ctl", FakeController())
    app.handler(
        {"kind": "interaction", "interaction": _command("stop", {"slot": "other", "force": True})},
        CONTEXT,
    )
    assert "起動していません" in _text(sent[0][1])


def _button(custom_id):
    return {"type": app.MESSAGE_COMPONENT, "token": "tok", "data": {"custom_id": custom_id}}


def test_force_stop_asks_for_confirmation(monkeypatch, sent):
    fake = FakeController()
    monkeypatch.setattr(app, "ctl", fake)
    app.process_interaction(_command("stop", {"slot": "mc", "force": True}))
    assert fake.stopped == []
    assert _custom_ids(sent[0][1]) == ["force-stop:mc:i-1"]

    app.process_interaction(_button("force-stop:mc:i-1"))
    assert fake.stopped == [("i-1", True)]
    assert "保存せずに停止しました" in _text(sent[1][1])


def test_force_stop_button_ignores_other_instance(monkeypatch, sent):
    fake = FakeController()
    monkeypatch.setattr(app, "ctl", fake)
    app.process_interaction(_button("force-stop:mc:i-old"))
    assert fake.stopped == []
    assert "停止しませんでした" in _text(sent[0][1])


def test_status_card():
    instance = {
        "State": {"Name": "running"},
        "InstanceType": "m9g.large",
        "InstanceLifecycle": "spot",
        "LaunchTime": datetime(2026, 10, 24, tzinfo=timezone.utc),
        "Tags": [{"Key": "DnsName", "Value": "mc.play.example.org"}],
    }
    state = {
        "saved_at": datetime(2026, 10, 23, tzinfo=timezone.utc),
        "kind": "final",
        "size": 2048,
    }
    running = app.views.status_message([{"slot": "mc", "instance": instance, "state": state}])
    text = _text(running)
    assert (
        "稼働中" in text and "Spot" in text and "mc.play.example.org" in text and "停止時" in text
    )
    assert _custom_ids(running) == ["stop:mc", "status:mc"]
    stopped = app.views.status_message([{"slot": "mc", "instance": None, "state": None}])
    assert "停止中" in _text(stopped)
    assert _custom_ids(stopped) == ["start:mc", "status:mc"]


def _session(**fields):
    record = {
        "slot": "mc",
        "instance_id": "i-1",
        "instance_type": "m9g.large",
        "market": "spot",
        "availability_zone": "ap-northeast-1a",
        "disk_gb": 30,
        "requested_by": "alice",
        "requested_by_id": "u-1",
        "launched_at": (datetime.now(timezone.utc) - timedelta(hours=2)).isoformat(),
        "hourly_usd": {"instance": 0.1, "ebs": 0.004, "ipv4": 0.005},
    }
    return {**record, **fields}


def test_start_records_session_with_hourly_prices(monkeypatch, sent):
    monkeypatch.setattr(app, "ctl", FakeController())
    interaction = _command("start", {"slot": "mc"})
    interaction["member"]["user"]["id"] = "u-1"
    app.process_interaction(interaction)
    record = app.session_store.get("mc", "i-1")
    assert record["requested_by"] == "alice" and record["requested_by_id"] == "u-1"
    assert record["availability_zone"] == "ap-northeast-1a"
    assert record["disk_gb"] == 30
    assert record["hourly_usd"] == {"instance": 0.1, "ebs": 0.004, "ipv4": 0.005}


def test_start_succeeds_even_if_prices_fail(monkeypatch, sent):
    def fail(*args):
        raise RuntimeError("boom")

    monkeypatch.setattr(app, "ctl", FakeController())
    monkeypatch.setattr(app.prices, "hourly", fail)
    app.process_interaction(_command("start", {"slot": "mc"}))
    assert app.session_store.get("mc", "i-1")["hourly_usd"] == {}
    assert "起動しています" in _text(sent[-1][1])


def test_runner_events_update_session(monkeypatch, sent):
    monkeypatch.setattr(app, "ctl", FakeController())
    app.session_store.create(_session())
    for detail_type, extra in [("RunnerReady", {}), ("RunnerStopping", {"reason": "idle"})]:
        event = _runner_event(detail_type, instance_id="i-1", **extra)
        event["time"] = "2026-10-25T05:00:00Z"
        app.handler(event, CONTEXT)
    app.handler(_runner_event("StateSaved", instance_id="i-1"), CONTEXT)
    record = app.session_store.get("mc", "i-1")
    assert record["ready_at"] == "2026-10-25T05:00:00+00:00"
    assert record["stopping_at"] == "2026-10-25T05:00:00+00:00"
    assert record["stop_reason"] == "idle"
    assert record["saved_at"]


def test_terminated_records_cost_and_notifies(monkeypatch, sent):
    monkeypatch.setattr(app, "ctl", FakeController())
    launched = datetime(2026, 10, 25, 3, 0, tzinfo=timezone.utc)
    app.session_store.create(_session(launched_at=launched.isoformat()))
    event = {
        "source": "aws.ec2",
        "time": "2026-10-25T05:00:00Z",
        "detail": {"instance-id": "i-1", "state": "terminated"},
    }
    app.handler(event, CONTEXT)
    record = app.session_store.get("mc", "i-1")
    assert record["terminated_at"] == "2026-10-25T05:00:00+00:00"
    # Spotは価格履歴の積分（FakePricingは0.5）、EBSとIPv4は時間単価 × 2時間
    assert record["cost_usd"] == pytest.approx(
        {"instance": 0.5, "ebs": 0.008, "ipv4": 0.01, "total": 0.518}
    )
    text = _text(sent[-1])
    assert "2時間0分" in text and "約 $0.52" in text and "インスタンス $0.50" in text

    # 重複して届いた終了イベントでは料金を計算し直さない
    app.prices.history_cost = 9.9
    app.handler(event, CONTEXT)
    assert app.session_store.get("mc", "i-1")["cost_usd"]["instance"] == 0.5


def test_terminated_without_session_still_notifies(monkeypatch, sent):
    monkeypatch.setattr(app, "ctl", FakeController())
    app.handler(
        {"source": "aws.ec2", "detail": {"instance-id": "i-1", "state": "terminated"}}, CONTEXT
    )
    assert "停止しました" in _text(sent[0])


def test_force_stop_is_recorded(monkeypatch, sent):
    monkeypatch.setattr(app, "ctl", FakeController())
    app.session_store.create(_session())
    app.process_interaction(_button("force-stop:mc:i-1"))
    assert app.session_store.get("mc", "i-1")["forced"] is True


def test_status_shows_session_and_config(monkeypatch, sent):
    monkeypatch.setattr(app, "ctl", FakeController())
    app.session_store.create(_session())
    app.process_interaction(_command("status", {"slot": "mc"}))
    text = _text(sent[0][1])
    assert "（alice）" in text
    assert "$0.1090/h" in text  # 0.1 + 0.004 + 0.005
    assert "ここまで約 $0.22" in text  # 2時間分
    assert "tcp 25565" in text and "無人15分" in text and "ディスク 30GB" in text


def test_status_of_stopped_slot_shows_last_session(monkeypatch, sent):
    monkeypatch.setattr(app, "ctl", FakeController())
    cost = {"instance": 0.2, "ebs": 0.01, "ipv4": 0.01, "total": 0.22}
    app.session_store.create(
        _session(
            slot="other",
            instance_id="i-old",
            terminated_at=datetime.now(timezone.utc).isoformat(),
            stop_reason="idle",
            cost_usd=cost,
        )
    )
    app.process_interaction(_command("status", {"slot": "other"}))
    text = _text(sent[0][1])
    assert "停止中" in text and "前回" in text and "$0.22" in text and "無人状態" in text


def test_history(monkeypatch, sent):
    monkeypatch.setattr(app, "ctl", FakeController())
    old = datetime.now(timezone.utc) - timedelta(days=1)
    app.session_store.create(
        _session(
            instance_id="i-old",
            launched_at=old.isoformat(),
            terminated_at=(old + timedelta(hours=1)).isoformat(),
            forced=True,
            cost_usd={"instance": 0.1, "ebs": 0, "ipv4": 0, "total": 0.1},
        )
    )
    app.session_store.create(_session(instance_id="i-gone"))  # 終了を記録できなかった回
    app.session_store.create(_session(launched_at=datetime.now(timezone.utc).isoformat()))
    app.process_interaction(_command("history", {"slot": "mc"}))
    lines = _text(sent[0][1]).split("\n")[1:]
    assert len(lines) == 3
    assert "稼働中" in lines[0]
    assert "料金不明" in lines[1]
    assert "1時間0分" in lines[2] and "$0.10" in lines[2] and "保存せずに停止" in lines[2]


def test_cost_report(monkeypatch, sent):
    monkeypatch.setattr(app, "ctl", FakeController())
    cost = {"instance": 1.0, "ebs": 0, "ipv4": 0, "total": 1.0}
    launched = datetime(2026, 9, 30, 23, 0, tzinfo=timezone.utc)
    app.session_store.create(
        _session(
            slot="valheim",
            instance_id="i-9",
            launched_at=launched.isoformat(),
            terminated_at=(launched + timedelta(hours=3)).isoformat(),
            cost_usd=cost,
        )
    )
    app.process_interaction(_command("cost", {"month": "2026-09"}))
    text = _text(sent[0][1])
    assert "2026-09" in text and "**valheim**　$1.00 · 1回 · 3時間0分" in text
    assert "**合計**　$1.00" in text

    app.process_interaction(_command("cost", {"month": "9月"}))
    assert "正しくありません" in _text(sent[1][1])


BACKUPS = [
    {
        "name": "before-update",
        "created_at": datetime(2026, 10, 24, 12, tzinfo=timezone.utc),
        "size": 2048,
        "kind": "final",
        "note": "Mod更新前",
        "saved_at": datetime(2026, 10, 24, 11, tzinfo=timezone.utc),
    }
]
VERSIONS = [
    {
        "version_id": "v-now",
        "saved_at": datetime(2026, 10, 25, 5, tzinfo=timezone.utc),
        "size": 4096,
        "is_latest": True,
        "kind": "checkpoint",
    },
    {
        "version_id": "v-old",
        "saved_at": datetime(2026, 10, 25, 4, tzinfo=timezone.utc),
        "size": 4096,
        "is_latest": False,
        "kind": "final",
    },
]


class BackupController(FakeController):
    def __init__(self, running=False, **kw):
        super().__init__(**kw)
        self.running = running
        self.restored = []

    def running_instance(self, slot):
        return RUNNING if self.running else None

    def list_backups(self, slot, details=True):
        return BACKUPS

    def list_state_versions(self, slot, details=True):
        return VERSIONS

    def restore_source(self, slot, source):
        if source != "backup:before-update":
            raise ctl.RestoreError("指定したバックアップが見つかりません。")
        return {
            "source": source,
            "kind": "backup",
            "name": "before-update",
            "saved_at": BACKUPS[0]["saved_at"],
            "state_kind": "final",
            "size": 2048,
        }

    def restore(self, slot, source, user, backup_name):
        self.restored.append((slot, source, user, backup_name))
        return {**self.restore_source(slot, source), "pre_restore": {"name": backup_name}}


def _select(custom_id, value):
    interaction = _button(custom_id)
    interaction["data"]["values"] = [value]
    return interaction


def test_backups_lists_and_offers_restore(monkeypatch, sent):
    monkeypatch.setattr(app, "ctl", BackupController())
    app.process_interaction(_command("backups", {"slot": "mc"}))
    message = sent[0][1]
    text = _text(message)
    assert "`before-update`" in text and "メモ: Mod更新前" in text and "停止時" in text
    assert "**現行**" in text
    (select,) = [
        item
        for container in message["components"]
        for component in container["components"]
        if component.get("type") == 1  # Action Row
        for item in component["components"]
    ]
    assert select["custom_id"] == "restore-select:mc"
    # 現行の版は復元元に出さない
    assert [o["value"] for o in select["options"]] == ["backup:before-update", "version:v-old"]


def test_backups_while_running_has_no_select(monkeypatch, sent):
    monkeypatch.setattr(app, "ctl", BackupController(running=True))
    app.process_interaction(_command("backups", {"slot": "mc"}))
    assert "稼働中は復元できません" in _text(sent[0][1])
    assert _custom_ids(sent[0][1]) == []


def test_restore_asks_for_confirmation_then_runs(monkeypatch, sent):
    fake = BackupController()
    monkeypatch.setattr(app, "ctl", fake)
    app.process_interaction(_command("restore", {"slot": "mc", "backup": "backup:before-update"}))
    assert fake.restored == []
    assert _custom_ids(sent[0][1]) == ["restore-run:mc:backup:before-update"]
    assert "自動的にバックアップ" in _text(sent[0][1])

    app.process_interaction(_button("restore-run:mc:backup:before-update"))
    ((slot, source, user, backup_name),) = fake.restored
    assert (slot, source, user) == ("mc", "backup:before-update", "unknown")
    assert re.fullmatch(r"pre-restore-\d{8}-\d{6}", backup_name)
    assert "復元しました" in _text(sent[1][1]) and backup_name in _text(sent[1][1])


def test_restore_select_shows_confirmation(monkeypatch, sent):
    monkeypatch.setattr(app, "ctl", BackupController())
    app.process_interaction(_select("restore-select:mc", "backup:before-update"))
    assert _custom_ids(sent[0][1]) == ["restore-run:mc:backup:before-update"]


@pytest.mark.parametrize("running", [True, False])
def test_restore_errors(monkeypatch, sent, running):
    monkeypatch.setattr(app, "ctl", BackupController(running=running))
    source = "backup:before-update" if running else "backup:missing"
    app.process_interaction(_command("restore", {"slot": "mc", "backup": source}))
    assert "復元できませんでした" in _text(sent[0][1])


def test_restore_run_while_locked(monkeypatch, sent):
    fake = BackupController()

    def locked(*args):
        raise ctl.AlreadyRunning(None, "restore")

    fake.restore = locked
    monkeypatch.setattr(app, "ctl", fake)
    app.process_interaction(_button("restore-run:mc:backup:before-update"))
    assert "復元中のため" in _text(sent[0][1])


def test_start_during_restore(monkeypatch, sent):
    fake = FakeController()

    def locked(*args, **kw):
        raise ctl.AlreadyRunning(None, "restore")

    fake.acquire_lock = locked
    monkeypatch.setattr(app, "ctl", fake)
    app.process_interaction(_command("start", {"slot": "mc"}))
    assert "復元中" in _text(sent[0][1])


def test_restore_autocomplete(monkeypatch):
    monkeypatch.setattr(app, "ctl", BackupController())
    interaction = _command("restore", {"slot": "mc", "backup": ""})
    interaction["data"]["options"][0]["options"][1]["focused"] = True
    interaction["type"] = app.AUTOCOMPLETE
    choices = _body(app.handler(_http_event(interaction), CONTEXT))["data"]["choices"]
    assert choices == [
        {"name": "名前付き: before-update（10/24 20:00 保存）", "value": "backup:before-update"},
        {"name": "世代: 10/25 13:00 · 4.0 KB", "value": "version:v-old"},
    ]


def test_slot_list_shows_sessions_and_month_total(monkeypatch, sent):
    fake = FakeController()
    fake.list_slots = lambda: ["mc", "other"]
    monkeypatch.setattr(app, "ctl", fake)
    now = datetime.now(timezone.utc)
    app.session_store.create(_session())  # mcは稼働中（2時間・$0.109/h）
    app.session_store.create(
        _session(
            slot="other",
            instance_id="i-old",
            launched_at=(now - timedelta(minutes=50)).isoformat(),
            terminated_at=(now - timedelta(minutes=5)).isoformat(),
            cost_usd={"instance": 0.3, "ebs": 0, "ipv4": 0, "total": 0.3},
        )
    )
    app.process_interaction(_command("list"))
    lines = _text(sent[0][1]).split("\n")
    mc = next(i for i, line in enumerate(lines) if line.startswith("**mc**"))
    other = next(i for i, line in enumerate(lines) if line.startswith("**other**"))
    assert lines[mc] == "**mc**　稼働中 · m9g.large Spot · 2時間0分 · ここまで約 $0.22"
    assert "今月 $0.22" in lines[mc + 1]
    assert lines[other] == "**other**　停止中 · 次回 m9g.large"
    assert "前回 45分 $0.30" in lines[other + 1] and "今月 $0.30" in lines[other + 1]


def test_slot_list(monkeypatch, sent):
    fake = FakeController()
    fake.list_slots = lambda: ["mc", "other", "broken"]
    monkeypatch.setattr(app, "ctl", fake)
    app.handler({"kind": "interaction", "interaction": _command("list")}, CONTEXT)
    ((_, message),) = sent
    text = _text(message)
    assert "稼働中" in text and "停止中" in text
    assert "`mc.play.example.org`" in text and "3.0 MB" in text and "<t:" in text
    assert "保存なし" in text and "接続先不明" in text
    assert _custom_ids(message) == ["status:mc", "start:other", "start:broken"]


def test_slot_list_is_truncated():
    entries = [
        {"slot": f"s{i}", "running": False, "dns": None, "state": None}
        for i in range(app.views.LIST_LIMIT)
    ]
    message = app.views.slot_list(entries, app.views.LIST_LIMIT + 3)
    assert "ほか3件" in _text(message)

    def count(component):
        children = component.get("components", [])
        if "accessory" in component:
            children = [*children, component["accessory"]]
        return 1 + sum(count(c) for c in children)

    assert sum(count(c) for c in message["components"]) <= 40


@pytest.mark.parametrize(
    ("size", "expected"),
    [(512, "512 B"), (2048, "2.0 KB"), (5 * 1024**2, "5.0 MB"), (3 * 1024**3, "3.0 GB")],
)
def test_size_text(size, expected):
    assert app.views.size_text(size) == expected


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
    assert message["allowed_mentions"] == {"users": []}


def test_runner_ready_mentions_requester(monkeypatch, sent):
    lock = {"instance_id": "i-1", "requested_by_id": "u-1"}
    monkeypatch.setattr(app, "ctl", FakeController(lock=lock))
    app.handler(_runner_event("RunnerReady", instance_id="i-1"), CONTEXT)
    (message,) = sent
    assert "<@u-1>" in _text(message)
    assert message["allowed_mentions"] == {"users": ["u-1"]}


def test_runner_ready_does_not_mention_for_other_instance(monkeypatch, sent):
    lock = {"instance_id": "i-new", "requested_by_id": "u-1"}
    monkeypatch.setattr(app, "ctl", FakeController(lock=lock))
    app.handler(_runner_event("RunnerReady", instance_id="i-old"), CONTEXT)
    assert "<@" not in _text(sent[0])


def test_runner_ready_is_sent_even_if_lock_read_fails(monkeypatch, sent):
    fake = FakeController()

    def fail(slot):
        raise RuntimeError("boom")

    fake.read_lock = fail
    monkeypatch.setattr(app, "ctl", fake)
    app.handler(_runner_event("RunnerReady", instance_id="i-1"), CONTEXT)
    assert len(sent) == 1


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

    def backup(slot, name, note):
        calls.append((slot, name, note))
        state = {"saved_at": datetime(2026, 10, 24, tzinfo=timezone.utc), "kind": "checkpoint"}
        return {**state, "note": note} if note else state

    fake.backup = backup
    monkeypatch.setattr(app, "ctl", fake)
    app.process_interaction(_command("backup", {"slot": "mc", "name": "before-update"}))
    assert calls == [("mc", "before-update", None)]
    assert "before-update" in _text(sent[0][1])
    assert "checkpoint" in _text(sent[0][1])

    app.process_interaction(_command("backup", {"slot": "mc", "note": " Mod更新前 "}))
    _, name, note = calls[1]
    assert re.fullmatch(r"\d{8}-\d{6}", name)
    assert note == "Mod更新前"
    assert "Mod更新前" in _text(sent[1][1])


def test_backup_error_response(monkeypatch, sent):
    def backup(*_):
        raise ctl.BackupError("同じ名前のバックアップが既にあります。")

    monkeypatch.setattr(app.ctl, "backup", backup)
    app.process_interaction(_command("backup", {"slot": "mc", "name": "test"}))
    assert "同じ名前" in _text(sent[0][1])

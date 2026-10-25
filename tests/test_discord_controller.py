import io
import itertools
import json
from datetime import datetime, timedelta, timezone

import boto3
import controller as ctl
import pytest
from botocore.exceptions import ClientError
from botocore.stub import Stubber
from slot_contract import SlotError


def _client_error(code):
    return ClientError({"Error": {"Code": code, "Message": code}}, "op")


class FakeS3:
    """バージョニング有効なバケットの最小限の模倣。"""

    def __init__(self):
        self.versions = {}  # key -> [(version_id, body)]
        self.ids = itertools.count(1)

    def put_object(self, Bucket, Key, Body, IfNoneMatch=None, **_):
        if IfNoneMatch == "*" and self.versions.get(Key):
            raise _client_error("PreconditionFailed")
        version_id = f"v{next(self.ids)}"
        self.versions.setdefault(Key, []).append((version_id, Body))
        return {"VersionId": version_id}

    def get_object(self, Bucket, Key):
        if not self.versions.get(Key):
            raise _client_error("NoSuchKey")
        version_id, body = self.versions[Key][-1]
        return {"Body": io.BytesIO(body), "VersionId": version_id}

    def delete_object(self, Bucket, Key, VersionId):
        self.versions[Key] = [v for v in self.versions.get(Key, []) if v[0] != VersionId]


class FakeEC2:
    def __init__(self, states=None, failures=()):
        self.states = states or {}
        self.failures = set(failures)  # (market, type, subnet)
        self.launched = []

    def describe_instances(self, InstanceIds):
        state = self.states.get(InstanceIds[0])
        if state is None:
            raise _client_error("InvalidInstanceID.NotFound")
        return {
            "Reservations": [
                {"Instances": [{"InstanceId": InstanceIds[0], "State": {"Name": state}}]}
            ]
        }

    def describe_instance_types(self, InstanceTypes):
        return {
            "InstanceTypes": [
                {"InstanceType": t, "ProcessorInfo": {"SupportedArchitectures": ["arm64"]}}
                for t in InstanceTypes
            ]
        }

    def run_instances(self, **params):
        market = "spot" if "InstanceMarketOptions" in params else "on-demand"
        key = (market, params["InstanceType"], params["SubnetId"])
        self.launched.append(params)
        if key in self.failures:
            raise _client_error("InsufficientInstanceCapacity")
        return {"Instances": [{"InstanceId": f"i-{len(self.launched)}"}]}


def _controller(s3=None, ec2=None):
    return ctl.Controller(
        s3=s3 or FakeS3(),
        ec2=ec2 or FakeEC2(),
        ssm=None,
        bucket="b",
        launch_template_id="lt-1",
        vpc_id="vpc-1",
        subnet_ids=["subnet-a", "subnet-c"],
    )


NOW = datetime(2026, 10, 24, 12, 0, tzinfo=timezone.utc)


@pytest.mark.parametrize(
    ("lock", "state", "stale"),
    [
        ({"instance_id": "i-1"}, "running", False),
        ({"instance_id": "i-1"}, "pending", False),
        ({"instance_id": "i-1"}, "terminated", True),
        ({"instance_id": "i-1"}, None, True),
        (
            {"instance_id": None, "created_at": (NOW - timedelta(minutes=1)).isoformat()},
            None,
            False,
        ),
        ({"instance_id": None, "created_at": (NOW - timedelta(minutes=6)).isoformat()}, None, True),
    ],
)
def test_lock_is_stale(lock, state, stale):
    assert ctl.lock_is_stale(lock, state, NOW) is stale


def test_acquire_lock_blocks_second_start():
    c = _controller()
    c.acquire_lock("mc", "alice")
    with pytest.raises(ctl.AlreadyRunning) as e:
        c.acquire_lock("mc", "bob")
    assert e.value.instance_id is None


def test_record_and_release_lock_leaves_no_versions():
    s3 = FakeS3()
    c = _controller(s3, FakeEC2({"i-1": "running"}))
    version = c.acquire_lock("mc", "alice")
    c.record_instance("mc", version, "i-1")
    assert c.read_lock("mc")[0]["instance_id"] == "i-1"
    with pytest.raises(ctl.AlreadyRunning) as e:
        c.acquire_lock("mc", "bob")
    assert e.value.instance_id == "i-1"

    assert not c.release_lock("mc", "i-other")
    assert c.release_lock("mc", "i-1")
    assert s3.versions["slots/mc/lock"] == []


def test_stale_lock_is_replaced():
    ec2 = FakeEC2({"i-old": "terminated"})
    c = _controller(ec2=ec2)
    version = c.acquire_lock("mc", "alice")
    c.record_instance("mc", version, "i-old")
    c.acquire_lock("mc", "bob")
    lock, _ = c.read_lock("mc")
    assert lock["requested_by"] == "bob"
    assert lock["instance_id"] is None


def test_deleting_old_lock_version_keeps_newer_lock():
    s3 = FakeS3()
    c = _controller(s3)
    old = c.acquire_lock("mc", "alice")
    s3.versions["slots/mc/lock"].append(("v-new", json.dumps({"instance_id": "i-2"}).encode()))
    c.delete_lock_version("mc", old)
    assert c.read_lock("mc") == ({"instance_id": "i-2"}, "v-new")


def test_diff_permissions():
    current = [
        {
            "IpProtocol": "tcp",
            "FromPort": 25565,
            "ToPort": 25565,
            "IpRanges": [{"CidrIp": "0.0.0.0/0"}],
        },
        {"IpProtocol": "tcp", "FromPort": 22, "ToPort": 22, "IpRanges": [{"CidrIp": "0.0.0.0/0"}]},
        {"IpProtocol": "udp", "FromPort": 1, "ToPort": 1, "IpRanges": [{"CidrIp": "10.0.0.0/8"}]},
    ]
    ports = [
        {"proto": "tcp", "from": 25565, "to": 25565},
        {"proto": "udp", "from": 1, "to": 1},
    ]
    revoke, authorize = ctl.diff_permissions(current, ports)
    assert [p["FromPort"] for p in revoke] == [22, 1]
    assert authorize == [
        {"IpProtocol": "udp", "FromPort": 1, "ToPort": 1, "IpRanges": [{"CidrIp": "0.0.0.0/0"}]}
    ]


def test_launch_plan_order():
    plan = ctl.launch_plan(["a", "b"], ["s1", "s2"], ["spot", "on-demand"])
    assert plan[:4] == [
        ("spot", "a", "s1"),
        ("spot", "a", "s2"),
        ("spot", "b", "s1"),
        ("spot", "b", "s2"),
    ]
    assert plan[4] == ("on-demand", "a", "s1")
    assert len(ctl.launch_plan(["a", "b"], ["s1", "s2"], ["spot"])) == 4


@pytest.mark.parametrize(
    ("market", "fallback", "expected"),
    [
        (None, False, ["spot"]),
        (None, True, ["spot", "on-demand"]),
        ("spot", True, ["spot", "on-demand"]),
        ("on-demand", False, ["on-demand"]),
        ("on-demand", True, ["on-demand"]),
    ],
)
def test_launch_markets(market, fallback, expected):
    assert ctl.launch_markets(market, fallback) == expected


def test_launch_on_demand_skips_spot():
    ec2 = FakeEC2()
    config = {**CONFIG, "allow_on_demand_fallback": False}
    result = _controller(ec2=ec2).launch("mc", config, "sg-1", "on-demand")
    assert result["market"] == "on-demand"
    assert len(ec2.launched) == 1
    assert "InstanceMarketOptions" not in ec2.launched[0]


def test_lock_records_requester_id():
    c = _controller(ec2=FakeEC2({"i-1": "running"}))
    version = c.acquire_lock("mc", "alice", "u-1")
    c.record_instance("mc", version, "i-1")
    lock, _ = c.read_lock("mc")
    assert lock["requested_by"] == "alice"
    assert lock["requested_by_id"] == "u-1"
    assert lock["instance_id"] == "i-1"


def test_alive_slots():
    ec2 = boto3.client("ec2", region_name="ap-northeast-1")
    stub = Stubber(ec2)

    def instance(instance_id, state, tags):
        return {
            "InstanceId": instance_id,
            "State": {"Name": state},
            "Tags": [{"Key": k, "Value": v} for k, v in tags.items()],
        }

    stub.add_response(
        "describe_instances",
        {
            "Reservations": [
                {
                    "Instances": [
                        instance("i-1", "running", {"ManagedBy": "spot-play", "Slot": "mc"}),
                        instance("i-2", "pending", {"ManagedBy": "spot-play", "Slot": "valheim"}),
                        instance("i-3", "running", {"ManagedBy": "spot-play"}),
                    ]
                }
            ]
        },
        {
            "Filters": [
                {"Name": "tag:ManagedBy", "Values": ["spot-play"]},
                {"Name": "instance-state-name", "Values": ["pending", "running"]},
            ]
        },
    )
    with stub:
        assert _controller(ec2=ec2).alive_slots() == {"mc": "running", "valheim": "pending"}


def test_common_architecture():
    assert ctl.common_architecture({"a": ["arm64"], "b": ["arm64"]}) == "arm64"
    assert ctl.common_architecture({"a": ["x86_64", "i386"]}) == "x86_64"
    with pytest.raises(SlotError):
        ctl.common_architecture({"a": ["arm64"], "b": ["x86_64"]})


CONFIG = {
    "instance_types": ["m9g.large", "m8g.large"],
    "allow_on_demand_fallback": True,
    "disk_gb": 30,
    "dns": "mc.play.example.org",
}


def test_launch_falls_back_to_next_type_and_on_demand():
    spot_all = {("spot", t, s) for t in CONFIG["instance_types"] for s in ("subnet-a", "subnet-c")}
    ec2 = FakeEC2(failures=spot_all)
    result = _controller(ec2=ec2).launch("mc", CONFIG, "sg-1")
    assert result["market"] == "on-demand"
    assert result["instance_type"] == "m9g.large"
    assert len(ec2.launched) == 5
    params = ec2.launched[-1]
    assert params["ImageId"].endswith("al2023-ami-kernel-default-arm64")
    tags = {t["Key"]: t["Value"] for t in params["TagSpecifications"][0]["Tags"]}
    assert tags["ManagedBy"] == "spot-play"
    assert tags["DnsName"] == "mc.play.example.org"


def test_launch_without_fallback_raises():
    spot_all = {("spot", t, s) for t in CONFIG["instance_types"] for s in ("subnet-a", "subnet-c")}
    ec2 = FakeEC2(failures=spot_all)
    with pytest.raises(ctl.LaunchError):
        _controller(ec2=ec2).launch("mc", {**CONFIG, "allow_on_demand_fallback": False}, "sg-1")


def test_malformed_instance_id_in_lock_is_stale():
    class MalformedEC2(FakeEC2):
        def describe_instances(self, InstanceIds):
            raise _client_error("InvalidInstanceID.Malformed")

    c = _controller(ec2=MalformedEC2())
    version = c.acquire_lock("mc", "alice")
    c.record_instance("mc", version, "i-bad")
    c.acquire_lock("mc", "bob")
    assert c.read_lock("mc")[0]["requested_by"] == "bob"


HEAD = {
    "LastModified": NOW,
    "ContentLength": 123,
    "VersionId": "source-v1",
    "Metadata": {"kind": "checkpoint", "clean": "false"},
}


def _backup_controller(monkeypatch):
    s3 = boto3.client("s3")
    c = _controller(s3=s3)
    monkeypatch.setattr(c, "load_slot", lambda _: {})
    return c, Stubber(s3)


def _copy_params(**directive):
    return {
        "Bucket": "b",
        "Key": "backups/mc/test/state.tar.zst",
        "CopySource": {"Bucket": "b", "Key": "slots/mc/state.tar.zst", "VersionId": "source-v1"},
        "IfNoneMatch": "*",
        "TaggingDirective": "REPLACE",
        **(directive or {"MetadataDirective": "COPY"}),
    }


def test_backup_note_is_added_to_original_metadata(monkeypatch):
    c, stub = _backup_controller(monkeypatch)
    stub.add_response("head_object", {**HEAD, "ContentType": "application/zstd"})
    expected = _copy_params(
        MetadataDirective="REPLACE",
        Metadata={"kind": "checkpoint", "clean": "false", "note": "Mod%E6%9B%B4%E6%96%B0%E5%89%8D"},
        ContentType="application/zstd",
    )
    stub.add_response("copy_object", {"VersionId": "backup-v1"}, expected)
    with stub:
        result = c.backup("mc", "test", "Mod更新前")
    assert result["note"] == "Mod更新前"
    assert result["kind"] == "checkpoint"
    stub.assert_no_pending_responses()


def test_backup_pins_source_version_and_preserves_metadata(monkeypatch):
    c, stub = _backup_controller(monkeypatch)
    stub.add_response("head_object", HEAD, {"Bucket": "b", "Key": "slots/mc/state.tar.zst"})
    stub.add_response("copy_object", {"VersionId": "backup-v1"}, _copy_params())
    with stub:
        result = c.backup("mc", "test")
    assert result == {
        "key": "backups/mc/test/state.tar.zst",
        "version_id": "backup-v1",
        "saved_at": NOW,
        "kind": "checkpoint",
        "clean": "false",
    }
    stub.assert_no_pending_responses()


@pytest.mark.parametrize("code", ["PreconditionFailed", "ConditionalRequestConflict"])
def test_backup_conflict_is_reported(monkeypatch, code):
    c, stub = _backup_controller(monkeypatch)
    stub.add_response("head_object", HEAD)
    stub.add_client_error("copy_object", code, expected_params=_copy_params())
    with stub, pytest.raises(ctl.BackupError):
        c.backup("mc", "test")


@pytest.mark.parametrize("name", ["", "../x", "A", "a/b", "a_b"])
def test_backup_rejects_invalid_name_before_copy(monkeypatch, name):
    c, stub = _backup_controller(monkeypatch)
    with stub, pytest.raises(ctl.BackupError):
        c.backup("mc", name)


def test_backup_missing_state(monkeypatch):
    c, stub = _backup_controller(monkeypatch)
    stub.add_client_error("head_object", "404")
    with stub, pytest.raises(ctl.BackupError, match="stateがありません"):
        c.backup("mc", "test")


def test_backup_rejects_large_state(monkeypatch):
    c, stub = _backup_controller(monkeypatch)
    stub.add_response("head_object", {**HEAD, "ContentLength": ctl.MAX_COPY_BYTES + 1})
    with stub, pytest.raises(ctl.BackupError, match="5GiB"):
        c.backup("mc", "test")


def test_backup_does_not_hide_permission_errors(monkeypatch):
    c, stub = _backup_controller(monkeypatch)
    stub.add_client_error("head_object", "AccessDenied")
    with stub, pytest.raises(ClientError):
        c.backup("mc", "test")

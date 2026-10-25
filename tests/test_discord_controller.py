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


# (アーキテクチャ, vCPU, メモリGiB, 追加の情報)。ここにないタイプはInvalidInstanceType
INSTANCE_TYPES = {
    "m9g.large": (["arm64"], 2, 8, {}),
    "m8g.large": (["arm64"], 2, 8, {}),
    "m8g.xlarge": (["arm64"], 4, 16, {}),
    "m8g.4xlarge": (["arm64"], 16, 64, {}),
    "r8g.2xlarge": (["arm64"], 8, 64, {}),
    "r8g.4xlarge": (["arm64"], 16, 128, {}),
    "m8a.xlarge": (["x86_64"], 4, 16, {}),
    "g5g.xlarge": (["arm64"], 4, 8, {"GpuInfo": {}}),
}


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
        if any(t not in INSTANCE_TYPES for t in InstanceTypes):
            raise _client_error("InvalidInstanceType")
        infos = []
        for t in InstanceTypes:
            archs, vcpus, memory_gib, extra = INSTANCE_TYPES[t]
            infos.append(
                {
                    "InstanceType": t,
                    "ProcessorInfo": {"SupportedArchitectures": archs},
                    "VCpuInfo": {"DefaultVCpus": vcpus},
                    "MemoryInfo": {"SizeInMiB": memory_gib * 1024},
                    **extra,
                }
            )
        return {"InstanceTypes": infos}

    def run_instances(self, **params):
        market = "spot" if "InstanceMarketOptions" in params else "on-demand"
        key = (market, params["InstanceType"], params["SubnetId"])
        self.launched.append(params)
        if key in self.failures:
            raise _client_error("InsufficientInstanceCapacity")
        instance = {
            "InstanceId": f"i-{len(self.launched)}",
            "Placement": {"AvailabilityZone": params["SubnetId"].replace("subnet", "az")},
            "LaunchTime": NOW,
        }
        return {"Instances": [instance]}


def _controller(s3=None, ec2=None):
    return ctl.Controller(
        s3=s3 or FakeS3(),
        ec2=ec2 or FakeEC2(),
        ssm=None,
        bucket="b",
        launch_template_id="lt-1",
        vpc_id="vpc-1",
        subnet_ids=["subnet-a", "subnet-c"],
        max_vcpus=8,
        max_memory_gib=64,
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


def test_launch_with_instance_type_tries_only_that_type():
    failures = {
        (m, "r8g.2xlarge", s) for m in ("spot", "on-demand") for s in ("subnet-a", "subnet-c")
    }
    ec2 = FakeEC2(failures=failures)
    with pytest.raises(ctl.LaunchError):
        _controller(ec2=ec2).launch("mc", CONFIG, "sg-1", override_type="r8g.2xlarge")
    assert {p["InstanceType"] for p in ec2.launched} == {"r8g.2xlarge"}
    assert len(ec2.launched) == 4


@pytest.mark.parametrize("instance_type", ["m8g.xlarge", "r8g.2xlarge"])
def test_check_requested_types_accepts(instance_type):
    _controller().check_requested_types(CONFIG["instance_types"], [instance_type])


@pytest.mark.parametrize(
    ("requested", "message"),
    [
        (["m8g.4xlarge"], "上限"),
        (["r8g.4xlarge"], "上限"),
        (["g5g.xlarge"], "アクセラレータ"),
        (["m8a.xlarge"], "arm64"),
        (["m8g.xlarge", "m8a.xlarge"], "arm64"),
        (["nope.large"], "存在しない"),
    ],
)
def test_check_requested_types_rejects(requested, message):
    with pytest.raises(ctl.InstanceTypeError, match=message):
        _controller().check_requested_types(CONFIG["instance_types"], requested)


def _type_info(name, vcpus, memory_gib, archs=("arm64",), current=True, **extra):
    return {
        "InstanceType": name,
        "CurrentGeneration": current,
        "ProcessorInfo": {"SupportedArchitectures": list(archs)},
        "VCpuInfo": {"DefaultVCpus": vcpus},
        "MemoryInfo": {"SizeInMiB": memory_gib * 1024},
        **extra,
    }


def _suggest_stub(patterns, offered, described, infos):
    ec2 = boto3.client("ec2", region_name="ap-northeast-1")
    stub = Stubber(ec2)
    stub.add_response(
        "describe_instance_type_offerings",
        {"InstanceTypeOfferings": [{"InstanceType": n} for n in offered]},
        {"Filters": [{"Name": "instance-type", "Values": patterns}], "MaxResults": 1000},
    )
    stub.add_response(
        "describe_instance_types", {"InstanceTypes": infos}, {"InstanceTypes": described}
    )
    return ec2, stub


def test_suggest_instance_types_filters_and_sorts(monkeypatch):
    offered = [
        "m7g.large",
        "m8g.large",
        "m8g.2xlarge",
        "m8g.4xlarge",
        "m8g.metal-24xl",
        "m8a.large",
    ]
    infos = [
        _type_info("m8g.large", 2, 8),
        _type_info("m8g.2xlarge", 8, 32),
        _type_info("m7g.large", 2, 8),
        _type_info("m8a.large", 2, 8, archs=("x86_64",)),
    ]
    # 4xlarge（16 vCPU見込み）とmetalは詳細を取る前に除き、新しい世代から並べる
    described = ["m8a.large", "m8g.large", "m8g.2xlarge", "m7g.large"]
    ec2, stub = _suggest_stub(["m*"], offered, described, infos)
    c = _controller(ec2=ec2)
    monkeypatch.setattr(c, "architecture", lambda types: "arm64")
    with stub:
        result = c.suggest_instance_types(["m9g.large"], "m")
    assert [i["InstanceType"] for i in result] == ["m8g.large", "m8g.2xlarge", "m7g.large"]
    stub.assert_no_pending_responses()


def test_suggest_instance_types_excludes_limits_and_previous_generation():
    infos = [
        _type_info("r8g.2xlarge", 8, 64),
        _type_info("x8g.2xlarge", 8, 128),
        _type_info("g5g.xlarge", 4, 8, GpuInfo={"Gpus": []}),
        _type_info("a1.large", 2, 4, current=False),
    ]
    names = [i["InstanceType"] for i in infos]
    ec2, stub = _suggest_stub(["x*"], names, sorted(names, key=ctl.instance_type_order), infos)
    with stub:
        result = _controller(ec2=ec2).suggest_instance_types(None, "x")
    assert [i["InstanceType"] for i in result] == ["r8g.2xlarge"]


def test_suggest_instance_types_uses_slot_families_when_empty(monkeypatch):
    infos = [_type_info("m9g.xlarge", 4, 16)]
    ec2, stub = _suggest_stub(["m8g.*", "m9g.*"], ["m9g.xlarge"], ["m9g.xlarge"], infos)
    c = _controller(ec2=ec2)
    monkeypatch.setattr(c, "architecture", lambda types: "arm64")
    with stub:
        result = c.suggest_instance_types(["m9g.xlarge", "m8g.xlarge", "m9g.large"], "")
    assert [i["InstanceType"] for i in result] == ["m9g.xlarge"]


@pytest.mark.parametrize(
    ("slot_types", "typed"), [(None, ""), (["m9g.large"], "m8g*"), (None, "a,b")]
)
def test_suggest_instance_types_without_query(slot_types, typed):
    # EC2を呼ばない（FakeEC2にはページネーターがない）
    assert _controller().suggest_instance_types(slot_types, typed) == []


@pytest.mark.parametrize(
    ("name", "vcpus"),
    [
        ("m8g.medium", 1),
        ("m8g.large", 2),
        ("m8g.xlarge", 4),
        ("m8g.12xlarge", 48),
        ("u-6tb1.metal", None),
    ],
)
def test_estimated_vcpus(name, vcpus):
    assert ctl.estimated_vcpus(name) == vcpus


class SlotJsonS3(FakeS3):
    """slot.jsonのETagとIfMatchを模倣する。"""

    def get_object(self, Bucket, Key):
        response = super().get_object(Bucket, Key)
        return {**response, "ETag": f'"{response["VersionId"]}"'}

    def put_object(self, Bucket, Key, Body, IfMatch=None, **kw):
        if IfMatch is not None and IfMatch != f'"{self.versions[Key][-1][0]}"':
            raise _client_error("PreconditionFailed")
        return super().put_object(Bucket, Key, Body, **kw)


SLOT_JSON = '{"instance_types": ["m9g.large"], "dns": "mc.play.example.org", "ports": []}'


def test_update_instance_types_keeps_other_fields():
    s3 = SlotJsonS3()
    s3.put_object("b", "slots/mc/slot.json", SLOT_JSON.encode())
    result = _controller(s3).update_instance_types("mc", ["m8g.xlarge", "m9g.large"])
    assert result["old"] == ["m9g.large"]
    assert result["new"] == ["m8g.xlarge", "m9g.large"]
    body = s3.versions["slots/mc/slot.json"][-1][1].decode()
    # 既定値（disk_gb・lifecycleなど）を書き足さない
    assert json.loads(body) == {
        "instance_types": ["m8g.xlarge", "m9g.large"],
        "dns": "mc.play.example.org",
        "ports": [],
    }
    assert body.endswith("\n")


def test_update_instance_types_rejects_other_architecture():
    s3 = SlotJsonS3()
    s3.put_object("b", "slots/mc/slot.json", SLOT_JSON.encode())
    with pytest.raises(ctl.InstanceTypeError):
        _controller(s3).update_instance_types("mc", ["m8a.xlarge"])
    assert len(s3.versions["slots/mc/slot.json"]) == 1


def test_update_instance_types_detects_concurrent_update():
    class RacingS3(SlotJsonS3):
        def get_object(self, Bucket, Key):
            response = super().get_object(Bucket, Key)
            # 読み込んだ直後に別の更新が入る
            FakeS3.put_object(self, Bucket, Key, SLOT_JSON.encode())
            return response

    s3 = RacingS3()
    s3.put_object("b", "slots/mc/slot.json", SLOT_JSON.encode())
    with pytest.raises(ctl.UpdateConflict):
        _controller(s3).update_instance_types("mc", ["m8g.xlarge"])


def test_update_instance_types_missing_slot():
    with pytest.raises(ctl.SlotNotFound):
        _controller(SlotJsonS3()).update_instance_types("mc", ["m8g.xlarge"])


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


SOURCE_METADATA = {
    "kind": "checkpoint",
    "clean": "false",
    "source-saved-at": NOW.isoformat(),
    "source-version-id": "source-v1",
}


def _copy_params(metadata=None, content_type="binary/octet-stream"):
    return {
        "Bucket": "b",
        "Key": "backups/mc/test/state.tar.zst",
        "CopySource": {"Bucket": "b", "Key": "slots/mc/state.tar.zst", "VersionId": "source-v1"},
        "IfNoneMatch": "*",
        "MetadataDirective": "REPLACE",
        "Metadata": metadata or SOURCE_METADATA,
        "ContentType": content_type,
        "TaggingDirective": "REPLACE",
    }


def test_backup_note_is_added_to_original_metadata(monkeypatch):
    c, stub = _backup_controller(monkeypatch)
    stub.add_response("head_object", {**HEAD, "ContentType": "application/zstd"})
    expected = _copy_params(
        {**SOURCE_METADATA, "note": "Mod%E6%9B%B4%E6%96%B0%E5%89%8D"}, "application/zstd"
    )
    stub.add_response("copy_object", {"VersionId": "backup-v1"}, expected)
    with stub:
        result = c.backup("mc", "test", "Mod更新前")
    assert result["note"] == "Mod更新前"
    assert result["kind"] == "checkpoint"
    stub.assert_no_pending_responses()


def test_backup_pins_source_version_and_records_source(monkeypatch):
    c, stub = _backup_controller(monkeypatch)
    # Runnerが付けない値は引き継がない
    head = {**HEAD, "Metadata": {**HEAD["Metadata"], "unexpected": "x"}}
    stub.add_response("head_object", head, {"Bucket": "b", "Key": "slots/mc/state.tar.zst"})
    stub.add_response("copy_object", {"VersionId": "backup-v1"}, _copy_params())
    with stub:
        result = c.backup("mc", "test")
    assert result["key"] == "backups/mc/test/state.tar.zst"
    assert result["version_id"] == "backup-v1"
    assert result["saved_at"] == NOW
    assert result["kind"] == "checkpoint"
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

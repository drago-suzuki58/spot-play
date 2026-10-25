import io
import itertools
import json
from datetime import datetime, timedelta, timezone

import controller as ctl
import pytest
from botocore.exceptions import ClientError

T0 = datetime(2026, 10, 25, 3, 0, tzinfo=timezone.utc)


def _error(code):
    return ClientError({"Error": {"Code": code, "Message": code}}, "op")


class VersionedS3:
    """Versioningを有効にしたバケットの模倣。版ごとに本文・メタデータ・ETagを持つ。"""

    def __init__(self):
        self.objects = {}  # key -> [version dict]（末尾が現行）
        self.ids = itertools.count(1)
        self.clock = itertools.count()
        self.before_copy = None

    def _put(self, key, body, metadata=None, content_type="binary/octet-stream"):
        n = next(self.ids)
        version = {
            "VersionId": f"v{n}",
            "ETag": f'"etag{n}"',
            "Body": body,
            "Metadata": dict(metadata or {}),
            "ContentType": content_type,
            "LastModified": T0 + timedelta(minutes=next(self.clock)),
        }
        self.objects.setdefault(key, []).append(version)
        return version

    def _version(self, key, version_id=None):
        versions = self.objects.get(key) or []
        if version_id is None:
            return versions[-1] if versions else None
        return next((v for v in versions if v["VersionId"] == version_id), None)

    def _check(self, key, IfMatch=None, IfNoneMatch=None):
        current = self._version(key)
        if IfNoneMatch == "*" and current:
            raise _error("PreconditionFailed")
        if IfMatch is not None and (current is None or current["ETag"] != IfMatch):
            raise _error("PreconditionFailed")

    # lock用
    def put_object(self, Bucket, Key, Body, IfNoneMatch=None, IfMatch=None, **_):
        self._check(Key, IfMatch, IfNoneMatch)
        return {"VersionId": self._put(Key, Body)["VersionId"]}

    def get_object(self, Bucket, Key):
        version = self._version(Key)
        if version is None:
            raise _error("NoSuchKey")
        return {"Body": io.BytesIO(version["Body"]), "VersionId": version["VersionId"]}

    def delete_object(self, Bucket, Key, VersionId):
        self.objects[Key] = [v for v in self.objects.get(Key, []) if v["VersionId"] != VersionId]

    def head_object(self, Bucket, Key, VersionId=None):
        version = self._version(Key, VersionId)
        if version is None:
            raise _error("404")
        return {
            "VersionId": version["VersionId"],
            "ETag": version["ETag"],
            "Metadata": dict(version["Metadata"]),
            "ContentType": version["ContentType"],
            "ContentLength": len(version["Body"]),
            "LastModified": version["LastModified"],
        }

    def copy_object(
        self,
        Bucket,
        Key,
        CopySource,
        MetadataDirective,
        Metadata,
        ContentType,
        TaggingDirective,
        IfMatch=None,
        IfNoneMatch=None,
    ):
        if self.before_copy:
            hook, self.before_copy = self.before_copy, None
            hook()
        source = self._version(CopySource["Key"], CopySource["VersionId"])
        assert source is not None and MetadataDirective == "REPLACE"
        self._check(Key, IfMatch, IfNoneMatch)
        return {"VersionId": self._put(Key, source["Body"], Metadata, ContentType)["VersionId"]}

    def get_paginator(self, name):
        objects = self.objects

        class Paginator:
            def paginate(self, Bucket, Prefix):
                matched = {k: v for k, v in objects.items() if k.startswith(Prefix) and v}
                if name == "list_objects_v2":
                    contents = [
                        {
                            "Key": k,
                            "LastModified": v[-1]["LastModified"],
                            "Size": len(v[-1]["Body"]),
                        }
                        for k, v in matched.items()
                    ]
                    yield {"Contents": contents}
                else:
                    yield {
                        "Versions": [
                            {
                                "Key": k,
                                "VersionId": version["VersionId"],
                                "LastModified": version["LastModified"],
                                "Size": len(version["Body"]),
                                "IsLatest": version is versions[-1],
                            }
                            for k, versions in matched.items()
                            for version in versions
                        ]
                    }

        return Paginator()


class NoInstances:
    def describe_instances(self, InstanceIds):
        raise _error("InvalidInstanceID.NotFound")


class RunningInstance:
    def describe_instances(self, InstanceIds):
        instance = {"InstanceId": InstanceIds[0], "State": {"Name": "running"}}
        return {"Reservations": [{"Instances": [instance]}]}


STATE = "slots/mc/state.tar.zst"
SLOT_JSON = '{"instance_types": ["m9g.large"], "dns": "mc.example.org", "ports": []}'


def _setup(ec2=None):
    s3 = VersionedS3()
    s3._put("slots/mc/slot.json", SLOT_JSON.encode())
    c = ctl.Controller(
        s3=s3,
        ec2=ec2 or NoInstances(),
        ssm=None,
        bucket="b",
        launch_template_id="lt",
        vpc_id="vpc",
        subnet_ids=["subnet-a"],
        max_vcpus=8,
        max_memory_gib=64,
    )
    return c, s3


def _save_state(s3, body, kind="final"):
    return s3._put(STATE, body, {"kind": kind, "clean": "true", "instance-id": "i-1"})


def _body(s3, key, version_id=None):
    return s3._version(key, version_id)["Body"]


def test_backup_records_source_and_lists_newest_first():
    c, s3 = _setup()
    first = _save_state(s3, b"world-1")
    c.backup("mc", "before-update", "Mod更新前")
    _save_state(s3, b"world-2", kind="checkpoint")
    c.backup("mc", "after-update")
    # 以前の形式（元の保存時刻なし）のバックアップ
    s3._put("backups/mc/legacy/state.tar.zst", b"old", {"kind": "final"})

    backups = c.list_backups("mc")
    assert [b["name"] for b in backups] == ["legacy", "after-update", "before-update"]
    before = backups[2]
    assert before["saved_at"] == first["LastModified"]
    assert before["kind"] == "final" and before["note"] == "Mod更新前"
    assert backups[0]["saved_at"] is None
    assert [b["name"] for b in c.list_backups("mc", details=False)] == [
        "legacy",
        "after-update",
        "before-update",
    ]


def test_list_state_versions():
    c, s3 = _setup()
    _save_state(s3, b"1")
    _save_state(s3, b"22", kind="checkpoint")
    versions = c.list_state_versions("mc")
    assert [(v["size"], v["kind"], v["is_latest"]) for v in versions] == [
        (2, "checkpoint", True),
        (1, "final", False),
    ]


def test_restore_named_backup_saves_current_state_first():
    c, s3 = _setup()
    _save_state(s3, b"good")
    c.backup("mc", "good")
    _save_state(s3, b"broken", kind="checkpoint")

    result = c.restore("mc", "backup:good", "alice", "pre-restore-1")
    assert _body(s3, STATE) == b"good"
    assert _body(s3, "backups/mc/pre-restore-1/state.tar.zst") == b"broken"
    assert result["pre_restore"]["name"] == "pre-restore-1"
    metadata = s3._version(STATE)["Metadata"]
    # 復元元のRunnerのメタデータを引き継ぎ、復元元を残す
    assert metadata == {
        "kind": "final",
        "clean": "true",
        "instance-id": "i-1",
        "restored-from": "backup:good",
    }
    pre = s3._version("backups/mc/pre-restore-1/state.tar.zst")["Metadata"]
    assert pre["kind"] == "checkpoint"
    # lockは版も残さず消える
    assert s3.objects["slots/mc/lock"] == []


def test_restore_previous_version():
    c, s3 = _setup()
    old = _save_state(s3, b"old")
    _save_state(s3, b"new")
    c.restore("mc", f"version:{old['VersionId']}", "alice", "pre-restore-1")
    assert _body(s3, STATE) == b"old"
    assert _body(s3, "backups/mc/pre-restore-1/state.tar.zst") == b"new"


def test_restore_without_current_state_creates_it():
    c, s3 = _setup()
    s3._put("backups/mc/seed/state.tar.zst", b"seed", {"kind": "final"})
    result = c.restore("mc", "backup:seed", "alice", "pre-restore-1")
    assert _body(s3, STATE) == b"seed"
    assert result["pre_restore"] is None


def test_restore_rejects_current_version():
    c, s3 = _setup()
    current = _save_state(s3, b"now")
    with pytest.raises(ctl.RestoreError, match="現在のstate"):
        c.restore("mc", f"version:{current['VersionId']}", "alice", "pre-restore-1")
    assert "backups/mc/pre-restore-1/state.tar.zst" not in s3.objects
    assert s3.objects["slots/mc/lock"] == []


@pytest.mark.parametrize("source", ["backup:missing", "backup:../x", "version:nope", "x:y", ""])
def test_restore_rejects_unknown_source(source):
    c, s3 = _setup()
    _save_state(s3, b"now")
    with pytest.raises(ctl.RestoreError):
        c.restore("mc", source, "alice", "pre-restore-1")
    assert "slots/mc/lock" not in s3.objects


def test_restore_refuses_while_running():
    c, s3 = _setup(RunningInstance())
    _save_state(s3, b"now")
    s3._put("backups/mc/good/state.tar.zst", b"good", {"kind": "final"})
    s3._put("slots/mc/lock", json.dumps({"instance_id": "i-1"}).encode())
    with pytest.raises(ctl.AlreadyRunning):
        c.restore("mc", "backup:good", "alice", "pre-restore-1")
    assert _body(s3, STATE) == b"now"


def test_restore_conflict_keeps_newer_state():
    c, s3 = _setup()
    _save_state(s3, b"now")
    s3._put("backups/mc/good/state.tar.zst", b"good", {"kind": "final"})

    def concurrent_save():
        # 自動バックアップのコピーの直前は何もせず、復元のコピーの直前にstateが更新される
        s3.before_copy = lambda: _save_state(s3, b"newer")

    s3.before_copy = concurrent_save
    with pytest.raises(ctl.RestoreError, match="更新されました"):
        c.restore("mc", "backup:good", "alice", "pre-restore-1")
    assert _body(s3, STATE) == b"newer"
    assert s3.objects["slots/mc/lock"] == []


def test_lock_during_restore_reports_purpose():
    c, _ = _setup()
    c.acquire_lock("mc", "alice", purpose="restore")
    with pytest.raises(ctl.AlreadyRunning) as e:
        c.acquire_lock("mc", "bob")
    assert e.value.purpose == "restore" and e.value.instance_id is None

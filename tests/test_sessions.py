import io
import json
from datetime import datetime, timezone

import pytest
from botocore.exceptions import ClientError
from sessions import Sessions, session_key


class FakeS3:
    """ETagとIfMatch / IfNoneMatchを模倣する。"""

    def __init__(self):
        self.objects = {}  # key -> (etag, body)
        self.version = 0
        self.before_put = None

    def _error(self, code):
        return ClientError({"Error": {"Code": code, "Message": code}}, "PutObject")

    def put_object(self, Bucket, Key, Body, IfMatch=None, IfNoneMatch=None, **_):
        if self.before_put:
            hook, self.before_put = self.before_put, None
            hook()
        if IfNoneMatch == "*" and Key in self.objects:
            raise self._error("PreconditionFailed")
        if IfMatch is not None and self.objects.get(Key, (None,))[0] != IfMatch:
            raise self._error("PreconditionFailed")
        self.version += 1
        self.objects[Key] = (f'"{self.version}"', Body)
        return {"ETag": f'"{self.version}"'}

    def get_object(self, Bucket, Key):
        etag, body = self.objects[Key]
        return {"Body": io.BytesIO(body), "ETag": etag}

    def get_paginator(self, name):
        assert name == "list_objects_v2"
        objects = self.objects

        class Paginator:
            def paginate(self, Bucket, Prefix):
                keys = [k for k in objects if k.startswith(Prefix)]
                yield {"Contents": [{"Key": k} for k in keys]}

        return Paginator()


def _record(instance_id, launched_at, slot="mc"):
    return {"slot": slot, "instance_id": instance_id, "launched_at": launched_at.isoformat()}


OCT = datetime(2026, 10, 25, 3, 0, 5, tzinfo=timezone.utc)
SEP = datetime(2026, 9, 30, 23, 0, tzinfo=timezone.utc)


def test_session_key_is_sortable_by_launch_time():
    assert session_key("mc", OCT, "i-1") == "sessions/mc/20261025T030005Z-i-1.json"


def test_create_refuses_to_overwrite():
    store = Sessions(FakeS3(), "b")
    store.create(_record("i-1", OCT))
    with pytest.raises(ClientError):
        store.create(_record("i-1", OCT))


def test_latest_and_month():
    store = Sessions(FakeS3(), "b")
    store.create(_record("i-1", SEP))
    store.create(_record("i-2", OCT))
    store.create(_record("i-3", OCT, slot="valheim"))
    assert [r["instance_id"] for r in store.latest("mc", 5)] == ["i-2", "i-1"]
    assert [r["instance_id"] for r in store.latest("mc", 1)] == ["i-2"]
    assert sorted(r["instance_id"] for r in store.month("202610")) == ["i-2", "i-3"]
    assert store.get("mc", "i-1")["launched_at"] == SEP.isoformat()
    assert store.get("mc", "i-missing") is None


def test_update_retries_on_conflict():
    s3 = FakeS3()
    store = Sessions(s3, "b")
    store.create(_record("i-1", OCT))
    key = session_key("mc", OCT, "i-1")

    def concurrent_update():
        _, body = s3.objects[key]
        s3.objects[key] = ('"other"', json.dumps({**json.loads(body), "ready_at": "x"}).encode())

    s3.before_put = concurrent_update
    updated = store.update("mc", "i-1", lambda r: {**r, "saved_at": "y"})
    # 並行した更新を消さずに、読み直してから書き込む
    assert updated["ready_at"] == "x" and updated["saved_at"] == "y"
    assert json.loads(s3.objects[key][1]) == updated


def test_update_missing_session():
    assert Sessions(FakeS3(), "b").update("mc", "i-1", lambda r: r) is None

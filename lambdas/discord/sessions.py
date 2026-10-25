"""稼働ごとの記録。s3://…/sessions/<slot>/<起動時刻UTC>-<instance_id>.json

discord Lambdaだけが書く。起動時に作成し、Runnerイベントと終了イベントで更新する。
イベントは並行して届くことがあるため、更新はETagのIfMatch付きで行い、競合したら読み直す。
"""

from __future__ import annotations

import json
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone

from botocore.exceptions import ClientError

PREFIX = "sessions/"
UPDATE_ATTEMPTS = 3
READ_WORKERS = 16
CONFLICT = ("PreconditionFailed", "ConditionalRequestConflict")


def session_key(slot: str, launched_at: datetime, instance_id: str) -> str:
    stamp = launched_at.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    return f"{PREFIX}{slot}/{stamp}-{instance_id}.json"


def parse_time(value: str | None) -> datetime | None:
    return datetime.fromisoformat(value) if value else None


class Sessions:
    def __init__(self, s3, bucket: str) -> None:
        self.s3 = s3
        self.bucket = bucket

    def create(self, record: dict) -> str:
        key = session_key(record["slot"], parse_time(record["launched_at"]), record["instance_id"])
        self.s3.put_object(
            Bucket=self.bucket,
            Key=key,
            Body=json.dumps(record).encode(),
            ContentType="application/json",
            IfNoneMatch="*",
        )
        return key

    def keys(self, prefix: str) -> list[str]:
        """prefix以下のキーを古い順に返す（キーは起動時刻順に並ぶ）。"""
        paginator = self.s3.get_paginator("list_objects_v2")
        keys = []
        for page in paginator.paginate(Bucket=self.bucket, Prefix=prefix):
            keys += [o["Key"] for o in page.get("Contents", [])]
        return sorted(keys)

    def find_key(self, slot: str, instance_id: str) -> str | None:
        suffix = f"-{instance_id}.json"
        for key in reversed(self.keys(f"{PREFIX}{slot}/")):
            if key.endswith(suffix):
                return key
        return None

    def _read(self, key: str) -> tuple[dict, str]:
        response = self.s3.get_object(Bucket=self.bucket, Key=key)
        return json.loads(response["Body"].read()), response["ETag"]

    def read_many(self, keys: list[str]) -> list[dict]:
        if not keys:
            return []
        with ThreadPoolExecutor(max_workers=min(READ_WORKERS, len(keys))) as pool:
            return [record for record, _ in pool.map(self._read, keys)]

    def get(self, slot: str, instance_id: str) -> dict | None:
        key = self.find_key(slot, instance_id)
        return self._read(key)[0] if key else None

    def latest(self, slot: str, count: int) -> list[dict]:
        """新しい順に最大count件。"""
        return list(reversed(self.read_many(self.keys(f"{PREFIX}{slot}/")[-count:])))

    def month(self, month: str) -> list[dict]:
        """起動時刻（UTC）がその月（YYYYMM）の記録。全Slot分。"""
        keys = [k for k in self.keys(PREFIX) if k.split("/")[2].startswith(month)]
        return self.read_many(keys)

    def update(self, slot: str, instance_id: str, change) -> dict | None:
        """change(record)で書き換える。記録がなければNone。"""
        key = self.find_key(slot, instance_id)
        if key is None:
            return None
        for _ in range(UPDATE_ATTEMPTS):
            record, etag = self._read(key)
            updated = change(dict(record))
            try:
                self.s3.put_object(
                    Bucket=self.bucket,
                    Key=key,
                    Body=json.dumps(updated).encode(),
                    ContentType="application/json",
                    IfMatch=etag,
                )
            except ClientError as e:
                if e.response["Error"]["Code"] in CONFLICT:
                    continue
                raise
            return updated
        raise RuntimeError(f"could not update session {key}")

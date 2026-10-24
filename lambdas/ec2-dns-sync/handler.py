"""EC2のタグに従ってCloudflareのAレコードを作成・削除する。

EventBridgeのEC2 Instance State-change Notificationで起動する。
対象はタグ DnsName を持つインスタンスだけ。レコードのcommentに所有インスタンスを記録し、
削除は所有者が一致する場合だけ行う。ec2-dns-syncが管理していない既存レコードは変更しない。
"""

from __future__ import annotations

import json
import logging
import os
import time
import urllib.error
import urllib.parse
import urllib.request

import boto3
from botocore.exceptions import ClientError

ZONE_ID = os.environ["CLOUDFLARE_ZONE_ID"]
TOKEN_PARAMETER = os.environ["TOKEN_PARAMETER"]
NAME_TAG = os.environ.get("DNS_NAME_TAG", "DnsName")
TTL_TAG = os.environ.get("DNS_TTL_TAG", "DnsTtl")
DEFAULT_TTL = 60
OWNER_PREFIX = "managed-by=ec2-dns-sync;"
IP_WAIT_SECONDS = 30
IP_POLL_SECONDS = 5

logger = logging.getLogger()
logger.setLevel(logging.INFO)

ec2 = boto3.client("ec2")
ssm = boto3.client("ssm")
_token: str | None = None


def owner_of(instance_id: str) -> str:
    return f"{OWNER_PREFIX}instance={instance_id}"


# --- Cloudflare ---


def token() -> str:
    global _token
    if _token is None:
        response = ssm.get_parameter(Name=TOKEN_PARAMETER, WithDecryption=True)
        _token = response["Parameter"]["Value"]
    return _token


def cloudflare(method: str, path: str = "", body: dict | None = None, query: dict | None = None):
    url = f"https://api.cloudflare.com/client/v4/zones/{ZONE_ID}/dns_records{path}"
    if query:
        url += "?" + urllib.parse.urlencode(query)
    request = urllib.request.Request(
        url,
        method=method,
        data=json.dumps(body).encode() if body is not None else None,
        headers={"Authorization": f"Bearer {token()}", "Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            data = json.load(response)
    except urllib.error.HTTPError as e:
        raise RuntimeError(f"cloudflare {method} {path}: {e.code} {e.read().decode()}") from e
    if not data.get("success"):
        raise RuntimeError(f"cloudflare {method} {path}: {data.get('errors')}")
    return data["result"]


def find_records(name: str) -> list[dict]:
    return cloudflare("GET", query={"type": "A", "name": name})


def upsert(name: str, ip: str, ttl: int, owner: str) -> str:
    """Aレコードを作成・更新する。管理外の既存レコードがあれば何もしない。"""
    records = find_records(name)
    body = {
        "type": "A",
        "name": name,
        "content": ip,
        "ttl": ttl,
        "proxied": False,
        "comment": owner,
    }
    if not records:
        cloudflare("POST", body=body)
        logger.info("created %s -> %s (%s)", name, ip, owner)
        return "created"
    if len(records) > 1:
        logger.warning("multiple A records for %s; updating the first one", name)
    record = records[0]
    if not (record.get("comment") or "").startswith(OWNER_PREFIX):
        logger.error("A record for %s is not managed by ec2-dns-sync; leaving it as is", name)
        return "skipped_unmanaged"
    cloudflare("PUT", f"/{record['id']}", body=body)
    logger.info("updated %s -> %s (%s)", name, ip, owner)
    return "updated"


def delete(name: str, owner: str) -> str:
    """所有者が一致するAレコードだけを削除する。"""
    deleted = False
    for record in find_records(name):
        if record.get("comment") == owner:
            cloudflare("DELETE", f"/{record['id']}")
            deleted = True
    if deleted:
        logger.info("deleted %s (%s)", name, owner)
        return "deleted"
    logger.info("no A record for %s owned by %s", name, owner)
    return "skipped_not_owner"


# --- EC2 ---


def describe(instance_id: str) -> dict | None:
    try:
        reservations = ec2.describe_instances(InstanceIds=[instance_id])["Reservations"]
    except ClientError as e:
        if e.response["Error"]["Code"] == "InvalidInstanceID.NotFound":
            return None
        raise
    return reservations[0]["Instances"][0] if reservations else None


def wait_public_ip(instance_id: str, instance: dict) -> str | None:
    deadline = time.monotonic() + IP_WAIT_SECONDS
    while True:
        ip = instance.get("PublicIpAddress")
        if ip or time.monotonic() >= deadline:
            return ip
        time.sleep(IP_POLL_SECONDS)
        instance = describe(instance_id) or {}


def parse_ttl(value: str | None) -> int:
    if value is None:
        return DEFAULT_TTL
    try:
        return int(value)
    except ValueError:
        logger.warning("invalid %s tag %r; using %d", TTL_TAG, value, DEFAULT_TTL)
        return DEFAULT_TTL


def handler(event: dict, context=None) -> dict:
    instance_id = event["detail"]["instance-id"]
    state = event["detail"]["state"]

    instance = describe(instance_id)
    if instance is None:
        logger.info("instance %s not found", instance_id)
        return {"result": "skipped_not_found"}
    tags = {t["Key"]: t["Value"] for t in instance.get("Tags", [])}
    name = tags.get(NAME_TAG, "").strip().rstrip(".").lower()
    if not name:
        return {"result": "skipped_no_tag"}

    owner = owner_of(instance_id)
    if state == "running":
        ip = wait_public_ip(instance_id, instance)
        if ip is None:
            logger.error("instance %s has no public IPv4 address", instance_id)
            return {"result": "skipped_no_ip"}
        return {"result": upsert(name, ip, parse_ttl(tags.get(TTL_TAG)), owner)}
    if state in ("shutting-down", "terminated"):
        return {"result": delete(name, owner)}
    return {"result": "skipped_state"}

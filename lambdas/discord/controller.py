"""spot-playのAWS操作: lock、Security Group、インスタンスの起動・停止、状態の取得。"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from urllib.parse import quote

from botocore.exceptions import ClientError
from slot_contract import SlotError, load_slot_json, validate_slot_name

MANAGED_BY = "spot-play"
ALIVE_STATES = ("pending", "running")
# instance_idを記録する前に落ちたlockを古いとみなすまでの時間
STALE_LOCK_SECONDS = 300
LOCK_ATTEMPTS = 3
# 次のインスタンスタイプ・AZ・購入方法を試す価値があるエラー
CAPACITY_ERRORS = {
    "InsufficientInstanceCapacity",
    "InsufficientCapacity",
    "MaxSpotInstanceCountExceeded",
    "SpotMaxPriceTooLow",
    "Unsupported",
    "InsufficientFreeAddressesInSubnet",
}
AMI_PARAMETER = "/aws/service/ami-amazon-linux-latest/al2023-ami-kernel-default-{arch}"
NOT_FOUND = ("NoSuchKey", "404", "NotFound")
MAX_COPY_BYTES = 5 * 1024**3


class SlotNotFound(LookupError):
    pass


class AlreadyRunning(RuntimeError):
    def __init__(self, instance_id: str | None) -> None:
        super().__init__(instance_id)
        self.instance_id = instance_id


class LaunchError(RuntimeError):
    pass


class BackupError(ValueError):
    """バックアップ要求を実行できない。"""


def lock_is_stale(lock: dict, instance_state: str | None, now: datetime) -> bool:
    """lockが記録しているインスタンスが生きていなければ古いとみなす。"""
    if lock.get("instance_id"):
        return instance_state not in ALIVE_STATES
    created = datetime.fromisoformat(lock["created_at"])
    return (now - created).total_seconds() >= STALE_LOCK_SECONDS


def _is_managed_rule(permission: dict) -> bool:
    return (
        permission.get("IpRanges") == [{"CidrIp": "0.0.0.0/0"}]
        and not permission.get("Ipv6Ranges")
        and not permission.get("PrefixListIds")
        and not permission.get("UserIdGroupPairs")
    )


def diff_permissions(current: list[dict], ports: list[dict]) -> tuple[list[dict], list[dict]]:
    """SGの現在のルールとslot.jsonのportsから、(削除するルール, 追加するルール)を返す。"""
    desired = {(p["proto"], p["from"], p["to"]) for p in ports}
    kept = set()
    revoke = []
    for permission in current:
        key = (permission.get("IpProtocol"), permission.get("FromPort"), permission.get("ToPort"))
        if key in desired and _is_managed_rule(permission):
            kept.add(key)
        else:
            revoke.append(permission)
    authorize = [
        {
            "IpProtocol": proto,
            "FromPort": from_port,
            "ToPort": to_port,
            "IpRanges": [{"CidrIp": "0.0.0.0/0"}],
        }
        for proto, from_port, to_port in sorted(desired - kept)
    ]
    return revoke, authorize


def launch_markets(market: str | None, allow_on_demand_fallback: bool) -> list[str]:
    """試す購入方法の順序。オンデマンドを明示した場合はSpotを試さない。"""
    if market == "on-demand":
        return ["on-demand"]
    return ["spot", "on-demand"] if allow_on_demand_fallback else ["spot"]


def launch_plan(
    instance_types: list[str], subnet_ids: list[str], markets: list[str]
) -> list[tuple[str, str, str]]:
    """(購入方法, インスタンスタイプ, サブネット)を試す順に並べる。"""
    return [(m, t, s) for m in markets for t in instance_types for s in subnet_ids]


def common_architecture(supported: dict[str, list[str]]) -> str:
    """全インスタンスタイプが対応するアーキテクチャを返す。"""
    for arch in ("arm64", "x86_64"):
        if all(arch in archs for archs in supported.values()):
            return arch
    raise SlotError(f"instance_types must share one architecture: {supported}")


def _error_code(error: ClientError) -> str:
    return error.response["Error"]["Code"]


def _now() -> datetime:
    return datetime.now(timezone.utc)


class Controller:
    def __init__(
        self,
        s3,
        ec2,
        ssm,
        bucket: str,
        launch_template_id: str,
        vpc_id: str,
        subnet_ids: list[str],
    ) -> None:
        self.s3 = s3
        self.ec2 = ec2
        self.ssm = ssm
        self.bucket = bucket
        self.launch_template_id = launch_template_id
        self.vpc_id = vpc_id
        self.subnet_ids = subnet_ids

    # --- Slot ---

    def list_slots(self) -> list[str]:
        slots = []
        paginator = self.s3.get_paginator("list_objects_v2")
        for page in paginator.paginate(Bucket=self.bucket, Prefix="slots/", Delimiter="/"):
            slots += [p["Prefix"].split("/")[1] for p in page.get("CommonPrefixes", [])]
        return sorted(slots)

    def load_slot(self, slot: str) -> dict:
        validate_slot_name(slot)
        try:
            response = self.s3.get_object(Bucket=self.bucket, Key=f"slots/{slot}/slot.json")
        except ClientError as e:
            if _error_code(e) in NOT_FOUND:
                raise SlotNotFound(slot) from e
            raise
        return load_slot_json(response["Body"].read().decode())

    # --- lock ---
    # lockの削除は必ずVersionIdを指定する。並行する処理が作った新しいlockを消さないため。

    def _lock_key(self, slot: str) -> str:
        return f"slots/{slot}/lock"

    def read_lock(self, slot: str) -> tuple[dict, str] | None:
        try:
            response = self.s3.get_object(Bucket=self.bucket, Key=self._lock_key(slot))
        except ClientError as e:
            if _error_code(e) in NOT_FOUND:
                return None
            raise
        return json.loads(response["Body"].read()), response["VersionId"]

    def _put_lock(self, slot: str, lock: dict, create: bool) -> str | None:
        extra = {"IfNoneMatch": "*"} if create else {}
        try:
            response = self.s3.put_object(
                Bucket=self.bucket,
                Key=self._lock_key(slot),
                Body=json.dumps(lock).encode(),
                ContentType="application/json",
                **extra,
            )
        except ClientError as e:
            if create and _error_code(e) in ("PreconditionFailed", "ConditionalRequestConflict"):
                return None
            raise
        return response["VersionId"]

    def delete_lock_version(self, slot: str, version_id: str) -> None:
        self.s3.delete_object(Bucket=self.bucket, Key=self._lock_key(slot), VersionId=version_id)

    def acquire_lock(self, slot: str, requested_by: str, requested_by_id: str | None = None) -> str:
        """lockを作成してVersionIdを返す。起動中・起動処理中ならAlreadyRunning。"""
        for _ in range(LOCK_ATTEMPTS):
            lock = {
                "instance_id": None,
                "created_at": _now().isoformat(),
                "requested_by": requested_by,
                "requested_by_id": requested_by_id,
            }
            version_id = self._put_lock(slot, lock, create=True)
            if version_id:
                return version_id
            current = self.read_lock(slot)
            if current is None:
                continue
            existing, existing_version = current
            state = (
                self.instance_state(existing["instance_id"])
                if existing.get("instance_id")
                else None
            )
            if not lock_is_stale(existing, state, _now()):
                raise AlreadyRunning(existing.get("instance_id"))
            self.delete_lock_version(slot, existing_version)
        raise RuntimeError(f"could not acquire lock for {slot}")

    def record_instance(self, slot: str, lock_version: str, instance_id: str) -> None:
        current = self.read_lock(slot)
        lock = current[0] if current else {}
        self._put_lock(slot, {**lock, "instance_id": instance_id}, create=False)
        # instance_idのない古い版が現行に戻らないよう削除する
        self.delete_lock_version(slot, lock_version)

    def release_lock(self, slot: str, instance_id: str) -> bool:
        current = self.read_lock(slot)
        if current is None or current[0].get("instance_id") != instance_id:
            return False
        self.delete_lock_version(slot, current[1])
        return True

    # --- インスタンス ---

    def describe(self, instance_id: str) -> dict | None:
        try:
            reservations = self.ec2.describe_instances(InstanceIds=[instance_id])["Reservations"]
        except ClientError as e:
            if _error_code(e) in ("InvalidInstanceID.NotFound", "InvalidInstanceID.Malformed"):
                return None
            raise
        return reservations[0]["Instances"][0] if reservations else None

    def alive_slots(self) -> dict[str, str]:
        """稼働中（pending/running）のインスタンスを持つSlotと、その状態。

        lockを1件ずつ読まずに1回の呼び出しで済ませる。応答の速さが要るautocomplete用。
        """
        paginator = self.ec2.get_paginator("describe_instances")
        pages = paginator.paginate(
            Filters=[
                {"Name": "tag:ManagedBy", "Values": [MANAGED_BY]},
                {"Name": "instance-state-name", "Values": list(ALIVE_STATES)},
            ]
        )
        slots = {}
        for page in pages:
            for reservation in page["Reservations"]:
                for instance in reservation["Instances"]:
                    tags = {t["Key"]: t["Value"] for t in instance.get("Tags", [])}
                    if "Slot" in tags:
                        slots[tags["Slot"]] = instance["State"]["Name"]
        return slots

    def instance_state(self, instance_id: str) -> str | None:
        instance = self.describe(instance_id)
        return instance["State"]["Name"] if instance else None

    def running_instance(self, slot: str) -> dict | None:
        """lockが記録している、稼働中（pending/running）のインスタンス。"""
        current = self.read_lock(slot)
        if current is None or not current[0].get("instance_id"):
            return None
        instance = self.describe(current[0]["instance_id"])
        if instance and instance["State"]["Name"] in ALIVE_STATES:
            return instance
        return None

    def sync_security_group(self, slot: str, ports: list[dict]) -> str:
        name = f"spot-play-{slot}"
        groups = self.ec2.describe_security_groups(
            Filters=[
                {"Name": "group-name", "Values": [name]},
                {"Name": "vpc-id", "Values": [self.vpc_id]},
            ]
        )["SecurityGroups"]
        if groups:
            group = groups[0]
            tags = {t["Key"]: t["Value"] for t in group.get("Tags", [])}
            if tags.get("ManagedBy") != MANAGED_BY:
                raise RuntimeError(f"security group {name} is not managed by spot-play")
        else:
            group_id = self.ec2.create_security_group(
                GroupName=name,
                Description=f"spot-play slot {slot}",
                VpcId=self.vpc_id,
                TagSpecifications=[
                    {
                        "ResourceType": "security-group",
                        "Tags": [
                            {"Key": "ManagedBy", "Value": MANAGED_BY},
                            {"Key": "Slot", "Value": slot},
                        ],
                    }
                ],
            )["GroupId"]
            group = {"GroupId": group_id, "IpPermissions": []}

        revoke, authorize = diff_permissions(group["IpPermissions"], ports)
        if revoke:
            self.ec2.revoke_security_group_ingress(GroupId=group["GroupId"], IpPermissions=revoke)
        if authorize:
            self.ec2.authorize_security_group_ingress(
                GroupId=group["GroupId"], IpPermissions=authorize
            )
        return group["GroupId"]

    def architecture(self, instance_types: list[str]) -> str:
        try:
            response = self.ec2.describe_instance_types(InstanceTypes=instance_types)
        except ClientError as e:
            if _error_code(e) == "InvalidInstanceType":
                raise SlotError(str(e)) from e
            raise
        supported = {
            t["InstanceType"]: t["ProcessorInfo"]["SupportedArchitectures"]
            for t in response["InstanceTypes"]
        }
        return common_architecture(supported)

    def launch(
        self, slot: str, config: dict, security_group_id: str, requested_market: str | None = None
    ) -> dict:
        """容量不足などの場合は次の候補を試す。起動したインスタンスの情報を返す。

        requested_market="on-demand" は最初からオンデマンドで起動する。利用者が明示的に選ぶ
        操作のため、allow_on_demand_fallback（Spotが取れないときの自動切り替え）には左右されない。
        """
        arch = self.architecture(config["instance_types"])
        tags = [
            {"Key": "Name", "Value": f"spot-play-{slot}"},
            {"Key": "ManagedBy", "Value": MANAGED_BY},
            {"Key": "Slot", "Value": slot},
            {"Key": "DnsName", "Value": config["dns"]},
            {"Key": "DnsTtl", "Value": "60"},
        ]
        errors = []
        markets = launch_markets(requested_market, config["allow_on_demand_fallback"])
        plan = launch_plan(config["instance_types"], self.subnet_ids, markets)
        for market, instance_type, subnet_id in plan:
            params = {
                "LaunchTemplate": {
                    "LaunchTemplateId": self.launch_template_id,
                    "Version": "$Default",
                },
                "InstanceType": instance_type,
                "ImageId": "resolve:ssm:" + AMI_PARAMETER.format(arch=arch),
                "MinCount": 1,
                "MaxCount": 1,
                "SubnetId": subnet_id,
                "SecurityGroupIds": [security_group_id],
                "BlockDeviceMappings": [
                    {
                        "DeviceName": "/dev/xvda",
                        "Ebs": {
                            "VolumeSize": config["disk_gb"],
                            "VolumeType": "gp3",
                            "Encrypted": True,
                            "DeleteOnTermination": True,
                        },
                    }
                ],
                "TagSpecifications": [
                    {"ResourceType": "instance", "Tags": tags},
                    {"ResourceType": "volume", "Tags": tags},
                ],
            }
            if market == "spot":
                params["InstanceMarketOptions"] = {
                    "MarketType": "spot",
                    "SpotOptions": {
                        "SpotInstanceType": "one-time",
                        "InstanceInterruptionBehavior": "terminate",
                    },
                }
            try:
                instance = self.ec2.run_instances(**params)["Instances"][0]
            except ClientError as e:
                if _error_code(e) not in CAPACITY_ERRORS:
                    raise
                errors.append(f"{market}/{instance_type}/{subnet_id}: {_error_code(e)}")
                continue
            return {
                "instance_id": instance["InstanceId"],
                "instance_type": instance_type,
                "market": market,
            }
        raise LaunchError("; ".join(errors))

    def request_stop(self, instance_id: str, force: bool) -> None:
        command = (
            "spot-play-runner stop --force" if force else "spot-play-runner stop --reason user"
        )
        self.ssm.send_command(
            InstanceIds=[instance_id],
            DocumentName="AWS-RunShellScript",
            Parameters={"commands": [command]},
            Comment="spot-play stop",
        )

    # --- 状態 ---

    def last_state(self, slot: str) -> dict | None:
        try:
            head = self.s3.head_object(Bucket=self.bucket, Key=f"slots/{slot}/state.tar.zst")
        except ClientError as e:
            if _error_code(e) in NOT_FOUND:
                return None
            raise
        return {
            "saved_at": head["LastModified"],
            "size": head["ContentLength"],
            **head.get("Metadata", {}),
        }

    def status(self, slot: str) -> dict:
        return {
            "slot": slot,
            "instance": self.running_instance(slot),
            "state": self.last_state(slot),
        }

    def backup(self, slot: str, name: str, note: str | None = None) -> dict:
        """保存済みstateを backups/ にコピーする。noteは元のメタデータに加えて残す。"""
        self.load_slot(slot)
        # パスを組み立てる前に検証する。Slotと同じ文字集合を使う。
        try:
            validate_slot_name(name)
        except SlotError as e:
            raise BackupError("名前は小文字の英数字とハイフンで指定してください。") from e
        key = f"slots/{slot}/state.tar.zst"
        try:
            head = self.s3.head_object(Bucket=self.bucket, Key=key)
        except ClientError as e:
            if _error_code(e) in NOT_FOUND:
                raise BackupError("保存されたstateがありません。") from e
            raise
        if head["ContentLength"] > MAX_COPY_BYTES:
            raise BackupError("5GiBを超えるstateはこのコマンドでコピーできません。")
        destination = f"backups/{slot}/{name}/state.tar.zst"
        metadata = head.get("Metadata", {})
        if note:
            # ユーザーメタデータはASCIIしか確実に扱えないため、パーセントエンコードして保存する
            metadata = {**metadata, "note": quote(note, safe="")}
            directive = {
                "MetadataDirective": "REPLACE",
                "Metadata": metadata,
                "ContentType": head.get("ContentType", "binary/octet-stream"),
            }
        else:
            directive = {"MetadataDirective": "COPY"}
        try:
            result = self.s3.copy_object(
                Bucket=self.bucket,
                Key=destination,
                # HEADとコピーの間にcheckpointが更新されても、表示した版をコピーする。
                CopySource={"Bucket": self.bucket, "Key": key, "VersionId": head["VersionId"]},
                IfNoneMatch="*",
                TaggingDirective="REPLACE",
                **directive,
            )
        except ClientError as e:
            if _error_code(e) == "PreconditionFailed":
                raise BackupError(
                    "同じ名前のバックアップが既にあります。別の名前を指定してください。"
                ) from e
            if _error_code(e) == "ConditionalRequestConflict":
                raise BackupError("別のコピーと競合しました。もう一度実行してください。") from e
            raise
        return {
            "key": destination,
            "version_id": result["VersionId"],
            "saved_at": head["LastModified"],
            **head.get("Metadata", {}),
            **({"note": note} if note else {}),
        }

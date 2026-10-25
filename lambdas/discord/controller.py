"""spot-playのAWS操作: lock、Security Group、インスタンスの起動・停止、状態の取得。"""

from __future__ import annotations

import json
import re
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from urllib.parse import quote, unquote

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
CONFLICT = ("PreconditionFailed", "ConditionalRequestConflict")
MAX_COPY_BYTES = 5 * 1024**3
# 復元・バックアップで引き継ぐstateのメタデータ（RunnerがPUT時に付けるもの）
STATE_METADATA = ("kind", "clean", "reason", "instance-id")
HEAD_WORKERS = 8
# 利用者が指定したインスタンスタイプでは使わせない（料金が桁違いになりやすい）
ACCELERATOR_INFO = (
    "GpuInfo",
    "FpgaInfo",
    "InferenceAcceleratorInfo",
    "NeuronInfo",
    "MediaAcceleratorInfo",
)
# autocompleteで受け付ける入力（DescribeInstanceTypesのワイルドカードを利用者に渡さない）
INSTANCE_TYPE_INPUT = re.compile(r"[a-z0-9.-]*")
# DescribeInstanceTypesに1回で渡せるタイプ数
DESCRIBE_MAX_TYPES = 100
SIZE_VCPUS = {"nano": 1, "micro": 1, "small": 1, "medium": 1, "large": 2, "xlarge": 4}


class SlotNotFound(LookupError):
    pass


class AlreadyRunning(RuntimeError):
    def __init__(self, instance_id: str | None, purpose: str | None = None) -> None:
        super().__init__(instance_id)
        self.instance_id = instance_id
        # lockを作った目的。"restore" なら復元中
        self.purpose = purpose


class LaunchError(RuntimeError):
    pass


class BackupError(ValueError):
    """バックアップ要求を実行できない。"""


class RestoreError(ValueError):
    """復元要求を実行できない。"""


class InstanceTypeError(ValueError):
    """利用者が指定したインスタンスタイプを使えない。"""


class UpdateConflict(RuntimeError):
    """slot.jsonが読み込んでから書き込むまでの間に更新された。"""


def estimated_vcpus(instance_type: str) -> int | None:
    """サイズ名からvCPU数を見積もる（large=2, xlarge=4, Nxlarge=4N）。候補の事前の絞り込み用。"""
    size = instance_type.partition(".")[2]
    if size in SIZE_VCPUS:
        return SIZE_VCPUS[size]
    match = re.fullmatch(r"(\d+)xlarge", size)
    return int(match.group(1)) * 4 if match else None


def instance_type_order(instance_type: str) -> tuple[int, str, int]:
    """新しい世代を先に、同じファミリーは小さいサイズから並べる。"""
    family = instance_type.partition(".")[0]
    generation = re.search(r"\d+", family)
    return (
        -int(generation.group()) if generation else 0,
        family,
        estimated_vcpus(instance_type) or 0,
    )


def check_instance_type_limits(info: dict, max_vcpus: int, max_memory_gib: float) -> None:
    """DescribeInstanceTypesの1件を、上限とアクセラレータの有無で確認する。"""
    name = info["InstanceType"]
    if any(key in info for key in ACCELERATOR_INFO):
        raise InstanceTypeError(f"`{name}` はGPUなどのアクセラレータ付きのため使えません。")
    vcpus = info["VCpuInfo"]["DefaultVCpus"]
    memory_gib = info["MemoryInfo"]["SizeInMiB"] / 1024
    if vcpus > max_vcpus or memory_gib > max_memory_gib:
        raise InstanceTypeError(
            f"`{name}`（{vcpus} vCPU / {memory_gib:g} GiB）は上限"
            f"（{max_vcpus} vCPU / {max_memory_gib:g} GiB）を超えています。"
        )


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
        max_vcpus: int,
        max_memory_gib: float,
    ) -> None:
        self.s3 = s3
        self.ec2 = ec2
        self.ssm = ssm
        self.bucket = bucket
        self.launch_template_id = launch_template_id
        self.vpc_id = vpc_id
        self.subnet_ids = subnet_ids
        # 利用者が指定するインスタンスタイプの上限。slot.jsonに人間が書いたものには適用しない
        self.max_vcpus = max_vcpus
        self.max_memory_gib = max_memory_gib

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

    def update_instance_types(self, slot: str, instance_types: list[str]) -> dict:
        """slot.jsonのinstance_typesだけを書き換える。他のフィールドには既定値を書き足さない。"""
        validate_slot_name(slot)
        key = f"slots/{slot}/slot.json"
        try:
            response = self.s3.get_object(Bucket=self.bucket, Key=key)
        except ClientError as e:
            if _error_code(e) in NOT_FOUND:
                raise SlotNotFound(slot) from e
            raise
        text = response["Body"].read().decode()
        current = load_slot_json(text)
        self.check_requested_types(current["instance_types"], instance_types)

        raw = json.loads(text)
        raw["instance_types"] = instance_types
        updated = json.dumps(raw, indent=2, ensure_ascii=False) + "\n"
        load_slot_json(updated)
        try:
            result = self.s3.put_object(
                Bucket=self.bucket,
                Key=key,
                Body=updated.encode(),
                ContentType="application/json",
                IfMatch=response["ETag"],
            )
        except ClientError as e:
            if _error_code(e) in CONFLICT:
                raise UpdateConflict(slot) from e
            raise
        return {
            "old": current["instance_types"],
            "new": instance_types,
            "version_id": result["VersionId"],
        }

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
            if create and _error_code(e) in CONFLICT:
                return None
            raise
        return response["VersionId"]

    def delete_lock_version(self, slot: str, version_id: str) -> None:
        self.s3.delete_object(Bucket=self.bucket, Key=self._lock_key(slot), VersionId=version_id)

    def acquire_lock(
        self,
        slot: str,
        requested_by: str,
        requested_by_id: str | None = None,
        purpose: str = "start",
    ) -> str:
        """lockを作成してVersionIdを返す。起動中・起動処理中・復元中ならAlreadyRunning。"""
        for _ in range(LOCK_ATTEMPTS):
            lock = {
                "instance_id": None,
                "created_at": _now().isoformat(),
                "requested_by": requested_by,
                "requested_by_id": requested_by_id,
                "purpose": purpose,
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
                raise AlreadyRunning(existing.get("instance_id"), existing.get("purpose"))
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

    def _instance_type_infos(self, instance_types: list[str]) -> list[dict]:
        return self.ec2.describe_instance_types(InstanceTypes=instance_types)["InstanceTypes"]

    def architecture(self, instance_types: list[str]) -> str:
        try:
            infos = self._instance_type_infos(instance_types)
        except ClientError as e:
            if _error_code(e) == "InvalidInstanceType":
                raise SlotError(str(e)) from e
            raise
        return common_architecture(
            {t["InstanceType"]: t["ProcessorInfo"]["SupportedArchitectures"] for t in infos}
        )

    def check_requested_types(self, slot_types: list[str], requested: list[str]) -> None:
        """利用者が指定したタイプを、上限とSlot本来のアーキテクチャに照らして確認する。

        baseにはアーキテクチャ依存のファイルが入りうるため、アーキテクチャは変えさせない。
        """
        try:
            infos = self._instance_type_infos(requested)
        except ClientError as e:
            if _error_code(e) == "InvalidInstanceType":
                raise InstanceTypeError(
                    "存在しないインスタンスタイプが含まれています: "
                    + ", ".join(f"`{t}`" for t in requested)
                ) from e
            raise
        for info in infos:
            check_instance_type_limits(info, self.max_vcpus, self.max_memory_gib)
        slot_arch = self.architecture(slot_types)
        supported = {t["InstanceType"]: t["ProcessorInfo"]["SupportedArchitectures"] for t in infos}
        if not all(slot_arch in archs for archs in supported.values()):
            raise InstanceTypeError(
                f"このSlotは {slot_arch} です。同じアーキテクチャのタイプを指定してください。"
            )

    def suggest_instance_types(self, slot_types: list[str] | None, typed: str) -> list[dict]:
        """autocomplete用。check_requested_typesを通るタイプのDescribeInstanceTypesの結果を返す。

        未入力ならslot.jsonのタイプと同じファミリー、入力中なら前方一致で探す。
        DescribeInstanceTypesのFiltersは全タイプをページごとに走査して遅いため、
        名前はDescribeInstanceTypeOfferings（1回で最大1000件）で集め、詳細は1回で取る。
        """
        if not INSTANCE_TYPE_INPUT.fullmatch(typed):
            return []
        if typed:
            patterns = [f"{typed}*"]
        elif slot_types:
            patterns = sorted({t.split(".")[0] + ".*" for t in slot_types})
        else:
            return []
        pages = self.ec2.get_paginator("describe_instance_type_offerings").paginate(
            Filters=[{"Name": "instance-type", "Values": patterns}],
            PaginationConfig={"PageSize": 1000},
        )
        names = {o["InstanceType"] for page in pages for o in page["InstanceTypeOfferings"]}
        # 詳細を取る前に、明らかに上限を超えるサイズとベアメタルを除く
        names = [
            n
            for n in names
            if "metal" not in n.partition(".")[2] and (estimated_vcpus(n) or 0) <= self.max_vcpus
        ]
        names = sorted(names, key=instance_type_order)[:DESCRIBE_MAX_TYPES]
        if not names:
            return []
        arch = self.architecture(slot_types) if slot_types else None
        allowed = []
        for info in self._instance_type_infos(names):
            if not info.get("CurrentGeneration"):
                continue
            if arch and arch not in info["ProcessorInfo"]["SupportedArchitectures"]:
                continue
            try:
                check_instance_type_limits(info, self.max_vcpus, self.max_memory_gib)
            except InstanceTypeError:
                continue
            allowed.append(info)
        return sorted(
            allowed,
            key=lambda i: (
                instance_type_order(i["InstanceType"])[:2],
                i["VCpuInfo"]["DefaultVCpus"],
                i["MemoryInfo"]["SizeInMiB"],
            ),
        )

    def launch(
        self,
        slot: str,
        config: dict,
        security_group_id: str,
        requested_market: str | None = None,
        override_type: str | None = None,
    ) -> dict:
        """容量不足などの場合は次の候補を試す。起動したインスタンスの情報を返す。

        requested_market="on-demand" は最初からオンデマンドで起動する。利用者が明示的に選ぶ
        操作のため、allow_on_demand_fallback（Spotが取れないときの自動切り替え）には左右されない。
        override_typeはslot.jsonのinstance_typesの代わりに使う（check_requested_typesで確認済みのもの）。
        取れなくてもslot.jsonのタイプには戻らない。
        """
        instance_types = [override_type] if override_type else config["instance_types"]
        arch = self.architecture(instance_types)
        tags = [
            {"Key": "Name", "Value": f"spot-play-{slot}"},
            {"Key": "ManagedBy", "Value": MANAGED_BY},
            {"Key": "Slot", "Value": slot},
            {"Key": "DnsName", "Value": config["dns"]},
            {"Key": "DnsTtl", "Value": "60"},
        ]
        errors = []
        markets = launch_markets(requested_market, config["allow_on_demand_fallback"])
        plan = launch_plan(instance_types, self.subnet_ids, markets)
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
                "availability_zone": instance["Placement"]["AvailabilityZone"],
                "launched_at": instance["LaunchTime"],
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

    def runtime(self, slot: str) -> dict | None:
        """Runnerの稼働状況の報告（runtime/<slot>.json）。古いものも含めてそのまま返す。"""
        validate_slot_name(slot)
        try:
            response = self.s3.get_object(Bucket=self.bucket, Key=f"runtime/{slot}.json")
        except ClientError as e:
            if _error_code(e) in NOT_FOUND:
                return None
            raise
        return json.loads(response["Body"].read())

    def status(self, slot: str) -> dict:
        return {
            "slot": slot,
            "instance": self.running_instance(slot),
            "state": self.last_state(slot),
        }

    # --- バックアップと復元 ---
    # コピー元は必ずVersionIdを固定する。HEADとコピーの間にcheckpointが更新されても、
    # 表示・確認した版をコピーするため。

    def _state_key(self, slot: str) -> str:
        return f"slots/{slot}/state.tar.zst"

    def _backup_key(self, slot: str, name: str) -> str:
        return f"backups/{slot}/{name}/state.tar.zst"

    def _head(self, key: str, version_id: str | None = None) -> dict | None:
        extra = {"VersionId": version_id} if version_id else {}
        try:
            return self.s3.head_object(Bucket=self.bucket, Key=key, **extra)
        except ClientError as e:
            if _error_code(e) in NOT_FOUND:
                return None
            raise

    def _copy_state_to_backup(self, slot: str, name: str, head: dict, note: str | None) -> dict:
        """HEADしたstateの版をバックアップにコピーする。元の保存時刻と版もメタデータに残す。"""
        if head["ContentLength"] > MAX_COPY_BYTES:
            raise BackupError("5GiBを超えるstateはこのコマンドでコピーできません。")
        metadata = {
            **{k: v for k, v in head.get("Metadata", {}).items() if k in STATE_METADATA},
            "source-saved-at": head["LastModified"].isoformat(),
            "source-version-id": head["VersionId"],
        }
        if note:
            # ユーザーメタデータはASCIIしか確実に扱えないため、パーセントエンコードして保存する
            metadata["note"] = quote(note, safe="")
        destination = self._backup_key(slot, name)
        try:
            result = self.s3.copy_object(
                Bucket=self.bucket,
                Key=destination,
                CopySource={
                    "Bucket": self.bucket,
                    "Key": self._state_key(slot),
                    "VersionId": head["VersionId"],
                },
                IfNoneMatch="*",
                MetadataDirective="REPLACE",
                Metadata=metadata,
                ContentType=head.get("ContentType", "binary/octet-stream"),
                TaggingDirective="REPLACE",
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
            "name": name,
            "key": destination,
            "version_id": result["VersionId"],
            "saved_at": head["LastModified"],
            **head.get("Metadata", {}),
            **({"note": note} if note else {}),
        }

    def backup(self, slot: str, name: str, note: str | None = None) -> dict:
        """保存済みstateを backups/ にコピーする。noteは元のメタデータに加えて残す。"""
        self.load_slot(slot)
        # パスを組み立てる前に検証する。Slotと同じ文字集合を使う。
        try:
            validate_slot_name(name)
        except SlotError as e:
            raise BackupError("名前は小文字の英数字とハイフンで指定してください。") from e
        head = self._head(self._state_key(slot))
        if head is None:
            raise BackupError("保存されたstateがありません。")
        return self._copy_state_to_backup(slot, name, head, note)

    def list_backups(self, slot: str, details: bool = True) -> list[dict]:
        """名前付きバックアップを新しい順に。detailsならHEADして種類・元の保存時刻・メモも返す。"""
        validate_slot_name(slot)
        prefix = f"backups/{slot}/"
        paginator = self.s3.get_paginator("list_objects_v2")
        objects = [
            o
            for page in paginator.paginate(Bucket=self.bucket, Prefix=prefix)
            for o in page.get("Contents", [])
            if o["Key"].endswith("/state.tar.zst") and o["Key"].count("/") == 3
        ]
        backups = [
            {
                "name": o["Key"].split("/")[2],
                "created_at": o["LastModified"],
                "size": o["Size"],
            }
            for o in objects
        ]
        if details and backups:
            with ThreadPoolExecutor(max_workers=min(HEAD_WORKERS, len(backups))) as pool:
                heads = list(
                    pool.map(lambda b: self._head(self._backup_key(slot, b["name"])), backups)
                )
            for backup, head in zip(backups, heads):
                metadata = (head or {}).get("Metadata", {})
                saved = metadata.get("source-saved-at")
                backup.update(
                    kind=metadata.get("kind"),
                    note=unquote(metadata["note"]) if metadata.get("note") else None,
                    saved_at=datetime.fromisoformat(saved) if saved else None,
                )
        return sorted(backups, key=lambda b: b["created_at"], reverse=True)

    def list_state_versions(self, slot: str, details: bool = True) -> list[dict]:
        """stateの版（現行と、Versioningで残っている過去の版）を新しい順に。"""
        validate_slot_name(slot)
        key = self._state_key(slot)
        paginator = self.s3.get_paginator("list_object_versions")
        versions = [
            {
                "version_id": v["VersionId"],
                "saved_at": v["LastModified"],
                "size": v["Size"],
                "is_latest": v["IsLatest"],
            }
            for page in paginator.paginate(Bucket=self.bucket, Prefix=key)
            for v in page.get("Versions", [])
            if v["Key"] == key
        ]
        if details and versions:
            with ThreadPoolExecutor(max_workers=min(HEAD_WORKERS, len(versions))) as pool:
                heads = list(pool.map(lambda v: self._head(key, v["version_id"]), versions))
            for version, head in zip(versions, heads):
                version["kind"] = (head or {}).get("Metadata", {}).get("kind")
        return sorted(versions, key=lambda v: v["saved_at"], reverse=True)

    def restore_source(self, slot: str, source: str) -> dict:
        """復元元（"backup:<name>" または "version:<VersionId>"）を確かめ、固定する版を返す。"""
        self.load_slot(slot)
        kind, _, ident = source.partition(":")
        if kind == "backup":
            try:
                validate_slot_name(ident)
            except SlotError as e:
                raise RestoreError("バックアップ名が正しくありません。") from e
            key = self._backup_key(slot, ident)
            head = self._head(key)
            label = ident
        elif kind == "version" and ident:
            key = self._state_key(slot)
            try:
                head = self._head(key, ident)
            except ClientError as e:
                # 形式の正しくないVersionIdは400で返る
                if _error_code(e) in ("400", "InvalidArgument"):
                    head = None
                else:
                    raise
            label = None
        else:
            raise RestoreError("復元元の指定が正しくありません。")
        if head is None:
            raise RestoreError("指定したバックアップが見つかりません。")
        if head["ContentLength"] > MAX_COPY_BYTES:
            raise RestoreError("5GiBを超えるstateはこのコマンドで復元できません。")
        metadata = head.get("Metadata", {})
        saved = metadata.get("source-saved-at")
        return {
            "source": source,
            "kind": kind,
            "name": label,
            "key": key,
            "version_id": head["VersionId"],
            "saved_at": datetime.fromisoformat(saved) if saved else head["LastModified"],
            "state_kind": metadata.get("kind"),
            "size": head["ContentLength"],
            "content_type": head.get("ContentType", "binary/octet-stream"),
            "metadata": {k: v for k, v in metadata.items() if k in STATE_METADATA},
        }

    def restore(self, slot: str, source: str, requested_by: str, backup_name: str) -> dict:
        """停止中のSlotのstateを復元元で置き換える。今のstateは backup_name で先に保存する。

        復元の間はlockを持ち、起動させない。稼働中・起動処理中ならAlreadyRunning。
        """
        target = self.restore_source(slot, source)
        lock_version = self.acquire_lock(slot, requested_by, purpose="restore")
        try:
            current = self._head(self._state_key(slot))
            if (
                current
                and target["key"] == self._state_key(slot)
                and current["VersionId"] == target["version_id"]
            ):
                raise RestoreError("指定した版は現在のstateです。")
            pre_restore = (
                self._copy_state_to_backup(slot, backup_name, current, "復元前の自動バックアップ")
                if current
                else None
            )
            condition = {"IfMatch": current["ETag"]} if current else {"IfNoneMatch": "*"}
            try:
                result = self.s3.copy_object(
                    Bucket=self.bucket,
                    Key=self._state_key(slot),
                    CopySource={
                        "Bucket": self.bucket,
                        "Key": target["key"],
                        "VersionId": target["version_id"],
                    },
                    MetadataDirective="REPLACE",
                    Metadata={**target["metadata"], "restored-from": source},
                    ContentType=target["content_type"],
                    TaggingDirective="REPLACE",
                    **condition,
                )
            except ClientError as e:
                if _error_code(e) in CONFLICT:
                    raise RestoreError(
                        "復元の途中でstateが更新されました。状態を確認してからやり直してください。"
                    ) from e
                raise
        finally:
            self.delete_lock_version(slot, lock_version)
        return {**target, "pre_restore": pre_restore, "restored_version_id": result["VersionId"]}

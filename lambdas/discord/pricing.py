"""料金の概算（USD）。インスタンス・EBS(gp3)・Public IPv4を対象とし、S3と通信料は含めない。

単価はEC2のSpot価格履歴とPrice List APIから取る。Price List APIはus-east-1のエンドポイントを使う。
"""

from __future__ import annotations

import json
from datetime import datetime, timezone

HOURS_PER_MONTH = 730
PRODUCT_DESCRIPTION = "Linux/UNIX"


def hours_between(start: datetime, end: datetime) -> float:
    return max((end - start).total_seconds(), 0) / 3600


def integrate_spot(history: list[tuple[datetime, float]], start: datetime, end: datetime) -> float:
    """Spot価格の履歴（変更時刻と価格）を start〜end で積分した料金。

    最初の変更より前の区間は、最初の価格で埋める（履歴には開始時点で有効な価格が含まれる）。
    """
    if not history or end <= start:
        return 0.0
    points = sorted(history)
    total = 0.0
    for i, (changed_at, price) in enumerate(points):
        segment_start = start if i == 0 else max(changed_at, start)
        segment_end = points[i + 1][0] if i + 1 < len(points) else end
        segment_end = min(segment_end, end)
        if segment_end > segment_start:
            total += price * hours_between(segment_start, segment_end)
    return total


def session_cost(
    hourly: dict, instance_usd: float | None, start: datetime, end: datetime
) -> dict | None:
    """稼働1回分の料金。instance_usdがNoneなら hourly["instance"] × 時間で概算する。"""
    hours = hours_between(start, end)
    if instance_usd is None:
        if hourly.get("instance") is None:
            return None
        instance_usd = hourly["instance"] * hours
    cost = {
        "instance": instance_usd,
        "ebs": (hourly.get("ebs") or 0) * hours,
        "ipv4": (hourly.get("ipv4") or 0) * hours,
    }
    cost["total"] = sum(cost.values())
    return cost


def _price_dimension(price_list: list[str], usagetype_suffix: str | None = None) -> float | None:
    for item in price_list:
        product = json.loads(item)
        usagetype = product["product"]["attributes"].get("usagetype", "")
        if usagetype_suffix and not usagetype.endswith(usagetype_suffix):
            continue
        for term in product["terms"].get("OnDemand", {}).values():
            for dimension in term["priceDimensions"].values():
                return float(dimension["pricePerUnit"]["USD"])
    return None


class Pricing:
    def __init__(self, ec2, pricing, region: str) -> None:
        self.ec2 = ec2
        self.pricing = pricing
        self.region = region
        # Lambdaのコンテナが生きている間だけ使う。単価はめったに変わらない
        self._cache: dict[tuple, float | None] = {}

    def _products(self, service: str, filters: dict) -> list[str]:
        response = self.pricing.get_products(
            ServiceCode=service,
            Filters=[{"Type": "TERM_MATCH", "Field": k, "Value": v} for k, v in filters.items()],
            MaxResults=10,
        )
        return response["PriceList"]

    def _cached(self, key: tuple, fetch) -> float | None:
        if key not in self._cache:
            self._cache[key] = fetch()
        return self._cache[key]

    def on_demand_hourly(self, instance_type: str) -> float | None:
        filters = {
            "regionCode": self.region,
            "instanceType": instance_type,
            "operatingSystem": "Linux",
            "tenancy": "Shared",
            "preInstalledSw": "NA",
            "capacitystatus": "Used",
            "licenseModel": "No License required",
        }
        return self._cached(
            ("on-demand", instance_type),
            lambda: _price_dimension(self._products("AmazonEC2", filters)),
        )

    def ebs_hourly(self, disk_gb: int) -> float | None:
        filters = {"regionCode": self.region, "volumeApiName": "gp3", "productFamily": "Storage"}
        per_gb_month = self._cached(
            ("gp3",), lambda: _price_dimension(self._products("AmazonEC2", filters))
        )
        return None if per_gb_month is None else per_gb_month * disk_gb / HOURS_PER_MONTH

    def ipv4_hourly(self) -> float | None:
        filters = {"regionCode": self.region, "group": "VPCPublicIPv4Address"}
        return self._cached(
            ("ipv4",),
            lambda: _price_dimension(
                self._products("AmazonVPC", filters), usagetype_suffix="PublicIPv4:InUseAddress"
            ),
        )

    def spot_prices_now(self, instance_types: list[str]) -> dict[str, float]:
        """各タイプの現在のSpot価格（AZの最安値）。"""
        response = self.ec2.describe_spot_price_history(
            InstanceTypes=instance_types,
            ProductDescriptions=[PRODUCT_DESCRIPTION],
            StartTime=datetime.now(timezone.utc),
        )
        prices: dict[str, float] = {}
        for entry in response["SpotPriceHistory"]:
            price = float(entry["SpotPrice"])
            name = entry["InstanceType"]
            prices[name] = min(price, prices.get(name, price))
        return prices

    def spot_history(
        self, instance_type: str, availability_zone: str, start: datetime, end: datetime
    ) -> list[tuple[datetime, float]]:
        pages = self.ec2.get_paginator("describe_spot_price_history").paginate(
            InstanceTypes=[instance_type],
            AvailabilityZone=availability_zone,
            ProductDescriptions=[PRODUCT_DESCRIPTION],
            StartTime=start,
            EndTime=end,
        )
        return [
            (entry["Timestamp"], float(entry["SpotPrice"]))
            for page in pages
            for entry in page["SpotPriceHistory"]
        ]

    def hourly(
        self, instance_type: str, market: str, availability_zone: str, disk_gb: int
    ) -> dict[str, float | None]:
        """起動時点の時間単価。取れなかった項目はNone。"""
        if market == "spot":
            now = datetime.now(timezone.utc)
            # 開始と終了を同じ時刻にすると、その時点で有効な価格が返る
            history = self.spot_history(instance_type, availability_zone, now, now)
            instance = max(history)[1] if history else None
        else:
            instance = self.on_demand_hourly(instance_type)
        return {
            "instance": instance,
            "ebs": self.ebs_hourly(disk_gb),
            "ipv4": self.ipv4_hourly(),
        }

    def instance_cost(self, record: dict, start: datetime, end: datetime) -> float | None:
        """インスタンス分の料金。Spotは価格履歴を積分する。Noneなら時間単価で概算する。"""
        if record.get("market") != "spot":
            return None
        history = self.spot_history(
            record["instance_type"], record["availability_zone"], start, end
        )
        return integrate_spot(history, start, end) if history else None

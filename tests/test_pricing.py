import json
from datetime import datetime, timedelta, timezone

import boto3
import pricing
import pytest
from botocore.stub import ANY, Stubber

T0 = datetime(2026, 10, 25, 3, 0, tzinfo=timezone.utc)


def h(hours):
    return T0 + timedelta(hours=hours)


def test_integrate_spot_uses_price_in_effect_at_start():
    # 開始前の変更（0.1）が開始時点で有効。1時間後に0.2へ上がる
    history = [(h(1), 0.2), (h(-3), 0.1)]
    assert pricing.integrate_spot(history, T0, h(3)) == pytest.approx(0.1 + 0.2 * 2)


def test_integrate_spot_ignores_changes_after_end():
    history = [(h(-1), 0.1), (h(5), 9.0)]
    assert pricing.integrate_spot(history, T0, h(2)) == pytest.approx(0.2)


def test_integrate_spot_without_history():
    assert pricing.integrate_spot([], T0, h(2)) == 0.0


def test_session_cost_uses_hourly_when_instance_cost_is_unknown():
    hourly = {"instance": 0.1, "ebs": 0.004, "ipv4": 0.005}
    assert pricing.session_cost(hourly, None, T0, h(2)) == pytest.approx(
        {"instance": 0.2, "ebs": 0.008, "ipv4": 0.01, "total": 0.218}
    )
    assert pricing.session_cost(hourly, 0.5, T0, h(2))["total"] == pytest.approx(0.518)
    assert pricing.session_cost({}, None, T0, h(2)) is None


def _price_list(usagetype, usd):
    return json.dumps(
        {
            "product": {"attributes": {"usagetype": usagetype}},
            "terms": {
                "OnDemand": {"t": {"priceDimensions": {"d": {"pricePerUnit": {"USD": str(usd)}}}}}
            },
        }
    )


def _clients():
    ec2 = boto3.client("ec2", region_name="ap-northeast-1")
    client = boto3.client("pricing", region_name="us-east-1")
    return ec2, client, Stubber(ec2), Stubber(client)


def test_hourly_on_demand_is_cached():
    ec2, client, _, stub = _clients()
    p = pricing.Pricing(ec2, client, "ap-northeast-1")
    stub.add_response(
        "get_products", {"PriceList": [_price_list("APN1-BoxUsage:m8g.xlarge", 0.23188)]}
    )
    stub.add_response(
        "get_products", {"PriceList": [_price_list("APN1-EBS:VolumeUsage.gp3", 0.096)]}
    )
    stub.add_response(
        "get_products",
        {
            "PriceList": [
                _price_list("APN1-PublicIPv4:IdleAddress", 0.004),
                _price_list("APN1-PublicIPv4:InUseAddress", 0.005),
            ]
        },
    )
    with stub:
        first = p.hourly("m8g.xlarge", "on-demand", "ap-northeast-1a", 30)
        # 2回目はAPIを呼ばない（Stubberに応答が残っていればエラーになる）
        second = p.hourly("m8g.xlarge", "on-demand", "ap-northeast-1a", 30)
    assert first == second
    assert first["instance"] == pytest.approx(0.23188)
    assert first["ebs"] == pytest.approx(0.096 * 30 / 730)
    assert first["ipv4"] == pytest.approx(0.005)


def test_spot_prices_now_takes_cheapest_az():
    ec2, client, stub, _ = _clients()
    stub.add_response(
        "describe_spot_price_history",
        {
            "SpotPriceHistory": [
                {"InstanceType": "m8g.xlarge", "AvailabilityZone": "a", "SpotPrice": "0.12"},
                {"InstanceType": "m8g.xlarge", "AvailabilityZone": "d", "SpotPrice": "0.10"},
                {"InstanceType": "m9g.xlarge", "AvailabilityZone": "c", "SpotPrice": "0.11"},
            ]
        },
        {
            "InstanceTypes": ["m8g.xlarge", "m9g.xlarge"],
            "ProductDescriptions": ["Linux/UNIX"],
            "StartTime": ANY,
        },
    )
    with stub:
        prices = pricing.Pricing(ec2, client, "ap-northeast-1").spot_prices_now(
            ["m8g.xlarge", "m9g.xlarge"]
        )
    assert prices == {"m8g.xlarge": 0.10, "m9g.xlarge": 0.11}


def test_instance_cost_integrates_spot_history():
    ec2, client, stub, _ = _clients()
    stub.add_response(
        "describe_spot_price_history",
        {
            "SpotPriceHistory": [
                {"Timestamp": h(1), "SpotPrice": "0.2"},
                {"Timestamp": h(-1), "SpotPrice": "0.1"},
            ]
        },
        {
            "InstanceTypes": ["m8g.xlarge"],
            "AvailabilityZone": "ap-northeast-1a",
            "ProductDescriptions": ["Linux/UNIX"],
            "StartTime": T0,
            "EndTime": h(2),
        },
    )
    record = {
        "market": "spot",
        "instance_type": "m8g.xlarge",
        "availability_zone": "ap-northeast-1a",
    }
    with stub:
        cost = pricing.Pricing(ec2, client, "ap-northeast-1").instance_cost(record, T0, h(2))
    assert cost == pytest.approx(0.3)
    on_demand = {**record, "market": "on-demand"}
    assert pricing.Pricing(ec2, client, "ap-northeast-1").instance_cost(on_demand, T0, h(2)) is None

import importlib.util
import os
from pathlib import Path

import pytest

os.environ.setdefault("AWS_DEFAULT_REGION", "ap-northeast-1")
os.environ["CLOUDFLARE_ZONE_ID"] = "zone"
os.environ["TOKEN_PARAMETER"] = "/ec2-dns-sync/cloudflare/api_token"

_spec = importlib.util.spec_from_file_location(
    "ec2_dns_sync", Path(__file__).parents[1] / "lambdas" / "ec2-dns-sync" / "handler.py"
)
dns = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(dns)

NAME = "vanilla.play.example.org"


class FakeCloudflare:
    def __init__(self):
        self.records = {}
        self.next_id = 0

    def add(self, name, content, comment):
        self.next_id += 1
        record_id = str(self.next_id)
        self.records[record_id] = {
            "id": record_id,
            "type": "A",
            "name": name,
            "content": content,
            "comment": comment,
        }
        return record_id

    def __call__(self, method, path="", body=None, query=None):
        if method == "GET":
            return [r for r in self.records.values() if r["name"] == query["name"]]
        if method == "POST":
            record_id = self.add(body["name"], body["content"], body["comment"])
            self.records[record_id].update(body)
            return self.records[record_id]
        record_id = path.lstrip("/")
        if method == "PUT":
            self.records[record_id].update(body)
            return self.records[record_id]
        if method == "DELETE":
            return self.records.pop(record_id)
        raise AssertionError(method)


@pytest.fixture
def cf(monkeypatch):
    fake = FakeCloudflare()
    monkeypatch.setattr(dns, "cloudflare", fake)
    return fake


@pytest.fixture
def instances(monkeypatch):
    table = {}
    monkeypatch.setattr(dns, "describe", lambda instance_id: table.get(instance_id))
    monkeypatch.setattr(dns, "IP_POLL_SECONDS", 0)
    monkeypatch.setattr(dns, "IP_WAIT_SECONDS", 0)
    return table


def _instance(ip="203.0.113.10", **tags):
    tags = {"DnsName": NAME, **tags}
    return {"PublicIpAddress": ip, "Tags": [{"Key": k, "Value": v} for k, v in tags.items()]}


def _event(instance_id, state):
    return {"detail": {"instance-id": instance_id, "state": state}}


def test_running_creates_record_with_owner(cf, instances):
    instances["i-1"] = _instance(DnsTtl="120")
    assert dns.handler(_event("i-1", "running")) == {"result": "created"}
    (record,) = cf.records.values()
    assert record["content"] == "203.0.113.10"
    assert record["comment"] == "managed-by=ec2-dns-sync;instance=i-1"
    assert record["ttl"] == 120
    assert record["proxied"] is False


def test_running_updates_record_owned_by_previous_instance(cf, instances):
    cf.add(NAME, "198.51.100.1", dns.owner_of("i-old"))
    instances["i-new"] = _instance()
    assert dns.handler(_event("i-new", "running")) == {"result": "updated"}
    (record,) = cf.records.values()
    assert record["content"] == "203.0.113.10"
    assert record["comment"] == dns.owner_of("i-new")


@pytest.mark.parametrize("comment", [None, "", "manual"])
def test_running_does_not_touch_unmanaged_record(cf, instances, comment):
    cf.add(NAME, "198.51.100.1", comment)
    instances["i-1"] = _instance()
    assert dns.handler(_event("i-1", "running")) == {"result": "skipped_unmanaged"}
    (record,) = cf.records.values()
    assert record["content"] == "198.51.100.1"


@pytest.mark.parametrize("state", ["shutting-down", "terminated"])
def test_terminate_deletes_own_record(cf, instances, state):
    cf.add(NAME, "203.0.113.10", dns.owner_of("i-1"))
    instances["i-1"] = _instance()
    assert dns.handler(_event("i-1", state)) == {"result": "deleted"}
    assert cf.records == {}


def test_delayed_terminate_does_not_delete_new_owner(cf, instances):
    cf.add(NAME, "203.0.113.20", dns.owner_of("i-new"))
    instances["i-old"] = _instance()
    assert dns.handler(_event("i-old", "terminated")) == {"result": "skipped_not_owner"}
    assert len(cf.records) == 1


def test_terminate_does_not_delete_unmanaged_record(cf, instances):
    cf.add(NAME, "198.51.100.1", "manual")
    instances["i-1"] = _instance()
    assert dns.handler(_event("i-1", "terminated")) == {"result": "skipped_not_owner"}
    assert len(cf.records) == 1


def test_instance_without_tag_is_ignored(cf, instances):
    instances["i-1"] = {"PublicIpAddress": "203.0.113.10", "Tags": [{"Key": "Name", "Value": "x"}]}
    for state in ("running", "terminated"):
        assert dns.handler(_event("i-1", state)) == {"result": "skipped_no_tag"}
    assert cf.records == {}


def test_unknown_instance_is_ignored(cf, instances):
    assert dns.handler(_event("i-missing", "running")) == {"result": "skipped_not_found"}


def test_running_without_public_ip(cf, instances):
    instances["i-1"] = _instance(ip=None)
    assert dns.handler(_event("i-1", "running")) == {"result": "skipped_no_ip"}
    assert cf.records == {}


def test_name_is_normalized_and_invalid_ttl_falls_back(cf, instances):
    instances["i-1"] = _instance(DnsName="Vanilla.Play.Example.org.", DnsTtl="abc")
    dns.handler(_event("i-1", "running"))
    (record,) = cf.records.values()
    assert record["name"] == NAME
    assert record["ttl"] == 60

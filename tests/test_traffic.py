import json
import subprocess
from types import SimpleNamespace

import pytest
from traffic import TrafficCounters


def test_setup_only_touches_owned_table_and_counts_ranges(monkeypatch, tmp_path):
    calls = []
    monkeypatch.setattr(subprocess, "run", lambda *a, **kw: calls.append((a, kw)))
    counter = TrafficCounters(
        [{"proto": "udp", "from": 8211, "to": 8212}], tmp_path / "traffic.json"
    )
    counter.setup()
    rules = calls[0][1]["input"]
    assert "flush ruleset" not in rules
    assert "flush table inet spot_play_traffic" in rules
    assert 'iifname != "lo" udp dport 8211-8212 counter name udp_8211_8212' in rules


def test_samples_keep_two_observations_and_clear_on_failure(monkeypatch, tmp_path):
    counter = TrafficCounters(
        [{"proto": "udp", "from": 8211, "to": 8211}], tmp_path / "traffic.json"
    )
    values = iter([100, 200, 300])

    def nft(*args, **kwargs):
        return SimpleNamespace(
            stdout=json.dumps(
                {"nftables": [{"counter": {"name": "udp_8211_8211", "bytes": next(values)}}]}
            )
        )

    monkeypatch.setattr(subprocess, "run", nft)
    for _ in range(3):
        counter.sample()
    data = json.loads(counter.path.read_text())
    assert [s["bytes"]["udp:8211-8211"] for s in data] == [200, 300]
    assert counter.path.stat().st_mode & 0o777 == 0o644

    def failed(*args, **kwargs):
        raise subprocess.CalledProcessError(1, "nft")

    monkeypatch.setattr(subprocess, "run", failed)
    with pytest.raises(subprocess.CalledProcessError):
        counter.sample()
    assert not counter.path.exists()
    assert counter.samples == []

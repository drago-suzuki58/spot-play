import importlib.util
import json
from pathlib import Path

import pytest

_spec = importlib.util.spec_from_file_location(
    "spot_play_runner", Path(__file__).parents[1] / "runner" / "spot_play_runner.py"
)
runner = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(runner)


def test_parse_env():
    text = """
# comment
LOADER=neoforge
HEAP_RATIO = 0.75
QUOTED="a b"
EMPTY=
WITH_EQ=a=b
"""
    assert runner.parse_env(text) == {
        "LOADER": "neoforge",
        "HEAP_RATIO": "0.75",
        "QUOTED": "a b",
        "EMPTY": "",
        "WITH_EQ": "a=b",
    }


def test_parse_env_rejects_invalid_line():
    with pytest.raises(ValueError):
        runner.parse_env("NOVALUE")


def _slot(**overrides):
    slot = {
        "instance_types": ["m8g.large"],
        "dns": "x.play.example.org",
        "ports": [{"proto": "tcp", "from": 25565, "to": 25565}],
    }
    slot.update(overrides)
    return json.dumps(slot)


def test_load_slot_json_fills_defaults():
    slot = runner.load_slot_json(_slot(lifecycle={"idle_minutes": 5}))
    assert slot["allow_on_demand_fallback"] is False
    assert slot["disk_gb"] == 30
    assert slot["lifecycle"] == {
        "idle_minutes": 5,
        "max_hours": 12,
        "checkpoint_minutes": 30,
        "start_timeout_minutes": 20,
    }


@pytest.mark.parametrize(
    "overrides",
    [
        {"instance_types": []},
        {"dns": ""},
        {"ports": [{"proto": "icmp", "from": 1, "to": 1}]},
        {"ports": [{"proto": "tcp", "from": "1", "to": 1}]},
        {"lifecycle": {"idle": 1}},
    ],
)
def test_load_slot_json_rejects_invalid(overrides):
    with pytest.raises(runner.SlotError):
        runner.load_slot_json(_slot(**overrides))

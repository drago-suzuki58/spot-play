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
        {"lifecycle": {"max_hours": 0}},
        {"lifecycle": {"max_hours": "1"}},
        {"lifecycle": {"max_hours": True}},
    ],
)
def test_load_slot_json_rejects_invalid(overrides):
    with pytest.raises(runner.SlotError):
        runner.load_slot_json(_slot(**overrides))


def test_load_slot_json_accepts_fractional_lifecycle():
    slot = runner.load_slot_json(_slot(lifecycle={"max_hours": 0.25}))
    assert slot["lifecycle"]["max_hours"] == 0.25


LIFECYCLE = {"idle_minutes": 15, "max_hours": 12, "checkpoint_minutes": 30}
MIN = 60
HOUR = 3600


def _monitor():
    return runner.Monitor(LIFECYCLE, started=1000.0)


def test_monitor_idle_after_consecutive_zero_players():
    m = _monitor()
    m.observe_players(1000 + 1 * MIN, 0)
    assert m.next_action(1000 + 15 * MIN, stopping=False) is None
    m.observe_players(1000 + 16 * MIN, 0)
    assert m.next_action(1000 + 16 * MIN, stopping=False) == "idle"


@pytest.mark.parametrize("count", [1, None])
def test_monitor_players_or_unknown_resets_idle(count):
    m = _monitor()
    m.observe_players(1000, 0)
    m.observe_players(1000 + 10 * MIN, count)
    m.observe_players(1000 + 11 * MIN, 0)
    assert m.next_action(1000 + 20 * MIN, stopping=False) is None
    assert m.next_action(1000 + 26 * MIN, stopping=False) == "idle"


def test_monitor_without_players_never_idles():
    m = _monitor()
    for minute in range(0, 12 * 60, 10):
        action = m.next_action(1000 + minute * MIN, stopping=False)
        assert action in (None, "checkpoint")


def test_monitor_checkpoint_interval():
    m = _monitor()
    assert m.next_action(1000 + 29 * MIN, stopping=False) is None
    assert m.next_action(1000 + 30 * MIN, stopping=False) == "checkpoint"
    assert m.next_action(1000 + 31 * MIN, stopping=False) is None
    assert m.next_action(1000 + 60 * MIN, stopping=False) == "checkpoint"


def test_monitor_max_uptime_takes_priority():
    m = _monitor()
    m.observe_players(1000, 0)
    assert m.next_action(1000 + 12 * HOUR, stopping=False) == "max_uptime"


def test_monitor_stopping_suppresses_actions_until_grace():
    m = _monitor()
    m.observe_players(1000, 0)
    assert m.next_action(1000 + 12 * HOUR, stopping=True) is None
    assert m.next_action(1000 + 13 * HOUR - 1, stopping=True) is None
    assert m.next_action(1000 + 13 * HOUR, stopping=True) == "shutdown"


def test_monitor_shutdown_even_if_not_stopping():
    m = _monitor()
    assert m.next_action(1000 + 13 * HOUR, stopping=False) == "shutdown"

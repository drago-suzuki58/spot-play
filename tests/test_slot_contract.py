import json

import pytest
import slot_contract


def _slot(**overrides):
    slot = {
        "instance_types": ["m8g.large"],
        "dns": "x.play.example.org",
        "ports": [{"proto": "tcp", "from": 25565, "to": 25565}],
    }
    slot.update(overrides)
    return json.dumps(slot)


def test_load_slot_json_fills_defaults():
    slot = slot_contract.load_slot_json(_slot(lifecycle={"idle_minutes": 5}))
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
    with pytest.raises(slot_contract.SlotError):
        slot_contract.load_slot_json(_slot(**overrides))


def test_load_slot_json_accepts_fractional_lifecycle():
    slot = slot_contract.load_slot_json(_slot(lifecycle={"max_hours": 0.25}))
    assert slot["lifecycle"]["max_hours"] == 0.25


@pytest.mark.parametrize("overrides", [{"disk_gb": 0}, {"allow_on_demand_fallback": "yes"}])
def test_load_slot_json_rejects_invalid_optional_fields(overrides):
    with pytest.raises(slot_contract.SlotError):
        slot_contract.load_slot_json(_slot(**overrides))


@pytest.mark.parametrize("name", ["minecraft-create", "a", "x9"])
def test_validate_slot_name_accepts(name):
    assert slot_contract.validate_slot_name(name) == name


@pytest.mark.parametrize("name", ["", "Upper", "a_b", "../x", "a/b"])
def test_validate_slot_name_rejects(name):
    with pytest.raises(slot_contract.SlotError):
        slot_contract.validate_slot_name(name)

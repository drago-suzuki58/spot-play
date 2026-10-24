"""Slotの契約（slot.json・Slot名）の検証。RunnerとController（discord Lambda）で共有する。

AL2023標準のPython 3.9で動くよう、標準ライブラリだけを使う。
"""

from __future__ import annotations

import json
import re

LIFECYCLE_DEFAULTS = {
    "idle_minutes": 15,
    "max_hours": 12,
    "checkpoint_minutes": 30,
    "start_timeout_minutes": 20,
}
SLOT_NAME = re.compile(r"[a-z0-9-]+")


class SlotError(ValueError):
    """Slotの内容が契約に合わない。"""


def validate_slot_name(name: str) -> str:
    if not SLOT_NAME.fullmatch(name):
        raise SlotError(f"invalid slot name: {name!r}")
    return name


def load_slot_json(text: str) -> dict:
    """slot.jsonを検証し、省略値を補う。"""
    slot = json.loads(text)
    if not isinstance(slot, dict):
        raise SlotError("slot.json must be an object")

    types = slot.get("instance_types")
    if not isinstance(types, list) or not types or not all(isinstance(t, str) for t in types):
        raise SlotError("instance_types must be a non-empty list of strings")

    if not isinstance(slot.get("dns"), str) or not slot["dns"]:
        raise SlotError("dns is required")

    ports = slot.get("ports")
    if not isinstance(ports, list):
        raise SlotError("ports must be a list")
    for port in ports:
        if (
            not isinstance(port, dict)
            or port.get("proto") not in ("tcp", "udp")
            or not all(isinstance(port.get(k), int) for k in ("from", "to"))
        ):
            raise SlotError(f"invalid port: {port!r}")

    lifecycle = slot.get("lifecycle", {})
    if not isinstance(lifecycle, dict):
        raise SlotError("lifecycle must be an object")
    unknown = set(lifecycle) - set(LIFECYCLE_DEFAULTS)
    if unknown:
        raise SlotError(f"unknown lifecycle keys: {sorted(unknown)}")
    for key, value in lifecycle.items():
        if isinstance(value, bool) or not isinstance(value, (int, float)) or value <= 0:
            raise SlotError(f"lifecycle.{key} must be a positive number")

    fallback = slot.setdefault("allow_on_demand_fallback", False)
    if not isinstance(fallback, bool):
        raise SlotError("allow_on_demand_fallback must be a boolean")
    disk_gb = slot.setdefault("disk_gb", 30)
    if isinstance(disk_gb, bool) or not isinstance(disk_gb, int) or disk_gb <= 0:
        raise SlotError("disk_gb must be a positive integer")

    slot["lifecycle"] = {**LIFECYCLE_DEFAULTS, **lifecycle}
    return slot

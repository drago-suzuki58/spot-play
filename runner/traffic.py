"""rootのRunnerがnftablesの受信量を採取し、ゲームユーザー向けに公開する。"""

from __future__ import annotations

import json
import subprocess
import time
from pathlib import Path

TRAFFIC_FILE = Path("/run/spot-play/traffic.json")
TABLE = "spot_play_traffic"


class TrafficCounters:
    def __init__(self, ports: list[dict], path: Path = TRAFFIC_FILE) -> None:
        self.path = path
        self.samples: list[dict] = []
        self.ports = sorted({(p["proto"], p["from"], p["to"]) for p in ports})
        for proto, first, last in self.ports:
            if proto not in ("tcp", "udp") or not 1 <= first <= last <= 65535:
                raise ValueError("invalid traffic counter port")

    def setup(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.unlink(missing_ok=True)
        # 自分のtableだけ初期化する。既存のファイアウォールやポリシーは変更しない。
        rules = [
            f"add table inet {TABLE}",
            f"flush table inet {TABLE}",
            f"add chain inet {TABLE} input {{ type filter hook input priority -10; policy accept; }}",
        ]
        for proto, first, last in self.ports:
            name = f"{proto}_{first}_{last}"
            port = str(first) if first == last else f"{first}-{last}"
            rules += [
                f"add counter inet {TABLE} {name}",
                f'add rule inet {TABLE} input iifname != "lo" {proto} dport {port} counter name {name}',
            ]
        subprocess.run(
            ["nft", "-f", "-"], input="\n".join(rules) + "\n", text=True, check=True, timeout=5
        )

    def sample(self) -> None:
        """失敗した区間は捨てる。古い観測を無通信の証拠にしない。"""
        try:
            result = subprocess.run(
                ["nft", "-j", "list", "counters", "table", "inet", TABLE],
                capture_output=True,
                text=True,
                check=True,
                timeout=5,
            )
            counters = {
                c["counter"]["name"]: c["counter"]["bytes"]
                for c in json.loads(result.stdout)["nftables"]
                if "counter" in c
            }
            values = {f"{p}:{a}-{b}": counters[f"{p}_{a}_{b}"] for p, a, b in self.ports}
            current = {"time": time.monotonic(), "bytes": values}
            self.samples = [*self.samples[-1:], current]
            temp = self.path.with_suffix(".tmp")
            temp.write_text(json.dumps(self.samples))
            temp.chmod(0o644)
            temp.replace(self.path)
        except Exception:
            self.samples = []
            self.path.unlink(missing_ok=True)
            raise

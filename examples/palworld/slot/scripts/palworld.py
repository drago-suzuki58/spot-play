"""Palworld Slot専用。設定とローカルREST API（標準ライブラリのみ）。"""

from __future__ import annotations

import argparse
import base64
import json
import os
import re
import secrets
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path


def work_dir() -> Path:
    return Path(os.environ["SP_WORK_DIR"])


def quote(value: str) -> str:
    if any(ord(c) < 32 for c in value):
        raise ValueError("control characters are not allowed in settings")
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


def set_option(text: str, key: str, value: str) -> str:
    pattern = rf'(?<!\w){re.escape(key)}=(?:"(?:[^"\\]|\\.)*"|[^,)]*)'
    if re.search(pattern, text):
        return re.sub(pattern, lambda _: f"{key}={value}", text)
    index = text.rfind(")")
    if index < 0:
        raise ValueError("OptionSettings not found")
    return text[:index] + f",{key}={value}" + text[index:]


def configure() -> None:
    password = os.environ["SERVER_PASSWORD"]
    if not password:
        raise ValueError("SERVER_PASSWORD is required")
    work = work_dir()
    admin = secrets.token_hex(24)
    admin_path = work / ".admin-password"
    admin_path.touch(mode=0o600, exist_ok=True)
    admin_path.chmod(0o600)
    admin_path.write_text(admin)
    template = (work / "DefaultPalWorldSettings.ini").read_text()
    options = {
        "ServerName": quote(os.environ["SERVER_NAME"]),
        "ServerPassword": quote(password),
        "AdminPassword": quote(admin),
        "ServerPlayerMaxNum": str(int(os.environ["MAX_PLAYERS"])),
        "PublicPort": str(int(os.environ["GAME_PORT"])),
        "RESTAPIEnabled": "True",
        "RESTAPIPort": str(int(os.environ["REST_PORT"])),
        "RCONEnabled": "False",
        "bIsUseBackupSaveData": "False",
    }
    for key, value in options.items():
        template = set_option(template, key, value)
    config = work / "Pal/Saved/Config/LinuxServer/PalWorldSettings.ini"
    config.parent.mkdir(parents=True, exist_ok=True)
    config.touch(mode=0o600, exist_ok=True)
    config.chmod(0o600)
    config.write_text(template)


def api(endpoint: str, body: dict | None = None) -> dict | None:
    password = (work_dir() / ".admin-password").read_text()
    auth = base64.b64encode(f"admin:{password}".encode()).decode()
    request = urllib.request.Request(
        f"http://127.0.0.1:{int(os.environ['REST_PORT'])}/v1/api/{endpoint}",
        data=json.dumps(body).encode() if body is not None else None,
        headers={"Authorization": f"Basic {auth}", "Content-Type": "application/json"},
        method="POST" if body is not None else "GET",
    )
    # ローカル管理用APIを環境のHTTPプロキシへ送らない。
    with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(
        request, timeout=10
    ) as response:
        data = response.read()
    return json.loads(data) if data else None


def server_alive() -> bool:
    pid = int((work_dir() / "server.pid").read_text())
    try:
        stat = Path(f"/proc/{pid}/stat").read_text()
    except FileNotFoundError:
        return False
    return stat.rsplit(")", 1)[1].split()[0] != "Z"


def stop() -> None:
    if not server_alive():
        # 死んでいるサーバーをcleanと扱わない。
        raise RuntimeError("server is not running")
    api("save", {})
    api("shutdown", {"waittime": 1, "message": "Saving and stopping"})
    while server_alive():
        time.sleep(1)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("command", choices=("configure", "ready", "players", "save", "stop"))
    args = parser.parse_args(argv)
    try:
        if args.command == "configure":
            configure()
        elif args.command == "ready":
            api("info")
        elif args.command == "players":
            print(len(api("players")["players"]))
        elif args.command == "save":
            api("save", {})
        else:
            stop()
    except (OSError, ValueError, KeyError, TypeError, RuntimeError) as e:
        # APIの応答本文・設定値には秘密を含み得るため表示しない。
        if args.command != "ready":
            print(f"palworld {args.command} failed ({type(e).__name__})", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

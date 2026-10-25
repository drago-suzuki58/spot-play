"""Discord REST APIの最小クライアント。"""

from __future__ import annotations

import json
import time
import urllib.error
import urllib.request

API = "https://discord.com/api/v10"
# 既定のUser-Agent（Python-urllib）はDiscordに拒否される
USER_AGENT = "DiscordBot (spot-play, 1.0)"
UNKNOWN_WEBHOOK = 10015
# 保留応答がDiscordに届く前に編集するとUnknown Webhookになるため、少し待って再試行する
EDIT_RETRY_DELAYS = (0.5, 1, 2, 4)


class DiscordError(RuntimeError):
    def __init__(self, method: str, status: int, detail: str) -> None:
        super().__init__(f"{method} failed: {status} {detail}")
        self.status = status
        try:
            self.code = json.loads(detail).get("code")
        except (ValueError, AttributeError):
            self.code = None


def request(
    method: str, path: str, body: dict | list | None = None, bot_token: str | None = None
) -> dict | list | None:
    """APIを呼ぶ。pathにinteraction tokenを含む場合があるため、エラーにpathを含めない。"""
    headers = {"User-Agent": USER_AGENT, "Content-Type": "application/json"}
    if bot_token:
        headers["Authorization"] = f"Bot {bot_token}"
    data = json.dumps(body).encode() if body is not None else None
    for _ in range(3):
        req = urllib.request.Request(API + path, method=method, data=data, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=10) as response:
                raw = response.read()
            return json.loads(raw) if raw else None
        except urllib.error.HTTPError as e:
            detail = e.read().decode(errors="replace")
            if e.code == 429:
                time.sleep(float(json.loads(detail).get("retry_after", 1)))
                continue
            raise DiscordError(method, e.code, detail) from e
    raise DiscordError(method, 429, "rate limited")


def edit_original(application_id: str, token: str, message: dict) -> None:
    path = f"/webhooks/{application_id}/{token}/messages/@original"
    for delay in (*EDIT_RETRY_DELAYS, None):
        try:
            request("PATCH", path, message)
            return
        except DiscordError as e:
            if e.code != UNKNOWN_WEBHOOK or delay is None:
                raise
            time.sleep(delay)


def followup(application_id: str, token: str, message: dict) -> None:
    request("POST", f"/webhooks/{application_id}/{token}", message)


def send_message(bot_token: str, channel_id: str, message: dict) -> dict:
    """送ったメッセージ（idを含む）を返す。"""
    return request("POST", f"/channels/{channel_id}/messages", message, bot_token=bot_token)


def edit_message(bot_token: str, channel_id: str, message_id: str, message: dict) -> None:
    path = f"/channels/{channel_id}/messages/{message_id}"
    request("PATCH", path, message, bot_token=bot_token)


def delete_message(bot_token: str, channel_id: str, message_id: str) -> None:
    request("DELETE", f"/channels/{channel_id}/messages/{message_id}", bot_token=bot_token)

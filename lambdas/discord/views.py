"""Discordに表示するメッセージ（Components V2）を組み立てる。"""

from __future__ import annotations

IS_COMPONENTS_V2 = 1 << 15
EPHEMERAL = 1 << 6

GREEN = 0x2ECC71
BLUE = 0x3498DB
ORANGE = 0xE67E22
GRAY = 0x95A5A6
RED = 0xE74C3C

PRIMARY, SECONDARY, SUCCESS, DANGER = 1, 2, 3, 4

STATES = {"pending": "起動中", "running": "稼働中"}
KINDS = {"final": "停止時", "checkpoint": "稼働中のcheckpoint"}
REASONS = {
    "user": "ユーザー操作",
    "idle": "無人状態が続いたため",
    "max_uptime": "最大稼働時間に達したため",
    "spot_interruption": "Spot中断",
    "start_failed": "起動失敗",
}
WARNINGS = {
    "CheckpointFailed": (
        "checkpointに失敗しました",
        "ゲームは稼働を続けています。停止時の保存は通常どおり行います。",
    ),
    "SaveFailed": (
        "保存に失敗しました",
        (
            "インスタンスは稼働を続けています。もう一度停止すると保存をやり直します。"
            "最大稼働時間の1時間後には保存せずに終了します。"
        ),
    ),
    "RunnerError": ("エラーが発生しました", ""),
}


def text(content: str) -> dict:
    return {"type": 10, "content": content}


def separator() -> dict:
    return {"type": 14, "divider": True, "spacing": 1}


def button(label: str, custom_id: str, style: int = SECONDARY) -> dict:
    return {"type": 2, "style": style, "label": label, "custom_id": custom_id}


def row(*buttons: dict) -> dict:
    return {"type": 1, "components": list(buttons)}


def container(color: int, *components: dict) -> dict:
    return {"type": 17, "accent_color": color, "components": list(components)}


def message(*components: dict) -> dict:
    return {"flags": IS_COMPONENTS_V2, "components": list(components)}


def card(color: int, title: str, body: str = "", *extra: dict) -> dict:
    """見出し・本文・追加コンポーネントを1つのContainerにまとめる。"""
    content = f"### {title}" + (f"\n{body}" if body else "")
    return container(color, text(content), *extra)


def notice(color: int, title: str, body: str = "") -> dict:
    return message(card(color, title, body))


def error(title: str, body: str = "") -> dict:
    return notice(RED, title, body)


# --- 状態 ---


def _tags(instance: dict) -> dict:
    return {t["Key"]: t["Value"] for t in instance.get("Tags", [])}


def _market(instance: dict) -> str:
    return "Spot" if instance.get("InstanceLifecycle") == "spot" else "オンデマンド"


def status_card(status: dict) -> dict:
    slot = status["slot"]
    instance = status["instance"]
    lines = []
    if instance:
        state = instance["State"]["Name"]
        launched = int(instance["LaunchTime"].timestamp())
        lines.append(
            f"**状態**　{STATES.get(state, state)} · {instance['InstanceType']} · {_market(instance)}"
        )
        lines.append(f"**接続先**　`{_tags(instance).get('DnsName', '?')}`")
        lines.append(f"**起動**　<t:{launched}:R>")
        color = GREEN if state == "running" else BLUE
        actions = row(
            button("停止", f"stop:{slot}", DANGER), button("状態を更新", f"status:{slot}")
        )
    else:
        lines.append("**状態**　停止中")
        color = GRAY
        actions = row(
            button("起動", f"start:{slot}", SUCCESS), button("状態を更新", f"status:{slot}")
        )
    state = status["state"]
    if state:
        saved = int(state["saved_at"].timestamp())
        kind = KINDS.get(state.get("kind", ""), state.get("kind", "不明"))
        lines.append(f"**最終保存**　<t:{saved}:f>（{kind}）")
    else:
        lines.append("**最終保存**　なし")
    return card(color, slot, "\n".join(lines), separator(), actions)


def status_message(statuses: list[dict]) -> dict:
    if not statuses:
        return notice(GRAY, "Slotがありません")
    # 1メッセージに含められるコンポーネント数に収める
    return message(*[status_card(s) for s in statuses[:8]])


def slot_list(slots: list[tuple[str, bool]]) -> dict:
    """(Slot名, 稼働中か)の一覧。"""
    if not slots:
        return notice(GRAY, "Slotがありません")
    sections = []
    for slot, running in slots[:20]:
        label = "稼働中" if running else "停止中"
        sections.append(
            {
                "type": 9,
                "components": [text(f"**{slot}**　{label}")],
                "accessory": button("状態", f"status:{slot}"),
            }
        )
    return message(container(BLUE, text("### Slot一覧"), separator(), *sections))


# --- 操作の結果 ---


def starting(slot: str, launched: dict, user: str) -> dict:
    market = "Spot" if launched["market"] == "spot" else "オンデマンド"
    body = (
        f"{launched['instance_type']} · {market} · `{launched['instance_id']}`\n"
        f"{user} が起動しました。接続できるようになったら通知します。"
    )
    return notice(BLUE, f"{slot} を起動しています", body)


def already_running(slot: str, instance_id: str | None) -> dict:
    if instance_id:
        return notice(GREEN, f"{slot} はすでに起動しています", f"`{instance_id}`")
    return notice(BLUE, f"{slot} は起動処理中です", "しばらく待ってから状態を確認してください。")


def stopping(slot: str, force: bool, user: str) -> dict:
    if force:
        return notice(ORANGE, f"{slot} を停止しています", f"{user} が保存せずに停止しました。")
    return notice(
        ORANGE, f"{slot} を停止しています", f"{user} が停止しました。保存してから終了します。"
    )


def not_running(slot: str) -> dict:
    return notice(GRAY, f"{slot} は起動していません")


def backup_saved(slot: str, name: str, state: dict) -> dict:
    saved = int(state["saved_at"].timestamp())
    kind = KINDS.get(state.get("kind"), "不明")
    return notice(
        GREEN,
        f"{slot} のバックアップを作成しました",
        f"**名前**　`{name}`\n**元の保存**　<t:{saved}:f>（{kind}）\n"
        "S3に保存済みのstateをコピーしました。現在のプレイ状況を保存する操作ではありません。",
    )


# --- 通知 ---


def ready(slot: str, dns: str) -> dict:
    return message(
        card(
            GREEN,
            f"{slot} に接続できます",
            f"**接続先**　`{dns}`",
            separator(),
            row(button("停止", f"stop:{slot}", DANGER), button("状態", f"status:{slot}")),
        )
    )


def runner_stopping(slot: str, reason: str) -> dict:
    return notice(ORANGE, f"{slot} を停止しています", f"**理由**　{REASONS.get(reason, reason)}")


def state_saved(slot: str) -> dict:
    return notice(GRAY, f"{slot} を保存しました")


def terminated(slot: str) -> dict:
    return notice(GRAY, f"{slot} は停止しました")


def warning(slot: str, detail_type: str, detail: str) -> dict:
    title, hint = WARNINGS.get(detail_type, (detail_type, ""))
    body = "\n".join(line for line in (f"`{detail}`" if detail else "", hint) if line)
    return error(f"{slot}: {title}", body)

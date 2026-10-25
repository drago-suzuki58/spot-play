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


def size_text(size: int) -> str:
    if size < 1024:
        return f"{size} B"
    value = size / 1024
    for unit in ("KB", "MB"):
        if value < 1024:
            return f"{value:.1f} {unit}"
        value /= 1024
    return f"{value:.1f} GB"


# 1メッセージのコンポーネント数（最大40）に収める。1件あたりSection・Text・Buttonの3つ
LIST_LIMIT = 12


def slot_list(entries: list[dict], total: int) -> dict:
    """先頭LIST_LIMIT件のSlotの一覧。

    entryは slot, running, dns（不明ならNone）, state（last_stateの結果）。
    """
    if not entries:
        return notice(GRAY, "Slotがありません")
    sections = []
    for entry in entries[:LIST_LIMIT]:
        slot, running, state = entry["slot"], entry["running"], entry["state"]
        details = [f"`{entry['dns']}`" if entry["dns"] else "接続先不明（slot.jsonを確認）"]
        if state:
            details.append(f"最終プレイ <t:{int(state['saved_at'].timestamp())}:R>")
            details.append(size_text(state["size"]))
        else:
            details.append("保存なし")
        accessory = (
            button("状態", f"status:{slot}")
            if running
            else button("起動", f"start:{slot}", SUCCESS)
        )
        sections.append(
            {
                "type": 9,
                "components": [
                    text(f"**{slot}**　{'稼働中' if running else '停止中'}\n" + " · ".join(details))
                ],
                "accessory": accessory,
            }
        )
    rest = total - len(sections)
    footer = [text(f"ほか{rest}件は `/spot status` で確認してください。")] if rest > 0 else []
    return message(container(BLUE, text("### Slot一覧"), separator(), *sections, *footer))


# --- 操作の結果 ---


def starting(slot: str, launched: dict, user: str, overridden: bool = False) -> dict:
    market = "Spot" if launched["market"] == "spot" else "オンデマンド"
    body = (
        f"{launched['instance_type']} · {market} · `{launched['instance_id']}`\n"
        f"{user} が起動しました。接続できるようになったら通知します。"
    )
    if overridden:
        body += "\n今回だけ指定したタイプで起動しています（slot.jsonは変更していません）。"
    return notice(BLUE, f"{slot} を起動しています", body)


def instance_type_spec(info: dict) -> str:
    """DescribeInstanceTypesの1件を「4 vCPU / 16 GiB」の形にする。"""
    memory_gib = info["MemoryInfo"]["SizeInMiB"] / 1024
    return f"{info['VCpuInfo']['DefaultVCpus']} vCPU / {memory_gib:g} GiB"


def config_updated(slot: str, old: list[str], new: list[str], running: bool) -> dict:
    body = (
        f"**変更前**　{', '.join(f'`{t}`' for t in old)}\n"
        f"**変更後**　{', '.join(f'`{t}`' for t in new)}"
    )
    if running:
        body += "\n稼働中のインスタンスには影響しません。次回の起動から反映されます。"
    return notice(GREEN, f"{slot} のインスタンスタイプを変更しました", body)


def already_running(status: dict) -> dict:
    """起動済みのSlotの接続先と状態を返す。"""
    return message(text(f"{status['slot']} はすでに起動しています。"), status_card(status))


def launch_in_progress(slot: str) -> dict:
    return notice(BLUE, f"{slot} は起動処理中です", "しばらく待ってから状態を確認してください。")


def confirm_force_stop(slot: str, instance_id: str) -> dict:
    # 確認の間に別のインスタンスへ入れ替わっても止めないよう、対象のIDをボタンに含める
    return message(
        card(
            ORANGE,
            f"{slot} を保存せずに停止しますか？",
            f"`{instance_id}`\n前回の保存以降の進行は失われます。",
            separator(),
            row(button("保存せずに停止", f"force-stop:{slot}:{instance_id}", DANGER)),
        )
    )


def force_stop_target_gone(slot: str) -> dict:
    return notice(
        GRAY, f"{slot} は停止しませんでした", "確認したインスタンスはもう稼働していません。"
    )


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
    note = f"**メモ**　{state['note']}\n" if state.get("note") else ""
    return notice(
        GREEN,
        f"{slot} のバックアップを作成しました",
        f"**名前**　`{name}`\n{note}**元の保存**　<t:{saved}:f>（{kind}）\n"
        "S3に保存済みのstateをコピーしました。現在のプレイ状況を保存する操作ではありません。",
    )


# --- 通知 ---


def ready(slot: str, dns: str, requested_by_id: str | None = None) -> dict:
    body = f"**接続先**　`{dns}`"
    if requested_by_id:
        body += f"\n<@{requested_by_id}> 起動が完了しました。"
    result = message(
        card(
            GREEN,
            f"{slot} に接続できます",
            body,
            separator(),
            row(button("停止", f"stop:{slot}", DANGER), button("状態", f"status:{slot}")),
        )
    )
    # 起動した人だけに通知し、ほかのメンションは鳴らさない
    result["allowed_mentions"] = {"users": [requested_by_id] if requested_by_id else []}
    return result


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

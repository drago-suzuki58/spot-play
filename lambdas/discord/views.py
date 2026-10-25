"""Discordに表示するメッセージ（Components V2）を組み立てる。"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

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


MARKETS = {"spot": "Spot", "on-demand": "オンデマンド"}


def usd(value: float) -> str:
    if 0 < value < 0.01:
        return "<$0.01"
    return f"${value:,.2f}"


def hourly_text(value: float) -> str:
    return f"${value:.4f}/h"


def duration_text(hours: float) -> str:
    seconds = int(hours * 3600)
    if seconds < 60:
        return f"{seconds}秒"
    minutes = seconds // 60
    if minutes < 60:
        return f"{minutes}分"
    return f"{minutes // 60}時間{minutes % 60}分"


def _when(value: str) -> int:
    return int(datetime.fromisoformat(value).timestamp())


def session_hours(record: dict) -> float:
    start = datetime.fromisoformat(record["launched_at"])
    end_text = record.get("terminated_at")
    end = datetime.fromisoformat(end_text) if end_text else datetime.now(timezone.utc)
    return max((end - start).total_seconds(), 0) / 3600


def _hourly_total(record: dict) -> float | None:
    hourly = record.get("hourly_usd") or {}
    if hourly.get("instance") is None:
        return None
    return sum(v for v in hourly.values() if v is not None)


def _cost_text(cost: float | None) -> str:
    return "料金不明" if cost is None else usd(cost)


def _stop_reason(record: dict) -> str:
    if record.get("forced"):
        return "保存せずに停止"
    reason = record.get("stop_reason")
    return REASONS.get(reason, reason) if reason else "停止理由不明"


def _session_summary(record: dict, cost: float | None) -> str:
    """「<t:…> · 2時間13分 · m9g.xlarge Spot · $0.23」"""
    market = MARKETS.get(record.get("market"), "")
    return " · ".join(
        [
            f"<t:{_when(record['launched_at'])}:f>",
            duration_text(session_hours(record)),
            f"{record['instance_type']} {market}".strip(),
            _cost_text(cost),
        ]
    )


def _ports_text(ports: list[dict]) -> str:
    if not ports:
        return "なし"
    return ", ".join(
        f"{p['proto']} {p['from']}" + (f"-{p['to']}" if p["to"] != p["from"] else "") for p in ports
    )


def _config_lines(config: dict | None) -> list[str]:
    if config is None:
        return ["**設定**　slot.jsonを読めません"]
    lifecycle = config["lifecycle"]
    fallback = (
        "Spotが取れなければオンデマンド" if config["allow_on_demand_fallback"] else "Spotのみ"
    )
    return [
        "**設定**　"
        + ", ".join(f"`{t}`" for t in config["instance_types"])
        + f" · {fallback} · ディスク {config['disk_gb']}GB",
        f"**ポート**　{_ports_text(config['ports'])}",
        (
            f"**自動停止**　無人{lifecycle['idle_minutes']:g}分"
            f" · 最大{lifecycle['max_hours']:g}時間"
            f" · checkpoint {lifecycle['checkpoint_minutes']:g}分ごと"
        ),
    ]


PHASES = {
    "preparing": "Slotの取得",
    "setup": "setup（OSの準備）",
    "restoring": "restore（データの展開）",
    "starting": "start（ゲームの起動）",
}
PHASE_STATES = {
    **{phase: f"起動中（{label}）" for phase, label in PHASES.items()},
    "running": "稼働中",
    "stopping": "停止処理中",
    "start_failed": "起動失敗",
}


def _t(value: str | None, style: str = "R") -> str:
    return f"<t:{_when(value)}:{style}>" if value else "?"


def _runtime_lines(runtime: dict, config: dict | None) -> list[str]:
    """Runnerの報告（runtime/<slot>.json）の表示。"""
    phase = runtime.get("phase", "")
    state = PHASE_STATES.get(phase, phase)
    if phase == "stopping" and runtime.get("stop_reason"):
        state += f"・{REASONS.get(runtime['stop_reason'], runtime['stop_reason'])}"
    lines = [f"**段階**　{state} · {_t(runtime.get('phase_started_at'))}から"]
    if phase == "running":
        players = runtime.get("players")
        if players is None:
            lines.append("**接続**　不明（人数が分からない間は無人停止しません）")
        else:
            lines.append(f"**接続**　{players}人（{_t(runtime.get('players_updated_at'))}）")
            if runtime.get("idle_stop_at"):
                lines.append(
                    f"**無人停止**　{_t(runtime.get('idle_since'))}から無人 · "
                    f"{_t(runtime['idle_stop_at'])}に停止"
                )
            elif config:
                lines.append(f"**無人停止**　無人{config['lifecycle']['idle_minutes']:g}分で停止")
        lines.append(f"**最大稼働**　{_t(runtime.get('max_uptime_at'))}に停止")
        checkpoint = []
        if runtime.get("next_checkpoint_at"):
            checkpoint.append(f"次 {_t(runtime['next_checkpoint_at'])}")
        if runtime.get("last_checkpoint_at"):
            result = "" if runtime.get("last_checkpoint_ok") else "（失敗）"
            checkpoint.append(f"前回 {_t(runtime['last_checkpoint_at'])}{result}")
        lines.append(f"**checkpoint**　{' · '.join(checkpoint) or 'なし'}")
    system = runtime.get("system") or {}
    if system:
        cpu = system.get("cpu_percent")
        lines.append(
            "**負荷**　"
            + (f"CPU {cpu:g}% · " if cpu is not None else "")
            + f"メモリ {system['mem_used_mb'] / 1024:.1f} / {system['mem_total_mb'] / 1024:.1f} GB"
            + f" · ディスク {system['disk_used_gb']:g} / {system['disk_total_gb']:g} GB"
        )
    stale = "（古い報告です。Runnerから報告が届いていません）" if runtime.get("stale") else ""
    lines.append(f"-# {_t(runtime.get('updated_at'))}の報告{stale}")
    return lines


def status_card(status: dict) -> dict:
    """statusは slot, instance, state に加え、任意で config, session, session_cost, runtime。"""
    slot = status["slot"]
    instance = status["instance"]
    session = status.get("session")
    cost = status.get("session_cost")
    lines = []
    if instance:
        state = instance["State"]["Name"]
        launched = int(instance["LaunchTime"].timestamp())
        az = instance.get("Placement", {}).get("AvailabilityZone")
        lines.append(
            f"**状態**　{STATES.get(state, state)} · {instance['InstanceType']} · {_market(instance)}"
            + (f" · {az}" if az else "")
        )
        address = instance.get("PublicIpAddress")
        lines.append(
            f"**接続先**　`{_tags(instance).get('DnsName', '?')}`"
            + (f"（{address}）" if address else "")
        )
        started_by = f"（{session['requested_by']}）" if session else ""
        lines.append(f"**起動**　<t:{launched}:R>{started_by}")
        hourly = _hourly_total(session) if session else None
        if hourly is not None:
            lines.append(f"**料金**　{hourly_text(hourly)} · ここまで約 {_cost_text(cost)}")
        if status.get("runtime"):
            lines += _runtime_lines(status["runtime"], status.get("config"))
        color = GREEN if state == "running" else BLUE
        actions = row(
            button("停止", f"stop:{slot}", DANGER), button("状態を更新", f"status:{slot}")
        )
    else:
        lines.append("**状態**　停止中")
        if session:
            lines.append(f"**前回**　{_session_summary(session, cost)} · {_stop_reason(session)}")
        color = GRAY
        actions = row(
            button("起動", f"start:{slot}", SUCCESS), button("状態を更新", f"status:{slot}")
        )
    state = status["state"]
    if state:
        saved = int(state["saved_at"].timestamp())
        kind = KINDS.get(state.get("kind", ""), state.get("kind", "不明"))
        lines.append(f"**最終保存**　<t:{saved}:f>（{kind}） · {size_text(state['size'])}")
    else:
        lines.append("**最終保存**　なし")
    if "config" in status:
        lines += _config_lines(status["config"])
    return card(color, slot, "\n".join(lines), separator(), actions)


# 1メッセージの文字数（合計4000）に収まるよう、まとめて表示する件数を絞る
STATUS_LIMIT = 4


def status_message(statuses: list[dict], total: int | None = None) -> dict:
    if not statuses:
        return notice(GRAY, "Slotがありません")
    rest = (total or len(statuses)) - len(statuses)
    footer = (
        [text(f"ほか{rest}件は `/spot status <slot>` で確認してください。")] if rest > 0 else []
    )
    return message(*[status_card(s) for s in statuses], *footer)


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

    entryは slot, running, dns（不明ならNone）, state（last_stateの結果）に加え、任意で
    instance, next_type, session（今回または前回の記録）, session_cost, month_usd。
    """
    if not entries:
        return notice(GRAY, "Slotがありません")
    sections = []
    for entry in entries[:LIST_LIMIT]:
        slot, running, state = entry["slot"], entry["running"], entry["state"]
        instance, session = entry.get("instance"), entry.get("session")
        head = ["稼働中" if running else "停止中"]
        if instance:
            head.append(f"{instance['InstanceType']} {_market(instance)}")
            runtime = entry.get("runtime")
            if runtime and not runtime.get("stale"):
                if runtime.get("phase") != "running":
                    head.append(PHASE_STATES.get(runtime.get("phase"), ""))
                elif runtime.get("players") is not None:
                    head.append(f"{runtime['players']}人")
            if session:
                head.append(duration_text(session_hours(session)))
                head.append(f"ここまで約 {_cost_text(entry.get('session_cost'))}")
        elif entry.get("next_type"):
            head.append(f"次回 {entry['next_type']}")
        details = [f"`{entry['dns']}`" if entry["dns"] else "接続先不明（slot.jsonを確認）"]
        if state:
            details.append(f"最終保存 <t:{int(state['saved_at'].timestamp())}:R>")
            details.append(size_text(state["size"]))
        else:
            details.append("保存なし")
        if session and not instance:
            details.append(
                f"前回 {duration_text(session_hours(session))} "
                f"{_cost_text(entry.get('session_cost'))}"
            )
        if "month_usd" in entry:
            details.append(f"今月 {usd(entry['month_usd'])}")
        accessory = (
            button("状態", f"status:{slot}")
            if running
            else button("起動", f"start:{slot}", SUCCESS)
        )
        sections.append(
            {
                "type": 9,
                "components": [text(f"**{slot}**　{' · '.join(head)}\n{' · '.join(details)}")],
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


def stop_target_gone(slot: str) -> dict:
    return notice(
        GRAY, f"{slot} は停止しませんでした", "確認したインスタンスはもう稼働していません。"
    )


def confirm_stop(slot: str, instance_id: str, players: int | None) -> dict:
    """接続中、または接続人数が分からないときの停止の確認。対象のIDをボタンに含める。"""
    title = (
        f"{slot} の接続人数が分かりません。停止しますか？"
        if players is None
        else f"{slot} には{players}人が接続中です。停止しますか？"
    )
    return message(
        card(
            ORANGE,
            title,
            "保存してから停止します。",
            separator(),
            row(button("停止する", f"stop-confirm:{slot}:{instance_id}", DANGER)),
        )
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


# --- バックアップの一覧と復元 ---

JST = timezone(timedelta(hours=9), "JST")
CUSTOM_ID_MAX_LENGTH = 100
# 一覧に表示する名前付きバックアップの数（文字数の上限に収める）
BACKUP_LIST_LIMIT = 15
VERSION_LIST_LIMIT = 10
SELECT_OPTION_LIMIT = 25


def _jst(value: datetime) -> str:
    """autocompleteや選択肢では <t:…> が使えないため、日本時間の文字列にする。"""
    return value.astimezone(JST).strftime("%m/%d %H:%M")


def restore_run_id(slot: str, source: str) -> str:
    return f"restore-run:{slot}:{source}"


def restore_option(slot: str, b: dict | None = None, v: dict | None = None) -> dict:
    """復元元の選択肢。valueは "backup:<name>" または "version:<VersionId>"。"""
    if b is not None:
        saved = b.get("saved_at")
        when = f"{_jst(saved)} 保存" if saved else f"{_jst(b['created_at'])} 作成"
        kind = KINDS.get(b.get("kind") or "", "")
        return {
            "label": f"名前付き: {b['name']}（{when}）",
            "value": f"backup:{b['name']}",
            "description": " · ".join(x for x in (kind, size_text(b["size"]), b.get("note")) if x),
        }
    kind = KINDS.get(v.get("kind") or "", "")
    return {
        "label": f"世代: {_jst(v['saved_at'])} · {size_text(v['size'])}"
        + ("（現行）" if v["is_latest"] else ""),
        "value": f"version:{v['version_id']}",
        "description": kind,
    }


def _backup_line(b: dict) -> str:
    parts = [f"`{b['name']}`"]
    if b.get("saved_at"):
        kind = KINDS.get(b.get("kind") or "", "不明")
        parts.append(f"元の保存 <t:{int(b['saved_at'].timestamp())}:f>（{kind}）")
    else:
        parts.append(f"<t:{int(b['created_at'].timestamp())}:f> 作成")
    parts.append(size_text(b["size"]))
    if b.get("note"):
        parts.append(f"メモ: {b['note']}")
    return " · ".join(parts)


def _version_line(v: dict) -> str:
    parts = [
        f"<t:{int(v['saved_at'].timestamp())}:f>",
        KINDS.get(v.get("kind") or "", "種類不明"),
        size_text(v["size"]),
    ]
    if v["is_latest"]:
        parts.append("**現行**")
    return " · ".join(parts)


def backup_list(slot: str, backups: list[dict], versions: list[dict], running: bool) -> dict:
    lines = [f"**名前付き**（{len(backups)}件）"]
    lines += [_backup_line(b) for b in backups[:BACKUP_LIST_LIMIT]] or ["なし"]
    if len(backups) > BACKUP_LIST_LIMIT:
        lines.append(f"ほか{len(backups) - BACKUP_LIST_LIMIT}件")
    lines.append("**stateの世代**")
    lines += [_version_line(v) for v in versions[:VERSION_LIST_LIMIT]] or ["なし"]
    if len(versions) > VERSION_LIST_LIMIT:
        lines.append(f"ほか{len(versions) - VERSION_LIST_LIMIT}件")
    lines.append("-# 過去の世代は少なくとも7日間残り、7日を過ぎても新しい5世代は残ります。")

    options = [restore_option(slot, b=b) for b in backups]
    options += [restore_option(slot, v=v) for v in versions if not v["is_latest"]]
    # 確認ボタンのcustom_idに収まらないものは選べない
    options = [
        {
            "label": o["label"][:100],
            "value": o["value"],
            **({"description": o["description"][:100]} if o["description"] else {}),
        }
        for o in options
        if len(restore_run_id(slot, o["value"])) <= CUSTOM_ID_MAX_LENGTH
    ][:SELECT_OPTION_LIMIT]
    extra = []
    if running:
        lines.append("-# 稼働中は復元できません。")
    elif options:
        select = {
            "type": 3,
            "custom_id": f"restore-select:{slot}",
            "placeholder": "復元するものを選ぶ",
            "options": options,
        }
        extra = [separator(), row(select)]
    return message(card(BLUE, f"{slot} のバックアップ", "\n".join(lines), *extra))


def _restore_source_text(target: dict) -> str:
    kind = KINDS.get(target.get("state_kind") or "", "種類不明")
    saved = f"<t:{int(target['saved_at'].timestamp())}:f>（{kind}）"
    if target["kind"] == "backup":
        return f"バックアップ `{target['name']}` · 元の保存 {saved}"
    return f"stateの世代 · {saved}"


def confirm_restore(slot: str, target: dict) -> dict:
    return message(
        card(
            ORANGE,
            f"{slot} を復元しますか？",
            f"**復元元**　{_restore_source_text(target)} · {size_text(target['size'])}\n"
            "今のstateは `pre-restore-<日時>` という名前で自動的にバックアップしてから置き換えます。"
            "復元の間は起動できません。",
            separator(),
            row(button("復元する", restore_run_id(slot, target["source"]), DANGER)),
        )
    )


def restored(slot: str, result: dict, user: str) -> dict:
    pre = result.get("pre_restore")
    pre_text = (
        f"**復元前のstate**　`{pre['name']}` にバックアップしました"
        if pre
        else "**復元前のstate**　なし"
    )
    return notice(
        GREEN,
        f"{slot} を復元しました",
        f"**復元元**　{_restore_source_text(result)}\n{pre_text}\n"
        f"{user} が復元しました。次回の起動から復元したstateで始まります。",
    )


def restoring(slot: str) -> dict:
    return notice(BLUE, f"{slot} は復元中です", "復元が終わってから起動してください。")


# --- 通知 ---


def _phase_times(record: dict) -> list[tuple[str, datetime]]:
    """起動の段階と開始時刻。イベントは順不同に届くため時刻で並べ、重複は最初のものを使う。"""
    seen = {}
    for entry in record.get("phases") or []:
        if entry.get("phase") in PHASES and entry["phase"] not in seen:
            seen[entry["phase"]] = datetime.fromisoformat(entry["at"])
    return sorted(seen.items(), key=lambda item: item[1])


def _seconds_text(start: datetime, end: datetime) -> str:
    return duration_text(max((end - start).total_seconds(), 0) / 3600)


def startup_breakdown(record: dict) -> str | None:
    """「起動まで 6分（インスタンス 1分 · Slotの取得 20秒 · …）」"""
    if not record.get("ready_at"):
        return None
    launched = datetime.fromisoformat(record["launched_at"])
    ready_at = datetime.fromisoformat(record["ready_at"])
    phases = _phase_times(record)
    total = f"起動まで {_seconds_text(launched, ready_at)}"
    if not phases:
        return total
    parts = [f"インスタンス {_seconds_text(launched, phases[0][1])}"]
    for i, (phase, started) in enumerate(phases):
        end = phases[i + 1][1] if i + 1 < len(phases) else ready_at
        parts.append(f"{PHASES[phase].split('（')[0]} {_seconds_text(started, end)}")
    return f"{total}（{' · '.join(parts)}）"


def progress(slot: str, record: dict) -> dict:
    """起動の進捗。RunnerProgressのたびに編集する。"""
    launched = datetime.fromisoformat(record["launched_at"])
    phases = _phase_times(record)
    starts = dict(phases)
    failed = record.get("start_error") is not None
    stopped = bool(record.get("terminated_at"))
    lines = []
    if phases:
        lines.append(f"インスタンスの起動　完了 · {_seconds_text(launched, phases[0][1])}")
    else:
        lines.append(f"インスタンスの起動　実行中 · <t:{int(launched.timestamp())}:R>から")
    for phase, label in PHASES.items():
        if phase not in starts:
            lines.append(f"{label}　待機")
            continue
        later = [at for _, at in phases if at > starts[phase]]
        if later:
            lines.append(f"{label}　完了 · {_seconds_text(starts[phase], min(later))}")
        elif failed or stopped:
            lines.append(f"{label}　失敗")
        else:
            lines.append(f"{label}　実行中 · <t:{int(starts[phase].timestamp())}:R>から")
    market = MARKETS.get(record.get("market"), "")
    lines.append(
        f"-# {record.get('requested_by', '?')} が起動 · {record['instance_type']} {market}"
    )
    if failed:
        title, color = f"{slot} を起動できませんでした", RED
        if record["start_error"]:
            lines.insert(0, f"`{record['start_error']}`")
    elif stopped:
        title, color = f"{slot} は起動前に停止しました", GRAY
    else:
        title, color = f"{slot} を起動しています", BLUE
    return notice(color, title, "\n".join(lines))


def ready(
    slot: str, dns: str, requested_by_id: str | None = None, record: dict | None = None
) -> dict:
    body = f"**接続先**　`{dns}`"
    if requested_by_id:
        body += f"\n<@{requested_by_id}> 起動が完了しました。"
    breakdown = startup_breakdown(record) if record else None
    if breakdown:
        body += f"\n-# {breakdown}"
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


def cost_breakdown(cost: dict) -> str:
    return (
        f"約 {usd(cost['total'])}（インスタンス {usd(cost['instance'])}"
        f" / EBS {usd(cost['ebs'])} / IPv4 {usd(cost['ipv4'])}）"
    )


def terminated(slot: str, record: dict | None = None) -> dict:
    if not record:
        return notice(GRAY, f"{slot} は停止しました")
    market = MARKETS.get(record.get("market"), "")
    body = f"**稼働**　{duration_text(session_hours(record))} · {record['instance_type']} {market}"
    if record.get("cost_usd"):
        body += f"\n**料金**　{cost_breakdown(record['cost_usd'])}"
    return notice(GRAY, f"{slot} は停止しました", body)


# --- 記録と料金 ---

COST_NOTE = (
    "EC2・EBS・Public IPv4の概算です。S3と通信料は含みません。"
    "月はUTCで区切り、月をまたぐ稼働は起動した月に数えます。"
)


def history(slot: str, rows: list[tuple[dict, float | None]]) -> dict:
    """(記録, 料金) を新しい順に並べる。"""
    if not rows:
        return notice(GRAY, f"{slot} の稼働記録はありません")
    lines = []
    for record, cost in rows:
        status = _stop_reason(record) if record.get("terminated_at") else "稼働中"
        lines.append(
            f"{_session_summary(record, cost)} · {record.get('requested_by', '?')} · {status}"
        )
    return notice(BLUE, f"{slot} の稼働記録（直近{len(rows)}件）", "\n".join(lines))


def cost_report(month: str, rows: dict[str, dict]) -> dict:
    """rowsはSlotごとの usd, hours, count, unknown（料金不明の回数）。"""
    if not rows:
        return notice(GRAY, f"{month} の稼働はありません", COST_NOTE)
    lines = []
    for slot, row in sorted(rows.items(), key=lambda item: -item[1]["usd"]):
        line = f"**{slot}**　{usd(row['usd'])} · {row['count']}回 · {duration_text(row['hours'])}"
        if row["unknown"]:
            line += f" · 料金不明 {row['unknown']}回"
        lines.append(line)
    total = sum(row["usd"] for row in rows.values())
    lines.append(f"**合計**　{usd(total)}")
    return notice(BLUE, f"{month} の料金", "\n".join(lines) + f"\n-# {COST_NOTE}")


def warning(slot: str, detail_type: str, detail: str) -> dict:
    title, hint = WARNINGS.get(detail_type, (detail_type, ""))
    body = "\n".join(line for line in (f"`{detail}`" if detail else "", hint) if line)
    return error(f"{slot}: {title}", body)

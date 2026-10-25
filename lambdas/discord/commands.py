"""スラッシュコマンドの定義。tools/discord-setup.py がDiscordへ登録する。"""

# バックアップのメモ。S3のユーザーメタデータ（合計2KB）にパーセントエンコードして収まる長さ
NOTE_MAX_LENGTH = 100

SLOT_OPTION = {
    "type": 3,  # STRING
    "name": "slot",
    "description": "Slot名",
    "required": True,
    "autocomplete": True,
}

COMMANDS = [
    {
        "name": "spot",
        "description": "ゲームサーバーを操作する",
        "type": 1,
        "options": [
            {
                "type": 1,  # SUB_COMMAND
                "name": "start",
                "description": "ゲームサーバーを起動する",
                "options": [
                    SLOT_OPTION,
                    {
                        "type": 3,
                        "name": "market",
                        "description": "購入方法（既定はSpot）",
                        "required": False,
                        "choices": [
                            {"name": "Spot", "value": "spot"},
                            {"name": "オンデマンド", "value": "on-demand"},
                        ],
                    },
                    {
                        "type": 3,
                        "name": "instance_type",
                        "description": "今回だけ使うインスタンスタイプ（slot.jsonは変更しない）",
                        "required": False,
                        "autocomplete": True,
                    },
                ],
            },
            {
                "type": 1,
                "name": "stop",
                "description": "保存してゲームサーバーを停止する",
                "options": [
                    SLOT_OPTION,
                    {
                        "type": 5,  # BOOLEAN
                        "name": "force",
                        "description": "保存せずに停止する（確認ボタンを表示）",
                        "required": False,
                    },
                ],
            },
            {
                "type": 1,
                "name": "status",
                "description": "状態を表示する",
                "options": [{**SLOT_OPTION, "required": False}],
            },
            {
                "type": 1,
                "name": "list",
                "description": "Slotの一覧を表示する",
            },
            {
                "type": 1,
                "name": "backups",
                "description": "名前付きバックアップとstateの世代を表示し、復元するものを選べる",
                "options": [SLOT_OPTION],
            },
            {
                "type": 1,
                "name": "restore",
                "description": "停止中のSlotのstateをバックアップから戻す（確認ボタンを表示）",
                "options": [
                    SLOT_OPTION,
                    {
                        "type": 3,
                        "name": "backup",
                        "description": "復元元（名前付きバックアップまたはstateの世代）",
                        "required": True,
                        "autocomplete": True,
                    },
                ],
            },
            {
                "type": 1,
                "name": "history",
                "description": "直近の稼働記録（時間・タイプ・起動者・停止理由・料金）を表示する",
                "options": [SLOT_OPTION],
            },
            {
                "type": 1,
                "name": "cost",
                "description": "月ごとのSlot別の料金（概算）を表示する",
                "options": [
                    {
                        "type": 3,
                        "name": "month",
                        "description": "YYYY-MM（UTC。省略時は今月）",
                        "required": False,
                    }
                ],
            },
            {
                "type": 1,
                "name": "config",
                "description": "slot.jsonのinstance_typesを書き換える（次回の起動から反映）",
                "options": [
                    SLOT_OPTION,
                    {
                        "type": 3,
                        "name": "instance_types",
                        "description": "優先順のインスタンスタイプ（カンマ区切り）",
                        "required": True,
                        "autocomplete": True,
                    },
                ],
            },
            {
                "type": 1,
                "name": "backup",
                "description": "最後に保存されたstateのバックアップを作る",
                "options": [
                    SLOT_OPTION,
                    {
                        "type": 3,
                        "name": "name",
                        "description": "バックアップ名（小文字の英数字とハイフン。省略時は日時）",
                        "required": False,
                    },
                    {
                        "type": 3,
                        "name": "note",
                        "description": "メモ",
                        "required": False,
                        "max_length": NOTE_MAX_LENGTH,
                    },
                ],
            },
        ],
    }
]

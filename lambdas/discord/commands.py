"""スラッシュコマンドの定義。tools/discord-setup.py がDiscordへ登録する。"""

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
                "options": [SLOT_OPTION],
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
                        "description": "保存せずに停止する",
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
                "name": "backup",
                "description": "最後に保存されたstateのバックアップを作る",
                "options": [
                    SLOT_OPTION,
                    {
                        "type": 3,
                        "name": "name",
                        "description": "バックアップ名（小文字の英数字とハイフン）",
                        "required": True,
                    },
                ],
            },
        ],
    }
]

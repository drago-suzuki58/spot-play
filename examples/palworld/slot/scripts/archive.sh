#!/bin/bash
# パスワード入りのPalWorldSettings.ini、ログ、バイナリは永続化しない
set -euo pipefail
cd "$SP_WORK_DIR"
paths=(Pal/Saved/SaveGames)
# DedicatedServerName（ワールドID）の復元にも必要
settings=Pal/Saved/Config/LinuxServer/GameUserSettings.ini
[[ ! -f "$settings" ]] || paths+=("$settings")
tar --zstd --exclude='*/backup' -cf "$1" "${paths[@]}"

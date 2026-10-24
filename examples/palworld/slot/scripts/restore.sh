#!/bin/bash
set -euo pipefail
cd "$SP_WORK_DIR"
if [[ -n "${SP_BASE_FILE:-}" ]]; then
  tar --zstd -xf "$SP_BASE_FILE"
fi

# サーバー本体はanonymousで取得できる。アカウントの認証情報は不要。
/opt/depotdownloader/DepotDownloader -app 2394010 -os linux -osarch 64 -dir "$SP_WORK_DIR" > download.log 2>&1
chmod +x Pal/Binaries/Linux/PalServer-Linux-Shipping

# Steamworks SDK Redistから64bitのsteamclient.soだけ取得する。
mkdir -p sdk "$HOME/.steam/sdk64"
printf '%s\n' linux64/steamclient.so > sdk-files.txt
/opt/depotdownloader/DepotDownloader -app 1007 -os linux -osarch 64 -dir "$SP_WORK_DIR/sdk" -filelist "$SP_WORK_DIR/sdk-files.txt" > sdk-download.log 2>&1
cp sdk/linux64/steamclient.so "$HOME/.steam/sdk64/steamclient.so"

if [[ -n "${SP_STATE_FILE:-}" ]]; then
  tar --zstd -xf "$SP_STATE_FILE"
fi

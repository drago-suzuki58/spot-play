#!/bin/bash
# AL2023 x86_64用。ゲームはネイティブ実行し、Steamの取得にDepotDownloaderを使う
set -euo pipefail
[[ "$SP_ARCH" == x86_64 ]] || { echo "Palworld requires x86_64" >&2; exit 1; }
dnf install -y libicu openssl-libs libstdc++ libatomic

version=3.4.0
sha256=a999dec66b4850fc961bd50366696d23c2d0fad7b18790e6a5647b2f19097a53
install_dir=/opt/depotdownloader
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
curl -fsSL --retry 3 "https://github.com/SteamRE/DepotDownloader/releases/download/DepotDownloader_${version}/DepotDownloader-linux-x64.zip" -o "$work/depot.zip"
echo "$sha256  $work/depot.zip" | sha256sum -c -
mkdir -p "$install_dir"
python3 -m zipfile -e "$work/depot.zip" "$install_dir"
chmod 0755 "$install_dir/DepotDownloader"

# REST APIはlocalhostからのみ利用する。ゲームユーザーにはnftの権限を渡さない。
# SGにもRESTのポートは追加しない。
[[ "$REST_PORT" =~ ^[0-9]+$ ]] && (( REST_PORT >= 1 && REST_PORT <= 65535 ))
nft -f - <<EOF
add table inet palworld_api
flush table inet palworld_api
add chain inet palworld_api input { type filter hook input priority -20; policy accept; }
add rule inet palworld_api input iifname != "lo" tcp dport $REST_PORT drop
EOF

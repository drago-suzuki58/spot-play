#!/bin/bash
# Vanilla Minecraft Java Editionのbase.tar.zstを作る
# 使い方: MINECRAFT_EULA=true ./make-vanilla-base.sh <output-file> [version]
# versionを省略すると最新のリリース版を使う
set -euo pipefail

if [[ "${MINECRAFT_EULA:-}" != "true" ]]; then
  echo "Minecraft EULA (https://aka.ms/MinecraftEULA) に同意する場合は MINECRAFT_EULA=true を指定してください" >&2
  exit 1
fi

out=$(realpath "$1")
version=${2:-}
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT

read -r version url sha1 java < <(python3 - "$version" <<'EOF'
import json
import sys
import urllib.request

with urllib.request.urlopen("https://piston-meta.mojang.com/mc/game/version_manifest_v2.json") as r:
    manifest = json.load(r)
version = sys.argv[1] or manifest["latest"]["release"]
entry = next(v for v in manifest["versions"] if v["id"] == version)
with urllib.request.urlopen(entry["url"]) as r:
    detail = json.load(r)
server = detail["downloads"]["server"]
print(version, server["url"], server["sha1"], detail["javaVersion"]["majorVersion"])
EOF
)

curl -sSfL -o "$work/server.jar" "$url"
echo "$sha1  $work/server.jar" | sha1sum -c --quiet
echo "eula=true" > "$work/eula.txt"
tar --zstd -C "$work" -cf "$out" server.jar eula.txt

echo "created $out (Minecraft $version)"
echo "slot.env の JAVA_VERSION を $java にしてください"

#!/bin/bash
# 使い方: MINECRAFT_EULA=true bash make-neoforge-base.sh <output> <neoforge-version> [pack-dir]
# Java 21とcurlが必要。pack-dirにはサーバー用mods・configなどを置く（ワールドはstateへ）。
set -euo pipefail

if [[ "${MINECRAFT_EULA:-}" != "true" ]]; then
  echo "Minecraft EULA (https://aka.ms/MinecraftEULA) に同意する場合は MINECRAFT_EULA=true を指定してください" >&2
  exit 1
fi
out=$(realpath "$1")
version=$2
if [[ ! "$version" =~ ^[0-9]+\.[0-9]+\.[0-9]+(-beta)?$ ]]; then
  echo "invalid NeoForge version" >&2
  exit 1
fi
if [[ -e "$out" ]]; then
  echo "output already exists; refusing to overwrite" >&2
  exit 1
fi
pack=${3:-}
[[ -z "$pack" ]] || pack=$(realpath "$pack")
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
url="https://maven.neoforged.net/releases/net/neoforged/neoforge/$version/neoforge-$version-installer.jar"
curl -fsSL "$url" -o "$work/installer.jar"
sha=$(curl -fsSL "$url.sha256")
[[ "$sha" =~ ^[0-9a-fA-F]{64}$ ]]
echo "$sha  $work/installer.jar" | sha256sum -c --quiet
if [[ -n "$pack" ]]; then
  cp -a "$pack/." "$work/"
fi
(
  cd "$work"
  java -jar installer.jar --installServer > install.log 2>&1 || { cat install.log >&2; exit 1; }
  test -f "libraries/net/neoforged/neoforge/$version/unix_args.txt"
  printf 'eula=true\n' > eula.txt
  # 起動はSlotのstart.shから直接Javaを呼ぶため、生成されたrun.shは使用しない。
  rm -f installer.jar install.log installer.jar.log run.sh run.bat user_jvm_args.txt
  tar --zstd -cf "$out" .
)
echo "created $out (NeoForge $version)"
echo "JAVA_VERSION=21"
echo "SERVER_ARGS_FILE=libraries/net/neoforged/neoforge/$version/unix_args.txt"

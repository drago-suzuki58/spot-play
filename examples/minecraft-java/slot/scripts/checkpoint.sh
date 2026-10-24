#!/bin/bash
# 稼働中に整合したstateを出力する: save-off → save-all flush → archive → save-on
set -euo pipefail
out=$1
scripts_dir=$(dirname "$0")

rcon() { python3 "$scripts_dir/rcon.py" "$@"; }

rcon save-off
trap 'rcon save-on' EXIT
rcon save-all flush
bash "$scripts_dir/archive.sh" "$out"

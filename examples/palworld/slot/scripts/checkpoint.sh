#!/bin/bash
set -euo pipefail
scripts_dir=$(cd "$(dirname "$0")" && pwd)
python3 "$scripts_dir/palworld.py" save
bash "$scripts_dir/archive.sh" "$1"

#!/bin/bash
set -euo pipefail
scripts_dir=$(cd "$(dirname "$0")" && pwd)
exec python3 "$scripts_dir/palworld.py" players

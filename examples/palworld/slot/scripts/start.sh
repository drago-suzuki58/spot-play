#!/bin/bash
set -euo pipefail
cd "$SP_WORK_DIR"
scripts_dir=$(cd "$(dirname "$0")" && pwd)
python3 "$scripts_dir/palworld.py" configure
export LD_LIBRARY_PATH="$HOME/.steam/sdk64:${LD_LIBRARY_PATH:-}"
nohup Pal/Binaries/Linux/PalServer-Linux-Shipping Pal "-port=$GAME_PORT" > server.log 2>&1 < /dev/null &
echo $! > server.pid
while ! python3 "$scripts_dir/palworld.py" ready; do
  kill -0 "$(cat server.pid)" 2>/dev/null || { echo "server exited before ready" >&2; exit 1; }
  sleep 5
done
echo "server is ready"

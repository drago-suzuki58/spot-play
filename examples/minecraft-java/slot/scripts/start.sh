#!/bin/bash
# サーバーをバックグラウンドで起動し、RCONが応答したら終了する
set -euo pipefail
cd "$SP_WORK_DIR"
scripts_dir=$(dirname "$0")

set_prop() {
  if grep -q "^$1=" server.properties; then
    sed -i "s|^$1=.*|$1=$2|" server.properties
  else
    echo "$1=$2" >> server.properties
  fi
}

# RCONパスワードは起動ごとに生成し、stateには含めない
rcon_password=$(head -c 32 /dev/urandom | base64 | tr -dc 'A-Za-z0-9')
(umask 077 && printf '%s' "$rcon_password" > .rcon-password)

touch server.properties
set_prop server-port "$GAME_PORT"
set_prop enable-rcon true
set_prop rcon.port "$RCON_PORT"
set_prop rcon.password "$rcon_password"
# 26.3以降は white-list の既定値が true
if [[ -n "${WHITELIST_PLAYERS:-}" ]]; then
  set_prop white-list true
else
  set_prop white-list false
fi

heap_mb=${HEAP_MB:-}
if [[ -z "$heap_mb" ]]; then
  heap_mb=$(awk -v m="$SP_MEM_MB" -v r="$HEAP_RATIO" 'BEGIN { printf "%d", m * r }')
fi
if [[ ! "$heap_mb" =~ ^[1-9][0-9]*$ ]] || (( heap_mb >= SP_MEM_MB )); then
  echo "heap must be positive and smaller than instance memory" >&2
  exit 1
fi
if [[ -n "${SERVER_ARGS_FILE:-}" ]]; then
  launch_args=("@$SERVER_ARGS_FILE")
else
  launch_args=(-jar "$SERVER_JAR")
fi
mkdir -p logs
setsid nohup java "-Xms${heap_mb}M" "-Xmx${heap_mb}M" "${launch_args[@]}" nogui \
  >> logs/console.log 2>&1 < /dev/null &
pid=$!
echo "$pid" > server.pid

while ! python3 "$scripts_dir/rcon.py" list > /dev/null 2>&1; do
  if ! kill -0 "$pid" 2> /dev/null; then
    echo "server exited during startup" >&2
    tail -n 50 logs/console.log >&2
    exit 1
  fi
  sleep 5
done

for player in ${WHITELIST_PLAYERS:-}; do
  python3 "$scripts_dir/rcon.py" whitelist add "$player"
done
echo "server is ready"

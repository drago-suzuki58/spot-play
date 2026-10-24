#!/bin/bash
# RCONでstopを送り、プロセスの終了を待つ。正規手順で止められなければ非0を返す
set -uo pipefail
cd "$SP_WORK_DIR"
scripts_dir=$(dirname "$0")

pid=$(cat server.pid 2> /dev/null) || exit 1
kill -0 "$pid" 2> /dev/null || exit 1

clean=0
if ! python3 "$scripts_dir/rcon.py" stop; then
  echo "rcon stop failed; sending SIGTERM" >&2
  clean=1
  kill -TERM "$pid"
fi

for _ in $(seq 1 120); do
  if ! kill -0 "$pid" 2> /dev/null; then
    exit "$clean"
  fi
  sleep 2
done

echo "server did not exit; sending SIGKILL" >&2
kill -KILL "$pid"
exit 1

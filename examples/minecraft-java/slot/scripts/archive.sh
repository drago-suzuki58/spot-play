#!/bin/bash
# STATE_PATHSのうち存在するものをzstd圧縮tarにまとめる
set -euo pipefail
out=$1
cd "$SP_WORK_DIR"

paths=()
for path in $STATE_PATHS; do
  if [[ -e "$path" ]]; then
    paths+=("$path")
  fi
done

if (( ${#paths[@]} == 0 )); then
  echo "nothing to archive" >&2
  exit 1
fi

tar --zstd -cf "$out" "${paths[@]}"

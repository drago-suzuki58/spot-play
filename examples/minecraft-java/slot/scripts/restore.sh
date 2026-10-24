#!/bin/bash
set -euo pipefail
cd "$SP_WORK_DIR"

if [[ -n "${SP_BASE_FILE:-}" ]]; then
  tar --zstd -xf "$SP_BASE_FILE"
fi
if [[ -n "${SP_STATE_FILE:-}" ]]; then
  tar --zstd -xf "$SP_STATE_FILE"
fi

if [[ ! -f "$SERVER_JAR" ]]; then
  echo "$SERVER_JAR not found; base.tar.zst is required" >&2
  exit 1
fi

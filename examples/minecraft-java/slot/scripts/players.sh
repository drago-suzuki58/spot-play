#!/bin/bash
set -euo pipefail

exec sp-probe mcping "$GAME_PORT"

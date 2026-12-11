#!/usr/bin/env bash
# 本地可重演验收：一键跑完三边演练（含 810k 规模腿子进程）。
set -euo pipefail
cd "$(dirname "$0")"
export PYTHONPATH="$(pwd)${PYTHONPATH:+:$PYTHONPATH}"
exec python3 -m currentflow.acceptance "$@"

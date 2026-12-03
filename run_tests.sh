#!/usr/bin/env bash
# 运行 powerfleet 全部单元测试（纯标准库 unittest）。
set -euo pipefail
cd "$(dirname "$0")"
python3 -m unittest discover -s tests -v "$@"

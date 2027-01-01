#!/usr/bin/env bash
# 安装入口：转发到 core/install.sh
# 用法：bash install.sh [--autostart]
set -euo pipefail
exec bash "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/core/install.sh" "$@"

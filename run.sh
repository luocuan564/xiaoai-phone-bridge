#!/usr/bin/env bash
# 兼容入口：转发到 scripts/bridge.sh
# 推荐直接使用: ./scripts/bridge.sh start|stop|status|...
exec "$(cd "$(dirname "$0")" && pwd)/scripts/bridge.sh" "${@:-status}"

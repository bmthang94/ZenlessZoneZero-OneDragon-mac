#!/bin/bash
# 无界面运行一遍一条龙：等你输入 sudo 密码 -> 运行 -> 关游戏 -> 通知并排下一次询问
set -uo pipefail

BOT_DIR="$(cd -- "$(dirname "$0")" && pwd)"
PROJECT_DIR="$(cd -- "$BOT_DIR/../../.." && pwd)"
USER_HOME="${HOME:?无法确定当前用户的 HOME}"
PY="$PROJECT_DIR/.venv/bin/python"
FLOW=("$PY" "$BOT_DIR/od_flow.py")
PASSWORD_TIMEOUT_SECONDS="${OD_BOT_PASSWORD_TIMEOUT:-1800}"
DRY_RUN="${OD_BOT_DRY_RUN:-0}"
DONE_ARGS=()
[[ "$DRY_RUN" == "1" ]] && DONE_ARGS=(--dry-run)

if [[ "$(uname -s)" != "Darwin" || "$(id -u)" -eq 0 ]]; then
    echo "请以 macOS 登录用户运行，不要使用 sudo。"
    exit 1
fi

UV_BIN="$(command -v uv 2>/dev/null || true)"
if [[ -z "$UV_BIN" ]]; then
    for candidate in "$USER_HOME/.local/bin/uv" /opt/homebrew/bin/uv /usr/local/bin/uv; do
        [[ -x "$candidate" ]] && UV_BIN="$candidate" && break
    done
fi
if [[ -z "$UV_BIN" || ! -x "$PY" ]]; then
    echo "找不到 uv 或项目虚拟环境，请先在项目目录运行：uv sync"
    "${FLOW[@]}" done ${DONE_ARGS[@]+"${DONE_ARGS[@]}"} --exit-code 2
    exit 2
fi

if ! "$PROJECT_DIR/tools/macos/build_vhid_click_client.sh"; then
    echo "虚拟 HID 点击客户端构建失败。"
    "${FLOW[@]}" done ${DONE_ARGS[@]+"${DONE_ARGS[@]}"} --exit-code 3
    exit 3
fi

echo "需要管理员授权启动 Karabiner 虚拟 HID 客户端，请在 ${PASSWORD_TIMEOUT_SECONDS} 秒内输入密码。"
if ! /usr/bin/perl -e 'alarm shift; exec @ARGV' "$PASSWORD_TIMEOUT_SECONDS" sudo -v; then
    echo "未在限定时间内完成管理员授权，本次取消。"
    "${FLOW[@]}" password-timeout
    exit 4
fi
"${FLOW[@]}" password-ok

if [[ "$DRY_RUN" == "1" ]]; then
    echo "演练模式：密码已通过，跳过守护进程、游戏和一条龙。"
    "${FLOW[@]}" done ${DONE_ARGS[@]+"${DONE_ARGS[@]}"} --exit-code 0
    exit 0
fi

VHID_DAEMON_STARTED=0
VHID_DAEMON="/Library/Application Support/org.pqrs/Karabiner-DriverKit-VirtualHIDDevice/Applications/Karabiner-VirtualHIDDevice-Daemon.app/Contents/MacOS/Karabiner-VirtualHIDDevice-Daemon"
cleanup_vhid_daemon() {
    if [[ "$VHID_DAEMON_STARTED" -eq 1 ]]; then
        sudo -n pkill -f "Karabiner-VirtualHIDDevice-Daemon" >/dev/null 2>&1 || true
    fi
}
trap cleanup_vhid_daemon EXIT

if ! pgrep -f "Karabiner-VirtualHIDDevice-Daemon" >/dev/null 2>&1; then
    if [[ ! -x "$VHID_DAEMON" ]]; then
        echo "找不到 Karabiner 虚拟 HID 守护进程：$VHID_DAEMON"
        "${FLOW[@]}" done ${DONE_ARGS[@]+"${DONE_ARGS[@]}"} --exit-code 5
        exit 5
    fi
    echo "Karabiner 虚拟 HID 守护进程未运行，正在后台启动。"
    sudo "$VHID_DAEMON" >/tmp/od_vhid_daemon.log 2>&1 &
    VHID_DAEMON_STARTED=1
    for _ in $(seq 1 60); do
        pgrep -f "Karabiner-VirtualHIDDevice-Daemon" >/dev/null 2>&1 && break
        sleep 0.5
    done
    if ! pgrep -f "Karabiner-VirtualHIDDevice-Daemon" >/dev/null 2>&1; then
        echo "守护进程未能启动，日志：/tmp/od_vhid_daemon.log"
        "${FLOW[@]}" done ${DONE_ARGS[@]+"${DONE_ARGS[@]}"} --exit-code 6
        exit 6
    fi
    sleep 2
fi

UV_ARGS=(run --project "$PROJECT_DIR" --no-sync)
[[ -f "$PROJECT_DIR/.env" ]] && UV_ARGS+=(--env-file "$PROJECT_DIR/.env")
UV_ARGS+=("$PROJECT_DIR/src/zzz_od/application/zzz_application_launcher.py" --close-game)

USER_PATH="$USER_HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin:$(dirname "$UV_BIN")"

cd "$PROJECT_DIR"
echo "开始运行一条龙（无界面，结束后关闭游戏）。"
/usr/bin/env \
    "HOME=$USER_HOME" \
    "PATH=$USER_PATH" \
    "PYTHONPATH=$PROJECT_DIR/src" \
    "$UV_BIN" "${UV_ARGS[@]}"
EXIT_CODE=$?

echo "一条龙运行结束，退出码：$EXIT_CODE"
"${FLOW[@]}" done ${DONE_ARGS[@]+"${DONE_ARGS[@]}"} --exit-code "$EXIT_CODE"
exit "$EXIT_CODE"

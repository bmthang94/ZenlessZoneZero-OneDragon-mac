#!/bin/bash
set -euo pipefail

MODE="combined"
if [[ $# -gt 1 ]]; then
    echo "Usage: $0 [--audio-only]" >&2
    exit 2
fi
case "${1-}" in
    "") ;;
    --audio-only) MODE="audio-only" ;;
    *)
        echo "Usage: $0 [--audio-only]" >&2
        exit 2
        ;;
esac

PROJECT_DIR="$(cd -- "$(dirname "$0")/../.." && pwd)"
BUILD_DIR="$PROJECT_DIR/.install/macos-vhid"
SOURCE_DIR="$BUILD_DIR/upstream"
CLIENT_SOURCE="$PROJECT_DIR/tools/macos/vhid_click_client.cpp"
CLIENT_BINARY="$BUILD_DIR/vhid-click-client"
AUDIO_SOURCE="$PROJECT_DIR/tools/macos/sck_audio_capture.mm"
AUDIO_DYLIB="$BUILD_DIR/libod_sck_audio.dylib"

if [[ "$(uname -s)" != "Darwin" ]]; then
    echo "虚拟 HID 点击客户端只能在 macOS 上构建。" >&2
    exit 1
fi

mkdir -p "$BUILD_DIR"

if [[ "$MODE" == "combined" ]]; then
    if [[ ! -d "$SOURCE_DIR/.git" ]]; then
        if [[ -e "$SOURCE_DIR" ]]; then
            echo "上游源码目录存在但不是 Git 仓库：$SOURCE_DIR" >&2
            exit 1
        fi
        git clone --depth 1 --branch v8.7.0 \
            https://github.com/pqrs-org/Karabiner-DriverKit-VirtualHIDDevice.git \
            "$SOURCE_DIR"
    fi

    UPSTREAM_TAG="$(git -C "$SOURCE_DIR" describe --tags --exact-match HEAD 2>/dev/null || true)"
    if [[ "$UPSTREAM_TAG" != "v8.7.0" ]]; then
        echo "Karabiner 客户端源码版本不匹配：预期 v8.7.0，实际 ${UPSTREAM_TAG:-未知版本}" >&2
        exit 1
    fi
fi

CLANGXX="$(xcrun --find clang++)"
MACOS_SDK="$(xcrun --show-sdk-path)"

if [[ "$MODE" == "combined" ]]; then
    if [[ ! -x "$CLIENT_BINARY" || "$CLIENT_SOURCE" -nt "$CLIENT_BINARY" ]]; then
        tmp_binary="$CLIENT_BINARY.tmp.$$"
        rm -f "$tmp_binary"
        "$CLANGXX" \
            -std=c++23 \
            -O2 \
            -Wall \
            -Wextra \
            -isysroot "$MACOS_SDK" \
            -I "$SOURCE_DIR/include" \
            -I "$SOURCE_DIR/vendor/vendor/include" \
            "$CLIENT_SOURCE" \
            -o "$tmp_binary" \
            -pthread

        chmod 755 "$tmp_binary"
        mv -f "$tmp_binary" "$CLIENT_BINARY"
        echo "已构建虚拟 HID 点击客户端：$CLIENT_BINARY"
    fi
fi

if [[ ! -f "$AUDIO_SOURCE" ]]; then
    if [[ "$MODE" == "audio-only" ]]; then
        echo "Audio capture source is missing: $AUDIO_SOURCE" >&2
        exit 1
    fi
elif [[ -d "$AUDIO_DYLIB" ]]; then
    echo "Audio library destination is a directory; refusing to build into it: $AUDIO_DYLIB" >&2
    if [[ "$MODE" == "audio-only" ]]; then
        exit 1
    fi
elif [[ ! -f "$AUDIO_DYLIB" || "$AUDIO_SOURCE" -nt "$AUDIO_DYLIB" ]]; then
    tmp_audio="$AUDIO_DYLIB.tmp.$$"
    trap 'rm -f "$tmp_audio"' EXIT
    "$CLANGXX" \
        -std=c++17 \
        -O2 \
        -Wall \
        -Wextra \
        -fobjc-arc \
        -dynamiclib \
        -isysroot "$MACOS_SDK" \
        -framework ScreenCaptureKit \
        -framework CoreMedia \
        -framework CoreAudio \
        -framework Foundation \
        "$AUDIO_SOURCE" \
        -o "$tmp_audio"

    chmod 755 "$tmp_audio"
    mv -f "$tmp_audio" "$AUDIO_DYLIB"
    trap - EXIT
    echo "已构建系统音频回环捕获库：$AUDIO_DYLIB"
fi

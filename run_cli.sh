#!/bin/bash
# ==========================================
# Altair Framework - 軽量 CLI UI 起動スクリプト
# ==========================================
# Web サーバーを起動せずに、CANブリッジ・module_manager・
# behavior_runner と軽量 CLI UI (curses TUI) を起動します。

SCRIPT_DIR="$( cd "$( dirname "${BASH_SOURCE[0]}" )" &> /dev/null && pwd )"
cd "$SCRIPT_DIR"

USE_USB=0
USE_SIM=0
ATTACH_ONLY=0
TARGET_IP="192.168.2.123"
TARGET_PORT="5000"
CAN_CHANNEL="can1"
CLI_ARGS=()

show_help() {
    cat << 'EOF'
使用方法: ./run_cli.sh [オプション] [-- <altair_cli 引数>]

オプション:
  --eth              Ethernet-CAN 変換モジュールを使用 (推奨 / デフォルト)
  --sim              実機レス・仮想CANシミュレータモードで起動 (ハードウェア不要)
  --usb              従来の USB-to-CAN (slcand) を使用 (非推奨)
  --attach           既存ノードを起動せず CLI UI のみを接続
  --ip <IPアドレス>  Ethernet-CAN のIPアドレスを指定 (初期値: 192.168.2.123)
  --port <ポート>    Ethernet-CAN のポート番号を指定 (初期値: 5000)
  --channel <ch>     CANチャンネルを指定: can1 / can2 / both (初期値: can1)
  -h, --help         このヘルプを表示
EOF
}

while [[ $# -gt 0 ]]; do
    case "$1" in
        --usb)
            USE_USB=1
            USE_SIM=0
            shift
            ;;
        --sim)
            USE_SIM=1
            USE_USB=0
            shift
            ;;
        --eth)
            USE_USB=0
            USE_SIM=0
            shift
            ;;
        --attach)
            ATTACH_ONLY=1
            shift
            ;;
        --ip)
            TARGET_IP="$2"
            shift 2
            ;;
        --port)
            TARGET_PORT="$2"
            shift 2
            ;;
        --channel)
            CAN_CHANNEL="$2"
            shift 2
            ;;
        -h|--help)
            show_help
            exit 0
            ;;
        --)
            shift
            CLI_ARGS=("$@")
            break
            ;;
        *)
            CLI_ARGS+=("$1")
            shift
            ;;
    esac
done

# 1. 実行ファイル存在チェック & ビルド
SHOULD_BUILD=0
if [ ! -f "install/setup.bash" ]; then
    SHOULD_BUILD=1
elif [ ! -f "install/altair_core/lib/altair_core/altair_cli" ]; then
    SHOULD_BUILD=1
elif [ "altair_core/altair_core/cli_ui.py" -nt "install/altair_core/lib/altair_core/altair_cli" ]; then
    SHOULD_BUILD=1
elif [ "$ATTACH_ONLY" -eq 0 ]; then
    if [ ! -f "install/altair_core/lib/altair_core/module_manager" ] || [ ! -f "install/altair_core/lib/altair_core/behavior_runner" ]; then
        SHOULD_BUILD=1
    elif [ "$USE_USB" -eq 1 ] && [ ! -f "install/altair_can_bridge/lib/altair_can_bridge/can_bridge_node" ]; then
        SHOULD_BUILD=1
    elif [ "$USE_USB" -eq 0 ] && [ "$USE_SIM" -eq 0 ] && [ ! -f "install/altair_eth_can_bridge/lib/altair_eth_can_bridge/eth_can_bridge_node" ]; then
        SHOULD_BUILD=1
    elif [ "$USE_USB" -eq 0 ] && [ "$USE_SIM" -eq 0 ] && [ "altair_eth_can_bridge/src/eth_can_bridge_node.cpp" -nt "install/altair_eth_can_bridge/lib/altair_eth_can_bridge/eth_can_bridge_node" ]; then
        SHOULD_BUILD=1
    fi
fi

if [ "$SHOULD_BUILD" -eq 1 ]; then
    echo "[WARNING] ワークスペースをビルドまたは再ビルドします..."
    ./build.sh
    if [ $? -ne 0 ]; then
        echo "[ERROR] ビルド失敗のため起動を中止します。"
        exit 1
    fi
fi

if [ -n "${ROS_DISTRO:-}" ] && [ -f "/opt/ros/${ROS_DISTRO}/setup.bash" ]; then
    source "/opt/ros/${ROS_DISTRO}/setup.bash"
else
    for _distro in lyrical jazzy humble; do
        if [ -f "/opt/ros/${_distro}/setup.bash" ]; then
            source "/opt/ros/${_distro}/setup.bash"
            break
        fi
    done
    unset _distro
fi
source install/setup.bash

export ROS_DOMAIN_ID=0

PID_BRIDGE=""
PID_MGR=""
PID_RUNNER=""

cleanup() {
    if [ -n "$PID_BRIDGE" ] || [ -n "$PID_MGR" ] || [ -n "$PID_RUNNER" ]; then
        echo ""
        echo "バックグラウンドノードを安全に終了しています..."
        kill $PID_BRIDGE $PID_MGR $PID_RUNNER 2>/dev/null
    fi
}
trap cleanup SIGINT SIGTERM EXIT

# 2. --attach でない場合はバックグラウンドノードを起動 (ログはファイルへ分離して TUI を保護)
if [ "$ATTACH_ONLY" -eq 0 ]; then
    LOG_DIR="/tmp/altair_cli_logs"
    mkdir -p "$LOG_DIR"

    if [ "$USE_SIM" -eq 1 ]; then
        ros2 run altair_core virtual_can_node >"${LOG_DIR}/bridge.log" 2>&1 &
        PID_BRIDGE=$!
    elif [ "$USE_USB" -eq 1 ]; then
        ros2 run altair_can_bridge can_bridge_node >"${LOG_DIR}/bridge.log" 2>&1 &
        PID_BRIDGE=$!
    else
        ros2 run altair_eth_can_bridge eth_can_bridge_node \
            --ros-args \
            -p target_ip:="${TARGET_IP}" \
            -p target_port:=${TARGET_PORT} \
            -p can_channel:="${CAN_CHANNEL}" >"${LOG_DIR}/bridge.log" 2>&1 &
        PID_BRIDGE=$!
    fi
    sleep 0.5

    ros2 run altair_core module_manager >"${LOG_DIR}/module_manager.log" 2>&1 &
    PID_MGR=$!
    sleep 0.5

    ros2 run altair_core behavior_runner >"${LOG_DIR}/behavior_runner.log" 2>&1 &
    PID_RUNNER=$!
    sleep 0.5
fi

# 3. 軽量 CLI UI をフォアグラウンドで起動
ros2 run altair_core altair_cli "${CLI_ARGS[@]}"

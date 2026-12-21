#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Altair Framework 軽量 CLI UI (TUI + ワンショットサブコマンド)
WebGUI を起動せずに、ターミナルからパラメータ送信・Blocklyコード実行・
スクリプト起動停止・通信周期切替・非常停止を行える。
"""

import argparse
from collections import deque
import curses
import json
import locale
import os
import sys
import threading
import time
import unicodedata

import rclpy
from rclpy.callback_groups import ReentrantCallbackGroup
from rclpy.node import Node
from rclpy.utilities import remove_ros_args

from std_msgs.msg import Bool, String
from std_srvs.srv import Trigger
from altair_interfaces.msg import CanStatus
from altair_interfaces.srv import ConnectEthCan, StartBehavior, TriggerControl

from altair_core.paths import get_config_path, get_user_behaviors_dir

RATE_PRESETS = (100, 500, 1000)
CAN_CHANNELS = ("can1", "can2", "both")
DEFAULT_RATE_HZ = 1000
BLOCKLY_SCRIPT_NAME = "blockly_behavior.py"


def _char_width(ch: str) -> int:
    """ターミナル上での文字表示幅を返す（全角=2, 半角=1）。"""
    return 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1


def _truncate_display(text: str, max_width: int) -> str:
    """日本語の全角幅を考慮して指定幅以内に安全に切り詰める。"""
    if max_width <= 0:
        return ""
    out = []
    width = 0
    for ch in text:
        cw = _char_width(ch)
        if width + cw > max_width:
            break
        out.append(ch)
        width += cw
    return "".join(out)


def _safe_addstr(win, y: int, x: int, text: str, max_width: int, attr: int = 0):
    """curses 画面範囲外エラーを吸収しつつ安全に文字列を描画する。"""
    if y < 0 or x < 0 or max_width <= 0:
        return
    try:
        win.addstr(y, x, _truncate_display(text, max_width), attr)
    except curses.error:
        pass


class AltairCliNode(Node):
    """Altair Framework 操作用の軽量 ROS 2 ノード"""

    def __init__(self):
        super().__init__("altair_cli_ui")
        self.callback_group = ReentrantCallbackGroup()
        self._lock = threading.RLock()

        # 状態キャッシュ
        self.can_connected = False
        self.can_active_port = "未接続"
        self.can_error = ""
        self.can_channel = "can1"
        self.behavior_status = "IDLE"
        self.control_rate_hz = DEFAULT_RATE_HZ
        self.auto_send_params = False
        self.module_count = 0
        self.logs = deque(maxlen=300)

        # パブリッシャ
        self.estop_pub = self.create_publisher(Bool, "/altair/emergency_stop", 10)
        self.config_sync_pub = self.create_publisher(String, "/altair/config_sync", 10)

        # サブスクライバ
        self.can_status_sub = self.create_subscription(
            CanStatus,
            "/altair/can/status",
            self._on_can_status,
            10,
            callback_group=self.callback_group,
        )
        self.behavior_status_sub = self.create_subscription(
            String,
            "/altair/behavior/status",
            self._on_behavior_status,
            10,
            callback_group=self.callback_group,
        )
        self.behavior_log_sub = self.create_subscription(
            String,
            "/altair/behavior/log",
            self._on_behavior_log,
            100,
            callback_group=self.callback_group,
        )

        # サービスクライアント
        self.start_control_client = self.create_client(
            TriggerControl, "/altair/start_control", callback_group=self.callback_group
        )
        self.start_behavior_client = self.create_client(
            StartBehavior, "/altair/behavior/start", callback_group=self.callback_group
        )
        self.stop_behavior_client = self.create_client(
            Trigger, "/altair/behavior/stop", callback_group=self.callback_group
        )
        self.reload_config_client = self.create_client(
            Trigger, "/altair/reload_config", callback_group=self.callback_group
        )
        self.connect_eth_can_client = self.create_client(
            ConnectEthCan, "/altair/eth_can/connect", callback_group=self.callback_group
        )

        self.load_config_summary()
        self.add_log("[CLI] Altair CLI UI を初期化しました。")

    def add_log(self, text: str):
        stamp = time.strftime("%H:%M:%S")
        with self._lock:
            self.logs.append(f"[{stamp}] {text}")

    def _on_can_status(self, msg: CanStatus):
        with self._lock:
            self.can_connected = bool(msg.is_connected)
            self.can_active_port = msg.active_port or "未接続"
            self.can_error = msg.error_message or ""
            lower_port = self.can_active_port.lower()
            if "[can1+2]" in lower_port:
                self.can_channel = "both"
            elif "[can2]" in lower_port:
                self.can_channel = "can2"
            elif "[can1]" in lower_port:
                self.can_channel = "can1"

    def _on_behavior_status(self, msg: String):
        with self._lock:
            self.behavior_status = msg.data or "UNKNOWN"

    def _on_behavior_log(self, msg: String):
        if msg.data:
            self.add_log(msg.data)

    def get_snapshot(self) -> dict:
        with self._lock:
            return {
                "can_connected": self.can_connected,
                "can_active_port": self.can_active_port,
                "can_error": self.can_error,
                "can_channel": self.can_channel,
                "behavior_status": self.behavior_status,
                "control_rate_hz": self.control_rate_hz,
                "auto_send_params": self.auto_send_params,
                "module_count": self.module_count,
                "logs": list(self.logs),
            }

    def load_config_summary(self):
        """modules_config.json から基本設定を読み込む。"""
        config_path = get_config_path()
        if not os.path.exists(config_path):
            return
        try:
            with open(config_path, "r", encoding="utf-8") as f:
                data = json.load(f)
            rate = int(round(float(data.get("control_rate_hz", DEFAULT_RATE_HZ))))
            if rate <= 0:
                rate = DEFAULT_RATE_HZ
            auto_send = bool(data.get("auto_send_params", False))
            modules = data.get("modules", [])
            with self._lock:
                self.control_rate_hz = rate
                self.auto_send_params = auto_send
                self.module_count = len(modules) if isinstance(modules, list) else 0
        except Exception as e:
            self.add_log(f"[ERROR] 設定読み込み失敗: {e}")

    def update_config_field(self, key: str, value) -> tuple:
        """modules_config.json の指定キーを更新し、同期トピック配信とリロードを行う。"""
        config_path = get_config_path()
        data = {"control_rate_hz": DEFAULT_RATE_HZ, "modules": []}
        try:
            if os.path.exists(config_path):
                with open(config_path, "r", encoding="utf-8") as f:
                    data = json.load(f)
            data[key] = value
            os.makedirs(os.path.dirname(config_path), exist_ok=True)
            with open(config_path, "w", encoding="utf-8") as f:
                json.dump(data, f, indent=2, ensure_ascii=False)
        except Exception as e:
            msg = f"設定ファイル更新失敗: {e}"
            self.add_log(f"[ERROR] {msg}")
            return False, msg

        self.load_config_summary()

        sync_msg = String()
        sync_msg.data = json.dumps(data, ensure_ascii=False)
        self.config_sync_pub.publish(sync_msg)

        ok, reload_msg = self._call_service(
            self.reload_config_client, Trigger.Request(), timeout_sec=3.0
        )
        if not ok:
            return False, f"保存済みだがリロード失敗: {reload_msg}"
        return True, f"{key} を {value} に更新しました"

    def list_behavior_scripts(self) -> list:
        """user_behaviors/ 内の Python スクリプト一覧を返す（Blockly を先頭に配置）。"""
        behaviors_dir = get_user_behaviors_dir()
        if not behaviors_dir.exists():
            return []
        scripts = [
            p.name
            for p in behaviors_dir.glob("*.py")
            if p.is_file() and p.name != "__init__.py"
        ]
        scripts.sort()
        if BLOCKLY_SCRIPT_NAME in scripts:
            scripts.remove(BLOCKLY_SCRIPT_NAME)
            scripts.insert(0, BLOCKLY_SCRIPT_NAME)
        return scripts

    def _call_service(self, client, request, timeout_sec: float = 5.0) -> tuple:
        """ROS 2 サービスを同期呼び出しし、(success, message) を返す。"""
        if not client.wait_for_service(timeout_sec=1.5):
            return False, f"サービス {client.srv_name} が応答しません"
        future = client.call_async(request)
        deadline = time.monotonic() + timeout_sec
        while not future.done() and time.monotonic() < deadline:
            time.sleep(0.02)
        if not future.done():
            return False, f"サービス {client.srv_name} がタイムアウトしました"
        try:
            res = future.result()
        except Exception as e:
            return False, f"サービス呼び出し例外: {e}"
        if res is None:
            return False, "サービス応答が空です"
        return bool(res.success), str(res.message)

    def start_control(self) -> tuple:
        self.add_log("[PARAM] パラメータ送信と制御開始を要求します...")
        ok, msg = self._call_service(
            self.start_control_client, TriggerControl.Request(), timeout_sec=15.0
        )
        self.add_log(f"[{'OK' if ok else 'ERROR'}] {msg}")
        return ok, msg

    def start_behavior(self, script_name: str) -> tuple:
        self.add_log(f"[BEHAVIOR] 起動要求: {script_name}")
        req = StartBehavior.Request()
        req.behavior_name = script_name
        ok, msg = self._call_service(
            self.start_behavior_client, req, timeout_sec=5.0
        )
        self.add_log(f"[{'OK' if ok else 'ERROR'}] {msg}")
        return ok, msg

    def stop_behavior(self) -> tuple:
        self.add_log("[BEHAVIOR] 停止要求を送信します...")
        ok, msg = self._call_service(
            self.stop_behavior_client, Trigger.Request(), timeout_sec=5.0
        )
        self.add_log(f"[{'OK' if ok else 'ERROR'}] {msg}")
        return ok, msg

    def trigger_estop(self) -> tuple:
        msg = Bool()
        msg.data = True
        self.estop_pub.publish(msg)
        text = "非常停止信号 (/altair/emergency_stop) を送信しました。"
        self.add_log(f"[E-STOP] {text}")
        return True, text

    def set_control_rate(self, rate_hz: int) -> tuple:
        ok, msg = self.update_config_field("control_rate_hz", int(rate_hz))
        if ok:
            self.add_log(f"[SYSTEM] 制御通信周期を {rate_hz}Hz に変更しました。")
        return ok, msg

    def cycle_control_rate(self) -> tuple:
        with self._lock:
            current = self.control_rate_hz
        if current in RATE_PRESETS:
            next_rate = RATE_PRESETS[(RATE_PRESETS.index(current) + 1) % len(RATE_PRESETS)]
        else:
            next_rate = DEFAULT_RATE_HZ
        return self.set_control_rate(next_rate)

    def toggle_auto_send_params(self) -> tuple:
        with self._lock:
            next_val = not self.auto_send_params
        ok, msg = self.update_config_field("auto_send_params", next_val)
        if ok:
            label = "ON" if next_val else "OFF"
            self.add_log(f"[SYSTEM] Auto Send Params を {label} に変更しました。")
        return ok, msg

    def cycle_can_channel(self) -> tuple:
        with self._lock:
            current = self.can_channel
        if current in CAN_CHANNELS:
            next_ch = CAN_CHANNELS[(CAN_CHANNELS.index(current) + 1) % len(CAN_CHANNELS)]
        else:
            next_ch = "can1"
        req = ConnectEthCan.Request()
        req.target_ip = "__CHANNEL_ONLY__"
        req.target_port = 0
        req.can_channel = next_ch
        ok, msg = self._call_service(
            self.connect_eth_can_client, req, timeout_sec=3.0
        )
        if ok:
            with self._lock:
                self.can_channel = next_ch
            self.add_log(f"[OK] {msg}")
        else:
            self.add_log(f"[ERROR] {msg}")
        return ok, msg


def _tui_main(stdscr, node: AltairCliNode):
    curses.curs_set(0)
    stdscr.keypad(True)
    stdscr.timeout(100)

    has_colors = curses.has_colors()
    if has_colors:
        curses.start_color()
        curses.use_default_colors()
        curses.init_pair(1, curses.COLOR_GREEN, -1)   # 接続/OK
        curses.init_pair(2, curses.COLOR_RED, -1)     # 切断/E-STOP
        curses.init_pair(3, curses.COLOR_YELLOW, -1)  # 実行中/警告
        curses.init_pair(4, curses.COLOR_CYAN, -1)    # ヘッダー/強調
        curses.init_pair(5, curses.COLOR_BLACK, curses.COLOR_CYAN)  # 選択行

    attr_ok = curses.color_pair(1) if has_colors else curses.A_BOLD
    attr_err = curses.color_pair(2) if has_colors else curses.A_BOLD
    attr_warn = curses.color_pair(3) if has_colors else curses.A_BOLD
    attr_head = (curses.color_pair(4) | curses.A_BOLD) if has_colors else curses.A_BOLD
    attr_sel = curses.color_pair(5) if has_colors else curses.A_REVERSE

    scripts = node.list_behavior_scripts()
    selected_idx = 0
    busy_lock = threading.Lock()
    busy_state = {"label": ""}

    def run_async(label: str, func):
        with busy_lock:
            if busy_state["label"]:
                node.add_log(f"[WARN] 別の処理 ({busy_state['label']}) を実行中です。")
                return
            busy_state["label"] = label

        def worker():
            try:
                func()
            finally:
                with busy_lock:
                    busy_state["label"] = ""

        threading.Thread(target=worker, daemon=True).start()

    while True:
        height, width = stdscr.getmaxyx()
        snap = node.get_snapshot()
        with busy_lock:
            busy_label = busy_state["label"]

        stdscr.erase()

        # 上部ヘッダー
        title = f" Altair CLI UI  |  モジュール: {snap['module_count']}台"
        if busy_label:
            title += f"  |  実行中: {busy_label}"
        _safe_addstr(stdscr, 0, 0, title, width, attr_head)

        can_label = "CONNECTED" if snap["can_connected"] else "DISCONNECTED"
        can_attr = attr_ok if snap["can_connected"] else attr_err
        _safe_addstr(stdscr, 1, 1, f"CAN: {can_label} ({snap['can_active_port']})", width - 1, can_attr)

        status_line = (
            f"周期: {snap['control_rate_hz']}Hz  |  "
            f"AutoSend: {'ON' if snap['auto_send_params'] else 'OFF'}  |  "
            f"Behavior: {snap['behavior_status']}"
        )
        beh_attr = attr_warn if snap["behavior_status"].startswith("RUNNING") else 0
        _safe_addstr(stdscr, 2, 1, status_line, width - 1, beh_attr)
        _safe_addstr(stdscr, 3, 0, "-" * max(0, width - 1), width, attr_head)

        # 中央領域のレイアウト計算
        body_top = 4
        footer_height = 3
        body_bottom = max(body_top + 1, height - footer_height)
        body_height = body_bottom - body_top

        if width >= 80:
            left_w = min(38, max(26, width // 3))
            right_x = left_w + 2
            right_w = max(10, width - right_x - 1)
            for y in range(body_top, body_bottom):
                _safe_addstr(stdscr, y, left_w + 1, "|", 1, attr_head)

            # 左ペイン: スクリプト一覧
            _safe_addstr(stdscr, body_top, 1, "Scripts (user_behaviors/)", left_w - 1, attr_head)
            list_rows = max(0, body_height - 1)
            scroll_offset = 0
            if selected_idx >= list_rows and list_rows > 0:
                scroll_offset = selected_idx - list_rows + 1
            for row_i in range(list_rows):
                idx = scroll_offset + row_i
                if idx >= len(scripts):
                    break
                name = scripts[idx]
                prefix = "[Blockly] " if name == BLOCKLY_SCRIPT_NAME else "          "
                line = f"{'>' if idx == selected_idx else ' '} {prefix}{name}"
                attr = attr_sel if idx == selected_idx else 0
                _safe_addstr(stdscr, body_top + 1 + row_i, 0, line, left_w, attr)
            if not scripts and list_rows > 0:
                _safe_addstr(stdscr, body_top + 1, 1, "(スクリプトなし)", left_w - 1, attr_warn)

            # 右ペイン: リアルタイムログ
            _safe_addstr(stdscr, body_top, right_x, "Logs", right_w, attr_head)
            log_rows = max(0, body_height - 1)
            visible_logs = snap["logs"][-log_rows:] if log_rows > 0 else []
            for row_i, log_line in enumerate(visible_logs):
                l_attr = 0
                if "[E-STOP]" in log_line or "[ERROR]" in log_line:
                    l_attr = attr_err
                elif "[OK]" in log_line or "[SUCCESS]" in log_line:
                    l_attr = attr_ok
                elif "[WARN]" in log_line:
                    l_attr = attr_warn
                _safe_addstr(stdscr, body_top + 1 + row_i, right_x, log_line, right_w, l_attr)
        else:
            # 狭い端末向け縦分割レイアウト
            script_area = max(3, body_height // 2)
            _safe_addstr(stdscr, body_top, 1, "Scripts:", width - 2, attr_head)
            list_rows = max(0, script_area - 1)
            scroll_offset = max(0, selected_idx - list_rows + 1) if list_rows > 0 else 0
            for row_i in range(list_rows):
                idx = scroll_offset + row_i
                if idx >= len(scripts):
                    break
                name = scripts[idx]
                tag = " [Blockly]" if name == BLOCKLY_SCRIPT_NAME else ""
                line = f"{'>' if idx == selected_idx else ' '} {name}{tag}"
                _safe_addstr(
                    stdscr,
                    body_top + 1 + row_i,
                    0,
                    line,
                    width - 1,
                    attr_sel if idx == selected_idx else 0,
                )
            log_top = body_top + script_area
            _safe_addstr(stdscr, log_top, 1, "Logs:", width - 2, attr_head)
            log_rows = max(0, body_bottom - log_top - 1)
            for row_i, log_line in enumerate(snap["logs"][-log_rows:] if log_rows > 0 else []):
                _safe_addstr(stdscr, log_top + 1 + row_i, 1, log_line, width - 2, 0)

        # 下部キーバインドヘルプ
        _safe_addstr(stdscr, body_bottom, 0, "-" * max(0, width - 1), width, attr_head)
        _safe_addstr(
            stdscr,
            body_bottom + 1,
            1,
            "[p]パラメータ送信  [b]Blockly実行  [Enter/r]選択実行  [x]停止  [e/Space]非常停止",
            width - 2,
        )
        _safe_addstr(
            stdscr,
            body_bottom + 2,
            1,
            "[f]周期切替(100/500/1000Hz)  [a]自動再送切替  [c]CANch切替  [l]一覧更新  [q]終了",
            width - 2,
        )

        stdscr.refresh()

        ch = stdscr.getch()
        if ch == -1:
            continue
        if ch in (ord("q"), ord("Q")):
            break
        elif ch in (curses.KEY_UP, ord("k"), ord("K")):
            if scripts:
                selected_idx = (selected_idx - 1) % len(scripts)
        elif ch in (curses.KEY_DOWN, ord("j"), ord("J")):
            if scripts:
                selected_idx = (selected_idx + 1) % len(scripts)
        elif ch in (ord("p"), ord("P")):
            run_async("パラメータ送信", node.start_control)
        elif ch in (ord("b"), ord("B")):
            if BLOCKLY_SCRIPT_NAME in scripts:
                run_async(
                    "Blockly起動",
                    lambda: node.start_behavior(BLOCKLY_SCRIPT_NAME),
                )
            else:
                node.add_log(f"[ERROR] {BLOCKLY_SCRIPT_NAME} が見つかりません。")
        elif ch in (ord("\n"), ord("\r"), curses.KEY_ENTER, ord("r"), ord("R")):
            if scripts:
                target_name = scripts[selected_idx]
                run_async(
                    f"起動:{target_name}",
                    lambda name=target_name: node.start_behavior(name),
                )
        elif ch in (ord("x"), ord("X")):
            run_async("停止", node.stop_behavior)
        elif ch in (ord("e"), ord("E"), ord(" ")):
            node.trigger_estop()
        elif ch in (ord("f"), ord("F")):
            run_async("周期切替", node.cycle_control_rate)
        elif ch in (ord("a"), ord("A")):
            run_async("自動再送切替", node.toggle_auto_send_params)
        elif ch in (ord("c"), ord("C")):
            run_async("CANch切替", node.cycle_can_channel)
        elif ch in (ord("l"), ord("L")):
            scripts = node.list_behavior_scripts()
            if selected_idx >= len(scripts):
                selected_idx = max(0, len(scripts) - 1)
            node.load_config_summary()
            node.add_log("[CLI] スクリプト一覧と設定を再読み込みしました。")


def run_tui(node: AltairCliNode):
    """ロケール設定後に curses TUI を起動する。"""
    try:
        locale.setlocale(locale.LC_ALL, "")
    except locale.Error:
        pass
    curses.wrapper(_tui_main, node)


def _parse_cli_args():
    parser = argparse.ArgumentParser(
        prog="altair_cli",
        description="Altair Framework 軽量 CLI UI (引数なしで対話型 TUI を起動)",
    )
    group = parser.add_mutually_exclusive_group()
    group.add_argument(
        "--start-control",
        action="store_true",
        help="MDD パラメータを送信し制御を開始する",
    )
    group.add_argument(
        "--run-blockly",
        action="store_true",
        help=f"{BLOCKLY_SCRIPT_NAME} を実行する",
    )
    group.add_argument(
        "--run",
        metavar="SCRIPT",
        help="指定した user_behaviors/ スクリプトを実行する",
    )
    group.add_argument(
        "--stop",
        action="store_true",
        help="実行中の動作スクリプトを停止する",
    )
    group.add_argument(
        "--estop",
        action="store_true",
        help="非常停止信号を発行する",
    )
    group.add_argument(
        "--rate",
        type=int,
        choices=list(RATE_PRESETS),
        help="CAN 制御通信周期を変更する (100 / 500 / 1000)",
    )
    group.add_argument(
        "--list",
        action="store_true",
        help="user_behaviors/ のスクリプト一覧を表示する",
    )
    cli_argv = remove_ros_args(args=sys.argv)[1:]
    return parser, parser.parse_args(cli_argv)


def main(args=None):
    parser, parsed = _parse_cli_args()
    has_oneshot = any(
        [
            parsed.start_control,
            parsed.run_blockly,
            parsed.run,
            parsed.stop,
            parsed.estop,
            parsed.rate is not None,
            parsed.list,
        ]
    )

    if not has_oneshot and not sys.stdout.isatty():
        parser.print_help()
        return

    rclpy.init(args=args)
    node = AltairCliNode()
    executor = rclpy.executors.MultiThreadedExecutor()
    executor.add_node(node)
    spin_thread = threading.Thread(target=executor.spin, daemon=True)
    spin_thread.start()

    exit_code = 0
    try:
        if not has_oneshot:
            run_tui(node)
        elif parsed.list:
            for name in node.list_behavior_scripts():
                tag = " [Blockly]" if name == BLOCKLY_SCRIPT_NAME else ""
                print(f"{name}{tag}")
        elif parsed.start_control:
            ok, msg = node.start_control()
            print(msg)
            exit_code = 0 if ok else 1
        elif parsed.run_blockly:
            ok, msg = node.start_behavior(BLOCKLY_SCRIPT_NAME)
            print(msg)
            exit_code = 0 if ok else 1
        elif parsed.run:
            ok, msg = node.start_behavior(parsed.run)
            print(msg)
            exit_code = 0 if ok else 1
        elif parsed.stop:
            ok, msg = node.stop_behavior()
            print(msg)
            exit_code = 0 if ok else 1
        elif parsed.estop:
            ok, msg = node.trigger_estop()
            print(msg)
            exit_code = 0 if ok else 1
        elif parsed.rate is not None:
            ok, msg = node.set_control_rate(parsed.rate)
            print(msg)
            exit_code = 0 if ok else 1
    except KeyboardInterrupt:
        pass
    finally:
        executor.shutdown()
        node.destroy_node()
        rclpy.try_shutdown()

    if exit_code != 0:
        sys.exit(exit_code)


if __name__ == "__main__":
    main()

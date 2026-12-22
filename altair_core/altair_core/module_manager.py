import json
import os
import struct
import threading
import time
from pathlib import Path
from typing import Dict

import rclpy
from rclpy.node import Node
from rclpy.callback_groups import ReentrantCallbackGroup
from std_srvs.srv import Trigger

# ROS2 標準 ＆ カスタムメッセージ
from std_msgs.msg import Bool, String
from geometry_msgs.msg import Twist
from can_msgs.msg import Frame
from altair_interfaces.srv import TriggerControl

from altair_core.paths import get_config_path
from altair_core.kinematics import ChassisKinematics
from altair_core.modules import BaseModulePlugin, discover_module_plugins, get_module_plugin_class
from altair_core.modules.mdd_module import (
    MddModulePlugin,
    mdd_can_id,
    parse_mdd_node_id,
    MDD_MSG_PARAM_PI,
    MDD_MSG_PARAM_D,
    MDD_MSG_MODE,
    MDD_MSG_COMMAND,
    MDD_MSG_TARGET,
    MDD_CMD_ESTOP,
)
from altair_core.modules.robomas_module import RobomasModulePlugin
from altair_core.modules.robostride_module import RobStrideModulePlugin
from altair_core.modules.vesc_module import VescModulePlugin, CAN_PACKET_SET_CURRENT

DEFAULT_CONTROL_RATE_HZ = 1000


class ModuleManager(Node):
    def __init__(self):
        super().__init__('module_manager')
        self.callback_group = ReentrantCallbackGroup()

        # パブリッシャ: CAN送信用のトピック
        self.can_tx_pub = self.create_publisher(Frame, '/altair/can/tx', 100)

        # パブリッシャ: Web UIコンソールへのシステムログ通知用
        self.behavior_log_pub = self.create_publisher(String, '/altair/behavior/log', 50)

        # サブスクライバ: NUC/ブリッジからのCAN受信用のトピック
        self.can_rx_sub = self.create_subscription(
            Frame, '/altair/can/rx', self.handle_can_rx_callback, 100,
            callback_group=self.callback_group
        )

        # サブスクライバ: 構成ファイル同期用トピック
        self.config_sync_sub = self.create_subscription(
            String, '/altair/config_sync', self.handle_config_sync_callback, 10,
            callback_group=self.callback_group
        )

        # サブスクライバ: 外部操縦・自律移動用 /altair/cmd_vel および /cmd_vel (geometry_msgs/Twist)
        self.altair_cmd_vel_sub = self.create_subscription(
            Twist, '/altair/cmd_vel', self.handle_cmd_vel_callback, 10,
            callback_group=self.callback_group
        )
        self.std_cmd_vel_sub = self.create_subscription(
            Twist, '/cmd_vel', self.handle_cmd_vel_callback, 10,
            callback_group=self.callback_group
        )

        # サブスクライバ: 緊急停止用トピック (/altair/emergency_stop)
        self.estop_sub = self.create_subscription(
            Bool, '/altair/emergency_stop', self.handle_emergency_stop_callback, 10,
            callback_group=self.callback_group
        )

        # サービスサーバー: パラメータ送信トリガー
        self.trigger_srv = self.create_service(
            TriggerControl, '/altair/start_control', self.handle_start_control_service,
            callback_group=self.callback_group
        )

        # サービスサーバー: 設定ファイルリロードトリガー
        self.reload_srv = self.create_service(
            Trigger, '/altair/reload_config', self.handle_reload_config_service,
            callback_group=self.callback_group
        )

        # 動的生成したパブリッシャ/サブスクライバおよびモジュールプラグインインスタンスの保持
        self.publishers_dict = {}
        self.subscriptions_dict = {}
        self.module_plugins: Dict[str, BaseModulePlugin] = {}

        # 互換性維持およびMDDパラメータ確認用のキャッシュ辞書
        self._state_lock = threading.RLock()
        self.mdd_feedback_cache = {}
        self.mdd_param_confirmed = {}
        self.mdd_param_sent_at = {}
        self.mdd_zero_status_count: Dict[str, int] = {}
        self.mdd_sending_single: set = set()
        self.mdd_auto_send_last_attempt: Dict[str, float] = {}
        self.mdd_auto_send_fail_count: Dict[str, int] = {}
        self.mdd_targets = {}
        self.servo_angles = {}
        self.solenoid_valves = {}

        # 制御システムの状態 (False = パラメータ送信待ち, True = 制御実行中)
        self.is_running = False
        self.is_sending_params = False
        self.control_start_monotonic = 0.0
        self.emergency_stopped = False

        # Cmd Mux (優先度調停・ウォッチドッグ) 用状態
        self.config = {"modules": []}
        self.kinematics = ChassisKinematics(self.config)
        self.last_cmd_vel_time = 0.0
        self.cmd_vel_active = False
        self.cmd_vel_timeout_sec = 0.5
        self.manual_override_window_sec = 0.5

        # 制御通信周期の初期値とタイマー (load_config_and_initialize 内で設定値に応じて生成)
        self.control_rate_hz = DEFAULT_CONTROL_RATE_HZ
        self.control_timer = None

        # プラグインの自動検出と設定ロード
        discover_module_plugins()
        self.load_config_and_initialize()

        self.get_logger().info("Module Manager ノードが起動しました (プラグイン・/cmd_vel・CmdMux対応)。")

    def publish_ui_log(self, text: str):
        msg = String()
        msg.data = text
        self.behavior_log_pub.publish(msg)

    def load_config_and_initialize(self):
        """
        modules_config.json をロードし、モジュールプラグインおよび動的トピックを構築する
        """
        with self._state_lock:
            prev_feedback_cache = dict(self.mdd_feedback_cache)
            prev_param_confirmed = dict(self.mdd_param_confirmed)
            prev_param_sent_at = dict(self.mdd_param_sent_at)
            prev_targets = dict(self.mdd_targets)
            prev_zero_count = dict(self.mdd_zero_status_count)
            prev_last_attempt = dict(self.mdd_auto_send_last_attempt)
            prev_fail_count = dict(self.mdd_auto_send_fail_count)

            for plugin in self.module_plugins.values():
                plugin.destroy_ros_interfaces()
            self.module_plugins.clear()
            self.publishers_dict.clear()
            self.subscriptions_dict.clear()
            self.mdd_feedback_cache.clear()
            self.mdd_param_confirmed.clear()
            self.mdd_param_sent_at.clear()
            self.mdd_zero_status_count.clear()
            self.mdd_auto_send_last_attempt.clear()
            self.mdd_auto_send_fail_count.clear()

            config_path = self.get_config_path()
            self.get_logger().info(f"設定ファイルをロード中: {config_path}")

            try:
                with open(config_path, 'r', encoding='utf-8') as f:
                    self.config = json.load(f)
            except Exception as e:
                self.get_logger().error(f"設定ファイルの読み込みに失敗しました: {str(e)}")
                return

            # 運動学計算器の初期化
            self.kinematics = ChassisKinematics(self.config)
            chassis_cfg = self.config.get("chassis", {})
            self.cmd_vel_timeout_sec = float(chassis_cfg.get("cmd_vel_timeout_sec", 0.5))

            # 各モジュールをプラグインレジストリから生成・初期化
            for module_cfg in self.config.get('modules', []):
                name = module_cfg['name']
                mtype = module_cfg['type']
                raw_id = str(module_cfg.get('base_id', '0')).strip()
                try:
                    base_id_disp = hex(int(raw_id, 16)) if raw_id.lower().startswith("0x") else raw_id
                except ValueError:
                    base_id_disp = raw_id

                plugin_cls = get_module_plugin_class(mtype)
                if plugin_cls is None:
                    self.get_logger().error(f"未登録のモジュールタイプです: '{mtype}' (モジュール名: {name})")
                    continue

                plugin = plugin_cls(self, module_cfg)
                plugin.setup_ros_interfaces()

                # 構成更新時にも既存MDDの稼働状態を維持できるようキャッシュを復元する
                if isinstance(plugin, MddModulePlugin):
                    if name in prev_feedback_cache:
                        plugin.feedback_cache = prev_feedback_cache[name]
                        self.mdd_feedback_cache[name] = plugin.feedback_cache
                    if name in prev_param_confirmed:
                        plugin.param_confirmed = prev_param_confirmed[name]
                        self.mdd_param_confirmed[name] = prev_param_confirmed[name]
                    if name in prev_param_sent_at:
                        plugin.param_sent_at = prev_param_sent_at[name]
                        self.mdd_param_sent_at[name] = prev_param_sent_at[name]
                    if name in prev_targets:
                        plugin.targets = list(prev_targets[name])
                        self.mdd_targets[name] = plugin.targets
                    if name in prev_zero_count:
                        self.mdd_zero_status_count[name] = prev_zero_count[name]
                    if name in prev_last_attempt:
                        self.mdd_auto_send_last_attempt[name] = prev_last_attempt[name]
                    if name in prev_fail_count:
                        self.mdd_auto_send_fail_count[name] = prev_fail_count[name]

                self.module_plugins[name] = plugin
                self.get_logger().info(f"モジュールプラグインを登録: {name} (タイプ: {mtype}, ID: {base_id_disp})")

            # 制御通信周期の更新と送信タイマーの再生成
            self.control_rate_hz = self._normalize_control_rate_hz(
                self.config.get("control_rate_hz", DEFAULT_CONTROL_RATE_HZ)
            )
            self._update_control_timer()

    def _normalize_control_rate_hz(self, raw_value) -> int:
        """control_rate_hz を 1〜1000 の整数に正規化する。不正値や0以下はデフォルト値(1000Hz)を返す。"""
        try:
            val = int(round(float(raw_value)))
        except (TypeError, ValueError):
            return DEFAULT_CONTROL_RATE_HZ
        if val <= 0:
            return DEFAULT_CONTROL_RATE_HZ
        if val > 1000:
            return 1000
        return val

    def _update_control_timer(self):
        """現在の control_rate_hz に合わせて CAN コマンド送信タイマーを再生成する。"""
        if self.control_timer is not None:
            self.destroy_timer(self.control_timer)
            self.control_timer = None
        period_sec = 1.0 / float(self.control_rate_hz)
        self.control_timer = self.create_timer(
            period_sec, self.publish_all_control_commands,
            callback_group=self.callback_group
        )
        self.get_logger().info(
            f"CAN制御通信周期を設定しました: {self.control_rate_hz}Hz ({period_sec * 1000.0:.2f}ms)"
        )

    def get_config_path(self):
        """モジュール構成ファイルの絶対パスを探索して返す"""
        return get_config_path()

    # --- 1. 外部速度指令 (/altair/cmd_vel, /cmd_vel) & 緊急停止コールバック ---
    def handle_emergency_stop_callback(self, msg: Bool):
        self.emergency_stopped = bool(msg.data)
        if self.emergency_stopped:
            self.is_running = False
            sent_rm_zero = set()
            for plugin in self.module_plugins.values():
                if isinstance(plugin, MddModulePlugin):
                    plugin.set_targets_direct([0.0, 0.0, 0.0, 0.0])
                    estop_frame = Frame()
                    estop_frame.header.stamp = self.get_clock().now().to_msg()
                    estop_frame.header.frame_id = f"{plugin.can_channel}:config" if plugin.can_channel else ":config"
                    estop_frame.id = mdd_can_id(plugin.node_id, MDD_MSG_COMMAND, 0)
                    estop_frame.dlc = 8
                    estop_frame.is_extended = True
                    estop_frame.is_rtr = False
                    estop_frame.data = list(struct.pack('<BBfBB', MDD_CMD_ESTOP, 0x0F, 0.0, 0, 0))
                    self.can_tx_pub.publish(estop_frame)
                elif isinstance(plugin, RobomasModulePlugin):
                    plugin.stop_immediately()
                    if plugin.tx_can_id is not None:
                        key = (plugin.can_channel, plugin.tx_can_id)
                        if key not in sent_rm_zero:
                            sent_rm_zero.add(key)
                            zf = Frame()
                            zf.header.stamp = self.get_clock().now().to_msg()
                            zf.header.frame_id = plugin.can_channel
                            zf.id = plugin.tx_can_id
                            zf.dlc = 8
                            zf.is_extended = False
                            zf.is_rtr = False
                            zf.data = [0] * 8
                            self.can_tx_pub.publish(zf)
                elif isinstance(plugin, RobStrideModulePlugin):
                    plugin.stop_immediately()
                elif isinstance(plugin, VescModulePlugin):
                    plugin.stop_immediately()
                    if plugin.vesc_id is not None:
                        zf = Frame()
                        zf.header.stamp = self.get_clock().now().to_msg()
                        zf.header.frame_id = plugin.can_channel
                        zf.id = (CAN_PACKET_SET_CURRENT << 8) | (plugin.vesc_id & 0xFF)
                        zf.dlc = 4
                        zf.is_extended = True
                        zf.is_rtr = False
                        zf.data = [0] * 8
                        self.can_tx_pub.publish(zf)
            self.get_logger().warning("[E-STOP] 緊急停止信号を受信しました。全MDD/RoboMaster出力を即時停止しました。")
            self.publish_ui_log("[E-STOP] 緊急停止信号を受信しました。")
        else:
            self.get_logger().info("[E-STOP] 緊急停止が解除されました。再開するには /altair/start_control を呼んでください。")

    def handle_cmd_vel_callback(self, msg: Twist):
        """
        外部の操縦ノードや自律移動ノードからの Twist 指令を逆運動学変換し、
        手動操作 (直接 /cmd) と競合しない場合に対象MDDへ反映する (Cmd Mux)。
        """
        target_mdd_name = self.kinematics.drive_module_name
        plugin = self.module_plugins.get(target_mdd_name)
        if not isinstance(plugin, MddModulePlugin):
            return

        now = time.monotonic()
        # 手動/直接指令が直近 (0.5秒以内) に来ており、それが cmd_vel 由来でない場合は手動優先
        if not self.cmd_vel_active and (now - plugin.last_cmd_time) < self.manual_override_window_sec:
            return

        wheel_rps = self.kinematics.compute_from_ros_twist(
            msg.linear.x, msg.linear.y, msg.angular.z
        )
        plugin.set_targets_direct(wheel_rps)
        self.last_cmd_vel_time = now
        self.cmd_vel_active = True

    # --- 2. 10ms周期 CANコマンド一括送信タイマー (100Hz) ---
    def publish_all_control_commands(self):
        """
        登録されているすべてのモジュールプラグインに対して、10ms（100Hz）周期でCANバスへ送信する
        """
        if self.is_sending_params:
            return

        # cmd_vel ウォッチドッグ: 外部 cmd_vel が途絶えたら安全のため足回りを0停止
        if self.cmd_vel_active and self.cmd_vel_timeout_sec > 0:
            if (time.monotonic() - self.last_cmd_vel_time) > self.cmd_vel_timeout_sec:
                target_mdd_name = self.kinematics.drive_module_name
                plugin = self.module_plugins.get(target_mdd_name)
                if isinstance(plugin, MddModulePlugin):
                    plugin.set_targets_direct([0.0, 0.0, 0.0, 0.0])
                    estop_frame = Frame()
                    estop_frame.header.stamp = self.get_clock().now().to_msg()
                    estop_frame.header.frame_id = f"{plugin.can_channel}:config" if plugin.can_channel else ":config"
                    estop_frame.id = mdd_can_id(plugin.node_id, MDD_MSG_COMMAND, 0)
                    estop_frame.dlc = 8
                    estop_frame.is_extended = True
                    estop_frame.is_rtr = False
                    estop_frame.data = list(struct.pack('<BBfBB', MDD_CMD_ESTOP, 0x0F, 0.0, 0, 0))
                    self.can_tx_pub.publish(estop_frame)
                self.cmd_vel_active = False

        active_running = self.is_running and (not self.emergency_stopped)
        now_monotonic = time.monotonic()
        rm_groups = {}

        for plugin in self.module_plugins.values():
            if isinstance(plugin, VescModulePlugin):
                if plugin.vesc_id is None:
                    continue
                should_send = active_running or (not self.emergency_stopped and plugin.is_manually_active())
                if should_send:
                    frame = plugin.build_tx_frame(now_monotonic)
                    if frame is not None:
                        frame.header.stamp = self.get_clock().now().to_msg()
                        frame.header.frame_id = plugin.can_channel
                        self.can_tx_pub.publish(frame)
                else:
                    plugin.output_cmd = 0.0
                continue
            if isinstance(plugin, RobomasModulePlugin):
                if plugin.tx_can_id is None:
                    continue
                should_send = active_running or (not self.emergency_stopped and plugin.is_manually_active())
                out_val = plugin.compute_output(now_monotonic) if should_send else 0
                if not should_send:
                    plugin.output_cmd = 0
                key = (plugin.can_channel, plugin.tx_can_id)
                if key not in rm_groups:
                    rm_groups[key] = ([0, 0, 0, 0], False)
                slots, grp_send = rm_groups[key]
                slots[plugin.slot_idx] = out_val
                if should_send:
                    rm_groups[key] = (slots, True)
                continue

            frames = plugin.build_periodic_tx_frames(active_running)
            for frame in frames:
                self.can_tx_pub.publish(frame)

        for (mod_ch, tx_id), (slots, grp_send) in rm_groups.items():
            if not grp_send:
                continue
            rm_frame = Frame()
            rm_frame.header.stamp = self.get_clock().now().to_msg()
            rm_frame.header.frame_id = mod_ch
            rm_frame.id = tx_id
            rm_frame.dlc = 8
            rm_frame.is_extended = False
            rm_frame.is_rtr = False
            rm_frame.data = list(struct.pack(">hhhh", *slots))
            self.can_tx_pub.publish(rm_frame)

    # --- 3. CAN ➔ ROS2 フィードバック変換処理 ---
    def handle_can_rx_callback(self, frame: Frame):
        try:
            for plugin in self.module_plugins.values():
                if plugin.handle_can_rx(frame):
                    break
        except Exception as e:
            self.get_logger().error(f"CAN受信コールバック処理中にエラーが発生しました: {str(e)}")

    def on_mdd_status_rx(self, name: str, raw_status: int, error_code: int, prev_status: int):
        """
        MDDのステータス返信 (Base ID + 0x30) を受信した際の確認・リセット検知・自動再送信判定。
        """
        should_auto_send = False
        warn_msg = None

        with self._state_lock:
            plugin = self.module_plugins.get(name)
            if raw_status == 1:
                self.mdd_zero_status_count[name] = 0
                self.mdd_auto_send_fail_count[name] = 0
                self.mdd_param_confirmed[name] = True
                if isinstance(plugin, MddModulePlugin):
                    plugin.param_confirmed = True
            else:
                count = self.mdd_zero_status_count.get(name, 0) + 1
                self.mdd_zero_status_count[name] = count

                if self.is_sending_params:
                    return

                auto_send_enabled = bool(self.config.get("auto_send_params", False))
                now = time.monotonic()

                if auto_send_enabled and not self.emergency_stopped:
                    # 自動送信モードON時は個別MDDごとに再送信を判定し、他の稼働中MDDは止めない
                    if name not in self.mdd_sending_single and count >= 3:
                        sent_at = self.mdd_param_sent_at.get(name, 0.0)
                        grace_ok = (sent_at <= 0.0) or ((now - sent_at) >= 1.0)
                        fail_cnt = self.mdd_auto_send_fail_count.get(name, 0)
                        backoff_sec = 0.0 if fail_cnt == 0 else min(3.0, 0.5 * (2 ** (fail_cnt - 1)))
                        last_attempt = self.mdd_auto_send_last_attempt.get(name, 0.0)
                        cooldown_ok = (last_attempt <= 0.0) or ((now - last_attempt) >= backoff_sec)

                        if grace_ok and cooldown_ok:
                            if isinstance(plugin, MddModulePlugin):
                                plugin.set_targets_direct([0.0, 0.0, 0.0, 0.0])
                                plugin.param_confirmed = False
                            self.mdd_param_confirmed[name] = False
                            self.mdd_sending_single.add(name)
                            self.mdd_auto_send_last_attempt[name] = now
                            should_auto_send = True
                else:
                    sent_at = self.mdd_param_sent_at.get(name, 0.0)
                    in_grace_period = (sent_at > 0.0) and ((now - sent_at) < 1.5)
                    if not in_grace_period and count >= 10:
                        was_confirmed = self.mdd_param_confirmed.get(name, False)
                        if was_confirmed or (prev_status == 1 and self.is_running):
                            self.mdd_param_confirmed[name] = False
                            if isinstance(plugin, MddModulePlugin):
                                plugin.param_confirmed = False
                            self.is_running = False
                            for p in self.module_plugins.values():
                                if isinstance(p, MddModulePlugin):
                                    p.set_targets_direct([0.0, 0.0, 0.0, 0.0])
                            warn_msg = (
                                f"マイコン '{name}' の待機状態へのリセットを検知しました "
                                f"(エラーコード: 0x{int(error_code):02X})。PC側の制御フラグを安全にリセットしました。"
                            )

        if warn_msg:
            self.get_logger().warning(warn_msg)
            self.publish_ui_log(f"[SYSTEM] {warn_msg}")

        if should_auto_send:
            threading.Thread(
                target=self._auto_send_single_mdd,
                args=(name,),
                daemon=True,
            ).start()

    def _auto_send_single_mdd(self, name: str):
        """
        単一のMDDに対してバックグラウンドで最新パラメータを自動再送信する。
        """
        try:
            with self._state_lock:
                if not self.config.get("auto_send_params", False) or self.emergency_stopped or self.is_sending_params:
                    return
                mod = next(
                    (m for m in self.config.get("modules", []) if m.get("name") == name and m.get("type") == "mdd"),
                    None,
                )
                if mod is None:
                    return
                node_id = parse_mdd_node_id(mod.get("base_id", "1"))
                mod_ch = BaseModulePlugin.normalize_can_channel(mod.get("can_channel", ""))
                params = dict(mod.get("parameters", {}))

            self.publish_ui_log(
                f"[AUTO-PARAM] マイコン '{name}' (NodeID:{node_id}) の待機状態を検知したため、最新パラメータを自動送信します..."
            )

            cfg_frame_id = f"{mod_ch}:config" if mod_ch else ":config"

            # 1. M1〜M4のPIDゲイン P/I および D/出力設定の送信 (MSG=0x01, 0x02 / SUB=0..3)
            for idx, motor_key in enumerate(['m1', 'm2', 'm3', 'm4']):
                with self._state_lock:
                    if not self.config.get("auto_send_params", False) or self.emergency_stopped or self.is_sending_params:
                        return
                m_param = params.get(motor_key, {"p": 1.0, "i": 0.0, "d": 0.0, "direction": 1, "max_pwm": 99})
                kp = float(m_param.get('p', 1.0))
                ki = float(m_param.get('i', 0.0))
                kd = float(m_param.get('d', 0.0))
                direction = -1 if int(float(m_param.get('direction', 1))) < 0 else 1
                max_pwm = max(0, min(99, int(m_param.get('max_pwm', 99))))

                pi_frame = Frame()
                pi_frame.header.stamp = self.get_clock().now().to_msg()
                pi_frame.header.frame_id = cfg_frame_id
                pi_frame.id = mdd_can_id(node_id, MDD_MSG_PARAM_PI, idx)
                pi_frame.dlc = 8
                pi_frame.is_extended = True
                pi_frame.is_rtr = False
                pi_frame.data = list(struct.pack('<ff', kp, ki))
                self.can_tx_pub.publish(pi_frame)
                time.sleep(0.025)

                d_frame = Frame()
                d_frame.header.stamp = self.get_clock().now().to_msg()
                d_frame.header.frame_id = cfg_frame_id
                d_frame.id = mdd_can_id(node_id, MDD_MSG_PARAM_D, idx)
                d_frame.dlc = 8
                d_frame.is_extended = True
                d_frame.is_rtr = False
                d_frame.data = list(struct.pack('<fbBBB', kd, direction, max_pwm, 0, 0))
                self.can_tx_pub.publish(d_frame)
                time.sleep(0.025)

            # 2. 4chモード設定 + enable=1 (MSG=0x03)
            modes = [
                max(0, min(2, int(params.get('m1', {}).get('mode', 0)))),
                max(0, min(2, int(params.get('m2', {}).get('mode', 0)))),
                max(0, min(2, int(params.get('m3', {}).get('mode', 0)))),
                max(0, min(2, int(params.get('m4', {}).get('mode', 0)))),
            ]
            with self._state_lock:
                if not self.config.get("auto_send_params", False) or self.emergency_stopped or self.is_sending_params:
                    return
                self.mdd_param_sent_at[name] = time.monotonic()

            mode_frame = Frame()
            mode_frame.header.stamp = self.get_clock().now().to_msg()
            mode_frame.header.frame_id = cfg_frame_id
            mode_frame.id = mdd_can_id(node_id, MDD_MSG_MODE, 0)
            mode_frame.dlc = 8
            mode_frame.is_extended = True
            mode_frame.is_rtr = False
            mode_frame.data = modes + [1, 0, 0, 0]
            self.can_tx_pub.publish(mode_frame)
            time.sleep(0.040)

            # 3. 起動直後のタイムアウト防止用ゼロ指令と応答待機
            zero_frames = []
            for sub_id in (0, 1):
                zero_frame = Frame()
                zero_frame.header.stamp = self.get_clock().now().to_msg()
                zero_frame.header.frame_id = mod_ch
                zero_frame.id = mdd_can_id(node_id, MDD_MSG_TARGET, sub_id)
                zero_frame.dlc = 8
                zero_frame.is_extended = True
                zero_frame.is_rtr = False
                zero_frame.data = [0] * 8
                self.can_tx_pub.publish(zero_frame)
                zero_frames.append(zero_frame)

            wait_start = time.monotonic()
            confirmed = False
            while (time.monotonic() - wait_start) < 0.40:
                time.sleep(0.040)
                with self._state_lock:
                    if not self.config.get("auto_send_params", False) or self.emergency_stopped or self.is_sending_params:
                        return
                    if self.mdd_param_confirmed.get(name, False):
                        confirmed = True
                        break
                now_msg = self.get_clock().now().to_msg()
                for zf in zero_frames:
                    zf.header.stamp = now_msg
                    self.can_tx_pub.publish(zf)

            if confirmed:
                with self._state_lock:
                    self.mdd_auto_send_fail_count[name] = 0
                    if not self.emergency_stopped:
                        self.is_running = True
                self.publish_ui_log(
                    f"[AUTO-PARAM] マイコン '{name}' へのパラメータ自動送信が完了しました (Ready)。"
                )
            else:
                with self._state_lock:
                    fail_cnt = min(self.mdd_auto_send_fail_count.get(name, 0) + 1, 4)
                    self.mdd_auto_send_fail_count[name] = fail_cnt
                if fail_cnt == 1 or fail_cnt == 4:
                    self.publish_ui_log(
                        f"[AUTO-PARAM] マイコン '{name}' の起動応答がタイムアウトしました (連続失敗: {fail_cnt})。再試行します。"
                    )
        finally:
            with self._state_lock:
                self.mdd_sending_single.discard(name)

    # --- 4. 複数MDD構成時のKeepaliveおよび個別MDDパラメータ送信ヘルパー ---
    def send_keepalive_to_mdds(self, mdd_modules):
        """他のMDDのパラメータ送信中に、既に制御開始したMDDがCAN受信タイムアウトしないよう目標値フレーム(v2拡張ID)を送る"""
        now_msg = self.get_clock().now().to_msg()
        for mod in mdd_modules:
            name = mod['name']
            node_id = parse_mdd_node_id(mod.get('base_id', '1'))
            mod_ch = BaseModulePlugin.normalize_can_channel(mod.get('can_channel', ''))
            if self.mdd_param_confirmed.get(name, False) or self.mdd_param_sent_at.get(name, 0.0) > 0.0:
                targets = self.mdd_targets.get(name, [0.0, 0.0, 0.0, 0.0])
                pairs = (
                    (0, float(targets[0]), float(targets[1])),
                    (1, float(targets[2]), float(targets[3])),
                )
                for sub_id, t0, t1 in pairs:
                    frame = Frame()
                    frame.header.stamp = now_msg
                    frame.header.frame_id = mod_ch
                    frame.id = mdd_can_id(node_id, MDD_MSG_TARGET, sub_id)
                    frame.dlc = 8
                    frame.is_extended = True
                    frame.is_rtr = False
                    frame.data = list(struct.pack('<ff', t0, t1))
                    self.can_tx_pub.publish(frame)

    def send_single_mdd_params(self, module, all_mdd_modules):
        name = module['name']
        node_id = parse_mdd_node_id(module.get('base_id', '1'))
        mod_ch = BaseModulePlugin.normalize_can_channel(module.get('can_channel', ''))
        cfg_frame_id = f"{mod_ch}:config" if mod_ch else ":config"
        params = module.get('parameters', {})

        # 4つのモータ (m1〜m4) のゲイン P/I および D/出力設定を送信
        for idx, motor_key in enumerate(['m1', 'm2', 'm3', 'm4']):
            m_param = params.get(motor_key, {"p": 1.0, "i": 0.0, "d": 0.0, "direction": 1, "max_pwm": 99})
            kp = float(m_param.get('p', 1.0))
            ki = float(m_param.get('i', 0.0))
            kd = float(m_param.get('d', 0.0))
            direction = -1 if int(float(m_param.get('direction', 1))) < 0 else 1
            max_pwm = max(0, min(99, int(m_param.get('max_pwm', 99))))

            pi_frame = Frame()
            pi_frame.header.stamp = self.get_clock().now().to_msg()
            pi_frame.header.frame_id = cfg_frame_id
            pi_frame.id = mdd_can_id(node_id, MDD_MSG_PARAM_PI, idx)
            pi_frame.dlc = 8
            pi_frame.is_extended = True
            pi_frame.is_rtr = False
            pi_frame.data = list(struct.pack('<ff', kp, ki))
            self.can_tx_pub.publish(pi_frame)
            time.sleep(0.025)

            d_frame = Frame()
            d_frame.header.stamp = self.get_clock().now().to_msg()
            d_frame.header.frame_id = cfg_frame_id
            d_frame.id = mdd_can_id(node_id, MDD_MSG_PARAM_D, idx)
            d_frame.dlc = 8
            d_frame.is_extended = True
            d_frame.is_rtr = False
            d_frame.data = list(struct.pack('<fbBBB', kd, direction, max_pwm, 0, 0))
            self.can_tx_pub.publish(d_frame)

            self.get_logger().info(
                f"パラメータ送信: {module['name']} M{idx+1} (NodeID:{node_id}) "
                f"P={kp}, I={ki}, D={kd}, dir={direction}, max_pwm={max_pwm}"
            )
            time.sleep(0.025)
            self.send_keepalive_to_mdds(all_mdd_modules)

        # 4ch モード設定 + enable=1 (MSG=0x03) の送信
        modes = [
            max(0, min(2, int(params.get('m1', {}).get('mode', 0)))),
            max(0, min(2, int(params.get('m2', {}).get('mode', 0)))),
            max(0, min(2, int(params.get('m3', {}).get('mode', 0)))),
            max(0, min(2, int(params.get('m4', {}).get('mode', 0)))),
        ]
        mode_payload = modes + [1, 0, 0, 0]

        mode_frame = Frame()
        mode_frame.header.stamp = self.get_clock().now().to_msg()
        mode_frame.header.frame_id = cfg_frame_id
        mode_frame.id = mdd_can_id(node_id, MDD_MSG_MODE, 0)
        mode_frame.dlc = 8
        mode_frame.is_extended = True
        mode_frame.is_rtr = False
        mode_frame.data = mode_payload
        self.can_tx_pub.publish(mode_frame)

        self.mdd_param_sent_at[name] = time.monotonic()
        self.get_logger().info(f"モード設定送信: {module['name']} (NodeID:{node_id}) モード={modes}")
        time.sleep(0.040)

        # 起動直後のマイコンのCAN受信タイムアウト防止用として初期目標値(0)を即座に送信 (v2: MSG=0x10 SUB=0,1)
        now_msg = self.get_clock().now().to_msg()
        for sub_id in (0, 1):
            zero_frame = Frame()
            zero_frame.header.stamp = now_msg
            zero_frame.header.frame_id = mod_ch
            zero_frame.id = mdd_can_id(node_id, MDD_MSG_TARGET, sub_id)
            zero_frame.dlc = 8
            zero_frame.is_extended = True
            zero_frame.is_rtr = False
            zero_frame.data = [0] * 8
            self.can_tx_pub.publish(zero_frame)
        self.send_keepalive_to_mdds(all_mdd_modules)

    # --- 5. パラメータ送信 ＆ 制御実行モード遷移トリガーサービス ---
    def handle_start_control_service(self, request, response):
        _ = request
        self.get_logger().info("スタート制御要求を受信しました。パラメータの送信を開始します。")

        self.is_sending_params = True
        self.emergency_stopped = False
        with self._state_lock:
            self.mdd_auto_send_fail_count.clear()
            self.mdd_zero_status_count.clear()
        try:
            config_path = self.get_config_path()
            if os.path.exists(config_path):
                with open(config_path, 'r', encoding='utf-8') as f:
                    self.config = json.load(f)

            # 非MDDカスタムプラグインで初期化フレームを持つものがあれば送出
            for plugin in self.module_plugins.values():
                if isinstance(plugin, (RobomasModulePlugin, VescModulePlugin)):
                    plugin.force_stop = False
                    plugin.reset_pid()
                elif isinstance(plugin, RobStrideModulePlugin):
                    plugin.force_stop = False
                elif not isinstance(plugin, MddModulePlugin):
                    for frame in plugin.build_init_frames():
                        self.can_tx_pub.publish(frame)
                        time.sleep(0.02)

            mdd_modules = [m for m in self.config.get('modules', []) if m.get('type') == 'mdd']
            if not mdd_modules:
                self.control_start_monotonic = time.monotonic()
                self.is_running = True
                response.success = True
                response.message = "MDDモジュールが登録されていないため、即時制御モードを開始しました。"
                return response

            for mod in mdd_modules:
                name = mod['name']
                self.mdd_param_confirmed[name] = False
                self.mdd_param_sent_at[name] = 0.0
                if name in self.mdd_feedback_cache:
                    self.mdd_feedback_cache[name]['system_status'] = 0

            max_rounds = 6
            for round_num in range(1, max_rounds + 1):
                pending_mdds = [
                    mod for mod in mdd_modules
                    if not self.mdd_param_confirmed.get(mod['name'], False)
                ]
                if not pending_mdds:
                    break

                pending_names = ", ".join(f"{m['name']}({m['base_id']})" for m in pending_mdds)
                log_msg = f"[PARAM] パラメータ送信ラウンド {round_num} (未完了: {pending_names})"
                self.get_logger().info(log_msg)
                self.publish_ui_log(log_msg)

                for mod in pending_mdds:
                    self.send_single_mdd_params(mod, mdd_modules)

                wait_start = time.monotonic()
                while (time.monotonic() - wait_start) < 0.40:
                    if all(self.mdd_param_confirmed.get(m['name'], False) for m in mdd_modules):
                        break
                    self.send_keepalive_to_mdds(mdd_modules)
                    time.sleep(0.040)

                if all(self.mdd_param_confirmed.get(m['name'], False) for m in mdd_modules):
                    break

            unconfirmed_mdds = [
                f"{m['name']}({m['base_id']})"
                for m in mdd_modules
                if not self.mdd_param_confirmed.get(m['name'], False)
            ]
            confirmed_count = len(mdd_modules) - len(unconfirmed_mdds)

            if not unconfirmed_mdds:
                self.control_start_monotonic = time.monotonic()
                self.is_running = True
                msg = f"全 {len(mdd_modules)} 台のMDDマイコンの設定完了を確認し、制御システムが実行状態に遷移しました。"
                self.get_logger().info(msg)
                self.publish_ui_log(f"[SYSTEM] {msg}")
                response.success = True
                response.message = msg
            else:
                if confirmed_count > 0:
                    self.control_start_monotonic = time.monotonic()
                    self.is_running = True
                warn_msg = (
                    f"未応答のMDDがあります ({', '.join(unconfirmed_mdds)})。"
                    f"CANチャンネル選択 (CAN1 / CAN2) または基板の電源・配線を確認してください。"
                )
                self.get_logger().warning(warn_msg)
                self.publish_ui_log(f"[WARNING] {warn_msg}")
                response.success = False
                response.message = warn_msg

        except Exception as e:
            self.is_running = False
            response.success = False
            response.message = f"パラメータ送信中にエラーが発生しました: {str(e)}"
            self.get_logger().error(f"パラメータ送信エラー: {str(e)}")
        finally:
            self.is_sending_params = False

        return response

    def handle_reload_config_service(self, request, response):
        """設定ファイル更新時にトピックを動的再生成するサービスハンドラー"""
        _ = request
        self.get_logger().info("モジュール設定のリロード要求を受信しました。トピックを再生成します。")
        try:
            self.load_config_and_initialize()
            response.success = True
            response.message = "モジュール構成を正常に再読み込みしました。"
        except Exception as e:
            response.success = False
            response.message = f"リロード失敗: {str(e)}"
            self.get_logger().error(f"リロード失敗: {str(e)}")
        return response

    def handle_config_sync_callback(self, msg):
        """
        WebServerから送信された最新のモジュール構成設定を受信し、
        modules_config.json に上書き保存する
        """
        self.get_logger().info("モジュール構成同期メッセージを受信しました。")
        try:
            config_data = json.loads(msg.data)
            config_path = self.get_config_path()
            Path(config_path).parent.mkdir(parents=True, exist_ok=True)
            with open(config_path, 'w', encoding='utf-8') as f:
                json.dump(config_data, f, indent=2, ensure_ascii=False)
            self.get_logger().info(f"設定ファイルを同期保存しました: {config_path}")
        except Exception as e:
            self.get_logger().error(f"構成同期データの保存に失敗しました: {str(e)}")


def main(args=None):
    rclpy.init(args=args)
    node = ModuleManager()

    executor = rclpy.executors.MultiThreadedExecutor()
    executor.add_node(node)
    try:
        executor.spin()
    except KeyboardInterrupt:
        pass
    finally:
        node.destroy_node()
        rclpy.try_shutdown()


if __name__ == '__main__':
    main()

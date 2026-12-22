import json
import math
import os
import struct
import threading
from typing import Dict, List, Optional

import rclpy
from rclpy.node import Node
from rclpy.callback_groups import ReentrantCallbackGroup
from can_msgs.msg import Frame
from nav_msgs.msg import Odometry
from geometry_msgs.msg import TransformStamped, Quaternion
from std_msgs.msg import String, Empty
from altair_interfaces.msg import CanStatus
from altair_interfaces.srv import ConnectCan, ConnectEthCan, GetAvailablePorts
from altair_core.paths import get_config_path
from altair_core.kinematics import ChassisKinematics
from altair_core.modules.robomas_module import parse_robomas_motor_id, get_robomas_can_ids
from altair_core.modules.mdd_module import (
    parse_mdd_node_id,
    mdd_can_id,
    MDD_CAN_PREFIX,
    MDD_NODE_ID_BROADCAST,
    MDD_MSG_PARAM_PI,
    MDD_MSG_PARAM_D,
    MDD_MSG_MODE,
    MDD_MSG_COMMAND,
    MDD_MSG_TARGET,
    MDD_MSG_STATUS,
    MDD_MSG_DEG,
    MDD_MSG_RPS,
    MDD_CMD_ENC_RESET,
    MDD_CMD_PID_RESET,
    MDD_CMD_ALL_RESET,
    MDD_CMD_ESTOP,
)

try:
    import tf2_ros
    HAS_TF2 = True
except ImportError:
    HAS_TF2 = False


def euler_to_quaternion(roll: float, pitch: float, yaw: float) -> Quaternion:
    """オイラー角 (rad) から geometry_msgs/msg/Quaternion を作成"""
    cy = math.cos(yaw * 0.5)
    sy = math.sin(yaw * 0.5)
    cp = math.cos(pitch * 0.5)
    sp = math.sin(pitch * 0.5)
    cr = math.cos(roll * 0.5)
    sr = math.sin(roll * 0.5)

    q = Quaternion()
    q.w = cr * cp * cy + sr * sp * sy
    q.x = sr * cp * cy - cr * sp * sy
    q.y = cr * sp * cy + sr * cp * sy
    q.z = cr * cp * sy - sr * sp * cy
    return q


class VirtualMddState:
    """仮想 MDD モジュール1台分の内部状態 (プロトコル v2)"""
    def __init__(self, name: str, base_id):
        self.name = name
        self.node_id = parse_mdd_node_id(base_id)
        self.base_id = self.node_id
        self.system_status = 0  # 0: 待機, 1: 制御実行中
        self.error_code = 0
        self.limit_switches = [False, False, False, False]
        self.modes = [0, 0, 0, 0]  # 0: PWM(-99..99), 1: Speed(rps), 2: Angle(deg)
        self.max_pwm = [99, 99, 99, 99]
        self.diameters = [100.0, 100.0, 100.0, 100.0]
        self.param_pi_rx = [False, False, False, False]
        self.param_d_rx = [False, False, False, False]
        self.targets = [0.0, 0.0, 0.0, 0.0]
        self.angles = [0.0, 0.0, 0.0, 0.0]  # deg (上限ラップなし)
        self.speeds = [0.0, 0.0, 0.0, 0.0]  # rps

    def all_params_received(self) -> bool:
        return all(self.param_pi_rx) and all(self.param_d_rx)

    def step(self, dt: float):
        if self.system_status != 1:
            self.speeds = [0.0, 0.0, 0.0, 0.0]
            return

        for i in range(4):
            mode = self.modes[i]
            target = self.targets[i]
            if mode == 0:
                # PWM制御モード (-99..99% を簡易速度モデルへ変換)
                pwm = max(-float(self.max_pwm[i]), min(float(self.max_pwm[i]), target))
                target_rps = (pwm / 99.0) * 5.0
                self.speeds[i] += (target_rps - self.speeds[i]) * min(1.0, dt * 15.0)
                self.angles[i] += self.speeds[i] * 360.0 * dt
            elif mode == 1:
                # 速度制御モード: 1次遅れで目標速度(rps)へ追従
                self.speeds[i] += (target - self.speeds[i]) * min(1.0, dt * 20.0)
                self.angles[i] += self.speeds[i] * 360.0 * dt
            else:
                # 角度制御モード: 目標角度(deg)へ比例追従
                err_deg = target - self.angles[i]
                rps = max(-5.0, min(5.0, (err_deg / 360.0) * 5.0))
                self.speeds[i] = rps
                self.angles[i] += rps * 360.0 * dt


class VirtualServoState:
    """仮想 6ch サーボモジュール1台分の内部状態"""
    def __init__(self, name: str, base_id: int):
        self.name = name
        self.base_id = base_id
        self.angles = [90, 90, 90, 90, 90, 90]


class VirtualSolenoidState:
    """仮想 12ch 電磁弁モジュール1台分の内部状態"""
    def __init__(self, name: str, base_id: int):
        self.name = name
        self.base_id = base_id
        self.valves = [False] * 12


class VirtualRobomasState:
    """仮想 RoboMaster モーター1台分の内部状態"""
    def __init__(self, name: str, motor_model: str, motor_id: int, can_channel: str = ""):
        self.name = name
        self.motor_model = motor_model
        self.motor_id = motor_id
        self.can_channel = can_channel
        self.tx_can_id, self.slot_idx, self.rx_can_id = get_robomas_can_ids(motor_model, motor_id)
        self.cmd_val = 0
        self.angle_deg = 0.0
        self.raw_angle = 0
        self.speed_rpm = 0.0
        self.torque_current = 0
        self.temperature = 32

    def step(self, dt: float):
        if self.motor_model == "gm6020":
            max_rpm = 320.0
            max_cmd = 30000.0
        elif self.motor_model == "m2006":
            max_rpm = 500.0
            max_cmd = 16384.0
        else:
            max_rpm = 482.0
            max_cmd = 16384.0

        target_rpm = (float(self.cmd_val) / max_cmd) * max_rpm
        self.speed_rpm += (target_rpm - self.speed_rpm) * min(1.0, dt * 15.0)
        self.angle_deg += (self.speed_rpm / 60.0) * 360.0 * dt
        self.raw_angle = int(((self.angle_deg % 360.0) / 360.0) * 8192.0) & 0x1FFF
        self.torque_current = int(max(-16384, min(16384, self.cmd_val)))


class VirtualCanNode(Node):
    """
    実機レス（ハードウェアなし）で Altair Framework 全体の動作確認・デバッグを可能にする
    仮想 CAN バス & ロボットシミュレータノード (`--sim` モード用)。
    
    機能:
    1. 仮想 CAN バス応答 (MDD, Servo, Solenoid の送受信)
    2. リミットスイッチ / エラー状態の動的注入
    3. ロボット足回り順運動学オドメトリ積算
    4. /odom (nav_msgs/msg/Odometry) 及び /tf (odom -> base_link) のパブリッシュ
    5. Web UI 連携用の /altair/sim/state 配信
    """
    def __init__(self):
        super().__init__("virtual_can_node")
        self.callback_group = ReentrantCallbackGroup()

        # CAN バス送受信インターフェース
        self.can_rx_pub = self.create_publisher(Frame, "/altair/can/rx", 100)
        self.can_status_pub = self.create_publisher(CanStatus, "/altair/can/status", 10)
        self.can_tx_sub = self.create_subscription(
            Frame, "/altair/can/tx", self.on_can_tx, 100, callback_group=self.callback_group
        )

        # オドメトリ & TF ブロードキャスト
        self.odom_pub = self.create_publisher(Odometry, "/odom", 20)
        if HAS_TF2:
            self.tf_broadcaster = tf2_ros.TransformBroadcaster(self)
        else:
            self.tf_broadcaster = None

        # シミュレータ状態配信用トピック (Web UI / 外部ノード用)
        self.sim_state_pub = self.create_publisher(String, "/altair/sim/state", 10)

        # シミュレータ操作用トピック (リミットスイッチ注入 / 位置リセット)
        self.create_subscription(
            String, "/altair/sim/set_limit_sw", self.on_set_limit_sw, 10, callback_group=self.callback_group
        )
        self.create_subscription(
            Empty, "/altair/sim/reset_pose", self.on_reset_pose, 10, callback_group=self.callback_group
        )
        self.create_subscription(
            String, "/altair/config_sync", self.on_config_sync, 10, callback_group=self.callback_group
        )

        # WebUI からの接続要求サービス応答
        self.create_service(GetAvailablePorts, "/altair/can/get_ports", self.handle_get_ports)
        self.create_service(ConnectCan, "/altair/can/connect", self.handle_connect_can)
        self.create_service(ConnectEthCan, "/altair/eth_can/connect", self.handle_connect_eth)

        # 仮想デバイス管理
        self._state_lock = threading.RLock()
        self.virtual_mdds: Dict[int, VirtualMddState] = {}
        self.virtual_servos: Dict[int, VirtualServoState] = {}
        self.virtual_solenoids: Dict[int, VirtualSolenoidState] = {}
        self.virtual_robomas: List[VirtualRobomasState] = []

        # 運動学 & オドメトリ状態
        self.kinematics: Optional[ChassisKinematics] = None
        self.drive_mdd_base_id: int = 1
        self.robot_x: float = 0.0
        self.robot_y: float = 0.0
        self.robot_theta: float = 0.0  # rad
        self.linear_x: float = 0.0
        self.linear_y: float = 0.0
        self.angular_z: float = 0.0

        self._load_configuration()

        # 100Hz 仮想マイコン更新 & CANフィードバック送信
        self.sim_timer = self.create_timer(0.01, self.sim_step, callback_group=self.callback_group)
        # 50Hz オドメトリ・TF 配信
        self.odom_timer = self.create_timer(0.02, self.publish_odometry, callback_group=self.callback_group)
        # 10Hz Web UI 向け総合ステータス配信
        self.ui_timer = self.create_timer(0.1, self.publish_sim_ui_state, callback_group=self.callback_group)
        # 1Hz CANステータス配信
        self.status_timer = self.create_timer(1.0, self.publish_status, callback_group=self.callback_group)

        self.get_logger().info(
            "Virtual CAN & Robot Simulator が起動しました (--sim モード)。"
            " /odom, /tf, /altair/sim/state をパブリッシュ中。"
        )

    def _load_configuration(self, cfg_override: Optional[dict] = None):
        cfg = cfg_override
        if cfg is None:
            config_path = get_config_path()
            if os.path.exists(config_path):
                try:
                    with open(config_path, "r", encoding="utf-8") as f:
                        cfg = json.load(f)
                except Exception as e:
                    self.get_logger().error(f"シミュレータ設定の読み込みに失敗しました: {e}")

        with self._state_lock:
            self.virtual_mdds.clear()
            self.virtual_servos.clear()
            self.virtual_solenoids.clear()
            self.virtual_robomas.clear()

            if cfg is not None:
                try:
                    self.kinematics = ChassisKinematics(cfg)

                    for mod in cfg.get("modules", []):
                        mod_type = mod.get("type")
                        mod_name = mod.get("name", "Module")
                        base_id_str = str(mod.get("base_id", "0x200")).strip()
                        mod_ch = str(mod.get("can_channel", "")).strip().lower()

                        if mod_type == "robomas":
                            rm_cfg = mod.get("robomas") or {}
                            model = str(rm_cfg.get("motor_model", "m3508")).lower()
                            mid = parse_robomas_motor_id(base_id_str, model)
                            if mid is not None:
                                self.virtual_robomas.append(
                                    VirtualRobomasState(mod_name, model, mid, mod_ch)
                                )
                            continue

                        if mod_type == "mdd":
                            node_id = parse_mdd_node_id(base_id_str)
                            self.virtual_mdds[node_id] = VirtualMddState(mod_name, node_id)
                            if mod_name == self.kinematics.drive_module_name:
                                self.drive_mdd_base_id = node_id
                            continue

                        base_id = int(base_id_str, 16) if base_id_str.lower().startswith("0x") else int(base_id_str)

                        if mod_type == "servo":
                            self.virtual_servos[base_id] = VirtualServoState(mod_name, base_id)
                        elif mod_type == "solenoid":
                            self.virtual_solenoids[base_id] = VirtualSolenoidState(mod_name, base_id)

                except Exception as e:
                    self.get_logger().error(f"シミュレータ設定の解析に失敗しました: {e}")

            # デフォルト MDD のフォールバック
            if not self.virtual_mdds and not self.virtual_robomas:
                self.virtual_mdds[1] = VirtualMddState("MDD1", 1)
                self.drive_mdd_base_id = 1
            if not self.virtual_servos:
                self.virtual_servos[0x100] = VirtualServoState("SERVO1", 0x100)
            if not self.virtual_solenoids:
                self.virtual_solenoids[0x300] = VirtualSolenoidState("VALVE1", 0x300)

    def on_config_sync(self, msg: String):
        """WebUI でのモジュール構成変更を受信JSONからシミュレータ側へ即時反映する"""
        cfg = None
        if msg.data:
            try:
                cfg = json.loads(msg.data)
            except Exception as e:
                self.get_logger().warning(f"[VirtualCAN] 同期JSONのパースに失敗したためディスクから再読み込みします: {e}")
        self._load_configuration(cfg_override=cfg)
        self.get_logger().info("[VirtualCAN] モジュール設定を再読み込みしました。")

    def handle_get_ports(self, request, response):
        _ = request
        response.ports = ["VIRTUAL_CAN_SIM"]
        return response

    def handle_connect_can(self, request, response):
        _ = request
        response.success = True
        response.message = "Connected to Virtual CAN Simulator"
        return response

    def handle_connect_eth(self, request, response):
        _ = request
        response.success = True
        response.message = "Connected to Virtual Ethernet-CAN Simulator"
        return response

    def publish_status(self):
        msg = CanStatus()
        msg.is_connected = True
        msg.active_port = "VIRTUAL_CAN_SIM"
        msg.bitrate = 1000000
        msg.error_message = ""
        self.can_status_pub.publish(msg)

    def on_set_limit_sw(self, msg: String):
        """Web UI や外部テストスクリプトからのリミットスイッチ状態注入"""
        try:
            data = json.loads(msg.data)
            # data: {"mdd": "MDD1" or base_id, "index": 0..3, "state": bool}
            target_id = None
            with self._state_lock:
                if "mdd" in data:
                    m_ident = data["mdd"]
                    if isinstance(m_ident, str) and not m_ident.startswith("0x"):
                        for b_id, m in self.virtual_mdds.items():
                            if m.name == m_ident:
                                target_id = b_id
                                break
                    else:
                        target_id = parse_mdd_node_id(m_ident)
                elif "base_id" in data:
                    target_id = parse_mdd_node_id(data["base_id"])

                if target_id is not None and target_id in self.virtual_mdds:
                    idx = int(data.get("index", 0))
                    state = bool(data.get("state", False))
                    if 0 <= idx < 4:
                        self.virtual_mdds[target_id].limit_switches[idx] = state
                        self.get_logger().info(
                            f"[VirtualCAN] MDD({self.virtual_mdds[target_id].name}) SW{idx+1} を {state} に変更しました"
                        )
        except Exception as e:
            self.get_logger().error(f"リミットSW注入パース失敗: {e}")

    def on_reset_pose(self, msg: Empty):
        _ = msg
        self.robot_x = 0.0
        self.robot_y = 0.0
        self.robot_theta = 0.0
        self.linear_x = 0.0
        self.linear_y = 0.0
        self.angular_z = 0.0
        self.get_logger().info("[VirtualCAN] 仮想ロボットの自己位置を (0, 0, 0) にリセットしました。")

    def on_can_tx(self, frame: Frame):
        can_id = frame.id
        with self._state_lock:
            # 1. サーボモジュール (BaseID 一致)
            for b_id, srv in self.virtual_servos.items():
                if can_id == b_id and frame.dlc >= 6:
                    srv.angles = [int(a) for a in frame.data[:6]]
                    return

            # 2. 電磁弁モジュール (BaseID 一致)
            for b_id, sol in self.virtual_solenoids.items():
                if can_id == b_id and frame.dlc >= 2:
                    b0 = frame.data[0]
                    b1 = frame.data[1]
                    for i in range(8):
                        sol.valves[i] = bool((b0 >> i) & 1)
                    for i in range(4):
                        sol.valves[8 + i] = bool((b1 >> i) & 1)
                    return

            # 2.5 RoboMaster モーター (0x200 / 0x1FF / 0x2FF)
            if can_id in (0x200, 0x1FF, 0x2FF) and frame.dlc >= 8 and self.virtual_robomas:
                tx_ch = (frame.header.frame_id or "").strip().lower()
                slots = struct.unpack(">hhhh", bytes(frame.data[:8]))
                matched_rm = False
                for rm in self.virtual_robomas:
                    if rm.tx_can_id != can_id:
                        continue
                    if tx_ch in ("can1", "can2") and rm.can_channel in ("can1", "can2") and tx_ch != rm.can_channel:
                        continue
                    rm.cmd_val = int(slots[rm.slot_idx])
                    matched_rm = True
                if matched_rm:
                    return

            # 3. MDD モジュール (v2: 29bit 拡張ID + float)
            if frame.is_extended and ((can_id >> 24) & 0x1F) == MDD_CAN_PREFIX:
                node_id = (can_id >> 16) & 0xFF
                msg_type = (can_id >> 8) & 0xFF
                sub_id = can_id & 0xFF

                if node_id == MDD_NODE_ID_BROADCAST:
                    targets_mdd = list(self.virtual_mdds.values())
                else:
                    if 1 <= node_id <= 254 and node_id not in self.virtual_mdds:
                        self.virtual_mdds[node_id] = VirtualMddState(f"MDD_{node_id}", node_id)
                    m = self.virtual_mdds.get(node_id)
                    targets_mdd = [m] if m is not None else []

                for mdd in targets_mdd:
                    if msg_type == MDD_MSG_PARAM_PI and sub_id < 4 and frame.dlc >= 8:
                        mdd.param_pi_rx[sub_id] = True
                    elif msg_type == MDD_MSG_PARAM_D and sub_id < 4 and frame.dlc >= 8:
                        _, _, max_pwm, _, _ = struct.unpack("<fbBBB", bytes(frame.data[:8]))
                        mdd.max_pwm[sub_id] = max(0, min(99, int(max_pwm)))
                        mdd.param_d_rx[sub_id] = True
                    elif msg_type == MDD_MSG_MODE and sub_id == 0 and frame.dlc >= 5:
                        mdd.modes = [max(0, min(2, int(x))) for x in frame.data[:4]]
                        enable = int(frame.data[4])
                        if enable == 1 and mdd.all_params_received():
                            mdd.system_status = 1
                        elif enable == 0:
                            mdd.system_status = 0
                            mdd.targets = [0.0, 0.0, 0.0, 0.0]
                    elif msg_type == MDD_MSG_COMMAND and sub_id == 0 and frame.dlc >= 6:
                        cmd, ch_mask, preset, _, _ = struct.unpack("<BBfBB", bytes(frame.data[:8]))
                        if cmd in (MDD_CMD_ENC_RESET, MDD_CMD_ALL_RESET):
                            for i in range(4):
                                if ch_mask & (1 << i):
                                    mdd.angles[i] = float(preset)
                        elif cmd == MDD_CMD_ESTOP:
                            mdd.system_status = 0
                            mdd.targets = [0.0, 0.0, 0.0, 0.0]
                    elif msg_type == MDD_MSG_TARGET and sub_id in (0, 1) and frame.dlc >= 8:
                        t0, t1 = struct.unpack("<ff", bytes(frame.data[:8]))
                        ch0 = sub_id * 2
                        mdd.targets[ch0] = float(t0)
                        mdd.targets[ch0 + 1] = float(t1)
                return

    def sim_step(self):
        dt = 0.01
        now_msg = self.get_clock().now().to_msg()

        with self._state_lock:
            mdd_items = list(self.virtual_mdds.items())
        for node_id, mdd in mdd_items:
            mdd.step(dt)

            # A. ステータスフレーム (v2: MSG=0x20, SUB=0)
            packed_modes = (
                (int(mdd.modes[0]) & 0x03)
                | ((int(mdd.modes[1]) & 0x03) << 2)
                | ((int(mdd.modes[2]) & 0x03) << 4)
                | ((int(mdd.modes[3]) & 0x03) << 6)
            )
            status_frame = Frame()
            status_frame.header.stamp = now_msg
            status_frame.id = mdd_can_id(node_id, MDD_MSG_STATUS, 0)
            status_frame.dlc = 8
            status_frame.is_extended = True
            status_frame.is_rtr = False
            status_frame.data = [
                1 if mdd.limit_switches[0] else 0,
                1 if mdd.limit_switches[1] else 0,
                1 if mdd.limit_switches[2] else 0,
                1 if mdd.limit_switches[3] else 0,
                int(mdd.error_code),
                int(mdd.system_status),
                packed_modes,
                0,
            ]
            self.can_rx_pub.publish(status_frame)

            # B. エンコーダ現在角度フレーム (v2: MSG=0x21, SUB=0,1)
            for sub_id, (a0, a1) in enumerate([(mdd.angles[0], mdd.angles[1]), (mdd.angles[2], mdd.angles[3])]):
                angle_frame = Frame()
                angle_frame.header.stamp = now_msg
                angle_frame.id = mdd_can_id(node_id, MDD_MSG_DEG, sub_id)
                angle_frame.dlc = 8
                angle_frame.is_extended = True
                angle_frame.is_rtr = False
                angle_frame.data = list(struct.pack("<ff", float(a0), float(a1)))
                self.can_rx_pub.publish(angle_frame)

            # C. エンコーダ現在速度フレーム (v2: MSG=0x22, SUB=0,1)
            for sub_id, (s0, s1) in enumerate([(mdd.speeds[0], mdd.speeds[1]), (mdd.speeds[2], mdd.speeds[3])]):
                speed_frame = Frame()
                speed_frame.header.stamp = now_msg
                speed_frame.id = mdd_can_id(node_id, MDD_MSG_RPS, sub_id)
                speed_frame.dlc = 8
                speed_frame.is_extended = True
                speed_frame.is_rtr = False
                speed_frame.data = list(struct.pack("<ff", float(s0), float(s1)))
                self.can_rx_pub.publish(speed_frame)

        # 仮想 RoboMaster モーター更新 & フィードバックフレーム (0x201..0x20B)
        with self._state_lock:
            rm_list = list(self.virtual_robomas)
        for rm in rm_list:
            rm.step(dt)
            rm_frame = Frame()
            rm_frame.header.stamp = now_msg
            if rm.can_channel in ("can1", "can2"):
                rm_frame.header.frame_id = rm.can_channel
            rm_frame.id = rm.rx_can_id
            rm_frame.dlc = 8
            rm_frame.is_extended = False
            rm_frame.is_rtr = False
            spd_i16 = max(-32768, min(32767, int(round(rm.speed_rpm))))
            cur_i16 = max(-32768, min(32767, int(rm.torque_current)))
            rm_frame.data = list(
                struct.pack(">HhhBB", rm.raw_angle, spd_i16, cur_i16, rm.temperature, 0)
            )
            self.can_rx_pub.publish(rm_frame)

        # 足回りオドメトリ積算
        with self._state_lock:
            drive_mdd = self.virtual_mdds.get(self.drive_mdd_base_id)
            kinematics = self.kinematics
        if drive_mdd and kinematics:
            # 順運動学で機体速度を計算
            self.linear_x, self.linear_y, self.angular_z = (
                kinematics.compute_forward_from_speeds(drive_mdd.speeds)
            )

            # ロボット座標系からワールド座標系への変換と積分
            # REP-103: linear_x = 前進 (ワールドX方向(theta=0時)), linear_y = 左進 (ワールドY方向(theta=0時))
            c = math.cos(self.robot_theta)
            s = math.sin(self.robot_theta)
            world_vx = self.linear_x * c - self.linear_y * s
            world_vy = self.linear_x * s + self.linear_y * c

            self.robot_x += world_vx * dt
            self.robot_y += world_vy * dt
            self.robot_theta += self.angular_z * dt
            # -pi ~ pi に正規化
            self.robot_theta = math.atan2(math.sin(self.robot_theta), math.cos(self.robot_theta))

    def publish_odometry(self):
        """/odom および /tf (odom -> base_link) のパブリッシュ"""
        now = self.get_clock().now()
        now_msg = now.to_msg()
        q = euler_to_quaternion(0.0, 0.0, self.robot_theta)

        # 1. nav_msgs/msg/Odometry
        odom = Odometry()
        odom.header.stamp = now_msg
        odom.header.frame_id = "odom"
        odom.child_frame_id = "base_link"

        odom.pose.pose.position.x = float(self.robot_x)
        odom.pose.pose.position.y = float(self.robot_y)
        odom.pose.pose.position.z = 0.0
        odom.pose.pose.orientation = q

        odom.twist.twist.linear.x = float(self.linear_x)
        odom.twist.twist.linear.y = float(self.linear_y)
        odom.twist.twist.linear.z = 0.0
        odom.twist.twist.angular.x = 0.0
        odom.twist.twist.angular.y = 0.0
        odom.twist.twist.angular.z = float(self.angular_z)

        self.odom_pub.publish(odom)

        # 2. tf2 (odom -> base_link)
        if self.tf_broadcaster:
            t = TransformStamped()
            t.header.stamp = now_msg
            t.header.frame_id = "odom"
            t.child_frame_id = "base_link"
            t.transform.translation.x = float(self.robot_x)
            t.transform.translation.y = float(self.robot_y)
            t.transform.translation.z = 0.0
            t.transform.rotation = q
            self.tf_broadcaster.sendTransform(t)

    def publish_sim_ui_state(self):
        """Web UI や外部可視化ツール向け総合ステータス配信"""
        with self._state_lock:
            mdds_list = list(self.virtual_mdds.values())
            servos_list = list(self.virtual_servos.values())
            solenoids_list = list(self.virtual_solenoids.values())
            robomas_list = list(self.virtual_robomas)
        data = {
            "pose": {
                "x": round(self.robot_x, 3),
                "y": round(self.robot_y, 3),
                "theta_deg": round(math.degrees(self.robot_theta), 1),
                "vx": round(self.linear_x, 3),
                "vy": round(self.linear_y, 3),
                "omega_deg": round(math.degrees(self.angular_z), 1),
            },
            "mdds": [
                {
                    "name": m.name,
                    "base_id": str(m.node_id),
                    "limits": m.limit_switches,
                    "speeds": [round(s, 2) for s in m.speeds],
                    "angles": [round(a, 1) for a in m.angles],
                    "targets": [round(t, 2) for t in m.targets],
                    "status": m.system_status,
                }
                for m in mdds_list
            ],
            "servos": [
                {
                    "name": s.name,
                    "base_id": hex(s.base_id),
                    "angles": s.angles,
                }
                for s in servos_list
            ],
            "solenoids": [
                {
                    "name": s.name,
                    "base_id": hex(s.base_id),
                    "valves": s.valves,
                }
                for s in solenoids_list
            ],
            "robomas": [
                {
                    "name": rm.name,
                    "model": rm.motor_model,
                    "motor_id": rm.motor_id,
                    "angle_deg": round(rm.angle_deg, 1),
                    "speed_rpm": round(rm.speed_rpm, 1),
                    "cmd": rm.cmd_val,
                }
                for rm in robomas_list
            ],
        }
        msg = String()
        msg.data = json.dumps(data)
        self.sim_state_pub.publish(msg)


def main(args=None):
    rclpy.init(args=args)
    node = VirtualCanNode()
    executor = rclpy.executors.MultiThreadedExecutor()
    executor.add_node(node)
    try:
        executor.spin()
    except KeyboardInterrupt:
        pass
    finally:
        node.destroy_node()
        rclpy.try_shutdown()


if __name__ == "__main__":
    main()

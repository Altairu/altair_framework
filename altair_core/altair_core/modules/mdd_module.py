import json
import math
import struct
import time
from typing import List
from can_msgs.msg import Frame
from std_msgs.msg import String
from altair_interfaces.msg import MddCommand, MddFeedback
from altair_core.modules.base_module import BaseModulePlugin, register_module

# --- MDD CAN プロトコル v2 定数・ヘルパー (29bit 拡張ID + float) ---
MDD_CAN_PREFIX = 0x1E
MDD_NODE_ID_BROADCAST = 0xFF

MDD_MSG_PARAM_PI = 0x01
MDD_MSG_PARAM_D = 0x02
MDD_MSG_MODE = 0x03
MDD_MSG_COMMAND = 0x04
MDD_MSG_TARGET = 0x10
MDD_MSG_STATUS = 0x20
MDD_MSG_DEG = 0x21
MDD_MSG_RPS = 0x22

MDD_CMD_ENC_RESET = 0x01
MDD_CMD_PID_RESET = 0x02
MDD_CMD_ALL_RESET = 0x03
MDD_CMD_ESTOP = 0x04


def mdd_can_id(node_id: int, msg_type: int, sub_id: int = 0) -> int:
    return (
        ((MDD_CAN_PREFIX & 0x1F) << 24)
        | ((node_id & 0xFF) << 16)
        | ((msg_type & 0xFF) << 8)
        | (sub_id & 0xFF)
    )


def parse_mdd_node_id(raw) -> int:
    """MDD Node ID (1..254) をパースする ("1", "0x01", "0x1E010000" 形式に対応)"""
    if isinstance(raw, int):
        if (raw >> 24) == MDD_CAN_PREFIX:
            return max(1, min(254, (raw >> 16) & 0xFF))
        return max(1, min(254, raw))
    s = str(raw).strip()
    if s.lower().startswith("0x"):
        val = int(s, 16)
        if (val >> 24) == MDD_CAN_PREFIX:
            return max(1, min(254, (val >> 16) & 0xFF))
        return max(1, min(254, val))
    return max(1, min(254, int(s)))


class MddClient:
    """
    MDD (4ch モータドライバ / プロトコル v2) の制御・フィードバック取得用クライアントクラス
    """
    def __init__(self, node, name: str):
        self.node = node
        self.name = name
        self.latest_feedback = MddFeedback()

        self.cmd_pub = node.create_publisher(MddCommand, f"/altair/{name}/cmd", 10)
        self.ctrl_cmd_pub = node.create_publisher(String, f"/altair/{name}/control_cmd", 10)
        self.feedback_sub = node.create_subscription(
            MddFeedback,
            f"/altair/{name}/feedback",
            self._feedback_callback,
            10,
            callback_group=node.callback_group,
        )

    def _feedback_callback(self, msg: MddFeedback):
        self.latest_feedback = msg

    def set_targets(self, targets):
        """
        4つのモータの目標値を設定します。
        targets: [m1, m2, m3, m4] (単位はモードに応じる: 0=PWM(-99..99) / 1=速度(rps) / 2=角度(deg))
        """
        msg = MddCommand()
        padded = list(targets)[:4]
        while len(padded) < 4:
            padded.append(0.0)
        msg.targets = [float(t) for t in padded]
        self.cmd_pub.publish(msg)

    def stop(self):
        """全4chのモータ目標値を0にして即時停止します。"""
        self.set_targets([0.0, 0.0, 0.0, 0.0])

    def get_feedback(self) -> MddFeedback:
        """最新のフィードバックメッセージ (MddFeedback) を返します。"""
        return self.latest_feedback

    def _publish_ctrl_cmd(self, payload: dict):
        msg = String()
        msg.data = json.dumps(payload)
        self.ctrl_cmd_pub.publish(msg)

    def reset_encoder(self, ch_mask: int = 0x0F, preset_deg: float = 0.0):
        val = float(preset_deg)
        self._publish_ctrl_cmd({
            "action": "enc_reset",
            "ch_mask": int(ch_mask) & 0x0F,
            "preset_deg": val if math.isfinite(val) else 0.0,
        })

    def reset_pid(self, ch_mask: int = 0x0F):
        self._publish_ctrl_cmd({
            "action": "pid_reset",
            "ch_mask": int(ch_mask) & 0x0F,
        })

    def reset_all(self, ch_mask: int = 0x0F, preset_deg: float = 0.0):
        val = float(preset_deg)
        self._publish_ctrl_cmd({
            "action": "all_reset",
            "ch_mask": int(ch_mask) & 0x0F,
            "preset_deg": val if math.isfinite(val) else 0.0,
        })

    def emergency_stop(self):
        self._publish_ctrl_cmd({"action": "estop"})

    def set_modes(self, modes, enable: bool = True):
        padded = [max(0, min(2, int(m))) for m in list(modes)[:4]]
        while len(padded) < 4:
            padded.append(0)
        self._publish_ctrl_cmd({
            "action": "set_mode",
            "modes": padded,
            "enable": bool(enable),
        })

    def set_pid(self, channel: int, p: float, i: float, d: float, direction: int = 1, max_pwm: int = 99):
        self._publish_ctrl_cmd({
            "action": "set_pid",
            "channel": max(1, min(4, int(channel))),
            "p": float(p) if math.isfinite(float(p)) else 0.0,
            "i": float(i) if math.isfinite(float(i)) else 0.0,
            "d": float(d) if math.isfinite(float(d)) else 0.0,
            "direction": -1 if int(direction) < 0 else 1,
            "max_pwm": max(0, min(99, int(max_pwm))),
        })


@register_module("mdd")
class MddModulePlugin(BaseModulePlugin):
    """
    MDD (4ch DCモータドライバ / CAN プロトコル v2) モジュールプラグイン
    """
    def __init__(self, manager_node, module_config: dict):
        super().__init__(manager_node, module_config)
        self.node_id = parse_mdd_node_id(module_config.get("base_id", "1"))
        self.targets = [0.0, 0.0, 0.0, 0.0]
        self.last_cmd_time = 0.0
        self.param_confirmed = False
        self.param_sent_at = 0.0
        self.feedback_cache = {
            "limit_switches": [False, False, False, False],
            "error_code": 0,
            "system_status": 0,
            "modes": [0, 0, 0, 0],
            "angles": [0.0, 0.0, 0.0, 0.0],
            "speeds": [0.0, 0.0, 0.0, 0.0],
        }
        self.feedback_pub = None

    def setup_ros_interfaces(self):
        cmd_topic = f"/altair/{self.name}/cmd"
        fb_topic = f"/altair/{self.name}/feedback"

        self.create_module_subscription(MddCommand, cmd_topic, self._on_cmd)
        self.create_module_subscription(String, f"/altair/{self.name}/control_cmd", self._on_control_cmd)
        self.feedback_pub = self.create_module_publisher(MddFeedback, fb_topic)

        # ModuleManager 側の互換辞書にも参照を保持
        self.node.mdd_targets[self.name] = self.targets
        self.node.mdd_feedback_cache[self.name] = self.feedback_cache
        self.node.mdd_param_confirmed[self.name] = False
        self.node.mdd_param_sent_at[self.name] = 0.0

    def _on_control_cmd(self, msg: String):
        try:
            payload = json.loads(msg.data)
        except Exception:
            return
        action = payload.get("action", "")
        now_msg = self.node.get_clock().now().to_msg()
        frame_id = f"{self.can_channel}:config" if self.can_channel else ":config"

        def pub_ext(msg_type: int, sub_id: int, data_bytes: bytes):
            f = Frame()
            f.header.stamp = now_msg
            f.header.frame_id = frame_id
            f.id = mdd_can_id(self.node_id, msg_type, sub_id)
            f.dlc = 8
            f.is_extended = True
            f.is_rtr = False
            f.data = list(data_bytes)
            self.node.can_tx_pub.publish(f)

        if action in ("enc_reset", "pid_reset", "all_reset", "estop"):
            cmd_map = {
                "enc_reset": MDD_CMD_ENC_RESET,
                "pid_reset": MDD_CMD_PID_RESET,
                "all_reset": MDD_CMD_ALL_RESET,
                "estop": MDD_CMD_ESTOP,
            }
            ch_mask = int(payload.get("ch_mask", 0x0F)) & 0x0F
            preset = float(payload.get("preset_deg", 0.0))
            if not math.isfinite(preset):
                preset = 0.0
            data = struct.pack("<BBfBB", cmd_map[action], ch_mask, preset, 0, 0)
            pub_ext(MDD_MSG_COMMAND, 0, data)
        elif action == "set_mode":
            modes = [max(0, min(2, int(m))) for m in list(payload.get("modes", [0, 0, 0, 0]))[:4]]
            while len(modes) < 4:
                modes.append(0)
            enable = 1 if payload.get("enable", True) else 0
            data = bytes(modes + [enable, 0, 0, 0])
            pub_ext(MDD_MSG_MODE, 0, data)
        elif action == "set_pid":
            ch = max(1, min(4, int(payload.get("channel", 1)))) - 1
            kp = float(payload.get("p", 0.0))
            ki = float(payload.get("i", 0.0))
            kd = float(payload.get("d", 0.0))
            direction = -1 if int(payload.get("direction", 1)) < 0 else 1
            max_pwm = max(0, min(99, int(payload.get("max_pwm", 99))))
            if math.isfinite(kp) and math.isfinite(ki):
                pub_ext(MDD_MSG_PARAM_PI, ch, struct.pack("<ff", kp, ki))
            if math.isfinite(kd):
                pub_ext(MDD_MSG_PARAM_D, ch, struct.pack("<fbBBB", kd, direction, max_pwm, 0, 0))

    def _on_cmd(self, msg: MddCommand):
        self.targets = [float(t) for t in msg.targets[:4]]
        while len(self.targets) < 4:
            self.targets.append(0.0)
        self.last_cmd_time = time.monotonic()
        self.node.cmd_vel_active = False
        self.node.mdd_targets[self.name] = self.targets

    def set_targets_direct(self, targets: List[float]):
        """ModuleManager 内部 (cmd_vel 運動学変換など) から直接目標値を更新する"""
        self.targets = [float(t) for t in targets[:4]]
        while len(self.targets) < 4:
            self.targets.append(0.0)
        self.last_cmd_time = time.monotonic()
        self.node.mdd_targets[self.name] = self.targets

    def build_periodic_tx_frames(self, is_running: bool) -> List[Frame]:
        if not is_running or self.name in self.node.mdd_sending_single:
            return []

        now_msg = self.node.get_clock().now().to_msg()
        frames = []
        for sub_id, (a, b) in enumerate([(self.targets[0], self.targets[1]), (self.targets[2], self.targets[3])]):
            payload = struct.pack("<ff", float(a), float(b))
            frame = Frame()
            frame.header.stamp = now_msg
            frame.header.frame_id = self.can_channel
            frame.id = mdd_can_id(self.node_id, MDD_MSG_TARGET, sub_id)
            frame.dlc = 8
            frame.is_extended = True
            frame.is_rtr = False
            frame.data = list(payload)
            frames.append(frame)
        return frames

    def handle_can_rx(self, frame: Frame) -> bool:
        if not frame.is_extended or not self.matches_rx_channel(frame):
            return False
        can_id = frame.id
        if ((can_id >> 24) & 0x1F) != MDD_CAN_PREFIX:
            return False
        if ((can_id >> 16) & 0xFF) != self.node_id:
            return False

        msg_type = (can_id >> 8) & 0xFF
        sub_id = can_id & 0xFF

        # A. ステータス返信 (MSG=0x20, SUB=0)
        if msg_type == MDD_MSG_STATUS and sub_id == 0:
            if frame.dlc < 7:
                return True
            data = bytes(frame.data[:7])
            self.feedback_cache["limit_switches"] = [bool(b) for b in data[0:4]]
            self.feedback_cache["error_code"] = data[4]

            prev_status = self.feedback_cache.get("system_status", 0)
            raw_status = int(data[5])
            packed_modes = int(data[6])
            self.feedback_cache["system_status"] = raw_status
            self.feedback_cache["modes"] = [
                packed_modes & 0x03,
                (packed_modes >> 2) & 0x03,
                (packed_modes >> 4) & 0x03,
                (packed_modes >> 6) & 0x03,
            ]

            if hasattr(self.node, "on_mdd_status_rx"):
                self.node.on_mdd_status_rx(self.name, raw_status, data[4], prev_status)
            elif raw_status == 1:
                self.param_confirmed = True
                self.node.mdd_param_confirmed[self.name] = True
            else:
                sent_at = self.node.mdd_param_sent_at.get(self.name, 0.0)
                in_grace_period = (time.monotonic() - sent_at) < 1.5
                if not self.node.is_sending_params and not in_grace_period:
                    if self.node.mdd_param_confirmed.get(self.name, False) or (
                        prev_status == 1 and self.node.is_running
                    ):
                        self.param_confirmed = False
                        self.node.mdd_param_confirmed[self.name] = False
                        self.node.is_running = False
                        for p in self.node.module_plugins.values():
                            if isinstance(p, MddModulePlugin):
                                p.set_targets_direct([0.0, 0.0, 0.0, 0.0])
                        warn_msg = (
                            f"マイコン '{self.name}' (NodeID:{self.node_id}) の待機状態へのリセットを検知したため、"
                            f"PC側の制御フラグを安全にリセットしました。"
                        )
                        self.node.get_logger().warning(warn_msg)
                        self.node.publish_ui_log(f"[SYSTEM] {warn_msg}")

            self._publish_feedback()
            return True

        # B. エンコーダ角度 (MSG=0x21, SUB=0/1)
        if msg_type == MDD_MSG_DEG and sub_id <= 1:
            if frame.dlc < 8:
                return True
            a0, a1 = struct.unpack("<ff", bytes(frame.data[:8]))
            ch0 = sub_id * 2
            self.feedback_cache["angles"][ch0] = float(a0)
            self.feedback_cache["angles"][ch0 + 1] = float(a1)
            self._publish_feedback()
            return True

        # C. エンコーダ回転速度 (MSG=0x22, SUB=0/1)
        if msg_type == MDD_MSG_RPS and sub_id <= 1:
            if frame.dlc < 8:
                return True
            s0, s1 = struct.unpack("<ff", bytes(frame.data[:8]))
            ch0 = sub_id * 2
            self.feedback_cache["speeds"][ch0] = float(s0)
            self.feedback_cache["speeds"][ch0 + 1] = float(s1)
            self._publish_feedback()
            return True

        return False

    def _publish_feedback(self):
        if not self.feedback_pub:
            return
        msg = MddFeedback()
        msg.limit_switches = self.feedback_cache["limit_switches"]
        msg.error_code = self.feedback_cache["error_code"]
        msg.system_status = self.feedback_cache["system_status"]
        msg.modes = self.feedback_cache["modes"]
        msg.angles = self.feedback_cache["angles"]
        msg.speeds = self.feedback_cache["speeds"]
        self.feedback_pub.publish(msg)

    @classmethod
    def create_behavior_client(cls, behavior_node, name: str, module_config: dict):
        return MddClient(behavior_node, name)

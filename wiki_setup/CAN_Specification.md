# MDD CAN 通信仕様書 (プロトコル v2)

Altair Framework における CAN 通信仕様です。MDD モジュールは **プロトコル v2 (29bit 拡張 ID / IEEE 754 float / DLC=8 固定)** を採用しています。

## MDD 29bit 拡張 ID ビット構造

```text
CAN_ID = (0x1E << 24) | (node_id << 16) | (msg_type << 8) | sub_id
```

* `bit 28..24` (5bit): プロトコル識別子 = `0x1E` (Altair MDD 固定)
* `bit 23..16` (8bit): Node ID (`0x01`〜`0xFE`: MDD1〜MDD254, `0xFF`: 全 MDD ブロードキャスト予約)
* `bit 15..8` (8bit): メッセージ種別 (`msg_type`)
* `bit 7..0` (8bit): サブ ID / チャンネル (`sub_id`)

数値のバイトオーダーはすべてリトルエンディアンです。10 倍や 1000 倍などのスケール変換はありません。

## 全モジュール CAN ID 一覧 (1 Mbps)

| CAN ID | 種別 | 方向 | モジュール | 内容 | DLC |
|---|---|---|---|---|---|
| `0x100` | 標準 11bit | PC -> MCU | Servo | 6ch 角度指令 (`uint8` × 6, 0〜180度) | 6 B |
| `0x300` | 標準 11bit | PC -> MCU | Solenoid | 12ch 電磁弁 ON/OFF ビットマップ | 2 B |
| `0x1E<NN>0100`〜`0103` | 拡張 29bit | PC -> MCU | MDD | M1〜M4 PID ゲイン P/I (`kp float`, `ki float`) | 8 B |
| `0x1E<NN>0200`〜`0203` | 拡張 29bit | PC -> MCU | MDD | M1〜M4 PID ゲイン D (`kd float`), 方向 (`int8`), 最大 PWM (`uint8`) | 8 B |
| `0x1E<NN>0300` | 拡張 29bit | PC -> MCU | MDD | 4ch 制御モード (`0`=PWM, `1`=速度, `2`=角度) + `enable` | 8 B |
| `0x1E<NN>0400` | 拡張 29bit | PC -> MCU | MDD | 制御コマンド (`0x01`=Encリセット, `0x02`=PIDリセット, `0x03`=両方, `0x04`=緊急停止) | 8 B |
| `0x1E<NN>1000`〜`1001` | 拡張 29bit | PC -> MCU | MDD | 目標値 M1/M2 (`SUB=0`), M3/M4 (`SUB=1`) (`float` × 2) | 8 B |
| `0x1E<NN>2000` | 拡張 29bit | MCU -> PC | MDD | ステータス (Limit SW1〜4, error, status, 現在モードパック) | 8 B |
| `0x1E<NN>2100`〜`2101` | 拡張 29bit | MCU -> PC | MDD | エンコーダ角度 M1/M2, M3/M4 (`float [deg]` × 2) | 8 B |
| `0x1E<NN>2200`〜`2201` | 拡張 29bit | MCU -> PC | MDD | エンコーダ速度 M1/M2, M3/M4 (`float [rps]` × 2) | 8 B |
| `0x200` / `0x1FF` / `0x2FF` | 標準 11bit | PC -> ESC | RoboMaster | 4軸電流/電圧指令 (`int16` BE) | 8 B |
| `0x201`〜`0x20B` | 標準 11bit | ESC -> PC | RoboMaster | フィードバック (角度/速度/電流/温度) | 8 B |

## MDD 動作ルール

* 起動時は待機状態 (`system_status = 0`, 全軸 PWM 0) です。
* 制御開始 (`system_status = 1`) には 4 軸分の P/I (`0x0100..0103`) と D/出力設定 (`0x0200..0203`) の計 8 フレーム受信が必須です。その後 `0x0300` で `enable = 1` を受信すると制御を開始します。
* 制御実行中でも `0x01`〜`0x04` を常時受け付けて動的変更できます。`NaN` / `Inf` を含む float は安全のため破棄します。
* `ERR_CAN_RX_TIMEOUT` (1000ms 無受信) 発生時はフェイルセーフとして全軸 PWM 0 / 目標値 0 / PID リセットとします。

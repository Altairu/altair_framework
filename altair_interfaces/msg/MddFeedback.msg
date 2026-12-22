# MDD (モータドライバ) のフィードバック情報メッセージ定義 (v2)

bool[4] limit_switches  # Limit SW1 - SW4 の状態 (True = ON / 押されている, False = OFF)
uint8 error_code        # システムエラーコード (0:正常, 1:初期化タイムアウト, 2:CAN受信タイムアウト, 4:送信失敗)
uint8 system_status     # システム動作状態 (0: 待機モード, 1: 制御実行モード)
uint8[4] modes          # マイコン側の現在制御モード (0:PWM, 1:速度, 2:角度)

float32[4] angles       # モータ1〜4の現在角度 [degree] (IEEE 754 float 直接受信)
float32[4] speeds       # モータ1〜4の現在回転速度 [rps] (IEEE 754 float 直接受信)

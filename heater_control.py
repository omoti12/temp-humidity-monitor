#!/usr/bin/env python3
"""ヒーター制御: SHT31 の温度を見て、ヒーターを入れたり切ったりする。
温度の読み方は2通り:
  ・ヒーター専用のラズパイ: SHT31 を直接読む（HEATER_SHT31_ADDR=0x44 などを設定する）
  ・温度計測のラズパイで一緒に動かす: sht31_logger.py が書く now.json を読む（HEATER_SHT31_ADDR を設定しない）"""
# ============================================================
# このプログラムの役割
#   5秒ごとに今の温度を読み（SHT31 を直接、または now.json から）、
#     温度が「設定温度 − 幅」より低い → ヒーターを入れる
#     温度が「設定温度」以上            → ヒーターを切る
#   （そのあいだは今の状態のまま。入り切りをくり返しすぎないため）
#
# 安全のため、次のときは必ず切る（ふだんの入り切りより優先）
#   ・温度が読めない／温度が古い（30秒以上更新されていない）… センサーや記録のプログラムが止まった
#   ・温度が上限（HEATER_MAX）以上                              … 何かがおかしい。警報メールを送る
#   ・入りっぱなしが上限の時間（HEATER_MAX_ON_MIN）を超えた    … 温まらない＝どこかおかしい。休ませる
#   ・このプログラムが止まった・ラズパイが止まった              … ピンが出なくなり、回路の 10kΩ で必ず OFF
#   ラズパイと関係ない安全装置（サーモスタット）は、回路の側で別に入れる
#
# つなぎ方（ラズパイ側）
#   GPIO ピン（HEATER_PIN。16番ピン = GPIO23。11番は加速度センサーが使っている）→ 1kΩ → トランジスタのベース。ベースと GND のあいだに 10kΩ
#   トランジスタ → SSR → ヒーター（くわしくは「測り方と仕組み」のページ）
#
# 動かし方
#   ふだんは systemd（heater-control.service）が自動で動かす
#   配線の確認（ヒーターを N 秒だけ入れて切る）: python3 ~/temp-monitor/heater_control.py --test 5
#   ログを見る: journalctl -u heater-control -n 20
#   設定は heater-control.service の Environment= で変える（設定温度・幅・上限）
# ============================================================
import csv
import json
import os
import sys
import time
from datetime import datetime

from gpiozero import DigitalOutputDevice

import alert_mail

# ---- 設定値（systemd の Environment= で変えられる）----
HEATER_PIN = os.environ.get("HEATER_PIN", "BOARD16")        # ヒーターの信号を出すピン（16番ピン = GPIO23）
TARGET = float(os.environ.get("HEATER_TARGET", "25"))       # 設定温度[℃]。これ以上になったら切る
BAND = float(os.environ.get("HEATER_BAND", "1"))            # 幅[℃]。設定温度 − 幅 より低くなったら入れる
MAX_TEMP = float(os.environ.get("HEATER_MAX", "40"))        # 上限[℃]。これ以上なら必ず切って警報
MAX_ON_MIN = float(os.environ.get("HEATER_MAX_ON_MIN", "30"))   # 入りっぱなしの上限[分]
REST_MIN = float(os.environ.get("HEATER_REST_MIN", "10"))   # 入りっぱなしの上限を超えたら、休ませる時間[分]
NOW_PATH = os.environ.get("NOW_PATH", "/dev/shm/temp-monitor/now.json")     # sht31_logger.py が書く今の温度
SHT31_ADDR = os.environ.get("HEATER_SHT31_ADDR", "")       # 設定したら SHT31 を直接読む（Grove の SHT31 は 0x44）
STALE_SEC = 30          # 温度がこの秒数より古ければ「読めない」とみなす
INTERVAL = 5            # 確かめる間隔[秒]
LOG_DIR = os.path.join(os.environ.get("LOG_DIR", "/home/iot-user/templog"), "heater")  # 1分ごとの記録
STATE_PATH = "/dev/shm/temp-monitor/heater.json"           # 今の状態（サイト用）


def crc8(data):
    # SHT31 のデータが壊れていないか確かめる計算（初期値0xFF、多項式0x31）
    crc = 0xFF
    for b in data:
        crc ^= b
        for _ in range(8):
            crc = ((crc << 1) ^ 0x31) & 0xFF if crc & 0x80 else (crc << 1) & 0xFF
    return crc


def read_sht31():
    """SHT31 を直接読んで、温度[℃]を返す。読めないときは None"""
    from smbus2 import SMBus, i2c_msg
    addr = int(SHT31_ADDR, 0)
    for _ in range(3):              # 失敗したら3回までやり直す
        try:
            with SMBus(1) as bus:
                bus.write_i2c_block_data(addr, 0x24, [0x00])   # 高精度で1回測る
                time.sleep(0.02)
                msg = i2c_msg.read(addr, 6)
                bus.i2c_rdwr(msg)
            d = list(msg)
            if crc8(d[0:2]) == d[2]:
                return -45 + 175 * (d[0] << 8 | d[1]) / 65535
        except OSError:
            pass
        time.sleep(0.2)
    return None


def read_temp(now):
    """今の温度[℃]を返す。読めない・古いときは None"""
    if SHT31_ADDR:
        return read_sht31()
    try:
        with open(NOW_PATH, encoding="utf-8") as f:
            n = json.load(f)
        ts = datetime.fromisoformat(n["iso"])
        t = float(n["temp"])
    except (OSError, ValueError, KeyError, TypeError):
        return None
    if (now.astimezone() - ts).total_seconds() > STALE_SEC:
        return None
    return t


def decide(temp, is_on, on_since, rest_until, now_sec):
    """ヒーターを入れるか切るかを決める。返す値: (入れるなら True, 理由)
    temp: 今の温度（読めなければ None）、is_on: 今入っているか、on_since: 入れた時刻（秒）、
    rest_until: この時刻（秒）までは休ませる、now_sec: 今の時刻（秒）"""
    if temp is None:
        return False, "温度が読めない"
    if temp >= MAX_TEMP:
        return False, "上限の温度を超えた"
    if now_sec < rest_until:
        return False, "休ませ中"
    if is_on and now_sec - on_since >= MAX_ON_MIN * 60:
        return False, "入りっぱなしの上限を超えた"
    if temp >= TARGET:
        return False, "設定温度に届いた"
    if temp < TARGET - BAND:
        return True, "設定温度より低い"
    return is_on, "そのまま"     # 幅の中は、今の状態のまま


def write_state(now, temp, on, reason):
    """今の状態を heater.json に書く（サイト用。置き換えで更新する）"""
    os.makedirs(os.path.dirname(STATE_PATH), exist_ok=True)
    with open(STATE_PATH + ".tmp", "w", encoding="utf-8") as f:
        json.dump({"iso": now.astimezone().isoformat(timespec="seconds"), "on": on, "reason": reason,
                   "temp": temp, "target": TARGET, "band": BAND, "max": MAX_TEMP}, f, ensure_ascii=False)
    os.replace(STATE_PATH + ".tmp", STATE_PATH)


def append_csv(now, temp, on, reason):
    # 1分ごとに記録する（例: /home/iot-user/templog/heater/2026-12-17.csv）
    os.makedirs(LOG_DIR, exist_ok=True)
    path = os.path.join(LOG_DIR, now.strftime("%Y-%m-%d") + ".csv")
    new = not os.path.exists(path)
    with open(path, "a", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        if new:
            w.writerow(["日時", "温度(℃)", "ヒーター", "理由"])
        w.writerow([now.strftime("%Y-%m-%d %H:%M:%S"), "" if temp is None else f"{temp:.1f}",
                    "ON" if on else "OFF", reason])


def notify(subject, body):
    """警報メールを送る（送れなくても止まらない。メールを止める設定のときは送らない）"""
    try:
        import alarm_settings
        if alarm_settings.mail_paused(alarm_settings.load()):
            return
        alert_mail.send(subject, body)
    except Exception as e:
        print(f"メールを送れませんでした: {alert_mail.mask(e)}", flush=True)


def test(seconds):
    """配線の確認: ヒーターを seconds 秒だけ入れて、切る"""
    heater = DigitalOutputDevice(HEATER_PIN, initial_value=False)
    try:
        print(f"ヒーターを {seconds} 秒だけ入れます（{HEATER_PIN}）。目を離さないでください", flush=True)
        heater.on()
        time.sleep(seconds)
    finally:
        heater.off()        # 何があっても必ず切る
        heater.close()
    print("切りました", flush=True)


def main():
    if len(sys.argv) >= 3 and sys.argv[1] == "--test":
        test(min(float(sys.argv[2]), 60))   # 確認は60秒まで
        return
    heater = DigitalOutputDevice(HEATER_PIN, initial_value=False)   # 最初は必ず OFF
    src = f"SHT31 {SHT31_ADDR} を直接読む" if SHT31_ADDR else "now.json を読む"
    print(f"ヒーター制御を始めました（設定 {TARGET}℃・幅 {BAND}℃・上限 {MAX_TEMP}℃・{HEATER_PIN}・{src}）", flush=True)
    on_since = rest_until = 0.0
    last_reason = None
    alarmed = False             # 上限の警報を送ったか（1回だけ送る）
    last_min = None
    try:
        while True:
            now = datetime.now()
            now_sec = time.time()
            temp = read_temp(now)
            on, reason = decide(temp, heater.value == 1, on_since, rest_until, now_sec)
            if reason == "入りっぱなしの上限を超えた":
                rest_until = now_sec + REST_MIN * 60
                notify("【ヒーター】入りっぱなしの上限を超えたので止めました",
                       f"{MAX_ON_MIN:g}分間入れても設定温度（{TARGET}℃）に届きませんでした。"
                       f"{REST_MIN:g}分休ませます。ヒーター・配線・温度センサーを確認してください。\n今の温度: {temp}℃")
            if reason == "上限の温度を超えた" and not alarmed:
                alarmed = True
                notify("【ヒーター】上限の温度を超えたので止めました",
                       f"温度が上限（{MAX_TEMP}℃）以上になったので、ヒーターを止めました。\n今の温度: {temp}℃")
            elif temp is not None and temp < MAX_TEMP - 5:
                alarmed = False         # 5℃下がったら、また警報を送れるようにする
            if on and heater.value != 1:
                heater.on()
                on_since = now_sec
            elif not on and heater.value == 1:
                heater.off()
            if reason != last_reason and reason != "そのまま":
                print(f"{now:%H:%M:%S}  {'ON ' if on else 'OFF'}  {reason}（温度 {temp}℃）", flush=True)
                last_reason = reason
            write_state(now, temp, on, reason)
            if now.minute != last_min:
                append_csv(now, temp, on, reason)
                last_min = now.minute
            time.sleep(INTERVAL)
    finally:
        heater.off()            # 止まるときは必ず切る
        heater.close()


# このファイルを直接実行したときの入口
if __name__ == "__main__":
    main()

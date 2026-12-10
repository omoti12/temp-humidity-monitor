#!/usr/bin/env python3
"""Wi-Fi の切り替え役: つないでいる Wi-Fi の電波が弱くなったら、登録してある別の強い Wi-Fi につなぎ直す。"""
# ============================================================
# このプログラムの役割
#   1分ごとに、まわりの Wi-Fi の電波の強さ（0〜100）を調べる。
#   今つないでいる Wi-Fi が弱く（WEAK 未満）、切り替え先の候補に、それより MARGIN 以上強い Wi-Fi があれば、
#   そちらにつなぎ直す。切り替えたあとは COOLDOWN_SEC のあいだ切り替えない（行ったり来たりしないため）
#   切り替え先の候補は、ラズパイに登録してある Wi-Fi のうち ROAM_CONNECTIONS に書いたものだけ
#   （NetworkManager は、つながっているあいだは電波が弱くても別の Wi-Fi に移らないので、このプログラムで移す）
#
# 動かし方
#   systemd（wifi-roam.service）が root として常に動かす（Wi-Fi のつなぎ直しに root の権限が要るため）
#   root で動くので、iot-user が書き換えられない /usr/local/sbin/temp-monitor-wifi-roam.py にコピーして動かす
#   （このファイルを直したら: sudo install -o root -g root -m 755 wifi_roam.py /usr/local/sbin/temp-monitor-wifi-roam.py）
#   ログを見る : journalctl -u wifi-roam -n 20（切り替えたときだけ書く）
# ============================================================
import os
import re
import subprocess
import time

CHECK_SEC = 60          # 調べる間隔（秒）
WEAK = 50               # 今の Wi-Fi の強さがこれ未満なら「弱い」（0〜100）
MARGIN = 15             # 切り替え先が、今よりこれ以上強いときだけ切り替える
COOLDOWN_SEC = 300      # 切り替えたあと、この秒数は切り替えない
# 切り替え先の候補（ラズパイに登録してある Wi-Fi の登録名。カンマ区切り。systemd の Environment= で変えられる）
ROAM_CONNECTIONS = [c.strip() for c in
                    os.environ.get("ROAM_CONNECTIONS", "New-air-tech-air,2F_WiFi_5GHz").split(",") if c.strip()]


def nmcli(*args, timeout=30):
    """nmcli を実行して、出力の文字を返す（失敗したら None）"""
    try:
        r = subprocess.run(["nmcli", *args], capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return r.stdout if r.returncode == 0 else None


def parse_scan(text):
    """「nmcli -t -f IN-USE,SSID,SIGNAL device wifi list」の出力を読む。
    返す値: (今つないでいる (SSID, 強さ) または None, {SSID: いちばん強い電波の強さ})"""
    current, best = None, {}
    for line in text.splitlines():
        # 区切りは「:」。SSID の中の「:」は「\:」になっているので、それでは区切らない
        parts = re.split(r"(?<!\\):", line)
        if len(parts) != 3 or not parts[2].isdigit():
            continue
        in_use, ssid, signal = parts[0] == "*", parts[1].replace("\\:", ":"), int(parts[2])
        if not ssid:
            continue
        best[ssid] = max(best.get(ssid, 0), signal)     # 同じ名前の親機が複数あれば、いちばん強いもの
        if in_use:
            current = (ssid, signal)
    return current, best


def choose(current, best, candidates):
    """切り替えるならその SSID、切り替えないなら None を返す。
    current: 今の (SSID, 強さ)、best: {SSID: 強さ}、candidates: 切り替え先にしてよい SSID の集まり"""
    if not current or current[1] >= WEAK:
        return None     # つながっていない（NetworkManager に任せる）か、まだ十分強い
    others = [(sig, ssid) for ssid, sig in best.items() if ssid in candidates and ssid != current[0]]
    if not others:
        return None
    sig, ssid = max(others)
    return ssid if sig >= current[1] + MARGIN else None


def connection_ssids():
    """切り替え先の候補の {SSID: 登録名}。登録名と SSID が違っていてもよいように、登録から SSID を読む"""
    out = {}
    for name in ROAM_CONNECTIONS:
        ssid = (nmcli("-g", "802-11-wireless.ssid", "connection", "show", name) or "").strip()
        if ssid:
            out[ssid] = name
    return out


def main():
    print(f"Wi-Fi の切り替え役を始めました（候補: {', '.join(ROAM_CONNECTIONS)}、{WEAK}未満で切り替え）", flush=True)
    last_switch = 0.0
    while True:
        time.sleep(CHECK_SEC)
        if time.time() - last_switch < COOLDOWN_SEC:
            continue
        scan = nmcli("-t", "-f", "IN-USE,SSID,SIGNAL", "device", "wifi", "list", "--rescan", "auto")
        if scan is None:
            continue
        current, best = parse_scan(scan)
        ssids = connection_ssids()
        target = choose(current, best, set(ssids))
        if not target:
            continue
        print(f"{current[0]} の電波が弱い（{current[1]}）ので、{target}（{best[target]}）に切り替えます", flush=True)
        last_switch = time.time()
        if nmcli("connection", "up", ssids[target], timeout=90) is None:
            # 切り替えに失敗したら、NetworkManager が元の Wi-Fi などに自動でつなぎ直す
            print(f"{target} に切り替えられませんでした", flush=True)


# このファイルを直接実行したときの入口
if __name__ == "__main__":
    main()

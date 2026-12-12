#!/bin/bash
# 需要登入或收割 cookie 時才啟動伺服器瀏覽器（平常不跑，省 ~9% CPU 與 ~700MB 記憶體）。
# 用法: bash tools/browser_on.sh [起始網址]
set -u
URL="${1:-https://www.xiaohongshu.com/explore}"

sudo -n systemctl start xhs-browser.service || { echo "啟動失敗"; exit 1; }

for _ in $(seq 1 30); do
    curl -sf --max-time 2 http://127.0.0.1:9222/json/version >/dev/null 2>&1 && break
    sleep 1
done

curl -s -X PUT "http://127.0.0.1:9222/json/new?${URL}" >/dev/null 2>&1

IP="$(curl -s --max-time 5 https://api.ipify.org 2>/dev/null || echo 101.35.47.249)"
echo "瀏覽器已啟動（登入後 cookie 會由 harvest 服務自動寫回）"
echo "noVNC: http://${IP}:8080/vnc/vnc.html?autoconnect=1&resize=scale&password=xhs8888"

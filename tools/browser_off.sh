#!/bin/bash
# 用完就關掉瀏覽器，把 CPU 與記憶體還給錄製/轉碼。
set -u
sudo -n systemctl stop xhs-browser.service && echo "瀏覽器已停止"

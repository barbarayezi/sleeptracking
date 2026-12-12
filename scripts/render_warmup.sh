#!/bin/bash
# 给 Render 上的 sleep-tracker 保温。
#
# 为什么：Render 免费实例闲置 15 分钟后会睡，被叫醒要等半分钟左右，
# 前端看起来就是「转很久 / 加载失败」。每 10 分钟敲一次让它醒着。
#
# 只在北京时间 07:00–24:00 之间 ping：免费额度是每月 750 实例小时，
# 全天候保温约 730h 几乎吃满，按作息保温约 510h，留出余量。
#
# 手动跑：bash scripts/render_warmup.sh
# 看日志：tail -5 ~/Library/Logs/sleeptracking-render-warmup.log
#
# ⚠️ 部署位：launchd 起的 bash 读不了 ~/Documents（macOS TCC 保护），
# 所以定时任务跑的是安装副本，不是仓库里这一份：
#   cp scripts/render_warmup.sh ~/Library/Application\ Support/sleeptracking/
#   launchctl kickstart -k gui/$(id -u)/com.sleeptracking.render-warmup
# 改了这里记得重新 cp 一次。

set -u

URL="https://sleeptracking.onrender.com/"
LOG="$HOME/Library/Logs/sleeptracking-render-warmup.log"
HOUR=$(date +%H)
HOUR=$((10#$HOUR))

# 作息窗口之外直接退出（launchd 每 10 分钟仍会唤醒一次，代价可忽略）
if [ "$HOUR" -lt 7 ]; then
    exit 0
fi

# 日志超过 200KB 就截断，避免长期跑成大文件
if [ -f "$LOG" ] && [ "$(stat -f%z "$LOG")" -gt 204800 ]; then
    tail -200 "$LOG" > "$LOG.tmp" && mv "$LOG.tmp" "$LOG"
fi

CODE=$(curl -s -o /dev/null -w '%{http_code}' --max-time 25 \
    -H 'Cache-Control: no-cache' \
    -H 'User-Agent: sleep-tracker-warmup/1.0' \
    "$URL" 2>/dev/null)

if [ "$CODE" = "200" ]; then
    echo "$(date '+%Y-%m-%d %H:%M:%S') ok 200" >> "$LOG"
else
    echo "$(date '+%Y-%m-%d %H:%M:%S') warn http=${CODE:-none}" >> "$LOG"
fi

exit 0

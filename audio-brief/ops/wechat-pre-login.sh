#!/bin/bash
# 23:30 预热微信登录：只负责**把登录界面推到"可以确认"的那一步**，确认本身仍然要人来做
# （扫码或手机点一下）。23:40 的日报任务靠这一步保证微信处于主界面，否则它会按登录闸门跳过。
#
# 为什么单独一条：日报脚本一旦发现没登录就直接 exit，不生成任何东西；把"推到可确认"提前 10 分钟，
# 人就有时间看手机，而不是等日报跑完才发现今天什么都没有。
#
# 只依赖 Linux + X11（xdotool 判窗口/点击、ImageMagick 截图）。
# 需要改的：WECHAT_BIN、DISPLAY；想收提醒就把 NOTIFY 指到你的发信脚本。
set -uo pipefail
export PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
export DISPLAY="${DISPLAY:-:1}"
export XAUTHORITY="${XAUTHORITY:-$HOME/.Xauthority}"
WECHAT_BIN="${WECHAT_BIN:-/opt/wechat/wechat}"

LOG=$HOME/.weflow-cli/wechat-pre-login.log
NOTIFY="python3 $HOME/.local/bin/daily-notify.py"

log() { echo "[$(date '+%F %T')] $*"; }
exec >>"$LOG" 2>&1
log "================ start ================"

# 判据与日报脚本一致：主界面约 574x499，登录页/等待手机确认都是 280x380。
# 只比尺寸不截图：这条要在 cron 里跑，越简单越不会误判。
main_state() {
  local w
  w=$(xdotool search --onlyvisible --name '^微信$' 2>/dev/null | head -1)
  [ -z "$w" ] && { echo none; return; }
  eval "$(xdotool getwindowgeometry --shell "$w" 2>/dev/null)" || { echo none; return; }
  if [ "${WIDTH:-0}" -gt 400 ]; then echo main; else echo login; fi
}

state=$(main_state)
if [ "$state" = "none" ]; then
  log "没有微信窗口，尝试拉起客户端"
  nohup "$WECHAT_BIN" >/tmp/wechat.log 2>&1 &
  sleep 15
  state=$(main_state)
fi

if [ "$state" = "main" ]; then
  log "已经是主界面，无需操作"
  exit 0
fi

# 登录页通常是「提示：当前账号在别的设备上登录，此客户端已退出」+「我知道了」+「进入微信」。
# 按钮位置按窗口比例算，不写死屏幕坐标（换了分辨率也不会点歪）：
#   「我知道了」约在窗口高度 66% 处，「进入微信」约 78% 处，都在水平中线上。
read -r X Y W H < <(xdotool getwindowgeometry --shell "$(xdotool search --onlyvisible --name '^微信$' | head -1)" \
  | awk -F= '/^X=/{x=$2}/^Y=/{y=$2}/^WIDTH=/{w=$2}/^HEIGHT=/{h=$2}END{print x, y, w, h}')
CX=$(( X + W / 2 ))
Y_OK=$(( Y + H * 66 / 100 ))
Y_ENTER=$(( Y + H * 78 / 100 ))
log "登录页 ${W}x${H} @ ${X},${Y} → 点 (${CX},${Y_OK}) 关闭提示，再点 (${CX},${Y_ENTER}) 进入微信"
xdotool mousemove "$CX" "$Y_OK" click 1
sleep 2
xdotool mousemove "$CX" "$Y_ENTER" click 1

for i in $(seq 1 30); do
  sleep 3
  state=$(main_state)
  if [ "$state" = "main" ]; then
    log "已进入主界面（第 $i 次轮询，约 $((i * 3)) 秒）"
    exit 0
  fi
done

import -window root /tmp/wechat-need-confirm.png 2>/dev/null || true
log "90 秒内仍未进入主界面：多半是在等手机上确认"
$NOTIFY "微信需要手机确认" "23:30 已经点了登录，但 90 秒内没进主界面。
请在手机上打开微信确认登录；确认后 23:40 的日报才会跑。
（服务器截图 /tmp/wechat-need-confirm.png）" || true
exit 6

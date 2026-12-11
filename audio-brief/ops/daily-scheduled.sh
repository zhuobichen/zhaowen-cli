#!/bin/bash
# 每天 23:40 的一条链：体检 → 日报 → 发信 → 跑步简报 → 发简报。
#
#   1) 微信客户端在不在（有窗口才算在：只有 crashpad 进程是"假活"）
#   2) 登录态闸门：窗口不是主界面就不生成（主界面约 574x499，登录页 280x380）
#   3) 库有没有在更新（最新消息距今 > 3 小时就告警并退出）
#   4) 补跑昨天（只更新产物、不发邮件）→ 跑当天日报并发邮件
#   5) 当天的跑步简报（audio-brief）→ 发简报邮件；当天 AI 篇数 < 8 就不做
#
# 只依赖 Linux + X11（用 xdotool 判窗口、import 截图）；Windows 上不适用。
# 需要改的：WECHAT_BIN（微信可执行文件）、DISPLAY、$HOME/.local/bin/daily-notify.py（发信通知脚本）。
#
# 为什么跑"昨天"：公众号发到 24:00 才停，23:40 跑当天永远缺最后一批；跑昨天是完整的。
# 为什么先体检：库不更新时跑日报只会得到空/旧数据，还白占 15 分钟，所以要先把"为什么跑不了"说清楚，
# 并**尝试**把微信拉起来（登录那一步只能人来做：扫码或手机确认，脚本只负责让二维码出现并写信通知）。
#
# 用法：daily-scheduled.sh [--check-only]
# 日志：~/.weflow-cli/daily-scheduled.log
set -uo pipefail
export PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
export PYTHONPATH=$HOME/.local/lib/python3.12/site-packages:${PYTHONPATH:-}
# AI 并发总预算默认 240 秒。2026-12-11 实测：1034 篇 ÷ 10 并发 × 约 2.5 秒 ≈ 260 秒，
# 于是从第 634 篇起全部超预算 → 返回 None → 39% 降级 → 熔断中止，整晚没有日报。
# 调到 900 秒：正常仍只跑 260 秒左右，只是不再把剩下的篇目当失败。
export WEFLOW_AI_BATCH_BUDGET_S="${WEFLOW_AI_BATCH_BUDGET_S:-900}"
export DISPLAY="${DISPLAY:-:1}"
export XAUTHORITY="${XAUTHORITY:-$HOME/.Xauthority}"

LOG=$HOME/.weflow-cli/daily-scheduled.log
NOTIFY="python3 $HOME/.local/bin/daily-notify.py"
CHECK_ONLY=0
[ "${1:-}" = "--check-only" ] && CHECK_ONLY=1

log() { echo "[$(date '+%F %T')] $*"; }
exec >>"$LOG" 2>&1

log "================ start (check_only=$CHECK_ONLY) ================"

# ---- 1) 微信客户端在不在（有窗口才算在：只有 crashpad 进程是"假活"） ----
window=$(xdotool search --onlyvisible --name '^微信$' 2>/dev/null | head -1)
if [ -z "$window" ]; then
  log "微信没有窗口，尝试拉起客户端"
  nohup ${WECHAT_BIN:-/opt/wechat/wechat} >/tmp/wechat.log 2>&1 &
  sleep 15
  $HOME/.local/bin/wechat-autologin >/dev/null 2>&1 || true
  sleep 3
  window=$(xdotool search --onlyvisible --name '^微信$' 2>/dev/null | head -1)
  if [ -z "$window" ]; then
    log "拉起失败：仍然没有窗口"
    $NOTIFY "微信没在跑，日报没跑" \
      "23:40 的日报任务发现微信客户端没有任何窗口（进程也起不来），所以这次没有生成也没发邮件。需要你上服务器看一眼。"
    exit 2
  fi
  log "客户端已拉起，窗口=$window"
fi

# ---- 1.5) 登录态闸门：没登录就不生成（2026-12-07 要求） ----
# 判据用窗口尺寸：主界面约 574x499，登录页/等待手机确认都是 280x380。
# 只比尺寸不截图：这条要在 cron 里跑，越简单越不会误判。
wechat_login_state() {
  local w geo W H
  w=$(xdotool search --onlyvisible --name '^微信$' 2>/dev/null | head -1)
  [ -z "$w" ] && { echo none; return; }
  geo=$(xdotool getwindowgeometry --shell "$w" 2>/dev/null) || { echo none; return; }
  eval "$geo"
  W=${WIDTH:-0}; H=${HEIGHT:-0}
  if [ "$W" -le 340 ] && [ "$H" -le 440 ]; then echo login_page; else echo main; fi
}

login_state=$(wechat_login_state)
if [ "$login_state" != "main" ]; then
  log "登录态检查：窗口不是主界面（state=$login_state）→ 尝试自动登录"
  $HOME/.local/bin/wechat-autologin >/dev/null 2>&1 || true
  sleep 8
  login_state=$(wechat_login_state)
  if [ "$login_state" != "main" ]; then
    log "登录态检查：仍未登录（state=$login_state）→ 按规则不生成日报"
    import -window root /tmp/wechat-login-needed.png 2>/dev/null || true
    $NOTIFY "微信没登录，日报没有生成" \
      "23:40 的日报任务发现微信未登录（窗口停在登录页或等待手机确认），按规则**不生成**日报。

请上服务器（或 VNC）完成登录；如果是「需在手机上完成登录」，在手机微信里点确认即可。
登录后手动补跑：weflow-cli daily --email --yes"
    exit 6
  fi
  log "登录态检查：自动登录成功"
fi
log "登录态检查：已登录（主界面）"

# ---- 2) 库有没有在更新（最新一条消息的时间） ----
fresh=$(weflow-cli sessions --json 2>/dev/null | python3 -c '
import json, sys, time
try:
    d = json.load(sys.stdin)
except Exception:
    print("PARSE_FAIL"); raise SystemExit
rows = d.get("sessions") or []
if not rows:
    print("EMPTY"); raise SystemExit
newest = max(int(r.get("lastTimestamp") or 0) for r in rows)
age_h = (time.time() - newest) / 3600.0
print("AGE=%.1f" % age_h)
')
log "库新鲜度: $fresh"

case "$fresh" in
  PARSE_FAIL|EMPTY|"")
    log "读不到会话数据"
    $NOTIFY "微信库读不到，日报没跑" "23:40 的任务读不到微信会话（可能库在重建/掉线）。这次没有生成日报。"
    exit 3
    ;;
esac

age_h=$(echo "$fresh" | sed -n 's/^AGE=//p')

# **判据改成"库覆盖到今天了吗"，而不是"几小时没更新"**（2026-11-25 实测教训）。
#
# 原来的闸是 `age > 12`。而今天（11-24）库停在 14:12，23:40 时只"旧"了 9.5 小时——
# **闸没响**，日报照跑，结果只拿到 253 篇（正常那天 493 篇），邮件也发了。
# 用户看到的是"今天的日报好少"，而不是"它没跑完"。
#
# 12 小时能容忍"安静的半天"，但对**日报**这个用途来说，"半天"本身就是缺陷：
# 日报要覆盖整天，库必须至少更新到当天较晚的时刻。
#
# 新判据：算库里最新消息**是哪一天的**。只要不是今天（23:40 时），就认为可能掉线——
# 于是去提醒、去尝试拉起，而不是拿半天数据出一份看起来正常的日报。
# 同时保留 age_h 作为日志信息（它仍然有用）。
stale=$(python3 - <<PYCHECK
import time
age = float("$age_h")
# 用"最新消息距今是否超过 3 小时"作主判据：23:40 时，如果库最后一条是 20:40 之前的，
# 那后面近半天的公众号推送都缺了，这样的日报不该发出去冒充"今天的"。
print(1 if age > 3 else 0)
PYCHECK
)
if [ "$stale" = "1" ]; then
  log "库已 $age_h 小时没更新，尝试重新登录（会让二维码窗口出现）"
  # 客户端可能处于"已退出登录"：杀进程重开，让登录页出现；登录本身要人来扫
  pkill -f "^${WECHAT_BIN:-/opt/wechat/wechat}" 2>/dev/null
  sleep 3
  nohup ${WECHAT_BIN:-/opt/wechat/wechat} >/tmp/wechat.log 2>&1 &
  sleep 15
  $HOME/.local/bin/wechat-autologin >/dev/null 2>&1 || true
  $NOTIFY "微信可能掉线了（库 ${age_h} 小时没更新）" \
    "23:40 的日报任务发现微信库已经 ${age_h} 小时没有新消息，已尝试重新拉起客户端。若需要扫码/手机确认，请上服务器（或 VNC）完成登录；确认后可在服务器执行：weflow-cli daily --email --yes"
  if [ "$CHECK_ONLY" = "1" ]; then exit 4; fi
  log "已发告警、跳过本次日报"
  exit 4
fi

if [ "$CHECK_ONLY" = "1" ]; then
  log "check-only：体检通过（微信在、库 ${age_h} 小时内有更新），不跑日报"
  exit 0
fi

# ---- 3) 跑昨天的日报并发邮件 ----
# 跑**当天**（用户明确要求：23:40 跑的就是今天这一天）。
# 代价是最后 20 分钟发的文章会漏——所以先补跑一次"昨天"，把那一批捡回来。
# 补跑是幂等的：同一天重复跑会覆盖当天的产物，不会堆垃圾。
YDAY=$(date -d 'yesterday' +%F)
log "先补跑昨天（$YDAY），只更新产物、不发邮件"
# **不发邮件**：补跑只更新本地产物。每晚收两封（昨天+今天）会吵，
# 而昨天的邮件你昨晚已经收过了；真要重发手动跑一次即可。
if weflow-cli daily --date "$YDAY" --yes --json >/tmp/daily-catchup.out 2>&1; then
  log "补跑完成：$(grep -o '\"date\": \"[0-9-]*\"' /tmp/daily-catchup.out | tail -1)"
else
  log "补跑失败（不影响今天）：$(tail -c 200 /tmp/daily-catchup.out | tr '\n' ' ')"
fi

TODAY=$(date +%F)
log "开始跑当天日报：daily --date $TODAY --email"
if weflow-cli daily --date "$TODAY" --email --yes --json >/tmp/daily-run.out 2>&1; then
  log "日报完成：$(tail -c 300 /tmp/daily-run.out | tr '\n' ' ')"
else
  log "日报失败：$(tail -c 400 /tmp/daily-run.out | tr '\n' ' ')"
  $NOTIFY "日报生成失败" "23:40 的任务跑了日报但失败了，最后输出：
$(tail -c 600 /tmp/daily-run.out)"
  exit 5
fi

# ---- 4) 当天的跑步简报：跟着日报走，日报成了才做 ----
# 为什么要挂在这里（2026-12-11 用户明确要求）：简报的原料就是当天的 AI 全文，
# 日报刚落地时它们最新最全；单独定时跑会跟日报抢微信库、还可能拿着半天的材料去做稿。
# 只在"今天"这一趟做；上面那趟补跑昨天不发邮件，也不出简报。
BRIEF_DIR="$HOME/.weflow-cli/output/podcast/$TODAY"
AI_COUNT=$(python3 - "$TODAY" <<'PYAI'
import json, os, sys
date = sys.argv[1]
p = os.path.expanduser(f'~/.weflow-cli/output/biz-daily/{date}/.articles.json')
try:
    rows = json.load(open(p, encoding='utf-8')).get('articles') or []
    print(sum(1 for a in rows if a.get('topic') == 'AI'))
except Exception:
    print(0)
PYAI
)
log "简报：当天 AI 篇数 = $AI_COUNT"
# 少于 8 篇就不做：做出来是五六分钟的东西，发过去也没法听，不如明说今天没有。
if [ "$AI_COUNT" -lt 8 ]; then
  log "简报跳过：AI 篇数不足（$AI_COUNT < 8）"
  $NOTIFY "今天没有跑步简报" "AI 篇数只有 $AI_COUNT 篇（少于 8），做出来不够听，今天不出简报。"
else
  log "简报开始：ai_podcast.py --date $TODAY（保底 30 分钟）"
  if python3 "$HOME/.local/bin/audio_brief.py" --date "$TODAY" \
       --minutes 33 --min-minutes 30 --max-minutes 38 --jev-min 1.6 \
       --picks-lo 10 --picks-hi 13 --jev-samples 1 --jev-top 5 --no-ledger --out-dir "$BRIEF_DIR" >>"$LOG" 2>&1; then
    log "简报生成完成：$(ls -la "$BRIEF_DIR"/ai-podcast-"$TODAY".mp3 2>/dev/null | awk '{print $5" bytes"}')"
    if python3 "$HOME/.local/bin/send_mail.py" --date "$TODAY" --dir "$BRIEF_DIR" >>"$LOG" 2>&1; then
      log "简报已发到邮箱"
    else
      log "简报已生成，但发邮件失败"
      $NOTIFY "简报做出来了，但邮件没发出去" "mp3 在服务器 $BRIEF_DIR，发信失败，看日志尾部就知道原因。"
    fi
  else
    log "简报生成失败（日报本身是好的）"
    $NOTIFY "今天的跑步简报没做出来" "日报正常，但简报那一步失败了。日志：~/.weflow-cli/daily-scheduled.log"
  fi
fi

log "================ done ================"

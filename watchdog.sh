#!/bin/bash
# Treasure Camel 看板 · 停更看门狗
#
# 🔴 存在的全部理由：camel 的跑批**失败时会报成功**。
#    抓数那步是 continue-on-error，失败后 guard 判「没有 data.json → 保留上一版页面」，
#    整条 run 照样标 success，workflow 里那句 ::warning:: 只是日志黄字没人看。
#    2026-12-02 停更 31 小时、2026-12-09 停更 6 天 28 班，两次都是「Actions 全绿」，
#    都靠人偶然问起才发现。⇒ **判停更绝不能看绿勾，只能看线上页面。**
#
# 查的是**线上页面**不是 Actions、也不是本地文件：这样连 push 失败、
# Cloudflare 没部署也一并能发现（用户看到的仍是旧数字）。
#
# 🛑 这个脚本必须独立于跑批存活：跑批在 GitHub Actions，告警在这台常开 iMac 的
#    launchd 上。写进跑批里的告警，在跑批自己没跑起来时一行都不会执行。
#
# 部署：~/DataGripProjects/camel-watchdog/ 下的副本才是实际在跑的那份，
#       由 launchd 每 2 小时触发（com.camel.dashboard.watchdog）。
#       改完这里要同步过去：
#         scp watchdog.sh mozat@172.28.4.128:~/DataGripProjects/camel-watchdog/
# 手动跑：bash watchdog.sh
set -uo pipefail
cd "$(dirname "$0")"
export PATH="/usr/bin:/bin:/usr/sbin:/sbin:$PATH"
export LANG=en_US.UTF-8 LC_ALL=en_US.UTF-8     # 缺 LANG 会让 py3.9 读中文长行报错
PY=/usr/bin/python3

mkdir -p logs
LOG="logs/watchdog.log"

# 告警发到哪个飞书群：同目录下的 alert_webhook（一行一个 URL）。
# 🛑 这是凭据，chmod 600、**绝不提交**（.gitignore 已挡）：谁拿到都能往那个群发消息。
# 没有这个文件就回退到 notify.py 的默认查找（~/.dashboard_alert_webhook，
# 与 City Hop / CityPLX / SoulMap / Invader 共用的那条）。
# ❗用文件而不是 launchd 的环境变量，是为了让**手动跑和定时跑发去同一个群**。
[ -f alert_webhook ] && export CAMEL_ALERT_WEBHOOK="$(head -1 alert_webhook)"
log(){ echo "$(date '+%F %T') $*" >> "$LOG"; }

BOARD="https://camel-dashboard-site.pages.dev/"
URL="${BOARD}?nc=$(date +%s)"
MAX_H=14          # 一天 5 班（UTC 23:30/02:30/06:30/10:30/14:30），实测最大间隔约 6.5h，
                  # 加上 Actions 排队延迟和 ~25 分钟跑批时长，14h 还没更新就是真停更
MAX_LAG_D=3       # 窗口末日允许比「沙特昨天」落后几天（后台回补 + 跑批失败各占一点）
THROTTLE_H=6      # 同一个故障最多 6 小时叫一次，别刷屏

# 页面里两个信号：
#   抓取于 2026-12-09 03:24              ← 跑批时刻（CI 跑在 UTC，所以按 UTC 解）
#   窗口 2026-09-12 ~ 2026-12-08         ← 数据末日，抓到了但数据不新也要发现
# 🛑 兜底一律返回 -1（不是 0 也不是 9999）：网络不通 ≠ 看板停更，不该为此报警。
READ=$(curl -s --max-time 45 "$URL" | "$PY" -c "
import re, sys, datetime
try:
    h = sys.stdin.read()
    m = re.search(r'抓取于\s*(\d{4}-\d{2}-\d{2} \d{2}:\d{2})', h)
    w = re.search(r'窗口\s*\d{4}-\d{2}-\d{2}\s*~\s*(\d{4}-\d{2}-\d{2})', h)
    if not m:
        print(-1, '-', '-')
    else:
        t = datetime.datetime.strptime(m.group(1), '%Y-%m-%d %H:%M').replace(
            tzinfo=datetime.timezone.utc)
        age = int((datetime.datetime.now(datetime.timezone.utc) - t).total_seconds() // 3600)
        if w:
            # 沙特昨天 = UTC+3 的今天减一天
            riy = datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(hours=3)
            lag = (riy.date() - datetime.timedelta(days=1)
                   - datetime.date.fromisoformat(w.group(1))).days
        else:
            lag = -1
        print(max(age, 0), lag, m.group(1).replace(' ', 'T'))
except Exception:
    print(-1, '-', '-')
" 2>/dev/null | tail -1)
AGE=$(echo "$READ" | awk '{print $1}'); AGE=${AGE:--1}
LAG=$(echo "$READ" | awk '{print $2}'); LAG=${LAG:--1}
AT=$(echo  "$READ" | awk '{print $3}')

if [ "$AGE" -lt 0 ] 2>/dev/null || [ -z "$AGE" ]; then
  log "查不到线上页面的「抓取于」（网络？页面结构变了？）——不报警，下一轮再看"
  exit 0
fi

PROB=""
[ "$AGE" -gt "$MAX_H" ] && PROB="页面 ${AGE} 小时没更新（容差 ${MAX_H}h）"
if [ "$LAG" -ge 0 ] 2>/dev/null && [ "$LAG" -gt "$MAX_LAG_D" ]; then
  [ -n "$PROB" ] && PROB="${PROB}；"
  PROB="${PROB}数据末日比沙特昨天落后 ${LAG} 天（容差 ${MAX_LAG_D}d）"
fi

if [ -z "$PROB" ]; then
  log "正常：抓取于 ${AT}（${AGE}h 前），数据滞后 ${LAG} 天"
  rm -f logs/.alerted
  exit 0
fi

# ---- 确认异常，按节流发告警 ----
if [ -f logs/.alerted ] && [ $(( ($(date +%s) - $(stat -f %m logs/.alerted)) / 3600 )) -lt "$THROTTLE_H" ]; then
  log "🔴 ${PROB}，但 ${THROTTLE_H} 小时内已经叫过，这轮不重复"
  exit 0
fi

log "🔴 ${PROB}，发告警"
"$PY" notify.py --project Camel "看板停更：${PROB}" \
"线上 ${BOARD} 页脚写的是「抓取于 ${AT}」（UTC），已经 ${AGE} 小时没更新。

页面上的数字是旧的，别拿去汇报。

🛑 **不要看 GitHub Actions 的绿勾**：camel 抓数失败时整条 run 照样标 success，
两次停更（12-02 停 31 小时、12-09 停 6 天）都是全绿的。

排查顺序：
1. gh run list -R mozat-01/camel-dashboard-site -L 5   看最近几班的**时长**
   正常约 20~30 分钟；掉到 ~6 分钟就是抓数早退了
2. gh run view <id> --log | grep -aE '网关掐断|停机维护|排队|抓 .* 失败'
3. 503 有三种，**先看 body 再看耗时**，别只按快慢判：
   · 跑满约 15 秒、body 空 ⇒ 查询被网关掐断，后台没挂，查询太重
     **改 fetch.py 的 datechunks(days=) 往下切**（现在 7 天；12-02 是 30 天，
     一周后就超时了，这条线会随数据量自己往前压）
     **不要去加大退避时间**，等回来的是同一个必然超时的查询
   · 2~5 秒、body 是 JSON analytics_unavailable ⇒ 排队中的聚合报告没取到，
     继续轮询即可（is_queue_hiccup 已处理）。真正要查的是**窗口是不是又太长了**：
     12-11 实测 14 天能出、20 天以上永远 pending，脚本里已没有长窗口请求，
     新加聚合调用前先问这个指标能不能按天加
   · 亚秒级、body 是 HTML Game update 页 ⇒ 那才是真停机维护，等它起来就行
4. 看到 HTTP 400 ⇒ 撞上后端 90 天区间上限，同样是切小区间" >> "$LOG" 2>&1
touch logs/.alerted

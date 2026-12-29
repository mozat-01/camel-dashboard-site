#!/usr/bin/env python3
"""Treasure Camel 看板 · 抓数层
读 config.env → 拉后台 API + Redshift → 写 data.json
凭据只从 config.env 读取，不打印、不落盘到 data.json。
"""
import json, os, re, sys, time, urllib.request, urllib.error, urllib.parse, datetime as dt

HERE = os.path.dirname(os.path.abspath(__file__))
# 2026-11-17 起改用 server-game.letskix.com 的 app 41013（Kite 给的新地址）。
# ⚠️ 41013 与旧的 41011 是**同一个游戏、同一份数据**：同一个 7 天窗口
#    （11-10~11-16）两边都返回 活跃 361 / spin 288,032 / wagered 28,354,860,000。
#    换地址只是换入口，不改任何口径。
# ⚠️ 换地址**不解决长窗口 503**：两个入口都是同一套后端的同一个慢查询，
#    7 天 8~11 秒能过，30 天以上就 503（2026-11-17 实测两边各挂四次）。
# ⚠️ 历史：10-22~11-16 曾用 -test 域名的 41011，它不是测试服，与正式域同数据。
# ⚠️ Cookie 按域名隔离，换域名必须重新登录；app id 也要跟着换，
#    登录路径里的 41013 和 BASE 必须一致，否则拿到的 Cookie 对不上会 401。
HOST = os.environ.get("CAMEL_HOST") or "https://server-game.letskix.com"
APP = os.environ.get("CAMEL_APP") or "41013"
BASE = f"/app/{APP}/v1/admin/analytics"


# 停机维护时后台整站返回 503（页面标题 "Treasure Camel · Game update"），
# 所有路径都挡，包括登录接口。游戏更新是常态，定时跑一定会撞上，所以统一退避重试。
MAINTENANCE_WAITS = [30, 60, 120, 240, 480]   # 秒，累计约 15 分钟

# 2026-12-09：后端（或它前面的网关）有一条**约 15 秒的硬超时**，查询跑超了就被掐断，
# 对外同样返回 503，和停机维护长得一模一样。实测分界非常干净：
#   spins   1/3/7 天 → 200（1~4s）、10 天 → 200（7.8s）、15/20/30 天 → 503（全部正好 15.4s）
#   users   7 天 → 2.8s、10 天 → 3.3s、14 天 → 7.9s、20/30 天 → 503（15.3s）
# 同一段 30 天连试三次得到 503/503/200(13.3s)——压着线，所以表现为「时灵时不灵」。
# 这两种 503 要用完全不同的策略：
#   停机维护 → 整站挂了，只能长退避等它起来（MAINTENANCE_WAITS，约 15 分钟）
#   网关超时 → 后台活得好好的，等多久都没用，是这次查询太重；短间隔再碰几次运气，
#              真正的解法是把区间切小（见 datechunks）。
# 判别依据就是耗时：停机是 nginx 直接吐维护页（亚秒级），超时必然接近 15 秒。
SLOW_503_SECS = 12                      # 503 来得比这慢 = 网关超时，不是停机
TIMEOUT_WAITS = [5, 10, 20, 30, 60]     # 超时型 503 的快速重试，累计约 2 分钟
WAKE_POLL = 5                           # 后台冷启动（status=waking）时的轮询间隔
# 等 waking 的总预算（秒）。单次请求本来 1~2s 就回，但**跑批时后台会被我们自己压垮**，
# 一次跑批约 280 个聚合请求，后台排队跟不上就持续吐 waking。CI 有 90 分钟上限不能等太久，
# 本地重跑可以用 CAMEL_WAKE_BUDGET 调大。根治办法是少发请求（缓存历史日），见 README。
WAKE_BUDGET = int(os.environ.get("CAMEL_WAKE_BUDGET") or 300)
NET_WAITS = [5, 10, 20, 30, 60, 60, 60]  # 网络层错误的重试间隔，累计约 4 分钟

# 2026-12-11：503 还有**第三种**，和前两种长得又不一样，别再只按耗时判。
# 这次挂的是 summary（聚合接口）：它走 2026-11-18 起的异步排队通道，轮询过程中会
# 零星吐 503，body 是 **JSON**（停机维护吐的是 nginx 的 HTML 维护页）：
#   {"error":{"code":"analytics_unavailable","message":"Analytics are temporarily
#     unavailable","retryable":true},"requestId":"…"}
# 它 2~5 秒就返回，按耗时判会被当成「整站停机维护」→ 走 15 分钟长退避 → 退完放弃；
# 而后台其实活得好好的（同一时刻登录正常、1 天窗口 0.5 秒出结果）。
# 真实含义是「排队中的那份报告这一下没取到」，retryable=true，继续轮询即可，
# **不该消耗停机退避的额度**。判别依据是 body 不是耗时。
def err_json(e):
    """把 HTTPError 的 body 读出来解析成 dict。

    ❗body 是流，只能读一次 —— 所以判别 503 属于哪一种必须先调它拿到 dict，
      再把 dict 喂给下面几个 is_* 判别器，不要让每个判别器各读一次。
    """
    try:
        return json.loads(e.read().decode()) or {}
    except Exception:
        return {}


def is_queue_hiccup(j):
    """503 body = JSON analytics_unavailable → 排队抖动，不是停机。"""
    return isinstance(j, dict) and (j.get("error") or {}).get("code") == "analytics_unavailable"


def is_waking(j):
    """503 body = JSON status=waking → 后台服务在冷启动（2026-12-18 新发现）。

    形如 {"status":"waking","game_id":"1013","message":"服务暂时不可用，请稍后重试"}，
    亚秒返回。**这是会自己好的**，和真停机完全不同：实测持续轮询 16 秒就醒了。
    ❗千万别按 MAINTENANCE_WAITS 退避 —— 30/60/120/240/480 的间隔里服务会重新睡回去，
      下一次请求又撞上冷启动，于是永远醒不过来。这正是 12-16~12-18 停更 36 小时的原因。
    """
    return isinstance(j, dict) and j.get("status") == "waking"


def merge_active_retention(day_ar, a, b):
    """把逐日 activeRetention 按**人日**合并成区间值。

    后端这组是人日口径：分母 eligiblePlayerDays = 区间内「还能观察到第 N 天」的活跃人日，
    分子 returnedPlayerDays = 其中第 N 天回来了的。按天相加等价于直接要整段
    —— 2026-12-11 拿 12-08 那版数据对过账，10-01~12-08 的 D1/D3/D7 与后端全窗值
    逐位相同（4211/7093、3630/6744、2963/6084）。
    ⚠️ 只有人日口径能这么加。旁边的 retention 那组是**去重人数**，同一个人跨天会重复，
       按天相加必然虚高，不要照抄这个函数。
    """
    out = []
    for k in (1, 3, 7):
        num = den = 0
        for d, ar in day_ar.items():
            if not (a <= d <= b):
                continue
            for x in ar:
                if x["day"] == k:
                    num += int(x["returnedPlayerDays"])
                    den += int(x["eligiblePlayerDays"])
        out.append({"day": k, "eligiblePlayerDays": den, "returnedPlayerDays": num,
                    "rate": (num / den) if den else None})
    return out


# 2026-11-18：后端把 analytics 查询改成了异步排队。冷查询不再直接 503，
# 而是返回 202 + {"code": "analytics_pending"}；按 Retry-After 用**同一 URL 和
# 同一筛选**继续 GET，直到 200。改日期重开等于重新排队，拿不到原来那份结果。
# ❗urlopen 对 202 不抛异常，所以不显式处理就会把 45 字节的占位响应当成数据，
#   下游取 j["gameplay"] 时才 KeyError —— 现象是「抓数崩了」而不是「后台挂了」。
PENDING_BUDGET = int(os.environ.get("CAMEL_PENDING_BUDGET") or 600)   # 单份报告总等待预算（秒）


def is_maintenance(code):
    return code in (502, 503, 504)


def http_json(req, what, tries=3):
    """发请求并解析 JSON。

    三种非正常情况：
      202 analytics_pending —— 后台在排队生成，按 Retry-After 轮询同一 URL（2026-11-18 起）
      502/503/504           —— 停机维护，按 MAINTENANCE_WAITS 退避重试
      其它                   —— 有限次重试

    返回 (data, None) 或在彻底失败时 (None, 原因)。401 直接上抛由调用方处理。
    """
    waits = list(MAINTENANCE_WAITS)
    tmo_waits = list(TIMEOUT_WAITS)
    attempt = 0
    waited = 0.0      # 排队累计等待
    polls = 0
    hiccups = 0       # 排队期间的 analytics_unavailable 次数
    wakes = 0         # 撞上冷启动的次数
    woke = 0.0        # 等冷启动累计用掉的秒数
    neterr = 0        # 网络层错误次数（连接重置 / DNS 抖动）
    net_waits = list(NET_WAITS)
    while True:
        t0 = time.time()
        try:
            with urllib.request.urlopen(req, timeout=120) as r:
                body = r.read()
                data = json.loads(body.decode()) if body else {}
                pending = r.status == 202 or (
                    isinstance(data, dict) and data.get("code") == "analytics_pending")
                if pending:
                    try:
                        ra = max(1.0, float(r.headers.get("Retry-After")))
                    except (TypeError, ValueError):
                        ra = 2.0
                    polls += 1
                    if waited + ra > PENDING_BUDGET:
                        return None, (f"后台排队生成超过 {PENDING_BUDGET}s 仍未出结果"
                                      f"（已轮询 {polls} 次）")
                    if polls == 1:
                        print(f"  后台排队生成中（HTTP 202），按 Retry-After 轮询…（{what}）")
                    time.sleep(ra)
                    waited += ra
                    continue
                if polls:
                    print(f"  排队完成，{waited:.0f}s / {polls} 次轮询后拿到结果（{what}）")
                return data, None
        except urllib.error.HTTPError as e:
            if e.code == 401:
                raise
            if is_maintenance(e.code):
                # 四种 503，判别顺序：先看 body（排队抖动 / 冷启动），再看耗时（网关超时 / 真停机）。
                j = err_json(e)        # ❗body 只能读一次，下面统一用这个 dict
                if is_waking(j):
                    wakes += 1
                    if woke + WAKE_POLL > WAKE_BUDGET:
                        return None, (f"后台冷启动（status=waking）持续 {WAKE_BUDGET}s 没醒"
                                      f"（轮询 {wakes} 次）——比平时久得多，可能真的挂了")
                    if wakes == 1:
                        print(f"  后台在冷启动（HTTP {e.code} waking），每 {WAKE_POLL}s 轮询直到醒…（{what}）")
                    time.sleep(WAKE_POLL)
                    woke += WAKE_POLL
                    continue
                if is_queue_hiccup(j):
                    hiccups += 1
                    if waited + 3 > PENDING_BUDGET:
                        return None, (f"排队期间后台反复吐 analytics_unavailable"
                                      f"（HTTP {e.code}，{hiccups} 次），等满 {PENDING_BUDGET}s "
                                      f"仍没出结果——是这份报告算不出来，不是后台挂了，"
                                      f"把窗口切小（见 merge_active_retention）")
                    if hiccups == 1:
                        print(f"  排队中后台临时取不到结果（HTTP {e.code} "
                              f"analytics_unavailable），继续轮询…（{what}）")
                    time.sleep(3)
                    waited += 3
                    continue
                # 慢 503 = 网关把查询掐了；快 503 = 整站停机维护。两者退避策略不同。
                slow = (time.time() - t0) >= SLOW_503_SECS
                pool = tmo_waits if slow else waits
                if pool:
                    w = pool.pop(0)
                    if slow:
                        print(f"  查询被网关掐断（HTTP {e.code}，跑了 {time.time()-t0:.0f}s），"
                              f"{w}s 后重试…（{what}）")
                    else:
                        print(f"  后台停机维护中（HTTP {e.code}），{w}s 后重试…（{what}）")
                    time.sleep(w)
                    continue
                if slow:
                    return None, (f"查询每次都被网关掐断（HTTP {e.code}，约 15s 超时），"
                                  f"重试 {len(TIMEOUT_WAITS)} 次都没过——这是查询太重不是后台挂了，"
                                  f"把区间切小（见 datechunks）才管用")
                return None, f"后台持续停机维护（HTTP {e.code}），已等待约 15 分钟仍未恢复"
            attempt += 1
            if attempt >= tries:
                return None, f"HTTP {e.code}"
            time.sleep(3)
        except Exception as e:
            # 网络层错误（不是后台给的 HTTP 状态码），两类都见过：
            #   · ConnectionResetError —— 后台冷启动时直接把 TCP 连接掐掉
            #   · URLError "nodename nor servname" —— 本机 DNS 瞬时解析失败
            #     （2026-12-18 实测，装了 VPN 的机器上尤其容易，一次抖动就能
            #      废掉一次跑了十几分钟的抓数）
            # 这类错误不是"请求有问题"，等一会儿基本都能好，所以退避到约 4 分钟再放弃。
            if net_waits:
                w = net_waits.pop(0)
                neterr += 1
                print(f"  网络错误 {type(e).__name__}，{w}s 后重试…（{what}）")
                time.sleep(w)
                continue
            return None, f"{type(e).__name__}: {e}（重试 {neterr} 次仍不通，多半是本机网络/DNS）"


def login(password, username="admin"):
    """用管理员账号密码换一张会话 Cookie。

    后台是 REST 风格，会话即资源：
        POST /v1/admin/session  {"username": "admin", "password": "..."}
    成功返回 204 + Set-Cookie（treasure_camel_admin，Max-Age=86400 即 24 小时）。

    ⚠️ 只认 POST，用 GET 试会返回 404 —— 早期因此误判成「后台没有登录接口」。
    ⚠️ 2026-10-22 接口增加了 username 字段（前端输入框默认值就是 admin）；
       在此之前只要 password。用 CAMEL_USERNAME 可覆盖。
    """
    body = json.dumps({"username": username, "password": password}).encode()
    req = urllib.request.Request(
        f"{HOST}/app/{APP}/v1/admin/session", data=body, method="POST",
        headers={"Content-Type": "application/json",
                 "User-Agent": "camel-dashboard/1.0"})
    waits = list(MAINTENANCE_WAITS)
    while True:
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                cookies = [v for k, v in r.getheaders() if k.lower() == "set-cookie"]
            break
        except urllib.error.HTTPError as e:
            if e.code == 401:
                sys.exit("登录失败：管理员密码不对（接口返回 401）。")
            if is_maintenance(e.code) and waits:
                w = waits.pop(0)
                print(f"  后台停机维护中（HTTP {e.code}），{w}s 后重试登录…")
                time.sleep(w)
                continue
            if is_maintenance(e.code):
                sys.exit(f"后台停机维护中（HTTP {e.code}），已等待约 15 分钟仍未恢复。"
                         "游戏更新期间整站都会 503，稍后再跑即可——本次不发布，保留上一版页面。")
            sys.exit(f"登录失败：HTTP {e.code}")
        except Exception as e:
            sys.exit(f"登录失败：连不上后台（{e}）")
    # Set-Cookie 整行形如 "name=value; Path=...; HttpOnly"，只取 name=value 段
    pairs = [c.split(";", 1)[0].strip() for c in cookies if "=" in c]
    if not pairs:
        sys.exit("登录返回里没有 Set-Cookie，后台行为可能变了，需要重新确认登录协议。")
    return "; ".join(pairs)


def load_config():
    cfg = {}
    with open(os.path.join(HERE, "config.env"), encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            cfg[k.strip()] = v.strip()
    # 环境变量优先，便于 CI 用 Secrets 注入而不落盘
    for k in ("CAMEL_USERNAME", "CAMEL_PASSWORD", "CAMEL_COOKIE"):
        if os.environ.get(k):
            cfg[k] = os.environ[k]
    cfg.setdefault("CAMEL_USERNAME", "admin")
    # 有密码就自动换票（24 小时有效，每次跑都重新换，不用管过期）；
    # 没密码才退回手填 Cookie。
    if cfg.get("CAMEL_PASSWORD"):
        print(f"· 用 {cfg['CAMEL_USERNAME']} 登录后台换会话（{HOST}）")
        cfg["CAMEL_COOKIE"] = login(cfg["CAMEL_PASSWORD"], cfg["CAMEL_USERNAME"])
    elif not cfg.get("CAMEL_COOKIE"):
        sys.exit("config.env 里 CAMEL_PASSWORD 和 CAMEL_COOKIE 都是空的，"
                 "填 CAMEL_PASSWORD 即可自动登录（推荐）。")
    cfg.setdefault("RETENTION_START", "2026-09-15")
    cfg.setdefault("FUNNEL_DAYS", "10")
    cfg.setdefault("HIT_DAYS", "7")
    if not cfg.get("WINDOW_END"):
        # 沙特日的「昨天」＝ UTC+3 当前时间减一天
        riy = dt.datetime.utcnow() + dt.timedelta(hours=3)
        cfg["WINDOW_END"] = (riy - dt.timedelta(days=1)).strftime("%Y-%m-%d")
    return cfg


def relogin(cfg):
    """跑批中途会话失效时就地换一张新票，返回是否换成功。

    ❗一次跑批 20 多分钟、约 280 个请求，实测会在**最后几步**撞 401
      （2026-12-19 本地跑到「周榜赛期」时整轮作废，前面二十分钟全白跑）。
      有 CAMEL_PASSWORD 就就地重登重试一次，别让已经抓到的数据白扔。
    """
    if not cfg.get("CAMEL_PASSWORD"):
        return False
    print("  会话失效（401），就地重新登录换票…")
    cfg["CAMEL_COOKIE"] = login(cfg["CAMEL_PASSWORD"],
                                cfg.get("CAMEL_USERNAME", "admin"))
    return True


def api(cfg, path, **params):
    params.setdefault("sourceApp", "loops")
    params.setdefault("includeTest", "false")
    qs = "&".join(f"{k}={v}" for k, v in params.items())
    for attempt in (1, 2):
        req = urllib.request.Request(
            f"{HOST}{BASE}/{path}?{qs}",
            headers={"Accept": "application/json", "Cookie": cfg["CAMEL_COOKIE"],
                     "User-Agent": "camel-dashboard/1.0"})
        try:
            data, err = http_json(req, what=path)
            break
        except urllib.error.HTTPError as e:
            if e.code == 401 and attempt == 1 and relogin(cfg):
                continue
            if e.code == 401:
                sys.exit("后台返回 401：会话失效了。填了 CAMEL_PASSWORD 的话重跑即可自动换票；"
                         "用手填 Cookie 的话按 config.env 里的说明重取一次。")
            raise
    if err:
        sys.exit(f"抓 {path} 失败：{err}。本次不发布，保留上一版页面。")
    return data


# ── Camel 充值记录（native-topups）──────────────────────────────────
# 2026-12-13 开发给的需求：每周统计「在 Camel 里发起充值跳转后观察到的 Loops Coins
# 余额增加」。❗这**不是现金充值额、也不是已验证净收入**：赠币、退款、观察期间的消费
# 都会混进来，页面上必须常驻这句免责说明。
#
# 口径（开发文档 §4，全部实测对过账）：
#   · 固定筛选 dataSource=1011 / sourceApp=loops / environment=production / includeTest=false
#   · 一周 = 沙特周一 00:00 ~ 下周一 00:00，**上界不含**；本周只取到最后一个完整沙特日
#   · 归属日用后台的 dispatchedAt（首次收到的充值跳转）
#   · 只有 state=increased 的 increaseCoins 计入，**整数相加**（别过浮点）
#   · 按后台稳定 id 去重；人数 = 全周 playerId 去重，同一人多次仍算多次
#   · unknown / not_observed **不算已观察增币，也不等于支付失败**
#
# 🔴 两个实测踩出来的坑：
#   ① **`pageSummary` 的 scope 是 `page`**：第一页满 200 条时它只统计那一页。
#      12-07~12-13 全状态共 275 条，第一页的 pageSummary 只报 increasedAttempts=23，
#      而真实是 41 次 / 312,571 coins。**绝不能拿 pageSummary 当窗口合计**，
#      必须沿 nextCursor 翻到底、自己聚合。
#   ② 要展示 unknown / not_observed 的次数就**必须读全状态**（不传 increasedOnly），
#      不能从正差筛选的结果倒推——正差那一版把它们全报成 0。
# 两种读法的 increased 结果完全一致（41 次 / 20 人 / 312,571），所以统一读全状态。
#
# ⚠️ 正式余额采集**北京时间 2026-12-08 才启用**，首周（沙特 12-07 当周）采集不完整，
#    更早的周没有快照、**不能补造**。所以历史从 TOPUP_FIRST_WEEK 起。
TOPUP_FIRST_WEEK = "2026-12-07"      # 沙特周一；余额采集启用那一周


def api_q(cfg, path, **params):
    """同 api()，但查询参数做标准 URL 编码。

    cursor 是后台给的不透明串（base64url），必须编码后回传；api() 不编码。
    """
    qs = urllib.parse.urlencode(params)
    for attempt in (1, 2):
        req = urllib.request.Request(
            f"{HOST}{BASE}/{path}?{qs}",
            headers={"Accept": "application/json", "Cookie": cfg["CAMEL_COOKIE"],
                     "User-Agent": "camel-dashboard/1.0"})
        try:
            data, err = http_json(req, what=path)
            break
        except urllib.error.HTTPError as e:
            if e.code == 401 and attempt == 1 and relogin(cfg):
                continue
            raise
    if err:
        sys.exit(f"抓 {path} 失败：{err}。本次不发布，保留上一版页面。")
    return data


def riyadh_midnight_utc(day):
    """沙特某日 00:00 对应的 UTC 时刻（沙特 = UTC+3）。

    沙特 2026-12-07 00:00 → UTC 2026-12-06T21:00:00.000Z（与开发文档的例子一致）。
    """
    x = dt.date.fromisoformat(day) - dt.timedelta(days=1)
    return f"{x.isoformat()}T21:00:00.000Z"


def monday_of(day):
    x = dt.date.fromisoformat(day)
    return x - dt.timedelta(days=x.weekday())


def fetch_topups(cfg, b):
    """按沙特周拉充值跳转的观测增币，只返回**聚合值**。

    ❗接口返回里带 displayName / uid / playerId / 逐笔余额。看板是公开页面，
      这些一个都不能落进 data.json 或 site/，所以这里只往外吐周级聚合数。
    asOf 用第一次响应的值钉住，后面每次请求都带上，保证所有周同一个取证截止。
    """
    weeks, as_of = [], None
    endd = dt.date.fromisoformat(b)
    first = monday_of(TOPUP_FIRST_WEEK)
    cur = first
    while cur <= endd:
        w_end = cur + dt.timedelta(days=6)
        through = min(w_end, endd)                  # 本周只统计到最后一个完整沙特日
        rows, cursor = {}, None
        while True:
            params = {"dataSource": "1011", "sourceApp": "loops",
                      "environment": "production", "includeTest": "false",
                      "pageSize": 200,
                      "from": riyadh_midnight_utc(cur.isoformat()),
                      "to": riyadh_midnight_utc((through + dt.timedelta(days=1)).isoformat())}
            if as_of:
                params["asOf"] = as_of
            if cursor:
                params["cursor"] = cursor
            j = api_q(cfg, "native-topups", **params)
            as_of = as_of or j.get("asOf")
            for r in j.get("rows") or []:
                rows[r["id"]] = r                   # 按后台稳定 id 去重
            cursor = j.get("nextCursor")
            if not cursor:
                break
        inc = [r for r in rows.values() if r.get("state") == "increased"]
        weeks.append({
            "start": cur.isoformat(), "end": w_end.isoformat(),
            "through": through.isoformat(), "complete": through == w_end,
            "players": len(set(r["playerId"] for r in inc)),
            "attempts": len(inc),
            "coins": sum(int(r["increaseCoins"]) for r in inc),
            "unknown": sum(1 for r in rows.values() if r.get("state") == "unknown"),
            "not_observed": sum(1 for r in rows.values() if r.get("state") == "not_observed"),
            "partial_collection": cur == first})
        print(".", end="", flush=True)
        cur = w_end + dt.timedelta(days=1)
    # 周一就该出现新的一周；它还没有完整沙特日时显示「暂无完整日数据」而不是填 0
    this_week = monday_of((dt.datetime.utcnow() + dt.timedelta(hours=3)).date().isoformat())
    if this_week > endd and this_week >= first:
        weeks.append({"start": this_week.isoformat(),
                      "end": (this_week + dt.timedelta(days=6)).isoformat(),
                      "through": None, "complete": False, "players": None,
                      "attempts": None, "coins": None, "unknown": None,
                      "not_observed": None, "partial_collection": False})
    print()
    return {"as_of": as_of, "weeks": weeks}


def datechunks(a, b, days=7):
    """把闭区间 [a,b] 切成不超过 days 天的若干闭区间。

    两条互相独立的后端限制都要躲：
      ① **90 天硬上限**：spins / users 区间超过 90 天直接 HTTP 400（2026-12-02 实测
         91/92 天必挂，换起点一样挂）。
      ② **约 15 秒网关超时**（2026-12-09 实测，见 SLOW_503_SECS 处）：区间越长查询越慢，
         超过 15s 就被掐成 503，而且**退避重试完全没用**——每次都是同一个慢查询。

    ❗②会随数据量增长自己往前压：12-02 定 days=30 时单段实测 1~15s（当时刚好在线下面），
    一周后同样的 30 天段普遍跑过 15s，看板就连挂了 6 天。现在取 7 天，实测单段 1.9~3.6s，
    离 15s 有 4 倍余量。**以后再停更先量单段耗时，接近 10s 就该继续往下切**，
    别再去调退避时间——那是在等一个永远不会好的查询。
    """
    d0 = dt.date.fromisoformat(a); d1 = dt.date.fromisoformat(b)
    while d0 <= d1:
        hi = min(d1, d0 + dt.timedelta(days=days - 1))
        yield d0.isoformat(), hi.isoformat()
        d0 = hi + dt.timedelta(days=1)


def daterange(a, b):
    d0 = dt.date.fromisoformat(a); d1 = dt.date.fromisoformat(b)
    while d0 <= d1:
        yield d0.isoformat(); d0 += dt.timedelta(days=1)


def riyadh_day(iso_ts):
    t = dt.datetime.fromisoformat(iso_ts.replace("Z", "+00:00"))
    return (t + dt.timedelta(hours=3)).date().isoformat()


def mondays(a, b):
    """窗口内所有周榜赛期 id（沙特周一）"""
    d = dt.date.fromisoformat(a)
    d -= dt.timedelta(days=d.weekday())           # 回退到周一
    out = []
    end = dt.date.fromisoformat(b)
    while d <= end:
        out.append(d.isoformat()); d += dt.timedelta(days=7)
    return out


ROW_CAP = 1000   # MCP 端点允许的最大 limit


def redshift(sql, tries=6):
    """跑一条 Redshift 查询，自动补 limit 并在贴到上限时报警。

    ❗不写 limit 时端点**默认只返回 100 行，而且是静默截断**——不报错、不提示。
      2026-12-24 兑换逐日表就是这么断的：窗口从 09-15 起算，第 101 天正好是 12-24，
      于是 12-24 起「兑换人数/兑换 Coins」全渲染成 0，而前面的日子都正常，
      看上去像游戏侧改了什么，实际是我们自己被截断了，查了很久。
      所以统一在这里补 limit，并在行数贴着上限时喊一声——
      贴上限就意味着后面还有数据没拿到。
    """
    if not re.search(r"\blimit\s+\d+\s*$", sql.strip(), re.I):
        sql = sql.rstrip() + f" limit {ROW_CAP}"
    sys.path.insert(0, HERE)
    import mcpq
    for i in range(tries):
        try:
            s = mcpq.session()
            r = mcpq.call(s, "query", {"sql": sql}, timeout=600)
            t = r["result"]["content"][0]["text"]
            if '"error"' not in t[:40]:
                rows = json.loads(t)["rows"]
                if len(rows) >= ROW_CAP:
                    print(f"  ⚠️ 返回 {len(rows)} 行，已贴到上限 {ROW_CAP}，"
                          f"后面的数据被截断了，这条查询要改成分段拉！", file=sys.stderr)
                return rows
        except Exception:
            pass
        time.sleep(8)
    print("  ⚠️ Redshift 连不上，这部分留空", file=sys.stderr)
    return []


def num(v):
    """后台的数值字段有时是 '123'、有时是 '32372.5'（周榜分数 2026-11-01 起带小数），
    统一按浮点解析。直接 int('32372.5') 会 ValueError，整条抓数就挂了。"""
    try:
        return float(v)
    except (TypeError, ValueError):
        return 0.0


USERS_CHUNK_DAYS = 3
USERS_SUM_FIELDS = ("activityCount", "totalSpins", "paidSpins",
                    "wageredCoins", "netConsumedCoins", "loopsCoinsSpent")


def _as_int(v):
    try:
        return int(v)
    except (TypeError, ValueError):
        pass
    try:
        return int(float(v))
    except (TypeError, ValueError):
        return 0


def _users_one(cfg, a, b, page_size, cap):
    """拉单段 [a,b] 的逐人明细（分页直到 total 取完）。"""
    users, page = [], 1
    while len(users) < cap:
        j = api(cfg, "users", **{"from": a, "to": b, "metric": "active_players",
                                 "page": page, "pageSize": page_size})
        if not j:
            break
        batch = j.get("users") or []
        users += batch
        if not batch or len(users) >= num(j.get("total")):
            break
        page += 1
    return users


def fetch_users(cfg, a, b, page_size=100, cap=5000, days=USERS_CHUNK_DAYS):
    """分段拉 users?metric=active_players 的逐人明细，再按 gameUserId 合并。

    这是后台唯一一个给 uid 级数据的 metric（其余值返回 invalid_analytics_users_query）。
    字段：firstSeenAt / totalSpins / paidSpins / wageredCoins / netConsumedCoins /
          loopsCoinsSpent / currentBalance 等 —— 玩家分层与余额分布全靠它。

    2026-12-13 改成分段。原来是**单次拉 FUNNEL_DAYS（10 天）**，是全脚本最后一个
    压着 15 秒网关超时的调用，12-11~12-12 连挂 5 班（CI 里实测 15/20/20/16/16s
    全被掐断，快速重试 5 次都没过），看板停更约 28 小时后自己恢复。
    ⚠️ **本地量不出这个问题**：同一时刻本地 10 天只要 2.0~4.7s，CI 在 Azure
    centralus、离后端远、还赶上后端忙，同一查询就跑到 15~20s。**别用本地耗时
    判断余量**，要看 CI 日志里的「跑了 Ns」。

    合并规则（2026-12-13 用 12-03~12-12 的 531 人逐人对过账，单次 vs 两段 5 天）：
      · activityCount / totalSpins / paidSpins / wageredCoins / netConsumedCoins /
        loopsCoinsSpent —— **区间累计，各段相加**（531 人 0 处不符）
      · firstSeenAt —— 全局首见时间、不随区间裁剪，**取最早**（0 处不符）
      · lastActiveAt —— **取最晚**（0 处不符）
      · currentBalance —— **时点快照，与区间无关**，取最后抓的那段的值。
        531 人里有 1 人两次调用之间余额真的变了（107,137 → 150,000），
        那是实时漂移不是合并错；也因此**余额分布的「时点」是抓数那几分钟，不是窗口末日**。
      · 并集人数与单次完全一致（531 = 531）。
    ❗想加新字段先问它是「区间累计」还是「时点快照」，两类合并规则不同，别一律相加。
    """
    merged = {}
    for lo, hi in datechunks(a, b, days=days):
        for u in _users_one(cfg, lo, hi, page_size, cap):
            gid = u.get("gameUserId")
            cur = merged.get(gid)
            if cur is None:
                merged[gid] = dict(u)
                continue
            for k in USERS_SUM_FIELDS:
                v = _as_int(cur.get(k)) + _as_int(u.get(k))
                # 后台这几个字段有的给数字有的给字符串，按原来的类型回写
                cur[k] = str(v) if isinstance(cur.get(k), str) else v
            fa, fb = cur.get("firstSeenAt"), u.get("firstSeenAt")
            if fb and (not fa or fb < fa):
                cur["firstSeenAt"] = fb
            la, lb = cur.get("lastActiveAt"), u.get("lastActiveAt")
            if lb and (not la or lb > la):
                cur["lastActiveAt"] = lb
            if u.get("currentBalance") is not None:   # 时点快照：以最后一段为准
                cur["currentBalance"] = u["currentBalance"]
            # platform 是**按区间算出来的**：段内只用一个端就给 ios/android，
            # 跨端就给 mixed。所以两段对不上（或任一段是 mixed）必须合成 mixed，
            # 照「取第一个非空」会把 mixed 丢掉（2026-12-13 实测 531 人里有 1 人踩到）。
            pa, pb = cur.get("platform"), u.get("platform")
            if pb is not None:
                cur["platform"] = pb if pa is None else (pa if pa == pb else "mixed")
            for k in ("name", "region", "identityKind", "sourceApp", "externalUid"):
                if cur.get(k) is None and u.get(k) is not None:
                    cur[k] = u[k]
        print(".", end="", flush=True)
    print()
    return list(merged.values())

def main():
    cfg = load_config()
    A, B = cfg["WINDOW_START"], cfg["WINDOW_END"]
    RS, CG = cfg["RETENTION_START"], cfg.get("CROSSGAME_START", "2026-10-01")
    FD, HD = int(cfg["FUNNEL_DAYS"]), int(cfg["HIT_DAYS"])
    RA = (dt.date.fromisoformat(B) - dt.timedelta(days=FD - 1)).isoformat()
    out = {"window": {"start": A, "end": B, "retention_start": RS, "crossgame_start": CG,
                      "funnel_from": RA, "funnel_days": FD, "hit_days": HD},
           "fetched_at": dt.datetime.now().strftime("%Y-%m-%d %H:%M")}

    print(f"窗口 {A} ~ {B}（漏斗/发放只看 {RA} ~ {B}）")
    # ❗全窗 summary（90 天）和跨游戏对比窗 summary（71 天）这两个长窗口请求
    #   2026-12-11 起已删掉，改由下面的逐日扫描拼出来，原因见那一段的注释。

    print(f"· 最近 {FD} 天 summary（漏斗 + Credits 来源）")
    out["recent"] = api(cfg, "summary", **{"from": RA, "to": B})

    print(f"· 最后一个完整日 summary（{B}，用于顶部 KPI）")
    out["lastday"] = api(cfg, "summary", **{"from": B, "to": B})

    print(f"· 玩家逐人明细（{RA} ~ {B}）")
    out["users"] = fetch_users(cfg, RA, B)
    print(f"  拿到 {len(out['users'])} 人")

    # ── 逐日 summary：所有区间聚合都由它拼出来（2026-12-11 改）─────────────
    # 原来这里只为留存表拉逐日，全窗（90 天）和跨游戏窗（71 天）另外各发一个长窗口请求。
    # 12-11 起后端那两个请求**永远排不完**：202 排队 → 一直 pending，实测 90 天连续
    # 轮询 25 分钟 / 164 次都没出结果；20/25/30/60 天同样出不来；14 天 19s、10 天 101s、
    # 7 天 15s、1 天 0.5s 能出。分界在 14~20 天之间，而且会随数据量继续往前压。
    # 两个长窗口要的东西都能从逐日值**精确**还原，逐日请求本来就在发，等于零额外成本：
    #   · 全窗 summary 实际只被 render 用到 daily[]（逐日活跃/spin/流水/净币），本就是逐日值
    #   · 跨游戏窗要 D1/D3/D7 —— 人日口径，按天相加 = 全窗值（见 merge_active_retention）
    #   · 跨游戏窗要去重活跃人数 —— spins?limit=1 分段取 uid 并集，实测 11-27~12-10
    #     并集 722 人 = 后端 activePlayers 722，一个不差
    # ❗以后再想要「某个区间的聚合值」，先问这个指标能不能按天加；能加就走这条路，
    #   别再去发长窗口请求——那条路已经堵死了。
    print(f"· 逐日 summary（{A} ~ {B}；留存表、全窗、跨游戏窗都由它拼）", end="", flush=True)
    out["retention_daily"] = []
    daily_rows, day_ar = [], {}
    for d in daterange(A, B):
        j = api(cfg, "summary", **{"from": d, "to": d})
        row = (j.get("daily") or [None])[0]
        if row:
            daily_rows.append(row)
        ar = j["activeRetention"]["retention"]
        day_ar[d] = ar
        if d >= RS:        # 留存表起点比窗口起点晚几天，口径不动
            co = j["retention"]
            out["retention_daily"].append({
                "date": d, "active": j["gameplay"]["activePlayers"],
                "ar": [{"d": x["day"], "num": x["returnedPlayerDays"],
                        "den": x["eligiblePlayerDays"], "rate": x["rate"]} for x in ar],
                "co": [{"d": x["day"], "num": x["returnedPlayers"],
                        "den": x["eligiblePlayers"], "rate": x["rate"]} for x in co]})
        print(".", end="", flush=True)
    print()

    out["summary"] = {
        "range": {"from": A, "to": B, "timezone": "Asia/Riyadh"},
        "daily": daily_rows,
        "activeRetention": {"retention": merge_active_retention(day_ar, A, B)},
        "assembled_from": "逐日 summary 拼接（后端长窗口排不完，见上方注释）"}

    print(f"· 跨游戏对比窗（{CG} ~ {B}）：留存按人日合并，去重活跃取 spins 分段 uid 并集",
          end="", flush=True)
    cw_uids = set()
    for lo, hi in datechunks(CG, B):
        h = api(cfg, "spins", **{"from": lo, "to": hi, "limit": 1})
        cw_uids |= {r["uid"] for r in h.get("rows", [])}
        print(".", end="", flush=True)
    print()
    out["crosswin"] = {
        "range": {"from": CG, "to": B, "timezone": "Asia/Riyadh"},
        "gameplay": {"activePlayers": len(cw_uids)},
        "activeRetention": {"retention": merge_active_retention(day_ar, CG, B)},
        "assembled_from": "逐日 summary + spins 分段 uid 并集"}

    print("· 逐日新玩家", end="", flush=True)
    # 分段拉再按 uid 取最早一天。各段合起来覆盖范围与原来的单次请求完全一致，
    # 取 min 合并等价；2026-12-01 起单次请求超 90 天被后端 400，看板因此停更 5 班。
    first = {}
    for lo, hi in datechunks("2026-09-01", B):
        h = api(cfg, "spins", **{"from": lo, "to": hi, "limit": 1})
        for r in h.get("rows", []):
            d = riyadh_day(r["settledAt"])
            if r["uid"] not in first or d < first[r["uid"]]:
                first[r["uid"]] = d
        print(".", end="", flush=True)
    print()
    newp = {}
    for d in first.values():
        newp[d] = newp.get(d, 0) + 1
    out["new_players"] = newp

    print("· 逐日 spin 明细（命中率）", end="", flush=True)
    hits = {}
    for d in daterange(A, B):
        j = api(cfg, "spins", **{"from": d, "to": d, "limit": 100})
        rows = [r for r in j.get("rows", []) if num(r["wager"]) > 0]
        if not rows:
            continue
        n = len(rows)
        hit = [r for r in rows if num(r["payout"]) > 0]
        win = [r for r in rows if r["result"] == "WIN"]
        mult = sorted(num(r["payout"]) / num(r["wager"]) for r in hit)
        hits[d] = {"spins": n, "hit": len(hit), "win": len(win),
                   "sub1": sum(1 for m in mult if m < 1),
                   "median_mult": round(mult[len(mult) // 2], 2) if mult else None,
                   "wager": round(sum(num(r["wager"]) for r in rows)),
                   "payout": round(sum(num(r["payout"]) for r in rows))}
        print(".", end="", flush=True)
    print()
    out["hit_daily"] = hits

    print("· 周榜赛期")
    out["glory"] = []
    for pid in mondays(A, B):
        g = api(cfg, "glory", period=pid)
        if g.get("error"):
            continue
        rk = sorted((num(x["score"]) for x in g["leaderboards"]["rank"]), reverse=True)
        pa = dt.date.fromisoformat(pid)
        pb = min(pa + dt.timedelta(days=6), dt.date.fromisoformat(B))
        wk = api(cfg, "summary", **{"from": pa.isoformat(), "to": pb.isoformat()})
        out["glory"].append({
            "id": pid, "from": pa.isoformat(), "to": (pa + dt.timedelta(days=6)).isoformat(),
            "settled_at": g["period"]["settledAt"],
            "participants": g["authoritative"]["participants"],
            "score_events": g["authoritative"]["scoreEvents"],
            "settled_rewards": g["authoritative"]["settledRewards"],
            "claimed_rewards": g["authoritative"]["claimedRewards"],
            "settled_coins": g["authoritative"]["settledCoins"],
            "week_active": wk["gameplay"]["activePlayers"],
            "rank_top1": round(rk[0]) if rk else 0,
            "rank_top10": round(rk[9]) if len(rk) > 9 else (round(rk[-1]) if rk else 0),
            "rank_median": round(rk[len(rk) // 2]) if rk else 0,
            "rank_total": round(sum(rk))})

    print(f"· Camel 充值记录（沙特周，{TOPUP_FIRST_WEEK} 起）", end="", flush=True)
    out["topups"] = fetch_topups(cfg, B)
    _tw = out["topups"]["weeks"]
    print(f"  {len(_tw)} 周，取证截止 {out['topups']['as_of']}")

    print("· Redshift：跨游戏留存")
    d1c = (dt.date.fromisoformat(B) - dt.timedelta(days=1)).isoformat()
    d3c = (dt.date.fromisoformat(B) - dt.timedelta(days=3)).isoformat()
    d7c = (dt.date.fromisoformat(B) - dt.timedelta(days=7)).isoformat()
    lo = (dt.date.fromisoformat(CG) - dt.timedelta(days=1)).isoformat()
    out["crossgame"] = redshift(f"""WITH a AS (
 SELECT REPLACE(REPLACE(SPLIT_PART(remark,':',1),' activity cost coins',''),' activity second spin cost coins','') AS g,
        user_id, DATE(DATEADD(hour,3,create_on)) AS dt
 FROM dms.loops_treasure_adjust WHERE adjust_type=10005
   AND create_on>=TIMESTAMP '{lo} 21:00:00' AND create_on<TIMESTAMP '{B} 21:00:00'
 GROUP BY 1,2,3)
SELECT a.g, COUNT(DISTINCT a.user_id) uu,
 SUM(CASE WHEN a.dt<=DATE '{d1c}' THEN 1 ELSE 0 END) den1,
 SUM(CASE WHEN a.dt<=DATE '{d1c}' AND r1.user_id IS NOT NULL THEN 1 ELSE 0 END) num1,
 SUM(CASE WHEN a.dt<=DATE '{d3c}' THEN 1 ELSE 0 END) den3,
 SUM(CASE WHEN a.dt<=DATE '{d3c}' AND r3.user_id IS NOT NULL THEN 1 ELSE 0 END) num3,
 SUM(CASE WHEN a.dt<=DATE '{d7c}' THEN 1 ELSE 0 END) den7,
 SUM(CASE WHEN a.dt<=DATE '{d7c}' AND r7.user_id IS NOT NULL THEN 1 ELSE 0 END) num7
FROM a LEFT JOIN a r1 ON r1.g=a.g AND r1.user_id=a.user_id AND r1.dt=a.dt+1
 LEFT JOIN a r3 ON r3.g=a.g AND r3.user_id=a.user_id AND r3.dt=a.dt+3
 LEFT JOIN a r7 ON r7.g=a.g AND r7.user_id=a.user_id AND r7.dt=a.dt+7
GROUP BY 1 ORDER BY den1 DESC""")

    print("· Redshift：逐日兑换")
    lo2 = (dt.date.fromisoformat(A) - dt.timedelta(days=1)).isoformat()
    out["exchange_daily"] = redshift(f"""SELECT DATE(DATEADD(hour,3,create_on)) AS d,
 COUNT(DISTINCT user_id) ppl, COUNT(*) n, SUM(ABS(coins_adjust)) c
FROM dms.loops_treasure_adjust WHERE adjust_type=10005 AND game_app_id=300012 AND coins_adjust<0
 AND create_on>=TIMESTAMP '{lo2} 21:00:00' AND create_on<TIMESTAMP '{B} 21:00:00'
GROUP BY 1 ORDER BY 1""")
    out["exchange_total"] = redshift(f"""SELECT COUNT(DISTINCT user_id) ppl, COUNT(*) n, SUM(ABS(coins_adjust)) c
FROM dms.loops_treasure_adjust WHERE adjust_type=10005 AND game_app_id=300012 AND coins_adjust<0
 AND create_on>=TIMESTAMP '{lo2} 21:00:00' AND create_on<TIMESTAMP '{B} 21:00:00'""")

    with open(os.path.join(HERE, "data.json"), "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, indent=1)
    print(f"\n✅ data.json 已写入（{B} 为止）")


if __name__ == "__main__":
    main()

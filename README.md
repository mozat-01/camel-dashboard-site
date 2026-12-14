# Treasure Camel 看板

固定链接的静态看板。每天由 GitHub Actions 自动抓数、渲染、推送，Cloudflare Pages 监听仓库自动部署。
**链接永远不变**，更新看板＝往仓库 push 一个新的 `site/index.html`。

```
server-game.letskix.com 后台 API ─┐
                                  ├─ fetch.py ─→ data.json ─→ render.py ─→ site/index.html
Redshift MCP（逐日兑换/跨游戏留存）┘                                              │
                                                              GitHub Actions 自动 commit + push
                                                                                 ↓
                                                        Cloudflare Pages 一推就部署（URL 固定）
```

只用 Python 标准库，无需 `pip install`。

---

## 本地跑

```bash
cp config.ci.env config.env     # 首次：从模板建配置
# 编辑 config.env，填 CAMEL_PASSWORD=<管理员密码>，并把 OUT_HTML 改回 ../04-Treasure-Camel.html
./run.sh
```

不想把密码写进文件：

```bash
read -s -p "密码: " CAMEL_PASSWORD && export CAMEL_PASSWORD && ./run.sh; unset CAMEL_PASSWORD
```

环境变量优先级高于 `config.env`。

---

## 部署（一次性）

1. **建 GitHub 仓库**，把这个目录整个推上去
2. **Settings → Secrets and variables → Actions → New repository secret**
   - Name: `CAMEL_PASSWORD`
   - Value: 后台管理员密码
   - 🛑 凭据只能放这里。`config.env` 已在 `.gitignore` 里，别手动加回来
3. **Cloudflare → Pages → Connect to Git** 选这个仓库
   - Build command：**留空**（HTML 已渲染好，不需要构建）
   - Build output directory：**`site`**
4. 部署完拿到 `xxx.pages.dev`，之后全自动

Actions 一天跑 5 次（UTC 23:30 / 02:30 / 06:30 / 10:30 / 14:30），也可在 Actions 页手动触发。

---

## 认证：密码自动换票

后台是 REST 风格，会话即资源：

```
POST /app/41013/v1/admin/session   {"password": "..."}
  → 204 + Set-Cookie: treasure_camel_admin=...（Max-Age=86400，24 小时）
DELETE 同一路径 = 登出
```

⚠️ **只认 POST**，用 GET 试会返回 404 —— 早期因此误判成「后台没有登录接口」，白绕了很久。

脚本每次跑都重新登录换票，所以 24 小时的有效期根本碰不到，**不需要人工维护 Cookie**。
`config.env` 里的 `CAMEL_COOKIE` 只是没有密码时的兜底。

---

## 停机维护与 guard

游戏更新时后台**整站返回 503**（页面标题 `Treasure Camel · Game update`），所有路径都挡，包括登录接口。
定时跑一定会撞上，所以：

- `fetch.py` 把 502/503/504 当作停机维护，按 30s→60s→120s→240s→480s 退避重试（累计约 15 分钟）
- 仍不恢复就退出非 0，**不写半截 data.json**
- Actions 里的 guard：`data.json` 6 个关键块少于 4 个就跳过渲染和发布

⇒ 停机的结果是「页面数据停在上一天」，而不是「页面变空白或半截」。

### 🔴 三种 503 不是一回事，别混

| 现象 | 是什么 | 怎么办 |
|---|---|---|
| 503 **亚秒级**，body 是 HTML，页面标题 `Game update` | 真·停机维护（游戏更新） | 退避等它起来，`MAINTENANCE_WAITS` 已覆盖 |
| 503 **跑满约 15 秒**才返回，body 空 | 查询被网关掐断，后台活得好好的 | **切小区间**（`datechunks(days=)`），退避毫无意义 |
| 503 **2~5 秒**，body 是 JSON `analytics_unavailable` | 排队中的聚合报告这一下没取到 | 继续轮询（`is_queue_hiccup`），**不吃停机退避额度** |
| HTTP 400 秒回 | 撞上 uid 级接口 90 天区间上限 | 同样是切小区间 |

❗**判别顺序是先看 body 再看耗时**。第三种是 2026-12-11 停更 41 小时的根因：它 2~5 秒
就回来，按耗时判会被当成停机维护，于是脚本去等一个根本没挂的后台，等满 15 分钟放弃。

第二条是 2026-12-09 停更 6 天的根因：12-02 把分段定成 30 天时单段 1~15s 刚好压线，
一周后数据量涨上来就普遍超时。**这条线会随数据量自己往前压**，再停更先量单段耗时，
接近 10s 就继续往下切，别去调退避时间。

### 🔴 聚合接口的长窗口已经彻底排不完了（2026-12-11）

`summary` 走异步排队（202 → 轮询同一 URL）。12-11 实测：

| 窗口 | 结果 |
|---|---|
| 1 天 | 200，0.5s |
| 7 天 | 200，15s |
| 10 天 | 200，101s |
| 14 天 | 200，19s |
| 20 / 25 / 30 / 60 天 | 150s 内出不来 |
| 90 天（全窗） | **连续轮询 25 分钟 / 164 次，始终 pending** |

所以**不是慢，是出不来**，加等待预算没有用。现在 `fetch.py` 里**没有任何长窗口请求**：

- 全窗 summary → 由逐日 summary 的 `daily[]` 拼（render 本来也只用到这个）
- 跨游戏窗 D1/D3/D7 → 逐日 `activeRetention` 按**人日**相加（`merge_active_retention`）
  实测 10-01~12-08 三档与后端全窗值逐位相同
- 跨游戏窗去重活跃人数 → `spins?limit=1` 分段取 uid 并集
  实测 11-27~12-10 并集 722 人 = 后端 `activePlayers` 722

⚠️ 只有**人日口径**（`eligiblePlayerDays`/`returnedPlayerDays`）能按天相加。隔壁
`retention` 那组是去重人数，同一个人跨天重复，按天加必然虚高——别照抄。

**以后想要某个区间的聚合值，先问这个指标能不能按天加。**

### 🔴 uid 级明细也已经分段了（2026-12-13）

`fetch_users`（`users?metric=active_players`）是最后一个单次拉长区间的调用，区间 =
`FUNNEL_DAYS`（10 天）。12-11~12-12 连挂 5 班、停更约 28 小时后自己恢复，CI 日志里是
「查询被网关掐断（HTTP 503，跑了 15/20/20/16/16s）」，快速重试 5 次都没过。

⚠️ **这个问题本地量不出来**：同一时刻本地 10 天只要 2.0~4.7s。CI 跑在 Azure
centralus，离后端远、还赶上后端忙，同一个查询就 15~20s。**判断余量只能看 CI 日志里的
「跑了 Ns」，不要拿本地耗时下结论。**

现在按 `USERS_CHUNK_DAYS = 3` 分段拉、再按 `gameUserId` 合并。合并规则用 12-03~12-12
的 531 人逐人对过账（单次 vs 分段，全字段一致、人数 531 = 531）：

| 字段 | 性质 | 合并 |
|---|---|---|
| activityCount / totalSpins / paidSpins / wageredCoins / netConsumedCoins / loopsCoinsSpent | 区间累计 | 各段相加 |
| firstSeenAt | 全局首见，不随区间裁剪 | 取最早 |
| lastActiveAt | — | 取最晚 |
| currentBalance | **时点快照，与区间无关** | 取最后抓的那段 |
| platform | **按区间算**：段内单端给 ios/android，跨端给 mixed | 两段不一致 → `mixed` |

❗`platform` 这条是实测踩出来的：照「取第一个非空」会把 `mixed` 丢成 `ios`。
❗`currentBalance` 是抓数那几分钟的实时值、**不是窗口末日的余额**，两次调用之间会漂
（531 人里就有 1 人从 107,137 变成 150,000）。
❗**加新字段前先问它是「区间累计」还是「时点快照」**，两类合并规则不同，别一律相加。

---

## Camel 充值记录模块（2026-12-13 开发需求）

每周统计「在 Camel 里发起充值跳转后，观察到的 Loops Coins 余额增加」。

🔴 **这不是现金充值额，也不是已验证净收入**。赠币、退款、观察期间的消费都会混进来。
页面上那两句免责说明是**需求里点名要常驻**的，不许收进悬浮提示、不许删。

接口：`GET {BASE}/native-topups`，固定 `dataSource=1011` / `sourceApp=loops` /
`environment=production` / `includeTest=false` / `pageSize=200`，`from`、`to` 是显式
UTC 半开区间（沙特某日 00:00 → UTC 前一日 21:00Z）。

口径：
- 一周 = **沙特周一 00:00 ~ 下周一 00:00，上界不含**；本周只统计到最后一个完整沙特日
- 归属日用后台的 `dispatchedAt`（首次收到的充值跳转）
- 只有 `state=increased` 的 `increaseCoins` 计入，**整数相加**
- 按后台稳定 `id` 去重；人数 = **全周 `playerId` 去重**（逐日人数相加会虚高，
  实测 12-07~12-11 逐日加是 20、去重后是 14）
- `unknown` / `not_observed` 不算已观察增币，**也不等于支付失败**

### 🔴 两个踩出来的坑

**① `pageSummary` 的 `scope` 是 `page`，不是整个窗口。**
12-07~12-13 全状态共 275 条、2 页；第一页的 `pageSummary` 只报 `increasedAttempts=23`，
真实是 **41 次 / 312,571 coins**。**绝不能拿 `pageSummary` 当窗口合计**，
必须沿 `nextCursor` 翻到底再自己聚合。

**② 要展示 `unknown` / `not_observed` 的次数，就必须读全状态**（不传 `increasedOnly`）。
传了 `increasedOnly=true` 时这两个计数会被报成 0，从正差结果倒推必然得出"0 个未知"。
两种读法的 `increased` 结果完全一致（41 次 / 20 人 / 312,571），所以统一读全状态。

### 其它约束

- `asOf` 用第一次响应的值**钉住**并在后续请求回传（实测后台接受这个参数），
  保证所有周是同一个取证截止。
- 正式余额采集**北京时间 2026-12-08 才启用**，首周（沙特 12-07 当周）采集不完整，
  更早的周没有快照、**不能补造**。`TOPUP_FIRST_WEEK` 就是这么来的。
- 周一自动出现新的一周；还没有完整沙特日时显示「本周暂无完整日数据」，**不提前填 0**。
- 允许迟到观测回补历史：每次刷新都把历史周重算一遍。实测开发给的 12-11 快照
  （5 人 / 5 次 / 80,343）在隔天复查时变成 5 人 / 6 次 / 84,831，多出来那笔的
  观测时间晚于他们的取证截止——**口径没差，就是迟到观测**。
- ❗接口返回里带 `displayName` / `uid` / `playerId` / 逐笔余额。看板是**公开页面**，
  `fetch_topups` 只往 `data.json` 吐周级聚合数，这些字段一个都不落盘、不上页。

---

## 🔴 停更告警（watchdog）

camel 的招牌失败是**失败时报成功**：抓数那步 `continue-on-error`，失败后 guard 判
「没有 data.json → 保留上一版页面」，整条 run 照样标 **success**。
2026-12-02 停更 31 小时、2026-12-09 停更 6 天 28 班，两次都是「Actions 全绿」。

⇒ **判停更绝不能看绿勾**，只能看：
- 线上页脚的「抓取于」，或
- `git log origin/main` 有没有新的「刷新看板」提交，或
- run 的**时长**（正常 20~30 分钟，抓数早退会掉到 ~6 分钟）

`watchdog.sh` 就是干这个的：每 2 小时拉一次线上页面，页面超过 14 小时没更新、
或数据末日比沙特昨天落后 3 天以上，就发飞书告警（同一故障 6 小时内只叫一次；
拉不到页面一律不报警——网络不通 ≠ 看板停更）。

🛑 **它必须独立于跑批存活**：跑批在 GitHub Actions，告警在常开 iMac `172.28.4.128`
的 launchd（`com.camel.dashboard.watchdog`，每 7200 秒）。
写进跑批里的告警，在跑批自己没跑起来时一行都不会执行。

实际在跑的是 `~/DataGripProjects/camel-watchdog/` 下的副本，改完这里要同步过去：

```bash
scp watchdog.sh mozat@172.28.4.128:~/DataGripProjects/camel-watchdog/
```

查它活没活：

```bash
ssh mozat@172.28.4.128 'launchctl list | grep camel; tail -5 ~/DataGripProjects/camel-watchdog/logs/watchdog.log'
```

### 告警发到哪个群

飞书自定义机器人**一个群一条 URL**，是在群设置里现建出来的，没法把同一条加到别的群；
要换群就在目标群里新建一个机器人、拿新 URL 覆盖掉下面那个文件。

camel 用自己的那条，放在 `~/DataGripProjects/camel-watchdog/alert_webhook`（一行一个 URL，
`chmod 600`，`.gitignore` 已挡）。`watchdog.sh` 启动时把它 export 成 `CAMEL_ALERT_WEBHOOK`，
`notify.py` 的查找顺序是「项目专属环境变量 → `~/.dashboard_alert_webhook`」，所以
camel 走自己的群，City Hop / CityPLX / SoulMap / Invader 仍走共用的那条，互不影响。

❗**用文件而不是 launchd 的 `EnvironmentVariables`**，是为了让手动跑和定时跑发去同一个群——
环境变量只在 launchd 里有，你 ssh 过去 `bash watchdog.sh` 会悄悄回退到共用的那条。

🛑 webhook 等于「谁拿到都能往那个群发消息」，别提交、别贴进聊天记录。

---

## 配置项（config.env / config.ci.env）

| 键 | 说明 |
|---|---|
| `CAMEL_PASSWORD` | 管理员密码。CI 用 Secrets 注入，本地写 `config.env` |
| `CAMEL_COOKIE` | 兜底，手填 Cookie。填了密码就忽略这项 |
| `WINDOW_START` | 统计窗口起始日 |
| `WINDOW_END` | **留空＝自动取昨天**（沙特日）。定时跑时保持留空 |
| `RETENTION_START` | 逐日留存表起始日 |
| `FUNNEL_DAYS` | 漏斗与 Credits 来源只看最近 N 天 |
| `HIT_DAYS` | 单次 Spin 结果分布只看最近 N 天 |
| `CROSSGAME_START` | 跨游戏留存对比起始日（Redshift 侧） |
| `OUT_HTML` | 输出路径。CI 固定 `site/index.html` |

---

## 页面结构（固定，不随数据变）

| 区块 | 内容 |
|---|---|
| 页首 | 5 个 KPI：去重活跃 / 活跃日留存 D7 / 命中率 / 兑换笔数 / credits 免费占比 |
| Scale 规模 | 逐日表：活跃 · 新玩家 · Spin · 人均 · 兑换人数 · 兑换 Coins · RTP · 净消耗 |
| Funnel 变现 | 激活与兑换漏斗 · Credits 来源 · 单次 Spin 结果分布 |
| Retention 留存 | 活跃日留存 · 新玩家 cohort · 跨游戏对比 |
| Leaderboard 周榜 | 赛期（参与/渗透/结算/领奖率）· 主榜分数 |

**页面里没有任何文字判读**，全是数字和口径标签。要加结论另起文档，别往页面里塞。

图表配色用 dataviz 规范分类色板前三槽，深浅两色都过了对比度验证器。
浅色模式下绿色对背景只有 2.74:1，规范要求「可见标注**或**表格兜底」——
直接标注已按需求去掉，靠折叠数据表兜底，**那个表别删**。

---

## 改动指引

| 想改什么 | 改哪 |
|---|---|
| 窗口、各面板看几天 | `config.ci.env`（CI）/ `config.env`（本地） |
| 页面样式、图表配色 | `style.css` |
| 表格与图表生成逻辑 | `render.py` |
| 加新指标 | `fetch.py` 存进 `data.json` → `render.py` 读出来 |
| 跑的频率 | `.github/workflows/daily.yml` 的 cron |

---

## 已知口径坑

- **后台会回补历史数据**：同一已结束窗口隔天重读数字会变；当日数据在当天读会严重偏低
  （实测 09-29 当天读到活跃 23，次日读到 68）。所以 `WINDOW_END` 留空＝只取到昨天。
- **兑换两个口径不一致**：Redshift 的笔数对应后台的「尝试」而非「成功」（Coins 在发起时就扣），
  逐日表的笔数会略高于 KPI 里的成功数。差额核查过，原因是结算延迟与历史 SKU，**不是资损**。
- **后台地址**：`server-game.letskix.com` 的 **app 41013**（2026-11-17 起）。
  旧的 `-test` 域名 + app 41011 同数据、仍可用，但不再是默认；`-test` **不是**测试服，
  早年「`-test` 返回 401」的说法是会话问题看错了。登录路径的 app id 必须和 BASE 一致，否则 401。
- `spins` 接口 `limit` 上限是 **100**，传更大直接 400。
- `glory` 接口对不存在的赛期返回 `{"error":...}`，代码里已跳过。
- 单日 `summary` 对未成熟的留存返回 `0/0`，渲染层显示「—」而不是 0%。

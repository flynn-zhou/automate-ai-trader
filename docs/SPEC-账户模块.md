# SPEC · 账户模块（Account Mirror）

> 状态：设计稿 v2，待评审　|　日期：2026-12-01
> 前置已上线：`cancel_warrant.py`（`e25f1a5`）
> v2 新增：**§6 REST 兜底的守卫**、**§7 Web 账户数据流 UI**

## 0. 一句话

给系统一个**账户视角**：把「合约账户现在是什么样、刚才发生了什么」从
「每次决策现查一个标量」变成「一个持续同步、可同步读取、带归属的镜像」，
并让**所有对账户的操作**只从一扇门走，门后记账。

## 1. 为什么需要（三条现状，都是实测）

### 1.1 看不见真实事件

全仓库搜 `listenKey` / `ACCOUNT_UPDATE` / `ORDER_TRADE_UPDATE`：**零命中**。
没有 user data stream。

后果：用户在 App 上的手动挂单/撤单、充值、转账、资金费、强平，
系统**全都不知道**，只能等 5 分钟一次的轮询撞上
（`engine.py:2766`，`now_ms - last >= 300000`）。

实测：11-30 23:20 起，系统每 5 分钟写一条
`orders_foreign_ignored 交易所 2 张外来挂单未认领` —— 连续 90 分钟，
它知道有东西，但不知道是什么、也不会主动问。

### 1.2 账户数字全是无状态现查

| 方法 | 每次 HTTP | 失败返回值 | 消费方 |
|---|---|---|---|
| `LiveExecutor.position()` | `/fapi/v2/positionRisk` | 抛异常 | 对账、平仓 |
| `LiveExecutor.equity()` | `/fapi/v2/account` + `position()` | 抛异常 | `_step`、记账 |
| `LiveExecutor.available_margin()` | `/fapi/v2/account` | **`-1.0`** | 保证金闸 |
| `LiveExecutor.open_orders()` | `/fapi/v1/openOrders` | 抛异常 | 撤单、对账 |

没有缓存、没有事件、没有「账户当前状态」这个概念。
`available_margin()` 读失败返回 `-1.0`，调用方按「不够」处理 ——
**网络抖一下就被判成没钱**。

### 1.3 归属靠字符串前缀

`_reclaim_margin` / `_clear_foreign_orders` 判断「是不是我方的单」用的是
`client_id.startswith("AI-")`。

前缀是**我们自己写进请求里的字符串**，不是事实来源。它回答不了：
这张单是我为什么挂的？属于哪条计划？我撤过它吗？

## 2. 09:00 事故：这套缺失如何变成一个真实亏损

| 本地时间 | 事件 |
|---|---|
| 09:00:14 | 风险定仓只给出 0.0083 BTC，兜底改成 0.0200 →「实际风险 19.3U > 设定 8.0U」 |
| 09:00:14 | 保证金不足 5.36U < 54.22U → 撤用户单①`0.04@56423`（名义 2257U）→ 可用 63.23U |
| 09:00:15 | 降杠杆 39x→21x 被剩余挂单挡住 → 撤用户单②`0.03@56823` |
| 09:00:15 | 杠杆设成 21x，挂出 `SELL 0.02 @59640` |
| 10:10:47 | 空单成交 @59640 |
| 10:20:12 | 以 60310.10 平掉 → **毛亏 13.4U（权益 12.5%）** |

三个缺失同时咬合：
- **看不见**：不知道那两张单是用户的「意图」，只当成「占用」
- **没账本**：没有任何记录能回答「凭什么撤」
- **没通知**：撤了两张单，一条推送都没有

已修的部分见 §5.1（`CancelWarrant` + 风险超标红线，已上线）。
本 SPEC 解决剩下的根：**账户没有镜像、操作没有唯一入口**。

## 3. 目标 / 非目标

### 目标
1. 账户的**余额、可用、持仓、全部挂单**有一个持续同步的权威快照，决策侧**同步读、零 await**
2. 交易所上发生的**每一类真实事件**都被同步并落库（可回溯）
3. 每一张挂单的**归属**（我方 / 人工）、**意图**、**生命周期**可查
4. 系统对账户的**增删改查只有一个入口**，入口后记账
5. 「读不到」与「没有」严格区分

### 非目标
- **不改策略**：形态、止损、止盈、定仓口径一律不动
- **不做资金调度**：不自动划转、不自动补保证金
- **不接管人工仓的止损**（沿用用户裁决 C：用户管止损，系统管止盈）
- **不改回测**：回测走 `PaperExecutor`，不接镜像

## 4. 架构

```
                    ┌─────────────────────────────────────────┐
   Binance          │  ai_trader/account/                     │
   ─────────        │                                         │
   wss user stream ─┼─> stream.py  UserDataWS                 │
   (listenKey)      │      │  ACCOUNT_UPDATE / ORDER_TRADE_UPDATE
                    │      v                                  │
   REST 轮询 ───────┼─> poller   （永不停止，兜底全量快照）    │
   (30~60s)         │      │                                  │
                    │      v                                  │
                    │  mirror.py  AccountMirror               │
                    │    · snapshot()  同步读，零 await        │
                    │    · stale      独立状态（≠ 没钱）       │
                    │      │                                  │
                    │      ├──> ledger.py  OrderLedger        │
                    │      │      （归属 + 意图 + 生命周期）   │
                    │      └──> store.py  account_events 表   │
                    │                                         │
                    │  gateway.py  OrderGateway               │
                    │    create/cancel/amend/query            │
                    │    · 唯一入口 · 先记意图再执行           │
                    │    · 人工单撤单需 CancelWarrant          │
                    └─────────────────────────────────────────┘
                              │                    ^
                              v                    │
                     LiveExecutor（降为传输层）      │
                                                   │
                     DecisionEngine ──── 只读 snapshot()
```

### 4.1 一条铁律

> **镜像必须是「账户现在是什么样」的唯一答案。**

执行器的 REST 方法保留给两类调用方：**OrderGateway 下单**、**镜像的轮询兜底**。
任何决策**不许**自己再形成一份账户看法。否则就是
「同一概念两处计算」—— 本仓库 11 个静默缺陷里占 3 个。

## 5. 模块职责

### 5.1 `cancel_warrant.py`（已上线，`e25f1a5`）

`CancelWarrant` + `judge()`。撤人工单的授权凭证。判据三条，顺序即优先级：

1. 不差钱（`shortfall <= 0`）→ 不撤
2. 风险读不到 → 不撤（未知不是安全）
3. 本笔风险 > 设定上限 → 不撤（**红线**）

`RISK_EXCESS_TOLERANCE = 0.0`：兜底已经把超标让过一次，再给容差等于让两次。

两条撤销路径（保证金闸 / 降杠杆）都必须持有**已授权**凭证，
无凭证一律 `return 0`，一张不动。

### 5.2 `events.py` · 事件模型

```python
@dataclass(frozen=True)
class AccountEvent:
    seq: int              # 单调序号（落库排序用，不依赖时钟）
    ts: int               # 交易所事件时间（ms）
    kind: str             # 见下表
    payload: dict         # 原始字段裁剪后的副本
    raw: dict             # 交易所原文，只进库不进内存
```

| kind | 来源 | 触发 |
|---|---|---|
| `BALANCE_CHANGED` | `ACCOUNT_UPDATE.b` | 充值 / 提现 / 划转 / 资金费 / 手续费 |
| `POSITION_CHANGED` | `ACCOUNT_UPDATE.P` | 开仓 / 平仓 / 加减仓 / 强平 |
| `ORDER_NEW` | `ORDER_TRADE_UPDATE` | 新单（含**人工单**首次出现） |
| `ORDER_PARTIAL` | 同上 | 部分成交 |
| `ORDER_FILLED` | 同上 | 全成交 |
| `ORDER_CANCELED` | 同上 | 撤销（含系统撤 / 用户撤） |
| `ORDER_EXPIRED` | 同上 | 过期 / 被拒 |
| `LEVERAGE_CHANGED` | `ACCOUNT_CONFIG_UPDATE` | 杠杆变更 |
| `MARGIN_CALL` | `MARGIN_CALL` | 保证金预警 |
| `STREAM_GAP` | 本地 | 推流断开超过阈值（镜像置 stale） |

`ACCOUNT_UPDATE.reason` 必须原样保留：`DEPOSIT` / `WITHDRAW` / `ORDER` /
`FUNDING_FEE` / `TRANSFER` / `LIQUIDATION`。**「余额为什么变了」就靠它，
丢掉这个字段等于把最常被问的问题变成不可回答。**

### 5.3 `stream.py` · UserDataWS

参照 `market/ws.py` 的 `AggTradeWS`（aiohttp `ws_connect`、proxy 支持、
指数退避、生命周期事件）：

- `POST /fapi/v1/listenKey` → `wss://fstream.binance.com/ws/<key>`
- `PUT /fapi/v1/listenKey` 每 25 分钟续期（60 分钟过期）
- 收到 `listenKeyExpired` → 重新申请 + 重连（**不能拿旧 key 重试**）
- 断线 → 指数退避 1s→30s，每次重连**先补一次全量 REST 快照**
- 每次连接成功/失败都发 lifecycle 事件（看板可见）

### 5.4 `poller` · REST 兜底（永不停止）

本仓库的既有铁律（`market/ws.py` 开头）：

> WS 只做加速，REST 永远在跑，WS 断流自动降级且在看板上可见。

默认 **45 秒**一次全量快照（可配）。推流活着时它只做**一致性校验**；
推流断了它就是唯一数据源，此时镜像 `stale=True` 但**仍有内容**。

### 5.5 `mirror.py` · AccountMirror

```python
@dataclass(frozen=True)
class AccountSnapshot:
    ts: int
    balance: float          # 钱包余额
    unrealized: float
    equity: float
    available: float        # availableBalance
    open_order_margin: float
    positions: tuple        # (PositionView, ...)
    orders: tuple           # (OrderView, ...)  含人工单
    stale: bool
    stale_reason: str       # "" | "stream_down" | "poll_failed" | "never_synced"
```

- `snapshot()` **同步返回**，零 await、零 HTTP。决策侧直接读。
- `apply(event)` 变更状态 + 递增 `seq` + 追加事件
- `stale` 是**独立状态**：读不到 ≠ 没有。这是修 §1.2 里那个
  「`-1.0` 被当成没钱」的直接手段。
- 提供 `snapshot_age_ms()`；超过阈值（默认 120s）自动置 stale

### 5.6 `ledger.py` · OrderLedger —— 归属的唯一口径

```python
@dataclass(frozen=True)
class OrderRecord:
    client_id: str
    origin: str            # "SYSTEM" | "MANUAL"
    purpose: str           # 开仓 / 止盈 / 止损 / 降杠杆 / 人工
    thesis_id: str         # 属于哪条计划（人工单为空）
    created_ts: int
    observed_ts: int       # 人工单：首次被发现的时刻
    status: str
    events: tuple          # 生命周期
```

**归属判定（换掉字符串前缀）：**

| 条件 | 归属 |
|---|---|
| `client_id` 在 ledger 里 | `SYSTEM` |
| 交易所上有、ledger 里没有 | `MANUAL`（记 `observed_ts`） |

- `AI-` 前缀降级为**辅助线索**，永不单独作判据
- 判据只有一句：**「我记不记得自己发过这张单」**

理由：前缀是请求里我们自己写的字符串，第三方工具、历史遗留、
手写脚本都可能撞上；而「我的账本里有没有」是事实。

**重启恢复**：ledger 落库，重启后先读本地全部 `SYSTEM` 记录，
再拉一次交易所全量挂单做差集 —— 差集里的都标 `MANUAL`。
**这样重启前人工挂的单不会被认成自己的。**

### 5.7 `gateway.py` · OrderGateway —— 唯一入口

```python
class OrderGateway:
    async def create(intent) -> Result       # 挂单
    async def cancel(client_id, warrant) -> Result
    async def amend(client_id, price) -> Result
    async def query(client_id) -> OrderView
```

每个动作**四步**，顺序不可换：

1. 写**意图流水**（`state=PENDING`，含参数与理由）
2. 调 `LiveExecutor`（传输层）
3. 写**结果流水**（`state=OK/FAILED` + 交易所返回 + 错误码）
4. 更新镜像 / ledger

**为什么意图和结果分两行**：进程在 2 与 3 之间崩掉时，
「想做但不知道做成没」是**可观测**的。合并成一行就变成
「没有记录」和「没做成」无法区分 —— 那是 11-24 那 15 条幽灵动作的同族。

**撤单闸**：
- `origin == MANUAL` → 必须有 `CancelWarrant(granted=True)`，否则抛 `ManualOrderProtected`
- `reduce_only == True` → 永不允许通过保证金理由撤（只能由持仓逻辑撤）
- 每次撤销都 `_push`（不节流）

**只有 gateway 能调 `LiveExecutor.place_order / cancel_order`**，
用测试钉死（AST 检查：除 gateway 外无人调用）。

## 6. REST 兜底的守卫（v2 新增）

> 用户的质疑（2026-12-01 原话）：
> 「REST 兜底（永不停止）是不是要守卫，否则断了都不知道！」

对，而且这是整份设计里最该补的洞。**「永不停止」只是一句愿望，
没有任何东西保证它真的在转**；而它是最后一层数据来源 ——
它静默失效意味着系统拿着一个越来越旧的账户视图继续做决定，
比没有兜底更危险，因为它给人一种"还有兜底"的错觉。

### 6.1 三类失效，三种表现，必须三种判据

这是本节的核心。它们的表现完全不同，用同一套判据必然漏掉两类：

| # | 失效形态 | 表现 | 判据 | 为什么别的判据抓不到 |
|---|---|---|---|---|
| 1 | **task 崩了** | `asyncio.Task` 已结束 | `task.done() is True` | 只看「最后成功时间」要慢一个大周期才报 |
| 2 | **task 活着但卡住** | await 永不返回，`done()` 为 False | `now - last_ok_ts > 3×interval` | 看 `task.done()` 永远是 False |
| 3 | **数据陈旧**（HTTP 200 但没更新） | 请求成功，字段不变 | `now - data_ts > stale_threshold` | 看 HTTP 码永远通过 —— **最隐蔽的一类** |

**第 3 类最容易被忽略**：`/fapi/v2/account` 返回 200、字段齐全、解析正常，
但如果交易所侧数据管道卡住，我们拿到的是一个「成功的旧值」。
判据必须是**数据自带的时间**，不是我们的请求时间。

### 6.2 新鲜度判据（三条都要过）

```python
def is_fresh(now, last_ok_ts, data_ts, interval, stream_ok):
    if last_ok_ts <= 0:
        return False, "never_synced"       # 从没成功过，不能说"还好"
    if now - last_ok_ts > 3 * interval:
        return False, "poll_timeout"       # 抓形态 2
    if now - data_ts > STALE_AFTER_MS:
        return False, "data_old"           # 抓形态 3
    if not stream_ok and now - stream_last_ts > STREAM_STALE_MS:
        # 推流断但轮询正常：**不是 stale**，只是降级。
        # 单独区分，否则"推流抖一下"和"账户失联"看起来一样，警报失去分级意义。
        return True, "stream_degraded"
    return True, ""
```

### 6.3 `watchdog.py` · LoopGuard

独立 task，每 **10 秒**跑一次：

| 检查 | 动作 |
|---|---|
| `poller_task.done()` | 取出异常 → `LOOP_DIED` → **重启 poller** → 推送 CRITICAL |
| `now - last_ok_ts > 3×interval` | `stale=True, reason=poll_timeout` → 推送（节流 5 分钟） |
| `consecutive_fail >= 3` | 指数退避 45→90→180→300s（上限 300）→ 推送一次 |
| `stream` 断开 > 60s | `reason=stream_down`（不改 stale 判定，见 6.2）→ 重连 |
| 有新事件 | 推 Web hub（§7.5） |

**任何 task 都必须包在 wrapper 里**：

```python
async def _supervise(name, coro_fn):
    while True:
        try:
            await coro_fn()
        except asyncio.CancelledError:
            raise
        except BaseException as e:        # 连 SystemExit 都不许悄悄带走
            logger.critical("[账户] %s 异常退出：%s", name, e, exc_info=True)
            db.log_risk("account_loop_crashed", "%s: %r" % (name, e))
            mirror.mark_stale("loop_crashed")
            push("【账户】%s 已崩溃并重启" % name, repr(e)[:300])
        await asyncio.sleep(1)            # 重启要节流，防原地打转
```

### 6.4 谁看 watchdog？—— 决策循环

watchdog 自己也会死。**用唯一确定在跑的循环去看它**：
`DecisionEngine._step()`（每 3 秒一次；它跑不动则整个系统已经停了，
那是另一个更明显的问题）。

```python
# engine._step() 里，独立于任何策略分支
if self.account is not None:
    beat = self.account.loop_beat_ts()
    if beat > 0 and now_ms - beat > 60_000:
        logger.critical("[账户] 账户循环已静默 %ds", (now_ms - beat) // 1000)
        self.db.log_risk("account_loop_silent", "静默 %d ms" % (now_ms - beat))
        self._push("【账户】同步循环静默",
                   "已 %ds 没有心跳" % ((now_ms - beat) // 1000),
                   key="account_loop_silent", min_gap_s=1800)
```

信任链三层递进，每层由上一层守：

```
stream ─┐
        ├─> mirror ──> 决策（只读）
poller ─┘        ^
                 │
        watchdog ┴─ 守 stream + poller
             ^
             │
        决策循环 ── 守 watchdog（它自己由 systemd 守）
```

### 6.5 心跳落库：让「断了」在库里留下一个空档

每 60 秒写一条 `LOOP_HEARTBEAT`：

```json
{"poller_ok": 41, "poller_fail": 0, "stream_events": 312,
 "stream_reconnects": 0, "stale_ms": 0, "last_ok_age_ms": 1200}
```

为什么落库而不是只写日志：**日志会轮转，DB 不会**。
复盘时要回答「那段时间到底同没同步」只能靠这张表；
而心跳的**时间空档本身就是证据** —— 不用任何额外告警就能看出
「12:00 到 12:47 之间没有任何心跳」。

### 6.6 stale 时决策怎么办（不对称，与 INV-3 同构）

守卫最终要落在判决上。**不是一刀切拒单**：

| 决策类型 | stale 时 | 理由 |
|---|---|---|
| **开仓 / 加仓** | **拒绝** | 拿旧账户视图开新风险 = 明知故犯 |
| **平仓 / 止损 / 止盈** | **放行** | 宁可拿稍旧的价平仓，也不能不平；不平是无限风险 |

与边界模块既有原则完全同构：`block only risk-increasing`，
`reduce_only=True` 永不被拦。

拒绝文案必须区分「没钱」和「不知道」：

```
可用保证金 52.72U < 需要 54.10U                          ← 真的不够
账户状态过期 187 秒（轮询超时，最后成功 12:47:03）        ← 不知道
```

两句混成一句「保证金不足」，下次排查会一路追错方向 ——
这正是 `available_margin()` 返回 `-1.0` 那个设计的原罪。

### 6.7 告警分级

| 级别 | 触发 | 通道 |
|---|---|---|
| INFO | 恢复（stale→fresh、loop 重启成功） | 推送一次 |
| WARNING | `stale` 且决策正在依赖它 | 推送，节流 30 分钟 |
| ERROR | `stale` 持续 > 10 分钟 | 推送，节流 30 分钟 |
| CRITICAL | `LOOP_DIED` / `LOOP_SILENT` | 立即推送，不节流 |

**恢复也要推。** 只报故障不报恢复，人无法判断该不该继续关注 ——
这是告警系统最常见的半截工程。

### 6.8 不做什么

- **不自动重启进程**：那是 systemd 的职责，域重叠会产生两个写者
- **不用旧值填充 stale 的镜像**：宁可拒绝开仓，不可拿旧数据开仓
- **不把 `stream_degraded` 当 `stale`**：降级与失联是两个事实

## 7. Web 账户数据流 UI（v2 新增）

### 7.1 设计立场

用户的三个要求：**视角放大**（要全景不是列表）、**别做常规 UI**、
**数据流形式**；同时「所有事情都必须如实同步展示」。

这带来一个真实张力：**炫酷 ↔ 如实**。视觉化天然是近似的，而「如实」要求精确。
所以不做「炫酷的表格」这种折中，而是**分成两层，各司其职**：

- **视觉层**（主体，占满屏）：数据流场 —— 一眼看清账户此刻的**形状**
- **证据层**（底部抽屉）：等宽文本事件带 —— 一行不差，可搜索可回溯

> **硬约束**：视觉层可以粗略，证据层必须精确。
> 屏幕上任何一个视觉元素，都必须能点开看到它的原始字段。

### 7.2 视觉概念：「账户流场」

不是仪表盘，是一个**活着的场**。深色、全屏、无卡片、无表格。

```
┌──────────────────────────────────────────────────────────────┐
│  EQUITY 106.94 ┃ AVAIL 52.72 ┃ STALE 0s     [60s 事件密度柱] │
│                                                              │
│              ╭──────────╮                                    │
│         ⬤    │  ◎ 核心  │      ⬤  ← 人工单轨道（琥珀·双环）  │
│              ╰──────────╯                                    │
│        ⬤  ← 我方挂单轨道（冷青·带尾迹）                       │
│                                                              │
│    ←─ 事件河流（每类事件一条光条，向左流过，8~12s 淡出）──→  │
│                                                              │
├──────────────────────────────────────────────────────────────┤
│ 11:20:31.442  BALANCE_CHANGED  reason=FUNDING_FEE  −0.0412U  │  ← 证据层
└──────────────────────────────────────────────────────────────┘
```

**层 0 · 场底**　深色径向渐变 + 极低对比度网格。一层缓慢流动的粒子噪声
代表「时间在走」。`stale` 时：网格抖动、饱和度抽走 40%、边缘红色脉冲环。

**层 1 · 核心（权益）**　中心偏左的发光球体。
- 半径 ∝ `log(equity)` —— 线性会让小幅波动看不出来，
  对数才让「106.94 → 104.2」肉眼可见
- 内核流体噪声亮度 ∝ `available / equity`
- 外圈细环 = 权益过去 60 秒的轨迹
- 余额变化 → **冲击波**（0.6s 衰减环）：充值/盈利向外扩散（青），
  提现/手续费/亏损向内收缩（琥珀）

**层 2 · 轨道（挂单）**　每张挂单是椭圆轨道上一颗光点。
- **我方单**：冷青，带运动尾迹
- **人工单**：**琥珀 + 双环**，轨道固定在核心**外侧**
  —— 视觉上明确「这是你的领域，我不进去」
- 轨道半径 ∝ `名义 / 权益`（杠杆化程度）
- 角度 = 距成交的百分比（越接近成交越靠内）
- 撤单 → 光点被吸入核心并消失；成交 → 炸成粒子

**层 3 · 壳（持仓）**　有仓时核心外裹一层弧壳。
厚度 ∝ 仓位占权益比例；颜色随浮盈浮亏青→红连续过渡；
壳上一条移动刻度 = **爆仓距离**，低于阈值时壳闪烁并发出警告弧。

**层 4 · 事件河流**　右侧向左飘的事件光条。
- 宽度 ∝ 金额/数量；颜色按 `kind`：余额=青、挂单=蓝紫、成交=白、
  撤单=琥珀、强平=红、心跳=暗灰（近透明）、stale=灰噪
- **不是装饰**：悬停任意光条 → 展开精确文本
  （时间、kind、reason、金额、client_id、seq）
- 最右沿一根细柱 = 过去 60 秒每秒事件数（密度刻度）

**层 5 · 证据带**　底部等宽文本带。默认收起到 1 行（最新一条）；
`L` 或点抽屉展开到 40% 高度：完整事件、可搜索（kind / client_id / 金额）、
可复制、可回溯。**这一层是「如实」的唯一承载。**

### 7.3 交互

| 操作 | 效果 |
|---|---|
| 拖拽 | 平移视角 |
| 滚轮 | 缩放（从「场」缩到「核心」细节） |
| `空格` | 冻结画面（数据继续进，视觉定住便于观察） |
| 点核心 | 展开权益曲线（60s / 5m / 1h / 24h） |
| 点轨道光点 | 侧滑出该单完整生命周期（`order_ledger` + `account_events`） |
| `L` | 展开/收起证据带 |
| `F` | 全屏 |

### 7.4 抗「炫技而无用」的四条硬约束

这四条要进代码评审清单，否则三个月后它就是一个没人看懂的装饰：

1. **任何视觉元素必须映射到一个真实字段**，不许有纯装饰动画
2. **证据带是准确性的唯一真相**；视觉层可粗略，文本层必须精确
3. **性能降级**：fps < 30 自动关粒子噪声、减尾迹、粒子上限 800→300
4. **色盲可用**：每个颜色编码同时给形状/位置编码
   （我方=内侧+尾迹，人工=外侧+双环；盈利=向外，亏损=向内）

### 7.5 技术选型与数据通道

**不引入新框架、不引入 WebGL 依赖** —— 与现有原生 JS 栈一致：

- 渲染：**Canvas 2D**（原生），`requestAnimationFrame`
- 数据：新增 WS 端点 **`/ws/account`**，复用 `BoardServer` 已有的鉴权与心跳
  （`ws_server.py:28`）
- 账户模块自己的 `hub`（**不复用 `feed.hub`** —— 行情与账户是两种频率、
  两类订阅者，混一个通道会让看板客户端收到用不上的高频道消息）
- 前端环形缓冲保留最近 **2000 条事件**
- 通道消息：

```json
{"type":"account_hello",    "snapshot":{...}, "recent":[...50 条]}
{"type":"account_snapshot", "snapshot":{...}}        // stale 变化时推
{"type":"account_event",    "event":{...}}           // 每来一条推一条
{"type":"account_beat",     "ts":..., "stats":{...}} // 10s 一次
```

- Flask 侧新增 `GET /account`（页面）与
  `GET /api/account/events?since=<seq>`（回溯，证据带搜索用）
- 模板：`templates/dash_account.html` + `static/account.js` + `static/account.css`

### 7.6 「如实」怎么被验证

- **回放**：把 09:00:14–15 那 6 条真实事件灌进通道，断言
  ① 两张人工单在 UI 数据层都是 `MANUAL`（不是靠前缀）
  ② 撤单事件带 `warrant` 摘要
  ③ 视觉层与证据层的 `seq` 集合完全一致（不许视觉层漏事件）
- **一致性断言**：UI 收到的 `seq` 序列必须无空洞；有空洞立即在证据带
  插一条红色 `[GAP seq 1231→1238]` —— **漏事件也要被看见**
- **stale 演练**：kill 掉 poller，UI 必须在 4 秒内进入 stale 视觉态

## 8. 数据表
```sql
-- 我方单的权威登记簿
CREATE TABLE IF NOT EXISTS order_ledger (
    client_id   TEXT PRIMARY KEY,
    origin      TEXT NOT NULL,        -- SYSTEM / MANUAL
    purpose     TEXT NOT NULL,        -- 开仓/止盈/止损/降杠杆/人工
    thesis_id   TEXT DEFAULT '',
    symbol      TEXT NOT NULL,
    side        TEXT NOT NULL,
    otype       TEXT NOT NULL,
    qty         REAL NOT NULL,
    price       REAL DEFAULT 0,
    stop_price  REAL DEFAULT 0,
    reduce_only INTEGER DEFAULT 0,
    status      TEXT NOT NULL,
    created_ts  INTEGER NOT NULL,
    observed_ts INTEGER DEFAULT 0,    -- 人工单首次发现时刻
    updated_ts  INTEGER NOT NULL,
    raw_json    TEXT
);

-- 账户事件流水（只追加，永不更新）
CREATE TABLE IF NOT EXISTS account_events (
    seq        INTEGER PRIMARY KEY AUTOINCREMENT,
    ts         INTEGER NOT NULL,
    kind       TEXT NOT NULL,
    client_id  TEXT DEFAULT '',
    reason     TEXT DEFAULT '',       -- ACCOUNT_UPDATE.reason 原样保留
    payload    TEXT NOT NULL,
    raw        TEXT
);
CREATE INDEX IF NOT EXISTS idx_acct_ev_ts ON account_events(ts);

-- 操作意图/结果双行（gateway 用）
CREATE TABLE IF NOT EXISTS order_ops (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    intent_id  TEXT NOT NULL,         -- 同一次操作的意图与结果共用
    stage      TEXT NOT NULL,         -- PENDING / OK / FAILED
    action     TEXT NOT NULL,         -- create / cancel / amend
    client_id  TEXT DEFAULT '',
    ts         INTEGER NOT NULL,
    detail     TEXT DEFAULT '',
    raw        TEXT
);
```

与现有表的关系：
- `working_orders` → 保留为 **`order_ledger` 的视图**，不再独立写入。
  （两套写入口就是两套真相，这个仓库已经因此栽过。）
- `orders` / `fills` / `trades` → **不动**。它们是记账与统计口径，
  与账户镜像是两个不同的问题，不要合并。

## 9. 系统兼容方案（分四期，每期可独立上线与回滚）

### 第 1 期 · 影子镜像 + 守卫 + 账户 UI（只读，不改任何判决）

**改动**
- 新增 `ai_trader/account/`（events / stream / poller / mirror / watchdog / store）
- `main.py` 启动独立 asyncio task，**与决策循环异步**
- **§6 三层守卫**：poller 带新鲜度判据、watchdog 守 poller+stream、
  决策循环守 watchdog 心跳、`LOOP_HEARTBEAT` 落库
- **§7 账户 UI**：`BoardServer` 增加 `/ws/account`、Flask 增加 `/account`、
  `templates/dash_account.html` + `static/account.js` + `static/account.css`
- 决策侧**完全不动**，仍走现有 REST

**为什么 UI 放在第 1 期**：UI 只读「镜像快照 + 事件流」，而这两样正是
本期产出；且它同时是**最好的验收工具** —— 守卫是否真的在工作、
事件是否真的同步，人眼一眼就能看见，不用去翻日志。

**并行校验（本期核心产出）**
每 45 秒比对：镜像的 `available / equity / 持仓 / 挂单集合`
vs `LiveExecutor` 的 REST 结果。不一致写 `account_divergence` + 告警。

#### 第 1 期补完（2026-12-01）：硬停上墙 + 人工单纳管

用户当天提了两个要求，都指向同一件事：**账户页要成为「我现在能不能交易」
的唯一入口**。

**① 硬停后的状态放在 web 端显眼的位置**

在此之前，硬停只出现在飞书通知（会滚走）和 `/api/guard`（要另外去敲）。
用户是**通过交易停摆**才发现自己被硬停的 —— 一个能停掉整个系统的状态，
却只能靠「感觉不对劲」来发现。

| 位置 | 内容 | 为什么必须在这里 |
|---|---|---|
| `account_hello` 首帧 | `guard` 全量状态 | 节拍只在队列空闲时发，开仓多时可能很久不空闲 |
| `account_beat` 每拍 | `guard` **直接赋值** | 硬停是状态、会解除；合并/取 max 会让解除后横幅一直挂着 |
| `/api/account/state` | `guard` | HTTP 兜底（WS 断了也能看到） |
| 页面顶部红带 | 停/未停、kind、原因、自何时起、已停多久、能否自动解除、解除方式 | 排在 stale 带**之上**（z-index 12 vs 6），并把 HUD 推下去 |

布局要点：`refreshHud()` 每 200ms 跑一次，横幅挂在它里面 ——
硬停是**持续状态**，只画一次的话，人错过那一瞬间就再也看不见，
而屏幕上的数字会继续正常跳动，看起来一切正常。

缺失即告警：`guard_status()` 读不到时返回 `known=False`，横幅显示「未知」，
**不是** `halted_hard=False`。后者等于拿「我没有数据」冒充「系统没停」。

**② 交易所上的未留痕单要同步进系统**

用户原话：「那是我挂的，你要把我的单子同步进系统，我回头会撤单再挂单」。

`verify_invariants()` 现在把「交易所上有、账本里没有」的单登记成
`origin=MANUAL`，并写一条 `ORDER_ADOPTED_MANUAL` 事件。

**红线：不能登记成 `SYSTEM`。** `ledger_ids()` 只返回 `SYSTEM`，
它就是全系统的归属判据；登记成 SYSTEM 等于把用户的单认成自己的，
系统从此会以主人的身份去撤它、改它 —— 比看不见更危险（§13.2 裁决 C）。

登记之后：
- 它**仍然不是我方单** —— 撤它照样要 `CancelWarrant`，止损照样不动用户的
- 但它进了系统视野：能查、能显示、能算占用、能被一致性判据看见
- `drift_unknown` 归零（不再是噪音），`stats["manual_orders"]` 报张数
- 用户撤单重挂后，下一轮自动跟上（幂等：已在账本里的不会重复登记）


**验收**
- 连续 24 小时零分歧（`account_divergence` 计数为 0）
- App 上挂/撤单，5 秒内 UI 出现对应光条，`account_events` 有对应行
- 手动转账 → `BALANCE_CHANGED` 带正确 `reason`
- **kill 掉 poller → 4 秒内 UI 进入 stale 视觉态 + 推送 WARNING**
- **kill 掉 watchdog → 60 秒内决策循环报 `LOOP_SILENT` 并推送 CRITICAL**
- **让 poller 拿到 200 但数据不更新 → 触发 `data_old`**（形态 3 专属用例）
- 断网 60 秒 → stale → 恢复后自动追平，零分歧，且**恢复也有推送**
- UI 的 `seq` 无空洞；人为丢一条 → 证据带出现红色 `[GAP]`

**回滚**：删掉那个 task 与两个路由，决策路径一行未改。

### 第 2 期 · 接管读取（决策改读镜像）

**改动**
- `engine.py` 4 处现查改读 `mirror.snapshot()`：
  `_reconcile_positions`（1907）、`_step` 的 `equity()`（2699）、
  `_gate_pending_margin` 的 `available_margin()`、`_reclaim_margin` 的 `open_orders()`
- `-1.0` 语义废除：改由 `snapshot.stale` 表达
- **§6.6 不对称策略落地**：stale 时**拒开仓、放行平仓/止损**
- `equity()` 保留为**记账专用**（记账要权威价，不能让缓存污染）

**验收**
- 全量测试绿 + 变异门禁全抓住
- 影子分歧仍为 0（读的换成了同一个数，结果必须逐字一致）
- 断网时：保证金闸按 `stale` 拒单并写明「账户状态过期 187 秒（轮询超时）」，
  **不再**说成「余额不足」
- 断网时：**止损/平仓仍然执行**（不对称策略必须验到，否则是最危险的回退）

**回滚**：改回调 REST，一处一个 commit。

### 第 3 期 · 接管操作（OrderGateway）

**改动**
- 所有 `place_order` / `cancel_order` 改走 gateway
- `order_ledger` 上线；`working_orders` 退化为视图
- 归属判定切到 ledger（`AI-` 前缀降为线索）
- 撤人工单必须持 `CancelWarrant`（已在 `e25f1a5` 落地，此处只是换入口）
- AST 门禁 `tests/test_account_single_source.py`

**验收**
- 人工单永不因「不是 AI- 前缀」被误判（有专门变异）
- 重启后人工单仍被正确标 `MANUAL`（重启恢复测试）
- 每一次 create/cancel 都能在 `order_ops` 里找到 PENDING→OK/FAILED 两行
- UI 上点轨道光点能侧滑出该单完整生命周期

#### AST 门禁的实际形态（2026-12-01 落地时修正了原方案）

原方案写的是「除 gateway 外无人直接调 `LiveExecutor.place_order/cancel_order`」。
落地时发现这个提法**守不住真正的问题**，也守不住它自己：

1. **它守不住它想守的东西。** 网关是**包装器**，`engine.ex` 本身就是 gateway，
   于是 `self.ex.place_order(...)` 在语法上永远是「调 gateway」——
   静态检查无法区分「调的是网关还是裸执行器」。而这条规则的**全部价值**
   本来是「防止有人绕过网关」，绕过的写法（`raw_ex.place_order(...)`）
   在 AST 上与合法写法长得一模一样。一条只能靠变量名判断的门禁，
   通过与否取决于给人起名的习惯 —— 和「归属靠 `AI-` 前缀判断」是同一个错误。

2. **真正会退化的不是调用点，是判据。** 网关已经在 `main.py` 装一次就
   永久生效（`__getattr__` 之外的那几个方法必然穿过）。会再次长出来的是
   **归属判据**和**账户视图的第二个来源** —— 09:00 事故正是这两样。

所以实际落地的是三条**可以静态判定**的规则：

| 规则 | 内容 | 为什么能静态判定 |
|---|---|---|
| 1 | 归属判定（`startswith`）只允许在 6 个写明理由的位置 | 参数不是字面量也算命中——判据藏在形参里也逃不掉 |
| 2 | `available_margin` 只允许 3 个位置引用 | 一次 `Attribute` 访问即可判定，不需要类型推断 |
| 3 | `classify_delta` / `split_own_orders` 的**生产调用**必须注入 `is_ours` | 守的是「改造有没有真正落地」，防「函数支持了但调用点没传」 |

第 1 条规则刻意**从宽**：只要 `startswith` 的参数不是字符串字面量就算命中。
因为这个仓库真出现过 `cid.startswith(prefix)` 而
`LEGACY_CLIENT_PREFIX` 里连 "AI" 这两个字母都没有——任何「按名字猜」的
启发式都会放过它。

允许清单**双向校验**（命中的必须在清单里；清单里的必须仍命中），
否则清单会腐烂成一堆不存在的名字，而新违规照样通过。

门禁自身也有反向测试：喂它合成的脏代码，必须红。
一条只会在干净代码上通过的门禁，和一条什么都不查的门禁无法区分。

#### 第 3 期补完（2026-12-01 接入审查）：6 处缺陷 + 第 4 条规则

上线后的接入审查（组件 + 调用链双向）发现**模块本身闭环了，接入没闭环**。
6 处缺陷有一个共同特征：**单元测试全绿，生产里那层保护根本没接上**。

| # | 缺陷 | 后果 | 修法 |
|---|---|---|---|
| 1 | `main.py` 用**原始 executor** 构造网关，覆盖了 `engine.ex` | 生产边界代理被整个挤掉：KILL / 50× / 60% 全部失效 | 改包 `engine.ex`；加**装配链启动断言**（找不到边界就拒绝启动） |
| 2 | `engine._is_ours()` 调 `self.account.ledger_ids()`，而 `AccountService` 没有这个方法 | `AttributeError` 被 `except` 吞掉 → `ids=None` → 退回前缀。**第 3 期从未生效** | 加一行委托；新增**第 4 条门禁** |
| 3 | `order_ledger.status` 只在网关写一次，推流成交从不回写 | 成交后账本永远 `NEW`（幽灵活单），回溯工具报错 | `on_stream_message` 回写；只改状态、只对已有行 |
| 4 | `gateway` 读 `self._thesis_hint`，全仓零写入点 | 账本 `thesis_id` 永远为空，重复挂单判定无从判起 | 改成显式参数，由调用方传 |
| 5 | `reconcile_live()` 早于网关挂载；`executor.set_leverage` 握原始对象 | 启动阶段动作不留痕；改杠杆绕过网关与边界 | 对账后置；改走 `engine.ex` |
| 6 | 网关不执行 SPEC §5.7 撤单闸 | 第三个撤单调用点会静默绕过红线 | 网关补凭证闸（只留痕→也判权限） |

**第 4 条规则：委托调用的方法必须在真实类上存在。**

前三条规则的共同盲区是「默认被调用的东西一定存在」。而缺陷 #2 正好是
那个假设不成立：一次 `hasattr` 就能发现，但没人问过。所以新增
`test_委托调用的方法在真实类上真的存在` —— 扫 `self.account.X` /
`self.ex.X`，把 X 拿到 `AccountService` / 执行器各实现类的 AST 方法表
里查。反向验证：把 `ledger_ids` 改名，这条门禁立刻红（实测 2 条失败）。

**缺陷 #1、#2 为什么测试没抓住**：`test_account_decision.py` 的测试替身
**自己定义了 `ledger_ids`** —— 替身比生产多一个能力。这与「测试比生产
更宽松」是同一族失效，只是方向相反（更宽松会假绿，更多能力也会假绿）。
现在 `tests/test_account_gateway_wiring.py` 刻意用**真实类**（真 store、
真 gateway、真 boundary），不用替身。

#### 一致性判定层（`account/consistency.py`，2026-12-01 新增）

用户要求：

> 「账户模块对系统请求过来的操作要有清晰的认知，比如你当前没有单子挂着，
>   系统请求撤单之类的……你要有矛盾的判断结果出来，已经挂了一单，
>   再审挂一单之类的。」

改造前的网关是**不问事实的转发器**。最典型的一例：撤一张根本不存在的
单，`LiveExecutor.cancel_order` 查不到就 `return True`（「目的已达成」），
引擎随即记「已撤单」——**账本说撤了，其实什么也没发生**。

三条硬规则：

1. **拦的前提是「事实明确地说不行」，不是「说不清」。**
   用户接受方案时提醒「这里容易出 bug，导致下单不成交」——那就是
   **误拦**。漏拦的代价是多挂一张单（还有名义额、单仓门、保证金闸兜着），
   误拦的代价是策略**失去成交**且无从告警。所以 `DUP_THESIS` 必须
   账本**和**交易所双源确认才拦；只有账本说活 → 放行并记漂移。
2. **减风险的请求永远可达。** `reduce_only` / 带 `stop_price` 的单
   不问不拦（除两条红线：撤人工单无凭证、以保证金理由撤保护单）。
3. **说不清时方向不对称。** 陈旧是「已知的坏状态」→ 增风险拦；
   判据自己抛异常是「不知道自己不知道」→ **放行**（一次判据 bug
   不该让整个系统停止成交）。

判定码：`BAD_ARGS` / `STALE_VIEW` / `DUP_CLIENT_ID` / `DUP_THESIS` /
`REVERSE_OPEN`（只警告，反手是设计内动作）/ `NO_SUCH_ORDER` /
`ALREADY_GONE` / `MANUAL_NO_WARRANT` / `REDUCE_ONLY_CANCEL` /
`LEVERAGE_BUSY`。

★ `NO_SUCH_ORDER` 与 `ALREADY_GONE` 必须分开，且**措辞不同**：
前者是矛盾（账本与交易所都没有这张单），后者是目的已达成（本来就不在）。
同一句「已撤单」不能同时表达两种事实。

配套的两条闭环：
- **账本状态机闭合**：推流成交/撤单回写 `order_ledger.status`
  （只改状态、只 UPDATE 不 INSERT —— 归属是「我记不记得自己发过」，
  不是「我见过它成交」）。
- **周期性漂移扫描**：每轮轮询后比「账本活单集」与「交易所挂单集」，
  `ghost`（账本多）/ `unknown`（交易所多）落成 `LEDGER_DRIFT` 事件。
  逐个请求校验只能发现「这一次请求不对」，发现不了「我对整个账户的
  认知已经错了」。

### 第 4 期 · 回溯工具与看板深化

- 一条命令回溯某张单：`python tools/acct_trace.py <client_id>`
  → 归属、意图、全部生命周期事件、经手的 warrant
- UI：权益多尺度曲线、事件密度热力图、按 client_id 过滤证据带
- `account_divergence` / `LOOP_*` 进告警

## 10. 防「两个口径」的机制（这一节比架构更重要）

本仓库的静默缺陷全部长在「处与处之间」。这个模块新增三个新概念
（镜像、账本、网关），每个都是一个可能长出第二个口径的地方。所以：

1. **镜像 vs REST 的分歧是常驻断言**，不是一次性测试（第 1、2 期）
2. **归属判定只有 `ledger.is_mine()` 一处**，`AI-` 前缀只是它内部的一条线索
3. **`order_ops` 的意图/结果双行**让「做了但没记」和「记了但没做」都可见
4. **AST 门禁**：除 gateway 外无人调 `place_order/cancel_order`；
   除 mirror/poller 外无人调 `position/equity/open_orders`
5. **变异门禁**：每一条新判据都要有「删掉它对应测试立刻红」的证明

## 11. 验证方案

| 层 | 手段 | 证明什么 |
|---|---|---|
| 单元 | 事件解析（用交易所真实报文样本） | 字段没读错 |
| 单元 | 归属判定（我方/人工/重启后/第三方前缀） | 不靠字符串 |
| 端到端 | FakeBinance + 真 gateway + 真 mirror | 一次挂单走完全链路且落库 |
| 端到端 | 断流 → stale → 恢复 | 「读不到」不被当成「没有」 |
| 回放 | 09:00:14–15 真实事件序列 | 红线拦住；人工单一张未撤 |
| 变异 | 每条判据删掉 | 测试真的在守 |
| 影子 | 24h 零分歧 | 镜像与 REST 同源同值 |

## 12. 风险清单

| 风险 | 后果 | 处置 |
|---|---|---|
| 推流漏事件 | 镜像与真实账户漂移 | REST 轮询永不停止；分歧常驻校验 |
| **轮询自己静默失效** | 拿越来越旧的视图做决定 | §6 三层守卫 + `data_old` 判据 + 心跳落库留下的空档 |
| **watchdog 也死** | 无人守兜底 | 决策循环看它的心跳（§6.4） |
| listenKey 失效 | 推流断 | 25 分钟续期 + `listenKeyExpired` 重新申请 |
| 镜像成为第二个真相 | 两个口径 | 第 1/2 期分歧计数必须归零才准进下一期 |
| 第 2 期读缓存导致风控变钝 | 止损/保证金判错 | 记账仍走 REST；站稳 120s 阈值；**stale 时拒开仓、放行平仓** |
| 重启丢内存态 | 人工单被误认成我方 | ledger 落库 + 重启差集 |
| 余额变更漏同步 | 可用余额算错 | `ACCOUNT_UPDATE.reason` 原样落库，逐笔可查 |
| **UI 变成炫技装饰** | 没人看懂，失去价值 | §7.4 四条硬约束进评审清单 |

## 13. 工作量估计

| 期 | 内容 | 估时 |
|---|---|---|
| 1 | events / stream / poller / mirror / watchdog / store + 分歧校验 | 3 天 |
| 1 | Web 数据流场 UI（Canvas 2D + `/ws/account` + 证据带） | 2~3 天 |
| 2 | 决策侧改读镜像 + stale 不对称策略 | 1 天 |
| 3 | ledger / gateway / 归属切换 + AST 门禁 | 2 天 |
| 4 | 回溯工具 + UI 侧滑与曲线 | 1 天 |

合计约 **9~10 天**。前置已就绪：`CancelWarrant`（`e25f1a5`，已上线）。

## 附：部署检查清单（2026-12-01 实际吃过一次）

部署被漏掉的不是代码，是**资产**。第一次上线 `/account` 返回 200、
`/api/account/state` 正常、`/ws/account` 也通，但 `account.css` 根本没传上去 ——
页面**无样式但状态码 200**，两边都不报错。是事后逐个文件比对 md5 才发现的。

根因是验证方法本身：我当时是「列出**我以为**要部署的文件，逐个比对 md5」。
这个做法只能证明**传了的传对了**，不能证明**该传的都传了**。

改成从引用出发：

```bash
# 1) 模板与 JS 里所有 /static 引用，逐个查 HTTP 状态
for f in $(grep -rhoE "/static/[A-Za-z0-9_.-]+" \
           ai_trader/web/templates ai_trader/web/static/*.js | sort -u); do
  echo "$(curl -s -o /dev/null -w '%{http_code}' http://127.0.0.1:8090$f)  $f"
done
# 2) 代码里所有 import 到的模块，在服务器上真正 import 一次
.venv/bin/python -c "import ai_trader.main"
# 3) 账户模块自检
.venv/bin/python -c "from ai_trader.account import service, gateway, mirror"
```

固定动作（每次部署）：

1. `chown -R cryptobot:cryptobot ai_trader`
2. `systemctl restart ai-trader`
3. 等 60 秒以上（跨过一个完整轮询周期），确认 `active` 且 **ERROR 数为 0**
4. `/api/account/state`：`stale=false` 且 `stale_reason` 为空
5. `/ws/account`：收到 `account_hello` → 至少一条 `account_event` → 一条 `account_snapshot`
6. **静态资产逐个 200**（见上面第 1 条）

★ 「返回 200」不是部署成功的证据。缺失的静态资产、被吞掉的异常、
   没接上的开关，全都能让一个页面返回 200。

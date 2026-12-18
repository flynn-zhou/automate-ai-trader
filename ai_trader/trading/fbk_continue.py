# -*- coding: utf-8 -*-
"""区间「突破失败·反包」延续 —— 独立于 15m反包K（`engulf.py`）的另一条策略。

## 先说清楚：这不是 `engulf.py` 那个「反包」

本仓库有两个都叫「反包」、但**语义完全不同**的东西，混了就是灾难：

| | `engulf.py`（15m反包K，已在生产） | 本模块（区间突破失败·反包延续） |
|---|---|---|
| 信号 | **实体反包**：前一根阴、当根阳、实体包住前一根实体 | `range_evolution.tag == '反包'`：价格反向破掉区间 P0 开盘价 → `engine.restore()` 回退上一区间 |
| 时钟 | 15m K 线形态 | **1h 区间演化**（每小时收盘后才定稿） |
| 进场 | 单档限价（实体 90% 位置） | **市价**（1h 收盘那一刻） |
| 1R | **振幅**（最高−最低） | **止损距离**（入场价 0.5%） |
| 止损 | 反包K 最低点 − 1 tick | 入场 − 0.5% |
| 止盈 | 入场 + 0.6 × 振幅 | 入场 + 2R（= 1.0%） |

★ 所以本模块的 R 和 `engulf.py` 的 R **不是同一个单位**，两边的期望值
  不可比、不可合并统计、不可互相调参。

## 研究来源与实测（`docs/REPORT-三推-区间突破口径.md`）

760 天 BTC 15m，tag=='反包' 共 278 次，顺着 `direction` 做：

| 存活上限 | 净 R | 95%CI | 判定 |
|---|---|---|---|
| 90 分钟 | +0.245 | [+0.126, +0.363] | 可确认正 |
| 360 分钟 | +0.352 | [+0.193, +0.511] | 可确认正 |
| 1440 分钟 | +0.322 | [+0.146, +0.498] | 可确认正 |

关键否定结果：

1. **跨品种 3 过 1 不过**：BTC/ETH/SOL 可确认正，BNB 毛 R 0.218 ≈ 成本 0.200
   → 所以本模块**只允许白名单品种**，且品种准入要用**因果滚动毛 R**判，
   不许写死「毛 R ≥ 0.35」这种事后拟合出来的常数。
2. **不依赖时间闸**：360/1440 分钟比 90 分钟更好 —— 所以本模块**不引入**
   `max_hold_bars`（用户已裁决撤掉持仓时间闸，见 `pending_plan.to_thesis`）。
   出场只靠止损单 / 止盈单。这一条是硬约束：本策略在有/无时间闸下都成立，
   所以**没有理由**去动那条已被裁决的规则。
3. **参数不是挑的**：5 存活 × 3 止盈 = 15 格，BTC 15/15 正、SOL 14/15 正。

## 为什么走「计划源」而不是自己下单

自己拼市价单 + 保护单，等于把下单、保护、风控、归因全部复制一份 ——
本项目栽得最多的一类 bug 就是「同一事实两个来源」。走 `Plan` + `to_thesis()`
则复用现成的：止损单由 `position_guard` 挂、风险由 `PendingParams` 定、
停顿由 `thesis` 状态机管、订单备注/归因自动带上 kind。
"""
from __future__ import annotations

import logging
import os
import sqlite3
import time
from typing import Any, Dict, List, Optional, Sequence, Tuple

from . import pending_plan as P
from . import thesis as T

logger = logging.getLogger(__name__)

#: 形态名。★ 前缀「区间」是刻意的：它和 `engulf.py` 的「15m反包K」在
#: 统计、日志、订单备注里必须一眼能分开（两者的 R 单位不同）。
KIND_FBK = "区间突破失败·反包延续"

#: ★ 总开关。**默认 False**，和 `pending_plan.ALLOW_PENDING` 一样：
#: 打开它才会真的往这条链路里产计划。生产上由 `settings` / 环境变量打开，
#: 不在代码里写死 True —— 这条策略还没有任何实盘样本。
ENABLED: bool = False

#: ★★★ 2026-12-17（用户裁决 S1）：STOP 追突破族**暂停实盘、下线重新研究**。
#:   本条（区间突破失败·反包延续）入场是 `T.ORDER_STOP`（追突破、taker），
#:   属于 S1 下线名单；与 `pending_plan.RETIRED_KINDS`（倒V / EMA拒绝）同一次裁决。
#:   依据 reports/strategy_game_theory_analysis_2026-12-17.md：本条 what-if
#:   6 笔毛 −3.14R / 净 −4.14R；STOP 族合计 19 笔毛 −3.04R / 净 −5.46R。
#:   用户原话：「S1：暂停，下线重新研究！」
#:
#:   ★ 下线判据只管这一处：`OFFLINE=True` 时 `enabled_from()` / `is_enabled()`
#:     一律返回 False（生产 env `AI_FBK_CONTINUE=1` 也不再生效）；
#:     `plans()` 留 `反包tag:已下线` 统计，main.py 日志打「已下线」。
#:   ★ 重新研究通过后要再上线：把 OFFLINE 改回 False 一处即可（单一来源）。
OFFLINE: bool = True
OFFLINE_REASON = "2026-12-17 用户裁决 S1：STOP 追突破族暂停、下线重新研究"

#: ★★★ 2026-12-03：总开关原来有**两个判据**，而且互相矛盾。
#:
#:   现场证据（生产 12-03 08:20 日志）：
#:     计划源：区间反包延续**已启用**（品种=BTCUSDT，1R=0.50%，RR=2.0）
#:
#:   但 `plans()` 里判的是模块常量 `ENABLED`（上面那个 = False），
#:   而 `main.py` 打日志用的是 `enabled_from(os.environ)`。
#:   于是：**日志说在跑，代码从来没跑**，而且 `plans()` 在
#:   `if not ENABLED: return [], stats` 这一步直接返回空 stats ——
#:   连一个拒绝原因都不留，日志 TOP 里永远看不到它。
#:
#:   结果：`AI_FBK_CONTINUE=1` 设了两天，`tag='反包'` 发生了 48 次，
#:   **产出 0 条计划**，界面上显示「空转」，没有任何地方能看出来
#:   这是"没打开"而不是"没信号"。
#:
#:   ★ 修法：判据收成一个函数。`ENABLED` 只作为**显式覆盖**
#:   （测试用 `monkeypatch.setattr(F, "ENABLED", True)` 仍然有效），
#:   生产一律以环境变量为准 —— 和 `main.py` 打日志用的是同一份。
def is_enabled(env=None) -> bool:
    """总开关的唯一判据：下线 > 显式覆盖 or 环境变量。"""
    if OFFLINE:
        return False
    if ENABLED:
        return True
    return enabled_from(os.environ if env is None else env)


#: 允许的品种。★ 白名单而不是黑名单：研究里只有这三个品种通过四条腿检验
#: （BTC 760d / ETH 200d / SOL 760d）。BNB 毛 R ≈ 成本，明确排除。
#: 加品种前必须先在 `bt_push_reversal` 上跑出可确认正，否则就是拿钱做实验。
ALLOWED_SYMBOLS: Tuple[str, ...] = ("BTCUSDT",)

#: 1R = 入场价 × 该比例。研究里用的就是 0.5%（BTC 上等于 1.80 × ATR，
#: ATR 归一后结果几乎不变：+0.245 → +0.242，所以固定百分比够了）。
RISK_FRAC: float = 0.005

#: 止盈 = 入场 ± RR × 1R。研究里 90 分钟口径用 2R。
RR: float = 2.0

H1_MS = 3_600_000
M15_MS = 900_000
TAG = "反包"


def _ro(path: str) -> sqlite3.Connection:
    """只读连接。★ 计划源绝不能写区间库：`live.py` 正在往里推进，
    两边同时写会把「每小时一行」变成竞争条件。"""
    con = sqlite3.connect("file:%s?mode=ro" % path, uri=True, timeout=5.0)
    con.row_factory = sqlite3.Row
    return con


def _num(v: Any, d: float = 0.0) -> float:
    try:
        return float(v)
    except (TypeError, ValueError):
        return d


class FbkSource:
    """从 `range_evolution` 读「突破失败·反包」，产出市价进场的计划。"""

    def __init__(self, kbar_db: str, range_db: str, symbol: str):
        self.kbar_db = kbar_db
        self.range_db = range_db
        self.symbol = symbol
        #: 上一根已处理过的 15m ts —— 防同一根重复产计划（真实去重靠
        #: `plan_key` 的稳定 id，这里只是省一次查询）。
        self._last_ts = 0

    # ---------------------------------------------------------------- 取数

    def _bar15_close(self, ts: int) -> float:
        """取指定 15m K 线的收盘价（= 该 bar 结束时的现价）。"""
        con = _ro(self.kbar_db)
        try:
            row = con.execute(
                "SELECT c FROM kbar_evolution WHERE symbol=? AND interval_ms=?"
                " AND ts=?", (self.symbol, M15_MS, int(ts))).fetchone()
            return _num(row["c"]) if row else 0.0
        finally:
            con.close()

    def _tag_at(self, ts: int) -> Tuple[str, str]:
        con = _ro(self.range_db)
        try:
            row = con.execute(
                "SELECT tag, direction FROM range_evolution WHERE symbol=?"
                " AND ts=?", (self.symbol, int(ts))).fetchone()
            if not row:
                return "", ""
            return str(row["tag"] or ""), str(row["direction"] or "")
        finally:
            con.close()

    # ---------------------------------------------------------------- 产出

    def plans(self, params: Optional[P.PendingParams] = None,
              cur15: int = 0) -> Tuple[List[P.Plan], Dict[str, int]]:
        """产出计划。

        `cur15` = 最近一根**已收盘** 15m 的 ts（引擎传下来）。

        ★★ 时钟口径（和回测逐位一致，这是最容易搞错的地方）：
           区间演化那一行 ts = T 是 1h 的**开盘**时刻，状态在 T+1h 收盘才定稿。
           所以「反包已知」的那一刻 = T+1h 这根 15m 收盘。
           本函数被调用时 `cur15` 正是这根 15m 的 ts，于是要查的区间行是
           `cur15 − 1h`。回测里 `map_to_bars(known_lag_ms=3_600_000)`
           选的就是「ts ≥ tag_ts + 1h 的第一根」，同一件事。
        """
        stats: Dict[str, int] = {}
        if OFFLINE:
            # ★ 2026-12-17 S1 下线：与「未启用」分开记 —— 「已下线」是裁决，
            #   「未启用」是开关没开，两者处置不同（下线 = 重新研究，未启用 = 打开）。
            stats["反包tag:已下线"] = 1
            return [], stats
        if not is_enabled():
            # ★ 不许静默：以前这里 `return [], stats` 什么都不留，
            #   于是"没启用"和"没信号"在日志里长得一模一样。
            stats["反包tag:未启用"] = 1
            return [], stats
        if not cur15:
            stats["反包tag:no_cur15"] = 1
            return [], stats
        cur15 = int(cur15)
        if cur15 <= self._last_ts:
            return [], stats
        self._last_ts = cur15
        if self.symbol not in ALLOWED_SYMBOLS:
            stats["反包tag:品种不在白名单"] = 1
            return [], stats

        # ★★★ 2026-12-03：查区间行必须**向下取整到整点**。
        #
        #   原来写的是 `self._tag_at(cur15 - H1_MS)` —— 精确相等匹配。
        #   而 `range_evolution.ts` 全是**整点**，`cur15` 是 15m 的 ts
        #   （:00/:15/:30/:45）。于是只有 `cur15` 恰好落在 :00 时
        #   `cur15 - 1h` 才是整点，**四次机会里只有一次能命中**。
        #
        #   更糟的是这是一次性的：每小时只有那一根 15m 有资格触发，
        #   而区间引擎写那一行是在 T+1h **之后**（`created_at` 实测
        #   可能晚几十秒）。撞上就没第二次机会 —— 生产实测
        #   `反包tag:no_tag=1` 每轮都是，48 次反包 tag 零产出。
        #
        #   ★ 为什么向下取整是安全的（不会重复下单）：
        #     计划的 `bar_ts` / 身份用的是 `canonical_ts = tag_ts + 1h`
        #     （那一行区间「已知」的第一根 15m），**不是 cur15**。
        #     于是同一行区间在它之后的每根 15m 上产出的计划
        #     **thesis_id 完全一样**，引擎按 id 去重 → 只落一条。
        #     `claim_ts` 仍必须是 cur15（引擎的 claim 闸，
        #     `engine.py:4722` 要求 `claim_ts == cur15`）。
        tag_ts = ((cur15 - H1_MS) // H1_MS) * H1_MS
        tag, direction = self._tag_at(tag_ts)
        if tag != TAG:
            stats["反包tag:no_tag"] = 1
            return [], stats
        canonical_ts = tag_ts + H1_MS
        # ★ 大小写必须归一：`range_evolution.direction` 存的是 "UP"/"DOWN"
        #   大写，而 `thesis.UP/DOWN` 是小写 "up"/"down"。不归一会走进
        #   「方向不明」分支 —— 只是永远不出计划，不报错。
        d = direction.strip().lower()
        if d not in (T.UP, T.DOWN):
            stats["反包tag:方向不明"] = 1
            return [], stats

        close = self._bar15_close(cur15)
        if close <= 0:
            # ★ 没有这根 15m 的收盘价 = 不知道该在什么价位进场。
            #   宁可不出计划，也不拿别的价格顶数（本项目的老毛病）。
            stats["反包tag:no_bar"] = 1
            return [], stats

        params = params or P.PendingParams()
        # 市价进场的实现方式：把 STOP 单挂在现价**外一个 tick** 上 ——
        # 触发即成交，等价于 taker 市价，而且复用的是 STOP 那条已验证的路径
        # （`one_tick_beyond` 的方向由 (方向, 类型) 共同决定，见其注释）。
        order_price = params.one_tick_beyond(close, d, T.ORDER_STOP)
        risk = abs(order_price) * RISK_FRAC
        if risk <= 0:
            stats["反包tag:risk_zero"] = 1
            return [], stats
        if d == T.UP:
            stop_price = order_price - risk
            target_price = order_price + RR * risk
        else:
            stop_price = order_price + risk
            target_price = order_price - RR * risk

        plan = P.Plan(
            kind=KIND_FBK,
            direction=d,
            order_type=T.ORDER_STOP,
            bar_index=0,
            # ★ 用「区间已知的第一根 15m」，不用 cur15：
            #   同一行区间在之后每根 15m 上都产出**同一个** bar_ts，
            #   于是 thesis_id 稳定 → 引擎去重 → 不会一根一根重复下单。
            bar_ts=canonical_ts,
            order_price=order_price,
            stop_price=stop_price,
            target_price=target_price,
            bar_space="15m",
            evidence={
                "tag": TAG,
                "range_ts": tag_ts,
                "tag_direction": direction,
                "entry_close": close,
                "risk_frac": RISK_FRAC,
                "rr": RR,
                "src": "range_evolution.tag",
            },
            # ★ claim_ts 必须是**当前这根** 15m，否则引擎第一关就把它丢了
            #   （`_claim_ts != cur15` → continue，而且不报错）。
            claim_ts=cur15,
            claim_on_entry=False,
            # 延续型：失效判据走 trend 轴（ema 打脸）。挂单窗口只有一根，
            # 实际上由 STOP 触发/未触发决定，家族主要影响挂单期的撤销语义。
            family=T.FAMILY_TREND,
        )
        try:
            plan.validate()
        except Exception as e:  # noqa: BLE001
            # 价位放反了不会自己报错，只会静默变成另一种单 —— 必须挡住。
            stats["反包tag:validate_fail"] = 1
            logger.warning("[反包tag] 计划自洽性不过：%s", e)
            return [], stats
        stats["反包tag:ok"] = 1
        return [plan], stats


def enabled_from(env: Dict[str, str]) -> bool:
    """从环境变量读开关：`AI_FBK_CONTINUE=1|true|on`（下线时恒 False）。

    ★ 为什么用环境变量而不是配置文件：开关必须能在不改代码、不改仓库的
      情况下关掉。实盘事故时「改配置 + 重启」和「改代码 + 重新部署」
      是几分钟和十几分钟的差别。
    ★ 2026-12-17 S1：`OFFLINE=True` 时这里恒 False —— main.py 打日志与
      `plans()` 闸门走的都是本函数，下线判据只有这一处。
    """
    if OFFLINE:
        return False
    v = str((env or {}).get("AI_FBK_CONTINUE") or "").strip().lower()
    return v in ("1", "true", "on", "yes")


def allowed_from(env: Dict[str, str]) -> Tuple[str, ...]:
    """品种白名单：`AI_FBK_SYMBOLS=BTCUSDT,ETHUSDT`（缺省只用 BTCUSDT）。"""
    raw = str((env or {}).get("AI_FBK_SYMBOLS") or "").strip()
    if not raw:
        return ALLOWED_SYMBOLS
    return tuple(s.strip().upper() for s in raw.split(",") if s.strip())

# -*- coding: utf-8 -*-
"""持仓守卫 · 状态机与决策（《下单与守卫_运行规则.md》§7 / §8 的实现）。

设计原则
--------
1. **纯函数**：decide() 不做 IO、不写库、不下单。给定同一个 (持仓, 行情, K线读数)
   永远给出同一个决策。这样它可以在回测里被复用，规则也能被测试逐条钉死。
2. **优先级即顺序**：P0 保命 -> P1 止损 -> P2 结构离场 -> P3 分批止盈 -> P4 加仓 -> P5 持有。
   先命中的先执行，**不允许并列判断**（并列意味着两套结论互相打架）。
3. **止盈止损价格只朝有利方向移动**（棘轮）。任何情况下 guard 都不会把止损放宽，
   唯一例外是 P1 的「恐慌插针修正」，且一生只用一次、且受 liq_buffer 硬约束。

方向约定
--------
sign = +1 表示做多，-1 表示做空。所有几何量都用 sign 归一化，避免双份分支代码。
做多：liq < stop < entry < target
做空：liq > stop > entry > target
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field, replace
from typing import Any, Optional

from .policy import (
    SAFETY_MULTIPLE,
    SURGE_AMPLITUDE_PTS,
    TARGET_1_R,
    TRAIL_ACTIVATE_PCT,
    TRAIL_GIVEBACK,
)
#: ★ P2-b：解析器的本地别名。**只许从这里取门槛**，
#:   不许在别处再写 `getattr(tcfg, "surge_amplitude_pts", ...)` ——
#:   那正是三份解析的来源。
from .policy import surge_amplitude_pts as _surge_pts
from .policy import surge_amplitude_pts_manual as _surge_pts_manual

# 决策动作
HOLD = "HOLD"
REDUCE = "REDUCE"              # P0 保命减仓
MOVE_STOP = "MOVE_STOP"        # 抬高止损（棘轮）/ P1 恐慌插针修正
EXIT_STOP = "EXIT_STOP"        # P1 止损离场
EXIT_STRUCTURE = "EXIT_STRUCTURE"  # P2 结构离场
PARTIAL_TP = "PARTIAL_TP"      # P3 分批止盈
ADD = "ADD"                    # P4 加仓

# 状态机
ST_FLAT = "FLAT"
ST_OPEN = "OPEN"
ST_CLOSING = "CLOSING"


class NoStopError(ValueError):
    """本仓没有系统侧止损价，几何量无定义。

    ★ 单独一个类型而不是 `ValueError`：调用方需要能**精确地**区分
      「没有止损」与「参数非法」。前者是合法状态（裁决 C 之后人工仓就是
      这样），只是不发问几何问题；后者是真 bug。
      混成一个异常类型，就只能靠字符串匹配来决定要不要吞掉。
    """


@dataclass(frozen=True)
class GuardConfig:
    """守卫参数。前四项来自 Web 配置（§2），其余是行为常数。

    ★ 2026-11-30（INV-2 口径单一载体）：**风险类**默认值一律取自 `policy.py`。
      以前 `safety_multiple` 的 2.5 在本文件、`sizing.DEFAULT_SAFETY_MULTIPLE`、
      引擎 `_guard_config_for_observe()` 里各有**一份**定义，
      改任一份都会被另一份静默覆盖 —— 配置改了、行为没变、不报错。

    ★ 但 `max_adds` / `max_partials` 的默认值**故意不同步 policy**：
      `policy.MAX_ADDS = 0 / MAX_PARTIALS = 0` 是**部署裁决**
      （用户 11-24「不加仓、不分批止盈」），由引擎显式传入；
      它不是这个 dataclass 的语义。反证过两个理由：
        ① I5 的可达性探针用 `GuardConfig()` 验证 P3 存在 ——
           若库默认值也是 0，探针永远打不到 PARTIAL_TP，
           等于把「止盈分支可达」这条断言自己弄成恒假；
        ② 回测/研究脚本常常不传这几个字段，库默认值归零会让它们
           **静默失去**分批止盈 —— 又是一次「配置没变、行为变了」。
      「部署裁决」与「库默认值」是两种东西，混成一个就会出现这类静默。
    """

    risk_per_trade: float = 5.0        # R（U），来自 sizing.derive()
    max_adds: int = 1                  # 库默认：允许加仓 1 次（部署裁决由引擎传 0）
    max_partials: int = 2              # 库默认：允许分批 2 次（部署裁决由引擎传 0）
    safety_multiple: float = SAFETY_MULTIPLE   # 爆仓缓冲要求：liq_buffer >= 此值
    target_1_R: float = TARGET_1_R      # 第一目标（R 倍数），达到后分批止盈
    fee_bps: float = 5.0               # 单边手续费（基点），用于算保本价
    allow_new_risk: bool = True        # 是否允许增加风险（时段闸门 + 非交易日）

    def __post_init__(self) -> None:
        if self.risk_per_trade <= 0:
            raise ValueError("risk_per_trade 必须为正")
        if self.max_adds < 0:
            raise ValueError("max_adds 不能为负")
        if self.max_partials < 0:
            raise ValueError("max_partials 不能为负")
        if self.safety_multiple <= 0:
            raise ValueError("safety_multiple 必须为正")
        if self.target_1_R <= 0:
            raise ValueError("target_1_R 必须为正")


@dataclass
class GuardPosition:
    """守卫眼里的持仓。金额单位 U，价格单位同标的。"""

    symbol: str
    direction: str              # "long" | "short"
    avg_entry: float
    qty: float                  # 持仓数量（绝对值）
    stop_price: float
    liq_price: float
    target_price: Optional[float] = None
    initial_risk: float = 0.0   # 入场时的风险金额（U）= |avg-stop| * qty
    adds_done: int = 0
    partials_done: int = 0          # 已分批止盈次数（受 max_partials 约束）
    stop_delay_used: bool = False   # P1 恐慌插针修正是否已用（一生一次）
    realized_pnl: float = 0.0
    state: str = ST_OPEN

    @property
    def sign(self) -> int:
        return 1 if self.direction == "long" else -1

    @property
    def has_stop(self) -> bool:
        """本仓是否有**系统侧**止损价。

        ★ 2026-11-30（INV-2 哨兵值类型化）：这是「没有止损」的**唯一**判据。
          在它出现之前，`stop_price == 0` 同时承担了两个互相矛盾的含义：

            · 「没有止损」（裁决 C 之后人工仓的正常状态）
            · 「止损价恰好是 0」（几何上不可能，但类型上合法）

          于是 `d_stop() = sign*(avg_entry - 0) = 入场价`，
          `remaining_to_stop() = 入场价 - 不利移动` 立刻 <= 0，
          「没有止损」被读成「已经越过止损」→ P1 当场全场强平。
          实测（入场 59587、真实爆仓 1.03%）：返回 EXIT_STOP、减仓 99.59%。

          现在所有几何计算都必须先问 `has_stop`，不许再靠 `stop_price == 0`
          这个隐式约定 —— 见 `d_stop()` 会直接抛 `NoStopError`。
        """
        return float(self.stop_price or 0.0) > 0

    # ---- 几何量（全部用 sign 归一化，做多做空共用一套公式）----
    def d_stop(self) -> float:
        """入场到止损的距离（正数）。

        Raises:
            NoStopError: 本仓没有系统侧止损价。

        ★★ 为什么抛异常而不是返回「入场价」：

          2026-11-30 那起事故里，`stop_price = 0` 让这里返回 `avg_entry`
          （59587）—— 一个**看起来很正常的正数**。它一路流进
          `remaining_to_stop()`、`structural_buffer()`、`initial_risk`，
          每一处都算得出结果，没有一处报错，最后表现为
          「系统把没有止损读成已经跌破止损，平掉了 99.6% 的仓」。

          治本的办法不是让每个调用方自己记得判断 `stop_price > 0`
          （那正是漏掉的地方），而是让**错误的值根本产生不出来**。
          想拿几何量，就必须先证明自己有止损；没有就炸在这里。

          描述性输出（`_metrics()`）例外：它捕获这个异常并写成 None，
          因为「打一行日志」不该被「没有止损」阻止。
        """
        if not self.has_stop:
            raise NoStopError(
                "本仓没有系统侧止损价（stop_price=%r），d_stop 无定义"
                % (self.stop_price,))
        return self.sign * (self.avg_entry - self.stop_price)

    def d_liq(self) -> float:
        """入场到爆仓价的距离（正数）。"""
        return self.sign * (self.avg_entry - self.liq_price)

    def adverse(self, price: float) -> float:
        """价格相对入场的不利移动量，正数=在亏损方向。"""
        return self.sign * (self.avg_entry - price)

    def remaining_to_stop(self, price: float) -> float:
        """价格距止损还剩多少。<=0 表示已越过止损。"""
        return self.d_stop() - self.adverse(price)

    def liq_buffer(self, price: float) -> float:
        """距爆仓还有几个「止损宽度」的距离（以 d_stop 为单位）。

        为什么不用「距爆仓 / 距止损」作分母：那个量在价格逼近止损时会虚高
        （分母趋零 -> 比值无穷大），越接近止损反而显示越安全，且在越过止损后
        直接失去定义。用固定的止损宽度做单位，含义稳定、可跨时刻比较。

        ★ 没有止损时返回 inf（或 0）：这是**定义**而不是兜底 ——
          「距爆仓还有几个止损宽度」在没有止损的世界里没有分母。
          裁决 C 之下，无止损的人工仓本来就不该有 P0 保命动作
          （没有风险线要守，止损由用户自己在交易所侧管理）。
        """
        if not self.has_stop:
            dist_liq = max(0.0, self.sign * (price - self.liq_price))
            return float("inf") if dist_liq > 0 else 0.0
        d = self.d_stop()
        dist_liq = max(0.0, self.sign * (price - self.liq_price))
        if d <= 0:
            # 止损已在盈利侧（锁利润状态）：爆仓不可能先于止损发生，缓冲视为无穷
            return float("inf") if dist_liq > 0 else 0.0
        return dist_liq / d

    def structural_buffer(self) -> float:
        """结构性的爆仓缓冲（与当前价无关）：入场距爆仓 / 止损宽度。

        这是真正的不变量。只有「加仓」或「保证金被抽走」会让它恶化，
        价格移动不会——价格移动到止损时，止损本来就会先触发。

        ★ 没有止损时返回 inf：本仓不存在「止损先于爆仓触发」这条关系
          （根本没有止损），所以「缓冲够不够」这个问题不成立。
          返回 inf 让 P0-b 自然不命中 —— 与裁决 C「系统不管人工仓止损」
          一致，而不是靠调用方记得先判断。
        """
        if not self.has_stop:
            return float("inf")
        d = self.d_stop()
        if d <= 0:
            # 止损在盈利侧：本仓已无亏损风险，爆仓无从谈起
            return float("inf")
        return self.d_liq() / d

    def profit_u(self, price: float) -> float:
        """浮动盈亏（U）。"""
        return self.sign * (price - self.avg_entry) * self.qty

    def profit_R(self, price: float) -> float:
        if self.initial_risk <= 0:
            return 0.0
        return self.profit_u(price) / self.initial_risk

    def risk_at_stop(self, stop_price: Optional[float] = None) -> float:
        """若在给定止损处离场，将亏损多少 U（用于不变量校验）。"""
        stop = self.stop_price if stop_price is None else stop_price
        return abs(self.avg_entry - stop) * self.qty


@dataclass(frozen=True)
class GuardDecision:
    action: str
    reason: str
    metrics: dict = field(default_factory=dict)
    new_stop: Optional[float] = None
    new_qty: Optional[float] = None
    new_target: Optional[float] = None
    close_qty: Optional[float] = None       # PARTIAL_TP / REDUCE 时平掉的数量
    add_qty: Optional[float] = None         # ADD 时增加的数量
    evidence: tuple = field(default=())

    def as_dict(self) -> dict:
        return {
            "action": self.action,
            "reason": self.reason,
            "metrics": dict(self.metrics),
            "new_stop": self.new_stop,
            "new_qty": self.new_qty,
            "new_target": self.new_target,
            "close_qty": self.close_qty,
            "add_qty": self.add_qty,
            "evidence": list(self.evidence),
        }


def _finite_round(x: float, ndigits: int = 4):
    """inf 不是合法 JSON，审计与配置页要走 JSON，这里统一落成 None。"""
    if x is None or x != x or x in (float("inf"), float("-inf")):
        return None
    return round(x, ndigits)


def _level_for_R(pos: GuardPosition, k: float, qty: float) -> Optional[float]:
    """返回「浮盈恰好为 k 个 R」对应的价格。

    关键：R 是**金额**概念（initial_risk），不是价格距离。减仓后 qty 变小，
    同样的价格距离只兑现更少的钱，所以必须除以**减仓后**的 qty。
    历史缺陷：曾用减仓前的 qty 计算，导致标注 +1R 的位置实际只有 0.5R。
    """
    if qty <= 0 or pos.initial_risk <= 0:
        return None
    return pos.avg_entry + pos.sign * (k * pos.initial_risk / qty)


def _scale_liq_for_qty(pos: GuardPosition, new_qty: float) -> float:
    """减仓后重算爆仓价：隔离保证金下 d_liq 与 qty 成反比。

    平仓让爆仓价外移是物理性质；REDUCE 与 PARTIAL_TP 必须用同一套算法，
    否则守卫会对同一个仓位给出两套互相矛盾的缓冲读数。
    """
    if new_qty <= 0 or pos.qty <= 0:
        return pos.liq_price
    scale = pos.qty / new_qty
    return pos.avg_entry - pos.sign * (pos.d_liq() * scale)


def _metrics(pos: GuardPosition, price: float) -> dict:
    """一份用于日志/决策记录的量。

    ★ 2026-11-30（哨兵值类型化）：没有止损时，止损相关的量写 **None**，
      而不是让 `d_stop()` 抛出把整条决策链带崩。

      为什么描述必须降级而不是大声失败：`_metrics()` 在**每一次**
      `decide()` 返回时都会被调用（包括 HOLD）。若它抛异常，
      无止损的人工仓每个 tick 都会在 `_step_adopted_exit` 里炸一次，
      被引擎的 try 兜住写成 error 日志 —— 于是「止盈判断」整条链失效。
      该大声失败的是**计算**（`d_stop()`），不是**记录**。
    """
    if not pos.has_stop:
        return {
            "price": price,
            "avg_entry": pos.avg_entry,
            "qty": pos.qty,
            "stop_price": pos.stop_price,
            "liq_price": pos.liq_price,
            # 无止损：几何量无定义，写 None 而不是编一个数
            "d_stop": None,
            "remaining_to_stop": None,
            "risk_consumed_ratio": None,
            "d_liq": round(pos.d_liq(), 6),
            "liq_buffer": _finite_round(pos.liq_buffer(price)),
            "structural_buffer": _finite_round(pos.structural_buffer()),
            "profit_R": round(pos.profit_R(price), 4),
            "profit_u": round(pos.profit_u(price), 4),
            "state": pos.state,
        }
    return {
        "price": price,
        "avg_entry": pos.avg_entry,
        "qty": pos.qty,
        "stop_price": pos.stop_price,
        "liq_price": pos.liq_price,
        "d_stop": round(pos.d_stop(), 6),
        "d_liq": round(pos.d_liq(), 6),
        "remaining_to_stop": round(pos.remaining_to_stop(price), 6),
        "liq_buffer": _finite_round(pos.liq_buffer(price)),
        "structural_buffer": _finite_round(pos.structural_buffer()),
        "profit_R": round(pos.profit_R(price), 4),
        "profit_u": round(pos.profit_u(price), 4),
        # 已消耗的风险预算比例（0=刚开仓 1=正好到止损）
        "risk_consumed_ratio": round(
            1.0 - (pos.remaining_to_stop(price) / pos.d_stop()), 4
        ) if pos.d_stop() > 0 else 1.0,
        "state": pos.state,
    }


def _reduce_fraction_for_buffer(pos: GuardPosition, target: float) -> float:
    """算出要把仓位减掉多少比例，才能让**结构性缓冲**回到 target。

    推导：爆仓距离与持仓数量成反比（隔离保证金下 loss_at_liq = qty * d_liq，
    而可亏的保证金不变，故 d_liq ∝ 1/qty）：
        d_liq' = d_liq / (1 - f)            f = 平掉的持仓比例
    要求 d_liq' >= target * d_stop：
        1 - f <= d_liq / (target * d_stop)
        f >= 1 - d_liq / (target * d_stop)

    ★★ 这个推导在 11-30 被生产证伪了，调用方必须知道：

       前提是「平掉一部分后保证金**留在账户里**」。而交易所的实际行为是
       **按比例同步释放逐仓保证金** —— 仓位减 74.6%，占用保证金也减 74.6%，
       爆仓价按比例不动，`d_liq` 一丝不变。

       事故现场（2026-11-30 16:00，一笔 0.060 BTC 的手工单）：
           0.060 → 减 74.6% → 0.016 → 减 74.6% → 0.005
                 → 减 74.6% → 0.002 → 减 74.6% → 0.001（最小手数）
       4 次日志里「结构性缓冲 0.64 倍 / 减仓 74.6%」一字不差，说明每轮读到的
       缓冲根本没变。几何衰减把仓位磨成粉尘。

       所以本函数是**数学上正确的解、工程上无效的动作**。
       真正能改 `structural_buffer = d_liq / d_stop` 的只有两条路：
         · 缩小分母：把止损收到 `d_liq / target` 以内（`MOVE_STOP`）；
         · 抬高分子：追加保证金（本模块没有这个动作）。
       减仓两条都做不到。保留本函数只因为它仍是那个式子的正确解，
       调用方必须自己限制「只能减一次」。
    """
    if not pos.has_stop:
        # 没有止损就没有「缓冲不足」这回事，也就不存在「减多少能修复」
        # （`reduce` 修的是 d_liq/target/d_stop 这个比值，分母不存在）
        return 0.0
    d_stop = pos.d_stop()
    if d_stop <= 0:
        return 1.0
    denom = target * d_stop
    if denom <= 0:
        return 1.0
    f = 1.0 - pos.d_liq() / denom
    return min(1.0, max(0.0, f))


def should_skip_reduce(action: str, reduce_done: bool) -> bool:
    """这一次减仓是否必须**拒绝**（同一仓位只允许减一次）。

    11-30 事故：一笔 0.060 BTC 的手工单在 19 秒内被判了 4 次
    「结构性缓冲 0.64 倍 < 2.50 倍，减仓 74.6%」，实际减仓
    0.044 / 0.011 / 0.003 / 0.001 —— 几何衰减到最小手数。

    为什么第二次减仓一定是错的：减仓改的是**持仓数量**，改不了
    「入场到爆仓的距离」（交易所按比例同步释放逐仓保证金，爆仓价跟着
    按比例走，比值不动）。所以同样的输入必然算出同样的 74.6%，
    再砍一次就是重复扣款，而不是修复。

    抽成函数而不是写在引擎里，是为了让「只减一次」这条政策有一个
    可被单测钉住的入口 —— 散在流程里的政策迟早被某次重构漏掉。
    """
    return str(action) == REDUCE and bool(reduce_done)


#: 5m 单根顺向振幅止盈的默认阈值（点）。用户 2026-11-30 口径。
#:
#: ★ 2026-11-30（INV-2）：值本身只在 `policy.SURGE_AMPLITUDE_PTS` 定义一次，
#:   这里保留模块级别名只是为了不打断既有的
#:   `from ai_trader.trading.position_guard import SURGE_AMPLITUDE_PTS`。
#:   **不许在这里写数值** —— 两份定义就是两条真相（本轮修的就是这个）。


def amplitude_tp(direction: str, bar_open: float, bar_high: float,
                 bar_low: float, entry: float,
                 pts: float = SURGE_AMPLITUDE_PTS) -> Optional[float]:
    """5m 单根**顺向振幅**到了 pts 点就立刻止盈（不等这根收盘）。

    用户原话（2026-11-30）：
      「5m 单根上涨或下跌振幅600点，要接到所有持仓，不管是人工还是系统单。
        我不是说收盘600，是单根振幅到了这个数，可能会收针的，但是一到600点
        就平仓没毛病，别等收盘了又错过了！涨幅达到快600点就要注意了，
        所以是在 5m 形成过程中做止盈决策，不是等收盘！」

    所以判据是**形成中的那根 5m 的极值**（多头看 high、空头看 low），
    每个 tick 都能满足，而不是等 `close`。这与 `thesis._surprise_hit`
    的「只用 close-open」是两套口径，不要混用：那个是收盘后给状态机用的，
    这个是在盘中抢时间的。

    ★ 基准取 `max(开盘价, 入场价)`（做空 `min`），不是纯开盘价。
      用户自己给过反例：「挂 STOP buy @100500，那根 5m 是 … 就直接止盈了，
      可我们是在 100500 成交的，真正只赚了 1.9 点」——
      开盘后先冲 600 点、我们才在顶上成交，那不是我们赚到的 600 点，
      拿它平仓等于开仓即平、白付手续费。

    Returns:
        命中返回顺向振幅（点），否则 None。
    """
    try:
        pts = float(pts)
        if pts <= 0:
            return None
        d = str(direction or "").strip().lower()
        o, h, l, e = float(bar_open), float(bar_high), float(bar_low), float(entry)
    except (TypeError, ValueError):
        return None
    if o <= 0 or h <= 0 or l <= 0:
        return None
    if d in ("long", "up", "buy", "1"):
        base = max(o, e) if e > 0 else o
        move = h - base
    elif d in ("short", "down", "sell", "-1"):
        base = min(o, e) if e > 0 else o
        move = base - l
    else:
        return None
    return move if move >= pts else None


def surge_tp(feed: Any, direction: str, entry: float,
             tcfg: Any = None, manual: bool = False) -> Optional[float]:
    """5m 单根顺向振幅止盈的**唯一入口**（人工仓 / 系统仓共用这一份实现）。

    用户 2026-11-30：「接到所有持仓，不管是人工还是系统单。」
    两份实现必然漂移，所以引擎里两个调用点都走这里。

    ★ 门槛**按仓主分两把尺子**（用户 2026-12-09 裁决）：
        · 系统仓：`policy.SURGE_AMPLITUDE_PTS`（600）；
        · 人工仓（接管仓）：`policy.SURGE_AMPLITUDE_PTS_MANUAL`（900），
          用户原话「如果是人工单，这个值改成900立即止盈！系统单的值不变！」
      实现仍是一份，只是门槛来源不同 —— 这样「两把尺子」不会变成两份代码。

    Args:
        manual: True 表示这是**人工仓/接管仓**。默认 False（系统仓），
            以保证漏传参数的调用点退回系统仓口径，而不是悄悄放宽到 900。

    ★ 取的是**正在形成**的那根 5m（`feed.agg.current(300000)`），不是收盘后
      的历史 K：等收盘就把最肥的一段还回去了，这条规则的全部价值在「不等」。

    Returns:
        命中返回顺向振幅（点），否则 None（含取不到行情的情况）。
        取不到就返回 None —— 判不了止盈，但绝不能因此阻断止损。
    """
    try:
        agg = getattr(feed, "agg", None)
        cur = getattr(agg, "current", None)
        bar = cur(300000) if cur is not None else None
    except Exception:
        return None
    if bar is None:
        return None
    # ★ P2-b：解析只走 `policy.surge_amplitude_pts`。
    #   原来这里是一段手写的 getattr + 兜底，和 `trail_tp` 的百分比兜底
    #   构成「同一事实两个来源」：配置没了就一边退回 600、一边退回 238。
    pts = _surge_pts_manual(tcfg) if manual else _surge_pts(tcfg)
    try:
        return amplitude_tp(
            direction,
            float(getattr(bar, "open", getattr(bar, "o", 0.0)) or 0.0),
            float(getattr(bar, "high", getattr(bar, "h", 0.0)) or 0.0),
            float(getattr(bar, "low", getattr(bar, "l", 0.0)) or 0.0),
            float(entry or 0.0), pts)
    except (TypeError, ValueError):
        return None


#: 接管仓（人工仓）的 MFE 回撤止盈参数。
#:
#: ★ 为什么接管仓需要它：`_guard_position_for_adopted()` 把 `target_price`
#:   显式设成 None（人工仓没有 R 依据，硬编目标位等于凭空造规则）。代价是
#:   **接管仓没有任何兑现利润的机制**：11-30 实测一笔 0.050 BTC 的仓，
#:   MFE 走到 1032.80 点，全程没有止盈动作，最后靠 P0 紧急离场收在 −0.178
#:   （而当时前四腿已经在大行情启动前被减仓逻辑砍掉了 98% 的仓）。
#:
#: ★ 为什么用「回吐峰值的比例」而不是固定的回撤百分比：
#:   前者让止盈线随行情幅度自适应（走得远就让得多），后者在大行情里会
#:   过早离场、在小行情里则永远不触发。
#:
#: ★ 这两个值是**默认值，尚未回测标定**。改它们等于改策略，必须配回测。
#: ★ 2026-11-30（INV-2）：数值只在 `policy.py` 定义一次，这里是别名。
#:   生产路径的启用门槛**不是** `TRAIL_ACTIVATE_PCT`，而是与尖峰同源的
#:   `SURGE_AMPLITUDE_PTS`（引擎显式传 `activate_pts`）—— 见 `trail_tp`。


def trail_tp(pos: GuardPosition, price: float, peak_price: float,
             activate_pct: float = None,
             giveback: float = TRAIL_GIVEBACK,
             activate_pts: float = None):
    """MFE 回撤止盈（接管仓专用，不依赖 R）。返回 ``(should_exit, reason)``。

    Args:
        pos: 守卫眼里的持仓（只用 `avg_entry` / `sign`）。
        price: 当前价。
        peak_price: 持仓期间的最有利价（引擎侧 `pos["best"]`）。
        activate_pct: 峰值浮盈达到入场价的百分之几才启用（显式百分比口径）。
        giveback: 从峰值回吐掉峰值的比例，达到即平。
        activate_pts: 峰值浮盈达到多少**点**才启用。
            ★ 2026-11-30 用户裁决：轨迹止盈必须与「5m 单根 600 点尖峰」
              **同一把尺子**，否则它会抢在用户定下的 600 点前面。
              实测事故：轨迹用 0.4%（≈238 点）启用，峰值只到 305 点就平仓，
              600 点的规则根本没机会生效 —— 用户定的口径被一个内部常数覆盖了。
              传了这个参数就用它（点），否则退回 `activate_pct`。

    ★ 三条判据写死，都是为了不让它去管不该管的事：
      1. 峰值必须**已经有浮盈**（≤0 直接弃权）—— 否则回吐判据没有分母；
      2. 峰值浮盈没到启用门槛不启用 —— 不把入场后的正常抖动当止盈；
      3. 只判「回吐已经赚到的部分」，绝不碰入场价以下的亏损侧 ——
         亏损侧归止损 / 守卫 P1，两边互相接管必然出现「止盈单当成止损用」。
    """
    if pos is None or price <= 0 or peak_price <= 0:
        return False, ""
    if pos.avg_entry <= 0:
        return False, ""
    sign = pos.sign
    peak_fav = sign * (float(peak_price) - pos.avg_entry)
    if peak_fav <= 0:
        return False, ""
    if activate_pts is not None and float(activate_pts) > 0:
        # 点口径：与尖峰止盈同一把尺子（用户裁决 2026-11-30）
        if peak_fav < float(activate_pts):
            return False, ""
    else:
        # 没给点口径就退回百分比口径；`activate_pct=None` 时用模块默认值
        _ap = (TRAIL_ACTIVATE_PCT if activate_pct is None
               else float(activate_pct))
        peak_pct = peak_fav / pos.avg_entry * 100.0
        if peak_pct < _ap:
            return False, ""
    giveback = min(1.0, max(0.0, float(giveback)))
    if giveback <= 0:
        return False, ""
    cur_fav = sign * (float(price) - pos.avg_entry)
    given_back = (peak_fav - cur_fav) / peak_fav
    if given_back >= giveback:
        # 峰值百分比只用于描述（点口径时它没有被赋值，必须在这里现算）
        peak_pct = peak_fav / pos.avg_entry * 100.0
        return True, (
            "MFE 回撤止盈：峰值浮盈 %.3f%%（%.2f）已回吐 %.1f%%，"
            "剩 %.3f%%，达阈值 %.0f%% → 平掉"
            % (peak_pct, peak_fav, given_back * 100.0,
               cur_fav / pos.avg_entry * 100.0, giveback * 100.0))
    return False, ""


# --------------------------------------------------------------------- 决策主体
def decide(pos: GuardPosition, price: float, cfg: GuardConfig,
           kline: Optional[Any] = None,
           reduce_used: bool = False) -> GuardDecision:
    """对当前持仓做出一个决定。优先级 P0 -> P5，命中即返回。

    Args:
        reduce_used: 本仓是否已经用掉「保命减仓」的额度（一次接管只许减一次）。

    ★★ `reduce_used` 不是"减仓开关"，是**让路开关**（2026-11-30 事故）。

       事故现场：账户实际杠杆 69×，爆仓距离约 1.03%，而接管止损放在 1.6182%
       —— 止损位在爆仓价外面，`structural_buffer()` 恒为 0.64 < 2.50。
       于是 P0-b 在**每一轮**都命中并 `return`，而 P1/P2/P3/棘轮/P4 全在它
       后面 —— 用户说「我早就有抢购高潮、分批止盈、保本棘轮这些策略，
       为啥没生效」，答案是**它们一次都没被执行过**，被 P0 短路了。

       所以预算用完之后必须**继续往下判**，而不是"拒绝减仓然后什么都不做"：
       把 P0-b 跳过，让 P2（衰竭/派发）、P3（分批止盈）、棘轮、P4 重新可达。
    """
    m = _metrics(pos, price)

    if pos.state in (ST_FLAT, ST_CLOSING):
        return GuardDecision(HOLD, "状态 %s，守卫不动作" % pos.state, m)

    if price <= 0:
        return GuardDecision(HOLD, "价格无效（%r），跳过本轮" % (price,), m)

    # ------------------------------- P0 保命减仓（最高优先级，禁止被 K 线否决）
    # ------------------------- 「无止损档案」语义（2026-11-30 用户裁决 C）
    #   用户原话：「我希望系统对我的手工单，止损不要动我的，我自己管理，
    #             止盈你来接管」。
    #   手工单没有止损价时，系统**不派生、不挂单、不判定**风险线。
    #
    #   ★ 为什么必须显式分流，不能就这么往下跑：
    #     `d_stop() = sign*(avg_entry - stop_price)`，stop=0 时它不是 0 而是
    #     **入场价本身**；`remaining_to_stop() = d_stop - adverse` 会立刻 <=0，
    #     于是"没有止损"被读成"已经越过止损" → P1 当场全场强平。
    #     实测（入场 59587、真实爆仓 1.03%）：structural_buffer 0.0103、
    #     减仓比例 99.59%、decide 返回 EXIT_STOP。这正是事故的形状。
    #
    #   所以：没有止损价 → P0-a / P0-b / P1 / 棘轮 全部不参与，
    #         只跑止盈侧（P2 结构离场、P3 分批止盈）。棘轮也要关：
    #         MOVE_STOP 会把 stop 重新设成正数，等于系统又把止损管回去了。
    #
    #   ★ 2026-11-30（哨兵值类型化）：判据改成 `pos.has_stop`。
    #     以前这里自己写了一遍 `stop_price <= 0`，与 `_guard_position_for_adopted`
    #     里的判断、与 `d_stop()` 的隐式语义各自为政 —— 三处判「有没有止损」，
    #     改一处漏两处就又是那个老形状。现在只有 `has_stop` 一个判据。
    _no_stop = not pos.has_stop

    buffer_now = pos.liq_buffer(price)
    past_stop = (not _no_stop) and pos.remaining_to_stop(price) <= 0

    # P0-a 紧急：价格已经逼近爆仓（不足半个止损宽度），减仓也来不及 -> 直接离场
    if (not _no_stop) and buffer_now < 0.5:
        return GuardDecision(
            EXIT_STOP,
            "P0 紧急：距爆仓仅 %.2f 个止损宽度 -> 立即全部离场" % buffer_now, m)

    # P0-b 结构性缓冲被压薄（加仓过多 / 保证金被抽走）-> 减仓修复
    #   ★ 额度用完后**跳过这一条继续往下判**（见 decide 的 docstring）：
    #     不许变成"拒绝减仓 → 返回 HOLD"，那等于用一次拒绝换掉后面所有规则。
    if (not _no_stop and not past_stop
            and not should_skip_reduce(REDUCE, reduce_used)
            and pos.structural_buffer() < cfg.safety_multiple):
        f = _reduce_fraction_for_buffer(pos, cfg.safety_multiple)
        if f >= 1.0:
            return GuardDecision(
                EXIT_STOP, "P0 结构性缓冲 %.2f 倍且无法通过减仓修复 -> 全部离场"
                % pos.structural_buffer(), m)
        if f > 0:
            cut = pos.qty * f
            return GuardDecision(
                REDUCE,
                "P0 保命：结构性缓冲 %.2f 倍 < %.2f 倍，减仓 %.1f%% 恢复缓冲"
                % (pos.structural_buffer(), cfg.safety_multiple, f * 100),
                m, new_qty=pos.qty - cut, close_qty=cut)

    # ------------------------------- P1 止损（含一次性恐慌插针修正）
    #   `_no_stop` 时整条 P1 不参与：没有风险线就没有"越过风险线"这回事，
    #   止损由用户自己在交易所侧管理（见上面「无止损档案」注释）。
    if past_stop:
        if (kline is not None and getattr(kline, "panic_flush", False)
                and not pos.stop_delay_used and buffer_now >= 3.0):
            atr = getattr(kline, "atr", 0.0) or 0.0
            low = getattr(kline, "low", None)
            if low is not None and atr > 0:
                new_stop = low - 0.2 * atr * pos.sign
                # 放宽必须留在不变量 #1（d_liq >= safety * d_stop）的预算内。
                # 否则下一轮 P0 会判定结构性缓冲被压薄而去减仓 ——
                # 放宽止损反而触发减仓，是自相矛盾的。这里直接钳制到预算上限。
                max_d_stop = pos.d_liq() / cfg.safety_multiple
                if abs(pos.avg_entry - new_stop) > max_d_stop:
                    new_stop = pos.avg_entry - pos.sign * max_d_stop
                widened = replace(pos, stop_price=new_stop)
                dist_new = abs(price - new_stop)
                dist_liq = abs(price - pos.liq_price)
                if widened.d_stop() > pos.d_stop() and dist_new * 1.5 <= dist_liq:
                    return GuardDecision(
                        MOVE_STOP,
                        "P1 恐慌插针修正：长下影+带量+收回上半部，延迟止损一次",
                        m, new_stop=new_stop,
                        evidence=tuple(getattr(kline, "evidence", ()) or ()))
        # 审计必须写**实际**亏损而不是计划亏损 1R：价格可能已滑过止损（跳空/滑点），
        # 此时 realized = profit_R（负）。写 "1R" 会让事后复盘误判亏损幅度。
        return GuardDecision(
            EXIT_STOP,
            "P1 价格越过止损 %.6g -> 全部离场，实际实现 %.2fR（计划 -1R）"
            % (pos.stop_price, pos.profit_R(price)), m)

    profit_R = pos.profit_R(price)

    # ------------------------------- P2 结构离场（替代死盯固定目标）
    if kline is not None:
        intent = (getattr(kline, "intent", None) or "none")
        evidence = tuple(getattr(kline, "evidence", ()) or ())

        if intent == "exhaustion":
            return GuardDecision(
                EXIT_STRUCTURE,
                "P2 衰竭形态（长上影+放量+收在下沿）-> 结构离场", m, evidence=evidence)

        if (intent == "distribution" and profit_R >= 1.0
                and pos.partials_done < cfg.max_partials):
            half = pos.qty / 2.0
            new_stop = pos.avg_entry + (cfg.fee_bps / 10000.0) * pos.avg_entry * pos.sign
            return GuardDecision(
                PARTIAL_TP,
                "P2 派发形态且浮盈 %.2fR -> 减半，剩余止损抬到成本上方" % profit_R,
                m, close_qty=half, new_qty=pos.qty - half, new_stop=new_stop,
                evidence=evidence)

        if intent == "breakout" and profit_R >= 1.0:
            return GuardDecision(
                HOLD,
                "P2 带量突破且浮盈 %.2fR -> 不因到目标而平仓，继续持有" % profit_R,
                m, evidence=evidence)

    # ------------------------------- P3 分批止盈
    if pos.target_price is not None:
        reached = pos.sign * (price - pos.target_price) >= 0
    else:
        reached = profit_R >= cfg.target_1_R

    if (reached and profit_R >= cfg.target_1_R
            and pos.partials_done < cfg.max_partials):
        half = pos.qty / 2.0
        qty_after = pos.qty - half
        # 剩余仓位止损抬到 +1R、目标设为 +3R —— 一律按**减仓后**的 qty 折算，
        # 保证「标注几 R」与「该价位实际几 R」数值恒等。
        new_stop = _level_for_R(pos, 1.0, qty_after)
        new_target = _level_for_R(pos, 3.0, qty_after)
        return GuardDecision(
            PARTIAL_TP,
            "P3 达到第一目标 %.2fR -> 平一半，剩余止损抬到 +1R（价位 %.4g）"
            % (profit_R, new_stop),
            m, close_qty=half, new_qty=qty_after,
            new_stop=new_stop, new_target=new_target)

    # ------------------------------- 止损棘轮（只朝有利方向）
    #   无止损档案时不做棘轮：MOVE_STOP 会把 stop 重新设成正数，
    #   等于系统绕个弯又把用户的止损管回去了。
    ratchet = None if _no_stop else _ratchet_stop(pos, price, cfg, profit_R)
    if ratchet is not None:
        return ratchet

    # ------------------------------- P4 加仓（仅浮盈方向）
    add = _maybe_add(pos, price, cfg, kline, m, profit_R)
    if add is not None:
        return add

    return GuardDecision(HOLD, "P5 无动作条件成立，继续持有", m)


def _ratchet_stop(pos: GuardPosition, price: float, cfg: GuardConfig,
                  profit_R: float) -> Optional[GuardDecision]:
    """浮盈达标就抬止损：>=1R 抬到保本（含手续费），>=2R 抬到 +1R。只抬不降。"""
    fee = cfg.fee_bps / 10000.0
    candidates = []
    if profit_R >= 1.0:
        candidates.append(("1R 抬到保本", pos.avg_entry * (1 + fee * pos.sign)))
    if profit_R >= 2.0:
        per_unit_R = pos.initial_risk / pos.qty
        candidates.append(("2R 抬到 +1R", pos.avg_entry + pos.sign * per_unit_R))
    if not candidates:
        return None
    # 取最有利的那个，且必须严格优于现有止损
    best_label, best_stop = candidates[-1]
    if pos.sign * (best_stop - pos.stop_price) <= 0:
        return None
    return GuardDecision(MOVE_STOP, "止损棘轮：%s" % best_label,
                         _metrics(pos, price), new_stop=best_stop)


def _maybe_add(pos: GuardPosition, price: float, cfg: GuardConfig,
               kline: Optional[Any], m: dict,
               profit_R: float) -> Optional[GuardDecision]:
    """P4 加仓：浮盈 >= 0.5R + K线带量延续 + 还有次数 + 允许增加风险 + 加后总风险不变。"""
    if cfg.max_adds <= 0:
        return None
    if not pos.has_stop:
        # 加仓的整套推导（「加完总风险仍 <= R」）以「入场到止损的距离」为基础，
        # 没有止损就没有基准，也不该往一个没有风险线的仓上加码。
        return None
    if pos.adds_done >= cfg.max_adds:
        return None
    if not cfg.allow_new_risk:
        return None
    if profit_R < 0.5:
        return None
    if kline is None:
        return None
    if (getattr(kline, "volume_regime", None) != "放量"
            or (getattr(kline, "intent", None) or "") not in ("breakout", "continuation")):
        return None

    # 加仓量：目标总风险仍 <= R。加仓后止损同步抬到当前价下方 1 个原止损距离，
    # 使 (avg' - stop') * qty' <= R。
    add_qty = min(pos.qty / 2.0, pos.initial_risk / max(1e-9, pos.d_stop()) / 2.0)
    if add_qty <= 0:
        return None
    new_qty = pos.qty + add_qty
    new_avg = (pos.avg_entry * pos.qty + price * add_qty) / new_qty
    # 抬止损到「新均价 - 1个原止损距离」之上，保证不增加总风险
    proposed_stop = new_avg - pos.sign * (pos.initial_risk / new_qty)
    # 且必须严格优于现有止损（棘轮）
    if pos.sign * (proposed_stop - pos.stop_price) <= 0:
        proposed_stop = pos.stop_price
    return GuardDecision(
        ADD,
        "P4 浮盈 %.2fR + 带量延续 -> 加仓 %.6g，同步抬止损保持总风险不变"
        % (profit_R, add_qty),
        m, add_qty=add_qty, new_stop=proposed_stop, new_qty=new_qty,
        evidence=tuple(getattr(kline, "evidence", ()) or ()))


# --------------------------------------------------------------------- 不变量
def check_invariants(pos: GuardPosition, cfg: GuardConfig,
                     decision: Optional[GuardDecision] = None,
                     price: Optional[float] = None) -> list:
    """返回违反的不变量列表（空 = 通过）。实现验收用，文档 §10。"""
    bad = []
    if pos.d_liq() <= 0:
        bad.append("爆仓价在入场价的错误一侧（d_liq=%.6g）" % pos.d_liq())
    # 止损必须落在爆仓价的安全一侧，否则止损永远不会先触发
    if pos.d_liq() > 0 and pos.sign * (pos.stop_price - pos.liq_price) <= 0:
        bad.append("止损 %.6g 未在爆仓价 %.6g 的安全一侧"
                   % (pos.stop_price, pos.liq_price))
    # 以下只在止损仍在亏损侧（d_stop>0）时有意义。
    # 止损抬到盈利侧是正常的止盈锁仓，不是错误。
    # ★ 没有止损时这些断言都不成立（没有「止损相对爆仓」这条关系可查），
    #   直接跳过 —— 但要注意这意味着**没有止损的仓在这里不受检查**，
    #   那件事由 `invariants.py` 的 I1/I2 负责（它们专门盯裁决 C）。
    if pos.has_stop and pos.d_stop() > 0:
        if pos.d_liq() < cfg.safety_multiple * pos.d_stop():
            bad.append("爆仓距离 %.6g < %.2f 倍止损距离 %.6g"
                       % (pos.d_liq(), cfg.safety_multiple, pos.d_stop()))
        risk = pos.risk_at_stop()
        if risk > cfg.risk_per_trade + 1e-9:
            bad.append("止损处风险 %.4fU 超过 R=%.4fU" % (risk, cfg.risk_per_trade))

    if decision is not None:
        if decision.new_stop is not None:
            if pos.sign * (decision.new_stop - pos.stop_price) < 0 and decision.action == MOVE_STOP:
                if not (decision.action == MOVE_STOP and "恐慌插针" in decision.reason):
                    bad.append("止损被朝不利方向移动（棘轮被破坏）")
        if decision.close_qty is not None and decision.close_qty > pos.qty + 1e-9:
            bad.append("平仓量 %.6g 超过持仓 %.6g" % (decision.close_qty, pos.qty))
        if decision.action == ADD and decision.new_stop is not None:
            new_qty = decision.new_qty or pos.qty
            new_avg = (pos.avg_entry * pos.qty + (price or pos.avg_entry) * (decision.add_qty or 0)) / new_qty
            after = abs(new_avg - decision.new_stop) * new_qty
            if after > cfg.risk_per_trade + 1e-6:
                bad.append("加仓后总风险 %.4fU 超过 R=%.4fU" % (after, cfg.risk_per_trade))
    return bad


def apply_decision(pos: GuardPosition, decision: GuardDecision) -> GuardPosition:
    """把决策落到持仓上（不涉及下单，仅供回测与测试）。"""
    if decision.action in (HOLD,):
        return pos
    out = replace(pos)
    # 真实成交价：优先用决策里记录的现价，绝不臆造（历史缺陷：曾用 target_price，
    # 该字段为 None 时回退到均价，导致分批止盈的已实现盈亏恒为 0）。
    exec_price = decision.metrics.get("price")

    if decision.action == REDUCE:
        out.qty = decision.new_qty if decision.new_qty is not None else pos.qty
        out.liq_price = _scale_liq_for_qty(pos, out.qty)
    elif decision.action in (EXIT_STOP, EXIT_STRUCTURE):
        out.state = ST_CLOSING
        px = exec_price if exec_price is not None else pos.stop_price
        # 离场必须把 qty 归零：否则已实现盈亏与残余浮动盈亏会重复计算，
        # 汇总时凭空多出一笔并不存在的浮动损益。
        out.realized_pnl = pos.realized_pnl + pos.sign * (px - pos.avg_entry) * pos.qty
        out.qty = 0.0
    elif decision.action == PARTIAL_TP:
        out.qty = decision.new_qty if decision.new_qty is not None else pos.qty
        # 只对**平掉的那部分**记盈亏，用真实成交价
        close_qty = decision.close_qty or 0.0
        px = exec_price if exec_price is not None else pos.avg_entry
        out.realized_pnl = pos.realized_pnl + pos.sign * (px - pos.avg_entry) * close_qty
        out.partials_done = pos.partials_done + 1
        out.liq_price = _scale_liq_for_qty(pos, out.qty)
        if decision.new_stop is not None:
            out.stop_price = decision.new_stop
        if decision.new_target is not None:
            out.target_price = decision.new_target
    elif decision.action == MOVE_STOP:
        if decision.new_stop is not None:
            out.stop_price = decision.new_stop
        if "恐慌插针" in decision.reason:
            out.stop_delay_used = True
    elif decision.action == ADD:
        add_qty = decision.add_qty or 0.0
        if add_qty > 0:
            new_qty = pos.qty + add_qty
            px = decision.metrics.get("price", pos.avg_entry)
            out.avg_entry = (pos.avg_entry * pos.qty + px * add_qty) / new_qty
            out.qty = new_qty
            out.adds_done = pos.adds_done + 1
            if decision.new_stop is not None:
                out.stop_price = decision.new_stop
    return out

# -*- coding: utf-8 -*-
"""仓位与风险派生计算（《下单与守卫_运行规则.md》§3 / §4 / §6 的唯一实现）。

设计要点：
  1. 纯函数，无 IO、无全局状态 —— 可以被 Web、守卫、回测、测试同时调用，
     保证「配置页显示的数字」和「守卫实际用的数字」是同一份代码算出来的。
  2. 仓位由**风险定仓**（先有结构止损距离，再算名义仓位），
     保证金比例只是**上限校验**，不参与定仓。
     理由见文档 §3.1：把保证金比例当输入会让 40% 对应 0.57% 的止损，
     落在双边手续费+滑点（约 0.15%）的噪音里，物理上不可交易。
  3. 时区只在这里转换一次：用户口径北京时间(UTC+8) -> UTC。

★★★ 两个「R」的口径（2026-11-26 用户裁决，**已定案，别再重新讨论**）
=====================================================================

本项目同时有两个叫「R」的量。它们不是同一个东西，**也不该被统一** ——
各有各的用途，混用会直接把策略改错：

  ┌── A. 系统 R（止损 R）─────────────────────────────────────────┐
  │ 定义：入场价 − 止损价（单位是价格；乘手数 = 风险金额 U）        │
  │ 用途：定仓（本模块 `plan_position`）、记 PnL、`net_r`、费/R     │
  │ 位置：本模块 + `pending_plan._stop_distance()`                  │
  │ 典型：反包K 中位 0.364% × 价格 ≈ 221 点 ≈ 0.42U/0.01 手         │
  ├── B. 用户 R（振幅 R）─────────────────────────────────────────┤
  │ 定义：最高 − 最低（那一根 K 的振幅，单位也是价格）              │
  │ 用途：**只用反包K 的止盈基数**：target = 入场 + 0.6 × 振幅      │
  │ 位置：`engulf.amplitude()` / `engulf.TARGET_AMP_MULTIPLE`        │
  │ 典型：反包K 中位振幅 178 点，0.6 × 178 ≈ 107 点                 │
  └───────────────────────────────────────────────────────────────┘

为什么止盈基数是振幅而不是止损距离（用户原话）
------------------------------------------------
  「止盈 1R 的 R 不是止损距离啊，是最低点到最高点！反包K 振幅 300 点…
    你不能因为我们在更好的位置买到了，就缩短止盈距离」

  反包K 的限价入场在实体的 90% 位置，比收盘价更靠下。若拿止损距离当
  止盈基数，等于「因为我们买得便宜所以目标也压近」—— 那是把运气当策略。

两者的换算关系（实测中位，反包K 183.9 天 61 笔）
------------------------------------------------
      止损距离 ≈ 0.364% × 价格
      0.6 × 振幅 ≈ 0.71 × 止损距离

  ⇒ **「0.6 倍振幅」的止盈兑现时，记账上是约 +0.71R（止损口径）。**

★ 记住这一条就够了：**定仓/记账/统计一律用止损 R（A）；反包K 的止盈
  目标用振幅 R（B）。** 看到反包K 的 `net_r = +0.7` 不是「没到 0.6」，
  那正是 0.6 倍振幅兑现；回测里「+0.333R」同样是止损口径，可以直接对比。
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import datetime, timezone, timedelta
from typing import Optional

from .constants import (DEFAULT_CAPITAL_U, DEFAULT_MAX_LEVERAGE,
                        DEFAULT_RISK_PCT)
from .policy import SAFETY_MULTIPLE

# 用户口径时区：北京时间 UTC+8（固定偏移，无夏令时，故不用 zoneinfo 依赖）
BEIJING = timezone(timedelta(hours=8), "Asia/Shanghai")

# 维持保证金率近似（BTC/ETH 小仓位一档）。生产应改为按交易所档位表读取。
DEFAULT_MAINTENANCE_MARGIN_RATE = 0.005
# 安全倍数：爆仓距离必须是止损距离的这么多倍，保证「止损永远先于爆仓触发」
#
# ★ 2026-11-30（INV-2 口径单一载体）：改为引用 `policy.SAFETY_MULTIPLE`。
#   改之前这个值有**三份**独立定义（这里、`GuardConfig.safety_multiple` 默认值、
#   引擎 `_guard_config_for_observe()` 里的字面量 2.5）——
#   改任意一份都会被另一份静默覆盖：配置改了、行为没变、不报错。
DEFAULT_SAFETY_MULTIPLE = SAFETY_MULTIPLE

#: `plan_position()` 的单笔保证金上限（占本金 %）。**唯一来源**。
#:
#: ★★ 2026-12-03（SIZE-CAP）：这个数曾经有两个值，页面说 40、引擎用 100。
#:
#:   配置页 `web/app.py::_sizing_view()` 构造 `SizingConfig(capital, risk_pct,
#:   leverage)` 时**不传** margin_cap_pct，于是拿到 dataclass 默认值 40.0 →
#:   页面上写着「单笔保证金上限 40 U」。
#:   而引擎 `_sizing_params()` 里硬编码 `"sizing.margin_cap_pct": 100.0`
#:   （注释还写着「配置页也不暴露它」—— 那句话本身就是错的）。
#:
#:   后果不是「页面显示不准」这么轻：
#:     ① 页面承诺的 40U 从来没生效，引擎实际允许一张单吃掉**全部本金**；
#:     ② 两边的数不一致，任何一边改动都会被另一边静默覆盖。
#:
#:   ★ 为什么最终定 **100**（而不是把引擎改成 40）—— 实测数据说话：
#:
#:     把 pending 路径改成 40% 后，12 个测试立刻变红，原因不是"挡掉了太大的单"，
#:     而是**小本金根本开不出最小手数**：
#:       本金 50U、杠杆 22x、价格 78000、步长 0.009 手
#:       → 最小手数名义 702U → 保证金 31.91U = **本金的 63.8%**
#:     任何低于 64% 的上限都会把这个账户锁死，一手都开不出来。
#:
#:     本金 100U、杠杆 83x 时同一个约束只有 19.3%，看似宽松 —— 但
#:     40% 又没有普遍性：它永远是「最小手数保证金 / 本金」的函数，
#:     而这个比值随本金、杠杆、价格一起变。
#:
#:   所以这里的语义是「**不额外截断**」：
#:     真正管住"这张单开不开得出来"的是**可用保证金**（`GATE_MARGIN` 闸，
#:     读 `availableBalance`，并且区分"过期/查不到/真的不够"三种情况）。
#:     这一层再套一个固定百分比，只会在小账户上变成静默锁死。
#:
#:   ★ 要「别开太大」，正确的手在**风险预算**：`sizing.risk_pct`。
#:     实测 20% → 15% 让三引线手数 0.119 → 0.099（风险 20U → 15U）。
#:     用保证金上限去管大小会连带把最小手数一起掐掉。
#:
#: ★★ 2026-12-03（用户裁决）：定 **90%**，并同步把单笔兜底降到 0.020 BTC。
#:   ★ 下面这些 22x / 83x / 50U 的算式是**当时的裁决记录**（历史），不是现行
#:     口径：现行缺省是 100U / 20% / 100x（见 `trading/constants.py`）。
#:     保留它们是为了留住「为什么是这个数」的推理链，不要在别处**引用**它们
#:     去推算预算 —— 那会得到一个早已失效的数。
#:   这两个数是**一起**给的，必须一起看，否则又会互斥：
#:       兜底 0.020 × 价格 51727 ÷ 83x = 12.46U 保证金 = 本金的 12.5%
#:   12.5% 远在 90% 以内，所以「最小手数兜底」与「保证金上限」不再打架。
#:   90% 的余量同时留住了「差一点点就让这一单开出去」的意图 ——
#:   它不是 100%：一张单最多吃掉九成本金，剩下的一成是手续费与
#:   标记价波动的缓冲，避免下单瞬间被 -2019 打回。
DEFAULT_MARGIN_CAP_PCT = 90.0

#: 手数兜底：**每 100U 本金**对应的最小挂单手数（BTC）。
#:
#: ★ 用户 2026-11-26 口径（两轮，取最终版）：
#:   先是「每次挂单至少 0.015，分三次至少 0.045，不分三次至少 0.03」，
#:   试算后发现 0.045 手光保证金就要 124U、而权益只有 114U，于是改成
#:   **「改成每份 0.01 吧，留几次亏损后第二次开不出仓的机会」** ——
#:   三档合计 0.03，与单笔不分档的 0.03 恰好一致。
#:
#:   用户同轮的底线（记在这里，省得下次再问）：
#:     「我是能接受一次开仓信号最多损失 20U 的！114U 亏完了都没事」
#:   即 20U 是**可接受上限**，不是每次都要打满 —— 所以保守取值是对的。
#:
#: 为什么需要它：风险定仓算出来的手数经常只有 0.0074 这种量级，
#: 用户「完全没感觉」。兜底是**体验**要求，不是风险要求。
#:
#: ★★ 兜底不能无条件生效 —— 它会与两个硬约束打架，见 `min_order_qty()`
#:    的文档与 `engine._pending_size()` 的处理：
#:      · 保证金上限（本金 x 杠杆上限 决定「撑得起多少手」；22x 时代是
#:        0.0366 BTC / 100U，100x 上限下这个数放大 4.5 倍 —— 但**实际杠杆
#:        逐笔推导**，真正卡住的是 `plan_position()` 收到的那个 `leverage`，
#:        不是 `constants.DEFAULT_MAX_LEVERAGE`）
#:      · 单笔风险 R（手数变大 = 真亏更多）
MIN_QTY_PER_100U = 0.010
#: 不分档（单笔一次挂出）时的兜底，同样按每 100U 本金算。
#:
#: ★ 与「三档 × 0.01 = 0.03」数值相同是**巧合，不是同一个数** ——
#:   所以分两个常量写，不许合并成 `tranches * MIN_QTY_PER_100U`：
#:   将来单笔兜底调到 0.02 时，三档的每档兜底不该跟着变。
MIN_QTY_SINGLE_PER_100U = 0.020

#: 手数兜底的**风险上限**：每 100U 本金，一次开仓信号最多亏多少 U。
#:
#: ★ 用户 2026-11-26 原话：「我是能接受一次开仓信号最多损失 20U 的！
#:   114U 亏完了都没事」—— 这是**可接受上限**（红线），不是目标。
#:
#: ★★ 为什么必须有它：兜底会让实际风险脱离风险预算。
#:    实测三引线止损 1.547%、兜底 0.03 手 → 真亏 28.3U，
#:    比风险预算(8U)高 3.5 倍、比用户红线(20U)高 41%。
#:    没有这道闸，「最多丢 20U」就成了一句假的承诺。
#:
#: 与手数兜底一样按本金比例跟随（200U 本金 → 40U）。
#:
#: ★★ 2026-12-14：这个数**就是单笔风险预算**（20% x 100U = 20U），所以直接
#:   引用唯一真源，不再写一个独立的 20.0。用户同一轮的口径是
#:   「没有安全天花板一说，永远只有单笔最大风险一说」——
#:   「单笔最大风险」= `sizing.risk_pct`，不存在比它更大的第二个上限。
#:   ★ 两个来源时它们会分叉：risk_pct 改成 20 而这里还写着 20U，在 100U 上
#:     看不出差别，本金一变 300U 就差 3 倍（60U vs 20U）。
MAX_RISK_PER_SIGNAL_PER_100U = float(DEFAULT_RISK_PCT)


def max_risk_usd(capital: float) -> float:
    """一次开仓信号允许的最大亏损（U）。按本金比例跟随。

    ★ 与 `min_order_qty()` 同源同尺度：两者都随本金等比放大，
      所以 100U 上的「0.03 手 / 20U」到 200U 变成「0.06 手 / 40U」，
      不会出现「兜底放大了但风险上限没放大」的错位。
    """
    cap = float(capital or 0.0)
    if cap <= 0:
        return 0.0
    return float(MAX_RISK_PER_SIGNAL_PER_100U) * cap / 100.0



def min_order_qty(capital: float, tranches: int = 1) -> float:
    """这笔计划的最小手数（兜底）。按本金比例跟随。

    Args:
        capital: 账户本金（U）。
        tranches: 这次一共挂几档。1 = 单笔一次挂出；3 = 反包三档。

    Returns:
        最小手数（BTC）。本金 <= 0 时返回 0（调用方会在别处拒绝）。

    ★ 为什么按 `tranches` 分叉而不是按 `kind`：

      「分三次」是**手数分摊结构**，不是形态属性。将来任何多档策略都该走同一
      条规则，而写死 `if kind == KIND_ENGULF` 会让下一个多档策略悄悄沿用单笔
      的 0.03 兜底（总仓变成应有值的两倍）。

    ★ 口径对照（100U 本金）：

          单笔一次挂出       0.030
          三档（各 0.010）   0.030 合计

      200U 本金时全部翻倍：0.060 / 各 0.020（合计 0.060）。
      —— 「跟随倍数变化」就是这个意思，除数是本金而不是硬编码。

    ★ 为什么三档合计和单笔一样大：用户 2026-11-26 明确要求
      「留几次亏损后第二次开不出仓的机会」—— 单次信号最多亏 8~20U，
      三档摊开只是把同一笔风险切小，不是把总敞口做大。
    """
    cap = float(capital or 0.0)
    if cap <= 0:
        return 0.0
    per = (MIN_QTY_PER_100U if int(tranches) > 1 else MIN_QTY_SINGLE_PER_100U)
    return float(per) * cap / 100.0



@dataclass(frozen=True)
class SizingConfig:
    """三个可配置输入 + 两个物理常数。Web 配置页编辑的就是前三个。

    ★★ 三个缺省值**只引用唯一真源**（`trading/constants.py`），不许写字面量：
      以前这里写着 100.0 / 5.0 / 22.0，而 `config.TradingCfg` 写着
      50.0 / 5.0 / 22.0、`settings.DEFAULTS` 又写着 50.0 / 5.0 / 22.0 ——
      同一件事三个来源，改一处不改另一处就是「页面显示 A、实际按 B 下单」。
      守门测试：`tests/test_sizing_single_source_1214.py`。
    """

    capital: float = DEFAULT_CAPITAL_U     # 账户本金 U
    risk_pct: float = DEFAULT_RISK_PCT     # 每笔风险占本金 %（不是 U）
    leverage: float = DEFAULT_MAX_LEVERAGE  # 杠杆**上限**（实际杠杆逐笔推导）
    margin_cap_pct: float = DEFAULT_MARGIN_CAP_PCT  # 单笔保证金占本金上限 %
    maintenance_margin_rate: float = DEFAULT_MAINTENANCE_MARGIN_RATE
    safety_multiple: float = DEFAULT_SAFETY_MULTIPLE

    def __post_init__(self) -> None:
        if self.capital <= 0:
            raise ValueError("本金必须为正: %r" % (self.capital,))
        if not 0 < self.risk_pct <= 100:
            raise ValueError("风险比例必须在 (0,100]: %r" % (self.risk_pct,))
        if self.leverage <= 1:
            raise ValueError("杠杆必须 > 1: %r" % (self.leverage,))
        if self.maintenance_margin_rate <= 0:
            raise ValueError("维持保证金率必须为正")
        if self.safety_multiple <= 0:
            raise ValueError("安全倍数必须为正")
        # 1/L - m 必须为正，否则「爆仓距离」为零或负，任何仓位都瞬间爆掉
        if 1.0 / self.leverage - self.maintenance_margin_rate <= 0:
            raise ValueError(
                "杠杆过高：1/%r - %r <= 0，爆仓距离非正（上限约 %.0f 倍）"
                % (self.leverage, self.maintenance_margin_rate,
                   1.0 / self.maintenance_margin_rate))


@dataclass(frozen=True)
class Derived:
    """配置页要显示的四行 + 若干辅助量。全部由 SizingConfig 推导。"""

    risk_per_trade: float        # 第1行 R（向下取整，U）
    liq_distance_pct: float      # 第2行 爆仓距离 %
    max_stop_distance_pct: float  # 第3行 止损距离上限 %
    margin_cap_amount: float     # 第4行 单笔保证金上限 U
    lives: int                   # 生命数 = floor(本金 / R)
    notional_at_max_stop: float  # 止损用满上限时的名义仓位（参考）

    def as_rows(self) -> list:
        """给 Web 配置页直接渲染的四行。"""
        return [
            {"label": "每笔风险 R", "value": "%g U" % self.risk_per_trade},
            {"label": "爆仓距离", "value": "%.3f%%" % self.liq_distance_pct},
            {"label": "止损距离上限", "value": "%.3f%%" % self.max_stop_distance_pct},
            {"label": "单笔保证金上限", "value": "%g U" % self.margin_cap_amount},
        ]


def derive(cfg: SizingConfig) -> Derived:
    """把配置算成四行派生结果。改任何输入都会立刻反映到这里。

    ★★ 口径边界（2026-12-14 **已定案**：最小止损概念已从全系统删除）：

      `max_stop_distance_pct = (1/L - mmr) / safety_multiple`。若直接拿
      `constants.DEFAULT_MAX_LEVERAGE` 当 L 代进来，得到

          爆仓距离 = 1/L - 0.5%
          止损上限 = 爆仓距离 / 2.5

      ★ 这里曾写着一个「0.2% 上限 与 0.8% 最小止损交叉」的矛盾 —— 那个矛盾的
        **另一侧已经不存在了**（用户 2026-12-14 裁决「最小止损从全系统删除」，
        删的是概念，不是改 0）。现在只剩单侧上界：

          · 止损**不许宽于**本上限（否则爆仓先于止损触发）；
          · 没有下界 —— 结构说多宽就多宽，杠杆随之变化。

      本值对挂单链路仍然只是一个**配置页展示值**：引擎传进去的是逐笔推导的
      **实际**杠杆（`resolve_leverage()`），所以展示值与实际下单不会打架。

      ★ 没有顺手把 `safety_multiple` 调小或删掉这道闸：那会改「止损必须先于
        爆仓」这条物理不变式，属于新口径，必须由用户裁决。
    """
    R = math.floor(cfg.capital * cfg.risk_pct / 100.0)
    if R < 1:
        R = 0  # 本金太小，连 1U 风险都分不出来 -> 0 表示不可交易
    liq_dist = (1.0 / cfg.leverage - cfg.maintenance_margin_rate) * 100.0
    max_stop = liq_dist / cfg.safety_multiple
    margin_cap = cfg.capital * cfg.margin_cap_pct / 100.0
    lives = int(cfg.capital // R) if R > 0 else 0
    notional_at_max = (R / (max_stop / 100.0)) if (R > 0 and max_stop > 0) else 0.0
    return Derived(
        risk_per_trade=float(R),
        liq_distance_pct=liq_dist,
        max_stop_distance_pct=max_stop,
        margin_cap_amount=margin_cap,
        lives=lives,
        notional_at_max_stop=notional_at_max,
    )


# ------------------------------------------------------------------ 杠杆推导
#
# ★★ 为什么杠杆必须**由止损距离推出来**，不能是一个固定配置：
#
#   用户 2026-11-26 定下「杠杆是结果不是前提」：
#
#     「你还是没懂我的意思，先算出止损位…我当做这笔最大损失20U，100U 的本金…
#       假如你用50U保证金开仓和用100U开仓，都是损失20U，止损距离是不是
#       也不一样，你要根据实际情况算」
#
#   仓位由风险定仓决定（`notional = R / 止损%`）。同一个 R、越窄的止损 →
#   越大的名义仓位 → 越大的杠杆才装得下。固定 22 倍只对「止损 ≥ 0.36%」
#   成立；止损收到 0.20% 时 22 倍装不下，仓位会被保证金上限砍掉一半，
#   而**不会报错**。
#
#   两个约束同时成立才算可行：
#     ① 保证金装得下：notional / L <= 可用保证金  →  L >= notional / 保证金
#     ② 止损先于爆仓：(1/L − mmr) >= 安全倍数 × 止损%
#                     →  L <= 1 / (安全倍数 × 止损% + mmr)


def max_leverage_for_stop(stop_distance_pct: float,
                          maintenance_margin_rate: float =
                          DEFAULT_MAINTENANCE_MARGIN_RATE,
                          safety_multiple: float = DEFAULT_SAFETY_MULTIPLE
                          ) -> float:
    """给定止损距离，**安全**的杠杆上限（爆仓距离仍 >= 安全倍数 × 止损）。

    推导：``liq_dist = 1/L − mmr``，要求 ``liq_dist >= safety_multiple × d``

        ``1/L − mmr >= m × d``  →  ``L <= 1 / (m × d + mmr)``

    Args:
        stop_distance_pct: 止损距离（%）。例如 0.364 表示 0.364%。
        maintenance_margin_rate: 维持保证金率，默认 0.005。
        safety_multiple: 安全倍数，默认 2.5。

    Returns:
        杠杆上限（> 0）。`stop_distance_pct <= 0` 或分母 <= 0 时返回 0
        （= 不可能，调用方必须拒绝）。

    ★ 例（mmr=0.005, m=2.5）：

        止损 0.200% → 1/(0.005+0.005) = 100.0x
        止损 0.364% → 1/(0.0091+0.005) = 71.0x
        止损 1.547% → 1/(0.038675+0.005) = 22.9x   ← 三引线实测止损
    """
    d = float(stop_distance_pct)
    if d <= 0:
        return 0.0
    denom = float(safety_multiple) * (d / 100.0) + float(
        maintenance_margin_rate)
    if denom <= 0:
        return 0.0
    return 1.0 / denom


def required_leverage(risk_usd: float, stop_distance_pct: float,
                      available_margin: float) -> float:
    """装下这笔风险所需的**最小**杠杆。

    ``notional = risk_usd / (stop_distance_pct/100)``，再除以可用保证金。

    Args:
        risk_usd: 这笔愿意亏的钱（U）。
        stop_distance_pct: 止损距离（%）。
        available_margin: 这笔能占用的保证金（U），通常是权益。

    Returns:
        所需杠杆。任一参数非正时返回 0（= 不可能）。

    ★ 例（R=20U、权益 114U）：

        止损 0.364% → 名义 5495U → 48.2x
        止损 0.200% → 名义 10000U → 87.7x   ← 超过 55x 上限 → 必须拒单
    """
    r = float(risk_usd or 0.0)
    d = float(stop_distance_pct or 0.0)
    m = float(available_margin or 0.0)
    if r <= 0 or d <= 0 or m <= 0:
        return 0.0
    notional = r / (d / 100.0)
    return notional / m


@dataclass(frozen=True)
class LeveragePlan:
    """一个止损距离上，杠杆与「能装下多少风险」的结论。"""

    leverage: float            # 最终采用的杠杆（不可行时为 0）
    required: float            # 装下**请求的**风险所需的最小杠杆
    safe_max: float            # 安全上限（爆仓距离约束）
    cap: float                 # 配置允许的上限
    ok: bool
    #: 实际采用的风险（U）。窄止损装不下请求值时会被压小。
    risk_usd: float = 0.0
    #: 风险有没有因为杠杆/保证金被压下来。
    risk_capped: bool = False
    reason: str = ""

    def as_dict(self) -> dict:
        return {"leverage": self.leverage, "required": self.required,
                "safe_max": self.safe_max, "cap": self.cap,
                "ok": self.ok, "risk_usd": self.risk_usd,
                "risk_capped": self.risk_capped, "reason": self.reason}


def resolve_leverage(risk_usd: float, stop_distance_pct: float,
                     available_margin: float, cap: float,
                     maintenance_margin_rate: float =
                     DEFAULT_MAINTENANCE_MARGIN_RATE,
                     safety_multiple: float = DEFAULT_SAFETY_MULTIPLE,
                     allow_shrink: bool = False) -> LeveragePlan:
    """把「需要多少杠杆」和「最多能用多少杠杆」合起来裁决。

    Args:
        risk_usd: 这笔**最多**愿意亏的钱（U）。用户口径是「最大损失 20U」。
        stop_distance_pct: 止损距离（%）。
        available_margin: 可用于这笔的保证金基数（U）。★ 传**权益**
            （不是「权益 × 保证金上限%」）—— 保证金上限由
            `plan_position()` 自己按 `margin_cap_pct` 判，两者是**独立**约束，
            混成一个参数会把上限算两遍。
        cap: 配置允许的杠杆上限（`sizing.leverage`）。
        maintenance_margin_rate / safety_multiple: 见 `max_leverage_for_stop`。
        allow_shrink: 装不下请求风险时，是**压风险**（True）还是**拒单**（False）。

    Returns:
        `LeveragePlan`。`ok=False` 表示这一笔不可行。

    ★★ 裁决优先级：

        1. 参数非法（风险/止损/保证金/上限 有非正）→ 拒绝。
        2. 采用杠杆 = `min(cap, safe_max)` —— 配置上限与爆仓约束的交集。
           **不是** `required`。
        3. 装得下的最大风险 ``risk_fit``（见下）。
        4. `risk_fit >= 请求风险` → 用请求值；
           否则 `allow_shrink` 时压到 `risk_fit`，否则拒绝。

    ★ 为什么采用 `min(cap, safe_max)` 而不是 `required`（这条很容易写错）：

      `required = notional / 权益`，若直接拿它当杠杆，代回去就是
      `margin = notional / required = 权益` —— **保证金永远吃掉 100% 权益**，
      一出现浮亏权益就跌到保证金要求之下 → 直接被强平，根本走不到止损。
      逐笔实测（反包）：required 中位 48.2 倍，55 倍下保证金只占 83% 权益。

    ★★ `risk_fit` 的推导（正确写法，别简化）：

      令 ``x = L × 止损%``，则
          名义 = 风险 / 止损%          保证金 = 名义 / L = 风险 / x
      约束是「保证金 + 最大亏损 ≤ 可用保证金」：

          ``风险/x + 风险 ≤ M``  →  ``风险 ≤ M × x / (1 + x)``

      ★ 常见错法 ``risk_fit = M × x``（漏掉 `/ (1+x)`）：那样保证金恰好
        占满 100% 权益，一浮亏就被强平。反包实测 0.364% 止损、55 倍下，
        正确值 19.0U（保证金 95.0U，合计 114U 刚好用尽），错法给 20.0U。

    ★★ `allow_shrink` 为什么要按形态开关（用户 2026-11-26 裁决）：

      只有**反包K**用压风险（方案甲-2）。理由：它的止损随振幅变化很宽
      （实测 0.214%~1.722%），窄止损那 33% 的信号在 55 倍下装不下 20U，
      直接拒单会丢掉它们（0.22 笔/天、+1.61 U/天）；压风险保留全部信号
      （0.33 笔/天、+2.02 U/天），而「最大损失 20U」本来就是**上限**。

      原有三条形态必须保持老契约「风险恰好用满 R，装不下就拒单」——
      它们的止损稳定在 1.5% 附近，压风险会让 `qty × (止损+成本) = R`
      这条被测试钉死的不变式失效（实测会把 2U 压成 0.94U）。
    """
    r = float(risk_usd or 0.0)
    d = float(stop_distance_pct or 0.0)
    m = float(available_margin or 0.0)
    c = float(cap or 0.0)
    safe = max_leverage_for_stop(d, maintenance_margin_rate, safety_multiple)
    need = required_leverage(r, d, m)

    if r <= 0:
        return LeveragePlan(0.0, need, safe, c, False, reason="风险预算为 0")
    if d <= 0:
        return LeveragePlan(0.0, need, safe, c, False, reason="止损距离为 0")
    if m <= 0:
        return LeveragePlan(0.0, need, safe, c, False, reason="可用保证金为 0")
    if c <= 1.0:
        return LeveragePlan(0.0, need, safe, c, False,
                            reason="杠杆上限必须 > 1（当前 %g）" % c)
    if safe <= 0:
        return LeveragePlan(0.0, need, safe, c, False,
                            reason="安全杠杆上限为 0（止损或参数非法）")

    usable = min(c, safe)
    x = usable * (d / 100.0)
    risk_fit = m * x / (1.0 + x) if x > 0 else 0.0
    if risk_fit <= 0:
        return LeveragePlan(0.0, need, safe, c, False,
                            reason="装得下的风险为 0（保证金或止损过小）")
    if risk_fit + 1e-9 < r:
        if not allow_shrink:
            return LeveragePlan(
                0.0, need, safe, c, False,
                reason=("止损 %.3f%% 下，%.1f 倍杠杆装 %.2fU 风险会吃光保证金"
                        "（最多只能承担 %.2fU）" % (d, usable, r, risk_fit)))
        reason = ("止损 %.3f%% 太窄：%.1fU 风险需 %.1f 倍杠杆，"
                  "%.1f 倍下（留出亏损缓冲）只能承担 %.2fU（已降至 %.2fU）"
                  % (d, r, need, usable, risk_fit, risk_fit))
        return LeveragePlan(float(usable), need, safe, c, True,
                            risk_usd=float(risk_fit), risk_capped=True,
                            reason=reason)
    return LeveragePlan(float(usable), need, safe, c, True,
                        risk_usd=float(r), risk_capped=False, reason="")


@dataclass(frozen=True)
class PositionPlan:
    """给定一个结构止损距离，算出来的仓位方案 + 是否允许开仓。

    ★ `qty` / `floor_applied` / `risk_at_floor` 是 2026-11-26 加的手数兜底产物。

      兜底必须在**这里**算，不能在引擎里另算一遍 —— 否则「配置页显示的名义仓位」
      和「实际挂出去的手数」会各说各话，正是这个项目反复吃亏的「同一件事
      两个来源」。引擎只负责把 `min_qty` 传进来、把结论拿出去。
    """

    stop_distance_pct: float
    notional: float
    margin: float
    margin_pct_of_capital: float
    liq_buffer: float          # 爆仓距离 / 止损距离，必须 >= safety_multiple
    ok: bool
    reasons: tuple = field(default=())
    #: 最终手数（已应用兜底并取整到步长）。未传价格/步长时为 0。
    qty: float = 0.0
    #: 兜底有没有真的把仓位放大。
    floor_applied: bool = False
    #: 兜底有没有被**风险上限**压下来（用户红线「最多损失 20U」）。
    floor_capped: bool = False
    #: 兜底之后的实际风险（U）。风控口径的 R 是 `derive().risk_per_trade`，
    #: 兜底生效后这个数会**大于**它 —— 必须让调用方看得见。
    risk_at_floor: float = 0.0

    def as_dict(self) -> dict:
        return {
            "stop_distance_pct": self.stop_distance_pct,
            "notional": self.notional,
            "margin": self.margin,
            "margin_pct_of_capital": self.margin_pct_of_capital,
            "liq_buffer": self.liq_buffer,
            "ok": self.ok,
            "reasons": list(self.reasons),
            "qty": self.qty,
            "floor_applied": self.floor_applied,
            "floor_capped": self.floor_capped,
            "risk_at_floor": self.risk_at_floor,
        }


def plan_position(cfg: SizingConfig, stop_distance_pct: float,
                  price: float = 0.0, qty_step: float = 0.0,
                  min_qty: float = 0.0,
                  max_risk: float = 0.0) -> PositionPlan:
    """按结构止损距离定仓（风险定仓），并逐条检查开仓前置门（文档 §4.2）。

    stop_distance_pct: 结构止损距离，正数，单位 %。例如 1.2 表示 1.2%。

    Args:
        price: 入场价。给 0 表示**不启用**手数换算与兜底（老行为）。
        qty_step: 交易所手数步长（如 0.001）。
        min_qty: 手数兜底（见 `min_order_qty`）。0 = 不兜底。
        max_risk: 兜底后允许的最大亏损（U），见 `max_risk_usd`。0 = 不限制。

    ★★ 兜底的优先级（安全闸不许被兜底绕过）：

        1. 风险定仓算出 `qty_risk` —— 「按风险预算该下多少」。
        2. 兜底 `max(qty_risk, min_qty)` —— 用户要「至少 0.01/0.03」。
        3. **风险上限再压一次**：兜底使实际风险超过 `max_risk` 时，
           把兜底压回「刚好亏 `max_risk`」的手数（向下取整到步长）。
           —— 这是用户红线（「最多损失 20U」），优先级高于兜底。
        4. **保证金上限**：兜底后的保证金超上限 → 拒单，而不是让上限让路。
           上限是物理约束（开不出来），兜底是体验要求，物理约束必须赢。
        5. 兜底使实际风险 > 风险**预算**但 <= `max_risk` 时不拒绝
           （那是用户的明确取舍），但把 `risk_at_floor` 带出去，让日志看得见。

    ★ 为什么第 3 步和第 4 步处理方式不同（一个压、一个拒）：
      风险上限可以靠「下小一点」满足，压得住；保证金上限也可以靠下小一点
      满足，但那样会让手数掉到兜底以下，兜底就失去意义了 —— 与其静默缩水，
      不如明确拒单并写清缺口，让用户知道「这笔没挂出去」。
    """
    if stop_distance_pct <= 0:
        raise ValueError("止损距离必须为正: %r" % (stop_distance_pct,))

    d = derive(cfg)
    reasons = []

    # 名义仓位由风险倒推：N = R / d
    notional = d.risk_per_trade / (stop_distance_pct / 100.0) if d.risk_per_trade else 0.0
    margin = notional / cfg.leverage
    margin_pct = (margin / cfg.capital * 100.0) if cfg.capital else 0.0
    liq_buffer = d.liq_distance_pct / stop_distance_pct

    if d.risk_per_trade <= 0:
        reasons.append("本金过小，无法分出 1U 风险")
    # ★ 边界必须用容差比较。止损按设计**恰好等于**上限（仓位就是按
    # d_max 定的），而 `(d + cost)/price*100` 在浮点下会大出 1e-14 ——
    # 严格 `>` 会把本来合规的计划拒掉（实测 4/11）。
    # 这不是放宽：3%% 的止损对 1.618%% 的上限照样被拒。
    if stop_distance_pct > d.max_stop_distance_pct + 1e-4:
        reasons.append(
            "止损 %.3f%% 超过上限 %.3f%%（爆仓会先于止损触发）"
            % (stop_distance_pct, d.max_stop_distance_pct))
    # ★ 同一个边界问题的第二处。
    #
    #   `liq_buffer = 爆仓距离 / 止损距离`，而止损上限本来就是
    #   `爆仓距离 / 安全倍数` 算出来的 —— 所以恰好贴着边界时
    #   liq_buffer **就是** safety_multiple（理论上相等）。
    #   浮点下它会变成 2.4999999999，于是“恰好合规”被判成不合规。
    #   用相对容差（1e-9 也行，但除法会放大误差，用相对更稳）。
    if liq_buffer < cfg.safety_multiple * (1.0 - 1e-5):
        reasons.append(
            "爆仓缓冲 %.2f 倍 < 要求 %.2f 倍" % (liq_buffer, cfg.safety_multiple))

    # ---- 手数 / 兜底 / 风险上限 ----
    qty = 0.0
    floor_applied = False
    floor_capped = False
    risk_at_floor = 0.0
    margin_checked = margin
    if price > 0 and qty_step > 0:
        step = float(qty_step)
        # 1 手亏多少钱：risk_per_unit = 价 x 止损%
        risk_per_unit = price * (stop_distance_pct / 100.0)
        # 红线折算成手数（向下取整到步长 = 宁可少亏，不可多亏）
        qty_cap = None
        if max_risk and max_risk > 0 and risk_per_unit > 0:
            qty_cap = math.floor(
                float(max_risk) / risk_per_unit / step + 1e-9) * step
        qty_risk = math.floor(notional / price / step) * step
        # ★ 红线是**绝对上限**：连风险定仓也不许越。
        #   正常配置下不会触发（风险预算 8U < 红线 20U），
        #   但如果有人把 risk_pct 调到 30U，红线必须赢 ——
        #   否则「一次开仓信号最多损失 20U」就成了一句空话。
        if qty_cap is not None and qty_risk > qty_cap:
            qty_risk = qty_cap
        qty = qty_risk
        if min_qty and min_qty > 0 and qty_risk < min_qty:
            # 兜底也要落在步长网格上，且**只能向上取整**（往下就失去兜底意义）
            qty_floor = math.ceil(float(min_qty) / step - 1e-9) * step
            # 兜底同样不许越红线
            if qty_cap is not None and qty_floor > qty_cap:
                qty_floor = qty_cap
                floor_capped = True
            if qty_floor > qty_risk:
                qty = qty_floor
                floor_applied = True
        qty = round(qty, 10)
        if qty > 0:
            margin_checked = qty * price / cfg.leverage
            risk_at_floor = qty * price * (stop_distance_pct / 100.0)
        else:
            # ★★ 名义仓位还不到**一个步长**时，`ok` 不能是 True。
            #
            #   这里曾经静默放过：`qty_risk = floor(名义/价/步长)*步长` 得到 0，
            #   而 `ok` 只看保证金上限，于是 `plan_position` 说「可行」、
            #   手数是 0 —— 调用方要么自己再判一次（就成了两个来源），
            #   要么拿着 0 手去下单（交易所直接拒）。
            #
            #   实测触发：本金 50U、风险 2U、止损 5% → 名义 39.4U，
            #   而 78000 价位下 0.001 手 = 78U 名义 → 取整后 0。
            #   这不是「限仓」，是**这份本金开不出最小的一手**。
            reasons.append(
                "名义 %.2fU 不足一个步长（%.4f 手 ≈ %.2fU），无法下单"
                % (notional, step, step * price))

    if margin_checked > d.margin_cap_amount:
        reasons.append(
            "保证金 %.2fU 超过上限 %.2fU（占本金 %.1f%%）"
            % (margin_checked, d.margin_cap_amount,
               (margin_checked / cfg.capital * 100.0) if cfg.capital else 0.0))

    return PositionPlan(
        stop_distance_pct=stop_distance_pct,
        notional=notional,
        margin=margin_checked if price > 0 and qty_step > 0 else margin,
        margin_pct_of_capital=(margin_checked / cfg.capital * 100.0)
        if (price > 0 and qty_step > 0 and cfg.capital) else margin_pct,
        liq_buffer=liq_buffer,
        ok=not reasons,
        reasons=tuple(reasons),
        qty=qty,
        floor_applied=floor_applied,
        floor_capped=floor_capped,
        risk_at_floor=risk_at_floor,
    )


# ------------------------------------------------------------------ 开仓时段闸门
# 星期编号：周一=0 … 周日=6（与 datetime.weekday() 一致，全系统统一）
# 窗口用「一天内的分钟数」表示，[start, end)；end=1440 表示到当天 24:00
# 只用显式名字构造，禁止写裸数字当星期 —— 曾经把周日写成 5（那是周六），
# 会让闸门整体错一天且不报错。


def default_session_windows() -> dict:
    """默认开仓时段：周日 12:00 起，周一到周四全天，周五周六关闭。

    用户口径（北京时间）：故意跳过周五、周六与周日上午。
    """
    MON, TUE, WED, THU, FRI, SAT, SUN = range(7)
    return {
        MON: [(0, 1440)],
        TUE: [(0, 1440)],
        WED: [(0, 1440)],
        THU: [(0, 1440)],
        FRI: [],
        SAT: [],
        SUN: [(12 * 60, 1440)],
    }


@dataclass(frozen=True)
class SessionConfig:
    windows: dict = field(default_factory=default_session_windows)
    enabled: bool = True

    def to_beijing(self, ts_utc: datetime) -> datetime:
        if ts_utc.tzinfo is None:
            ts_utc = ts_utc.replace(tzinfo=timezone.utc)
        return ts_utc.astimezone(BEIJING)


def in_trade_window(cfg: SessionConfig, ts_utc: datetime) -> bool:
    """该 UTC 时刻是否允许**开新仓**（北京时间口径判定）。"""
    if not cfg.enabled:
        return True
    bj = cfg.to_beijing(ts_utc)
    minute = bj.hour * 60 + bj.minute
    for start, end in (cfg.windows.get(bj.weekday()) or []):
        if start <= minute < end:
            return True
    return False


def session_label(cfg: SessionConfig) -> str:
    """人类可读的时段描述，供日志与将来的配置页使用。"""
    names = ["周一", "周二", "周三", "周四", "周五", "周六", "周日"]
    parts = []
    for dow in range(7):
        wins = cfg.windows.get(dow) or []
        if not wins:
            parts.append("%s 关闭" % names[dow])
            continue
        seg = []
        for start, end in wins:
            seg.append("%02d:%02d-%02d:%02d" % (start // 60, start % 60, end // 60, end % 60))
        parts.append("%s %s" % (names[dow], "、".join(seg)))
    return "北京时间：" + "；".join(parts)

# -*- coding: utf-8 -*-
"""预期现实管理（原「盈利侧管理」）· 三次警惕规则。

★ 命名（2026-11-27 用户定案）：
  「盈利侧管理」一律改称**预期现实管理** —— 管的是
  「预期（止盈）与现实（走出来的行情）之间的落差」，
  不是「已经赚了多少」。

★ 两个 R 单位（定案，不再重开）：
  A. 系统 R = |入场 − 止损|。定仓、记账、`net_r` 全用它。
  B. 反包止盈基数 = 振幅 = 最高 − 最低（`engulf.py` 明确否决 c−l 口径）。
  本模块只用 A。

## 规则（用户 2026-11-27 逐条定案）

三次警惕，三项齐备 → 全平，``reason=target_failed_3warn``：

  ① 向下突破失败：价格自极值反抽 ≥ 0.5R（对空单：自最低点反弹 ≥ 0.5R）
  ② 回到入场价
  ③ 突破之前的边界（结构位）

约束：
  1. **同一根 K 最多计一次**（①②③ 优先级），避免一根大 K 把三件凑齐。
  2. 警惕一律用**收盘价**，插针不算（用户原话：「插针的不算」）。
  3. 站回可用**后续连续几根组合**确认，不必紧邻下一根。
  4. 系统仓与接管仓同一套规则（用户原话：「别管人工仓还是系统仓，
     对预期的管理都要一样」）。

## 参数来自回测（docs/REPORT-ERM-回测.md）

  MFE 激活阈值 **1.0R**、站回窗口 **N=1**。

  为什么不是 0.8R：n=9 的可信样本里，0.8R 唯一的增量触发就是那笔
  亏钱的（#3，实际 -0.08R 被做成 -0.30R）。#3 的 MFE 从未到 1.0R
  ——**没有利润需要保护**，提前出场只是把「接近打平」变成「确认亏损」。
  而 #41 的 MFE 是 1.08R，1.0R 闸门照样抓得住。

  为什么 N=1：跨所有阈值 N=1 单调最优（+0.63/+0.72/+0.93 全面优于
  N=2/3）。机制原因很直白——多等一根确认，就是让价格继续朝不利走。

  ⚠ 样本量只有 9 笔，结论标注「待积累复验」，不要当成已证实的边缘。
"""
from __future__ import annotations

from typing import Optional

# 回测定下的参数（改动必须重跑 tools/bt_erm.py）
MFE_ACTIVATE_R = 1.0
STAND_BACK_N = 1
REBOUND_R = 0.5          # ① 的反抽幅度

# 三项警惕
W1 = "break_failed"      # ① 向下突破失败（自极值反抽 >= 0.5R）
W2 = "back_to_entry"     # ② 回到入场价
W3 = "cross_boundary"    # ③ 突破之前的边界

REASON = "target_failed_3warn"

# 同一根 K 内的计次优先级（用户定案 ①②③）
_PRIORITY = (W1, W2, W3)


def _side_dir(side: str) -> int:
    return 1 if str(side).lower() == "long" else -1


def evaluate(closes: list, *, side: str, entry: float, stop: float,
             boundary: float, extreme: float,
             mfe_r: float, state: Optional[dict] = None) -> dict:
    """逐根收盘价推进三次警惕状态机。

    参数
    ----
    closes : 按时间升序的**收盘价**序列（警惕一律用收盘价，插针不算）
    side : "long" / "short"
    entry : 入场价
    stop : 止损价（算 R 用，A 口径）
    boundary : 结构边界（③ 的"之前边界"）
    extreme : 持仓期间的最有利价（用于 ① 的反抽判据）
    mfe_r : 当前最大浮盈 R（用于激活闸门）
    state : 复用上一轮的状态（``{"warned": set, "fired": bool}``）

    返回 ``{"warned": list, "count": int, "fire": bool, "reason": str}``
    """
    d = _side_dir(side)
    r = abs(float(entry) - float(stop))
    st = dict(state or {})
    warned = set(st.get("warned") or ())
    fired = bool(st.get("fired"))

    if r <= 0 or fired:
        return {"warned": sorted(warned), "count": len(warned),
                "fire": fired, "reason": REASON if fired else ""}

    # 激活闸门：没到 1.0R 不谈"保护利润"——没有利润可保护。
    if float(mfe_r) < MFE_ACTIVATE_R:
        return {"warned": sorted(warned), "count": len(warned),
                "fire": False, "reason": ""}

    # 站回窗口用「最近 N 根收盘都满足」确认，避免单根假信号。
    tail = list(closes)[-STAND_BACK_N:] if STAND_BACK_N > 0 else []
    if len(tail) < STAND_BACK_N:
        return {"warned": sorted(warned), "count": len(warned),
                "fire": False, "reason": ""}

    # ★ 同一根 K 最多计一次。
    #   正确语义：**一根 K 内若多项同时满足，只记优先级最高的那一项**；
    #   不同根可以各记一项（一根记 ①、下一根记 ② 是合法的）。
    #
    #   容易写错的地方：如果写成"每根只有一次额度、① 优先"，
    #   而 ① 是"自极值反抽 >= 0.5R"这种**一旦成立就永久成立**的判据，
    #   它会把每一根的额度都吃掉，②③ 永远轮不到 —— 三项永远凑不齐，
    #   规则静默失效（比不实现更糟：日志里看不出任何异常）。
    #   所以按"每根算全部命中项，取最高优先级且尚未记录的一项"来实现。
    for c in tail:
        c = float(c)
        hits = []
        # ① 自极值反抽 >= 0.5R（对空单是"自最低点向上反弹"）
        #    d=-1 时 (extreme - c)*(-1) = c - extreme > 0 即"高于最低点"
        if (float(extreme) - c) * d >= REBOUND_R * r:
            hits.append(W1)
        # ② 回到入场价（含越过）
        #    ★ 符号容易写反：要的是"朝不利方向回到入场价"。
        #      多单 d=1：c <= entry → (c-entry)*1 <= 0
        #      空单 d=-1：c >= entry → (c-entry)*(-1) <= 0
        #      统一成 `(c - entry) * d <= 0`。
        if (c - float(entry)) * d <= 0:
            hits.append(W2)
        # ③ 突破之前的边界（跌回/站回边界的另一侧）
        #    同 ② 的符号：越过边界之后又回到它的另一侧。
        if boundary and (c - float(boundary)) * d <= 0:
            hits.append(W3)
        # 取本根命中的最高优先级项；已被记录过的跳过
        for w in _PRIORITY:
            if w in hits and w not in warned:
                warned.add(w)
                break

    fire = all(w in warned for w in _PRIORITY)
    if fire:
        fired = True
    return {"warned": [w for w in _PRIORITY if w in warned],
            "count": len(warned), "fire": fire,
            "reason": REASON if fire else ""}


def boundary_from_bars(bars15: list, *, side: str, lookback: int = 16,
                       before_ts: int = 0) -> float:
    """用入场**之前**已收完的 15m 算结构边界。

    ★ 绝不能用含入场那一根的 bar：它的高/低点来自入场之后，
      拿它当"之前的边界"就是未来函数（回测里会凭空变好）。
      判据：只用 ``bar_open + 15min <= before_ts`` 的 bar。

    ★ 入参约定：``(ts, open, high, low, close)`` 五元组，
      与 ``bt_erm.py`` 的 ``load_bars`` 以及引擎 ``_bar_ohlcv`` 一致。
      统一成一种，避免"这里传三元组那里传五元组"的静默错位。
    """
    M15 = 900_000
    d = _side_dir(side)
    window = [b for b in (bars15 or []) if int(b[0]) + M15 <= int(before_ts)]
    if not window:
        return 0.0
    window = window[-int(lookback):]
    # ★★ 2026-11-29 修正方向（C 批）：③ 的边界必须站在**不利侧**。
    #
    #   规则本体（`evaluate` 里 ③ 那一条）是：
    #       (close - boundary) * d <= 0      # d: 多单 +1 / 空单 -1
    #   即「收盘价穿过了这个边界」。要让这件事代表**结构被破坏、
    #   原来的预期作废**，边界就必须在持仓的**反方向**一侧：
    #       · 多单 → 之前 N 根的**最低价**（跌破支撑才算失效）
    #       · 空单 → 之前 N 根的**最高价**（涨破阻力才算失效）
    #
    #   原来两行写反了（多单取 max(high)、空单取 min(low)）：
    #   多单的 max(high) 落在入场价**上方**，于是 `close <= max(high)`
    #   几乎恒真 —— ③ 命中率实测 94.6%，而同一判据按回测口径只有 5.0%。
    #   ③ 恒真之后，「三条警告齐发才出场」在实际效果上退化成两条，
    #   提前出场从例外变成常态，而且回测/线上互相印证不了。
    #
    #   这与用户 2026-11-29 的裁决一致：取**入场前 N 根的极值**
    #   （不是含入场那根），且方向按「失效」而非「顺势」。
    if d < 0:                                  # 空单：之前的最高价是失效边界
        return max(float(b[2]) for b in window)
    return min(float(b[3]) for b in window)    # 多单：之前的最低价

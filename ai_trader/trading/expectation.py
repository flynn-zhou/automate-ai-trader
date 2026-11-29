# -*- coding: utf-8 -*-
"""预期现实管理（原「盈利侧管理」）· 价位型保护位。

★ 命名（2026-11-27 用户定案）：
  「盈利侧管理」一律改称**预期现实管理** —— 管的是
  「预期（止盈）与现实（走出来的行情）之间的落差」，
  不是「已经赚了多少」。

★ 两个 R 单位（定案，不再重开）：
  A. 系统 R = |入场 − 止损|。定仓、记账、`net_r` 全用它。
  B. 反包止盈基数 = 振幅 = 最高 − 最低（`engulf.py` 明确否决 c−l 口径）。
  本模块只用 A。

================================================================
★ 现行规则（2026-11-29 重定义，用户选 B + 方式一 + 1.5R）
================================================================

**价位型保护位**：浮盈到 ``TRAIL_ACTIVATE_R``(1.5R) 后，
把出场价定在「极值 ∓ ``TRAIL_GIVEBACK_R``(0.5R)」，价格碰到就走。

出口函数：``protect_level()`` / ``protect_hit()``。
调用方：`engine.py::_erm_protect_should_exit`（系统仓与接管仓共用这一处）。

为什么换成它（1210 笔 / 120 天，公平回放，`tools/bt_erm_redesign.py`）：

  旧口径「三项警惕齐备 → 市价平」只触发 6 次、3 好 3 坏（等于噪声）；
  而 ②「回到入场价」③「穿过结构边界」成立时价格**已在成本或更差**，
  再叠加市价滑点，成交必然落在成本下方 —— 这不是阈值问题，是结构问题。

  新口径 A=1.5/G=0.5：触发 41 次、28 好 13 坏、总 R 比基线高 +11.22，
  且是**唯一**在「60天前半/后半 × 120天前半/后半」四格全部
  「Δ>0 且改善>恶化」的配置（8/2、16/10、5/2、23/11）。

  激活瞬间保护位 ≈ 入场 + 1.0R，**结构上不可能把盈利仓变成亏损仓**。

详细口径见 `docs/SPEC-ERM-保护位.md`。

================================================================
※ 已退役：三次警惕（下面这段只为历史留痕，**不要再当成现行规则**）
================================================================

``evaluate()`` 是旧口径的确认型判定：三项警惕齐备 → ``reason=target_failed_3warn``。

  ① 向下突破失败：价格自极值反抽 ≥ 0.5R（对空单：自最低点反弹 ≥ 0.5R）
  ② 回到入场价
  ③ 突破之前的边界（结构位）

  ★ 2026-11-29 起它**不再是生产出场路径**。保留原因有三个，缺一不可：
    1. `tools/bt_erm_study.py` / `bt_erm.py` 是那套参数的历史标定工具；
    2. `tools/bt_erm_redesign.py` 用它跑 ``warns3`` 对照臂 ——
       删了就没法重跑「为什么换掉旧规则」的对比；
    3. `tests/test_erm_expectation.py` 钉着它的语义，是留痕不是冗余。

  参数：`MFE_ACTIVATE_R=1.0` / `STAND_BACK_N=1` / `REBOUND_R=0.5`。

  ⚠ 当年的标定报告（`REPORT-ERM-回测.md`，n=9）结论已被
    `REPORT-ERM-标定-2026-11-29.md`（n=621）与
    `PLAN-ERM-重定义-2026-11-29.md`（公平回放 n=1210）取代。
    旧报告的 §5 结论已作废，不要引用。

约束（两套规则共同遵守）：
  1. **同一根 K 最多计一次**（①②③ 优先级），避免一根大 K 把三件凑齐。
  2. 警惕/激活一律用**收盘价或已确认极值**，插针不算（用户原话：「插针的不算」）。
  3. 站回可用**后续连续几根组合**确认，不必紧邻下一根。
  4. 系统仓与接管仓同一套规则（用户原话：「别管人工仓还是系统仓，
     对预期的管理都要一样」）。
"""
from __future__ import annotations

from typing import Optional

# 回测定下的参数（改动必须重跑 tools/bt_erm.py）
MFE_ACTIVATE_R = 1.0
STAND_BACK_N = 1
REBOUND_R = 0.5          # ① 的反抽幅度

# ---------------------------------------------------------------- 价位型保护
#
# ★★ 2026-11-29 重定义（用户选 B + 方式一 + 1.5R）。
#
#   原来（上面的三项警惕 + `evaluate`）是**确认型**出场：
#   等收盘确认三项齐备，再用市价平。机制上必然滞后 ——
#   因为 ② 是「回到入场价」、③ 是「穿过结构边界」，
#   这两项成立时价格已经在成本或更差，再叠加市价滑点，
#   成交价必然落在成本下方。1210 笔 / 120 天实测：
#   只触发 6 次、3 好 3 坏（等于噪声）。
#
#   新口径是**价位型**：激活后把出场价直接定在「极值 ∓ GIVEBACK×R」，
#   价格碰到就走，不确认、不追市价。
#   激活瞬间保护位 ≈ 入场 + (ACTIVATE − GIVEBACK) = 入场 + 1.0R，
#   所以**结构上不可能把盈利仓变成亏损仓**。
#
#   参数依据（tools/bt_erm_redesign.py，1210 笔 / 120 天，公平回放）：
#     A=1.5 G=0.5 是唯一在「60天前半/后半 × 120天前半/后半」四格
#     都做到 Δ>0 且改善>恶化的配置（8/2、16/10、5/2、23/11）。
#     A=1.0 G=0.3 在 60 天里最漂亮，120 天前半 18 好 21 坏 —— 过拟合。
#   ⚠ 这些数字来自「正好在保护位成交」的假设。方式一走轮询市价，
#     实盘要打折，所以先上线观察日志再决定是否升级成真实止损单。
TRAIL_ACTIVATE_R = 1.5   # 浮盈到多少 R 才启用保护（没利润不谈保护）
TRAIL_GIVEBACK_R = 0.5   # 允许自极值回撤多少 R（沿用原 ① 的 0.5 口径）

PROTECT_REASON = "protect_trail_%gR" % TRAIL_GIVEBACK_R

# 三项警惕
W1 = "break_failed"      # ① 向下突破失败（自极值反抽 >= 0.5R）
W2 = "back_to_entry"     # ② 回到入场价
W3 = "cross_boundary"    # ③ 突破之前的边界

REASON = "target_failed_3warn"

# 同一根 K 内的计次优先级（用户定案 ①②③）
_PRIORITY = (W1, W2, W3)


def _side_dir(side: str) -> int:
    return 1 if str(side).lower() == "long" else -1


def protect_level(side: str, entry: float, stop: float, extreme: float,
                  *, ratchet: Optional[float] = None) -> Optional[float]:
    """算「价位型保护位」：激活后允许自极值回撤 ``TRAIL_GIVEBACK_R`` 个 R。

    参数
    ----
    side : "long" / "short"
    entry : 入场价
    stop : **原始**止损价（只用来定 1R 的长度，绝不要传已经抬高过的价）
    extreme : 持仓期间的最有利价（多单取最高、空单取最低）
    ratchet : 上一轮的保护位。传了就会**只朝有利方向移动**：
              多单取较大者、空单取较小者。

    返回
    ----
    保护位价格；**还没激活（浮盈不足 ``TRAIL_ACTIVATE_R``）时返回 None**。

    ★★ 为什么 ``stop`` 必须是原始止损（这是本模块最容易出错的地方）
      R 的长度一旦被「抬高后的止损」重算，R 会变小、MFE 的 R 值随即放大，
      于是「浮盈够不够 1.5R」判断失真，规则会在不该激活的时候激活。
      所以调用方必须把 **原始止损** 和 **保护位** 分开存
      （引擎里是 `stop0` 与 `_erm_protect`），这条有测试钉住。

    ★ 为什么用「极值 − GIVEBACK×R」而不是「极值 × 百分比」
      用 R 做单位，参数在不同价位的品种上语义一致；
      百分比止盈在低价币上等于没有保护、在高价币上等于过早出场。
    """
    e = float(entry or 0.0)
    s = float(stop or 0.0)
    x = float(extreme or 0.0)
    if e <= 0 or s <= 0 or x <= 0:
        return None
    r = abs(e - s)
    if r <= 0:
        return None
    d = _side_dir(side)
    mfe_r = (x - e) * d / r
    if mfe_r < TRAIL_ACTIVATE_R:
        return None                    # 没到激活线，不谈保护利润
    lvl = x - TRAIL_GIVEBACK_R * r * d
    if ratchet is not None:
        try:
            prev = float(ratchet)
        except (TypeError, ValueError):
            prev = 0.0
        # 只朝有利方向移动：多单只能抬高、空单只能压低
        if prev > 0:
            lvl = max(lvl, prev) if d > 0 else min(lvl, prev)
    return float(lvl)


def protect_hit(side: str, level: Optional[float], price: float) -> bool:
    """价格是否已经碰到保护位（多单跌到下方 / 空单涨到上方）。"""
    if level is None:
        return False
    try:
        lv = float(level)
        px = float(price)
    except (TypeError, ValueError):
        return False
    if lv <= 0 or px <= 0:
        return False
    return px <= lv if _side_dir(side) > 0 else px >= lv


def evaluate(closes: list, *, side: str, entry: float, stop: float,
             boundary: float, extreme: float,
             mfe_r: float, state: Optional[dict] = None) -> dict:
    """逐根收盘价推进三次警惕状态机。

    ⚠ **已退役（2026-11-29）：不再是生产出场路径。**
      现行出场是价位型保护位 ``protect_level()`` / ``protect_hit()``，
      调用方 `engine.py::_erm_protect_should_exit`。
      本函数保留给：回测对照臂（`bt_erm_redesign.py` 的 ``warns3``）、
      历史标定工具（`bt_erm_study.py` / `bt_erm.py`）、以及语义留痕测试。
      详见 `docs/SPEC-ERM-保护位.md`。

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

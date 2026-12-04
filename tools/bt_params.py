# -*- coding: utf-8 -*-
"""回测工具与生产共用的两个输入：**挂单参数**与**手续费**。

为什么要有这个模块（2026-11-29，C 批）：

`engine._pending_params()` 的 docstring 自己就写着：

    不走它 —— 比如直接 `PendingParams()` —— `max_stop_pct` 默认 0，
    止损会**静默落回振幅规则**，于是仓位被放大 10 倍以上、保证金装不下。

而 `tools/bt_wicks_ab.py` 传的正是裸 `PendingParams()`。实测后果（三引线）：

    修正前 up −0.716R（n=561）  down −0.767R（n=642）
    修正后 up −0.046R           down −0.059R          ← 差 15 倍

更糟的是那批错数字还写进了 `tests/test_vol_gate_rule.py` 当权威，
于是「回测说不能开」这个结论建立在一个错了 15 倍的数上。

手续费同理：两个工具都写死 `entry * 0.0007 / risk`。这个数碰巧等于
「限价入场（maker）+ 市价出场（taker）」= 0.0002 + 0.0005，但它是
**猜的**而不是从配置算的：
  · 极限价入场的形态（倒V / EMA拒绝 是 STOP 单）入场就是 taker，
    实际往返 0.0010，写死 0.0007 会**系统性低估成本**；
  · 费率改了（现货/永续不同、BNB 抵扣与否），工具不会跟着变。

所以两个输入都从这里出，且**都从生产代码算**，不复制常量。
"""
from __future__ import annotations

import os
import sys
import types

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)


# --------------------------------------------------------------- 挂单参数

def prod_sizing_settings(path=None):
    """生产库里的仓位参数（本金 / 风险% / 杠杆）；读不到返回 None。

    ★ 2026-12-04 新增。这一步以前**根本不存在**，于是 `prod_max_stop_pct()`
      拿一个全新的 `AppCfg()` 当壳（`max_leverage` 默认 **22**），
      永远算不出生产库里真实的杠杆 —— 实盘是 **83**（`sizing.leverage`，
      2026-12-03 在页面上存的）。两者推出的止损上限差 **5.7 倍**：

          22x → 爆仓距离 4.045% → d_max 1.618%
          83x → 爆仓距离 0.705% → d_max 0.282%

      也就是说挂单策略的所有历史回测，止损都被放得比实盘宽 5.7 倍，
      而且**没有任何提示**。这是「同一件事两个来源」的又一例。
    """
    if path is None:
        path = os.path.join(ROOT, "data", "market_settings.db")
    if not os.path.exists(path):
        return None
    try:
        from ai_trader.settings import SettingsStore

        st = SettingsStore(path)
        # `is_empty()` 才算真的没有：空库时 sizing() 会回落到
        # DEFAULTS(100/5/22)，那和 AppCfg() 默认值一样，仍是猜的。
        if st.is_empty():
            st.close()
            return None
        got = st.sizing()
        st.close()
        return got
    except Exception as exc:                             # noqa: BLE001
        print("[bt_params] 读生产设置库失败（%s）：%s" % (path, exc))
        return None


def prod_max_stop_pct(leverage=None, verbose=True):
    """生产口径的**止损距离上限**（%）。

    走 `DecisionEngine` 自己的 `_sizing_params` → `_max_stop_distance_pct`，
    与挂单链路用的是同一条公式：

        杠杆 L、维持保证金率 0.5%、安全倍数 2.5
        → 爆仓距离 (1/L − 0.005) × 100
        → 上限 爆仓距离 / 2.5

    不写死 1.618：改配置（本金/风险%/杠杆）时回测要跟着变，
    否则回测和线上又是两个数。

    Args:
        leverage: 显式指定杠杆（优先于读库）。回测想对齐某个杠杆时用它。
        verbose: 打印实际用的是哪个杠杆、从哪儿来的。

    Returns:
        float：止损距离上限（%）。算不出来返回 0.0。
    """
    from ai_trader.config import AppCfg
    from ai_trader.trading import engine as ENG

    src = "config 默认"
    lev = leverage
    if lev is None:
        got = prod_sizing_settings()
        if got is not None and float(got.get("sizing.leverage", 0) or 0) > 0:
            lev = float(got["sizing.leverage"])
            src = "生产设置库 data/market_settings.db"
        else:
            src = "config 默认（读不到生产设置库）"

    # `_sizing_params` 用 `getattr(self, "settings", None)` 取 Web 配置，
    # 取不到就退回 tcfg 快照 —— 所以一个只带 tcfg 的壳就够了。
    # 两个方法必须显式绑上：SimpleNamespace 上没有类方法。
    tcfg = AppCfg().trading
    if lev is not None:
        tcfg.max_leverage = float(lev)
    st = types.SimpleNamespace(tcfg=tcfg)
    st._sizing_params = lambda: ENG.DecisionEngine._sizing_params(st)
    st._max_stop_distance_pct = (
        lambda p: ENG.DecisionEngine._max_stop_distance_pct(st, p))
    params = ENG.DecisionEngine._sizing_params(st)
    if not params:
        return 0.0
    pct = float(ENG.DecisionEngine._max_stop_distance_pct(st, params))
    if verbose:
        print("[bt_params] 止损上限口径：杠杆 %s（来源：%s）→ d_max %.4f%%"
              % ("%.0f" % tcfg.max_leverage, src, pct))
        if "读不到" in src:
            print("[bt_params] ⚠ 读不到生产设置库，用的是 config 默认杠杆。"
                  "如果实盘杠杆不同（例如 83x），回测的 d_max 会偏大好几倍，"
                  "结果**不可与实盘比较**。要用真实口径，"
                  "把 data/market_settings.db 放到位，或用 --leverage 指定。")
    return pct


def prod_pending_params(leverage=None):
    """生产口径的 `PendingParams`（带 `max_stop_pct`）。

    ★ 回测**必须**用这个，不许直接 `PendingParams()`：
      后者的 `max_stop_pct=0` 会让止损静默落回振幅规则。

    ★ 2026-12-04：加了 `leverage` 透传。历史回测一直用的是 config 默认
      22x，而实盘是 83x —— d_max 差 5.7 倍。要跟实盘比较就必须
      `prod_pending_params(leverage=83)`，或者把生产设置库放到位。

    ★★ 2026-12-04 之后（用户裁决「去掉 22X 和 83X 之类的硬杠杆倍数」）：
      **`max_stop_pct` 已不再决定挂单止损。** 甲方案下 R 由结构位与波动率定，
      `plan_prices` 只要收到 `struct_*` / `vol5_med` 就完全无视 `max_stop_pct`。

      所以新回测**不要**用这个函数去"对齐口径"，改用
      `prod_r_caliber()` —— 它直接调生产同一份 `plan_prices`。
      这个函数保留只为：① 让老回测脚本还能跑；② 在老口径下做 A/B 对比。
    """
    from ai_trader.trading.pending_plan import PendingParams

    pct = prod_max_stop_pct(leverage=leverage)
    if pct <= 0:
        # 算不出来时**显式报警**，不静默回落到振幅口径 ——
        # 静默回落正是这次要修的那个缺陷。
        print("[bt_params] 警告：算不出生产 max_stop_pct，"
              "回测将使用裸 PendingParams()（止损按振幅规则，样本会偏乐观）")
        return PendingParams()  # caliber-allow: C3 算不出生产 max_stop_pct 时的显式降级，调用方已打印警告
    return PendingParams(max_stop_pct=pct)


# ------------------------------------------------- 甲方案：结构位 + 波动率

def structural_prod_params():
    """甲方案的生产口径参数 —— 就是 `PendingParams()` 的出厂默认值。

    ★★ 为什么这里写 `PendingParams()` 不算「回测偷懒」（口径闸 C3 的例外）：

        C3 的原意是「回测不许自己拍 `max_stop_pct`，必须读生产库」。那条
        规则成立的前提是**止损由杠杆倒推**，于是 `max_stop_pct` 决定了
        每一笔的止损宽度。

        甲方案下止损由「15m 左侧结构位 / 3×5m振幅中位」定，
        `max_stop_pct` 被 `plan_prices` **完全忽略**（有测试钉住：
        `test_新口径不再依赖_max_stop_pct`）。真正决定止损的五个数
        （k_stop / k_target / struct_tp_discount / structure_pivot /
        vol5_window）在 `PendingParams` 的默认值里，且与生产同源 ——
        生产也是构造一个 `PendingParams()` 走进 `_build`。

        所以这里的默认值**就是**生产口径，不是「拿默认值凑合」。
    """
    from ai_trader.trading.pending_plan import PendingParams

    return PendingParams()  # caliber-allow: C3 甲方案的生产口径即出厂默认值，max_stop_pct 已被 plan_prices 忽略（test_新口径不再依赖_max_stop_pct 钉住）


def prod_r_caliber(bars15, bars5, entry, direction, close_ms, params=None):
    """按**生产同一份代码**算 R / 目标 / 杠杆。回测的唯一入口。

    ★★ 为什么必须有这个函数（T4 的全部意义）：

        2026-12-04 之前的回测是自己实现止损的：

            d_max = (1/L − mmr) / 2.5
            stop  = px × (d_max − 成本) / 100

        而生产也是同一条公式 —— 所以两边「对得上」，对得上的原因是
        **两边都错**：那个 stop 是从杠杆倒推的，`resolve_leverage` 再反推
        回去恰好还原成 L（恒等式），于是止损恒等于上限允许值、永远不看行情。
        回测和实盘一致地不自适应，一致性掩盖了错误。

        现在口径换成「R = max(15m 左侧结构位, 3×5m振幅中位)」。如果回测
        再自己实现一遍，就会重演「同一事实两个来源」—— 而且这次两边
        **不会**一致，因为结构位涉及摆动点确认、已收盘边界这些细节。

        所以：回测只许调这个函数，它内部直接调
        `pending_plan.plan_prices` + `structure`，一行公式都不重写。

    Args:
        bars15: 15m K 线序列（对象需有 ts/h/l，`_norm` 能吃 tuple）。
        bars5: 5m K 线序列。
        entry: 入场价。
        direction: `pending_plan.UP` / `DOWN`。
        close_ms: 决策时刻（该 5m 的收盘毫秒时间戳）。
        params: 可传自定义 `PendingParams`（扫参用）；默认生产口径。

    Returns:
        dict：stop_price / target_price / stop_distance / r_pct /
        leverage / rr / stop_from / target_from / struct_* / vol5_median。
        取不到结构位时 `struct_*` 为 None（此时 R 全由波动率给）。
    """
    from ai_trader.trading import pending_plan as P
    from ai_trader.trading import policy

    pr = params or structural_prod_params()
    ctx = P.PlanContext(bars15=bars15, book=None, bars_1h=[], bars_5m=bars5)
    vol5 = ctx.vol5_median_at(int(close_ms), pr.vol5_window)
    lo, hi = ctx.structure_at(int(close_ms), float(entry),
                             pivot=pr.structure_pivot)
    if direction == P.DOWN:
        s_stop = (hi - entry) if hi else None
        s_tgt = (entry - lo) if lo else None
    else:
        s_stop = (entry - lo) if lo else None
        s_tgt = (hi - entry) if hi else None
    if s_stop is not None and s_stop <= 0:
        s_stop = None
    if s_tgt is not None and s_tgt <= 0:
        s_tgt = None

    # `h1_amp`/`amp5` 只是兜底与记账；甲方案下不用它们定价。
    h1 = float(getattr(pr, "_bt_h1_amp", 0.0) or 0.0) or max(vol5 or 0.0, 1.0)
    a5 = float(vol5 or 0.0) or 1.0
    pp = P.plan_prices(float(entry), direction, h1, a5, pr,
                       struct_stop_dist=s_stop, struct_target_dist=s_tgt,
                       vol5_med=vol5)
    r_pct = (pp.stop_distance / float(entry) * 100.0) if entry else 0.0
    from ai_trader.trading.sizing import resolve_leverage
    lev = 0.0
    try:
        lp = resolve_leverage(1.0, r_pct, 1e9, policy.EXCHANGE_MAX_LEVERAGE)
        lev = float(lp.safe_max)
    except Exception:
        lev = 0.0
    return {
        "stop_price": pp.stop_price, "target_price": pp.target_price,
        "stop_distance": pp.stop_distance, "target_distance": round(
            abs(pp.target_price - pp.order_price), 2),
        "r_pct": round(r_pct, 6),
        "leverage": round(lev, 2),
        "rr": pp.evidence.get("gross_rr", 0.0),
        "stop_from": pp.evidence.get("stop_from"),
        "target_from": pp.evidence.get("target_from"),
        "struct_low": round(lo, 2) if lo else None,
        "struct_high": round(hi, 2) if hi else None,
        "struct_stop_dist": s_stop, "struct_target_dist": s_tgt,
        "vol5_median": vol5,
        "net_win_r": pp.net_win_r, "net_loss_r": pp.net_loss_r,
        "breakeven_win_rate": pp.breakeven_win_rate,
    }


def describe_struct_caliber(verbose=True):
    """打印当前生效的结构位/波动率口径 —— 让回测报告能自证用的是哪一版。"""
    from ai_trader.trading import pending_plan as P
    from ai_trader.trading import policy

    pr = structural_prod_params()
    d = {
        "k_stop": pr.k_stop, "k_target": pr.k_target,
        "struct_tp_discount": pr.struct_tp_discount,
        "structure_pivot": pr.structure_pivot,
        "vol5_window": pr.vol5_window,
        "safety_multiple": policy.SAFETY_MULTIPLE,
        "exchange_max_leverage": policy.EXCHANGE_MAX_LEVERAGE,
        "stop_rule": "R = max(15m 左侧结构位距离, k_stop × %d根5m振幅中位)"
                     % pr.vol5_window,
        "target_rule": "目标 = max(k_target × 振幅中位, "
                       "struct_tp_discount × 对侧15m结构位距离)",
        "leverage_rule": "L = 1/(safety_multiple × R%% + mmr)，"
                         "只夹交易所物理上限 %.0f" % policy.EXCHANGE_MAX_LEVERAGE,
    }
    if verbose:
        print("[bt_params] 甲方案口径（2026-12-04）:")
        for k in ("stop_rule", "target_rule", "leverage_rule"):
            print("  · %s" % d[k])
        print("  · k_stop=%.1f k_target=%.1f 结构位折扣=%.2f "
              "摆动窗口=%d 波动率窗口=%d根"
              % (pr.k_stop, pr.k_target, pr.struct_tp_discount,
                 pr.structure_pivot, pr.vol5_window))
    return d


# --------------------------------------------------------------- 手续费

def fee_rate(entry_type: str = "LIMIT", exit_type: str = "MARKET") -> float:
    """一次往返的费率（名义价的百分比，小数形式）。

    口径来自生产实际的下单方式，不是拍的：

      · 入场 LIMIT  → **maker**（挂单价成交，`0.0002` 永续）
        入场 STOP   → **taker**（触发后市价成交，`0.0005` 永续）
      · 出场：止损走交易所地板单 `STOP_MARKET`（taker），
        止盈由 `_pending_close` 市价平（taker）
        → 两种出场都是 taker

    `is_spot` 不在这里判：回测样本都是永续 K 线。
    """
    from ai_trader.config import AppCfg

    t = AppCfg().trading
    maker = float(getattr(t, "maker_fee", 0.0002) or 0.0002)
    taker = float(getattr(t, "taker_fee", 0.0005) or 0.0005)
    _e = maker if str(entry_type).upper() == "LIMIT" else taker
    _x = maker if str(exit_type).upper() in ("LIMIT", "TP_LIMIT") else taker
    return _e + _x


def fee_r(entry: float, risk: float, entry_type: str = "LIMIT",
          exit_type: str = "MARKET") -> float:
    """把往返手续费折成 R（= 费率 × 入场价 / 止损距离）。"""
    if risk <= 0:
        return 0.0
    return (float(entry) * fee_rate(entry_type, exit_type)) / float(risk)

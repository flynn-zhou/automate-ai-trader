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

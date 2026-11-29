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

def prod_max_stop_pct():
    """生产口径的**止损距离上限**（%）。

    走 `DecisionEngine` 自己的 `_sizing_params` → `_max_stop_distance_pct`，
    与挂单链路用的是同一条公式：

        杠杆 22x、维持保证金率 0.5%、安全倍数 2.5
        → 爆仓距离 (1/22 − 0.005) × 100 = 4.045%
        → 上限 4.045 / 2.5 = 1.618%

    不写死 1.618：改配置（本金/风险%/杠杆）时回测要跟着变，
    否则回测和线上又是两个数。
    """
    from ai_trader.config import AppCfg
    from ai_trader.trading import engine as ENG

    # `_sizing_params` 用 `getattr(self, "settings", None)` 取 Web 配置，
    # 取不到就退回 tcfg 快照 —— 所以一个只带 tcfg 的壳就够了。
    # 两个方法必须显式绑上：SimpleNamespace 上没有类方法。
    st = types.SimpleNamespace(tcfg=AppCfg().trading)
    st._sizing_params = lambda: ENG.DecisionEngine._sizing_params(st)
    st._max_stop_distance_pct = (
        lambda p: ENG.DecisionEngine._max_stop_distance_pct(st, p))
    params = ENG.DecisionEngine._sizing_params(st)
    if not params:
        return 0.0
    return float(ENG.DecisionEngine._max_stop_distance_pct(st, params))


def prod_pending_params():
    """生产口径的 `PendingParams`（带 `max_stop_pct`）。

    ★ 回测**必须**用这个，不许直接 `PendingParams()`：
      后者的 `max_stop_pct=0` 会让止损静默落回振幅规则。
    """
    from ai_trader.trading.pending_plan import PendingParams

    pct = prod_max_stop_pct()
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

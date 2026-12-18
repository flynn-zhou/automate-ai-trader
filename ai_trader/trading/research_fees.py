# -*- coding: utf-8 -*-
"""研究/回放统一加费口径 + 策略准入判据（2026-12-17 用户裁决 S2）。

用户原话：「S2 确认」—— 方案内容（reports/strategy_game_theory_analysis_2026-12-17.md §5）：

  回放/研究统一加费（maker 0.02% / taker 0.05% / 滑点 1 点），
  策略准入 = 净 R > 0。

## 为什么要有这个模块

复盘 12-10 ~ 12-17 的 48 笔 what-if 时，研究/回放脚本各算各的：
  · 有的只记毛 R（价格差 ÷ 止损距离），费用完全没进；
  · 有的把费率写死成自己的一份数字（tools/backtest.py 的 TAKER/SLIP、
    tools/replay_engine.py 的 taker_fee=0.001 现货口径）。
同一批交易，毛 R 是 −0.051、净 R 是 −5.305 —— 「研究把负期望读成打平」，
策略准入判定直接失真（G8）。

所以这里做两件事，且是**唯一一份**研究侧口径：

1. **费率常数不另抄一份**：从生产 `pending_plan.PendingParams` 读
   （fee_maker=0.0002 / fee_taker=0.0005 / slippage_ticks=10 × tick_size=0.1 = 1.0 点）。
   生产改费率，研究口径自动跟着变。
2. **费用换算成 R**：`cost_r = cost_pts / risk_pts`，其中 risk_pts = |入场价 − 止损价|
   （= 止损口径 1R，与 engine 的 net_r、pending_plan 的 round_trip_costs 同一口径）。

## 入场/出场费率口径（与生产 pending_plan.round_trip_costs 一致）

  入场：LIMIT → maker（挂单等成交）；STOP / MARKET → taker + 1 点滑点
  出场：止盈（限价 TP）→ maker；其余（止损 / EXIT-1 / 时间 / 强平…）→ taker + 1 点滑点

## 策略准入（verdict / evaluate）

  · **admit（准入）**  ⟺ n ≥ MIN_N 且 净 R 均值 > 0 且 95% CI 下界 > 0
  · **reject（否决）** ⟺ 净 R 均值 95% CI 上界 < 0
  · **inconclusive（不准入）** ⟺ 其余：样本不足或 CI 跨 0 → 继续攒样本 / 重新研究

  为什么不是简单的 `mean > 0`：48 笔的净均值 −0.11R，95% CI 是
  [−0.27, +0.05] —— 毛均值 CI 跨 0、净均值 CI 也跨 0。小样本的 +0.1R
  完全可能是噪声；「净 R>0」要落到可判定的口径上，就必须带样本门槛与区间。

用法（库）：
    from ai_trader.trading import research_fees as RF
    res = RF.evaluate(trades)              # trades = [{...}, ...]
    res["verdict"]                          # admit / reject / inconclusive

用法（命令行）：
    python tools/strategy_eval.py trades.json [--group-by type|cat|kind|family]
"""
from __future__ import annotations

import math
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

#: 准入最小样本数。★ 48 笔的 CI 宽到 ±0.2R：n=30 时 sd≈0.5 的净 R 半宽约 0.18R，
#: 仍偏宽；但 30 已经能挡住 n=3~10 的「看起来是正」—— 先用 30 作为下限，
#: 不足 30 的样本一律不准入（判 inconclusive，不是 reject）。
MIN_N = 30

#: 95% CI（正态近似；样本量 ≥ MIN_N 时足够）。
CONF_Z = 1.96

#: 准入规则文字（报告/CLI/日志都引用这一句，避免各写一份）。
ADMISSION_RULE = (
    "策略准入 = 费后净 R > 0 且可判定：n ≥ %d 且 净R 均值 > 0 且 净R 均值 95%%CI 下界 > 0；"
    "净R 95%%CI 上界 < 0 判 reject；其余判 inconclusive（不准入）。"
    "费率：LIMIT 入场 maker / STOP·MARKET 入场 taker+滑点；止盈出场 maker / "
    "其余出场 taker+滑点（常数取自生产 PendingParams）。" % MIN_N
)


# ════════════════════════════════════════════════════════════════════
# 1. 费率常数：唯一来源 = 生产 PendingParams
# ════════════════════════════════════════════════════════════════════

def fee_rates(params: Any = None) -> Dict[str, float]:
    """研究/回放口径的费率与滑点常数（唯一来源 = PendingParams）。

    返回键：maker / taker（比例，按成交额计）、tick_size、slippage_ticks、
    slip_pts（= slippage_ticks × tick_size，单位：价格点）。

    ★ 为什么从这里读而不是写死数字：生产 `_pending_size` / `round_trip_costs`
      用的就是这份 PendingParams；研究侧自己抄一份 = 第二次「同一事实两个来源」，
      生产调费率时研究会继续用旧数字算出假的净 R。
    """
    from .pending_plan import PendingParams
    pp = params if params is not None else PendingParams()
    maker = float(pp.fee_maker)
    taker = float(pp.fee_taker)
    tick = float(pp.tick_size)
    slip_ticks = float(pp.slippage_ticks)
    return {
        "maker": maker,
        "taker": taker,
        "tick_size": tick,
        "slippage_ticks": slip_ticks,
        "slip_pts": slip_ticks * tick,
    }


def entry_is_taker(order_type: Any) -> bool:
    """入场是不是吃单（要付 taker + 滑点）。唯一判据 = 订单类型。

    LIMIT（挂单等价格走到）→ maker；STOP（追突破）/ MARKET → taker。
    ★ 与 `pending_plan.round_trip_costs` 的 `otype == "STOP"` 同一语义；
      这里把 "MARKET" 也算吃单（回测里按市价成交的那种），LIMIT 才是唯一 maker。
    """
    return str(order_type or "LIMIT").strip().upper() != "LIMIT"


def apply_slip(price: float, side: Any, params: Any = None) -> float:
    """把 1 点滑点按**不利方向**施加到成交价上（研究/回放统一口径）。

    side 认 `buy/long/up` 与 `sell/short/down`；认不出的按不利方向保守处理：
    不给滑点（返回原价），由调用方保证传对。
    """
    px = float(price or 0.0)
    if px <= 0:
        return px
    slip = fee_rates(params)["slip_pts"]
    s = str(side or "").strip().lower()
    if s in ("buy", "long", "up"):
        return px + slip
    if s in ("sell", "short", "down"):
        return px - slip
    return px


# ════════════════════════════════════════════════════════════════════
# 2. 一笔交易的费用 / 净 R
# ════════════════════════════════════════════════════════════════════

def cost_pts(entry_px: float, exit_px: float, order_type: Any = "LIMIT",
             exit_is_tp: bool = True, params: Any = None) -> float:
    """一笔完整来回的**价格点成本**（手续费 + 滑点，不含乘数）。

    · 入场：taker 时 = entry_px × taker + slip_pts；maker 时 = entry_px × maker
    · 出场：止盈时 = exit_px × maker；其余 = exit_px × taker + slip_pts
    """
    r = fee_rates(params)
    entry = float(entry_px or 0.0)
    exit_ = float(exit_px or 0.0)
    if entry_is_taker(order_type):
        entry_cost = entry * r["taker"] + r["slip_pts"]
    else:
        entry_cost = entry * r["maker"]
    if bool(exit_is_tp):
        exit_cost = exit_ * r["maker"]
    else:
        exit_cost = exit_ * r["taker"] + r["slip_pts"]
    return entry_cost + exit_cost


def cost_r(entry_px: float, exit_px: float, risk_pts: float,
           order_type: Any = "LIMIT", exit_is_tp: bool = True,
           params: Any = None) -> float:
    """一笔完整来回的成本折算成 R（= cost_pts ÷ risk_pts）。

    risk_pts = |入场价 − 止损价|（止损口径 1R，与 engine `net_r` 同口径）。
    risk_pts <= 0 时抛 ValueError：量不出 1R 就不能编一个 R 出来
    （写 0 会被读成「零成本」，把负期望伪装成打平）。
    """
    risk = float(risk_pts or 0.0)
    if not (risk > 0):
        raise ValueError("risk_pts 必须 > 0（|入场价 − 止损价|），收到 %r" % (risk_pts,))
    return cost_pts(entry_px, exit_px, order_type, exit_is_tp, params) / risk


def cost_usd(entry_px: float, exit_px: float, qty: float,
             order_type: Any = "LIMIT", exit_is_tp: bool = True,
             params: Any = None) -> float:
    """一笔完整来回的成本金额（U）= cost_pts × qty（供 tools/backtest.py 用）。"""
    return cost_pts(entry_px, exit_px, order_type, exit_is_tp, params) * float(qty or 0.0)


def _pick(d: Dict[str, Any], *keys: str) -> Any:
    for k in keys:
        if k in d and d[k] is not None:
            return d[k]
    return None


def _dir_sign(direction: Any) -> float:
    s = str(direction or "").strip().lower()
    if s in ("up", "long", "buy", "1"):
        return 1.0
    if s in ("down", "short", "sell", "-1"):
        return -1.0
    raise ValueError("认不出方向 %r（要 up/down/long/short/buy/sell）" % (direction,))


def normalize_trade(row: Dict[str, Any], params: Any = None) -> Dict[str, Any]:
    """把一条成交 dict 归一成 {gross_r, fee_r, net_r, ...}。

    字段别名（兼容回放脚本/报告 JSON 的不同写法）：
      入场：entry_px / fill_px / entry / order_price / filled_price
      出场：exit_px / exit / px
      1R  ：risk_pts / risk / stop_dist；缺省时用 |entry − stop/stop_price| 现算
      方向：direction / side（up/long/buy = 做多）
      类型：order_type / type（缺省 LIMIT = maker）
      止盈：exit_is_tp / is_tp；否则 cat=="TP" 或 reason=="target"
      毛R ：gross_r / r / R（给了就直接用，否则按进出价现算）

    ★ 给了 gross_r 但没给进出价也没给 risk → 直接 ValueError：
      费率要按成交价 × 费率算，编不出价格就等于没加费（G8 的原始病）。
    """
    d = dict(row or {})
    entry = _pick(d, "entry_px", "fill_px", "entry", "order_price", "filled_price")
    exit_ = _pick(d, "exit_px", "exit", "px")
    risk = _pick(d, "risk_pts", "risk", "stop_dist")
    stop = _pick(d, "stop", "stop_price")
    direction = _pick(d, "direction", "side")
    otype = _pick(d, "order_type", "type") or "LIMIT"
    _tp_v = _pick(d, "exit_is_tp", "is_tp")
    if _tp_v is not None:
        tp = bool(_tp_v)
    else:
        cat = str(_pick(d, "cat", "category") or "").strip().upper()
        reason = str(_pick(d, "reason", "exit_reason") or "").strip().lower()
        tp = cat in ("TP", "TARGET") or reason == "target"
    gross_given = _pick(d, "gross_r", "r", "R")
    if entry is None or exit_ is None:
        raise ValueError(
            "一条成交缺入场价/出场价（entry_px/fill_px, exit_px）→ 没法按费率算费用：%r"
            % (sorted(d.keys()),))
    entry = float(entry)
    exit_ = float(exit_)
    if risk is None:
        if stop is None:
            raise ValueError("一条成交缺 risk_pts/risk（也没有 stop 可现算）：%r"
                             % (sorted(d.keys()),))
        risk = abs(entry - float(stop))
    risk = float(risk)
    if risk <= 0:
        raise ValueError("risk_pts 必须 > 0（收到 %r）" % (risk,))
    if gross_given is None:
        if direction is None:
            raise ValueError("一条成交既没 gross_r 也没 direction/side：%r"
                             % (sorted(d.keys()),))
        gross = (exit_ - entry) * _dir_sign(direction) / risk
    else:
        gross = float(gross_given)
    fee = cost_r(entry, exit_, risk, otype, tp, params)
    out = dict(d)
    out.update({
        "entry_px": entry, "exit_px": exit_, "risk_pts": risk,
        "order_type": str(otype), "exit_is_tp": tp,
        "gross_r": round(gross, 6), "fee_r": round(fee, 6),
        "net_r": round(gross - fee, 6),
    })
    return out


# ════════════════════════════════════════════════════════════════════
# 3. 汇总 + 准入判定
# ════════════════════════════════════════════════════════════════════

def _ci95(xs: Sequence[float]) -> Tuple[float, float, float]:
    """返回 (均值, CI下界, CI上界)。样本 < 2 时半宽按 0 处理（区间退化）。"""
    n = len(xs)
    if n == 0:
        return 0.0, 0.0, 0.0
    mean = sum(xs) / n
    if n < 2:
        return mean, mean, mean
    var = sum((x - mean) ** 2 for x in xs) / (n - 1)
    half = CONF_Z * math.sqrt(var / n)
    return mean, mean - half, mean + half


def verdict_of(mean_net: float, ci_low: float, ci_high: float, n: int,
               min_n: int = MIN_N) -> Tuple[str, str]:
    """准入裁决：返回 (verdict, 一句人话原因)。唯一判据实现。

    admit / reject / inconclusive —— 见模块 docstring 的规则。
    """
    n = int(n or 0)
    if n <= 0:
        return "inconclusive", "无成交样本"
    if n < int(min_n):
        return "inconclusive", ("样本 %d < 最小样本 %d → 不准入（先攒样本）"
                                % (n, int(min_n)))
    if ci_high < 0:
        return "reject", ("净 R 均值 %+.3f，95%%CI [%+.3f, %+.3f] 全在 0 下 → "
                          "显著负期望（否决/重新研究）"
                          % (mean_net, ci_low, ci_high))
    if mean_net > 0 and ci_low > 0:
        return "admit", ("净 R 均值 %+.3f，95%%CI 下界 %+.3f > 0（n=%d ≥ %d）→ 准入"
                         % (mean_net, ci_low, n, int(min_n)))
    return "inconclusive", ("净 R 均值 %+.3f，95%%CI [%+.3f, %+.3f] 跨 0 → "
                            "不准入，继续攒样本")


def _summary(rows: List[Dict[str, Any]], min_n: int) -> Dict[str, Any]:
    gross = [r["gross_r"] for r in rows]
    fee = [r["fee_r"] for r in rows]
    net = [r["net_r"] for r in rows]
    n = len(rows)
    mean_net, lo, hi = _ci95(net)
    mean_gross, glo, ghi = _ci95(gross)
    v, why = verdict_of(mean_net, lo, hi, n, min_n)
    return {
        "n": n,
        "min_n": int(min_n),
        "sum_gross": round(sum(gross), 4),
        "sum_fee": round(sum(fee), 4),
        "sum_net": round(sum(net), 4),
        "mean_gross": round(mean_gross, 4),
        "mean_fee": round((sum(fee) / n) if n else 0.0, 4),
        "mean_net": round(mean_net, 4),
        "gross_ci95": [round(glo, 4), round(ghi, 4)],
        "net_ci95": [round(lo, 4), round(hi, 4)],
        "win_rate": round((sum(1 for x in net if x > 0) / n) if n else 0.0, 4),
        "verdict": v,
        "verdict_reason": why,
    }


def evaluate(trades: Iterable[Dict[str, Any]], params: Any = None,
             min_n: int = MIN_N,
             group_by: Optional[str] = None) -> Dict[str, Any]:
    """统一加费 + 准入评估。返回整体统计（+ 可选分组）与每笔明细。

    trades：每条是一个成交 dict（别名见 `normalize_trade`）。
    group_by：可选分组字段（如 "type"/"cat"/"kind"/"family"），组内再跑同一套
              统计与 verdict —— 一份报告里同时看整体/按类型/按出场原因。
    """
    rows = [normalize_trade(t, params) for t in (trades or ())]
    out = _summary(rows, min_n)
    out["rule"] = ADMISSION_RULE
    out["trades"] = rows
    out["groups"] = {}
    if group_by:
        buckets: Dict[str, List[Dict[str, Any]]] = {}
        for r in rows:
            key = r.get(group_by)
            if key is None:
                for alias in ("type", "order_type", "cat", "kind", "family"):
                    if alias in r:
                        key = r.get(alias)
                        break
            buckets.setdefault(str(key if key is not None else "?"), []).append(r)
        out["groups"] = {k: _summary(v, min_n) for k, v in sorted(buckets.items())}
    return out

# -*- coding: utf-8 -*-
"""「15m回调通道多」：MPIN（多针吞没通道回踩限价单）的**只做多**生产形态。

## 这是什么

`ai_trader.trading.multipin_plan` 实现了「多针吞没 + 通道回踩限价」的完整口径
（状态机 `detect()`、`MpinParams` / `MpinSeries`、`regime_ok` / `crash_ok` /
`entry_line_at` / `resolve_stop` / `exit_of`）。研究在 2026-12-14 收敛到一组参数，
本模块把那一组参数**冻结成一个生产形态**，kind = 「15m回调通道多」。

本模块只做三件**纯粹**的事：
  ① `production_params()` —— 参数的唯一载体（研究值照抄，不许在这里调参）；
  ② `detect_long()` —— 只调用 `side="up"`，并在返回值上再过滤一次 `is_long`；
  ③ 把信号的 `kind` 重新盖章成 `KIND`（`multipin_plan.detect` 产出的 kind 是
     「多针吞没通道回踩限价单」；不换的话，落库/观测/按 kind 的策略口径全部
     会记到**另一条**策略头上）。

★ 本模块**纯计算**：不下单、不读库、不碰持仓、没有全局可变状态。
  产单接线在 `plan_source`（见那里的 TODO），状态机与记账在 `pending_plan` / `engine`。

## 为什么只做多

同一组参数、同一段样本（107 笔）拆方向实测：
    做多  **+0.851%**（净）
    做空  **−0.002%**（净，约等于零）
    合计  +0.4285% / t=1.68（去最大一笔 t=1.38、去最大三笔 t=0.65）
也就是说这条线的**全部**正收益来自做多那一半；做空那一半是把噪音当信号。
所以生产只跑 up 方向，并且用 `MpinParams.allow_short=False` 把它**焊死**：
任何一次误传 `side="down"` 都会抛 `ValueError`，而不是安静地吐空单。

⚠ 研究口径本身是弱的（t=1.68，去掉最大三笔就掉到 0.65）。**仓位 6 折 = 12%**：
  · ★ 2026-12-16 用户裁决：「单笔风险是系统级的……仓位可以打 6 折！也就是 12%，
    我愿意冒这个风险」—— 系统 `sizing.risk_pct` 保持 20 不动，
    `pending_plan.POSITION_MULT[KIND] = 0.6` → 单笔风险 **12U / 12% 本金**。
    依据：最大回撤 −10.57R（生产口径 −249.07U = 2.5 倍本金），
    20% 下第 7 笔只剩 3.9U、第 8 笔归零；12% 下回撤 ≈ −1.27 倍本金（仍活不过
    14 连亏，用户明确接受）。
    （12-14 的 0.2 降档、12-15 的「全额 1.0」两条旧裁决留痕在
    `pending_plan.POSITION_MULT` 注释块里，已被 12-16 覆盖。）
  · 公共止盈必须按 kind 豁免（`policy.is_public_tp_exempt`）——
    这条线的右尾很肥，任何固定点数止盈都会把它的期望截断。

参数表与来源见 `reports/chan_pb_long_params_2026-12-14.md`。
"""
from __future__ import annotations

from dataclasses import replace
from typing import List, Optional, Sequence

from . import multipin_plan as MP
from .multipin import Bar

# ---------------------------------------------------------------- 身份

#: 策略名 / kind。**唯一来源**：`pending_plan.KIND_CHAN_PB` 必须等于它
#: （`tests/test_chan_pb_long_1214.py` 有一条断言钉住这个相等关系）。
#: 名字里不含「多针吞没」，因为它是**独立的一条**策略：
#: UI 塔位（account_flow.js 的 CHANNELS）按名字分组，混用会让两条策略的
#: 读数并进同一个格子。
KIND = "15m回调通道多"

#: 展示名（与 kind 同值：这条策略没有「基准/镜像」两个变体，一个名字就够）。
STRATEGY_NAME = "15m回调通道多"

#: 公共止盈豁免（按 kind，绝不按方向）。与 `multipin_plan.PUBLIC_TP_EXEMPT`
#: 同源同义：无固定止盈 + 右尾肥 → 600 点尖峰/轨迹止盈会砍掉期望。
PUBLIC_TP_EXEMPT = True


def production_params() -> MP.MpinParams:
    """研究已收敛的那一组参数。**照抄，不许在这里改数**。

    每一项的含义与来源见 `reports/chan_pb_long_params_2026-12-14.md`。
    改任何一个值 = 换一条策略，必须重跑回测并更新报告。

    Returns:
        `MpinParams`（frozen）：`allow_short=False`，方向被焊死在 up。
    """
    return MP.MpinParams(
        interval="15m",
        # ---- 形态识别：几根针、多长的影线算针
        wick_atr_mult=0.30,
        wick_shadow_pct=0.60,
        # ★★ 2026-12-15 用户裁决：确认层跑在 **5m** 网格上（见 multipin_plan
        #    模块 docstring 里的理论依据）。窗口是**时间量**：12 小时。
        #    · 15m 上 = 48 根（与历史口径逐位一致）
        #    · 5m  上 = 144 根（若照抄「48 根」，就只剩 4 小时 → 实测 9/55 条
        #      信号的确认被静默截断）
        confirm_window_h=12.0,
        # deprecated 兼容位：confirm_window_h 不为 None 时**不生效**。
        # 保留 48 是为了让「按旧口径复现历史数字」的 A/B 能跑（把它设成 None 即可）。
        confirm_bars=48,
        pin_count_trigger=3,
        # ---- 挂单
        ttl=6,
        entry_atr_mult=0.0,
        entry_mode="band60",
        range_lookback=20,
        # ---- 止损
        # ★★ 2026-12-14 用户裁决：「最小止损这个参数从全系统删除！！！！」
        #    这里曾有「最小止损 = 0.21」（研究定稿值），后一度统一成 0.8%。
        #    删掉的是**概念**：本策略的止损距离 = 近 10 根 max(high−low)，
        #    再与「上一次买点极值 / 通道下沿外」取远，**没有下限兜底**。
        #    波动小 -> 止损窄 -> 杠杆高；波动大 -> 止损宽 -> 杠杆低。
        stop_range_n=10,
        avg_atr_n=14,
        # ---- 通道失效（有效跌破）
        break_confirm_bars=3,
        break_confirm_ms=5,
        exit_cross_mode="chan",
        exit_narrow=False,
        tp_flat_bald=False,
        weak_filter=False,
        # ---- 急跌闸（5m 口径）
        crash_tf="5m",
        crash_near=5,
        crash_top_min=1,
        crash_win_5m=18,
        crash_mult=1.0,
        # ---- 破位后的离场方式
        chan_exit_mode="low_stop",
        chan_exit_be="none",
        chan_exit_all=False,
        # ---- 时间上限（48 小时 = 192 根 15m）
        horizon=192,
        # ---- 成交与成本假设
        fill_at_limit_price=True,
        require_valid_buy_point=True,
        cost_pct=0.07,
        # ---- 只做多（焊死：detect() 收到 side="down" 会抛 ValueError）
        allow_short=False,
    )


def detect_long(bars: Sequence[Bar], fine5: Optional[Sequence[Bar]] = None,
                params: Optional[MP.MpinParams] = None,
                drop: Optional[dict] = None) -> List[MP.MpinSignal]:
    """识别**只做多**方向的全部候选信号（按时间顺序）。

    Args:
        bars: 15m K 线（按 ts 升序、已收盘）。
        fine5: ★ 5m K 线。**三处**要用它：① 急跌闸（`crash_tf="5m"`）；
            ② 「有效跌破」的 5m 确认；③ **入场确认本身**（2026-12-15 起）。
            传 None 时急跌闸退回 15m、入场确认也退回 15m ——
            那是**降级**，不是等价路径：生产必须传，否则就是在跑另一套口径
            （降级会记账到 `multipin_plan.REJECT_CONFIRM_FALLBACK_15M`）。
        params: 默认 `production_params()`。
        drop: 可选计数容器。传进来时，本次探测的各类拒单/降级原因会累加进去
            （`plan_source` 用它把「确认退回 15m」汇成统计，绝不静默）。

    Returns:
        `List[MpinSignal]`，每一条都满足 `is_long`，且 `kind == KIND`。

    Raises:
        ValueError: `params.allow_short` 不是 False（本函数只服务于只做多形态，
            拿一个允许做空的参数进来会让人误以为空单也被处理了）。
    """
    p = production_params() if params is None else params
    if bool(getattr(p, "allow_short", True)):
        raise ValueError(
            "detect_long() 只接受 allow_short=False 的参数（传进来的参数允许做空）。"
            "要跑双向请直接用 multipin_plan.detect()。")
    series = MP.MpinSeries.build(list(bars), p)
    raw = MP.detect(list(bars), MP.SIDE_UP, p, series, drop=drop, fine5=fine5)
    # ★ 双保险：即使将来 detect() 的 side 语义变了，也只放行做多那一条。
    return [replace(s, kind=KIND) for s in raw if s.is_long]


__all__ = [
    "KIND", "STRATEGY_NAME", "PUBLIC_TP_EXEMPT",
    "production_params", "detect_long",
]

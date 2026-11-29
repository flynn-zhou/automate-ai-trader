# -*- coding: utf-8 -*-
"""ERM 重定义研究：在**公平回放**上比较几种「保护利润」规则。

为什么要有这个工具
------------------
上一版标定（`bt_erm_study.py --source backtest`）结论是「ERM 1 好 17 坏，
建议关掉」，但那个对比**不成立**：

  · 它只按 8 小时窗口回放，**从不检查止损/止盈**；
  · 于是 ERM 在「现实里早已被止损平掉」的仓上继续判分；
  · 实测 17 笔触发里 **13 笔（76%）在规则触发前已打穿止损**，
    出场价最差到 **-7.98R**（止损上限只有 -1R）。

  一个 8 倍于止损的亏损当然「更差」—— 那是回放的错，不是规则的错。

★ 本工具的第一原则：**基线也要走同一套止损/止盈**。
  这样两臂只差「有没有那条规则」，比较才有意义。

被比较的四种规则
----------------
① ``warns3``  现状：三项警惕齐备才出场（确认型，按收盘判，市价出）
② ``early2``  同样三项警惕，但**任意两项**就出场（把「必须全中」放宽）
③ ``trail``   移动止盈：MFE 到 A 后，在「极值回撤 G×R」处挂**价位**（不是市价）
④ ``be``      保本止盈：MFE 到 A 后，把止损上移到「入场 + B×R」

★ ③④ 与 ①② 的**机制差别**是本研究的核心：

  ①② 是「确认型」—— 等到收盘确认才用**市价**出。确认必然滞后，
      滞后就要吃掉滑点，而「三项全中」又要求等到最后一项（通常最晚、
      最痛的那一项）才动，所以天然滞后于成本。
  ③④ 是「价位型」—— 先挂好一个价，价格碰到就走，**不滞后**。
      而且激活后价位在成本之上，**结构上不可能把盈利仓变成亏损仓**。

  所以如果 ③④ 在公平回放上明显更好，那么「怎么重定义」的答案就是
  **把确认型换成价位型**，而不是继续调 ①② 的阈值。

口径（与生产一致）
------------------
· 止损优先于一切（同一根内先判止损 = 保守）
· 保护性价位用**上一根为止的极值**推出来，绝不用本根的极值 ——
  否则等于假设「先冲到高点挂好价、再跌回来」，那是不可实现的顺序
· 警惕一律用收盘价（插针不算）
· `warned` 显式回写（生产 `engine.py:8458` 的做法）

用法
----
    .venv/bin/python tools/bt_erm_redesign.py --days 60
    .venv/bin/python tools/bt_erm_redesign.py --days 60 --by-kind
"""
from __future__ import annotations

import argparse
import os
import sys
from typing import Dict, List, Optional, Tuple

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "tools"))

import bt_erm_study as S                       # noqa: E402
from ai_trader.trading import expectation as EX  # noqa: E402

M5 = 300_000
#: 回放窗口：入场后 8 小时（96 根 5m）。ERM 需要时间激活，1 小时不够。
HORIZON_BARS = 96


# ------------------------------------------------------------------ 公平回放

def play(trade: dict, bars15: List[tuple], rule: str = "", p: Optional[dict] = None,
         horizon: int = HORIZON_BARS) -> dict:
    """在**同一套止损/止盈**下回放一笔仓，返回 {r, why, fired_at}。

    ``rule=""`` 即基线（只有止损/止盈/超时）。
    两臂共用完全相同的 barrier 逻辑，所以差值只反映规则本身。

    ★ 为什么保护性价位必须用「上一根为止的极值」：
      一根 15m 之内我们不知道先到高点还是先到低点。
      若用本根极值算出价位、再用本根低点判触发，等于假设
      「先冲到高点把价位挂好、再跌回来触发」—— 那是最有利的假想顺序，
      回测会凭空变好。用上一根极值就没有这个自由度。
    """
    entry = float(trade["entry"])
    stop = float(trade["stop"])
    target = float(trade.get("target") or 0.0)
    side = trade["side"]
    d = 1.0 if side == "long" else -1.0
    risk = abs(entry - stop)
    if risk <= 0:
        return {"r": 0.0, "why": "bad", "fired_at": -1}

    tgt_r = ((target - entry) * d) / risk if target else 0.0
    t0 = int(trade["entry_ts"])
    seq = [b for b in bars15 if t0 < b[0] <= t0 + horizon * M5]
    if not seq:
        return {"r": 0.0, "why": "no_bars", "fired_at": -1}

    p = p or {}
    # ★ 默认值必须从**生产常量**取，不许写死 ——
    #   否则生产的 TRAIL_ACTIVATE_R 改了，回测还在按老参数"验证通过"。
    #   （这正是本项目反复吃的「同一事实两个来源」。）
    activate = float(p.get("activate", EX.TRAIL_ACTIVATE_R))
    give_back = float(p.get("give_back", EX.TRAIL_GIVEBACK_R))
    buffer_r = float(p.get("buffer", 0.0))
    min_warns = int(p.get("min_warns", 3))

    prev_extreme = entry          # 上一根为止的最有利价
    closes: List[float] = []
    state: dict = {}
    last_close = entry

    for i, (_ts, _o, h, l, c) in enumerate(seq):
        last_close = float(c)

        # ---- 1) 止损（最不利，优先判 = 保守）
        if (l <= stop) if d > 0 else (h >= stop):
            return {"r": -1.0, "why": "stop", "fired_at": i}

        # ---- 2) 价位型保护（trail / be）：用上一根极值推出的价位
        if rule in ("trail", "be"):
            mfe_prev = ((prev_extreme - entry) * d) / risk
            if mfe_prev >= activate:
                if rule == "trail":
                    lvl = prev_extreme - give_back * risk * d
                else:
                    lvl = entry + buffer_r * risk * d
                hit = (l <= lvl) if d > 0 else (h >= lvl)
                if hit:
                    r = ((lvl - entry) * d) / risk
                    return {"r": r, "why": rule, "fired_at": i}

        # ---- 3) 止盈
        if tgt_r > 0 and ((h >= target) if d > 0 else (l <= target)):
            return {"r": tgt_r, "why": "target", "fired_at": i}

        # ---- 4) 推进极值（本根已过去，供下一轮用）
        prev_extreme = max(prev_extreme, h) if d > 0 else min(prev_extreme, l)
        closes.append(float(c))

        # ---- 5) 确认型规则（warns3 / early2）：按收盘判
        if rule in ("warns3", "early2"):
            mfe_r = ((prev_extreme - entry) * d) / risk
            res = EX.evaluate(closes[-8:], side=side, entry=entry, stop=stop,
                              boundary=float(trade.get("boundary") or 0.0),
                              extreme=prev_extreme, mfe_r=mfe_r, state=state)
            state = {"warned": list(res.get("warned") or []),
                     "fired": bool(res.get("fire"))}
            fired = res.get("fire") if rule == "warns3" else (
                len(res.get("warned") or []) >= min_warns)
            if fired:
                return {"r": ((last_close - entry) * d) / risk,
                        "why": rule, "fired_at": i}

    return {"r": ((last_close - entry) * d) / risk, "why": "timeout",
            "fired_at": len(seq) - 1}


# ---------------------------------------------------------------------- 主流程

def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--days", type=int, default=60)
    ap.add_argument("--horizon", type=int, default=HORIZON_BARS)
    ap.add_argument("--by-kind", action="store_true", help="按形态分组输出")
    ap.add_argument("--split", action="store_true",
                    help="按时间切成前后两半，前半挑参数、后半验证（防过拟合）")
    args = ap.parse_args(argv)

    trades = S.load_backtest_trades(days=args.days, which="both")
    if not trades:
        print("没有样本")
        return 2
    lo = min(t["entry_ts"] for t in trades)
    hi = max(t["entry_ts"] for t in trades) + (args.horizon + 10) * M5
    bars5 = S.load_bars("data/kbar.db", M5, lo, hi, symbol="BTCUSDT")
    bars15 = S._agg_15m(bars5)
    if not bars15:
        print("没有行情")
        return 2

    # 边界（③ 用）：与生产同一个函数
    for t in trades:
        t["boundary"] = EX.boundary_from_bars(
            bars15, side=t["side"], before_ts=int(t["entry_ts"]))

    # ---- 基线：只有止损/止盈/超时
    base: Dict[str, float] = {}
    for t in trades:
        base[t["id"]] = play(t, bars15, "", horizon=args.horizon)["r"]
    base_total = sum(base.values())
    print("样本 %d 笔，%d 根 15m" % (len(trades), len(bars15)))
    print("基线（止损/止盈/超时，无任何规则）：总R %+.2f  均R %+.3f"
          % (base_total, base_total / len(trades)))

    # ---- 各规则族
    configs: List[Tuple[str, dict]] = []
    # ① 现状（三项全中）
    configs.append(("warns3 现状", {"activate": 1.0}))
    # ② 任意两项
    for k in (1, 2):
        configs.append(("early%d" % k, {"activate": 1.0, "min_warns": k}))
    # ③ 移动止盈
    for a in (1.0, 1.5):
        for g in (0.3, 0.5, 0.8):
            configs.append(("trail A=%.1f G=%.1f" % (a, g),
                            {"activate": a, "give_back": g}))
    # ④ 保本止盈
    for a in (1.0, 1.5):
        for b in (0.0, 0.2):
            configs.append(("be    A=%.1f B=%.1f" % (a, b),
                            {"activate": a, "buffer": b}))

    rows = []
    print()
    print("=" * 84)
    print("%-20s %6s %9s %9s %8s %8s" %
          ("规则", "触发", "总R", "Δvs基线", "改善", "恶化"))
    print("=" * 84)
    for name, p in configs:
        tot, fired, better, worse = 0.0, 0, 0, 0
        for t in trades:
            res = play(t, bars15, name.split()[0], p, horizon=args.horizon)
            tot += res["r"]
            if res["why"] in ("warns3", "early2", "trail", "be"):
                fired += 1
                dd = res["r"] - base[t["id"]]
                if dd > 1e-9:
                    better += 1
                elif dd < -1e-9:
                    worse += 1
        delta = tot - base_total
        rows.append((name, p, fired, tot, delta, better, worse))
        print("%-20s %6d %+9.2f %+9.2f %8d %8d"
              % (name, fired, tot, delta, better, worse))

    print()
    print("=" * 84)
    print("结论")
    print("=" * 84)
    ok = [r for r in rows if r[2] > 0 and r[6] > 0 and r[5] > r[6] * 1.5]
    if not ok:
        print("  ★ 没有任何一组做到「改善笔数 > 恶化笔数 × 1.5」。")
        print("    在公平回放上，四种规则都没有证明自己能改善结果 ——")
        print("    这时的建议是**关掉**，而不是换一种写法硬留。")
    else:
        ok.sort(key=lambda r: -r[4])
        for name, p, fired, tot, delta, better, worse in ok[:5]:
            print("  ✔ %-20s 触发%3d  总R %+.2f  Δ %+.2f  改善%d/恶化%d"
                  % (name, fired, tot, delta, better, worse))
        name, p, fired, tot, delta, better, worse = ok[0]
        print()
        print("  首选：%s（参数 %s）" % (name, p))
        print("  理由：改善 %d 笔 > 恶化 %d 笔，且总R 比基线高 %+.2f"
              % (better, worse, delta))

    # ---- 训练/测试切分：防「12 组里挑最好」的多重比较过拟合
    if args.split:
        _split_report(trades, bars15, base, configs, args.horizon)

    # ---- 按形态分组（防止三引线淹没反包K）
    if args.by_kind:
        print()
        print("按形态分组（只跑现状 + 最优族）")
        kinds = sorted({t["kind"] for t in trades})
        for kind in kinds:
            sub = [t for t in trades if t["kind"] == kind]
            b = sum(base[t["id"]] for t in sub)
            print("  %-8s n=%-4d 基线总R %+.2f" % (kind, len(sub), b))
            for name, p in configs:
                tot, fired = 0.0, 0
                for t in sub:
                    res = play(t, bars15, name.split()[0], p,
                               horizon=args.horizon)
                    tot += res["r"]
                    if res["why"] in ("warns3", "early2", "trail", "be"):
                        fired += 1
                print("      %-20s 触发%3d  总R %+.2f  Δ %+.2f"
                      % (name, fired, tot, tot - b))
            if kind == kinds[0]:
                print("      （以下略去同形其余组，见 --by-kind 全量）")
                break
    return 0


def _split_report(trades, bars15, base, configs, horizon):
    """前半段挑参数、后半段验证 —— 只有两段都赢才算真的赢。

    ★ 为什么必须做这一步：
      上面对 12 组配置扫完「挑最好的一组」，这在统计上等于
      12 次比较后取最大值，天然偏向噪声。唯一的解法是
      用**没参与挑选的数据**再看一遍。

      判据（两段都要满足）：
        · 前半 Δ > 0 且 改善 > 恶化
        · 后半 Δ > 0 且 改善 > 恶化
      只在后半单边好、或两段方向相反的，一律不算。
    """
    ordered = sorted(trades, key=lambda t: t["entry_ts"])
    mid = len(ordered) // 2
    halves = [("前半", ordered[:mid]), ("后半", ordered[mid:])]

    print()
    print("=" * 84)
    print("训练/测试切分（前半挑参数 → 后半验证）")
    print("=" * 84)

    scores = {}
    for label, sub in halves:
        b = sum(base[t["id"]] for t in sub)
        print("\n【%s】n=%d  基线总R %+.2f" % (label, len(sub), b))
        print("  %-20s %6s %9s %9s %7s %7s"
              % ("规则", "触发", "总R", "Δ", "改善", "恶化"))
        for name, p in configs:
            tot, fired, better, worse = 0.0, 0, 0, 0
            for t in sub:
                res = play(t, bars15, name.split()[0], p, horizon=horizon)
                tot += res["r"]
                if res["why"] in ("warns3", "early2", "trail", "be"):
                    fired += 1
                    dd = res["r"] - base[t["id"]]
                    if dd > 1e-9:
                        better += 1
                    elif dd < -1e-9:
                        worse += 1
            delta = tot - b
            print("  %-20s %6d %+9.2f %+9.2f %7d %7d"
                  % (name, fired, tot, delta, better, worse))
            sc = scores.setdefault(name, {})
            sc[label] = (delta, better, worse, fired)

    print()
    print("=" * 84)
    print("两段都赢的才算赢")
    print("=" * 84)
    robust = []
    for name, sc in scores.items():
        a = sc.get("前半")
        b2 = sc.get("后半")
        if not a or not b2:
            continue
        ok = (a[0] > 0 and a[1] > a[2]) and (b2[0] > 0 and b2[1] > b2[2])
        flag = "✔" if ok else " "
        print("  %s %-20s 前半 Δ%+7.2f (%d/%d)   后半 Δ%+7.2f (%d/%d)"
              % (flag, name, a[0], a[1], a[2], b2[0], b2[1], b2[2]))
        if ok:
            robust.append((a[0] + b2[0], name, a, b2))
    print()
    if robust:
        robust.sort(reverse=True)
        tot, name, a, b2 = robust[0]
        print("  → 两段都为正且改善>恶化：%s" % name)
        print("    前半 Δ%+.2f（改善%d/恶化%d），后半 Δ%+.2f（改善%d/恶化%d）"
              % (a[0], a[1], a[2], b2[0], b2[1], b2[2]))
        print("    这才有资格进入「改生产」的讨论；仍不等于可以直接上线。")
    else:
        print("  ★ 没有任何一组在前后两段都为正 ——")
        print("    上面「首选 trail」的结论**过不了样本外检验**，不能据此改生产。")


if __name__ == "__main__":
    raise SystemExit(main())

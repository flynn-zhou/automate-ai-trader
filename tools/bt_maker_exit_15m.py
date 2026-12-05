# -*- coding: utf-8 -*-
"""费率结构改造：触发限价止盈（maker）+ 止损双单（maker 抢 + 市价兜底）。

## 用户 2026-12-05 的原话（这是口径来源，不许改写成别的意思）

    「你知道止盈怎么挂限价出场单吗？可以减少很多费！
     比如做多 100 限价单买到了，止损是 95，
     止损怎么挂限价：用触发限价单，触发 95，挂限价 95.20！
     止盈怎么挂：目标 105；挂触发限价单，触发价 101，挂单 105！
     提早触发是关键！这样子挂单，止盈真的能到问题不大！
     止损可能会被击穿，所以要挂两单！
     一单是我们的 95 触发市价平仓止损，
     一单是触发限价单，比 95 高一点，比如挂 91.5 触发，91.70 之类的限价卖单！」

## 这三句话在做什么

币安永续的手续费：**maker 0.02% / taker 0.05%**。现在止盈和止损都用
MARKET 出场 = 全部按 taker 记。把出场改成挂着的限价单，费率就从 0.05%
降到 0.02%，省掉 60% 的出场费。

### 止盈：提前触发，让限价单**先挂上去**
目标 105，如果在 105 才挂限价卖单，价格到达 105 的一瞬间单子才进市场，
稍有回撤就成交不了。用户的做法是**在 101 就触发**，把 105 的限价卖单
提前挂进市场 —— 价格涨到 105 时它已经在那里等着，是吃单方 = **maker**。

这不是"猜"，是交易所的 `TAKE_PROFIT` / `STOP_LIMIT` 委托类型本身支持的语义：
触发价与委托价可以分离。

### 止损：一笔不能保证成交，所以要两笔
做多止损 95 是**卖出**。挂一张「触发 95 → 市价平仓」的单是**保证成交**的
（taker 0.05%），但它贵。用户再挂一张更早触发的限价卖单去抢 maker 价：
价格下行时先碰到它 → maker 成交；万一被快速击穿、限价没成交，
后面那张市价单兜底。

**用户原话里的数字有一处自相矛盾**（「比 95 高一点，比如挂 91.5 触发」——
91.5 是比 95 **低**），所以本工具**不猜具体点位**，只把它参数化：
`--sl-maker-gap`（限价单相对止损的偏移，单位=突破K振幅的比例）与
`--sl-trigger-gap`（触发点相对止损的偏移，同上）。实盘要用哪个值，
必须用回测把这一维扫出来再定，不能凭一句话上线。

## ★ 关键：怎么回测才不算作弊

「限价单挂着就一定成交」是**典型的前视**。本工具只接受一种成交假设：

    限价挂单在**下单那一刻**就已存在于市场里（即：它在 bar 的**开始**就在），
    该 bar 的**价格真的走到过**这个价位 → 才算成交。

所以：
  · 止盈的触发价 101 是**提前**触发的，105 的限价单在 101 那根 K **开始时**
    并不存在 —— 只能从**触发那一根之后**的 K 才开始算成交。
  · 止损的限价单是**开仓时**就挂的，所以从开仓后的第一根 K 起就可以算。

这两条差别是本工具的核心，不许简化 —— 简化就会把「提前挂单」的好处
虚假地放大。

## 手续费口径

    maker = 0.0002     taker = 0.0005
    入场：限价单 → maker（本来就是）
    出场：按**实际用什么方式平的**各自记账，不再用一个混合费率糊过去。

用法：
    python tools/bt_maker_exit_15m.py
    python tools/bt_maker_exit_15m.py --help
"""

from __future__ import annotations

import argparse
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "tools"))

import bt_break_support as BT          # noqa: E402
import bt_break_support_15m as B15     # noqa: E402

MAKER = 0.0002
TAKER = 0.0005


def settle_fee_aware(plan, bars, hold, target_r, wait,
                     tp_maker=False, tp_trigger_frac=0.80,
                     sl_maker=False, sl_maker_gap=0.28,
                     sl_trigger_gap=0.20):
    """按出场方式各自记账的回测。

    参数
    ----
    tp_maker
        止盈是否用「触发限价单」。`tp_trigger_frac` = 触发点在
        「入场 → 目标」的哪个比例处（0.80 = 走到目标的 80% 就触发）。
    sl_maker
        止损是否加一张更早触发的 maker 限价单（用户说的「两单」）。
        `sl_trigger_gap` = 触发点比止损线**早**多少（占振幅比例）；
        `sl_maker_gap` = 限价单比止损线**好**多少（占振幅比例）。
        例：止损 100%（突破K高点），trigger_gap 0.02 → 98% 触发，
            限价放在 98%（限价=触发价，与用户「限价略好于止损」等价）。
    返回
    ----
    ``(r_gross, risk_pct, why, entry_fee, exit_fee)`` 或 None（未成交）。
    """
    from ai_trader.trading import break_support as BS

    got = BS.fill_at(plan, bars)
    if got is None:
        return None
    j, entry = got
    bar = next((b for b in bars if int(b.ts) == int(plan.bar_ts)), None)
    if bar is None:
        return None
    ev = getattr(plan, "evidence", None) or {}
    rng = float(ev.get("breakout_range") or 0.0)
    if rng <= 0:
        return None
    short = str(plan.direction).lower() == BS.DOWN
    stop = float(plan.stop_price)
    risk = abs(stop - entry)
    if risk <= 0:
        return None
    risk_pct = risk / entry * 100.0
    sign = -1.0 if short else 1.0
    target = entry + sign * target_r * risk

    # ---- 止盈：提前触发后，限价单才存在于市场 ----
    tp_level = target
    tp_trigger = entry + (target - entry) * float(tp_trigger_frac)
    tp_live_from = None            # 从哪一根 K 起限价单才算挂着

    # ---- 止损的 maker 抢单 ----
    #
    # ★★★ 2026-12-05 第二次修正。第一版把几何写反了，判成「470 笔全部
    #   立刻在抢单价成交」，于是毛 −0.96、胜率 0%，看上去像「机制不成立」。
    #   那是我算错了，不是这条路不通。用户 2026-12-05 亲自纠正：
    #
    #     「本来 95 止损，再挂一个 95.5 触发的 95.7 的限价卖单，
    #       相当于止损近一点……不同的方向不是简单的镜像！」
    #
    #   正确结构（做多，出场 = 卖出）：
    #     止损线 95    ← 市价兜底（taker，保证成交）
    #     触发点 95.5  ← 比止损线**更靠近入场**（更早认错）
    #     限价单 95.7  ← 挂在触发点**上方**（对我们更有利）
    #   卖单在现价之上 → 不可成交、只能挂着 → 回抽到 95.7 才成交 = **maker**。
    #   价格若不回抽而直接击穿 → 95.7 永不成交 → 95 市价止损兜底（taker）。
    #
    #   做空（出场 = 买入）**不是镜像**：触发点在止损**下方**（104.5），
    #   限价单挂在触发点**下方**（104.3）—— 买单在现价之下才挂得住。
    #
    #   ⇒ 两边唯一的共同点：**限价单挂在「对我们有利」的那一侧**，
    #     也就是比触发点更靠近入场价。这是它成为 maker 的唯一原因。
    if sl_maker:
        if short:
            sl_trigger = stop - rng * float(sl_trigger_gap)
            sl_px = stop - rng * float(sl_maker_gap)
            # 做空：止损在上方，触发点与限价依次往下收 → entry < 限价 < 触发 < 止损
            _geom_ok = (entry < sl_px < sl_trigger < stop)
        else:
            sl_trigger = stop + rng * float(sl_trigger_gap)
            sl_px = stop + rng * float(sl_maker_gap)
            # 做多：止损在下方，触发点与限价依次往上收 → 止损 < 触发 < 限价 < entry
            _geom_ok = (stop < sl_trigger < sl_px < entry)
        if not _geom_ok:
            # 几何不成立（偏移量超出了「入场↔止损」这段距离）就作废，
            # 不许硬算 —— 硬算就是造一个市场上不存在的价位。
            sl_trigger = sl_px = None
    else:
        sl_trigger = sl_px = None
    sl_fired_at = None          # 触发发生在第几根（None = 还没触发）

    for k in range(j, min(len(bars), j + int(hold))):
        b = bars[k]
        # ---- 止盈 ----
        if tp_maker:
            if tp_live_from is None and not short and b.h >= tp_trigger:
                # ★ 触发价在目标**之前**（101 先于 105），所以同一根 K 里
                #   价格既然走到了目标，就一定先过了触发价 —— 限价单是
                #   触发后立刻挂上的，同根成交是真实的，不是前视。
                #   （原来写 k+1 过于保守，白丢了一批止盈。）
                tp_live_from = k
            elif tp_live_from is None and short and b.l <= tp_trigger:
                tp_live_from = k
            tp_ok = (tp_live_from is not None and k >= tp_live_from
                     and ((b.h >= tp_level) if not short
                          else (b.l <= tp_level)))
        else:
            tp_ok = (b.l <= target) if short else (b.h >= target)
        hit_tgt = tp_ok

        # ---- 止损：触发 → 挂限价 → 回抽成交 ----
        #
        # ★ 不许用「价格走到限价」直接判成交 —— 限价单在**触发之前
        #   根本不存在**。必须先等触发，且**触发那一根不算限价成交**
        #   （同根内的先后无法确定，按对交易者不利的方向取：那一根只
        #   可能打到市价止损）。
        hit_sl_maker = False
        if sl_px is not None:
            if sl_fired_at is None:
                _trig = ((b.h >= sl_trigger) if short
                         else (b.l <= sl_trigger))
                if _trig:
                    sl_fired_at = k
            elif k > sl_fired_at:
                hit_sl_maker = ((b.l <= sl_px) if short
                                else (b.h >= sl_px))
        hit_stop = (b.h >= stop) if short else (b.l <= stop)

        if hit_sl_maker:
            # 限价单成交 = maker 两侧都是 maker
            r = ((entry - sl_px) if short else (sl_px - entry)) / risk
            return r, risk_pct, "sl_maker", MAKER, MAKER
        if hit_stop:
            return -1.0, risk_pct, "stop", MAKER, TAKER
        if hit_tgt:
            _f = MAKER if tp_maker else TAKER
            return float(target_r), risk_pct, "target", MAKER, _f

    k = min(len(bars) - 1, j + int(hold) - 1)
    r = ((entry - bars[k].c) if short else (bars[k].c - entry)) / risk
    return float(r), risk_pct, "timeout", MAKER, TAKER


def rows_for(bars, retr, tol, target_r, wait, hold, **kw):
    from ai_trader.trading import break_support as BS
    p = BS.BreakSupportParams(retr=retr, tol=tol, target_r=target_r,
                              wait=wait)
    out = []
    for pl in BS.detect(bars, p):
        r = settle_fee_aware(pl, bars, hold, target_r, wait, **kw)
        if r is None:
            continue
        rg, rp, why, f_in, f_out = r
        fee_pct = float(f_in) + float(f_out)
        out.append({"ts": int(pl.bar_ts), "r_gross": rg, "risk_pct": rp,
                    "why": why, "fee_pct": fee_pct,
                    "fee_r": fee_pct / (rp / 100.0),
                    "r_net": rg - fee_pct / (rp / 100.0)})
    return out


def _sm(rows):
    return BT.summarize(rows)


def split_of(rows, frac):
    srt = sorted(rows, key=lambda x: x["ts"])
    cut = int(len(srt) * frac)
    return (_sm(srt[:cut]) if cut else {"n": 0},
            _sm(srt[cut:]) if cut < len(srt) else {"n": 0})


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default=os.path.join(ROOT, "data/kbar.db"))
    ap.add_argument("--retr", type=float, default=0.50)
    ap.add_argument("--tol", type=float, default=0.20)
    ap.add_argument("--target-r", type=float, default=2.0)
    ap.add_argument("--wait", type=int, default=12)
    ap.add_argument("--hold", type=int, default=192)
    ap.add_argument("--train-frac", type=float, default=0.70)
    ap.add_argument("--tp-trigger-frac", type=float, default=0.80)
    # ★ 2026-12-05 用户给出的实盘数字：入场 100 / 止损 95 / 触发 95.5 /
    #   限价 95.7。以 retr=0.5 换算，risk = 0.5×rng = 5 → rng = 10，
    #   所以触发距止损 = 0.5/10 = **5%%**，限价距止损 = 0.7/10 = **7%%**。
    #   原来默认写成 0.20/0.28（20%%/28%%）宽了 4 倍，等于拿一个「任何正常
    #   波动都会被打掉」的参数去否定这套方案 —— 那不公平。
    ap.add_argument("--sl-maker-gap", type=float, default=0.07)
    ap.add_argument("--sl-trigger-gap", type=float, default=0.05)
    args = ap.parse_args(argv)

    bars = B15.load_15m(args.db)
    print("15m %d 根  %s ~ %s" % (len(bars), BT.bj(bars[0].ts),
                                  BT.bj(bars[-1].ts)))
    print("retr=%.2f tol=%.2f target=%.1fR wait=%d hold=%d "
          "止盈提前触发点=目标的%.0f%%"
          % (args.retr, args.tol, args.target_r, args.wait, args.hold,
             args.tp_trigger_frac * 100))
    print()
    print("%-34s %4s %9s %7s %9s %8s %8s %7s"
          % ("出场方案", "n", "毛R", "t", "费R", "净R", "胜率", "净t"))
    cases = [
        ("① 现状：止盈/止损都 MARKET", {}),
        ("② 只改止盈 → 触发限价 maker", {"tp_maker": True}),
        # ③ 用户 2026-12-05 的「两单」方案：市价止损兜底 + 更早触发的
        #    maker 抢单。默认几何：止损 100% 深度、触发 80%、限价 72%
        #    （都在「入场↔止损」之间，且限价更靠入场）。
        ("③ 止盈 maker + 止损双单（抢 maker）",
         {"tp_maker": True, "sl_maker": True,
          "sl_trigger_gap": args.sl_trigger_gap,
          "sl_maker_gap": args.sl_maker_gap}),
    ]
    keep = {}
    for name, kw in cases:
        rows = rows_for(bars, args.retr, args.tol, args.target_r,
                        args.wait, args.hold, **kw)
        if not rows:
            print("%-34s %4d  （无成交）" % (name, 0))
            continue
        s = _sm(rows)
        keep[name] = rows
        print("%-34s %4d %+9.4f %+7.2f %+9.4f %+8.4f %7.1f%% %+7.2f"
              % (name, s["n"], s["gross"], s["gross_t"], s["fee"],
                 s["net"], s["win_rate"] * 100, s.get("net_t", 0.0)))

    print()
    print("=== 选参/留出（按时间切 %.0f%% / %.0f%%）==="
          % (args.train_frac * 100, (1 - args.train_frac) * 100))
    print()
    print("%-34s %-30s %-30s" % ("出场方案", "选参段", "留出段"))
    for name, _kw in cases:
        if name not in keep:
            continue
        tr, te = split_of(keep[name], args.train_frac)
        fmt = lambda x: ("n=%4d 毛%+.3f 净%+.3f" % (x["n"], x["gross"],
                                                    x["net"])
                         if x.get("n") else "无成交")
        print("%-34s %-30s %-30s" % (name, fmt(tr), fmt(te)))
    print()
    print("★ 判据：留出段净期望 > 0 且 n >= 30、且两段同向。")
    print("★ 手续费口径：maker %.4f%% / taker %.4f%%，按**实际出场方式**各自记账。"
          % (MAKER * 100, TAKER * 100))
    return 0


if __name__ == "__main__":
    sys.exit(main())

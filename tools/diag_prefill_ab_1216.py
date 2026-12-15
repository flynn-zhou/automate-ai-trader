# -*- coding: utf-8 -*-
"""「方案 A vs 方案 B」逐笔对照（2026-12-16）。

## 两个口径是什么

    B（研究口径，也是改造前生产唯一能算的那个）：
        止损 = bars[fk - stop_range_n : fk] 的最大单根振幅 → resolve_stop，
        通道线 = e144/e169[fk]，entry = entry_line_at(series, fk)。
        fk 是**成交根** —— 挂单那一刻根本不知道。

    A（本次上线口径）：同样的公式，但把右端换成 `ci + 1`（锚点桶的下一根，
        也就是最早可能成交的那一根），通道线取 e144/e169[ci]。
        全部是锚点桶**收盘时**已收定的量，所以挂单那一刻就能写进计划。

## 这张表要回答什么

    用户唯一的问题：A 与 B 的差别会不会改变结局？
    所以逐笔给出：止损%、通道失效线、成交价、出场原因/价/根数、净盈亏；
    再给汇总（合计 / 去最大一笔 / 出场分布）。**不调参、不筛笔**。

## 事件怎么造出来（这一步不能含糊）

    · A 的计划 = `plan_source._chan_pb_plans()` 在**锚点桶收盘那一轮**真实产出的
      那条计划（真实代码，不是这里另写的价格公式）。
    · B 的计划 = `MP.MpinSignal` 里研究跑道给的那一组价（entry/stop/e144/e169），
      与 `tools/diag_chan_pb_full_1215.py` 构造计划的字段**同一套**。
    · 两边都用 `pending_plan.to_thesis()` → `thesis.step()` 逐根推进（生产入口），
      编排复用 `tools/diag_chan_pb_full_1215.replay_one`（同一份实现，不另抄）。

## 为什么成交价两边会一样

    生产在挂单期内**每根 15m 收盘撤单重挂**（`engine._pending_chan_band_fn`），
    所以实际成交价恒等于「成交根那一根该挂的价」= B 的 entry。
    A 的 entry 只是**第一根**挂出去的价，它被重挂覆盖掉。
    → A/B 的差别**不在入场价**，只在止损与通道线（它们写死在计划里、不再重算）。
    这条结论由表里的 Δ成交价 列自己证明，不是这里口头声明。

用法：
    python tools/diag_prefill_ab_1216.py                # 47 笔全跑（约几分钟）
    python tools/diag_prefill_ab_1216.py --limit 3      # 冒烟
    python tools/diag_prefill_ab_1216.py --json-out ab.json
"""
from __future__ import annotations

import argparse
import dataclasses
import json
import os
import sys
import tempfile
import shutil

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
for _p in (ROOT, HERE):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import drill_chan_pb_1215 as D                                       # noqa: E402
import diag_chan_pb_full_1215 as FULL                                # noqa: E402

from ai_trader.trading import chan_pb_long as CH                     # noqa: E402
from ai_trader.trading import multipin_plan as MP                    # noqa: E402
from ai_trader.trading import pending_plan as P                      # noqa: E402
from ai_trader.trading import plan_source as PS                      # noqa: E402
from ai_trader.trading import thesis as T                            # noqa: E402

COST_PCT = float(CH.production_params().cost_pct)
BAR_MS = D.BAR_MS


def a_levels(b15, ci, prm, last_wick_i=-1, last_fill_i=-1):
    """方案 A 的整套价位：**直接调生产函数** `prefill_levels()`，不在这里重写。

    ★ 传进去的 bars 截断到 ci（= 锚点桶），函数自己会断言「ci 是最后一根」——
      这正是「挂单时不读未收盘 15m」那道闸。
    """
    tr = b15[:ci + 1]
    ser = MP.MpinSeries.build(tr, prm)
    return MP.prefill_levels(tr, ser, ci, MP.SIDE_UP, prm,
                             last_wick_i=last_wick_i, last_fill_i=last_fill_i)


def b_levels(sig):
    """方案 B（研究口径）的三个数：成交根那根上算出来的价。"""
    return {"entry": float(sig.entry), "stop": float(sig.stop),
            "invalid": float(sig.invalid_price),
            "e144": float(sig.e144), "e169": float(sig.e169)}


def as_sig_for_a(sig, lv):
    """把研究信号**只换价位**，得到方案 A 的那一条（其余字段原样）。

    这样做的好处：`replay_one` 的编排一个字都不用改，A/B 的差别只剩下
    被换掉的那三个数 —— 差别归因明确，不会掺进「两套编排」的差异。

    ★ band_lo/band_hi 按 A 的 e144/e169 重排（min/max 语义与 MpinSignal 一致）。
    """
    hi = max(lv.e144, lv.e169)
    lo = min(lv.e144, lv.e169)
    return dataclasses.replace(
        sig, fill_i=-1, fill_ts=0, pending=True,
        entry=float(lv.entry), stop=float(lv.stop),
        entry_line=float(lv.entry),
        e144=hi, e169=lo, stop_src=str(lv.stop_src),
        risk_pct=float(lv.risk_pct))


def run(b15, b5, sigs, limit=0, skip=0, verbose=True):
    t5 = [b.ts for b in b5]
    prm = CH.production_params()
    params = P.PendingParams()
    if skip:
        sigs = sigs[int(skip):]
    if limit:
        sigs = sigs[:int(limit)]
    tmpdir = tempfile.mkdtemp(prefix="ab1216_")
    rows = []
    try:
        prev_fill = None       # (wick_i, fill_i) —— 研究口径的「上一次成交」
        for n, s in enumerate(sigs, 1):
            ci = int(s.confirm_i)
            lw, lf = (-1, -1)
            if prev_fill is not None and int(prev_fill[1]) < ci:
                lw, lf = int(prev_fill[0]), int(prev_fill[1])
            lv = a_levels(b15, ci, prm, lw, lf)
            if lv is None:
                rows.append({"at": D.fmt(int(s.bucket_ts)), "skip": True})
                prev_fill = (int(s.wick_i), int(s.fill_i))
                continue
            b = b_levels(s)
            sigA = as_sig_for_a(s, lv)
            dA = os.path.join(tmpdir, "a%03d" % n)
            dB = os.path.join(tmpdir, "b%03d" % n)
            for d in (dA, dB):
                os.makedirs(d, exist_ok=True)
            rA = FULL.replay_one(b15, b5, t5, sigA, params, dA)
            rB = FULL.replay_one(b15, b5, t5, s, params, dB)
            row = {
                "at": D.fmt(int(s.bucket_ts)),
                "off": int(s.fill_i) - ci,
                "entryA": float(lv.entry), "entryB": b["entry"],
                "stopA": float(lv.stop), "stopB": b["stop"],
                "invA": float(lv.invalid_price), "invalidB": b["invalid"],
                "stop_srcA": str(lv.stop_src), "stop_srcB": str(s.stop_src),
                "A": rA, "B": rB,
            }
            row["stop_pctA"] = (abs(row["entryA"] - row["stopA"])
                               / row["entryA"] * 100.0)
            row["stop_pctB"] = (abs(row["entryB"] - row["stopB"])
                               / row["entryB"] * 100.0)
            rows.append(row)
            prev_fill = (int(s.wick_i), int(s.fill_i))
            if verbose:
                print("  %2d/%d %s 偏移%+d  止损%% A=%.3f B=%.3f  出场 A=%-18s B=%-18s"
                      "  净A=%+.2f 净B=%+.2f"
                      % (n, len(sigs), row["at"], row["off"],
                         row["stop_pctA"], row["stop_pctB"],
                         rA.get("reason") or rA.get("outcome") or "-",
                         rB.get("reason") or rB.get("outcome") or "-",
                         _net(rA), _net(rB)))
        return rows
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


def _pnl(rec):
    if not rec or rec.get("fill_px", 0) <= 0 or rec.get("exit_px", 0) <= 0:
        return None
    return D.pnl_of(rec["fill_px"], rec["stop_px"], rec["exit_px"], COST_PCT)


def _net(rec):
    p = _pnl(rec)
    return p["net"] if p and p["ok"] else 0.0


def _fmt_cell(s, w, right=False):
    return D._cell(s, w, right)


def report(rows):
    ok = [r for r in rows if not r.get("skip")]
    print("")
    print("=" * 118)
    print("逐笔对照（A = 锚点桶收盘算定 / B = 成交根算定；成交价两边都由「每根重挂」决定）")
    print("=" * 118)
    cols = [("#", 3, True), ("锚点", 16, False), ("偏移", 4, True),
            ("止损%A", 7, True), ("止损%B", 7, True), ("Δ止损%", 8, True),
            ("Δ止损点", 9, True), ("Δ通道线", 9, True),
            ("出场A", 19, False), ("出场B", 19, False),
            ("Δ出场点", 9, True), ("净A", 9, True), ("净B", 9, True),
            ("Δ净U", 9, True)]
    print("  " + " ".join(_fmt_cell(c[0], c[1], c[2]) for c in cols))
    print("  " + " ".join("-" * c[1] for c in cols))
    for i, r in enumerate(ok, 1):
        A, B = r["A"], r["B"]
        d_exit = (float(A.get("exit_px") or 0) - float(B.get("exit_px") or 0))
        vals = [str(i), r["at"], "%+d" % r["off"],
                "%.3f" % r["stop_pctA"], "%.3f" % r["stop_pctB"],
                "%+.4f" % (r["stop_pctA"] - r["stop_pctB"]),
                "%+.2f" % (r["stopA"] - r["stopB"]),
                "%+.2f" % (r["invA"] - r["invalidB"]),
                (A.get("reason") or A.get("outcome") or "-")[:19],
                (B.get("reason") or B.get("outcome") or "-")[:19],
                "%+.2f" % d_exit,
                "%+.2f" % _net(A), "%+.2f" % _net(B),
                "%+.2f" % (_net(A) - _net(B))]
        print("  " + " ".join(_fmt_cell(v, c[1], c[2])
                              for v, c in zip(vals, cols)))
    print("")
    print("=" * 118)
    print("汇总")
    print("=" * 118)
    for tag in ("A", "B"):
        recs = [r[tag] for r in ok]
        filled = [x for x in recs if x.get("fill_px", 0) > 0]
        nets = [_net(x) for x in filled if _pnl(x) and _pnl(x)["ok"]]
        rs = [_pnl(x)["r"] for x in filled if _pnl(x) and _pnl(x)["ok"]]
        print("")
        print("方案 %s：" % tag)
        print("  信号 %d ｜ 成交 %d ｜ 未成交 %d"
              % (len(recs), len(filled), len(recs) - len(filled)))
        dist = {}
        for x in recs:
            k = x.get("reason") or x.get("outcome") or "?"
            dist[k] = dist.get(k, 0) + 1
        print("  出场分布：%s"
              % " ｜ ".join("%s %d" % (k, dist[k])
                            for k in sorted(dist, key=lambda z: -dist[z])))
        D._print_stats("  全部成交单：", nets, rs)
    netsA = [_net(r["A"]) for r in ok if r["A"].get("fill_px", 0) > 0]
    netsB = [_net(r["B"]) for r in ok if r["B"].get("fill_px", 0) > 0]
    print("")
    print("  A − B 合计差：%+.2f U（A %+.2f / B %+.2f）"
          % (sum(netsA) - sum(netsB), sum(netsA), sum(netsB)))
    diff = [(r["at"], _net(r["A"]) - _net(r["B"])) for r in ok
            if abs(_net(r["A"]) - _net(r["B"])) > 1e-9]
    print("  净盈亏有差别的笔数：%d / %d" % (len(diff), len(ok)))
    for at, d in diff:
        print("    %s  Δ %+.2f U" % (at, d))
    chg = [(r["at"], r["A"].get("reason"), r["B"].get("reason")) for r in ok
           if str(r["A"].get("reason")) != str(r["B"].get("reason"))]
    print("  出场原因改变的笔数：%d / %d" % (len(chg), len(ok)))
    for at, ra, rb in chg:
        print("    %s  %s → %s" % (at, rb, ra))
    # ---- 价差本身的分布（与结局无关的那部分）
    dstop = [r["stopA"] - r["stopB"] for r in ok]
    dinv = [r["invA"] - r["invalidB"] for r in ok]
    dentry = [r["entryA"] - r["entryB"] for r in ok]
    dfill = [(r["A"].get("fill_px") or 0) - (r["B"].get("fill_px") or 0)
             for r in ok]
    print("")
    print("  三个价位的差（A − B）：")
    for name, xs in (("挂单价", dentry), ("止损价", dstop),
                     ("通道失效线", dinv), ("实际成交价", dfill)):
        if not xs:
            continue
        print("    %-12s 非零 %2d/%d ｜ min %+9.2f ｜ max %+9.2f ｜ 均值 %+8.2f"
              % (name, sum(1 for x in xs if abs(x) > 1e-9), len(xs),
                 min(xs), max(xs), sum(xs) / len(xs)))
    dsp = [r["stop_pctA"] - r["stop_pctB"] for r in ok]
    if dsp:
        print("    止损%% 差  非零 %2d/%d ｜ min %+.4f ｜ max %+.4f ｜ 均值 %+.4f"
              % (sum(1 for x in dsp if abs(x) > 1e-12), len(dsp),
                 min(dsp), max(dsp), sum(dsp) / len(dsp)))
    return ok


def main(argv=None):
    ap = argparse.ArgumentParser(description="方案 A vs B 逐笔对照")
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--skip", type=int, default=0)
    ap.add_argument("--json-out", default="")
    ap.add_argument("--report-file", default="",
                    help="只出报表：从这份（可能由多块合并的）json 读结果")
    a = ap.parse_args(argv)
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    if a.report_file:
        with open(a.report_file, encoding="utf-8") as f:
            rows = json.load(f)
        print("从 %s 读入 %d 条已测结果" % (a.report_file, len(rows)))
        report(rows)
        return 0
    b15 = D.load_klines("15m")
    b5 = D.load_klines("5m")
    sigs = CH.detect_long(b15, fine5=b5)
    print("成本口径：往返 %.2f%% ｜ 本金 %.0fU ｜ 风险 %.0f%% ｜ 杠杆上限 %.0fx"
          % (COST_PCT, D.CAPITAL_USD, D.RISK_PCT, D.LEVERAGE_CAP))
    print("15m=%d 5m=%d ｜ 成交信号 %d 条 ｜ 只测已成交的那批（未成交没有结局可比）"
          % (len(b15), len(b5), len(sigs)))
    rows = run(b15, b5, sigs, limit=a.limit, skip=a.skip)
    ok = report(rows)
    if a.json_out:
        with open(a.json_out, "w", encoding="utf-8") as f:
            json.dump(ok, f, ensure_ascii=False, indent=1)
        print("已写出 %s" % a.json_out)
    return 0


if __name__ == "__main__":
    sys.exit(main())

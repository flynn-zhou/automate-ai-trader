# -*- coding: utf-8 -*-
"""诊断「为什么一单都开不出来」：开仓窗口 / 量能门槛 / 当前趋势。

用法（在仓库根目录跑）：
    python tools/diag_flat_market.py

为什么要这个工具（2026-12-07）：
  用户问「明明一直在涨，做多要么止损要么被拦要么作废」。答案分散在
  三个地方：开仓窗口（build_open_windows）、量能门槛（WINDOW_VOL_MULT）、
  以及 Guard 的「禁止开新仓」。前两个只有把生产的 PlanSource 装配起来
  才看得见，而它们**不落库**（窗口是内存算的），所以事后查日志查不到。
  这个工具就是那条「问生产本人」的路。
"""
from __future__ import annotations

import datetime as dt
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
                if os.path.basename(os.getcwd()) != "automate-ai-trader" else ".")

from ai_trader.config import load as load_cfg          # noqa: E402
from ai_trader.main import kbar_lines_for, pending_source_for  # noqa: E402
from ai_trader.trading.plan_source import WINDOW_VOL_MULT, WINDOW_VOL_WIN  # noqa: E402


def _h(ms):
    return dt.datetime.fromtimestamp(int(ms) / 1000).strftime("%m-%d %H:%M")


def main() -> int:
    cfg = load_cfg()
    lines = kbar_lines_for(cfg)
    produce = pending_source_for(cfg, lines)
    if produce is None:
        print("计划源为 None —— 这就是一单都开不出来的原因")
        return 2
    src = None
    for c in (produce.__closure__ or ()):
        v = c.cell_contents
        if hasattr(v, "context"):
            src = v
            break
    if src is None:
        print("找不到 PlanSource（生产装配变了？）")
        return 2

    ctx = src.context()
    ws = ctx.windows or []
    now = int(dt.datetime.now().timestamp() * 1000)
    print("开仓窗口总数: %d" % len(ws))
    for w in ws[-6:]:
        mark = "   <== 现在在这里" if int(w.start_ms) <= now < int(w.end_ms) else ""
        print("   %s -> %s  %s%s" % (_h(w.start_ms), _h(w.end_ms), w.direction, mark))
    print("当前是否在窗口内: %s" % (ctx.window_at(now) is not None))

    b1h = src._bars_1h(200)
    vols = src._h1_volumes()
    tags = src._tags()
    hours = sorted(set(int(b.ts) for b in b1h))
    print("")
    print("突破/反转 tag 的量比（门槛 %.1f×前 %d 小时均量）:" % (WINDOW_VOL_MULT, WINDOW_VOL_WIN))
    hit = miss = 0
    ratios = []
    for idx, ts in enumerate(hours):
        tg = tags.get(ts)
        if not tg or tg[0] not in ("突破", "反转"):
            continue
        prev = [float(vols.get(t, 0.0)) for t in hours[max(0, idx - WINDOW_VOL_WIN):idx]]
        avg = sum(prev) / len(prev) if prev else 0.0
        v = float(vols.get(ts, 0.0))
        ratio = (v / avg) if avg else 0.0
        ratios.append(ratio)
        ok = ratio >= WINDOW_VOL_MULT
        hit += ok
        miss += (not ok)
        print("   %s %s 量比 %.2f  %s" % (_h(ts), tg, ratio, "PASS" if ok else "FAIL"))
    if ratios:
        print("")
        print("共 %d 个：过门槛 %d / 没过 %d" % (len(ratios), hit, miss))
        rs = sorted(ratios)
        print("量比 min %.2f / 中位 %.2f / max %.2f" % (rs[0], rs[len(rs) // 2], rs[-1]))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
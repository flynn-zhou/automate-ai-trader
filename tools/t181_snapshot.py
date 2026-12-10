#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""T181 观察量具：窗口开口之后，倒V / 中继EMA 到底出不出单。只读。

## 这个工具为什么要这么写时间

docs/HANDOFF-DSH-SESSION.md 里有两条硬约定，本工具**必须**遵守：

  · 第 98 行：「时区换算唯一正统：range/engine.py 的 ts8(ms)。别自己写。」
  · 第 424 行：「时区必须显式 …… 工具默认按北京时间，但两个时区都印出来。」

★ 为什么这条规矩这么重：2026-12-10 有人（就是写这个工具的人）在临时脚本里
  自己写了 time.gmtime 格式化，又把服务器墙钟（CST）当成 UTC 去和行情时间戳
  比，得出「行情断供 8 小时」的结论 —— 而 8 小时正好是时差。真实现场是：
  行情最新 bar 只落后 6 分钟，一切正常。

  所以本工具做了三件防呆：
    ① 换算一律走 ts8()，不自己写 strftime；
    ② 每行时间都**同时**印 UTC 与北京时间；
    ③ 明确算出「最新 bar 距现在多少分钟」，让断供误读当场露馅。
"""
from __future__ import annotations

import datetime
import os
import sqlite3
import sys
import time

# ★ 这个工具会被 scp 到服务器上跑（/tmp/t181.py），那时按文件路径推出来的
#   ROOT 是 "/"，import 会失败。所以 cwd 也进 sys.path —— 前提是在仓库根目录下跑。
HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
for _p in (ROOT, os.getcwd()):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from ai_trader.range.engine import ts8          # noqa: E402  唯一正统的北京时间

TZ_OFFSET = 8


def both(ms):
    """同一个绝对时刻的两种渲染 —— 任何一行时间都不许只印一种。"""
    ms = int(ms or 0)
    if ms <= 0:
        return "-"
    utc = time.strftime("%m-%d %H:%M", time.gmtime(ms / 1000))
    return "%s UTC / %s CST" % (utc, ts8(ms))


def _base():
    """数据根目录：优先 cwd（在仓库根目录跑），否则按文件位置推。

    ★ 为什么要这一步：这个工具被 scp 到 /tmp 跑时，ROOT 会推成 "/"，
      于是 data/kbar.db 变成 /data/kbar.db（不存在），四段数据全被
      "文件不在就跳过" 的守卫**静默**跳过 —— 表现是只印一行时间就正常退出。
      静默跳过比报错更难查，所以这里显式挑目录，四个库一个都找不到就报错。
    """
    for cand in (os.getcwd(), ROOT):
        if os.path.exists(os.path.join(cand, "data", "kbar.db")):
            return cand
    raise SystemExit("找不到 data/kbar.db —— 请在仓库根目录下运行（cwd=%s）"
                     % os.getcwd())


BASE = _base()


def conn(rel):
    p = os.path.join(BASE, rel)
    if not os.path.exists(p):
        return None
    return sqlite3.connect("file:%s?mode=ro" % os.path.abspath(p), uri=True)


def main():
    now_ms = int(time.time() * 1000)
    print("现在: %s" % both(now_ms))
    print()

    # ---- 行情新鲜度：这一节专门用来杀掉「断供」误读 ----
    kb = conn("data/kbar.db")
    if kb is not None:
        last = kb.execute("select max(ts) from kbar_evolution").fetchone()[0]
        age_min = (now_ms - int(last)) / 60000.0 if last else 0
        print("行情最新 15m bar: %s" % both(last))
        print("  → 距现在 %.0f 分钟%s"
              % (age_min, "（正常，15m 周期）" if age_min < 30
                 else " ★★ 超过 30 分钟，可能是供数问题，先查 feed 再查逻辑"))
        kb.close()
    print()

    # ---- 扫描统计：detect_all 每次扫全历史，所以只取最新一行，不跨行相加 ----
    tdb = conn("data/market_trade.db")
    if tdb is not None:
        rows = tdb.execute("select ts, bar_ts, n_plans, stats_json from scan_stats"
                           " order by ts desc limit 1").fetchall()
        if not rows:
            print("scan_stats 是空的")
        else:
            ts, bar_ts, n_plans, js = rows[0]
            print("最近一次扫描: 写入 %s | 判的 bar %s | 产出计划 %s"
                  % (both(ts), both(bar_ts), n_plans))
            print("  → 扫描已过去 %.0f 分钟" % ((now_ms - int(ts)) / 60000.0))
            import json
            st = json.loads(js or "{}")
            win = {k: v for k, v in st.items() if k.endswith(":outside_window")}
            print("  被窗口闸挡掉合计 %d 次（全历史口径）" % sum(win.values()))
            print()
            print("  -- 倒V / 中继EMA 分项（why 为空 = 真产出计划）--")
            hit = {k: v for k, v in st.items() if ("倒V" in k or "EMA" in k)}
            if not hit:
                print("     (统计里没有这两个变体的键)")
            prod = False
            for k, v in sorted(hit.items(), key=lambda x: -x[1]):
                # ★ 成功标记两种都有：pending_plan 的探测器成功时 why=""，
                #   有的探测器（如中继EMA）成功时 why="ok"。只认空串会漏。
                ok = k.endswith(":") or k.endswith(":ok")
                if ok:
                    prod = True
                print("     %-50s %4d%s" % (k, v, "  <==" if ok else ""))
            print()
            print("  判据①（形态出计划）: %s"
                  % ("有 —— 见上面 <= 标记的行" if prod else "**仍然 0 条**"))
        tdb.close()
    print()

    # ---- 落库的 thesis ----
    pdb = conn("data/market_pending.db")
    if pdb is not None:
        print("thesis 按形态（全历史）:")
        q = ("select kind, count(*), sum(case when filled_ts>0 then 1 else 0 end)"
             " from pending_theses group by kind order by 2 desc")
        for kind, n, fl in pdb.execute(q).fetchall():
            print("  %-34s %3d 条 成交 %s" % (str(kind)[:34], n, fl or 0))
        print()
        print("最近 6 条:")
        q2 = ("select kind, state, bar_ts, filled_ts from pending_theses"
              " order by bar_ts desc limit 6")
        for k, s, bt, ft in pdb.execute(q2).fetchall():
            print("  %-30s %-11s bar %s 成交 %s"
                  % (str(k)[:30], s, both(bt),
                     both(ft) if (ft or 0) else "否"))
        pdb.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
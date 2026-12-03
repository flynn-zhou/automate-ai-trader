#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""ENGULF-1 追查：反包那条 thesis 的 order_price / stop / target 出自哪一次计算。

现象：thesis_id 里嵌的价格（58661）与 order_price 列（56379.00）不一致，
且 1R 实测 4.5691%（应为 0.5%）。三种可能：

  (a) 计划生成后 order_price 被别的机制改过（重挂/移动止损）
  (b) 三个价分别来自不同时刻的计算（跨轮串味）
  (c) 落库时取错了字段

把整行原样打出来，配合 `pending_thesis_actions` 的动作序列还原。
"""
from __future__ import annotations

import json
import os
import sqlite3
import sys
import time

ROOT = os.environ.get("BT_ROOT", "/home/cryptobot/ai-trader")
PD = os.path.join(ROOT, "data", "market_pending.db")
KIND_FBK = "区间突破失败·反包延续"


def ts(v):
    v = int(float(v or 0))
    return "-" if v <= 0 else time.strftime("%m-%d %H:%M:%S",
                                            time.localtime(v / 1000))


def main():
    c = sqlite3.connect("file:%s?mode=ro" % PD, uri=True)
    c.row_factory = sqlite3.Row
    row = c.execute("SELECT * FROM pending_theses WHERE kind=?",
                    (KIND_FBK,)).fetchone()
    if not row:
        print("没有反包计划")
        return 1
    d = dict(row)
    print("=" * 76)
    print("反包 thesis 完整行")
    print("=" * 76)
    for k in sorted(d):
        v = d[k]
        if k.endswith("_ts") and v:
            print("  %-16s %-20s (%s)" % (k, v, ts(v)))
        else:
            print("  %-16s %r" % (k, v))

    # 价格自洽性
    tid = str(d.get("thesis_id") or "")
    parts = tid.split("|")
    print("\n" + "=" * 76)
    print("价格自洽性")
    print("=" * 76)
    print("  thesis_id 拆解：%s" % (parts,))
    if len(parts) >= 4:
        try:
            id_px = float(parts[3])
        except ValueError:
            id_px = None
        entry = float(d.get("order_price") or 0)
        stop = float(d.get("stop_price") or 0)
        tgt = float(d.get("target_price") or 0)
        print("  thesis_id 里的价 = %s" % id_px)
        print("  order_price 列   = %.2f  %s"
              % (entry, "← 不一致！" if id_px and abs(id_px - entry) > 0.5
                 else "一致"))
        for label, px in (("order_price", entry), ("id 价", id_px or 0)):
            if px > 0:
                print("  若以 %-12s 为入场：" % label)
                print("      1R(0.5%%) = %.4f → 做空止损应为 %.2f，止盈应为 %.2f"
                      % (px * 0.005, px + px * 0.005,
                         px - 2 * px * 0.005))
        print("  库里的 stop=%.2f  target=%.2f" % (stop, tgt))
        print("\n  反推：target 用的 risk = |entry - target| / 2 = %.4f"
              % (abs(entry - tgt) / 2.0))
        print("        该 risk 对应的价格 = risk / 0.005 = %.2f"
              % (abs(entry - tgt) / 2.0 / 0.005))
        print("        库里的 stop 反推 risk = |entry - stop| = %.4f"
              % abs(entry - stop))
        print("        该 risk 对应的价格 = %.2f" % (abs(entry - stop) / 0.005))

    # 动作序列
    print("\n" + "=" * 76)
    print("动作序列（pending_thesis_actions）")
    print("=" * 76)
    try:
        acts = list(c.execute(
            "SELECT kind, bar_ts, created_at, payload FROM pending_thesis_actions "
            "WHERE thesis_id=? ORDER BY created_at", (tid,)))
        print("  共 %d 条动作" % len(acts))
        for a in acts:
            print("  %s  %-14s bar_ts=%s" % (ts(a[2]), a[0], a[1]))
            try:
                pl = json.loads(a[3] or "{}")
                print("      %s" % json.dumps(pl, ensure_ascii=False)[:260])
            except Exception:
                print("      %s" % str(a[3])[:200])
    except Exception as e:  # noqa: BLE001
        print("  查不到：%s" % e)

    # 同 kind 的历史动作（看是否有过其它价）
    print("\n" + "=" * 76)
    print("该 thesis 在 decisions 里的记录")
    print("=" * 76)
    td = os.path.join(ROOT, "data", "market_trade.db")
    if os.path.exists(td):
        t = sqlite3.connect("file:%s?mode=ro" % td, uri=True)
        try:
            rows = list(t.execute(
                "SELECT ts, action, reason FROM decisions "
                "WHERE reason LIKE ? ORDER BY ts DESC LIMIT 8",
                ("%反包延续%",)))
            print("  命中 %d 条" % len(rows))
            for r in rows:
                print("  %s [%s] %s" % (ts(r[0]), r[1], str(r[2])[:190]))
        except Exception as e:  # noqa: BLE001
            print("  查不到：%s" % e)
        t.close()
    c.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())

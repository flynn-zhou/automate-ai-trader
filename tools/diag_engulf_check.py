#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""ENGULF-1：反包计划核对（方向一致 / 只落一条 thesis / 1R=0.5% 生效）

## 先分清两个「反包」

本仓库有两个都叫反包、但 **R 单位不同** 的东西，混了就是灾难：

  | | `engulf.py`（15m反包K） | `fbk_continue.py`（区间突破失败·反包延续） |
  |---|---|---|
  | 信号 | 实体反包（前阴当阳、实体包住） | `range_evolution.tag == '反包'` |
  | 1R | **振幅**（最高−最低） | **入场价 × 0.5%**（`RISK_FRAC`） |
  | 止盈 | 入场 + 0.6 × 振幅 | 入场 ± 2.0 × 1R（`RR`） |

本任务核对的是**后者**（`KIND_FBK`）：它的 1R 是固定百分比，
所以「1R=0.5% 生效」是一个可以逐笔验算的等式，而不是口径争论。

## 三项判据（都能证伪）

1. **方向一致**：做多单必须 `stop < entry < target`，做空反之。
   同时 `evidence.tag_direction` 归一化后必须等于 `direction`。
   ★ 判据写在代码里（`fbk_continue.py:244-249`），这里只验算结果。
2. **只落一条 thesis**：同一行区间（`bar_ts` 相同）只允许一条。
   引擎按 `thesis_id` 去重，所以「重复」表现为同 `bar_ts` 多条。
3. **1R = 0.5%**：`|entry − stop| / entry` 必须等于 0.005（容差 1e-6 相对）。
   同时 `|target − entry| / risk` 必须等于 `RR = 2.0`。

## 为什么容差这么严

`risk = |order_price| * RISK_FRAC` 是纯算术，没有任何四舍五入环节。
只要不是精确的 0.005，就说明中间有人动了这个数（或者落库时取了别的价）。
把容差放宽到「差不多」，这个核对就变成了走过场。

用法：
    .venv/bin/python tools/diag_engulf_check.py
"""
from __future__ import annotations

import json
import os
import sqlite3
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if not os.path.isdir(os.path.join(ROOT, "ai_trader")):
    ROOT = os.environ.get("BT_ROOT", "/home/cryptobot/ai-trader")
PD = os.path.join(ROOT, "data", "market_pending.db")
RD = os.path.join(ROOT, "data", "market_range.db")

KIND_FBK = "区间突破失败·反包延续"
RISK_FRAC = 0.005
RR = 2.0
REL_TOL = 1e-6          # 纯算术，容差只用来吸收浮点表示误差


def ts(v):
    v = int(float(v or 0))
    return "-" if v <= 0 else time.strftime("%m-%d %H:%M",
                                            time.localtime(v / 1000))


def ro(path):
    return sqlite3.connect("file:%s?mode=ro" % path, uri=True)


def main():
    print("=" * 82)
    print("ENGULF-1 反包计划核对（KIND_FBK = %r）" % KIND_FBK)
    print("=" * 82)

    if not os.path.exists(PD):
        print("找不到 %s" % PD)
        return 1

    c = ro(PD)
    c.row_factory = sqlite3.Row
    cols = {r[1] for r in c.execute("PRAGMA table_info(pending_theses)")}
    rows = list(c.execute("SELECT * FROM pending_theses ORDER BY updated_ts DESC"))
    print("\n pending_theses 共 %d 行" % len(rows))

    # ---- 0. 这条策略到底有没有落过库 ----
    fbk = [dict(r) for r in rows if str(r["kind"] or "") == KIND_FBK]
    kinds = {}
    for r in rows:
        kinds[str(r["kind"] or "?")] = kinds.get(str(r["kind"] or "?"), 0) + 1
    print("\n【0】库里的形态分布：")
    for k, v in sorted(kinds.items(), key=lambda x: -x[1]):
        mark = "  ← 本任务" if k == KIND_FBK else ""
        print("   %-40s %4d%s" % (k[:40], v, mark))

    if not fbk:
        print("\n★ 结论：**一条反包计划都没有落库** —— 这项核对没有样本。")
        print("  这本身是一个可核对的结论（不是「通过」，是「无样本」）。")
        _check_switch(c)
        c.close()
        return 0

    print("\n【1】反包计划 %d 条，逐笔核对：" % len(fbk))
    bad_dir, bad_risk, bad_rr, bad_tag = [], [], [], []
    for r in fbk:
        tid = str(r.get("thesis_id") or "")
        d = str(r.get("direction") or "").strip().lower()
        entry = float(r.get("order_price") or 0.0)
        stop = float(r.get("stop_price") or 0.0)
        tgt = float(r.get("target_price") or 0.0)
        ok = True
        # ① 方向：做多 stop<entry<target；做空 target<entry<stop
        if d == "up":
            if not (stop < entry < tgt):
                bad_dir.append((tid, d, entry, stop, tgt))
                ok = False
        elif d == "down":
            if not (tgt < entry < stop):
                bad_dir.append((tid, d, entry, stop, tgt))
                ok = False
        else:
            bad_dir.append((tid, "方向非法:%r" % d, entry, stop, tgt))
            ok = False
        # ② 1R = 0.5%
        risk = abs(entry - stop)
        rel = abs(risk / entry - RISK_FRAC) / RISK_FRAC if entry else float("inf")
        if rel > REL_TOL:
            bad_risk.append((tid, entry, stop, risk, risk / entry if entry else 0))
            ok = False
        # ③ 止盈 = RR × 1R
        rr_act = abs(tgt - entry) / risk if risk > 0 else float("inf")
        if abs(rr_act - RR) > REL_TOL * RR:
            bad_rr.append((tid, rr_act))
            ok = False
        # ④ tag 方向与下单方向一致
        try:
            ev = json.loads(r.get("evidence") or "{}")
        except Exception:
            ev = {}
        td = str(ev.get("tag_direction") or "").strip().lower()
        if td and td != d:
            bad_tag.append((tid, td, d))
        flag = "OK " if ok else "✗  "
        print("   %s %s %-5s entry=%-10.2f stop=%-10.2f tgt=%-10.2f "
              "1R=%.4f%% RR=%.3f"
              % (flag, tid[:36], d, entry, stop, tgt,
                 (risk / entry * 100.0) if entry else 0, rr_act))

    # ---- 2. 去重：同一 bar_ts 只许一条 ----
    print("\n【2】去重核对（同一 bar_ts 只允许一条 thesis）：")
    by_bar = {}
    for r in fbk:
        by_bar.setdefault(int(r.get("bar_ts") or 0), []).append(
            str(r.get("thesis_id") or ""))
    dup = {k: v for k, v in by_bar.items() if len(v) > 1}
    print("   bar_ts 去重后 %d 组 / 原 %d 条" % (len(by_bar), len(fbk)))
    if dup:
        print("   ✗ 重复组 %d 个：" % len(dup))
        for k, v in list(dup.items())[:6]:
            print("      bar_ts=%s (%s) → %d 条：%s"
                  % (k, ts(k), len(v), [x[:30] for x in v]))
    else:
        print("   OK 无重复（每行区间只落一条）")

    # ---- 汇总 ----
    print("\n" + "=" * 82)
    print("核对结论")
    print("=" * 82)
    print("   样本：%d 条反包计划" % len(fbk))
    print("   ① 方向一致     ：%s" % ("OK 全部通过" if not bad_dir
                                    else "✗ %d 条不符" % len(bad_dir)))
    for b in bad_dir[:5]:
        print("        %s" % (b,))
    print("   ② 只落一条     ：%s" % ("OK 无重复" if not dup
                                    else "✗ %d 组重复" % len(dup)))
    print("   ③ 1R = 0.5%%    ：%s" % ("OK 全部通过" if not bad_risk
                                     else "✗ %d 条不符" % len(bad_risk)))
    for b in bad_risk[:5]:
        print("        tid=%s entry=%.2f stop=%.2f 实际1R=%.6f%%"
              % (b[0][:36], b[1], b[2], b[4] * 100))
    print("   ④ 止盈 = 2R    ：%s" % ("OK" if not bad_rr
                                    else "✗ %d 条不符" % len(bad_rr)))
    for b in bad_rr[:5]:
        print("        tid=%s 实际RR=%.4f" % (b[0][:36], b[1]))
    print("   ⑤ tag 方向一致 ：%s" % ("OK" if not bad_tag
                                    else "✗ %d 条不符" % len(bad_tag)))
    for b in bad_tag[:5]:
        print("        tid=%s tag=%s 下单方向=%s" % (b[0][:36], b[1], b[2]))

    _check_switch(c)
    c.close()
    return 0


def _check_switch(c):
    """开关与 tag 供给：没有计划时，要能分清「没打开」还是「没信号」。"""
    print("\n【附】开关与 tag 供给（区分「没打开」与「没信号」）：")
    env = os.environ.get("AI_FBK_CONTINUE")
    print("   AI_FBK_CONTINUE = %r" % env)
    try:
        from ai_trader.trading import fbk_continue as F
        print("   is_enabled() = %s（ENABLED 常量=%s）"
              % (F.is_enabled(), F.ENABLED))
        print("   RISK_FRAC = %s  RR = %s" % (F.RISK_FRAC, F.RR))
    except Exception as e:  # noqa: BLE001
        print("   导入失败：%s" % e)
    # 最近的 反包 tag
    if os.path.exists(RD):
        r = ro(RD)
        try:
            n = r.execute("SELECT COUNT(*) FROM range_evolution "
                          "WHERE tag=? ", (TAG,)).fetchone()[0]
            last = r.execute("SELECT MAX(ts) FROM range_evolution "
                             "WHERE tag=?", (TAG,)).fetchone()[0]
            print("   range_evolution 里 tag='反包' 共 %d 行，最后一条 %s"
                  % (n, ts(last)))
            print("   最近 6 条反包 tag：")
            for row in r.execute(
                    "SELECT ts, direction FROM range_evolution "
                    "WHERE tag=? ORDER BY ts DESC LIMIT 6", (TAG,)):
                print("      %s  direction=%s" % (ts(row[0]), row[1]))
        except Exception as e:  # noqa: BLE001
            print("   查 range_evolution 失败：%s" % e)
        r.close()


TAG = "反包"

if __name__ == "__main__":
    sys.exit(main())

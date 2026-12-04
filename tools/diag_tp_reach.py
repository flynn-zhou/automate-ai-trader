#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""TP-1 诊断：4.27R 的止盈，现实中到底够不够得着？

## 要回答的三个问题

Q1 交易实际跑到的**最大浮盈**（MFE）折成 R 是多少？分布如何？
   如果 p95 都在 0.3R，那 4R 止盈就是**装饰品** —— 永远不会触发，
   它的唯一作用是让"计划"看起来有 4 倍盈亏比。

Q2 计划里存的 `target_price` 离入场多远（规划 R 多少）？
   和 Q1 的实际 MFE 一对比，就知道"规划"与"可达"差多少。

Q3 现有 `target_cap`（弱背景收到结构线）覆盖了多少计划？
   如果它只覆盖一小部分，那条机制等于没启用。

## 为什么这三个数一起看

只看 "最好单笔 +1.04R" 不能下结论 —— 那可能是「失效平仓太早」造成的，
而不是「价格到不了 4R」。必须把「实际达到的最大浮盈」与「出场时拿到的
R」分开：前者说明**目标定得对不对**，后者说明**出场执行得好不好**。

用法：
    .venv/bin/python tools/diag_tp_reach.py
"""
from __future__ import annotations

import os
import sqlite3
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if not os.path.isdir(os.path.join(ROOT, "ai_trader")):
    ROOT = os.environ.get("BT_ROOT", "/home/cryptobot/ai-trader")
TD = os.path.join(ROOT, "data", "market_trade.db")
PD = os.path.join(ROOT, "data", "market_pending.db")


def pct(vals, p):
    if not vals:
        return None
    v = sorted(vals)
    i = min(len(v) - 1, max(0, int(round(p / 100.0 * (len(v) - 1)))))
    return v[i]


def fmt(v, nd=3):
    return "-" if v is None else ("%.*f" % (nd, v))


def show_dist(name, vals, unit="R"):
    if not vals:
        print("  %-22s （无样本）" % name)
        return
    n = len(vals)
    print("  %-22s n=%-5d p05=%-8s p25=%-8s 中位=%-8s p75=%-8s p95=%-8s 最大=%-8s"
          % (name, n, fmt(pct(vals, 5)), fmt(pct(vals, 25)),
             fmt(pct(vals, 50)), fmt(pct(vals, 75)), fmt(pct(vals, 95)),
             fmt(max(vals))))
    for thr in (0.5, 1.0, 1.5, 2.0, 3.0, 4.0, 4.5):
        k = sum(1 for x in vals if x >= thr)
        print("      ≥ %.1f%s : %4d 笔（%.1f%%）" % (thr, unit, k, 100.0 * k / n))


def main():
    print("=" * 84)
    print("TP-1：止盈目标 4R 的可达性")
    print("=" * 84)

    # ---------- Q1：trades 的 MFE / MAE（真实资金）----------
    mfe_r, mae_r, exit_r = [], [], []
    if os.path.exists(TD):
        c = sqlite3.connect("file:%s?mode=ro" % TD, uri=True)
        c.row_factory = sqlite3.Row
        cols = {r[1] for r in c.execute("PRAGMA table_info(trades)")}
        if "mfe" in cols:
            rows = list(c.execute(
                "SELECT id, side, qty, entry_price, stop_price, target_price, "
                "mfe, mae, exit_price, pnl_net, open_reason, close_reason "
                "FROM trades WHERE paper=0 AND exit_ts > 0 "
                      "AND COALESCE(exit_price_known,1)=1"))
            print("\n【Q1】trades（paper=0）真实资金，%d 笔" % len(rows))
            for r in rows:
                d = dict(r)
                entry = float(d.get("entry_price") or 0)
                stop = float(d.get("stop_price") or 0)
                if entry <= 0 or stop <= 0:
                    continue
                risk = abs(entry - stop)
                if risk <= 0:
                    continue
                long_ = str(d.get("side")).lower() in ("long", "buy", "up")
                mfe = float(d.get("mfe") or 0)
                mae = float(d.get("mae") or 0)
                xp = float(d.get("exit_price") or 0)
                # mfe/mae 是**价格偏移**，正=有利
                mfe_r.append(mfe / risk)
                mae_r.append(mae / risk)
                if xp > 0:
                    dd = 1.0 if long_ else -1.0
                    exit_r.append((xp - entry) * dd / risk)
            print()
            show_dist("最大浮盈 MFE", mfe_r)
            print()
            show_dist("最大浮亏 MAE", mae_r)
            print()
            show_dist("出场实际 R", exit_r)
        else:
            print("\n【Q1】trades 表没有 mfe 列，跳过")
        c.close()

    # ---------- Q2：计划里的 target 规划 R ----------
    plan_r, tcap_cnt, total_plans = [], 0, 0
    arms = []
    if os.path.exists(PD):
        p = sqlite3.connect("file:%s?mode=ro" % PD, uri=True)
        p.row_factory = sqlite3.Row
        cols = {r[1] for r in p.execute("PRAGMA table_info(pending_theses)")}
        rows = list(p.execute(
            "SELECT thesis_id, direction, order_price, stop_price, "
            "target_price, filled_price, fill_bar_ts FROM pending_theses"))
        print("\n【Q2】pending_theses 计划（共 %d 条）" % len(rows))
        for r in rows:
            d = dict(r)
            entry = float(d.get("filled_price") or 0) or \
                float(d.get("order_price") or 0)
            stop = float(d.get("stop_price") or 0)
            tgt = float(d.get("target_price") or 0)
            if entry <= 0 or stop <= 0 or tgt <= 0:
                continue
            risk = abs(entry - stop)
            if risk <= 0:
                continue
            total_plans += 1
            plan_r.append(abs(tgt - entry) / risk)
        print()
        show_dist("规划止盈 R", plan_r)
        p.close()

    # ---------- Q3：行动 payload 里的 target_cap ----------
    print("\n【Q3】target_cap（弱背景收结构线）的启用情况")
    if os.path.exists(PD):
        p = sqlite3.connect("file:%s?mode=ro" % PD, uri=True)
        try:
            rows = list(p.execute(
                "SELECT payload FROM pending_thesis_actions "
                "WHERE kind='place_order'"))
            import json
            n_cap = n_has = 0
            caps = []
            for r in rows:
                try:
                    d = json.loads(r[0] or "{}")
                except Exception:
                    continue
                n_has += 1
                if d.get("target_cap"):
                    n_cap += 1
                    caps.append(float(d["target_cap"]))
            print("  place_order 动作 %d 条，其中带 target_cap 的 %d 条（%.0f%%）"
                  % (n_has, n_cap, (100.0 * n_cap / n_has) if n_has else 0))
            if n_cap == 0:
                print("  ★ 一条都没有 → 这条机制**在生产里从未生效**")
        except sqlite3.OperationalError as e:
            print("  查不到：%s" % e)
        p.close()

    # ---------- 结论 ----------
    print("\n" + "=" * 84)
    print("结论")
    print("=" * 84)
    if mfe_r:
        p95 = pct(mfe_r, 95)
        hit4 = sum(1 for x in mfe_r if x >= 4.27)
        print("  · 实际最大浮盈 p95 = %s R，能到 4.27R 的：%d/%d 笔"
              % (fmt(p95), hit4, len(mfe_r)))
        if hit4 == 0:
            print("    → **4.27R 止盈从未被触及**，它是一根永远摘不到的胡萝卜。")
            print("      这不是「出场太早」的问题（那样 MFE 会很高），")
            print("      而是「目标定在不存在的价格上」。")
        best = max(mfe_r)
        print("  · 最大浮盈最好的一笔 = %s R" % fmt(best))
        for thr in (0.5, 1.0, 1.5, 2.0):
            if p95 is not None and p95 >= thr:
                continue
            print("  · 若把目标定在 %.1fR：约 %.0f%% 的历史交易能触及"
                  % (thr, 100.0 * sum(1 for x in mfe_r if x >= thr) / len(mfe_r)))
    return 0


if __name__ == "__main__":
    sys.exit(main())

# -*- coding: utf-8 -*-
"""P0-a：回填 exit_price_known（历史占位行被默认值 1 污染）。

## 问题

`exit_price_known` 默认值给成 1，历史 82 行已平仓全部继承 1 ——
包括 #76（close_reason 明写「价未知，按入场价占位」、pnl_gross 是假 0）。
新列的意义正好被旧数据抹掉了。

## 判据（试跑后改过一次，必须记下来）

第一版用「类似 close_reason 文案」当判据 → **误判 3 行**：

    #40/#41/#42  「按交易所成交流水补记（1 笔，原按入场价占位）」

它们的文案里确实有「按入场价占位」，但那是「**原本**是占位、后来用
交易所流水补成了真实价」的意思。文案在讲历史，价格却是真的。
把它们标成占位，等于把已经修好的数据又打进冷宫。

所以主判据改成**形状**，文案只作旁证：

    占位记账的必然后果：exit_price == entry_price 且 pnl_gross == 0

为什么形状够硬：`_settle_close` 在价未知时就是把这一腿自己的入场价
填进 exit_price、盈亏算出来必然是 0。而真实成交价**恰好等于**入场价
到分位、同时毛盈亏**恰好为 0**，概率极低。

反向证据也支持：#40/#41/#42 被补记成真实价后，形状判据立刻为 False。

## 不进入生产判断

这两条只是**回填历史**的启发式。生产侧的可信度标记由
`_settle_close` 在记账那一刻直接写，那是权威来源 —— 这里不重复实现。
"""
import os
import sqlite3
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DB = os.path.join(ROOT, "data", "market_trade.db")

PHRASES = ("价未知", "按入场价占位", "未定价")


def classify(row):
    """返回 (是否占位, 依据)。形状为主，文案为旁证。"""
    reason = str(row["close_reason"] or "")
    text_hit = any(p in reason for p in PHRASES)
    shape_hit = (row["pnl_gross"] is not None
                 and abs(float(row["pnl_gross"])) < 1e-9
                 and abs(float(row["exit_price"]) - float(row["entry_price"])) < 1e-9)
    if shape_hit:
        return True, "形状(出场价=入场价 且 毛盈亏=0)"
    if text_hit:
        # 文案说占位、但价格形状是真的 → 已经被流水补记过，价格可信
        return False, "文案提占位但价格已是真实价（曾补记）"
    return False, ""


def main(apply=False):
    con = sqlite3.connect(DB)
    con.row_factory = sqlite3.Row
    try:
        cols = [r[1] for r in con.execute("PRAGMA table_info(trades)")]
        if "exit_price_known" not in cols:
            print("!! 缺少 exit_price_known 列，先升级代码并启动一次")
            return 2

        rows = con.execute(
            "SELECT id, exit_price, entry_price, pnl_gross, close_reason, "
            "exit_price_known FROM trades WHERE exit_price IS NOT NULL"
        ).fetchall()
        print("已平仓行数: %d" % len(rows))

        placeholders, notes = [], []
        for r in rows:
            hit, why = classify(r)
            if hit:
                placeholders.append((r["id"], r["exit_price_known"],
                                     str(r["close_reason"] or "")[:50]))
            elif why:
                notes.append((r["id"], why))

        print("\n判定为占位价: %d 行" % len(placeholders))
        for p in placeholders:
            print("  #%-4s 当前标记=%s | %s" % p)

        if notes:
            print("\n文案提占位但价格可信（保持 1，共 %d 行）:" % len(notes))
            for n in notes:
                print("  #%-4s %s" % n)

        bad = [p for p in placeholders if p[1] != 0]
        print("\n需要回填(当前仍为 1): %d 行" % len(bad))
        if not bad:
            print("无需回填")
            return 0
        if not apply:
            print("\n[试跑] 加 --apply 才真的写库")
            return 0

        ids = [p[0] for p in bad]
        con.executemany("UPDATE trades SET exit_price_known=0 WHERE id=?",
                        [(i,) for i in ids])
        con.commit()
        print("已回填 %d 行 -> exit_price_known=0" % len(ids))

        n0 = con.execute("SELECT COUNT(*) FROM trades "
                         "WHERE exit_price_known=0").fetchone()[0]
        n1 = con.execute("SELECT COUNT(*) FROM trades "
                         "WHERE exit_price_known=1").fetchone()[0]
        print("复核：known=0 共 %d 行 / known=1 共 %d 行" % (n0, n1))
        return 0
    finally:
        con.close()


if __name__ == "__main__":
    sys.exit(main(apply="--apply" in sys.argv))

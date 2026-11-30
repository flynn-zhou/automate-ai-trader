# -*- coding: utf-8 -*-
"""影子期观察工具：生产边界在**真实账户事实**上会拦什么。

## 为什么需要它

影子模式的全部价值是「上线前先看它会拦什么」。但如果影子期
因为拿不到当日基准（`daily_basis_unknown`）而恒放行，
观察期产出的数据就是**不可用**的 —— 而人不会知道。

所以要有一个能当场回答「它现在到底判成什么」的工具：
  · 用真实权益 + 真实当日基准；
  · 三档场景（正常 / 差一点 / 越线）各判一次；
  · 明确区分「放行（ok）」与「放行（影子模式：仅记录）」——
    后者意味着**强制模式上线后这里会被拦**。

## 用法（生产）

    cd /home/cryptobot/ai-trader
    PYTHONPATH=/home/cryptobot/ai-trader .venv/bin/python tools/diag_boundary_shadow.py

只读，不下单，不建/删 KILL。
"""
from __future__ import annotations

import os
import sqlite3
import sys


def _root() -> str:
    return os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _trade_db() -> str:
    """生产 trade 库路径。

    ★ 与 `main.py` 同源：`cfg.store.path.replace(".db","") + "_trade.db"`。
      踩过一次坑：想当然写成 `data/trade.db`，那个文件是 0 张表的空壳，
      于是「没有 guard_state 表」的错误结论差点让我以为
      当日基准根本没有持久化。**路径也要单源**。
    """
    sys.path.insert(0, _root())
    try:
        from ai_trader.config import AppCfg
        p = AppCfg().store.path.replace(".db", "") + "_trade.db"
        if not os.path.isabs(p):
            p = os.path.join(_root(), p)
        if os.path.exists(p):
            return p
    except Exception:
        pass
    return os.path.join(_root(), "data", "market_trade.db")


def _facts(db_path: str) -> dict:
    out = {"day_start_equity": 0.0, "equity": 0.0, "day": ""}
    if not os.path.exists(db_path):
        return out
    con = sqlite3.connect(db_path)
    try:
        try:
            row = con.execute(
                "SELECT day, day_start_equity FROM guard_state LIMIT 1"
            ).fetchone()
            if row:
                out["day"] = row[0] or ""
                out["day_start_equity"] = float(row[1] or 0.0)
        except sqlite3.Error as e:
            out["err"] = str(e)
        try:
            row = con.execute(
                "SELECT equity FROM equity ORDER BY ts DESC LIMIT 1").fetchone()
            if row:
                out["equity"] = float(row[0] or 0.0)
        except sqlite3.Error:
            pass
    finally:
        con.close()
    return out


def main() -> int:
    sys.path.insert(0, _root())
    from ai_trader.trading.boundary import (
        Boundary, BoundaryCfg, default_kill_path,
    )
    from ai_trader.trading.policy import (
        MAX_DAILY_LOSS_PCT, MAX_NOTIONAL_MULTIPLE,
    )

    db = _trade_db()
    f = _facts(db)
    print("trade 库     :", db)
    print("guard_state  : day=%s 当日基准=%.4fU" % (f["day"],
                                              f["day_start_equity"]))
    print("最新权益     : %.4fU" % f["equity"])
    if f.get("err"):
        print("!! 读 guard_state 失败:", f["err"])

    base = f["day_start_equity"]
    eq = f["equity"] or base
    cap_notional = MAX_NOTIONAL_MULTIPLE * (eq or 0.0)
    print("名义上限     : %.0f× × %.2fU = %.0fU" % (
        MAX_NOTIONAL_MULTIPLE, eq, cap_notional))

    b = Boundary(BoundaryCfg(
        kill_path=default_kill_path(_root()),
        max_notional_ratio=MAX_NOTIONAL_MULTIPLE,
        max_daily_loss_pct=MAX_DAILY_LOSS_PCT,
        shadow=True,
    ))
    print("边界         :", b.describe())
    print()

    print("== 当日亏损闸（按 %.0f%%，基准 %.2fU）==" % (
        MAX_DAILY_LOSS_PCT * 100, base))
    for tag, factor in (("正常（权益=基准）", 1.00),
                        ("亏到线下方 1%", 1.0 - MAX_DAILY_LOSS_PCT + 0.01),
                        ("越线 1%", 1.0 - MAX_DAILY_LOSS_PCT - 0.01)):
        v = b.check_increase(notional=0.0, equity=base * factor,
                             day_start_equity=base, label=tag)
        print("  %-16s 权益 %8.2fU -> %s" % (tag, base * factor, v.line()))

    print()
    print("== 名义金额闸（上限 %.0f×，权益 %.2fU）==" % (
        MAX_NOTIONAL_MULTIPLE, eq))
    for tag, ratio in (("未到线 40×", 40.0), ("到线 50×", 50.0),
                       ("越线 55×", 55.0),
                       ("越线 69×（11月那次）", 69.0)):
        v = b.check_increase(notional=ratio * eq, equity=eq,
                             day_start_equity=base, label=tag)
        print("  %-20s %.0fU -> %s" % (tag, ratio * eq, v.line()))

    print()
    print("★ 注意区分两种「放行」：")
    print("  · 放行（ok）              = 强制上线后也不会拦")
    print("  · 放行（影子模式：…）     = 强制上线后**会被拦**")
    print("  只有看到第二种，影子期才在产生信息。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

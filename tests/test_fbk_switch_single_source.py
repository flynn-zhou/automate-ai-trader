# -*- coding: utf-8 -*-
"""总开关必须只有一个判据（2026-12-03 生产静默事故）。

## 事故

生产日志每轮都写：

    计划源：区间反包延续**已启用**（品种=BTCUSDT，1R=0.50%，RR=2.0）

但同时 `tag='反包'` 在区间库里发生了 48 次、`AI_FBK_CONTINUE=1` 也设了，
**产出 0 条计划**，`pending_theses` 里一条 `区间突破失败·反包延续` 都没有。

根因：开关有两个判据，而且互相矛盾。

    main.py 打日志 →  enabled_from(os.environ)  → True  →「已启用」
    plans() 真闸门 →  模块常量 ENABLED = False  → 永远 return

更糟的是那条 `return [], stats` 连一个拒绝原因都不留，于是
「没启用」和「没信号」在日志里长得一模一样 —— 界面上只能看到「空转」。

## 这条测试钉什么

1. 环境变量打开时，`plans()` 真的能产出计划（不是只看 `enabled_from`）
2. 关掉时，`plans()` 必须**留下拒绝原因**，不许静默返回空 stats
3. `ENABLED` 常量仍然可以作为显式覆盖（测试/紧急开关），但不再是唯一判据
"""
from __future__ import annotations

import os
import sqlite3

import pytest

from ai_trader.trading import fbk_continue as F


def _mk_range_db(tmp_path):
    """造一个含一条「反包」的区间库。"""
    p = str(tmp_path / "range.db")
    con = sqlite3.connect(p)
    con.execute(
        "CREATE TABLE range_evolution ("
        " symbol TEXT, ts INTEGER, ts_h TEXT, tag TEXT, direction TEXT,"
        " v11_key REAL, family INTEGER, segment INTEGER)")
    con.execute(
        "INSERT INTO range_evolution VALUES (?,?,?,?,?,?,?,?)",
        ("BTCUSDT", 1796068800000, "2026-12-01 04:00", "反包", "DOWN",
         58243.2, 66, 1))
    con.commit()
    con.close()
    return p


def _mk_kbar_db(tmp_path):
    p = str(tmp_path / "kbar.db")
    con = sqlite3.connect(p)
    con.execute(
        "CREATE TABLE kbar_evolution (symbol TEXT, interval_ms INTEGER,"
        " ts INTEGER, o REAL, h REAL, l REAL, c REAL, v REAL)")
    # 给几个 15m 收盘价，覆盖 (ts, ts+1h]
    for k in range(0, 12):
        con.execute(
            "INSERT INTO kbar_evolution VALUES (?,?,?,?,?,?,?,?)",
            ("BTCUSDT", 900_000, 1796068800000 + k * 900_000,
             58000.0, 58100.0, 57900.0, 58000.0 + k * 10.0, 1.0))
    con.commit()
    con.close()
    return p


def test_环境变量打开时真的产出计划(tmp_path, monkeypatch):
    """★ 事故主体：日志说已启用，就必须真的跑。"""
    monkeypatch.setattr(F, "OFFLINE", False)   # S1 下线总闸，本测开关链
    monkeypatch.setattr(F, "ENABLED", False)
    monkeypatch.setenv("AI_FBK_CONTINUE", "1")
    src = F.FbkSource(kbar_db=_mk_kbar_db(tmp_path),
                      range_db=_mk_range_db(tmp_path), symbol="BTCUSDT")
    plans, stats = src.plans(cur15=1796068800000 + 3600_000)
    assert plans, ("环境变量 =1 时 plans() 必须产出计划；"
                   "返回空说明判据又分裂成两份了。stats=%r" % (stats,))
    assert stats.get("反包tag:ok") == 1


def test_关闭时必须留下拒绝原因(tmp_path, monkeypatch):
    """不许静默：没启用也要让日志能看见。"""
    monkeypatch.setattr(F, "OFFLINE", False)
    monkeypatch.setattr(F, "ENABLED", False)
    monkeypatch.delenv("AI_FBK_CONTINUE", raising=False)
    src = F.FbkSource(kbar_db=_mk_kbar_db(tmp_path),
                      range_db=_mk_range_db(tmp_path), symbol="BTCUSDT")
    plans, stats = src.plans(cur15=1796068800000 + 3600_000)
    assert plans == []
    assert stats.get("反包tag:未启用") == 1, (
        "关闭时 stats 为空 → 「没启用」与「没信号」不可区分（原事故）")


def test_ENABLED_仍可显式覆盖(monkeypatch):
    """测试/紧急开关的逃生门必须保留（下线开关关闭时）。"""
    monkeypatch.setattr(F, "OFFLINE", False)
    monkeypatch.setattr(F, "ENABLED", True)
    monkeypatch.delenv("AI_FBK_CONTINUE", raising=False)
    assert F.is_enabled() is True


def test_OFFLINE下线优先于一切开关(monkeypatch):
    """★ 2026-12-17 S1：下线是总闸 —— ENABLED=True + env=1 也必须 False。"""
    monkeypatch.setattr(F, "OFFLINE", True)
    monkeypatch.setattr(F, "ENABLED", True)
    monkeypatch.setenv("AI_FBK_CONTINUE", "1")
    assert F.is_enabled() is False
    assert F.enabled_from({"AI_FBK_CONTINUE": "1"}) is False
    assert F.OFFLINE_REASON and "S1" in F.OFFLINE_REASON


def test_判据与_main_一致():
    """`main.py` 报「已启用」用的函数，必须就是闸门用的那个。"""
    import inspect
    src = inspect.getsource(F.FbkSource.plans)
    assert "is_enabled()" in src, (
        "`plans()` 不再用 `is_enabled()` → 又会出现「日志说跑、代码没跑」")
    assert "enabled_from(os.environ" in inspect.getsource(F.is_enabled)

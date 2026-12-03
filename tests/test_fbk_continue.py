# -*- coding: utf-8 -*-
"""区间「突破失败·反包」延续 —— 基准测试。

查的不是「跑得通」，是**判据**：
  1. 时钟：tag 用 `cur15 − 1h` 那一行（1h 收盘才定稿），不是 `cur15`
  2. 方向：顺着 `range_evolution.direction`（不是反转它）
  3. 1R = 入场价 × 0.5%，止盈 = 2R，止损在相反侧
  4. 市价进场用 STOP 单挂在现价外一个 tick（不能挂在现价内侧）
  5. claim_ts 必须等于 cur15，否则引擎第一关静默丢弃
  6. 拿不到收盘价就不出计划（绝不拿别的价顶数）
  7. 白名单品种才出计划
"""
import os
import sqlite3
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from ai_trader.trading import fbk_continue as F   # noqa: E402
from ai_trader.trading import thesis as T         # noqa: E402

M15 = 900_000
H1 = 3_600_000
CUR = 1_700_000_100_000          # 任意 15m ts
RANGE_TS = CUR - H1              # 刚收盘的那根 1h


def _mkdb(tmp_path, tag="反包", direction="UP", close=100.0,
          bar_ts=CUR, sym="BTCUSDT"):
    """建两个只读库。★ 幂等：同一测试里会被调用多次（要复用同一 path）。"""
    kbar = str(tmp_path / "kbar.db")
    c = sqlite3.connect(kbar)
    c.execute("CREATE TABLE IF NOT EXISTS kbar_evolution (symbol TEXT,"
              " interval_ms INTEGER, ts INTEGER, o REAL, h REAL, l REAL,"
              " c REAL, vol REAL)")
    c.execute("DELETE FROM kbar_evolution")
    if close:
        c.execute("INSERT INTO kbar_evolution VALUES (?,?,?,?,?,?,?,?)",
                  (sym, M15, bar_ts, close, close, close, close, 1.0))
    c.commit()
    c.close()
    rng = str(tmp_path / "range.db")
    c = sqlite3.connect(rng)
    c.execute("CREATE TABLE IF NOT EXISTS range_evolution (symbol TEXT,"
              " ts INTEGER, tag TEXT, direction TEXT)")
    c.execute("DELETE FROM range_evolution")
    c.execute("INSERT INTO range_evolution VALUES (?,?,?,?)",
              (sym, RANGE_TS, tag, direction))
    c.commit()
    c.close()
    return kbar, rng


@pytest.fixture(autouse=True)
def _on(monkeypatch):
    monkeypatch.setattr(F, "ENABLED", True)
    monkeypatch.setattr(F, "ALLOWED_SYMBOLS", ("BTCUSDT",))


def _src(tmp_path, **kw):
    kbar, rng = _mkdb(tmp_path, **kw)
    return F.FbkSource(kbar_db=kbar, range_db=rng,
                       symbol=kw.get("sym", "BTCUSDT"))


def test_关闭时一条都不出(tmp_path, monkeypatch):
    """关闭时不出计划，但**必须留下拒绝原因**。

    ★ 2026-12-03：这里原来断言 `stats == {}`。那个断言本身没错，
      但它把一个真实事故变成了「测试保护的正确行为」：
      生产上 `AI_FBK_CONTINUE=1` 而 `ENABLED` 常量是 False，
      `plans()` 静默返回空 stats —— 于是日志里
      「没启用」和「没信号」长得一模一样，48 次反包 tag 零产出、
      界面上只显示「空转」，两天没人发现。
      现在契约改成：**关掉也要说清楚是关掉的**。见
      `tests/test_fbk_switch_single_source.py`。
    """
    monkeypatch.setattr(F, "ENABLED", False)
    monkeypatch.delenv("AI_FBK_CONTINUE", raising=False)
    plans, stats = _src(tmp_path).plans(None, cur15=CUR)
    assert plans == []
    assert stats.get("反包tag:未启用") == 1


def test_时钟用前一小时那一行(tmp_path):
    """★ 最容易搞错的一处：写 cur15 就会查不到行（什么都没产出、不报错）。"""
    plans, _ = _src(tmp_path).plans(None, cur15=CUR)
    assert len(plans) == 1
    p = plans[0]
    assert p.evidence["range_ts"] == RANGE_TS
    assert p.bar_ts == CUR


@pytest.mark.parametrize("direction,expect", [("UP", T.UP), ("DOWN", T.DOWN)])
def test_顺着方向做而不是反转(tmp_path, direction, expect):
    plans, _ = _src(tmp_path, direction=direction).plans(None, cur15=CUR)
    assert plans[0].direction == expect


def test_不是反包就不出计划(tmp_path):
    for tag in ("突破", "反转", "", "forming"):
        plans, stats = _src(tmp_path, tag=tag).plans(None, cur15=CUR)
        assert plans == [], tag
        assert stats.get("反包tag:no_tag") == 1


def test_1R是入场价的0点5个百分点_止盈2R(tmp_path):
    plans, _ = _src(tmp_path).plans(None, cur15=CUR)
    p = plans[0]
    risk = p.order_price * F.RISK_FRAC
    # 做多：止损在下、止盈在上；STOP 单挂在现价**外**一个 tick
    assert p.order_price > 100.0
    assert p.stop_price == pytest.approx(p.order_price - risk)
    assert p.target_price == pytest.approx(p.order_price + 2 * risk)


def test_做空时止损止盈方向反过来(tmp_path):
    plans, _ = _src(tmp_path, direction="DOWN").plans(None, cur15=CUR)
    p = plans[0]
    risk = p.order_price * F.RISK_FRAC
    assert p.order_price < 100.0
    assert p.stop_price == pytest.approx(p.order_price + risk)
    assert p.target_price == pytest.approx(p.order_price - 2 * risk)
    p.validate()          # 价位关系必须自洽


def test_claim_ts必须等于cur15(tmp_path):
    """★ 引擎只收「决策时刻 == 当前这根」的计划；不对就静默丢弃。"""
    plans, _ = _src(tmp_path).plans(None, cur15=CUR)
    assert plans[0].effective_claim_ts == CUR
    assert plans[0].claim_on_entry is False
    assert plans[0].bar_space == "15m"


def test_没有那根K线就不出计划(tmp_path):
    """★ 绝不拿别的价格顶数（本项目的老毛病）。"""
    plans, stats = _src(tmp_path, bar_ts=CUR - M15).plans(None, cur15=CUR)
    assert plans == []
    assert stats.get("反包tag:no_bar") == 1


def test_白名单外的品种不出计划(tmp_path, monkeypatch):
    monkeypatch.setattr(F, "ALLOWED_SYMBOLS", ("ETHUSDT",))
    plans, stats = _src(tmp_path).plans(None, cur15=CUR)
    assert plans == []
    assert stats.get("反包tag:品种不在白名单") == 1


def test_同一根不重复产计划(tmp_path):
    s = _src(tmp_path)
    assert len(s.plans(None, cur15=CUR)[0]) == 1
    assert s.plans(None, cur15=CUR)[0] == []


def test_kind与engulf不撞名():
    """★ 两个「反包」语义不同（R 单位都不同），名字必须能分开。"""
    from ai_trader.trading import engulf as E
    assert F.KIND_FBK != getattr(E, "KIND_ENGULF", None)
    assert "区间" in F.KIND_FBK


def test_环境变量开关():
    assert F.enabled_from({"AI_FBK_CONTINUE": "1"}) is True
    assert F.enabled_from({"AI_FBK_CONTINUE": "on"}) is True
    assert F.enabled_from({}) is False
    assert F.enabled_from({"AI_FBK_CONTINUE": "0"}) is False
    assert F.allowed_from({"AI_FBK_SYMBOLS": "btcusdt, ethusdt"}) == \
        ("BTCUSDT", "ETHUSDT")
    assert F.allowed_from({}) == ("BTCUSDT",)

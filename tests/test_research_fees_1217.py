# -*- coding: utf-8 -*-
"""S2 守门：研究/回放统一加费口径 + 策略准入=净R>0（2026-12-17 用户裁决）。

钉住：
1. 费率常数唯一来源 = 生产 PendingParams（不在研究侧抄数字）；
2. 入场 LIMIT=maker / STOP·MARKET=taker+滑点；出场 止盈=maker / 其余=taker+滑点；
3. 费用换算成 R（÷ |入场−止损|），并真的进净 R —— 小 R 大成本会被显示成净负；
4. 准入规则：n≥30 且 净R 均值>0 且 95%CI 下界>0 → admit；CI 上界<0 → reject；
   其余 inconclusive（不准入，继续攒样本）；
5. tools/backtest.py 与 tools/replay_engine.py 不再各写一份费率；
6. tools/strategy_eval.py CLI 可跑通（JSON in → 裁决 + 退出码）。
"""
from __future__ import annotations

import io
import json
import os
import re
import sys
from contextlib import redirect_stdout

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from ai_trader.trading import pending_plan as P        # noqa: E402
from ai_trader.trading import research_fees as RF       # noqa: E402


def _trade(entry=100.0, exit_=100.8, risk=1.0, order_type="LIMIT",
           exit_is_tp=True, direction="up", **kw):
    row = {"entry_px": entry, "exit_px": exit_, "risk_pts": risk,
           "order_type": order_type, "exit_is_tp": exit_is_tp,
           "direction": direction}
    row.update(kw)
    return row


# ---------------------------------------------------------------- 1. 费率来源
def test_费率常数唯一来源是生产PendingParams():
    pr = P.PendingParams()
    r = RF.fee_rates()
    assert r["maker"] == pytest.approx(pr.fee_maker) == pytest.approx(0.0002)
    assert r["taker"] == pytest.approx(pr.fee_taker) == pytest.approx(0.0005)
    assert r["slip_pts"] == pytest.approx(pr.slippage_ticks * pr.tick_size)
    assert r["slip_pts"] == pytest.approx(1.0), "滑点 1 点（10 tick × 0.1）"


def test_生产改费率研究口径跟着变(monkeypatch):
    """★ 反证：若研究侧自己写死 0.0002/0.0005/1，这条会红。"""
    class _FakePP:
        fee_maker = 0.001
        fee_taker = 0.002
        tick_size = 0.5
        slippage_ticks = 4.0

    monkeypatch.setattr(P, "PendingParams", _FakePP)
    r = RF.fee_rates()
    assert r["maker"] == 0.001 and r["taker"] == 0.002
    assert r["slip_pts"] == 2.0


# ---------------------------------------------------------------- 2. 费率口径
def test_入场出场费率按订单类型与止盈区分():
    # LIMIT 入场 maker + TP 出场 maker
    assert RF.cost_r(100.0, 101.0, 1.0, "LIMIT", True) == pytest.approx(
        100 * 0.0002 + 101 * 0.0002)
    # STOP 入场 taker+滑点 + 非 TP 出场 taker+滑点
    assert RF.cost_r(100.0, 99.0, 1.0, "STOP", False) == pytest.approx(
        100 * 0.0005 + 1.0 + 99 * 0.0005 + 1.0)
    # LIMIT 入场 maker + 非 TP 出场 taker+滑点
    assert RF.cost_r(100.0, 99.0, 1.0, "LIMIT", False) == pytest.approx(
        100 * 0.0002 + 99 * 0.0005 + 1.0)
    # MARKET 入场与 STOP 同口径（吃单）
    assert RF.entry_is_taker("MARKET") and RF.entry_is_taker("STOP")
    assert RF.entry_is_taker("limit") is False


def test_成本换算成R_小止损大成本显示成净负():
    """★ 研究不能再只报毛 R：risk=20 点、毛 +0.1 的 STOP 单，净会是负数。"""
    row = _trade(entry=50000.0, exit_=50002.0, risk=20.0,
                 order_type="STOP", exit_is_tp=False)
    n = RF.normalize_trade(row)
    assert n["gross_r"] == pytest.approx(0.1, abs=1e-9)
    fee_expect = (50000 * 0.0005 + 1.0 + 50002 * 0.0005 + 1.0) / 20.0
    assert n["fee_r"] == pytest.approx(fee_expect, abs=1e-5)
    assert n["net_r"] == pytest.approx(0.1 - fee_expect, abs=1e-5)
    assert n["net_r"] < 0, "费用必须真的扣，净口径下这笔是负的"


def test_risk_le_0_拒绝编造R():
    with pytest.raises(ValueError):
        RF.cost_r(100.0, 101.0, 0.0, "LIMIT", True)
    with pytest.raises(ValueError):
        RF.normalize_trade({"entry_px": 100, "exit_px": 101, "risk_pts": 0})
    with pytest.raises(ValueError):
        RF.normalize_trade({"entry_px": 100, "exit_px": 101})


# ---------------------------------------------------------------- 3. 字段别名
def test_字段别名与毛利现算():
    # 别名 + stop 现算 risk（LIMIT 入场、TP 出场、做多）
    n = RF.normalize_trade({"fill_px": 100.0, "stop": 90.0, "px": 110.0,
                            "side": "long", "type": "LIMIT", "cat": "TP"})
    assert n["risk_pts"] == pytest.approx(10.0)
    assert n["gross_r"] == pytest.approx(1.0)
    assert n["fee_r"] == pytest.approx((100 * 0.0002 + 110 * 0.0002) / 10.0)
    assert n["net_r"] == pytest.approx(1.0 - n["fee_r"], abs=1e-6)
    # 给了 gross_r，缺 direction 也行；但缺进出价直接报错（不能不加费）
    n2 = RF.normalize_trade({"entry_px": 100.0, "exit_px": 99.0,
                             "risk_pts": 5.0, "gross_r": -0.2,
                             "order_type": "STOP", "exit_is_tp": False})
    assert n2["gross_r"] == pytest.approx(-0.2)
    assert n2["net_r"] == pytest.approx(-0.2 - n2["fee_r"], abs=1e-6)
    with pytest.raises(ValueError):
        RF.normalize_trade({"gross_r": 0.5, "order_type": "LIMIT"})
    # 方向为 down 时价格跌=gross 正
    n3 = RF.normalize_trade({"entry_px": 100.0, "exit_px": 99.0,
                             "risk_pts": 1.0, "direction": "down",
                             "exit_is_tp": True})
    assert n3["gross_r"] == pytest.approx(1.0)


# ---------------------------------------------------------------- 4. 准入规则
def test_准入判定三分法():
    v, _ = RF.verdict_of(0.5, 0.3, 0.7, n=29)
    assert v == "inconclusive", "样本 < MIN_N 一律不准入"
    v, _ = RF.verdict_of(0.1, 0.02, 0.18, n=30)
    assert v == "admit", "n≥30 且 均值>0 且 CI 下界>0 → 准入"
    v, _ = RF.verdict_of(0.1, 0.0, 0.2, n=30)
    assert v == "inconclusive", "CI 下界=0（跨 0）→ 不准入"
    v, _ = RF.verdict_of(-0.2, -0.35, -0.05, n=30)
    assert v == "reject", "CI 上界<0 → 显著负期望，否决"
    v, _ = RF.verdict_of(0.02, -0.05, 0.09, n=30)
    assert v == "inconclusive"
    v, _ = RF.verdict_of(0.0, 0.0, 0.0, n=0)
    assert v == "inconclusive"
    assert "n ≥ 30" in RF.ADMISSION_RULE and "净R" in RF.ADMISSION_RULE


def test_evaluate_正样本准入_负样本否决_并可按类型分组():
    good = [_trade(exit_=100.8) for _ in range(30)]        # 净约 +0.76R
    res = RF.evaluate(good)
    assert res["verdict"] == "admit", res["verdict_reason"]
    assert res["n"] == 30
    assert res["sum_fee"] > 0 and res["sum_net"] < res["sum_gross"]
    assert res["net_ci95"][0] > 0

    bad = [_trade(exit_=99.5) for _ in range(30)]         # 净约 −0.55R
    res_b = RF.evaluate(bad)
    assert res_b["verdict"] == "reject", res_b["verdict_reason"]
    assert res_b["net_ci95"][1] < 0

    # 分组：LIMIT 入场正期望（maker+TP），STOP 入场同一毛 R 但费用高 → 负
    mix = ([_trade(order_type="LIMIT", exit_is_tp=True) for _ in range(30)]
           + [_trade(order_type="STOP", exit_is_tp=False) for _ in range(30)])
    res_m = RF.evaluate(mix, group_by="order_type")
    assert res_m["groups"]["LIMIT"]["verdict"] == "admit"
    assert res_m["groups"]["STOP"]["verdict"] == "reject"
    assert res_m["groups"]["STOP"]["sum_fee"] > res_m["groups"]["LIMIT"]["sum_fee"]


# ---------------------------------------------------------------- 5. 工具接线
def _src(rel):
    with open(os.path.join(ROOT, rel), encoding="utf-8") as f:
        return f.read()


def test_回测与回放不再各写一份费率():
    bt = _src("tools/backtest.py")
    assert "research_fees" in bt and "_RF.cost_usd" in bt
    assert "TAKER = 0.0005" not in bt and "SLIP = 0.0002" not in bt, (
        "backtest.py 又自己写死了费率常数（第二个来源）")
    rp = _src("tools/replay_engine.py")
    assert "research_fees" in rp and "RF.fee_rates()" in rp
    assert "taker_fee = RF.fee_rates()" in rp
    assert not re.search(r"^\s*cfg\.trading\.taker_fee\s*=\s*0\.001\s*$", rp, re.M), (
        "replay_engine 还在用现货 0.001 旧口径")
    assert "RF.apply_slip" in rp, "回放没记 1 点滑点 → 与回测不是同一口径"


# ---------------------------------------------------------------- 6. CLI
def test_cli_输出裁决与退出码(tmp_path):
    from tools import strategy_eval as SE
    p = tmp_path / "trades.json"
    p.write_text(json.dumps({"trades": [_trade(exit_=100.8) for _ in range(30)]}),
                 encoding="utf-8")
    buf = io.StringIO()
    with redirect_stdout(buf):
        code = SE.main([str(p), "--json"])
    assert code == 0
    out = json.loads(buf.getvalue())
    assert out["verdict"] == "admit" and out["n"] == 30
    assert "trades" not in out, "--json 输出不带逐笔明细"

    # 文本模式 + 分组
    buf2 = io.StringIO()
    with redirect_stdout(buf2):
        code2 = SE.main([str(p), "--group-by", "order_type"])
    txt = buf2.getvalue()
    assert code2 == 0 and "准入裁决：admit" in txt and "分组 LIMIT" in txt

    # 样本不足 → inconclusive，退出码 1
    p2 = tmp_path / "few.json"
    p2.write_text(json.dumps([_trade(exit_=100.8) for _ in range(3)]),
                  encoding="utf-8")
    with redirect_stdout(io.StringIO()):
        assert SE.main([str(p2)]) == 1

    # 坏输入（缺价）→ 退出码 3
    p3 = tmp_path / "bad.json"
    p3.write_text(json.dumps([{"gross_r": 0.5}]), encoding="utf-8")
    err = io.StringIO()
    from contextlib import redirect_stderr
    with redirect_stdout(io.StringIO()), redirect_stderr(err):
        assert SE.main([str(p3)]) == 3
    assert "输入错误" in err.getvalue()

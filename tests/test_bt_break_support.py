# -*- coding: utf-8 -*-
"""回测工具的统计与切分纪律。这些是「结论可信度」的地基，必须钉住。

★ 本文件里最重要的两条：
   ① ``test_切分必须按时间不按插入顺序`` —— 上一轮 ``diag_edge_buckets`` 用了
      不存在的字段，``getattr(...,0)`` 静默取 0，把「按时间切」退化成了
      「按插入顺序切」，留出段根本不是留出段。这里先打乱插入顺序再切，
      切不出来才说明真的按时间。
   ② ``test_判语必须区分_CI跨0_和_样本不足`` —— 上一版把两者混成一句
      「跨 0 无法确认」，而留出段 CI 其实整个在 0 上方。**判语说错话比不报还危险。**
"""

import os
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "tools"))

import bt_break_support as BT          # noqa: E402


# ---------------------------------------------------------------- t 检验

def test_样本少于2笔时t为0表示未知():
    assert BT.tstat([]) == 0.0
    assert BT.tstat([1.0]) == 0.0


def test_零方差是确定而不是没证据():
    """★ 50 笔全是 +1.0R 是铁证，不许判成「不显著」。"""
    assert BT.tstat([1.0] * 50) == float("inf")
    assert BT.tstat([-1.0] * 50) == float("-inf")
    assert BT.tstat([0.0] * 50) == 0.0


def test_t值随样本量增大而增大():
    xs = [1.0, -0.5] * 10
    ys = [1.0, -0.5] * 40
    assert abs(BT.tstat(ys)) > abs(BT.tstat(xs))


def test_均值与总体同号时t同号():
    assert BT.tstat([0.5, 1.0, 0.2, 0.9]) > 0
    assert BT.tstat([-0.5, -1.0, -0.2, -0.9]) < 0


# ---------------------------------------------------------------- 置信区间

def test_置信区间必须夹住均值():
    xs = [1.0, -1.0, 2.0, 0.0, 3.0]
    lo, hi = BT.ci95(xs)
    assert lo < BT.mean(xs) < hi


def test_样本不足时置信区间是全开区间而不是给个假数():
    lo, hi = BT.ci95([1.0])
    assert lo == float("-inf") and hi == float("inf")


def test_零方差时置信区间退化成一点():
    lo, hi = BT.ci95([2.0] * 10)
    assert lo == hi == 2.0


# ---------------------------------------------------------------- 判语

def _s(n, gross, lo, hi):
    return {"n": n, "gross": gross, "gross_ci": [lo, hi]}


def test_判语_CI在0上方且样本够才是可确认():
    assert BT.verdict_of(_s(50, 0.5, 0.1, 0.9), 30).startswith("✅")


def test_判语_CI跨0就是无法确认():
    assert "跨 0" in BT.verdict_of(_s(50, 0.05, -0.1, 0.2), 30)


def test_判语_CI在0下方是负():
    assert BT.verdict_of(_s(50, -0.5, -0.9, -0.1), 30).startswith("❌")


def test_判语必须区分_CI跨0_和_样本不足():
    """★★ 留出段 CI[+0.33,+1.67] 但 n=18 时，不许说「跨 0」。"""
    v = BT.verdict_of(_s(18, 1.0, 0.33, 1.67), 30)
    assert "跨 0" not in v, "CI 明明在 0 上方，判语不许说跨 0：%s" % v
    assert "样本不足" in v
    assert not v.startswith("✅")


def test_判语_样本不足且CI在0下方也要说清楚():
    v = BT.verdict_of(_s(10, -1.0, -1.8, -0.2), 30)
    assert "样本不足" in v and "0 下方" in v


# ---------------------------------------------------------------- 时间切分

def test_切分必须按时间不按插入顺序():
    """★ 故意把插入顺序打乱，切分仍须在时间中点。"""
    rows = [{"ts": t, "r_gross": 0.0, "r_net": 0.0}
            for t in (300, 100, 500, 200, 400)]
    tr, te = BT.split_rows(rows, 0.6)
    assert [x["ts"] for x in tr] == [100, 200, 300]
    assert [x["ts"] for x in te] == [400, 500]
    assert max(x["ts"] for x in tr) < min(x["ts"] for x in te)


def test_空表切分不许崩():
    assert BT.split_rows([], 0.7) == ([], [])


def test_切分比例极端值也不许崩():
    tr, te = BT.split_rows([{"ts": 1, "r_gross": 0, "r_net": 0}], 0.0)
    assert tr == []


# ---------------------------------------------------------------- 费用

def test_手续费按R换算_风险越窄费越高():
    assert BT.fee_r(0.20) == pytest.approx(0.35)
    assert BT.fee_r(0.70) == pytest.approx(0.10)
    assert BT.fee_r(0.20) > BT.fee_r(0.70)


def test_手续费是往返的_0点07个点():
    assert BT.FEE_RATE == pytest.approx(0.0007)


# ---------------------------------------------------------------- 汇总

def _row(r, risk=0.6, why="target", ts=1):
    return {"ts": ts, "r_gross": r, "fee_r": BT.fee_r(risk),
            "r_net": r - BT.fee_r(risk), "risk_pct": risk, "why": why}


def test_汇总必须同时给出毛与净():
    s = BT.summarize([_row(1.0), _row(-1.0)])
    assert s["gross"] == pytest.approx(0.0)
    assert s["net"] < 0, "毛为 0 时净必须为负（扣了费）"
    assert s["n"] == 2


def test_汇总给出中位数与去掉最大一笔的结果():
    """★ n 小的时候一笔 8R 就能撑起均值，必须让人看见。"""
    s = BT.summarize([_row(8.0), _row(-1.0), _row(-1.0)])
    assert s["gross"] > 1.0
    assert s["median_r"] == pytest.approx(-1.0)
    assert s["trimmed_gross"] == pytest.approx(-1.0)
    assert s["max_r"] == pytest.approx(8.0)


def test_空表汇总不给假的0而是n为0():
    assert BT.summarize([]) == {"n": 0}

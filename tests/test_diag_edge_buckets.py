# -*- coding: utf-8 -*-
"""毛边际分桶诊断的测试。

★ 这个工具的产出会直接决定「要不要改生产」，所以它的统计口径
  必须有测试钉住 —— 一个算错的 se 会让噪声冒充结论。
"""

import math

import pytest

import sys
import os

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "tools"))

import diag_edge_buckets as D          # noqa: E402


def _row(gross, ts=0, kind="上涨三引线假突破限价单", r_pct=0.4, rr=2.0,
         stop_from="vol5", struct=None, vol=40.0, h1=300.0):
    return {
        "gross_r": gross, "fee_r": 0.25, "net_r": gross - 0.25, "why": "x",
        "f": {"kind_base": D.base_kind(kind),
              "dir": D.direction_of(kind, "up"),
              "r_pct": r_pct, "rr": rr, "stop_from": stop_from,
              "struct_ratio": struct, "vol_compress": vol / h1,
              "hour": (ts // 3600_000) % 24, "ts": ts},
    }


# ---------------------------------------------------------------- 统计

def test_mean_se_是样本标准误不是总体():
    xs = [1.0, 2.0, 3.0, 4.0, 5.0]
    m, se = D.mean_se(xs)
    assert m == pytest.approx(3.0)
    # 样本方差 2.5 → se = sqrt(2.5/5) = 0.7071（总体方差 2.0 → 0.6325）
    assert se == pytest.approx(math.sqrt(2.5 / 5.0))


def test_单样本的_se_必须是无穷_不许当成很确定():
    """★ n=1 时 se 若返回 0，t 值会变成 inf，一个样本就能「显著」。

    这是最容易把噪声做成结论的路径，必须硬拦。
    """
    m, se = D.mean_se([3.0])
    assert m == 3.0
    assert se == float("inf")
    assert D.tstat([3.0]) == 0.0


def test_空样本不许崩():
    assert D.mean_se([]) == (0.0, float("inf"))
    assert D.tstat([]) == 0.0


def test_t值方向正确():
    # 零方差 = 完全确定 → 必须给 ±inf，不许给 0（把铁证当成没证据）
    assert D.tstat([1.0, 1.0, 1.0, 1.0]) == float("inf")
    assert D.tstat([-1.0, -1.0, -1.0, -1.0]) == float("-inf")
    assert D.tstat([1.0, 3.0]) > 0
    # 均值 0 → t 0
    assert D.tstat([-1.0, 1.0]) == 0.0


# ---------------------------------------------------------------- 特征

def test_基准形态必须归一_否则同一形态被拆成两个方向两个桶():
    up = "上涨三引线假突破限价单"
    dn = "下跌三引线假突破限价单"
    assert D.base_kind(up) == D.base_kind(dn) == "三引线假突破"


def test_方向从_kind_前缀取_不信任外部字段():
    """★ kind 带了方向就不该再看 plan.direction ——
    两者不一致时那是真 bug，应该表现为「两个方向桶都不对劲」，
    而不是被静默归并成一个方向。
    """
    assert D.direction_of("上涨三引线假突破限价单", "down") == "up"
    assert D.direction_of("下跌三引线假突破限价单", "up") == "down"
    # 没有方向前缀时退回外部字段
    assert D.direction_of("某个新形态", "DOWN") == "down"


@pytest.mark.parametrize("r_pct,want", [
    (0.1, "R%<0.20(极窄)"),
    (0.20, "0.20≤R%<0.30"),
    (0.29, "0.20≤R%<0.30"),
    (0.45, "0.45≤R%<0.70"),
    (0.9, "R%≥0.70(宽)"),
])
def test_R_分位桶边界(r_pct, want):
    f = {"r_pct": r_pct}
    assert D.bucket_of(f, "r_pct") == want


def test_无结构位时单独一桶而不是塞进最小桶():
    """★ 结构位缺失（纯波动定价）是有意义的独立情形，
    塞进「结构位更近」会把两种不同的定价口径混成一桶。
    """
    f = {"struct_ratio": None}
    assert D.bucket_of(f, "struct_ratio") == "无结构位(纯波动)"


def test_波动压缩桶():
    assert D.bucket_of({"vol_compress": 0.05}, "vol_compress") == \
        "极压缩(<0.08)"
    assert D.bucket_of({"vol_compress": 0.3}, "vol_compress") == "扩张(≥0.25)"
    assert D.bucket_of({"vol_compress": None}, "vol_compress") == "无1h振幅"


def test_所有维度都必须能返回桶名():
    """漏一维会静默生产空表 —— 空表看起来像「没有样本」。"""
    f = {"kind_base": "三引线假突破", "dir": "up", "r_pct": 0.4, "rr": 2.0,
         "stop_from": "vol5", "struct_ratio": 1.0, "vol_compress": 0.13,
         "hour": 10}
    for dim in D.DIMS:
        assert D.bucket_of(f, dim), "维度 %s 返回空桶名" % dim


# ---------------------------------------------------------------- 切分

def test_按时间切分且不许重叠不许丢样本():
    rows = [_row(0.1, ts=i * 1000) for i in range(10)]
    tr, te = D.split_by_time(rows, 0.3)
    assert len(tr) + len(te) == 10
    assert max(r["f"]["ts"] for r in tr) < min(r["f"]["ts"] for r in te)


def test_切分必须先排序_输入乱序也要切对():
    rows = [_row(0.1, ts=t) for t in (500, 100, 900, 300, 700)]
    tr, te = D.split_by_time(rows, 0.4)
    assert [r["f"]["ts"] for r in tr] == [100, 300, 500]
    assert [r["f"]["ts"] for r in te] == [700, 900]


def test_极少样本时不许切出空的选参段():
    rows = [_row(0.1, ts=1)]
    tr, te = D.split_by_time(rows, 0.3)
    assert len(tr) == 1 and len(te) == 0


# ---------------------------------------------------------------- 选参与验证

def test_小样本桶不许被选为候选():
    """★ 这是本工具最重要的一条：n 不够的桶哪怕毛期望很高也不许选。"""
    rows = [_row(1.0, ts=0, stop_from="structure") for _ in range(5)]
    rows += [_row(-0.1, ts=0, stop_from="vol5") for _ in range(40)]
    cands = D.select_candidates(rows, min_n=25, min_t=1.5)
    assert all(c["n"] >= 25 for c in cands), cands
    assert not any(c["bucket"] == "structure" for c in cands)


def test_毛为负的桶不许被选():
    rows = [_row(-0.5) for _ in range(50)]
    assert D.select_candidates(rows, min_n=25, min_t=1.5) == []


def test_毛为正但波动大的桶不许被选():
    """均值 +0.4，但一半 +3.0 一半 -2.2 → se≈0.37，t≈1.08 < 1.5，不许选。

    ★ 第一版我用 +2.0/-1.2 写这条，算出 t=1.75 其实**过了**门槛，
      是我把「看起来波动大」当成了「t 小」。测试数据要按 t 反推，
      不能凭感觉 —— 否则红的是测试不是代码。
    """
    rows = [_row(3.0) for _ in range(25)] + [_row(-2.2) for _ in range(25)]
    m, se = D.mean_se([3.0] * 25 + [-2.2] * 25)
    assert m == pytest.approx(0.4)
    assert m / se < 1.5, "夹具没造出低 t，t=%.2f" % (m / se)
    cands = D.select_candidates(rows, min_n=25, min_t=1.5)
    assert not any(c["dim"] == "kind_base" for c in cands), cands


def test_选参段真的为正才被选_并且留出段能验证出来():
    # 选参段：稳定 +0.3
    train = [_row(0.3, ts=i * 1000) for i in range(60)]
    cand = {"dim": "kind_base", "bucket": "三引线假突破"}
    v = D.verify(train, cand, min_n=15)
    assert v["n"] == 60
    assert v["gross"] == pytest.approx(0.3, abs=1e-6)
    assert "毛 CI 下界 > 0" in v["verdict"]


def test_留出段翻负必须判负而不是含糊():
    test = [_row(-0.4, ts=i * 1000) for i in range(40)]
    cand = {"dim": "kind_base", "bucket": "三引线假突破"}
    v = D.verify(test, cand, min_n=15)
    assert "显著为负" in v["verdict"]


def test_留出段跨零必须说无法确认():
    test = [_row(0.5) for _ in range(20)] + [_row(-0.5) for _ in range(20)]
    cand = {"dim": "kind_base", "bucket": "三引线假突破"}
    v = D.verify(test, cand, min_n=15)
    assert "跨 0" in v["verdict"]


def test_留出段无样本必须明说而不是当成通过():
    cand = {"dim": "stop_from", "bucket": "structure"}
    v = D.verify([_row(0.1)], cand, min_n=15)
    assert v["n"] == 0
    assert v["verdict"] == "留出段无样本"


def test_分桶表的_n_与合计必须自洽():
    rows = ([_row(0.5, kind="上涨三引线假突破限价单") for _ in range(10)]
            + [_row(-0.5, kind="下跌三引线假突破限价单") for _ in range(10)])
    t = D.table(rows, "kind_dir", min_n=20)
    assert sum(r["n"] for r in t) == 20
    assert sum(r["gross_total"] for r in t) == pytest.approx(0.0, abs=1e-9)


def test_毛费净三者关系不被破坏():
    rows = [_row(0.2) for _ in range(10)]
    t = D.table(rows, "kind_base", min_n=5)
    for r in t:
        assert r["net"] == pytest.approx(r["gross"] - r["fee"], abs=1e-9)

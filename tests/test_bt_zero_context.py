# -*- coding: utf-8 -*-
"""`tools/bt_zero_context.py` 的门禁：背景条件 A/B 的筛选必须可信。

这个工具回答的是「加了背景闸之后样本还剩多少、期望怎么变」，
所以最要紧的不是它跑得通，而是**筛选永远只许收缩、不许放宽**：

· 距离用绝对值 —— 「远离」不分上下侧；
· 算不出距离时设了阈值就排除 —— 「不知道」不许当成「满足」；
· 加闸后的计划集必须是基线的**子集** —— 闸门不可能凭空造出计划。
"""
from __future__ import annotations

import os
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "tools"))

import bt_zero_context as C     # noqa: E402


# ---------------------------------------------------------------- 距离

def test_距离不分上下侧():
    """「远离」是距离，不是方向 —— 上方远离和下方远离等距。"""
    below = C.distance_pct(100.0, 98.0)
    above = C.distance_pct(100.0, 102.0)
    assert below == pytest.approx(2.0)
    assert above == pytest.approx(2.0)
    assert below == pytest.approx(above)


def test_距离按收盘价归一化():
    assert C.distance_pct(200.0, 198.0) == pytest.approx(1.0)


def test_缺任一端返回None():
    assert C.distance_pct(None, 98.0) is None
    assert C.distance_pct(100.0, None) is None
    assert C.distance_pct(0.0, 98.0) is None


# ---------------------------------------------------------------- 阈值筛选

def _rows():
    return [
        dict(name="近", dist_pct=0.2),
        dict(name="中", dist_pct=0.8),
        dict(name="远", dist_pct=1.5),
        dict(name="很远", dist_pct=3.0),
        dict(name="算不出", dist_pct=None),
    ]


def test_阈值0等于不过滤():
    rows = _rows()
    assert len(C.filter_by_distance(rows, 0)) == len(rows)
    assert len(C.filter_by_distance(rows, -1)) == len(rows)


def test_算不出距离在设阈值时必须被排除():
    """「不知道」不许当成「满足」——与 guard 取不到线就拒同一原则。"""
    out = C.filter_by_distance(_rows(), 0.5)
    assert all(r["dist_pct"] is not None for r in out)
    assert "算不出" not in [r["name"] for r in out]


def test_阈值越高集合越小且单调():
    rows = _rows()
    sizes = [len(C.filter_by_distance(rows, t)) for t in (0.5, 1.0, 2.0, 5.0)]
    assert sizes == sorted(sizes, reverse=True)
    assert sizes[-1] == 0


def test_阈值含等号():
    rows = [dict(dist_pct=1.0)]
    assert len(C.filter_by_distance(rows, 1.0)) == 1


# ---------------------------------------------------------------- 集合关系

def test_子集判断():
    assert C.subset_of([1, 2], [1, 2, 3]) is True
    assert C.subset_of([1, 4], [1, 2, 3]) is False
    assert C.subset_of([], [1]) is True


def test_子集判断用key元组():
    """计划去重键必须用元组比较，不能只比时间戳（同刻可有多形态多方向）。"""
    a = [(1, "UP", 100, 1.0), (1, "DOWN", 100, 1.0)]
    b = [(1, "UP", 100, 1.0)]
    assert C.subset_of(b, a) is True
    assert C.subset_of(a, b) is False


# ---------------------------------------------------------------- ② 的「多次」

class _W(object):
    """最小窗口桩：只需要 start_ms / direction。"""

    def __init__(self, start_ms, direction):
        self.start_ms, self.direction = start_ms, direction


H = 3_600_000


def _win_starts(n, direction="down", step=2 * H, base=0):
    return [_W(base + i * step, direction) for i in range(n)]


def test_连续次数按同向累加():
    wins = _win_starts(3, "down")
    assert C.streak_of(wins, "down", 3 * 2 * H + 1) == 3


def test_遇反向立刻断掉():
    """用户说的是「**顺向**连续突破」。中间插一次反向，连续性就断了。"""
    wins = [_W(0, "down"), _W(2 * H, "up"), _W(4 * H, "down"), _W(6 * H, "down")]
    n = C.streak_of(wins, "down", 7 * H)
    assert n == 2, "只该数最近两条 down，不能把 up 之前那条也数进来"


def test_反向窗口之后的一条也不数():
    wins = [_W(0, "down"), _W(2 * H, "up")]
    assert C.streak_of(wins, "down", 3 * H) == 0


def test_未来的窗口不计():
    wins = _win_starts(3, "down")
    assert C.streak_of(wins, "down", 0) == 0
    # 同一根（start == decision）也不算「之前」
    assert C.streak_of(wins, "down", 0) == 0


def test_回看窗口截断():
    """太久之前的突破不属于「这一次情绪趋势」。"""
    wins = _win_starts(3, "down", step=48 * H)      # 0 / 48h / 96h
    # 决策在 200h：最近的窗口也是 104h 前，超出 72h 回看 → 一条都不算
    assert C.streak_of(wins, "down", 200 * H, lookback_ms=72 * H) == 0
    # 决策在 97h：96h 和 48h 两条都在 72h 内，0h 那条被截断
    assert C.streak_of(wins, "down", 97 * H, lookback_ms=72 * H) == 2
    # 不限回看 → 3 条
    assert C.streak_of(wins, "down", 97 * H, lookback_ms=0) == 3


def test_没有窗口就是0():
    assert C.streak_of([], "down", 100 * H) == 0


def test_分层折档():
    assert C.stratum_of(0) == "0"
    assert C.stratum_of(2) == "2"
    assert C.stratum_of(3) == "3+"
    assert C.stratum_of(9) == "3+"


# ---------------------------------------------------------------- 复用而非重写

def test_结算与统计必须复用bt_zero_decomp():
    """ZERO-5 不许自带一套结算/统计 —— 同一判定两个来源正是要消掉的东西。"""
    assert C.ZD.settle_production is not None
    assert C.ZD.core_stats is not None
    # 工具里不该出现自己的 settle/metric 定义
    src = open(C.__file__, encoding="utf-8").read()
    assert "def settle_production" not in src
    assert "def core_stats" not in src

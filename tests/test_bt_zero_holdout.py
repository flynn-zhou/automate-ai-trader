# -*- coding: utf-8 -*-
"""留出期验证工具的纯函数用例（不碰数据库）。

★ 这个工具最容易静默错的地方是**判据选错**，不是算错：
  第一版用「净边 CI > 0」当选中判据 → 没有任何格子被选中 → 输出
  「无法判定（没有任何格子被选中）」。看上去像"样本不足"，
  实际是判据把「有没有方向信息」和「付不付得起费」混成了一件事。
  ZERO-3 挑格用的是**毛边**，所以选参判据必须也是毛边。
"""
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
                + "/tools")
import bt_zero_holdout as H                          # noqa: E402


def _st(n, gross, net, sd=0.3):
    se = sd / (n ** 0.5) if n else 0.0
    return dict(n=n, gross_per=gross, net_per=net, fee_per=gross - net,
                sd=sd, se=se, lo=net - 1.96 * se, hi=net + 1.96 * se)


# ---------------------------------------------------------------- 切分

def test_split_by_time_is_by_time_not_count():
    rs = [dict(ts=t, base="X", dir="up") for t in (100, 200, 300, 400, 500)]
    a, b = H.split_by_time(rs, 0.30)
    # lo=100 hi=500 span=400 → cut = 100 + 280 = 380 → a 是 ts<380
    assert [r["ts"] for r in a] == [100, 200, 300]
    assert [r["ts"] for r in b] == [400, 500]


def test_split_requires_two_rows():
    assert H.split_by_time([dict(ts=1)], 0.3) == ([], [])


def test_split_ignores_zero_ts():
    rs = [dict(ts=0), dict(ts=100), dict(ts=200)]
    a, b = H.split_by_time(rs, 0.5)
    assert all(r["ts"] > 0 for r in a + b)


# ---------------------------------------------------------------- 分组

def test_group_cells_keys_by_base_and_dir():
    rs = [dict(ts=1, base="A", dir="up", gross_r=0.1, fee_r=0.05, net_r=0.05),
          dict(ts=2, base="A", dir="down", gross_r=-0.1, fee_r=0.05, net_r=-0.15)]
    g = H.group_cells(rs)
    assert set(g) == {"A|up", "A|down"}


def test_family_uses_substring_not_startswith():
    """★ 生产实测踩过：base 是完整 kind，以「下跌」开头。

    startswith("EMA") 恒为假 → 族级统计静默变成 n=0，
    表里两行全「—」，看起来像"没有样本"，实际是过滤器写错。
    """
    rs = [dict(ts=1, base="下跌中继EMA多次拒绝上引线突破限价单", dir="down",
               gross_r=0.2, fee_r=0.06, net_r=0.14),
          dict(ts=2, base="下跌逆向倒V反包突破限价单", dir="up",
               gross_r=0.1, fee_r=0.06, net_r=0.04),
          dict(ts=3, base="下跌三引线假突破限价单", dir="up",
               gross_r=-0.3, fee_r=0.05, net_r=-0.35)]
    fam = H.family_stats(rs)
    assert fam["n"] == 2, "族过滤器没匹配上（startswith 的坑）"


# ---------------------------------------------------------------- 判据

def test_select_uses_gross_not_net():
    """毛正但净负 → 仍应「选中」。这正是本工具的核心判据。"""
    seg = {"A|down": _st(100, gross=+0.15, net=-0.02, sd=0.3)}
    sel = H.select_cells(seg, min_n=30)
    assert sel["A|down"] == "选中", \
        "用净边当判据会把「有信息但付不起费」误判成「没边缘」"


def test_select_rejects_small_n():
    seg = {"A|down": _st(3, gross=+0.9, net=+0.8, sd=0.5)}
    assert H.select_cells(seg, min_n=30)["A|down"] == "样本不足"


def test_select_rejects_gross_ci_crossing_zero():
    seg = {"A|down": _st(50, gross=+0.01, net=-0.05, sd=0.6)}
    assert H.select_cells(seg, min_n=30)["A|down"] == "毛 CI 跨 0 或无正边"


def test_verify_three_states():
    sel = {"A|down": "选中", "B|up": "选中", "C|up": "样本不足"}
    hold = {"A|down": _st(60, gross=+0.10, net=+0.02, sd=0.3),
            "B|up": _st(60, gross=-0.10, net=-0.16, sd=0.3),
            "C|up": _st(2, gross=+0.5, net=0.4, sd=0.3)}
    res = H.verify_cells(sel, hold, min_n=30)
    assert res["A|down"] == "通过"
    assert res["B|up"] == "未通过"
    assert "C|up" not in res, "选参段没选中的格子不该进入留出段判定"


def test_verify_small_n_is_not_called_failed():
    """★ 「样本不足」不许写成「未通过」，也不许写成「通过」。"""
    sel = {"A|down": "选中"}
    res = H.verify_cells(sel, {"A|down": _st(5, gross=+0.9, net=0.8)}, 30)
    assert res["A|down"] == "样本不足"


def test_net_reality_flags(
):
    """毛边通过但净 CI 跨 0 → False，用来阻止「验证通过可以放行」。"""
    sel = {"A|down": "选中", "B|up": "选中"}
    hold = {"A|down": _st(72, gross=+0.083, net=+0.017, sd=0.35),
            "B|up": _st(60, gross=+0.20, net=+0.14, sd=0.2)}
    nr = H.net_reality(sel, hold)
    assert nr["A|down"] is False, "净 CI 跨 0 必须报 False"
    assert nr["B|up"] is True


# ---------------------------------------------------------------- 总判定

def test_verdict_all_pass():
    assert "通过" in H.verdict_of({"a": "通过", "b": "通过"})


def test_verdict_any_fail_is_fail():
    v = H.verdict_of({"a": "通过", "b": "未通过"})
    assert v.startswith("未通过"), "只要有一格没过就不许说通过：%s" % v


def test_verdict_empty_is_undetermined_not_pass():
    v = H.verdict_of({})
    assert "无法判定" in v and "通过（" not in v


def test_verdict_only_insufficient_is_undetermined():
    assert "无法判定" in H.verdict_of({"a": "样本不足"})


# ---------------------------------------------------------------- 只读

def test_is_read_only():
    """留出期验证绝不许写库。

    ★ 用「它根本不碰 sqlite」来证明，比扫 INSERT 字符串可靠：
      所有读库都经由 bt_zero_decomp 的 `_ro()`（`mode=ro` URI），
      本工具自己没有 sqlite3 句柄，也就写不了库。
    """
    _tools = os.path.join(os.path.dirname(os.path.dirname(
        os.path.abspath(__file__))), "tools")
    src = open(os.path.join(_tools, "bt_zero_holdout.py"), encoding="utf-8").read()
    assert "import sqlite3" not in src, "工具不该自己持有 sqlite 句柄"
    assert "sqlite3.connect" not in src
    dec = open(os.path.join(_tools, "bt_zero_decomp.py"), encoding="utf-8").read()
    assert "mode=ro" in dec, "读库必须走 _ro 的只读 URI"

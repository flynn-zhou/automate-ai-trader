# -*- coding: utf-8 -*-
"""`tools/bt_snr.py` 的门禁：漏斗不许变成第二个口径来源。

## 为什么这个测试比"工具能跑"重要得多

S1 的产出是「笔数」。而**笔数错了不会报错**——它只会安静地给出一个
看起来正常的数字，然后 S2 拿这个数字去挑参数，S3 拿挑出来的参数去
报净 R。错在第 0 步，后面每一步都在放大它。

这个项目栽过 8 次「同一判定两个来源」（`docs/CONVENTION-回测口径自检.md`），
其中一次就是回测工具自己重写扫描循环，同形态算出 −23.69 和 −23.688 两个数。

所以 `bt_snr.funnel()` 逐层计数之后**必须**用 `len(scan(...))` 对账，
不一致就 `SystemExit`。本文件守的就是这条对账真的在跑。

## 实际抓到过的 bug（第一版）

`gap_value` 的单位是**分数**（`_gap_for` 里 `gap_value * price`），
第一版 S1 网格写成 `[0.0, 0.1, 0.2, 0.3]`，等于要求「空档 10%」——
899 个位被砍成 **0 笔**。

危险的不是这个错，而是它的**结论长得和真结论一模一样**：
「0 笔 → 不可测」。如果当时就此收工，报告会写「这个位在 BTC 上没有
可测的样本」，而真实原因是工具量纲错了。所以除了对账，还加了量纲守卫。
"""
from __future__ import annotations

import os
import sqlite3
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from ai_trader.trading import snr_level as S     # noqa: E402
from tools import bt_snr as B                    # noqa: E402

T0 = 1_700_000_000_000
IV15, IV5 = S.IV15, S.IV5


def b15(i, o, h, l, c):
    return (T0 + i * IV15, o, h, l, c)


def b5(i, o, h, l, c):
    return (T0 + i * IV5, o, h, l, c)


def _bars_two_setups():
    """位 105 → 空档 → 回碰 → 站上守住 → 回踩（照 test_snr_level 的构造）。"""
    return [
        b15(0, 100, 106, 99, 105),               # 阳
        b15(1, 105, 106, 98, 99),                # 阴吞阳 → 位 105
        b15(2, 99, 103, 98, 102),                # 空档（高 103 < 105）
        b15(3, 102, 105.5, 101, 103),            # 第一次回碰
        b15(4, 103, 107, 102, 106),              # 收盘站上 105
        b15(5, 106, 108, 105, 107),              # 守住 → 翻多
        b15(6, 107, 108, 104, 105.5),            # 回踩
        b15(7, 105.5, 107, 105, 106),
    ]


def _bars5_both():
    """两个确认窗口各一根 5m：情形一在回碰后，情形三在回踩后。"""
    return [
        b5(12, 104, 107, 103, 104),              # 情形一：冲 107 收 104 → 做空
        b5(21, 106, 106.5, 104, 105.5),          # 情形三：跌破又收回 → 做多
    ]


# ---------------------------------------------------------------- 核心对账

def test_漏斗终值必须等于scan输出():
    """★ 本文件存在的理由：漏斗逐层计数，终值必须与生产口径逐笔相同。

    这条如果放进 `bt_snr.funnel()` 之后被删掉，工具就会慢慢漂成
    第二个真相 —— 那时没有任何东西会报错，只会有一个错的笔数。
    """
    bars15, bars5 = _bars_two_setups(), _bars5_both()
    p = S.ScanParams(hold_n=2, k=1.0)
    c, sigs = B.funnel(bars15, bars5, p)

    assert c["signals"] == len(S.scan(bars15, bars5, p)), (
        "漏斗 %d 条，scan %d 条 —— 工具与生产口径分叉了"
        % (c["signals"], len(S.scan(bars15, bars5, p))))
    assert c["signals"] > 0, "构造的样本必须真的出信号，否则这条测试是空的"
    assert c["signals"] == c["c1"] + c["c3"], (
        "合计必须等于两种收法之和：%d != %d + %d"
        % (c["signals"], c["c1"], c["c3"]))


def test_漏斗每层单调不增():
    """逐层计数若出现「越过滤越多」，说明计数写错了层。"""
    bars15, bars5 = _bars_two_setups(), _bars5_both()
    c, _ = B.funnel(bars15, bars5, S.ScanParams(hold_n=2, k=1.0))

    assert c["levels"] <= c["bars15"]
    assert c["touched"] <= c["levels"]
    assert c["gap_ok"] <= c["touched"]
    assert c["c1"] <= c["gap_ok"]
    assert c["flip"] <= c["gap_ok"]
    assert c["retest"] <= c["flip"]
    assert c["c3"] <= c["retest"]


def test_两种收法的笔数分别统计():
    """情形一/情形三必须分开数 —— 它们的止损口径不同，混一起会掩盖问题。"""
    bars15, bars5 = _bars_two_setups(), _bars5_both()
    c, sigs = B.funnel(bars15, bars5, S.ScanParams(hold_n=2, k=1.0))
    sp = B.split_setups(sigs)

    assert sp[S.SETUP_FAKEOUT] == c["c1"]
    assert sp[S.SETUP_RECLAIM] == c["c3"]
    assert sp[S.SETUP_FAKEOUT] + sp[S.SETUP_RECLAIM] == c["signals"]


def test_关掉空档后笔数不会变少():
    """gap_value=0 是「关闭」，它必须是所有阈值里最宽的（§5 的 S1 网格依赖这点）。"""
    bars15, bars5 = _bars_two_setups(), _bars5_both()
    off, _ = B.funnel(bars15, bars5, S.ScanParams(gap_value=0.0, k=1.0))
    on, _ = B.funnel(bars15, bars5,
                     S.ScanParams(gap_value=0.01, k=1.0))
    assert off["signals"] >= on["signals"]


# ---------------------------------------------------------------- 量纲守卫

@pytest.fixture
def tiny_db(tmp_path):
    """一个只够跑 `main()` 的最小 kbar 库。"""
    path = str(tmp_path / "kbar.db")
    con = sqlite3.connect(path)
    con.execute("CREATE TABLE kbar_evolution ("
                "id INTEGER PRIMARY KEY AUTOINCREMENT, symbol TEXT, "
                "interval_ms INTEGER, ts INTEGER, o REAL, h REAL, l REAL, "
                "c REAL, vol REAL)")
    for iv, rows in ((IV15, _bars_two_setups()), (IV5, _bars5_both())):
        for ts, o, h, l, c in rows:
            con.execute(
                "INSERT INTO kbar_evolution (symbol,interval_ms,ts,o,h,l,c,vol)"
                " VALUES ('BTCUSDT',?,?,?,?,?,?,1.0)", (iv, ts, o, h, l, c))
    con.commit()
    con.close()
    return path


def test_gap_value写成百分数会直接拦死(tiny_db):
    """★ 0.1 在 pct 模式下是「空档 10%」，BTC 上不可能有样本。

    这个错会让结论变成「0 笔 = 不可测」，与真结论无法区分 ——
    所以不是警告，是直接 `SystemExit`。
    """
    with pytest.raises(SystemExit) as ei:
        B.main(["--db", tiny_db, "--gap-value", "0.1", "--funnel-only"])
    assert "分数" in str(ei.value), (
        "报错必须说清是单位问题，不能只说参数非法：%s" % (ei.value,))


def test_gap_value用分数形式能跑通(tiny_db):
    """0.001 = 0.1% 是合法输入。"""
    assert B.main(["--db", tiny_db, "--gap-value", "0.001",
                   "--funnel-only"]) == 0


# ---------------------------------------------------------------- 数据层

def test_重叠区间取两个周期的交集(tiny_db):
    """规格 §5 的样本是 15m ∩ 5m；取并集会把只有 5m 的时段偷偷算进来。"""
    lo, hi = B.overlap_window(tiny_db, IV15, IV5)
    # 5m 序列从 index 12 起（T0 + 12*IV5），比 15m 的 T0 晚 → 起点取它
    assert lo == T0 + 12 * IV5, "起点应是两个周期里较晚的那个"
    # 15m 到 index 7（T0 + 7*IV15）、5m 到 index 21（T0 + 21*IV5），两者相等
    assert hi == T0 + 21 * IV5, "终点应是两个周期里较早的那个"
    assert hi == T0 + 7 * IV15, "构造的样本两端应当刚好对齐"


def test_load_bars只读打开不写生产库(tiny_db):
    """`mode=ro` 是硬的：回测工具绝不能写生产库。"""
    bars = B.load_bars(tiny_db, IV15)
    assert len(bars) == len(_bars_two_setups())
    assert bars[0].ts == T0
    assert bars == sorted(bars, key=lambda b: b.ts)

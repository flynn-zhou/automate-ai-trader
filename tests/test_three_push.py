# -*- coding: utf-8 -*-
"""带量三推（three pushes）检测器（THREEPUSH-1，2026-12-02）。

用户口径（原话）：

> 「多次指的是按照区间突破算或者每次带量都创新高新低，反复来几次，
>   这个多次带量突破来源于价格行为学的**带量三推**，特别是**最后那一次**，
>   极有可能是**抢购高潮**或者**卖恐慌**。」

可检验的形式：
  · 一推 = 某根 K 创 N 小时新高/新低 **且**放量
  · 三推 = 连续三次同向的一推，**每一推都比上一推更极端**
  · 第三推 = 力竭（高潮），反转交易的唯一时点

★ 纪律：本文件测的是**纯函数**，它现在**没有接生产闸门**。
  先证明有信息，再谈上闸 —— 本仓库为「没量就上」吃过的亏够多了。
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import collections                                          # noqa: E402

from ai_trader.trading import three_push as TP              # noqa: E402

Bar = collections.namedtuple("Bar", "ts o h l c v")

M5 = 5 * 60 * 1000
T0 = 1796000000000


def mk(prices, vols=None, start=T0):
    """按 (h, l) 列表造 5m K。``prices`` 是 (high, low) 的序列。"""
    vols = vols or [100.0] * len(prices)
    return [Bar(start + i * M5, lo, hi, lo, hi, v)
            for i, ((hi, lo), v) in enumerate(zip(prices, vols))]


def flat(n, hi=100.0, lo=99.0, v=100.0):
    return [(hi, lo)] * n, [v] * n


def spike_down(n_pushes, *, lookback_pad=300, vol=800.0,
               drop=5.0, back=2.5):
    """造一个「向下三推」：每推都创新低 + 放量，**推之间有回撤**。

    ★ 回撤必须**退不回序列原点之外**（原点低点是 99）。第一版每推之间
      垫 `flat(3)` = 高 100 > 99，等于「价格完全收复了这段结构」，
      检测器正确地判成新序列 —— 测试却以为是检测器坏了。
    """
    prices, vols = flat(lookback_pad)
    low = 99.0
    for _ in range(n_pushes):
        low -= drop
        prices.append((low + 1.0, low))               # 创 24h 新低
        vols.append(vol)                              # 放量
        # 回撤 back 点，但**仍在序列原点之下**
        prices.extend([(low + back + 0.5, low + back - 0.5)] * 3)
        vols.extend([100.0] * 3)
    return mk(prices, vols)


# ----------------------------------------------------------------------
# 一、基本判据
# ----------------------------------------------------------------------

def test_a_push_needs_both_a_new_extreme_and_volume():
    """创极值但不放量 → 不是推；放量但不创极值 → 也不是推。"""
    prices, vols = flat(300)
    prices.append((100.5, 95.0))          # 创新低
    vols.append(100.0)                    # 但没放量
    assert TP.detect_pushes(mk(prices, vols), n_hours=24, vol_mult=2.0) == [], \
        u"创极值但不放量被算成了推"

    prices2, vols2 = flat(300)
    prices2.append((100.0, 99.0))         # 没创极值
    vols2.append(500.0)                   # 放量
    assert TP.detect_pushes(mk(prices2, vols2), n_hours=24, vol_mult=2.0) == [], \
        u"放量但不创极值被算成了推"


def test_volume_average_must_exclude_the_bar_itself():
    """★ 均量含当根 = 天量把自己稀释掉（分子分母同时变大）。

    构造：300 根量 100，当根量 300。若均量含当根 → 300/100.33 = 2.99；
    不含 → 300/100 = 3.0。用 2.99 < vol_mult=3.0 的边界把它钉出来。
    """
    prices, vols = flat(300)
    prices.append((100.0, 95.0))
    vols.append(300.0)
    got = TP.detect_pushes(mk(prices, vols), n_hours=24, vol_mult=3.0)
    assert len(got) == 1, (
        u"量能比应当是 3.0（均量必须排除当根），实际被算成 %r"
        % ([g["vol_ratio"] for g in got],))
    assert abs(got[0]["vol_ratio"] - 3.0) < 1e-6, got[0]["vol_ratio"]


def test_insufficient_history_does_not_produce_a_fake_push():
    """前面不足 2 根 → 没有均量 → 不算放量（不返回 1.0 假装正常）。"""
    prices = [(100.0, 99.0), (100.0, 95.0)]
    vols = [100.0, 900.0]
    assert TP.detect_pushes(mk(prices, vols), n_hours=24, vol_mult=2.0) == []


# ----------------------------------------------------------------------
# 二、三推的计数：必须一推比一推更极端
# ----------------------------------------------------------------------

def test_three_pushes_are_numbered_and_the_third_is_the_climax():
    """★ 核心：数满三推，第三推标 `climax`。"""
    pushes = TP.detect_pushes(spike_down(3), n_hours=24, vol_mult=3.0)
    downs = [p for p in pushes if p["direction"] == "down"]
    assert [p["push_no"] for p in downs] == [1, 2, 3], (
        u"推的序号应当是 1,2,3，实际 %r" % ([p["push_no"] for p in downs],))
    assert [p["climax"] for p in downs] == [False, False, True], (
        u"只有第三推才是力竭（climax）")
    # 一推比一推更极端
    assert downs[0]["extreme"] > downs[1]["extreme"] > downs[2]["extreme"], \
        u"向下三推必须一推比一推低"


def test_a_push_that_is_not_more_extreme_restarts_the_count():
    """★ 反证「必须更极端」：第二推没比第一推更低 → 计数重新从 1 开始。

    没有这条，只要出现三次「创极值 + 放量」就会被数成三推，
    而它们可能根本没在推进（横盘反复试探不算力竭）。
    """
    prices, vols = flat(300)
    prices.append((100.0, 95.0))
    vols.append(500.0)                       # 第 1 推：低点 95
    prices.extend(flat(5)[0])
    vols.extend(flat(5)[1])
    prices.append((100.0, 96.0))             # 又创了新低（96 > 95 之前？
    vols.append(500.0)                       # 96 不比 95 低 → 但仍是 24h 新低？
    # 95 已经出现过，所以 96 不是新低 → 不构成推。
    got = [p for p in TP.detect_pushes(
        mk(prices, vols), n_hours=24, vol_mult=3.0) if p["direction"] == "down"]
    assert [p["push_no"] for p in got] == [1], (
        u"第二根 96 不比第一推的 95 更极端，不该被数成第 2 推：%r"
        % ([p["push_no"] for p in got],))


def test_direction_flip_restarts_the_sequence():
    """向下三推之后转向向上三推 → 新的序列从 1 数。"""
    prices, vols = flat(300)
    low = 99.0
    for _ in range(3):
        low -= 5.0
        prices.append((low + 1.0, low))
        vols.append(800.0)
        # ★ 回撤不能退回序列原点（99）之外，否则上一段结构作废，
        #   而不是「方向翻转」。第一版垫 flat(6)=高 100，测成了空集。
        prices.extend([(low + 3.0, low + 2.0)] * 6)
        vols.extend([100.0] * 6)
    # 向上那一段必须真的**创 24h 新高** —— 铺垫历史的高点是 100。
    high = 100.0
    for _ in range(3):
        high += 5.0
        prices.append((high, high - 1.0))
        vols.append(800.0)
        prices.extend([(high - 2.0, high - 3.0)] * 6)
        vols.extend([100.0] * 6)
    pushes = TP.detect_pushes(mk(prices, vols), n_hours=24, vol_mult=3.0)
    downs = [p["push_no"] for p in pushes if p["direction"] == "down"]
    ups = [p["push_no"] for p in pushes if p["direction"] == "up"]
    assert downs == [1, 2, 3], downs
    assert ups == [1, 2, 3], (
        u"方向翻转后必须重新从 1 数，实际 %r" % (ups,))


def test_climax_events_only_returns_the_third_push():
    """`climax_events` 只给力竭那一刻 —— 反转交易只在这里动手。"""
    ev = TP.climax_events(spike_down(3), n_hours=24, vol_mult=3.0)
    assert len(ev) == 1 and ev[0]["push_no"] == 3, ev


def test_two_pushes_are_not_climax():
    """只有两推 ≠ 力竭。少一推就不该出信号 —— 否则「三推」这个词就没意义。"""
    assert TP.climax_events(spike_down(2), n_hours=24, vol_mult=3.0) == []


def test_a_fourth_extreme_starts_a_new_structure():
    """★ 力竭之后同向再创新低 = **下一段**结构的第 1 推，不是第 4 推。

    没有这条，`push_no` 会一路数到 75（实测），「第几推」不再有任何含义。
    这条同时守住「结构完成后必须重置」那行代码。
    """
    bars = spike_down(5)                 # 五推：3 推完成 → 第 4、5 推属于新结构
    downs = [p for p in TP.detect_pushes(bars, n_hours=24, vol_mult=3.0)
             if p["direction"] == "down"]
    assert [p["push_no"] for p in downs] == [1, 2, 3, 1, 2], (
        u"力竭后必须重新从 1 数，实际 %r"
        % ([p["push_no"] for p in downs],))


def test_no_pullback_means_one_push_not_three():
    """★★ 核心（2026-12-02 补）：没有回撤的连续新低 = **一次**推。

    用户口径是「**反复来几次**」——「反复」= 推一次、退一次、再来一次。
    第一版只要求「更极端 + 放量」，于是在单边趋势里每根新低都算一推，
    实测「第 4 推」有 229 个 —— 那不是三推，那是一段趋势。

    构造：一路阴跌，每根都创新低、每根都放量，**中间没有任何反弹**。
    正确结果：只有第 1 推（后面的是同一推的延续）。
    """
    prices, vols = flat(300)
    low = 99.0
    for _ in range(10):
        low -= 5.0
        prices.append((low + 0.2, low))   # 每根都创新低，且几乎不反弹
        vols.append(500.0)
    got = [p for p in TP.detect_pushes(mk(prices, vols), n_hours=24,
                                       vol_mult=3.0)
           if p["direction"] == "down"]
    assert [p["push_no"] for p in got] == [1] * len(got), (
        u"没有回撤却数出了多推：%r" % ([p["push_no"] for p in got],))
    assert max(p["push_no"] for p in got) == 1, u"没有回撤不该有力竭信号"


def test_enough_pullback_creates_a_new_push():
    """回撤够（≥ 50% 上一推幅度）→ 才算新的一推。"""
    pushes = TP.detect_pushes(spike_down(3), n_hours=24, vol_mult=3.0)
    downs = [p for p in pushes if p["direction"] == "down"]
    assert [p["push_no"] for p in downs] == [1, 2, 3], (
        u"回撤充足的三个新低应当数成 1,2,3，实际 %r"
        % ([p["push_no"] for p in downs],))
    assert all(p["retrace_frac"] >= TP.DEFAULT_PULLBACK_FRAC for p in downs[1:]), (
        u"第 2、3 推的回撤比例应当达标：%r"
        % ([p["retrace_frac"] for p in downs],))


def test_pullback_frac_zero_falls_back_to_the_old_behaviour():
    """`pullback_frac=0` 退回旧行为（只判更极端）—— 留作对照，不再默认。"""
    prices, vols = flat(300)
    low = 99.0
    for _ in range(6):
        low -= 5.0
        prices.append((low + 0.2, low))
        vols.append(500.0)
    got = [p for p in TP.detect_pushes(mk(prices, vols), n_hours=24,
                                       vol_mult=3.0, pullback_frac=0.0)
           if p["direction"] == "down"]
    assert max(p["push_no"] for p in got) > 1, (
        u"pullback_frac=0 应当退回「每根新高都算一推」的旧行为")


# ----------------------------------------------------------------------
# 三、一根 K 同时创新高和新低
# ----------------------------------------------------------------------

def test_one_bar_can_push_both_ways():
    """内包/外扩大 K 同时创 N 小时新高**和**新低 → 两边都记。

    ★ 这不是矛盾：双向都试过正是力竭的典型形态。只取一边会漏掉最该抓的。
    """
    prices, vols = flat(300)
    prices.append((105.0, 90.0))         # 高 105 > 之前最高 100，低 90 < 之前最低 99
    vols.append(500.0)
    got = TP.detect_pushes(mk(prices, vols), n_hours=24, vol_mult=3.0)
    dirs = sorted(p["direction"] for p in got)
    assert dirs == ["down", "up"], u"一根 K 双向都该记，实际 %r" % (dirs,)


# ----------------------------------------------------------------------
# 四、参数化：N 小时真的决定回看多少根
# ----------------------------------------------------------------------

def test_n_hours_controls_the_lookback_window():
    """N 小时越大，回看越多根，「创新极值」越难 —— 事件数应当单调不增。"""
    bars = spike_down(3)
    counts = [len(TP.detect_pushes(bars, n_hours=h, vol_mult=3.0))
              for h in (1, 4, 24)]
    assert counts == sorted(counts, reverse=True), (
        u"N 小时越大，事件数应当越少（或持平），实际 %r" % (counts,))


def test_lookback_has_a_floor():
    """N 小时小到 0 也不能退化成「每根都算推」。"""
    bars = spike_down(3)
    got = TP.detect_pushes(bars, n_hours=0, vol_mult=3.0)
    assert len(got) <= 6, u"回看退化成噪声了：%d 个事件" % (len(got),)


def test_empty_and_tiny_inputs_are_safe():
    assert TP.detect_pushes([], n_hours=24) == []
    assert TP.detect_pushes(mk([(100.0, 99.0)]), n_hours=24, vol_mult=2.0) == []


# ----------------------------------------------------------------------
# 五、纯函数纪律
# ----------------------------------------------------------------------

def test_detector_is_pure():
    """★ 不读库、不写日志、不留状态：同一输入两次结果必须一样。"""
    bars = spike_down(3)
    a = TP.detect_pushes(bars, n_hours=24, vol_mult=3.0)
    b = TP.detect_pushes(bars, n_hours=24, vol_mult=3.0)
    assert a == b
    assert TP.push_sequence(bars, a[0]["ts"], n_hours=24, vol_mult=3.0)


def test_push_sequence_returns_the_whole_chain():
    """`push_sequence` 给出「这一推是第几推」所需的整条链。"""
    bars = spike_down(3)
    ev = TP.climax_events(bars, n_hours=24, vol_mult=3.0)[0]
    chain = TP.push_sequence(bars, ev["ts"], n_hours=24, vol_mult=3.0)
    assert [p["push_no"] for p in chain] == [1, 2, 3], chain

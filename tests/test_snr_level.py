# -*- coding: utf-8 -*-
"""SnR 吞没位语义层测试（P1）。

测试名按 @@docs/SPEC-SnR-吞没位.md@@ 的判据编号走，docstring 引文案原文。
每条判据都配一个**反例** —— 只测正例的话，"什么都判成立"的实现也能全绿。

覆盖：
    R2 立位        (Q2 单根吞没 / Q3 两根才吞掉 / 反例：下跌趋势不立位)
    R4/R5 空档回碰 (Q4 够不着 / Q5 下一根就碰回来)
    R3 方向状态    (Q8 收盘站上并守住)
    R6 两种收法    (Q6 回补≠入场 / Q7 假突破 / 情形三 / 互斥)
    R7 止损        (结构外 1 tick + k 倍数)
    防偷未来       (15m 触碰那根自己的 5m 不算确认)
"""
import pytest

from ai_trader.trading import snr_level as S

IV5 = S.IV5
IV15 = S.IV15
T0 = 1_700_000_000_000


def b15(i, o, h, l, c):
    return (T0 + i * IV15, o, h, l, c)


def b5(i, o, h, l, c):
    return (T0 + i * IV5, o, h, l, c)


def level_short(price=105.0, i=1):
    return S.Level(price, S.SHORT, i, T0 + i * IV15)


# ---------------------------------------------------------------- R2 立位
def test_Q2_key_level_is_the_open_price_of_the_engulfing_bar():
    """原文：「阴线的开盘价一百零五，也就是那个尖顶」。

    位必须是**开盘价**，不是最高价、不是收盘、不是那根 K 线的最低。
    """
    bars = [b15(0, 100, 106, 99, 105),          # 阳 100 -> 105（最高 106）
            b15(1, 105, 106, 98, 99)]           # 阴 105 -> 99，吞掉阳线整段
    lv = S.find_level(bars, 1, S.SHORT)
    assert lv is not None
    assert lv.price == 105
    assert lv.price != 106          # 不是最高价
    assert lv.price != 99           # 不是收盘
    assert lv.form == S.FORM_SINGLE


def test_Q3_two_bars_to_engulf_takes_the_second_bars_open():
    """原文：「第一根阴线吞不掉……第二根阴线才跌破一百，那关键位就不在
    尖顶上了，而是取第二根阴线的开盘价」「这个价正好在两根阴线连着的地方」。
    """
    bars = [b15(0, 100, 106, 99, 105),          # 阳 100 -> 105
            b15(1, 105, 106, 101, 102),         # 阴① 105 -> 102（没吞掉）
            b15(2, 102, 103, 97, 98)]           # 阴② 102 -> 98（收破阴① 实体下沿 102）
    assert S.find_level(bars, 1, S.SHORT) is None, "阴① 没吞掉，不许立位"
    lv = S.find_level(bars, 2, S.SHORT)
    assert lv is not None
    assert lv.price == 102, "必须取阴② 的开盘价（= 阴① 的收盘，两根连着的地方）"
    assert lv.form == S.FORM_DOUBLE


def test_R1_no_level_in_a_downtrend_without_a_reversal():
    """反例：没有方向反转时，连续的阴线不许每根立一个位。

    没有这条前置，下跌趋势里每根阴线都"收破前一根实体下沿"，
    会每根立位 → 信号量爆炸、统计全废。
    """
    bars = [b15(0, 100, 106, 99, 105),          # 阳
            b15(1, 105, 106, 98, 99),           # 阴，吞掉阳线 → 立位 105
            b15(2, 99, 100, 94, 95),            # 阴，收破阴① 下沿，但前两根是 阳→阴
            b15(3, 95, 96, 90, 91)]             # 继续阴
    assert S.find_level(bars, 1, S.SHORT).price == 105
    assert S.find_level(bars, 2, S.SHORT) is None
    assert S.find_level(bars, 3, S.SHORT) is None


def test_R2b_pivot_filter_rejects_a_level_that_is_not_a_swing_high():
    """R2b（补）：原文「尖顶和尖底图上有很多，不是每个都能做，只做其中最强的」。

    没有这一层，任何一次回调的阴线都算位 —— 实测 202 天出 7484 个位（37 个/天），
    量级明显不对。
    """
    # 前一根收盘 105 不是近 3 根最高（前面有 110），所以它是下跌中继，不是尖顶
    bars = [b15(0, 108, 111, 107, 110),         # 收盘 110（比前一根高）
            b15(1, 100, 106, 99, 105),          # 阳 100 → 105
            b15(2, 105, 106, 98, 99)]           # 阴 105 → 99，收破 100 → 单看 R2 会立位
    assert S.find_level(bars, 2, S.SHORT, pivot_n=0) is not None, "关掉强度过滤时应当立位"
    assert S.find_level(bars, 2, S.SHORT, pivot_n=3) is None, "前一根不是尖顶，必须拒"


def test_R2b_pivot_filter_accepts_a_real_swing_high():
    bars = [b15(0, 100, 103, 99, 102),
            b15(1, 102, 106, 101, 105),         # 前一根收盘 105 是近 3 根最高 → 尖顶
            b15(2, 105, 106, 98, 99)]
    lv = S.find_level(bars, 2, S.SHORT, pivot_n=3)
    assert lv is not None and lv.price == 105


def test_R2_long_side_is_the_mirror():
    """镜像侧：阳线收破前一根实体上沿 → 位 = 阳线开盘价。"""
    bars = [b15(0, 105, 106, 99, 100),          # 阴 105 -> 100
            b15(1, 100, 107, 99, 106)]          # 阳 100 -> 106，收破阴线实体上沿 105
    lv = S.find_level(bars, 1, S.LONG)
    assert lv is not None
    assert lv.price == 100
    assert lv.side == S.LONG


def test_R2_short_long_levels_are_mirror_symmetric():
    """把整段 K 线绕 M 镜像，SHORT 的位必须与 LONG 的位镜像相等。"""
    M = 1000.0
    src = [b15(0, 100, 106, 99, 105), b15(1, 105, 106, 98, 99)]
    mirrored = [(ts, 2 * M - o, 2 * M - l, 2 * M - h, 2 * M - c)
                for (ts, o, h, l, c) in src]
    a = S.find_level(src, 1, S.SHORT)
    b = S.find_level(mirrored, 1, S.LONG)
    assert a is not None and b is not None
    assert b.price == 2 * M - a.price
    assert b.form == a.form


# ---------------------------------------------------------------- R4/R5 空档
def test_Q4_gap_exists_when_the_first_bounce_cannot_reach():
    """原文：「第一次反弹够不着它，中间空出一段……之后再反弹到一百零五，
    才是进场的机会」。
    """
    lv = level_short(105.0)
    bars = [b15(0, 100, 101, 99, 100),
            b15(1, 105, 106, 98, 99),           # 立位根（index 1）
            b15(2, 99, 103, 98, 102),           # 反弹到 103，够不着 105
            b15(3, 102, 105, 101, 103)]         # 碰到 105
    t = S.first_touch(bars, lv, gap=0.0)
    assert t is not None
    assert t.index == 3
    assert t.gap_ok is True
    assert t.gap_bars >= 1


def test_Q5_no_gap_when_the_next_bar_comes_straight_back():
    """原文：「刚离开，下一根K线马上又碰了回来，就没有空档，
    这种位做了多半会失败」。
    """
    lv = level_short(105.0)
    bars = [b15(0, 100, 101, 99, 100),
            b15(1, 105, 106, 98, 99),           # 立位根
            b15(2, 99, 106, 98, 102)]           # 下一根就直接碰到 105
    t = S.first_touch(bars, lv, gap=0.0)
    assert t is not None
    assert t.index == 2
    assert t.gap_ok is False, "下一根就碰回来 = 没有空档"
    assert t.gap_bars == 0


def test_R4_gap_threshold_actually_bites():
    """反例：把 gap 抬高后，同一根"够不着"的 K 线就不再算空档。

    没有这条，gap 参数会被静默忽略而测试仍然全绿。
    """
    lv = level_short(105.0)
    bars = [b15(0, 100, 101, 99, 100),
            b15(1, 105, 106, 98, 99),
            b15(2, 99, 103, 98, 102),           # 高点 103，距 105 差 2
            b15(3, 102, 105.5, 101, 103)]
    assert S.first_touch(bars, lv, gap=0.0).gap_ok is True
    assert S.first_touch(bars, lv, gap=3.0).gap_ok is False, "gap=3 时 103 不够不着"


def test_R5_first_touch_returns_none_when_never_touched():
    lv = level_short(105.0)
    bars = [b15(0, 100, 101, 99, 100),
            b15(1, 105, 106, 98, 99),
            b15(2, 99, 103, 98, 102)]
    assert S.first_touch(bars, lv, gap=0.0) is None


# ---------------------------------------------------------------- R3 状态翻转
def test_Q8_close_above_and_hold_flips_the_state():
    """原文：「收盘站上尖顶方向转多，影线穿过不算」。所以只看收盘，且要守住。"""
    lv = level_short(105.0, i=1)
    bars = [b15(0, 100, 101, 99, 100),
            b15(1, 105, 106, 98, 99),           # 立位
            b15(2, 99, 104, 98, 103),           # 影线到 104，收盘 103 < 105
            b15(3, 103, 107, 102, 106),         # 收盘 106 > 105（第 1 根）
            b15(4, 106, 108, 105, 107)]         # 收盘 107 > 105（第 2 根）
    assert S.flip_index(bars, lv, 2, hold_n=2) == 4
    assert S.flip_index(bars, lv, 2, hold_n=3) is None, "只守住 2 根，hold_n=3 不许翻"


def test_R3_a_wick_through_the_level_does_not_flip_it():
    """反例：影线穿过不算，收盘才算（Q8 原文「影线穿过不算」）。"""
    lv = level_short(105.0, i=1)
    bars = [b15(0, 100, 101, 99, 100),
            b15(1, 105, 106, 98, 99),
            b15(2, 99, 108, 98, 104),           # 影线 108 冲过 105，收盘 104 在下方
            b15(3, 104, 109, 103, 104.5)]
    assert S.flip_index(bars, lv, 2, hold_n=1) is None


# ---------------------------------------------------------------- R6 确认
def test_Q7_fakeout_through_then_close_back_is_a_short():
    """原文：「价格碰到这个位置，经常还会再冲过去一段……看到价格真的
    掉头了再进场」。冲过去看极值，掉头看收盘，两个条件在同一根 5m 上。
    """
    bars5 = [b5(0, 103, 104, 102, 103),
             b5(1, 104, 107, 103, 104)]          # 冲到 107，收回 104
    c = S.confirm_fakeout(bars5, 105.0, S.SHORT, start_ts=T0)
    assert c is not None
    assert c.entry == 104
    assert c.extreme == 107


def test_Q6_a_plain_touch_is_not_an_entry():
    """反例：原文「之后再反弹到一百零五，才是进场的机会」——
    碰到位只是"机会出现"，没有假突破就不许入场。
    """
    bars5 = [b5(0, 103, 105, 102, 104),         # 碰到 105 但收盘在下方，没冲过
             b5(1, 104, 104.5, 102, 103)]
    assert S.confirm_fakeout(bars5, 105.0, S.SHORT, start_ts=T0) is None


def test_R6_confirm_respects_the_window():
    """反例：超过 window 根还没收回 → 确认失败，不许迟到入场。"""
    bars5 = [b5(i, 104, 106, 103, 105.5) for i in range(3)]  # 冲过 105 但收盘一直在上方
    assert S.confirm_fakeout(bars5, 105.0, S.SHORT, start_ts=T0, window=2) is None


def test_R6_no_lookahead_the_touch_bars_own_5m_bars_are_excluded():
    """防偷未来：15m 触碰那根要到 ts + IV15 才收盘。

    同一时间段的 5m（ts < touch_ts + IV15）不许拿来确认。
    """
    touch_ts = T0 + 3 * IV15
    # 5m 下标 9/10/11 = ts 落在 touch 那根 15m 的时间段内（未收盘期间）
    bars5 = [b5(k, 103, 107, 102, 104) for k in (9, 10, 11)]
    assert S.confirm_fakeout(bars5, 105.0, S.SHORT,
                             start_ts=touch_ts + IV15) is None
    # 同一批 K 线，若误用 touch_ts 当起点就会被当成确认 —— 证明判据真的在挡
    assert S.confirm_fakeout(bars5, 105.0, S.SHORT, start_ts=touch_ts) is not None


# ---------------------------------------------------------------- R7 止损
def test_R7_stop_sits_outside_the_structure_times_k():
    """结构外 1 tick，宽度按 k 放大（市价往返 0.10% 逼出来的，见规格 §4）。"""
    assert S.stop_price(104, 107, S.SHORT, k=1.0, tick=0.0) == pytest.approx(107)
    assert S.stop_price(104, 107, S.SHORT, k=2.0, tick=0.0) == pytest.approx(110)
    assert S.stop_price(100, 97, S.LONG, k=1.0, tick=0.0) == pytest.approx(97)
    assert S.stop_price(100, 97, S.LONG, k=2.0, tick=0.0) == pytest.approx(94)
    with pytest.raises(ValueError):
        S.stop_price(104, 107, S.SHORT, k=0.0)


def test_R7_tick_widens_the_structural_extreme():
    assert S.stop_price(104, 107, S.SHORT, k=1.0, tick=0.5) == pytest.approx(107.5)


def test_R7_fee_over_r_matches_the_spec_table():
    """规格 §4：费/1R = 0.0010 / 止损百分比。入口 104、止损 110 → 5.77% → 0.0173R。"""
    sig = S._signal(level_short(), S.Touch(3, 0, True, 1), S.ScanParams(k=2.0),
                    S.SETUP_FAKEOUT, S.SHORT, S.Confirm(0, 0, 104.0, 107.0))
    assert sig["risk"] == pytest.approx(6.0)
    assert sig["risk_pct"] == pytest.approx(6.0 / 104.0 * 100.0)
    assert sig["fee_over_r"] == pytest.approx(0.0010 * 104.0 / 6.0)


# ---------------------------------------------------------------- 两种收法
def _bars15_two_setups():
    """构造：位 105 → 空档 → 回碰 → 站上守住 → 回踩。

    5m 用两个独立时间段：情形一的确认窗口在回碰之后，情形三的在回踩之后。
    """
    return [
        b15(0, 100, 106, 99, 105),              # 阳
        b15(1, 105, 106, 98, 99),               # 阴吞阳 → 位 105
        b15(2, 99, 103, 98, 102),               # 空档（高点 103 < 105）
        b15(3, 102, 105.5, 101, 103),           # 第一次回碰（高 105.5）
        b15(4, 103, 107, 102, 106),             # 收盘站上 105（1/2）
        b15(5, 106, 108, 105, 107),             # 收盘站上 105（2/2）→ 翻多
        b15(6, 107, 108, 104, 105.5),           # 回踩（低 104 <= 105）
        b15(7, 105.5, 107, 105, 106),
    ]


def test_R6_reclaim_is_the_mirror_of_fakeout():
    """情形三：位翻多 → 回踩 → 5m 跌破又收回 → 做多。"""
    bars15 = _bars15_two_setups()
    # 回踩那根（index 6）收盘后 = T0 + 7*IV15 = 5m index 21
    bars5 = [b5(21, 106, 106.5, 104, 105.5)]    # 跌破 105 又收回 105.5
    sigs = [s for s in S.scan(bars15, bars5, S.ScanParams(hold_n=2, k=1.0))
            if s["setup"] == S.SETUP_RECLAIM]
    assert len(sigs) == 1
    s = sigs[0]
    assert s["side"] == S.LONG
    assert s["level_side"] == S.SHORT
    assert s["entry"] == 105.5
    assert s["extreme"] == 104


def test_R6_fakeout_and_reclaim_are_mutually_exclusive():
    """规格 R6：情形一先触发时，情形三只记 conflict_dropped，不重复下单。"""
    bars15 = _bars15_two_setups()
    bars5 = [b5(12, 104, 107, 103, 104),        # 情形一：冲 107 收 104 → 做空
             b5(21, 106, 106.5, 104, 105.5)]    # 情形三：跌破又收回 → 做多
    sigs = S.scan(bars15, bars5, S.ScanParams(hold_n=2, k=1.0))
    fo = [s for s in sigs if s["setup"] == S.SETUP_FAKEOUT]
    rc = [s for s in sigs if s["setup"] == S.SETUP_RECLAIM]
    assert len(fo) == 1 and len(rc) == 1
    assert fo[0]["conflict_dropped"] is False
    assert rc[0]["conflict_dropped"] is True, "情形一已触发，情形三必须被标成被吃掉"


def test_R6_without_5m_confirmation_nothing_is_emitted():
    """反例：15m 侧全部条件成立，但 5m 没有假突破 → 一个信号都不许发。"""
    bars15 = _bars15_two_setups()
    bars5 = [b5(i, 103, 104, 102, 103) for i in range(24)]   # 从未冲过 105
    assert [s for s in S.scan(bars15, bars5, S.ScanParams(hold_n=2, k=1.0))
            if s["level_side"] == S.SHORT] == []


def test_R4_without_gap_no_signal():
    """反例：空档不成立（下一根就碰回来）→ 连确认都不做。"""
    bars15 = [
        b15(0, 100, 106, 99, 105),
        b15(1, 105, 106, 98, 99),               # 位 105
        b15(2, 99, 106, 98, 102),               # 下一根就碰回来 → 没空档
    ]
    bars5 = [b5(12, 104, 107, 103, 104)]
    assert [s for s in S.scan(bars15, bars5, S.ScanParams())
            if s["level_side"] == S.SHORT] == []


# ---------------------------------------------------------------- 参数与工具
def test_scan_params_reject_bad_values():
    with pytest.raises(ValueError):
        S.ScanParams(gap_mode="xxx")
    with pytest.raises(ValueError):
        S.flip_index([], level_short(), 0, hold_n=0)


def test_amp_at_is_the_mean_range():
    bars = [b15(0, 100, 110, 100, 105),
            b15(1, 105, 108, 104, 106)]         # 振幅 10 与 4
    assert S.amp_at(bars, 1, 2) == pytest.approx(7.0)


def test_find_levels_scans_both_sides():
    bars = [b15(0, 100, 106, 99, 105), b15(1, 105, 106, 98, 99)]
    both = S.find_levels(bars)
    assert any(lv.side == S.SHORT and lv.price == 105 for lv in both)


# ---------------------------------------------------------------- R7b 左侧结构位止损
def test_R7b_swing_stop_skips_a_structure_level_sitting_on_the_entry():
    """R7b（用户 2026-11-26 口径）：止损取**上一个** 15m 结构位低点。

    「当前入场就在 15m 的结构位，就要排除当前这个，取上一个结构位低点」。
    这里入场 110 脚下就有一个 109.95 的结构低点（距 0.045%），必须跳过它，
    取再往前那个 101。
    """
    bars = [b15(0, 100, 101, 99, 100),
            b15(1, 100, 105, 103, 104),
            b15(2, 104, 106, 101, 105),         # 远结构低点 101
            b15(3, 105, 115, 112, 114),
            b15(4, 114, 115, 109.95, 111),      # 贴着入场的结构低点 109.95
            b15(5, 111, 112, 110.5, 111),
            b15(6, 111.5, 112, 110.8, 111.2)]   # 参考根（入场 110）
    assert S.swing_stop(bars, 6, 110.0, S.LONG, n=1, skip_near_pct=0.1) == 101
    # 关掉「排除当前」就会把止损贴在自己脚下
    assert S.swing_stop(bars, 6, 110.0, S.LONG, n=1, skip_near_pct=0.0) == 109.95


def test_R7b_swing_stop_never_uses_an_unconfirmed_pivot():
    """防偷未来：还没被右侧 K 线确认的极值不许用。

    n=2 时 109.95 那个低点要等 i6 才能确认，而 i6 就是参考根本身 → 不许用。
    """
    bars = [b15(0, 100, 101, 99, 100),
            b15(1, 100, 105, 103, 104),
            b15(2, 104, 106, 101, 105),
            b15(3, 105, 115, 112, 114),
            b15(4, 114, 115, 109.95, 111),
            b15(5, 111, 112, 110.5, 111),
            b15(6, 111.5, 112, 110.8, 111.2)]
    assert S.swing_stop(bars, 6, 110.0, S.LONG, n=1, skip_near_pct=0.0) == 109.95
    assert S.swing_stop(bars, 6, 110.0, S.LONG, n=2, skip_near_pct=0.0) != 109.95


def test_R7b_swing_stop_returns_none_without_a_left_structure():
    bars = [b15(i, 100 + i, 101 + i, 99 + i, 100 + i) for i in range(8)]
    assert S.swing_stop(bars, 7, 107.0, S.LONG, n=2) is None


def test_R7b_short_side_uses_the_previous_swing_high():
    bars = [b15(0, 108, 111, 107, 110),
            b15(1, 110, 112, 109, 111),
            b15(2, 111, 118, 110, 117),         # 远结构高点 118
            b15(3, 117, 118, 113, 114),
            b15(4, 114, 116, 112, 113),         # 更近的结构高点 116（不是最高，但确是局部高）
            b15(5, 113, 114, 111, 112),
            b15(6, 112, 113, 110.5, 111)]       # 参考根（入场 112，做空）
    # 最近的可用结构高点就是 118（116 那根因为左右有 118 不算局部极值）
    assert S.swing_stop(bars, 6, 112.0, S.SHORT, n=1, skip_near_pct=0.1) == 118


def test_R7b_scan_uses_the_swing_stop_when_asked():
    bars15 = _bars15_two_setups()
    bars5 = [b5(12, 104, 107, 103, 104)]
    p = S.ScanParams(hold_n=2, stop_mode="swing_left", swing_n=1,
                     skip_near_pct=0.0)
    sigs = [s for s in S.scan(bars15, bars5, p) if s["level_side"] == S.SHORT]
    for s in sigs:
        assert s["stop_mode"] == "swing_left"
        assert s["stop"] > s["entry"], "做空的止损必须在上方"


def test_R7b_B_mode_skips_a_structure_that_was_already_broken():
    """B 方案：取"之后价格再没跌破过它"的最近摆点。

    最近的摆点 106 后面收盘走到过 105（已跌破）→ 作废；
    再往前那个 101 一直没被收盘跌破 → 用它。
    """
    bars = [b15(0, 100, 101, 99, 100),
            b15(1, 100, 105, 103, 104),
            b15(2, 104, 106, 101, 105),      # 摆点 A = 101（一直没破）
            b15(3, 105, 112, 108, 110),
            b15(4, 110, 112, 106, 107),      # 摆点 B = 106
            b15(5, 107, 111, 108, 110),
            b15(6, 110, 112, 104, 105),      # 收盘 105 < 106 → B 被跌破
            b15(7, 105, 108, 103, 106),
            b15(8, 106, 112, 105, 110)]      # 参考根
    assert S.swing_stop(bars, 8, 110.0, S.LONG, n=1, skip_near_pct=0.1) == 106
    assert S.swing_stop(bars, 8, 110.0, S.LONG, n=1, skip_near_pct=0.1,
                        intact=True, break_mode="close") == 101


def test_R7b_B_mode_close_and_wick_are_really_different():
    """影线破了但收盘没破：close 口径仍然算结构有效，wick 口径已经算破。

    这条是给"有效跌破是收盘破还是影线破"这个问题留的实测接口，不是拍参数。
    """
    bars = [b15(0, 100, 101, 99, 100),
            b15(1, 100, 105, 103, 104),
            b15(2, 104, 106, 101, 105),      # 摆点 A = 101
            b15(3, 105, 112, 108, 110),
            b15(4, 110, 112, 106, 107),      # 摆点 B = 106
            b15(5, 107, 111, 108, 110),
            b15(6, 110, 112, 103, 107),      # 影线到 103（破了 106），收盘 107 仍在 106 上方
            b15(7, 107, 108, 102, 106),      # 再下一根更低，所以 i6 不算摆点；i7 还没被确认
            b15(8, 106, 112, 105, 110)]
    assert S.swing_stop(bars, 8, 110.0, S.LONG, n=1, intact=True,
                        break_mode="close") == 106
    assert S.swing_stop(bars, 8, 110.0, S.LONG, n=1, intact=True,
                        break_mode="wick") == 101


def test_R7b_B_mode_returns_none_when_every_structure_is_broken():
    bars = [b15(0, 100, 101, 120, 121),
            b15(1, 121, 122, 118, 119),
            b15(2, 119, 122, 117, 118),
            b15(3, 118, 119, 108, 109),
            b15(4, 109, 116, 107, 108),
            b15(5, 108, 112, 100, 101),
            b15(6, 101, 104, 99, 100)]       # 一路往下，左侧结构全被跌破
    assert S.swing_stop(bars, 6, 100.0, S.LONG, n=1, skip_near_pct=0.05,
                        intact=True) is None


def test_R7b_swing_mode_ignores_k():
    """结构位口径下 k 无效 —— 止损距离由结构决定，不许再乘倍数。

    2026-11-29 实测事故：同一组参数只有 k 忘了从默认 3.0 改回 1.0，
    止损被放大 3 倍，样本 455→629、毛 R +0.080→+0.035。两组数都"看着合理"。
    """
    bars15 = _bars15_two_setups()
    bars5 = [b5(12, 104, 107, 103, 104)]
    base = dict(stop_mode="swing_last", swing_n=1, gap_mode="pct",
                gap_value=0.0, pivot_n=0, fee_rt=0.0010, skip_near_pct=0.0)
    s1 = S.scan(bars15, bars5, S.ScanParams(k=1.0, **base))
    s3 = S.scan(bars15, bars5, S.ScanParams(k=3.0, **base))
    assert s1 and s3
    assert [x["stop"] for x in s1] == [x["stop"] for x in s3]
    assert [x["risk"] for x in s1] == [x["risk"] for x in s3]

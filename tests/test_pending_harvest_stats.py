# -*- coding: utf-8 -*-
"""采集口径：**本轮** 与 **全历史** 必须分开记（CAL-1，2026-12-04）。

## 三条缺陷，都是「观测面在有数据的时候静默失效」

1. **`stats` 被当成「本轮信号数」读。**
   `PlanSource` 的 `LOOKBACK_15M=None` → 每轮扫**全历史**（实测 62 天 /
   6000 根 15m）。所以 `三引线:ok=721` 是 62 天累计，**不是本轮**。
   日志原来原样写「本轮 0 条新计划…三引线:ok=721」，读起来是
   「721 个信号被卡住」，而本轮可能一个都没触发。
   这正是本项目点名的「拿不承载该信息的字段判事」。

2. **`claim_ts != cur15` 是纯 `continue`。**
   一个计划产出了、但因为时钟不匹配被丢掉，**一个计数器都没有**。
   静默过滤是这个项目最贵的一类 bug。

3. **`len(added or ())` 在 `added > 0` 时抛 TypeError。**
   `added` 是 int，`added or ()` 返回 int，`len(int)` 直接炸 →
   被外层 `except` 吞成「写扫描统计失败」。
   后果是最坏的组合：**只有「本轮真的落了库」的轮次写不进统计表**，
   于是 `scan_stats` 里全是 `n_plans=0`，看起来永远风平浪静。

## 为什么本轮口径只能在 `_pending_harvest` 里算

`cur15`/`cur5` 是那里唯一的权威。让 `detect_all` 自己从
`ctx.bars15[-1]` 推就是第二个来源，而两条路径的最后一根 K 不保证是同一根。
"""

import inspect

import pytest

import test_pending_ownership as _own
import test_pending_silent_gates as _sil

from ai_trader.trading import engine as E
from ai_trader.trading import pending_plan as P
from ai_trader.trading import thesis as T

_bind = _own._bind
_plan = _sil._plan
_bars15 = _sil._bars15


# ---------------------------------------------------------------- 工具


class _Store(object):
    """`add_if_new` 的返回值可控（用来造「重复」分支）。"""

    def __init__(self, fresh=True):
        self.fresh = fresh
        self.new_rows = []

    def add_if_new(self, row):
        self.new_rows.append(dict(row))
        return self.fresh

    def uptsert_thesis(self, row):  # noqa: N802  防御：真接口名不是这个
        raise AssertionError("采集路径不该调 upsert_thesis")


class _DB(_own.FakeDB):
    """在 FakeDB 上补 `log_scan_stats` —— 缺陷 3 就死在这一行。"""

    def __init__(self):
        _own.FakeDB.__init__(self)
        self.scans = []

    def log_scan_stats(self, bar_ts, n_plans, stats):
        # ★ 这里**不替产品兜异常**：缺陷 3 就是参数类型不对，
        #   在桩上也要真的炸出来，否则测试和产品一起静默。
        if not isinstance(n_plans, int):
            raise TypeError("n_plans 必须是 int，收到 %r" % (n_plans,))
        self.scans.append({"bar_ts": bar_ts, "n_plans": n_plans,
                           "stats": dict(stats or {})})


def _env(plans, fresh=True):
    """搭一个只跑采集这一步的引擎桩（真实方法绑定，不重写逻辑）。"""
    st = _own.SimpleNamespace()
    st.db = _DB()
    st.pending = _Store(fresh=fresh)
    b15 = _bars15(3, start_ts=1795500000000)
    b5 = _bars15(3, start_ts=1795500000000, step=300000)
    st._b15, st._b5 = b15, b5
    st.pending_source = lambda params: (plans, {})
    st._pending_params = lambda: P.PendingParams(
        horizon_min=90, stale_stop_mult=1.0, surprise_pts=500.0)
    st._pending_harvest_ts = 0
    st._pending_source_warned = False
    st._pending_plan_key = E.DecisionEngine._pending_plan_key
    _bind(st, "_pending_harvest")
    return st


def _run_harvest(st):
    E.DecisionEngine._pending_harvest(st, st._b15, st._b5)
    return st.db.scans[0] if st.db.scans else None


# ------------------------------------------------- 1. 变体名（基准/镜像）


def test_variant_label_separates_mirror_for_all_kinds():
    """`Plan.kind` 不带方向，按 kind 分组会把镜像方向整批并进基准方向。

    ★ ZERO-5 踩过：`bt_zero_context` 按 `pl.kind` 分组，n=448
      只覆盖做多方向，统计上等于把一半样本静默丢掉。
    """
    from types import SimpleNamespace
    for kind in P.ENABLED_KINDS:
        base = P.PATTERN_SPEC[kind]["direction"]
        mirror = P.DOWN if base == P.UP else P.UP
        a = P.variant_label(SimpleNamespace(kind=kind, direction=base))
        b = P.variant_label(SimpleNamespace(kind=kind, direction=mirror))
        assert a == kind, "基准版必须用 kind 原名，收到 %r" % (a,)
        assert b != a, ("%s 的镜像版变体名和基准版相同 → 两条通道会被并成一格"
                        % (kind,))
        assert b == P.mirror_kind(kind)


def test_variant_label_falls_back_for_unknown_kind():
    """不认识的 kind（区间反包延续）退回原样，**不许抛**。

    抛出去的后果不是「少一条统计」，而是整轮的计数全丢 ——
    观测面因为多一条策略而整体失效，比没有更坏。
    """
    from types import SimpleNamespace
    assert P.variant_label(SimpleNamespace(
        kind="区间突破失败·反包延续", direction="down")) == "区间突破失败·反包延续"
    assert P.variant_label(SimpleNamespace()) == ""


# --------------------------------- 2. 时钟不匹配必须留痕（不许静默 continue）


def test_clock_mismatch_is_counted_not_silent():
    """计划产出了但时钟不是当前这根 → 必须记进 `本轮:时钟不匹配`。

    这条是缺陷 2 的回归锚点：改回 `continue` 而不加计数，本测试立刻变红。
    """
    cur15 = int(_bars15(3, start_ts=1795500000000)[-1].ts)
    st = _env([_plan(bar_ts=cur15 - 900000, claim_ts=cur15 - 900000)])
    row = _run_harvest(st)

    assert row is not None, "统计行根本没落库（缺陷 3 回归？）"
    stats = row["stats"]
    assert stats.get("本轮:检视") == 1, stats
    assert stats.get("本轮:历史计划") == 1, (
        "历史计划没被计数 → 又变成静默过滤：%r" % (stats,))
    assert stats.get("本轮:落库") == 0, stats
    assert row["n_plans"] == 0


def test_clock_mismatch_shows_up_in_log(caplog):
    """日志必须把「本轮」写出来，而不是只给一个全历史 TOP。"""
    cur15 = int(_bars15(3, start_ts=1795500000000)[-1].ts)
    st = _env([_plan(bar_ts=cur15 - 900000, claim_ts=cur15 - 900000)])
    with caplog.at_level("WARNING"):
        _run_harvest(st)
    text = "\n".join(r.getMessage() for r in caplog.records)
    assert "历史计划 1" in text, (
        "日志里看不到「历史计划」的条数：\n%s" % (text,))
    assert "探测器累计 TOP（全历史" in text, (
        "全历史口径没有标注 → 又会被读成「本轮 721 个信号被卡住」：\n%s" % (text,))


# -------------------------------------------- 3. 落库 / 重复 / 自洽不过


def test_added_is_counted_per_variant_label():
    """落库要按**变体名**分组（不是 kind），否则上涨/下跌并成一格。"""
    cur15 = int(_bars15(3, start_ts=1795500000000)[-1].ts)
    st = _env([_plan(bar_ts=cur15, claim_ts=cur15, direction=T.UP)])
    row = _run_harvest(st)
    stats = row["stats"]

    assert row["n_plans"] == 1, "落库条数不对：%r" % (row["n_plans"],)
    assert stats.get("本轮:检视") == 1, stats
    assert stats.get("本轮:落库") == 1, stats
    label = P.variant_label(_plan(bar_ts=cur15, claim_ts=cur15, direction=T.UP))
    assert stats.get("本轮:%s:落库" % label) == 1, (
        "按变体名分组缺失：%r" % (stats,))
    assert stats.get("本轮:%s:候选" % label) == 1, stats


def test_duplicate_is_counted_separately_from_added():
    """`add_if_new` 返回 False 不是错误，但也**不是「没有计划」**。"""
    cur15 = int(_bars15(3, start_ts=1795500000000)[-1].ts)
    st = _env([_plan(bar_ts=cur15, claim_ts=cur15)], fresh=False)
    row = _run_harvest(st)
    stats = row["stats"]
    assert stats.get("本轮:重复") == 1, stats
    assert stats.get("本轮:落库") == 0, stats
    assert row["n_plans"] == 0


def test_invalid_plan_is_counted():
    """自洽性不过也必须留痕（原来是 `continue`，只有一行 warning）。"""
    cur15 = int(_bars15(3, start_ts=1795500000000)[-1].ts)
    bad = _plan(bar_ts=cur15, claim_ts=cur15, direction="sideways")
    st = _env([bad])
    row = _run_harvest(st)
    stats = row["stats"]
    assert stats.get("本轮:自洽不过") == 1, (
        "自洽性不过没被计数：%r" % (stats,))
    assert stats.get("本轮:落库") == 0, stats


# ------------------------- 4. 缺陷 3：len(added or ()) 静默吞掉整行统计


def test_scan_stats_written_even_when_plans_added():
    """**这条就是缺陷 3 的回归锚点。**

    改回 `len(added or ())` 时，`added=1` 会让 `len(1)` 抛 TypeError，
    被外层 `except` 吞成一行「写扫描统计失败」，于是统计表里
    永远只有 `n_plans=0` 的轮次 —— 有数据的时候观测面正好消失。
    """
    cur15 = int(_bars15(3, start_ts=1795500000000)[-1].ts)
    st = _env([_plan(bar_ts=cur15, claim_ts=cur15)])
    row = _run_harvest(st)

    assert row is not None, (
        "本轮落了库却**没有**统计行 —— `len(added or ())` 又写回来了："
        "有计划的轮次永远进不了 scan_stats")
    assert row["n_plans"] == 1
    assert isinstance(row["n_plans"], int)


def test_no_len_of_added_in_source():
    """结构性兜底：代码里不许再出现 `len(added`（注释里提旧写法不算）。"""
    src = []
    for ln in inspect.getsource(E.DecisionEngine._pending_harvest).splitlines():
        if ln.strip().startswith("#"):
            continue
        src.append(ln)
    body = "\n".join(src)
    assert "len(added" not in body, (
        "`_pending_harvest` 又对 `added`（int）取 len 了 —— "
        "added>0 时会 TypeError 并被静默吞掉")


# ------------------------------------- 5. 全历史口径不许冒充本轮（结构）


def test_detector_stats_are_labelled_as_history(caplog):
    """探测器那份 `stats` 必须在日志里被标成「全历史」，与「本轮」分开。"""
    cur15 = int(_bars15(3, start_ts=1795500000000)[-1].ts)
    st = _env([])
    # 让计划源给出一个巨大的 ok 计数（模拟全历史累计）
    st.pending_source = lambda params: (
        [], {"%s:ok" % P.KIND_WICKS: 721})
    with caplog.at_level("WARNING"):
        _run_harvest(st)
    text = "\n".join(r.getMessage() for r in caplog.records)
    assert "721" in text
    assert "不是本轮" in text, (
        "全历史口径没有标注「不是本轮」→ 会被读成 721 个信号被卡住：\n%s"
        % (text,))
    assert "本轮：检视 0（历史计划 0｜候选 0）" in text, (
        "本轮口径没被打出来：\n%s" % (text,))


def test_round_keys_are_prefixed():
    """`stats` 里本轮流水一律 `本轮:` 前缀 —— 下游靠前缀区分两个口径。"""
    cur15 = int(_bars15(3, start_ts=1795500000000)[-1].ts)
    st = _env([_plan(bar_ts=cur15, claim_ts=cur15)])
    row = _run_harvest(st)
    round_keys = [k for k in row["stats"] if k.startswith("本轮:")]
    assert round_keys, "统计里没有任何 本轮: 键：%r" % (row["stats"],)
    for k in ("本轮:检视", "本轮:历史计划", "本轮:候选", "本轮:自洽不过",
              "本轮:重复", "本轮:落库"):
        assert k in row["stats"], "缺 %s：%r" % (k, row["stats"])


def test_candidate_count_is_separate_from_history():
    """本轮候选数与历史计划数必须各有一个计数器。

    ★ 上线第一轮实测 `检视 1457 / 时钟不匹配 1457` —— 读起来像
      「1457 个信号全被时钟扔掉了」，而真相是这 1457 条本来就是
      全历史扫描出来的老计划，它们不该在本根落库。把正常现象起成
      报警的名字，等于把「看不懂的视觉编码」再造一遍。
    """
    cur15 = int(_bars15(3, start_ts=1795500000000)[-1].ts)
    st = _env([
        _plan(bar_ts=cur15 - 900000, claim_ts=cur15 - 900000),   # 历史
        _plan(bar_ts=cur15, claim_ts=cur15),                     # 本轮
    ])
    row = _run_harvest(st)
    stats = row["stats"]
    assert stats.get("本轮:检视") == 2, stats
    assert stats.get("本轮:历史计划") == 1, stats
    assert stats.get("本轮:候选") == 1, stats
    assert stats.get("本轮:落库") == 1, stats
    # 候选的每个出口都必须被计数（不许再有静默出口）
    assert (stats["本轮:落库"] + stats["本轮:重复"]
            + stats["本轮:自洽不过"]) == stats["本轮:候选"]


def test_history_is_not_named_like_an_alarm():
    """`_ROUND_CN` 不许把「历史计划」叫成「时钟不匹配」。

    名字本身是观测面的一部分：`时钟不匹配` 会让读者以为信号被扔了，
    而这是设计如此。改回去本测试立刻变红。
    """
    assert E._ROUND_CN.get("clock_mismatch") == "历史计划", (
        "「历史计划」又被叫成报警语气：%r" % (E._ROUND_CN,))
    assert "时钟不匹配" not in E._ROUND_CN.values(), (
        "统计键里出现了「时钟不匹配」→ 正常现象被写成故障")
    assert "候选" in E._ROUND_CN.values(), (
        "缺「候选」计数器 → 无法区分「本轮没有候选」与「历史计划很多」")


def test_round_keys_never_win_the_reason_ranking():
    """`本轮:` 是流水不是拒绝原因，排名时（日志 TOP）必须排除。

    否则「本轮确实没有拒绝」时，`本轮:检视=1` 会顶替真正的闸门出现在
    「探测器累计 TOP」里，把最强的那道闸挤下去。
    """
    src = "\n".join(ln for ln in inspect.getsource(
        E.DecisionEngine._pending_harvest).splitlines()
        if not ln.strip().startswith("#"))
    assert 'k.startswith("本轮:")' in src, (
        "排名没排除 本轮: 键 → 本轮流水会冒充拒绝原因")

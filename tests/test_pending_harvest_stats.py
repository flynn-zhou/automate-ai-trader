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
    """计划产出了但时钟不是当前这根 → 必须记进 `本轮:历史计划`。

    这条是缺陷 2 的回归锚点：改回 `continue` 而不加计数，本测试立刻变红。

    ★ 1+2（2026-12-08）：偏移量从 1 根改成 **6 根**。
      改这一处是因为收单闸新增了「宽限一个周期」—— 差 1 根现在是
      **合法可收**（迟到但未过期），不再是「历史计划」。
      本测试要守的不变量没变：**非当前根的计划必须被计数、不许静默丢弃**。
      用 6 根来触发它，语义比原来的 1 根更准确（那才是真正的历史计划）。
    """
    cur15 = int(_bars15(3, start_ts=1795500000000)[-1].ts)
    st = _env([_plan(bar_ts=cur15 - 900000 * 6, claim_ts=cur15 - 900000 * 6)])
    row = _run_harvest(st)

    assert row is not None, "统计行根本没落库（缺陷 3 回归？）"
    stats = row["stats"]
    assert stats.get("本轮:检视") == 1, stats
    assert stats.get("本轮:历史计划") == 1, (
        "历史计划没被计数 → 又变成静默过滤：%r" % (stats,))
    assert stats.get("本轮:落库") == 0, stats
    assert row["n_plans"] == 0


def test_clock_mismatch_shows_up_in_log(caplog):
    """日志必须把「本轮」写出来，而不是只给一个全历史 TOP。

    ★ 1+2：偏移量取 6 根 —— 差 1 根现在属于宽限内、会被收下。
    """
    cur15 = int(_bars15(3, start_ts=1795500000000)[-1].ts)
    st = _env([_plan(bar_ts=cur15 - 900000 * 6, claim_ts=cur15 - 900000 * 6)])
    with caplog.at_level("WARNING"):
        _run_harvest(st)
    text = "\n".join(r.getMessage() for r in caplog.records)
    assert "历史计划 1" in text, (
        "日志里看不到「历史计划」的条数：\n%s" % (text,))
    # ★ 1+2（2026-12-08）：扫描范围从「全历史」收窄到最近 600 根 15m，
    #   标签必须跟着走 —— 否则日志又开始说谎（口径标错比不写更坏）。
    #   本测试守的不变量没变：**非本轮口径必须有醒目标注**。
    assert "探测器累计 TOP（近 600 根 15m" in text, (
        "累计口径没有标注 → 又会被读成「本轮 N 个信号被卡住」：\n%s" % (text,))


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
    # ★ 1+2：差 1 根现在属于宽限内（迟到但未过期，会被收下），
    #   所以「历史计划」这条夹具用差 6 根 —— 那才是真正的历史计划。
    st = _env([
        _plan(bar_ts=cur15 - 900000 * 6, claim_ts=cur15 - 900000 * 6),  # 历史
        _plan(bar_ts=cur15, claim_ts=cur15),                            # 本轮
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

# --------------------------------- 3. 1+2：宽限一个周期（2026-12-08）
#
# 生产实证：『检视 1156（历史计划 1156｜候选 0）』连续 18 天 —— 倒V 全历史
# 只有 35 条计划、EMA 只有 14 条，严格『claim_ts == cur』时基本撞不上。
# 更要命的是数据迟到：本轮的 5m 还没入库时，那根的计划**根本不存在**；
# 等下一轮 cur5 前进一根，它的 claim_ts 就永远落后一根 → 永久丢弃。
#
# 宽限 = 该形态自己 claim 时钟的一个步长，不放大：晚一个周期是调度/数据
# 迟到（收下是对的），晚三个周期就是过期计划（收下等于把过期信号挂出去）。


def test_迟到一根的计划必须被收下():
    """差 1 根 15m 的计划在宽限窗内 → 必须落库，不许再当历史计划丢掉。"""
    cur15 = int(_bars15(3, start_ts=1795500000000)[-1].ts)
    st = _env([_plan(bar_ts=cur15 - 900000, claim_ts=cur15 - 900000)])
    row = _run_harvest(st)

    stats = row["stats"]
    assert stats.get("本轮:候选") == 1, (
        "迟到一根的计划被丢在时钟闸 → 数据迟到时会永久丢失信号：%r" % (stats,))
    assert stats.get("本轮:落库") == 1, stats
    assert stats.get("本轮:历史计划") == 0, stats
    assert stats.get("本轮:偏移:迟到但收下") == 1, (
        "收下了迟到计划却没计数 → 宽限窗救回多少条永远是个谜：%r" % (stats,))


def test_迟到两根的计划必须被丢掉():
    """差 2 根超过宽限（= 1 个周期）→ 必须仍算历史计划。

    ★ 这是上一条的**反向锚点**：只把闸放宽到「任意迟都收」会
      让三天前的计划突然变成今天的挂单 —— 那比漏单危险得多。
    """
    cur15 = int(_bars15(3, start_ts=1795500000000)[-1].ts)
    st = _env([_plan(bar_ts=cur15 - 900000 * 2, claim_ts=cur15 - 900000 * 2)])
    row = _run_harvest(st)

    stats = row["stats"]
    assert stats.get("本轮:历史计划") == 1, (
        "宽限窗被放大成了「任意迟」→ 过期计划会被当成新信号：%r" % (stats,))
    assert stats.get("本轮:落库") == 0, stats


def test_时钟偏移必须分桶可见():
    """偏移量必须按桶分开记：差 1 根和差 3000 根的处置方向相反。"""
    for key in ("lag_noclock", "lag_future", "lag_2_5", "lag_gt5",
                "lag_late_ok"):
        assert key in E._ROUND_CN, (
            "新增的偏移桶 %r 没登记中文名 → 整张统计表会在 except 里丢掉"
            % (key,))


def test_未登记的计数键不许让整张统计表消失():
    """『_ROUND_CN』查不到时必须退回英文键，不许抛。

    ★ 实测踩过：加了『lag_*』却忘了登记，『_ROUND_CN[_k]』抛 KeyError，
      被外层『except』吞成「本轮统计汇总失败」→ **整张表**都没落库。
      观测代码自己变成静默失败源，正是它要防的那类 bug。
    """
    cur15 = int(_bars15(3, start_ts=1795500000000)[-1].ts)
    st = _env([_plan(bar_ts=cur15, claim_ts=cur15)])

    orig = dict(E._ROUND_CN)
    try:
        E._ROUND_CN.pop("added")          # 模拟「新键忘了登记」
        row = _run_harvest(st)
        assert row is not None, "整张统计表被丢了（又变成静默失败）"
        assert row["stats"].get("本轮:added") == 1, (
            "未知键没有退回英文键：%r" % (row["stats"],))
    finally:
        E._ROUND_CN.clear()
        E._ROUND_CN.update(orig)


# --------------------------------- 4. 1+2：探测器扫描必须有界


def test_探测器扫描范围有界且窗口仍用全历史():
    """两个回看必须分开：窗口靠全历史（否则永远碰不到窗口），
    探测器靠有界（否则每轮扫 7 个月、产出上千条历史计划）。

    生产实测：有界前 1156 条/轮，有界后 67 条/轮；窗口数不变（仍是 51）。
    """
    from ai_trader.trading import plan_source as PS

    assert PS.DETECT_LOOKBACK_15M is not None, (
        "探测器扫描范围又变回「全历史」→ 每轮上千条历史计划白扫")
    assert 100 <= int(PS.DETECT_LOOKBACK_15M) <= 5000, (
        "扫描范围离谱：%r。太小会截断形态判据需要的回看，"
        "太大会退回全历史扫描。" % (PS.DETECT_LOOKBACK_15M,))

    # ★★ 只断言常量值是不够的 —— 变异验证实测：把 context() 里的
    #   self._evolution(900_000, dn) 改成 (900_000, None)，
    #   常量还在、这条测试依然全绿，而生产照旧每轮白扫全历史。
    #   所以必须断言**常量真的被用于取数**：用真实实例 + 截获取数调用。
    calls = []
    _real_evo = PS.PlanSource._evolution

    def _spy_evo(self, iv, limit=None):
        calls.append((int(iv), limit))
        return []

    _patch = {
        "_evolution": _spy_evo,
        "_bars_1h": lambda self, limit=None: [],
        "_tags": lambda self: [],
        "_h1_volumes": lambda self: {},
        "_h1_src_map": lambda self: None,
    }
    _saved = {k: getattr(PS.PlanSource, k) for k in _patch}
    for k, v in _patch.items():
        setattr(PS.PlanSource, k, v)
    try:
        PS.PlanSource.context(
            PS.PlanSource(kbar_db="x", range_db="x", symbol="BTCUSDT"))
    finally:
        for k, v in _saved.items():
            setattr(PS.PlanSource, k, v)

    d15 = [c for c in calls if c[0] == 900_000]
    d5 = [c for c in calls if c[0] == 300_000]
    assert d15, "context() 没取 15m 序列"
    assert d5, "context() 没取 5m 序列"
    assert d15[-1][1] == int(PS.DETECT_LOOKBACK_15M), (
        "15m 取数没用 DETECT_LOOKBACK_15M（传了 %r）→ 扫描范围失控"
        % (d15[-1][1],))
    assert d5[-1][1] == int(PS.DETECT_LOOKBACK_15M) * 4, (
        "5m 取数没按 15m 的 4 倍对齐（传了 %r）→ 两周期覆盖不一致"
        % (d5[-1][1],))
    # 窗口回看必须仍是全历史（None），否则「180 天只有 7 个窗口」的事实会让
    # 短回看永远碰不到窗口 —— 那正是这条常量当初被设成 None 的理由。
    assert PS.LOOKBACK_15M is None, (
        "窗口回看被收窄 → 窗口会静默变成 0（180 天只有 7 个）")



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

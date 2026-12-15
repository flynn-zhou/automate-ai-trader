# -*- coding: utf-8 -*-
"""「15m回调通道多」的**入场确认层跑在 5m 网格**上（2026-12-15 用户裁决）。

用户原话：「5分钟确认肯定要做，这是策略理论问题，你要改，且要改对！」
        「确保测试和生产一致，web端策略描述都要改！」

## 这条测试守什么

确认是一个**事件** —— 「价格在某个时刻越过了针尖」。事件的观测精度由观测网格
决定。用 15m 网格观测它，等于在 0~15 分钟之间引入一个**没有依据的盲区**。
本文件把「确认真的跑在 5m 上」这件事钉死，并且同时钉死**它没有顺手改变别的口径**：

1. 判据不变：仍然是 `bar.h > 针尖`（做空 `bar.l < 针尖`），不是收盘价变体；
2. 窗口是**时间量**（12 小时）：15m 上 48 根、5m 上 144 根 ——
   照抄「48 根」到 5m 就只剩 4 小时，会静默截断确认；
3. 没有 5m 数据时退回 15m，且**必须计数**（不许静默降级）；
4. 有 5m 数据时**只**在 5m 上判：窗口内没越过针尖 = 没确认，
   不许偷偷回 15m 再找一遍（那会变成一条隐形的第二判据）；
5. 确认落在桶内**最后一根** 5m 上时，成交不许被无理由推迟一根 15m
   （`fill_allowed` 的 `bar_ts > armed_ts` 是严格大于，传收盘会踩这个坑）；
6. 生产链路（plan_source）只从**时间戳**取 claim_ts，不再用下标推时间；
7. 同一条数据上，生产 `detect_long()` 与研究跑道给出的 confirm_ts 逐条相同。

★ 数据依赖 data/mp_klines.db（真实数据那几条用例）。缺库时整组 skip。
"""
from __future__ import annotations

import ast
import glob
import os
import statistics
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)
TOOLS = os.path.join(ROOT, "tools")
if TOOLS not in sys.path:
    sys.path.insert(0, TOOLS)

from ai_trader.trading import chan_pb_long as CH            # noqa: E402
from ai_trader.trading import multipin_plan as MP          # noqa: E402

DB = os.path.join(ROOT, "data", "mp_klines.db")
BAR15 = 900_000
BAR5 = 300_000

#: 5m 那根的收盘时刻 = 开盘 + 300s。用 multipin_plan 自己的换算表，别在测试里重算。
FINE_MS = MP.FINE_MS[5]


class _Series:
    """最小 MpinSeries 替身：只要 e144/e169 两列（entry_line_at 读 j-1）。"""

    def __init__(self, n, e144, e169):
        self.n = n
        self.e144 = [e144] * n
        self.e169 = [e169] * n
        self.bars = None


def _b(ts, o, h, l, c):
    return MP.Bar(int(ts), float(o), float(h), float(l), float(c), 0.0)


def _bars15(n, start=0):
    """n 根 15m（ts 从 start 起，900s 一根）。OHLC 都是平的，只有 ts 有意义。"""
    return [_b(start + k * BAR15, 100, 100.5, 99.5, 100) for k in range(n)]


def _fine5(offsets, wick_close, key, exc=()):
    """在 wick_close + offset 处造 5m K；exc 里的下标把 high 压到针尖之下。"""
    out = []
    for j, off in enumerate(offsets):
        high = (key - 0.5) if j in exc else (key + 0.5)
        out.append(_b(wick_close + off, high - 1, high, high - 2, high - 1))
    return out


def _prm(**kw):
    base = dict(confirm_window_h=12.0, confirm_bars=48, allow_short=True)
    base.update(kw)
    return MP.MpinParams(**base)


# ══════════════════════════════════════════ 1. 确认真的跑在 5m 上

def test_confirm_scans_five_minute_bars_not_fifteen():
    """针尖只在桶内第 2 根 5m 上被越过 → 确认必须落在**那根 5m** 上。"""
    bars = _bars15(6)
    i = 1
    wick_close = int(bars[i].ts) + BAR15
    key = float(bars[i].h) + 10.0            # 针尖远高于所有 15m high
    # 桶内三根 5m：第 0 根没越过、第 1 根越过
    fine = _fine5((0, BAR5, 2 * BAR5), wick_close, key, exc=(0,))
    # 15m 那一根（h 未超过 key）也"存在"，但判据在 5m 网格上
    hit = MP._confirm_index(bars, i, key, MP.SIDE_UP, _prm(),
                            fine5=fine, fine_ts=[int(b.ts) for b in fine])
    assert hit is not None, "5m 网格上越过了针尖，却没确认"
    assert hit.used_fine is True, "确认没有跑在 5m 网格上（退回 15m 了）"
    assert hit.bar_ts == wick_close + BAR5, "确认那根 5m 的开盘时刻不对"
    assert hit.confirm_ts == hit.bar_ts + FINE_MS, (
        "confirm_ts 必须是确认那根 5m 的**收盘**（事件时刻）")
    assert hit.bucket_ts == wick_close, "确认事件所在的 15m 桶取错了"
    assert hit.fine_i == 1
    assert hit.arm_i == 2, "arm_i 应是桶在 15m 序列里的下标"


def test_confirm_criterion_is_high_above_wick_not_close():
    """判据必须仍是 `bar.h > 针尖`：**收盘在针尖之下也算确认**。

    ★ 若是「5m 收盘 > 针尖」变体，这条会红。那个变体引入 5m 噪声，
      是另一条策略（用户 2026-12-15 明确不许换）。
    """
    bars = _bars15(6)
    i = 1
    wick_close = int(bars[i].ts) + BAR15
    key = 100.0
    # high = 101 > key，但 close = 99 < key（针根自己的 high 远低于 key）
    bars[i] = _b(int(bars[i].ts), 100.0, 100.2, 99.0, 100.0)
    fine = [_b(wick_close, 100.0, 101.0, 98.0, 99.0)]
    hit = MP._confirm_index(bars, i, key, MP.SIDE_UP, _prm(),
                            fine5=fine, fine_ts=[int(b.ts) for b in fine])
    assert hit is not None, (
        "high 越过针尖但收盘没有 → 没确认：判据被改成收盘价口径了")
    assert hit.bar_ts == wick_close

    # high == key（恰好相等）→ 不算越过（严格大于）
    fine_eq = [_b(wick_close, 100.0, 100.0, 98.0, 99.5)]
    assert MP._confirm_index(bars, i, key, MP.SIDE_UP, _prm(),
                             fine5=fine_eq,
                             fine_ts=[int(b.ts) for b in fine_eq]) is None, (
        "high 恰等于针尖也被判确认了 —— 判据必须是严格大于")


def test_confirm_window_is_twelve_hours_on_both_grids():
    """窗口是**时间量**：15m 48 根 = 5m 144 根 = 12 小时。"""
    p = _prm()
    assert MP.confirm_window_ms(p, BAR15) == 48 * BAR15, "15m 上不是 48 根"
    assert MP.confirm_window_ms(p, BAR5) == 144 * BAR5, "5m 上不是 144 根"
    assert MP.confirm_window_ms(p, BAR15) == MP.confirm_window_ms(p, BAR5), (
        "两条网格的窗口不是同一个时长 —— 换网格等于换窗口")

    # deprecated 兼容位：confirm_window_h=None 时才按根数解释
    p_old = _prm(confirm_window_h=None, confirm_bars=48)
    assert MP.confirm_window_ms(p_old, BAR15) == 48 * BAR15
    assert MP.confirm_window_ms(p_old, BAR5) == 48 * BAR5, (
        "deprecated 分支必须仍按「根数」解释（历史口径 A/B 用）")


def test_confirm_found_at_bar_120_which_four_hour_window_would_miss():
    """确认落在第 120 根 5m（= 10 小时）上：144 根窗口能找到，48 根找不到。

    ★ 这就是「按时间重定标」的实际动机：照抄 48 根到 5m 只剩 4 小时，
      实测 55 条信号里 9 条（16%）的确认落在 4~12 小时之间 → 被静默截断。
    """
    bars = _bars15(6)
    i = 1
    wick_close = int(bars[i].ts) + BAR15
    key = 100.0
    n = 150
    fine = [_b(wick_close + j * BAR5, 99.0, 99.5, 98.5, 99.0) for j in range(n)]
    fine[120] = _b(wick_close + 120 * BAR5, 99.0, 101.0, 98.5, 99.0)
    ts5 = [int(b.ts) for b in fine]

    got = MP._confirm_index(bars, i, key, MP.SIDE_UP, _prm(),
                            fine5=fine, fine_ts=ts5)
    assert got is not None and got.fine_i == 120, (
        "第 120 根 5m 的确认被窗口截断了（12 小时窗口应该覆盖 144 根）")

    # 窗口边缘：第 143 根（11h55m）在窗内、第 144 根（正好 12h）在窗外
    edge_in = [_b(wick_close + j * BAR5, 99.0, 99.5, 98.5, 99.0)
               for j in range(146)]
    edge_in[143] = _b(wick_close + 143 * BAR5, 99.0, 101.0, 98.5, 99.0)
    assert MP._confirm_index(bars, i, key, MP.SIDE_UP, _prm(), fine5=edge_in,
                             fine_ts=[int(b.ts) for b in edge_in]) is not None, (
        "第 143 根 5m（11h55m）必须在 12 小时窗口内")

    edge_out = [_b(wick_close + j * BAR5, 99.0, 99.5, 98.5, 99.0)
                for j in range(146)]
    edge_out[144] = _b(wick_close + 144 * BAR5, 99.0, 101.0, 98.5, 99.0)
    assert MP._confirm_index(bars, i, key, MP.SIDE_UP, _prm(), fine5=edge_out,
                             fine_ts=[int(b.ts) for b in edge_out]) is None, (
        "第 144 根 5m（正好 12h）在窗口外，却被判成确认了")


def test_confirm_never_uses_the_wick_bar_own_sub_bars():
    """针那根内部的 3 根 5m 一律不看（它们属于针自己的毛刺）。"""
    bars = _bars15(6)
    i = 1
    key = 100.0
    wick_close = int(bars[i].ts) + BAR15
    # 针内部（开盘 + 0/300/600s）就有 high > key 的 5m，但不得确认
    inside = [_b(int(bars[i].ts) + j * BAR5, 99.0, 101.0, 98.5, 99.0)
              for j in range(3)]
    assert MP._confirm_index(bars, i, key, MP.SIDE_UP, _prm(),
                             fine5=inside,
                             fine_ts=[int(b.ts) for b in inside]) is None, (
        "针那根内部的 5m 被当成确认了 —— 那属于针自己的毛刺")


# ══════════════════════════════════════════ 2. 降级必须留痕

def test_no_five_minute_data_falls_back_to_15m_and_counts():
    """没有 5m → 退回 15m（历史口径），且**必须**计数。"""
    bars = _bars15(8)
    i = 1
    key = 101.0                       # 高于 _bars15 的默认 high（100.5）
    bars[3] = _b(int(bars[3].ts), 99.0, 101.5, 98.0, 99.5)   # 第 3 根越过
    drop = {}
    hit = MP._confirm_index(bars, i, key, MP.SIDE_UP, _prm(), fine5=None,
                            drop=drop)
    assert hit is not None
    assert hit.used_fine is False and hit.fine_i == -1
    assert hit.bar_ts == int(bars[3].ts) and hit.bucket_ts == int(bars[3].ts)
    assert hit.arm_i == 3
    assert drop.get(MP.REJECT_CONFIRM_FALLBACK_15M) == 1, (
        "退回 15m 没有计数 —— 静默降级")

    # 与改造前的实现逐位一致（range(i+1, i+1+confirm_bars)）
    n = len(bars)
    for k in range(i + 1, min(i + 1 + 48, n)):
        if bars[k].h > key:
            assert k == hit.arm_i, "15m 降级路径与改造前的确认下标不一致"
            break


def test_five_minute_present_but_no_cross_does_not_fall_back():
    """有 5m 数据、但窗口内没越过 → 没确认。**不许**回 15m 再找一遍。

    ★ 若允许「5m 找不到就 15m 再找」，降级路径就成了一条隐形的第二判据：
      5m 数据有缺口时 15m 会替它确认，而日志里只看到「确认退回 15m」多了几次。
    """
    bars = _bars15(8)
    i = 1
    key = 101.0
    bars[3] = _b(int(bars[3].ts), 99.0, 101.5, 98.0, 99.5)    # 15m 会确认
    wick_close = int(bars[i].ts) + BAR15
    fine = [_b(wick_close + j * BAR5, 99.0, 99.5, 98.5, 99.0)
            for j in range(12)]                              # 5m 都没越过
    drop = {}
    assert MP._confirm_index(bars, i, key, MP.SIDE_UP, _prm(), fine5=fine,
                             fine_ts=[int(b.ts) for b in fine],
                             drop=drop) is None, (
        "5m 没越过却在 15m 上确认了 —— 退回路径变成了隐形第二判据")
    assert drop.get(MP.REJECT_CONFIRM_FALLBACK_15M, 0) == 0, (
        "这次根本没降级，却记了降级次数")


# ══════════════════════════════════════════ 3. 桶对齐 / 成交不被推迟

def test_bucket_alignment_uses_open_time():
    """`_bucket_of_bar_ts` 按**开盘**时刻对齐（不是收盘，且跨桶会差一根）。"""
    bucket = 10 * BAR15
    for off in (0, BAR5, 2 * BAR5):
        assert MP._bucket_of_bar_ts(bucket + off) == bucket
    # 对收盘取整的写法会把它算到下一个桶 —— 这里明确钉住开盘口径
    assert MP._bucket_of_bar_ts(bucket + 2 * BAR5 + FINE_MS) == bucket + BAR15, (
        "收盘时刻确实落在下一个桶（这正是必须用开盘对齐的原因）")


def test_confirm_in_last_sub_bar_does_not_delay_fill():
    """确认落在桶内**最后一根** 5m 时，成交仍必须是锚点 + 1（不许 +2）。

    ★ 坑在哪：`fill_anchor_ok` 要求 `bar_ts > armed_ts`（严格大于）。
      最后一根 5m 的**收盘** == 下一根 15m 的**开盘**，所以把「收盘」当
      armed_ts 就会把第一根可成交的 K 自己挡掉，白晚一根 15m。
    """
    from ai_trader.trading import thesis as T
    bars = _bars15(6)
    i = 1
    wick_close = int(bars[i].ts) + BAR15
    key = 100.0
    # 桶内最后一根（开盘 = 桶 + 600s）越过针尖，前两根没有
    fine = [_b(wick_close + 2 * BAR5, 99.0, 101.0, 98.5, 99.0)]
    hit = MP._confirm_index(bars, i, key, MP.SIDE_UP, _prm(), fine5=fine,
                            fine_ts=[int(b.ts) for b in fine])
    assert hit is not None and hit.bar_ts == wick_close + 2 * BAR5
    assert hit.confirm_ts == wick_close + BAR15, (
        "最后一根 5m 的收盘应当正好等于下一根 15m 的开盘")

    # 造一个「锚点 + 1 就成交」的样本
    anchor = hit.arm_i
    prm = _prm(ttl=6, fill_at_limit_price=True, entry_mode="ema144",
               require_valid_buy_point=False)
    line = MP.entry_line_at(_Series(len(bars), 100.0, 99.0), anchor + 1,
                            MP.SIDE_UP, prm, bars)
    assert line is not None
    bars[anchor + 1] = _b(int(bars[anchor + 1].ts), line + 1, line + 2,
                          line - 1, line + 0.5)     # low 触及挂单价
    got = MP._fill_scan(bars, _Series(len(bars), 100.0, 99.0), anchor,
                        MP.SIDE_UP, prm, armed_ts=int(hit.bar_ts))
    assert got is not None and got[0] == anchor + 1, (
        "确认落在最后一根 5m 时成交被推迟了一根 —— armed_ts 传成收盘了")

    # 反向取证：传收盘确实会把第一根挡掉（这是那个坑本身）
    got_close = MP._fill_scan(bars, _Series(len(bars), 100.0, 99.0), anchor,
                              MP.SIDE_UP, prm, armed_ts=int(hit.confirm_ts))
    assert got_close is None or got_close[0] > anchor + 1, (
        "把 armed_ts 传成确认收盘竟然没挡住第一根 —— 前提变了，复查这条测试")


# ══════════════════════════════════════════ 4. 生产链路只用时间戳

def test_plan_source_takes_claim_ts_from_timestamp():
    """plan_source 的 claim_ts 必须来自 `s.bucket_ts`（时间戳），不是下标。"""
    with open(os.path.join(ROOT, "ai_trader", "trading", "plan_source.py"),
              encoding="utf-8") as f:
        src = f.read()
    assert "claim_ts = int(s.bucket_ts)" in src, (
        "claim_ts 不是从时间戳取的（又回到用下标推时间了）")
    assert "claim_ts = int(bars[ci].ts)" not in src, (
        "plan_source 里还有「用下标去数组里取 ts」的写法")


def test_detect_wires_fill_anchor_to_confirm_bar_open():
    """detect() 必须把**确认那根 5m 的开盘**当作成交闸锚点（不是收盘）。

    ★ 为什么用 AST 而不只靠行为：把 armed_ts 传成「确认收盘」在行为上只在
      一种情形下暴露（确认落在桶内最后一根 5m），样本里未必都有；而这条
      接线本身可以静态钉死。行为侧由
      test_confirm_in_last_sub_bar_does_not_delay_fill 守着。
    """
    path = os.path.join(ROOT, "ai_trader", "trading", "multipin_plan.py")
    with open(path, encoding="utf-8") as f:
        tree = ast.parse(f.read())
    fn = None
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef) and node.name == "detect":
            fn = node
    assert fn is not None
    calls = [n for n in ast.walk(fn)
             if isinstance(n, ast.Call)
             and getattr(n.func, "id", None) == "_fill_scan"]
    assert len(calls) == 1, "detect 里 _fill_scan 的调用点不止一处"
    kw = {k.arg: k.value for k in calls[0].keywords}
    assert "armed_ts" in kw, (
        "detect 没有把 armed_ts 传给 _fill_scan —— 成交闸锚点退回了默认值")
    val = kw["armed_ts"]
    assert isinstance(val, ast.Call) and getattr(val.func, "id", None) == "int"
    inner = val.args[0]
    assert isinstance(inner, ast.Attribute) and inner.attr == "bar_ts", (
        "armed_ts 不是「确认那根的开盘」（bar_ts）：%s" % ast.dump(inner))


def test_signal_fields_separate_index_space_from_timestamps():
    """`MpinSignal` 上「下标」与「时间戳」必须同时存在且语义不重叠。"""
    flds = {f.name: f for f in __import__("dataclasses").fields(MP.MpinSignal)}
    for name in ("wick_ts", "confirm_bar_ts", "confirm_ts", "bucket_ts"):
        assert name in flds, "MpinSignal 缺时间戳字段 %r" % name
    for name in ("wick_i", "confirm_i", "fill_i"):
        assert name in flds, "MpinSignal 缺下标字段 %r（研究侧仍要用）" % name
    # 时间戳字段的默认值必须是 0（= 构造方没给），生产侧据此拒绝而不是猜
    for name in ("wick_ts", "confirm_bar_ts", "confirm_ts", "bucket_ts"):
        assert flds[name].default == 0, "%s 的默认值不是 0" % name


# ══════════════════════════════════════════ 5. 研究侧不许有第二份确认实现

#: `tools/` 里允许出现 `.h > key` / `.l < key` 的文件及其理由。
#: 它们都是**另一条已被取代的策略**的 v1 研究脚本，不是本策略的确认逻辑。
_TOOLS_CONFIRM_WHITELIST = {
    "bt_band_buy.py": "通道回踩 band-buy（v1 研究，2026-12-13 口径，非本策略）",
    "bt_wick_break.py": "影线突破（v1 研究，2026-12-13 口径，非本策略）",
}


def _cross_compare_count(text):
    """数**代码**里的「x.h > key / x.l < key」比较（docstring 不算）。

    ★ 用 AST 而不是文本匹配：tools/diag_period_invariance_1215.py 的模块
      docstring 里就写着「（bars[ci].h > key）」这句散文，文本匹配会误判。
    """
    hits = 0
    for node in ast.walk(ast.parse(text)):
        if not isinstance(node, ast.Compare) or len(node.ops) != 1:
            continue
        attr = getattr(node.left, "attr", None)
        if getattr(node.comparators[0], "id", None) != "key":
            continue
        op = node.ops[0]
        if attr == "h" and isinstance(op, ast.Gt):
            hits += 1
        elif attr == "l" and isinstance(op, ast.Lt):
            hits += 1
    return hits


def test_tools_has_no_second_confirm_implementation():
    """tools/ 里不许再抄一份「越过针尖」的判据（研究必须 import 生产的）。"""
    offenders = {}
    for path in sorted(glob.glob(os.path.join(TOOLS, "*.py"))):
        name = os.path.basename(path)
        with open(path, encoding="utf-8") as f:
            text = f.read()
        hits = _cross_compare_count(text)
        if hits:
            offenders[name] = hits
    unexpected = {k: v for k, v in offenders.items()
                  if k not in _TOOLS_CONFIRM_WHITELIST}
    assert not unexpected, (
        "tools/ 里出现了第二份确认判据（.h > key / .l < key）：%r —— "
        "研究侧必须 import 生产实现，不许另写一份" % unexpected)
    # 白名单若已失效（文件被删/改），这条提示来清掉它，避免白名单腐化成免罪符
    for name in _TOOLS_CONFIRM_WHITELIST:
        assert name in offenders or not os.path.exists(
            os.path.join(TOOLS, name)), "白名单里的 %s 已不存在" % name


# ══════════════════════════════════════════ 6. 真实数据：生产 ≡ 研究

pytest_db = pytest.mark.skipif(
    not os.path.exists(DB), reason="没有 data/mp_klines.db，真实数据用例跑不了")


@pytest.fixture(scope="module")
def real():
    """真实 15m + 5m，以及生产 `detect_long()` 的全部信号。"""
    import importlib.util
    spec = importlib.util.spec_from_file_location(
        "drill_for_confirm_1216", os.path.join(TOOLS, "drill_chan_pb_1215.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    b15 = mod.load_klines("15m")
    b5 = mod.load_klines("5m")
    return b15, b5, CH.detect_long(b15, fine5=b5,
                                   params=CH.production_params())


@pytest_db
def test_real_signals_all_confirm_on_five_minute_grid(real):
    """真实数据的每一条信号都必须：5m 确认、时间戳自洽、成交在锚点之后。"""
    b15, b5, sigs = real
    assert sigs, "真实数据上一条信号都没有 —— 口径可能整条断了"
    ts15 = [int(b.ts) for b in b15]
    for s in sigs:
        assert s.confirm_fine is True, (
            "有 5m 数据却走了 15m 降级：%s" % (s.wick_ts,))
        assert s.bucket_ts % BAR15 == 0, "bucket_ts 没对齐到 15m 开盘"
        assert s.bucket_ts <= s.confirm_bar_ts < s.bucket_ts + BAR15, (
            "确认那根 5m 不在它所属的 15m 桶内部：%r" % ((s.bucket_ts,
                                                          s.confirm_bar_ts),))
        assert s.confirm_ts == s.confirm_bar_ts + FINE_MS
        assert s.wick_ts < s.confirm_bar_ts, "确认早于针根收盘（前视）"
        assert ts15[int(s.confirm_i)] == s.bucket_ts, (
            "confirm_i（锚点下标）与 bucket_ts 指向不同的桶 —— "
            "「同一字段两个下标空间」已经发生")
        assert int(s.fill_i) > int(s.confirm_i), "成交根没有严格晚于锚点"


@pytest_db
def test_real_production_and_research_agree_on_confirm_ts(real):
    """生产 `detect_long()` 与研究直接调 `MP.detect()` 的 confirm_ts 逐条相同。"""
    b15, b5, sigs = real
    prm = CH.production_params()
    direct = MP.detect(b15, MP.SIDE_UP, prm, fine5=b5)
    assert len(direct) == len(sigs), (
        "生产与研究拿到的信号条数不同：%d vs %d" % (len(sigs), len(direct)))
    for a, b in zip(sigs, direct):
        assert int(a.confirm_ts) == int(b.confirm_ts), (
            "confirm_ts 不一致：%r != %r" % (a.confirm_ts, b.confirm_ts))
        assert int(a.bucket_ts) == int(b.bucket_ts)
        assert int(a.confirm_i) == int(b.confirm_i)
        assert int(a.fill_i) == int(b.fill_i)


@pytest_db
def test_real_confirm_is_observed_earlier_than_the_15m_grid(real):
    """5m 确认观测到事件的时刻，比 15m 网格早 0/5/10 分钟（无一是负数）。

    ★ 这条是这次改动的**真实收益**：事件被看见得更早，中位数 5 分钟。
      它**不**表示下单更早 —— 下单锚点仍是 15m 桶（见 plan_source 的
      「claim 时钟」说明），所以决策不变。
    """
    b15, b5, sigs = real
    leads = []
    for s in sigs:
        old_confirm_ts = int(s.bucket_ts) + BAR15   # 15m 网格承认它的时刻
        lead = (old_confirm_ts - int(s.confirm_ts)) // 60_000
        assert lead >= 0, "5m 确认居然比 15m 网格更晚（%d 分钟）" % lead
        assert lead % 5 == 0, "领先量不是 5 分钟的整数倍：%d" % lead
        leads.append(lead)
    assert max(leads) <= 10, "领先量超过一根 15m：%r" % (sorted(set(leads)),)
    assert statistics.median(leads) >= 0
    assert set(leads) <= {0, 5, 10}, "领先量出现意外取值：%r" % (sorted(set(leads)),)

# -*- coding: utf-8 -*-
"""「锚点桶收盘就挂出待成交计划」的钉子（2026-12-16）。

## 修的是什么

    改造前：`detect()` 只在**成交之后**才吐信号（`_fill_scan` 返回 None 就计数丢弃），
    而 `plan_source._chan_pb_plans()` 只收「确认桶 == 最后一根已收盘 15m」的信号。
    成交根恒晚于锚点桶 ⇒ 两条判据**互斥** ⇒ 生产每轮 0 条计划
    （实测统计：扫描总数 30 / 本根候选 0 / 非本根(已过期) 30），
    而研究跑道照样能给出 47 笔成交。**机会没丢，丢的是「把单挂出去」这一步**。

    改造后：锚点桶收盘那一轮就产出 `pending=True` 的**待成交候选**（未成交是正常
    状态，不是错误），`plan_source` 据此产出 Plan，挂单价按 `entry_line_at(ci + 1)`
    从**已收盘** 15m 重算（并逐位对账）。

## 这个文件钉住的五件事

    ① 锚点桶收盘那一轮**必须**产出计划（改造前是 0）
    ② 待成交计划**不携带假的 fill**：fill 相关字段全程为空/0，直到真的成交
    ③ `order_price` 只用**已收盘** 15m 的通道值（spy 记录每次 entry_line_at 的 k，
       并证明 `prefill_levels()` 在 ci 不是最后一根时直接抛）
    ④ 计划过期后互斥窗 `_chan_pb_busy_until_ts` **释放**（不是永久占位）
    ⑤ 同一个锚点不会重复挂单（下一轮不再产单）

## ★ 变异验证（手工，记录在此；不是自动化）

    下面三条变异都必须让本文件变红，还原后 `sha256` 逐字节一致：

      M1 把 detect() 的「bucket_ts == 最后一根已收盘 15m」判据去掉
         → ① 红（待成交候选根本不产出，计划数 0）
      M2 把 pending 换成伪造 fill（fill_i=ci+1 / fill_ts=bucket_ts+15m）
         → ② 红（fill 字段不再是 -1/0）
      M3 把 `prefill_levels()` 入口的 `ci != n - 1` 闸删掉
         → ③ 红（不再抛 ValueError，未收盘 15m 可被读）

    实测结果见 reports/prefill_plan_ab_1216.md。

## 数据依赖

    需要真实行情（data/mp_klines.db）的那几条单独 skip；互斥窗那几条用合成 K 线，
    不依赖数据库 —— 「没有行情」和「逻辑坏了」必须能分开看。
"""
from __future__ import annotations

import hashlib
import os
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from ai_trader.trading import chan_pb_long as CH                      # noqa: E402
from ai_trader.trading import multipin_plan as MP                     # noqa: E402
from ai_trader.trading import pending_plan as P                       # noqa: E402
from ai_trader.trading import plan_source as PS                       # noqa: E402
from ai_trader.trading import thesis as T                             # noqa: E402
from ai_trader.trading.multipin import Bar                            # noqa: E402

DB = os.path.join(ROOT, "data", "mp_klines.db")
BAR_MS = 900_000

#: 默认样本：2026-05-03 11:45（`tools/drill_chan_pb_1215.py` 的 DEFAULT_AT）。
#: 它的成交根恰好是锚点 + 1，所以 A 与 B 在这一笔上不可区分 ——
#: 这一条只用来钉「产单链路」，不用来测 A/B 的差。
AT_MS = 1777779900000

needs_db = pytest.mark.skipif(not os.path.exists(DB),
                              reason="没有 data/mp_klines.db，真实行情用例跳过")


def _src(path):
    with open(path, "r", encoding="utf-8") as f:
        return f.read()


MP_PATH = os.path.join(ROOT, "ai_trader", "trading", "multipin_plan.py")
PS_PATH = os.path.join(ROOT, "ai_trader", "trading", "plan_source.py")


# ══════════════════════════════════════════════════ 合成样本（不依赖行情库）

def _flat(n=400, px=100.0, start=1_700_000_000_000):
    """n 根收盘恒为 px 的 15m：e144=e169=px ⇒ band60 挂单价也 = px。

    ★ 振幅刻意给 ±1（不用 0）：`resolve_stop` 在止损距离为 0 时返回 None，
      而那条判据是「数据病态就拒绝」，不是「这条策略不交易」——
      拿全平的 K 线测会把「算不出价」和「逻辑坏了」混成一个红。
    """
    start = int(start) - (int(start) % BAR_MS)
    return [Bar(start + i * BAR_MS, px, px + 1.0, px - 1.0, px, 1.0)
            for i in range(n)]


def _pending_sig(bars, ci, entry_line=None, stop=90.0):
    """造一条**待成交**候选（字段形状与 detect() 的 pending 分支一致）。"""
    px = 100.0
    line = px if entry_line is None else float(entry_line)
    return MP.MpinSignal(
        kind=CH.KIND, side=MP.SIDE_UP,
        wick_i=ci - 3, confirm_i=ci,
        # ★ 待成交候选的成交事实必须**留空**（下面 ② 就在钉这一条）
        fill_i=-1, fill_ts=0,
        wick_ts=int(bars[ci - 3].ts),
        confirm_bar_ts=int(bars[ci].ts),
        confirm_ts=int(bars[ci].ts) + BAR_MS - 300_000,
        bucket_ts=int(bars[ci].ts),
        confirm_fine=True,
        entry=line, stop=float(stop), entry_line=line,
        e144=px, e169=px, stop_src="atr", risk_pct=10.0, gap_pct=0.0,
        pending=True)


def _one_round(monkeypatch, src, bars, sigs):
    """跑一轮 `plans()`，把探测器换成给定的信号集（其它分支保持真代码）。"""
    monkeypatch.setattr(CH, "detect_long", lambda *a, **k: list(sigs))
    ctx = P.PlanContext(bars15=list(bars), book=T.LineBook(),
                        bars_5m=[], windows=[])
    return src.plans(ctx=ctx)


def _chan(plans):
    return [p for p in plans if p.kind == CH.KIND]


# ══════════════════════════════════════════════════ ④ 互斥窗「过期即释放」

def test_计划过期后互斥窗释放(monkeypatch):
    """产出一笔后在 `ttl` 根 15m 内不再产出；**到点即释放**，不许永久占位。

    ★ 为什么这条重要：改造后每个锚点都会产单，若水位线不按时释放，
      后面本来能成交的信号会被「上一张已过期的单」压掉 —— 那不是互斥，
      是静默漏单。判据必须是 `claim_ts >= 上一笔 claim + ttl 根`。
    """
    prm = CH.production_params()
    ttl_ms = int(prm.ttl) * BAR_MS
    src = PS.PlanSource(trade_db="", shadow_db="")
    bars = _flat(400)
    first_ci = 399

    plans, stats = _one_round(monkeypatch, src, bars,
                              [_pending_sig(bars, first_ci)])
    assert len(_chan(plans)) == 1, "锚点桶收盘那一轮没产出计划：%r" % (stats,)
    claim1 = int(_chan(plans)[0].effective_claim_ts)
    assert claim1 == int(bars[first_ci].ts)
    assert int(src._chan_pb_busy_until_ts) == claim1 + ttl_ms, (
        "水位线不是「锚点 + ttl 根」：%r" % (src._chan_pb_busy_until_ts,))

    # --- 下一个锚点（行情多一根）：还在窗口内必须被挡住，且计数可见
    bars2 = _flat(400 + 1)
    ci2 = len(bars2) - 1
    sig2 = _pending_sig(bars2, ci2)
    claim2 = int(bars2[ci2].ts)
    src._chan_pb_busy_until_ts = claim2 + 1
    plans2, stats2 = _one_round(monkeypatch, src, bars2, [sig2])
    assert _chan(plans2) == [], "窗口未到点却产出了计划（互斥失效）"
    assert stats2.get("%s:占用中跳过" % CH.KIND) == 1, (
        "被互斥挡掉却没留计数（静默漏单）：%r" % (stats2,))

    # --- 到点（claim == 水位线）：必须释放
    src._chan_pb_busy_until_ts = claim2
    plans3, stats3 = _one_round(monkeypatch, src, bars2, [sig2])
    assert len(_chan(plans3)) == 1, (
        "计划已过期（claim 到点）却没释放水位线，后面的信号被静默压掉：%r"
        % (stats3,))


def test_同一锚点不会重复挂单(monkeypatch):
    """同一个锚点只产一次单：下一轮（锚点已过期）必须产 0 条。"""
    src = PS.PlanSource(trade_db="", shadow_db="")
    bars = _flat(400)
    ci = 399
    plans, _ = _one_round(monkeypatch, src, bars, [_pending_sig(bars, ci)])
    assert len(_chan(plans)) == 1

    # 下一轮：行情多一根，探测器仍把**旧锚点**那条吐出来（真实情况是它已过期）
    bars2 = _flat(401)
    plans2, stats2 = _one_round(monkeypatch, src, bars2,
                                [_pending_sig(bars, ci)])
    assert _chan(plans2) == [], "同一锚点被重复产单：%r" % (stats2,)
    assert stats2.get("%s:非本根(已过期)" % CH.KIND) == 1


# ══════════════════════════════════════════════════ ①②③ 真实行情

@pytest.fixture(scope="module")
def real():
    """真实行情 + 该锚点那一轮的**生产真实产出**（探测器不替身）。"""
    import importlib.util
    spec = importlib.util.spec_from_file_location(
        "drill_chan_pb_1215_prefill",
        os.path.join(ROOT, "tools", "drill_chan_pb_1215.py"))
    mod = importlib.util.module_from_spec(spec)
    sys.path.insert(0, os.path.join(ROOT, "tools"))
    spec.loader.exec_module(mod)
    b15 = mod.load_klines("15m")
    b5 = mod.load_klines("5m")
    ci = None
    for i, b in enumerate(b15):
        if int(b.ts) == int(AT_MS):
            ci = i
            break
    assert ci is not None, "行情里没有锚点 %d" % AT_MS
    ctx = P.PlanContext(bars15=b15[:ci + 1], book=T.LineBook(),
                        bars_5m=b5, windows=[])
    plans, stats = PS.PlanSource(trade_db="", shadow_db="").plans(ctx=ctx)
    return {"b15": b15, "b5": b5, "ci": ci, "plans": plans, "stats": stats,
            "drill": mod}


@needs_db
def test_锚点桶收盘那一轮必须产出计划(real):
    """① 改造前这一轮产出 0 条（统计是 扫描30 / 本根候选0 / 非本根30）。"""
    chan = _chan(real["plans"])
    assert len(chan) == 1, (
        "锚点桶收盘那一轮没产出 chan_pb 计划（统计 %r）"
        % ({k: v for k, v in real["stats"].items() if CH.KIND in k},))
    plan = chan[0]
    stats = real["stats"]
    assert stats.get("%s:待成交候选" % CH.KIND) == 1, (
        "待成交候选的计数没打出来（观测面上「在等成交」与「没信号」必须可区分）")
    assert stats.get("%s:本根候选却已成交" % CH.KIND) is None, (
        "本根候选被标成「已成交」—— 成交根恒晚于锚点，这条不该出现")
    assert int(plan.bar_ts) == int(real["b15"][real["ci"]].ts)
    assert int(plan.effective_claim_ts) == int(real["b15"][real["ci"]].ts)
    assert plan.stop_price < plan.order_price, "做多：止损必须在挂单价下方"
    ev = dict(plan.evidence or {})
    assert ev.get("pending") is True
    assert ev.get("stop_caliber") == "prefill_anchor", (
        "止损口径没标成锚点收盘口径（方案 A）")


@needs_db
def test_待成交计划不携带假的fill(real):
    """② 未成交是正常状态：fill 相关字段全程为空/0，直到 thesis 真的成交。

    ★ 这条是「不许把 fill_i 伪造出来」的钉子。伪造一个成交根会让下游
      （thesis 的锚点闸 / 回放 / 诊断）把它当成已经发生的事实。
    """
    plan = _chan(real["plans"])[0]
    ev = dict(plan.evidence or {})
    assert ev.get("pending") is True
    assert int(ev.get("fill_i") or 0) == -1, "待成交计划的 fill_i 不是 -1：%r" % (
        ev.get("fill_i"),)
    assert int(ev.get("fill_ts") or 0) == 0, "待成交计划的 fill_ts 不是 0：%r" % (
        ev.get("fill_ts"),)
    # 信号对象本身：-1 / 0 且 pending=True（三者必须一致）
    drill = real["drill"]
    sigs = CH.detect_long(real["b15"][:real["ci"] + 1], fine5=real["b5"])
    pend = [s for s in sigs if bool(s.pending)]
    assert len(pend) == 1, "截断到锚点后待成交候选数不是 1：%d" % len(pend)
    s = pend[0]
    assert int(s.fill_i) == -1 and int(s.fill_ts) == 0
    assert int(s.bucket_ts) == int(real["b15"][real["ci"]].ts)
    # Thesis 侧：还没成交，成交价必须是「未成交」而不是计划价
    th = P.to_thesis(plan, thesis_id=PS.PlanSource.plan_key(plan),
                     params=P.PendingParams())
    assert float(th.fill_price) == 0.0, (
        "thesis 还没成交却已经有成交价 %.4f" % th.fill_price)
    # 计划本身没有「成交」这个概念，价位只挂在 order/stop 上
    assert float(plan.order_price) > 0 and float(plan.stop_price) > 0
    assert int(plan.order_price) != int(s.fill_i), "把成交根写进价格字段了"


@needs_db
def test_挂单价只用已收盘15m的通道值(real, monkeypatch):
    """③ `order_price` 只能用**已收盘** 15m 的通道值。

    做法是 spy：把 `MP.entry_line_at` 换成记录器（内部仍调真函数），
    然后看产单那一侧的每次调用 ——
      · 每次调用的 k 都满足 `k - 1 <= 最后一根已收盘下标`；
      · 产单那一次必须是 `k == ci + 1`（研究对象 j = ci+1 那一根）。
    """
    calls = []
    orig = MP.entry_line_at

    def spy(series, k, side, params, bars=None):
        bs = bars if bars is not None else series.bars
        calls.append({"k": int(k), "n": len(bs),
                      "last_ts": int(bs[-1].ts)})
        return orig(series, k, side, params, bars)

    monkeypatch.setattr(MP, "entry_line_at", spy)
    b15, b5, ci = real["b15"], real["b5"], real["ci"]
    ctx = P.PlanContext(bars15=b15[:ci + 1], book=T.LineBook(),
                        bars_5m=b5, windows=[])
    plans, _stats = PS.PlanSource(trade_db="", shadow_db="").plans(ctx=ctx)
    assert len(_chan(plans)) == 1
    assert calls, "产单侧一次都没调 entry_line_at —— 挂单价是抄来的，不是算的"
    for c in calls:
        # 每条调用都只用到 k-1 及更早（entry_line_at 的语义：k 是准备成交的那根）
        assert c["k"] - 1 <= c["n"] - 1, (
            "entry_line_at 用了未收盘的下标：k=%d / n=%d" % (c["k"], c["n"]))
        # 而产单侧拿到的 bars 必须止于锚点（= 最后一根已收盘 15m）
        assert c["n"] == ci + 1, (
            "产单侧喂给 entry_line_at 的序列不止到锚点：n=%d / ci+1=%d"
            % (c["n"], ci + 1))
        assert c["last_ts"] == int(b15[ci].ts)
    assert any(c["k"] == ci + 1 for c in calls), (
        "产单侧没有用 k = ci + 1 重算挂单价：%r" % (calls,))


def test_prefill_levels拒绝未收盘的锚点():
    """③ 的**结构性**那一半：函数入口就拒绝「ci 不是最后一根」。

    把闸做在函数上，而不是期望每个调用方都记得先截断 —— 后者迟早漏一个。
    """
    bars = _flat(400)
    prm = CH.production_params()
    series = MP.MpinSeries.build(bars, prm)
    # 正常：ci 是最后一根
    assert MP.prefill_levels(bars, series, 399, MP.SIDE_UP, prm) is not None
    # ci 早一格：序列里还有一根「未收盘」（这里用「还有更晚的 K」等价表达）
    with pytest.raises(ValueError):
        MP.prefill_levels(bars, series, 398, MP.SIDE_UP, prm)


def test_源码里没有伪造fill的写法():
    """② 的静态那一半：detect 的待成交分支不许写一个非负的 fill_i。

    ★ 只钉这一条是因为它是**唯一**能造出假成交的入口：`MpinSignal.fill_i`
      在别处都是「已成交」的事实，只有这里的构造是新的。
    """
    src = _src(MP_PATH)
    i = src.find("pending = prefill_levels(")
    assert i > 0, "找不到 detect() 里待成交候选的构造点（改动被挪走了？）"
    seg = src[i:i + 4000]
    stop = seg.find("continue")
    seg = seg[:stop if stop > 0 else len(seg)]
    assert "fill_i=-1" in seg, "待成交分支没有把 fill_i 显式写成 -1"
    assert "fill_ts=0" in seg, "待成交分支没有把 fill_ts 显式写成 0"
    for bad in ("fill_i=ci", "fill_i=ci + 1", "fill_i=ci +",
                "fill_i=n - 1", "fill_ts=int(cfm"):
        assert bad not in seg, "待成交分支出现了伪造的成交事实：%r" % (bad,)
    assert "pending=True" in seg


def test_plan_source用真通道值重算挂单价_静态():
    """③ 的产单侧：`_chan_pb_plans` 里对待成交候选必须调 entry_line_at(ci+1)。"""
    src = _src(PS_PATH)
    tree = __import__("ast").parse(src)
    fn = None
    for node in __import__("ast").walk(tree):
        if (isinstance(node, __import__("ast").FunctionDef)
                and node.name == "_chan_pb_plans"):
            fn = node
    assert fn is not None
    seg = __import__("ast").get_source_segment(src, fn) or ""
    assert "entry_line_at(_series, ci + 1" in seg, (
        "产单侧没有用 entry_line_at(series, ci + 1) 重算挂单价")
    assert "ci != last" in seg, "产单侧缺「锚点必须是最后一根已收盘 15m」那道闸"
    assert "挂单价与信号不一致" in seg, "挂单价没有与信号对账（分叉会静默挂错价）"

# -*- coding: utf-8 -*-
"""成交判定收口成「唯一实现」的行为快照（2026-12-15）。

守的是什么
----------
`thesis.run()` 里那句「这一根**能不能**成交、成交在什么价」是全系统的成交口径。
它以前是**三段各写一遍**的实现：

    ① 挂单锚点闸（`thesis.py` 里的 `sb_ts <= armed_at_sub_ts` / `ts <= armed_bar_ts`）
    ② 方向触发（`Thesis.fill_condition()`：`bar.l <= order_price` / `bar.h >= order_price`）
    ③ 成交价（`_entry_ref_price()`：跳空时取 `min/max(bar.o, order_price)`）

而研究侧 `tools/bt_multipin.py` 又抄了一份 ①②③。抄的那份**漏了 ①**（从确认根
自己开始扫），于是「成交根 == 确认根」的那批信号在回测里可成交、在生产里永远
不成交 —— 29 条候选研究侧 29 笔可成交、生产侧只有 19 笔，差的那 10 笔里有一笔
是 +1525U。

本文件在 2026-12-15 那次抽取**之前**录下基线，逐条记下

    fill_bar_ts / fill_px / 每一根 15m 的状态 / 全部状态转移 /
    最终 exit_reason / exit_price / 持仓根数 / 终态

抽取后必须**逐位一致**。所以它同时是那次重构的安全网，和「这条策略的成交/出场
分布长什么样」的可核对底稿。

★★ 2026-12-16 重录（候选集与止损口径同时换了，旧基线已不适用）

    旧基线 = 29 条「`fill_i == confirm_i`」的候选。那个子集冻结的是**前视口径**：
    挂单价按成交根算、生产只收「成交根 == 确认根」。2026-12-15 删掉那对前视后
    `fill_i > confirm_i` 成了常态，2026-12-16 又把产单时刻提前到**锚点桶收盘**
    （待成交候选），于是：
      · 候选集 = `detect_long` 的**全部 47 笔**成交信号（不是子集）；
      · 止损与通道线 = **方案 A**（锚点桶收盘时算定，生产真正挂出去的那套），
        不再是研究跑道的成交根口径（方案 B）。两者的逐笔差见
        `reports/prefill_plan_ab_1216.md`。
    **断言一条都没放宽**：条数精确相等，47 条的每一根状态与每一次转移逐位比对。

★ 快照怎么录的（可复现，一条命令）

    python tools/drill_chan_pb_1215.py --record-snapshot \
        tests/fixtures/fill_caliber_snapshot_1215.json

    （一条候选要跑一次 run() 加一次逐根 step()，全程约 20 分钟；
      可加 --snapshot-skip/--snapshot-limit 分块录再拼，拼的时候只拼 json、
      每个数都出自它自己那一次真实运行。）

    行情：data/mp_klines.db 的 15m（74082 根）+ 5m（222666 根），只读
    产单：plan_source.plans()（`_chan_pb_plans` 分支）→ pending_plan.to_thesis()
    推进：thesis.run(trace=True) 一次跑完，start_at=确认根下标，
          entry_bars=截至 ci+260 根的 5m，chan_band=engine._pending_chan_band_fn
    ★ 录制时同时用**逐根 step() + pending 库往返**（生产增量口径）跑了一遍，
      两条路的 transitions 与成交时刻/价逐条一致 —— 基线文件里
      `step_agrees: true` 就是这条证据（47/47）。
      「step ≡ run」是本仓的硬不变式，所以这里用 run() 录快照不是偷懒。

★ 这份快照**故意不钉文案**：transitions 只存 [bar_ts, from, to]，不存 reason
  的散文（改一句提示语不该让测试变红）。出场原因存的是**标识符**
  （`chan_break_low_stop` / `chan_effective_break` / `chan_time_horizon` / `stop`），
  那是行为本身。

★ 数据依赖 data/mp_klines.db。缺库时整组 skip（不 fail —— 「没有行情」和
  「成交口径变了」是两件事）。
"""
from __future__ import annotations

import bisect
import importlib.util
import io
import json
import os
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from ai_trader.trading import thesis as T                       # noqa: E402
from ai_trader.trading.engine import DecisionEngine             # noqa: E402

FIXTURE = os.path.join(ROOT, "tests", "fixtures",
                       "fill_caliber_snapshot_1215.json")
DB = os.path.join(ROOT, "data", "mp_klines.db")
_DRILL_PATH = os.path.join(ROOT, "tools", "drill_chan_pb_1215.py")


def _load_drill():
    spec = importlib.util.spec_from_file_location("drill_chan_pb_1215_snap",
                                                  _DRILL_PATH)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


pytestmark = pytest.mark.skipif(
    not (os.path.exists(DB) and os.path.exists(FIXTURE)
         and os.path.exists(_DRILL_PATH)),
    reason="缺 data/mp_klines.db / fixtures / tools/drill_chan_pb_1215.py，"
           "成交口径快照跑不起来")

D = _load_drill()

with io.open(FIXTURE, encoding="utf-8") as _fh:
    _DOC = json.load(_fh)

_CANDIDATES = _DOC["candidates"]
_IDS = [c["at"] for c in _CANDIDATES]

#: 逐条要逐位一致的字段
_FIELDS = ("fill_ts", "fill_px", "exit_ts", "exit_reason", "exit_price",
           "held", "final_state", "states", "transitions")


# ══════════════════════════════════════════════════════ 重放（生产口径）

@pytest.fixture(scope="module")
def bars():
    """真实 K 线（只读）。整个模块只读一次库。"""
    b15 = D.load_klines("15m")
    b5 = D.load_klines("5m")
    return b15, b5, [b.ts for b in b5]


def _replay(rec, bars):
    """按快照里固化的输入，把状态机重放一遍，返回与快照同形的结果。

    ★ 输入全部来自快照：Thesis 的 29 个字段、确认根下标。
      行情与通道回调是**现算**的（`_pending_chan_band_fn` 是生产那个回调，
      不是这里另写一份 EMA）—— 所以这一条同时守着「通道重算价没漂」。
    """
    b15, b5, t5 = bars
    th = T.Thesis(**rec["thesis"])
    ci = int(rec["confirm_i"])
    end = min(len(b15), ci + D.MAX_BARS)
    band_fn = DecisionEngine._pending_chan_band_fn(b15[:end])
    hi = bisect.bisect_right(t5, int(b15[end - 1].ts) + D.BAR_MS - 1)
    res = T.run(th, b15[:end], T.LineBook(), entry_bars=b5[:hi],
                chan_band=band_fn, start_at=ci, trace=True)

    fills = [t for t in res.transitions if t.to_state == T.FILLED]
    terms = [t for t in res.transitions if t.to_state in T.TERMINAL_STATES]
    closes = [a for a in res.actions if str(getattr(a, "kind", "")) == "close"]
    fill_ts = int(fills[0].bar_ts) if fills else 0
    exit_ts = int(terms[-1].bar_ts) if terms else 0
    return {
        "fill_ts": fill_ts,
        "fill_px": (float((fills[0].evidence or {}).get("order_price") or 0.0)
                    if fills else 0.0),
        "exit_ts": exit_ts,
        "exit_reason": str(closes[0].reason) if closes else "",
        "exit_price": float(closes[0].price) if closes else 0.0,
        "final_state": str(res.state),
        "held": ((exit_ts - (fill_ts // D.BAR_MS) * D.BAR_MS) // D.BAR_MS
                 if fill_ts else 0),
        "states": [[int(r["bar_ts"]), str(r["state"])] for r in res.trace],
        "transitions": [[int(t.bar_ts), str(t.from_state), str(t.to_state)]
                        for t in res.transitions],
        "_res": res,
    }


# ══════════════════════════════════════════════════════ 0. 基线本身

def test_基线是47条候选且录制时step与run一致():
    """快照的完整性：47 条、全部 step_agrees、全部出自真库。

    ★★ 2026-12-16：候选数从 29 改成 **47**，不是放宽、是换了候选集的定义。
      旧 29 = `detect_long` 的 55 条里「`fill_i == confirm_i`」的那批 ——
      那个子集来自改造前的前视口径（挂单价按成交根算 + 生产只收
      「成交根 == 确认根」）。那对前视在 2026-12-15 删掉之后 `fill_i > confirm_i`
      是常态，29 这个数字就再也表达不了「生产会产单的那批」。
      新候选集 = **全部 47 笔成交信号**，每笔用产单侧当轮真实产出那条计划
      （方案 A：止损/通道线在锚点桶收盘时算定）推进。
      断言一条都没松：条数精确相等、每条的每一根状态与每一次转移仍逐位比对。

    ★ 为什么这条也要测：如果哪天有人把 fixture 删了几条、或者录的时候
      step 和 run 就不一致，后面 47 条逐位比对就变成了「和一份坏底稿比」。
    """
    assert _DOC["schema"] == 1
    assert len(_CANDIDATES) == 47, (
        "候选数不是 47：%d（detect_long 的全部成交信号）"
        % len(_CANDIDATES))
    bad = [c["at"] for c in _CANDIDATES if not c["step_agrees"]]
    assert not bad, "录制时 step() 与 run() 就不一致的候选：%r" % (bad,)
    assert _DOC["source"]["candidates"] == 47
    assert _DOC["source"]["signals"] == 47
    # 每条都必须有成交事实或明确的终态，不许有「什么都没发生」
    for c in _CANDIDATES:
        assert c["final_state"] in T.TERMINAL_STATES, (
            "%s 录制时没进终态：%r" % (c["at"], c["final_state"]))
        if c["fill_ts"]:
            assert c["fill_px"] > 0 and c["exit_ts"] >= c["fill_ts"]


# ══════════════════════════════════════════════════════ 1. 逐条行为一致

@pytest.mark.parametrize("rec", _CANDIDATES, ids=_IDS)
def test_逐条行为与基线逐位一致(rec, bars):
    """29 条候选的成交根 / 成交价 / 每根状态 / 转移 / 出场，必须与基线逐位相同。

    ★ 这条是「抽取 fill 判定」的安全网：抽错了会在这里红，不会在报告里红。
    """
    got = _replay(rec, bars)
    diff = []
    for k in _FIELDS:
        if k in ("fill_px", "exit_price"):
            if abs(got[k] - rec[k]) > 1e-9:
                diff.append("%s: 现在=%.10f 基线=%.10f" % (k, got[k], rec[k]))
        elif got[k] != rec[k]:
            if k in ("states", "transitions"):
                n = min(len(got[k]), len(rec[k]))
                first = next((i for i in range(n) if got[k][i] != rec[k][i]), n)
                diff.append("%s: 第 %d 项起不同（现在 %d 项 / 基线 %d 项）"
                            " 现在=%r 基线=%r"
                            % (k, first, len(got[k]), len(rec[k]),
                               got[k][first:first + 1], rec[k][first:first + 1]))
            else:
                diff.append("%s: 现在=%r 基线=%r" % (k, got[k], rec[k]))
    assert not diff, ("%s 的成交口径变了（抽取必须是纯提取，逐位不变）：\n  %s"
                      % (rec["at"], "\n  ".join(diff)))


@pytest.mark.parametrize("rec", _CANDIDATES, ids=_IDS)
def test_成交根必须严格晚于挂单锚点(rec, bars):
    """因果不变量：成交根的时间戳 **严格大于** 挂单那根（`bar_ts <= armed_ts` 不算）。

    ★ 这就是本轮修的那个 bug 的形状：研究侧从**确认根自己**开始判成交，
      等于把「收盘之后才知道的挂单价」拿去成交「收盘之前的价格」。
      生产侧一直是对的（严格晚于），研究侧漏了这一条。
      这里把它钉成不变量：只要有一笔在挂单那根或更早成交，就是偷了未来。
    """
    res = _replay(rec, bars)["_res"]
    armed_ts = None
    fills = 0
    for tr in res.transitions:
        if tr.to_state == T.ARMED:
            armed_ts = int(tr.bar_ts)
        elif tr.to_state == T.FILLED and tr.from_state != T.FILLED:
            # ★ 只数**进入** FILLED 的那一次。持仓期里 `FILLED -> FILLED`
            #   是 chan_pb 的标记转移（破位待确认 / 认错窗口关闭 / 把止损
            #   改挂到成交当根的最低点），不是第二次成交。
            fills += 1
            assert armed_ts is not None, (
                "%s：先成交后挂单 —— 状态机顺序错了" % rec["at"])
            assert int(tr.bar_ts) > armed_ts, (
                "%s：成交根 %s 不晚于挂单锚点 %r —— 拿收盘后才知道的挂单价"
                "去成交收盘前的价格（偷未来）"
                % (rec["at"], tr.bar_ts, armed_ts))
    assert fills == (1 if rec["fill_ts"] else 0), (
        "%s：进入 FILLED 的次数 %d 与基线成交事实（fill_ts=%r）不符"
        % (rec["at"], fills, rec["fill_ts"]))


# ══════════════════════════════════════════════════════ 1b. 口径本身（逐条对账）
#
# ★ 为什么这一组**必须**存在（它是变异 A 的探测器）：
#   上面 29 条真人真事的快照对「挂单锚点闸」其实**不敏感** —— 实测这 29 条
#   候选的成交全部落在严格更晚的 15m 根上（一条也没有在锚点那根成交），
#   所以把 `fill_anchor_ok()` 改成 return True，快照仍然是绿的。
#   那不能算「闸是对的」，只说明这批数据没走到那条路（未执行路径）。
#   所以这里把三段口径的**每一条**都单独钉一遍：删掉任何一段都必须红。

#: (side, order_type, price, bar_o, bar_h, bar_l) -> 期望成交价 / None
_CASES = [
    # ---- ① 挂单锚点闸：bar_ts <= armed_ts 一律不成交 ----
    ("锚点同根（bar_ts == armed_ts）", ("buy", "LIMIT", 100.0, 99, 101, 98),
     2000, None),
    ("锚点之前", ("buy", "LIMIT", 100.0, 99, 101, 98), 1999, None),
    ("锚点下一根", ("buy", "LIMIT", 100.0, 99, 101, 98), 2001, 99.0),
    # ---- ② 方向触发 + ③ 成交价：四个组合 ----
    # UP+LIMIT（回落买）：看 low；盘中触及 → 挂单价 100
    ("up+limit 触及", ("buy", "LIMIT", 100.0, 101, 102, 99), 2001, 100.0),
    # UP+LIMIT 跳空低开：open 98 已在挂单价下方 → 按 open 成交（更好的成交也照算）
    ("up+limit 跳空低开", ("buy", "LIMIT", 100.0, 98, 99, 97), 2001, 98.0),
    # UP+LIMIT 没走到（最低价 100.5）
    ("up+limit 未触及", ("buy", "LIMIT", 100.0, 101, 102, 100.5), 2001, None),
    # ---- 做空两格（2026-12-17 修复：旧式把卖单取价弄反了）----
    #
    #   旧式 `lo if ((side == "buy") == bool(falls)) else hi` 里 `side` 项多余：
    #   `falls` 已由 (方向, 订单类型) 唯一决定 —— 对 buy 恰好对、对 sell 两格反了：
    #     · DOWN+LIMIT（反弹卖）：旧式给 min（开盘在挂单价下方时按 open 记，
    #       现实是挂单价；开盘在挂单价上方时取挂单价，现实是开盘价）→ 两向都错
    #     · DOWN+STOP（跌破追空）：旧式给 max（开盘在挂单价上方时按 open 记，
    #       现实是挂单价）→ 对做空乐观
    #   现式 `lo if bool(falls) else hi`：往下成交取 min、往上取 max。
    #   只影响 `fill_allowed()` 的返回值（目前仅当 bool 用）与 `_entry_ref_price()`
    #   （成交当根惊喜K / 棘轮基准）；生产记账成交价 = 挂单价不受影响。
    # DOWN+LIMIT（反弹卖）→ 往上成交：看 high；跳空高开按 open（更优也照算）
    ("down+limit 触及", ("sell", "LIMIT", 100.0, 99, 101, 98),
     2001, 100.0),
    ("down+limit 跳空高开", ("sell", "LIMIT", 100.0, 103, 104, 102),
     2001, 103.0),
    # UP+STOP（涨破追多）→ 往上成交：看 high；跳空高开按 open（更差也照算）
    ("up+stop 涨破", ("buy", "STOP", 100.0, 99, 101, 98), 2001, 100.0),
    ("up+stop 跳空高开", ("buy", "STOP", 100.0, 104, 105, 103), 2001, 104.0),
    # DOWN+STOP（跌破追空）→ 往下成交：看 low；跳空低开按 open（更差也照算）
    ("down+stop 跌破", ("sell", "STOP", 100.0, 101, 102, 99),
     2001, 100.0),
    ("down+stop 跳空低开", ("sell", "STOP", 100.0, 97, 98, 96), 2001, 97.0),
]

_ARMED_TS = 2000


@pytest.mark.parametrize("name,args,bar_ts,expect", _CASES,
                         ids=[c[0] for c in _CASES])
def test_口径逐条对账(name, args, bar_ts, expect):
    """成交判定的三段语义，一条一条钉死（与抽取前那两段代码逐位一致）。"""
    side, order_type, price, o, h, l = args
    got = T.fill_allowed(side, order_type, price, _ARMED_TS, bar_ts,
                         float(o), float(h), float(l))
    assert got == expect, "%s：fill_allowed 返回 %r，应为 %r" % (name, got, expect)


def test_口径_没有锚点时只判价格():
    """`armed_ts=None` = 老调用方/极老行没有锚点 → 不判锚点闸，其余照判。"""
    assert T.fill_allowed("buy", "LIMIT", 100.0, None, 2000,
                          99.0, 101.0, 98.0) == 99.0
    assert T.fill_allowed("buy", "LIMIT", 100.0, None, 2000,
                          101.0, 102.0, 100.5) is None


def test_口径_成交价与入场锚点公式不漂():
    """`fill_allowed()` 的成交价 == `_entry_ref_price()` 的基准价。

    ★ 两处都在算「这一根实际成交在什么价」：一处给研究侧记账，一处给
      惊喜K线/棘轮的基准。公式漂开时两边都不报错，只是同一条成交在回测里
      和状态机里是两个价 —— 所以这里直接断言它们是同一个数（四个组合都验）。
    """
    for (side, order_type), (o, h, l, c) in (
            (("buy", "LIMIT"), (101.0, 102.0, 99.0, 100.5)),
            (("buy", "STOP"), (98.0, 101.0, 97.0, 100.5)),
            (("sell", "LIMIT"), (99.0, 101.0, 98.0, 99.5)),
            (("sell", "STOP"), (101.0, 102.0, 99.0, 100.5))):
        filled = T.fill_allowed(side, order_type, 100.0, _ARMED_TS, 2001,
                                o, h, l)
        assert filled is not None, "%s/%s 应当成交" % (side, order_type)
        th = T.Thesis(thesis_id="x", kind="k",
                      direction=T._direction_of_side(side),
                      order_price=100.0, stop_price=95.0, target_price=0.0,
                      order_type=order_type)
        bar_obj = type("B", (), {"o": o, "h": h, "l": l, "c": c})()
        want = T._entry_ref_price(th, bar_obj)
        assert abs(filled - want) < 1e-9, (
            "%s/%s：fill_allowed 给出 %.6f，_entry_ref_price 给出 %.6f ——"
            " 成交价公式出现了第二份实现"
            % (side, order_type, filled, want))


def test_口径_方向与下单侧的映射只有一张表():
    assert T.side_of_direction(T.UP) == "buy"
    assert T.side_of_direction(T.DOWN) == "sell"
    with pytest.raises(ValueError):
        T.side_of_direction("long")
    with pytest.raises(ValueError):
        T.fill_allowed("long", "LIMIT", 100.0, None, 2000, 99, 101, 98)


# ══════════════════════════════════════════════════════ 2. 产单侧没被改坏

def test_产单链路仍产出快照里那份计划与预期(bars):
    """`plan_source.plans()` + `to_thesis()` 必须还原快照里固化的输入。

    ★ 快照把 plan/thesis 的字段固化下来是为了让逐条比对不受产单侧改动影响；
      但「固化」不等于「冻结」—— 这一条负责证明产单链路本身没漂：
      同一个确认根、同一段行情，产出的挂单价 / 止损 / 通道线 / claim 时刻
      必须与录制那天是同一个数。
    """
    from ai_trader.trading import pending_plan as P
    from ai_trader.trading import plan_source as PS
    from ai_trader.trading import chan_pb_long as CH

    rec = _CANDIDATES[0]
    b15, b5, _t5 = bars
    ci = int(rec["confirm_i"])
    ctx = P.PlanContext(bars15=b15[:ci + 1], book=T.LineBook(),
                        bars_5m=b5, windows=[])
    plans, stats = PS.PlanSource(trade_db="", shadow_db="").plans(ctx=ctx)
    chan = [p for p in plans if p.kind == CH.KIND]
    assert len(chan) == 1, (
        "%s 的 chan_pb 计划数不是 1（统计见 %r）" % (rec["at"], stats))
    plan = chan[0]
    assert int(plan.bar_index) == ci
    # ★★ 2026-12-16：比的是 `bucket_ts`（确认事件所在的 15m 桶 = 计划的锚点），
    #   不是 `confirm_ts`（5m 确认事件的**收盘**时刻）。改造前两者相等，
    #   因为确认还跑在 15m 上；确认改到 5m 之后它们必然差 5~15 分钟。
    #   计划的 bar_ts 定义没变（= 下单锚点那根 15m 的开盘时刻），只是不再等于
    #   `confirm_ts` 了。
    assert int(rec["bucket_ts"]) == int(rec["plan"]["bar_ts"])
    assert int(plan.bar_ts) == int(rec["bucket_ts"])
    assert int(plan.effective_claim_ts) == int(rec["plan"]["claim_ts"])
    assert abs(float(plan.order_price)
               - float(rec["plan_prices"]["order_price"])) < 1e-6, (
        "挂单价变了：%.6f != %.6f"
        % (plan.order_price, rec["plan_prices"]["order_price"]))
    assert abs(float(plan.stop_price)
               - float(rec["plan_prices"]["stop_price"])) < 1e-6
    th = P.to_thesis(plan, thesis_id=PS.PlanSource.plan_key(plan),
                     params=P.PendingParams())
    want = rec["thesis"]
    for k in ("kind", "direction", "order_type", "horizon_min", "chan_level",
              "chan_exit_mode", "chan_horizon_bars", "invalid_close_price",
              "family"):
        assert getattr(th, k) == want[k], "%s 变了：%r != %r" % (
            k, getattr(th, k), want[k])
    for k in ("order_price", "stop_price", "target_price"):
        assert abs(float(getattr(th, k)) - float(want[k])) < 1e-9

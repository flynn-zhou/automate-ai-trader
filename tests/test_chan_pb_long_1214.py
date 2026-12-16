# -*- coding: utf-8 -*-
"""「15m回调通道多」生产形态的口径测试（2026-12-14）。

这条策略是 `multipin_plan`（MPIN）的**只做多**生产版，参数来自 2026-12-14 收敛的
那一组（107 笔 / 净 +0.4285% / t=1.68；拆方向 做多 +0.851% vs 做空 −0.002%）。

本文件钉四件事：
  1. kind 的字符串（用户指定「15m回调通道多」，且 `pending_plan.KIND_CHAN_PB`
     必须与 `chan_pb_long.KIND` 同一个值 —— 两处漂移会让按 kind 的规则静默失效）；
  2. 参数**冻结**：训好的那 30 个值逐项钉死，谁「顺手调一下」这里就红；
  3. **只做多**：下跌序列不许出信号；`allow_short=False` 时探测做空必须抛
     （返回空列表会把「方向写反」伪装成「没信号」）；
  4. 接线：启用白名单 / 仓位系数 / 公共止盈豁免 / 连亏阈值。

★ 另外两条「诚实性」守门：
  · `chan_pb_long` 必须是纯计算（无 I/O、无全局可变状态）；
  · `plan_source` 的产单适配器**已接线**（2026-12-14 T265）：`plans()` 里有
    调用点、只由 `CHAN_PB_ENABLED` 决定出不出单。★ 但**执行侧还没接上**
    这套出场（5m 三根确认 / low_stop 括号单 / 48h 上限），所以目前只落地了
    「挂限价单 + 结构化止损」那一半 —— 见 `plan_source._chan_pb_plans` 的注释。
    `test_plan_source_adapter_is_wired` 钉这个状态，改动时必须连它一起改。
"""
import ast
import inspect
import os
import sqlite3
import sys
import textwrap

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from ai_trader.trading.multipin import Bar  # noqa: E402
from ai_trader.trading import multipin_plan as MP  # noqa: E402
from ai_trader.trading import chan_pb_long as CH  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DB = os.path.join(ROOT, "data", "mp_klines.db")

#: 15m 一根的毫秒数
BAR_MS = 900_000


def _declining(n=420, start=50000.0, step=8.0):
    """一段**明显下跌**的 15m 序列（每根都是阴线，影线很短、不是针）。

    用来证明「只做多」不是嘴上说说：这种行情里 ema20/50 整组在通道之下，
    做多前提不成立，`detect_long` 必须一根都不出。
    """
    out = []
    px = float(start)
    ts = 1_700_000_000_000
    for i in range(int(n)):
        o = px
        c = px - float(step)
        out.append(Bar(ts=ts + i * BAR_MS, o=o, h=o + 2.0, l=c - 2.0, c=c, v=0.0))
        px = c
    return out


def _real_bars(limit=2500):
    """真实 15m K 线的**尾部若干根**（库不存在时整条跳过，与既有测试一致）。"""
    if not os.path.exists(DB):
        pytest.skip("mp_klines.db 不存在")
    con = sqlite3.connect(DB)
    try:
        rows = list(con.execute(
            "SELECT open_time, o, h, l, c FROM klines WHERE interval='15m'"
            " ORDER BY open_time DESC LIMIT ?", (int(limit),)))
    finally:
        con.close()
    rows.reverse()
    out = []
    for t, o, h, l, c in rows:
        kw = {f: 0.0 for f in Bar._fields}
        kw.update(o=o, h=h, l=l, c=c, ts=t)
        out.append(Bar(**kw))
    return out


# ---------------------------------------------------------------- 1. 身份

def test_kind_name():
    """kind 是用户指定的那个字符串，且与 `pending_plan` 的常量同一个值。"""
    assert CH.KIND == "15m回调通道多"
    assert CH.STRATEGY_NAME == "15m回调通道多"
    pending_plan = pytest.importorskip("ai_trader.trading.pending_plan")
    assert pending_plan.KIND_CHAN_PB == CH.KIND, (
        "pending_plan.KIND_CHAN_PB 与 chan_pb_long.KIND 漂移了：%r vs %r"
        % (pending_plan.KIND_CHAN_PB, CH.KIND))
    # ★ 独立形态：不许混进 detect_all 的形态清单（否则会造出假镜像，也会 KeyError）
    assert CH.KIND not in pending_plan.KINDS
    assert CH.KIND not in pending_plan.ENABLED_KINDS


# ---------------------------------------------------------------- 2. 参数冻结

def test_production_params_frozen():
    """训好的参数逐项钉死。**改这里 = 换一条策略，必须重跑回测并更新报告。**"""
    p = CH.production_params()
    assert isinstance(p, MP.MpinParams)
    # ---- 形态识别
    assert p.interval == "15m"
    assert p.wick_atr_mult == 0.30
    assert p.wick_shadow_pct == 0.60
    # ★★ 2026-12-15：确认层改到 **5m** 网格，窗口改成**时间量** 12 小时。
    #    confirm_bars 只是 deprecated 兼容位（confirm_window_h 不为 None 时不生效），
    #    它仍然是 48 —— 但「48」在 5m 上是 4 小时，不是同一条口径。
    assert p.confirm_window_h == 12.0, (
        "确认窗口必须是 12 小时：5m 上 144 根、15m 上 48 根")
    assert p.confirm_bars == 48, "deprecated 兼容位，供旧口径 A/B 用"
    assert p.pin_count_trigger == 3
    # ---- 挂单（band60 = 通道 60% 分位）
    assert p.ttl == 6
    assert p.entry_atr_mult == 0.0
    assert p.entry_mode == "band60"
    assert p.range_lookback == 20
    # ---- 止损
    assert p.stop_range_n == 10
    assert p.avg_atr_n == 14
    # ★★ 2026-12-14 用户裁决：最小止损这个概念**从全系统删除**
    #    （不是改成 0）。研究定稿时这个策略单独写死过 0.21%，后一度统一成 0.8%，
    #    现在整个参数不存在：止损距离 = 近 stop_range_n 根最大单根振幅，
    #    没有下限兜底。谁把它加回来，这条立刻红。
    assert not hasattr(p, "min_stop_pct"), (
        "MpinParams 上又有 min_stop_pct 了 —— 2026-12-14 用户裁决已删除该概念")
    # ---- 通道失效（5m 确认的「有效跌破」）
    assert p.break_confirm_bars == 3
    assert p.break_confirm_ms == 5
    assert p.exit_cross_mode == "chan"
    assert p.exit_narrow is False
    assert p.tp_flat_bald is False
    assert p.weak_filter is False
    # ---- 急跌闸（5m 口径）
    assert p.crash_tf == "5m"
    assert p.crash_near == 5
    assert p.crash_top_min == 1
    assert p.crash_win_5m == 18
    assert p.crash_mult == 1.0
    # ---- 破位后的离场
    assert p.chan_exit_mode == "low_stop"
    assert p.chan_exit_be == "none"
    assert p.chan_exit_all is False
    # ---- 时间上限 48h = 192 根 15m
    assert p.horizon == 192
    # ---- 成交与成本
    assert p.fill_at_limit_price is True
    assert p.require_valid_buy_point is True
    assert p.cost_pct == 0.07
    # ---- ★ 只做多
    assert p.allow_short is False


# ---------------------------------------------------------------- 3. 只做多

def test_long_only():
    """下跌行情不许出多单；`allow_short=False` 时探测做空必须**抛**。"""
    bars = _declining()
    assert CH.detect_long(bars) == [], "下跌序列不该出做多信号"

    # allow_short=False：请求做空 = 代码错，必须当场响（不是返回空列表）
    with pytest.raises(ValueError):
        MP.detect(bars, MP.SIDE_DOWN, CH.production_params())
    # 默认参数（allow_short=True）保持旧行为：能探测，只是这组数据没信号
    assert MP.detect(bars, MP.SIDE_DOWN, MP.MpinParams()) == []
    # up 方向照常走（只是这段行情没有形态）
    assert MP.detect(bars, MP.SIDE_UP, CH.production_params()) == []


def test_detect_long_is_long_only_on_real_bars():
    """真实数据上：`detect_long` 的每一条都必须是做多，且 kind 已盖章。

    ★ kind 必须换成 `CH.KIND`：`multipin_plan.detect` 产出的是
      「多针吞没通道回踩限价单」，不改的话这些信号会记到**另一条**策略头上，
      按 kind 的规则（止盈豁免 / 连亏阈值 / 仓位系数）就会查错表。
    """
    bars = _real_bars()
    sigs = CH.detect_long(bars)
    for s in sigs:
        assert s.is_long, "detect_long 吐出了做空信号：side=%r" % (s.side,)
        assert s.kind == CH.KIND, "信号的 kind 没有盖章成 %r" % (CH.KIND,)
        assert s.stop < s.entry, "做多的止损必须在入场价下方"


def test_detect_long_rejects_allow_short_params():
    """拿一个允许做空的参数进来 = 误用，必须抛（否则会让人以为空单也被处理了）。"""
    with pytest.raises(ValueError):
        CH.detect_long(_declining(n=260), params=MP.MpinParams())


# ---------------------------------------------------------------- 4. 接线

def test_plan_plumbing():
    """启用白名单 / 仓位系数 / 止盈豁免 / 连亏阈值，四条都要真的接上。"""
    pending_plan = pytest.importorskip("ai_trader.trading.pending_plan")
    policy = pytest.importorskip("ai_trader.trading.policy")

    # ★ 启用白名单：独立通道形态（不进 detect_all，所以不在 ENABLED_KINDS）
    assert CH.KIND in pending_plan.STANDALONE_KINDS
    assert pending_plan.standalone_enabled(CH.KIND) is True, (
        "开关 CHAN_PB_ENABLED 没打开，或白名单漏了这条 kind")
    # 反证：MPIN 那条开关是关着的（T257/T258/T259 的前提不成立，见板上的交接）
    assert pending_plan.standalone_enabled(pending_plan.KIND_MPIN) is False
    assert pending_plan.standalone_enabled(None) is False
    assert pending_plan.standalone_enabled("不存在的形态") is False

    # ★ 仓位系数：**6 折 = 0.6**（2026-12-16 用户裁决「单笔风险是系统级的……
    #   仓位可以打 6 折！也就是 12%，我愿意冒这个风险」）。
    #   系统 `sizing.risk_pct` 保持 20 不动，只在本表给这条 kind 0.6 → 12U。
    assert pending_plan.POSITION_MULT.get(CH.KIND) == 0.6, (
        "KIND_CHAN_PB 的仓位系数不是 0.6：%r"
        % (pending_plan.POSITION_MULT.get(CH.KIND),))
    assert pending_plan.position_mult_for(CH.KIND) == 0.6, (
        "15m回调通道多的仓位倍数不是 0.6：%r"
        % (pending_plan.position_mult_for(CH.KIND),))
    # 反证：别的 kind 不受影响（改的是「单独这只」）
    assert pending_plan.position_mult_for(pending_plan.KIND_MPIN) == 0.2
    assert pending_plan.position_mult_for(pending_plan.KIND_EMA_REJECT) == 1.0

    # ★ 公共止盈豁免（无固定止盈 + 右尾肥，任何固定点数止盈都会砍掉期望）
    assert policy.is_public_tp_exempt(CH.KIND) is True
    assert not policy.is_public_tp_exempt(None)

    # ★ 连亏阈值按 kind 覆盖到 8 笔（全局 3 笔会把正常连亏当成异常）
    assert policy.consecutive_loss_pause(CH.KIND, 3) == 8
    # 不许波及别的形态
    for k in pending_plan.ENABLED_KINDS:
        assert policy.consecutive_loss_pause(k, 3) == 3, (
            "%s 的连亏阈值被改动了" % (k,))


# ---------------------------------------------------------------- 5. 纯计算 / 接线的诚实性

def test_module_is_pure():
    """`chan_pb_long` 必须是纯计算：无 IO、无全局可变状态。

    ★ 它会被回测、诊断工具、生产计划源同时 import。任何一个里带了 IO，
      另外两个都会跟着变慢或读错数据 —— 而且**不会报错**。
    """
    path = os.path.join(ROOT, "ai_trader", "trading", "chan_pb_long.py")
    tree = ast.parse(open(path, encoding="utf-8").read(), filename=path)
    banned = {"sqlite3", "requests", "urllib", "urllib3", "http", "socket",
              "subprocess", "shutil", "os"}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for a in node.names:
                root = a.name.split(".")[0]
                assert root not in banned, "chan_pb_long 引入了 %r（不是纯计算）" % root
        elif isinstance(node, ast.ImportFrom) and node.module:
            root = node.module.split(".")[0]
            assert root not in banned, "chan_pb_long 引入了 %r（不是纯计算）" % root
    # 模块级不许有可变的模块状态（dict/list/set 字面量赋值）。
    # ★ 唯一豁免 `__all__`：它是导出声明，不是状态（不会被任何逻辑改写）。
    for node in tree.body:
        if not isinstance(node, ast.Assign):
            continue
        names = [t.id for t in node.targets if isinstance(t, ast.Name)]
        if any(n == "__all__" for n in names):
            continue
        val = node.value
def test_plan_source_adapter_is_wired(monkeypatch):
    """★ 接线的**状态**必须与报告一致：`plans()` 里有调用点，且只由开关决定。

    ★ 这条原来是反向的（`..._is_skeleton_only`：断言 `plans()` 里**没有**调用点）。
      2026-12-14 T265 真接上了，所以断言翻过来 —— 它守的两件事没变：
        ① 报告说「接了」就必须真的有调用点（不是只有注释里那句 TODO）；
        ② 开关必须**真的是产出门**，不能是「代码照跑、开关只写日志」。
      没有 ②，一个恒为 True 的布尔和一个装饰品无法区分。
    """
    ps = pytest.importorskip("ai_trader.trading.plan_source")
    pending_plan = pytest.importorskip("ai_trader.trading.pending_plan")
    assert hasattr(ps.PlanSource, "_chan_pb_plans"), (
        "plan_source 里找不到产单适配器（_chan_pb_plans）")

    # ---- ① 调用点：用 AST 判「有没有**调用**」，不是字符串匹配
    #   （注释里出现方法名同样能匹配上，那正是这条测试要防的假接线）。
    src = inspect.getsource(ps.PlanSource.plans)
    tree = ast.parse(textwrap.dedent(src))
    calls = [n for n in ast.walk(tree)
             if isinstance(n, ast.Call)
             and isinstance(n.func, ast.Attribute)
             and n.func.attr == "_chan_pb_plans"]
    assert calls, (
        "plans() 里没有 _chan_pb_plans() 的调用点：适配器写了但没接线，"
        "生产上一张单都不会产生")
    # ★ 判**字符串字面量**而不是原文：注释里提到「未接线」是历史说明（谁改的、
    #   改成什么），而真正有害的是**还写着一个 `…:未接线` 的 stats 键**。
    _strs = [n.value for n in ast.walk(tree)
             if isinstance(n, ast.Constant) and isinstance(n.value, str)]
    assert not [s for s in _strs if "未接线" in s], (
        "plans() 里还写着「未接线」的统计键 —— 它会与真实产出并存，"
        "把「已接线」又冒充成「未接线」：%r" % ([s for s in _strs if "未接线" in s],))
    assert "KIND_CHAN_PB" in src, (
        "plans() 里看不到 KIND_CHAN_PB：异常兜底那条统计丢了 kind 归属")

    # ---- ② 行为：开关就是产出门（不是「代码在跑、开关只写日志」）。
    #   这里打桩 `detect_long`：要验的是**接线与映射**，不是探测器本身
    #   （探测器由上面 4 条真实数据用例管）。
    from ai_trader.trading import multipin_plan as MP

    bar_ms = 900_000
    ts0 = 1_700_000_000_000 - 20 * bar_ms
    bars = [pending_plan._Bar(ts0 + i * bar_ms, 100.0, 100.5, 99.5, 100.0)
            for i in range(20)]
    last = len(bars) - 1
    ctx = pending_plan.PlanContext(bars15=bars, book=None, bars_1h=(),
                                   bars_5m=(), windows=[])
    sig = MP.MpinSignal(
        kind=CH.KIND, side=MP.SIDE_UP, wick_i=last - 5, confirm_i=last,
        fill_i=last, fill_ts=int(bars[last].ts), entry=100.4, stop=99.1,
        entry_line=100.4, e144=100.3, e169=100.1, stop_src="channel",
        risk_pct=1.3, gap_pct=0.2,
        # ★ 2026-12-15：生产侧的 claim_ts 现在只从**时间戳** `bucket_ts` 取
        #   （确认事件所在的 15m 桶）。桩不设它 → plan_source 会拒绝产单并计数
        #   `时间戳与下标不一致`（这是刻意的：宁可拒绝，也不许用下标推时间）。
        bucket_ts=int(bars[last].ts), confirm_bar_ts=int(bars[last].ts),
        confirm_ts=int(bars[last].ts), wick_ts=int(bars[last - 5].ts),
        confirm_fine=False)
    monkeypatch.setattr(CH, "detect_long", lambda *a, **kw: [sig])
    src_obj = ps.PlanSource(kbar_db="x", range_db="y", shadow_db="")

    # 开关关掉：一条都不许出。这不是「没信号」，是「不许出」。
    monkeypatch.setattr(pending_plan, "CHAN_PB_ENABLED", False)
    got, st = src_obj._chan_pb_plans(ctx)
    assert got == [], "CHAN_PB_ENABLED=False 仍然产出了计划"
    assert any(k.endswith(":未启用") for k in st), (
        "开关关掉时没有「未启用」计数 —— 又变成静默不出单了：%r" % (st,))

    # 开关打开：产单口径逐项钉死（这些是会真的下到交易所的字段）。
    monkeypatch.setattr(pending_plan, "CHAN_PB_ENABLED", True)
    got, st = src_obj._chan_pb_plans(ctx)
    assert len(got) == 1, (got, st)
    pl = got[0]
    assert pl.kind == CH.KIND
    assert pl.direction == pending_plan.UP, "这条策略只做多"
    assert pl.order_type == "LIMIT", "通道回踩是限价单，不是突破单"
    assert pl.order_price == pytest.approx(100.4), "order_price 必须是 band60 线"
    assert pl.stop_price == pytest.approx(99.1), "stop_price 必须是信号的 stop"
    assert pl.stop_price < pl.order_price, "做多的止损必须在挂单价下方"
    assert pl.target_price == 0.0, (
        "没有固定止盈：target_price 必须是 0（0 是受支持的语义，不是缺省价）")
    assert pl.effective_claim_ts == int(bars[last].ts), (
        "claim_ts 必须是**确认根**的 ts")
    assert pl.claim_on_entry is False, "15m 时钟，不许挂到 5m 序列上"
    assert pl.bar_space == "15m"
    assert st.get("%s:产出" % CH.KIND) == 1, (
        "没有 `产出` 计数：产出几笔必须看得见：%r" % (st,))

    # ---- ③ 互斥占位：同一时间只允许一笔（挂单存活窗内不许再出单）。
    got2, st2 = src_obj._chan_pb_plans(ctx)
    assert got2 == [], "占位窗内又产出了第二笔（同一时间只允许一笔）"
    assert st2.get("%s:占用中跳过" % CH.KIND) == 1, (
        "占位跳过没有计数 —— 静默少掉一笔：%r" % (st2,))

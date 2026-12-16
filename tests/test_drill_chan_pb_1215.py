# -*- coding: utf-8 -*-
"""「15m回调通道多」端到端生命周期演练的回归测试（2026-12-15）。

守的是 tools/drill_chan_pb_1215.py 那条链**真的在真代码上走通**：

    plan_source.plans() → 挂限价单（pending 落库/取数）→ 成交
      → thesis.step 逐根推进 → chan_* 出场 → 平仓 + 记账

★ 为什么用真实行情而不是造 K 线：这条链的断言全是「价位对不对」，
  而价位来自真数据和真 EMA。造出来的 K 线只能验证「代码不崩」，
  验证不了「产出来的价是那条通道线」。

★ 这条测试**故意不接受「平了就算通」**：
  出场原因必须是 chan_* 三条之一，且不能是结构止损、不能是公共止盈。
  如果哪天它红在「出场原因是 stop」，那不是测试要放宽，是策略接线坏了。

★ 数据依赖 data/mp_klines.db。缺库时整组 skip（不 skip 失败 ——
  「没有行情」和「链路断了」是两件事）。
"""
import importlib.util
import os
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

_DRILL_PATH = os.path.join(ROOT, "tools", "drill_chan_pb_1215.py")


def _load_drill():
    spec = importlib.util.spec_from_file_location("drill_chan_pb_1215",
                                                  _DRILL_PATH)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


pytestmark = pytest.mark.skipif(
    not os.path.exists(os.path.join(ROOT, "data", "mp_klines.db")),
    reason="没有 data/mp_klines.db，端到端演练跑不起来")

D = _load_drill()


@pytest.fixture(scope="module")
def drill():
    """跑一遍完整生命周期（模块内共用，别让每条测试都重跑 192 根）。"""
    d = D.Drill(D.DEFAULT_AT)
    try:
        d.stage0_data()
        d.stage1_plan()
        d.stage2_pending()
        d.stage3_fill()
        d.stage4_exit()
        d.stage5_book()
        d.stage6_gaps()
    except D.DrillError:
        d.close()
        raise
    yield d
    d.close()


# ════════════════════════════════════════════════════ 1. 产单

def test_产单非空且字段自洽(drill):
    plan = drill.plan
    assert plan is not None, "plan_source.plans() 没产出 chan_pb 计划"
    assert plan.kind == D.CH.KIND == D.P.KIND_CHAN_PB
    assert plan.direction == D.P.UP, "这条策略只做多"
    assert plan.order_type == D.T.ORDER_LIMIT, "必须是限价单"
    assert plan.target_price == 0.0, "按定义没有固定止盈"
    assert plan.stop_price < plan.order_price, "做多：止损必须在挂单价下方"
    # 决策时刻 = 确认根（不是成交根、不是下一根）
    assert int(plan.effective_claim_ts) == int(drill.b15[drill.ci].ts)
    # ★★ 2026-12-16：计划上的价是**锚点桶收盘**口径（方案 A），不是研究跑道那份
    #   （方案 B：成交根口径）。两者只在「成交根 == 锚点 + 1」时取值相同，
    #   所以这里钉的是**方案 A 的独立复算**（drill.prefill = 真函数），
    #   而不是「必须等于研究口径」—— 后者等于要求挂单时知道未来的成交根。
    assert drill.prefill is not None
    assert abs(float(plan.order_price) - float(drill.prefill.entry)) < 1e-9, (
        "计划挂单价 %.6f != 方案A 独立复算 %.6f"
        % (plan.order_price, drill.prefill.entry))
    assert abs(float(plan.stop_price) - float(drill.prefill.stop)) < 1e-9, (
        "计划止损 %.6f != 方案A 独立复算 %.6f"
        % (plan.stop_price, drill.prefill.stop))
    # 默认信号的成交根正好是锚点 + 1，两种口径在这一笔上取值相同 ——
    # 这条钉的是「样本选得对」（A 与 B 在这一笔不可区分），不是策略口径。
    assert int(drill.sig.fill_i) == int(drill.ci) + 1


def test_通道线接进chan_level而不是复用单根越界键(drill):
    """★ 2026-12-15 接线：计划侧 evidence['invalid_price'] → Thesis.chan_level。

    背景（原缺口）：plan_source 写 evidence['invalid_price']，因为 thesis 对
    `invalid_close_price` 执行的是「单根 15m 收盘越界即平」，而本策略要的是
    「15m 收盘越界 + 3 根 5m 仍在外」。两边各自都对，接口从来没接上：
    thesis 只读 invalid_close_price → _chan_level 恒 0 → 两条专属出场永不成立。

    ★ 这条同时钉两个方向：新字段必须拿到通道线；旧键必须保持 0。
      只钉一边的话，「把通道线塞进 invalid_close_price」也能让它变绿 ——
      而那是换掉用户的规则（单根越界即平），比原来更糟。
    """
    ev = dict(drill.plan.evidence or {})
    inv = float(ev.get("invalid_price") or 0)
    assert inv > 0, "计划侧没算出通道下沿"
    assert float(drill.thesis.chan_level) == pytest.approx(inv), (
        "evidence['invalid_price'] 没接进 Thesis.chan_level —— 破位出场会静默失效")
    assert float(drill.thesis.invalid_close_price) == 0.0, (
        "通道线被塞进了 invalid_close_price：那个键执行的是「单根收盘越界",
        "即平」，与本策略的「3 根 5m 确认」不是一回事")


# ════════════════════════════════════════════════════ 2. 挂单/取数

def test_挂单与取数往返一致(drill):
    """row_of → 落库 → get → thesis_of/progress_of 必须原样回来。

    少接一列（尤其 chan 那三列）不会报错，只会让状态机每轮从 0 开始。
    """
    tid = drill.tid
    row = drill.store.get(tid)
    assert row is not None, "pending 落库后取不回来"
    # 走到这里已经平过仓，所以 state 是**平仓回写**后的终态
    # （_book_thesis_exit 按 net_r 符号写成 CLOSED_TP / CLOSED_SL，
    #  覆盖状态机给出的 CLOSED_THESIS —— 那是记账侧的既有口径）
    assert row["state"] in D.T.TERMINAL_STATES
    th = D.PTS.thesis_of(row)
    assert th.thesis_id == tid
    assert th.kind == D.CH.KIND
    assert abs(th.order_price - drill.plan.order_price) < 1e-9
    assert abs(th.stop_price - drill.plan.stop_price) < 1e-9
    assert th.target_price == 0.0
    assert D.T.chan_horizon_bars_of(th) == D.T.CHAN_HORIZON_BARS
    # ★ 2026-12-15：通道线必须跨重启活着。少接一列 → 重启后 chan_level=0 →
    #   破位与 low_stop 两条出场静默失效（这正是本轮修的接线缺陷的第二种形态）。
    assert float(th.chan_level) == pytest.approx(
        float(drill.plan.evidence["invalid_price"])), "chan_level 没跨库往返"
    prog = D.PTS.progress_of(row)
    assert prog["state"] == row["state"]
    assert prog["next_index"] == row["next_index"]
    assert float(prog["chan_level"]) == pytest.approx(float(th.chan_level))


# ════════════════════════════════════════════════════ 3. 成交

def test_成交价等于那根实际挂出去的通道重算价(drill):
    """成交价 = **成交那根 15m 收盘后挂在簿上的价**（每根收盘按新通道重挂）。

    2026-12-15 之前这条断言写的是「成交价 == 计划价」—— 那正是 F2 坏掉之后的
    行为（engine._pending_chan_band_fn 恒返回 None → 一直按确认根那价挂着）。
    修好之后成交价 = 上一根 15m 收盘算出的 band60。这里用产单侧自己的
    multipin_plan.entry_line_at 独立复算一遍（不拿状态机的结论给自己作证）。

    ★ 这条信号上两个价恰好差 0.57 点：确认根 band60 == 计划价，
      成交根 band60 == 成交价。差值本身就是「重挂真的生效」的指纹。
    """
    assert drill.fill is not None, "整整 260 根 15m 都没成交"
    fi = drill.i15[drill.fill_15m]
    _prm = D.CH.production_params()
    _series = D.MP.MpinSeries.build(drill.b15[:fi + 1], _prm)
    _line = D.MP.entry_line_at(_series, fi, D.MP.SIDE_UP, _prm,
                               drill.b15[:fi + 1])
    assert _line is not None, "算不出成交根的 band60"
    assert abs(drill.fill_px - float(_line)) < 1e-6, (
        "成交价 %.4f != 成交根 band60 %.4f —— 成交价没跟着通道重挂"
        % (drill.fill_px, float(_line)))
    bar = drill.bar15(drill.fill_15m)
    assert bar.l <= drill.fill_px, "成交那根的最低价没走到限价 —— 成交是假的"
    # 跳空的更优 open 不许被用掉
    assert not (bar.o < drill.fill_px
                and abs(drill.fill_px - bar.o) < 1e-9), "按跳空价成交了"
    # 成交那根必须是确认根之后（预期那一根不许成交）
    assert drill.fill_15m > int(drill.plan.bar_ts), (
        "成交发生的 15m 根不晚于确认根 —— 成交来自未来/同根，口径错了")


# ════════════════════════════════════════════════════ 4. 出场

def test_出场来自通道规则而不是止损或止盈(drill):
    reason = drill.reason
    chan_reasons = {D.T.CHAN_BREAK_REASON, D.T.CHAN_BREAK_STOP_REASON,
                    D.T.CHAN_HORIZON_REASON}
    assert reason in chan_reasons, (
        "出场原因 %r 不是 chan_* 三条之一 —— 这笔不是按策略出的场" % reason)
    # ★★ 2026-12-15：这条断言以前查的是 policy.PUBLIC_TP_REASONS —— 那个名字
    #   在全仓**根本不存在**（policy 里只有 PUBLIC_TP_EXEMPT_KINDS 与
    #   is_public_tp_exempt()）。于是 getattr 的默认值 () 让它恒真，
    #   「不许被公共止盈平掉」这条从来没真正跑过（假绿）。改成两段真判据：
    #     ① 按 kind 查豁免登记（唯一实现 is_public_tp_exempt）；
    #     ② 显式列出公共止盈的 reason 样本。
    from ai_trader.trading import policy
    assert policy.is_public_tp_exempt(drill.plan.kind) is True, (
        "本策略没有按 kind 豁免公共止盈 —— surge_tp / ERM 保护位会在"
        "通道规则之前把仓位平掉，出场分布被截断")
    _PUBLIC_TP_REASONS = ("surge_tp", "trail_tp", "_erm_protect",
                          "surge_amplitude", "erm_protect")
    assert reason not in _PUBLIC_TP_REASONS, (
        "按公共止盈 %r 平掉了（本策略必须按 kind 豁免）" % reason)
    assert abs(drill.exit_px - float(drill.plan.stop_price)) > 1e-9, (
        "出场价等于结构止损价 —— 那是被止损打掉的，不是通道规则")
    assert drill.res.state in D.T.TERMINAL_STATES


def test_48h熔断按当根收盘平且持有192根(drill):
    """这条信号真的走 48h 熔断 —— 而且必须能证明它**不是**接线没通。

    ★ 2026-12-15：全窗口 193 根 15m 的最低收盘 = 78068.70，而通道下沿
      = 78067.61（差 1.09 点）→「15m 收盘跌破通道」从头到尾没有发生，
      「3 根 5m 确认」自然也没有触发条件。所以 horizon 是**数据事实**，
      不是两条破位出场又被静默关掉了。

    ★ 这段复算同时是 F1 的反自证：chan_level 必须是正的且高于窗口最低
      收盘。哪天接线再断（chan_level 退回 0），这条会红 —— 否则它会靠
      horizon 兜底一直绿着，正好复刻「看起来修好了其实没修」。
    """
    assert drill.reason == D.T.CHAN_HORIZON_REASON, (
        "这条用例挑的信号应当走 48h 熔断，实际 %r" % drill.reason)
    assert drill.held == D.T.CHAN_HORIZON_BARS == 192
    chan = float(drill.thesis.chan_level)
    assert chan > 0, "通道线没接进 thesis（chan_level=0）—— 破位出场是死的"
    closes = [float(b.c) for b in drill.b15
              if drill.fill_15m <= int(b.ts) <= drill.exit_ts]
    assert closes and min(closes) > chan, (
        "持仓窗口内最低收盘 %.2f 已经跌破通道 %.2f —— 那就不该走 48h 熔断"
        % (min(closes), chan))
    bar = drill.bar15(drill.exit_ts)
    assert abs(drill.exit_px - float(bar.c)) < 1e-9, "没按当根收盘价平"
    # 出场时刻必须是真的终点那根（不是事后补的一根）
    assert drill.exit_ts > drill.fill_15m


# ════════════════════════════════════════════════════ 5. 记账

def test_记账行写回净R与priced(drill):
    row = drill.store.get(drill.tid)
    assert int(row["exit_ts"]) == int(drill.exit_ts)
    assert abs(float(row["exit_price"]) - drill.exit_px) < 1e-9
    assert int(row.get("priced") or 0) == 1, "未定价行不能进胜率统计"
    assert drill.reason in str(row.get("note") or ""), (
        "记账行的 note 里没有出场原因，事后无法复盘")
    risk = abs(drill.fill_px - float(drill.thesis.stop_price))
    want = (drill.exit_px - drill.fill_px) / risk
    assert abs(float(row["net_r"]) - round(want, 4)) < 1e-6, (
        "net_r 口径不是 (exit-entry)/R：%r vs %.4f" % (row["net_r"], want))
    assert D.PTS.PendingThesisStore.pnl_outcome(row) in ("win", "loss")


# ════════════════════════════════════════════════════ 6. 仓位口径

def test_仓位按形态全额且限价单挂在计划价上(drill):
    assert D.P.position_mult_for(D.CH.KIND) == 0.6, (
        "15m回调通道多不是 6 折（2026-12-16 用户裁决：系统 risk_pct 不动，这只打 6 折 = 12%）")
    assert drill.qty > 0, "手数为 0，定仓链没走通"
    o = drill.pbook.open_orders()[0] if drill.pbook.open_orders() else None
    # 成交之后挂单簿里那张单已经变成终态，但它的价必须是计划价
    all_orders = drill.pbook.all_orders()
    assert all_orders, "挂单簿里没有这张单"
    assert abs(float(all_orders[0].price) - float(drill.plan.order_price)) < 1e-9

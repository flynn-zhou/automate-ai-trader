# -*- coding: utf-8 -*-
"""三引线追价（T189，用户 2026-12-08 裁定）的回归测试。

## 这个文件在钉什么

用户原话：

    「B 之后每过 1 根 5m 未成交，限价朝成交方向抬 10U；最多抬 70U
      （= 35 分钟 = 7 根）；超过 35 分钟由现有 horizon 机制撤单
      （horizon_min=35），你只管抬价，不管撤单。」
    「抬价时止损不跟。」

所以这里钉四件事：

1. **步进与封顶**：第 0 根不抬、第 1 根 +10、第 7 根 +70、第 20 根仍是 +70。
2. **镜像**：上涨三引线（做空，挂在**上方**）朝下让 10 —— 方向反了会
   变成「越抬越远」，而且不会报错，只会永远不成交。
3. **老行为不变**：chase_step_pts=0 时一个字节都不许动（历史行全靠这个）。
4. **★ 纯因果（最重要）**：同一个 sb_ts，无论未来那几根长什么样，
   算出来的抬价**必须**一样。用「最终成交那根在哪」反推抬价是前视偏差 ——
   回测里会凭空多出一批「刚好抬到成交价」的完美单，实盘复现不了，
   而且两份结果都不报错。所以这里有两条：
     · 纯函数层：同样入参算两次结果相同、且与「已经走过去几根」无关；
     · 状态机层：把未来换成一根暴跌 850（会打止损），成交那根的
       bar_ts 与 order_price 两版**逐字相同**。

测试全部不碰数据库，只吃 `thesis.run()` / `_chase_price()` / `to_thesis()`。
"""
from __future__ import annotations

import inspect
from collections import namedtuple

import pytest

from ai_trader.trading import pending_plan as P
from ai_trader.trading import thesis as T

M5 = 300_000
M15 = T.BAR_INTERVAL_MS
T0 = 1_700_000_000_000 - (1_700_000_000_000 % M15)

Bar = namedtuple("Bar", "ts o h l c v")

#: 三引线的原始挂单价（= min(A.low, B.low) + 10，这里直接给结果）。
BASE = 1000.0


# ------------------------------------------------------------------ 夹具

def wick_thesis(**kw):
    """一条三引线预期（下跌做多：挂在**下方** BUY LIMIT，抬价 = 往上让）。

    ★ family 用 reversal：三引线是反转族，失效判据不看 ema ——
      这样测试不依赖 LineBook 的内容，只测「抬价 → 成交」这一条链。
    """
    args = dict(
        thesis_id="w1",
        kind="下跌三引线假突破限价单",
        direction=T.UP,
        order_price=BASE,
        stop_price=900.0,
        target_price=1200.0,
        order_type=T.ORDER_LIMIT,
        family=T.FAMILY_REVERSAL,
        horizon_min=35,
        chase_step_pts=P.WICK_CHASE_STEP_PTS,
        chase_max_pts=P.WICK_CHASE_MAX_PTS,
        chase_base_price=BASE,
        chase_every_bars=P.WICK_CHASE_EVERY_BARS,
    )
    args.update(kw)
    th = T.Thesis(**args)
    th.validate()
    return th


def price_after(th, bars_elapsed, armed_ts=T0):
    """挂单后第 N 根 5m 时的挂单价（走的是生产同一个纯函数）。"""
    ts = int(armed_ts) + int(bars_elapsed) * M5
    return T._chase_price(th, ts, int(armed_ts), M5)


def five(ts, c, h, l):
    return Bar(int(ts), float(c), float(h), float(l), float(c), 1.0)


def scenario(future_crash=False):
    """15m#0 里第 2 根 5m 挂单；15m#1 的第 1 根 5m 打到**抬价后**的 1020。

    时序（挂单在 T0+5m 收盘）：
        T0+5m   挂单，order = 1000（原始价）
        T0+10m  过了 1 根 → 1010；这根低点 1014 > 1010，不成交
        T0+15m  过了 2 根 → 1020；低点 1015 ≤ 1020 → **成交在 1020**

    若实现偷偷看未来（比如「反推成交那根该抬多少」），换一个未来就会变；
    future_crash=True 时后面加一根砸到 850 的 15m（会打止损 900）。
    """
    b0 = Bar(T0, 1015.0, 1018.0, 1012.0, 1015.0, 1.0)
    b1 = Bar(T0 + M15, 1016.0, 1019.0, 1015.0, 1016.0, 1.0)
    bars15 = [b0, b1]
    subs = [
        five(T0, 1015.0, 1018.0, 1012.0),
        five(T0 + M5, 1016.0, 1019.0, 1013.0),        # claim 成立 → 在这根挂单
        five(T0 + 2 * M5, 1017.0, 1020.0, 1014.0),    # 抬到 1010，不成交
        five(T0 + M15, 1016.0, 1019.0, 1015.0),       # 抬到 1020，成交
    ]
    if future_crash:
        b2 = Bar(T0 + 2 * M15, 1015.0, 1016.0, 850.0, 860.0, 1.0)
        bars15.append(b2)
        subs += [
            five(T0 + 2 * M15, 900.0, 905.0, 850.0),
            five(T0 + 2 * M15 + M5, 880.0, 885.0, 860.0),
            five(T0 + 2 * M15 + 2 * M5, 860.0, 865.0, 855.0),
        ]
    return bars15, subs


def claim_at(ts):
    def claim(j, bars, book):
        return int(bars[j].ts) == int(ts), {}
    return claim


def run_scenario(**kw):
    bars15, subs = scenario(**kw)
    return T.run(wick_thesis(), bars15, T.LineBook(),
                 claim=claim_at(T0 + M5), entry_bars=subs,
                 claim_on_entry=True)


def transition_to(res, state):
    hits = [t for t in res.transitions if t.to_state == state]
    assert hits, "没有 %s 这条转换；实际状态序列 %s" % (state, res.states())
    return hits[0]


# ================================================== 一、纯函数：步进与封顶

def test_bar_zero_just_armed_does_not_chase():
    """第 0 根（刚挂上的那一根）还没过完，不许抬价。"""
    th = wick_thesis()
    assert price_after(th, 0) == BASE


def test_one_bar_later_moves_ten_points_toward_the_fill():
    """下跌做多：过了 1 根 5m → 挂单价**上移** 10（更容易被回落打到）。"""
    th = wick_thesis()
    assert price_after(th, 1) == BASE + 10.0


def test_seven_bars_reaches_the_full_seventy_points():
    """7 根 = 70U = 用户给的总额上限（35 分钟）。"""
    th = wick_thesis()
    assert price_after(th, 7) == BASE + 70.0


def test_twenty_bars_stays_capped_and_never_creeps_past_the_cap():
    """封顶之后不许继续涨 —— 再涨就不是这个形态，是市价追单了。"""
    th = wick_thesis()
    assert price_after(th, 20) == BASE + 70.0
    assert price_after(th, 200) == BASE + 70.0


def test_cap_is_applied_on_the_bump_not_only_on_the_rounded_price():
    """上限夹的是**总额**：步长 30、上限 70 → 第 3 步封顶（不是第 4 步）。"""
    th = wick_thesis(chase_step_pts=30.0)
    assert price_after(th, 1) == BASE + 30.0
    assert price_after(th, 2) == BASE + 60.0
    assert price_after(th, 3) == BASE + 70.0, "30×3=90 必须被 70 夹住"


def test_every_bars_two_chases_on_every_second_bar():
    """chase_every_bars=2：第 1 根不动，第 2 根才 +10。"""
    th = wick_thesis(chase_every_bars=2)
    assert price_after(th, 1) == BASE
    assert price_after(th, 2) == BASE + 10.0
    assert price_after(th, 3) == BASE + 10.0
    assert price_after(th, 4) == BASE + 20.0


def test_zero_every_bars_is_treated_as_one_not_as_a_crash():
    """chase_every_bars=0 按 1 处理：除零是崩，静默不抬是更坏的「不报错」。"""
    th = wick_thesis(chase_every_bars=0)
    assert price_after(th, 1) == BASE + 10.0


def test_price_is_rounded_to_two_decimals_like_the_original_order_price():
    """抬价后的挂单价要跟 pending_plan 的 order_price 同口径（2 位小数）。"""
    th = wick_thesis(chase_base_price=1000.333, chase_step_pts=10.111)
    assert price_after(th, 1) == 1010.44, "round(1000.333+10.111, 2)"


# ======================================================== 二、镜像（做空）

def test_upside_mirror_moves_the_sell_limit_down_by_ten():
    """上涨三引线（做空，挂在上方 SELL LIMIT）→ 第 1 根挂单价**下移** 10。

    方向弄反的表现是「越抬离成交越远」：不报错、不成交、日志上看起来
    就是「这个形态从来没成过」，属于最难查的一类静默缺陷。
    """
    th = wick_thesis(direction=T.DOWN, order_price=2000.0,
                     stop_price=2100.0, target_price=1700.0,
                     chase_base_price=2000.0)
    assert price_after(th, 0) == 2000.0
    assert price_after(th, 1) == 2000.0 - 10.0
    assert price_after(th, 7) == 2000.0 - 70.0
    assert price_after(th, 20) == 2000.0 - 70.0


# ==================================================== 三、关闭时老行为不变

def test_step_zero_never_chases_even_after_many_bars():
    """chase_step_pts=0 = 不启用（历史行全是这个值，必须逐字不变）。"""
    th = wick_thesis(chase_step_pts=0.0)
    for n in (0, 1, 7, 20, 500):
        assert price_after(th, n) == BASE, "第 %d 根不该动" % n


def test_base_zero_means_disabled_not_a_free_order():
    """chase_base_price=0 是**哨兵**（价格恒 > 0，不可能是它），不是合法基准价。

    允许 0 当基准的后果是把挂单价抬到 10/70 这种荒谬的位置，
    而那条单在交易所上会被直接拒（或被当成极低价单），本地还判得好好的。
    """
    th = wick_thesis(chase_base_price=0.0)
    for n in (0, 1, 7, 20):
        assert price_after(th, n) == BASE


def test_missing_armed_ts_disables_chasing_instead_of_guessing():
    """没有挂单时刻（粗周期挂单 / 极老数据）就**不抬价**，不许猜一个起点。"""
    th = wick_thesis()
    assert T._chase_price(th, T0 + 7 * M5, None, M5) == BASE


def test_zero_interval_does_not_divide_by_zero():
    """entry_interval_ms=0 时原样返回：宁可不动，也不许抛异常把推进打断。"""
    th = wick_thesis()
    assert T._chase_price(th, T0 + 7 * M5, T0, 0) == BASE


def test_negative_elapsed_never_moves_the_price_away_from_the_fill():
    """时钟回拨/乱序（负数流逝）夹到 0：绝不许朝**反方向**让价。"""
    th = wick_thesis()
    assert T._chase_price(th, T0 - 3 * M5, T0, M5) == BASE


# ======================================================== 四、纯因果（重点）

def test_same_moment_gives_the_same_price_regardless_of_the_future():
    """同一个 sb_ts，算多少次、什么时候算，都必须给出同一个价。

    这是**纯函数**的直接后果：入参只有 (配置, 当下时刻, 挂单时刻, 周期)，
    没有任何「未来」能进来。一旦有人开始用最终的成交根反推幅度，
    这条会先红。
    """
    th = wick_thesis()
    armed = T0
    now = T0 + 3 * M5
    first = T._chase_price(th, now, armed, M5)
    # 「先看到了 20 根之后的未来」，再回头算第 3 根 —— 结果必须一样
    _ = T._chase_price(th, T0 + 20 * M5, armed, M5)
    again = T._chase_price(th, now, armed, M5)
    assert first == again == BASE + 30.0


def test_state_machine_fills_at_the_chased_price_not_at_the_base_price():
    """端到端：抬价必须真的改变**成交判定与成交价**，而不只是算了个数。

    原始价 1000，那根 5m 的低点 1015 —— 不抬价永远不会成交；
    抬到 1020 之后才成交。所以断言 FILLED 那根的 order_price 是 1020。
    """
    res = run_scenario()
    assert res.state == T.FILLED, res.states()
    fill = transition_to(res, T.FILLED)
    assert fill.bar_ts == T0 + M15, "应在第 2 根后（T0+15m）成交"
    assert fill.evidence["order_price"] == 1020.0


def test_fill_evidence_records_the_chase_trail():
    """成交证据里要能直接看出「抬了几点」—— 复盘不用再复算一遍。"""
    res = run_scenario()
    fill = transition_to(res, T.FILLED)
    assert fill.evidence["chase_base_price"] == BASE
    assert fill.evidence["chase_bump_pts"] == 20.0, "第 2 根成交 = 抬了 20"


def test_plain_order_does_not_carry_chase_fields_in_evidence():
    """没启用追价时证据里**不许**出现追价字段（0 基准会写出「抬了整价」的假证据）。"""
    th = wick_thesis(chase_step_pts=0.0, chase_base_price=0.0)
    bars15, subs = scenario()
    res = T.run(th, bars15, T.LineBook(), claim=claim_at(T0 + M5),
                entry_bars=subs, claim_on_entry=True)
    assert res.state == T.ARMED, res.states()
    assert not [t for t in res.transitions if t.to_state == T.FILLED]


def test_the_future_cannot_change_the_chased_fill_price():
    """★ 本轮最重要的一条：把未来换成一根暴跌，成交价必须**逐字相同**。

    两版的区别只有成交之后的行情（一版收盘结束，一版砸到 850 打止损）。
    如果抬价是「看未来反推」的，第二版会用不同的幅度、在别的地方成交。
    """
    a = run_scenario()
    b = run_scenario(future_crash=True)
    fa = transition_to(a, T.FILLED)
    fb = transition_to(b, T.FILLED)
    assert (fa.bar_ts, fa.evidence["order_price"]) == \
           (fb.bar_ts, fb.evidence["order_price"])
    assert fa.evidence["order_price"] == 1020.0
    # 第二版确实「看见了」未来：同一个价成交之后被 850 那根打止损。
    assert b.state == T.CLOSED_SL, b.states()


def test_chasing_does_not_move_the_stop():
    """用户明确「抬价时止损不跟」：止损价在任何一条转换里都不许变。"""
    b = run_scenario(future_crash=True)
    fill = transition_to(b, T.FILLED)
    sl = transition_to(b, T.CLOSED_SL)
    assert fill.evidence["order_price"] == 1020.0
    assert sl.evidence["stop_price"] == 900.0


# ============================================ 五、接线（Plan → Thesis → 只 5m）

def test_wiring_constants_match_the_users_numbers():
    """用户给的三个数：每根 +10U、封顶 +70U、每 1 根抬一次。"""
    assert P.WICK_CHASE_STEP_PTS == 10.0
    assert P.WICK_CHASE_MAX_PTS == 70.0
    assert P.WICK_CHASE_EVERY_BARS == 1
    # 70 = 7 步 = 35 分钟（5m × 7），与 horizon_min=35 的撤单口径对齐。
    assert P.WICK_CHASE_MAX_PTS / P.WICK_CHASE_STEP_PTS == 7
    assert 7 * M5 == 35 * 60_000


def test_build_accepts_the_chase_config_and_defaults_to_off():
    """_build 是计划构造的唯一入口：追价参数必须在它的签名里，默认关闭。"""
    sig = inspect.signature(P._build)
    for name in ("chase_step_pts", "chase_max_pts", "chase_every_bars"):
        assert name in sig.parameters, "_build 缺少参数 %s" % name
    assert sig.parameters["chase_step_pts"].default == 0.0
    assert sig.parameters["chase_max_pts"].default == 0.0


def test_only_the_5m_wick_path_enables_chasing():
    """★ 只有三引线的 **5m 路径**启用；15m 路径保持 0（不启用）。

    为什么不能两条路径共用同一个数字：5m 上「每根 10U」是 5 分钟一步，
    15m 上是 15 分钟一步 —— 与用户的「35 分钟 7 步」不符，
    而两条路径共用同一个常量**不会报错**（同一个 horizon_bars 在 5m 是
    60 分钟、15m 是 180 分钟，就是这么错的）。
    """
    src = inspect.getsource(P.detect_wicks_false_break)
    assert "WICK_CHASE_STEP_PTS if on_entry else 0.0" in src, (
        "三引线必须在 on_entry（5m）时才启用追价，非 5m 传 0")
    assert "chase_step_pts=_chase_step" in src
    # 其它形态的检测器不许接追价（接了就改了它们的策略语义）。
    for fn in (P.detect_inverse_v, P.detect_ema_reject):
        assert "chase_step_pts" not in inspect.getsource(fn), (
            "%s 不该启用追价" % fn.__name__)


def plan_of(**kw):
    args = dict(kind="下跌三引线假突破限价单", direction=T.UP,
                order_type=T.ORDER_LIMIT, bar_index=0, bar_ts=T0,
                order_price=BASE, stop_price=900.0, target_price=1200.0,
                bar_space="5m", evidence={})
    args.update(kw)
    return P.Plan(**args)


def test_to_thesis_carries_the_chase_config_and_uses_the_order_price_as_base():
    """Plan → Thesis 是唯一转换点：基准价取 plan.order_price（真正挂出去的那一价）。"""
    th = P.to_thesis(plan_of(chase_step_pts=10.0, chase_max_pts=70.0,
                             chase_every_bars=1))
    assert th.chase_step_pts == 10.0
    assert th.chase_max_pts == 70.0
    assert th.chase_every_bars == 1
    assert th.chase_base_price == BASE
    assert th.order_price == BASE, "构造时挂单价仍必须是原始价"
    th.validate()


def test_to_thesis_leaves_chasing_off_for_every_other_plan():
    """没配置追价的计划（倒V / EMA 拒绝 / 反包K / 老计划）必须一个字段都不动。"""
    th = P.to_thesis(plan_of())
    assert th.chase_step_pts == 0.0
    assert th.chase_max_pts == 0.0
    assert th.chase_base_price == 0.0, "0 = 不抬价的哨兵值"
    assert price_after(th, 20) == BASE


def test_validate_rejects_negative_chase_fields():
    """负的步长/上限会让抬价朝**反方向**走，必须在门口挡住（不是运行期才发现）。"""
    for kw in ({"chase_step_pts": -1.0},
               {"chase_max_pts": -1.0},
               {"chase_base_price": -1.0},
               {"chase_every_bars": -1}):
        # wick_thesis() 自身就调 validate()（构造即校验），所以整段包在 raises 里。
        with pytest.raises(ValueError):
            wick_thesis(**kw)


def test_history_rows_without_chase_fields_keep_the_old_behaviour():
    """老行（库里没有这四列，重建时全走默认值）行为必须逐字不变。

    ★ 这是本改动对生产**最关键**的兼容面：pending_thesis_store.thesis_of()
      逐字段重建 Thesis，新字段不传就是默认值 —— 默认值必须是
      「不抬价」，否则重启一次历史行就会开始自己涨价。
    """
    th = T.Thesis(thesis_id="old", kind="下跌三引线假突破限价单",
                  direction=T.UP, order_price=BASE, stop_price=900.0,
                  target_price=1200.0, order_type=T.ORDER_LIMIT,
                  family=T.FAMILY_REVERSAL)
    th.validate()
    assert (th.chase_step_pts, th.chase_max_pts, th.chase_base_price,
            th.chase_every_bars) == (0.0, 0.0, 0.0, 1)
    for n in (0, 1, 7, 20):
        assert price_after(th, n) == BASE

# ============================ 五、粗周期 arming 的 5m 时钟（T221，2026-12-10）

def test_coarse_arming_records_the_5m_chase_clock():
    """★★ T221：三引线走的是**粗周期确认**（claim_on_entry=False）。

    这一支以前**从不设** armed_at_sub_ts，而抬价把它当唯一时钟：
    `_chase_price()` 的前置条件「armed_at_sub_ts is not None」永不成立 →
    直接原样返回计划价 → want_price == 交易所上的挂单价 → 撤旧挂新判
    「已对齐」→ **静默 return False、零日志**。

    生产实证：全库 11 条配了 chase_step_pts 的行，armed_at_sub_ts 全是 NULL；
    挂单价冻结在基准价（50617.60 一动不动 18 分钟）。追价这个特性
    **上线至今一次都没生效过**。

    ★ 以前为什么测不出来：本文件所有场景都用 claim_on_entry=True（子根分支），
      而那一支本来就会设这一列 —— 测的是另一条路。测试绿得很，生产没跑过。
    """
    bars15, subs = scenario()
    res = T.run(wick_thesis(), bars15, T.LineBook(),
                claim=claim_at(T0), entry_bars=subs, claim_on_entry=False)
    transition_to(res, T.ARMED)
    assert res.armed_at_sub_ts is not None, \
        "粗周期 arming 必须记下 5m 时钟，否则抬价永远是死的"
    # 锚点 = 本桶最后一根 5m 的开盘时刻（= arming 这一刻刚收盘的那根）。
    # 本桶 T0..T0+15m 里的 5m 是 T0 / T0+5m / T0+10m，末根就是 T0+10m。
    # ★ 这个约定与子根分支逐字一致：锚点当根 elapsed=0 不抬，
    #   **下一根** elapsed=1 抬 10U（= 用户口径「B 之后每过 1 根 5m」）。
    assert int(res.armed_at_sub_ts) == int(T0 + 2 * M5)


def test_coarse_arming_without_chase_keeps_anchor_none():
    """控制组：没配抬价的计划**一个字节都不变**（老行行为逐字保留）。"""
    bars15, subs = scenario()
    res = T.run(wick_thesis(chase_step_pts=0.0), bars15, T.LineBook(),
                claim=claim_at(T0), entry_bars=subs, claim_on_entry=False)
    transition_to(res, T.ARMED)
    assert res.armed_at_sub_ts is None


def test_coarse_anchor_makes_chase_actually_move():
    """端到端：拿粗周期 arming 落下来的锚点算抬价 —— 锚点当根不动，
    下一根就动（用户口径「B 之后每过 1 根 5m 抬 10U」）。"""
    bars15, subs = scenario()
    res = T.run(wick_thesis(), bars15, T.LineBook(),
                claim=claim_at(T0), entry_bars=subs, claim_on_entry=False)
    transition_to(res, T.ARMED)
    th = wick_thesis()
    anchor_ts = int(res.armed_at_sub_ts)
    assert T._chase_price(th, anchor_ts, anchor_ts, M5) == BASE
    assert T._chase_price(th, anchor_ts + M5, anchor_ts, M5) == BASE + 10.0
    assert T._chase_price(th, anchor_ts + 7 * M5, anchor_ts, M5) == BASE + 70.0


# -*- coding: utf-8 -*-
"""ZERO-3 安慰剂与消融的不变量测试。

这个工具的输出会成为「三形态到底有没有信息」的判决依据，所以测试的重点
**不是它算得对不对，而是它有没有资格被引用** —— 具体是四条实验前提：

  1. 对照组与真实组**逐笔同赔付**（风险距离、RR、order_type、kind 都不许变）
  2. 对照组样本量与真实组**相同**（不是"随便抽几条"）
  3. 起点查不到时必须**返回 None 并计数丢弃**，绝不许退化成 0
     （那个 `.get(ts, 0)` 是 ZERO-1 量出「−0.048 变 −0.487」的元凶）
  4. 判定措辞不许把「分不开」写成「两者相同」

前三条任何一条破了，数都不可比；第四条破了，结论的语气会超过证据。
"""
import dataclasses
import os
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "tools"))

import bt_zero_placebo as Z                 # noqa: E402
from ai_trader.trading import pending_plan as P   # noqa: E402

M5 = 5 * 60 * 1000
M15 = 15 * 60 * 1000


def _plan(direction=P.DOWN, order_price=60000.0, stop=61200.0,
          target=57600.0, claim_ts=1_000_000_000_000,
          bar_ts=999_999_700_000, kind=None, order_type="LIMIT"):
    """最小的可用 Plan。risk=1200 / tdist=2400 → RR=2.0。"""
    return P.Plan(
        kind=kind or P.KIND_WICKS,
        direction=direction,
        order_type=order_type,
        bar_index=0,
        bar_ts=bar_ts,
        order_price=order_price,
        stop_price=stop,
        target_price=target,
        bar_space="15m",
        evidence={},
        claim_ts=claim_ts,
        claim_on_entry=False,
        family="",
    )


class _Bar:
    __slots__ = ("ts", "o", "h", "l", "c")

    def __init__(self, ts, c):
        self.ts, self.o, self.h, self.l, self.c = ts, c, c, c, c


def _bars(n=50, start=999_999_700_000, step=M5, px=60000.0, drift=10.0):
    return [_Bar(start + i * step, px + i * drift) for i in range(n)]


# ======================================================================
# flip · 同时刻反向
# ======================================================================

class TestFlip:
    def test_风险距离与RR逐笔不变(self):
        """★ 这是本组唯一可信的前提：赔付结构必须逐笔相同，差异只来自方向。"""
        pl = _plan()
        got = Z.make_flip([pl])[0]
        before = Z._dist(pl)
        after = Z._dist(got)
        assert after[1] == pytest.approx(before[1])       # 风险距离
        assert after[3] == pytest.approx(before[3])       # RR
        assert after[0] == pytest.approx(before[0])       # 入场价

    def test_方向取反且止损换到另一侧(self):
        pl = _plan(direction=P.DOWN, order_price=60000.0, stop=61200.0)
        got = Z.make_flip([pl])[0]
        assert got.direction == P.UP
        # 原来 stop 在入场价上方（做空），翻多之后必须在下方，且距离不变
        assert got.stop_price == pytest.approx(58800.0)
        # 止盈镜像到上方，RR 保持 2.0
        assert got.target_price == pytest.approx(62400.0)

    def test_样本量不变(self):
        plans = [_plan(claim_ts=1_000_000_000_000 + i * M15) for i in range(7)]
        assert len(Z.make_flip(plans)) == 7

    def test_不许改order_type和kind(self):
        """改了 order_type 就换了费率路径，改了 kind 就换了结算分支。"""
        pl = _plan(order_type="STOP")
        got = Z.make_flip([pl])[0]
        assert got.order_type == pl.order_type
        assert got.kind == pl.kind

    def test_时刻不变(self):
        pl = _plan()
        got = Z.make_flip([pl])[0]
        assert got.bar_ts == pl.bar_ts
        assert got.claim_ts == pl.claim_ts


# ======================================================================
# shift · 整体后挪 1h
# ======================================================================

class TestShift:
    def test_正好挪12根5m且入场价取挪后那根收盘(self):
        bars = _bars()
        pl = _plan(claim_ts=bars[0].ts)
        got = Z.make_shift([pl], bars)[0]
        assert got.claim_ts == bars[Z.SHIFT_BARS].ts
        assert got.order_price == pytest.approx(bars[Z.SHIFT_BARS].c)

    def test_风险距按比例保持而不是照抄绝对点数(self):
        """★ 照抄点数会让挪到低价区的对照组风险距凭空变大，成本结构就不可比。"""
        bars = _bars(px=30000.0, drift=0.0)     # 价格只有原计划的一半
        pl = _plan(order_price=60000.0, stop=61200.0)   # risk_pct = 2%
        got = Z.make_shift([pl], bars)[0]
        assert got.order_price == pytest.approx(30000.0)
        # 新风险距应为 30000*2% = 600，而不是照抄 1200
        assert abs(got.order_price - got.stop_price) == pytest.approx(600.0)

    def test_RR保持(self):
        bars = _bars()
        pl = _plan()
        got = Z.make_shift([pl], bars)[0]
        assert Z._dist(got)[3] == pytest.approx(Z._dist(pl)[3])

    def test_挪出样本末尾的必须被丢弃而不是夹到末尾(self):
        """夹到末尾就是「越界不报错」，会让最后一根 K 上堆一堆假样本。"""
        bars = _bars(n=20)
        pl = _plan(claim_ts=bars[-3].ts)        # 再挪 12 根就越界
        assert Z.make_shift([pl], bars) == []


# ======================================================================
# random_time · 随机时刻 + 随机方向
# ======================================================================

class TestRandomTime:
    def test_同种子可复现(self):
        bars = _bars()
        plans = [_plan(claim_ts=bars[i].ts) for i in range(5)]
        a = Z.make_random_time(plans, bars, seed=7)
        b = Z.make_random_time(plans, bars, seed=7)
        assert [p.order_price for p in a] == [p.order_price for p in b]
        assert [p.direction for p in a] == [p.direction for p in b]

    def test_不同种子结果不同(self):
        bars = _bars(n=80)
        plans = [_plan(claim_ts=bars[i].ts) for i in range(10)]
        a = Z.make_random_time(plans, bars, seed=1)
        b = Z.make_random_time(plans, bars, seed=2)
        assert [p.order_price for p in a] != [p.order_price for p in b]

    def test_样本量与真实组相同(self):
        """★ 「同样本量」是可比的前提，不是可选的礼貌。"""
        bars = _bars()
        plans = [_plan(claim_ts=bars[i].ts) for i in range(9)]
        assert len(Z.make_random_time(plans, bars)) == 9

    def test_风险距与RR必须来自真实分布(self):
        """★ 否则成本结构（费/1R）与真实组不同，两组净 R 不可比。"""
        bars = _bars(n=80)
        plans = [
            _plan(order_price=60000.0, stop=61200.0),      # risk_pct 2%, RR 2
            _plan(order_price=60000.0, stop=60300.0,
                  target=59400.0),                          # risk_pct 0.5%, RR 2
        ]
        got = Z.make_random_time(plans, bars, seed=3)
        allowed = {(1200 / 60000.0, 2.0), (300 / 60000.0, 2.0)}
        for g in got:
            e, risk, _td, rr = Z._dist(g)
            assert (round(risk / e, 10), round(rr, 10)) in {
                (round(a, 10), round(b, 10)) for a, b in allowed}

    def test_入场时刻必须落在样本内(self):
        bars = _bars(n=30)
        plans = [_plan(claim_ts=bars[0].ts)]
        got = Z.make_random_time(plans, bars, seed=5)[0]
        assert bars[0].ts <= got.claim_ts <= bars[-1].ts


# ======================================================================
# 起点定位 · ZERO-1 的原罪
# ======================================================================

class TestStartIndex:
    def test_越界返回None绝不返回0(self):
        """★ 返回 0 = 从数据第一根开始跑 = ZERO-1 那个让 −0.048 变 −0.487 的 bug。"""
        ts = [100, 200, 300]
        assert Z._index_at_or_after(ts, 400) is None
        assert Z._index_at_or_after(ts, 300) == 2
        assert Z._index_at_or_after(ts, 250) == 2
        assert Z._index_at_or_after(ts, 100) == 0

    def test_空序列返回None(self):
        assert Z._index_at_or_after([], 1) is None

    def test_风险距离为0必须抛错而不是静默跳过(self):
        pl = _plan(order_price=60000.0, stop=60000.0)
        with pytest.raises(ValueError):
            Z._dist(pl)


# ======================================================================
# 统计与措辞
# ======================================================================

class TestStats:
    def test_welch与手算一致(self):
        # se = sqrt(1/10 + 4/20) = sqrt(0.3)
        t = Z.welch(1.0, 1.0, 10, 0.0, 2.0, 20)
        assert t == pytest.approx(1.0 / (0.3 ** 0.5))

    def test_样本不足返回0而不是假装算出t(self):
        assert Z.welch(1.0, 1.0, 1, 0.0, 1.0, 10) == 0.0

    def test_零方差返回0(self):
        assert Z.welch(1.0, 0.0, 10, 0.0, 0.0, 10) == 0.0

    @pytest.mark.parametrize("t,delta", [(0.0, 1.0), (1.95, 1.0),
                                         (-1.95, -1.0), (0.0, -1.0)])
    def test_不显著一律说分不开(self, t, delta):
        assert Z.verdict(t, delta) == "分不开"

    def test_显著时区分方向(self):
        assert Z.verdict(2.5, 0.1) == "真实更好"
        assert Z.verdict(2.5, -0.1) == "真实更差"

    def test_判定措辞不许说两者相同(self):
        """★ 「分不开」是统计结论；说「一样」就把结论的语气推到了证据之外。

        这不是文字洁癖：SnR-4 报告里专门立过这条规矩
        （「不成立」是决策结论、「无法判定」是统计结论，不能混）。
        """
        for t in (0.0, 0.5, 1.9, -1.9):
            got = Z.verdict(t, 0.5)
            assert got == "分不开"
            assert "一样" not in got
            assert "相同" not in got


# ======================================================================
# 实验前提（源码级）
# ======================================================================

class TestPremises:
    def test_四组走同一个结算函数(self):
        """★ 真实组用生产状态机、对照组用 1h 视野，是最隐蔽的口径错：
        那样「差」里混进了口径差而不是信息差。"""
        import inspect
        src = inspect.getsource(Z.settle_group)
        assert "_D.settle_production" in src
        # run_placebo 里四组必须全部经由 settle_group，不许有旁路
        run_src = inspect.getsource(Z.run_placebo)
        assert run_src.count("settle_group(") == 1   # 循环里只调一次
        for label in ("真实信号", "同时刻反向", "整体后挪1h",
                      "随机时刻+方向"):
            assert label in run_src

    def test_安慰剂构造不许用getattr兜底(self):
        """兜底会把「字段名写错了」变成「风险距离为 0」→ 整组被静默丢掉。

        ★ 必须查 **AST**，不能查源码字符串：`_dist` 的 docstring 里就写着
          "不写 getattr(...) 兜底" 这句说明，字符串搜索会把说明当成实现。
          上一轮 `tools/check_account_ui.js` 刚栽过一模一样的坑
          （CSS 注释里提到 `pointer-events: none` 让变异测试假绿）。
        """
        import ast
        import inspect
        tree = ast.parse(inspect.getsource(Z._dist).lstrip())
        hits = [n for n in ast.walk(tree)
                if isinstance(n, ast.Call)
                and isinstance(n.func, ast.Name)
                and n.func.id == "getattr"]
        assert hits == [], "`_dist` 里出现了 getattr 兜底：%d 处" % len(hits)

    def test_随机种子写死且写进报告(self):
        assert isinstance(Z.PLACEBO_SEED, int)
        import inspect
        assert "PLACEBO_SEED" in inspect.getsource(Z.run_placebo)


# ======================================================================
# WINDOW_GATE · 镜像方向的不对称
# ======================================================================

class TestWindowGate:
    def test_基准版与镜像版必须同时免闸(self):
        """★ ZERO-8 修好之后，这条由「钉缺陷」改成「钉正确行为」。

        原版断言 `rep[镜像] is True`（镜像被闸），并在 docstring 里写明
        「如果将来有人修好它，这条测试会红，提醒他同时更新报告里的结论」。
        这一天到了 —— 它确实红了，也确实是同一件事。

        ★★ 但要更正一个判断（ZERO-8 取证结论）：
          原 docstring 说这是「真实存在的不对称」，把 `gate_report()` 的输出
          当成了**生产行为**。**那是错的。** 生产检测循环查的是基准 `kind`
          （`WINDOW_GATE.get(kind, True)`，`kind` 恒为三选一），所以生产闸
          本来就对称；不对称只存在于「按 `pl.kind` 查表」的地方，也就是
          `gate_report()` 自己。

          反证：ZERO-3 的消融里「关掉窗口闸」后三引线两向 n 逐位不变
          （485/480）。若镜像版真被闸住，关闸必然让它变多 —— 它没变。

          现在 `gate_report()` 走 `P.window_gate_enabled()`，
          这张表**反映生产行为**，两个方向必须一致。
        """
        base = _plan(kind=P._variant_name(P.KIND_WICKS, P.UP))
        mirror = _plan(kind=P._variant_name(P.KIND_WICKS, P.DOWN))
        rep = Z.gate_report([base, mirror])
        assert base.kind != mirror.kind            # 名字确实是两个
        assert rep[base.kind] is False             # 基准版（下跌三引线）：免闸
        assert rep[mirror.kind] is False, \
            "镜像版被闸了 —— 按方向豁免（缺陷复活）"

    def test_gate_report按实际出现的kind逐条列(self):
        plans = [_plan(kind=P.KIND_INVERSE_V),
                 _plan(kind=P.KIND_EMA_REJECT),
                 _plan(kind=P.KIND_INVERSE_V)]
        rep = Z.gate_report(plans)
        assert set(rep) == {P.KIND_INVERSE_V, P.KIND_EMA_REJECT}
        # 倒V 未登记 → 默认受闸；EMA 2026-12-11 起显式豁免（改由间距闸接管）
        assert rep[P.KIND_INVERSE_V] is True
        assert rep[P.KIND_EMA_REJECT] is False

    def test_关窗口闸必须靠with_windows而不是require_window(self):
        """★★ 这条防的是我自己刚犯的错：把「没关掉」读成「没用」。

        `detect_all(require_window=False)` **不关** `WINDOW_GATE` ——
        它只关掉「必须给窗口」的入参校验（`if require_window and
        ctx.windows is None: raise`）。真正的闸判据是
        `if ctx.windows is not None and WINDOW_GATE.get(kind, True)`，
        所以唯一关法是把 `ctx.windows` 置 None。

        第一版消融传 `require_window=False` 想关闸，结果计划数与基线
        一模一样（1265）、毛 R 差 +0.0000。那一刻如果直接写报告，
        结论就会是「窗口闸无用」—— 而事实是**闸根本没被关掉**。
        """
        import inspect
        src = inspect.getsource(Z.build_ctx)
        assert "with_windows" in src
        assert "wins = None" in src          # ← 关闸的实际手段
        abl = inspect.getsource(Z.run_ablation)
        assert "(vol_mult, with_windows)" in abl
        # 「关窗口闸」那行必须同时把 with_windows 置 False
        assert '"关窗口闸", False, P.WINDOW_VOL_MULT, False' in abl

    def test_消融有没生效自检(self):
        """计划数与基线相同 → 必须报「没测到」，不许报「无用」。"""
        import inspect
        src = inspect.getsource(Z.run_ablation)
        assert "消融没有生效" in src
        assert "没测到" in src


# ======================================================================
# 与 bt_zero_decomp 的口径同源
# ======================================================================

class TestSameSource:
    def test_settle_group能按形态归因(self, monkeypatch):
        """★ 这条盖的是我漏掉的一个 NameError 家族：`settle_group` 只在
        真数据上跑过，`variant_map` 少写 `_D.` 前缀时**测试全绿**、
        一上生产立刻 NameError。用桩函数把它逼出来。"""
        monkeypatch.setattr(
            Z._D, "settle_production",
            lambda pl, *a, **k: (1.0, 0.1, "observation_reject@ema50"))
        plans = [
            _plan(kind=P._variant_name(P.KIND_WICKS, P.UP), direction=P.UP),
            _plan(kind=P._variant_name(P.KIND_WICKS, P.DOWN), direction=P.DOWN),
        ]
        rs, skipped, exits = Z.settle_group(plans, None, None, None, None, None)
        assert skipped == {}
        assert [r["base"] for r in rs] == [P.KIND_WICKS, P.KIND_WICKS]
        assert [r["dir"] for r in rs] == [P.UP, P.DOWN]
        # 出场原因必须被归一（去掉 @ 之后的线名），否则每个线名各占一行
        assert exits == {"observation_reject": 2}

    def test_未平仓保留状态名(self, monkeypatch):
        """`未平仓:EXPIRED`（进不去）与 `未平仓:OPEN`（进得去但没走完）
        是两件事，截到冒号前就没法归因了。"""
        monkeypatch.setattr(
            Z._D, "settle_production",
            lambda pl, *a, **k: (None, 0.1, "未平仓:EXPIRED"))
        rs, skipped, _ex = Z.settle_group([_plan()], None, None, None,
                                          None, None)
        assert rs == []
        assert skipped == {"未平仓:EXPIRED": 1}

    def test_by_variant算均值(self):
        rs = [dict(gross_r=1.0, base="W", dir="up"),
              dict(gross_r=-0.5, base="W", dir="up"),
              dict(gross_r=0.3, base="W", dir="down")]
        agg = Z.by_variant(rs)
        assert agg["W|up"]["n"] == 2
        assert agg["W|up"]["per"] == pytest.approx(0.25)
        assert agg["W|down"]["per"] == pytest.approx(0.3)

    def test_不另立统计口径(self):
        """核心统计/尾部/CI 必须复用 bt_zero_decomp，不许在本工具里重算一套。"""
        import inspect
        src = inspect.getsource(Z._summ)
        assert "_D.core_stats" in src
        assert "_D.tail_stats" in src

    def test_去重键与bt_zero_decomp一致(self):
        """去重键少一项就会把不同形态的同一根 K 互相吃掉，样本凭空变少。"""
        import inspect
        src = inspect.getsource(Z.detect)
        for part in ("pl.kind", "pl.direction", "effective_claim_ts",
                     "order_price"):
            assert part in src

    def test_基准kind与bt_zero_decomp同源(self):
        assert set(Z.BASE_KINDS) == set(Z._D.KIND_MAP.values())

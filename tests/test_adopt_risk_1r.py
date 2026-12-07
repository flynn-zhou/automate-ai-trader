# -*- coding: utf-8 -*-
"""I3：1R 必须是「引擎真正会用的那个数」，而且算得出来就不许说算不出来。

2026-12-02 生产现象（部署后每 5 分钟刷一条）：

    09:46:49 ERROR [不变量 I3·致命] 接管仓的 1R（38.298786）与你自己止损
             那一档（37.169395）不一致，差 1.0 倍
    10:12:19 ERROR [不变量 I3·致命] 接管仓的 1R 不是有限正数
             （risk=None，entry=59947.24，qty=0.05）

两个不同的毛病，同一个根：

    · `risk=None` —— `_invariant_snapshot()` 递给 invariants 的是
      `adopted_pos` 的**裸 dict**，里面只有 `_bridge_real_stop` 写过的
      `r_dist`/`user_stop`。刚重启时桥接还没跑，两个键都没有 →
      1R「算不出来」。可它其实**算得出来**，只是还没人算。

    · 「不一致」—— `r_dist` 是**一个被缓存下来的点距离**（桥接那一刻按
      当时 entry 算的），而 I3 拿它跟**当前** entry 重算的期望值比。
      entry 一变（合并接管 59965.98 → 59947.24）就漂，差 3%。
      而 `%.1f` 的「差 1.0 倍」把**比值**印成**倍数差**，
      会让人去查「谁把口径换成了名义金额」，真凶只是 entry 变了。

    · 还有第三层，是这仓库反复踩的那一族：`GuardPosition.initial_risk`
      （守卫决策时算的）和 invariant 读的 `slot["initial_risk"]`
      是**同一概念的两处计算** —— 槽里从来没有这个键，
      所以 I3 从来没检查过引擎真正会用的那个数。

★ 这组测试守的四条不变量：

    1. 算得出来（用户止损已知 / r_dist 在）就不许报「算不出来」
    2. 真的算不出来 → 提示（WARN），不是致命（FATAL）——
       那件事 I2 已经报过；用查不出问题的判据喊致命，人很快学会无视它
    3. 1R 与用户止损不符（>2%）**仍然致命** —— 闸不能变哑
    4. `r_dist` 每次桥接都按当前 entry 重算，绝不留下过期缓存
"""
import pytest

from ai_trader.config import AppCfg
from ai_trader.trading import invariants as INV
from ai_trader.trading.engine import DecisionEngine
from ai_trader.trading.position_guard import GuardConfig
from ai_trader.trading.trend import TrendStrategy

ENTRY = 59947.24
QTY = 0.05
USER_STOP = 59200.0


def _slot(**kw):
    s = {"side": "long", "qty": QTY, "entry": ENTRY, "stop": 0.0,
         "liq": 54000.0}
    s.update(kw)
    return s


def _i3(**kw):
    """跑**1 轮**自检。T168 之后：只复现一轮的降为提示。"""
    vs = INV.check(INV.Snapshot(adopted=_slot(**kw), price=ENTRY,
                                guard_cfg=GuardConfig()))
    return [v for v in vs if v.code == "I3"]


def _i3_rounds(rounds, **kw):
    """同一份快照连续判 rounds 轮（T168：连续 3 轮才致命）。

    ★ 必须复用同一个 Snapshot 实例：连续轮次记在快照的 i3_streak 上，
      每轮新建一份就等于每轮都是「第 1 轮」，永远升不到致命。
    """
    snap = INV.Snapshot(adopted=_slot(**kw), price=ENTRY,
                        guard_cfg=GuardConfig())
    got = []
    for _ in range(int(rounds)):
        got = [v for v in INV.check(snap) if v.code == "I3"]
    return got


# ----------------------------------------------------------------------
# 一、算得出来就不许说算不出来
# ----------------------------------------------------------------------

def test_重启后桥接还没跑_是提示不是致命():
    """没有 user_stop、没有 r_dist、没有 initial_risk —— 1R 确实无从算起。

    ★ 但这不等于「1R 坏了」。`1R 坏了` 指的是**算出来的数错了**，
      那种情况下面几条测试会致命。这里只是「还没有依据」，
      而依据缺失已经由 I2 报过（"接管仓看不到用户的真实止损"）。
      一条查不出问题的致命告警，代价是每次重启都刷一条，人被训练成无视它。
    """
    vs = _i3()
    assert vs, "什么都不报也不对：至少该提示「R 口径缺失」"
    assert all(v.severity == INV.WARN for v in vs), (
        u"1R 算不出来被判成了致命：%r" % ([(v.severity, v.detail) for v in vs],))
    assert "无法确定" in vs[0].detail


def test_用户止损已知_1R_当场就能算出来():
    """只有 user_stop、没有 r_dist / initial_risk → 1R = |entry−stop|×qty。"""
    vs = _i3(user_stop=USER_STOP)
    assert not vs, (
        u"用户止损是已知的，1R 明明算得出来，却报了 %r"
        % ([v.detail for v in vs],))


def test_槽里已经写好_initial_risk_就不必自己算():
    """守卫算过的值优先（那才是引擎真正会用的数）。"""
    want = abs(ENTRY - USER_STOP) * QTY
    vs = _i3(user_stop=USER_STOP, initial_risk=want)
    assert not vs


# ----------------------------------------------------------------------
# 二、闸不能变哑
# ----------------------------------------------------------------------

def test_1R与用户止损不符仍然致命():
    """生产现场那个形状：r_dist 是旧 entry 算的，entry 已经变了。

    旧 r_dist 765.98（按 59965.98 算） vs 现在 |59947.24−59200| = 747.24
    → 1R 差 3%，必须仍然致命，否则这道闸就废了。
    """
    # ★ T168（2026-12-07 用户裁决）：第一轮只提示，连续 3 轮才致命。
    #   这不是放宽判据 —— 判据一字未动，改的是「什么时候算致命」：
    #   合并接管/加仓留下的瞬时态撑不过一两轮桥接，而真正的 1R 坏掉是永久的。
    first = _i3(user_stop=USER_STOP, r_dist=765.98)
    assert first and first[0].severity == INV.WARN, (
        u"第 1 轮就喊致命 → 又会制造告警疲劳：%r" % (first,))
    vs = _i3_rounds(3, user_stop=USER_STOP, r_dist=765.98)
    assert vs and vs[0].severity == INV.FATAL, (
        u"连续 3 轮都与用户止损不符却没报致命：%r" % (vs,))
    assert "不一致" in vs[0].detail


def test_1R与用户止损不符的文案要说清几倍和百分之几():
    """★ 原来写「差 %.1f 倍」，3% 的偏差印成「差 1.0 倍」——"""
    vs = _i3(user_stop=USER_STOP, r_dist=765.98)
    d = vs[0].detail
    assert "倍" in d and "%" in d, u"文案没说清是几倍/百分比：%r" % (d,)
    assert "差 1.0 倍" not in d, (
        u"还留着「差 1.0 倍」这种把比值当倍数差的写法：%r" % (d,))


def test_1R小于两倍手续费是提示():
    """1R 存在但比成本还小：达到 1R 的止盈实际上是亏的。"""
    vs = _i3(user_stop=ENTRY - 0.01, guard_cfg_note="")   # r_dist 走 user_stop
    vs = [v for v in INV.check(INV.Snapshot(
        adopted=_slot(user_stop=ENTRY - 0.01), price=ENTRY,
        guard_cfg=GuardConfig(fee_bps=5.0))) if v.code == "I3"]
    assert vs and vs[0].severity == INV.WARN, (
        u"1R 小于两倍手续费应是提示，实际 %r" % (vs,))


# ----------------------------------------------------------------------
# 三、r_dist 绝不留下过期缓存（引擎侧）
# ----------------------------------------------------------------------

class _Hub:
    def publish(self, *a, **k):
        pass


class _Feed:
    def __init__(self, px=ENTRY):
        self.last_price = px
        self.cfg = AppCfg()
        self.hub = _Hub()
        self.src = "WS"
        self.bar_hooks = []
        self.agg = self


class _Ex:
    name = "live"

    async def position(self):
        return {"qty": QTY, "entry": ENTRY, "side": "long"}

    async def equity(self):
        return {"equity": 100.0, "position_qty": QTY}

    async def mark_price(self):
        return ENTRY


class _DB:
    """只提供 `working_orders`：桥接要读交易所侧那几张止损单。"""

    def __init__(self, stop_price):
        self.stop_price = stop_price
        self.risks = []

    def working_orders(self, active_only=True, limit=50):
        return [{"purpose": "stop", "reduce_only": 1, "side": "SELL",
                 "qty": QTY, "stop_price": self.stop_price,
                 "client_order_id": "aos_stop_x"}]

    def log_risk(self, k, m):
        self.risks.append((k, m))

    def log_decision(self, *a, **k): pass
    def log_order(self, d): pass
    def log_fill(self, d): pass
    def log_equity(self, d): pass

    def log_trade(self, d):
        return 1

    def close_trade(self, d): pass
    def open_trade(self):
        return None


def _engine(stop_price=USER_STOP):
    cfg = AppCfg()
    cfg.trading.strategy = "trend"
    cfg.trading.exec_market = "live"
    cfg.trading.sma_lookback = 5
    db = _DB(stop_price)
    e = DecisionEngine(cfg, _Feed(), _Ex(), db, guard=None)
    e.trend = TrendStrategy(cfg.trading, symbol="BTCUSDT")
    e.trend.seeded = True
    e.trend.need_reconcile = False
    e.adopted_pos = {"side": "long", "qty": QTY, "entry": ENTRY, "stop": 0.0,
                     "target": 0.0, "entry_ts": 1, "bars": 0,
                     "best": ENTRY, "worst": ENTRY, "trade_id": 1,
                     "max_hold_bars": 10 ** 9,
                     "open_reason": "实盘对账接管", "fee": 0.0,
                     "origin": "manual", "paper": 0}
    return e, db


def test_桥接登记用户止损并算出1R():
    e, _db = _engine()
    e._bridge_real_stop()
    slot = e.adopted_pos
    assert slot["user_stop"] == pytest.approx(USER_STOP)
    assert slot["r_dist"] == pytest.approx(ENTRY - USER_STOP, abs=1e-6)
    assert slot["initial_risk"] == pytest.approx((ENTRY - USER_STOP) * QTY)
    assert slot["stop"] == 0.0, "裁决 C：系统不许接管止损"


def test_entry变了_桥接必须重算r_dist():
    """★ 生产现场：合并接管把 entry 从 59965.98 改成 59947.24，
    而 user_stop 没变 —— 旧写法「止损没变就 continue」会把
    765.98 这个过期距离一直留在槽里，于是 I3 每 5 分钟报一次。"""
    e, _db = _engine()
    e._bridge_real_stop()
    assert e.adopted_pos["r_dist"] == pytest.approx(ENTRY - USER_STOP, abs=1e-6)

    e.adopted_pos["entry"] = 59900.0          # entry 变了（合并/重新接管）
    e._bridge_real_stop()
    assert e.adopted_pos["r_dist"] == pytest.approx(700.0, abs=1e-6), (
        u"entry 变了 r_dist 却没刷新（还是 %r）—— I3 会一直误报"
        % (e.adopted_pos["r_dist"],))
    assert e.adopted_pos["initial_risk"] == pytest.approx(700.0 * QTY)


def test_刷新之后I3不再误报():
    """端到端：桥接刷新 → 快照 → I3 干净。"""
    e, _db = _engine()
    e.adopted_pos["entry"] = 59900.0
    e.adopted_pos["user_stop"] = USER_STOP    # 用户止损已知（桥接早就登记过）
    e.adopted_pos["r_dist"] = 765.98          # 但距离是按旧 entry 算的
    # ★ T168：连续 3 轮都报才算致命（第 1 轮是「仓位刚变、1R 还没跟上」）。
    snap = INV.Snapshot(adopted=dict(e.adopted_pos), price=59900.0,
                        guard_cfg=GuardConfig())
    for _ in range(2):
        INV.check(snap)
    vs = [v for v in INV.check(snap) if v.code == "I3"]
    assert vs and vs[0].severity == INV.FATAL, (
        "过期缓存连续 3 轮都没被抓到（这条确认闸是活的）")

    e._bridge_real_stop()                     # 桥接会按当前 entry 重算
    vs = [v for v in INV.check(INV.Snapshot(
        adopted=dict(e.adopted_pos), price=59900.0,
        guard_cfg=GuardConfig())) if v.code == "I3"]
    assert not vs, u"刷新之后仍在报：%r" % ([v.detail for v in vs],)

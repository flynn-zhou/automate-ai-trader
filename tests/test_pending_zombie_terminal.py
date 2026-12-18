# -*- coding: utf-8 -*-
"""T220：僵尸判据必须落终态，不能只是当轮软拒绝。

2026-12-10 生产实证（用户当天亲眼看到的那张单）：

    08:00 ~ 17:45  同一条计划每 15 分钟重试一次，pending_thesis_actions
                   里攒了 40 条 place_order（39 条 applied=0）
    僵尸闸          从上到下咬了 26 次，每次都写「判定为僵尸计划，
                   不再重试，也不再为它撤任何人的单」
    17:45          第 40 次因为保证金恰好够了，**真的挂了出去**
                   —— 挂的是一条 10 小时前、入场价比现价高 5.9% 的信号

用户原话：「我看到生产有一条挂单，貌似是之前的做空挂单，突然出现了，
我记得过期很久了呢」。

根因不是阈值不对，是**判据下了结论、状态没跟上**：GateResult 只约束
这一轮，计划状态仍是 EXPECTED，于是每一根 K 都从零重新评估一遍。
这和 T218 那个「只投动作不执行 → 谎报已撤」是同一类错误形状。

本文件钉死：

  ① 到达上限 → state 必须写 INVALIDATED（不是「下次再说」）。
  ② 用 INVALIDATED 而不是 CANCELLED：它从来没挂出去过，「撤单」会让
     复盘以为交易所上曾经有过一张我们的单。
  ③ 失败计数只数 applied=0。判据现在会写终态（不可逆），
     把「撤旧单按新价重挂」那种健康计划的成功挂单也数进来就会误杀。
  ④ 僵尸闸不许碰交易所（一张单都不撤）。
  ⑤ 幂等：同一轮重复调用不许把 note 改来改去、不许抛。
"""
import asyncio
import os
import sys
from types import SimpleNamespace

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest

from ai_trader.trading import engine as E
from ai_trader.trading import events as EV
from ai_trader.trading import pending_thesis_store as PTS
from ai_trader.trading import thesis as T


@pytest.fixture(autouse=True)
def _loop_guard():
    lp = asyncio.new_event_loop()
    asyncio.set_event_loop(lp)
    try:
        yield lp
    finally:
        # ★ 收尾**留一个可用的空循环**，不要 set_event_loop(None)：
        #   py3.9 下 get_event_loop() 遇到置空会直接抛 RuntimeError，
        #   而同一次 pytest 运行里别的测试文件（例如
        #   test_pending_margin_gate.py）正是靠 get_event_loop() 拿循环的。
        #   单跑通过、连跑全红，就是这么来的。
        try:
            lp.close()
        finally:
            asyncio.set_event_loop(asyncio.new_event_loop())


def _run(coro):
    return asyncio.get_event_loop().run_until_complete(coro)


class _Ex:
    name = "paper"
    supports_pending = True

    def __init__(self):
        self.cancelled = []

    async def available_margin(self):
        return 1000.0

    async def open_orders(self, symbol=None):
        return []

    async def query_order(self, order_id="", client_id="", symbol=None):
        return SimpleNamespace(working=True)

    async def cancel_order(self, order_id="", client_id="", symbol=None):
        self.cancelled.append(client_id or order_id)
        return True


class _DB:
    def __init__(self):
        self.risks = []

    def log_risk(self, kind, detail=""):
        self.risks.append((kind, str(detail)))

    def kinds(self):
        return [k for k, _ in self.risks]


def _row(tid, state=T.EXPECTED, bar_ts=1796876100000):
    return {"thesis_id": tid, "kind": "上涨三引线假突破限价单",
            "side": "down", "state": state, "bar_ts": bar_ts,
            "order_price": 50617.6, "stop_price": 50992.75,
            "target_price": 49000.0, "filled_ts": 0, "exit_ts": 0,
            "next_index": 0, "next_bar_ts": 0}


def _eng(tmp_path, tid="t1", stale=""):
    store = PTS.PendingThesisStore(str(tmp_path / "p.db"))
    store.upsert_thesis(_row(tid))
    st = SimpleNamespace()
    st.ex = _Ex()
    st.db = _DB()
    st.pending = store
    st.account = None
    st._sizing_params = lambda: {"sizing.leverage": 22.0}

    # 「价位已失效」判据：默认不成立（返回空串），需要时由测试注入原因。
    async def _stale(_tid, _intent):
        return stale

    st._stale_entry_reason = _stale
    for name in ("_gate_pending_margin", "_place_attempts",
                 "_settle_pending_thesis", "_pending_need_margin",
                 "_reclaim_margin", "_is_ours", "_push"):
        setattr(st, name, getattr(E.DecisionEngine, name).__get__(st))
    return st, store


def _intent(tid="t1"):
    return EV.EntryIntent(strategy="pending", side="long",
                          entry=50617.6, stop=50992.75, order_type="LIMIT",
                          client_id="AI-pend-1", thesis_id=tid)


def _seed(store, tid, n, applied=False, start=1796876100000):
    """种 n 条 place_order 动作。每条 bar_ts 不同，否则主键会去重。"""
    for i in range(n):
        bt = start + i * 900000
        store.put_action(thesis_id=tid, kind="place_order",
                         state_after=T.EXPECTED, bar_ts=bt)
        if applied:
            store.mark_applied(tid, "place_order", bt)


def _gate(st):
    # ctx 给一对合规数：这一条链的两道前置判据（失效/僵尸）都排在
    # 撤单凭证之前，不需要真的走到撤单。
    return _run(st._gate_pending_margin(_intent(),
                                        {"qty": 0.01, "risk_actual": 8.0,
                                         "risk_cap": 8.0}))


# ---------------------------------------------------------------- 计数口径
def test_failed_attempts_are_counted(tmp_path):
    st, store = _eng(tmp_path)
    _seed(store, "t1", 3)
    assert st._place_attempts("t1") == 3


def test_successful_places_do_not_count(tmp_path):
    """★ 守卫（T220 收紧的口径）：判据现在写终态、不可逆，
    所以「撤旧单按新价重挂」那种健康计划的成功挂单**不许**计入。"""
    st, store = _eng(tmp_path)
    _seed(store, "t1", E.MAX_PLACE_ATTEMPTS + 3, applied=True)
    assert st._place_attempts("t1") == 0


def test_mixed_counts_only_failures(tmp_path):
    st, store = _eng(tmp_path)
    _seed(store, "t1", 2, applied=False, start=1796876100000)
    _seed(store, "t1", 5, applied=True, start=1796976100000)
    assert st._place_attempts("t1") == 2


# ------------------------------------------------ 核心：到上限必须落终态
def test_zombie_at_cap_marks_invalidated(tmp_path):
    """★★ 本任务的核心回归。

    初态必须**没有任何成交/平仓事实**（EXPECTED），这样
    _block_state_rewind 的旧分支都挡不住，能让它变绿的只有新写的路径。
    """
    st, store = _eng(tmp_path)
    _seed(store, "t1", E.MAX_PLACE_ATTEMPTS)

    res = _gate(st)

    assert res is not None and res.ok is False, "当轮仍然必须拒绝挂单"
    assert store.get("t1")["state"] == T.INVALIDATED
    assert "pending_zombie_plan" in st.db.kinds()


def test_zombie_note_says_how_many(tmp_path):
    st, store = _eng(tmp_path)
    _seed(store, "t1", E.MAX_PLACE_ATTEMPTS)
    _gate(st)
    note = str(store.get("t1").get("note") or "")
    assert str(E.MAX_PLACE_ATTEMPTS) in note
    assert "INVALIDATED" not in note  # note 写人话，不写状态机常量


def test_zombie_below_cap_does_not_touch_state(tmp_path):
    """控制组：没到上限时**不许**写终态（否则这道闸就成了误杀机器）。"""
    st, store = _eng(tmp_path)
    _seed(store, "t1", E.MAX_PLACE_ATTEMPTS - 1)
    _gate(st)
    assert store.get("t1")["state"] == T.EXPECTED


def test_zombie_does_not_cancel_anything(tmp_path):
    """★ 僵尸闸只读不写交易所：它连一张单都不该撤（旧注释的承诺）。"""
    st, store = _eng(tmp_path)
    _seed(store, "t1", E.MAX_PLACE_ATTEMPTS)
    _gate(st)
    assert st.ex.cancelled == []


def test_zombie_is_idempotent(tmp_path):
    """同一轮重复调用：第二次 mark_terminal 返回 False，note 不许被改写。"""
    st, store = _eng(tmp_path)
    _seed(store, "t1", E.MAX_PLACE_ATTEMPTS)
    _gate(st)
    first = str(store.get("t1").get("note") or "")
    _gate(st)
    assert store.get("t1")["state"] == T.INVALIDATED
    assert str(store.get("t1").get("note") or "") == first


def test_zombie_settle_missing_store_method_does_not_raise(tmp_path):
    """★ 纪律：本闸会被 SimpleNamespace 假引擎单独调用，
    没有 _settle_pending_thesis 时当作「这层不适用」，绝不能抛。"""
    st, store = _eng(tmp_path)
    _seed(store, "t1", E.MAX_PLACE_ATTEMPTS)
    delattr(st, "_settle_pending_thesis")
    res = _gate(st)
    assert res is not None and res.ok is False
    assert store.get("t1")["state"] == T.EXPECTED

# ============================================ 失效判据也要落终态（T220-b）
#
# 部署之后当场发现的第二个漏：僵尸判据落了终态，但**失效判据排在它前面**。
# 生产上那条最该收口的行（10 小时旧信号、失败 28 次）每 15 分钟在失效这里
# 被软拒绝一次，永远停在 EXPECTED —— 压根走不到僵尸判据。
# 两种判据、同一种错误形状：判据下了结论，那一句只约束这一轮。

def test_stale_with_enough_failures_is_closed(tmp_path):
    """持续失效（已失败挂单达阈值）→ 必须落 INVALIDATED。"""
    st, store = _eng(tmp_path, stale="入场 48787.90 高于现价 47874.12")
    _seed(store, "t1", E.STALE_KILL_AFTER_FAILURES)
    res = _gate(st)
    assert res is not None and res.ok is False
    assert store.get("t1")["state"] == T.INVALIDATED
    assert "pending_stale_entry" in st.db.kinds()


def test_stale_alone_does_not_kill_the_plan(tmp_path):
    """★ 一次失效**不许**杀计划：这里比的是当下标记价，
    一根插针就能让它成立一次，而计划下一根可能就好了。"""
    st, store = _eng(tmp_path, stale="入场 48787.90 高于现价 47874.12")
    _seed(store, "t1", E.STALE_KILL_AFTER_FAILURES - 1)
    res = _gate(st)
    assert res is not None and res.ok is False
    assert store.get("t1")["state"] == T.EXPECTED, \
        "失效一次就写终态 = 一次插针杀掉一条好计划"


def test_stale_uses_its_own_threshold_not_the_zombie_one(tmp_path):
    """两道判据的阈值必须分开：失效 2 次、僵尸 3 次（2026-12-17 S4 裁决 12→3）。
    如果哪天有人把失效也接到 MAX_PLACE_ATTEMPTS 上，这条会红。"""
    assert E.STALE_KILL_AFTER_FAILURES < E.MAX_PLACE_ATTEMPTS

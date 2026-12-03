# -*- coding: utf-8 -*-
"""执行链路（EXEC-FLOW）：信号成立之后发生了什么。

来源（用户原话，2026-12-03）：

    「信号出了，一直被拒绝下单或者说没下单成功，原因是什么？
      成功了现在是什么状态，什么时间下的单，预计剩余等待时间撤单，
      这些过程我希望在账户流程表达出来」

这块面板的全部推导都在 `app._exec_flow_one()` 里（前端只画不猜），
所以这里直接钉那个函数 —— 它一旦算错，页面会**很自信地显示错的结论**，
比不显示更危险。
"""
from __future__ import annotations

import time

from ai_trader.web.app import _exec_flow_one

NOW = int(time.time() * 1000)
TID = "下跌三引线假突破限价单|up|1796293500000|53478.1000"


def _row(**kw):
    r = {
        "thesis_id": TID,
        "kind": "下跌三引线假突破限价单",
        "direction": "up",
        "order_price": 53478.1,
        "stop_price": 53365.77,
        "target_price": 52800.0,
        "order_type": "LIMIT",
        "state": "EXPECTED",
        "bar_ts": NOW - 3 * 3600 * 1000,
        "horizon_min": 0,
        "horizon_bars": 0,
    }
    r.update(kw)
    return r


def _act(kind, ts, applied=0, state_after="", price=0.0):
    return {"kind": kind, "created_ts": ts, "bar_ts": ts,
            "applied": 1 if applied else 0,
            "state_after": state_after, "price": price}


# ------------------------------------------------------- 一直没挂出去

def test_repeated_failure_says_why_and_counts_attempts():
    """被反复拒绝时：判定"被拦"、尝试次数、**原因来自 risk_events**。"""
    t0 = NOW - 90 * 60 * 1000
    acts = [_act("place_order", t0 + i * 15 * 60 * 1000) for i in range(3)]
    risks = [{
        "ts": t0 + 15 * 60 * 1000,
        "kind": "pending_unaffordable",
        "detail": TID + ": 保证金 63.79U 超过上限 45.00U",
    }]
    it = _exec_flow_one(TID, _row(), acts, risks, NOW, 12)

    assert it["verdict_code"] == "blocked"
    assert it["attempts"] == 3
    assert it["placed"] is False
    fails = [s for s in it["steps"] if s["k"] == "place" and not s["ok"]]
    assert len(fails) == 3
    # 原因必须落在时间线上（这是用户最想看的那句话）
    assert any("保证金" in s["detail"] for s in fails)
    # thesis_id 前缀必须被剥掉，页面上不该出现内部 ID
    assert not any(TID in s["detail"] for s in fails)


def test_risk_reason_is_mapped_to_plain_chinese():
    t0 = NOW - 30 * 60 * 1000
    acts = [_act("place_order", t0)]
    risks = [{"ts": t0, "kind": "pending_stale_entry",
              "detail": TID + ": 入场 53478.10 高于现价 51727.30"}]
    it = _exec_flow_one(TID, _row(), acts, risks, NOW, 12)
    fail = [s for s in it["steps"] if s["k"] == "place" and not s["ok"]][0]
    assert "入场价已被现价跨过" in fail["detail"]


def test_failure_without_recorded_reason_is_honest():
    """读不到原因时必须说"未落库"，**不许编一个原因**。"""
    acts = [_act("place_order", NOW - 60 * 1000)]
    it = _exec_flow_one(TID, _row(), acts, [], NOW, 12)
    fail = [s for s in it["steps"] if s["k"] == "place"][0]
    assert "未挂出" in fail["detail"]


# ------------------------------------------------------- 挂上了

def test_placed_plan_shows_time_and_horizon_deadline():
    """挂上之后：下单时刻、状态、按 horizon 算出的撤单时刻。"""
    placed_ts = NOW - 20 * 60 * 1000
    acts = [_act("place_order", placed_ts, applied=1, price=53478.1,
                 state_after="ARMED")]
    it = _exec_flow_one(TID, _row(state="ARMED", horizon_min=90),
                        acts, [], NOW, 12)

    assert it["verdict_code"] == "placed"
    assert it["placed"] is True
    assert it["placed_ts"] == placed_ts
    assert it["placed_at"]                      # 人话时间非空
    assert it["deadline_src"] == "horizon"
    assert it["deadline_ts"] == placed_ts + 90 * 60 * 1000
    assert it["remain_s"] > 0                   # 还剩不到 70 分钟


def test_horizon_zero_uses_retry_cap_not_a_made_up_deadline():
    """★ horizon=0 时**不许**编一个到期时间，要明说"没有期限"。

    这正是僵尸计划的成因：horizon=0 意味着永不过期。
    如果这里给一个假的截止时间，页面就会假装它会自己消失。

    ★ 注意这里必须是**已挂上**（applied=1）的那一行：没挂上时走的是
      「重试兜底」那条口径（见下一条用例），两种情况的"到期"含义完全不同 ——
      一个是"这单会在 X 点被撤"，一个是"到 X 点我就不再试了"。
    """
    acts = [_act("place_order", NOW - 60 * 60 * 1000, applied=1,
                 state_after="ARMED")]
    it = _exec_flow_one(TID, _row(state="ARMED", horizon_min=0),
                        acts, [], NOW, 12)
    assert it["placed"] is True
    assert it["deadline_src"] == "none"
    assert it["deadline_ts"] == 0


def test_retry_cap_deadline_only_before_first_success():
    """还没挂上时，截止时间 = 首次尝试 + 重试上限 × 扫描节奏（僵尸判据）。"""
    first = NOW - 60 * 60 * 1000
    acts = [_act("place_order", first), _act("place_order", first + 15 * 60 * 1000)]
    it = _exec_flow_one(TID, _row(), acts, [], NOW, 12)
    assert it["deadline_src"] == "retry_cap"
    assert it["deadline_ts"] == first + 12 * 15 * 60 * 1000


# ------------------------------------------------- 撤单 / 终态 / 顺序

def test_cancel_step_after_place_step():
    """时间线顺序：信号 → 挂单 → 撤单。倒过来读就是"先撤后挂"。"""
    t = NOW - 40 * 60 * 1000
    acts = [_act("place_order", t, applied=1, state_after="ARMED"),
            _act("cancel", t + 60 * 1000, applied=1, state_after="EXPIRED")]
    it = _exec_flow_one(TID, _row(state="EXPIRED"), acts, [], NOW, 12)
    ks = [s["k"] for s in it["steps"]]
    assert ks.index("signal") < ks.index("place") < ks.index("cancel")
    assert it["verdict_code"] == "void"


def test_terminal_states_are_read_as_done():
    for st, code in (("CLOSED_TP", "done"), ("CLOSED_SL", "done"),
                     ("CANCELLED", "void"), ("EXPIRED", "void")):
        it = _exec_flow_one(TID, _row(state=st), [], [], NOW, 12)
        assert it["verdict_code"] == code, st


def test_terminal_plan_has_no_countdown():
    """★ 已经走完的计划**不许**再画倒计时。

    否则页面会给一条止盈的单显示空进度条 + 「已到期」，
    读起来像"这条出问题了"，而它其实好好地结束了。
    """
    t = NOW - 3600 * 1000
    tid = "下跌三引线假突破限价单|up|%d|53478.1000" % t
    acts = [_act("place_order", t, applied=1, state_after="ARMED"),
            _act("close", t + 1800 * 1000, applied=1, state_after="CLOSED_TP")]
    it = _exec_flow_one(tid, _row(thesis_id=tid, state="CLOSED_TP", horizon_min=90),
                        acts, [], NOW, 12)
    assert it["terminal"] is True
    assert it["deadline_src"] == "finished"
    assert it["deadline_ts"] == 0          # 不再有"何时撤单"
    assert it["duration_s"] == 1800        # 但从信号到结束的历时要有


# ------------------------------------------------ 信号时间（关键口径）

def test_signal_time_comes_from_thesis_id_not_bar_ts():
    """★★ ``bar_ts`` 是**滚动值**，不能当信号成立时刻。

    引擎每步进一根就把 row 的 `bar_ts` 改写成"当前那根"，
    所以拿它当出生时间，长命计划会显示成"刚刚才出的信号"，
    时间线上还会出现「挂单失败 → 信号成立」的倒序 —— 生产上第一次跑就撞到了。

    权威来源是 `thesis_id` 里的 claim 时间（它是身份的一部分，天然不可变）。
    """
    created = NOW - 5 * 3600 * 1000
    tid = "下跌三引线假突破限价单|up|%d|53478.1000" % created
    # bar_ts 已经被步进到很晚了
    it = _exec_flow_one(tid, _row(thesis_id=tid, bar_ts=NOW - 60 * 1000),
                        [], [], NOW, 12)
    assert it["signal_ts"] == created


def test_signal_time_parses_the_other_id_format_too():
    """`thesis_id` 有**两种拼法**（生产用 `|`，`to_thesis()` 默认用 `-`）。

    按分隔符位置解析会在其中一种上静默错位，所以判据是"找那个 13 位整数"。
    """
    created = NOW - 2 * 3600 * 1000
    tid = "up-15m反包K-%d-55913.9500" % created
    it = _exec_flow_one(tid, _row(thesis_id=tid, bar_ts=NOW), [], [], NOW, 12)
    assert it["signal_ts"] == created


def test_signal_time_falls_back_when_id_has_no_timestamp():
    """id 里没有时间戳时退回最早的动作时刻，绝不退回滚动值。"""
    t0 = NOW - 3600 * 1000
    acts = [_act("place_order", t0 + 5 * 60 * 1000)]
    it = _exec_flow_one("无时间戳的ID", _row(bar_ts=NOW), acts, [], NOW, 12)
    assert it["signal_ts"] == t0 + 5 * 60 * 1000


def test_long_attempt_list_keeps_the_signal_step_visible():
    """★ 尝试几十次时，截断**必须保留开头那条「信号成立」**。

    纯 `steps[-14:]` 会把它截掉，剩下满屏"挂单失败（第 N 次）"，
    读的人根本看不出这到底是什么计划、什么时候开始的。
    """
    acts = [_act("place_order", NOW - i * 60 * 1000) for i in range(60)]
    it = _exec_flow_one(TID, _row(), acts, [], NOW, 12)
    assert len(it["steps"]) <= 14
    assert it["steps"][0]["k"] == "signal"
    assert it["attempts"] == 60          # 计数仍是真实总数


def test_steps_are_capped_so_the_card_stays_readable():
    acts = [_act("place_order", NOW - i * 60 * 1000) for i in range(60)]
    it = _exec_flow_one(TID, _row(), acts, [], NOW, 12)
    assert len(it["steps"]) <= 14


# ------------------------------------------- 取数顺序（会静默显示旧数据的坑）

def test_recent_orders_by_last_activity_not_by_bar_ts(tmp_path):
    """★★ `recent()` 必须按 `updated_ts` 倒序，不能按 `bar_ts`。

    这条不是"实现细节"，是一个**会静默显示旧数据**的坑：

      · `all()` 是 `ORDER BY bar_ts LIMIT ?`（升序）→ 拿到的是**最老的** N 条。
        用它喂「现在在发生什么」的面板，页面会稳定显示几天前那批早已结束的计划。
      · `bar_ts` 本身还是滚动值（引擎每步进一根就改写），
        所以按它排序会把长命僵尸顶到最前。

    两种错都不会报错、不会变红，只会让人看着一块"很合理"的旧数据。
    """
    from ai_trader.trading.pending_thesis_store import PendingThesisStore

    st = PendingThesisStore(str(tmp_path / "pending.db"))
    try:
        # A：bar_ts 很老，但刚刚还有动静（正在跑）
        st.upsert_thesis({"thesis_id": "A", "kind": "k", "direction": "up",
                          "bar_ts": 1000, "updated_ts": NOW})
        # B：bar_ts 很新，但已经几天没动了（早就结束）
        st.upsert_thesis({"thesis_id": "B", "kind": "k", "direction": "up",
                          "bar_ts": NOW, "updated_ts": 1000})
        got = [r["thesis_id"] for r in st.recent(2)]
        assert got[0] == "A", "应当按'最后一次有动静'排序，而不是按 bar_ts"
    finally:
        try:
            st.close()
        except Exception:                      # noqa: BLE001
            pass

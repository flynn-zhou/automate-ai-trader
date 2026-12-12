# -*- coding: utf-8 -*-
"""T223（2026-12-12）：终态行的 note 不许被同轮动作流水覆盖。

背景（生产复盘 76 条作废单）：19 条（25%）的 note 只剩 `cancel` 或空串，
于是「这批作废的原因对不对」根本无法回答 —— 原因在落库那一刻被同一轮的
`",".join(placed)` 覆盖掉了。而原因其实一直在 `Action.reason` 与路由层的
`blocked` 里。

本文件锁三件事：
  1. `pending_note_text` 优先写原因（纯函数，判据唯一来源）；
  2. store 的 `_keep_note` 拦住「已有原因的行被裸流水覆盖」；
  3. 活行（无事实、非终态）**不能**被粘住 —— 否则旧原因会永久误导。
"""
import pytest

from ai_trader.trading import pending_thesis_store as PTS
from ai_trader.trading import thesis as T
from ai_trader.trading.engine import pending_note_text


def _store(tmp_path, name="p.db"):
    return PTS.PendingThesisStore(str(tmp_path / name))


def _row(tid, state=T.ARMED, note="", filled_ts=0, exit_ts=0,
         bar_ts=1797000000000):
    return {"thesis_id": tid, "kind": "15m反包K", "side": "down",
            "direction": "down", "state": state, "bar_ts": bar_ts,
            "order_price": 46525.2, "stop_price": 46868.85,
            "target_price": 46176.8, "filled_ts": filled_ts,
            "exit_ts": exit_ts, "next_index": 0, "next_bar_ts": 0,
            "note": note}


def _note(st, tid):
    return st.get(tid)["note"]


# ------------------------------------------------- 纯函数：写什么进 note
@pytest.mark.parametrize("kw,expect", [
    # ① 挂单失败 → 必须带原因，不许只写三个字
    (dict(placed=[], failed_place=True, reasons=[],
          place_err="-2022 ReduceOnly 被拒"),
     "place_failed: -2022 ReduceOnly 被拒"),
    # ①' 连路由层都没给原因时，也要说清楚去哪查
    (dict(placed=[], failed_place=True, reasons=[], place_err=""),
     "place_failed: 路由层未给原因（查 risk_events）"),
    # ② 动作带原因 → kind:reason，多条用 `; ` 连
    (dict(placed=["cancel"], failed_place=False,
          reasons=["cancel:thesis_expired"], place_err=""),
     "cancel:thesis_expired"),
    (dict(placed=["place_order", "cancel"], failed_place=False,
          reasons=["place_order:thesis_armed", "cancel:ema_cross"],
          place_err=""),
     "place_order:thesis_armed; cancel:ema_cross"),
    # ③ 都没有 → 退回旧口径（不许因为新逻辑把老行为改掉）
    (dict(placed=["place_order", "chase_reprice"], failed_place=False,
          reasons=[], place_err=""),
     "place_order,chase_reprice"),
    (dict(placed=[], failed_place=False, reasons=[], place_err=""), ""),
])
def test_pending_note_text_prefers_reason(kw, expect):
    assert pending_note_text(**kw) == expect


def test_pending_note_text_truncates_to_column_limit():
    """note 列历史上限 400 —— 超长原因必须截断，不许撑爆列语义。"""
    got = pending_note_text([], True, [], "x" * 900)
    assert len(got) <= 400
    assert got.startswith("place_failed: ")


# ------------------------------------------------- 裸流水判定
@pytest.mark.parametrize("note,is_dump", [
    ("", True),
    ("   ", True),
    ("cancel", True),
    ("place_failed", True),
    ("place_order,cancel", True),
    ("place_order,chase_reprice", True),
    ("cancel:thesis_expired", False),
    ("place_failed: -2022", False),
    ("入场价已被穿过：计划那根之后价格已越过 46525.20", False),
    ("平仓价未知（交易所回报缺失）", False),
])
def test_is_action_dump(note, is_dump):
    assert PTS.PendingThesisStore._is_action_dump(note) is is_dump


# ------------------------------------------------- store 守卫
def test_terminal_note_survives_bare_action_dump(tmp_path):
    """★ T223 主诉：终态行已有原因，下一轮拿 `cancel` 来覆盖 → 必须保留。"""
    st = _store(tmp_path)
    st.upsert_thesis(_row("t1", state=T.INVALIDATED,
                          note="入场价已被穿过：实际止损只剩 0.100%（下限 0.300%）"))
    st.upsert_thesis(_row("t1", state=T.INVALIDATED, note="cancel"))
    assert _note(st, "t1") == "入场价已被穿过：实际止损只剩 0.100%（下限 0.300%）"


def test_terminal_note_survives_empty_note(tmp_path):
    """空串也是裸流水 —— 生产那 5 条 note 为空的正是这么来的。"""
    st = _store(tmp_path)
    st.upsert_thesis(_row("t1", state=T.EXPIRED, note="等满 90 分钟窗口未成交"))
    st.upsert_thesis(_row("t1", state=T.EXPIRED, note=""))
    assert _note(st, "t1") == "等满 90 分钟窗口未成交"


def test_terminal_note_survives_place_failed_token(tmp_path):
    """任务标题那条：终态行的 note 不许被同轮 place_failed 回写覆盖。"""
    st = _store(tmp_path)
    st.upsert_thesis(_row("t1", state=T.CANCELLED, note="存在接管的人工仓 → 不挂单"))
    st.upsert_thesis(_row("t1", state=T.CANCELLED, note="place_failed"))
    assert _note(st, "t1") == "存在接管的人工仓 → 不挂单"


def test_guard_does_not_block_state_column(tmp_path):
    """只拦 note：state 照常写入，否则会制造新的冻结（同 _block_state_rewind 原则）。

    ★ 这里必须有成交事实（`set_fill`）：无事实的活行按设计**不**受保护，
      见 `test_live_row_is_not_stuck_by_old_note`。
    """
    st = _store(tmp_path)
    st.upsert_thesis(_row("t1", state=T.ARMED, note="成交后平仓价待回报"))
    st.set_fill("t1", 1797000100000, 46525.2)
    st.upsert_thesis(_row("t1", state=T.CANCELLED, note="cancel"))
    got = st.get("t1")
    assert got["state"] == T.CANCELLED
    assert got["note"] == "成交后平仓价待回报"


def test_live_row_is_not_stuck_by_old_note(tmp_path):
    """★ 反向保护：活行（无成交/出场事实、非终态）必须能被新流水覆盖。

    否则一条过期的失败原因会永久粘在活行上，比丢掉原因更误导。
    """
    st = _store(tmp_path)
    st.upsert_thesis(_row("t1", state=T.ARMED, note="place_failed: 临时拒单"))
    st.upsert_thesis(_row("t1", state=T.ARMED, note="place_order"))
    assert _note(st, "t1") == "place_order"


def test_row_with_fill_fact_protects_note(tmp_path):
    """有 filled_ts 的行即使还没进终态，note 也要护住（出场原因先写在上面）。"""
    st = _store(tmp_path)
    st.upsert_thesis(_row("t1", state=T.ARMED, note="平仓价未知（交易所回报缺失）"))
    # ★ filled_ts 不在 FIELDS 里：它只由 `set_fill` 写（first-wins）。
    assert st.set_fill("t1", 1797000100000, 46525.2) is True
    st.upsert_thesis(_row("t1", state=T.ARMED, note="cancel"))
    assert _note(st, "t1") == "平仓价未知（交易所回报缺失）"


def test_meaningful_new_note_overwrites_dump(tmp_path):
    """新 note 带原因时，必须盖掉旧的裸流水 —— 守卫只拦「有意义→流水」。"""
    st = _store(tmp_path)
    st.upsert_thesis(_row("t1", state=T.EXPIRED, note="cancel"))
    st.upsert_thesis(_row("t1", state=T.EXPIRED, note="cancel:thesis_expired"))
    assert _note(st, "t1") == "cancel:thesis_expired"


def test_dump_over_dump_is_allowed(tmp_path):
    """新旧都是裸流水时不许拦（那会把 note 冻在第一次的值上）。"""
    st = _store(tmp_path)
    st.upsert_thesis(_row("t1", state=T.EXPIRED, note="place_order"))
    st.upsert_thesis(_row("t1", state=T.EXPIRED, note="cancel"))
    assert _note(st, "t1") == "cancel"


def test_production_shape_19_rows_now_recoverable(tmp_path):
    """生产形态复现：EXPIRED 行先被写上原因，再被同轮 `cancel` 冲刷。

    修之前：note 变成 `cancel`，原因永久丢失（生产 14 条正是如此）。
    修之后：原因保住，`pending_theses` 能回答「为什么作废」。
    """
    st = _store(tmp_path)
    st.upsert_thesis(_row("t1", state=T.EXPIRED, note="cancel:thesis_expired"))
    for _ in range(3):                       # 后续每轮都会再推一次
        st.upsert_thesis(_row("t1", state=T.EXPIRED, note="cancel"))
    assert _note(st, "t1") == "cancel:thesis_expired"


# ------------------------------------------------- 端到端：真的走 _step_pending
#
# ★ 纯函数测试证明不了「接线」：`_step_pending` 里那个裸名 `_note_reasons`
#   如果拼错、或者 `Action.reason` 压根没被采集，上面全绿也照样是坏的。
#   这与 `test_decision_from_router` 里那条教训是同一件事。

def _e2e(tmp_path, can_open=True, guard_why="日亏损已达上限"):
    from tests.test_decision_from_router import _e2e_engine, _seed, _run_step
    eng = _e2e_engine(tmp_path, can_open=can_open, guard_why=guard_why)
    _seed(eng)
    return eng, _run_step


def test_step_pending_writes_place_failed_reason_into_note(tmp_path):
    """挂单被闸门拦住 → note 必须是 `place_failed: <闸门理由>`，不是光三个字。

    修之前：note 写死成 `place_failed`，理由只进了 risk_events —— 事后翻
    thesis 行只能说「它失败了」，说不出「被哪道闸按住的」。
    """
    eng, run = _e2e(tmp_path, can_open=False, guard_why="日亏损已达上限")
    run(eng)
    rows = [r for r in eng.pending.all(limit=50)
            if str(r.get("thesis_id", "")).startswith("e2e|")]
    assert rows, "没种上预期"
    note = str(rows[0].get("note") or "")
    assert note.startswith("place_failed: "), note
    assert "日亏损已达上限" in note, note



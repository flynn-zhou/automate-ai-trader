# -*- coding: utf-8 -*-
"""人工仓持有中 → 计划必须**结束**，不是挂着倒计时等 horizon 到期。

用户原话（2026-12-09，第二次修正，第一次我只改了看板文案）：
  「执行链路的计划发现有人工仓持有中，干嘛还要倒计时、重试而不关闭、
    结束计划！」

★ 这条纠正了一个语义错误：原来的实现是「先压住不下单，等人工仓平掉后
  条件仍成立会自动重挂」。用户否掉了它 —— 人工仓在，这条计划就该作废。
  一个既不挂单、又要挂着 90 分钟 horizon 倒计时的计划，本身就是错的。
"""
import io
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from ai_trader.trading import pending_thesis_store as PTS

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TID = "1796802300000|48077.3000"


def _row(state):
    return {"thesis_id": TID, "kind": "突破左侧阻力回撤挂单",
            "direction": "up", "state": state, "next_index": 0,
            "order_price": 48077.30, "stop_price": 47577.80,
            "target_price": 49076.30, "order_type": "LIMIT",
            "bar_ts": 1796802300000, "horizon_min": 90}


def _live_ids(st):
    return {str(r.get("thesis_id") or "") for r in (st.live() or [])}


def test_作废之后计划不再出现在live里(tmp_path):
    """这是「不再倒计时/重试」的机制保证：live() 是引擎每轮迭代的输入。"""
    st = PTS.PendingThesisStore(str(tmp_path / "p.db"))
    try:
        st.upsert_thesis(_row("ARMED"))
        assert TID in _live_ids(st), "前置条件：ARMED 的计划应在 live 里"
        r = dict(st.get(TID))
        r["state"] = "CANCELLED"
        r["note"] = "存在接管的人工仓（用户持有）→ 本计划作废"
        st.upsert_thesis(r)
        assert TID not in _live_ids(st), \
            "作废的计划仍出现在 live() —— 引擎下一轮还会再判它一次"
        assert str(st.get(TID)["state"]) == "CANCELLED"
    finally:
        st.close()


def test_引擎在人工仓压制分支里真的写了CANCELLED():
    """结构性守卫：那条分支必须**结束计划**，而不只是打一句日志。

    ★ 为什么钉源码：这段逻辑内联在挂单主循环里，跑起来需要整套 DB +
      交易所快照桩。而「结束计划」这件事一旦被改回「只压住」，必然
      表现为分支里没有 CANCELLED 写入 —— 钉这一处足够拦住回归。
    """
    src = io.open(os.path.join(ROOT, "ai_trader", "trading", "engine.py"),
                  encoding="utf-8").read()
    i = src.find("pending_closed_by_adopted")
    assert i > 0, "人工仓压制分支不再结束计划了（找不到 pending_closed_by_adopted）"
    seg = src[max(0, i - 2000):i]
    assert '"CANCELLED"' in seg, \
        "压制分支里没有把计划置为 CANCELLED —— 它又会挂着倒计时等人平仓"
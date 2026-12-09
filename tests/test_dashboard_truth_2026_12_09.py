# -*- coding: utf-8 -*-
"""执行链路看板：三处「显示与事实不一致」的回归测试（2026-12-09 用户现场反馈）。

用户原话：「既然我有开仓持有中，为什么还在倒计时尝试」，卡片上写着
「做多 0.1 BTC … 等待中 … 尝试 0/12 预计撤销 17:15」。

三件事都是**显示在说谎**：
  1. 有接管仓时引擎根本不会下这张单，页面却只写「等待中」；
  2. 「0.1 BTC」是用户自己的持仓量被当成计划下单量；
  3. 引擎压制时不落任何可查痕迹，页面无从知道原因。
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from ai_trader.web.app import _exec_flow_one


TID = "1796802300000|48077.3000"


def _row(**kw):
    r = {"thesis_id": TID, "state": "ARMED", "kind": "突破左侧阻力回撤挂单",
         "direction": "up", "order_price": 48077.30, "stop_price": 47577.80,
         "target_price": 49076.30, "order_type": "LIMIT",
         "bar_ts": 1796802300000, "horizon_min": 90}
    r.update(kw)
    return r


def _risk(kind, detail=None):
    return {"ts": 1796802600000, "kind": kind,
            "detail": detail if detail is not None else TID + ": ..."}


def test_有接管仓压制时页面必须写明不会下单():
    """这条是用户那句「为什么还在倒计时尝试」的直接回归。"""
    it = _exec_flow_one(TID, _row(), [], [_risk("pending_suppressed_by_adopted")],
                        1796803000000, 12)
    assert it["verdict_code"] == "suppressed_adopted", \
        "被接管仓挡住的计划仍显示 %r —— 页面会让用户以为马上要下单" % it["verdict_code"]
    assert "不会下单" in it["verdict"], "结论里没写「不会下单」：%r" % it["verdict"]


def test_没有压痕迹时仍是等待中_不许误报():
    it = _exec_flow_one(TID, _row(), [], [], 1796803000000, 12)
    assert it["verdict_code"] != "suppressed_adopted"


def test_已经挂出去的计划不许被压痕迹盖掉():
    """压制痕迹是历史事件，挂单成功之后它不该再把结论改回「不会下单」。"""
    acts = [{"kind": "place_order", "created_ts": 1796802600000,
             "bar_ts": 1796802300000, "applied": 1, "price": 48077.30}]
    it = _exec_flow_one(TID, _row(), acts,
                        [_risk("pending_suppressed_by_adopted")],
                        1796803000000, 12)
    assert it["verdict_code"] == "placed", \
        "已挂单的计划被压痕迹改成了 %r" % it["verdict_code"]


def test_终态计划不许被压痕迹改动():
    it = _exec_flow_one(TID, _row(state="CLOSED_TP"), [],
                        [_risk("pending_suppressed_by_adopted")],
                        1796803000000, 12)
    assert it["verdict_code"] != "suppressed_adopted"


def test_倒计时保留_horizon是真实期限不是编的():
    """压制只改结论，**不改期限** —— 17:15 = 15:45 + horizon_min(90)。"""
    it = _exec_flow_one(TID, _row(), [], [_risk("pending_suppressed_by_adopted")],
                        1796803000000, 12)
    assert it["deadline_src"] == "horizon", \
        "期限来源变成 %r —— 压制不该动真实期限" % it["deadline_src"]
    assert it["deadline_ts"] == 1796802300000 + 90 * 60_000

def test_计划数量不许拿持仓量顶替():
    """★★ 结构性保证：`_q` 不许再被持仓量回退填上。

    原来匹配不到挂单 `client_id` 时就按方向取 `_qty_by_side`，等于用
    **账户事实**冒充**计划意图** —— 现场后果是卡片写着「做多 0.1 BTC」，
    而那 0.1 是用户自己的持仓。

    ★ 为什么用源码扫描而不是行为测试：这段逻辑内联在路由里，要跑起来需要
      一整套 DB + 交易所快照桩；而「回退」这种写法一旦被接回来，必然是
      `_q = _qty_by_side.get(...)` 这一行 —— 钉这一行足够。
    """
    import io
    p = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                     "ai_trader", "web", "app.py")
    src = io.open(p, encoding="utf-8").read()
    assert "_q = _qty_by_side.get(" not in src, \
        "计划数量又退回持仓量了 —— 卡片会显示用户自己的持仓量当作下单量"
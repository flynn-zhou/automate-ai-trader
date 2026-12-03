# -*- coding: utf-8 -*-
"""HALT-2：仓位消失时**必须撤交易所侧地板单**，不能只清本地记录。

生产事故（2026-12-04）
----------------------
对账发现「交易所已无此仓、库里有仓」时，旧代码在两条分支上都是
`self._system_stop = {}` —— 只清本地字典，**不撤交易所上的那张
reduceOnly STOP_MARKET**。

后果不是「少一条记录」，而是句柄丢了再也没人去动那张单：
  1. 用户手工平仓 → 系统认为空仓，地板单还在交易所上挂着
  2. 价格回到那条止损价 → 交易所替我们成交
  3. 此时系统认为空仓 → 反向开出一笔谁都不认识的仓
实测 24h 内 `position_disappeared_unexplained` 3 次。

两条分支的正确处理不同：
  · 我方地板单/保护单成交（`_mine`）→ 单据已消耗，直接清记录
  · 系统外成交 / 价未知 → 单还挂着，必须 `_cancel_system_stop_order`
"""
from __future__ import annotations

import inspect

from ai_trader.trading import engine as E


def _src() -> str:
    return inspect.getsource(E.DecisionEngine)


def test_manual_close_cancels_exchange_stop():
    """系统外平仓分支：撤单，而不是只清本地。"""
    s = _src()
    assert '"仓位已被系统外平掉，撤掉残留地板单"' in s, (
        "系统外平仓后没有撤地板单 → 残留单会反向成交")
    # 条件必须挂在「是不是我方单成交」上，不能挂在「有没有还原到价」上
    # （手工平仓同样可能还原出价，旧写法 `if _real:` 在那时也会漏撤）
    assert "if _mine:" in s, (
        "撤/清的分支判据不是 _mine —— 手工平仓还原到价时仍会漏撤")


def test_unpriced_vanish_cancels_exchange_stop():
    """价未知分支：同样必须撤单。"""
    s = _src()
    assert '"仓位消失且查不到成交价，撤掉残留地板单"' in s, (
        "价未知时只清本地 → 句柄丢失，单永远留在交易所上")


def test_no_bare_reset_in_reconcile_branches():
    """原缺陷形状不许回来：仓位消失后裸清 `_system_stop`。

    只匹配「self.pos = None / adopted_pos = None 紧跟裸清」这一种写法 ——
    别处（重启、参数变化）本来就该直接清，不在此列。
    """
    s = _src()
    lines = s.splitlines()
    bad = []
    for i, ln in enumerate(lines):
        if ln.strip() != "self._system_stop = {}":
            continue
        prev = lines[i - 1].strip() if i else ""
        # 缺陷形状：清槽之后**紧跟着**裸清地板单记录
        if prev in ("self.pos = None", "self.adopted_pos = None"):
            if i >= 2 and lines[i - 2].strip() == "if _mine:":
                continue                    # 我方单成交，清记录是对的
            bad.append("%d: %s" % (i + 1, prev))
    assert not bad, "对账分支里仍有裸清 _system_stop：%s" % bad

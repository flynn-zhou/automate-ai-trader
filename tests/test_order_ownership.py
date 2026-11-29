# -*- coding: utf-8 -*-
"""ORD-1：外来挂单不许被认领成我方挂单。

生产证据（2026-11-25 23:10:51）
------------------------------
`risk_event orders_adopted「从交易所补回 1 张挂单」`。追下去发现
`working_orders` 61 行里有 **48 行非 `AI-` 前缀**（用户手挂的 `aos_*`、
其它程序的 `stToAg_OTO_*`），其中 `aos_coin_Lu8p8rb0Kx4K1ro1GKxb`
的 note 写着「对账查清：CANCELED」—— 它完整走过了我方生命周期：
认领 → vanished → query_order → 标撤销。

而我方 13 行全部带 `AI-` 前缀（`AI-pend-` 7 / `AI-SL-` 3 / `AI-SLP-` 3），
且 48 行外来单里**没有一行** `purpose='stop'` ——
所以「过滤后漏掉自己人」这个风险在生产数据上不成立。

根因（证据链）
--------------
1. `engine._sync_pending_orders`：`local = tdb.working_orders()`
   默认 `active_only=True`，只取 `NEW`/`PARTIALLY_FILLED`。
2. 同一处：`remote = ex.open_orders()` 是交易所**全部**挂单。
3. `trade_db.reconcile_orders`：任何 cid 不在 `local` 的远端单 → `adopted`。
4. `trade_db.apply_order_reconciliation`：`adopted` 直接 upsert 进本地账。

于是**只要交易所上有用户手挂的活跃单，每一轮对账都会把它重新认成我方挂单**。

风险不是「账目脏一点」
----------------------
那张单会被当成我方的单参与撤单/重挂/保护单管理。用户随时手工撤掉它，
下一轮对账就走 `vanished` → 逐张 `query_order()` → 可能被记成「我方成交」。

修法
----
`engine._sync_pending_orders` 在落到本地账之前，按 `AI_CLIENT_PREFIX`
把 `adopted` 分成「我方 / 外来」；只有我方进 `apply_order_reconciliation`，
外来只统计 + 记 risk 事件（保持可观测）。

★ 前缀的唯一来源仍是 `engine.AI_CLIENT_PREFIX`：
  `trade_db.split_own_orders()` 收前缀参数，自己**不持有**这个知识 ——
  「同一事实两个来源」是本项目反复吃亏的原因。
"""
from __future__ import annotations

import ast
import os
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from ai_trader import trade_db as T          # noqa: E402

OWN = "AI-"


# ------------------------------------------------------- order_cid 两种入参

def test_order_cid_认币安原始键名():
    assert T.order_cid({"clientOrderId": "aos_coin_x"}) == "aos_coin_x"


def test_order_cid_认本地键名():
    assert T.order_cid({"client_order_id": "AI-pend-abc"}) == "AI-pend-abc"
    assert T.order_cid({"client_id": "AI-SL-123"}) == "AI-SL-123"


def test_order_cid_认数据类对象():
    """`LiveExecutor.open_orders()` 返回 PendingOrder（有属性、没有 .get）。

    ★ 这是第 131 轮的真实缺陷：用 `o.get(...)` 会在 dataclass 上抛
      AttributeError，然后被宽 except 吞成一行日志。
    """
    class PendingOrder:
        client_id = "AI-pend-obj"
        symbol = "BTCUSDT"

    assert T.order_cid(PendingOrder()) == "AI-pend-obj"


def test_order_cid_空值安全():
    assert T.order_cid({}) == ""
    assert T.order_cid(None) == ""


# ------------------------------------------------------------ 归属分组

def test_我方的各种前缀都算我方():
    rows = [{"client_id": "AI-pend-1"},
            {"client_id": "AI-SL-2"},
            {"client_id": "AI-x"}]
    own, foreign = T.split_own_orders(rows, OWN)
    assert len(own) == 3 and not foreign


def test_外来单被分到_foreign():
    """用户手挂的 aos_*、其它程序的 stToAg_* 都不是我方。"""
    rows = [{"client_id": "aos_coin_Lu8p8rb0Kx4K1ro1GKxb"},
            {"client_id": "aos_gmJNLviYEcdXQ5Y7IX0b"},
            {"client_id": "stToAg_OTO_665550409_2"}]
    own, foreign = T.split_own_orders(rows, OWN)
    assert not own, "外来单被误认成我方单：%r" % (own,)
    assert len(foreign) == 3


def test_混合批次按归属切开():
    """生产实际形状：交易所上同时有我方单和用户单。"""
    rows = [{"client_id": "AI-pend-1"},
            {"client_id": "aos_coin_x"},
            {"client_id": "AI-SL-2"},
            {"client_id": "stToAg_OTO_1_2"}]
    own, foreign = T.split_own_orders(rows, OWN)
    assert [T.order_cid(o) for o in own] == ["AI-pend-1", "AI-SL-2"]
    assert [T.order_cid(o) for o in foreign] == ["aos_coin_x",
                                                "stToAg_OTO_1_2"]


def test_空与前缀为空时的安全行为():
    assert T.split_own_orders([], OWN) == ([], [])
    assert T.split_own_orders(None, OWN) == ([], [])
    # 前缀为空串 = 无法判断归属 → 一律当外来（宁可少认领，不可误认领）
    own, foreign = T.split_own_orders([{"client_id": "AI-pend-1"}], "")
    assert not own and len(foreign) == 1


def test_没有_client_id_的单按外来处理():
    """缺 cid 的单无法证明是我方的 → 不许认领。"""
    own, foreign = T.split_own_orders([{"symbol": "BTCUSDT"}], OWN)
    assert not own and len(foreign) == 1


def test_数据类入参也能分组():
    class O:
        def __init__(self, cid):
            self.client_id = cid

    own, foreign = T.split_own_orders([O("AI-pend-1"), O("aos_coin_x")], OWN)
    assert len(own) == 1 and len(foreign) == 1


# ---------------------------------------------------- 引擎接线（源码级）

def _engine_src():
    path = os.path.join(ROOT, "ai_trader", "trading", "engine.py")
    with open(path, encoding="utf-8") as f:
        return path, f.read()


def test_我方所有下单前缀都落在_AI_之下():
    """我方全部 client_id 前缀都必须以 `AI-` 开头，否则会被自己的过滤器丢掉。

    ★ 这条是「过滤」的**前提条件**，必须单独钉住：
      `split_own_orders` 只认 `AI-`。如果哪天新增一种我方单用了别的前缀
      （比如 `SLP-`、`PEND-`），它就会被当成外来单拒绝认领 ——
      而症状是「重启后引擎不知道自己还挂着一张止损单」，
      随后再挂一张 = 同一笔仓两个止损。那是 ORD-1 想避免的危险的反面。

      生产实测（2026-11-29）：我方 13 行 = `AI-pend-` 7 / `AI-SL-` 3 /
      `AI-SLP-` 3，全部以 `AI-` 开头 —— 所以只判一层 `AI-` 是够的，
      不需要枚举子前缀。
    """
    from ai_trader.trading import engine as E

    prefixes = {
        "AI_CLIENT_PREFIX": E.AI_CLIENT_PREFIX,
        "PENDING_CLIENT_PREFIX": E.PENDING_CLIENT_PREFIX,
        "ADOPTED_STOP_CID_PREFIX": E.ADOPTED_STOP_CID_PREFIX,
    }
    for name, val in prefixes.items():
        assert val.startswith(E.AI_CLIENT_PREFIX), (
            "%s=%r 不以 AI_CLIENT_PREFIX=%r 开头 —— 这类单会被归属过滤器丢掉"
            % (name, val, E.AI_CLIENT_PREFIX))


def test_引擎在对账处调用了归属过滤():
    """源码级：`_sync_working_orders` 必须先用 split_own_orders 过滤再落账。

    ★ 用 AST 定位函数体，不用正则 —— 注释里会出现这些名字，正则会误报。
    """
    path, full = _engine_src()
    tree = ast.parse(full)
    fn = None
    for node in ast.walk(tree):
        if (isinstance(node, ast.AsyncFunctionDef)
                and node.name == "_sync_working_orders"):
            fn = node
            break
    assert fn is not None, "找不到 _sync_working_orders"
    src = ast.get_source_segment(full, fn) or ""

    assert "split_own_orders" in src, (
        "_sync_working_orders 没有做归属过滤 —— 外来挂单会被认领成我方的")
    assert "AI_CLIENT_PREFIX" in src, (
        "过滤没有用 AI_CLIENT_PREFIX（前缀必须取自唯一来源）")
    # 顺序：过滤必须发生在 apply_order_reconciliation 之前
    i_split = src.index("split_own_orders")
    i_apply = src.index("apply_order_reconciliation")
    assert i_split < i_apply, (
        "先落账后过滤 —— 外来单已经写进 working_orders 了，滤不掉")
    # 过滤结果必须真的替换掉 res["adopted"]
    assert 'res["adopted"] = own' in src, (
        "过滤出来的 own 没有回写进 res，等于没过滤")


def test_前缀只有一份来源():
    """`engine.AI_CLIENT_PREFIX` 是全项目唯一的前缀定义。

    ★ trade_db 的 split_own_orders 收参数而不自己定义常量，
      就是为了不出现第二份。这条断言防止有人"顺手"在账本层再写一个。
    """
    from ai_trader.trading import engine as E
    assert E.AI_CLIENT_PREFIX == OWN
    # trade_db 模块级不应定义自己的前缀常量
    tdb_src_path = os.path.join(ROOT, "ai_trader", "trade_db.py")
    with open(tdb_src_path, encoding="utf-8") as f:
        tdb_src = f.read()
    for bad in ('OWN_ORDER_PREFIX = "AI-"', "AI_PREFIX = 'AI-'"):
        assert bad not in tdb_src, (
            "trade_db.py 里又定义了一份 AI- 前缀：%s —— 应改为收参数" % bad)


def test_外来单不会进_vanished_链路():
    """结构保证：外来单不进本地账 → 永远不会 vanished → 不会被查成我方成交。

    这是 ORD-1 关心的最终风险，值得单独钉一条：
    `reconcile_orders` 的 vanished 只来自 `local`，而 local 只会含我方单。
    """
    import inspect

    src = inspect.getsource(T.reconcile_orders)
    # vanished 必须由 local 产生（遍历 loc），不能由 rem 产生
    assert 'for cid, l in loc.items()' in src, (
        "vanished 不是从 local 产生的 —— 外来单可能被查成我方成交")

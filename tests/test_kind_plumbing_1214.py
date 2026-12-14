# -*- coding: utf-8 -*-
"""持仓对象的 kind 必须是「有写、有读、能落库」三件齐全的一条链。

★★ 这个文件是为 2026-12-14 那次修复建的守门人，起因是一个**从未生效过的豁免**：

  engine.py 的公共止盈豁免读的是 p.get("kind")（p = self.pos），而全仓
  **没有任何一处往 self.pos 里写 kind**。于是那个豁免从写下的第一天起就恒为
  False —— 读端存在、写端不存在，静态检查、类型标注、日志全都不会报错，
  只有真正跑起来才会静默按「不豁免」处理。同类死代码在本仓库已经不是第一次。

  这次的事故还多一层：trades 表原本**没有 kind 列**，所以即使内存里写对了，
  重启/每 5 分钟从账本重建 pos 也会把它丢掉。因此三层必须一起钉：
    ① 内存里的两处 pos 构造必须带 kind；
    ② _pos_from_row（重启/对账重建）必须从行里带回 kind；
    ③ trades 行必须能把 kind 写进去再读回来。

  ★ 为什么用 AST/源码扫描而不只跑行为测试：
    行为测试只能证明「我构造的那条路径」写对了，而缺陷恰恰是**另一条路径**
    （或将来新增的第三条路径）漏写。把「所有 pos 构造都必须带 kind」写成
    不变量，新增构造点时会立刻变红，而不是等它静默失效半年。
"""
import ast
import os

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ENGINE = os.path.join(ROOT, "ai_trader", "trading", "engine.py")


def _engine_tree():
    with open(ENGINE, encoding="utf-8") as f:
        return ast.parse(f.read(), filename=ENGINE)


def _pos_dict_literals():
    """所有 self.pos = {字面量} 赋值里的 dict 节点。"""
    found = []
    for node in ast.walk(_engine_tree()):
        if not isinstance(node, ast.Assign):
            continue
        for tgt in node.targets:
            if not isinstance(tgt, ast.Attribute) or tgt.attr != "pos":
                continue
            if not (isinstance(tgt.value, ast.Name) and tgt.value.id == "self"):
                continue
            if isinstance(node.value, ast.Dict):
                found.append(node.value)
    return found


def test_every_pos_construction_writes_kind():
    """每一处 pos 构造都必须写 kind —— 少一处就是一条静默失效的按 kind 规则。"""
    dicts = _pos_dict_literals()
    assert len(dicts) >= 2, "没找到 pos 构造点（%d 处），测试前提已变" % len(dicts)
    for i, d in enumerate(dicts):
        keys = [k.value for k in d.keys if isinstance(k, ast.Constant)]
        assert "kind" in keys, (
            "第 %d 处 self.pos = {...} 没有 kind 键（键：%s）。"
            "任何按 kind 判定的规则（公共止盈豁免、连亏阈值覆盖）在这条路径上"
            "都会静默失效。" % (i + 1, sorted(keys)))


def test_pos_from_row_restores_kind():
    """重启/对账重建 pos 时必须把 kind 带回来，否则重启即失忆。"""
    tree = _engine_tree()
    fn = None
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef) and node.name == "_pos_from_row":
            fn = node
            break
    assert fn is not None, "engine 里找不到 _pos_from_row（重构后请同步本测试）"
    rets = [n for n in ast.walk(fn) if isinstance(n, ast.Return)
            and isinstance(n.value, ast.Dict)]
    assert rets, "_pos_from_row 的返回不再是 dict 字面量，请同步本测试"
    for r in rets:
        keys = [k.value for k in r.value.keys if isinstance(k, ast.Constant)]
        assert "kind" in keys, (
            "_pos_from_row 的返回 dict 没有 kind 键（键：%s）—— "
            "重启后所有按 kind 的规则都会失效" % sorted(keys))


def test_trade_row_roundtrips_kind(tmp_path):
    """kind 必须能跟着 trades 行落库并读回（写→存→读 全链）。"""
    trade_db = pytest.importorskip("ai_trader.trade_db")
    pending_plan = pytest.importorskip("ai_trader.trading.pending_plan")
    import time as _t
    db = trade_db.TradeDB(str(tmp_path / "t.db"))
    db.start()
    try:
        db.log_trade({"symbol": "BTCUSDT", "side": "long", "qty": 0.01,
                      "entry_ts": 1_700_000_000_000, "entry_price": 50000.0,
                      "stop_price": 49000.0, "target_price": 52000.0,
                      "paper": 0, "open_reason": "test",
                      "kind": pending_plan.KIND_MPIN})
        rows = []
        for _ in range(100):                     # 写队列是异步的，最多等 2 秒
            rows = [r for r in db.open_trades(limit=5)
                    if r.get("entry_ts") == 1_700_000_000_000]
            if rows:
                break
            _t.sleep(0.02)
        assert rows, "写进去的行没读回来"
        assert rows[0].get("kind") == pending_plan.KIND_MPIN, (
            "trades 行没能带回 kind：%r" % (rows[0].get("kind"),))
    finally:
        try:
            db.close()
        except Exception:
            pass


def test_kind_column_has_migration():
    """老库必须能补上 kind 列 —— CREATE TABLE IF NOT EXISTS 对已存在的表无效。"""
    trade_db = pytest.importorskip("ai_trader.trade_db")
    ddl = [x for x in trade_db.TradeDB._MIGRATIONS
           if x[0] == "trades" and x[1] == "kind"]
    assert ddl, "trades.kind 没有迁移条目：线上那个库会读不到这一列"
    assert "ADD COLUMN kind" in ddl[0][2]

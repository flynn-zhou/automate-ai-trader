# -*- coding: utf-8 -*-
"""解释差额的成交，必须真的可能是这笔差额的成因。

与 `test_fill_attribution_window.py` 的区别（两件事，别混）
--------------------------------------------------------
  · 那个文件守的是**查询窗口**：查 client_id 时窗口够不够宽、翻页够不够深。
    要解决的是「还不知道这张单是谁的」。
  · 这个文件守的是**解释窗口**：已知成交列表之后，哪几笔**有资格**
    用来解释这次差额。要解决的是「用了一笔根本不可能相关的成交」。

2026-12-02 生产实证（同一天，本地账的仓建于 06:37）：

    06:45:27  DB +0.030  EX +0.070  差额 +0.040
              → 「来自 1 笔系统外成交（12-01 22:41）」→ 接管
    07:10:36  DB +0.035  EX +0.050  差额 +0.015
              → 「来自 1 笔系统外成交（12-01 23:07）」→ 接管
    07:44:08  DB +0.035  EX +0.050  差额 +0.015
              → 「来自 1 笔系统外成交（12-01 23:07）」→ 接管   ← 同一笔！
    08:39:27  DB +0.050  EX +0.065  差额 +0.015
              → 「来自 1 笔系统外成交（12-02 00:37）」→ 接管
    09:11:36  DB +0.035  EX +0.050  差额 +0.015
              → 「来自 1 笔系统外成交（12-02 01:09）」→ 接管

被用来解释的成交**全都早于仓本身**（仓建在 06:37，成交是前一天 22:41 /
23:07），物理上不可能是它的成因。而每一次「解释成功」都凭空长出一笔新
lot（+0.040 与 +0.015×4）—— 这就是后来「本地账 0.080 vs 交易所 0.050」
重复记账的来源，也是「真实持仓页 4 笔持仓中」的来源。三个事故同一根。

旧代码只校验「数量能不能凑上」，于是「解释」退化成了记账幻觉：
一笔旧成交可以解释今天任何一个新差额，而且每次都能再被用一遍。

★ 本文件钉住五条：
  1. 早于「本地账最后一笔记账时刻」的成交不许参与解释（判 unknown）
  2. 同一笔旧成交不许为两次不同的差额作解释
  3. 真正的新成交仍然能解释 —— 闸不能把正常工作也挡死
  4. 界的存在只能让结论更保守，不能把 ours（硬停）洗成 manual（静默对齐）
  5. 生产调用点必须真的把界传下去（否则修复只在文档里成立）
"""
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from ai_trader.trade_db import TradeDB                        # noqa: E402
from ai_trader.trading import engine as E                      # noqa: E402

MIN = 60_000
#: 本地账的仓建于这一刻（生产 12-02 06:37:01 = 1796164621505）
BOOK_TS = 1796164621505


def fill(ts, side, qty, price=60000.0, rp=0.0, cid="aos_manual"):
    return {"ts": ts, "side": side, "qty": qty, "price": price,
            "realized_pnl": rp, "commission": 0.01, "client_id": cid}


# ----------------------------------------------------------------------
# 一、旧成交不许参与解释
# ----------------------------------------------------------------------

def test_fill_older_than_the_book_cannot_explain_the_delta():
    """生产现场原样复现：仓 06:37 建，用前一天 23:07 的成交解释 +0.015。

    数量完全能凑上（0.015 == 0.015），但它在那笔仓建起来之前就已经成交 ——
    它不可能是这笔差额的成因。
    """
    old = fill(BOOK_TS - 7 * 3600 * 1000, "BUY", 0.015)
    prov, used = E.classify_delta([old], 0.015, since_ts=BOOK_TS)
    assert prov == E.PROV_UNKNOWN, (
        u"用一笔比仓还早 7 小时的成交解释了差额，判成了 %r" % (prov,))
    assert used == [] or all(int(f["ts"]) > BOOK_TS for f in used)


def test_fill_exactly_at_the_book_moment_is_not_eligible():
    """边界那一笔恰好就是「本地账最后一笔记账」自己 —— 它已经入过账了。

    ★ 界必须是严格大于。写成 >= 就会把那笔已经记过的成交再拿来解释一次，
      等于同一笔成交记两遍。
    """
    edge = fill(BOOK_TS, "BUY", 0.015)
    prov, _ = E.classify_delta([edge], 0.015, since_ts=BOOK_TS)
    assert prov == E.PROV_UNKNOWN, (
        u"边界上那笔（正好等于本地账最后一笔记账时刻）被当成了新成交 —— "
        u"它已经入过账，再解释一次就是重复记账")


def test_same_old_fill_cannot_explain_two_different_deltas():
    """同一笔旧成交不许为两次差额各作一次解释（生产 07:10 与 07:44）。"""
    old = fill(BOOK_TS - 5 * 3600 * 1000, "BUY", 0.015)
    a = E.classify_delta([old], 0.015, since_ts=BOOK_TS)
    b = E.classify_delta([old], 0.015, since_ts=BOOK_TS)
    assert a[0] == E.PROV_UNKNOWN and b[0] == E.PROV_UNKNOWN, (
        u"一笔旧成交被反复用来解释不同的差额（%r / %r）—— 每解释成功一次"
        u"就凭空多出一笔 lot" % (a[0], b[0]))


def test_mixed_fills_only_the_new_one_counts():
    """历史里混着一堆旧成交 + 一笔真正的新成交 → 只有新的那笔算。"""
    fills = [
        fill(BOOK_TS + 10 * MIN, "BUY", 0.015),      # 新：在界之后
        fill(BOOK_TS - 7 * 3600 * 1000, "BUY", 0.020),
        fill(BOOK_TS - 8 * 3600 * 1000, "BUY", 0.030),
    ]
    prov, used = E.classify_delta(fills, 0.015, since_ts=BOOK_TS)
    assert prov == E.PROV_MANUAL
    assert len(used) == 1 and int(used[0]["ts"]) == BOOK_TS + 10 * MIN, (
        u"用到了界之前的旧成交：%r" % ([f["ts"] for f in used],))


# ----------------------------------------------------------------------
# 二、闸不能把正常工作挡死
# ----------------------------------------------------------------------

def test_genuinely_new_fill_still_explains_the_delta():
    """界之后的真·新成交必须照旧能被解释成人工仓（否则人工单再也接管不了）。"""
    new = fill(BOOK_TS + 3 * MIN, "BUY", 0.015)
    prov, used = E.classify_delta([new], 0.015, since_ts=BOOK_TS)
    assert prov == E.PROV_MANUAL, (
        u"真正的新成交被判成 %r —— 人工接管会彻底失效" % (prov,))
    assert len(used) == 1


def test_our_own_new_fill_still_halts():
    """★ 闸不能变哑：我们自己的新成交仍然必须判 ours（硬停）。"""
    mine = fill(BOOK_TS + 3 * MIN, "SELL", 0.015, rp=1.0, cid="AI-abc")
    prov, _ = E.classify_delta([mine], -0.015, since_ts=BOOK_TS)
    assert prov == E.PROV_OURS, (
        u"我们自己的成交被判成 %r —— 漏成交回报这种真故障不会再硬停" % (prov,))


def test_unknown_client_id_on_a_new_fill_is_still_unknown():
    """三态不能退化：新成交但归属查不出来 → unknown（硬停）。"""
    f = fill(BOOK_TS + 3 * MIN, "BUY", 0.015, cid=None)
    prov, _ = E.classify_delta([f], 0.015, since_ts=BOOK_TS)
    assert prov == E.PROV_UNKNOWN


# ----------------------------------------------------------------------
# 三、不设界时必须与旧行为完全一致
# ----------------------------------------------------------------------

def test_without_a_floor_behaviour_is_unchanged():
    """`since_ts=0`（拿不到界）→ 退回旧口径，不能把所有归因都变成 unknown。

    ★ 这一点很重要：如果拿不到界就一律 unknown，那么一次数据库读失败
      就会让每一轮对账都硬停。宁可先用老口径，也不能把系统变成永久停机。
    """
    old = fill(BOOK_TS - 7 * 3600 * 1000, "BUY", 0.015)
    prov, used = E.classify_delta([old], 0.015, since_ts=0)
    assert prov == E.PROV_MANUAL, (
        u"不设界时的行为变了（%r）—— 历史调用点会集体失效" % (prov,))
    assert len(used) == 1


def test_only_old_fills_means_unknown_not_stale_match():
    """全是旧成交、凑不出量 → unknown（不是"硬凑一个"）。"""
    prov, _ = E.classify_delta(
        [fill(BOOK_TS - 3600 * 1000, "BUY", 0.005)], 0.015, since_ts=BOOK_TS)
    assert prov == E.PROV_UNKNOWN


# ----------------------------------------------------------------------
# 四、界的口径：三张表里最晚的那一刻
# ----------------------------------------------------------------------

def _db(tmp_path):
    db = TradeDB(str(tmp_path / "t.db"))
    db.start()
    return db


def _trade(db, **kw):
    d = {"symbol": "BTCUSDT", "side": "long", "qty": 0.01,
         "entry_ts": 1000, "entry_price": 60000.0,
         "exit_ts": None, "exit_price": None,
         "pnl_gross": 0.0, "fee": 0.0, "pnl_net": 0.0,
         "open_reason": "x", "paper": 0}
    d.update(kw)
    db.log_trade(d)


def _fill(db, ts, symbol="BTCUSDT", paper=0):
    db.log_fill({"order_id": ts, "ts": ts, "symbol": symbol,
                 "side": "BUY", "price": 60000.0, "qty": 0.01,
                 "fee": 0.0, "paper": paper})


def test_last_booked_fill_ts_takes_the_latest_of_three(tmp_path):
    """界必须取 entry_ts / exit_ts / fills.ts 三者的**最大**值。

    ★ 只看其中一个都不行：任何一个漏掉，界就会偏早，早于真实记账时刻，
      于是又放进了本不该参与的旧成交。
      这里让三张表各自出现一个可能被误取成"最小"的值：
        entry 1000 / exit 2000 / fills 0.5k 与 3000
      正确结果是 3000；取最小会得到 500 → 被判错。
    """
    db = _db(tmp_path)
    try:
        assert db.last_booked_fill_ts("BTCUSDT") == 0, "空库应返回 0"
        _trade(db, entry_ts=1000, exit_ts=2000, exit_price=60100.0)
        _fill(db, 500)
        _fill(db, 3000)
        import time as _t
        _t.sleep(1.0)
        got = db.last_booked_fill_ts("BTCUSDT")
        assert got == 3000, (
            u"没取到三张表的最大值（应为 3000，实际 %r）—— 界取小了会把"
            u"已经入过账的旧成交放回来" % (got,))
    finally:
        db.stop()


def test_last_booked_fill_ts_ignores_other_symbols(tmp_path):
    """别的品种的成交不能抬高这个品种的界（会把真成交挡在外面）。"""
    db = _db(tmp_path)
    try:
        _fill(db, 9000, symbol="ETHUSDT")
        _fill(db, 5000)
        import time as _t
        _t.sleep(1.0)
        got = db.last_booked_fill_ts("BTCUSDT")
        assert got == 5000, u"被别的品种的时间戳带偏了（%r）" % (got,)
    finally:
        db.stop()


# ----------------------------------------------------------------------
# 五、端到端：对账必须真的把界传下去
# ----------------------------------------------------------------------

@pytest.mark.asyncio
async def test_reconcile_passes_the_floor_to_classification(tmp_path):
    """★ 生产调用点必须真的传 `since_ts`。

    只改纯函数、不在调用点接线，这个修复就只在文档里成立 ——
    本仓库为这件事专门吃过亏（`is_ours` 那次）。
    """
    seen = {}

    real = E.classify_delta

    def _spy(fills, delta, is_ours=None, since_ts=0):
        seen["since_ts"] = since_ts
        seen["delta"] = delta
        return real(fills, delta, is_ours=is_ours, since_ts=since_ts)

    db = _db(tmp_path)
    try:
        _trade(db, qty=0.05, entry_ts=BOOK_TS, open_reason="实盘对账接管")
        import time as _t
        _t.sleep(1.0)

        class _Ex:
            name = "live"
            supports_fill_history = True

            async def recent_fills(self):
                return [fill(BOOK_TS - 3600 * 1000, "BUY", 0.015)]

        class _Eng:
            ex = _Ex()
            db = None
            tcfg = type("T", (), {"symbol": "BTCUSDT"})()

            def _is_ours(self, cid):
                return str(cid or "").startswith("AI-")

        eng = _Eng()
        eng.db = db
        E.classify_delta = _spy
        try:
            prov, _ = await E.DecisionEngine._classify_position_delta(eng, 0.015)
        finally:
            E.classify_delta = real

        assert seen.get("since_ts") == BOOK_TS, (
            u"对账没把「本地账最后一笔记账时刻」传下去（拿到 %r）—— "
            u"这个修复在生产上等于没接" % (seen.get("since_ts"),))
        assert prov == E.PROV_UNKNOWN, (
            u"传了界却仍然用旧成交解释（%r）" % (prov,))
    finally:
        db.stop()

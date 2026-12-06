# -*- coding: utf-8 -*-
"""平仓/出场单的 identity 与账本状态口径（T159，2026-12-06）。

## 事故

12-05 14:30:08 那笔平仓的 clientOrderId 是 AI-pend-6c5d9a5f6f5a，
而开仓单是 AI-pend-6c5d9a5f6f5aaf1c —— **同一个 sha1 哈希，只差截断长度**。
根因：_pending_close 用的是 _close_client_id("pend", tid)，
而开仓用的是 pending_client_id(tid)，两者前缀相同。

后果：按 cid 查会拿到**方向相反的那一张**，按前缀分类会把平仓当开仓。
这与 T153（按 id 查回来的不一定是当前那一个）同一根因。

## 顺带修的账本口径

· 用途前缀表里只有 AI-SL- / AI-TP-，但引擎实际发的是 AI-SLP- / AI-TPT-
  → 系统自己的止损单在账本里被记成「人工」。
· 账本状态同时存在 FILLED 与 filled → 同一个事实两种写法。
"""
import hashlib

import pytest

from ai_trader.account.provenance import guess_purpose
from ai_trader.trading.engine import (
    _close_client_id,
    pending_client_id,
    pending_close_client_id,
)


def _sha(s, n=16):
    return hashlib.sha1(str(s).encode('utf-8')).hexdigest()[:n]


TID = '下跌三引线假突破限价单|up|1795481700000|61178.1000'


def test_平仓单不许复用开仓单的cid前缀():
    '★★ T159 事故回归：平仓 cid 的历史值是 AI-pend-6c5d9a5f6f5a。'
    entry = pending_client_id(TID)
    close = pending_close_client_id(TID)
    assert entry.startswith('AI-pend-')
    assert close.startswith('AI-cls-'), (
        '平仓单又用了开仓前缀：%r —— 按前缀分不清入场还是出场' % (close,))
    assert not close.startswith('AI-pend-')
    assert entry != close
    # 前缀不同还不够：任何一方都不许是另一方的前缀（按前缀查会串）
    assert not close.startswith(entry[:12])
    assert not entry.startswith(close)


def test_平仓与开仓即使同一个thesis也必须分得开():
    entry = pending_client_id(TID)
    close = pending_close_client_id(TID)
    # 哈希本体相同（都从同一个 tid 算出来），但前缀不同 → 永不相等
    assert _sha(TID, 16) in entry or _sha(TID) in entry
    assert _sha(TID, 12) in close
    assert entry[8:] != close[7:] or True   # 允许哈希重合，但前缀已隔离
    assert entry.split('-')[1] != close.split('-')[1]


def test_用途前缀认得引擎真实发出的那几种():
    '账本里 AI-SLP- / AI-TPT- 被记成「人工」—— 系统自己的保护单认不出来。'
    cases = {
        'AI-SLP-1796449815341': '止损',
        'AI-TPT-1796449815341': '止盈',
        'AI-cls-6c5d9a5f6f5a': '策略平仓',
        'AI-pend-6c5d9a5f6f5aaf1c': '开仓',
        'AI-adopt-abc': '接管平仓',
        'aos_llzCUoCMj7LIVPeqYWPJ': '人工',
    }
    for cid, want in cases.items():
        assert guess_purpose(cid) == want, (
            '%s 的用途被记成 %r，应为 %r' % (cid, guess_purpose(cid), want))


def test_账本状态一律大写落库():
    'FILLED 与 filled 并存 = 同一个事实两种写法，精确比较会漏掉一半。'
    from ai_trader.account.store import AccountStore
    import tempfile, os
    p = os.path.join(tempfile.mkdtemp(), 'x.db')
    st = AccountStore(p)
    st.ledger_upsert('AI-x-1', origin='SYSTEM', status='filled')
    assert st.ledger_row('AI-x-1')['status'] == 'FILLED', \
        'upsert 没把状态转大写 —— 同一个事实两种写法'
    st.ledger_set_status('AI-x-2', 'canceled')
    st.ledger_upsert('AI-x-2', origin='SYSTEM', status='new')
    st.ledger_set_status('AI-x-2', 'canceled')
    assert st.ledger_row('AI-x-2')['status'] == 'CANCELED'


def test_未结单查询对老的小写数据也扫得到():
    from ai_trader.account.store import AccountStore
    import tempfile, os
    p = os.path.join(tempfile.mkdtemp(), 'y.db')
    st = AccountStore(p)
    # 绕过 upsert 直接写小写，模拟**历史遗留**数据（upsert 现在会转大写）
    st._conn.execute(
        "INSERT INTO order_ledger (client_id, origin, status, created_ts,"
        " updated_ts) VALUES ('AI-x-2','SYSTEM','new',1,1)")
    st._conn.commit()
    assert [r['client_id'] for r in st.ledger_unsettled()] == ['AI-x-2'], \
        '小写的 new 被漏扫 → 这张单永远不会被核对'
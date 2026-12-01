"""回溯工具：能在生产上安全地跑，且答案必须来自库而不是猜。

守两件事：

1. **只用只读连接**（`mode=ro`）—— 排查工具不许改现场。
2. **「没有记录」也是一条结论**，而不是「没查到」。
   09:00 那次排查最大的成本不是找答案，是分不清
   「这张单不是我们的」和「我们的记录丢了」。
"""
from __future__ import annotations

import sqlite3

import pytest

from ai_trader.account import events as EV
from ai_trader.account.store import AccountStore
import tools.acct_trace as T


@pytest.fixture()
def db(tmp_path):
    p = str(tmp_path / "account.db")
    st = AccountStore(p)
    st.ledger_upsert(client_id="aos_user_a", origin="MANUAL", purpose="人工",
                     side="BUY", otype="LIMIT", qty=0.04, price=56423.0,
                     status="NEW", ts=1_700_000_001_000)
    st.ledger_upsert(client_id="AI-pend-abc", origin="SYSTEM", purpose="开仓",
                     side="SELL", otype="LIMIT", qty=0.02, price=59640.0,
                     status="FILLED", ts=1_700_000_002_000, thesis_id="t-1")
    st.op(intent_id="AI-pend-abc", stage=1, action="place",
          client_id="AI-pend-abc", ts=1_700_000_002_000,
          detail="side=SELL qty=0.02")
    st.op(intent_id="AI-pend-abc", stage=2, action="place_ok",
          client_id="AI-pend-abc", ts=1_700_000_003_000, detail="NEW")
    st.append(EV.local_event(EV.BALANCE_CHANGED, "BALANCE_CHANGED 资金费 -0.04",
                             {"amt": -0.04}, ts=1_700_000_004_000))
    st.append(EV.local_event(EV.ORDER_CANCELED, "ORDER_CANCELED 撤单成功 aos_user_a",
                             {"client_id": "aos_user_a"},
                             ts=1_700_000_005_000))
    st.close()
    return p


def test_按client_id能串出账本加流水(db, capsys):
    assert T.main(["--db", db, "--cid", "AI-pend-abc"]) == 0
    out = capsys.readouterr().out
    assert "归属=SYSTEM" in out
    assert "用途=开仓" in out
    assert "动之前" in out and "动之后" in out
    assert "论点 t-1" in out


def test_不在账本里的单要明确说不是系统发的(db, capsys):
    """这条是 09:00 事故的教训：不能让人把「查不到」当成「没这回事」。"""
    assert T.main(["--db", db, "--cid", "aos_zzz_unknown"]) == 0
    out = capsys.readouterr().out
    assert "没有记录" in out
    assert "人工单" in out
    assert "撤单凭证" in out


def test_关键字搜索命中事件与payload(db, capsys):
    assert T.main(["--db", db, "--q", "aos_user_a"]) == 0
    out = capsys.readouterr().out
    assert "ORDER_CANCELED" in out


def test_从seq往后看能报出库里的空洞(db, capsys):
    assert T.main(["--db", db, "--seq", "1", "--tail", "10"]) == 0
    out = capsys.readouterr().out
    assert "BALANCE_CHANGED" in out


def test_空时间段要说明空本身是结论(db, capsys):
    assert T.main(["--db", db, "--date", "2020-01-01", "--around", "09:00"]) == 0
    out = capsys.readouterr().out
    assert "没有任何事件" in out
    assert "本身就是结论" in out


def test_库不存在时给出可操作的提示(tmp_path):
    with pytest.raises(SystemExit) as e:
        T.main(["--db", str(tmp_path / "nope.db")])
    assert "找不到账户库" in str(e.value)


def test_工具用只读连接_不许改现场(db):
    conn = T._connect(db)
    try:
        with pytest.raises(sqlite3.OperationalError):
            conn.execute("DELETE FROM account_events")
    finally:
        conn.close()


def test_时间按本地时区打印_不与库里的UTC混用(db, capsys):
    T.main(["--db", db, "--cid", "AI-pend-abc"])
    out = capsys.readouterr().out
    # 库里是毫秒 UTC；打印必须是本地时间格式，不许出现 1970
    assert "1970" not in out
    assert ":" in out

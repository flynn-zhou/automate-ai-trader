# -*- coding: utf-8 -*-
"""T251（2026-12-13）：kbar 演化层的**深度**与**原子重建**。

背景事故：2026-12-09 21:10:07，kbar 定时任务 status=1 退出，
演化层从约 200 天掉到 22 行。三个结构性原因，各自锁一份测试：

  ① facts 层是纯增量的（每轮 1 根新 bar + 21 根预热 = 22 行），
     所以一旦被清空，**自己永远长不回历史**；
  ② `build_and_persist_facts(rebuild=True)` 原来的删除与写入分属
     两个会话、各自 commit —— 中途崩溃就留空表；
  ③ `kbar_freshness.py` 只查 MAX(ts)（尾巴），从不查深度（覆盖多少天），
     于是「缩水」对监控完全隐形，事故后 4 天无人发现。

这份测试分别证明：事务会回滚、闸能抓到缩水、正常增长不被误判。
"""
import sqlite3

import pytest

from ai_trader.kbar.store import KBarStore

M5 = 300000
T0 = 1797000000000
# 这份测试只验「缩水」，不验「停更」：把滞后阈值放到极大，
# 否则 15m 那几根样本会因为「离 now 太远」被判 stale，掩盖缩水信号。
LAG = 1e9


def _evo_rows(n, start=T0, iv=M5):
    """造 n 行最小可用的演化行（字段对齐 EVO_FACT_COLS 的必填项）。"""
    return [{"symbol": "BTCUSDT", "interval_ms": iv, "ts": start + i * iv,
             "idx": 0, "o": 100.0, "h": 101.0, "l": 99.0, "c": 100.5,
             "v": 1.0, "q": 1.0, "n": 1, "b": 1.0, "s": 1}
            for i in range(n)]


def _seed(path, n):
    """种 n 根 5m，另加几根 15m。

    为什么要种 15m：`check()` 会把「某个周期没有任何数据」判成 stale（那是
    最坏情况，不能算没问题），于是 ok 恒为 False，就测不到缩水这一条了。
    """
    st = KBarStore(str(path))
    st.upsert_evolution(_evo_rows(n))
    st.upsert_evolution(_evo_rows(3, iv=900000))
    cnt = st.evolution_counts("BTCUSDT", M5)["bars"]
    st.close()
    return cnt


# ------------------------------------------------------------- ② 原子性
def test_rebuild_rolls_back_when_write_fails(tmp_path):
    """删和写必须同生同死：写入崩了，旧数据必须还在。

    这正是 12-09 事故的形状 —— 旧代码 delete 先 commit，写入后来另起
    一个会话，崩在中间就是空表。
    """
    db = tmp_path / "k.db"
    assert _seed(db, 40) == 40

    st = KBarStore(str(db))
    with pytest.raises(RuntimeError):
        with st.atomic():
            st.delete_evolution("BTCUSDT", M5)
            raise RuntimeError("模拟写入阶段崩溃")
    after = st.evolution_counts("BTCUSDT", M5)["bars"]
    assert after == 40, "回滚失败：删除已提交，旧数据没了（%d 行）" % after
    st.close()


def test_atomic_commits_delete_and_write_together(tmp_path):
    db = tmp_path / "k.db"
    _seed(db, 40)
    st = KBarStore(str(db))
    with st.atomic():
        st.delete_evolution("BTCUSDT", M5)
        st.upsert_evolution(_evo_rows(5, start=T0 + 1000 * M5))
    assert st.evolution_counts("BTCUSDT", M5)["bars"] == 5
    st.close()


def test_delete_outside_atomic_still_commits_immediately(tmp_path):
    """没包在 atomic 里时行为不变 —— 不许把旧用法改坏。"""
    db = tmp_path / "k.db"
    _seed(db, 10)
    st = KBarStore(str(db))
    st.delete_evolution("BTCUSDT", M5)
    assert st.evolution_counts("BTCUSDT", M5)["bars"] == 0
    st.close()
    st2 = KBarStore(str(db))
    assert st2.evolution_counts("BTCUSDT", M5)["bars"] == 0
    st2.close()


# ------------------------------------------------------------- ① 深度可见
def test_depth_reports_rows_and_span(tmp_path):
    from tools.kbar_freshness import _depth
    db = tmp_path / "k.db"
    _seed(db, 288)                     # 288 根 5m = 1 天
    con = sqlite3.connect(str(db))
    d = _depth(con, M5)
    con.close()
    assert d["rows"] == 288
    assert 0.99 < d["span_days"] <= 1.0, d   # 287 个间隔 = 0.9965 天


# ------------------------------------------------------------- ③ 缩水闸
def test_shrink_is_detected_against_peak(tmp_path):
    from tools.kbar_freshness import check
    db = tmp_path / "k.db"
    _seed(db, 288)
    now = T0 + 288 * M5
    first = check(str(db), LAG, now_ms=now, prev=None)
    assert first["layers"]["5m"]["peak_rows"] == 288
    assert not first["layers"]["5m"]["shrunk"], "第一次跑不许判缩水"
    assert first["ok"] is True

    # 表被删到只剩 22 行（事故形状）
    st = KBarStore(str(db))
    st.delete_evolution("BTCUSDT", M5)
    st.upsert_evolution(_evo_rows(22, start=T0 + 266 * M5))
    st.close()

    second = check(str(db), LAG, now_ms=T0 + 288 * M5, prev=first)
    v = second["layers"]["5m"]
    assert v["rows"] == 22
    assert v["shrunk"] is True, v
    assert v["peak_rows"] == 288, "峰值只增不减"
    assert second["ok"] is False, "缩水必须 ok=False，否则 systemd 不会 failed"
    assert v["stale"] is False, "尾巴仍新鲜 —— 这正是老闸看不见的原因"


def test_healthy_growth_is_not_flagged(tmp_path):
    from tools.kbar_freshness import check
    db = tmp_path / "k.db"
    _seed(db, 100)
    first = check(str(db), LAG, now_ms=T0 + 100 * M5, prev=None)
    st = KBarStore(str(db))
    st.upsert_evolution(_evo_rows(300))
    st.close()
    second = check(str(db), LAG, now_ms=T0 + 300 * M5, prev=first)
    assert second["layers"]["5m"]["shrunk"] is False
    assert second["layers"]["5m"]["peak_rows"] == 300
    assert second["ok"] is True


def test_small_variance_is_within_tolerance(tmp_path):
    """掉 20% 以内不算缩水 —— 避免正常抖动天天报警。"""
    from tools.kbar_freshness import check
    db = tmp_path / "k.db"
    _seed(db, 100)
    first = check(str(db), LAG, now_ms=T0 + 100 * M5, prev=None)
    st = KBarStore(str(db))
    st.delete_evolution("BTCUSDT", M5)
    st.upsert_evolution(_evo_rows(85))
    st.close()
    second = check(str(db), LAG, now_ms=T0 + 100 * M5, prev=first)
    assert second["layers"]["5m"]["shrunk"] is False
    assert second["ok"] is True

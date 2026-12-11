# -*- coding: utf-8 -*-
"""P1 前视修复验收：不完整的桶不许当成完整 K 线交出去。

2026-12-10 策略审计的发现（前视专项）：
    `_bucket_rows` 原来把所有桶原样交出，包括**还没走完的末桶**。
    1m→5m 时最后一桶可能只有 1~4 分钟，被当完整 5m 写进演化层，
    而它正好是序列最后一根 —— 下游 `detect_all` 逐根扫到它、
    `close_ms = bar.ts + 周期` 落在**未来**，形态在 K 没走完时就被判成立。

这组测试钉住两条语义：
    末桶不完整 → **丢弃**（子 K 还在到，不能当完整）
    中间桶不完整 → **保留 + 上报**（是数据空洞，丢了就是静默跳根）

★ 每条守卫都要能变异证明：把 `_bucket_rows` 里丢弃末桶那三行删掉，
  `test_trailing_incomplete_bucket_is_dropped` 必须变红。
  只绿不红的测试等于没测。
"""
import importlib.util
import os

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

IV_1M = 60_000
IV_5M = 300_000
IV_15M = 900_000
IV_30M = 1_800_000
T0 = 1_700_000_100_000 - (1_700_000_100_000 % IV_30M)   # 对齐到 30m 边界


def _load_ingest():
    path = os.path.join(ROOT, "tools", "ingest_kbar.py")
    spec = importlib.util.spec_from_file_location("_ingest_kbar_p1", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


ING = _load_ingest()


def _m1(n, base=T0, price=100.0):
    """造 n 根连续的 1m bar（o/h/l/c 都随下标变化，便于发现取错根）。"""
    return [(base + i * IV_1M, price + i, price + i + 1.0, price + i - 1.0,
             price + i + 0.5, 1.0) for i in range(n)]


# ------------------------------------------------------- 末桶（前视入口）

def test_trailing_incomplete_bucket_is_dropped():
    """★ 核心：末桶只有 3/5 根子 K 时，必须整桶丢弃，不许交出去。

    这就是前视的入口：交出去的半根 5m 会成为序列最后一根，
    而它的 close 时刻在未来。
    """
    rows = _m1(8)          # 5m 桶 1 完整(5 根)，桶 2 只有 3 根
    gaps = []
    out = ING._bucket_rows(rows, IV_5M, IV_1M, gaps=gaps)
    assert len(out) == 1, "半根末桶必须被丢弃，实际交出了 %d 根" % len(out)
    assert out[0][0] == T0
    assert any(g["kind"] == "trailing_dropped" and g["have"] == 3
               and g["need"] == 5 for g in gaps), gaps


def test_trailing_complete_bucket_is_kept():
    """走完的末桶必须照常交出 —— 守卫不许误杀正常数据。"""
    rows = _m1(10)         # 正好 2 个完整 5m 桶
    gaps = []
    out = ING._bucket_rows(rows, IV_5M, IV_1M, gaps=gaps)
    assert len(out) == 2, "完整末桶被误丢：%d 根" % len(out)
    assert not [g for g in gaps if g["kind"] == "trailing_dropped"]
    assert gaps == []


def test_single_partial_bucket_yields_nothing():
    """只有 1 根 1m 时连一个完整 5m 都没有 → 返回空，不是返回半根。"""
    out = ING._bucket_rows(_m1(1), IV_5M, IV_1M)
    assert out == [], out


# ------------------------------------------------------- 中间桶（数据空洞）

def test_interior_partial_bucket_is_kept_and_reported():
    """中间桶缺子 K 是数据空洞：**保留**（丢=静默跳根）+ **必须上报**。

    这里桶 1 完整、桶 2 缺 1 根、桶 3 完整。缺的那根再也等不到了，
    所以桶 2 不能被当成末桶丢掉 —— 它不是「还没到」。
    """
    rows = _m1(5) + _m1(4, base=T0 + IV_5M) + _m1(5, base=T0 + 2 * IV_5M)
    gaps = []
    out = ING._bucket_rows(rows, IV_5M, IV_1M, gaps=gaps)
    assert len(out) == 3, "中间桶被丢掉了（静默跳根）：%d 根" % len(out)
    holes = [g for g in gaps if g["kind"] == "interior_partial"]
    assert len(holes) == 1, gaps
    assert holes[0]["bucket_ts"] == T0 + IV_5M
    assert holes[0]["have"] == 4 and holes[0]["need"] == 5


def test_interior_partial_is_not_confused_with_trailing():
    """末尾是完整的，中间有洞 → 只报 interior，不许动末桶。"""
    rows = _m1(5) + _m1(4, base=T0 + IV_5M) + _m1(5, base=T0 + 2 * IV_5M)
    gaps = []
    out = ING._bucket_rows(rows, IV_5M, IV_1M, gaps=gaps)
    assert [r[0] for r in out] == [T0, T0 + IV_5M, T0 + 2 * IV_5M]
    assert not [g for g in gaps if g["kind"] == "trailing_dropped"]


# ------------------------------------------------------- 参数校验

def test_source_interval_is_required():
    """★ 源周期不给默认值 —— 漏传必须当场 TypeError，不许静默跳过完整性检查。"""
    try:
        ING._bucket_rows(_m1(5), IV_5M)
    except TypeError:
        return
    raise AssertionError("缺少 src_interval_ms 居然没报错 —— 完整性检查会静默失效")


def test_non_divisible_interval_raises():
    """目标周期不是源周期整数倍 → 桶里该有几根子 K 无法确定，必须报错。"""
    try:
        ING._bucket_rows(_m1(5), IV_5M + 1000, IV_5M)
    except ValueError as e:
        assert "整数倍" in str(e), e
        return
    raise AssertionError("不能整除居然没报错")


def test_zero_source_interval_raises():
    try:
        ING._bucket_rows(_m1(5), IV_5M, 0)
    except ValueError as e:
        assert "源周期" in str(e), e
        return
    raise AssertionError("源周期 0 居然没报错")


# ------------------------------------------------ 30m 那条路（15m→30m）

def test_30m_from_15m_drops_half_formed_tail():
    """30m = 2 根 15m。只有 3 根 15m 时，30m 只能出 1 根（第 2 桶半根丢弃）。

    这条守的是另一条真实路径：`--from-kbar-15m`。改之前它会写出
    「半根 30m」，而 30m 的 ema20 正是挂单链的观察线。
    """
    rows = [(T0 + i * IV_15M, 100.0 + i, 101.0 + i, 99.0 + i, 100.5 + i, 1.0)
            for i in range(3)]
    gaps = []
    out = ING._bucket_rows(rows, IV_30M, IV_15M, gaps=gaps)
    assert len(out) == 1, out
    assert out[0][0] == T0
    assert gaps and gaps[0]["kind"] == "trailing_dropped"


def test_no_gaps_list_does_not_crash():
    """`gaps` 是可选 out-param：不传也必须正常工作（老调用点）。"""
    out = ING._bucket_rows(_m1(7), IV_5M, IV_1M)
    assert len(out) == 1
    assert out[0][4] == 104.5   # 第 5 根的 c


def test_report_gaps_mentions_hole_and_tail():
    """诊断文本必须把两种桶分开说，且带上 缺/应 的根数。"""
    gaps = [{"kind": "trailing_dropped", "bucket_ts": T0 + 4 * IV_5M,
             "have": 3, "need": 5},
            {"kind": "interior_partial", "bucket_ts": T0, "have": 4, "need": 5}]
    txt = ING._report_gaps(gaps, "5m")
    assert "丢弃" in txt and "数据空洞" in txt, txt
    assert "3/5" in txt and "4/5" in txt, txt


def test_report_gaps_empty_when_clean():
    assert ING._report_gaps([], "5m") == ""

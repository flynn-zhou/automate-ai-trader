# -*- coding: utf-8 -*-
"""K 线周期聚合（研究/诊断用，只读）。

把一个**细周期**的 K 线合成**粗周期**的桶，OHLC 规则与全仓一致：

    open_time = 桶首根子 K 线的 open_time（对齐到 `per_ms` 的整点）
    open      = 首根 open
    high      = max(high)
    low       = min(low)
    close     = 末根 close
    volume    = sum(volume)

★★ 只产出**已收盘**的桶。一个桶成立的条件是三条同时满足：

    ① 子 K 线根数恰好 = per_ms // base_ms；
    ② 子 K 线的开盘时刻恰好是该桶应有的那 k 个 offset（不是「差不多」，
       错位一根就是另一根 K 线）；
    ③ 根数凑满 —— 尾部那个凑不满的桶一律丢弃。

  ③ 是「不许用未完成桶」的落地：未完成桶的问题**不是**少了几根，而是这段
  行情还没走完（close 会继续变）。任何「拿当前价补最后一根」的做法都会把
  未来的收盘价喂给回测。

★ 本模块不读配置、不碰网络、不做任何判定；只提供
  period_ms / load_bars / aggregate / resample / verify_native /
  available_intervals / coverage 这几个纯函数，供任何研究脚本复用。

用法（在别的脚本里）：

    from tools.kline_agg import resample
    bars, st = resample("data/mp_klines.db", "2h", base_interval="5m")
    print(st)        # AggStats(per_ms=7200000, n_buckets=9277, ...)
"""
from __future__ import annotations

import os
import sqlite3
import sys
from typing import Dict, List, NamedTuple, Optional, Sequence, Tuple

_HERE = os.path.dirname(os.path.abspath(__file__))
_ROOT = os.path.dirname(_HERE)
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from ai_trader.trading.multipin import Bar  # noqa: E402

#: 常用周期的毫秒数。聚合只要求 per_ms 是 base_ms 的整数倍，不限于这张表。
PERIOD_MS = {
    "3m": 180_000,
    "5m": 300_000,
    "15m": 900_000,
    "30m": 1_800_000,
    "1h": 3_600_000,
    "2h": 7_200_000,
    "4h": 14_400_000,
    "6h": 21_600_000,
    "8h": 28_800_000,
    "12h": 43_200_000,
    "1d": 86_400_000,
}

#: 仓库默认行情库（只读打开）。
DEFAULT_DB = os.path.join(_ROOT, "data", "mp_klines.db")


def period_ms(period: str) -> int:
    """'4h' / '30m' / '1d' / '90m' → 毫秒。不认识的写法直接抛，不猜。"""
    key = str(period).strip().lower()
    if key in PERIOD_MS:
        return PERIOD_MS[key]
    unit = key[-1:]
    num = key[:-1]
    if unit == "m" and num.isdigit():
        return int(num) * 60_000
    if unit == "h" and num.isdigit():
        return int(num) * 3_600_000
    if unit == "d" and num.isdigit():
        return int(num) * 86_400_000
    raise ValueError("看不懂的周期写法：%r（例：'5m' '30m' '2h' '4h' '1d'）"
                     % (period,))


def period_label(per_ms: int) -> str:
    """毫秒 → 最短的周期写法（只用于显示）。"""
    for name, ms in sorted(PERIOD_MS.items(), key=lambda kv: kv[1]):
        if ms == int(per_ms):
            return name
    if int(per_ms) % 86_400_000 == 0:
        return "%dd" % (int(per_ms) // 86_400_000)
    if int(per_ms) % 3_600_000 == 0:
        return "%dh" % (int(per_ms) // 3_600_000)
    return "%dm" % (int(per_ms) // 60_000)


def connect_ro(db_path: str = DEFAULT_DB) -> sqlite3.Connection:
    """只读打开行情库（绝不写）。路径里的反斜杠统一成斜杠。"""
    uri = "file:%s?mode=ro" % str(db_path).replace("\\", "/")
    return sqlite3.connect(uri, uri=True)


def available_intervals(db_path: str = DEFAULT_DB) -> List[str]:
    """库里现成的 interval（按根数从多到少）。"""
    con = connect_ro(db_path)
    try:
        rows = con.execute(
            "select interval, count(*) as n from klines group by interval"
            " order by n desc").fetchall()
    finally:
        con.close()
    return [str(r[0]) for r in rows]


def load_bars(db_path: str, interval: str,
              until_ts: Optional[int] = None) -> List[Bar]:
    """读一个周期的全部 K 线（按 open_time 升序）。

    Args:
        until_ts: 只保留 open_time < until_ts 的根（可选，用于把两个数据源
            截到同一个窗口上比较）。

    Returns:
        List[Bar]。ts 是**开盘时刻**（UTC 毫秒），与全仓一致。
    """
    con = connect_ro(db_path)
    try:
        sql = ("select open_time,o,h,l,c,v from klines where interval=?"
               + (" and open_time < ?" if until_ts is not None else "")
               + " order by open_time")
        args = (interval, until_ts) if until_ts is not None else (interval,)
        rows = con.execute(sql, args).fetchall()
    finally:
        con.close()
    return [Bar(int(r[0]), float(r[1]), float(r[2]), float(r[3]),
                float(r[4]), float(r[5] or 0.0)) for r in rows]


class AggStats(NamedTuple):
    """聚合的体检数字（报告里要原样写出来，不许只贴一个 n）。"""
    base_interval: str
    base_ms: int
    per_ms: int
    n_base: int
    n_subbars_per_bucket: int
    n_buckets: int
    n_partial_dropped: int
    n_misaligned_dropped: int
    first_ts: int
    last_ts: int
    #: 最后一根的收盘时刻（= 这个周期真正覆盖到的时刻）
    last_close_ts: int

    def as_dict(self) -> Dict[str, object]:
        return dict(self._asdict())


def aggregate(base_bars: Sequence[Bar], base_ms: int,
              per_ms: int) -> Tuple[List[Bar], AggStats]:
    """把细周期 K 线合成粗周期桶（只产出已收盘的桶）。

    Args:
        base_bars: 细周期 K 线，**按 ts 升序**。
        base_ms: 细周期一根的毫秒数。
        per_ms: 目标周期一根的毫秒数（必须是 base_ms 的整数倍）。

    Returns:
        (bars, stats)。bars 是合成的粗周期 K 线（升序、只含完整桶）。

    Raises:
        ValueError: per_ms 不是 base_ms 的整数倍，或 base_bars 未按 ts 升序。
    """
    base_ms = int(base_ms)
    per_ms = int(per_ms)
    if per_ms <= 0 or base_ms <= 0:
        raise ValueError("周期必须是正整数毫秒")
    if per_ms % base_ms != 0:
        raise ValueError("per_ms(%d) 不是 base_ms(%d) 的整数倍" % (per_ms, base_ms))
    k = per_ms // base_ms
    if per_ms == base_ms:
        bars = list(base_bars)
        st = AggStats("", base_ms, per_ms, len(bars), 1, len(bars), 0, 0,
                      int(bars[0].ts) if bars else 0,
                      int(bars[-1].ts) if bars else 0,
                      int(bars[-1].ts) + per_ms if bars else 0)
        return bars, st

    # 先按桶分组（保持读入顺序 = 升序），同时检查单调性
    buckets = {}
    prev = None
    for b in base_bars:
        ts = int(b.ts)
        if ts % base_ms != 0:
            raise ValueError("细周期 K 线没有对齐到 %d 毫秒：ts=%d" % (base_ms, ts))
        if prev is not None and ts <= prev:
            raise ValueError("细周期 K 线未按 ts 升序（或重复）：%d 在 %d 之后"
                             % (ts, prev))
        prev = ts
        bt = ts - (ts % per_ms)
        buckets.setdefault(bt, []).append(b)

    out = []
    n_partial = 0
    n_misaligned = 0
    for bt in sorted(buckets):
        seg = buckets[bt]
        want = [bt + i * base_ms for i in range(k)]
        got = [int(b.ts) for b in seg]
        if len(got) != k:
            n_partial += 1          # 凑不满：尾部未完成桶（或中间缺数据）
            continue
        if got != want:
            n_misaligned += 1       # 根数够但错位：不是这个桶应有的那几根
            continue
        out.append(Bar(bt,
                       float(seg[0].o),
                       max(float(b.h) for b in seg),
                       min(float(b.l) for b in seg),
                       float(seg[-1].c),
                       sum(float(b.v or 0.0) for b in seg)))
    st = AggStats("", base_ms, per_ms, len(base_bars), k, len(out),
                  n_partial, n_misaligned,
                  int(out[0].ts) if out else 0,
                  int(out[-1].ts) if out else 0,
                  (int(out[-1].ts) + per_ms) if out else 0)
    return out, st


def resample(db_path: str, period: str, base_interval: str = "5m",
             until_ts: Optional[int] = None) -> Tuple[List[Bar], AggStats]:
    """从库里读细周期、聚合成目标周期（一步到位，供研究脚本调用）。"""
    bms = period_ms(base_interval)
    pms = period_ms(period)
    base = load_bars(db_path, base_interval, until_ts=until_ts)
    if not base:
        raise ValueError("库里没有 %s 的 K 线：%s" % (base_interval, db_path))
    bars, st = aggregate(base, bms, pms)
    st = st._replace(base_interval=base_interval)
    return bars, st


def coverage(bars: Sequence[Bar], per_ms: int) -> Dict[str, object]:
    """一个序列的覆盖体检：根数、首尾时刻、缺口数、最大的间隔。"""
    if not bars:
        return {"n": 0}
    ts = [int(b.ts) for b in bars]
    gaps = [(a, b) for a, b in zip(ts, ts[1:]) if b - a != per_ms]
    return {
        "n": len(ts),
        "first_ts": ts[0],
        "last_ts": ts[-1],
        "last_close_ts": ts[-1] + int(per_ms),
        "n_gaps": len(gaps),
        "max_gap_ms": max([b - a for a, b in gaps], default=per_ms),
    }


def verify_native(db_path: str, period: str, agg_bars: Sequence[Bar],
                  base_interval: str = "5m") -> Dict[str, object]:
    """把「合成出来的桶」与「库里原生同周期 K 线」逐根对比。

    用来回答一个必须先回答的问题：库里现成的 30m/1h/4h 与「由 5m 合成」
    是不是同一份东西？如果不是，两组数字就不能混在一张表里比。

    Returns:
        dict(n_native, n_agg, n_common, n_diff, first_diff_ts, examples)
    """
    native = load_bars(db_path, period)
    nat = {int(b.ts): b for b in native}
    aggd = {int(b.ts): b for b in agg_bars}
    common = sorted(set(nat) & set(aggd))
    diffs = []
    for ts in common:
        a, n = aggd[ts], nat[ts]
        if (abs(a.o - n.o) > 1e-9 or abs(a.h - n.h) > 1e-9
                or abs(a.l - n.l) > 1e-9 or abs(a.c - n.c) > 1e-9):
            diffs.append(ts)
    examples = [(ts,
                 tuple(round(x, 1) for x in (aggd[ts].o, aggd[ts].h,
                                             aggd[ts].l, aggd[ts].c)),
                 tuple(round(x, 1) for x in (nat[ts].o, nat[ts].h,
                                             nat[ts].l, nat[ts].c)))
                for ts in diffs[:5]]
    return {"n_native": len(nat), "n_agg": len(aggd), "n_common": len(common),
            "n_diff": len(diffs), "first_diff_ts": diffs[0] if diffs else 0,
            "only_agg": len(set(aggd) - set(nat)),
            "only_native": len(set(nat) - set(aggd)),
            "examples": examples}


__all__ = [
    "PERIOD_MS", "DEFAULT_DB", "AggStats",
    "period_ms", "period_label", "connect_ro", "available_intervals",
    "load_bars", "aggregate", "resample", "coverage", "verify_native",
]

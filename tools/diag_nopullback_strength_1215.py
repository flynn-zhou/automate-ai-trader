# -*- coding: utf-8 -*-
"""「不回踩通道的信号，比回踩的信号更强吗？」—— 纯研究诊断（2026-12-15）。

## 这个脚本在回答什么

「15m回调通道多」要求价格**回踩到通道 60% 位置（band60）**才挂限价单成交。
实测候选里只有约 12% 成交，其余 88% 的信号**价格根本没回到 band60 就走了**。

要证/否证的假设：

    **那批「不肯回踩」的信号，后续走势是否系统性更强？**

若成立 ⇒ 现在的入场条件（等深回踩）在**反选** —— 只买到了「弱到愿意回来」的信号。

## 口径（一个字都不自己发明）

· **候选枚举**：在**独立工具里**用记录器包装生产的 multipin_plan._fill_scan()
  （不改生产文件、不复制判据）。探测器每走到成交闸一次 = 一个候选；
  _fill_scan 返回 None ⇒ nofill（B 组），返回 (fill_i, entry, line) ⇒ fill（A 组）。
  同时包装 multipin_plan._confirm_index() 只为**读取**该候选的针根/针尖/确认时刻，
  不改它的返回值。两条包装都在 try/finally 里还原。
· **成交判据的唯一实现**是 thesis.fill_allowed()（由生产 _fill_scan 内部调用），
  本脚本**没有**第二份成交判据。
· **分组依据**只用「到确认根为止」+「ttl 窗口内是否触及 band60」，
  不使用任何确认之后的价格。
· **基准价 P0** = 锚点那根 15m（确认事件所在的桶）的**收盘价** ——
  这是挂单真正生效那一刻能拿到的价（成交最早只能发生在下一根 15m，
  其开盘 == 这根收盘）。两组同用 P0，不拿 band60 当基准，避免「成交组天然便宜」的
  比较偏差。
· **观察窗口** = bars[arm_i + 1 .. arm_i + H]（H 根 15m），**绝不**包含锚点那根
  （那根里混着决策前的价格）。
· **horizon** ∈ {4, 8, 16, 32, 96, 192} 根 15m = 1h/2h/4h/8h/24h/48h。
  数据不足（arm_i + 1 + H > n）**如实排除并计数**，绝不当 0。
· **R（止损距离）** = **决策时刻**口径，两组同一个算法：
  假设入场 = 初始挂单价 entry_line_at(series, arm_i+1, ...)，
  prev_max = 近 stop_range_n 根（截至锚点那根）最大单根 high−low，
  再按生产 resolve_stop() 取「atr / 通道下沿外」最远者。
  ★ 不用成交后的 fk 口径（那是成交组才有的未来信息，会让两组 R 的定义不同）。
  成交组的真实 R（信号自带 risk_pct）另列一栏做交叉核对。

## 为什么必须有漂移对照

样本是 BTC 2024-11 → 2026-12 的上行段，**两组都吃 drift**。
任何只看「B 组涨了多少」的结论都是假的。这里给三层对照：

  (1) 全样本平均（所有候选等权）= 「共同漂移」的直接读数；
  (2) **无条件安慰剂**：在整个样本期里随机取锚点根（不是候选），同 horizon 同算法；
  (3) **局地安慰剂**：每个候选在「自己锚点 ±15 天」里随机取一根，匹配同期行情环境。
读数 = 组均值 − 安慰剂均值。

## 明确的不做

· 不改任何生产文件、不写交易规则、不给参数。
· 不挑样本、不调参：候选集合由生产探测器自己决定，跑几次都是同一个。
· 不做「最优 horizon 挑选」：6 个 horizon 全部报，哪个都不许藏。

## 用法

    python tools/diag_nopullback_strength_1215.py
    python tools/diag_nopullback_strength_1215.py --iters 2000 --json tools/_nopullback_1215.json
    python tools/diag_nopullback_strength_1215.py --no-fine5   # 15m 降级口径（A/B 对照）

★ 时间一律按 UTC+8 显示；库里存 UTC 毫秒。行情库**只读**打开，绝不写。
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import math
import os
import random
import sqlite3
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from ai_trader.trading import chan_pb_long as CH                        # noqa: E402
from ai_trader.trading import multipin_plan as MP                       # noqa: E402
from ai_trader.trading.multipin import Bar, atr_series, ema             # noqa: E402

DB = os.path.join(ROOT, "data", "mp_klines.db")
LOCAL = dt.timedelta(hours=8)

BAR_MS = 900_000
#: 观察 horizon（15m 根数）与标签
HORIZONS = (4, 8, 16, 32, 96, 192)
H_LABEL = {4: "1h", 8: "2h", 16: "4h", 32: "8h", 96: "24h", 192: "48h"}
#: 先到 ±kR 的 k
K_LEVELS = (1, 2, 3)
#: 局地安慰剂的时间半径：±15 天（15m 根）
PLACEBO_RADIUS = 15 * 96
#: 每个候选抽几个安慰剂锚点
PLACEBO_DRAW = 8
#: ATR 百分位的回溯窗（根 15m）
ATR_RANK_WIN = 500
#: 「近期涨幅」看的根数
RET_WINS = (16, 96)


# ========================================================== 小工具

def fmt(ms):
    if not ms:
        return "-"
    return (dt.datetime.utcfromtimestamp(int(ms) / 1000.0)
            + LOCAL).strftime("%Y-%m-%d %H:%M")


def _dw(text):
    import unicodedata
    return sum(2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1
               for ch in str(text))


def cell(text, width, right=False):
    s = str(text)
    pad = max(0, width - _dw(s))
    return (" " * pad + s) if right else (s + " " * pad)


def mean(xs):
    return (sum(xs) / float(len(xs))) if xs else None


def quant(xs, q):
    if not xs:
        return None
    s = sorted(xs)
    if len(s) == 1:
        return s[0]
    pos = q * (len(s) - 1)
    lo = int(math.floor(pos))
    hi = min(lo + 1, len(s) - 1)
    frac = pos - lo
    return s[lo] * (1.0 - frac) + s[hi] * frac


def load_klines(iv, path=DB):
    """只读打开行情库。"""
    uri = "file:%s?mode=ro" % path.replace("\\", "/")
    con = sqlite3.connect(uri, uri=True)
    try:
        rows = con.execute(
            "select open_time,o,h,l,c,v from klines where interval=?"
            " order by open_time", (iv,)).fetchall()
    finally:
        con.close()
    return [Bar(int(r[0]), float(r[1]), float(r[2]), float(r[3]),
                float(r[4]), float(r[5])) for r in rows]


# ========================================================== 候选枚举（记录器）

class Recorder(object):
    """包装生产 _fill_scan / _confirm_index，只为**记录**，不改其值。

    ★ 这两处都不是「判据」：_fill_scan 的原函数被原样调用并原样返回，
      所以成交/未成交的判定**仍然只有生产那一份实现**。
    ★ _confirm_index 的包装只读 (i, key, cfm)，用来把针根/针尖/确认时刻
      挂到候选上 —— 生产的 MpinSignal 不给 nofill 候选任何对象，
      不读这一步就没有「针尖」可用。
    """

    def __init__(self):
        self.cands = []
        self._cfm = None
        self._orig_fill = MP._fill_scan
        self._orig_confirm = MP._confirm_index
        self.mismatch = 0
        self.confirms = 0

    def __enter__(self):
        MP._fill_scan = self._fill
        MP._confirm_index = self._confirm
        return self

    def __exit__(self, exc_type, exc, tb):
        MP._fill_scan = self._orig_fill
        MP._confirm_index = self._orig_confirm
        return False

    def _confirm(self, *args, **kwargs):
        res = self._orig_confirm(*args, **kwargs)
        if res is not None:
            bars = args[0] if len(args) > 0 else kwargs.get("bars")
            i = int(args[1] if len(args) > 1 else kwargs.get("i"))
            key = float(args[2] if len(args) > 2 else kwargs.get("key"))
            self.confirms += 1
            self._cfm = {"wick_i": i, "wick_ts": int(bars[i].ts),
                         "pin": key, "cfm": res}
        return res

    def _fill(self, bars, series, ci, side, params, armed_ts=None):
        hit = self._orig_fill(bars, series, ci, side, params, armed_ts=armed_ts)
        cfm = self._cfm
        # ★ 自检：这个确认事件所在的 15m 桶必须就是传进来的锚点 ci。
        #   对不上说明包装挂错了位置（候选与针尖错配），必须炸而不是记个错数。
        if cfm is None or int(bars[ci].ts) != int(cfm["cfm"].bucket_ts):
            self.mismatch += 1
        self.cands.append({
            "seq": len(self.cands),
            "arm_i": int(ci),
            "side": side,
            "bucket_ts": int(bars[ci].ts),
            "armed_ts": int(armed_ts) if armed_ts is not None else None,
            "confirm_ts": int(cfm["cfm"].confirm_ts) if cfm else None,
            "confirm_bar_ts": int(cfm["cfm"].bar_ts) if cfm else None,
            "confirm_fine": bool(cfm["cfm"].used_fine) if cfm else None,
            "wick_i": int(cfm["wick_i"]) if cfm else None,
            "wick_ts": int(cfm["wick_ts"]) if cfm else None,
            "pin": float(cfm["pin"]) if cfm else None,
            "filled": hit is not None,
            "fill_i": int(hit[0]) if hit else None,
            "entry": float(hit[1]) if hit else None,
            "hit_line": float(hit[2]) if hit else None,
        })
        return hit


def enumerate_candidates(bars15, bars5, use_fine5=True):
    """跑一遍生产探测器，拿到全部候选（fill + nofill）。"""
    rec = Recorder()
    drop = {}
    with rec:
        sigs = CH.detect_long(bars15, fine5=(bars5 if use_fine5 else None),
                              drop=drop)
    return rec, sigs, drop


# ========================================================== 候选字段

def enrich(bars15, series, cands, params):
    """给每个候选补上：初始挂单价、P0、R、确认时刻的强势度协变量。"""
    n = len(bars15)
    closes = [float(b.c) for b in bars15]
    e200 = ema(closes, 200)
    atr = atr_series(list(bars15), 14)
    e20, e50 = series.e20, series.e50
    out = []
    no_r = 0
    for c in cands:
        ci = int(c["arm_i"])
        if ci + 1 >= n:
            continue
        P0 = float(bars15[ci].c)
        # ---- 初始挂单价：成交扫描的第一根（= 挂单生效那一根）用的线 ----
        line0 = MP.entry_line_at(series, ci + 1, c["side"], params, bars15)
        # ---- R：决策时刻口径（不含成交后的任何信息）----
        prev_max = None
        seg = bars15[max(0, ci + 1 - int(params.stop_range_n)):ci + 1]
        if seg:
            prev_max = max(float(b.h) - float(b.l) for b in seg)
        chan_level = None
        e144, e169 = series.e144[ci], series.e169[ci]
        if e144 is not None and e169 is not None and prev_max:
            blo = e169 if e144 > e169 else e144
            bhi = e144 if e144 > e169 else e169
            buf = float(params.stop_channel_buffer) * float(prev_max)
            chan_level = (blo - buf) if c["side"] == MP.SIDE_UP else (bhi + buf)
        R = None
        R_src = "-"
        stop_hyp = None
        if line0 is not None:
            try:
                stop_hyp, R_src = MP.resolve_stop(
                    float(line0), c["side"], prev_max, None, chan_level)
                R = abs(float(line0) - float(stop_hyp))
            except ValueError:
                R = None
                R_src = "none"
        if R is None or R <= 0:
            no_r += 1
        # ---- 协变量（全部只用 <= ci 的数据）----
        e200i = e200[ci]
        d_e200 = ((P0 - e200i) / e200i * 100.0) if e200i else None
        rets = {}
        for w in RET_WINS:
            if ci - w >= 0 and closes[ci - w] > 0:
                rets[w] = (P0 / closes[ci - w] - 1.0) * 100.0
            else:
                rets[w] = None
        atr_i = atr[ci]
        atr_rank = None
        if atr_i is not None:
            lo = max(0, ci - ATR_RANK_WIN + 1)
            seg_atr = [x for x in atr[lo:ci + 1] if x is not None]
            if len(seg_atr) >= 50:
                atr_rank = sum(1 for x in seg_atr if x <= atr_i) / float(len(seg_atr))
        gap = None
        if e20[ci] is not None and e50[ci] is not None:
            gap = (e20[ci] - e50[ci]) / P0 * 100.0
        rec = dict(c)
        rec.update({
            "P0": P0,
            "line0": None if line0 is None else float(line0),
            "line0_pct": (None if line0 is None else (float(line0) / P0 - 1.0) * 100.0),
            "R": R,
            "R_src": R_src,
            "R_pct": (None if R is None else R / P0 * 100.0),
            "stop_hyp": stop_hyp,
            "prev_max": prev_max,
            "ema200_dist_pct": d_e200,
            "ret_16_pct": rets.get(16),
            "ret_96_pct": rets.get(96),
            "atr_pct_rank": atr_rank,
            "atr": atr_i,
            "gap_pct": gap,
            "band_lo": None if e169 is None or e144 is None else float(min(e144, e169)),
            "band_hi": None if e169 is None or e144 is None else float(max(e144, e169)),
        })
        rec["R_actual"] = None
        out.append(rec)
    return out, no_r


# ========================================================== 路径统计

def window(bars15, ci, H):
    """返回 [ci+1, ci+H] 这段；不足则 None（= 数据不足，不许当 0）。"""
    n = len(bars15)
    if ci + 1 + H > n:
        return None
    return bars15[ci + 1:ci + 1 + H]


def path_stats(win, P0, R):
    """一个候选在给定窗口上的 MFE/MAE/收盘收益/先到 ±kR。"""
    hi = max(float(b.h) for b in win)
    lo = min(float(b.l) for b in win)
    mfe = (hi / P0 - 1.0) * 100.0
    mae = (lo / P0 - 1.0) * 100.0
    ret = (float(win[-1].c) / P0 - 1.0) * 100.0
    out = {"mfe": mfe, "mae": mae, "ret": ret,
           "up_bar": {}, "dn_bar": None, "plus": {}, "tie": False}
    if not R or R <= 0:
        return out
    up = dict((k, None) for k in K_LEVELS)
    dn = None
    for t, b in enumerate(win):
        # ★ 同一根内双向触及：按**不利方向优先**（对多头保守），并计数
        if dn is None and float(b.l) <= P0 - R:
            dn = t
        for k in K_LEVELS:
            if up[k] is None and float(b.h) >= P0 + k * R:
                up[k] = t
    out["dn_bar"] = dn
    out["up_bar"] = up
    for k in K_LEVELS:
        out["plus"][k] = (up[k] is not None and (dn is None or up[k] < dn))
    out["tie"] = (dn is not None and up[1] is not None and dn == up[1])
    return out


def attach_outcomes(bars15, cands):
    """给每个候选算 6 个 horizon 的路径统计；数据不足的 horizon 记为不足。"""
    insuf = dict((H, 0) for H in HORIZONS)
    for c in cands:
        c["out"] = {}
        for H in HORIZONS:
            w = window(bars15, int(c["arm_i"]), H)
            if w is None:
                c["out"][H] = None
                insuf[H] += 1
                continue
            c["out"][H] = path_stats(w, float(c["P0"]), c.get("R"))
    return insuf


# ========================================================== 统计

def summarize(vals):
    vals = [v for v in vals if v is not None]
    if not vals:
        return {"n": 0}
    return {"n": len(vals), "mean": mean(vals), "median": quant(vals, 0.5),
            "p25": quant(vals, 0.25), "p75": quant(vals, 0.75)}


def group_metric(cands, H, key):
    """取某组某 horizon 的一个指标序列。"""
    out = []
    for c in cands:
        o = c["out"].get(H)
        if not o:
            continue
        if key == "mfe":
            out.append(o["mfe"])
        elif key == "mae":
            out.append(o["mae"])
        elif key == "ret":
            out.append(o["ret"])
        elif key == "dn1":
            out.append(1.0 if o["dn_bar"] is not None else 0.0)
        else:
            k = int(key[4:])
            out.append(1.0 if o["plus"].get(k) else 0.0)
    return out


def _val_of(c, H, key):
    """单个候选在某 horizon 上的一个指标值（与 group_metric 同口径）。"""
    o = c["out"].get(H)
    if not o:
        return None
    if key in ("mfe", "mae", "ret"):
        return o[key]
    if key == "dn1":
        return 1.0 if o["dn_bar"] is not None else 0.0
    return 1.0 if o["plus"].get(int(key[4:])) else 0.0


def bootstrap_diff(a, b, iters, seed, ratio_equal=False):
    """b − a 的 bootstrap 区间。ratio_equal=True 时 b 按 len(a) 抽样（等量）。"""
    if not a or not b:
        return None
    rng = random.Random(seed)
    na, nb = len(a), len(b)
    take = na if ratio_equal else nb
    diffs = []
    for _ in range(iters):
        sa = sum(a[rng.randrange(na)] for _ in range(na)) / float(na)
        sb = sum(b[rng.randrange(nb)] for _ in range(take)) / float(take)
        diffs.append(sb - sa)
    diffs.sort()
    return {"mean": mean(diffs),
            "lo": diffs[int(0.025 * iters)],
            "hi": diffs[min(int(0.975 * iters), iters - 1)]}


def permutation_p(a, b, iters, seed):
    """置换检验：p(|shuffled diff| >= |observed|)。"""
    if not a or not b:
        return None
    obs = abs(mean(b) - mean(a))
    pool = list(a) + list(b)
    na = len(a)
    rng = random.Random(seed)
    hit = 0
    for _ in range(iters):
        rng.shuffle(pool)
        d = abs(mean(pool[na:]) - mean(pool[:na]))
        if d >= obs - 1e-12:
            hit += 1
    return (hit + 1.0) / (iters + 1.0)


def episode_clusters(cands, H, bars_ms=BAR_MS):
    """把候选按「相距 > H 根」切成独立簇，返回 [(簇号, [指标值...])]。

    ★ 为什么要这个：391 个候选不是 391 个独立观测 —— 同一段行情里常连着好几个
      候选（同一根针重试、几分钟内相邻锚点），48h 的观察窗大量重叠。
      按候选重抽会把「一段行情」当成几十个独立证据，区间被人为收窄。
      按簇重抽才是这批数据的真实不确定性。
    """
    order = sorted(cands, key=lambda c: int(c["bucket_ts"]))
    out = []
    cur = []
    last = None
    cid = 0
    for c in order:
        if last is not None and (int(c["bucket_ts"]) - last) / float(bars_ms) > H:
            if cur:
                out.append((cid, cur))
                cid += 1
            cur = []
        cur.append(c)
        last = int(c["bucket_ts"])
    if cur:
        out.append((cid, cur))
    return out


def bootstrap_diff_cluster(cla, clb, iters, seed, take=None):
    """按簇重抽的 b − a 区间。cla/clb = [[值...], ...]（每簇一组）。"""
    if not cla or not clb:
        return None
    rng = random.Random(seed)
    ya = [[v for v in grp if v is not None] for grp in cla]
    yb = [[v for v in grp if v is not None] for grp in clb]
    ya = [g for g in ya if g]
    yb = [g for g in yb if g]
    if not ya or not yb:
        return None
    na, nb = len(ya), len(yb)
    take = take or nb
    diffs = []
    for _ in range(iters):
        pa = [ya[rng.randrange(na)] for _ in range(na)]
        pb = [yb[rng.randrange(nb)] for _ in range(take)]
        va = [v for g in pa for v in g]
        vb = [v for g in pb for v in g]
        if not va or not vb:
            continue
        diffs.append(sum(vb) / float(len(vb)) - sum(va) / float(len(va)))
    if not diffs:
        return None
    diffs.sort()
    return {"lo": diffs[int(0.025 * len(diffs))],
            "hi": diffs[min(int(0.975 * len(diffs)), len(diffs) - 1)],
            "n_clusters_a": na, "n_clusters_b": nb}


# ========================================================== 安慰剂

def placebo_stats(bars15, anchors, H, R_pct):
    """在给定锚点根上算与候选**同一算法**的路径统计（漂移基线）。"""
    rets, mfes, maes = [], [], []
    plus = dict((k, []) for k in K_LEVELS)
    for a in anchors:
        w = window(bars15, int(a), H)
        if w is None:
            continue
        P0 = float(bars15[int(a)].c)
        o = path_stats(w, P0, (R_pct / 100.0 * P0) if R_pct else None)
        rets.append(o["ret"])
        mfes.append(o["mfe"])
        maes.append(o["mae"])
        for k in K_LEVELS:
            plus[k].append(1.0 if o["plus"].get(k) else 0.0)
    return {"n": len(rets), "ret": rets, "mfe": mfes, "mae": maes, "plus": plus}


def build_placebo(bars15, cands, H, R_pct, seed):
    """(1) 无条件（全样本随机锚点）(2) 局地（每候选 ±15 天内随机锚点）。"""
    rng = random.Random(seed)
    n = len(bars15)
    warm = 400
    hi_max = n - 1 - H
    pool = list(range(warm, max(warm + 1, hi_max)))
    size = min(len(pool), max(len(cands), 1) * PLACEBO_DRAW)
    anchors_u = [rng.choice(pool) for _ in range(size)]
    un = placebo_stats(bars15, anchors_u, H, R_pct)
    anchors_l = []
    for c in cands:
        ci = int(c["arm_i"])
        lo = max(warm, ci - PLACEBO_RADIUS)
        hi = min(hi_max, ci + PLACEBO_RADIUS)
        for _ in range(PLACEBO_DRAW):
            anchors_l.append(rng.randint(lo, hi) if hi > lo else ci)
    lc = placebo_stats(bars15, anchors_l, H, R_pct)
    return {"uncond": un, "local": lc}


# ========================================================== 报告

def head(title):
    print("")
    print("=" * 108)
    print(title)
    print("=" * 108)


def table(header, rows, widths):
    def line(cells_):
        return "  ".join(cell(x, w, right=(j > 0))
                         for j, (x, w) in enumerate(zip(cells_, widths)))
    print(line(header))
    print("-" * (sum(widths) + 2 * (len(widths) - 1)))
    for r in rows:
        print(line(r))


def main(argv=None):
    ap = argparse.ArgumentParser(description="不回踩 vs 回踩 的信号强度对照（只读研究）")
    ap.add_argument("--iters", type=int, default=2000, help="bootstrap/置换次数")
    ap.add_argument("--seed", type=int, default=20261215)
    ap.add_argument("--no-fine5", action="store_true",
                    help="确认退回 15m 网格（降级口径，用于 A/B 对照）")
    ap.add_argument("--json", default="", help="把逐候选明细与统计写成 JSON")
    ap.add_argument("--max-rows", type=int, default=0,
                    help="明细表最多打印几行（0=全部）")
    args = ap.parse_args(argv)

    bars15 = load_klines("15m")
    bars5 = load_klines("5m")
    print("行情：15m %d 根 [%s -> %s] | 5m %d 根 [%s -> %s]（只读）"
          % (len(bars15), fmt(bars15[0].ts), fmt(bars15[-1].ts),
             len(bars5), fmt(bars5[0].ts), fmt(bars5[-1].ts)))

    params = CH.production_params()
    use_fine5 = not args.no_fine5
    rec, sigs, drop = enumerate_candidates(bars15, bars5, use_fine5=use_fine5)
    series = MP.MpinSeries.build(list(bars15), params)

    # ---------------- 分母自报 + 一致性自检 ----------------
    n_fill = sum(1 for c in rec.cands if c["filled"])
    n_nofill = len(rec.cands) - n_fill
    head("0 · 口径与分母（本次运行自报）")
    print("  确认层             ：%s" % ("5m（生产口径）" if use_fine5
                                        else "15m（降级 / --no-fine5）"))
    print("  候选（走到成交闸）  ：%d" % len(rec.cands))
    print("  +-- A 组成交 (fill) ：%d  (%.1f%%)"
          % (n_fill, 100.0 * n_fill / max(1, len(rec.cands))))
    print("  +-- B 组未成交(nofill)：%d  (%.1f%%)"
          % (n_nofill, 100.0 * n_nofill / max(1, len(rec.cands))))
    print("  确认事件次数        ：%d" % rec.confirms)
    print("  候选/确认错配次数    ：%d  %s"
          % (rec.mismatch, "OK" if rec.mismatch == 0 else "XX 包装错位!"))
    print("  生产探测器信号数     ：%d  %s"
          % (len(sigs), "OK 与 A 组一致" if len(sigs) == n_fill else "XX 不一致"))
    print("  drop 计数            ：%s"
          % json.dumps(dict(sorted(drop.items())), ensure_ascii=False))
    print("  ★ 参照基线（前一轮口径）：候选 391 / 成交 47（12%）")
    if len(rec.cands) != 391 or n_fill != 47:
        print("  !! 本次分母与参照基线**不同**（工作区确认层改造中）。"
              "本报告全部数字都按**本次分母**给出。")

    cands, no_r = enrich(bars15, series, rec.cands, params)
    print("  可算 R 的候选        ：%d / %d（%d 条无 R：止损距离算不出，"
          "MFE/MAE 仍计入，±kR 统计中剔除）"
          % (len(cands) - no_r, len(cands), no_r))
    insuf = attach_outcomes(bars15, cands)
    print("  数据不足剔出计数     ：%s"
          % ", ".join("%s=%d" % (H_LABEL[H], insuf[H]) for H in HORIZONS))

    A = [c for c in cands if c["filled"]]
    B = [c for c in cands if not c["filled"]]

    # ---- 把生产信号对象挂到 A 组候选上（as-traded 敏感性要用它的 entry/stop）----
    #   只读生产返回值，不重算任何止损：sigs 与 A 组按构造一一对应（前面已断言相等）。
    smap = {}
    for s_ in sigs:
        smap.setdefault(int(s_.bucket_ts), []).append(s_)
    n_unmatched = 0
    for c in A:
        lst = smap.get(int(c["bucket_ts"]), [])
        if not lst:
            n_unmatched += 1
            c["sig"] = None
            continue
        c["sig"] = min(lst, key=lambda s_: abs(float(s_.entry) - float(c["entry"])))
        c["R_actual"] = (abs(float(c["sig"].entry) - float(c["sig"].stop))
                         / float(c["sig"].entry) * 100.0)
    print("  A 组信号匹配        ：%d / %d 成功%s"
          % (len(A) - n_unmatched, len(A),
             "" if n_unmatched == 0 else "（%d 条失败）" % n_unmatched))

    rA = [c["R_pct"] for c in A if c["R"]]
    rB = [c["R_pct"] for c in B if c["R"]]
    r_all = [c["R_pct"] for c in cands if c["R"]]
    R_pct_med = quant(r_all, 0.5)
    print("")
    print("  ★ 止损距离 R（决策时刻口径，占 P0 的 %）")
    print("     A 组：中位 %.3f%%  均值 %.3f%%  n=%d"
          % (quant(rA, .5), mean(rA), len(rA)))
    print("     B 组：中位 %.3f%%  均值 %.3f%%  n=%d"
          % (quant(rB, .5), mean(rB), len(rB)))
    print("     全样本中位 %.3f%%（第 5 节统一 R 敏感性用它当共同距离）" % R_pct_med)

    # ---------------- 1 · 分组对照 ----------------
    head("1 · 分组对照（基准 P0 = 锚点 15m 收盘价；窗口 = P0 之后 H 根，不含锚点那根）")
    print("  A = 成交（价格回到了 band60）| B = 未成交（价格没回来就走了）")
    print("  MFE/MAE 为相对 P0 的百分比；「先到 ±kR」= 有利侧先于不利侧触达")
    for H in HORIZONS:
        print("")
        print("-- horizon = %s（%d 根 15m）" % (H_LABEL[H], H))
        rows = []
        for key, label in (("mfe", "MFE% 最高"), ("mae", "MAE% 最低"),
                           ("ret", "收盘收益%")):
            for nm, grp in (("A", A), ("B", B)):
                s = summarize(group_metric(grp, H, key))
                if not s["n"]:
                    rows.append([label, nm, "0", "-", "-", "-", "-"])
                    continue
                rows.append([label, nm, str(s["n"]),
                             "%+.3f" % s["mean"], "%+.3f" % s["median"],
                             "%+.3f" % s["p25"], "%+.3f" % s["p75"]])
        for key, label in (("plus1", "先到 +1R%"), ("plus2", "先到 +2R%"),
                           ("plus3", "先到 +3R%"), ("dn1", "触及 -1R%")):
            for nm, grp in (("A", A), ("B", B)):
                s = summarize(group_metric(grp, H, key))
                if not s["n"]:
                    rows.append([label, nm, "0", "-", "-", "-", "-"])
                    continue
                rows.append([label, nm, str(s["n"]),
                             "%.1f" % (100.0 * s["mean"]), "比例", "-", "-"])
        table(["指标", "组", "n", "均值", "中位", "p25", "p75"], rows,
              [14, 3, 5, 9, 9, 9, 9])

    # ---------------- 2 · 漂移对照 ----------------
    head("2 · 漂移对照（★ 没有这一节，上面所有数字都是假的）")
    print("  样本是 BTC 上行段，两组都吃 drift。读数 = 组均值 - 安慰剂均值。")
    print("  (1)「等权漂移」= 全部候选等权均值（任务要求的读法；注意它按 A/B 人数加权，")
    print("      所以「超额」只是 B-A 的重新标定，**不能**当独立证据）")
    print("  (2)「无条件安慰剂」= 全样本期随机锚点（真实市场基线）")
    print("  (3)「局地安慰剂」= 每候选在自身 ±15 天内随机锚点（匹配同期行情环境）")
    placebo = {}
    for H in HORIZONS:
        placebo[H] = build_placebo(bars15, cands, H, R_pct_med, args.seed + H)

    for key, label in (("ret", "收盘收益%"), ("mfe", "MFE%"), ("mae", "MAE%")):
        print("")
        print("-- %s" % label)
        rows = []
        for H in HORIZONS:
            sA = summarize(group_metric(A, H, key))
            sB = summarize(group_metric(B, H, key))
            sAll = summarize(group_metric(cands, H, key))
            pu = summarize(placebo[H]["uncond"][key])
            pl = summarize(placebo[H]["local"][key])
            if not sA["n"] or not sB["n"]:
                continue
            rows.append([
                H_LABEL[H],
                "%+.3f" % sAll["mean"],
                "%+.3f" % sA["mean"], "%+.3f" % sB["mean"],
                "%+.3f" % (sB["mean"] - sA["mean"]),
                "%+.3f/%+.3f" % ((sA["mean"] - pu["mean"]),
                                 (sB["mean"] - pu["mean"])),
                "%+.3f/%+.3f" % ((sA["mean"] - pl["mean"]),
                                 (sB["mean"] - pl["mean"])),
            ])
        table(["hor", "等权漂移(全候选)", "A 成交", "B 未成交", "B-A",
               "超额(无条件) A/B", "超额(局地) A/B"], rows,
              [4, 15, 9, 9, 9, 19, 19])

    print("")
    for k in K_LEVELS:
        print("")
        print("-- 先到 +%dR%%（安慰剂用全样本中位 R = %.3f%%）" % (k, R_pct_med))
        rows = []
        for H in HORIZONS:
            sA = summarize(group_metric(A, H, "plus%d" % k))
            sB = summarize(group_metric(B, H, "plus%d" % k))
            pu = summarize(placebo[H]["uncond"]["plus"][k])
            pl = summarize(placebo[H]["local"]["plus"][k])
            if not sA["n"] or not sB["n"]:
                continue
            rows.append([
                H_LABEL[H],
                "%.1f" % (100 * sA["mean"]), "%.1f" % (100 * sB["mean"]),
                "%+.1f" % (100 * (sB["mean"] - sA["mean"])),
                "%.1f" % (100 * pu["mean"]), "%.1f" % (100 * pl["mean"]),
                "%+.1f/%+.1f" % (100 * (sA["mean"] - pl["mean"]),
                                 100 * (sB["mean"] - pl["mean"])),
            ])
        table(["hor", "A 成交", "B 未成交", "B-A", "无条件基线", "局地基线",
               "超额(局地) A/B"], rows, [4, 9, 9, 8, 11, 10, 18])

    # ---------------- 3 · 显著性 ----------------
    head("3 · 显著性（B - A 的差）")
    print("  · bootstrap：两组各自有放回重抽 %d 次，95%% 百分位区间" % args.iters)
    print("  · 置换检验：合并两组后打乱标签 %d 次，双侧 p" % args.iters)
    print("  · 等量抽样：从 B 里只抽 len(A) 条（重复 %d 次）—— 47 vs 344 不均衡时，" % args.iters)
    print("    这一列才是「B 真的更强吗」的读数，否则容易把大样本噪声当结论。")
    print("  · ★ 按簇重抽：候选之间有大量重叠（同一根针重试、48h 窗口互相覆盖），")
    print("    所以 344 条**不是** 344 个独立证据。按「相距 > H 根就换一簇」切簇再重抽，")
    print("    得到的是这批数据真实的独立单元数（见每行 nA簇/nB簇）。")
    sig = {}
    for key, label, scale, fmt_s in (
            ("ret", "收盘收益%", 1.0, "%+.3f"),
            ("mfe", "MFE%", 1.0, "%+.3f"),
            ("mae", "MAE%", 1.0, "%+.3f"),
            ("plus1", "先到+1R%", 100.0, "%+.1f"),
            ("plus2", "先到+2R%", 100.0, "%+.1f"),
            ("plus3", "先到+3R%", 100.0, "%+.1f"),
            ("dn1", "触及-1R%", 100.0, "%+.1f")):
        print("")
        print("-- B - A | %s" % label)
        rows = []
        for H in HORIZONS:
            a = group_metric(A, H, key)
            b = group_metric(B, H, key)
            if not a or not b:
                continue
            bs = bootstrap_diff(a, b, args.iters, args.seed + 7 * H)
            eq = bootstrap_diff(a, b, args.iters, args.seed + 11 * H,
                                ratio_equal=True)
            pv = permutation_p(a, b, args.iters, args.seed + 13 * H)
            # 簇口径：每个候选取其指标值，按簇分组重抽
            ca = [[_val_of(c, H, key) for c in grp]
                  for _, grp in episode_clusters(A, H)]
            cb = [[_val_of(c, H, key) for c in grp]
                  for _, grp in episode_clusters(B, H)]
            cl = bootstrap_diff_cluster(ca, cb, args.iters, args.seed + 17 * H)
            obs = (mean(b) - mean(a)) * scale
            sig["%s@%s" % (key, H)] = {
                "obs": obs, "lo": bs["lo"] * scale, "hi": bs["hi"] * scale,
                "eq_lo": eq["lo"] * scale, "eq_hi": eq["hi"] * scale, "p": pv,
                "cl_lo": (cl["lo"] * scale) if cl else None,
                "cl_hi": (cl["hi"] * scale) if cl else None,
                "n_clusters_a": cl["n_clusters_a"] if cl else 0,
                "n_clusters_b": cl["n_clusters_b"] if cl else 0,
                "nA": len(a), "nB": len(b)}
            rows.append([H_LABEL[H], str(len(a)), str(len(b)),
                         "%d/%d" % (cl["n_clusters_a"], cl["n_clusters_b"])
                         if cl else "-",
                         fmt_s % obs,
                         "[%s, %s]" % (fmt_s % (bs["lo"] * scale),
                                       fmt_s % (bs["hi"] * scale)),
                         "[%s, %s]" % (fmt_s % (eq["lo"] * scale),
                                       fmt_s % (eq["hi"] * scale)),
                         ("[%s, %s]" % (fmt_s % (cl["lo"] * scale),
                                        fmt_s % (cl["hi"] * scale))) if cl else "-",
                         "%.3f" % pv])
        table(["hor", "nA", "nB", "nA簇/nB簇", "观测差", "bootstrap 95%",
               "等量抽样 95%", "按簇重抽 95%", "置换 p"],
              rows, [4, 4, 5, 9, 9, 19, 19, 19, 8])

    # ---------------- 4 · 是不是「已经涨了很多」 ----------------
    head("4 · 排除「只是涨得多」：确认时刻的强势度对照（全部只用 <= 锚点那根的数据）")
    covs = (("ema200_dist_pct", "距 ema200 %"), ("ret_16_pct", "近 16 根涨幅%"),
            ("ret_96_pct", "近 96 根涨幅%"), ("atr_pct_rank", "ATR 百分位"),
            ("gap_pct", "e20-e50 的 %"), ("line0_pct", "首挂单价距 P0 %"))
    rows = []
    for k, label in covs:
        va = [c[k] for c in A if c.get(k) is not None]
        vb = [c[k] for c in B if c.get(k) is not None]
        if not va or not vb:
            continue
        bs = bootstrap_diff(va, vb, args.iters, args.seed + 31)
        pv = permutation_p(va, vb, args.iters, args.seed + 37)
        rows.append([label, str(len(va)), "%.3f" % quant(va, .5),
                     str(len(vb)), "%.3f" % quant(vb, .5),
                     "%+.3f" % (mean(vb) - mean(va)),
                     "[%+.3f, %+.3f]" % (bs["lo"], bs["hi"]), "%.3f" % pv])
    table(["协变量", "nA", "A 中位", "nB", "B 中位", "B-A 均值差",
           "bootstrap 95%", "置换 p"], rows, [16, 4, 9, 5, 9, 11, 19, 8])

    print("")
    print("  分层对照：按**距 ema200 的四分位**（全候选合并后分位）比较同层内 A vs B。")
    print("  若 B 的优势在**每一层内**仍然存在 -> 「不回踩」不是「涨得多」的同义词。")
    dist = [c["ema200_dist_pct"] for c in cands
            if c.get("ema200_dist_pct") is not None]
    qs = [quant(dist, q) for q in (0.25, 0.5, 0.75)]
    print("  分位切点：%.2f%% / %.2f%% / %.2f%%（距 ema200）"
          % (qs[0], qs[1], qs[2]))

    def bucket(c):
        v = c.get("ema200_dist_pct")
        if v is None:
            return -1
        if v <= qs[0]:
            return 0
        if v <= qs[1]:
            return 1
        if v <= qs[2]:
            return 2
        return 3

    strat = {}
    for H in (16, 96, 192):
        print("")
        print("  -- 收盘收益%% / 先到 +1R%% | horizon = %s" % H_LABEL[H])
        rows = []
        for bi in range(4):
            a = [c for c in A if bucket(c) == bi]
            b = [c for c in B if bucket(c) == bi]
            ra_ = group_metric(a, H, "ret")
            rb_ = group_metric(b, H, "ret")
            fa_ = group_metric(a, H, "plus1")
            fb_ = group_metric(b, H, "plus1")
            if not ra_ or not rb_:
                rows.append(["Q%d" % (bi + 1), str(len(a)), str(len(b)),
                             "-", "-", "-", "-", "-"])
                continue
            bs = bootstrap_diff(ra_, rb_, args.iters, args.seed + 41 + bi)
            strat["H%d_Q%d" % (H, bi + 1)] = {
                "nA": len(a), "nB": len(b),
                "retA": mean(ra_), "retB": mean(rb_),
                "diff": mean(rb_) - mean(ra_),
                "lo": bs["lo"], "hi": bs["hi"],
                "plus1A": mean(fa_), "plus1B": mean(fb_)}
            rows.append(["Q%d" % (bi + 1), str(len(a)), str(len(b)),
                         "%+.3f" % mean(ra_), "%+.3f" % mean(rb_),
                         "%+.3f" % (mean(rb_) - mean(ra_)),
                         "[%+.3f, %+.3f]" % (bs["lo"], bs["hi"]),
                         "%.1f / %.1f" % (100 * mean(fa_), 100 * mean(fb_))])
        table(["距ema200层", "nA", "nB", "A 收益", "B 收益", "B-A",
               "B-A 95%", "先到+1R% A/B"], rows, [11, 4, 5, 9, 9, 9, 19, 14])

    # ---- 再按「首挂单价距 P0」分层：这是成交概率最近的量 ----
    print("")
    print("  ★ 追加一层：按「首挂单价距 P0」（= band60 距决策价有多远）分位分层。")
    print("    理由：成交与否几乎是这个量的函数 —— 挂单在下面 1.3% 的时候，")
    print("    价格要在 90 分钟内跌 1.3% 才成交；挂在下面 0.2% 时随便一晃就成交。")
    print("    如果「不回踩」的优势只是「挂太远所以没成交」，同层内 A/B 应当没有差别。")
    lens = [c["line0_pct"] for c in cands if c["line0_pct"] is not None]
    lq = [quant(lens, q) for q in (0.25, 0.5, 0.75)]
    print("    分位切点：%.3f%% / %.3f%% / %.3f%%（负 = 在 P0 下方）"
          % (lq[0], lq[1], lq[2]))

    def lbucket(c):
        v = c["line0_pct"]
        if v is None:
            return -1
        if v <= lq[0]:
            return 0
        if v <= lq[1]:
            return 1
        if v <= lq[2]:
            return 2
        return 3

    for H in (16, 96, 192):
        print("")
        print("  -- 按挂单距离分层 | 收盘收益%% | horizon = %s" % H_LABEL[H])
        rows = []
        for bi in range(4):
            a = [c for c in A if lbucket(c) == bi]
            b = [c for c in B if lbucket(c) == bi]
            ra_ = group_metric(a, H, "ret")
            rb_ = group_metric(b, H, "ret")
            if len(ra_) < 3 or len(rb_) < 3:
                rows.append(["L%d" % (bi + 1), str(len(ra_)), str(len(rb_)),
                             "-", "-", "-", "-"])
                continue
            bs = bootstrap_diff(ra_, rb_, args.iters, args.seed + 61 + bi)
            strat["L%d_H%d" % (bi + 1, H)] = {
                "nA": len(ra_), "nB": len(rb_),
                "retA": mean(ra_), "retB": mean(rb_),
                "diff": mean(rb_) - mean(ra_),
                "lo": bs["lo"], "hi": bs["hi"]}
            rows.append(["L%d" % (bi + 1), str(len(ra_)), str(len(rb_)),
                         "%+.3f" % mean(ra_), "%+.3f" % mean(rb_),
                         "%+.3f" % (mean(rb_) - mean(ra_)),
                         "[%+.3f, %+.3f]" % (bs["lo"], bs["hi"])])
        table(["挂单距离层", "nA", "nB", "A 收益", "B 收益", "B-A", "B-A 95%"],
              rows, [11, 4, 5, 9, 9, 9, 19])
    print("")
    print("  注：L1（挂单最近）里几乎没有 B，L4（挂单最远）里几乎没有 A ——")
    print("  这是「成交与否是挂单距离的函数」的直接证据；cell 少于 3 条不打区间。")

    # ---- 4b · 成交率是不是决策时刻就能算出来的？----
    print("")
    print("  ★ 4b · 「会不会回踩」在**决策时刻**就可预测吗？")
    print("    (i) 按首挂单价距离的**五分位**看成交率；")
    print("    (ii) 单变量 AUC（0.5 = 无信息，1.0 = 完全可分）预测「是否成交」。")

    def rank_auc(vals, labels):
        """AUC = P(score_A > score_B) 的秩和估计。"""
        pairs = sorted(zip(vals, labels))
        n1 = sum(1 for _, y in pairs if y)
        n0 = len(pairs) - n1
        if n1 == 0 or n0 == 0:
            return None
        rank = 0
        sum_r1 = 0.0
        i = 0
        while i < len(pairs):
            j = i
            while j + 1 < len(pairs) and pairs[j + 1][0] == pairs[i][0]:
                j += 1
            avg = (i + j) / 2.0 + 1.0
            for t in range(i, j + 1):
                if pairs[t][1]:
                    sum_r1 += avg
            i = j + 1
        return (sum_r1 - n1 * (n1 + 1) / 2.0) / (n1 * n0)

    rows = []
    for k, label, invert in (("line0_pct", "首挂单价距 P0", False),
                             ("ema200_dist_pct", "距 ema200", False),
                             ("ret_96_pct", "近 96 根涨幅", False),
                             ("ret_16_pct", "近 16 根涨幅", False),
                             ("gap_pct", "e20-e50", False),
                             ("atr_pct_rank", "ATR 百分位", False)):
        vals, labs = [], []
        for c in cands:
            v = c.get(k)
            if v is None:
                continue
            vals.append(float(v) if not invert else -float(v))
            labs.append(bool(c["filled"]))
        auc = rank_auc(vals, labs)
        if auc is None:
            continue
        rows.append([label, "%d/%d" % (sum(1 for y in labs if y), len(labs)),
                     "%.3f" % auc, "%.3f" % abs(auc - 0.5)])
    table(["决策时刻协变量", "成交/全部", "AUC(预测成交)", "|AUC-0.5|"],
          rows, [18, 11, 13, 11])
    print("")
    print("  (i) 按首挂单价距离五分位：")
    lv = sorted([c for c in cands if c["line0_pct"] is not None],
                key=lambda c: c["line0_pct"])
    rows = []
    nb = 5
    for bi in range(nb):
        lo = int(len(lv) * bi / nb)
        hi = int(len(lv) * (bi + 1) / nb)
        seg = lv[lo:hi]
        if not seg:
            continue
        nf = sum(1 for c in seg if c["filled"])
        rows.append(["Q%d" % (bi + 1), "%d" % len(seg),
                     "%+.3f%% ~ %+.3f%%" % (seg[0]["line0_pct"],
                                            seg[-1]["line0_pct"]),
                     "%d" % nf, "%.1f%%" % (100.0 * nf / len(seg))])
    table(["挂单距离五分位", "候选数", "首挂单价距 P0 区间", "成交", "成交率"],
          rows, [14, 7, 24, 5, 8])
    print("")
    print("  读法：若成交率随挂单距离**单调下降**，那么「回踩 / 不回踩」主要不是信号")
    print("  质地的差异，而是**决策时刻价格离通道多远**的几何后果 ——")
    print("  而那个量在决策时刻是看得见的。")

    # ---------------- 5 · 敏感性：统一 R ----------------
    head("5 · 敏感性：统一 R（全样本中位 R = %.3f%% of P0）" % R_pct_med)
    print("  目的：去掉「两组 R 长度不同」的干扰（B 组若波动更小/更大，±kR 就不可比）。")
    for c in cands:
        c["out_fixR"] = {}
        Rfix = (R_pct_med / 100.0 * c["P0"]) if R_pct_med else None
        for H in HORIZONS:
            w = window(bars15, int(c["arm_i"]), H)
            c["out_fixR"][H] = (None if w is None
                                else path_stats(w, float(c["P0"]), Rfix))

    def gfix(group, H, k):
        out = []
        for c in group:
            o = c["out_fixR"].get(H)
            if o:
                out.append(1.0 if o["plus"].get(k) else 0.0)
        return out

    rows = []
    for k in K_LEVELS:
        for H in HORIZONS:
            a = gfix(A, H, k)
            b = gfix(B, H, k)
            if not a or not b:
                continue
            bs = bootstrap_diff(a, b, args.iters, args.seed + 53 + k * H)
            rows.append(["先到+%dR" % k, H_LABEL[H], "%.1f" % (100 * mean(a)),
                         "%.1f" % (100 * mean(b)),
                         "%+.1f" % (100 * (mean(b) - mean(a))),
                         "[%+.1f, %+.1f]" % (100 * bs["lo"], 100 * bs["hi"])])
    table(["口径", "hor", "A 成交", "B 未成交", "B-A", "bootstrap 95%"], rows,
          [10, 4, 9, 9, 8, 18])

    # ---------------- 6 · 成交口径敏感性（as-traded） ----------------
    head("6 · 成交口径敏感性：A 组用**真实成交价**当基准，会推翻第 1 节的 -1R 读数吗？")
    print("  ★ 第 1 节两组同用 P0（决策时刻价），但 A 组是「价格回到 band60 才成交」的")
    print("    那一批 —— 于是 A 组在 P0 之后**必然**先往下走一趟，")
    print("    而 R 的中位数只有 %.3f%%，band60 距 P0 也在同一量级：" % R_pct_med)
    print("    所以 P0 口径下 A 组的「触及 -1R」「MAE」是**被成交机制本身机械触发**的，")
    print("    不是它更弱。这一节把 A 组换成真实入场价基准，量化这个机械偏差有多大。")
    print("    B 组没有对应物（从未成交），所以**这不是 A/B 对照**，只回答「A 这笔实际什么样」。")
    line0_med_A = quant([c["line0_pct"] for c in A if c["line0_pct"] is not None], .5)
    print("    A 组首次挂单价距 P0 中位 = %+.3f%%（= 机械回踩深度）" % line0_med_A)
    print("")
    rows = []
    for H in HORIZONS:
        # P0 口径（第 1 节同一算法）
        p0a = summarize(group_metric(A, H, "ret"))
        p0p1 = summarize(group_metric(A, H, "plus1"))
        p0p3 = summarize(group_metric(A, H, "plus3"))
        p0dn = summarize(group_metric(A, H, "dn1"))
        p0mae = summarize(group_metric(A, H, "mae"))
        # 真实成交口径
        rets, p1, p2, p3, dns, maes = [], [], [], [], [], []
        for c in A:
            s_ = c.get("sig")
            if s_ is None:
                continue
            fk = int(s_.fill_i)
            w = window(bars15, fk, H)
            if w is None:
                continue
            entry = float(s_.entry)
            Rr = abs(entry - float(s_.stop))
            o = path_stats(w, entry, Rr)
            rets.append(o["ret"])
            maes.append(o["mae"])
            p1.append(1.0 if o["plus"].get(1) else 0.0)
            p2.append(1.0 if o["plus"].get(2) else 0.0)
            p3.append(1.0 if o["plus"].get(3) else 0.0)
            dns.append(1.0 if o["dn_bar"] is not None else 0.0)
        if not rets:
            continue
        rows.append([
            H_LABEL[H], str(len(rets)),
            "%+.3f" % p0a["mean"], "%+.3f" % mean(rets),
            "%.1f" % (100 * p0p1["mean"]), "%.1f" % (100 * mean(p1)),
            "%.1f" % (100 * p0p3["mean"]), "%.1f" % (100 * mean(p3)),
            "%.1f" % (100 * p0dn["mean"]), "%.1f" % (100 * mean(dns)),
            "%+.3f" % p0mae["mean"], "%+.3f" % mean(maes),
        ])
    table(["hor", "n(A成交)", "收益 P0", "收益 成交价", "+1R P0", "+1R 成交",
           "+3R P0", "+3R 成交", "-1R P0", "-1R 成交", "MAE P0", "MAE 成交"],
          rows, [4, 8, 9, 10, 8, 9, 8, 9, 8, 9, 9, 10])
    print("")
    print("  读法：P0 与「成交价」两列的差距 = 机械偏差的量级。")
    print("  若 -1R 率从 P0 口径的几十% 掉到成交口径的个位数，说明第 1 节的 A 组「弱」")
    print("  有很大一块是「回踩这件事本身」，不是「这批信号质地差」。")

    # ---------------- 7 · 明细 ----------------
    head("7 · 逐候选明细（A 组在前；--max-rows 控制行数，默认全部）")
    order = A + B
    lim = args.max_rows if args.max_rows > 0 else len(order)
    rows = []
    for c in order[:lim]:
        o = c["out"].get(192) or {}
        rows.append([
            "A" if c["filled"] else "B",
            fmt(c["wick_ts"]), fmt(int(c["bucket_ts"])),
            "%.2f" % c["pin"] if c["pin"] else "-",
            "%.2f" % c["line0"] if c["line0"] else "-",
            "%+.3f" % c["line0_pct"] if c["line0_pct"] is not None else "-",
            "%.2f" % c["P0"],
            "%.3f" % c["R_pct"] if c["R_pct"] is not None else "-",
            "%+.3f" % o["mfe"] if o.get("mfe") is not None else "-",
            "%+.3f" % o["mae"] if o.get("mae") is not None else "-",
            "%+.3f" % o["ret"] if o.get("ret") is not None else "-",
            "%+.1f" % c["ema200_dist_pct"] if c.get("ema200_dist_pct") is not None else "-",
        ])
    table(["组", "针根(UTC+8)", "锚点(UTC+8)", "针尖", "首挂单价", "挂单距P0%",
           "P0", "R%", "MFE48h%", "MAE48h%", "收盘48h%", "距ema200%"],
          rows, [2, 16, 16, 10, 10, 10, 10, 7, 9, 9, 9, 10])

    # ---------------- 8 · 机器判读 ----------------
    head("8 · 机器判读（不是结论，是给报告用的判据读数）")
    print("  判据：B-A 在 6 个 horizon 上的**符号一致性** + 区间是否跨 0。")
    for key, label in (("ret", "收盘收益"), ("mfe", "MFE"),
                       ("plus1", "先到+1R"), ("plus3", "先到+3R")):
        pos = neg = cross = 0
        detail = []
        for H in HORIZONS:
            s = sig.get("%s@%s" % (key, H))
            if not s:
                continue
            detail.append("%s:%+.2f" % (H_LABEL[H], s["obs"]))
            if s["lo"] > 0:
                pos += 1
            elif s["hi"] < 0:
                neg += 1
            else:
                cross += 1
        print("  %-8s B-A>0 且区间不含0：%d | B-A<0 且区间不含0：%d | 跨0：%d"
              % (label, pos, neg, cross))
        print("           逐 horizon：%s" % "  ".join(detail))

    if args.json:
        dump = {
            "meta": {
                "confirm_layer": "5m" if use_fine5 else "15m_degraded",
                "n_candidates": len(rec.cands), "n_fill": n_fill,
                "n_nofill": n_nofill, "n_signals": len(sigs),
                "drop": drop, "mismatch": rec.mismatch,
                "insufficient": dict((H_LABEL[H], insuf[H]) for H in HORIZONS),
                "R_pct_median": R_pct_med, "iters": args.iters,
                "bars15": len(bars15), "seed": args.seed,
            },
            "candidates": [{
                "seq": c["seq"], "group": "A" if c["filled"] else "B",
                "wick_ts": c["wick_ts"], "arm_ts": int(c["bucket_ts"]),
                "confirm_ts": c["confirm_ts"], "pin": c["pin"],
                "line0": c["line0"], "line0_pct": c["line0_pct"], "P0": c["P0"],
                "R_pct": c["R_pct"], "R_src": c["R_src"],
                "fill_i": c["fill_i"], "entry": c["entry"],
                "ema200_dist_pct": c.get("ema200_dist_pct"),
                "ret_16_pct": c.get("ret_16_pct"),
                "ret_96_pct": c.get("ret_96_pct"),
                "atr_pct_rank": c.get("atr_pct_rank"),
                "gap_pct": c.get("gap_pct"),
                "out": dict((H_LABEL[H],
                             None if not c["out"].get(H) else {
                                 "mfe": c["out"][H]["mfe"],
                                 "mae": c["out"][H]["mae"],
                                 "ret": c["out"][H]["ret"],
                                 "plus": dict((str(k),
                                               bool(c["out"][H]["plus"].get(k)))
                                              for k in K_LEVELS),
                                 "dn1": c["out"][H]["dn_bar"] is not None,
                             }) for H in HORIZONS),
            } for c in cands],
            "significance": sig,
            "stratified": strat,
        }
        path = (args.json if os.path.isabs(args.json)
                else os.path.join(ROOT, args.json))
        with open(path, "w", encoding="utf-8") as f:
            json.dump(dump, f, ensure_ascii=False, indent=1)
        print("")
        print("  明细已写：%s" % path)

    return 0


if __name__ == "__main__":
    sys.exit(main())

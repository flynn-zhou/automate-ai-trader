# -*- coding: utf-8 -*-
"""毛边际分桶诊断：这台机器有没有任何**正期望的子集**？

★ 为什么必须做这件事（而不是直接把手续费降下来）：
  回测（210.6 天 / 715 笔）算出 毛期望 −0.014R、手续费 0.235R、净 −0.249R。
  手续费是唯一亏损来源 —— 但这个「唯一」只说明**当前全量样本**毛≈0。
  它不能回答「是不是所有子集都≈0」。若某个子集毛期望显著为正，
  正确动作是**只做那个子集**（降频 + 提纯），而不是把费率优化做到极致。
  反之，若没有任何子集为正，降费只是减慢亏钱速度 —— 那就该改信号。

★★ 两条纪律（少一条结论就不可信）：

   1. **毛/费/净分开**。毛期望回答「有没有方向信息」，手续费回答
      「付不付得起」。把两者混成一个净值，会把「没信息」和「有信息但
      付不起费」说成同一件事，而它们的处置完全相反。
   2. **选参与留出切时间**。分桶本身就是在同一个样本上挑最好的桶 ——
      桶越多，挑出来的「正」越必然是假的。所以前 70% 时间只选参、
      后 30% 只验证一次。**全样本最优桶不作为结论**，只作为待验证假设。

★ 分桶维度（每一个都对应一个可执行的动作）：
     kind_base      → 停用某个形态
     direction      → 只做一个方向
     r_pct 分位     → 只做宽止损的
     stop_from      → 只做结构位定价的（vs 波动率定价）
     struct_ratio   → 结构位相对波动率有多远（结构位越远，R 越大）
     vol_compress   → 5m 波动 / 1h 振幅（压缩/扩张）
     rr             → R:R 高低
     hour           → 时段
     rp 分位        → 单根振幅相对仓位（过大=追高）

用法（服务器上跑，本地缺 market_range.db）：
    python tools/diag_edge_buckets.py
    python tools/diag_edge_buckets.py --holdout 0.3
    python tools/diag_edge_buckets.py --json /tmp/edge.json
"""

from __future__ import annotations

import argparse
import collections
import dataclasses
import json
import math
import os
import sys
from typing import Any, Dict, List, Optional, Sequence, Tuple

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "tools"))

# ★ 复用回测脚本的读数据/重定价/结算 —— 三条「不自己实现」的纪律同样适用。
import bt_struct_ab as A                    # noqa: E402
from ai_trader.trading import pending_plan as P   # noqa: E402


# ------------------------------------------------------------------ 统计

def mean_se(xs: Sequence[float]) -> Tuple[float, float]:
    """均值与标准误。n<2 时 se 返回 inf（不许当成「很确定」）。"""
    n = len(xs)
    if n == 0:
        return 0.0, float("inf")
    m = sum(xs) / n
    if n < 2:
        return m, float("inf")
    var = sum((x - m) ** 2 for x in xs) / (n - 1)
    return m, math.sqrt(var / n)


def tstat(xs: Sequence[float]) -> float:
    """t 值。

    ★ 三种情形必须区分，混起来会让结论反过来：
        n < 2      → 0.0（样本不足，什么都不能说）
        se == 0    → ±inf（**完全确定**，不是「没证据」）
        se == inf  → 0.0
      早期版本把 se<=0 一律当 0，于是「50 笔全都是 +1.0R」这种
      铁证会被判成「毫无显著性」—— 把确定当成了不确定。
    """
    m, se = mean_se(xs)
    if len(xs) < 2:
        return 0.0
    if se == 0.0:
        if m > 0:
            return float("inf")
        if m < 0:
            return float("-inf")
        return 0.0
    if se == float("inf"):
        return 0.0
    return m / se


def q(xs: Sequence[float], p: float) -> float:
    if not xs:
        return 0.0
    s = sorted(xs)
    k = (len(s) - 1) * p
    lo, hi = int(math.floor(k)), int(math.ceil(k))
    return s[lo] if lo == hi else s[lo] * (hi - k) + s[hi] * (k - lo)


# ------------------------------------------------------------------ 特征

BASE_KINDS = ("三引线假突破", "逆向倒V反包突破", "中继EMA多次拒绝上引线突破")


def base_kind(kind: str) -> str:
    """把「上涨三引线假突破限价单」归到「三引线假突破」。"""
    for b in BASE_KINDS:
        if b in kind:
            return b
    return kind or "?"


def direction_of(kind: str, fallback: str) -> str:
    """★ 方向从 kind 的前两个字取，而不是从 plan.direction。

    原因：镜像计划的 kind 已经带了「上涨/下跌」，而 plan.direction 是
    引擎语义（UP/DOWN）。两者本该一致，但若不一致，那是真 bug —— 用 kind
    前缀可以把它暴露成「两个方向桶都不对劲」，而不是静默归并。
    """
    if kind.startswith("上涨"):
        return "up"
    if kind.startswith("下跌"):
        return "down"
    return str(fallback or "?").lower()


def features(plan, px: Dict[str, Any]) -> Dict[str, Any]:
    """一条已结算交易的可用分桶特征。全部来自**决策时刻**已知的量。"""
    ev = dict(getattr(plan, "evidence", None) or {})
    pp = dict(ev.get("price_plan") or {})
    vol5 = float(pp.get("vol5_median") or 0.0)
    s_stop = pp.get("struct_stop_dist")
    s_stop = float(s_stop) if s_stop is not None else None
    h1 = float(ev.get("h1_amp") or 0.0)
    r_pct = float(px["r_pct"])
    # 结构位相对「k_stop×波动率」的倍数：>1 表示结构位赢了这条口径
    denom = 3.0 * vol5
    ratio = (s_stop / denom) if (s_stop is not None and denom > 0) else None
    # ★ 字段名是 `bar_ts`（决策那根 K 线的开盘时间），不是 `decision_ts`。
    #   第一版我写了 decision_ts —— 那个属性不存在，`getattr(..., 0)` 于是
    #   全部取到 0，时间切分退化成「按插入顺序切」。而插入顺序**不等于**
    #   时间顺序，留出段也就不是留出段（本项目栽过的「拿不承载该信息的
    #   字段判事」）。现在取不到 bar_ts 直接抛，不许静默退化成 0。
    ts = getattr(plan, "bar_ts", None)
    if ts is None:
        raise AttributeError("计划上没有 bar_ts，无法做时间切分")
    ts = int(ts)
    return {
        "kind_base": base_kind(str(getattr(plan, "kind", "") or "?")),
        "dir": direction_of(str(getattr(plan, "kind", "") or ""),
                            getattr(plan, "direction", "?")),
        "r_pct": r_pct,
        "rr": float(px["rr"]),
        "stop_from": str(px.get("src") or "?"),
        "struct_ratio": ratio,
        "vol_compress": (vol5 / h1) if h1 > 0 else None,
        "hour": ((ts + 8 * 3600_000) // 3600_000) % 24,   # 北京时间整点
        "ts": ts,
    }


# ------------------------------------------------------------------ 分桶

def bucket_of(f: Dict[str, Any], dim: str) -> Optional[str]:
    """把一个特征折成桶名。返回 None 表示该笔不参与这一维。"""
    if dim == "kind_base":
        return f["kind_base"]
    if dim == "dir":
        return f["dir"]
    if dim == "kind_dir":
        return "%s|%s" % (f["kind_base"], f["dir"])
    if dim == "stop_from":
        return f["stop_from"]
    if dim == "r_pct":
        v = f["r_pct"]
        if v < 0.20:
            return "R%<0.20(极窄)"
        if v < 0.30:
            return "0.20≤R%<0.30"
        if v < 0.45:
            return "0.30≤R%<0.45"
        if v < 0.70:
            return "0.45≤R%<0.70"
        return "R%≥0.70(宽)"
    if dim == "rr":
        v = f["rr"]
        if v < 1.5:
            return "RR<1.5"
        if v < 2.0:
            return "1.5≤RR<2"
        if v < 2.5:
            return "2≤RR<2.5"
        return "RR≥2.5"
    if dim == "struct_ratio":
        v = f["struct_ratio"]
        if v is None:
            return "无结构位(纯波动)"
        if v < 0.8:
            return "结构位更近(<0.8)"
        if v <= 1.25:
            return "相当(0.8~1.25)"
        if v < 2.0:
            return "结构位更远(1.25~2)"
        return "结构位很远(≥2)"
    if dim == "vol_compress":
        v = f["vol_compress"]
        if v is None:
            return "无1h振幅"
        if v < 0.08:
            return "极压缩(<0.08)"
        if v < 0.15:
            return "压缩(0.08~0.15)"
        if v < 0.25:
            return "正常(0.15~0.25)"
        return "扩张(≥0.25)"
    if dim == "hour":
        h = f["hour"]
        if h < 8:
            return "00-08 北京"
        if h < 16:
            return "08-16 北京"
        if h < 21:
            return "16-21 北京"
        return "21-24 北京"
    return None


DIMS = ("kind_base", "dir", "kind_dir", "stop_from", "r_pct", "rr",
        "struct_ratio", "vol_compress", "hour")


def table(rows: Sequence[Dict[str, Any]], dim: str,
          min_n: int = 20) -> List[Dict[str, Any]]:
    """按一维分桶，给出 毛/费/净 与显著性。

    ★ n < min_n 的桶照列出来（带 ⚠ 标记）但**不参与选参** ——
      藏起来会让人误以为没有这一格，列出来又容易当真，所以标出来。
    """
    groups: Dict[str, List[Dict[str, Any]]] = collections.defaultdict(list)
    for r in rows:
        b = bucket_of(r["f"], dim)
        if b is None:
            continue
        groups[b].append(r)
    out = []
    for k in sorted(groups, key=lambda x: -len(groups[x])):
        g = groups[k]
        gross = [x["gross_r"] for x in g]
        fee = [x["fee_r"] for x in g]
        net = [x["net_r"] for x in g]
        gm, gse = mean_se(gross)
        out.append({
            "dim": dim, "bucket": k, "n": len(g),
            "gross": round(gm, 4), "gross_se": round(gse, 4)
            if gse != float("inf") else None,
            "t": round(tstat(gross), 2),
            "fee": round(sum(fee) / len(fee), 4),
            "net": round(sum(net) / len(net), 4),
            "gross_total": round(sum(gross), 2),
            "enough": len(g) >= min_n,
        })
    return out


# ------------------------------------------------------------------ 选参/留出

def split_by_time(rows: Sequence[Dict[str, Any]],
                  holdout: float = 0.3) -> Tuple[List, List]:
    """按决策时间切分。★ 必须按时间切，不能随机切 ——

    随机切会让同一段行情里的相邻交易同时出现在两段里（它们高度相关），
    留出段就变成了「选参段的复制品」，验证失去意义。
    """
    s = sorted(rows, key=lambda r: r["f"]["ts"])
    if not s:
        return [], []
    cut = int(len(s) * (1.0 - float(holdout)))
    cut = max(1, min(len(s) - 1, cut)) if len(s) > 1 else len(s)
    return s[:cut], s[cut:]


def select_candidates(train: Sequence[Dict[str, Any]],
                      min_n: int = 25, min_t: float = 1.5
                      ) -> List[Dict[str, Any]]:
    """在选参段上挑「毛期望为正且够稳」的桶。

    ★ 判据用**毛期望**不用净期望：这里问的是「有没有方向信息」。
      净期望混合了费率，会把「有信息但付不起费」误判成「没信息」。
    ★ min_t=1.5 不是 1.96：选参段本来就该宽一点（宁可多验几个），
      真正的把关在留出段。但低于 1.5 的连提都不提。
    """
    picked: List[Dict[str, Any]] = []
    for dim in DIMS:
        for row in table(train, dim, min_n=min_n):
            if not row["enough"]:
                continue
            if row["gross"] <= 0:
                continue
            if row["t"] < min_t:
                continue
            picked.append(row)
    picked.sort(key=lambda r: (r["gross"], r["n"]))
    return picked


def verify(rows: Sequence[Dict[str, Any]], cand: Dict[str, Any],
           min_n: int = 15) -> Dict[str, Any]:
    """在留出段上验证一个候选桶。只验一次，不许回头改判据。"""
    g = [r for r in rows
         if bucket_of(r["f"], cand["dim"]) == cand["bucket"]]
    if not g:
        return {"n": 0, "verdict": "留出段无样本"}
    gross = [x["gross_r"] for x in g]
    net = [x["net_r"] for x in g]
    fee = [x["fee_r"] for x in g]
    gm, gse = mean_se(gross)
    lo = gm - 1.96 * gse if gse != float("inf") else None
    hi = gm + 1.96 * gse if gse != float("inf") else None
    if len(g) < min_n:
        verdict = "样本不足（n=%d<%d）" % (len(g), min_n)
    elif lo is not None and lo > 0:
        verdict = "✅ 留出期毛 CI 下界 > 0"
    elif hi is not None and hi < 0:
        verdict = "❌ 留出期毛 CI 上界 < 0（显著为负）"
    else:
        verdict = "⚠ 留出期 CI 跨 0（无法确认）"
    return {"n": len(g), "gross": round(gm, 4),
            "gross_ci": [round(lo, 4), round(hi, 4)]
            if lo is not None else None,
            "t": round(tstat(gross), 2),
            "fee": round(sum(fee) / len(fee), 4),
            "net": round(sum(net) / len(net), 4),
            "verdict": verdict}


# ------------------------------------------------------------------ 主流程

def collect(args) -> List[Dict[str, Any]]:
    """跑一遍生产探针 + 生产结算，拿到逐笔 毛/费/净 与特征。"""
    bars5, bars15, hours, book, wins, ctx = A.build_data(args)
    ts15 = [int(b.ts) for b in bars15]
    params = A._B.structural_prod_params()
    plans, _ = P.detect_all(ctx, params, require_window=True,
                            include_mirror=True)
    seen = set()
    uniq = []
    for p in plans:
        key = (str(getattr(p, "kind", "")),
               int(getattr(p, "decision_ts", 0) or 0),
               round(float(p.order_price), 2), str(p.direction))
        if key in seen:
            continue
        seen.add(key)
        uniq.append(p)
    rows: List[Dict[str, Any]] = []
    for pl in uniq:
        px = A.repricing(pl, params)
        if px is None:
            continue
        pl2 = A.with_prices(pl, px)
        if pl2 is None:
            continue
        try:
            gross, fee, why = A.ZD.settle_production(pl2, bars15, bars5,
                                                     book, params, ts15)
        except Exception:
            continue
        if gross is None:
            continue
        rows.append({"gross_r": float(gross), "fee_r": float(fee),
                     "net_r": float(gross) - float(fee),
                     "why": why or "?", "f": features(pl, px)})
    return rows


def report(rows: Sequence[Dict[str, Any]], holdout: float,
           min_n: int) -> List[str]:
    A_ = []
    W = A_.append
    W("=" * 84)
    W("毛边际分桶诊断：有没有正期望的子集？")
    W("=" * 84)
    allg = [r["gross_r"] for r in rows]
    allf = [r["fee_r"] for r in rows]
    alln = [r["net_r"] for r in rows]
    gm, gse = mean_se(allg)
    W("全样本 n=%d  毛 %+.4fR（se %.4f, t %+.2f）  费 %.4fR  净 %+.4fR"
      % (len(rows), gm, gse, tstat(allg), sum(allf) / len(allf),
         sum(alln) / len(alln)))
    W("全样本毛 CI95 = [%+.4f, %+.4f]"
      % (gm - 1.96 * gse, gm + 1.96 * gse))
    W("")
    train, test = split_by_time(rows, holdout)
    W("按时间切分：选参 n=%d（%s ~ %s）｜留出 n=%d（%s ~ %s）"
      % (len(train),
         _d(train[0]["f"]["ts"]) if train else "-",
         _d(train[-1]["f"]["ts"]) if train else "-",
         len(test),
         _d(test[0]["f"]["ts"]) if test else "-",
         _d(test[-1]["f"]["ts"]) if test else "-"))
    W("")
    W("── 选参段：每一维的分桶（★ 这是**同一个样本**上挑出来的，不可当结论）")
    for dim in DIMS:
        W("")
        W("  [%s]" % dim)
        for row in table(train, dim, min_n=min_n):
            flag = "" if row["enough"] else "  ⚠n<%d 不参与选参" % min_n
            W("    %-24s n=%-4d 毛 %+.4f (t %+.2f)  费 %.4f  净 %+.4f%s"
              % (row["bucket"], row["n"], row["gross"], row["t"],
                 row["fee"], row["net"], flag))
    W("")
    W("── 候选（选参段 毛>0 且 t≥1.5 且 n≥%d）→ 留出段只验一次" % min_n)
    cands = select_candidates(train, min_n=min_n)
    if not cands:
        W("  （无候选：选参段没有任何桶满足「毛为正 + t≥1.5 + n≥%d」）" % min_n)
    for c in cands:
        v = verify(test, c, min_n=max(10, min_n // 2))
        W("  %s=%s" % (c["dim"], c["bucket"]))
        W("    选参 n=%d 毛 %+.4f (t %+.2f)" % (c["n"], c["gross"], c["t"]))
        W("    留出 n=%d 毛 %s CI %s 费 %.4f 净 %+.4f → %s"
          % (v["n"], ("%+.4f" % v["gross"]) if v["n"] else "-",
             v.get("gross_ci"), v.get("fee") or 0, v.get("net") or 0,
             v["verdict"]))
    W("")
    W("── 留出段整体（与选参段对照漂移）")
    if test:
        tg, tse = mean_se([r["gross_r"] for r in test])
        W("  留出 n=%d 毛 %+.4f (se %.4f) 费 %.4f 净 %+.4f"
          % (len(test), tg, tse,
             sum(r["fee_r"] for r in test) / len(test),
             sum(r["net_r"] for r in test) / len(test)))
    W("")
    W("_" * 84)
    W("怎么读这张表：")
    W("  · **毛期望**回答「有没有方向信息」；手续费 0.2~0.3R 是另一件事。")
    W("  · 选参段里一定会有几个桶是正的（挑得多必然挑得到），")
    W("    只有**留出段 CI 下界 > 0** 才算证据。")
    W("  · n<20 的桶全是噪声，一个都不许据此改生产。")
    W("=" * 84)
    return A_


def _d(ms: int) -> str:
    import datetime
    return datetime.datetime.utcfromtimestamp(ms / 1000.0).strftime(
        "%m-%d %H:%M")


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="毛边际分桶诊断")
    ap.add_argument("--db", default=os.path.join(ROOT, "data/kbar.db"))
    ap.add_argument("--range-db",
                    default=os.path.join(ROOT, "data/market_range.db"))
    ap.add_argument("--days", type=int, default=0)
    ap.add_argument("--holdout", type=float, default=0.3)
    ap.add_argument("--min-n", type=int, default=25)
    ap.add_argument("--json", default="")
    args = ap.parse_args(argv)

    print("[diag] 跑生产探针 + 生产结算…")
    rows = collect(args)
    print("[diag] 结算 %d 笔" % len(rows))
    if not rows:
        print("[diag] 没有样本")
        return 2
    for line in report(rows, args.holdout, args.min_n):
        print(line)
    if args.json:
        payload = {
            "n": len(rows),
            "dims": {d: table(rows, d, min_n=args.min_n) for d in DIMS},
            "candidates": select_candidates(rows, min_n=args.min_n),
        }
        with open(args.json, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
        print("[diag] 已写 %s" % args.json)
    return 0


if __name__ == "__main__":
    sys.exit(main())

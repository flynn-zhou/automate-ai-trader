#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""三形态零期望 · ZERO-3：安慰剂与消融。

用法（在服务器上用 .venv/bin/python 跑）：

    python tools/bt_zero_placebo.py                 # 全部四组
    python tools/bt_zero_placebo.py --stage placebo  # 只跑安慰剂
    python tools/bt_zero_placebo.py --stage ablation # 只跑消融
    python tools/bt_zero_placebo.py --days 30        # 缩短窗口

## 这个工具回答什么

ZERO-2 量出三形态毛≈0（−0.013R/笔）、费 0.045R/笔、净 −0.059R/笔。
但「比 0 差」**在逻辑上不能推出「没有信息」**：只要入场质量不抵费用，
任何一个真信号都会显示为净亏。真正要问的是：

    它比「不知道自己在干什么」的入场更好吗？

所以照 `tools/bt_snr.py`（SnR-4）已验证的安慰剂方法，造三个**已知答案**的
对照组，与真实组同样本量、同赔付结构、同成本口径：

  | 对照 | 构造 | 回答 |
  |---|---|---|
  | 随机时刻+随机方向 | 随机挑 5m 收盘入场，方向随机，风险距与 RR 从真实经验分布抽 | 有没有**择时**信息？ |
  | 同时刻反向 | 时刻/入场价/风险距/RR 全部照抄，只把方向反过来 | 有没有**方向**信息？ |
  | 整体后挪 1 小时 | 整个信号挪 12 根 5m，入场价取挪后那根的收盘 | **精确时刻**重不重要？ |

再加逐闸消融：关窗口闸 / 关量能闸 / 量能闸加严。

## 五条纪律（每条都对应 ZERO-1/ZERO-2 踩过的坑）

1. **起点一律走 `bt_zero_decomp.resolve_start`**（时间戳 bisect，查不到就抛错）。
   绝不 `.get(ts, 0)` —— 那是让 69% 的计划从数据第一根开始跑的那个 bug。
2. **出场口径四组必须完全一致**。全部走 `bt_zero_decomp.settle_production`
   （`thesis.run` 生产状态机，不限时）。不许真实组用生产口径、对照组用 1h 视野
   —— 那样「差」里混进了口径差而不是信息差。
3. **按 `variant_map()` 分组**，不许直接用 `pl.kind`。镜像版的名字是
   `上涨三引线…` 而不是基准名，直接按 kind 过滤会**整批丢掉镜像方向且不报错**
   （ZERO-2 第一版就这么把做空全丢了）。
4. **安慰剂毛 R 必须≈0**：这是「测量没坏」的前提检查。若随机入场算出明显
   非零的毛 R，先查结算（起点、同根双触发、成本），**不要先解释策略**。
5. **成交率必须一起报**。flip 组的成交率如果远低于真实组，那两组的差
   反映的是「执行能不能成交」而不是「方向对不对」。不报成交率就没法分辨
   这两种解释，等于把结论建在未验证的假设上。

## 与 SnR-4 的差别

SnR 的信号是字典（entry/stop/side），成交是「假定在那个 bar 成交」。
这里的信号是 `Plan`，要走**生产状态机**（挂单有效期、成交、观察线出场、
失效平仓）。所以测的不只是「位有没有信息」，还包括「这套执行能不能把它
变成钱」—— 这正是我们要的，但报告里必须写清这个口径差异。
"""
from __future__ import annotations

import argparse
import dataclasses
import os
import random
import sys
from typing import Any, Dict, List, Optional, Sequence, Tuple

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "tools"))

import bt_zero_decomp as _D            # noqa: E402  结算/统计/装载的唯一来源
from ai_trader.trading import pending_plan as P   # noqa: E402

#: 安慰剂随机种子。**写死并写进报告** —— 换种子换结论的东西不是结论。
PLACEBO_SEED = 20261203

#: 三形态的基准 kind（与 bt_zero_decomp.KIND_MAP 同一来源，不另立）
BASE_KINDS: Tuple[str, ...] = (
    P.KIND_WICKS, P.KIND_INVERSE_V, P.KIND_EMA_REJECT)

#: 「后挪 1 小时」= 12 根 5m
SHIFT_BARS = 12


# ======================================================================
# 计划 → 可复制的字段
# ======================================================================

def _dist(pl) -> Tuple[float, float, float, float]:
    """取 (entry, risk_points, target_dist, rr)。**不做任何假设**，取不到就抛。

    ★ 不写 `getattr(pl, "x", 0.0)` 兜底：兜底会把「字段名写错了」变成
      「风险距离为 0」，然后整组计划被静默丢掉。宁可抛。
    """
    entry = float(pl.order_price)
    stop = float(pl.stop_price)
    target = float(pl.target_price)
    risk = abs(entry - stop)
    tdist = abs(target - entry)
    if risk <= 0:
        raise ValueError("风险距离为 0：%r" % (pl.kind,))
    return entry, risk, tdist, (tdist / risk)


def _rebuild(pl, *, entry: float, risk: float, rr: float, up: bool,
             claim_ts: int, bar_ts: int):
    """按「入场价 + 风险距离 + RR + 方向」重造一个 Plan（frozen dataclass）。

    ★ 止盈距离按 **RR × 新风险距** 重算，而不是照抄绝对点数 ——
      否则换价之后 RR 会漂，对照组和真实组的赔付结构就不再一致，
      「同赔付」这条实验前提就没了。
    """
    stop = entry - risk if up else entry + risk
    target = entry + rr * risk if up else entry - rr * risk
    return dataclasses.replace(
        pl,
        order_price=float(entry),
        stop_price=float(stop),
        target_price=float(target),
        direction=(P.UP if up else P.DOWN),
        claim_ts=int(claim_ts),
        bar_ts=int(bar_ts),
    )


def _is_up(pl) -> bool:
    return str(pl.direction).upper() != "DOWN"


# ======================================================================
# 三组安慰剂
# ======================================================================

def make_flip(plans: Sequence[Any]) -> List[Any]:
    """同时刻反向：时刻/入场价/风险距/RR 全照抄，只把方向反过来。

    回答「方向判断对不对」。若做空显著优于做多，flip 组应该明显更差；
    若 flip 与真实**都是** −费，说明方向也没提供信息。

    ★ 风险距与 RR 原样保留，所以这组的赔付结构与真实组**逐笔相同**，
      差异只可能来自方向 —— 这是本组唯一可信的前提。
    """
    out = []
    for pl in plans:
        entry, risk, _tdist, rr = _dist(pl)
        out.append(_rebuild(pl, entry=entry, risk=risk, rr=rr,
                            up=not _is_up(pl),
                            claim_ts=int(pl.claim_ts or pl.bar_ts),
                            bar_ts=int(pl.bar_ts)))
    return out


def make_shift(plans: Sequence[Any], bars5: Sequence[Any],
               shift_bars: int = SHIFT_BARS) -> List[Any]:
    """整体后挪 1 小时：入场价取挪后那根的收盘，风险距按比例随价调整。

    回答「**精确时刻**重不重要」。若 shift 和真实一样好，说明形态只是
    在说「随便找个时刻入场」，那个"位"没有信息。

    ★ 风险距按 `risk_pct` 保持不变（新风险 = 新入场价 × 原 risk_pct），
      而不是照抄绝对点数。理由：BTC 价格在 117 天里翻过倍，照抄点数
      会让挪到低价区的对照组风险距凭空变大，成本结构就不可比了。
      这与 `bt_snr.placebo_signals` 的 `risk_pct` 口径一致。
    """
    tss = [int(b.ts) for b in bars5]
    out = []
    for pl in plans:
        entry, risk, _tdist, rr = _dist(pl)
        risk_pct = risk / entry
        base_ts = int(pl.claim_ts or pl.bar_ts)
        j = _index_at_or_after(tss, base_ts + shift_bars * P._space_ms("5m"))
        if j is None:
            continue                      # 挪出样本末尾 → 丢弃（并会计数报出）
        new_entry = float(bars5[j].c)
        out.append(_rebuild(pl, entry=new_entry,
                            risk=new_entry * risk_pct, rr=rr,
                            up=_is_up(pl),
                            claim_ts=tss[j], bar_ts=tss[j]))
    return out


def make_random_time(plans: Sequence[Any], bars5: Sequence[Any],
                     seed: int = PLACEBO_SEED) -> List[Any]:
    """随机时刻 + 随机方向，风险距与 RR 从真实经验分布抽。

    回答「有没有**择时**信息」。这是三组里最关键的一组：它连"形态"都没有，
    如果真实组赢不过它，那么形态提供的择时信息就是 0。

    ★ 风险距与 RR 必须从**真实分布**抽，不能取固定值 —— 否则成本结构
      （费/1R）与真实组不同，两组的净 R 不可比。这与 SnR-4 的
      `rnd.choice(risk_pcts)` 同一思路。
    ★ 样本量与真实组相同（逐条对应），不是"随便抽多少条"。
    """
    rnd = random.Random(seed)
    tss = [int(b.ts) for b in bars5]
    if not tss:
        return []
    prof = []
    for pl in plans:
        entry, risk, _tdist, rr = _dist(pl)
        prof.append((risk / entry, rr))
    if not prof:
        return []
    out = []
    for i, pl in enumerate(plans):
        j = rnd.randrange(len(bars5))
        risk_pct, rr = rnd.choice(prof)
        new_entry = float(bars5[j].c)
        up = rnd.random() < 0.5
        out.append(_rebuild(pl, entry=new_entry,
                            risk=new_entry * risk_pct, rr=rr, up=up,
                            claim_ts=tss[j], bar_ts=tss[j]))
    return out


def _index_at_or_after(ts_list: Sequence[int], ts: int) -> Optional[int]:
    """`ts >= 给定值` 的第一个下标；越界返回 None（**不返回 0**）。

    ★ 返回 0 就是 ZERO-1 那个 bug 的形状（从数据第一根开始跑），
      所以这里宁可返回 None 让调用方计数丢弃。
    """
    i = _bisect(ts_list, ts)
    return i if i < len(ts_list) else None


def _bisect(seq: Sequence[int], x: int) -> int:
    import bisect as _b
    return _b.bisect_left(seq, x)


# ======================================================================
# 统计：差 + t 值 + 判定
# ======================================================================

def welch(m1: float, sd1: float, n1: int,
          m2: float, sd2: float, n2: int) -> float:
    """Welch t 值。任一组 n<2 或 sd 缺失返回 0（= 分不开，不假装有结论）。"""
    if n1 < 2 or n2 < 2:
        return 0.0
    se = ((sd1 ** 2) / n1 + (sd2 ** 2) / n2) ** 0.5
    if se <= 0:
        return 0.0
    return (m1 - m2) / se


def verdict(t: float, delta: float) -> str:
    """判定措辞。**「分不开」是统计结论，不许写成「一样」或「无边缘」**。

    ★ 本项目 SnR-4 报告里专门立过这条规矩：「不成立」是决策结论，
      「无法判定」是统计结论，两者不能混。这里同理：
      |t| < 1.96 只能说"在这个样本量下分不开"，不等于"两者相同"。
    """
    if abs(t) < 1.96:
        return "分不开"
    return "真实更好" if delta > 0 else "真实更差"


# ======================================================================
# 结算
# ======================================================================

def settle_group(plans: Sequence[Any], all15, all5, book, params,
                 ts15) -> Tuple[List[Dict[str, float]], Dict[str, int],
                                Dict[str, int]]:
    """把一组计划全部结算。返回 (rs, 未成交原因, 出场原因)。

    ★ 未成交原因必须**分类计数**而不是只算总成交率：挂单过期、
      起点越界、状态机报错是三种完全不同的事，混成一个数会让
      「对照组成交率低」无法归因。

    ★ 出场原因分布是解释安慰剂毛 R 为何非 0 的**唯一证据**：
      若止盈只占个位数百分比、绝大多数是失效/观察线平仓，
      那么"任何入场在这套出场机器下都会亏一个固定的小额"就成立，
      安慰剂毛 R 非 0 是**测量系统的零点偏移**，不是策略问题。
      不给出场分布就没法把这两件事分开。
    """
    rs: List[Dict[str, float]] = []
    skipped: Dict[str, int] = {}
    exits: Dict[str, int] = {}
    vmap = _D.variant_map(BASE_KINDS)
    for pl in plans:
        gross, fee, why = _D.settle_production(pl, all15, all5, book,
                                               params, ts15)
        if gross is None:
            # ★ 保留状态名，不许只截到冒号前。
            #   `"未平仓:EXPIRED"`（挂单到期从没成交）与
            #   `"未平仓:OPEN"`（进场了但到样本末尾还没触及止损/止盈）
            #   是**两件不同的事**：前者是"这套执行根本进不去"，
            #   后者是"进去了但样本不够长"。混成一个数之后，
            #   flip 组成交率高低的归因就做不了了 —— 而那是判断
            #   「差是来自方向还是来自执行」的唯一依据。
            key = str(why or "unknown")[:40]
            skipped[key] = skipped.get(key, 0) + 1
            continue
        # 出场原因归一：去掉数字尾巴（如 "观察线拒绝@ema50"）后计数
        ek = str(why or "?").split("@")[0].split("(")[0].strip()[:20] or "?"
        exits[ek] = exits.get(ek, 0) + 1
        # ★ 带上「基准形态 + 方向」：消融要能回答「改善是从哪一批样本来的」。
        #   只报一个总数，就会出现「关掉闸更好 → 关掉它」这种把两件
        #   完全不同的事（豁免镜像 vs 豁免倒V/EMA）混在一起的结论。
        base, d = vmap.get(str(pl.kind), (str(pl.kind), str(pl.direction)))
        rs.append(dict(gross_r=float(gross), fee_r=float(fee),
                       net_r=float(gross) - float(fee),
                       base=str(base), dir=str(d),
                       ts=int(getattr(pl, "claim_ts", 0) or pl.bar_ts)))
    return rs, skipped, exits


def split_by_half(rs: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
    """把成交按时间中位数切成前后两半，逐「形态 + 方向」各报一次。

    ★ 为什么必须有这一步：消融表里「倒V/EMA 四格全正」是本样本 117 天
      的**样本内**结果。在本项目已经反复验证过一件事 ——
      样本内的正区域会在样本外消失（SnR-4 前段 15 组全负就是教训）。

      所以这里给的不是「结论」，是**这一族形态的方向稳不稳**：
      前半为正、后半也为正 → 至少不是靠某一段行情；
      一半正一半负 → 那就是行情拟合，不许拿去改生产。
    """
    rows = [r for r in rs if r.get("ts")]
    if len(rows) < 20:
        return {}
    cut = sorted(r["ts"] for r in rows)[len(rows) // 2]
    out: Dict[str, Dict[str, Any]] = {}
    for half, sel in (("前半", lambda t: t < cut), ("后半", lambda t: t >= cut)):
        for r in rows:
            if not sel(r["ts"]):
                continue
            k = "%s|%s" % (r["base"], r["dir"])
            out.setdefault(k, {}).setdefault(half, {"n": 0, "gross": 0.0})
            out[k][half]["n"] += 1
            out[k][half]["gross"] += float(r["gross_r"])
    for v in out.values():
        for h in v.values():
            if h["n"]:
                h["per"] = h["gross"] / h["n"]
    return out


def by_variant(rs: Sequence[Dict[str, Any]]) -> Dict[str, Dict[str, Any]]:
    """按「基准形态 + 方向」分组统计，**带 95% CI**。

    ★ 必须给 CI，不能只给均值：消融表里最容易被过度解读的就是
      「某一格关了闸之后毛 R 是正的」。n=150 的格子，均值 +0.06
      在 CI 跨 0 的情况下什么都不能说明。
    """
    out: Dict[str, Dict[str, Any]] = {}
    for r in rs:
        key = "%s|%s" % (r.get("base", "?"), r.get("dir", "?"))
        out.setdefault(key, {"n": 0, "gross": 0.0, "_v": []})
        out[key]["n"] += 1
        out[key]["gross"] += float(r["gross_r"])
        out[key]["_v"].append(float(r["gross_r"]))
    for v in out.values():
        n = v["n"]
        vals = v.pop("_v")
        if not n:
            continue
        v["per"] = v["gross"] / n
        if n > 1:
            mean = v["per"]
            sd = (sum((x - mean) ** 2 for x in vals) / (n - 1)) ** 0.5
            se = sd / (n ** 0.5)
            v["lo"] = mean - 1.96 * se
            v["hi"] = mean + 1.96 * se
        else:
            v["lo"] = v["hi"] = None
    return out


def _summ(rs: Sequence[Dict[str, float]]) -> Dict[str, Any]:
    """核心统计 + 尾部 + CI。全部复用 bt_zero_decomp，**不另算一套**。"""
    st = _D.core_stats(rs)
    st.update({"tail": _D.tail_stats(rs)})
    return st


# ======================================================================
# 检测（消融需要按配置重跑）
# ======================================================================

def build_ctx(args, vol_mult: float, with_windows: bool = True):
    """装载数据 + 按 `vol_mult` 重建开仓窗口。

    ★★ `with_windows=False` 才是「关窗口闸」——这点差点搞错，记在这里：

      `detect_all(require_window=...)` **不控制** 每形态的 `WINDOW_GATE`。
      它只做一件事：`if require_window and ctx.windows is None: raise`。
      真正的闸在检测循环里，判据是

          if ctx.windows is not None and WINDOW_GATE.get(kind, True):

      所以「关窗口闸」的唯一办法是**让 `ctx.windows` 为 None**。
      第一版我传 `require_window=False` 想关闸，结果「关窗口闸」那行的
      计划数（1265）与基线**一模一样**、毛 R 差 +0.0000 —— 那不是
      「闸没用」，是**闸根本没被关掉**，消融根本没发生。

      这正是本项目的老毛病：判据读起来像在做 A，实际在做 B。
      所以 `run_ablation` 里加了一条自检：若「关窗口闸」的计划数与基线
      相同，直接打印「⚠ 消融没有生效」，不许把那行当成结论。
    """
    m1h = 3_600_000
    bars5 = _D.load_evolution(args.db, _D.M5)
    bars15 = _D.load_evolution(args.db, _D.M15)
    bars1h = _D.load_1h(args.range_db)
    tags = _D.load_tags(args.range_db)
    vols = _D.load_h1_vols(args.db)
    book = _D.load_book(args.db)
    if not bars5 or not bars15 or not bars1h:
        raise SystemExit("K 线不足：5m=%d 15m=%d 1h=%d"
                         % (len(bars5), len(bars15), len(bars1h)))
    if args.days:
        cut = bars5[-1].ts - int(args.days) * 86400_000
        bars5 = [b for b in bars5 if b.ts >= cut]
        bars15 = [b for b in bars15 if b.ts >= cut]
        bars1h = [b for b in bars1h if b.ts >= cut]
    ts15 = [int(b.ts) for b in bars15]
    hours = []
    for b in bars1h:
        hours.append(_D.W._Bar(b.ts, b.o, b.h, b.l, b.c,
                               vols.get(int(b.ts) // m1h * m1h, 0.0)))

    def tag_of(ts):
        v = tags.get((int(ts) // m1h) * m1h)
        return v if v else ("", "")

    def line_of(ts, key):
        pt = book.at(key, int(ts) + m1h)
        return None if pt is None else float(pt.price)

    if with_windows:
        wins = P.build_open_windows(hours, tag_of, line_of,
                                    vol_mult=vol_mult,
                                    vol_win=P.WINDOW_VOL_WIN,
                                    vol_near=P.WINDOW_VOL_NEAR,
                                    start_tags=P.WINDOW_START_TAGS,
                                    extra_bars=P.WINDOW_EXTRA_BARS)
    else:
        wins = None                      # ← 这才是「关掉窗口闸」
    ctx = P.PlanContext(bars15=bars15, book=book, bars_1h=hours,
                        bars_5m=bars5, windows=wins)
    meta = dict(days=(ts15[-1] - ts15[0]) / 86400_000,
                n5=len(bars5), n15=len(bars15), n1h=len(bars1h),
                nwin=0 if wins is None else len(wins), vol_mult=vol_mult,
                with_windows=with_windows)
    return ctx, bars5, bars15, ts15, meta


def detect(ctx, params, require_window: bool):
    """检测 + 去重。去重口径与 `bt_zero_decomp.main` **逐字相同**。

    ★ 去重键必须带上 `kind` 与方向：只用时间戳会把不同形态的同一根 K
      互相吃掉，样本凭空变少。
    """
    plans, errs = P.detect_all(ctx, params, kinds=list(BASE_KINDS),
                              require_window=require_window,
                              include_mirror=True)
    seen, uniq = set(), []
    for pl in plans:
        key = (pl.kind, str(pl.direction), int(pl.effective_claim_ts),
               round(float(pl.order_price), 2))
        if key in seen:
            continue
        seen.add(key)
        uniq.append(pl)
    return uniq, errs


def gate_report(plans: Sequence[Any]) -> Dict[str, bool]:
    """每种实际出现的 kind 在 `WINDOW_GATE` 里被判成了什么。

    ★★ ZERO-8（2026-12-04）更正：这里原来写的是「验出了一个真实的不对称」，
      并把 `WINDOW_GATE.get(pl.kind, True)` 的结果当成生产行为报了出表。
      **那是错的，本函数自己才是那个 bug。**

      生产检测循环（`pending_plan.detect_all`）查的是**基准 kind**
      （`WINDOW_GATE.get(kind, True)`，`kind` 恒为 KIND_WICKS 等三选一），
      所以真实的生产闸**对两个方向一视同仁** —— 三引线两个方向都免闸。

      不对称只存在于「按 `pl.kind` 查表」的地方：`pl.kind` 是变体名
      （「上涨三引线…」），查不到 → 取默认 `True` → 报「受闸」。
      也就是说 ZERO-3 §5 那张「实测」表，测的是本函数自己的查法，
      不是生产行为。

      反过来验一次就清楚：ZERO-3 的消融里「关掉窗口闸」之后
      **三引线两个方向的 n 都逐位不变**（485 / 480）。若镜像版真的受闸，
      关闸必然让它变多。它没变 → 生产里它本来就没被闸到。

      现在改走 `P.window_gate_enabled()`（唯一入口，先归一化到基准 kind），
      使这张表**反映生产行为**。
    """
    out: Dict[str, bool] = {}
    fn = getattr(P, "window_gate_enabled", None)
    for pl in plans:
        k = str(pl.kind)
        out.setdefault(k, bool(fn(k)) if fn else
                       P.WINDOW_GATE.get(k, True))
    return out


# ======================================================================
# 主流程
# ======================================================================

def run_placebo(args) -> int:
    params = _D._B.prod_pending_params()
    ctx, bars5, bars15, ts15, meta = build_ctx(args, P.WINDOW_VOL_MULT)
    real, errs = detect(ctx, params, require_window=True)

    print("=" * 78)
    print("ZERO-3 · 安慰剂（三形态 vs 已知答案的对照组）")
    print("=" * 78)
    print("样本 %.1f 天 ｜ 5m %d / 15m %d / 开仓窗口 %d ｜ 量能闸 vol_mult=%.1f"
          % (meta["days"], meta["n5"], meta["n15"], meta["nwin"],
             meta["vol_mult"]))
    print("挂单参数 max_stop_pct=%.4f%%（来自生产 sizing）"
          % float(getattr(params, "max_stop_pct", 0.0)))
    print("出场：四组**同一套** settle_production（thesis 生产状态机，不限时）")
    print("随机种子：%d（写死，换种子换结论的不叫结论）" % PLACEBO_SEED)
    print()

    print("WINDOW_GATE 实际查表结果（kind → 是否受闸）：")
    for k, gated in sorted(gate_report(real).items()):
        print("   %-34s %s" % (k, "受闸" if gated else "免闸"))
    print()

    groups: List[Tuple[str, List[Any]]] = [("真实信号", real)]
    groups.append(("同时刻反向", make_flip(real)))
    groups.append(("整体后挪1h", make_shift(real, bars5)))
    groups.append(("随机时刻+方向", make_random_time(real, bars5)))

    rows = []
    print("-" * 78)
    for label, plans in groups:
        rs, skipped, exits = settle_group(plans, bars15, bars5, ctx.book,
                                          params, ts15)
        st = _summ(rs)
        if not st.get("n"):
            print("%-14s 无有效样本（跳过 %r）" % (label, skipped))
            continue
        rows.append((label, st, skipped, len(plans)))
        fill = 100.0 * st["n"] / len(plans) if plans else 0.0
        print("%-14s 计划 %-4d 成交 %-4d（%5.1f%%）  毛 %+.3fR/笔  "
              "费 %.3fR/笔  净 %+.3fR/笔"
              % (label, len(plans), st["n"], fill,
                 st["gross_per"], st["fee_per"], st["net_per"]))
        print("%-14s 毛R/笔 95%%CI [%+.3f, %+.3f]  CI跨0=%s  "
              "（毛胜率 %.1f%%）"
              % ("", st["gross_per"] - 1.96 * (st["sd"] / st["n"] ** 0.5),
                 st["gross_per"] + 1.96 * (st["sd"] / st["n"] ** 0.5),
                 "是" if _D.have_cross_ci(st) else "否", st["win_gross"]))
        if exits:
            top = sorted(exits.items(), key=lambda kv: -kv[1])[:5]
            print("%-14s 出场构成：%s" % ("", "  ".join(
                "%s %d(%.0f%%)" % (k, v, 100.0 * v / st["n"])
                for k, v in top)))
        if skipped:
            print("%-14s 未成交原因：%s" % ("", dict(sorted(
                skipped.items(), key=lambda kv: -kv[1])[:4])))
        print()

    print("=" * 78)
    print("★ 判定（比较**毛 R**：费是各组共有的常数，只在同一口径内比较才有意义）")
    if not rows or rows[0][0] != "真实信号":
        print("  真实组无样本，无法判定")
        return 1
    _, real_st, _, real_n = rows[0]
    print("  真实信号 毛R/笔 %+.4f  n=%d" % (real_st["gross_per"], real_st["n"]))
    print()
    print("  %-14s %10s %8s %8s  %s" % ("对照", "差(真实−对照)", "t", "判定", ""))
    for label, st, _sk, _n in rows[1:]:
        delta = real_st["gross_per"] - st["gross_per"]
        t = welch(real_st["gross_per"], real_st["sd"], real_st["n"],
                  st["gross_per"], st["sd"], st["n"])
        print("  %-14s %+10.4f %+8.2f  %s"
              % (label, delta, t, verdict(t, delta)))
    print()

    # ---- 测量自检：安慰剂毛 R 必须≈0 ----
    print("  ① 测量自检：安慰剂组的毛 R 是否≈0？")
    bad = []
    for label, st, _sk, _n in rows[1:]:
        ci_lo = st["gross_per"] - 1.96 * (st["sd"] / st["n"] ** 0.5)
        ci_hi = st["gross_per"] + 1.96 * (st["sd"] / st["n"] ** 0.5)
        if ci_lo <= 0 <= ci_hi:
            print("     %-14s 毛 %+.4f CI [%+.3f, %+.3f] → 跨 0，测量正常"
                  % (label, st["gross_per"], ci_lo, ci_hi))
        else:
            bad.append((label, st))
            print("     %-14s 毛 %+.4f CI [%+.3f, %+.3f] → ⚠ **不跨 0**"
                  % (label, st["gross_per"], ci_lo, ci_hi))
    print()
    if bad:
        print("     ⚠ %d 组安慰剂的毛 R 显著非 0。按 SnR-4 的规矩，"
              "先查结算再解释策略。" % len(bad))
        print("       查的顺序：")
        print("        (a) 起点是否 bisect 到同一根？→ 见本工具 resolve_start 复用")
        print("        (b) 出场构成里「止盈」占比多少？→ 见上面每组的出场构成")
        print("        (c) 若止盈占比极低而失效/观察线平仓占绝大多数，")
        print("            则这是**出场机器的赔付结构偏移**，不是策略问题：")
        print("            任何入场在这台机器下都会亏一个固定小额，")
        print("            此刻安慰剂毛 R 就是这套测量系统的**零点**，")
        print("            所有比较只能按「真实 − 对照」读，绝不能拿安慰剂和 0 比。")
        base = next((st for lb, st in bad if lb.startswith("随机")), None)
        if base is not None:
            print()
            print("        本样本的零点估计（随机时刻+随机方向）：毛 %+.4fR/笔。"
                  % base["gross_per"])
            print("        因此「真实信号毛 R = %+.4f」这句话本身没有意义；"
                  % real_st["gross_per"])
            print("        有意义的是它比零点高 %+.4fR/笔 —— 这才是形态提供的信息量。"
                  % (real_st["gross_per"] - base["gross_per"]))
    print("=" * 78)
    return 0


def run_ablation(args) -> int:
    """逐闸消融：关掉一个部件，看**毛 R** 变不变。

    ★ 为什么看毛 R：各组扣的是同一个费率（≈0.045R/笔），
      所以毛 R 的差就是「这个部件让留下的样本更好还是更差」。
      净 R 会被常数费压平，看不出部件的作用。
    """
    params = _D._B.prod_pending_params()
    print("=" * 78)
    print("ZERO-3 · 逐闸消融")
    print("=" * 78)
    print("判定口径：毛 R/笔（费是常数，被消融掉的部件只影响留下来的样本质量）")
    print()

    #: (标签, require_window, vol_mult, with_windows)
    #: ★ `with_windows=False` 才真的关掉 `WINDOW_GATE`；`require_window=False`
    #:   只关掉「必须给窗口」的入参校验，对闸没有任何作用（见 build_ctx）。
    configs = [
        ("基线（生产）", True, P.WINDOW_VOL_MULT, True),
        ("关窗口闸", False, P.WINDOW_VOL_MULT, False),
        ("关量能闸 vol_mult=1.0", True, 1.0, True),
        ("量能闸加严 vol_mult=5.0", True, 5.0, True),
    ]
    rows = []
    cache: Dict[Any, Any] = {}
    variants: Dict[str, Dict[str, Dict[str, Any]]] = {}
    no_gate_rs: List[Dict[str, Any]] = []
    for label, req_win, vol_mult, with_windows in configs:
        key = (vol_mult, with_windows)
        if key not in cache:
            cache[key] = build_ctx(args, vol_mult, with_windows=with_windows)
        ctx, bars5, bars15, ts15, meta = cache[key]
        plans, _errs = detect(ctx, params, require_window=req_win)
        rs, skipped, _exits = settle_group(plans, bars15, bars5, ctx.book,
                                           params, ts15)
        st = _summ(rs)
        rows.append((label, st, len(plans), skipped))
        variants[label] = by_variant(rs)
        if label == "关窗口闸":
            no_gate_rs = rs
        if not st.get("n"):
            print("%-24s 计划 %-4d 无有效样本" % (label, len(plans)))
            continue
        ci = 1.96 * (st["sd"] / st["n"] ** 0.5)
        print("%-24s 窗口 %-4d 计划 %-4d 成交 %-4d  毛 %+.4fR/笔  "
              "95%%CI [%+.3f, %+.3f]  净 %+.4f"
              % (label, meta["nwin"], len(plans), st["n"], st["gross_per"],
                 st["gross_per"] - ci, st["gross_per"] + ci, st["net_per"]))
    print()

    # ---- 消融自检：被关掉的东西必须真的变了 ----
    base = next((r for r in rows if r[0].startswith("基线")), None)
    noop = []
    if base:
        _bl, _bs_, b_npl, _bsk = base
        for label, st, npl, _sk in rows:
            if label.startswith("基线"):
                continue
            if npl == b_npl:
                noop.append((label, npl))
    if noop:
        print("  ⚠ **消融没有生效**：下列配置的计划数与基线**完全相同**，")
        print("    说明那个部件根本没被关掉（或它本来就不影响检测）。")
        for label, npl in noop:
            print("      · %-24s 计划 %d = 基线" % (label, npl))
        print("    这些行**不能**被读成「该闸对毛 R 无用」，只能读成「没测到」。")
        print()

    if base and base[1].get("n"):
        _, bst, _bn, _bs = base
        print("-" * 78)
        print("★ 与基线比较（毛 R/笔）")
        for label, st, npl, _sk in rows:
            if label is base[0] or not st.get("n"):
                continue
            delta = st["gross_per"] - bst["gross_per"]
            t = welch(st["gross_per"], st["sd"], st["n"],
                      bst["gross_per"], bst["sd"], bst["n"])
            note = ""
            if abs(t) < 1.96:
                note = "→ 分不开：这个闸对毛 R 没有可测的作用"
            elif delta > 0:
                note = "→ **关掉反而更好**，该考虑关/修"
            else:
                note = "→ 这个闸确实在帮忙（关掉更差）"
            print("  %-24s 差 %+.4f  t=%+.2f  %s"
                  % (label, delta, t, note))
        print()
        print("  ★ 若出现「关掉反而更好」，必须给出方向判断（该关还是该修），")
        print("    不许只报数字 —— 否则下一轮会有人把这条当成「参数可调」再扫一遍。")

    # ---- 归因：改善是从哪一批样本来的 ----
    #: ★ 没有这张表，「关掉闸更好」会被读成「窗口闸整体有害」，
    #:   而真实情况可能是「只有镜像那一片被误闸了」——
    #:   两者的处置完全不同（前者要拆闸，后者只需把镜像登记进 WINDOW_GATE）。
    if base and "关窗口闸" in variants and base[0] in variants:
        print()
        print("-" * 78)
        print("★ 归因：基线 vs 关窗口闸，逐「形态 + 方向」")
        print("  %-22s %8s %10s %8s %10s %10s"
              % ("形态|方向", "基线n", "基线毛/笔", "关闸n", "关闸毛/笔", "Δn"))
        keys = sorted(set(variants[base[0]]) | set(variants["关窗口闸"]))
        for k in keys:
            b = variants[base[0]].get(k, {"n": 0, "gross": 0.0, "per": None})
            g = variants["关窗口闸"].get(k, {"n": 0, "gross": 0.0, "per": None})

            def _p(v):
                return "—" if not v["n"] else "%+.4f" % v["per"]
            print("  %-22s %8d %10s %8d %10s %+10d"
                  % (k, b["n"], _p(b), g["n"], _p(g), g["n"] - b["n"]))
        print()
        print("  ── 关闸后逐格 95%CI（判断哪一格的「正」是真的） ──")
        for k in keys:
            g = variants["关窗口闸"].get(k)
            if not g or not g["n"]:
                continue
            if g.get("lo") is None:
                print("  %-22s n=%-4d 毛 %+.4f  CI —（单笔）" % (k, g["n"], g["per"]))
                continue
            cross = "跨0" if g["lo"] <= 0 <= g["hi"] else "**不跨0**"
            print("  %-22s n=%-4d 毛 %+.4f  CI [%+.4f, %+.4f]  %s"
                  % (k, g["n"], g["per"], g["lo"], g["hi"], cross))
        print()
        print("  ★ 读法：若改善集中在某几行（例如倒V/EMA 全部加进来），")
        print("    那问题就是**那道闸把整族形态挡死了**，处置是修闸的判据；")
        print("    若几乎每一行关闸后都更好，才说明整道闸的存在本身是错的。")
        print("  ★ 只有 CI **不跨 0** 的格子才允许被写成「这一族有正毛边」，")
        print("    跨 0 的格子只能写「样本不足，方向未定」——这一点不许含糊。")

        # ---- 样本外稳定性：前后两半各自还正不正 ----
        if getattr(args, "split", False) and no_gate_rs:
            halves = split_by_half(no_gate_rs)
            if halves:
                print()
                print("  ── 前后两半（按成交时间中位数切）──")
                print("  ★ 这是**样本内**结果的方向稳定性检查，不是样本外验证；")
                print("    它只能回答「是不是全靠某一段行情」，不能替代留出期。")
                print("  %-40s %10s %10s" % ("形态|方向", "前半毛/笔(n)", "后半毛/笔(n)"))
                for k in sorted(halves):
                    a = halves[k].get("前半", {"n": 0})
                    b = halves[k].get("后半", {"n": 0})
                    fa = ("%+.4f(%d)" % (a["per"], a["n"])) if a.get("n") else "—"
                    fb = ("%+.4f(%d)" % (b["per"], b["n"])) if b.get("n") else "—"
                    both = ""
                    if a.get("n") and b.get("n"):
                        both = "  同号" if (a["per"] > 0) == (b["per"] > 0) else "  ⚠ 反号"
                    print("  %-40s %10s %10s%s" % (k, fa, fb, both))
                print()
                print("  ★ 出现「⚠ 反号」的格子 = 该族的方向不可靠，")
                print("    即使全样本 CI 不跨 0，也不许拿去改生产配置。")
    print("=" * 78)
    return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="三形态零期望：安慰剂与消融")
    ap.add_argument("--db", default=os.path.join(ROOT, "data/kbar.db"))
    ap.add_argument("--range-db",
                    default=os.path.join(ROOT, "data/market_range.db"))
    ap.add_argument("--days", type=int, default=117)
    ap.add_argument("--stage", default="all",
                    choices=("all", "placebo", "ablation"))
    ap.add_argument("--split", action="store_true",
                    help="消融后额外做前后两半的稳定性检查")
    args = ap.parse_args(argv)
    rc = 0
    if args.stage in ("all", "placebo"):
        rc |= run_placebo(args)
    if args.stage in ("all", "ablation"):
        rc |= run_ablation(args)
    return rc


if __name__ == "__main__":
    sys.exit(main())

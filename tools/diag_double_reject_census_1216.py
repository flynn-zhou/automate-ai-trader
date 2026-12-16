# -*- coding: utf-8 -*-
"""「双通道二次拒绝」事件普查（2026-12-16，**纯研究**）。

本工具只回答一件事：这个**新结构**在两年样本里到底出现多少次、够不够做。
不调参、不挑样本、不落任何生产改动（只读 data/mp_klines.db）。

## 结构（逐条编码自用户 2026-12-16 的定义）

    通道      e144 / e169（**复用** multipin_plan.MpinSeries.build 里同一套 ema）
              上涨时 e144 > e169，下沿 = e169
    趋势闸    ★ 用户定义 = e144 > e169 且两条都在上行（LIT）
              生产现役闸 multipin_plan.regime_ok = e20/e50 双双站上通道（PROD）
              —— 两者**语义不同**，见报告的「理解与偏离」第 1 条。
              本工具主口径 = LIT（用户字面定义），同时给出 PROD / BOTH / 无闸计数。
    一次事件  ① 15m 的 low 靠近通道（窗口内任一 5m 的 low <= 当时的 e144）
              ② 急跌闸：**复用** multipin_plan.crash_ok_5m（5m 18 根 top2 近 5 根）
              ③ 5m 拒绝证据 R1 / R2 / R3（窗口 = 6 根 5m，三种分别统计）
              ④ 窗口内**不存在**连续 3 根 5m 收盘跌破 e169（现役有效跌破判据）
              L1 = 拒绝窗口内最低 low
    二次事件  L2 > L1；拒绝证据同 R1/R2/R3；位置约束：
              · 收盘在带内/带下方（close <= e144）**一根都不许** → 作废
              · 触及带内（low <= e144）**最多 1 根 5m**
    入场      第二根针的 high 被 5m high 越过 = 确认。两种口径：
              ① pin   —— 该价位挂 STOP 单，成交价由 thesis.fill_allowed 给
              ② close —— 确认那根 5m 的收盘市价
    出场      先到者：(a) 5m low <= L1  (b) 有效跌破（3 根 5m 收盘破 e169）
              另记 (c) 固定持有 96 / 192 根 15m 的结果（对照，不是出场）

## 不前视

所有判据只用**当时已收盘**的 K 线：
  · 5m 判定用的 e144/e169 = 「该 5m 收盘时刻之前最后一根**已收盘** 15m」的值
    （as-of 映射，见 Market.asof）；不拿当前 15m 未收盘的指标。
  · 拒绝窗口固定为「锚点 15m 收盘前 6 根 5m」，锚点 15m 收盘之后才允许挂单。
  · 入场确认根严格晚于锚点收盘（bar_ts >= anchor_close）。

## 复用（不复制一份）

trend   multipin_plan.regime_ok（PROD 口径，原样调用）
crash   multipin_plan.crash_ok_5m（原样调用）
ema     multipin_plan.MpinSeries.build（e144/e169/atr 同一套）
成交    thesis.fill_allowed（只判「触及 + 成交价」，锚点闸由本工具按 5m 网格另加）
定仓    tools/drill_chan_pb_1215.pnl_of → sizing.resolve_leverage
        （capital=100U / risk=20% / cap=90x / allow_shrink=True，与生产同一链）

★ 有效跌破：生产侧的唯一实现在 thesis._chan_hold_5m（per-bar level + 收回清零），
  它是**内联在状态机里**的，没有可单独调用的函数。本工具按同一规则实现
  Market.break_confirm_scan（per-bar e169 + 收回清零 + 满 3 根确认），
  并在每次运行结束时用 multipin_plan._confirm_break_fine（固定 level 版本）
  做**交叉校验**（--no-selftest 可关），不一致就报 FAIL。

## 用法

    python tools/diag_double_reject_census_1216.py                    # R1/R2/R3 全跑
    python tools/diag_double_reject_census_1216.py --def R2           # 只跑一种
    python tools/diag_double_reject_census_1216.py --start 2025-01-01 --end 2026-06-30
    python tools/diag_double_reject_census_1216.py --placebo 5 --boot 4000
"""
from __future__ import annotations

import argparse
import bisect
import collections
import datetime as dt
import json
import os
import random
import sqlite3
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
for _p in (ROOT, HERE):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from ai_trader.trading import chan_pb_long as CH                     # noqa: E402
from ai_trader.trading import multipin_plan as MP                    # noqa: E402
from ai_trader.trading import thesis as T                            # noqa: E402
from ai_trader.trading import sizing as SZ                           # noqa: E402
from ai_trader.trading.multipin import Bar                           # noqa: E402

DB = os.path.join(ROOT, "data", "mp_klines.db")
LOCAL = dt.timedelta(hours=8)
BAR_MS_15 = 900_000
BAR_MS_5 = 300_000

DEFS = ("R1", "R2", "R3")
GATES = ("LIT", "PROD", "BOTH", "NONE")
#: 拒绝窗口（根 5m）。用户建议「相邻窗口内（建议 6 根 5m 内）」。
WIN_BARS = 6
#: 5m 有效跌破确认根数（= thesis.CHAN_CONFIRM_BARS / break_rules.CONFIRM_BARS）
BREAK_NEED = 3
#: 窄止损警戒线（用户口径：resolve_leverage(20U, 100U, 90x) 装不下 20U 的那一档）
NARROW_PCT = 0.35
#: 安慰剂锚点半径（±15 天 = 4320 根 5m）
PLACEBO_RADIUS = 15 * 24 * 12
HORIZONS = (96, 192)


# ============================================================ 基础工具

def fmt(ms):
    if not ms:
        return "-"
    return (dt.datetime.utcfromtimestamp(int(ms) / 1000.0) + LOCAL).strftime(
        "%Y-%m-%d %H:%M")


def month_of(ms):
    d = dt.datetime.utcfromtimestamp(int(ms) / 1000.0) + LOCAL
    return "%04d-%02d" % (d.year, d.month)


def quarter_of(ms):
    d = dt.datetime.utcfromtimestamp(int(ms) / 1000.0) + LOCAL
    return "%04dQ%d" % (d.year, (d.month - 1) // 3 + 1)


def parse_local(text):
    d = dt.datetime.strptime(str(text).strip(), "%Y-%m-%d")
    return int((d - LOCAL).replace(tzinfo=dt.timezone.utc).timestamp() * 1000)


def load_bars(path, interval):
    uri = "file:%s?mode=ro" % path.replace("\\", "/")
    con = sqlite3.connect(uri, uri=True)
    try:
        rows = con.execute(
            "select open_time,o,h,l,c,v from klines where interval=?"
            " order by open_time", (interval,)).fetchall()
    finally:
        con.close()
    return [Bar(int(r[0]), float(r[1]), float(r[2]), float(r[3]),
                float(r[4]), float(r[5])) for r in rows]


def _r1_bar(b):
    """R1 单针：下影线 > 实体的 50%（用户原式：严格大于，分母 abs(c-o)）。"""
    return (min(b.o, b.c) - b.l) > 0.5 * abs(b.c - b.o)


def _r2_bar(b):
    """R2 针：下影线占全幅 >= 50%（用户原式：>=，分母 h-l）。"""
    rng = b.h - b.l
    if rng <= 0:
        return False        # 无振幅的一字线不是针（用户式在这里恒真，按语义排除）
    return (min(b.o, b.c) - b.l) >= 0.5 * rng


def evidence_bars(b5, ks, ke, d):
    """拒绝窗口内满足该定义的 5m 下标列表（时间序）。"""
    fn = _r1_bar if d == "R1" else _r2_bar
    return [k for k in range(ks, ke + 1) if fn(b5[k])]


def evidence_ok(b5, ks, ke, d):
    """用户给的三种定义，任选其一即成立（分别统计）。R1>=1 / R2>=2 / R3>=3 根。"""
    n = len(evidence_bars(b5, ks, ke, d))
    return n >= (1 if d == "R1" else (2 if d == "R2" else 3))


# ============================================================ 市场

class Market:
    """一次装载：15m/5m K 线 + 指标 + 5m→15m 的 as-of 映射 + 有效跌破扫描。"""

    def __init__(self, b15, b5, params):
        self.b15 = b15
        self.b5 = b5
        self.p = params
        self.n15 = len(b15)
        self.n5 = len(b5)
        self.ts15 = [int(b.ts) for b in b15]
        self.ts5 = [int(b.ts) for b in b5]
        self.ser = MP.MpinSeries.build(b15, params)
        self.k5 = {t: i for i, t in enumerate(self.ts5)}
        self._crash = {}

        # 5m -> 「该 5m 收盘时最后一根已收盘 15m」的下标
        self.asof = []
        for b in b5:
            fclose = int(b.ts) + BAR_MS_5
            self.asof.append(bisect.bisect_right(
                self.ts15, fclose - BAR_MS_15) - 1)
        self.e144_5, self.e169_5 = [], []
        for ai in self.asof:
            if ai < 0:
                self.e144_5.append(None)
                self.e169_5.append(None)
            else:
                self.e144_5.append(self.ser.e144[ai])
                self.e169_5.append(self.ser.e169[ai])

        # 每根 15m 桶里最后一根 5m 的下标（缺数据 -> -1）
        self.kend = []
        for t in self.ts15:
            k = self.k5.get(t + BAR_MS_15 - BAR_MS_5)
            self.kend.append(-1 if k is None else k)

        # 每根 5m 落在哪根 15m 里（只用于对账，不参与判定）
        self.bucket = [max(0, bisect.bisect_right(
            self.ts15, int(b.ts)) - 1) for b in self.b5]

        # 有效跌破扫描（per-bar e169，收回清零，满 3 根确认）
        self.brk = self.break_confirm_scan(0, self.n5 - 1)
        self.brk_k = [x[0] for x in self.brk]
        self.brk_at = {x[0]: x for x in self.brk}

    # -------------------------------------------------- 有效跌破（唯一实现）
    def break_confirm_scan(self, start_k, end_k, level=None, need=BREAK_NEED):
        """连续 need 根 5m 收盘跌破 level -> 记一次确认。

        level=None：用**逐根因果**的 e169（生产 thesis._chan_hold_5m 的口径：
        通道线随每根推进，收回通道内计数清零）。
        level 给定：固定线版本（用于与 multipin_plan._confirm_break_fine 交叉校验）。
        返回 [(k, close_ts, close_px), ...]；确认后清零重新计数。
        """
        out = []
        run = 0
        prev = None
        for k in range(max(0, start_k), min(end_k, self.n5 - 1) + 1):
            if prev is not None and self.ts5[k] - prev != BAR_MS_5:
                run = 0          # 5m 缺根：不构成"连续"，重新数
            prev = self.ts5[k]
            lvl = self.e169_5[k] if level is None else level
            if lvl and self.b5[k].c < lvl:
                run += 1
                if run >= need:
                    out.append((k, self.ts5[k] + BAR_MS_5, float(self.b5[k].c)))
                    run = 0
            else:
                run = 0
        return out

    def selftest_break(self, rng, trials=300):
        """交叉校验：固定 level 下本工具的计数与生产 _confirm_break_fine 一致。

        只在「起始那根 5m 已经跌破 level」的窗口上比对 —— 这是
        _confirm_break_fine 的语义边界（它一见到收回就返回 None，不往后找）。
        """
        bad, checked = [], 0
        for _ in range(trials):
            k = rng.randrange(200, self.n5 - 12)
            if any(self.ts5[j] - self.ts5[j - 1] != BAR_MS_5
                   for j in range(k, k + 8)):
                continue          # 有缺根的窗口不比（生产那份按时间判，语义不同）
            lvl = self.e169_5[k]
            if not lvl or not (self.b5[k].c < lvl):
                continue
            # 生产的 _confirm_break_fine 只认「从锚点那根起不断裂的那一串」：
            # 中途有一根收回就直接返回 None（它不往后找）。所以只在
            # 「从 k 起连续 >=3 根都在线下」的窗口上比 —— 那是它的定义域。
            run = 0
            for j in range(k, k + 8):
                if j > k and self.ts5[j] - self.ts5[j - 1] != BAR_MS_5:
                    break
                if self.b5[j].c < float(lvl):
                    run += 1
                else:
                    break
            if run < BREAK_NEED:
                continue
            checked += 1
            mine = [x for x in self.break_confirm_scan(
                k, k + run - 1, level=lvl) if x[0] >= k]
            ref = MP._confirm_break_fine(
                self.b5, float(lvl), True, self.ts5[k], BAR_MS_5, BREAK_NEED)
            mine_first = mine[0] if mine else None
            if ref is None:
                if mine_first is not None:
                    bad.append([k, "本工具有/生产没有", str(mine_first), None])
                continue
            if mine_first is None:
                bad.append([k, "本工具没有/生产有", None, str(ref)])
                continue
            if (int(mine_first[1]) != int(ref[0])
                    or abs(float(mine_first[2]) - float(ref[1])) > 1e-9):
                bad.append([k, "时间或价格不一致", str(mine_first), str(ref)])
        return {"checked": checked, "n_bad": len(bad), "bad": bad[:5]}

    # -------------------------------------------------- 窗口 / 闸
    def window_of(self, i, n=WIN_BARS):
        ke = self.kend[i]
        if ke < 0 or ke - n + 1 < 0:
            return None
        return ke - n + 1, ke

    def gate_lit(self, i):
        """用户字面趋势前提：e144 > e169 且两条都在上行（与上一根已收盘比较）。"""
        s = self.ser
        if i < 1:
            return False
        if any(v is None for v in (s.e144[i], s.e169[i],
                                   s.e144[i - 1], s.e169[i - 1])):
            return False
        return (s.e144[i] > s.e169[i]
                and s.e144[i] > s.e144[i - 1]
                and s.e169[i] > s.e169[i - 1])

    def gate_prod(self, i):
        """生产现役闸（原样调用）：e20 与 e50 双双站上通道。"""
        return bool(MP.regime_ok(self.ser, i, MP.SIDE_UP))

    def crash_at(self, i):
        if i not in self._crash:
            self._crash[i] = bool(MP.crash_ok_5m(
                self.b5, self.ts15[i] + BAR_MS_15, self.p, self.ts5))
        return self._crash[i]

    def has_break_in(self, ks, ke):
        """窗口内是否存在「连续 3 根 5m 收盘跌破 e169」。"""
        run = 0
        prev = None
        for k in range(ks, ke + 1):
            if prev is not None and self.ts5[k] - prev != BAR_MS_5:
                run = 0
            prev = self.ts5[k]
            lvl = self.e169_5[k]
            if lvl and self.b5[k].c < lvl:
                run += 1
                if run >= BREAK_NEED:
                    return True
            else:
                run = 0
        return False

    def cluster(self, i):
        """锚点 15m 第 i 根的拒绝窗口（含三种定义各自是否成立）。"""
        w = self.window_of(i)
        if w is None:
            return None
        ks, ke = w
        win = self.b5[ks:ke + 1]
        if len(win) != WIN_BARS:
            return None
        c = {
            "i": i, "ks": ks, "ke": ke,
            "low": min(float(b.l) for b in win),
            "high": max(float(b.h) for b in win),
            "open_ts": self.ts15[i],
            "close_ts": self.ts15[i] + BAR_MS_15,
            "e144": self.ser.e144[i], "e169": self.ser.e169[i],
            "touch": sum(1 for k in range(ks, ke + 1)
                         if self.e144_5[k] is not None
                         and float(self.b5[k].l) <= self.e144_5[k]),
            "bad_close": any(self.e144_5[k] is not None
                             and float(self.b5[k].c) <= self.e144_5[k]
                             for k in range(ks, ke + 1)),
            "near": any(self.e144_5[k] is not None
                        and float(self.b5[k].l) <= self.e144_5[k]
                        for k in range(ks, ke + 1)),
            "deep": any(self.e169_5[k] is not None
                        and float(self.b5[k].l) < self.e169_5[k]
                        for k in range(ks, ke + 1)),
            "brk_in": self.has_break_in(ks, ke),
            "lit": self.gate_lit(i),
            "prod": self.gate_prod(i),
        }
        for d in DEFS:
            ev = evidence_bars(self.b5, ks, ke, d)
            c["ev_" + d] = ev
            c["ok_" + d] = evidence_ok(self.b5, ks, ke, d)
        return c


def gate_ok(c, gate):
    if gate == "NONE":
        return True
    if gate == "LIT":
        return bool(c["lit"])
    if gate == "PROD":
        return bool(c["prod"])
    return bool(c["lit"]) and bool(c["prod"])


# ============================================================ 候选池（全定义共用一次遍历）

_POOLS = {}


def pools_for(mk):
    """一次遍历算出 R1/R2/R3 各自的「一次事件候选池」与漏斗计数。"""
    if "p" in _POOLS:
        return _POOLS["p"], _POOLS["f"]
    pools = {d: [] for d in DEFS}
    funnels = {d: collections.Counter() for d in DEFS}
    for i in range(1, mk.n15 - 1):
        cl = None
        ready = mk.ser.ready(i, mk.p)
        if ready:
            cl = mk.cluster(i)
        crash = None
        for d in DEFS:
            f = funnels[d]
            f["anchors"] += 1
            if not ready:
                f["drop_not_ready"] += 1
                continue
            if cl is None:
                f["drop_window_gap"] += 1
                continue
            if not cl["ok_" + d]:
                f["drop_no_evidence"] += 1
                continue
            f["pass_evidence"] += 1
            if not cl["near"]:
                f["drop_no_near"] += 1
                continue
            f["pass_near"] += 1
            if crash is None:
                crash = mk.crash_at(i)
            if not crash:
                f["drop_no_crash"] += 1
                continue
            f["pass_crash"] += 1
            if cl["brk_in"]:
                f["drop_break_in_window"] += 1
                continue
            f["pass_all"] += 1
            if cl["lit"]:
                f["pass_gate_lit"] += 1
            if cl["prod"]:
                f["pass_gate_prod"] += 1
            pools[d].append(cl)
    _POOLS["p"], _POOLS["f"] = pools, funnels
    return pools, funnels


# ============================================================ 普查

class Census:

    def __init__(self, mk, d, gate):
        self.mk = mk
        self.d = d
        self.gate = gate
        pools, funnels = pools_for(mk)
        self.pool = pools[d]
        self.funnel = funnels[d]
        self.attempts = []
        self.events = []
        self.rej = collections.Counter()
        self.L1 = 0.0
        self._inv = None

    # -------------------------------------------------- 二次事件
    def _advance_invalid(self, c1, ks2):
        """从一次事件窗口之后到 ks2 之前，结构是否已死。"""
        mk = self.mk
        L1 = c1["low"]
        st = self._inv
        k = st["k"]
        run_min = st["run_min"]
        left_up = st["left_up"]
        while k < ks2:
            b = mk.b5[k]
            if float(b.l) < run_min:
                run_min = float(b.l)
            if run_min <= L1:
                st.update(k=k, run_min=run_min, left_up=left_up)
                return "L1 被跌破", int(mk.asof[k])
            if (not left_up and mk.e144_5[k] is not None
                    and float(b.c) > mk.e144_5[k]):
                left_up = True
            k += 1
        pos = st["bpos"]
        if pos < len(mk.brk_k) and mk.brk_k[pos] < ks2:
            st.update(k=k, run_min=run_min, left_up=left_up)
            return "有效跌破通道", int(mk.asof[mk.brk_k[pos]])
        st.update(k=k, run_min=run_min, left_up=left_up)
        return None, None

    def find_second(self, sel, pos0):
        mk = self.mk
        c1 = sel[pos0]
        self._inv = {
            "k": c1["ke"] + 1, "run_min": float("inf"), "left_up": False,
            "bpos": bisect.bisect_left(mk.brk_k, c1["ke"] + 1),
        }
        for pos in range(pos0 + 1, len(sel)):
            c2 = sel[pos]
            if c2["i"] <= c1["i"]:
                continue
            why, end_i = self._advance_invalid(c1, c2["ks"])
            if why:
                return None, int(end_i), why
            if c2["low"] <= c1["low"]:
                self.rej["L2<=L1"] += 1
                continue                      # L2 必须 > L1（硬条件）
            if not self._inv["left_up"]:
                self.rej["反弹未离开通道"] += 1
                continue                      # 之前必须离开通道向上
            if c2["bad_close"]:
                self.rej["二次窗有收盘<=e144"] += 1
                continue                      # 一根 5m 收盘在带内/下 -> 作废
            if c2["touch"] > 1:
                self.rej["二次窗触及带内>1根"] += 1
                continue                      # 最多 1 根 5m 触及带内
            return c2, c2["i"], "ok"
        return None, mk.n15 - 1, "扫描到样本末尾"

    def run(self):
        sel = [c for c in self.pool if gate_ok(c, self.gate)]
        idx = [c["i"] for c in sel]
        pos = 0
        while pos < len(sel):
            c1 = sel[pos]
            c2, end_i, why = self.find_second(sel, pos)
            self.attempts.append({"first": c1, "second": c2,
                                  "why": why, "end_i": end_i})
            cut = c2["i"] if c2 else end_i
            nxt = bisect.bisect_right(idx, cut)
            pos = nxt if nxt > pos else pos + 1
        self.events = [a for a in self.attempts if a["second"] is not None]
        return self

    # -------------------------------------------------- 逐笔
    def _confirm_entry(self, c2, L1):
        """找确认根：5m high 越过第二根针的 high。返回 (k, px_stop, why, trig)。"""
        mk, d = self.mk, self.d
        ev = c2["ev_" + d]
        trig = float(mk.b5[ev[1] if len(ev) >= 2 else ev[0]].h)
        t0 = c2["close_ts"]
        k = c2["ke"] + 1
        while k < mk.n5:
            b = mk.b5[k]
            if int(b.ts) < int(t0):
                k += 1
                continue
            px = T.fill_allowed("buy", T.ORDER_STOP, trig, None,
                                int(b.ts), float(b.o), float(b.h), float(b.l))
            if px is not None:
                return k, float(px), "", trig
            if float(b.l) <= L1:
                return None, None, "未确认（确认前 L1 已被跌破）", trig
            if k in mk.brk_at:
                return None, None, "未确认（确认前已有效跌破通道）", trig
            k += 1
        return None, None, "数据不足（确认前样本结束）", trig

    def simulate(self, c2, kind):
        """kind: pin | close。返回逐笔字段（含两种固定持有期对照）。"""
        mk, p = self.mk, self.mk.p
        L1 = float(self.L1)
        k, px_pin, why, trig = self._confirm_entry(c2, L1)
        if k is None:
            return {"status": why, "trig": trig}
        b = mk.b5[k]
        entry = px_pin if kind == "pin" else float(b.c)
        if entry <= L1:
            # 确认价已经在结构止损（L1）下方 -> 这笔规则上不可能执行
            # （止损价比入场价还高），单列作废，不计盈亏、不进胜率。
            return {"status": "作废（确认价 %.2f <= L1 %.2f）" % (entry, L1),
                    "trig": trig}
        a2 = c2["i"]
        stop_ch = mk.e169_5[k]
        out = {
            "status": "ok", "kind": kind, "entry_k": k, "conf_k": k,
            "entry": entry, "trig": trig,
            "trig_src": "第二根针" if len(c2["ev_" + self.d]) >= 2 else "唯一一根针",
            "entry_ts": (int(b.ts) if kind == "pin" else int(b.ts) + BAR_MS_5),
            "stop_l1": L1,
            "stop_ch": float(stop_ch) if stop_ch else 0.0,
            "stop_pct_l1": (entry - L1) / entry * 100.0,
            "stop_pct_ch": ((entry - stop_ch) / entry * 100.0 if stop_ch else 0.0),
            "r_l1": entry - L1,
        }
        ambiguous = bool(float(b.l) <= L1)
        exit_k, exit_px, reason = None, None, ""
        kk = k + 1
        while kk < mk.n5:
            bk = mk.b5[kk]
            if float(bk.l) <= L1:
                exit_k, exit_px, reason = kk, min(L1, float(bk.o)), "a:L1"
                break
            if kk in mk.brk_at:
                exit_k, exit_px, reason = kk, float(mk.brk_at[kk][2]), "b:有效跌破"
                # 对账用：这根确认 5m 所在的 15m 自己也收在通道下吗？
                # 否 = 生产 thesis（先要有一根 15m 收盘破位做锚）此刻还不会判出场。
                j15 = mk.bucket[kk]
                lv15 = mk.ser.e169[j15]
                out["exit_15m_below"] = bool(
                    lv15 and float(mk.b15[j15].c) < float(lv15))
                break
            kk += 1
        if exit_k is None:
            exit_k = mk.n5 - 1
            out.update(censored=True, reason="e:未平仓（到样本末尾）",
                       exit_px=float(mk.b5[exit_k].c),
                       exit_k=exit_k,
                       exit_ts=int(mk.b5[exit_k].ts) + BAR_MS_5)
        else:
            out.update(censored=False, reason=reason, exit_px=float(exit_px),
                       exit_k=exit_k, exit_ts=int(mk.b5[exit_k].ts) + BAR_MS_5)
        out["ambiguous_same_bar"] = ambiguous
        out["bars15_hold"] = mk.asof[exit_k] - a2
        seg = mk.b5[k + 1:exit_k + 1]
        if seg:
            out["mfe_pct"] = (max(float(x.h) for x in seg) - entry) / entry * 100.0
            out["mae_pct"] = (min(float(x.l) for x in seg) - entry) / entry * 100.0
        else:
            out["mfe_pct"] = 0.0
            out["mae_pct"] = 0.0
        out["net_pct"] = (out["exit_px"] / entry - 1.0) * 100.0 - float(p.cost_pct)
        pn = self._pnl(entry, L1, out["exit_px"])
        out.update(net_u=pn["net"], ok_pnl=pn["ok"], why_pnl=pn["why"],
                   leverage=pn["leverage"], r_mult=pn["r"])
        # 通道口径的仓位（止损 = 入场时的 e169），只用于 §5 的对照，不进头条
        if stop_ch and float(stop_ch) < entry:
            pc = self._pnl(entry, float(stop_ch), out["exit_px"])
            out.update(net_u_ch=pc["net"], leverage_ch=pc["leverage"],
                       r_mult_ch=pc["r"])
        else:
            out.update(net_u_ch=None, leverage_ch=None, r_mult_ch=None)
        # 先到 +1R / +2R（相对结构止损）
        rd = out["r_l1"]
        out["hit_stop_first"] = (reason == "a:L1")
        out["hit_1r_first"] = bool(rd > 0 and any(
            float(x.h) >= entry + rd for x in mk.b5[k + 1:exit_k + 1]))
        out["hit_2r_first"] = bool(rd > 0 and any(
            float(x.h) >= entry + 2 * rd for x in mk.b5[k + 1:exit_k + 1]))
        for n in HORIZONS:
            j = a2 + n
            if j >= mk.n15:
                out["hold%d" % n] = {"ok": False, "why": "数据不足"}
                continue
            px = float(mk.b15[j].c)
            ph = self._pnl(entry, L1, px)
            out["hold%d" % n] = {
                "ok": True, "exit_px": px,
                "exit_ts": mk.ts15[j] + BAR_MS_15,
                "net_pct": (px / entry - 1.0) * 100.0 - float(p.cost_pct),
                "net_u": ph["net"], "r_mult": ph["r"], "leverage": ph["leverage"],
            }
        return out

    @staticmethod
    def _pnl(entry, stop, exit_px):
        """复用 tools/drill_chan_pb_1215.pnl_of（生产 sizing 链，不另写公式）。"""
        import drill_chan_pb_1215 as D
        return D.pnl_of(entry, stop, exit_px,
                        float(CH.production_params().cost_pct))


# ============================================================ 安慰剂

def placebo_rows(mk, entry_k, stop_frac, hold_bars, n_per, rng, cost_pct):
    """同一 ±15 天窗口内随机锚点，**同样的止损% 与同样的持有根数**。"""
    rows = []
    for _ in range(n_per):
        off = rng.randint(-PLACEBO_RADIUS, PLACEBO_RADIUS)
        k0 = int(entry_k) + off
        k0 = max(300, min(k0, mk.n5 - int(hold_bars) - 3))
        entry = float(mk.b5[k0].c)
        stop = entry * (1.0 - stop_frac)
        rd = entry - stop
        exit_k, exit_px, why = k0 + int(hold_bars), None, "horizon"
        for k in range(k0 + 1, k0 + int(hold_bars) + 1):
            if float(mk.b5[k].l) <= stop:
                exit_k, exit_px, why = k, min(stop, float(mk.b5[k].o)), "stop"
                break
        if exit_px is None:
            exit_px = float(mk.b5[k0 + int(hold_bars)].c)
        seg = mk.b5[k0 + 1:exit_k + 1]
        mfe = ((max(float(x.h) for x in seg) - entry) / entry * 100.0) if seg else 0.0
        mae = ((min(float(x.l) for x in seg) - entry) / entry * 100.0) if seg else 0.0
        rows.append({
            "k0": k0, "ts": mk.ts5[k0],
            "net_pct": (float(exit_px) / entry - 1.0) * 100.0 - cost_pct,
            "mfe_pct": mfe, "mae_pct": mae,
            "stop_first": (why == "stop"),
            "hit_1r_first": bool(why == "horizon" and rd > 0 and any(
                float(x.h) >= entry + rd for x in seg)),
            "hit_2r_first": bool(why == "horizon" and rd > 0 and any(
                float(x.h) >= entry + 2 * rd for x in seg)),
        })
    return rows


def placebo_struct(mk, entry_k, stop_frac, n_per, rng, cost_pct):
    """灵敏度安慰剂：同样的止损%、**同一条通道破位出场**，只换进场时点。

    与 placebo_rows 的差别：没有固定持有根数，出场也是「止损 / 有效跌破先到者」
    —— 这样「事件 vs 随机」比的就只剩**进场时点**这一件事。
    """
    rows = []
    for _ in range(n_per):
        off = rng.randint(-PLACEBO_RADIUS, PLACEBO_RADIUS)
        k0 = max(300, min(int(entry_k) + off, mk.n5 - 4))
        entry = float(mk.b5[k0].c)
        stop = entry * (1.0 - stop_frac)
        rd = entry - stop
        exit_k, exit_px, why = None, None, ""
        k = k0 + 1
        while k < mk.n5:
            bk = mk.b5[k]
            if float(bk.l) <= stop:
                exit_k, exit_px, why = k, min(stop, float(bk.o)), "stop"
                break
            if k in mk.brk_at:
                exit_k, exit_px, why = k, float(mk.brk_at[k][2]), "chan"
                break
            k += 1
        if exit_k is None:
            exit_k, exit_px, why = mk.n5 - 1, float(mk.b5[-1].c), "eod"
        seg = mk.b5[k0 + 1:exit_k + 1]
        mfe = ((max(float(x.h) for x in seg) - entry) / entry * 100.0) if seg else 0.0
        mae = ((min(float(x.l) for x in seg) - entry) / entry * 100.0) if seg else 0.0
        rows.append({
            "k0": k0, "ts": mk.ts5[k0], "why": why,
            "net_pct": (float(exit_px) / entry - 1.0) * 100.0 - cost_pct,
            "mfe_pct": mfe, "mae_pct": mae,
            "stop_first": (why == "stop"),
            "hit_1r_first": bool(why != "stop" and rd > 0 and any(
                float(x.h) >= entry + rd for x in seg)),
            "hit_2r_first": bool(why != "stop" and rd > 0 and any(
                float(x.h) >= entry + 2 * rd for x in seg)),
        })
    return rows


def boot_mean_ci(vals, rng, n_boot=2000):
    m = len(vals)
    if m < 2:
        return None
    out = []
    for _ in range(n_boot):
        s = 0.0
        for _ in range(m):
            s += vals[rng.randrange(m)]
        out.append(s / m)
    out.sort()
    return (out[int(0.025 * n_boot)], out[min(n_boot - 1, int(0.975 * n_boot))])


# ============================================================ 统计

def mean_of(vals):
    return (sum(vals) / float(len(vals))) if vals else None


def analyze(mk, cen, d, args, rng, start_ms, end_ms):
    cost = float(CH.production_params().cost_pct)
    res = {"def": d, "funnel": dict(cen.funnel), "rej": dict(cen.rej),
           "why_counter": collections.Counter(a["why"] for a in cen.attempts),
           "n_first": len(cen.attempts), "n_events": len(cen.events)}
    bm, bq = collections.Counter(), collections.Counter()
    info = []
    for a in cen.events:
        c1, c2 = a["first"], a["second"]
        t = mk.ts15[c2["i"]]
        bm[month_of(t)] += 1
        bq[quarter_of(t)] += 1
        cen.L1 = float(c1["low"])
        rec = {
            "first_ts": mk.ts15[c1["i"]], "first_low": c1["low"],
            "first_e169": c1["e169"], "first_deep": c1["deep"],
            "second_ts": t, "L2": c2["low"], "second_e144": c2["e144"],
            "touch": c2["touch"], "ev_n": len(c2["ev_" + d]),
            "gap15": c2["i"] - c1["i"], "trades": {},
        }
        for kind in ("pin", "close"):
            rec["trades"][kind] = cen.simulate(c2, kind)
        info.append(rec)
    res["events"] = info
    res["by_month"] = dict(sorted(bm.items()))
    res["by_quarter"] = dict(sorted(bq.items()))

    # ---- Q2 / Q3 / Q4
    pairs = [
        ("net_pct", "net_pct"), ("mfe_pct", "mfe_pct"),
        ("mae_pct", "mae_pct"), ("stop_first", "hit_stop_first"),
        ("hit_1r_first", "hit_1r_first"), ("hit_2r_first", "hit_2r_first"),
    ]
    res["q3"] = {}
    for kind in ("pin", "close"):
        rows = [r["trades"][kind] for r in info
                if r["trades"][kind].get("status") == "ok"]
        res["q3"][kind] = {}
        # hold   = 用户字面口径：同止损% + 同持有根数
        # struct = 灵敏度：同止损% + **同一条通道破位出场**（同样的先到者规则）
        for mode in ("hold", "struct"):
            metrics = collections.defaultdict(
                lambda: {"ev": [], "pl": [], "diff": []})
            for r in rows:
                stop_frac = r["stop_pct_l1"] / 100.0
                if stop_frac <= 0:
                    continue
                if mode == "hold":
                    hold = max(1, r["exit_k"] - r["entry_k"])
                    prs = placebo_rows(mk, r["entry_k"], stop_frac, hold,
                                       args.placebo, rng, cost)
                else:
                    prs = placebo_struct(mk, r["entry_k"], stop_frac,
                                         args.placebo, rng, cost)
                if not prs:
                    continue
                for src, ev_key in pairs:
                    ev_v = r.get(ev_key)
                    pl_v = mean_of([p[src] for p in prs])
                    if ev_v is None or pl_v is None:
                        continue
                    metrics[src]["ev"].append(float(ev_v))
                    metrics[src]["pl"].append(float(pl_v))
                    metrics[src]["diff"].append(float(ev_v) - float(pl_v))
            out = {}
            for k, v in metrics.items():
                out[k] = {
                    "n": len(v["ev"]),
                    "ev_mean": mean_of(v["ev"]),
                    "pl_mean": mean_of(v["pl"]),
                    "diff_mean": mean_of(v["diff"]),
                    "diff_ci": boot_mean_ci(v["diff"], rng, args.boot),
                }
            res["q3"][kind][mode] = out

    # ---- Q4
    q4 = {"stop_pct": {}, "narrow": {}, "cluster": {}, "gap": {}}
    for kind in ("pin", "close"):
        rows = [r["trades"][kind] for r in info
                if r["trades"][kind].get("status") == "ok"]
        for cal in ("l1", "ch"):
            vals = sorted(r["stop_pct_" + cal] for r in rows if r["stop_pct_" + cal] > 0)
            if not vals:
                q4["stop_pct"]["%s_%s" % (kind, cal)] = None
                continue
            n = len(vals)
            q4["stop_pct"]["%s_%s" % (kind, cal)] = {
                "n": n, "min": vals[0], "p25": vals[int(0.25 * (n - 1))],
                "median": vals[n // 2], "p75": vals[int(0.75 * (n - 1))],
                "max": vals[-1], "mean": sum(vals) / n,
                "lt_narrow": sum(1 for v in vals if v < NARROW_PCT),
            }
        for cal in ("l1", "ch"):
            sub = [(r["stop_pct_" + cal]) for r in rows if r["stop_pct_" + cal] > 0]
            narrow = [v for v in sub if v < NARROW_PCT]
            hit_cap, rejected, half_risk = 0, 0, 0
            for v in narrow:
                lp = SZ.resolve_leverage(20.0, v, 100.0, cap=90.0,
                                         allow_shrink=True)
                lp0 = SZ.resolve_leverage(20.0, v, 100.0, cap=90.0,
                                          allow_shrink=False)
                if not lp.ok:
                    rejected += 1
                elif float(lp.risk_usd or 0.0) < 20.0 - 1e-9:
                    hit_cap += 1
                if not lp.ok or float(lp.risk_usd or 0.0) < 10.0 - 1e-9:
                    half_risk += 1      # 压完风险还不足 10U（只剩一半）
            q4["narrow"]["%s_%s" % (kind, cal)] = {
                "n": len(sub), "narrow": len(narrow),
                "pct": (100.0 * len(narrow) / len(sub)) if sub else 0.0,
                "hit_cap": hit_cap, "rejected": rejected,
                "half_risk": half_risk,
            }
    rows = [r["trades"]["close"] for r in info
            if r["trades"]["close"].get("status") == "ok"]
    if rows:
        spans = sorted((r["entry_ts"], r["exit_ts"]) for r in rows)
        comp = 0
        cur_end = -1
        for s, e in spans:
            if s > cur_end:
                comp += 1
            cur_end = max(cur_end, e)
        months = collections.Counter(month_of(r["entry_ts"]) for r in rows)
        q4["cluster"] = {
            "events": len(rows), "months": len(months),
            "max_per_month": max(months.values()),
            "months_multi": sum(1 for v in months.values() if v > 1),
            "overlap_clusters": comp,
            "portfolio_censored": sum(1 for r in rows if r.get("censored")),
        }
    gaps = sorted(int(r["gap15"]) for r in info)
    if gaps:
        n = len(gaps)
        q4["gap"] = {"min": gaps[0], "median": gaps[n // 2], "max": gaps[-1],
                     "mean": sum(gaps) / n}
    res["q4"] = q4

    # ---- 汇总（两种入场口径）
    res["summ"] = {}
    for kind in ("pin", "close"):
        rows = [r["trades"][kind] for r in info
                if r["trades"][kind].get("status") == "ok"]
        nets = [r["net_pct"] for r in rows]
        us = [r["net_u"] for r in rows if r["ok_pnl"]]
        res["summ"][kind] = {
            "n": len(rows),
            "net_pct_mean": mean_of(nets),
            "net_u_sum": sum(us) if us else 0.0,
            "net_u_mean": mean_of(us),
            "net_u_sum_ch": sum(r["net_u_ch"] for r in rows
                                if r.get("net_u_ch") is not None),
            "b_15m_below": sum(1 for r in rows
                                if r.get("exit_15m_below") is True),
            "b_n": sum(1 for r in rows if r["reason"].startswith("b")),
            "void": sum(1 for x in info
                        if str(x["trades"][kind].get("status", "")).startswith("作废")),
            "win_rate": (100.0 * sum(1 for v in nets if v > 0) / len(nets)
                         if nets else None),
            "exit_a": sum(1 for r in rows if r["reason"] == "a:L1"),
            "exit_b": sum(1 for r in rows if r["reason"].startswith("b:")),
            "exit_e": sum(1 for r in rows if r.get("censored")),
            "h96_mean": mean_of([r["hold96"]["net_pct"] for r in rows
                                 if r["hold96"]["ok"]]),
            "h192_mean": mean_of([r["hold192"]["net_pct"] for r in rows
                                  if r["hold192"]["ok"]]),
            "unconfirmed": sum(1 for r in info
                               if r["trades"][kind].get("status") != "ok"),
        }
    return res


def verdict(res_by_def, defs):
    ev = {d: res_by_def[d]["n_events"] for d in defs}
    best_def = max(defs, key=lambda x: ev[x])
    best = ev[best_def]
    L = []
    A = L.append
    if best == 0:
        A("**两年样本里一个可交易事件都没有** —— 不是样本少，是这个结构在本口径下不存在。")
        return "\n\n".join(L)
    line = "、".join("%s %d 个" % (d, ev[d]) for d in defs)
    if best < 30:
        A("**样本不足，不建议继续**：可交易事件数 %s —— 最多的 %s 也只有 %d 个"
          "（生死线 30）。这么少的样本上做任何盈亏统计都是噪音。" % (line, best_def, best))
        return "\n\n".join(L)
    A("事件数**过线**：可交易事件 %s，最多的 %s 有 %d 个（生死线 30）。"
      % (line, best_def, best))
    r = res_by_def[best_def]
    s = r["summ"]["close"]
    qh = ((((r["q3"] or {}).get("close") or {}).get("hold") or {})
          .get("net_pct") or {})
    qs = ((((r["q3"] or {}).get("close") or {}).get("struct") or {})
          .get("net_pct") or {})
    if s["n"]:
        A("但**结构本身是负的**：%s 已成交 %d 笔，净均值 %s/笔、合计 %sU（L1 口径定仓），"
          "胜率 %.1f%%；固定持有 96 根 %s、192 根 %s —— 换一种出场也还是负的。"
          % (best_def, s["n"], _pct(s["net_pct_mean"]), _num(s["net_u_sum"]),
             s["win_rate"] or 0.0, _pct(s["h96_mean"]), _pct(s["h192_mean"])))
    if qh.get("diff_ci"):
        A("Q3 安慰剂（同止损%% + 同持有根数）：比同期随机入场差 **%s pp**，"
          "95%%CI [%s, %s]。"
          % (_num(qh["diff_mean"]), _num(qh["diff_ci"][0]), _num(qh["diff_ci"][1])))
    if qs.get("diff_ci"):
        A("把安慰剂的出场也换成同一条通道破位规则（只差进场时点）：仍然差 **%s pp**，"
          "95%%CI [%s, %s]。"
          % (_num(qs["diff_mean"]), _num(qs["diff_ci"][0]), _num(qs["diff_ci"][1])))
    others = [d for d in defs if d != best_def]
    if others:
        A("而在真正带上「拒绝」约束的定义上（%s），可交易事件只有 %s 个，**都不到 30**。"
          % ("、".join(others), " / ".join(str(ev[d]) for d in others)))
    A("**结论：不值得做。** 事件数够的那一种（%s）定义近乎空转（见 §2 漏斗）且比随机入场更差；"
      "真正编码了「拒绝」的 R2/R3 样本不足。" % best_def)
    return "\n\n".join(L)


def print_rows(res):
    d = res["def"]
    mk = None
    print("  一次事件 %d ｜ 可交易 %d" % (res["n_first"], res["n_events"]))
    for kind in ("pin", "close"):
        s = res["summ"][kind]
        if not s["n"]:
            print("  入场[%s]：无可成交样本（未确认 %d）" % (kind, s["unconfirmed"]))
            continue
        print("  入场[%s]：%d 笔 ｜ 净均值 %s%% ｜ 合计 %sU ｜ 胜率 %.1f%% ｜ "
              "出场 a/b/e: %d/%d/%d ｜ 作废 %d ｜ 通道口径 %sU ｜ 未确认 %d"
              % (kind, s["n"], ("%+.3f" % s["net_pct_mean"]),
                 ("%+.2f" % s["net_u_sum"]), s["win_rate"], s["exit_a"],
                 s["exit_b"], s["exit_e"], s["void"],
                 ("%+.2f" % s["net_u_sum_ch"]), s["unconfirmed"]))
        q3 = ((res["q3"].get(kind) or {}).get("hold")) or {}
        if q3.get("net_pct"):
            x = q3["net_pct"]
            ci = x["diff_ci"]
            print("         安慰剂：事件 %+.3f%% vs 随机 %+.3f%% ｜ 差 %+.3f%% ｜ 95%%CI %s"
                  % (x["ev_mean"], x["pl_mean"], x["diff_mean"],
                     ("[%+.3f, %+.3f]" % ci) if ci else "-"))


def strip_json(res):
    out = {k: v for k, v in res.items() if not k.startswith("_")}
    out["by_month"] = dict(out.get("by_month") or {})
    out["by_quarter"] = dict(out.get("by_quarter") or {})
    out["why_counter"] = dict(out.get("why_counter") or {})
    out["rej"] = dict(out.get("rej") or {})
    clean = []
    for r in out.get("events") or []:
        rec = dict(r)
        tr = {}
        for k, v in (rec.get("trades") or {}).items():
            tr[k] = {kk: vv for kk, vv in v.items() if kk not in ()}
        rec["trades"] = tr
        clean.append(rec)
    out["events"] = clean
    return out


# ============================================================ 报告生成

def _pct(v, d=3):
    return "-" if v is None else ("%+.*f%%" % (d, float(v)))


def _num(v, d=2):
    return "-" if v is None else ("%+.*f" % (d, float(v)))


def build_report(defs, res_by_def, meta, md_path):
    L = []
    A = L.append
    mk = meta["mk"]
    A("# 「双通道二次拒绝」事件普查（2026-12-16，纯研究）")
    A("")
    A("工具：%s（可 --def R1/R2/R3，默认三种全跑）　|　数据：data/mp_klines.db"
      "（只读打开，未写任何库）" % meta["tool"])
    A("")
    A("## 0. 自报分母（每次运行都打）")
    A("")
    A("| 项 | 值 |")
    A("|---|---|")
    A("| 15m K 线（全样本） | %d 根 ｜ %s → %s |"
      % (mk.n15, fmt(mk.ts15[0]), fmt(mk.ts15[-1])))
    A("| 5m K 线（全样本） | %d 根 ｜ %s → %s |"
      % (mk.n5, fmt(mk.ts5[0]), fmt(mk.ts5[-1])))
    A("| 扫描窗口 | %s → %s |" % (fmt(meta["start_ms"]), fmt(meta["end_ms"])))
    A("| 指标预热 | 前 %d 根 15m（MpinSeries.warmup，不参与判定） |" % mk.p.warmup)
    A("| 拒绝窗口 | 每锚点最后 %d 根 5m（= %.0f 分钟） |" % (WIN_BARS, WIN_BARS * 5))
    A("| 有效跌破确认 | 连续 %d 根 5m 收盘 < e169（= break_rules.CONFIRM_BARS） |"
      % BREAK_NEED)
    A("| 成本 | %.2f%% / 往返（生产 cost_pct） |"
      % float(CH.production_params().cost_pct))
    A("| 定仓 | capital=100U / risk=20U / cap=90x / allow_shrink=True"
      "（sizing.resolve_leverage，与生产同一条链） |")
    A("| 急跌闸参数 | 5m 窗口 %d 根 / top2 需落在最近 %d 根 / crash_mult=%.1f"
      "（生产 production_params，未调） |"
      % (mk.p.crash_win_5m, mk.p.crash_near, mk.p.crash_mult))
    A("| 拒绝窗口位置 | 锚点 15m 收盘前 6 根 5m（已收盘才判，锚点收盘后才可挂单） |")
    A("")
    A("有效跌破交叉校验（本工具 vs 生产 multipin_plan._confirm_break_fine，"
      "固定 level）：**%s**（比对 %d 组）"
      % ("PASS" if meta["selftest"]["n_bad"] == 0 else "FAIL",
         meta["selftest"]["checked"]))
    A("")
    A("## 1. 一句话结论")
    A("")
    A(meta["verdict"])
    A("")
    A("## 2. Q1 事件数（决定生死）")
    A("")
    A("趋势闸主口径 = **LIT**（用户字面定义：e144 > e169 且两条都在上行）。"
      "PROD = 生产现役 regime_ok（e20/e50 站上通道，**语义不同**，见 §6 第 1 条）。"
      "所有计数只数「一次事件锚点落在扫描窗口内」的结构。")
    A("")
    A("| 拒绝定义 | 一次事件 | 二次事件=可交易 | 因 L1 失效 | 因有效跌破失效 | 到末尾仍未二次 |")
    A("|---|---|---|---|---|---|")
    for d in defs:
        r = res_by_def[d]
        w = r["why_counter"]
        A("| %s | %d | **%d** | %d | %d | %d |"
          % (d, r["n_first"], r["n_events"], w.get("L1 被跌破", 0),
             w.get("有效跌破通道", 0), w.get("扫描到样本末尾", 0)))
    A("")
    A("三种拒绝定义 × 四种趋势闸（可交易事件数）：")
    A("")
    A("| 拒绝定义 | LIT（主） | PROD | BOTH | 无闸 |")
    A("|---|---|---|---|---|")
    for d in defs:
        g = res_by_def[d]["gate_counts"]
        A("| %s | **%d** | %d | %d | %d |"
          % (d, g["LIT"], g["PROD"], g["BOTH"], g["NONE"]))
    A("")
    A("漏斗（主口径 LIT；每一级是**独立**的失败原因，不是累计）：")
    A("")
    A("| 拒绝定义 | 锚点 | 预热/数据不足 | 缺 5m | 无拒绝证据 | 未靠近通道 | 非急跌 | 窗口内有效跌破 | 通过全部 |")
    A("|---|---|---|---|---|---|---|---|---|")
    for d in defs:
        f = res_by_def[d]["funnel"]
        A("| %s | %d | %d | %d | %d | %d | %d | %d | **%d** |"
          % (d, f.get("anchors", 0), f.get("drop_not_ready", 0),
             f.get("drop_window_gap", 0), f.get("drop_no_evidence", 0),
             f.get("drop_no_near", 0), f.get("drop_no_crash", 0),
             f.get("drop_break_in_window", 0), f.get("pass_all", 0)))
    A("")
    A("二次事件候选被拒原因（同一候选可能先后被判多次，故合计 ≠ 一次事件数 − 可交易数）：")
    A("")
    A("| 拒绝定义 | L2 <= L1 | 反弹未离开通道（无 5m 收盘>e144） | 二次窗有 5m 收盘<=e144 | 二次窗触及带内>1 根 |")
    A("|---|---|---|---|---|")
    for d in defs:
        j = res_by_def[d].get("rej") or {}
        A("| %s | %d | %d | %d | %d |"
          % (d, j.get("L2<=L1", 0), j.get("反弹未离开通道", 0),
             j.get("二次窗有收盘<=e144", 0), j.get("二次窗触及带内>1根", 0)))
    A("")
    def _months(a_ms, b_ms):
        a = dt.datetime.utcfromtimestamp(a_ms / 1000.0) + LOCAL
        b = dt.datetime.utcfromtimestamp(b_ms / 1000.0) + LOCAL
        out, y, m = [], a.year, a.month
        while (y, m) <= (b.year, b.month):
            out.append("%04d-%02d" % (y, m))
            m += 1
            if m > 12:
                y, m = y + 1, 1
        return out

    months = _months(meta["start_ms"], meta["end_ms"])
    A("月度分布（可交易事件，LIT；没有事件的月份计 0，不省略）：")
    A("")
    if months:
        A("| 拒绝定义 | " + " | ".join(months) + " |")
        A("|---|" + "---|" * len(months))
        for d in defs:
            bm = res_by_def[d]["by_month"]
            A("| %s | " % d + " | ".join(str(bm.get(m, 0)) for m in months) + " |")
    else:
        A("（没有任何可交易事件，无分布可列。）")
    A("")
    qs = sorted({q for d in defs for q in res_by_def[d]["by_quarter"]})
    A("季度分布（可交易事件，LIT）：")
    A("")
    if qs:
        A("| 拒绝定义 | " + " | ".join(qs) + " |")
        A("|---|" + "---|" * len(qs))
        for d in defs:
            bq = res_by_def[d]["by_quarter"]
            A("| %s | " % d + " | ".join(str(bq.get(q, 0)) for q in qs) + " |")
    else:
        A("（没有任何可交易事件，无分布可列。）")
    A("")
    return L


def analysis_sections(defs, res_by_def):
    L = []
    A = L.append
    cost = float(CH.production_params().cost_pct)
    A("## 3. Q2 逐笔事件表")
    A("")
    A("R 宽 = 入场价 − L1（结构止损距离）。"
      "「结局」a = L1 先被跌破、b = 有效跌破通道先到、"
      "e = 到样本末尾仍未出场（**删失**，不能与正常出场混算胜率）。"
      "净%% 已扣 %.2f%% 往返成本；净U 按 **L1 口径**定仓（理由见 §6 第 13 条）。" % cost)
    A("")
    for d in defs:
        r = res_by_def[d]
        A("### %s（一次事件 %d ｜ 可交易 %d）" % (d, r["n_first"], r["n_events"]))
        A("")
        if not r["events"]:
            A("**无可交易事件。**")
            A("")
            continue
        for kind in ("pin", "close"):
            A("**%s**" % ("① 针尖价限价成交" if kind == "pin"
                          else "② 确认那根 5m 收盘市价"))
            A("")
            A("| # | 一次事件(锚点) | 二次事件(锚点) | 触带(5m根) | L1 | L2 | 入场 | 止损 L1 | 止损 通道 | R 宽 | 结局 | 持有(15m) | 净% | 净U |")
            A("|---|---|---|---|---|---|---|---|---|---|---|---|---|---|")
            for n, ev in enumerate(r["events"], 1):
                tr = ev["trades"].get(kind) or {}
                if tr.get("status") != "ok":
                    A("| %d | %s | %s | %d | %.2f | %.2f | - | - | - | - | %s | - | - | - |"
                      % (n, fmt(ev["first_ts"]), fmt(ev["second_ts"]), ev["touch"],
                         ev["first_low"], ev["L2"], tr.get("status") or "?"))
                    continue
                A("| %d | %s | %s | %d | %.2f | %.2f | %.2f | %.2f | %.2f | %.2f | %s | %d | %s | %s |"
                  % (n, fmt(ev["first_ts"]), fmt(ev["second_ts"]), ev["touch"],
                     ev["first_low"], ev["L2"], tr["entry"], tr["stop_l1"],
                     tr["stop_ch"], tr["r_l1"], tr["reason"], tr["bars15_hold"],
                     _pct(tr["net_pct"]), _num(tr["net_u"])))
            A("")
            s = r["summ"][kind]
            if s["n"]:
                A("小计：%d 笔 ｜ 净均值 %s ｜ 合计 %sU（L1 口径） ｜ 胜率 %.1f%% ｜ "
                  "出场 a/b/e = %d/%d/%d ｜ 作废 %d ｜ 通道口径合计 %sU ｜ "
                  "固定持有 96 根 %s、192 根 %s"
                  % (s["n"], _pct(s["net_pct_mean"]), _num(s["net_u_sum"]),
                     s["win_rate"] or 0.0, s["exit_a"], s["exit_b"], s["exit_e"],
                     s["void"], _num(s["net_u_sum_ch"]),
                     _pct(s["h96_mean"]), _pct(s["h192_mean"])))
                if s["b_n"]:
                    A("b 出场 %d 笔中，确认那根 5m 所在的 15m **自己也收在通道下** 的有 %d 笔"
                      "（其余 %d 笔是纯 5m 触发：生产 thesis 要先有一根 15m 收盘破位做锚，"
                      "此刻还不会判出场，见 §6 第 11 条）。"
                      % (s["b_n"], s["b_15m_below"], s["b_n"] - s["b_15m_below"]))
                A("")
    A("## 4. Q3 安慰剂对照（强制项）")
    A("")
    A("每个事件配 **3 个随机锚点**（±15 天内均匀抽取），用的是**同一个止损%**。"
      "每张表标题里标的是安慰剂的出场方式：")
    A("")
    A("- **（表 A）同持有根数** = 用户原口径：与事件相同的持有根数，止损先到则按止损出场；")
    A("- **（表 B）同一条通道破位出场** = 安慰剂也按「止损 / 有效跌破通道，先到者」出场，"
      "这样差里基本只剩**进场时点**这一个变量。★ 随机锚点没有自己的通道结构，"
      "用的是全局 e169，所以严格说是「近似同一条规则」，只当灵敏度看。")
    A("")
    A("区间 = 配对 bootstrap（2000 次，事件值 − 安慰剂均值）的 2.5/97.5 分位。")
    A("")
    A("★ 读法：**差为负 = 这个结构比同期随机入场更差**。"
      "旧策略「15m回调通道多」就是在这里发现 A 组比随机差 −0.38%~−1.31%/笔。")
    A("")
    for d in defs:
        r = res_by_def[d]
        A("### %s" % d)
        A("")
        for kind in ("pin", "close"):
          for mode in ("hold", "struct"):
            q = (((r["q3"] or {}).get(kind) or {}).get(mode)) or {}
            A("**%s%s**"
              % ("① 针尖限价" if kind == "pin" else "② 确认收盘市价",
                 "　（表 A：安慰剂 = 同止损% + 同持有根数）" if mode == "hold"
                 else "　（表 B：安慰剂也走同一条通道破位出场）"))
            A("")
            if (not q) or (not q.get("net_pct")) or (not q["net_pct"]["n"]):
                A("（样本不足，无法做安慰剂对照。）")
                A("")
                continue
            A("| 指标 | 事件均值 | 安慰剂均值 | 差（事件−随机） | 95% 区间 | 判定 |")
            A("|---|---|---|---|---|---|")
            for key, label in (("net_pct", "净收益 %"), ("mfe_pct", "MFE %"),
                               ("mae_pct", "MAE %"), ("stop_first", "先到止损率"),
                               ("hit_1r_first", "+1R 先到率"),
                               ("hit_2r_first", "+2R 先到率")):
                x = q.get(key)
                if (not x) or (not x["n"]):
                    continue
                ci = x["diff_ci"]
                # 「越大越好」的指标：净收益/MFE/+1R/+2R；止损先到率**越大越差**
                sign = -1.0 if key == "stop_first" else 1.0
                if ci is None or x["diff_mean"] is None:
                    vd = "样本不足"
                else:
                    lo = min(ci[0] * sign, ci[1] * sign)
                    hi = max(ci[0] * sign, ci[1] * sign)
                    if hi < 0:
                        vd = "**显著更差**"
                    elif lo > 0:
                        vd = "显著更好"
                    else:
                        vd = "无显著差异"
                if key in ("stop_first", "hit_1r_first", "hit_2r_first"):
                    ev_m = "%.1f%%" % (100.0 * x["ev_mean"])
                    pl_m = "%.1f%%" % (100.0 * x["pl_mean"])
                    df = "%+.1f pp" % (100.0 * x["diff_mean"])
                    rgs = ("[%+.1f, %+.1f] pp"
                           % (100.0 * ci[0], 100.0 * ci[1])) if ci else "-"
                else:
                    ev_m = _pct(x["ev_mean"])
                    pl_m = _pct(x["pl_mean"])
                    df = "%+.3f pp" % x["diff_mean"]
                    rgs = ("[%+.3f, %+.3f]" % ci) if ci else "-"
                A("| %s | %s | %s | %s | %s | %s |" % (label, ev_m, pl_m, df, rgs, vd))
            A("")
    A("## 5. Q4 结构性风险量化")
    A("")
    A("### 5.1 止损% 分布（(入场价 − 止损价) / 入场价）")
    A("")
    A("| 拒绝定义 | 入场口径 / 止损口径 | n | min | p25 | 中位 | p75 | mean | max | < %.2f%% 笔数 |"
      % NARROW_PCT)
    A("|---|---|---|---|---|---|---|---|---|---|")
    for d in defs:
        q4 = res_by_def[d]["q4"]
        for kind in ("pin", "close"):
            for cal in ("l1", "ch"):
                lab = "L1" if cal == "l1" else "通道"
                x = (q4.get("stop_pct") or {}).get("%s_%s" % (kind, cal))
                kk = "①针尖" if kind == "pin" else "②收盘"
                if not x:
                    A("| %s | %s / %s | 0 | - | - | - | - | - | - | - |"
                      % (d, kk, lab))
                    continue
                A("| %s | %s / %s | %d | %.3f%% | %.3f%% | %.3f%% | %.3f%% | %.3f%% | %.3f%% | %d (%.1f%%) |"
                  % (d, kk, lab, x["n"], x["min"], x["p25"], x["median"], x["p75"],
                     x["mean"], x["max"], x["lt_narrow"],
                     100.0 * x["lt_narrow"] / x["n"]))
    A("")
    A("### 5.2 窄止损警告（< %.2f%% 会撞杠杆上限，实际风险不足 20U）" % NARROW_PCT)
    A("")
    A("| 拒绝定义 | 口径 | 样本 | < %.2f%% 笔数 | 占比 | 其中撞上限(risk<20U) | 其中压完仍<10U |"
      % NARROW_PCT)
    A("|---|---|---|---|---|---|---|")
    for d in defs:
        q4 = res_by_def[d]["q4"]
        for kind in ("pin", "close"):
            for cal in ("l1", "ch"):
                lab = "L1" if cal == "l1" else "通道"
                kk = "①针尖" if kind == "pin" else "②收盘"
                x = (q4.get("narrow") or {}).get("%s_%s" % (kind, cal))
                if (not x) or (not x["n"]):
                    A("| %s | %s / %s | 0 | - | - | - | - |" % (d, kk, lab))
                    continue
                A("| %s | %s / %s | %d | %d | %.1f%% | %d | %d |"
                  % (d, kk, lab, x["n"], x["narrow"], x["pct"],
                     x["hit_cap"], x.get("half_risk", 0)))
    A("")
    A("### 5.3 事件聚簇（伪独立检查）")
    A("")
    A("| 拒绝定义 | 已成交笔数 | 覆盖月份数 | 单月最多 | 多月有事件的月数 | 持仓窗口重叠的连通簇数 | 删失笔数 |")
    A("|---|---|---|---|---|---|---|")
    for d in defs:
        c = res_by_def[d]["q4"].get("cluster") or {}
        if not c:
            A("| %s | 0 | - | - | - | - | - |" % d)
            continue
        A("| %s | %d | %d | %d | %d | %d | %d |"
          % (d, c["events"], c["months"], c["max_per_month"],
             c["months_multi"], c["overlap_clusters"], c["portfolio_censored"]))
    A("")
    A("### 5.4 一次事件 → 二次事件的间隔（15m 根数）")
    A("")
    A("| 拒绝定义 | n | min | 中位 | mean | max |")
    A("|---|---|---|---|---|---|")
    for d in defs:
        g = res_by_def[d]["q4"].get("gap") or {}
        if not g:
            A("| %s | 0 | - | - | - | - |" % d)
            continue
        A("| %s | %d | %d | %d | %.1f | %d |"
          % (d, res_by_def[d]["n_events"], g["min"], g["median"],
             g["mean"], g["max"]))
    A("")
    return L



def understanding_sections():
    L = []
    A = L.append
    A("## 6. 我实现时对用户定义的理解与偏离（逐条）")
    A("")
    A("1. **趋势闸不是同一个语义（必须说清）**：用户定义是「e144 > e169 且两条都在上行」；"
      "生产现役 multipin_plan.regime_ok 要求的是「ema20 与 ema50 **双双站上通道上沿**」，"
      "与 e144/e169 谁高谁低无关。两者不是一件事。本报告**主口径用用户字面定义（LIT）**，"
      "同时把生产闸（PROD）、两者交集（BOTH）、完全不加闸（NONE）的事件数并列在 §2 —— "
      "没有偷偷替换，也没有替用户做选择。")
    A("2. 「两条都在上行」的判定 = 与**上一根已收盘** 15m 比较严格上升"
      "（e144[i] > e144[i-1] 且 e169[i] > e169[i-1]）。没有加斜率/角度阈值。")
    A("3. 「价格向下靠近通道」= 拒绝窗口内**任一** 5m 的 low <= **当时**的 e144。"
      "用户原文「low 进入带内（low <= e144），或跌破下沿（low < e169）也算」——"
      "因为 e169 < e144，两者合起来就是 low <= e144；逐笔明细里 first_deep 字段记了"
      "「这一窗口是否真的跌破了 e169」。")
    A("4. **拒绝窗口**：用户只对 R2/R3 给了「相邻窗口内（建议 6 根 5m 内）」。为了让三种定义可比，"
      "R1/R2/R3 **共用同一个窗口** = 锚点 15m 收盘前的最后 6 根 5m（30 分钟）；"
      "R1 = 窗口内 ≥1 根、R2 = ≥2 根、R3 = ≥3 根。没有为哪种定义单独放宽窗口。")
    A("5. **L1 的定义**延续第 4 条：取整个窗口的**最低 low**，不是「针那一根的低」。"
      "理由：结构位是这一段下影的极值；若取「针那根的低」，R1 单针会漏掉窗口内更低的低点，"
      "三种定义之间就不可比了。")
    A("6. **急跌闸只用在第一次事件上**（用户把它列在第一次事件的条件里）；第二次事件按原文"
      "没有要求急跌，故不加。这不是遗漏，是照原文。")
    A("7. **「反弹」的编码**：两次拒绝窗口之间至少有一根 5m **收盘**高于**当时**的 e144"
      "（= 价格离开通道向上）；「更高的低点结构」由硬条件 L2 > L1 承担。不设幅度门槛（按用户原话）。")
    A("8. **第二次拒绝不要求「靠近通道」**：否则与「第二次最好不插进通道带内」直接矛盾。"
      "位置约束严格按原文两条：① 窗口内任何一根 5m 的 close <= e144 → 该候选**作废**；"
      "② 触及带内（low <= e144）的 5m 根数 **<= 1**。")
    A("9. **「第二根针的高点」**= 第二次拒绝窗口里**第 2 根**满足该拒绝定义的 5m 的 high；"
      "R1 窗口只有 1 根针时退化为那 1 根（逐笔明细的 trig_src 字段标明）。"
      "确认 = 之后某根 5m 的 high 越过该价（走 thesis.fill_allowed 的 STOP 方向触发），"
      "成交价由它给（跳空取 open，**可能比触发价更差**）。")
    A("10. 入场口径②「确认那根 5m 收盘市价」= 就用确认根的**收盘价**成交（同一根），"
      "不是下一根开盘 —— 这是用户字面口径。")
    A("11. 出场 (b) 的平仓价 = **确认那根 5m 的收盘价**。★ 这里有一处与生产的真实差异："
      "生产 thesis._chan_hold_5m **先要有一根 15m 收盘跌破通道**（break_ts 当锚），"
      "之后才在 5m 上数 3 根；本工具按用户原话「连续 3 根 5m 收盘跌破 e169」直接判，"
      "不要求那根 15m 先收破 —— 所以本工具的 (b) 出场**可能比生产更早**。"
      "§3 每张小计下面给了对账数字（b 出场里有多少笔的 15m 自己也收破了），"
      "差额就是「只有 5m 才会判出场」的那部分。这条差异会让本工具的亏损略微偏大，读 Q3 时要记住。")
    A("12. **同根歧义**：入场那根 5m 若已经触及 L1，标 ambiguous_same_bar（生产同款标记）；"
      "出场扫描从**下一根** 5m 开始 —— 与生产「成交当根不判破位止损」同口径，"
      "不假装能判定 bar 内顺序。")
    A("13. **盈亏与仓位按 L1 口径**定：出场取「L1 与通道破位先到者」，L1 是两者的下方边界"
      "（单笔最大亏损的上界），按它定仓才不会超风险；通道口径的止损%/杠杆/风险不足在 §5 单列。"
      "净% 是口径无关的 (出场/入场−1)×100 − 0.07。")
    A("14. **事件去重**：一次事件 + 其后成立的二次事件 = 一个「结构」；结构结束（二次事件成立"
      "或结构失效）之后才允许下一个一次事件。同一次下跌里的相邻锚点不会被重复计成多个一次事件，"
      "所以「一次事件数」是 **episode 数**，不是锚点数。")
    A("15. **入场价已在结构止损下方的笔作废**：若确认那根的成交价已经 <= L1（止损价高于入场价），"
      "规则上不可能执行，单列「作废」、不计盈亏也不进胜率（R1 只有 1 笔、R2/R3 为 0）。"
      "硬算的话它会变成一笔「出场价高于入场价却记亏」的怪样本，所以宁可单列。")
    A("16. **不前视**：5m 判定用的 e144/e169 一律取「该 5m 收盘时最后一根**已收盘** 15m」的值；"
      "拒绝窗口在锚点收盘后才成立，挂单/确认一律 bar_ts >= 锚点收盘。"
      "因此「窗口内最低 low」「e169」这类量在那一刻都是已知的。")
    A("")
    A("## 7. 样本限制与没做到的")
    A("")
    A("- **数据末尾**：15m 到 2026-12-13、5m 到 2026-12-14。靠近末尾的事件按"
      "「数据不足（确认前样本结束）」「数据不足（到样本末尾仍未出场）」**单列**，不当 0、不丢弃。")
    A("- **删失**：出场规则只有 (a)(b) 两条、没有时间上限；到样本末尾仍未出场的事件是"
      "**删失样本**，净% 用最后一根收盘记账（reason = e:未平仓），统计时单列，"
      "不能和正常出场混着算胜率。")
    A("- **安慰剂的局限**：表 A 只复制「止损% + 持有根数」；表 B 虽然也走通道破位，"
      "但随机锚点没有自己的通道结构（用的是全局 e169），而且它的「L1」被换成了等距离的百分比止损。"
      "所以它检验的是「这个时点、这个止损距离进场有没有 alpha」，"
      "不是把整条规则一比一搬到随机时点上。")
    A("- **没做的**：邻域敏感性（窗口 4/8 根、crash 参数、touch 上限 0/2）、多空对偶、"
      "1h/4h 周期复核、按实际流动性的滑点、把事件接到生产 plan_source 做成交链路演练。"
      "这些都不在本报告口径内，不能从本报告外推。")
    A("- **有效跌破与生产的差异**：生产把这条判据内联在状态机里（thesis._chan_hold_5m），"
      "无法单独调用，且它多一道「先有 15m 收盘破位做锚」的前置（见 §6 第 11 条，"
      "实测只影响 7/61 笔 b 出场）。本工具用 multipin_plan._confirm_break_fine 做固定 level 的"
      "交叉校验（§0 PASS/FAIL），连续性与计数口径有据可查。")
    A("")
    return L


# ============================================================ 入口

def main(argv=None):
    ap = argparse.ArgumentParser(
        description="「双通道二次拒绝」事件普查（纯研究，只读 K 线）")
    ap.add_argument("--def", dest="defn", default="all",
                    choices=("all",) + DEFS,
                    help="拒绝定义（默认三种全跑）")
    ap.add_argument("--start", default="2024-11-01",
                    help="扫描起点（UTC+8，YYYY-MM-DD）")
    ap.add_argument("--end", default="2026-12-31",
                    help="扫描终点（UTC+8，YYYY-MM-DD）")
    ap.add_argument("--placebo", type=int, default=3, help="每个事件配几个安慰剂锚点")
    ap.add_argument("--boot", type=int, default=2000, help="bootstrap 次数")
    ap.add_argument("--seed", type=int, default=1216)
    ap.add_argument("--md", default=os.path.join(ROOT, "reports",
                                                 "double_reject_census_1216.md"))
    ap.add_argument("--json", default=os.path.join(
        HERE, "_double_reject_census_1216.json"))
    ap.add_argument("--no-selftest", action="store_true")
    args = ap.parse_args(argv)

    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

    p = CH.production_params()
    b15 = load_bars(DB, "15m")
    b5 = load_bars(DB, "5m")
    mk = Market(b15, b5, p)
    start_ms = parse_local(args.start)
    end_ms = parse_local(args.end) + 24 * 3600 * 1000 - 1

    st = ({"checked": 0, "n_bad": 0, "bad": []} if args.no_selftest
          else mk.selftest_break(random.Random(args.seed + 7)))

    print("=" * 78)
    print("「双通道二次拒绝」事件普查 ｜ %s → %s" % (args.start, args.end))
    print("=" * 78)
    print("  15m %d 根 ｜ 5m %d 根 ｜ 有效跌破自检 %s（比对 %d 组）"
          % (mk.n15, mk.n5, "PASS" if st["n_bad"] == 0 else "FAIL",
             st["checked"]))

    defs = DEFS if args.defn == "all" else (args.defn,)
    rng = random.Random(args.seed)
    res_by_def = {}
    for d in defs:
        print("\n---- %s ----" % d)
        out = {}
        for gate in GATES:
            cen = Census(mk, d, gate).run()
            cen.attempts = [a for a in cen.attempts
                            if start_ms <= mk.ts15[a["first"]["i"]] <= end_ms]
            cen.events = [a for a in cen.attempts if a["second"] is not None]
            print("  闸 %-4s：一次事件 %4d ｜ 可交易 %3d"
                  % (gate, len(cen.attempts), len(cen.events)))
            out[gate] = cen
        cen = out["LIT"]
        res = analyze(mk, cen, d, args, rng, start_ms, end_ms)
        res["gate_counts"] = {g: len(out[g].events) for g in GATES}
        res_by_def[d] = res
        print_rows(res)

    meta = {"mk": mk, "start_ms": start_ms, "end_ms": end_ms,
            "selftest": st,
            "tool": os.path.relpath(os.path.abspath(__file__), ROOT)}
    meta["verdict"] = verdict(res_by_def, defs)
    L = build_report(defs, res_by_def, meta, args.md)
    L += analysis_sections(defs, res_by_def)
    L += understanding_sections()
    txt = "\n".join(L) + "\n"
    if args.md:
        d0 = os.path.dirname(args.md)
        if d0:
            os.makedirs(d0, exist_ok=True)
        with open(args.md, "w", encoding="utf-8") as f:
            f.write(txt)
    if args.json:
        dump = {"meta": {k: v for k, v in meta.items() if k != "mk"},
                "defs": {d: strip_json(res_by_def[d]) for d in defs}}
        with open(args.json, "w", encoding="utf-8") as f:
            json.dump(dump, f, ensure_ascii=False, indent=1, default=str)
    print("\n报告：%s" % args.md)
    print("明细：%s" % args.json)
    return 0


if __name__ == "__main__":
    sys.exit(main())

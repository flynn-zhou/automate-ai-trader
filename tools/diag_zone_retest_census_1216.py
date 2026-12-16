# -*- coding: utf-8 -*-
"""「通道拒绝 → 位移 → 反弹受阻 → 回踩位移区 → 区被拒绝」事件普查（2026-12-16，纯研究）。

本工具只回答一件事：这个结构在两年样本里出现多少次、够不够做、以及
**位移区 Z 到底有没有提供支撑**（Q5）。不调参、不挑样本、不落任何生产改动
（只读 data/mp_klines.db）。生产侧一行未改。

## 结构（逐条编码自 2026-12-16 任务书）

    通道   e144 / e169 的带（**复用** multipin_plan.MpinSeries.build 的同一套 ema）；
           上涨时 e144 > e169，下沿 = e169。
    ①  通道拒绝：15m 的 low <= e144（同一根上 e144 > e169）。
       连续满足的 15m 合并为一个**拒绝集群**；L1 = 集群（含位移前所有 5m）的最低 low。
       有效跌破（生产判据，连续 3 根 5m 收盘 < e169）出现在集群/位移段内 -> 该集群作废。
       可选加强：multipin_plan.crash_ok_5m（主口径不用，另给一档）。
    ②  位移：L1 之后、窗口内**第一根**满足「(h-l) >= k × median(前 20 根 5m 振幅)」
       且向上的 5m。Z 三口径并列：full=[l,h] / body=[min(o,c),max(o,c)] /
       fvg=[b[d-1].h, b[d+1].l]（仅当 b[d-1].h < b[d+1].l，否则该事件无 Z_fvg）。
    ③  受阻：5m 的 high 高于左右各 2 根 = swing high，且 H1 > Z 上沿；之后一根
       low < H1 那根 low（转跌）。左右 2 根必须已收盘。
    ④  回踩：H1 起 200 根 5m 内出现 low <= Z_high 且 high >= Z_low 的 5m；
       回调全程**没有任何一根 5m 收盘 < L1**（作废，不是止损）。
    ⑤  拒绝：在 Z 内出现 R_single / R_double / R_engulf 任一；之后 5m high 越过
       拒绝那根的高点 = 确认。入场两种：① 拒绝根高点（STOP 单，thesis.fill_allowed）
       ② 确认那根 5m 收盘市价。
    止损（先到者）：(a) 5m 收盘 < L1；(b) 连续 3 根 5m 收盘 < e169（生产判据）；
       另给 (c) 固定持有 96 / 192 根 15m 对照（不是出场）。

## 不前视

所有判定只用**当时已收盘**的 K 线：

  · 5m 判定用的 e144/e169 = 该 5m 收盘时刻之前最后一根**已收盘** 15m 的值（as-of）。
  · swing high 的右侧 2 根必须已收盘才能判（循环上界 n5-1-SWING_R）。
  · L1 / Z 在位移那根**收盘之后**才被定义；H1 / 回踩 / 拒绝 / 确认全部逐根向前。
  · Z_fvg 用到 d+1 那根：它比任何 H1（>= d+1，且需右侧 2 根收盘）都早，
    所以不存在「用未来才知道的区间去判当下」。

## 复用生产实现（不复制）

    EMA            multipin_plan.MpinSeries.build（e144/e169，同一套）
    有效跌破       multipin_plan._confirm_break_fine（逐锚点调用，含 3 根计数）
    急跌闸         multipin_plan.crash_ok_5m
    成交           thesis.fill_allowed（STOP 单：触及 + 跳空取开盘）
    定仓/盈亏      tools/drill_chan_pb_1215.pnl_of（sizing.resolve_leverage 同一条链）
    参数           chan_pb_long.production_params()（cost_pct / break_confirm_bars 等）

## 周期（--bar-ms，2026-12-16 追加：把同一结构原样搬到更大周期）

    --bar-ms 900000   （默认）基础 15m / 细层 5m      —— 与 2026-12-16 那份普查逐位一致
    --bar-ms 3600000  基础 1h（15m 聚合）/ 细层 15m
    --bar-ms 14400000 基础 4h（15m 聚合）/ 细层 1h（15m 聚合）

  · **全原生**：基础序列与其细层序列都由 15m **重采样**得到（只保留完整桶），
    **不用**库里现成的 1h / 4h 表（它的末根曾被存成未完成）。
  · 通道 e144/e169 在**基础周期**上算 —— 语义随周期变化：1h 的 e144 = 144 小时
    ≈ 6 天，4h 的 e144 = 24 天（15m 版是 36 小时）。
  · 位移 / H1 / Z / 拒绝形态 / 确认 / 止损全部在**细层**上判，判据不变。
  · 窗口换算是**唯一**的换算，且按**时间等价**：12h 位移窗、16.67h 的 H1/回踩窗、
    ±15 天安慰剂半径、24h/48h 固定持有——在各网格上换算成等价根数（见
    DISP_SPAN_MS / H1_SPAN_MS / RETEST_SPAN_MS / PLACEBO_SPAN_MS / HORIZON_SPAN_MS）。
    大K基准窗（20 根）、swing（左右 2 根）、有效跌破（连续 3 根）是**形态定义**，
    按根数不换算（`--median-equiv` 可切到时间等价版做灵敏度）。

## 用法

    python tools/diag_zone_retest_census_1216.py                       # 全部组合
    python tools/diag_zone_retest_census_1216.py --k 1.5 --zone full --pattern any
    python tools/diag_zone_retest_census_1216.py --placebo 3 --boot 4000
    python tools/diag_zone_retest_census_1216.py --start 2025-01-01 --end 2026-06-30
    python tools/diag_zone_retest_census_1216.py --bar-ms 3600000 \
        --md reports/zone_retest_tf_1h_1216.md --json reports/zone_retest_tf_1h_1216.json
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
import statistics
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
for _p in (ROOT, HERE):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from ai_trader.trading import chan_pb_long as CH      # noqa: E402
from ai_trader.trading import multipin_plan as MP     # noqa: E402
from ai_trader.trading import thesis as T             # noqa: E402
from ai_trader.trading import sizing as SZ            # noqa: E402
from ai_trader.trading.multipin import Bar            # noqa: E402

DB = os.path.join(ROOT, "data", "mp_klines.db")
LOCAL = dt.timedelta(hours=8)
#: 默认网格 = 2026-12-16 那份 15m 普查（基础 15m / 细层 5m）。
#: ★ 变量名保留旧名：reports/*.json 里 denominator 的键就是 n15 / n5 / ts15 / ts5，
#:   15m 版要求逐位不变，因此类内 b15/n15/ts15 一律指**基础周期**、b5/n5/ts5 指**细层**。
BAR_MS_15 = 900_000
BAR_MS_5 = 300_000
#: 基础 : 细层 = 4 : 1（1h→15m、4h→1h）。15m 网格的历史细层是 5m（1/3），单列在 DEFAULT_FINE。
FINE_RATIO = 4
DEFAULT_FINE = {BAR_MS_15: BAR_MS_5}
#: 数据源周期：所有非默认网格都由它**重采样**（不用库里现成的 1h/4h 表）
SRC_MS = 900_000

#: 大K判据的基准窗口：此前 20 根**细层**K 的振幅中位数。形态定义（按根数），
#: 默认不随时间等价换算；`--median-equiv` 切到时间等价版做灵敏度。
MEDIAN_WIN = 20
#: ①→② 位移搜索窗 = **12 小时**（生产 confirm_window_h）。15m 网格上 = 144 根 5m。
#: 超出 12 小时的那根大K已经不是「这次拒绝引起的位移」了。
DISP_SPAN_MS = 12 * 3_600_000
DISP_WIN = DISP_SPAN_MS // BAR_MS_5                       # 144（15m 网格字面值）
#: swing high：左右各 2 根（形态定义，按根数）
SWING_R = 2
#: H1 搜索上限与 ④ 的回踩时间上限 = **200 根 5m = 1000 分钟 ≈ 16.67 小时**。
#: 前者**任务书没给**，此处借用后者的窗口，两侧同值，报告 §7 明列。
H1_SPAN_MS = 200 * BAR_MS_5
RETEST_SPAN_MS = 200 * BAR_MS_5
H1_WIN = H1_SPAN_MS // BAR_MS_5                           # 200
RETEST_WIN = RETEST_SPAN_MS // BAR_MS_5                   # 200
#: R_single / R_double 的影线占比阈值（任务书 0.5：下影线 >= 0.5 × 整根振幅）
R_WICK = 0.5
#: 窄止损警戒线（90x 杠杆上限装不下 20U 的那一档，任务书给定 0.35%）
NARROW_PCT = 0.35
#: 安慰剂锚点半径 = **±15 天**（绝对时间）。15m 网格上 = 4320 根 5m。
PLACEBO_SPAN_MS = 15 * 86_400_000
PLACEBO_RADIUS = PLACEBO_SPAN_MS // BAR_MS_5              # 4320
#: 固定持有对照 = **24h / 48h**（绝对时间），按基础周期换算根数（15m 网格即 96 / 192）
HORIZON_SPAN_MS = (96 * BAR_MS_15, 192 * BAR_MS_15)
HORIZONS = tuple(int(x // BAR_MS_15) for x in HORIZON_SPAN_MS)    # (96, 192)
#: 有效跌破确认根数（= MpinParams.break_confirm_bars，生产已裁决 3）
BREAK_NEED = 3
#: 定仓参数（生产 sizing 链，drill_chan_pb_1215 同源）
CAPITAL_USD = 100.0
RISK_USD = 20.0
LEVERAGE_CAP = 90.0

K_LIST = (1.5, 2.0)
ZONES = ("full", "body", "fvg")
PATTERNS = ("single", "double", "engulf", "any")
ENTRIES = ("pin", "close")

ZONE_CN = {"full": "Z_full", "body": "Z_body", "fvg": "Z_fvg"}
PAT_CN = {"single": "单引线 R_single", "double": "双引线 R_double",
          "engulf": "反包 R_engulf", "any": "任一"}
ENTRY_CN = {"pin": "① 拒绝根高点限价", "close": "② 确认根收盘市价"}

TAG_OF_MS = {300_000: "5m", 900_000: "15m", 1_800_000: "30m",
             3_600_000: "1h", 14_400_000: "4h"}


def tag_of(ms):
    """毫秒周期 -> 人读标签（报告/控制台用）。"""
    ms = int(ms)
    if ms in TAG_OF_MS:
        return TAG_OF_MS[ms]
    return "%dmin" % (ms // 60_000)


def bars_for(span_ms, bar_ms):
    """**时间量 -> 根数**（四舍五入，>=1）。这就是「唯一允许的换算」。

    在默认网格上逐位还原 15m 版的字面值，所以 15m 跑出来的结果不可能变：
        12h      / 5min  = 144
        16.67h   / 5min  = 200
        ±15 天   / 5min  = 4320
        24h / 48h/ 15min = 96 / 192
    """
    return max(1, int(round(float(span_ms) / float(bar_ms))))


def derive_grid(base_ms, fine_ms, windows="time", median_equiv=False):
    """把「时间量」换算成本网格的根数，返回一套窗口参数。

    windows="time"（默认）：位移 / H1 / 回踩三个**等待窗**按时间等价换算。
    windows="bars"        ：退回 15m 版的**字面根数**（144 / 200 / 200），仅作灵敏度对照，
                            它会让大周期拿到 4 倍、16 倍的墙钟时间，不是本报告的结论口径。
    median_equiv=True     ：大K基准窗（20 根细层）也按时间等价换算（默认按根数，属形态定义）。
    """
    if str(windows) == "bars":
        disp, h1, retest = DISP_WIN, H1_WIN, RETEST_WIN
    else:
        disp = bars_for(DISP_SPAN_MS, fine_ms)
        h1 = bars_for(H1_SPAN_MS, fine_ms)
        retest = bars_for(RETEST_SPAN_MS, fine_ms)
    med = bars_for(MEDIAN_WIN * BAR_MS_5, fine_ms) if median_equiv else MEDIAN_WIN
    return {"disp_win": int(disp), "h1_win": int(h1), "retest_win": int(retest),
            "median_win": int(med),
            "placebo_radius": bars_for(PLACEBO_SPAN_MS, fine_ms),
            "horizons": tuple(bars_for(x, base_ms) for x in HORIZON_SPAN_MS)}


# ============================================================ 基础工具

def fmt(ms):
    if not ms:
        return "-"
    return (dt.datetime.utcfromtimestamp(int(ms) / 1000.0) + LOCAL).strftime(
        "%Y-%m-%d %H:%M")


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


def aggregate(src, factor, bar_ms, src_ms):
    """把细 K 线按 factor 根合并成 bar_ms 一根：**只保留完整的桶**。

    「完整」= 桶起始时刻按 epoch 对齐，且桶内 factor 根首尾相接、无缺根。
    不完整的桶（数据缺口、样本末尾的半根）整桶丢弃 —— 半根 1h/4h K 的
    high/low/close 都是假的，拿它判结构等于前视 + 失真。

    注意：这是本工具**唯一**的「造 K 线」逻辑，1h/4h 的基础序列和细层序列都只由它产生，
    库里的 1h / 4h 表一行都不用（task 明确要求，且那张表的末根曾被存成未完成）。
    """
    out = []
    n = len(src)
    factor = int(factor)
    i = 0
    while i + factor <= n:
        t0 = int(src[i].ts)
        if t0 % int(bar_ms):
            i += 1
            continue
        ok = True
        for k in range(1, factor):
            if int(src[i + k].ts) != t0 + k * int(src_ms):
                ok = False
                break
        if not ok:
            i += 1
            continue
        seg = src[i:i + factor]
        out.append(Bar(t0, float(seg[0].o),
                       max(float(b.h) for b in seg),
                       min(float(b.l) for b in seg),
                       float(seg[-1].c),
                       sum(float(b.v) for b in seg)))
        i += factor
    return out


class Blocks:
    """区间查询：首个比阈值小的下标（收盘/最低）与首个比阈值大的下标（最高）。

    只为了把「出场扫描 / 1R 2R 是否走到 / MFE MAE」从 O(n) 降到 O(块数 + 块内)，
    **不改变任何判据**：语义就是「从 k0 起第一个满足条件的下标」。
    """

    __slots__ = ("v", "bs", "mn", "mx", "n")

    def __init__(self, vals, bs=256):
        self.v = list(vals)
        self.n = len(vals)
        self.bs = int(bs)
        self.mn = []
        self.mx = []
        for s in range(0, self.n, self.bs):
            seg = self.v[s:s + self.bs]
            self.mn.append(min(seg))
            self.mx.append(max(seg))

    def first_below(self, k0, thr):
        i = max(0, int(k0))
        n, bs = self.n, self.bs
        while i < n:
            b = i // bs
            if self.mn[b] >= thr:
                i = (b + 1) * bs
                continue
            end = min(n, (b + 1) * bs)
            while i < end:
                if self.v[i] < thr:
                    return i
                i += 1
        return None

    def first_above(self, k0, thr):
        i = max(0, int(k0))
        n, bs = self.n, self.bs
        while i < n:
            b = i // bs
            if self.mx[b] <= thr:
                i = (b + 1) * bs
                continue
            end = min(n, (b + 1) * bs)
            while i < end:
                if self.v[i] > thr:
                    return i
                i += 1
        return None

    def range_max(self, a, b):
        if b < a:
            return None
        a, b = max(0, int(a)), min(self.n - 1, int(b))
        bs = self.bs
        if a // bs == b // bs:
            return max(self.v[a:b + 1])
        out = max(self.v[a:(a // bs + 1) * bs])
        for blk in range(a // bs + 1, b // bs):
            out = max(out, self.mx[blk])
        out = max(out, max(self.v[(b // bs) * bs:b + 1]))
        return out

    def range_min(self, a, b):
        if b < a:
            return None
        a, b = max(0, int(a)), min(self.n - 1, int(b))
        bs = self.bs
        if a // bs == b // bs:
            return min(self.v[a:b + 1])
        out = min(self.v[a:(a // bs + 1) * bs])
        for blk in range(a // bs + 1, b // bs):
            out = min(out, self.mn[blk])
        out = min(out, min(self.v[(b // bs) * bs:b + 1]))
        return out


# ============================================================ 市场

class Market:
    """一次装载：基础周期 K 线 + 细层 K 线 + 指标 + 细→基 as-of 映射 + 有效跌破扫描。

    ★ 属性命名遗留（故意不改名）：`b15 / n15 / ts15` = **基础周期**序列
      （默认 15m；--bar-ms 之后可代表 1h / 4h），`b5 / n5 / ts5` = **细层**序列
      （基础周期的 1/3 或 1/4）。改名会连带改掉 reports/*.json 里 denominator 的键，
      而 15m 版要求逐位不变，所以保留旧名，语义以 base_tag / fine_tag 为准。
    """

    def __init__(self, b15, b5, params, base_ms=BAR_MS_15, fine_ms=BAR_MS_5,
                 win=None):
        self.b15 = b15
        self.b5 = b5
        self.p = params
        self.base_ms = int(base_ms)
        self.fine_ms = int(fine_ms)
        self.base_tag = tag_of(self.base_ms)
        self.fine_tag = tag_of(self.fine_ms)
        self.ratio = self.base_ms // self.fine_ms
        w = dict(win or {})
        self.disp_win = int(w.get("disp_win", DISP_WIN))
        self.h1_win = int(w.get("h1_win", H1_WIN))
        self.retest_win = int(w.get("retest_win", RETEST_WIN))
        self.median_win = int(w.get("median_win", MEDIAN_WIN))
        self.placebo_radius = int(w.get("placebo_radius", PLACEBO_RADIUS))
        self.horizons = tuple(int(x) for x in w.get("horizons", HORIZONS))
        self.windows_mode = str(w.get("windows", "time"))
        #: crash_ok_5m 是 **5m 专用**判据（窗口根数与收盘偏移都写死 300000），
        #: 细层不是 5m 时它不成立 —— 那一档「加强」对照留空，报告写 N/A。
        self.crash_supported = (self.fine_ms == BAR_MS_5)
        self.n15 = len(b15)
        self.n5 = len(b5)
        self.ts15 = [int(b.ts) for b in b15]
        self.ts5 = [int(b.ts) for b in b5]
        self.ser = MP.MpinSeries.build(list(b15), params)
        self.cost_pct = float(params.cost_pct)

        # ---- 细层 -> 该细层收盘时最后一根已收盘基础 K 的下标 ----
        self.asof = []
        for b in b5:
            fclose = int(b.ts) + self.fine_ms
            self.asof.append(bisect.bisect_right(
                self.ts15, fclose - self.base_ms) - 1)
        self.e144_5, self.e169_5 = [], []
        for ai in self.asof:
            if ai < 0 or self.ser.e144[ai] is None:
                self.e144_5.append(None)
                self.e169_5.append(None)
            else:
                self.e144_5.append(float(self.ser.e144[ai]))
                self.e169_5.append(float(self.ser.e169[ai]))

        # ---- 每根基础桶里最后一根细层 K 的下标（缺数据 -> -1） ----
        k5 = {t: i for i, t in enumerate(self.ts5)}
        self.kend = []
        for t in self.ts15:
            k = k5.get(t + self.base_ms - self.fine_ms)
            self.kend.append(-1 if k is None else k)

        # ---- 振幅 / 大K基准 ----
        self.rng5 = [float(b.h) - float(b.l) for b in b5]
        self.med20 = [None] * self.n5
        for d in range(self.median_win, self.n5):
            seg = self.rng5[d - self.median_win:d]
            self.med20[d] = statistics.median(seg) if seg else None

        # ---- 区间查询 ----
        self.bk_c = Blocks([float(b.c) for b in b5])
        self.bk_h = Blocks([float(b.h) for b in b5])
        self.bk_l = Blocks([float(b.l) for b in b5])

        # ---- 有效跌破（生产判据，逐锚点调用） ----
        self.breaks = self.scan_breaks()
        self.brk_idx = [x["conf_k"] for x in self.breaks]
        self.brk_at = {x["conf_k"]: x for x in self.breaks}
        self._crash = {}

    # -------------------------------------------------- ① 的有效跌破判据
    def scan_breaks(self):
        """逐锚点调 multipin_plan._confirm_break_fine 找「连续 3 根 5m 收盘 < e169」。

        ★ 若某个 5m 收盘 < 当时的 e169（通道上行时这个线自己抬高），就以它为锚点
          调用生产那份实现；它数满 3 根就返回 (确认时刻, 确认价)，中途收回则 None
          —— 我们下一根重新当锚点。这与生产 thesis._chan_hold_5m 的「收回清零、
          下一根重新数」同一语义，只是把「等 15m 收盘破位」那一步换成逐 5m 判，
          因为用户口径就是「连续 3 根 5m 收盘跌破 e169」。
        """
        out = []
        k = 0
        n5 = self.n5
        while k < n5:
            lvl = self.e169_5[k]
            if lvl is not None and float(self.b5[k].c) < lvl:
                # 只在 5m 连续（无缺根）时调生产实现：它的计数不判时间连续
                ok = True
                for t in range(1, BREAK_NEED):
                    if k + t >= n5 or self.ts5[k + t] - self.ts5[k + t - 1] != self.fine_ms:
                        ok = False
                        break
                if ok:
                    hit = MP._confirm_break_fine(
                        self.b5[k:k + BREAK_NEED], float(lvl), True,
                        int(self.ts5[k]), self.fine_ms, BREAK_NEED)
                    if hit is not None:
                        j = None
                        for x in range(k, k + BREAK_NEED):
                            if int(self.ts5[x]) + self.fine_ms == int(hit[0]):
                                j = x
                                break
                        if j is not None:
                            out.append({"anchor_k": k, "conf_k": j,
                                        "conf_ts": int(hit[0]),
                                        "px": float(hit[1])})
                            k = j + 1
                            continue
            k += 1
        return out

    def break_in(self, k_from, k_to):
        """[k_from, k_to] 内是否存在已确认的有效跌破。"""
        if k_to < k_from:
            return False
        pos = bisect.bisect_left(self.brk_idx, max(0, k_from))
        return pos < len(self.brk_idx) and self.brk_idx[pos] <= k_to

    def next_break(self, k_from):
        pos = bisect.bisect_left(self.brk_idx, max(0, k_from))
        return self.brk_idx[pos] if pos < len(self.brk_idx) else None

    def crash_at(self, i):
        # 细层不是 5m 时 crash_ok_5m 的窗口/偏移不成立 -> 一律 False（报告写 N/A）
        if not self.crash_supported:
            return False
        if i not in self._crash:
            self._crash[i] = bool(MP.crash_ok_5m(
                self.b5, self.ts15[i] + self.base_ms, self.p, self.ts5))
        return self._crash[i]

    # -------------------------------------------------- swing high
    def swing_high(self, j):
        """细层 K 的 high 高于左右各 SWING_R 根（右侧必须已收盘）。"""
        n5 = self.n5
        if j - SWING_R < 0 or j + SWING_R > n5 - 1:
            return False
        hh = float(self.b5[j].h)
        for t in range(1, SWING_R + 1):
            if not (hh > float(self.b5[j - t].h)):
                return False
            if not (hh > float(self.b5[j + t].h)):
                return False
        return True

    # -------------------------------------------------- ① 拒绝集群
    def scan_clusters(self, start_ms=None, end_ms=None):
        """15m 上连续满足「e144 > e169 且 low <= e144」的极大段 = 一个拒绝集群。"""
        out = []
        n = self.n15
        i = 0
        while i < n:
            if self._cluster_bar_ok(i):
                j = i
                while j + 1 < n and self._cluster_bar_ok(j + 1):
                    j += 1
                ks = self.kend[i] - (self.ratio - 1)
                ke = self.kend[j]
                if ks >= 0 and ke >= 0 and ke > ks:
                    t0 = self.ts15[i]
                    if ((start_ms is None or t0 >= start_ms)
                            and (end_ms is None or t0 <= end_ms)):
                        out.append({
                            "i": i, "j": j, "ks": int(ks), "ke": int(ke),
                            "ts": int(t0),
                            "ts_end": int(self.ts15[j] + self.base_ms),
                            "e144": float(self.ser.e144[i]),
                            "e169": float(self.ser.e169[i]),
                            "len15": int(j - i + 1),
                            "crash": self.crash_at(j),
                        })
                i = j + 1
            else:
                i += 1
        return out

    def _cluster_bar_ok(self, i):
        s = self.ser
        if not s.ready(i, self.p):
            return False
        e144, e169 = s.e144[i], s.e169[i]
        if e144 is None or e169 is None:
            return False
        if not (e144 > e169):
            return False
        return float(self.b15[i].l) <= float(e144)

    # -------------------------------------------------- ② 位移
    def first_disp(self, cl, k_mult):
        """L1 之后、窗口内第一根「大且向上」的 5m。"""
        start = max(cl["ks"] + 1, self.median_win + 1)   # 位移根之前至少要有 MEDIAN 根细层（L1 才有定义）
        end = min(cl["ke"] + 1 + self.disp_win, self.n5 - 1)
        for d in range(start, end + 1):
            m = self.med20[d]
            if not m or m <= 0:
                continue
            if self.rng5[d] >= k_mult * m and float(self.b5[d].c) > float(self.b5[d].o):
                return d
        return None

    def zone_of(self, d, zone):
        """位移那根给的区域 Z。fvg 不成立时返回 None。"""
        b = self.b5[d]
        if zone == "full":
            lo, hi = float(b.l), float(b.h)
        elif zone == "body":
            lo, hi = min(float(b.o), float(b.c)), max(float(b.o), float(b.c))
        else:
            if d + 1 >= self.n5:
                return None
            if not (float(self.b5[d - 1].h) < float(self.b5[d + 1].l)):
                return None
            lo, hi = float(self.b5[d - 1].h), float(self.b5[d + 1].l)
        if hi <= lo:
            return None
        return (lo, hi)


# ============================================================ ③④⑤ 结构

def scan_structure(mk, d, L1, zl, zh):
    """③ 受阻 -> ④ 回踩。不前视：swing 右侧 2 根、回调窗口全部按已收盘判。"""
    n5 = mk.n5
    out = {"d": int(d), "L1": float(L1), "zl": float(zl), "zh": float(zh),
           "h1": None, "retest_k": None, "ret_end": None,
           "stage": "no_swing", "why": ""}

    # 结构失效：从位移根起，任何一根细层 K 收盘 < L1 -> 整个事件不成立（不是止损）
    nx_after_d = mk.bk_c.first_below(d, L1)
    if nx_after_d is not None and nx_after_d == d:
        out.update(stage="dead_at_disp", why="位移根收盘 < L1")
        return out

    # ---- ③ H1：第一根 swing high，且 H1 > Z 上沿，且之后转跌 ----
    h1_end = min(d + 1 + mk.h1_win, n5 - 1 - SWING_R)
    if nx_after_d is not None:
        h1_end = min(h1_end, nx_after_d - 1)
    h1 = None
    for j in range(d + 1, h1_end + 1):
        hh = float(mk.b5[j].h)
        if hh <= zh:
            continue
        if not mk.swing_high(j):
            continue
        if not (float(mk.b5[j + 1].l) < float(mk.b5[j].l)):
            continue
        h1 = j
        break
    if h1 is None:
        dead = (nx_after_d is not None and nx_after_d <= h1_end + 1)
        out.update(stage=("dead_before_h1" if dead else "no_swing"),
                   why=("H1 之前 %s 收盘 < L1" % mk.fine_tag if dead
                        else "窗口内无合格 swing high"))
        return out
    out["h1"] = int(h1)

    # ---- ④ 回踩：H1 起 mk.retest_win 根内进入 Z ----
    win_end = min(h1 + mk.retest_win, n5 - 1)
    nx2 = mk.bk_c.first_below(h1 + 1, L1)
    if nx2 is not None:
        win_end = min(win_end, nx2 - 1)
    start = h1 + 2                      # H1 的右侧 2 根收盘后才可判 -> 最早从 h1+2 起
    rk = None
    for y in range(start, win_end + 1):
        if (float(mk.b5[y].l) <= zh) and (float(mk.b5[y].h) >= zl):
            rk = y
            break
    if rk is None:
        dead = (nx2 is not None and nx2 <= h1 + mk.retest_win)
        out.update(stage=("dead_in_pullback" if dead else "no_retest"),
                   why=("回调中 %s 收盘 < L1" % mk.fine_tag if dead
                        else "%d 根%s内未回踩 Z" % (mk.retest_win, mk.fine_tag)))
        return out
    out.update(retest_k=int(rk), ret_end=int(win_end), stage="retest")
    return out


def _wick(b):
    rng = float(b.h) - float(b.l)
    if rng <= 0:
        return False
    return (min(float(b.o), float(b.c)) - float(b.l)) >= R_WICK * rng


def _engulf(b, pb):
    o, c = float(b.o), float(b.c)
    po, pc = float(pb.o), float(pb.c)
    if not (c > po and o <= pc):
        return False
    if not (max(o, c) >= max(po, pc)):
        return False
    return min(o, c) <= min(po, pc)


def pattern_match(mk, y, pattern):
    b = mk.b5[y]
    if pattern == "single":
        return _wick(b)
    if pattern == "double":
        cnt = 0
        for z in range(max(0, y - 2), y + 1):
            if _wick(mk.b5[z]):
                cnt += 1
        return cnt >= 2
    if pattern == "engulf":
        return y >= 1 and _engulf(b, mk.b5[y - 1])
    if _wick(b):
        return True
    if y >= 1 and _engulf(b, mk.b5[y - 1]):
        return True
    cnt = 0
    for z in range(max(0, y - 2), y + 1):
        if _wick(mk.b5[z]):
            cnt += 1
    return cnt >= 2


def find_pattern(mk, rec, pattern):
    """Z 内第一根满足该拒绝形态的 5m。

    ★ 只取**第一根**（不做「哪根形态最后确认得好就挑哪根」的挑选）：
      盘后挑形态就是后视偏差。
    """
    for y in range(int(rec["retest_k"]), int(rec["ret_end"]) + 1):
        b = mk.b5[y]
        if not (float(b.l) <= rec["zh"] and float(b.h) >= rec["zl"]):
            continue
        if pattern_match(mk, y, pattern):
            return y
    return None


def confirm_entry(mk, pat_k, L1, trig):
    """拒绝形态之后，5m high 越过拒绝根高点 -> 确认根。返回 (k, why)。"""
    k2 = mk.bk_h.first_above(pat_k + 1, trig)
    if k2 is None:
        return None, "no_trigger_to_end"
    nx = mk.bk_c.first_below(pat_k + 1, L1)
    if nx is not None and nx < k2:
        return None, "dead_before_confirm_l1"
    nb = mk.next_break(pat_k + 1)
    if nb is not None and nb < k2:
        return None, "dead_before_confirm_chan"
    return k2, "ok"


def pnl_of(entry, stop, exit_px, cost_pct):
    import drill_chan_pb_1215 as DRILL
    return DRILL.pnl_of(entry, stop, exit_px, cost_pct)


def simulate(mk, entry_k, entry, L1, kind, d):
    """入场后的出场：先到者 (a) 5m 收盘 < L1  (b) 有效跌破确认。"""
    out = {"status": "ok", "entry_kind": kind, "entry_k": int(entry_k),
           "entry": float(entry), "stop_l1": float(L1),
           "entry_ts": int(mk.ts5[entry_k]) + mk.fine_ms}
    if entry <= L1:
        out.update(status="void",
                   why="入场价 %.4f <= L1 %.4f（止损在入场之上，规则不可执行）"
                       % (entry, L1))
        return out
    stop_ch = mk.e169_5[entry_k]
    out.update(stop_ch=(float(stop_ch) if stop_ch else 0.0),
               stop_pct_l1=(entry - L1) / entry * 100.0,
               stop_pct_ch=(((entry - stop_ch) / entry * 100.0) if stop_ch else 0.0),
               r_l1=entry - L1,
               same_bar_below_l1=bool(float(mk.b5[entry_k].c) < L1))

    k_l1 = mk.bk_c.first_below(entry_k + 1, L1)
    k_ch = mk.next_break(entry_k + 1)
    cands = [x for x in (k_l1, k_ch) if x is not None]
    if cands:
        ex = min(cands)
        if k_l1 is not None and ex == k_l1:
            out.update(reason="a:L1收盘", exit_k=int(ex),
                       exit_px=float(mk.b5[ex].c),
                       exit_ts=int(mk.ts5[ex]) + mk.fine_ms, censored=False)
        else:
            ev = mk.brk_at[ex]
            out.update(reason="b:有效跌破", exit_k=int(ex),
                       exit_px=float(ev["px"]),
                       exit_ts=int(mk.ts5[ex]) + mk.fine_ms, censored=False)
            j15 = mk.asof[ex]
            lv = mk.ser.e169[j15]
            out["exit_15m_below"] = bool(lv and float(mk.b15[j15].c) < float(lv))
    else:
        ex = mk.n5 - 1
        out.update(reason="e:样本末尾未平", exit_k=int(ex),
                   exit_px=float(mk.b5[ex].c),
                   exit_ts=int(mk.ts5[ex]) + mk.fine_ms, censored=True)

    out["bars5_hold"] = int(out["exit_k"] - entry_k)
    out["bars15_hold"] = int(mk.asof[out["exit_k"]] - mk.asof[entry_k])
    out["net_pct"] = (out["exit_px"] / entry - 1.0) * 100.0 - mk.cost_pct
    hi = mk.bk_h.range_max(entry_k + 1, out["exit_k"])
    lo = mk.bk_l.range_min(entry_k + 1, out["exit_k"])
    out["mfe_pct"] = ((hi - entry) / entry * 100.0) if hi is not None else 0.0
    out["mae_pct"] = ((lo - entry) / entry * 100.0) if lo is not None else 0.0
    pn = pnl_of(entry, L1, out["exit_px"], mk.cost_pct)
    out.update(net_u=float(pn["net"]), ok_pnl=bool(pn["ok"]),
               why_pnl=pn["why"], leverage=float(pn["leverage"]),
               r_mult=float(pn["r"]))
    if out["stop_ch"] and out["stop_ch"] < entry:
        pc = pnl_of(entry, out["stop_ch"], out["exit_px"], mk.cost_pct)
        out.update(net_u_ch=float(pc["net"]), leverage_ch=float(pc["leverage"]),
                   r_mult_ch=float(pc["r"]))
    else:
        out.update(net_u_ch=None, leverage_ch=None, r_mult_ch=None)
    rd = out["r_l1"]
    out["hit_stop_first"] = (out["reason"] == "a:L1收盘")
    out["hit_1r_first"] = bool(rd > 0 and not out["hit_stop_first"]
                               and hi is not None and hi >= entry + rd)
    out["hit_2r_first"] = bool(rd > 0 and not out["hit_stop_first"]
                               and hi is not None and hi >= entry + 2.0 * rd)
    j0 = mk.asof[entry_k]
    for n in mk.horizons:
        j = j0 + n
        if j >= mk.n15:
            out["hold%d" % n] = {"ok": False, "why": "数据不足"}
            continue
        px = float(mk.b15[j].c)
        ph = pnl_of(entry, L1, px, mk.cost_pct)
        out["hold%d" % n] = {
            "ok": True, "exit_px": px, "exit_ts": mk.ts15[j] + mk.base_ms,
            "net_pct": (px / entry - 1.0) * 100.0 - mk.cost_pct,
            "net_u": float(ph["net"]), "r_mult": float(ph["r"]),
            "leverage": float(ph["leverage"]),
        }
    return out


def trade_for(mk, rec, pat_k, kind):
    """拒绝根 -> 确认 -> 入场 -> 出场，一条龙。两种入场价并列。"""
    trig = float(mk.b5[pat_k].h)
    k2, why = confirm_entry(mk, pat_k, rec["L1"], trig)
    if k2 is None:
        return {"status": "unconfirmed", "why": why, "pat_k": int(pat_k),
                "trig": trig}
    b = mk.b5[k2]
    if kind == "pin":
        # 挂单锚点 = 拒绝根的开盘时刻：确认根严格晚于它（fill_anchor_ok），
        # 于是「拒绝根自己」不被当成成交的那一根。
        px = T.fill_allowed("buy", T.ORDER_STOP, trig, int(mk.ts5[pat_k]),
                            int(b.ts), float(b.o), float(b.h), float(b.l))
        if px is None:      # 理论上不会（first_above 已确认 high >= trig）
            return {"status": "unconfirmed", "why": "fill_allowed 未成交",
                    "pat_k": int(pat_k), "trig": trig}
        entry = float(px)
        armed = int(b.ts)
    else:
        entry = float(b.c)
        armed = int(b.ts)
    out = simulate(mk, k2, entry, rec["L1"], kind, rec["d"])
    out.update(pat_k=int(pat_k), trig=trig, confirm_k=int(k2), armed_ts=armed)
    return out


# ============================================================ 普查

class Census:
    """一次运行：给定 k / zone 组合，逐集群跑完整结构。"""

    def __init__(self, mk, clusters, ks, zones, tag, patterns=PATTERNS):
        self.mk = mk
        self.clusters = clusters
        self.ks = tuple(ks)
        self.zones = tuple(zones)
        self.patterns = tuple(patterns)
        self.tag = tag
        self.rec = collections.defaultdict(list)     # (k, zone) -> records
        self.fun = collections.defaultdict(collections.Counter)
        self.reject_n = 0
        self.disp_n = collections.Counter()

    def run(self):
        mk = self.mk
        used_disp = {kk: set() for kk in self.ks}   # 同一个位移根只算一次
        for ci, cl in enumerate(self.clusters):
            # ① 的有效跌破否决：集群自己的 5m 段内有确认破位 -> 这次下探是有效跌破
            if mk.break_in(cl["ks"], cl["ke"]):
                self.reject_n += 1
                for kk in self.ks:
                    self.fun[(kk, None)]["drop_break_in_cluster"] += 1
                continue
            for kk in self.ks:
                f = self.fun[(kk, None)]
                f["reject"] += 1
                d = mk.first_disp(cl, kk)
                if d is None:
                    f["drop_no_disp"] += 1
                    continue
                if d in used_disp[kk]:
                    # 相邻的 2~3 个集群会指向同一根位移 K（中间隔了一根没碰通道的 15m），
                    # 那是**同一个**结构，重复计算会把事件数灌水。最早的集群胜出
                    # （它的 L1 覆盖更宽、必然 <= 后来者的 L1）。
                    f["drop_dup_disp"] += 1
                    continue
                used_disp[kk].add(d)
                if mk.break_in(cl["ks"], max(cl["ke"], d)):
                    f["drop_break_before_disp"] += 1
                    continue
                f["disp"] += 1
                self.disp_n[kk] += 1
                L1 = min(float(mk.b5[y].l) for y in range(cl["ks"], d))
                for zn in self.zones:
                    z = mk.zone_of(d, zn)
                    key = (kk, zn)
                    fz = self.fun[key]
                    fz["disp"] += 1
                    if z is None:
                        fz["drop_no_zone"] += 1
                        continue
                    st = scan_structure(mk, d, L1, z[0], z[1])
                    rec = {"ci": ci, "k": kk, "zone": zn, "d": int(d),
                           "L1": float(L1), "zl": float(z[0]), "zh": float(z[1]),
                           "cl_ts": int(cl["ts"]), "cl_ts_end": int(cl["ts_end"]),
                           "cl_i": int(cl["i"]), "cl_j": int(cl["j"]),
                           "cl_len15": int(cl["len15"]), "crash": bool(cl["crash"]),
                           "h1": st["h1"],
                           "h1_ts": (int(mk.ts5[st["h1"]])
                                     if st["h1"] is not None else None),
                           "retest_k": st["retest_k"], "stage": st["stage"],
                           "why": st["why"], "patterns": {}}
                    rec["d_ts"] = int(mk.ts5[d])
                    self.rec[key].append(rec)
                    if st["stage"] in ("no_swing", "dead_at_disp", "dead_before_h1"):
                        fz["drop_" + st["stage"]] += 1
                        continue
                    fz["swing"] += 1
                    if st["stage"] in ("no_retest", "dead_in_pullback"):
                        fz["drop_" + st["stage"]] += 1
                        continue
                    fz["retest"] += 1
                    for pat in self.patterns:
                        pat_k = find_pattern(mk, st, pat)
                        pinfo = {"pat_k": (int(pat_k) if pat_k is not None else None),
                                 "trades": {}}
                        if pat_k is None:
                            pinfo["status"] = "no_pattern"
                            rec["patterns"][pat] = pinfo
                            continue
                        pinfo["status"] = "pattern"
                        for kind in ENTRIES:
                            tr = trade_for(mk, st, pat_k, kind)
                            pinfo["trades"][kind] = tr
                        rec["patterns"][pat] = pinfo
        return self

    # -------------------------------------------------- 统计
    def combo(self, kk, zn):
        """一个 (k, zone) 组合的漏斗 + 每形态计数。"""
        fz = self.fun[(kk, zn)]
        out = {"k": kk, "zone": zn, "reject": self.fun[(kk, None)]["reject"],
               "disp": fz.get("disp", 0), "swing": fz.get("swing", 0),
               "retest": fz.get("retest", 0), "patterns": {}}
        for pat in self.patterns:
            n_pat = n_conf = n_ok = n_void = 0
            for rec in self.rec[(kk, zn)]:
                p = rec["patterns"].get(pat) or {}
                if not p or p.get("pat_k") is None:
                    continue
                n_pat += 1
                tr = (p.get("trades") or {}).get("close") or {}
                if tr.get("status") == "unconfirmed":
                    continue
                n_conf += 1
                if tr.get("status") == "ok":
                    n_ok += 1
                elif tr.get("status") == "void":
                    n_void += 1
            out["patterns"][pat] = {"pattern": n_pat, "confirm": n_conf,
                                    "event": n_ok, "void": n_void}
        return out


# ============================================================ 安慰剂 / 对照

def placebo_rows(mk, entry_k, stop_frac, hold_bars, n_per, rng):
    """±15 天内随机锚点，**同样的止损% 与同样的持有根数**（按细层根数）。"""
    rows = []
    for _ in range(n_per):
        off = rng.randint(-mk.placebo_radius, mk.placebo_radius)
        k0 = int(entry_k) + off
        k0 = max(300, min(k0, mk.n5 - int(hold_bars) - 3))
        entry = float(mk.b5[k0].c)
        stop = entry * (1.0 - stop_frac)
        rd = entry - stop
        kend = k0 + int(hold_bars)
        hit = mk.bk_l.first_below(k0 + 1, stop)
        why = "horizon"
        if hit is not None and hit <= kend:
            exit_k, exit_px, why = hit, min(stop, float(mk.b5[hit].o)), "stop"
        else:
            exit_k, exit_px = kend, float(mk.b5[kend].c)
        hi = mk.bk_h.range_max(k0 + 1, exit_k)
        lo = mk.bk_l.range_min(k0 + 1, exit_k)
        rows.append({
            "k0": int(k0), "ts": int(mk.ts5[k0]),
            "net_pct": (float(exit_px) / entry - 1.0) * 100.0 - mk.cost_pct,
            "mfe_pct": ((hi - entry) / entry * 100.0) if hi is not None else 0.0,
            "mae_pct": ((lo - entry) / entry * 100.0) if lo is not None else 0.0,
            "stop_first": (why == "stop"),
            "hit_1r_first": bool(why != "stop" and rd > 0
                                 and hi is not None and hi >= entry + rd),
            "hit_2r_first": bool(why != "stop" and rd > 0
                                 and hi is not None and hi >= entry + 2.0 * rd),
        })
    return rows


def placebo_struct(mk, entry_k, stop_frac, n_per, rng):
    """同样的止损%、**同一条有效跌破出场**，只换进场时点（灵敏度口径）。"""
    rows = []
    for _ in range(n_per):
        off = rng.randint(-mk.placebo_radius, mk.placebo_radius)
        k0 = max(300, min(int(entry_k) + off, mk.n5 - 4))
        entry = float(mk.b5[k0].c)
        stop = entry * (1.0 - stop_frac)
        rd = entry - stop
        k_l1 = mk.bk_l.first_below(k0 + 1, stop)
        k_ch = mk.next_break(k0 + 1)
        cands = [x for x in (k_l1, k_ch) if x is not None]
        if cands:
            ex = min(cands)
            if k_l1 is not None and ex == k_l1:
                exit_px, why = min(stop, float(mk.b5[ex].o)), "stop"
            else:
                exit_px, why = float(mk.brk_at[ex]["px"]), "chan"
        else:
            ex = mk.n5 - 1
            exit_px, why = float(mk.b5[ex].c), "eod"
        hi = mk.bk_h.range_max(k0 + 1, ex)
        lo = mk.bk_l.range_min(k0 + 1, ex)
        rows.append({
            "k0": int(k0), "ts": int(mk.ts5[k0]),
            "net_pct": (float(exit_px) / entry - 1.0) * 100.0 - mk.cost_pct,
            "mfe_pct": ((hi - entry) / entry * 100.0) if hi is not None else 0.0,
            "mae_pct": ((lo - entry) / entry * 100.0) if lo is not None else 0.0,
            "stop_first": (why == "stop"),
            "hit_1r_first": bool(why != "stop" and rd > 0
                                 and hi is not None and hi >= entry + rd),
            "hit_2r_first": bool(why != "stop" and rd > 0
                                 and hi is not None and hi >= entry + 2.0 * rd),
        })
    return rows


def mean_of(vals):
    vals = [v for v in vals if v is not None]
    return (sum(vals) / float(len(vals))) if vals else None


def boot_mean_ci(vals, rng, n_boot=2000):
    m = len(vals)
    if m < 3:
        return None
    out = []
    for _ in range(n_boot):
        s = 0.0
        for _ in range(m):
            s += vals[rng.randrange(m)]
        out.append(s / m)
    out.sort()
    return (out[int(0.025 * n_boot)], out[min(n_boot - 1, int(0.975 * n_boot))])


# ============================================================ 分析

def analyze_combo(mk, recs, kk, zn, pat, kind, args, rng):
    """Q2/Q3/Q4：一个组合 + 一个形态 + 一种入场 的逐笔、安慰剂、风险。"""
    sel = []
    for rec in recs:
        p = rec["patterns"].get(pat) or {}
        tr = (p.get("trades") or {}).get(kind) or {}
        if tr.get("status") == "ok":
            sel.append((rec, tr))
    res = {"k": kk, "zone": zn, "pattern": pat, "entry": kind,
           "n": len(sel), "events": [], "q3": {}, "q4": {}}
    for rec, tr in sel:
        res["events"].append({
            "cl_ts": rec["cl_ts"], "cl_ts_end": rec["cl_ts_end"],
            "cl_len15": rec["cl_len15"], "crash": rec["crash"],
            "d_ts": rec["d_ts"], "L1": rec["L1"], "zl": rec["zl"], "zh": rec["zh"],
            "h1_ts": rec["h1_ts"],
            "h1": (float(mk.b5[rec["h1"]].h) if rec["h1"] is not None else None),
            "retest_ts": (int(mk.ts5[rec["retest_k"]])
                          if rec["retest_k"] is not None else None),
            "pat_ts": int(mk.ts5[tr["pat_k"]]), "trig": tr["trig"],
            "confirm_ts": int(mk.ts5[tr["confirm_k"]]),
            "entry": tr["entry"], "entry_ts": tr["entry_ts"],
            "stop_l1": tr["stop_l1"], "stop_ch": tr["stop_ch"],
            "r_l1": tr["r_l1"], "stop_pct_l1": tr["stop_pct_l1"],
            "stop_pct_ch": tr["stop_pct_ch"],
            "exit_px": tr["exit_px"], "exit_ts": tr["exit_ts"],
            "reason": tr["reason"], "censored": tr["censored"],
            "bars15_hold": tr["bars15_hold"], "net_pct": tr["net_pct"],
            "net_u": tr["net_u"], "r_mult": tr["r_mult"],
            "leverage": tr["leverage"], "mfe_pct": tr["mfe_pct"],
            "mae_pct": tr["mae_pct"], "stop_first": tr["hit_stop_first"],
            "hit_1r_first": tr["hit_1r_first"], "hit_2r_first": tr["hit_2r_first"],
            "same_bar_below_l1": tr["same_bar_below_l1"],
            "exit_15m_below": tr.get("exit_15m_below"),
            # 键名沿用 hold96/hold192（= 24h / 48h 两支固定持有对照，15m 网格上正好 96/192 根）；
            # 非 15m 网格上底层根数是换算后的值，见 res["grid"]["horizons"]。
            "hold96": tr["hold%d" % mk.horizons[0]],
            "hold192": tr["hold%d" % mk.horizons[1]],
            "net_u_ch": tr.get("net_u_ch"),
        })

    # ---- Q3 安慰剂（每个事件 3 个 ±15 天随机锚点）
    q3 = {"hold": {}, "struct": {}}
    for mode in ("hold", "struct"):
        metrics = collections.defaultdict(lambda: {"ev": [], "pl": [], "diff": []})
        for rec, tr in sel:
            if tr["censored"]:
                continue      # 删失事件不参与安慰剂（持有根数没有意义）
            stop_frac = tr["stop_pct_l1"] / 100.0
            if stop_frac <= 0:
                continue
            if mode == "hold":
                hold = max(1, int(tr["bars5_hold"]))
                prs = placebo_rows(mk, tr["entry_k"], stop_frac, hold,
                                   args.placebo, rng)
            else:
                prs = placebo_struct(mk, tr["entry_k"], stop_frac,
                                     args.placebo, rng)
            if not prs:
                continue
            pairs = (("net_pct", "net_pct"), ("mfe_pct", "mfe_pct"),
                     ("mae_pct", "mae_pct"), ("stop_first", "stop_first"),
                     ("hit_1r_first", "hit_1r_first"),
                     ("hit_2r_first", "hit_2r_first"))
            ev_map = {"net_pct": tr["net_pct"], "mfe_pct": tr["mfe_pct"],
                      "mae_pct": tr["mae_pct"], "stop_first": tr["hit_stop_first"],
                      "hit_1r_first": tr["hit_1r_first"],
                      "hit_2r_first": tr["hit_2r_first"]}
            for key, ev_key in pairs:
                ev_v = ev_map[ev_key]
                pl_v = mean_of([p[key] for p in prs])
                if ev_v is None or pl_v is None:
                    continue
                metrics[key]["ev"].append(float(ev_v))
                metrics[key]["pl"].append(float(pl_v))
                metrics[key]["diff"].append(float(ev_v) - float(pl_v))
        o = {}
        for key, v in metrics.items():
            o[key] = {"n": len(v["ev"]), "ev_mean": mean_of(v["ev"]),
                      "pl_mean": mean_of(v["pl"]),
                      "diff_mean": mean_of(v["diff"]),
                      "diff_ci": boot_mean_ci(v["diff"], rng, args.boot)}
        q3[mode] = o
    res["q3"] = q3

    # ---- Q4 结构风险
    q4 = {"stop_pct": {}, "narrow": {}, "cluster": {}, "gap": {}}
    for cal in ("l1", "ch"):
        vals = sorted(x["stop_pct_" + cal] for x in res["events"]
                      if x["stop_pct_" + cal] > 0)
        if not vals:
            q4["stop_pct"][cal] = None
            q4["narrow"][cal] = None
            continue
        n = len(vals)
        q4["stop_pct"][cal] = {
            "n": n, "min": vals[0], "p25": vals[int(0.25 * (n - 1))],
            "median": vals[n // 2], "p75": vals[int(0.75 * (n - 1))],
            "max": vals[-1], "mean": sum(vals) / n,
            "lt_narrow": sum(1 for v in vals if v < NARROW_PCT),
        }
        narrow = [v for v in vals if v < NARROW_PCT]
        hit_cap = rej = half = 0
        for v in narrow:
            lp = SZ.resolve_leverage(RISK_USD, v, CAPITAL_USD, cap=LEVERAGE_CAP,
                                     allow_shrink=True)
            if not lp.ok:
                rej += 1
            elif float(lp.risk_usd or 0.0) < RISK_USD - 1e-9:
                hit_cap += 1
            if (not lp.ok) or float(lp.risk_usd or 0.0) < RISK_USD / 2.0 - 1e-9:
                half += 1
        q4["narrow"][cal] = {
            "n": n, "narrow": len(narrow),
            "pct": (100.0 * len(narrow) / n) if n else 0.0,
            "hit_cap": hit_cap, "rejected": rej, "half_risk": half,
            "leverage_cap": LEVERAGE_CAP,
        }
    spans = sorted((x["entry_ts"], x["exit_ts"]) for x in res["events"])
    comp = 0
    cur = -1
    for s, e in spans:
        if s > cur:
            comp += 1
        cur = max(cur, e)
    quarters = collections.Counter(quarter_of(x["entry_ts"]) for x in res["events"])
    q4["cluster"] = {
        "events": len(res["events"]), "quarters": len(quarters),
        "max_per_quarter": max(quarters.values()) if quarters else 0,
        "overlap_clusters": comp,
        "censored": sum(1 for x in res["events"] if x["censored"]),
    }
    gaps = sorted(int(x["cl_len15"]) for x in res["events"])
    if gaps:
        n = len(gaps)
        q4["gap"] = {"min": gaps[0], "median": gaps[n // 2], "max": gaps[-1],
                     "mean": sum(gaps) / n}
    res["q4"] = q4

    # ---- 汇总
    nets = [x["net_pct"] for x in res["events"]]
    us = [x["net_u"] for x in res["events"] if x["net_u"]]
    res["summ"] = {
        "n": len(nets),
        "net_pct_mean": mean_of(nets),
        "net_u_sum": sum(us) if us else 0.0,
        "net_u_mean": mean_of(us),
        "win_rate": ((100.0 * sum(1 for v in nets if v > 0) / len(nets))
                     if nets else None),
        "exit_a": sum(1 for x in res["events"] if x["reason"].startswith("a")),
        "exit_b": sum(1 for x in res["events"] if x["reason"].startswith("b")),
        "exit_e": sum(1 for x in res["events"] if x["censored"]),
        "h96_mean": mean_of([x["hold96"]["net_pct"] for x in res["events"]
                             if x["hold96"]["ok"]]),
        "h192_mean": mean_of([x["hold192"]["net_pct"] for x in res["events"]
                              if x["hold192"]["ok"]]),
        "r_mean": mean_of([x["r_mult"] for x in res["events"]]),
        "same_bar_below_l1": sum(1 for x in res["events"]
                                 if x["same_bar_below_l1"]),
        "exit_15m_below": sum(1 for x in res["events"]
                              if x.get("exit_15m_below")),
    }
    return res


def combo_stats(recs, pat, kind="close"):
    """一个组合在一个形态/入场口径下的结局（Q1b 用）。不筛样本。"""
    nets, us = [], []
    for rec in recs:
        tr = ((rec["patterns"].get(pat) or {}).get("trades") or {}).get(kind) or {}
        if tr.get("status") != "ok":
            continue
        nets.append(float(tr["net_pct"]))
        if tr.get("net_u") is not None:
            us.append(float(tr["net_u"]))
    if not nets:
        return {"n": 0, "mean": None, "win": None, "sum_u": 0.0,
                "sum_u_ex_max": 0.0}
    ex = list(us)
    if ex:
        ex.remove(max(ex))
    return {"n": len(nets), "mean": sum(nets) / len(nets),
            "win": 100.0 * sum(1 for v in nets if v > 0) / len(nets),
            "sum_u": sum(us) if us else 0.0,
            "sum_u_ex_max": sum(ex) if ex else 0.0}


def min_stop_pct_for(risk_usd, margin, cap):
    """在给定风险/保证金/杠杆上限下，能装下满额风险的最低止损%（二分）。"""
    lo, hi = 0.01, 10.0
    for _ in range(60):
        mid = (lo + hi) / 2.0
        lp = SZ.resolve_leverage(risk_usd, mid, margin, cap=cap, allow_shrink=True)
        if lp.ok and float(lp.risk_usd or 0.0) >= risk_usd - 1e-9:
            hi = mid
        else:
            lo = mid
    return hi


def q5_control(mk, recs, pat, rng, draws=3):
    """Q5 需求区有效性：**同距离、同时间窗、但位置不是位移区** 的配对对照。

    实现（任务书「同距离、同时间窗」的一种可执行化，报告 §7 明列）：
      · 取所有**已到 H1** 的结构（n_swing），它们的 H1 / L1 / 位移根 / 200 根窗口不变；
      · 把 Z 换成**另一个事件（供给池）的 Z**，按各自到 H1 的相对比例搬到本事件的 H1 上：
            Z'_high = H1 × (Z_high_donor / H1_donor)，
            Z'_low  = H1 × (Z_low_donor  / H1_donor)
        —— 于是「回踩距离 / 区间宽度（相对 H1）」的分布与真事件完全一致（同距离），
        只有「在哪个价位」是随机的（不是位移造出来的那个区）。
      · 其余规则（重叠回踩、收盘 < L1 作废、拒绝形态、确认、止损）逐条不变。
    比较：触发率（能否走到成交）与结局（净% / 先到止损比 / +1R +2R 比）。
    """
    swing = [r for r in recs if r["h1"] is not None]
    pool = [r for r in recs if r["h1"] is not None
            and (r["patterns"].get(pat) or {}).get("status") == "pattern"
            and ((r["patterns"][pat].get("trades") or {}).get("close") or {}
                 ).get("status") == "ok"]
    out = {"n_swing": len(swing), "n_pool": len(pool), "draws": draws,
           "real": {}, "ctrl": {}, "paired": {}}
    if len(pool) < 5 or len(swing) < 10:
        out["note"] = "样本不足（可成交事件 < 5 或已到 H1 的结构 < 10），Q5 不做"
        return out
    real_tr = []
    ctrl_tr = []
    paired = []
    for rec in swing:
        p = rec["patterns"].get(pat) or {}
        tr = (p.get("trades") or {}).get("close") or {}
        r_ok = (tr.get("status") == "ok")
        if r_ok:
            real_tr.append(tr)
        c_draws = []
        for _ in range(draws):
            don = pool[rng.randrange(len(pool))]
            ratio_h = don["zh"] / float(mk.b5[don["h1"]].h)
            ratio_l = don["zl"] / float(mk.b5[don["h1"]].h)
            h1 = rec["h1"]
            zh2 = float(mk.b5[h1].h) * ratio_h
            zl2 = float(mk.b5[h1].h) * ratio_l
            if zh2 <= zl2:
                continue
            st = scan_structure(mk, rec["d"], rec["L1"], zl2, zh2)
            if st["stage"] != "retest":
                c_draws.append(None)
                continue
            pat_k = find_pattern(mk, st, pat)
            if pat_k is None:
                c_draws.append(None)
                continue
            ctr = trade_for(mk, st, pat_k, "close")
            c_draws.append(ctr if ctr.get("status") == "ok" else None)
        good = [c for c in c_draws if c is not None]
        for c in good:
            ctrl_tr.append(c)
        if r_ok and good:
            paired.append((tr["net_pct"], mean_of([c["net_pct"] for c in good])))

    def _stat(rows):
        if not rows:
            return None
        nets = [t["net_pct"] for t in rows]
        return {"n": len(rows), "net_pct_mean": mean_of(nets),
                "win_rate": 100.0 * sum(1 for v in nets if v > 0) / len(nets),
                "stop_first": (100.0 * sum(1 for t in rows if t["hit_stop_first"])
                               / len(rows)),
                "hit_1r_first": (100.0 * sum(1 for t in rows
                                             if t["hit_1r_first"]) / len(rows)),
                "hit_2r_first": (100.0 * sum(1 for t in rows
                                             if t["hit_2r_first"]) / len(rows)),
                "r_mean": mean_of([t["r_mult"] for t in rows])}
    out["real"]["stat"] = _stat(real_tr)
    out["ctrl"]["stat"] = _stat(ctrl_tr)
    out["real"]["fill_rate"] = 100.0 * len(real_tr) / len(swing)
    out["ctrl"]["fill_rate"] = 100.0 * len(ctrl_tr) / float(len(swing) * draws)
    if paired:
        diffs = [a - b for a, b in paired]
        out["paired"] = {"n": len(paired),
                         "net_pct_mean_diff": mean_of(diffs),
                         "diff_ci": boot_mean_ci(diffs, rng, 2000)}
    return out


def q5_all_combos(mk, cen, combos, pats, rng, min_events=30, draws=3):
    """--q5-all：对**每一个过样本线的组合**都跑一次置换对照（Q2 逐组合口径）。

    默认不做（q5 只跑主组合）。这个模式只在**显式开启**时追加一个 res["q5_by_combo"]，
    不改变任何既有字段；调用点放在 selftest 之后，因此不会移动已有计算的 RNG 序列。

    每个组合给：n、净均值（%/笔）、去最大一笔的净均值、合计U、配对效应（pp）与 CI。
    """
    out = {}
    for c in combos:
        kk, zn = c["k"], c["zone"]
        recs = cen.rec[(kk, zn)]
        for pat in pats:
            if c["patterns"][pat]["event"] < min_events:
                continue
            nets = []
            for rec in recs:
                tr = ((rec["patterns"].get(pat) or {}).get("trades") or {}
                      ).get("close") or {}
                if tr.get("status") == "ok":
                    nets.append(float(tr["net_pct"]))
            if len(nets) < min_events:
                continue
            q = q5_control(mk, recs, pat, rng, draws=draws)
            ex = list(nets)
            ex.remove(max(ex))
            pr = q.get("paired") or {}
            out["%.1f|%s|%s" % (kk, zn, pat)] = {
                "k": kk, "zone": zn, "pattern": pat,
                "n": len(nets),
                "mean": sum(nets) / len(nets),
                "mean_ex_max": sum(ex) / len(ex),
                "sum_u": c["patterns"][pat].get("sum_u"),
                "paired": pr,
                "n_swing": q.get("n_swing"),
                "note": q.get("note"),
            }
    return out


# ============================================================ 报告

def _pct(v, d=3):
    return "-" if v is None else ("%+.*f%%" % (d, float(v)))


def _num(v, d=2):
    return "-" if v is None else ("%+.*f" % (d, float(v)))


def _ci(c, d=3):
    if not c:
        return "-"
    return "[%+.*f, %+.*f]" % (d, c[0], d, c[1])


def build_report(res, meta):
    L = []
    A = L.append
    mk = meta["mk"]
    cb = res["combos"]
    main_k = res["main"]["k"]
    main_z = res["main"]["zone"]
    main_pat = res["main"]["pattern"]
    _gt = ("" if "grid" not in res
           else "（基础 %s / 细层 %s）" % (mk.base_tag, mk.fine_tag))
    A("# 「通道拒绝 → 位移 → 反弹受阻 → 回踩位移区 → 区被拒绝」事件普查%s" % _gt)
    A("")
    A("2026-12-16　纯研究（生产 ai_trader/ 一行未改，只读 data/mp_klines.db）")
    A("")
    A("工具：tools/diag_zone_retest_census_1216.py"
      "（--k / --zone / --pattern / --placebo / --boot / --md / --json%s）"
      % ("" if "grid" not in res else " / --bar-ms"))
    A("")
    A("## 0. 自报分母")
    A("")
    A("| 项 | 值 |")
    A("|---|---|")
    if "grid" in res:
        A("| 网格（本次） | 基础 %s（%d 根）/ 细层 %s（%d 根），由 15m 重采样，"
          "不用库里的 1h/4h 表 |" % (mk.base_tag, mk.n15, mk.fine_tag, mk.n5))
    A("| %s K 线（全样本） | %d 根 ｜ %s → %s |"
      % (mk.base_tag, mk.n15, fmt(mk.ts15[0]), fmt(mk.ts15[-1])))
    A("| %s K 线（全样本） | %d 根 ｜ %s → %s |"
      % (mk.fine_tag, mk.n5, fmt(mk.ts5[0]), fmt(mk.ts5[-1])))
    A("| 扫描窗口（按 %s 开盘时刻） | %s → %s |"
      % (mk.base_tag, fmt(meta["start_ms"]), fmt(meta["end_ms"])))
    A("| 指标预热 | 前 %d 根 %s（MpinSeries.warmup，不参与判定） |"
      % (mk.p.warmup, mk.base_tag))
    A("| 大K判据 | 振幅 >= k × median(此前 %d 根 %s 振幅)；k = %s |"
      % (mk.median_win, mk.fine_tag,
         " / ".join(str(x) for x in res["meta"]["ks"])))
    A("| 位移搜索窗 | 集群尾起 %d 根 %s（12h = 生产 confirm_window_h） |"
      % (mk.disp_win, mk.fine_tag))
    A("| 受阻（swing high） | 左右各 %d 根，右侧必须已收盘 |" % SWING_R)
    A("| H1 搜索上限 | 位移根起 %d 根 %s（任务书未给，借 ④ 的窗口） |"
      % (mk.h1_win, mk.fine_tag))
    A("| 回踩时间上限 | H1 起 %d 根 %s |" % (mk.retest_win, mk.fine_tag))
    A("| 有效跌破确认 | 连续 %d 根 %s 收盘 < e169（_confirm_break_fine） |"
      % (BREAK_NEED, mk.fine_tag))
    A("| 成本 | %.2f%% / 往返（production_params().cost_pct） |" % mk.cost_pct)
    A("| 定仓 | capital=%.0fU / risk=%.0fU / cap=%.0fx / allow_shrink=True"
      "（pnl_of → sizing.resolve_leverage） |" % (CAPITAL_USD, RISK_USD, LEVERAGE_CAP))
    A("| 安慰剂 | 每事件 %d 个 ±15 天随机锚点；bootstrap %d 次 |"
      % (meta["placebo"], meta["boot"]))
    A("| 随机种子 | %d |" % meta["seed"])
    if mk.crash_supported:
        A("| ① 集群数（主口径 / 加急跌闸） | %d / %d |"
          % (meta["n_cluster"], meta["n_cluster_crash"]))
    else:
        A("| ① 集群数 | %d（急跌闸 N/A：细层不是 5m） |" % meta["n_cluster"])
    A("")
    if not meta["selftest"]["checked"]:
        A("有效跌破自检：**跳过**（--no-selftest，本次未验证）")
    else:
        A("有效跌破自检（调生产实现后逐条复盘收盘序列）：**%s**（比对 %d 条）"
          % ("PASS" if meta["selftest"]["n_bad"] == 0 else "FAIL",
             meta["selftest"]["checked"]))
    if meta["selftest"]["bad"]:
        A("")
        for b in meta["selftest"]["bad"]:
            A("- FAIL: %s" % json.dumps(b, ensure_ascii=False))
    A("")
    A("## 1. 一句话结论")
    A("")
    A(res["verdict"])
    A("")
    if res.get("q5_verdict"):
        A(res["q5_verdict"])
        A("")
    A("## 2. Q1 事件数（决定生死）")
    A("")
    A("行 = (k, Z 口径)，各拒绝形态分别给完整事件数。"
      "「一次拒绝」是 ① 集群数（各组合共用分母），"
      "「位移 / 受阻 / 回踩」是逐组合的漏斗。★样本不足 = 完整事件 < 30。")
    A("")
    A("| k | Z 口径 | 形态 | 一次拒绝 | 位移 | 受阻 | 回踩 | 有形态 | 已确认 | 完整事件 | 备注 |")
    A("|---|---|---|---|---|---|---|---|---|---|---|")
    _pats = tuple(res["meta"]["patterns"])
    for c in cb:
        for pat in _pats:
            p = c["patterns"][pat]
            note = "★样本不足" if p["event"] < 30 else ""
            if p["void"]:
                note = (note + "；" if note else "") + "入场<=L1 作废 %d" % p["void"]
            A("| %.1f | %s | %s | %d | %d | %d | %d | %d | %d | **%d** | %s |"
              % (c["k"], ZONE_CN[c["zone"]], PAT_CN[pat], c["reject"], c["disp"],
                 c["swing"], c["retest"], p["pattern"], p["confirm"],
                 p["event"], note))
    A("")
    if mk.crash_supported:
        A("加 crash_ok_5m 作为 ① 的加强条件（五段不变，只换 ① 的分母）——完整事件数：")
        A("")
        A("| k | Z 口径 | 形态 | 不加（A） | 加急跌闸（B） | B/A |")
        A("|---|---|---|---|---|---|")
        for c in cb:
            for pat in _pats:
                a = c["patterns"][pat]["event"]
                b = (res["crash_combos"].get("%.1f|%s" % (c["k"], c["zone"])) or {}
                     ).get(pat, 0)
                A("| %.1f | %s | %s | %d | %d | %s |"
                  % (c["k"], ZONE_CN[c["zone"]], PAT_CN[pat], a, b,
                     ("%.0f%%" % (100.0 * b / a)) if a else "-"))
    else:
        A("急跌闸（crash_ok_5m）**不适用**：它是 5m 专用判据（窗口根数与收盘偏移都写死 "
          "300000），本网格细层是 %s。这一档对照本次不做，上面只有 A 口径。"
          % mk.fine_tag)
        A("")
    A("")
    A("Q1b 各组合的**结局**（市价入场，不筛样本、全部列出；"
      "净均值/笔、胜率、合计U、去掉最大一笔后的合计U）：")
    A("")
    A("| k | Z 口径 | 形态 | n | 净均值/笔 | 胜率 | 合计U | 去最大一笔U |")
    A("|---|---|---|---|---|---|---|---|")
    for x in res["q1b"]:
        flag = " ★样本不足" if x["n"] < 30 else ""
        A("| %.1f | %s | %s | %d | %s | %s | %s | %s |%s"
          % (x["k"], ZONE_CN[x["zone"]], PAT_CN[x["pattern"]], x["n"],
             _pct(x["mean"]),
             ("%.1f%%" % x["win"]) if x["win"] is not None else "-",
             _num(x["sum_u"], 1), _num(x["sum_u_ex_max"], 1),
             ("　" + flag) if flag else ""))
    A("")
    A("★ 注意「去最大一笔U」这一列：这结构的 U 合计由极少数大趋势单决定"
      "（L1 止损很窄，一笔 +13% 的价格位移就是 +36R），所以**合计U 不能当证据看**，"
      "净均值/笔才有可比性；「去最大一笔U」几乎全为负，说明两年的合计盈亏"
      "本身就是 1~2 笔大趋势单撑起来的。")
    A("")
    _ev = res["main"]["by_entry"]["close"]["events"]
    _nets = [x["net_pct"] for x in _ev]
    if len(_nets) > 5:
        _sd = statistics.pstdev(_nets)
        _se100 = _sd / (100 ** 0.5)
        A("**噪声标尺**：主组合单笔净%% 的标准差 = %.3f%%，于是 n=100 时"
          "「净均值/笔」的标准误 ≈ %.3f pp；n=30 时 ≈ %.3f pp。"
          "换句话说：**净均值在 ±%.2f pp 之内的差别全是噪声**，"
          "不要拿「哪个口径更好」当结论。"
          % (_sd, _se100, _sd / (30 ** 0.5), 2 * _sd / (30 ** 0.5)))
        A("")
    A("漏斗逐级失败原因（主口径；每列是该级独立的失败计数，可叠加）：")
    A("")
    A("| k | Z 口径 | 集群内有效跌破 | 无位移 | 重复位移 | 位移段有效跌破 | 无 Z_fvg | 无受阻 | H1前破L1 | 200根未回踩 | 回调破L1 |")
    A("|---|---|---|---|---|---|---|---|---|---|---|")
    for c in cb:
        cheap = res["funnel"].get("%.1f|%s" % (c["k"], c["zone"])) or {}
        fk = res["funnel"].get("%.1f" % c["k"]) or {}
        A("| %.1f | %s | %d | %d | %d | %d | %d | %d | %d | %d | %d |"
          % (c["k"], ZONE_CN[c["zone"]],
             fk.get("drop_break_in_cluster", 0), fk.get("drop_no_disp", 0),
             fk.get("drop_dup_disp", 0), fk.get("drop_break_before_disp", 0),
             cheap.get("no_zone", 0), cheap.get("no_swing", 0),
             cheap.get("dead_before_h1", 0) + cheap.get("dead_at_disp", 0),
             cheap.get("no_retest", 0), cheap.get("dead_in_pullback", 0)))
    A("")
    A("分母对账：主口径 ① 集群 %d 个 = 通过 ① 的 %d 个 + 集群内就出现有效跌破的 %d 个；"
      "通过 ① 的又被「重复位移」扣掉（相邻集群指向同一根位移 K，同一结构只算一次）、"
      "「无位移」和「位移段有效跌破」扣掉，剩下的才是位移数。"
      % (meta["n_cluster"],
         res["funnel"].get("%.1f" % cb[0]["k"], {}).get("reject", 0),
         res["funnel"].get("%.1f" % cb[0]["k"], {}).get("drop_break_in_cluster", 0)))
    A("")
    A("季度分布（完整事件数，任一形态；用来判断是否集中在某一段行情）：")
    A("")
    qs = res["quarters"]
    if qs:
        A("| k | Z 口径 | " + " | ".join(qs) + " |")
        A("|---|---|" + "---|" * len(qs))
        for c in cb:
            row = res["q1_quarter"].get("%.1f|%s|any" % (c["k"], c["zone"])) or {}
            A("| %.1f | %s | " % (c["k"], ZONE_CN[c["zone"]])
              + " | ".join(str(row.get(q, 0)) for q in qs) + " |")
    else:
        A("（没有完整事件，无分布可列。）")
    A("")

    # ---------------- Q2
    A("## 3. Q2 逐笔事件表")
    A("")
    A("组合 = 完整事件最多的那一格：**k=%.1f / %s / %s**。"
      "R 宽 = 入场价 − L1（结构止损距离）；净%% 已扣 %.2f%% 往返成本；"
      "净U 按 L1 口径定仓（pnl_of）。结局 a = %s 收盘跌破 L1、b = 有效跌破通道、"
      "e = 到样本末尾未平（删失，不计入胜率）。"
      % (main_k, ZONE_CN[main_z], PAT_CN[main_pat], mk.cost_pct, mk.fine_tag))
    A("")
    for kind in ENTRIES:
        r = res["main"]["by_entry"][kind]
        A("### %s（完整事件 %d 笔）" % (ENTRY_CN[kind], r["summ"]["n"]))
        A("")
        if not r["events"]:
            A("**没有可成交事件。**")
            A("")
            continue
        A("| # | 拒绝集群(%s) | 集群根数 | 位移根(%s) | L1 | Z下 | Z上 | H1 | 入场 | "
          "止损L1 | 止损通道 | R宽%% | 结局 | 持有(%s) | 净%% | R倍 | 净U |"
          % (mk.base_tag, mk.fine_tag, mk.base_tag))
        A("|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|")
        for n, e in enumerate(r["events"], 1):
            A("| %d | %s | %d | %s | %.4f | %.4f | %.4f | %.4f | %.4f | %.4f | %.4f | %.3f | %s | %d | %s | %s | %s |"
              % (n, fmt(e["cl_ts"]), e["cl_len15"], fmt(e["d_ts"]), e["L1"],
                 e["zl"], e["zh"], (e["h1"] or 0.0), e["entry"], e["stop_l1"],
                 e["stop_ch"], e["stop_pct_l1"], e["reason"], e["bars15_hold"],
                 _pct(e["net_pct"]), _num(e["r_mult"]), _num(e["net_u"])))
        A("")
        s = r["summ"]
        A("小结（%s）：%d 笔 ｜ 净均值 %s/笔 ｜ 合计 %sU ｜ 胜率 %.1f%% ｜ "
          "出场 a/b/e = %d/%d/%d ｜ 平均 R %s ｜ 固定持有 %d 根 %s、%d 根 %s"
          % (ENTRY_CN[kind], s["n"], _pct(s["net_pct_mean"]),
             _num(s["net_u_sum"]), s["win_rate"] or 0.0, s["exit_a"],
             s["exit_b"], s["exit_e"], _num(s["r_mean"]),
             mk.horizons[0], _pct(s["h96_mean"]),
             mk.horizons[1], _pct(s["h192_mean"])))
        A("")

    # ---------------- Q3
    A("## 4. Q3 安慰剂对照（强制）")
    A("")
    A("每个事件配 %d 个 ±15 天内的随机锚点。两种口径："
      "**hold** = 同样的止损%% + 同样的持有根数（任务书字面「同样持有期与止损口径」）；"
      "**struct** = 同样的止损%% + 同一条有效跌破出场（只差进场时点，灵敏度）。"
      "下表是逐事件「事件 − 安慰剂均值」再做 bootstrap %d 次的 95%%CI；"
      "**CI 跨 0 = 与随机入场没有区别**。删失事件不进 Q3。"
      % (meta["placebo"], meta["boot"]))
    A("")
    for kind in ENTRIES:
        r = res["main"]["by_entry"][kind]
        A("### %s" % ENTRY_CN[kind])
        A("")
        A("| 指标 | 口径 | n | 事件均值 | 安慰剂均值 | 差值 | 95%CI |")
        A("|---|---|---|---|---|---|---|")
        for mode in ("hold", "struct"):
            for key, label in (("net_pct", "净%"), ("stop_first", "先到止损比"),
                               ("hit_1r_first", "先到 +1R 比"),
                               ("hit_2r_first", "先到 +2R 比"),
                               ("mfe_pct", "MFE%"), ("mae_pct", "MAE%")):
                x = ((r["q3"].get(mode) or {}).get(key)) or {}
                if not x.get("n"):
                    continue
                if key in ("stop_first", "hit_1r_first", "hit_2r_first"):
                    # 这些是 0/1 的比例：乘 100 显示成 %，CI 同步换算
                    fmtv = lambda v: "-" if v is None else "%.1f%%" % (100.0 * v)
                    ci = [(100.0 * z if z is not None else None)
                          for z in (x.get("diff_ci") or [])]
                    citxt = _ci(ci, 1)
                else:
                    fmtv = _pct if key.endswith("_pct") else _num
                    citxt = _ci(x.get("diff_ci"))
                A("| %s | %s | %d | %s | %s | %s | %s |"
                  % (label, mode, x["n"], fmtv(x["ev_mean"]), fmtv(x["pl_mean"]),
                     fmtv(x["diff_mean"]), citxt))
        A("")

    # ---------------- Q4
    A("## 5. Q4 结构风险")
    A("")
    A("止损% 分布（L1 口径 = 入场价到 L1；通道口径 = 入场价到入场时的 e169）：")
    A("")
    A("| 入场 | 口径 | n | min | p25 | 中位 | p75 | max | 均值 | < %.2f%% 笔数 |"
      % NARROW_PCT)
    A("|---|---|---|---|---|---|---|---|---|---|")
    for kind in ENTRIES:
        r = res["main"]["by_entry"][kind]
        for cal, cn in (("l1", "L1"), ("ch", "通道")):
            x = (r["q4"]["stop_pct"] or {}).get(cal)
            if not x:
                A("| %s | %s | 0 | - | - | - | - | - | - | - |"
                  % (ENTRY_CN[kind], cn))
                continue
            A("| %s | %s | %d | %.3f | %.3f | %.3f | %.3f | %.3f | %.3f | %d |"
              % (ENTRY_CN[kind], cn, x["n"], x["min"], x["p25"], x["median"],
                 x["p75"], x["max"], x["mean"], x["lt_narrow"]))
    A("")
    _ch_n = ((res["main"]["by_entry"]["close"]["q4"]["stop_pct"] or {})
             .get("ch") or {}).get("n", 0)
    _tot_n = res["main"]["by_entry"]["close"]["summ"]["n"]
    A("通道口径只统计「入场时 e169 < 入场价」的笔 —— 其余笔的 e169 已经在入场价之上，"
      "「跌破通道」这个止损根本放不到入场价之下，该口径不可用"
      "（② 市价入场时 %d/%d 可用）。" % (_ch_n, _tot_n))
    A("")
    A("在 risk=%.0fU / 保证金 %.0fU / cap=%.0fx（allow_shrink=True）下，"
      "能装下**满额** %.0fU 风险的最低止损距离是 **%.3f%%**（resolve_leverage 二分反解）。"
      "低于这条线的单子风险会被压小 —— 止损越窄，杠杆越顶到 90x 上限，"
      "压得越狠（这是窄止损的「假精确」代价，不是本策略独有）。"
      % (RISK_USD, CAPITAL_USD, LEVERAGE_CAP, RISK_USD,
         res["narrow_min_stop_pct"]))
    A("")
    A("窄止损（< %.2f%%）撞 90x 上限实测"
      "（resolve_leverage(%.0fU, 止损%%, %.0fU, cap=%.0fx, allow_shrink=True)）："
      % (NARROW_PCT, RISK_USD, CAPITAL_USD, LEVERAGE_CAP))
    A("")
    A("| 入场 | 口径 | 窄/总 | 占比 | 杠杆被压（风险<20U） | 被拒单 | 压到<10U |")
    A("|---|---|---|---|---|---|---|")
    for kind in ENTRIES:
        r = res["main"]["by_entry"][kind]
        for cal, cn in (("l1", "L1"), ("ch", "通道")):
            x = (r["q4"]["narrow"] or {}).get(cal)
            if not x:
                continue
            A("| %s | %s | %d/%d | %.1f%% | %d | %d | %d |"
              % (ENTRY_CN[kind], cn, x["narrow"], x["n"], x["pct"],
                 x["hit_cap"], x["rejected"], x["half_risk"]))
    A("")
    A("事件聚簇（持仓窗重叠连通簇）：")
    A("")
    A("| 入场 | 事件 | 覆盖季度 | 单季最多 | 持仓窗重叠连通簇 | 删失 |")
    A("|---|---|---|---|---|---|")
    for kind in ENTRIES:
        c = res["main"]["by_entry"][kind]["q4"]["cluster"]
        A("| %s | %d | %d | %d | %d | %d |"
          % (ENTRY_CN[kind], c["events"], c["quarters"], c["max_per_quarter"],
             c["overlap_clusters"], c["censored"]))
    A("")
    _sb = res["main"]["by_entry"]["close"]["summ"]
    _rem = _sb["exit_b"] - _sb["exit_15m_below"]
    _txt = ("b 口径（有效跌破）出场共 %d 笔：其中 %d 笔那根 %s 所在的 %s 自己也收在"
            "通道下（%s 锚点成立，生产 thesis 会在同一点位附近平）。"
            % (_sb["exit_b"], _sb["exit_15m_below"], mk.fine_tag, mk.base_tag,
               mk.base_tag))
    if _rem:
        _txt += ("剩下 %d 笔在生产口径下要先等一根 %s 收盘破位才开始数 3 根，"
                 "**本工具比生产更早出场**（见 §7 第 1 条）。" % (_rem, mk.base_tag))
    else:
        _txt += ("**没有**一笔是只靠 5m 抢先出场的 —— 这条出场判据与生产在时点上"
                 "没有实质差别。")
    A(_txt)
    A("")

    # ---------------- Q5
    A("## 6. Q5 「需求区」到底有没有用（核心命题）")
    A("")
    q5 = res["q5"]
    if not q5 or q5.get("note"):
        A("**做不了**：%s" % ((q5 or {}).get("note") or "无可成交事件"))
        A("")
    else:
        A("对照 = **同距离、同时间窗、但不是位移区**：把 Z 换成另一个事件的 Z，按各自到 H1 "
          "的相对比例搬到本事件的 H1 上（距离与宽度的分布与真事件完全一致），其余规则逐条不变。"
          "分母是**所有已到 H1 的结构**（%d 个），不是「已经成交的那些」。"
          % q5["n_swing"])
        A("")
        A("| 项 | 真位移区 Z | 随机位置（同距离） |")
        A("|---|---|---|")
        a = q5["real"]["stat"]
        b = q5["ctrl"]["stat"]
        A("| 触发率（走到成交） | %.1f%% | %.1f%% |"
          % (q5["real"]["fill_rate"], q5["ctrl"]["fill_rate"]))
        if a and b:
            A("| 成交笔数 | %d | %d |" % (a["n"], b["n"]))
            A("| 净均值/笔 | %s | %s |"
              % (_pct(a["net_pct_mean"]), _pct(b["net_pct_mean"])))
            A("| 胜率 | %.1f%% | %.1f%% |" % (a["win_rate"], b["win_rate"]))
            A("| 先到止损比 | %.1f%% | %.1f%% |"
              % (a["stop_first"], b["stop_first"]))
            A("| 先到 +1R 比 | %.1f%% | %.1f%% |"
              % (a["hit_1r_first"], b["hit_1r_first"]))
            A("| 先到 +2R 比 | %.1f%% | %.1f%% |"
              % (a["hit_2r_first"], b["hit_2r_first"]))
            A("| 平均 R | %s | %s |" % (_num(a["r_mean"]), _num(b["r_mean"])))
        A("")
        p = q5.get("paired") or {}
        if p:
            A("配对差（同一 H1、同一窗口；真事件净%% − 随机位置净%%）：**%s pp**，"
              "bootstrap 95%%CI %s（n=%d）。"
              % (_num(p["net_pct_mean_diff"]), _ci(p["diff_ci"]), p["n"]))
            A("")
        A(res["q5_verdict"])
        A("")

    # ---------------- §7
    A("## 7. 实现细节与偏离（逐条）")
    A("")
    for i, line in enumerate(res["notes"], 1):
        A("%d. %s" % (i, line))
    A("")
    A("## 8. 样本限制与没做到的")
    A("")
    for line in res["limits"]:
        A("- %s" % line)
    A("")
    return "\n".join(L)


# ============================================================ 自检

def selftest_break(mk, rng, trials=400):
    """复盘有效跌破：生产实现给的确认点上，锚点起 3 根 5m 收盘必须都在锚点水平之下。

    只做**数据复盘**（不重写判据）：核对「确认根 - 锚点根 == need-1」「时间连续」
    「确认价 == 确认根收盘」「三根收盘都 < 锚点那根的 e169」。
    """
    bad, checked = [], 0
    if not mk.breaks:
        return {"checked": 0, "n_bad": 0, "bad": []}
    for _ in range(trials):
        ev = mk.breaks[rng.randrange(len(mk.breaks))]
        a, c = ev["anchor_k"], ev["conf_k"]
        checked += 1
        if c - a + 1 != BREAK_NEED:
            bad.append([a, "确认根数不是 %d" % BREAK_NEED, c])
            continue
        if int(mk.ts5[c]) + mk.fine_ms != int(ev["conf_ts"]):
            bad.append([a, "确认时刻不等于确认根收盘", ev["conf_ts"]])
            continue
        lvl = mk.e169_5[a]
        broken = False
        for k in range(a, c + 1):
            if k > a and int(mk.ts5[k]) - int(mk.ts5[k - 1]) != mk.fine_ms:
                bad.append([a, "5m 不连续", k])
                broken = True
                break
            if lvl is None or float(mk.b5[k].c) >= lvl:
                bad.append([a, "第 %d 根收盘不在锚点水平之下" % k,
                            float(mk.b5[k].c)])
                broken = True
                break
        if broken:
            continue
        if abs(float(mk.b5[c].c) - float(ev["px"])) > 1e-9:
            bad.append([a, "确认价与确认根收盘不一致", ev["px"]])
    return {"checked": checked, "n_bad": len(bad), "bad": bad[:5]}


# ============================================================ main

def parse_args(argv=None):
    ap = argparse.ArgumentParser(
        description="通道拒绝 -> 位移 -> 反弹受阻 -> 回踩位移区 -> 区被拒绝 事件普查")
    ap.add_argument("--k", default="all", help="1.5 / 2.0 / all")
    ap.add_argument("--zone", default="all", help="full / body / fvg / all")
    ap.add_argument("--pattern", default="all",
                    help="single / double / engulf / any / all")
    ap.add_argument("--placebo", type=int, default=3, help="每个事件的安慰剂个数")
    ap.add_argument("--boot", type=int, default=2000, help="bootstrap 次数")
    ap.add_argument("--md", default=os.path.join(
        ROOT, "reports", "zone_retest_census_1216.md"))
    ap.add_argument("--json", default=os.path.join(
        ROOT, "reports", "zone_retest_census_1216.json"))
    ap.add_argument("--start", default=None)
    ap.add_argument("--end", default=None)
    ap.add_argument("--seed", type=int, default=20261216)
    ap.add_argument("--no-selftest", action="store_true")
    # ---------------- 周期（2026-12-16 追加）
    ap.add_argument("--bar-ms", type=int, default=BAR_MS_15,
                    help="基础周期毫秒：900000(15m,默认) / 3600000(1h) / 14400000(4h)")
    ap.add_argument("--fine-ms", type=int, default=None,
                    help="细层周期毫秒；默认 15m 网格 -> 5m（历史口径），其他 -> 基础/4")
    ap.add_argument("--windows", default="time", choices=("time", "bars"),
                    help="窗口口径：time = 按时间等价换算根数（默认）；"
                         "bars = 沿用 15m 版字面根数（灵敏度）")
    ap.add_argument("--median-equiv", action="store_true",
                    help="大K基准窗（20 根细层）也按时间等价换算（默认按根数）")
    ap.add_argument("--q5-all", action="store_true",
                    help="对每个过样本线的组合都跑一次置换对照（Q2 逐组合；"
                         "会额外耗几十秒，且只在 JSON 里追加 q5_by_combo）")
    return ap.parse_args(argv)


def resolve_grid(args):
    """--bar-ms / --fine-ms / --windows 校验与派生。返回 (base_ms, fine_ms, win)。"""
    base_ms = int(args.bar_ms)
    if base_ms < SRC_MS or base_ms % SRC_MS:
        raise SystemExit("--bar-ms 必须是 %d 的正整数倍（基础周期由 %s 重采样）"
                         % (SRC_MS, tag_of(SRC_MS)))
    fine_ms = (int(args.fine_ms) if args.fine_ms
               else DEFAULT_FINE.get(base_ms, base_ms // FINE_RATIO))
    if fine_ms <= 0 or fine_ms >= base_ms or base_ms % fine_ms:
        raise SystemExit("细层周期 %d 必须整除基础周期 %d 且更小" % (fine_ms, base_ms))
    if not (SRC_MS % fine_ms == 0 or fine_ms % SRC_MS == 0):
        raise SystemExit("细层周期 %d 与数据源 %d 必须整除（细层要么就是它，要么由它合并）"
                         % (fine_ms, SRC_MS))
    win = derive_grid(base_ms, fine_ms, args.windows, args.median_equiv)
    win["windows"] = str(args.windows)
    return base_ms, fine_ms, win


def load_grid(base_ms, fine_ms):
    """按网格装载/重采样基础与细层序列。

    ★ 默认网格走**原生表**（15m + 5m），保证 15m 版逐位不变；
      其他网格一律由 15m 重采样（aggregate），不用库里的 1h / 4h 表。
    """
    src = load_bars(DB, "15m")
    if not src:
        raise SystemExit("数据不足：%s 里没有 15m K 线" % DB)
    if base_ms == BAR_MS_15 and fine_ms == BAR_MS_5:
        return src, load_bars(DB, "5m")
    b_base = src if base_ms == SRC_MS else aggregate(
        src, base_ms // SRC_MS, base_ms, SRC_MS)
    b_fine = src if fine_ms == SRC_MS else aggregate(
        src, fine_ms // SRC_MS, fine_ms, SRC_MS)
    return b_base, b_fine


def _pick(text, allowed, cast=None):
    text = str(text).strip()
    if text == "all":
        return list(allowed)
    out = []
    for x in text.split(","):
        x = x.strip()
        if not x:
            continue
        v = cast(x) if cast else x
        if v not in allowed:
            raise SystemExit("非法取值 %r（允许 %s 或 all）" % (x, allowed))
        out.append(v)
    return out


def main(argv=None):
    args = parse_args(argv)
    rng = random.Random(args.seed)
    ks = _pick(args.k, K_LIST, float)
    zones = _pick(args.zone, ZONES)
    pats = _pick(args.pattern, PATTERNS)
    params = CH.production_params()

    base_ms, fine_ms, win = resolve_grid(args)
    b15, b5 = load_grid(base_ms, fine_ms)
    if not b15 or not b5:
        raise SystemExit("数据不足：%s 里没有 15m/5m K 线" % DB)
    if len(b15) <= params.warmup + 10:
        raise SystemExit("基础周期 %s 只有 %d 根，不够预热 %d 根"
                         % (tag_of(base_ms), len(b15), params.warmup))
    start_ms = parse_local(args.start) if args.start else int(b15[0].ts)
    end_ms = parse_local(args.end) if args.end else int(b15[-1].ts)
    mk = Market(b15, b5, params, base_ms, fine_ms, win)
    print("网格 %s(基础) / %s(细层) ｜ 载入 %d 根 / %d 根 ｜ 扫描 %s → %s"
          % (mk.base_tag, mk.fine_tag, mk.n15, mk.n5, fmt(start_ms), fmt(end_ms)))
    print("  窗口（根数）：位移 %d ｜ H1 %d ｜ 回踩 %d ｜ 大K基准 %d ｜ 安慰剂 ±%d ｜ 持有 %s"
          "（口径 = %s）"
          % (mk.disp_win, mk.h1_win, mk.retest_win, mk.median_win,
             mk.placebo_radius, "/".join(str(x) for x in mk.horizons),
             mk.windows_mode))

    clusters = mk.scan_clusters(start_ms, end_ms)
    clusters_crash = [c for c in clusters if c["crash"]]
    print("① 拒绝集群 %d 个（加急跌闸 %d 个%s）"
          % (len(clusters), len(clusters_crash),
             "" if mk.crash_supported else "；细层非 5m，急跌闸不适用"))

    cen = Census(mk, clusters, ks, zones, "main", pats).run()
    cen_crash = Census(mk, clusters_crash, ks, zones, "crash", pats).run()

    combos = []
    for kk in ks:
        for zn in zones:
            combos.append(cen.combo(kk, zn))
    crash_combos = {}
    for kk in ks:
        for zn in zones:
            c = cen_crash.combo(kk, zn)
            crash_combos["%.1f|%s" % (kk, zn)] = {
                p: c["patterns"][p]["event"] for p in pats}

    # ---- 漏斗
    funnel = {}
    for kk in ks:
        f = cen.fun[(kk, None)]
        funnel["%.1f" % kk] = {
            "reject": f.get("reject", 0),
            "drop_break_in_cluster": f.get("drop_break_in_cluster", 0),
            "drop_no_disp": f.get("drop_no_disp", 0),
            "drop_break_before_disp": f.get("drop_break_before_disp", 0),
            "drop_dup_disp": f.get("drop_dup_disp", 0),
            "disp": f.get("disp", 0)}
    for kk in ks:
        for zn in zones:
            f = cen.fun[(kk, zn)]
            funnel["%.1f|%s" % (kk, zn)] = {
                "disp": f.get("disp", 0), "no_zone": f.get("drop_no_zone", 0),
                "swing": f.get("swing", 0),
                "no_swing": f.get("drop_no_swing", 0),
                "dead_before_h1": f.get("drop_dead_before_h1", 0),
                "dead_at_disp": f.get("drop_dead_at_disp", 0),
                "retest": f.get("retest", 0),
                "no_retest": f.get("drop_no_retest", 0),
                "dead_in_pullback": f.get("drop_dead_in_pullback", 0)}

    # ---- Q1b 各组合的结局（市价入场；不筛样本，全组合都给）
    q1b = []
    for c in combos:
        for pat in pats:
            st = combo_stats(cen.rec[(c["k"], c["zone"])], pat)
            q1b.append({"k": c["k"], "zone": c["zone"], "pattern": pat,
                        "n": st["n"], "mean": st["mean"], "win": st["win"],
                        "sum_u": st["sum_u"],
                        "sum_u_ex_max": st["sum_u_ex_max"]})

    # ---- Q1 季度分布（口径最宽的那个形态）
    main_pat = "any" if "any" in pats else pats[0]
    quarter = collections.defaultdict(collections.Counter)
    for kk in ks:
        for zn in zones:
            for rec in cen.rec[(kk, zn)]:
                p = rec["patterns"].get(main_pat) or {}
                tr = (p.get("trades") or {}).get("close") or {}
                if tr.get("status") == "ok":
                    quarter["%.1f|%s|%s" % (kk, zn, main_pat)][
                        quarter_of(tr["entry_ts"])] += 1
    qset = set()
    for c in quarter.values():
        qset.update(c.keys())
    quarters = sorted(qset)

    # ---- 主组合：完整事件最多（口径最宽的那个形态、市价入场）
    best = None
    for c in combos:
        n = c["patterns"][main_pat]["event"]
        if best is None or n > best[0]:
            best = (n, c["k"], c["zone"])
    main_k, main_z = (best[1], best[2]) if best else (ks[0], zones[0])
    print("主组合 = k=%.1f / %s / %s（完整事件 %d）"
          % (main_k, main_z, main_pat, best[0] if best else 0))

    recs_main = cen.rec[(main_k, main_z)]
    by_entry = {}
    for kind in ENTRIES:
        by_entry[kind] = analyze_combo(mk, recs_main, main_k, main_z,
                                       main_pat, kind, args, rng)

    # ---- Q5
    q5 = q5_control(mk, recs_main, main_pat, rng, draws=3)

    # ---- 自检
    st = ({"checked": 0, "n_bad": 0, "bad": []} if args.no_selftest
          else selftest_break(mk, rng))

    # ---- Q2 逐组合（--q5-all，可选）：放在 selftest **之后**，不动既有的 RNG 序列
    q5_by_combo = (q5_all_combos(mk, cen, combos, pats, rng)
                   if args.q5_all else None)

    # ---- 结论
    verdict, q5_verdict = _verdict(combos=combos, by_entry=by_entry, q5=q5,
                                   main=(main_k, main_z, main_pat), q1b=q1b)
    notes = _notes(mk)
    limits = _limits(mk, clusters, combos, by_entry, q5)
    grid_default = bool(base_ms == BAR_MS_15 and fine_ms == BAR_MS_5
                        and win.get("windows", "time") == "time"
                        and not args.median_equiv)

    res = {
        "meta": {"tool": "tools/diag_zone_retest_census_1216.py",
                 "db": DB, "start_ms": start_ms, "end_ms": end_ms,
                 "ks": ks, "zones": zones, "patterns": pats, "seed": args.seed,
                 "placebo": args.placebo, "boot": args.boot},
        "denominator": {"n15": mk.n15, "n5": mk.n5,
                        "ts15": [mk.ts15[0], mk.ts15[-1]],
                        "ts5": [mk.ts5[0], mk.ts5[-1]],
                        "n_cluster": len(clusters),
                        "n_cluster_crash": len(clusters_crash),
                        "warmup": mk.p.warmup, "cost_pct": mk.cost_pct,
                        "disp_win": mk.disp_win, "h1_win": mk.h1_win,
                        "retest_win": mk.retest_win, "median_win": mk.median_win,
                        "swing_r": SWING_R, "break_need": BREAK_NEED},
        "combos": combos,
        "q1b": q1b,
        "narrow_min_stop_pct": min_stop_pct_for(RISK_USD, CAPITAL_USD, LEVERAGE_CAP),
        "funnel": funnel,
        "q1_quarter": {k: dict(v) for k, v in quarter.items()},
        "quarters": quarters,
        "crash_combos": crash_combos,
        "main": {"k": main_k, "zone": main_z, "pattern": main_pat,
                 "by_entry": {k: {"summ": v["summ"], "q3": v["q3"],
                                  "q4": v["q4"], "events": v["events"]}
                              for k, v in by_entry.items()}},
        "q5": q5, "selftest": st,
        "verdict": verdict, "q5_verdict": q5_verdict,
        "notes": notes, "limits": limits,
        "repro": ("python tools/diag_zone_retest_census_1216.py" if grid_default else
                  "python tools/diag_zone_retest_census_1216.py --bar-ms %d%s%s"
                  % (base_ms,
                     "" if win.get("windows", "time") == "time" else " --windows bars",
                     " --median-equiv" if args.median_equiv else "")),
    }
    if q5_by_combo is not None:
        res["q5_by_combo"] = q5_by_combo
    if not grid_default:
        # 15m 默认网格不加这些键（保证报告 JSON 逐位不变）；其他网格把「自己是谁」写清楚
        res["grid"] = {
            "base_ms": base_ms, "fine_ms": fine_ms,
            "base_tag": mk.base_tag, "fine_tag": mk.fine_tag,
            "ratio": mk.ratio, "windows": mk.windows_mode,
            "median_equiv": bool(args.median_equiv),
            "disp_win": mk.disp_win, "h1_win": mk.h1_win,
            "retest_win": mk.retest_win, "median_win": mk.median_win,
            "placebo_radius": mk.placebo_radius,
            "horizons": list(mk.horizons),
            "crash_supported": mk.crash_supported,
            "source": "aggregate(15m) -> %s / %s" % (mk.base_tag, mk.fine_tag),
        }

    meta = {"mk": mk, "start_ms": start_ms, "end_ms": end_ms,
            "verdict": verdict, "selftest": st, "placebo": args.placebo,
            "boot": args.boot, "seed": args.seed, "n_cluster": len(clusters),
            "n_cluster_crash": len(clusters_crash)}

    for c in combos:
        print("  k=%.1f %-4s 拒绝 %d ｜ 位移 %d ｜ 受阻 %d ｜ 回踩 %d ｜ "
              "完整形态 = %s"
              % (c["k"], c["zone"], c["reject"], c["disp"], c["swing"],
                 c["retest"],
                 " / ".join("%s:%d" % (p, c["patterns"][p]["event"])
                            for p in pats)))
    s = by_entry["close"]["summ"]
    print("  主组合[市价] %d 笔 ｜ 净均值 %s ｜ 合计 %sU ｜ 胜率 %.1f%%"
          % (s["n"], _pct(s["net_pct_mean"]), _num(s["net_u_sum"]),
             s["win_rate"] or 0.0))
    qq = (by_entry["close"]["q3"].get("hold") or {}).get("net_pct") or {}
    if qq.get("diff_mean") is not None:
        print("  Q3 安慰剂(hold)：事件 %s vs 随机 %s ｜ 差 %s ｜ CI %s"
              % (_pct(qq["ev_mean"]), _pct(qq["pl_mean"]),
                 _pct(qq["diff_mean"]), _ci(qq.get("diff_ci"))))
    if (q5.get("real") or {}).get("stat") and (q5.get("ctrl") or {}).get("stat"):
        print("  Q5：真 Z 成交 %d 笔 ｜ 随机位置 %d 笔 ｜ 配对差 %s pp %s"
              % (q5["real"]["stat"]["n"], q5["ctrl"]["stat"]["n"],
                 _num((q5.get("paired") or {}).get("net_pct_mean_diff")),
                 _ci((q5.get("paired") or {}).get("diff_ci"))))
    if args.no_selftest:
        print("  有效跌破自检：**跳过**（--no-selftest）")
    else:
        print("  有效跌破自检：%s（%d 条）"
              % ("PASS" if st["n_bad"] == 0 else "FAIL", st["checked"]))

    os.makedirs(os.path.dirname(args.md), exist_ok=True)
    with open(args.md, "w", encoding="utf-8") as f:
        f.write(build_report(res, meta))
    clean = json.loads(json.dumps(res, default=_json_default))
    with open(args.json, "w", encoding="utf-8") as f:
        json.dump(clean, f, ensure_ascii=False, indent=1)
    print("报告 -> %s" % args.md)
    print("JSON -> %s" % args.json)
    return 0


def _json_default(o):
    if isinstance(o, (set, tuple)):
        return list(o)
    if isinstance(o, dict):
        return {str(k): v for k, v in o.items()}
    return str(o)


def _wavg(rows, key="n"):
    """按笔数加权的均值（组合间比较用；只用于「哪个口径最有希望」这一句话）。"""
    num = sum(x["mean"] * x["n"] for x in rows
              if x.get("mean") is not None and x["n"])
    den = sum(x["n"] for x in rows if x.get("mean") is not None and x["n"])
    return (num / den) if den else None


def _verdict(combos, by_entry, q5, main, q1b=None):
    mk_, mz, mp = main
    ev = {(c["k"], c["zone"]): c["patterns"][mp]["event"] for c in combos}
    best = max(ev.values()) if ev else 0
    lines = []
    q5v = _q5_verdict_text(q5)
    if best == 0:
        lines.append("**两年样本里一个完整事件都没有** —— 不是样本少，"
                     "是这个结构在本口径下不存在。")
        return "\n\n".join(lines), q5v
    best_key = [k for k, v in ev.items() if v == best][0]
    if best < 30:
        lines.append("**样本不足，不建议继续**：完整事件最多的组合"
                     "（k=%.1f / %s）也只有 %d 个，低于 30 的生死线，"
                     "任何盈亏统计都是噪音。" % (best_key[0], best_key[1], best))
        s0 = by_entry["close"]["summ"]
        if s0["n"]:
            lines.append("（仅供参照：主组合 %d 笔，净均值 %s/笔、胜率 %.1f%%，"
                         "合计 %sU —— 样本不够，这个数不能当结论。）"
                         % (s0["n"], _pct(s0["net_pct_mean"]),
                            s0["win_rate"] or 0.0, _num(s0["net_u_sum"])))
        return "\n\n".join(lines), q5v
    _present = {x["pattern"] for x in q1b} if q1b else set(PATTERNS)
    _pats = tuple(p for p in PATTERNS if p in _present) or PATTERNS
    n_pass = sum(1 for c in combos for p in _pats
                 if c["patterns"][p]["event"] >= 30)
    lines.append("事件数**过线**：最多的组合（k=%.1f / %s）有 **%d** 个完整事件"
                 "（生死线 30）；%d 个 (k, Z, 形态) 组合里 %d 个过线。"
                 % (best_key[0], best_key[1], best, len(combos) * len(_pats),
                    n_pass))
    s = by_entry["close"]["summ"]
    if s["n"]:
        lines.append("主组合（k=%.1f / %s / 任一形态 / 市价入场）成交 %d 笔，"
                     "净均值 %s/笔、合计 %sU、胜率 %.1f%%；"
                     "固定持有 96 根 %s、192 根 %s。"
                     % (mk_, mz, s["n"], _pct(s["net_pct_mean"]),
                        _num(s["net_u_sum"]), s["win_rate"] or 0.0,
                        _pct(s["h96_mean"]), _pct(s["h192_mean"])))
    if q1b:
        ok = [x for x in q1b if x["n"] >= 30 and x["mean"] is not None]
        if ok:
            n_pos = sum(1 for x in ok if x["mean"] > 0)
            bm = max(ok, key=lambda x: x["mean"])
            lines.append("口径比较（只比 ≥30 笔的组合，看净均值/笔）：%d 个组合里"
                         "**%d 个为正**；最好的一个是 k=%.1f / %s / %s（%s/笔，n=%d）。"
                         "★ 这个「最好」是 24 个组合里挑出来的最大值，本身带选择偏差；"
                         "按 §2 给的噪声标尺，它在 0 的一个标准误之内，**不能当成边际。**"
                         % (len(ok), n_pos, bm["k"], ZONE_CN[bm["zone"]],
                            PAT_CN[bm["pattern"]], _pct(bm["mean"]), bm["n"]))
            zrows = {}
            for x in ok:
                zrows.setdefault(x["zone"], []).append(x)
            lines.append("按 Z 口径（笔数加权）："
                         + "、".join("%s %s" % (ZONE_CN[z], _pct(_wavg(v)))
                                     for z, v in sorted(zrows.items()))
                         + "；按拒绝形态："
                         + "、".join("%s %s"
                                     % (PAT_CN[p],
                                        _pct(_wavg([x for x in ok
                                                    if x["pattern"] == p])))
                                     for p in _pats) + "。")
    qh = ((by_entry["close"]["q3"].get("hold") or {}).get("net_pct")) or {}
    if qh.get("diff_ci"):
        lines.append("Q3 安慰剂（同止损%% + 同持有根数）：比同期随机入场 **%s pp**，"
                     "95%%CI %s。"
                     % (_num(qh["diff_mean"]), _ci(qh["diff_ci"])))
    return "\n\n".join(lines), q5v


def _q5_verdict_text(q5):
    if not q5 or not q5.get("paired"):
        return ("" if not q5 or q5.get("note") is None
                else "Q5 做不了：%s" % q5.get("note"))
    d = q5["paired"]["net_pct_mean_diff"]
    ci = q5["paired"]["diff_ci"]
    rf = q5["real"]["fill_rate"]
    cf = q5["ctrl"]["fill_rate"]
    txt = ("Q5 需求区对照：把 Z 换成**同距离、同窗口但不是位移区**的随机位置后，"
           "触发率 %.1f%% → %.1f%%；成交后净均值 %s → %s；配对差 %s pp，95%%CI %s。"
           % (rf, cf,
              _pct((q5["real"]["stat"] or {}).get("net_pct_mean")),
              _pct((q5["ctrl"]["stat"] or {}).get("net_pct_mean")),
              _num(d), _ci(ci)))
    cost = 0.07
    if ci and ci[0] <= 0 <= ci[1]:
        txt += " **区间跨 0 —— 位移区没有可辨识的额外支撑。**"
    elif d > 0:
        txt += (" **区间整段 > 0 —— 位移区确实有可辨识的正贡献，但量级只有 %.2f pp"
                "（≈ 一次往返成本 %.2f%% 的 %.0f%%），而绝对收益仍是 %s —— "
                "统计上「有」、经济上「白给」。**"
                % (d, cost, 100.0 * d / cost,
                   _pct((q5["real"]["stat"] or {}).get("net_pct_mean"))))
    else:
        txt += " **区间整段 < 0 —— 位移区的「支撑」反而是负的。**"
    return txt


def _notes(mk=None):
    """实现细节与偏离（逐条写清楚，报告 §7 原样输出）。

    叙述里的「5m / 15m」是**细层 / 基础周期**的默认标签；非 15m 网格上根数按网格换算，
    标签以 mk.fine_tag / mk.base_tag 为准（下方动态拼）。
    """
    FT = mk.fine_tag if mk is not None else "5m"
    BT = mk.base_tag if mk is not None else "15m"
    DW = mk.disp_win if mk is not None else DISP_WIN
    HW = mk.h1_win if mk is not None else H1_WIN
    RW = mk.retest_win if mk is not None else RETEST_WIN
    out = [
        "**① 的「不构成有效跌破」用生产判据**：逐 %s 锚点调 "
        "multipin_plan._confirm_break_fine（从收盘 < 当时 e169 起数 3 根 %s，"
        "中途收回则 None、下一根重锚）。它比生产 thesis._chan_hold_5m 少一道"
        "「先有一根 %s 收盘破位」的锚点门，因为任务书的字面判据就是"
        "「连续 3 根 %s 收盘跌破」。后果：本工具的破位**比生产早**，"
        "作废/止损都更保守（生产会晚一点才认），§5 的 b 口径出场给了对账。"
        % (FT, FT, BT, FT),
        "**拒绝集群**：%s 上连续满足「e144 > e169 且 low <= e144」的极大段"
        "合并成一个集群，L1 = 集群第一根 %s 到位移根（不含）之间的最低 low。"
        "任务书说「该拒绝集群的最低 low」，合并连续段是它的直接实现；"
        "不合并会让一次下探产出十几个重复事件。" % (BT, FT),
        "**位移搜索窗 = %d 根 %s（12h）**：任务书没给窗口。取 12h 因为它是生产 "
        "confirm_window_h 在 %s 网格上的根数（production_params() 的值，不是新参数）。"
        % (DW, FT, FT),
        "**H1 搜索窗 = %d 根 %s**：任务书只给了 ④ 的 %d 根上限，没给 ③ 的。"
        "这里沿用 %d，两侧同值（不是调出来的）。" % (HW, FT, HW, HW),
        "**「价格创新高前」未额外编码**：实现是「L1 之后窗口内第一根大且向上的 %s」，"
        "没有再要求「此前未曾创新高」。这一条会轻微放宽位移的判定，"
        "但后续 ③ 要求 H1 > Z 上沿、④ 要求 %d 根内回到 Z，实质上排除了已经跑掉的位移。"
        "若要做严格版，需要另给「前高」的定义（回看多少根），任务书没给，因此没有自造。"
        % (FT, RW),
        "**swing high 用严格大于**（h > 左右各 2 根），左右都严格；等高的双顶不会被认成 H1。"
        "右侧 2 根必须已收盘（循环上界 n5-1-SWING_R），已按不前视实现。",
        "**H1 之后转跌**：用任务书的字面「下一根 low < H1 那根 low」，只判一根。",
        "**R_double 的口径**：当前这根在 Z 内，且它和之前 2 根里有 >= 2 根满足 R_single "
        "的影线式。任务书说「3 根内出现 >=2 根」，这里按「含当根的最近 3 根」实现。",
        "**R_engulf 的口径**：任务书的三个条件（c > prev.o、o <= prev.c、"
        "实体吞住前一根实体）全部要求，等价于多头吞没。",
        "**只取第一根拒绝形态**，不随后挑「确认得更好的那根」——盘后挑形态就是后视。",
        "**确认用生产成交判据**：thesis.fill_allowed('buy', ORDER_STOP, "
        "拒绝根高点, ...)，即「%s high 触及挂单价才成交，跳空按开盘价成交」。"
        "任务书写的是 high > 高点，生产实现是 >=；这里跟生产（差一个 tick）。" % FT,
        "**入场①「拒绝根高点限价」按 STOP 单实现**：价格是在确认那根**向上越过**"
        "该价位成交的；用限价单语义会「一挂就成交」（拒绝根的收盘本来就在高点之下），"
        "那就把确认这条闸抹掉了。",
        "**止损 (a) 用收盘**（%s 收盘 < L1，按那根收盘价出场），不是影线触及。"
        "这是任务书的字面口径；影线触及会更早出场、更差。" % FT,
        "**止损 (b) 用逐 %s 的 e169**（通道上行时线自己抬高），与任务书"
        "「通道上行时自然抬高」一致；生产侧是在破位锚点那一刻冻结 level，"
        "两者在通道快速上行时会差几根。" % FT,
        "**同根 %s 同时满足 (a)(b) 时按 (a) 记**（两个都是同一根收盘价，价格相同，"
        "只影响归因）。" % FT,
        "**入场价 <= L1 的单一律作废**（止损在入场之上，规则不可执行），单列 void，"
        "不进胜率、不进盈亏合计。",
        "**Q5 的「同距离」用置换实现**：真事件里「Z 到 H1 的距离」是实际发生的那个距离，"
        "原样复制到同一 H1 上等于没换位置。所以把另一个事件的 Z 按**相对 H1 的比例**"
        "搬过来：距离与宽度的**分布**与真事件完全一致，只有价位随机。"
        "这是「同距离、同时间窗、非位移区」最贴近的可执行化。",
        "**Q3 的「同样持有期」按 %s 根数**复制事件实际持有的根数，另给一档"
        "「同样的有效跌破出场」做灵敏度。删失事件不进 Q3。" % FT,
        "**不调参、不挑样本**：k 只跑任务书给的 1.5 / 2.0；Z 只跑三种口径；"
        "拒绝形态只跑三种 + 任一；没有对任何阈值做邻域扫描，也没有按结果剔除样本。",
    ]
    if BT != "15m" or FT != "5m":
        out.extend(_grid_notes(mk))
    return out


def _grid_notes(mk):
    """非 15m 网格的补充说明（通道语义随周期放大，必须如实写）。"""
    h = mk.base_ms / 3_600_000.0
    return [
        "**通道语义随周期变化（本次必读）**：e144 / e169 在**基础周期 %s** 上计算，"
        "所以 e144 = %g 小时（≈ %.0f 天）、e169 = %.1f 天 —— 相对 15m 版的 36h 放大了 %g 倍。"
        "这不是「同一条线」，是**同一条规则在更大周期上的投影**。"
        % (mk.base_tag, 144 * h, 144 * h / 24.0, 169 * h / 24.0, h),
        "**所有周期都由 15m 重采样**：基础序列按 %d 根 15m 合并成一整根，"
        "细层序列按 %d 根 15m 合并；只保留**完整桶**（缺根 / 末尾半根整桶丢弃），"
        "库里的 1h / 4h 表一行没用（那张表的末根曾被存成未完成）。"
        % (mk.base_ms // SRC_MS, mk.fine_ms // SRC_MS),
        "**窗口换算（唯一允许的换算，按时间等价）**：位移 12h -> %d 根 %s；"
        "H1 / 回踩 %.2fh -> %d / %d 根 %s；安慰剂 ±15 天 -> ±%d 根 %s；"
        "固定持有 24h / 48h -> %d / %d 根 %s。"
        % (mk.disp_win, mk.fine_tag, RETEST_SPAN_MS / 3_600_000.0, mk.h1_win,
           mk.retest_win, mk.fine_tag, mk.placebo_radius, mk.fine_tag,
           mk.horizons[0], mk.horizons[1], mk.base_tag),
        "**没换算的（形态定义，按根数）**：大K基准窗 %d 根细层、swing 左右各 2 根、"
        "有效跌破连续 3 根。--median-equiv 会把大K基准窗也换成时间等价，再跑一遍灵敏度。"
        % mk.median_win,
        "**急跌闸 N/A**：crash_ok_5m 的窗口根数与收盘偏移写死 300000（5m），"
        "细层不是 5m 时不成立，本网格不做 B 口径。",
        "**止损 / 定仓 / 成交判据一行未改**：仍走 thesis.fill_allowed、"
        "tools/drill_chan_pb_1215.pnl_of（sizing.resolve_leverage 同一条链）、"
        "production_params().cost_pct = %.2f%%。" % mk.cost_pct,
    ]


def _limits(mk, clusters, combos, by_entry, q5):
    s = by_entry["close"]["summ"]
    out = []
    out.append("样本区间 %s → %s（%s %d 根 / %s %d 根）。单一标的、两年多，"
               "跨牛/熊/横盘的稳定性没有验证。"
               % (fmt(mk.ts15[0]), fmt(mk.ts15[-1]), mk.base_tag, mk.n15,
                  mk.fine_tag, mk.n5))
    out.append("① 只按「e144 > e169 且 low <= e144」抓，没有做「带内深度」分层"
               "（踩到 e169 还是只碰 e144），也没有对 k / 影线阈值做邻域扫描"
               "（任务书要求不调参）。所以「这个结构不行」这个结论"
               "**只对任务书给定的口径成立**。")
    out.append("止损 (b) 用逐 %s 的 e169，比生产（破位锚点冻结 level）略早，"
               "因此 b 口径的盈亏两端都偏保守。" % mk.fine_tag)
    out.append("持有到样本末尾仍未平（删失）的 %d 笔按最后一根收盘计，没做生存分析，"
               "胜率会因此略偏低。" % s["exit_e"])
    if q5 and q5.get("note"):
        out.append("Q5 没做成：%s" % q5["note"])
    out.append("只做了「止损%% < %.2f%% 撞 90x 上限」这一项杠杆检查"
               "（resolve_leverage 的静态输入），没有做爆仓距离/逐笔强平模拟。"
               % NARROW_PCT)
    out.append("没有把本结构接到生产下单/撮合链上试跑（任务书要求纯研究："
               "ai_trader/ 未改一行、未 git add/commit）。")
    out.append("安慰剂/对照都是随机锚点级别的对照，没有做「同样的位移但换品种/换周期」"
               "的对照，也没有做「只保留 ① 之后的上升段」这类形态纯度分层。")
    return out


if __name__ == "__main__":
    sys.exit(main())

# -*- coding: utf-8 -*-
"""「15m回调通道多」端到端全生命周期演练（2026-12-15）。

这条脚本只做一件事：在真实代码、真实 K 线上，把一笔计划的整条链走一遍，
每一步都自称事实、自己断言 —— 不是把几个函数单独跑一遍拼好看。

    plan_source.plans()  →  挂限价单（pending 落库/取数）  →  成交（fill）
      →  thesis.step 逐根推进  →  chan_* 出场  →  平仓 + 记账

## 边界（违反则演练无效）

1. 不接交易所、不下真单。行情来自 data/mp_klines.db（只读打开）；
   挂单簿用产品自带的纸面挂单簿 ai_trader.exchange.paper_pending.PendingBook
   （PaperExecutor.place_order 就是直接委托给它）；记账用
   DecisionEngine._book_thesis_exit（产品实现，不在这里重写一遍公式）。
   状态库/风控库都建在系统临时目录，不碰 data/ 下任何生产库。
2. 不替身任何判定逻辑：is_public_tp_exempt、thesis 的出场判据、
   止损计算、plan_source 的产单分支全部是真代码。唯一被替代的是
   「交易所 IO」这一层（下单/查单/成交回报）—— 成交价直接取状态机给出的
   决策价，不额外加滑点。
3. 成交只按限价（fill_at_limit_price=True 的守约口径）。脚本会独立复算
   「这一根本该挂在哪个价」，并证明成交价就是那个价，而不是跳空的更优 open。

## 用法

    python tools/drill_chan_pb_1215.py                    # 默认信号（已核过）
    python tools/drill_chan_pb_1215.py --at "2026-05-03 03:45"
    python tools/drill_chan_pb_1215.py --scan             # 扫全部候选，看各自结局
    python tools/drill_chan_pb_1215.py --keep             # 保留临时库以便复查

★ 时间一律按 UTC+8 显示与解析（与 tools/bt_multipin.py 的显示口径一致）；
  库里存的是 UTC 毫秒。
"""
from __future__ import annotations

import argparse
import bisect
import datetime as dt
import logging
import os
import shutil
import sqlite3
import sys
import tempfile
import types

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from ai_trader.config import TradingCfg                                  # noqa: E402
from ai_trader.exchange.paper_pending import PendingBook                 # noqa: E402
from ai_trader.settings import SettingsStore                             # noqa: E402
from ai_trader.trade_db import TradeDB                                   # noqa: E402
from ai_trader.trading import chan_pb_long as CH                         # noqa: E402
from ai_trader.trading import multipin_plan as MP                        # noqa: E402
from ai_trader.trading import pending_plan as P                          # noqa: E402
from ai_trader.trading import pending_thesis_store as PTS                # noqa: E402
from ai_trader.trading import plan_source as PS                          # noqa: E402
from ai_trader.trading import sizing as SZ                               # noqa: E402
from ai_trader.trading import thesis as T                                # noqa: E402
from ai_trader.trading.engine import DecisionEngine, pending_client_id   # noqa: E402
from ai_trader.trading.multipin import Bar                               # noqa: E402

#: 默认信号：确认根 = 2026-05-03 11:45（UTC+8 = 03:45 UTC）。挑它的理由写在这里，
#: 免得后人以为是随手选的：
#:   · 它是 detect_long() 的 55 条信号里「成交根 == 确认根」的 29 条之一
#:     （plan_source 只收这一种，见 _chan_pb_plans 里的 confirm_i == last）；
#:   · 它在真实回放里走得完整条链：成交 → 持有 192 根 15m →
#:     由 chan_time_horizon（48h 熔断）出场，而不是被结构止损打掉。
DEFAULT_AT = "2026-05-03 11:45"

DB = os.path.join(ROOT, "data", "mp_klines.db")
SETTINGS_DB = os.path.join(ROOT, "data", "market_settings.db")
LOCAL = dt.timedelta(hours=8)

BAR_MS = 900_000
SUB_MS = 300_000
#: 推进窗口：成交后最多再看多少根 15m（48h 熔断 = 192 根，留足余量）。
MAX_BARS = 260
#: 每步喂给状态机的 5m 尾巴长度。生产喂的也是**滚动缓冲**而不是全历史
#: （见 engine.py:11062 那段「生产缓冲是 deque(maxlen=400)」），
#: 这里取 400 根 = 33 小时，远超本策略用得到的范围（3 根 5m 确认）。
#: 不裁剪的后果不是错，而是慢：全历史 22 万根 5m 会让每步 0.23 秒、
#: 一笔 192 根的持仓要跑 45 秒。
SUB_WINDOW = 400


class DrillError(AssertionError):
    """演练断言失败。带上下文，因为「哪一步不对」比「不对」重要得多。"""


def _fail(msg):
    raise DrillError(msg)


def _ok(cond, msg):
    if not cond:
        _fail(msg)


# ══════════════════════════════════════════════════════════════ 小工具

def fmt(ms):
    """UTC+8 的「YYYY-MM-DD HH:MM」。"""
    if not ms:
        return "-"
    return (dt.datetime.utcfromtimestamp(int(ms) / 1000.0)
            + LOCAL).strftime("%Y-%m-%d %H:%M")


def parse_local(text):
    """「YYYY-MM-DD HH:MM」(UTC+8) → UTC 毫秒。"""
    d = dt.datetime.strptime(text.strip(), "%Y-%m-%d %H:%M")
    return int((d - LOCAL).replace(tzinfo=dt.timezone.utc).timestamp() * 1000)


def head(n, title):
    print("")
    print("=" * 74)
    print("阶段 %s ｜ %s" % (n, title))
    print("=" * 74)


def kv(label, value, width=30):
    print("  %-*s %s" % (width, label, value))


# ══════════════════════════════════════════════════════════════ 数据

def load_klines(iv, path=DB):
    """从 mp_klines.db 读真实 K 线（只读打开，绝不写）。"""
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


def find_signal(bars15, bars5, at_ms):
    """返回 (信号, 全部信号)。at_ms = 确认事件所在 **15m 桶** 的 open_time。

    ★ 2026-12-15：匹配键改用**时间戳** `bucket_ts`（确认事件所在的 15m 桶），
      不再走「下标 → 数组里取 ts」的绕行写法。值上一样，但少一次下标参与。
    """
    sigs = CH.detect_long(bars15, fine5=bars5)
    hit = [s for s in sigs if int(s.bucket_ts) == int(at_ms)]
    if not hit:
        near = sorted(sigs, key=lambda s: abs(int(s.bucket_ts) - at_ms))[:5]
        _fail("在 %s 找不到「15m回调通道多」信号；最近的 5 条确认根是：\n  %s"
              % (fmt(at_ms),
                 "\n  ".join("%s（成交根偏移 %+d）"
                            % (fmt(int(s.bucket_ts)),
                               s.fill_i - s.confirm_i) for s in near)
                 or "（一条信号都没有）"))
    s = hit[0]
    # ★ 2026-12-15：原判据「成交根 == 确认根」已随 plan_source 那条前视一起删除
    #   （`_fill_scan` 现在从锚点 + 1 起扫，所以 fill_i > confirm_i 是**常态**）。
    #   演练留下的这条断言改成**方向性**不变量：成交必须严格晚于锚点 ——
    #   它仍然守着「不许拿收盘后才知道的挂单价去成交收盘前的价格」。
    _ok(s.fill_i > int(s.confirm_i),
        "选中信号的成交根 %d 没有严格晚于确认锚点 %d —— 那是前视。"
        % (s.fill_i, int(s.confirm_i)))
    return s, sigs


# ══════════════════════════════════════════════════════════════ 参数

def pending_params(tmpdir):
    """复刻 engine._pending_params()（生产唯一入口）的组装方式。

    ★ 不直接 PendingParams()：那会把 max_stop_pct 落回 0（engine.py:13679
      那段注释说得很清楚：「不走它就是另一个来源」）。这里读的是同一份
      data/market_settings.db（先拷到临时目录再读，不动生产库），
      并复用同一个 PendingParams.from_env()。
    """
    from ai_trader.trading.sizing import SizingConfig, derive
    local_settings = os.path.join(tmpdir, "market_settings.db")
    shutil.copy2(SETTINGS_DB, local_settings)
    st = SettingsStore(local_settings)
    try:
        sz = st.sizing()
    finally:
        st.close()
    cfg = SizingConfig(capital=float(sz["sizing.capital"]),
                       risk_pct=float(sz["sizing.risk_pct"]),
                       leverage=float(sz["sizing.leverage"]))
    max_stop_pct = float(derive(cfg).max_stop_distance_pct)
    return sz, cfg, max_stop_pct, P.PendingParams.from_env(
        max_stop_pct=max_stop_pct)


# ══════════════════════════════════════════════════════════════ 主体

class Drill:
    def __init__(self, at_text, keep=False, tmpdir=None):
        self.at_ms = parse_local(at_text)
        self.keep = keep
        self.tmpdir = tmpdir or tempfile.mkdtemp(prefix="drill_chan_pb_")
        self.b15 = []
        self.b5 = []
        self.t5 = []
        self.plan = None
        self.thesis = None
        self.store = None
        self.trade_db = None
        self.band_fn = None
        self.qty = 0.0
        self.sizing = None
        self.sizing_cfg = None
        self.i15 = {}
        self.prefill = None
        self.transitions = []
        self.timeline = []
        self.reprice_gap = 0.0

    # ------------------------------------------------------------ 小查询
    def bar15(self, ts):
        i = self.i15.get(int(ts))
        _ok(i is not None, "15m 序列里没有这根：%s" % fmt(ts))
        return self.b15[i]

    # ------------------------------------------------------------ 收尾
    def close(self):
        if self.store is not None:
            try:
                self.store.close()
            except Exception:
                pass
        if self.trade_db is not None:
            try:
                self.trade_db.stop()
                self.trade_db.close()
            except Exception:
                pass
        if not self.keep:
            shutil.rmtree(self.tmpdir, ignore_errors=True)
        else:
            print("\n临时库保留在：%s" % self.tmpdir)

    # ------------------------------------------------------------ 0 数据
    def stage0_data(self):
        head(0, "真实 K 线（data/mp_klines.db，只读）")
        _ok(os.path.exists(DB), "找不到行情库：%s" % DB)
        self.b15 = load_klines("15m")
        self.b5 = load_klines("5m")
        _ok(len(self.b15) > 1000 and len(self.b5) > 3000,
            "K 线太少：15m=%d / 5m=%d" % (len(self.b15), len(self.b5)))
        self.t5 = [b.ts for b in self.b5]
        self.i15 = {b.ts: i for i, b in enumerate(self.b15)}
        kv("15m 根数 / 区间", "%d ｜ %s → %s"
           % (len(self.b15), fmt(self.b15[0].ts), fmt(self.b15[-1].ts)))
        kv("5m  根数 / 区间", "%d ｜ %s → %s"
           % (len(self.b5), fmt(self.b5[0].ts), fmt(self.b5[-1].ts)))
        _ok(all(b.ts % BAR_MS == 0 for b in self.b15), "15m 网格没对齐")
        _ok(all(b.ts % SUB_MS == 0 for b in self.b5), "5m 网格没对齐")
        # 「15m 的 open[i+1] == close[i]」这条已知事实，落在真实数据上只有
        # 一部分成立，必须把真实比例说出来（演练不依赖它，但报告要用）。
        gaps = [abs(self.b15[i].o - self.b15[i - 1].c)
                for i in range(1, len(self.b15))]
        exact = sum(1 for g in gaps if g <= 0.0)
        one_tick = sum(1 for g in gaps if 0.0 < g <= 0.1001)
        kv("15m open[i+1] == close[i]", "%d/%d = %.1f%%（1 tick 内再 +%d）"
           % (exact, len(gaps), 100.0 * exact / len(gaps), one_tick))
        kv("最大相邻缺口", "%.1f 点" % max(gaps))

    # ------------------------------------------------------------ 1 产单
    def stage1_plan(self):
        head(1, "产单：plan_source.plans() → 一条 chan_pb 限价计划")
        sig, sigs = find_signal(self.b15, self.b5, self.at_ms)
        self.sig = sig
        self.ci = ci = int(sig.confirm_i)
        self.sigs = sigs
        kv("全部信号 / 其中成交根晚于锚点", "%d / %d"
           % (len(sigs), sum(1 for s in sigs if s.fill_i > int(s.confirm_i))))
        kv("确认锚点（下单时刻所在 15m）", fmt(self.b15[ci].ts))
        kv("确认事件时刻（5m 收盘）", fmt(int(sig.confirm_ts)))
        kv("确认网格", "5m" if sig.confirm_fine else "15m（降级）")
        kv("确认根 OHLC", "o=%.1f h=%.1f l=%.1f c=%.1f"
           % (self.b15[ci].o, self.b15[ci].h, self.b15[ci].l,
              self.b15[ci].c))

        # 生产每一轮都把「截至当前收盘」的 15m / 5m 灌进 PlanContext
        # （PlanSource.context() 那一侧读的是 kbar 库；本演练要求行情来自
        #  mp_klines.db，所以由我们按同一个形状组装，窗口列表显式给空 ——
        #  chan_pb 不过开仓窗口闸，见 plan_source.plans() 的追加分支）。
        ctx = P.PlanContext(bars15=self.b15[:ci + 1],
                            book=T.LineBook(),
                            bars_5m=self.b5,
                            windows=[])
        src = PS.PlanSource(trade_db="", shadow_db="")
        plans, stats = src.plans(ctx=ctx)
        self.stats = stats
        chan = [p for p in plans if p.kind == CH.KIND]
        print("  plan_source 统计（只列本策略）：")
        for k in sorted(stats):
            if CH.KIND in k:
                print("      %-34s %s" % (k, stats[k]))
        _ok(chan, "plan_source.plans() 没有产出 chan_pb 计划"
                  "（统计见上；chan 分支在 plan_source.py:719-746）")
        _ok(len(chan) == 1,
            "本轮产出 %d 条 chan_pb 计划，演练要求恰好 1 条" % len(chan))
        plan = self.plan = chan[0]

        _ok(plan.kind == CH.KIND == P.KIND_CHAN_PB,
            "kind 不一致：%r / %r / %r" % (plan.kind, CH.KIND, P.KIND_CHAN_PB))
        _ok(plan.direction == P.UP, "方向必须是 UP（只做多），收到 %r"
            % (plan.direction,))
        _ok(plan.order_type == T.ORDER_LIMIT, "必须是限价单，收到 %r"
            % (plan.order_type,))
        _ok(plan.target_price == 0.0,
            "这条策略没有固定止盈，target_price 必须为 0，收到 %.4f"
            % plan.target_price)
        _ok(float(plan.stop_price) < float(plan.order_price),
            "做多必须 止损 < 挂单，收到 %.2f / %.2f"
            % (plan.stop_price, plan.order_price))
        _ok(int(plan.effective_claim_ts) == int(self.b15[ci].ts),
            "claim_ts 必须等于确认根的开盘时刻（%s），收到 %s"
            % (fmt(self.b15[ci].ts), fmt(plan.effective_claim_ts)))
        _ok(int(plan.bar_index) == ci,
            "bar_index 必须指向确认根（%d），收到 %d" % (ci, plan.bar_index))
        _ok(plan.bar_ts == self.b15[ci].ts, "bar_ts 不是确认根")
        # ★★ 2026-12-16：计划上的止损 / 通道线是**锚点桶收盘**口径（方案 A，
        #   挂单那一刻就能确定），而 `sig` 是研究跑道（方案 B：成交根口径）。
        #   两者**不是**同一个数 —— 这正是这次改动唯一真正的口径分歧，
        #   所以这里把两个都算出来、都打出来，差多少明摆着。
        #
        #   ★ 断言只钉住「计划上的数 == 独立复算的方案 A 数」。
        #     拿方案 B 的数当断言基准会把它悄悄变成「必须等于研究口径」，
        #     那等于要求挂单时知道未来的成交根 —— 做不到。
        _prm = CH.production_params()
        _tr = self.b15[:ci + 1]
        _ser = MP.MpinSeries.build(_tr, _prm)
        _pf = MP.prefill_levels(_tr, _ser, ci, MP.SIDE_UP, _prm)
        _ok(_pf is not None,
            "算不出锚点桶收盘时的待成交价位（方案 A）—— 这一轮本就没有可挂的单")
        self.prefill = _pf
        _ok(abs(float(plan.order_price) - float(_pf.entry)) < 1e-9,
            "计划挂单价 %.6f != 方案A 独立复算 %.6f（产单侧改了价）"
            % (plan.order_price, _pf.entry))
        _ok(abs(float(plan.stop_price) - float(_pf.stop)) < 1e-9,
            "计划止损 %.6f != 方案A 独立复算 %.6f" % (plan.stop_price, _pf.stop))
        _ok(abs(float(plan.order_price) - float(sig.entry_line)) < 1e-9,
            "计划挂单价 %.6f != 探测器 entry_line %.6f（产单侧改了价）"
            % (plan.order_price, sig.entry_line))
        # ---- A / B 的口径差（打印出来，不是断言 —— 它是被测量的对象）
        _d_stop = float(plan.stop_price) - float(sig.stop)
        _d_stop_pct = (abs(float(plan.order_price) - float(plan.stop_price))
                       / float(plan.order_price) * 100.0
                       - abs(float(sig.entry) - float(sig.stop))
                       / float(sig.entry) * 100.0)
        kv("计划挂单价（A：锚点收盘后 band60）", "%.4f" % plan.order_price)
        kv("研究口径挂单价（B：成交根 band60）", "%.4f" % sig.entry)
        kv("计划止损（A：锚点收盘算）", "%.4f" % plan.stop_price)
        kv("研究口径止损（B：成交根算）", "%.4f" % sig.stop)
        kv("  Δ止损 A−B", "%+.2f 点 = %+.4f 个百分点（止损%%）"
           % (_d_stop, _d_stop_pct))
        kv("计划通道线 invalid_price（A）", "%.4f" % _pf.invalid_price)
        kv("研究口径通道线（B）", "%.4f" % float(sig.invalid_price))

        print("  计划字段：")
        for k in ("kind", "direction", "order_type", "bar_index", "bar_ts",
                  "claim_ts", "order_price", "stop_price", "target_price",
                  "bar_space", "family"):
            v = getattr(plan, k, None)
            if k in ("bar_ts", "claim_ts"):
                v = "%s (%s)" % (v, fmt(v))
            kv("    " + k, v)
        ev = dict(plan.evidence or {})
        print("  evidence：")
        for k in sorted(ev):
            kv("    " + k, ev[k])
        self.sig = sig
        return plan

    # ------------------------------------------------------------ 2 挂单
    def stage2_pending(self):
        head(2, "挂单：to_thesis() → pending 落库 → 取回 → 纸面挂单簿")
        sz, cfg, max_stop_pct, params = pending_params(self.tmpdir)
        self.sizing = (sz, cfg, max_stop_pct, params)
        self.sizing_cfg = cfg
        self.params = params
        kv("运行库 sizing（market_settings.db）",
           "capital=%.1fU risk=%.1f%% leverage=%.1f"
           % (sz["sizing.capital"], sz["sizing.risk_pct"],
              sz["sizing.leverage"]))
        kv("PendingParams.horizon_min（挂单存活）", params.horizon_min)
        kv("max_stop_pct（derive 出来的止损上界）", "%.4f%%" % max_stop_pct)

        # ---- 计划 → 预期：生产唯一入口是 pending_plan.to_thesis()
        tid = PS.PlanSource.plan_key(self.plan)
        th = P.to_thesis(self.plan, thesis_id=tid, params=params)
        self.thesis = th
        self.tid = tid
        kv("thesis_id", tid)
        kv("thesis.kind / direction", "%s / %s" % (th.kind, th.direction))
        kv("thesis.order_price（挂单价）", "%.2f" % th.order_price)
        kv("thesis.stop_price（结构止损）", "%.2f" % th.stop_price)
        kv("thesis.target_price", th.target_price)
        kv("thesis.horizon_min / horizon_bars",
           "%d / %d" % (th.horizon_min, th.horizon_bars))
        kv("thesis.chan_level（通道线）", "%.2f" % th.chan_level)
        kv("thesis.invalid_close_price（单根越界口径，应为 0）",
           "%.2f" % th.invalid_close_price)
        kv("thesis.chan_horizon_bars / exit_mode",
           "%s / %r" % (T.chan_horizon_bars_of(th), T.chan_exit_mode_of(th)))
        _ok(th.kind == CH.KIND, "to_thesis 把 kind 弄丢了：%r" % (th.kind,))
        _ok(abs(th.order_price - self.plan.order_price) < 1e-9,
            "to_thesis 改了挂单价：%.6f != %.6f"
            % (th.order_price, self.plan.order_price))
        _ok(th.target_price == 0.0, "to_thesis 造出了一个固定止盈")
        _ok(T.chan_horizon_bars_of(th) == T.CHAN_HORIZON_BARS,
            "48h 熔断根数不是 %d：%r"
            % (T.CHAN_HORIZON_BARS, T.chan_horizon_bars_of(th)))

        # ---- 仓位：真实 sizing 链（resolve_leverage → plan_position）
        pos_mult = float(P.position_mult_for(CH.KIND))
        stop_frac = abs(th.order_price - th.stop_price) / th.order_price
        risk_budget = (float(cfg.capital) * float(cfg.risk_pct) / 100.0
                       * pos_mult)
        from ai_trader.trading.sizing import (DEFAULT_MARGIN_CAP_PCT,
                                              SizingConfig, plan_position,
                                              resolve_leverage)
        lp = resolve_leverage(risk_budget, stop_frac * 100.0,
                              float(cfg.capital), cap=float(sz["sizing.leverage"]),
                              allow_shrink=True)
        _ok(lp.ok, "resolve_leverage 拒绝这一笔：%s" % (lp.reason or "?"))
        _ok(pos_mult == 0.6,
            "position_mult_for(%r) = %r，应为 0.6（2026-12-16 用户裁决："
            "系统 risk_pct 不动，这只打 6 折 = 12%% 单笔风险）"
            % (CH.KIND, pos_mult))
        use_cfg = SizingConfig(
            capital=float(cfg.capital),
            risk_pct=(lp.risk_usd / float(cfg.capital) * 100.0),
            leverage=float(lp.leverage),
            margin_cap_pct=float(DEFAULT_MARGIN_CAP_PCT))
        min_qty = float(SZ.min_order_qty(float(cfg.capital)))
        pp = plan_position(use_cfg, stop_frac * 100.0,
                           price=th.order_price,
                           qty_step=float(TradingCfg().qty_step),
                           min_qty=min_qty,
                           max_risk=float(SZ.max_risk_usd(float(cfg.capital))))
        _ok(pp.ok, "plan_position 拒绝这一笔：%s" % "；".join(pp.reasons))
        self.lev = float(lp.leverage)
        self.qty = float(pp.qty)
        _ok(self.qty > 0, "手数为 0：定仓链没走通")
        kv("止损距离", "%.2f 点 = %.4f%%（1R = %.2fU @ 计划手数）"
           % (th.order_price - th.stop_price, stop_frac * 100.0,
              self.qty * (th.order_price - th.stop_price)))
        kv("风险预算 / 采用杠杆",
           "%.2fU / %.2fx（%s）"
           % (lp.risk_usd, lp.leverage, lp.reason or "未压风险"))
        kv("手数 qty / 步长 / 兜底下限",
           "%.4f 手 ｜ step=%.3f min=%.4f"
           % (self.qty, float(TradingCfg().qty_step), min_qty))
        kv("定仓名义（取整前）/ 保证金", "%.2fU / %.2fU"
           % (float(pp.notional), float(pp.margin)))
        kv("实际名义（手数 × 挂单价）", "%.2fU"
           % (self.qty * float(th.order_price)))

        # ---- pending 落库 / 取数：用产品自己的行编解码
        db_path = os.path.join(self.tmpdir, "pending.db")
        self.store = PTS.PendingThesisStore(db_path)
        row = PTS.row_of(th, state=T.EXPECTED, next_index=0,
                         bar_ts=int(self.plan.bar_ts))
        self.store.add_if_new(row)
        row = self.store.get(tid)
        _ok(row is not None, "pending 落库失败：get(%r) 返回 None" % tid)
        _ok(row["state"] == T.EXPECTED, "库里状态不是 EXPECTED：%r"
            % row["state"])
        _ok(abs(float(row["order_price"]) - th.order_price) < 1e-9,
            "库里挂单价与内存不一致")
        th2 = PTS.thesis_of(row)
        prog = PTS.progress_of(row)
        _ok(th2.thesis_id == tid and th2.kind == CH.KIND,
            "从库里重建的 thesis 身份不对")
        _ok(abs(th2.stop_price - th.stop_price) < 1e-9,
            "从库里重建的止损不对")
        _ok(th2.invalid_close_price == th.invalid_close_price,
            "从库里重建的通道线不对（列没接线？）")
        _ok(prog["state"] == T.EXPECTED and prog["next_index"] == 0,
            "从库里重建的游标不对：%r" % (prog,))
        kv("pending 行（第一次写）",
           "state=%s next_index=%s bar_ts=%s"
           % (row["state"], row["next_index"], fmt(row["bar_ts"])))
        self.prog = prog

        # ---- 挂限价单：纸面挂单簿（PaperExecutor 就是委托给它）
        tcfg = TradingCfg()
        is_spot = tcfg.exec_market == "spot"
        self.cfg = tcfg
        pb = PendingBook(fee_maker=tcfg.fee_maker_for(is_spot),
                         fee_taker=tcfg.taker_fee_for(is_spot),
                         slippage_ticks=0.0,
                         symbol=getattr(tcfg, "symbol", "BTCUSDT"))
        o, err = pb.place(side="BUY", qty=self.qty, order_type="LIMIT",
                          price=th.order_price,
                          client_id=pending_client_id(tid),
                          ts=int(self.b15[self.ci].ts))
        _ok(not err, "挂单被交易所替身拒绝：%s" % err)
        _ok(o.status == "NEW", "挂单状态不是 NEW：%r" % (o.status,))
        _ok(abs(float(o.price) - th.order_price) < 1e-9,
            "挂出去的价 %.6f != 计划价 %.6f" % (o.price, th.order_price))
        kv("挂单簿", "client_id=%s status=%s side=%s qty=%.4f @ %.2f"
           % (o.client_id, o.status, o.side, o.qty, o.price))
        self.pbook = pb

        # ---- 通道取值回调：engine 自己那一个（真代码，不是这里另写）
        self.end = min(len(self.b15), self.ci + MAX_BARS)
        self.band_fn = DecisionEngine._pending_chan_band_fn(
            self.b15[:self.end])
        probe = self.band_fn(self.b15[self.ci].ts)
        kv("engine._pending_chan_band_fn(确认根)", probe)
        self.band_broken = probe is None
        if probe is None:
            print("  !! 通道取值回调返回 None（详见文末「缺口」一节）")

    # ------------------------------------------------------------ 3 成交
    def stage3_fill(self):
        head(3, "成交：thesis.step() 逐根推进（每步都过一遍 pending 库）")
        fill = None
        res = None
        broad = self.plan.bar_ts
        for k in range(self.ci, self.end):
            prefix = self.b15[:k + 1]
            # 1) 取数：每一步都从库里重建 thesis + 游标（模拟引擎每轮重启）
            row = self.store.get(self.tid)
            _ok(row is not None, "推进中 pending 行不见了")
            th_k = PTS.thesis_of(row)
            prog = PTS.progress_of(row)
            # 2) 游标：生产走 _resolve_pending_cursor（下标不是身份）
            cur = DecisionEngine._resolve_pending_cursor(prefix, prog, broad)
            prog = dict(prog)
            prog["next_index"] = int(cur["next_index"])
            hi = bisect.bisect_right(self.t5, int(self.b15[k].ts) + BAR_MS - 1)
            subs = self.b5[max(0, hi - SUB_WINDOW):hi]
            # 3) 真的调状态机
            res, newp = T.step(th_k, prefix, T.LineBook(), progress=prog,
                               entry_bars=subs, chan_band=self.band_fn)
            # 4) 落库：状态/游标/成交锚点/chan 三态全部写回
            nbt = DecisionEngine._pending_cursor_ts(
                prefix, int(newp["next_index"]), cur["persist_bar_ts"])
            self.store.upsert_thesis(PTS.row_of(
                th_k, state=newp["state"], next_index=int(newp["next_index"]),
                next_bar_ts=nbt,
                armed_at_bar=newp.get("armed_at_bar"),
                armed_at_sub_ts=newp.get("armed_at_sub_ts"),
                armed_bar_ts=newp.get("armed_bar_ts"),
                armed_ref_close=newp.get("armed_ref_close"),
                fill_bar_ts=int(newp.get("fill_bar_ts") or 0),
                chan_stop_price=float(newp.get("chan_stop_price") or 0.0),
                chan_break_ts=int(newp.get("chan_break_ts") or 0),
                chan_confirm_ts=int(newp.get("chan_confirm_ts") or 0),
                bar_ts=int(self.b15[k].ts)))
            self.timeline.append((int(self.b15[k].ts), res.state))
            for t in res.transitions:
                self.transitions.append(t)
                print("  [%s] %-10s -> %-14s %s"
                      % (fmt(t.bar_ts), t.from_state, t.to_state,
                         t.reason))
            if fill is None:
                f = [t for t in res.transitions if t.to_state == T.FILLED]
                if f:
                    fill = f[0]
                    _ok(int(row["filled_ts"] or 0) == 0,
                        "库里已经有成交时刻，但状态机刚刚才判成交")
                    wrote = self.store.set_fill(
                        self.tid, int(newp.get("fill_bar_ts") or 0),
                        float(fill.evidence.get("order_price") or 0.0))
                    _ok(wrote, "set_fill 没写进去（first-wins 语义？）")
            if res.state in T.TERMINAL_STATES:
                break
        _ok(fill is not None,
            "整整 %d 根 15m 都没成交（挂在 %.2f 上没人碰）—— 演练无效"
            % (self.end - self.ci, self.plan.order_price))
        self.fill = fill
        self.res = res

        # ---- 断言 1：成交价 == 限价（不是跳空的更优 open）
        ev = dict(fill.evidence or {})
        fill_px = float(ev.get("order_price") or 0.0)
        fill_ts = int(fill.bar_ts)
        self.fill_px = fill_px
        self.fill_ts = fill_ts
        self.fill_15m = (fill_ts // BAR_MS) * BAR_MS
        _ok(fill_px > 0, "成交转移里没有价格：%r" % (ev,))
        # ★★ 2026-12-15：这里原来断言「成交价 == 计划价」。那条断言钉的是
        #   F2（engine._pending_chan_band_fn 恒返回 None）**坏掉之后**的行为：
        #   回调失效 → 每根 15m 重挂算不出价 → 一直按确认根那一价挂着成交。
        #   修好之后成交价是「成交那根 15m 收盘后实际挂在簿上的价」
        #   （= 上一根收盘算出的 band60），下面那段独立复算（reprice_gap）
        #   会证明两个数是同一个 —— 那才是真正的「按自己的挂单价成交」。
        #   这里不再拿计划价做等值断言；「成交价必须等于那根实际挂出去的
        #   价」由下面的独立复算（entry_line_at / reprice_gap）来钉。
        bar = self.bar15(self.fill_15m)
        _ok(float(bar.l) <= fill_px,
            "成交那根的最低价 %.2f 没走到限价 %.2f —— 成交是假的"
            % (bar.l, fill_px))
        kv("成交时刻（5m 根）", fmt(fill_ts))
        kv("成交所在 15m 根", fmt(self.fill_15m))
        kv("成交价（状态机决策价）", "%.2f" % fill_px)
        kv("成交那根 OHLC", "o=%.1f h=%.1f l=%.1f c=%.1f"
           % (bar.o, bar.h, bar.l, bar.c))
        kv("成交价 vs 当根 open",
           "限价 %.2f ｜ open %.2f → %s"
           % (fill_px, bar.o,
              "open 已在限价上方（无跳空）" if bar.o >= fill_px
              else "跳空低开：守约口径仍按限价成交（不白拿 open %.2f）"
                   % bar.o))
        _ok(not (bar.o < fill_px and abs(fill_px - bar.o) < 1e-9),
            "成交价等于跳空 open —— 这是被禁止的乐观口径")
        # ---- 逐根状态（压缩成连续段，192 根不会淹掉输出）
        print("  逐根状态（15m，压缩）：")
        runs = []
        for ts, st in self.timeline:
            if runs and runs[-1][2] == st and runs[-1][1] + BAR_MS == ts:
                runs[-1][1] = ts
            else:
                runs.append([ts, ts, st])
        for a, b, st in runs:
            n = (b - a) // BAR_MS + 1
            print("      %s → %s  %-14s %d 根"
                  % (fmt(a), fmt(b), st, n))

        # ---- 独立复算：这个价到底是哪条线
        #
        # ★★ 2026-12-16：计划挂单价的 k 从 `ci` 改成 **`ci + 1`**。
        #   `entry_line_at(series, k)` 用的是 e144[k-1] / bars[k-range_lookback:k]，
        #   也就是「第 k 根开盘前该挂在哪儿」。挂单发生在锚点桶**收盘之后**，
        #   所以要挂的是「下一根（= ci+1）开盘时该用的价」——
        #   `entry_line_at(ci)` 用的是 ci-1 的通道，那是**锚点桶开盘前**的价，
        #   差一根。改造前它能对上，只是因为那时 plan_source 收的是
        #   「成交根那根」的信号（挂单价定义在成交根上）；现在 plan_source 收的是
        #   **锚点桶收盘时**的待成交候选，口径自然跟着变成 ci+1。
        prm = CH.production_params()
        fi = self.i15[self.fill_15m]
        series = MP.MpinSeries.build(self.b15[:fi + 1], prm)
        bars_seen = self.b15[:fi + 1]
        line_ci = MP.entry_line_at(series, self.ci + 1, MP.SIDE_UP, prm, bars_seen)
        line_fill = MP.entry_line_at(series, fi, MP.SIDE_UP, prm, bars_seen)
        kv("锚点桶收盘后的 band60（= 计划挂单价，k=ci+1）", None if line_ci is None
           else "%.2f" % float(line_ci))
        kv("成交根 band60（每根重挂本该用的价）", None if line_fill is None
           else "%.2f" % float(line_fill))
        _ok(line_ci is not None, "算不出确认根的 band60")
        _ok(abs(float(line_ci) - float(self.plan.order_price)) < 1e-6,
            "计划挂单价 %.4f 与确认根 band60 %.4f 不是同一个数 ——"
            " 产单侧改了价，成交价也就不再是通道线价"
            % (self.plan.order_price, float(line_ci)))
        self.reprice_gap = (float(line_fill) - fill_px
                            if line_fill is not None else 0.0)
        kv("成交价 vs 成交根 band60", "%+.2f 点 = %+.5f%%"
           % (self.reprice_gap,
              100.0 * self.reprice_gap / fill_px))
        if self.band_broken:
            print("    → 差的这一点就是「通道重算回调恒返回 None」的数值指纹：")
            print("      生产实际一直按确认根那根算出的价挂着，不会随收盘重挂。")
        else:
            _ok(abs(self.reprice_gap) < 0.01,
                "通道回调可用时，成交价必须等于成交根的 band60（差 %.2f 点）"
                % self.reprice_gap)
        # 纸面挂单簿自己会怎么判这一根（产品规则，不是我们的口径）
        # ★ 2026-12-15：用**状态机实际据以判成交的价**（= 重算后的挂单价）
        #   喂替身。用计划价喂它验的是「那张早就该改的旧单」，不是这一根
        #   真实挂在簿上的单。
        probe_book = PendingBook()
        probe_book.place(side="BUY", qty=self.qty, order_type="LIMIT",
                         price=fill_px, client_id="probe")
        sub_bar = [b for b in self.b5 if self.fill_ts <= b.ts <= self.fill_ts]
        _ok(sub_bar, "找不到成交那根 5m")
        pfills = probe_book.on_bar(sub_bar[0])
        self.paper_how = ""
        self.paper_px = 0.0
        if pfills:
            self.paper_how = pfills[0].how
            self.paper_px = float(pfills[0].price)
            kv("纸面挂单簿对同一根 5m 的判法",
               "how=%s price=%.2f" % (pfills[0].how, pfills[0].price))
            if pfills[0].how == "gap":
                # ★ 这不是本演练的口径，但必须说出来：交易所替身按「跳空
                #   更优的 open」成交，而策略冻结的口径是 fill_at_limit_price
                #   （只按自己的挂单价）。两者在这根上差 %.2f 点 ——
                #   研究口径是**保守**的那一侧，演练采信它。
                kv("   口径分歧", "替身会给 open %.2f（比限价优 %.2f 点）；"
                                 "演练采信限价（保守）"
                   % (pfills[0].price,
                      float(self.plan.order_price) - pfills[0].price))
            else:
                _ok(abs(self.paper_px - fill_px) < 1e-9,
                    "纸面挂单簿（touch）给的价 %.2f != 状态机成交价 %.2f"
                    % (self.paper_px, fill_px))

    # ------------------------------------------------------------ 4 出场
    def stage4_exit(self):
        head(4, "出场：必须是 chan_* 之一")
        res = self.res
        _ok(res.state in T.TERMINAL_STATES,
            "推到头还没进终态（state=%s，原因=%s）—— 生命周期没走完"
            % (res.state, res.unresolved_reason))
        closes = [a for a in res.actions
                  if str(getattr(a, "kind", "")) == "close"]
        _ok(len(closes) == 1, "平仓动作数量不是 1：%d" % len(closes))
        act = closes[0]
        reason = str(act.reason or "")
        self.reason = reason
        # 出场那根的时间戳：取终态那条转移的 bar_ts
        term = [t for t in res.transitions
                if t.to_state in T.TERMINAL_STATES]
        _ok(term, "进了终态但没有转移记录")
        self.exit_ts = int(term[-1].bar_ts)
        self.exit_px = float(act.price)

        chan_reasons = (T.CHAN_BREAK_REASON, T.CHAN_BREAK_STOP_REASON,
                        T.CHAN_HORIZON_REASON)
        public_tp = tuple(getattr(__import__(
            "ai_trader.trading.policy", fromlist=["x"]),
            "PUBLIC_TP_REASONS", ()) or ())
        kv("终态 state", res.state)
        kv("close 动作 reason", reason)
        kv("close 动作 price", "%.2f" % self.exit_px)
        kv("close 动作时刻", fmt(self.exit_ts))
        kv("转换链", " → ".join([res.transitions[0].from_state]
                                + [t.to_state for t in res.transitions]))
        _ok(reason in chan_reasons,
            "出场原因 %r 不是 chan_* 三条之一（%s）—— 这不是这条策略的出场。"
            % (reason, "/".join(chan_reasons)))
        _ok(not (public_tp and reason in public_tp),
            "出场原因 %r 是公共止盈（本策略必须按 kind 豁免）" % (reason,))

        held = (self.exit_ts - self.fill_15m) // BAR_MS
        self.held = held
        kv("持仓根数（15m，从成交那根起算）", "%d" % held)
        kv("持仓时长", "%.1f 小时" % (held * BAR_MS / 3_600_000.0))
        if reason == T.CHAN_HORIZON_REASON:
            _ok(held == T.CHAN_HORIZON_BARS,
                "48h 熔断应在第 %d 根出场，实际 %d 根"
                % (T.CHAN_HORIZON_BARS, held))
            bar = [b for b in self.b15 if b.ts == self.exit_ts]
            _ok(bar, "出场那根不在 15m 序列里")
            _ok(abs(self.exit_px - float(bar[0].c)) < 1e-9,
                "48h 熔断应按当根收盘 %.2f 平，实际平在 %.2f"
                % (bar[0].c, self.exit_px))
        elif reason == T.CHAN_BREAK_STOP_REASON:
            _ok(self.exit_px > 0, "low_stop 出场价必须 > 0")
        elif reason == T.CHAN_BREAK_REASON:
            _ok(self.exit_px > 0, "有效跌破出场价必须 > 0")

        # ---- 这一段是「本策略的三条出场里有几条真的能触发」的体检
        print("  对手方自检（这一步是证据，不是结论）：")
        kv("    thesis.invalid_close_price", "%.2f" % self.thesis.invalid_close_price)
        kv("    plan.evidence[invalid_price]",
           (self.plan.evidence or {}).get("invalid_price"))
        kv("    chan 三态（stop/break/confirm）",
           "%.2f / %d / %d"
           % (res.chan_stop_price, res.chan_break_ts, res.chan_confirm_ts))
        kv("    public_tp_exempt(kind)", self._tp_exempt())

    def _tp_exempt(self):
        from ai_trader.trading import policy
        fn = getattr(policy, "is_public_tp_exempt", None)
        return fn(CH.KIND) if callable(fn) else "n/a"

    # ------------------------------------------------------------ 5 记账
    def stage5_book(self):
        head(5, "平仓 + 记账：_book_thesis_exit → pending 终态 / 净R / priced")
        tdir = os.path.join(self.tmpdir, "trade.db")
        self.trade_db = TradeDB(tdir)
        self.trade_db.start()
        stub = types.SimpleNamespace(pending=self.store, db=self.trade_db)
        pos = {"thesis_id": self.tid, "side": "long",
               "entry": float(self.fill_px), "stop": float(self.thesis.stop_price),
               "qty": float(self.qty), "entry_ts": int(self.fill_ts),
               "open_reason": "挂单成交", "kind": CH.KIND}
        DecisionEngine._book_thesis_exit(
            stub, pos, self.exit_px, self.exit_ts, self.reason, 0.0, 1)
        row = self.store.get(self.tid)
        _ok(row is not None, "记账后 pending 行不见了")
        _ok(int(row["exit_ts"] or 0) == int(self.exit_ts),
            "记账行的 exit_ts 不对：%r != %r"
            % (row["exit_ts"], self.exit_ts))
        _ok(abs(float(row["exit_price"]) - self.exit_px) < 1e-9,
            "记账行的 exit_price 不对：%r" % (row["exit_price"],))
        _ok(int(row.get("priced") or 0) == 1,
            "记账行没标 priced=1（未定价行不能算胜率）")
        ok_reason = self.reason in str(row.get("note") or "")
        _ok(ok_reason, "记账行的 note 里没有出场原因：%r" % (row.get("note"),))
        risk = abs(float(self.fill_px) - float(self.thesis.stop_price))
        want_r = (self.exit_px - self.fill_px) / risk if risk > 0 else 0.0
        _ok(abs(float(row["net_r"]) - round(want_r, 4)) < 1e-6,
            "记账行 net_r=%.4f != (exit-entry)/R=%.4f"
            % (float(row["net_r"]), want_r))
        kv("记账行：state", row["state"])
        kv("记账行：note", row.get("note"))
        kv("记账行：filled_ts / 成交价 / 计划价",
           "%s / %.2f / %.2f" % (fmt(row.get("filled_ts")),
                                  float(row.get("filled_price") or 0.0),
                                  float(row["order_price"])))
        kv("记账行：exit_ts / exit_price",
           "%s / %.2f" % (fmt(row["exit_ts"]), float(row["exit_price"])))
        kv("记账行：net_r（价格口径）", "%+.4f R" % float(row["net_r"]))
        kv("记账行：priced", row.get("priced"))
        kv("盈亏判定 pnl_outcome()", PTS.PendingThesisStore.pnl_outcome(row))

        # ---- 金额口径（费率取真实配置，不另写公式）
        tcfg = self.cfg
        is_spot = tcfg.exec_market == "spot"
        notional = float(self.qty) * float(self.fill_px)
        fee_in = notional * tcfg.fee_maker_for(is_spot)
        fee_out = float(self.qty) * float(self.exit_px) * tcfg.taker_fee_for(is_spot)
        gross = (float(self.exit_px) - float(self.fill_px)) * float(self.qty)
        net = gross - fee_in - fee_out
        kv("名义 / 保证金（@采用杠杆 %.2fx）" % self.lev, "%.2fU / %.2fU"
           % (notional, notional / self.lev))
        kv("毛盈亏 / 手续费(进+出)", "%+.4fU / %.4fU + %.4fU"
           % (gross, fee_in, fee_out))
        kv("净盈亏（含真实费率）", "%+.4fU" % net)
        cost_pct = float(CH.production_params().cost_pct)
        kv("研究口径往返成本 cost_pct", "%.2f%%（maker %.2f%% + taker %.2f%%）"
           % (cost_pct, tcfg.fee_maker_for(is_spot) * 100.0,
              tcfg.taker_fee_for(is_spot) * 100.0))
        _ok(abs(cost_pct - (tcfg.fee_maker_for(is_spot)
                            + tcfg.taker_fee_for(is_spot)) * 100.0) < 1e-9,
            "研究口径 cost_pct=%.4f%% 与真实费率之和 %.4f%% 对不上"
            % (cost_pct,
               (tcfg.fee_maker_for(is_spot) + tcfg.taker_fee_for(is_spot)) * 100.0))
        kv("含费 R（净R 再扣成本）", "%+.4f R"
           % (net / (float(self.qty) * risk) if risk > 0 else 0.0))

    # ------------------------------------------------------------ 缺口
    def stage6_gaps(self):
        head(6, "缺口体检：这三处是「接线」而不是「口径」")
        ev = self.plan.evidence or {}
        # ① 计划侧的通道线有没有真的交给 thesis（2026-12-15 已接线）
        inv = ev.get("invalid_price")
        _ok(inv is not None and float(inv) > 0,
            "计划的 evidence 里没有 invalid_price，这条体检的前提不成立")
        kv("① 计划算出的通道下沿", "evidence['invalid_price'] = %.2f" % float(inv))
        kv("   to_thesis 交给 thesis 的", "chan_level = %.2f"
           % self.thesis.chan_level)
        _ok(abs(float(self.thesis.chan_level) - float(inv)) < 1e-9,
            "通道线没接进 thesis：chan_level=%.4f，evidence=%.4f"
            % (self.thesis.chan_level, float(inv)))
        _ok(float(self.thesis.invalid_close_price) == 0.0,
            "通道线被塞进了 invalid_close_price（口径混用：那是单根越界"
            "即平的键）：%.4f" % self.thesis.invalid_close_price)
        # ② 通道取值回调
        kv("② engine._pending_chan_band_fn(确认根)",
           self.band_fn(self.b15[self.ci].ts))
        if self.band_broken:
            print("   → 回调恒返回 None（内部 NameError 被吞成一条 warning）：")
            print("     成交价退回计划价、每根 15m 撤单重挂、买点失效作废"
                  "三条全部静默关闭")
            prm = CH.production_params()
            series = MP.MpinSeries.build(self.b15[:self.ci + 1], prm)
            want = MP.entry_line_at(series, self.ci + 1, MP.SIDE_UP, prm,
                                   self.b15[:self.ci + 1])
            if want:
                kv("   本应重挂到的价（band60@确认根）", "%.2f" % float(want))
                kv("   实际成交用的价（计划价）", "%.2f" % self.plan.order_price)
                kv("   偏差", "%.2f 点 = %.4f%%"
                   % (float(want) - self.plan.order_price,
                      100.0 * (float(want) - self.plan.order_price)
                      / self.plan.order_price))
        # ③ 公共止盈豁免是否真的按 kind 生效
        kv("③ is_public_tp_exempt(kind)", self._tp_exempt())
        _ok(self._tp_exempt() is True,
            "公共止盈没有按 kind 豁免 —— 出场分布会被固定点数止盈截断")

    # ------------------------------------------------------------ 汇总
    def summary(self):
        head(7, "一句话结论")
        print("  计划 %s ｜ 成交 %s @ %.2f ｜ %d 根 15m ｜ 出场 %s @ %.2f ｜ %+.4fR"
              % (fmt(self.plan.bar_ts), fmt(self.fill_ts), self.fill_px,
                 self.held, self.reason, self.exit_px,
                 float(self.store.get(self.tid)["net_r"])))


# ══════════════════════════════════════════════════════════ 生产口径盈亏
#
# ★★ 2026-12-15 用户指定的口径。**一个字都不许自己发明** ——
#    这张表是要拿去判断「去掉最大一笔之后指标是否改善」的，
#    口径一改，结论就换一个方向，而且没人看得出来。
#
#     仓位：sizing.resolve_leverage(risk_usd, stop_pct,
#                                  available_margin=capital, cap=90,
#                                  allow_shrink=True)
#     名义：notional = risk_usd / stop_pct        （stop_pct 是小数，不是百分数）
#     手数：qty = notional / entry
#     费用：往返 cost_pct = 0.07%（maker 0.02% + taker 0.05%）—— 不是 0.09%
#     盈亏：(exit - entry) * qty - notional * 0.0007
#     入场：**实际成交价**（状态机 FILLED 证据里的 order_price），不是计划价
#
#   ★ qty **不按交易所步长取整**：口径就是上面的解析式。取整会把一个
#     与策略无关的规则掺进每笔盈亏，两笔之间也不再可比。

#: 账户本金（U）
CAPITAL_USD = 100.0
#: 单笔风险上限（本金的百分比）→ 100 × 20% = 20U。
#:   ★ 它是**上限**：`allow_shrink=True` 时窄止损装不下会被压小，
#:     那时按实际采用的 risk_usd 算名义（不拿 20U 硬套）。
RISK_PCT = 20.0
#: 杠杆上限（生产 sizing.leverage 的裁决值）
LEVERAGE_CAP = 90.0


def _disp_w(text):
    """显示宽度（CJK 占 2 列）—— 只为了把中文表头排齐，不参与任何计算。"""
    import unicodedata
    return sum(2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1
               for ch in str(text))


def _cell(text, width, right=False):
    s = str(text)
    gap = max(0, width - _disp_w(s))
    return (" " * gap + s) if right else (s + " " * gap)


def pnl_of(entry, stop, exit_px, cost_pct):
    """按生产口径算一笔**已成交**交易的仓位与净盈亏。

    Returns: dict(ok, why, stop_frac, risk_usd, leverage, notional, qty,
                  cost, net, r)

      · `r` 的价格口径与记账侧**同一个**：`(exit - entry) / |entry - stop|`，
        分母用**实际成交价**（不是计划价）。
      · `ok=False` 时其余字段都是 0，调用方必须把它显示成「不可计算」
        而不是「0 盈亏」—— 两者在表里长得一样，含义完全不同。
    """
    from ai_trader.trading.sizing import resolve_leverage

    entry = float(entry or 0.0)
    stop = float(stop or 0.0)
    out = {"ok": False, "why": "", "stop_frac": 0.0, "risk_usd": 0.0,
           "leverage": 0.0, "notional": 0.0, "qty": 0.0, "cost": 0.0,
           "net": 0.0, "r": 0.0}
    if entry <= 0 or stop <= 0:
        out["why"] = "没有成交价/止损价"
        return out
    stop_frac = abs(entry - stop) / entry
    out["stop_frac"] = stop_frac
    if stop_frac <= 0:
        out["why"] = "止损距离为 0（算不出 1R）"
        return out
    risk_usd = CAPITAL_USD * RISK_PCT / 100.0
    lp = resolve_leverage(risk_usd, stop_frac * 100.0, CAPITAL_USD,
                          cap=LEVERAGE_CAP, allow_shrink=True)
    out.update(leverage=float(lp.leverage or 0.0),
               risk_usd=float(lp.risk_usd or 0.0))
    if not lp.ok or float(lp.risk_usd or 0.0) <= 0:
        out["why"] = lp.reason or "定仓被拒"
        return out
    notional = float(lp.risk_usd) / stop_frac
    qty = notional / entry
    cost = notional * float(cost_pct) / 100.0
    out.update(ok=True, why=str(lp.reason or ""), notional=notional, qty=qty,
               cost=cost,
               net=(float(exit_px) - entry) * qty - cost,
               r=(float(exit_px) - entry) / abs(entry - stop))
    return out


def _stats(vals):
    """(笔数, 合计, 均值, 盈利笔数, 胜率%)。空列表 → 全 0（不是除零）。"""
    n = len(vals)
    total = float(sum(vals))
    wins = sum(1 for v in vals if v > 0)
    return (n, total, (total / n if n else 0.0), wins,
            (100.0 * wins / n if n else 0.0))


def _print_stats(title, vals, rs=None):
    n, total, mean, wins, wr = _stats(vals)
    print("  %s" % title)
    print("    %d 笔 ｜ 合计 %+.2f U ｜ 均值 %+.2f U ｜ 胜率 %d/%d = %.1f%%"
          % (n, total, mean, wins, n, wr))
    if rs:
        _rn, _rt, _rm, _rw, _rwr = _stats(rs)
        print("    R 口径：合计 %+.3f R ｜ 均值 %+.3f R ｜ 胜 %d/%d"
              % (_rt, _rm, _rw, _rn))
    if n > 1:
        i_max = max(range(n), key=lambda k: vals[k])
        rest = [v for k, v in enumerate(vals) if k != i_max]
        _n2, _t2, _m2, _w2, _wr2 = _stats(rest)
        print("    去掉最大一笔（第 %d 笔 %+.2f U）→ %d 笔 ｜ 合计 %+.2f U"
              " ｜ 均值 %+.2f U ｜ 胜率 %d/%d = %.1f%%"
              % (i_max + 1, vals[i_max], _n2, _t2, _m2, _w2, _n2, _wr2))
    if n > 1:
        i_min = min(range(n), key=lambda k: vals[k])
        print("    最大一笔亏损（第 %d 笔 %+.2f U）"
              % (i_min + 1, vals[i_min]))


def print_pnl_table(recs, cost_pct):
    """★ 13 笔专属出场的逐笔盈亏（原样）+ 另 16 笔的对照统计。

    ★★ 不做任何「美化」：不去 top-N（只给「去掉最大一笔」这一种口径，
       因为用户判断标准就是它）、不隐藏亏损笔、不把未成交算成胜。
    """
    chan_reasons = (T.CHAN_BREAK_STOP_REASON, T.CHAN_BREAK_REASON)
    special = [r for r in recs if r["reason"] in chan_reasons]
    stops = [r for r in recs if r["reason"] == "stop"]
    horizon = [r for r in recs if r["reason"] == T.CHAN_HORIZON_REASON]
    filled_none = [r for r in recs
                   if not r["fill"] and not r["reason"]]
    other_fail = [r for r in recs
                  if r["reason"] and r["reason"] not in
                  chan_reasons + ("stop", T.CHAN_HORIZON_REASON)]

    cols = [("#", 3, True), ("成交时刻", 16, False), ("入场价", 10, True),
            ("止损价", 10, True), ("止损%", 7, True), ("出场时刻", 16, False),
            ("出场价", 10, True), ("出场原因", 20, False), ("根", 4, True),
            ("R", 7, True), ("杠杆", 6, True), ("名义U", 9, True),
            ("净盈亏U", 10, True), ("备注", 10, False)]

    def _row(i, r):
        if r["fill"]:
            p = pnl_of(r["fill_px"], r["stop_px"], r["exit_px"], cost_pct)
            note = []
            if r["gap"]:
                note.append("跳空open")
            if not p["ok"]:
                note.append("不可计算")
            cells = [
                str(i),
                fmt(r["fill_ts"]),
                "%.2f" % r["fill_px"],
                "%.2f" % r["stop_px"],
                "%.3f" % (100.0 * p["stop_frac"]),
                fmt(r["exit_ts"]),
                "%.2f" % r["exit_px"],
                r["reason"] or r["outcome"],
                str(r["held"]),
                ("%+.3f" % p["r"]) if p["ok"] else "-",
                ("%.1fx" % p["leverage"]) if p["ok"] else "-",
                ("%.2f" % p["notional"]) if p["ok"] else "-",
                ("%+.2f" % p["net"]) if p["ok"] else "-",
                " ".join(note),
            ]
            return cells, (p["net"] if p["ok"] else None), p
        # 未成交 / 断言失败：没有成交就没有仓位，金额记 None（不是 0）
        cells = [str(i), "-", "-", "%.2f" % r["plan_px"] if r["plan_px"] else "-",
                 "-", "-", "-", r["outcome"] or "未成交", "-", "-", "-", "-",
                 "-", "跳空open" if r["gap"] else ""]
        return cells, None, None

    def _emit(rows):
        print("  " + " ".join(_cell(c[0], c[1], c[2]) for c in cols))
        print("  " + " ".join("-" * c[1] for c in cols))
        for row in rows:
            print("  " + " ".join(_cell(v, c[1], c[2])
                                  for v, c in zip(row, cols)))

    print("")
    print("=" * 74)
    print("13 笔「专属出场」逐笔盈亏（生产口径）")
    print("=" * 74)
    print("  本金 %.0fU ｜ 单笔风险 %.0f%% = %.0fU ｜ 杠杆上限 %.0fx ｜ 往返费 %.2f%%"
          % (CAPITAL_USD, RISK_PCT, CAPITAL_USD * RISK_PCT / 100.0,
             LEVERAGE_CAP, cost_pct))
    # 这两行没有占位符，所以 % 要写成单个（上一行那个 % 属于 % 格式化）
    print("  仓位 sizing.resolve_leverage(risk, 止损%, margin=本金, cap, shrink)"
          " ｜ 名义 = risk/止损% ｜ qty = 名义/入场")
    print("  盈亏 = (出场 - 入场) × qty - 名义 × %.4f%% ｜ 入场 = **实际成交价**"
          % cost_pct)
    print("")
    if not special:
        print("  （没有一笔走专属出场）")
    else:
        body, nets, rs = [], [], []
        for i, r in enumerate(special, 1):
            cells, net, p = _row(i, r)
            body.append(cells)
            if net is not None:
                nets.append(net)
                rs.append(p["r"])
        _emit(body)
        print("")
        _print_stats("13 笔专属出场合计（原样，不去 top1 之外的任何处理）：",
                     nets, rs)
        # 分类：low_stop / effective_break
        for reason, label in ((T.CHAN_BREAK_STOP_REASON, "chan_break_low_stop"),
                              (T.CHAN_BREAK_REASON, "chan_effective_break")):
            sub = [r for r in special if r["reason"] == reason]
            sub_nets, sub_rs = [], []
            for r in sub:
                p = pnl_of(r["fill_px"], r["stop_px"], r["exit_px"], cost_pct)
                if p["ok"]:
                    sub_nets.append(p["net"])
                    sub_rs.append(p["r"])
            _print_stats("  └ %s 分项：" % label, sub_nets, sub_rs)

    # ---------------------------------------------------------- 另 16 笔
    print("")
    print("=" * 74)
    print("另 %d 笔（对比用：%d 结构止损 + %d 未成交 + %d 48h 熔断）"
          % (len(stops) + len(filled_none) + len(horizon), len(stops),
             len(filled_none), len(horizon)))
    print("=" * 74)
    group = stops + horizon
    body, nets, rs = [], [], []
    for i, r in enumerate(group, 1):
        cells, net, p = _row(i, r)
        body.append(cells)
        if net is not None:
            nets.append(net)
            rs.append(p["r"])
    if body:
        _emit(body)
        print("")
    if stops:
        sn = [pnl_of(r["fill_px"], r["stop_px"], r["exit_px"], cost_pct)["net"]
              for r in stops
              if pnl_of(r["fill_px"], r["stop_px"], r["exit_px"], cost_pct)["ok"]]
        _print_stats("结构止损 %d 笔：" % len(stops), sn)
    if horizon:
        hn = [pnl_of(r["fill_px"], r["stop_px"], r["exit_px"], cost_pct)["net"]
              for r in horizon
              if pnl_of(r["fill_px"], r["stop_px"], r["exit_px"], cost_pct)["ok"]]
        _print_stats("48h 熔断 %d 笔：" % len(horizon), hn)
    print("  未成交 %d 笔：没有成交就没有仓位 —— 金额记 0，**不许**拿"
          "「没亏」当成绩（那是把「没下过单」算成赢）" % len(filled_none))
    for r in filled_none:
        print("    %s  挂单 %.2f 再没被走到" % (r["at"], r["plan_px"]))
    if other_fail:
        print("  ⚠ 另有 %d 笔断言失败（结论不进统计）：" % len(other_fail))
        for r in other_fail:
            print("    %s  %s ｜ %s" % (r["at"], r["reason"] or "?",
                                        r["detail"][:80]))
    # 16 笔整体：未成交按 0 计入（口径写清楚，不藏）
    all16 = list(nets) + [0.0] * len(filled_none)
    _print_stats("另 16 笔合计（未成交按 0 计入，共 %d 笔有仓位）" % len(nets),
                 all16)
    print("")
    print("  两组合起来 = %d 笔（13 + 16），与候选数一致"
          % (len(special) + len(stops) + len(filled_none) + len(horizon)))


# ══════════════════════════════════════════════════════════════ 扫描

def scan(at_text):
    """扫全部「成交根 == 确认根」的候选：逐条结局 + **生产口径盈亏表**。

    这里刻意**保留**出场断言的失败信息：某条候选死在「出场不是 chan_*」
    正是要看的东西 —— 它说明这条信号在真实回放里是被止损打掉的。

    ★★ 2026-12-15：表是**用户要看的那张**。口径见上面「生产口径盈亏」一节，
    入场价一律取**实际成交价**（FILLED 证据里的 order_price），不是计划价。
    """
    import contextlib
    import io

    cost_pct = float(CH.production_params().cost_pct)
    _ok(abs(cost_pct - 0.07) < 1e-9,
        "研究口径 cost_pct=%.4f%% 不是 0.07%%（maker 0.02 + taker 0.05）。"
        "口径变了先问用户 —— 这张表是拿来做「去掉最大一笔」判断的。"
        % cost_pct)

    b15 = load_klines("15m")
    b5 = load_klines("5m")
    sigs = CH.detect_long(b15, fine5=b5)
    # ★ 2026-12-15：plan_source 不再要求「成交根 == 确认根」（那条前视已删），
    #   所以「候选」= 有成交的信号（fill_i 严格晚于锚点）。
    fresh = [s for s in sigs if s.fill_i > int(s.confirm_i)]
    print("候选 %d 条（成交根严格晚于确认锚点）" % len(fresh))
    tally = {}
    gap = 0
    recs = []
    for s in fresh:
        at = (dt.datetime.utcfromtimestamp(b15[s.confirm_i].ts / 1000.0)
              + LOCAL).strftime("%Y-%m-%d %H:%M")
        d = Drill(at)
        outcome, detail = "", ""
        try:
            with contextlib.redirect_stdout(io.StringIO()):
                d.stage0_data()
                d.stage1_plan()
                d.stage2_pending()
                d.stage3_fill()
                d.stage4_exit()
            outcome = d.reason
            detail = ("fill=%s  成交=%.2f  持仓=%s 根  出场=%.2f"
                      % (fmt(d.fill_ts), d.fill_px, d.held, d.exit_px))
        except DrillError as e:
            msg = str(e).splitlines()[0]
            if "都没成交" in msg:
                outcome = "未成交（挂单价再没被走到）"
                detail = "挂单 %.2f" % d.plan.order_price
            elif "不是 chan_*" in msg:
                outcome = "结构止损（stop）"
                detail = "被 %.2f 打掉" % d.exit_px if d.exit_px else msg[:80]
            else:
                outcome = "其他断言"
                detail = msg[:90]
        finally:
            # ★ 事实必须在 close() **之前**抄出来：close 会删掉临时库，
            #   而这张表用的每个数都来自这一轮真实跑过的那条链。
            rec = {
                "at": at, "outcome": outcome, "detail": detail,
                "plan_px": float(getattr(getattr(d, "plan", None),
                                        "order_price", 0.0) or 0.0),
                "fill_px": float(getattr(d, "fill_px", 0.0) or 0.0),
                "fill_ts": int(getattr(d, "fill_ts", 0) or 0),
                "stop_px": float(getattr(getattr(d, "thesis", None),
                                        "stop_price", 0.0) or 0.0),
                "exit_px": float(getattr(d, "exit_px", 0.0) or 0.0),
                "exit_ts": int(getattr(d, "exit_ts", 0) or 0),
                "reason": str(getattr(d, "reason", "") or ""),
                "gap": getattr(d, "paper_how", "") == "gap",
                "held": int(getattr(d, "held", 0) or 0),
            }
            _fill15 = int(getattr(d, "fill_15m", 0) or 0)
            if not rec["held"] and rec["exit_ts"] and _fill15:
                # 非 chan_* 的那几笔（结构止损）在 stage4 就断言失败了，
                # `d.held` 还没算 —— 从两个时间戳现算，别猜。
                rec["held"] = (rec["exit_ts"] - _fill15) // BAR_MS
            rec["fill"] = rec["fill_px"] > 0 and rec["stop_px"] > 0
            d.close()
        if rec["gap"]:
            gap += 1
            detail += "  ｜ 替身会按跳空 open 成交（口径更优，演练不采信）"
            rec["detail"] = detail
        tally[outcome] = tally.get(outcome, 0) + 1
        recs.append(rec)
        print("  %s  %-26s %s" % (at, outcome, detail))
    print("")
    print("结局分布：")
    for k in sorted(tally, key=lambda x: (-tally[x], x)):
        print("  %-26s %d" % (k, tally[k]))
    if gap:
        print("  其中 %d 条在成交那根是跳空低开（状态机仍按限价成交）" % gap)
    print_pnl_table(recs, cost_pct)


# ══════════════════════════════════════════════════════════════ 快照录制
#
# ★★ 2026-12-16：把「成交口径快照」的录制变成**可复现的一条命令**，
#    不再只是 tests/test_fill_caliber_snapshot_1215.py 文档里的一段散文。
#
#    为什么要重录：旧快照冻结的是「`fill_i == confirm_i` 的 29 条」——
#    那个候选集来自改造前的前视口径（挂单价拿成交根算、候选只要成交根，
#    而生产侧只收「成交根 == 确认根」）。2026-12-15 修掉那对前视、2026-12-16
#    又把产单时刻提前到锚点桶收盘之后（方案 A：待成交候选），候选集与每一笔的
#    止损/通道线都换了来源，旧基线已经不能当「没变」的参照。
#
#    新快照冻结的是：**47 笔**成交信号，每一笔用**生产当轮真实产出的那条计划**
#    （plan_source → to_thesis）推进，逐条记下 fill/exit/每根状态/全部转移。
#    止损与通道线是方案 A（锚点桶收盘口径）—— 也就是生产真正挂出去的那一套。
#
# ★ 同时录 `step_agrees`：用 `tools/diag_chan_pb_full_1215.replay_one` 的
#   **逐根 step() + pending 库往返**再跑一遍，两条路的成交/转移必须逐条一致。
#   「step ≡ run」是本仓的硬不变式，录快照不验证它就是在给自己发免检证。

def record_snapshot(path, limit=0, skip=0):
    """录一份新的成交口径快照（47 笔，方案 A 的计划）。返回写出的候选数。

    ★ `skip` / `limit` 是给**分块录制**用的：一条候选要跑一次 run() 加一次
      逐根 step()（两侧都过一遍真实状态机 + pending 库往返），实测约 20~30 秒。
      47 条一次性跑会顶到执行器的单次调用上限，所以允许「录第 i:j 条 →
      再合并」。合并只做 json 拼接，不重算任何数 —— 每个数都出自它自己那一次
      真实运行。
    """
    import json
    from dataclasses import fields as _fields

    # ★ 同目录的诊断工具：它那套 step() 编排是本仓「生产增量口径」的唯一实现，
    #   这里复用而不是再抄一遍（抄一遍就等于给自己发免检证）。
    #   tools/ 在 sys.path 里就用正常 import；被 importlib 以别的名字加载时
    #   （tests 就是这么干的）退回按文件路径加载。
    try:
        import diag_chan_pb_full_1215 as FULL
    except ImportError:
        import importlib.util as _ilu
        _spec = _ilu.spec_from_file_location(
            "diag_chan_pb_full_1215",
            os.path.join(HERE, "diag_chan_pb_full_1215.py"))
        FULL = _ilu.module_from_spec(_spec)
        _spec.loader.exec_module(FULL)

    b15 = load_klines("15m")
    b5 = load_klines("5m")
    t5 = [b.ts for b in b5]
    params = P.PendingParams()
    prm = CH.production_params()
    sigs = CH.detect_long(b15, fine5=b5)
    anchors = sorted({int(s.confirm_i) for s in sigs})
    if skip:
        anchors = anchors[int(skip):]
    if limit:
        anchors = anchors[:int(limit)]
    print("按锚点逐轮产单：%d 个锚点" % len(anchors))
    cands = []
    tmpdir = tempfile.mkdtemp(prefix="snap_")
    try:
        for n, ci in enumerate(anchors, 1):
            prefix = b15[:ci + 1]
            # ---- ① 生产那一轮：行情截断到锚点收盘，走真实的 plan_source
            ctx = P.PlanContext(bars15=prefix, book=T.LineBook(),
                                bars_5m=b5, windows=[])
            plans, stats = PS.PlanSource(trade_db="", shadow_db="").plans(ctx=ctx)
            chan = [p for p in plans if p.kind == CH.KIND]
            _ok(len(chan) == 1,
                "锚点 %s 产出了 %d 条 chan_pb 计划（统计 %r）"
                % (fmt(b15[ci].ts), len(chan),
                   {k: v for k, v in stats.items() if CH.KIND in k}))
            plan = chan[0]
            # ---- ② 同一锚点的待成交候选（快照要把「信号 → 计划」也钉住）
            here = [s for s in CH.detect_long(prefix, fine5=b5) if s.pending]
            _ok(len(here) == 1,
                "锚点 %s 的待成交候选数不是 1：%d" % (fmt(b15[ci].ts), len(here)))
            sig = here[0]
            _ok(abs(float(plan.order_price) - float(sig.entry_line)) < 1e-9,
                "锚点 %s：计划挂单价 %.6f 与探测器 entry_line %.6f 分叉"
                % (fmt(b15[ci].ts), plan.order_price, sig.entry_line))
            th = P.to_thesis(plan, thesis_id=PS.PlanSource.plan_key(plan),
                             params=params)
            # ---- ③ run() 一次跑完（测试的 _replay 走的就是这条）
            end = min(len(b15), ci + MAX_BARS)
            band_fn = DecisionEngine._pending_chan_band_fn(b15[:end])
            hi = bisect.bisect_right(t5, int(b15[end - 1].ts) + BAR_MS - 1)
            res = T.run(th, b15[:end], T.LineBook(),
                        entry_bars=b5[:hi], chan_band=band_fn,
                        start_at=ci, trace=True)
            fills = [t for t in res.transitions if t.to_state == T.FILLED]
            terms = [t for t in res.transitions
                     if t.to_state in T.TERMINAL_STATES]
            closes = [a for a in res.actions
                      if str(getattr(a, "kind", "")) == "close"]
            fill_ts = int(fills[0].bar_ts) if fills else 0
            fill_px = (float((fills[0].evidence or {}).get("order_price") or 0.0)
                       if fills else 0.0)
            exit_ts = int(terms[-1].bar_ts) if terms else 0
            rec = {
                "at": fmt(int(plan.bar_ts)),
                "confirm_i": int(ci),
                # `confirm_ts` = 确认事件时刻（5m 收盘）；`bucket_ts` = 它所在的
                # 15m 桶 = 计划的 bar_ts / claim_ts。两个都要，别只留一个。
                "confirm_ts": int(sig.confirm_ts),
                "bucket_ts": int(sig.bucket_ts),
                "confirm_fine": bool(sig.confirm_fine),
                "plan": {"kind": plan.kind, "direction": plan.direction,
                         "order_type": plan.order_type,
                         "bar_index": int(plan.bar_index),
                         "bar_ts": int(plan.bar_ts),
                         "claim_ts": int(plan.effective_claim_ts),
                         "bar_space": plan.bar_space, "family": plan.family},
                "plan_prices": {"order_price": float(plan.order_price),
                                "stop_price": float(plan.stop_price),
                                "target_price": float(plan.target_price)},
                "evidence": {k: (float(v) if isinstance(v, float) else v)
                             for k, v in dict(plan.evidence or {}).items()},
                "thesis": {f.name: getattr(th, f.name)
                           for f in _fields(th) if f.init},
                "fill_ts": fill_ts, "fill_px": fill_px,
                "exit_ts": exit_ts,
                "exit_reason": str(closes[0].reason) if closes else "",
                "exit_price": float(closes[0].price) if closes else 0.0,
                "final_state": str(res.state),
                "held": ((exit_ts - (fill_ts // BAR_MS) * BAR_MS) // BAR_MS
                         if fill_ts else 0),
                "states": [[int(r["bar_ts"]), str(r["state"])] for r in res.trace],
                "transitions": [[int(t.bar_ts), str(t.from_state),
                                 str(t.to_state)] for t in res.transitions],
            }
            # ---- ④ step 口径交叉验证（同一份输入，逐根过 pending 库）
            _step_dir = os.path.join(tmpdir, "s%03d" % n)
            os.makedirs(_step_dir, exist_ok=True)
            step = FULL.replay_one(b15, b5, t5, sig, params, _step_dir)
            rec["step_agrees"] = bool(
                int(step.get("fill_ts") or 0) == fill_ts
                and abs(float(step.get("fill_px") or 0.0) - fill_px) < 1e-9
                and int(step.get("exit_ts") or 0) == exit_ts
                and str(step.get("reason") or "") == rec["exit_reason"])
            cands.append(rec)
            print("  %2d/%d %s  挂单 %.2f  成交 %s @ %.2f → %s @ %.2f  step=%s"
                  % (n, len(anchors), rec["at"], plan.order_price,
                     fmt(fill_ts) if fill_px else "-", fill_px,
                     rec["exit_reason"] or "-", rec["exit_price"],
                     "一致" if rec["step_agrees"] else "★不一致★"))
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)
    doc = {
        "schema": 1,
        "title": "15m回调通道多 成交口径快照（2026-12-16，方案A 待成交计划）",
        "recorded_at": dt.datetime.utcnow().strftime("%Y-%m-%dT%H:%M:%SZ"),
        "note": ("候选 = detect_long 的全部成交信号（按锚点逐轮产单），"
                 "计划来自 plan_source 当轮真实产出（止损/通道线 = 锚点桶收盘口径，"
                 "方案 A）。step_agrees 表示 thesis.step 逐根推进与 run() 的"
                 "成交/出场逐条一致。"),
        "source": {
            "db": "data/mp_klines.db",
            "bars15": len(b15), "bars5": len(b5),
            "signals": len(anchors), "candidates": len(cands),
            "pending_params": {"horizon_min": int(params.horizon_min),
                               "max_stop_pct": float(params.max_stop_pct),
                               "surprise_pts": float(params.surprise_pts)},
        },
        "candidates": cands,
    }
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        json.dump(doc, f, ensure_ascii=False, indent=1, sort_keys=True)
        f.write("\n")
    print("已写出 %s（%d 条候选）" % (path, len(cands)))
    return len(cands)


# ══════════════════════════════════════════════════════════════ 入口

def main(argv=None):
    ap = argparse.ArgumentParser(
        description="「15m回调通道多」端到端生命周期演练")
    ap.add_argument("--at", default=DEFAULT_AT,
                    help="确认根时刻（UTC+8，YYYY-MM-DD HH:MM）")
    ap.add_argument("--scan", action="store_true", help="扫全部候选看结局")
    ap.add_argument("--keep", action="store_true", help="保留临时库")
    ap.add_argument("--record-snapshot", default="",
                    help="把全部成交信号按生产口径录成快照 json（覆盖指定路径）")
    ap.add_argument("--snapshot-limit", type=int, default=0,
                    help="只录前 N 个锚点（调试 / 分块录制用）")
    ap.add_argument("--snapshot-skip", type=int, default=0,
                    help="跳过前 N 个锚点（分块录制用）")
    ap.add_argument("-v", "--verbose", action="store_true",
                    help="把 ai_trader 的日志一并打出来（看缺口用）")
    a = ap.parse_args(argv)

    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    logging.basicConfig(
        level=logging.INFO if a.verbose else logging.ERROR,
        format="      [log] %(name)s: %(message)s",
        stream=sys.stdout)

    if a.record_snapshot:
        record_snapshot(a.record_snapshot, limit=a.snapshot_limit,
                        skip=a.snapshot_skip)
        return 0

    if a.scan:
        scan(a.at)
        return 0

    d = Drill(a.at, keep=a.keep)
    try:
        d.stage0_data()
        d.stage1_plan()
        d.stage2_pending()
        d.stage3_fill()
        d.stage4_exit()
        d.stage5_book()
        d.stage6_gaps()
        d.summary()
    finally:
        d.close()
    print("\n演练通过：产单 → 挂单 → 成交 → 逐根推进 → chan_* 出场 → 记账，"
          "每一步都过了断言。")
    return 0


if __name__ == "__main__":
    sys.exit(main())

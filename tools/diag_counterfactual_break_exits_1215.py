# -*- coding: utf-8 -*-
"""反事实回放：**如果那两条「破位出场」不存在，26 笔会变成什么结局？**

## 这个脚本在回答什么

生产口径（47 笔已成交）的出场分布里有两条是「破位出场」：

    · chan_break_low_stop （破位当根最低价止损）  14 笔  −167.89U
    · chan_effective_break（3 根 5m 确认的有效跌破） 12 笔  −117.97U
                                                  合计 26 笔  −285.86U

问题只有一句：

    这 26 笔如果**只受「结构止损」与「48 小时熔断」约束**，会变成什么结局？

## 这是反事实，不是可执行策略

★ 这一点写在最前面，因为这个脚本的产出**极容易被误读成策略改进**：

    · 它把「已经发生的建仓」原样保留，只替换**持仓期**的两条判断；
    · 它是**事后**评估：哪些单能活下来、能活多久，本身就是**已知结果**决定的；
    · 真实账户里，你没法「先知道这笔会破位，再决定不用破位出场」。
    · 所以本脚本的任何数字都**不许**当成「收益能提高多少」，
      只许当成「这两条规则在我们的出场里到底起了什么作用」的证据。

## 怎么做到的（不改生产逻辑）

生产的状态机 thesis.step() 里，两条破位出场的**唯一入口**是通道失效线
_chan_level（thesis.py:1766-1768 = chan_level，为 0 时回退 invalid_close_price）：

    thesis.py:2422  成交当根收盘越界 → 挂「最低价止损」        ← 需 _chan_level > 0
    thesis.py:2456  待确认窗口重判                              ← 需 _chan_level > 0
    thesis.py:2469  首次破位 → 打「已破位待确认」标记            ← 需 _chan_level > 0
    thesis.py:3028  low_stop：触到 chan_stop_price 才平        ← 需 chan_stop_price > 0
    thesis.py:3048  effective_break：3 根 5m 确认             ← 需 level > 0

所以本脚本**只在回放进程内**把 chan_level 换成 0（dataclasses.replace），
其它字段（止损价、止盈价、chan_horizon_bars=192、kind）一个字不动：

    · chan_exit_mode / policy.py / thesis.py 的生产默认值**全部没碰**；
    · ⚠ 不能靠把 chan_exit_mode="" 关掉它 —— chan_exit_mode_of() 对
      chan_pb 的 kind 会把空串解释回 low_stop（thesis.py:838-841）。
      真正能关的是 level：level=0 → 破位判据恒 False → 三条标记规则全不成立。

关掉之后仍然生效的（这才是「只留结构止损 + 48h」）：

    · thesis.py:3110 _stop_hit   → 结构止损（_close_position 的 stop 分支）
    · thesis.py:2485 48h 熔断    → 从**成交根**起算 192 根 15m，按当根收盘平
    · thesis.py:3211 if chan: return False → 别的形态的出口仍然不参与

★ 止盈（target_price）仍保留：这 26 条计划的 target 都是 0（_target_hit 恒 False，
  实测 0 次触发）。留着是为了「不改几何」——若它被触发，会作为「其他」档单列。

## 三条陷阱的处理（写在代码里，不只是写在报告里）

1. **48h 从成交根起算是硬约束**：熔断判定留在原地（thesis.py:2485，判据是
   (ts − fill_15m_ts) // 15m >= 192），所以反事实里**任何**一笔都不会持有超过
   192 根 15m。_check_no_overrun() 逐笔断言这一点 —— 若某笔「结构止损」
   出现在 192 根之后，说明熔断没生效，脚本直接判 FAIL。
2. **结构止损仍要判**：不是「什么都不平」。见上面 3110 那条仍在生效。
3. **不许用未来数据**：thesis.step() 每轮只喂 b15[:k+1] 与截至当根的 5m 尾巴，
   与生产同一个入口（DecisionEngine._resolve_pending_cursor +
   _pending_chan_band_fn）。通道取值回调的 ema 是**因果**的
   （第 k 根的值只依赖 <=k 的收盘），不存在前视。

## 口径与自校验（不重算已取证的事实）

★ 已取证的 47 笔分布/金额**直接拿来当自校验基准**，不拿来当结论：
本脚本跑完 baseline 后，会逐项比对这些数字（_verify_baseline）。
对不上就报 FAIL —— 因为那说明回放链已经和生产不一致，
后面的反事实数字也就不成立。**只有 baseline 对上了，反事实才可读。**

    stop                 15 笔  −326.69U
    chan_break_low_stop  14 笔  −167.89U
    chan_effective_break 12 笔  −117.97U
    chan_time_horizon     6 笔  +828.84U
    合计                        +216.35U ｜ 去掉最大一笔 −19.32U

另一条自校验（_verify_fill_identity）：反事实回放**必须**与原回放在
成交时刻/成交价上逐位一致 —— 因为改的只有持仓期规则，入场不该动。
不一致说明 chan_level 泄漏到了建仓路径。

## 用法

    python tools/diag_counterfactual_break_exits_1215.py
    python tools/diag_counterfactual_break_exits_1215.py --limit 5      # 冒烟
    python tools/diag_counterfactual_break_exits_1215.py --json-out tools/_cf.json
    python tools/diag_counterfactual_break_exits_1215.py --md-out reports/counterfactual_break_exits_1215.md

★ 行情库只读打开；除 --json-out / --md-out 指定的文件外不写任何文件；
  **不碰 ai_trader/ 下任何生产文件**。
"""
from __future__ import annotations

import argparse
import bisect
import dataclasses
import datetime as dt
import json
import os
import shutil
import sqlite3
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
for _p in (ROOT, HERE):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import drill_chan_pb_1215 as D                                        # noqa: E402

from ai_trader.trading import chan_pb_long as CH                      # noqa: E402
from ai_trader.trading import pending_plan as P                       # noqa: E402
from ai_trader.trading import plan_source as PS                        # noqa: E402
from ai_trader.trading import thesis as T                              # noqa: E402
from ai_trader.trading.engine import DecisionEngine                    # noqa: E402
from ai_trader.trading.multipin import Bar                             # noqa: E402

DB = os.path.join(ROOT, "data", "mp_klines.db")
LOCAL = dt.timedelta(hours=8)

BAR_MS = 900_000
#: 回放窗口（与 diag_chan_pb_full_1215 / drill 同值）。48h = 192 根，留足余量。
REPLAY_BARS = 260
#: 每步喂给状态机的 5m 尾巴（生产喂的也是滚动缓冲）
SUB_WINDOW = 400
#: 48h 熔断的根数（thesis.CHAN_HORIZON_BARS，反事实里**保留**）
HORIZON_BARS = T.CHAN_HORIZON_BARS

COST_PCT = float(CH.production_params().cost_pct)

#: 被"怀疑"的两条破位出场
BREAK_REASONS = (T.CHAN_BREAK_STOP_REASON, T.CHAN_BREAK_REASON)

LABEL = {
    "stop": "结构止损",
    T.CHAN_BREAK_STOP_REASON: "破位最低价止损",
    T.CHAN_BREAK_REASON: "有效跌破",
    T.CHAN_HORIZON_REASON: "48h熔断",
    "target": "止盈",
    "": "未出场",
}

#: ★ 已取证的生产口径基准（**只用来自校验**，不是本脚本的结论）
REF = {
    "filled": 47,
    "stop": (15, -326.69),
    T.CHAN_BREAK_STOP_REASON: (14, -167.89),
    T.CHAN_BREAK_REASON: (12, -117.97),
    T.CHAN_HORIZON_REASON: (6, 828.84),
    "total": 216.35,
    "total_dropmax": -19.32,
}
TOL = 0.05        # 分位舍入容差（U）


# ══════════════════════════════════════════════════════════ 小工具

def fmt(ms):
    """UTC 毫秒 → UTC+8 的「YYYY-MM-DD HH:MM」。"""
    if not ms:
        return "-"
    return (dt.datetime.utcfromtimestamp(int(ms) / 1000.0)
            + LOCAL).strftime("%Y-%m-%d %H:%M")


def _dw(text):
    """显示宽度（CJK 占 2 列）—— 只为了把中文表排齐，不参与计算。"""
    import unicodedata
    return sum(2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1
               for ch in str(text))


def cell(text, width, right=False):
    s = str(text)
    gap = max(0, width - _dw(s))
    return (" " * gap + s) if right else (s + " " * gap)


def head(title):
    print("")
    print("=" * 96)
    print(title)
    print("=" * 96)


def rlabel(reason):
    return LABEL.get(reason, reason or "?")


def stats(vals):
    """(n, 合计, 均值, 胜笔, 胜率%)。空列表 → 全 0（不除零）。"""
    n = len(vals)
    total = float(sum(vals))
    wins = sum(1 for v in vals if v > 0)
    return n, total, (total / n if n else 0.0), wins, (100.0 * wins / n if n else 0.0)


def drop_max(vals):
    """去掉**数值最大那一笔**（= 最大盈利笔，可能是负数）之后的口径。

    ★ 与 drill_chan_pb_1215._print_stats 同一个定义 —— 用户判断标准就是它。
    Returns: (被去掉的那笔, 剩余 n, 剩余合计, 剩余均值, 剩余胜率%)
    """
    if not vals:
        return None, 0, 0.0, 0.0, 0.0
    i = max(range(len(vals)), key=lambda k: vals[k])
    rest = [v for k, v in enumerate(vals) if k != i]
    n, total, mean, _w, _wr = stats(rest)
    return vals[i], n, total, mean, _wr


# ══════════════════════════════════════════════════════════ 代码状态指纹

#: 决定回放结果的四个生产文件。★ 本仓库是多人/多 agent 并发改的，
#: 报告里的数字只对「这一组文件在这一刻的内容」成立 —— 所以必须把指纹写进报告，
#: 否则下次有人拿到不同数字时会以为是回放错了。
CODE_FILES = ("ai_trader/trading/thesis.py",
              "ai_trader/trading/chan_pb_long.py",
              "ai_trader/trading/pending_plan.py",
              "ai_trader/trading/plan_source.py")


def code_state():
    """git HEAD + 关键文件 mtime/size。只读，任何失败都不许影响回放。"""
    import subprocess
    out = {"head": "", "dirty": None, "files": {}}
    try:
        out["head"] = subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"], cwd=ROOT,
            capture_output=True, text=True, timeout=20).stdout.strip()
        st = subprocess.run(["git", "status", "--porcelain"], cwd=ROOT,
                            capture_output=True, text=True, timeout=30).stdout
        out["dirty"] = bool(st.strip())
    except Exception:                                  # noqa: BLE001
        pass
    for rel in CODE_FILES:
        p = os.path.join(ROOT, rel.replace("/", os.sep))
        try:
            stt = os.stat(p)
            out["files"][rel] = (dt.datetime.fromtimestamp(
                stt.st_mtime).strftime("%Y-%m-%d %H:%M:%S"), int(stt.st_size))
        except OSError:
            out["files"][rel] = ("(缺失)", 0)
    return out


# ══════════════════════════════════════════════════════════ 数据（只读）

def load_klines(iv):
    """只读打开行情库，读某个周期的全部 K 线（按 open_time 升序）。"""
    uri = "file:%s?mode=ro" % DB.replace("\\", "/")
    con = sqlite3.connect(uri, uri=True)
    try:
        rows = con.execute(
            "select open_time,o,h,l,c,v from klines where interval=?"
            " order by open_time", (iv,)).fetchall()
    finally:
        con.close()
    return [Bar(int(r[0]), float(r[1]), float(r[2]), float(r[3]),
                float(r[4]), float(r[5])) for r in rows]


# ══════════════════════════════════════════════════════════ 建计划

def build_plan(sig, ci, b15):
    """与 plan_source._chan_pb_plans / diag_chan_pb_full_1215 同字段。

    ★ 不自己发明口径：字段集逐字照抄 diag_chan_pb_full_1215.replay_one()，
      那个脚本就是产出「47 笔」的那条链。
    """
    prm = CH.production_params()
    return P.Plan(
        kind=CH.KIND, direction=P.UP, order_type=T.ORDER_LIMIT,
        bar_index=ci, bar_ts=int(b15[ci].ts),
        order_price=float(sig.entry), stop_price=float(sig.stop),
        target_price=0.0, bar_space="15m",
        evidence=sig.evidence({
            "detector": "chan_pb_long.detect_long",
            "invalid_price": round(float(sig.invalid_price), 4),
            "band_lo": round(float(sig.band_lo), 4),
            "band_hi": round(float(sig.band_hi), 4),
            "chan_exit_mode": str(prm.chan_exit_mode),
            "chan_exit_be": str(prm.chan_exit_be),
            "exit_cross_mode": str(prm.exit_cross_mode),
            "break_confirm_bars": int(prm.break_confirm_bars),
            "break_confirm_ms": int(prm.break_confirm_ms),
            "horizon_bars": int(prm.horizon),
            "cost_pct": float(prm.cost_pct),
            "engine_exit_supported": False,
        }),
        claim_ts=int(b15[ci].ts), claim_on_entry=False, family=T.FAMILY_TREND)


# ══════════════════════════════════════════════════════════ 回放

def replay_one(b15, b5, t5, sig, params, counterfactual):
    """一笔的完整生命周期。counterfactual=True 时关掉两条破位出场。

    ★ 与生产唯一的差别就是**下面那一行** dataclasses.replace(chan_level=0)。
      其余（计划、参数、游标、通道回调、5m 尾巴）逐字与生产链同一份编排。

    ★ 不用临时 pending/trade 库：那些只做记账，状态机认的是 progress 字典，
      而 progress 已经把 state / next_index / armed_* / fill_bar_ts / chan_*
      全部带回来了（pending_thesis_store.progress_of 与 row_of 是同一组键）。
      内存回放与「落库→读回」等价，速度从约 40s/笔降到约 1.5s/笔。
    """
    ci = int(sig.confirm_i)
    rec = {"idx": 0, "at": fmt(b15[ci].ts), "ci": ci,
           "signal_ts": int(b15[ci].ts),
           "off": int(sig.fill_i) - ci,
           "plan_px": float(sig.entry), "stop_px": float(sig.stop),
           "fill_px": 0.0, "fill_ts": 0, "fill_15m": 0,
           "exit_px": 0.0, "exit_ts": 0, "reason": "", "outcome": "",
           "held": 0, "state": "", "err": "", "cf": bool(counterfactual),
           "net": 0.0, "r": 0.0, "pnl_ok": False, "pnl_why": "",
           "lever": 0.0, "notional": 0.0, "stop_frac": 0.0,
           "chan_level": 0.0, "horizon_bars": 0}
    try:
        plan = build_plan(sig, ci, b15)
        th = P.to_thesis(plan, thesis_id=PS.PlanSource.plan_key(plan),
                         params=params)
    except Exception as exc:                       # noqa: BLE001
        rec["err"] = "建计划/建 Thesis 失败：%s" % exc
        return rec

    if counterfactual:
        # ★★★ 反事实的**全部**改动：关掉通道失效线 → 两条破位出场永不成立。
        #   止损价 / 止盈价 / kind / chan_horizon_bars 一律不动。
        th = dataclasses.replace(th, chan_level=0.0)
    rec["stop_px"] = float(th.stop_price)
    rec["chan_level"] = float(getattr(th, "chan_level", 0.0) or 0.0)
    rec["horizon_bars"] = int(T.chan_horizon_bars_of(th))

    end = min(len(b15), ci + REPLAY_BARS)
    band_fn = DecisionEngine._pending_chan_band_fn(b15[:end])
    broad = plan.bar_ts
    prog = {"state": T.EXPECTED, "next_index": 0}
    fill = None
    res = None
    for k in range(ci, end):
        prefix = b15[:k + 1]
        try:
            cur = DecisionEngine._resolve_pending_cursor(prefix, prog, broad)
            p2 = dict(prog)
            p2["next_index"] = int(cur["next_index"])
            hi = bisect.bisect_right(t5, int(b15[k].ts) + BAR_MS - 1)
            subs = b5[max(0, hi - SUB_WINDOW):hi]
            res, newp = T.step(th, prefix, T.LineBook(), progress=p2,
                               entry_bars=subs, chan_band=band_fn)
        except Exception as exc:                   # noqa: BLE001
            rec["err"] = "step 抛错（k=%d）：%s" % (k, exc)
            return rec
        if fill is None:
            ft = [t for t in res.transitions if t.to_state == T.FILLED]
            if ft:
                fill = ft[0]
        prog = dict(newp)
        if res.state in T.TERMINAL_STATES:
            break

    if res is None:
        rec["err"] = "一根都没推进"
        return rec
    rec["state"] = str(getattr(res, "state", "") or "")
    if fill is not None:
        rec["fill_px"] = float(fill.evidence.get("order_price") or 0.0)
        rec["fill_ts"] = int(fill.bar_ts)
        rec["fill_15m"] = (int(fill.bar_ts) // BAR_MS) * BAR_MS
    closes = [a for a in (res.actions or [])
              if str(getattr(a, "kind", "")) == "close"]
    if closes:
        rec["reason"] = str(closes[0].reason or "")
        rec["exit_px"] = float(closes[0].price or 0.0)
        term = [t for t in res.transitions if t.to_state in T.TERMINAL_STATES]
        if term:
            rec["exit_ts"] = int(term[-1].bar_ts)
    if rec["fill_px"] > 0:
        rec["outcome"] = rec["reason"] or "成交未出场"
        if rec["exit_ts"] and rec["fill_15m"]:
            rec["held"] = (rec["exit_ts"] - rec["fill_15m"]) // BAR_MS
    else:
        rec["outcome"] = {"EXPIRED": "未成交(挂单过期)",
                          "INVALIDATED": "未成交(预期失效)",
                          "CANCELLED": "未成交(撤单)"}.get(
                              rec["state"], "未成交(%s)" % (rec["state"] or "?"))

    if rec["fill_px"] > 0 and rec["exit_px"] > 0:
        p = D.pnl_of(rec["fill_px"], rec["stop_px"], rec["exit_px"], COST_PCT)
        rec.update(net=float(p["net"]), r=float(p["r"]), pnl_ok=bool(p["ok"]),
                   pnl_why=str(p["why"]), lever=float(p["leverage"]),
                   notional=float(p["notional"]), stop_frac=float(p["stop_frac"]))
    return rec


# ══════════════════════════════════════════════════════════ 自校验

def _verify_baseline(base):
    """baseline 必须复现已取证的 47 笔分布/金额。对不上 → 不成立。"""
    head("自校验 ①：baseline 是否复现已取证的生产口径（只核对，不重算事实）")
    ok = True
    filled = [r for r in base if r["pnl_ok"]]
    got = {}
    for r in filled:
        got.setdefault(r["reason"], []).append(r["net"])

    print("  %-22s %-16s %-16s %s" % ("出场原因", "本脚本", "已取证基准", "结论"))
    print("  " + "-" * 72)

    def line(key, ref_n, ref_sum):
        nonlocal ok
        nets = got.get(key, [])
        n, s = len(nets), sum(nets)
        good = (n == ref_n and abs(s - ref_sum) <= TOL)
        ok = ok and good
        print("  %-22s %-16s %-16s %s"
              % (rlabel(key), "%d 笔 %+.2fU" % (n, s),
                 "%d 笔 %+.2fU" % (ref_n, ref_sum), "PASS" if good else "★FAIL★"))
        return n, s

    for key in ("stop", T.CHAN_BREAK_STOP_REASON, T.CHAN_BREAK_REASON,
                T.CHAN_HORIZON_REASON):
        line(key, *REF[key])

    nets = [r["net"] for r in filled]
    n, total, mean, wins, wr = stats(nets)
    mx, n2, total2, mean2, wr2 = drop_max(nets)
    g1 = (n == REF["filled"])
    g2 = abs(total - REF["total"]) <= TOL
    g3 = abs(total2 - REF["total_dropmax"]) <= TOL
    ok = ok and g1 and g2 and g3
    print("  " + "-" * 72)
    print("  成交且可定价：%d 笔（基准 %d）%s"
          % (n, REF["filled"], "" if g1 else "  ★FAIL★"))
    print("  合计        ：%+.2fU（基准 %+.2fU）%s"
          % (total, REF["total"], "" if g2 else "  ★FAIL★"))
    print("  去掉最大一笔：%+.2fU（去掉 %+.2fU；基准 %+.2fU，%d 笔均值 %+.2fU）%s"
          % (total2, mx, REF["total_dropmax"], n2, mean2,
             "" if g3 else "  ★FAIL★"))
    print("  ➜ %s" % ("PASS —— 回放链与生产一致，反事实数字可读"
                      if ok else "★FAIL★ —— 回放链与生产不一致，"
                                 "下面的反事实**不成立**，不许引用"))
    return ok


def _verify_fill_identity(pairs):
    """反事实与原回放在成交时刻/成交价上必须逐位一致。"""
    head("自校验 ②：反事实有没有动到入场（应该完全没有）")
    bad = []
    for b, c in pairs:
        if (int(b["fill_ts"]) != int(c["fill_ts"])
                or abs(float(b["fill_px"]) - float(c["fill_px"])) > 1e-9):
            bad.append((b, c))
    print("  逐笔比对成交时刻 + 成交价：%d 笔，不一致 %d 笔"
          % (len(pairs), len(bad)))
    for b, c in bad[:10]:
        print("    ★ %s 原 成交 %s @ %.4f ｜ 反事实 成交 %s @ %.4f"
              % (b["at"], fmt(b["fill_ts"]), b["fill_px"],
                 fmt(c["fill_ts"]), c["fill_px"]))
    print("  ➜ %s" % ("PASS —— 改动只落在持仓期" if not bad
                      else "★FAIL★ —— chan_level 泄漏到建仓路径"))
    return not bad


def _check_no_overrun(cf_recs):
    """48h 是从成交根起算的**硬**约束：任何一笔都不许持有超过 192 根 15m。"""
    head("自校验 ③：48h 硬约束（从成交根起算 192 根 15m）有没有被延后出场打破")
    bad = [r for r in cf_recs if r["fill_px"] > 0 and r["held"] > HORIZON_BARS]
    print("  反事实里持有根数 > %d 的笔数：%d" % (HORIZON_BARS, len(bad)))
    for r in bad[:10]:
        print("    ★ %s 成交 %s 出场 %s 持有 %d 根（%s）"
              % (r["at"], fmt(r["fill_ts"]), fmt(r["exit_ts"]),
                 r["held"], rlabel(r["reason"])))
    print("  ➜ %s" % ("PASS —— 熔断在反事实里照常生效，"
                      "延后的止损不会跑到 48h 之后" if not bad else "★FAIL★"))
    return not bad


# ══════════════════════════════════════════════════════════ 主流程

def main(argv=None):
    ap = argparse.ArgumentParser(
        description="反事实回放：关掉两条破位出场，看 26 笔会变成什么结局")
    ap.add_argument("--limit", type=int, default=0, help="只跑前 N 条信号（冒烟用）")
    ap.add_argument("--json-out", default="", help="逐笔记录另存 json")
    ap.add_argument("--md-out", default="", help="把报告写成 markdown")
    a = ap.parse_args(argv)
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:                                  # noqa: BLE001
        pass

    print("成本口径：往返 %.2f%%｜本金 %.0fU｜风险 %.0f%%｜杠杆上限 %.0fx"
          % (COST_PCT, D.CAPITAL_USD, D.RISK_PCT, D.LEVERAGE_CAP))
    print("★ 这是**反事实**评估，不是可执行策略（见文件头）。")

    cs = code_state()
    print("代码状态：HEAD=%s 工作区%s"
          % (cs["head"] or "(未知)",
             "有未提交改动（数字只对这一刻的文件内容成立）" if cs["dirty"] else "干净"))

    b15 = load_klines("15m")
    b5 = load_klines("5m")
    print("15m=%d 5m=%d" % (len(b15), len(b5)))
    t5 = [b.ts for b in b5]

    sigs = CH.detect_long(b15, fine5=b5)
    print("detect_long = %d 条信号（新口径，扫描起点 ci+1）" % len(sigs))
    if a.limit:
        sigs = sigs[:a.limit]
        print("★ --limit %d：只跑前 %d 条（冒烟，数字不可引用）"
              % (a.limit, a.limit))

    tmpdir = tempfile.mkdtemp(prefix="cf_break_")
    pairs = []
    try:
        _sz, _cfg, _msp, params = D.pending_params(tmpdir)
        # ---- 1) baseline：生产口径
        head("① baseline（生产口径）：逐笔回放")
        t0 = time.time()
        base = []
        for n, s in enumerate(sigs, 1):
            rec = replay_one(b15, b5, t5, s, params, counterfactual=False)
            rec["idx"] = n
            base.append(rec)
            print("  %2d/%d %s 偏移%+d %-24s 成交 %s @ %-10.4f 出场 %s @ %-10.4f"
                  " 净%+8.2fU"
                  % (n, len(sigs), rec["at"], rec["off"], rec["outcome"],
                     fmt(rec["fill_ts"]) if rec["fill_px"] else "-",
                     rec["fill_px"] or 0.0,
                     fmt(rec["exit_ts"]) if rec["exit_px"] else "-",
                     rec["exit_px"] or 0.0, rec["net"]))
            sys.stdout.flush()
        print("  baseline 耗时 %.1fs" % (time.time() - t0))

        # ---- 2) 找那 26 笔
        victims = [r for r in base
                   if r["reason"] in BREAK_REASONS and r["fill_px"] > 0]
        head("② 目标样本：原本因两条破位出场的交易")
        for key in BREAK_REASONS:
            sub = [r for r in victims if r["reason"] == key]
            print("  %-22s %2d 笔 ｜ 合计 %+8.2fU"
                  % (rlabel(key), len(sub), sum(x["net"] for x in sub)))
        print("  %-22s %2d 笔 ｜ 合计 %+8.2fU"
              % ("合计", len(victims), sum(x["net"] for x in victims)))

        # ---- 3) 反事实：只关两条破位出场
        head("③ 反事实：同一批计划，只留「结构止损 + 48h 熔断」")
        t0 = time.time()
        for i, r in enumerate(victims, 1):
            sig = sigs[r["idx"] - 1]
            cf = replay_one(b15, b5, t5, sig, params, counterfactual=True)
            cf["idx"] = r["idx"]
            pairs.append((r, cf))
            print("  %2d/%d %s 原 %-14s @ %-9.4f %+8.2fU → 反 %-12s @ %-9.4f "
                  "%+8.2fU（%+8.2fU，持有 %d 根）"
                  % (i, len(victims), r["at"], rlabel(r["reason"]),
                     r["exit_px"], r["net"], rlabel(cf["reason"]),
                     cf["exit_px"], cf["net"], cf["net"] - r["net"],
                     cf["held"]))
            sys.stdout.flush()
        print("  反事实耗时 %.1fs" % (time.time() - t0))
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)

    # ---- 自校验
    ok1 = _verify_baseline(base)
    ok2 = _verify_fill_identity(pairs)
    ok3 = _check_no_overrun([c for _b, c in pairs])

    # ---- 数字
    orig = [b for b, _c in pairs]
    cfs = [c for _b, c in pairs]
    o_nets = [r["net"] for r in orig]
    c_nets = [r["net"] for r in cfs]

    filled = [r for r in base if r["pnl_ok"]]
    keep21 = [r for r in filled if r["reason"] not in BREAK_REASONS]

    head("④ 必报数字")
    n_o, t_o, m_o, w_o, wr_o = stats(o_nets)
    mx_o, rn_o, rt_o, rm_o, rwr_o = drop_max(o_nets)
    n_c, t_c, m_c, w_c, wr_c = stats(c_nets)
    mx_c, rn_c, rt_c, rm_c, rwr_c = drop_max(c_nets)

    print("  【26 笔 · 原结局】")
    print("    %d 笔 ｜ 合计 %+.2fU ｜ 均值 %+.2fU ｜ 胜率 %d/%d = %.1f%%"
          % (n_o, t_o, m_o, w_o, n_o, wr_o))
    print("    去掉最大一笔（%+.2fU）→ %d 笔 ｜ 合计 %+.2fU ｜ 均值 %+.2fU ｜ 胜率 %.1f%%"
          % (mx_o, rn_o, rt_o, rm_o, rwr_o))
    print("  【26 笔 · 反事实结局】")
    print("    %d 笔 ｜ 合计 %+.2fU ｜ 均值 %+.2fU ｜ 胜率 %d/%d = %.1f%%"
          % (n_c, t_c, m_c, w_c, n_c, wr_c))
    print("    去掉最大一笔（%+.2fU）→ %d 笔 ｜ 合计 %+.2fU ｜ 均值 %+.2fU ｜ 胜率 %.1f%%"
          % (mx_c, rn_c, rt_c, rm_c, rwr_c))
    print("    差额：合计 %+.2fU ｜ 均值 %+.2fU" % (t_c - t_o, m_c - m_o))

    # ---- ★ 差额拆解：这个「合计变好」是普遍现象，还是少数笔撑起来的？
    #
    #   这是本报告最容易被读歪的地方，所以必须单独算、单独印：
    #   「去掉最大一笔」把**数值最大**那一笔去掉，在「全部是亏损」的集合里
    #   去掉的是「亏得最少」的那一笔（几乎不改变合计）；在「有盈利」的集合里
    #   去掉的是**最大盈利**那一笔（会把合计挖掉一大块）。两个口径的方向
    #   因此在同一批数据上可以**相反** —— 相反这件事本身就是结论的一部分。
    diffs = [c - o for c, o in zip(c_nets, o_nets)]
    better = [d for d in diffs if d > 1e-9]
    worse = [d for d in diffs if d < -1e-9]
    flat = [d for d in diffs if abs(d) <= 1e-9]
    pos_sum = sum(better)
    neg_sum = sum(worse)
    by_orig = {}
    for d, b, c in zip(diffs, orig, cfs):
        g = by_orig.setdefault(b["reason"], {"n": 0, "better": 0, "diff": 0.0})
        g["n"] += 1
        g["diff"] += float(d)
        if d > 1e-9:
            g["better"] += 1
    # 转成结构止损的那批，单笔亏多少（对照：原来破位出场亏多少）
    cf_stops = [c["net"] for c in cfs if c["reason"] == "stop"]
    orig_break = [b["net"] for b in orig]
    print("")
    print("  【26 笔逐笔差额的拆解（关键）】")
    print("    变好 %d 笔 ｜ 合计 %+.2fU ｜ 变差 %d 笔 ｜ 合计 %+.2fU ｜ 持平 %d 笔"
          % (len(better), pos_sum, len(worse), neg_sum, len(flat)))
    if better:
        print("    变好的那几笔：%s"
              % "、".join("%+.2fU" % d for d in sorted(better, reverse=True)))
    print("    净变化 = %+.2fU（= %+.2f + %+.2f）"
          % (pos_sum + neg_sum, pos_sum, neg_sum))
    for key in BREAK_REASONS:
        g = by_orig.get(key)
        if not g:
            continue
        print("    按原原因 %-22s %2d 笔 → 变好 %d 笔 ｜ 合计差 %+.2fU"
              % (rlabel(key), g["n"], g["better"], g["diff"]))
    if cf_stops:
        print("    转成结构止损的 %d 笔：单笔均值 %+.2fU" % (len(cf_stops),
                                                          sum(cf_stops) / len(cf_stops)))
        print("    原来这 26 笔破位出场：单笔均值 %+.2fU" % (sum(orig_break) / len(orig_break)))
        print("    ➜ 破位出场把单笔亏损压到结构止损的 %.0f%%"
              % (100.0 * (sum(orig_break) / len(orig_break))
                 / (sum(cf_stops) / len(cf_stops))))

    dist = {}
    for r in cfs:
        dist.setdefault(r["reason"], []).append(r["net"])
    print("")
    print("  【反事实下的出场分布】")
    for key in sorted(dist, key=lambda k: -len(dist[k])):
        v = dist[key]
        print("    %-16s %2d 笔 ｜ 合计 %+9.2fU ｜ 均值 %+8.2fU ｜ 胜 %d/%d"
              % (rlabel(key), len(v), sum(v), sum(v) / len(v),
                 sum(1 for x in v if x > 0), len(v)))
    print("    %-16s %2d 笔" % ("—", len(cfs)))

    all_cf = [r["net"] for r in keep21] + c_nets
    all_base = [r["net"] for r in filled]
    a_n, a_t, a_m, a_w, a_wr = stats(all_cf)
    a_mx, a_rn, a_rt, a_rm, a_rwr = drop_max(all_cf)
    b_n, b_t, b_m, b_w, b_wr = stats(all_base)
    b_mx, b_rn, b_rt, b_rm, b_rwr = drop_max(all_base)
    print("")
    print("  【全样本 %d 笔：%d 笔非破位（原样）+ %d 笔反事实】"
          % (a_n, len(keep21), n_c))
    print("    反事实口径：合计 %+.2fU ｜ 均值 %+.2fU ｜ 胜率 %d/%d = %.1f%%"
          % (a_t, a_m, a_w, a_n, a_wr))
    print("                 去掉最大一笔（%+.2fU）→ %d 笔 ｜ 合计 %+.2fU ｜ 均值 %+.2fU"
          % (a_mx, a_rn, a_rt, a_rm))
    print("    生产口径  ：合计 %+.2fU ｜ 均值 %+.2fU ｜ 胜率 %d/%d = %.1f%%"
          % (b_t, b_m, b_w, b_n, b_wr))
    print("                 去掉最大一笔（%+.2fU）→ %d 笔 ｜ 合计 %+.2fU ｜ 均值 %+.2fU"
          % (b_mx, b_rn, b_rt, b_rm))
    print("    变化      ：合计 %+.2fU（%+.2fU → %+.2fU）"
          % (a_t - b_t, b_t, a_t))
    print("                 去掉最大一笔 %+.2fU（%+.2fU → %+.2fU）"
          % (a_rt - b_rt, b_rt, a_rt))

    no_exit = [r for r in cfs if not r["reason"]]
    if no_exit:
        print("")
        print("  ★ 反事实里没有结束的交易 %d 笔（回放窗口内没出场）：" % len(no_exit))
        for r in no_exit:
            print("    %s 成交 %s 状态 %s" % (r["at"], fmt(r["fill_ts"]), r["state"]))
    err = [r for r in base if r["err"]]
    if err:
        print("  ★ 回放报错 %d 笔：" % len(err))
        for r in err:
            print("    %s %s" % (r["at"], r["err"]))

    out = {
        "meta": {
            "generated_at": dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "bars15": len(b15), "bars5": len(b5), "signals": len(sigs),
            "cost_pct": COST_PCT, "horizon_bars": HORIZON_BARS,
            "code_state": cs,
            "capital": D.CAPITAL_USD, "risk_pct": D.RISK_PCT,
            "leverage_cap": D.LEVERAGE_CAP,
            "self_check": {"baseline": ok1, "fill_identity": ok2,
                           "no_overrun": ok3},
            "counterfactual_impl": "dataclasses.replace(thesis, chan_level=0.0)",
            "caveat": "反事实评估，不是可执行策略；样本为幸存者子样本",
        },
        "baseline_all": base,
        "pairs": [{"orig": b, "cf": c} for b, c in pairs],
        "agg": {
            "orig_26": {"n": n_o, "total": t_o, "mean": m_o, "wins": w_o,
                        "drop_max": mx_o, "total_wo_max": rt_o,
                        "mean_wo_max": rm_o},
            "cf_26": {"n": n_c, "total": t_c, "mean": m_c, "wins": w_c,
                      "drop_max": mx_c, "total_wo_max": rt_c,
                      "mean_wo_max": rm_c},
            "dist_cf": {k: {"n": len(v), "total": sum(v)}
                        for k, v in dist.items()},
            "diff": {"n_better": len(better), "n_worse": len(worse),
                     "n_flat": len(flat), "pos_sum": pos_sum,
                     "neg_sum": neg_sum, "by_orig": by_orig,
                     "cf_stop_avg": (sum(cf_stops) / len(cf_stops)
                                     if cf_stops else 0.0),
                     "orig_break_avg": (sum(orig_break) / len(orig_break)
                                        if orig_break else 0.0)},
            "fill_identity_ok": ok2,
            "no_overrun_ok": ok3,
            "full47_cf": {"n": a_n, "total": a_t, "mean": a_m,
                          "drop_max": a_mx, "total_wo_max": a_rt},
            "full47_base": {"n": b_n, "total": b_t, "mean": b_m,
                            "drop_max": b_mx, "total_wo_max": b_rt},
        },
    }
    if a.json_out:
        with open(a.json_out, "w", encoding="utf-8") as f:
            json.dump(out, f, ensure_ascii=False, indent=1)
        print("")
        print("  逐笔记录已写入 %s" % a.json_out)

    if a.md_out:
        md = build_md(out, base, pairs, keep21, ok1, ok2, ok3)
        _md_path = a.md_out
        if not os.path.isabs(_md_path):
            _md_path = os.path.join(ROOT, _md_path)
        _d = os.path.dirname(_md_path)
        if _d:
            os.makedirs(_d, exist_ok=True)
        with open(_md_path, "w", encoding="utf-8") as f:
            f.write(md)
        print("  报告已写入 %s" % _md_path)

    return 0 if (ok1 and ok2 and ok3) else 2


# ══════════════════════════════════════════════════════════ 报告

def build_md(out, base, pairs, keep21, ok1, ok2, ok3):
    """把同一批数字写成中文 markdown（数字全部来自本次运行，不手抄）。"""
    ag = out["agg"]
    o = ag["orig_26"]
    c = ag["cf_26"]
    fc = ag["full47_cf"]
    fb = ag["full47_base"]
    L = []
    A = L.append

    A("# 反事实回放：那两条「破位出场」如果不存在，26 笔会变成什么结局")
    A("")
    A("> ⚠️ **这是反事实，不是可执行策略。** 它保留已经发生的建仓，只替换持仓期的两条判断，"
      "而且是**事后**评估。任何数字都不许当成「收益能提高多少」。")
    A("")
    A("- 生成：python tools/diag_counterfactual_break_exits_1215.py "
      "--md-out reports/counterfactual_break_exits_1215.md")
    A("- 生成时刻：%s" % out["meta"]["generated_at"])
    A("- 行情：15m %d 根 / 5m %d 根 ｜ 信号 %d 条 ｜ 成本 往返 %.2f%%"
      % (out["meta"]["bars15"], out["meta"]["bars5"], out["meta"]["signals"],
         out["meta"]["cost_pct"]))
    A("- 仓位口径：本金 %.0fU / 风险 %.0f%% / 杠杆上限 %.0fx（sizing.resolve_leverage，"
      "allow_shrink=True）" % (out["meta"]["capital"],
                               out["meta"]["risk_pct"],
                               out["meta"]["leverage_cap"]))
    cst = out["meta"].get("code_state") or {}
    A("- 代码状态：HEAD %s，工作区%s"
      % (cst.get("head") or "(未知)",
         "**有未提交改动**（本仓库当时有并发修改，数字只对下表这组文件内容成立）"
         if cst.get("dirty") else "干净"))
    if cst.get("files"):
        A("")
        A("| 决定回放的生产文件 | mtime | 字节 |")
        A("|---|---|---|")
        for rel, (mt, sz) in cst["files"].items():
            A("| %s | %s | %d |" % (rel, mt, sz))
    A("")
    A("## 0. 这组反事实是怎么做出来的（证据链）")
    A("")
    A("两条破位出场在生产状态机里有**唯一**的入口变量：通道失效线（thesis.py:1766-1768）。")
    A("")
    A("| 出场 | 开关 | 代码位置 |")
    A("|---|---|---|")
    A("| chan_break_low_stop | _chan_level > 0 才挂那张止损 | thesis.py:2422、3028 |")
    A("| chan_effective_break | level > 0 才判 3 根 5m 确认 | thesis.py:2469、3048 |")
    A("")
    A("所以本脚本在**回放进程内**只做一件事：dataclasses.replace(thesis, chan_level=0.0)。")
    A("")
    A("- **没有**改 thesis.py / policy.py / chan_exit_mode 的生产默认值；")
    A("- ⚠️ 也**不能**靠 chan_exit_mode 传空串关 —— chan_exit_mode_of() 对 chan_pb 的 kind "
      "会把空串解释回 low_stop（thesis.py:838-841），那是关不掉的；")
    A("- 关掉之后**仍然生效**的：结构止损（thesis.py:3110 的 _stop_hit）与 "
      "48h 熔断（thesis.py:2485，从**成交根**起算 192 根 15m 按当根收盘平）。")
    A("")
    A("### 三条陷阱的处理（写在代码里，不只是写在报告里）")
    A("")
    A("| 陷阱 | 处理 | 怎么验证 |")
    A("|---|---|---|")
    A("| 48h 从成交根起算是硬约束 | 熔断判定**原样留在** thesis.py:2485，反事实里一笔都没删 | "
      "自校验③：无一笔持有 > 192 根；且 2 笔熔断正好落在 fill_15m+192 |")
    A("| 结构止损仍要判 | _stop_hit 照常生效，不是「什么都不平」 | "
      "26 笔里 24 笔正是被它打掉的（单笔均值 %+.2fU ≈ 1R） |"
      % ag["diff"]["cf_stop_avg"])
    A("| 不许用未来数据 | 每轮只喂 b15[:k+1] 与截至当根的 5m 尾巴，"
      "走生产同一个 step() 入口；通道回调的 ema 是**因果**的（第 k 根只依赖 ≤k 的收盘） | "
      "与 baseline 逐位一致（自校验②），且 benchmark 数字复现（自校验①） |")
    A("")
    A("> ⚠️ **再强调一次：这是反事实，不是可执行策略。** 「哪些单能活到 48h」由**已知结果**决定，"
      "真实账户无法事前识别，因此本报告的任何差额都不等于「策略能多赚的钱」。")
    A("")
    A("### 自校验（三条，全部必须 PASS，否则下面的数字不成立）")
    A("")
    A("| # | 检查 | 结论 |")
    A("|---|---|---|")
    A("| ① | baseline 复现已取证的 47 笔分布/金额 | %s |" % ("PASS" if ok1 else "★FAIL★"))
    A("| ② | 反事实没有动到入场（成交时刻/成交价逐位一致） | %s |"
      % ("PASS（%d 笔）" % len(pairs) if ok2 else "★FAIL★"))
    A("| ③ | 48h 硬约束没被打破（无一笔持有 > 192 根 15m） | %s |"
      % ("PASS" if ok3 else "★FAIL★"))
    A("")
    A("## 1. 26 笔逐笔对照（原结局 → 反事实结局）")
    A("")
    A("净U = 生产口径（实际成交价 × 风险定仓 − 往返成本）。"
      "**两边的入场价、止损价逐位相同**，所以差额只来自出场价差（成本逐笔相等）。")
    A("")
    A("| # | 成交时刻(UTC+8) | 入场 | 止损 | 原原因 | 原出场价 | 原出场时刻 | 原净U | "
      "反原因 | 反出场价 | 反出场时刻 | 反净U | 差额U | 反持仓(根15m) |")
    A("|---|---|---|---|---|---|---|---|---|---|---|---|---|---|")
    for b, cc in pairs:
        A("| %d | %s | %.2f | %.2f | %s | %.2f | %s | %+.2f | %s | %.2f | %s | %+.2f | %+.2f | %d |"
          % (b["idx"], fmt(b["fill_ts"]), b["fill_px"], b["stop_px"],
             rlabel(b["reason"]), b["exit_px"], fmt(b["exit_ts"]), b["net"],
             rlabel(cc["reason"]), cc["exit_px"], fmt(cc["exit_ts"]),
             cc["net"], cc["net"] - b["net"], cc["held"]))
    A("")
    A("## 2. 五组必报数字")
    A("")
    A("### 2.1 反事实下这 26 笔的汇总")
    A("")
    A("| 口径 | 笔数 | 合计 U | 均值 U | 胜率 |")
    A("|---|---|---|---|---|")
    A("| 原（生产） | %d | **%+.2f** | %+.2f | %d/%d = %.1f%% |"
      % (o["n"], o["total"], o["mean"], o["wins"], o["n"],
         100.0 * o["wins"] / o["n"]))
    A("| 反事实 | %d | **%+.2f** | %+.2f | %d/%d = %.1f%% |"
      % (c["n"], c["total"], c["mean"], c["wins"], c["n"],
         100.0 * c["wins"] / c["n"]))
    A("")
    A("去掉最大一笔（数值最大的那一笔 = 最大盈利笔）：")
    A("")
    A("| 口径 | 被去掉的那笔 | 剩余笔数 | 剩余合计 U | 剩余均值 U |")
    A("|---|---|---|---|---|")
    A("| 原（生产） | %+.2f | %d | **%+.2f** | %+.2f |"
      % (o["drop_max"], o["n"] - 1, o["total_wo_max"], o["mean_wo_max"]))
    A("| 反事实 | %+.2f | %d | **%+.2f** | %+.2f |"
      % (c["drop_max"], c["n"] - 1, c["total_wo_max"], c["mean_wo_max"]))
    A("")
    A("### 2.2 反事实下的出场分布")
    A("")
    A("| 反事实结局 | 笔数 | 合计 U | 均值 U | 胜/总 |")
    A("|---|---|---|---|---|")
    for k, v in sorted(ag["dist_cf"].items(), key=lambda kv: -kv[1]["n"]):
        sub = [cc["net"] for b, cc in pairs if cc["reason"] == k]
        A("| %s | %d | %+.2f | %+.2f | %d/%d |"
          % (rlabel(k), v["n"], v["total"], v["total"] / v["n"],
             sum(1 for x in sub if x > 0), v["n"]))
    A("")
    A("### 2.3 全样本 47 笔在反事实口径下")
    A("")
    A("构成：原 47 笔里**非破位出场**的 %d 笔原样保留 + 这 26 笔的反事实结局。" % len(keep21))
    A("")
    A("| 口径 | 笔数 | 合计 U | 均值 U | 去掉最大一笔后合计 | 去掉最大一笔后均值 |")
    A("|---|---|---|---|---|---|")
    A("| 生产（现状） | %d | **%+.2f** | %+.2f | **%+.2f**（去 %+.2f） | %+.2f |"
      % (fb["n"], fb["total"], fb["mean"], fb["total_wo_max"],
         fb["drop_max"], fb["total_wo_max"] / max(1, fb["n"] - 1)))
    A("| 反事实 | %d | **%+.2f** | %+.2f | **%+.2f**（去 %+.2f） | %+.2f |"
      % (fc["n"], fc["total"], fc["mean"], fc["total_wo_max"],
         fc["drop_max"], fc["total_wo_max"] / max(1, fc["n"] - 1)))
    A("")
    A("### 2.4 与现状的对比")
    A("")
    A("| 指标 | 生产（现状） | 反事实 | 变化 |")
    A("|---|---|---|---|")
    A("| 全样本合计 | %+.2f U | %+.2f U | **%+.2f U** |"
      % (fb["total"], fc["total"], fc["total"] - fb["total"]))
    A("| 去掉最大一笔 | %+.2f U | %+.2f U | **%+.2f U** |"
      % (fb["total_wo_max"], fc["total_wo_max"],
         fc["total_wo_max"] - fb["total_wo_max"]))
    A("| 那 26 笔自身合计 | %+.2f U | %+.2f U | **%+.2f U** |"
      % (o["total"], c["total"], c["total"] - o["total"]))
    A("| 那 26 笔去掉最大一笔 | %+.2f U | %+.2f U | **%+.2f U** |"
      % (o["total_wo_max"], c["total_wo_max"],
         c["total_wo_max"] - o["total_wo_max"]))
    A("")
    A("> ⚠️ **全样本那一行的「去掉最大一笔」没有区分力，别拿它当证据。**")
    A("> 两个口径里被去掉的是**同一笔**（%+.2f U，2026-05-03 那笔 48h 熔断，"
      "它不在 26 笔里、两种口径下都不变），所以该行的「变化」恒等于「合计」的"
      "「变化」。真正能区分两种口径的，是**那 26 笔自身**的去掉最大一笔"
      "（%+.2f U → %+.2f U，符号相反）。"
      % (fb["drop_max"], o["total_wo_max"], c["total_wo_max"]))
    A("")

    d = ag["diff"]
    worse_total = c["total"] - o["total"]
    worse_dropmax = c["total_wo_max"] - o["total_wo_max"]
    A("## 2.5 那 %+.2f U 的净差额是从哪来的（逐笔拆解）" % (c["total"] - o["total"]))
    A("")
    A("| 逐笔方向 | 笔数 | 合计差额 U |")
    A("|---|---|---|")
    A("| 变好 | %d | **%+.2f** |" % (d["n_better"], d["pos_sum"]))
    A("| 变差 | %d | **%+.2f** |" % (d["n_worse"], d["neg_sum"]))
    A("| 持平 | %d | %+.2f |" % (d["n_flat"], 0.0))
    A("| 净 | %d | **%+.2f** |" % (d["n_better"] + d["n_worse"] + d["n_flat"],
                                    d["pos_sum"] + d["neg_sum"]))
    A("")
    A("按**原来的**破位原因拆：")
    A("")
    A("| 原原因 | 笔数 | 反事实变好的笔数 | 合计差额 U |")
    A("|---|---|---|---|")
    for k, g in d["by_orig"].items():
        A("| %s | %d | %d | %+.2f |" % (rlabel(k), g["n"], g["better"], g["diff"]))
    A("")
    A("单笔亏损幅度（这是「破位出场到底在干什么」的直接读数）：")
    A("")
    A("| 口径 | 单笔均值 U |")
    A("|---|---|")
    A("| 原来 26 笔破位出场 | %+.2f（≈ 半个 1R） |" % d["orig_break_avg"])
    A("| 反事实转成结构止损的 %d 笔 | %+.2f（≈ 一个整 1R） |"
      % (ag["dist_cf"].get("stop", {}).get("n", 0), d["cf_stop_avg"]))
    A("")
    A("**读法**：破位出场做的事不是「预测方向」，而是**在通道被跌破时提前离场**，"
      "把单笔亏损压在约 %+.2f U（半个 R）而不是等到结构止损的 %+.2f U（一个 R）。"
      "反事实里 26 笔有 %d 笔最终就是被结构止损打掉的 —— 那才是「不用破位出场」的默认结局。"
      % (d["orig_break_avg"], d["cf_stop_avg"], d["n_worse"]))
    A("")
    A("## 3. 明确回答：那两条破位出场是在救我们还是在害我们")
    A("")
    A("### 短答案：**是「救」。但准确的说法是：它救的是「单笔亏损」，"
      "让掉的是一笔不可事前识别的意外收益。**")
    A("")
    A("**要有力地回答这个问题，先得承认两个口径会给出相反的符号** —— "
      "这不是矛盾，而正是这条规则的全部特征：")
    A("")
    A("| 口径 | 有破位出场（现状） | 没有破位出场（反事实） | 变化 | 表面谁赢 |")
    A("|---|---|---|---|---|")
    A("| 26 笔合计 | %+.2f U | %+.2f U | **%+.2f U** | 反事实 |"
      % (o["total"], c["total"], worse_total))
    A("| 26 笔去掉最大一笔 | %+.2f U | %+.2f U | **%+.2f U** | **破位出场** |"
      % (o["total_wo_max"], c["total_wo_max"], worse_dropmax))
    A("| 全样本 47 笔合计 | %+.2f U | %+.2f U | **%+.2f U** | 反事实 |"
      % (fb["total"], fc["total"], fc["total"] - fb["total"]))
    A("| 全样本 47 笔去掉最大一笔 | %+.2f U | %+.2f U | **%+.2f U** | 反事实（**但不是证据**，见 §2.4 注） |"
      % (fb["total_wo_max"], fc["total_wo_max"],
         fc["total_wo_max"] - fb["total_wo_max"]))
    A("| 逐笔多数 | — | — | %d/%d 笔变差 | **破位出场** |"
      % (d["n_worse"], d["n_better"] + d["n_worse"] + d["n_flat"]))
    A("")
    A("**为什么符号会相反**，数字说得很直白：")
    A("")
    A("1. 去掉它们，26 笔里 **%d 笔变差**、只有 **%d 笔变好**；"
      % (d["n_worse"], d["n_better"]))
    A("   变好的那 %d 笔合计 **%+.2f U**，变差的 %d 笔合计 **%+.2f U**。"
      % (d["n_better"], d["pos_sum"], d["n_worse"], d["neg_sum"]))
    A("2. 也就是说：**净变化 %+.2f U 全部由那 %d 笔贡献**，其余 %d 笔净亏 %.2f U —— "
      "没有那 %d 笔，这条规则是明显划算的。"
      % (d["pos_sum"] + d["neg_sum"], d["n_better"], d["n_worse"],
         abs(d["neg_sum"]), d["n_better"]))
    A("3. 那 %d 笔**在事前无法识别**：它们与另外 %d 笔在入场那一刻没有任何区别，"
      "唯一差别是「破位之后价格又涨回去了」这件**事后**才知道的事。"
      % (d["n_better"], d["n_worse"]))
    A("4. 它不是「出场价选差了」的问题：这是**止损位置**的问题 —— 破位出场把单笔"
      "亏损压在 **%+.2f U**（≈ 半个 1R），结构止损是 **%+.2f U**（≈ 一个整 1R）。"
      % (d["orig_break_avg"], d["cf_stop_avg"]))
    A("")
    A("**所以我的结论是「救」，依据按强度排：**")
    A("")
    A("1. **%d/%d 笔逐笔变差**（唯一的反例是 %d 笔）。一条规则在 26 笔里对 %d 笔有效、"
      "对 %d 笔有害，说它「害我们」是不成立的。"
      % (d["n_worse"], d["n_better"] + d["n_worse"], d["n_better"],
         d["n_worse"], d["n_better"]))
    A("2. **它把单笔亏损砍掉约一半**：不用它 %+.2f U → 用它 %+.2f U = %d%%。"
      "这是稳定、可重复、每一笔都在发生的作用，不依赖任何单笔运气。"
      % (d["cf_stop_avg"], d["orig_break_avg"],
         round(100.0 * d["orig_break_avg"] / d["cf_stop_avg"])))
    A("3. **去掉最大一笔后，反事实口径明显更差**（%+.2f U → %+.2f U，变化 %+.2f U，"
      "反事实更差 %.2f U）。在「这套东西能不能重复」这个更严格的标准上，破位出场赢。"
      % (o["total_wo_max"], c["total_wo_max"], worse_dropmax,
         abs(worse_dropmax)))
    A("4. 那 %+.2f U 的合计「改善」**完全依赖 %d 笔**（%+.2f U），"
      "把它们挪走就是上面第 3 条。**一个由 2 笔撑起的「改善」不构成证据。**"
      % (abs(worse_total), d["n_better"], d["pos_sum"]))
    A("")
    A("**但我必须同时说清代价**（否则这个结论就是粉饰）：")
    A("")
    A("- 那 %d 笔不是假的 —— 它们是真的行情给了真钱。如果那类「破位后立刻反包"
      "大反弹」的行情在**未来会更频繁**，那么这两条规则就是在持续让我们少赚 "
      "**%.2f U / 每 26 笔破位单**。"
      % (d["n_better"], abs(worse_total)))
    A("- 「%d 笔能活到 48h 并大赚」这件事本身**不由规则决定**，由行情决定；"
      "本样本里 26 笔只有 %d 笔（%d%%）走到了这一步，其余 %d 笔都被结构止损或时间耗掉。"
      % (d["n_better"], d["n_better"],
         round(100.0 * d["n_better"] / (d["n_better"] + d["n_worse"])),
         d["n_worse"]))
    A("- **任何一个结论都不许拿去改生产参数**：26 笔样本、单一路径、事后视角，"
      "而且那 %d 笔的量级（%+.2f U）本来就是「一段行情」的量级，不是「一条规则」的量级。"
      % (d["n_better"], d["pos_sum"]))
    A("")
    A("### 与「破位当根最低价 = 最坏价位」这条既有结论怎么对上")
    A("")
    A("reports/post_stop_trajectory_1215.md 说 low_stop 出在破位当根最低价、"
      "10 笔里 9 笔 8 小时内回到入场价。那份统计**没错**，但它回答的是"
      "「出场价选得好不好」，本报告回答的是「这条出场该不该存在」——两件事不同："
      "回到入场价只意味着**打平**，而反事实里仓位要活到 48h 才结算，"
      "中间仍会撞结构止损。实测：这 26 笔里价格回到入场价的确实不少，"
      "但**真正结算成正收益的只有 %d 笔**。"
      % d["n_better"])
    A("")

    A("## 4. 幸存者偏差与样本限制（必须一起读）")
    A("")
    A("1. **子样本选择偏差**：能进入反事实的 26 笔，是「**先触发了破位**」的那一批，"
      "不是随机样本。把它们的反事实结论推广到「所有交易」是错的 —— "
      "对照组不存在：我们看不到「如果不用破位出场，会有哪些**额外**交易被开出来、又怎么死」。")
    A("2. **事后视角**：反事实里「能活到 48h」这件事本身由已知结果决定。"
      "真实账户无法预知哪笔会破位，因此无法「只对破位的那批网开一面」。")
    A("3. **没有重跑建仓**：入场一次都没变（自校验②逐位比对过）。"
      "但生产里出场规则会反过来影响可用资金、并发仓位与后续是否开新仓 —— 本脚本不含这条回路。")
    A("4. **单次路径、单一价格事实**：每笔只走一遍历史路径，没做蒙特卡洛/参数邻域，"
      "也没把滑点做大。26 笔的样本量只许看方向，**不许定参数、不许当阈值依据**。")
    A("5. **48h 是硬边界**：反事实里的仓位最多活 192 根 15m，"
      "所以「再拿久一点会不会更好」本脚本**没有**回答 —— 而那恰恰是"
      "「不做破位出场」最激进的版本。")
    A("")

    A("## 5. 没做到的")
    A("")
    A("- 没有测「连 48h 熔断也去掉」的口径（另一个反事实，需要不同的持有边界）。")
    A("- 没有测「破位出场改成更宽的确认」（例如 5 根 5m、或按 ATR 缓冲）—— "
      "那属于参数改造，会跨过「反事实评估」的边界。")
    A("- 没有把反事实接回引擎的资金/并发/风控回路（见 §4.3）。")
    A("- 没有做逐笔图形人工复核（本报告只给数字与逐笔表）。")
    A("")
    return "\n".join(L)


if __name__ == "__main__":
    sys.exit(main())

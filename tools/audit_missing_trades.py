# -*- coding: utf-8 -*-
"""漏账审计与补记（支持「一笔平仓成交 ↔ 多行账」的拆分匹配）。

## 为什么不能用 FIFO 重建回合（这版之前的做法）

账户里人工单与系统单交错，还会反手（SELL 0.03 平掉 long 0.08 后
剩余 0.05 直接变 short）。FIFO 拼出来的"回合"与账本的回合划分
本来就不是一回事，会造出大量假缺失 —— 实测报 20 个缺失、合计 +121U，
纯属虚构。

## 正确判据

每一笔**平仓成交**（realizedPnl != 0）都应在 trades 里有账：
一笔成交可以对应**一行**，也可以对应**多行**（账本按 lot 拆记，
0.021 的平仓可以由 0.011 + 0.010 两行共同代表）。

匹配规则：
  · 账本行的 exit_ts 落在 [成交时刻 - 2 分钟, 成交时刻 + 35 分钟]
    （对账每 5 分钟一拍，占位记账会晚于真实成交时刻）
  · 该时间窗内账本行的 qty 之和能覆盖成交 qty（容差 2e-3）
  · 覆盖不了 → 判定漏账

用法：
  python tools/audit_missing_trades.py            # 只审计
  python tools/audit_missing_trades.py --apply    # 审计并补记
"""
from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import os
import sqlite3
import sys
import time
import urllib.parse
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

DEFAULT_DB = "data/market_trade.db"
ENV_FILE = "/etc/ai-trader/env"

#: 账本 exit_ts 相对真实成交时刻的容许窗口（毫秒）
EXIT_BEFORE_MS = 2 * 60 * 1000
EXIT_AFTER_MS = 35 * 60 * 1000
QTY_EPS = 2e-3

COLUMNS = ("symbol,side,qty,entry_ts,entry_price,exit_ts,exit_price,"
           "stop_price,target_price,pnl_gross,fee,pnl_net,mfe,mae,"
           "open_reason,close_reason,decision_id,max_hold_bars,paper,"
           "strategy,origin")


def _load_env(path=ENV_FILE):
    env = {}
    try:
        for line in open(path):
            line = line.strip()
            if "=" in line and not line.startswith("#"):
                k, v = line.split("=", 1)
                env[k.strip()] = v.strip().strip('"').strip("'")
    except OSError:
        pass
    return env


def fetch_fills(days=7):
    """拉成交流水。

    ★ 币安 `/fapi/v1/userTrades` 对 `startTime~endTime` 的**跨度**有上限
      （7 天），超了直接 400 Bad Request，不是截断而是报错。
      所以这里按 7 天分段拉，别指望一次拿 14 天。
    """
    env = _load_env()
    key, sec = env.get("AI_API_KEY"), env.get("AI_API_SECRET")
    if not key or not sec:
        raise SystemExit("拿不到 API 凭据（%s）" % ENV_FILE)
    end = int(time.time() * 1000)
    floor = end - int(days) * 86400 * 1000
    out, seen = [], set()
    while True:
        start = max(floor, end - 7 * 86400 * 1000)
        params = {"symbol": "BTCUSDT", "startTime": start, "endTime": end,
                  "limit": 1000, "timestamp": int(time.time() * 1000),
                  "recvWindow": 5000}
        qs = urllib.parse.urlencode(params)
        sig = hmac.new(sec.encode(), qs.encode(), hashlib.sha256).hexdigest()
        url = ("https://fapi.binance.com/fapi/v1/userTrades?"
               + qs + "&signature=" + sig)
        req = urllib.request.Request(url, headers={"X-MBX-APIKEY": key})
        rows = json.loads(urllib.request.urlopen(req, timeout=30).read())
        for r in rows:
            if r.get("id") not in seen:
                seen.add(r.get("id"))
                out.append(r)
        if start <= floor:
            break
        end = start - 1
    out.sort(key=lambda r: (int(r.get("time") or 0), int(r.get("id") or 0)))
    return out


def cst(ms):
    return time.strftime("%m-%d %H:%M:%S",
                         time.gmtime((ms or 0) / 1000 + 8 * 3600))


def audit(con, fills):
    """返回 (matched, missing)。missing 里每项是 {fill, entry_fills}。"""
    trades = list(con.execute(
        "SELECT id,side,qty,entry_ts,entry_price,exit_ts,exit_price,pnl_net "
        "FROM trades WHERE exit_ts IS NOT NULL"))
    closes = [f for f in fills if abs(float(f["realizedPnl"])) > 1e-9]
    matched, missing = 0, []
    used_ids = set()
    for f in closes:
        ts = int(f["time"])
        q = abs(float(f["qty"]))
        acc, hit_ids = 0.0, []
        for t in trades:
            if t["id"] in used_ids:
                continue
            ets = int(t["exit_ts"] or 0)
            if not (ts - EXIT_BEFORE_MS <= ets <= ts + EXIT_AFTER_MS):
                continue
            acc += abs(float(t["qty"] or 0))
            hit_ids.append(t["id"])
            if acc + QTY_EPS >= q:
                break
        if acc + QTY_EPS >= q:
            matched += 1
            used_ids.update(hit_ids)
        else:
            missing.append({"fill": f, "qty": q})
    return matched, missing, len(closes)


ENTRY_WIN_MS = 5 * 60 * 1000      # 占位行 entry_ts 与真实开仓成交的最大偏差
PLACEHOLDER_MARKS = ("价未知", "交易所已无此仓", "按入场价占位")


def find_placeholder(con, p, now_ms):
    """找一条**已记账但价未知**的占位行 —— 它应当被就地改写，不是再插一行。

    ★ HALT3-A（2026-12-04）：为什么必须按**开仓侧**匹配，而不是平仓侧。

      `audit()` 是按 `exit_ts` 找账的，可占位行的 exit_ts 是
      「对账发现仓没了」的那一刻，不是真实成交时刻。实测 trades id=26：
      exit_ts 比真实平仓晚 **2.9 小时**，远超 35 分钟窗口 → 被判成漏账 →
      于是同一笔仓又多插了 id=44。一条记真价（-11.8887），一条 0 盈亏
      幽灵行，笔数和胜率都被污染。

      所以这里改用三要素：side 相同、qty 相同、entry_ts 落在
      `op["ts"]`（真实开仓成交时刻）前后 ENTRY_WIN_MS 内。

    ★★ 窗口为什么是 **5 分钟**而不是 1 小时（2026-12-04 实测误判）：
      一开始取了 60 分钟，结果在生产 dry-run 里把 trades #65 错认成了
      另一笔的占位行。真相（按交易所成交流水重建）：

        22:41:24 BUY 0.04 @59689   ← 待补记那笔的真实开仓
        23:07:21 BUY 0.015 @59715  ← #65 的真实开仓（另一笔！）
        23:00:44 SELL 0.015 @59933.90 ← 待补记那笔的平仓

      同向、同量 0.015、开仓时刻差 29 分钟 → 60 分钟窗口放它过去了。
      而**正确**那笔（#26 vs 真实开仓）只差 **57 秒**。
      所以收紧到 5 分钟：真占位行的 entry_ts 是「接管那一刻」，
      接管只可能比成交晚几秒到几分钟，不会是半小时。

    ★ 再加一道「它确实是占位行」的判据：`exit_price == entry_price`
      且 close_reason 带占位标记（或 exit_ts 明显偏离真实成交时刻）。
      没有这道，一笔**正常的**同量同向交易会被误改写 —— 那比多插一行危险。

    返回 (id, exit_price, exit_ts) 或 None。
    """
    try:
        rows = con.execute(
            "SELECT id, side, qty, entry_ts, entry_price, exit_ts, exit_price,"
            " close_reason FROM trades"
            " WHERE side=? AND abs(qty-?)<=? AND exit_price IS NOT NULL",
            (p["side"], p["qty"], QTY_EPS)).fetchall()
    except sqlite3.Error:
        return None
    best, best_gap = None, None
    for r in rows:
        ets = int(r["entry_ts"] or 0)
        if abs(ets - int(p["entry_ts"])) > ENTRY_WIN_MS:
            continue
        _xp = float(r["exit_price"] or 0.0)
        _ep = float(r["entry_price"] or 0.0)
        _reason = str(r["close_reason"] or "")
        _looks_ph = (abs(_xp - _ep) < 1e-9
                     and any(k in _reason for k in PLACEHOLDER_MARKS))
        # exit_ts 也明显偏离真实成交时刻 → 同样是「没记到真实平仓」
        _late = abs(int(r["exit_ts"] or 0) - int(p["exit_ts"])) > EXIT_AFTER_MS
        if not (_looks_ph or _late):
            continue
        gap = abs(ets - int(p["entry_ts"]))
        if best_gap is None or gap < best_gap:
            best, best_gap = (r["id"], _xp, r["exit_ts"]), gap
    return best


def opening_fills(fills, close_ts, qty):
    """从平仓时刻往前找覆盖 qty 的开仓成交（realizedPnl==0）。"""
    d = -1.0 if True else 1.0        # 方向由调用方按 side 决定
    out, acc, notional, fee = [], 0.0, 0.0, 0.0
    for f in sorted(fills, key=lambda r: int(r["time"]), reverse=True):
        ts = int(f["time"])
        if ts > close_ts:
            continue
        if abs(float(f["realizedPnl"])) > 1e-9:
            continue                      # 平仓成交，不是开仓
        q = abs(float(f["qty"]))
        take = min(q, qty - acc)
        if take <= 0:
            break
        acc += take
        notional += float(f["price"]) * take
        fee += abs(float(f["commission"])) * (take / q)
        out.append(f)
        if acc + 1e-9 >= qty:
            break
    if acc + 1e-9 < qty or not out:
        return None
    return {"entry": notional / acc, "ts": min(int(x["time"]) for x in out),
            "fee": fee, "n": len(out),
            "side": "long" if str(out[0]["side"]).upper() == "BUY" else "short"}


def apply_plan(con, plan, now_ms):
    """把待补记清单写进库：**占位行就地改写，真漏账才 INSERT**。

    抽成独立函数是为了能被测试直接调用 —— 原来这段逻辑埋在 `main()`
    里，测试只能测 `find_placeholder()` 本身，于是「把它删掉」这种
    变异**存活**（反证时抓到）。

    返回 (改写数, 新增数)。
    """
    n_upd, n_ins = 0, 0
    for p in plan:
        # ★ HALT3-A（2026-12-04 生产重复）：**先找占位行，别再插一行**。
        #
        #   实测 trades id=26 / id=44 是同一笔仓：
        #     #26  「实盘对账：交易所已无此仓」 qty=0.032 exit=entry pnl=0
        #          exit_ts=1795244404727（= 对账那一刻，比真实平仓晚 2.9 小时）
        #     #44  「实盘补记：账本漏记」      qty=0.032 exit=55790.6
        #          pnl=-11.8887 exit_ts=1795233967241（真实平仓时刻）
        #
        #   为什么上面那段窗口匹配抓不住它：本脚本是按 **exit_ts** 找账的，
        #   而占位行的 exit_ts 是「对账发现仓没了」的时刻，不是成交时刻 ——
        #   差了 2.9 小时，远超 35 分钟窗口，于是被判成「漏账」，又插一行。
        #   两条一起存在 → 这笔亏损既算了一次真价（-11.89），
        #   又留下一条 0 盈亏的幽灵行污染笔数与胜率。
        #
        #   正确做法：占位行本来就是「同一笔仓、只是价未知」，
        #   补记应当**就地改写它**（exit_* / pnl_* / close_reason），
        #   而不是新增。判据用开仓侧三要素（side + qty + entry_ts 窗口），
        #   因为平仓时刻不可信正是问题的来源。
        _ph = find_placeholder(con, p, now_ms)
        if _ph is not None:
            con.execute(
                "UPDATE trades SET exit_ts=?, exit_price=?, stop_price=0,"
                " target_price=0, pnl_gross=?, fee=?, pnl_net=?, close_reason=?"
                " WHERE id=?",
                (p["exit_ts"], p["exit"], p["gross"],
                 p["open_fee"] + p["close_fee"], p["net"],
                 "实盘对账：按交易所成交流水补记（%d 笔开仓，原按入场价占位）"
                 % p["n_open"], _ph[0]))
            n_upd += 1
            print("  ↻ #%d 占位行就地补真价（原 exit_ts 偏 %+.1f 分钟）"
                  % (_ph[0], (int(_ph[2] or 0) - p["exit_ts"]) / 60000.0))
            continue
        con.execute(
            "INSERT INTO trades(" + COLUMNS + ") VALUES("
            + ",".join("?" * 21) + ")",
            ("BTCUSDT", p["side"], p["qty"], p["entry_ts"], p["entry"],
             p["exit_ts"], p["exit"], 0.0, 0.0, p["gross"],
             p["open_fee"] + p["close_fee"], p["net"], 0.0, 0.0,
             "实盘补记：账本漏记，按交易所成交流水补（%d 笔开仓）"
             % p["n_open"],
             "实盘补记：账本漏记，按交易所成交流水补", "", 0, 0,
             "pending", "unknown"))
        n_ins += 1
    con.commit()
    return n_upd, n_ins


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default=DEFAULT_DB)
    ap.add_argument("--days", type=int, default=7)
    ap.add_argument("--apply", action="store_true", help="真写库（默认只审计）")
    args = ap.parse_args()

    con = sqlite3.connect(args.db)
    con.row_factory = sqlite3.Row
    fills = fetch_fills(args.days)

    matched, missing, n_closes = audit(con, fills)
    print("=" * 78)
    print("平仓成交 %d 笔 → 账本对上 %d 笔，漏 %d 笔"
          % (n_closes, matched, len(missing)))
    print("=" * 78)

    plan = []
    for m in missing:
        f = m["fill"]
        close_ts = int(f["time"])
        op = opening_fills(fills, close_ts, m["qty"])
        if op is None:
            print("  ? %s %-4s %.4f 找不到完整开仓成交，跳过"
                  % (cst(close_ts), f["side"], m["qty"]))
            continue
        exit_px = float(f["price"])
        gross = (exit_px - op["entry"]) * m["qty"]
        if op["side"] == "short":
            gross = -gross
        close_fee = abs(float(f["commission"]))
        net = gross - op["fee"] - close_fee
        plan.append({"side": op["side"], "qty": m["qty"],
                     "entry": op["entry"], "entry_ts": op["ts"],
                     "exit": exit_px, "exit_ts": close_ts,
                     "open_fee": op["fee"], "close_fee": close_fee,
                     "gross": gross, "net": net,
                     "n_open": op["n"],
                     "realized": float(f["realizedPnl"])})
        print("  ✗ %s %-5s %.4f %.2f → %.2f  毛%+.4f 开费%.4f 平费%.4f "
              "净%+.4f  [%d 笔开仓] 交易所realizedPnl=%+.4f%s"
              % (cst(op["ts"]), op["side"], m["qty"], op["entry"], exit_px,
                 gross, op["fee"], close_fee, net, op["n"],
                 float(f["realizedPnl"]),
                 "" if abs(gross - float(f["realizedPnl"])) < 0.05
                 else "  ⚠ 毛盈亏与交易所不符"))

    print()
    print("待补记 %d 笔，净合计 %+.4f U"
          % (len(plan), sum(p["net"] for p in plan)))

    if not args.apply or not plan:
        if plan:
            print("\n[dry-run] 未写库。加 --apply 执行。")
        return 0

    n_upd, n_ins = apply_plan(con, plan, int(time.time() * 1000))
    print("\n已补记 %d 笔：就地改写占位行 %d 笔、新增 %d 笔。"
          % (len(plan), n_upd, n_ins))
    for r in con.execute(
            "SELECT id,side,qty,entry_price,exit_price,pnl_net FROM trades "
            "ORDER BY id DESC LIMIT %d" % len(plan)):
        print("  #%d %s %.4f %.2f→%.2f 净%+.4f"
              % (r[0], r[1], r[2], r[3], r[4], r[5]))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

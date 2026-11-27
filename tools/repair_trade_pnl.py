# -*- coding: utf-8 -*-
"""修复历史 trades 的「零盈亏占位」记录（ERM-A1 的补账工具）。

背景
----
2026-11-27 之前，对账发现「交易所已无此仓、但查不到我方平仓单」时，
`engine._settle_close` 会把平仓价写成**入场价**，于是：

    #41  空 0.035 @ 61848  →  账本净盈亏 0.0000
    真实（交易所 fills）  →  62206.80 平仓，净亏 -12.558 USDT = -1.02R

这条路径最近 8 单里有 6 单是这么记的，账本对盈亏完全失明。
新代码（`_close_from_user_trades`）已经能在**未来**还原真实成交价，
这个工具负责把**历史**那批记录补回来。

判据（必须同时满足才动手）
------------------------
  · `exit_ts IS NOT NULL`（已平仓）
  · `ABS(exit_price - entry_price) < 1e-9`（平仓价 = 入场价，即占位）
  · `ABS(COALESCE(pnl_net, 0)) < 1e-9`（净盈亏 0）
  · `close_reason` 里带「按入场价占位」或「价未知」

用法
----
    python tools/repair_trade_pnl.py --dry-run          # 只看差异，默认
    python tools/repair_trade_pnl.py --apply            # 真写库（自动备份）
    python tools/repair_trade_pnl.py --apply --ids 41   # 只修指定几单
"""
from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import os
import shutil
import sqlite3
import sys
import time
import urllib.parse
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

DEFAULT_DB = os.path.join(ROOT, "data", "market_trade.db")
ENV_FILE = "/etc/ai-trader/env"
BASE = "https://fapi.binance.com"


# --------------------------------------------------------------------------
# 交易所只读接口
# --------------------------------------------------------------------------
def _env(key: str, default: str = "") -> str:
    if os.path.exists(ENV_FILE):
        try:
            for line in open(ENV_FILE, encoding="utf-8"):
                line = line.strip()
                if line.startswith(key + "="):
                    return line.split("=", 1)[1].strip().strip('"').strip("'")
        except Exception:                                     # noqa: BLE001
            pass
    return os.environ.get(key, default)


def _signed(path: str, params: dict) -> list:
    key, sec = _env("AI_API_KEY"), _env("AI_API_SECRET")
    if not key or not sec:
        raise SystemExit("缺少 AI_API_KEY / AI_API_SECRET（在 %s 或环境变量里）"
                         % ENV_FILE)
    params["timestamp"] = int(time.time() * 1000)
    params["recvWindow"] = 5000
    qs = urllib.parse.urlencode(params)
    sig = hmac.new(sec.encode(), qs.encode(), hashlib.sha256).hexdigest()
    req = urllib.request.Request(
        BASE + path + "?" + qs + "&signature=" + sig,
        headers={"X-MBX-APIKEY": key, "User-Agent": "ai-trader/1.0"})
    with urllib.request.urlopen(req, timeout=25) as r:
        return json.loads(r.read())


def fetch_user_trades(symbol: str, start_ms: int, end_ms: int) -> list:
    """逐页拉真实成交。币安单次时间跨度上限 7 天。"""
    out: list = []
    seen: set = set()
    cur = int(start_ms)
    while cur < end_ms:
        stop = min(cur + 7 * 86400 * 1000 - 1, int(end_ms))
        rows = _signed("/fapi/v1/userTrades",
                       {"symbol": symbol, "startTime": cur, "endTime": stop,
                        "limit": 1000}) or []
        for r in rows:
            rid = r.get("id")
            if rid in seen:
                continue
            seen.add(rid)
            out.append(r)
        cur = stop + 1
    out.sort(key=lambda r: (int(r.get("time") or 0), int(r.get("id") or 0)))
    return out


def match_close(fills: list, side: str, qty: float, entry_ts: int):
    """按「方向相反 + 时间在入场之后 + 累计覆盖数量」匹配平仓成交。

    与 `engine._close_from_user_trades` 同一套判据 —— 工具和产品代码
    口径必须一致，否则补完的账和以后新记的账对不上。

    ★ B1（2026-11-27 审查）：**必须排除开仓成交**。
      只按「方向相反」筛是不够的：开仓成交的方向同样可能与持仓相反。
      实测流水里就有反例 —— 11-26 22:16 和 22:26 的两笔 BUY 是**开多仓**
      （realizedPnl=0），22:30 的 SELL 才是平仓。
      判别器：开仓成交的 realizedPnl 恒为 0，平仓成交非 0。
    """
    want = "BUY" if side == "short" else "SELL"
    covered = 0.0
    notional = 0.0
    fee = 0.0
    used = 0
    last_ts = 0
    for f in fills:
        _ts = int(f.get("time") or 0)
        if _ts < entry_ts:
            continue
        if str(f.get("side") or "").upper() != want:
            continue
        if abs(float(f.get("realizedPnl") or 0.0)) < 1e-12:
            continue                      # ★ B1：开仓成交，跳过
        q = abs(float(f.get("qty") or 0.0))
        px = float(f.get("price") or 0.0)
        if q <= 0 or px <= 0:
            continue
        take = min(q, qty - covered)
        if take <= 0:
            break
        covered += take
        notional += px * take
        fee += abs(float(f.get("commission") or 0.0)) * (take / q)
        used += 1
        last_ts = max(last_ts, _ts)
        if covered >= qty - 1e-9:
            break
    if covered <= 0 or notional <= 0:
        return None
    if covered + 1e-9 < qty:
        return None
    return notional / covered, fee, used, last_ts


def match_open_fee(fills: list, side: str, qty: float, entry_ts: int) -> float:
    """还原这笔仓的**开仓手续费**（B4）。

    为什么需要：接管仓的 `trades.fee` 是**故意记 0** 的
    （`engine.py` 里那段注释："开仓手续费我们客观上不知道，
    记 0 是诚实的下界"）。但那只对**当时**成立 —— 离线补账时
    整段流水都在手上，能直接数出来。

    不补的代价：净盈亏系统性偏乐观。实测
      #41 少算 0.43294U（净 -13.6466，真实 -14.0796）
      #40 少算 0.36726U
    方向永远是"让亏损看起来更小"，正好是最不能错的那个方向。

    判据：开仓成交 = 与持仓同向、时间 <= 平仓、realizedPnl 为 0。
    按时间顺序吃到覆盖 qty 为止（和 match_close 对称）。
    """
    want = "SELL" if side == "short" else "BUY"
    covered = 0.0
    fee = 0.0
    for f in fills:
        _ts = int(f.get("time") or 0)
        if _ts > entry_ts + 120_000:      # 开仓成交必然在入场前后（容差 2 分钟）
            break
        if str(f.get("side") or "").upper() != want:
            continue
        if abs(float(f.get("realizedPnl") or 0.0)) > 1e-12:
            continue                      # 这是平仓成交，不是开仓
        q = abs(float(f.get("qty") or 0.0))
        if q <= 0:
            continue
        take = min(q, qty - covered)
        if take <= 0:
            break
        covered += take
        fee += abs(float(f.get("commission") or 0.0)) * (take / q)
        if covered >= qty - 1e-9:
            break
    return fee if covered + 1e-9 >= qty else 0.0


UNPRICED_SQL = (
    "SELECT id, symbol, side, qty, entry_ts, entry_price, exit_ts, exit_price,"
    " stop_price, fee, pnl_net, close_reason FROM trades"
    " WHERE exit_ts IS NOT NULL AND ABS(exit_price - entry_price) < 1e-9"
    "   AND ABS(COALESCE(pnl_net, 0)) < 1e-9"
    "   AND (COALESCE(close_reason,'') LIKE '%按入场价占位%'"
    "        OR COALESCE(close_reason,'') LIKE '%价未知%')"
)


def resolve_real_stop(con, qty: float, entry_ts: int, exit_ts: int) -> float:
    """从 `working_orders` 里找出这笔仓**当时真正生效**的止损价。

    为什么必须修这一列：11-27 那单库里记的是系统自己挂的 62848.81，
    而实际触发的是用户手动改到的 62200。1R 因此从 352 点被算成
    1000.8 点 —— 差 2.8 倍，MFE 从 1.08R 缩成 0.38R，
    「这笔出场是不是太早」这个结论整个反过来。

    判据：数量匹配 + 创建时间落在 [入场, 出场] 内 + 取**最晚**创建的那张
    （用户改止损 = 撤旧挂新，最新那张才是生效的）。
    实测 #41：62300(13:34) → 62200(14:25) 取 62200，与 16:19:44 的
    成交价 62206.80 吻合（滑点 6.8 点）。
    """
    rows = con.execute(
        "SELECT stop_price FROM working_orders"
        " WHERE otype LIKE '%STOP%' AND ABS(qty - ?) < 1e-6"
        "   AND stop_price > 0 AND created_ts >= ? AND created_ts <= ?"
        " ORDER BY created_ts DESC LIMIT 1",
        (abs(float(qty)), int(entry_ts), int(exit_ts))).fetchall()
    return float(rows[0][0]) if rows else 0.0


def main() -> int:
    ap = argparse.ArgumentParser(description="修复零盈亏占位的历史交易")
    ap.add_argument("--db", default=DEFAULT_DB)
    ap.add_argument("--symbol", default="BTCUSDT")
    ap.add_argument("--ids", default="", help="只修这些 id（逗号分隔）")
    ap.add_argument("--apply", action="store_true", help="真写库（默认 dry-run）")
    ap.add_argument("--recheck", action="store_true",
                    help="连已补过的记录一起重算（口径变更后用）")
    ap.add_argument("--no-backup", action="store_true")
    args = ap.parse_args()

    if not os.path.exists(args.db):
        raise SystemExit("库不存在：%s" % args.db)

    con = sqlite3.connect(args.db)
    con.row_factory = sqlite3.Row
    sql = UNPRICED_SQL
    if args.recheck:
        # ★ 口径变了就得能重算已补过的行。
        #   实测：B4 加上"开仓手续费还原"之后，#40/#41 不再符合占位判据，
        #   于是工具直接跳过 —— 而它们恰恰需要按新口径改一次。
        sql = ("SELECT id, symbol, side, qty, entry_ts, entry_price, exit_ts,"
               " exit_price, stop_price, fee, pnl_net, close_reason FROM trades"
               " WHERE exit_ts IS NOT NULL AND entry_ts IS NOT NULL"
               "   AND entry_price > 0 AND stop_price > 0")
    rows = list(con.execute(sql))

    only = {int(x) for x in args.ids.split(",") if x.strip()} if args.ids else None
    if only is not None:
        rows = [r for r in rows if int(r["id"]) in only]

    print("=== 待修记录：%d 笔 ===" % len(rows))
    if not rows:
        print("没有需要补账的记录。")
        return 0

    lo = min(int(r["entry_ts"]) for r in rows) - 3600_000
    hi = max(int(r["exit_ts"]) for r in rows) + 3600_000
    print("拉取交易所成交流水 %s ~ %s ..."
          % (time.strftime("%m-%d %H:%M", time.gmtime(lo / 1000 + 8 * 3600)),
             time.strftime("%m-%d %H:%M", time.gmtime(hi / 1000 + 8 * 3600))))
    fills = fetch_user_trades(args.symbol, lo, hi)
    print("  拿到 %d 笔成交\n" % len(fills))

    fixed = 0
    missed = 0
    for r in rows:
        tid = int(r["id"])
        side = str(r["side"] or "").lower()
        qty = abs(float(r["qty"] or 0.0))
        entry = float(r["entry_price"] or 0.0)
        got = match_close(fills, side, qty, int(r["entry_ts"]))
        if got is None:
            missed += 1
            print("  #%-4d %-5s %.4f  查不到匹配成交 → 跳过（保持占位）"
                  % (tid, side, qty))
            continue
        xp, xfee, used, x_ts = got
        d = -1.0 if side == "short" else 1.0
        gross = (xp - entry) * qty * d
        # ★ B4：开仓手续费从流水还原（接管仓的 trades.fee 故意记 0）
        open_fee = match_open_fee(fills, side, qty, int(r["entry_ts"]))
        if open_fee <= 0:
            open_fee = abs(float(r["fee"] or 0.0))     # 退回流里记的值
        net = gross - open_fee - xfee
        # ★ 止损价也用交易所真实值重算，否则 R 还是错的
        stop = resolve_real_stop(con, qty, int(r["entry_ts"]),
                                 int(r["exit_ts"])) or float(r["stop_price"] or 0.0)
        r_mult = ((xp - entry) * d) / abs(entry - stop) if stop else 0.0
        print("  #%-4d %-5s %.4f  %.2f → %.2f  (%d 笔成交)\n"
              "        毛 %+.4f / 开仓费 %.4f / 平仓费 %.4f / 净 %+.4f U"
              "  = %+.2fR   [止损 %.2f%s]"
              % (tid, side, qty, entry, xp, used, gross, open_fee, xfee,
                 net, r_mult, stop,
                 "" if abs(stop - float(r["stop_price"] or 0.0)) < 1e-6
                 else " ← 原记 %.2f" % float(r["stop_price"] or 0.0)))
        if args.apply:
            con.execute(
                "UPDATE trades SET exit_price=?, fee=?, pnl_gross=?, pnl_net=?,"
                " stop_price=?, exit_ts=?, close_reason=? WHERE id=?",
                (round(xp, 8), round(open_fee + xfee, 8), round(gross, 8),
                 round(net, 8), round(stop, 8) if stop else r["stop_price"],
                 # ★ B3：出场时间用**真实成交时间**，不是对账时刻。
                 int(x_ts) if x_ts else r["exit_ts"],
                 "实盘对账：按交易所成交流水补记（%d 笔，原按入场价占位）"
                 % used, tid))
            fixed += 1

    if not args.apply:
        print("\n[dry-run] 未写库。加 --apply 执行。")
        con.close()
        return 0

    if not args.no_backup:
        bak = args.db + ".bak_%s" % time.strftime("%Y%m%d_%H%M%S")
        dst = sqlite3.connect(bak)
        # ★ 必须分页备份（pages + sleep）。
        #   默认 `con.backup(dst)` 会一次性拷完 91MB，期间对源库持续持锁；
        #   而生产库正被引擎高频写入，实测**永久卡住**（2026-11-27 第一次
        #   跑 --apply 就是这样，留下一个 0 字节的 .bak 文件，脚本超时）。
        #   分页让每次只持锁 256 页，中间 sleep 让出，才能拷完。
        n = [0]

        def _progress(status, remaining, total):
            n[0] = total - remaining
            if total and n[0] == total:
                print("  备份进度 %d/%d 页" % (n[0], total))

        con.backup(dst, pages=256, sleep=0.05, progress=_progress)
        dst.close()
        sz = os.path.getsize(bak)
        if sz <= 0:
            raise SystemExit("备份文件为空（%s），中止，未改库" % bak)
        print("\n备份：%s（%.1f MB）" % (bak, sz / 1024.0 / 1024.0))

    con.commit()
    print("\n已修 %d 笔，跳过 %d 笔。" % (fixed, missed))

    print("\n=== 复核（修复后）===")
    for r in con.execute(
            "SELECT id, side, entry_price, exit_price, pnl_net,"
            " mfe, mae, close_reason FROM trades WHERE id IN (%s)"
            % ",".join(str(int(x["id"])) for x in rows[:10])):
        print("  #%-4d %-5s %.2f → %.2f  净 %+.4f  MFE=%s MAE=%s"
              % (r[0], r[1], r[2], r[3], r[4], r[5], r[6]))
    con.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

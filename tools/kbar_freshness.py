# -*- coding: utf-8 -*-
"""K 线演化新鲜度闸。

## 为什么需要这个

2026-11-10 → 11-16，`kbar.db` **静默停摆 6.5 天**：
`tools/ingest_kbar.py` 有一个变量遮蔽 bug，任何调用都 `UnboundLocalError` 必崩。
但没有任何告警 —— 页面照常渲染，只是画的是旧数据。

**沉默的失效比报错危险得多。** 告警的报错会有人来修；
一张看起来正常、实际停在 6 天前的图，会让所有「基于它得出的结论」一起错，
而且没人怀疑。

这个脚本干三件事：
  1. 算每个周期落后多少小时
  2. 写 `data/kbar_health.json`（给 Web 读，页面上能看见「这一层落后 N 小时」）
  3. 落后超过阈值就推飞书告警 + 写 `logs/ai-trader.log`，并以非 0 退出
     （非 0 → systemd unit 变 failed → `systemctl --failed` 能看见）

用法:
    python tools/kbar_freshness.py                 # 检查，超过 2h 报警
    python tools/kbar_freshness.py --max-lag 3     # 自定义阈值
    python tools/kbar_freshness.py --no-alert      # 只检查不推送
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

KBAR_DB = os.path.join(ROOT, "data", "kbar.db")
HEALTH_JSON = os.path.join(ROOT, "data", "kbar_health.json")

# 每个周期的「一根」有多长，用来算允许的宽松量
INTERVALS = ((300000, "5m"), (900000, "15m"))


def _max_ts(con, interval_ms: int) -> int:
    row = con.execute(
        "SELECT MAX(ts) FROM kbar_evolution WHERE interval_ms=?",
        (int(interval_ms),)).fetchone()
    return int(row[0]) if row and row[0] else 0


def _depth(con, interval_ms: int) -> dict:
    """这一层有多深：行数、最早一根、覆盖多少天。

    ★★ 为什么必须有它（T251，2026-12-13）：

      原来这里只有一个 `_max_ts()` —— 量的是「最新一根离现在多远」。
      一张只剩 3 天、但每 5 分钟都在追加的表，`lag_hours` 永远是 0，
      永远 `ok`。生产实测：演化层从约 200 天掉到 3 天（12-09 21:10 一次
      崩溃把表删空），而下沉后的 4 天里**监控一次都没响过**。

      「停更」和「缩水」是两种完全不同的失效：
        停更 → MAX(ts) 不动 → 原来的闸能抓；
        缩水 → MAX(ts) 一直在动 → 原来的闸完全瞎。
      所以两个都要量。
    """
    row = con.execute(
        "SELECT COUNT(*), MIN(ts), MAX(ts) FROM kbar_evolution"
        " WHERE interval_ms=?", (int(interval_ms),)).fetchone()
    n = int(row[0] or 0) if row else 0
    lo = int(row[1]) if row and row[1] else 0
    hi = int(row[2]) if row and row[2] else 0
    span_days = ((hi - lo) / 86400000.0) if (lo and hi) else 0.0
    return {"rows": n, "min_ts": lo, "span_days": round(span_days, 2)}


def check(kbar_db: str = KBAR_DB, max_lag_h: float = 2.0,
          now_ms: int | None = None, prev: dict | None = None,
          shrink_tol: float = 0.20) -> dict:
    """返回健康快照。不写文件、不报警 —— 纯函数，方便测。

    Args:
        prev: 上一轮的快照（用来取历史峰值行数）。传 None 表示没有历史，
              这一轮只登记峰值、不判缩水 —— 否则第一次跑就会误报。
        shrink_tol: 允许缩水的比例（默认 20%）。行数跌破「峰值 ×(1-tol)」
              就判缩水。

    ★ 缩水判定为什么用「历史峰值」而不是「昨天同期」：
      峰值是**只增不减**的水位线，不需要对齐时间窗、不会被「今天本来就
      没什么行情」干扰。少了三天的数据一定跌破它，而正常波动不会。
    """
    import sqlite3

    now = int(now_ms if now_ms is not None else
              dt.datetime.now().timestamp() * 1000)
    human = dt.datetime.fromtimestamp(now / 1000).strftime("%Y-%m-%d %H:%M:%S")

    if not os.path.exists(kbar_db):
        # 注意：这里必须返回**和正常路径同构**的快照。
        # 第一版这里少放了 max_lag_hours 和 layers，结果 alert() 一读就 KeyError，
        # 而报警路径崩掉恰恰是最不该崩的地方（正常时永远走不到它）。
        return {"ok": False, "reason": "kbar.db 不存在",
                "max_lag_hours": max_lag_h,
                "checked_at_ms": now, "checked_at_human": human,
                "layers": {label: {"max_ts": 0, "max_ts_human": None,
                                   "lag_hours": None, "stale": True}
                           for _, label in INTERVALS}}

    con = sqlite3.connect("file:%s?mode=ro" % kbar_db.replace("\\", "/"),
                          uri=True)
    try:
        layers = {}
        prev_layers = (prev or {}).get("layers") or {}
        for interval_ms, label in INTERVALS:
            mx = _max_ts(con, interval_ms)
            lag_h = (now - mx) / 3600000.0 if mx else None
            dep = _depth(con, interval_ms)

            # ---- 峰值水位（只增不减）
            prev_peak = int(((prev_layers.get(label) or {})
                             .get("peak_rows")) or 0)
            peak = max(prev_peak, dep["rows"])
            # 只有「上一轮已经登记过峰值」时才判缩水：
            # 第一次跑没有参照物，硬判会把正常状态当故障。
            shrink = bool(prev_peak and dep["rows"] < prev_peak * (1.0 - shrink_tol))
            shrink_ratio = (round(1.0 - dep["rows"] / float(prev_peak), 4)
                            if prev_peak else 0.0)

            layers[label] = {
                "max_ts": mx,
                "max_ts_human": (dt.datetime.fromtimestamp(mx / 1000)
                                 .strftime("%Y-%m-%d %H:%M") if mx else None),
                "lag_hours": None if lag_h is None else round(lag_h, 2),
                # 没有数据也算 stale —— 那是最坏的情况，不能算「没问题」
                "stale": True if lag_h is None else lag_h > max_lag_h,
                # ---- T251 深度 ----------------
                "rows": dep["rows"],
                "min_ts": dep["min_ts"],
                "span_days": dep["span_days"],
                "peak_rows": peak,
                "shrunk": shrink,
                "shrink_ratio": shrink_ratio,
            }
    finally:
        con.close()

    # ★ 缩水也必须让 ok=False：systemd 变 failed 才有人会看。
    #   只记在 json 里没人读，等于没做。
    ok = (not any(v["stale"] for v in layers.values())
          and not any(v.get("shrunk") for v in layers.values()))
    return {"ok": ok, "max_lag_hours": max_lag_h,
            "shrink_tol": shrink_tol,
            "checked_at_ms": now,
            "checked_at_human": human,
            "layers": layers}


def write_health(snap: dict, path: str = HEALTH_JSON) -> None:
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(snap, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)          # 原子替换：Web 永远读到完整文件


def _describe(snap: dict) -> str:
    parts = []
    for label, v in snap["layers"].items():
        if v["lag_hours"] is None:
            parts.append("%s 没有任何数据" % label)
        else:
            parts.append("%s 落后 %.1f 小时（最新 %s）"
                         % (label, v["lag_hours"], v["max_ts_human"]))
        # ★ T251：深度也要说。只说「落后几小时」会让人以为这一层是好的。
        if "rows" in v:
            parts.append("覆盖 %d 行 / %.1f 天" % (v["rows"], v["span_days"]))
        if v.get("shrunk"):
            parts.append("⚠ 比历史峰值 %d 行少了 %.0f%%"
                         % (v["peak_rows"], v["shrink_ratio"] * 100))
    return "；".join(parts)


def alert(snap: dict, webhook: str = "") -> bool:
    """推飞书 + 写主日志。返回是否真的发出去了。"""
    _shrunk = any(v.get("shrunk") for v in snap["layers"].values())
    title = ("⚠ ai-trader K线演化缩水" if _shrunk
             else "⚠ ai-trader K线演化停摆")
    _hint = ("先查：cd /home/cryptobot/ai-trader && tail -40 logs/kbar_tick.log"
             + chr(10) + "缩水通常是 rebuild 删完没写回（T251）。这一层是纯增量，"
             + "自己长不回历史，必须手工回填：tools/backfill_kbar_facts.py --rebuild"
             ) if _shrunk else (
             "先查：cd /home/cryptobot/ai-trader && tail -40 logs/kbar_tick.log")
    body = ("%s\n阈值 %.1f 小时。这一层停了/短了，所有基于它的分析都是旧数据。\n%s"
            % (_describe(snap), snap["max_lag_hours"], _hint))

    # 进现有日志通道（运维 grep 的那个文件）
    log = os.path.join(ROOT, "logs", "ai-trader.log")
    try:
        os.makedirs(os.path.dirname(log), exist_ok=True)
        with open(log, "a", encoding="utf-8") as f:
            f.write("%s WARNING kbar_freshness | %s %s\n"
                    % (dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                       title, body.replace("\n", " | ")))
    except OSError:
        pass

    webhook = webhook or os.environ.get("AI_FEISHU_WEBHOOK", "")
    if not webhook:
        return False
    try:
        from ai_trader.guard import feishu_notifier
        fn = feishu_notifier(webhook)
        if fn is None:
            return False
        fn(title, body)
        return True
    except Exception as e:                      # 告警本身不能把流程搞挂
        sys.stderr.write("[kbar_freshness] 飞书推送失败：%s\n" % e)
        return False


def main() -> int:
    ap = argparse.ArgumentParser(description="K线演化新鲜度闸")
    ap.add_argument("--kbar-db", default=KBAR_DB)
    ap.add_argument("--max-lag", type=float, default=2.0,
                    help="允许落后多少小时（默认 2）")
    ap.add_argument("--no-alert", action="store_true", help="只检查，不推送")
    ap.add_argument("--quiet", action="store_true", help="不打印正常状态")
    args = ap.parse_args()

    # ★ T251：读上一轮快照取「历史峰值行数」。没有就是第一次跑，只登记不判缩水。
    prev = None
    try:
        if os.path.exists(HEALTH_JSON):
            with open(HEALTH_JSON, "r", encoding="utf-8") as f:
                prev = json.load(f)
    except (OSError, ValueError):
        prev = None            # 坏文件不该让闸崩掉，重新建立基线即可
    snap = check(args.kbar_db, args.max_lag, prev=prev)
    try:
        write_health(snap)
    except OSError as e:
        sys.stderr.write("[kbar_freshness] 写 %s 失败：%s\n" % (HEALTH_JSON, e))

    if snap["ok"]:
        if not args.quiet:
            print("[kbar_freshness] 正常：%s" % _describe(snap))
        return 0

    print("[kbar_freshness] ✗ 落后超阈值（%.1f 小时）：%s"
          % (snap["max_lag_hours"], _describe(snap)))
    if not args.no_alert:
        sent = alert(snap)
        print("  飞书告警：%s" % ("已推送" if sent else "未配置或推送失败"))
    return 1


if __name__ == "__main__":
    raise SystemExit(main())

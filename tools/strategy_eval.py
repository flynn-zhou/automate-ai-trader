# -*- coding: utf-8 -*-
"""策略评估/准入 CLI（2026-12-17 用户裁决 S2：统一加费 + 净 R>0 准入）。

读取一份成交清单 JSON（回放/研究脚本导出的 trades 列表），
按 ai_trader.trading.research_fees 的唯一口径加费、汇总，给出准入裁决。

用法：
    python tools/strategy_eval.py trades.json
    python tools/strategy_eval.py trades.json --group-by type
    python tools/strategy_eval.py trades.json --group-by cat --min-n 30 --json

JSON 形状（二选一）：
    [ {trade}, ... ]
    {"trades": [ {trade}, ... ]}   # 或 "rows" / "fills"

每条 trade 字段（兼容别名见 research_fees.normalize_trade）：
    entry_px/fill_px/entry/order_price/filled_price
    exit_px/exit/px
    risk_pts/risk/stop_dist（或 stop/stop_price 现算 |entry−stop|）
    order_type/type（LIMIT=maker，STOP/MARKET=taker+滑点）
    exit_is_tp/is_tp 或 cat="TP" 或 reason="target"
    direction/side（up/long/buy 或 down/short/sell）
    gross_r/r（可选；不填就按进出价现算）

退出码：0 = admit，1 = inconclusive，2 = reject，3 = 输入错误。
"""
from __future__ import annotations

import argparse
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from ai_trader.trading import research_fees as RF        # noqa: E402

_EXIT = {"admit": 0, "inconclusive": 1, "reject": 2}


def load_trades(path: str):
    with open(path, encoding="utf-8") as fh:
        raw = json.load(fh)
    if isinstance(raw, dict):
        for k in ("trades", "rows", "fills"):
            if isinstance(raw.get(k), list):
                return raw[k]
        raise ValueError("JSON 是对象但找不到 trades / rows / fills 列表")
    if isinstance(raw, list):
        return raw
    raise ValueError("JSON 既不是列表也不是对象")


def _print_summary(label: str, s: dict) -> None:
    print("── %s" % label)
    print("  n=%d  毛 ΣR %+.4f ｜ 费 ΣR %.4f ｜ 净 ΣR %+.4f ｜ 均值 毛 %+.4f / 净 %+.4f"
          % (s["n"], s["sum_gross"], s["sum_fee"], s["sum_net"],
             s["mean_gross"], s["mean_net"]))
    print("  净 R 95%%CI [%+.4f, %+.4f] ｜ 净胜率 %.1f%%"
          % (s["net_ci95"][0], s["net_ci95"][1], s["win_rate"] * 100.0))
    print("  准入裁决：%s —— %s" % (s["verdict"], s["verdict_reason"]))


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="统一加费 + 净R>0 策略准入评估")
    ap.add_argument("trades_json", help="成交清单 JSON（列表或 {trades:[...]}）")
    ap.add_argument("--group-by", default="", help="分组字段：type/cat/kind/family…")
    ap.add_argument("--min-n", type=int, default=RF.MIN_N, help="准入最小样本数")
    ap.add_argument("--json", action="store_true", help="输出机器可读 JSON")
    a = ap.parse_args(argv)
    try:
        trades = load_trades(a.trades_json)
        res = RF.evaluate(trades, min_n=a.min_n,
                          group_by=(a.group_by or None))
    except Exception as e:  # noqa: BLE001
        print("输入错误：%s" % e, file=sys.stderr)
        return 3
    if a.json:
        out = {k: v for k, v in res.items() if k != "trades"}
        print(json.dumps(out, ensure_ascii=False, indent=2))
    else:
        print("规则：%s" % res["rule"])
        _print_summary("整体", res)
        for g, s in (res.get("groups") or {}).items():
            _print_summary("分组 %s" % g, s)
    return _EXIT.get(res["verdict"], 1)


if __name__ == "__main__":
    raise SystemExit(main())

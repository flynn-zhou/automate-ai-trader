# -*- coding: utf-8 -*-
"""倒V / EMA拒绝 在「豁免开仓窗口」条件下的期望值（方案 A 的验证）。

## 为什么需要这个实验

生产日志每轮都是：

    下跌逆向倒V反包突破限价单:outside_window=59017
    上涨逆向倒V反包突破限价单:outside_window=59377
    下跌中继EMA多次拒绝上引线突破限价单:outside_window=19672
    上涨中继EMA多次拒绝上引线突破限价单:outside_window=19792

`pending_plan.WINDOW_GATE` 只豁免三引线（`{KIND_WICKS: False}`），
其余形态一律要落在「顺向带量突破后的区间形成过程」这种窗口里。
窗口实测 107 天只有 5 个，于是这四条形态 **120 天 0 产出**。

三引线在 2026-11-20 被用户裁决豁免，理由正是「形态位置与窗口互斥」。
本工具验证：**同样的豁免给倒V 和 EMA，会得到什么**。

## 口径

* 参数与生产同源：`tools/bt_params.pending_params()`（不许裸 `PendingParams()`）
* 结算：`bt_wicks_ab.settle()`（止损优先、含手续费）—— 与三引线 A/B 同一份
* 序列：`BAR_SPACE` 是唯一来源（倒V 5m / EMA 15m）
* 窗口：`make_ctx(windows=None)` = 豁免

★ 这是**对照实验的一半**：另一半（现状）已知是 0 笔，不需要再跑。
"""
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import ai_trader.trading.pending_plan as P          # noqa: E402
from tools import bt_wicks_ab as W                  # noqa: E402


def main():
    db = os.path.join(ROOT, "data/kbar.db")
    if not os.path.exists(db):
        raise SystemExit("找不到 %s" % db)
    # ★★ T226：取长历史 5m（kbar_evolution 只有 1.7 天，建窗却有上百天）
    bars5, _src5 = W.load_bars_best(db, os.path.join(ROOT, "data/market.db"),
                                    300_000)
    if not bars5:
        raise SystemExit("K 线为空")
    bars15 = W.aggregate(bars5, 3)
    bars1h = W.aggregate_h1(bars5, 12)
    import time as _t
    print("成交序列 %s ｜ 5m %d 根 %.1f 天 / 15m %d 根：%s ~ %s"
          % (_src5, len(bars5), W.coverage_days(bars5), len(bars15),
             _t.strftime("%Y-%m-%d", _t.gmtime(bars5[0].ts / 1000)),
             _t.strftime("%Y-%m-%d", _t.gmtime(bars5[-1].ts / 1000))))

    ctx = W.make_ctx(bars5, bars15=bars15, bars1h=bars1h)   # windows=None → 豁免

    for kind in (P.KIND_INVERSE_V, P.KIND_EMA_REJECT):
        space = P.BAR_SPACE.get(kind, "15m")
        seq = bars5 if space == "5m" else bars15
        print("\n=== %s（%s 序列，豁免窗口闸）===" % (kind, space))
        print("  ★ 标签由 W.sides(kind) 从 PATTERN_SPEC 取基准方向；")
        print("    结算并排两栏：生产=挂单90分钟+成交后无时间闸，1h=旧口径。")
        tot = []
        for d, label in W.sides(kind):
            for cal, sfn in (("生产", W.settle_production), ("1h", W.settle)):
                rows = W.scan(seq, ctx, d, kind=kind, settle_fn=sfn)
                W.summarize("%s/%s" % (label, cal), rows)
                if cal == "生产":
                    tot += rows
        W.summarize("两向合并/生产", tot)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

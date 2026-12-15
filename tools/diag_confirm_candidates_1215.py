# -*- coding: utf-8 -*-
"""量化：确认根当轮（因果视角）到底有多少个「候选」——

    signals      = 最终成交了的候选（detect 的返回值，47 条）
    no_fill      = 确认成立但 ttl 内从没被走到（detect 丢掉的，原因 REJECT_NO_FILL）
    candidates   = signals + no_fill  = 「确认即挂单」这条路要挂出去的单数

★ 这三个数决定「提交第三处改动（不依赖已实现的成交根就挂单）」的代价：
  多挂出去的那些单最终只是过期，不会成交、也不会有成本，但会占住互斥窗口。
"""
import sys
import os

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import drill_chan_pb_1215 as D                                       # noqa: E402
from ai_trader.trading import chan_pb_long as CH                     # noqa: E402
from ai_trader.trading import multipin_plan as MP                    # noqa: E402


def main():
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    b15 = D.load_klines("15m")
    b5 = D.load_klines("5m")
    prm = CH.production_params()
    series = MP.MpinSeries.build(b15, prm)
    drop = {}
    sigs = MP.detect(b15, MP.SIDE_UP, prm, series, fine5=b5, drop=drop)
    no_fill = drop.get(MP.REJECT_NO_FILL, 0)
    print("信号（ttl 内真的成交了）= %d" % len(sigs))
    print("确认成立但 ttl 内没被走到（REJECT_NO_FILL）= %d" % no_fill)
    print("确认候选合计 = %d" % (len(sigs) + no_fill))
    for k in sorted(drop):
        print("  drop[%-14s] = %d" % (k, drop[k]))
    offs = {}
    for s in sigs:
        offs[s.fill_i - s.confirm_i] = offs.get(s.fill_i - s.confirm_i, 0) + 1
    print("成交根偏移分布：%s"
          % ", ".join("%+d:%d" % (k, offs[k]) for k in sorted(offs)))
    return 0


if __name__ == "__main__":
    sys.exit(main())

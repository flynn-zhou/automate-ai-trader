# -*- coding: utf-8 -*-
"""一次性诊断：核对交易所上接管仓的止损单归属与状态。

★ 为什么要这个脚本（2026-11-30）：
  裁决 C 之后系统不再挂接管止损单，但**部署前**挂过一张
  `3000002466430746 @58622.77`。要确认它到底还在不在交易所上、
  以及那两张 `aos_` 前缀的单是用户的还是我们的 —— 这决定了
  `_sweep_leftover_adopted_stop` 有没有把该撤的撤掉。
  不靠猜：直接问交易所。
"""
import asyncio

from ai_trader import config as cfgmod
from ai_trader.exchange.live import LiveExecutor

OLD_OID = "3000002466430746"


async def main():
    cfg = cfgmod.load(None)
    ex = LiveExecutor(None, cfg, cfg.trading.api_key, cfg.trading.api_secret,
                      proxy=cfg.market.http_proxy)
    sym = cfg.trading.symbol

    oo = await ex.open_orders()
    print("普通挂单 %d 张:" % len(oo))
    for o in oo:
        print("   cid=%r oid=%r stop=%r qty=%r side=%r"
              % (o.client_id, o.order_id, getattr(o, "stop_price", None),
                 getattr(o, "qty", None), getattr(o, "side", None)))

    ao = await ex.open_algo_orders(sym)
    print("条件单 %d 张:" % len(ao))
    for o in ao:
        print("   cid=%r oid=%r stop=%r qty=%r side=%r"
              % (o.client_id, o.order_id, o.stop_price,
                 getattr(o, "qty", None), getattr(o, "side", None)))

    q = await ex.query_order(order_id=OLD_OID)
    print("旧单 %s → %r" % (OLD_OID, q))
    if q is not None:
        print("   cid=%r status=%r stop=%r"
              % (getattr(q, "client_id", None), getattr(q, "status", None),
                 getattr(q, "stop_price", None)))

    # 按 clientOrderId 反查我们那笔仓（entry_ts=1796024235367）
    cid = "AI-SL-1796024235367"
    q2 = await ex.query_order(client_id=cid)
    print("cid %s → %r" % (cid, q2))


if __name__ == "__main__":
    asyncio.run(main())

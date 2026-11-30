# -*- coding: utf-8 -*-
"""生产边界线上自检：证明 kill switch 真的能停手、且平仓永不被拦。

★ 为什么必须在生产跑一遍而不是只信单测：
  单测用的是假执行器，它证明的是「代理的逻辑对」。
  这里用的是**真实的 Boundary + 真实路径**，证明的是
  「这个文件真的被读、这个行为真的会发生」。
  本项目反复吃过「测试全绿但生产没接线」的亏。

只读 + 临时文件，不下任何真单。
"""
import asyncio
import os
import sys

sys.path.insert(0, "/home/cryptobot/ai-trader")

from ai_trader.trading.boundary import (
    Boundary, BoundaryCfg, BoundaryExecutor, default_kill_path,
)


class _Fake:
    name = "fake"
    last_equity = 100.0
    day_realized_pnl = 0.0
    last_price = 60000.0

    def __init__(self):
        self.placed = []
        self.marketed = []

    async def place_order(self, side, qty, **kw):
        self.placed.append((side, qty))
        return ("OID", "")

    async def market_order(self, side, qty, **kw):
        self.marketed.append((side, qty))
        return "FILLED"


async def main():
    kp = default_kill_path("/home/cryptobot/ai-trader")
    print("kill 路径:", kp)
    existed = os.path.exists(kp)
    print("上线前是否已存在:", existed)

    b = Boundary(BoundaryCfg(kill_path=kp, max_notional_ratio=2.0,
                             shadow=False))

    # --- 1) 正常态：应当放行
    if existed:
        print("⚠ 线上已有 KILL 文件，为安全起见本次只读不建/不删")
        return 0
    v = b.kill_check(force=True)
    print("1 无 KILL ->", v.line())
    assert v.allowed, "无 KILL 文件却被判停手"

    # --- 2) 真建一个 KILL，确认它被读到
    try:
        with open(kp, "w", encoding="utf-8") as f:
            f.write("线上自检：临时 kill switch，立即删除")
        b2 = Boundary(BoundaryCfg(kill_path=kp, max_notional_ratio=2.0,
                                  shadow=False))
        v2 = b2.kill_check(force=True)
        print("2 有 KILL ->", v2.line())
        assert not v2.allowed, "kill 文件存在却没有停手"

        # --- 3) 拦截真实发生（假执行器，不下真单）
        ex = _Fake()
        ge = BoundaryExecutor(ex, b2)
        order, err = await ge.place_order("BUY", 0.001, price=60000.0)
        print("3 挂单被拦 ->", order, "|", err)
        assert order is None and not ex.placed, "kill 生效时挂单仍发出"

        # --- 4) 平仓必须仍然通畅（最重要的断言）
        fill = await ge.market_order("SELL", 0.001, reason="止损",
                                     reduce_only=True)
        print("4 平仓放行 ->", fill, "| 打到执行器:", ex.marketed)
        assert fill == "FILLED" and ex.marketed, "停手时平仓被拦"
    finally:
        if os.path.exists(kp):
            os.remove(kp)
            print("已删除临时 KILL")

    # --- 5) 删除后必须恢复
    b3 = Boundary(BoundaryCfg(kill_path=kp, max_notional_ratio=2.0,
                              shadow=False))
    v3 = b3.kill_check(force=True)
    print("5 删除后 ->", v3.line())
    assert v3.allowed, "删掉 KILL 后没有恢复"

    print("\n✅ 线上 kill switch 实测通过：能停手、平仓仍通畅、删掉即恢复")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))

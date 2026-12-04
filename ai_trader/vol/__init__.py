# -*- coding: utf-8 -*-
"""5m 波动率曲线。

算法在 `curve.py` —— **这里是唯一来源**，工具和页面都从这里 import。

为什么单独成包：`tools/` 是研究脚本，生产代码不该 import 它；
但算法又必须只有一份。所以把它提到 `ai_trader/vol/`，
`tools/vol_curve.py` 反过来引用这里。

★ 注意：这里**不能**再导出名叫 `curve` 的东西。
  子模块本身就叫 `curve`，一旦在 `__init__` 里绑定了同名函数，
  `import ai_trader.vol.curve as X` 拿到的会是那个**函数**而不是模块
  （Python 的 `import a.b.c as X` 走的是 `getattr(a.b, 'c')`），
  于是 `X.curve(...)` 报 `'function' object has no attribute 'curve'`。
  这个坑踩过一次，所以函数对外统一叫 `curve_series`。
"""
from .curve import (BAR_MS, DAMP, DROP_LOW, WIN, avg_damped,  # noqa: F401
                    bar_amp, pct)
from .curve import curve as curve_series                      # noqa: F401

__all__ = ["BAR_MS", "DAMP", "DROP_LOW", "WIN", "avg_damped", "bar_amp",
           "curve_series", "pct"]

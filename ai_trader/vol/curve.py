# -*- coding: utf-8 -*-
"""5m 波动率曲线 —— **算法唯一来源**。

## 用户定义（2026-12-04 定稿，不许改）

取最近 12 根 5m K → 去掉最小的 2 个 → 剩 10 个 → 其中最高的那根 ×0.8
（打 8 折，**仍然在样本里**）→ 取这 10 个的均值。

用户原话：

> 如果还是取最近12根，拿出最高波动率的那根，只用80%的波动率，去掉最小的2个
> 波动率，相当于是10根取平均值，是吗？……因为我们关心的还是平均波动率。

## 为什么放在这里而不是 tools/

页面要画这条线，工具要算这条线。**算法只能有一份** ——
两处各写一遍就是本项目记录在案的「同一事实两个来源」，
迟早会一边改了另一边没改，而**不报错**。
所以 `tools/vol_curve.py` 从这里 import，不自己实现。

## 两条必须记住的实测性质

1. `damp=0.8` 影响很小（约 3%）：只作用在 10 个样本里的 1 个。
   某根上：全均值 0.4950% → 去最小 2 个 0.5348%(+8.0%) → 打 8 折 0.5192%(−2.9%)。
   **这个组合的真实效果是「抬高读数」，不是「压制尖峰」。**
2. 完全平的窗口也会低 2%：10 根相同仍挑一根打 8 折 → (9x+0.8x)/10 = 0.98x。
   这是 damp 的固有代价，不是 bug。
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional, Sequence

#: 用户规格。改这里就是改全系统（工具 + 页面）。**不要在多处各写一遍。**
WIN = 12
DROP_LOW = 2
DAMP = 0.8
#: 5m 的毫秒数
BAR_MS = 300_000


def bar_amp(bar: Any) -> Optional[float]:
    """单根 5m 振幅：`(high − low) / close`。这就是用户要的「最高最低值」。

    返回的是**小数**（0.0123 = 1.23%）。页面展示时再乘 100。
    """
    try:
        c = float(bar.c if hasattr(bar, "c") else bar["c"])
        h = float(bar.h if hasattr(bar, "h") else bar["h"])
        lo = float(bar.l if hasattr(bar, "l") else bar["l"])
    except (AttributeError, KeyError, TypeError, ValueError):
        return None
    if c <= 0:
        return None
    return (h - lo) / c


def avg_damped(vals: Sequence[Optional[float]], win: int = WIN,
               drop_low: int = DROP_LOW, damp: float = DAMP) -> Optional[float]:
    """用户算法的核心：去最小 `drop_low` 个 + 最高那根打 `damp` 折 + 取均值。

    ★ 样本不足返回 `None`，**不许拿更短的窗口顶上** ——
      那会在曲线头部造出一段假的读数，而且不报错。

    ★ 返回小数（与 `bar_amp` 同尺度）。
    """
    win = int(win)
    if win <= 0:
        return None
    seg = list(vals[-win:])
    if len(seg) < win:
        return None
    xs = []
    for v in seg:
        if v is None:
            # 窗口里有一根算不出来 → 整个窗口样本不足，如实返回 None
            return None
        xs.append(float(v))
    s = sorted(xs)[int(drop_low):]
    if len(s) < 2:
        return None
    # 最高的那根打折，但仍然参与平均（**不是删掉**）
    s[-1] = s[-1] * float(damp)
    return sum(s) / len(s)


def curve(ts_list: Sequence[int], vals: Sequence[Optional[float]],
          win: int = WIN, drop_low: int = DROP_LOW,
          damp: float = DAMP) -> List[Dict[str, Any]]:
    """逐根推进的曲线。第 i 根**只用 i 及之前**的 `win` 根 —— 无未来函数。

    返回 `[{ts, v, raw}]`，`v` 为 `None` 表示该根样本还不够（头部前 win-1 根）。
    `v`/`raw` 都是小数尺度。
    """
    out: List[Dict[str, Any]] = []
    for i, ts in enumerate(ts_list):
        out.append({
            "ts": int(ts),
            "v": avg_damped(vals[:i + 1], win, drop_low, damp),
            "raw": vals[i] if i < len(vals) else None,
        })
    return out


def pct(x: Optional[float], nd: int = 3) -> Optional[float]:
    """小数 → 百分数（页面直接用这个尺度，避免前端各乘一遍）。"""
    return None if x is None else round(x * 100.0, nd)

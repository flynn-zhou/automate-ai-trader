# -*- coding: utf-8 -*-
"""带量三推（three pushes）—— 价格行为学的「力竭」检测。

## 这是什么

用户 2026-12-02 的口径：

> 「多次指的是按照区间突破算或者每次带量都创新高新低，反复来几次，
>   这个多次带量突破来源于价格行为学的**带量三推**，特别是**最后那一次**，
>   极有可能是**抢购高潮**或者**卖恐慌**。」

翻译成可检验的东西：

- **一推** = 某根 K **创 N 小时新高/新低**，**且**该根**放量**。
- **三推** = 连续三次同向的一推，**每一推都必须比上一推更极端**
  （第二推的新低要低于第一推的新低）。数满三次 = 力竭。
- **第三推是高潮**：向上三推的末推是**抢购高潮**（多头子弹打光），
  向下三推的末推是**卖恐慌**（空头力竭）。
- 我们做的是**反转**：向下三推之后买反弹（三引线/倒V 抄底），
  向上三推之后做空（镜像）。

## 为什么它跟现有的「带量突破 tag」不是一回事

生产原来用 `range_evolution` 的 `突破 / 反转` **tag 流**当背景。
117 天里 `突破` tag 只出现 **19 次**（约 1 次/6 天），稀疏到无法评价。
而「价格创 N 小时新高/新低 + 放量」是**连续可得**的价格事实，
样本量大两个数量级 —— 这两者**不是同一个总体**。

## 纪律

1. 本模块是**纯函数**：不读库、不碰状态、不写日志。
2. **不接生产闸门**。先用回测证明它有信息（`tools/bt_three_push.py`），
   再谈要不要上闸。本仓库为「没量就上」吃过的亏够多了。
3. 参数（`n_hours` / `vol_mult` / `vol_win`）都是**测量参数**，
   靠扫参选，不拍脑袋定。
"""
from __future__ import annotations

from typing import Any, Dict, List, Sequence

#: 默认周期：5m 一根的毫秒数。
#:
#: ★ 2026-12-02 用户口径：「当我们的演化区间发送突破的时候，看 **5m 或 15m**
#:   的三推就行了」。所以周期是**参数**不是常量 —— 5m 和 15m 都要能跑、
#:   要能对比（15m 上一根更粗，同样 N 小时回看的根数少 3 倍）。
BAR_MS = 5 * 60 * 1000

#: 「创新高/新低」至少要跟多少根历史比。太少（比如 1 根）= 每根都在创新高，
#: 那就不是「推」了。给个下限防止参数退化成噪声。
MIN_LOOKBACK_BARS = 3

#: 量能均值的回看根数。24 根 5m = 2 小时 —— 跟「一推」的时间尺度同量级。
DEFAULT_VOL_WIN = 24

#: 两推之间必须回撤上一推幅度的几成，才算**新的一推**。
#:
#: ★ 0.5 的理由：用户说的是「反复来几次」，「反复」= 推一次、退一次、
#:   再来一次。回撤不到一半，说明这是**同一段趋势的延续**，不是新尝试。
#:   没有这个条件，单边趋势里每一根新高都会被数成一推（实测第 4 推
#:   有 229 个），「三推」这个词就彻底失去意义。
DEFAULT_PULLBACK_FRAC = 0.5


def _hours_to_bars(n_hours: float, bar_ms: int = BAR_MS) -> int:
    """N 小时 → 多少根。小于下限就夹到下限。"""
    bar_ms = int(bar_ms or BAR_MS)
    return max(MIN_LOOKBACK_BARS,
               int(round(float(n_hours) * 3_600_000 / bar_ms)))


def _vol_ratio(bars: Sequence[Any], i: int, vol_win: int) -> float:
    """第 ``i`` 根的量能 / 之前 ``vol_win`` 根的均量。

    ★ 均量**不含当根**：含当根的话，一根天量会把均值抬高，
      正好把「放量」自己稀释掉（分子分母同时变大）。这是本仓库
      「判据里混进被判定对象」那类缺陷，不能犯。

    没有可用均量（前面不足 2 根、或均量为 0）→ 返回 0.0，
    由调用方当成「不满足放量」。**不返回 1.0 假装正常** ——
    静默退回「量能正常」会让缺失数据伪装成合理样本。
    """
    lo = max(0, i - int(vol_win))
    prior = [float(getattr(b, "v", 0.0) or 0.0) for b in bars[lo:i]]
    if len(prior) < 2:
        return 0.0
    avg = sum(prior) / float(len(prior))
    if avg <= 0:
        return 0.0
    return float(getattr(bars[i], "v", 0.0) or 0.0) / avg


def detect_pushes(bars: Sequence[Any], *, n_hours: float = 24.0,
                  vol_mult: float = 2.0,
                  vol_win: int = DEFAULT_VOL_WIN,
                  max_pushes: int = 3,
                  pullback_frac: float = DEFAULT_PULLBACK_FRAC,
                  bar_ms: int = BAR_MS
                  ) -> List[Dict[str, Any]]:
    """找出所有「带量推」，按时间顺序返回。

    每推是一个 dict：

        ts           这根 5m 的 open_time
        idx          在 ``bars`` 里的下标（回测定位用）
        direction    ``"down"``（创新低）/ ``"up"``（创新高）
        extreme      这一推打到的最极端价（down 用 low，up 用 high）
        vol_ratio    量能比（>1 表示放量）
        push_no      这是本序列的第几推（方向翻转或不再更极端就重新从 1 数）
        climax       ``push_no >= max_pushes`` —— 力竭标记（用户说的「最后一次」）
        retrace_frac 自上一推以来回撤了上一推幅度的几成（第 1 推为 0）

    ★★ 为什么必须有 `pullback_frac`（2026-12-02 修）：
      第一版只要求「更极端 + 放量」，于是在一段单边趋势里**每一根新高都
      算一推** —— 实测 `第4推` 有 229 个，说明 `push_no` 会一路数到十几。
      那不是三推，那是一段趋势。

      用户口径是「**反复来几次**」——「反复」就是**回撤**：
        一拍推进 → 回撤 → 再推 → 再回撤 → 第三推（力竭）。
      价格行为学的 three pushes 也是这个意思：三次**尝试**，每次失败后
      再来一次。没有回撤的连续新低是**一次**推。

      所以：同向更极端**且**自上一推以来回撤 ≥ `pullback_frac` × 上一推
      幅度，才算新的一推；回撤不够就是同一推的延续（`push_no` 不变，
      但极端价继续更新）。

      `pullback_frac=0.0` 退回旧行为（只判更极端），仅供对照。

    ★ 一根 K 同时创 N 小时新高**和**新低（内包大阳/大阴）时，
      **两边都算**：那不是矛盾，是「双向都试过了」，正是力竭的典型形态。
      只取一边会漏掉最该抓的那批。
    """
    n = len(bars or ())
    if n == 0:
        return []
    lookback = _hours_to_bars(n_hours, bar_ms)
    out: List[Dict[str, Any]] = []
    #: 每个方向各自的状态：``(极值, 下标, 第几推, 序列原点, 上一推的幅度)``。
    #:
    #:   · **序列原点** = 首推**之前**那个极值 —— 价格退回它之外，
    #:     说明这段结构作废（不是「更极端的推」，而是新结构）。
    #:   · **上一推幅度** = |本推极值 − 上一推极值|。回撤门槛按它算，
    #:     **不能**按「累计幅度」算 —— 累计幅度越推越大，门槛会一路抬到
    #:     永远够不着，三推就再也数不出来了（实测：累计口径下 123.9 天
    #:     只剩 3 个事件）。
    #: ★ 两条方向**各自独立**记 —— 用一组共享状态会让「向下推完立刻向上推」
    #:   把彼此的序号冲掉（第一版就是这样，方向翻转测试红过）。
    state: Dict[str, Any] = {}

    for i in range(n):
        lo = max(0, i - lookback)
        prior = bars[lo:i]
        if len(prior) < MIN_LOOKBACK_BARS:
            continue
        hi_prior = max(float(getattr(b, "h", 0.0) or 0.0) for b in prior)
        lo_prior = min(float(getattr(b, "l", 0.0) or 0.0) for b in prior)
        bar = bars[i]
        bar_h = float(getattr(bar, "h", 0.0) or 0.0)
        bar_l = float(getattr(bar, "l", 0.0) or 0.0)
        vr = _vol_ratio(bars, i, vol_win)
        if vr < float(vol_mult):
            continue

        # 两个方向各自独立判：同时成立就各记一条。
        for direction, hit, ext in (
                ("down", bar_l < lo_prior, bar_l),
                ("up", bar_h > hi_prior, bar_h)):
            if not hit:
                continue
            st = state.get(direction)
            retrace_frac = 0.0
            origin = lo_prior if direction == "down" else hi_prior
            if st is None:
                push_no = 1
                first_ext = origin
                # 第 1 推的「幅度」= |本推极值 − 序列原点|。
                prev_span = abs(ext - first_ext)
            else:
                prev_ext, prev_idx, prev_no, first_ext, prev_span = st
                more_extreme = (ext < prev_ext) if direction == "down" \
                    else (ext > prev_ext)
                if not more_extreme:
                    # 没更极端 —— 这不是新推，也不该把序号往前推。
                    continue
                # 自上一推以来回撤了多少（点）
                between = bars[prev_idx + 1:i]
                if between:
                    if direction == "down":
                        retrace = max(float(b.h) for b in between) - prev_ext
                    else:
                        retrace = prev_ext - min(float(b.l) for b in between)
                else:
                    retrace = 0.0
                struct_span = abs(prev_ext - first_ext)
                if struct_span > 0 and retrace >= struct_span:
                    # ★ 完全回撤（价格退回序列原点之外）→ 上一段结构**作废**，
                    #   这一根的新极值是**新序列的第 1 推**。
                    push_no = 1
                    first_ext = origin
                    prev_span = abs(ext - first_ext)
                elif retrace >= float(pullback_frac) * prev_span:
                    # 回撤 ≥ 上一推幅度的一半 → 是新的一推。
                    push_no = prev_no + 1
                    prev_span = abs(ext - prev_ext)
                else:
                    # 回撤不够 —— 这是**同一推的延续**（价格还在往同一方向走），
                    # 极端价继续更新，但序号不变。
                    push_no = prev_no
                if prev_span > 0:
                    retrace_frac = retrace / prev_span
            state[direction] = (ext, i, push_no, first_ext, prev_span)
            out.append({
                "ts": int(getattr(bar, "ts", 0) or 0),
                "idx": i,
                "direction": direction,
                "extreme": ext,
                "vol_ratio": round(vr, 4),
                "push_no": push_no,
                "climax": push_no >= int(max_pushes),
                "retrace_frac": round(retrace_frac, 4),
                "lookback_bars": lookback,
            })
            if push_no >= int(max_pushes):
                # ★ 结构**完成**（三推到位 = 力竭）。之后同向的新极值
                #   属于**下一段**结构，从第 1 推重新数。
                state.pop(direction, None)
    return out


def climax_events(bars: Sequence[Any], *, n_hours: float = 24.0,
                  vol_mult: float = 2.0, vol_win: int = DEFAULT_VOL_WIN,
                  max_pushes: int = 3,
                  pullback_frac: float = DEFAULT_PULLBACK_FRAC,
                  bar_ms: int = BAR_MS
                  ) -> List[Dict[str, Any]]:
    """只要**三推完成**那一刻（第三推 = 高潮）。

    这是做反转交易唯一关心的时点：力竭之前不接、力竭之后才接。
    """
    return [p for p in detect_pushes(
        bars, n_hours=n_hours, vol_mult=vol_mult,
        vol_win=vol_win, max_pushes=max_pushes,
        pullback_frac=pullback_frac, bar_ms=bar_ms) if p["climax"]]


def push_sequence(bars: Sequence[Any], ts: int, **kw) -> List[Dict[str, Any]]:
    """取 ``ts`` 那一刻所属的那条**推序列**（从第 1 推到它）。

    回测里要回答「这一推是第几推」时用它：直接看 ``push_no`` 不够，
    因为同一个 ``push_no`` 在不同序列里含义不同，得把整条链拿出来看。
    """
    allp = detect_pushes(bars, **kw)
    idx = None
    for k, p in enumerate(allp):
        if p["ts"] == int(ts):
            idx = k
            break
    if idx is None:
        return []
    # 往回找到 push_no == 1 那条的起点
    start = idx
    while start > 0 and allp[start]["push_no"] > 1:
        start -= 1
    return allp[start:idx + 1]

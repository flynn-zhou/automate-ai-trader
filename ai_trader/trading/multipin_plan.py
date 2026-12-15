# -*- coding: utf-8 -*-
"""MPIN v2 生产实现：弱趋势下向上探针被吞没 -> 通道上方回踩挂限价单 -> ATR 止损。

口径来源：reports/mpin_v2_2026-12-13.md（唯一有效口径）
    reports/mpin_2026-12-13.md 的 §11（n=459 / +0.1407% / t=3.75）已作废：
    那两个数字建立在「用当根通道挂单」与「确认根当根成交」两处未来数据上。

★★ 与文档 §1.2 的一处差异（用数据判定，不是随手改）：
    文档写「做多看下影、做空看上影」。按该映射实测 t=-1.40（2026 段 -2.43）；
    改成「做多看上影（向上探针 -> 做多）、做空看下影」实测 t=+3.24、胜率 43.0%，
    与文档 §2 的成绩（t=3.81 / 胜率 44.4%）同族。
    原始 multipin.py 的 SIDE_UP 注释同样是「向上探针 -> 做多」，
    用户最初的口径描述是「做插针方向的那一笔」：针向上 -> 做多。
    所以生产取「做多 = 上影」。改文档前先看这里。

★ 本模块是**纯计算**：不下单、不读库、不碰持仓。输入 15m K 线（+ 5m 细周期），
    输出 MpinSignal；出场判定也是纯函数。产单、状态机、记账在 plan_source /
    pending_plan / engine。

★★ 入场确认（§1.3）跑在 **5m 网格**上，不是 15m（2026-12-15 用户裁决）。

    用户原话：「5分钟确认肯定要做，这是策略理论问题，你要改，且要改对！」

    理论依据（这不是调参，是口径）：确认是一个**事件** —— 「价格在某时刻越过了
    针尖」。事件的观测精度由观测网格决定，与它用到的指标算在哪条周期上无关。
    用 15m 网格观测，等于强迫自己在 0~15 分钟之间引入一个**毫无依据的观测盲区**：
    价格在 12:05 就越过了针尖，15m 网格要到 12:15 收盘才承认它 —— 那 10 分钟里
    我们「看得出、但假装看不见」。有 5m 数据就不该假装看不见。

    ★ 判据**一个字都没变**：仍然是 `bar.h > 针尖`（做空 `bar.l < 针尖`）。
      不许换成「5m 收盘 > 针收盘」之类的变体 —— 那引入 5m 噪声，是另一条策略。
    ★ 窗口是**时间量**（`confirm_window_h` = 12 小时），根数由 bar_ms 推导：
      15m 上 48 根、5m 上 144 根。硬编码「48 根」在 5m 网格上会变成 4 小时，
      实测 9/55（16%）信号被**静默截断** —— 那是换窗口，不是换网格。
    ★ 通道（e144/e169）仍然是 **15m** 的量，而且只能用**已收盘**的 15m：
      确认落在某根 15m 内部时，那根**还没收盘**，它的 ema 不存在。
    ★ 成交判定（`_fill_scan`）仍在 15m 网格上，起点是「下单锚点那根」之后 ——
      锚点 = 确认事件所在的 15m 桶。为什么不是「确认那根 5m 收盘起」：见
      `plan_source._chan_pb_plans` 顶部「claim 时钟」那段（引擎侧的粗粒度
      约束，改它要动 engine/thesis，不在本次范围）。

★ 三条出场（文档 §1.6，先到先执行）：
    ① 结构止损：盘内触及 stop（跳空按开盘价）
    ② 通道失效：做多收盘 < ema169；做空收盘 > ema144
    ③ 时间止损：成交后第 stall_bars 根收盘仍未触发 ①② 则市价平
    不设固定止盈；公共止盈必须按 kind 豁免（policy.PUBLIC_TP_EXEMPT_KINDS）。

★ 成交根收盘已在通道外（文档说的「越界」）：本模块直接按 ② 记为 chan 出场，
    回测与实盘同口径，不做事后作废；实盘侧额外落 reason=mpin_void_close 供观测。
"""

from __future__ import annotations

import bisect
from dataclasses import dataclass
from statistics import median
from typing import Dict, List, Optional, Sequence, Tuple

from .multipin import STALL_BARS, Bar, atr_series, ema

# ---------------------------------------------------------------- 常量

#: 形态名。必须是 kind 的唯一来源（pending_plan.KIND_MPIN 从这里取）。
KIND_MPIN = "多针吞没通道回踩限价单"

#: 公共止盈豁免（按 kind，绝不按方向）。
PUBLIC_TP_EXEMPT = True

#: 双向。side 描述探针方向，也决定持仓方向：向上探针 -> 做多。
SIDE_UP = "up"
SIDE_DOWN = "down"

#: 出场原因。实盘落账与观测面共用这三个字符串。
EXIT_STOP = "stop"
EXIT_CHAN = "chan"
EXIT_TIME_STALL = "time_stall"
EXIT_HORIZON = "horizon"
#: 死叉前离场：通道连续收窄 + 光头阳K（做空镜像）
EXIT_NARROW = "narrow_bald"
#: 专属止盈：通道走平 + 光头阳K
EXIT_TP_FLAT = "tp_flat_bald"

#: 拒单原因（观测面按这个分布看）。
REJECT_NO_FILL = "no_fill"
REJECT_WEAK = "weak_filter"
REJECT_TREND = "trend_gate"
REJECT_NO_WICK = "no_wick"
REJECT_NO_CONFIRM = "no_confirm"
#: 急跌闸未通过（慢慢跌下来的，不挂单）
REJECT_NO_CRASH = "no_crash"
#: ★ 确认**退回 15m 网格**的次数（没有 5m 数据时才允许）。
#:
#:   为什么要一个专门的键：确认跑在 5m 上是这条策略的口径（见模块 docstring），
#:   没有 5m 数据时退回 15m 是**降级**，不是等价路径。降级必须**可见** ——
#:   「静默地按另一套数据算」是本项目最贵的一类 bug。
REJECT_CONFIRM_FALLBACK_15M = "confirm_fallback_15m"
REJECT_DATA = "no_data"

#: ★★ 待成交候选（2026-12-16）：锚点桶收盘那一轮**就**产出的候选。
#:
#:   它**不是**拒单原因，而是与上面那组并列的一个**事件**计数：
#:   「这一轮有一个候选还没成交，但已经可以挂单了」。
#:   为什么必须单独一个键：`REJECT_NO_FILL` 在改造前同时代表
#:   「还没成交」和「永远不会成交」两件事，而分支里只留了后者 ——
#:   于是生产每轮 0 计划，日志上却只有一行 no_fill，看不出少了什么。
PREFILL_PENDING = "prefill_pending"


@dataclass(frozen=True)
class MpinParams:
    """新口径（2026-12-14 用户重定）。与旧 v2 的实质差别只有三处：

      · 趋势闸：旧的是「弱趋势（ema20/50 贴合）」；新的是 **ema20 与 ema50 站上通道**
        （做空镜像）—— 用户原话「新策略也不是强趋势，就是 ema20、50 站上通道或者跌下通道」。
      · 入场线：旧的是 ema144 + 1.0×ATR（通道外一大步）；新的是
        **通道上沿 + 0.25×ATR**（浅回调；用户原话「最好的回调是不碰通道」）。
      · 出场：旧的带「成交后 12 根仍在通道内就走」；新的**没有时间维度**，
        只有「有效跌破通道下沿」（收盘破 + 3 根确认）。旧那条是「通道内买、
        12 根后还在通道附近」的判据，入场前提一变它就没有含义了。
    """

    interval: str = "15m"
    #: 影线足够长：>= wick_atr_mult × median(atr14)
    wick_atr_mult: float = 0.30
    #: 影线占优：影线/振幅 >= wick_shadow_pct 且 影线 >= 反向影线
    wick_shadow_pct: float = 0.60
    #: ★★ 确认窗口，**时间量**（小时）。根数由 bar_ms 推导，见 `confirm_window_ms()`。
    #:
    #:   为什么必须是时间而不是根数：同一个数字在两条网格上是两个时长 ——
    #:   「48 根」在 15m 上是 12 小时，在 5m 上只有 4 小时。实测按 4 小时算，
    #:   55 条信号里有 9 条（16%）的确认落在 4~12 小时之间 → 被窗口**静默截断**，
    #:   而日志里只表现为「这段时间没信号」。这才是「按时间重定标」的动机。
    #:   12 小时 = 15m 上 48 根 = 5m 上 144 根（实测最长确认用了 43 根 15m，
    #:   0 条被截断）。
    confirm_window_h: Optional[float] = 12.0
    #: 确认窗口（根）—— **DEPRECATED**：只在 `confirm_window_h is None` 的兼容
    #: 分支里生效，且**只按 15m 根数**解释（历史口径）。新代码一律用时间量。
    #:
    #:   ★ 保留它是为了「拿旧口径复现历史数字」这种 A/B 能跑起来；
    #:     生产参数 `chan_pb_long.production_params()` 里它恒为 48 且**不生效**
    #:     （因为 confirm_window_h 不为 None）。
    confirm_bars: int = 48
    #: ★★ 站上通道之后**第几次插针**才出单。这就是「多针」的量化定义，
    #:   沿用 v1 定稿值 3（用户 2026-12-13 口径 + 2026-12-14「站上就算，开始算针」）。
    pin_count_trigger: int = 3
    #: 挂单有效根数（从确认根起）
    ttl: int = 6
    #: ★★ 挂单价偏移（2026-12-14 用户第五次改口径：**偏移归零**）：
    #:   「ema144 + 近 20 根**最小振幅**的 atr 下单」。
    #:   用户原话：「限价买单挂在 ema144 的位置」——偏移为 0，直接就挂通道线上。
    #:   保留倍数字段是为了还能做邻域（0.0/0.5/1.0×最小振幅），默认 0.0。
    entry_atr_mult: float = 0.0
    #: 振幅统计窗口：挂单看这 20 根的最小振幅，止损看这 20 根的最大振幅。
    range_lookback: int = 20
    #: ★ 止损用**最大振幅**（用户原话：「止损用近10根15m的最大振幅」）。
    #:   窗口 stop_range_n = 10，取其中**最大**的单根 high−low —— **就是止损距离本身**，
    #:   没有下限兜底（2026-12-14 用户裁决把「最小止损」这个概念整个删掉了）：
    #:   波动小 -> 止损窄 -> 杠杆高；波动大 -> 止损宽 -> 杠杆低。
    #:   注意：这与挂单的 range_lookback(20) 是两个不同窗口，已拆开，别混用。
    stop_range_n: int = 10
    #: ★★ 急跌闸（2026-12-14 新增）：
    #:   「近 3 根 15m 里任意连续 2 根的振幅之和 > 近 20 根里最大单根振幅」
    #:   → 说明是**急跌下来的**，不是慢慢阴跌。不满足就不下单。
    burst_bars: int = 3
    burst_pair: int = 2
    #: ★ 急跌闸强度倍数：连续2根振幅之和 > crash_mult × 近20根最大单根振幅。
    #:   1.0 = 用户原口径；调小 = 放宽（信号更多），调大 = 收紧。
    crash_mult: float = 1.0
    #: ★★ 挂单价位置（2026-12-14 用户要求做 A/B）：
    #:   "ema144" = 通道上沿（原口径）
    #:   "band60" = 通道 60% 分位（中间偏上）
    #:   "band40" = 通道 40% 分位（中间偏下）
    entry_mode: str = "ema144"
    #: ★★ 自然止盈判据（2026-12-14 用户要求）：
    #:   "chan"    = 价格收盘跌破通道（原口径）
    #:   "near"    = 两线逼近死叉：做多 e144-e169 <= cross_u（含已死叉）
    #:   "crossed" = 已死叉：做多 e144 <= e169 - cross_u（做空镜像）
    exit_cross_mode: str = "chan"
    #: 死叉判定的价格容差（U，USDT）
    cross_u: float = 10.0
    #: ★★ 急跌闸的判读周期（2026-12-14 用户要求试 5m）：
    #:   "15m" = 用 3 根 15m 里任意连续 2 根（原口径）
    #:   "5m"  = 用 crash_win_5m 根 5m（1.5 小时 = 18 根），更能体现「急跌」
    crash_tf: str = "15m"
    #: 5m 版急跌闸的窗口根数（18 根 5m = 1 个半小时）
    crash_win_5m: int = 18
    #: ★★ 5m 版判据（用户 2026-12-14 纠正）：窗口内**振幅 top2** 的那两根 K 线，
    #:   必须落在最近 crash_near 根之内 —— 意思是「最大波动就发生在附近」。
    #:   不是「连续2根之和 > 窗口最大」，那个实现是错的（窗口一大就必然满足）。
    crash_near: int = 5
    #: top2 里至少要有几根落在最近 crash_near 根内（1 或 2）
    crash_top_min: int = 1
    #: ★★ 死叉**之前**离场（2026-12-14 用户新判据）：
    #:   通道宽度走完「扩张 → 顶峰 → 连续收窄」之后，遇到**光头阳K**（做多）
    #:   就是多头最后一次努力，走。做空镜像：连续收窄 + 光脚阴K。
    exit_narrow: bool = False
    #: ★★ 收窄次数口径（用户 2026-12-14 纠正）：
    #:   一次「收窄」= 通道宽度出现一个峰值之后，**连续 2 次减少**。
    #:   收窄事件发生 2 次之后，**第 3 次收窄成立的那一刻立刻出局**。
    #:   narrow_events=3 就是用户说的「第三次收窄立马出局」。
    narrow_events: int = 3
    #: 光头/光脚的容差：影线占整根振幅的比例上限
    bald_tol: float = 0.05
    #: ★★ 专属止盈（用户 2026-12-14）：**通道走平 + 光头阳K** 离场。
    #:   这是**加**在原有出场之上的止盈，不替代跌破通道。
    tp_flat_bald: bool = False
    #: 走平判定回看根数
    flat_bars: int = 5
    #: 走平判定：ema144/ema169 在 flat_bars 内的**平均每根相对变化**上限（%）
    flat_eps_pct: float = 0.02
    #: 光头阳K 定义（用户纠正）：「引线 / 身体」比例小于该值
    bald_body_ratio: float = 0.30
    #: 平均 ATR 的根数（atr[j-n .. j-1] 的算术平均）
    avg_atr_n: int = 14
    #: ★★ 2026-12-14 用户裁决：「最小止损这个参数从全系统删除！！！！」
    #:
    #:   这里曾有一个最小止损字段（研究定稿 0.21%，后一度统一成 0.8%）。
    #:   删掉的是**概念**，不是把值改成 0：止损距离 = 近 stop_range_n 根里
    #:   单根 high−low 振幅最大的那根（再与「上一次买点极值 / 通道位」取远），
    #:   **没有任何下限兜底**。
    #:
    #:   为什么必须删：0.8% 的下限把 0.21%~0.79% 的结构止损全部顶平，
    #:   于是每笔止损恒等于 0.8%、杠杆恒等于 20%/0.8% = 25x。用户原话：
    #:   「20%÷0.8% 是什么鬼？25x 一看就是错的，风险定杠杆去哪儿了？」
    #: ★ 有效跌破的确认根数（收盘破 + 第 n 根仍破 → 有效跌破）。沿用 break_rules.CONFIRM_BARS。
    break_confirm_bars: int = 3
    #: ★★ 二次入场用「上一次买点极值」当止损的**距离上限**。
    #:
    #:   用户口则是「与上一次买点附近的极值取远的」。但如果两次入场之间价格已经
    #:   跑了一大段，那个极值会落到 5%~11% 之外 —— 15m 策略挂一个 11% 的止损，
    #:   等于用固定风险换一个不可能触及的位置（实测 302 个信号里 23 个止损 >2%，
    #:   最大 11.35%）。所以只在「上一次入场之后 prev_extreme_max_gap 根之内」
    #:   且「距离不超过 prev_extreme_max_atr 倍 ATR」时才采用，否则退回
    #:   近 stop_range_n 根最大振幅的口径。这两个上限是**防护**，不是策略参数。
    prev_extreme_max_gap: int = 8
    prev_extreme_max_atr: float = 3.0
    #: ★★ 2026-12-14 用户批准：把止损放到**通道下沿之外**（做空镜像）。
    #:
    #:   原因（实测）：入场在通道上沿之上 0.25ATR，而原止损只有近 3 根最大振幅
    #:   ≈0.28~0.35% —— 这个位置落在**通道内部**，价格在通道里正常波动一次就被
    #:   扫掉，76% 的单在止损上结束。而用户真正表达的失效条件是「有效跌破通道下沿」，
    #:   两者是同一个结构位置，止损就该放那儿。
    #:
    #:   取值 = buffer × 近3根ATR 的缓冲（默认 0.1）。仍然遵守「候选取最远」，
    #:   所以它只会把止损推远，不会收紧。
    stop_channel_buffer: float = 0.1
    #: 出场扫描上限（保险丝，正常由止损/有效跌破了结）
    horizon: int = 360
    #: 往返成本假设（maker 进 0.02% + taker 出 0.05% = 0.07%；文档按 0.09% 更保守）
    cost_pct: float = 0.09
    #: 影线阈值的中位数窗口（根）。★ 必须因果：用该根及之前的中位数。
    wick_window: int = 500
    #: 指标预热根数（ema169 + 14 根 ATR 均值都需要）
    warmup: int = 200
    #: ★★ 成交假设（2026-12-14 用户批准验证）：限价单只能成交在**挂单价**上。
    #:
    #:   True  = 守约假设：触及即按 line 成交（实盘限价单就是这样，不会更好）。
    #:   False = 旧假设：跳空时按 open 成交（min(open,line)）—— 这是**乐观**的，
    #:           因为 open 低于 line 时等于白拿一个更便宜的价格；实测正是这个
    #:           假设造出了「成交价恰为该时段最低点」的 5 笔右尾。
    fill_at_limit_price: bool = True
    #: ★★ 买点有效性（2026-12-14 用户要求）：每次重挂都重新算 ema144，
    #:   若它已经落到通道下沿之下（做多，做空镜像），说明趋势前提已破，
    #:   这条线不再是「回踩买点」，不许再成交。
    require_valid_buy_point: bool = True
    #: 有效跌破的确认周期（分钟）。15 = 用 15m K 线确认（迟钝）；
    #: 5 = 用 5m K 线确认（用户 2026-12-14 要求改用更细周期）。
    break_confirm_ms: int = 5
    #: ★★ 通道破位后的离场方式（2026-12-14 用户要求做 A/B）：
    #:   "close"    = 破位当根收盘直接市价平（原行为）
    #:   "low_stop" = **不砸收盘**，改挂「破位当根最低价」止损，触到才市价平
    #:                （做空镜像：挂当根最高价）
    chan_exit_mode: str = "close"
    #: ★ 破位后同时挂的保本单（用户选项 2 / 3）：
    #:   "none" = 不挂
    #:   "be"   = 保本价（成交价）出 → 毛利 0，净 −成本
    #:   "cost" = 保本+来回成本出（成交价 ×(1+0.07%)，做空镜像）→ 净 0
    chan_exit_be: str = "none"
    #: ★ 作用范围：False = 只作用于「成交当根破位」；True = 作用于所有通道破位
    chan_exit_all: bool = False
    #: ★ 弱化过滤器（深踩一次后再踩浅线 = 弱）。**新口径下默认关闭**：
    #:   新入场在通道**上方**，而这条判据是「low <= 通道下沿」——它会与正常回调
    #:   直接冲突，静默拦掉大批单。要开必须单独测过再开，不许沿用旧默认。
    weak_filter: bool = False
    #: ★★ 2026-12-14：是否允许探测做空方向（side="down"）。
    #:
    #:   本模块是**双向**形态，默认 True = 两个方向都能识别（研究/回测沿用旧行为，
    #:   既有测试与回测脚本逐位不变）。
    #:   生产上的「15m回调通道多」（chan_pb_long）是**只做多**策略：它的
    #:   production_params() 把本字段置 False，于是任何一次
    #:   `detect(..., side="down", ...)` 都会**当场抛 ValueError**，
    #:   而不是安静地吐出一批空单。
    #:
    #:   ★ 为什么抛异常而不是返回空列表：返回空列表时，一个把方向写反的调用点
    #:     看起来只是「这段时间没信号」—— 那是本项目反复吃亏的静默失效。
    #:     方向搞反是**代码错**，必须响。
    allow_short: bool = True

    def __post_init__(self) -> None:
        if self.interval != "15m":
            raise ValueError("MPIN 只在 15m 上定义：%r" % (self.interval,))
        if self.ttl < 1:
            raise ValueError("ttl 必须 >= 1")
        if not (0.0 < self.wick_shadow_pct <= 1.0):
            raise ValueError("wick_shadow_pct 必须在 (0,1]")
        if self.entry_atr_mult < 0:
            raise ValueError("挂单倍数不得为负（0 = 直接挂通道线）")
        if self.stop_range_n < 1:
            raise ValueError("stop_range_n 必须 >= 1")
        if self.pin_count_trigger < 1:
            raise ValueError("pin_count_trigger 必须 >= 1")
        if self.break_confirm_bars < 1:
            raise ValueError("break_confirm_bars 必须 >= 1")
        # ★ 确认窗口：时间量优先；退回根数（deprecated）时必须 >= 1 根。
        #   两个都是 None/0 = 没有窗口 = 扫描到数据末尾才算「没确认」，
        #   那等于把「没确认」和「还没确认」混成一个 —— 必须拒绝。
        if self.confirm_window_h is not None and float(self.confirm_window_h) <= 0:
            raise ValueError("confirm_window_h 必须 > 0（小时）")
        if self.confirm_window_h is None and int(self.confirm_bars) < 1:
            raise ValueError(
                "confirm_window_h 为 None 时 confirm_bars 必须 >= 1（deprecated 分支）")


@dataclass(frozen=True)
class MpinSignal:
    """一笔候选。索引都在传入的 bars 序列里；另带绝对时间戳供落库/反推年龄。"""

    kind: str
    side: str
    #: ★ 以下三个是 **15m 下标**，仅研究/落库可见。
    #:   **禁止**用它们做生产判定（「第几根」在两条网格上是两个时间量，
    #:   生产判定一律用下面的 `*_ts` 时间戳）。
    wick_i: int
    confirm_i: int
    fill_i: int
    fill_ts: int
    entry: float
    stop: float
    entry_line: float
    e144: float
    e169: float
    stop_src: str
    risk_pct: float
    gap_pct: float
    weak_blocked: bool = False
    #: ★★ 时间戳（毫秒，UTC）。生产链路（plan_source / thesis）**只许**读这几个。
    #:   `wick_ts`        = 针那根（15m）的开盘时刻
    #:   `confirm_bar_ts` = 确认那根（5m）的**开盘**时刻；降级时是 15m 那根的开盘
    #:   `confirm_ts`     = 确认那根（5m）的**收盘**时刻 = 事件时刻（挂单从此之后才有效）
    #:   `bucket_ts`      = 确认事件所在的 **15m 桶**的开盘时刻 = 下单锚点那根
    #:   `confirm_fine`   = True 表示这次确认真的跑在 5m 网格上
    #:                      （False = 没有 5m 数据，退回 15m 的降级路径，已计数）
    #:
    #:   ★ 默认值 0 不是「可以不管」：0 表示**构造方没给时间戳**。生产侧
    #:     `plan_source` 会因此**拒绝产单并计数**（`invalid_bucket_ts`），
    #:     而不是偷偷退回用下标推时间 —— 那是「同一字段两个下标空间」的入口。
    wick_ts: int = 0
    confirm_bar_ts: int = 0
    confirm_ts: int = 0
    bucket_ts: int = 0
    confirm_fine: bool = False
    #: ★★ 待成交候选（2026-12-16）：这一条**还没有成交**，它是「锚点桶收盘那一刻
    #:   就该挂出去的单」，不是一笔已实现的成交。
    #:
    #:   为什么必须是一个**独立字段**、而不是拿 fill_i / fill_ts 表达：
    #:     ① `fill_i = -1` / `fill_ts = 0` 是「没有成交」，但 -1 与 0 也正是
    #:        「构造方没填」的形状 —— 只看它们分不清「待成交」和「忘了填」；
    #:     ② 绝不许伪造一个 fill_i（比如填 ci + 1 当占位）：那会让「成交根」
    #:        这个本该到成交才知道的事实，在挂单那一刻就变成常量，
    #:        而下游（thesis 的锚点闸 / 回放 / 诊断）会把它当真值用。
    #:   pending=True 恒伴随 fill_i == -1 且 fill_ts == 0，`evidence()` 里留痕。
    pending: bool = False

    @property
    def is_long(self) -> bool:
        return self.side == SIDE_UP

    @property
    def direction(self) -> str:
        """给 pending_plan.Plan 用的方向字面量。"""
        return "long" if self.is_long else "short"

    @property
    def band_hi(self) -> float:
        """通道上沿（= e144 与 e169 的较高者）。"""
        return self.e144 if self.e144 > self.e169 else self.e169

    @property
    def band_lo(self) -> float:
        """通道下沿（= e144 与 e169 的较低者）。"""
        return self.e169 if self.e144 > self.e169 else self.e144

    @property
    def invalid_price(self) -> float:
        """通道失效线：做多看**下沿**，做空看**上沿**（文档 §1.6 ②）。

        ★ 用 min/max 而不是「做多恒取 e169」：两线在转换期会交叉，
          硬编码哪一条会在交叉那天静默判反方向。方向错误是本轮踩过的坑，
          所以抽成属性，任何地方都不许再自己写一遍三元表达式。
        """
        return self.band_lo if self.is_long else self.band_hi

    def invalidated_by(self, close: float) -> bool:
        """给定收盘价，判断这笔是否已通道失效。"""
        return close < self.invalid_price if self.is_long else close > self.invalid_price

    def evidence(self, extra: Optional[dict] = None) -> Dict[str, object]:
        """给 Plan.evidence 的稳定快照（键名是观测面/测试的契约，别随手改）。"""
        ev: Dict[str, object] = {
            "kind": self.kind,
            "side": self.side,
            "wick_i": self.wick_i,
            "confirm_i": self.confirm_i,
            "fill_i": self.fill_i,
            "fill_ts": self.fill_ts,
            # ★ 时间戳进 evidence：前端/回放/诊断都以它为准，下标只是旁证。
            "wick_ts": self.wick_ts,
            "confirm_bar_ts": self.confirm_bar_ts,
            "confirm_ts": self.confirm_ts,
            "bucket_ts": self.bucket_ts,
            "confirm_fine": bool(self.confirm_fine),
            # ★ 待成交标记进 evidence：观测面必须能区分「已成交」与「挂单中」，
            #   否则「每轮 0 单」和「每轮都在等成交」在日志上长得一模一样。
            "pending": bool(self.pending),
            "entry_line": round(self.entry_line, 4),
            "entry": round(self.entry, 4),
            "stop": round(self.stop, 4),
            "e144": round(self.e144, 4),
            "e169": round(self.e169, 4),
            "stop_src": self.stop_src,
            "risk_pct": round(self.risk_pct, 4),
            "gap_pct": round(self.gap_pct, 4),
            "weak_blocked": bool(self.weak_blocked),
        }
        if extra:
            ev.update(extra)
        return ev


# ---------------------------------------------------------------- 指标

class MpinSeries:
    """一次性算好的指标序列（按传入 bars 的下标对齐；None 表示预热不足）。"""

    __slots__ = ("n", "closes", "e20", "e50", "e144", "e169",
                 "atr", "avg_atr", "wick_pts", "bars")

    def __init__(self, n, closes, e20, e50, e144, e169, atr,
                 avg_atr, wick_pts, bars=None):
        #: 原始 K 线引用：挂单/止损要按「近 N 根振幅」取最小/最大值，
        #: 那两件事只能从 bars 读，不能从 ATR 均值反推。
        self.bars = bars
        self.n = n
        self.closes = closes
        self.e20 = e20
        self.e50 = e50
        self.e144 = e144
        self.e169 = e169
        self.atr = atr
        self.avg_atr = avg_atr
        self.wick_pts = wick_pts

    @classmethod
    def build(cls, bars: Sequence[Bar], params: MpinParams = MpinParams()) -> "MpinSeries":
        n = len(bars)
        closes = [float(b.c) for b in bars]
        e20 = ema(closes, 20)
        e50 = ema(closes, 50)
        e144 = ema(closes, 144)
        e169 = ema(closes, 169)
        atr = atr_series(list(bars), 14)
        avg_atr = _rolling_mean(atr, params.avg_atr_n)
        # 注：不再维护 max_atr 序列。止损用的是**原始 high-low** 的滚动最大，
        # 那个必须从 bars 直接取（ATR 是 14 根均值，会低估波动）。
        wick_pts = _rolling_median(atr, params.wick_window, params.warmup)
        return cls(n, closes, e20, e50, e144, e169, atr, avg_atr, wick_pts,
                   bars=list(bars))

    def ready(self, i: int, params: MpinParams) -> bool:
        if i < params.warmup or i >= self.n:
            return False
        for v in (self.e20[i], self.e50[i], self.e144[i], self.e169[i]):
            if v is None:
                return False
        if i - 1 < 0 or self.avg_atr[i - 1] is None:
            return False
        return True


def _rolling_mean(vals: Sequence[Optional[float]], k: int) -> List[Optional[float]]:
    out: List[Optional[float]] = [None] * len(vals)
    if k < 1:
        return out
    for i in range(k - 1, len(vals)):
        seg = vals[i - k + 1:i + 1]
        if any(x is None for x in seg):
            continue
        out[i] = sum(seg) / float(k)
    return out


def _rolling_max(vals: Sequence[Optional[float]], k: int) -> List[Optional[float]]:
    out: List[Optional[float]] = [None] * len(vals)
    if k < 1:
        return out
    for i in range(k - 1, len(vals)):
        seg = vals[i - k + 1:i + 1]
        if any(x is None for x in seg):
            continue
        out[i] = max(seg)
    return out


def _rolling_median(vals: Sequence[Optional[float]], k: int,
                    warmup: int) -> List[Optional[float]]:
    """因果滚动中位数（影线阈值基准）。

    out[i] = median(vals[i-k+1 .. i])，只用到第 i 根为止的数据。
    预热不足 k 根时为 None（配合 warmup 一起用）。

    ★ 为什么不用全样本中位数：那是拿未来样本校准阈值（轻度前视），
      且生产端只传 600 根，与回测 74082 根算出的中位数必然不同 ——
      同一份规格两个数，正是本项目反复吃的亏。
    """
    import bisect

    out: List[Optional[float]] = [None] * len(vals)
    win: List[float] = []
    for i, v in enumerate(vals):
        if v is not None:
            bisect.insort(win, float(v))
        drop = i - k
        if drop >= 0:
            old = vals[drop]
            if old is not None:
                pos = bisect.bisect_left(win, float(old))
                if pos < len(win) and win[pos] == float(old):
                    win.pop(pos)
        if i >= warmup and win:
            m = len(win)
            mid = m // 2
            val = win[mid] if m % 2 else (win[mid - 1] + win[mid]) / 2.0
            out[i] = val
    return out


def _median_atr(bars: Sequence[Bar], warmup: int = 200) -> float:
    """影线长度的基准：预热之后全部 ATR 的中位数。

    ★ 故意不用「滚动中位数」：滚动窗会让阈值变成随时间漂移的量，回测更好看，
      实盘却引入一个未经验证的时变参数。文档 §1.2 写的也是单一 median。
    """
    atr = atr_series(list(bars), 14)
    vals = [x for x in atr[warmup:] if x]
    if not vals:
        vals = [x for x in atr if x]
    return float(median(vals)) if vals else 0.0


# ---------------------------------------------------------------- 识别

def regime_ok(series: MpinSeries, i: int, side: str) -> bool:
    """★★ 2026-12-14 用户重定：**ema20 与 ema50 站上通道 = 上涨**，跌下 = 下跌。

    用户原话：
      「趋势闸可以改一下，改成 ema20/50 穿透 ema144 和 ema169 通道且在通道之上
        就是上涨，否则之下就是下跌」
      「新策略也不是强趋势，就是 ema20、50 站上通道或者跌下通道」

    ★ 与旧口径的区别：旧的「0 < (ema20-ema50)/close <= 1.0%」要求**两线贴合**
      （弱趋势）；新的是「两条快线整组在通道之上／之下」，与两条快线谁高谁低无关
      —— 用户明确说了「不是强趋势」，所以这里不做 e20 与 e50 的比较。
    ★ 用 band 的上下沿（min/max），不硬编码 e144/e169：两线交叉那天不会判反。
    """
    e20 = series.e20[i]
    e50 = series.e50[i]
    e144 = series.e144[i]
    e169 = series.e169[i]
    if e20 is None or e50 is None or e144 is None or e169 is None:
        return False
    hi = e144 if e144 > e169 else e169
    lo = e169 if e144 > e169 else e144
    if side == SIDE_UP:
        return e20 > hi and e50 > hi
    return e20 < lo and e50 < lo


def _wick_key(bars: Sequence[Bar], i: int, wick_pts: float, shadow_pct: float,
              side: str) -> Optional[float]:
    """§1.2 影线识别。返回确认用的 key（做多用当根最高价，做空用当根最低价）。

    ★ 方向：side=up 要求**上影**占优；side=down 要求**下影**占优。与文档 §1.2 的
      字面写法相反，理由见模块 docstring（数据判定，t=-1.40 vs +3.24）。
    """
    b = bars[i]
    rng = b.h - b.l
    if rng <= 0:
        return None
    ups = b.h - max(b.o, b.c)
    dns = min(b.o, b.c) - b.l
    if side == SIDE_UP:
        if ups >= wick_pts and ups / rng >= shadow_pct and ups >= dns:
            return b.h
        return None
    if dns >= wick_pts and dns / rng >= shadow_pct and dns >= ups:
        return b.l
    return None


@dataclass(frozen=True)
class ConfirmHit:
    """一次「针被越过」的确认事件。**全部是时间戳**（毫秒），没有下标。

    ★ 为什么这里不返回 15m 下标：确认落在 5m 网格上之后，「确认根」是 5m 的，
      而下游（通道、止损、成交）都是 15m 的。同一个 `confirm_i` 字段如果一会儿
      是 5m 下标、一会儿是 15m 下标，就是本仓反复吃亏的「同一字段两个下标空间」。
      所以事件本身只谈时间；下标由 `arm_i` 单独给出（**仅研究可见**）。

    Attributes:
        confirm_ts: 确认那根 K 的**收盘**时刻 = 事件时刻（毫秒）。挂单只能从这之后生效。
        bar_ts: 确认那根自己的**开盘**时刻（毫秒）。
        bucket_ts: 它落在的那个 **15m 桶**的开盘时刻 = **下单锚点**那根 15m。
            通道（e144/e169）只允许用 `bucket_ts - 15m` 及更早的已收盘 15m
            算出来的值 —— 桶自己那一根在确认时刻可能还没收盘。
        arm_i: `bucket_ts` 在传入的 15m bars 里的下标（研究/落库可见，
            **禁止**用于生产判定；生产只看上面的时间戳）。
        fine_i: 确认那根在 5m 序列里的下标；-1 = 确认跑在 15m 网格上（降级）。
        used_fine: 是否真的跑在 5m 网格上。
    """

    confirm_ts: int
    bar_ts: int
    bucket_ts: int
    arm_i: int
    fine_i: int
    used_fine: bool


def confirm_window_ms(params: MpinParams, bar_ms: int) -> int:
    """确认窗口（毫秒）。**唯一**的口径换算点。

    ★ 时间是参数、根数是推导值：`confirm_window_h × 3600_000`。
      `confirm_bars`（根数）只作为 **deprecated** 的兼容分支：只有当
      `confirm_window_h is None` 时才按「bar_ms 的根数」解释。
    ★ 为什么这里是唯一的换算点：15m 网格要 48 根、5m 网格要 144 根，两个数字
      写死在任何调用点，就必然有一天只改了一处（而它不报错，只是少 9 条信号）。
    """
    if params.confirm_window_h is not None:
        return int(round(float(params.confirm_window_h) * 3_600_000))
    return int(params.confirm_bars) * int(bar_ms)


def _confirm_index(bars: Sequence[Bar], i: int, key: float, side: str,
                   params: MpinParams = MpinParams(),
                   fine5: Optional[Sequence[Bar]] = None,
                   fine_ts: Optional[Sequence[int]] = None,
                   drop: Optional[Dict[str, int]] = None,
                   bar_ts_arr: Optional[Sequence[int]] = None,
                   ) -> Optional[ConfirmHit]:
    """§1.3 确认：针之后、窗口之内，**第一根**越过针尖的 K —— 在 **5m** 网格上找。

    判据与 15m 版**逐字相同**（做多 `bar.h > key`，做空 `bar.l < key`），
    换的只是**观测网格**：确认是一个事件，事件用 15m 网格观测会在 0~15 分钟
    之间引入一个没有依据的盲区（见模块 docstring）。

    窗口（两条网格同一物理长度）：
        确认那根的**开盘时刻** ∈ [针根收盘, 针根收盘 + window_ms)
        · 15m：48 根（12 小时）—— 与改造前 `range(i+1, i+1+confirm_bars)` 逐位一致
        · 5m ：144 根（12 小时）
    因果边界（两条都只用**已收盘**的 K）：
        · 15m：k >= i + 1（针那根自己不许用）
        · 5m ：开盘 >= 针根**收盘**（针那根内部的 3 根 5m 一律不看 —— 它们即使
          high 超过针尖也不算：那属于「针自己的毛刺」，不是「针被吞没」。
          实测它们也不可能超过针尖，但**不许靠这个巧合当防线**）

    Args:
        bars: 15m 序列（研究/生产都是已收盘的）。
        i: 针那根在 `bars` 里的下标。
        key: 针尖（做多为针根 high，做空为针根 low）。
        params: 窗口口径（`confirm_window_h`）。
        fine5 / fine_ts: 已收盘的 5m 序列及其 ts 列表。给 None = 降级到 15m，
            并**计数**（`REJECT_CONFIRM_FALLBACK_15M`），绝不静默。
        drop: 计数容器（生产由 plan_source 传进来汇总成统计）。
        bar_ts_arr: 预排序的 15m ts 列表（可选，避免每个针都重建一次）。

    Returns:
        `ConfirmHit`（全是时间戳）或 None（窗口内没被越过）。
    """
    n = len(bars)
    wick_close = int(bars[i].ts) + BAR_MS_15M
    win_ms = confirm_window_ms(params, BAR_MS_15M)
    #: 15m 桶宽。确认事件按它归档到「下单锚点那根 15m」。
    hit_confirm_ts = 0
    hit_bar_ts = 0
    fine_i = -1
    used_fine = False

    if fine5 is not None and len(fine5) > 0:
        # ---- 5m 网格 ----
        ts5 = list(fine_ts) if fine_ts is not None else [int(b.ts) for b in fine5]
        # 只收「针根收盘之后」开出的 5m：起点用 bisect，不靠自觉。
        lo = bisect.bisect_left(ts5, wick_close)
        for j in range(lo, len(fine5)):
            b = fine5[j]
            bts = int(b.ts)
            if bts >= wick_close + win_ms:
                break                      # 出窗口 = 超时，不算确认
            if side == SIDE_UP and b.h > key:
                hit_confirm_ts, hit_bar_ts, fine_i = bts + FINE_MS[5], bts, j
                used_fine = True
                break
            if side == SIDE_DOWN and b.l < key:
                hit_confirm_ts, hit_bar_ts, fine_i = bts + FINE_MS[5], bts, j
                used_fine = True
                break
        if not used_fine:
            # ★★ 有 5m 数据时**只**在 5m 上判：窗口内没越过针尖 = 没确认。
            #   绝不许「5m 没找到再回 15m 找一遍」——
            #   那会把降级路径变成一条**隐形的第二判据**（5m 数据有缺口时，
            #   15m 会替它确认），而这种失效在日志里看不出来。
            #   与改造前逐位一致也依赖这条：5m 的窗口与 15m 等长，
            #   所以「5m 找不到」⇔「15m 也找不到」。
            return None
        bucket = _bucket_of_bar_ts(hit_bar_ts)
        return ConfirmHit(
            confirm_ts=int(hit_confirm_ts), bar_ts=int(hit_bar_ts),
            bucket_ts=int(bucket),
            arm_i=_bar_index_of(bars, bucket, i), fine_i=int(fine_i),
            used_fine=True)
    # ---- 降级：15m 网格（deprecated 口径，必须留痕）----
    if drop is not None:
        drop[REJECT_CONFIRM_FALLBACK_15M] = drop.get(REJECT_CONFIRM_FALLBACK_15M, 0) + 1
    for k in range(i + 1, n):
        kts = int(bars[k].ts)
        if kts >= wick_close + win_ms:
            break                          # 出窗口（= 原来 min(i+1+confirm_bars, n)）
        if side == SIDE_UP and bars[k].h > key:
            hit_confirm_ts, hit_bar_ts = kts + BAR_MS_15M, kts
            return ConfirmHit(
                confirm_ts=int(hit_confirm_ts), bar_ts=int(hit_bar_ts),
                bucket_ts=int(kts),
                arm_i=int(k), fine_i=-1, used_fine=False)
        if side == SIDE_DOWN and bars[k].l < key:
            hit_confirm_ts, hit_bar_ts = kts + BAR_MS_15M, kts
            return ConfirmHit(
                confirm_ts=int(hit_confirm_ts), bar_ts=int(hit_bar_ts),
                bucket_ts=int(kts),
                arm_i=int(k), fine_i=-1, used_fine=False)
    return None


def _bucket_of_bar_ts(ts: int) -> int:
    """某根 K 的开盘时刻落在哪个 **15m 桶**（按开盘时刻对齐）。

    ★ 为什么要单独一个函数：确认落在 5m 网格上之后，「确认那根」与「下单锚点
      那根 15m」是两个不同的东西（前者在后者内部）。这个换算如果散落在调用点，
      迟早有人写成 `ts - ts % 900000` 的变体（比如对**收盘**取整，那会跨桶）。
    ★ 参数是**开盘时刻**。对收盘取整会得到下一个桶：15:00 收盘的 5m（= 14:55 开）
      属于 14:45 桶，而 15:00 % 15m == 0 会把「15:00 收盘」算成 15:00 桶 —— 差一根。
    """
    return int(ts) - (int(ts) % BAR_MS_15M)


def crash_ok(bars: Sequence[Bar], i: int, params: MpinParams) -> bool:
    """★★ 急跌闸（2026-12-14 用户新增）。

    用户原话：「近3根15m的K线的其中任意连续2根叠加振幅大于近20根15m的K的
    最大单根振幅，意思是急跌下来的，不是慢慢跌下来的！」

    判据（全部只用 <= i 的已收盘数据）：
        max over 任意连续2根 (rng[j] + rng[j+1]) for j in [i-2, i-1]
            > max rng over 近 range_lookback 根
    其中 rng = high − low。

    ★ 为什么要它：缓慢阴跌是趋势正常推进，急跌才是「砸出坑」；只有后者才谈得上
      在下面挂限价单接。这也正好解释了之前 88% 被止损 —— 没有这道闸时，
      慢慢跌下来的行情也照挂，价格当然继续跌。
    """
    if int(params.burst_bars) < int(params.burst_pair):
        return True                      # 关闭急跌闸（回测对照用）
    lo = max(0, i - int(params.burst_bars) + 1)
    if i - lo + 1 < int(params.burst_pair):
        return False
    rng = [float(bars[j].h) - float(bars[j].l) for j in range(lo, i + 1)]
    pair_max = 0.0
    for k in range(len(rng) - int(params.burst_pair) + 1):
        s = sum(rng[k:k + int(params.burst_pair)])
        if s > pair_max:
            pair_max = s
    base_lo = max(0, i - int(params.range_lookback) + 1)
    base = [float(bars[j].h) - float(bars[j].l) for j in range(base_lo, i + 1)]
    if not base:
        return False
    return pair_max > float(params.crash_mult) * max(base)

def entry_line_at(series: MpinSeries, k: int, side: str, params: MpinParams,
                  bars: Optional[Sequence[Bar]] = None) -> Optional[float]:
    """§1.4 挂单价：**ema144（做空 ema169） + 近 range_lookback 根最小振幅**。

    k 是准备成交的那一根；通道与振幅都只取到 k-1 为止（切片 bars[..k]），
    k 是准备成交的那一根；订单在第 k 根开盘前已在簿上，没有未来数据。

    ★★ 2026-12-14 用户改口径：偏移量从「14 根 ATR 的均值」改成
      「近 range_lookback 根的**最小振幅**（high-low 的最小值）」——
      用最平静那根 K 线的波幅当挂单外扩距离，挂得更贴近通道。
    """
    if k - 1 < 0:
        return None
    if bars is None:
        bars = series.bars
    e144 = series.e144[k - 1]
    e169 = series.e169[k - 1]
    if e144 is None or e169 is None:
        return None
    # ★★ 2026-12-14 用户改口径：挂单偏移 = 近 range_lookback 根的**最小振幅**。
    seg = bars[max(0, k - int(params.range_lookback)):k]
    if not seg:
        return None
    min_rng = min(float(b.h) - float(b.l) for b in seg)
    mode = str(params.entry_mode)
    if mode in ("band60", "band40"):
        hi = e144 if e144 > e169 else e169
        lo = e169 if e144 > e169 else e144
        frac = 0.60 if mode == "band60" else 0.40
        return lo + (hi - lo) * frac
    if side == SIDE_UP:
        return e144 + params.entry_atr_mult * min_rng
    return e169 - params.entry_atr_mult * min_rng


def _fill_scan(bars: Sequence[Bar], series: MpinSeries, ci: int, side: str,
               params: MpinParams,
               armed_ts: Optional[int] = None) -> Optional[Tuple[int, float, float]]:
    """§1.4 成交扫描：**下单锚点那根之后**的 ttl 根里，触及挂单价即成交。

    返回 (fill_i, entry, entry_line)。

    ★★ 2026-12-15：扫描起点从 `ci` 改成 **`ci + 1`**，判据改用
      `thesis.fill_allowed()`（成交判定的**唯一实现**，本函数不再自写一份）。

      挂单在确认根**收盘之后**才存在，所以确认根那一根自己的 h/l 属于过去。
      原来从 `ci` 起扫 = 拿收盘之后才知道的挂单价去成交收盘之前的价格，
      这是**前视**。它与 `plan_source._chan_pb_plans` 里那条
      `fill_i != ci -> 丢弃` 是**同一对**前视的两半，必须同时改：
        · 只改这里（plan_source 判据留着）→ 每轮都 `fill_not_confirm` → 0 条；
        · 只改 plan_source（这里从 ci 扫）→ 判据本来就永不命中，等于没改。

      `thesis.fill_anchor_ok()` 要求 `bar_ts > armed_ts`（严格大于）。

    ★★ 2026-12-15（确认改到 5m 网格）：参数 `ci` 的含义收窄为
      **「下单锚点那根 15m」的下标**（= 确认事件所在的那个 15m 桶），
      不再是「确认的那一根 5m」。原因：生产侧 ARMED 的粒度**仍然是 15m**
      （`thesis.run` 只在粗周期收盘挂单），所以「能成交的第一根」永远是
      锚点桶之后那一根 —— 研究必须与生产同口径。

      `armed_ts` 默认取锚点那根的**开盘时刻**（历史口径，逐位不变）。
      调用方传 **5m 确认收盘时刻**时：`j >= ci + 1` 的每一根都满足
      `bar_ts > armed_ts`（`ts[ci+1] > ts[ci] >= 确认收盘`），两道闸仍然互为
      复核 —— 起点闸挡掉锚点桶，时间闸挡掉确认时刻及更早。改坏任何一道，
      `test_scan_never_asks_about_confirm_bar` / `test_scan_skips_confirm_bar`
      至少一条会红。

    ★ 成交价由 params.fill_at_limit_price 决定：
      True（默认）= 一律按**挂单价 line** 成交 —— 限价单不会比自己的挂单价更好，
                    这是守约假设，也是实盘口径。
      False        = 跳空按 open 成交 —— 旧假设，**乐观**：做多时 open 低于 line
                    等于白拿便宜价，会造出「成交价恰为该时段最低点」的假右尾。
                    这个价现在由 `thesis.fill_allowed()` 给（唯一口径），
                    本函数不再自己写一份 min/max 判据。
    """
    # ★ `thesis` 只能**函数内**导入：它 import 了 `chan_pb_long`，而
    #   `chan_pb_long` 又 import 本模块 —— 模块级导入会成环。
    from . import thesis as T

    n = len(bars)
    if ci < 0 or ci >= n:
        return None
    if armed_ts is None:
        armed_ts = int(bars[ci].ts)
    t_side = T.side_of_direction(side)
    for j in range(ci + 1, min(ci + params.ttl, n)):
        # ★★ 每根收盘**撤单重挂**：挂单价用 j-1 根的 ema144 重新算（用户 2026-12-14 要求）。
        #   不重挂的后果：ema144 一路上行，20 根之后那条线已经跑到通道下方，
        #   早就不是买点了，却还挂在簿上等着成交。
        line = entry_line_at(series, j, side, params, bars)
        if line is None:
            continue
        if params.require_valid_buy_point and str(params.entry_mode) == "ema144":
            # 买点必须仍然在通道之内/之上（做多）：ema144 掉到通道下沿以下
            # 说明趋势前提已破，此时那条线不再是「回踩买点」，直接作废。
            pe144 = series.e144[j - 1] if j - 1 >= 0 else None
            pe169 = series.e169[j - 1] if j - 1 >= 0 else None
            if pe144 is None or pe169 is None:
                continue
            blo = pe169 if pe144 > pe169 else pe144
            bhi = pe144 if pe144 > pe169 else pe169
            if side == SIDE_UP and line < blo:
                continue
            if side == SIDE_DOWN and line > bhi:
                continue
        b = bars[j]
        # ★ 成交判据 = `thesis.fill_allowed()`：① 锚点闸 ② 方向触发 ③ 跳空成交价。
        px = T.fill_allowed(t_side, T.ORDER_LIMIT, line, armed_ts,
                            int(b.ts), float(b.o), float(b.h), float(b.l))
        if px is None:
            continue
        return j, (line if params.fill_at_limit_price else px), line
    return None


def prev_pin_extreme(bars: Sequence[Bar], from_i: int, to_i: int,
                     side: str) -> Optional[float]:
    """「上一次买点附近的最低值极值」（做空取最高值）。

    用户 2026-12-14 原话：第二次买入的止损要在「0.21% 和第一次买点附近的最低值
    极值之间取远的」。所以第二次入场时把这一段 [上一根针, 上一次成交根] 的极值
    传进 resolve_stop。
    """
    lo = max(0, min(int(from_i), int(to_i)))
    hi = min(len(bars) - 1, max(int(from_i), int(to_i)))
    if hi < lo:
        return None
    seg = bars[lo:hi + 1]
    if not seg:
        return None
    return (min(float(b.l) for b in seg) if side == SIDE_UP
            else max(float(b.h) for b in seg))


def resolve_stop(entry: float, side: str, max_atr_prev: Optional[float],
                 prev_extreme: Optional[float] = None,
                 channel_level: Optional[float] = None) -> Tuple[float, str]:
    """§1.5 止损距离 = 候选里**最远**的那个（只会推远，绝不收紧），**没有下限**。

    候选（全部是「跌到这里我就错了」的结构语义）：

      · `atr`         近 stop_range_n 根里**单根 high−low 振幅最大**那根的距离
      · `prev_extreme` 上一次买点附近的极值（第二笔及以后，用户 2026-12-14 口径）
      · `channel`     通道下沿再往外让 buffer×ATR

    ★★ 2026-12-14 用户裁决：**这个函数没有下限兜底**。

      它曾有一个「最小止损」参数（研究期 0.21%，后一度统一成 0.8%）。
      那个下限把 0.21%~0.79% 的结构止损**全部顶平**，于是每笔止损恒等于
      0.8%、杠杆恒等于 20%/0.8% = 25x —— 杠杆退化成常数，风险定仓失去逐笔
      变化。用户原话：

          「20%÷0.8% 是什么鬼？25x 一看就是错的，风险定杠杆去哪儿了？」
          「我就是要风险定仓的」「杠杆是算出来的结果」
          「没有安全天花板一说，永远只有单笔最大风险一说」

      删掉之后：波动小 -> 止损窄 -> 杠杆高；波动大 -> 止损宽 -> 杠杆低。

    ★ 为什么取远的：这几个价位的语义都是「跌到这里我就错了」。
      取近的那个等于在「还没错」的位置被打掉 —— 用结构位换了噪音位。
    ★ 单笔风险固定：qty = 固定风险金额 / 止损距离，所以止损被推远时
      仓位自动变小，**风险金额不变**，不是风险变大。
    ★ 没有任何候选（数据病态：窗口里全是 h==l 的平 bar）时抛 `ValueError`：
      止损距离 0 =「入场价即止损价」，那不是一笔可交易的信号。**不许退回
      某个下限** —— 退回下限正是这次被删掉的形状。

    Raises:
        ValueError: 三个候选都拿不到正的止损距离。
    """
    dist, src = 0.0, "none"
    if max_atr_prev is not None and float(max_atr_prev) > dist:
        dist, src = float(max_atr_prev), "atr"
    if prev_extreme is not None:
        d2 = ((entry - float(prev_extreme)) if side == SIDE_UP
              else (float(prev_extreme) - entry))
        if d2 > dist:
            dist, src = float(d2), "prev_extreme"
    if channel_level is not None:
        d3 = ((entry - float(channel_level)) if side == SIDE_UP
              else (float(channel_level) - entry))
        if d3 > dist:
            dist, src = float(d3), "channel"
    if dist <= 0:
        raise ValueError(
            "止损距离为 0：没有任何结构候选（atr_max=%r / prev_extreme=%r / "
            "channel=%r，entry=%r side=%r）—— 这不是可交易的信号，"
            "且系统里**没有**止损下限可以兜底（2026-12-14 用户裁决已删除）"
            % (max_atr_prev, prev_extreme, channel_level, entry, side))
    stop = entry - dist if side == SIDE_UP else entry + dist
    return stop, src


def weak_blocked(bars: Sequence[Bar], series: MpinSeries, ci: int, upto: int,
                 side: str) -> bool:
    """§1.7 弱化过滤器：先深踩一次，之后再踩一次浅线 -> 判弱，禁止开新仓。

        做多：low 曾 <= ema169（第一次深度回踩），此后 low 再 <= ema144 -> weak
        做空：high 曾 >= ema144，此后 high 再 >= ema169 -> weak

    ★ 逐根推进、只用当前及之前的数据；只看 [ci, upto] 这一段。
    ★ 只拦开新仓，已有持仓的出场规则完全不变。
    """
    for j in range(ci, min(upto, len(bars) - 1) + 1):
        e144 = series.e144[j]
        e169 = series.e169[j]
        if e144 is None or e169 is None:
            continue
        b = bars[j]
        deep_at = None
        if side == SIDE_UP:
            if b.l <= e169:
                deep_at = j
                break
        else:
            if b.h >= e144:
                deep_at = j
                break
    if deep_at is None:
        return False
    # 第二次：深踩之后，再碰一次「浅线」（做多 ema144 / 做空 ema169）
    for j in range(deep_at + 1, min(upto, len(bars) - 1) + 1):
        e144 = series.e144[j]
        e169 = series.e169[j]
        if e144 is None or e169 is None:
            continue
        b = bars[j]
        if side == SIDE_UP:
            if b.l <= e144:
                return True
        else:
            if b.h >= e169:
                return True
    return False


@dataclass(frozen=True)
class PrefillLevels:
    """★★ 「方案 A」：在**锚点桶收盘那一刻**就能算定的整套价位。

    为什么需要它（这是本次改动的核心缺口）：

        `detect()` 原来只在**成交之后**才吐信号（`_fill_scan` 返回 None 就丢弃），
        而生产侧 `plan_source` 只收「确认桶 == 最后一根已收盘 15m」的信号。
        两者互斥：成交根恒晚于锚点桶，所以「有成交」的那些信号永远不是 fresh ——
        生产每轮 0 单（实测 扫描 30 / 本根候选 0 / 非本根 30），而科研跑道照样能
        得到 47 笔成交。**机会没丢，丢的是「把单挂出去」这一步**。

    ★ 与「研究口径（方案 B）」的唯一差别就是**取值的时刻**：

        B（研究/现状）：止损看 `bars[fk - stop_range_n : fk]`、通道线看 e144/e169[fk]，
                        fk = **成交根** —— 挂单那一刻还不知道 fk。
        A（本类）：      同样的公式，但窗口右端换成 `ci + 1`（锚点桶的下一根，
                        也就是**最早可能成交的那一根**），通道线取 e144/e169[ci]。

    这个函数**只允许**在 `ci == len(bars) - 1` 时被调用（下面直接抛 ValueError）：
    那是「锚点桶已经收盘」的结构性保证 —— 只要遵守，`e144[ci]` 与 `bars[ci]` 就是
    **已收盘**的量，不存在读未收盘 15m 的可能。把闸做在函数入口而不是靠调用方自觉。

    Attributes:
        k: 准备成交的那一根（= ci + 1；与研究跑道 `_fill_scan` 的 j 起点同一根）。
        entry: 挂单价 = `entry_line_at(series, ci + 1, ...)`（band60 / ema144）。
        stop: `resolve_stop()` 的结论（atr / prev_extreme / channel 三者取远）。
        band_lo / band_hi: 锚点桶收盘时的通道下沿 / 上沿（`invalid_price` 的原料）。
    """

    k: int
    entry: float
    stop: float
    stop_src: str
    prev_max: Optional[float]
    prev_extreme: Optional[float]
    channel_level: Optional[float]
    e144: float
    e169: float
    band_lo: float
    band_hi: float
    risk_pct: float

    @property
    def invalid_price(self) -> float:
        """通道失效线（做多看下沿、做空看上沿）—— 与 `MpinSignal.invalid_price` 同义。

        ★ 这里**不按方向写三元表达式**的判据只有一处实现：
          `MpinSignal.invalid_price` 用 min/max 抽出来，这里同样用 band_lo/band_hi，
          两边构造自同一对 e144/e169，所以方向口径不会分叉。
        """
        return self.band_lo


def prefill_levels(bars: Sequence[Bar], series: MpinSeries, ci: int, side: str,
                   params: MpinParams = MpinParams(),
                   last_wick_i: int = -1, last_fill_i: int = -1,
                   ) -> Optional[PrefillLevels]:
    """锚点桶收盘时算定「方案 A」的整套价位（见 `PrefillLevels`）。

    Args:
        bars: 15m 序列，**必须截断到锚点桶为止**（`ci == len(bars) - 1`）。
        series: 与 bars 对齐的指标序列（同一段 bars 上 build 的）。
        ci: 下单锚点那根 15m 的下标（= 确认事件所在的桶；对生产就是最后一根）。
        side: 方向。
        params: 参数（stop_range_n / stop_channel_buffer / entry_mode ...）。
        last_wick_i / last_fill_i: 上一次成交的针/成交根（第二次买入的止损要
            与「上一次买点附近的极值」取远）。没有上一次就传 -1。

    Returns:
        `PrefillLevels`；预热不足 / 算不出挂单价时返回 None（调用方必须计数，
        不许静默当成「没有信号」）。

    Raises:
        ValueError: `ci` 不是最后一根（= 有未收盘的 15m 在序列里）→ 拒绝计算。
            这是本次改动**不许前视**那道闸的落地位置。
    """
    if side not in (SIDE_UP, SIDE_DOWN):
        raise ValueError("side 只能是 up / down：%r" % (side,))
    n = len(bars)
    if ci != n - 1:
        raise ValueError(
            "prefill_levels 只允许在「锚点桶已收盘」时调用（ci=%d，len(bars)=%d）。"
            "ci 不是最后一根 ⇒ e144[ci] / bars[ci] 可能是**未收盘**的 15m，"
            "在挂单那一刻读它就是前视。" % (ci, n))
    k = ci + 1                       #: 最早可能成交的那一根（研究跑道 j 的起点）
    entry = entry_line_at(series, k, side, params, bars)
    if entry is None:
        return None
    _e144 = series.e144[ci]
    _e169 = series.e169[ci]
    if _e144 is None or _e169 is None:
        return None
    # ★★ 止损距离 = 近 stop_range_n 根的**最大**单根振幅（与研究口径同一条公式），
    #   窗口右端是 k（= 锚点桶的下一根），也就是「截至锚点收盘」的全部已收盘 K。
    _seg = bars[max(0, k - int(params.stop_range_n)):k]
    prev_max = max((float(b.h) - float(b.l)) for b in _seg) if _seg else None
    # ★ 第二次及以后的买点：与「上一次买点附近的极值」取远。
    #   ★ 研究口径的条件是 `fk - last_fill_i <= prev_extreme_max_gap`，这里用 k
    #     （= 最早可能的成交根）代替 fk —— A 不知道 fk，取最早的候选就是
    #     **最宽**的采纳条件；实测 47 笔里这一支一次都没赢过（stop_src 全为 atr），
    #     所以 A/B 的差别不来自这里。
    prev_ext = None
    if (last_wick_i >= 0 and last_fill_i >= 0
            and (k - last_fill_i) <= int(params.prev_extreme_max_gap)):
        _cand = prev_pin_extreme(bars, last_wick_i, last_fill_i, side)
        if _cand is not None and prev_max:
            _d = abs(float(entry) - float(_cand))
            if _d <= float(params.prev_extreme_max_atr) * float(prev_max):
                prev_ext = _cand
        elif _cand is not None:
            prev_ext = _cand
    # ★ 通道结构止损：锚点桶收盘时那两条线，再往外让 buffer×prev_max。
    _bhi = _e144 if _e144 > _e169 else _e169
    _blo = _e169 if _e144 > _e169 else _e144
    _buf = params.stop_channel_buffer * float(prev_max or 0.0)
    chan_level = (_blo - _buf) if side == SIDE_UP else (_bhi + _buf)
    try:
        stop, src = resolve_stop(entry, side, prev_max,
                                prev_extreme=prev_ext, channel_level=chan_level)
    except ValueError:
        # 止损距离 0（数据病态）不是「代码错」，是「这一根没有可交易的信号」。
        # ★ 不许在这里补一个下限 —— 那个概念已被 2026-12-14 用户裁决删除。
        return None
    return PrefillLevels(
        k=int(k), entry=float(entry), stop=float(stop), stop_src=str(src),
        prev_max=prev_max, prev_extreme=prev_ext, channel_level=chan_level,
        e144=float(_e144), e169=float(_e169),
        band_lo=float(_blo), band_hi=float(_bhi),
        risk_pct=abs(float(entry) - float(stop)) / float(entry) * 100.0)


def detect(bars: Sequence[Bar], side: str, params: MpinParams = MpinParams(),
           series: Optional[MpinSeries] = None,
           drop: Optional[Dict[str, int]] = None,
           fine5: Optional[Sequence[Bar]] = None) -> List[MpinSignal]:
    """识别一个方向的全部候选信号（按时间顺序）。

    ★★ 2026-12-14 用户重定（状态机，逐根、全部只用已收盘数据）：

        站上通道（ema20/50 整组在通道之上；做空镜像）→ 开始数针
        站上期间每**确认**一根插针 +1
        计数到 pin_count_trigger（3）→ 出单一次，计数清零
        快线回到通道之内 → 状态与计数一起重置

    用户原话：「站上就算，开始算针」。所以没有「站上之后还要再等 N 根」这道门槛 ——
    站上那一刻起，第一根插针就开始计数。

    ★ 出单后计数清零但**不强制退出状态**：同一段行情里再来 3 根针就是第二次买
      （加仓），这一次的止损要按「上一次买点附近的极值」取远的（见 resolve_stop）。
      这是用户 2026-12-14 那条二次买止损口径的落地位置。
    """
    if side not in (SIDE_UP, SIDE_DOWN):
        raise ValueError("side 只能是 up / down：%r" % (side,))
    # ★★ 2026-12-14：只做多策略（MpinParams.allow_short=False）被要求探测做空时
    #   必须**立刻抛**，而不是返回空列表 —— 空列表会让「方向写反」看起来像
    #   「这段时间没信号」，正是本仓库反复吃的静默失效。
    if side == SIDE_DOWN and not bool(params.allow_short):
        raise ValueError(
            "MpinParams.allow_short=False（只做多策略），拒绝探测 side='down'。")
    s = series if series is not None else MpinSeries.build(bars, params)
    n = min(s.n, len(bars))
    _f5ts = [int(b.ts) for b in fine5] if fine5 is not None else None
    #: 15m ts 列表：确认要把它「落在哪个桶」映射回下标（arm_i）。
    #: 预建一次 —— 每个针都会问一次，逐次重建 = O(n²)。
    _b15ts = [int(b.ts) for b in bars]
    out: List[MpinSignal] = []
    i = params.warmup
    in_regime = False
    count = 0
    last_wick_i = -1
    last_fill_i = -1
    while i < n:
        if not s.ready(i, params):
            if drop is not None:
                drop[REJECT_DATA] = drop.get(REJECT_DATA, 0) + 1
            i += 1
            continue
        if not regime_ok(s, i, side):
            in_regime = False
            count = 0
            i += 1
            continue
        if not in_regime:
            in_regime = True
            count = 0
            last_wick_i = -1
            last_fill_i = -1
        thr = s.wick_pts[i]
        if thr is None:
            if drop is not None:
                drop[REJECT_DATA] = drop.get(REJECT_DATA, 0) + 1
            i += 1
            continue
        key = _wick_key(bars, i, params.wick_atr_mult * thr, params.wick_shadow_pct, side)
        if key is None:
            if drop is not None:
                drop[REJECT_NO_WICK] = drop.get(REJECT_NO_WICK, 0) + 1
            i += 1
            continue
        # ★★ 确认在 **5m 网格**上评估（判据不变，只换观测网格；见模块 docstring）：
        #   它返回的是**时间戳**（事件时刻 / 确认那根的开盘 / 所在 15m 桶），
        #   15m 下标 `arm_i` 只是给研究与落库看的一个派生值。
        cfm = _confirm_index(bars, i, key, side, params,
                             fine5=fine5, fine_ts=_f5ts, drop=drop,
                             bar_ts_arr=_b15ts)
        if cfm is None:
            if drop is not None:
                drop[REJECT_NO_CONFIRM] = drop.get(REJECT_NO_CONFIRM, 0) + 1
            i += 1
            continue
        #: 下单锚点那根 15m 的下标（**研究/索引空间**；生产只看 `cfm.confirm_ts`）。
        ci = int(cfm.arm_i)
        # ★★ 急跌闸：只在「砸下来」的行情里挂单（用户 2026-12-14 新增）
        #   crash_tf="5m" 时改用最近 crash_win_5m 根 5m 判读（用户第二轮要求）
        if str(params.crash_tf) == "5m" and fine5 is not None:
            _ok = crash_ok_5m(fine5, int(bars[i].ts) + BAR_MS_15M, params, _f5ts)
        else:
            _ok = crash_ok(bars, i, params)
        if not _ok:
            if drop is not None:
                drop[REJECT_NO_CRASH] = drop.get(REJECT_NO_CRASH, 0) + 1
            i += 1
            continue
        count += 1
        if count < params.pin_count_trigger:
            # 还不到第 N 根针：从确认根之后继续找下一根（不重复数同一根）
            i = ci + 1
            continue
        # ★ 成交闸的锚点：传**确认那根 5m 的开盘时刻**，不是收盘。
        #   为什么不是收盘（这是个真的 off-by-one，值得写下来）：确认若落在桶内
        #   **最后一根** 5m 上，它的收盘 == 下一根 15m 的**开盘**，而
        #   `fill_anchor_ok` 要求 `bar_ts > armed_ts`（严格大于）—— 传收盘会把
        #   「第一根可交易 K」自己挡掉，成交被无理由推迟一整根 15m（实测有信号
        #   因此从 ci+1 退到 ci+2）。
        #   传开盘则：① 确认那根 5m 恒在锚点桶内部，永远不可能是成交根
        #   （成交根 >= 锚点桶 + 1）；② 15m 降级路径下开盘 == 锚点 15m 开盘，
        #   与改造前 `_fill_scan` 的默认锚点**逐位相同**（A/B 可逐条对齐）。
        #   「不许前视」另有一道独立保证：扫描起点就是锚点桶 + 1。
        hit = _fill_scan(bars, s, ci, side, params, armed_ts=int(cfm.bar_ts))
        if hit is None:
            if drop is not None:
                drop[REJECT_NO_FILL] = drop.get(REJECT_NO_FILL, 0) + 1
            # ★★ 2026-12-16：**还没成交不是错误**。
            #
            #   改造前这里只计数就丢弃，于是生产侧永远拿不到可以挂出去的单：
            #   `plan_source` 只收「确认桶 == 最后一根已收盘 15m」的信号，而
            #   `_fill_scan` 从 ci+1 起扫 —— 一旦真有成交，最后一根就已经跑到
            #   ci 之后了。两条判据互斥，生产每轮 0 单（实测 30/0/30）。
            #
            #   正确的分工：**锚点桶收盘那一轮**就把「待成交」候选交出去，
            #   成交与否由 thesis 的锚点闸 + `fill_allowed()` 判（唯一实现）。
            #   这里只负责「这一刻该不该挂单」，不替成交判定做第二次判断。
            #
            #   ★ 判据是 `bucket_ts == 最后一根已收盘 15m 的开盘时刻`：
            #     只有锚点桶自己就是最后一根时，「桶已收盘」才成立（否则那条
            #     15m 还在走，e144 未定，止损与通道线都算不出来）。
            #     这与 plan_source 的 `fresh` 是**同一个判据的时间戳写法**，
            #     所以它产出的 pending 候选必然被产单侧接受。
            pending = None
            if int(cfm.bucket_ts) == int(bars[n - 1].ts):
                pending = prefill_levels(bars, s, ci, side, params,
                                         last_wick_i=last_wick_i,
                                         last_fill_i=last_fill_i)
                if pending is None:
                    # 预热不足 / 止损距离 0：这一根没有可交易的信号。
                    # ★ 与「没成交」分开计数 —— 否则「算不出价」会被当成
                    #   「行情没给机会」，观测面上同形。
                    if drop is not None:
                        drop[REJECT_DATA] = drop.get(REJECT_DATA, 0) + 1
            if pending is not None:
                if drop is not None:
                    drop[PREFILL_PENDING] = drop.get(PREFILL_PENDING, 0) + 1
                gap = (s.e20[i] - s.e50[i]) / s.closes[i] * 100.0
                #: ★ 待成交候选：fill_i / fill_ts 一律留空（-1 / 0），
                #:   **不许**伪造一个「将来的成交根」—— 那个事实此刻还不存在。
                #:   止损与通道线是**锚点收盘**的口径（方案 A），由
                #:   `prefill_levels()` 一次算定，产单侧只复核不重算。
                out.append(MpinSignal(
                    kind=KIND_MPIN,
                    side=side,
                    wick_i=i,
                    confirm_i=ci,
                    fill_i=-1,
                    fill_ts=0,
                    wick_ts=int(bars[i].ts),
                    confirm_ts=int(cfm.confirm_ts),
                    confirm_bar_ts=int(cfm.bar_ts),
                    bucket_ts=int(cfm.bucket_ts),
                    confirm_fine=bool(cfm.used_fine),
                    entry=float(pending.entry),
                    stop=float(pending.stop),
                    entry_line=float(pending.entry),
                    e144=float(pending.e144),
                    e169=float(pending.e169),
                    stop_src=str(pending.stop_src),
                    risk_pct=float(pending.risk_pct),
                    gap_pct=gap,
                    # ★ 弱化过滤器在挂单时只能用**锚点及之前**的 K 判：
                    #   `fk` 还不存在。生产参数 weak_filter=False，本支不进；
                    #   若将来要开，必须先明确「挂单时的弱化」是另一条口径。
                    weak_blocked=(weak_blocked(bars, s, ci, ci, side)
                                  if params.weak_filter else False),
                    pending=True,
                ))
            # 计数保持，下一根针出现时再试（不清零）；锚点桶已收盘则本轮结束。
            i = ci + 1
            continue
        fk, entry, line = hit
        # ★★ 止损距离 = 近 range_lookback 根的**最大**单根振幅（high−low），不含成交根。
        #   用户原话：「止损用近20根最大振幅的 atr」。
        _seg = bars[max(0, fk - int(params.stop_range_n)):fk]
        prev_max = max((float(b.h) - float(b.l)) for b in _seg) if _seg else None
        # ★ 第二次及以后的买点：止损与「上一次买点附近的极值」取远的
        prev_ext = None
        if (last_wick_i >= 0 and last_fill_i >= 0
                and (fk - last_fill_i) <= int(params.prev_extreme_max_gap)):
            _cand = prev_pin_extreme(bars, last_wick_i, last_fill_i, side)
            # ★ 距离上限：超过 prev_extreme_max_atr 倍 ATR 就不是「买点附近」了
            if _cand is not None and prev_max:
                _d = abs(float(entry) - float(_cand))
                if _d <= float(params.prev_extreme_max_atr) * float(prev_max):
                    prev_ext = _cand
            elif _cand is not None:
                prev_ext = _cand
        # ★ 通道结构止损：用 fk−1 根的通道边（不含成交根，避免同根前视），
        #   再往通道外让 buffer×ATR。取最远的逻辑在 resolve_stop 里统一做。
        chan_level = None
        if fk - 1 >= 0 and s.e144[fk - 1] is not None and s.e169[fk - 1] is not None:
            _e144 = s.e144[fk - 1]
            _e169 = s.e169[fk - 1]
            _bhi = _e144 if _e144 > _e169 else _e169
            _blo = _e169 if _e144 > _e169 else _e144
            _buf = params.stop_channel_buffer * float(prev_max or 0.0)
            chan_level = (_blo - _buf) if side == SIDE_UP else (_bhi + _buf)
        stop, src = resolve_stop(entry, side, prev_max,
                                 prev_extreme=prev_ext, channel_level=chan_level)
        weak = weak_blocked(bars, s, ci, fk, side) if params.weak_filter else False
        if weak and drop is not None:
            drop[REJECT_WEAK] = drop.get(REJECT_WEAK, 0) + 1
        gap = (s.e20[i] - s.e50[i]) / s.closes[i] * 100.0
        out.append(MpinSignal(
            kind=KIND_MPIN,
            side=side,
            wick_i=i,
            confirm_i=ci,
            fill_i=fk,
            fill_ts=int(bars[fk].ts),
            # ★★ 时间戳（毫秒）：生产链路**只许**读这几个，禁止读上面的下标。
            wick_ts=int(bars[i].ts),
            confirm_ts=int(cfm.confirm_ts),
            confirm_bar_ts=int(cfm.bar_ts),
            bucket_ts=int(cfm.bucket_ts),
            confirm_fine=bool(cfm.used_fine),
            entry=float(entry),
            stop=float(stop),
            entry_line=float(line),
            e144=float(s.e144[fk]),
            e169=float(s.e169[fk]),
            stop_src=src,
            risk_pct=abs(float(entry) - float(stop)) / float(entry) * 100.0,
            gap_pct=gap,
            weak_blocked=bool(weak),
        ))
        last_wick_i, last_fill_i = i, fk
        count = 0
        i = fk + 1
    return out

#: 15m 一根的毫秒数（撤单重挂、细周期确认都要用）
BAR_MS_15M = 900000
#: 细周期分钟 → 毫秒
FINE_MS = {3: 180000, 5: 300000, 15: 900000}


def _confirm_break_fine(fine, level: float, up: bool, ts_from: int,
                        period_ms: int, need: int) -> Optional[Tuple[int, float]]:
    """在细周期 K 线（5m/3m）上确认「有效跌破」。

    用户 2026-12-14：「15m 包含 3 根 5m，你拿 15m 去判太迟钝了，更好的做法是用 5m
    或者 3m 的 K 去判有效跌破」。所以确认不再数 3 根 15m（=45 分钟），
    而是数 3 根 5m（=15 分钟），且用细周期的收盘价成交，位移更小。

    level 是通道下沿（做空为通道上沿）。返回 (确认时刻, 确认价)；未确认返回 None。
    """
    need = max(1, int(need))
    run = 0
    for fb in fine:
        fts = int(fb.ts)
        if fts < ts_from:
            continue
        if fts > ts_from + 4 * period_ms:      # 给足窗口，超了就当没确认
            return None
        below = (float(fb.c) < level) if up else (float(fb.c) > level)
        if not below:
            return None                        # 收回去了，等下一次锚点
        run += 1
        if run >= need:
            return fts + period_ms, float(fb.c)
    return None


def _bar_index_of(bars: Sequence[Bar], ts: int, fallback: int) -> int:
    """把细周期确认时刻映射回 15m 下标（用于互斥占位的保守起点）。"""
    lo, hi = 0, len(bars) - 1
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if int(bars[mid].ts) <= ts:
            lo = mid
        else:
            hi = mid - 1
    return lo if lo >= 0 else fallback

def _chan_exit_bracket(bars, j: int, side_up: bool, entry: float, stop_px: float,
                       be_px, last: int) -> Tuple[int, float, str]:
    """破位后的括号单扫描（用户 2026-12-14 口径）。

    在第 j 根收盘后挂两单：
      · 止损 = 第 j 根的**最低价**（做空挂最高价），触及即市价平；
      · 可选保本单 = 成交价（"be"）或 成交价×(1+0.07%)（"cost"）。
    同一根里两单都触及 → **按止损先成交**（取不利的一边，不做有利假设）。
    谁先到谁出；到 last 仍未触发则按那根收盘平。
    """
    be_px = be_px if be_px else None
    for k in range(j + 1, last + 1):
        b = bars[k]
        if side_up:
            hit_stop = float(b.l) <= stop_px
            hit_be = (be_px is not None and float(b.h) >= be_px)
        else:
            hit_stop = float(b.h) >= stop_px
            hit_be = (be_px is not None and float(b.l) <= be_px)
        if hit_stop:
            return k, float(stop_px), EXIT_CHAN
        if hit_be:
            return k, float(be_px), EXIT_CHAN
    return last, float(bars[last].c), EXIT_HORIZON

def _is_bald_body(b, up: bool, ratio: float) -> bool:
    """光头阳K（做空镜像：光脚阴K）—— 用户 2026-12-14 的定义：

    「引线 / 身体」比例小于阈值，**不是**要求完全没有影线。
    做多：阳线（close > open），上影 (high-close) / 实体 (close-open) < ratio；
    做空：阴线（close < open），下影 (close-low) / 实体 (open-close) < ratio。
    """
    o, h, l, c = float(b.o), float(b.h), float(b.l), float(b.c)
    if up:
        body = c - o
        return body > 0 and ((h - c) / body) < ratio
    body = o - c
    return body > 0 and ((c - l) / body) < ratio


def _is_flat(s, j: int, back: int, eps_pct: float) -> bool:
    """ema144 与 ema169 是否「走平」：两者在 back 根内的平均每根相对变化都 < eps。"""
    k = j - back
    if k < 0:
        return False
    for arr in (s.e144, s.e169):
        a, b0 = arr[k], arr[j]
        if a is None or b0 is None or a <= 0:
            return False
        if abs(b0 - a) / a * 100.0 / max(1, back) >= eps_pct:
            return False
    return True

def crash_ok_5m(fine: Sequence[Bar], ts_end: int, params: MpinParams,
                fine_ts: Optional[Sequence[int]] = None) -> bool:
    """5m 版急跌闸（用户 2026-12-14：「急跌闸用 5m 中的可能更好，更能体现急跌」）。

    取收盘时刻 <= ts_end 的最近 crash_win_5m 根 5m K 线，判据与 15m 版同构：
        max over 任意连续2根 (rng 之和) > crash_mult × 该窗口内最大单根 rng
    窗口 18 根 5m = 1 个半小时。
    """
    win = int(params.crash_win_5m)
    if win < 3:
        return True
    # ★ 二分定位（不能线性扫描：15m 7 万根 × 5m 22 万根 = O(n^2)，跑不完）
    ts_list = fine_ts if fine_ts is not None else [int(b.ts) for b in fine]
    hi = bisect.bisect_right(ts_list, ts_end - 300000)
    seg = fine[max(0, hi - win):hi]
    if len(seg) < win:
        return False
    rng = [float(b.h) - float(b.l) for b in seg]
    # 振幅最大的两根（top2）在窗口里的位置
    order = sorted(range(len(rng)), key=lambda k: -rng[k])[:2]
    near = int(params.crash_near)
    need = int(params.crash_top_min)
    hit = sum(1 for k in order if k >= len(rng) - near)
    return hit >= need

def _is_bald(b, up: bool, tol: float) -> bool:
    """光头阳K（做多）/ 光脚阴K（做空）。

    用户语义：「光头阳K可能是多头最后一次努力了」。所以要求同一根里
      · 阳线（close > open），且**没有上影**（high 几乎等于 close）；
      · 做空镜像：阴线（close < open）且没有下影（low 几乎等于 close）。
    tol 是影线占整根振幅的比例上限。
    """
    o, h, l, c = float(b.o), float(b.h), float(b.l), float(b.c)
    rng = h - l
    if rng <= 0:
        return False
    if up:
        return c > o and (h - c) <= tol * rng
    return c < o and (c - l) <= tol * rng


def exit_of(bars: Sequence[Bar], sig: MpinSignal, params: MpinParams = MpinParams(),
            series: Optional[MpinSeries] = None,
            fine: Optional[Sequence[Bar]] = None) -> Tuple[int, float, str]:
    """出场：① 止损 ② **有效跌破**通道下沿（做空镜像）。返回 (exit_i, exit_px, reason)。

    ★★ 2026-12-14 用户重定：
      · 「成交后第 12 根仍在通道内就走」**已删除**。用户原话：那条是「通道内买、
        12 根后还在通道附近」的判据，入场改到通道上方做浅回调之后它没有含义。
      · 改成「有效跌破」：收盘跌破下沿那根起算，第 break_confirm_bars 根仍跌破
        才认，与 break_rules.CONFIRM_BARS 同口径（thesis 侧 EXIT-1 已这么用）。
        用户原话：「即使碰通道，也不要有效跌破 ema169」——碰可以，破不算数。
      · 没有固定止盈（沿用已定口径）。

    ★ 有效跌破的成交价用**确认那根的收盘价**：那一刻才知道「有效」，
      不允许用锚点那根的价格成交（那是拿后面 3 根的信息去更早的价位下单）。
    """
    s = series if series is not None else MpinSeries.build(bars, params)
    n = min(s.n, len(bars))
    up = sig.is_long
    fk = sig.fill_i
    stop = sig.stop
    last = min(fk + params.horizon, n) - 1
    anchor = -1
    need = max(1, int(params.break_confirm_bars))
    # 收窄事件状态机（用户 2026-12-14）：峰值后连续 2 次减少 = 一次收窄
    _prev_w = None
    _decline = 0
    _events = 0
    for j in range(fk, last + 1):
        b = bars[j]
        # ★★ 成交当根就打到止损时，成交价必须是 stop，不能是 open：
        #    open 发生在「我们挂单成交」之前，用 open 等于拿更早的价格离场。
        same_bar = (j == fk)
        if up and b.l <= stop:
            return j, (stop if (same_bar or b.o >= stop) else b.o), EXIT_STOP
        if (not up) and b.h >= stop:
            return j, (stop if (same_bar or b.o <= stop) else b.o), EXIT_STOP
        if s.e144[j] is None or s.e169[j] is None:
            continue
        # ★★ 专属止盈（用户 2026-12-14）：通道走平 + 光头阳K 就离场。
        #   这是加出来的止盈，**不动**跌破通道那条。语义：趋势走平了，
        #   又出现一根「几乎没有上影」的阳线 = 最后一次努力，落袋。
        if params.tp_flat_bald and j > int(params.flat_bars):
            if (_is_flat(s, j, int(params.flat_bars), float(params.flat_eps_pct))
                    and _is_bald_body(b, up, float(params.bald_body_ratio))):
                return j, float(b.c), EXIT_TP_FLAT
        # ★★ 死叉前离场（用户 2026-12-14）：通道宽度连续收窄 N 次 + 光头阳K（做空镜像）
        #   语义：上涨过程中通道先扩张到顶峰，然后慢慢收窄直到死叉；
        #   收窄够久之后再出现一根「没有上影的阳线」= 多头最后一次努力，就走。
        if params.exit_narrow:
            _w = (s.e144[j] - s.e169[j]) if up else (s.e169[j] - s.e144[j])
            if _w is not None and _prev_w is not None:
                if _w < _prev_w:
                    _decline += 1
                    if _decline >= 2:
                        # 一次「收窄」成立：峰值后连续 2 次减少
                        _events += 1
                        _decline = 0
                        if _events >= int(params.narrow_events):
                            return j, float(b.c), EXIT_NARROW
                else:
                    _decline = 0
            if _w is not None:
                _prev_w = _w
        mode_x = str(params.exit_cross_mode)
        if mode_x == "chan":
            broken = sig.invalidated_by(float(b.c))
        else:
            _e144, _e169 = s.e144[j], s.e169[j]
            _u = float(params.cross_u)
            if up:
                _gap = _e144 - _e169          # 上涨中为正；逼近 0 即马上死叉
                broken = (_gap <= _u) if mode_x == "near" else (_gap <= -_u)
            else:
                _gap = _e169 - _e144
                broken = (_gap <= _u) if mode_x == "near" else (_gap <= -_u)
        # ★★ 2026-12-14 用户要求：**成交当根就跌破通道 → 立即平，不等确认**。
        #   理由：跌破根之后那根 15m 往往继续往下，等 3 根确认 = 多吃两根的亏损。
        # 成交当根破位：按 chan_exit_mode 决定「砸收盘」还是「挂最低价止损 + 可选保本」
        if j == fk and broken:
            if params.chan_exit_mode == "close":
                return j, float(b.c), EXIT_CHAN
            be_px = None
            if params.chan_exit_be == "be":
                be_px = float(sig.entry)
            elif params.chan_exit_be == "cost":
                be_px = (float(sig.entry) * (1.0 + params.cost_pct / 100.0) if up
                         else float(sig.entry) * (1.0 - params.cost_pct / 100.0))
            return _chan_exit_bracket(bars, j, up, float(sig.entry),
                                      float(b.l) if up else float(b.h), be_px, last)
        if anchor < 0:
            if broken:
                anchor = j
                if need <= 1:
                    return j, float(b.c), EXIT_CHAN
                elif fine:
                    # ★★ 用 5m/3m 细周期确认「有效跌破」，比 15m 快得多。
                    hit = _confirm_break_fine(fine, float(sig.invalid_price), up,
                                              int(b.ts) + BAR_MS_15M,
                                              FINE_MS[int(params.break_confirm_ms)], need)
                    if hit is not None:
                        fts, fpx = hit
                        k2 = _bar_index_of(bars, fts, j)
                        # ★ chan_exit_all=False 时，非「成交当根」的破位仍按收盘平；
                        #   True 时才把所有破位都换成「最低价止损 + 可选保本」。
                        if params.chan_exit_mode == "close" or not params.chan_exit_all:
                            return k2, fpx, EXIT_CHAN
                        be_px = None
                        if params.chan_exit_be == "be":
                            be_px = float(sig.entry)
                        elif params.chan_exit_be == "cost":
                            be_px = (float(sig.entry) * (1.0 + params.cost_pct / 100.0) if up
                                     else float(sig.entry) * (1.0 - params.cost_pct / 100.0))
                        return _chan_exit_bracket(bars, k2, up, float(sig.entry),
                                                  float(bars[k2].l) if up else float(bars[k2].h),
                                                  be_px, last)
        elif not broken:
            anchor = -1          # 收回去了 → 认错窗口关闭，等下一次
        elif j - anchor >= need:
            return j, float(b.c), EXIT_CHAN
    b = bars[last]
    return last, float(b.c), EXIT_HORIZON


def void_at_fill(bars: Sequence[Bar], sig: MpinSignal,
                 series: Optional[MpinSeries] = None,
                 params: MpinParams = MpinParams()) -> bool:
    """成交当根收盘是否已在通道外。

    ★★ 2026-12-14 语义变更：**它不再触发平仓**。用户口径是「即使碰通道，也不要
      有效跌破」——单根收盘越界只是观察项，真正平仓要等有效跌破（exit_of ②）。
      保留这个函数是为了观测面能统计「成交根就越界」的发生率。
    """
    j = sig.fill_i
    if j < 0 or j >= len(bars):
        return False
    s = series if series is not None else MpinSeries.build(bars, params)
    if s.e144[j] is None or s.e169[j] is None:
        return False
    return sig.invalidated_by(bars[j].c)


def net_pct(sig: MpinSignal, exit_px: float, cost_pct: float = 0.09) -> float:
    """扣往返成本后的净收益（percent）。"""
    gross = (exit_px - sig.entry) / sig.entry * 100.0
    if not sig.is_long:
        gross = -gross
    return gross - cost_pct


__all__ = [
    "KIND_MPIN", "PUBLIC_TP_EXEMPT", "SIDE_UP", "SIDE_DOWN",
    "EXIT_STOP", "EXIT_CHAN", "EXIT_TIME_STALL", "EXIT_HORIZON", "EXIT_NARROW", "EXIT_TP_FLAT",
    "REJECT_NO_FILL", "REJECT_WEAK", "REJECT_TREND", "REJECT_NO_WICK",
    "REJECT_NO_CONFIRM", "REJECT_DATA",
    # ★ 待成交候选的事件计数键（2026-12-16）：观测面靠它区分
    #   「这一轮在等成交」与「这一轮没信号」。
    "PREFILL_PENDING",
    "MpinParams", "MpinSignal", "MpinSeries", "PrefillLevels",
    "regime_ok", "entry_line_at", "resolve_stop", "prev_pin_extreme", "weak_blocked",
    "prefill_levels",
    "detect", "exit_of", "void_at_fill", "net_pct",
]

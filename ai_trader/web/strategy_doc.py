# -*- coding: utf-8 -*-
"""「策略树」页面的内容源：把系统里的策略（11 条正文 / 15 个决策点）逐条从真实代码抽出来。

★ 2026-12-11 第二次扩充（用户要求）：「我发现你文字版的也少了很多策略，
  1h突破、反包K等，我要的是所有的策略树」—— 当时页面只有 3 条（三引线/
  倒V/EMA拒绝），漏了 15m反包K、区间反包延续、1h跌破支撑、1h突破阻力，
  以及非挂单链的 4h SMA、1h 唐奇安、剥头皮。现在 15 条全在
  （2026-12-14 加「15m回调通道多」；2026-12-15 它接线确认后进塔）。

★ 权威清单来源不是我的记忆，是 `web/static/account_flow.js` 的 `CHANNELS`
  —— 那是**账户流场**（生产观测面）认的挂单通道清单（现在 12 格），运维每天在看。
  页面与它必须一一对应，否则「塔上有一格、策略树里没有」这件事本身
  就说明有一条策略没被翻译过来。`SYNC_ITEMS` 里钉了这条。

★ 2026-12-11 修订：第一版是照 docstring 写的，错了三处 ——
  docstring 会过期，而实现不会。本版每一句都对着函数体逐行核过，
  并在下方 DEFECTS 里把「文档与代码矛盾」这件事本身记成缺陷。

为什么内容放 Python 而不是直接写模板
------------------------------------
1. 每一条都要能追溯到 文件:行号。写成数据结构后，改动代码的人被迫
   同时改这里，比写在 HTML 里靠人记得更不容易漂。
2. 后续要接 archify 可探索图谱（点击节点 → 高亮整条路径）。那个图谱的
   节点定义就是这里的 id，两边必须同一份来源，否则图和数据一定会分叉。
"""

from __future__ import annotations

import io
import json
import os
from typing import Any, Dict, List, Optional, Tuple

PP = "ai_trader/trading/pending_plan.py"
ENG = "ai_trader/trading/engine.py"
#: ★ 2026-12-11 新增：另外四条策略的文件（各自一条独立的执行链）。
ENGULF = "ai_trader/trading/engulf.py"
BS = "ai_trader/trading/break_support.py"
FBK = "ai_trader/trading/fbk_continue.py"
PSRC = "ai_trader/trading/plan_source.py"
TREND = "ai_trader/trading/trend.py"
DON = "ai_trader/trading/donchian.py"
SIG = "ai_trader/trading/signals.py"
CFG = "ai_trader/config.py"

#: 生产 PendingParams 现值（与 tools/bt_params.prod_pending_params() 同源）。
#: ⚠ max_stop_pct 由杠杆倒推（83x → 0.2819%），这一项在本地读不到设置库，
#:   所以页面里显式标出来源，不装作它是常数。
PARAMS: List[Dict[str, Any]] = [
    ("定价口径 pricing", "structural", PP + ":773"),
    ("止损 k_stop", "3.0 × vol5_median", PP + ":779"),
    ("止盈 k_target", "6.0 × vol5_median", PP + ":786"),
    ("结构止盈折扣 struct_tp_discount", "0.8", PP + ":787"),
    ("盈亏比地板 min_rr", "2.0", PP + ":803"),
    ("波动率窗口 vol5_window", "12 根 5m", PP + ":3602"),
    ("结构位枢轴 structure_pivot", "3", PP + ":3604"),
    ("止损振幅口径 stop_frac", "1h 振幅 × 0.25", PP + ":751"),
    ("止损振幅下限 stop_floor_mult", "入场 5m 振幅 × 1.0", PP + ":753"),
    ("影线门槛 min_wick_ratio", "0.10（对 A、B 两根都生效）", PP + ":2548 / :2584"),
    ("倒V 影线门槛 v_min_wick_pct", "0.50", PP + ":2802"),
    ("倒V 回看 v_lookback", "3 根", PP + ":2805"),
    ("拒绝根影线门槛 wick_min_pct", "0.35", PP + ":2885"),
    ("拒绝次数 reject_min_bars", "2 次", PP + ":2941"),
    ("拒绝窗口 reject_window", "10 根", PP + ":2923"),
    ("结构回看 struct_lookback", "0（= 拒绝根本身，非 10 根）", PP + ":2982"),
    ("口袋容差 wick_proximity_pts", "20 点（下界严格、上界含）", PP + ":2646"),
    ("扫新低回看 sweep_lookback_bars", "2 根（2026-12-11 从 wick_tolerance_bars 拆出）",
     PP + ":2506 / :2584"),
    ("下单容忍 entry_tolerance_pts", "10 点", PP + ":2687"),
    ("挂单存活 horizon_min", "90 分钟", PP + ":583"),
    ("吃单费 fee_taker", "0.05%", PP + ":559"),
    ("挂单费 fee_maker", "0.02%", PP + ":558"),
    ("滑点 slippage_ticks", "10 tick（× tick_size 0.1 = 1.0 点）", PP + ":563"),
    # ---------------- 15m 反包K（engulf，独立执行链）----------------
    ("反包入场位置 body_ratio", "0.90 × 实体（从开盘往收盘方向走）", ENGULF + ":130"),
    ("反包止盈倍数 target_amp", "0.60 × 振幅（**不是** R，是振幅）", ENGULF + ":133"),
    ("反包振幅下限 min_amp_pts", "180 点", ENGULF + ":143"),
    ("反包收盘强度 max_up_shadow", "0.20（同侧影线占振幅上限）", ENGULF + ":146"),
    ("反包背景阈值 regime_pct", "0.6%（收盘相对 ema50@15m 的最小距离）", ENGULF + ":158"),
    ("反包成本闸 min_r_cost_mult", "6.0 × 往返手续费", ENGULF + ":161"),
    ("反包止损外扩 stop_ticks", "1.0 tick", ENGULF + ":178"),
    # ---------------- 1h 跌破/突破（break_support）----------------
    ("1h 摆动枢轴 pivot", "3 根（左右各 3 根确认）", BS + ":66"),
    ("1h 回撤比例 retr", "0.50（从突破K极值往回撤一半）", BS + ":66"),
    ("1h 回撤容差 tol", "0.20（= 20% 振幅，抬自 0.10）", BS + ":66"),
    ("1h 止盈倍数 target_r", "2.0 R", BS + ":66"),
    ("1h 挂单有效期 wait", "3 根 1h（= 3 小时，**不是** horizon_min 90 分）", BS + ":66"),
    ("1h 大K倍数 big_mult", "2.0 × 前 24 根中位振幅", BS + ":66"),
    ("1h ema 反抽线 ema_n", "ema20 / 回看 24 根", BS + ":66"),
    ("1h 相邻根反抽上限 adj_bounce_cap", "0.50（两根实体之和的一半）", BS + ":66"),
    ("1h 相邻根振幅上限 adj_amp_ceiling", "4.0 × 中位振幅", BS + ":66"),
    # ---------------- 区间反包延续（fbk_continue）----------------
    ("反包延续 1R 比例 risk_frac", "入场价 × 0.50%", FBK + ":118"),
    ("反包延续盈亏比 RR", "2.0 R", FBK + ":121"),
    ("反包延续 品种白名单", "BTCUSDT（研究里只有它过四条腿）", FBK + ":114"),
    # ---------------- 4h SMA 趋势 / 1h 唐奇安 / 剥头皮 ----------------
    ("趋势 SMA 周期 sma_lookback", "200 根 4h", CFG + ":208"),
    ("趋势 滞回带 trend_hysteresis_pct", "0.2%（进场/出场各偏 0.2%）", CFG + ":247"),
    ("趋势 熔断止损 trend_stop_pct", "25%（极端情况才用，正常靠 SMA 交叉）", CFG + ":212"),
    ("唐奇安 进场通道 donchian_entry", "150 根 1h（不含当根）", CFG + ":218"),
    ("唐奇安 出场通道 donchian_exit", "75 根 1h（不含当根）", CFG + ":219"),
    ("唐奇安 主周期 donchian_interval_ms", "1h（3600000）", CFG + ":222"),
    ("剥头皮 突破量能 z breakout_vol_z", "1.0（3m 突破前 20 根极值）", CFG + ":297"),
    ("剥头皮 3s 动量倍数 micro_vol_x", "0.9", CFG + ":299"),
    ("剥头皮 动量阈值 micro_sigma", "3.0 σ（自身波动为单位）", CFG + ":300"),
    ("剥头皮 止损 σ 倍数 stop_sigma_mult", "4.0", CFG + ":301"),
    # ★★ 2026-12-14 用户裁决：「最小止损这个参数从全系统删除！！！！」
    #   这里曾有一行「最小止损 0.8%（唯一真源）」的参数表条目。
    #   它被**整行删除**（不是改成 0）：止损只由结构决定，页面不再显示
    #   这个参数 —— 留一行「最小止损」会让读者以为还存在一个固定下限。
]

#: ★ 2026-12-11：每道闸必须有**稳定别名**（`alias`）。
#:
#:   用户要求：「给所有的决策：闸门、策略、信号等都取一个别名，这样，
#:   点击某个策略的时候，关联的哪些闸门、背景啥的以及关联的阈值等点亮动画」。
#:
#:   别名不是装饰：它是页面联动动画的**连接键**，也是「策略树」与代码之间
#:   可被测试断言的锚（`tests/test_strategy_tree_2026_12_11.py` 会检查
#:   每个 strategy.links 里出现的别名都真实存在、且反向 used_by 一致）。
#:   命名规则：G- 闸门 / B- 背景 / P- 参数 / S- 策略 / SIG- 信号 / PX- 价位。
GATES: List[Dict[str, Any]] = [
    {"key": "1", "alias": "G-GAP-1H", "name": "1h 间距双闸", "where": PP + ":3880",
     "what": "1h 的 ema20 与 ema50 的价差除以收盘价。方向必须与 1h 趋势同向"
             "（做空要求 ema20 < ema50），且间距落在给定区间内。",
     "line": "1h 线只取已收盘那根（bisect_right(_h1_ts, close_ms − 1h) − 1）—— 用未收盘那根就是前视"},
    {"key": "2", "alias": "G-WINDOW", "name": "开仓窗口闸", "where": PP + ":1688",
     "what": "按 1h 区间标签（突破/反转）划出的开仓窗口，要求形态落在窗口内。",
     "line": "由 build_open_windows 产出，带量能闸 WINDOW_VOL_MULT=2.2"},
    {"key": "3", "alias": "G-HOURCLOSE", "name": "整点收盘闸", "where": PP + ":3146",
     "what": "只做每小时最后一根收盘的形态。2026-12-11 已整体停用"
             "（HOUR_CLOSE_GATE = {}），机制代码保留。",
     "line": "停用原因：与间距闸串联后三引线降到 1 单/月量级，而它的证据只有 t=+0.40"},
    {"key": "4", "alias": "G-DEDUPE", "name": "去重 / 一窗一单", "where": PP + ":3785 detect_all",
     "what": "同一窗口内只返回第一条；dedupe=False 可关（仅用于对比测量）。",
     "line": "窗口键在判定窗口处记录，不事后用 bar_ts 反推"},
    {"key": "5", "alias": "G-TREND", "name": "趋势背景闸 TREND_GATE", "where": PP + ":3487",
     "what": "位置决定开不开单：顺势才做。取不到线 = 判不了，也拒。",
     "line": "TREND_WRONG_SIDE / TREND_FLAT / no_trend_line 三种拒法"},
    {"key": "6", "alias": "G-GUARD", "name": "守卫前条件 guard_preconditions", "where": PP + ":4324 附近",
     "what": "价格必须在守卫线 ema20@15m 的正确一侧（极性按族定，不按方向）。",
     "line": "GLINE-1：守卫线是常量 GUARD_LINE_KEY，不是任意均线"},
    {"key": "7", "alias": "G-EXIT", "name": "出口校验 _build", "where": PP + ":3494",
     "what": "no_bar / no_amp / no_h1_amp / already_triggered —— 禁止静默过滤，"
             "每一种跳过都要进 stats。",
     "line": "倒V 的 already_triggered 已在新时钟下结构上不可能出现（见该策略）"},

    # ============ 以下 2026-12-11 新增：另外四条执行链自己的闸门 ============
    #: 为什么要单列：这四条**不走** `detect_all`，所以上面 1~7 号闸门对它们
    #: 一个都不生效。把它们混在一张表里写，会让人以为反包K也受开仓窗口约束
    #: —— 而它恰恰是「无背景形态」，塞进窗口闸会让计划数暴涨（plan_source:514）。
    {"key": "8", "alias": "G-ENG-FORM", "name": "反包形态闸 G1（4 个原因码）",
     "where": ENGULF + ":587",
     "what": "前一根阴、当根阳、收盘吃穿前开、开盘缺口 ≤ 1 tick —— 四条全过才是吞没。",
     "line": "2026-12-04 把 no_engulf 拆成 4 个码：生产 20202 根里有 74.3% 是『本来就不是吞没K』这种基率，"
              "混在一个计数器里永远解释不了"},
    {"key": "9", "alias": "G-ENG-AMP", "name": "反包振幅下限 G2", "where": ENGULF + ":606",
     "what": "当根振幅 ≥ 180 点。",
     "line": "同时保证止损中位 0.364% 高于最小止损 0.200% 的可行性下界"},
    {"key": "10", "alias": "G-ENG-SHADOW", "name": "反包收盘强度 G4", "where": ENGULF + ":610",
     "what": "做多看上影、做空看下影，占比 ≤ 0.20 —— 收在实体那一端才叫有力量。",
     "line": "做空是镜像：down_shadow_ratio ≤ 0.20（engulf.py:613）"},
    {"key": "11", "alias": "G-ENG-REGIME", "name": "反包背景闸 G3", "where": ENGULF + ":619",
     "what": "上一根收盘必须在 ema50@15m 上方 ≥0.6%（做空镜像：下方 ≤−0.6%）。",
     "line": "取不到线 → fail-closed 拒单并写 regime_line_missing，不静默放行"},
    {"key": "12", "alias": "G-ENG-COST", "name": "反包成本闸", "where": ENGULF + ":628",
     "what": "1R ≥ 6 × 往返手续费。",
     "line": "MIN_R_COST_MULT=6.0；按止盈 maker / 止损 taker 分别计费"},
    {"key": "13", "alias": "G-BS-BIGK", "name": "1h 大K闸", "where": BS + ":345",
     "what": "当根 1h 振幅 ≥ 2.0 × 前 24 根中位振幅。",
     "line": "用中位数不用均值：单根巨量会抬高均值，剩下的恰好就是本来会被选中的样本（自我重复）"},
    {"key": "14", "alias": "G-BS-UNTESTED", "name": "左侧未破摆动位", "where": BS + ":370",
     "what": "取突破前**未被测试过**的最近摆动支撑（做空）/阻力（做多），且收盘必须真越过去。",
     "line": "参照价用**突破前一根收盘**，不是突破根收盘 —— 用后者会把唯一正确的支撑筛掉"},
    {"key": "15", "alias": "G-BS-EMAREJ", "name": "ema20 反抽不过", "where": BS + ":382",
     "what": "突破后回抽到 ema20 但没能站回去（回看 24 根）。",
     "line": "相邻两根口径 2026-12-09 用户裁定：破位大K 与 反抽不过 可落在相邻两根（与单根口径并存）"},
    {"key": "16", "alias": "G-BS-VOL", "name": "1h 量能闸", "where": BS + ":358",
     "what": "突破根量能 ≥ 前 24 根中位量的 vol_mult 倍。**生产默认关闭**（vol_mult=0）。",
     "line": "量比总是算出来并记进证据，只在 vol_mult>0 时才用来过滤"},
    {"key": "17", "alias": "G-FBK-ENABLED", "name": "反包延续总开关", "where": FBK + ":102",
     "what": "is_enabled()：显式覆盖 or 环境变量 AI_FBK_CONTINUE=1。默认关。★ 2026-12-17 S1：OFFLINE=True 已下线（env 也不生效）—— 本行闸门当前不生效，重新研究通过改 OFFLINE 一处即恢复。",
     "line": "2026-12-03 修：原来判据有两个来源（日志用环境变量、plans() 用模块常量），"
              "于是日志说在跑、代码从来没跑，48 次 tag 零产出且不留一条拒绝原因"},
    {"key": "18", "alias": "G-FBK-SYMBOL", "name": "反包延续品种白名单", "where": FBK + ":212",
     "what": "只允许 BTCUSDT。",
     "line": "研究里只有 BTC/ETH/SOL 过四条腿检验；BNB 毛 R 0.218 ≈ 成本 0.200，明确排除"},
    {"key": "19", "alias": "G-FBK-TAG", "name": "区间标签闸", "where": FBK + ":237",
     "what": "查 `cur15−1h` 向下取整到整点那一行的 tag，必须等于「反包」且方向明确。",
     "line": "2026-12-03 修：原来精确相等匹配，15m 的 ts 只有 :00 才撞得上整点，"
              "四次机会里只有一次；且区间行写入晚几十秒就再无机会"},
    {"key": "20", "alias": "G-SC-SIG", "name": "剥头皮信号闸", "where": SIG + ":32",
     "what": "S1：3m 收盘突破前 20 根极值且量能 z ≥ 1.0；S3：6 根 3s 位移 ≥ 3σ 且量能 ≥ 0.9x 且站上/跌破 3s 结构。",
     "line": "两个信号谁先命中就用谁；止损放 4σ 之外（宽度由当根 σ 决定，"
              "没有固定百分点下限 —— 2026-12-14 用户裁决把那个下限整个删掉了）"},

    # ============ 执行链路闸：与形态无关，挂在「能不能下单」那一层 ============
    #: ★ 这五道是 2026-12-11 审计（A1–A4）的对象。它们**不影响信号生成**，
    #:   只影响最终能不能挂出去 —— 正是用户要求的那个分层：
    #:   「系统决策不能停，该出什么信号出什么挂单照常，不能挂要在账户流场的
    #:     执行链路出原因即可」。
    {"key": "L1", "alias": "G-CHAIN-UNATTENDED", "name": "无人值守闸 can_open()",
     "where": ENG + ":11782",
     "what": "硬停 / 临时阻断 / 引擎卡死。挂单链在 `_gate_pending_unattended`，scalp 在 `_open`，都在信号产出**之后**。",
     "line": "2026-12-09 用户裁决：闸只拦最终下单，链路照常跑完并落决策（engine.py:5259-5276）"},
    {"key": "L2", "alias": "G-CHAIN-MARGIN", "name": "保证金/仓位闸", "where": ENG + ":12258",
     "what": "取不到可用保证金、或规模为 0 → 不挂单，并写明原因。",
     "line": "zombie 计划会转 INVALIDATED 而不是永远挂着（pending_zombie_plan）"},
    {"key": "L3", "alias": "G-CHAIN-EQUITY", "name": "权益过期闸", "where": ENG + ":5301",
     "what": "权益查询失败 → **禁入不禁出**（卖多少是已知的，不需要权益）。",
     "line": "2026-12-11 审计 A3：原来 `equity is None` 是死代码（初值 0.0），"
              "0.0 会进 guard 把回撤算成 100%；现在用 _equity_ever_ok 判，信号照常生成"},
    {"key": "L4", "alias": "G-CHAIN-PRICE", "name": "现价闸", "where": ENG + ":5116",
     "what": "取不到 3s 现价 → 本轮不决策（价格是止损/成交判定的输入）。",
     "line": "2026-12-11 审计 A4：原来一行日志都没有，『没在决策』与『没形态』同形；现在 ERROR + engine_no_price 节流 60s"},
    {"key": "L5", "alias": "G-CHAIN-STALE", "name": "挂单跑偏撤销", "where": ENG + ":8882 _step_pending",
     "what": "挂单期价格跑偏超过 stale_distance（= 止损距离 × stale_stop_mult）就撤单。",
     "line": "2026-12-11 审计 A2：5m 游标原来在采集**之前**推进，采集抛异常会连持仓的成交/出场判定一起跳过一根"},
]

STRATEGIES: List[Dict[str, Any]] = [
    {
        "id": "wicks",
        "alias": "S-WICKS",
        "short": "三引线",
        "name": "下跌三引线假突破限价单",
        "dir_text": "做多（基准）／ 做空（镜像）",
        "order_type": "LIMIT",
        "clock": "5m 判定，5m 声明（on_entry 追价）",
        "family": "reversal（反转族：失效只看止损价）",
        "src": PP + ":2215 detect_wicks_false_break",
        "one_line": "前低被跌破后又被拉回，说明那是流动性陷阱 —— 在陷阱底部挂限价接回来。",
        "sections": [
            ("背景", "下跌行情里，价格砸出一个低点（参考引线 A）后没有继续跌，"
                     "而是横了几根 inside bar，再出现一根下影（确认引线 B）把极值守住 A 附近。"
                     "这说明 A 那个低点是<b>假突破</b> —— 卖压被吸走了。<br>"
                     "镜像版是上涨行情里的同一形态：上方的假突破被拉回，改为摸顶做空。"),
            ("触发判据（五道，缺一不可）",
             "<ol>"
             "<li><b>确认引线 B</b>（当前根）：振幅 &gt; 0；同侧影线 &gt; 0，"
             "且影线占振幅 <b>≥ <code>min_wick_ratio</code> = 0.10</b>"
             "（<code>" + PP + ":2299</code>）。</li>"
             "<li><b>参考引线 A</b>：振幅 &gt; 0；同侧影线 &gt; 0，且同样 "
             "<b>≥ 0.10</b>（<code>:2324</code>）。"
             "<span class='note'>★ 这一条是 2026-12-04 加的。它存在的原因："
             "2026-12-04 17:40 那张 50831.70 的计划，参照根下影只占振幅 4.7%"
             "（5.00/106.90），肉眼根本不是引线，却照样成了「三引线」。"
             "0.10 不是手感值 —— 上界 0.199（11-20 那根真确认根的占比，门槛必须"
             "严格低于它）与下界 0.047（这张反例）取对数中点 = 0.0967。"
             "实测 7943 对里保留 5017 对（63.2%）。</span></li>"
             "<li><b>中间容忍区</b>：A 与 B 之间 0~<code>wick_tolerance_bars</code>(=2) 根，"
             "<b>每一根都必须是 A 的 inside bar</b>（<code>m.h ≤ A.h</code> 且 "
             "<code>m.l ≥ A.l</code>）。中间根<b>不看影线</b> —— inside bar 天生影线短。</li>"
             "<li><b>A 必须是扫出来的新低</b>：<code>A.low &lt; 前 sweep_lookback_bars 根 low 的最小值</code>"
             "（<code>ref_not_a_sweep</code>）。"
             "<span class='note'>★ 回看根数用独立参数 <code>sweep_lookback_bars</code>(=2)，"
             "<b>不是</b> <code>wick_tolerance_bars</code>。2026-12-11 之前两者共用同一个变量 ——"
             "于是把 inside bar 容忍从 2 调到 3，会<b>同时</b>把扫新低窗口从 2 根变 3 根，"
             "「假突破」的定义被静默改写且不报错。已拆开。</span>"
             "<span class='note'>★ 没有这条时，两根连续的平淡 K（低点相同、都有一点点下影）"
             "会互相配成三引线 —— 实测<b> 40 根横盘 K 出 36 条</b>，而且会自我复制成连续挂单。</span></li>"
             "<li><b>A 是中间段最低，且 B 守住 A 的口袋</b>："
             "<code>A.low &lt; B.low ≤ A.low + wick_proximity_pts(20)</code>"
             "（<code>:2384</code>）。"
             "<span class='note'>★ <b>左边是严格大于，这是重点</b>：B 一旦再破 A 的新低，"
             "A 就不是这段的极值了，参考根该换人。写成对称的「B 在 A 附近 20 点内」"
             "会放过破新低的确认根。右边 20 点是<b>未验证初值</b>，标定依据是 "
             "11-20 实测 16.6（该出的那根）与 147 / 405（不该出的那两根）之间的空档。</span></li>"
             "</ol>"),
            ("价位结构",
             "<p>挂 <b>BUY LIMIT</b> @ <code>A.low + entry_tolerance_pts</code>（+10 点）。</p>"
             "<p class='note'>★ 这里原来写的是 <code>min(A.low, B.low) + 10</code>。"
             "但第 ⑤ 道保证 <code>B.low &gt; A.low</code>，所以 <code>min()</code> "
             "<b>恒等于 A.low</b> —— 另一支永远取不到，读代码时却像是在两根之间挑。"
             "2026-12-11 直接写成 <code>A.low</code>，并用断言钉住「B 不许越过 A」"
             "这个前提：前提一旦被放宽，就地炸，而不是算出一个看着合法的错价。</p>"
             "<p>追价规则（T189，仅 5m 路径）：挂单未成交时每 <b>1 根 5m 上抬 10 点</b>、"
             "<b>封顶 70 点</b>（<code>WICK_CHASE_STEP_PTS / MAX_PTS</code>，"
             "<code>:2208-2212</code>）；基准价取真正挂出去那一价。</p>"
             "<p class='note'>★ 关键线（<code>level_key</code>）<b>只进证据，不做前置条件</b>"
             "（<code>:2427-2435</code>）。老实现把它当硬条件，于是 09:50 那根"
             "（收在线下方 61474.1 &lt; 61512.5）直接被判 <code>no_false_break</code> —— "
             "形态被一条用户从没要求过的线杀掉。</p>"),
        ],
        "gates": {"间距闸": "[1.00%, 1.60%)", "窗口闸": "关", "整点闸": "关（已停用）",
                  "趋势背景闸": "开"},
        "stats": [
            ("做多（基准）· 与 1h 同向", "14", "-0.479", "-1.37", "21%"),
            ("做空（镜像）· 与 1h 同向", "44", "+0.220", "+1.01", "48%"),
            ("做空（镜像）· 间距 [1.00,1.60)", "6", "+1.482", "+8.51", "100%"),
        ],
        "caveat": "n=6 的 100% 胜率是<b>过拟合形状</b>（方差为零 → t 被算成 8.51）。"
                  "上界取 1.45 还是 1.30 结果逐位相同，说明数据<b>定不出</b>上界的确切位置。"
                  "方向被数据支持（≥1.60% 那 4 笔均R 只有 +0.415），具体数字是拍的。",
    },
    {
        "id": "inverse_v",
        "status": "已下线（2026-12-17 用户裁决 S1：STOP 追突破族暂停、下线重新研究）",
        "alias": "S-V",
        "short": "倒V反包",
        "name": "下跌逆向倒V反包突破限价单",
        "dir_text": "做多（基准）／ 做空（镜像）",
        "order_type": "STOP",
        "clock": "5m 判定，**信号那根 5m 自己的收盘**声明（双节奏）",
        "family": "reversal（反转族：失效只看止损价）",
        "src": PP + ":2766 detect_inverse_v",
        "one_line": "5m 内部冲高被打回（长上影、收在低处），下一根再冲并且收盘回到它开盘之上 —— 追这个反包。",
        "sections": [
            ("背景", "倒 V 根 = 冲高后立刻被打回，留长上影、收在低位 —— 上面有卖压。"
                     "但如果下一根不但再冲、而且<b>收盘回到倒V根开盘价之上</b>，说明那点卖压"
                     "被吃掉了，价格要往上走。用户原话：「倒V是发生在 5m K 线内部」。"),
            ("触发判据（四道）",
             "<ol>"
             "<li><b>倒V根 v</b>（当前根的前一根）：同侧影线占振幅 "
             "<b>≥ <code>v_min_wick_pct</code> = 0.50</b>"
             "（<code>:2510</code> <code>v_wick_too_short</code>）。</li>"
             "<li><b>v 必须是最近 <code>v_lookback</code>(=3) 根里的极值</b>"
             "（<code>:2517</code> <code>v_not_the_top</code>）—— 是「顶」而不是普通波动。</li>"
             "<li><b>当前根必须与基准方向同向</b>：做多要阳线 "
             "<code>c &gt; o</code>（<code>:2519</code> <code>bar_not_up</code>）。</li>"
             "<li><b>收盘要回到 v 的开盘价之上</b>：<code>c ≥ v.o</code>"
             "（<code>:2521</code> <code>not_engulfing</code>）。"
             "<span class='note'>★ 注意是 <code>v.o</code>（倒V根的<b>开盘价</b>），不是 "
             "<code>v.h</code>。所以严格讲这不叫「反包整根」，是「收回到倒V根开盘之上」。"
             "把它写成「反包」会让人以为要吃掉整根 K 的区间。</span></li>"
             "</ol>"),
            ("时钟：5m 声明，不是等到下一根 15m",
             "<p><b>声明时刻 = 信号那根 5m 自己的收盘</b>"
             "（<code>:2536-2558</code>，<code>decision_ts = cur.ts + 5m</code>，"
             "<code>claim_ts = cur.ts</code>，<code>claim_on_entry=True</code>）。"
             "<code>thesis.run(entry_bars=..., claim_on_entry=True)</code> 会在这一桶的"
             "每根 5m 上问一次 claim，命中就在<b>那根 5m 的收盘</b>挂单。</p>"
             "<p class='note'>★ 旧实现把声明推到「信号确认之后的第一根 15m」，"
             "等于硬等 10~25 分钟。真实数据上 <b>343/1053</b> 条倒V 就这样被判成 "
             "<code>already_triggered</code>（等到那根 15m 收盘，价格早已涨过触发价，"
             "再挂 BUY STOP 就是市价追单）。<b>已修。</b></p>"
             "<p class='note'>★ 修完之后 <code>already_triggered</code> "
             "<b>结构上不可能</b>出现：触发价 = <code>max(倒V高, 当前高) + 1 tick</code> "
             "&gt; 当前高 ≥ 当前收盘，也就是挂单价必然高于决策时刻的现价。</p>"
             "<p class='note'>★ <code>Plan.bar_index / bar_ts</code> 仍记 <b>15m</b>"
             "（<code>i15</code> 由 bisect 定位，<code>bar_space=&quot;15m&quot;</code>）："
             "状态机统一在 15m 收盘推进，失效判据也定义在 15m 收盘。"
             "所以是「5m 决策/声明 + 15m 状态推进」的双节奏，不是纯 5m。</p>"),
            ("价位结构",
             "<p>在 <code>max(倒V高, 当前高)</code> 上方 <b>1 个 tick</b> 挂 "
             "<b>BUY STOP</b>（<code>:2523 / :2534</code>）。"
             "镜像版对称：<code>min(倒V低, 当前低)</code> 下方 1 tick 挂 SELL STOP。</p>"
             "<p><code>ref_price</code> 传的是信号那根 <b>5m 的收盘</b>"
             "（<code>:2557</code>），不是 15m 收盘 —— 用 15m 会系统性偏高 10 分钟。</p>"),
        ],
        "gates": {"间距闸": "无", "窗口闸": "开", "整点闸": "关（已停用）",
                  "趋势背景闸": "开"},
        "stats": [
            ("做多（基准）· 免窗口闸", "61", "-0.493", "—", "—"),
            ("做空（镜像）· 免窗口闸", "44", "-0.137", "—", "—"),
        ],
        "caveat": "两条方向<b>免窗口闸后都是亏的</b>，所以它继续受窗口闸 —— "
                  "这是三条策略里唯一还在用窗口闸的。量能闸（2.2）也只对它有影响："
                  "关掉量能闸窗口从 54 增到 75，但它只会多开亏单。",
    },
    {
        "id": "ema_reject",
        "status": "已下线（2026-12-17 用户裁决 S1：STOP 追突破族暂停、下线重新研究）",
        "alias": "S-EMA",
        "short": "EMA 多次拒绝",
        "name": "下跌中继EMA多次拒绝上引线突破限价单",
        "dir_text": "做空（基准）／ 做多（镜像）",
        "order_type": "STOP",
        "clock": "15m",
        "family": "trend（趋势族：ema 打脸即失效）",
        "src": PP + ":2893 detect_ema_reject",
        "one_line": "反弹被均线反复压回，跌破拒绝根自己的低点才进场 —— 扳机是那个低点，不是均线。",
        "sections": [
            ("背景", "用户口述的完整叙事：<i>「价格失效地站上 ema20 → 几根上引线（反弹被压）"
                     "→ 跌破 ema20 往下砸 → 砸出低点 a → 反弹 → 这次可能只碰一下 ema20 "
                     "或压根没碰到就被拒 → <b>价格再次突破 a 才进场</b>。」</i>"),
            ("触发判据：先找拒绝线，再定扳机",
             "<p><b>第一步 · 选拒绝线</b>。候选线按<b>由近到远</b>逐条试："
             "<code>ema20@15m → ema50@15m → ema144@15m</code>"
             "（<code>params.REJECT_LINE_KEYS</code>，<code>:2646</code>），"
             "取<b>第一条</b>同时满足下面两条的线：</p>"
             "<ul>"
             "<li>窗口内（<code>reject_window</code>=10 根）至少有 "
             "<code>reject_min_bars</code>(=2) 次拒绝。一次「拒绝」的判据是："
             "该根同侧影线 <b>≥ <code>wick_min_pct</code> = 0.35</b>，"
             "<b>并且</b> 刺穿该线之后收盘回到线的另一侧"
             "（<code>_pierced_and_closed</code>，<code>:2593 / :2161</code>）。</li>"
             "<li><b>该线最后一次拒绝必须就是当前这根</b>（<code>:2653</code> "
             "<code>last_bar_not_a_rejection</code>）。</li>"
             "</ul>"
             "<p class='note'>★ <b>不合并计数</b>：ema20 的 1 次 + ema50 的 1 次 "
             "≠ 2 次。用户要的是「在<b>同一条</b>线上被多次拒绝」（<code>:2627-2629</code>）。"
             "合并会把两条线各自只有 1 次的弱信号也算成立。</p>"
             "<p><b>第二步 · 定扳机 a</b>。"
             "<code>struct_lookback = 0</code>（生产现值）→ "
             "<b>a = 最后一根拒绝 K 自己的低点</b>"
             "（<code>:2690-2704</code>，<code>start=i, window=[bar]</code>）。</p>"
             "<p class='note'>★★ 「往前找 10 根的最低点」是 <b>2026-11-17 改掉的老口径</b>，"
             "参数 <code>struct_lookback</code> 还在，设成 10 就能回退。"
             "改的理由是实测：全序列 488 个候选，往后走 200 根看先发生哪个 ——</p>"
             "<pre>lookback   成交   先死   同根   成交率&#10;"
             "  10       200    280     8    41.7%   &lt;- 改前&#10;"
             "   1       282    153    53    64.8%&#10;"
             " self     300    134    54    69.1%   &lt;- 现在</pre>"
             "<p class='note'>把触发定在 10 根之外，本身扔掉了约 27 个百分点的进场机会。"
             "先死的那些一分钱没亏，但也没进市场 —— 账面看起来像「没机会」。"
             "代价必须记账：同根歧义 8 → 54 条（那根 15m 里既触及挂单价又收盘穿过均线，"
             "5m 的 OHLC 没有 bar 内顺序，判不了先后），由 thesis 打 "
             "<code>ambiguous_same_bar</code> 单列，不静默按「先成交」算。</p>"),
            ("价位结构",
             "<p>在 <code>a</code> 下方 <b>1 个 tick</b> 挂 <b>SELL STOP</b>"
             "（<code>:2706-2707</code>）。镜像版在 <code>a</code> 上方 1 tick 挂 BUY STOP。</p>"),
        ],
        "gates": {"间距闸": "(>1.00%, 无上界)", "窗口闸": "关", "整点闸": "关（已停用）",
                  "趋势背景闸": "开"},
        "stats": [
            ("做空（基准）· 与 1h 同向", "70", "+0.708", "+4.01", "61%"),
            ("做空（基准）· 间距 >1.00%", "35", "+0.698", "+2.81", "60%"),
            ("做多（镜像）· 与 1h 同向", "22", "-1.10", "—", "0%"),
        ],
        "caveat": "这是<b>唯一 t 值站得住</b>的一条（t=+4.01）。但样本是单边 -37.0% 的 31 天，"
                  "做空侧天然占优；做多镜像 22 单全负是因为样本里没有上涨段，"
                  "价位结构已核对自洽（stop &lt; order &lt; target），不是倒挂 bug。",
    },
]


# ====================================================================== #
# 2026-12-11 扩充：另外 6 条策略的正文放在 strategy_doc_more.json。
#
# 为什么是 JSON 而不是继续写 Python 字面量：那 6 条的正文里有大量 <pre>、
# 反引号、中文引号，写进 Python 字符串要一层层转义，转义错一个字符就会
# 变成「页面少一段」这种只有人眼能发现的问题。JSON 由 json.load 解析，
# 结构错了当场抛异常 —— 把「静默丢内容」换成「响亮地失败」。
# 行号引用仍然写在正文里，测试照样会校验每一处引用都指向真实行。
# ====================================================================== #
_MORE_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                          "strategy_doc_more.json")


def _load_more() -> Dict[str, Any]:
    """读扩充资源。缓存一次：这个文件随包里发布，运行时不改。"""
    global _MORE_CACHE
    if _MORE_CACHE is None:
        with io.open(_MORE_PATH, encoding="utf-8") as fh:
            _MORE_CACHE = json.load(fh)
    return _MORE_CACHE


_MORE_CACHE: Optional[Dict[str, Any]] = None

_MORE = _load_more()

#: 把 6 条扩充策略接在原有 3 条后面 —— 页面上的顺序 = 执行链的归属顺序。
STRATEGIES.extend(_MORE["strategies"])

#: 策略塔里的 12 格 + 3 条其它执行链（共 15 个可点击叶）。
#: ★ `tower` 必须与 `web/static/account_flow.js` 的 `CHANNELS[].key` 一一对应，
#:   否则「塔上有一格、策略树里没有」—— 那正是用户这次发现的漏策略。
LEAVES: List[Dict[str, Any]] = _MORE["leaves"]

#: 背景节点（B-*）。
BACKGROUNDS: List[Dict[str, Any]] = _MORE["backgrounds"]

#: 信号 / 价位节点（SIG-* / PX-*）。
SIGNALS: List[Dict[str, Any]] = _MORE["signals"]

#: 参数别名（参数表里的显示名 → 别名）。
PARAM_ALIAS: Dict[str, str] = _MORE["param_alias"]

#: 关联边：策略别名 → 它依赖的闸门/参数/背景/信号。**单向声明，反向索引自动算**。
LINKS: Dict[str, Dict[str, List[str]]] = _MORE["links"]


# ====================================================================== #
# 2026-12-14 追加：「15m回调通道多」（第 11 条正文 · 第 15 个决策点）
#
# ★ 为什么正文直接写在 .py 而不写进 strategy_doc_more.json：
#   这条策略的**参数表**要同时供三处渲染 —— 策略树正文里的定稿表、
#   页面底部「参数表（生产现值）」、图谱里的参数节点。三处必须是同一份值，
#   所以先把（现为 16 行的）元组表 CHAN_PB_ROWS 写在这里，再由它派生上面三处。
#   ★ 2026-12-15 追加 3 行：「确认层 = 5m 网格」、「窗口 12h / confirm_bars 兼容位」，
#     并把「急跌闸」拆成两行（crash_tf/win_5m 与 near/top_min）后的现有结构。
#   写进 JSON 就得在 JSON 里再存一份值（第二份真源），或者在 Python 里
#   把表格字符串拼一遍（表格与总表各写一次）—— 两种都是「三处维护」。
#
# ★ 状态列的口径（与 reports/strategy_alignment_standard_2026-12-14.md 一致）：
#   「已实现」= 代码里有对应行为，且被守门测试钉住；
#   「近似」  = 有行为，但口径与参数表不完全等价；
#   「未实现」= 参数冻结了，代码里还没有这条行为（执行侧缺口）。
#   状态列里出现「未实现」不等于参数表写错 —— 它正是这张表要暴露的东西。
# ====================================================================== #

#: 「15m回调通道多」的两个代码落点（本模块内多处引用，只写一份）。
CHANPB = "ai_trader/trading/chan_pb_long.py"
MPP = "ai_trader/trading/multipin_plan.py"

#: ★ 定稿参数表 —— **唯一真源**。
#: 每行 = (环节, 参数, 取值, 代码位置, 守门测试名, 状态, 图谱别名)。
#: 取值列**逐字保留**用户定稿表，不许改写；改值必须走
#: reports/chan_pb_long_params_2026-12-14.md §8 的纪律
#: （重跑回测 → 更新报告 → 同步 production_params() 与冻结测试）。
CHAN_PB_ROWS: List[Tuple[str, str, str, str, str, str, str]] = [
    # ---------------- 趋势闸 ----------------
    ("趋势闸", "regime_ok", "e20 与 e50 同时站上 e144/e169 通道（只做多）",
     MPP + ":539 regime_ok()", "test_long_only", "已实现", "P-CHAN-REGIME"),
    # ---------------- 确认层（2026-12-15 用户裁决：跑在 5m 网格上）----------------
    ("确认层", "confirm_window_h / 5m 网格",
     "12 小时 · 确认在 **5m** 上评估（判据仍是「越过针尖」，不是收盘价变体）",
     CHANPB + ":85 · " + MPP + ":630 _confirm_index() / :616 confirm_window_ms()",
     "test_chan_pb_confirm_5m_1216.py（判据/窗口/降级/成交锚点）",
     "已实现（窗口按时间换算：15m 48 根 = 5m 144 根）", "P-CHAN-CONFIRM"),
    ("确认层", "confirm_bars（DEPRECATED）",
     "48 —— 仅在 confirm_window_h 为 None 时生效（旧口径 A/B 用）",
     CHANPB + ":88 · " + MPP + ":616 confirm_window_ms()",
     "test_production_params_frozen", "兼容位（不参与生产判定）",
     "P-CHAN-CONFIRM-LEGACY"),
    # ---------------- 急跌闸 ----------------
    ("急跌闸", "crash_tf / crash_win_5m", "5m / 18 根（1.5 小时）",
     CHANPB + ":111-115 · " + MPP + ":741 crash_ok() / :1280 crash_ok_5m()",
     "test_production_params_frozen", "已实现", "P-CHAN-CRASH-TF"),
    ("急跌闸", "crash_near / crash_top_min", "振幅 top2 须落在最近 5 根内，至少 1 根",
     CHANPB + ":112-114", "test_production_params_frozen", "已实现", "P-CHAN-CRASH-NEAR"),
    # ---------------- 数针 ----------------
    ("数针", "pin_count_trigger", "连续确认 3 根针后开火",
     CHANPB + ":89 · " + MPP + ":1100 计数处", "test_production_params_frozen",
     "已实现", "P-CHAN-PIN"),
    ("数针", "wick_atr_mult / wick_shadow_pct", "0.30 / 0.60",
     CHANPB + ":78-79", "test_production_params_frozen", "已实现", "P-CHAN-WICK"),
    # ---------------- 挂单 ----------------
    ("挂单", "entry_mode", "band60（通道 60% 分位）",
     CHANPB + ":93 · " + MPP + ":773 entry_line_at()",
     "test_production_params_frozen", "已实现", "P-CHAN-ENTRY"),
    ("挂单", "ttl / 撤单重挂", "6 根内有效，每根收盘按新 ema144 重挂",
     CHANPB + ":91（ttl）· thesis.py:2076-2081（超时撤单）· engine.py:786 _reprice_enabled()",
     "test_chan_pb_exec_1214.py（每根写 want_price / 成交用重算价）",
     "已实现", "P-CHAN-TTL"),
    # ---------------- 成交 ----------------
    ("成交", "fill_at_limit_price", "True（只按挂单价成交）",
     CHANPB + ":123", "test_production_params_frozen", "已实现", "P-CHAN-FILL"),
    # ---------------- 止损 ----------------
    ("止损", "stop_range_n", "近 10 根最大单根振幅（**无下限**），与买点极值/通道位取远者",
     CHANPB + ":101 · " + MPP + ":907 resolve_stop()",
     "test_resolve_stop_takes_the_farthest", "已实现", "P-CHAN-STOP"),
    # ---------------- 止盈（这条线没有固定止盈，只有破位离场）----------------
    ("止盈", "chan_exit_mode", "low_stop（破位不砸收盘，挂破位当根最低价）",
     CHANPB + ":117 · thesis.py:2442（成交当根打锚）/ :3028-3042（触价才平）",
     "test_chan_pb_exec_1214.py（同根不触发 / 触价平在 low）",
     "已实现", "P-CHAN-EXIT"),
    ("止盈", "break_confirm_ms", "5（有效跌破用 5m 确认）",
     CHANPB + ":104-105 · thesis.py:2988 _chan_hold_5m()",
     "test_chan_pb_exec_1214.py（3 根确认 / 破一根收回不平）",
     "已实现", "P-CHAN-BREAK"),
    # ---------------- 公共止盈（用户 2026-12-14 裁决：本策略不叠加公共止盈）----------
    ("止盈", "公共止盈（public_take_profit）", "不使用：按 kind 豁免，出场只走本策略自己的三条",
     "ai_trader/trading/policy.py:214 is_public_tp_exempt()",
     "test_production_params_frozen（policy.is_public_tp_exempt(KIND) is True）",
     "已实现", "P-CHAN-NOTP"),
    # ---------------- 时间 / 成本 ----------------
    ("时间", "horizon", "192 根 = 48 小时",
     CHANPB + ":121 · thesis.py:844 chan_horizon_bars_of()",
     "test_chan_pb_exec_1214.py（第 192 根才平 / 191 根不平）",
     "已实现（按 15m 根数计，非墙钟；进程停机不补算）", "P-CHAN-HORIZON"),
    ("成本", "cost_pct", "0.07%（maker 0.02 + taker 0.05）",
     CHANPB + ":125", "test_production_params_frozen",
     "近似：生产按真实费率 fee_maker / fee_taker", "P-CHAN-COST"),
]


def _chan_pb_param_name(stage: str, key: str) -> str:
    """参数在页面总表里的显示名：「通道多 环节 参数名」（唯一、可反查）。"""
    return "通道多 %s %s" % (stage, key)


def _chan_pb_table() -> str:
    """把 CHAN_PB_ROWS 渲染成对齐表。

    前三列 = 用户定稿表（**逐字**），后三列 = 对齐三列
    （代码位置 / 守门测试 / 状态）。渲染与总表同源，所以「页面上的值」
    与「参数总表里的值」不可能各写一份。
    """
    body = []
    for stage, key, val, where, test, status, _alias in CHAN_PB_ROWS:
        body.append(
            "<tr><td><b>%s</b></td><td><code>%s</code></td><td>%s</td>"
            "<td class='src'>%s</td><td class='src'>%s</td><td>%s</td></tr>"
            % (stage, key, val, where, test, status))
    return ("<table class='st'><thead><tr>"
            "<th>环节</th><th>参数</th><th>取值</th>"
            "<th>代码位置</th><th>守门测试</th><th>状态</th>"
            "</tr></thead><tbody>" + "".join(body) + "</tbody></table>")


CHAN_PB_STRATEGY: Dict[str, Any] = {
    "id": "chan_pb",
    "alias": "S-CHANPB",
    "tower": "—",
    "short": "15m回调通道多",
    "name": "15m回调通道多（15m 通道回踩限价，只做多）",
    "dir_text": "<b>只做多</b>（焊死：<code>MpinParams.allow_short=False</code>，"
                "误传 side=down 直接抛 <code>ValueError</code>，不静默返回空单）",
    "order_type": "LIMIT（挂单 = 通道 60% 分位 band60，ttl 6 根 15m）",
    "clock": "15m 判定 / 15m 声明（每根收盘后决策，只用已收盘数据）",
    "family": "reversal（反转族：急跌砸坑 → 探针被吞没 → 通道上方接回踩）",
    "src": CHANPB + ":production_params / detect_long",
    "one_line": "急跌砸出坑、冲高探针被更晚的针吞没之后，价格回踩到 EMA144/169 通道时"
                "挂限价做多 —— <b>不设固定止盈</b>，破位改挂破位当根最低价止损。",
    "sections": [
        ("背景",
         "<p>这条是 MPIN（多针吞没通道回踩限价单）的<b>只做多</b>生产形态，"
         "kind 固定为 <code>15m回调通道多</code>（<code>" + CHANPB + ":53</code>）。"
         "它<b>不是</b> MPIN 方向开关的一个取值：kind 不同、参数不同，"
         "止盈豁免与连亏阈值都按 kind 各查各的 —— 混用会让两条策略的读数并进同一个格子。</p>"
         "<p>2026-12-14 在 15m 上收敛：107 笔、净 +0.4285%、t=1.68。"
         "定稿过程与全部候选口径见 "
         "<span class='src'>reports/chan_pb_long_params_2026-12-14.md</span>。</p>"),

        ("定稿参数表（唯一事实来源）",
         _chan_pb_table() +
         "<p class='note'>★ 前三列是用户定稿表，<b>逐字保留</b>；后三列是「对齐三列」。"
         "<b>填不满后三列就是没对齐</b> —— 后三列里出现「未实现 / 近似 / —（无）」的行，"
         "就是这条策略还差的东西（逐条列在下面的「接线状态」）。"
         "字段规范与审查方法见 "
         "<span class='src'>reports/strategy_alignment_standard_2026-12-14.md</span>。</p>"
         "<p class='note'>★ 这张表的值由 <code>CHAN_PB_ROWS</code> 一处派生，"
         "与 <code>production_params()</code> 由 "
         "<code>test_chan_pb_long_1214.py::test_production_params_frozen</code> 逐项对住；"
         "页面底部「参数表（生产现值）」也是同一份元组渲染的 —— "
         "不允许在别处再抄一份值。</p>"),

        ("流程（研究口径 → 代码位置）",
         "<ol>"
         "<li><b>趋势闸</b>：ema20 与 ema50 <b>整组</b>站上通道（&gt; max(ema144, ema169)）；"
         "不成立 → 状态与计数一起重置（<code>" + MPP + ":539</code>）。</li>"
         "<li><b>数针</b>：站上期间每出现一根「确认过的针」计数 +1。"
         "针 = 上影 ≥ 0.30 × 中位 ATR14 且 上影/振幅 ≥ 0.60 且 上影 ≥ 下影；"
         "确认 = 之后 48 根内某根 high 越过针尖（<code>:802</code> 计数处）。</li>"
         "<li><b>急跌闸</b>：5m / 18 根窗口里「振幅 top2」至少 1 根落在最近 5 根内。"
         "不通过则不出单但<b>计数保留</b>（<code>:513</code> / <code>:965</code>）。"
         "★ 生产必须传 5m 序列：传 None 会退回 15m 口径，那是另一条策略。</li>"
         "<li><b>第 3 根针</b> → 挂限价买单，价 = 通道 60% 分位 band60，ttl 6 根"
         "（<code>:570</code> entry_line_at）。</li>"
         "<li><b>撤单重挂</b>：每根 15m 收盘按新通道重算挂单价，并复查买点是否仍有效"
         "（通道下移穿破则作废）。</li>"
         "<li><b>成交</b>：价格触及挂单价 → 按<b>挂单价</b>成交（守约口径，不许拿跳空的 open）。</li>"
         "<li><b>止损</b>：近 10 根<b>单根振幅的最大值</b>（没有下限兜底），"
         "与「上一次买点极值 / 通道下沿外」取<b>远</b>者"
         "（<code>:641</code> resolve_stop —— 候选里取最远，只会推远、绝不收紧；"
         "单笔风险金额固定，止损推远时仓位自动变小；止损越窄杠杆越高 —— "
         "杠杆 = 单笔风险 ÷ 止损距离，逐笔算出，<b>不是常数</b>）。</li>"
         "<li><b>破位</b>：「收盘破通道下沿 + 3 根 5m 确认」= 有效跌破。"
         "成交当根就破位 → 改挂「破位当根最低价」止损（low_stop），触到才平；"
         "其余破位按确认那根的收盘价平。</li>"
         "<li><b>48h</b>：成交后 192 根 15m 仍没触发止损/破位 → 市价平"
         "（<code>:106</code> horizon）。</li>"
         "</ol>"
         "<p><b>没有固定止盈</b>，而且公共止盈必须<b>按 kind</b> 豁免：这条线右尾极肥"
         "（正收益集中在少数几笔），任何固定点数止盈都在砍右尾 —— "
         "600 点尖峰止盈实测把 t 从 1.98 打到 1.15。"
         "豁免<b>不按方向</b>查（<code>policy.is_public_tp_exempt</code>）。</p>"),

        ("为什么只做多（数据 + 机制）",
         "<p>同一组参数、同一段样本（107 笔）拆方向：</p>"
         "<pre>做多   +0.851%（净）&#10;"
         "做空   −0.002%（净，约等于零）&#10;"
         "合计   +0.4285% / t=1.68（去最大一笔 t=1.38、去最大三笔 t=0.65）</pre>"
         "<p>也就是说这条线的<b>全部</b>正收益来自做多那一半，做空那一半是把噪音当信号。"
         "机制上也对得上：这套形态买的是「砸下来之后的反弹回踩」，"
         "反过来用（冲高后在通道下方接回落）没有对应的资金行为支撑，"
         "它只是同一个模板的镜像，而镜像那侧没有边际。</p>"
         "<p>所以「只做多」不是偏好，是用代码<b>焊死</b>的约束："
         "<code>allow_short=False</code>（<code>" + CHANPB + ":112</code>），"
         "探测做空直接抛 <code>ValueError</code>；<code>detect_long()</code> 只调 up 方向，"
         "返回前再 filter 一次 <code>is_long</code>，并把信号 kind 重新盖章成这条策略的 kind。</p>"
         "<p class='note'>★ 为什么抛异常而不是返回空列表：返回空列表时，"
         "「方向写反」在观测面上与「这段时间没信号」长得一模一样 —— "
         "那正是本项目反复吃亏的静默失效。</p>"),

        ("接线状态（真实状态，不许含糊）",
         "<p><b>✓ 已接线</b>（2026-12-14 T265/T266；2026-12-15 复核）："
         "<code>plan_source.PlanSource.plans()</code> 里<b>有</b>"
         "<code>_chan_pb_plans()</code> 的调用点"
         "（<span class='src'>ai_trader/trading/plan_source.py:719-746</span>），"
         "受 <code>STANDALONE_KINDS</code> + <code>CHAN_PB_ENABLED</code> 双闸控制；"
         "执行侧由 <span class='src'>ai_trader/trading/thesis.py</span> 的 chan_pb "
         "分支负责（每根 15m 重算挂单价 / 3 根 5m 确认有效跌破 / low_stop 触价平 / "
         "192 根时间上限），五列状态已落库，由 "
         "<code>tests/test_chan_pb_exec_1214.py</code> 钉住。</p>"
         "<p class='note'>★ 本节 2026-12-14 写的是「<b>未接线</b>」，并用 "
         "<code>test_plan_source_adapter_is_skeleton_only</code> 把那个状态钉住 —— "
         "那条测试的约定是「真接上的那天它会红」。它确实红了，然后被翻成 "
         "<code>test_plan_source_adapter_is_wired</code>：现在钉的是<b>反面</b>——"
         "调用点必须真的存在（AST 判调用，不认注释），且开关必须真的是产出门"
         "（<code>CHAN_PB_ENABLED=False</code> 时一条都不许出）。</p>"
         "<p><b>这一轮漏的不是代码，是观测面。</b>接线之后 web 端没人回来补："
         "<code>static/account_flow.js</code> 的 <code>CHANNELS</code> 里没有这一格，"
         "于是账户流场<b>看不见它在跑</b> —— 它的成交没有归属格，"
         "并且页面还在说「未接线」。2026-12-15 补齐，由 "
         "<code>tests/test_web_strategy_sync_1214.py</code> 钉住；"
         "那一份就是「漏了哪一处必须红」的清单，"
         "见 <span class='src'>reports/strategy_alignment_standard_2026-12-14.md §9</span>。</p>"),
    ],
    "gates": {
        "趋势闸": "ema20 与 ema50 整组站上 e144/e169 通道（只做多）",
        "急跌闸": "5m / 18 根（振幅 top2 落在最近 5 根内，至少 1 根）",
        "窗口闸": "关（无背景形态，自带数针 + 吞没确认）",
        "整点闸": "关（已停用）",
    },
    "stats": [],
    "stats_note": "本页不复算这条策略的统计。定稿数字来自独立研究管道："
                  "107 笔、净 +0.4285%、t=1.68；拆方向 做多 +0.851% vs 做空 −0.002%"
                  "（reports/chan_pb_long_params_2026-12-14.md §2–§4）。"
                  "★ t=1.68 <b>没过</b>指南 §6 的 t&gt;2，去最大三笔 t=0.65 —— "
                  "正收益集中在 3 笔上。仓位口径：<b>6 折 = 12% 单笔风险</b>"
                  "（2026-12-16 用户裁决「单笔风险是系统级的……仓位可以打 6 折！"
                  "也就是 12%，我愿意冒这个风险」；系统 <code>sizing.risk_pct</code> "
                  "保持 20 不动，<code>POSITION_MULT[KIND_CHAN_PB] = 0.6</code>）。"
                  "依据：生产口径 45 笔 / +212.79U、去最大一笔 −22.88U，"
                  "最大回撤 −249.07U = 2.5 倍本金（10.57R，14 连亏）；"
                  "按 20% 单笔风险第 7 笔只剩 3.9U、第 8 笔归零，"
                  "12% 下回撤约 −1.27 倍本金（用户明确接受该风险）。"
                  "不降档不等于证据够：仍不建议加仓、不建议继续调参。",
    "caveat": "① <b>已接线</b>（2026-12-15 复核）：plan_source 里有调用点、"
              "thesis 有 chan_pb 执行分支；本节 2026-12-14 写的「未接线」已过期。"
              "★ 但「接线」≠「看得见」：账户流场塔位是 2026-12-15 才补上的，"
              "在那之前它的成交在观测面上<b>没有归属格</b>。"
              "② <b>不设固定止盈</b>，且必须<b>按 kind</b> 豁免公共止盈 —— 按方向查是错的。"
              "③ 参数选择次数已多（挂单价 band60、止损取最远、止损下限 0.21%→0.8%→"
              "（2026-12-14 用户裁决）整个下限概念被删除，都在同一份数据上选过），"
              "t=1.68 本身不过线、去最大三笔掉到 0.65，"
              "<b>不宜继续调参</b>，也不要把「+0.851%」当成已验证的正期望。"
              "④ <b>止损口径三处三种说法</b>：<code>resolve_stop</code> 的 docstring 写"
              "「近 3 根 ATR 最大值（v1 定稿口径）」，同一段代码上方的注释写"
              "「近 range_lookback 根」，而参数 <code>stop_range_n=10</code> 且函数体取的是"
              "<b>单根 high−low 的最大值</b>（不是 ATR 均值）。"
              "以<b>参数 + 函数体</b>为准（标准文档 §5 反例 1 就是这个案子）。",
}

#: 第 11 条正文接在 MPIN 之后 —— 页面顺序 = 执行链归属顺序（非塔链排在最后）。
STRATEGIES.append(CHAN_PB_STRATEGY)

#: 参数总表：由 CHAN_PB_ROWS **派生**，不另抄一份值。
PARAMS.extend(
    (_chan_pb_param_name(stage, key), val, where)
    for stage, key, val, where, _test, _status, _alias in CHAN_PB_ROWS)

#: 参数别名：让它成为图谱里的参数节点（点策略能点亮它，点它能反查谁在用）。
PARAM_ALIAS.update(
    {_chan_pb_param_name(stage, key): alias
     for stage, key, _val, _where, _test, _status, alias in CHAN_PB_ROWS})

GATES.extend([
    {"key": "21", "alias": "G-CHAN-REGIME", "name": "通道趋势闸 regime_ok",
     "where": MPP + ":539",
     "what": "ema20 与 ema50 <b>整组</b>站上通道（&gt; max(ema144, ema169)）才允许做多；"
             "不成立时状态与计数一起重置。",
     "line": "用通道上沿/下沿而不是单根均线：ema144 与 ema169 缠绕时，"
             "单根均线会给出方向反复的假信号"},
    {"key": "22", "alias": "G-CHAN-CRASH", "name": "5m 急跌闸 crash_ok / crash_ok_5m",
     "where": MPP + ":741",
     "what": "只有「刚砸下来」的行情才挂单：5m / 18 根窗口里振幅 top2 至少 1 根落在"
             "最近 5 根内。不通过 → 不出单，但<b>计数保留</b>（不是清零）。",
     "line": "窗口口径是 5m 不是 15m（crash_tf=5m）；detect_long 传 fine5=None 会退回"
             "15m 口径 —— 那是另一套口径，不是同一条策略"},
])

LINKS["S-CHANPB"] = {
    "gates": ["G-CHAN-REGIME", "G-CHAN-CRASH"],
    "params": [row[6] for row in CHAN_PB_ROWS],
    "backgrounds": ["B-UPTREND"],
    "signals": ["SIG-LIMIT-BUY", "PX-STOP", "PX-R"],
}

# ====================================================================== #
# 「熊市1h反弹ema200做空」（2026-12-16 用户裁决单独上线；T272 web 12 项同步）
# ====================================================================== #
#: 「熊市1h反弹ema200做空」的代码落点。
BEAR1H = "ai_trader/trading/bear_1h_short.py"

#: ★ 定稿参数表 —— 唯一真源（取值与 BearShortParams.production_params() 逐项对齐，
#: 由 tests/test_bear_1h_short_1216.py::test_production_params_frozen 钉住；
#: 改值必须走 reports/bear_1h_short_params_2026-12-16.md §8 的纪律）。
BEAR_1H_SHORT_ROWS: List[Tuple[str, str, str, str, str, str, str]] = [
    ("背景", "ema_trend_a / ema_trend_b / ema_slow",
     "144 / 169 / 200（空头排列：e144 < e169 < e200）",
     BEAR1H + ":70-72", "test_production_params_frozen", "已实现", "P-BEAR-EMA"),
    ("背景", "bg_no_cross_bars", "200（三线最近 200 根内无交叉）",
     BEAR1H + ":74 / :190 bg()", "test_production_params_frozen", "已实现", "P-BEAR-BGM"),
    ("事件", "touch_tau_pct",
     "0.3%（E2 touch：below-run 中 high ≥ e200×(1+0.3%) 且收盘 < e200 → 下一根收盘入场）",
     BEAR1H + ":76 / :166 detect_events", "test_touch_and_phase_events", "已实现",
     "P-BEAR-TAU"),
    ("事件", "rebound_min_pct", "4.0%（反弹强度：反抽高点 / 跌破以来最低 − 1 ≥ 4%）",
     BEAR1H + ":78 / :166 detect_events", "test_production_params_frozen", "已实现",
     "P-BEAR-REB"),
    ("门控", "gate_tf_ms / gate_zigzag_th", "4h / 15%",
     BEAR1H + ":80-81 / :307 zigzag4h", "test_gate_live_band_excluded", "已实现",
     "P-BEAR-GATETF"),
    ("门控", "gate_struct / gate_th_w", "weekly10 / 10%（周线枢轴带）",
     BEAR1H + ":83-84 / :328 weekly_pivots", "test_gate_live_band_excluded", "已实现",
     "P-BEAR-GATESTRUCT"),
    ("门控", "gate_dd_max_pct",
     "30%（自上一个已确认 4h 超周期摆动高回撤 ≥ 30% 才放行；live 带不算）",
     BEAR1H + ":86 / :571 big_drawdown / :602 gate_open",
     "test_gate_live_band_excluded / test_gate_fail_closed", "已实现", "P-BEAR-GATEDD"),
    ("出场", "exit_tf_ms / exit_vol_window / exit_vol_rank",
     "30m / 48 根 / top1（30m 桶量 ≥ 前 48 根 30m 最大量 → 该 30m 收盘平）",
     BEAR1H + ":88-90 / :617 vol_thresholds · thesis.py:3118 _bear_vol_exit",
     "test_thesis_limit_fill_then_vol_exit", "已实现（需 15m volume 透传）", "P-BEAR-VOL"),
    ("出场", "止损",
     "15m high ≥ stop → 按 stop 价平（同根先到止损算止损）；stop = 事件反弹高点",
     "thesis.py 粗周期 FILLED 分支（chan= 关掉其它通用出场）",
     "test_thesis_no_vol_no_exit_then_stop", "已实现", "P-BEAR-STOP"),
    ("出场", "target_price", "0（无固定止盈；公共止盈按 kind 豁免）",
     "policy.py:270 KIND_POLICY_EXTRA（public_tp_exempt=True）",
     "test_production_params_frozen（policy.is_public_tp_exempt(KIND) is True）",
     "已实现", "P-BEAR-NOTP"),
    ("时间", "horizon / stale", "不设（to_thesis 对本 kind 置 horizon_min=0、stale_distance=0）",
     "pending_plan.py:4078 / :4134", "test_to_thesis_zeroes_horizon_and_stale", "已实现",
     "P-BEAR-HORIZON"),
    ("方向", "direction", "只做空（DOWN）", BEAR1H + ":94", "test_kind_and_name",
     "已实现", "P-BEAR-DIR"),
    ("成本", "cost_pct", "0.07%（maker 0.02 + taker 0.05）", BEAR1H + ":92 cost_pct",
     "test_production_params_frozen", "近似：生产按真实费率 fee_maker / fee_taker",
     "P-BEAR-COST"),
]


def _bear_1h_short_param_name(stage: str, key: str) -> str:
    """参数在页面总表里的显示名：「熊市做空 环节 参数名」（唯一、可反查）。"""
    return "熊市做空 %s %s" % (stage, key)


def _bear_1h_short_table() -> str:
    body = []
    for stage, key, val, where, test, status, _alias in BEAR_1H_SHORT_ROWS:
        body.append(
            "<tr><td><b>%s</b></td><td><code>%s</code></td><td>%s</td>"
            "<td class='src'>%s</td><td class='src'>%s</td><td>%s</td></tr>"
            % (stage, key, val, where, test, status))
    return ("<table class='st'><thead><tr>"
            "<th>环节</th><th>参数</th><th>取值</th>"
            "<th>代码位置</th><th>守门测试</th><th>状态</th>"
            "</tr></thead><tbody>" + "".join(body) + "</tbody></table>")


BEAR_1H_SHORT_STRATEGY: Dict[str, Any] = {
    "id": "bear_1h_short",
    "alias": "S-BEAR1H",
    "tower": "—",
    "short": "熊市1h反弹ema200做空",
    "name": "熊市1h反弹ema200做空（1h 反弹到 EMA200 跌破做空，只做空）",
    "dir_text": "<b>只做空</b>（DOWN，研究只覆盖做空侧；反向没有样本）",
    "order_type": "LIMIT（SELL 挂单 = 事件 1h 收盘价；止损 = 事件反弹高点）",
    "clock": "1h 判定（只在 1h 收盘 :45 那根 15m 判；只用已收盘数据）",
    "family": "reversal（反转族：反弹到 e200 下方破位 → 做空回归）",
    "src": BEAR1H + ":production_params / evaluate",
    "one_line": "熊市里 1h 反弹到 EMA200 附近（E1 反抽失败 / E2 触碰 0.3%）就做空，"
                "大结构（4h 枢轴高）回撤 ≥ 30% 才放行，30m 放量（≥ 前 48 根最大量）平仓。",
    "sections": [
        ("背景",
         "<p>2026-12-16 用户裁决「单独上，策略名：熊市1h反弹ema200做空，按照策略标准做上线开发」。"
         "定稿口径 <b>v13 因果</b>（10–12 的 15m 结构早入场层有前视，已删除）："
         "事件按 1h 收盘价入场；门控 = 4h 枢轴高回撤 ≤ −30%；"
         "出场 = 止损（15m high ≥ stop）+ 30m 放量（≥ 前 48 根 30m 最大量，该 30m 收盘平），"
         "<b>不设固定止盈</b>。参数与口径 "
         "<span class='src'>reports/bear_1h_short_params_2026-12-16.md</span>；"
         "§6 审查 <span class='src'>reports/bear_1h_short_standard_audit_2026-12-16.md</span>；"
         "止盈研究 <span class='src'>reports/bear_1h_short_tp_1216.md</span>。</p>"),
        ("定稿参数表（唯一事实来源）",
         _bear_1h_short_table() +
         "<p class='note'>★ 取值由 <code>BEAR_1H_SHORT_ROWS</code> 一处派生，"
         "与 <code>production_params()</code> 由冻结测试逐项对住。</p>"),
        ("流程（研究口径 → 代码位置）",
         "<ol>"
         "<li><b>背景闸</b>：e144 &lt; e169 &lt; e200，且三线最近 200 根内无交叉；"
         "不成立不出事件（<code>" + BEAR1H + ":190 bg()</code>）。</li>"
         "<li><b>事件</b>：E1 phase = 反抽上穿 e200 后第一次收盘跌回 e200 下方"
         "（且反抽高点低于前高、反弹强度 ≥ 4%）；E2 touch = below-run 里 high 触及 "
         "e200×(1+0.3%) 且收盘仍在 e200 下方、下一根收盘仍 &lt; e200 → 该下一根收盘入场。"
         "stop = 事件反弹高点（<code>:166 detect_events</code>）。</li>"
         "<li><b>门控</b>：4h 枢轴带（weekly10 / 10% / 15% ZigZag），"
         "自上一个<b>已确认</b> 4h 超周期摆动高回撤 ≤ −30% 才放行；"
         "live 带（未确认）不参与计算，数据不足直接关门（fail-closed）"
         "（<code>:571 big_drawdown / :602 gate_open</code>）。</li>"
         "<li><b>挂单</b>：只在 1h 收盘 :45 那根 15m 判，SELL LIMIT @ 事件 1h 收盘价；"
         "下一根 15m 起 15m high ≥ 挂单价成交（<code>plan_source.py:575 _bear_1h_short_plans</code>）。</li>"
         "<li><b>出场</b>：① 15m high ≥ stop → stop 价平；"
         "② 30m 桶量（两根 15m v 之和）≥ 前 48 根 30m 最大量 → 该 30m 收盘平"
         "（<code>thesis.py:3118 _bear_vol_exit</code>）；"
         "无固定止盈、无时间闸、无 ema 失效（chan= 关掉其它通用出场）。</li>"
         "</ol>"),
        ("接线状态（真实状态，不许含糊）",
         "<p><b>✓ 已接线</b>（2026-12-16）：<code>plan_source.PlanSource.plans()</code> 调 "
         "<code>_bear_1h_short_plans()</code>（<span class='src'>plan_source.py:968</span>），"
         "受 <code>STANDALONE_KINDS</code> + <code>BEAR_1H_SHORT_ENABLED</code> 双闸控制；"
         "thesis 有 bear_vol_spike 分支；engine 透传 15m volume（<code>_Bar.v</code>）。"
         "守门测试 <code>tests/test_bear_1h_short_1216.py</code>（13）+ "
         "<code>tests/test_bear_1h_short_wiring_1216.py</code>（9）。</p>"
         "<p><b>Web 端同步</b>：本条（正文 + 参数表 + 决策点 + 账户流场塔位）2026-12-16 T272 补齐，"
         "由 <code>tests/test_web_strategy_sync_1216.py</code> 钉住。</p>"),
        ("§6 统计门槛（未达标，用户裁决单独上线）",
         "<p>2026 门控 n=23 胜 17 总 +463.7U 去最大 +361.9U t=+3.12；"
         "2025 门控 n=9 胜 2 总 −7.8U t=−0.08。成本 0.12% 后 2026 t=+3.07；"
         "去最大 2026 t=+2.97；但 <b>2026 1–7 月 t=+0.68</b>（收益 83% 在 11–12 月）、"
         "<b>出场窗 W 邻域不平滑</b>（W=16/24/48/96 → +231/+230/+464/+614U）、"
         "SOL 2026 为负（−4.8U）。<b>§6 未达标</b>；"
         "用户 2026-12-16 知情裁决「单独上线」。</p>"
         "<p>新增止盈研究（用户口径「4h 收盘跌幅&gt;5% 或 1h 跌幅&gt;2500 点」）："
         "2026 门控 23 笔 <b>0 次</b>提前触发；2025 9 笔 1 次 ΔU −3.3；"
         "阈值网格里任何能触发的阈值 ΔU 全为负 → <b>不接入</b>"
         "（<span class='src'>reports/bear_1h_short_tp_1216.md</span>）。</p>"),
    ],
    "gates": {
        "空头背景闸": "e144<e169<e200 且 200 根内无交叉（E1/E2 事件的前提）",
        "大结构门控": "4h 已确认枢轴高回撤 ≥ 30% 才放行（live 带不算）",
        "放量出场": "30m 桶量 ≥ 前 48 根 30m 最大量 → 该 30m 收盘平（不是止盈）",
        "窗口闸": "关（只在 1h 收盘 :45 判）",
        "整点闸": "关（已停用）",
    },
    "stats": [],
    "stats_note": "本页不复算这条策略的统计。定稿数字来自独立研究管道："
                  "2026 门控 n=23 胜 17 总 +463.7U 去最大 +361.9U t=+3.12；"
                  "2025 门控 n=9 胜 2 总 −7.8U 去最大 −91.7U t=−0.08"
                  "（reports/bear_1h_short_params_2026-12-16.md）。"
                  "★ §6 未达标（2025 年不灵、2026 收益 83% 集中在 11–12 月、"
                  "出场窗 W 邻域不平滑），用户 2026-12-16 知情裁决单独上线。",
    "caveat": "① 只做空；不做多做空反向。"
              "② 入场用 SELL LIMIT @ 事件 1h 收盘价（价格不回踩则不成交，研究按收盘价必成交）——"
              "生产比研究略保守。"
              "③ 30m 放量出场依赖 15m volume 透传；行情源 volume 为 0 时只有止损。"
              "④ 无固定止盈、公共止盈按 kind 豁免；horizon/stale 均置 0。"
              "⑤ 2026 利润集中在 11–12 月一次下跌，SOL 为负；不宜据此加仓或继续调参。",
}

STRATEGIES.append(BEAR_1H_SHORT_STRATEGY)

PARAMS.extend(
    (_bear_1h_short_param_name(stage, key), val, where)
    for stage, key, val, where, _test, _status, _alias in BEAR_1H_SHORT_ROWS)

PARAM_ALIAS.update(
    {_bear_1h_short_param_name(stage, key): alias
     for stage, key, _val, _where, _test, _status, alias in BEAR_1H_SHORT_ROWS})

GATES.extend([
    {"key": "23", "alias": "G-BEAR-BG", "name": "空头背景闸（e144<e169<e200 且无交叉）",
     "where": BEAR1H + ":190 bg()",
     "what": "e144 &lt; e169 &lt; e200，且三线最近 200 根内无交叉；"
             "不成立就不产生 E1/E2 事件。",
     "line": "背景没摆好时任何「反弹失败」都是噪音 —— 这是只做空的理由"},
    {"key": "24", "alias": "G-BEAR-GATE", "name": "大结构回撤门控 dd ≤ −30%",
     "where": BEAR1H + ":571 big_drawdown / :602 gate_open",
     "what": "自上一个<b>已确认</b> 4h 超周期摆动高回撤 ≤ −30% 才放行；"
             "live 带（未确认）不参与，数据不足 fail-closed（关门）。",
     "line": "只在大结构已经跌下来的熊市段出手；2026 门控后 23 笔、无门控 44 笔 "
             "（+463.7U vs +377.5U），门控同时挡住 2025 的假信号"},
    {"key": "25", "alias": "G-BEAR-VOL", "name": "30m 放量出场（不是止盈）",
     "where": "thesis.py:3118 _bear_vol_exit",
     "what": "30m 桶量（两根 15m v 之和）≥ 前 48 根 30m 最大量 → 该 30m 收盘平。"
             "无固定止盈、无时间闸。",
     "line": "砸盘最狠的那根 30m 往往也是量能最大的一根 —— 放量出场就是「跌透了就走」；"
             "新增跌幅止盈（4h&gt;5% / 1h&gt;2500 点）实测 2026 零触发、能触发的阈值全部更差"},
])

LINKS["S-BEAR1H"] = {
    "gates": ["G-BEAR-BG", "G-BEAR-GATE", "G-BEAR-VOL"],
    "params": [row[6] for row in BEAR_1H_SHORT_ROWS],
    "backgrounds": ["B-DOWNTREND"],
    "signals": ["SIG-LIMIT-SELL", "PX-STOP", "PX-R"],
}

# ====================================================================== #
# 第 15 个决策点（S-CHANPB）搬家了：**它现在住在 strategy_doc_more.json**
#
# 2026-12-15：这条策略已经进塔（tower = "chan_pb"，与 account_flow.js 的
# CHANNELS 键逐字相同），所以它的叶子跟其它 14 个决策点一样落在 JSON 的
# `leaves` 里 —— 那里才是「决策点清单」的资源。写在 .py 里追加会让
# 「叶子在不在 JSON」这件事有两套答案，下一次加策略就得记住两个地方。
#
# ★ 当初留在 .py 追加、且 tower 写 "—" 的理由是「未接线」：
#   plan_source 只有适配器骨架、plans() 没有调用点，放进 CHANNELS 只会多一格
#   永远为 0 的空转。2026-12-14 T265 把 _chan_pb_plans() 接进 plans() 之后，
#   那个理由不再成立 —— 它真的在出单，观测面上就必须有它一格。
#
# ★ 参数别名（PARAM_ALIAS）与关联边（LINKS["S-CHANPB"]）**仍然留在这个模块**：
#   它们由 CHAN_PB_ROWS 一份元组表**派生**（见下面两处 update）。搬进 JSON
#   就等于存第二份值 —— 改参数时要改两处，漏一处不报错，只会让图谱点亮错节点。
# ====================================================================== #


DEFECTS: List[Dict[str, Any]] = [
    {"id": "why", "sev": "中", "status": "已修",
     "title": "三引线的失败原因记错候选",
     "where": PP + ":2404-2418",
     "what": "找不到 A 时，<code>why</code> 在 for 循环里每轮被覆盖，返回的是"
             "<b>最远那个候选</b>（k 最大）的拒绝原因，不是最近的。",
     "impact": "实盘例：2026-12-04 17:40 的三引线，k=0 的 A 是「影线只有 4.7%」"
               "（<code>ref_wick_too_short</code>），k=2 的 A 是「中间根不在 A 之内」"
               "（<code>not_inside_bar</code>）—— 最终报出来的是后者。"
               "于是一个<b>影线问题在日志里看起来像 inside bar 问题</b>，排查方向直接错。",
     "fixed": "候选原因按 k 升序记录，返回 <code>why_by_k[0]</code>（最小 k = 最近）。"
              "其余候选走 <code>notes</code> 出参 + DEBUG 日志，<b>不进 stats</b> —— "
              "把候选维拼进 stats 键会让键数按「候选数 × 原因数」翻倍，"
              "而其中绝大多数是同一原因重复。",
     "proof": "变异证明：改回 <code>why_by_k[-1]</code> → "
              "<code>test_wicks_inside_bar_between_breaks_the_structure</code> 必红。"},
    {"id": "docstring", "sev": "高", "status": "已修",
     "title": "两个探测器的 docstring 与实现矛盾",
     "where": PP + ":2238 起 / :2488 起",
     "what": "三引线 docstring 写「换成纯位置关系，<b>没有可调百分比</b>」，"
             "但实现里有 <code>min_wick_ratio=0.10</code> 且对 A、B 两根都生效；"
             "倒V docstring 写「把 5m 信号映射到信号确认之后的<b>第一根 15m</b>」，"
             "但实现已改成 5m 双节奏、且那个行为正是被修掉的 bug。",
     "impact": "这是本页第一版三处错误里的两处 —— 照 docstring 抄就会写出与代码相反的描述。"
               "<b>docstring 过期比没有 docstring 更危险</b>：它读起来完全可信。",
     "fixed": "两段都按函数体重写，并在末尾注明「判据以函数体为准」。"
              "<code>PendingParams</code> 字段注释里同一句假话也一并校正。"
              "倒V 的旧行为标注为<b>已修</b>，不再写成现状。",
     "proof": "变异证明：把「没有可调百分比」当<b>现状</b>写回去 → 该句在 docstring 里"
              "出现 2 次 → 测试必红。同一句假话在 <code>PendingParams</code> 字段注释里"
              "也被同样钉住。"
              "docstring 里那句话<b>只允许出现一次</b>，且必须以「本段以前写」的校正"
              "语气出现；将来把假话当现状写回去，次数变成 2 → 测试红。"},
    {"id": "param_alias", "sev": "中", "status": "已修",
     "title": "wick_tolerance_bars 一参两义",
     "where": PP + ":2257 → :2305 / :2381",
     "what": "<code>tol_bars = wick_tolerance_bars</code>（生产值 2）在两处被复用："
             "① <code>for k in range(0, tol_bars + 1)</code> —— A 与 B 之间允许夹几根 "
             "inside bar；② <code>series[max(0, j - tol_bars):j]</code> —— 判断 "
             "「A 是不是扫出来的新低」时往前比较几根。",
     "impact": "两个语义毫不相干的量共用同一个参数。谁把 <code>wick_tolerance_bars</code> "
               "从 2 调到 3（很自然的调参动作），<b>扫新低的窗口会同时从 2 根变成 3 根</b>，"
               "「假突破」的定义被静默改写，而且<b>不报错、日志里也看不出来</b> —— "
               "只是形态数量变了。这正是本仓库反复出问题的那一类「一个参数两个含义」。",
     "fixed": "拆出独立参数 <code>sweep_lookback_bars</code>，默认 2 = 拆分前的等价值，"
              "<b>行为零变化</b>。以后调 inside bar 容忍不再牵动扫新低窗口。",
     "proof": "变异证明：把 <code>_prev</code> 改回 <code>tol_bars</code> → "
              "<code>test_sweep_lookback_is_its_own_parameter</code> 必红（它用三组只差一个"
              "维度的参数证明「改 tol 不许改变扫新低判定」）。"},
    {"id": "minmax", "sev": "低", "status": "已修",
     "title": "三引线定价里的 min()/max() 是死分支",
     "where": PP + ":2416-2432",
     "what": "口袋判据保证 <code>B.low &gt; A.low</code>，因此 "
             "<code>min(A.low, B.low)</code> 恒等于 <code>A.low</code>，另一支永远取不到。",
     "impact": "不会算错价，但读代码时会以为「在两根引线的极值里挑更深的那个」。"
           "一旦哪天放宽口袋判据，这行会<b>静默改变定价</b>且不报错。",
     "fixed": "直接写 <code>base = float(a.l)</code>，并<b>同时加断言</b>钉住前提："
              "<code>assert bar.l &gt; a.l</code>。前提一旦被放宽就在原地炸，"
              "而不是在下游算出一个看着合法的错价。",
     "proof": "变异证明：把 <code>min()</code> 写回去 → 源码断言测试必红；"
              "同时 <code>order_price</code> 仍为 A.low+10，证明行为未变。"},
]
# ---------------------------------------------------------------- 同步标记

_BASELINE: Optional[str] = None


def code_baseline() -> str:
    """本页内容对着哪个代码基线核过。

    ★ 为什么不在页面里写死一个 commit：生产服务器**不是 git 仓库**，
      写死的哈希在那里既读不出来、也不会随代码变，等于一个永远正确的假标记。
      这里在仓库里运行时读真实 HEAD，读不到就明说「无 git 元数据」——
      不假装自己是同步的。结果缓存在模块级（每次请求都 fork 一次太贵）。
    """
    global _BASELINE
    if _BASELINE is not None:
        return _BASELINE
    try:
        import os
        import subprocess
        root = os.path.dirname(os.path.dirname(os.path.dirname(
            os.path.abspath(__file__))))
        out = subprocess.run(["git", "rev-parse", "--short", "HEAD"],
                             cwd=root, stdout=subprocess.PIPE,
                             stderr=subprocess.DEVNULL, timeout=3)
        rev = (out.stdout or b"").decode("utf-8", "replace").strip()
        # ★ 生产服务器不是 git 仓库：subprocess 不会抛（没有 check=True），
        #   而是返回非 0 状态 + 空输出。必须按 returncode 判，否则页面会显示
        #   「未知（git 无输出）」—— 听起来像出了故障，其实是最正常的情况。
        if out.returncode != 0 or not rev:
            _BASELINE = "无 git 元数据（生产环境正常现象）"
        else:
            _BASELINE = rev
    except Exception as e:                                # noqa: BLE001
        _BASELINE = "无 git 元数据（生产环境正常现象）"
    return _BASELINE


#: 页面里「哪一条描述」对「哪一段代码」核过。
#: ★ 这张表的用处：改完代码可以照着它逐条复核，而不是从头读一遍页面。
SYNC_ITEMS: List[Dict[str, Any]] = [
    {"item": "三引线影线门槛 0.10（A、B 两根）", "code": PP + ":2299 / :2324",
     "doc": "触发判据 ①②", "status": "已同步"},
    {"item": "三引线扫新低回看 sweep_lookback_bars=2", "code": PP + ":2506 / :2584",
     "doc": "触发判据 ④", "status": "已同步"},
    {"item": "三引线口袋判据 A.low < B.low ≤ A.low+20", "code": PP + ":2384",
     "doc": "触发判据 ⑤", "status": "已同步"},
    {"item": "三引线定价 = A 的极值 + 10（死分支已去）", "code": PP + ":2416-2432",
     "doc": "价位结构", "status": "已同步"},
    {"item": "倒V 双节奏：decision_ts = 5m 收盘", "code": PP + ":2536-2558",
     "doc": "时钟", "status": "已同步"},
    {"item": "倒V 四道判据（影线 0.5 / 顶 / 同向 / ≥ v.o）", "code": PP + ":2510-2521",
     "doc": "触发判据", "status": "已同步"},
    {"item": "EMA 扳机 = 拒绝根自己的极值（struct_lookback=0）", "code": PP + ":2690-2704",
     "doc": "触发判据 第二步", "status": "已同步"},
    {"item": "EMA 候选线由近到远 + 最后一根必须是拒绝根", "code": PP + ":2646-2666",
     "doc": "触发判据 第一步", "status": "已同步"},
    {"item": "闸门 25 道（1~7 形态 / 8~20 各执行链自有 / L1~L5 链路闸）",
     "code": PP + ":2901 / " + ENGULF + ":587 / " + BS + ":345 / " + FBK + ":237 / " + SIG + ":32",
     "doc": "闸门矩阵", "status": "已同步"},
    # ============ 2026-12-11 扩充后新增的核对条目 ============
    {"item": "15 个决策点与账户流场塔位逐一对齐（12 格 + 3 条非塔链）",
     "code": "web/static/account_flow.js CHANNELS",
     "doc": "策略树图谱 / 塔位↔策略树对照表", "status": "已同步"},
    {"item": "别名唯一、关联不悬空、反向索引与正向对称",
     "code": "strategy_doc.build_graph()",
     "doc": "策略树图谱（点击点亮）", "status": "已同步"},
    {"item": "反包K：止盈基数是振幅而非 R、实体 90%、单档",
     "code": ENGULF + ":130 / :133 / :471",
     "doc": "15m 反包K · 价位结构", "status": "已同步"},
    {"item": "反包K：G1 拆 4 个原因码、G2 180 点、G4 影线 0.20、G3 ±0.6% fail-closed",
     "code": ENGULF + ":587 / :606 / :610 / :619",
     "doc": "15m 反包K · 触发判据", "status": "已同步"},
    {"item": "1h 策略：声明时刻 = bar_ts+1h−15m（原来的 None 永不相等）",
     "code": BS + ":443-462",
     "doc": "1h 跌破/突破 · 时钟洞", "status": "已同步"},
    {"item": "1h 策略：参照价用突破前一根收盘；retr .50 / tol .20 / wait 3 根1h",
     "code": BS + ":369 / :66",
     "doc": "1h 跌破/突破 · 触发判据", "status": "已同步"},
    {"item": "反包延续：开关单一判据 + 标签向下取整到整点",
     "code": FBK + ":102 / :237",
     "doc": "区间反包延续 · 修过的两个静默洞", "status": "已同步"},
    {"item": "唐奇安 150/75 且 exit_m < entry_n 有守卫",
     "code": DON + ":87-94",
     "doc": "1h 唐奇安 · 口径", "status": "已同步"},
    {"item": "剥头皮是回退分支（不是默认策略），两条信号阈值",
     "code": ENG + ":5663 / " + SIG + ":32 / :62",
     "doc": "剥头皮 · 背景", "status": "已同步"},
    {"item": "净 R = (平仓价−入场价)×方向 / 1R", "code": ENG + ":3054",
     "doc": "R 是怎么算的", "status": "已同步"},
    # ============ 2026-12-14 新增：「15m回调通道多」的三条核对 ============
    {"item": "15m回调通道多 定稿参数表（13 行）与 production_params() 逐项对值",
     "code": CHANPB + ":72-113", "doc": "15m回调通道多 · 定稿参数表",
     "status": "已同步"},
    {"item": "15m回调通道多 只做多依据：做多 +0.851% vs 做空 −0.002%（107 笔）",
     "code": CHANPB + ":22-29", "doc": "15m回调通道多 · 为什么只做多",
     "status": "已同步"},
    {"item": "15m回调通道多 接线状态：plans() 有调用点（2026-12-15 复核，原写「未接线」已过期）",
     "code": "ai_trader/trading/plan_source.py:719-746 的 _chan_pb_plans 调用点",
     "doc": "15m回调通道多 · 接线状态", "status": "已同步"},
    {"item": "15m回调通道多 账户流场塔位：CHANNELS 第 12 格（key/name/match/scan/okKey）",
     "code": "web/static/account_flow.js 的 CHANNELS",
     "doc": "15m回调通道多 · 接线状态（观测面）", "status": "已同步"},
    # ★ 不写具体条数：写死数字会和参数表一起漂，写「全部」永远不会过期。
    {"item": "参数表全部项逐项对值", "code": "PendingParams 字段",
     "doc": "参数表", "status": "已同步"},
]


def build_sync() -> Dict[str, Any]:
    # ★ 键名用 checks 而不是 items：`sync.items` 在 Jinja 里会解析成
    #   dict 的 .items 方法（属性优先于键），`|length` 当场报错。
    return {"verified_at": "2026-12-14", "baseline": code_baseline(),
            "checks": SYNC_ITEMS,
            "fixed": [d["id"] for d in DEFECTS if d.get("status") == "已修"],
            "open": [d["id"] for d in DEFECTS if d.get("status") != "已修"]}


RDOC: List[Dict[str, Any]] = [
    {"h": "1R 是什么",
     "b": "<p><b>1R = |入场价 − 止损价|</b>。它不是固定金额，是这笔交易"
          "「亏一次要亏多少」的度量。<code>" + ENG + ":3047</code> "
          "<code>_risk = abs(entry − stop)</code>。</p>"
          "<p>生产里 1R 由<b>结构位与波动率共同</b>决定："
          "<code>1R = max(15m 左侧结构位距离, k_stop × vol5_median)</code>，"
          "杠杆是<b>结果</b>不是输入（甲方案，2026-12-04）。</p>"},
    {"h": "净 R 怎么算",
     "b": "<p><code>" + ENG + ":3054</code>：</p>"
          "<pre>_net_r = ( (平仓价 − 入场价) × 方向系数 ) / 1R&#10;"
          "方向系数：做多 +1，做空 −1</pre>"
          "<p>★ 平仓价<b>未知</b>时（对账发现交易所已无仓、又查不到成交价）："
          "净 R 记 0、<code>exit_price</code> 也写 0 —— <b>绝不编一个价出来</b>。</p>"},
    {"h": "成本（为什么 4R 不是 4R）",
     "b": "<p>赢和亏走两条路，费种不同：</p>"
          "<ul><li><b>赢</b>：止盈打出 → 限价单出场（maker 0.02%，不滑点）</li>"
          "<li><b>亏</b>：止损打出 → 停损单出场（taker 0.05% + 10 tick 滑点）</li>"
          "<li><b>进场</b>费种看 <code>order_type</code>：STOP 追价 = taker，LIMIT = maker</li></ul>"
          "<p>以前成本恒为 0，于是「R:R = 4」看上去很漂亮 —— 但那个 4.00 是 "
          "<code>target_mult / stop_frac = 1.0/0.25</code> 的<b>算术恒等式</b>，"
          "不是测出来的。真实约束是「手续费占止损距离多少」，实测中位 44.4%、最差 71.7%。</p>"},
    {"h": "盈亏平衡胜率",
     "b": "<p><code>breakeven = net_loss_r / (net_win_r + net_loss_r)</code>，"
          "随每笔成本一起写进 <code>evidence</code>。</p>"
          "<p><b>胜率低于这个数，期望就是负的</b> —— 这比看总 R 更早暴露问题。</p>"},
]

EXAMPLE: List[Dict[str, Any]] = [
    {"tag": "EMA 拒绝 · 做空 · 结构位比波动率近",
     "rows": [("入场", "46684.00"), ("止损", "46954.00"), ("目标", "45964.00"),
              ("1R", "270.00 点（= k_stop 3.0 × vol5_median 90）"),
              ("毛盈亏比", "2.67 R"), ("赢的成本", "0.1247 R"),
              ("亏的成本", "0.1803 R"), ("赢：净 R", "+2.5419"),
              ("亏：净 R", "−1.1803"), ("盈亏平衡胜率", "31.7%")]},
    {"tag": "三引线 · 做多 · LIMIT 进场（费更便宜）",
     "rows": [("入场", "46684.00"), ("止损", "46414.00"), ("目标", "47404.00"),
              ("1R", "270.00 点"),
              ("毛盈亏比", "2.67 R"), ("赢的成本", "0.0692 R"),
              ("亏的成本", "0.1247 R"), ("赢：净 R", "+2.5975"),
              ("亏：净 R", "−1.1247"), ("盈亏平衡胜率", "30.2%")]},
    {"tag": "无结构位 · 止盈退回振幅口径并触发 min_rr 地板",
     "rows": [("入场", "46684.00"), ("止损", "46954.00"), ("目标", "46144.00"),
              ("1R", "270.00 点"),
              ("毛盈亏比", "2.00 R（目标原为 1.19R，被 min_rr=2.0 拉回）"),
              ("赢：净 R", "+1.8753"), ("亏：净 R", "−1.1803"),
              ("盈亏平衡胜率", "38.6%")]},
]


def _node_index() -> Dict[str, Dict[str, Any]]:
    """全部节点按别名索引。**别名重复必须当场报错**。

    为什么重名要炸而不是覆盖：别名的唯一用途就是当连接键。重复的键会让
    「点击策略点亮闸门」这条链悄悄连到另一个节点上 —— 页面看起来正常，
    点下去亮错的那一个。这种错没法靠肉眼发现，只能靠断言。
    """
    idx: Dict[str, Dict[str, Any]] = {}

    def _put(alias: str, kind: str, name: str, **extra: Any) -> None:
        if alias in idx:
            raise ValueError("别名重复：%r（%s 与 %s）"
                             % (alias, idx[alias]["kind"], kind))
        node = {"alias": alias, "kind": kind, "name": name}
        node.update(extra)
        idx[alias] = node

    for s in STRATEGIES:
        _put(s["alias"], "strategy", s["short"], anchor=s["id"],
             detail=s["name"])
    for leaf in LEAVES:
        #: 叶子的别名可能与家族的别名相同（单方向策略的一个格子对一条链）。
        #: 那种情况下不再新建节点 —— 它们本来就是同一个决策点。
        if leaf["alias"] in idx:
            idx[leaf["alias"]].setdefault("leaves", []).append(leaf)
            continue
        _put(leaf["alias"], "leaf", leaf["name"], parent=leaf["parent"],
             tower=leaf.get("tower", ""), anchor=leaf["detail"],
             mirror=bool(leaf.get("mirror")), live_dir=leaf.get("dir", ""),
             note=leaf.get("note", ""))
    for g in GATES:
        _put(g["alias"], "gate", g["name"], where=g["where"],
             what=g.get("what", ""), line=g.get("line", ""))
    for b in BACKGROUNDS:
        _put(b["alias"], "background", b["name"], desc=b.get("desc", ""))
    for sg in SIGNALS:
        _put(sg["alias"], "signal", sg["name"], desc=sg.get("desc", ""))
    for name, val, where in PARAMS:
        alias = PARAM_ALIAS.get(name)
        if not alias:
            continue
        _put(alias, "param", name, value=val, where=where)
    return idx


def build_graph() -> Dict[str, Any]:
    """策略 ↔ 闸门/参数/背景/信号 的关联图（含反向索引）。

    ★ 反向索引是**算出来的**，不是手写的第二份数据。
      手写两份一定会分叉：改了 `LINKS` 忘了改 `used_by`，页面就只在某个方向
      点亮 —— 而「点策略亮闸门」和「点闸门亮策略」看起来都像页面 bug，
      没人会想到是数据不一致。
    """
    idx = _node_index()
    used_by: Dict[str, List[str]] = {k: [] for k in idx}
    missing: List[str] = []
    for s_alias, deps in LINKS.items():
        if s_alias not in idx:
            missing.append(s_alias)
            continue
        for group in ("gates", "params", "backgrounds", "signals"):
            for dep in deps.get(group, []):
                if dep not in idx:
                    missing.append("%s → %s" % (s_alias, dep))
                    continue
                if s_alias not in used_by[dep]:
                    used_by[dep].append(s_alias)
    if missing:
        #: 悬空别名 = 页面上点不到任何东西。必须响亮地失败。
        raise ValueError("关联图里有悬空别名：%r" % (missing,))
    return {"nodes": idx, "links": LINKS, "used_by": used_by,
            "leaves": LEAVES,
            "layers": [("strategy", "策略"), ("gate", "闸门"),
                       ("param", "参数"), ("background", "背景"),
                       ("signal", "信号 / 价位")]}


def build_context() -> Dict[str, Any]:
    """模板只需要这一个入口 —— 免得模板里散落 data 拼装。"""
    g = build_graph()
    #: 前端只吃这一份 JSON（节点/边/反向索引）。
    #: ★ `ensure_ascii=False`：别名和名字里全中文，转义成 \uXXXX 会让
    #:   「石头放进 tojson 再看页面源码」这件事彻底没法排查。
    graph_json = json.dumps({"nodes": g["nodes"], "links": g["links"],
                             "used_by": g["used_by"]}, ensure_ascii=False)
    return {"strategies": STRATEGIES, "gates": GATES, "params": PARAMS,
            "rdoc": RDOC, "example": EXAMPLE, "defects": DEFECTS,
            "leaves": LEAVES, "backgrounds": BACKGROUNDS, "signals": SIGNALS,
            "param_alias": PARAM_ALIAS, "graph": g,
            "graph_json": graph_json,
            "sync": build_sync()}

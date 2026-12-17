# -*- coding: utf-8 -*-
"""用户裁决与策略口径的**唯一载体**。

## 为什么要有这个文件

2026-11-30 复盘：「同一个口径有两份定义」是本项目最高频的缺陷形状。
实证过的三次：

1. `safety_multiple = 2.5` 有**三份**独立定义：
   `sizing.DEFAULT_SAFETY_MULTIPLE`、`GuardConfig.safety_multiple`、
   `engine._guard_config_for_observe()` 里的字面量 `2.5`。
   改默认值会被引擎那行字面量**静默覆盖** —— 配置改了、行为没变、不报错。

2. 派生止损：`sizing` 按目标杠杆 22× 算，实盘是 69× ——
   两处都对，合起来止损落在爆仓价外面，永远不会成交。

3. 止盈门槛：尖峰规则 600 点是**用户**定的，轨迹止盈 0.4%（≈238 点）
   是**实现者**加的常数。238 < 600，于是轨迹永远抢在尖峰前面，
   用户定的规则在实践中不可达。

共同点：**同一个概念在多处各算一遍，每一处单独看都对。**

## 使用规矩

- 所有**用户裁决**与**跨模块阈值**只能在这里定义一次。
- `position_guard` / `sizing` / `engine` / `config` 一律 import，不许写字面量。
- 门禁：`tests/test_policy_single_source.py` 用 AST 扫描，
  在非本文件里出现这些数值字面量即失败。

> ⚠ 这里的每个值都带着「谁定的、哪天定的、为什么」。删注释等于删掉
>   下一个人的判断依据 —— 而本项目已经因为「注释描述了修复、代码没做」
>   吃过一次亏（C2 费种写死）。
"""
from __future__ import annotations

# =============================================================== 用户裁决
#: 5m 单根顺向振幅止盈（点）。**用户亲口定的口径**，2026-11-30：
#:   「5m 单根上涨或下跌振幅 600 点，要接到所有持仓，不管是人工还是系统单。
#:     我不是说收盘 600，是单根振幅到了这个数……所以是在 5m 形成过程中做止盈
#:     决策，不是等收盘！」
#: ★ 判据是**形成中**那根 5m 的极值（多头看 high），不是收盘价。
SURGE_AMPLITUDE_PTS = 600.0


def surge_amplitude_pts(tcfg=None) -> float:
    """★★ 尖峰/轨迹止盈门槛的**唯一解析入口**（P2-b，2026-12-04）。

    返回「这一轮该用多少点」，永不返回 None、永不返回别的口径。

    ## 为什么要这个函数，而不是各处自己 getattr

    这个值原来有**三份解析**：

      1. `policy.SURGE_AMPLITUDE_PTS = 600.0`   —— 用户裁决的真值
      2. `config.TradingCfg.surge_amplitude_pts` —— Web 配置字段
      3. `position_guard.trail_tp(activate_pts=...)` 的**百分比兜底**
         （`TRAIL_ACTIVATE_PCT = 0.4%` ≈ **238 点**）

    第 3 份是事故来源：`engine.py` 用
    `getattr(self.tcfg, "surge_amplitude_pts", None)` 取门槛，
    一旦 `tcfg` 是 None 或没有这个属性，就传进去 `None`，
    于是 `trail_tp` 静默退回 **238 点** ——
    用户定的 600 点口径被一个内部常数覆盖（实盘 11-30 峰值 305 点即被平仓）。

    `None` 是个太容易被当成「没意见」的值：调用方以为自己传的是
    「按默认」，被调方以为是「没配置」。两边都没错，行为却错了。
    所以这里给出一个**永远不会返回 None** 的解析器，调用点只管调它。

    Args:
        tcfg: 配置对象（`TradingCfg`）或 None。None 表示「只有常量可用」。

    Returns:
        float：配置值（>0 时）否则常量。**绝不返回 0 / None / 负值**，
        因为 0 在 `amplitude_tp` 里意味着「永不触发」——
        那是又一种静默失效。
    """
    try:
        if tcfg is not None:
            v = getattr(tcfg, "surge_amplitude_pts", None)
            if v is not None:
                fv = float(v)
                if fv > 0:
                    return fv
    except (TypeError, ValueError):
        pass
    return float(SURGE_AMPLITUDE_PTS)


#: ★★ 人工仓（接管仓）专用的 5m 单根顺向振幅止盈门槛（点）。
#:
#:   用户 2026-12-09 裁决（原话）：「人工单的止盈有一个是5m涨幅超过500还是600
#:   立即止盈，我想改一下，如果是人工单，这个值改成900立即止盈！系统单的值
#:   不变！」→ 同日再改：「人工仓止盈门槛改成1100点，系统原先700改600点！」
#:
#:   为什么人工仓要更宽：接管仓的入场价是**用户自己的**成交价。系统的 600 点
#:   尺子量的是「这一根走了多远」，而用户手工单往往是在一段行情中途进的，
#:   同样的 600 点对他意味着更小的净利；900 点留更多空间。
#:
#:   ★ 两个值故意分开定义、分开解析（见 `surge_amplitude_pts_manual`），
#:     不合并成一个带默认参数的函数：合并之后调用点只要少传一个参数，
#:     人工仓就会静默退回 600 —— 那正是本项目反复出事的形状。
SURGE_AMPLITUDE_PTS_MANUAL = 1100.0


def surge_amplitude_pts_manual(tcfg=None) -> float:
    """人工仓（接管仓）的振幅止盈门槛。语义同 `surge_amplitude_pts`。

    解析顺序：`tcfg.surge_amplitude_pts_manual`（>0）→ `SURGE_AMPLITUDE_PTS_MANUAL`。
    **绝不返回 0 / None / 负值**（0 在 `amplitude_tp` 里等于「永不触发」）。
    """
    try:
        if tcfg is not None:
            v = getattr(tcfg, "surge_amplitude_pts_manual", None)
            if v is not None:
                fv = float(v)
                if fv > 0:
                    return fv
    except (TypeError, ValueError):
        pass
    return float(SURGE_AMPLITUDE_PTS_MANUAL)

#: 收盘后的意外波动门槛（点）。它与 `SURGE_AMPLITUDE_PTS` 是**两套口径**，
#: 故意不合并：尖峰止盈是在盘中抢时间（形成中的极值），
#: 这个是收盘后给状态机判「这根算不算意外」用的（close − open）。
#: 合并会破坏其中一个的语义 —— 别为了「看起来统一」把它们并成一个常数。
SURPRISE_PTS = 500.0

#: 爆仓缓冲要求：`liq_buffer >= 此倍数 × 止损距离`。
#: 2.5 的含义：价格要走到爆仓价之前，必须先越过 2.5 个止损宽度，
#: 也就是「止损一定比爆仓先到」。这条是**安全余量**，不是优化参数。
SAFETY_MULTIPLE = 2.5

#: 交易所允许的最高杠杆（BTCUSDT 永续最高档）。**这是物理约束，不是策略上限。**
#:
#: ★★ 2026-12-04（用户裁决：「我不需要真的有上限83，计算出来该多少就多少」）：
#:
#:   在这之前挂单路径的杠杆上限是 `sizing.leverage`（生产库里被页面保存成 83，
#:   `config.py` 出厂默认 22）。而**止损又是从那个上限倒推出来的**：
#:
#:       d_max = (1/L − mmr) / SAFETY_MULTIPLE
#:       stop  = px × (d_max − 成本) / 100
#:
#:   于是 `sizing.resolve_leverage()` 再从这个 stop 反推杠杆：
#:
#:       safe = 1/(SAFETY_MULTIPLE × stop% + mmr)
#:            = 1/((1/L − mmr) + mmr) = **L**      ← 恒等式
#:
#:   所以 `min(上限, safe)` 恒等于上限，止损恒等于「上限允许的最大值」。
#:   生产实测：44 条三引线计划的止损是 1.5464%~1.5466%（22x 那一档），
#:   改成 83x 后变成 0.2100%（106.73 点），而当时 5m 振幅中位 266 点。
#:   **你设多少杠杆，止损就是多少 —— 它根本不看行情。**
#:
#:   现在止损由结构位与波动率定（`pending_plan.plan_prices` 的甲方案），
#:   杠杆变成 `1/(SAFETY_MULTIPLE × R% + mmr)` 的**结果**，只受这里的
#:   物理上限夹一次（超了交易所直接拒单）。
EXCHANGE_MAX_LEVERAGE = 125.0

#: 不允许加仓（用户 2026-11-24 裁决：「不要加仓」）。
#: 0 = P4 分支永远不命中。这是裁决结果，不是配置失误。
MAX_ADDS = 0

#: 不允许分批止盈（用户 2026-11-24 裁决：「不要分批止盈」）。
#: 0 = P3 分支永远不命中。
#:
#: ★★ 注意它的**爆炸半径**：`max_partials` 同时是 P2「派发形态减半」的闸门
#:    （`decide()` 里那条 `pos.partials_done < cfg.max_partials`）。
#:    所以置 0 会连带关掉「派发形态减半止盈」——**两种行为共用一个旋钮**。
#:    这一条由 `tests/test_policy_single_source.py` 钉住，
#:    否则下次有人问「派发形态为什么没生效」又要从头查一遍。
#:    如果哪天用户要让派发减半单独生效，必须给它**自己的**开关，
#:    不要偷偷把 max_partials 改回大于 0（那会同时打开 P3）。
MAX_PARTIALS = 0

#: 第一目标（R 倍数）。因为 `MAX_PARTIALS = 0`，P3 不可达，
#: 这个值目前只作为 `decide()` 的输入存在、不产生动作。
TARGET_1_R = 2.0

#: MFE 回撤止盈：从峰值回吐掉峰值的这个比例就平（1/3）。
#: ★ 这是**默认值，尚未回测标定**。改它等于改策略，必须配回测。
TRAIL_GIVEBACK = 0.34

#: MFE 回撤止盈的**百分比**启用门槛。
#: ★★ 2026-11-30 之后它**不再是接管仓的启用口径**：
#:    接管仓一律用 `SURGE_AMPLITUDE_PTS`（同一把尺子，用户裁决）。
#:    保留它是因为 `trail_tp()` 作为公共函数仍支持显式百分比用法
#:    （研究脚本、回测）。生产路径不许用它 —— 由
#:    `tests/test_policy_single_source.py` 的 AST 检查钉住。
#: ★★ 2026-12-13 用户裁决：「轨迹止盈 TRAIL_ACTIVATE_PCT = 0.4%，改成 1.2%，
#:    我觉得对我现在的策略也是伤害！」—— 0.4% 是**实现者**加的常数
#:    （见本文件开头第 3 条事故记录），它抢在 600 点尖峰之前触发，
#:    把「等价格跑到 600 点」的利润提前截断。
#:
#:    改 1.2% 的算术效果（BTCUSDT，按入场价折成点）：
#:      · 78,000 价 → 936 点 > 600 → 尖峰先触发，用户定的 600 点口径**终于可达**
#:      · 47,000 价 → 564 点 < 600 → 仍略早于尖峰，但差距从 362 点缩到 36 点
#:    即这次调整**同时**修掉了「600 点在实践中不可达」那条老账。
TRAIL_ACTIVATE_PCT = 1.2

#: ★★ 2026-12-13（用户裁决）：多针吞没（MPIN）豁免全部公共止盈。
#:
#:   豁免两类「对所有持仓一视同仁」的止盈：
#:     · 5m 单根顺向振幅止盈（position_guard.surge_tp，系统 600 点 / 人工 1100 点）
#:     · 轨迹止盈（position_guard.trail_tp，激活线见 TRAIL_ACTIVATE_PCT）
#:
#:   实测依据：给这套规则加上 600 点尖峰止盈，t 从 1.98 掉到 1.15、总收益腰斩。
#:   原因是它的右尾很肥 —— MFE 中位 2068 点、p90 5706 点，89.5% 的单子都能走到
#:   600 点，而 600 点只有中位止损（0.150%）的 4.5 倍。任何固定点数止盈都在砍右尾。
#:
#:   ★★ 必须**按 kind** 查，永远不按方向。
#:      pending_plan.py:2871 记过一次事故：按方向判豁免会静默生效且不报错。
#:
#:   值的字符串必须与 pending_plan.KIND_MPIN 一致；
#:   tests/test_mpin_plan_1213.py 有一条断言钉住这个相等关系。
PUBLIC_TP_EXEMPT_KINDS: frozenset = frozenset({"多针吞没通道回踩限价单"})


def is_public_tp_exempt(kind) -> bool:
    """该 kind 是否豁免公共止盈。kind 为空（人工仓/接管仓）一律不豁免。

    ★ 判定**只有这里一处**：先查 `PUBLIC_TP_EXEMPT_KINDS`（历史载体，MPIN），
      再查 `KIND_POLICY_EXTRA` 里的追加登记。调用点不许自己拼集合 ——
      「按 kind 查」是本文件开头第 3 条事故的修法，拼错就是静默不豁免。
    """
    if not kind:
        return False
    try:
        if kind in PUBLIC_TP_EXEMPT_KINDS:
            return True
        return bool((KIND_POLICY_EXTRA.get(kind) or {}).get("public_tp_exempt"))
    except TypeError:            # kind 不可哈希（脏数据）：按不豁免处理，不抛给调用方
        return False


#: ★★ 2026-12-14（v2 文档 §4 / §9）：连亏冷却阈值按 kind 覆盖。
#:
#: 起因：连亏规则是全球单值 —— 所有形态共用一个 config.max_consecutive_losses（3 笔）。
#: 文档 §4 要求 MPIN 的连亏暂停阈值放到 8 笔（它的胜率 44.4%，与三引线的 28.8%
#: 完全不是一个结构；用别的策略的风险预算给 MPIN 让路是不可接受的）。
#:
#: ★ 所以**不能**改 config 那个全局值。这里按 kind 分流，engine 读取时先查这张表，
#:   查不到再回落到全局值。tests 里有一条钉住「其它 kind 的阈值没有变」。
#:
#: ★ 文档还要求「连亏降档触发 2 → 4」。当前代码里**没有降档这个机制**
#:   （全仓 consecutive_losses 只有一个消费者：engine 的冷却触发），
#:   所以没有可覆盖的阈值 —— 要做得先建机制，那是新特性，不能顺手加。
CONSECUTIVE_LOSS_PAUSE_OVERRIDE = {"多针吞没通道回踩限价单": 8}


#: ★★ 2026-12-14：「15m回调通道多」（MPIN 的**只做多**生产版）的策略级口径。
#:
#:   两件事与 MPIN 同源同因：
#:     · **豁免公共止盈**：这条线同样「没有固定止盈 + 右尾极肥」。研究里 80% 的单
#:       是被止损结束的，正收益集中在少数几笔 —— 给它加 600 点尖峰止盈，
#:       等于把唯一赚钱的那几笔砍掉（MPIN 侧的实测：t 从 1.98 掉到 1.15）。
#:     · **连亏暂停阈值 8**：它的胜率量级与 MPIN 同族，全局的 3 笔会在一次
#:       **正常**连亏里就把策略停掉（MPIN 那一档的依据见上面那段说明）。
#:
#:   ⚠ **为什么不直接并进上面那两个常量**（本文件唯一一处「追加登记」）：
#:     `tests/test_mpin_plan_1213.py` 用
#:         `PUBLIC_TP_EXEMPT_KINDS == frozenset({KIND_MPIN})`
#:         `CONSECUTIVE_LOSS_PAUSE_OVERRIDE == {KIND_MPIN: 8}`
#:     把这两个对象**钉死**成了「MPIN 是唯一一个」（断言的字面意思如此），
#:     而本轮硬约束是「不许改既有测试的断言」。所以第二条同族策略走这张追加表：
#:     判定入口仍然只有 `is_public_tp_exempt()` / `consecutive_loss_pause()`
#:     两个函数（单入口），只是取值多了一个载体。
#:
#:   TODO(需一条用户裁决)：把那两条断言从 `==` 放宽成「MPIN 在集合里 /
#:     MPIN 的值是 8」之后，把本表并回上面两个常量并删掉本表 —— 那时才是真单源。
#:     **在那之前不许再往这里堆第三条策略**：它是过渡载体，不是新范式。
KIND_POLICY_EXTRA: dict = {
    "15m回调通道多": {
        "public_tp_exempt": True,
        "consecutive_loss_pause": 8,
    },
    # ★★ 2026-12-16：第三条独立策略「熊市1h反弹ema200做空」（用户裁决单独上线）。
    #   公共止盈豁免：它同样没有固定止盈（出场 = 止损 / 30m 放量），600 点尖峰止盈
    #   会砍掉它的右尾。连亏暂停阈值 8，与 MPIN/通道多 同族口径（低频 1h 策略，
    #   全局 3 笔会在一次正常回撤里就把它停掉）。
    #   ⚠ 上面那段 TODO 说「不许再堆第三条」——这里堆了第三条，是因为被 `==`
    #   钉死的两个常量在既有测试里不许改断言，而用户已裁决上线；并回单源一事仍欠。
    "熊市1h反弹ema200做空": {
        "public_tp_exempt": True,
        "consecutive_loss_pause": 8,
    },
}


def consecutive_loss_pause(kind, default: int) -> int:
    """该 kind 触发连亏冷却要几笔；没有覆盖就用全局值。

    ★ 与 `is_public_tp_exempt` 同构：先查 `CONSECUTIVE_LOSS_PAUSE_OVERRIDE`
      （历史载体，MPIN），再查 `KIND_POLICY_EXTRA` 的追加登记，最后回落全局值。
      `default` 是引擎读到的全局阈值（config.max_consecutive_losses）。
    """
    try:
        if kind in CONSECUTIVE_LOSS_PAUSE_OVERRIDE:
            return int(CONSECUTIVE_LOSS_PAUSE_OVERRIDE[kind])
    except TypeError:            # kind 不可哈希
        pass
    try:
        v = (KIND_POLICY_EXTRA.get(kind) or {}).get("consecutive_loss_pause")
        if v is not None:
            return int(v)
    except (TypeError, ValueError):
        pass
    # 全局值（`config.max_consecutive_losses`）。转不成 int 就是配置错，
    # 让它抛 —— 静默回落成「不冷却」比报错危险得多。
    return int(default)


# =============================================== 生产边界（用户裁决 11-30）
#: 单日亏损上限，按**当日基准权益**的比例（0.80 = 亏到 80% 就停手）。
#:
#: ★ 用户 2026-12-03 口径：「把 60 熔断改成 20%」。
#:
#: ★★ 这个数**曾经有两个载体**，本轮合并成一个：
#:    `guard.py` 里写死 `daily_loss_halt_pct = 50.0`（当日停开仓，带 latch），
#:    而新的生产边界又要一个上限。同一个概念两处定义正是 INV-2 修的形状 ——
#:    所以现在 `guard.py` 也引用这里，两边取同一个数。
#:
#: ★ 两层**机制不同、阈值同源**，这是刻意的：
#:    `guard` 是策略层的软闸（停开新仓、当日 latch、跨日自动解除、
#:    可降级为只告警）；`boundary` 是执行器层的硬闸
#:    （不读策略状态、进程无关、连「策略忘了判断」也拦得住）。
#:    两层同值是纵深防御，不是「两份真相」——**区别在载体：数值只有这一份**。
#:
#: ⚠ 注意这是一次**放宽**：guard 原本写死 50%，按此口径改为 60%。
#:    如果本意是「保持 50% 的软闸，另加 60% 的硬闸」，那说明这两个数
#:    本来就该是两个不同的东西，请把它拆成两条裁决 —— 不要让它悄悄变成
#:    两个载体。当前按「用户给的是同一个概念」处理。
# ★★ 2026-12-03 用户裁决（覆盖 11-30 的「单日亏损最大 60%」）：
#    「应该是改成 80% 亏损熔断」。
#    理由：熔断太近会把策略在自己的正常亏损上反复停手。
#    ★ 关键约束：熔断位必须**远大于单笔风险**。单笔 20U = 本金 20%，
#      定在 20% 就等于「第一笔满额亏损当天收工」；定在 80% 意味着
#      一天最多挨 4 笔满额亏损才停手。
MAX_DAILY_LOSS_PCT = 0.80

#: 反包K 单笔风险占权益的比例。
#:
#: ★ 与生产设置 `sizing.risk_pct_engulf = 20.0` 对应（20%）。
#:   放在这里是因为**名义上限要从它派生**（见 MAX_NOTIONAL_MULTIPLE）——
#:   如果一个数参与决定了另一个口径，它就必须住在同一个地方。
RISK_PCT_ENGULF = 0.20

#: 反包K 能接受的最小止损距离（占价格比例）。
#:
#: ★ 2026-12-01：这个数原来**只活在注释里**（`engulf.py` 第 66 行
#:   「刚好越过 0.200% 的保证金可行性下限」、SPEC §2.5），代码里没有常量。
#:   而它实际上决定了两件事：保证金可行性，以及名义仓位有多大。
#:   「数字住在文档里却管着行为」正是 INV-2 要消灭的形状，所以提上来。
#:
#: 依据：止损 0.200% 时费/R = 0.0004 ÷ 0.002 = 0.20R（maker）/ 0.35R（taker），
#:       再窄一点毛利就付不起手续费了（SPEC §2.3/§2.4）。
#:
#: ★ 2026-12-14 改名（值不变）：原名以「最小止损」开头，形如全局参数。用户裁决
#:   「全系统不想再看到那个止损下限参数」，但**删掉它会复活 2026-11 的事故**——反包K 用 0.2% 止损
#:   报出去是「开仓即爆仓」的单，且本常量是上面 MAX_NOTIONAL_MULTIPLE 的派生基数。
#:   所以改的是名字的误导性（它读起来像「全局最小止损」），不是行为：
#:   它是**反包K 专属的保证金/成本可行性下界**，与其它形态的止损宽度无关。
ENGULF_MARGIN_FLOOR_PCT = 0.002

#: 总名义金额上限，按权益的倍数。
#:
#: ★★ 2026-12-01：**改成派生值**，不再是一个独立的数字。
#:
#:   起因：用户 11-30 定的 50× 与反包K 的仓位公式直接冲突。
#:   反包K 的仓位是 `名义 = 单笔风险U ÷ 止损%`（SPEC §2.4），
#:   20U 风险配 0.315% 止损 → 6349U 名义 = 59.4× 权益 > 50× →
#:   实测 5 条计划里 4 条会被上限拦掉。用户 12-01 裁决：
#:   「改成跟反包K一致的倍数」。
#:
#:   所以这里不再写一个数，而是**从反包K 的两个参数算出来**：
#:       最坏情况 = 单笔风险占权益 ÷ 策略能接受的最紧止损
#:   这样上下限天然一致：策略自己的公式永远碰不到这个上限，
#:   只有「止损算错 / 手数算错 / 有人手工乱下单」才会撞上去。
#:
#: ⚠ **代价必须说清**：50× 原本能拦住 11 月那次 69× 事故；100× 拦不住。
#:   也就是说这道闸从「杠杆限制」退化成了「仓位公式合理性检查」。
#:   真正的杠杆控制点是 `RISK_PCT_ENGULF`（20% 非常高）和止损下限，
#:   不是这个上限。若要保留「69× 那种事必须被拦」的保护，
#:   应当另设一条**与策略无关**的杠杆闸，而不是把这个上限压回 50。
MAX_NOTIONAL_MULTIPLE = RISK_PCT_ENGULF / ENGULF_MARGIN_FLOOR_PCT


# ======================================================= 便于外部引用的分组
def as_dict() -> dict:
    """导出全部口径（看板/诊断/日志用）。新增口径记得加进来。"""
    return {
        "surge_amplitude_pts": SURGE_AMPLITUDE_PTS,
        "surprise_pts": SURPRISE_PTS,
        "safety_multiple": SAFETY_MULTIPLE,
        "max_adds": MAX_ADDS,
        "max_partials": MAX_PARTIALS,
        "target_1_R": TARGET_1_R,
        "trail_giveback": TRAIL_GIVEBACK,
        "trail_activate_pct": TRAIL_ACTIVATE_PCT,
        "max_daily_loss_pct": MAX_DAILY_LOSS_PCT,
        "max_notional_multiple": MAX_NOTIONAL_MULTIPLE,
    }


def describe() -> str:
    """一行说清当前生效的口径（启动日志用）。"""
    return ("信号口径：尖峰 %.0f 点（盘中极值）／意外 %.0f 点（收盘）｜"
            "爆仓缓冲 %.1f 倍｜加仓 %d 次｜分批 %d 次（同时关闭 P2 派发减半）｜"
            "轨迹回吐 %.0f%%（启用门槛 %.0f 点，与尖峰同一把尺子）"
            "｜单日亏损上限 %.0f%%｜名义上限 %.0f×权益"
            % (SURGE_AMPLITUDE_PTS, SURPRISE_PTS, SAFETY_MULTIPLE,
               MAX_ADDS, MAX_PARTIALS, TRAIL_GIVEBACK * 100.0,
               SURGE_AMPLITUDE_PTS, MAX_DAILY_LOSS_PCT * 100.0,
               MAX_NOTIONAL_MULTIPLE))

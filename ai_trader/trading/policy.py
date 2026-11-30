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

#: 收盘后的意外波动门槛（点）。它与 `SURGE_AMPLITUDE_PTS` 是**两套口径**，
#: 故意不合并：尖峰止盈是在盘中抢时间（形成中的极值），
#: 这个是收盘后给状态机判「这根算不算意外」用的（close − open）。
#: 合并会破坏其中一个的语义 —— 别为了「看起来统一」把它们并成一个常数。
SURPRISE_PTS = 500.0

#: 爆仓缓冲要求：`liq_buffer >= 此倍数 × 止损距离`。
#: 2.5 的含义：价格要走到爆仓价之前，必须先越过 2.5 个止损宽度，
#: 也就是「止损一定比爆仓先到」。这条是**安全余量**，不是优化参数。
SAFETY_MULTIPLE = 2.5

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
TRAIL_ACTIVATE_PCT = 0.4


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
    }


def describe() -> str:
    """一行说清当前生效的口径（启动日志用）。"""
    return ("信号口径：尖峰 %.0f 点（盘中极值）／意外 %.0f 点（收盘）｜"
            "爆仓缓冲 %.1f 倍｜加仓 %d 次｜分批 %d 次（同时关闭 P2 派发减半）｜"
            "轨迹回吐 %.0f%%（启用门槛 %.0f 点，与尖峰同一把尺子）"
            % (SURGE_AMPLITUDE_PTS, SURPRISE_PTS, SAFETY_MULTIPLE,
               MAX_ADDS, MAX_PARTIALS, TRAIL_GIVEBACK * 100.0,
               SURGE_AMPLITUDE_PTS))

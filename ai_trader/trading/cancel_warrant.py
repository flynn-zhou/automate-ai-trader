"""撤「人工单」的授权凭证（CancelWarrant），以及那道不许撤的红线。

## 为什么必须有这个东西（2026-12-01 生产事故）

用户 09:00 在账户上挂着两张低位做多单（`0.04@56423`、`0.03@56823`）。
系统为了挂出自己那张 `SELL 0.02 @59640`，在**一秒内**把两张都撤了；
空单随后成交，10:20 以 60310.10 平掉，亏 13.4U —— 权益的 12.5%。

最刺眼的一行日志就在撤单**前 1 秒**：

    [仓位] 兜底使实际风险 19.3U > 设定 R 8.0U（手数 0.0200 来自兜底）

系统**自己算出来**这笔单的真实风险是配置的 2.4 倍，喊完还是开了，
并为了开它拆了用户的单。

## 用户的裁决（2026-12-01 原话）

    「可以撤单。人工挂单了，系统现在要开仓，不差钱就不撤手工单，
      差钱就撤；系统没有开仓策略出来，干嘛撤我的单，需要的时候可以撤」

所以规则不是「永不撤」，是**有据才撤**：

1. 必须有一笔**真实存在**的开仓意图（不是顺手清理账户）
2. 必须**真的差钱** —— 够用就停，多撤一张都是越权
3. 这笔开仓自身风险**已经超设定**时，不许为它撤人工单  ← 红线
4. 每撤一张都要留痕 + 通知（撤了不告诉人，等于偷）

## 为什么不把判据写在调用点

撤人工单有**两条**路径：保证金闸（`_reclaim_margin`）和降杠杆
（`_clear_foreign_orders`）。把判据分别写在两边，就等于同一件事两个来源
—— 这个仓库已经因此栽过很多次（见 `policy.py` 的「一个口径，一个载体」）。

凭证只在这里判一次，两条路径都只能拿结论，不许自己再想一遍。
"""
from __future__ import annotations

from dataclasses import dataclass

#: 风险超设定的容差。**故意是 0**：超一点也算超。
#:
#: 为什么不留余量：兜底已经在「装不下就压风险」和「小于则取兜底」之间
#: 选了后者（用户 2026-11-26 的体验要求），也就是说风险超标这件事
#: **本来就已经被让过一次**了。再给它留一个容差，等于让两次。
RISK_EXCESS_TOLERANCE = 0.0


@dataclass(frozen=True)
class CancelWarrant:
    """撤一张**人工**挂单的授权凭证。

    `granted=False` 时必须带着 `deny_reason`，调用方**一个字的单都不许动**。
    """

    thesis_id: str = ""
    purpose: str = ""
    #: 这一笔需要的保证金、现有可用、缺口。
    need_margin: float = 0.0
    avail_margin: float = 0.0
    shortfall: float = 0.0
    #: 这一笔自身的风险与设定上限（U）。红线就判在这两个数上。
    risk_u: float = 0.0
    risk_cap_u: float = 0.0
    granted: bool = False
    deny_reason: str = ""

    def summary(self) -> str:
        """一行可落库、可推送、可事后复核的凭证摘要。"""
        return ("为【%s】撤人工单：需要 %.2fU / 可用 %.2fU / 缺口 %.2fU；"
                "本笔风险 %.2fU（上限 %.2fU）"
                % (self.purpose, self.need_margin, self.avail_margin,
                   self.shortfall, self.risk_u, self.risk_cap_u))


def judge(thesis_id: str, purpose: str, need_margin: float,
          avail_margin: float, risk_u: float, risk_cap_u: float,
          path: str = "margin") -> CancelWarrant:
    """判定「这一笔允不允许为了挂单去撤人工单」。

    ★ 判据只有三条，顺序即优先级：
      1. 不差钱 → 不撤（用户的经线：够用就不许动我的单）
      2. 风险未知 → 不撤（未知不是安全，本仓库的既有铁律）
      3. 本笔风险已超设定 → 不撤（红线：不许拿用户的多单去换一笔超标的单）

    ★ 为什么「不差钱」要单独成一条：`_reclaim_margin` 只在不够时才被调用，
      但降杠杆那条路径（`_clear_foreign_orders`）不检查这个 —— 它一旦
      被触发就是「全清」。两条路径共用这个函数，才能保证同一条纪律。

    ★★ 2026-12-05 修复：**判据 1 只对保证金路径成立，降杠杆路径必须跳过它。**

       证据：判据 1 触发的条件是 `short = need − avail <= 0`，而保证金路径
       （`engine.py` 约 8909）**只在 `avail < need` 时才会走到这里** ——
       也就是说 `short` 恒大于 0，判据 1 在那条路径上**永远不可能被触发**。
       它唯一能被走到的地方就是降杠杆路径，而那里它答的是个无关的问题：

           判据 1 问的是「这笔新单缺不缺钱」，日志实测 可用 137.27U ≥
           需要 41.30U，答案是「不缺」；
           但挡住降杠杆的不是新单缺钱，而是**交易所拒绝在挂单占用保证金
           时下调杠杆**（`live.py` 约 480-508 的 `skipped_orders`）。

       于是产生了一句自相矛盾的话：系统说「不差钱：没有理由撤人工单」，
       紧接着**把这笔真实交易丢掉**（实测 12-05 08:45:07、09:00:11 各一次，
       计划 `15m反包K|down|1796430600000|44622.8800`，日志随后
       「挂单未成功 → 丢弃本批剩…」「本根未成功挂出 → 状态退…」）。

       正确口径来自用户 2026-11-28 的裁决（原话）：
       「没有持仓时，以系统优先，合约金额和杠杆不对的时候，可以撤掉之前的
         限价挂单，调整杠杆到系统要求的杠杆倍数，再下单」
       —— **空仓时降杠杆是已授权的动作**，判据 1 不该拦。

       所以降杠杆路径只保留判据 2、3（风险未知 / 已超标）。红线不动，
       那句「同一结论两条路径都只能拿它」的纪律也不动 —— 只是把一条
       **语义错位**的判据从它不该管的路径上摘掉。

    :param path: ``"margin"``（差钱就撤）或 ``"leverage"``（降杠杆腾保证金）。
        ``"leverage"`` 时跳过判据 1。
    """
    try:
        need = float(need_margin or 0.0)
        avail = float(avail_margin or 0.0)
        r = float(risk_u or 0.0)
        cap = float(risk_cap_u or 0.0)
    except (TypeError, ValueError):
        need = avail = r = cap = 0.0
    short = need - avail

    base = dict(thesis_id=str(thesis_id or ""), purpose=str(purpose or ""),
                need_margin=need, avail_margin=avail,
                shortfall=short, risk_u=r, risk_cap_u=cap)

    if path != "leverage" and short <= 1e-9:
        return CancelWarrant(
            granted=False,
            deny_reason=("不差钱：可用 %.2fU ≥ 需要 %.2fU，没有理由撤人工单"
                         % (avail, need)), **base)

    if cap <= 0 or r <= 0:
        return CancelWarrant(
            granted=False,
            deny_reason=("本笔风险读不到（风险 %.2fU / 上限 %.2fU），"
                         "未知不等于安全，不许为它撤人工单" % (r, cap)), **base)

    if r > cap + RISK_EXCESS_TOLERANCE + 1e-9:
        return CancelWarrant(
            granted=False,
            deny_reason=("这笔开仓自身风险 %.2fU 已超设定 %.2fU（%.1f 倍），"
                         "不许为它撤人工单 —— 该拦的是这笔单，不是用户的单"
                         % (r, cap, (r / cap) if cap else 0.0)), **base)

    return CancelWarrant(
        granted=True,
        deny_reason="", **base)

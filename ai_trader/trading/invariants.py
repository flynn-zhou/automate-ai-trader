# -*- coding: utf-8 -*-
"""不变量自检 —— 让「两个都对的东西放在一起」的错，当场就响。

## 为什么要有这个模块

2026-11-30 那次复盘里，一轮会话修掉 11 个缺陷，**11 个全部能通过任何形式的
逐行审查**。因为它们每一处单独看都是对的，错在跨处矛盾：

    派生止损按目标杠杆 22× 算，实盘是 69×      —— 两处都对，合起来止损在爆仓外
    stop==0 既表示「没有止损」，又被当成「止损在入场价」参与算术
                                               —— 每个读者都对，合起来 P1 立刻全平
    P0 每轮命中并 return，P1/P2/P3/棘轮全在其后 —— 每条规则都对，合起来止盈不可达

这类缺陷的共同点不是「写错了」，是「**没有人在守着它们之间的关系**」。
所以修法不是再审一遍（审的人审的是同一份假设），而是把关系写成断言，
让它在运行中持续被检查。

## 五条不变量（每条对应一类真实事故）

| 编号 | 断言 | 对应的事故 |
|------|------|------------|
| I1 | 接管仓在管 ⟹ 系统侧止损为 0 | 重启从快照恢复旧 stop / 桥接把用户止损写回 stop / 15m 补止损分支 —— 三次静默推翻裁决 C |
| I2 | 接管仓在管 ⟹ 能看到用户的真实止损 | 用户的止损是「外来单」不入本地账，`working_orders` 恒 0 张，桥接直接退出，1R 退回爆仓预算 |
| I3 | 1R 必须是有限正数且 > 2×手续费 | `initial_risk` 取名义金额 → `profit_R ≈ 0` → 所有按 R 的止盈静默死亡 |
| I4 | 接管仓在管 ⟹ 交易所上没有我们的止损单 | 清零后必 `return`，几十行挂单逻辑成死代码，「零下单」靠运气不靠结构 |
| I5 | 接管仓的止盈分支必须可达 | P0 每轮 `return` 把 P2/P3/棘轮全部挡住，止盈一次都没生效过 |

## 设计约束

1. **纯函数**：不读库、不发网络、不看时钟。输入是 `Snapshot`，输出是
   `list[Violation]`。这样它能被测试钉死，也能在回放里跑。
2. **只报不修**：自检绝不动仓位、不动挂单。它的价值是「说出来」，
   一旦它开始修复，它自己就成了新的决策来源（又多一处真相）。
3. **分级**：`fatal` = 裁决被推翻/钱可能没了，必须喊人；
   `warn` = 信息缺口（比如用户在裸奔），进日志和风控表即可。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Optional

from .position_guard import (
    EXIT_STRUCTURE,
    EXIT_STOP,
    HOLD,
    PARTIAL_TP,
    REDUCE,
    GuardConfig,
    GuardPosition,
    decide as _decide,
)

#: 接管仓止损单的 clientOrderId 前缀（引擎侧同一份口径）。
#: ★ 不 import engine：engine 已经很大，反向依赖会成环。
ADOPTED_STOP_CID_PREFIX = "AI-SL-"

FATAL = "fatal"
WARN = "warn"


@dataclass(frozen=True)
class Violation:
    """一条被打破的不变量。"""

    code: str
    severity: str
    detail: str
    hint: str = ""

    def line(self) -> str:
        return "[不变量 %s·%s] %s%s" % (
            self.code, "致命" if self.severity == FATAL else "提示",
            self.detail, ("（%s）" % self.hint if self.hint else ""))

    def as_dict(self) -> dict:
        return {"code": self.code, "severity": self.severity,
                "detail": self.detail, "hint": self.hint}


@dataclass
class Snapshot:
    """自检用的一份只读快照。字段全部可缺省 —— 缺就是「这项没法判」。

    ★ 为什么不直接传引擎对象：那样自检就会依赖引擎的内部结构，
      改一个字段名就静默失效（正是我们要防的那类 bug）。
      显式结构体让「拿不到」也必须显式（None），而不是悄悄少一条断言。
    """

    #: 接管仓槽位（dict）；None = 当前没有接管仓
    adopted: Optional[dict] = None
    #: 策略仓槽位（dict）；None = 当前没有策略仓
    pos: Optional[dict] = None
    #: 当前价
    price: float = 0.0
    #: 守卫配置（用来算手续费门槛）
    guard_cfg: Any = None
    #: 交易所上**我们自己**的止损单：[(client_order_id, stop_price)]
    own_stop_orders: tuple = ()
    #: 账户权益（仅用于告警文案）
    equity: float = 0.0
    #: 关掉 I5（回放/测试里 decide 被替换时用）
    skip_reachability: bool = False

    def adopted_on(self) -> bool:
        a = self.adopted
        return bool(a) and abs(float(a.get("qty") or 0.0)) > 0


# --------------------------------------------------------------- 五条检查
def check(snap: Snapshot) -> list:
    """跑全部不变量，返回被打破的那些（空列表 = 全过）。"""
    out = []
    out.extend(_check_i1_adopted_stop_zero(snap))
    out.extend(_check_i2_adopted_user_stop(snap))
    out.extend(_check_i3_risk_basis(snap))
    out.extend(_check_i4_no_own_stop_order(snap))
    if not snap.skip_reachability:
        out.extend(_check_i5_reachability())
    return out


def _check_i1_adopted_stop_zero(snap: Snapshot) -> list:
    """I1：接管仓在管时，系统侧止损必须是 0（裁决 C）。"""
    if not snap.adopted_on():
        return []
    stop = float(snap.adopted.get("stop") or 0.0)
    if stop <= 0:
        return []
    return [Violation(
        "I1", FATAL,
        "接管仓的系统侧止损被写成了 %.4f（裁决 C 要求必须为 0）" % stop,
        "止损归用户在交易所侧管理；系统写回 stop 会让守卫又去管止损，"
        "并触发「清零→写回」的噪声回路")]


def _check_i2_adopted_user_stop(snap: Snapshot) -> list:
    """I2：接管仓在管时，必须能看见用户的真实止损（否则 1R 是编的）。"""
    if not snap.adopted_on():
        return []
    a = snap.adopted
    user_stop = float(a.get("user_stop") or 0.0)
    if user_stop > 0:
        return []
    face = float(a.get("entry") or 0.0)
    return [Violation(
        "I2", WARN,
        "接管仓看不到用户的真实止损（入场 %.2f，系统不会替你挂止损）" % face,
        "没有用户止损时 1R 只能按爆仓预算折算，止盈判定会失真；"
        "裸奔期间价格反向没有任何保护")]


def _check_i3_risk_basis(snap: Snapshot) -> list:
    """I3：1R 必须是有限正数、且大于两倍手续费。

    事故形状：`stop=0` 时 `initial_risk = |entry-0|*qty = 名义金额`，
    几百倍于真实风险，于是 `profit_R` 恒 ≈ 0 —— 所有按 R 的止盈
    （2R 分批、棘轮）全部静默死亡，而日志里一切正常。
    """
    out = []
    cfg = snap.guard_cfg
    fee_frac = (float(getattr(cfg, "fee_bps", 0.0) or 0.0) / 10000.0
                if cfg is not None else 0.0)
    for name, slot in (("接管仓", snap.adopted), ("策略仓", snap.pos)):
        if not slot or abs(float(slot.get("qty") or 0.0)) <= 0:
            continue
        entry = float(slot.get("entry") or 0.0)
        qty = abs(float(slot.get("qty") or 0.0))
        risk = float(slot.get("initial_risk") or 0.0)
        if risk <= 0 or risk != risk or risk in (float("inf"),):
            risk = float(slot.get("r_dist") or 0.0) * qty
        if risk <= 0 or risk != risk or risk == float("inf"):
            out.append(Violation(
                "I3", FATAL,
                "%s的 1R 不是有限正数（risk=%r，entry=%.2f，qty=%g）"
                % (name, slot.get("initial_risk"), entry, qty),
                "1R 坏了，所有按 R 的止盈（2R 分批/棘轮）都不会触发"))
            continue
        floor = 2.0 * fee_frac * entry * qty
        if floor > 0 and risk <= floor:
            out.append(Violation(
                "I3", WARN,
                "%s的 1R（%.6f）不比两倍手续费（%.6f）大"
                % (name, risk, floor),
                "1R 小于成本时，达到 1R 的止盈实际上是亏的"))
            continue
        # ★ 与用户止损对账：1R 必须等于「入场到用户止损」那段距离 × 数量。
        #   事故形状：`stop=0` 时 `initial_risk` 退化成**名义金额**
        #   （59587×0.001 = 59.59 U），而真实风险只有 1.087 U —— 差 55 倍，
        #   于是 profit_R 恒 ≈ 0，按 R 的止盈全部静默死亡。
        #   光看「1R 是不是有限正数」抓不到它（59.59 也是有限正数），
        #   必须拿它跟一个**独立来源的真实距离**比。
        user_stop = float(slot.get("user_stop") or 0.0)
        if name == "接管仓" and user_stop > 0 and entry > 0:
            expect = abs(entry - user_stop) * qty
            if expect > 0 and abs(risk - expect) > max(1e-9, 0.02 * expect):
                out.append(Violation(
                    "I3", FATAL,
                    "%s的 1R（%.6f）与你自己止损那一档（%.6f）不一致，"
                    "差 %.1f 倍" % (name, risk, expect,
                                    (risk / expect) if expect else 0.0),
                    "1R 被换成了别的口径（名义金额/爆仓预算），"
                    "按 R 的止盈（2R 分批/棘轮）会一直不触发"))
    return out


def _check_i4_no_own_stop_order(snap: Snapshot) -> list:
    """I4：接管仓在管时，交易所上不许有我们自己的止损单。"""
    if not snap.adopted_on():
        return []
    bad = []
    for item in (snap.own_stop_orders or ()):
        try:
            cid, px = item[0], item[1]
        except (TypeError, IndexError):
            continue
        if str(cid or "").startswith(ADOPTED_STOP_CID_PREFIX):
            bad.append((str(cid), px))
    if not bad:
        return []
    return [Violation(
        "I4", FATAL,
        "接管仓还在，但交易所上挂着我们的止损单：%s"
        % ", ".join("%s@%s" % (c, p) for c, p in bad[:4]),
        "裁决 C 要求系统不挂也不维护接管仓的止损单；"
        "这张单在触发时会平掉用户的仓")]


# ------------------------------------------------- I5：止盈分支可达性
#: 接管仓场景下**必须**可达的动作。没有任何一条能命中 = 止盈链断了。
EXPECTED_ADOPTED = (PARTIAL_TP, EXIT_STRUCTURE, HOLD)
#: 策略仓场景（有系统侧止损）额外要求 P0/P1 可达。
EXPECTED_SYSTEM_EXTRA = (EXIT_STOP, REDUCE)


def _adopted_probe() -> GuardPosition:
    """接管仓探针：没有系统止损，但用户止损给出了 1R。"""
    return GuardPosition(
        symbol="PROBE", direction="long", avg_entry=100.0, qty=1.0,
        stop_price=0.0, liq_price=60.0, initial_risk=2.0,
        target_price=None, partials_done=0)


def _system_probe() -> GuardPosition:
    """策略仓探针：有系统止损，几何健康（止损在爆仓内侧）。"""
    return GuardPosition(
        symbol="PROBE", direction="long", avg_entry=100.0, qty=1.0,
        stop_price=98.0, liq_price=94.0,
        initial_risk=2.0, target_price=None, partials_done=0)


def _squeezed_probe() -> GuardPosition:
    """策略仓探针：结构性缓冲被压薄到 2.0 倍（< 2.5）→ P0-b 该减仓。

    ★ 单独一个探针而不是复用 `_system_probe()`：健康几何永远到不了 P0-b，
      「减仓可达」就会变成一个看着有、其实没测的断言。
      缓冲 3.0 与 2.0 之间隔着的正是这道闸的位置。
    """
    return GuardPosition(
        symbol="PROBE", direction="long", avg_entry=100.0, qty=1.0,
        stop_price=98.0, liq_price=96.0,
        initial_risk=2.0, target_price=None, partials_done=0)


class _Kline:
    """最小 K 线证据对象（只为触发 P2 的形态分支）。"""

    def __init__(self, intent="none"):
        self.intent = intent
        self.evidence = ("probe",)
        self.panic_flush = False
        self.atr = 0.0
        self.low = None


def probe_actions(decide_fn=None) -> dict:
    """用代表输入跑一遍 decide()，返回 {动作: 命中次数}。

    ★ `decide_fn` 可注入：测试据此**故意换上一个坏掉的 decide**
      （比如模拟「P0 每轮 return」的历史事故），验证 I5 真的会响。
      一个抓不到已知事故的守卫，和没有守卫是一样的。
    """
    fn = decide_fn or _decide
    cfg = GuardConfig()
    cases = [
        # 接管仓：2R 浮盈 -> 应该分批止盈（P3）
        (_adopted_probe(), 104.0, _Kline()),
        # 接管仓：衰竭形态 -> 应该结构离场（P2）
        (_adopted_probe(), 101.0, _Kline("exhaustion")),
        # 接管仓：小幅浮盈 -> 应该持有（P5）
        (_adopted_probe(), 100.5, _Kline()),
        # 策略仓：价格越过止损 -> 应该止损离场（P1）
        (_system_probe(), 97.0, _Kline()),
        # 策略仓：结构性缓冲被压薄 -> 应该减仓（P0-b）
        (_squeezed_probe(), 100.0, _Kline()),
    ]
    hits = {}
    for pos, price, kline in cases:
        try:
            d = fn(pos, float(price), cfg, kline=kline)
            act = getattr(d, "action", None) or "?"
        except Exception as e:                          # noqa: BLE001
            act = "EXC:%s" % type(e).__name__
        hits[act] = hits.get(act, 0) + 1
    return hits


def _check_i5_reachability(decide_fn=None) -> list:
    hits = probe_actions(decide_fn)
    missing = [a for a in EXPECTED_ADOPTED if a not in hits]
    missing += [a for a in EXPECTED_SYSTEM_EXTRA if a not in hits]
    if not missing:
        return []
    return [Violation(
        "I5", FATAL,
        "守卫分支不可达：%s（探针实际命中 %s）"
        % (", ".join(missing), hits or "无"),
        "有一条更高优先级的规则每次都先命中并 return，"
        "它后面的规则会一次都不触发；这正是 2026-11-30"
        "「P0 短路导致止盈一次都没生效」的形状")]


def summary(violations) -> str:
    """一行摘要（日志/告警用）。"""
    if not violations:
        return "5 条不变量全部成立"
    fatal = [v for v in violations if v.severity == FATAL]
    warn = [v for v in violations if v.severity != FATAL]
    return "%d 条被打破（致命 %d / 提示 %d）：%s" % (
        len(violations), len(fatal), len(warn),
        "; ".join(v.code for v in violations))

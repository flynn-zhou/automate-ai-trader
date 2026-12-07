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

from dataclasses import dataclass, field, field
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

#: ★★ T168（2026-12-07 用户裁决）：I3 的 1R 对账**连续几轮**不成立才算致命。
#:
#:   3 轮 ≈ 15 秒（自检节流 5 分钟一次？不 —— 那是告警节流，判据每轮都跑）。
#:   取 3 的理由：真正的 1R 坏掉是永久性的，而「合并接管/加仓/部分平仓」
#:   留下的瞬时态撑不过一两轮桥接。给 3 轮，两边都够。
I3_FATAL_ROUNDS = 3


def _finite_positive(x: float) -> bool:
    """x 是有限正数吗（NaN / inf / 0 / 负数 全算否）。

    ★ 单独提出来是因为 I3 要在三个来源之间挑「第一个能用的 1R」，
      每处都写一遍 `risk <= 0 or risk != risk or risk == inf`
      就是同一判据抄三次 —— 抄漏一处（比如忘了 NaN）就会静默放过坏值。
    """
    return x > 0 and x == x and x != float("inf")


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
    #: ★★ T168（2026-12-07 用户裁决 ②）：I3 的**连续轮次**计数。
    #:
    #:   为什么需要它：I3 的 FATAL 会在「合并接管 / 加仓 / 部分平仓」的
    #:   **同一轮**误报 —— 那一刻 entry 或 qty 刚变，而 initial_risk 还是
    #:   上一轮的派生值，下一轮桥接就会自己修好。生产实测两次都长这样：
    #:     14:19:46 报「1R 15.54 vs 止损档 24.195，差 35.8%」，
    #:     而 id=104 是 14:19:45 落账的（只隔 1 秒），此后 25 分钟未复现。
    #:
    #:   一个「下一轮就自愈」的致命告警，代价不是更安全，而是**告警疲劳**
    #:   （第 ⑨ 类：会让真的致命被淹没）。
    #:
    #:   ★ 判据本身不动：T165 删掉 MFE 之后，人工仓还靠 2R 分批止盈，
    #:     而 2R 完全依赖 1R —— 1R 错了那条止盈会静默死亡，所以它必须
    #:     仍然是「致命」，只是**什么时候算致命**要改。
    #:
    #:   引擎持有这份字典（进程内），签名一变就归零。
    i3_streak: dict = field(default_factory=dict)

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
        user_stop = float(slot.get("user_stop") or 0.0)
        # ★ 1R 的取值顺序（2026-12-02）：
        #   1) `initial_risk` —— 守卫每次决策时按 (entry, 用户止损/爆仓预算)
        #      算出来并写回槽里的值，也就是引擎**真正会用**的那个数；
        #   2) `r_dist`（点距离）× 数量 —— 守卫还没算时的近似；
        #   3) 用户止损已知就**当场算**：|entry - user_stop| × qty。
        #      这一档专门兜「刚重启、桥接还没跑」的那几秒：此时 1R 明明
        #      可以算出来，只是还没人算，不能因此判成「1R 坏了」。
        risk = float(slot.get("initial_risk") or 0.0)
        if not _finite_positive(risk):
            risk = float(slot.get("r_dist") or 0.0) * qty
        if not _finite_positive(risk) and user_stop > 0 and entry > 0:
            risk = abs(entry - user_stop) * qty
        if not _finite_positive(risk):
            # ★ 这里以前是 FATAL（"1R 不是有限正数"）。但它守的前提是
            #   「1R 算得出来」——算不出来 ≠ 1R 坏了，那件事 I2 已经报过。
            #   拿一个查不出问题的判据去喊致命，代价是每次重启都刷一条，
            #   人很快学会无视这条告警（这条闸本来是防"R 静默死亡"的）。
            out.append(Violation(
                "I3", WARN,
                "%s的 1R 无法确定（既没有用户止损，也没有爆仓预算）" % name,
                "R 口径缺失：按 R 的止盈（2R 分批/棘轮）此刻不会触发；"
                "用户止损桥接成功后自动恢复"))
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
        if name == "接管仓" and user_stop > 0 and entry > 0:
            expect = abs(entry - user_stop) * qty
            if expect > 0 and abs(risk - expect) > max(1e-9, 0.02 * expect):
                # ★★ T168（2026-12-07 用户裁决 ②③）：连续 3 轮才升 FATAL。
                #
                #   生产两次实测（10:32 / 14:19）都是「合并接管/加仓后**同一轮**」
                #   的瞬时态：entry 或 qty 刚变，initial_risk 还是旧的派生值，
                #   下一轮桥接自己就修好了。14:19:46 那次，id=104 是 14:19:45
                #   落账的（只隔 1 秒），此后 25 分钟未复现。
                #
                #   ★ 为什么不是直接降级：真正的 1R 坏掉是**永久性**的，而瞬时态
                #     撑不过一轮桥接。所以用「连续几轮」区分这两者 —— 判据不动，
                #     只动「什么时候算致命」。
                #
                #   ★ 签名 = (entry, qty, user_stop)：任何一个变了，就说明仓位
                #     这一轮刚发生变化，此时 initial_risk 尚未跟上**是预期的**，
                #     计数归零重来 —— 这就是「同一轮重算」：给桥接一轮机会，
                #     而不是把「仓位刚变」本身当成故障。
                sig = (name, round(entry, 4), round(qty, 10),
                       round(user_stop, 4))
                st_rec = snap.i3_streak.get(name) or {}
                if st_rec.get("sig") != sig:
                    streak = 1
                else:
                    streak = int(st_rec.get("n") or 0) + 1
                snap.i3_streak[name] = {"sig": sig, "n": streak}
                # 溯源（用户裁决 ②）：两个操作数各自的来历必须印出来。
                #   以前只有「两个数不一致」，查不出是谁旧了 —— 那正是这条
                #   告警两次都查不实的原因。
                _src = (
                    "initial_risk"
                    if _finite_positive(float(slot.get("initial_risk") or 0.0))
                    else ("r_dist×qty"
                          if _finite_positive(
                              float(slot.get("r_dist") or 0.0) * qty)
                          else "当场算"))
                detail = (
                    "%s的 1R（%.6f）与你自己止损那一档（%.6f）不一致，"
                    "是它的 %.2f 倍（相差 %.1f%%）"
                    "［entry %.2f｜qty %.6f｜user_stop %.2f｜R 来源 %s｜连续 %d 轮］"
                    % (name, risk, expect,
                       (risk / expect) if expect else 0.0,
                       abs(risk - expect) / expect * 100.0 if expect else 0.0,
                       entry, qty, user_stop, _src, streak))
                if streak < I3_FATAL_ROUNDS:
                    # 瞬时态：下一轮桥接就会修好。只提示，不喊致命。
                    out.append(Violation(
                        "I3", WARN, detail,
                        "仓位本轮刚变化（合并接管/加仓/部分平仓），1R 还没跟上；"
                        "连续 %d 轮复现才升为致命" % I3_FATAL_ROUNDS))
                else:
                    out.append(Violation(
                        "I3", FATAL, detail,
                        "1R 被换成了别的口径（名义金额/爆仓预算），或者"
                        "r_dist 是旧 entry 算出来的缓存值，"
                        "且**连续 %d 轮未自愈**；"
                        "按 R 的止盈（2R 分批/棘轮）会一直不触发" % streak))
            else:
                # 本轮一致 → 连续计数归零（「连续」就是字面意思）。
                snap.i3_streak.pop(name, None)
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

# -*- coding: utf-8 -*-
"""生产边界：kill switch、硬上限、影子模式。

## 为什么单独一层，而不是在每个策略里加判断

2026-11-30 复盘（用户提问：「系统怎么总是这么多 bug，如果策略本身错了怎么办」）
得出的结论是：现在所有「不能下单」的理由都活在**策略代码里**
（`sizing` 的仓位闸、`guard` 的连亏闸、`pending` 的各种 gate）。
它们的共同缺陷是 —— **策略写错的时候，保护也一起写错**。

一个只在策略正确时有效的保护，不是保护。

所以这一层的设计约束是三条，缺一条就退回原样：

  1. **不读策略的任何状态**：只吃「名义金额 / 权益 / 当日已实现盈亏」
     这些账户事实。策略怎么想的不重要，它想下的单有多大才重要。
  2. **挂在执行器的外面**（`BoundaryExecutor` 代理），不在策略里加 if。
     代理的覆盖面由「谁能调执行器」决定，而不是由「谁记得加判断」决定。
     本项目已经用两种形状栽过：漏加一道闸（2026-11-17 挂单路径）、
     和闸写对了但注释描述的是修复、代码没做（C2 费种写死）。
  3. **非对称**：只拦「增加风险」，永远放行「减少风险」。
     见 `is_risk_reducing()` —— 这一条是硬的，不许为了任何理由放宽，
     否则 kill switch 自己会变成风险（想平仓的时候平不掉）。

## 三个组件

| 组件 | 作用 | 进程无关 |
|------|------|----------|
| kill switch | 一个文件的存在即为「停手」 | ✅ 重启后仍然生效 |
| 硬上限 | 名义金额 / 当日亏损超过阈值即拒新仓 | ✅ 纯函数，无内存状态 |
| 影子模式 | 只记录「本该拦什么」，不真的拦 | — |

★ kill switch 为什么用**文件**而不是数据库行或内存标志：

  · 内存标志重启就没了 —— 出事的时候最常做的动作就是重启，
    于是「停了」变成「又跑起来了」。这正是本模块要防的失效模式。
  · 数据库行也行，但 kill switch 要在**交易所 API 挂掉**的时候还能用
    （往往正是那种时候才需要它），而读数据库和读文件的可达性不同。
  · 文件还有一个运维上不可替代的性质：`touch data/KILL` 就够了，
    不需要进 python、不需要连数据库、不需要记表名。
"""
from __future__ import annotations

import os
import time
from dataclasses import dataclass, field
from typing import Any, Optional, Tuple

# ---------------------------------------------------------------- 判定码
OK = "ok"
KILL_SWITCH = "kill_switch"
NOTIONAL_CAP = "notional_cap"
DAILY_LOSS_CAP = "daily_loss_cap"
ACCOUNT_UNKNOWN = "account_unknown"
#: 当日基准权益未知 → 百分比亏损上限判不了。
#: 单独一个 code 而不是悄悄放行：那样「亏损保护没在算」与「在算且没到线」
#: 在日志上完全一样，而这正是本模块要消灭的那类静默。
DAILY_BASIS_UNKNOWN = "daily_basis_unknown"

#: 默认 kill switch 路径（相对仓库根）。生产用绝对路径注入，见 `default_kill_path()`。
KILL_FILE_NAME = "KILL"


def default_kill_path(root: str = "") -> str:
    """`<root>/data/KILL`。没有 root 时按本文件位置推仓库根。"""
    if not root:
        root = os.path.dirname(os.path.dirname(os.path.dirname(
            os.path.abspath(__file__))))
    return os.path.join(root, "data", KILL_FILE_NAME)


@dataclass(frozen=True)
class Verdict:
    """一次边界判定的结论。

    ★ `allowed` 与 `code` 必须**同时**存在。只返回 bool 的话，
      日志里就只剩「被拦了」，而「被哪一条拦的」正是下次要看的东西
      （本项目反复吃过「事后无法判断用的是哪套口径」的亏）。
    """
    allowed: bool
    code: str
    detail: str = ""

    def __bool__(self) -> bool:      # 让 `if verdict:` 也能用，语义一致
        return self.allowed

    def line(self) -> str:
        return "%s（%s）%s" % ("放行" if self.allowed else "拦截",
                              self.code, self.detail)


@dataclass
class BoundaryCfg:
    """边界参数。全部为 None/0 表示该项不启用（**默认不启用**）。

    ★ 默认不启用不是「没做完」，是刻意的：这些阈值是**部署裁决**，
      要由用户定（名义金额几倍、单日亏多少 U）。代码替用户拍一个数字，
      就等于让一个没人同意的限制去拦真实订单 —— 那比不拦更糟。

    Attributes:
        max_notional_ratio: 总名义金额 / 权益 的上限（50.0 = 50 倍权益）。
        max_daily_loss_pct: 当日亏损上限，按**当日基准权益**的比例
            （0.60 = 亏到 60% 就拒新仓）。
        max_daily_loss_u: 当日亏损上限的绝对金额版本（U）。
            与 `max_daily_loss_pct` **任一命中即拦**；通常只配一个。
        shadow: True = 只记录不拦（影子模式）。**上线第一步必须用它**，
            否则第一次生效就是一次没有观察期的强制。
        kill_path: kill switch 文件路径。
    """

    max_notional_ratio: Optional[float] = None
    max_daily_loss_pct: Optional[float] = None
    max_daily_loss_u: Optional[float] = None
    shadow: bool = True
    kill_path: str = ""

    def active(self) -> bool:
        """是否值得把边界挂到执行器上。

        ★ kill switch 单独算「值得」：它不需要任何数字裁决
          （文件存在=停手，不存在=正常），配了路径就应当立即生效。
          这是唯一一条可以零参数上线的保护，没理由等。
        """
        return bool(self.kill_path) or self._caps_set()

    def _caps_set(self) -> bool:
        return (self.max_notional_ratio is not None
                or self.max_daily_loss_pct is not None
                or self.max_daily_loss_u is not None)


class Boundary:
    """生产边界的判定逻辑（纯函数 + 一次文件 stat，无其它副作用）。

    ★ 刻意**不持有** positions / 策略状态 / 内存计数：
      任何「记住了什么」的字段都会在重启后归零，而归零的保护等于没有。
      kill switch 用文件、上限用账户事实，两者都不需要本对象记东西。
    """

    #: kill switch 的 stat 节流（毫秒）。每 3 秒循环里 stat 一次文件是几十微秒，
    #: 但下单路径上没必要重复问同一个问题：1 秒内复用上一次结论。
    KILL_CHECK_MS = 1000

    def __init__(self, cfg: Optional[BoundaryCfg] = None, *,
                 clock=None):
        self.cfg = cfg or BoundaryCfg()
        self._clock = clock or (lambda: int(time.time() * 1000))
        self._kill_ok_until = 0
        self._kill_verdict = Verdict(True, OK, "")

    # ------------------------------------------------------ kill switch
    def kill_check(self, *, force: bool = False) -> Verdict:
        """读 kill switch 文件。存在即「停手」。

        ★ 文件内容（若有）当作原因写进日志 —— 运维在 `echo "手动停手" > KILL`
          之后不用再口头解释发生了什么。

        ★ 读不到路径**不算**被 kill：kill switch 的失效方向必须是
          「保护消失」而不是「交易停止」。理由：
            读不到（路径不存在/权限）更可能是配置问题；
            把配置问题变成「永远不下单」，会让人把它整个关掉，
            那时候真正的 kill 也没了。宁可吵，不要哑。
          但「吵」必须真的吵 —— 见 `_note_unreadable`，同一进程只吼一次，
          因为每 3 秒一条会淹没日志（本项目已有先例：1725 条重复失败日志）。
        """
        now = self._clock()
        if not force and now < self._kill_ok_until:
            return self._kill_verdict

        path = self.cfg.kill_path
        verdict = Verdict(True, OK, "")
        if path:
            try:
                if os.path.exists(path):
                    reason = ""
                    try:
                        reason = self._read_reason(path)
                    except Exception:
                        reason = "(内容读不出)"
                    verdict = Verdict(
                        False, KILL_SWITCH,
                        "kill switch 文件存在：%s%s"
                        % (path, ("｜原因：" + reason) if reason else ""))
            except Exception as e:      # stat 本身失败（权限/路径非法）
                verdict = Verdict(True, OK, "")
                self._note_unreadable(path, e)
        self._kill_ok_until = now + self.KILL_CHECK_MS
        self._kill_verdict = verdict
        return verdict

    @staticmethod
    def _read_reason(path: str) -> str:
        """读 kill 文件里的原因文本。

        ★ 为什么要试多种编码：运维写这个文件时不会去想编码 ——
          `echo "手动停手" > KILL` 在 Windows 上是 GBK、在 Linux 上是 UTF-8。
          而这条原因**恰恰是在最需要读它的时候**（出事了要停手）才被读，
          那一刻显示成乱码，等于这一行日志白写了。
          实测过：用默认编码写的中文在这里读出来是 `\ufffd` 一片。

        编码顺序：UTF-8（最常见且是本仓库的约定）→ GBK（中文 Windows 默认）
        → latin-1（无条件成功，兜底不抛）。
        """
        with open(path, "rb") as f:
            raw = f.read(4096)
        for enc in ("utf-8", "gbk"):
            try:
                return (raw.decode(enc) or "").strip()[:200]
            except UnicodeDecodeError:
                continue
        return (raw.decode("latin-1", errors="replace") or "").strip()[:200]

    def _note_unreadable(self, path: str, err: Exception) -> None:
        """同一路径只吼一次：反复刷同一条告警等于没有告警。"""
        seen = getattr(self, "_kill_warned", None)
        if seen is None:
            seen = self._kill_warned = set()
        if path in seen:
            return
        seen.add(path)
        try:
            import logging
            logging.getLogger(__name__).warning(
                "[边界] kill switch 路径读不了（按「未停手」处理）：%s｜%s",
                path, err)
        except Exception:
            pass

    @property
    def killed(self) -> bool:
        return not self.kill_check().allowed

    # ---------------------------------------------------------- 硬上限
    def check_increase(self, *, notional: float, equity: float,
                       day_pnl: float = 0.0, day_start_equity: float = 0.0,
                       label: str = "") -> Verdict:
        """判定一笔「会增加风险」的单能不能发。

        Args:
            notional: 这笔单的**名义金额**（含本笔，调用方负责累加持仓）。
            equity: 当前权益（U）。<=0 视为账户未知。
            day_pnl: 当日已实现盈亏（U，亏损为负）。用于绝对金额上限。
            day_start_equity: 当日基准权益（U）。用于百分比上限。
                ★ 必须与 `guard.py` 的当日基准**同源**（`guard_state` 表），
                  否则「今天亏多少」会有两个算法 —— 那正是本模块要消灭的形状。
            label: 日志用的说明（下单原因）。

        ★ 两个亏损口径（百分比 / 绝对金额）**任一命中即拦**。
          百分比是用户 11-30 的口径（60%），绝对金额留给「就是不想亏超过 X U」
          这种场景。同时配两个也安全（取更严的那个先命中）。

        ★ 为什么用「权益<=0」当未知而不是放行：
          权益拿不到时，名义金额上限这个判据**失去分母**，
          任何比值都算不出来。这时放行等于说「不知道账户多大，所以随便下」。
          但也不能一律拦死（那会把「查询抖动」变成「停止交易」）——
          所以这里判 `account_unknown` 且**拦**，因为这条链只在
          「已经决定要下单」时被调用，而它前面必然有过权益查询；
          拿不到权益就来下单，本身就是异常。

        Returns:
            Verdict。`shadow=True` 时 `allowed` 恒为 True，但 code 仍如实返回
            （调用方据此记「本该拦」）。
        """
        kv = self.kill_check()
        if not kv.allowed:
            return self._maybe_shadow(kv, label)

        cfg = self.cfg
        #: 判不了的判据（**不中断**，见下）
        unknown: list = []
        # --- 当日亏损上限（先判它：亏到线了就没什么可算的了）
        if cfg.max_daily_loss_pct is not None:
            cap = abs(float(cfg.max_daily_loss_pct))
            if cap > 0:
                if day_start_equity is None or float(day_start_equity) <= 0:
                    # ★ 基准未知时**不静默放行**：那等于「亏损保护消失」而
                    #   日志上看不出来。但也不拦死 —— 与 `guard.py` 同口径
                    #   （它在 day_start_equity<=0 时同样跳过判定）。
                    # ★★ 但**绝不能就此 return**：那会让这一条判不了的判据
                    #    把后面能判的判据（名义上限）整个短路掉。
                    #    这是本项目缺陷分类里的「优先级链早退」，我在这条
                    #    判据的第一版里又造了一个 —— 被
                    #    `tools/diag_boundary_shadow.py` 当场抓到：
                    #    名义 69× 竟然报的是 daily_basis_unknown。
                    unknown.append(
                        "当日基准权益未知（%r），百分比亏损上限无法判定"
                        % (day_start_equity,))
                else:
                    loss_pct = ((float(day_start_equity) - float(equity))
                                / float(day_start_equity))
                    if loss_pct >= cap:
                        return self._maybe_shadow(
                            Verdict(False, DAILY_LOSS_CAP,
                                    "当日亏损 %.1f%% 触及上限 %.1f%%"
                                    "（基准 %.2fU → 现 %.2fU）｜%s"
                                    % (loss_pct * 100.0, cap * 100.0,
                                       day_start_equity, equity, label)), label)

        if cfg.max_daily_loss_u is not None:
            limit = abs(float(cfg.max_daily_loss_u))
            if limit > 0 and float(day_pnl) <= -limit:
                return self._maybe_shadow(
                    Verdict(False, DAILY_LOSS_CAP,
                            "当日已实现 %.2fU 触及上限 -%.2fU｜%s"
                            % (day_pnl, limit, label)), label)

        # --- 名义金额上限
        if cfg.max_notional_ratio is not None:
            ratio = float(cfg.max_notional_ratio)
            if ratio > 0:
                if equity is None or float(equity) <= 0:
                    return self._maybe_shadow(
                        Verdict(False, ACCOUNT_UNKNOWN,
                                "权益拿不到（%r），名义上限没有分母｜%s"
                                % (equity, label)), label)
                cap = ratio * float(equity)
                if float(notional) > cap:
                    return self._maybe_shadow(
                        Verdict(False, NOTIONAL_CAP,
                                "名义 %.2fU > 上限 %.2fU（%.2f×权益 %.2fU）｜%s"
                                % (notional, cap, ratio, equity, label)), label)

        # 没有一条拦住，但有判不了的 → 放行并把「没在算」这件事说出来。
        if unknown:
            return self._maybe_shadow(
                Verdict(True, DAILY_BASIS_UNKNOWN,
                        "；".join(unknown) + "｜%s" % (label,)), label)

        return Verdict(True, OK, label)

    def _maybe_shadow(self, verdict: Verdict, label: str) -> Verdict:
        """影子模式下把「拦」改写成「放行 + 记下本该拦的理由」。

        ★ 为什么影子模式的结论必须带回 `code`：
          影子期的全部价值就是「上线前先看它会拦什么」。
          如果影子模式只返回 True 而丢掉理由，那就什么都观察不到，
          与「根本没接这一层」在日志上无法区分。
        """
        if not self.cfg.shadow:
            return verdict
        return Verdict(True, verdict.code, verdict.detail + "（影子模式：只记录未拦截）")

    # ---------------------------------------------- 新逻辑只作用于新仓
    def applies_to(self, entry_ts: int, since_ms: int) -> bool:
        """新的出场/边界逻辑是否适用于这笔仓。

        Args:
            entry_ts: 该仓的入场时间（毫秒）。
            since_ms: 新逻辑的生效时刻（毫秒）。0 = 对所有仓生效。

        ★ 为什么需要它：改出场逻辑时，**已经开着的仓**是拿旧规则建的。
          把新规则套上去，会出现「仓位是在旧假设下建的、却按新假设被处理」——
          11-30 那笔 99.6% 的强平就是这个形状的一种（用一套几何去判另一套建的仓）。
          只作用于新仓，等于让改动的影响面停在「未来」。
        """
        if not since_ms or since_ms <= 0:
            return True
        return int(entry_ts or 0) >= int(since_ms)

    # ------------------------------------------------------------ 描述
    def describe(self) -> str:
        """一行说清当前边界（启动日志用）。"""
        cfg = self.cfg
        parts = []
        parts.append("kill switch %s" % (cfg.kill_path or "未配置"))
        parts.append("名义上限 %s"
                     % ("未启用" if cfg.max_notional_ratio is None
                        else "%.2f×权益" % cfg.max_notional_ratio))
        if cfg.max_daily_loss_pct is not None:
            parts.append("当日亏损上限 %.1f%%（按当日基准权益）"
                         % (abs(cfg.max_daily_loss_pct) * 100.0))
        elif cfg.max_daily_loss_u is not None:
            parts.append("当日亏损上限 %.2fU" % abs(cfg.max_daily_loss_u))
        else:
            parts.append("当日亏损上限 未启用")
        parts.append("模式 %s" % ("影子（只记录不拦）" if cfg.shadow else "强制"))
        return "生产边界：" + "｜".join(parts)


# ======================================================================
# 执行器代理：把边界挂在**唯一**的下单出口上
# ======================================================================
class BoundaryExecutor:
    """执行器代理：所有「增加风险」的单先过边界，其余原样透传。

    ## 为什么用代理，而不是在策略里加判断

    覆盖面由「谁调执行器」决定 —— 引擎里 `self.ex.*` 是唯一的出站口
    （实测只有 `place_order` 1 处 + `market_order` 4 处）。包在这里，
    新加的策略自动受约束；而在策略里加判断，新策略会漏。
    本项目已经因为「挂单路径漏了一道闸」出过事（2026-11-17）。

    ## 非对称是硬的

    `reduce_only=True`、以及平仓方向的市价单 **永远放行**。
    没有例外，也不接受配置。
    """

    def __init__(self, inner: Any, boundary: Boundary,
                 *, log=None, on_block=None, facts=None):
        self._inner = inner
        self._boundary = boundary
        self._log = log
        self._on_block = on_block
        #: 账户事实提供者：`() -> {"equity", "day_start_equity",
        #: "day_pnl", "notional"}`。
        #:
        #: ★ 为什么不由代理自己去执行器上读：执行器**没有**当日基准权益
        #:   这个概念（它只认余额和仓位）。当日基准在 `guard_state` 表里，
        #:   由 `guard.py` 持有并做了重启恢复。
        #:   ★★ 这很重要：如果代理自己另算一个「今天亏了多少」，
        #:      就又是「同一个口径两处计算」——正是 INV-2 修掉的形状。
        #:      所以代理**只消费**引擎给的数，不自创。
        self._facts = facts
        #: 影子期统计：(code -> 次数)。**只读**，供诊断。
        self.shadow_hits: dict = {}

    # ---- 透传：这不是「包装一个执行器」，是「在下单口加一道闸」，
    #      其余能力必须完全等同一个真实执行器（少一个属性就会在别处 AttributeError）
    def __getattr__(self, name):
        return getattr(self._inner, name)

    def __setattr__(self, name, value):
        """属性写回**内层**执行器（2026-12-01 审查发现）。

        ★ 这个代理原来只有 `__getattr__`，没有 `__setattr__`。于是
          「代理套代理」时（订单网关包在边界外面，见 `main.py`），
          `setattr(gateway, "pos_side", v)` 只会落在**代理对象**上：
          真实执行器永远收不到，而读的时候经 `__getattr__` 又能读到 ——
          看起来一切正常，直到某个直接读 `executor.<attr>` 的地方
          拿到缺省值。

          这类「写到一个层、读却穿过所有层」的组合缺陷不会有任何报错，
          只会表现为「某个字段偶尔是旧的」。所以写必须一路走到底。

        ★ 构造期的私有字段（`_inner` / `_boundary` / …）仍然写自己，
          否则 `__init__` 会把它们写到执行器上去污染对方。
        """
        if name.startswith("_"):
            object.__setattr__(self, name, value)
            return
        target = object.__getattribute__(self, "_inner")
        seen = set()
        while True:
            inner = getattr(target, "_inner", None)
            if inner is None or id(target) in seen:
                break
            seen.add(id(target))
            target = inner
        setattr(target, name, value)

    @property
    def inner(self):
        return self._inner

    # ---------------------------------------------------------- 判定
    def _account(self) -> dict:
        """取账户事实。刻意只读缓存字段，**不在这里发起网络请求**。

        理由：这是下单路径，多一次网络往返就多一次「下单时账户已变」的窗口；
        而且 `equity()` 失败会把「能不能下单」变成「网络好不好」。
        引擎每轮都会刷新这些值，直接用。

        ★ `_facts` 拿不到时**退化**为「只从执行器读得出的那几项」，
          并且 `day_start_equity` 明确为 0（= 未知）——
          于是百分比亏损上限会产出 `daily_basis_unknown` 这个可观测的 code，
          而不是静默跳过判定。
        """
        if self._facts is not None:
            try:
                got = self._facts() or {}
                if isinstance(got, dict):
                    return got
            except Exception:
                pass
        return {
            "equity": float(getattr(self._inner, "last_equity", 0.0) or 0.0),
            "day_start_equity": 0.0,
            "day_pnl": float(getattr(self._inner, "day_realized_pnl", 0.0) or 0.0),
            "notional": float(getattr(self._inner, "last_notional", 0.0) or 0.0),
        }

    def _estimate_notional(self, qty: float, price: Optional[float]) -> float:
        """本笔名义金额 = 手数 × 参考价。没有价就返回 0（上限判不了，不硬拦）。"""
        try:
            q = abs(float(qty or 0.0))
            p = float(price or 0.0)
        except Exception:
            return 0.0
        if q <= 0 or p <= 0:
            # 没有参考价时用最新标记价兜底；再没有就返回 0
            for attr in ("last_price", "mark_price_cache"):
                try:
                    p = float(getattr(self._inner, attr, 0.0) or 0.0)
                except Exception:
                    p = 0.0
                if p > 0:
                    break
        return q * p if q > 0 and p > 0 else 0.0

    def _check(self, qty: float, price: Optional[float], label: str) -> Verdict:
        """把「本笔 + 现有持仓」的名义金额一起交给边界判定。

        ★ 必须累加现有持仓：`max_notional_ratio` 是对**总名义金额**的上限
          （50× 权益）。只看本笔的话，一笔 0.01 永远过得了 50× 监察，
          而真正的敞口是「已有 40× + 再加 0.01」。
          这是「判据的分母与分子必须指同一件事」——
          本项目曾因为「止损宽度用目标杠杆算、实盘是另一个杠杆」出过事。
        """
        acct = self._account()
        try:
            held = float(acct.get("notional") or 0.0)
        except Exception:
            held = 0.0
        this = self._estimate_notional(qty, price)
        return self._boundary.check_increase(
            notional=held + this,
            equity=float(acct.get("equity") or 0.0),
            day_start_equity=float(acct.get("day_start_equity") or 0.0),
            day_pnl=float(acct.get("day_pnl") or 0.0),
            label=label)

    def _record(self, verdict: Verdict, what: str) -> None:
        if verdict.code != OK:
            self.shadow_hits[verdict.code] = self.shadow_hits.get(
                verdict.code, 0) + 1
            if self._log:
                try:
                    self._log(verdict, what)
                except Exception:
                    pass
        if not verdict.allowed and self._on_block:
            try:
                self._on_block(verdict, what)
            except Exception:
                pass

    # ------------------------------------------------- 增加风险的入口
    async def place_order(self, side: str, qty: float, **kw):
        """挂单。`reduce_only=True` 的挂单是**减少**风险，放行。"""
        if kw.get("reduce_only"):
            return await self._inner.place_order(side, qty, **kw)
        v = self._check(qty, kw.get("price"),
                        "挂单 %s %s" % (side, qty))
        # ★ 无条件记录：影子模式下 `allowed` 恒为 True，
        #   若只在「真拦」时记录，影子期就**一条都观察不到** ——
        #   与「这一层根本没接」在日志上完全一样。
        #   第一版就是这么写的，被自己的冒烟测试抓出来（hits 为空）。
        self._record(v, "place_order")
        if not v.allowed:
            # ★ 返回「失败」而不是抛异常：执行器的契约是
            #   `(PendingOrder, 错误说明)`、**不抛**。边界拦住一张单
            #   与交易所拒绝一张单，对调用方应该是同一件事。
            return None, "被生产边界拦截：%s" % v.line()
        return await self._inner.place_order(side, qty, **kw)

    async def market_order(self, side: str, qty: float, **kw):
        """市价单。`reduce_only=True` 放行（平仓永远可达）。"""
        if kw.get("reduce_only"):
            return await self._inner.market_order(side, qty, **kw)
        v = self._check(qty, None,
                        "市价 %s %s %s" % (side, qty, kw.get("reason", "")))
        self._record(v, "market_order")     # 同上：影子模式也必须留痕
        if not v.allowed:
            return _rejected_fill("被生产边界拦截：%s" % v.line())
        return await self._inner.market_order(side, qty, **kw)


def _rejected_fill(why: str):
    """构造一个「未成交」的 FillResult，字段与真实执行器**逐字对齐**。

    ★ 为什么不返回 None：`market_order` 的调用方会读 `fill.ok` / `fill.qty` /
      `fill.reason`。返回 None 会在调用方 AttributeError，而那个异常会被
      外层 try 兜住写成 engine_error —— 于是「边界拦住了一单」伪装成系统故障。
      本项目的纪律是：**拦截必须长得像一次正常的业务拒绝**。

    ★ 字段名必须是 `reason` 而不是 `error`：`FillResult` 的定义在
      `exchange/base.py`，`engine.py` 的失败分支读的是 `fill.reason or fill.status`。
      第一版我按直觉写成 `error=`，如果那个 except 兜底生效，
      日志里就会永远只显示 `rejected`（status），把真正的原因吞掉 ——
      又一个「字段名看着对、其实是空的」。

    ★ `status="rejected"` 而不是自造一个新状态：下游有按 status 分支的代码，
      新状态会掉进所有 `else` 分支。原因写进 `reason`。
    """
    from ..exchange.base import FillResult

    return FillResult(ok=False, price=0.0, qty=0.0, fee=0.0, order_id="",
                      status="rejected", reason=why)


# ======================================================================
# 影子模式：记录「本该拦什么」，用于上线前的观察期
# ======================================================================
@dataclass
class ShadowReport:
    """影子期汇总。用 `db.log_risk` 之外的地方也能读。"""
    hits: dict = field(default_factory=dict)

    def add(self, code: str) -> None:
        self.hits[code] = self.hits.get(code, 0) + 1

    def summary(self) -> str:
        if not self.hits:
            return "影子期：没有任何单会被拦（边界与当前行为一致）"
        return "影子期：%s" % "｜".join(
            "%s %d 次" % (k, v) for k, v in sorted(self.hits.items()))

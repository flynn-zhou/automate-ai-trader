# -*- coding: utf-8 -*-
"""运行时可调参数（本金 / 每笔风险% / 杠杆 / 惊喜K线阈值），Web 上改立刻影响决策。

为什么要这个模块
----------------
用户的要求是「在 Web 显眼位置能配置，我实时调整」。所以参数不能只在
/etc/ai-trader/env 里——改一次要重启服务，等于没有实时性。

实时性从哪来
------------
Engine 构造时保存的是 **对象引用**：self.tcfg = cfg.trading，
并且每次决策现读 self.tcfg.risk_pct / max_leverage（不缓存数值）。
因此本模块直接改那个 dataclass 的字段，**下一次决策立即生效**，无需重启。
这是「引用共享」带来的性质，不是巧合——如果哪天引擎改成启动时拷贝一份数值，
这里会静默失效，所以测试里有一条专门盯这件事。

校验规则只有一处
----------------
范围校验全部委托给 ai_trader.trading.sizing.SizingConfig：
它已经在 __post_init__ 里拒绝 risk_pct<=0 / >100、1/leverage-mmr<=0 等。
本模块**不再写第二套 if**，只负责「存 / 取 / 套用到 cfg」。
"""
from __future__ import annotations

import json
import logging
import os
import sqlite3
import threading

# ★ C3（2026-12-08 审计）：样本预算默认值**只允许有一个来源**。
# 这里曾经写 50.0，而 `pending_plan.py:1330` 写 12.0，两个常量同名却不同值，
# 而生产读的是本模块这一个（见下方 `budget_r`）。
# 50R 永远等不到触发（每笔 4U、账户 25R 就耗尽），是个假保险；
# 推导过程在 `pending_plan` 那段注释里，这里直接取它的结论。
from .trading.pending_plan import DEFAULT_SAMPLE_BUDGET_R  # noqa: E402

from .dbutil import synchronized
from typing import Any, Dict, Optional, Tuple

from .config import DEFAULT_SURPRISE_PTS
# ★★ 仓位三参数的缺省值**只从唯一真源来**（见 `trading/constants.py`）。
from .trading.constants import (DEFAULT_CAPITAL_U, DEFAULT_MAX_LEVERAGE,
                                DEFAULT_RISK_PCT)
from .trading.sizing import SizingConfig, derive

logger = logging.getLogger(__name__)

SCHEMA = """
CREATE TABLE IF NOT EXISTS app_settings (
    key        TEXT PRIMARY KEY,
    value      TEXT,
    updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
);
"""

K_CAPITAL = "sizing.capital"
K_RISK = "sizing.risk_pct"
K_LEVERAGE = "sizing.leverage"
#: ★★ 15m反包K **专属**的单笔风险预算（U 的百分比口径，与本金相乘）。
#:
#:   为什么不复用 `K_RISK`：`sizing.risk_pct` 是**所有挂单形态共用**的键
#:   （`engine._pending_size` 一处取值）。反包K 要 20%，而三引线/倒V/
#:   EMA 拒绝 仍在 8.0 上跑 —— 共用一个键就必然互相改。
#:
#:   实测把共用键从 8.0 抬到 20.0 的副作用（本金 100U、杠杭 55x）：
#:
#:       止损 0.30% → 0.0350 手 变成**拒单**
#:       止损 0.50% → 0.0300 手 变成 0.0570 手（**放大 1.90 倍**）
#:       止损 0.80% → 0.0300 手 变成 0.0370 手（放大 1.23 倍）
#:       止损 >=1.0% → 不变（兜底 0.03 已经在起作用）
#:
#:   那三条形态正在实盘跑，不能因为反包K 上线就静默改掉它们的敞口。
#:
#:   0 = **未设置**，此时反包K 沿用 `K_RISK`（与改动前行为逐字一致）。
K_RISK_ENGULF = "sizing.risk_pct_engulf"

#: ★★ 样本生成模式（2026-12-08 用户裁决「上带预算上限的版本」）。
#:
#: 五个键分开存，而不是塞进一个 JSON —— 这样配置页逐个可见、
#: 也能单独改（比如只调预算不关模式）。
K_SAMPLE_MODE = "sizing.sample_mode"          # 0/1
K_SAMPLE_BUDGET_R = "sizing.sample_budget_r"  # 硬预算（R）
#: ★ C2（2026-12-08 审计）：**已废弃，不再生效**。
#:
#:   这个键曾经出现在配置页上，看起来「样本模式的仓位倍数」可调，
#:   但实际折数写死在 `pending_plan.SAMPLE_POSITION_SCALE = 0.5`，
#:   整条链路只消费「模式开/关」这一个布尔（见 `engine._P_sample_scale`）。
#:   也就是说：改它**什么都不发生** —— 一个骗人的可调项，比没有更糟。
#:
#:   保留常量只为兼容已落库的旧设置行（读到也不报错）；不再出现在写入路径上。
#:   真要让折数可调，得把 `sample_position_scale()` 改成收折数参数，
#:   而那是行为变更，需要单独裁决 —— 不是这次审计能顺手做的事。
K_SAMPLE_SCALE = "sizing.sample_scale"        # 已废弃：改它不生效（见上）
K_SAMPLE_VOL_MULT = "sizing.sample_vol_mult"  # 模式下的量能门槛
K_SAMPLE_START_TS = "sizing.sample_start_ts"  # 预算起算时间（ms）

#: 样本模式硬预算的默认值来自 `trading.pending_plan`（唯一来源，见文件头注释）。
DEFAULT_SAMPLE_SCALE = 0.5
DEFAULT_SAMPLE_VOL_MULT = 1.0
#: ★ 惊喜K线阈值（点）。用户要求它在 Web 上可改：
#:   「500 会调整的，放在 web 配置里面」。
K_SURPRISE = "strategy.surprise_pts"

# ★★ 2026-12-14 用户裁决：缺省值**不再写字面量**，直接从唯一真源组装。
#
#   以前这里是 {50.0, 5.0, 22.0} 的**第二份字面量**，上面的注释自己都写着
#   「缺省值必须与 TradingCfg 保持一致」—— 那就等于承认它在靠人肉同步。
#   以前确实分叉过：config.paper_balance 改成 50.0 而那之后这里还是 100.0，
#   结果是「页面显示 50U、库空时按 100U 算仓位」，且不报错。
#
#   现在三个数只在 `ai_trader/trading/constants.py` 定义一次，
#   本文件只做「键 -> 常量」的映射：改值不可能只改到一半。
#   守门测试：`tests/test_sizing_single_source_1214.py`
#   （AST 扫描本文件的 DEFAULTS，任何数字字面量都会让它变红）。
DEFAULTS = {K_CAPITAL: DEFAULT_CAPITAL_U,
            K_RISK: DEFAULT_RISK_PCT,
            K_LEVERAGE: DEFAULT_MAX_LEVERAGE,
            K_RISK_ENGULF: 0.0,
            K_SURPRISE: DEFAULT_SURPRISE_PTS}


class SettingsStore:
    """app_settings 键值表的薄封装。只存三类仓位参数。"""

    def __init__(self, path: str):
        self.path = path
        if path != ":memory:":
            os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
        # 跨线程使用（waitress 工作线程），线程安全由 _lock 保证
        self._lock = threading.RLock()
        self._con = sqlite3.connect(path, check_same_thread=False)
        self._con.execute("PRAGMA journal_mode=WAL")
        self._con.executescript(SCHEMA)
        self._con.commit()

    @synchronized
    def close(self) -> None:
        self._con.close()

    def __enter__(self):
        return self

    def __exit__(self, *a):
        self.close()

    # ---------- 读写 ----------
    @synchronized
    def get(self, key: str, default=None):
        row = self._con.execute(
            "SELECT value FROM app_settings WHERE key = ?", (key,)).fetchone()
        if row is None or row[0] is None:
            return default
        try:
            return json.loads(row[0])
        except Exception:
            return default

    @synchronized
    def put(self, key: str, value) -> None:
        self._con.execute(
            "INSERT INTO app_settings (key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value, "
            "  updated_at=strftime('%Y-%m-%dT%H:%M:%fZ','now')",
            (key, json.dumps(value)))
        self._con.commit()

    @synchronized
    def is_empty(self) -> bool:
        """库里一条仓位参数都没有 = 首次启动。"""
        n = self._con.execute(
            "SELECT COUNT(*) FROM app_settings WHERE key IN (?,?,?)",
            (K_CAPITAL, K_RISK, K_LEVERAGE)).fetchone()[0]
        return n == 0

    @synchronized
    def seed_from(self, trading_cfg) -> bool:
        """首次启动时，把 env/yaml 里的值写进库，作为**初始值**。

        为什么必须有这一步（这不是可有可无的便利）：
        如果省略它，空库时 sizing() 会回落到常量缺省值（`trading/constants.py`
        里的 100U / 20% / 100x），于是 env 里写的 AI_PAPER_BALANCE=300 会被静默忽略，
        系统拿着 100U 去算仓位——**用户以为自己配的是 300**。
        这就是「数据库唯一权威」与「env 只是初始值」之间的那条缝。

        之后库是唯一权威：改 env 不再影响运行中的系统，
        改页面（写库）才影响。要让 env 重新生效，必须显式清空这张表。
        """
        if not self.is_empty():
            return False
        self.put(K_CAPITAL, float(getattr(trading_cfg, "paper_balance", DEFAULTS[K_CAPITAL])))
        self.put(K_RISK, float(getattr(trading_cfg, "risk_pct", DEFAULTS[K_RISK])))
        self.put(K_LEVERAGE, float(getattr(trading_cfg, "max_leverage", DEFAULTS[K_LEVERAGE])))
        self.put(K_SURPRISE, float(getattr(trading_cfg, "surprise_pts",
                                          DEFAULTS[K_SURPRISE])))
        logger.info("仓位参数首次播种（来源 env/yaml）: %s，惊喜K线 %s",
                    self.sizing(), self.strategy())
        return True

    @synchronized
    def sizing(self) -> Dict[str, float]:
        """当前有效的三类参数（缺省回落 DEFAULTS）。"""
        return {K_CAPITAL: float(self.get(K_CAPITAL, DEFAULTS[K_CAPITAL])),
                K_RISK: float(self.get(K_RISK, DEFAULTS[K_RISK])),
                K_LEVERAGE: float(self.get(K_LEVERAGE, DEFAULTS[K_LEVERAGE]))}

    # ---------- 样本生成模式（2026-12-08）----------
    #
    # ★ 为什么单独一组键而不是并进 sizing()：`sizing()` 的三元组被
    #   validate() / apply_to() / Web 预览共同依赖，往里加键会牵动校验规则。
    #   这与 `risk_pct_engulf` 的处理理由相同 —— 只做「读几个可选键」这件事。
    @synchronized
    def sample_mode(self) -> Dict[str, Any]:
        """样本生成模式的当前配置。**只读配置，不判预算**。

        Returns:
            ``{on, scale, vol_mult, budget_r, start_ts}``。
            `on` 为 False 时其余字段仍然是**配置值**（不是 1.0）——
            调用方按 `on` 决定用不用它们，不要在这里抹平。
        """
        def _num(key: str, default: float) -> float:
            try:
                return float(self.get(key, default))
            except (TypeError, ValueError):
                return float(default)

        raw_on = self.get(K_SAMPLE_MODE, 0)
        try:
            on = bool(int(raw_on or 0))
        except (TypeError, ValueError):
            on = bool(raw_on)
        return {"on": on,
                "scale": _num(K_SAMPLE_SCALE, DEFAULT_SAMPLE_SCALE),
                "vol_mult": _num(K_SAMPLE_VOL_MULT, DEFAULT_SAMPLE_VOL_MULT),
                "budget_r": _num(K_SAMPLE_BUDGET_R, DEFAULT_SAMPLE_BUDGET_R),
                "start_ts": int(_num(K_SAMPLE_START_TS, 0.0))}

    @synchronized
    def set_sample_mode(self, on: bool, now_ms: int = 0,
                        budget_r: Optional[float] = None,
                        scale: Optional[float] = None,
                        vol_mult: Optional[float] = None) -> None:
        """打开/关闭样本模式。打开时**记下起点时间**（预算从那之后算）。

        ★ 起点时间只在「由关变开」时写入：反复调用不会把预算窗口往后推，
          否则一个自动重试就能把已亏掉的 R 洗掉。
        """
        was_on = bool(self.sample_mode()["on"])
        self.put(K_SAMPLE_MODE, 1 if on else 0)
        if budget_r is not None:
            self.put(K_SAMPLE_BUDGET_R, float(budget_r))
        if scale is not None:
            self.put(K_SAMPLE_SCALE, float(scale))
        if vol_mult is not None:
            self.put(K_SAMPLE_VOL_MULT, float(vol_mult))
        if on and not was_on:
            self.put(K_SAMPLE_START_TS, int(now_ms or 0))
        if not on:
            self.put(K_SAMPLE_START_TS, 0)

    @synchronized
    def risk_pct_engulf(self) -> float:
        """15m反包K 的专属单笔风险%（0 = 未设置，沿用 `sizing.risk_pct`）。

        ★ 单独一个访问器而不是并进 `sizing()`：`sizing()` 的三元组被
          `validate()` / `apply_to()` / Web 预览共同依赖，往里加第四个键
          会牵动校验规则和页面。这里只做"读一个可选键"这一件事。
        """
        return float(self.get(K_RISK_ENGULF, DEFAULTS[K_RISK_ENGULF]))

    @synchronized
    def set_risk_pct_engulf(self, risk_pct: float) -> None:
        """设置反包K 专属风险%（0 = 取消独立设置，回落到共用键）。"""
        v = float(risk_pct)
        if v != v or v in (float("inf"), float("-inf")):
            raise ValueError("反包K 风险% 不能是 NaN / inf")
        if v < 0 or v > 100:
            raise ValueError("反包K 风险% 必须在 [0, 100]（0 = 沿用共用键）")
        self.put(K_RISK_ENGULF, v)

    @synchronized
    def strategy(self) -> Dict[str, float]:
        """策略层的运行时参数（目前只有惊喜K线阈值）。

        为什么不并进 `sizing()`：两者的**校验规则不一样**
        （仓位三个数交给 `SizingConfig.__post_init__`，阈值是另一套范围）。
        混在一起会让 `set_sizing()` 误以为它也要管阈值。
        """
        return {K_SURPRISE: float(self.get(K_SURPRISE, DEFAULTS[K_SURPRISE]))}

    # ---------- 校验 ----------
    @synchronized
    def validate(self, capital: float, risk_pct: float,
                 leverage: float) -> Tuple[bool, str, Optional[SizingConfig]]:
        """把「本金 / 风险% / 杠杆」变成一个合法的 SizingConfig，或明确拒绝原因。"""
        try:
            cfg = SizingConfig(capital=float(capital), risk_pct=float(risk_pct),
                               leverage=float(leverage))
        except (ValueError, TypeError) as e:
            return False, str(e), None
        return True, "", cfg

    #: 惊喜K线阈值的合法范围。
    #:
    #: 下界 **不能是 0**：0 意味着“每一根 5m 都算惊喜”，
    #:   于是止盈优先级会把正常目标也提前砍掉 —— 等于把策略
    #:   改成一个没验证过的启发式，而且页面上看不出来。
    #: 上界 10000 点：价 8 万时约 12.8%，已超出单根 5m 的物理上限。
    #:   再高就等于“永远不触发”，那是取消规则，不是配置它。
    SURPRISE_MIN = 1.0
    SURPRISE_MAX = 10000.0

    def validate_surprise(self, pts) -> Tuple[bool, str]:
        """惊喜K线阈值的校验。拒绝时返回为什么，不静默夹取。

        ★ 只做“不是数就拒绝”，不做静默夹取：夹取会让用户以为自己设的是 A、
        实际生效的是 B —— 这个项目已经吃亏过多次。
        """
        try:
            v = float(pts)
        except (TypeError, ValueError):
            return False, "惊喜K线阈值必须是数字（单位：点）"
        if v != v or v in (float("inf"), float("-inf")):
            return False, "惊喜K线阈值不能是 NaN / inf"
        if v < self.SURPRISE_MIN:
            return False, ("惊喜K线阈值 %.1f 点太小：零或负数会让**每一根 5m**都算惊喜，"
                           "等于把止盈提前砍掉" % v)
        if v > self.SURPRISE_MAX:
            return False, ("惊喜K线阈值 %.0f 点超出物理上限（10000 点 ≈ 12.8%% @ 8万），"
                           "那不是配置它、是取消它" % v)
        return True, ""

    @synchronized
    def set_surprise(self, pts) -> Tuple[bool, str]:
        ok, why = self.validate_surprise(pts)
        if not ok:
            return False, why
        self.put(K_SURPRISE, float(pts))
        return True, ""

    # ---------- 套用 ----------
    @synchronized
    def set_sizing(self, capital: float, risk_pct: float, leverage: float
                   ) -> Tuple[bool, str]:
        ok, why, _cfg = self.validate(capital, risk_pct, leverage)
        if not ok:
            return False, why
        self.put(K_CAPITAL, float(capital))
        self.put(K_RISK, float(risk_pct))
        self.put(K_LEVERAGE, float(leverage))
        return True, ""

    @synchronized
    def apply_to(self, trading_cfg) -> Dict[str, float]:
        """把库里的参数写进活着的 TradingCfg（就地改字段，引擎下一次决策即生效）。"""
        s = self.sizing()
        trading_cfg.paper_balance = s[K_CAPITAL]
        trading_cfg.risk_pct = s[K_RISK]
        trading_cfg.max_leverage = s[K_LEVERAGE]
        # ★ 惊喜K线阈值也就地写进去：状态机每次决策现读 `tcfg.surprise_pts`，
        #   所以页面上改完下一根 5m 就生效，不需要重启。
        s[K_SURPRISE] = self.strategy()[K_SURPRISE]
        trading_cfg.surprise_pts = s[K_SURPRISE]
        # ★ 反包K 专属风险%（0 = 未设置 → 引擎回落到 `sizing.risk_pct`）。
        #   同样就地写，改完下一根 5m 生效。
        s[K_RISK_ENGULF] = self.risk_pct_engulf()
        trading_cfg.risk_pct_engulf = s[K_RISK_ENGULF]
        return s

    # ---------- 四行派生（给 Web 展示）----------
    @synchronized
    def preview(self, capital: float, risk_pct: float, leverage: float) -> dict:
        """给定参数返回四行派生；参数非法时返回错误而不是瞎算。"""
        ok, why, cfg = self.validate(capital, risk_pct, leverage)
        if not ok:
            return {"ok": False, "error": why}
        d = derive(cfg)
        return {"ok": True, "rows": d.as_rows(),
                "risk_per_trade": d.risk_per_trade,
                "liq_distance_pct": d.liq_distance_pct,
                "max_stop_distance_pct": d.max_stop_distance_pct,
                "margin_cap_amount": d.margin_cap_amount,
                "lives": d.lives,
                "notional_at_max_stop": d.notional_at_max_stop}

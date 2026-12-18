"""决策引擎：每根 3s 桶收盘跑一次，把「看行情 -> 判断 -> 开/管/平」全过程留痕。

三条铁律：
1. 决策只用已收盘 bar（feature_time 显式写入，且断言 <= 决策时间），杜绝前视。
2. 每根 bar 都留一行决策记录，包括"什么都没做"及其原因。
3. 仓位只由风险预算决定；杠杆、强平距离是校验项，不是目标。
"""
from __future__ import annotations

import asyncio
import bisect
import hashlib
import inspect
import logging
import os
import time
from typing import Any, Dict, Optional, Tuple

from ..trade_db import (TradeDB, ADOPT_REASON, reconcile_orders,
                        order_cid, split_own_orders)
from . import features as feat_mod
from . import expectation
from . import signals as sig_mod
from .cancel_warrant import judge as judge_cancel_warrant
from .events import (GATE_MARGIN, GATE_SINGLE_POSITION, GATE_SIZING,
                     GATE_UNATTENDED, EntryIntent,
                     GateResult)
from ..account.policy import LOOP_SILENT_MS as POLICY_LOOP_SILENT_MS
from .order_router import OrderRouter
from .risk import RiskState, build_plan, check_risk_state, roll_day

logger = logging.getLogger(__name__)


def _accepts_cur15(fn) -> bool:
    """计划源是否接受 `cur15` 关键字。只看签名，不靠 try/except TypeError
    —— 后者会把计划源内部的真实 TypeError 也一起吞掉，变成静默降级。"""
    if fn is None:
        return False
    try:
        import inspect
        return "cur15" in inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return False

# ADOPT_REASON 的【定义】在 trade_db.py —— 它同时被 stats() 用来把这类仓
# 排除出策略战绩，两个消费方必须共用同一个字面量。
#
# 它标记的是「这笔仓不是策略开的」：
#   reconcile_live() 每次发现「交易所上有仓、数据库里没有」，就把它【接管】
#   进 self.pos。来历可能是：
#     1) 用户在手机 App 上手工开的
#     2) 下单超时但其实成交了、回报丢了
#     3) 上次进程崩在 log_trade 之前
#
# 第 1 类没有策略的出场依据——用户为什么在那个价位开仓、打算拿到哪里、
# 能容忍多少回撤，系统一概不知道。拿唐奇安的「跌破 75 根新低」去平掉一笔
# 手工仓，是把两套完全不同的决策混成一套。
#
# 生产事故（11-12）：用户 21:09 手工买入 0.075 BTC，21:12 被接管，
# 22:00 引擎按通道出场平掉（本金 292U 的账户，那一笔真实净额 -3.48U）。
# 用户的原话是「我们还没有策略呢，是什么在干预我的单子」。
#
# 所以：接管来的仓【不判策略出场】，但【保留熔断止损】。
# 判定入口是 _is_adopted()，判据只能读 open_reason（内存布尔活不过重启）。

#: 我们自己的单 `clientOrderId` 的固定前缀（见 live.py 的 _open/_close）。
#: 判定「这笔仓是不是我们开的」只用这一个字符串，不要在别处另写一份。
AI_CLIENT_PREFIX = "AI-"

#: 挂单（pending）策略 `clientOrderId` 的前缀。
#: 与 `AI_CLIENT_PREFIX` 分开：看板和成交归因要能一眼区分「趋势/剥头皮的单」
#: 和「挂单策略的单」，而且挂单还多一条撤单路径，前缀必须可识别。
PENDING_CLIENT_PREFIX = "AI-pend-"

#: 「还没初始化过」的哨兵。用它而不是 `None`：
#: 飞书通知器在没配 webhook 时**本身就是 None**，用 None 当哨兵会把
#: 「没配 webhook」和「还没试过建通知器」混成一件事 —— 于是每 5 分钟重试一次。
_UNSET_INV = object()

#: 不变量自检的节流间隔。放模块级而不是类上：它是「多久查一次」这个
#: 全局策略，不属于任何一个实例；挂在类上还会让测试替身读不到它，
#: 从而把一个配置问题伪装成 AttributeError。
INVARIANT_EVERY_MS = 300_000

#: ★ 2026-11-30（INV-2 口径单一载体）：引擎传给守卫的**部署裁决值**
#: 全部来自 `policy.py`。以前它们是写在这里的字面量（0 / 0 / 2.5），
#: 与 `GuardConfig` 默认值、`sizing.DEFAULT_SAFETY_MULTIPLE` 各成一份 ——
#: 改任一份都会被另一份静默覆盖：配置改了、行为没变、不报错。
#: 用别名而不是直接 `from .policy import MAX_ADDS as ...`：
#: 让「这里用的是什么」在引擎里可搜可读（搜 POLICY_ 就能看全）。
from .policy import (  # noqa: E402  （放在常量区，与上面的说明成组）
    MAX_ADDS as POLICY_MAX_ADDS,
    MAX_PARTIALS as POLICY_MAX_PARTIALS,
    SAFETY_MULTIPLE as POLICY_SAFETY_MULTIPLE,
    # ★ 2026-12-01：挂单期「入场价已被穿过」的处置用它做唯一判据。
    #   为什么必须引用而不是在这里写 0.002：这个数的语义是「止损再窄
    #   就付不起手续费、保证金也不可行」，是全项目唯一的可行性下限。
    #   在这里写一份字面量，就等于让「能不能安全开仓」有了两个答案。
    ENGULF_MARGIN_FLOOR_PCT as POLICY_ENGULF_MARGIN_FLOOR_PCT,
    # ★ 2026-12-04：挂单路径的杠杆上限只夹**交易所物理上限**，不再用
    #   `sizing.leverage`（那个数会让「止损 = 上限允许值」变成恒等式）。
    EXCHANGE_MAX_LEVERAGE as _EXCHANGE_MAX_LEVERAGE,
)

#: `policy` 模块本身（用于启动时打一行当前口径）。
#: 用模块名而不是逐个 import：`describe()` 是整体描述，
#: 将来加口径不必回来改 import 列表（少一处要记得改的地方）。
from . import policy as _POLICY  # noqa: E402


#: 重定价允许的最低盈亏比（RR = 止盈距离 ÷ 风险距离）。低于它就不许重定价。
#:
#: ★★ 2026-12-03 事故（REPRICE-1）：重定价把「整条价格带」平移 ——
#:    挂单价挪到现价、止盈跟着平移、**止损不动**（它是结构位）。
#:    原注释的论证是「止损距离变小 → 名义略增，但单笔风险恒等于配置值」。
#:
#:    这句话**只对限价单成立**。限价单是「等价格回踩到入场价」，
#:    穿过去之后价格离止损更近了 → 风险距离变小 → 安全。
#:    但反包用的是 **STOP 单**（突破进场）：穿过去意味着价格已经
#:    走远了，止损还在原地 → 风险距离**变大**。
#:
#:    实测那一笔（区间突破失败·反包延续|down|1796273100000|58661.7000）：
#:        入场 58661.70 → 重定价后 56379.00（跌了 2282.70）
#:        止损 58955.01 不动
#:        风险距离 293.31（0.500%）→ 2576.01（4.569%）  ← 8.8 倍
#:        盈亏比   2.000 → 0.228                        ← 崩到 1/9
#:    而代码只校验了「止损不能太窄」（`_stop_pct >= _floor`），
#:    **没有任何「盈亏比不能太差」的判据** —— 两个方向不对称。
#:
#: 为什么下限取 1.5 而不是 1.0：本系统观测胜率约 22%，
#: 盈亏平衡需要的 RR = (1−0.22)/0.22 ≈ 3.5。取 3.5 会把所有重定价
#: 一律拒掉（限价单那种"风险变小"的合法重定价也会被误杀），
#: 所以取下限 1.5 —— 它的作用不是"定义一个好交易"，而是
#: **拦住"明显比原计划差一个量级"的重定价**（0.228 那种）。
#: 真要做盈亏平衡级的门槛，应该改的是入场质量，不是重定价（见
#: docs/FINDING-止盈4R是装饰品.md）。
REPRICE_MIN_RR: float = 1.5


def pending_note_text(placed, failed_place: bool,
                       reasons=(), place_err: str = "") -> str:
    """★★ T223（2026-12-12）：`pending_theses.note` 该写什么。纯函数，不碰状态。

    事故事实：76 条作废里 19 条（25%）的 note 只剩 `cancel` 或空串 —— 因为
    引擎每轮都用 `",".join(placed)` 覆盖整列，而那记的是「本轮做了什么
    动作」，不是「这条计划为什么结束」。于是「这批作废对不对」这类
    必须靠原因回答的问题，事后**无法回答**。

    原因其实一直就在手上：状态机的 `Action.reason`（`thesis_expired` /
    `ema_cross` / ...），以及挂单失败时路由层算出的 `blocked`。这里只是
    把「做了什么」换成「为什么」。

    优先级（高 → 低）：
      ① 挂单失败  → ``place_failed: <路由层原因>``（不是光写三个字）
      ② 有原因    → ``kind:reason`` 用 `; ` 连接
      ③ 都没有    → 退回旧口径 `",".join(placed)`

    ★ 400 字上限与 `note` 列的历史写入上限一致（见 store 的 `[:400]`）。
    """
    if failed_place:
        return ("place_failed: %s"
                % (place_err or "路由层未给原因（查 risk_events）"))[:400]
    if reasons:
        return ("; ".join(str(r) for r in reasons))[:400]
    return (",".join(str(x) for x in placed) or "")[:400]


def reprice_verdict(entry: float, stop: float, target: float,
                    new_price: float, *,
                    floor_pct: float,
                    max_stop_pct: float = 0.0,
                    min_rr: float = REPRICE_MIN_RR) -> Dict[str, Any]:
    """「入场价已被穿过」时，该作废还是该重定价？**纯函数，不碰状态**。

    重定价的口径（与 `_step_pending` 里那段一致）：
        挂单价 → 现价；止盈按同一偏移平移（保住止盈**距离**）；止损不动。

    返回 ``{"ok": bool, "why": str, "stop_pct": float,
             "rr_before": float, "rr_after": float,
             "new_entry": float, "new_target": float}``

    判据（全部是**必须成立**的不变量，任一不成立就作废）：

      ① 风险距离 ≥ `floor_pct` —— 止损太窄，扣掉手续费不剩东西。
         这条原来就有。
      ② 风险距离 ≤ `max_stop_pct` —— 止损太宽，爆仓会先于止损触发。
         ★ 这是原来**缺的那一条**。它和仓位闸用的是同一个上限，
           所以重定价不会造出一张"过不了自己仓位闸"的单。
      ③ 重定价后的 RR ≥ `min_rr`。
         ★ 这条也是原来缺的。

    ★ 为什么用「不变量」而不是「按 order_type 分支」：
      直觉上可以写「LIMIT 穿过后风险变小所以安全，STOP 不安全所以作废」。
      但那是**第二份几何推理**，一旦将来加了新的挂单类型就会漏。
      不变量（风险不能超上限、RR 不能崩）对任何类型都成立，
      而且与仓位闸、与定价函数用的是同一组数 —— 不会各说各话。
    """
    out = {"ok": False, "why": "", "stop_pct": 0.0,
           "rr_before": 0.0, "rr_after": 0.0,
           "new_entry": float(new_price), "new_target": float(target)}
    try:
        entry = float(entry)
        stop = float(stop)
        target = float(target)
        new_price = float(new_price)
    except (TypeError, ValueError):
        out["why"] = "价格非法"
        return out
    if entry <= 0 or stop <= 0 or new_price <= 0:
        out["why"] = "价格缺失（entry=%.2f stop=%.2f new=%.2f）" % (
            entry, stop, new_price)
        return out
    if stop == entry:
        out["why"] = "入场价等于止损价，风险距离为 0"
        return out

    _risk_before = abs(entry - stop)
    _tgt_dist = abs(target - entry) if target > 0 else 0.0
    out["rr_before"] = (_tgt_dist / _risk_before) if _risk_before > 0 else 0.0

    # 重定价后的几何
    _risk_after = abs(new_price - stop)
    out["stop_pct"] = (_risk_after / new_price) if new_price > 0 else 0.0
    out["rr_after"] = (_tgt_dist / _risk_after) if _risk_after > 0 else 0.0
    out["new_target"] = target + (new_price - entry) if target > 0 else 0.0

    # ① 止损不能太窄
    if out["stop_pct"] < float(floor_pct):
        out["why"] = ("风险距离 %.4f%% < 下限 %.4f%%（止损太窄，"
                      "扣掉手续费不剩东西）"
                      % (out["stop_pct"] * 100.0, float(floor_pct) * 100.0))
        return out
    # ② 止损不能太宽（爆仓会先于止损）
    #
    # ★ 单位陷阱（REPRICE-1 我自己踩到的）：`stop_pct` 是**小数**
    #   （0.0249 = 2.49%），而 `max_stop_pct` 是**百分数数值**
    #   （1.6182 表示 1.6182%）。直接比大小等于拿 0.0249 去比 1.6182,
    #   于是**永远通过**——判据看起来在跑，实际一笔都拦不住。
    #   这两个数在项目里单位本来就是混的（`PendingParams.max_stop_pct`
    #   名字叫 pct 却存百分数），所以在这一处显式换算，不指望调用方记住。
    if float(max_stop_pct) > 0 and \
            out["stop_pct"] * 100.0 > float(max_stop_pct):
        out["why"] = ("风险距离 %.4f%% > 上限 %.4f%%（爆仓会先于止损触发；"
                      "重定价把止损留在了原地而价格已经走远）"
                      % (out["stop_pct"] * 100.0, float(max_stop_pct)))
        return out
    # ③ 盈亏比不能崩
    #
    # ★★ 判据是**两个条件同时成立**才拒绝：
    #      落到绝对下限以下  **且**  比原计划还差
    #
    #    为什么不是「只要低于下限就拒」（我第一版就是这么写的，被测试打回）：
    #    有些计划的 RR **本来**就在下限以下（那是定价函数该管的事）。
    #    重定价如果把它改好了（哪怕还没到下限），拒掉等于拿别人的病
    #    来判这条计划的死刑 —— 而且会连带丢掉 2026-12-01 那次
    #    「5 条计划 4 条被扔掉」本来已经修好的行为。
    #
    #    实测反例（tests/test_pending_ownership.py 的夹具）：
    #      入场 59727.56 / 止损 59508.10 / 止盈 59891.42
    #      → 原 RR = 0.747（**本来就低于 1.5**）
    #      → 重定价到 59713.80 后 RR = 0.797（**变好了**）
    #      这种情况必须放行。
    #
    #    而事故那笔：RR 2.0 → 0.228，两个条件都成立 → 拒绝。
    if out["rr_after"] < float(min_rr) and out["rr_after"] < out["rr_before"]:
        out["why"] = ("重定价后盈亏比 %.3f（原 %.3f）< 下限 %.2f，且比原计划更差"
                      "（止盈距离保住了，但风险距离涨到 %.2f 倍，"
                      "等于用更大的风险博更小的赔率）"
                      % (out["rr_after"], out["rr_before"], float(min_rr),
                         (out["rr_before"] / out["rr_after"])
                         if out["rr_after"] > 0 else 0.0))
        return out
    out["ok"] = True
    return out



def _sanitize_nonfinite(obj, _depth: int = 0):
    """把 dict/list 里的 `inf` / `-inf` / `NaN` 换成 None（只读，返回新结构）。

    ★ 为什么需要它（2026-11-30 下游核查）：

      `trade_db.log_decision()` 用 `json.dumps` 落库。Python 的 json 默认
      把 `float("inf")` 写成 `Infinity`、`float("nan")` 写成 `NaN` ——
      两者都**不是合法 JSON**。Python 自己读得回来（`json.loads` 接受它们），
      所以这个缺陷在服务端测试里**看不见**；但 JS 的 `JSON.parse` 会直接抛，
      前端看板读到那一行就白屏。

      触发路径是真实存在的：无止损的接管仓用轨迹止盈离场时，
      `structural_buffer()` 返回 `inf`（没有分母）。

    ★ 为什么在入库口做，而不是在每个赋值点做：
      几何量可能从任何一处溢出，逐个调用点加 sanitize 就是又一次
      「每处都记得改」——那正是本项目反复出现的缺陷形状。
      入库口是唯一收口处。

    Args:
        obj: 任意可 JSON 化的结构。函数不改原对象（避免调用方看到被改的数据）。
    """
    if _depth > 12:                       # 防自引用：宁可不洗，也不炸
        return obj
    if isinstance(obj, float):
        if obj != obj or obj in (float("inf"), float("-inf")):
            return None
        return obj
    if isinstance(obj, dict):
        return {k: _sanitize_nonfinite(v, _depth + 1) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_sanitize_nonfinite(v, _depth + 1) for v in obj]
    return obj

#: 挂单策略**自己开的**仓的 `open_reason`。
#:
#: 它与 `trade_db.ADOPT_REASON`（`实盘对账接管`，用户手工仓）互斥，
#: 是回答「这笔仓归谁管」的唯一判据：
#:   · 写：`_pending_book_fill` 成交落账时写这个值；
#:   · 读：`_pending_close` 只肯平这个值的仓。
#: 故意做成常量而不是两处字面量 —— 2026-11-24 的误平就是因为
#: 「该不该平」没有任何归属判据，只有「引擎手里有没有仓」。
PENDING_FILL_REASON = "挂单成交"

#: 交易所里被认作「已成交」的状态（含部分成交）。
#: 与 `PendingOrder.status` 的原生值对齐，不做归一化 —— 归一化会把
#: 「部分成交」压成「成交」，`_pending_book_fill` 就会按全额落账。
_FILLED_STATES = ("FILLED", "PARTIALLY_FILLED")

#: 采集口径的中英对照（CAL-1，2026-12-04）。
#:
#: `_pending_harvest` 内部的计数器用英文键（代码里读得懂），
#: 但写进 `stats` / `scan_stats` / `/api/trade/scan_stats` 时必须是中文 ——
#: 与 `stats` 里既有的 `未启用` / `空` / `无时钟` 同一种语言。
#: 对不上的后果是界面显示 `checked`、`clock_mismatch` 这种半截英文，
#: 而这类键正是「本轮 vs 全历史」唯一的分辨依据，看不懂就等于没分开。
#:
#: ★★ `clock_mismatch` 故意叫**「历史计划」而不是「时钟不匹配」**。
#:   上线第一轮实测 `检视 1457 / 时钟不匹配 1457` —— 读起来像
#:   「1457 个信号全被时钟扔掉了」，而真相是这 1457 条**本来就是
#:   全历史扫描出来的老计划**，它们不该在本根落库，这是设计如此。
#:   把正常现象起成报警的名字，等于把「看不懂的视觉编码」又造一遍。
#:   真正的本轮候选数在 `cand`（`候选`）。
_ROUND_CN = {
    "checked": "检视",
    "clock_mismatch": "历史计划",
    "cand": "候选",
    "invalid": "自洽不过",
    "dup": "重复",
    "added": "落库",
    #: ★ 1+2（2026-12-08）：时钟偏移分桶。
    #:
    #:   只有一个总数时，「1156 条被丢」看不出差多少 —— 差 1 根（调度迟到）
    #:   和差 3000 根（三个月前的计划）在日志里完全同形，而这两件事的
    #:   处置方式相反。生产就是靠这组桶才发现「候选 0」不是因为没信号。
    "lag_noclock": "偏移:无时钟",
    "lag_future": "偏移:未来",
    "lag_2_5": "偏移:2~5根",
    "lag_gt5": "偏移:>5根",
    "lag_late_ok": "偏移:迟到但收下",
    #: ★★ 2026-12-17 S4（用户裁决「计划出生即预检侧向 + 同向多单限制 +
    #:   保证金预检」）：出生预检不过、不落库的四类出口。
    "stale_side": "价格带外",
    "same_dir": "同向受限",
    "sizing_fail": "定仓不可行",
    "margin_short": "保证金不足",
}


def _bar_close(bars) -> float:
    """取一组 K 线最后一根的收盘价（取不到返回 0.0）。出生预检用来取参考价。"""
    if not bars:
        return 0.0
    try:
        b = bars[-1]
    except Exception:                          # noqa: BLE001
        return 0.0
    val = None
    if isinstance(b, dict):
        val = b.get("c", b.get("close"))
    else:
        val = getattr(b, "c", None)
        if val is None:
            val = getattr(b, "close", None)
    try:
        return float(val or 0.0)
    except (TypeError, ValueError):
        return 0.0


def _detect_bars() -> int:
    """探测器扫描范围（根 15m）—— 只用于日志标签。

    ★ 懒 import：顶层 import `plan_source` 会卷进
      `pending_plan → thesis` 的初始化顺序（同 `_engulf_kind` 的理由）。
    ★ **不许写死 600**：标签一旦和真实扫描范围脱钩，这条日志就成了
      观测面的假信息 —— 它本来是用来判「到底有没有信号」的。
    """
    try:
        from .plan_source import DETECT_LOOKBACK_15M
        return int(DETECT_LOOKBACK_15M)
    except Exception:  # noqa: BLE001  观测绝不许影响交易
        return 600


def _engulf_kind() -> str:
    """反包K 的形态名。★ 唯一来源是 `engulf.KIND_ENGULF`，不写字面量。

    ★ 懒 import，理由与 `_risk_scale_for` 完全相同：顶层 import `engulf`
      会卷进 `pending_plan` → `thesis` 的初始化顺序，制造循环依赖。

    ★ 为什么要这个薄包装：形态名决定**三件事**，都必须跟它走 ——
        · 手数兜底口径（`_min_qty_for`：单笔 0.020 而不是三档各 0.010）
        · 单仓门是否生效（`_gate_pending_single_position`）
        · 装不下时压风险还是拒单（`resolve_leverage(allow_shrink=...)`）
      任一处写死中文字面量，改名就静默失效，而失效方向恰好是
      「少拦一道 / 手数差三倍」，不会报错。
    """
    from . import engulf as _E
    return _E.KIND_ENGULF


def _risk_scale_for(kind: Any) -> float:
    """按计划形态取**风险分摊系数**。唯一来源是 `engulf.risk_scale_for`。

    ★ 为什么要有这个薄包装而不是在 `_pending_place` 里直接 import：

      反包一次挂三档，三档若各吃满额风险，合计敞口是 `sizing.risk_pct`
      的 3 倍（生产 10.10% → 30.30%）。判据本身住在 `engulf` 里，
      这里只把「按 kind 取系数」这件事集中成一处，别让调用点各写一遍。

    ★ 懒 import：`engine` 在包内被多个模块 import，顶层 import `engulf`
      会把 `pending_plan` → `thesis` 的初始化顺序卷进来，制造循环依赖。
    """
    from . import engulf as _E
    return _E.risk_scale_for(kind)


def _P_sample_scale(kind: Any, sample_on: bool) -> float:
    """形态系数 × 样本模式折数。**唯一算法**，不在调用点各写一遍。

    ★ 抽出来是为了可断言：`position_mult_for(kind) * 0.5` 直接写在
      `_pending_place` 里，测试只能读源码字符串；抽成纯函数后可以
      直接喂数值验算「模式关时必须恰好等于形态系数」。

    ★ 第二参数是**布尔**而不是那个折数本身：若按「折数 != 1.0」反推模式
      是否打开，一旦有人把 `sizing.sample_scale` 配成 1.0（想「只放松量能
      闸、不缩仓」这种合理组合），模式就会被误判成关。
    """
    from . import pending_plan as _P
    return _P.sample_position_scale(bool(sample_on),
                                    _P.position_mult_for(kind))


def _sample_mode_state(engine: Any) -> Dict[str, Any]:
    """样本生成模式的**生效状态**（含预算闸）。每轮现算，不缓存。

    Returns:
        ``{on, scale, vol_by_tag, cum_r, n, budget_r, halted}``。
        `on` 是**最终生效值**：预算打穿后这里是 False，即使库里的开关
        还是 1 —— 并且会就地把它写回 0。

    ★★ 为什么「关」要写回库而不是只在内存里：预算打穿是**持久事实**。
      只放内存的话重启一次模式就复活，等于预算没有上限；用户要的是
      「带预算上限」，所以它必须活过重启。

    ★ 为什么 cum_r 与 on 必须在同一个函数里算：分开算会出现「计划源按
      已关的表建窗口、定仓按还开着的系数缩仓」这种半开半关，不报错。
    """
    from . import pending_plan as _P
    st = getattr(engine, "settings", None)
    off = {"on": False, "scale": 1.0,
           "vol_by_tag": _P.sample_vol_by_tag(False),
           "cum_r": 0.0, "n": 0, "budget_r": 0.0, "halted": False}
    if st is None:
        return off
    try:
        cfg = st.sample_mode()
    except Exception as e:            # 配置读坏了不许把下单路径打挂
        logger.warning("样本模式配置读取失败，按关闭处理：%s", str(e)[:120])
        return off
    if not cfg.get("on"):
        return off
    db = getattr(engine, "db", None)
    cum_r, n = 0.0, 0
    if db is not None and hasattr(db, "realized_r_since"):
        try:
            # ★ B6（2026-12-08 审计）：**必须只统计与当前交易模式一致的那本账**。
            #   预算闸决定「还能不能继续下真钱」，把纸上模拟的 R 混进来，
            #   等于让一个没花过钱的账本去抵真实亏损（或反过来虚报打穿）。
            #   `realized_pnl()` 早就有这个参数，这里是同族里漏掉的一处。
            _paper = str(getattr(getattr(engine, "cfg", None), "trading", None)
                         and engine.cfg.trading.mode or "paper").lower() != "live"
            try:
                cum_r, n = db.realized_r_since(int(cfg.get("start_ts") or 0),
                                               paper=_paper)
            except TypeError:
                # 老/替身 db 没有 paper 参数：退回旧调用，不因签名差异打挂下单路径。
                cum_r, n = db.realized_r_since(int(cfg.get("start_ts") or 0))
        except Exception as e:
            logger.warning("样本模式预算统计失败（按未超预算处理）：%s",
                           str(e)[:120])
    budget = float(cfg.get("budget_r") or 0.0)
    if _P.sample_budget_exhausted(cum_r, budget):
        try:
            st.set_sample_mode(False)
        except Exception as e:
            logger.error("样本模式预算打穿后写回失败：%s", str(e)[:120])
        logger.warning("【样本模式】硬预算打穿：累计净 %.2fR（%d 笔）≤ -%.2fR，"
                       "已自动关闭。要重新打开请同时重置预算。",
                       cum_r, n, abs(budget))
        try:
            db.log_risk("sample_mode_budget_halt",
                        "cum_r=%.3f n=%d budget=%.2f" % (cum_r, n, budget))
        except Exception:
            pass
        try:
            engine._push("【样本模式已自动关闭】",
                         "累计净 %.2fR（%d 笔）打穿硬预算 %.0fR。\n"
                         "量能门槛与仓位已退回常态；要再开请重置预算。"
                         % (cum_r, n, abs(budget)),
                         key="sample_mode_halt", min_gap_s=600)
        except Exception:
            pass
        out = dict(off)
        out.update({"cum_r": cum_r, "n": n, "budget_r": budget,
                    "halted": True})
        return out
    return {"on": True,
            "scale": float(cfg.get("scale") or _P.SAMPLE_POSITION_SCALE),
            "vol_by_tag": _P.sample_vol_by_tag(True),
            "cum_r": cum_r, "n": n, "budget_r": budget, "halted": False}


def _position_mult_for(kind: Any) -> float:
    """按计划形态取**仓位系数**（1.0 = 全额，0.5 = 半仓）。

    ★ 唯一来源是 `pending_plan.position_mult_for`（表也在那边）。

    ★★ 为什么不能复用 `_risk_scale_for` 那个数：
      `risk_scale` 同时编码「档数」（`tranches = 1 / risk_scale`），
      把半仓写成 0.5 会让手数兜底从单笔口径(0.020)静默切到
      多档口径(0.010) —— 又少一半，且不报错。两个概念必须分开。
    """
    from . import pending_plan as _P
    return _P.position_mult_for(kind)


def _min_qty_for(kind: Any, capital: float) -> float:
    """这笔计划的手数兜底（BTC）。唯一口径是 `sizing.min_order_qty()`。

    ★ 档数从**风险系数反推**（`tranches = 1 / risk_scale`），不新增一个来源：

      `engulf.RISK_SCALE` 的定义就是 `1 / len(TRANCHE_LEVELS)`，三档 → 1/3。
      所以「分几档」这件事已经完整地编码在 `risk_scale` 里了。
      再单独传一个 `tranches` 参数，就会出现「系数说 3 档、参数说 1 档」
      这种自相矛盾的组合，而它不会报错，只会让兜底取错档位
      （单笔 0.020 vs 三分档 0.010，差一倍）。

    ★ 本金取**配置里的**本金（`sizing.capital`），不是实时权益。
      兜底是「按本金比例跟随」的口径（用户原话），用权益会让同一笔单
      在浮盈浮亏之间手数抖动。权益不足由保证金闸负责拦。
    """
    rs = _risk_scale_for(kind)
    tranches = int(round(1.0 / rs)) if rs > 0 else 1
    from .sizing import min_order_qty
    return min_order_qty(float(capital or 0.0), max(1, tranches))


def _max_risk_share(capital: float, risk_scale: float = 1.0) -> float:
    """**这一档**分到的风险红线（U）。全额红线 × 风险系数。

    ★ 为什么必须乘系数：红线是「一次开仓信号最多亏多少」的口径，
      而反包一个信号挂三档。如果三档各按全额红线，
      单次信号的风险上限就变成 3 × 20 = 60U，把用户的红线放大三倍。

      三档时系数 1/3 → 每档 6.67U，合计 20U，与单笔口径一致。

    ★ 为什么抽成独立函数：它原来是 `_pending_size()` 里的一行内联除法
      `_max_risk_for(capital / _scale)`。内联写法在变异测试里没法定位 ——
      改坏了要跑整个引擎才发现，而这条路径需要真实 DB 参数才跑得起来。
      抽出来之后是一个纯函数，可以直接断言。
    """
    from .sizing import max_risk_usd
    return max_risk_usd(float(capital or 0.0)) * float(risk_scale or 1.0)


def _capital_or_zero(engine: Any) -> float:
    """安全读配置本金；读不到返回 0（= 不兜底、不设红线）。

    ★ 为什么不用 `engine._sizing_params()` 直接取：

      这是 `_pending_place()` —— **真正下单那条路**。它不该因为「读配置失败」
      而抛异常。抛了会变成 `pending_action_error`，动作不算已执行，
      下一次又重试，每轮刷一条 ERROR 却永远恢复不了。

      退化成 0 是**安全**的：兜底消失 → 手数回到纯风险定仓，
      而风险定仓自己会因为读不到参数而拒绝开仓（`_pending_size` 里
      有 `params is None` 那条分支）。也就是说「读不到配置」最终仍然是
      「不开仓」，只是从「抛异常」变成「干净地拒」。

    ★ 也不能写 `getattr(engine, "_sizing_params", None)` 然后假定返回值是
      dict —— 它返回 None 表示读不到，`.get()` 会再抛一次。
    """
    try:
        fn = getattr(engine, "_sizing_params", None)
        if not callable(fn):
            return 0.0
        p = fn() or {}
        return float(p.get("sizing.capital", 0.0) or 0.0)
    except Exception:
        return 0.0


def _effective_capital(engine: Any, params: Any = None) -> float:
    """风险预算本金（2026-12-17 用户裁决 S5）：`capital = min(配置本金, 实时权益)`。

    用户原话：「S5：风险预算跟随实时权益（capital = min(配置本金, 实时权益)）」。

    · 配置本金：`sizing.capital`（params 传入优先，否则 _capital_or_zero 读配置）
    · 实时权益：`engine._last_equity`（引擎每轮 `ex.equity()` 刷新）
    · 只缩不放大：权益 ≥ 配置本金时仍按配置本金 —— 配置本金是风险上限，
      权益涨了自动放大本金等于偷偷加杠杆（用户只要求「跟随权益缩」）。
    · 未知 ≠ 不行：权益从未取到（0.0）或本轮标记 stale（`_equity_stale`）→
      退回配置本金（过期权益不能当缩仓依据，也不能当加仓依据）。
    · 任何读取失败都退回配置本金，绝不让定仓路径抛异常（`_pending_size` 的
      except 会把异常变成「仓位参数不可用」= 拒单）。
    """
    try:
        cfg_cap = _capital_or_zero(engine)
    except Exception:                          # noqa: BLE001
        cfg_cap = 0.0
    if params is not None:
        try:
            v = float((params or {}).get("sizing.capital", 0) or 0)
            if v > 0:
                cfg_cap = v
        except (TypeError, ValueError, AttributeError):
            pass
    if not (cfg_cap > 0):
        return cfg_cap
    try:
        eq = float(getattr(engine, "_last_equity", 0.0) or 0.0)
    except (TypeError, ValueError):
        eq = 0.0
    if not (eq > 0) or bool(getattr(engine, "_equity_stale", False)):
        return cfg_cap
    return min(cfg_cap, eq)


#: 人工仓在交易所侧那张保护性止损单的 clientOrderId 前缀。
#:
#: ★ A1（2026-11-25 交易域审查）：这张单是**进程外的第二道保护**。
#:
#:   在这之前，一笔 22 倍杠杆的持仓，全部保护只有进程内每 3 秒一次的
#:   轮询：进程挂了 / 服务器重启 / 网络断 / 行情源卡住 —— 仓位在交易所
#:   侧就是裸的。1.6% 是止损位、4% 就直接爆仓。
#:   而 `place_order` 本来就支持 `stop_price` + `reduce_only` +
#:   `working_type`，且有单测覆盖，缺的只是"有人去挂"。
#:
#:   用 `<前缀><entry_ts>` 而不是随机 id，是为了让**重启后认得出同一张单**：
#:   引擎重启时内存里没有 order id，但 clientOrderId 是稳定的，
#:   查一次就能把已有的那张单接管过来，而不是再挂一张。
ADOPTED_STOP_CID_PREFIX = "AI-SL-"

#: 策略仓（我们自己开的仓）交易所侧地板单的 clientOrderId 前缀。
#: ★ 必须与接管仓的 `AI-SL-` **不同前缀**：两者的 entry_ts 完全可能相同
#:   （同一秒两边都有仓），撞 id 会让"查是谁平的"查到错的那张单，
#:   于是把真实平仓价记到另一笔交易上。
SYSTEM_STOP_CID_PREFIX = "AI-SLP-"


def _system_stop_cid(entry_ts) -> str:
    """策略仓地板单的 clientOrderId：`AI-SLP-<entry_ts>`。

    稳定（同一笔仓永远同一个 id）→ 重启后能认回同一张单，
    不会每重启一次就多挂一张；也是事后反查"谁平的、平在哪"的钥匙。
    """
    try:
        ts = int(float(entry_ts or 0))
    except (TypeError, ValueError):
        ts = 0
    return "%s%d" % (SYSTEM_STOP_CID_PREFIX, ts)


#: 策略仓在交易所侧那张**限价止盈单**的 clientOrderId 前缀（T153）。
#:
#: ★ 为什么要把市价止盈换成「躺在目标价上的限价单」（2026-12-05 定案）：
#:
#:   `docs/REPORT-跌破支撑策略.md` 第十/十一节，工具 `tools/bt_maker_exit_15m.py`：
#:
#:     15m n=470  净期望 +0.0509R → **+0.1014R**
#:     毛期望与胜率**一字不差**（+0.3257 / 44.3%）
#:     选参段 +0.1325 / 留出段 +0.0289  ← 本策略第一个两段同正的配置
#:
#:   变的只有那 44% 的 target 出场费率：taker 0.05% → maker 0.02%。
#:   触发点扫 0%~98% 六档结果完全一样 ⇒ **不需要触发单**：把单子挂在
#:   目标价上等它自己成交即可，触发单只是多一层"赌触发早于价格到达"。
#:
#: ★ 与地板单（`AI-SLP-`）**必须不同前缀**：两者都按 entry_ts 命名，
#:   同一秒开仓时若不分前缀会撞 id，事后反查"谁平的"就查到错的那张单，
#:   把真实平仓价记到另一笔交易上（`AI-SL-` / `AI-SLP-` 分家就是这个原因）。
#:
#: ★ 这张单**不是**「止盈的唯一路径」：本地 `_pending_close` 的市价平仓
#:   永远保留（见 `_maintain_system_target` 的 docstring）。
SYSTEM_TARGET_CID_PREFIX = "AI-TPT-"

#: ★★ T167（2026-12-07 用户裁决 C2）：**止盈类**出场动作。
#:
#:   只有这几个 reason 才走「判定价偏差守卫」：它们表达的都是「价格到了目标，
#:   该兑现利润」。反例（**不许**进这个集合）：
#:     · stop                 —— 打止损，要的是确定性
#:     · closed_below_entry   —— 收盘跌破，前提被否，认错走人
#:     · effective_break      —— 有效跌破
#:     · breakeven_ratchet    —— 保本棘轮，本质是移动止损
#:   把它们放进来 = 在亏损扩大时因为「价格不好」而拒绝离场，那不是守卫，
#:   那是第二个事故。
PENDING_PROFIT_TAKE_REASONS = ("target", "panic_bar")

#: 判定价偏差守卫的容差，单位是 **R**（= |入场 − 止损| 的价格距离）。
#:
#: ★ 为什么用 R 而不是固定点数/百分比：P3 分批止盈的口径就是 R
#:   （「到 2R 减 1/3」），「差多少算跑远了」天然该用同一把尺子。
#:   0.3R 以内的偏差视为正常滑点（K 线内摸到目标又回抽一点）。
PENDING_JUDGE_TOL_R = 0.3


#: ★★ T170（2026-12-07 15:35–15:42 实盘事故）：`-2022 ReduceOnly Order is rejected`
#:   的识别标记。
#:
#:   为什么值得单独一个判据：这个错误码的含义**只有一种** ——
#:   「这个仓位已经不存在（或正在被平），没有东西可以减」。
#:   它不是网络抖动、不是限频、不是参数错，**等一等再试永远不会成功**。
#:
#:   事故现场：id=106 多 0.058 @48183.78，地板单 AI-SLP-1796628624461
#:   在 47961.70 触发，价格直接跳到 47794 穿过，地板单成交在 47945.9，
#:   亏 -15.75U（这是**正常保护**）。但仓位已经被自己地板单平掉之后，
#:   引擎仍连续 7 分钟重试挂止盈单/立即平仓，刷了 142 条 ERROR，
#:   全是这个码。7 分钟里每 3 秒烧一次请求，而且行情若反转，
#:   这些重试还可能挂出一张本不该存在的单。
#:
#:   ★ 与 T163（数量钳位）、问题 C（判定价）同一类病：
#:     把交易所给出的**确定结论**，当成了「值得等一等再试」。
REDUCE_ONLY_REJECTED_MARKS = ("-2022", "ReduceOnly", "ReduceOnly Order")


def _is_reduce_only_rejected(err) -> bool:
    """这个下单错误是「没有仓位可减」吗？

    ★ 只认 -2022 / ReduceOnly 字样，不猜别的错误码：
      猜错的代价是把「其实还能成交」的单当成仓位已没了而放弃，
      那会让仓位失去出场通道 —— 比多刷几条日志严重得多。
    """
    s = str(err or "")
    return any(m in s for m in REDUCE_ONLY_REJECTED_MARKS)


def _system_target_cid(entry_ts) -> str:
    """策略仓限价止盈单的 clientOrderId：`AI-TPT-<entry_ts>`。

    稳定（同一笔仓永远同一个 id）→ 重启后能认回同一张单，
    不会每重启一次就在交易所多挂一张；加仓后目标价收紧时也是
    「撤同一张、再挂同一张」，不会在新旧 id 之间留孤儿单。
    """
    try:
        ts = int(float(entry_ts or 0))
    except (TypeError, ValueError):
        ts = 0
    return "%s%d" % (SYSTEM_TARGET_CID_PREFIX, ts)


#: 同一条计划最多尝试挂单几次，超过就判定为僵尸、不再重试。
#:
#: ★★ 2026-12-03（ZOMBIE）：生产实测一条计划的重试记录 ——
#:   `下跌三引线假突破限价单|up|1796293500000|53478.1000` 的
#:   `pending_thesis_actions` 里连着 5 条 `place_order`（每 15 分钟一条），
#:   全部失败，而 `horizon_bars = 0`、`horizon_min = 0` 意味着**永不过期**。
#:
#:   危害不是"日志难看"：只要用户手工单占着保证金，它每一轮都会
#:   **先撤用户的单腾保证金、再撞墙**（20:00:20 与 20:15:05 两次）。
#:
#:   ★★ 2026-12-17 用户裁决 S4：「重试上限 12→2~3，超限即 INVALIDATED」。
#:   12 次 ≈ 3 小时空转（3 天里 1 条计划空转 3 小时）。出生侧预检
#:   （_birth_precheck）已经把侧向/同向/定仓不可行/保证金不足的计划
#:   拦在落库之前；能走到重试的只剩「本来能挂、放置端偶发失败或撤旧单
#:   重挂」→ 3 次（≈ 45 分钟）够正常重挂，也能让真僵尸在一根小时线内收口。
MAX_PLACE_ATTEMPTS = 3

#: 「持续失效」判定阈值：失效判据成立、且**已经失败挂单**这么多次 →
#: 落 INVALIDATED。
#:
#: 为什么需要它（2026-12-10 部署后当场发现）：僵尸判据落了终态，但失效判据
#: 排在它前面 —— 生产上那条最该收口的行（10 小时旧信号、失败 28 次）每 15
#: 分钟在失效这里被软拒绝一次，永远停在 EXPECTED，压根走不到僵尸判据。
#:
#: 为什么是 2 而不是 1（2026-12-17 S4）：失效比的是**当下标记价**，一根插针
#: 或一次旧价就能让它成立一次；2 次是「持续性」的最低证据（每次失败才 +1，
#: 失败会把状态退回 EXPECTED 重来）。出生侧预检已把「出生即侧向」挡在落库前，
#: 这里只收「落库后行情跨过挂单价」的残余。且必须**严格小于** MAX_PLACE_ATTEMPTS
#: （3），否则失效收口永远走在僵尸收口之后，行会先被僵尸判据拿走。
STALE_KILL_AFTER_FAILURES = 2


def pending_client_id(thesis_id) -> str:
    """挂单/撤单**共用**的 clientOrderId。两处必须调同一个函数。

    ★ 为什么不能再用 thesis_id 截断（2026-11-24 生产事故，已实测）：

      币安要求 `clientOrderId` **< 36 字符**（是「小于」，不是「小于等于」）。
      thesis_id 的形状是 ``形态|方向|ts|价``，例如

          下跌三引线假突破限价单|up|1795481700000|61178.1000

      47 个字符 / 69 字节，且含中文。原来的写法
      ``("AI-pend-%s" % tid)[:36]`` 截出来**正好 36 字符 = 58 字节**，
      两边都不满足，于是**每一张挂单都被交易所拒**：

          HTTP 400 {"code":-4015,
                    "msg":"Client order id length should be less than 36 chars"}

      实测后果：orders 表里 `AI-pend-` 开头的记录**一条都没有** ——
      挂单策略上线至今**从来没成功挂出过任何一张单**。而由于失败不阻断
      状态推进（见 `_pending_place`），状态机照样把 thesis 记成 ARMED，
      然后在历史 K 线上推出「成交 + 出场」，最后拿市价单砸在真实持仓上。

    ★ 为什么用定长哈希而不是「截更短」：

      · 全 ASCII、长度固定（8 + 16 = 24 字符），不随形态名长度/中文/价格位数变化；
      · 对同一个 thesis_id 稳定 —— 幂等重放和撤单都靠这一点（撤单必须
        能算出与挂单**逐字相同**的 id）；
      · 日志里仍带完整 thesis_id，认人不受影响。

    ★ 不做「保留可读前缀」的折中：中文形态名一进来长度就不可控，
      而这类「看起来能读、实际会超长」的写法才是这次踩坑的原因。
    """
    key = hashlib.sha1(str(thesis_id).encode("utf-8")).hexdigest()[:16]
    cid = "%s%s" % (PENDING_CLIENT_PREFIX, key)
    # 把交易所的硬约束变成代码里的断言：以后谁改这个函数，长度错了当场红。
    if len(cid) > 35 or not cid.isascii():
        raise ValueError("clientOrderId 不合法（%r，%d 字符）"
                         % (cid, len(cid)))
    return cid


#: 抬价判「已经对齐」的容差（点）。
#:
#: ★ 为什么可以用 1e-9 这么小的数：两边都已经落在**交易所的 tick 网格**上
#:   （一侧过 `ex.round_price()`、一侧是交易所原样返回的价），
#:   所以任何**非零**差值都至少是一个 tick —— 「相差超过一个 tick」
#:   就等于「不相等」。取 1e-12 会被 double 的有效位吞掉（6e4 量级时
#:   相邻可表示值差 ~1e-11），于是每根 K 都判「不一样」、每 5 分钟撤挂一次。
_CHASE_PRICE_TOL = 1e-9


def _reprice_enabled(thesis_obj) -> bool:
    """这条 thesis 的挂单价该不该「每根收盘重算」。**唯一判定处**。

    两个来源，各有各的时钟：

      · **三引线抬价**（T189）：`chase_step_pts > 0` 且 `chase_base_price > 0`
        —— 每过 N 根 5m 朝成交方向让固定点数，有上限。
      · **15m回调通道多**（T266）：kind 对就重算 —— 每根 15m 收盘按新通道
        （ema144/ema169 的 60% 分位）给下一根定价；重算价失效时状态机自己
        发 cancel（`chan_buy_point_gone`），不走这里。

    ★ 为什么用 kind 而不是参数：这条策略的重算没有开关参数（它是策略定义的
      一部分），用一个「恒为真」的参数当开关只会让人以为能关掉。

    ★ 为什么是**模块级函数**而不是 DecisionEngine 的 staticmethod：
      `tests/test_three_wick_chase_engine_2026_12_08.py` 用
      `SimpleNamespace` 当 `self`、直接调 `DecisionEngine._pending_chase_reprice`
      —— 木桩上没有实例方法。写成 staticmethod 会让 11 个既有测试 AttributeError
      （实测）。纯判据本来就不该挂在类上：它不读 self 的任何东西。
    """
    from . import thesis as _T

    if (float(getattr(thesis_obj, "chase_step_pts", 0.0) or 0.0) > 0
            and float(getattr(thesis_obj, "chase_base_price", 0.0) or 0.0) > 0):
        return True
    return bool(_T.is_chan_pb(thesis_obj))


def _order_still_working(order) -> bool:
    """这张单**还挂着、还能成交**吗（NEW / PARTIALLY_FILLED）。

    ★ 为什么状态优先、`working` 属性兜底：
      真执行器返回 `exchange.base.PendingOrder`（有 `working` 属性）；
      纸面/测试替身可能只有一个 `status` 字符串。两边都拿不到
      就当「不能成交」—— 宁可不动单子，也不许把已撤的单当成活的、
      每根 K 都去撤一次。
    """
    if order is None:
        return False
    st = str(getattr(order, "status", "") or "").upper()
    if st:
        return st in ("NEW", "PARTIALLY_FILLED")
    return bool(getattr(order, "working", False))


async def _clamp_qty_to_real_pos(ex, log_risk, qty: float, what: str,
                                 step: float = 0.0) -> float:
    """下单前用**交易所真实持仓**钳住数量。

    ★★ T163（2026-12-06 事故）：同一个 reduceOnly 参数，两个端点行为不同。

      实测证据（12-05）：本地账把一笔仓位记了两次（trades 93/94，各 0.026），
      于是本地仓量是 0.052，而交易所真实只有 0.026：
        · 普通 LIMIT reduceOnly 止盈单 → 交易所按真实仓位**裁剪**成 0.026
          （475 张 AI-TPT-* 全是 0.026，没有一张是 0.052）
        · Algo 条件单 STOP_MARKET  → 交易所**照单全收**，地板单挂着 0.052
          （AI-SLP-1796449815341 = algoId 3000002500005544，quantity 0.052）

      以为"反正交易所会兜"就会在 algo 侧挂出一张数量错的保护单。
      所以：**自己先 min()**，不指望交易所帮我们兜底。

    ★ 查不清（网络失败 / 没有 position 接口）时返回原值而不是 0：
      不挂保护单比数量偏大危险得多 —— 但必须**明确记一条 WARNING**，
      让"这次数量没经过核对"在日志里可查。静默放过就是第 5 类
      （失败被吞掉，看起来一切正常）。

    ★ 为什么是模块级函数而不是 self 的方法：本仓库的测试用 SimpleNamespace
      冒充 self 来直接测这些维护函数，加一个 self 方法就要改十几个测试的
      绑定表；而这个逻辑本来就不依赖引擎状态（只要 ex / step / 日志）。
      纯函数也才测得住。
    """
    try:
        pfn = getattr(ex, "position", None)
        if pfn is None:
            return float(qty)
        pos = await pfn()
        real = abs(float((pos or {}).get("qty") or 0.0))
    except Exception as e:                                  # noqa: BLE001
        logger.warning(
            "[%s] 取不到交易所真实持仓（%s）→ 数量 %.6f **未经核对**",
            what, str(e)[:80], float(qty))
        return float(qty)
    if real <= 0:
        # 交易所上已经没有仓位：交给调用方的"无仓"分支去撤单，
        # 这里不改数量（改了也没意义，下一轮自己会收敛）。
        return float(qty)
    if float(qty) > real + 1e-12:
        clamped = real
        if step > 0:
            # 向下取整到步长：宁可少一个步长，也不许超量。
            clamped = round(float(int(real / step + 1e-9)) * step, 12)
        if clamped <= 0:
            clamped = real
        logger.warning(
            "[%s] 本地手数 %.6f > 交易所真实持仓 %.6f → 按真实持仓挂 %.6f",
            what, float(qty), real, float(clamped))
        try:
            log_risk(
                "protection_qty_clamped",
                "%s: 本地 %.6f → 真实 %.6f（本地账与交易所不一致，已按真实值挂单）"
                % (what, float(qty), real))
        except Exception:                                   # noqa: BLE001
            pass
        # ★★★ 2026-12-08（修复 4 · 不变量）：超过一个步长的偏差不是钳位，
        #   是本地账坏了。以前它和「取整差一点」共用同一条 WARNING ——
        #   生产一天刷几千行，把真正的异常彻底淹没。
        #
        #   实测：每 3 秒一条「本地手数 0.26 > 真实 0.02」，连刷 122 轮
        #   没人发现。0.26 是真实持仓的 13 倍，任何取整都解释不了。
        #
        #   ★ 刻意不拒绝挂单：这里同时服务于地板单（止损保护）。拒绝挂
        #     地板单 = 仓位在交易所上没有任何止损，比数量偏大危险得多。
        #     正确做法是按真实持仓挂上保护 + 用 CRITICAL 让人去看账。
        _dev = abs(float(qty) - real)
        _tol = float(step) if step > 0 else max(real * 0.01, 1e-9)
        if _dev > _tol + 1e-12:
            logger.critical(
                "[%s] 不变量被打破：本地手数 %.6f 与交易所真实持仓 %.6f "
                "相差 %.6f（超过一个步长 %.6f）—— 本地账错了，不是需要钳位",
                what, float(qty), real, _dev, _tol)
            try:
                log_risk(
                    "pos_qty_diverged",
                    "%s: 本地 %.6f vs 真实 %.6f 差 %.6f（超一个步长，疑似重复落账）"
                    % (what, float(qty), real, _dev))
            except Exception:                               # noqa: BLE001
                pass
        return float(clamped)
    return float(qty)


def _order_field(o, *names):
    """从交易所返回的单子里取一个字段，兼容 dict 与对象两种形状。

    为什么要有这个：本仓库的 ex 层在 live/paper/测试替身三种实现下，
    返回的可能是 dataclass 也可能是 dict。取字段时混用 getattr 与 .get
    会静默得到默认值 0（而不是报错），正是失败被吞掉那一类隐患。
    """
    for n in names:
        if isinstance(o, dict):
            v = o.get(n)
            if v is not None:
                return v
        else:
            v = getattr(o, n, None)
            if v is not None:
                return v
    return None


async def _reduce_only_room(ex, log_risk, what: str, exclude_oids=()):
    """本仓位还剩多少「减仓额度」可以挂 reduceOnly 单。

    ## 为什么需要它（2026-12-08，一天 242 次 -2022）

      _clamp_qty_to_real_pos 是【按单】钳位：它只保证「这一张单不许超过真实持仓」。
      而真实的缺陷是【按仓】的：一个 0.02 的空仓，同时挂着
        地板单 AI-SLP-1796721858766  BUY 0.02 reduceOnly STOP_MARKET
        地板单 AI-SLP-1796721859189  BUY 0.02 reduceOnly STOP_MARKET
      两张单各自都「不超过 0.02」，合起来 0.04 > 0.02；此时再挂止盈单
      BUY 0.02 reduceOnly → 交易所答 -2022 ReduceOnly Order is rejected。

      -2022 不是误报，是实话：没有可减的量了。两张地板单都合法，加起来超额 ——
      缺的正是「按仓位累计」这一层。

      主因是两个 entry_ts 身份（858766 与 859189，相差 423 毫秒）盯着同一个真实
      仓位，各自挂了一张满额保护单。858766 在 trades / pending_theses 里都不存在，
      是孤儿身份（见 _sweep_orphan_exit_orders）。

    ## 返回值
      float = 还能挂多少（0 表示额度已满，再挂必然 -2022）
      None  = 查不清（任何一次查询失败）。调用方必须按原值处理并记日志 ——
              不许把「查不清」当成「额度是 0」，那会让保护单静默消失。

    ## 为什么自己算，不靠交易所兜底
      与 _clamp_qty_to_real_pos 同一条理由：依赖对方兜底意味着「本地记录」与
      「交易所实际」长期不一致，而这个不一致正是 12-05 事故的根。
    """
    pfn = getattr(ex, "position", None)
    if pfn is None:
        return None
    try:
        pos = await pfn()
        real = abs(float(_order_field(pos, "qty") or 0.0))
    except Exception as e:                                  # noqa: BLE001
        logger.warning("[%s] 取不到真实持仓，减仓额度**未经核对**：%s",
                       what, str(e)[:80])
        return None
    if real <= 0:
        # 交易所上已经没有仓位。**不能返回 0**：那会让调用方把「无仓」
        # 当成「额度已满」而静默跳过挂单，于是 T170 那条
        # 「无仓 → 对账 → 收口」的路径永远走不到（它的测试当场就会变红）。
        # 无仓是另一件事，交回调用方原有的分支处理。
        return None

    committed = 0.0
    seen = 0
    excl = set(str(x) for x in exclude_oids if x)
    # ★★ 只统计普通 LIMIT 挂单，**不统计条件单（algo）**。
    #
    #   生产实测（2026-12-08 17:56）：17:56:15 挂上地板单 AI-SLP-...（algo
    #   STOP_MARKET 0.02 reduceOnly），17:56:16 止盈单 AI-TPT-...-625
    #   （LIMIT 0.02 reduceOnly）**挂成功了**。两张各 0.02 = 0.04 > 持仓 0.02，
    #   若 algo 也占额度，这张止盈单当场就该被 -2022 拒 —— 它没有。
    #   而 17:56:20 那次被拒，是「第二张止盈单」撞上了额度。
    #
    #   所以：algo 条件单与 LIMIT 单各算各的额度。把 algo 算进来会让
    #   额度恒为 0，于是**止盈单被永久跳过** —— 那不是修 bug，是悄悄
    #   砍掉全部止盈（仓位只能等地板单止损或被超时平掉）。
    #   这条是审核时反证出来的：历史 trades 里大量 CLOSED_TP 证明
    #   地板单与止盈单长期共存且止盈正常成交。
    for name in ("open_orders",):
        fn = getattr(ex, name, None)
        if fn is None:
            continue
        try:
            rows = await fn()
        except Exception as e:                              # noqa: BLE001
            logger.warning("[%s] 拉 %s 失败，减仓额度**未经核对**：%s",
                           what, name, str(e)[:70])
            return None
        seen += 1
        for o in rows or []:
            if not bool(_order_field(o, "reduce_only", "reduceOnly")):
                continue
            # closePosition 的单（整仓平）不按手数占额度，跳过。
            if bool(_order_field(o, "close_position", "closePosition")):
                continue
            oid = str(_order_field(o, "order_id", "algo_id", "algoId") or "")
            if oid and oid in excl:
                continue
            try:
                committed += abs(float(_order_field(o, "qty", "quantity") or 0.0))
            except Exception:                               # noqa: BLE001
                return None
    if seen == 0:
        return None
    room = real - committed
    if room < 0:
        room = 0.0
    if room < real - 1e-12:
        logger.warning(
            "[%s] 本仓位减仓额度：真实持仓 %.6f − 已挂 reduceOnly %.6f = 剩 %.6f",
            what, real, committed, room)
    return room


def _trend_fill_key(fill, symbol: str, side_txt: str, now_ms: int) -> str:
    """趋势仓的「这笔真实成交」身份：优先交易所给的 order_id。

    ★★ T161（2026-12-06）：同一笔真实成交只许记一行。趋势路径没有 thesis
      可依，交易所的 order_id 就是最硬的成交身份。

    ★ 拿不到 order_id 时（模拟盘、老执行器）退化成 symbol|side|entry_ts：
      仍然是「这笔入场」的身份，不会把同一笔记成两行。退化的代价只是
      「同一毫秒、同向的两个理论仓位会被判成重复」—— 实际不可能发生，
      而另一条路（干脆不给 fill_key）等于把这些行放进不受保护的口子，
      那正是我们要堵的东西。
    """
    oid = str(getattr(fill, "order_id", "") or "")
    if oid:
        key = "T|" + oid
    else:
        key = "T|%s|%s|%d" % (symbol, side_txt, int(now_ms or 0))
    return key[:120]


def _pending_fill_key(thesis_id) -> str:
    """挂单策略的「这笔真实成交」身份：它自己那份 thesis。

    ★★ T161：一个 thesis 至多对应一笔真实持仓。12-05 那笔空仓被记了两次
      （id 93/94），两次 entry_ts 差 10 分钟（重挂单时刻）—— 按时间戳去重
      拦不住，只有 thesis 身份拦得住。
    """
    return ("P|%s" % (thesis_id or ""))[:120]

def pending_close_client_id(thesis_id) -> str:
    """挂单策略**平仓**市价单的 clientOrderId：AI-cls-<12 位哈希>。

    ★★ 2026-12-06（T159 生产事故）：这里原来写的是 _close_client_id("pend", tid)，
      于是平仓单的 cid 是 AI-pend-<sha1(tid)[:12]>，而**开仓单**是
      AI-pend-<sha1(tid)[:16]> —— 同一个哈希，只差截断长度，前 12 位完全相同。

      实测证据（12-05 14:30:08）：
        开仓  SELL LIMIT  cid=AI-pend-6c5d9a5f6f5aaf1c
        平仓  BUY  MARKET cid=AI-pend-6c5d9a5f6f5a
      按 cid 查、按前缀分类时，这张**方向相反**的平仓单会被当成开仓单。
      与 T153「按 id 查回来的不一定是当前那一个」同一根因。

    ★ 为什么抽成独立函数而不是就地写 _close_client_id("cls", tid)：
      就地写没法单测 —— 要测就得把 _pending_close 的整条链路（持仓、
      交易所、账本）都假起来，而真正要钉住的只是「前缀是 cls 不是 pend」。
      纯函数能直接断言，变异闸也才抓得住（就地写的那版，把 cls 改回 pend
      测试仍然全绿 —— 这正是它逃过一整个版本的原因）。
    """
    return _close_client_id("cls", thesis_id)


def _close_client_id(kind: str, key: str) -> str:
    """平仓/止损市价单的 clientOrderId：`AI-<kind>-<12 位哈希>`。

    ★ 2026-11-25 为什么必须给市价单也带上（真钱自检单查出来）：
      币安 `/fapi/v1/userTrades` 不返回 clientOrderId，成交归属只能靠
      `orderId → clientOrderId` 反查；而下单时若不下发
      `newClientOrderId`，交易所会自己生成一个随机串（实测
      `8sgedyZgQSvDXiO9Sn1luN`），反查回来也不带 `AI-` 前缀
      → 我们自己砸出去的市价单成交被判成**用户手工仓**。

      方向比"认不出"更糟：市价单正是平仓和止损。一笔止损成交被当人工仓
      接管之后，§13.2 规定接管仓不判策略出场 —— 等于止损失效。

    ★ 长度：`AI-` + kind + `-` + 12 = 至多 20 字符，远低于币安 36 上限。
      key 用哈希而不是原文：thesis_id 里有中文和竖线，原文必然超长
      （见 `pending_client_id` 那段 11-24 事故说明）。
    """
    key_h = hashlib.sha1(str(key).encode("utf-8")).hexdigest()[:12]
    cid = "AI-%s-%s" % (kind, key_h)
    if len(cid) > 35 or not cid.isascii():
        raise ValueError("clientOrderId 不合法（%r，%d 字符）"
                         % (cid, len(cid)))
    return cid

#: 归类结论：用户在手机 App 上手工开的仓（§13.2：接管、不许硬停）。
PROV_MANUAL = "manual"
#: 归类结论：我们自己的单，成交回报丢了（真故障，必须硬停）。
PROV_OURS = "ours"
#: 归类结论：查不到 / 凑不出差额 / 执行器不支持（保守方向：照旧硬停）。
PROV_UNKNOWN = "unknown"

#: ★ 落库用的「谁开的仓」取值（`trades.origin`）。
#:   注意与上面三个 PROV_* 不是一回事：那三个是**接管时对差额的归因**，
#:   有 `ours` 这个只在对账语境下成立的值；`origin` 是要长期留在账上
#:   给人看的来源，只分「系统 / 人工 / 查不清」。
#:   以前这里是两套混用，`origin` 里可能被塞进 `ours`，
#:   而看板只认 system/manual/unknown —— 于是显示成「未知」。
ORIGIN_SYSTEM = "system"
ORIGIN_MANUAL = "manual"
ORIGIN_UNKNOWN = "unknown"


def _prov_to_origin(prov: str) -> str:
    """把接管时的归因结论翻成落库用的来源。

    映射必须显式写出来：`PROV_OURS`（我方单、回报丢了）在来源语义上
    就是「系统开的」，直接塞 `ours` 进 `origin` 会让看板的
    system/manual/unknown 三态匹配不上。
    """
    p = (prov or "").strip().lower()
    if p in (PROV_OURS, ORIGIN_SYSTEM):
        return ORIGIN_SYSTEM
    if p == PROV_MANUAL:
        return ORIGIN_MANUAL
    return ORIGIN_UNKNOWN

#: 判「差额能不能被这些成交解释」的容差（BTC 那种 8 位小数够用）。
_DELTA_EPS = 1e-9

#: 重启恢复时一次最多读多少行未平仓记录。
#:
#: ★ 不能沿用 `open_trades()` 的默认 5（2026-12-02）：`trades` 一行 = 一个
#:   lot，同一笔仓加一次仓就多一行，接管路径每轮还可能再写一行。生产实测
#:   单日就攒到 4 行。读不全 = 又走回「丢行 → 对账重新接管 → 再写一行」
#:   那个越滚越多的循环。
_RESTORE_OPEN_LIMIT = 200

#: 接管仓归因时，一次往下翻多少条计划记录去找 thesis_id。
#:
#: ★ 为什么需要这个上界：`_kind_of_client_id()` 只能靠「把 pending_client_id()
#:   对已知计划算一遍再比」反推 thesis_id（sha1 不可逆），而 `recent()`
#:   是带 LIMIT 的读口。翻不到就返回空串（人工仓口径、不豁免），**不猜**。
#:   200 条覆盖生产单日量级（`reports/` 里 12-13 那天 87 条）。
_ADOPTED_KIND_SCAN_LIMIT = 200


def _fmt_ms(ms) -> str:
    """毫秒时间戳 → ``MM-DD HH:MM UTC``。只是日志/通知里的人读格式。

    ★ 2026-12-04 事故分析时被这一行坑过：本函数输出的是 **UTC**，
      而日志文件每行的前缀（logging 的 asctime）是 **服务器本地时间
      （UTC+8）**。于是同一行日志里并列着两个时钟：

          2026-12-04 14:57:12 ... 系统外成交（12-04 14:56~12-04 14:56）

      前者 14:57 本地，后者 06:56 被写成 14:56？不 —— 旧输出是
      ``06:56``，看上去像「8 小时前就存在的仓，现在才被接管」，
      于是排查时一度判断成「硬停期间交易所侧还有活单在成交」。
      真实情况是 1 分钟前刚开的仓，两个数是**同一个时刻的两种时区**。

      一个看不懂的时间戳等于一个错误的时间戳。所以在格式串里
      显式写上 UTC —— 读到的人不需要先去查这个函数。
    """
    try:
        return time.strftime("%m-%d %H:%M UTC", time.gmtime(int(ms) / 1000))
    except (TypeError, ValueError):
        return "?"


def fills_explaining_delta(fills, delta: float, since_ts: int = 0):
    """从**最近**成交往回累加，找出解释「错配差额」的那组成交。

    为什么解释的是**差额**（``交易所 - 数据库``）而不是整笔持仓：
    系统自己正常开的仓也在成交里躺着。拿整笔持仓去解释，必然把
    我们自己的 ``AI-`` 成交一起卷进来，于是「里面有我们的单」永远成立，
    人工仓一次也放不出去 —— 这个 bug 会表现得像「改了没生效」。

    返回 ``(used, ok)``：``used`` 是被用到的成交（最近优先），
    ``ok=False`` 表示凑不出正好等于 delta 的后缀（成交不够 7 天、
    或者差额被一笔成交切开），调用方必须当作未知，不能猜。

    ★★ 2026-12-02：``since_ts`` ——「本地账已经认到的那一刻」。

       只有**晚于它**的成交才有资格解释这次差额。生产实证（12-02 同一天，
       本地账的仓建于 06:37）：

           06:45  差额 +0.040  ← 用 12-01 22:41 的成交解释
           07:10  差额 +0.015  ← 用 12-01 23:07 的成交解释
           07:44  差额 +0.015  ← **又是 12-01 23:07 那一笔**
           08:39  差额 +0.015  ← 用 12-02 00:37 的成交解释
           09:11  差额 +0.015  ← 用 12-02 01:09 的成交解释

       这些成交全都**早于仓本身**，物理上不可能是它的平仓。旧代码只校验
       「数量能不能凑上」，于是「解释」退化成了记账幻觉：一笔旧成交可以
       解释今天任何一个新差额，而且每次都能再被用一遍。每「解释」成功一次
       就凭空多出一笔 lot —— 这是后来「本地账 0.080 vs 交易所 0.050」
       和「真实持仓页 4 笔持仓中」这两个事故的同一个根。

       ★ 方向：这个界只会让结论**更保守**。
         扫描是从新到旧、命中即停，砍掉的是**旧的那一端**，
         新成交的扫描顺序完全不变。所以命中集合要么不变，要么凑不出量
         而变成 unknown。绝不会把「ours（硬停）」洗成「manual（静默对齐）」。
         `manual → unknown` 是变严：从静默记账变成硬停等人解除。
    """
    need = float(delta)
    if abs(need) < _DELTA_EPS:
        return [], False
    _floor = int(since_ts or 0)
    # ★ B8（2026-11-27 生产事故）：**差额的方向决定成交的语义**。
    #
    #   仓变大（need > 0）只能由**开仓成交**解释；
    #   仓变小（need < 0）只能由**平仓成交**解释。
    #
    #   原来不分方向，一律按 |qty| 累加。后果实测（#42）：
    #     本地记着 +0.08 多仓，交易所已空仓 → delta = -0.08。
    #     解释这个差额的成交是 22:38:59 的 SELL 0.08 —— 它**是平仓成交**。
    #     但旧代码照样拿它去问「里面有没有 AI- 前缀」，答"没有"（那是用户
    #     手挂的 aos_ 单）→ 结论 manual → 调用方当成「接管一个人工仓」。
    #     交易所当时已经空仓，根本没有仓可接管；真正该做的是"把这次平仓
    #     按真实成交价落账"，而走接管分支就**永远不会去问真实平仓价**，
    #     于是这笔 -37.84U 被记成 0。
    #
    #   区分开仓/平仓的唯一可靠判据是 `realizedPnl`：
    #     开仓成交恒为 0，平仓成交非 0（实测 11-25/11-26/11-27 全部成立）。
    #
    #   ★ 兜底：若整段流水里**没有任何一笔**带非零 realizedPnl，说明这个
    #     数据源不提供该字段（纸面/现货/旧数据），此时不能按语义过滤，
    #     否则会一笔都匹配不上、把正常对账变成 unknown 硬停。保持旧行为。
    _has_pnl = any(abs(float(f.get("realized_pnl") or 0.0)) > 1e-12
                   for f in fills)
    _decreasing = need < 0
    used = []
    acc = 0.0
    for f in fills:                      # 已经按时间倒序
        side = str(f.get("side") or "").upper()
        qty = float(f.get("qty") or 0.0)
        if qty <= 0:
            continue
        # ★ 早于「本地账已经认到的那一刻」的成交，不可能是这次差额的成因。
        #   不能只把界当成"没见过的更早成交"，否则昨天那笔会被反复使用。
        if _floor > 0:
            try:
                if int(f.get("ts") or 0) <= _floor:
                    continue
            except (TypeError, ValueError):
                continue
        if _has_pnl:
            _is_close = abs(float(f.get("realized_pnl") or 0.0)) > 1e-12
            if _decreasing != _is_close:
                continue                 # 语义不符：跳过这笔成交
        acc += qty if side == "BUY" else -qty
        used.append(f)
        if abs(acc - need) < _DELTA_EPS:
            return used, True
    return used, False


def norm_side(side) -> str:
    """把 side 规范化成 ``"long"`` / ``"short"``（认不出时返回小写原值）。

    ★ 为什么必须有（2026-11-24）：
      这个项目里 `side` 存在三种写法 —— 内存/数据库用 ``long``/``short``
      （`plan.side`），下单接口用 ``buy``/``sell``，交易所回报用大写
      ``BUY``/``SELL``。而对账里有一句
      ``_own * (1 if side == "long" else -1)``：任何不等于 ``"long"``
      的写法都会被当成**空头** —— 一笔 ``"buy"`` 的多仓会被算成负数，
      差额符号直接反掉，后面的接管/硬停判断全部跟着错。
      对账是全系统唯一敢说「我到底有多少仓」的地方，符号错一次就全错。

    ★ 放在模块级而不是做成方法：它是纯函数，挂单成交落账那条链上的
      测试替身（SimpleNamespace）也能直接用，不必逐个桩去 `_bind`。
    """
    s = str(side or "").strip().lower()
    if s in ("long", "buy", "b"):
        return "long"
    if s in ("short", "sell", "s"):
        return "short"
    return s


def close_booking(pos: dict, exit_price: float, close_fee: float,
                  qty: float, side: str):
    """平仓记账的**唯一口径**：返回 ``(毛盈亏, 手续费合计, 净盈亏)``。

    ★ 为什么必须只有一个出处（2026-11-24 用户要求「统一口径」）：

      改之前三条平仓路径各写一套，同一笔仓会算出三个 pnl_net：

        `_close`（策略仓）       fee = 开仓费 + 平仓费   net = 毛 - fee   ← 正确
        `_adopted_close`（人工仓） fee = 平仓费          net = 毛 - fee   ← 漏开仓费
        `_pending_close`（挂单仓） fee = 0.0            net = 毛         ← 两边都漏

      而漏记成本的方向是**单向**的：永远让亏损看起来更小、盈利看起来更大，
      也就是让策略显得更赚钱。这会直接毁掉纸面样本的证据价值。
      2026-11-02 已经为这个方向吃过一次亏（线上 4 笔剥头皮仓、缺口 7.77U，
      逐笔核对每笔少的钱恰好等于它的开仓手续费）。

      所以把公式收进一个纯函数，三条路都调它 —— 以后不可能再分家。

    ★ `pos["fee"]` 是**开仓**手续费，必须在开仓落账时真实写入；
      写 0 的话这个函数算出来仍然偏乐观（`_pending_book_fill` 以前正是写 0）。

    ★ 手续费一律取绝对值后相加：开/平两侧的 `commission` 符号约定不同
      （有的返回负数表示扣款），比较净盈亏时只关心总额，方向由 gross 表达。
    """
    entry = float(pos.get("entry") or 0.0)
    direction = 1 if norm_side(side or pos.get("side")) == "long" else -1
    gross = (float(exit_price) - entry) * float(qty) * direction
    fee_total = (abs(float(pos.get("fee") or 0.0))
                 + abs(float(close_fee or 0.0)))
    return gross, fee_total, gross - fee_total


def classify_delta(fills, delta: float, is_ours=None, since_ts: int = 0):
    """把错配差额归成 manual / ours / unknown，返回 ``(结论, 用到的成交)``。

    ★ 判据只有一条：解释差额的成交里有没有 **我们的单**。

      * 全是系统外的（用户手单）→ manual：§13.2 约定，接管但**不硬停**
      * 只要有一笔是我们自己的 → ours：我们发过单却不知道成交了，必须硬停
      * 凑不出差额 → unknown：宁可停，也不猜

    ★★ 2026-12-01（账户模块第 3 期）：「我们的单」不再由名字判断。

      改造前这一句是 ``str(cid).startswith(AI_CLIENT_PREFIX)`` ——
      判的是「起名习惯」，不是「归属事实」。用户在 App 上挂的单叫
      `aos_xxx`，我们的单叫 `AI-xxx`，两边的命名空间由**谁起的名字**决定，
      跟这张单属于谁没有必然关系（网关可以给我们的单起任何名字）。

      所以归属的唯一权威是 `order_ledger`。`is_ours` 由调用方注入
      （生产上传 `engine._is_ours`，它账本优先、前缀兜底）。

      ★ 为什么保留 `is_ours=None` 时退回到前缀：
        这个函数是**纯函数**，测试与历史调用点可以不带它。
        但生产路径必须带 —— 有测试钉住「生产调用点传了 is_ours」，
        否则这次改造会变成一个只在文档里成立的改造。

    ★ `client_id` 三态（2026-11-25 真钱自检单查出来的）：

      ``"AI-…"``  我们的单        → ours
      ``""``      交易所明说是手单 → manual
      ``None``    **我们不知道**   → unknown（硬停）

      原先只有两态，而 `/fapi/v1/userTrades` 根本不返回 `clientOrderId`，
      于是「我们的单」长期落在 ``""`` 这一支上，被当成人手单接管 ——
      更要命的是「成交回报丢了」这种必须硬停的真故障因此永不硬停。

      所以三态必须分开：**不知道 ≠ 不是我们的**。方向只能选保守那一边，
      因为误判成 ours 的代价是多停一次（人来解除就行），
      误判成 manual 的代价是我们不知道自己的敞口还在不在。
    """
    used, ok = fills_explaining_delta(fills, delta, since_ts=since_ts)
    if not ok:
        return PROV_UNKNOWN, used
    saw_unknown = False
    for f in used:
        cid = f.get("client_id")
        if cid is None:
            saw_unknown = True
        elif _fill_is_ours(cid, is_ours):
            return PROV_OURS, used
    if saw_unknown:
        return PROV_UNKNOWN, used
    return PROV_MANUAL, used


def _fill_is_ours(client_id, is_ours) -> bool:
    """单笔成交的归属判定。**归属判定只在这一个地方发生。**

    `is_ours` 是权威（账本）；没有它才退回 `AI-` 前缀这条过渡线索。
    """
    cid = str(client_id or "")
    if not cid:
        return False
    if is_ours is not None:
        try:
            if is_ours(cid):
                return True
        except Exception:
            # 归属判定坏了就往**保守**那边走：判成「不是我们的」会让
            # 真漏账不硬停（危险），所以异常时不许直接返回 False ——
            # 退回到前缀线索，它在过渡期仍然覆盖绝大多数存量单。
            logger.error("[归属] is_ours 抛异常，退回前缀判定：%s", cid,
                         exc_info=True)
    return cid.startswith(AI_CLIENT_PREFIX)


def _slot_kind(slot) -> str:
    """从持仓槽里取 kind —— **dict 与对象两种形状都兼容**，取不到返回空串。

    ★ 为什么两种形状都要兼容：`_adopted_slot()`（engine.py:6281）返回的
      可能是生产里那个 dict，也可能是测试替身/旧状态里的对象。取 kind 时
      写死任一种，另一种上就是 AttributeError 或静默空串 ——
      而空串在本仓库的语义是「人工仓、不豁免」，失效方向恰好是**多平一笔仓**
      （见 policy.is_public_tp_exempt：如果 kind 为空就返回 False）。

    ★ 空 kind 一律原样返回空串，**绝不 falsy 时编一个默认值**：
      给人工单补一个 kind 等于把它伪装成策略仓（公共止盈豁免 + 连亏阈值全都跟着变）。
    """
    if slot is None:
        return ""
    if isinstance(slot, dict):
        v = slot.get("kind")
    else:
        v = getattr(slot, "kind", None)
    try:
        return str(v or "")
    except Exception:                                    # noqa: BLE001
        return ""


def _adopted_kind_apply(slot, kind) -> str:
    """把「归因到的 kind」写进接管仓槽，返回写完之后的 kind。

    ★ 归不出来（空 kind）时**什么都不写**：人工单必须保持空 kind。
      这是本函数唯一的安全方向 —— 「没有证据」不等于「默认是策略仓」。
    """
    k = str(kind or "").strip()
    if not k:
        return _slot_kind(slot)
    if slot is None:
        return ""
    try:
        if isinstance(slot, dict):
            slot["kind"] = k
        else:
            setattr(slot, "kind", k)
    except (TypeError, AttributeError):
        logger.warning("[对账] 接管仓 kind 写入失败（槽形状不支持）：%r", k)
        return _slot_kind(slot)
    return k


def _kind_from_fill_client_ids(used, kind_of_client_id) -> str:
    """从「解释差额的那几笔成交」里取形态 kind；取不到返回空串。

    ★ 为什么不按 AI- 前缀猜：前缀只回答「是不是我们发的」，
      不回答「属于哪条形态」。前缀猜出来的 kind 一旦落到接管仓上，
      公共止盈豁免/连亏阈值就会按一个**没根据的形态**生效。

    ★ 翻译 action 由调用方注入（生产是 DecisionEngine._kind_of_client_id：
      用 pending_client_id() 精确反推 thesis_id，再读那条计划的 kind）。
      注入而不是在这里读库：这段是纯逻辑，喂反例才不需要起库。
    """
    for f in (used or ()):
        try:
            cid = (f or {}).get("client_id")
        except AttributeError:
            cid = getattr(f, "client_id", None)
        if not cid:
            continue
        try:
            k = kind_of_client_id(str(cid))
        except Exception as e:                            # noqa: BLE001
            logger.warning("[对账] 成交 %s 的形态归属查询失败：%s", cid, e)
            continue
        if k:
            return str(k)
    return ""


# ----------------------------------------------------------------------
# 挂单成交的四个判据（2026-12-01 从 `_step_pending` 里抽出来）
#
# 为什么抽成**模块级纯函数**而不是方法：
#   · 它们是「把两条事实对照」的规则，判据本身与被测对象无关，写成纯函数
#     就能直接喂反例（见 tests/test_pending_ghost_fill_loop.py）；
#   · `_step_pending` 的测试桩是 SimpleNamespace（不是真引擎），
#     方法调用会因为桩上没有这个方法而 AttributeError —— 生产代码不该
#     为了测试替身让步，但判据也不该被"绑死在 self 上"。
#
# 本项目反复付代价的形状就是「判据写对了，但反例从来没被喂过」。
# ----------------------------------------------------------------------

def _phantom_suspect(row, pos, adopted_pos) -> bool:
    """有**成交信念**、却没有任何**成交事实**、且我方没有仓位 → 该抢救。

    ★ 为什么不能只看 `state == "FILLED"`（2026-12-01 生产事故）：

      `state` 是会被引擎自己改写的持久化字段 —— 终态闸把 CLOSED_* 改成
      ARMED、`failed_place` 把任何状态改成 EXPECTED。于是一条「从 K 线
      推出成交、实际从没挂出去」的预期，**恰好永远不会停在 FILLED**：

        15:00 机器判 FILLED，同轮 place 被硬停拦下 → 状态落成 EXPECTED
        → 15:30 判成交、无仓可落账、只记一条风险就 return
        → 之后每轮：`fill_bar_ts` 把「已成交」重新灌进状态机
          → 判 CLOSED_TP → 终态闸拦 → ARMED → 再判成交 → …
          每 10 分钟一条 ERROR，烧掉 2 小时。

      所以判据要锚在**信念**（`fill_bar_ts`）上，而不是锚在会被
      正常逻辑改写的状态上。

    ★ `filled_ts` 是「落过账」的持久化证据（`set_fill` 写的），
      它是这里唯一的「事实」侧判据 —— 真成交一定有，假成交一定没有。
    """
    try:
        _has_belief = (str(row.get("state") or "").upper() == "FILLED"
                       or int(row.get("fill_bar_ts") or 0) > 0)
        return bool(_has_belief
                    and not float(row.get("filled_ts") or 0)
                    and not pos
                    and not adopted_pos)
    except (TypeError, ValueError):
        # 字段异常时返回 False：宁可这一轮不抢救，也不要把真成交判死
        return False


def _should_book_fill(new_state, prog) -> bool:
    """这一刻该不该落账。

    ★ 三个条件，缺一个就会出事：
      · `new_state == FILLED`：机器说成交了
      · `prog.state != FILLED`：不是同一状态在原地空转
      · `not prog.filled_ts`：**这张单还没落过账**（幂等键）

    第三条是 2026-12-01 补的。前两条合起来只保证「状态刚跳变」，
    而状态会被引擎自己回滚 —— 回滚之后「刚跳变」对**同一笔成交**
    又成立一次。生产实证：`上涨三引线假突破限价单|down|…|59640`
    10:11:45 和 10:15:05 各落一次账，本地 −0.04 / 交易所 −0.02，
    触发硬停挡住全天开仓。
    """
    from . import thesis as _T
    try:
        return (str(new_state) == _T.FILLED
                and str(prog.get("state") or "") != _T.FILLED
                and not int(prog.get("filled_ts") or 0))
    except (TypeError, ValueError):
        return False


def _should_roll_back_terminal(p_state, row, pos_qty, closed_now,
                               terminal_states) -> bool:
    """★★ 2026-12-09：状态机推出终态、而引擎没有仓位事实时，能不能回退到 ARMED？

    返回 True = 允许回退（重新判）；False = **保持终态**。

    事故（12-09，pending_theses 里的
    "15m反包K|down|1796748300000|46287.7900"）：
    该行已有 filled_ts=02:11:45、exit_ts=02:11:46@47763.2，却因为
    "self.pos 为空"被回退成 ARMED。而 self.pos 为空有两种含义：
      ① 这笔仓从来没成交（真该退回重新判）；
      ② **这笔仓刚刚/早就被平掉了**（平仓路径末尾会把 self.pos 置 None）。
    旧判据只看仓位，把 ② 也当成 ① → 平仓重试永不终止（「尝试 1/12」），
    已成交的单还会被重新挂出去（同一笔风险下两次）。

    判据只用**事实列**（filled_ts / exit_ts），不看 note 的中文措辞。
    """
    try:
        if str(p_state or "") not in set(terminal_states or ()):
            return False
    except TypeError:
        return False
    try:
        if float(pos_qty or 0.0) > 0:
            return False
    except (TypeError, ValueError):
        return False
    if closed_now:
        return False                      # 本轮刚合法平掉，终态成立
    try:
        if int(row.get("filled_ts") or 0) > 0:
            return False                  # 已成交过：不许重新武装
        if int(row.get("exit_ts") or 0) > 0:
            return False                  # 已平仓过：不许重新武装
    except (TypeError, ValueError):
        return False                      # 判据读不出来时保守：保持终态
    return True


def _batch_has_terminal_cancel(actions) -> bool:
    """本批动作里是否有「终止性撤单」—— 有的话就不该再挂单。

    ★ 生产实证（17:05:08）：积压的 bar 被一次性重放，同一批里
      同时吐出 place_order 和 cancel(thesis_expired)。引擎按顺序照做：
      撤掉用户的手工单（名义≈4626U）→ 改杠杆 → 挂出 NEW → 1 秒后自己撤掉。
      净效果全是浪费，而且动了用户的仓位。

    ★ 只认**终止性**的 cancel。重定价那种 cancel 的 `state_after`
      回到 ARMED，语义是「撤旧单、按新价重挂」—— 它后面的 place_order
      正是要执行的动作，绝不能跳过。
    """
    from . import thesis as _T
    _terminal = {"EXPIRED", "CANCELLED", "CANCELED",
                 _T.CLOSED_TP, _T.CLOSED_SL, _T.CLOSED_THESIS}
    try:
        return any(
            str(getattr(a, "kind", "") or "") == "cancel"
            and str(getattr(a, "state_after", "") or "").upper() in _terminal
            for a in (actions or ()))
    except (TypeError, ValueError):
        return False


def _trusted_fill_anchor(tid, anchor, booked_now, prog, pos) -> int:
    """`fill_bar_ts` 只在有事实支撑时才允许落库，否则返回 0。

    ★ 它的值来自状态机（`res.fill_bar_ts`）—— 那是**推断**：
      「K 线跌穿了挂单价，所以成交了」。状态机不知道单有没有挂出去。
      把推断当事实写进库，就是死循环的燃料。

    可信的三种来源：
      · 本轮刚落账成功（`booked_now`）
      · 以前落过账（`prog.filled_ts > 0`）—— 保住 EXIT-1 的精确锚点
      · 我方仓位正由这条预期持有（`pos.thesis_id == tid`）
    """
    if not anchor:
        return 0
    try:
        if (booked_now
                or int(prog.get("filled_ts") or 0) > 0
                or str((pos or {}).get("thesis_id") or "") == tid):
            return int(anchor)
    except (TypeError, ValueError):
        return 0
    return 0


# ★★ T211 第二步（2026-12-10）：交易所对**订单**的事实也走镜像/推流，
#    不再只靠 5 分钟对账去问。这张缓存由 `on_exchange_order_update`
#    写入（推流里的 `X` 字段就是最终状态），`pending_own_order_probe` 优先读它。
#
#    为什么必须有 TTL：订单状态是**终态**，但缓存不能无限期可信 ——
#    交易所会丢推流（断线重连）、也会补发旧消息。超过 TTL 就退回
#    REST 查单，宁可多一次请求，也不要拿一份可能过期的"事实"去改状态机。
ORDER_TRUTH_TTL_MS = 900_000        # 15 分钟

#: 交易所里「这张单已经没了」的终态。**只认明确的终结**：
#:   · CANCELED  用户/系统撤单
#:   · EXPIRED   挂到过期（IOC/FOK 或有效期结束）
#:   · REJECTED  被交易所拒单（根本没挂上）
#: 故意不含 NEW / PARTIALLY_FILLED / 空串：
#:   「还挂着」「还挂着且成交了一部分」「查不到」都不是「没了」，
#:   把「不知道」当「没有」是这一类事故的共同形状。
_ORDERS_TERMINAL_STATUS = frozenset({"CANCELED", "EXPIRED", "REJECTED"})


async def pending_own_order_probe(ex, thesis_id, truth=None) -> Tuple[str, float]:
    """问交易所：**我这张单**现在是什么状态、成交了多少？

    返回 ``(状态大写, 已成交数量)``；查不到或执行器不支持返回 ``("", 0.0)``。

    ★★ 2026-12-05：为什么需要单独一个「状态」出口。
       生产实测 09:49:15~09:50:27：本地状态机把
       `15m反包K|down|1796430600000|44622.8800` 判成 **FILLED**，
       而交易所这张单的状态是 **NEW**，于是每 12 秒刷一条
       `状态机判定成交，但交易所这张单状态是 'NEW'`，共 23 条后自停。

       根因是「同一事实两个来源」（本仓库的老毛病）：
       **状态机判成交的依据是 5m/15m 收盘价是否触及挂单价**，
       而这根 K 里挂单是**中途才下出去的** —— 下单之前那段价格动作
       同样被算进了「是否触及」，于是状态机认为成交了，交易所知道没有。

       旧代码只把这个矛盾**记一条日志**就完事：两边永远不一致，
       每次都重新发现同一个矛盾，于是刷屏。刷屏本身就是故障
       —— 它把真正的告警淹掉。所以这里把状态交出去，由调用方
       **用交易所的答案纠正本地状态机**。

    ★ 为什么不能顺手清掉 `filled_ts`：那可能是更早一次**真实**成交留下的
      锚点（EXIT-1 依赖它）。纠正状态与抹掉成交事实是两件事，只做前者。
    """
    cid = pending_client_id(thesis_id)
    # ★ 先读推流带来的事实（秒级，且不花配额）。只有拿不到或已过期才问 REST。
    #   `truth` 是调用方传进来的读取器（引擎持有缓存），模块级函数不碰全局状态。
    if truth is not None:
        try:
            _st, _got, _age = truth(cid)
            if _st and _age >= 0 and _age <= ORDER_TRUTH_TTL_MS:
                return str(_st).upper(), float(_got or 0.0)
        except Exception as e:                           # noqa: BLE001
            logger.debug("[挂单] 读订单事实缓存失败，退回查单：%s", e)
    q = getattr(ex, "query_order", None)
    if q is None:
        return "", 0.0
    try:
        od = await q(client_id=cid)
    except Exception as e:
        logger.error("[挂单] %s 查单失败：%s", thesis_id, e)
        return "", 0.0
    if od is None:
        return "", 0.0
    st = str(getattr(od, "status", "") or "").upper()
    got = abs(float(getattr(od, "executed_qty", 0.0) or 0.0))
    return st, got


def _is_open_status(status: str) -> bool:
    """交易所说这张单**还开着、没成交**。

    ★ 只认明确「还在挂」的状态。空串（查不到）不算 —— 查不到不等于没成交，
      那是「不知道」，不许拿它去改本地状态机。
    """
    return str(status or "").upper() in ("NEW", "PENDING", "PENDING_NEW")


async def pending_own_filled_qty(ex, thesis_id, truth=None) -> Optional[float]:
    """问交易所：**我这张单**成交了多少？返回已成交数量，未成交/查不到返回 None。

    ★ 为什么不能用「账户里有仓」当成交证据：账户级净持仓分不清来源。
      2026-11-24：用户手工仓 0.032 BTC 被当成了挂单策略的成交，
      一路推成「观察线拒绝」再用市价平掉。

    ★ 为什么不能用价格推断：限价买单的成交价可以低于挂单价，
      手工仓 entry=60880 低于挂单价 61178.10，价格完全"合法"，
      所以「买价不高于限价」这条规则会放行它。价格对不证明归属对。

    ★ 查不到（None）按**不是我的**处理：宁可漏记一笔（留一条
      `pending_fill_not_ours` 风险事件，人能看到），也不能把别人的仓
      记成自己的 —— 后者会让 `_pending_close` 得到一个错误的"归属权"，
      进而把用户的仓卖掉。方向必须选保守的那一边。
    """
    st, got = await pending_own_order_probe(ex, thesis_id, truth=truth)
    if not st:
        # 执行器不支持查单 → 无法证明归属。挂单策略在 live 才需要它，
        # paper/测试桩可能没有；此时按「无法证明即不接管」处理。
        if getattr(ex, "query_order", None) is None:
            logger.warning("[挂单] %s 执行器不支持 query_order，无法确认成交归属",
                           thesis_id)
        return None
    if st not in _FILLED_STATES:
        # ★ 这里不再刷 WARNING（原来每 12 秒一条，实测 23 条）。
        #   矛盾由调用方用交易所状态纠正，日志在纠正处留一条。
        logger.debug("[挂单] %s 交易所状态 %r，未成交", thesis_id, st)
        return None
    return got if got > 0 else None


# ---------------------------------------------------------------- 成交认领窗口
#
# ★★★ 2026-12-09（T202）：`_pending_book_fill` 的归属判据问错了问题。
#
#   `pending_own_filled_qty()` 回答的是「这张单**曾经**成交过吗」，
#   而落账真正要问的是「这笔成交**还没被认领**吗」。两者只在「第一次
#   看到这笔成交」时等价，之后一直不等价 —— 于是只要
#   `query_order(client_id=AI-pend-<tid>)` 报过一次 FILLED，这条 thesis
#   就**永久**具备再认领资格。
#
#   生产后果（2026-12-09 02:11，已核实）：一条早就平掉的
#   `15m反包K|down|1796748300000|46287.7900`（计划价 46287.79）又被认领了一次，
#   把**用户手工空单**的成交价 47763.20 记成了它的出场 →
#   CLOSED_SL @47763.20 / 净 -5.3185R。而 -5.3185R 只能由入场≈46290 算出
#   （1R≈276.7 点），与用户手工仓入场 47723 无关 —— 一条死掉的预期
#   替别人的仓结了账，还留下一个"看起来对"的 R 倍数。
#
#   所以认领之前必须同时满足两个条件：
#     a) 这笔成交**尚未被认领** —— 判据不是 `query_order` 的 status，而是
#        **账本里有没有这笔成交的账目**（`trades.fill_key = P|<tid>`，
#        与 T161 落账时写的是同一个 key）。已认领的量 >= 交易所报的成交量
#        → 没有新的量可认领。
#     b) 成交时刻落在 thesis 的**存活窗口**内 —— 挂单只可能在 arming 之后、
#        存活时长（`horizon_min`）之内成交；过期 thesis 的旧成交不许再认领。
#
#   两条都只用**已有的事实来源**（`trades.fill_key` / pending_theses 的
#   arming 锚点与 horizon），不新造第二个事实源，也不看 note 文案。
#
#   判据读不出来时（老行缺锚点、交易所不报 update_time、账本读失败）
#   **不拦** —— 拦错的代价是一笔真实成交不落账（仓位失去保护），
#   比放过更糟。只有拿到**肯定的事实**（账本已有账目 / 成交时刻在窗外）
#   才拦。这与 R2「宁可不下结论」是同一条取舍的另一面：
#   那里「不下结论」是安全侧，这里「不下结论」是继续按老路落账。

#: 认领窗口两侧的宽限。成交回报可能有延迟、机器时钟也会抖，
#: 所以窗口只用来拦**明显过期**的旧成交，不做精确到秒的判定。
PENDING_CLAIM_GRACE_MS = 30 * 60 * 1000

#: 老行（2026-12-02 HORIZON-1 之前建的，`horizon_min`/`horizon_bars` 都是 0）
#: 没有存活时长。用户口径是 90 分钟，这里取一个明显更宽的值 ——
#: 目的只是挡住「几小时/几天前」的旧成交，不是收紧挂单存活时间。
PENDING_CLAIM_ASSUMED_HORIZON_MIN = 180


def pending_fill_key(thesis_id) -> str:
    """挂单成交在 `trades.fill_key` 上的身份。**写端与读端必须调同一个函数**。

    ★ 为什么不是两处各写一遍字面量：这是「同一笔成交」的身份。
      写端一改（比如截断长度）而读端没改，认领判据就会永远查不到账本 →
      判据静默失效，回到"每次 FILLED 都放行"的老路上。本仓库为
      「同一事实两个来源」已经付过至少 8 次账，这次从一开始就只留一个函数。
    """
    return ("P|%s" % thesis_id)[:120]


def pending_claim_window(row) -> Tuple[int, int]:
    """这条 thesis 的成交存活窗口 ``(lo, hi)``（毫秒）。0 = 该端未知。

    锚点只用**已有列**（不新造事实源）：

      · `armed_at_sub_ts` —— arming 那一刻的 5m 子 K（精确锚点）
      · `armed_bar_ts`    —— arming 那根粗周期 K 的 open_time（兜底锚点）
      · `bar_ts`          —— 计划那根（"至少在此之后"的最保守锚点）

    两端都取**最宽**的口径：起点用三者里最早的，终点用最晚的锚点加存活
    时长再加宽限。判据的目的是拦住「几小时前的旧成交被重新认领」，
    不是把窗口收紧到某一根 K 上 —— 收紧会误杀真实的延迟成交回报。
    """
    if not row:
        return 0, 0

    def _i(key):
        try:
            return int(row.get(key) or 0)
        except (TypeError, ValueError):
            return 0

    anchors = [t for t in (_i("armed_at_sub_ts"), _i("armed_bar_ts"),
                           _i("bar_ts")) if t > 0]
    if not anchors:
        return 0, 0
    hmin = _i("horizon_min")
    if hmin <= 0:
        # 老行没有分钟口径。**不用 horizon_bars 换算**：同一个数字在 5m
        # 路径是 60 分钟、在 15m 路径是 180 分钟（HORIZON-1 换单位的原因），
        # 拿它算窗口只会在某条路径上悄悄算窄。取假定上限，方向偏宽。
        hmin = PENDING_CLAIM_ASSUMED_HORIZON_MIN
    horizon_ms = int(hmin) * 60 * 1000
    return (min(anchors) - PENDING_CLAIM_GRACE_MS,
            max(anchors) + horizon_ms + PENDING_CLAIM_GRACE_MS)


def pending_claim_already_booked(executed_qty, claimed_qty) -> bool:
    """条件 a：这笔成交是否**已经被认领过**（账本里的量已覆盖交易所报的量）。

    ★ 为什么比"量"而不是比"有没有行"：部分成交是合法的 —— 交易所报 0.02
      而账本只记了 0.01 时，还有 0.01 没落账，这一笔**必须**放行
      （否则那半边仓位永远没有账）。只有「已认领 >= 本次成交量」
      才说明没有新的量可认领。
    """
    try:
        e = float(executed_qty or 0.0)
        c = float(claimed_qty or 0.0)
    except (TypeError, ValueError):
        return False
    return c > 0 and c >= e - 1e-9


def pending_claim_out_of_window(fill_ts, row) -> bool:
    """条件 b：成交时刻是否**确定**落在存活窗口之外。

    成交时刻未知（0）、窗口未知（老行没有锚点）→ 一律 False（不拦）。
    """
    try:
        ts = int(fill_ts or 0)
    except (TypeError, ValueError):
        return False
    if ts <= 0:
        return False
    lo, hi = pending_claim_window(row)
    if lo <= 0 or hi <= 0:
        return False
    return ts < lo or ts > hi


async def pending_own_fill_ts(ex, thesis_id) -> int:
    """问交易所：**我这张单**最后一次变更的时刻（毫秒）。查不到返回 0。

    ★ 为什么要单独问一次时间：`query_order` 说 FILLED 只证明"这张单成交过"，
      不证明"什么时候成交的"。而条件 b 要判的正是**时刻** ——
      过期 thesis 被重新认领时，那张单的成交时刻在几小时/几天前，
      是唯一能从交易所取到的、与"存活窗口"可比的事实。

    ★ 调用点只有认领闸这一处（每次落账尝试最多一次 REST），不在热路径上。
      查不到/不支持 → 0 = 不知道 → 不拦。
    """
    q = getattr(ex, "query_order", None)
    if q is None:
        return 0
    try:
        od = await q(client_id=pending_client_id(thesis_id))
    except Exception as e:                      # noqa: BLE001
        logger.warning("[挂单] %s 查成交时刻失败（本轮不判窗口）：%s",
                       thesis_id, e)
        return 0
    if od is None:
        return 0
    try:
        return int(getattr(od, "update_time", 0) or 0)
    except (TypeError, ValueError):
        return 0


async def pending_own_fill_fee(ex, thesis_id) -> float:
    """问交易所：**我们这张单**开仓时实际付了多少手续费。拿不到返回 0。

    ★ 为什么必须单独查一次（2026-11-24 统一口径）：
      `PendingOrder`（`/fapi/v1/order`）**不带手续费字段**，只有
      `executedQty` / `avgPrice`。真实 commission 只出现在
      `/fapi/v1/userTrades`，而那个接口需要 `orderId`。
      所以挂单成交落账这条链长期写死 `fee: 0.0` —— 整个开仓成本被漏掉，
      净盈亏系统性偏乐观（方向和「让策略显得更赚钱」一致，最危险的那种）。

    ★ maker / taker 不能用一个费率代替：用户手工挂的限价单成交是 maker
      （永续 0.02%），我们自己的市价平仓是 taker（0.05%），差 2.5 倍。
      同一笔持仓开、平两侧费率不同，估算必然错，所以必须查真实值。

    ★ 查不到返回 0，由调用方退回「按 taker 估算」——
      保守方向是多算成本，不是少算。
    """
    q = getattr(ex, "query_order", None)
    if q is None:
        return 0.0
    try:
        od = await q(client_id=pending_client_id(thesis_id))
    except Exception as e:
        logger.warning("[挂单] %s 查开仓手续费失败（查单）：%s", thesis_id, e)
        return 0.0
    if od is None:
        return 0.0
    oid = str(getattr(od, "order_id", "") or "")
    fee_fn = getattr(ex, "_commission_of", None)
    if not oid or fee_fn is None:
        return 0.0
    try:
        fee = abs(float(await fee_fn(oid) or 0.0))
    except Exception as e:
        logger.warning("[挂单] %s 查开仓手续费失败：%s", thesis_id, e)
        return 0.0
    return fee


def _accepts_kw(fn, name: str) -> bool:
    """这个可调用对象接不接受关键字参数 `name`。

    ★ 为什么需要它（2026-12-01）：账户网关给 `place_order` / `cancel_order`
      增加了几个**声明性**参数（`thesis_id` / `reason` / `warrant`）——
      一致性判定要靠它们知道「这笔动作属于哪条计划、为什么撤」。

      但引擎面对的执行器不止一种：`LiveExecutor`（经网关）、`PaperExecutor`、
      以及一大堆测试替身。硬传新参数会让后两类直接 `TypeError` ——
      而它们本来就与「账户视角」无关。

      ★ 为什么不是 `try/except TypeError`：那会把执行器内部的真实类型错误
        也一起吞掉（本仓库为此吃过亏：防护只包了一半 try）。签名探测只回答
        「这个名字在不在参数表里」，不碰执行逻辑，也不吞任何异常。
    """
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return False
    for p in sig.parameters.values():
        if p.kind is inspect.Parameter.VAR_KEYWORD:
            return True          # **kwargs：什么都接
    return name in sig.parameters


def _kw_if_accepted(fn, **candidates):
    """只把执行器真正接受的声明性参数递过去。"""
    return {k: v for k, v in candidates.items() if _accepts_kw(fn, k)}


def _make_boundary_executor(executor, boundary, engine):
    """把边界代理接到执行器上，并把「拦了什么」写进日志与 risk 事件。

    ★ 为什么日志/落库的钩子放在引擎这一层，而不放进 `boundary.py`：
      `boundary.py` 是纯判定 + 一次文件 stat，它不认识数据库，
      也不该认识 —— 一旦它开始写库，就又有「两个写入口」的问题
      （本项目已经因为「决策写入绑在下单成功上」吃过一次亏，见 BUS-B）。

    ★ 为什么拦截要单独记一个 risk 事件名（`boundary_blocked`）而不是复用
      `order_failed`：这两件事的处置完全不同。
      `order_failed` 是「交易所拒绝了，退避重试」；
      `boundary_blocked` 是「我们自己决定不发，别去重试，去看为什么」。
      合成一个字，事后统计就分不开「系统生病」与「系统被自己拦」。
    """
    def _log(verdict, what):
        logger.warning("[边界] %s ｜ %s", what, verdict.detail or verdict.code)

    def _on_block(verdict, what):
        try:
            engine.db.log_risk(
                "boundary_blocked",
                "%s｜%s｜%s" % (verdict.code, what, verdict.detail[:200]))
        except Exception:
            pass

    from .boundary import BoundaryExecutor

    def _facts():
        """把账户事实交给边界。**只读引擎已经算好的值，不另算一套。**

        ★★ 当日基准权益必须与 `guard.py` **同源**（`guard_state.day_start_equity`）。
           那张表已经做了重启恢复 —— `trade_db.py` 里有注释记录过这个教训：
           「day_start_equity 为空时第一次 update() 会把当日基准设成当时权益，
           于是『今天已经亏了 55%』重启后变成『今天亏 0%』」。
           如果这里自己再记一个「今天从多少开始」，就是同一个口径两处计算 ——
           正是 INV-2 修掉的形状。

        ★ 名义金额用「持仓手数 × 当前价」而不是计划量：
          上限要防的是**真实敞口**，不是「我以为要下多少」。
        """
        eq = float(getattr(engine, "_last_equity", 0.0) or 0.0)
        day_start = 0.0
        try:
            st = getattr(getattr(engine, "guard", None), "st", None)
            day_start = float(getattr(st, "day_start_equity", 0.0) or 0.0)
        except Exception:
            day_start = 0.0
        notional = 0.0
        try:
            pos = getattr(engine, "pos", None) or {}
            qty = abs(float(pos.get("qty") or 0.0))
            px = float(getattr(engine, "_last_price", 0.0) or 0.0)
            if px <= 0:
                px = float(pos.get("entry") or 0.0)
            notional = qty * px
        except Exception:
            notional = 0.0
        return {"equity": eq, "day_start_equity": day_start,
                "day_pnl": 0.0, "notional": notional}

    return BoundaryExecutor(executor, boundary, log=_log, on_block=_on_block,
                            facts=_facts)


class DecisionEngine:
    def __init__(self, cfg, feed, executor, tdb: TradeDB, guard=None,
                 settings=None, pending_store=None, pending_lines=None,
                 pending_dry_run=None, pending_kbar=None,
                 pending_source=None, boundary=None):
        self.cfg = cfg
        # ★ 2026-11-30（INV-2）：把当前生效的**信号口径**打一行到日志。
        #
        #   为什么必须打：这些值（尖峰 600 点 / 爆仓缓冲 2.5 倍 / 分批 0 次）
        #   以前散落在三个文件里各有一份定义，事后看日志**判断不出**跑的是
        #   哪一套 —— 而「配置改了、行为没变」这类静默正是靠这一行才可查。
        #
        #   ★ 注意这不是「写了个 describe() 就算完」：
        #     `policy.describe()` 若没人调用，就是又一个「写好但零调用」的
        #     死代码 —— 正是本模块要消灭的那类缺陷。所以接在这里，
        #     每进程启动一次，`grep 信号口径` 就能看到当前口径。
        logger.info("[引擎] %s", _POLICY.describe())
        # 4 个仓位参数（本金/风险%/杠杆/保证金上限）的唯一来源是 Web 配置库。
        # 不传就当没有：宁可按"参数缺失"拒绝开仓，也不按硬编码默认值下单。
        self.settings = settings
        # ---- 挂单策略（strategy="pending"）的三个依赖 ----
        #: 预期（thesis）的持久化仓库。没有它就**不能**跑 pending：
        #: 状态机每根 5m 往前推一次，两次推之间进程可能重启，
        #: 局部变量活不过重启，而交易所那头挂着的单还活着。
        self.pending = pending_store
        #: 返回当前 `LineBook` 的可调用对象（ema20 等线值来自 kbar 库）。
        #: 不注入时用空 LineBook：reversal 家族不需要线，
        #: trend 家族的失效判定会因此恒不成立 —— 见 `_step_pending` 里的告警。
        self.pending_lines = pending_lines
        #: ★ S5 现实跟随出场的 K 线演化视图（`ts -> {label, side, vol_rel}`）。
        #:
        #: 它必须被**注入**，不能在引擎里直接读 `kbar.db`：
        #: 回放和实盘必须走同一条取值路径，否则回测里闸会响、实盘里不会，
        #: 而两边都不报错。
        self.pending_kbar = pending_kbar
        #: kbar 没接线的告警只报一次（道理同 `_pending_warn_once`）。
        self._pending_kbar_warned = False
        #: ★ 计划源：`(params) -> (plans, stats)`。没它就**永远不会有新计划**。
        #:
        #: 引擎本身只推进**已存在**的预期。没有计划源，
        #: 它会完美地管理一个空集合 —— 日志正常、看板正常、
        #: 永远不下单，而“没信号”和“没源头”在事后一样。
        self.pending_source = pending_source
        # ★ 计划源可选地接收 `cur15`（最近一根已收盘 15m 的 ts）。
        #   有的形态（区间突破失败·反包）必须按 15m 时钟对齐，
        #   而它只能由这里算出来 —— 但它内部也要能拿到，否则就得
        #   自己猜墙钟，猜错一格就静默不产计划。
        self._pending_source_cur15 = _accepts_cur15(pending_source)
        self._pending_source_warned = False
        #: 上次采集是哪一根 15m（避免每根 5m 都扫一遍全库）。
        self._pending_harvest_ts = 0
        #: 「只出计划不挂单」。None = 按配置取；显式 True/False 优先（测试用）。
        self._pending_dry = pending_dry_run
        #: 上次推进到哪一根 5m（毫秒开盘时刻）。0 = 还没推过。
        self._pending_5m_ts = 0
        #: pending 未接线的告警只报一次，避免每根 3s K 线刷屏。
        self._pending_warned = False
        self.tcfg = cfg.trading
        self.feed = feed
        # ★ 2026-11-30（INV-3 生产边界）：`self.ex` 是**唯一**的出站口
        #   （实测全库只有 `place_order` 1 处 + `market_order` 4 处经它下单）。
        #
        #   所以把边界做成执行器代理，而不是在每个策略里加 if：
        #   代理的覆盖面由「谁能调执行器」决定，新加的策略自动受约束；
        #   而散在策略里的 if，新策略会漏 —— 2026-11-17「挂单路径漏一道闸」
        #   就是这么来的。
        #
        #   ★ `boundary=None`（默认）时**完全不包装**，行为与以前逐字节一致。
        #     这句话很重要：本层还没被用户裁决过要不要强制生效，
        #     默认不动生产行为是这一层的门槛。
        self.boundary = boundary
        if boundary is not None and getattr(boundary.cfg, "active", lambda: False)():
            self.ex = _make_boundary_executor(executor, boundary, self)
        else:
            self.ex = executor
        self.db = tdb
        self.guard = guard
        #: 账户镜像（`ai_trader.account.service.AccountService`）。
        #:
        #: None = 没有账户视角（纸面模式 / 账户模块未启用），此时所有读取
        #: 回落成原来的 REST 现查 —— **行为与改造前逐字一致**。
        #: 只有 live 且账户服务起得来时它才非空，所以这个开关天然是
        #: 「改造前 / 改造后」的分界，出问题把 account 置空即可回退。
        self.account = None
        self.risk = RiskState()
        self.pos: Optional[dict] = None
        # ★ 接管来的人工仓，与系统仓**分开记账**（2026-11-24，用户要求）。
        #
        #   币安永续一个品种只有一个**净持仓**，交易所分不清这手是谁开的。
        #   所以「谁的仓」这件事只能由引擎自己拆开记：
        #       self.pos         = 系统仓（挂单成交 / 趋势 / 剥头皮开的）
        #       self.adopted_pos = 接管来的人工仓（open_reason=ADOPT_REASON）
        #
        #   为什么必须拆（而不是合成一个仓位）：
        #     用户 2026-11-24 明确要求「已存在的单子是系统单子，属于加仓行为，
        #     当然要执行」。系统单成交 = 加仓，但**不能把人工那部分吞掉**。
        #     合并成一个 dict 时，成交落账会拿账户净量覆盖整笔仓
        #     （`_pending_book_fill` 旧写法正是这样），人工仓的来历、
        #     入场价、它自己的止损同时消失 —— 那是 11-24 事故的同一族缺陷。
        #   拆开之后每条规则只看得见自己的那份，谁也不能替对方做决定。
        self.adopted_pos: Optional[dict] = None
        self._lock = asyncio.Lock()
        self._seq = 0
        self.decisions = 0
        self.block_stats = {}
        self._last_bar_time = 0
        self.last_decision: Optional[dict] = None
        # ★ BUS-B：最近一次出站路由的结果（`RouteResult`）。
        #
        # 为什么要把它留在引擎上：路由层知道**具体是哪道闸**拦下了一笔开仓、
        # 理由是什么，但 `_pending_place()` 只把 `bool` 交回上层 ——
        # 于是"被安全闸拦住"这个事实只活在 `risk_events` 里，
        # `decisions` 上看到的是「等触发价」。用户盯着决策流会以为系统在等价格，
        # 实际上它被闸门挡着，而且可能一整晚都不会动。
        #
        # 这正是用户反复要求的那种诚实：「系统在做什么、为什么没做」。
        # 拒绝必须成为一条**决策**，不是一条只有日志能看见的 side effect。
        self._last_route = None
        # ★ BUS-C 观察期状态：上次对照的 15m 桶、上次 guard 的判断。
        #   只用于节流与"仓位消失后补判分歧"，不参与任何交易决策。
        self._guard_obs_ts = 0
        self._guard_obs_last = None
        self.last_error = ""
        # 错误发生的时刻。只存文本不存时间是个陷阱：一旦写入就永久留着，
        # 于是"三天前网络抖了一下"和"刚刚引擎挂了"在看板上长得一模一样。
        # 看板必须能按新旧分级——现在的错误标红，旧错误淡显，否则用户分不清
        # 系统到底是不是正在坏着。
        self.last_error_ts = 0
        self.trend = None            # 趋势策略实例（首次进入趋势分支时才初始化）
        self._last_equity = 0.0      # 最近一次权益，供同步接口兜底（WS 断开时看板仍能显示）
        #: ★★ T238（2026-12-11 审计 A3）：**「有没有真的取到过权益」的唯一判据**。
        #:
        #: 为什么不能像原来那样用 `_last_equity is None` 来判：它上面一行就
        #: 初始化成 0.0，那个判据恒为假 —— 「从未取到权益就跳过」的分支
        #: 一次都没执行过（实测确认：guard.update 真的收到了 0.0）。
        #: 0.0 是「看板兜底显示值」，不是「真实权益」；两者必须分开记，
        #: 否则一个显示用的默认值会被当成事实喂进回撤计算。
        self._equity_ever_ok = False
        #: 「从未取到权益」告警的节流时刻（10 分钟一条；每 3 秒一条等于没告警，
        #: 只喊一次又活不过日志窗口 —— 两个极端都不可观测）。
        self._equity_never_warn_ts = 0
        #: 取不到现价的告警节流时刻（T239）。
        self._no_price_warn_ts = 0
        self._seed_retry_ts = 0      # 补数重试节流
        self._order_fail_count = 0   # 连续下单失败次数（指数退避用）
        self._order_retry_ts = 0     # 早于此刻不再尝试下单
        # 平仓也要退避，理由和开仓一样但后果更重：
        # _manage 每根 3s K 线都会再试一次，持续失败时实测【一天 28,800 次】。
        # 币安按限频会直接封 IP，而封了 IP 就【再也平不掉仓】——
        # 止损失效比开不了仓严重得多。
        # 所以这里不是"失败就放弃"（那等于放弃保护），而是"继续试，但别打满"。
        self._close_fail_count = 0
        self._close_retry_ts = 0
        self._last_reconcile_ms = 0  # 上次实盘对账时间（周期对账用）
        self._trend_block_bar = 0    # 本根 4h 内禁止再入场（止损后防死循环）
        # 挂单对账的重入锁。和 _ledger_busy 同一个用意：首次对账可能要
        # 逐张查询 vanished 的单，耗时不短，两个周期叠在一起会把同一批单
        # 重复写库（虽然 upsert 幂等，但日志和 risk 事件会刷两遍）。
        self._orders_busy = False
        # ★ HALT3-B（2026-12-04）：对账本体也要防重入，理由和 `_orders_busy`
        #   一样，但后果**重得多** —— 挂单重复写是 upsert 幂等、顶多刷日志；
        #   对账重复写是**凭空多出一笔仓**。
        #
        #   实测（trades id=76/77、59/60）：side/qty/entry/exit/pnl 全同，
        #   `exit_ts` 也全同，只有 `entry_ts` 差 14.6 秒 / 197 秒。
        #   形成过程：
        #     1. `reconcile_live()` 有两个调用方 —— `_step` 每 5 分钟一次，
        #        以及网页「解除账实不符硬停」按 `run_coroutine_threadsafe`
        #        投到**同一个事件循环**上；
        #     2. `db_qty` 在 2996 行是**从内存**（self.pos / self.adopted_pos）
        #        算出来的，不是查库 —— 那次读之后到 `log_trade` 之间还有
        #        `_classify_position_delta()` 等好几个 await（要走网络）；
        #     3. 两个协程都在这个窗口里读到 `db_qty=0`，于是**同一笔差额
        #        被接管了两次**，各写一行；
        #     4. 后一个的 `if self.adopted_pos:` 此时已为真 → 走 `_push_lot`
        #        合并 → 内存 qty 翻倍（0.113 → 0.226），而交易所只有 0.113；
        #     5. 之后仓消失，整槽结算 → 两个 lot 用**同一个 exit_ts** 各关一行。
        #   这就是那两组的形状，一个字节都不差。
        #
        #   语义取「跳过」而不是「排队」：排队跑完得到的是同一个结果，
        #   只是多一轮网络请求；跳过之后状态已经是新的。
        self._reconciling = False

    def _fallback_stop(self, side: str, entry: float,
                       adopted: bool = False) -> float:
        """持仓缺少止损价时重算一个，并大声告警。

        宁可给一个保守的保护，也不能留 0（=永不止损）。
        entry 也是 0 时返回 0，由调用方/对账逻辑处理——
        但那种情况下连成本基准都没有，属于必须人工介入的异常。

        ★ `adopted` 区分两种仓（2026-11-24）：
          人工仓（adopted=True）没有任何策略依据，唯一站得住的兜底是
          「爆仓距离 / 安全倍数」—— 那个值在数学上保证先于爆仓触发。

          策略仓仍用 `trend_stop_pct`：那是**已回测的策略参数**（1 倍杠杆
          时代定的），我无权在这一轮把它悄悄改成 1.618% —— 那会把一个
          从不触发的止损变成频繁触发的止损，等于换了策略。
          但会检查它是否落在爆仓之外并报警（那种"保护"是假的）。
        """
        if entry <= 0:
            logger.critical("持仓缺少止损价且无开仓价，无法推算保护位，需人工介入")
            return 0.0
        # 唐奇安策略【刻意不设硬停损】（实测：加 2ATR 停损使每笔 +2.42%->+1.39%，
        # 100U 账户终值 689U->559U）。所以它的 stop 合法地就是 0。
        # 硬塞一个 25% 进去等于给这个策略套上另一个没验证过的规则，
        # 而且会在大屏上把一个不存在的保护位显示成"已设好"。
        if self._is_donchian() and not adopted:
            return 0.0
        if adopted:
            pct = self._stop_distance_pct(entry)
            if pct <= 0:
                pct = float(self.tcfg.trend_stop_pct)
                logger.error("人工仓缺少止损价且算不出安全距离，退回 %.2f%%", pct)
            why = "人工仓无止损价，按爆仓距离推导的 %.3f%%" % pct
        else:
            pct = float(self.tcfg.trend_stop_pct)
            why = "持仓无止损价，按熔断 %.0f%%" % pct
        stop = (entry * (1 - pct / 100.0) if side == "long"
                else entry * (1 + pct / 100.0))
        logger.critical("%s重算为 %.1f（入场 %.1f）", why, stop, entry)
        try:
            self.db.log_risk("stop_missing",
                             "%s 重算为 %.1f" % (why, stop))
        except Exception:
            pass
        # ★ 补一道告警：算出来的止损如果还在爆仓价之外，它就是个假保护。
        #   策略仓这里**只报不改**（参数是回测出来的，改动需另行裁决）。
        self._warn_if_stop_unreachable(side, entry, stop)
        return stop

    def _eff_leverage(self) -> float:
        """参与全部安全计算的杠杆：**优先用交易所真实值**。

        ★ 2026-11-28 用户定案：不另加一条"拒单"规则，而是把真实杠杆
          喂进已有的推导链 —— 配置 22x 而实际 103x 时，`sizing.derive()`
          算出的爆仓距离会从 4.045% 缩到 0.471%，`plan_position` 里那道
          `max_stop_distance_pct` 就自然判"止损放不下"。
          即：安全判定来自现实，而不是来自一个可能早已不成立的配置值。

          反过来也成立：实际杠杆低于配置时（用户手动调到 10x），
          系统会按 10x 的爆仓距离放行更大的止损，而不是拿 22x 硬套。

        取不到真实值（0）时回退配置值 —— 这样离线/纸面/测试不受影响。
        """
        real = float(getattr(self, "_real_lev", 0.0) or 0.0)
        if real > 0:
            return real
        return float(getattr(self.tcfg, "max_leverage", 0.0) or 0.0)

    async def _refresh_real_leverage(self) -> float:
        """现查一次交易所真实杠杆，缓存在 `self._real_lev`。

        ★ 必须现查、不能缓存：用户 2026-11-28 实测账户是 103x，
          而 `_lev_set_int` 还记着 55 —— 缓存与事实可以差一倍
          （见 `live._leverage_and_position` 的 docstring）。
        失败只降级成"未知"（回退配置值），绝不因为查不到就不跑策略。
        """
        fn = getattr(self.ex, "_leverage_and_position", None)
        if fn is None:
            return 0.0
        try:
            lev, _has_pos = await fn()
            self._real_lev = float(lev or 0.0)
        except Exception as e:
            logger.warning("[杠杆] 查真实杠杆失败，回退配置值：%s", e)
            self._real_lev = 0.0
        return float(getattr(self, "_real_lev", 0.0) or 0.0)

    def _liq_distance_pct(self) -> float:
        """爆仓距离（价格 %）。算不出返回 0。

        公式与配置页同源：`sizing.derive().liq_distance_pct`。
        维持保证金 0.5% 时：(1/L - 0.005)*100。
        ★ 2026-12-14：配置缺省杠杆上限改成 100X（`trading/constants.py`），
          于是这条**推算**从 22x 的 4.045% 变成 0.500%。它只是"查不到真实
          杠杆时"的兜底估算 —— 真实值优先（见 `_resolve_liq`）。
          旧注释在这里写着「22x -> 4.045%」，值一改就成了错的口径。
        """
        params = self._sizing_params()
        if params is None:
            return 0.0
        try:
            from .sizing import SizingConfig, derive
            c = SizingConfig(
                capital=float(params.get("sizing.capital", 0.0) or 0.0),
                risk_pct=float(params.get("sizing.risk_pct", 0.0) or 1.0),
                leverage=float(params.get("sizing.leverage", 0.0) or 0.0))
            return float(derive(c).liq_distance_pct)
        except Exception:
            logger.warning("算爆仓距离失败", exc_info=True)
            return 0.0

    def _warn_if_stop_unreachable(self, side: str, entry: float,
                                  stop: float) -> bool:
        """止损是否落在爆仓价之外（= 永远不会触发）。是则告警并返回 True。

        这就是 `position_guard.py:440` 那条不变量
        「止损必须落在爆仓价的安全一侧，否则止损永远不会先触发」——
        它早就写好了，但引擎从来没接（`check_invariants` 零调用）。
        这里至少先把它变成**可见的告警**，不让假保护静默存在。
        """
        liq_pct = self._liq_distance_pct()
        if liq_pct <= 0 or entry <= 0 or stop <= 0:
            return False
        long_side = norm_side(side) == "long"
        # 止损距离与爆仓距离都取绝对值比较，多空共用一套
        stop_pct = abs(entry - stop) / entry * 100.0
        if stop_pct <= liq_pct + 1e-9:
            return False
        msg = ("%s止损 %.4f 距入场 %.3f%%，而爆仓距离只有 %.3f%% —— "
               "这个止损永远不会触发（价格先爆仓）。止损位是假的保护"
               % ("多单" if long_side else "空单", stop, stop_pct, liq_pct))
        logger.critical(msg)
        try:
            self.db.log_risk("stop_beyond_liquidation", msg[:300])
        except Exception:
            pass
        return True

    # ---------------- 生命周期 ----------------
    def _restore_close_fail_count(self) -> None:
        """把平仓连续失败次数从 Guard 读回引擎（第 128 轮）。

        这个计数器有两份副本：

            engine._close_fail_count    引擎自己的，决定退避 3/6/12…/300 秒
            Guard.st.close_fail_streak  第 127 轮落库的，决定能不能开新仓

        而 _sync_close_fail_streak() 是【单向】的 engine -> Guard。
        _close() 清计数走的是「本地置 0 再同步」，
        所以没有任何一条路能把库里的值读回引擎。

        重启之后：Guard 恢复了 6（闸锁着），引擎是 0。两份副本当场不一致。
        后果一：退避从「已经退到 300 秒」掉回「3, 6, 12…」，
                每次重启都把重试频率打回最激进档。
        后果二更隐蔽：引擎以为自己清白，成功平一次仓就 sync(0)，
                把 Guard 那条闸解除了——而库里记着的 6 次失败是真发生过的。

        改法就一句：启动时让引擎【采纳】Guard 的值。
        这样两份副本只可能通过这个方向汇合，不会再各说各话。

        为什么【不】恢复 _close_retry_ts：
        退避是为了「别在交易所抽风时把自己打到封禁」。
        新进程起来时那次抽风可能已经过去了，立刻试一次是对的——
        平仓方向本来就该更积极。这里只恢复计数，不恢复退避时点。
        """
        if self.guard is None:
            return
        try:
            streak = int(getattr(self.guard.st, "close_fail_streak", 0) or 0)
        except Exception:
            logger.warning("读回平仓失败计数失败，按 0 处理", exc_info=True)
            return
        if streak > 0:
            self._close_fail_count = streak
            logger.warning("已从 Guard 恢复平仓连续失败计数 %d 次（退避档位随之接上）",
                           streak)

    def _set_block_bar(self, bar_t: int) -> None:
        """把「本根 4h 已熔断出局」记到库里（第 126 轮）。

        为什么要落库：这是唯一挡住"止损 -> 重启 -> 立刻补回 -> 再止损"
        死循环的东西。放在内存里等于它的有效期只到下一次重启为止，
        而重启最可能发生在行情剧烈波动时——正是这个闸刚被设上的时刻。

        ★ 写和清走同一个方法：新的一根 4h 到了就把旧值清成 0。
          两处各写各的，就会出现只锁不放（第 116/117/123 轮的教训）。
        """
        self._trend_block_bar = int(bar_t or 0)
        db = getattr(self, "db", None)
        if db is None:
            return
        try:
            db.save_block_bar(self._trend_block_bar)
        except Exception:
            logger.error("熔断出局标记落库失败", exc_info=True)

    def _restore_block_bar(self) -> None:
        """启动时把「本根 4h 已熔断出局」读回来（第 126 轮）。

        读不到就保持 0（= 没被拦住），并【明确记日志】——
        静默地退回旧行为，正是本轮这个缺陷最初的成因。
        """
        db = getattr(self, "db", None)
        if db is None:
            return
        try:
            v = int(db.load_block_bar() or 0)
        except Exception:
            logger.warning("读回熔断出局标记失败，按未拦住处理", exc_info=True)
            return
        if v > 0:
            self._trend_block_bar = v
            logger.warning("已从库恢复「本根 4h 已熔断出局」标记 t=%s", v)

    def attach(self, account=None) -> None:
        """挂上主循环。`account` 是账户镜像（None = 没有账户视角）。"""
        self.account = account
        self.feed.bar_hooks.append(self._on_bar_sync)
        # 熔断出局标记必须【在恢复持仓之前】读回来：
        # 恢复持仓后会走 reconcile_live 接管/平账，那些路径不看这个标记，
        # 但紧接着的第一根 3s 就会判入场——中间没有别的机会再补读。
        self._restore_block_bar()
        # 平仓失败计数有两份副本（engine 的和 Guard 的），第 127 轮只落了
        # Guard 那份。这里让引擎启动时【采纳】Guard 的值，两份才不会再各说各话。
        self._restore_close_fail_count()
        # ★ 重启恢复：两个来源都要恢复（2026-11-24 拆仓）。
        #
        #   以前只恢复 `open_trade()`（`ORDER BY id DESC LIMIT 1`）那一行。
        #   现在账上可能同时开着「系统仓」和「接管的人工仓」，只取最新一行
        #   必然丢掉其中一个来源 —— 而丢哪个取决于 id 顺序，等于让重启随机
        #   改变归属。所以这里取**全部**未平仓记录，按 open_reason 分别归位。
        #
        # ★★ 2026-12-02：**同一来源的多行必须合并，不能只留一行**。
        #
        #   `trades` 一行 = 一个 lot（BOOK-1）。一笔仓本来就对应多行：
        #   加仓、分批接管、部分平仓各写一行。原来「只保留最新一笔、其余
        #   直接丢掉」造成的不是「少恢复一点」，而是**永久累积的偏离**：
        #
        #     本地账丢掉一部分 → 小于真实持仓
        #     → 紧接着对账把少掉的当「外来成交」再接管一次 → 又写一行
        #     → 而那一行描述的正是刚被丢掉的那笔量
        #
        #   生产实测（12-02 三次重启后）：未平仓 4 行合计 0.080，
        #   交易所 0.050，其中 #65/#67 是同一笔成交被记了两次。每重启一次
        #   就多记一份，0.05 → 0.065 → 0.08 → 下次 0.115。
        #
        #   ★ 为什么合并出「本地 > 交易所」是安全的：不在恢复阶段去猜
        #     「哪几行是重复的」（只有交易所知道真实持仓），而是如实汇总，
        #     让接下来第一轮对账走既有的「交易所比本地账少」路径
        #     （裁决 A，`_align_manual_shrink`）按真实成交把多出来的部分平掉。
        try:
            _open_rows = self.db.open_trades(limit=_RESTORE_OPEN_LIMIT)
        except AttributeError:            # 测试替身/旧库没有复数接口
            _r0 = self.db.open_trade()
            _open_rows = [_r0] if _r0 else []
        _adopt_rows, _sys_rows = [], []
        for _row in _open_rows:
            if str(_row.get("open_reason") or "").strip() == ADOPT_REASON:
                _adopt_rows.append(_row)
            else:
                _sys_rows.append(_row)
        self.adopted_pos = self._merge_open_rows(_adopt_rows, adopted=True)
        if self.adopted_pos:
            logger.warning("恢复【接管的人工仓】: %s", self.adopted_pos)
        self.pos = self._merge_open_rows(_sys_rows, adopted=False)
        if self.pos:
            logger.info("恢复未平仓持仓: %s", self.pos)
        # ★ 2026-12-02：接管仓一恢复就桥接一次用户真实止损。
        #   数据在 `working_orders` 表里（已经落库），**不需要等交易所**，
        #   所以这一步是零成本的。不这么做的话，第一轮的 I3 只能说
        #   「1R 无法确定」—— 而那是一个本来就可以算出来的数。
        if self.adopted_pos:
            try:
                self._bridge_real_stop()
            except Exception:                          # noqa: BLE001
                logger.warning("重启后桥接用户止损失败（不影响持仓恢复）",
                               exc_info=True)
        # ★ 2026-12-07：这里**故意不清零**平仓失败计数。
        #   启动时只做「采纳 Guard 的值」（_restore_close_fail_count），
        #   不做「判断这条闸该不该锁着」—— 那一刻还没有对过账，
        #   我们并不知道交易所侧到底有没有仓。真正的判据（有没有仓）
        #   交给 _step 的每轮自检去下结论，那里有实盘真相。

    def _merge_open_rows(self, rows: list, adopted: bool) -> Optional[dict]:
        """把**同一来源**的多笔未平仓行合并成一个持仓槽（按 lots 全量）。

        `rows` 来自 `db.open_trades()`，**按 id 倒序**（最新在前）。

        ★ 为什么按「如实汇总」而不是「去重」：本地账的职责是记录我们
          认为发生过的事；真实持仓只有一个权威来源 —— 交易所，而它由
          `_reconcile_positions()` 负责比对。在这里猜哪几行重复，等于
          用本地数据去否定本地数据，猜错的方向（少算）会让对账又接管一次、
          越滚越多。反过来多算会被「交易所比本地少」那条既有路径平掉。
        """
        if not rows:
            return None
        built = [self._pos_from_row(r) for r in rows]
        sides = {str(b.get("side") or "") for b in built}
        if len(sides) > 1:
            # 本地账只能有一个方向（反向的那笔由对账去关）。真到这一步
            # 说明库里躺着互相抵消的两笔，**不能**合并（合并会把两边
            # 加在一起凭空造出一个更大的仓）。
            logger.error("恢复时发现同源持仓方向相反（%s），只保留最新一笔：id=%s",
                         sorted(sides), rows[0].get("id"))
            return built[0]
        lots = []
        for b in built:
            lots.extend(self._lots_of(b))
        total = sum(float(l["qty"]) for l in lots)
        if total <= 0:
            return None
        entry = (sum(float(l["qty"]) * float(l["entry"]) for l in lots)
                 / total)
        newest = built[0]                 # open_trades 按 id 倒序
        pos = dict(newest)
        pos.update({
            "qty": total,
            "entry": entry,
            "fee": sum(float(l["fee"]) for l in lots),
            "lots": lots,
            # 建仓时间取**最早**那一腿：持仓时长、bars 都该从第一腿算起。
            "entry_ts": min(int(l["ts"] or 0) for l in lots),
            # 止损/目标/最长持仓取**最新**那一行的：它们表达的是「当前
            # 这层管理意愿」，不是历史某腿的属性。
            "stop": newest.get("stop"),
            "target": newest.get("target"),
            "max_hold_bars": newest.get("max_hold_bars"),
            "trade_id": newest.get("trade_id"),
            # ★ 2026-12-08（闭环补）：多行聚合时账本也要合并 —— 否则
            #   重启后从多笔仓恢复，账本只剩最后一行的，前面几笔会被当成
            #   「没记过」再追加一次。
            "thesis_qty": {
                str(b.get("thesis_id")): float(b.get("qty") or 0.0)
                for b in built if str(b.get("thesis_id") or "")},
            "best": entry,
            "worst": entry,
        })
        pos["bars"] = max(0, int((int(time.time() * 1000)
                                  - int(pos["entry_ts"] or 0)) / 3000))
        if len(rows) > 1:
            logger.warning(
                "恢复时合并了 %d 笔同源持仓（%s）：合计 %.6f，均价 %.2f",
                len(rows), "接管仓" if adopted else "系统仓",
                total, entry)
        return pos

    def _pos_from_row(self, open_trade: dict) -> dict:
        """把 `trades` 的一行还原成引擎内存里的持仓 dict。

        ★ 提成独立函数是必须的：`attach()`（重启恢复）和
          `_reconcile_positions()`（接管/平账）都要按同一套字段构造仓位。
          以前这段构造逻辑只散落在 attach() 里，谁再写一份就又是一次
          「同一件事两个来源」。
        """
        entry = float(open_trade.get("entry_price") or 0.0)
        stop = float(open_trade.get("stop_price") or 0.0)
        # 2026-12-08：只在有值时才算「这条账归属哪条 thesis」，
        # 空串一律当未知（老数据/非挂单策略），不猜。
        _tid_row = str(open_trade.get("thesis_id") or "")
        # 这一行是「对账接管的人工仓」吗？决定缺止损时用哪个口径重算：
        # 人工仓没有策略依据 -> 用爆仓距离推导的安全止损；
        # 策略仓 -> 仍用已回测的 trend_stop_pct。
        _is_adopted_row = (str(open_trade.get("open_reason") or "").strip()
                           == ADOPT_REASON)
        if stop <= 0 and _is_adopted_row:
            # ★★ 2026-12-02 裁决 C：接管仓的止损**归用户**，系统不派生。
            #
            #   以前这里照样调 `_fallback_stop(adopted=True)` 推一个出来，
            #   然后 `_sync_adopted_stop_order`（L10031）一句
            #   `if stop > 0: pos["stop"] = 0.0` 把它原地清零 ——
            #   推导出来只为了丢掉，中间白白打两条 CRITICAL
            #   「人工仓无止损价，按爆仓距离推导的 1.618%重算为 58686.7」
            #   （生产每次重启 2 条，一行 lot 一条）。
            #
            #   为什么这不只是噪声：`stop=0` 在**这里**表达的是裁决 C 的
            #   正常状态（止损不由系统管），而不是「数据脏了」。用 CRITICAL
            #   描述正常状态，代价是这条日志再也提示不了真正的缺失 ——
            #   同一个教训在这个仓库已经吃过三次（arming 埋点、
            #   `pending_armed_without_sub_anchor`、I3 的 risk=None）。
            #
            #   安全吗：更安全。`stop=0` 会让 `position_guard` 走 `_no_stop`
            #   分流（裁决 C 要的就是这个），而不是让一个马上要被清掉的
            #   假止损先骗过一轮决策。
            logger.debug("[恢复] 接管仓无系统侧止损（裁决 C：止损由用户管理）")
        elif stop <= 0:
            # 止损价绝不能是 0。0 的含义是"价格跌到 0 才止损"，
            # 等于这道保护静默消失，仓位会一直挂到跌破 SMA 才出场。
            # 脏数据（早期 bug 遗留、人工插入）真的会出现这一列是 NULL 的情况，
            # 事故 2 只修了 reconcile_live 的接管路径，attach() 这条被漏掉了。
            stop = self._fallback_stop(open_trade.get("side"), entry,
                                       adopted=False)
        if stop > 0:
            # 恢复出来的止损也要过一遍「是否还在爆仓之内」的检查：
            # 库里可能躺着一条 22 倍杠杆下永远触发不了的止损。
            self._warn_if_stop_unreachable(open_trade.get("side"), entry, stop)
        return {
            "side": open_trade["side"],
            "qty": open_trade["qty"],
            "entry": open_trade.get("entry_price"),
            "stop": stop,
            "target": open_trade.get("target_price") or 0.0,
            "entry_ts": open_trade.get("entry_ts"),
            # ★ 2026-12-14：形态归属必须从账本带回来。公共止盈豁免与连亏阈值
            #   都按 kind 查，而 pos 每次重启/每 5 分钟从这里重建 —— 不带走就会
            #   静默失忆（同一笔仓重启前后被两套规则管理）。
            "kind": str(open_trade.get("kind") or ""),
            # 按时间推算已走过的 3s 根数，避免重启把超时计时清零
            "bars": max(0, int((int(time.time() * 1000)
                                - int(open_trade.get("entry_ts") or 0)) / 3000)),
            "best": entry,
            "worst": entry,
            "trade_id": open_trade.get("id"),
            # 必须用开仓时记录的值，不能用默认值：
            # 2026-11-01 事故 —— 一笔按 18 小时设计的单在重启后被当成 600 根(30分钟)强平，
            # 其间它本来还在正常轨道上。
            "max_hold_bars": int(open_trade.get("max_hold_bars") or 10 ** 9),
            "open_reason": open_trade.get("open_reason") or "",
            # ★ B2（2026-11-27 审查发现）：来源必须跟着持仓对象一起恢复。
            #   这一行原来缺 origin，于是重启后持仓里没有它，
            #   「部分减仓重记」那条路径（`pos.get("origin") or ""`）写出来
            #   就是空串 → 看板又按 open_reason 猜来源 → 系统仓显示成「接管」。
            #   正好落在我们最关心的接管仓上（它们本来就 open_reason=接管）。
            "origin": (open_trade.get("origin") or ""),
            # 必须带出来源的 paper 标记。
            # reconcile_live() 关闭遗留持仓时要按它记账，以前那里写死 paper: 0，
            # 于是纸面仓被记成真实交易，纸面/实盘两本账当场串掉。
            "paper": int(open_trade.get("paper") or 0),
            # 开仓手续费必须带回来。
            # 2026-11-02 实测缺陷：这里以前没有 fee，于是
            #   _close 里 fee_total = p.get("fee", 0.0) + fill.fee
            # 把开仓费算成 0，记录的 pnl_net 只减了平仓费。
            # 线上 4 笔剥头皮仓的缺口 7.77U 正是这么来的：
            # 逐笔核对，每笔少的钱恰好等于它的开仓手续费。
            # 危险之处在于方向——漏记成本永远是让亏损看起来更小，
            # 也就是让策略看起来更赚钱，这会把纸面样本的证据价值直接毁掉。
            "fee": float(open_trade.get("fee") or 0.0),
            # ★ BOOK-1：分笔结算的载体。库里一行 = 一个 lot
            #   （它的 entry_price 就是那笔成交的价）。加仓时往后追加。
            #   不从这里带上，重启后的仓就会退化成"整笔一个 lot"，
            #   于是又会把两笔不同价的成交压成均价 —— 正是 id=33 那个 bug。
            "lots": [{"qty": abs(float(open_trade.get("qty") or 0.0)),
                      "entry": float(open_trade.get("entry_price") or 0.0),
                      "ts": int(open_trade.get("entry_ts") or 0),
                      "fee": abs(float(open_trade.get("fee") or 0.0)),
                      # ★ 库里那一行的 id：平仓时要靠它精确 UPDATE。
                      #   不带的话同一毫秒的两行会被写成同一行（BOOK-1 的
                      #   那个 bug），重启后剩下那行还是 open → 又接管一次。
                      "id": open_trade.get("id")}],
            # ★★★ 2026-12-08（修复 1b）：把 thesis 归属从账里带出来。
            #
            #   这是整条因果链的断点：落账时把 thesis_id 写进了 pos，但 pos
            #   每 5 分钟被这里重建一次，重建的字典里没有这个字段 →
            #   _thesis_in_pos() 判「没记过」→ 同一笔成交被重新落账 →
            #   _push_lot 追加一整腿 → pos qty 膨胀（0.02→0.18→0.26）。
            #   而 DB 里那一行始终正确（fill_key 唯一索引挡住了重复 INSERT），
            #   所以是「库对、内存错」。
            "thesis_id": _tid_row,
            # ★★★ 2026-12-08（闭环补）：账本必须跟着重建一起生成。
            #
            #   修复 2 用 pos["thesis_qty"] 记「这条 thesis 已经落账多少」。
            #   如果重建时不播种，账本从空字典开始 → _prev = 0 →
            #   _add = book_qty - 0 = 全量 → 又追加一整腿，膨胀复发。
            #   也就是说：守卫失效时（老数据 thesis_id 为空），修复 2 的第二道
            #   保险会因为账本丢失而失效。
            #
            #   重建出来的 pos 本身就**恰好**装着这条 thesis 的量，所以账本初值
            #   就该是它。没有 thesis_id 的老行给空字典（无从记账，也不瞎记）。
            "thesis_qty": ({_tid_row: abs(float(open_trade.get("qty") or 0.0))}
                           if _tid_row else {}),
        }

    # ------------------------------------------------------------------
    # ★★ BOOK-1：分笔结算（2026-11-25 生产事故）
    # ------------------------------------------------------------------
    #
    #   事故现场（trades 表 id=33）：
    #       qty=0.02  entry_price=58437  exit_price=57454.60
    #       pnl_gross=-12.048
    #   而真实成交是 0.01@58437（我方挂单）+ 0.01@57677（用户手工加仓），
    #   均价 58057。(-12.048) = (57454.60 - 58057) × 0.02 —— 也就是说
    #   **盈亏算对了、entry_price 记错了**，同一行内部自相矛盾。
    #
    #   根因不是算错，是**记账粒度错了**：一行 trade 代表整笔仓，
    #   但整笔仓由多笔不同价的成交拼成。`close_trade` 的 UPDATE 只按
    #   (entry_ts, side) 匹配一行，于是 sold_qty=0.02 全砸在第一腿那行上，
    #   而那行的 entry_price 只是第一腿的价。
    #   同时 `_reconcile_positions` 加仓时又写了第二条行（id=34, 57677），
    #   于是同一笔仓在库里出现两次：一次是"0.02 @ 58437"（假），
    #   一次是"0.01 @ 57677"（真但没参与结算）。
    #
    #   修法：**一个 lot 一行**。lot = 一次成交（我方挂单成交、用户手工加仓、
    #   部分减仓后的剩余）。持仓槽里带 `lots` 列表，平仓时按 lot 分别
    #   UPDATE 各自那行 —— 每行的 entry_price 永远是它自己那笔成交的价，
    #   qty 永远是它自己的量，`pnl_gross == (exit - entry) * qty * dir`
    #   这条不变量逐行成立。
    #
    #   为什么不是"把 entry_price 也写进 SET"：
    #   那是把两笔不同价的成交硬压成一个均价，R 倍数（按 entry 算）
    #   仍然是错的，而且丢掉了"哪一腿赚、哪一腿亏"这个唯一能回答
    #   「加仓到底对不对」的证据。

    @staticmethod
    def _lots_of(pos: dict) -> list:
        """取持仓槽的 lot 列表；老数据没有 `lots` 就按整笔当一个 lot。

        ★ `id` 必须原样透传（2026-12-02）：它是**库里那一行的 id**，
          平仓时要拿它去精确 UPDATE。丢了这个键，`trade_close` 只能退回
          `(entry_ts, side)` 模糊匹配，而「同一毫秒被接管的两笔成交」
          entry_ts 完全相同 —— 第二腿的平仓数据会盖到第一腿那行上，
          于是又造出一行「qty 与 entry 不自洽」的脏数据（id=33 那个 bug）。
          只在有时才带上，避免老测试里逐键比对 lot 的地方全部要改。
        """
        lots = pos.get("lots")
        out = []
        if isinstance(lots, (list, tuple)):
            for l in lots:
                try:
                    q = float(l.get("qty") or 0.0)
                except Exception:
                    continue
                if q > 0:
                    _lot = {
                        "qty": q,
                        "entry": float(l.get("entry") or 0.0),
                        "ts": int(l.get("ts") or pos.get("entry_ts") or 0),
                        "fee": abs(float(l.get("fee") or 0.0)),
                    }
                    if l.get("id"):
                        _lot["id"] = int(l["id"])
                    out.append(_lot)
        if out:
            return out
        return [{
            "qty": abs(float(pos.get("qty") or 0.0)),
            "entry": float(pos.get("entry") or 0.0),
            "ts": int(pos.get("entry_ts") or 0),
            "fee": abs(float(pos.get("fee") or 0.0)),
        }]

    @staticmethod
    def _push_lot(pos: dict, qty: float, entry: float, ts: int,
                  fee: float = 0.0) -> None:
        """往持仓槽追加一个 lot，并保持 `qty`/`entry`/`fee` 是 lot 的汇总。

        不变量：`pos["qty"] == Σ lot.qty`，`pos["entry"]` 是按量加权的均价，
        `pos["fee"] == Σ lot.fee`。任何一个不成立，平仓就会算出
        「量对了、价错了」或者反过来 —— 也就是 id=33 那一行。
        """
        if qty <= 0:
            return
        lots = pos.get("lots")
        if not isinstance(lots, list):
            # 老槽没有 lots：先把现有的整笔仓补成一个 lot，再追加新的。
            lots = DecisionEngine._lots_of(pos)
            pos["lots"] = lots
        lots.append({"qty": abs(qty), "entry": float(entry),
                     "ts": int(ts), "fee": abs(float(fee or 0.0))})
        tq = sum(float(l["qty"]) for l in lots)
        pos["qty"] = tq
        pos["entry"] = (sum(float(l["qty"]) * float(l["entry"]) for l in lots) / tq
                        if tq > 0 else float(entry))
        pos["fee"] = sum(float(l["fee"]) for l in lots)

    def _settle_close(self, pos: dict, sold_qty: float, exit_price: float,
                      fill_fee: float, close_reason: str,
                      exit_ts: int = 0, mfe_mae: bool = True,
                      symbol: str = "", paper: int = 0,
                      strategy: str = "",
                      mfe_override: Optional[float] = None,
                      mae_override: Optional[float] = None) -> tuple:
        """按 lot 结算本次平仓，返回 (毛, 费, 净) 汇总。

        每一腿写成**独立的一行** `trades`：entry_price 是它自己的成交价、
        qty 是它自己的量。汇总值与 `close_booking()` 完全一致
        （均价 × 总量），所以盈亏口径没变，变的只是可追溯性。

        部分平仓（`sold_qty` 小于持仓）时按 FIFO 消耗 lot，
        并把没消耗掉的 lot 留在 `pos["lots"]` 里 —— 下一腿接着用。

        `exit_price` 传 0/None 表示**平仓价未知**（对账发现交易所已无此仓、
        又查不到我方平仓单的成交价）。此时：exit_price 写 **0**（**不再**用
        入场价占位，见 2026-12-09 trades#129 事故）、盈亏列写 **NULL**、
        close_reason 前置「出场价未知·盈亏未计」。绝不编一个价出来。

        这条路径以前只关一行，剩下的腿会永远开着，重启后变成
        "库里有仓、交易所没有"的幽灵仓。
        """
        side = str(pos.get("side") or "long")
        d = 1 if side.lower() == "long" else -1
        lots = self._lots_of(pos)
        total = sum(float(l["qty"]) for l in lots)
        if total <= 0 or sold_qty <= 0:
            return 0.0, 0.0, 0.0
        # FIFO 分配：本次卖出量从最早的 lot 开始消耗
        left = float(min(sold_qty, total))
        # ★ 平仓费按**实际消耗掉的量**摊，不能按 `sold_qty` 摊：
        #   现货卖出会被 step 取整、也可能出现"卖出量比账上的量多一点"的粉尘，
        #   两者不等时按 sold_qty 摊会分摊不完（费少记）或摊过头（费多记）。
        #   这一步的总额必须与 close_booking 逐分对上，否则每笔都比对一次告警。
        consumed = left
        plan = []
        for l in lots:
            if left <= 1e-12:
                plan.append({"lot": l, "q": 0.0})
                continue
            q = min(float(l["qty"]), left)
            left -= q
            plan.append({"lot": l, "q": q})

        exit_ts = int(exit_ts or (time.time() * 1000))
        # ★★ 2026-12-09：价未知的平仓行必须在 close_reason 上**前置**标记。
        #   标记放前面是因为这一列会被 [:200] 截断 —— 写在尾巴上的说明
        #   会被真正的理由挤掉，最后又变成"一句话都看不出来"。
        _reason_txt = str(close_reason or "")
        if not bool(exit_price):
            _reason_txt = ("【出场价未知·盈亏未计，仅记录手续费】%s"
                           % _reason_txt)[:200]
        else:
            _reason_txt = _reason_txt[:200]
        best = float(pos.get("best") or pos.get("entry") or 0.0)
        worst = float(pos.get("worst") or pos.get("entry") or 0.0)
        g_tot = f_tot = n_tot = 0.0
        keep = []
        for item in plan:
            l, q = item["lot"], item["q"]
            if q > 1e-12:
                # ★★ 2026-12-09：平仓价未知（0/None）时**不许把入场价写进
                #   exit_price**，也不许把盈亏算成一个可信的数字。
                #
                #   事故（12-09 trades#129，15m反包K 做空 0.022）：
                #     真实  入场 46291.50（01:00:11）/ 出场 46567.70（01:24:14）
                #            realizedPnl -6.0764 + 费 1.0214 → 真亏 -7.10U
                #     账本  exit_price=46287.79（= 入场价）、pnl_net=-0.5092
                #            （只有手续费），close_reason 还写着"按入场价占位"。
                #   于是 6.6U 的真实亏损在账面上消失了，而任何按 exit_price
                #   复盘的人都会读到一条**看起来像真平仓价**的假价格。
                #
                #   现在的口径（三条同时成立）：
                #     ① exit_price 写 **0**（= 价未知，不伪装成价）
                #     ② pnl_gross / pnl_net 写 **NULL**（没有数字，不是"打平"）
                #     ③ close_reason 前置标记，一眼看出"这笔没结算"
                #   手续费是**真的花了**，照记（fee 列），不因为价未知就丢掉。
                _known = bool(exit_price)
                _px = float(exit_price) if _known else 0.0
                # 开仓费按这一腿自己承担的部分摊（部分平仓时按比例）
                _of = float(l["fee"]) * (q / float(l["qty"])) \
                    if float(l["qty"]) > 0 else 0.0
                # 平仓费按实际卖出量摊
                _cf = abs(float(fill_fee or 0.0)) * (q / consumed) \
                    if consumed > 0 else 0.0
                g = (_px - float(l["entry"])) * q * d if _known else 0.0
                f = _of + _cf
                n = (g - f) if _known else 0.0
                g_tot += g
                f_tot += f
                n_tot += n
                _mfe = (_mae) = 0.0
                if mfe_override is not None and mae_override is not None:
                    # ★ ERM-A3：调用方已经按 1m 行情算好了（重启也不丢），
                    #   直接用它，不再依赖内存里的 best/worst。
                    _mfe = round(float(mfe_override), 6)
                    _mae = round(float(mae_override), 6)
                elif mfe_mae:
                    _mfe = round((best - float(l["entry"])) * d, 6)
                    _mae = round((worst - float(l["entry"])) * d, 6)
                try:
                    self.db.close_trade({
                        "symbol": symbol or self.tcfg.symbol, "side": side,
                        "qty": q, "entry_ts": int(l["ts"]),
                        "entry_price": float(l["entry"]),
                        # ★ 库里那一行的 id（有就带上）：BOOK-1 之后一笔仓在
                        #   库里是多行，而「同一毫秒被接管的两笔成交」的
                        #   entry_ts 完全相同。只给 (entry_ts, side) 的话
                        #   `trade_close` 会把第二腿的数据盖到第一腿那行上，
                        #   剩下那行还是 open → 重启后又被接管一次，账越滚越多。
                        "id": l.get("id"),
                        "exit_ts": exit_ts, "exit_price": _px,
                        # ★ 这个价是**真的成交价**，还是「价未知按入场价占位」？
                        #   以前只写在 close_reason 的自由文本里，
                        #   于是 #76 那种行（盈亏被强行记成 0）在统计里
                        #   和真打平长得一模一样。结构化一列才筛得出来。
                        "exit_price_known": 1 if _known else 0,
                        "stop_price": pos.get("stop"),
                        "target_price": pos.get("target"),
                        # ★★ 2026-12-09：价未知时盈亏列写 **None**（NULL），
                        #   不写 0、不写 -fee。0 会被读成"打平"，-fee 会被读成
                        #   "小亏一点"—— 两者都是**看起来可信的假数字**，而
                        #   12-09 那笔真亏 -7.10U 正是这么变成 -0.51U 的。
                        #   NULL 在 SQL 里 SUM/AVG 直接跳过，语义就是"没有结论"。
                        "pnl_gross": (round(g, 6) if _known else None),
                        "fee": round(f, 6),
                        "pnl_net": (round(n, 6) if _known else None),
                        "mfe": _mfe, "mae": _mae,
                        "open_reason": str(pos.get("open_reason") or "")[:300],
                        "close_reason": _reason_txt,
                        "paper": int(paper), "strategy": strategy,
                    })
                except Exception as e:                # noqa: BLE001
                    logger.error("[结算] 第 %.6f@%.2f 这一腿关账失败：%s",
                                 q, l["entry"], e, exc_info=True)
                    try:
                        self.db.log_risk("close_lot_book_failed",
                                         "qty=%.6f entry=%.2f: %s"
                                         % (q, l["entry"], str(e)[:180]))
                    except Exception:
                        pass
                rest = float(l["qty"]) - q
                if rest > 1e-12:
                    keep.append(dict(l, qty=rest,
                                     fee=float(l["fee"]) - _of))
            else:
                keep.append(l)
        # 把没结算掉的 lot 留在槽里（部分平仓继续持有）
        if keep:
            pos["lots"] = keep
            pos["qty"] = sum(float(l["qty"]) for l in keep)
            pos["fee"] = sum(float(l["fee"]) for l in keep)
        else:
            pos.pop("lots", None)
            # ★★ B-2（2026-11-29）：整笔平完 → 回写 thesis 终态。
            #   只在 keep 为空（= 全平）时写：部分平仓还没结束，
            #   提前写终态会让后面剩下的腿失去归属。
            #
            #   为什么写成 `DecisionEngine._book_thesis_exit(self, ...)`
            #   而不是 `self._book_thesis_exit(...)`：`_settle_close` 在
            #   十几个测试里被绑到 SimpleNamespace 桩上跑（那些桩按方法名
            #   逐个绑定），实例上没有这个方法。显式传 self 既能保证跑到
            #   **产品真实现**（不是桩的空壳），又不用让每个桩都再绑一次。
            DecisionEngine._book_thesis_exit(
                self, pos, exit_price, exit_ts, close_reason, n_tot,
                int(paper))
        return g_tot, f_tot, n_tot

    def _book_thesis_exit(self, pos: dict, exit_price: float, exit_ts: int,
                          close_reason: str, net_pnl: float = 0.0,
                          paper: int = 0) -> None:
        """把「这笔仓被平掉了」回写到它对应的 thesis 终态。

        为什么必须有这条线（B-2，2026-11-29）：

          挂单仓的真正止损执行者是**交易所地板单 `AI-SLP-<entry_ts>`**
          （`_maintain_system_protection` 每 3 秒维护一次）。它成交后代码走
          `_settle_close` + `self.pos = None`，**全程不碰 `pending_theses`**：

            · `filled_ts` 恒 0 —— `_pending_book_fill` 从来没有调过 `set_fill`
            · `exit_ts / exit_price / net_r` 恒 0 —— 只有 `_pending_close`
              会写，而它只在「状态机自己决定平仓」时执行；止损被地板单
              打掉这条路径根本不经过状态机

          生产库实测：33 条 thesis 里 **32 条 filled_ts=0**；19 条已平仓里
          **18 条 net_r=0**。而缺口**恰好落在亏损单上**（亏损单才是止损
          出场的），所以样本是**方向性偏乐观**的 —— 这正是「结论可能对、
          数字一定错」的那类缺陷：只要有人拿 net_r 去算胜率/期望，得到的
          是剔除了亏损的样本。

        ★ 为什么用 `pos["thesis_id"]` 而不是反推 `AI-SLP-<entry_ts>`：
          地板单只带 entry_ts，拿它去反查要匹配时间戳，而 `bar_ts` 列会
          被状态机推进覆盖（见 `_pending_plan_ts` 的注释）。仓位对象上
          本来就有 `thesis_id`（`_pending_book_fill` 落账时写的 OWN-1
          归属标记），用现成的，不新造一条容易错位的映射。
        """
        tid = str(pos.get("thesis_id") or "")
        if not tid:
            return                      # 接管仓 / 人工仓：没有对应 thesis
        try:
            row = self.pending.get(tid)
            if not row:
                return
            # ★ PRICED-1：`priced` 的判定只有一个来源（见该函数注释）。
            from .pending_thesis_store import is_priced_row as _is_priced
            _entry = float(pos.get("entry") or 0.0)
            _stop = float(pos.get("stop") or 0.0)
            _risk = abs(_entry - _stop)
            _d = -1.0 if norm_side(pos.get("side")) == "short" else 1.0
            # 平仓价未知（对账发现交易所已无仓、又查不到成交价）时：
            # 净 R 记 0，并且 **exit_price 也写 0**（不再用入场价占位，
            # 见下面 PRICED-1 那段）。**绝不编一个价出来**。
            _known = bool(exit_price)
            _px = float(exit_price or 0.0)
            _net_r = round(((_px - _entry) * _d) / _risk, 4) \
                if (_risk > 0 and _known) else 0.0
            _ets = int(exit_ts or time.time() * 1000)
            # ① 成交时刻：缺失时先补。幽灵判定（`filled_ts == 0`）依赖它，
            #    不补的话真实成交在下一根 5m 就会被判成 CANCELLED 幽灵。
            if not float(row.get("filled_ts") or 0):
                self.pending.set_fill(tid, int(pos.get("entry_ts") or _ets),
                                      _entry)
            # ② 终态：已经写过就不覆盖（`_pending_close` 可能先写过，
            #    它的口径更细，不该被这里盖掉）。
            #
            #    ★★ PRICED-1（2026-12-03）：原来这里只判 `exit_ts > 0`，
            #    于是**一次"未定价"的占位写会永久锁死**：
            #    第一个人写进 exit_ts（价未知、priced=0），之后交易所的
            #    成交流水到了、这个函数再被叫进来，第一件事就是 return ——
            #    真实平仓价永远补不上。
            #
            #    这不是假想：B-3 的自愈路径（`_phantom_outcome` 确认成交）
            #    会先写一个「平仓价未知」的终态，之后即使查到流水也没机会了。
            #
            #    所以早退条件改成「**已经定价**才早退」：未定价的行允许被
            #    更权威的事实覆盖（真价永远比占位权威，方向是单向的）。
            if float(row.get("exit_ts") or 0) > 0:
                if _is_priced(row) or not _known:
                    return
                logger.warning(
                    "[挂单] %s 原终态未定价（exit_price=%s），"
                    "现在拿到真实平仓价 %.2f → 覆盖",
                    tid, row.get("exit_price"), float(exit_price or 0.0))
            if _known:
                _row = dict(row)
                _row["state"] = "CLOSED_TP" if _net_r > 0 else "CLOSED_SL"
                _row["note"] = ("%s（平仓回写）"
                                % (close_reason or "平仓"))[:300]
                # upsert 只写 FIELDS+state/note，不碰 exit_*（见 store 实现），
                # 所以先 upsert 再 set_exit 不会互相覆盖。
                self.pending.upsert_thesis(_row)
                _note = _row["note"]
            else:
                # ★★ PRICED-1（2026-12-03）：价未知时**不要**往 exit_price
                #   里写入场价占位。
                #
                #   原来的写法是 `_px = exit_price or _entry`，把入场价
                #   当平仓价写进同一列 —— 于是 `exit_price` 里混着两种东西：
                #   真平仓价，和"看起来像平仓价的入场价"。生产实测 12-01
                #   10:15 那条：exit_price=59640.00 与 order_price 一模一样，
                #   而 note 写着「平仓价未知」。任何拿 exit_price 去复盘
                #   「先盈后止损」路径的人，都会读到一条假的价格。
                #
                #   现在：价未知就写 **0**，并用 `priced=0` 显式标记。
                #   「未定价」从此是一个**可查询的状态**，不是一句中文注释。
                _px = 0.0
                _note = ("%s（平仓价未知，未定价、净R记0）"
                         % (close_reason or "平仓"))[:300]
            self.pending.set_exit(tid, _ets, _px, _net_r, note=_note,
                                  priced=bool(_known))
            logger.warning(
                "[挂单] %s 平仓回写 thesis：%s @ %.2f，净 %+.4fR%s",
                tid, "CLOSED_TP" if _net_r > 0 else
                ("CLOSED_SL" if _known else "未知"), _px, _net_r,
                "" if _known else "（平仓价未知）")
            try:
                self.db.log_risk(
                    "pending_thesis_exit_backfilled",
                    "%s: %s exit=%.4f net_r=%+.4f known=%s"
                    % (tid, close_reason or "", _px, _net_r, _known))
            except Exception:
                pass
        except Exception as e:                      # noqa: BLE001
            # 回写失败只是留痕缺口，不能让平仓本身失败。
            logger.warning("[挂单] %s 回写 thesis 终态失败：%s", tid, e)
            try:
                self.db.log_risk("pending_thesis_exit_book_failed",
                                 "%s: %s" % (tid, str(e)[:180]))
            except Exception:
                pass

    async def _phantom_outcome(self, tid: str) -> tuple:
        """幽灵成交判定前先问交易所：这张单到底是什么下场。

        返回 ``(outcome, why)``：

          ``"phantom"``  确认是幽灵（单从未存在过 / 已撤 / 已过期）→ 可终结
          ``"filled"``   交易所说**已成交** → 真实成交，必须回填，不许终结
          ``"unknown"``  查不了 / 仍挂着 / 状态不认识 → **本轮不动**

        ★ 为什么要分这三种而不是一个布尔（2026-11-29 B-3）：

          原来的判据是「`filled_ts=0` + 无仓」，它假设「没写成交时刻」
          就一定是**假**成交。可真实成交同样会缺这个字段 —— 因为写它的
          `set_fill()` 当时**零调用**（B-1 才接上）。于是真实成交被
          判成 CANCELLED，盈亏被抹掉，而缺口恰好落在亏损单上
          （止损是地板单打的），样本因此方向性偏乐观。

          「查不了」绝不能等同于「是幽灵」：那等于网络一抖就把真实
          成交判死，而且是**不可逆**的留痕损伤。宁可留一轮让人看见。
        """
        qfn = getattr(self.ex, "query_order", None)
        if qfn is None:
            # 纸面/极简执行器没有查单能力：沿用旧判据（与改动前一致，
            # 不因为这次修复而改变纸面行为）。
            return "phantom", "执行器不支持查单，沿用旧判据"
        try:
            qo = await qfn(client_id=pending_client_id(tid))
        except Exception as e:                      # noqa: BLE001
            return "unknown", "查单失败：%s" % str(e)[:100]
        if qo is None:
            return "phantom", "交易所查不到这张单"
        if bool(getattr(qo, "working", False)):
            return "unknown", "订单仍在挂着"
        _st = str(getattr(qo, "status", "") or "").upper()
        if _st in ("CANCELED", "CANCELLED", "EXPIRED", "REJECTED"):
            return "phantom", "订单状态 %s" % _st
        try:
            _fq = abs(float(getattr(qo, "filled_qty", 0) or 0.0))
        except (TypeError, ValueError):
            _fq = 0.0
        if _st == "FILLED" or _fq > 0:
            return "filled", "订单已成交 %s %.6f" % (_st or "FILLED", _fq)
        return "unknown", "订单状态不认识：%r" % _st

    # ------------------------------------------------------------------
    # 挂单成交的四个判据（2026-12-01 从 `_step_pending` 里抽出来）
    #
    # 为什么抽成方法而不是内联：这四个判据都是「把两条事实对照」的规则，
    # 内联在一个 400 行的分支里就只能靠变异测试守；抽出来之后，
    # 每条规则都能被单独喂**反例**（见 tests/test_pending_ghost_fill_loop.py）。
    # 本项目反复付代价的形状就是「判据写对了，但反例从来没被喂过」。
    async def _cost_basis_from_trades(self, ex_qty: float) -> float:
        """用真实成交记录推算持仓成本。拿不到或不自洽时返回 0。

        为什么要求"自洽"：成交历史可能被 limit 截断，也可能是别人手工买的、
        或者币是转进来的。只有回放出来的净持仓和交易所余额对得上，
        这个成本才可信；对不上就宁可退回"按现价估算 + 大声告警"。
        """
        fn = getattr(self.ex, "cost_basis", None)
        if fn is None:
            return 0.0
        try:
            cb = await fn()
        except Exception as e:
            logger.warning("成本基准计算失败：%s", e)
            return 0.0
        if not cb or not cb.get("ok"):
            return 0.0
        avg = float(cb.get("avg") or 0.0)
        qty = float(cb.get("qty") or 0.0)
        if avg <= 0 or qty <= 0:
            return 0.0
        # 容忍 0.5% 的偏差（手续费从币里扣、极小残留等）
        if abs(qty - abs(ex_qty)) > max(abs(ex_qty) * 0.005, 1e-8):
            logger.warning("成交历史净持仓 %.8f 与交易所余额 %.8f 对不上，"
                           "成本基准不可信，弃用", qty, abs(ex_qty))
            return 0.0
        return avg

    async def reconcile_live(self) -> None:
        """实盘对账 + 顺手抓一次真账（第 130 轮）。

        为什么要包一层而不是在原方法末尾加一句：原方法在"对账通过"时
        **提前 return**（那是绝大多数情况），末尾那句永远执行不到——
        结果就是只在账实不符时才抓真账，正好反了。

        真账同步放在 finally 里：对账本身抛异常时也要抓一次。
        _sync_live_ledger() 内部兜住了所有异常，所以它不会改变
        对账的成败，也不会吞掉对账自己的异常。

        ★ HALT3-B（2026-12-04）：整个方法是**不可重入**的。
        上一轮还没跑完时，这一轮直接跳过 —— 见 `_reconciling` 那处的
        事故分析（同一笔差额被接管两次 → 凭空多出一笔仓）。
        """
        if getattr(self, "_reconciling", False):
            # 不排队：排队只是把同一份结果再算一遍，还要多走一次网络。
            # 但**必须留痕** —— 静默跳过会让人以为对账一直在跑。
            logger.warning("[对账] 上一轮对账尚未结束，跳过本轮"
                           "（防同一笔差额被接管两次）")
            # ★ A3（2026-12-08 审计）：**必须回传 False**。
            #
            #   这里是「正常返回」，调用方（/api/guard/release-mismatch）用
            #   `fut.result()` 不抛异常当成了「对账跑过且通过」的证据 ——
            #   于是在一次对账都没做的情况下也会把「账实不符」硬停清掉，
            #   还回给用户 `reconciled: true`。
            #
            #   跳过对**周期对账**是对的（防同一笔差额被接管两次，有事故依据），
            #   错的只是「没告诉调用方我没跑」。所以只改返回值，不动跳过语义。
            return False
        self._reconciling = True
        try:
            try:
                await self._reconcile_positions()
            finally:
                await self._sync_live_ledger()
                # 挂单对账放在最后：它依赖真实持仓已经对齐（"这个止损单
                # 属于哪一笔仓"要先知道仓是多少），而且它自己会再查一次
                # 交易所状态。
                await self._sync_working_orders()
                # ★ ERM-A2：挂单刚同步完，此刻 `working_orders.stop_price`
                #   才是交易所的真实触发价。必须立刻把它桥回持仓，
                #   否则后面所有以 R 计的判断都在用旧止损。
                self._bridge_real_stop()
        finally:
            self._reconciling = False
        # ★ A3：走到这里才算「本轮真的对账了」。调用方拿它当放行依据。
        return True

    def _bridge_real_stop(self) -> None:
        """把交易所侧**真实止损触发价**写回持仓（ERM-A2，2026-11-27）。

        为什么必须有这条线：
          用户会在手机 App 上手动改止损（11-27 实测 62300 → 62200），
          交易所随即生成一张新条件单。而 `pos["stop"]` 还是接管时算出来的
          **62848.81**，于是：

            · 引擎以为止损在 62848.81，真实触发在 62200 —— 差 648 点；
            · 1R 从 352 点被算成 1000.8 点，**差 2.8 倍**；
            · MFE 从 1.08R 被算成 0.38R，一切「该不该出、回吐了多少」
              的判断全部失真。

        而真实值其实**一直在库里**：`working_orders.stop_price` 每 5 分钟
        从交易所同步（`_sync_working_orders`）。缺的只是这条回写的线 ——
        数据早就有了，没人接线。

        纪律：
          · 只认 `purpose='stop'` 且 `reduce_only=1` 的单，别把开仓单当止损；
          · 数量必须与持仓对得上（差一个粉尘以内），否则可能是别的仓的；
          · 只在**真有变化**时记录，避免每 5 分钟刷一条噪声；
          · 绝不抛异常 —— 拿不到真实止损时沿用现有值，比中断对账安全。
        """
        tdb = getattr(self, "db", None)
        if tdb is None:
            return
        try:
            orders = tdb.working_orders(active_only=True, limit=50)
        except Exception as e:                               # noqa: BLE001
            logger.warning("[止损桥接] 读挂单失败：%s", e)
            return
        # ★ 裁决 C 之后，接管仓的止损单**本来就是外来单**（非 AI- 前缀），
        #   `working_orders` 里永远没有它。所以这里不能 `if not orders: return`：
        #   线上实测过这条 early return 让用户的真实止损 58500 彻底不可见。
        #   外来单线索由 `_sync_working_orders` 在分类时留下（只读，不认领）。
        if not orders:
            orders = []
        # ★ B5（2026-11-27 审查发现）：一张止损单只能用一次。
        #   `pos` 和 `adopted_pos` 可能同方向同数量（各自 0.035 空），
        #   而交易所上只有一张止损单时，不加限制就会把**同一张单**的触发价
        #   同时桥给两个槽 —— 第二个槽的 1R 是被第一张单的价"借"出来的，
        #   它自己的保护单可能根本不是这个价。
        _used_cid = set()
        for which in ("pos", "adopted"):
            slot = getattr(self, "adopted_pos" if which == "adopted" else "pos",
                           None)
            if not slot:
                continue
            try:
                qty = abs(float(slot.get("qty") or 0.0))
                if qty <= 0:
                    continue
                side = self._norm_side(slot.get("side"))
                # 平空 = BUY，平多 = SELL
                close_side = "BUY" if side == "short" else "SELL"
                real = 0.0
                _used = ""
                for o in orders:                      # 已按 updated_ts 倒序
                    if str(o.get("purpose") or "") != "stop":
                        continue
                    if not int(o.get("reduce_only") or 0):
                        continue
                    if str(o.get("side") or "").upper() != close_side:
                        continue
                    if abs(abs(float(o.get("qty") or 0.0)) - qty) > 1e-6:
                        continue
                    _cid = str(o.get("client_order_id") or "")
                    if _cid and _cid in _used_cid:    # ★ B5：已被别的槽用掉
                        continue
                    sp = float(o.get("stop_price") or 0.0)
                    if sp > 0:
                        real = sp
                        _used = _cid
                        break
                if real <= 0 and which == "adopted":
                    # ★ 本地账里没有（裁决 C 之后用户的止损单是"外来单"，
                    #   不入账），退到 `_sync_working_orders` 留下的只读线索。
                    #   线上实测：用户 SELL 0.001 @58500 就在交易所上，
                    #   但 `working_orders` 里 0 张，用户的真实止损完全不可见。
                    for h in (getattr(self, "_foreign_stop_hints", None) or []):
                        if h["side"] != close_side:
                            continue
                        if abs(h["qty"] - qty) > 1e-6:
                            continue
                        if h["stop_price"] <= 0:
                            continue
                        if h["cid"] and h["cid"] in _used_cid:
                            continue
                        real = h["stop_price"]
                        _used = h["cid"]
                        break
                if real <= 0:
                    continue
                old = float(slot.get("stop") or 0.0)
                if old > 0 and abs(real - old) < 1e-6:
                    _used_cid.add(_used)              # 没变也算用掉这张单
                    continue                          # 没变，不刷噪声
                if _used:
                    _used_cid.add(_used)

                # ★★ 2026-11-30 裁决 C：接管仓的止损**归用户**，这条桥接
                #    对 adopted 槽只做「只读登记」，绝不写回 `stop`。
                #
                #    为什么必须分开处理（INC-1132 实测出来的噪声回路）：
                #      桥接把用户的真实止损写进 `adopted_pos["stop"]` →
                #      下一秒 `_sync_adopted_stop_order` 见 stop>0 又清零 →
                #      每次清零写一条 `adopted_no_stop`。`_bridge_real_stop`
                #      由 `_sync_working_orders` 每 5 分钟触发一次，于是
                #      每 5 分钟一条噪声（且清零路径没有退避）——
                #      11-25 有过 1725 条/小时的先例，不能再踩一遍。
                #
                #    但这条信息本身有价值（用户改止损后，看板与风险视图该看到
                #    真实触发价），所以存在 `user_stop` 这个**独立只读字段**里：
                #      · 不参与任何止损判定（`decide` 只看 `stop_price`）；
                #      · 不落 `stop`，因此不会触发清零、不会重新挂单；
                #      · 只在真的变化时记一条 `adopted_user_stop` 事件。
                if which == "adopted":
                    # ★★ 2026-12-02：`r_dist` 是 (entry, 用户止损) 的**派生值**，
                    #    不是可以缓存的常量。entry 会因为合并接管、加仓、
                    #    部分平仓而变，而用户止损通常不变 —— 所以
                    #    「止损没变就不刷新」会把一个过期的距离一直留在槽里。
                    #
                    #    生产实测（12-02 10:12 合并接管之后）：
                    #      entry 从 59965.98 变成 59947.24，
                    #      而 r_dist 还是 765.98（按旧 entry 算的），
                    #      于是 I3 每 5 分钟报一次「1R 与你的止损不符」：
                    #      38.2988 vs 37.1694 —— 差 3%，日志却印成「差 1.0 倍」。
                    #
                    #    所以：每次桥接都按**当前** entry 重算一遍，哪怕止损没动。
                    entry_now = float(slot.get("entry") or 0.0)
                    if entry_now > 0:
                        slot["r_dist"] = abs(entry_now - real)
                        slot["initial_risk"] = slot["r_dist"] * qty
                    if abs(real - float(slot.get("user_stop") or 0.0)) < 1e-6:
                        continue
                    slot["user_stop"] = real
                    entry0 = float(slot.get("entry") or 0.0)
                    # R 口径同步落库，供看板与统计直接读（11-27 ERM-A2 的意图）
                    # ★ 但只落在 user_stop 这条线上，绝不写 slot["stop"]。
                    r_dist0 = abs(entry0 - real) if entry0 > 0 else 0.0
                    if r_dist0 > 0:
                        slot["r_dist"] = r_dist0
                        slot["initial_risk"] = r_dist0 * qty
                    logger.info(
                        "[止损桥接] adopted 用户真实止损 %.2f（本地 stop 保持 0，"
                        "裁决 C：系统不管止损）；1R=%.2f 点", real, r_dist0)
                    try:
                        tdb.log_risk(
                            "adopted_user_stop",
                            "用户真实止损 %.2f（入场 %.2f，距离 %.3f%%）；"
                            "系统不接管止损，仅登记供 R 口径与看板使用"
                            % (real, entry0,
                               abs(entry0 - real) / entry0 * 100.0
                               if entry0 > 0 else 0.0))
                    except Exception:                 # noqa: BLE001
                        pass
                    continue

                slot["stop"] = real
                # R 口径同步落库，供看板与统计直接读
                entry = float(slot.get("entry") or 0.0)
                r_dist = abs(entry - real) if entry > 0 else 0.0
                slot["r_dist"] = r_dist
                logger.warning("[止损桥接] %s 真实止损 %.2f（原 %.2f，差 %+.2f）"
                               "→ 1R 从 %.2f 改为 %.2f 点",
                               which, real, old, real - old,
                               abs(entry - old) if entry > 0 and old > 0 else 0.0,
                               r_dist)
                try:
                    tdb.log_risk(
                        "stop_price_drift",
                        "%s: 交易所真实止损 %.2f，本地原为 %.2f（差 %+.2f）"
                        "→ 已同步，1R=%.2f 点"
                        % (which, real, old, real - old, r_dist))
                except Exception:                     # noqa: BLE001
                    pass
            except Exception as e:                   # noqa: BLE001
                logger.warning("[止损桥接] %s 处理失败：%s", which, e)

    async def _sync_working_orders(self) -> None:
        """把本地挂单账和交易所对齐（第 131 轮）。

        没有这一步的话，P0–P2 建的东西全是死的：`working_orders` 表不会被
        填，「交易所有、本地没有」的单永远不会被补进来。而这张表唯一的价值
        恰恰就是重启之后还能知道自己挂过什么。

        三个方向都要走通：

        1. **交易所有、本地没有** → 补进来。
           漏掉它的后果不是"少一条记录"，而是引擎不知道自己还挂着一张止损单，
           于是再挂一张 → 同一笔仓两个止损 → 先触发的平掉大部分仓，
           后触发的那张把剩仓**反向开出去**。
        2. **本地有、交易所没有** → 先标 LOST，再逐张 `query_order()` 查真实终态。
           LOST 只是"我这儿认为它还挂着，交易所那儿查不到"这个中间态，
           **不是结论**。它可能是已经成交了（那就是一笔真实成交，持仓变了、
           账要记），也可能被手工撤了。直接当"没有"会把已成交的单当成不存在，
           账面上少一笔真实的平仓。
        3. **两边都有但状态不同** → 用交易所的覆盖。

        失败只记日志和 risk，绝不冒泡：拿不到挂单列表时，沿用本地账
        比"对账失败导致整个 reconcile_live 抛出去"安全得多 ——
        后者的后果是持仓对账也一并失败（在同一个 try 里）。
        """
        tdb = getattr(self, "db", None)
        ex = getattr(self, "ex", None)
        if tdb is None or ex is None:
            return
        # 现货执行器没有挂单接口；纸面执行器更没有。
        # 用 hasattr 而不是 try/except AttributeError：后者会把 open_orders
        # 内部的真故障也当成"这个执行器不支持"吞掉。
        # ★ 2026-11-17：判据从 `hasattr` 换成**能力标记**。
        #
        #   基类现在声明了 `open_orders`（否则「纸面没有挂单」只能等生产发现），
        #   于是 `hasattr` 恒为真 —— 现货执行器被当成支持挂单，
        #   启动对账抛 `SpotExecutor 不支持查挂单列表`，写出一条假的
        #   `orders_fetch_failed`，而哨兵正是靠「risk_events 为空」判健康的。
        #   `supports_pending=False` + `hasattr` 兜底：鸭子类型的测试替身
        #   （只实现方法、不设标记）仍然照旧能跑。
        if not (hasattr(ex, "open_orders")
                and getattr(ex, "supports_pending", True)):
            return
        if getattr(self, "_orders_busy", False):
            return
        self._orders_busy = True
        try:
            try:
                remote = await ex.open_orders()
            except Exception as e:
                logger.error("拉挂单列表失败，本轮沿用本地账：%s", e)
                tdb.log_risk("orders_fetch_failed", str(e)[:200])
                return

            local = tdb.working_orders()
            res = reconcile_orders(local, remote)

            # ★ ORD-1（2026-11-29）：只认领**我方**的挂单，外来单不进本地账。
            #
            #   根因：`local` 取的是 active_only=True（只有 NEW/PARTIALLY_FILLED），
            #   而 `remote` 是交易所**全部**挂单。于是交易所上任何活跃单
            #   （用户手机手挂的 `aos_*`、其它程序的 `stToAg_OTO_*`）都会
            #   因为「本地没有」被判成 adopted，然后被 upsert 进 working_orders
            #   —— 从此被当成我方的单参与撤单/重挂/保护单管理。
            #   用户手工撤掉它 → 下一轮 vanished → query_order →
            #   可能被记成「我方成交」。生产上已有 48 行这样的外来单。
            #
            #   修法：补进本地之前先按 AI- 前缀分组，外来单**只统计不认领**。
            #   前缀来源是 `AI_CLIENT_PREFIX`（此处唯一一份），
            #   分组动作交给 `split_own_orders`，本文件不重复实现。
            #
            #   为什么不去动 `reconcile_orders`：它的 adopted 语义本身没错
            #   （「交易所比本地多出来的单」），过滤属于**认领策略**，
            #   是引擎的决定，不是账本的。账本层保持无知识。
            own, foreign = split_own_orders(res.get("adopted") or (),
                                            AI_CLIENT_PREFIX,
                                            is_ours=self._is_ours)
            res = dict(res)
            res["adopted"] = own
            out = tdb.apply_order_reconciliation(res)

            # `vanished` 必须逐张查清真实终态 —— 见上面第 2 点。
            settled = await self._resolve_vanished(res.get("vanished") or [])

            logger.info("[挂单] 对账：交易所 %d 张 / 本地 %d 张 → "
                        "补 %d、变 %d、一致 %d、查不到 %d（其中查清 %d）",
                        len(remote), len(local), out["adopted"], out["changed"],
                        out["same"], out["lost"], settled)
            if out["adopted"]:
                # 补进来的单必须是显眼的：它们意味着上一次退出时本地账
                # 和交易所就已经不一致了，那是一次没被发现的异常。
                logger.warning("[挂单] 从交易所补回 %d 张本地不知道的挂单", out["adopted"])
                tdb.log_risk("orders_adopted", "从交易所补回 %d 张挂单" % out["adopted"])
            if foreign:
                # 外来单不入账，但必须留下痕迹：没有这一行，用户手挂的单
                # 会彻底从我们的视野里消失（以前是靠「误认领」才看见的）。
                _fcids = [order_cid(o)[:24] for o in foreign]
                logger.info("[挂单] 交易所上有 %d 张外来挂单（非 %s 前缀），"
                            "按归属规则不入本地账：%s",
                            len(foreign), AI_CLIENT_PREFIX, _fcids[:5])
                tdb.log_risk(
                    "orders_foreign_ignored",
                    "交易所 %d 张外来挂单未认领：%s"
                    % (len(foreign), ",".join(_fcids)[:200]))
                # ★★ 2026-11-30（INC-1132 线上核对发现的真问题）：
                #   裁决 C 把接管仓的止损交还给用户 —— 也就是说**用户的止损
                #   单本身就是"外来单"**（非 AI- 前缀，按上面这条规则不入本地账）。
                #   于是 `working_orders` 永远是 0 张，`_bridge_real_stop`
                #   的 `if not orders: return` 直接退出：用户的真实止损
                #   （线上实测 58500）从来没进过系统视野，`user_stop` 一直是空，
                #   1R 只能退回爆仓预算 —— 11-27 那条"1R 差 2.8 倍"的教训复活。
                #
                #   所以这里把外来单里的**止损型**挑出来存成只读线索，
                #   供 `_bridge_real_stop` 给 adopted 槽登记 user_stop。
                #   ★ 只"看见"，不认领、不入账、不撤、不改 —— 归属规则不变。
                self._foreign_stop_hints = [
                    {
                        "side": str(o.get("side") or "").upper(),
                        "qty": abs(float(o.get("qty") or 0.0)),
                        "stop_price": float(o.get("stop_price") or 0.0),
                        "cid": order_cid(o),
                    }
                    for o in foreign
                    if float(o.get("stop_price") or 0.0) > 0
                    and int(o.get("reduce_only") or 0)
                ]
            else:
                self._foreign_stop_hints = []

            # ★★ T219（2026-12-10）：thesis 一侧的核对。
            #
            #   上面这套比的是 working_orders 与交易所，**不覆盖**说「我还挂着
            #   一张入场单」的 thesis。一条 ARMED 但单子已经没了的计划，正好
            #   落在两张账的交界处：挂单对账说「一致 1」，计划侧说「ARMED」，
            #   谁都不报。生产实证见 _reconcile_pending_ghosts 的 docstring。
            #
            #   ★ 独立 try：它失败不该被写成「挂单对账失败」（那是另一件事），
            #     也不该连累 working_orders 那一半的结果。
            try:
                await self._reconcile_pending_ghosts(remote)
            except Exception as e:                   # noqa: BLE001
                logger.error("[挂单] 幽灵计划核对失败（不影响交易）：%s", e,
                             exc_info=True)

            # ★★ 2026-12-12：未定价出场的**回头补**。
            #
            #   平仓那一刻拿不到价、只能写 priced=0 是对的（不编价）；
            #   但"当时拿不到"不等于"永远查不到" —— 交易所成交流水
            #   是独立且更权威的事实源，晚几分钟就拉得到了。
            #   旧代码缺的正是这个回头看一眼的人：计划一旦终态、仓一旦
            #   清空，再没有任何入口会碰那条行，未定价就永久钉住。
            #
            #   ★ 独立 try：它失败不该被写成「挂单对账失败」，也不该
            #     连累上面两个结果。节流在函数内部（10 分钟一次）。
            try:
                await self._heal_unpriced_exits()
            except Exception as e:                   # noqa: BLE001
                logger.error("[挂单] 未定价出场自愈失败（不影响交易）：%s", e,
                             exc_info=True)
        except Exception as e:
            logger.error("挂单对账失败（不影响交易）", exc_info=True)
            # P3 的验收写的是「失败只记 risk 和日志」—— 只写日志不够：
            # 这条 except 会把**任何**实现缺陷吞成一行 ERROR（第 131 轮就是
            # PendingOrder/dict 接口断裂在这里静默消失了十几分钟，
            # 表面上"对账跑了"，实际一张单都没对上）。落一条 risk 事件，
            # 看板和 risk_events 里才查得出来。
            try:
                tdb.log_risk("orders_sync_failed", str(e)[:200])
            except Exception:
                pass
        finally:
            self._orders_busy = False

    def _thesis_of_client_id(self, cid: str) -> str:
        """clientOrderId → 计划 id。只查**活着**的计划，并**精确比对**推导值。

        ★ 不用前缀猜归属：pending_client_id() 是唯一推导口径，
          把它对每条活计划算一遍再比即可，错不了，也骗不过。
          前缀判定归属另有硬性规定（走 provenance.classify），这里不需要。
        """
        c = str(cid or "")
        if not c:
            return ""
        store = getattr(self, "pending", None)
        fn = getattr(store, "live", None) if store is not None else None
        if fn is None:
            return ""
        try:
            rows = fn(limit=200) or []
        except Exception as e:                       # noqa: BLE001
            logger.warning("[挂单] 按 client_id 找计划失败：%s", e)
            return ""
        for row in rows:
            tid = str((row or {}).get("thesis_id") or "")
            if tid and pending_client_id(tid) == c:
                return tid
        return ""

    def _kind_of_client_id(self, cid: str) -> str:
        """clientOrderId → 那条计划的形态 kind；归不出来返回空串（**不许猜**）。

        ★ 为什么要这把尺子（2026-12-15）：接管仓路径（engine.py:7505 附近）的
          5m 振幅止盈一直按 manual=True（1100 点）执行，而且**不查 kind**。
          本策略（15m回调通道多）的右尾会被它砍掉 —— 正是 policy.py:249
          那段裁决要防的失效，只是换了个入口（接管仓）。

        ★ 为什么扫 `recent()` 而不是 `live()`：差额被接管时那条计划通常
          已经成交/终止（FILLED 属于终态），`live()` 看不见它 ——
          只查 live 会让本函数恒返回空串，kind 又一次「读端在、写端不在」。
          `recent()` 按 updated_ts 倒序，刚成交的那条排在最前。

        ★ 只认 `pending_client_id()` 的**精确推导值**：不按前缀/子串猜归属
          （理由与 _thesis_of_client_id 同一套）。归不出来就返回空串 ——
          空串在 policy.is_public_tp_exempt 里等于「不豁免」，人工单行为不变。
        """
        c = str(cid or "")
        if not c:
            return ""
        store = getattr(self, "pending", None)
        fn = getattr(store, "recent", None) if store is not None else None
        if fn is None:
            return ""
        try:
            rows = fn(limit=_ADOPTED_KIND_SCAN_LIMIT) or []
        except Exception as e:                       # noqa: BLE001
            logger.warning("[对账] 按 client_id 反查形态 kind 失败：%s", e)
            return ""
        for row in rows:
            tid = str((row or {}).get("thesis_id") or "")
            if not tid:
                continue
            try:
                if pending_client_id(tid) != c:
                    continue
            except Exception:                        # noqa: BLE001
                continue
            return str((row or {}).get("kind") or "")
        return ""

    def _settle_pending_thesis(self, tid: str, state: str, why: str) -> bool:
        """按**外部事实**把一条计划推进终态。同步：**不碰交易所**。

        ★ 为什么单独抽出来：账本核对（同步回调）与幽灵核对（异步查询）
          要落的是同一种事实，留痕/推送/幂等必须只有一份实现。
          两份实现迟早有一份忘了记 risk —— 那正是「沉默的失效」。
        """
        store = getattr(self, "pending", None)
        fn = getattr(store, "mark_terminal", None)
        if fn is None:
            return False
        try:
            ok = bool(fn(tid, state, why))
        except Exception as e:                       # noqa: BLE001
            logger.error("[挂单] %s 推进终态 %s 失败：%s", tid, state, e)
            return False
        if not ok:
            return False
        logger.warning("[挂单] %s 依交易所事实推进终态 %s：%s",
                       tid, state, why)
        try:
            self.db.log_risk("pending_ghost_settled",
                             "%s → %s：%s" % (tid, state, str(why)[:200]))
        except Exception:                            # noqa: BLE001
            pass
        try:
            self._push("【挂单】计划已按交易所事实终止",
                       "%s\n%s" % (tid, why),
                       key="pending_ghost_settle", min_gap_s=60)
        except Exception:                            # noqa: BLE001
            pass
        return True

    async def _heal_unpriced_exits(self) -> Dict[str, int]:
        """给「终态但未定价」的 thesis 补真实出场价 —— 交易所成交流水为准。

        ★★ 为什么必须有这一层（2026-12-12）

          生产库 40 笔已平仓里 23 笔 `priced=0`，`exit_price`/`net_r` 都是 0。
          逐个看下来是两类，混在一起很容易误判成"最近的单子丢了价"：

            · 21 笔是 11-20~11-26 的遗留行：那时候 `set_exit` 还**零调用**
              （见 _close_position 里 P3 那段留档），出场事实根本没落过库；
            · 3 笔是近期（12-05/12-06/12-09），平仓那一刻确实拿不到价。

          更麻烦的是**两本账没连起来**：`trades` 有 131 行、其中 109 行
          `exit_price_known=1`（真价齐全），但只有 5 行带 `thesis_id`
          —— 账本里明明有答案，却对不回是哪条计划。`thesis_id` 是
          2026-12-08 才补进 INSERT 的，所以旧账只能靠**时间窗**对齐。

          这就是本方法的职责：不猜、不编，只做「时间窗内唯一一笔反向成交
          → 认定它是这次平仓」这一种有证据的匹配；匹配不上就老实留着
          `priced=0`（宁可"不知道"，也不要把入场价伪装成平仓价 ——
          12-09 trades#129 那次 6.6U 真实亏损凭空消失就是这种伪装造成的）。

        ★ 判据为什么锚 `exit_ts`：那是平仓**发生的那一刻**，由平仓路径写入。
          `exit_ts≈0`（< 1e11，即 1973 年之前）意味着"连什么时候平的都不知道"，
          时间窗匹配无从谈起 —— 这类行直接跳过，不去编。

        ★ 为什么要节流：`user_trades` 是**带分页的网络请求**（每页 7 天）。
          每根 K 都拉一次会把 REST 权重吃光，而这是个清理任务、不是热路径。
        """
        out = {"checked": 0, "healed": 0, "unmatched": 0, "skipped": 0}
        try:
            rows = self.pending.unpriced_closed(40)
        except Exception as e:                       # noqa: BLE001
            logger.error("[挂单] 读未定价终态失败：%s", e)
            return out
        if not rows:
            return out
        now = time.time()
        if now - float(getattr(self, "_heal_unpriced_ts", 0.0)) < 600:
            return out
        # 只处理**知道平仓时刻**的行；其余不猜。
        usable = [r for r in rows if int(r.get("exit_ts") or 0) >= 100000000000]
        out["skipped"] = len(rows) - len(usable)
        if not usable:
            self._heal_unpriced_ts = now
            return out
        oldest = min(int(r["exit_ts"]) for r in usable)
        days = int((int(now * 1000) - oldest) / 86400000) + 1
        days = max(1, min(30, days))
        try:
            fills = await self.ex.user_trades(days_back=days, max_pages=10)
        except Exception as e:                       # noqa: BLE001
            logger.warning("[挂单] 拉成交流水失败，未定价出场本轮不补：%s", e)
            return out
        self._heal_unpriced_ts = now
        if not fills:
            # ★ 这条早退也必须留痕：交易所流水为空 = 本轮确实无从核对，
            #   和"这层根本没被调用"在日志上必须分得开。
            logger.info("[挂单] 未定价出场自愈：交易所流水为空，%d 条无从核对"
                        "（无平仓时刻跳过 %d）", len(usable), out["skipped"])
            return out
        out["checked"] = len(usable)
        WIN = 180000          # ±3 分钟：同一次平仓的成交只会落在这个窗口里
        for r in usable:
            tid = str(r["thesis_id"])
            ets = int(r["exit_ts"])
            up = str(r.get("direction") or "").lower() == "up"
            want_side = "SELL" if up else "BUY"
            hits = [f for f in fills
                    if str(f.get("side") or "").upper() == want_side
                    and abs(int(f.get("ts") or 0) - ets) <= WIN
                    and float(f.get("price") or 0) > 0]
            if not hits:
                out["unmatched"] += 1
                continue
            qty = sum(abs(float(f.get("qty") or 0)) for f in hits)
            if qty <= 0:
                out["unmatched"] += 1
                continue
            # 多笔成交 → 按量加权（就是这一腿的离场均价），不是"取第一笔"。
            px = sum(abs(float(f.get("qty") or 0)) * float(f["price"])
                     for f in hits) / qty
            entry = float(r.get("filled_price") or 0.0) \
                or float(r.get("order_price") or 0.0)
            stop = float(r.get("stop_price") or 0.0)
            risk = abs(entry - stop)
            # ★ 没有止损就**量不出 1R**：risk 会退化成 |入场价|，
            #   算出来的 net_r 是个看着像真的数（本例 +0.1R），
            #   而它背后没有风险单位 —— 这与"写 0 伪装成打平"是同一种错。
            #   同一口径见 _close_position 里 P3 那段（分母为 0 时不写，
            #   而不是写 0）。这里更进一步：止损缺失时连价都不落，
            #   让 priced=0 如实表示"这条量不了"。
            if entry <= 0 or stop <= 0 or risk <= 0:
                out["unmatched"] += 1
                continue
            d = 1.0 if up else -1.0
            net_r = round(((px - entry) * d) / risk, 4)
            try:
                self.pending.set_exit(
                    tid, ets, px, net_r,
                    note=("回填：出场价取自交易所成交流水（%d 笔加权）"
                          % len(hits))[:300],
                    priced=True)
            except Exception as e:                   # noqa: BLE001
                logger.warning("[挂单] %s 回填出场价失败：%s", tid, e)
                continue
            out["healed"] += 1
            logger.warning(
                "[挂单] %s 未定价出场已按成交流水补回：%.2f（%d 笔加权），"
                "净 %+.4fR", tid, px, len(hits), net_r)
            try:
                self.db.log_risk(
                    "pending_exit_price_healed",
                    "%s: exit=%.4f legs=%d net_r=%+.4f"
                    % (tid, px, len(hits), net_r))
            except Exception:                        # noqa: BLE001
                pass
        # ★ 无论补没补上都要留一句：静默返回是这个项目反复栽过的形状
        #   ——「看起来跑了」和「真的跑了并确认无解」在日志上必须能分开。
        #   补不上是**合法结论**（流水里确实没有那一笔），不是失败；
        #   但只有写出来，读日志的人才不会以为这层没接线。
        if out["healed"]:
            logger.warning("[挂单] 未定价出场自愈：补回 %d 条（查 %d，"
                           "对不上 %d，无平仓时刻跳过 %d）",
                           out["healed"], out["checked"], out["unmatched"],
                           out["skipped"])
        else:
            logger.info("[挂单] 未定价出场自愈：本轮无可补（查 %d，"
                        "对不上 %d，无平仓时刻跳过 %d）",
                        out["checked"], out["unmatched"], out["skipped"])
        return out

    async def _reconcile_pending_ghosts(self, remote) -> Dict[str, int]:
        """thesis 一侧的核对：ARMED 计划必须有一张对应的交易所挂单。

        ★★ 为什么必须有这一层（2026-12-10 生产实证）：

          现成的挂单对账比的是 working_orders（交易所单的本地影子）与
          交易所，**压根不覆盖 thesis**。于是出现这种形状：

            17:30:11 挂出 AI-pend-26e6835246f368b6（BUY 47491.20）
            17:31:06 交易所侧变 CANCELED
            17:54 / 17:59 挂单对账：交易所 1 张 / 本地 1 张 / 一致 1
            → 那条计划仍是 ARMED，不在任何一档计数里，谁都不报

          两张账各自都「平」，交界处却漏了一条 —— 这正是
          「计数但没人看 = 没有计数」的另一种写法。

        ★ 只处理 ARMED：EXPECTED 本来就不该有单；FILLED 之后的单属于
          出场链（保护单），由掉单清扫和账本核对负责。

        ★ 查不到真实终态**不动手**：与 _resolve_vanished 同一条纪律 ——
          把不知道写成已撤销，会凭空吞掉一笔真实成交。
        """
        from . import thesis as _T
        empty = {"checked": 0, "ghost": 0, "settled": 0, "unknown": 0,
                 "filled": 0}
        store = getattr(self, "pending", None)
        ex = getattr(self, "ex", None)
        if store is None or ex is None:
            return empty
        live_fn = getattr(store, "live", None)
        if live_fn is None or getattr(store, "mark_terminal", None) is None:
            return empty
        try:
            rows = live_fn(limit=200) or []
        except Exception as e:                       # noqa: BLE001
            logger.warning("[挂单] 幽灵核对：读计划失败（本轮跳过）：%s", e)
            return empty
        live_cids = set()
        for o in (remote or ()):
            try:
                c = order_cid(o)
            except Exception:                        # noqa: BLE001
                c = ""
            if c:
                live_cids.add(c)
        stats = dict(empty)
        for row in rows:
            row = row or {}
            if str(row.get("state") or "") != _T.ARMED:
                continue
            tid = str(row.get("thesis_id") or "")
            if not tid:
                continue
            stats["checked"] += 1
            cid = pending_client_id(tid)
            if cid in live_cids:
                continue
            stats["ghost"] += 1
            try:
                cur = await ex.query_order(client_id=cid)
            except Exception as e:                   # noqa: BLE001
                logger.warning("[挂单] 幽灵 %s 查真实终态失败（不改）：%s",
                               tid, e)
                stats["unknown"] += 1
                continue
            # ★ 查不到（None）与查到一个中间态都归到下面循环末尾的
            #   unknown 兜底：这里**刻意不写一条单独的 if** —— 那种写法
            #   等价于「多余的 continue」，删掉它测试照样绿。
            #   一条测不到的守卫比没有守卫更坏：它让人以为这条路被保护了。
            st = str(getattr(cur, "status", "") or "").upper()
            if st == "FILLED":
                # 成交了：账要记，但**不在这一层判** —— 成交与出场的判定权
                # 在状态机（_step_pending），这里只负责「单没了」。
                # ★ 计数而不是静默跳过：这条数就是「有多少成交是交易所
                #   先知道、计划后知道的」—— 它若持续大于 0，说明成交
                #   判定本身滞后，那是另一个要查的问题。
                stats["filled"] += 1
                logger.warning("[挂单] 幽灵 %s 其实已 FILLED，交给成交路径", tid)
                continue
            if st in ("CANCELED", "EXPIRED", "REJECTED"):
                want = {"CANCELED": _T.CANCELLED,
                        "EXPIRED": _T.EXPIRED,
                        "REJECTED": _T.INVALIDATED}[st]
                if self._settle_pending_thesis(
                        tid, want,
                        "交易所挂单已 %s（本地仍 ARMED）" % st):
                    stats["settled"] += 1
                continue
            stats["unknown"] += 1
        if stats["ghost"]:
            logger.error(
                "[挂单] ★ 幽灵计划 %d 张（本地 ARMED，交易所查不到对应挂单）"
                " → 落终态 %d 张、查不清 %d 张",
                stats["ghost"], stats["settled"], stats["unknown"])
            try:
                self.db.log_risk(
                    "pending_ghost_thesis",
                    "幽灵 %d 张、落终态 %d 张、查不清 %d 张"
                    % (stats["ghost"], stats["settled"], stats["unknown"]))
            except Exception:                        # noqa: BLE001
                pass
        return stats

    async def _resolve_vanished(self, vanished) -> int:
        """对「本地认为挂着、交易所查不到」的单逐张查真实终态。返回查清的张数。

        查清之后落到本地账上的状态才有意义：
          * FILLED          → 这张单真的成交过，持仓已经变了
          * CANCELED        → 被撤了（可能是手工撤的）
          * 查不到 / 报错   → 保持 LOST。**不要**改写成 CANCELED：
            把"不知道"写成"已撤销"是这里最容易犯的错，它会让一张
            可能已经成交的单从此消失。
        """
        tdb = getattr(self, "db", None)
        ex = getattr(self, "ex", None)
        if tdb is None or ex is None or not vanished:
            return 0
        if not hasattr(ex, "query_order"):
            return 0
        done = 0
        for o in vanished:
            cid = o.get("client_order_id") or ""
            oid = o.get("exchange_order_id") or ""
            try:
                cur = await ex.query_order(order_id=oid, client_id=cid)
            except Exception as e:
                logger.warning("[挂单] 查 %s 真实状态失败：%s", cid, e)
                continue
            if cur is None:
                # 查不到就保持 LOST —— 不改写、不删除。
                continue
            st = str(getattr(cur, "status", "") or "")
            if not st:
                continue
            row = dict(o)
            row["status"] = st
            row["executed_qty"] = float(getattr(cur, "executed_qty", 0) or 0)
            row["avg_price"] = float(getattr(cur, "avg_price", 0) or 0)
            row["exchange_order_id"] = str(getattr(cur, "order_id", "") or oid)
            row["updated_ts"] = int(time.time() * 1000)
            row["synced_ts"] = row["updated_ts"]
            if st == "FILLED":
                row["note"] = (o.get("note") or "") + " | 对账查清：已成交"
                logger.warning("[挂单] %s 本地以为挂着，实际已成交 %.6f @ %.2f",
                               cid, row["executed_qty"], row["avg_price"])
            else:
                row["note"] = (o.get("note") or "") + " | 对账查清：%s" % st
            tdb.upsert_working_orders([row])
            done += 1
        return done

    async def _align_manual_shrink(self, shrink_qty: float, used, why: str) -> bool:
        """交易所比本地账**少**，且差额全由系统外成交解释 → 按真实成交把本地账对齐。

        返回 True = 已对齐（调用方继续跑，**不硬停**）；
        返回 False = 对不上/写不下去（调用方必须照旧硬停）。

        ★ 2026-12-01（用户裁决 A）。为什么不是"直接放行"：
          放行而不改账，本地还记着那笔已经不在的仓，止损会打在一个不存在的量上
          —— 那是另一种造假。必须**先对齐到真实**，才有资格继续交易。

        ★ 为什么按 `used`（交易所成交流水）算价，而不是用现价：
          这些成交是真实发生过的，带真实价格和手续费。用现价是编，
          编出来的盈亏看起来像真的，比不记更危险（仓库里的老账）。

        ★ 平仓价未知时**传 0**：`_settle_close` 会用入场价占位、盈亏记 0，
          并因此不污染边际统计。这条兜底本来就有，不是我新造的。

        ★ 归属顺序：先吃 `adopted_pos`（用户自己那部分），再吃 `pos`。
          理由：手工单是用户下的，他平掉的首先是他自己的仓；
          系统仓由系统自己管，不该被用户的动作悄悄改小。
          两个来源都吃完还不够 → 剩下的差额另有来源 → 返回 False 交给硬停。
        """
        try:
            shrink_qty = abs(float(shrink_qty))
        except Exception:                                   # noqa: BLE001
            return False
        if shrink_qty <= 1e-12:
            return False

        # ---- 1. 从真实成交里算加权平仓价与手续费（成交自带，不编）----
        _wsum = 0.0
        _wq = 0.0
        _fee_all = 0.0
        _last_ts = 0
        for f in (used or ()):
            try:
                q = abs(float(f.get("qty") or 0.0))
                p = float(f.get("price") or 0.0)
                c = abs(float(f.get("commission") or 0.0))
                ts = int(f.get("ts") or 0)
            except Exception:                               # noqa: BLE001
                continue
            if q <= 0:
                continue
            if ts > _last_ts:
                _last_ts = ts
            if p > 0:
                _wsum += p * q
                _wq += q
            _fee_all += c
        exit_px = (_wsum / _wq) if (_wq > 0 and _wsum > 0) else 0.0
        exit_ts = _last_ts or int(time.time() * 1000)

        # ---- 2. 按 adopted → pos 顺序把差额平掉 ----
        left = shrink_qty
        done = 0.0
        for _which in ("adopted", "pos"):
            if left <= 1e-12:
                break
            _slot = getattr(self, "adopted_pos" if _which == "adopted" else "pos")
            if not _slot:
                continue
            _have = abs(float(_slot.get("qty") or 0.0))
            if _have <= 1e-12:
                continue
            take = min(_have, left)
            # 手续费按实际吃掉的比例摊：一笔成交可能同时平了别的仓，
            # 整笔记进来会高估这部分的成本（与 `_close_from_user_trades` 同口径）。
            _fee_part = _fee_all * (take / shrink_qty)
            try:
                self._settle_close(
                    _slot, take, exit_px, _fee_part,
                    "实盘对账：交易所比本地账少（人工平仓，按成交流水对齐）",
                    exit_ts=exit_ts, mfe_mae=False,
                    symbol=self.tcfg.symbol,
                    paper=int(_slot.get("paper") or 0),
                    strategy=getattr(self.tcfg, "strategy", ""))
            except Exception as e:                          # noqa: BLE001
                logger.error("[对账] 按成交对齐人工平仓写账失败（不猜，退回硬停）：%s",
                             e, exc_info=True)
                return False
            _rest = sum(abs(float(l.get("qty") or 0.0))
                        for l in (_slot.get("lots") or ()))
            # ★ `_settle_close` 平光时只 pop 掉 `lots`，**不清 `pos["qty"]`**
            #   （清槽是调用方的责任，见 L2053 那支的 `self.pos = None`）。
            #   所以这里必须用 lots 求和判"还剩多少"，直接读 qty 会读到旧值。
            if _rest <= 1e-12:
                if _which == "adopted":
                    self.adopted_pos = None
                else:
                    self.pos = None
            left -= take
            done += take

        if left > 1e-9:
            # 槽里的量比差额还小 —— 这笔减少另有来源，绝不当成人工平仓糊过去
            logger.error("[对账] 人工平仓只对齐了 %.6f，差额还剩 %.6f（来源不明）",
                         done, left)
            return False

        detail = ("%s｜已按交易所成交流水对齐：平掉本地 %.6f @ %s"
                  "（%d 笔成交，费 %.4f），不硬停"
                  % (why, done,
                     ("%.2f" % exit_px) if exit_px > 0 else "价未知(按入场价占位)",
                     len(used or ()), _fee_all))
        logger.warning("[对账] %s —— 按 §13.2 约定视为人工平仓，**不硬停**", detail)
        try:
            self.db.log_risk("manual_position_closed", detail[:300])
        except Exception:                                   # noqa: BLE001
            logger.error("人工平仓事件落库失败（账已对齐，继续）", exc_info=True)
        if self.guard is not None:
            try:
                self.guard.manual_position_closed(detail)
            except Exception:                               # noqa: BLE001
                logger.error("人工平仓的通知通道失败（账已对齐，继续）", exc_info=True)
        return True

    async def _classify_position_delta(self, delta: float):
        """查交易所成交，判这次错配是「人工仓」还是「我们丢了成交回报」。

        返回 ``(结论, 用到的成交)``。三个**保守**决定：

          * 执行器不支持查成交历史（纸面/现货）→ unknown → 照旧硬停
          * 查失败（网络/签名/限频）→ unknown → 照旧硬停
          * 7 天成交凑不出差额 → unknown → 照旧硬停

        绝不因为「查不到」就放宽：放宽等于赌没人动过仓位。
        """
        ex = getattr(self, "ex", None)
        if ex is None or not getattr(ex, "supports_fill_history", False):
            return PROV_UNKNOWN, []
        try:
            fills = await ex.recent_fills()
        except Exception as e:
            logger.warning("[对账] 查成交历史失败，按未知处理（仍会硬停）：%s", e)
            return PROV_UNKNOWN, []
        # ★ 只认「本地账已经认到的那一刻之后」的成交（见 fills_explaining_delta）。
        #   取不到界（0）时退回旧行为：宁可按老口径判，也不要因为查不到
        #   界就把所有归因都变成 unknown（那会让每轮对账都硬停）。
        try:
            floor = int(self.db.last_booked_fill_ts(
                symbol=getattr(self.tcfg, "symbol", "") or "") or 0)
        except Exception as e:                              # noqa: BLE001
            logger.warning("[对账] 取「本地账最后一笔记账时刻」失败，"
                           "本次不设界（仍按旧口径归因）：%s", e)
            floor = 0
        if floor > 0:
            _last = max((int(f.get("ts") or 0) for f in (fills or ())),
                        default=0)
            logger.info("[对账] 差额归因只认 %s 之后的成交"
                        "（本地账最后一笔记账 %s，成交历史最新 %s）",
                        _fmt_ms(floor + 1), _fmt_ms(floor), _fmt_ms(_last))
        return classify_delta(fills, delta, is_ours=self._is_ours,
                              since_ts=floor)

    async def _reconcile_positions(self) -> None:
        """实盘启动对账：数据库记的和交易所实际持仓必须一致，不一致以交易所为准。

        为什么必须以交易所为准：数据库只是一份记账，钱和仓在交易所手里。
        如果这里图省事沿用数据库，就会出现"引擎以为有仓、实际没有"，
        于是止损永远打在一个不存在的仓上——这是能直接亏损的分歧。
        """
        if self.ex.name not in ("live", "spot"):
            return
        try:
            actual = await self.ex.position()
        except Exception as e:
            logger.critical("实盘对账失败，无法确认持仓：%s", e)
            self.last_error = "对账失败：" + str(e)[:120]
            self.last_error_ts = int(time.time() * 1000)
            return
        # ★ 2026-11-24 拆仓后：数据库这边的"应有多少仓"是**两个来源之和**。
        #   交易所只有净持仓，所以对账必须比「系统仓 + 人工仓」的和，
        #   否则一旦两个来源同时存在，每一轮对账都会判成不一致。
        db_qty = 0.0
        db_side = ""
        for _slot in (self.pos, self.adopted_pos):
            if not _slot:
                continue
            # 必须把开仓时接管的零头算进来。
            #
            # 现货账上的余额 = 持仓 + 零头（零头在 _open 里被认领进 pos["dust"]，
            # 平仓时一起卖掉）。如果这里只算 pos["qty"]，账上就永远比数据库多一个
            # 零头的量，差额大于 1e-9 容差 —— 持仓期间每 5 分钟的对账都会判定
            # "不一致"，然后走接管分支把仓位重写一遍：pos["qty"] 被改成账上余额，
            # dust 键丢掉（下一笔平仓就不再回收零头，累积立刻恢复），
            # 入场价也可能被 _cost_basis_from_trades 的加权成本顶替。
            #
            # 实测：开仓后账上 0.00126746、pos["qty"] 0.00125874、dust 0.00000872；
            # 对账一次之后 dust 键消失、pos["qty"] 变成 0.00126746。
            _own = float(_slot["qty"]) + float(_slot.get("dust") or 0.0)
            db_qty += _own * (1 if self._norm_side(_slot["side"]) == "long" else -1)
            db_side = _slot["side"] if not db_side else (
                db_side if db_side == _slot["side"] else db_side + "/" + _slot["side"])
        ex_qty = float(actual["qty"])
        # 分流结论的跨分支载体：else-分支里算一次，硬停块复用（见那里的注释）。
        prov_pre = None
        used_pre = ()

        if abs(ex_qty - db_qty) < 1e-9:
            logger.info("实盘对账通过：持仓 %+.6f 与数据库一致", ex_qty)
            return

        # 零头不是持仓。
        #
        # 现货买入的手续费扣在【基础币】上，到账净额不是 step 的整数倍
        # （买 0.00127 BTC 实际到账 0.00126873）。平仓时按 step 向下取整卖出，
        # 必然留下零头。下一笔买回来又叠在零头上面，于是零头单调累积。
        #
        # 实测（价格 78000，step 0.00001，100U 起）：
        #   第 1 笔后余 0.00000872 BTC -> SpotExecutor.position() 折叠成 0
        #   第 2 笔后余 0.00001746 BTC -> position() 开始把它当真持仓返回
        # 于是这里会判定"交易所不一致"，走进下面的接管分支，
        # 把一个 1.36U 的零头当成真仓位接管下来写进 self.pos。
        #
        # 后果是致命的：引擎用 if self.pos 拦着不重复开仓，
        # 一旦 self.pos 被零头占住，【从此再也不会开新仓】——策略静默失效。
        # 而且日志还会说"拿不到真实成交记录，只能以当前价当成本"，
        # 那笔假盈亏会被记进策略边际统计。
        #
        # 判据：连一笔最小下单都凑不出来的余额，不可能是策略仓位。
        if ex_qty != 0 and not db_qty:
            px_now = float(self.feed.last_price or 0.0)
            dust_notional = abs(ex_qty) * px_now
            min_n = self._min_notional()
            if px_now > 0 and dust_notional < min_n:
                logger.warning("实盘对账：交易所余 %.8f BTC（约 %.2fU）低于最小下单 %.1fU，"
                               "判定为 step 取整零头，不当持仓", ex_qty, dust_notional, min_n)
                return

        logger.critical("实盘对账不一致：数据库 %+.6f(%s)，交易所 %+.6f —— 以交易所为准",
                        db_qty, db_side or "空仓", ex_qty)
        if abs(ex_qty) < 1e-9:
            # 交易所空仓但数据库有仓：把**两个来源**都标记为已平。
            #
            # ★ 两个都要关（2026-11-24 拆仓）：漏掉一个的后果不是"少一条记录"，
            #   而是重启之后那一笔会被当成"交易所有仓、我们没有" —— 于是
            #   系统仓被重新接管成人工仓，归因再次串掉。
            #
            # ★★ 2026-11-25：**先尽力还原真实平仓价**，再退回占位记账。
            #
            #   原来的实现一律写 `exit_price = 入场价`、`fee=0`、`pnl=0`
            #   （见下），那等于把这笔交易记成"打平"。以前它很少被走到，
            #   因为本系统的平仓都会先调 `_close()`/`_pending_close()`
            #   自己记账，走到这里基本只剩"仓在别处消失"。
            #
            #   但一旦策略仓有了交易所侧地板单（reduceOnly STOP_MARKET），
            #   **地板成交就是走这条路**：进程没来得及动作、价格瞬间穿过止损，
            #   交易所替我们平了。这时候若还写"入场价 = 平仓价、盈亏 0"，
            #   等于系统把一次真实亏损记成打平 —— 把风控做成了造假账。
            #
            #   所以按 client_id 反查那张单的真实成交价：
            #     地板单 AI-SLP-<entry_ts>（策略仓）
            #     接管仓 AI-SL-<entry_ts>（人工仓）
            #   查得到就用真价 + 真手续费；查不到才退回占位，并留风险事件。
            # ★ HALT-1（2026-12-03 生产事故）：逐槽记录**结局**，
            #   硬停判据改成用它 —— 不再用本节末尾那个必然非零的旧差额。
            _unpriced = []        # 只能按入场价占位（价未知）→ 说不清怎么消失 → 硬停
            _priced_ours = []     # 由我们自己的地板单/保护单成交 → 漏了回报 → 硬停
            _priced_manual = []   # 由系统外成交（手单）平掉 → 已完成对账 → 不硬停
            for _which in ("pos", "adopted"):
                _slot = getattr(self, "adopted_pos" if _which == "adopted" else "pos")
                if not _slot:
                    continue
                # 先试着还原真实平仓价（地板单/接管止损单成交）
                _real = await self._resolve_closed_slot_price(_slot)
                # ★ B3：优先用**真实成交时间**当出场时间与 MFE 窗口上界。
                #   以前一律 `now`，窗口一直延伸到对账那一刻，把出场之后
                #   的行情也算进 MFE/MAE（实测 #41 多算 3 分 58 秒）。
                _real_ts = int(_real[3]) if _real and len(_real) > 3 else 0
                _xts = _real_ts if _real_ts > 0 else int(time.time() * 1000)
                _mfe, _mae = await self._mfe_mae_from_bars(_slot, _xts)
                if _real:
                    _xp, _xfee, _src = _real[0], _real[1], _real[2]
                    _pnl = (float(_xp) - float(_slot["entry"])) * float(_slot["qty"])
                    if self._norm_side(_slot.get("side")) == "short":
                        _pnl = -_pnl
                    _net = _pnl - float(_slot.get("fee") or 0.0) - float(_xfee or 0.0)
                    logger.warning("[对账] 还原真实平仓：%s %.6f @ %.2f"
                                   "（%s）→ 毛 %+.4f / 费 %.4f / 净 %+.4f",
                                   _slot["side"], float(_slot["qty"]), _xp, _src,
                                   _pnl, float(_xfee or 0.0), _net)
                    # ★ BOOK-1：还原出来的价也要按腿关账 —— 一个槽可能是
                    #   多笔不同价成交拼的，一行记不下（那正是 id=33 的形态）。
                    self._settle_close(
                        _slot, float(_slot["qty"]), float(_xp),
                        float(_xfee or 0.0),
                        "实盘对账：交易所已无此仓（%s）" % _src,
                        exit_ts=_xts,
                        mfe_mae=False, symbol=self.tcfg.symbol,
                        paper=int(_slot.get("paper") or 0),
                        strategy=getattr(self.tcfg, "strategy", ""),
                        mfe_override=_mfe, mae_override=_mae)
                    # ★ HALT-1：这一槽**已经按真实成交价关账**了 —— 先把结局记下来。
                    #   硬停判据不再去问「这笔消失是谁造成的」：问不出来，而且
                    #   上面那句 `_settle_close` 刚把 exit_ts 写成这笔成交的时刻，
                    #   归因的时间界因此被推到它自己身上（见本节末尾的长注释）。
                    _mine = (str(_src).startswith("策略仓地板单")
                             or str(_src).startswith("接管仓保护单"))
                    (_priced_ours if _mine else _priced_manual).append(
                        "%s %s @ %.2f（%s）"
                        % (_which, _slot["side"], float(_xp), _src))
                    if _which == "adopted":
                        self.adopted_pos = None
                    else:
                        self.pos = None
                        # ★ HALT-2（2026-12-04 生产事故）：**只有**这一笔是我们自己的
                        #   地板单/保护单成交的，才能直接清记录 —— 那张单已消耗。
                        #   若它是系统外（手单）平的，地板单**还挂在交易所上**，
                        #   而原来这里无条件清空 = 丢掉唯一句柄：之后价格碰到它
                        #   就会成交，此时系统认为空仓 → 反向开出一笔谁都不认识的仓。
                        #   实测 24h 内 3 次 position_disappeared_unexplained。
                        if _mine:
                            self._system_stop = {}
                        else:
                            await self._cancel_system_stop_order(
                                "仓位已被系统外平掉，撤掉残留地板单")
                    continue
                # 还原不了才退回占位记账 —— 但**不再静默**：留一条风险事件，
                # 因为这条路径记出来的盈亏是 0，不是真实结果。
                self.db.log_risk(
                    "position_closed_unpriced",
                    "%s: 交易所已无此仓，查不到我方平仓单的成交价 → 按入场价占位记账"
                    % _which)
                # ★ HALT-1：价未知 = 我们**确实**不知道仓位是怎么没的 →
                #   这一槽单独构成硬停理由（保护没有变松）。
                _unpriced.append("%s %s qty=%.8f"
                                 % (_which, _slot["side"],
                                    float(_slot["qty"] or 0.0)))
                # ★ BOOK-1：多腿槽必须逐腿关，否则第二腿的行永远开着，
                #   重启后 `_restore_open_positions` 会把它当成还有仓位 →
                #   「库里有仓、交易所没有」的幽灵仓，随后又是一次接管。
                #   `exit_price=0` = 价未知，按各腿自己的入场价占位、盈亏 0。
                self._settle_close(
                    _slot, float(_slot["qty"] or 0.0), 0.0, 0.0,
                    "实盘对账：交易所已无此仓（价未知，按入场价占位）",
                    exit_ts=_xts, mfe_mae=False,
                    symbol=self.tcfg.symbol,
                    # 按这笔仓【原本】的来历记账，不能一律记成真实交易：
                    # 从纸面切到实盘后，库里遗留的纸面仓会走到这条路径。
                    paper=int(_slot.get("paper") or 0),
                    strategy=getattr(self.tcfg, "strategy", ""),
                    # ★ 价未知也要把 MFE/MAE 记准：这一列恰恰是用来判断
                    #   「出场是否过早」的，丢了它这条记录就彻底没有价值。
                    mfe_override=_mfe, mae_override=_mae)
                if _which == "adopted":
                    self.adopted_pos = None
                else:
                    self.pos = None
                    # ★ HALT-2：价未知 = 我们**不知道**这个仓是怎么没的，
                    #   那张地板单极可能还挂在交易所上。原来这里是无条件
                    #   `self._system_stop = {}`，只清本地、不撤交易所，
                    #   句柄一丢下一轮没人再去动它。
                    await self._cancel_system_stop_order(
                        "仓位消失且查不到成交价，撤掉残留地板单")
            # ★ B8（2026-11-27 生产事故）：**这一支必须到此为止**。
            #
            #   原来这里没有 return，两个槽都关掉之后流程继续往下走到
            #   「交易所有仓」的 else 分支：`ex_qty` 还是 0、局部 `db_qty`
            #   还是旧的 0.08（上面只把 self.pos 置 None，没重算它），
            #   于是 delta = -0.08，再被当成「接管一个人工仓」——
            #   交易所当时空仓，根本没有仓可接管。
            #
            #   实测代价（#42）：平仓成交价 60386 明明在流水里，却因为走了
            #   接管分支而从未被查询，-37.84U 的真实亏损记成了 0.0000，
            #   随后 guard 按虚高的权益继续开仓，一路走到回撤 60% 硬停。
            #
            #   ★ 但不能一走了之：「仓库凭空消失」必须**硬停**（风控要求，
            #     tests/test_guard_position_mismatch.py 钉着这条）。
            #     原来那条硬停是靠"漏进 else 分支 → prov=unknown →
            #     position_mismatch"顺带实现的；把漏口堵上，就得显式补回。
            #
            #     判据**刻意区分来源**：差额由系统外成交解释（手单平掉）→
            #     已完成对账，不硬停；解释不了或依据不足 → 硬停。
            #     这与 §13.2 的既有约定一致，也正好是 #42 该走的结论
            #     （它那笔是用户手挂的止损单成交，属于已知原因）。
            #
            # ★★★ HALT-1（2026-12-03 生产事故）：上面那段判据的**自变量是错的**。
            #
            #   它拿 `db_qty` 算差额，而 `db_qty` 是本方法**开头**（循环之前）
            #   累加出来的局部变量 —— 上面那个循环把两个槽都关掉之后，
            #   它一次都没有被更新过。于是这里问的是：
            #
            #       「交易所是 0、我们（旧账）有仓，这个差额是谁平掉的？」
            #
            #   也就是**要求一笔成交去解释我们刚刚在上面亲手关掉、亲手记完账
            #   的那笔平仓**。而 `_settle_close` 会把 `exit_ts` 写成那笔平仓成交
            #   的时刻，`last_booked_fill_ts()` 又取 `MAX(exit_ts)` →
            #   归因的时间界恰好被推到那笔成交**自己**身上；
            #   `fills_explaining_delta` 的判据是 `ts <= 界就跳过` →
            #   那笔成交不合格 → 凑不出差额 → `prov=unknown` → **硬停**。
            #
            #   实测（2026-12-03，当天三次硬停全部命中，不是巧合）：
            #     09:26:58 硬停  floor=09:26:41  该仓平仓成交=09:26:41  逐秒相等
            #     09:42:04 硬停  floor=09:37:36  该仓平仓成交=09:37:36  逐秒相等
            #   而同一秒里 `trades.close_reason` 写的是
            #     「交易所已无此仓（交易所成交流水 1 笔）」= 价已还原、已解释，
            #   `risk_events` 却同时写 `position_disappeared_unexplained` ——
            #   **同一件事被记成「已解释」和「无法归因」**。
            #
            #   自指的根源：那个循环在交易所空仓时**无条件关掉所有槽**，
            #   所以循环之后本地仓位按定义就是 0，再用旧差额去触发
            #   「必须有解释」的保护，必然每次都触发。
            #
            #   所以判据改成**逐槽结局**（循环里已经在记）：
            #     · 只能按入场价占位（价未知）→ 确实不知道仓怎么没的 → 硬停
            #     · 由我们自己的地板单/保护单成交 → 我们漏了回报     → 硬停
            #     · 由系统外成交（手单）平掉   → 已完成对账          → 不硬停
            #   保护没有变松：真的说不清怎么消失的仍然硬停，
            #   只是不再因为自己的记账把界推过去而自指硬停。
            if self.guard is not None:
                if _unpriced:
                    _why = ("实盘对账：仓库在交易所侧消失，且 %d 个仓位查不到平仓"
                            "成交价（只能按入场价占位记账）：%s"
                            % (len(_unpriced), "；".join(_unpriced)))
                    logger.error("[对账] 仓库消失且价未知（%d 个槽），硬停：%s",
                                 len(_unpriced), _why)
                    try:
                        self.db.log_risk("position_disappeared_unexplained",
                                         _why[:300])
                    except Exception:
                        pass
                    try:
                        self.guard.position_mismatch(_why)
                    except Exception:
                        logger.error("仓位消失的告警通道失败（继续）",
                                     exc_info=True)
                elif _priced_ours:
                    _why = ("实盘对账：仓库在交易所侧消失，平仓成交里有**我们自己**"
                            "的单（漏了成交回报）：%s" % "；".join(_priced_ours))
                    logger.critical("[对账] %s", _why)
                    try:
                        self.db.log_risk("position_closed_by_our_stop",
                                         _why[:300])
                    except Exception:
                        pass
                    try:
                        self.guard.position_mismatch(_why)
                    except Exception:
                        logger.error("仓位消失的告警通道失败（继续）",
                                     exc_info=True)
                elif _priced_manual:
                    _detail8 = ("仓库消失由 %d 个槽的系统外成交解释（%s），"
                                "已按真实成交价关账、按 §13.2 记事件、不硬停"
                                % (len(_priced_manual),
                                   "；".join(_priced_manual)))
                    logger.warning("[对账] %s", _detail8)
                    try:
                        self.db.log_risk("manual_position_adopted", _detail8)
                        self.guard.manual_position_adopted(_detail8)
                    except Exception:
                        logger.error("仓位消失事件的记录通道失败（账已修正，继续）",
                                     exc_info=True)
                else:
                    # 没有槽可关（理论上到不了：上面已判过 ex_qty==0 且 db_qty!=0）
                    logger.info("[对账] 仓位消失：没有待关的槽，无需处置")
            return
        else:
            # 交易所有仓、而我们记的不一致。**先判这笔差额是谁造成的，
            # 再决定怎么记账** —— 顺序反了就会把系统自己的漏账成交
            # 记成人工仓（11-20 自检单成交没落账，就是这么被接管的）。
            delta = ex_qty - db_qty
            prov, used = await self._classify_position_delta(delta)
            # ★ 无论判不判得出来源，**账都必须先修对**。
            #
            #   这里有过一个想当然的写法：只有 prov==MANUAL 才接管，
            #   判不出来就不动账。那样 db_qty 会停在 0，引擎以为自己空仓 ——
            #   交易所有真仓、本地没仓，等于仓位既没有止损、还可能再开一笔
            #   叠加在上面。比"记错来源"危险得多。
            #   所以：接管照做（本地认知必须等于交易所），
            #   而"要不要停下来等人查"是下面硬停块单独的判断。
            prov_pre, used_pre = prov, used
            # ★★ 先把**与交易所方向相反的本地仓**关掉（账先修对）。
            #
            #   漏掉这一步的后果（2026-11-24 我重构时就漏过一次，
            #   被 tests/test_equity_outage.py 逮住）：
            #   库里记空头 -0.001、交易所是多头 +0.001，
            #   于是同时留下「空头 0.001」和「接管多头 0.002」两笔账 ——
            #   合计恰好等于交易所净量，对账反而显示"一致"，
            #   但引擎实际持有一多一空两笔互相抵消的仓：
            #   出场规则各自算各自的，止损/止盈全部错位。
            #   交易所只有一个净持仓，本地账也**只能有一个方向**。
            _ex_side = "long" if ex_qty > 0 else "short"
            for _which in ("pos", "adopted"):
                _slot = (self.adopted_pos if _which == "adopted" else self.pos)
                if not _slot:
                    continue
                if self._norm_side(_slot.get("side")) == _ex_side:
                    continue
                logger.critical(
                    "[对账] 本地 %s 仓与交易所方向相反（本地 %s %.6f / 交易所 %s），"
                    "按交易所为准关账", _which, _slot.get("side"),
                    float(_slot.get("qty") or 0.0), _ex_side)
                try:
                    # ★ BOOK-1：逐腿关账（价未知 → 按各腿入场价占位，盈亏 0）
                    _dts = int(time.time() * 1000)
                    _dm, _da = await self._mfe_mae_from_bars(_slot, _dts)
                    self._settle_close(
                        _slot, float(_slot.get("qty") or 0.0), 0.0, 0.0,
                        "实盘对账：方向与交易所相反，按交易所为准",
                        exit_ts=_dts, mfe_mae=False,
                        symbol=self.tcfg.symbol,
                        paper=int(_slot.get("paper") or 0),
                        strategy=getattr(self.tcfg, "strategy", ""),
                        mfe_override=_dm, mae_override=_da)
                except Exception:
                    logger.error("[对账] 关账失败（方向冲突，继续）", exc_info=True)
                if _which == "adopted":
                    self.adopted_pos = None
                else:
                    self.pos = None
            # 反向的账关完之后，本地剩下的都是同向仓，重算差额。
            db_qty = 0.0
            for _slot in (self.pos, self.adopted_pos):
                if not _slot:
                    continue
                db_qty += (float(_slot["qty"]) + float(_slot.get("dust") or 0.0)) * (
                    1 if _slot["side"] == "long" else -1)
            delta = ex_qty - db_qty
            # ★★ OWN-1（2026-11-25 生产事故）：**归属优先于接管**。
            #
            #   对账每 5 分钟跑一次（`_step` 里 `now_ms - last >= 300000`），
            #   而挂单成交落账挂在 5m 收盘状态机里（`_pending_book_fill`）。
            #   两者谁先到纯看时序 —— 对账完全可能先到。
            #
            #   21:31:05 我方 `AI-pend-60381fb96c6eba86` 成交 0.01@58437；
            #   21:35:06 对账先看到「交易所 +0.01 / 数据库空仓」，
            #   按 §13.2 判成【人工仓接管】；21:35:07 状态机才发现已成交，
            #   但此刻 `adopted_pos` 已经占住这笔量 → 挂单动作被 suppressed，
            #   并把状态强行压回 EXPECTED。
            #   后果：这笔仓**永久**脱离策略管理 —— 不读 5m 收盘阶梯、
            #   不判策略出场，只享受接管仓的盘中价熔断，最后在 57454.6 被扫掉，
            #   扫完立刻反弹到 58698。
            #
            #   判据只能问交易所：我方这张单到底成交了多少。
            #   有成交 → 先按策略仓落账，再重算差额；差额被吃掉就什么都不接管。
            #   这不是"多接管一道保险"，而是**归属优先于接管**这条不变量：
            #   同一份量不许同时被记成「策略仓」和「人工仓」。
            if abs(delta) > 1e-9 and await self._attribute_own_fills():
                _db2 = 0.0
                for _slot in (self.pos, self.adopted_pos):
                    if not _slot:
                        continue
                    _db2 += (float(_slot["qty"])
                             + float(_slot.get("dust") or 0.0)) * (
                        1 if _slot["side"] == "long" else -1)
                logger.warning(
                    "[对账] 先落账了我方挂单成交：本地账 %+.6f → %+.6f，"
                    "差额 %+.6f → %+.6f（不再判人工仓接管）",
                    db_qty, _db2, delta, ex_qty - _db2)
                db_qty = _db2
                delta = ex_qty - db_qty
            # ★ "交易所比本地账少"必须用**符号关系**判，不能用 `delta < 0`：
            #   空头仓 delta 天然是负数（ex=-0.00127、db=0 → delta=-0.00127），
            #   用 sign(delta) 会把这笔正常的空头接管误判成"疑似部分被平"，
            #   直接 return 掉 —— 引擎于是以为自己空仓，而交易所真有空头。
            #   正确判据：本地账非空、且差额方向与交易所净持仓方向相反，
            #   才说明「账上记的比交易所多」（被部分平/被强平）。
            #
            # ★ B8（2026-11-27）：`delta * ex_qty < 0` 这个式子有个洞 ——
            #   ex_qty == 0 时乘积恒为 0，**永远不满足** < 0。
            #   而「交易所空仓、本地有仓」恰恰是最该拦住的一态。
            #   上面那支现在会 return，但这条判据本身也要能独立成立：
            #   本地有仓 + 交易所空仓 = 仓变小，绝不允许走到接管分支。
            #   （本地账减到 0 是"被平掉"，不是"要接管"，语义没有中间地带。）
            if db_qty != 0 and (delta * ex_qty < 0 or abs(ex_qty) < 1e-9):
                # 交易所比本地账**少**：有人（或强平）平掉了一部分，而我们的账
                # 还记着全额。
                _msg = ("实盘对账：交易所比本地账少 %.6f（本地 %+.6f / 交易所 %+.6f），"
                        "疑似部分被平，需人工核查" % (abs(delta), db_qty, ex_qty))
                logger.critical(_msg)
                try:
                    self.db.log_risk("position_shrunk_externally", _msg[:300])
                except Exception:
                    pass
                # ★★ 2026-12-01（用户裁决 A）：**硬停之前必须先问「这笔减少是谁造成的」**。
                #
                #   用户原话：「有一个持仓不一致硬停正在挡住所有开仓，这个还有必要吗？
                #   这个不就是账户模块范围内的职责吗？」
                #
                #   他指出的不对称是真实存在的：同一个函数里，手工**开仓**早就有
                #   来源分流（`_classify_position_delta` → PROV_MANUAL → 接管、
                #   记事件、继续交易），而手工**平仓**在这里直接被硬停 + return，
                #   连问都不问。§13.2 说「用户会持续在手机上下单，这是约定好的
                #   正常工作方式」—— 下单和平仓是同一个动作的两半。
                #
                #   而且硬停的实际效果比"保护"更糟：持仓还挂在交易所上跑，
                #   系统却不再管它（止损/止盈全停摆），同时所有新开仓被挡死。
                #   「账到底有多少」是账户模块的事实问题，不该用「停止交易」回答。
                #
                #   但**不能一律放行**：如果解释这笔减少的成交里有我们自己的单，
                #   那是我们漏了成交回报 —— 必须照旧硬停。查不到差额来源
                #   （执行器不支持成交历史 / 网络失败 / 凑不出量）同样硬停。
                #   `_classify_position_delta` 的 docstring 就写着这三个保守决定。
                _prov_s, _used_s = await self._classify_position_delta(delta)
                if _prov_s == PROV_MANUAL:
                    if await self._align_manual_shrink(abs(delta), _used_s, _msg):
                        return
                    # 对齐不了（槽里没有 lot / 量对不上）→ 不许猜，落到下面的硬停
                    logger.error("[对账] 差额来源是人工平仓，但本地账无法按成交对齐，"
                                 "照旧硬停（不猜）")
                elif _prov_s == PROV_OURS:
                    logger.critical("[对账] 这笔减少里有**我们自己的单**成交 —— "
                                    "我们漏了成交回报，必须硬停")
                    try:
                        self.db.log_risk(
                            "position_shrunk_by_own_fill",
                            ("解释差额 %+.6f 的成交里有已登记的我方单（%d 笔）"
                             % (delta, len(_used_s or ())))[:300])
                    except Exception:
                        pass
                if self.guard is not None:
                    try:
                        self.guard.position_mismatch(_msg)
                    except Exception:
                        logger.error("部分被平的告警通道失败（继续）", exc_info=True)
                return
            if abs(delta) < 1e-9:
                return
            if True:
                # ---- §13.2：接管为【人工仓】----
                side = "long" if delta > 0 else "short"
                qty_delta = abs(delta)
                # ★ 增量的入场价必须用**成交记录**加权算，
                #   不能用 actual["entry"] —— 那是整笔净持仓的均价，
                #   里面混着系统仓的成本。用它会把两个来源的成本再次搅在一起。
                entry = 0.0
                _wsum = 0.0
                _wqty = 0.0
                for f in (used or ()):
                    _q = abs(float(f.get("qty") or 0.0))
                    _p = float(f.get("price") or 0.0)
                    if _q > 0 and _p > 0:
                        _wsum += _p * _q
                        _wqty += _q
                if _wqty > 0:
                    entry = _wsum / _wqty
                    logger.info("[对账] 接管增量 %+.6f 的入场价按 %d 笔成交加权 = %.2f",
                                delta, len(used or ()), entry)
                if entry <= 0:
                    # 成交里没有价（理论上不会）→ 退回交易所均价再退回现价
                    entry = float(actual.get("entry") or 0.0)
                if entry <= 0:
                    # ★ 现货查不到开仓价（交易所只记余额），先用真实成交记录
                    #   算加权成本。这一步**不能省**（2026-11-24 我重构时漏过一次，
                    #   被 tests/test_takeover_no_entry.py 逮住）：少了它，
                    #   接管成本会退回当前价，止损跟着挪到一个假成本上，
                    #   而且平仓时算出的盈亏全按估算值结算，边际统计全废。
                    entry = await self._cost_basis_from_trades(ex_qty)
                    if entry > 0:
                        logger.warning("交易所持仓 %+.6f 无开仓价（现货特性），"
                                       "已按真实成交记录算出成本基准 %.1f",
                                       ex_qty, entry)
                if entry <= 0:
                    entry = float(self.feed.last_price or 0.0)
                    if entry > 0:
                        logger.critical(
                            "接管持仓 %+.6f 时【拿不到真实成交记录】，只能以当前价 %.1f 当成本。"
                            "此后再平仓，盈亏会按这个估算值结算，不是真实成本——"
                            "该笔盈亏不应计入策略边际统计", ex_qty, entry)
                        try:
                            self.db.log_risk(
                                "adopt_estimated_entry",
                                "成交历史不可用，以现价 %.1f 接管 %.6f" % (entry, ex_qty))
                        except Exception:
                            pass
                if entry <= 0:
                    logger.critical("接管持仓失败：既无开仓价也无行情价，放弃接管")
                    return
                # ★ 接管的仓位【一律给一个真实的熔断止损】（第 129 轮）。
                #
                # 原来这里对唐奇安给 0.0，理由是"不能凭空造一条回测里不存在的规则"。
                # 那个理由对【策略自己开的仓】成立，对【接管来的仓】不成立：
                # 它不是回测里的任何一笔，本来就没有策略依据，也就谈不上"偏离回测"。
                #
                # 而 stop=0.0 的实际效果是 `price <= 0` 恒为假 —— 这笔仓完全没有兜底，
                # 跌掉 90% 引擎也不会动一下，看板上还把 stop 显示成 0.0。
                #
                # 用户明确要求：人工仓不判策略出场，但要保留熔断止损。
                #
                # ★★ 2026-11-24 修正：**不能直接用 `trend_stop_pct` 当价格跌幅。**
                #
                #   生产实测（22 倍杠杆，0.032 BTC @ 60880，权益 114U）：
                #       逐仓爆仓价 58356（距入场 4.15%）
                #       旧止损     45660（距入场 25.00%）← trend_stop_pct 直接当价格 %
                #   止损比爆仓价还低 12696 点 = 0.17 倍爆仓距离。
                #   **价格永远先到 58356 爆仓，45660 一次都不可能触发。**
                #   这不是"止损太远"，是一句永远不会兑现的话 ——
                #   比没有止损更糟，因为看板上它显示成"保护已设好"。
                #
                #   歧义来自 `trend_leverage = 1.0` 的历史设计：1 倍杠杆下
                #   「价格跌 25%」和「保证金亏 25%」是同一个数，两种理解
                #   恰好等价，问题从未暴露。上了 22 倍杠杆才分家。
                #
                #   现在改成**唯一正确口径**：止损距离 = 爆仓距离 / 安全倍数
                #   （`sizing.derive().max_stop_distance_pct`）。这个公式本来
                #   就写在仓库里、给挂单策略用（1.618%），且天然满足
                #   「止损永远先于爆仓」，不需要另立一套规则。
                # ★★ 2026-11-30 用户裁决 C：**不再派生止损单**。
                #   用户原话：「我希望系统对我的手工单，止损不要动我的，
                #   我自己管理，止盈你来接管」。
                #
                #   以前这里按 `_stop_distance_pct()` 推 1.6182% 并在交易所挂
                #   一张 STOP_MARKET，而那个公式假设的是配置杠杆（≈22×）。
                #   账户实际 69×、真实爆仓距离 ≈1.03% —— 推出来的止损落在
                #   **爆仓价外面**，那张单永远不会成交：看板上显示"保护已设好"，
                #   实际是一句永远不兑现的话，比没有止损更糟
                #   （这个仓库的硬规矩：禁止静默伪造状态）。
                #
                #   现在：没有止损价就**不造**。守卫侧同时关闭 P0/P1/棘轮
                #   （见 `position_guard.decide` 的 `_no_stop` 分流），
                #   止盈侧（P2 结构离场 / P3 分批止盈 / MFE 回撤 / 5m 振幅）照常。
                #   系统侧那张旧单会被 `_sync_adopted_stop_order` 自动撤掉
                #   （它见 stop<=0 就撤），所以不会留下一张假保护。
                stop = 0.0
                logger.warning(
                    "[对账] 接管仓没有止损价 → 按裁决**不派生止损单**："
                    "止损由你自己在交易所侧管理，系统只接管止盈。"
                    "本仓目前没有系统侧保护位（会记一条 adopted_no_stop）")
                try:
                    self.db.log_risk(
                        "adopted_no_stop",
                        "接管仓无止损价，按裁决不派生（stop=0）；"
                        "止损由用户管理，系统只接管止盈")
                except Exception:
                    pass
                # ★ 合并规则：只允许同向累加（用户分几次加仓是正常的）；
                #   反向意味着用户先平再反手，那是「关掉旧仓 + 开新仓」两件事，
                #   不能用一次"合并"糊过去 —— 拒绝并交给人工。
                if self.adopted_pos and self._norm_side(
                        self.adopted_pos.get("side")) != side:
                    _msg = ("实盘对账：人工仓方向变了（内存 %s %s / 交易所 %s %+.6f），"
                            "拒绝自动合并，需人工核查"
                            % (self.adopted_pos.get("side"),
                               self.adopted_pos.get("qty"), side, delta))
                    logger.critical(_msg)
                    try:
                        self.db.log_risk("adopted_side_flip", _msg[:300])
                    except Exception:
                        pass
                    if self.guard is not None:
                        try:
                            self.guard.position_mismatch(_msg)
                        except Exception:
                            logger.error("方向冲突的告警通道失败（继续）", exc_info=True)
                    return
                # ★ 每笔接管都写一条独立的 trade 记录（不合并成一条），
                #   溯源时才能看到"用户 19:39 买了多少、21:10 又加了多少"。
                #
                # ★★ BOOK-1：这条记录的时间戳**必须**和下面 lot 的 ts 完全一致。
                #   分笔结算靠 (entry_ts, side) 找回这一腿对应的行；两个
                #   `int(time.time()*1000)` 分别取就会差 1ms，于是平仓时
                #   找不到行、UPDATE 影响 0 行、那行永远开着 → 对账硬停。
                _now = int(time.time() * 1000)
                # ★ ERM-A4：在这一刻把「谁开的」钉死。
                #   接管之后 open_reason 一律是 ADOPT_REASON，光看它分不出
                #   「人工手动开的」和「系统开的、只是被重新接管了一次」——
                #   实测 18 笔 donchian 系统仓就是这么被误标成人工的。
                #   来源只能问交易所：差额是否由我方 AI- 前缀单解释。
                #   查不清就写 unknown，绝不猜（标错了，"策略到底赚不赚钱"
                #   这个结论就整个不可信）。
                _used_k = ()
                try:
                    _prov, _used_k = await self._classify_position_delta(delta)
                except Exception as e:                       # noqa: BLE001
                    logger.warning("[对账] 判定持仓来源失败，记 unknown：%s", e)
                    _prov = PROV_UNKNOWN
                # ★ B2（2026-11-27 审查发现）：这里必须**翻译**，不能直接塞 _prov。
                #   `_classify_position_delta` 返回的是 {manual, ours, unknown}，
                #   其中 `ours` 在来源语义上就是"系统开的"；而消费方
                #   （live_ledger.mark_source / 看板三态）只认
                #   {system, manual, unknown}。
                #   直接塞 `ours` 的后果：匹配不上三态 → 落到兜底分支 →
                #   又按 open_reason=='实盘对账接管' 判成"接管"。
                #   也就是说 ERM-A4 对系统仓**从未真正生效过**。
                _org = _prov_to_origin(_prov)
                # ★★ 2026-12-15：把**形态归属**带进接管仓 —— 只有能归因到我们
                #   自己的计划时才带，归不出来一律空串（人工单不许被伪装成策略单）。
                #
                #   为什么必须做（缺陷取证，别再被那段旧注释骗了）：
                #     `_step_adopted_exit` 里那处接管仓的 5m 振幅止盈（原 7505 行）
                #     按 manual=True 算（policy.SURGE_AMPLITUDE_PTS_MANUAL = 1100 点），
                #     而且**不查 kind**。「接管仓按构造不可能是策略仓」这个假设
                #     已经被本仓库自己的记录推翻：原文 engine.py:4557-4559
                #     「实测 18 笔 donchian 系统仓就是这么被误标成人工的」、
                #     engine.py:4262「11-20 自检单成交没落账，就是这么被接管的」。
                #     于是策略仓一旦被接管，就会按人工尺子被公共止盈砍掉右尾 ——
                #     policy.py:249 那类失效换了入口。
                #
                #   来源优先级（归不出就留空，**不许填默认值**）：
                #     ① 成交的 client_id → pending_client_id() 精确反推 thesis_id
                #        → 那条计划记录里的 kind（pending_theses.kind 是落库真相）；
                #     ② 任何一步查不到 → ""。
                #   `used` 用的是**这一次**归因实际用到的那几笔成交（同一份证据），
                #   不用更早那次归因的结果：两次之间成交历史可能已经变了。
                _adopted_kind = (_kind_from_fill_client_ids(_used_k, self._kind_of_client_id)
                                 if _org == ORIGIN_SYSTEM else "")
                # ★ 落库那一列用「本次归因到的」或「槽里已经知道的」：
                #   trades 一行 = 一个 lot，重启时 `_pos_from_row` 取的是
                #   **最新那一行**的 kind（engine.py:2522 `pos = dict(newest)`）。
                #   所以后续某次加仓若这次归不出来（写成空串），
                #   它会把先前落库的真 kind 在重启后抹掉 —— 那不是「不猜」，
                #   那是**丢证据**。人工仓本来就没有 kind，这里仍然留空。
                _kind_persist = _adopted_kind or _slot_kind(
                    getattr(self, "adopted_pos", None))
                if _adopted_kind:
                    logger.warning("[对账] 这笔接管差额归因到我们自己的计划：kind=%s"
                                   "（公共止盈豁免按它查）", _adopted_kind)
                self.db.log_trade({
                    "symbol": self.tcfg.symbol, "side": side, "qty": qty_delta,
                    "entry_ts": _now, "entry_price": entry,
                    "stop_price": stop, "target_price": 0.0,
                    "open_reason": ADOPT_REASON, "paper": 0,
                    "strategy": self.tcfg.strategy,
                    "origin": _org,
                    # ★ 落库也要带 kind：`_pos_from_row` 重启时按这一列还原接管仓，
                    #   不写的话「本次豁免」会在下一次重启后静默消失 ——
                    #   而失忆的方向是多平一笔仓（见 _pos_from_row 的 2026-12-14 注释）。
                    "kind": _kind_persist,
                    "max_hold_bars": 10 ** 9 if self._is_chan()
                    else self.tcfg.max_hold_bars})
                # ★ 注意：`_now` 在上面（log_trade 之前）就取好了，
                #   这里**不许**再取一次 —— lot.ts 必须等于那一行的 entry_ts，
                #   否则平仓时按 (entry_ts, side) 找不到这一腿的行。
                if self.adopted_pos:
                    # ★ BOOK-1：加仓是**新增一个 lot**，不是改写整笔的均价。
                    #   以前这里只改 qty/entry，而库里已经写了第二条行
                    #   （上面那个 log_trade），于是同一笔仓在库里出现两次：
                    #   一条「0.02 @ 58437」（假，entry 只是第一腿的价）、
                    #   一条「0.01 @ 57677」（真，但永远不参与结算）。
                    #   现在 lot 列表是唯一口径：qty/entry/fee 全由它汇总。
                    self._push_lot(self.adopted_pos, qty_delta, entry, _now,
                                   fee=0.0)
                    # ★ 2026-12-15：这一次差额能归因到我们的计划时，把 kind 补进槽里。
                    #   为什么加在「合并」这条路上：认领/记账失败往往要过几轮对账才
                    #   补得回成交证据，第一次接管时 kind 可能还是空串。空串在接管仓那条
                    #   路径上等于「按人工仓 1100 点尺子平仓」—— 补不回就等于没修。
                    #   归不出来时 _adopted_kind_apply 什么都不写（人工单保持空 kind）。
                    _adopted_kind_apply(self.adopted_pos, _adopted_kind)
                    logger.warning("[对账] 人工仓加仓：%.6f @ %.2f → 合计 %.6f，"
                                   "均价 %.2f（%d 个 lot）",
                                   qty_delta, entry, self.adopted_pos["qty"],
                                   self.adopted_pos["entry"],
                                   len(self.adopted_pos.get("lots") or []))
                else:
                    self.adopted_pos = {
                        "side": side, "qty": qty_delta, "entry": entry,
                        "stop": stop, "target": 0.0, "entry_ts": _now,
                        "bars": 0, "best": entry, "worst": entry,
                        "trade_id": None,
                        "max_hold_bars": 10 ** 9 if self._is_chan()
                        else self.tcfg.max_hold_bars,
                        "open_reason": ADOPT_REASON,
                        # ★ B2（2026-11-27 审查发现）：来源必须跟着持仓对象走。
                        #   这一行原来缺 origin —— 而 `_settle_close` 之后的
                        #   「部分减仓重记」路径（见 `pos.get("origin")` 那处）
                        #   要靠它把来源写进新行。缺了它，减仓后那行的 origin
                        #   变成空串，看板又退回按 open_reason 猜来源，
                        #   ERM-A4 在最需要的场景（接管仓）下等于没修。
                        "origin": _org,
                        # ★★ 2026-12-15：形态归属跟着持仓对象走（与 origin 同一个理由）。
                        #   能归因到我们自己的计划时填那条计划的 kind，归不出来就是空串。
                        #   消费方是 7505 那条 5m 振幅止盈：空 kind → 不豁免 →
                        #   仍然按人工仓 1100 点执行（人工单行为**一点没变**）。
                        "kind": _adopted_kind,
                        # 接管的仓位是交易所上本来就有的，它的开仓手续费
                        # 我们客观上不知道（可能是人工买的、或早于本系统上线）。
                        # 记 0 是诚实的下界，不是漏写——但代价是这笔的盈亏
                        # 会系统性偏乐观（少了开仓成本）。显式写出来，
                        # 免得以后有人看到缺项以为是 bug 又去改。
                        #
                        # 注意：这个 0 只影响【这一笔的入场成本】。
                        # 平仓时 fill.fee 那一侧的手续费曾经因为 ACK 回报
                        # 整段漏成 0（见 exchange/live.py 的 _fill_truth），
                        # 那是另一个 bug，已单独修。
                        "fee": 0.0,
                        # ★ BOOK-1：lot 列表是唯一口径（见 _push_lot）。
                        "lots": [{"qty": abs(qty_delta), "entry": float(entry),
                                  "ts": _now, "fee": 0.0}]}
                    logger.critical("[对账] 接管人工仓：%s %.6f @ %.2f（熔断 %.2f）",
                                    side, qty_delta, entry, stop)

                # ★ 2026-11-25（用户裁决）：接管的那一瞬就要挂上交易所侧保护单。
                #   放在对账里而不是等 `_step`，是因为对账可能在启动时跑，
                #   而 `_step` 的第一轮要等行情；抄底仓 10 分钟内就可能遇到
                #   超级大波动，那段时间里裸奔的敞口没有第二次机会。
                #   幂等：已在 `_sync_adopted_stop_order` 里做「已对齐不发请求」，
                #   重复调用只多一次本地比较。
                if self.adopted_pos:
                    _px = float(getattr(self.feed, "last_price", 0.0) or 0.0)
                    await self._maintain_adopted_protection(_px)

                # 策略仓同理：重启后本地有仓（从 trades 表重建）而交易所侧
                # 可能没有地板单 —— 这条路径必须在 `_step` 第一轮之前就补上。
                if self.pos:
                    _px2 = float(getattr(self.feed, "last_price", 0.0) or 0.0)
                    try:
                        await self._maintain_system_protection(_px2)
                    except Exception as e:               # noqa: BLE001
                        logger.error("[对账] 重启后补地板单失败（下一 tick 重试）：%s", e)
                    # ★ T153：重启后交易所上可能还有那张限价止盈单（内存空了
                    #   不等于单子没了）。不认回来的话下一 tick 会重挂，
                    #   而重复 clientOrderId 会被 -4116 拒。
                    try:
                        await self._maintain_system_target(_px2)
                    except Exception as e:               # noqa: BLE001
                        logger.error("[对账] 重启后补止盈单失败（下一 tick 重试）：%s", e)

        # guard.notify 可能本身是 None：没配 AI_FEISHU_WEBHOOK 时
        # feishu_notifier() 返回 None，Guard 把它原样存进 self.notify。
        # Guard.alert() 里检查了这一点，但这里直接调用就会 TypeError，
        # 而且崩在 reconcile_live() 中间——等于启动对账整体失败，
        # 孤儿仓位永远接不过来。生产配了 webhook 所以没暴露。
        # ★ 第 6 条闸「持仓与账户不一致 -> 硬停」必须真的踩下去（第 115 轮）。
        #
        # 以前这里只 notify 一句就继续跑了。而文档写的是
        # 「真金白银时对账不一致 = 必须先查」——不一致意味着我们不知道
        # 真实敞口是多少，这时候继续交易等于在不懂的仓位上叠加下注。
        #
        # 三类真实成因，每一种都要人看：
        #   1. 下单超时但交易所已成交，回报丢了（12s 超时就会走到这里）
        #   2. 有人在手机 App 上手工买卖
        #   3. 交易所侧强平/风控
        #
        # 位置放在【接管/平账完成之后】：先把本地认知修到和交易所一致，
        # 再停下来。反过来的话，硬停会让 reconcile 提前返回，
        # 本地账永远修不正，而持仓还在交易所上跑。
        if self.guard is not None:
            why = ("实盘对账不一致：数据库 %+.6f(%s)，交易所 %+.6f —— "
                   "已按交易所修正，停止开新仓等待人工核查"
                   % (db_qty, db_side or "空仓", ex_qty))
            # ★ 这里曾经是 guard.notify("一句话") —— 少传一个参数（第 129 轮）。
            #
            # 生产上的 notifier 是 feishu_notifier() 返回的 _send(title, body)，
            # 两个位置参数都必填，于是每一次"对账不一致"都在这里抛
            #   feishu_notifier.<locals>._send() missing 1 required positional argument: 'body'
            #
            # 后果不是"少发一条消息"：异常直接冒泡出 reconcile_live()，
            # 下面是 mark_reconciled()，再下面（周期对账）只会记一条
            # reconcile_failed 就继续——等于每 5 分钟报一次错、什么都没修好。
            # 生产实证：risk_events 里 16 条 reconcile_failed，全是这个字符串
            # （11-11 14 次 + 11-12 2 次）。
            #
            # 为什么 position_mismatch(why) 自己够了、这条是多余的：
            # 它内部走 _halt_hard -> _event(alert=True)，_event 里已经
            # 用【正确的两个参数】发过飞书，而且已经 try/except 包好。
            # 重复发一遍只会让同一件事在群里出现两次。
            #
            # 但"删掉多余的 notify"还不够：通知这条路以后换个实现
            # （webhook 超时、DNS 失败、模板 KeyError）仍然可能抛，
            # 而它【绝不能反过来把对账搞崩】——对账修的是本地账本，
            # 是全系统唯一敢说"我到底有多少仓"的地方。
            # 所以 position_mismatch 这一整段也兜住：账必须先修对。
            #
            # ★ 2026-11-19：硬停之前必须**先分清这笔错配是谁造成的**。
            #
            #   用户 2026-11-13 在手机上手工买了 0.15 BTC（harvest 到 four
            #   次接管：0.06 → 0.09 → 0.12 → 0.15），系统每轮接管完就
            #   position_mismatch() 硬停自己一次，而 kind="mismatch" **永不
            #   自动解除** —— 于是那一次硬停一直挂到 11-19，期间策略再也
            #   没有开过仓。用户的原话：「不带 AI- 的七笔单是我人工做的，
            #   而且我还会持续做」。
            #
            #   这与 §13.2 的约定直接冲突：手工仓只接管、不判策略出场、
            #   保留熔断止损，**不是故障**。所以这里按错配差额的**成交来源**
            #   分流：差额全由系统外的成交解释 → 人工仓 → 只记事件+通知；
            #   只要有一笔是我们自己的（`AI-` 前缀）→ 真漏账 → 照旧硬停；
            #   查不到/凑不出差额 → unknown → 照旧硬停（保守，不猜）。
            # ★ 分流结果在 else-分支里已经算过一次了（拆仓后接管前必须先判来源）。
            #   这里复用，不重复查交易所成交：查两次不只浪费配额，
            #   两次之间成交可能变化，会出现「接管用的是 A 结论、硬停用的是
            #   B 结论」这种自相矛盾。
            if prov_pre is None:
                delta = ex_qty - db_qty
                prov, used = await self._classify_position_delta(delta)
            else:
                prov, used = prov_pre, used_pre
                delta = ex_qty - db_qty
            if prov == PROV_MANUAL:
                detail = ("已接管人工持仓：数据库 %+.6f(%s)，交易所 %+.6f，"
                          "差额 %+.6f 全部来自 %d 笔系统外成交（%s~%s）"
                          % (db_qty, db_side or "空仓", ex_qty, delta,
                             len(used),
                             _fmt_ms(used[-1]["ts"]) if used else "?",
                             _fmt_ms(used[0]["ts"]) if used else "?"))
                logger.warning("[对账] %s —— 按 §13.2 约定接管，"
                               "不判策略出场、保留熔断止损，**不硬停**", detail)
                try:
                    self.db.log_risk("manual_position_adopted", detail)
                except Exception:
                    logger.error("人工仓事件落库失败（账已修正，继续）",
                                 exc_info=True)
                if self.guard is not None:
                    try:
                        self.guard.manual_position_adopted(detail)
                    except Exception:
                        logger.error("人工仓接管的通知通道失败（账已修正，继续）",
                                     exc_info=True)
            elif prov == PROV_UNKNOWN:
                # ★★ T215（2026-12-10）：来源判不出来 → **纳管 + 标注**，不硬停。
                #
                #   病根不在「账错了」，而在「账对了却说不清来历」。生产实证：
                #   用户手工开空 0.04，引擎已按交易所把账修正，却因为凑不出
                #   是哪笔成交造成的而硬停，机器人静默 12 小时。
                #   硬停要防的是「不知道敞口」；纳管之后我们恰恰知道敞口。
                #
                #   ★ 但这一条不能顺手把 PROV_OURS 也放过去（见下面的 else）：
                #     差额里有我方单 = 我们漏了成交回报 = 账真的错了。
                _u = ("已纳管来源不明的持仓：数据库 %+.6f(%s)，交易所 %+.6f，"
                      "差额 %+.6f 无法归因（成交历史不足或查询失败）——"
                      "继续交易，但需人工确认这笔仓的来源"
                      % (db_qty, db_side or "空仓", ex_qty, delta))
                logger.warning("[对账] %s；接管仓没有交易所侧止损（只撤不挂）", _u)
                try:
                    self.db.log_risk("position_adopted_unknown_origin", _u[:300])
                except Exception:
                    logger.error("来源未知接管的事件落库失败（账已修正，继续）",
                                 exc_info=True)
                # 标注：这笔仓的来历我们不知道，别让后续判断以为它是清楚的
                if self.adopted_pos:
                    self.adopted_pos["origin"] = "unknown"
                    self.adopted_pos["origin_unknown_ts"] = int(time.time() * 1000)
                    self.adopted_pos["needs_confirm"] = True
                try:
                    self.guard.position_adopted_unknown_origin(_u)
                except Exception:
                    logger.error("来源未知的告警通道失败（账已按交易所修正，继续）",
                                 exc_info=True)
            else:
                # ★★ 红线（T215 不许动）：差额里有我方 AI- 前缀的单 = 我们漏了
                #   成交回报，账是**真的错了**，继续交易等于在错账上加注。
                logger.critical("[对账] 无法判定差额 %+.6f 的来源，且含我方成交"
                                "（成交历史不足或查询失败），按未知处理并硬停",
                                delta)
                try:
                    self.guard.position_mismatch(why)
                except Exception:
                    logger.error("对账不一致的告警通道失败（账已按交易所修正，继续）",
                                 exc_info=True)

        # 对账已经完成，而且我们【已经站在趋势里】——没有"补上车"这回事了。
        # 不清这个标志的话它会一直挂着（接管路径不经过 _open，而 _open 才是
        # 正常清标志的地方），于是这笔仓一旦被 25% 熔断平掉、价格却还在
        # SMA 上方，startup_entry 会立刻把仓补回去，绕过
        # "必须等下一根 4h"的规则。止损后立刻重新进场是最坏的行为。
        # ★ 判据必须包含人工仓（2026-11-24 拆仓）：
        #   接管来的仓现在在 `self.adopted_pos` 里，只看 `self.pos` 会让
        #   `need_reconcile` 永远挂着 —— 而那笔仓一旦被熔断平掉、
        #   价格还在 SMA 上方，`startup_entry` 会立刻补回来，
        #   绕过「必须等下一根 4h」。止损后立刻重新进场是最坏的行为。
        if (self.pos or getattr(self, "adopted_pos", None)) \
                and getattr(self.trend, "need_reconcile", False):
            self.trend.mark_reconciled()

    async def _sync_live_ledger(self) -> None:
        """抓真账（成交 → 回合 → 打分 → 落库）。失败只记日志。

        单独抽成方法是为了让 reconcile_live() 里能一句调用，
        也让 _close() 之后能复用同一段逻辑（平仓完立刻刷新，
        否则用户要等最多 5 分钟才看见这一单）。
        """
        if getattr(self, "_ledger_busy", False):
            return          # 上一轮还没跑完（首次同步可能要拉几次 K 线）
        tdb = getattr(self, "db", None)
        ex = getattr(self, "ex", None)
        if tdb is None or ex is None:
            return
        if not hasattr(ex, "user_trades"):
            return          # 现货执行器没有这个接口，跳过而不是报错
        self._ledger_busy = True
        try:
            from ..live_ledger import sync as ledger_sync
            r = await ledger_sync(ex, tdb)
            logger.info("[真账] 成交 %d 笔 → 回合 %d 个（新算 %d 个）",
                        r.get("fills", 0), r.get("rounds", 0),
                        r.get("analyzed", 0))
        except Exception:
            logger.error("真账同步失败（不影响交易）", exc_info=True)
        finally:
            self._ledger_busy = False

    def _on_bar_sync(self, bars_by_iv, last_bar) -> None:
        """feed 的回调在事件循环里同步调用；这里只做调度，不阻塞采集。"""
        try:
            asyncio.get_event_loop().create_task(self._on_bar(bars_by_iv))
        except Exception:
            logger.error("调度决策失败", exc_info=True)

    # ---------------- 主流程 ----------------
    async def _on_bar(self, bars_by_iv) -> None:
        if self._lock.locked():
            return                      # 上一轮还没跑完，丢弃本轮（避免排队雪崩）
        async with self._lock:
            try:
                await self._step(bars_by_iv)
            except Exception as e:
                self.last_error = str(e)[:200]
                self.last_error_ts = int(time.time() * 1000)
                logger.error("决策步骤异常", exc_info=True)
                self.db.log_risk("engine_error", str(e)[:300])

    def _warn_no_price_once(self) -> None:
        """取不到现价时**必须留痕**（T239，2026-12-11 审计 A4）。

        ★ 为什么这算缺陷而不算"少打一行日志"：
          `_step` 在拿不到 3s 现价时直接 `return`，原实现连一行日志都没有。
          于是「行情断了，引擎根本没在决策」与「这几天没形态，所以没信号」
          在日志和看板上**完全同形** —— 而这正是本仓库反复吃亏的那类静默
          （1h 未对账、区间反包静默两天、挂单源没接线…都是同一个形状）。

        ★ 为什么抽成方法：内联时没有任何测试能证明那段真的跑到了
          （`_seed_liq_cache_from_equity` 就是这么被发现「改成 if False 测试
          依然全绿」的）。抽出来之后可以被直接调用、直接断言。

        ★ 节流 60 秒：`_step` 每 3 秒一拍，不节流一天能写出 28800 条，
          把 risk_events 里真正的故障淹掉（`_stop_fail_once` 的教训：
          1 小时 1725 条让「最近出过什么事」彻底失效）。
        """
        now_s = int(time.time())
        last = int(getattr(self, "_no_price_warn_ts", 0) or 0)
        if last and now_s - last < 60:
            return
        self._no_price_warn_ts = now_s
        src = str(getattr(getattr(self, "feed", None), "src", "?") or "?")
        logger.error("[决策] 取不到 3s 现价（feed.src=%s）：本轮**不做任何决策**，"
                     "也不会生成信号。注意：这不等于「策略没信号」。", src)
        try:
            self.db.log_risk("engine_no_price",
                             "3s 聚合器无当前桶，feed.src=%s，本轮不决策" % src)
        except Exception:
            logger.debug("[决策] 无现价告警落库失败", exc_info=True)

    def _watch_executor_halt(self) -> None:
        """执行器熔断的状态跳变 -> 走 Guard 的告警通道。

        为什么需要（2026-11-02）：
        halted 只是执行器（spot.py / live.py）的内存属性；sentinel 只读数据库，
        健康自检只看进程和 K 线。于是熔断发生时【没有任何人会收到通知】，
        只能靠人去打开看板——而 7x24 运行不会有人一直盯着看板。

        三条行为要求：
          1. 第一次熔断立刻告警（含飞书）；
          2. 同一原因不重复告警——告警刷屏会把自己淹掉，等于没有告警；
             但原因【变了】说明是另一回事，隔 5 分钟再报一次；
          3. 解除也要告警，否则人会去查一个已经好了的系统。
        """
        cur = str(getattr(self.ex, "halted", "") or "")
        prev = getattr(self, "_halt_seen", "")
        if cur == prev:
            return
        now_ms = int(time.time() * 1000)
        self._halt_seen = cur
        if cur:
            # 仍在熔断、只是原因变了：限流。原因里通常带动态数字
            # （期望/实际持仓），不限流就会每根 3s K 线报一次。
            if prev and now_ms - getattr(self, "_halt_alert_ts", 0) < 300000:
                return
            self._halt_alert_ts = now_ms
            detail = ("执行器熔断，已停止开新仓（减仓仍会放行）：%s" % cur[:280])
            logger.critical("[熔断] %s", detail)
            if self.guard is not None:
                self.guard.executor_halt(detail)
            else:
                self.db.log_risk("executor_halted", detail[:300])
        else:
            detail = "执行器熔断已解除，恢复开仓。原原因：%s" % str(prev)[:280]
            logger.warning("[熔断] %s", detail)
            if self.guard is not None:
                self.guard.executor_halt(detail, recovered=True)
            else:
                self.db.log_risk("executor_halt_recovered", detail[:300])

    def _is_ours(self, client_id: str) -> bool:
        """这张单是不是系统发的 —— **全引擎唯一口径**。

        ★ 为什么必须收成一个函数（2026-12-01）：

          改造前「是不是我们的单」这个判断在引擎里出现了至少三处，
          每处都写成 `cid.startswith("AI-")`。三处写法一致，所以看起来
          没有 bug —— 但**判据本身**是错的：名字里带不带 `AI-` 是
          「我们给它起名时的习惯」，不是「这张单属于谁」的事实。

          后果就是 09:00 那两次撤单：用户的两张 `aos_*` 单被判成『外来』，
          而『外来』在 `_clear_foreign_orders` 里等价于『可清理』。
          「非我方」被当成了「可丢弃」—— 这是分类错误，不是算错。

        ★ 现在的判据顺序：
          1. **账本里有没有这个 client_id**（网关写入，权威）
          2. 退而看 `AI-` 前缀（过渡线索，第 3 期上线前挂出去的单只能靠它）

        ★ 读账本失败时**退回前缀**而不是抛异常：归属判断在撤单链路上，
          抛异常会让整条链断掉 —— 比判断得保守一点糟得多。
        """
        ids = None
        if getattr(self, "account", None) is not None:
            try:
                ids = self.account.ledger_ids()
            except Exception:
                logger.debug("[归属] 读账本失败，退回前缀判定", exc_info=True)
                ids = None
        from ..account import provenance as _prov
        return _prov.classify(client_id, ids) == _prov.SYSTEM

    def _watch_account_loop(self) -> None:
        """账户循环静默检查：**守卫的守卫**。

        ★ 为什么是**同步**函数（2026-12-01，上线 30 秒就抓到的生产 bug）：
          第一版写成 `async def`，调用处写的是 `self._watch_account_loop()`
          没有 await —— 于是生产里这一整段**从来没跑过**，只留下一条
          `RuntimeWarning: coroutine ... was never awaited`。

          而 **5 个单元测试全绿**，因为它们写的是
          `await st._watch_account_loop()`：测试比生产多做了一件事，
          于是「测试通过」与「生产在跑」是两回事。

          这是「假绿测试」的教科书样本：让测试变绿的那个原因，
          与它声称守护的行为无关。

          根治办法不是去补一个 await（下一个调用点照样可能漏），
          而是把这个函数改成同步 —— 它本来就没有任何 await，
          写成协程纯属多余，而「多余」正是漏 await 的土壤。

        信任链（SPEC §6.4）：

            stream ─┐
                    ├─> mirror ──> 决策（只读）
            poller ─┘        ^
                             │
                    watchdog ┴─ 守 stream + poller
                         ^
                         │
                    决策循环 ── 守 watchdog（本函数）

        为什么是决策循环：它是唯一确定在跑的循环（每 3 秒一次）。
        它跑不动，整个系统已经停了 —— 那是另一个更明显的问题，
        不需要这里重复报警。

        ★ 阈值 `LOOP_SILENT_MS` 是 60 秒 = 决策循环漏了 20 次，
          不可能是抖动。
        """
        acct = self.account
        if acct is None:
            return
        try:
            beat = int(acct.loop_beat_ts() or 0)
        except Exception:
            return
        if beat <= 0:
            # 还没打第一次心跳（刚启动）：不报
            return
        now_ms = int(time.time() * 1000)
        silent = now_ms - beat
        if silent <= POLICY_LOOP_SILENT_MS:
            self._account_silent_reported = False
            return
        if getattr(self, "_account_silent_reported", False):
            return
        self._account_silent_reported = True
        sec = silent // 1000
        detail = ("账户循环已静默 %d 秒（心跳 %d，阈值 %d ms）："
                  "推流与轮询可能都已停止，账户视图不再更新"
                  % (sec, beat, POLICY_LOOP_SILENT_MS))
        logger.critical("[账户] %s", detail)
        try:
            self.db.log_risk("account_loop_silent", detail[:300])
        except Exception:
            pass
        try:
            self._push("【账户】同步循环静默", detail, key="account_loop_silent",
                       min_gap_s=1800)
        except Exception:
            logger.debug("[账户] 静默告警推送失败", exc_info=True)

    async def _step(self, bars_by_iv) -> None:
        # 熔断监视放在最前面：_step 在拿不到权益时会提前 return，
        # 而「执行器熔断 + 权益查询也失败」恰恰是最需要告警的组合。
        self._watch_executor_halt()
        # ★★ 账户循环静默检查（2026-12-01，SPEC §6.4）。
        #
        #   守卫（watchdog）看住推流与轮询，但**守卫自己也会死**。
        #   所以用唯一确定在跑的循环去看它 —— 就是这里。
        #
        #   为什么放在最前面、且独立于任何策略分支：
        #     `_step` 后面有几处会 `return`（拿不到权益、没有价格），
        #     而「账户循环死了」这件事与有没有价格、有没有权益无关。
        #     放在分支之后就会被那些提前返回跳过 —— 那正是
        #     本仓库第 124 轮「防护只包了一半 try」的同族形状。
        self._watch_account_loop()
        # ★★ 2026-12-07：没有仓位时，「平仓连续失败」计数必须清零。
        #   归零原本只有「平仓成功」一条路，而没仓就永远不会平仓 ——
        #   于是 streak=5 会把系统永久锁在「禁止开新仓」上（生产实况，
        #   见 _clear_stale_close_fail_streak 的注释）。
        #   放在这里、和上面两个 watchdog 一起，是因为后面有多处 return；
        #   「这条闸该不该锁着」与有没有价格、有没有权益无关。
        self._clear_stale_close_fail_streak("每轮自检")
        # 查余额失败不能中断整个决策步骤。
        #
        # 以前 equity() 是第一行且没有保护：它一抛异常，后面的出场判断、
        # 周期对账、风控更新全部跳过。实盘现货里这是 HTTP 请求（12s 超时），
        # 而交易所 API 最容易超时的时刻正是行情剧烈波动的时候——
        # 也就是【最需要按时出场】的时候。持仓会因此被套住。
        #
        # 处置原则（有意的不对称）：
        #   权益过期 -> 照常出场（卖多少是已知的，不需要权益）
        #   权益过期 -> 拒绝入场（不知道有多少钱，就不能下注）
        eq = None
        #: ★ T238：本轮权益是否「压根没拿到过」（不是过期，是从没成功过）。
        #:   它决定要不要把 equity 喂进 guard 的回撤计算。
        _equity_unknown = False
        try:
            eq = await self.ex.equity()
            equity = float(eq["equity"])
            self._last_equity = equity
            self._equity_stale = False
            self._equity_ever_ok = True
        except Exception as e:
            equity = getattr(self, "_last_equity", None)
            was_stale = getattr(self, "_equity_stale", False)
            self._equity_stale = True
            if not was_stale:
                logger.error("查询权益失败，改用上一次已知值（%.2f）。"
                             "出场照常执行，入场暂停。原因：%s",
                             equity if equity is not None else -1.0, e)
                self.db.log_risk("equity_stale", str(e)[:300])

            # ★★ T238（2026-12-11 审计 A3）：这里原来写的是
            #
            #       if equity is None:
            #           logger.error("从未成功获取权益，本轮跳过（%s）", e)
            #           return
            #
            #   **这是一个从未执行过的死分支**：`_last_equity` 在 `__init__` 里
            #   被初始化成 `0.0`（:2017），所以 `getattr(self, "_last_equity", None)`
            #   永远拿到 0.0 而不是 None —— 那个 `return` 一次都没生效。
            #
            #   真实行为（已实测确认）是：**带着 equity = 0.0 继续跑**。于是
            #   `guard.update(0.0, ...)` 把 last_equity 写成 0，而峰值从库里
            #   恢复过（guard.py:220-227），回撤就按 (peak-0)/peak 算成 **100%**：
            #   看板显示权益归零，risk_events 里每 5 分钟一条假的「回撤 100%」。
            #   生产已把回撤停机降级为只告警（main.py:529），所以它不会真的
            #   停机，但它会持续制造假的灾情 —— 这比停机更难排查。
            #
            #   现在用独立标志判「从没成功取到过权益」，而且**故意不 return**：
            #   用户 2026-12-11 的硬要求是「系统决策不能停，该出什么信号出什么
            #   信号」。信号生成根本不需要权益 —— 所以这里只做两件事：
            #     ① 把「权益未知」标出来，让下游（_open 的入场闸）拦住下单；
            #     ② **不许把 0.0 喂进 guard 的回撤计算**（见下面 guard.update 处）。
            if not getattr(self, "_equity_ever_ok", False):
                _equity_unknown = True
                # ★ 节流 10 分钟，而不是「只喊一次」。
                #   只喊一次的问题是：这条状态会持续几十分钟甚至几小时，
                #   而人是在几小时后才回头看日志的 —— 那时候唯一那条告警
                #   早就滚出窗口了，于是"系统一直在算但一直没权益"这件事
                #   又变成不可见的。持续但克制，才是可观测。
                #   ★ 用墙钟而不是 `now_ms`：`now_ms` 在这一段**之后**才算出来
                #     （:4826），在这里引用就是 UnboundLocalError —— 而这行
                #     恰好在 except 里，会让"权益查询失败"变成"引擎抛异常"。
                _now_s = int(time.time() * 1000)
                if _now_s - int(getattr(self, "_equity_never_warn_ts", 0) or 0) >= 600000:
                    self._equity_never_warn_ts = _now_s
                    logger.error(
                        "从未成功获取权益（%s）。**信号照常生成、决策照常落库**，"
                        "但入场会被拦、且本轮不参与任何权益类风控计算 —— 绝不拿 0 "
                        "当权益去算回撤（那会得出回撤 100%% 的假灾情）。", e)
                    try:
                        self.db.log_risk(
                            "equity_never_available",
                            "从未成功获取权益，信号照常生成但入场暂停：%s" % str(e)[:200])
                    except Exception:
                        pass

        _cur3 = self.feed.agg.current(3000)
        price = float(_cur3.close) if _cur3 else 0.0
        if not price:
            # ★★ T239（2026-12-11 审计 A4）：这里原来是一句光秃秃的 `return`，
            #   **一行日志都没有**。后果不是"少了一根"，而是事后完全无法区分
            #   「这几天没形态」和「引擎根本没在决策」—— 两者在看板上同形。
            #   本仓库反复写的那句话：沉默的失效比报错危险得多。
            #   节流 60 秒：本函数每 3 秒一拍，不节流会把日志和 risk_events
            #   一起刷爆，反而淹掉真正的故障（`_stop_fail_once` 踩过这个坑）。
            self._warn_no_price_once()
            return
        now_ms = int(time.time() * 1000)
        roll_day(self.risk, now_ms)

        # ★★ A3（2026-11-25 交易域审查）：用**这一次** equity() 里
        #   `position()` 已经拿到的真实爆仓价去刷新缓存，短 TTL。
        #
        #   改之前：`_live_liq_price` 自己缓存 5 分钟，而 `equity()` 每 tick
        #   都已经调了一次 `position()`（为拿 position_qty 按账截断）——
        #   同一份事实取两次、还把新鲜的那次丢掉，只留一个 5 分钟前的。
        #   最该新鲜的数（P0 保命用的爆仓距离）反而是链上最旧的。
        #
        #   刷新逻辑单独抽在 `_seed_liq_cache_from_equity`：写在 `_step`
        #   内联时没有任何测试能证明它真的跑到了（变异验证实测：把这一支
        #   改成 `if False:` 测试依然全绿）。抽出来之后可以被直接断言。
        self._seed_liq_cache_from_equity(eq, now_ms)

        if self.guard is not None and not _equity_unknown:
            # 心跳由 update() 自己维护。
            # 原来这里先手工盖一次心跳、再 update(..., now_ms)，
            # 判定用的是同一个 now_ms，第 3 条闸（引擎卡住）恒不成立——
            # 一条结构上永远不会触发的刹车。tests/test_guard_stall_is_real.py 钉住。
            # ★★ T238（A3）：`not _equity_unknown` 是必须的。
            #   从没取到过权益时 `equity` 是 0.0，喂进去会让 guard 把
            #   last_equity 记成 0、回撤算成 100%（假灾情）。精神上这是
            #   「拿不承载该信息的数去判事」——本项目最贵的那类错误。
            self.guard.update(equity, self.feed.src, now_ms)

        if eq is not None:
            self.db.log_equity({"ts": int(now_ms // 1000) * 1000,
                            "balance": eq["balance"],
                            "unrealized": eq["unrealized"], "equity": equity,
                            "position_qty": eq.get("position_qty", 0.0),
                            "leverage": (abs(eq.get("position_qty", 0.0)) * price / equity)
                                        if equity else 0.0,
                            "paper": 1 if self.ex.name == "paper" else 0})

        # 周期对账：实盘运行时每 5 分钟核对一次真实持仓。
        #
        # 为什么必须有：以前 reconcile_live() 只在启动时跑一次，之后再也不对账。
        # 而持仓和数据库对不上有四条常见路径：
        #   1. 下单请求超时但交易所其实已成交（回报丢了）——12s 超时会走到这里
        #   2. 用户自己在手机 App 上买了/卖了
        #   3. 部分成交
        #   4. 交易所强平/风控
        # 任何一条发生后，引擎会一直按错误持仓跑，直到下次重启。
        #
        # 实测过后果：交易所已有 0.002 BTC，引擎以为空仓，于是又买 0.00128，
        # 实际持仓 0.00328 而引擎只记 0.00128——止损只保护 39%，其余裸奔。
        #
        # 成本：每 5 分钟一次 /api/v3/account，一天 288 次，远低于限频。
        if self.ex.name in ("live", "spot"):
            last = getattr(self, "_last_reconcile_ms", 0)
            # ★ 2026-12-04：撤地板单时发现「它其实已经成交」，仓位已经变了
            #   而本地账还没记。那种情况不许等下一个 5 分钟周期 ——
            #   每多等一秒，账面就多假装持有一个已经不存在的仓，
            #   而且期间任何「止损/止盈」判断都是在对着幽灵仓做。
            # ★ P0-b（2026-12-04）：先把推流带回来的成交落账，**再**对账。
            #   顺序不能反：先对账会看到「交易所已无此仓、账上还有」，
            #   于是走「仓库消失」分支去查成交 —— 而答案其实已经在手里了，
            #   还多半触发硬停。先记账，对账就只剩「两边一致」这一种结论。
            try:
                _n = self._apply_pending_fills()
                if _n:
                    logger.warning("[成交回报] 本轮补记 %d 笔（推流带回的成交）",
                                   _n)
            except Exception as e:                           # noqa: BLE001
                logger.error("[成交回报] 消费失败（本轮跳过，下轮重试）：%s", e)

            # ★★ T211 立场反转：先拿镜像（交易所事实）和内存对一次，
            #    不一致就留痕 + 让下面的对账立刻跑。放在成交回报之后：
            #    我们自己刚成交的单会先记账，避免把「我刚成交」误判成分歧。
            try:
                self._align_memory_with_mirror()
            except Exception as e:                       # noqa: BLE001
                logger.warning("[事实] 内存/镜像对齐检查失败（不影响交易）：%s", e)

            forced = bool(getattr(self, "_force_reconcile_now", False))
            if forced:
                self._force_reconcile_now = False
                logger.warning("强制对账被触发 → 立即全量对账（不等 5 分钟周期）")
            if forced or now_ms - last >= 300000:
                # 先写时间戳再对账：对账本身抛异常时，也避免每根 K 线都重试
                self._last_reconcile_ms = now_ms
                try:
                    await self.reconcile_live()
                except Exception as e:
                    # 对账失败不能中断交易：拿不到真实持仓时，
                    # 保持现有认知比停下来更安全（停下来等于放弃止损）。
                    logger.error("周期对账失败，本轮沿用现有持仓认知：%s", e)
                    self.db.log_risk("reconcile_failed", str(e)[:200])

        # ★★ BUS-C 观察期：让 `position_guard.decide()` 第一次在生产环境跑起来，
        #    **只算不做**（分歧写 decision，绝不产生任何动作）。
        #
        #    为什么必须放在所有策略分流**之前**：趋势/挂单/剥头皮三条链各自
        #    直接 return，钩子放在任何一个分支里都只覆盖一个策略。
        #    而观察期要回答的问题是「守卫的 P0→P5 若接管出场，会和现有逻辑
        #    分歧多少次」—— 只覆盖一条链，答案就是错的。
        #
        #    `position_guard.py` 是完整的持仓管理系统（P0 保命 → P1 止损 →
        #    P2 结构 → P3 分批止盈 → P4 加仓 → P5 持有）+ `check_invariants`，
        #    测试齐全，但**生产零调用**（grep check_invariants/GuardPosition
        #    在引擎里 0 命中）。BUS-D 要把它接线成唯一的出场出口，
        #    前提是先知道它和现状差多少。
        #
        # ★ F7（2026-11-24 审查）：观察者与人工仓必须用**同一个爆仓价来源**。
        #   以前观察期用配置推算、人工仓用交易所真实 —— 同一个账户净仓
        #   只有一个真实爆仓价，两套数字算出来的"缓冲几倍"不可比，
        #   观察期的分歧统计就失去意义。这里先暖一次缓存（内部 5 分钟节流），
        #   两个调用方随后都读 `_liq_cache`。
        if self.pos and self.guard is not None:
            try:
                await self._live_liq_price()
            except Exception as e:
                logger.warning("[守卫] 预热真实爆仓价失败（本轮用推算值）：%s", e)
        try:
            self._guard_observe(bars_by_iv, price, now_ms)
        except Exception as e:
            # 观察者坏了绝不能影响交易。它是纯读的，最坏结果只是少一条对照记录。
            logger.warning("[守卫观察] 本轮跳过（不影响交易）：%s", e)

        # 趋势策略走独立分支：它的开平仓条件、仓位算法、止损逻辑都和剥头皮不同，
        # 混在一条链上会让两边互相污染（而且剥头皮那套可达性门会直接拒掉趋势单）。
        #
        # 【有意为之，不要"修复"】趋势分支不调用 check_risk_state，因此：
        #   - 连亏冷却对趋势单不生效
        #   - 日亏损上限对趋势单不生效
        # 理由（实测数据，见 HANDOFF 六点三十二）：
        #   趋势策略胜率 15.5%（33 胜 / 180 负），平均 5.5 笔才赢一次，
        #   历史上最长连亏 13 笔。而 max_consecutive_losses=3 / cooldown_min=30
        #   是剥头皮时代留下的参数——真让它生效，会在最需要信号的时候把单掐掉。
        #   实测：漏掉最好 1 笔进场 = 总收益少 46%，漏 5 笔 = 6.84 年白干。
        #   日亏损上限同样够不着：单笔最大亏损约 11%，两笔之间隔好几天。
        # 已有测试锁定此行为：tests/test_trend_risk_gate.py
        # ★★ 人工仓（接管来的）的出场管理：**任何策略下、每个 tick 都必须跑**。
        #
        #   2026-11-24 拆仓后人工仓放在 `self.adopted_pos`，而
        #   `_step_trend` / `_manage` / 剥头皮链全都只读 `self.pos`。
        #   如果只在挂单链里管人工仓，那么把 strategy 换成趋势/剥头皮时，
        #   人工仓就变成**没有任何人管出场**的裸仓 —— 比重构前更危险：
        #   重构前它至少会被策略规则管（虽然用错了规则），
        #   而现在连错的规则都轮不到它，熔断止损也不会执行。
        #   tests/test_equity_outage.py 逮住的就是这个（该测试期望
        #   「价格跌破后必须卖」而一笔卖单都没有）。
        #
        #   ★★ 2026-11-24 全链路审查（F2）：这里原来写着
        #      `and not self._is_pending()`，理由是"挂单链自己会调用它，
        #      避免同一根 K 判两次"。实际后果是 —— 生产跑的正是
        #      `strategy=pending`，于是唯一的调用点在 `_step_pending` 里，
        #      而那里**先过了 5m 节流才轮到它**（`ts <= self._pending_5m_ts` 就 return）。
        #
        #      也就是说：22 倍杠杆、止损 1.618% 的仓位，
        #      **止损与爆仓保护每 5 分钟才判一次**，不是 3 秒。
        #      BUS-D 之前这里只判"结构是否失效"，慢 5 分钟是判断迟滞；
        #      BUS-D 之后这里扛着 P0 保命，慢 5 分钟就是真实的敞口。
        #
        #      修法不是"两个地方都跑"（那才是同一根 K 判两次），
        #      而是**只留一个调用点，放在这里**：3 秒粒度、与策略无关、
        #      `_step_pending` 不再调用它。
        # ★★ 策略仓地板单：**与接管仓无关**，必须每 tick 独立维护。
        #
        #   我第一版把它写在下面 `if self._is_adopted():` 里面 —— 那等于
        #   「只有接管仓存在时才保护策略仓」，而没有接管仓恰恰是最常见的
        #   情形。这种"放对了顺序、放错了作用域"的错误，源码看着很合理，
        #   所以必须靠一行位置断言 + 一个行为测试钉住。
        # ★★★ 2026-12-03：**成交确认前移到 3 秒链路**。
        #
        #   查实的问题：成交原本只在 5m 收盘状态机里被识别
        #   （`_should_book_fill` → `_pending_book_fill`），而挂地板单在
        #   这里（3 秒）。于是一笔限价单在两根 5m 之间成交后，
        #   仓位会有**最坏约 5 分钟**没有任何交易所侧保护。
        #   31.3 倍杠杆下走 3.2% 就归零 —— 那 5 分钟是真实敞口。
        #
        #   修法不是重写记账，而是把**已经存在**的 `_attribute_own_fills()`
        #   也调到这里：它的判据全部问交易所（`query_order(client_id=)`），
        #   与状态机的推断无关，本来就适合提前跑。原来它只挂在
        #   5 分钟墙钟对账里（`_reconcile` 那一侧）。
        #
        #   ★ 节流 12 秒：`_attribute_own_fills` 每条 ARMED 预期一次 REST
        #     查单。3 秒一次会把请求量抬到 20 次/分钟，没必要 ——
        #     12 秒已经把最坏窗口从 300 秒压到 12 秒（降 25 倍）。
        #   ★ 放在 `_maintain_system_protection` **之前**：同一 tick 里
        #     刚落账，紧接着就能把地板单挂上去，窗口再少一个 3 秒。
        try:
            _now_s = time.time()
            if _now_s - float(getattr(self, "_fast_fill_ts", 0.0) or 0.0) >= 12.0:
                self._fast_fill_ts = _now_s
                # ★ 判「没有仓」必须用 `not self.pos`，不能用 `is None` ——
                #   `self.pos` 的空态是 `{}` 或 None 两种都存在（见
                #   `_maintain_system_protection` 里的 `if not pos:`）。
                #   写 `is None` 会在空字典时静默跳过，等于这条链路没接上。
                if self._is_pending() and not self.pos:
                    await self._attribute_own_fills()
        except Exception as e:                           # noqa: BLE001
            logger.error("[挂单] 3 秒链路成交确认失败（下一 tick 重试）：%s", e)

        try:
            await self._maintain_system_protection(price)
        except Exception as e:                           # noqa: BLE001
            logger.error("[地板] 维护失败（下一 tick 重试）：%s", e)

        # ★ T153：限价止盈单（maker 出场）与地板单走**同一条链路**维护。
        #   独立 try/except：它挂了不许影响止损侧的维护。
        try:
            await self._maintain_system_target(price)
        except Exception as e:                           # noqa: BLE001
            logger.error("[止盈单] 维护失败（下一 tick 重试）：%s", e)

        # ★★ 无仓清扫：**独立**于上面两条维护链路。
        #   上面两条都以「有本策略仓」为前提；而这里要处理的恰恰是
        #   「仓没了、单还在」。2026-12-06 用户报告的事故正是这个空档。
        try:
            await self._sweep_orphan_exit_orders()
        except Exception as e:                           # noqa: BLE001
            logger.error("[清场] 清扫残留出场单失败（下一 tick 重试）：%s", e)

        # ★★ 账本终态核对（2026-12-06 T158）。
        #   为什么放在这里而不是账户服务的守卫里：守卫只管「两个循环还活着」，
        #   而这里要的是「账本上的每一张单，交易所还认不认」。
        #   决策循环每 3 秒一次、且是整个系统唯一确定在跑的东西，
        #   把观察挂在这里最不容易静默失效。
        try:
            await self._settle_order_ledger()
        except Exception as e:                           # noqa: BLE001
            logger.error("[账本核对] 本轮失败（下一 tick 重试）：%s", e)

        if self._is_adopted():
            # ★★ 2026-11-25（用户裁决）保护单必须在**接管那一刻**就存在，
            #    不能等「接管之后第一根已收盘 15m」。
            #
            #    根因：`_sync_adopted_stop_order` 原来只挂在
            #    `_step_adopted_exit` 的两处（`plan.is_noop` 分支与出场之后），
            #    而这两处都在「没有接管之后的已收盘 15m 就 return」之后。
            #    于是从接管到挂单之间，最长 = 一根 15m K 线 + 一个 tick
            #    ≈ 15 分钟，交易所侧**完全没有保护**，进程内 3 秒轮询是唯一
            #    防线 —— 进程一挂就是裸奔。
            #
            #    用户的理由（原话）：「我们做的是抄底行为，可能在 10 分钟内
            #    发生超级大波动」。15 分钟的空窗比一次死机还长，而且是
            #    22 倍杠杆：1.6% 的逆向插针就是全部保证金。
            #
            #    放这里而不是放进 `_step_adopted_exit` 的开头：那函数里
            #    剩下的判断（P0 保命 / P1 止损）确实需要结构数据才算，而
            #    「挂一张保护单」只依赖 stop 和 qty —— 接管时两者就有。
            #    把**无条件该做的事**摆在有条件判断前面，顺序才不会反过来。
            await self._maintain_adopted_protection(price)
            try:
                _b15 = self._to_pending_bars((bars_by_iv or {}).get(900000))
                await self._step_adopted_exit(bars_by_iv, _b15, price, now_ms,
                                             log_quiet=True)
            except Exception as e:
                logger.error("[接管] 人工仓出场判断失败：%s", e, exc_info=True)
                try:
                    self.db.log_risk("adopted_exit_error", str(e)[:200])
                except Exception:
                    pass
        elif self._adopted_stop_state().get("oid"):
            # ★ A1 看门狗：人工仓已经不在了，但交易所侧还挂着我们那张
            #   保护性止损单 —— 必须撤掉。
            #
            #   什么时候会走到这里：仓位在**别处**消失（交易所强平、
            #   用户在手机上平掉、对账修正），没经过 `_adopted_close`。
            #   那种情况下没人撤单，单子会一直挂着：reduceOnly 触发也开不出
            #   反向仓（不会造成新的敞口），但会白占保证金和挂单数，
            #   而且下一笔仓万一 entry_ts 撞上就会复用同一个 clientOrderId。
            #   放在 `_step` 而不是 `_step_adopted_exit`：后者在无仓时
            #   根本不会被调用。
            try:
                await self._cancel_adopted_stop_order("人工仓已不在")
            except Exception as e:
                logger.error("[接管] 撤遗留止损单失败：%s", e)

        # ★ 策略仓地板单的看门狗（同接管仓那条的道理，独立判断）：
        #   仓在别处消失（强平/手工平/对账修正）而地板单还挂着 → 撤掉。
        #   注意判据是 `self.pos` 为空，不看 `_is_adopted`：两者互不影响。
        if not self.pos and self._system_stop_state().get("oid"):
            try:
                await self._cancel_system_stop_order("策略仓已不在")
            except Exception as e:                      # noqa: BLE001
                logger.error("[地板] 撤遗留地板单失败：%s", e)

        # ★ 不变量自检（2026-11-30）：放在所有挂单/撤单/出场判断**之后**，
        #   这样它看到的是本 tick 执行完的真实状态。只报不修。
        self._check_invariants(price, now_ms)

        if self._is_chan():
            await self._step_trend(bars_by_iv, price, equity, now_ms)
            return

        # ★★ 挂单策略（strategy="pending"）必须**在**剥头皮链之前分流。
        #
        # 为什么这是一个安全问题的修复而不是加功能：
        #   在 2026-11-17 之前，`strategy` 的白名单里已经有 "pending"，
        #   但 `_step` 里没有任何 `_is_pending()` 分支 —— 于是配了 pending
        #   的环境会**直接落进下面那段剥头皮逻辑**：3s 动量 + 可达性门，
        #   那是一个已被回测证伪的负期望策略。
        #   不报错、不告警，日志里能看到策略是 pending，实际跑的是 scalp。
        #   这正是这个项目反复吃亏的「同一件事两个来源」的变体：
        #   配置说 A，执行链不知道 A 的存在。
        if self._is_pending():
            await self._step_pending(bars_by_iv, price, equity, now_ms)
            return

        # ★ 只有人工仓、没有系统仓：**不许入场**（2026-11-24 拆仓）。
        #   剥头皮/旧链同理：`self.pos` 为空不代表真的空仓，
        #   人工仓的出路由 `_step_adopted_exit` 管，这里只挡开仓，
        #   免得在用户的未验证仓位上再叠一笔系统仓。
        if getattr(self, "adopted_pos", None) and not self.pos:
            self._log_decision(
                bars_by_iv, price, equity, now_ms, None, "hold",
                "接管的人工仓在管（%s %.6f @ %.1f），不新开系统仓"
                % (self.adopted_pos.get("side"),
                   float(self.adopted_pos.get("qty") or 0.0),
                   float(self.adopted_pos.get("entry") or 0.0)))
            return

        # 1) 有仓位 -> 只管仓位
        if self.pos:
            closed = await self._manage(price, bars_by_iv)
            if closed:
                return
            self._log_decision(bars_by_iv, price, equity, now_ms, None, "hold",
                               "持仓中：%s %.3f @ %.1f，止损 %.1f 目标 %.1f"
                               % (self.pos["side"], self.pos["qty"], self.pos["entry"],
                                  self.pos["stop"], self.pos["target"]),
                               gates=[], risk_info=self._pos_risk(price, equity))
            return

        # 2) 空仓 -> 评估开仓
        feats = feat_mod.compute(bars_by_iv, price)
        feature_time = feats.get("feature_time", 0)
        if feature_time > now_ms:
            self.db.log_risk("lookahead", "feature_time %s > now %s" % (feature_time, now_ms))
            return

        # ★★ 2026-12-09 用户裁决（原话）：「硬停拦住最终开仓下单就行，别的都要
        #   照常运行啊，否则怎么测生产？？」
        #
        #   这里**不再提前 return**。以前硬停时整条策略链路直接断在这里，
        #   生产上看不出「这一根到底有没有信号、算出来多大仓」——等于策略
        #   被静默关掉了，而人只看到一条"闸拦截"。
        #
        #   现在：链路照常跑完（特征、风控、仓位、决策都算、都落库），
        #   闸只拦**最终那一次下单**（见 `_open` 里 market_order 之前那道，
        #   以及 `_gate_pending_unattended` 对挂单路径的拦截）。
        #   这样硬停期间仍能观测策略是否在正常出信号 —— 这正是"测生产"要看的东西。
        if self.guard is not None:
            g_ok, g_why = self.guard.can_open()
            if not g_ok:
                self._log_decision(bars_by_iv, price, equity, now_ms, None, "skip",
                                   "无人值守闸拦截（只拦下单，链路继续）：" + g_why,
                                   gates=[{"gate": "无人值守闸", "ok": False, "detail": g_why}],
                                   features=feats)
        ok_risk, why = check_risk_state(self.risk, self.tcfg, now_ms, equity)
        if not ok_risk:
            self._log_decision(bars_by_iv, price, equity, now_ms, None, "skip", "风控拦截：" + why,
                               gates=[{"gate": "风控状态", "ok": False, "detail": why}],
                               features=feats)
            return

        sig = sig_mod.detect(feats, bars_by_iv, self.tcfg)
        if not sig:
            _px = feats.get("price", 0) or 1.0
            _hi = feats.get("swing_high_3s", 0) or _px
            _lo = feats.get("swing_low_3s", 0) or _px
            d_hi = (_px - _hi) / _px * 100.0
            d_lo = (_px - _lo) / _px * 100.0
            watch = ("盯盘中｜3m突破：距上 %.3f%%/距下 %.3f%%，3m量z %.2f(需≥%.1f)｜"
                     "3s动量：%.3f%%(需±%.2f%%) 量%.2fx(需≥%.2f)｜距20根3s高 %.3f%%/低 %.3f%%"
                     % (feats.get("dist_to_break_hi_pct", 0),
                        feats.get("dist_to_break_lo_pct", 0),
                        feats.get("vol_z_3m", 0), self.tcfg.breakout_vol_z,
                        feats.get("impulse_pct", 0), self.tcfg.micro_move_pct,
                        feats.get("impulse_vol_x", 0), self.tcfg.micro_vol_x,
                        d_hi, d_lo))
            self._log_decision(bars_by_iv, price, equity, now_ms, None, "watch",
                               watch, gates=[], features=feats)
            return

        plan = build_plan(sig["side"], price, sig["hint_stop"], equity, self.tcfg, feats,
                          account_mmr=self.tcfg.account_mmr)
        risk_info = {"qty": plan.qty, "notional": plan.notional, "leverage": plan.leverage,
                     "stop": plan.stop, "target": plan.target, "stop_pct": plan.stop_pct,
                     "tp_pct": plan.tp_pct, "risk_usdt": plan.risk_usdt,
                     "liq_distance_pct": plan.liq_distance_pct, "cost_pct": plan.cost_pct}
        if not plan.ok:
            self.block_stats[sig["name"]] = self.block_stats.get(sig["name"], 0) + 1
            self._log_decision(bars_by_iv, price, equity, now_ms, sig["name"], "skip",
                               "计划被拒：" + plan.reason, gates=plan.gates,
                               features=feats, risk_info=risk_info, signal_reason=sig["reason"])
            return

        await self._open(sig, plan, price, equity, now_ms, feats, bars_by_iv)

    # ---------------- 开仓 ----------------
    # ------------------------------------------------------------------
    # 趋势策略分支
    # ------------------------------------------------------------------
    async def _step_trend(self, bars_by_iv, price, equity, now_ms) -> None:
        """4h 只做多趋势跟随的执行分支。

        每根 4h 收盘才有判断点；3s 心跳只用来：喂 K 线、盯熔断止损、记录状态。
        """
        # 两个策略共用这一个执行分支，因为它们的执行语义相同：
        # 空仓判入场、持仓判出场、不做 T+0 止损、不套连亏冷却。
        # 主周期（1h 或 4h）由策略自己声明，下面的喂数逻辑一律照它走——
        # 写死 14400000 的话，唐奇安会永远拿不到自己要的 1h K，而且不会报错。
        if self.trend is None:
            if self._is_donchian():
                from . import donchian as don_mod
                self.trend = don_mod.DonchianStrategy(
                    self.tcfg, symbol=self.tcfg.symbol,
                    fapi_base=self.feed.cfg.market.fapi_base,
                    proxy=self.feed.cfg.market.http_proxy,
                    exec_market=self.tcfg.exec_market)
            else:
                from . import trend as trend_mod
                self.trend = trend_mod.TrendStrategy(
                    self.tcfg, symbol=self.tcfg.symbol,
                    fapi_base=self.feed.cfg.market.fapi_base,
                    proxy=self.feed.cfg.market.http_proxy,
                    exec_market=self.tcfg.exec_market)
            n = self.trend.seed_from_rest()
            if n < self._chan_warmup():
                logger.warning("策略历史不足（%d < %d），暂不交易", n, self._chan_warmup())
            self._seed_retry_ts = 0

        # 补数失败要能自愈：只在启动时补一次的话，一旦那次网络抖动，
        # 策略会一直"历史不足"——而 4h K 线每 4 小时才长一根，攒到 200 根要 33 天。
        # 这就是典型的"静默停机一个月"，必须定期重试。
        if len(self.trend.bars) < self._chan_warmup():
            now_s = int(time.time())
            if now_s - getattr(self, "_seed_retry_ts", 0) > 1800:
                self._seed_retry_ts = now_s
                n = self.trend.seed_from_rest()
                logger.warning("趋势历史仍不足，重试补数：%d 根（每 30 分钟重试）", n)

        # 把已收盘的 4h K 喂给策略。
        #
        # 优先用【交易所官方 4h K】而不是本地聚合出来的 bar：
        # 回测就是用官方 K 线跑的，线上若用本地聚合，等于让线上和回测
        # 吃不同构造的输入。2026-11-02 实测本地 bar 的成交量只有官方的
        # 0~7%（聚合器每次重启清零，一个 4h 桶只攒到本次运行期间的成交），
        # 收盘价则取决于"收盘那一刻我们是否在线"——第 81 轮 WS 全程静默，
        # 那种情况下本地 close 只是"我们最后收到的成交价"。
        #
        # 取不到（网络/限频）就退回本地 bar，绝不因为补数据失败而不判断。
        # 主周期从策略实例上取，不写死。config.INTERVALS_MS 里没有 1h，
        # 所以唐奇安在本地聚合器里拿不到 1h K（b1 恒为空），只能靠
        # fetch_official_bar 拉官方 K——那条路必须通，通了就够。
        _civ = int(getattr(self.trend, "iv", 14400000) or 14400000)
        _ckey = _civ if _civ in bars_by_iv else (14400000 if _civ == 14400000 else 0)
        b4 = (bars_by_iv.get(_ckey) or []) if _ckey else []
        if b4:
            local = b4[-1]
            t_new = int(getattr(local, "open_time", 0) or 0)
            prev_t = int(getattr(self, "_trend_fed_b4_t", 0) or 0)
            bar_to_feed = local
            # 只在"出现了一根没喂过的 4h K"时才多花一次 REST，不是每 3 秒。
            # 另外只对【刚收盘不久】的 K 去取官方数据：
            # 补历史时（seed_from_rest）本来就用的官方 K 线，
            # 这里再查一遍没意义，而且会让测试/回放对着假时间戳发真请求。
            fresh = (now_ms - t_new) < 2 * _civ
            if (fresh and t_new > prev_t
                    and t_new > int(getattr(self.trend, "last_eval_bar", 0) or 0)):
                try:
                    off = await asyncio.to_thread(self.trend.fetch_official_bar, t_new)
                except Exception as e:
                    logger.warning("取官方 4h K 异常，退回本地 bar：%s", e)
                    off = None
                if off is not None:
                    # 每根 4h K 都要能说清"喂进去的是哪一份数据"。
                    # 否则这个修复在线上不可观测：收盘价两种口径本来就一致，
                    # SMA 完全区分不出来（第 83 轮就用 SMA 比对做过一次
                    # 看似成功、实则区分不了的验证）。真正的差别在成交量：
                    # 官方 8558.161 vs 本地 117.730。所以必须把量记下来。
                    self._trend_bar_src = "official"
                    self._trend_bar_vol = (float(off.volume),
                                           float(getattr(local, "volume", 0.0) or 0.0))
                    # 官方与本地收盘价差异过大时记一笔，便于事后核对口径
                    d_bp = (float(local.close) - float(off.close)) / float(off.close) * 10000.0
                    logger.info(
                        "喂入 4h K(官方) t=%s 收盘=%.1f 量=%.3f（本地量=%.3f，差 %.1f bp）",
                        time.strftime("%m-%d %H:%M", time.localtime(t_new / 1000)),
                        float(off.close), float(off.volume),
                        float(getattr(local, "volume", 0.0) or 0.0), d_bp)
                    if abs(d_bp) > 20.0:
                        logger.warning(
                            "本地 4h 收盘与官方差 %.1f bp（本地 %.1f / 官方 %.1f），以官方为准",
                            d_bp, float(local.close), float(off.close))
                    bar_to_feed = off
                else:
                    # 取不到官方 K 也要留痕：否则"跑的是本地残缺 bar"
                    # 在线上完全看不出来，和 PD 正常时长得一模一样。
                    self._trend_bar_src = "local(回退)"
                    self._trend_bar_vol = (float(getattr(local, "volume", 0.0) or 0.0), 0.0)
                    logger.warning(
                        "取不到官方 4h K（t=%s），本根改用本地聚合 bar（量 %.3f）",
                        time.strftime("%m-%d %H:%M", time.localtime(t_new / 1000)),
                        float(getattr(local, "volume", 0.0) or 0.0))
                self._trend_fed_b4_t = t_new
            self.trend.on_bar(bar_to_feed)

        # 看板快照必须【无条件】先建，位置在闸门检查和持仓/空仓分支之前。
        #
        # 以前它写在空仓分支的闸门检查【之后】，于是两种最常见的情况看板是瞎的：
        #
        #   1) 闸门拦截（数据源 DOWN / 引擎卡住 / 硬熔断）
        #      闸门一拦就 return，快照不更新，trend_state() 返回 ready=False，
        #      大屏渲染成「趋势策略预热中：4h K线 0/200」。
        #      而真实原因是"数据源 DOWN 已 60s，禁止开仓"——
        #      用户看到"还在加载"，会一直等一个不会来的完成。
        #
        #   2) 持仓中
        #      空仓分支根本不走，快照永远不更新，t.pos 一直是空的。
        #      于是大屏的持仓区（qty/成本/浮盈/止损/持有时长）永不出现，
        #      而这些恰恰是用户最想知道的。
        #
        # 快照是纯展示数据，不参与任何交易判断，
        # 放在最前面没有任何副作用，但能让看板在所有分支都说真话。
        self._trend_snapshot = self._build_trend_snapshot(price, equity)

        # --- 有仓位：只判出场 ---
        if self.pos:
            p = self.pos
            # 这里的 best/worst 不是装饰：trades 表的 mfe/mae 靠它们算。
            # 趋势模式不调用 _manage（它在 342 行之前就 return 了），
            # 而涨跌幅跟踪只写在 _manage 里——不在这里补上，
            # mfe 会恒为 0、mae 会变成"出场移动"，两列都是假数据。
            # 防御式：这些只是统计字段，拿不到就退回 price，
            # 绝不能让"记 MFE/MAE"这种附加功能把出场判断搞崩。
            try:
                _b = self.feed.agg.current(3000)
                _hi = float(getattr(_b, "high", price))
                _lo = float(getattr(_b, "low", price))
            except Exception:
                _hi = _lo = float(price)
            _dir = 1 if p["side"] == "long" else -1
            if _dir > 0:
                p["best"] = max(p.get("best", p["entry"]), _hi)
                p["worst"] = min(p.get("worst", p["entry"]), _lo)
            else:
                p["best"] = min(p.get("best", p["entry"]), _lo)
                p["worst"] = max(p.get("worst", p["entry"]), _hi)
            # 熔断止损是"一执行就不可逆"的动作，而本地价格在行情断线时是陈旧的。
            # 陈旧价可能假触发，把健康仓位按市价卖掉——之后要等下一次金叉才能回场，
            # 可能几周。所以触发时先向交易所要一次权威价格复核。
            if price <= p["stop"]:
                truth = await self._confirm_stop_price(price)
                if truth and truth > p["stop"]:
                    logger.warning("本地价 %.1f 触发熔断，但交易所价 %.1f 未触发，"
                                   "判定为行情陈旧，不执行", price, truth)
                    self.db.log_risk("stale_price",
                                     "本地 %.1f / 交易所 %.1f，已忽略熔断" % (price, truth))
                    price = truth
            stop_hit = price <= p["stop"]
            # ★ 接管来的仓【不判策略出场】（第 129 轮）。
            #
            # 判据见模块顶部 ADOPT_REASON 的注释：唐奇安的出场是
            # 「1h 收盘跌破 M 根新低」，那是【策略自己的进场依据】的镜像。
            # 一笔用户手工开的仓没有这个依据，用镜像规则去平它是无中生有。
            #
            # 实测（11-12）：用户 22:54 手工买入 0.05 BTC，22:57:51 被接管，
            # 紧接着在同一秒被平掉——因为 21:00 那根 1h 早就收在 75 根新低下方，
            # want_exit() 一看到 "below_lower 且 ready" 就成立。
            # 也就是说：接管之后【第一个 tick】就出场，用户根本没有时间反应。
            #
            # 保留的是熔断止损（上面那一段）：那是「本金快要没了」的兜底，
            # 不是策略判断。用户明确要求留它。
            adopted = self._is_adopted()
            ex = None if adopted else self.trend.want_exit(price)
            if stop_hit:
                # 熔断出局后，同一根 4h 内不再进场：否则交叉信号仍成立，
                # 会变成"止损->立即再进->再止损"的死循环。
                #
                # ★ 必须【落库】（第 126 轮）。
                #   这个字段原本只活在内存里（__init__ 里 = 0）。
                #   进程一重启：
                #       _trend_block_bar = 0                     <- 内存，归零
                #       trend.last_eval_bar = 最后一根已收盘 4h  <- seed_from_rest 会补
                #       trend.need_reconcile = True              <- __init__ 里设的
                #   于是闸门 last_eval_bar <= block_bar 变成
                #       999 <= 0 = False  -> 直接放行，
                #   而 startup_entry 看到"空仓 + 站在 SMA*(1+h) 上方"就立刻补开。
                #
                #   死循环：止损 -> 重启 -> 启动对账立刻补回 -> 再止损 -> ...
                #   每次 25%，两轮就把 100U 打成 56U。
                #
                #   而"重启"在这里不是理论风险：部署、OOM、哨兵重启都会发生，
                #   而且【行情剧烈波动时最可能重启】——正是熔断止损刚触发的时刻。
                # 只走 _set_block_bar：它同时管内存和落库。
                # 这里再直接赋一次值是多余的，而且会让「写内存」有两处——
                # 变异「落库但不设内存」第一轮真的活了，就是被这行掩盖掉的。
                self._set_block_bar(self.trend.last_eval_bar)
                return await self._close("熔断止损 %.1f（跌破 %.1f%%）"
                                         % (p["stop"], self.tcfg.trend_stop_pct),
                                         p["stop"], price, bars_by_iv)
            if ex:
                return await self._close(ex["reason"], price, price, bars_by_iv)
            st = self._chan_view(self.trend.state(price))
            # 唐奇安没有熔断止损（stop=0），这里若照抄"距熔断 X%"会算出
            # 一个 100% 的假数字。两种处境分开写，日志才说得清系统在做什么。
            if adopted:
                # 接管仓：绝不能照抄"出场线（下轨）距 X%"——那条线我们不判。
                # 看板/日志说"距下轨 3%"会让人以为引擎随时会平，
                # 而实际它不会动，除非跌到熔断止损。
                tail = (u"人工仓·不判策略出场｜距熔断 %.1f%%"
                        % ((price - p["stop"]) / price * 100) if p["stop"] > 0
                        else u"人工仓·不判策略出场｜无熔断止损")
            elif self._is_donchian():
                tail = "出场线（下轨）%.1f，距 %.2f%%" % (
                    st.get("lower") or 0.0,
                    (price - (st.get("lower") or price)) / (st.get("lower") or price) * 100)
            else:
                tail = "距熔断 %.1f%%" % ((price - p["stop"]) / price * 100)
            self._log_decision(
                bars_by_iv, price, equity, now_ms, "trend_hold", "hold",
                "持多 %.3f @ %.1f｜现价 %.1f｜%s %.1f（%s）｜%s"
                % (p["qty"], p["entry"], price,
                   ("%d根新高" % st["lookback"]) if self._is_donchian()
                   else ("SMA%d" % st["lookback"]),
                   st["sma"] or 0, self._hold_phrase(st), tail),
                gates=[], risk_info=self._pos_risk(price, equity))
            return

        # ★★ 只有人工仓、没有系统仓：**不许入场**（2026-11-24 拆仓）。
        #
        #   拆分之后 `self.pos` 只放系统仓，于是「人工仓在账上」这件事
        #   在入场判断眼里等于空仓 —— 引擎会照着趋势信号再开一笔，
        #   叠在用户的手工仓上。用户说的是「有人工单时不挂新单」，
        #   而且从风险角度这也是错的：那笔人工仓没有策略依据，
        #   在它上面加系统仓等于用一个未验证的仓位当基础放大敞口。
        #   出场管理已经由 `_step` 里的 `_step_adopted_exit` 负责，这里只挡开仓。
        if getattr(self, "adopted_pos", None):
            _ap = self.adopted_pos
            self._log_decision(
                bars_by_iv, price, equity, now_ms, "trend_hold", "hold",
                "接管的人工仓在管（%s %.3f @ %.1f），不新开系统仓"
                % (_ap.get("side"), float(_ap.get("qty") or 0.0),
                   float(_ap.get("entry") or 0.0)),
                gates=[], risk_info=None)
            return

        # 数据源 DOWN 时禁止开仓（REQUIREMENTS 的铁律：看不见行情就不许开枪）。
        # 之前趋势分支完全没有这道闸门——scalp 路径检查了 can_open，趋势路径没检查，
        # 等于"数据源监控"在最需要它的策略上是失效的。
        # ★★ 2026-12-09 用户裁决：硬停不许掐断策略链路（同上）。
        #   这里只记录"若没有硬停，这一根会走入场判定"，不 return。
        if self.guard is not None:
            g_ok, g_why = self.guard.can_open()
            if not g_ok:
                self._log_decision(bars_by_iv, price, equity, now_ms, "trend_entry", "skip",
                                   "开仓闸门拦截（只拦下单，链路继续）：" + g_why,
                                   gates=[], risk_info=None)

        # --- 空仓：先做启动对账，再判常规入场 ---
        #
        # ★ 启动对账也必须受"本根 4h 内已熔断出局"的约束。
        #
        # 这个闸原来只加在下面的 want_entry 分支（第 626 行），而 startup_entry
        # 在它【之前】——于是漏掉了一条只在实盘重启时才走到的路径：
        #   进程带着持仓重启 -> trend.need_reconcile=True（__init__ 里设的）
        #   -> reconcile_live 接管仓位，【不经过 _open】，标志一直挂着
        #   -> 价格跌破 25% 熔断，_close 平仓并设上 _trend_block_bar
        #   -> 下一根 3s：空仓 + 价还在 SMA 上方 -> startup_entry 触发 -> 立刻补回
        # 也就是"止损 -> 立即再进 -> 再止损"的死循环，正是 block_bar 要防的。
        #
        # 这不是我的猜测：engine.py:949-952 的注释早就点名过这个危险，
        # 但那个防护写在 _open 里，接管路径不经过 _open，所以拦不住。
        if (self.trend.last_eval_bar
                and self.trend.last_eval_bar <= self._trend_block_bar):
            self._log_decision(bars_by_iv, price, equity, now_ms, "trend_wait", "hold",
                               "本根 4h 内已熔断出局，等下一根再评估（启动对账也受限）",
                               gates=[], risk_info=None)
            return
        rec = self.trend.startup_entry(price)
        if rec:
            plan = self._trend_plan(price, equity, rec)
            if plan.ok:
                await self._open(rec, plan, price, equity, now_ms, {}, bars_by_iv)
                return
            # 对账信号有了但计划不通过：必须明确记下来。
            # 不记的话会继续往下走到 want_entry（上穿事件已过去 -> None），
            # 最后记成"空仓等待：现价 >SMA"，把"买不成"伪装成"在等待"。
            # 这两种状态处置完全不同，而且哨兵靠这段文字识别故障。
            key = "recfail|%s|%d" % (plan.reason[:40], int(equity))
            if (key != getattr(self, "_trend_log_key", "")
                    or now_ms - getattr(self, "_trend_log_ts", 0) > 600000):
                self._trend_log_key = key
                self._trend_log_ts = now_ms
                self._log_decision(bars_by_iv, price, equity, now_ms,
                                   "trend_entry", "skip",
                                   "启动对账未能开仓：" + plan.reason,
                                   gates=[], risk_info=None)
            return
        st = self._chan_view(self.trend.state(price))
        if not st["ready"]:
            self._log_decision(
                bars_by_iv, price, equity, now_ms, "trend_wait", "hold",
                "等 %s K 线攒够：%d/%d" % (
                    self.trend.interval_name() if self._is_donchian() else "4h",
                    st["bars"], self._chan_warmup()),
                gates=[], risk_info=None)
            return
        if self.trend.last_eval_bar and self.trend.last_eval_bar <= self._trend_block_bar:
            self._log_decision(bars_by_iv, price, equity, now_ms, "trend_wait", "hold",
                               "本根 4h 内已熔断出局，等下一根再评估", gates=[], risk_info=None)
            return
        # 资金够不够建一手仓，必须和"信号到没到"分开说。
        # 之前无论权益多少都只写"空仓等待"，于是账户只有 0.53U 时，
        # 日志看起来像"在等信号"，实际是"就算信号来了也买不起"。
        # 这两种状态的处置完全不同，混在一起会让人等一个永远不会来的成交。
        short = self._affordability_note(price, equity)
        if short:
            key = "poor|%s|%d" % (int(equity), int(price / 100))
            if (key != getattr(self, "_trend_log_key", "")
                    or now_ms - getattr(self, "_trend_log_ts", 0) > 600000):
                self._trend_log_key = key
                self._trend_log_ts = now_ms
                self._log_decision(bars_by_iv, price, equity, now_ms,
                                   "trend_wait", "hold", short, gates=[], risk_info=None)
            return

        # 下单失败退避期内不重试。放在 want_entry 之前，
        # 是为了在那段时间里连"要不要开仓"都不判——省掉一次无用的下单试探。
        # 日志要说明白是退避，不是没信号：否则运维会以为策略在等条件，
        # 实际上它在等一个自己刚刚触发的失败计时器。
        if now_ms < getattr(self, "_order_retry_ts", 0):
            key = "backoff|%d" % (self._order_retry_ts // 1000)
            if (key != getattr(self, "_trend_log_key", "")
                    or now_ms - getattr(self, "_trend_log_ts", 0) > 600000):
                self._trend_log_key = key
                self._trend_log_ts = now_ms
                left = int((self._order_retry_ts - now_ms) / 1000)
                self._log_decision(bars_by_iv, price, equity, now_ms,
                                   "trend_wait", "hold",
                                   "下单失败退避中：%d 秒后再试（已连续失败 %d 次）"
                                   % (left, getattr(self, "_order_fail_count", 0)),
                                   gates=[], risk_info=None)
            return

        sig = self.trend.want_entry(price)
        if not sig:
            # 趋势策略一天只需要几次判断，3s 一次全写库会淹掉真正的信号
            sig_key = "watch|%s|%d" % (st["above"], int(st["sma"] or 0))  # 已归一化
            if (sig_key != getattr(self, "_trend_log_key", "")
                    or now_ms - getattr(self, "_trend_log_ts", 0) > 600000):
                self._trend_log_key = sig_key
                self._trend_log_ts = now_ms
                if self._is_donchian():
                    watch = ("空仓等待：现价 %.1f %s %d根新高上轨 %.1f（差 %.2f%%）"
                             "｜下一根 %s 收盘 %.1f 小时后"
                             % (price, ">=" if st["above"] else "< ",
                                st["lookback"], st["sma"],
                                (price - (st["sma"] or price)) / (st["sma"] or price) * 100,
                                self.trend.interval_name(),
                                self.trend.next_bar_eta_h()))
                else:
                    watch = ("空仓等待：现价 %.1f %s SMA%d %.1f（差 %.2f%%）"
                             "｜下一根 4h 收盘 %.1f 小时后"
                             % (price, "> " if st["above"] else "< ", st["lookback"],
                                st["sma"],
                                (price - (st["sma"] or price)) / (st["sma"] or price) * 100,
                                self.trend.next_bar_eta_h()))
                self._log_decision(
                    bars_by_iv, price, equity, now_ms, "trend_watch", "watch", watch,
                    gates=[], risk_info=None)
            return

        plan = self._trend_plan(price, equity, sig)
        if not plan.ok:
            self._log_decision(bars_by_iv, price, equity, now_ms, "trend_entry", "skip",
                               "计划被拒：" + plan.reason, gates=[], risk_info=None)
            return
        await self._open(sig, plan, price, equity, now_ms, {}, bars_by_iv)

    def _hold_phrase(self, st: dict) -> str:
        """持仓时的一句话状态——必须和【真的出场规则】一致。

        第九轮引入滞回带之后，这里原本写成两态：
            above ? "价在上方，继续持有" : "已跌破SMA，等下一根确认"
        但出场条件已经不是"跌破均线"，而是"跌破 SMA*(1-h)"。
        价格落在下沿与均线之间时，系统【仍然持有】，而那句话却说
        "已跌破SMA，等下一根确认"——把"还在持有"说成"准备出场"。

        用户要的是"我要知道你在做什么"。日志说反了，比不写更坏：
        事后复盘会以为出场信号早就触发过。
        """
        # 唐奇安的出场线是"下轨"，不是"SMA*(1-h)"。
        # 沿用同一句话会把一个不存在的规则说给用户听，
        # 而他正是靠这句话判断"系统现在是什么状态"。
        if self._is_donchian():
            if st.get("below_lower"):
                return "已跌破 %d 根新低下轨，本根收盘确认出场" % (
                    st.get("exit_m") or 0)
            return "价在下轨 %.1f 之上，继续持有" % (st.get("lower") or 0.0)
        if st.get("exit_above"):
            return "价在最下方出场线之上，继续持有"
        return "已跌破出场线 SMA*(1-h)，等下一根确认"

    def _chan_view(self, st: dict) -> dict:
        """把两个策略的 state() 归一化成决策分支认识的字段。

        ★ 这不是"整洁"，这是 2026-11-02 线上真实断过的故障：
        唐奇安刚上线，_step_trend 里还在读 st["above"] / st["sma"]，
        而唐奇安的 state() 根本没有这两个键 -> 每 3 秒一次 KeyError
        -> 被上层 except 吞成"决策步骤异常"。
        表现和历史上那两次一模一样：**系统看起来在跑（服务 active、看板有数据），
        实际上从未真正评估过一次**，而且日志里只有一行 KeyError。

        修法不是在每个读点加 .get(默认值)——那样会把"没这个字段"
        悄悄变成 0/False，策略于是拿一个假的上轨做判断，更坏。
        修法是让两个 state() 在一处被翻译成同一套语义字段，
        任何未来的读点都只认这一套。键名沿用趋势版（sma/above/lookback），
        因为它们已经是看板契约的一部分。
        """
        if not self._is_donchian():
            return st
        up = st.get("upper")
        dn = st.get("lower")
        out = dict(st)
        out["lookback"] = st.get("entry_n", 0)
        out["sma"] = up                      # 上轨就是唐奇安的"入场线"
        out["above"] = bool(st.get("above_upper"))
        out["entry_line"] = up
        out["exit_line"] = dn
        # 唐奇安没有滞回带，也没有"出场线在均线下方"这回事：
        # 出场判据是"收盘跌破下轨"，直接由 below_lower 表达。
        out["exit_above"] = not bool(st.get("below_lower"))
        out["hyst_pct"] = 0.0
        return out

    def _build_chan_snapshot(self, st: dict, price: float, equity: float) -> dict:
        """唐奇安版因果快照。

        字段语义刻意和 4h 版对齐（sma->upper/lower、entry_line、dist_pct…），
        这样大屏不必分成两套渲染逻辑，也保证了「回测验证的世界」与
        「线上展示的世界」是同一套数字。

        为什么必须单独写而不是硬套趋势版：趋势版读的是 st["sma"]/st["above"]，
        唐奇安根本没有这两个键，硬套会在第一次渲染时 KeyError，
        而 KeyError 会被上层吞成「快照构建失败」——大屏一片空白但系统在跑。
        """
        up, dn = st.get("upper"), st.get("lower")
        snap = {"mode": "donchian", "ready": st.get("ready", False),
                "bars": st.get("bars", 0), "lookback": st.get("entry_n", 0),
                "entry_n": st.get("entry_n", 0), "exit_m": st.get("exit_m", 0),
                "upper": up, "lower": dn,
                "sma": up,                      # 兼容旧看板字段名
                "price": price,
                "above": bool(st.get("above_upper")),
                "next_bar_h": self.trend.next_bar_eta_h(),
                "hold": bool(self.pos),
                "interval": self.trend.interval_name()}
        if getattr(self, "_trend_bar_src", ""):
            snap["bar_src"] = self._trend_bar_src
            ov, lv = getattr(self, "_trend_bar_vol", (0.0, 0.0))
            snap["bar_vol"] = round(float(ov), 3)
            snap["bar_vol_local"] = round(float(lv), 3)
        if st.get("ready") and up and dn:
            snap["entry_line"] = up
            snap["exit_line"] = dn
            snap["dist_pct"] = (price - up) / up * 100.0
            snap["dist_to_exit_pct"] = (price - dn) / dn * 100.0
            snap["need_pct"] = ((up - price) / price * 100.0) if price < up else 0.0
            snap["hyst_pct"] = 0.0
            if price < up:
                try:
                    _roll = self.trend.roll_forward_to_break(price)
                    snap.update(_roll)
                    # 上轨只用 high 计算、且滚动时把最老那根挤出去、
                    # 尾部补【现价】。价格不动时上轨最终收敛到现价本身，
                    # 而进场要求 收盘 > 上轨，所以"等通道自己下来"走不通。
                    if not _roll.get("roll_bars"):
                        snap["roll_never"] = True
                except Exception:
                    logger.warning("通道滚动推算失败", exc_info=True)
            lev = self._plan_leverage()
            snap["target_leverage"] = lev
            snap["exec_market"] = getattr(self.ex, "name", "paper")
            try:
                _sig = {"name": "donchian_preview", "reason": "看板预览", "side": "long"}
                _plan = self._trend_plan(price, equity, _sig)
                if _plan.ok:
                    snap["plan_notional"] = round(float(_plan.notional), 2)
                    snap["plan_qty"] = float(_plan.qty)
                else:
                    snap["plan_notional"] = 0.0
                    snap["plan_qty"] = 0.0
                    snap["plan_blocked"] = _plan.reason
            except Exception as e:
                snap["plan_notional"] = 0.0
                snap["plan_qty"] = 0.0
                snap["plan_blocked"] = "计划计算失败：%s" % e
            # 唐奇安没有硬停损，这两个字段必须显式为 0——
            # 否则大屏会沿用趋势版的"距熔断 X%"，那个数字在这里不存在。
            snap["stop_pct"] = 0.0
            snap["hard_stop"] = False
        if self.pos:
            p = self.pos
            # adopted=True 是给看板看的：这笔仓不是策略开的，引擎【不会】按
            # 通道出场平掉它，只保留熔断止损。不标出来，用户看到的
            # "持仓 0.075 @ 72475 / 出场线 72691" 会让人以为马上要被平。
            snap["pos"] = {"side": p["side"], "qty": p["qty"], "entry": p["entry"],
                           "stop": p["stop"], "entry_ts": p["entry_ts"],
                           "adopted": self._is_adopted()}
            snap["pos_pnl_pct"] = (price - p["entry"]) / p["entry"] * 100.0
            snap["hold_h"] = (int(time.time() * 1000) - p["entry_ts"]) / 3600000.0
            # 接管仓有真实熔断止损，这里就必须显示 True —— 上面那两行
            # 是"策略计划没有硬停损"的口径，不能覆盖到持仓身上。
            if self._is_adopted() and p["stop"] > 0:
                snap["hard_stop"] = True
                snap["stop_pct"] = self.tcfg.trend_stop_pct
        return snap

    def _build_trend_snapshot(self, price: float, equity: float) -> dict:
        st = self.trend.state(price)
        if self._is_donchian():
            return self._build_chan_snapshot(st, price, equity)
        sma = st["sma"]
        snap = {"mode": "trend", "ready": st["ready"], "bars": st["bars"],
                "lookback": st["lookback"], "sma": sma, "price": price,
                "above": st["above"], "next_bar_h": self.trend.next_bar_eta_h(),
                # ★ 人工仓也算"有仓"：否则看板在用户手上有仓时显示"空仓"。
                "hold": bool(self.pos or getattr(self, "adopted_pos", None)),
                "adopted": getattr(self, "adopted_pos", None)}
        # 最近一根 4h K 是从哪来的、量是多少。
        # 收盘价两种口径一致，所以 SMA 区分不出用的是官方还是本地；
        # 只有成交量能区分（官方 8558 vs 本地 117）。不报出来，
        # "回退到本地 bar"在线上就完全不可见。
        if getattr(self, "_trend_bar_src", ""):
            snap["bar_src"] = self._trend_bar_src
            ov, lv = getattr(self, "_trend_bar_vol", (0.0, 0.0))
            snap["bar_vol"] = round(float(ov), 3)
            snap["bar_vol_local"] = round(float(lv), 3)
        if st["ready"] and sma:
            snap["dist_pct"] = (price - sma) / sma * 100.0
            # ★ 触发线不是裸均线。
            #
            # 有滞回带时，进场条件是 收盘 > SMA*(1+h)，比裸 SMA 更晚。
            # 如果这里还按裸 SMA 报「还需 +5.5%」，用户会盯着一个
            # 到了也不会开仓的价格——和第六十六轮把 SMA200 说成静止门槛
            # 是同一类错：报的门槛不是真门槛。
            trig = float(st.get("entry_line") or sma)
            snap["trigger"] = trig
            snap["hyst_pct"] = st.get("hyst_pct", 0.0)
            snap["need_pct"] = (trig - price) / price * 100.0 if price < trig else 0.0
            # need_pct 把门槛当成静止的，但均线每根 4h 都在滚动。
            # 价格完全不动，只要被挤出去的老 K 价高于现价，均线就自己下来。
            # 实测（2026-11-01，价 77719 / SMA 82337）：31 天后自然上穿。
            # 只说「还需涨 5.5%」会把门槛说高，用户会以为在等一个可能不来的上涨。
            # 注意判据用 price < trig（不是 not above）：
            # 价格已经在均线上方、但还在滞回带里时，同样还没到触发线。
            if price < trig:
                try:
                    _roll = self.trend.roll_forward_to_cross(price)
                    snap.update(_roll)
                    # ★ 有滞回带时，「等均线自己下来」这条路【走不通】。
                    #
                    # 价格不动的话，SMA 最终收敛到现价本身；而进场要求
                    # 现价 > SMA*(1+h)。SMA 最多等于现价，永远够不到现价*(1+h)。
                    # 所以开多必须【价格自己涨】，不是等出来的。
                    #
                    # 这不是细节：第六十六轮大屏为了纠正"把门槛说成静止的"，
                    # 加了一句「或价格不动、均线自己下来约 31 天后上穿」。
                    # 有滞回之后那句话变成【假的】——必须改成说清楚"等不到"，
                    # 否则用户会等一件数学上不可能发生的事。
                    if not _roll.get("roll_bars") and                             float(st.get("hyst_pct") or 0.0) > 0:
                        snap["roll_never"] = True
                except Exception:
                    logger.warning("均线滚动推算失败", exc_info=True)
            # 空仓等待时，除了"差多少个点"，还要能回答"历史上的等待一般多久"。
            # 否则用户无法区分「正常等待」和「系统卡住了」——这两种处置完全不同，
            # 而大屏上都只是一句"空仓等待"。
            # 数据是历史频率、不是预测，source 一起带上，看板要标明。
            # 判据用 price < trig（不是 not above）：
            # 价格已在裸均线上方、但还在滞回带里时，同样还没进场、同样该给预期。
            # 而 expected_wait 要带上滞回半宽，否则它回答的是
            # "涨回裸均线要多久"，比真正进场的门槛乐观（实测差 0~0.8 天）。
            if price < trig and not self.pos:
                try:
                    from .wait_stats import expected_wait
                    ew = expected_wait(snap["dist_pct"], snap.get("hyst_pct") or 0.0)
                    if ew:
                        snap["wait"] = ew
                except Exception:
                    logger.warning("等待预期查询失败", exc_info=True)
            lev = self._plan_leverage()
            snap["target_leverage"] = lev
            snap["exec_market"] = getattr(self.ex, "name", "paper")
            # 必须直接问引擎要计划，不能在这里重算一遍。
            #
            # 以前这里是自己算的：notional = equity * lev，qty 用 round()。
            # 而 _trend_plan 真正的算法是：
            #   notional = equity * lev / (1 + fee_buffer)   <- 漏了 0.3% 手续费缓冲
            #   qty      = int(...) * step                   <- 向下取整，不是四舍五入
            # 于是看板显示的"届时仓位"比引擎实际下的单更大。
            #
            # 数字差得不多（100U 账户差 0.3%），但性质很坏：
            # 用户在大屏上看到的不是系统要做的事，而是另一个系统要做的事。
            # 而"我要知道你在做什么"这条需求，前提就是两者必须同一份计算。
            #
            # 顺带说明为什么必须是向下取整：四舍五入会向上超配，
            # 实测 180 次开仓里有几次资金使用率达到 131%。
            try:
                _sig = {"name": "trend_preview", "reason": "看板预览",
                        "side": "long"}
                _plan = self._trend_plan(price, equity, _sig)
                if _plan.ok:
                    snap["plan_notional"] = round(float(_plan.notional), 2)
                    snap["plan_qty"] = float(_plan.qty)
                else:
                    # 计划不可行就把原因直接摆到看板上，
                    # 不能显示一个"看起来会有"的仓位
                    snap["plan_notional"] = 0.0
                    snap["plan_qty"] = 0.0
                    snap["plan_blocked"] = _plan.reason
            except Exception as e:
                snap["plan_notional"] = 0.0
                snap["plan_qty"] = 0.0
                snap["plan_blocked"] = "计划计算失败：%s" % e
            snap["stop_pct"] = self.tcfg.trend_stop_pct
        if self.pos:
            p = self.pos
            snap["pos"] = {"side": p["side"], "qty": p["qty"], "entry": p["entry"],
                           "stop": p["stop"], "entry_ts": p["entry_ts"],
                           "adopted": self._is_adopted()}
            snap["pos_pnl_pct"] = (price - p["entry"]) / p["entry"] * 100.0
            snap["hold_h"] = (int(time.time() * 1000) - p["entry_ts"]) / 3600000.0
        return snap

    def _seed_liq_cache_from_equity(self, eq, now_ms: int) -> None:
        """用 `equity()` 顺手带回来的真实爆仓价刷新缓存（A3）。

        为什么单独抽成一个方法：这段逻辑原来写在 `_step` 里，而 `_step`
        依赖十几个协作者 —— 于是没有任何测试能证明它**真的执行了**。
        抽出来之后，"缓存到底有没有被刷新"变成一个可以直接断言的函数，
        而不是一句只在源码里看起来存在的赋值。

        短 TTL（5 秒）而不是当成永久值：保证它只活过一个 tick，
        下一个 tick 的 `equity()` 会再刷一次。`equity()` 失败时缓存
        也不会因此无限期变陈旧 —— `_live_liq_price` 还有自己的兜底路径。
        """
        liq = 0.0
        if isinstance(eq, dict):
            try:
                liq = float(eq.get("liq_price") or 0.0)
            except (TypeError, ValueError):
                liq = 0.0
        if liq > 0:
            self._liq_cache = (now_ms, liq, 5000)

    async def _confirm_stop_price(self, local_px: float) -> float:
        """向交易所复核一次价格。拿不到就返回 0（表示无法确认，按本地价执行）。

        ★ A2（2026-11-25 交易域审查）：复核必须与**触发价同源**。

          触发价是 `self.feed.agg.current(3000).close` —— 由成交推动的
          3 秒聚合收盘价。以前复核调 `mark_price()`（标记价 = 指数价 +
          基差平滑），两者不是一个东西：

              快跌时 last 先动、mark 慢半拍 →
              「本地已触发止损、交易所未触发」→ 判「行情陈旧」→ 拒绝平仓。
              而那正是最该平的那一秒。

          而且币安 STOP/STOP_MARKET 的默认触发口径是
          `workingType=CONTRACT_PRICE`（最新成交价），不是标记价 ——
          拿标记价复核一张按最新成交价触发的止损，本身就对不上。

          改成取最新成交价之后，"两个价格不同"才真正等于
          "其中一个是陈旧的"，这道闸才判对了东西。
          `mark_price()` 仍保留给记账兜底（那里要权威价，不要可成交价）。
        """
        # 优先最新成交价；执行器没实现就退回标记价（纸面/测试替身）。
        fn = (getattr(self.ex, "last_trade_price", None)
              or getattr(self.ex, "mark_price", None))
        if fn is None:
            return 0.0
        try:
            return float(await fn() or 0.0)
        except Exception as e:
            logger.warning("复核价格失败，按本地价执行：%s", e)
            return 0.0

    def _is_spot(self) -> bool:
        """★ 永远返回 False。无论配置、无论执行器名字。

        2026-11-17 用户裁决：「我们是合约账户做交易，我不想看到现货相关的
        东西影响到我们了！」

        为什么不是删掉这个方法、而是让它恒 False：
        它的 7 个调用点（杠杆 / 步长 / 手续费缓冲 / 最小名义 / 钱包提示 / dust 清理）
        每一处都带着一串现货专用常量。直接删方法要同时改 7 处，
        任何一处漏改就是静默按现货记账（这个项目最吃亏的失败方式）。
        恒 False 让所有分支同时失效，且每个分支变量都被注销。

        ★ 它不是“看不见就不存在”：`tests/test_perp_only.py` 钉住
          这个方法恒 False，且配置层面拒绝 `exec_market=spot`。
        """
        return False

    def _chan_warmup(self) -> int:
        """策略变热需要多少根 K。

        唐奇安要 entry_n + 2 根（判定那根的窗口 n 根 + 上一根做"新鲜突破"判断）；
        4h SMA 要 sma_lookback + 1 根。写错这个数只有一个后果：
        策略在数据还不够时就报"ready"，用半截窗口算出错误的通道。
        """
        if self._is_donchian():
            return int(getattr(self.tcfg, "donchian_entry", 150) or 150) + 2
        return int(self.tcfg.sma_lookback) + 1

    @staticmethod
    def _norm_side(side) -> str:
        """兼容旧调用点的别名，实现见模块级 `norm_side()`。"""
        return norm_side(side)

    def _is_adopted(self) -> bool:
        """当前是否存在「对账接管」来的人工仓（不是策略自己开的）。

        为什么不能只看内存里的一个布尔：进程重启后持仓是从
        trades 表恢复的，那个布尔不会跟着走。
        唯一能活过重启的载体就是 open_reason —— 所以判断也必须读它。

        ★ 2026-11-24 拆仓后：人工仓存放在 `self.adopted_pos`，
          系统仓在 `self.pos`。所以主判据变成「adopted_pos 非空」。

        ★ 但**保留**对 `self.pos` 的兜底判断（两者取或）：
          任何还没改到的新代码路径、测试替身、或者从旧版本升级时遗留的
          状态，都可能把一笔接管仓放进 `self.pos`。这道闸必须**宁可多触发**——
          它拦的是「拿策略规则去平用户手工仓」，漏一次就是真钱。
          读不到 open_reason 时返回 False，维持「按策略仓处理」的老行为，
          那一条方向相反（宁可多管一笔策略仓，也不要让策略仓无人看管）。
        """
        # ★ 用 getattr 而不是 `self.adopted_pos`：测试替身（SimpleNamespace）
        #   和"跨版本恢复的旧状态对象"都可能没有这个属性，而这道闸是**安全闸**，
        #   它自己抛 AttributeError 等于把归属判断整段跳过 —— 那就是 11-24 事故。
        #   getattr 默认 None = "没有人工仓"，随后仍会走 self.pos 的兜底判断。
        if getattr(self, "adopted_pos", None):
            return True
        p = self.pos
        if not p:
            return False
        return str(p.get("open_reason") or "").strip() == ADOPT_REASON

    def _adopted_slot(self) -> Optional[dict]:
        """取「人工仓」那一份，并告诉调用方它放在哪个槽里。

        返回 ``(pos_dict, "adopted"|"pos"|"")``。`"pos"` 只出现在旧状态兜底
        （接管仓被放进了 `self.pos`）时，清空时要清对槽，不能清错。
        """
        _a = getattr(self, "adopted_pos", None)
        if _a:
            return _a, "adopted"
        p = self.pos
        if p and str(p.get("open_reason") or "").strip() == ADOPT_REASON:
            return p, "pos"
        return None, ""

    # ---------------------------------------------------------- 交易所事实（T211）

    #: 交易所事实的缓存 TTL（毫秒）。
    #:
    #: ★ 为什么需要缓存：`_step` 每 3 秒一次，同一次决策里会问好几遍
    #:   「现在有多少仓」。每次都从镜像推导一遍不仅浪费，还会让
  #:   同一拍里两次读取可能落在两个版本上（一半旧一半新）。
    #:   缓存以**版本号**为键，所以「内容变了立刻失效」，不靠时间去猜。
    TRUTH_CACHE_TTL_MS = 1000

    def _truth_cache(self) -> dict:
        c = getattr(self, "_truth_cache_state", None)
        if c is None:
            c = self._truth_cache_state = {"ver": -1, "ts": 0, "val": None}
        return c

    def _exchange_position(self) -> dict:
        """**交易所净持仓**的统一读法（T211）。带证据，走缓存。

        返回与 `AccountMirror.position_view()` 同形，另加 `source`：
            source = "mirror"  来自账户镜像（正常路径）
            source = "none"    没有账户模块（纸面/测试替身）→ known=False

        ★ 关键约定：`known=False` 表示**不知道**，不是「空仓」。
          调用方把「不知道」当成「没有仓」是这一类事故的共同形状：
          用户手工加了仓，系统说"我没有仓" → 再开一笔 → 双倍敞口。
        """
        acct = getattr(self, "account", None)
        if acct is None:
            return {"qty": 0.0, "known": False, "version": -1, "age_ms": -1,
                    "stale": True, "stale_reason": "no_account_module",
                    "source": "none"}
        try:
            # ★ 必须按【本引擎交易的品种】过滤：镜像存的是全账户所有品种，
            #   加总出来的数字不是我们的敞口（2026-12-10 生产回归：账户里有
            #   2.4 的其它品种 → 每 60 秒一次假分歧 + 一次全量对账）。
            view = dict(acct.position_view(
                getattr(self.tcfg, "symbol", "") or "") or {})
        except Exception as e:                              # noqa: BLE001
            # 镜像读失败 = 不知道。绝不当成空仓。
            logger.warning("[事实] 读镜像持仓失败（按未知处理）：%s", e)
            return {"qty": 0.0, "known": False, "version": -1, "age_ms": -1,
                    "stale": True, "stale_reason": "mirror_error",
                    "source": "none"}
        view["source"] = "mirror"
        return view

    def _exchange_position_cached(self) -> dict:
        """同上，但同一版本**同一拍内只推导一次**（见 TRUTH_CACHE_TTL_MS）。"""
        view = self._exchange_position()
        c = self._truth_cache()
        now = int(time.time() * 1000)
        _v = view.get("version")
        ver = -1 if _v is None else int(_v)
        # 版本变了立刻重算；版本不变且没超 TTL 就复用
        ttl = int(getattr(self, "TRUTH_CACHE_TTL_MS", 1000) or 0)
        if (c["val"] is not None and ver >= 0 and ver == c["ver"]
                and now - int(c["ts"] or 0) <= ttl):
            return dict(c["val"])
        c["ver"], c["ts"], c["val"] = ver, now, dict(view)
        return dict(view)

    def _memory_net_qty(self) -> float:
        """内存里「我以为有多少仓」：系统仓 + 人工仓的带符号和。

        ★ 只用于**和交易所比**，绝不能当事实用（T211）。
        """
        total = 0.0
        for slot in (getattr(self, "pos", None),
                     getattr(self, "adopted_pos", None)):
            if not slot:
                continue
            q = float(slot.get("qty") or 0.0)
            total += q if self._norm_side(slot.get("side")) == "long" else -q
        return total

    def _position_evidence(self) -> dict:
        """「本地认为有仓」这条判断的**证据来源**（T211 验收第 2 条）。

        返回 {source, known, qty_ex, qty_mem, version, age_ms, stale, agreed}。

        ★ 为什么判定必须带证据：`if self.pos:` 这种写法只说明
          「内存里有一个字典」，不说明「交易所上真有这个仓」。
          一旦两者不一致，任何基于它的开仓判断都是在赌。
        """
        ex = self._exchange_position_cached()
        mem = self._memory_net_qty()
        qty_ex = float(ex.get("qty") or 0.0)
        known = bool(ex.get("known"))
        tol = 1e-9
        # ★ 用 is None 判缺省，不用 `or`：version=0、age_ms=0 都是**合法值**，
        #   `x or -1` 会把「刚同步完（0 毫秒前）」写成「从未同步（-1）」——
        #   这类「把真实值当缺失」的写法在 T213 里已经坑过一次（data_ts>0）。
        _ver = ex.get("version")
        _age = ex.get("age_ms")
        return {"source": ex.get("source") or "none",
                "known": known,
                "qty_ex": qty_ex,
                "qty_mem": mem,
                "version": (-1 if _ver is None else int(_ver)),
                "age_ms": (-1 if _age is None else int(_age)),
                "stale": bool(ex.get("stale")),
                "agreed": bool(known and abs(qty_ex - mem) < tol)}
    def _align_memory_with_mirror(self) -> None:
        """分歧纠正：内存净仓 vs 交易所净仓不一致 → 留痕 + 立即对账。

        ★ T211 验收第 3 条：分歧从「只记 account_divergence」升级为
          「纠正内存 + 留痕」，且**不许触发重复开平仓**。

        为什么纠正的方式是「强制对账」而不是直接改 self.pos：
          交易所只给**净持仓**，不给按来源拆分（系统仓/人工仓）。
          直接把净额写进 self.pos 会把人工仓算成系统仓 —— 那会
          让策略规则去平用户的仓，正是 §13.2 裁决 C 明令禁止的。
          `reconcile_live()` 是唯一知道怎么拆的地方（它有 trades 账、
          有接管逻辑、有硬停判据）；我们只负责**让它立刻跑**。

        ★ 三条不动作的红线：
          1. known=False（镜像从没同步成功）→ 什么都不做。
             拿「不知道」去纠正内存，只会把好数据改成坏的。
          2. stale=True → 不纠正，只记一次（陈旧时交易所视图本身可疑）。
          3. 60 秒内不重复强制对账 —— 否则每一拍都排队对账，
             而对账本身要打交易所接口，会被限频，还会把日志刷满。
        """
        ev = self._position_evidence()
        if not ev["known"]:
            return                          # 不知道 ≠ 空仓，绝不据它纠正
        if ev["stale"]:
            # 视图被判定为陈旧时不纠正：陈旧的镜像说「你只有 0.3」
            # 可能只是推流断了，照它触发对账会在断线期间每 60 秒
            # 刷一条风险事件，而真正该做的是等 poller 自愈。
            return
        if ev["agreed"]:
            self._mirror_diverged_since = 0
            return
        now = int(time.time() * 1000)
        last = int(getattr(self, "_mirror_align_last_ms", 0) or 0)
        gap = now - last
        detail = ("内存净仓 %+.8f vs 交易所净仓 %+.8f（差 %+.8f，镜像版本 %d，"
                  "数据 %d 秒前，stale=%s）"
                  % (ev["qty_mem"], ev["qty_ex"], ev["qty_ex"] - ev["qty_mem"],
                     ev["version"],
                     max(0, ev["age_ms"]) // 1000 if ev["age_ms"] >= 0 else -1,
                     ev["stale"]))
        if gap < 60000:
            return                          # 已经纠正过，等对账结果，别刷屏
        self._mirror_align_last_ms = now
        logger.warning("[事实] 内存与镜像持仓分歧 → 立即对账：%s", detail)
        try:
            self.db.log_risk("memory_vs_mirror_diverged", detail[:300])
        except Exception:                   # noqa: BLE001
            pass
        try:
            self._push("【事实】内存与交易所持仓分歧",
                       detail + "\n已触发立即对账（不改内存，由对账决定怎么拆账）",
                       key="memory_vs_mirror_diverged", min_gap_s=900)
        except Exception:                   # noqa: BLE001
            logger.debug("[事实] 分歧告警推送失败", exc_info=True)
        # ★ 走既有的强制对账钩子（T212 的 5 分钟周期由它兜底，这里只是让它提前）
        self._force_reconcile_now = True
    def _is_donchian(self) -> bool:
        """当前是否跑唐奇安策略。

        单一口径：只认配置值。策略实例是懒加载的（第一次进分支才建），
        所以不能靠 self.strat is not None 判断。
        """
        return str(getattr(self.tcfg, "strategy", "") or "").lower() == "donchian"

    def _is_chan(self) -> bool:
        """是否走通道/趋势这一族（4h SMA 与 1h 唐奇安共用同一条执行链）。

        为什么合成一个谓词：两者的执行语义完全一样——空仓判入场、持仓判出场、
        不做 T+0 止损、不做可达性门、不套连亏冷却。分成两处判断迟早会漏掉一处，
        而漏掉的那一处会静默跑一套没验证过的风控。
        """
        return str(getattr(self.tcfg, "strategy", "") or "").lower() in ("trend", "donchian")

    def _is_pending(self) -> bool:
        """是否走「提前挂单」策略。单一口径：只认配置值。"""
        return str(getattr(self.tcfg, "strategy", "") or "").lower() == "pending"

    def _pending_is_dry(self) -> bool:
        """本轮是否「只出计划不挂单」。

        默认值来自配置（`trading.pending_dry_run`），构造参数可以覆盖它
        —— 测试和临时演练都用得上，但**线上唯一权威是配置**。
        """
        if self._pending_dry is not None:
            return bool(self._pending_dry)
        return bool(getattr(self.tcfg, "pending_dry_run", True))

    async def _pending_cancel_on_conflict(self) -> int:
        """已有持仓时，撤掉还没成交的**反包K** 挂单。返回撤掉几张。

        ★ 为什么需要它（SPEC §2.7 方案A，用户 2026-11-26 选定）：

          三条形态是"多张预期并存"的设计，反包K 是"单仓"。若三引线先成交、
          反包K 的限价单还挂在交易所上，那张单之后照样可能成交 —— 于是
          同一时刻有两笔仓，而 `sizing.risk_pct` 只保证"每张单"的风险预算，
          总敞口会翻倍。`_gate_pending_single_position` 只能拦住**新**的下单，
          拦不住**已经挂出去**的单，所以这里必须主动撤。

        ★ 只撤反包K：
          撤别的形态等于改变它们的策略语义（它们本来就允许多单并存）。

        ★ 撤单是安全动作：撤的是**未成交**的挂单，不可能亏钱；
          撤不掉最多是留着，`_gate_pending_single_position` 仍会拦住
          后续更危险的加仓。所以这里失败只记日志，不抛。

        ★ 判据用 `working_orders`（交易所侧真实挂单）还是 state？
          用 state：`ARMED`（已挂出、未成交）就是要撤的那一批。
          `EXPECTED` 还没挂出去，交给单仓门拦即可，不必造 cancel 动作
          （造了会撤一张不存在的单，日志里全是噪音）。
        """
        from . import pending_thesis_store as _PTS
        from . import thesis as _T

        pos = getattr(self, "pos", None) or {}
        adop = getattr(self, "adopted_pos", None) or {}
        if abs(float(pos.get("qty") or 0.0)) <= 0 \
                and abs(float(adop.get("qty") or 0.0)) <= 0:
            return 0                      # 空仓：没有冲突

        try:
            rows = self.pending.live(limit=200)
        except Exception:
            logger.warning("[挂单] 冲突撤单读不到 live 列表", exc_info=True)
            return 0
        kind_now = _engulf_kind()
        n = 0
        failed = 0
        for row in rows or ():
            try:
                th = _PTS.thesis_of(row)
                if str(getattr(th, "kind", "") or "") != kind_now:
                    continue
                if str(row.get("state") or "") != _T.ARMED:
                    continue
                tid = str(row.get("thesis_id") or "")
                if not tid:
                    continue
                # ★★ 2026-11-28 修复：这里原来只 `put_action(kind="cancel")`，
                #   然后无条件 `n += 1` 并写风险事件「已撤 N 张」。
                #
                #   但 `pending_actions()`（读 applied=0 的唯一入口）**全仓没有
                #   任何生产调用点** —— 只有 tests 用。真正执行动作的
                #   `_apply_pending_action` 只吃状态机返回的 `res.actions`。
                #   于是这张单**从来没被撤过**，而日志和 risk_events 都写着
                #   「已撤」—— 一条与事实相反的记录，比没有记录更能把排查带偏。
                #
                #   现在：真撤（复用 `_pending_cancel` 的 client_id 口径），
                #   撤成功才计数并把状态落成 CANCELLED；撤不掉就记失败，
                #   **绝不再谎报**。
                cid = pending_client_id(tid)
                fn = getattr(self.ex, "cancel_order", None)
                if fn is None:
                    logger.error("[挂单] %s 冲突撤单：执行器不支持撤单", tid)
                    failed += 1
                    continue
                ok = await fn(client_id=cid)
                if not ok:
                    # 撤单返回 False 可能是「已经成交 / 已经不在了」。
                    # 这时**不能**标 CANCELLED —— 它可能已经变成持仓，
                    # 交给状态机的成交/幽灵分支去收口。
                    failed += 1
                    logger.error(
                        "[挂单] %s 冲突撤单未成功（可能已成交），"
                        "保持现状交给状态机收口", tid)
                    continue
                # 状态必须落地，否则状态机继续把它当 ARMED，每轮重复撤
                try:
                    _row = self.pending.get(tid)
                    if _row:
                        _row["state"] = _T.CANCELLED
                        _row["note"] = "conflict_with_position"
                        self.pending.upsert_thesis(_row)
                except Exception as e:
                    logger.error("[挂单] %s 撤单成功但落状态失败：%s", tid, e)
                n += 1
                logger.warning("[挂单] %s 反包K 挂单与已有持仓冲突，已撤单", tid)
            except Exception as e:
                failed += 1
                logger.error("[挂单] 冲突撤单处理 %r 失败：%s", row, e)
        if n:
            try:
                self.db.log_risk("pending_cancel_on_conflict",
                                 "已撤 %d 张反包K 挂单（已有持仓）" % n)
            except Exception:
                pass
        if failed:
            try:
                self.db.log_risk("pending_cancel_on_conflict_failed",
                                 "%d 张反包K 挂单撤单未成功（可能已成交，"
                                 "交由状态机收口）" % failed)
            except Exception:
                pass
        return n

    # ------------------------------------------------ 人工终止（T218）
    async def manual_stop(self, thesis_id: str, reason: str = "",
                          operator: str = "") -> Dict[str, Any]:
        """★ 人工终止一条计划。**只终止计划，不平仓**（用户 2026-12-10 决定）。

        返回 {"ok": bool, "state": str, "detail": str, ...}，不抛异常 ——
        入口是给人按的，失败必须能用一句话说清，而不是 500。

        ## 为什么这个方法必须写在引擎里，而不是 web 层

        撤单要用 pending_client_id() 的 client_id 口径、要知道"撤单返回 False
        可能是已成交"、要按事实落终态。这些都是**交易所知识**，全仓只有这里
        有一份。web 层再写一份，迟早和这里漂移 —— 而漂移的表现是
        "界面上写着已终止、交易所还挂着单"。

        ## 为什么不用动作队列（曾以为的最佳方案）

        本来打算 put_action(kind="cancel") 让引擎下一轮执行。查了才发现
        pending_actions()（读 applied=0 的唯一入口）**全仓没有生产调用点**：
        _apply_pending_action 只吃状态机当轮算出的 res.actions。
        投进去的动作永远不会被执行 —— 而库里会留下一条"看起来已撤"的记录。
        这个坑 engine.py 6xxx 行那段注释已经踩过一次（"一条与事实相反的记录，
        比没有记录更能把排查带偏"）。所以这里走**真撤**。

        ## 三步，顺序不能换

          ① 先落**意图**（set_manual_stop，粘性）：哪怕后面撤单失败，
             "人按过终止"这件事也必须成立，且高于状态机 —— 否则下一轮
             重算会把状态写回 EXPECTED，计划复活；
          ② 再**真撤**交易所单：撤成功才落 CANCELLED（撤失败可能是已成交，
             不能凭撤失败就写终态）；
          ③ 最后**留痕**：risk 事件 + 日志，写明是人工终止及原因。
        """
        from . import thesis as _T          # 局部别名与本模块其他方法一致
        tid = str(thesis_id or "").strip()
        if not tid:
            return {"ok": False, "detail": "thesis_id 不能为空"}
        try:
            row = self.pending.get(tid)
        except Exception as e:
            return {"ok": False, "detail": "读计划失败：%s" % str(e)[:120]}
        if not row:
            return {"ok": False, "detail": "没有这条计划：%s" % tid[:80]}

        filled_ts = int(row.get("filled_ts") or 0)
        exit_ts = int(row.get("exit_ts") or 0)
        state = str(row.get("state") or "")
        # ★ 已成交/已平仓：按用户决定**不平仓**，明确告知去走平仓流程。
        #   绝不做"顺手帮你平掉"——那是另一笔真金白银的动作，不该藏在
        #   「终止计划」这个按钮后面。
        if filled_ts > 0 or exit_ts > 0:
            return {"ok": False, "state": state, "need_close": True,
                    "detail": "这条计划已成交（filled_ts=%d），终止不平仓 —— "
                              "请先平仓，或另走平仓流程" % filled_ts}

        now_ms = int(time.time() * 1000)
        note = "人工终止：%s" % (str(reason or "").strip()[:200] or "未填原因")
        try:
            self.pending.set_manual_stop(tid, now_ms, note)
        except Exception as e:
            return {"ok": False, "detail": "记录人工终止失败：%s" % str(e)[:120]}

        # 已经是终态（比如引擎自己刚判失效）：意图已留痕，没有单可撤。
        if state in _T.TERMINAL_STATES:
            self._log_manual_stop(tid, note, state, operator, "")
            return {"ok": True, "state": state, "already_terminal": True,
                    "detail": "计划已经在终态 %s，已记录人工终止" % state}

        # ② 真撤：只在"可能挂过单"的状态上尝试。
        cancel_tried = False
        cancel_ok = False
        if state in (_T.ARMED, _T.FILLED):
            cancel_tried = True
            fn = getattr(self.ex, "cancel_order", None)
            if fn is None:
                logger.error("[人工终止] %s：执行器不支持撤单", tid)
            else:
                try:
                    cancel_ok = bool(await fn(client_id=pending_client_id(tid)))
                except Exception as e:
                    logger.error("[人工终止] %s 撤单异常：%s", tid, e)
                    cancel_ok = False

        if cancel_tried and not cancel_ok:
            # ★ 撤不掉不能凭"撤失败"写终态：可能已经成交。复查一次事实。
            try:
                brief = self.pending.thesis_brief(tid) or {}
            except Exception:
                brief = {}
            if int(brief.get("filled_ts") or 0) > 0:
                self._log_manual_stop(tid, note, state, operator,
                                      "撤单时发现已成交")
                return {"ok": False, "state": state, "need_close": True,
                        "detail": "撤单时发现这条计划**已经成交**，未平仓；"
                                  "请走平仓流程（人工终止意图已记录）"}
            self._log_manual_stop(tid, note, state, operator, "撤单未成功")
            return {"ok": False, "state": state, "cancel_failed": True,
                    "detail": "撤单未成功，计划保持 %s；人工终止意图已记录，"
                              "下一轮会禁止它复活，请稍后重试或人工处理" % state}

        # 撤成功（或本来就没挂过单）→ 落终态。必须落，否则状态机还会推进它。
        try:
            _row = self.pending.get(tid) or row
            _row["state"] = _T.CANCELLED
            _row["note"] = note
            self.pending.upsert_thesis(_row)
        except Exception as e:
            logger.error("[人工终止] %s 落终态失败：%s", tid, e)
            return {"ok": False, "state": state,
                    "detail": "撤单已成功但落终态失败：%s" % str(e)[:120]}

        self._log_manual_stop(tid, note, _T.CANCELLED, operator,
                              "已撤单" if cancel_tried else "未挂过单")
        return {"ok": True, "state": _T.CANCELLED, "cancelled_order": cancel_tried,
                "detail": ("已撤回交易所挂单并终止计划" if cancel_tried
                           else "计划未挂过单，已终止")}

    def _log_manual_stop(self, tid: str, note: str, state: str,
                         operator: str, how: str) -> None:
        """留痕：人工终止必须能被事后查出来是谁、什么时候、为什么。"""
        msg = "%s（%s%s）" % (note, state, "，" + how if how else "")
        if operator:
            msg += "｜操作人=%s" % str(operator)[:40]
        try:
            self.db.log_risk("manual_stop", "%s: %s" % (tid, msg))
        except Exception:
            logger.warning("[人工终止] 写 risk 事件失败 %s", tid)
        logger.warning("[人工终止] %s %s", tid, msg)

    def _pending_harvest(self, b15, b5=None) -> None:
        """从计划源采集**当前这一根 K** 上新生的计划。

        ★★ 为什么必须按时间过滤

          `detect_all()` 扫的是**全历史**，返回的也是全部历史计划
          （真实数据：180 天 **11 条**）。如果不过滤就全插进去，
          引擎会在开盘那一刻按**几个月前的价位**挂出 11 张单。
          而且每一张看起来都合法：价位自洽、止损合规、方向正确。
          这种错误不会报错，只会表现为“一开机就满仓”。

        ★★ 2026-11-20 修：**时钟必须跟着形态的周期**

          三引线声明在 **5m** 收盘上（`claim_on_entry=True`，
          `effective_claim_ts` 是那根 5m 的起始时刻，例如 10:05），
          而采集原来只拿**最后一根 15m** 的 ts 去比。5m 的时刻和 15m
          的时刻（10:00 / 10:15）基本不可能相等 → 三引线的计划
          **一条都采不到**，永远是 0 条预期。

          这不是「偶尔漏一条」：它让 5m 周期的形态**整体失效**，
          而表现只是「没有计划」，看起来像行情没配合。

          现在的判据按形态自己的时钟走：
            · `claim_on_entry=True`  → 和「最后一根 5m」比
            · 否则（15m 口径）        → 和「最后一根 15m」比
          `thesis_id` 是 `方向-形态-bar_ts` 的确定值、store 按主键覆盖，
          所以重复采集是幂等的（不会插出两条）。

        不报错的三种情形（都要留痕，不许静默）

          1. 没接计划源 → 告警一次，然后不产生计划（而不是崩）。
          2. 计划源抛错 → 记风控，本根 K 不采集（不能因为源坏了就
             让已有持仓的推进也停下来）。
          3. 一根 K 里重复调用 → 直接返回（全库扫一遍不便宜）。
        """
        if self.pending_source is None:
            if not self._pending_source_warned:
                self._pending_source_warned = True
                detail = (
                    "挂单策略没接计划源（pending_source=None）：永远不会有新计划，"
                    "也就永远不会下单。实盘必须注入 PlanSource.plans。")
                logger.error("[挂单] %s", detail)
                try:
                    self.db.log_risk("pending_source_not_wired", detail[:300])
                except Exception:
                    pass
            return

        cur15 = 0
        for b in reversed(list(b15 or ())):
            cur15 = int(getattr(b, "ts", 0) or 0)
            if cur15:
                break
        cur5 = 0
        for b in reversed(list(b5 or ())):
            cur5 = int(getattr(b, "ts", 0) or 0)
            if cur5:
                break
        # 节流：按 5m 时钟（采集节奏 = 状态机推进节奏）
        cur = cur5 or cur15
        if not cur or cur == self._pending_harvest_ts:
            return

        # ★★ T236（2026-12-11 审计 A1）：游标必须在**采集成功之后**才推进。
        #
        #   原来这一行 `self._pending_harvest_ts = cur` 就在上面 return 的下一句，
        #   也就是**先记账、后干活**。计划源只要抛一次异常（读库抖动、参数解析
        #   失败、SQLite busy…），这个 5m 窗口的 `cur` 就已经等于游标了 —— 后面
        #   每一个 tick 都在上面那行 return 掉，**这一根的信号永久丢失**：
        #   不重试、没有终态、账户流场里连一行都看不到，事后和「没形态」同形。
        #
        #   现在改成真正的事后记账：只有计划源真的返回了才推进游标。
        #   失败时保持旧值，下一个 tick 自然重试（计划源是幂等的，
        #   `plan_key` 保证重复采集不会插出两条）。
        #
        #   ★ 用户 2026-12-11 的硬要求：「系统决策不能停，该出什么信号出什么
        #     挂单照常，不能挂要在账户流场的执行链路出原因即可」。
        #     信号采集这一层不许因为任何与形态无关的原因静默丢根。

        # ★ 参数**只生成一次**，计划发现和建预期共用同一份。
        #   分两次调 `_pending_params()` 就等于两个来源：一旦其中一次拿到
        #   None（`_sizing_params()` 失败时的兜底），计划按 A 组参数算、
        #   预期按 B 组参数落库，止损/超时/衰减会各说各话。
        #   ★ 2026-12-11（A2）：`_pending_params()` 从 try **之外**挪进来了 ——
        #     它在外面时，一次参数解析异常会一路冒到 `_step_pending`，
        #     把整根 5m 的状态机（含已有持仓的成交/出场判定）一起带走。
        try:
            params = self._pending_params()
            # ★ 用 getattr 兜底：这个属性只有 `__init__` 才写，而它只决定
            #   「要不要多传一个 cur15」。任何伪造引擎状态（测试、离线回放、
            #   局部构造）都不该因为缺这个属性把整条采集链路打断 —— 上一版
            #   就是直接访问，结果一个既有测试从「计划被采集」变成「计划源
            #   出错」，而错误被 except 吞成一行日志。
            if getattr(self, "_pending_source_cur15", False):
                plans, stats = self.pending_source(params, cur15=cur15)
            else:
                plans, stats = self.pending_source(params)
        except Exception as e:
            # ★ T236：**不推进游标** —— 下一个 tick 会重试同一个 5m 窗口。
            #   日志里必须写明这一点，否则运维会以为这一根已经放弃了。
            logger.error("[挂单] 计划源出错，本根不采集（游标未推进，下一 tick 重试）：%s",
                         e, exc_info=True)
            try:
                self.db.log_risk("pending_source_error", str(e)[:200])
            except Exception:
                pass
            return

        #: ★★ T236（A1）：**采集成功才记账**。
        #:   失败时保持旧值，下一个 tick 用同一个 `cur` 再试一次。
        #:   这是本次审计里唯一能让「信号永久丢失」的那条路径。
        #:
        #:   ★ 重试是**有界**的，这是刻意的：`_step_pending` 的 5m 游标
        #:     在 `_pending_harvest` **返回之后**才推进（T237），而本函数
        #:     捕获异常后会正常返回 —— 所以一个 5m 窗口最多重试一次（约 3 秒后），
        #:     而不是「一直重试到成功」。选有界而不是无限，是因为无限重试
        #:     在计划源持续坏掉时会变成每 3 秒一条 ERROR + 一条 risk 事件，
        #:     一天 28800 条，把 risk_events 里真正的故障彻底淹掉 ——
        #:     本仓库已经吃过一次这个亏（`_stop_fail_once`：1 小时 1725 条）。
        #:     一次重试已经能覆盖 SQLite busy / 网络抖动这类瞬时故障。
        self._pending_harvest_ts = cur

        from . import pending_plan as _P
        from . import pending_thesis_store as _PTS
        from . import thesis as _T
        #: ★★ 2026-12-04（CAL-1）：**两套口径必须分开记**。
        #:
        #:   `stats` 来自 `detect_all`，而 `PlanSource` 的 `LOOKBACK_15M=None`
        #:   —— 它每轮都扫**全历史**（实测 62 天 / 6000 根 15m）。于是
        #:   `三引线:ok=721` 是 62 天累计，**不是本轮**。日志原来原样写
        #:   「本轮 0 条新计划…三引线:ok=721」，读起来是「721 个信号被卡住」，
        #:   而本轮可能一个都没触发 —— 这正是「拿不承载该信息的字段判事」。
        #:
        #:   本轮口径只能在这里算：`cur15`/`cur5` 是这里唯一的权威。
        #:   （让 `detect_all` 自己从 `ctx.bars15[-1]` 推就是第二个来源，
        #:     而两条路径的最后一根 K 不保证是同一根 —— 那正是本项目
        #:     反复吃亏的「同一事实两个来源」。）
        #:
        #:   `_round` 的五个键就是「一个计划从产出到落库」的全部出口。
        #:   每个 `continue` 都必须在其中留下计数：静默过滤是这个项目
        #:   最贵的一类 bug（少了一千条没人知道，比报错难查得多）。
        #: ★ 1+2（2026-12-08）新增 `lag_*` 五个桶。
        #:
        #:   以前只有一个总数 `clock_mismatch`，于是「1156 条被丢」看不出
        #:   差多少 —— 差 1 根（调度慢了）和差 3000 根（三个月前的计划）
        #:   在日志里同形。生产就是这样漏了整整 18 天：
        #:   `检视 1156（历史计划 1156｜候选 0）`，看起来像「行情清淡」。
        _round = {"checked": 0, "clock_mismatch": 0, "cand": 0,
                  "invalid": 0, "dup": 0, "added": 0,
                  "lag_noclock": 0, "lag_future": 0,
                  "lag_2_5": 0, "lag_gt5": 0, "lag_late_ok": 0,
                  # ★ 2026-12-17 S4：出生预检四个出口（同样不许静默过滤）
                  "stale_side": 0, "same_dir": 0,
                  "sizing_fail": 0, "margin_short": 0}
        #: 按**变体名**（区分基准版/镜像版）分组 —— 不能按 `pl.kind` 分：
        #: `kind` 不带方向，上涨/下跌两条通道同名，按它分组会把镜像方向
        #: 整批并进基准方向（ZERO-5 踩过：n=448 只覆盖做多方向）。
        _by_label: Dict[str, Dict[str, int]] = {}
        added = 0
        for pl in (plans or ()):
            _round["checked"] += 1
            # ★ 收「决策时刻 = 当前这根，或刚过去的那一根」的计划。
            #
            #   ## 为什么原来要求**精确相等**（已修，1+2）
            #
            #   计划源每轮扫全历史，返回上千条计划；引擎只认
            #   `claim_ts == cur5(或 cur15)` 的那一条。于是「这条计划能否落库」
            #   = 「信号恰好出现在最近这一根上」。密集形态（三引线、反包K）
            #   总能撞上；稀疏形态撞不上的概率极高 ——
            #   倒V 全历史只有 35 条计划、EMA 只有 14 条，摊到 4 个月里，
            #   生产 18 天一条 thesis 都没有。日志是
            #   `检视 1156（历史计划 1156｜候选 0）`：不是没信号，是**没撞上**。
            #
            #   ## 为什么宽限只给**一个周期**
            #
            #   `claim_ts` 的语义是「这根 K 收盘时该信号可被观测」。
            #   晚一个周期 = 调度/数据迟到，收下是对的；
            #   晚三个周期 = 计划已过期，收下就是把过期信号当新信号挂单。
            #   所以宽限 = 该形态自己 claim 时钟的步长，不放大。
            _claim_ts = int(getattr(pl, "effective_claim_ts", 0) or 0)
            _claim_on_5m = bool(getattr(pl, "claim_on_entry", False))
            _want = cur5 if _claim_on_5m else cur15
            _step = 300_000 if _claim_on_5m else 900_000
            _lag = (_want - _claim_ts) if _want else None
            if _lag is None or _lag < 0 or _lag > _step:
                # ★ 原来是纯 `continue`，连一个计数器都没有 —— 谁也不知道
                #   它吞了多少。这是「静默过滤」，必须留痕。
                _round["clock_mismatch"] += 1
                if _lag is None:
                    _round["lag_noclock"] += 1
                elif _lag < 0:
                    _round["lag_future"] += 1
                elif _lag <= 5 * _step:
                    _round["lag_2_5"] += 1
                else:
                    _round["lag_gt5"] += 1
                continue
            if _lag:
                # 迟到一个周期内但还是收下了 —— 必须可见，否则
                # 「宽限窗到底救回多少条」永远是个谜。
                _round["lag_late_ok"] += 1
            _label = _P.variant_label(pl)
            _round["cand"] += 1
            _lab = _by_label.setdefault(
                _label, {"cand": 0, "invalid": 0, "dup": 0, "added": 0,
                         "stale_side": 0, "same_dir": 0,
                         "sizing_fail": 0, "margin_short": 0})
            _lab["cand"] += 1
            try:
                pl.validate()
            except Exception as e:
                _round["invalid"] += 1
                _lab["invalid"] += 1
                logger.warning("[挂单] 计划自洽性不过，丢弃 %s：%s", _label, e)
                continue
            # ★★ 2026-12-17 S4（用户裁决：「计划出生即预检侧向 + 同向多单限制
            #   + 保证金预检」）：落库前就用执行端同一份判据预检。
            #   以前出生不做任何预检：3 天 10 条计划里 4 条侧向跑偏、1 条
            #   保证金不足空转 3 小时 —— 执行链记录的是「闸门拒绝」，而不是
            #   「这个信号本身已经不可执行」。预检不过**不落库**，但每一条都
            #   必须留计数 + risk 事件 + 日志（静默过滤是最贵的一类 bug）。
            try:
                _pcode, _pwhy = DecisionEngine._birth_precheck(self, pl, b15, b5)
            except Exception as e:          # noqa: BLE001
                logger.warning("[挂单] 计划出生预检异常（放行 %s）：%s", _label, e)
                _pcode, _pwhy = "", ""
            if _pcode:
                if _pcode in _round:
                    _round[_pcode] += 1
                if _pcode in _lab:
                    _lab[_pcode] += 1
                logger.warning("[挂单] 出生即不可执行（%s），不落库 %s：%s",
                               _ROUND_CN.get(_pcode, _pcode), _label, _pwhy)
                try:
                    _db = getattr(self, "db", None)
                    if _db is not None:
                        _db.log_risk("pending_birth_" + _pcode,
                                     "%s: %s" % (_label, str(_pwhy)[:240]))
                except Exception:           # noqa: BLE001
                    pass
                continue
            tid = self._pending_plan_key(pl)
            # ★★ P1（2026-11-25 交易域审查）：**必须**走 `to_thesis()`。
            #
            #   这里原来是手工拼 `_T.Thesis(...)`，只传了形态/方向/价格/止损/
            #   止盈/order_type/family，漏掉了 `horizon_bars`、`stale_distance`、
            #   `surprise_pts` 三个参数 —— 于是它们取了 `Thesis` 的默认值 0。
            #
            #   后果是三条规则**在生产上静默关闭**（实测库里 22/22 行全为 0）：
            #     · horizon_bars=0  → 挂单超时永不过期
            #     · stale_distance=0 → 挂单期跑偏永不撤销（僵尸计划越积越多）
            #     · surprise_pts=0  → `_surprise_hit` 遇 pts<=0 直接返回 None，
            #                          「单根 5m 顺向 ≥500 点立即止盈」彻底失效
            #
            #   而 `PendingParams` 里这三个值本来是 12 / 止损距离×1.0 / 500。
            #   唯一会把它们带下去的函数就是 `to_thesis()`，测试也都在测它 ——
            #   但生产走的是另一条手工路径，所以测试全绿、线上全 0。
            #   这是本项目第十次栽在「同一事实两个来源」上，所以这次不是
            #   "补三个参数"，而是**把生产路径换成那个唯一实现**。
            th = _P.to_thesis(pl, thesis_id=tid, params=params)
            try:
                if self.pending.add_if_new(_PTS.row_of(
                        th, state=_T.EXPECTED, next_index=0,
                        bar_ts=int(pl.bar_ts))):
                    added += 1
                    _round["added"] += 1
                    _lab["added"] += 1
                else:
                    # `add_if_new` 返回 False = 同一个 thesis_id 已经在了。
                    # 这不是错误，但也**不是「没有计划」** —— 必须能分开看。
                    _round["dup"] += 1
                    _lab["dup"] += 1
            except Exception as e:
                logger.error("[挂单] 新计划落库失败 %s：%s",
                             tid, e, exc_info=True)
        #: ★ 两套口径并进同一张统计表：本轮用 `本轮:` 前缀，探测器原键保持不动。
        #:   前缀不是装饰 —— 任何读统计的人（日志、`/api/trade/scan_stats`、
        #:   策略塔）都必须能一眼分出「本轮」和「62 天累计」，否则又会
        #:   读成「721 个信号被卡住」。
        try:
            if isinstance(stats, dict):
                # 代码里用英文键（读得懂），落库/接口用中文键（与
                # `stats` 其它键同一种语言：`未启用` / `空` / `无时钟`）。
                # 对不上的后果是界面显示 `checked` 这种半截英文。
                for _k, _v in _round.items():
                    # ★ 查不到中文名就退回英文键，**不许抛**。
                    #   原来直接 `_ROUND_CN[_k]` 索引，新增一个计数桶而忘了
                    #   登记，就会在 `except` 里把**整张统计表**丢掉 ——
                    #   观测代码自己变成静默失败源，正是它要防的那类 bug。
                    stats["本轮:" + _ROUND_CN.get(_k, _k)] = _v
                for _lbl, _c in _by_label.items():
                    stats["本轮:%s:候选" % _lbl] = _c["cand"]
                    stats["本轮:%s:落库" % _lbl] = _c["added"]
                    if _c["invalid"]:
                        stats["本轮:%s:自洽不过" % _lbl] = _c["invalid"]
                    if _c["dup"]:
                        stats["本轮:%s:重复" % _lbl] = _c["dup"]
                    for _bk, _bcn in (("stale_side", "价格带外"),
                                      ("same_dir", "同向受限"),
                                      ("sizing_fail", "定仓不可行"),
                                      ("margin_short", "保证金不足")):
                        if _c.get(_bk):
                            stats["本轮:%s:%s" % (_lbl, _bcn)] = _c[_bk]
        except Exception as e:  # noqa: BLE001  观测绝不许影响交易
            logger.warning("[挂单] 本轮统计汇总失败（不影响交易）：%s", e)
        # ★ 必须写清「检视 N 里有多少是历史计划、多少是本轮候选」。
        #   只说「1457 条被时钟丢了」会让人以为信号被扔掉，而历史计划
        #   本来就不该在本根落库 —— 那是全历史扫描的正常产物。
        #: ★ 1+2：时钟偏移必须分桶可见，否则「丢了 1156 条」看不出差多少。
        _lagtext = ("时钟偏移：无时钟 %d｜未来 %d｜2~5根 %d｜>5根 %d"
                    "｜迟到但收下 %d"
                    % (_round["lag_noclock"], _round["lag_future"],
                       _round["lag_2_5"], _round["lag_gt5"],
                       _round["lag_late_ok"]))
        _btext = ""
        if any(_round.get(_k, 0) for _k in ("stale_side", "same_dir",
                                            "sizing_fail", "margin_short")):
            _btext = ("｜出生不可执行 侧向 %d｜同向 %d｜定仓 %d｜保证金 %d"
                      % (_round["stale_side"], _round["same_dir"],
                         _round["sizing_fail"], _round["margin_short"]))
        _rtext = ("检视 %d（历史计划 %d｜候选 %d）｜"
                  "自洽不过 %d｜重复 %d｜落库 %d%s｜%s"
                  % (_round["checked"], _round["clock_mismatch"],
                     _round["cand"], _round["invalid"], _round["dup"],
                     _round["added"], _btext, _lagtext))
        if added:
            logger.warning("[挂单] 采集到 %d 条新计划（bar_ts=%s）。本轮：%s",
                           added, cur15, _rtext)
        # ★★ 2026-11-28 修复：`stats` 在此之前**只在赋值那一行出现过一次**，
        #   之后全文再没被引用 —— 每道闸的拒绝原因（no_engulf / amp_too_small /
        #   regime_not_down / outside_window / ref_too_far …）100% 丢弃。
        #
        #   配合下面这条「零计划也要有日志」：否则「今天没信号」和
        #   「探测器全崩了」在日志面与库面上完全同形 ——
        #   这正是项目纪律「禁止静默过滤」点名要防的事。
        #
        #   只打**前 8 个原因**并按 1 小时节流，避免 5 分钟刷一次屏；
        #   零计划那条不节流（它就是最需要被看见的情况）。
        try:
            if not added:
                _why = ""
                if stats:
                    # ★ 排名只排**探测器**的拒绝原因：`本轮:` 键是本轮
                    #   的流水（0~2），混进来会在「本轮确实没拒绝」时
                    #   冒充拒绝原因，把真正的闸挤下去。
                    _top = sorted(((k, v) for k, v in stats.items()
                                   if not k.startswith("本轮:")),
                                  key=lambda kv: -kv[1])[:8]
                    _why = "；".join("%s=%d" % (k, v) for k, v in _top)
                    # ★★ 2026-12-03：「区间反包延续」的拒绝计数**永远进不了 TOP 8**。
                    #
                    #   它的 `plans()` 每轮只判当前那一刻的 tag，所以每个
                    #   `反包tag:*` 统计键的值恒为 1。而 TOP 8 是按计数排的，
                    #   最小的一项是 18112 —— 1 永远排不进去。
                    #
                    #   后果：这条策略在生产上「已启用」却 0 产出，
                    #   而日志里**看不到它的任何拒绝原因**，界面只能显示
                    #   「空转」。「没启用 / 没信号 / 卡在某道闸」三者
                    #   在观测面上完全同形 —— 这次就是这样漏掉两天的。
                    #
                    #   修法：把 `tag:` 这一族的统计**无条件附在末尾**，
                    #   不参与 TOP 排名。它们最多几条，不会刷屏。
                    _tagged = [(k, v) for k in stats for v in (stats[k],)
                               if "tag:" in k]
                    _tagged.sort(key=lambda kv: -kv[1])
                    if _tagged:
                        _why += "｜反包源：" + "；".join(
                            "%s=%d" % (k, v) for k, v in _tagged[:6])
                # ★ 1+2（2026-12-08）：口径标签必须跟着扫描范围走。
                #   扫描范围已被 `DETECT_LOOKBACK_15M` 收窄到最近 600 根 15m，
                #   再写「全历史」就是观测面说谎 —— 而这条日志正是用来判
                #   「到底有没有信号」的，口径标错比不写更坏。
                logger.warning(
                    "[挂单] 本轮 0 条新计划（bar_ts=%s）。本轮：%s｜"
                    "探测器累计 TOP（近 %d 根 15m，不是本轮）：%s",
                    cur15, _rtext, _detect_bars(),
                    _why or "（计划源未给出任何统计）")
                # ★ 口径同样要跟着扫描范围走 —— 落库文本也是观测面，
                #   写「全历史」而实际只扫了 600 根，等于给库塞假信息。
                self.db.log_risk("pending_no_plan",
                                 "bar_ts=%s %s｜近%d根TOP %s"
                                 % (cur15, _rtext, _detect_bars(),
                                    _why[:360]))
            elif stats:
                # ★ 2026-12-01 修：这里原来写 `now_ms`，而 `_pending_harvest`
                #   的签名是 `(b15, b5=None)` —— **这个作用域里根本没有 now_ms**。
                #   外层那个 `except` 把它吞成一行「记录拒绝原因失败」，
                #   于是**只要本轮有新计划产出，每道闸的拒绝原因统计就全丢**。
                #
                #   讽刺的是它上面那段注释（2026-11-28）声明要防的正是
                #   「禁止静默过滤」—— 而这条路径自己静默失败了。
                #   无新计划那条分支是好的（它不用 now_ms），所以只有
                #   「有信号的那些轮次」看不到统计，而这个错位更容易漏。
                _now_s = int(time.time() * 1000 // 1000)
                if _now_s - int(getattr(self, "_plan_stats_ts", 0) or 0) >= 3600:
                    self._plan_stats_ts = _now_s
                    # ★ 排名只排**探测器**的拒绝原因：`本轮:` 键是本轮
                    #   的流水（0~2），混进来会在「本轮确实没拒绝」时
                    #   冒充拒绝原因，把真正的闸挤下去。
                    _top = sorted(((k, v) for k, v in stats.items()
                                   if not k.startswith("本轮:")),
                                  key=lambda kv: -kv[1])[:8]
                    logger.info("[挂单] 本轮：%s｜探测器累计 TOP（全历史）：%s",
                                _rtext,
                                "；".join("%s=%d" % (k, v) for k, v in _top))
        except Exception as e:
            logger.warning("[挂单] 记录拒绝原因失败：%s", e)

        # ★★ 2026-12-03：拒绝统计**落库**，供策略塔展示。
        #
        #   在这之前，`stats` 只活在日志字符串里 —— 而日志只打 TOP 8，
        #   计数恒为 1 的通道（区间反包延续）永远进不去，
        #   于是「没形态 / 被窗口拦 / 没启用」在界面上完全同形。
        #   策略塔只能显示「空转」这一个笼统标签，漏掉了两天的真 bug。
        #
        #   ★ 放在 `try` 外面、单独兜住异常：这一条是**观测**，
        #     绝不允许它影响交易主循环（本项目栽过太多次这种）。
        try:
            if stats and cur15:
                # ★★ 2026-12-04（CAL-1）：这里原来写 `len(added or ())`。
                #   `added` 是 **int**，所以 `added or ()` 在 added>0 时
                #   返回 int，`len(int)` 直接 TypeError → 被下面那个
                #   `except` 吞成一行「写扫描统计失败」。
                #
                #   后果正是最坏的那种：**只有「本轮真的落了库」的轮次
                #   写不进统计表**，于是 scan_stats 里全是 n_plans=0，
                #   看起来永远风平浪静。观测面在有数据的时候静默失效，
                #   比没有观测面危险得多（本项目点名要防的第一类）。
                self.db.log_scan_stats(int(cur15), added, stats)
        except Exception as e:  # noqa: BLE001
            logger.warning("[挂单] 写扫描统计失败（不影响交易）：%s", e)

    async def _step_selfcheck(self, b15, b5=None) -> None:
        """消费一次链路自检请求（请求文件读走即删，所以只会触发一次）。

        语义与边界全部在 `trading/selfcheck.py` 的模块 docstring 里；
        这里只做「有没有请求」这一件事，**不判断该不该下单** ——
        判定在 `selfcheck.refusal()`，仓位在 `_pending_size()`，
        安全闸在 `_pending_place()`，一处都不在这里重复。
        """
        from . import selfcheck as _SC

        if os.path.exists(_SC.request_path(self.cfg)):
            res = await _SC.fire_once(self, b15, self.cfg, b5=b5)
        elif os.path.exists(_SC.cancel_path(self.cfg)):
            res = await _SC.cancel_once(self, self.cfg)
        else:
            return
        if res.get("fired"):
            self._log_pending_note("[自检] %s" % (res.get("detail")
                                                  or ",".join(res.get("cancelled") or ())))
        elif res.get("reason"):
            logger.info("[自检] 未执行：%s", res.get("reason"))

    def _log_pending_note(self, text: str) -> None:
        """自检留痕。风控表由 selfcheck 自己写，这里只保证日志里看得见。"""
        logger.warning("%s", text)

    # ------------------------------------------------ 不变量自检（11-30）

    def _invariant_snapshot(self, price: float):
        """把引擎状态压成一份只读快照交给 `invariants.check()`。

        ★ 为什么中间要这一层：`invariants` 是纯函数模块，不认识引擎的
          内部字段名。如果它直接读 `self.adopted_pos`，那么哪天字段改名，
          自检会**静默失效** —— 那正是我们正在防的那类 bug（检查器自己
          悄悄停止工作，而没人知道）。
          所以这里是唯一的适配点，改名会在这里报 AttributeError，
          由外层的 try 兜住并写成一条可见的 `invariant_check_error`。
        """
        from . import invariants as _INV

        adopted = None
        try:
            slot = self._adopted_slot()[0]
            if slot:
                adopted = dict(slot)
        except Exception:                                # noqa: BLE001
            adopted = None

        own_stops = []
        try:
            for o in (self.db.working_orders(active_only=True, limit=50) or ()):
                if str(o.get("purpose") or "") != "stop":
                    continue
                own_stops.append((str(o.get("client_order_id") or ""),
                                  float(o.get("stop_price") or 0.0)))
        except Exception:                                # noqa: BLE001
            own_stops = []

        # ★★ T168：I3 的连续轮次状态由**引擎持有**（进程内）。
        #   放在快照里而不是模块全局：模块全局会在测试之间串味，
        #   而且"上一轮"这个概念本来就属于引擎实例。
        streak = getattr(self, "_i3_streak", None)
        if not isinstance(streak, dict):
            streak = {}
            self._i3_streak = streak

        return _INV.Snapshot(
            adopted=adopted,
            pos=dict(self.pos) if self.pos else None,
            price=float(price or 0.0),
            guard_cfg=self._guard_config_for_observe(),
            own_stop_orders=tuple(own_stops),
            equity=float(getattr(self, "_last_equity", 0.0) or 0.0),
            i3_streak=streak,
        )

    def _check_invariants(self, price: float, now_ms: int) -> None:
        """五条不变量自检。**只报不修** —— 它一旦开始修复，自己就成了新的真相源。

        设计上刻意把它做成"最坏也不会影响交易"：
          · 节流 5 分钟，纯内存比较；
          · 整体 try 包住，自检自身出错只写一条风控事件；
          · 只有在「致命且内容变了」时才推飞书（否则会变成新的噪声源）。
        """
        if now_ms - getattr(self, "_inv_ts", 0) < INVARIANT_EVERY_MS:
            return
        self._inv_ts = now_ms
        from . import invariants as _INV

        try:
            snap = self._invariant_snapshot(price)
            violations = _INV.check(snap)
        except Exception as e:                           # noqa: BLE001
            logger.error("[不变量] 自检本身异常（不影响交易）：%s", e,
                         exc_info=True)
            try:
                self.db.log_risk("invariant_check_error", str(e)[:200])
            except Exception:                            # noqa: BLE001
                pass
            return

        if not violations:
            if getattr(self, "_inv_sig", ""):
                logger.info("[不变量] 已恢复正常：%s", _INV.summary(violations))
                self._inv_sig = ""
                self._inv_ok_logged = 0
                return
            # ★ 首轮必须留一行「我活着且五项都过」。
            #
            #   没有这一行的话，「自检在跑且一切正常」与「自检根本没被调用」
            #   在日志里**完全一样** —— 而这正是本模块要消灭的那类静默。
            #   本项目已经吃过一次同样的亏：`_pending_kbar_view()` 的注释写着
            #   「闸没数据」和「闸没触发」事后看起来完全一样，所以它必须留痕。
            #   自检自己更不能例外。
            if not getattr(self, "_inv_ok_logged", 0):
                self._inv_ok_logged = 1
                logger.info("[不变量] 首轮自检通过：%s（此后仅在状态变化时输出）",
                            _INV.summary(violations))
            return

        sig = "|".join(sorted("%s:%s" % (v.code, v.detail[:80])
                              for v in violations))
        for v in violations:
            if v.severity == _INV.FATAL:
                logger.error("%s", v.line())
            else:
                logger.warning("%s", v.line())
        # 内容没变就不重复记账/推飞书：5 分钟一条同样的话会淹掉真信号
        if sig == getattr(self, "_inv_sig", ""):
            return
        self._inv_sig = sig

        try:
            self.db.log_risk("invariant_violated", _INV.summary(violations)
                             + "｜" + "；".join(v.detail[:120]
                                               for v in violations)[:400])
        except Exception:                                # noqa: BLE001
            pass

        fatal = [v for v in violations if v.severity == _INV.FATAL]
        if not fatal:
            return
        try:
            notify = getattr(self, "_inv_notify", _UNSET_INV)
            if notify is _UNSET_INV:
                from ..guard import feishu_notifier
                notify = feishu_notifier(os.environ.get("AI_FEISHU_WEBHOOK", ""))
                self._inv_notify = notify
            if notify:
                notify("【不变量告警】%d 条致命" % len(fatal),
                       "\n".join(v.line() for v in fatal))
        except Exception as e:                           # noqa: BLE001
            logger.warning("[不变量] 飞书推送失败：%s", e)

    @staticmethod
    def _pending_plan_key(plan) -> str:
        """计划的稳定身份。与 `PlanSource.plan_key()` 同一份口径"""
        from .plan_source import PlanSource
        return PlanSource.plan_key(plan)

    def _pending_kbar_view(self):
        """取 S5 等着的 K 线演化视图；没接线就告警。

        返回 None 不是“错误”，是“这三道闸本轮不工作”。
        但它必须在日志和风控表里留下一条 —— 否则“闸没数据”和“闸没触发”
        在事后看起来完全一样。
        """
        kv = self.pending_kbar
        if kv is None:
            if not self._pending_kbar_warned:
                self._pending_kbar_warned = True
                detail = (
                    "S5 出场闸没接 K 线演化视图（pending_kbar=None）：保本棘轮、恐慌盘顺向、缩量停滞"
                    "本轮全部不工作。实盘必须注入 load_kbar_view()。")
                logger.error("[挂单] %s", detail)
                try:
                    self.db.log_risk("pending_kbar_not_wired", detail[:300])
                except Exception:
                    pass
        return kv

    def _pending_warn_once(self, detail: str) -> None:
        """pending 没接线/idle 的告警只报一次。

        每根 3s K 线报一次的后果不是"更安全"，而是把真正的告警淹掉。
        """
        if self._pending_warned:
            return
        self._pending_warned = True
        logger.error("[挂单] %s", detail)
        try:
            self.db.log_risk("pending_not_wired", detail[:300])
        except Exception:
            pass

    async def _step_adopted_exit(self, bars_by_iv, b15, price, now_ms,
                                 log_quiet=False) -> None:
        """接管仓（人工仓）的**出场管理**：只管出场，不挂新单。

        ★ 为什么要这个函数（2026-11-24 事故 + 用户要求「系统帮我管理手工单
          的出场我是满意的，只是要正确」）：

          事故前，`strategy=pending` 的下接管仓**没有任何正当管理路径**：
          分派在 `_step` 里 `if self._is_pending(): _step_pending(); return`，
          所以 `_step_trend` 那段熔断判断（`price <= p["stop"]`，还带交易所价
          复核）**永远不会跑**；而挂单链又只推进 thesis。
          接管时写进 `self.pos["stop"]` 的那个 25% 熔断止损（`entry*0.75`）
          于是只存在于数据库里，没有一行代码去执行它。

        ★★ BUS-D（2026-11-24）：判据从「三条自写规则」改为**守卫的 P0+P1**。

        用户的裁决（原话）：
          「这样的话，你人工仓还一定要基于结构失效的判断吗？」

        **不需要，而那两条判据现在都删了**：

          · 原来的「结构失效」用 `thesis.invalidation_verdict(family=FAMILY_TREND)`。
            `FAMILY_TREND` 是**我编造的前提** —— 人工仓没有入场时的结构，
            凭什么用一个趋势家族的结构去判它失效。
          · 原来的「观察线穿透后收回」同属 P2 结构类，一并删除。
            （它需要"入场时盯的是哪条线"，人工仓同样没有。）

        留下的是两条**与策略无关的数学事实**：

          P0 保命 —— 离爆仓还有几个止损宽度。用**交易所返回的真实爆仓价**
                   （BUS-D 补的 `liquidationPrice`），不再用配置推算。
          P1 止损 —— 止损价 = 爆仓距离 / 安全倍数（上一轮已修好）。
                   价格越过它才走；「越过」这件事仍用交易所权威价复核一次，
                   防本地行情陈旧导致假触发（这条防御是有效的，保留）。

        用户说的「每一根 K 线都有话说」在这里也成立，但**只用一处**：
        `KlineRead` 每根都算，只喂给 P1 的一次性恐慌插针延迟
        （`panic_flush`），永远不作为「所以该出场了」的理由。

        ★ 不设止盈：人工仓没有 R 依据，硬编 4R 等于凭空造规则；而且用户
          明确说「我是准备拿久一点」，固定目标位会把它自动卖掉。

        ★ 2026-11-24 全链路审查改动（F1/F3/F4/F5/F6/F10）：
          · 参数表收缩为 `(bars_by_iv, b15, price, now_ms, log_quiet)`。
            原来的 `b5` / `book` / `ts` 在删掉 P2 之后**已无人使用**，
            两处调用方却仍在每 tick 计算 `pending_lines()` —— 白算。
          · 部分平仓不再由 `_adopted_close` 一律清槽（见该函数）。
          · 出场/减仓都会写一条 `action="close"/"reduce"` 的决策行，
            并因此触发看板推送 —— 用户最初的困惑就是"为什么在这个价位出场"，
            而这条路径以前**一条决策都没留**。
          · 维护 `best/worst` 供 MFE/MAE 记账（以前恒写 0）。
          · `stop <= 0` 不再当成"止损在 0 元"（见下面 F4 处）。
        """
        # ★ 只处理**人工仓**那一份（2026-11-24 拆仓）。
        #   用 `_adopted_slot()` 而不是直接读 self.pos：旧状态可能把接管仓
        #   放在 self.pos 里，这个辅助函数两种都能找到，并且告诉我们
        #   清槽时该清哪一个。
        pos, _slot = self._adopted_slot()
        if not pos:
            return
        qty = abs(float(pos.get("qty") or 0.0))
        if qty <= 0:
            return
        side = str(pos.get("side") or "long").lower()
        up = side == "long"
        entry = float(pos.get("entry") or 0.0)
        stop = float(pos.get("stop") or 0.0)
        anchor = self._adopted_anchor_ts(pos)

        # ---- 11-30 事故修复 ②-a：本仓是否已经减过仓 ----
        #   ★ 记在引擎上、按「入场价 + 接管锚点」做键，**不记在 `pos` 里**：
        #     `_reconcile_positions` 每 5 分钟会重建 `adopted_pos` 这个 dict，
        #     存在 dict 里的标记活不过一次对账，而减仓循环是 3 秒一轮 ——
        #     这样写等于「红灯每 5 分钟自动复位一次」，事故会重演。
        #   进程重启会丢这个集合，但重启后的对账本来就是从交易所重建真相，
        #   且那时 qty 已经是减过的值，不会重复按原比例砍。
        _reduce_key = (round(entry, 2), int(anchor or 0))
        if getattr(self, "_adopted_reduced", None) is None:
            self._adopted_reduced = set()
        if getattr(self, "_adopted_reduce_logged", None) is None:
            self._adopted_reduce_logged = set()
        _reduce_done = _reduce_key in self._adopted_reduced

        # ---- F5：维护持仓期间的最高/最低价（MFE/MAE 的唯一来源）----
        #   `_manage` 里对系统仓做过同一件事（`p["best"]/["worst"]`），
        #   但人工仓从不经过 `_manage`，所以这两列在 trades 表里恒为 0。
        #   而"这笔出场是不是太早"恰恰只能靠 MFE 判断 —— 正是用户最初的问题。
        #   统计字段一律防御式：拿不到就用现价，绝不让它把出场判断搞崩。
        try:
            _b3 = self.feed.agg.current(3000)
            _hi = float(getattr(_b3, "high", price))
            _lo = float(getattr(_b3, "low", price))
        except Exception:
            _hi = _lo = float(price)
        _dir = 1 if up else -1
        try:
            if _dir > 0:
                pos["best"] = max(float(pos.get("best") or entry), _hi)
                pos["worst"] = min(float(pos.get("worst") or entry), _lo)
            else:
                pos["best"] = min(float(pos.get("best") or entry), _lo)
                pos["worst"] = max(float(pos.get("worst") or entry), _hi)
        except Exception:
            pass

        # ---- `stop <= 0`：**不补、不派生**（2026-11-30 用户裁决 C）----
        #   用户原话：「我希望系统对我的手工单，止损不要动我的，我自己管理，
        #             止盈你来接管」。
        #
        #   这里以前是"补一个止损"（F4，为唐奇安策略合法不设硬止损写的）：
        #   `_stop_distance_pct()` 推一个 1.6182% 写回 `pos["stop"]`。
        #   它会在接管后**第一根已收盘 15m** 就把派生止损写回去，然后
        #   `_sync_adopted_stop_order` 见 stop>0 又重新在交易所挂单 ——
        #   于是裁决 C 在一轮 15m 之内被静默推翻，`position_guard` 的
        #   `_no_stop` 分流也随之失效。这正是必须删掉它的原因。
        #
        #   ★ 现在：没有止损价就一直保持 0。守卫侧由 `decide()` 的 `_no_stop`
        #     分流处理（P0/P1/棘轮不参与，止盈侧照常），不靠伪造一个价位兜。
        #   ★ 但不能静默：每轮只在状态变化时喊一次（见 `_no_stop_warned`）。
        if stop <= 0 and entry > 0:
            if not pos.get("_no_stop_warned"):
                pos["_no_stop_warned"] = True
                logger.warning(
                    "[接管] 人工仓没有止损价 → 按裁决 C 不派生（止损由用户管理，"
                    "系统只接管止盈）。本仓无系统侧保护位")
                try:
                    self.db.log_risk(
                        "adopted_no_stop",
                        "接管仓无止损价，按裁决不派生；止损由用户管理")
                except Exception:
                    pass

        from . import kline_intent as _ki
        from .exit_executor import HOLD as _EX_HOLD
        from .exit_executor import describe as _ex_describe
        from .exit_executor import plan_exit as _plan_exit
        from .position_guard import HOLD as _PG_HOLD
        from .position_guard import REDUCE as _PG_REDUCE
        from .position_guard import surge_tp as _pg_surge_tp
        # ★ P2-b：尖峰/轨迹止盈门槛的唯一解析器（配置优先、常量兜底）。
        #   绝不给调用点留「传 None 就退回 238 点百分比口径」的口子。
        from .policy import surge_amplitude_pts as _surge_pts_of
        from .position_guard import decide as _pg_decide
        # 2026-12-07: trail_tp 的 import 已删 —— 人工仓不再用 MFE 回撤止盈
        # （用户裁决），而这条路径是它唯一的生产调用点。函数本身留在
        # position_guard 里（纯函数、有独立单测），只是没有调用点。

        # ---- 只取「接管之后」的已收盘 15m K 线 ----
        #   「正确」的可实现定义：早于接管时刻的 K 线一律不参与判断。
        #   事故那次用的就是 11-20 的 K 线去判 11-24 的仓。
        bars = self._adopted_bars(b15, anchor)
        if not bars:
            self._log_decision(
                bars_by_iv, price, 0.0, now_ms, None, "watch",
                "接管仓：还没有接管之后的已收盘 15m，本轮不判出场")
            return

        # ---- 组装守卫的持仓视图 ----
        gp = await self._guard_position_for_adopted(pos, price)
        if gp is None:
            # 连爆仓价都拿不到：只能用熔断止损兜底，绝不用猜的缓冲去判 P0。
            if stop > 0 and ((price <= stop) if up else (price >= stop)):
                truth = await self._confirm_stop_price(price)
                if truth and ((up and truth > stop) or ((not up) and truth < stop)):
                    logger.warning("[接管] 本地价触发止损但交易所价未触发，忽略")
                    self.db.log_risk("stale_price",
                                     "接管仓：本地 %.1f / 交易所 %.1f，已忽略"
                                     % (price, truth))
                else:
                    await self._adopted_close(
                        qty, side, entry, "熔断止损（stop=%.2f 无爆仓价）" % stop)
                    return
            self._log_decision(
                bars_by_iv, price, 0.0, now_ms, None, "watch",
                "接管仓在管：拿不到爆仓价，本轮只做止损兜底（stop=%.2f）" % stop)
            return

        # ---- K 线读数：只用于 P1 的一次性恐慌插针延迟 ----
        #   ★ 用 `_bar_ts` / `_bar_ohlcv` 取值，不要写死 `b.open` 或 `b.o`：
        #     真实 `feed.Bar` 是 open/high/low/close，
        #     `pending_plan._Bar` 是 o/h/l/c，写死任一种都会在另一种上炸。
        seq = [((self._bar_ts(b),) + self._bar_ohlcv(b)) for b in bars[-60:]]
        try:
            kline = _ki.read_kline(seq) if seq else None
        except Exception as e:
            logger.error("[接管] K 线读数失败（不影响止损）：%s", e)
            kline = None

        cfg = self._guard_config_for_observe()
        # ---- 5m 单根顺向振幅止盈（2026-11-30 用户口径）----
        #   「一到 600 点就平仓，别等收盘」——所以放在守卫判定**之前**：
        #   它比 P0/P2/P3 都更需要抢时间，晚一个 tick 就是几十点。
        #   人工仓与系统仓共用 `position_guard.surge_tp` 一份实现。
        # ★★ 2026-12-09 用户裁决：人工仓用 1100 点尺子（系统仓仍 600）。
        #   manual=True 只在**这一处**传 —— 那里是 `_adopted_close`（接管仓）。
        #
        # ★★ 2026-12-15 缺陷修复：这里**必须**按 kind 问豁免。
        #
        #   这一段以前写的是「这条路持仓来自人工下单，没有 plan kind，
        #   因此按构造不可能出现 MPIN 仓位，所以不加密钥判断」——**这个前提是错的**，
        #   而且是本仓库自己记录推翻过的：
        #     · engine.py:4557-4559「接管之后 open_reason 一律是 ADOPT_REASON，
        #       光看它分不出人工手动开的和系统开的、只是被重新接管了一次 ——
        #       实测 18 笔 donchian 系统仓就是这么被误标成人工的」；
        #     · engine.py:4262「交易所有仓、本地账不一致 …… 11-20 自检单成交
        #       没落账，就是这么被接管的」。
        #   也就是说：策略仓只要经历一次记账失败/认领失败/来源判不出，
        #   就会以「接管仓」的身份走进这里，然后被 1100 点这把**人工尺子**平掉。
        #   这正是「公共止盈砍掉右尾」那一类失效，只是换了个入口
        #   （policy.py:249 那段裁决针对的正是它，原来只堵了系统仓这条路）。
        #
        #   所以现在：接管仓的 kind 由对账时**归因**得到（见 `_reconcile_positions`
        #   里「把形态归属带进接管仓」那一段）。
        #   归出了策略 kind → 走豁免（不平）；归不出来（真·人工单）→ kind 为空串，
        #   `policy.is_public_tp_exempt("")` 返回 False → 照旧按 1100 点平仓。
        #   人工单的行为**一点没变**，变的只是「其实是策略仓、被误接管」那一类。
        from .policy import is_public_tp_exempt as _tp_exempt
        #   ★ 取 kind 走 `_slot_kind()`：`_adopted_slot()` 可能给回 dict，
        #     也可能给回对象（`_adopted_slot()` 注释里写的是 Optional[dict]，
        #     但测试替身 / 跨版本恢复的旧状态里的槽是对象），两种形状都要能读。
        _amp = None if _tp_exempt(_slot_kind(pos)) else _pg_surge_tp(
            getattr(self, "feed", None), side, entry,
            getattr(self, "tcfg", None), manual=True)
        if _amp is not None:
            logger.warning("[接管] 5m 单根顺向振幅 %.0f 点 → 立即止盈（不等收盘）",
                           _amp)
            await self._adopted_close(
                qty, side, entry,
                "5m 单根顺向振幅 %.0f 点（≥ 阈值，不等收盘）" % _amp)
            self._log_decision(
                bars_by_iv, price,
                float(getattr(self, "_last_equity", 0.0) or 0.0),
                now_ms, "adopted_surge_amplitude", "close",
                "接管仓 5m 单根顺向振幅止盈：顺向 %.0f 点｜qty %.6f 入场 %.2f"
                % (_amp, qty, entry),
                gates=[{"gate": "5m 单根顺向振幅", "ok": True,
                        "detail": "顺向 %.0f 点（盘中触发，不等收盘）" % _amp}],
                features={"amplitude": _amp, "price": float(price),
                          "entry": entry, "qty": qty})
            return

        # ★ 11-30：把「减仓预算」交给守卫，而不是在判完之后把 REDUCE 改写成 HOLD。
        #   改写成 HOLD 会让 P1/P2/P3/棘轮/P4 永远不可达（P0 在它们前面 return），
        #   用户说的「抢购高潮/分批止盈/保本棘轮为啥没生效」正是这个原因。
        #   传 reduce_used=True 之后守卫会**跳过 P0-b 继续往下判**。
        decision = _pg_decide(gp, float(price), cfg, kline=kline,
                              reduce_used=_reduce_done)

        # ---- 11-30 事故修复 ①：动手之前必须看**新鲜**的爆仓价 ----
        #   事故现场：一笔 0.060 BTC 的手工单，19 秒内被判 4 次「缓冲 0.64 倍
        #   < 2.50 倍，减仓 74.6%」。4 次读的都是同一份 5 分钟缓存，
        #   于是每轮砍在**已经变小**的仓上：0.060 → 0.016 → 0.005 →
        #   0.002 → 0.001。判定没错，读数过期，动作因此重复且不可逆。
        #   观察可以吃缓存，砍仓不行 —— 这里重新问一次交易所再复核。
        if decision.action == _PG_REDUCE and not _reduce_done:
            _gp_fresh = await self._guard_position_for_adopted(
                pos, price, force_liq=True)
            if _gp_fresh is not None:
                gp = _gp_fresh
                decision = _pg_decide(gp, float(price), cfg, kline=kline,
                                      reduce_used=_reduce_done)
            if _reduce_key not in self._adopted_reduce_logged:
                self._adopted_reduce_logged.add(_reduce_key)
                logger.warning(
                    "[接管] 保命减仓（本仓仅此一次，之后不再减仓）：%s",
                    decision.reason)
                self.db.log_risk(
                    "adopted_reduce_used",
                    "接管仓动用唯一一次减仓额度：%s" % decision.reason)

        # ---- ★★ 2026-12-07 用户裁决：人工仓**取消** MFE 回撤止盈 ----
        #
        # 用户原话：「人工单止盈要排除 MFE，其他止盈规则还是要走。有的人工
        #   单子赚 20U 我都没卖，结果稍微回撤你就给我平仓了，我本来要拿稍微
        #   长一些的。只要 MFE 别动我人工持仓就行，其他的比如单根 5m 的 K 线
        #   顺向涨跌幅达到多少的惊喜 K 线之类的止盈策略还是要的。」
        #
        # 实测代价（这就是删掉它的原因）：
        #   id=95  long @42871 0.040 → 43416.4  +20.95U  MFE 818.1
        #   id=96  long @43057 0.010 → 43416.4   +3.38U  MFE 632.1
        #   id=97  long @43526 0.030 → 43954.9  +12.21U  MFE 691.3
        #   三笔全部由「接管仓 MFE 回撤止盈」平掉（回吐 34~36% 就出）。
        #   而现价 47600 —— 若按用户原意持有，仅 id=95+97 两笔就少赚约 276U。
        #   系统在一个用户明确说过「我要拿长一点」的仓上，替用户做了
        #   一件不可逆的事，换回来的只有 34% 回吐保护。
        #
        # ★ 删掉的是什么、**没删**的是什么（界限必须写清楚，否则下一个人
        #   会以为「接管仓没有止盈了」，那比改动本身更危险）：
        #     ✗ 不再用「从峰值回吐 X%」平人工仓（本段，`position_guard.trail_tp`）
        #     ✓ 仍然保留：上面那段 5m 单根顺向振幅止盈（`surge_tp`，用户点名要保留）
        #     ✓ 仍然保留：下面守卫给出的止损 / 减仓 / 紧急离场（P0）
        #     ✓ 仍然保留：结构离场（P2）、分批止盈（P3）
        #
        # ★ `position_guard.trail_tp` 函数本身**没有删**：它是纯函数、有独立
        #   单测，且将来若要给系统仓（非人工仓）用它，仍然可用。
        #   现在没有任何生产调用点 —— 这是有意的，不是漏接线。
        # ---- 出场执行层：这里守住手数门槛（用户裁决 ②）----
        plan = _plan_exit(decision, qty, self._qty_step(), price)

        if plan.is_noop:
            # ★ ERM（2026-11-29 重定义为价位型）：保护位。
            #   用户定案「别管人工仓还是系统仓，对预期的管理都要一样」，
            #   所以这里和 `_manage`（系统仓）调的是**同一个**判定函数，
            #   不另外写一份 —— 两份必然漂移。
            #
            #   位置：守卫说"继续持有"之后。守卫看的是爆仓距离/结构，
            #   它不管"止盈预期还现不现实"；保护位管的正是后者。
            #   两者不冲突：守卫要出场就直接出场，守卫不动时才轮到我们。
            #
            # ★★ 2026-12-15 用户裁决（方案 A）：接管仓的 ERM 保护位**按 kind 豁免**。
            #
            #   用户口径：「新策略止盈时只能用它自己的专属出场」。
            #
            #   ERM 严格说**不是止盈**，是「保护位」（见 `_erm_protect_should_exit`
            #   的 docstring：激活后把出场价定在「极值 ∓ GIVEBACK×R」）。但用户这条
            #   裁决落到它身上是同一件事：**它会替策略自己的专属出场做决定**，
            #   而那条策略的利润恰恰来自专属出场放走的右尾。
            #
            #   ★ 所以这里**复用同一个 `_tp_exempt`**（本函数 7692 行已
            #     `from .policy import is_public_tp_exempt as _tp_exempt`，同一作用域
            #     直接可用），**不新开第二个判定函数** —— 两份判定必然漂移，
            #     本仓库已经因为「同一件事两个来源」出过事故（policy.py 开头第 3 条）。
            #     于是「公共盈利出场」（surge_tp / trail_tp / ERM 保护位）
            #     只有 `policy.is_public_tp_exempt` 一个判定入口。
            #
            #   ★ 短路顺序是刻意的：**先查 kind**（便宜、纯内存），再跑 ERM 计算
            #     （要读 best、算 R 长度、命中时还要打日志）。与上面 surge_tp 那处同形。
            #     查不到 kind（真·人工单）→ 不豁免 → 行为与裁决前**完全一致**。
            #
            #   ✅ 系统仓路径（`_manage` 的 ERM 保护位）已补上同构守卫
            #     （2026-12-15 第二轮，用 `p.get("kind")`）：至此公共盈利出场
            #     （surge_tp / trail_tp / ERM 保护位）在两条路径上都只问同一个
            #     `is_public_tp_exempt`。守门：T7/T8（接管仓）、T10/T11（系统仓）。
            try:
                if (not _tp_exempt(_slot_kind(pos))
                        and await self._erm_protect_should_exit(
                            pos, bars_by_iv, price)):
                    await self._adopted_close(
                        qty, side, entry,
                        pos.get("_erm_reason") or expectation.PROTECT_REASON)
                    return
            except Exception:
                # 预期现实管理是额外保护，它出错绝不能阻断守卫与止损
                logger.error("[ERM] 接管仓保护位判定异常（继续持有）",
                             exc_info=True)
            # ★ A1：持有期间维持交易所侧那张保护性止损单。
            #   放在这一支而不是函数入口：本 tick 若已经要平仓，
            #   再挂一张单等于白挂一次又要撤一次。
            await self._sync_adopted_stop_order(pos, price)
            if not log_quiet:
                # ★ F6：把爆仓价**来源**写进决策。以前 `_liq_src` 只赋值、
                #   从不输出，docstring 却写着"记进日志" —— 一行装成
                #   可观测的假字段。"离爆仓还有 2.5 倍"这句话到底基于
                #   交易所真实值还是配置推算，必须能从库里读出来。
                self._log_decision(
                    bars_by_iv, price, 0.0, now_ms, None, "watch",
                    "接管仓在管：未出场（数量 %.6f / 入场 %.2f / 止损 %.2f "
                    "距离 %.2f%%；守卫 %s：%s；判据用 %d 根接管后 15m；"
                    "爆仓价来源 %s）"
                    % (qty, entry, gp.stop_price,
                       (abs(price - gp.stop_price) / price * 100.0)
                       if price > 0 else 0.0,
                       decision.action, _ex_describe(plan), len(bars),
                       getattr(self, "_liq_src", "未知")))
            return

        # ---- 止损/减仓都要先过「本地价是否陈旧」这一关 ----
        if plan.action in ("EXIT_STOP", "REDUCE"):
            truth = await self._confirm_stop_price(price)
            if truth:
                _adverse = (truth <= gp.stop_price) if up else (truth >= gp.stop_price)
                _triggered_by_stop = gp.remaining_to_stop(float(price)) <= 0
                if _triggered_by_stop and not _adverse:
                    logger.warning(
                        "[接管] 本地价 %.1f 触发止损，但交易所价 %.1f 未触发，"
                        "判定为行情陈旧，不执行", price, truth)
                    self.db.log_risk(
                        "stale_price",
                        "接管仓：本地 %.1f / 交易所 %.1f，已忽略出场"
                        % (price, truth))
                    return

        if plan.is_full_exit:
            logger.info("[接管] 守卫判 %s → 全部离场：%s",
                        decision.action, decision.reason)
            await self._adopted_close(qty, side, entry,
                                      "守卫 %s：%s" % (decision.action,
                                                      decision.reason))
            # ★ F3：出场必须自己留一条决策行（`_adopted_close` 目前不写，
            #   它只写 trades + risk_events）。用户最初的困惑就是
            #   「我没明白系统为什么要在这个价位出场」—— 而这条路径
            #   以前在决策流里**一条记录都没有**，看板也没有推送。
            #   写在这里而不是 `_adopted_close` 里：这个函数才有
            #   `bars_by_iv` 与 equity，且只有"真的平掉了"才会走到这儿
            #   （`_adopted_close` 失败会抛，不会静默记账）。
            self._log_decision(
                bars_by_iv, price, float(getattr(self, "_last_equity", 0.0) or 0.0),
                now_ms, "adopted_exit", "close",
                "接管仓全部离场（守卫 %s）：%s｜qty %.6f 入场 %.2f 止损 %.2f"
                "｜爆仓价来源 %s"
                % (decision.action, decision.reason, qty, entry, gp.stop_price,
                   getattr(self, "_liq_src", "未知")),
                gates=[{"gate": "守卫P判断", "ok": True,
                        "detail": "%s：%s" % (decision.action, decision.reason)}],
                features={"guard": decision.as_dict(), "liq_src": getattr(
                    self, "_liq_src", "未知"), "qty": qty,
                    "stop": gp.stop_price, "liq": gp.liq_price},
                risk_info={"qty": qty, "entry": entry,
                           "stop": gp.stop_price, "liq": gp.liq_price,
                           "buffer": gp.structural_buffer()})
            return

        if plan.action == "REDUCE":
            logger.info("[接管] 守卫判 REDUCE → 减仓 %.6f：%s",
                        plan.qty, decision.reason)
            await self._adopted_close(plan.qty, side, entry,
                                      "守卫 REDUCE：%s" % decision.reason)
            # ★ 11-30 事故修复 ②：记账「本仓已经减过一次」。
            #   放在**执行之后**：执行抛异常时不该把额度用掉。
            self._adopted_reduced.add(_reduce_key)
            # ★ 实际剩余从**槽里读回来**，不拿 plan.qty 推算。
            #   `_adopted_close` 按 fill.qty（实际成交量）减仓，可能与计划量
            #   不同；粉尘还会被升格成"全部平完"（槽清空）。
            #   拿计划量算剩余，就等于在决策行里写了一个没发生的数字 ——
            #   而这条记录正是用来事后追溯的。
            _left = self._adopted_slot()[0]
            _remain = abs(float(_left.get("qty") or 0.0)) if _left else 0.0
            _sold = qty - _remain
            self._log_decision(
                bars_by_iv, price, float(getattr(self, "_last_equity", 0.0) or 0.0),
                now_ms, "adopted_reduce", "reduce",
                "接管仓减仓 %.6f / 共 %.6f（守卫 REDUCE）：%s｜剩余 %.6f%s"
                "｜爆仓价来源 %s"
                % (_sold, qty, decision.reason, _remain,
                   "（剩余不足一个步长，已一次平完）" if _left is None else "",
                   getattr(self, "_liq_src", "未知")),
                gates=[{"gate": "守卫P判断", "ok": True,
                        "detail": "%s：%s" % (decision.action, decision.reason)}],
                features={"guard": decision.as_dict(), "liq_src": getattr(
                    self, "_liq_src", "未知"), "planned": plan.qty,
                    "sold": _sold, "remain": _remain},
                risk_info={"planned": plan.qty, "sold": _sold,
                           "remain": _remain})
            return

        if plan.action == "MOVE_STOP":
            old = float(pos.get("stop") or 0.0)
            if abs(old - plan.new_stop) > 1e-9:
                pos["stop"] = plan.new_stop
                logger.info("[接管] 守卫移动止损 %.2f -> %.2f：%s",
                            old, plan.new_stop, decision.reason)
                self.db.log_risk(
                    "adopted_stop_moved",
                    "%.2f -> %.2f（%s）" % (old, plan.new_stop,
                                           decision.reason))
                self._persist_adopted_stop(pos)
                # ★ A1：止损被抬高之后，交易所侧那张单必须跟着改 ——
                #   否则进程内说"止损 60500"、交易所侧还挂着 59895，
                #   进程一挂，保护退回旧的、更松的位置。
                await self._sync_adopted_stop_order(pos, price)
                self._log_decision(
                    bars_by_iv, price, 0.0, now_ms, None, "watch",
                    "接管仓止损移动：%.2f -> %.2f（守卫 %s）"
                    % (old, plan.new_stop, decision.reason))
                return

        # 理论到不了这里；到了说明执行层放行了一个它不认识的动作用途
        logger.error("[接管] 执行层返回了未知动作 %r，本轮不动作", plan.action)
        return

    @staticmethod
    def _adopted_anchor_ts(pos) -> int:
        """接管仓的**判断锚点**（毫秒）。

        ★ 这是「正确」的核心：早于这个时刻的 K 线一律不许参与出场判断。
          事故就是用 11-20 的 K 线判 11-24 的仓。

        取 `entry_ts`（这笔仓存在的最早时刻）。取不到就退到「现在」，
        **绝不退到 0**——退到 0 等于允许重放整个缓冲，也就是事故本身。
        """
        try:
            v = int(pos.get("entry_ts") or 0)
        except (TypeError, ValueError):
            v = 0
        if v > 0:
            return v
        return int(time.time() * 1000)

    @staticmethod
    def _bar_ts(b) -> int:
        """取一根 bar 的时间戳，**兼容两种真实存在过的形状**。

        ★★ 2026-11-24 BUS-D 发现并修掉的**既存缺陷**（不是本次引入的）：

          `feed.Bar`（`market/agg.py` 的 dataclass）字段是
          `(interval_ms, open_time, open, high, low, close, volume)` ——
          **没有 `ts`**。而 `_adopted_bars` 原来用 `getattr(b, "ts", 0)` 过滤，
          于是真实行情上每根都取到 0，`0 >= anchor` 恒为 False，
          **过滤结果永远是空列表**。

          后果：`_step_adopted_exit` 每次都走到
          「还没有接管之后的已收盘 15m，本轮不判出场」就 return。
          也就是说接管仓的两条结构判据（观察线、结构失效）
          **在生产上从未执行过一次** —— 它们不是"有争议的规则"，
          是看着活的死代码。

          实测证据（用真实 `Bar` 跑 `_adopted_bars(400根, anchor=第300根)`）：
              带 .ts 的假对象 -> 保留 100 根（期望值）
              真实 feed.Bar   -> 保留   0 根   ← 恒空

          这正是这个项目栽过 8 次的同一个错：同一事实两个来源。
          假对象有 `.ts`、真对象只有 `.open_time`，
          而测试夹具造的是假对象，所以测试一路绿。

        ★ 为什么不干脆只认 `open_time`：`pending_plan._Bar` 是
          `(ts, o, h, l, c)` 形状，同时代码里还有元组形态的序列。
          三种形态都是合法输入，所以这里按**字段名**逐个试，
          不靠位置对齐（位置对齐全错位且不报错，历史上更致命）。
        """
        for attr in ("open_time", "ts"):
            v = getattr(b, attr, None)
            if v:
                try:
                    return int(v)
                except (TypeError, ValueError):
                    continue
        # 元组/列表形态：`_to_pending_bars` 约定第 0 位是时间
        try:
            return int(b[0])
        except (TypeError, IndexError, ValueError, KeyError):
            return 0

    @staticmethod
    def _bar_ohlcv(b):
        """取一根 bar 的 `(open, high, low, close, volume)`，兼容两种命名。

        ★ 和 `_bar_ts` 是同一个理由：这个仓库里同时生活着两种 bar
          · `feed.Bar`（真实行情）—— `open/high/low/close/volume`
          · `pending_plan._Bar`      —— `o/h/l/c`（没有 volume）
          写死任一种都会在另一种上抛 AttributeError 或被静默取到 0。
        """
        def _pick(*names):
            for n in names:
                v = getattr(b, n, None)
                if v is not None:
                    try:
                        return float(v)
                    except (TypeError, ValueError):
                        continue
            return 0.0

        return (_pick("open", "o"), _pick("high", "h"), _pick("low", "l"),
                _pick("close", "c"), _pick("volume", "v"))

    @staticmethod
    def _adopted_bars(b15, anchor) -> list:
        """只保留 `时间 >= anchor` 的 15m bar（按时间升序）。"""
        out = []
        try:
            a = int(anchor or 0)
        except (TypeError, ValueError):
            a = 0
        for b in (b15 or ()):
            try:
                if DecisionEngine._bar_ts(b) >= a:
                    out.append(b)
            except (TypeError, ValueError):
                continue
        return out

    async def _adopted_close(self, qty, side, entry, reason: str) -> None:
        """平掉接管来的人工仓。**与 `_pending_close` 分开是故意的。**

        ★ 为什么不能复用 `_pending_close`：
          那个函数的归属判据是 `open_reason == "挂单成交"`，接管仓是
          `ADOPT_REASON` —— 它必须拒绝。这里走的是**另一条授权路径**：
          接管仓的出场由「接管仓在管」这条规则授权，不是由某条 thesis 授权。
          把两者混成一个函数，就等于把 11-24 那个洞重新打开。

        ★ 平仓同样走 `market_order(reduce_only=True)`，不用 place_order
          （执行器不支持 MARKET，见 `_pending_close` 的注释）。

        ★★ 2026-11-24 全链路审查（F1）：**部分平仓与全部平仓必须分开收尾。**

          改之前这个函数无条件执行 `self.adopted_pos = None`。BUS-D 之前
          它只会被"全量平仓"调用，所以看不出问题；BUS-D 之后守卫的
          `REDUCE` 会带一个**部分数量**进来，于是：

              卖 93.4%        （交易所真的只卖这么多）
              记一笔已平      （trades 里这笔 exit_ts 非空）
              清空整槽        （剩余 6.6% 从内存消失）
              `_step` 随即认为"没有人工仓" → 交给策略链

          三重后果，全是真金白银：
            1. 剩余仓**无人管出场**（没有止损、没有爆仓保护）；
            2. `trades` 表里这笔已经"平完了"，**剩余仓在库里不存在** ——
               重启后引擎按空仓跑，等 5 分钟对账再重新接管，
               `entry_ts` 变了，"只用接管之后的 K 线"这个锚点历史一起丢；
            3. `close_booking` 把**整笔开仓费**摊在这一条部分腿上，
               pnl 偏负，而剩余仓没有成本。

          现在：卖出量 < 持仓量时走部分平仓 —— 内存减仓、费用按比例分摊、
          `close_trade` 记已卖部分、再补一条剩余的 open 行让重启接得上。
          卖完不足一个步长则升格为全平（不留下卖不掉的粉尘）。

        ★★ 记账一律用 `fill.qty`（交易所回来的**实际成交量**），不用计划量。

          这是 `_close`（策略仓）早就写对、而这里一度写错的地方：
          `market_order` 返回的 `FillResult.qty` 是真实成交量，计划量只是意图。
          拿计划量减内存持仓，部分成交时会把"没卖掉的那部分"从内存里抹掉 ——
          同一个后果又回来了一次（剩余仓无人管、库里不存在）。
          两条平仓路径必须用同一个口径，否则又是一处"同一事实两个来源"。
        """
        pos, _slot = self._adopted_slot()
        if not pos or abs(float(pos.get("qty") or 0.0)) <= 0:
            return
        pos_qty = abs(float(pos.get("qty") or 0.0))
        want = abs(float(qty or 0.0))
        step = float(self._qty_step() or 0.0)
        remain = pos_qty - want
        # 剩余不足一个步长 = 卖不掉（交易所会拒单），按全平处理
        if remain <= 1e-12 or (step > 0 and remain < step - 1e-12):
            want = pos_qty
        close_side = "SELL" if str(side).lower() == "long" else "BUY"
        try:
            fill = await self.ex.market_order(
                close_side, want, reason=("接管仓%s %s"
                                          % ("减仓" if remain > 0 else "出场",
                                             reason)),
                reduce_only=True,
                client_id=_close_client_id(
                    "adopt", "%s|%s" % (reason, pos.get("entry_ts"))))
        except Exception as e:
            logger.error("[接管] 平仓失败（人工仓，%s）：%s", reason, e)
            self.db.log_risk("adopted_close_failed", "%s: %s" % (reason, str(e)[:200]))
            raise
        if not getattr(fill, "ok", False):
            err = str(getattr(fill, "reason", "") or "未知原因")
            logger.error("[接管] 平仓失败（人工仓，%s）：%s", reason, err)
            self.db.log_risk("adopted_close_failed", "%s: %s" % (reason, err[:200]))
            raise RuntimeError(err)

        # ★ 实际成交量优先；执行器没给（或给 0）才退回计划量。
        sold = float(getattr(fill, "qty", 0.0) or 0.0)
        if sold <= 0:
            sold = want
        if sold > pos_qty:                     # 防御：不许卖出超过持仓
            sold = pos_qty
        if abs(sold - want) > 1e-9:
            logger.warning(
                "[接管] 实际成交 %.8f 与计划 %.8f 不一致（差 %.8f），"
                "按实际成交量记账", sold, want, want - sold)
        remain = pos_qty - sold
        # 卖完之后剩的不足一个步长 = 卖不掉的粉尘，按全平收尾
        if remain > 0 and step > 0 and remain < step - 1e-12:
            logger.info("[接管] 剩 %.8f 不足一个步长（%.6f），按全平收尾",
                        remain, step)
            remain = 0.0
        partial = remain > 1e-12

        exit_price = float(getattr(fill, "price", 0.0) or 0.0)
        if exit_price <= 0:
            try:
                exit_price = float(await self.ex.mark_price())
            except Exception:
                exit_price = float(pos.get("entry") or 0.0)

        # ★★ 统一口径（2026-11-24）：走 `close_booking()`，三条平仓路径
        #   同一个公式。这里以前只减平仓费、漏了开仓费（`pos["fee"]`），
        #   净盈亏仍然偏乐观；`_pending_close` 更是两边都不记。
        #
        # ★ F1：部分平仓时开仓费必须**按比例**摊 —— 整笔开仓费属于整笔仓，
        #   把它全压在这一条部分腿上会让这笔看起来更亏，而剩下的仓
        #   一分成本都不剩。摊薄由 `_settle_close` 按 lot 逐腿完成。
        _open_fee = abs(float(pos.get("fee") or 0.0))
        _fee_share = (_open_fee if not partial or pos_qty <= 0
                      else _open_fee * (sold / pos_qty))
        pnl, fee_total, pnl_net = close_booking(
            dict(pos, fee=_fee_share), exit_price,
            getattr(fill, "fee", 0.0), sold, side)

        # ★ F5：MFE/MAE 用持仓期间真实的最高/最低价。
        #   以前这里恒写 0.0 —— 而"这笔出场是不是太早"只能靠 MFE 回答，
        #   正是用户最初那个问题（61550 没卖、61250 被平）。
        _dir = 1 if str(side).lower() == "long" else -1

        # ★★ BOOK-1：按 lot 分笔结算。接管仓是多笔不同价成交拼起来的
        #   （用户 19:39 买一点、21:10 再加一点），整笔一行记账必然出现
        #   「qty 是总量、entry 是第一腿的价」这种自相矛盾的行。
        _g, _f, _n = self._settle_close(
            pos, sold, exit_price, getattr(fill, "fee", 0.0),
            "接管仓%s（%s）" % ("减仓" if partial else "出场", reason),
            exit_ts=int(time.time() * 1000), symbol=self.tcfg.symbol,
            paper=int(pos.get("paper") or 0),
            strategy=getattr(self.tcfg, "strategy", ""))
        if abs(_g - pnl) > 1e-6 or abs(_f - fee_total) > 1e-6:
            logger.error("[接管] 分笔结算与整体不一致：毛 %.6f vs %.6f，费 %.6f vs %.6f",
                         _g, pnl, _f, fee_total)
            try:
                self.db.log_risk("adopted_close_lot_mismatch",
                                 "毛 %.6f vs %.6f（qty=%.6f entry=%.2f）"
                                 % (_g, pnl, float(pos.get("qty") or 0.0), entry))
            except Exception:
                pass
        pnl, fee_total, pnl_net = _g, _f, _n

        if partial:
            # ---- 部分平仓：只减仓，不清槽 ----
            #   内存里的数量与成本同步改写，`best/worst` 保留（它们描述的
            #   是同一段持仓期间），`entry_ts` 保留（判断锚点不变）。
            #   ★ BOOK-1：qty/fee 已由 `_settle_close` 按剩余 lot 重算，
            #     这里不再自己减一遍 —— 两边都减就是重复扣减。
            pos["qty"] = abs(float(pos.get("qty") or 0.0))
            # 剩下那部分仓在库里必须有一条 open 行，否则重启后引擎认为
            # 这笔已经平完 —— 那就是"账实不符"的最短路径。
            try:
                self.db.log_trade({
                    "symbol": self.tcfg.symbol, "side": side,
                    "qty": pos["qty"], "entry_ts": pos.get("entry_ts"),
                    "entry_price": entry,
                    "stop_price": pos.get("stop"),
                    "target_price": pos.get("target"),
                    "fee": pos["fee"],
                    "open_reason": pos.get("open_reason", ""),
                    "paper": int(pos.get("paper") or 0),
                    "strategy": getattr(self.tcfg, "strategy", ""),
                    # 减仓后剩下的这部分，来源跟原仓一样（别重新判）
                    "origin": pos.get("origin") or ""})
            except Exception as e:
                logger.error("[接管] 减仓后补记剩余仓失败（内存仍是正确数量）：%s", e)
                self.db.log_risk("adopted_remain_unbooked", str(e)[:200])
            # 交易所的爆仓价会随持仓量变化，让下一跳重取真实值
            self._liq_cache = None
            # ★ A1：手数变了，交易所侧那张单的 quantity 必须跟着改。
            #   不改的话，减仓之后那张 reduceOnly 单比持仓还大 ——
            #   reduceOnly 会截到持仓量，不会开出反向仓，但"单上的量
            #   和真实仓不符"会让对账和人工核对都无法解释。
            await self._cancel_adopted_stop_order("减仓后手数变化")
            await self._sync_adopted_stop_order(pos, exit_price)
            try:
                self.db.log_risk(
                    "adopted_reduced",
                    "%s %.6f @ %.2f（剩余 %.6f，%s）"
                    % (close_side, sold, exit_price, pos["qty"], reason[:120]))
            except Exception:
                pass
            logger.warning(
                "[接管] 人工仓 %s 减 %.6f @ %.2f，剩余 %.6f（%s，本腿毛 %+.2f / 净 %+.2f）",
                close_side, sold, exit_price, pos["qty"], reason, pnl, pnl_net)
            return

        # ★ 只清**人工仓**那一个槽。以前这里是 `self.pos = None`，
        #   拆仓之后那样写会把系统仓一起清掉（反过来更糟：不清人工仓，
        #   下一根 bar 又会判一次出场 → 反复市价平仓）。
        if _slot == "adopted":
            self.adopted_pos = None
        else:
            self.pos = None
        self._liq_cache = None
        # ★ A1：仓没了，交易所侧那张保护性止损单必须撤掉。
        #   不撤的后果：仓已平、单还挂着（reduceOnly 触发也开不出反向仓，
        #   但会永久占着保证金和"挂单数"），而且下一笔仓如果 entry_ts 撞上
        #   就会复用同一个 clientOrderId。
        await self._cancel_adopted_stop_order("人工仓已全部平掉")
        try:
            self.db.log_risk("adopted_closed",
                             "%s %.6f @ %.2f（%s）" % (close_side, sold,
                                                      exit_price, reason[:160]))
        except Exception:
            pass
        logger.warning("[接管] 人工仓 %s 平 %.6f @ %.2f（%s，毛 %+.2f / 净 %+.2f）",
                       close_side, sold, exit_price, reason, pnl, pnl_net)

    @staticmethod
    def _pending_start_index(b15, bar_ts) -> int:
        """新 thesis 的 15m **起点下标**：它自己那根计划 K。

        ★★ 这是 2026-11-24 生产事故的直接成因，必须在这里说清楚。

          新 thesis 落库时 `next_index=0`（`_pending_harvest`），而
          `thesis.step()` 拿 `progress["next_index"]` 当 `start_at`。
          于是「从第 0 根开始」= **从行情缓冲最老那一根开始** ——
          `feed.py` 的 `history` 是 `deque(maxlen=400)`，400 根 15m ≈ 4 天。

          而生产又没传 `claim`，`thesis.run` 对 claim=None 的语义是
          「一开始就成立，直接挂单」。两件事一叠加：

              bars[0]（4 天前）立刻 ARMED → 顺着历史往后走 →
              某根历史 K 上判成 FILLED → 再某根上判成「观察线拒绝」
              → 产出 close 动作 → 拿**市价**平掉**当下**的真实持仓。

          实测那一天：起点 = 11-20 05:00（`armed_ref_close=61962.2`
          正是那根收盘），出场 = 11-20 20:00（决策价 61389.5 正是那根收盘），
          `next_index=61` 恰好是 0..60 共 61 根；而真实成交是
          11-24 09:00:14 的市价 61289.40 —— 拿 4 天前的结论平今天的仓。

        ★ 为什么复用 `pending_plan._b15_index_for_plan` 的算法而不是另写一套：
          回测路径（`run_plan`）一直是对的，生产的错在于**自己拼 step 参数、
          绕过了那个唯一入口**。同一个事实（计划在哪一根）只能有一个来源。

        ★ 用 `bisect_left`（第一根 ts >= bar_ts）而不是 `right-1`：
          计划就是在 `bar_ts` 那根**收盘后**才成立的，起点必须是它自己，
          从它开始判失效/成交才不会把「计划之前」的行情算进来。

        ★ 两种「算不出正确起点」的边界，都必须**拒绝重放**而不是退回 0：

          · `bar_ts` 比缓冲里所有 K 都新（计划那根还没到）→ 返回 `len(b15)`，
            这一轮什么也不做；下一根新 K 到达后自然从 `len` 处接上。
          · `bar_ts` 比缓冲最老一根还旧（进程停机超过缓冲长度 400×15m≈4 天）
            → 也返回 `len(b15)`，并留 ERROR + 风险事件。
            这里**绝不能返回 0**：返回 0 就是"把一条几万根之后才成立的计划
            扔进历史里跑"，也就是 11-24 那次事故本身。
            宁可让这条 thesis 停在原地等人看见，也不能让它凭历史行情
            产出一张市价单砸在真实持仓上。
        """
        try:
            want = int(bar_ts or 0)
        except (TypeError, ValueError):
            return 0
        if want <= 0 or not b15:
            return 0
        arr = [int(getattr(b, "ts", 0) or 0) for b in b15]
        i = bisect.bisect_left(arr, want)
        if i >= len(arr):
            return len(arr)          # 计划那根还没到，或恰好是下一根 → 不动
        if arr[0] > want:
            logger.error(
                "[挂单] 计划的 bar_ts=%d 早于行情缓冲最早一根 %d"
                "（缓冲 %d 根）→ 拒绝从历史重放，本轮跳过该 thesis",
                want, arr[0], len(arr))
            return len(arr)
        return max(0, i)

    @staticmethod
    def _resolve_pending_cursor(b15, prog, plan_ts):
        """把「库里存的游标」翻译成「本轮从第几根开始判」。

        这是 `next_index` 语义的**唯一**出口 —— 抽成具名函数是为了能被
        单独测（`tests/test_pending_cursor_ts.py`）。本仓库为「只改纯函数、
        不在生产调用点接线」吃过两次亏（`is_ours`、`since_ts`），
        而「写了具名函数但生产还在跑内联副本」是同一个病的另一种形态。

        ★★ CURSOR-1（2026-12-02）：`next_index` 记的是「在**当时那个**
           15m 缓冲里的第几根」，而 `b15` 是 `deque(maxlen=400)` ——
           每来一根新 K 整体左移，同一个事实的下标就小一格。**下标不是身份。**

           生产实证（12-02 同一条计划，每 5 分钟一轮）：

               08:05 真实起点 399    08:10 真实起点 396    09:00 真实起点 395

           而每轮落库的都是 400（= 缓冲长度）。写入方当它是「已经判到末尾」
           的合法终态，读取方当它是「哨兵泄漏」的脏数据清回 0 重扫 ——
           两块补丁互相打，于是每 5 分钟一条 WARNING，然后从计划那根重扫。

           危害不只是噪声：漂移期间**中间那几根从来没被走到**
           （399→395 之间跳过了 3 根），而本模块开篇的不变量就是
           「跳过一根比重复一根危险得多」。

           同表的 `armed_at_bar` 早已因完全相同的理由改成时间戳
           （`armed_at_sub_ts` / `armed_bar_ts`），游标是漏项。

        返回字典：
          · ``next_index``    本轮从第几根开始判
          · ``persist_next``  落库时要写的下标；None = 用状态机返回的 newp
          · ``persist_bar_ts`` 落库时要写的「已判过那根」时间戳；
                              None = 由 `next_index` 反推
          · ``healed``        是否走了老口径自愈（要打 WARNING）
          · ``lost_ts``       >0 表示已判过那根掉出缓冲（要打 ERROR + 风险事件）
          · ``stale_index`` / ``buffer_len`` / ``buffer_oldest`` 只给日志用
        """
        ni = int(prog.get("next_index") or 0)
        nb = len(b15)
        last_done_ts = int(prog.get("next_bar_ts") or 0)
        out = {"next_index": ni, "persist_next": None, "persist_bar_ts": None,
               "healed": False, "lost_ts": 0, "stale_index": ni,
               "buffer_len": nb, "buffer_oldest": 0}
        if last_done_ts > 0:
            # ---- 新口径：时间戳是身份，下标每次现算 ----
            arr_ts = [int(getattr(b, "ts", 0) or 0) for b in b15]
            out["buffer_oldest"] = arr_ts[0] if arr_ts else 0
            # 严格大于：已判过那一根本身不能重判。重判虽然动作幂等，
            # 但「已判过」会被算成「还没判」，语义就反了。
            ni = bisect.bisect_right(arr_ts, last_done_ts)
            if ni == 0 and nb > 0:
                # 已判过那根已经掉出缓冲（进程停机超过 400×15m≈4 天）。
                # 中间那些 K 从没被判过，而它们已经不在了 ——
                # 既不重放（11-24：拿 4 天前的结论平今天的真实持仓），
                # 也不假装判过（那就是静默跳根）。
                out["lost_ts"] = last_done_ts
                ni = nb
                out["persist_bar_ts"] = last_done_ts
            out["next_index"] = ni
            return out
        if ni and ni >= nb and nb > 0:
            # ---- 老口径自愈（只对 next_bar_ts==0 的老行）----
            # 游标停在缓冲末尾：只有在「重算能拿到合法下标」时才清 ——
            # 拿不到就说明计划那根还没进来，保持不动是对的。
            re_ = DecisionEngine._pending_start_index(b15, plan_ts)
            if re_ < nb:
                out["healed"] = True
                ni = 0
        if not ni:
            start = DecisionEngine._pending_start_index(b15, plan_ts)
            if start >= nb:
                # ★ 计划那根比缓冲里所有 K 都新 → 本轮不推进。
                #   但**必须照常走完一轮**（决策连续性：被压制/被闸门拦下的
                #   计划也要逐条留痕），所以让 step 空转（start=len），
                #   并把游标锁回 0 落库 —— 落 len 的话下一轮不重算，
                #   就固化成永久冻结。
                out["persist_next"] = 0
                start = nb
            ni = start
        out["next_index"] = ni
        return out

    @staticmethod
    def _pending_cursor_ts(b15, next_index, persist_bar_ts=None):
        """落库时该写的「已判过那根」时间戳。

        `next_index` 是**下一根要判的**，所以已判过的最后一根是
        `b15[next_index - 1]`。差一就是**跳过一根** ——
        本模块开篇写着「跳过一根比重复一根危险得多」，所以这一格必须精确。

        `next_index == 0`（一根都没判过，或计划那根还没进缓冲）→ 写 0
        =「不知道判到哪了」，下一轮退回按计划时间戳定位。这不是丢信息：
        那两种情况本来就该从计划那根重新算。
        """
        if persist_bar_ts is not None:
            return int(persist_bar_ts)
        if 0 < int(next_index) <= len(b15):
            return int(getattr(b15[int(next_index) - 1], "ts", 0) or 0)
        return 0

    def _pending_plan_ts(self, row) -> int:
        """这条预期**最初那根计划 K** 的时间戳（稳定锚点）。

        ★★ 为什么不能直接用 `row["bar_ts"]`：那一列在每次推进之后会被覆盖成
          当前 5m 的 ts（`upsert_thesis(..., bar_ts=ts)`），因为动作 id 是
          `thesis_id:bar_ts:kind`，bar_ts 固定就会让不同步骤的同类动作撞成
          同一个 id、被幂等逻辑当重放丢掉。所以它**必须**往前走 ——
          但也因此**不能**用来回答「这条计划是哪根出来的」。

        ★ 稳定事实在哪：`thesis_id` 是 `_pending_plan_key()` 造出来的
          `形态|方向|声明时刻|挂单价`，落库后永不改写。取倒数第二个字段
          就是那条计划自己的声明时刻，进程重启、游标推进都不影响。

        ★ 解析不出来（自检单 `selfcheck-<ts>` 这类）就退回 `bar_ts` ——
          宁可拿到一个会漂的值，也不能抛错让整条链停摆。
        """
        tid = str((row or {}).get("thesis_id") or "")
        parts = tid.split("|")
        if len(parts) >= 3:
            try:
                ts = int(parts[-2])
                if ts > 0:
                    return ts
            except (TypeError, ValueError):
                pass
        try:
            return int((row or {}).get("bar_ts") or 0)
        except (TypeError, ValueError):
            return 0

    def _pending_repair_params(self, row, th):
        """把**旧代码落库的 0 参数**按当前口径补上（一次性数据修复）。

        ★ 为什么需要：P1 修好的是"新计划不再丢参数"，但 2026-11-25 之前
          落库的行里 `horizon_bars/stale_distance/surprise_pts` 全是 0。
          这些行还在 live 列表里，一旦挂上/成交，它们就是**没有超时、
          没有跑偏撤销、没有惊喜欢出场**的仓位 —— 等于规则依旧关闭。

        ★ 只补 0 值，不覆盖任何非 0 值：将来的口径变化不会把历史行改掉。
        ★ stale_distance 用行内已有的 `order_price` / `stop_price` 反算
          （|挂单价−止损价| 就是 1R，与 `_stop_distance` 同一口径），
          所以不需要原始 evidence。
        """
        try:
            params = self._pending_params()
        except Exception:
            return th
        from . import thesis as _THESIS
        import dataclasses
        # ★ `Thesis` 是 **frozen dataclass**：直接赋值会抛 FrozenInstanceError
        #   （而 `_step_pending` 外面那层 `except` 会把它记成「推进失败」
        #   然后跳过这条预期 —— 静默失效，正是本项目最难查的一类）。
        #   所以一律用 `dataclasses.replace` 造新对象。
        patch = {}
        # ★ HORIZON-1（2026-12-02）：新行写 `horizon_min`（分钟），
        #   老行只有 `horizon_bars`（根数，两条路径两种时长）。
        #   这里补 `horizon_min` 的同时把 `horizon_bars` 清成 0 ——
        #   不清的话老行会**两条闸同时生效**，实际等多久取决于哪条先到，
        #   而两条差 3 倍（60 vs 180 分钟）。
        _hz_new = int(getattr(params, "horizon_min", 0) or 0)
        _hz_old = int(getattr(th, "horizon_min", 0) or 0)
        if _hz_new > 0 and _hz_old <= 0:
            patch["horizon_min"] = _hz_new
            patch["horizon_bars"] = 0
        elif _hz_old <= 0 \
                and not int(getattr(th, "horizon_bars", 0) or 0) \
                and int(getattr(params, "horizon_bars", 0) or 0) > 0:
            # 极老配置（params 还只有根数口径）：原样补，行为不变。
            patch["horizon_bars"] = int(params.horizon_bars)
        if not float(getattr(th, "surprise_pts", 0.0) or 0.0) \
                and float(getattr(params, "surprise_pts", 0.0) or 0.0) > 0:
            patch["surprise_pts"] = float(params.surprise_pts)
        if not float(getattr(th, "stale_distance", 0.0) or 0.0) \
                and getattr(th, "family", "") == _THESIS.FAMILY_REVERSAL:
            sd = abs(float(getattr(th, "order_price", 0.0) or 0.0)
                     - float(getattr(th, "stop_price", 0.0) or 0.0))
            mult = float(getattr(params, "stale_stop_mult", 1.0) or 0.0)
            if sd > 0 and mult > 0:
                patch["stale_distance"] = round(sd * mult, 4)
        if not patch:
            return th
        logger.warning(
            "[挂单] %s 旧行参数全是 0（规则处于关闭状态）→ 按当前口径补：%s",
            str(getattr(th, "thesis_id", "") or "")[:40],
            "、".join("%s=%r" % (k, v) for k, v in patch.items()))
        return dataclasses.replace(th, **patch)

    async def _close_pending_by_exchange_terminal(self, row) -> str:
        """T212：交易所已确认这张挂单没了（撤单/过期/拒单）→ 本计划当场终结。

        为什么必须有这条：
          以前「这张单还在不在」只有一个来源 —— 5 分钟一次的周期对账
          （`_sync_working_orders`）。用户撤单/改单之后，本地最长 5 分钟
          仍按「它还挂着」决策：继续为它算成交、算超时、算跑偏撤销，
          甚至用 K 线推断出一次并不存在的成交。用户的原话是
          「经不起我随意改单」。

        ★ 判据来自推流事实（`_order_truth_status`，T211 第二步建的缓存），
          不是内存里的"我以为"。订单状态是交易所的终态，它在推流里
          一次就给全了；我们只是以前把它扔掉了。

        三条边界（每条都是「别把账做坏」）：

          1. 只认**明确终结**的状态（CANCELED/EXPIRED/REJECTED）。
             NEW / PARTIALLY_FILLED / 空串一律不碰 —— 「不知道」不是「没了」。
          2. 已有**成交事实**（`filled_ts`/`exit_ts`，或部分成交量 > 0）
             → 不作废：那笔成交要有人落账、出场要有人管，交给状态机。
             这一条和 `_close_pending_by_adopted` 的边界 (2) 同一套道理。
          3. 已经有终态 → 什么都不做（`live()` 本来就不给终态行）。

        Returns
        -------
        str
            **非空** = 本轮已终结，内容是留痕文案，调用方直接 `continue`。
            **空串** = 不该终结 / 不能终结，调用方照常往下走。
        """
        from . import thesis as _T

        _r = row or {}
        tid = str(_r.get("thesis_id") or "")
        if not tid:
            return ""
        # 只对「交易所有我们一张单」的状态做判断：EXPECTED 还没挂出去，
        # 谈「它被撤了」没有意义（那是状态机自己的事）。
        if str(_r.get("state") or "").upper() != str(_T.ARMED).upper():
            return ""

        def _int(v):
            try:
                return int(v or 0)
            except (TypeError, ValueError):
                return 0

        if _int(_r.get("filled_ts")) > 0 or _int(_r.get("exit_ts")) > 0:
            return ""

        _read = getattr(self, "_order_truth_status", None)
        if _read is None:
            return ""
        cid = pending_client_id(tid)
        try:
            st, cum, age = _read(cid)
        except Exception:                             # noqa: BLE001
            return ""
        if not st or age < 0 or age > ORDER_TRUTH_TTL_MS:
            return ""                                 # 没有新鲜事实 → 不判断
        if st not in _ORDERS_TERMINAL_STATUS:
            return ""
        if float(cum or 0.0) > 0:
            # 部分成交后撤单：那部分成交是真钱，必须由状态机落账。
            self._pending_warn_once(
                "%s 交易所说 %s 但已有部分成交 %.6f → 不终结，交给状态机落账"
                % (tid[:16], st, float(cum)))
            return ""

        # ★ 留痕写清「我们怎么知道的」：推流秒级 vs 周期对账 5 分钟，
        #   回溯时这两者含义完全不同（后者意味着我们已经慢了一整个周期）。
        _note = ("交易所确认挂单已终结（推流 %s，%d 秒前）→ 本计划终结；"
                 "此前最长要等 5 分钟周期对账才知道" % (st, int(age / 1000)))
        try:
            _row = dict(_r)
            _row["state"] = _T.CANCELLED
            _row["note"] = _note
            self.pending.upsert_thesis(_row)
        except Exception as e:                        # noqa: BLE001
            logger.error("[挂单] %s 因交易所确认终结而落库失败（不影响其它计划）：%s",
                         tid, e, exc_info=True)
            try:
                self.db.log_risk("pending_close_by_exchange_failed",
                                 "%s: %s" % (tid, str(e)[:200]))
            except Exception:                         # noqa: BLE001
                pass
            return ""

        logger.warning("[挂单] %s 交易所已确认终结（%s，%d 秒前）→ 计划结束，"
                       "本轮起不再为它做任何决策", tid, st, int(age / 1000))
        try:
            self.db.log_risk("pending_closed_by_exchange_terminal",
                             "%s: %s" % (tid, _note))
        except Exception:                             # noqa: BLE001
            pass
        return _note


    async def _close_pending_by_adopted(self, row) -> str:
        """★ T210（2026-12-09 用户裁决）：有人工仓持有中 → 这条计划直接作废。

        为什么单独抽一个函数、并由 `_step_pending` 在**每条计划迭代的最前面**
        调用它：

          b209982 把「结束计划」写在了动作循环的 `act.kind == "place_order"`
          分支里。可那条分支只有「本轮状态机刚好吐出挂单动作」时才会走到 ——
          计划停在 EXPECTED（这一轮没吐挂单动作）就永远走不到，于是计划一直
          挂着 horizon 倒计时和重试。生产实证（2026-12-09）：

              `突破左侧阻力回撤挂单|up|1796802300000|48077.3000`
              至今 state=EXPECTED，`pending_closed_by_adopted` 计数 **0**。

          判定必须与「本轮有没有挂单动作」完全无关，所以只能放在迭代入口。

        三条边界（每一条都是「别把账做坏」）：

          1. 已经是终态 → 什么都不做（`live()` 本来就不给终态行，
             这里是防御性兜底）。

          2. 已经有**成交/持仓事实**（`filled_ts` / `exit_ts`，或 state 已是
             FILLED）→ **不作废**。这时这条计划管的是「已开仓位的出场」，
             作废它等于把一笔真实持仓丢给无人看管，而且它的成交落账/出场
             动作正是本轮该执行的。用户 2026-11-24：「系统帮我管理手工单的
             出场我是满意的，只是要正确」。记一次
             `pending_kept_by_adopted_has_pos` 便于回溯。

          3. **ARMED**（交易所上可能真有我们那张 AI-pend-* 单）→ 先撤单，
             撤成功才作废。撤不掉说明它可能已经成交 —— 这时**绝不**标
             CANCELLED（那会把一笔成交埋成孤儿），交给状态机收口，
             记 `pending_close_by_adopted_failed`。

        Returns
        -------
        str
            **非空** = 本轮已作废，内容是这句「本应挂什么」的留痕文案；
            调用方直接 `continue`（不必再推进状态机）。
            **空串** = 不能作废 / 作废失败，调用方照常往下走。

        ★ 返回文案而不是 bool：同一句留痕要同时进 note 列、风险事件和
          本轮决策汇总，调用方直接拿去拼即可 —— 三处各写一份迟早漂开。
        """
        from . import thesis as _T

        # ★ 判据只有一条：_is_adopted()。调用方为了少一次函数调用也会先判
        #   一次，但**不能依赖它** —— 这个函数一旦被别处（或测试、或以后
        #   新加的循环）直接调用，没有这道自检就会把计划作废掉。
        #   两处读的是同一个谓词，不存在「同一事实两个来源」。
        if not self._is_adopted():
            return ""

        _r = row or {}
        tid = str(_r.get("thesis_id") or "")
        if not tid:
            return ""
        state = str(_r.get("state") or "").upper()
        if state in {str(s).upper() for s in _T.TERMINAL_STATES}:
            return ""

        def _int(v):
            try:
                return int(v or 0)
            except (TypeError, ValueError):
                return 0

        _filled = _int(_r.get("filled_ts"))
        _exit = _int(_r.get("exit_ts"))

        # (2) 有成交/持仓事实 → 还欠着出场，不许作废。
        if _filled > 0 or _exit > 0 or state == str(_T.FILLED).upper():
            _seen = getattr(self, "_adopted_kept_tids", None)
            if not isinstance(_seen, set):
                _seen = self._adopted_kept_tids = set()
            if tid not in _seen:
                _seen.add(tid)
                logger.warning(
                    "[挂单] %s 有人工仓，但这张已有成交/持仓事实"
                    "（filled_ts=%s exit_ts=%s state=%s）→ 计划**不作废**："
                    "它的成交落账与出场还得有人管",
                    tid, _filled, _exit, state)
                try:
                    self.db.log_risk(
                        "pending_kept_by_adopted_has_pos",
                        "%s: 有人工仓，但本计划已有成交/持仓事实 → 保留它继续管出场"
                        % tid)
                except Exception:            # noqa: BLE001
                    pass
            return ""

        # (3) ARMED：交易所上那张 AI-pend-* 可能真的在。先撤，撤成功才作废。
        if state == str(_T.ARMED).upper():
            fn = getattr(getattr(self, "ex", None), "cancel_order", None)
            cid = pending_client_id(tid)
            if fn is None:
                logger.error(
                    "[挂单] %s 有人工仓 → 想作废，但执行器不支持撤单；"
                    "直接作废会留下一张孤儿 AI-pend 单 → 本轮不作废，"
                    "交给状态机收口", tid)
                try:
                    self.db.log_risk(
                        "pending_close_by_adopted_failed",
                        "%s: 执行器不支持撤单，无法先撤掉 AI-pend 单" % tid)
                except Exception:            # noqa: BLE001
                    pass
                return ""
            try:
                _ok = await fn(client_id=cid)
            except Exception as e:           # noqa: BLE001
                _ok = False
                logger.error("[挂单] %s 因人工仓作废前撤单抛异常：%s", tid, e)
            if not _ok:
                # 撤不掉 = 可能已成交（或已经不在了）。绝不能标 CANCELLED。
                logger.error(
                    "[挂单] %s 有人工仓 → 想作废，但撤单未成功（可能已成交）"
                    "→ 不标终态，交给状态机的成交/幽灵分支收口", tid)
                try:
                    self.db.log_risk(
                        "pending_close_by_adopted_failed",
                        "%s: 撤单未成功（可能已成交），保持现状交给状态机" % tid)
                except Exception:            # noqa: BLE001
                    pass
                return ""
            logger.warning(
                "[挂单] %s 有人工仓 → 已先撤掉交易所上的 AI-pend 单（%s）",
                tid, cid)

        # (1) 走到这里 = 没有任何「还欠着的成交/出场」，可以安全作废。
        #
        # ★ 留痕要写清「本应挂什么」。只记一句「作废」等于没记 —— 回溯时
        #   看不出系统当时到底想在哪挂、止损保护在哪（A2 那条纪律）。
        #   这段文案同时进 note 列、风险事件、以及本轮决策汇总
        #   （调用方直接拿返回值拼），一处算、三处用。
        _suffix = ""
        try:
            _op = float(_r.get("order_price") or 0.0)
            _sp = float(_r.get("stop_price") or 0.0)
            _tp = float(_r.get("target_price") or 0.0)
            _bits = []
            if _op > 0:
                _bits.append("应挂 %.2f" % _op)
            if _sp > 0:
                _bits.append("止损 %.2f" % _sp)
            if _tp > 0:
                _bits.append("目标 %.2f" % _tp)
            if _bits:
                _suffix = "（%s，未挂出）" % " / ".join(_bits)
        except (TypeError, ValueError):
            _suffix = ""

        try:
            _row = dict(_r)
            _row["state"] = _T.CANCELLED
            _row["note"] = ("存在接管的人工仓（用户持有）→ 本计划作废，"
                            "不挂单、不再倒计时/重试%s" % _suffix)
            self.pending.upsert_thesis(_row)
        except Exception as e:               # noqa: BLE001
            logger.error(
                "[挂单] %s 因人工仓作废时落库失败（不影响其它计划）：%s",
                tid, e, exc_info=True)
            try:
                self.db.log_risk("pending_close_by_adopted_failed",
                                 "%s: %s" % (tid, str(e)[:200]))
            except Exception:                # noqa: BLE001
                pass
            return ""

        logger.warning(
            "[挂单] %s 存在接管的人工仓 → 计划已结束（CANCELLED，"
            "不再倒计时/重试）%s", tid, _suffix)
        try:
            self.db.log_risk(
                "pending_closed_by_adopted",
                "%s: 存在接管的人工仓 → 计划作废（不挂单、不再重试）%s"
                % (tid, _suffix))
        except Exception:                    # noqa: BLE001
            pass
        return _suffix or "（计划已作废）"

    async def _step_pending(self, bars_by_iv, price, equity, now_ms) -> None:
        """把每条 live 预期往前推一根 5m，然后执行状态机产出的动作。

        ★ 三个不变量（少一个都会静默错账）：

        1. **只在新的 5m 收盘推进一次**。`_step` 由 3s 桶触发，一根 5m 里
           会进来约 100 次。不判重就等于把同一根 K 推进 100 次：成交判定
           会被重复执行，游标会被推过头。
        2. **先执行动作、再前移游标**。反过来的话「游标前移了但单没挂上」
           会漏掉一次挂单，而且下一根不会补 —— 因为那根已经算「处理过」。
        3. **动作按 (thesis, bar_ts, kind) 幂等**。进程重启后同一根 K 会被
           重新算出来一次（游标可能刚好没落盘），止损不能平第二次。
        """
        if self.pending is None:
            self._pending_warn_once(
                "strategy=pending 但没有注入预期仓库（PendingThesisStore）。"
                "本轮不交易 —— 绝不能落进剥头皮链：那是一个已证伪的负策略，"
                "而且日志里策略名还写着 pending。")
            return

        raw5 = list((bars_by_iv or {}).get(300000) or ())
        if not raw5:
            return
        ts = int(getattr(raw5[-1], "open_time", 0) or 0)
        if ts <= self._pending_5m_ts:
            return                      # 还没有新的 5m 收盘
        # ★★ T237（2026-12-11 审计 A2）：游标**不在这里**推进。
        #
        #   原来这一行就在上面，紧接着才去 `_pending_harvest`。而 `_pending_harvest`
        #   里的 `_pending_params()` 当时在 try 之外，一旦它抛异常，异常会一路
        #   冒到 `_on_bar` 的 except（只留一条 engine_error）—— 而 `_pending_5m_ts`
        #   **已经推进了**，于是这一整根 5m 的 `_step_pending` 以后都不会再跑：
        #   不只是「这根没出信号」，而是**已有持仓的成交判定、出场判定、
        #   抬价重挂全部跳过一根**。持仓的止损/止盈判断被跳过，是这个系统里
        #   最不能接受的一种「静默」。
        #
        #   现在改成真正的事后记账：等 `_pending_harvest` 真的返回了才推进。
        #   中途任何一步抛异常 → 游标保持旧值 → 下一个 tick 重跑这一根。
        #   重跑是安全的：`_apply_pending_action` 靠 `put_action` 幂等
        #   （已有 `if not fresh: return False`），成交/出场动作不会执行两次。

        # ★★ 接管来的仓：挂单链**不挂新单**，但**要正确管它的出场**
        #    （2026-11-24 生产事故 + 用户 2026-11-24 明确要求）。
        #
        #   事故原貌：用户 11-23 手工买的 0.032 BTC 被接管，11-24 09:00
        #   挂单链拿**4 天前**的 K 线推出「观察线拒绝」，用市价平在 61289.4。
        #   用户的原话是「系统帮我管理手工单的出场我是满意的，只是要正确」——
        #   所以正确起见不是「不管」，而是「用当前行情管」。
        #
        #   接管仓的出场判据见 `_step_adopted_exit`（**BUS-D 之后只有两条**）：
        #     1) P0 保命：用**交易所真实爆仓价**算"离爆仓还有几个止损宽度"
        #     2) P1 止损：价格越过止损价才走（带一次交易所权威价复核）
        #
        #   ★ 2026-11-24 审查（F11）：这里原来还列着「观察线穿透后收回」
        #     与「结构失效」两条 —— 它们已被 BUS-D **删除**。
        #     文档比代码多讲两条判据，比缺文档更危险：读的人会以为
        #     那两条还在跑，排查时永远找不到对得上的代码。
        #
        #   ★ 不设固定止盈：人工仓没有 R 依据（没按风险预算定过仓），
        #     硬编一个 4R 目标等于凭空造规则，而且用户明确说「准备拿久一点」。
        #
        # ★★ 2026-11-24 第二次纠正（用户）：「有手工仓时不挂新单，不代表系统
        #   不决策。决策行为要落库留痕，以便回溯，只是因为手工的存在，所以不
        #   真实下单而已。系统决策跟下不下单没一点关系，系统不停，决策不止。」
        #
        #   所以这里**不是**「接管仓就整段跳过」，而是——
        #     · 决策照常做：采集计划、推进每一条 live thesis（含 ARMED 的成交判定）
        #     · 只把 `place_order` 那一个动作压住，并把它写成一条决策
        #     · ARMED 的 thesis 可能已经在交易所有真实挂单，它的成交属于
        #       **加仓**，必须照样落账（用户：「属于加仓行为，当然要执行」）
        #   用一个布尔带下去，不改变主流程结构 —— 少一个分叉就少一处
        #   「同一件事两个来源」。
        b5 = self._to_pending_bars(raw5)
        b15 = self._to_pending_bars((bars_by_iv or {}).get(900000))
        #: ★★ T266：「15m回调通道多」的通道取值回调（本 tick 一份，**懒算**）。
        #:
        #:   给 `thesis.run()` 的 `chan_band` 用：它按某根 15m 的开盘时刻返回
        #:   那根**收盘之后**的 (下沿, band60, 上沿)。
        #:   只有 chan_pb 的推进真的会调到它 —— 其它形态一次 ema 都不算，
        #:   所以这条特性的影响面正好等于它的动机（T189 的同一套接线纪律）。
        #:
        #:   ★ `getattr` 兜底不是防御式编程：这条路径在测试里会跑在
        #:     `SimpleNamespace` 桩上（只实现被调用的那几个方法）。桩上没有
        #:     这个函数 → 传 None → 状态机退回「按计划价挂单」，与接线之前一致；
        #:     少了这层兜底，十几个既有测试会 AttributeError（实测 34 个红）。
        _chan_band_mk = getattr(self, "_pending_chan_band_fn", None)
        _chan_band_lazy = _chan_band_mk(b15) if callable(_chan_band_mk) else None
        try:
            book = self.pending_lines() if self.pending_lines else None
        except Exception as e:
            logger.error("[挂单] 取线值失败，本轮按「无线」处理：%s", e)
            book = None
        if book is None:
            from . import thesis as _T
            book = _T.LineBook()

        # 接管仓的出场管理**不在这里**（2026-11-24 审查 F2 修正）。
        #
        # ★ 原来这里有一句 `await self._step_adopted_exit(...)`，但它写在
        #   `ts <= self._pending_5m_ts: return` 这条 5m 节流**之后** ——
        #   于是人工仓的止损/爆仓保护实际上每 5 分钟才判一次。
        #   现在唯一的调用点在 `_step` 里（3 秒粒度、与策略无关），
        #   这里只保留"有没有人工仓"这个事实用于压制新挂单。
        _adopted = self._is_adopted()

        # ★★ 冲突撤单：已有持仓 → 把还没成交的反包K 挂单撤掉（SPEC §2.7 方案A）。
        #
        #    必须放在 `_pending_harvest` **之前**：撤单会产生新的 cancel 动作，
        #    同一轮就能被下面的 `rows` 循环推进掉；放之后就要等下一根 5m，
        #    而反包单是限价单，多挂 5 分钟就可能成交成第二笔仓。
        # ★ 2026-11-28：每轮现查一次**交易所真实杠杆**，供本轮所有安全计算使用
        #   （用户定案「按真实杠杆重算止损与仓位」）。
        #   必须在这里（async 上下文）做：`_pending_harvest` 是同步函数，
        #   而 `_leverage_and_position()` 要发 HTTP。
        try:
            await self._refresh_real_leverage()
        except Exception as e:
            logger.warning("[挂单] 刷新真实杠杆失败：%s", e)

        try:
            await self._pending_cancel_on_conflict()
        except Exception as e:
            logger.error("[挂单] 冲突撤单失败：%s", e, exc_info=True)
            try:
                self.db.log_risk("pending_conflict_cancel_error", str(e)[:220])
            except Exception:
                pass

        # ★ 先采集新计划，再取 live 列表：
        #   采集出来的新计划应该在**同一根 K** 被推进一步，
        #   而它们恰恰就是刚生效的那一根。
        self._pending_harvest(b15, b5)

        #: ★★ T237（A2）：采集真的跑完了，这一根 5m 才算「已处理」。
        #:   放在 `_pending_harvest` 之后而不是之前 —— 见上面的长注释。
        self._pending_5m_ts = ts

        # ★ 链路自检单：只有请求文件存在时才触发一次（见 trading/selfcheck.py）。
        #   必须放在这里而不是启动时：它要「当前这根 15m」的游标和现价，
        #   启动那一刻两者都还没有；游标给错会让状态机从历史第一根重放成交。
        try:
            await self._step_selfcheck(b15, b5)
        except Exception as e:
            logger.error("[自检] 执行失败：%s", e, exc_info=True)
            try:
                self.db.log_risk("selfcheck_error", str(e)[:220])
            except Exception:
                pass

        # ★★ S5 出场判据的输入。
        #   拿不到就**必须喊**：否则三道闸全部退化为「永不触发」，
        #   而看板上显示的是一笔一笔正常持仓 —— 没人会怀疑闸没数据。
        kbar_view = self._pending_kbar_view()

        rows = self.pending.live(limit=200)
        if not rows:
            # 空仓不等于出错：可能这段时间就是没有计划。
            # 但要让看板能回答「为什么没动静」，所以写一条决策日志。
            self._log_decision(bars_by_iv, price, equity, now_ms, None, "watch",
                               "挂单策略：当前没有 live 预期（计划源为空）")
            return

        from . import pending_thesis_store as _PTS
        from . import thesis as _T

        _briefs = []          # 每根 bar 的逐条处境，循环外汇总成一条决策
        # ★ BUS-B：本根是否有预期被闸门拦下、以及具体被哪道闸拦的。
        #   `_blocked_any` 决定汇总决策的 action 名字 ——
        #   "被拦下"和"在等触发"必须是两种不同的动作，
        #   否则决策流上二者长得一样，用户又要靠猜。
        _blocked_any = False
        _gates_all = []
        #: ★★ T189 接线（2026-12-08）：抬价要问交易所「那张单现在挂在哪」。
        #:   同一轮的**所有**预期共用一次拉取结果（这一步是 HTTP 请求），
        #:   免得每条 ARMED 的 thesis 各打一次 `open_orders()`。
        _chase_cache = {"loaded": False, "rows": None}
        for row in rows:
            tid = str(row.get("thesis_id") or "")
            # ★★★ T210（2026-12-09 用户裁决）：
            #   执行链路发现「有人工仓持有中」→ **这条计划直接作废（CANCELLED）**。
            #
            #   位置必须在这里 —— **每条计划迭代的最前面**，且**无条件**判定。
            #
            #   b209982 把这段结束逻辑放在了下面的动作循环里、条件是
            #   `act.kind == "place_order"`。于是「本轮状态机没吐出挂单动作」
            #   的那一轮根本走不到它：计划停在 EXPECTED 就永远挂着。
            #   生产实证（12-09）：`突破左侧阻力回撤挂单|up|1796802300000
            #   |48077.3000` 至今 EXPECTED，`pending_closed_by_adopted` 计数 0。
            #
            #   ★ 作废**不等于**跳掉成交落账/出场：
            #     「还欠着出场」的计划（已有 filled_ts/exit_ts 或 state=FILLED）
            #     由 `_close_pending_by_adopted` 判为保留并返回 False，照常往
            #     下面走（状态机会把成交落账、出场动作做完）；ARMED 的先撤掉
            #     交易所那张 AI-pend 单，撤不掉也返回 False 交给状态机收口。
            #     只有「真的没有任何未完成事实」的计划才会在这里 continue ——
            #     它随即不在 `live()` 里，下一轮不会再被推进，倒计时/重试消失。
            if _adopted:
                try:
                    _voided = await self._close_pending_by_adopted(row)
                except Exception as e:               # noqa: BLE001
                    _voided = False
                    logger.error(
                        "[挂单] %s 人工仓作废判定失败（不影响其它计划）：%s",
                        tid, e, exc_info=True)
                    try:
                        self.db.log_risk(
                            "pending_close_by_adopted_failed",
                            "%s: %s" % (tid, str(e)[:200]))
                    except Exception:                # noqa: BLE001
                        pass
                if _voided:
                    _briefs.append(
                        "%s 存在接管的人工仓（用户持有）→ 本计划作废，"
                        "不再挂单/倒计时/重试%s" % (tid[:12], _voided))
                    continue

            # ★★ T212（2026-12-10）：交易所已确认这张单没了（撤单/过期/拒单）
            #    → 本计划当场终结，本轮起不再为它做任何决策。
            #
            #    位置与 T210 完全一致、同样的理由：必须**无条件**判定，不能挂在
            #    「本轮状态机刚好吐出了什么动作」的分支里 —— 那样只有恰好走到
            #    那条分支的轮次才生效，其余轮次继续为一张已经不存在的单算成交、
            #    算超时、算跑偏撤销（用户原话：「经不起我随意改单」）。
            #
            #    事实来源是推流（T211 第二步的 _order_truth 缓存），所以它出现在
            #    **下一拍**，而不是下一个 5 分钟周期。
            try:
                _term = await self._close_pending_by_exchange_terminal(row)
            except Exception as e:                   # noqa: BLE001
                _term = ""
                logger.error(
                    "[挂单] %s 交易所终结判定失败（不影响其它计划）：%s",
                    tid, e, exc_info=True)
            if _term:
                _briefs.append("%s %s" % (tid[:12], _term))
                continue
            try:
                th = _PTS.thesis_of(row)
                prog = _PTS.progress_of(row)
                where_px = float(getattr(th, "order_price", 0.0) or 0.0)
                # ★ 旧行参数补 0 修复（见 `_pending_repair_params` 的 docstring）：
                #   不补的话历史行永远带着「无超时/无跑偏撤销/无惊喜欢出场」。
                th = self._pending_repair_params(row, th)
                # ★ 稳定的计划锚点：`bar_ts` 列会被推进覆盖，只有 `thesis_id`
                #   里的声明时刻不变（见 `_pending_plan_ts`）。
                _plan_ts = self._pending_plan_ts(row)

                #: ★★ 2026-12-01：重定价之后的**推进起点**。
                #:
                #:   `None` = 照旧从计划那根开始走（原行为）。
                #:   数字 = 强制从这根开始，**跳过计划那根到当前之间的所有 K**。
                #:
                #:   为什么重定价必须强制挪起点：`_T.step()` 的 `start_at` 是
                #:   「计划那根」，一次调用会把从那里到缓冲末尾的 K **全部走完**。
                #:   如果只是把挂单价改成现价再让它从计划那根回放，状态机就会
                #:   「在计划那根挂单 → 在之后的某根成交 → 用后面的 K 算止盈止损」——
                #:   而我们给它的成交价是**现在的价**。那等于拿今天的信息去
                #:   安排昨天的建仓，是彻头彻尾的前视，回测里根本不会出现。
                #:
                #:   正确语义：这条计划已经过期作废了，我们现在**重新在当下建仓**。
                #:   所以起点就是当下这一根，后面的 K 爱怎么走怎么走。
                #:
                #:   ★ 必须在「入场价已被穿过」那段**之前**初始化：那一段会赋值，
                #:     声明放在后面会被 `= None` 覆盖掉（我第一次就写反了，
                #:     被 `test_重定价把推进起点挪到当下_不回放历史` 当场抓住）。
                _force_start: Optional[int] = None

                # ★★★ 幽灵成交自愈（2026-11-24）。
                #
                #   生产库里有一条 `state=FILLED` 但 `filled_ts=0`、
                #   `filled_price=0.0`、成交动作一条都没有的 thesis，
                #   而交易所那张 `AI-pend-*` 单从未存在过（orders 表 0 行），
                #   账本和交易所都是空仓。它是**旧代码从 K 线推断出来的假成交**。
                #
                #   不修的话它会永远停在 FILLED：每根 5m 都推一个 close 动作，
                #   `_pending_close` 看到空仓就返回、不 mark_applied ——
                #   于是每 5 分钟重试一次、永远重试，日志和决策表被噪声淹没，
                #   真正该关注的信号被埋掉。
                #
                #   判据只用 `filled_ts`：真成交一定带成交时刻
                #   （`_pending_book_fill` 落账时写），推断出来的假成交没有。
                #   这不会误伤真仓 —— 真仓若要清理，那是 reconcile 的活。
                #
                # ★★★ 2026-12-01：判据不能只看「持久化状态 == FILLED」。
                #
                #   生产实证（15m反包K|up|1796107500000|60539.6400，卡了 2 小时、
                #   每 10 分钟一条 ERROR）：
                #
                #     ① 机器从 K 线推出 FILLED（它不知道单有没有挂出去）；
                #     ② 同轮的 place_order 被硬停拦下 → `failed_place` →
                #        `_p_state` 被改写成 EXPECTED（engine.py:6114）——
                #        **FILLED 从来没被落库**；
                #     ③ 但 `fill_bar_ts` 被刻意「不复位」（engine.py:6178），
                #        于是下一轮 `step()` 又拿到这个成交锚点 → 又推 FILLED
                #        → 又推 CLOSED_TP → 终态闸拦 → 退回 ARMED → 再判成交……
                #
                #   结果：这条行**永远不是 FILLED**，于是本段自愈永远不执行；
                #   而 `fill_bar_ts` 每轮把假成交重新灌回去。
                #   两个都"正确"的修法（本段 + failed_place 回退）恰好互相抵消。
                #
                #   所以判据必须锚在**成交信念**上（`fill_bar_ts` 非零也算），
                #   而不是锚在一个会被正常逻辑改写掉的持久化状态上。
                #   「有信念、无事实（filled_ts=0）、无仓」= 该抢救的对象。
                if _phantom_suspect(row, getattr(self, "pos", None),
                                   getattr(self, "adopted_pos", None)):
                    # ★★ B-3（2026-11-29）：判 CANCELLED 之前先问交易所。
                    #
                    #   原来的判据只有「filled_ts=0 + 无仓」，它把两件
                    #   完全不同的事混成一件事：
                    #     (a) 旧代码从 K 线**推断**出来的假成交  → 该终结
                    #     (b) **真实成交**被地板单打掉、但没人回写 filled_ts
                    #         → 绝不该判成 CANCELLED（真实盈利/亏损被抹掉）
                    #   实测生产库 18/19 条已平仓 net_r=0，且缺口恰落在
                    #   亏损单上 —— 说明 (b) 才是多数。判据必须问交易所。
                    _outcome, _why = await DecisionEngine._phantom_outcome(
                        self, tid)
                    if _outcome == "filled":
                        # 交易所说这单真成交了：回填成交与出场，
                        # 让它变成一条**有成交记录的已平仓**，而不是幽灵。
                        logger.warning(
                            "[挂单] %s 看着像幽灵成交，但交易所确认已成交"
                            "（%s）→ 回填成交记录，不按 CANCELLED 终结",
                            tid, _why)
                        try:
                            _px = float(getattr(th, "order_price", 0.0)
                                        or row.get("filled_price") or 0.0)
                            self.pending.set_fill(
                                tid, int(row.get("updated_ts")
                                         or time.time() * 1000), _px)
                            # ★★ PRICED-1（2026-12-03）：这里只知道**成交价**，
                            #   不知道**平仓价**。原来把成交价当平仓价写进
                            #   `exit_price`，等于给一笔已平仓的交易伪造了一个
                            #   "平在本价"的事实（net_r 记 0 看着像打平）。
                            #   现在 exit_price 写 0、priced=0，语义清楚：
                            #   「成交了、也平了，但平在什么价不知道」。
                            self.pending.set_exit(
                                tid, int(time.time() * 1000), 0.0, 0.0,
                                note="交易所确认已成交，平仓价未知：回填成交、"
                                     "未定价（净R记0）（2026-11-29 B-3 自愈）",
                                priced=False)
                        except Exception as e:          # noqa: BLE001
                            logger.warning("[挂单] %s 回填成交失败：%s", tid, e)
                        try:
                            self.db.log_risk(
                                "pending_phantom_was_real",
                                "%s: %s" % (tid, _why))
                        except Exception:
                            pass
                        _briefs.append("确认是真成交，已回填（非幽灵）")
                        continue
                    if _outcome != "phantom":
                        # 查不了 / 仍挂着 / 状态未知 → **不动**。
                        # 宁可让它多留一轮让人看见，也不要把真实成交
                        # 写成 CANCELLED（那是不可逆的留痕损伤）。
                        logger.warning(
                            "[挂单] %s 疑似幽灵成交，但无法确认（%s）→ 本轮不终结",
                            tid, _why)
                        continue
                    logger.warning(
                        "[挂单] %s 状态是 FILLED 但没有任何成交记录、"
                        "账本与交易所都空仓（%s）→ 判定为旧的幽灵成交，"
                        "按 CANCELLED 终结", tid, _why)
                    try:
                        self.db.log_risk(
                            "pending_phantom_filled",
                            "%s: filled_ts=0, filled_price=%r, 无仓无成交"
                            % (tid, row.get("filled_price")))
                    except Exception:
                        pass
                    _row = dict(row)
                    _row["state"] = "CANCELLED"
                    _row["note"] = ("判定为幽灵成交：无成交记录、"
                                    "账本与交易所均空仓（2026-11-24 修复）")
                    self.pending.upsert_thesis(_row)
                    _briefs.append("幽灵成交已按 CANCELLED 终结")
                    continue

                # ★★ 入场价已被穿过 → 先算「还安不安全」，再决定作废还是重定价。
                #
                #   三条形态原本都是「等价格**回到**这个位置再进」（限价/止损单），
                #   前提是价格还没到过那儿。可一旦状态机被冻住（见下面游标
                #   那段），计划会在 EXPECTED 里躺几十个小时 —— 期间价格早就
                #   穿过去了。
                #
                #   这时直接挂出去是什么后果，实测算得出来：
                #     本地 4 条预期挂单价 60221.10 / 60447.90 / 59892.90，
                #     而当时市价 59329.60 —— 多头限价挂在市价**上方**。
                #     限价买单一挂出**立刻按市价成交**，可止损还是按原计划
                #     算的 59289.77：离成交价只剩 0.07%，22 倍杠杆下等于
                #     开仓即爆仓。这不是「滑点」，是拿一个已经不存在的
                #     入场价在算风险。
                #
                #   ★★ 2026-12-01：第一版是**二值**判据（穿过了就作废），
                #     上线后实测反包K 5 条计划 4 条被这么扔掉，其中 3 条
                #     `next_index=0` 且零动作 —— 从没进过状态机。查下去发现
                #     反包K 的入场价是 `开盘 + 0.9×实体`，只比收盘低约 18 点
                #     （0.03%），而计划要到信号 K 收盘后**一个 5m 周期**才被采集，
                #     期间任何正常波动都穿过它。
                #
                #     但「穿过」不等于「危险」：以 12-01 那条算，
                #     现价 59713.80、止损 59508.1 → 实际止损距离 205.7 点
                #     = **0.345%**，远高于 0.200% 可行性下限，挂出去完全安全。
                #     二值判据把这种情况也判死，是拿「0.07% 那种灾难」的
                #     理由去否决「0.345% 这种正常」的单。
                #
                #   所以改成三段，判据仍然是**二值事实**（价格有没有穿过），
                #   只是穿过后再问一次「实际止损还有多宽」：
                #     · 没穿过                → 照旧推进（行为逐字不变）
                #     · 穿过 且 实际止损 ≥ 下限 → **重定价**：挂单价改成现价，
                #                                止盈按同一偏移跟着走，
                #                                止损**不动**（它是结构位，D6）
                #     · 穿过 且 实际止损 <  下限 → 照旧作废（原保护完整保留）
                #
                #   为什么重定价是安全的：仓位仍是 `风险U ÷ 止损%`，
                #   止损距离变小 → 名义略增，但**单笔风险恒等于配置值**。
                #   风险口径没变，变的只是「入场价」这个已经不存在的数。
                #
                #   方向复用 `triggers_when_price_falls`（全仓唯一来源），
                #   不在这里按 side/direction 另写一份。
                if (str(row.get("state") or "") == "EXPECTED"
                        and price > 0 and where_px > 0):
                    _crossed = (price < where_px) if th.triggers_when_price_falls \
                        else (price > where_px)
                    if _crossed:
                        _stop_px = float(getattr(th, "stop_price", 0.0) or 0.0)
                        _stop_dist = abs(price - _stop_px)
                        _stop_pct = (_stop_dist / price) if price > 0 else 0.0
                        _floor = float(POLICY_ENGULF_MARGIN_FLOOR_PCT)
                        # ★★ REPRICE-1（2026-12-03）：判定收进 `reprice_verdict()`
                        #   这个纯函数，**不再在这里手写几何**。
                        #
                        #   原来这里只有一个判据 `_stop_pct >= _floor`
                        #   （止损不能太窄），缺了另外两个方向：
                        #     · 止损不能太宽 —— 否则爆仓先于止损触发；
                        #     · 盈亏比不能崩 —— 实测被弄成 0.228（原 2.0）。
                        #   为什么会崩：本段注释上面那句「止损距离变小」的
                        #   论证只对**限价单**成立；反包是 STOP 单，
                        #   穿过后价格走远、止损原地不动 → 风险距离 8.8 倍。
                        #   详见 `reprice_verdict()` 的长注释。
                        # ★ 上限从**同一份参数**取（不是写死 1.6182）：
                        #   将来杠杆/保证金率变了，这个上限必须自动跟着变。
                        #   取不到就退回 0 = 不施加该条（保守方向：宁可重定价
                        #   也不静默作废，作废会丢掉整条计划）。
                        try:
                            _max_stop_pct = float(
                                getattr(self._pending_params(),
                                        "max_stop_pct", 0.0) or 0.0)
                        except Exception:
                            _max_stop_pct = 0.0
                        _rv = reprice_verdict(
                            float(getattr(th, "order_price", 0.0) or 0.0),
                            float(getattr(th, "stop_price", 0.0) or 0.0),
                            float(getattr(th, "target_price", 0.0) or 0.0),
                            float(price),
                            floor_pct=_floor,
                            max_stop_pct=_max_stop_pct)
                        _stop_pct = float(_rv["stop_pct"])
                        # ★ 影子记录：无论救回还是作废，都把「本来会怎样」
                        #   写进 risk_events，事后可以逐条复核这个判据到底
                        #   救回了什么货色。用户 2026-12-01：「把影子也接上」。
                        #   与影子模式（shadow=True 只记录不拦）不同 ——
                        #   这里是**真的会执行**，影子是并行的观察记录。
                        _shadow = (
                            "入场价 %.2f 已被穿过（现价 %.2f）；"
                            "实际止损距离 %.2f 点 = %.4f%%（下限 %.4f%%）；"
                            "盈亏比 %.3f → %.3f（下限 %.2f）；"
                            "形态 %s%s"
                            % (where_px, price, _stop_dist, _stop_pct * 100.0,
                               _floor * 100.0, float(_rv["rr_before"]),
                               float(_rv["rr_after"]), REPRICE_MIN_RR,
                               str(getattr(th, "kind", "")),
                               ("" if _rv["ok"] else "；作废理由：" + _rv["why"])))
                        if _rv["ok"]:
                            # ---- 重定价：能救就救 ----
                            import dataclasses as _dc
                            _old_th = th
                            th = _dc.replace(th, order_price=float(price),
                                             target_price=float(_rv["new_target"]))
                            where_px = float(price)
                            # 起点挪到当下（见 `_force_start` 的注释）：
                            # 不回放计划那根之后的历史，避免用现在的价
                            # 去安排过去的成交。
                            _force_start = max(0, len(b15) - 1) if b15 else 0
                            # 重定价之后几何必须仍然自洽（止损在挂单价
                            # 的正确一侧、止盈在另一侧）。不自洽说明价格已经
                            # 跑到止损另一边或穿过止盈 —— 那不是「回踩」，是
                            # 「setup 已经走完了」，只能作废。
                            try:
                                th.validate()
                            except Exception as _e:      # noqa: BLE001
                                th = _old_th
                                _stop_pct = 0.0
                                _force_start = None
                                _why_geo = str(_e)
                            else:
                                _why_geo = ""
                            if not _why_geo:
                                logger.warning(
                                    "[挂单] %s 入场价 %.2f 已被穿过（现价 %.2f），"
                                    "但实际止损仍有 %.3f%%（≥ 下限 %.3f%%）"
                                    "→ 重定价后照常挂单｜%s",
                                    tid, float(_old_th.order_price), price,
                                    _stop_pct * 100.0, _floor * 100.0,
                                    _shadow)
                                try:
                                    self.db.log_risk(
                                        "pending_entry_crossed_repriced",
                                        "%s: 挂单价 %.2f→%.2f，止盈跟随偏移 "
                                        "%.2f→%.2f，止损不动 %.2f（%s）"
                                        % (tid, float(_old_th.order_price),
                                           float(th.order_price),
                                           float(_old_th.target_price),
                                           float(th.target_price), _stop_px,
                                           _shadow))
                                except Exception:
                                    pass
                                _briefs.append(
                                    "%s 入场价已被穿过但止损仍宽 → 重定价挂单"
                                    % tid[:12])
                                # ★ 关键：**不 continue**，让它继续走完状态机
                                #   正常推进（落库、挂单、留痕都由原路径负责）。
                            else:
                                _stop_pct = 0.0     # 落到下面的作废分支
                        if _stop_pct < _floor:
                            logger.warning(
                                "[挂单] %s 入场价 %.2f 已被穿过（现价 %.2f）→ "
                                "「等价格回到这里」的前提不成立，计划作废｜%s"
                                "｜实际止损距离过窄，挂出去会拿一个不存在的"
                                "入场价在算风险", tid, where_px, price, _shadow)
                            try:
                                self.db.log_risk(
                                    "pending_entry_crossed_voided",
                                    "%s: 入场价 %.2f，现价 %.2f，"
                                    "实际止损只剩 %.3f%% < 下限 %.3f%%（%s）"
                                    % (tid, where_px, price,
                                       _stop_pct * 100.0, _floor * 100.0,
                                       _shadow))
                            except Exception:
                                pass
                            _row = dict(row)
                            _row["state"] = "CANCELLED"
                            _row["note"] = ("入场价已被穿过：计划那根之后价格"
                                            "已越过 %.2f，且实际止损只剩 "
                                            "%.3f%%（下限 %.3f%%），"
                                            "不再具备「等回踩」的前提"
                                            % (where_px, _stop_pct * 100.0,
                                               _floor * 100.0))
                            self.pending.upsert_thesis(_row)
                            _briefs.append(
                                "%s 入场价已被穿过 → 计划作废（止损过窄）"
                                % tid[:12])
                            continue

                # ★★ 首次推进：起点必须是这条 thesis 自己的那根计划 K。
                #
                #   `row["bar_ts"]` 在第一次 upsert 之前仍然是计划的那根
                #   （`_pending_harvest` 写的是 `pl.bar_ts`），推进过一次之后
                #   会被覆盖成当前 5m 的 ts —— 我们只用它在 next_index==0 时，
                #   所以这个「只在首步有效」的取值恰好是对的。
                #
                #   不能改成「让 bar_ts 永不更新」：action_id 是
                #   `thesis_id:bar_ts:kind`，bar_ts 一旦固定，不同步骤产出的
                #   同类动作 id 会撞，第二次会被幂等逻辑当成重放而丢掉。
                # ★★ 游标冻结修复（2026-11-25 交易域审查）。
                #
                #   `_pending_start_index` 在「计划那根还没进 15m 缓冲」时
                #   返回 `len(b15)` 当哨兵（见它自己的 docstring）。但历史上
                #   这个哨兵被**当成合法游标落了库**。而下面的 `if not next_index`
                #   只对 0 重算，于是下一轮直接拿 `start_at = len(b15)`：
                #
                #       range(len(b15), len(b15))  →  一根都不遍历
                #
                #   → 状态机**永久冻结**：既不挂单、也不过期，决策里还每 5 分钟
                #     复述一遍「N 条预期在管」。实测生产 4 条 EXPECTED 全部
                #     `next_index=400`（`feed.history` 的 deque maxlen 正好 400）、
                #     `armed_at_bar=None`、动作表零行 —— 就是冻在这里。
                #
                #   修法两件：
                #     1. 哨兵值不再落库（否则 0 与非 0 的语义就混了）；
                #     2. 已经落库的哨兵（下一句的重算能算进缓冲了）清回 0 重算。
                #
                # ★★★ CURSOR-1（2026-12-02）：上面那两件是**治标**。
                #
                #   真正的根在于「游标记的是第几根」，而第几根是会变的 ——
                #   `b15` 是 `deque(maxlen=400)`，每来一根新 K 整体左移，
                #   同一个事实（计划那根）的下标就小一格。生产实证（12-02
                #   同一条计划，每 5 分钟一轮）：
                #
                #       08:05 真实起点 399    08:10 真实起点 396
                #       08:15 真实起点 395 ……
                #
                #   而每轮落库的都是 400（= 缓冲长度）：写入方当它是「已经
                #   判到末尾」的合法终态，读取方当它是「哨兵泄漏」的脏数据
                #   清回 0 重扫 —— 两块补丁互相打，于是每 5 分钟一条
                #   WARNING，然后从计划那根重扫一遍。
                #
                #   危害不只是噪声：漂移期间**中间那几根从来没被走到**
                #   （399→395 之间跳过了 3 根），而本模块开篇的不变量就是
                #   「跳过一根比重复一根危险得多」。
                #
                #   同表的 `armed_at_bar` 早已因为完全相同的理由改成时间戳
                #   （`armed_at_sub_ts` / `armed_bar_ts`），游标是漏项。
                #
                #   ★ 现在的读法（见 `_resolve_pending_cursor`）：
                #     · `next_bar_ts > 0`（新行）→ 用 `bisect_right` 现算
                #       「第一根严格晚于已判过那根」的下标。这是**唯一**
                #       语义，不再有「哨兵」这回事：判到末尾时算出来的
                #       下标就等于 `len(b15)`，那是**合法**的「本轮没新 K」。
                #     · `next_bar_ts == 0`（老行）→ 退回按计划时间戳定位 +
                #       上面那套自愈。老行第一次步进就会写上真实时间戳，
                #       自然迁移。
                _cur = self._resolve_pending_cursor(b15, prog, _plan_ts)
                _ni = _cur["next_index"]
                #: 落库时要写的游标。None = 用状态机返回的 newp；
                #: 数字 = 「计划那根还没进缓冲」，本轮空转且**不许前移游标**。
                _persist_next = _cur["persist_next"]
                #: 落库时要写的「已判过那根」时间戳。None = 由 `_next_index` 反推。
                _persist_bar_ts = _cur["persist_bar_ts"]
                if _cur["lost_ts"] > 0:
                    # 已判过那根已经掉出缓冲（进程停机超过 400×15m≈4 天）。
                    # 中间那些 K **从没被判过**，而它们已经不在了 ——
                    # 既不能重放（11-24：拿 4 天前的结论平今天的真实持仓），
                    # 也不能假装判过（那就是静默跳根）。本轮空转 + 留痕。
                    logger.error(
                        "[挂单] %s 的游标时间戳 %d 早于行情缓冲最早一根 %d"
                        "→ 中间有 K 从未被判过，拒绝从历史重放，本轮跳过该 thesis",
                        tid, _cur["lost_ts"], _cur["buffer_oldest"])
                    try:
                        self.db.log_risk(
                            "pending_cursor_lost",
                            ("%s: next_bar_ts=%d 早于缓冲最早 %d，"
                             "中间有 K 从未被判过" %
                             (tid, _cur["lost_ts"],
                              _cur["buffer_oldest"]))[:300])
                    except Exception:                   # noqa: BLE001
                        pass
                if _cur["healed"]:
                    logger.warning(
                        "[挂单] %s 游标卡在 %d（=缓冲长度 %d），哨兵值被误落库 → "
                        "清回重算（真实起点 %d）", tid, _cur["stale_index"],
                        _cur["buffer_len"], _cur["next_index"])
                prog = dict(prog)
                prog["next_index"] = _ni
                if _force_start is not None:
                    # 重定价：从当下这一根开始，绝不回放计划那根之后的历史。
                    prog = dict(prog)
                    prog["next_index"] = int(_force_start)
                res, newp = _T.step(th, b15, book, progress=prog,
                                    entry_bars=b5, kbar=kbar_view,
                                    # ★★ FREEZE-1 收尾（2026-11-26）：
                                    #   优先用**落库的精确锚点**（状态机当初
                                    #   亲眼看到成交那根），推断只做兜底。
                                    #
                                    #   以前这里无条件传推断值 —— 而
                                    #   `step()` 里 `if not kw.get(...)` 让
                                    #   kw 压过 `p`，于是「精确值」永远
                                    #   赢不了「猜测值」，补了列也白补。
                                    #   现在 0 值（未成交/老行）才退回推断。
                                    fill_bar_ts=(int(prog.get("fill_bar_ts") or 0)
                                                 or self._pending_fill_bar_ts(tid)),
                                    # ★★ T266：「15m回调通道多」每根 15m 收盘
                                    #   要按新通道重算挂单价 → 状态机需要一个
                                    #   「取某根 15m 收盘时的通道三值」的回调。
                                    #
                                    #   ★ 惰性：只有状态机真的用到时才现算，
                                    #     别的形态一次都不算 —— 这条策略之外的
                                    #     行为逐位不变。
                                    chan_band=_chan_band_lazy)
            except Exception as e:
                logger.error("[挂单] 推进 %s 失败：%s", tid, e, exc_info=True)
                self.db.log_risk("pending_step_error", "%s: %s" % (tid, str(e)[:200]))
                continue

            placed = []
            failed_place = False
            suppressed = False
            # ★★ T223（2026-12-12）：note 列要写「**为什么**」，不是「做了什么」。
            #
            #   原来 note 只有 `",".join(placed)` —— 即本轮执行了哪些动作。
            #   生产实测 76 条作废里有 19 条（25%）的 note 只剩 `cancel` 或
            #   空串，于是「这批作废对不对」事后无法回答：原因被同一轮的
            #   流水覆盖了。而原因其实**就在手上** —— 状态机的
            #   `Action.reason`（thesis_expired / ema_cross / ...），以及
            #   挂单失败时路由层给出的 `blocked`。
            #
            #   所以：动作执行成功 → 记 `kind:reason`；挂单失败 → 记
            #   `place_failed: <路由层原因>`。两者都没有时才退回旧口径。
            _note_reasons = []
            _place_err = ""
            # ★ BUS-B：这条预期的挂单被**哪道闸**拦住、理由是什么。
            #   空串 = 没被拦（要么挂了、要么压根没到挂单那一步）。
            blocked = ""
            # ★ MGN-3：本轮算出的手数（只有真走到仓位闸才有）。每条预期重置。
            #   不重置的话，上一条的手数会被写进这一条的决策文案 ——
            #   与 F9 记录的 `_last_route` 串台是同一个坑。
            _placed_qty = 0.0
            # ★★★ 2026-12-01：本批里已经注定要终止 → 不许再挂单。
            #
            #   生产实证（17:05:08，同一批 actions 里 place_order + cancel，
            #   两条 bar_ts 都是 17:00、间隔 1 秒）：
            #     · 为了这张单，系统**撤掉了用户的手工单**（名义≈4626U）
            #     · 改了杠杆（→22 倍）
            #     · 挂出 BUY 0.032 @ 60474（NEW）
            #     · 1 秒后自己把它撤掉（thesis_expired）
            #
            #   净效果：白撤用户一张单、白改一次杠杆、白挂一次单。
            #   根因是「积压的 bar 被一次性重放」时，机器在同一批里吐出
            #   「挂单」和「这条预期已经过期」两个互相矛盾的动作，
            #   而引擎按顺序照做。
            #
            #   判据只认**终止性**的 cancel：`state_after` 是终态/过期/撤销。
            #   重定价那种 cancel（state_after 回到 ARMED）**不能**跳过 ——
            #   它的语义是「撤旧单、按新价重挂」，恰恰需要后面的 place_order。
            #
            #   ★★ 只滤掉 place_order，**不能 break**：
            #     `break` 会把同批那条 terminate 的 cancel 一起吞掉，于是
            #     这条预期永远终止不了 —— 下一根又产生同样的两个动作，
            #     变成「每轮都跳过、每轮都不终止」的新循环。
            #     cancel 不需要「单在交易所上存在」这个前提（没有单可撤
            #     本身就是它的正常结果），所以它照常执行。
            #     其余动作（close 之类）**确实**以「有仓」为前提，遇到就 break，
            #     沿用 §11-24 那条「单没挂出去就别执行后续动作」的纪律。
            _batch_terminal = _batch_has_terminal_cancel(res.actions)
            # ★ 为什么不用 `failed_place` 记「跳过挂单」：
            #   `failed_place` 在下游会把 `_p_state` 重写成 EXPECTED（挂单失败
            #   = 什么都没做成，下一轮重来）。可本批里 cancel **会**执行成功，
            #   它写下的 EXPIRED/终态才是对的 —— 用 failed_place 会把它盖掉，
            #   于是「跳过挂单」反而让这条预期永远终止不了，绕回同一个死循环。
            _skipped_place = False
            for act in res.actions:
                # ★ 本批已注定终止 → 不挂单（见上面 `_batch_terminal` 的说明）。
                if (_batch_terminal
                        and str(getattr(act, "kind", "") or "") == "place_order"):
                    _skipped_place = True
                    blocked = "本批含终止动作（预期已过期/撤销），不挂注定要撤的单"
                    logger.warning(
                        "[挂单] %s 本批已注定终止（%s）→ 跳过 place_order，"
                        "不做无用挂单（也不为它撤人工单/改杠杆）",
                        tid, blocked)
                    try:
                        self.db.log_risk(
                            "pending_place_skipped_terminal",
                            "%s: %s" % (tid, blocked))
                    except Exception:            # noqa: BLE001
                        pass
                    continue
                # ★ 跳过了挂单，却还要执行「以有仓为前提」的动作 → 停手。
                if (_batch_terminal and _skipped_place
                        and str(getattr(act, "kind", "") or "") != "cancel"):
                    logger.warning(
                        "[挂单] %s 本批动作 %r 以「该挂单存在」为前提，"
                        "而挂单已跳过 → 丢弃本批剩余动作", tid, act.kind)
                    break
                # ★ 有接管来的人工仓时：**只压住 place_order 这一个动作**，
                #   其它动作（成交落账、出场）照常执行 —— 用户 2026-11-24：
                #   「系统决策跟下不下单没一点关系」，而已挂在交易所的系统单
                #   成交属于加仓，必须执行。
                #
                #   ★ T210（2026-12-09）：正常情况下**根本走不到这里** ——
                #   有人工仓时，计划在迭代入口就被作废并 `continue` 了
                #   （见 `_close_pending_by_adopted`）。留这段是给那两种
                #   **不能**作废的例外兜底：计划已有成交/持仓事实（还要管出场），
                #   或者 ARMED 的撤单没成功（可能已成交）。这两种情况下宁可
                #   这一根不下单，也不能把状态改坏。
                if _adopted and str(getattr(act, "kind", "") or "") == "place_order":
                    suppressed = True
                    logger.warning(
                        "[挂单] %s 决策为【应挂单】但存在接管的人工仓 → 本根不下单"
                        "（例外兜底：这条计划有成交/持仓事实或撤单未成功，"
                        "不能作废，先压住下单、交给状态机收口）", tid)
                    # ★ T210（2026-12-09）：**「结束计划」那一步已经移到迭代入口**
                    #   （`_close_pending_by_adopted`，调用点在 `_step_pending`
                    #   的 `for row in rows:` 最前面）。
                    #
                    #   原来把它写在这里，条件是本轮吐出了 place_order ——
                    #   于是「本轮没吐挂单动作」的那一轮永远结束不了计划。
                    #   生产实证：`突破左侧阻力回撤挂单|up|1796802300000
                    #   |48077.3000` 至今 state=EXPECTED，
                    #   `pending_closed_by_adopted` 计数 **0**。
                    #
                    #   能走到这里说明这条计划**不该**被作废（它已经有成交/
                    #   持仓事实，或者 ARMED 的撤单没成功）—— 那就只压住这一次
                    #   下单，**不改状态**，交给状态机把成交落账/出场做完。
                    # ★ 这里**不写**决策行：`_log_decision` 按 bar_time 去重，
                    #   在循环里写会把本根的汇总行顶掉（只留下第一条被压制的计划）。
                    #   压制详情统一由循环外的汇总写入，且每条计划单独列明
                    #   挂单价/止损/数量 —— 那才是回溯时要看的东西。
                    #
                    # ★★ 必须 `break` 而不是 `continue`：同一批 actions 里
                    #   排在 place_order 后面的成交/出场动作**全部以「这张单存在」
                    #   为前提**。单没挂出去还去执行它们，等于拿一个不存在的仓位
                    #   下单 —— 11-24 那 15 条幽灵动作正是这么来的
                    #   （状态机从 K 线推出 FILLED，再推出 close，交易所那头没单）。
                    #   宁可这一轮什么都不做，下一根重新推导。
                    logger.warning(
                        "[挂单] %s 丢弃本批剩余的 %d 个动作（它们都以该挂单存在为前提）",
                        tid, len(res.actions) - len(placed) - 1)
                    break
                done = await self._apply_pending_action(act, th, ts)
                if done:
                    placed.append(act.kind)
                    # ★ T223：动作带的原因进 note（如 `cancel:thesis_expired`）。
                    _ar = str(getattr(act, "reason", "") or "")
                    if _ar:
                        _note_reasons.append("%s:%s" % (str(act.kind), _ar))
                elif str(getattr(act, "kind", "") or "") == "place_order":
                    failed_place = True
                    # ★ BUS-B：把路由层的拒绝原因取出来（哪道闸 + 为什么）。
                    #   以前这里只知道"没挂成"，于是决策行只能写"等触发"，
                    #   而真正的原因（安全闸/仓位不可行/交易所拒单）只进了
                    #   risk_events —— 决策流上看不见，用户就被误导了。
                    _r = getattr(self, "_last_route", None)
                    if _r is not None and not _r.placed:
                        blocked = str(getattr(_r, "rejection", "") or "")
                    if not blocked:
                        blocked = "挂单未成功（路由层未给出原因，查 risk_events）"
                    # ★ T223：失败原因落进 note，别只写一个 `place_failed`。
                    _place_err = blocked
                    # ★ MGN-3：手数记在路由过程上（与 `_last_route` 同源、同时清空），
                    #   决策文案才能写出「本应挂多少」。取不到就是 0，文案不写手数。
                    _placed_qty = float(getattr(self, "_last_route_qty", 0.0) or 0.0)
                    # ★★ 挂单没成 → 本批**后续动作一律不做**。
                    #
                    #   同一批 actions 里 place_order 后面的成交/出场动作，
                    #   全部都以「这张单存在」为前提。单没挂出去还去执行它们，
                    #   等于拿一个不存在的仓位下单 —— 这正是事故的形态：
                    #   交易所没单，状态机却推出 FILLED 再推出 close。
                    #   宁可这一轮什么都不做（状态退回 EXPECTED、下一根重来）。
                    logger.warning(
                        "[挂单] %s 挂单未成功 → 丢弃本批剩余的 %d 个动作",
                        tid, len(res.actions) - len(placed) - 1)
                    break

            # ★★★ T189 接线（2026-12-08）：挂单**未成交** → 按交易所上那张单的
            #     **实际价**决定要不要撤旧挂新（三引线抬价落地）。
            #
            # ★ 为什么放在动作循环**之后**：本批若已经成交 / 已过期撤单 /
            #   刚刚挂单，那件事必须优先，抬价不许和它们抢同一根 K。
            #   （刚 arming 的那一根 `want_price` 恰好等于挂单价，撤挂也没有意义。）
            #
            # ★ 为什么要求「**原状态**已经是 ARMED」：只有那种情况交易所上才
            #   **应该**已经有一张单。EXPECTED → ARMED 的那一根由本批的
            #   `place_order` 负责，抬价在这里插一脚会重复下单。
            #
            # ★ 为什么用 `getattr`：`_step_pending` 的大量测试用
            #   `SimpleNamespace` 冒充引擎（见 `_st_for_step_pending`），
            #   那些桩没有这个方法。用 getattr 让「桩上没有」= 「这条特性不生效」，
            #   而不是把它们全弄红。
            _chase_fn = getattr(self, "_pending_chase_reprice", None)
            _want_px = float(getattr(res, "want_price", 0.0) or 0.0)
            if (_chase_fn is not None and _want_px > 0
                    and not placed and not failed_place and not suppressed
                    and not _batch_terminal
                    and str(newp.get("state") or "") == _T.ARMED
                    and str(row.get("state") or "") == _T.ARMED):
                try:
                    if await _chase_fn(tid, th, _want_px, ts, _chase_cache):
                        # 记进 `placed`：落库的 note 列要能看出「这一根重挂过」，
                        # 否则事后翻库只看到「什么都没做」。
                        #
                        # ★★ T266：chan_pb 走的是**同一条**实现，但归因不能混 ——
                        #   事后翻 note 必须能分出「三引线抬价」和「通道重算」
                        #   （两者的时钟一个是 5m 根数、一个是 15m 收盘）。
                        placed.append("chan_reprice" if _T.is_chan_pb(th)
                                      else "chase_reprice")
                except Exception as e:                # noqa: BLE001
                    # ★ 抬价失败不许冒到外面把整轮推进搞崩：那会连带吞掉
                    #   本轮的成交落账/出场判决（外面的 except 只记一条 ERROR）。
                    logger.error("[挂单] %s 抬价（撤旧挂新）失败：%s", tid, e,
                                 exc_info=True)
                    try:
                        self.db.log_risk("pending_chase_error",
                                         "%s: %s" % (tid, str(e)[:200]))
                    except Exception:                 # noqa: BLE001
                        pass

            # ★★ 挂单没成功 → 状态**退回 EXPECTED**，绝不落成 ARMED。
            #
            #   状态机判成交只看 K 线（`_fill_condition` 比对挂单价），
            #   它不会去问交易所「我那张单还在吗」。所以只要状态是 ARMED，
            #   后面就会照着价格走出 FILLED → 出场动作 —— 而交易所那头
            #   从来没有这张单（2026-11-24：15 条 thesis 全是这种幽灵动作）。
            #
            #   退回 EXPECTED 而不是 CANCELLED：这类失败（安全闸、仓位不可行、
            #   交易所拒单）大多是**可恢复**的，下一根重新 claim + 重挂
            #   才是原本的设计意图（「挂单，容忍5/6/7……直到成交或撤单」）。
            #   坏消息不静默：仍然打 WARNING + risk 事件（在 _pending_place 里）。
            _p_state = newp["state"]
            _p_armed = newp.get("armed_at_bar")
            _p_armed_sub = newp.get("armed_at_sub_ts")
            # ★★ FREEZE-1：粗周期时间戳锚点。不落这一列，重启后
            #   `armed_at_sub_ts` 依然是 None（粗粒度分支本来就不设它），
            #   守卫退回下标判据 → 该下标恒等于缓冲末尾 → 永久冻结。
            _p_armed_ts = newp.get("armed_bar_ts")
            # ★★ FREEZE-1 收尾（2026-11-26）：EXIT-1 的精确锚点。
            #   状态机「亲眼看到成交」那一轮会给出**精确**的
            #   `fill_bar_ts`；以前这里从不落库，下一轮 `progress_of()`
            #   也交不回来，于是每轮都退回按 `pos.entry_ts` 推断
            #   （晚一根 → 「收盘跌破」用下一根的收盘判，静默分叉）。
            _p_fill_ts = newp.get("fill_bar_ts")
            _p_ref = newp.get("armed_ref_close")
            # ★★ 诊断埋点：arming 到底走的是哪条分支（2026-11-25）。
            #
            #   两条 arming 分支只有一条会设 `armed_at_sub_ts`：
            #     子根分支（thesis.py 1200）设 = 那个 5m 根的 ts
            #     粗粒度分支（thesis.py 1362）**不设**
            #   代码里对 None 有显式兜底（退回 `armed_at_bar` 索引判据），
            #   所以「生产库 28 行全是 NULL」有两种可能，而这两种在库里
            #   长得一模一样：
            #     (a) 一直走粗粒度分支 → 正常，这列是没用上的兜底
            #     (b) 子根分支设了但没落库 → 真缺陷，索引锚点会漂
            #   不埋这个点就永远分不清；埋一次新 arming 就有答案。
            #
            #   ★ 只记**原始事实**、不下结论：我最初想让它自己判
            #     「桶内有几根 5m 子根 → 粗粒度/缺陷」，但那条判据自己
            #     没通过验证（构造场景跑出来判据不可分）。一个没验过的
            #     判据比没有判据更坏 —— 它会把结论伪装成证据。
            #     所以这里只落：armed_at_bar、本轮 15m 的 ts、本轮 5m 缓冲
            #     的条数与首尾 ts。够人一眼看出走的是哪条路。
            # ★★★ 2026-12-01 收尾：答案出来了，埋点不再当告警用。
            #
            #   生产实测（62 条记录，11-26 09:45 ~ 12-01 16:55）：
            #     · b5 缓冲 2 ~ 92 根不等，`armed_at_bar` 恒为 399
            #       （= 15m 缓冲末尾）→ 走的是**粗粒度分支**
            #     · `pending_freeze_anchor_missing` 全库 **0 条**
            #     · 三条锚点全缺的 41 行**全是终态**，不会再被推进
            #   即上文那个 (a)：一直走粗粒度分支，`armed_at_sub_ts` 恒 NULL
            #   是这条分支的**设计特征**，不是缺陷。
            #
            #   于是露出一个真问题：这条判据每轮都成立，而它记的是
            #   `logger.warning` + 一条 risk 事件 ——
            #   一个**完全正常**的路径被报成了风险。实测后果：
            #     · 硬停期间每 5 分钟刷一条（12-01 16:20~16:55 同一个
            #       thesis 连刷 5 条，只是每个 tick 重试 arming 一次）
            #     · risk_events 里混进 62 条诊断噪声，真风险被挡在后面
            #     · 名字 `without_sub_anchor` 读起来就是「缺了锚点 = 有缺陷」
            #       —— 接手的人会顺着这个错名字往缺陷方向查（我自己就中过）
            #   这正是本项目反复付代价的那条：「一个正常状态被报成告警 →
            #   人学会无视」。
            #
            #   所以这里只留**一条 debug 痕迹**，风险事件交给下面已有的
            #   `pending_freeze_anchor_missing`（engine.py 落库之后那段）——
            #   那才是真危险：状态机在「两条时间戳锚点都缺、只能退回会漂的
            #   下标判据」时置 `res.freeze_anchor_missing`，error 级 + 独立
            #   事件名，说清「可能永久停在 ARMED、出场闸全部不工作」。
            #   ★ 埋点里**不再**自己写一份风险事件：同一个概念两处计算，
            #     迟早两处漂开；而且这条判据在正常路径上每轮都成立，
            #     写进 risk_events 就是纯噪声（生产实测 62 条，
            #     其中没有一条对应过真实的冻结）。
            if (str(_p_state) == _T.ARMED and _p_armed_sub is None
                    and str(row.get("state") or "") != _T.ARMED):
                try:
                    _b5n = len(b5 or ())
                    _b5s = _b5e = None
                    if _b5n:
                        def _bts(_b):
                            return int(getattr(_b, "open_time", 0)
                                       or getattr(_b, "ts", 0) or 0)
                        _b5s, _b5e = _bts(b5[0]), _bts(b5[-1])
                    # 走的是粗粒度分支（子根分支会设 sub_ts）。
                    # 把三条锚点原样记下来，够一眼看出判据有没有退化。
                    logger.debug(
                        "[挂单] %s 粗粒度 arming：armed_bar_ts=%s "
                        "armed_at_bar=%s 本轮 15m ts=%s｜5m 缓冲 %d 根"
                        " [%s .. %s]",
                        tid, _p_armed_ts, _p_armed, ts, _b5n, _b5s, _b5e)
                except Exception:                    # noqa: BLE001
                    pass
            # ★★ 自相矛盾终态拦截（2026-11-25 真钱事故）。
            #
            #   `CLOSED_TP/SL/THESIS` 的前提是「有一笔仓被平掉了」。
            #   而引擎的仓位事实（`self.pos`）才是唯一口径 ——
            #   状态机只从 K 线推演，它不知道单到底有没有挂出去、有没有成交。
            #
            #   实测：14:50 挂单成功、14:55 推出 CLOSED_TP，而交易所
            #   executed_qty=0、self.pos 为空。落成终态之后就不会再有
            #   任何一轮来管这张单，于是它变成孤儿。
            #
            #   所以：没有仓位事实就不许进 CLOSED_*。退回 ARMED 让下一轮
            #   继续用「挂单之后的 K」判成交（配合 thesis.py 的
            #   `i > armed_at_bar` 守卫），并留一条风险事件说明这次拦截。
            # ★★★ FREEZE-1 尾修（2026-11-26，部署后第一分钟就撞上）：
            #   「`self.pos` 为空」这一个条件**不足以**判定自相矛盾 ——
            #   因为**本轮刚刚把仓平掉时它也会是空的**
            #   （`_pending_close` 末尾 `self.pos = None`）。
            #
            #   生产实证：解冻后第一轮就正确判出成交、并按
            #   `observation_reject` 真实平仓（BUY 0.01 @ 60484.3，净 +3.54U），
            #   然后这道闸看到空仓 → 把**合法终态**判成撒谎 → 回滚成 ARMED。
            #   后果不是「多跑一轮」：仓位已经没了却回到 ARMED，
            #   下一轮会把同一根历史 K 再判成成交，再发一次 BUY 0.01 ——
            #   在空仓上那就是**反手开多**。
            #
            #   正确判据：本轮真的执行过 `close`（`placed` 里出现 "close"）
            #   就说明仓位是被**我们**合法平掉的，终态成立。
            _closed_now = "close" in placed
            # ★★★ 2026-12-09：回退判据抽成 `_should_roll_back_terminal`
            #   （见该函数的注释）。核心一条：**这一行已经有 filled_ts /
            #   exit_ts 时绝不许回退到 ARMED** —— 有事实的行退回"等成交"
            #   会让平仓重试永不终止（生产界面「尝试 1/12」），
            #   同一笔已成交的单还会被重新挂出去。
            _roll_back = _should_roll_back_terminal(
                _p_state, row, (self.pos or {}).get("qty"), _closed_now,
                (_T.CLOSED_TP, _T.CLOSED_SL, _T.CLOSED_THESIS))
            if (str(_p_state) in (_T.CLOSED_TP, _T.CLOSED_SL,
                                 _T.CLOSED_THESIS)
                    and not float((self.pos or {}).get("qty") or 0.0)
                    and not _closed_now):
                if _roll_back:
                    logger.error(
                        "[挂单] %s 状态机推出终态 %s，但引擎没有对应的仓位事实"
                        " → 拦截（不落终态，退回 ARMED 重新判）",
                        tid, _p_state)
                    self.db.log_risk(
                        "pending_terminal_without_position",
                        "%s: 状态机给出 %s，但 self.pos 为空" % (tid, _p_state))
                    _p_state = _T.ARMED
                else:
                    logger.error(
                        "[挂单] %s 状态机推出终态 %s，但 self.pos 为空"
                        "（filled_ts=%s exit_ts=%s）→ **不回退 ARMED**："
                        "这一行已有成交/平仓事实，回退会让平仓重试永不终止",
                        tid, _p_state, row.get("filled_ts"),
                        row.get("exit_ts"))
                    self.db.log_risk(
                        "pending_terminal_kept_with_fact",
                        "%s: 状态机给出 %s，self.pos 为空，但有成交/平仓事实"
                        "（filled_ts=%s exit_ts=%s）→ 保持终态"
                        % (tid, _p_state, row.get("filled_ts"),
                           row.get("exit_ts")))
            if failed_place:
                _p_state = _T.EXPECTED
                _p_armed = None
                _p_armed_sub = None
                _p_armed_ts = None
                _p_ref = None
                logger.warning(
                    "[挂单] %s 本根未成功挂出 → 状态退回 EXPECTED（不判成交、不平仓）",
                    tid)
            elif suppressed:
                # ★★ OWN-1 第二半（2026-11-25 生产事故）：
                #   「被人工仓压住」这个判断的前提是『这笔仓不是我的』。
                #   而压制只该压**新挂单**，绝不该压**已经发生的成交**。
                #
                #   生产实测：21:35:06 对账把这笔成交判成人工仓 →
                #   21:35:07 状态机本根判出 FILLED，却在这里被压回 EXPECTED，
                #   于是 `_pending_book_fill` 永远不会被调用（它在下面按
                #   `newp["state"] == FILLED` 触发）。结果是：
                #   这笔仓永久留在"人工仓"名下、状态永久停在 ARMED。
                #
                #   所以压制之前先问一句交易所：我这张单到底成交了没有？
                #   成交了就说明那个"人工仓"里有我的一份 —— 不能压。
                _mine = 0.0
                try:
                    _mine = float(
                        await pending_own_filled_qty(
                            self.ex, tid,
                            truth=getattr(self, "_order_truth_status", None)) or 0.0)
                except Exception as e:                # noqa: BLE001
                    logger.warning("[挂单] %s 压制前查成交失败（按原逻辑压制）：%s",
                                   tid, e)
                if _mine > 0:
                    logger.warning(
                        "[挂单] %s 虽有人工仓，但交易所显示我方单已成交 %.6f "
                        "→ 不压制（这笔量属于我方，必须推进到 FILLED 并落账）",
                        tid, _mine)
                    try:
                        self.db.log_risk(
                            "pending_suppress_overridden",
                            "%s: 我方已成交 %.6f，撤销人工仓压制" % (tid, _mine))
                    except Exception:
                        pass
                    # 把这段量从人工仓里要回来（否则同一份量记两次）
                    self._claim_back_from_adopted(_mine, tid)
                    suppressed = False
                else:
                    _p_state = _T.EXPECTED
                    _p_armed = None
                    _p_armed_sub = None
                    _p_armed_ts = None
                    _p_ref = None

            # ★ 动作落地之后才前移游标（不变量 2）
            #   `_persist_next` 非 None = 计划那根还没进缓冲、本轮空转：
            #   此时**绝不能**把 `len(b15)` 这个哨兵写进库（写进去就永久冻结）。
            #
            # ★★ 成交那一刻必须落账 —— 而且必须**在落库之前**做完。
            #
            #   2026-12-01：原位置在 `upsert_thesis` 之后，于是
            #   「落账失败 → 撤回成交信念」这件事写得再对也进不了库
            #   （库已经被写过了）。落账的结论（有没有落成、是不是幽灵）
            #   本身就是**要落库的状态**的一部分，必须在落库之前定下来。
            #   移到这里的另一个作用：`self.pos` 在落库前后完全一致
            #   （终态闸已在上面跑完，判据不受影响）。
            #
            #   2026-11-20 实测：自检单 10:05:06 成交，什么都没写库；
            #   10:09:30 周期对账发现「数据库 +0.000000(空仓)，交易所 +0.005000」，
            #   按 §13.2 判成**人工仓接管** → 止损被换成 25% 兜底、止盈清零、
            #   且「接管仓不判策略出场」。于是挂单策略的每一笔真实成交，
            #   5 分钟后都会变成一笔不受策略保护的裸仓。
            #
            # ★★★ 2026-12-01 三处补强（生产事故：同一笔成交记了两次账）：
            #
            #   (1) **幂等闸** `not prog.get("filled_ts")`：
            #       这条 guard 原来只防「状态没变」，可状态会被引擎自己
            #       回滚（终态闸 → ARMED、failed_place → EXPECTED），
            #       于是「刚进入 FILLED」这个条件对**同一笔成交**反复成立。
            #       生产实证：`上涨三引线假突破限价单|down|…|59640` 在
            #       10:11:45 和 10:15:05 各落了一次账（两份 trade 字段全同），
            #       本地 −0.04 / 交易所 −0.02 → 触发硬停 → 挡住全天开仓
            #       → 才有后面那条每 10 分钟一次的死循环。
            #       `set_fill()` 成功就写 `filled_ts`，它就是「落过账」的
            #       持久化证据，用它当幂等键。
            #   (2) **落账失败要撤信念**（F2）：`_pending_book_fill` 现在
            #       返回三态。交易所证明这单根本没成交 → 把 `fill_bar_ts`
            #       一起清掉、状态退回 EXPECTED。以前只记一条风险就 return，
            #       信念留在库里，下一轮又拿它判一次成交。
            #   (3) **锚点只认事实**（F3）：`fill_bar_ts` 的来源是状态机的
            #       推断，不是成交事实。没落成账就不许落库（见下面的 clamp）。
            _booked_now = False
            if _should_book_fill(newp["state"], prog):
                _book = await self._pending_book_fill(th)
                # ★ 2026-12-09（T202）："already" 也算「有成交事实」——
                #   那条 thesis 的成交早被认领过（filled_ts 已按账本补上），
                #   锚点是有事实支撑的。把它当成没落账会把 fill_bar_ts
                #   清成 0，反而毁掉 EXIT-1 的精确锚点。
                _booked_now = _book in ("booked", "already")
                if _book == "phantom":
                    # 交易所确认这张单从未成交/从未存在 → 成交是推出来的，
                    # 把信念和状态一起撤回，别让它下一轮再判一次。
                    logger.warning(
                        "[挂单] %s 交易所证明这笔「成交」不存在 → 撤回成交信念"
                        "（清 fill_bar_ts、状态退回 EXPECTED），下一轮重新挂",
                        tid)
                    _p_fill_ts = 0
                    _p_state = _T.EXPECTED
                    _p_armed = None
                    _p_armed_sub = None
                    _p_armed_ts = None
                    _p_ref = None
                    newp = dict(newp)
                    newp["state"] = _T.EXPECTED

            # ★★★ F3（2026-12-01）：`fill_bar_ts` 只在**有事实支撑**时才落库。
            #
            #   它的值来自状态机（`res.fill_bar_ts`）—— 那是**推断**：
            #   「K 线跌穿了挂单价，所以成交了」。可状态机不知道单子到底
            #   有没有挂出去（15m反包K 那条：25 次下单全被硬停拦住，
            #   它照样判了成交，还把这个锚点写进库，然后每轮拿它
            #   重新判一次成交 —— 死循环就是这么来的）。
            #
            #   注释原来写「它是成交事实，不是 arming 游标，所以不复位」。
            #   前半句是错的：**它本来是推断**。事实由 `_pending_book_fill`
            #   落账时写（`set_fill` → `filled_ts`）。
            #
            #   现在的口径：
            #     · 本轮刚落账成功            → 可信
            #     · 以前落过账（filled_ts>0） → 沿用（保住 EXIT-1 的精确锚点）
            #     · 我方仓位正由这条预期持有   → 沿用
            #     · 其余一律写 0（没有事实就别留锚点）
            _anchor_in = _p_fill_ts
            _p_fill_ts = _trusted_fill_anchor(
                tid, _anchor_in, _booked_now, prog,
                getattr(self, "pos", None))
            if _anchor_in and not _p_fill_ts:
                logger.warning(
                    "[挂单] %s 状态机给出成交锚点 %s，但没有任何成交事实"
                    "（未落账）→ 不写库：它就是「幽灵成交」的燃料",
                    tid, _anchor_in)
                try:
                    self.db.log_risk(
                        "pending_fill_anchor_without_fact",
                        "%s: fill_bar_ts=%s filled_ts=%s pos=%s"
                        % (tid, _anchor_in, prog.get("filled_ts"),
                           bool(getattr(self, "pos", None))))
                except Exception:                # noqa: BLE001
                    pass
                _p_fill_ts = 0

            # ★★ T223（2026-12-12）：note 的取值口径 —— 原因优先，流水兜底
            #   （判据只写在 `pending_note_text` 一处，这里不许再抄一份）。
            _note_text = pending_note_text(
                placed, failed_place, _note_reasons, _place_err)

            _next_index = newp["next_index"] if _persist_next is None \
                else int(_persist_next)
            # ★ CURSOR-1（2026-12-02）：游标时间戳 = 「已判过的最后一根」。
            #   口径见 `_pending_cursor_ts` 的 docstring（差一 = 跳过一根）。
            _next_bar_ts = self._pending_cursor_ts(
                b15, _next_index, _persist_bar_ts)
            try:
                self.pending.upsert_thesis(_PTS.row_of(
                    th, state=_p_state, next_index=_next_index,
                    next_bar_ts=_next_bar_ts,
                    armed_at_bar=_p_armed,
                    armed_at_sub_ts=_p_armed_sub,
                    armed_bar_ts=_p_armed_ts,
                    # ★ 成交锚点：**只在有事实支撑时**非零（见上面 F3 的说明）。
                    #   这里原来写着「不复位、它是成交事实」—— 那句话把
                    #   推断当成了事实，正是死循环的燃料。
                    fill_bar_ts=_p_fill_ts,
                    armed_ref_close=_p_ref,
                    # ★★ T266：「15m回调通道多」的三条运行时状态**必须落库**，
                    #   而且必须写**本轮算出来的**（newp），不能从 th 上读 ——
                    #   th 是上一轮重建出来的对象，从它读等于每轮写回旧值：
                    #   破位止损永远挂不上、确认根数永远是 0，且不报错。
                    chan_stop_price=newp.get("chan_stop_price"),
                    chan_break_ts=newp.get("chan_break_ts"),
                    chan_confirm_ts=newp.get("chan_confirm_ts"),
                    bar_ts=ts, ambiguous=bool(res.ambiguous),
                    # ★★ T223（2026-12-12）：优先写原因。
                    #   `place_failed` 只是「失败了」三个字，路由层明明给了
                    #   `blocked`（哪道闸 + 为什么），以前却只把它塞进
                    #   risk_events —— 决策流和 thesis 行上都看不见。
                    note=_note_text))
            except Exception as e:
                logger.error("[挂单] 落库 %s 失败：%s", tid, e, exc_info=True)
                self.db.log_risk("pending_store_error", "%s: %s" % (tid, str(e)[:200]))

            # ★★ FREEZE-1：状态机退回了会漂移的下标判据（两条时间戳锚点
            #   都缺）。这是「可能永久冻结」的唯一信号，必须留痕 ——
            #   冻结的表现是「什么都不发生」，不留痕就查不出来。
            if getattr(res, "freeze_anchor_missing", False):
                try:
                    logger.error(
                        "[挂单] %s 缺少时间戳锚点（armed_at_sub_ts / "
                        "armed_bar_ts 都为空），成交判据退回下标 —— "
                        "状态机可能永久停在 ARMED、出场闸全部不工作",
                        tid)
                    self.db.log_risk(
                        "pending_freeze_anchor_missing",
                        "%s: armed_at_bar=%s next_index=%s state=%s"
                        % (tid, _p_armed, _next_index, _p_state))
                except Exception:                # noqa: BLE001
                    pass

            if placed:
                self._log_decision(
                    bars_by_iv, price, equity, now_ms, th.kind, "pending",
                    "挂单策略 %s %s：%s → %s（%s）"
                    % (th.direction, tid, res.state, newp["state"],
                       "只记计划（dry-run）" if self._pending_is_dry() else ",".join(placed)))


            # ★ 逐条留痕，但**不在这里落库** —— 攒到循环外写一条汇总，
            #   因为 `_log_decision` 本身按 3s 桶去重（同一根 bar 只保留第一条），
            #   在循环里写会被静默丢掉，只剩最后一条/第一条，等于没有。
            _desc = self._pending_thesis_brief(th, _p_state, price, suppressed,
                                               blocked=blocked,
                                               qty=_placed_qty)
            if _desc:
                _briefs.append(_desc)
            if blocked:
                _blocked_any = True
                _gates_all.append({"gate": self._blocked_gate(blocked), "ok": False,
                                   "detail": blocked})

        # ★★ A1：**每根 5m 收盘，只要还有 live 预期，就写一条决策**。
        #
        #   用户 2026-11-24：「系统决策跟下不下单没一点关系，系统不停，决策不止，
        #   你所有的决策不用管有一个存储，用于在 web 端不断的显示出系统决策行为吗？」
        #   事故前这条链只在两种情况下写 decisions：
        #     · 没有任何 live 行（计划源为空）
        #     · 本根**真的挂出去了**（`placed` 非空）
        #   于是「在等触发价」「挂单还挂在交易所」「被人工仓压住没下」这三种
        #   最需要回溯的状态，一条记录都没有 —— 生产库 11-24 全天只有 1 行决策，
        #   而那 1 行还是事故本身。这就是「决策不止」名存实亡的根因。
        if _briefs:
            # ★ BUS-B：动作名必须区分「被闸门拦下」和「正常在等」。
            #   action 是决策流的筛选项和颜色依据（看板按 pending* 着色），
            #   如果拦截也写成 pending，用户过滤时根本看不出"整晚没动"是因为被挡着。
            if _blocked_any:
                _act = "pending_blocked"
            elif _adopted:
                _act = "pending_suppressed"
            else:
                _act = "pending"
            self._log_decision(
                bars_by_iv, price, equity, now_ms,
                ("pending_adopted" if _adopted else "pending"),
                _act,
                "挂单策略：%d 条预期在管｜%s" % (len(_briefs), "；".join(_briefs)),
                # ★ 拦截信息进 gates 列：和另外两条开仓路径（scalp/trend）
                #   的决策形状对齐 —— 那边被闸门拦下时都会带 gates，
                #   挂单这边以前是空的，看板上就少了一整列因果。
                gates=_gates_all or None,
                # ★ 定仓过程落库（`decisions.risk_json`）。这个字段此前
                #   100% 是字面量 `null` —— 25 万行里没有一条能回答
                #   「这笔用了多少倍杠杆、为什么被压」。
                risk_info=({"items": list(getattr(self, "_size_memo", [])[-4:])}
                           if getattr(self, "_size_memo", None) else None),
                # ★ force：本根可能已经被 `_step_adopted_exit` 写过一行"在管"，
                #   但那是**另一件事**（人工仓出不出场）。这条是「系统决策了什么」，
                #   少了它，用户要的「决策不止」在库面上就断了。
                force=True)
            # ★ 快照只属于「本轮」：写完立刻清空。否则下一次决策会把上一轮
            #   那笔的演算重复贴一遍 —— 库面上就变成「同一笔被算了 N 次」，
            #   比 null 更坏，因为它会骗人。
            try:
                if isinstance(getattr(self, "_size_memo", None), list):
                    self._size_memo = []
            except Exception:          # noqa: BLE001
                pass

    def _remember_sizing(self, out, cfg) -> None:
        """把这一笔的定仓过程存成快照，供决策行 `risk_json` 落库。

        字段与 `docs/SPEC-定仓算法.md` 一一对应，界面按同一份口径画：
            capital / risk_pct / risk_budget → 风险预算从哪来
            stop_pct      → 止损距离（= R，反包K 除外，见 SPEC §3）
            leverage      → 采用杠杆（**结果**，不是配置里的那个数）
            risk_usd      → 杠杆装得下的最大风险（可能已被压）
            risk_actual   → 手数兜底后真正会亏的钱
            leverage_reason → 被压/被兜底的原因

        ★ 不在这里做任何算术：全部取自 `resolve_leverage()` /
          `plan_position()` 的返回值。再算一次就是第二个来源。
        ★ list + 截断，不用 dict：不需要稳定 key，也不引入时间戳依赖。
        """
        try:
            memo = getattr(self, "_size_memo", None)
            if not isinstance(memo, list):
                memo = self._size_memo = []
            _o = out or {}
            _cap = float(getattr(cfg, "capital", 0.0) or 0.0)
            _rp = float(getattr(cfg, "risk_pct", 0.0) or 0.0)
            memo.append({
                "kind": str(_o.get("kind") or ""),
                "capital": _cap,
                "risk_pct": _rp,
                "risk_budget": _cap * _rp / 100.0,
                "stop_pct": float(_o.get("stop_pct") or 0.0),
                "leverage": float(_o.get("leverage") or 0.0),
                "risk_usd": float(_o.get("risk_usd") or 0.0),
                "risk_actual": float(_o.get("risk_actual") or 0.0),
                "leverage_reason": str(_o.get("leverage_reason") or ""),
            })
            del memo[:-16]
        except Exception:              # noqa: BLE001
            # 留痕失败绝不能影响下单 —— 它是观测，不是决策。
            pass

    @staticmethod
    def _blocked_gate(rejection: str) -> str:
        """从路由层的拒绝文本里抽出闸门名。

        路由层给的形状是 ``"闸门名：理由"``（见 `order_router.route`），
        而 `decisions.gates` 要的是 ``{"gate":..., "ok":..., "detail":...}``。
        这里拆开，保证两个读者（日志 / 决策表）看到的是同一份事实。
        """
        s = str(rejection or "")
        head, sep, tail = s.partition("：")
        if sep and head and len(head) <= 40:
            return head
        return "出站拦截"

    def _pending_thesis_brief(self, th, state, price, suppressed=False,
                              blocked="", qty=0.0) -> str:
        """把一条预期的当前处境压成一句话（给决策表用）。

        ★ 只描述**事实**，不做判断：这条 thesis 现在在哪一步、在等什么、
          离触发还有多远。回溯时缺的正是这些，而不是又一句「跳过」。

        ★ BUS-B `blocked`：这一条为什么**没能挂出去**。
          以前挂单失败时决策行写的是「等触发（挂单 X / 止损 Y）」——
          那句话在失败场景下是**假的**：单根本没挂出去，价格永远等不到它。
          现在把闸门名和理由原样带出来，决策流上看到的就是真因。
        """
        try:
            tid = str(getattr(th, "thesis_id", "") or "")
            short = tid.split("|")[0][:12] if tid else "?"
            where = float(getattr(th, "order_price", 0.0) or 0.0)
            stop = float(getattr(th, "stop_price", 0.0) or 0.0)
            dist = ""
            if where > 0 and price > 0:
                dist = "，距挂单价 %.2f%%" % (abs(price - where) / where * 100.0)
            # ★ MGN-3（2026-11-25）：手数**只能**由调用方传进来。
            #   原来这两支写 `getattr(th, "qty", 0.0)`，而 `Thesis` 根本没有
            #   qty 字段 —— 于是决策行长期写着「应挂 up 0.000000 @ 58930.00」，
            #   读起来像"算出来的手数是 0"，真实手数要到仓位闸里才产生。
            #   （我自己就被这行字误导过一次，以为定仓算出了 0。）
            #   未知就不写手数，绝不编一个 0 出来。
            try:
                _qty = float(qty or 0.0)
            except (TypeError, ValueError):
                _qty = 0.0
            _qty_s = (" %.6f" % _qty) if _qty > 0 else ""
            st = str(state or "")
            if suppressed:
                # ★ A2：被压制的那条计划必须**逐条**记清「本应挂什么价、多少量、
                #   止损在哪、为什么没下」。只记一个计数等于没记 —— 回溯时
                #   看不出系统当时到底想做什么。
                _tgt = float(getattr(th, "target_price", 0.0) or 0.0)
                return ("%s 应挂%s%s @ %.2f（止损 %.2f / 止盈 %.2f）%s"
                        "——因存在接管的人工仓，只决策不下单"
                        % (short, str(getattr(th, "direction", "") or ""),
                           _qty_s, where, stop, _tgt, dist))
            if blocked:
                # 决策为「应挂单」但被闸门拦下：写清**本应挂什么** + **被谁拦的**。
                _tgt = float(getattr(th, "target_price", 0.0) or 0.0)
                return ("%s 应挂%s%s @ %.2f（止损 %.2f / 止盈 %.2f）%s"
                        "——被【%s】拦下，未下单"
                        % (short, str(getattr(th, "direction", "") or ""),
                           _qty_s, where, stop, _tgt, dist, blocked))
            if st == "EXPECTED":
                # ★ P2（2026-11-25 交易域审查）：EXPECTED 的真实含义是
                #   「计划已采集，但**声明(claim)还没成立，因此一张单都没挂**」。
                #
                #   原来这里写「等触发（挂单 60221.10 / 止损 59289.77）」——
                #   读起来完全是「交易所上有一张单挂在 60221 等成交」。
                #   用户据此以为有 4 张单在等工作，实际交易所上一张都没有
                #   （日志每 5 分钟都在喊「对账：交易所 1 张 / 本地 1 张」，
                #   而那张是别人的遗留单）。
                #
                #   BUS-B 已经修过一次同类问题（被闸门拦下时不能说"等触发"），
                #   但 EXPECTED 这一支漏了 —— 它压根不是失败，是"还没到那一步"。
                #   所以这里必须把「未挂单」写出来，而不是留一个能被读成
                #   "已挂单"的句子。
                return ("%s 计划已采集、**未挂单**（拟挂 %.2f / 止损 %.2f）"
                        "%s——等声明成立才下单" % (short, where, stop, dist))
            if st == "ARMED":
                return "%s 挂单在交易所（%.2f）%s" % (short, where, dist)
            if st in ("FILLED", "PARTIALLY_FILLED"):
                _b = float((self.pos or {}).get("best") or 0.0)
                _w = float((self.pos or {}).get("worst") or 0.0)
                return "%s 已成交（最优 %.2f / 最差 %.2f，止损 %.2f）" % (
                    short, _b, _w, stop)
            return "%s %s%s" % (short, st or "?", dist)
        except Exception:
            return ""

    def _correct_false_fill(self, tid: str, row, ex_status: str) -> None:
        """把「状态机误判成交」的那条预期改回 ARMED。

        ★★ 2026-12-05 新建。生产实测：状态机把
          `15m反包K|down|1796430600000|44622.8800` 判成 FILLED，
          交易所这张单状态是 NEW，`对账` 每 12 秒发现一次同一个矛盾，
          刷了 23 条 WARNING 然后自停 —— **矛盾没有被解决，只是没人再喊**。

        ★ 只改 `state`，**不动 `filled_ts`**：
          那可能是更早一次真实成交留下的锚点（EXIT-1 依赖它）。
          纠正「现在是不是成交了」与抹掉「曾经成交过」是两件事。

        ★ 只认交易所明确说「还在挂」（NEW/PENDING）才改；
          查不到（空状态）不改 —— 不知道不等于没成交。

        ★ 只改**没有成交记录**（`filled_ts=0`）的那些行。有成交记录时的
          状态机/交易所差异归 `_phantom_outcome` 管，那条路刻意选择「不动」，
          因为它担心把真实成交写成不可逆的 CANCELLED。这里做的是另一件事：
          只把**信念**从 FILLED 改回 ARMED，不终结这一行，不写任何成交事实，
          所以不会造成那种不可逆损伤。

        ★ 为什么不会来回抖：状态机判成交只在 `armed_at_sub_ts` **之后**的子根上
          做（`thesis.py` 用时间戳锚点，已判过的子根不会重判），所以改回 ARMED
          之后它会正常等下一根真成交，不会在同一根上再判一次。

        ★ 落一条风险事件 + 一条推送（节流 1 小时）：
          状态机误判成交是**危险**的（会凭空给一个不存在的仓位挂保护单），
          必须留痕，不能只是悄悄改回去。
        """
        # ★★ 2026-12-09：**双保险**。调用方（_attribute_own_fills）已经
        #   只在 filled_ts=0 时才调这里；但本函数是引擎的公开方法，
        #   selfcheck / 补单脚本也可能直接调 —— 判据写在**函数自己身上**
        #   才算数（这一个仓库里「调用方保证了」已经失效过很多次）。
        #
        #   有 filled_ts / exit_ts 的行 = 这笔仓确实成交过（甚至已经平了），
        #   把它写回 ARMED 会让状态机重新挂单、重新平仓（平仓重试永不终止）。
        try:
            _f = int(row.get("filled_ts") or 0)
            _x = int(row.get("exit_ts") or 0)
        except (TypeError, ValueError):
            _f = _x = 0
        if _f > 0 or _x > 0:
            logger.error(
                "[对账] 拒绝把 %s 改回 ARMED：已有成交/平仓事实"
                "（filled_ts=%s exit_ts=%s）—— 交易所状态 %r 与成交事实"
                "冲突时必须人工核查，不许重新武装", tid, _f, _x, ex_status)
            try:
                self.db.log_risk(
                    "pending_false_fill_refused",
                    "%s: filled_ts=%s exit_ts=%s 交易所状态=%r"
                    % (tid, _f, _x, ex_status))
            except Exception:                        # noqa: BLE001
                pass
            return
        try:
            row = dict(row)
            row["state"] = "ARMED"
            row["fill_bar_ts"] = 0
            row["updated_ts"] = int(time.time() * 1000)
            row["note"] = ("%s | 2026-12-05 对账纠正：状态机误判成交，"
                           "交易所状态 %s" % (row.get("note") or "",
                                             ex_status))[:500]
            self.pending.upsert_thesis(row)
        except Exception as e:
            logger.error("[对账] 纠正 %s 误判成交失败：%s", tid, e, exc_info=True)
            return
        logger.warning(
            "[对账] %s 状态机误判成交（交易所状态 %r）→ 已改回 ARMED。"
            "原因：状态机用整根 K 判是否触及挂单价，而挂单是这根 K 中途下的",
            tid, ex_status)
        try:
            self.db.log_risk("pending_false_fill_corrected",
                             "%s: 状态机判定成交，交易所 %s" % (tid, ex_status))
        except Exception:
            pass
        try:
            self._push("【纠正误判成交】%s" % tid,
                       "状态机判定成交，但交易所这张单还是 %s。\n"
                       "已把本地状态改回 ARMED（未成交）。\n"
                       "原因：状态机用整根 K 判断是否触及挂单价，"
                       "而挂单是这根 K 中途才下的。" % ex_status,
                       key="pending_false_fill", min_gap_s=3600)
        except Exception:
            pass

    async def _attribute_own_fills(self) -> int:
        """把「我方挂单已成交但还没落账」的量落成策略仓，返回落账条数。

        OWN-1 的执行体。调用于 `_reconcile_positions()` 判人工仓接管**之前**。

        ★★ 2026-12-03：本函数现在有**两个**调用方 ——
           · 5 分钟墙钟对账（原调用方，逻辑不变）
           · `_step` 的 3 秒链路（新增，节流 12 秒）
           后者是为了把「成交 → 挂地板单」的窗口从 5 分钟压到 12 秒。
           ★ 因此本函数必须保持**幂等**：`self.pos` 已含该预期时直接跳过
             （见下面的 `_thesis_in_pos` 判据），重复调用不能重复记账。

        为什么要单独一次遍历而不是复用状态机的判断：
          状态机判成交的依据是 5m 收盘，而对账是按 5 分钟墙钟跑的。
          两者不同步，先到的那一方说了算 —— 而对账手里没有"我方的成交"这个概念，
          它只看到"交易所有仓、本地没有"。所以要在这里替它补上。

        判据只信交易所（`pending_own_filled_qty` 内部 `query_order(client_id=)`）：
        本地有没有想过这笔成交不重要，交易所记录了我这张单成交了多少才算数。

        顺带做一件**归属纠正**：如果这笔量此前已经被误判成人工仓
        （`adopted_pos` 里躺着同一方向同数量的仓），必须把它从人工仓里扣掉。
        否则两边各记一份，本地账 = 2 倍交易所，下一轮对账会判"交易所比本地少"
        然后硬停 —— 用一个新故障掩盖旧故障。
        """
        try:
            rows = self.pending.live(limit=200)
        except Exception as e:
            logger.warning("[对账] 取预期列表失败，跳过归属纠正：%s", e)
            return 0
        from . import pending_thesis_store as _PTS

        moved = 0
        for row in rows or ():
            tid = str(row.get("thesis_id") or "")
            if not tid:
                continue
            # 只有「我方可能已经成交」的状态值得问交易所。
            if str(row.get("state") or "") not in ("ARMED", "FILLED"):
                continue
            # 已经在系统仓里记着的，不要重复落账。
            if self.pos and self._thesis_in_pos(tid):
                continue
            try:
                q = await pending_own_filled_qty(
                    self.ex, tid,
                    truth=getattr(self, "_order_truth_status", None))
            except Exception as e:
                logger.warning("[对账] 查 %s 的成交失败（跳过）：%s", tid, e)
                continue
            if not q or q <= 0:
                # ★★ 2026-12-05 纠正本地状态机。
                #   状态机说 FILLED、交易所说这张单还挂在那里（NEW）——
                #   两边不一致时必须服从交易所，否则每一轮都会重新发现
                #   同一个矛盾（实测刷了 23 条告警然后自停，因为状态机
                #   后来自己走到别的状态去了，矛盾并没有被解决）。
                #
                #   根因：状态机用整根 K 的价格判「是否触及挂单价」，
                #   而这根 K 里挂单是中途才下的 —— 下单之前的价格动作
                #   也被算进去了。
                #
                #   ★ 为什么这里要多问一次交易所：`pending_own_filled_qty`
                #     对「没成交」和「查不到」都返回 None，两者必须区分 ——
                #     查不到不等于没成交，拿它去改状态机就是拿未知当事实。
                #     只有拿到明确的状态才继续。这一次多问只发生在
                #     「本来就要报警」的路径上，不是热路径。
                try:
                    _st, _q2 = await pending_own_order_probe(
        self.ex, tid, truth=getattr(self, "_order_truth_status", None))
                except Exception:              # noqa: BLE001
                    _st, _q2 = "", 0.0
                if _q2 > 0:
                    # 两次答案不一致，以「有成交量」为准，交给下一轮落账。
                    continue
                if str(row.get("state") or "") == "FILLED" and _is_open_status(_st):
                    # ★ 只在**没有任何成交记录**时才纠正（filled_ts=0）。
                    #   有 filled_ts 说明这单真成交过，那时「状态机 vs 交易所」
                    #   的差异要去 `_phantom_outcome` 那条路走，不在这里改。
                    if not int(row.get("filled_ts") or 0):
                        self._correct_false_fill(tid, row, _st)
                continue
            logger.warning(
                "[对账] %s 我方单已成交 %.6f 但本地账里没有 → 先按策略仓落账", tid, q)
            try:
                _res = await self._pending_book_fill(_PTS.thesis_of(row))
            except Exception as e:
                logger.error("[对账] 归属纠偏落账失败 %s：%s", tid, e, exc_info=True)
                try:
                    self.db.log_risk("own_fill_book_failed",
                                     "%s: %s" % (tid, str(e)[:200]))
                except Exception:
                    pass
                continue
            # ★★★ 2026-12-09（T202）：只有真的落了账，才算"搬动了一笔仓"，
            #   才能从人工仓里扣回量。
            #
            #   "already"/"stale" 是**认领被拒**：交易所报的成交量属于一次
            #   更早的认领（或者根本不在那条 thesis 的存活窗口里）。这时
            #   按 q 去扣人工仓，扣的其实是**用户手工仓的量** —— 02:11 那次
            #   正是把用户 0.028 的持仓算进了别人的账里。方向必须选保守的
            #   那一边：不搬、不扣、只留痕（认领闸自己已经留过）。
            #   只对**明确的拒绝**跳过（而不是"不等于 booked 就跳过"）：
            #   老测试桩的 _pending_book_fill 返回 None，那是"没告诉我结论"，
            #   不是"被拒了"；生产实现永远返回上面那五种之一。
            if _res in ("already", "stale", "phantom", "unknown"):
                logger.warning(
                    "[对账] %s 有成交回报但这次没有落账（%s）→ 不计入归属纠正",
                    tid, _res)
                continue
            moved += 1
            self._claim_back_from_adopted(q, tid)
        return moved

    def _thesis_in_pos(self, tid: str) -> bool:
        """当前系统仓是不是这条预期开出来的。"""
        try:
            if not self.pos:
                return False
            return str(self.pos.get("thesis_id") or "") == tid
        except Exception:
            return False

    def _claim_back_from_adopted(self, qty: float, tid: str) -> None:
        """把这笔量从人工仓里扣掉（此前可能被误判成接管的人工仓）。

        只扣同方向、按 FIFO 顺序扣。扣完归零就清空该槽 ——
        它本来就是我方的仓，继续挂在"人工仓"名下等于让银行替别人保管存款。
        """
        a = getattr(self, "adopted_pos", None)
        if not a or not self.pos:
            return
        if self._norm_side(a.get("side")) != self._norm_side(self.pos.get("side")):
            return
        aq = float(a.get("qty") or 0.0)
        if aq <= 0:
            return
        cut = min(aq, qty)
        left = aq - cut
        logger.warning(
            "[对账] 归属纠正：人工仓 %.6f → %.6f（其中 %.6f 其实是我方 %s 的成交）",
            aq, left, cut, tid[:28])
        try:
            self.db.log_risk(
                "adopted_claim_back",
                "%s: 人工仓 %.6f 扣回 %.6f，剩 %.6f（归属纠正，不是新成交）"
                % (tid, aq, cut, left))
        except Exception:
            pass
        if left <= 1e-9:
            self.adopted_pos = None
            # 那张人工仓的 trade 行现在是**归错**的：它记的量属于策略仓。
            # 按入场价、零盈亏关掉并留下明确理由 —— 绝不编一个平仓价。
            try:
                self.db.log_risk(
                    "adopted_row_voided",
                    "%s: 接管记录作废（量为我方成交，已按策略仓记账）" % tid[:40])
            except Exception:
                pass
        else:
            a["qty"] = left

    # ------------------------------------------------------ 成交认领闸（T202）
    #
    # 见模块级 `pending_claim_window` 上面那段注释：02:11 的事故是
    # 「一张早就成交过的单被重新认领了一次」，而旧判据只问得到
    # 「这张单曾经成交过吗」，问不出「这笔成交还没被认领吗」。

    def _claimed_fill_row(self, tid: str) -> Optional[Dict[str, Any]]:
        """账本里这笔成交（`fill_key=P|<tid>`）的那一行；没有/读不到返回 None。"""
        fn = getattr(self.db, "claim_row_for_fill_key", None)
        if fn is None:
            # 老库/测试替身没有这个读接口。这不影响交易（认领闸降级为
            # 「只能靠存活窗口」），但不能静默 —— 否则判据静默失效没人知道。
            logger.debug("[挂单] %s 账本没有 claim_row_for_fill_key，"
                         "跳过「已认领」判据", tid)
            return None
        try:
            return fn(pending_fill_key(tid))
        except Exception as e:                    # noqa: BLE001
            logger.warning("[挂单] %s 查成交认领账目失败（本轮不判重复认领）：%s",
                           tid, e)
            return None

    def _claim_refusal_note(self, tid: str, verdict: str, detail: str,
                            risk_kind: str) -> None:
        """认领被拒的留痕。**每条预期每种拒绝在每个进程里只留一次**。

        ★ 为什么要节流（不是为了少写几行日志）：`_attribute_own_fills`
          每 12 秒遍历一次"活着的"预期。一条被拒、却因为账本那行还没平
          而仍留在 live() 里的 thesis，每 12 秒就会再被问一次 ——
          不节流的话 risk_events 每天多 7200 行，真事件会被淹掉
          （第 ⑨ 类：告警疲劳）。留痕的价值在"第一次"，不在"每一次"。
        """
        key = "%s|%s" % (tid, verdict)
        seen = getattr(self, "_claim_refused", None)
        if seen is None:
            seen = self._claim_refused = set()
        if key in seen:
            logger.debug("[挂单] %s 认领仍被拒（%s），本次不重复留痕",
                         tid, verdict)
            return
        # 键会无限增长（理论上一条 thesis 一条）：太多就整体重置。
        # 只影响"下一次是否再留痕"，不影响任何判据。
        if len(seen) > 512:
            seen = set()
            self._claim_refused = seen
        seen.add(key)
        logger.error("%s", detail)
        try:
            self.db.log_risk(risk_kind, detail[:300])
        except Exception:                         # noqa: BLE001
            pass
        try:
            self._push("【拒绝重复认领】%s" % tid, detail,
                       key="pending_claim_refused",
                       min_gap_s=3600)
        except Exception:                         # noqa: BLE001
            pass

    async def _pending_claim_refusal(self, th, filled_qty: float) -> str:
        """★★★ T202：这笔成交现在能不能被认领？返回 ``""`` = 可以。

        ``"already"``  账本里这笔成交已经落过账（且量已覆盖本次成交量）
        ``"stale"``    成交时刻确定落在 thesis 的存活窗口之外

        两个条件（见模块级注释）分别落在：
          a) 条件 a = `_claimed_fill_row` + `pending_claim_already_booked`
          b) 条件 b = `pending_own_fill_ts` + `pending_claim_out_of_window`

        ★ 只拦"肯定的事实"，读不出来一律放行（理由见模块级注释）。
        """
        tid = str(getattr(th, "thesis_id", "") or "")
        # ---- a) 这笔成交已经被认领过？
        _row = DecisionEngine._claimed_fill_row(self, tid)
        if _row is not None and pending_claim_already_booked(
                filled_qty, _row.get("qty")):
            _amt = float(_row.get("qty") or 0.0)
            DecisionEngine._claim_refusal_note(
                self, tid, "already",
                ("[挂单] %s 拒绝重复认领：交易所报成交 %.6f，而账本里这笔成交"
                 "（fill_key=%s，trade#%s）已认领 %.6f —— 这不是新成交"
                 % (tid, float(filled_qty or 0.0), pending_fill_key(tid),
                    _row.get("id"), _amt)),
                "pending_claim_already_booked")
            # 把这条 thesis 收敛到账本已经记录的事实上，否则它会一直留在
            # live() 里每 12 秒重问一次交易所（见 _settle_thesis_from_ledger）。
            DecisionEngine._settle_thesis_from_ledger(self, th, _row)
            return "already"
        # ---- b) 成交时刻在存活窗口之外？
        _trow = None
        try:
            _get = getattr(self.pending, "get", None)
            if _get is not None:
                _trow = _get(tid)
        except Exception as e:                    # noqa: BLE001
            logger.warning("[挂单] %s 读 thesis 行失败（本轮不判窗口）：%s",
                           tid, e)
            _trow = None
        if not _trow:
            return ""
        _lo, _hi = pending_claim_window(_trow)
        if _lo <= 0 or _hi <= 0:
            # 老行没有可用锚点 → 窗口未知 → 不判，也**不发那次 REST**
            # （对账链每 12 秒一轮，白跑一次查单没有意义）。
            return ""
        _ts = await pending_own_fill_ts(self.ex, tid)
        if not pending_claim_out_of_window(_ts, _trow):
            return ""
        DecisionEngine._claim_refusal_note(
            self, tid, "stale",
            ("[挂单] %s 拒绝认领：交易所报的成交时刻 %s 不在存活窗口 "
             "[%s, %s] 内 —— 这条 thesis 在那一刻早已过了挂单存活期"
             "（horizon_min=%s），旧成交不许再被认领"
             % (tid, _ts, _lo, _hi, _trow.get("horizon_min"))),
            "pending_claim_out_of_window")
        return "stale"

    def _settle_thesis_from_ledger(self, th, row) -> None:
        """把这条 thesis 收敛到**账本已经记录的事实**上（重复认领被拦之后）。

        ★ 为什么必须收敛：账本已经证明这笔成交落过账了，剩下的问题只是
          "这条 thesis 自己有没有走到终态"。不收敛的话它会一直
          `live()` 里每 12 秒被问一次交易所（`_attribute_own_fills`），
          每轮都命中认领闸 —— 那只是把"错误落账"换成了"永久空转"。

        ★ 事实来源仍然只有一个：账本那一行（`fill_key = P|<tid>`）。
          已平仓 → 用它的出场价写 thesis 终态（走 `_book_thesis_exit`，
          与正常平仓同一条路径、同一套定价口径）；
          还没平 → 只补成交时刻（`set_fill`），仓位由 5 分钟对账重建。
          任何一步失败都只留痕，**不影响**认领闸的结论。
        """
        tid = str(getattr(th, "thesis_id", "") or "")
        try:
            _ets = int(row.get("entry_ts") or 0)
            _epx = float(row.get("entry_price") or 0.0)
        except (TypeError, ValueError):
            return
        try:
            _xts = int(row.get("exit_ts") or 0)
        except (TypeError, ValueError):
            _xts = 0
        if _xts <= 0:
            # 账本里这笔还开着 → 只需要补"已成交"这个事实。
            try:
                if _ets > 0:
                    self.pending.set_fill(tid, _ets, _epx)
            except Exception as e:                # noqa: BLE001
                logger.warning("[挂单] %s 按账本补成交时刻失败：%s", tid, e)
            return
        try:
            _known = bool(int(row.get("exit_price_known") or 0))
        except (TypeError, ValueError):
            _known = False
        try:
            _xpx = float(row.get("exit_price") or 0.0) if _known else 0.0
        except (TypeError, ValueError):
            _xpx = 0.0
        _side = "long" if str(row.get("side") or "").strip().lower() in (
            "long", "buy") else "short"
        _stub = {"thesis_id": tid, "entry": _epx,
                 "stop": float(getattr(th, "stop_price", 0.0) or 0.0),
                 "side": _side}
        try:
            DecisionEngine._book_thesis_exit(
                self, _stub, _xpx, _xts,
                "重复认领被拦下（按账本已有的出场收敛）", 0.0, 0)
        except Exception as e:                    # noqa: BLE001
            logger.warning("[挂单] %s 按账本收敛 thesis 终态失败：%s", tid, e)

    def _pending_fill_bar_ts(self, tid: str) -> int:
        """成交所在那根 5m 的开盘时刻 —— EXIT-1 找锚点的**兜底**来源。

        ★★★ 2026-11-26 降级（FREEZE-1 收尾）：

          本方法原来唯一来源。但它是**猜**出来的 —— 而状态机在
          「亲眼看到成交」那一轮给出的是**精确**值（`res.fill_bar_ts`）。
          现在那个值随 `fill_bar_ts` 列落库、下一轮从 `progress_of()`
          交回来，**优先于**这里的推断（见 `_step_pending` 里的
          `int(prog.get("fill_bar_ts") or 0) or self._pending_fill_bar_ts(tid)`）。

          所以本方法只剩两种情况会被用到：
            · 老行（补列之前建的，`fill_bar_ts=0`）
            · 成交那一轮之后的第一次推进（精确值还没落库）

          ★ 别把兜底改回主路径。`entry_ts` 是 `_pending_book_fill`
            **落账那一刻**，不是成交那一刻 —— 两者的差距就是「晚一根」，
            而锚点晚一根，「收盘跌破」就退化成用**下一根的收盘**判跌破：
            不报错、不告警，回测和实盘的出场规则悄悄分叉。

        已知精度上限（兜底路径专属）：如上，最坏退化成
        「用下一根的收盘判跌破」，不会误判成没跌破。
        """
        p = self.pos
        if not p:
            return 0
        owner = str(p.get("thesis_id") or "")
        # 只认这条预期自己开出来的仓；别把别的预期的仓拿来当锚点
        if owner and owner != tid:
            return 0
        ts = int(p.get("entry_ts") or 0)
        if ts <= 0:
            return 0
        _step = 300000
        return ts - (ts % _step)

    async def _pending_book_fill(self, th) -> None:
        """挂单成交 → 写一条开仓 trade，并把仓位设进 `self.pos`。

        仓位事实取自交易所（`ex.position()`），不拿计划量顶替：
        部分成交、滑点后的实际手数与计划不是一个数，而止损/平仓都要用实际量。

        ★★ 但「交易所有仓」≠「这笔仓是我的」（2026-11-24 生产事故）。

          `ex.position()` 返回的是**账户级**净持仓，它分不清这笔仓是谁开的。
          用户手工买的仓在对账接管之前（最多 5 分钟窗口）也会出现在这里，
          于是「我的限价单成交了」和「用户手工买入了」在代码里长得一模一样 ——
          一旦按自己成交落账，这笔人工仓就被「洗」成了策略仓，
          之后 `_pending_close` 的归属校验也拦不住（因为判据正是我们写进去的）。

          ★ 判据只能问交易所：`query_order(client_id=...)`。
            我这张单在不在、成交了没有、成交了多少 —— 只有交易所答得上来。

          ★ 为什么不用「价格不变量」（我第一版写错了，留在这里当反例）：
            限价买单的成交价**可以低于**挂单价（更优成交），而事故那笔
            手工仓 entry=60880 恰好**低于**挂单价 61178.10 ——
            「买价不高于限价」这条规则会**放行**它。价格长得对，
            不证明仓位归属对。所以这个思路根本救不了，必须查单。

        ★★★ 返回值三态（2026-12-01）：

          ``"booked"``   落账成功（`self.pos` 已建/已加仓）
          ``"phantom"``  交易所证明这单**从未成交/从未存在** → 成交信念必须撤
          ``"unknown"``  证明不了（查单失败、仓位读取失败、仍在挂着、数据不自洽）
          ``"already"``  这笔成交**早就认领过**（账本里已有 `fill_key=P|<tid>` 的
                        账目且量已覆盖）→ 不重复落账，按账本收敛这条 thesis
                        （2026-12-09 T202，02:11 事故）
          ``"stale"``    成交时刻**确定**落在 thesis 存活窗口之外 → 同样不落账
                        （2026-12-09 T202 条件 b：过期 thesis 不许再被认领）

          ★ 只有 "booked" 才代表"这次真的落了一笔账"。调用方用这个区分来
            决定要不要宣称"我方仓位进来了"、要不要从人工仓里扣回量 ——
            "already"/"stale" 里没有任何新的量属于本次认领。

          以前返回 None、失败就 `return` —— 于是「成交」这个信念留在库里，
          下一轮状态机拿它再判一次成交：15m反包K 那条预期就是这样
          空转了 2 小时、每 10 分钟一条 ERROR，直到人肉发现。

          `"phantom"` 的判据**只能来自交易所**（`_phantom_outcome` 三态）。
          「我读不到仓位」绝不等于「它没成交」—— 后者会让真实成交被重挂一次，
          那是反手开仓，比少记一笔危险得多。
        """
        from . import thesis as _T

        qty = 0.0
        entry = float(th.order_price)
        _read_failed = False
        try:
            actual = await self.ex.position()
            qty = abs(float(actual.get("qty") or 0.0))
            entry = float(actual.get("entry") or 0.0) or entry
        except Exception as e:
            _read_failed = True
            logger.error("[挂单] %s 成交后查持仓失败：%s", th.thesis_id, e)

        if qty <= 0:
            # 查不到就**记一笔风险**而不是编一个量：编量会让后面的止损
            # 保护一个不存在的仓，比不记账更危险。
            #
            # ★★ T169（2026-12-07）：措辞与级别。**行为一个字没改** ——
            #   拒绝落账 + 留痕 + 下一轮回读交易所，这套是对的。改的是措辞
            #   和级别，理由是：
            #
            #   原话「已成交但查不到持仓量，无法落账」读起来像**我们弄丢了一笔
            #   成交**。实际上什么都没丢：这条分支的三种结局都不丢账 ——
            #     phantom  → 撤回成交信念，本来就没成交
            #     unknown  → 留一轮自愈，下一轮照样回填
            #     真成交   → `_phantom_outcome` 不会给它 phantom，不会被重挂
            #   实测（12-07 12:00:15）：3 秒后对账就判「状态机误判成交
            #   （交易所状态 NEW）→ 已改回 ARMED」，账没错。
            #
            #   ERROR 级别会稀释真 ERROR 的份量（第 ⑨ 类：告警疲劳）。
            #   全日志只出现 1 次，且每次都自愈 —— 它值得一条 WARN，
            #   不值得让人在 ERROR 里翻它。
            logger.warning(
                "[挂单] %s 状态机判了成交，但交易所查不到这笔仓位 → "
                "已拒绝落账（不是丢账：不编量、不重挂，交由 `_phantom_outcome` "
                "回读交易所定论）", th.thesis_id)
            try:
                self.db.log_risk("pending_fill_unbooked", str(th.thesis_id)[:200])
            except Exception:                              # noqa: BLE001
                pass
            # ★★★ 2026-12-01：不落账时**必须给成交信念一个交代**。
            #
            #   以前这里直接 `return`，库里的 `fill_bar_ts`（成交信念）
            #   和 `state=FILLED` 原封不动 → 下一轮状态机拿它再判一次成交
            #   → 死循环。现在先问交易所要结论：
            #
            #     phantom → 这单从来没成交 → 撤信念（调用方清锚点+退回 EXPECTED）
            #     其它    → **证明不了**，绝不能猜。特别地：
            #               · 读仓位抛异常（`_read_failed`）：可能真有仓读不到
            #               · 订单已成交但仓已不在：可能刚被止损打掉
            #               这两种情况下退回 EXPECTED 会**重挂** → 反手开仓。
            #               宁可留一轮让下一轮的幽灵成交自愈（它会回填真实成交），
            #               也不在这个时候下结论。
            if _read_failed:
                return "unknown"
            _outcome, _why = await DecisionEngine._phantom_outcome(self, th.thesis_id)
            if _outcome == "phantom":
                logger.warning(
                    "[挂单] %s 无仓可落账，且交易所确认这单从未成交（%s）"
                    "→ 这是幽灵成交，撤回成交信念", th.thesis_id, _why)
                try:
                    self.db.log_risk(
                        "pending_fill_phantom",
                        "%s: %s" % (th.thesis_id, _why))
                except Exception:                # noqa: BLE001
                    pass
                return "phantom"
            logger.warning(
                "[挂单] %s 无仓可落账，但无法确认是否成交（%s）→ 本轮不动，"
                "留待自愈（不撤信念、不重挂）", th.thesis_id, _why)
            return "unknown"

        # ★ 归属证据：我那张单真的成交了吗？
        _filled_qty = await pending_own_filled_qty(
            self.ex, th.thesis_id,
            truth=getattr(self, "_order_truth_status", None))
        if _filled_qty is None:
            logger.error(
                "[挂单] %s 判定成交，但交易所查不到这张单的成交"
                "（client_id=%s）—— 那笔仓不是我们开的，不落账、不接管",
                th.thesis_id, pending_client_id(th.thesis_id))
            try:
                self.db.log_risk(
                    "pending_fill_not_ours",
                    "%s: entry=%.2f qty=%.6f"
                    % (th.thesis_id, entry, qty))
            except Exception:
                pass
            return "unknown"

        # ★★★ 2026-12-09（T202）：**认领闸**。上面那句只证明了「这张单成交过」，
        #   没有证明「这笔成交还没被认领」。02:11 的事故正是后者：一条早已
        #   平掉的 thesis 拿旧的 FILLED 记录又认领了一次，把用户手工空单的
        #   成交价 47763.20 记成了它的出场（净 -5.3185R，而那条 thesis 的
        #   入场是 46287.79 —— 差 1475 点，只有"记到别人的仓上"能解释）。
        #
        #   两个条件见模块级 `pending_claim_window` 上面那段注释。
        #   判据读不出来时不拦（拦错 = 真实成交不落账 = 仓位失去保护）。
        #   ★ 用 `DecisionEngine._xxx(self, ...)` 而不是 `self._xxx(...)`：
        #     与 `_book_thesis_exit` 同一个理由（见那里的注释）—— 十几个测试
        #     把这个函数绑到 SimpleNamespace 桩上跑，桩上没有这些方法。
        #     显式传 self 保证跑到**产品真实现**，又不用给每个桩再绑一次。
        _refuse = await DecisionEngine._pending_claim_refusal(
            self, th, _filled_qty)
        if _refuse:
            return _refuse

        side = "long" if str(th.direction).lower() == _T.UP else "short"
        now_ms = int(time.time() * 1000)
        stop = float(th.stop_price)
        target = float(th.target_price)
        # ★★ 入账数量必须是【我这张单成交了多少】，不是账户净持仓（2026-11-24）。
        #
        #   旧写法 `qty = abs(actual["qty"])` 是账户级净量：
        #     用户手工仓 0.032 + 我这单成交 0.010 → 净 0.042
        #     → 写一条 qty=0.042、open_reason='挂单成交' 的交易
        #     → 用户那 0.032 被"洗"成策略仓，它自己的入场价和止损一起消失。
        #   这正是 11-24 事故的同一族缺陷：一个来源覆盖了另一个来源。
        #   用户 2026-11-24 明确要求「已存在的单子是系统单子，属于加仓行为，
        #   当然要执行」—— 加仓要执行，但只能记自己那一份。
        book_qty = float(_filled_qty)
        if book_qty <= 0:
            logger.error("[挂单] %s 查单成交量为 %r，不落账", th.thesis_id, book_qty)
            return "unknown"
        if book_qty > qty + 1e-9:
            # 理论上不可能：我们这单的量不可能超过账户净量。
            # 出现就是数据不自洽，宁可停手也不写一个超量。
            logger.error("[挂单] %s 查单成交量 %.6f 超过账户净量 %.6f，拒绝落账",
                         th.thesis_id, book_qty, qty)
            self.db.log_risk("pending_fill_qty_inconsistent",
                             "%s: own=%.6f net=%.6f"
                             % (th.thesis_id, book_qty, qty))
            return "unknown"
        # 我这一份的成交价：账户均价里混着人工仓的成本，能查到就用自己的均价
        entry = float(getattr(th, "order_price", 0.0) or 0.0) or entry
        # ★★ 开仓手续费必须记真实值（2026-11-24 统一口径）。
        #   以前这里写死 `fee: 0.0`，于是 `close_booking()` 算净盈亏时
        #   开仓费永远是 0 —— 就算平仓路径改对了，这一侧的窟窿还在。
        #   查不到真实 commission 就按 taker 估算（保守方向：多算成本）。
        open_fee = await pending_own_fill_fee(self.ex, th.thesis_id)
        if open_fee <= 0:
            try:
                _is_spot = bool(getattr(self.tcfg, "is_spot", False))
                _rate = self.tcfg.taker_fee_for(_is_spot)
            except Exception:
                _rate = 0.0005
            open_fee = abs(book_qty * entry * _rate)
            logger.warning(
                "[挂单] %s 查不到开仓真实手续费，按 taker %.4f%% 估算为 %.6fU",
                th.thesis_id, _rate * 100.0, open_fee)
        else:
            logger.info("[挂单] %s 开仓手续费（交易所真实值）%.6fU",
                        th.thesis_id, open_fee)
        try:
            self.db.log_trade({
                "symbol": self.tcfg.symbol, "side": side, "qty": book_qty,
                "entry_ts": now_ms, "entry_price": entry,
                "stop_price": stop, "target_price": target,
                "fee": open_fee, "open_reason": PENDING_FILL_REASON, "paper": 0,
                "strategy": self.tcfg.strategy, "origin": "system",
                # ★★ T161：同一笔真实成交只许记一行。
                #   挂单策略的身份是**它自己那份 thesis**：一个 thesis 至多
                #   对应一笔真实持仓。12-05 那笔空仓被记了两次（id 93/94），
                #   两次的 entry_ts 差 10 分钟（重挂单时刻）—— 所以按时间戳
                #   去重根本拦不住，只有 thesis 身份拦得住。
                # ★ 2026-12-09（T202）：「这笔成交认领过没有」的读端
                #   （`_claimed_fill_row`）按**同一个** key 反查账本。
                #   写读两处都调 `pending_fill_key()` —— 一处改、另一处没改
                #   就会让认领闸静默失效（回到"每次 FILLED 都放行"）。
                "fill_key": pending_fill_key(th.thesis_id),
                # ★ 2026-12-08（修复 1c）：thesis 归属必须落库。只记在内存里
                #   没用 —— pos 每 5 分钟从这行账重建一次，归属就丢了。
                "thesis_id": str(th.thesis_id),
                "kind": str(getattr(th, "kind", "") or ""),
                "max_hold_bars": self.tcfg.max_hold_bars})
        except Exception as e:
            logger.error("[挂单] %s 成交落账失败：%s", th.thesis_id, e, exc_info=True)
            self.db.log_risk("pending_fill_book_error",
                             "%s: %s" % (th.thesis_id, str(e)[:200]))
            return "unknown"

        # ★ 加仓：**系统仓**同向就累加，绝不碰 `adopted_pos`（人工仓）。
        #
        #   以前这里是 `self.pos = {...}` 无条件覆盖 —— 有手工仓在时不只
        #   吞掉人工仓，还会把它的止损换成本 thesis 的止损。
        #   用户 2026-11-24：「假如已存在的单子是系统单子，属于加仓行为，
        #   当然要执行」—— 执行，而且必须记成系统仓，不是覆盖整笔仓。
        if self.pos and norm_side(self.pos.get("side")) == side:
            # ★★ 2026-12-08（修复 2）：这里必须记增量，不能记全量。
            #
            #   book_qty 是这条 thesis 的【累计】成交量（来自
            #   pending_own_filled_qty），不是「这次新成交多少」。以前无条件
            #   _push_lot(self.pos, book_qty, ...)：只要这个函数被再次调用
            #   （守卫失效时每 5 分钟一次），就再追加一整腿。
            #   生产实录：pos qty 0.02 → 0.18 → 0.26，真实持仓一直 0.02。
            #
            #   按 thesis 记「已经落账多少」，每次只补差额。重复调用差额为 0 →
            #   什么都不加。这是守卫之外的第二道保险。
            _led = self.pos.get("thesis_qty")
            if not isinstance(_led, dict):
                _led = {}
                self.pos["thesis_qty"] = _led
            _tid_k = str(th.thesis_id)
            _prev = float(_led.get(_tid_k) or 0.0)
            _add = float(book_qty) - _prev
            _led[_tid_k] = float(book_qty)
            if _add > 1e-12:
                _add_fee = (float(open_fee) * (_add / float(book_qty))
                            if float(book_qty) > 0 else 0.0)
                # ★ BOOK-1：同向加仓 = 追加一个 lot（不同价的两次成交不能被
                #   压成均价，否则 R 倍数和单腿盈亏都失真）。
                self._push_lot(self.pos, _add, entry, now_ms, fee=_add_fee)
            else:
                logger.info("[挂单] %s 这笔成交已经记过（累计 %.6f），本次不再追加",
                            th.thesis_id, float(book_qty))
            _nq = float(self.pos.get("qty") or 0.0)
            # 止损/止盈取**更近的那一条**（更保守的一侧）：
            # 加仓后暴露变大，保护必须跟着收紧的方向走，不能放宽。
            for _k in ("stop", "target"):
                _old = float(self.pos.get(_k) or 0.0)
                _new = float((stop if _k == "stop" else target) or 0.0)
                if _old > 0 and _new > 0:
                    # ★★ 2026-11-28 修复：原代码与它自己的注释**相反**。
                    #   注释写"取更近的那一条（更保守的一侧）……不能放宽"，
                    #   但写的是 long stop=min / target=max —— min 让多头止损
                    #   **更低（更松）**，max 让止盈**更远**，两条都是放宽。
                    #   空头对称地也放宽。加仓后单笔风险因此可能超出 1R 口径。
                    #
                    #   收紧口径：多头止损取 max（抬上去）、止盈取 min（拉回来）；
                    #   空头止损取 min（压下来）、止盈取 max（拉回来）。
                    if side == "long":
                        self.pos[_k] = max(_old, _new) if _k == "stop" else min(_old, _new)
                    else:
                        self.pos[_k] = min(_old, _new) if _k == "stop" else max(_old, _new)
                elif _new > 0:
                    self.pos[_k] = _new
            logger.warning("[挂单] %s 系统仓加仓：+%.6f @ %.2f → 合计 %.6f，均价 %.2f",
                           th.thesis_id, book_qty, entry, _nq, self.pos["entry"])
            # ★ OWN-1：记下这段量属于哪条预期。对账要问「这笔仓是不是我方的」，
            #   只靠 qty 猜不出来，必须有一个明确的归属标记。
            self.pos["thesis_id"] = str(th.thesis_id)
        elif self.pos:
            # 反向成交 = 先平后反手，不属于"加仓"，拒绝自动处理交人工。
            logger.error("[挂单] %s 成交方向 %s 与现有系统仓 %s 相反，拒绝覆盖",
                         th.thesis_id, side, self.pos.get("side"))
            self.db.log_risk("pending_fill_opposite_side",
                             "%s: new=%s/%s old=%s/%s"
                             % (th.thesis_id, side, book_qty,
                                self.pos.get("side"), self.pos.get("qty")))
            try:
                self.guard.position_mismatch(
                    "挂单成交方向与现有系统仓相反：%s，需人工核查" % th.thesis_id)
            except Exception:
                pass
            return "unknown"
        else:
            self.pos = {"side": side, "qty": book_qty, "entry": entry,
                        "stop": stop, "target": target, "entry_ts": now_ms,
                        # ★ 2026-12-14：形态归属落在这里，供
                        #   policy.is_public_tp_exempt 与连亏阈值覆盖按 kind 查。
                        #   ★ 修复前这里没有 kind —— 读端 p.get("kind") 恒为
                        #     None，那条豁免自写下起从未生效过。
                        "kind": str(getattr(th, "kind", "") or ""),
                        "bars": 0, "best": entry, "worst": entry, "trade_id": None,
                        "max_hold_bars": self.tcfg.max_hold_bars,
                        "open_reason": PENDING_FILL_REASON, "paper": 0,
                        # ★ B2：来源必须落在持仓对象上。否则部分减仓后
                        #   重记那一行时拿不到 origin，又会退回按
                        #   open_reason 猜来源（ERM-A4 修复在这里断掉）。
                        "origin": ORIGIN_SYSTEM,
                        # ★ OWN-1：归属标记（见加仓那一段的注释）
                        "thesis_id": str(th.thesis_id),
                        # ★ 2026-12-08（修复 2）：按 thesis 记「已落账多少」。
                        #   两条分支建出来的 pos 必须字段一致。
                        "thesis_qty": {str(th.thesis_id): float(book_qty)},
                        # ★ BOOK-1：这一腿就是一个 lot
                        "lots": [{"qty": abs(book_qty), "entry": float(entry),
                                  "ts": now_ms, "fee": abs(float(open_fee or 0.0))}],
                        "fee": open_fee}
        logger.warning("[挂单] %s 成交落账：%s %.6f @ %.2f（止损 %.2f / 止盈 %.2f）",
                       th.thesis_id, side, book_qty, entry, stop, target)
        # ★★ B-1（2026-11-29）：成交时刻必须落库。
        #
        #   `pending_thesis_store.set_fill()` 从写出来那天起**零调用**，
        #   于是生产库里 33 条 thesis 有 32 条 `filled_ts=0`。这不是
        #   「少一个统计字段」——下面那段幽灵判定正是拿
        #   `state==FILLED and not filled_ts and not self.pos` 当判据的：
        #   真实成交因为没写 filled_ts，会被当成**推断出来的假成交**
        #   直接判 CANCELLED。留痕缺失在这里变成了事实错误。
        #
        #   为什么用 `now_ms`（落账时刻）而不是交易所成交时刻：
        #   这一笔的 `entry_ts` 本来就取落账时刻（见上面 pos/加仓两处），
        #   两者必须同源，否则同一笔仓在 trades 与 pending_theses 里
        #   会有两个不同的入场时间。误差窗口 ≤ 一个轮询周期。
        try:
            self.pending.set_fill(str(th.thesis_id), now_ms, entry)
        except Exception as e:                      # noqa: BLE001
            logger.warning("[挂单] %s 写成交时刻失败：%s", th.thesis_id, e)
            try:
                self.db.log_risk("pending_set_fill_failed",
                                 "%s: %s" % (th.thesis_id, str(e)[:180]))
            except Exception:
                pass
        # 钱动了就要叫人（不节流）
        self._push(
            "【开仓·挂单成交】%s %s %.6f @ %.2f"
            % (self.tcfg.symbol, side, book_qty, entry),
            "止损 %.2f｜止盈 %.2f\n形态：%s\n预期：%s"
            % (stop, target, th.kind, th.thesis_id))
        return "booked"

    @staticmethod
    def _to_pending_bars(seq) -> list:
        """把行情池的 `Bar` 转成状态机要的 `(ts/o/h/l/c)` 形状。

        ★★ 这一步**不能省**，而且不能交给 `pending_plan._norm`。

          `feed` 的 `Bar` 是 NamedTuple，字段顺序是
              (interval_ms, open_time, open, high, low, close, volume)
          而 `pending_plan._norm` 对“没有 .ts/.o 属性”的对象按
              (ts, o, h, l, c) 取下标。

          两边一对上就是灾难：time 变成 interval_ms(3000)、open 变成
          open_time(1.7e12)、close 变成 high。不报错、不抛异常，只是所有价位
          判定全部错位。上一次这类型的错在这个项目里叫做“同一事实两个来源”，
          已经出事过 8 次。所以这里**按字段名显式取**，不靠位置对齐。
        """
        from .pending_plan import _Bar
        out = []
        for b in (seq or ()):
            if hasattr(b, "open_time") and hasattr(b, "close"):
                # ★★ 2026-12-16：volume 也带过去（「熊市1h反弹ema200做空」的
                #   30m 放量出场需要 15m 的 v；其余形态不读它，逐位不变）。
                out.append(_Bar(b.open_time, b.open, b.high, b.low, b.close,
                                getattr(b, "volume", 0.0)))
            elif hasattr(b, "ts") and hasattr(b, "c"):
                out.append(b)
            else:
                out.append(_Bar(b[0], b[1], b[2], b[3], b[4]))
        return out

    @staticmethod
    def _pending_chan_band_fn(b15):
        """给「15m回调通道多」的**通道重算**提供取值回调（T266）。

        返回 `fn(bar_ts) -> (band_lo, band60, band_hi) | None`：
        bar_ts 是某根 15m 的**开盘时刻**，返回那根**收盘之后**的三条值。

        口径（与 `multipin_plan.entry_line_at` / `MpinSeries.build` 同源）：

            e144 = ema(close@15m, 144)      e169 = ema(close@15m, 169)
            band_lo  = min(e144, e169)      band_hi = max(e144, e169)
            band60   = band_lo + 0.60 * (band_hi - band_lo)

        ★ 为什么用 `multipin.ema` 而不是在这里另写一遍：那是全仓唯一的 EMA
          实现（α=2/(N+1)，种子=序列第一根，与 kbar/lines.py 逐位一致）。
          第二份实现迟早会差几十点，而「谁在谁上方」就会判反 —— 不报错。
        ★ 为什么 LOOKBACK 是 60%：这是 A/B 选出来的定稿值（band60 +0.3918%
          > ema144 +0.2780% > band40 +0.1716%），见
          reports/chan_pb_long_params_2026-12-14.md §1.2。改它 = 换一条策略。

        ★ 惰性：回调第一次被调用时才现算 ema，并把「ts -> 三值」做成表。
          这条策略之外的形态一次都不会触发它（状态机只在 chan_pb 的
          ARMED / 成交判定里调）。

        ★ 已知近似（写在这里，别让它变成沉默的假设）：
          ema 的种子是**这段缓冲的第一根**，而生产缓冲是 deque(maxlen=400)。
          缓冲一滚，同一个 ts 算出来的 ema 会差一丁点（ema169 在 400 根后
          衰减到 1e-3 量级以下）。它只影响「重算价差几分钱」，不影响通道
          方向；要消掉它得把长历史 ema 落库，那是另一件事（见交接 T266）。
        """
        bars = list(b15 or ())
        if len(bars) < 2:
            return None
        table = {}

        def _build():
            from .multipin import ema
            closes = [float(b.c) for b in bars]
            e144 = ema(closes, 144)
            e169 = ema(closes, 169)
            for _k, _b in enumerate(bars):
                _hi = max(e144[_k], e169[_k])
                _lo = min(e144[_k], e169[_k])
                # ★★ 2026-12-15：这里原来写的是 `b`（本函数里不存在，
                #   只有上面那个推导式的循环变量叫 b）→ NameError → 被下面
                #   的 except 吞成 warning → 回调恒返回 None →「每根 15m
                #   撤单重挂 / 买点失效作废 / 按新通道成交」三条规则静默
                #   关闭，成交价退回计划价。变量名必须与 enumerate 的目标
                #   (_k, _b) 一致。
                table[int(_b.ts)] = (_lo, _lo + 0.60 * (_hi - _lo), _hi)
            return table

        def _fn(bar_ts):
            if not table:
                try:
                    _build()
                except Exception as e:            # noqa: BLE001
                    # ★★ 2026-12-15：这里原来是 warning。它吞掉过一个真实
                    #   NameError（table[int(b.ts)] 的 b 在本函数里不存在），
                    #   后果是**三条规则静默关闭**：每根 15m 收盘撤单重挂、
                    #   买点失效作废、按新通道成交 —— 成交价退回计划价。
                    #   而日志里只有一行「本轮不重算」，读起来像一次偶发
                    #   抖动。通道重算失败 = 这条策略退回「挂在过期价上」，
                    #   属于执行语义失效，必须在 ERROR 可见，不许降级。
                    logger.error(
                        "[挂单] 通道重算失败：15m回调通道多的「撤单重挂 / "
                        "买点失效作废 / 按新通道成交」三条规则本轮全部失效，"
                        "成交价将退回计划价：%s", e)
                    return None
            return table.get(int(bar_ts or 0))

        return _fn

    async def _apply_pending_action(self, act, thesis_obj, bar_ts: int) -> bool:
        """把一条动作真正落地。返回 True = 已执行（或已按 dry-run 记账）。

        ★ 幂等：`put_action` 返回 False 表示这批动作以前算出来过
          （进程重启后重算同一根 K），此时直接跳过执行。
        """
        tid = str(getattr(act, "thesis_id", "") or "")
        kind = str(getattr(act, "kind", "") or "")
        if not kind:
            return False
        try:
            fresh = self.pending.put_action(
                thesis_id=tid, kind=kind, state_after=str(getattr(act, "state_after", "") or ""),
                bar_ts=bar_ts, price=float(getattr(act, "price", 0.0) or 0.0),
                payload=getattr(act, "to_dict", lambda: {})())
        except Exception as e:
            logger.error("[挂单] 记动作失败 %s %s：%s", tid, kind, e)
            return False
        if not fresh:
            return False                # 幂等：这条动作已经处理过

        dry = self._pending_is_dry()
        if dry:
            logger.info("[挂单][dry-run] %s %s %s @ %.1f（只记计划，不挂单）",
                        tid, kind, getattr(act, "side", ""), float(getattr(act, "price", 0.0) or 0.0))
            self.pending.mark_applied(tid, kind, bar_ts)
            return True

        try:
            if kind == "place_order":
                # ★ 下单没成 → 这条动作**不能**记成已执行。
                #
                #   以前无论成败都往下走到 `mark_applied`，于是交易所那头
                #   什么都没有、库里写着「已挂单」。状态机接着按 K 线判成交，
                #   一路推出幽灵平仓单（2026-11-24：15 条 thesis 全部如此）。
                #   留一个「未 applied」的动作，上层才能把状态退回 EXPECTED。
                if not await self._pending_place(act, thesis_obj):
                    return False
            elif kind == "cancel":
                # ★ B5（2026-12-08 审计）：撤单没成 -> 不许记成已执行，
                #   否则那张单留在交易所变成没人管的孤儿单。
                # ★★ 2026-12-09（T202/R4）：把 thesis 传进去 —— 撤单时
                #   发现「其实已成交」必须**当场落账**，落不了就不许推进
                #   终态（否则进了终态、成交没落账）。
                if not await self._pending_cancel(act, thesis_obj):
                    return False
            elif kind == "close":
                # ★ B5：没真平仓（拒绝平别人的仓 / 接管仓差额待归因）->
                #   不许 mark_applied，thesis 必须留在未完成态等人处置。
                if not await self._pending_close(act, thesis_obj):
                    return False
            else:
                logger.warning("[挂单] 未知动作 %r（%s），已记录但未执行", kind, tid)
                return False
            self.pending.mark_applied(tid, kind, bar_ts)
            return True
        except Exception as e:
            logger.error("[挂单] 执行动作失败 %s %s：%s", tid, kind, e, exc_info=True)
            self.db.log_risk("pending_action_error",
                             "%s %s: %s" % (tid, kind, str(e)[:200]))
            return False

    # ---------------- 挂单策略：仓位与执行 ----------------

    def _sizing_capital(self, params: Any = None) -> float:
        """S5：这一笔定仓用的风险本金 = min(配置本金, 实时权益)。

        唯一实现是模块函数 `_effective_capital`（`_pending_size` 直接调它，
        桩上没有本方法也不会 AttributeError）。
        """
        return _effective_capital(self, params)

    def _pending_size(self, entry: float, stop: float,
                      order_type: str = "",
                      risk_scale: float = 1.0,
                      min_qty: float = 0.0,
                      position_mult: float = 1.0,
                      out: Optional[Dict[str, Any]] = None
                      ) -> Tuple[float, str]:
        """按**项目已定的仓位口径**算一笔挂单的手数。返回 ``(qty, 拒绝理由)``。

        Args:
            risk_scale: 这笔单占**全额风险**的几成。默认 1.0（= 全额）。
                ★ 反包三档必须传 1/3：三档同时挂出时，若各吃满额风险，
                  合计敞口是 `sizing.risk_pct` 的 3 倍（生产 10.10% → 30.30%）。
                  系数由 `engulf.risk_scale_for(kind)` 唯一决定，
                  这里**不许**自己再写一遍判据。
            position_mult: 这条形态的**仓位系数**（1.0 = 全额，0.5 = 半仓）。
                ★ 与 `risk_scale` 是**两个概念**：`risk_scale` 编码档数
                  （决定手数兜底口径），`position_mult` 只缩放风险预算。
                  把半仓写进 `risk_scale` 会让兜底口径静默切换（见
                  `pending_plan.position_mult_for` 的注释）。
                  默认 1.0 = 与改前逐字一致。
            min_qty: 手数兜底（BTC）。0 = 不兜底。
                ★ 由 `sizing.min_order_qty(capital, tranches)` 唯一决定，
                  按本金比例跟随（100U → 单笔 0.03 / 三档各 0.015）。
                  **不在这里算** —— 兜底是仓位口径的一部分，必须和定仓同源。

        ★★ 唯一口径是 `sizing.plan_position()` —— 我不是"参考"它，是把
          判定权完全交给它。这里只额外做**交易所规格**那一层（步长取整、
          最小名义复查），因为那是币安的一手/最小额，不是风控口径。

        ★ 为什么必须这么改（2026-11-17 修正的一个真缺陷）：
          上一版我写了

              notional = min(risk_usd / stop_frac, margin_cap x leverage)

          也就是**把保证金上限当成"夹一下"**。但项目规则（sizing.py 模块
          docstring §3.1）明确写的是「仓位由风险定仓，保证金比例只是
          **上限校验**，不参与定仓」，并给了理由：夹完之后的止损距离会落到
          双边手续费+滑点的噪音里。两条实现给出相反答案 —— 实测同一批
          11 条真实计划：

              plan_position()    → 0/11 可开（保证金 27.0~76.6U 超上限 20U）
              _pending_size()    → 11/11 可开，但**实际风险只有 0.45~1.31U**
                                   而配置说 2U

          也就是说：看着像在下 5% 风险的仓，实际一半都不到，而且不报错。
          这就是这个项目反复吃亏的「同一件事两个来源」。现在只留一个来源。

        ★ 50U 本金下的真实约束（写在这里免得下次又去猜）：

              能开仓 ⟺ 止损% ≥ 单笔风险% ÷ (保证金上限% × 杠杆)

          本金在不等式两边约掉了 —— 所以「本金加大」并不能让窄止损变得可开，
          除非同时动这三个量里的某一个。
        """
        entry = float(entry or 0.0)
        stop = float(stop or 0.0)
        # ★ 风险系数**先校验**：0 或负数会让 `R / (风险距离 x scale)` 变成
        #   inf 或负数，而那是"下了一张天上掉下来的单"。宁可当场拒。
        _scale = float(risk_scale)
        if not (_scale > 0):
            return 0.0, "风险系数非法：%r（必须 > 0）" % (risk_scale,)
        # ★ 仓位系数同样先校验：<= 0 会把手数算成 0 或负数，
        #   而「下了一张天上掉下来的单」比拒单危险得多。
        _pos_mult = float(position_mult)
        if not (_pos_mult > 0):
            return 0.0, "仓位系数非法：%r（必须 > 0）" % (position_mult,)
        if entry <= 0 or stop <= 0:
            return 0.0, "计划缺少入场价或止损价（entry=%r stop=%r）" % (entry, stop)
        stop_frac = abs(entry - stop) / entry
        if stop_frac <= 0:
            return 0.0, "止损距离为 0：这笔单没有任何保护"

        # ★★ 成本必须进风险预算。
        #
        #   只用 `R ÷ 止损距离` 定仓时，止损被打时亏的是
        #   「风险 + 手续费 + 滑点」，不是 R。实测 11 条真实计划：
        #   用形态止损定仓时实际亏 2.61~3.74 倍 R（手续费占风险 31%~87%）。
        #
        #   口径：`round_trip_costs()`就是成本的唯一来源，
        #   与 `plan_prices()` 同一个函数 —— 不允许各算一份。
        from .pending_plan import PendingParams, round_trip_costs
        try:
            _cw, cost_pts = round_trip_costs(
                entry, (order_type or "LIMIT").upper(), PendingParams())
        except Exception:
            logger.warning("[挂单] 成本口径不可用，拒绝开仓", exc_info=True)
            return 0.0, "成本口径不可用，拒绝开仓"
        cost_frac = cost_pts / entry if entry else 0.0
        # 风险预算 = 止损距离 + 成本。两者合起来才是「最坏亏 R」。
        risk_frac = stop_frac + cost_frac

        # ★ 取数必须走 `_sizing_params()`，不要直接 `self.settings.sizing()`。
        #
        # ★★ 2026-12-03（SIZE-CAP）更正：这段注释原来写的是
        #   「`_sizing_params()` 还带 `sizing.margin_cap_pct`（100%）」——
        #   **那是假的**。`_sizing_params()` 在有 settings 时直接
        #   `return settings.sizing()`，而 SettingsStore.sizing() 只有 3 个键，
        #   margin_cap_pct 从来不在里面。所以这一行下面
        #   `params.get("sizing.margin_cap_pct", ...)` 的**默认值**才是生效值，
        #   它当时是 100.0，而配置页显示的 40U 从来没生效过。
        #   现在两边都取 `sizing.DEFAULT_MARGIN_CAP_PCT`（40%）。
        params = self._sizing_params()
        if params is None:
            return 0.0, "仓位参数不可用（读不到 Web 配置），拒绝开仓"

        try:
            from .sizing import (DEFAULT_MARGIN_CAP_PCT, SizingConfig,
                                 plan_position, resolve_leverage)
            # ★★ `risk_scale` 必须缩**风险预算**（`risk_pct`），
            #    绝不能去改传给 `plan_position()` 的止损距离。
            #
            #    为什么：`plan_position(cfg, stop_distance_pct)` 里那个
            #    止损距离是**两个用途共用**的 —— 定仓（`notional = R / 止损%`）
            #    和爆仓安全检查（「止损% 不得超过 d_max」「爆仓缓冲 >= 倍数」）。
            #    拿它当缩仓旋钮，就等于告诉风控「这笔单的止损是 3 倍远」，
            #    于是安全检查按 3.215% 判、超过 1.800% 上限 → 直接拒单。
            #
            #    ★ 这条踩过两次，两个方向都错了一遍：
            #      · 写成 `risk_frac * _scale`（乘）：scale=1/3 时止损距离被
            #        **压小**，手数反而**放大 3 倍**（保证金 465U → 1399.69U）。
            #      · 写成 `risk_frac / _scale`（除）：手数对了，但误触爆仓闸。
            #      正解是「风险小 3 倍，止损还是那个止损」—— 改 `risk_pct`。
            #
            #    系数 1.0 时 `risk_pct` 原样不变，行为与改前逐字一致。
            # ★★ 2026-12-17 用户裁决 S5：「风险预算跟随实时权益
            #   （capital = min(配置本金, 实时权益)）」。
            #   配置本金是上限（不因权益上涨放大）；权益低于配置本金时按权益缩，
            #   亏损自动降风险预算。权益未知/过期 → 退回配置本金（见 _effective_capital）。
            _cap_cfg = float(params["sizing.capital"])
            capital = _effective_capital(self, params)
            if capital < _cap_cfg - 1e-9:
                logger.info("[定仓] S5 风险本金跟随实时权益：配置 %.2fU → 采用 %.2fU"
                            "（实时权益 %.2fU）",
                            _cap_cfg, capital,
                            float(getattr(self, "_last_equity", 0.0) or 0.0))
            _margin_cap_pct = float(
                params.get("sizing.margin_cap_pct", DEFAULT_MARGIN_CAP_PCT))
            # ★★ 2026-12-04（用户裁决「去掉 22X 和 83X 之类的硬杠杆倍数」）：
            #
            #   这里原来是 `float(params["sizing.leverage"])` —— 也就是页面
            #   保存的那个数（生产是 83）。而止损它是**倒推**的：
            #   `d_max = (1/L − mmr)/2.5`、`stop = px×(d_max − 成本)/100`。
            #   再拿 stop 去调 `resolve_leverage()` 反推杠杆，
            #   `safe = 1/(2.5×stop% + mmr)` 恰好还原成 L —— 恒等式。
            #
            #   结果就是「杠杆永远等于上限、止损永远等于上限允许值」，
            #   行情怎么变都不动。生产实证：44 条三引线的止损是
            #   1.5464%~1.5466%（22x 档），83x 时变 0.2100%（106.73 点）。
            #
            #   现在 R 由结构位与波动率定（`plan_prices` 甲方案），杠杆是
            #   `min(物理上限, 1/(2.5×R% + mmr))` 的**结果**。所以这里只夹
            #   交易所物理上限 —— 那不是策略参数，是「报单能不能成功」。
            lev_cap = _EXCHANGE_MAX_LEVERAGE
            # ★★ 只有反包K 允许「装不下就压风险」（用户 2026-11-26 裁决，
            #    方案甲-2）。原有三条形态必须保持老契约「风险恰好用满 R，
            #    装不下就拒单」—— 否则 `qty × (止损+成本) = R` 这条被测试
            #    钉死的不变式会破（实测 2U 被压成 0.94U）。
            #
            #    kind 从 `out` 里取：`_gate_pending_size` 在调用前把
            #    `intent.meta["kind"]` 写进了 ctx —— 那是闸门之间传数据的
            #    唯一通道（ctx 的设计用途就是它）。从 `thesis_id` 解析是
            #    错的做法：拼接字符串，改命名格式就静默失效。
            # ★★ 2026-12-03 用户裁决：**所有形态**都允许压风险。
            #
            #   原话：「你非得打满止损 20U 吗…第二条仓只有 60U 就用 60U，
            #   只有 30U 就用 30U，除非小于 20U」「防止除了信号没钱开仓，
            #   那我们生产跑测试的意义就没了」。
            #
            #   所以 20U 是**上限/目标**，不是必须打满的量：
            #   保证金够多少就用多少，压小只记痕、不拒单。
            #   原来只给反包K 开这个口子，其余形态一律拒单 ——
            #   结果就是「有信号但没钱 → 不开」，正是用户要消灭的那种。
            _allow_shrink = True
            # ★★★ 拆开两个语义（2026-12-03）—— 这是本文件最危险的一处。
            #
            #   原来只有**一个**布尔量 `_allow_shrink`，它同时是：
            #     (a) 装不下时压风险还是拒单
            #     (b) **读哪个风险键**（反包专属 or 共用）
            #   「同一字段两个语义」是本项目栽过十次的形状。
            #
            #   用户裁决把 (a) 改成「全部形态都压」之后，如果直接复用同一个
            #   布尔量，(b) 就会让三引线/倒V/EMA 拒绝**静默改用**反包的
            #   20U 预算 —— 而测试 `test_三引线不受专属键影响` 早就写着：
            #   「若哪天有人把它改成『有专属键就用』，三条形态会静默改用
            #   反包的风险预算」。我上一轮正是这么改的，被这条测试拦下。
            #
            #   所以：预算键只看 **kind 是不是反包**，与缩仓策略无关。
            _is_engulf_kind = (str((out or {}).get("kind") or "") ==
                               _engulf_kind())
            # 这一笔的风险预算（U）= 本金 x 风险% x 档位系数。
            # 用户口径是「最多损失 20U」，所以它同时是**上限**。
            # ★★ 风险预算按**形态**选键，不用一刀切。
            #
            #    `sizing.risk_pct` 是共用键（三引线/倒V/EMA 拒绝 都在实盘用它）。
            #    反包K 要 20U 而老形态要 8U —— 共用一个键就必然互相改：
            #    实测把共用键从 8.0 抬到 20.0，老形态在 0.5% 止损带仓位
            #    放大 1.90 倍、0.3% 带由能开变拒单。所以反包K 走独立键
            #    `sizing.risk_pct_engulf`，0/缺省 = 回落共用键（行为逐字不变）。
            _risk_pct = float(params["sizing.risk_pct"])
            if _is_engulf_kind:
                _own = float(params.get("sizing.risk_pct_engulf") or 0.0)
                if _own > 0:
                    _risk_pct = _own
            _risk_budget = capital * _risk_pct / 100.0 * _scale * _pos_mult
            # ★★ 杠杆由**止损距离**推出来，不是配置里的固定值。
            #
            #    用户 2026-11-26：「杠杆是结果不是前提…先算出止损位」。
            #    同一个风险预算下，止损越窄 → 名义仓位越大 → 需要越高杠杆。
            #    固定 22 倍只对「止损 >= 0.36%」成立，窄止损时保证金装不下。
            #
            #    裁决见 `sizing.resolve_leverage()`：
            #      杠杆 = min(配置上限, 安全上限)
            #      风险 = min(预算, 装得下的量)   ← 装不下就压风险，不拒单
            lp = resolve_leverage(_risk_budget, risk_frac * 100.0,
                                  capital, lev_cap,
                                  allow_shrink=_allow_shrink)
            if not lp.ok:
                return 0.0, "杠杆不可行：%s" % (lp.reason or "参数非法")
            if lp.risk_capped:
                # ★ 风险被压小必须留痕：否则「单笔最多亏 20U」在窄止损上
                #   会静默变成 11U，看日志的人只会以为赚得比预期少。
                logger.info("[杠杆] %s（本金 %.1fU，上限 %g 倍）",
                            lp.reason, capital, lev_cap)
            # 把**实际采用**的风险折回 risk_pct，让 plan_position 全链路
            # （定仓 / 红线 / 保证金复查）都用同一个数。
            _eff_risk_pct = (lp.risk_usd / capital * 100.0) if capital else 0.0
            cfg = SizingConfig(
                capital=capital,
                risk_pct=_eff_risk_pct,
                # ★ 杠杆也是这一笔的实际值，不是配置值。
                #   `derive()` 用推爆仓距离、`plan_position` 用推保证金 ——
                #   两处都必须看到真实杠杆，否则安全检查会按错的杠杆判。
                leverage=lp.leverage,
                # 保证金上限：与守卫同一份（默认 100% = 不额外截断）。
                margin_cap_pct=_margin_cap_pct)
            # ★ 传入的是**含成本**的风险距离 —— 这才是真正会亏的那个量。
            #   计划层已把止损往里让出成本（d_max - cost），
            #   所以 risk_frac ≈ d_max，正好贴着爆仓安全上限，不会超。
            #   ★ 这里必须传**真实**止损距离，不许再乘除任何系数 ——
            #     缩仓已经由上面的 `risk_pct` 完成。
            #
            # ★★ 手数兜底也在这里一次性算完（`plan_position` 内部完成取整与
            #    保证金复查），因为兜底会**改变实际风险**，必须和定仓同源。
            #    以前这里是 `int(notional/entry/step)*step` 自己取整的，
            #    那样兜底就得多写一份取整逻辑 —— 两份逻辑迟早漂移。
            step_now = float(self._qty_step() or 0.0)
            pp = plan_position(cfg, risk_frac * 100.0,
                               price=entry, qty_step=step_now,
                               min_qty=float(min_qty or 0.0),
                               max_risk=_max_risk_share(
                                   float(cfg.capital), _scale))
        except Exception as e:
            return 0.0, "仓位参数不可用：%s" % str(e)[:120]
        # ★ 杠杆必须被看到：`_gate_pending_margin` 要用它算保证金，
        #   `_place_pending_order` 要按它去交易所设杠杆（否则 55 倍下
        #   宽止损会先爆仓后止损）。`out` 由调用方传同一个 ctx 进来。
        if out is not None:
            out["leverage"] = float(lp.leverage)
            out["risk_usd"] = float(lp.risk_usd)
            out["leverage_reason"] = str(lp.reason or "")
            out["stop_pct"] = float(risk_frac * 100.0)
            # ★ S5 留痕：这一笔用的是哪个本金（配置 / 实时权益取小）——
            #   不写出来，界面/复盘只看到手数变小，看不出是权益缩了。
            out["capital_used"] = float(capital)
            out["capital_configured"] = float(_cap_cfg)
            out["equity_live"] = float(getattr(self, "_last_equity", 0.0) or 0.0)

        # ★★ 兜底使实际风险超过设定 R 时，必须**留下痕迹**。
        #
        #   用户 2026-11-26 明确要求「小于则取兜底」，所以这里不拒绝 ——
        #   但兜底是**体验**要求（0.01 手没感觉），R 是**风险**要求。
        #   两者冲突时选择兜底，就必须让看日志的人知道这一笔真亏的比配置多，
        #   否则「单笔风险 20U」会变成一句假的承诺（实测三引线会到 28.2U）。
        _risk_cfg = float(cfg.capital) * float(cfg.risk_pct) / 100.0
        # ★★ 2026-12-01：把「这一笔的实际风险 / 设定上限」交给撤单凭证。
        #
        #   为什么必须在这里写：撤人工单的红线判据是「本笔风险是否已超设定」，
        #   而这个数**只有这里算得出来** —— 兜底会改变实际风险，配置里看不到。
        #   在下游重新估一个就是同一件事两个来源；09:00 那笔单正是
        #   「这里算出 19.3U、下游压根没用」的形状。
        #
        #   实际风险取哪个：兜底生效时取 `pp.risk_at_floor`（真正会亏的那个数），
        #   否则取 `lp.risk_usd`（计划风险）。两者都不等于配置值，这是重点。
        if out is not None:
            out["risk_actual"] = (float(pp.risk_at_floor) if pp.floor_applied
                                  else float(lp.risk_usd))
            # ★★ 这一笔的定仓过程必须**留痕到决策行**（用户 2026-12-03：
            #   「把每次开仓实际计算的过程和结果显示在界面上」）。
            #   不在这里留就得在决策行重算 —— 而中间量（装不下压了多少、
            #   兜底改了多少）只有这里算得出来，重算就是第二个来源。
            # ★ 防御式调用：单测里大量伪造引擎（`types.SimpleNamespace`）
            #   直接调这条定仓路径，没有本方法。上一轮 `cur15` 已经因为
            #   直接访问属性把 9 条测试弄红过一次 —— 同一个教训不吃第二遍。
            _remember = getattr(self, "_remember_sizing", None)
            if callable(_remember):
                _remember(out, cfg)
            # ★★ 2026-12-03（用户裁决 B）：撤人工单的红线改用**硬上限**，
            #    不再是软预算。
            #
            #    用户原话（选项 B）：「放宽撤人工单红线，允许 8U~20U 之间
            #    也撤单放行」。
            #
            #    原来这里传的是 `capital × risk_pct`（三引线 8U），于是：
            #      · 窄止损（1.079%）下按 8U 只能算 0.0125 手，
            #      · 低于最小兜底 0.03 手 → 取兜底 → 实际风险 19.19U，
            #      · 红线「本笔风险 > 设定 8U」必然拒绝，
            #      · → 挂单未成功 → 退回 EXPECTED → 5 分钟后再来一遍。
            #    实测 12-02 23:00~23:55 每轮重试、一次都没挂出去。
            #    而用户授权的原话是「差钱就撤」—— 这条授权被自己废掉了。
            #
            #    现在红线 = `sizing.max_risk_usd()`（100U 本金 → 20U），
            #    即用户定的「最多亏损 20U」那条**真**红线；8U 软预算保留在
            #    `risk_budget` 里，只用于留痕（超了照旧告警），不再有否决权。
            #
            #    ★ 这不是放弃风控：20U 之上的仍然拒绝。20U 是上限，不是目标。
            out["risk_cap"] = float(_max_risk_share(float(cfg.capital), _scale))
            out["risk_budget"] = float(_risk_cfg)
            out["risk_floor_applied"] = bool(pp.floor_applied)
        if pp.floor_applied and pp.risk_at_floor > _risk_cfg + 1e-9:
            logger.warning(
                "[仓位] 兜底使实际风险 %.1fU > 设定 R %.1fU（手数 %.4f 来自兜底）："
                "止损 %.3f%% 太窄，风险定仓只给出 %.4f",
                pp.risk_at_floor, _risk_cfg, pp.qty,
                float(pp.stop_distance_pct),
                (float(pp.notional) / entry) if entry else 0.0)

        # ★ 判定权在 plan_position：它说不行就是不行，这里不许"夹一下再说"。
        if not pp.ok:
            return 0.0, "风控拒绝：%s" % "；".join(pp.reasons)

        # ---- 以下才是这一层独有的：交易所规格 ----
        notional = float(pp.notional)
        if notional <= 0:
            return 0.0, "风控算出名义为 0（本金过小或止损距离异常）"
        step = float(self._qty_step() or 0.0)
        if step <= 0:
            return 0.0, "步长为 0，无法取整"
        # ★ 手数**直接用 plan_position 的结论**，这里不再自己取整。
        #   以前这一段是 `int(notional/entry/step)*step` —— 那是「同一件事
        #   两个来源」：兜底在 plan_position 里做、取整在这里做，
        #   两份逻辑一漂移，就会出现「算出来的手数」和「挂出去的手数」不一致，
        #   而且不报错。
        qty = round(float(pp.qty), 10)
        if qty <= 0:
            return 0.0, ("取整后为 0（名义 %.2fU / 价 %.1f / 步长 %r）"
                         % (notional, entry, step))
        real_notional = qty * entry
        if real_notional < self._min_notional():
            return 0.0, ("取整后名义 %.2fU 低于最小下单 %.2fU"
                         % (real_notional, self._min_notional()))
        # ★ 名义与保证金一律按**实际手数**重算并回报，不用 pp 里按风险倒推的
        #   那个数 —— 兜底生效时两者不再相等，用旧数会把账记错。
        margin = real_notional / max(float(cfg.leverage), 1e-9)
        return qty, ""

    async def _pending_place(self, act, thesis_obj) -> bool:
        """挂一张单。仓位来自 `_pending_size`，不在这里算任何数。

        Returns:
            True  = 这张单**真的挂出去了**（交易所接受了）。
            False = 没挂出去（安全闸拦下 / 仓位不可行 / 交易所拒绝）。

        ★ 为什么必须返回这个布尔（2026-11-24 生产事故）：

          以前这个函数是 `-> None`，所有失败分支都只是「打个日志 + return」。
          于是上层 `_apply_pending_action` 无从区分「挂上了」和「没挂上」，
          照样 `mark_applied` + 把 thesis 写成 ARMED。而状态机的下一步
          是按**K 线**判成交的（`_fill_condition` 只看价格有没有走到挂单价），
          它不会去问交易所「我那张单还在吗」。

          实测：-4015 让每一张单都挂不出去，但 18 条 thesis 里 15 条都被
          推成了 FILLED 又平掉 —— 全是没有成交基础的幽灵动作。

          失败必须是**可观测的返回值**，不能只活在一行日志里。
        """
        tid = str(getattr(act, "thesis_id", "") or "")
        price = float(getattr(act, "price", 0.0) or 0.0) or float(thesis_obj.order_price)
        stop = float(thesis_obj.stop_price)

        # ★★ 2026-11-24 BUS-A：拦截与下单搬进**出站路由层**。
        #
        #   改之前是三段 if 平铺在这个函数里：
        #       guard.can_open()  →  _pending_size()  →  ex.place_order()
        #   同样的逻辑在另外三条开仓路径上各写了一遍，而且已经漂移过：
        #   2026-11-17 挂单路径**漏了** guard.can_open()，于是数据源 DOWN、
        #   日亏损上限、连亏冷却、熔断、持仓不一致这些保护在最新那条策略上
        #   全部静默失效，且不报错。
        #
        #   现在三关变成三个**具名闸门**，顺序在 `_pending_router()` 里一眼可数。
        #   行为零变化：每个闸内部的日志、risk 事件、返回语义全部逐字保留，
        #   连"闸门抛异常要冒到上层记 pending_action_error 并让动作不算已执行"
        #   这条也保留（路由层不吞异常，见 order_router 模块注释）。
        intent = EntryIntent(
            strategy=str(self.tcfg.strategy or "pending"),
            side=norm_side(getattr(act, "side", "")),
            entry=price, stop=stop,
            target=float(getattr(thesis_obj, "target_price", 0.0) or 0.0),
            order_type=str(getattr(act, "order_type", "") or "LIMIT").upper(),
            client_id=pending_client_id(tid),
            reason=str(getattr(act, "reason", "") or ""),
            thesis_id=tid,
            bar_ts=int(getattr(act, "bar_ts", 0) or 0),
            # ★ 风险系数按 **kind** 定（反包三档各 1/3）。
            #   必须走 `engulf.risk_scale_for` 这个唯一来源，不许在这里
            #   再写一遍 `1/3 if kind == ...` —— 那正是「同一事实两个来源」，
            #   改一处忘一处时敞口会静默翻三倍。
            #
            # ★ 手数兜底按 **kind + 配置本金** 定（100U 时单笔 0.03 /
            #   三分档各 0.01，按本金等比缩放）。档数由风险系数反推。
            #   ★ `_capital_or_zero` 而不是直接 `_sizing_params()`：这是
            #     下单路径，读配置失败要退化成「不兜底」，不能抛异常。
            meta={"risk_scale": _risk_scale_for(
                getattr(thesis_obj, "kind", "")),
                # ★ 仓位系数按 kind 定（三引线/倒V 半仓）。
                #   与 risk_scale 分开存：那个管档数，这个管预算。
                # ★★ 再乘样本模式的折数（模式打开时再半仓）。两者**相乘**，
                #   用 `pending_plan.sample_position_scale` 一处算，
                #   不在调用点写 `* 0.5` —— 否则「模式关了还在减半」这种
                #   错要靠日志才能发现。
                "position_mult": _P_sample_scale(
                    getattr(thesis_obj, "kind", ""),
                    bool(_sample_mode_state(self).get("on"))),
                "min_qty": _min_qty_for(
                    getattr(thesis_obj, "kind", ""),
                    _capital_or_zero(self)),
                # ★ 形态名必须带下去：`_gate_pending_single_position` 要按
                #   kind 判断「单仓门只对反包K 生效」。从 `thesis_id` 里解析
                #   是最糟的做法 —— 那是拼接字符串，改命名格式就静默失效，
                #   而失效方向恰好是「少拦了一道」，不会报错。
                "kind": str(getattr(thesis_obj, "kind", "") or ""),
                # ★★ T189（2026-12-08）：抬价重挂要**沿用原单手数**。
                #   动作上带了 qty 就压给仓位闸（见 `_gate_pending_size`），
                #   没带（0）就照老规矩现算 —— 既有调用点行为逐字不变。
                "fixed_qty": float(getattr(act, "qty", 0.0) or 0.0)},
        )
        # ctx 只承载"闸门之间要传递的数据"（手数），不放任何交易状态。
        ctx = {"qty": 0.0, "size_why": ""}
        # ★ F9（2026-11-24 审查）：**先清空再路由**。
        #   以前只在路由返回后才赋值，而路由层刻意不吞异常
        #   （见 order_router 模块注释）。于是路由抛异常时 `_last_route`
        #   仍是**上一条 thesis** 的拒绝原因，上层 3245 行读到它，
        #   就把别人的闸门名字写进了这一条的决策行 —— 一条张冠李戴的
        #   "证据"比没有证据更糟，排查时会一路追错方向。
        #   清空之后，上层走的是那句诚实的兜底文案。
        self._last_route = None
        # ★ MGN-3：手数与 `_last_route` **同时清空、同时赋值**。
        #   只清 `_last_route` 不清手数，就会出现「闸门名字是这一条的、
        #   手数是上一条的」——F9 已经因为同类串台追错一次方向。
        self._last_route_qty = 0.0
        res = await self._pending_router().route(intent, ctx)
        # ★ BUS-B：把路由结果留在引擎上，让上层能把**是哪道闸拦的**写进决策。
        #   这是"拒绝也必然产出一条决策"的传话通道：路由层不碰数据库
        #   （它只做编排），落库仍然只有引擎一个写入口。
        self._last_route = res
        self._last_route_qty = float(ctx.get("qty") or 0.0)
        return res.placed

    # ---------------- 挂单路径的闸门与下单动作 ----------------
    def _pending_router(self) -> OrderRouter:
        """挂单开仓的拦截链。**顺序即优先级，改顺序等于改风控。**

        1. 无人值守闸 —— 数据源/日亏损/连亏/熔断/持仓不一致
        2. 仓位闸     —— `sizing.plan_position()` 唯一口径 + 交易所规格
        3. 可用保证金闸 —— 账户付得起吗；不够先撤外来占位单（MGN-2）
        4. 下单       —— 只有前面的闸都放行才会执行

        ★ 为什么可用保证金闸必须排在仓位闸**之后**：
          它要用仓位闸算出来的手数（`ctx["qty"]`）去算"需要多少保证金"。
          排在前面就只能算用配置本金估的缺口，那和真实手数不是一个数。

        ★ 为什么必须排在**下单之前**（而不是等交易所回 -2019）：
          2026-11-25 生产上每一笔挂单都被 -2019 拒绝，而系统每 5 分钟
          重试一次、每次只落一行 ERROR，永远不恢复 —— 因为占住保证金的
          是别人的单，不清理就永远不会变得够用。

        每次调用现建一个（闸门是绑定方法，构造成本可忽略；
        缓存反而会让"配置改了但链还是旧的"这种问题重新出现）。
        """
        return OrderRouter(
            gates=[self._gate_pending_unattended,
                   self._gate_pending_same_dir,
                   self._gate_pending_single_position,
                   self._gate_pending_size,
                   self._gate_pending_margin],
            placer=self._place_pending_order)

    async def _gate_pending_unattended(self, intent, ctx) -> Optional[GateResult]:
        """无人值守闸：只在**开仓**时拦，撤单/平仓绝不能过这道闸。

        熔断期间反而是最需要能平仓的时候。
        """
        if self.guard is None:
            return None
        g_ok, g_why = self.guard.can_open()
        if g_ok:
            return GateResult(gate=GATE_UNATTENDED, ok=True)
        logger.warning("[挂单] %s 被安全闸拦下，不挂单：%s", intent.thesis_id, g_why)
        self.db.log_risk("pending_blocked_by_guard",
                         "%s: %s" % (intent.thesis_id, g_why))
        # 节流：熔断/连亏这类闸会一直拦，每轮推一条等于把频道静音
        self._push("【拒单】被安全闸拦下", "%s\n%s" % (intent.thesis_id, g_why),
                   key="pending_blocked_by_guard", min_gap_s=3600)
        return GateResult(gate=GATE_UNATTENDED, ok=False, detail=str(g_why or ""))

    #: 同向同时存活的挂单上限（2026-12-09 用户裁决「策略参数：要限制同向多单」）。
    #:
    #: 事故形状：同一波里两根不同的 15m K 各出一个空单计划，限价 47585.6 与
    #: 47528.6（相差 57 点），各 0.02 —— 等于把「一个观点」下了两次注，合起来
    #: 0.04。用户原话：「两单0.02BTC的空限价单，价格相差在100以内」。
    #:
    #: 这不是去重失效：去重合并的是**同一根 bar**上的重复计划，这两条分属
    #: 1796796900000 与 1796764800000，是两个合法的独立信号。所以要拦的是
    #: 「同向累积暴露」，不是「重复」。
    #:
    #: 两个判据，任一触发就拒：
    #:   1. 同向活着的挂单已达上限（默认 2 张）；
    #:   2. 与某张同向活单的限价相差不到 `SAME_DIR_MIN_GAP_PTS`（默认 100 点）
    #:      —— 保留**先挂出去的那张**，新来的让位。
    #:
    #: 参数可用 cfg 覆盖：`trading.max_same_dir_live` /
    #: `trading.same_dir_min_gap_pts`（缺省走常量）。
    MAX_SAME_DIR_LIVE = 2
    SAME_DIR_MIN_GAP_PTS = 100.0

    def _same_dir_reason(self, side: str, want_px: float,
                         tid: str) -> Tuple[str, str]:
        """同向多单判据的**唯一实现**（2026-12-09 用户裁决；2026-12-17 S4 抽出）。

        返回 `(code, why)`。code=`""` 放行；`"capped"` = 同向活单已达上限；
        `"too_close"` = 与同向活单限价相差不到阈值。

        ★ 执行端闸门（`_gate_pending_same_dir`）与计划出生预检
          （`_birth_precheck`）共用本函数 —— 不许各写一份「读 live() 比
          side/entry」，那正是同向限制在测试里绿、生产里空转的原因（见下）。

        ★★ 2026-12-17 S4 修复（生产行字段错位，随手抓到）：
          生产 `pending_theses` 行的字段是 `direction`（up/down）+ `order_price`，
          **没有** `side` / `entry` 列。旧实现直接读 `r["side"]` / `r["entry"]`，
          生产里每行都取到空串 → rows=[] → 同向闸在实盘**从未生效**；
          test_same_dir_limit_2026_12_09 的桩喂的正是 side/entry，所以一直是绿的。
          现在两个字段都认：优先 side/entry（老桩），缺失时由
          direction/order_price 派生（生产真实行）。两套测试都钉住。

        异常向上抛，由调用方决定「放行并留痕」（本函数不吞）。
        """
        store = getattr(self, "pending", None) or getattr(self, "pending_store", None)
        if store is None:
            return "", ""
        side = str(side or "").strip().upper()
        if not side:
            return "", ""
        # 参数优先级：cfg 覆盖 > 类常量 > 内置缺省。
        # 一律 getattr 兜底：单测桩是 SimpleNamespace，取不到类属性。
        _cfg = getattr(self, "tcfg", None)
        cap = (int(getattr(_cfg, "max_same_dir_live", 0) or 0)
               or int(getattr(self, "MAX_SAME_DIR_LIVE", 0) or 0) or 2)
        gap = float(getattr(_cfg, "same_dir_min_gap_pts", 0.0) or 0.0)
        if gap <= 0:
            gap = float(getattr(self, "SAME_DIR_MIN_GAP_PTS", 0.0) or 0.0) or 100.0
        rows = []
        for r in (store.live() or []):
            _rs = str(r.get("side") or "").strip().upper()
            if not _rs:
                _dir = str(r.get("direction") or "").strip().lower()
                if _dir == "up":
                    _rs = "LONG"
                elif _dir == "down":
                    _rs = "SHORT"
            if _rs != side or str(r.get("thesis_id", "")) == str(tid):
                continue
            rows.append(r)
        live_n = len(rows)
        if live_n >= cap:
            why = ("同向（%s）已有 %d 张挂单存活（上限 %d），本单不挂：%s"
                   % (side, live_n, cap,
                      "、".join(str(r.get("thesis_id", ""))[:40]
                               for r in rows[:4])))
            return "capped", why
        want_px = float(want_px or 0.0)
        if want_px > 0:
            for r in rows:
                try:
                    px = float(r.get("entry") or r.get("order_price") or 0.0)
                except (TypeError, ValueError):
                    continue
                if px <= 0:
                    continue
                if abs(px - want_px) < gap:
                    why = ("与同向已挂单 %s 的限价 %.1f 相差仅 %.1f 点"
                           "（阈值 %.0f）→ 保留先挂的那张，本单不挂"
                           % (str(r.get("thesis_id", ""))[:40], px,
                              abs(px - want_px), gap))
                    return "too_close", why
        return "", ""

    async def _gate_pending_same_dir(self, intent, ctx) -> Optional[GateResult]:
        """同向多单限制：不许把同一个观点下两次注（2026-12-09 用户裁决）。

        只对**开仓**生效；撤单/平仓不过这道闸（同 `_gate_pending_unattended`）。

        ★ 读的是 `pending_theses` 里还没进终态的行（`live()`），不读内存：
          用户随时可能在交易所手工撤单/加单，拿内存当依据就是今天一整天
          那些"对不上"的来源。这里的判据只关心「系统自己还打算挂几张」，
          所以用计划表是对的；真实敞口由 `_gate_pending_margin` 与对账负责。
        ★ 判据本体在 `_same_dir_reason`（与出生预检共用一份）。
        """
        try:
            store = getattr(self, "pending", None) or getattr(self, "pending_store", None)
            if store is None:
                return None
            side = str(getattr(intent, "side", "") or "").upper()
            if not side:
                return None
            want_px = float(getattr(intent, "entry", 0.0) or 0.0)
            tid = str(getattr(intent, "thesis_id", "") or "")
            code, why = DecisionEngine._same_dir_reason(self, side, want_px, tid)
            if code == "capped":
                logger.warning("[挂单] %s %s", tid, why)
                self.db.log_risk("pending_same_dir_capped", "%s: %s" % (tid, why))
                self._push("【同向上限】本单不挂", "%s\n%s" % (tid, why),
                           key="pending_same_dir_capped", min_gap_s=3600)
                return GateResult(gate=GATE_SIZING, ok=False, detail=why)
            if code == "too_close":
                logger.warning("[挂单] %s %s", tid, why)
                self.db.log_risk("pending_same_dir_too_close",
                                 "%s: %s" % (tid, why))
                self._push("【同向过近】本单不挂", "%s\n%s" % (tid, why),
                           key="pending_same_dir_too_close", min_gap_s=3600)
                return GateResult(gate=GATE_SIZING, ok=False, detail=why)
        except Exception as e:                                  # noqa: BLE001
            # 判不出来就放行：这条闸是"少下注"，误拦会丢掉真实信号；
            # 但必须留痕，别让它安静失效 ——「安全闸静默失效」正是本项目
            # 反复出事的那类形状（闸还在，只是不再管用）。
            logger.error("[挂单] 同向限制判定失败，放行本单：%s", e)
            try:
                self.db.log_risk("pending_same_dir_check_failed",
                                 "%s: %s" % (getattr(intent, "thesis_id", ""),
                                             str(e)[:200]))
            except Exception:                               # noqa: BLE001
                pass
        return GateResult(gate=GATE_SIZING, ok=True)

    async def _gate_pending_single_position(self, intent, ctx):
        """单仓门：**已有持仓时不许再开反包K**（SPEC §2.7 方案A）。

        ★ 只对 `engulf.KIND_ENGULF` 生效，其它形态行为逐字不变。

          为什么不能一刀切：原有三条形态的设计就是**多张预期并存**
          （三引线/倒V/EMA 拒绝各自独立触发），它们共享一个持仓槽是靠
          `guard.can_open()` 里的持仓一致性检查，而不是"有仓就不挂"。
          把单仓门套到它们头上等于改策略，不是修 bug。

          为什么要这道门：反包K 是**反转族**、单档、满风险口径
          （`risk_scale=1.0`），同一时刻挂两张就等于双倍风险暴露，
          而 `sizing.risk_pct` 只保证"每张单"的风险预算。

        ★ 为什么放在**闸门**而不是采集阶段：
          采集阶段拦，会让「三引线先成交、反包随后才被采集」这种时序
          完全绕过检查 —— 因为那时仓已经开了，但反包计划还没生出来。
          门必须在**执行那一刻**判。

        `self.pos`（系统仓）和 `self.adopted_pos`（接管的人工仓）
        都算"有仓"：人工仓同样占用保证金和风险预算。
        """
        from . import engulf as _E
        kind = str((intent.meta or {}).get("kind", "") or "").strip()
        if kind != _E.KIND_ENGULF:
            return None                      # 非反包：这道门不管
        held = []
        # ★ 一律用 getattr 读：闸门会被单独调用（测试里的假引擎、以及
        #   未来的别的策略入口），不该因为缺少某个槽位就抛 AttributeError
        #   —— 抛了就变成「因为门本身崩了所以放行/拒单」，是最坏的一种。
        pos = getattr(self, "pos", None) or {}
        if abs(float(pos.get("qty") or 0.0)) > 0:
            held.append("系统仓 %.6f" % abs(float(pos.get("qty") or 0.0)))
        adop = getattr(self, "adopted_pos", None) or {}
        if abs(float(adop.get("qty") or 0.0)) > 0:
            held.append("接管仓 %.6f" % abs(float(adop.get("qty") or 0.0)))

        # ★★ T211（2026-12-09）：这条判定必须**带证据**，不能只看内存。
        #
        #   旧写法只读 self.pos / self.adopted_pos —— 它们回答的是
        #   「我以为我有什么仓」，而这道门要回答的是「账户上现在有没有仓」。
        #   用户手工加的仓在内存里不存在，于是旧门形同虚设：
        #   系统会在一笔真实持仓之上再开一笔（总敞口翻倍）。
        #
        #   三件事一起做：
        #     ① 有账户模块 + 实盘 → 用镜像的净持仓作为**独立证据**；
        #     ② 证据未知（known=False）→ **拦开仓**（不对称：平仓/止损
        #        完全不经过这道门，宁可不动也不能不平）；
        #     ③ 把证据来源（镜像版本/数据年龄）写进留痕，
        #        事后能回答「当时凭哪一版事实做的判断」。
        ev = None
        _acct = getattr(self, "account", None)
        _live = str(getattr(self.ex, "name", "") or "") == "live"
        if _acct is not None and _live:
            try:
                ev = self._position_evidence()
            except Exception as e:                       # noqa: BLE001
                logger.warning("[挂单] %s 取持仓证据失败，按未知处理：%s",
                               intent.thesis_id, e)
                ev = {"known": False, "stale": True, "qty_ex": 0.0,
                      "version": -1, "age_ms": -1, "stale_reason": "evidence_error",
                      "agreed": False}
            if not ev.get("known"):
                detail = ("无法确认交易所持仓（账户视图未知：%s），不开新仓"
                          % (ev.get("stale_reason") or "从未同步成功"))
                logger.warning("[挂单] %s 被单仓门拦下：%s", intent.thesis_id, detail)
                self.db.log_risk("pending_blocked_position_unknown",
                                 "%s: %s" % (intent.thesis_id, detail[:180]))
                self._push("【拒单】持仓未知，不开新仓",
                           "%s\n%s" % (intent.thesis_id, detail),
                           key="pending_blocked_position_unknown", min_gap_s=1800)
                return GateResult(gate=GATE_SINGLE_POSITION, ok=False, detail=detail)
            if abs(float(ev.get("qty_ex") or 0.0)) > 0:
                held.append("交易所净仓 %+.6f（镜像 v%d，%d 秒前）"
                            % (float(ev.get("qty_ex") or 0.0),
                               int(ev.get("version") or -1),
                               max(0, int(ev.get("age_ms") or 0)) // 1000))
        if not held:
            return None
        detail = "已有持仓（%s），反包K 同一时刻只允许一笔" % "、".join(held)
        logger.warning("[挂单] %s 被单仓门拦下：%s", intent.thesis_id, detail)
        self.db.log_risk("pending_blocked_single_position",
                         "%s: %s" % (intent.thesis_id, detail[:180]))
        # ★ 节流：持仓会持续一段时间，每根 K 都推一条等于把手机频道静音。
        self._push("【拒单】已有持仓", "%s\n%s" % (intent.thesis_id, detail),
                   key="pending_blocked_single_position", min_gap_s=3600)
        return GateResult(gate=GATE_SINGLE_POSITION, ok=False, detail=detail)

    async def _gate_pending_size(self, intent, ctx) -> Optional[GateResult]:
        """仓位闸：手数由 `_pending_size()` 唯一决定，这里只搬运结论。"""
        # ★ 风险系数与手数兜底都从 intent.meta 取（由 `_pending_place` 按
        #   kind 与本金写入）。缺省 1.0 / 0.0 = 与改前行为一致。
        _meta = intent.meta or {}
        # ★ 形态名必须**先**写进 ctx：`_pending_size` 靠它判断这一笔
        #   能不能「装不下就压风险」（只有反包K 允许，见那里的长注释）。
        ctx["kind"] = str(_meta.get("kind", "") or "")
        qty, why = self._pending_size(
            intent.entry, intent.stop,
            str(intent.order_type or "").upper(),
            risk_scale=float(_meta.get("risk_scale", 1.0)),
            min_qty=float(_meta.get("min_qty", 0.0) or 0.0),
            # ★ 仓位系数同样从 meta 取（由 `_pending_place` 按 kind 写入）。
            #   缺省 1.0 = 与改前行为一致 —— 老挂单行没有这个键，
            #   重启恢复时不许因为读不到就变成 0 手。
            position_mult=float(_meta.get("position_mult", 1.0) or 1.0),
            # ★ 把这一笔的杠杆/实际风险带回 ctx：保证金闸要用真实杠杆算
            #   「需要多少保证金」，下单时还要按它去交易所设杠杆。
            out=ctx)
        if qty <= 0:
            logger.warning("[挂单] %s 计划不可行，本次不挂单：%s",
                           intent.thesis_id, why)
            self.db.log_risk("pending_unaffordable",
                             "%s: %s" % (intent.thesis_id, str(why)[:220]))
            self._push("【拒单】资金不够建这个仓",
                       "%s\n%s" % (intent.thesis_id, str(why)[:300]),
                       key="pending_unaffordable", min_gap_s=3600)
            return GateResult(gate=GATE_SIZING, ok=False, detail=str(why or ""))
        # ★★ T189（2026-12-08）：抬价重挂时**手数必须原样沿用**。
        #
        #   用户口径（两次裁决）：「抬价只改挂单价，stop_price / target_price /
        #   qty 一个字节都不能变」。
        #
        #   ★ 为什么不能不管：手数**不在 Thesis 上**，它在这里按
        #     (入场价, 止损价) 现算。挂单价朝成交方向让 70 点之后，
        #     止损距离与保证金上限都跟着变 —— 实测 100U 本金下
        #     0.008 → 0.007 张（12%）。那不是「抬价」，那是**顺手改仓**。
        #
        #   ★ 为什么仍然先把定仓算完再覆盖手数：这个函数还负责把
        #     leverage / 实际风险 / 保证金需要的结论写进 ctx。
        #     少了 leverage，`_place_pending_order` 就不会按这笔单的止损
        #     去交易所设杠杆 —— 那是「止损落在爆仓价之外」的老事故。
        #
        #   ★ 缺省 0 = 老行为逐字不变；写入方只有 `_pending_chase_reprice`。
        _fixed_qty = float(_meta.get("fixed_qty", 0.0) or 0.0)
        if _fixed_qty > 0 and abs(_fixed_qty - qty) > 1e-12:
            logger.info(
                "[挂单] %s 抬价重挂：手数沿用原单 %.6f 张"
                "（现价定仓算的是 %.6f，**不采用** —— 抬价只改挂单价）",
                intent.thesis_id, _fixed_qty, qty)
            qty = _fixed_qty
        ctx["qty"] = qty
        ctx["size_why"] = why
        # ★ 半仓必须**看得见**：仓位被静默减半、而日志只说「0.5 张」，
        #   下一个人会以为资金不够。系数来源与数值都写清楚。
        _pm = float(_meta.get("position_mult", 1.0) or 1.0)
        if abs(_pm - 1.0) > 1e-9:
            logger.info("[挂单] %s 按形态系数 %s 定仓（kind=%s）→ %.6f 张",
                        intent.thesis_id, _pm, ctx.get("kind") or "?", qty)
        return GateResult(gate=GATE_SIZING, ok=True,
                          detail="%.6f 张" % qty)

    def _birth_precheck(self, pl, b15=None, b5=None) -> Tuple[str, str]:
        """计划「出生」落库前的预检（2026-12-17 S4，用户裁决）。返回 (code, why)。

        code="" 放行；四类出口（与 `_pending_harvest` 的统计桶同名）：
          * `stale_side`   挂单价已在现价错误一侧 → 提交即市价成交（-4016）
          * `same_dir`     同向活单已达上限 / 与同向活单限价过近
          * `sizing_fail`  按当前定仓口径算不出正手数（>0 才可挂）
          * `margin_short` 可用保证金不足**且**撤人工单凭证也不批（见下）

        设计纪律：
        · 判据全部复用执行端的**同一份实现**（`thesis.entry_stale_reason` /
          `_same_dir_reason` / `_pending_size` / `judge_cancel_warrant`），
          这里不写第二份比较式 —— 那正是「测试绿、生产错」的老路。
        · ★ S3 保持原样：保证金只拦「连撤人工单凭证都批不出来」的单。
          凭证能批（差钱但风险没超、可以撤外来单腾保证金）→ 放行，
          留给放置端 `_gate_pending_margin` 去走那条 reclaim 流程；
          出生端硬拦会悄悄废掉它（用户明示 S3 先保持原样）。
        · 未知 ≠ 不行：取不到现价 / 账户镜像 stale / 桩上没有定仓能力 →
          该道预检不适用（放行），硬约束仍由放置端闸门兜底。
        · 本函数不吞异常给调用方；调用方（harvest）在 try/except 里放行并留日志。
        """
        from . import thesis as _T
        from .cancel_warrant import judge as judge_cancel_warrant
        entry = float(getattr(pl, "order_price", 0.0) or 0.0)
        stop = float(getattr(pl, "stop_price", 0.0) or 0.0)
        direction = str(getattr(pl, "direction", "") or "")
        otype = str(getattr(pl, "order_type", "") or "LIMIT").upper()
        kind = str(getattr(pl, "kind", "") or "")

        # ── ① 侧向（价格带外）：现价优先取 feed.last_price，退回最后一根收盘 ──
        ref = 0.0
        try:
            ref = float(getattr(getattr(self, "feed", None), "last_price", 0.0)
                        or 0.0)
        except (TypeError, ValueError):
            ref = 0.0
        if not (ref > 0):
            ref = _bar_close(b15) or _bar_close(b5)
        if ref > 0 and entry > 0:
            why = _T.entry_stale_reason(entry, direction, otype, ref)
            if why:
                return "stale_side", why

        # ── ② 同向多单限制（与放置端同一份判据） ──
        if entry > 0 and direction in (_T.UP, _T.DOWN):
            try:
                side = "LONG" if direction == _T.UP else "SHORT"
                code, why = DecisionEngine._same_dir_reason(self, side, entry, "")
            except Exception as e:              # noqa: BLE001
                logger.warning("[挂单] 出生预检：同向判据不可用（放行 %s）：%s",
                               kind, e)
                code, why = "", ""
            if code:
                return "same_dir", why

        # ── ③ 定仓 + ④ 保证金（放置端同一套；能力缺失 = 预检不适用） ──
        qty = 0.0
        out: Dict[str, Any] = {}
        size_fn = getattr(self, "_pending_size", None)
        if callable(size_fn) and entry > 0 and stop > 0:
            try:
                sample_on = bool(_sample_mode_state(self).get("on"))
                qty, why_s = size_fn(
                    entry, stop, otype,
                    risk_scale=_risk_scale_for(kind),
                    min_qty=_min_qty_for(kind, _capital_or_zero(self)),
                    position_mult=_P_sample_scale(kind, sample_on),
                    out=out)
            except Exception as e:              # noqa: BLE001
                logger.warning("[挂单] 出生预检：定仓不可用（放行 %s）：%s",
                               kind, e)
                qty, why_s = 0.0, ""
            if not (qty > 0):
                if why_s:
                    return "sizing_fail", str(why_s)
                return "", ""
        acct = getattr(self, "account", None)
        snap_fn = getattr(acct, "snapshot", None)
        need_fn = getattr(self, "_pending_need_margin", None)
        if qty > 0 and callable(snap_fn) and callable(need_fn):
            try:
                snap = snap_fn() or {}
                if (not snap.get("stale")) and snap.get("available") is not None:
                    avail = float(snap.get("available") or 0.0)
                    need = float(need_fn(qty, entry, out.get("leverage")) or 0.0)
                    if avail >= 0 and need > 0 and need > avail + 1e-9:
                        cw = judge_cancel_warrant(
                            thesis_id="", purpose="计划出生预检（%s）" % kind,
                            need_margin=need, avail_margin=avail,
                            risk_u=float(out.get("risk_actual") or 0.0),
                            risk_cap_u=float(out.get("risk_cap") or 0.0))
                        if not cw.granted:
                            return "margin_short", (
                                "可用保证金 %.2fU < 本单需要 %.2fU"
                                "（qty=%.6f 杠杆=%s），且不满足撤人工单凭证：%s"
                                % (avail, need, qty, out.get("leverage"),
                                   cw.deny_reason))
            except Exception as e:              # noqa: BLE001
                logger.warning("[挂单] 出生预检：保证金判据不可用（放行 %s）：%s",
                               kind, e)
        return "", ""

    async def _stale_entry_reason(self, tid: str, intent) -> str:
        """入场价是否已经被现价跨过（计划失效）？返回原因，空串 = 没失效。

        ★★ 2026-12-03（ZOMBIE）：这是「用户手工单被无缘无故撤掉」的根因之一。

        `LIMIT 买` / `STOP 卖` 是「价格往下走到挂单价才成交」；反过来
        `LIMIT 卖` / `STOP 买` 是「往上走到才成交」。一旦现价已经跑到
        挂单价的另一边，这张单的语义就变了：

          · LIMIT 买单挂在市价**上方** → 提交即按市价成交，等于市价单
            （生产实测交易所直接 -4016 拒掉：价格超带）
          · LIMIT 卖单挂在市价**下方** → 同上，反方向

        两种都不是这张计划当初设计的那笔交易（它的止损/止盈都是按
        挂单价推出来的），所以判失效、直接不挂。

        ★ 判据必须走 `thesis.triggers_when_price_falls()` 这**唯一一份**
          实现：方向/类型判反是这一层最经典的 bug，自己再写一遍
          `if LIMIT and side == BUY` 就是给自己埋同一个坑。

        ★ 查不到标记价**返回空串**（不判死）。理由：网络抖动、
          交易所限频都会让 `mark_price()` 抛异常，那时杀掉一条
          本来能成交的好计划，代价比多试一轮大得多。
        """
        from . import thesis as _T
        try:
            ref = float(await self.ex.mark_price())
        except Exception:                      # noqa: BLE001
            logger.warning("[挂单] %s 取标记价失败 → 不判价位失效", tid)
            return ""
        if not (ref > 0):
            return ""
        entry = float(getattr(intent, "entry", 0.0) or 0.0)
        if not (entry > 0):
            return ""
        direction = _T.UP if str(getattr(intent, "side", "")).upper() == "LONG" \
            else _T.DOWN
        otype = str(getattr(intent, "order_type", "") or "LIMIT").upper()
        # ★ 2026-12-17 S4：判据本体挪进 thesis.entry_stale_reason（唯一实现），
        #   出生预检也调它 —— 这里只负责取标记价 + 尾缀「计划已失效」。
        why = _T.entry_stale_reason(entry, direction, otype, ref)
        return (why + "，计划已失效") if why else ""

    def _place_attempts(self, tid: str) -> int:
        """这条计划已经**失败**挂单多少次。读不到就返回 0。

        ★ 返回 0 而不是大数：读不到历史时应当**放行**，
          不能因为存储抖动把正常计划判成僵尸。

        ★★ 2026-12-10（T220）：口径从「所有 place_order」收紧成「**失败**的
          place_order」（applied=0）。这不是洁癖 —— 因为这个计数现在会
          **直接写终态**（不可逆）：旧口径数的是全部尝试，「撤旧单按新价
          重挂」那种健康计划每挂一次就 +1，攒到 12 次就被判死。判据没变，
          代价却从「少试一次」变成了「杀掉一个正跑着的计划」。

          生产实证：僵尸那一条的 40 条动作里 39 条 applied=0、1 条 applied=1；
          差的那一条正是它最终挂成功的证据。
        """
        try:
            rows = self.pending.actions(str(tid)) or []
            return len([a for a in rows
                        if str(a.get("kind") or "") == "place_order"
                        and not int(a.get("applied") or 0)])
        except Exception:                      # noqa: BLE001
            logger.warning("[挂单] %s 读挂单历史失败 → 不按次数判僵尸", tid)
            return 0

    async def _gate_pending_margin(self, intent, ctx) -> Optional[GateResult]:
        """可用保证金闸：**下单前**确认账户还付得起这张单的保证金。

        ★ 为什么需要这道闸（2026-11-25 生产实录）：
          游标修好之后，预期第一次真的推进到"去挂单"，结果交易所回

              HTTP 400 /fapi/v1/order: {"code":-2019,
                                        "msg":"Margin is insufficient."}

          账户权益 114.18U，但交易所上有一张**遗留的、不属于系统的**
          挂单 `0.06 @ 57839`（名义 3470U，22 倍下要 ≈158U 保证金）——
          它把可用余额吃成了负数。于是每一笔新挂单都必然被拒，
          而系统每 5 分钟重试一次、每次都只留一行 ERROR，永远不恢复。

          这不是策略问题，是**账户资源管理**问题：余额被别人的单占着。

        ★ 用户的授权口径（2026-11-25 原话）：
          「你每次挂单前看一下当前可用保证金够不够，有没有挂单占用，
            这个账户余额完全归系统管理，不够就要撤单！系统完全拥有操作权限」

        ★ 判定只用**一个数**：`availableBalance`。
          它由交易所扣除了「持仓占用 + 所有未成交委托占用」，
          所以"够不够"不需要我们自己再减一遍挂单占用 ——
          自己减就会出现两个来源，而这个项目已经栽过很多次。

        ★★ 为什么不撤 `reduceOnly` 的外来单（重要）：
          reduceOnly 单只能减仓、开不出新仓，占用的保证金近乎为零；
          撤掉它**唯一**的后果是某个真实持仓失去保护（那可能是用户手工
          给人工仓挂的止损）。所以它落在"宁可不动手"那一侧：
          跳过并记一笔日志，绝不当成占位单清理。
          这条不是我在放宽授权 —— 撤它不解决保证金问题，只会制造裸仓。
        """
        tid = str(getattr(intent, "thesis_id", "") or "")
        # ★★★ T220（2026-12-10）：下面这两道判据必须排在「够就放行」**之前**。
        #
        #   生产实证：僵尸闸从上到下咬了 26 次，每次都写「不再重试」，
        #   第 40 次保证金恰好够了 → `if avail >= need` 提前 return →
        #   **压根没评估僵尸判据** → 一条 10 小时前、入场价比现价高 5.9%
        #   的信号被真的挂了出去（用户当天看到的那张单）。
        #
        #   也就是说：旧实现里这两道判据只在**没钱的时候**才生效。
        #   方向正好反了 —— 越有钱越该谨慎，不是越随便。
        # ★★ 2026-12-03（ZOMBIE）：**先确认这单按现在的价挂得出去，再去碰任何人的单。**
        #
        #   生产事故（用户原话「我的单子无缘无故被撤」）：
        #     20:00:20 与 20:15:05 各撤掉用户一张人工单腾保证金，
        #     一秒后下单分别被 -2019 与 -4016 拒掉 —— 用户的单白白没了，
        #     什么也没换来。
        #
        #   根因不是保证金算错，是**顺序错**：撤单排在提交之前，
        #   而"提交能不能成"要等交易所校验价格带才知道。
        #
        #   更根本的是那张计划本身早就失效了：入场价 53478.10 已经比
        #   市价 51727 高 3.38% —— 一张 BUY **LIMIT** 挂在市价上方会
        #   **立即以市价成交**，早已不是这张计划设计的那笔交易
        #   （判据就是 `thesis.triggers_when_price_falls`：成交侧已经
        #   被现价跨过去了）。交易所的价格带（-4016）恰好替我们挡了一下。
        #
        #   所以两道前置判据，都排在撤单之前，且**都不撤任何外来单**：
        #     ① 价位已失效（成交侧被现价跨过）→ 这单挂出去也是错的交易；
        #     ② 已经失败太多次（`MAX_PLACE_ATTEMPTS`）→ 僵尸，别再试。
        #   查不到标记价时**不判死**：接口抖动不能杀掉一条好计划。
        #
        #   ★ 两个辅助方法一律用 `getattr` 取：本闸会被**单独**调用
        #     （`test_pending_margin_gate.py` 用 SimpleNamespace 造假引擎，
        #      以及未来的其它策略入口）。缺槽位就当"这道判据不适用"，
        #     绝不能抛 AttributeError —— 抛了就变成"因为门自己崩了所以
        #     放行/拒单"，是最坏的一种。这条纪律见
        #     `_gate_pending_single_position` 里同样的注释。
        _stale_fn = getattr(self, "_stale_entry_reason", None)
        _stale = await _stale_fn(tid, intent) if _stale_fn else ""
        if _stale:
            logger.warning("[挂单] %s 计划已失效，不挂单、也不撤任何人的单：%s",
                           tid, _stale)
            self.db.log_risk("pending_stale_entry",
                             "%s: %s" % (tid, str(_stale)[:220]))
            self._push("【作废】计划价位已过期",
                       "%s\n%s" % (tid, str(_stale)[:300]),
                       key="pending_stale_entry", min_gap_s=3600)
            # ★★★ T220-b（2026-12-10，部署后当场发现）：失效判据也必须落终态。
            #
            #   为什么是部署之后才发现：僵尸判据我落终态了，但**失效判据排在
            #   它前面**，于是生产上那条最该收口的行（10 小时旧信号，失败 28 次）
            #   根本走不到僵尸判据 —— 每 15 分钟在失效这里被软拒绝一次，
            #   永远停在 EXPECTED。两种判据、同一种错误形状：
            #   **判据下了结论，那一句只约束这一轮，状态没跟上。**
            #
            #   ★ 但**不能**第一次失效就杀：这里比的是「当下标记价」，
            #     一根插针 / 一次 5xx 后的旧价就能让判据成立一次，
            #     而计划本身可能下一根就好了。
            #   ★ 所以用「已经失败挂单 ≥ 3 次」当**持续性证据**：一次插针
            #     走不到 3 次（每次失败才 +1，且失败会把状态退回 EXPECTED
            #     重来），而真的挂不出去的计划必然越攒越多。
            #   ★ 3 次是保守值：生产那条 28 次、横跨 11 小时。
            _st_try_fn = getattr(self, "_place_attempts", None)
            _st_tries = int(_st_try_fn(tid) or 0) if _st_try_fn else 0
            if _st_tries >= STALE_KILL_AFTER_FAILURES:
                _st_settle = getattr(self, "_settle_pending_thesis", None)
                if _st_settle is not None:
                    from . import thesis as _T
                    _st_settle(tid, _T.INVALIDATED,
                               "计划价位持续失效（已失败挂单 %d 次，阈值 %d）：%s"
                               % (_st_tries, STALE_KILL_AFTER_FAILURES,
                                  str(_stale)[:120]))
            return GateResult(gate=GATE_MARGIN, ok=False, detail=str(_stale))

        _tries_fn = getattr(self, "_place_attempts", None)
        _tries = int(_tries_fn(tid) or 0) if _tries_fn else 0
        if _tries >= MAX_PLACE_ATTEMPTS:
            why_z = ("同一条计划已失败挂单 %d 次（上限 %d）→ 判定为僵尸计划，"
                     "不再重试，也不再为它撤任何人的单"
                     % (_tries, MAX_PLACE_ATTEMPTS))
            logger.error("[挂单] %s %s", tid, why_z)
            self.db.log_risk("pending_zombie_plan", "%s: %s" % (tid, why_z))
            self._push("【作废】僵尸计划停止重试",
                       "%s\n%s" % (tid, why_z),
                       key="pending_zombie_plan", min_gap_s=3600)
            # ★★★ T220（2026-12-10）：僵尸判定必须**落终态**，不能只是当轮拒绝。
            #
            #   生产实证（就是用户当天看到的那张单）：
            #     08:00 ~ 17:45 每 15 分钟重试一次，同一份 place_order 记了 40 条；
            #     僵尸闸从上到下咬了 26 次，每次都写「不再重试」，
            #     然后**下一根 K 继续试** —— 第 40 次因为保证金恰好够了，
            #     就把一条 10 小时前、入场价比现价高 5.9% 的信号真的挂了出去
            #     （用户原话：「貌似是之前的做空挂单，突然出现了，我记得过期很久了」）。
            #
            #   根因不是阈值不对，是**判据下了结论、状态没跟上**：本闸返回的
            #   GateResult 只约束这一轮，而计划状态仍然是 EXPECTED，于是每一根
            #   K 都从零重新评估一遍。这和 T218 那个「只投动作不执行 → 谎报
            #   已撤」是同一类错误形状：一句话说得斩钉截铁，系统行为却是下一根
            #   继续。僵尸判据一旦成立，这条计划的命运就已经定了，必须写下去。
            #
            #   ★ 用 INVALIDATED 而不是 CANCELLED：它从来没挂出去过，
            #     「撤单」这个词会让复盘以为交易所上曾经有过一张我们的单。
            #   ★ getattr 取：本闸会被 SimpleNamespace 假引擎单独调用，
            #     没有这个方法时当作「这层不适用」，绝不能抛（见上面同款注释）。
            _settle = getattr(self, "_settle_pending_thesis", None)
            if _settle is not None:
                from . import thesis as _T
                _settle(tid, _T.INVALIDATED,
                        "僵尸计划：已失败挂单 %d 次（上限 %d）"
                        % (_tries, MAX_PLACE_ATTEMPTS))
            return GateResult(gate=GATE_MARGIN, ok=False, detail=why_z)
        # 纸面/不可查余额的执行器：跳过（没有"可用保证金"这个概念）。
        fn = getattr(self.ex, "available_margin", None)
        if fn is None:
            return GateResult(gate=GATE_MARGIN, ok=True,
                              detail="执行器不支持查可用保证金，跳过")

        need = self._pending_need_margin(ctx.get("qty"), intent.entry,
                                         ctx.get("leverage"))
        if need <= 0:
            # 算不出需要多少，就不该用这个数去拦单 —— 但也不能默认放行。
            return GateResult(gate=GATE_MARGIN, ok=False,
                              detail="算不出本单需要的保证金（qty=%r entry=%r）"
                                     % (ctx.get("qty"), intent.entry))

        # ★★ 第 2 期（2026-12-01）：可用保证金改读**账户镜像**。
        #
        #   改造前每一次都现查 REST，读失败返回 -1.0，调用方按「不够」处理。
        #   于是「网络抖一下」和「真的没钱」在日志里长得一模一样 ——
        #   而这是排查成本最高的那种混同：方向从一开始就是错的。
        #
        #   镜像把三件事分开了：
        #     stale=True          → 不知道（不拿旧数据开新仓）
        #     available < need    → 知道，就是不够
        #     available >= need   → 够
        #
        #   ★ 不对称策略（与边界模块同构）：**只有开仓被 stale 拦**。
        #     平仓/止损走 `_pending_close`，完全不经过这道闸 ——
        #     宁可拿稍旧的价平仓，也不能不平，不平是无限风险。
        avail = None
        if self.account is not None:
            snap = self.account.snapshot()
            if snap.get("stale"):
                why = ("账户状态过期 %d 秒（原因：%s），不拿旧数据开新仓"
                       % (max(0, int(snap.get("age_ms") or 0)) // 1000,
                          snap.get("stale_reason") or "unknown"))
                logger.warning("[挂单] %s %s", tid, why)
                self.db.log_risk("pending_margin_stale", "%s: %s" % (tid, why))
                self._push("【挂单】账户状态过期，不开新仓",
                           "%s\n%s" % (tid, why),
                           key="pending_margin_stale", min_gap_s=1800)
                return GateResult(gate=GATE_MARGIN, ok=False, detail=why)
            avail = float(snap.get("available") or 0.0)

        if avail is None:
            avail = await fn()
        if avail < 0:
            # ★ 未知 ≠ 没钱。查不到就按"不够"处理（保守），但要写明是查不到，
            #   否则报告会把"网络失败"说成"余额不足"，下次排查会一路追错方向。
            logger.warning("[挂单] %s 读不到可用保证金，本轮不挂单", tid)
            self.db.log_risk("pending_margin_unknown", tid)
            return GateResult(gate=GATE_MARGIN, ok=False,
                              detail="读不到可用保证金（交易所查询失败），不挂单")

        ctx["need_margin"] = need
        ctx["avail_margin"] = avail
        if avail + 1e-9 >= need:
            # 够就放行，**一张别人的单都不碰**。
            return GateResult(gate=GATE_MARGIN, ok=True,
                              detail="可用 %.2fU ≥ 需要 %.2fU" % (avail, need))


        # ---- 不够：先拿凭证，再清外来占位单 ----
        #
        # ★★ 2026-12-01 事故（撤单凭证的由来）：09:00 系统为了挂出自己那张
        #   SELL 0.02 @59640，把用户两张低位做多单（0.04@56423、0.03@56823）
        #   在一秒内全撤了；空单随后成交、以 60310.10 平掉，亏 13.4U。
        #   而**撤单前 1 秒**系统自己刚喊过「兜底使实际风险 19.3U > 设定 R 8.0U」。
        #
        #   所以「差钱就撤」这句授权必须补上一条红线：**不许为了一笔自己都说
        #   超标的单去撤人工单**。该拦的是那笔单，不是用户的单。
        #   判据只由 `cancel_warrant.judge()` 给一次（两条撤单路径共用）。
        _cw = judge_cancel_warrant(
            thesis_id=tid,
            purpose="挂单开仓（%s）" % (str(ctx.get("kind") or "") or "-"),
            need_margin=need,
            avail_margin=avail,
            risk_u=float(ctx.get("risk_actual") or 0.0),
            risk_cap_u=float(ctx.get("risk_cap") or 0.0),
        )
        if not _cw.granted:
            logger.error("[挂单] %s 不撤人工单：%s", tid, _cw.deny_reason)
            self.db.log_risk("cancel_warrant_denied",
                             "%s: %s" % (tid, _cw.deny_reason))
            self._push("【不撤单】%s" % _cw.purpose,
                       "%s\n%s" % (tid, _cw.deny_reason),
                       key="cancel_warrant_denied", min_gap_s=3600)
            return GateResult(gate=GATE_MARGIN, ok=False,
                              detail=_cw.deny_reason)

        freed, kept_reduce_only, failures = await self._reclaim_margin(
            tid, need, warrant=_cw)
        avail2 = await fn()
        if avail2 >= 0:
            ctx["avail_margin"] = avail2
        if avail2 + 1e-9 >= need:
            logger.warning("[挂单] %s 可用保证金不足（%.2fU < %.2fU），"
                           "已撤 %d 张外来占位单释放保证金，现可用 %.2fU → 放行",
                           tid, avail, need, freed, avail2)
            self.db.log_risk(
                "pending_margin_reclaimed",
                "%s: 可用 %.2fU < 需要 %.2fU，撤销 %d 张外来挂单后可用 %.2fU"
                % (tid, avail, need, freed, avail2))
            return GateResult(gate=GATE_MARGIN, ok=True,
                              detail="撤销 %d 张外来挂单后可用 %.2fU ≥ %.2fU"
                                     % (freed, avail2, need))

        why = ("可用 %.2fU < 需要 %.2fU，已撤 %d 张外来挂单仍不足"
               % (avail2 if avail2 >= 0 else avail, need, freed))
        if kept_reduce_only:
            why += "（另跳过 %d 张 reduceOnly 外来单：撤它只会让持仓失去保护）" \
                   % kept_reduce_only
        if failures:
            why += "（%d 张撤单失败）" % failures
        logger.error("[挂单] %s %s", tid, why)
        self.db.log_risk("pending_margin_short", "%s: %s" % (tid, why))
        # ★ 这条**必须**推：它是"我撤了别人的单还是没钱开"的唯一信号，
        #   而且历史形态就是每 5 分钟一轮（-2019 死循环），所以按小时节流。
        self._push("【拒单】可用保证金不足", "%s\n%s" % (tid, why),
                   key="pending_margin_short", min_gap_s=3600)
        return GateResult(gate=GATE_MARGIN, ok=False, detail=why)

    def _pending_need_margin(self, qty, entry, leverage=None) -> float:
        """这张单需要多少保证金 = 名义 ÷ 杠杆。

        ★ 杠杆取**这一笔的实际杠杆**（由止损距离推出来的），与
          `_pending_size()` 定仓时用的是**同一个来源**。

        ★★ 为什么必须能传进来（不能只读配置）：杠杆现在是
          `min(配置上限, 止损距离推出来的安全上限)`，逐笔不同
          （反包实测 20.8~55 倍）。拿配置上限 55 去算一笔实际只用
          22.9 倍的单，算出的保证金会**偏小一半**，于是"够不够"
          判错方向，实盘被交易所按 -2019 拒掉。

        `leverage` 缺省（None）时退回旧行为读配置值 —— 纸面执行器与
        旧调用点行为逐字不变。
        """
        try:
            q = float(qty or 0.0)
            px = float(entry or 0.0)
        except (TypeError, ValueError):
            return 0.0
        if q <= 0 or px <= 0:
            return 0.0
        try:
            lev = float(leverage or 0.0)
        except (TypeError, ValueError):
            lev = 0.0
        if lev <= 0:
            params = self._sizing_params() or {}
            try:
                lev = float(params.get("sizing.leverage", 0) or 0)
            except (TypeError, ValueError):
                lev = 0.0
        if lev <= 0:
            return 0.0
        return q * px / lev

    async def _clear_foreign_orders(self, tid: str,
                                    include_own: bool = False,
                                    warrant=None) -> int:
        """撤掉**全部**外来开仓挂单，只为给"降杠杆"腾出保证金。

        Returns: 撤掉的张数。

        ★★ 2026-12-01：`warrant` 是**必须**的，没有已授权凭证就一张都不撤。
          09:00 那次正是这条路径撤掉了用户的第二张多单（0.03@56823），
          而它上面没有任何"凭什么"的记录。红线要真管用，这条路径不能是后门。

        ★ 与 `_reclaim_margin` 的区别（两者不能合并）：
          `_reclaim_margin` 是**够用即停**——它解决的是"这一单的保证金差多少"，
          多撤一张就多改变一次账户状态。
          而这里是给**降杠杆**腾地方，交易所要按新杠杆重算整张仓位的
          起始保证金，需要多少说不准，所以只能清空这一批。

        ★ 调用前提（调用方负责）：**空仓**。有持仓时撤掉一张挂单
          可能就是在撤这张仓位的保护单 —— 那会制造裸仓，代价比杠杆错配更大。

        ★ `include_own=True`（2026-11-28 用户第二次纠正后新增）：
          原来只撤「外来单」（非 `AI-` 前缀），理由是自己人的单交给状态机。
          但**降杠杆要的是起始保证金**，而腾保证金的来源有两块：
          挂单占的（能撤）、仓位占的（撤单腾不出来）。有持仓时想尽力降，
          就必须连**我方 `AI-pend-*` 进场单**一起撤 —— 否则腾不干净、
          每一次重试都必然 −2028。保护单（`reduce_only`）仍然永远不碰：
          它不占保证金，撤了只会让持仓失去保护。

        ★ 筛选口径与 `_reclaim_margin` 完全一致（同一件事不能有两套判据）：
          只撤非 `reduce_only` 的单；`include_own=False` 时再排除 `AI-` 前缀。
        """
        if warrant is None or not getattr(warrant, "granted", False):
            logger.warning(
                "[挂单] %s 没有撤单凭证，拒绝为降杠杆撤任何挂单", tid)
            return 0
        n = 0
        try:
            rows = await self.ex.open_orders()
        except Exception as e:
            logger.warning("[挂单] %s 拉挂单列表失败，无法清理占位单：%s", tid, e)
            return 0
        for o in (rows or []):
            try:
                cid = str(getattr(o, "client_id", "") or "")
                if self._is_ours(cid) and not include_own:
                    continue                    # 自己的单，交给状态机
                if bool(getattr(o, "reduce_only", False)):
                    continue                    # 保护性单，永不撤
                qo = None
                qfn = getattr(self.ex, "query_order", None)
                if qfn is not None:
                    qo = await qfn(client_id=cid)
                if qo is not None and not getattr(qo, "working", True):
                    continue                    # 已经成交/不在了
                ok = await self.ex.cancel_order(
                    client_id=cid,
                    **_kw_if_accepted(self.ex.cancel_order,
                                      reason="leverage", warrant=warrant))
                if ok:
                    n += 1
                    logger.info("[挂单] %s 已撤外来占位单 %s（为降杠杆腾保证金）",
                                tid, cid[:28])
            except Exception as e:
                logger.warning("[挂单] %s 撤单 %s 失败：%s", tid, cid[:24], e)
        return n

    async def _reclaim_margin(self, tid: str, need: float, warrant=None):
        """撤掉**外来**占位挂单，直到可用保证金够用（或没得撤了）。

        Returns:
            (撤掉张数, 跳过的 reduceOnly 张数, 撤单失败张数)

        ★ 只撤「开仓方向」的外来单：
          `client_id` 不以 `AI-` 开头 = 不是系统发的（`AI-pend-` / `AI-SL-`
          都带这个前缀）；且 `reduce_only` 为假。
          两个条件都满足它才可能是"占着保证金不让系统开仓"的那一类。

        ★ 每撤一张就重读一次可用余额并**立刻停止**：
          撤单是真实动作，多撤一张就是多改变一次账户状态。
          够用即停，不做"一次清空"。

        ★★ 2026-12-01：`warrant` 是**必须**的。
          没有已授权的凭证 -> 一张都不许撤，直接返回 (0, 0, 0)。
          这不是防御式编程，是 09:00 那次事故的直接教训：当时这条函数
          没有任何"凭什么"的记录，事后只能靠翻交易所流水才知道撤了什么。
        """
        if warrant is None or not getattr(warrant, "granted", False):
            logger.warning(
                "[挂单] %s 没有撤单凭证，拒绝撤任何外来挂单（need=%.2fU）",
                tid, float(need or 0.0))
            return 0, 0, 0
        freed = 0
        kept_ro = 0
        failed = 0
        try:
            rows = await self.ex.open_orders()
        except Exception as e:
            logger.warning("[挂单] %s 拉挂单列表失败，无法清理外来占位单：%s",
                           tid, e)
            return 0, 0, 1
        # 先按"能腾出的保证金"从大到小排：一张大单往往就够了，
        # 避免为了凑小钱撤掉一堆单。
        cands = []
        for o in (rows or []):
            try:
                cid = str(getattr(o, "client_id", "") or "")
                if self._is_ours(cid):
                    continue            # 自己的单，交给状态机管
                if bool(getattr(o, "reduce_only", False)):
                    kept_ro += 1        # 保护性单：撤它只会制造裸仓
                    continue
                q = float(getattr(o, "qty", 0) or 0)
                px = float(getattr(o, "price", 0) or 0) \
                    or float(getattr(o, "stop_price", 0) or 0)
                cands.append((q * px, cid, o))
            except Exception:
                continue
        cands.sort(key=lambda x: -x[0])

        fn_avail = getattr(self.ex, "available_margin", None)
        for notion, cid, o in cands:
            try:
                # 撤之前确认还挂着：已成交的单撤不掉，而"撤单失败"会
                # 把一次正常成交记成故障。
                qo = None
                qfn = getattr(self.ex, "query_order", None)
                if qfn is not None:
                    qo = await qfn(client_id=cid)
                if qo is not None and not getattr(qo, "working", True):
                    continue
                ok = await self.ex.cancel_order(
                    client_id=cid, order_id=str(getattr(o, "order_id", "") or ""),
                    **_kw_if_accepted(self.ex.cancel_order,
                                      reason="margin", warrant=warrant))
            except Exception as e:
                logger.warning("[挂单] %s 撤外来挂单 %s 失败：%s", tid, cid, e)
                failed += 1
                continue
            if not ok:
                failed += 1
                continue
            freed += 1
            logger.warning(
                "[挂单] %s 撤掉外来占位挂单 %s（名义≈%.0fU，"
                "它把账户保证金占住了，系统无法开仓）", tid, cid, notion)
            self.db.log_risk("pending_foreign_order_cancelled",
                             "%s: 撤销外来挂单 %s（名义≈%.0fU）；凭证 %s"
                             % (tid, cid, notion, warrant.summary()))
            # ★★ 2026-12-01：撤了人工单**必须通知**。
            #   09:00 那次撤了两张单却一条推送都没有，用户 8 小时后
            #   自己看 App 才发现 —— 「撤了不告诉人」等于偷。
            #   这里不节流（min_gap_s=0）：每一次撤销都是独立事实，
            #   而节流会让「撤了三张只报一张」变成新的静默。
            self._push("【撤单】为开仓撤掉了你的人工挂单",
                       "%s\n挂单 %s（名义≈%.0fU）\n%s"
                       % (tid, cid, notion, warrant.summary()),
                       key="cancel_manual_order", min_gap_s=0)
            if fn_avail is None:
                break
            cur = await fn_avail()
            if cur >= 0 and cur + 1e-9 >= need:
                break               # 够用即停
        return freed, kept_ro, failed

    async def _place_pending_order(self, intent, ctx):
        """真正的下单动作。**只有全部闸门放行才会被调用。**"""
        tid = intent.thesis_id
        qty = float(ctx.get("qty") or 0.0)
        side = str(intent.side or "").upper()
        otype = str(intent.order_type or "LIMIT").upper()
        # ★★ 按**这一笔**的杠杆去交易所设一次，再下单。
        #
        #    杠杆现在是「由止损距离推出来的」（见 `_pending_size`），逐笔
        #    不同（反包实测 20.8~55 倍）。交易所侧的杠杆决定**爆仓距离**：
        #
        #        liq_dist = (1/L − mmr) × 100%
        #
        #    如果账户停在 55 倍（启动时 main.py 设的），而这一笔的止损是
        #    1.547%（三引线实测），liq_dist 只有 1.318% —— **爆仓早于止损**，
        #    止损单永远不会被触发，仓位先被强平。所以必须逐笔设。
        #
        #    ★ 只对 live 执行器生效（纸面没有「交易所杠杆」这个概念）。
        #      设失败**不中止下单**：这一笔在此之前已经通过 `resolve_leverage`
        #      的安全判定（`liq_dist >= 2.5 × 止损`），账户杠杆即便停在配置
        #      上限也仍然安全 —— 降级为记一笔风险事件，不制造新的拒单源。
        lev = float(ctx.get("leverage") or 0.0)
        setter = getattr(self.ex, "set_leverage", None)
        if lev > 1.0 and setter is not None:
            try:
                status = await setter(lev)
                # ★★ 2026-11-28 用户裁决（原话）：
                #   「没有持仓时，以系统优先，合约金额和杠杆不对的时候，
                #     可以撤掉之前的限价挂单，调整杠杆到系统要求的杠杆倍数，
                #     再下单」
                #
                # 所以这里分两种情况：
                #   skipped_orders   —— **空仓**，只是外来挂单占着保证金。
                #       用户已授权：撤掉这些占位单，把杠杆降到位，再下单。
                #       不这么做就会带着 103x 的真实杠杆开仓，而止损是按
                #       22x 的爆仓距离设计的 —— 止损永不触发，先被强平。
                #   skipped_position —— 有持仓。**尽力先降**（2026-11-28 用户
                #       第二次纠正，原话：「杠杆必须能调下来，把当前管的单子
                #       撤了不就下来了？」）。
                #
                #       我上一版写「有仓就放弃降杠杆、按原杠杆继续」，等于用
                #       放弃机会回避风险，是错的。降杠杆要的是**起始保证金**，
                #       腾保证金的来源有两块：挂单占的（能撤）、仓位占的
                #       （撤单腾不出来）。所以先尽力把能腾的腾干净再试：
                #       撤的是**占保证金的进场挂单**（含我方 AI-pend-*），
                #       保护单（reduce_only）永不碰 —— 它不占保证金，
                #       撤了只会制造裸仓。
                #
                #       仍降不下来 = 仓自身占的保证金腾不出来（−2028 照旧）。
                #       此时**不开仓**：止损按更高杠杆的爆仓距离设计，
                #       开了也没有保护（止损永不触发，先被强平）。
                # ★★ 2026-12-01：降杠杆这条路径**也要凭证**。
                #
                #   09:00 那次是两条路径各撤一张：保证金闸撤了第一张，
                #   紧接着降杠杆（39x → 21x）撤了第二张。如果只在保证金闸
                #   加红线，降杠杆这条路就成了绕过红线的后门 —— 而它撤得
                #   更狠（`_clear_foreign_orders` 是**全清**，不是够用即停）。
                #
                #   所以这里用同一个 `judge_cancel_warrant()`：同一个结论，
                #   两条路径都只能拿它，不许自己再想一遍。
                _cw_lev = judge_cancel_warrant(
                    thesis_id=tid,
                    purpose="降杠杆到 %g 倍（为挂单腾起始保证金）" % lev,
                    need_margin=float(ctx.get("need_margin") or 0.0),
                    avail_margin=float(ctx.get("avail_margin") or 0.0),
                    risk_u=float(ctx.get("risk_actual") or 0.0),
                    risk_cap_u=float(ctx.get("risk_cap") or 0.0),
                    # ★ 2026-12-05：降杠杆路径必须跳过「不差钱」判据。
                    #   那条判据问的是「这笔新单缺不缺钱」，而挡住降杠杆的是
                    #   「交易所拒绝在挂单占用保证金时下调杠杆」。语义错位的
                    #   后果是：系统说「不差钱」然后**把真实交易丢掉**。
                    #   用户 2026-11-28 已裁决空仓时降杠杆要撤占位单。
                    path="leverage",
                )
                if status == "skipped_orders":
                    if not _cw_lev.granted:
                        # ★ 后果必须写清楚：不是「不撤单」，是**这笔交易没了**。
                        #   原来只写「不撤人工单降杠杆」，读日志的人会以为
                        #   只是留在原杠杆继续跑，实际是整笔丢弃。
                        #
                        # ★★ 2026-12-09（T209 测试当场揪出）：**留痕失败不许
                        #   改变结论**。原来 _push 那句的格式串只有一个 %s，
                        #   却传了 (tid, deny_reason) 两个参数 → TypeError →
                        #   被外层 except 当成「设杠杆失败，按原杠杆继续」→
                        #   **授权被拒的这一笔反而按错误杠杆下了单**。
                        #   观测出错绝不能把「放弃」变成「继续」，所以留痕单独
                        #   兜住，return 放在它外面。
                        try:
                            logger.error(
                                "[挂单] %s 杠杆无法降到 %.1f 倍且不许撤人工单"
                                " → 放弃开仓：%s", tid, lev, _cw_lev.deny_reason)
                            self.db.log_risk(
                                "cancel_warrant_denied",
                                "%s: %s" % (tid, _cw_lev.deny_reason))
                            self._push(
                                "【放弃开仓】%s" % _cw_lev.purpose,
                                "%s\n%s\n\n后果：这笔交易被丢弃，不是在原杠杆继续"
                                % (tid, _cw_lev.deny_reason),
                                key="cancel_warrant_denied", min_gap_s=3600)
                        except Exception as e:               # noqa: BLE001
                            logger.error(
                                "[挂单] %s 放弃开仓的留痕失败（不影响结论）：%s",
                                tid, e)
                        return False, None, _cw_lev.deny_reason
                    # ★★ 2026-12-09 用户裁决（原话）：「授权收紧的前提是无论如何
                    #   系统的决策不要停止，如果挂不出单，执行链路写明原因」，
                    #   并选定选项 **(b)：放弃这一笔，把原因写进执行链路失败原因**。
                    #
                    #   所以这里**不再撤销任何挂单**（尤其是用户手工挂的那些）。
                    #   以前这里是 `_clear_foreign_orders(...)` —— 为了把杠杆降到
                    #   目标倍数，把这个账户上所有"外来"挂单全清掉。2026-12-01
                    #   就因此把用户两张低位做多单在一秒内撤光（注释在 12-01 那段
                    #   里有完整记录），2026-12-09 14:45 又撤了两张
                    #   （aos_GI5MEXNwirS9jlmjtdUt / aos_zxig2CdFd2wy0vsKIHl9）。
                    #
                    #   现在的口径：交易所不接受在挂单占着保证金时下调杠杆 ——
                    #   那是**我们自己的约束**，代价不该由用户的挂单承担。
                    #   降不了杠杆就放弃这一笔，并把原因写进执行链路。
                    why_lev = (
                        "杠杆未收敛到 %.1f 倍（%s 挡住，按 2026-12-09 裁决"
                        "不撤销任何挂单）→ 放弃这一笔开仓"
                        % (lev, "有挂单占用保证金" if status == "skipped_orders"
                           else "仓位自身占用保证金"))
                    # ★ 同理（2026-12-09 T209）：留痕失败不许改变结论 ——
                    #   return 必须在兜住留痕的 try 之外。
                    try:
                        logger.warning("[挂单] %s %s", tid, why_lev)
                        self.db.log_risk(
                            "leverage_not_converged",
                            "%s: 目标 lev=%.1f，返回 %s，未撤任何挂单"
                            " → 放弃开仓" % (tid, lev, status))
                        self._push("【放弃开仓】杠杆未收敛",
                                   "%s\n%s" % (tid, why_lev),
                                   key="leverage_not_converged", min_gap_s=3600)
                    except Exception as e:                   # noqa: BLE001
                        logger.error(
                            "[挂单] %s 放弃开仓的留痕失败（不影响结论）：%s",
                            tid, e)
                    return False, None, why_lev
                logger.info("[挂单] %s 杠杆处置：%s（目标 %.1f 倍，"
                            "止损 %.3f%%，安全上限见 sizing）",
                            tid, status or "set", lev,
                            float(ctx.get("stop_pct") or 0.0))
            except Exception as e:
                logger.error("[挂单] %s 设杠杆 %.1f 倍失败，按原杠杆继续：%s",
                             tid, lev, str(e)[:160])
                self.db.log_risk(
                    "pending_set_leverage_failed",
                    "%s: lev=%.1f %s" % (tid, lev, str(e)[:180]))
        # 下单接口认 buy/sell，不认 long/short —— 这里转一次，别把口径带下去。
        api_side = "BUY" if side == "LONG" else "SELL"
        # ★★ 2026-11-28 修复：STOP 类入场单必须把触发价带上。
        #
        #   倒V / EMA拒绝 的 order_type 就是 STOP（`pending_plan.PATTERN_SPEC`），
        #   而执行器 `_PENDING_TYPES` 那条规则是：
        #       if order_type != "LIMIT" and not stop_price: REJECTED
        #   之前这里只传 `price`，于是这两条形态**每一次**都被执行器拒掉，
        #   退化成 failed_place → EXPECTED 僵尸，而且测试桩不校验 stop_price，
        #   所以回归永远是绿的（"验证手段本身会撒谎"的典型）。
        #
        #   注意：STOP 单的 `price` 是**触发后的委托价**，`stop_price` 才是触发价。
        #   本项目按"触价即市价成交"的口径，两者取同一个值。
        _stop_px = None if otype == "LIMIT" else float(intent.entry)
        order, err = await self.ex.place_order(
            api_side, qty, order_type=otype, price=intent.entry,
            stop_price=_stop_px, client_id=intent.client_id,
            # ★ `thesis_id` 必须显式传（2026-12-01）：账户网关要靠它判
            #   「同一计划是否已经有活单」。以前网关读一个从不被赋值的
            #   `_thesis_hint`，于是账本的 thesis_id 列永远是空。
            #   ★ 用签名探测递参：纸面执行器与测试替身没有这个概念，
            #     硬传会 TypeError，而那与「账户视角」无关。
            **_kw_if_accepted(self.ex.place_order, thesis_id=tid))
        if err:
            # ★ 冲突拒绝与交易所失败必须分开记（用户 2026-12-01 要求
            #   「矛盾的判断结果出来」）。两者处置完全不同：
            #   交易所失败 → 退避重试有意义；
            #   被自己的一致性校验拦下 → 重试只会得到同一个矛盾，
            #   要去查「为什么意图和事实对不上」。
            from ..account import consistency as _CN
            if _CN.is_reject(err):
                logger.error("[挂单] %s 被账户一致性校验拒绝：%s", tid, err)
                self.db.log_risk("pending_place_conflict", "%s: %s" % (tid, err[:220]))
                self._push("【矛盾】这笔开仓被一致性校验拦下",
                           "%s\n%s" % (tid, err[:300]),
                           key="pending_place_conflict", min_gap_s=3600)
                return False, None, str(err)
            logger.error("[挂单] %s 下单失败：%s", tid, err)
            self.db.log_risk("pending_place_failed", "%s: %s" % (tid, err[:220]))
            self._push("【拒单】下单失败", "%s\n%s" % (tid, err[:300]),
                       key="pending_place_failed", min_gap_s=3600)
            return False, None, str(err)
        logger.info("[挂单] %s %s %.6f @ %.1f（止损 %.1f，%s） -> %s",
                    tid, api_side, qty, intent.entry, intent.stop, otype,
                    getattr(order, "status", ""))
        self.db.log_risk("pending_placed",
                         "%s %s %.6f @ %.1f" % (tid, api_side, qty, intent.entry))
        # ★★ 2026-12-09（T206 用户要求）：**挂单必须落 orders 表**。
        #
        #   事故现场：生产 orders 表全表只有 16 行，最新一行 12-09 02:11:46，
        #   而且全是 `AI-CLOSE-*` 平仓单。14:45 之后系统明明挂了入场限价单、
        #   止盈单（AI-TPT-）、地板单（AI-SLP-），orders 表**一行都没有** ——
        #   因为 `log_order` 全仓只有两个调用点：`_open`（市价开仓）和
        #   `_close`（AI-CLOSE）。挂单这条路从来没写过。
        #
        #   代价不是"少一张表"：本地没有订单账之后，
        #     · "这张单是谁的"只能去问交易所（悬空依赖，离线就瞎）；
        #     · 撤单/改单的历史无从回溯，用户问「你为啥撤我的单」时没有本地证据；
        #     · 对账只能比持仓，比不了挂单。
        #   所以这里与 `_open` 用**同一个** log_order 口径，不许各写一份。
        try:
            self.db.log_order({
                "ts": int(getattr(intent, "bar_ts", 0) or 0) or int(time.time() * 1000),
                "client_id": str(getattr(intent, "client_id", "") or ""),
                "symbol": self.tcfg.symbol,
                "side": "buy" if api_side == "BUY" else "sell",
                "type": str(otype or ""),
                "qty": float(qty or 0.0),
                "price": float(intent.entry or 0.0),
                "stop_price": _stop_px,
                "reduce_only": 0,
                "status": str(getattr(order, "status", "") or ""),
                "exchange_id": str(getattr(order, "order_id", "") or ""),
                "reason": ("挂单开仓 %s" % tid)[:200],
            })
        except Exception as e:                                  # noqa: BLE001
            # 落库失败不许拖垮下单：单已经出去了，本地账缺一行比丢单一轻。
            # 但必须大喊 —— 静默的账本就是下一个"对不上"的来源。
            logger.error("[挂单] %s 订单落库失败（单已下出）：%s", tid, e)
            self.db.log_risk("pending_order_log_failed",
                             "%s: %s" % (tid, str(e)[:200]))
        return True, order, ""

    #: 撤单时「认定已成交」最多尝试把它落账几次。
    #:
    #: ★ 为什么必须有上限（2026-12-09 T202/R4）：落账可能一直"证明不了"
    #:   （仓位读不到、成交/仓位数据不自洽）。那时如果坚持"不落账就不推进"，
    #:   状态机会每根 5m 重来一次，永远不收敛 —— 这正是本项目最忌讳的
    #:   「永久重试」。所以给一个很小的次数，超过就**放行并大声留痕**：
    #:   宁可留下一条"成交没落账"的可见记录，也不要一个永远转圈的状态机。
    MAX_CANCEL_FILL_BOOK_TRIES = 3

    async def _pending_cancel(self, act, thesis_obj=None) -> bool:
        """撤挂单。“已经不在了”按成功处理（目的状态已达成）。

        ★ B5（2026-12-08 审计）：返回 True/False，**撤单没成不许记成已执行**。
          旧实现返回 None，于是 `_apply_pending_action` 无论撤单成败都会
          `mark_applied` —— thesis 进终态、交易所那张单还挂着，成了没人管的孤儿单。
          孤儿单若之后成交，会被归因成「我方单成交」直接触发硬停。

        ★ client_id 必须和 `_pending_place` 逐字一致（同一个 ``AI-pend-``
          前缀）。两处各写一份就会撤不掉自己的单，而报错只有
          "撤单失败" —— 项目里这类"同一事实两个来源"已经出过很多次，
          所以这里和下单处调**同一个函数** `pending_client_id()`。

        ★★ 2026-12-09（T202/R4）：**「认定已成交」与「成交落账」必须同一个结果**。

          旧实现只做前半句：点查发现这张单已成交 → 返回 True →
          `_apply_pending_action` 立刻 `mark_applied` → thesis 进终态。
          而成交落账（`_attribute_own_fills`）是**另一条链**，它可能
          根本不跑：例如这条 thesis 已经在别的时刻落过账、或者
          `_thesis_in_pos` 认了别的仓 —— 于是"进了终态，成交没落账"。

          `thesis_obj` 就是为此传进来的第二个参数：拿到它才可能在推进
          之前先落账。落不成 → 返回 False（不 mark_applied、不推进终态），
          下一根 5m 再来；`MAX_CANCEL_FILL_BOOK_TRIES` 次之后放行并留痕
          （见那个常量的注释：必须收敛，不许无限重试）。
          `thesis_obj is None`（老调用点 / 测试桩）时保持旧行为。
        """
        tid = str(getattr(act, "thesis_id", "") or "")
        cid = pending_client_id(tid)
        fn = getattr(self.ex, "cancel_order", None)
        if fn is None:
            logger.warning("[挂单] %s 需要撤单，但执行器不支持撤单", tid)
            # 执行器不支持撤单 = 「撤这个动作」根本没发生。
            # 但这是能力缺失、不是暂时失败，重试也不会变好，所以按已处理返回 True
            # （否则状态机会卡在这一步反复重试）。风险事件留痕。
            self.db.log_risk("pending_cancel_unsupported", tid)
            return True
        ok = await fn(client_id=cid,
                      **_kw_if_accepted(fn, reason="state"))
        if ok:
            logger.info("[挂单] %s 已撤单（%s）", tid,
                        getattr(act, "reason", ""))
            return True
        # ★★ 2026-12-09：撤单被拒 / 说"不在簿"时，**先问交易所这张单的下场**，
        #   不要把"挂单已不在簿"直接当成"撤单失败"。
        #
        #   挂单簿只回答「现在还挂着吗」，不回答「为什么不在」。已成交和
        #   已撤在挂单簿里长得一模一样，而把已成交当成失败的方向最糟：
        #   状态机每一轮重试同一个动作（界面「尝试 1/12」就是这么来的），
        #   已成交的单被当成"还挂着"重新挂出去 → 同一笔风险下两次。
        #
        #   定论只信交易所：按 client_id 点查这张单（不是拉挂单簿）——
        #   成交过的单不在簿上，但点查永远查得到 status/executedQty。
        _filled = await self._cancel_says_filled(tid)
        _reprice = str(getattr(act, "reason", "") or "") == "thesis_chase"
        if _filled and not _reprice:
            logger.error(
                "[挂单] %s 撤单被拒，但交易所明确这张单**已经成交** →"
                " 目的已达成（不该当撤单失败重试），成交由对账落账", tid)
            self.db.log_risk(
                "pending_cancel_target_already_filled",
                "%s: reason=%s" % (tid, getattr(act, "reason", ""))[:200])
            # ★ 2026-12-09（T202/R4）：拿到 thesis 才能在推进之前先落账。
            #   拿不到（老调用点 / 测试桩）就保持旧行为 —— 那条分支由
            #   下面那个 warning 留痕，不会静默。
            if thesis_obj is None:
                logger.warning(
                    "[挂单] %s 撤单认定已成交，但没有 thesis 对象 → 无法在此"
                    "落账，保持旧行为（成交由对账落账）", tid)
                return True
            # 与 `_book_thesis_exit` 同一理由用显式 self（桩上没有这个方法）。
            return await DecisionEngine._cancel_finish_filled(
                self, act, thesis_obj)
        if _filled and _reprice:
            # 抬价路径：撤旧必须真撤成功才能挂新。这笔单其实已经成交了，
            # **绝不能**再挂一张 → 返回 False（不挂新单），并大声留痕。
            logger.error(
                "[挂单] %s 抬价前撤单发现旧单**已成交** → 不挂新单"
                "（否则同一笔风险下两次）", tid)
            self.db.log_risk(
                "pending_chase_cancel_but_filled", tid)
            return False
        logger.error("[挂单] %s 撤单失败（%s）", tid,
                     getattr(act, "reason", ""))
        self.db.log_risk("pending_cancel_failed", tid)
        return False

    async def _cancel_finish_filled(self, act, thesis_obj=None) -> bool:
        """撤单时发现「其实已成交」→ **先把这笔成交落账，再允许推进终态**。

        返回 True = 可以 mark_applied（落账成功 / 早就认领过 / 达到重试上限）。
        返回 False = 这次落不了账，**不要推进终态**，下一根再来一次。

        ★ 为什么 already 也算成功（2026-12-09 T202）：认领闸拒绝重复认领时，
          账本里已经有这笔成交的账目了 —— 落账事实存在，只是不是这一次
          落进去的。此时推进终态是对的（否则一条早已记账的成交会把状态机
          永久卡在「尝试」里）。

        ★ 为什么 phantom 算失败：交易所说这单从没成交，那「撤单被拒但已成交」
          这个前提本身不成立 —— 不许拿一个自相矛盾的前提推进终态。
        """
        tid = str(getattr(act, "thesis_id", "") or "")
        _book = "unknown"
        try:
            _book = await DecisionEngine._pending_book_fill(self, thesis_obj)
        except Exception as e:                    # noqa: BLE001
            logger.error("[挂单] %s 撤单认定已成交后落账失败：%s", tid, e,
                         exc_info=True)
            try:
                self.db.log_risk("pending_cancel_fill_book_error",
                                 "%s: %s" % (tid, str(e)[:200]))
            except Exception:                     # noqa: BLE001
                pass
        if _book in ("booked", "already"):
            logger.warning("[挂单] %s 撤单认定已成交，且成交已落账（%s）→ "
                           "允许推进终态", tid, _book)
            return True
        _tries = DecisionEngine._cancel_fill_book_tries(self, tid)
        if _tries >= DecisionEngine.MAX_CANCEL_FILL_BOOK_TRIES:
            # 收敛阀：手数/仓位对不上这类「证明不了」的状态可能永远不好。
            # 到这个次数就必须放行，但**留一条看得见的记录** ——
            # 放行的代价是「成交没落账」，必须有人能看到并核对。
            logger.error(
                "[挂单] %s 撤单认定已成交，但落账连续 %d 次未成（%s）→ "
                "放行（不再重试）。成交可能未落账，需人工核对持仓",
                tid, _tries, _book)
            try:
                self.db.log_risk(
                    "pending_cancel_fill_unbooked",
                    "%s: tries=%d result=%s（放行，成交可能未落账）"
                    % (tid, _tries, _book))
            except Exception:                     # noqa: BLE001
                pass
            try:
                self._push("【成交未落账】%s" % tid,
                           "撤单时交易所说这张单已成交，但连续 %d 次落账未成"
                           "（%s）。已放行、不再重试 —— 请核对持仓与账目。"
                           % (_tries, _book),
                           key="pending_cancel_fill_unbooked", min_gap_s=300)
            except Exception:                     # noqa: BLE001
                pass
            return True
        logger.error(
            "[挂单] %s 撤单认定已成交，但落账未成（%s，第 %d 次）→ "
            "**不推进终态**，下一根再来", tid, _book, _tries)
        return False

    def _cancel_fill_book_tries(self, tid: str) -> int:
        """这条 thesis 已经重试过几次「撤单转落账」。

        判据用**现成的事实**：pending_thesis_actions 里还没 applied 的
        cancel 动作行 —— 每失败一次，本轮的 cancel 动作就留在 applied=0，
        下一根再插一条。不新造计数器（计数器会和真实流水对不上，
        而且进程重启就丢）。
        """
        try:
            rows = self.pending.actions(str(tid)) or []
        except Exception as e:                    # noqa: BLE001
            logger.warning("[挂单] %s 读动作历史失败（按首次尝试处理）：%s",
                           tid, e)
            return 0
        return len([a for a in rows
                    if str(a.get("kind") or "") == "cancel"
                    and not int(a.get("applied") or 0)])

    async def _cancel_says_filled(self, tid: str) -> bool:
        """★ 2026-12-09：撤单失败时，交易所是不是其实已经成交了？

        判据只认交易所的**单**（status=FILLED 或 executedQty>0）。
        查不到 / 执行器不支持 / 抛异常 → False（= 不知道，按没成交处理，
        照旧重试）。「不知道」绝不能当成「成交」，也不能当成「撤不掉」——
        两种误判各有各的代价，但把它当成成交会伪造一笔平仓。
        """
        try:
            st, got = await pending_own_order_probe(
        self.ex, tid, truth=getattr(self, "_order_truth_status", None))
        except Exception as e:                           # noqa: BLE001
            logger.warning("[挂单] %s 撤单后回读交易所失败（按未成交处理）：%s",
                           tid, e)
            return False
        return bool(got > 0 or str(st or "").upper() in _FILLED_STATES)

    async def _pending_chase_working_order(self, cid: str, cache=None):
        """拿到这条 thesis **当前真实挂在交易所上**的那张单（查不到返回 None）。

        ★★ 为什么优先扫 `open_orders()`，而不是 `query_order(client_id=)`：

          撤旧挂新会**复用同一个 client_id**（`pending_client_id()` 是确定性的），
          而按 cid 点查可能拿到**已经撤掉的上一张**。同样的坑
          `_query_system_target_order` 的事故注释里记过一次：止盈单因此每 3 秒
          撤挂一次、空转 30 分钟（879 行日志）。
          未成交单列表里同一时刻只可能有一张同 cid 的单，价格是确定的。
          `open_orders()` 不可用（纸面 / 测试替身 / 基类未实现）时才退回点查。

        Args:
            cid: 这条 thesis 的挂单 client_id（必须与下单处**同一个函数**算出）。
            cache: 可选的**本轮共享**缓存 `{"loaded": bool, "rows": list|None}`。
                同一轮里多条预期只拉一次挂单列表 —— 这一步是 HTTP 请求，
                按条数各拉一次没有意义。

        Returns: 还挂着（NEW / PARTIALLY_FILLED）的那张单对象；否则 None。
        """
        rows = None
        loaded = False
        if isinstance(cache, dict):
            if not cache.get("loaded"):
                cache["loaded"] = True
                cache["rows"] = None
                fn = getattr(self.ex, "open_orders", None)
                if fn is not None:
                    try:
                        cache["rows"] = list(await fn() or ())
                    except Exception as e:            # noqa: BLE001
                        logger.warning(
                            "[挂单] 拉未成交单失败（本轮不判抬价）：%s", e)
            rows = cache.get("rows")
            loaded = rows is not None
        else:
            fn = getattr(self.ex, "open_orders", None)
            if fn is not None:
                try:
                    rows = list(await fn() or ())
                except Exception as e:                # noqa: BLE001
                    logger.warning(
                        "[挂单] 拉未成交单失败（本轮不判抬价）：%s", e)
                    rows = None
            loaded = rows is not None
        for o in (rows or ()):
            if (str(getattr(o, "client_id", "") or "") == cid
                    and _order_still_working(o)):
                return o
        if loaded:
            # 列表拿到了、里面没有这张 → 已成交 / 已撤 / 从未挂出。
            return None
        # 列表拿不到（纸面执行器 / 测试替身 / 基类未实现）→ 退回点查。
        q = getattr(self.ex, "query_order", None)
        if q is None:
            return None
        try:
            o = await q(client_id=cid)
        except Exception as e:                        # noqa: BLE001
            logger.warning("[挂单] 查单失败 %s（本轮不判抬价）：%s", cid, e)
            return None
        return o if _order_still_working(o) else None


    async def _pending_chase_reprice(self, tid: str, thesis_obj,
                                     want_price: float, bar_ts: int,
                                     cache=None) -> bool:
        """T189 接线：挂单未成交 → 按**交易所上那张单的实际价**决定撤旧挂新。

        用户口径（2026-12-08）：

            「B 之后每过 1 根 5m 未成交，限价朝成交方向抬 10U；最多抬 70U；
              超过 35 分钟由 horizon 撤单。」

        `thesis.run()` 已经在 ARMED 分支算出「这一根该挂的价」
        （`RunResult.want_price`，同一个价也用于成交判定）。本函数只做它做不到
        的那一半：**把交易所上的单改成那个价**。

        ★★ 为什么比的是「交易所上的实际价」，而不是库里的 `order_price`：

          库里的 `order_price` 是**计划价**，抬价后不会自动更新（也不许更新，
          它是止损/止盈的几何基准）。拿它比，每根 K 都会判出「变了」→
          每 15 分钟撤挂一次的无谓抖动。拿交易所实际价比是**天然幂等**的：
          只有在真的该抬的时候才动手。

        ★★ 三条不变量（用户两次明确裁决的口径，改错就废掉风控）：

          1. 抬价**只改挂单价**。`stop_price` / `target_price` / 手数一个字节
             都不动 —— 本函数只改 `Action.price`，其余字段原样透传。
          2. **撤旧必须成功才挂新**。撤单没成还去挂新单 = 同一笔仓两张单
             （两张都会成交 → 双开）。撤单失败就记风险事件并返回。
          3. 幂等。两个动作都走 `_apply_pending_action()` →
             `put_action(thesis_id, kind, bar_ts)`：同一根 K 里
             `cancel` 与 `place_order` 是两条不同 kind（都能发），
             而同一种发两次会被挡住（重启重算不会撤挂两遍）。

        ★ 为什么这条路径不新增 action kind：撤单和挂单是既有的两条路
          （`_pending_cancel` / `_pending_place`），它们已经把 client_id 口径、
          幂等键、风控闸门、失败留痕全都做对了。新写一条「改价」的旁路，
          等于把这四件事各写第二份 —— 那正是本项目反复出事的形状。

        Args:
            tid: thesis_id。
            thesis_obj: `pending_thesis_store.thesis_of()` 重建出来的 Thesis。
            want_price: 这一根该挂的价（`RunResult.want_price`）。
            bar_ts: 本轮 5m 的开盘时刻（幂等键的一部分）。
            cache: 见 `_pending_chase_working_order`。

        Returns:
            True = 真的做了「撤旧 + 挂新」；False = 没动单子
            （没启用抬价 / 已对齐 / 查不到那张单 / 撤单没成 / 挂单没成）。
        """
        from . import thesis as _T

        want = float(want_price or 0.0)
        if not (want > 0):
            return False
        # ★ 没配「重算挂单价」的形态 → 一个请求都不发（老行行为逐字不变）。
        #   判据收在 `_reprice_enabled()` 一处：两处各写一份时，一处放宽另一处
        #   没放宽 = 「撤了旧的不挂新的」或「挂了新的没撤旧的」。
        if not _reprice_enabled(thesis_obj):
            return False

        # ★ 幂等前置闸：同一根 K 上已经登记过 cancel 动作 = 这条已经处理过
        #   （进程重启后同一根会被重算一次）。此时直接返回，**不要太早说话** ——
        #   不然后面 `_apply_pending_action` 的「动作不新鲜」会被我们写成
        #   `pending_chase_cancel_failed`，留下一条与事实相反的风险记录。
        _hist = getattr(self.pending, "actions", None)
        if callable(_hist):
            try:
                _rows = _hist(tid) or ()
            except Exception:                        # noqa: BLE001
                _rows = ()
            for _a in _rows:
                try:
                    if (str(_a.get("kind") or "") == "cancel"
                            and int(_a.get("bar_ts") or 0) == int(bar_ts)):
                        return False
                except Exception:                    # noqa: BLE001
                    continue

        cid = pending_client_id(tid)
        order = await self._pending_chase_working_order(cid, cache)
        if order is None:
            # 查不到 = 已成交 / 已撤 / 查询失败 → **什么都不做**。
            # 成交要落账、幽灵成交要自愈，两件事都有各自的既有路径，
            # 这里插一脚只会变成「同一事实两个处置」。
            return False
        actual = float(getattr(order, "price", 0.0) or 0.0)
        if not (actual > 0):
            actual = float(getattr(order, "stop_price", 0.0) or 0.0)
        if not (actual > 0):
            return False                  # 拿不到实际价 → 不猜，不动单子

        # ★ 价格量化口径只有执行器知道（tick + price_precision），所以问它 ——
        #   与地板单 / 止盈单那两处**同一个口径**（见它们的「价格量化」注释）。
        want_q = want
        _rp = getattr(self.ex, "round_price", None)
        if _rp is not None:
            try:
                want_q = float(await _rp(want))
            except Exception:                        # noqa: BLE001
                want_q = want

        # ① 已经挂在「这一根该挂的价」上 → 不撤不挂。**幂等靠这一行。**
        if abs(float(actual) - float(want_q)) <= _CHASE_PRICE_TOL:
            return False

        # ② 先撤旧单（复用既有 cancel 路径 + 既有幂等键）
        #
        #   ★ reason 沿用 "thesis_chase"（两条重算路径共用）：`_cancel_says_filled`
        #     用它区分「这是重挂，不是终态撤单」—— 换一个新字符串就必须同步改
        #     那里，否则「撤单被拒但已成交」会被当成普通撤单失败重试（同一笔
        #     风险挂两次）。字符串是**契约**，不是文案。
        _cancel = _T.Action(kind="cancel", thesis_id=tid,
                            reason="thesis_chase", state_after=_T.ARMED)
        if not await self._apply_pending_action(_cancel, thesis_obj, int(bar_ts)):
            # ★★ 撤单没成 = **绝不许挂新单**（否则同一笔仓两张单 = 双开）。
            #   旧单还在原价挂着，下一根重算出同一个结论再试一次；
            #   这里只留痕，不猜原因、也不去「补挂一张」。
            logger.error(
                "[挂单] %s 抬价想挂 %.2f，但撤旧单（原价 %.2f）没成功"
                " → 本根不挂新单（避免同一笔仓两张单）", tid, want_q, actual)
            try:
                self.db.log_risk(
                    "pending_chase_cancel_failed",
                    "%s: 抬价到 %.2f，撤旧单（%.2f）失败 → 不挂新单"
                    % (tid, want_q, actual))
            except Exception:                        # noqa: BLE001
                pass
            return False

        # ③ 撤掉之后才按新价挂 —— 除了 price，其余字段与首次挂单逐字相同：
        #    side / order_type / stop_price / target_price 都不动。
        #
        # ★★ 手数必须**从那张真正挂着的单上抄下来**（剩下的、还能成交的那部分），
        #   而不是让仓位闸按新价现算。现算会把「抬价」变成「顺手改仓」：
        #   挂单价往成交方向让 70 点之后，止损距离与保证金上限都变了，
        #   实测 100U 本金下 0.008 → 0.007 张（12%）。
        #   ★ 减掉已成交部分是必须的：部分成交的单还剩多少，交易所说了算。
        _kept_qty = 0.0
        try:
            _kept_qty = float(getattr(order, "qty", 0.0) or 0.0)
            _filled = float(getattr(order, "executed_qty", 0.0) or 0.0)
            if _kept_qty > 0 and _filled > 0:
                _kept_qty = max(0.0, _kept_qty - _filled)
        except (TypeError, ValueError):
            _kept_qty = 0.0
        _place = _T.Action(
            kind="place_order", thesis_id=tid, reason="thesis_chase",
            price=float(want_q),
            side=str(getattr(thesis_obj, "side", "") or ""),
            order_type=str(getattr(thesis_obj, "order_type", "") or ""),
            state_after=_T.ARMED,
            qty=_kept_qty)
        if not await self._apply_pending_action(_place, thesis_obj, int(bar_ts)):
            logger.error(
                "[挂单] %s 抬价：旧单已撤，但按 %.2f 挂新单没成功 → "
                "本仓位此刻在交易所上没有进场单（下一根重试）",
                tid, want_q)
            try:
                self.db.log_risk(
                    "pending_chase_place_failed",
                    "%s: 旧单已撤，按 %.2f 挂新单失败（本根无进场挂单）"
                    % (tid, want_q))
            except Exception:                        # noqa: BLE001
                pass
            return False

        # ★★ T266：这条日志/风险事件现在服务**两条**重算路径（三引线抬价、
        #   chan_pb 每根 15m 收盘按通道重算），所以文案按 kind 区分 —— 否则
        #   事后翻日志会以为通道重算也是「抬价」，两种归因混在一起。
        _why_rp = ("通道重算（15m回调通道多）" if _T.is_chan_pb(thesis_obj)
                   else "抬价")
        logger.warning(
            "[挂单] %s %s：挂单价 %.2f → %.2f（止损 %.2f / 止盈 %.2f 不动）",
            tid, _why_rp, actual, want_q,
            float(getattr(thesis_obj, "stop_price", 0.0) or 0.0),
            float(getattr(thesis_obj, "target_price", 0.0) or 0.0))
        try:
            self.db.log_risk(
                "pending_chase_repriced",
                "%s: 挂单价 %.2f → %.2f（%s）"
                % (tid, actual, want_q, _why_rp))
        except Exception:                            # noqa: BLE001
            pass
        return True

    async def _book_pending_exit(self, tid: str, pos: dict, qty: float,
                                 exit_price: float, fill_fee: float,
                                 reason: str, thesis_stop: float = 0.0,
                                 exit_ts: int = 0) -> tuple:
        """把「挂单策略仓已经平掉」这件事**记账**。平仓记账的唯一实现。

        ★ 为什么必须收成一个函数（T153，2026-12-05）：

          在限价止盈之前，挂单策略的平仓只有一个来源 —— 本地状态机推 `close`
          → `_pending_close` → 市价单 → 拿成交回报记账。多了一个 maker 出场
          来源之后，**同一个事实**（这笔仓平了、平在什么价、付了多少费）
          就有了两个产生地：市价单（`_pending_close`）和交易所那张限价单成交
          （`_reap_system_target_fill`）。

          本项目的病历里，「同一事实两个来源」已经出事过 8 次，其中一次就是
          开仓费写死 0、一次是平仓价记成 0。所以这里**不新增第二条记账逻辑**：
          两个来源都只交出 `(exit_price, fill_fee)`，记账全部走这里。

        ★ 参数口径：
            `fill_fee`  平仓那一侧的手续费（市价单是 taker、限价单是 maker）。
                         拿不到真实值时由调用方按**保守方向**（多算成本）估算，
                         本函数不猜。
            `thesis_stop` 预期上的止损价，仓位对象上丢了止损时的兜底
                         （1R 口径 = |入场 − 止损| × 手数）。

        Returns:
            `(毛, 费, 净)`。调用方只在需要打日志时用得上。
        """
        side = "SELL" if str(pos.get("side") or "long") == "long" else "BUY"
        # ★ 平仓必须同步关账。不关的后果不是"少一行统计"：
        #   下一轮对账会看到「交易所有平、库里还开着」，而解释差额的成交
        #   带 `AI-` 前缀 → 判 ours → **硬停**。平仓路径自己制造硬停。
        entry = float(pos.get("entry") or 0.0)
        # ★★ 统一口径（2026-11-24）：毛/费/净一律走 `close_booking()`。
        #   这里以前写的是 `"fee": 0.0, "pnl_net": pnl` —— 开仓费和平仓费
        #   两边都不记，pnl_net 等于毛盈亏，系统性地偏乐观。
        pnl, fee_total, pnl_net = close_booking(
            pos, exit_price, fill_fee, qty,
            pos.get("side"))
        # ★★ T166（2026-12-07）：MFE/MAE 必须按**官方 1m**回算，不许用内存 best/worst。
        #
        #   实测：最近 5 笔系统单里 id 92、88 的 mfe/mae 都是 0.0，
        #   而它们分别是 -4.38 / -8.05 的亏损单 —— MAE 不可能是 0。
        #   根因是**同一事实两条路径两种数据质量**（第 ① 类）：
        #     · 对账路径（上面 3008 行那段）用 _mfe_mae_from_bars
        #       按 1m K 线重算 → id=80 有真值
        #     · 本路径原先走 mfe_mae=True 取 pos["best"]/["worst"]，
        #       而这两个字段**只有接管仓路径在维护**（5800 行附近），
        #       挂单仓从不更新 → 恒等于入场价 → mfe=mae=0
        #   于是「这笔出场是不是太早」对挂单策略完全无从判断，
        #   而这正是用户最初提的问题。
        #
        #   ★ 取不到行情时退回内存值：宁可要一个粗略的数也不要留 0。
        #     但两者都可能"没算准"，所以 override 只在**两个值都有**时生效
        #     （_settle_close 的既有约定：任一为 None 就整体不采用）。
        _xts = int(exit_ts or time.time() * 1000)
        try:
            _bm, _ba = await self._mfe_mae_from_bars(pos, _xts)
        except Exception as e:                              # noqa: BLE001
            logger.warning("[挂单] %s MFE/MAE 按 1m 回算失败（%s），退回内存值",
                           tid, str(e)[:70])
            _bm = _ba = None
        _has_bars = _bm is not None and _ba is not None

        # ★★ BOOK-1：按 lot 分笔结算（每个 lot 自身 entry × 自身 qty）。
        _g, _f, _n = self._settle_close(
            pos, qty, exit_price, fill_fee,
            reason,
            exit_ts=_xts, symbol=self.tcfg.symbol,
            paper=int(pos.get("paper") or 0),
            # T166：拿得到 1m 行情就用回算值（mfe_mae=False + 两个 override），
            # 拿不到才退回内存 best/worst（mfe_mae=True）。
            mfe_mae=(not _has_bars),
            mfe_override=(_bm if _has_bars else None),
            mae_override=(_ba if _has_bars else None),
            strategy=getattr(self.tcfg, "strategy", ""))
        if abs(_g - pnl) > 1e-6 or abs(_f - fee_total) > 1e-6:
            logger.error("[挂单] %s 分笔结算与整体不一致：毛 %.6f vs %.6f，费 %.6f vs %.6f",
                         tid, _g, pnl, _f, fee_total)
            try:
                self.db.log_risk("pending_close_lot_mismatch",
                                 "%s: 毛 %.6f vs %.6f（qty=%.6f entry=%.2f）"
                                 % (tid, _g, pnl, float(pos.get("qty") or 0.0), entry))
            except Exception:
                pass
        pnl, fee_total, pnl_net = _g, _f, _n
        # ★★ P3：把 R 倍数补上（2026-11-25 交易域审查）。
        #
        #   `pending_thesis_store.set_exit()` 从写出来那天起**零调用** ——
        #   全仓 grep 过：只有定义，没有任何调用点。于是生产库 22/22 行
        #   `net_r` 全是 0.0，连 6 笔止盈、9 笔止损都是 0。
        #
        #   这不是"少一列统计"：回测按 R 说话、实盘只记了 USDT，两者之间
        #   就少了一个兑换率 —— 库里根本回答不了「这套策略到底赚不赚」。
        #
        #   1R 的口径与开仓时**同一个**：`qty × |入场价 − 止损价|`
        #   （止损距离就是 1R，见 `pending_plan._stop_distance` 的 docstring）。
        #   分母为 0（没止损）时**不写**，而不是写 0 —— 写 0 会被读成
        #   "打平"，把"量不了"伪装成一个结论。
        #
        # ★★★ 两个 R 的口径对齐（2026-11-26 用户裁决，**别再重新讨论**）
        #
        #   本项目同时存在两个叫「R」的量，它们不是同一个东西，也不该被
        #   统一成一个 —— 各有各的用途：
        #
        #     ┌────────────────────────────────────────────────────────┐
        #     │ A. 系统 R（止损 R）＝ 入场价 − 止损价（乘手数＝风险金额）│
        #     │    用途：定仓、记 PnL、算本函数写的 `net_r`、算费/R      │
        #     │    定义在 `sizing.py` / `pending_plan._stop_distance()`  │
        #     ├────────────────────────────────────────────────────────┤
        #     │ B. 用户 R（振幅 R）＝ 最高 − 最低（那根 K 的振幅）       │
        #     │    用途：**只用反包K 的止盈基数**                       │
        #     │          target = 入场 + 0.6 × 振幅                     │
        #     │    定义在 `engulf.py`（`amplitude()` / TARGET_AMP_MULTIPLE）│
        #     └────────────────────────────────────────────────────────┘
        #
        #   为什么不能统一：用户原话「你不能因为我们在更好的位置买到了，
        #   就缩短止盈距离」—— 反包K 的限价入场在实体的 90% 位置，比收盘价
        #   更靠下，若用止损距离当止盈基数，等于"因为我们买得便宜所以目标
        #   也压近"，那是把运气当成策略。所以止盈必须按**振幅**给。
        #
        #   为什么记账仍用止损 R：止损 R 才是"亏多少钱"的真实尺度。
        #   两者之间有稳定的换算关系（实测中位）：
        #
        #       止损距离 ≈ 0.364% × 价格
        #       0.6 × 振幅 ≈ 0.71 × 止损距离      ← 所以「0.6 振幅」≈ 0.71R
        #
        #   ★ 因此本函数写出的 `net_r` **永远是止损口径**。看到反包K 的
        #     net_r = +0.7 时不要以为"没到 0.6 倍"，那是 0.6×振幅 兑现了。
        #     反过来，回测里说的「+0.333R」也是止损口径，可以直接对比。
        try:
            _stop = float(pos.get("stop") or 0.0) or float(thesis_stop or 0.0)
            _risk = abs(entry - _stop) * qty
            if _risk > 0:
                # ★ PRICED-1：这里是**真价**（来自成交回报的 `fill.price`），
                #   显式标 priced=True，不靠缺省值推断。
                self.pending.set_exit(
                    tid, int(time.time() * 1000), exit_price, pnl_net / _risk,
                    note="R = 净盈亏 ÷ (手数 × 入场到止损的距离)", priced=True)
                logger.info("[挂单] %s 落 R：净 %+.2f / 1R %.4f = %+.3fR",
                            tid, pnl_net, _risk, pnl_net / _risk)
            else:
                logger.warning("[挂单] %s 平仓但算不出 1R（入场 %.2f / 止损 %r）"
                               "→ net_r 不写，保持原值", tid, entry, _stop)
        except Exception as e:
            logger.error("[挂单] %s 写 net_r 失败：%s", tid, e, exc_info=True)
            self.db.log_risk("pending_net_r_failed", "%s: %s" % (tid, str(e)[:200]))

        self.pos = None
        logger.info("[挂单] %s %s 平 %.6f @ %.2f（%s，毛 %+.2f / 费 %.4f / 净 %+.2f）",
                    tid, side, qty, exit_price, reason,
                    pnl, fee_total, pnl_net)
        # 进程内先出场 → 撤掉地板单（"谁先发生谁说了算"）
        try:
            await self._cancel_system_stop_order(
                "挂单策略已平仓：%s" % str(reason)[:40])
        except Exception as e:                           # noqa: BLE001
            logger.warning("[地板] 挂单平仓后撤地板单失败（不影响交易）：%s", e)
        # ★ T153：仓已经平了，那张**限价止盈单**必须一起撤。
        #   不撤的话它会一直躺在目标价上：reduceOnly 单开不出反向仓，
        #   但下一笔仓万一 entry_ts 撞上就会复用它，把新仓误平在旧目标价上。
        try:
            await self._cancel_system_target_order(
                "挂单策略已平仓：%s" % str(reason)[:40])
        except Exception as e:                           # noqa: BLE001
            logger.warning("[止盈单] 挂单平仓后撤止盈单失败（不影响交易）：%s", e)
        # 钱动了就要叫人（不节流）
        self._push(
            "【平仓·挂单策略】%s %s 净 %+.2fU" % (self.tcfg.symbol, side, pnl_net),
            "原因：%s\n成交 %.2f｜形态：%s\n毛 %+.2f｜费 %.4f"
            % (reason, exit_price, tid, pnl, fee_total))
        return pnl, fee_total, pnl_net

    async def _pending_close(self, act, thesis_obj) -> bool:
        """平掉持仓。手数用**仓位事实**（self.pos），不用计划里的 qty。

        ★ B5（2026-12-08 审计）：返回 True = 这笔仓**确实处理完了**
          （平掉 / 撤掉幽灵单 / 止盈单已成交）。
          返回 False = 没平（接管仓差额待归因、不是本策略的仓）。
          旧实现返回 None，`_apply_pending_action` 于是无论真的平没平都
          `mark_applied` —— thesis 进终态而仓位还开着，之后再没人管它。

        ★ 为什么不能用计划 qty：计划的 qty 是「打算开多少」，而平仓要平「
          实际持有多少」。两者不一致的场景很常见（部分成交、手工干预、
          强平）。用计划量会平不干净或超卖 —— 而超卖在合约上等于反向开仓。
        """
        tid = str(getattr(act, "thesis_id", "") or "")
        pos = self.pos or {}
        qty = abs(float(pos.get("qty") or 0.0))
        if qty <= 0:
            # ★★ 空仓却要平仓 = 状态机推演出了「不存在的仓位」。
            #
            #   2026-11-25 线上实证：14:50 挂单成功、14:55 就来了一条 close，
            #   而交易所那两张 `AI-pend-*` 单始终是 NEW、executed_qty=0。
            #   原来这里只 `return` —— 于是那张**真实挂单**留在交易所，
            #   没有任何预期再管它（孤儿单）。若它之后成交，会被归因成
            #   "我方成交"从而触发硬停；不成交则白占保证金。
            #
            #   正确动作：这张单本来就不该存在，**撤掉它**。
            #   撤单是安全的：没有仓位，撤的是挂单，不可能亏钱。
            #
            # ★★ 只有「真的一无所有」才算幽灵（2026-11-25 二次实证）：
            #
            #   当天 16:45 自检单平仓时这里误判了一次：`self.pos` 是空的，
            #   但那笔仓被对账接管进了 `self.adopted_pos`（人工仓），
            #   于是日志写着「判定为幽灵成交」，**真实持仓却没被平掉**，
            #   仓就那么裸着开在交易所上。
            #
            #   所以判据必须是「系统仓 + 接管仓都为 0」。接管仓非空时
            #   绝不能撤单走人 —— 那等于一边说"没有仓"、一边把保护单撤了。
            #   也不能替用户平掉（§13.2：接管仓不判策略出场），
            #   所以记一条风险事件交给人看着，这是唯一不越权的处置。
            _adopted_qty = abs(float(
                (getattr(self, "adopted_pos", None) or {}).get("qty") or 0.0))
            if _adopted_qty > 0:
                logger.error("[挂单] %s 需要平仓，但系统仓为空、接管仓还有"
                             " %.6f → 这不是幽灵成交，是成交被归到了人工仓；"
                             "不动仓、不撤单，记风险事件等人处理",
                             tid, _adopted_qty)
                self.db.log_risk(
                    "pending_close_hits_adopted_position",
                    "%s 系统仓空 / 接管仓 %.6f / 差额待归因"
                    % (tid, _adopted_qty))
                # ★ B5：**没平仓**，返回 False。让上层把 thesis 留在未完成态，
                #   由人来处置；记成已执行等于宣布「这笔仓平掉了」而它还在。
                return False
            logger.warning("[挂单] %s 需要平仓但引擎认为空仓 →"
                           "判定为幽灵成交，撤掉交易所上这张单", tid)
            self.db.log_risk("pending_close_without_position", tid)
            from . import thesis as _T
            _cancelled = await self._pending_cancel(_T.Action(
                kind="cancel", thesis_id=tid,
                reason="幽灵成交（本地认为已成交，实际未成交）"))
            # ★ B5：幽灵单已被撤掉 -> 这件事**处理完了**（目的状态达成），返回 True；
            #   撤单没成 -> 那张单还在交易所，必须返回 False 让上层重试。
            return bool(_cancelled)

        # ★★ 只能平**自己开的**仓（2026-11-24 生产事故的第二道闸）。
        #
        #   判据用 `open_reason`：挂单成交写的是 `"挂单成交"`，而对账接管
        #   写的是 `ADOPT_REASON`（`实盘对账接管`）。手单/接管仓永远不等于
        #   `"挂单成交"`，所以这条能挡住「拿策略动作平人工仓」。
        #
        #   ★ 为什么不在这里看 `_is_adopted()`：那道闸在 `_step_pending`
        #     入口（更早、覆盖面更大）。这里是**纵深防御**：即使将来有人
        #     在别处（自检、补单、脚本）直接调 `_pending_close`，
        #     也不会把不属于这条 thesis 的仓卖掉。
        #
        #   实测事故：11-24 09:00 的 close 动作平掉的是
        #   `open_reason='实盘对账接管'`、qty 0.032、entry 60880 的人工仓，
        #   而那条 thesis 计划的量是 0.010 且**一张单都没挂出去**。
        _oreason = str(pos.get("open_reason") or "")
        if _oreason != PENDING_FILL_REASON:
            logger.error(
                "[挂单] %s 拒绝平仓：当前持仓不是挂单策略开的"
                "（open_reason=%r，数量 %.6f）—— 不碰它",
                tid, _oreason, qty)
            try:
                self.db.log_risk(
                    "pending_close_not_owned",
                    "%s: open_reason=%r qty=%.6f" % (tid, _oreason, qty))
            except Exception:
                pass
            # ★ B5：这不是「平完了」，是「拒绝平」。返回 False，
            #   thesis 不许进终态 —— 否则这笔仓再没人管。
            return False

        side = "SELL" if str(pos.get("side") or "long") == "long" else "BUY"

        # ★★ T153：先问交易所那张**限价止盈单**成交了没有。
        #
        #   限价止盈挂在目标价上，价格一摸到就成交（maker），比 5m 收盘驱动的
        #   本地状态机更早。它已经成交的话仓位其实已经平了 —— 这时再市价平
        #   一遍会被交易所按 reduceOnly 直接拒，而账还开着（随后对账看到
        #   "我方单成交、回报丢了" → 硬停）。
        #   所以先收这张单的成交回报：收到了就按它的成交价记账并结束，
        #   收不到才走下面的市价路径（**兜底永远在**，不许让仓位没有出场）。
        if await self._reap_system_target_fill("平仓前确认止盈单"):
            # 限价止盈单已成交 -> 仓位其实已经平了，这件事完成。
            return True

        # ★★ T167（2026-12-07 用户裁决 C2）：止盈类出场的**判定价偏差守卫**。
        #
        #   问题（问题 C）：thesis 状态机用**整根 K 线**的极值判「target 已触及」
        #   （thesis.py:2084「窗口已开：整根 K 线期间回抽单都挂着，碰到就是成交」），
        #   而这里用**当前市价** taker 成交。判定用的是历史极值，成交用的是现价 ——
        #   价格在 K 线内摸到目标又走远时，账上写着「止盈出场」，实际是亏损离场。
        #   而 action 里本来**带着判定价**（thesis.py:2005 `price=thesis.target_price`），
        #   这里以前一次都没读过。
        #
        #   实测（最近 5 笔系统单）：
        #     id=92 空 @44622.88 → 44800.0   -4.38U  原因「target」
        #     id=88 空 @50911.63 → 51153.3   -8.05U  原因「closed_below_entry」
        #   空单 target 在**下方**（pending_plan.py:1470 校验 stop > order > target），
        #   平在 44800 说明价格反而涨上去了 —— 判定价与成交价彻底脱节。
        #
        #   ★ 方向不对称，这是守卫存在的全部理由：
        #     · 止损类（stop / closed_below_entry / effective_break / breakeven_ratchet）
        #       要的是**确定性** —— 价格差也要走，市价平，绝不许因为"价格不好"而留着。
        #     · 止盈类（target / panic_bar）要的是**价格** —— 已经跑掉的目标不值得用
        #       0.05% 的 taker 去追，那等于把止盈做成亏损。
        #
        #   ★ 用户裁决 3：限价止盈单还挂着时，**按当前价重挂目标**，不当场市价平。
        #     顺带省下 taker 手续费（0.05% vs 0.02%），与 T153 的 maker 口径一致。
        #
        #   ★ 容差口径 0.3R：P3 分批止盈本身就按 R 说话（「到 2R 减 1/3」），
        #     所以「差多少算跑远了」天然该用 R 量。0.3R 以内视为正常滑点。
        #     取不到 R（没止损）时不启用守卫 —— 没有尺子就别量，照旧市价平。
        _why = str(getattr(act, "reason", "") or "")
        if _why in PENDING_PROFIT_TAKE_REASONS:
            _judge_px = float(getattr(act, "price", 0.0) or 0.0)
            _entry_px = float(pos.get("entry") or 0.0)
            _stop_px = float(pos.get("stop") or 0.0)
            _tol = (abs(_entry_px - _stop_px) * PENDING_JUDGE_TOL_R
                    if (_entry_px > 0 and _stop_px > 0) else 0.0)
            _cur_px = 0.0
            if _judge_px > 0 and _tol > 0:
                try:
                    _cur_px = float(await self.ex.mark_price())
                except Exception as e:                  # noqa: BLE001
                    _cur_px = 0.0
                    logger.warning(
                        "[挂单] %s 取不到现价（%s）→ 判定价守卫跳过，照常市价平",
                        tid, str(e)[:60])
            if _judge_px > 0 and _cur_px > 0 and _tol > 0:
                # 平仓方向：多单 SELL、空单 BUY。「劣化」= 平仓价比判定价差。
                _worse = ((_judge_px - _cur_px) if side == "SELL"
                          else (_cur_px - _judge_px))
                # 取证（用户裁决 C2 的 ①）：无论走不走守卫，偏差都要落库。
                #   以前这个偏差**根本不存在**于任何表里，事后只能靠猜。
                try:
                    self.db.log_risk(
                        "pending_close_judge_price",
                        "%s: 判定价 %.2f / 现价 %.2f / 偏差 %+.2f（容差 %.2f）"
                        % (tid, _judge_px, _cur_px, _worse, _tol))
                except Exception:                        # noqa: BLE001
                    pass
                if _worse > _tol:
                    logger.warning(
                        "[挂单] %s 止盈判定价 %.2f 已被跑远（现价 %.2f，劣化 %+.2f > 容差 %.2f）"
                        "→ 不追市价，按当前价重挂 maker 止盈单",
                        tid, _judge_px, _cur_px, _worse, _tol)
                    if await self._replace_system_target_at(tid, pos, qty, side, _cur_px):
                        return
                    logger.warning(
                        "[挂单] %s 重挂 maker 止盈单失败 → 退回市价平（仓位必须有出场）",
                        tid)

        # ★★ 平仓必须用 `market_order`，不能走 `place_order(order_type="MARKET")`。
        #
        #   2026-11-20 实测（链路自检单）：`place_order` 只接受
        #   LIMIT/STOP_MARKET/STOP/TAKE_PROFIT_MARKET，传 MARKET 会被执行器直接拒：
        #       [挂单] ... 平仓失败：不支持挂单类型 'MARKET'
        #   也就是说**挂单策略从来平不掉仓**。一天里唯一的证伪机会就是真成交一笔。
        #   平仓的专用入口一直是 `market_order(reduce_only=True)`（_open/_close 都走它，
        #   而且它会对 reduce_only 放行熔断）。
        # ★★ 2026-12-06（T159 生产事故）：这里原来是 "pend"，于是平仓单的
        #   clientOrderId 是 AI-pend-<sha1(tid)[:12]>，而**开仓单**是
        #   AI-pend-<sha1(tid)[:16]> —— 同一个哈希，只差截断长度，
        #   前 12 位完全相同。
        #
        #   实测证据（12-05 14:30:08）：
        #     开仓  SELL LIMIT  cid=AI-pend-6c5d9a5f6f5aaf1c
        #     平仓  BUY  MARKET cid=AI-pend-6c5d9a5f6f5a
        #   按 cid 查/按前缀分类时，这张**方向相反**的平仓单会被当成开仓单
        #   —— 与 T153（"按 id 查回来的不一定是当前那一个"）同一根因，
        #   也正是这次"平仓被记成开仓"的观感来源。
        #
        #   修法：平仓走**自己的前缀** AI-cls-。前缀的唯一职责就是让人和代码
        #   一眼分清"这是入场还是出场"，复用进场前缀等于把这个信息扔掉。
        fill = await self.ex.market_order(
            side, qty, reason=("挂单平仓 %s" % tid), reduce_only=True,
            client_id=pending_close_client_id(tid))
        if not getattr(fill, "ok", False):
            err = str(getattr(fill, "reason", "") or "未知原因")
            logger.error("[挂单] %s 平仓失败：%s", tid, err)
            self.db.log_risk("pending_close_failed", "%s: %s" % (tid, err[:220]))
            raise RuntimeError(err)

        exit_price = float(getattr(fill, "price", 0.0) or 0.0)
        if exit_price <= 0:
            try:
                exit_price = float(await self.ex.mark_price())
            except Exception:
                exit_price = float(pos.get("entry") or 0.0)

        await self._book_pending_exit(
            tid, pos, qty, exit_price, getattr(fill, "fee", 0.0),
            "挂单策略出场（%s）" % str(getattr(act, "reason", "")),
            thesis_stop=float(getattr(thesis_obj, "stop_price", 0.0) or 0.0))
        # ★ B5：真平掉了，才允许上层 mark_applied。
        return True

    def _plan_leverage(self) -> float:
        """计划杠杆。永续口径（现货那条 `return 1.0` 已删）。

        ★★ 2026-11-17 修：**挂单路径固定用配置的 `max_leverage`**。

        原来这里是 `min(trend_leverage, max_leverage)`，而
        `trend_leverage` 默认 **1.0** —— 于是 `main.py` 拿着
        1.0 去交易所设杠杆，而 `sizing` 那边按 22 倍算保证金。
        同一个仓位在两处有两个杠杆 —— 又一个「同一件事两个来源」。

        永续挂单的仓位是“风险定仓”算出来的，它的保证金、
        爆仓距离、最远止损都由这个杠杆推出来，不能取小。

        保留原引擎对 trend/scalp 的口径（它们是满仓思路，
        与风险定仓不同）—— 所以按策略分流，不是一刀切改。

        ★★ 2026-12-04：挂单模式的返回值**不再是「实际会用的杠杆」**。

        挂单杠杆现在逐笔推导（`1/(SAFETY_MULTIPLE × R% + mmr)`，R 由结构位
        与波动率定），在下单前由本文件 `set_leverage(lev)` 那一处应用。
        所以这里的 `tcfg.max_leverage` 只是一个**历史基线**：

          · `main.py` 启动时**禁止**在挂单模式调用它去改交易所杠杆
            （否则重启时有持仓就会被改成配置值，爆仓早于止损）；
          · 它的唯一作用是非挂单路径的默认值。

        保留返回值而不是改成抛异常：`test_pending_wiring` 用它做
        「配置键 → cfg」的连通性检查，那条检查仍然有意义。
        """
        if self._is_pending():
            lev = float(self.tcfg.max_leverage)
        else:
            lev = min(float(self.tcfg.trend_leverage),
                      float(self.tcfg.max_leverage))
        if lev <= 0:
            raise ValueError("杠杆必须 > 0（当前 %r），拒绝带着 0 杠杆下单"
                             % (lev,))
        return lev

    def _qty_step(self) -> float:
        """数量步长。★ 只有一个来源：`cfg.trading.qty_step`。

        以前这里有一个 `if _is_spot(): return 0.00001`。现货步长和永续差
        **100 倍**，用错不会报错，只会把仓位算成 0（永续按现货步长）
        或者差 100 倍（现货按永续步长）。分支删了，不存在“选错”这件事。
        """
        return self.tcfg.qty_step

    def _fee_buffer(self) -> float:
        """下单时预留的手续费/滑点缓冲。

        现货 0.3%：买入要付 taker 0.1%，再算滑点和取整余量，
        不留够的话账户 100U 按 100U 下单会被交易所按余额不足直接拒掉。

        永续也要留，只是以前留的是 0。以前没暴露是因为 100U 账户被
        step 取整救了：名义 100U / 价 78015 / step 0.001 -> 只有 0.001 手，
        真实名义 78U，自然空出 22U。
        但这个"空出来"是运气，不是设计：一旦权益刚好落在
        step 的整数倍上（例如 780.15U 时 floor 出 0.01 手 = 780.15U 名义），
        1x 下保证金 = 名义额 = 全部权益，再加上 taker 费，
        下单就会以「保证金不足」被拒——而且是在趋势信号刚出现的时刻。
        留 0.1%（覆盖 0.05% taker 与滑点）把这个洞堵上。
        """
        # ★ 永续 0.1%（覆盖 0.05% taker 与滑点）。现货那个 0.3% 已删。
        return 0.001

    def _affordability_note(self, price: float, equity: float) -> str:
        """资金不够建仓时返回说明文字，够则返回空串。

        为什么要单独判断：策略的"空仓等待"有两种完全不同的原因——
        信号没到（继续等就好）、或者钱不够（等再久也不会成交）。
        混在同一句日志里，运维会一直等一个永远不会来的成交。
        """
        if equity <= 0:
            return "余额为 0，无法交易｜请确认 USDT 在【合约钱包】"
        step = self._qty_step()
        lev = self._plan_leverage()
        need_notional = max(self._min_notional(), 1.0)
        # 一手 = 一个步长；连一手都不够就没法建仓
        one_lot = step * price / lev
        if equity < one_lot or equity * lev < need_notional:
            return ("资金不足：权益 %.2fU，建一手至少需要 %.2fU 名义（一手 %.6f BTC ≈ %.2fU）"
                    "｜请确认 USDT 在合约钱包" % (equity, need_notional, step, step * price))
        return ""

    def _min_notional(self) -> float:
        """最小名义（永续 55U 带 10% 余量）。现货那个 5U 已删。

        ★ 这个值对小账户是“能不能建仓”的硬门槛，不是建议值。
        """
        return self.tcfg.trend_min_notional

    def _sizing_params(self):
        """读 4 个仓位参数（本金/风险%/杠杆/保证金上限）。

        两层来源，顺序不能反：

        1. **settings（Web 配置库）优先**，每次都现读。
           这 4 个值可以在页面上实时修改，缓存一份就意味着
           "改完之后第一笔还按旧参数下单"。

        2. 读不到时退回 self.tcfg。
           main.py 启动时已经跑过 settings.apply_to(cfg.trading)，
           所以 tcfg 本身就是这 4 个参数的一份快照 —— 退回去用的
           仍然是真配置，不是硬编码默认值。这点必须说清楚：
           它不是"猜一个值继续下单"，而是"用启动时那份真值"。

        只有两层都拿不到（tcfg 缺字段）时才返回 None 并拒绝开仓。
        """
        # getattr 而不是 self.settings：有测试用 __new__ 直接造引擎再塞属性，
        # 绕过 __init__。硬属性访问会在那里抛 AttributeError，
        # 而那个异常长得像"代码写错了"，其实只是测试的构造方式不同。
        settings = getattr(self, "settings", None)
        if settings is not None:
            try:
                s = settings.sizing()
                if s:
                    # ★★ 2026-12-03（SIZE-CAP）：这里**故意不补**
                    #   `sizing.margin_cap_pct`。
                    #
                    #   我上一版把它补成 4 键，想让所有调用点看到同一形状 ——
                    #   结果趋势路径（`gates.py` 的 GuardConfig）也读到了 40%，
                    #   `trend_lifecycle` / `trend_plan_boundaries` / `liq_vs_stop`
                    #   等 32 个用例立刻变红，因为 1x 满仓时保证金恒等于本金
                    #   的 100%，40% 会把每一笔都拦掉。
                    #
                    #   结论：这两条路径的保证金上限**不能共用一把键**，
                    #   所以这里保持 3 键原样，需要 40% 的那条路径
                    #   （`_pending_size`）自己去取 `DEFAULT_MARGIN_CAP_PCT`。
                    return s
            except Exception:
                logger.warning("[ENGINE] 读 Web 仓位参数失败，退回启动快照",
                               exc_info=True)
        # 字段名必须和 SettingsStore.apply_to() 里的映射一致，否则会静默错位：
        #   sizing.capital  -> paper_balance   （TradingCfg 没有 capital 字段）
        #   sizing.risk_pct -> risk_pct
        #   sizing.leverage -> max_leverage
        # 这里曾经按 "capital"/"leverage" 去取，两个属性都不存在，
        # 于是每一笔都返回 None、每一笔都拒绝开仓 —— 全量测试里 60 个用例
        # 一起变红才暴露出来。硬属性名和实际 dataclass 对不上，就是这么静默。
        snap = {
            "sizing.capital": float(getattr(self.tcfg, "paper_balance", 0.0) or 0.0),
            "sizing.risk_pct": float(getattr(self.tcfg, "risk_pct", 0.0) or 0.0),
            # ★ 反包K 专属风险%（0 = 未设置 → 回落共用键）。
            #   `getattr` 而不是直接取：`TradingCfg` 是用户可替换的配置对象，
            #   缺这个字段的旧配置必须退化成"沿用共用键"，不能抛。
            "sizing.risk_pct_engulf": float(
                getattr(self.tcfg, "risk_pct_engulf", 0.0) or 0.0),
            # ★★ 2026-11-28 撤回上一版错误改动（曾经写 self._eff_leverage()）。
            #   当时的理由「让 plan_position 的 max_stop_distance_pct 自然判
            #   止损放不下」**不成立**：该键在挂单链上是**止损距离的计算基数**
            #   （`pending_plan.py:465-478`），不是闸门。103x 代入后
            #   d_max 1.618% → 0.188%，挂单止损 926 点被压成 68 点、
            #   手数放大 6.7 倍；同一个数还经 `lev_cap` → `resolve_leverage(cap=)`
            #   被当成「配置上限」，系统会主动去设 87.7x。
            #   安全不变量靠「开仓前把杠杆降到目标倍数」满足（见
            #   `_place_pending_order` 的收敛链），不靠把真实杠杆混进
            #   止损与手数的计算。
            "sizing.leverage": float(
                getattr(self.tcfg, "max_leverage", 0.0) or 0.0),
            # ★★ 2026-12-03（SIZE-CAP）：这把键**故意不放在这个共享字典里**。
            #
            #   历史：这里原来是 `"sizing.margin_cap_pct": 100.0`，注释写着
            #   「配置页也不暴露它，默认 100% = 不额外截断」—— 而配置页一直
            #   显示 40U（`SizingConfig` 的 dataclass 默认值）。同一字段两个值：
            #   页面说这张单最多占 40U，引擎实际按 100U 放行。于是
            #   `plan_position` 的保证金闸从不本地拒单，注定失败的单被发给
            #   交易所换回 `-2019 Margin is insufficient`，而真实原因
            #   （「要 63.79U、可用 45.51U」）在日志里一个字都没有。
            #
            #   ★ 为什么不能就地把 100.0 改成 40.0：这个字典有**两个去向**——
            #     `_pending_size()`（风险定仓，要 40%）
            #     和趋势路径的 GuardConfig（要 100%，因为 1x 满仓时
            #     保证金恒等于本金的 100%，任何小于 100% 的上限会把每一笔
            #     都拦掉；实测 30+ 个用例变红）。
            #   一把键服务两条要求相反的路，改哪边都是踩另一边。
            #
            #   所以：字典返回 3 键（原样），**各路径自己给出上限**：
            #     `_pending_size()`          → params.get(..., DEFAULT_MARGIN_CAP_PCT)
            #     趋势路径 `_plan(...)`       → params.get(..., 100.0)（有意）
            #   这样 `plan_position` 的 40U 与页面显示终于同源，趋势路径不受影响。
        }
        if snap["sizing.capital"] <= 0 or snap["sizing.leverage"] <= 0:
            return None
        return snap

    def _pending_params(self):
        """生成挂单计划用的 `PendingParams`。

        ★★ 生产生成计划**必须**走这一个函数。

        它把 `max_stop_pct` 从 `sizing.derive()` 填进去，于是止损就是
        公式算出的最远距离。不走它——比如直接 `PendingParams()`——
        `max_stop_pct` 默认 0，止损会**静默落回振幅规则**，
        于是仓位被放大 10 倍以上、保证金装不下。

        这正是本项目反复吃亏的「同一件事两个来源」，所以这里把它变成
        **一个函数**，而不是让调用方自己拼参数。
        """
        # ★★ T149（2026-12-07）：走 `from_env`，让 R 乘数（k_stop/k_target）
        #   可以被环境变量覆盖，而**默认值一个字都没变**（3.0 / 6.0 = R:R 2:1）。
        #   为什么不让它继续用类默认值：那样改 R 口径必须发版，
        #   而「谁改的、为什么」只能靠 git blame 考古 —— 参数该是配置不是常量。
        #   为什么不直接改成 6：k_stop 提到 6 会把 R:R 压成 1:1（k_target 不变），
        #   那是另一套策略，得由人拍。见 PendingParams.from_env 的说明。
        from .pending_plan import PendingParams
        params = self._sizing_params()
        if params is None:
            return PendingParams.from_env()
        return PendingParams.from_env(
            max_stop_pct=self._max_stop_distance_pct(params))

    def _max_stop_distance_pct(self, params: dict) -> float:
        """止损距离上限 = 爆仓距离 / 安全倍数。

        纯公式，由 4 个仓位参数推出来，不依赖任何策略：
            爆仓距离 = (1/杠杆 - 维持保证金率) x 100
            上限     = 爆仓距离 / 安全倍数

        它和配置页显示的那个数必须是同一个来源（sizing.derive()），
        否则页面写一个数、闸门用另一个数，用户会以为闸门坏了。

        ★ 2026-12-14：本函数在**空配置**上返回 0.2% 一带（(1/L - 0.5%) / 2.5）。
          这里曾经写着「它比最小止损 0.8% 还窄，是口径矛盾」—— 那个矛盾的
          另一侧已被删除（用户裁决「最小止损从全系统删除」），现在只剩单侧
          上界：止损不许宽于本值，没有下界。
          当前它只喂 `PendingParams.max_stop_pct`，而那个字段**只被
          legacy 定价分支消费**（structural 分支由结构位定 R）。
        """
        try:
            from .sizing import SizingConfig, derive
            c = SizingConfig(
                capital=float(params.get("sizing.capital", 0.0) or 0.0),
                risk_pct=float(params.get("sizing.risk_pct", 0.0) or 1.0),
                leverage=float(params.get("sizing.leverage", 0.0) or 0.0))
            return float(derive(c).max_stop_distance_pct)
        except Exception:
            logger.warning("[ENGINE] 算止损距离上限失败，本项跳过校验", exc_info=True)
            return 0.0

    def _stop_distance_pct(self, ref_price: float = 0.0) -> float:
        """**任何一个仓位的止损距离（价格 %）** 的唯一来源。

        ★ 为什么要有这个函数（2026-11-24 生产缺陷）：

          同一个概念在这个项目里有三个数：
            `trend_stop_pct = 25.0`        ← 1 倍杠杆时代的价格跌幅，给趋势仓用
            `sizing.derive().max_stop...`  ← 1.618%，爆仓距离 / 安全倍数，给挂单用
            保证金亏损 25%                  ← 用户在 22 倍杠杆下的直觉（≈1.14% 价格）

          25% 价格跌幅在 22 倍杠杆下**永远晚于爆仓**（爆仓只差 4.15%），
          所以那是一个不可能触发、却在看板上显示成"保护已设好"的止损。
          三个数里只有 `爆仓距离 / 安全倍数` 这一个在数学上保证
          「止损一定先于爆仓」，所以其他需要兜底止损的地方一律用它。

        返回的是**价格百分比**（止损价 = 入场价 x (1 - 返回/100)），
        不是保证金百分比 —— 这个名字必须让人一眼看出量纲。

        `ref_price` 目前不参与计算，留着是为了将来按交易所返回的
        `liquidationPrice` 精确核对（现货/逐仓/全仓的爆仓价不同口径）。
        """
        params = self._sizing_params()
        if params is None:
            return 0.0
        return self._max_stop_distance_pct(params)

    def _trend_plan(self, price: float, equity: float, sig: dict):
        """趋势单的仓位：**只有一道闸门（仓位参数），由 gates.position_gate 统一算。**

        为什么改成调外部函数：老实现把"算 qty"和"查条件"写在同一段里，
        两处逻辑迟早漂移；一旦漂移，闸门拦的是它以为的数，下单用的是另一个数。
        现在算与查是同一个函数，返回值直接拿去下单，调用方不许重算。

        已被明确弃用的五道门（强平距离/成本门/波动门/可达性/止损结构）：
        它们原本属于剥头皮路径，donchian 从来没走过；按决定全部不要，
        等策略重新设计后再议。所以这里没有 stop/target/强平距离校验。
        """
        from .risk import Plan
        from .gates import position_gate
        lev = self._plan_leverage()
        cap = float(self.tcfg.max_leverage)
        # 关键：不能拿 100% 权益去买。买入还要付手续费，
        # 账户 100U 时按 100U 下单会被交易所按"余额不足"直接拒掉——
        # 也就是说这里少留一点，第一笔真实交易就会失败。
        # 留 0.3% 缓冲（taker 0.1%~0.075%，再加滑点与取整余量）。
        params = self._sizing_params()
        if params is None:
            return Plan(ok=False, reason="仓位参数不可用（读不到 Web 配置），拒绝开仓")
        g = position_gate(
            equity=equity, price=price, leverage=lev,
            qty_step=self._qty_step(), min_qty=self._qty_step(),
            min_notional=self._min_notional(), max_leverage=cap,
            capital=params.get("sizing.capital", 0.0),
            risk_pct=params.get("sizing.risk_pct", 0.0),
            # ★★ 这里有意的 100.0，**不要**改成 DEFAULT_MARGIN_CAP_PCT。
            #
            #   它和上面 `_pending_size()` 那个 40% 是**两条路径**：
            #   趋势路径的 trend_leverage=1.0 → 保证金 == 名义 == 权益，
            #   恒等于本金的 100%，任何小于 100% 的上限会把每一笔都拦掉
            #   （实测 14 个既有用例全红）。
            #
            #   ★ 同一把键（`sizing.margin_cap_pct`）驱动两条要求相反的路，
            #     本身是个陷阱：好在这条路径靠**自己的字面量**兜底，
            #     而 `SettingsStore.sizing()` 只返回三个键、不含这一把，
            #     所以目前两边各自稳定。谁要是把
            #     `sizing.margin_cap_pct` 加进 settings，这里就会静默变成 40
            #     —— 到那时必须先把两条路径的上限拆成两个键。
            margin_cap_pct=params.get("sizing.margin_cap_pct", 100.0),
            fee_buffer=self._fee_buffer(),
            # 下面三个是「上游算好交给闸门复核」的入参。
            # 现在策略还没定、止损距离给不出来，所以全传 0 -> 闸门按
            # "有有效入参才校验"跳过，不会拿编出来的数去拦单。
            # 等策略接上，把信号算出的止损距离和计划量填进来即可，
            # 闸门这边一行都不用改。
            stop_distance_pct=0.0,
            max_stop_distance_pct=self._max_stop_distance_pct(params),
        )
        if not g.ok:
            return Plan(ok=False, reason=g["detail"], gates=[dict(g)])
        qty = g["qty"]
        real_notional = g["notional"]
        # 唐奇安【刻意不设硬停损】：它的出场就是跌破 M 根新低。
        # 这里给 0 不是漏写——实测加 2ATR 停损使每笔 +2.42%->+1.39%、
        # 100U 账户终值 689U->559U。给 0 之后引擎里所有 "price <= p['stop']"
        # 的判据恒为假，硬熔断这条路径对唐奇安自动失效，与回测一致。
        if self._is_donchian():
            stop = 0.0
            stop_pct = 0.0
        else:
            stop = price * (1 - self.tcfg.trend_stop_pct / 100.0)
            stop_pct = self.tcfg.trend_stop_pct
        return Plan(ok=True, reason="ok", side="long", qty=qty, entry=price,
                    stop=stop, target=0.0,
                    stop_pct=stop_pct, tp_pct=0.0,
                    notional=real_notional, leverage=real_notional / equity if equity else 0.0,
                    risk_usdt=qty * (price - stop) if stop else 0.0,
                    liq_distance_pct=(1.0 / (real_notional / equity) - 0.004) * 100
                    if equity and real_notional else 0.0,
                    gates=[dict(g)], max_hold_bars=10 ** 9)

    async def _open(self, sig, plan, price, equity, now_ms, feats, bars_by_iv) -> None:
        # 权益数据过期时一律不开仓：不知道有多少钱就下注，
        # 轻则被交易所拒单，重则按错误规模建仓。
        # 放在这里而不是各调用点，是因为进场有三条路径，
        # 将来加第四条时在这里自动被覆盖。
        if getattr(self, "_equity_stale", False):
            self._log_decision(bars_by_iv, price, equity, now_ms, sig["name"], "skip",
                               "权益数据过期（查询失败），暂停开仓",
                               gates=[], risk_info=None)
            return
        side_txt = plan.side
        order_side = "buy" if side_txt == "long" else "sell"
        # ★ 现货零头接管已删（2026-11-17 只做合约）。
        #
        # 原来这段在开仓前读一次账上基础币，把小于一个 step 的零头一起卖掉；
        # 它存在的原因是现货手续费扣在基础币上，平仓取整必然留残留。
        # 永续按名义合约交易，不存在这个残留，而且它会多查一次权益
        # （实盘里是一次 HTTP）、在行情最激烈的时候。
        pre_dust = 0.0
        # ★ 2026-11-25：id 必须**在下单前**定好并下发给交易所。
        #   原来这里先下单、后算 `client_id`，于是交易所那张单上是它自己
        #   生成的随机 id，本地这条 `client_id` 永远对不上任何成交 ——
        #   成交归因（靠 `AI-` 前缀认领）对此完全失明。
        self._seq += 1
        client_id = "AI-%d-%d" % (now_ms, self._seq)
        # ★★ 2026-12-09 用户裁决：硬停的**唯一**作用点是这里 —— 最终下单之前。
        #
        #   原话：「硬停拦住最终开仓下单就行，别的都要照常运行啊，否则怎么测
        #   生产？？执行链路写失败原因是硬停就行！」
        #
        #   之前 `can_open()` 在策略链路的**入口**就 return（见 `_step` 里那两处
        #   原来的提前返回），后果是：硬停期间生产上看不出策略到底有没有出信号、
        #   算出来多大仓 —— 等于策略被静默关停，只剩一条"闸拦截"日志。
        #
        #   现在闸挪到下单前这一步：特征、风控、仓位、决策全部照常算完、照常落库，
        #   只有这一张单不发给交易所，并在**执行链路上写明原因是硬停**。
        #   （挂单路径对应的拦截在 `_gate_pending_unattended`，位置同样是 placer 之前。）
        if self.guard is not None:
            _h_ok, _h_why = self.guard.can_open()
            if not _h_ok:
                _hr = "硬停（只拦下单，链路已跑完）：%s" % (_h_why or "")
                self._log_decision(
                    bars_by_iv, price, equity, now_ms, sig["name"], "skip", _hr,
                    gates=[{"gate": "无人值守闸", "ok": False, "detail": _h_why}],
                    features=feats, risk_info=None)
                try:
                    self.db.log_risk(
                        "open_blocked_by_halt",
                        "%s %s qty=%.6f: %s" % (sig["name"], plan.side,
                                                 float(plan.qty or 0.0), _hr[:160]))
                except Exception:
                    pass
                # 节流：硬停可能持续数小时，每根 K 都推会把频道静音
                self._push("【硬停·未下单】" + str(sig["name"]), _hr,
                           key="open_blocked_by_halt", min_gap_s=3600)
                return
        fill = await self.ex.market_order(
            order_side, plan.qty,
            reason="%s 开仓 %s" % (sig["name"], side_txt),
            client_id=client_id)
        self.db.log_order({"ts": now_ms, "client_id": client_id, "symbol": self.tcfg.symbol,
                           "side": order_side, "type": "MARKET", "qty": plan.qty,
                           "price": fill.price if fill.ok else None,
                           "reduce_only": 0, "status": fill.status,
                           "exchange_id": fill.order_id, "reason": sig["reason"][:200]})
        if not fill.ok:
            # 失败必须退避，否则下一根 3s K 线会立刻再下一次单：
            # 一天 28,800 次下单，币安会按限频直接封 IP——
            # 那不是亏钱的问题，是彻底不能再交易，而且解除要等封禁期。
            # 注意：这不是理论风险。余额不足、最小名义不满足这类错误
            # 都是【持久性】的，策略信号成立期间每 3 秒都会重试。
            self._order_fail_count = int(getattr(self, "_order_fail_count", 0)) + 1
            delay_s = min(60 * (2 ** (self._order_fail_count - 1)), 1800)
            self._order_retry_ts = now_ms + delay_s * 1000
            self._log_decision(bars_by_iv, price, equity, now_ms, sig["name"], "skip",
                               "下单失败：%s（第 %d 次，%d 秒内不再重试）"
                               % (fill.reason or fill.status,
                                  self._order_fail_count, delay_s),
                               gates=plan.gates, features=feats)
            self.db.log_risk("order_failed",
                             "%s｜第 %d 次，退避 %d 秒"
                             % (fill.reason or fill.status,
                                self._order_fail_count, delay_s))
            logger.error("下单失败（第 %d 次）：%s，%d 秒内不再尝试",
                         self._order_fail_count, fill.reason or fill.status, delay_s)
            return
        # 下单成功：清零失败计数，让下一次失败从最短退避开始
        self._order_fail_count = 0
        self._order_retry_ts = 0

        # 记账必须用【实际成交量】而不是计划量：执行层可能因可用余额截断，
        # 交易所也可能部分成交。用计划量记账会让引擎以为仓位更大，
        # 平仓时会试图卖出超过实际持有的币（现货会直接被拒，永续会变成反向开仓）。
        got_qty = fill.qty if (fill.qty and fill.qty > 0) else plan.qty
        if abs(got_qty - plan.qty) > 1e-9:
            logger.warning("实际成交 %.8f 与计划 %.8f 不一致，按实际记账",
                           got_qty, plan.qty)
        self.db.log_fill({"ts": now_ms, "symbol": self.tcfg.symbol, "side": order_side,
                          "price": fill.price, "qty": got_qty, "fee": fill.fee,
                          "fee_asset": "USDT", "paper": 1 if self.ex.name == "paper" else 0})
        self.pos = {"side": side_txt, "qty": got_qty, "entry": fill.price,
                    "stop": plan.stop, "target": plan.target, "entry_ts": now_ms,
                    "bars": 0, "best": fill.price, "worst": fill.price,
                    "trade_id": None, "dust": pre_dust,
                    "max_hold_bars": plan.max_hold_bars or self.tcfg.max_hold_bars,
                    "open_reason": sig["reason"], "fee": fill.fee, "signal": sig["name"],
                    "origin": ORIGIN_SYSTEM,
                    # 趋势仓没有 pending 形态归属；显式写空串，不靠缺省值猜
                    "kind": str(sig.get("kind") or "")}
        self.db.log_trade({"symbol": self.tcfg.symbol, "side": side_txt, "qty": got_qty,
                           "entry_ts": now_ms, "entry_price": fill.price,
                           "stop_price": plan.stop, "target_price": plan.target,
                           "max_hold_bars": plan.max_hold_bars or self.tcfg.max_hold_bars,
                           "open_reason": sig["reason"][:300], "fee": fill.fee,
                           "paper": 1 if self.ex.name == "paper" else 0,
                           "strategy": self.tcfg.strategy, "origin": "system",
                           # ★★ T161：趋势仓的身份是**入场单的交易所 order_id**。
                           #   拿不到 order_id（模拟盘/老执行器）就退化成
                           #   symbol|side|entry_ts —— 仍然是"这笔入场"的身份，
                           #   不会把同一笔记成两行；而退化的代价只是同毫秒同向
                           #   的两个理论仓位会被判成重复，实际不可能发生。
                           "fill_key": _trend_fill_key(
                               fill, self.tcfg.symbol, side_txt, now_ms)})
        # 启动对账到这里才算兑现。不在这里清掉的话，标志会一直挂着：
        # 这笔仓一旦靠熔断止损平掉而价格仍在均线上方，就会立刻无条件补回，
        # 绕过"必须等下一根 4h 才能重入"的规则。
        if getattr(self.trend, "need_reconcile", False):
            self.trend.mark_reconciled()
        self.risk.trades_today += 1
        self._log_decision(bars_by_iv, price, equity, now_ms, sig["name"], "open_" + side_txt,
                           "开仓 " + plan.reason, gates=plan.gates, features=feats,
                           risk_info={"qty": got_qty, "notional": plan.notional,
                                      "leverage": plan.leverage, "stop": plan.stop,
                                      "target": plan.target, "stop_pct": plan.stop_pct,
                                      "tp_pct": plan.tp_pct, "risk_usdt": plan.risk_usdt,
                                      "liq_distance_pct": plan.liq_distance_pct,
                                      "cost_pct": plan.cost_pct,
                                      "max_hold_bars": plan.max_hold_bars},
                           signal_reason=sig["reason"])
        logger.info("开仓 %s %.3f @ %.1f 止损 %.1f 目标 %.1f 风险 %.2fU",
                    side_txt, plan.qty, fill.price, plan.stop, plan.target,
                    plan.risk_usdt)
        # 钱动了就要叫人（不节流：每次开仓都必须看到）
        self._push(
            "【开仓】%s %s %.6f @ %.2f"
            % (self.tcfg.symbol, side_txt, got_qty, fill.price),
            "止损 %.2f｜目标 %.2f｜风险 %.2fU\n理由：%s"
            % (plan.stop, plan.target, plan.risk_usdt, plan.reason))

    # ---------------- 管仓 ----------------
    # ==================== BUS-C：守卫观察期（只记录，不执行）====================
    def _guard_config_for_observe(self):
        """守卫参数（观察期与人工仓出场共用）。

        ★ 两个 0 是用户 2026-11-24 的明确裁决：
          「不要分批止盈」→ `max_partials = 0`
          「不要加仓」    → `max_adds = 0`

          所以 P3/P4 分支永远不会命中 —— 这不是配置失误，是裁决结果。
          `target_1_R` 因此失去意义（它只是 P3 的输入）。

        ★★ `risk_per_trade` 必须有值，否则**整条出场链会中断**。

          这不是理论风险：`GuardConfig.__post_init__` 在
          `risk_per_trade <= 0` 时抛 ValueError。而如果让它传播出去，
          `_step_adopted_exit` 就会在止损判断**之前**崩掉 ——
          于是"因为算不出 R，所以不检查止损"，
          人工仓变成完全无人保护的裸仓。这是最坏的一种安全。

          所以这里宁可给一个占位值也不抛：R 只影响
          `profit_R` 的**显示**和 P3（已按裁决关闭），
          P0 用的是缓冲倍数、P1 用的是止损价，两者都不需要 R。
          真实值拿不到时记 `_guard_r_known=False`，日志里能看出这是占位。
        """
        from .position_guard import GuardConfig

        risk_u = 0.0
        try:
            params = self._sizing_params()
            if params:
                from .sizing import SizingConfig, derive
                risk_u = float(derive(SizingConfig(
                    capital=float(params.get("sizing.capital", 0.0) or 0.0),
                    risk_pct=float(params.get("sizing.risk_pct", 0.0) or 1.0),
                    leverage=float(params.get("sizing.leverage", 0.0) or 0.0),
                )).risk_per_trade)
        except Exception:
            logger.warning("[守卫] 算 R 失败（只影响 R 的显示，不影响止损）",
                           exc_info=True)

        if risk_u <= 0:
            # 占位 1.0，不是"猜一个真实风险"：它只让 profit_R 显示为
            # 名义金额，而 P0/P1 完全不读它。
            self._guard_r_known = False
            risk_u = 1.0
            # ★ F6：这个标记必须**真的被看见**。以前只赋值、从不输出，
            #   文档却说"日志里能看出这是占位" —— 一行装成可观测的假字段。
            #   每进程只吼一次，避免每 3 秒刷一行。
            if not getattr(self, "_guard_r_warned", False):
                self._guard_r_warned = True
                logger.warning(
                    "[守卫] 算不出 risk_per_trade，用占位 1.0 —— "
                    "profit_R 会显示成名义金额，P0/P1 不读它，止损照常")
        else:
            self._guard_r_known = True

        return GuardConfig(risk_per_trade=risk_u,
                           # ★ 2026-11-30（INV-2 口径单一载体）：这三个值
                           #   过去是写死在这里的字面量（0/0/2.5），
                           #   而 `GuardConfig` 与 `sizing` 里各有一份默认值 ——
                           #   改默认值会被这里的字面量静默覆盖。
                           #   现在全部来自 `policy.py` 的唯一载体。
                           max_adds=POLICY_MAX_ADDS,
                           max_partials=POLICY_MAX_PARTIALS,
                           safety_multiple=POLICY_SAFETY_MULTIPLE,
                           allow_new_risk=True)

    def _resolve_liq(self, side: str, entry: float):
        """给某一笔仓选一个爆仓价，并**说明它从哪来**：`(liq_price, 来源)`。

        ★ F7（2026-11-24 全链路审查）：观察期与人工仓过去各用一套来源 ——
          观察期用配置推算（`_liq_distance_pct`），人工仓用交易所真实值。
          同一个账户的净仓只有一个真实爆仓价，两个数字算出来的
          「离爆仓还有几个止损宽度」不可比，观察期的分歧统计也就白做了。

          现在两边走同一个函数：**能用真实值就用真实值**，
          用不了才退回推算，并且把来源返回给调用方去记录。

        ★ 真实值必须落在入场价的**亏损侧**：
          多单爆仓价在下方、空单在上方。交易所偶尔返回 0 或异常值，
          方向不对一律视为不可用 —— 用错一侧会让 P0 得出
          「已经很危险」或「绝对安全」的相反结论。
        """
        if entry <= 0:
            return 0.0, "不可用"
        sign = 1 if norm_side(side) == "long" else -1
        cached = getattr(self, "_liq_cache", None)
        try:
            real = float(cached[1]) if cached else 0.0
        except (TypeError, IndexError, ValueError):
            real = 0.0
        if real > 0 and (sign * (entry - real)) > 0:
            return real, "交易所真实"
        pct = self._liq_distance_pct()
        if pct <= 0:
            return 0.0, "不可用"
        return entry * (1.0 - sign * pct / 100.0), "配置推算"

    def _guard_position_for_observe(self, price):
        """把系统仓翻译成守卫眼里的持仓。**纯读，不碰 `self.pos`。**

        ★ 为什么只翻译**系统仓**（`self.pos`）而不是人工仓：
          BUS-C 的范围是「系统仓出场」。人工仓按用户裁决只走 P0+P1
          （没有入场结构，不许套 P2），那是 BUS-D 的事。

        ★ 爆仓价来源：走 `_resolve_liq()`，与人工仓**同一个函数**。
          以前这里固定用配置推算，注释还写着"补真实爆仓价是 BUS-D 的范围"
          —— BUS-D 已经补完了，注释留在原地就是错的信息（F11）。

        ★★ F4：`stop <= 0` 直接返回 None，**不许把它翻译成"止损在 0 元"**。

          唐奇安策略合法地不设硬止损（见 `_fallback_stop`），所以它的
          `stop` 就是 0。而守卫看到 stop=0 会算成
          `d_stop = 入场价 - 0 = 入场价`，于是结构性缓冲
          = 爆仓距离 / 入场价 ≈ 0.04 倍 → 判「减仓 98%」。

          那不是守卫激进，是我们在用错的语言问它：它以为这家公司
          在 0 元设了止损。观察期若照此记录，报表上会天天出现
          「守卫要砍 98%」的假分歧，把真正的分歧淹掉。

          返回 None 之后由 `_guard_observe` 写明"该仓无止损，守卫不适用"。
        """
        from .position_guard import GuardPosition, ST_OPEN

        p = self.pos
        if not p:
            return None
        side = norm_side(p.get("side"))
        entry = float(p.get("entry") or 0.0)
        qty = abs(float(p.get("qty") or 0.0))
        stop = float(p.get("stop") or 0.0)
        if entry <= 0 or qty <= 0:
            return None
        if stop <= 0:
            return None

        liq, src = self._resolve_liq(side, entry)
        if liq <= 0:
            return None
        self._liq_src = src

        tgt = float(p.get("target") or 0.0)
        init_risk = abs(entry - stop) * qty
        return GuardPosition(
            symbol=str(self.tcfg.symbol),
            direction=side,
            avg_entry=entry,
            qty=qty,
            stop_price=stop,
            liq_price=liq,
            target_price=(tgt if tgt > 0 else None),
            initial_risk=init_risk,
            adds_done=0,
            partials_done=0,
            stop_delay_used=False,
            state=ST_OPEN,
        )

    def _guard_observe(self, bars_by_iv, price, now_ms) -> None:
        """观察期对照：每根 15m 收盘让守卫算一次，**只记录不执行**。

        ★★ 这个函数最重要的性质是**它什么都不做**。
          一个"观察者"如果顺手改一下 `self.pos`、或者调一次 `_close`，
          就立刻变成第二个下单引擎 —— 两只手同时管一笔仓，
          而其中一只的手还没被验证过。所以：

            · 不写 `self.pos`、不调用任何下单/平仓函数
            · 只调 `decide()`（纯函数：无 IO、无副作用）
            · 只写一行 `decisions(action="guard_compare")`

        ★ 为什么按 15m 节流而不是每根 3s：
          守卫生来就是给 15m 收盘设计的（`kline_intent.read_kline`
          的阈值 BIG_WICK/放量线都按这个尺度标定）。每 3s 跑一次等于
          用同一根 K 线重复问同一个问题，只会灌满决策表。
          15m 一根，一小时 4 条，一天 96 条 —— 可读。
        """
        from . import kline_intent as ki
        from .position_guard import HOLD, decide

        b15 = bars_by_iv.get(900000)
        if not b15:
            return
        ts15 = int(getattr(b15[-1], "open_time", 0) or 0) or \
            self._bar_ts(b15[-1])
        if ts15 <= 0 or ts15 <= int(getattr(self, "_guard_obs_ts", 0) or 0):
            return
        self._guard_obs_ts = ts15

        last = getattr(self, "_guard_obs_last", None)

        # ---- 方向二：上次观察到有仓、这次没了 → 引擎（或交易所）先平了仓。
        #
        # ★ 这条覆盖「守卫说 HOLD，引擎却平了仓」的分歧，也就是"策略比守卫更急"。
        #   不覆盖它，观察报告只会告诉我们"守卫想平而引擎没平"，
        #   另一半真相（引擎频繁进出、守卫认为该拿住）就永远看不见。
        if not self.pos:
            if last:
                _act = str(last.get("guard_action") or "")
                _agree = (_act != HOLD)
                self._log_decision(
                    bars_by_iv, price, 0.0, now_ms, "guard_compare",
                    "guard_compare",
                    "守卫观察：仓位已不在（上次观察 guard=%s）。%s"
                    % (_act, "双方都要出场，一致" if _agree else
                       "分歧：guard 认为该继续持有（HOLD），引擎/交易所先平了仓"),
                    gates=[], features=None, risk_info=None, force=True,
                    observe=True)
                self._guard_obs_last = None
            return

        gp = self._guard_position_for_observe(price)
        if gp is None:
            # ★ F4：绝大多数情况是「该仓没有硬止损」（唐奇安合法如此），
            #   少数是拿不到爆仓价。两种都**必须写一句话**再返回 ——
            #   静默 return 会让观察期看起来"一切正常"，
            #   而实际上这一根根本没有对照记录。
            _p = self.pos or {}
            _why = ("该仓没有硬止损（stop=%.2f），守卫的 P0/P1 不适用 —— "
                    "把它当成「止损在 0 元」会算出要减仓 98%%"
                    % float(_p.get("stop") or 0.0)) \
                if float(_p.get("stop") or 0.0) <= 0 else \
                "拿不到爆仓价，本根无法对照"
            self._log_decision(
                bars_by_iv, price, 0.0, now_ms, "guard_compare",
                "guard_compare", "守卫观察：跳过 —— " + _why,
                gates=[], features={"skipped": _why}, risk_info=None,
                force=True, observe=True)
            return

        # 15m 收盘序列 → read_kline 要求的 (ts,o,h,l,c,v) 元组
        #   ★ 时间/价量都用 `_bar_ts` / `_bar_ohlcv`：
        #     真实 `feed.Bar` 是 open/high/low/close，没有 `.ts`。
        seq = [((self._bar_ts(b),) + self._bar_ohlcv(b)) for b in b15[-60:]]
        kline = ki.read_kline(seq) if seq else None

        cfg = self._guard_config_for_observe()
        d = decide(gp, float(price), cfg, kline=kline)
        self._guard_obs_last = {"guard_action": d.action, "ts": ts15,
                                "price": float(price)}

        # 引擎此刻的处境（只用于对照，不改任何东西）
        _eng_stop = float(self.pos.get("stop") or 0.0)
        _eng_tgt = float(self.pos.get("target") or 0.0)
        _sign = 1 if gp.direction == "long" else -1
        _profit_R = gp.profit_R(float(price))
        _stop_would_hit = gp.remaining_to_stop(float(price)) <= 0

        # 分歧定义：守卫要动手（非 HOLD）而引擎此刻仍在持有。
        # 引擎自己会在同一根 bar 里止损/止盈，所以"引擎也会出场"这种一致情形
        # 在下一次观察（仓位消失）时由上面那段补判。
        _diverged = (d.action != HOLD)
        self._log_decision(
            bars_by_iv, price, 0.0, now_ms, "guard_compare",
            "guard_compare",
            "守卫观察：guard=%s（%s）｜引擎持仓 %s %.6f @ %.1f 止损 %.1f 目标 %.1f"
            "｜profit %.2fR 爆仓缓冲 %.2f 倍%s"
            % (d.action, d.reason, gp.direction, gp.qty, gp.avg_entry,
               _eng_stop, _eng_tgt, _profit_R,
               gp.liq_buffer(float(price)),
               "" if _diverged else "｜双方一致（都持有）"),
            gates=[{"gate": "守卫P判断", "ok": not _diverged,
                    "detail": "%s：%s" % (d.action, d.reason)}],
            features={"guard": d.as_dict(), "kline": (kline.as_dict() if kline else None),
                      "engine_stop": _eng_stop, "engine_target": _eng_tgt,
                      "stop_would_hit": _stop_would_hit,
                      # ★ F7：记下这个爆仓价是交易所真实值还是配置推算
                      "liq_src": getattr(self, "_liq_src", "未知")},
            risk_info=None, force=True, observe=True)

    async def _live_liq_price(self, force: bool = False) -> float:
        """交易所返回的**真实爆仓价**。取不到返回 0。

        ★ 为什么要缓存：`_step` 每 3 秒跑一次，而 `position()` 是一次真网络
          请求。每 3 秒问一次会把限频吃掉，而爆仓价是个慢变量（它随
          维持保证金和浮盈动，不随秒级价格动）。缓存 5 分钟，
          与周期对账同频。

        ★ 为什么必须在失败时**明确返回 0** 而不是退回推算值：
          调用方要靠 0 来区分"我拿到了真实值"和"我没拿到"。
          悄悄用推算值顶替，就等于让调用方以为自己在用真实爆仓价 ——
          这正是这个项目最反复的缺陷类型（看起来对，其实是另一个来源）。

        ★ 失败也要缓存（60 秒）：BUS-D 之后人工仓的出场判断跑在 3 秒循环里
          （F2 修的），一次取不到就每 3 秒重试一次，等于用限频去撞一个
          正在出故障的接口。成功缓存 5 分钟、失败缓存 1 分钟 ——
          恢复得快，又不打爆接口。

        ★★ `force=True` 是 2026-11-30 事故后加的：**动作之前必须看新鲜值**。

          事故现场：一笔 0.060 BTC 的手工单在 19 秒内被减仓 4 次
          （0.044 / 0.011 / 0.003 / 0.001）。4 次判定读的都是**同一份
          5 分钟缓存**里的爆仓价，于是 `structural_buffer` 恒为 0.64、
          `_reduce_fraction_for_buffer` 恒返 74.6%，每轮砍在**已经变小**的
          仓上，几何衰减到最小手数。

          正常的 5m 节流没错（爆仓价确实是慢变量），错的是「要执行不可逆
          动作时仍然相信一份可能是 5 分钟前的读数」。所以：**观察可以吃缓存，
          动手必须重新问一次。** 代价是每个仓最多多一次网络请求。
        """
        now = int(time.time() * 1000)
        cached = getattr(self, "_liq_cache", None)
        if not force and cached and now - cached[0] < cached[2]:
            return cached[1]
        fn = getattr(self.ex, "position", None)
        if fn is None:
            return 0.0
        try:
            d = await fn()
        except Exception as e:
            logger.warning("[守卫] 取真实爆仓价失败（本轮用推算值）：%s", e)
            self._liq_cache = (now, 0.0, 60000)
            return 0.0
        liq = float((d or {}).get("liq_price") or 0.0)
        self._liq_cache = (now, liq, 300000)
        return liq

    async def _guard_position_for_adopted(self, pos, price, force_liq=False):
        """把**人工仓**翻译成守卫眼里的持仓（BUS-D：用真实爆仓价）。

        与 `_guard_position_for_observe` 的差别只有一处、但很关键：
        这里优先用交易所返回的 `liquidationPrice`，取不到才退回推算值，
        并且**把用的是哪一种记进日志**（`self._liq_src`），
        因为"守卫以为离爆仓还有 2.5 倍"这件事，取决于这个数字从哪来。

        真实值为什么重要：推算公式 `(1/杠杆 - 维持保证金)` 假设逐仓、
        且忽略维持保证金率档位与浮盈。11-24 实测同一笔仓：
        推算 4.0455%、逐仓真实 4.15%、全仓真实 5.48%。
        差异方向不固定，所以不能用"保守起见"一句话带过。

        ★ F7：解析逻辑已收进 `_resolve_liq()`，与观察期**同一个函数**。
          这里只负责"先问一次交易所"（结果进缓存），然后交给它选。
          以前两处各写一套，同一账户的净仓能算出两个不同的缓冲倍数。
        """
        from .position_guard import GuardPosition, ST_OPEN

        if not pos:
            return None
        side = norm_side(pos.get("side"))
        entry = float(pos.get("entry") or 0.0)
        qty = abs(float(pos.get("qty") or 0.0))
        stop = float(pos.get("stop") or 0.0)
        if entry <= 0 or qty <= 0:
            return None

        # 先刷新缓存（内部 5 分钟节流 / 失败 1 分钟节流），再统一解析
        # ★ `force_liq=True` 用于「马上就要执行不可逆动作」的场合：
        #   5 分钟前的爆仓价可以拿来展示，不能拿来砍仓（11-30 事故）。
        await self._live_liq_price(force=bool(force_liq))
        liq, src = self._resolve_liq(side, entry)
        if liq <= 0:
            return None
        self._liq_src = src

        init_risk = abs(entry - stop) * qty
        if stop <= 0:
            # ★★ 2026-11-30 裁决 C 的配套：没有系统侧止损价时，1R 不能拿名义金额顶。
            #
            #   `abs(entry - 0) * qty` = **名义金额**（59587×0.06），于是
            #   profit_R 恒 ≈0.001 —— 派发(1R)、分批止盈(2R) 全部静默失效。
            #   用户要的是「止盈你接管」，那 R 就必须有真实定义。
            #
            #   ★ 优先级：**用户自己的真实止损** > 爆仓预算。
            #     用户的止损才是他真正承担的风险，也是 1R 的正确口径
            #     （11-27 的教训：本地 62848.81 / 交易所真实 62200，1R 差 2.8 倍，
            #       MFE 从 1.08R 被算成 0.38R，所有"该不该出"的判断全部失真）。
            #     所以 `_bridge_real_stop` 把用户止损记进 `user_stop` 之后，
            #     这里优先拿它当 R 基准 —— **但不写进 stop_price**，
            #     这样 P0/P1/棘轮 依然不参与（那段是"系统管止损"的语义）。
            #
            #   没有用户止损时退回「爆仓预算」：按安全倍数给这个仓位配止损的话，
            #   那个止损宽度就是 1R = d_liq / safety_multiple。
            #   ★ 只用于**记账和止盈判定**：不挂单、不改用户止损、不触发 P1。
            _user_stop = float(pos.get("user_stop") or 0.0)
            if _user_stop > 0 and (_user_stop - entry) * (
                    1 if side == "long" else -1) < 0:
                # 必须落在亏损侧才算这个仓的止损（防止桥到别的仓的价位）
                init_risk = abs(entry - _user_stop) * qty
                _r_ref = abs(entry - _user_stop)
            else:
                _mult = float(getattr(self._guard_config_for_observe(),
                                      "safety_multiple", 2.5) or 2.5)
                init_risk = (abs(entry - liq) / max(_mult, 1.0)) * qty
                _r_ref = abs(entry - liq) / max(_mult, 1.0)
            # ★★ 2026-12-02：把这个数**写回槽里**。
            #   I3 要检查的是「引擎真正会用的那个 1R」，不检查就没意义；
            #   而在此之前槽里从来没有 `initial_risk`，I3 只能退到
            #   `r_dist × qty` —— 那是桥接时刻按**当时** entry 算的缓存值，
            #   entry 一变就漂，于是每 5 分钟一条「1R 与你的止损不符」。
            #   同一概念（1R）曾经有两处各算一遍，这里让它收敛成一处。
            try:
                pos["initial_risk"] = init_risk
                pos["r_dist"] = _r_ref
            except (TypeError, AttributeError):        # 只读槽/测试替身
                pass
        else:
            # 策略仓：1R 就是「入场到系统止损」那段距离。
            try:
                pos["initial_risk"] = init_risk
                pos["r_dist"] = abs(entry - stop)
            except (TypeError, AttributeError):        # 只读槽/测试替身
                pass
        return GuardPosition(
            symbol=str(self.tcfg.symbol), direction=side, avg_entry=entry,
            qty=qty, stop_price=stop, liq_price=liq,
            # 人工仓不设止盈：没有 R 依据，硬编目标位等于凭空造规则
            target_price=None, initial_risk=init_risk,
            adds_done=0, partials_done=0, stop_delay_used=False, state=ST_OPEN)

    def _persist_adopted_stop(self, pos) -> None:
        """止损变动**不落库**，这里只把这件事说清楚。

        为什么不落库：这个仓库根本没有"持仓行"可写 —— `self.pos` /
        `self.adopted_pos` 都是内存结构，重启时由 `_pos_from_row()` 从
        `trades` 表重建。`_manage()` 抬高止损时同样是仅内存的。
        给它单独造一张持仓表等于引入第二个真相源。

        后果（可接受，方向也是安全的）：重启后止损退回接管时算出的那个值。
        棘轮抬高的是"保护利润"，退回原值意味着仓位不会被过早保护掉，
        而不是把仓位暴露到爆仓 —— 爆仓侧由 P0 用真实爆仓价每次重算。

        故意不写成 `self.db.update_pos(...)`：那个方法不存在，
        写了就是一行永远走不到的死代码，而"看起来保存了"比"没保存"更危险。
        """
        _ = pos   # 仅为签名一致；真实语义见 docstring

    # ---------- A1：人工仓在交易所侧的保护性止损单 ----------
    #
    # ★ 这张单与进程内的守卫**是两套独立保护**，不是同一套逻辑的两个出口：
    #     · 进程内（P0/P1）：3 秒轮询，判的是"该不该走"，用守卫的全部依据；
    #     · 交易所侧（这里）：挂在交易所的条件单，进程死了也照触发。
    #   两者并存是**故意的**：一张 reduceOnly 单无论如何都不会开出反向仓，
    #   所以宁可两边都动、也不许"以为有人管其实没人管"。

    def _adopted_stop_cid(self, pos) -> str:
        """人工仓止损单的 clientOrderId：`AI-SL-<entry_ts>`。

        稳定（同一笔仓永远同一个 id）→ 重启后能认回同一张单，
        不会每重启一次就在交易所多挂一张。
        币安要求 clientOrderId < 36 字符，这个形状恒为 13~19 字符。
        """
        try:
            ts = int(float(pos.get("entry_ts") or 0))
        except (TypeError, ValueError):
            ts = 0
        return "%s%d" % (ADOPTED_STOP_CID_PREFIX, ts)

    def _adopted_stop_state(self) -> dict:
        st = getattr(self, "_adopted_stop", None)
        return st if isinstance(st, dict) else {}

    async def _sweep_leftover_adopted_stop(self, pos) -> None:
        """按 clientOrderId 反查系统**以前**挂的接管止损单，查到就撤掉。

        ★ 2026-11-30 裁决 C 的收尾。为什么必须单独做一次反查：
          `_persist_adopted_stop()` 明确「止损变动不落库」，`_adopted_stop`
          只在内存。进程重启后它是空的 → `_cancel_adopted_stop_order()` 拿到
          空 oid 直接返回（它只能撤"自己记得的那张"）。而裁决 C 之后系统
          也不再认领那张单。于是**部署前挂下的** `AI-SL-<entry_ts>` 单会
          一直在交易所上，并按系统算的旧止损价把用户的仓平掉 ——
          那是裁决 C 明令禁止的事（止损归用户）。

        ★ 为什么用 `query_order(client_id=)` 而不是扫 `open_orders()`：
          cid 是 `AI-SL-<entry_ts>`，与这笔仓一一对应（见 `_adopted_stop_cid`），
          点查一次就能定位；扫全簿要处理不同执行器的返回结构差异，代价更大。
          每进程只做一次，不影响 3 秒主循环的稳态开销。

        ★ 失败只记日志不抛：撤不掉的最坏后果是"多一张 reduceOnly 单"，
          比把主循环搞崩轻得多（与 `_cancel_adopted_stop_order` 同口径）。
        """
        q_fn = getattr(self.ex, "query_order", None)
        if q_fn is None:
            return
        cid = self._adopted_stop_cid(pos)
        try:
            o = await q_fn(client_id=cid)
        except Exception as e:                       # noqa: BLE001
            logger.warning("[接管] 反查遗留系统止损单失败（%s）：%s", cid, e)
            return
        if o is None:
            return
        if str(getattr(o, "status", "") or "").upper() not in (
                "NEW", "PARTIALLY_FILLED"):
            return
        oid = str(getattr(o, "order_id", "") or "")
        if not oid:
            return
        px = float(getattr(o, "stop_price", 0.0) or 0.0)
        self._adopted_stop = {
            "oid": oid, "px": px,
            "qty": float(getattr(o, "qty", 0.0) or 0.0)}
        logger.warning(
            "[接管] 裁决 C：撤掉遗留的系统止损单 %s（触发价 %.2f）"
            "—— 接管仓止损归用户管理，系统不再挂也不再维护", oid, px)
        try:
            self.db.log_risk(
                "adopted_no_stop",
                "裁决 C：撤掉遗留的系统止损单 %s（触发价 %.2f）" % (oid, px))
        except Exception:
            pass
        await self._cancel_adopted_stop_order("裁决 C：清理遗留的系统止损单")

    async def _cancel_adopted_stop_order(self, why: str = "") -> None:
        """撤掉我们挂的那张保护性止损单。失败只记事件，不抛。

        为什么允许失败：撤不掉的最坏后果是"多一张触发不了的挂单"
        （仓已经平了，reduceOnly 单触发也开不出反向仓），
        比"因为撤单失败把主循环崩掉"轻得多。
        """
        oid = str(self._adopted_stop_state().get("oid") or "")
        if not oid:
            self._adopted_stop = {}
            return
        fn = getattr(self.ex, "cancel_order", None)
        ok = False
        err = ""
        if fn is None:
            err = "执行器不支持撤单"
        else:
            try:
                ok = bool(await fn(order_id=oid))
            except Exception as e:
                err = str(e)[:180]
        if ok:
            logger.info("[接管] 已撤掉交易所侧止损单 %s（%s）", oid, why or "-")
            try:
                self.db.log_risk("adopted_stop_cancelled",
                                 "%s（%s）" % (oid, why[:100]))
            except Exception:
                pass
        else:
            logger.error("[接管] 撤止损单失败 %s（%s）：%s", oid, why, err)
            try:
                self.db.log_risk("adopted_stop_cancel_failed",
                                 "%s：%s" % (oid, err))
            except Exception:
                pass
        # 无论成败都清掉本地记录：下一轮 `_sync` 会按现状重新收敛
        # （成功 → 不再挂；失败 → 重挂一张新的，而不是永远卡在旧 id 上）。
        self._adopted_stop = {}

    # ---------- B2：策略仓在交易所侧的地板单 ----------
    #
    # ★ 与接管仓那张（`AI-SL-`）**并存但不同源**：
    #     · 接管仓：人工开的仓，我们没有策略出场逻辑，那张单就是唯一保护；
    #     · 策略仓：我们自己的仓，进程内有完整出场判断，这张单是**地板**。
    #
    # ★ 谁说了算（用户 2026-11-25 裁决后的落地口径）：
    #     **谁先发生谁说了算**。进程内先出场 → 撤掉地板；
    #     地板先成交（价格瞬间穿过、进程来不及） → 以它的成交价记账
    #     （还原逻辑见 `_resolve_closed_slot_price`）。
    #   两者都记账，不存在"两套止损互相不知道"的情况。

    def _system_stop_state(self) -> dict:
        st = getattr(self, "_system_stop", None)
        return st if isinstance(st, dict) else {}

    def _fallback_system_stop_cid(self) -> str:
        """状态里没有 cid 时，按当前仓的 entry_ts 反推地板单 client_id。

        ★ 为什么要兜底（2026-12-11 T244）：cid 是本轮才写进
          `_system_stop` 的。在此之前挂出的地板单、以及重启后从内存
          重建出来的状态，都没有这个字段 —— 不兜底就又回到「撤单不带
          client_id → 已成交被读成查不到」那条老路。
          地板单 id 是确定性的 AI-SLP-<entry_ts>（见模块级
          `_system_stop_cid`），所以只要还有仓位就能反推出来。
          没有仓位时返回空串：那时交易所上本就不该有这张单。
        """
        try:
            p = getattr(self, "pos", None)
            if not p:
                return ""
            ts = (p.get("entry_ts") if isinstance(p, dict)
                  else getattr(p, "entry_ts", 0))
            return _system_stop_cid(ts) if ts else ""
        except Exception:                                # noqa: BLE001
            return ""

    async def _cancel_system_stop_order(self, why: str = "") -> None:
        """撤掉策略仓的地板单。不抛（reduceOnly 开不出反向仓）。

        ★ 2026-12-04 事故后重写：必须分辨「撤掉了」和「已经成交了」。

          旧版只看 `cancel_order` 的 bool。地板单其实已经成交、仓已经平了，
          bool 却是 True（旧实现把 FILLED 也算成功）→ 这里记一句
          「已撤掉」然后清掉本地 oid → 上面那层以为「单没了、仓还在」
          → 走「止损已穿过」分支空跑 → 3 分钟后对账硬停 3h58m。

          现在按 `CancelReport.state` 分流：
            · ok（撤掉/本来就不在）→ 仓位没动，清记录即可
            · FILLED              → ★ 仓位已经变了，必须立刻记账并通知对账
            · FAILED              → 清记录让下一轮重挂（不卡在旧 id）
        """
        _st = self._system_stop_state()
        oid = str(_st.get("oid") or "")
        if not oid:
            self._system_stop = {}
            return
        # ★★ 2026-12-11（T244）：撤单**必须**带 client_id。
        #   地板单是条件单，交易所没有「按 algoId 单查」的接口；
        #   query_order 只有拿到 clientAlgoId 才能去 /fapi/v1/algoOrder
        #   取到 algoStatus。不带的话它会命中 `if not client_id: return None`，
        #   把「已经成交」误判成「查不到 = 撤单成功」→ 下面的 rep.filled
        #   分支永远不可达 → 上层去市价平一个已经平掉的仓 → -2022 →
        #   对账判定「自己地板单平的、漏了回报」→ mismatch 硬停。
        #   07:00:45 那次就是这么停的，到 19:00 仍停着。
        try:
            cid = (str(_st.get("cid") or "")
                   or self._fallback_system_stop_cid())
        except Exception:                                # noqa: BLE001
            # 取不到 cid 也不能让撤单路径抛异常（那时连「已成交」都查不了）；
            # 退化成空串 = 老行为，至少不放大事故。
            cid = str(_st.get("cid") or "")

        rep = None
        err = ""
        fn_rep = getattr(self.ex, "cancel_order_report", None)
        try:
            if fn_rep is not None:
                rep = await fn_rep(order_id=oid, client_id=cid)
            else:
                # 执行器没有三态接口（纸面/替身）：退回 bool，
                # 但**不许**假装知道它有没有成交。
                fn = getattr(self.ex, "cancel_order", None)
                if fn is None:
                    err = "执行器不支持撤单"
                elif not bool(await fn(order_id=oid)):
                    err = "撤单返回失败"
        except Exception as e:                               # noqa: BLE001
            err = str(e)[:180]

        if rep is not None and getattr(rep, "filled", False):
            fq = float(getattr(rep, "filled_qty", 0.0) or 0.0)
            fp = float(getattr(rep, "avg_price", 0.0) or 0.0)
            logger.critical(
                "[地板] ★ 地板单 %s **已经成交**（量=%s 均价=%s，%s）"
                "—— 仓位已变动而本地账还没记，立刻标记待对账",
                oid, fq, fp, why or "-")
            try:
                self.db.log_risk(
                    "system_stop_filled_unrecorded",
                    "oid=%s qty=%s avg=%s why=%s（撤单时才发现已成交）"
                    % (oid, fq, fp, why or "-"))
            except Exception:                                # noqa: BLE001
                logger.error("[地板] 已成交事件落库失败（继续）", exc_info=True)
            # ★ 必须推到手机：这是「账与交易所刚开始分叉」的那一刻，
            #   也正是 12-04 那条链的第一步。当时没有任何通知，
            #   等对账发现时已经过了 3 分钟，系统直接硬停。
            #   按 key 节流：同一张单只报一次，避免 3 秒循环刷屏。
            self._push(
                "⚠ 地板单已成交但账未记（立即对账）",
                "单 %s 已成交 量=%s 均价=%s\n触发场景：%s\n"
                "仓位已变动而本地账还没记 —— 已立「立刻对账」旗子，"
                "不等 5 分钟周期。" % (oid, fq, fp, why or "-"),
                key="floor_filled:%s" % oid, min_gap_s=600)
            # ★ 不许等下一个 3 分钟对账周期：把「立刻对账」的旗子立起来。
            self._force_reconcile_now = True
            # 单子已经成交，本地 oid 必然失效，清掉免得下一轮又去撤它
            self._system_stop = {}
            return

        ok = bool(getattr(rep, "ok", False)) if rep is not None else (err == "")
        if ok:
            logger.info("[地板] 已撤掉交易所侧地板单 %s（%s）", oid, why or "-")
        else:
            logger.warning("[地板] 撤地板单失败 %s（%s）：%s", oid, why,
                           err or getattr(rep, "detail", "") or "未知")
        # 无论成败都清本地记录：下一轮按现状收敛（失败 → 重挂，而不是卡在旧 id）
        self._system_stop = {}

    async def _close_stopped_now(self, stop: float, price: float) -> None:
        """止损已被现价穿过 → **立刻**平掉策略仓（不等 5m 收盘）。

        为什么需要这个函数（2026-12-04 事故）：
          `_manage()` 只在 5m 收盘时判止损，而 `_maintain_system_protection()`
          跑在 3 秒循环里。旧代码在后者里发现「止损已穿过」时只打一句
          「交给进程内立即平仓」就 return —— 实测那 2.5 分钟里一笔单没下，
          仓位裸奔，最后靠对账硬停。

        设计约束：
          · 只调 `_close()`，不自己拼下单+记账（那是第二条平仓路径，
            正是本项目病历里的「同一事实两个来源」）。
          · 冷却与重复保护：`_close()` 自带退避闸（`_close_retry_ts`），
            且平完 `self.pos` 变空，本函数下一轮自然不再进。
          · 失败必须留痕：平不掉要记 ERROR + 风险事件，不许静默。
        """
        p = self.pos
        if not p:
            return
        # 只在第一次提醒，否则每 3 秒一条风险事件（与旧行为一致）
        if not getattr(self, "_system_stop_immediate_logged", False):
            self._system_stop_immediate_logged = True
        logger.error(
            "[地板] 止损 %.2f 已被现价 %.2f 穿过 → **立即市价平仓**"
            "（不再等下一根 5m 收盘）", stop, price)
        # 钱真的动了，人必须在手机上看到（与开仓/平仓同一类事件）。
        # 不节流：这是每次都应该看见的动作，而且它天然低频。
        self._push(
            "止损穿过 · 立即市价平仓",
            "止损 %s / 现价 %s\n仓位：%s %s\n"
            "不等下一根 5m 收盘，已直接市价平。"
            % (stop, price,
               (p or {}).get("side") or "?", (p or {}).get("qty") or "?"))
        try:
            self.db.log_risk(
                "system_stop_close_now",
                "stop=%.2f price=%.2f（不等 5m，立即市价平）" % (stop, price))
        except Exception:                                    # noqa: BLE001
            logger.error("[地板] 立即平仓事件落库失败（继续）", exc_info=True)
        # 决策日志需要一个 bars_by_iv：`_manage()` 每次都会把当根传进来，
        # 这里复用上一次的（只是日志上下文，不参与平仓计算）。
        bars = getattr(self, "_last_bars_by_iv", None) or {}
        try:
            done = await self._close(
                "止损穿过 %.1f（立即平仓）" % stop, stop, price, bars)
        except Exception as e:                               # noqa: BLE001
            done = False
            logger.error("[地板] 立即平仓抛异常：%s", e)
        if not done:
            # ★★ T170：平仓失败若是 -2022，那不是「平不掉」，而是
            #   **仓位已经没了**（通常正是这张地板单自己成交掉的）。
            #   这时继续每轮重试并拉警报，是把「保护成功」报成「保护失败」——
            #   15:35–15:42 那 31 条就是这个形状。
            _last_err = str(getattr(self, "last_error", "") or "")
            if _is_reduce_only_rejected(_last_err):
                if await self._reconcile_after_reduce_only("立即平仓", _last_err):
                    return
            # ★ 不静默：这笔仓位此刻**没有**被平掉，必须让人看见。
            logger.error(
                "[地板] 立即平仓未成功（stop=%.2f price=%.2f）"
                "—— 仓位仍暴露，下一轮继续尝试", stop, price)
            try:
                self.db.log_risk(
                    "system_stop_close_now_failed",
                    "stop=%.2f price=%.2f（平仓未成功，仓位仍暴露）"
                    % (stop, price))
            except Exception:                                # noqa: BLE001
                pass
            # ★ 这是**仓位正在裸奔**，比任何一条通知都急。
            #   按 key 节流 60 秒：3 秒循环里平不掉会连续重试，
            #   但人需要知道"它一直在失败"，而不是收到 20 条一样的。
            self._push(
                "🚨 止损穿过但平仓失败 —— 仓位仍暴露",
                "止损 %s / 现价 %s\n仓位：%s %s\n"
                "引擎仍会每轮重试，但请立刻人工确认交易所侧持仓。"
                % (stop, price,
                   (self.pos or {}).get("side") or "?",
                   (self.pos or {}).get("qty") or "?"),
                key="close_now_failed", min_gap_s=60)



    async def _reconcile_after_reduce_only(self, what: str, err) -> bool:
        """收到 -2022 之后**立刻**问一次交易所：仓位还在不在。

        为什么必须立刻、而不是等 3 分钟的周期对账（T170 事故）：
          15:35–15:42 那 7 分钟里，引擎每 3 秒挂一次止盈单、每轮试一次
          立即平仓，全部被 -2022 拒。等周期对账的代价就是这 142 条 ERROR
          和一段完全无效的请求风暴。

        ★ 这里**不自己记账**：对账的唯一实现是 `reconcile_live`。
          我只需要知道「还有没有仓」，记账交给那条路 ——
          否则又成了「同一事实两个来源」（本仓库吃过 8 次亏的那一类）。

        Returns:
            True  = 交易所确认**已无仓位** → 调用方应当放弃挂单并收口，
                    不要再重试（重试永远不会成功）。
            False = 还有仓，或者查不清 → 调用方按原逻辑继续。
        """
        logger.warning("[收口] %s 被 -2022 拒（%s）→ 立刻对账确认仓位",
                       what, str(err or "")[:90])
        try:
            await self.reconcile_live()
        except Exception as e:                          # noqa: BLE001
            # 对账失败不是这里的失败：下面还会直接问一次持仓。
            logger.warning("[收口] %s 触发对账失败（继续查持仓）：%s",
                           what, str(e)[:80])
        gone = False
        try:
            p = await self.ex.position()
            q = abs(float((p or {}).get("qty") or 0.0))
            gone = q <= 0
        except Exception as e:                          # noqa: BLE001
            logger.warning("[收口] %s 查持仓失败（按还有仓处理，继续重试）：%s",
                           what, str(e)[:80])
            return False
        try:
            self.db.log_risk(
                "reduce_only_rejected_reconciled",
                "%s: %s → 交易所仓位%s"
                % (what, str(err or "")[:120],
                   "已清空（收口，不再重试）" if gone else "仍在（继续重试）"))
        except Exception:                                # noqa: BLE001
            pass
        if gone:
            logger.warning(
                "[收口] %s：交易所已无仓位（-2022 是真话）→ 放弃挂单，"
                "等对账把这一笔记完；不再重试", what)
            return True

        # ★★ 12-08：-2022 有**第二种**真话，以前完全没识别。
        #   仓位还在，但减仓额度已被别的 reduceOnly 单占满 —— 再挂同样必被拒。
        #   以前的判据只有 gone = q <= 0，于是这种情况被判成「仓位仍在，继续重试」，
        #   每 3 秒重挂一次：12-08 实测 242 次收口、0 次判成无仓、全部继续重试。
        #   两个 entry_ts 身份（858766/859189）各挂一张满额地板单就是这个形状。
        try:
            _q = abs(float((p or {}).get("qty") or 0.0))
        except Exception:                                # noqa: BLE001
            _q = 0.0
        _room = await _reduce_only_room(self.ex, self.db.log_risk, what)
        if _room is not None and _room <= 1e-12 and _q > 0:
            logger.warning(
                "[收口] %s：仓位 %.6f 还在，但减仓额度已被同仓位的其他 reduceOnly "
                "单占满 → -2022 是真话，不再重试（去查是不是有孤儿保护单）",
                what, _q)
            try:
                self.db.log_risk(
                    "reduce_only_quota_exhausted",
                    "%s: 仓位 %.6f 已满额度，停止重试" % (what, _q))
            except Exception:                            # noqa: BLE001
                pass
            return True
        return False


    async def _cancel_foreign_system_stops(self, keep_cid: str) -> None:
        """撤掉 AI-SLP- 前缀里不属于当前 entry_ts 的孤儿地板单。

        ## 为什么需要（2026-12-08，一天 242 次 -2022 的主因）
          真实仓位只该有一张地板单。817866 与 859189 相差 423 毫秒，是同一个
          真实仓位的两个 entry_ts 身份；旧实现只按内存里的 oid 撤自己那张，
          对「交易所上还躺着一张我没记着的 AI-SLP-」完全无感。
          于是两张满额 reduceOnly 单长期共存，减仓额度被占满，
          止盈单从挂上的那一刻起就注定被 -2022 拒。

        ## 安全边界（三条都必须满足才撤）
          ① 只处理 AI-SLP- 前缀（AI-SL- 是接管仓的，前缀必须分开，见 606 行）
          ② keep_cid 必须非空 —— 拿不到当前身份就一张都不撤
          ③ cid 去掉前缀后必须能解析出一个数字 ts，且与 keep 的不同
          否则宁可不撤：错撤保护单比多一张严重得多（那是裸露仓位）。
        """
        if not keep_cid:
            return
        if str(getattr(self.ex, "name", "") or "") != "live":
            return
        fn = getattr(self.ex, "open_algo_orders", None)
        if fn is None:
            return
        try:
            rows = await fn()
        except Exception as e:                          # noqa: BLE001
            logger.warning("[地板] 拉条件单失败（跳过孤儿清理）：%s", str(e)[:80])
            return
        # ★ 归属判定必须走 provenance.classify（唯一权威载体）：
        #   项目有硬性测试（tests/test_account_single_source.py）禁止在别处
        #   自己比前缀 ——「非我方」会被当成「可丢弃」，那是撤错单的入口。
        from ..account import provenance as _prov
        prefix = "AI-SLP-"
        keep_ts = str(keep_cid[len(prefix):]).split("-", 1)[0]
        for o in rows or []:
            c = str(_order_field(o, "client_id") or "")
            if not c or c == keep_cid:
                continue
            if _prov.classify(c, set(), prefix="AI-SLP-") != _prov.SYSTEM:
                continue
            ts_part = c[len(prefix):].split("-", 1)[0]
            if not ts_part.isdigit():
                continue                            # 解析不出身份，不动
            if ts_part == keep_ts:
                continue                            # 同一个身份，不动
            oid = str(_order_field(o, "algo_id", "algoId", "order_id") or "")
            logger.warning(
                "[地板] 孤儿地板单 %s（entry_ts=%s 与当前 %s 不同）→ 撤掉，"
                "否则它与当前那张合计超额，止盈单必被 -2022 拒",
                c, ts_part, keep_ts)
            try:
                await self.ex.cancel_order(client_id=c, order_id=oid)
            except Exception as e:                      # noqa: BLE001
                logger.warning("[地板] 撤孤儿单 %s 失败：%s", c, str(e)[:80])


    async def _maintain_system_protection(self, price: float) -> None:
        """确保**策略仓**在交易所侧有一张地板单。幂等，失败只记事件不抛。

        收敛规则（与接管仓那张同构，但独立状态）：
          · 没仓 / 纸面           → 撤单（纸面挂单不会自己触发，见下）
          · stop<=0 / qty<=0      → 撤单
          · 取整后不足一步长      → 撤单
          · 止损已在现价内侧      → 不挂（进程内这一 tick 就会平）
          · 与本地记录一致        → 什么都不做
          · 否则                  → 撤旧挂新

        ★ 为什么纸面模式必须跳过：纸面执行器的条件单要 `on_bar_5m` 才会触发，
          策略仓这条链并不保证每根 5m 都回调 —— 挂上去只会造成
          "以为有交易所保护、其实没有"的错觉，比不挂更危险。
        """
        if str(getattr(self.ex, "name", "") or "") != "live":
            return
        pos = self.pos
        if not pos:
            await self._cancel_system_stop_order("已无策略仓")
            return
        stop = float(pos.get("stop") or 0.0)
        qty = abs(float(pos.get("qty") or 0.0))
        if stop <= 0 or qty <= 0:
            await self._cancel_system_stop_order(
                "止损位或手数无效（stop=%.4f qty=%.6f）" % (stop, qty))
            return
        step = float(self._qty_step() or 0.0)
        if step > 0:
            qty = round(float(int(qty / step + 1e-9)) * step, 12)
        if qty <= 0 or (step > 0 and qty < step - 1e-12):
            await self._cancel_system_stop_order("手数取整后不足一个步长")
            return

        is_long = self._norm_side(pos.get("side")) == "long"
        close_side = "SELL" if is_long else "BUY"
        # 止损已经被穿过：币安会以 -2021「would immediately trigger」直接拒单。
        # 所以不挂地板单 —— 但**必须自己平**，见下。
        if price > 0 and ((is_long and price <= stop)
                          or ((not is_long) and price >= stop)):
            if self._system_stop_state().get("oid"):
                await self._cancel_system_stop_order("止损已被穿过")
                # 撤单可能发现「单子其实早已成交」并立了待对账旗子。
                # 那种情况下仓位已经变了，不能再走下面的「立即平仓」。
                if getattr(self, "_force_reconcile_now", False):
                    return
            # ★★ 2026-12-04 生产事故：这里原来只打一句日志就 return，
            #    「交给进程内立即平仓」是一句**空话** —— 实测
            #    04:10:39 到 04:13:12 之间**一笔平仓单都没下**，
            #    仓位对着 52339 的现价裸奔了 2.5 分钟，
            #    最后靠对账兜底硬停 3 小时 58 分。
            #
            #    为什么当时会空：进程内止损在 `_manage()` 里判，而
            #    `_manage()` 由 **5m 收盘**驱动（`bars_by_iv[3000]`）。
            #    止损刚被穿过时离下一根 5m 收盘最多还有 5 分钟。
            #    本函数跑在 3 秒循环里，看见了，却只把责任"托付"出去。
            #
            #    现在真的平：`_close_stopped_now()` 内部走
            #    `_close()`（策略平仓的唯一入口），仍是 reduceOnly 市价，
            #    不新增第二条记账路径。
            await self._close_stopped_now(stop, price)
            return
        self._system_stop_immediate_logged = False

        # ★ 价格量化（2026-11-29 实测真 bug）：交易所按 tickSize 取整，
        #   BTCUSDT 永续 0.1，所以 62848.81 挂上去、查回来都是 62848.80。
        #
        #   下面两处「是否已对齐」的比较，以及挂单价和本地记录，**必须**
        #   统一用这个量化后的值。否则：
        #     · 重启后拿交易所的 62848.80 和意图价 62848.81 比 → 判为不一致
        #       → 撤旧挂新（11-27 两次重启各多挂一张，实录见
        #       risk_events.adopted_stop_ordered 的 15:16:36 / 15:23:21）；
        #     · 而且挂完记录的还是未量化的价，下一 tick 又对不上，反复撤挂。
        #   量化口径只有执行器知道（tick + price_precision），所以问它。
        stop_q = stop
        _rp = getattr(self.ex, "round_price", None)
        if _rp is not None:
            try:
                stop_q = float(await _rp(stop))
            except Exception:                 # noqa: BLE001
                stop_q = stop

        cid = _system_stop_cid(pos.get("entry_ts"))

        # ★★ 12-08：挂之前先清掉【同前缀但别的 entry_ts】的孤儿地板单。
        #   现场：真实仓位 entry_ts=1796721859189，交易所上却同时躺着
        #   AI-SLP-1796721858766（相差 423ms，在 trades / pending_theses 里
        #   都查不到）。两张各 0.02 合计 0.04 > 持仓 0.02 —— 之后每张
        #   止盈单都会被 -2022 拒，一天 242 次。
        #   只在【能确定当前 entry_ts】时才清，且只清 AI-SLP- 前缀
        #   （AI-SL- 是接管仓的，前缀必须分开，见 606 行注释）。
        _sweep = getattr(self, "_cancel_foreign_system_stops", None)
        if _sweep is not None:
            await _sweep(cid)
        # ★★★ 2026-12-08（修复 3 · 地板单）：钳位必须在对齐比较之前 ——
        #   与止盈单同一个 bug。存的是钳位后的量、比的是钳位前的量，
        #   两者永不相等，于是每 3 秒撤旧挂新。
        #   生产实录：17:40~17:56 每 3 秒一条
        #   「[地板单] 本地手数 0.180000 > 交易所真实持仓 0.020000」。
        qty = await _clamp_qty_to_real_pos(
            self.ex, self.db.log_risk, qty, "地板单", step)
        if qty <= 0:
            await self._cancel_system_stop_order("按真实持仓钳位后手数不足")
            return

        state = self._system_stop_state()
        if (state.get("oid") and abs(float(state.get("px") or 0.0) - stop_q) < 1e-9
                and abs(float(state.get("qty") or 0.0) - qty) < 1e-12):
            return                                   # 已对齐，不发请求

        place_fn = getattr(self.ex, "place_order", None)
        if place_fn is None:
            return
        if state.get("oid"):
            await self._cancel_system_stop_order(
                "止损/手数变化 %.4f→%.4f / %.6f→%.6f"
                % (float(state.get("px") or 0.0), stop,
                   float(state.get("qty") or 0.0), qty))

        # 重启幂等：内存空了但交易所可能已经有同一张单，先按 cid 认回来
        q_fn = getattr(self.ex, "query_order", None)
        if q_fn is not None:
            try:
                ex_order = await q_fn(client_id=cid)
            except Exception:                            # noqa: BLE001
                ex_order = None
            if ex_order is not None and str(getattr(ex_order, "status", "")
                                            ).upper() in ("NEW", "PARTIALLY_FILLED"):
                self._system_stop = {
                    "oid": str(getattr(ex_order, "order_id", "") or ""),
                    "px": float(getattr(ex_order, "stop_price", 0.0) or 0.0),
                    "qty": float(getattr(ex_order, "qty", 0.0) or 0.0),
                }
                st2 = self._system_stop_state()
                if (st2.get("oid")
                        and abs(float(st2.get("px") or 0.0) - stop_q) < 1e-9
                        and abs(float(st2.get("qty") or 0.0) - qty) < 1e-12):
                    logger.info("[地板] 认回已有的地板单 %s（%.2f）",
                                st2["oid"], stop)
                    return
                if st2.get("oid"):
                    await self._cancel_system_stop_order("重启后参数已变")

        try:
            order, err = await place_fn(
                close_side, qty, order_type="STOP_MARKET", stop_price=stop_q,
                reduce_only=True, client_id=cid,
                working_type="CONTRACT_PRICE")
        except Exception as e:                           # noqa: BLE001
            order, err = None, str(e)[:200]
        oid = str(getattr(order, "order_id", "") or "") if order else ""
        if err or not oid:
            # ★★ T170：同止盈单 —— -2022 说明交易所已经没有仓可保护，
            #   继续重试只会烧请求。先对账，确认无仓就收口。
            if _is_reduce_only_rejected(err):
                if await self._reconcile_after_reduce_only("地板单", err):
                    self._system_stop = {}
                    return
            logger.error("[地板] 挂地板单失败（%.2f / %.6f）：%s",
                         stop, qty, err or "无返回 id")
            self._stop_fail_once("system_stop_order_failed",
                                 "%.2f / %.6f：%s" % (stop, qty, err or "无返回 id"))
            self._system_stop = {}
            return
        # ★★ 2026-12-11（T244）：必须把 client_id 一起存下来。
        #   地板单是**条件单**，交易所没有「按 algoId 单查」的接口，
        #   撤单时若只给 order_id，query_order 拿不到 clientAlgoId，
        #   会走 `if not client_id: return None` 直接判「查不到」。
        #   于是「已经成交」被读成「撤单成功、仓还在」—— 07:00:45 的硬停。
        #   cid 就在上面 30 行处算好了（_system_stop_cid(entry_ts)），
        #   以前只用于日志和清扫，唯独没进状态。
        self._system_stop = {"oid": oid, "px": stop_q, "qty": qty, "cid": cid}
        logger.warning("[地板] 交易所侧地板单已挂 %s %s %.6f 触发 %.2f（%s）",
                       oid, close_side, qty, stop, cid)
        try:
            self.db.log_risk("system_stop_ordered",
                             "%s %s %.6f @ 触发 %.2f（%s）"
                             % (oid, close_side, qty, stop, cid))
        except Exception:                                # noqa: BLE001
            pass

    # ---------- T153：策略仓在交易所侧的**限价止盈单**（maker 出场） ----------
    #
    # ★ 与地板单（`AI-SLP-`，STOP_MARKET）**并存且互不替代**：
    #     · 地板单管止损：价格穿过止损的那一刻必须成交，所以用触发单 + 市价；
    #     · 本节的单子管止盈：目标价成交就行，早一秒晚一秒无所谓，
    #       所以挂在目标价上等价格自己送上门，吃 maker 而不是 taker。
    #   两者都是 reduceOnly，交易所侧无论如何都开不出反向仓。
    #
    # ★★★ 兜底一个都不许删（这是整个改动的前提）：
    #     · 本地 `_pending_close` 的市价平仓路径**保留**：限价单可能挂不上、
    #       可能被交易所撤掉、也可能跳空后只差一个 tick 没成交；
    #     · 地板单**保留**：止损侧从来没改成限价（回测里 ③ 每一档都输给 ②）。
    #   即使这张单一张都挂不上，仓位仍有两个出口 —— 不许让它变成"没有出场"。

    def _system_target_state(self) -> dict:
        st = getattr(self, "_system_target", None)
        return st if isinstance(st, dict) else {}

    async def _query_system_target_order(self, cid: str = "", oid: str = ""):
        """查那张止盈单。**优先按 orderId**，没有再按 clientOrderId。查不到返回 None；出错则抛。

        ★ 为什么出错必须抛，而不是像别的辅助函数那样 `return None`：
          调用方会把 None 读成「单子不在」→ 清记录 → 重挂一张。而查询失败
          也可能只是网络抖了一下，交易所上那张单还在 —— 重挂会撞
          -4116（clientOrderId 重复），或者干脆多出一张 reduceOnly 单。
          抛出去让这一 tick 直接放弃，下一 tick 再问，是唯一安全的方向。

        ★★ 为什么必须优先 orderId（2026-12-05 生产实录，本条是**事故注释**）：
          撤旧挂新时 cid 被复用，而币安按 `origClientOrderId` 查单返回的是
          **同一个 cid 里最早那张**。于是：仓位 0.026 时挂了一张，
          加仓到 0.052 后撤旧挂新（新单确实是 0.052），可下一 tick 按 cid
          查回来还是**已撤的那张 0.026** → 「已对齐」永远不成立 →
          每 3 秒撤一次重挂一次，空转 30 分钟（日志里 879 行止盈单）。
          orderId 全局唯一，查回来的一定是刚刚那张。
        """
        if not cid and not oid:
            return None
        q = getattr(self.ex, "query_order", None)
        if q is not None:
            return await q(order_id=oid, client_id=cid)
        if oid:
            return None
        finder = getattr(self.ex, "closed_order_by_client_id", None)
        if finder is not None:
            return await finder(cid)
        return None

    async def _find_system_target_on_exchange(self, prefix: str):
        """在交易所**未成交单**里按前缀认回属于这条 thesis 的限价止盈单。

        ★ 为什么重启后不能只按 cid 直查：撤旧挂新会换 cid（见
          `_query_system_target_order` 的事故注释），而重启后内存里的
          cid 是空的。只按基础 cid 查会查到最早那张（已撤），于是判定
          "没有单" → 再挂一张 —— 旧的那张还活着，两张 reduceOnly 单
          盯同一个目标价，谁先成交都不知道。

        ★ 出错要抛（不吞）：拉不到挂单列表时宁可这一 tick 不动，
          也不许凭"好像没有"去重挂。
        """
        fn = getattr(self.ex, "open_orders", None)
        if fn is None or not prefix:
            return None
        rows = await fn()
        # ★ 归属判定一律走 provenance.classify（唯一权威载体）——
        #   这里不许自己写 startswith：项目有条硬性测试
        #   （tests/test_account_single_source.py::test_归属判定只在唯一载体里发生）
        #   钉的就是这件事。之前我自己写 startswith，全量 pytest 立刻变红。
        #   语义上这里是"这张单是不是**这条 thesis**的止盈单"，
        #   所以把基础 cid 当 prefix 传进去，而不是默认的 AI-。
        from ..account import provenance as _prov
        for o in rows or []:
            cid = str(getattr(o, "client_id", "") or "")
            if cid and _prov.classify(cid, set(), prefix=prefix) == _prov.SYSTEM:
                return o
        return None

    def _est_target_fee(self, qty: float, px: float) -> float:
        """限价单成交的手续费估算（**maker 费率**）。

        ★ 为什么这里用估算而不是真实值：止盈成交的那一刻只拿到
          `/fapi/v1/order` 的回报，它**不带 commission**（真实手续费在
          `userTrades` 里，要再发一次请求并按量摊分）。这一笔的成本量级
          是 0.02%，方向也明确（maker 一定比 taker 便宜）—— 为第 4 位
          小数再加一次网络往返不值得。日志里会写明它是估算值。
        """
        try:
            _is_spot = bool(getattr(self.tcfg, "is_spot", False))
            _rate = float(self.tcfg.fee_maker_for(_is_spot))
        except Exception:                                # noqa: BLE001
            _rate = 0.0002
        return abs(float(qty) * float(px) * _rate)

    async def _book_system_target_fill(self, cid: str, px: float, got: float,
                                       why: str = "") -> bool:
        """限价止盈单**成交了** → 按交易所回报的成交价立刻关账。返回 True。

        ★ 为什么必须当场记账、不能等 5 分钟对账：
          对账看到的是「交易所有平、库里还开着」，归因时
          `_resolve_closed_slot_price` 会把**我方单**成交的那一笔判成
          `PROV_OURS`（"我们自己平了却没记账"）→ `guard.position_mismatch`
          → **硬停交易**。也就是说：止盈正常兑现会被记成一次故障。
          而止盈是这套策略 44% 的出场方式 —— 不能每笔止盈都硬停一次。
        """
        pos = self.pos
        if not pos:
            self._system_target = {}
            return False
        pos_qty = abs(float(pos.get("qty") or 0.0))
        if px <= 0:
            logger.error("[止盈单] %s 已成交但拿不到成交价（%s）", cid, why or "-")
            try:
                self.db.log_risk("pending_target_fill_noprice",
                                 "%s: %s" % (cid, why or "-"))
            except Exception:                            # noqa: BLE001
                pass
            return False
        if got > 0 and got + 1e-9 < pos_qty:
            # 只成交了一部分：仓位还在，账不能关（reduceOnly 部分成交极罕见，
            # 真出现就留给人看，不许拿半仓当整仓关掉）。
            logger.warning("[止盈单] %s 只成交 %.6f/%.6f（%s）—— 仓位还在，不关账",
                           cid, got, pos_qty, why or "-")
            return False
        fee = self._est_target_fee(min(got or pos_qty, pos_qty), px)
        logger.warning("[止盈单] %s 限价止盈成交 %.6f @ %.2f（%s）→ 立刻关账，"
                       "手续费按 maker 估算 %.6fU",
                       cid, got or pos_qty, px, why or "-", fee)
        try:
            self._system_target = {}
            await self._book_pending_exit(
                str(pos.get("thesis_id") or ""), pos, pos_qty, px, fee,
                "挂单策略止盈（交易所限价单 %s）" % cid)
        except Exception as e:                           # noqa: BLE001
            logger.error("[止盈单] %s 成交后关账失败：%s", cid, e, exc_info=True)
            try:
                self.db.log_risk("pending_target_book_error",
                                 "%s: %s" % (cid, str(e)[:180]))
            except Exception:                            # noqa: BLE001
                pass
            return False
        return True

    async def _reap_system_target_fill(self, why: str = "", cid: str = "") -> bool:
        """问交易所：那张限价止盈单成交了没有？成交了就**就地记账**。

        Returns:
            True = 这次调用把这笔仓关掉了（调用方不许再走市价平仓）。
        """
        pos = self.pos
        if not pos:
            return False
        _st = self._system_target_state()
        cid = cid or str(_st.get("cid") or "") \
            or _system_target_cid(pos.get("entry_ts"))
        try:
            # 有 oid 就按 oid 查（唯一）：按 cid 查会拿到同 cid 里最早那张
            order = await self._query_system_target_order(
                cid=cid, oid=str(_st.get("oid") or ""))
        except Exception as e:                           # noqa: BLE001
            logger.warning("[止盈单] 查 %s 失败（%s）：%s", cid, why or "-", e)
            return False
        if order is None:
            return False
        if str(getattr(order, "status", "") or "").upper() != "FILLED":
            return False
        px = float(getattr(order, "avg_price", 0.0) or 0.0) \
            or float(getattr(order, "price", 0.0) or 0.0)
        got = float(getattr(order, "executed_qty", 0.0) or 0.0)
        return await self._book_system_target_fill(cid, px, got, why)

    async def _settle_order_ledger(self) -> None:
        """把「账本说活、交易所说没了」变成一条可见的差异（T158，2026-12-06）。

        生产实测：AI-SLP-1796449815341 在交易所侧早就 CANCELED，
        order_ledger 却停在 NEW **近 17 小时**。根因是四条链路各管一段，
        交界处谁都不管（见 account/ledger_settler.py 的模块文档）。

        ★ 为什么这张单必须有人盯：
          它是**止损单**。账本说"止损还挂着"、实际交易所上已经没了，
          意思就是「仓位以为自己在保护里，其实在裸奔」。
          这比幽灵持仓更危险 —— 幽灵持仓至少还知道自己有仓。

        ★ 延迟构造：核对器只在实盘且拿到账户 store 时才有意义。
          纸面模式没有账本，构造出来也只是空转。
        """
        if str(getattr(self, "_ex_name", "") or
               getattr(self.ex, "name", "") or "") != "live":
            return
        # ★ store 的唯一来源是账户服务（main.py 把它挂在 engine.account 上）。
        #   不去猜路径、不去自己开库：账本只有**一个**读写点（store.py 的
        #   docstring 明确写了这一点），第二个连接就会变成"同一事实两个来源"。
        acct = getattr(self, "account", None)
        store = getattr(acct, "store", None) if acct is not None else None
        if store is None:
            return
        settler = getattr(self, "_ledger_settler", None)
        if settler is None:
            from ..account.ledger_settler import LedgerSettler
            settler = LedgerSettler(store, self.ex, on_diff=self._on_ledger_diff)
            self._ledger_settler = settler
        await settler.tick()

    def _on_ledger_diff(self, d) -> None:
        """账本与交易所不一致时：留痕 + 推一条手机上看得见的话。

        ★ 为什么不推送每一条：一张单撤了也会产生差异，天天推会让人关掉推送。
          只对**出场单**（止损/止盈）推送 —— 它们消失意味着保护没了。
        """
        cid = str(d.get("client_id") or "")
        otype = str(d.get("otype") or "")
        try:
            self.db.log_risk(
                "ledger_status_diff",
                "%s 账本 %s → 交易所 %s（%s %s qty=%s）"
                % (cid, d.get("old_status"), d.get("new_status"),
                   d.get("side"), otype, d.get("qty")))
        except Exception:                                # noqa: BLE001
            pass
        # ★★ T219（2026-12-10）：同一条事实必须传导到**计划状态**。
        #
        #   生产实证：17:31:06 入场单在交易所被撤，17:31:12 这条核对
        #   已经发现并回写了 order_ledger —— 而 pending_theses 那一行
        #   到 18:00 仍是 ARMED，每根 K 继续推进，还随时可能按
        #   「价格穿过 = 成交」判成持仓，再给不存在的仓位挂止损。
        #
        #   ★ 只处理「撤单/过期/拒单」三种终态：
        #     · FILLED 不走这里 —— 成交与出场的判定权在状态机
        #       （_step_pending 要同时落 filled_ts / 手数 / 出场计划），
        #       在这里抢着写一遍就是第二份几何推理。
        #   ★ client_id 对不上任何活计划时 _thesis_of_client_id 返回空，
        #     止损单/止盈单的差异自然走到下面的推送逻辑，不受影响。
        _tid = self._thesis_of_client_id(cid)
        _st = str(d.get("new_status") or "").upper()
        if _tid and _st in ("CANCELED", "EXPIRED", "REJECTED"):
            from . import thesis as _T
            _want = {"CANCELED": _T.CANCELLED,
                     "EXPIRED": _T.EXPIRED,
                     "REJECTED": _T.INVALIDATED}[_st]
            self._settle_pending_thesis(
                _tid, _want,
                "交易所挂单已 %s（账本核对发现；原状态 %s）"
                % (_st, d.get("old_status")))
        # ★ 只看**订单类型**判断"这是不是保护单"，不看 cid 前缀 ——
        #   前缀判归属必须走 provenance.classify（项目硬性测试钉的）。
        #   而这里本来也不需要判归属：能进这个方法的一定是账本里的
        #   SYSTEM 行（ledger_unsettled 只取 origin='SYSTEM'）。
        if otype in ("STOP_MARKET", "STOP", "TAKE_PROFIT_MARKET",
                     "TAKE_PROFIT"):
            self._push(
                "⚠ 止损单在交易所上已经 %s" % d.get("new_status"),
                "账本里 %s 还记着它是 %s，交易所侧实际已经是 %s。\n"
                "意思是这段时间**这张单并没有在保护仓位**。\n"
                "已把账本改成交易所的真实状态；请确认当时仓位是否还有别的出场路径。"
                % (cid, d.get("old_status"), d.get("new_status")),
                key="ledger_diff_sl_%s" % cid, min_gap_s=600)

    async def _sweep_orphan_exit_orders(self) -> None:
        """无策略仓时，把交易所上**残留的出场单**全部撤掉（不看内存记录）。

        ★★ 2026-12-06 生产事故（用户报告）：止损已经把仓位平掉，挂在目标价上
           的那张 reduceOnly 限价止盈单**没有被撤**。仓位一旦归零，这张单就
           不再是"止盈"，只剩两种结局：
             · 币安把它 EXPIRED / -2022 掉（这次恰好是这个）；
             · 或者它躺在那里，等价格回来成交 —— 那时它守护的仓位早已不存在，
               成交就是**开出一个新的反向仓**。
           用户的原话：「本来目的是止盈，现在变成开空」。

        ★ 为什么必须有这个函数，而不是靠 _maintain_system_target 里那句
           if not pos: 撤单 —— 那句话的前提是 st.get("oid") or st.get("cid")，
           **内存里得记着**。而重启之后内存是空的。于是「重启 + 已平仓」
           这个组合下，交易所上的残留出场单**永远不会被撤**，只能等币安自己收掉。
           我们 12-05 14:33 恰好重启过一次，正好踩在这个组合上。

        ★ 为什么不看 self.pos 就返回：那正是要清扫的场景。

        归属判定走 provenance.classify（唯一权威载体，见
        tests/test_account_single_source.py），不自己写 startswith。
        """
        if str(getattr(self.ex, "name", "") or "") != "live":
            return
        if self.pos:
            return                               # 有仓时由各自的维护链路处理
        fn = getattr(self.ex, "open_orders", None)
        if fn is None:
            return
        try:
            rows = await fn()
        except Exception as e:                   # noqa: BLE001
            logger.warning("[清场] 拉未成交单失败（下一 tick 重试）：%s", e)
            return
        from ..account import provenance as _prov
        killed = 0
        for o in rows or []:
            cid = str(getattr(o, "client_id", "") or "")
            oid = str(getattr(o, "order_id", "") or "")
            if not cid and not oid:
                continue
            # 只清**出场类**前缀。开仓单（AI-pend-）不归这里管 ——
            # 那是"还没有仓的时候挂的入场单"，撤了会改变策略意图。
            # ★ 归属判定一律走 provenance.classify（唯一权威载体）。
            #   这里不许自己写 startswith —— 项目有条硬性测试钉的就是这件事
            #   （tests/test_account_single_source.py），它同样禁止
            #   「用非字面量参数判断归属」，所以前缀写字面量。
            if (_prov.classify(cid, set(), prefix="AI-TPT-") != _prov.SYSTEM
                    and _prov.classify(cid, set(), prefix="AI-SLP-") != _prov.SYSTEM):
                continue                         # 不是出场单，或不是我们的单
            # ★ 优先用三态接口 cancel_order_report：它能分辨「撤掉了」和
            #   「其实已经成交了」。清场时这一点尤其重要 —— 若那张单在
            #   "无仓"的判定之后、撤单之前成交了，我们刚刚开出了一个真实仓位，
            #   必须立刻对账，而不是当成"撤单成功、什么都没发生"。
            try:
                rep = None
                fn_rep = getattr(self.ex, "cancel_order_report", None)
                fn = getattr(self.ex, "cancel_order", None)
                if fn_rep is not None:
                    rep = await fn_rep(order_id=oid, client_id=cid)
                elif fn is not None:
                    await fn(order_id=oid, client_id=cid)
                else:
                    continue
                # ★ 按 state 分流，不是看 ok / filled：CancelReport 的契约是
                #   「state == FILLED 表示仓位已经变了」（见 exchange/base.py）。
                if rep is not None and str(getattr(rep, "state", "")) == "FILLED":
                    logger.critical(
                        "[清场] ★ 残留出场单 %s 在撤单时发现**已成交**"
                        "（量=%s 均价=%s）—— 仓位已变动，立刻对账", oid or cid,
                        getattr(rep, "filled_qty", 0.0),
                        getattr(rep, "avg_price", 0.0))
                    try:
                        self.db.log_risk(
                            "orphan_exit_filled_on_cancel",
                            "oid=%s 无仓状态下成交通=%s 均价=%s"
                            % (oid or cid, getattr(rep, "filled_qty", 0.0),
                               getattr(rep, "avg_price", 0.0)))
                    except Exception:            # noqa: BLE001
                        pass
                    self._force_reconcile_now = True
                    killed += 1
                    continue
            except Exception as e:               # noqa: BLE001
                logger.warning("[清场] 撤残留出场单失败 %s：%s", oid or cid, e)
                continue
            killed += 1
            logger.warning("[清场] ★ 已撤掉无仓状态下的残留出场单 %s（%s %s %s）",
                           oid or cid, cid, getattr(o, "side", ""),
                           getattr(o, "qty", ""))
        if killed:
            self._system_target = {}
            try:
                self.db.log_risk(
                    "orphan_exit_orders_cancelled",
                    "无策略仓，撤掉 %d 张残留出场单（防止成交后变成开仓）" % killed)
            except Exception:                    # noqa: BLE001
                pass
            self._push(
                "★ 已撤 %d 张残留出场单" % killed,
                "当时**没有仓位**，这些单若成交会直接开出一个反向仓。\n"
                "已全部撤掉。若反复出现，说明平仓与撤单之间有窗口没接上。",
                key="orphan_exit_swept", min_gap_s=300)

    async def _verify_reduce_only(self, oid: str) -> bool:
        """回读交易所，确认这张单真的是 reduceOnly。

        ★ 为什么值得多打一次接口（2026-12-06 用户报告的事故）：
          "止盈"与"开仓"的区别，在交易所侧**只由 reduceOnly 这一位决定**。
          这张单挂在目标价上，可能躺几十分钟；期间仓位随时可能被别的东西
          平掉（止损、对账、人工）。那一刻它就从"止盈单"变成"开仓单"。
          少验一次，等于把"仓位会不会被意外翻向"压在参数传递不出错上。

        ★ 查不到时返回 True（不阻断）：查询失败是**网络问题**，不是
          "这张单不安全"。把它当不安全会导致剧烈行情下退化成 taker，
          而那正是 T153 想避免的。真正的安全网是 _sweep_orphan_exit_orders。
        """
        if not oid:
            return False
        try:
            order = await self._query_system_target_order(oid=oid)
        except Exception as e:                           # noqa: BLE001
            logger.debug("[止盈单] 回读 reduceOnly 失败（按通过处理）：%s", e)
            return True
        if order is None:
            return True
        return bool(getattr(order, "reduce_only", False))

    async def _cancel_system_target_order(self, why: str = "") -> None:
        """撤掉那张限价止盈单。不抛（reduceOnly 单开不出反向仓）。

        ★ 与 `_cancel_system_stop_order` 同一条纪律：必须分辨「撤掉了」和
          「已经成交了」。限价单成交之后 DELETE 一定失败，若当成"撤单失败"
          清掉本地记录就走，会留下「仓位已经平了、账还开着」—— 随后对账
          按"我方单成交、回报丢了"硬停。
        """
        st = self._system_target_state()
        oid = str(st.get("oid") or "")
        cid = str(st.get("cid") or "")
        if not oid and not cid:
            self._system_target = {}
            return

        rep = None
        err = ""
        fn = getattr(self.ex, "cancel_order_report", None)
        try:
            if fn is not None:
                rep = await fn(order_id=oid, client_id=cid)
            else:
                # 执行器没有三态接口（纸面/替身）：退回 bool，但**不许**
                # 假装知道它有没有成交。
                c = getattr(self.ex, "cancel_order", None)
                if c is None:
                    err = "执行器不支持撤单"
                elif not bool(await c(order_id=oid)):
                    err = "撤单返回失败"
        except Exception as e:                               # noqa: BLE001
            err = str(e)[:180]
        self._system_target = {}

        if rep is not None and getattr(rep, "filled", False):
            fq = float(getattr(rep, "filled_qty", 0.0) or 0.0)
            fp = float(getattr(rep, "avg_price", 0.0) or 0.0)
            logger.critical(
                "[止盈单] ★ 限价止盈单 %s **已经成交**（量=%s 均价=%s，%s）"
                "—— 仓位已变动，立刻记账", oid or cid, fq, fp, why or "-")
            try:
                self.db.log_risk(
                    "pending_target_filled_on_cancel",
                    "oid=%s qty=%s avg=%s why=%s" % (oid or cid, fq, fp, why or "-"))
            except Exception:                                # noqa: BLE001
                pass
            if self.pos and fp > 0:
                await self._book_system_target_fill(
                    oid or cid, fp, fq, "撤单时发现已成交")
            else:
                # 仓已经没了：价格由对账用成交流水还原（不在这里编）。
                self._force_reconcile_now = True
            self._push(
                "⚠ 限价止盈单已成交（账已同步）",
                "单 %s 成交 量=%s 均价=%s\n触发场景：%s"
                % (oid or cid, fq, fp, why or "-"),
                key="target_filled:%s" % (oid or cid), min_gap_s=600)
            return

        ok = bool(getattr(rep, "ok", False)) if rep is not None else (err == "")
        if ok:
            logger.info("[止盈单] 已撤掉交易所侧限价止盈单 %s（%s）",
                        oid or cid, why or "-")
        else:
            logger.warning("[止盈单] 撤止盈单失败 %s（%s）：%s", oid or cid, why,
                           err or getattr(rep, "detail", "") or "未知")
        # 无论成败都清本地记录：下一轮按现状收敛（失败 → 重挂，而不是卡在旧 id）

    async def _replace_system_target_at(self, tid: str, pos: dict, qty: float,
                                       side: str, price: float) -> bool:
        """把限价止盈单**按当前价重挂**（T167 判定价偏差守卫的落地动作）。

        用户裁决 3：止盈判定价已经被跑远时，**不当场市价平**，改为撤掉旧单、
        按当前价挂一张 maker 限价单。理由：
          · 止盈要的是价格，taker 追一个已经跑掉的目标 = 把止盈做成亏损；
          · maker 0.02% vs taker 0.05%，顺带省费（与 T153 的口径一致）。

        ★ 为什么下单用 place_order 而不是 market_order：这里要的就是**挂单**。
          仓位此刻还在，挂一张 reduceOnly 限价单是安全动作 —— 它要么成交
          （仓位平掉，随后由 `_reap_system_target_fill` 收成交回报），
          要么一直挂着（`_maintain_system_target` 每轮会认回并维护）。

        ★ 失败必须**明确返回 False** 让调用方退回市价平：
          仓位没有出场是最危险的状态，宁可多付 0.03% 手续费。

        Returns:
            挂单成功返回 True；任何一步失败返回 False（调用方负责兜底）。
        """
        place_fn = getattr(self.ex, "place_order", None)
        if place_fn is None:
            return False
        close_side = "SELL" if side == "SELL" else "BUY"
        # 单价量化：交易所按 tickSize 取整，不量化会与回读值永远差一个 tick。
        px = float(price)
        _rp = getattr(self.ex, "round_price", None)
        if _rp is not None:
            try:
                px = float(await _rp(px))
            except Exception:                            # noqa: BLE001
                px = float(price)
        # 先撤旧单：旧单挂在**原来的**目标价上，不撤就是两张 reduceOnly 单
        # 抢同一个仓位（后成交的那张会被交易所拒，白留一条错误）。
        try:
            await self._cancel_system_target_order("判定价偏差：按当前价重挂")
        except Exception as e:                           # noqa: BLE001
            logger.warning("[止盈单] %s 重挂前撤旧单失败（继续挂新单）：%s",
                           tid, str(e)[:70])
        # cid 用平仓族前缀 + 后缀，避免和市价平仓那张 `AI-cls-<hash>` 撞。
        base = pending_close_client_id(tid)
        cid = ("%s-adj" % base)[:36]
        try:
            order, err = await place_fn(
                close_side, qty, order_type="LIMIT", price=px,
                reduce_only=True, client_id=cid)
        except Exception as e:                           # noqa: BLE001
            order, err = None, str(e)[:200]
        oid = str(getattr(order, "order_id", "") or "") if order else ""
        if err or not oid:
            logger.error("[止盈单] %s 按当前价 %.2f 重挂失败：%s",
                         tid, px, err or "无返回 id")
            try:
                self.db.log_risk(
                    "pending_target_readjust_failed",
                    "%s: %.2f qty %.6f：%s" % (tid, px, qty, (err or "")[:160]))
            except Exception:                            # noqa: BLE001
                pass
            return False
        # ★ 回读 reduceOnly（2026-12-06 事故的机械保证）：这一位没落到交易所上，
        #   这张单就不是"减仓单"，仓位归零后成交即开新仓。挂在目标价上的单
        #   尤其危险 —— 它会在很久以后成交。
        try:
            if not await self._verify_reduce_only(oid):
                logger.error("[止盈单] %s 重挂的单不是 reduceOnly，已撤", tid)
                try:
                    await self.ex.cancel_order(oid)
                except Exception:                        # noqa: BLE001
                    pass
                return False
        except Exception as e:                           # noqa: BLE001
            logger.warning("[止盈单] %s reduceOnly 回读失败（不阻断）：%s",
                           tid, str(e)[:70])
        self._system_target = {"oid": oid, "cid": cid, "px": px, "qty": float(qty)}
        logger.warning(
            "[止盈单] %s 判定价偏差 → 已按当前价 %.2f 重挂 %s %.6f（%s）",
            tid, px, close_side, qty, cid)
        try:
            self.db.log_risk(
                "pending_target_readjusted",
                "%s: 按当前价 %.2f 重挂 %.6f（%s）" % (tid, px, qty, cid))
        except Exception:                                # noqa: BLE001
            pass
        return True


    async def _maintain_system_target(self, price: float) -> None:
        """确保策略仓在交易所侧有一张**躺在目标价上的 reduceOnly 限价止盈单**。

        收敛规则（与地板单同构，只是结论是"该走 maker 了"）：
          · 非实盘 / 非挂单策略       → 什么都不做（纸面没有真实撮合）
          · 已无策略仓                → 撤单
          · 止盈位或手数无效          → 撤单
          · 目标价已被现价穿过        → 撤单（挂上去只会立刻 taker 成交）
          · 与本地记录一致            → 什么都不做（3 秒一轮，不许发请求）
          · 否则                      → 撤旧挂新

        ★ 为什么放在 3 秒链路里、而不是只挂在 `_pending_book_fill` 后面：
          成交落账只在「状态机认定成交」那一刻发生一次，而**维修那张单**
          是另一件事：重启后内存是空的、加仓后目标价收紧了、仓位被系统外
          平掉了 —— 这三种都与落账无关。写成"落账后挂一次"会漏掉全部三种。
          收敛循环能覆盖所有状态，代价是最坏 3 秒的延迟。
        """
        if str(getattr(self.ex, "name", "") or "") != "live":
            return
        if not self._is_pending():
            return
        pos = self.pos
        st = self._system_target_state()
        if not pos:
            # ★★ 2026-12-06：这里原来是
            #      if st.get("oid") or st.get("cid"): 撤单
            #   —— 内存里没记录（重启后）就**什么也不做**，交易所上的残留
            #   止盈单于是永远留着。仓位归零之后它不再守护任何东西，
            #   成交就是开出一个反向仓。现在改成：无仓就**扫交易所**清干净，
            #   不看内存。内存里那张单无论如何也要清掉记录。
            if st.get("oid") or st.get("cid"):
                await self._cancel_system_target_order("已无策略仓")
            await self._sweep_orphan_exit_orders()
            return

        target = float(pos.get("target") or 0.0)
        qty = abs(float(pos.get("qty") or 0.0))
        step = float(self._qty_step() or 0.0)
        if step > 0:
            qty = round(float(int(qty / step + 1e-9)) * step, 12)
        if target <= 0 or qty <= 0 or (step > 0 and qty < step - 1e-12):
            await self._cancel_system_target_order(
                "止盈位或手数无效（target=%.4f qty=%.6f）" % (target, qty))
            return

        is_long = self._norm_side(pos.get("side")) == "long"
        close_side = "SELL" if is_long else "BUY"
        base_cid = _system_target_cid(pos.get("entry_ts"))
        cid = base_cid

        # ① 先问交易所：这张单在不在、成交了没有。
        #    ★ 有 oid 就按 oid 查（唯一，不会串）；没有（重启/首次）才去
        #      未成交单里按前缀认回。按 cid 直查会查到同 cid 里最早那张
        #      已撤的单 —— 那正是空转 30 分钟的原因，见函数注释。
        if st.get("oid"):
            order = await self._query_system_target_order(oid=str(st["oid"]))
        else:
            order = await self._find_system_target_on_exchange(base_cid)
        status = (str(getattr(order, "status", "") or "").upper()
                  if order is not None else "")
        if order is not None and status == "FILLED":
            await self._book_system_target_fill(
                str(getattr(order, "client_id", "") or "") or base_cid,
                float(getattr(order, "avg_price", 0.0) or 0.0)
                or float(getattr(order, "price", 0.0) or 0.0),
                float(getattr(order, "executed_qty", 0.0) or 0.0),
                "3 秒链路")
            return
        if order is not None and status in ("NEW", "PARTIALLY_FILLED"):
            # ★ 认回交易所上那张单（重启后内存是空的）：不认回来就会重挂，
            #   而币安对重复的 newClientOrderId 直接 -4116 拒单。
            self._system_target = {
                "oid": str(getattr(order, "order_id", "") or ""),
                "cid": (str(getattr(order, "client_id", "") or "") or cid),
                "px": float(getattr(order, "price", 0.0) or 0.0),
                "qty": float(getattr(order, "qty", 0.0) or 0.0),
            }
        else:
            # 没挂过 / 已撤 / 已过期：清记录，下面按现状重挂
            self._system_target = {}

        st = self._system_target_state()
        # ② 目标价已被现价穿过：不挂。这一瞬间挂限价单会立刻吃掉对手盘
        #    （taker，与本地市价平仓同价），却多出一张单要管；而本地
        #    `_pending_close` 在同一根 K 上就会把仓位平掉。
        if price > 0 and ((is_long and price >= target)
                          or ((not is_long) and price <= target)):
            if st.get("oid"):
                await self._cancel_system_target_order("目标价已被穿过")
            return

        # ③ 价格量化：交易所按 tickSize 取整。不量化的话「挂完记录的价」
        #    和「查回来的价」永远差一个 tick → 每 3 秒撤旧挂新（11-29 实录）。
        target_q = target
        _rp = getattr(self.ex, "round_price", None)
        if _rp is not None:
            try:
                target_q = float(await _rp(target))
            except Exception:                 # noqa: BLE001
                target_q = target

        # ★★★ 2026-12-08（修复 3 · B1）：钳位与额度校核必须在对齐比较之前。
        #
        #   改之前：算 qty（本地 pos.qty）→ 比对齐 → 撤单 → 钳位 → 挂。
        #   存进去的是钳位后的量，用来比的是钳位前的量 —— 永远不等，
        #   于是每个 tick 都判「手数变化」并撤旧挂新。
        #
        #   生产实录（2026-12-08）：35 分钟内止盈单被撤挂 122 次，撤单原因
        #   全是同一个「止盈价/手数变化 46960.5000→46960.5000 /
        #   0.020000→0.260000」—— 价格一个 tick 都没动，只有手数在涨。
        #
        #   顺序改成：钳位 → 额度校核 → 对齐比较 → 撤单 → 挂单。
        #   这样「用来比的值」就是「要挂的值」，对齐判据才可能成立。

        qty = await _clamp_qty_to_real_pos(
            self.ex, self.db.log_risk, qty, "止盈单", step)
        if qty <= 0:
            await self._cancel_system_target_order("按真实持仓钳位后手数不足")
            return

        _room = await _reduce_only_room(
            self.ex, self.db.log_risk, "止盈单",
            exclude_oids=(str(st.get("oid") or ""),))
        if _room is not None:
            if _room <= 0:
                self._stop_fail_once(
                    "pending_target_no_headroom",
                    "止盈单被同仓位的其他 reduceOnly 单占满额度（真实持仓 %.6f）"
                    % (float(qty),))
                logger.warning(
                    "[止盈单] 本仓位减仓额度已满 → 暂不挂止盈单（不是失败，不重试）")
                return
            if qty > _room:
                logger.warning(
                    "[止盈单] 本仓位剩余额度 %.6f < 想挂 %.6f → 按剩余额度挂",
                    _room, float(qty))
                qty = _room

        # ★ 已对齐 = 记录里的价/量与**这次要挂的**一致。
        #   只比价和量，**不比 cid**：cid 每次挂新都不同（见下），
        #   拿 cid 参与相等判断会让"已对齐"永远不成立 —— 那是空转的另一半原因。
        if (st.get("oid")
                and abs(float(st.get("px") or 0.0) - target_q) < 1e-9
                and abs(float(st.get("qty") or 0.0) - qty) < 1e-12):
            return                                    # 已对齐，不发请求

        place_fn = getattr(self.ex, "place_order", None)
        if place_fn is None:
            return
        if st.get("oid"):
            # ★ 日志里打印**量化后**的价（target_q），不是量化前的 target。
            #   第一版打印的是 target，与查回来的价差一个 tick，
            #   排查时看着像"价格一直在变"，白找了半天。
            await self._cancel_system_target_order(
                "止盈价/手数变化 %.4f→%.4f / %.6f→%.6f"
                % (float(st.get("px") or 0.0), target_q,
                   float(st.get("qty") or 0.0), qty))

        # ★ reduce_only + 反方向 = 双保险：这张单在任何情况下都只能减仓。
        # ★★★ cid 每次挂新的都不同（基础 cid / 基础 cid-2 / -3 …）：
        #   同一个 cid 反复挂，币安按 cid 查会拿到最早那张（见
        #   `_query_system_target_order` 的事故注释）。前缀保持
        #   `AI-TPT-<entry_ts>`，事后按前缀反查"谁平的"依然查得到。
        self._target_seq = int(getattr(self, "_target_seq", 0) or 0) + 1
        if int(self._target_seq) > 1:
            cid = "%s-%d" % (base_cid, int(self._target_seq))
        try:
            order, err = await place_fn(
                close_side, qty, order_type="LIMIT", price=target_q,
                reduce_only=True, client_id=cid)
        except Exception as e:                           # noqa: BLE001
            order, err = None, str(e)[:200]
        oid = str(getattr(order, "order_id", "") or "") if order else ""
        if err or not oid:
            # ★★ T170：-2022 = 交易所明确说「没有仓位可减」。
            #   这时等下一轮再试**永远不会成功**，只会每 3 秒烧一次请求
            #   （15:35–15:42 实测刷了 142 条）。先对账，确认无仓就收口。
            if _is_reduce_only_rejected(err):
                if await self._reconcile_after_reduce_only("止盈单", err):
                    self._system_target = {}
                    return
            logger.error("[止盈单] 挂限价止盈单失败（%s %.6f @ %.2f）：%s",
                         close_side, qty, target_q, err or "无返回 id")
            # 失败**必须**重试（下一 tick 还会来），但记录要退避，否则 3 秒一条。
            self._stop_fail_once("pending_target_order_failed",
                                 "%.6f @ %.2f：%s"
                                 % (qty, target_q, err or "无返回 id"))
            # ★ 不许静默退化：挂不上时止盈只剩本地市价那一条路（taker），
            #   净期望的改善直接归零，而这件事必须在手机上看得见。
            self._push(
                "⚠ 限价止盈单挂失败（这一笔退回 taker）",
                "%s %s %.6f @ %.2f\n原因：%s\n"
                "本地市价平仓仍在（不会没有出场），但这一笔的费按 taker 计。"
                % (self.tcfg.symbol, close_side, qty, target_q,
                   err or "无返回 id"),
                key="target_order_failed", min_gap_s=600)
            self._system_target = {}
            return

        self._system_target = {"oid": oid, "cid": cid,
                               "px": target_q, "qty": qty}
        # ★★ 挂上之后**必须回读一遍 reduceOnly**（2026-12-06 事故）。
        #   出场的名义是"减仓"，但只要 reduceOnly 这一位没落到交易所上，
        #   它就只是一张普通的限价单 —— 仓位一归零，成交即开新仓。
        #   交易所回报里本来就带这个字段（PendingOrder.reduce_only），
        #   不验等于把"是不是防守单"交给运气。
        ro_ok = await self._verify_reduce_only(oid)
        if not ro_ok:
            logger.critical("[止盈单] ★ 交易所回报的 reduceOnly 不是 true，"
                            "立刻撤单 %s（%s）", oid, cid)
            try:
                self.db.log_risk(
                    "target_order_not_reduce_only",
                    "oid=%s cid=%s 交易所回报 reduceOnly != true，已撤单" % (oid, cid))
            except Exception:                            # noqa: BLE001
                pass
            # 撤单走三态接口：若它在"挂上"和"验 reduceOnly"之间就成交了，
            # 那是**已经发生的事实**，必须交给对账，不能当成没发生。
            try:
                rep = None
                fn_rep = getattr(self.ex, "cancel_order_report", None)
                if fn_rep is not None:
                    rep = await fn_rep(order_id=oid, client_id=cid)
                elif getattr(self.ex, "cancel_order", None) is not None:
                    await self.ex.cancel_order(order_id=oid, client_id=cid)
                if rep is not None and getattr(rep, "filled", False):
                    self._force_reconcile_now = True
            except Exception:                            # noqa: BLE001
                pass
            self._system_target = {}
            self._push("⚠ 限价止盈单不是 reduceOnly，已撤",
                       "这张单若留在交易所上，仓位平掉之后成交就会开出一个反向仓。\n"
                       "已撤单并退回本地市价止盈。请查执行器的 reduceOnly 参数。",
                       key="target_not_reduce_only", min_gap_s=600)
            return
        logger.warning("[止盈单] 交易所侧限价止盈单已挂 %s %s %.6f @ %.2f（%s）",
                       oid, close_side, qty, target_q, cid)
        try:
            self.db.log_risk("pending_target_ordered",
                             "%s %s %.6f @ %.2f（%s）"
                             % (oid, close_side, qty, target_q, cid))
        except Exception:                                # noqa: BLE001
            pass

    async def _mfe_mae_from_bars(self, slot: dict, exit_ts: int):
        """按**官方 1m**回算这笔仓的 MFE/MAE（ERM-A3）。

        为什么不用内存里的 `best/worst`：
          它们确实在 `_step_adopted_exit` / `_manage` 里维护着，但
          **从不落库**。11-27 那单中途重启过两次（15:16、15:23），
          重启后 `best/worst` 从入场价重新开始，于是：

            · `best` 变成 15:23 之后的最低点（615xx），不是真正的 61468.4；
            · MFE 被少算一大半，"这笔出场是不是太早"从此无从判断。

          按行情重算则与重启无关，而且与 `live_ledger` 展示的 MFE/MAE
          同一口径（那边也是拉 1m 算的）。

        Returns:
            ``(mfe, mae)``；取不到行情返回 ``(None, None)``，调用方退回原逻辑。
            口径：mfe 为正、mae 为负，都是**相对入场价的价格偏移**。
        """
        try:
            entry_ts = int(slot.get("entry_ts") or 0)
            entry = float(slot.get("entry") or 0.0)
            if entry_ts <= 0 or entry <= 0:
                return None, None
            end = int(exit_ts or time.time() * 1000)
            if end <= entry_ts:
                return None, None
            # ★★ 2026-11-28 修复（全量回归卡死的根因）：
            #   `entry_ts` 异常小（脏数据 / 测试桩写的 1 / 单位混用）时，
            #   下面会去拉「从 1970 年到现在」的 1m K 线：`fetch_range`
            #   每页 20s 超时、最多 200 页 —— 那是**数小时**的同步阻塞，
            #   而且它跑在 async 引擎循环里（见下面 to_thread 那段），
            #   整个交易循环完全停摆。
            #
            #   这里加两道边界，不改任何正常路径的结论：
            #   ① 区间超过 MAX_SPAN_H 小时 → 不拉，退回原逻辑
            #      （MFE/MAE 本来就是"取不到就退回"，不是必须项）
            #   ② 正常区间也在 to_thread + 超时里跑
            _MAX_SPAN_MS = 72 * 3600 * 1000      # 持仓不可能超过 72h
            if end - entry_ts > _MAX_SPAN_MS:
                logger.warning(
                    "[MFE] %s 持仓区间异常（%d → %d，超过 %dh），"
                    "不拉官方 K 线，退回原逻辑",
                    slot.get("side"), entry_ts, end, _MAX_SPAN_MS // 3600000)
                return None, None
            from ..market import official as _off
            now = int(time.time() * 1000)
            # ★★ 2026-11-28 修复（全量测试卡死的根因）：
            #   `official.fetch_range` 走的是**同步 `urllib.request.urlopen`**
            #   （`market/official.py:90`）。在 async 引擎循环里直接调它 =
            #   **整个事件循环停住** —— 这段时间不处理任何 K 线、不做风控、
            #   不响应信号。实测（Windows）它卡在
            #   `urllib.request.proxy_bypass → socket.getfqdn`，
            #   全量回归就是死在这一条上（`test_reconcile_paper` 之后无进展）。
            #
            #   改法：丢进线程池 + 超时兜底。拿不到行情本来就该退回原逻辑
            #   （`return None, None`，调用方有这个分支），
            #   所以超时不会改变结论，只是不再拖住主循环。
            def _fetch() -> list:
                return _off.fetch_range(_off.DEFAULT_FAPI, self.tcfg.symbol,
                                        "1m", entry_ts, end_ms=end) or []

            raw = await asyncio.wait_for(asyncio.to_thread(_fetch), timeout=8.0)
            bars = [g for g in (_off.parse_ohlcv(x, 60_000, now_ms=now)
                                for x in (raw or [])) if g is not None]
            if not bars:
                return None, None
            hi = max(float(b[2]) for b in bars)
            lo = min(float(b[3]) for b in bars)
            d = -1.0 if self._norm_side(slot.get("side")) == "short" else 1.0
            # 多头：mfe 看最高、mae 看最低；空头方向取反，两者都各自对着有利/不利。
            # ★ 夹紧到定案口径（mfe ≥ 0、mae ≤ 0）：价格从没朝有利方向走过时
            #   直算会得到负的 mfe，那是「没有这一段」，不是负的偏移。
            #   与 tools/backfill_mfe_mae.py 同一套算法，两边必须一致。
            _mfe = round((hi - entry) * d, 6) if d > 0 \
                else round((lo - entry) * d, 6)
            _mae = round((lo - entry) * d, 6) if d > 0 \
                else round((hi - entry) * d, 6)
            return max(0.0, _mfe), min(0.0, _mae)
        except Exception as e:                               # noqa: BLE001
            logger.warning("[MFE] 按行情回算失败（退回 best/worst）：%s", e)
            return None, None

    async def _resolve_closed_slot_price(self, slot):
        """交易所已无此仓时，反查**是谁把它平掉的、平在什么价**。

        ★ 为什么需要（2026-11-25）：对账发现"交易所有仓 → 本地空仓"时，
          原来的实现一律按**入场价**记平仓（见调用点的长注释）。加上
          交易所侧地板单之后，地板成交正好走这条路，于是真实亏损会被
          记成打平。

        查两个 client_id（同源：`_adopted_stop_cid` 与策略仓地板单）：
            AI-SLP-<entry_ts>  策略仓地板单
            AI-SL-<entry_ts>   接管仓保护单

        Returns:
            ``(exit_price, fee, source, exit_ts)`` ；查不到返回 None（**不猜价**）。
            `fee` 是平仓那一侧的 taker 费，拿不到就 0（宁可少算费，
            也不编一个数 —— 少算费只会让净盈亏偏乐观一点，
            编一个价会让整笔交易的归因全错）。
            `exit_ts` 是**真实成交时间**，拿不到就 0（调用方退回用当前时间）。
            ★ B3：以前这个函数不返回时间，调用方一律拿 `now` 当出场时间，
              于是 MFE/MAE 的统计窗口会一直延伸到对账那一刻 ——
              实测 #41 真实成交 16:19:44，却按 16:23:42 算，多算近 4 分钟。
        """
        try:
            entry_ts = int(slot.get("entry_ts") or 0)
            if entry_ts <= 0:
                return None
            qty = abs(float(slot.get("qty") or 0.0))
            # ★ 先问执行器有没有专门的"按 clientId 找已成交单"能力
            #   （它内部会依次查普通单 / allOrders / 条件单簿）。
            #   没有就退回通用 query_order（纸面/测试桩）。
            finder = getattr(self.ex, "closed_order_by_client_id", None)
            querier = getattr(self.ex, "query_order", None)
            if finder is None and querier is None:
                return None
            for _cid, _src in ((_system_stop_cid(entry_ts), "策略仓地板单"),
                               (self._adopted_stop_cid(slot), "接管仓保护单")):
                if not _cid:
                    continue
                try:
                    o = (await finder(_cid) if finder is not None
                         else await querier(client_id=_cid))
                except Exception as e:                       # noqa: BLE001
                    logger.warning("[对账] 查平仓单 %s 失败：%s", _cid, e)
                    continue
                if o is None:
                    continue
                px, got = await self._algo_fill_price(o)
                if px <= 0:
                    continue
                if qty > 0 and got > 0 and got + 1e-9 < qty:
                    # 只成交了一部分：剩下的不是这张单平的，别拿它当整笔的价
                    logger.warning("[对账] %s 只成交 %.6f/%.6f，不据此还原整笔",
                                   _cid, got, qty)
                    continue
                fee = abs(float(px * got) * 0.0005)      # taker 0.05% 估
                # 条件单对象上没有可靠的成交时间，返回 0 让调用方用 now 兜底
                return px, fee, "%s %s" % (_src, _cid), 0

            # ★ ERM-A1（2026-11-27）：上面的 client_id 全部落空时，再退一步
            #   **问交易所的成交流水**。为什么必须补这一层：
            #
            #   用户会在手机 App 上手动改止损/改止盈，交易所随即生成一张
            #   **不属于我们命名空间**的条件单。11-27 那单实测：
            #     我方  AI-SL-<ts>   @ 62848.80（系统挂的，没人碰）
            #     真实  aos_gmJNVli… @ 62200.00（用户手动改的，真正触发的那张）
            #   它既不是 AI-SL- 也不是 AI-SLP-，上面两次查询必然落空，
            #   于是整笔真实亏损被记成 0 —— 那单实际亏 12.558 USDT，
            #   账本记 0.0000，就是这条路径造成的。
            #
            #   流水里带 qty / price / commission，能直接算出这笔仓的
            #   真实平仓均价和手续费，不需要任何推测。
            _ut = await self._close_from_user_trades(slot)
            if _ut is not None:
                return _ut
        except Exception as e:                               # noqa: BLE001
            logger.warning("[对账] 还原平仓价失败（退回占位记账）：%s", e)
        return None

    async def _close_from_user_trades(self, slot):
        """按交易所成交流水反推这笔仓的**真实平仓均价**（ERM-A1 兜底）。

        判据（缺一不可，宁可返回 None 也不猜价）：
          · 方向与持仓**相反**（平空 = BUY）
          · 成交时间 >= 入场时间
          · 累计数量**覆盖**这笔仓（差一个粉尘以内）

        价格 = 覆盖部分的成交量加权均价；手续费 = 对应笔的 commission 之和。

        ★ 为什么是「累计到覆盖为止」而不是「取全部同向成交」：
          同一方向下可能还有别的仓留下的成交，全取会把别人的价摊进均价，
          而且摊得毫无痕迹。按时间顺序吃到刚好覆盖就停，语义是确定的。

        ★ 为什么按比例摊手续费：部分取用一笔成交时（它同时平了别的仓），
          整笔费记进来会高估这笔的成本。按 qty 比例摊是唯一自洽的做法。

        ★★ B1（2026-11-27 审查发现）：**必须排除开仓成交**。
          原来只按「方向相反 + 时间在入场之后」筛，但那远远不够 ——
          开仓成交的方向同样可能与持仓相反。实测流水里就有反例：

            11-26 22:16:24  BUY  0.0100 @60758.40  realizedPnl=0        ← 开多仓
            11-26 22:26:01  BUY  0.0110 @60702.80  realizedPnl=0        ← 开多仓
            11-26 22:30:12  SELL 0.0210 @60728.00  realizedPnl=-0.0268  ← 平掉上面两笔

          某空单的真实平仓成交若不在流水里，循环会继续吃后面**开多仓**的
          BUY，把它当成平仓价 —— 那就是"用错价记盈亏"，正是 A1 要修的
          同一类错误换了个方向，而且比不修更危险（错价看着像真的）。

          `realized_pnl` 是交易所给的干净判别器：开仓成交恒为 0，
          平仓成交非 0。只认非 0 的那些。
          代价：恰好平价平仓的成交（realizedPnl 也是 0）会被漏掉，
          于是覆盖不满 → 返回 None → 退回占位记账。宁可记不准也不记错。

        Returns:
            ``(price, fee, src, last_ts)`` 或 None。`last_ts` 是最后一笔
            平仓成交的真实时间（毫秒），供调用方当出场时间用（B3）。
        """
        fn = getattr(self.ex, "user_trades", None)
        if fn is None:
            return None
        entry_ts = int(slot.get("entry_ts") or 0)
        qty = abs(float(slot.get("qty") or 0.0))
        if entry_ts <= 0 or qty <= 0:
            return None
        side = self._norm_side(slot.get("side"))
        want = "BUY" if side == "short" else "SELL"
        # 往回翻够用就行：仓位不会比入场早，多留 2 天容差。
        days = int(max(1.0, (time.time() * 1000 - entry_ts) / 86400000.0) + 2)
        if days > 30:
            days = 30
        try:
            fills = await fn(days_back=days)
        except Exception as e:                               # noqa: BLE001
            logger.warning("[对账] 拉成交流水失败：%s", e)
            return None
        covered = 0.0
        notional = 0.0
        fee = 0.0
        used = 0
        last_ts = 0
        for f in fills or []:
            _ts = int(f.get("ts") or 0)
            if _ts < entry_ts:
                continue
            if str(f.get("side") or "").upper() != want:
                continue
            # ★ B1：只认**平仓**成交。开仓成交的 realizedPnl 恒为 0，
            #   混进来就会把别人的开仓价当成这笔的平仓价。
            if abs(float(f.get("realized_pnl") or 0.0)) < 1e-12:
                continue
            q = abs(float(f.get("qty") or 0.0))
            px = float(f.get("price") or 0.0)
            if q <= 0 or px <= 0:
                continue
            take = min(q, qty - covered)
            if take <= 0:
                break
            covered += take
            notional += px * take
            fee += abs(float(f.get("commission") or 0.0)) * (take / q)
            used += 1
            last_ts = max(last_ts, _ts)
            if covered >= qty - 1e-9:
                break
        if covered <= 0 or notional <= 0:
            return None
        if covered + 1e-9 < qty:
            # 流水只覆盖了一部分：剩下的不是这些成交平的，别拿它当整笔的价。
            logger.warning("[对账] 成交流水只覆盖 %.6f/%.6f，不据此还原整笔",
                           covered, qty)
            return None
        return notional / covered, fee, "交易所成交流水 %d 笔" % used, last_ts

    async def _algo_fill_price(self, o):
        """从一张"可能是条件单"的订单对象里取出**真实成交价与成交量**。

        ★ 为什么不能直接读 `avg_price`（2026-11-25 实测）：
          币安的条件单（Algo Order）**没有** avgPrice 字段 —— 响应里只有
          triggerPrice，真实成交记在另一张普通订单上，id 在
          `actualOrderId` 里。所以这里分两条路：
            · 普通单（FILLED 且有 avg_price）→ 直接用
            · 条件单（有 actual_order_id）→ 再用 id 查一次真实订单
          两条都拿不到就返回 (0, 0)，调用方按"未定价"处理，绝不猜。
        """
        status = str(getattr(o, "status", "") or "").upper()
        px = float(getattr(o, "avg_price", 0.0) or 0.0)
        got = abs(float(getattr(o, "executed_qty", 0.0) or 0.0))
        if px > 0 and (status in ("FILLED", "TRIGGERED", "FINISHED")
                       or got > 0):
            return px, got
        actual = str(getattr(o, "actual_order_id", "") or "")
        if not actual:
            return 0.0, 0.0
        q_fn = getattr(self.ex, "query_order", None)
        if q_fn is None:
            return 0.0, 0.0
        try:
            real = await q_fn(order_id=actual)
        except Exception as e:                               # noqa: BLE001
            logger.warning("[对账] 查条件单触发的真实订单 %s 失败：%s", actual, e)
            return 0.0, 0.0
        if real is None:
            return 0.0, 0.0
        return (float(getattr(real, "avg_price", 0.0) or 0.0),
                abs(float(getattr(real, "executed_qty", 0.0) or 0.0)))

    # ------------------------------------------------------------------
    # 成交回报（P0-b，2026-12-04）
    # ------------------------------------------------------------------
    def on_exchange_stream_gap(self, detail: str = "") -> None:
        """推流断开 → 强制全量对账。

        ★ 为什么必须一断就标记（P0-c，2026-12-04）：
          `account/stream.py:189` 自己写着「断线期间的
          `ORDER_TRADE_UPDATE` **不会补发**」—— 也就是说那一段真实发生过
          的成交，我们**永久缺一块**。不强制对账的话，账面会一直停在
          断开前的样子，而界面看起来完全正常（这正是本项目反复出现的
          「沉默的失效」）。

          与 `_force_reconcile_now` 共用同一个旗子：语义就是
          「别等 5 分钟周期，下一拍就对账」。
        """
        self._force_reconcile_now = True
        logger.warning("[成交回报] 推流断开（%s）→ 已标记强制全量对账："
                       "断线期间的成交不会补发", detail or "无详情")
        try:
            self.db.log_risk("stream_gap_force_reconcile",
                             (detail or "")[:200])
        except Exception:                                    # noqa: BLE001
            pass

    # ------------------------------------------------ 订单事实缓存（T211 第二步）

    def _order_truth_note(self, cid: str, status: str, cum_qty: float,
                          px: float, ts: int = 0) -> None:
        """记下交易所对这张单的**最终说法**（推流来源，秒级）。

        ★ T211 第二步的实质：订单状态以前只有一条路能知道 ——
          5 分钟一次的 `_sync_working_orders` / 逐张 REST 查单。
          用户改单、我方单被撤，本地视图最长 5 分钟不收敛；
          而这段时间里状态机会继续按「它还挂着」判断，
          甚至用 K 线推断出一次并不存在的成交（`fill_bar_ts` 的老坑）。

        ★ 只记账、不动作：这个方法在推流的协程里被调用，
          不许改 `self.pos` / 状态机 —— 单一写入者原则，见
          `on_exchange_order_update` 的说明。
        """
        cid = str(cid or "")
        if not cid:
            return
        try:
            cache = getattr(self, "_order_truth", None)
            if cache is None:
                cache = self._order_truth = {}
            cache[cid] = {
                "status": str(status or "").upper(),
                "cum_qty": float(cum_qty or 0.0),
                "px": float(px or 0.0),
                "ts": int(ts or 0) or int(time.time() * 1000),
                "seen_ms": int(time.time() * 1000),
            }
            if len(cache) > 400:        # 兜底：只留最近的一批
                for _k in sorted(cache, key=lambda k: cache[k]["seen_ms"])[:-300]:
                    cache.pop(_k, None)
        except Exception as e:                               # noqa: BLE001
            # ★ 这里曾在 debug 级吞掉一个 NameError（`_now_ms` 是 mirror 的，
            #   不是引擎的），于是「记事实」整个静默失效、测试全绿而我以为接线了。
            #   记事实失败不能影响交易，但**必须看得见**。
            logger.warning("[挂单] 记订单事实失败（不影响交易）：%s", e)

    def _order_truth_status(self, cid: str):
        """读订单事实缓存 → `(状态, 已成交量, 已过去毫秒)`。

        读不到返回 `("", 0.0, -1)`：调用方据此退回 REST 查单。
        注意空状态必须和「拿到空状态」区分开 —— 后者不存在（写入时已过滤）。
        """
        try:
            cache = getattr(self, "_order_truth", None) or {}
            row = cache.get(str(cid or ""))
            if not row:
                return "", 0.0, -1
            age = max(0, int(time.time() * 1000) - int(row.get("seen_ms") or 0))
            return (str(row.get("status") or "").upper(),
                    float(row.get("cum_qty") or 0.0), age)
        except Exception:                                    # noqa: BLE001
            return "", 0.0, -1

    def on_exchange_order_update(self, msg) -> None:
        """把一条 `ORDER_TRADE_UPDATE` 接进账本。**同步、绝不抛**。

        调用方是 account 服务（`on_stream_message`），它跑在自己的协程里，
        所以这里只是「解析 + 解析出一个待办」，真正的记账交给下一拍
        `_apply_pending_fills()` —— 原因见下。

        为什么不在这个回调里直接记账：
          `_settle_close()` 会写库、改 `self.pos`，而本回调可能在
          asyncio 的另一个任务栈里被调用。跨栈改共享状态是竞态的来源。
          所以这里只做**纯粹的解析**并塞进一个列表，由决策循环
          在自己的线程里消费 —— 单一写入者，和整个引擎一致。

        `_closing_now` 之类标志**不需要**：批次消费天然串行。
        """
        try:
            d = msg or {}
            o = d.get("o") or {}
            if not o:
                return
            # ★★ T211 第二步：**先**把交易所对这张单的最终说法记下来，再做别的。
            #
            #   放在所有 early-return **之前**是刻意的：
            #   · `x != "TRADE"` 的报文（NEW/CANCELED/EXPIRED/AMENDED）
            #     以前直接丢弃 → 用户改单、我方单被撤，本地最长 5 分钟不知道；
            #   · 非我方单（用户手单）以前也直接丢弃 → 引擎对账户挂单瞎着。
            #   而"这张单现在什么状态"本来就是交易所的事实，
            #   记下来不花钱、不改状态、不影响任何决策路径 ——
            #   它只是让后面的判断有事实可读（T211 的立场：事实在镜像，
            #   内存只是缓存；缓存要么新鲜，要么承认自己不知道）。
            try:
                self._order_truth_note(
                    str(o.get("c") or o.get("C") or ""),
                    str(o.get("X") or ""),
                    float(o.get("z") or 0.0),
                    float(o.get("ap") or o.get("L") or 0.0),
                    int(d.get("E") or d.get("T") or 0))
            except Exception as e:                        # noqa: BLE001
                logger.warning("[挂单] 订单事实记录异常（不影响交易）：%s", e)
            if str(o.get("x") or "").upper() != "TRADE":
                return                      # 只处理「成交」执行类型
            fill_qty = float(o.get("l") or 0.0)
            if fill_qty <= 0:
                return
            cid = str(o.get("c") or "")
            # 只收自己的单。外来的（用户手单）由对账的接管逻辑处理，
            # 那条路径要判来源、要记 origin，不能在这里抢跑。
            if not self._is_ours(cid) and cid != self._system_stop_cid():
                return
            side = str(o.get("S") or "").upper()
            status = str(o.get("X") or "").upper()
            fill_px = float(o.get("L") or 0.0) or float(o.get("ap") or 0.0)
            cum_qty = float(o.get("z") or 0.0)
            fees = 0.0
            for k in ("n",):                # 手续费（可能是 None）
                try:
                    fees = abs(float(o.get(k) or 0.0))
                except (TypeError, ValueError):
                    fees = 0.0
            lst = getattr(self, "_pending_fills", None)
            if lst is None:
                lst = self._pending_fills = []
            lst.append({
                "cid": cid, "side": side, "status": status,
                "qty": fill_qty, "cum_qty": cum_qty,
                "px": fill_px, "fee": fees,
                "reduce_only": bool(o.get("R")),
                "ts": int(d.get("T") or d.get("E") or 0),
            })
            if len(lst) > 200:              # 兜底：不会无限长
                del lst[:-200]
            logger.info("[成交回报] 收到 %s %s %s @ %s（status=%s，待记账）",
                        side, fill_qty, cid[:24], fill_px, status or "-")
        except Exception as e:                               # noqa: BLE001
            # 推送解析失败绝不许影响交易主流程
            logger.warning("[成交回报] 解析失败（忽略这一条）：%s", e)

    def _system_stop_cid(self) -> str:
        """当前登记的策略仓地板单 client_id（没有就空串）。"""
        try:
            st = self._system_stop_state()
            return str(st.get("cid") or "")
        except Exception:                                    # noqa: BLE001
            return ""

    def _apply_pending_fills(self) -> int:
        """把累积的成交回报落账。返回记了几笔。

        ★ 只处理「我们还没记过」的平仓成交 —— 判据见 `_pos_open_for`：
          引擎自己 `_close()` 成功后会清空 `self.pos`，那笔成交随后也会
          从推流回来一次；此时 `self.pos` 已空，这里就不动它，避免双重记账。
        """
        lst = list(getattr(self, "_pending_fills", None) or [])
        if not lst:
            return 0
        self._pending_fills = []
        n = 0
        for f in lst:
            try:
                if self._apply_one_fill(f):
                    n += 1
            except Exception as e:                           # noqa: BLE001
                logger.error("[成交回报] 记账失败 cid=%s：%s", f.get("cid"), e,
                             exc_info=True)
                try:
                    self.db.log_risk(
                        "fill_booking_failed",
                        "cid=%s qty=%s px=%s: %s"
                        % (f.get("cid"), f.get("qty"), f.get("px"),
                           str(e)[:160]))
                except Exception:                            # noqa: BLE001
                    pass
        return n

    def _apply_one_fill(self, f: dict) -> bool:
        """单笔成交落账。返回是否真的记了一笔。"""
        p = self.pos
        if not p:
            # 引擎账上已空：要么这笔早就记过（`_close` 之后清了 pos），
            # 要么这是接管仓/外来单的事，不归这里管。
            return False
        pos_side = str(p.get("side") or "").lower()
        fill_side = str(f.get("side") or "").lower()          # BUY / SELL
        # 平仓方向：多仓靠 SELL 平，空仓靠 BUY 平
        is_close_dir = ((pos_side == "long" and fill_side == "sell")
                        or (pos_side == "short" and fill_side == "buy"))
        if not is_close_dir:
            return False                                     # 开仓成交，无需记账
        px = float(f.get("px") or 0.0)
        if px <= 0:
            logger.warning("[成交回报] 平仓成交没有价格（cid=%s），跳过记账，"
                           "交给对账", f.get("cid"))
            self._force_reconcile_now = True
            return False
        qty = abs(float(f.get("qty") or 0.0))
        pos_qty = abs(float(p.get("qty") or 0.0))
        if qty <= 0 or pos_qty <= 0:
            return False
        take = min(qty, pos_qty)
        partial = take < pos_qty - 1e-12
        logger.warning(
            "[成交回报] ★ 平仓成交未被记账，现在补记：%s %.6f @ %.2f"
            "（持仓 %.6f，%s）", pos_side, take, px, pos_qty,
            "部分平仓" if partial else "全平")
        g, fee, net = self._settle_close(
            p, take, px, float(f.get("fee") or 0.0),
            "成交回报补记（推流 ORDER_TRADE_UPDATE）",
            exit_ts=int(f.get("ts") or 0))
        # 维护内存持仓（与 `_close()` 同口径：扣量、空了就清）
        if partial:
            p["qty"] = pos_qty - take
        else:
            self.pos = None
        try:
            self.db.log_risk(
                "fill_booked_from_stream",
                "%s %.6f @ %.2f 净 %.4f（%s）"
                % (pos_side, take, px, net,
                   "部分" if partial else "全平"))
        except Exception:                                    # noqa: BLE001
            pass
        # 钱真的动了 → 必须推到手机
        self._push("成交回报补记（原本会漏）",
                   "%s %.6f @ %.2f\n毛 %.4f / 费 %.4f / 净 %.4f\n"
                   "这笔若不补记，就只会被对账兜底发现（12-04 那次因此硬停）"
                   % (pos_side, take, px, g, fee, net))
        return True

    def _push(self, title: str, body: str, key: str = "",
              min_gap_s: int = 0) -> None:
        """往飞书推一条**给人看的**事件。绝不抛、绝不阻塞主流程。

        ★ 为什么需要它（2026-11-25）：全仓唯一的 notify 调用在
          `guard._event(alert=True)` 里，也就是**只有硬停/对账不一致**
          才会推飞书。开仓成交、平仓、拒单这些「钱真的动了」的时刻
          一律只进本地库 —— 人在手机上看不到，只能事后翻库才知道。
          用户的原话是「干等也不是事」，根子在这。

        两条纪律：
          1. **通知不能反过来搞崩交易**。`feishu_notifier()` 返回的
             `_send(title, body)` 会走 urllib、可能超时/抛异常；
             一个超时不该让止损这一轮跑不掉（engine.py:1336-1357
             记着同一条教训，那次是少传参数直接抛）。
          2. **节流按 key，不按条数**。`-2019 保证金不足` 那种每 5 分钟
             一轮的死循环，如果每轮都推，群里三小时就是 36 条同样的消息，
             人就会把整个通知频道静音 —— 那时候真出事也没人看。

        Args:
            title: 一句话标题（飞书消息第一行）。
            body: 明细。
            key: 节流键。空 = 不节流（开仓/平仓这种必须每次都看到）。
            min_gap_s: 同 key 的最小间隔秒数。
        """
        try:
            if key and int(min_gap_s) > 0:
                now = time.time()
                _last = getattr(self, "_push_last", None)
                if _last is None:
                    _last = self._push_last = {}
                if now - float(_last.get(key) or 0.0) < float(min_gap_s):
                    return
                _last[key] = now
                # 键会无限增长：清掉早已过期的（几百个键的量级，不必精致）
                if len(_last) > 256:
                    _cut = now - float(min_gap_s) * 4
                    self._push_last = {k: v for k, v in _last.items()
                                       if float(v or 0.0) >= _cut}
            g = getattr(self, "guard", None)
            fn = getattr(g, "notify", None) if g is not None else None
            if not callable(fn):
                return          # 没配 webhook：静默跳过，不是错误
            fn(title, body)
        except Exception as e:                               # noqa: BLE001
            # 只记日志，而且**不记 risk 事件**：通知失败本身不是交易风险，
            # 落进 risk_events 只会污染"最近出过什么事"这个视图。
            logger.warning("[通知] 推送失败（不影响交易）：%s", e)

    async def _maintain_adopted_protection(self, price: float) -> None:
        """接管仓的交易所侧保护单维护入口（幂等，失败只记日志不抛）。

        ★★ 2026-11-30 用户裁决 C 之后，这个方法的语义**反转**了：
          以前是「确保交易所侧**有**一张保护单」，现在是「确保**没有**系统挂的
          保护单」——接管人工仓的止损归用户自己管，系统只接管止盈。
          具体只撤不挂，见 `_sync_adopted_stop_order`。

        ★ 2026-11-25 的原设计理由仍然有效（只是不再由系统执行）：
          「我们做的是抄底行为，可能在 10 分钟内发生超级大波动」——
          所以用户自己的止损必须在接管那一刻之前就已经在交易所侧挂好；
          没挂就没有保护，系统只会喊（`adopted_no_stop`），不再代劳。

        ★ 为什么保留这个具名入口：`_reconcile_positions`（接管落地那一瞬）与
          `_step`（每 3 秒）都要调用它，抽成名字之后「接管仓的保护单状态
          每 tick 被处理一次」这条意图能被测试和变异直接盯住。
        """
        pos, _slot = self._adopted_slot()
        if not pos:
            return
        try:
            await self._sync_adopted_stop_order(pos, price)
        except Exception as e:                       # noqa: BLE001
            logger.error("[接管] 保护单维护失败（下一 tick 重试）：%s", e)

    def _stop_fail_once(self, kind: str, detail: str, tag: str = "") -> None:
        """保护单（地板单/接管止损）挂失败时**退避记录**，不要每 tick 一条。

        ★ 为什么必须退避（2026-11-25 生产实录，这是真实教训）：
          币安把条件单迁到 Algo 端点后，旧端点每 tick 都返回 -4120。
          失败分支里「清空本地记录 → 下一轮重试」看着无害，实际是
          **每 3 秒重试一次、每次都写一条 risk_events**：
          1 小时内 `adopted_stop_order_failed` 写了 **1725 条**，
          「最近出过什么事」这个视图被彻底淹没 —— 真出事时看不见。

          所以：失败**必须**仍然重试（保护不能没有），但**记录**退避：
          同一个 kind + 同一段错误文本，10 分钟只写一条，
          并且把"已经连续失败多少次"写进去 —— 次数本身就是信号。
        """
        key = "%s|%s" % (kind, str(detail)[:80])
        now = time.time()
        st = getattr(self, "_stop_fail_last", None)
        if st is None:
            st = self._stop_fail_last = {}
        last, n = st.get(key, (0.0, 0))
        st[key] = (now, n + 1)
        if len(st) > 64:                       # 键不会很多，随手清一下
            for k in sorted(st, key=lambda x: st[x][0])[:32]:
                st.pop(k, None)
        if now - float(last) < 600:
            return                             # 10 分钟内已经记过同一条
        try:
            self.db.log_risk(
                kind, "%s%s（已连续失败 %d 次）"
                % ((tag + "：") if tag else "", str(detail)[:180], n + 1))
        except Exception:                      # noqa: BLE001
            pass

    async def _sync_adopted_stop_order(self, pos, price: float) -> None:
        """接管仓的交易所侧止损单：**只撤不挂**（2026-11-30 用户裁决 C）。

        用户原话：「我希望系统对我的手工单，止损不要动我的，我自己管理，
        止盈你来接管」。所以这个函数现在的全部职责是两件事：

          1. 把内存里可能存在的**系统侧**止损清零（重启会从状态快照读回来）；
          2. 把系统以前挂过的那张单撤掉（含部署前的遗留单，见
             `_sweep_leftover_adopted_stop`）。

        ★ 它**永远不挂单**。历史上它做过"撤旧挂新"（A1，2026-11-25），
          那条尾段已在同一次裁决里删除。之前它是**不可达死代码**：
          清零之后 stop 恒为 0，必然在前面 return，所以"零下单"只是
          恰好没被执行到，而不是被结构保证。现在结构上就没有挂单路径了。

        ★ 只对实盘生效：纸面执行器的挂单要靠 `on_bar_5m` 才会触发，
          而人工仓这条链根本不走 `on_bar_5m` —— "看起来有交易所保护、
          其实没有"比不挂更危险。撤单同理：纸面没有真实挂单可撤。

        ★ `price` 现在不参与判断，保留签名是为了与调用点
          （`_maintain_adopted_protection(price)`）一致，也留给将来。
        """
        if str(getattr(self.ex, "name", "") or "") != "live":
            return

        if not pos:
            await self._cancel_adopted_stop_order("已无人工仓")
            return

        stop = float(pos.get("stop") or 0.0)
        # ★★ 2026-11-30 用户裁决 C：接管仓的止损**归用户自己管**，
        #    系统不再派生、不再挂单、不再维护。这个函数现在的唯一职责
        #    就是「把系统以前挂过的那张单撤掉」，所以先把系统侧止损清零。
        #
        #    ★ 为什么必须在这里清，而不是只靠对账时不再派生：
        #      重启会从状态快照把旧版本派生的 stop 读回来（实测 58622.774），
        #      于是 stop>0 → 这个函数见 stop>0 又重新挂单 →
        #      `position_guard` 的 `_no_stop` 分流也不再触发。
        #      裁决会在每次重启后被静默推翻一次。清零是唯一可靠的位置。
        if stop > 0:
            pos["stop"] = 0.0
            logger.warning(
                "[接管] 裁决 C：清零接管仓的系统侧止损 %.4f"
                "（止损归你自己在交易所侧管理，系统不再挂也不再维护）", stop)
            try:
                self.db.log_risk(
                    "adopted_no_stop",
                    "裁决 C 清零系统侧止损 %.4f；止损由用户管理" % stop)
            except Exception:
                pass
            stop = 0.0
        qty = abs(float(pos.get("qty") or 0.0))
        entry = float(pos.get("entry") or 0.0)
        if stop <= 0 or qty <= 0:
            # ★★ 裁决 C 的收尾（2026-11-30）：清理**部署前**遗留的系统止损单。
            #
            #   为什么非清不可：`_persist_adopted_stop()` 明确「止损变动不落库」，
            #   `_adopted_stop` 只在内存 → 进程重启后它是空的，而裁决 C 又不许
            #   认领那张单（认领逻辑已随尾段删除）。于是交易所上那张按**旧派生
            #   止损价**挂的 reduceOnly 单会一直留着，并按系统口径把用户的仓
            #   平掉 —— 那正是裁决 C 要禁止的事。
            #
            #   每进程只做一次（`_adopted_stop_swept`），不增加稳态开销。
            if not getattr(self, "_adopted_stop_swept", False):
                self._adopted_stop_swept = True
                await self._sweep_leftover_adopted_stop(pos)
            await self._cancel_adopted_stop_order(
                "停止位或手数无效（stop=%.4f qty=%.6f）" % (stop, qty))
            return


    async def _manage(self, price, bars_by_iv) -> bool:
        p = self.pos
        # 缓存一份，供 `_maintain_system_protection()` 里「止损被穿过 →
        # 立即平仓」那条路径构造决策日志用（它跑在 3 秒循环里，自己没有 bar）。
        self._last_bars_by_iv = bars_by_iv
        bar = bars_by_iv[3000][-1] if bars_by_iv.get(3000) else None
        if not bar:
            return False
        p["bars"] += 1
        direction = 1 if p["side"] == "long" else -1
        hi, lo = bar.high, bar.low
        p["best"] = max(p["best"], hi) if direction > 0 else min(p["best"], lo)

        stop, target = p["stop"], p["target"]
        hit_stop = lo <= stop if direction > 0 else hi >= stop
        hit_tp = hi >= target if direction > 0 else lo <= target

        # 保本/移动止损
        r_dist = abs(p["entry"] - p["stop"])
        profit = (p["best"] - p["entry"]) * direction
        if r_dist > 0:
            if profit >= self.tcfg.trail_after_r * r_dist:
                trail = p["best"] - direction * 0.5 * r_dist
                p["stop"] = max(stop, trail) if direction > 0 else min(stop, trail)
            elif profit >= self.tcfg.breakeven_r * r_dist:
                p["stop"] = max(stop, p["entry"]) if direction > 0 else min(stop, p["entry"])

        # 先判止损（保守），再判目标
        if hit_stop:
            return await self._close("止损 %.1f" % p["stop"], p["stop"], price, bars_by_iv)
        # ★ 5m 单根顺向振幅止盈（2026-11-30 用户口径）：系统仓同样要接。
        #   放在止损之后、目标之前 —— 止损是硬保护，振幅止盈是抢时间，
        #   两者同根同时成立时以止损为准（保守）。
        from .position_guard import surge_tp as _pg_surge_tp
        # 门槛由 `surge_tp` 内部走唯一解析器 `policy.surge_amplitude_pts`；
        # 这里把 tcfg 原样传进去即可（`surge_tp` 自己处理 None）。
        #
        # ★★ 2026-12-13（用户裁决）：多针吞没（MPIN）**豁免公共止盈**。
        #   必须是按 kind 查，不能按方向 ——app/plan 里按方向判豁免会静默生效
        #   且不报错（见 pending_plan.py:2871 记过的那次事故）。
        #   实测：600 点尖峰止盈会把 t 从 1.98 打到 1.15，因为它的右尾很肥
        #   （MFE 中位 2068 点，600 点只有中位止损 0.150% 的 4.5 倍）。
        from .policy import is_public_tp_exempt as _tp_exempt
        _amp = None if _tp_exempt(p.get("kind")) else _pg_surge_tp(
            getattr(self, "feed", None), p["side"], p["entry"],
            getattr(self, "tcfg", None))
        if _amp is not None:
            return await self._close(
                "5m 单根顺向振幅 %.0f 点 → 立即止盈（不等收盘）" % _amp,
                price, price, bars_by_iv)
        if hit_tp:
            return await self._close("止盈 %.1f" % p["target"], p["target"], price, bars_by_iv)
        hold_limit = p.get("max_hold_bars") or self.tcfg.max_hold_bars
        if p["bars"] >= hold_limit:
            return await self._close("超时 %d 根 3s 未达目标（上限 %d，按波动反推）"
                                     % (p["bars"], hold_limit), price, price, bars_by_iv)
        # ★ ERM-B（2026-11-27 上线）：预期现实管理 · 三次警惕。
        #   参数来自回测：MFE 激活 1.0R、站回窗口 N=1（0.8R 已证伪）。
        #   放在止损/止盈/超时之后：那三个是硬规则，优先级更高。
        #
        # ★★ 2026-12-15 用户裁决（方案 A）：**系统仓**的 ERM 保护位也按 kind 豁免。
        #
        #   用户口径：「新策略止盈时只能用它自己的专属出场」。
        #
        #   这一处是这条裁决的**最后一处缺口**：接管仓路径（engine.py:7810）上一轮
        #   已经补上同构的守卫，而系统仓路径一直是裸的 —— 于是 chan_pb / MPIN 这类
        #   由 thesis 管、却仍会经由 `_manage` 被管的仓，依旧被公共保护位替它们
        #   自己的专属出场做了决定（不报错、不告警，只是右尾被砍掉）。
        #
        #   ★ 复用同一个 `_tp_exempt`（本函数 16580 行已
        #     `from .policy import is_public_tp_exempt as _tp_exempt`，同一作用域直接可用），
        #     **不新开第二个判定函数** —— 两份判定必然漂移，本仓库已经因为
        #     「同一件事两个来源」出过事故（policy.py 开头第 3 条）。
        #     至此 surge_tp / trail_tp / ERM 保护位**全部**走
        #     `policy.is_public_tp_exempt` 同一个入口。
        #
        #   ★ 短路顺序是刻意的：**先查 kind**（便宜、纯内存），再跑 ERM 计算
        #     （要读 best、算 R 长度、命中时还要打日志）—— 与上面振幅止盈那处同形。
        #     查不到 kind（真·人工单 / 未归因）→ 不豁免 → 行为与裁决前**完全一致**。
        #
        #   ⚠ 这里是**系统仓**，持仓是 dict `p`，所以用 `p.get("kind")`；
        #     接管仓那条路径传的是槽 `pos`，才用 `_slot_kind(pos)` —— 两种形状，
        #     不要互相套用（套错了就是静默的「豁免永远不生效」）。
        if (not _tp_exempt(p.get("kind"))
                and await self._erm_protect_should_exit(p, bars_by_iv, price)):
            return await self._close(
                p.get("_erm_reason") or expectation.PROTECT_REASON,
                price, price, bars_by_iv)
        return False

    async def _erm_protect_should_exit(self, p: dict, bars_by_iv,
                                       price: float) -> bool:
        """预期现实管理 · **价位型**保护位是否需要全平。系统仓与接管仓共用。

        ★ 为什么单独抽一个方法，而不是写在 `_manage` / `_step_adopted_exit` 里：
          用户定案「别管人工仓还是系统仓，对预期的管理都要一样」。
          两处各写一遍必然漂移——这正是本项目反复踩的坑
          （同一个判定两个来源，然后其中一个忘了改）。
          所以判定只此一处。

        ★★ 2026-11-29 重定义：确认型 → 价位型（用户选 B / 方式一 / 1.5R）
        ------------------------------------------------------------------
          旧实现（`_erm_3warn_should_exit`）要求①②③三项警惕齐备才出场，
          而 ② 是「收盘回到入场价」、③ 是「穿过结构边界」——
          这两项成立时价格**已经在成本或更差**，再叠加市价滑点，
          成交价必然落在成本下方。1210 笔 / 120 天实测只触发 6 次、
          3 好 3 坏，等于噪声。这不是阈值问题，是**结构问题**。

          新实现：浮盈到 `TRAIL_ACTIVATE_R`(1.5R) 后，把出场价定在
          「极值 ∓ TRAIL_GIVEBACK_R×R」，价格碰到就走。
          激活瞬间保护位 ≈ 入场 + 1.0R，**结构上不可能由盈转亏**。

          ⚠ 方式一 = 轮询到价后**市价**平，成交会比保护位差一点
            （方式二是把保护位变成交易所侧止损单，成交更准，但要处理
            R 锚点，留待观察日志后再升级）。所以这里把「理论保护位」
            和「实际成交价」都打进日志，方便日后核对折扣。

        ★ 状态跟着持仓对象走（`p["_erm_protect"]` / `p["stop0"]`）：
          · `p["stop0"]` 是**原始止损**，R 的长度只由它决定。
            绝不能用 `p["stop"]` —— 那个可能在别处被抬高过，
            用它算 R 会让 R 变小、MFE 的 R 值放大，激活判断失真。
          · `p["_erm_protect"]` 只朝有利方向移动（棘轮），
            重启后丢失等于重新从当前极值起算 —— 只会**推迟**出场，
            不会提前误杀，可以接受。

        返回 True = 碰到保护位，调用方应立即全平。
        """
        try:
            side = p.get("side") or ""
            entry = float(p.get("entry") or 0.0)
            # ★ R 的锚点：优先用原始止损 stop0；没有才退回 stop。
            #   一旦某个版本开始写 stop0，就再也不会被「抬高后的 stop」污染。
            stop0 = float(p.get("stop0") or p.get("stop") or 0.0)
            if entry <= 0 or stop0 <= 0 or abs(entry - stop0) <= 0:
                return False
            p.setdefault("stop0", stop0)      # 第一次判定时把锚点钉住

            r_dist = abs(entry - stop0)
            best = float(p.get("best") or entry)
            d = 1 if str(side).lower() == "long" else -1
            p["_erm_mfe_r"] = (best - entry) * d / r_dist

            lvl = expectation.protect_level(
                side, entry, stop0, best, ratchet=p.get("_erm_protect"))
            if lvl is None:
                return False                  # 还没到激活线
            p["_erm_protect"] = lvl

            if expectation.protect_hit(side, lvl, price):
                logger.warning(
                    "[ERM] 保护位被触及 → 全平：%s %s %.6f 入场 %.2f "
                    "保护位 %.2f 现价 %.2f（MFE %.2fR）",
                    side, self.tcfg.symbol, float(p.get("qty") or 0.0),
                    entry, lvl, float(price), p["_erm_mfe_r"])
                # 把结论留在持仓对象上，调用方的平仓原因串要用它
                p["_erm_reason"] = ("%s（保护位 %.2f，MFE 曾达 %.2fR）"
                                    % (expectation.PROTECT_REASON, lvl,
                                       p["_erm_mfe_r"]))
                return True
            return False
        except Exception:
            # 预期现实管理是"额外的保护"，它自己出错绝不能阻断止损/止盈。
            logger.error("[ERM] 保护位判定异常（本轮不出场）", exc_info=True)
            return False

    def _clear_stale_close_fail_streak(self, why: str = "") -> None:
        """没有仓位时，把「平仓连续失败」计数清零（2026-12-07，死锁修复）。

        ## 这是一个把系统永久锁死的死锁

        2026-12-07 17:00 生产实况：guard_state.close_fail_streak = 5，
        而 close_fail_limit = 5 —— 于是 Guard 每轮都写
        「止损通道失效：平仓已连续失败 5 次，仓位保护不住，禁止开新仓」。
        同一根 K 上引擎明明产出了计划，被这条闸挡掉（pending_blocked_by_guard）。

        可那 5 次失败是 15:41-15:42 的 -2022（交易所说「没有仓位可减」），
        之后再没有任何一次平仓失败。计数却永远停在 5，因为**归零只有一条路**：
        平仓成功（_close 成功分支）。而现在没有仓 → 永远不会平仓 →
        永远不平仓成功 → 计数永远 5 → 永远禁止开新仓 → 永远没有仓。

            streak=5 → 禁止开新仓 → 没有仓位 → 没有平仓机会 → streak 永远 5

        重启也救不了：_restore_close_fail_count() 每次启动都把 5 从库里
        **采纳**回来（那个方法本身是对的，它防的是「引擎以为自己清白」）。
        所以每次重启反而重新触发一次这条闸 —— 本轮两次部署各触发一次。

        ## 判据为什么是「有没有仓」

        这个计数器的语义是「**我们平不掉手上的仓**」。没有仓的时候，
        这句话没有指称对象 —— 它不是「通道正常」，而是「无从判断」。
        把「无从判断」当成「通道失效」并永久禁止交易，是用一个沉默的锁
        代替一次本该发生的平仓。

        反过来，只要还有仓（系统仓或接管的人工仓），这条闸**一律不动**：
        那正是它该拦的时候。

        ## 为什么必须在 tick 里查，而不只在启动时查

        生产的实际收场是**人工把仓平掉的**（用户自己操作），
        所以 _close() 从来没有跑过成功分支 —— 引擎侧一次归零的机会都没有。
        只在启动时清，等于要求「每次人工平仓后都要重启」，那不是可行的运维约定。
        """
        streak = int(getattr(self, "_close_fail_count", 0) or 0)
        if streak <= 0:
            return
        if self.pos is not None or self.adopted_pos is not None:
            # 还有仓 → 这条闸该拦就拦，绝不替它开脱。
            return
        self._close_fail_count = 0
        self._sync_close_fail_streak()
        logger.warning("平仓连续失败计数已清零（%s）：当前没有仓位，可平仓对象不存在 —— 原计数 %d 次，若仍有仓位请立即人工核查",
                       why or "无仓", streak)
        try:
            self.db.log_risk(
                "close_fail_streak_cleared",
                "原计数 %d 次（%s）：没有仓位可平，计数不再有指称对象，据此解除「禁止开新仓」" % (streak, why or "无仓"))
        except Exception:
            pass

    def _sync_close_fail_streak(self) -> None:
        """把平仓失败次数同步给 Guard（第 116 轮）。

        方向和主流相反：这条闸的【触发在引擎、判定在 Guard】。
        因为「该不该继续开新仓」是风控判断，而风控判断的唯一出口是 Guard——
        留在引擎里，看板只是个数字，没有任何东西会因为它停下来。
        """
        if self.guard is not None:
            self.guard.close_fail_streak_changed(
                int(getattr(self, "_close_fail_count", 0) or 0))

    async def _close(self, reason: str, exit_px: float, price: float, bars_by_iv) -> bool:
        p = self.pos
        # 退避闸放在 _close 入口，所有平仓路径（止损/止盈/超时/趋势出场/熔断）都受它约束。
        # 上限 300s：止损不能停，但也不需要 3 秒一次地把自己打到封禁。
        now_gate = int(time.time() * 1000)
        if now_gate < getattr(self, "_close_retry_ts", 0):
            return False
        direction = 1 if p["side"] == "long" else -1
        order_side = "sell" if p["side"] == "long" else "buy"
        # 用市价平（纸面=当前价，滑点在执行器里扣）；exit_px 只用于归因。
        #
        # 把开仓时接管的零头一起卖掉：那部分是上几笔 step 取整留下的残留，
        # 不卖的话会一直堆在账上（每笔约 0.68U），既不参与策略、跌的时候又跟着跌。
        # 执行器会再按 step 向下取整，所以这里多给一点是安全的，不会超卖。
        # p.get("dust") 在开仓时已保证 0 < dust < step，用户自己的币不会被带进来。
        sell_qty = p["qty"] + float(p.get("dust") or 0.0)
        # ★ 平仓【抛异常】必须和【返回失败】一样计入 (第 124 轮)。
        #
        # market_order() 有两条失败路径：
        #   1. 返回 FillResult(ok=False)  -> 下面 if not fill.ok 会计数
        #   2. 抛异常                      -> 原本直接冒泡出去，计数【一次都不加】
        #
        # 第 2 条怎么发生的：market_order 的 try 只包住了下单那【一句】，
        # 而它前面的 spec() 和 equity() 都在 try 外面，两者内部走 _req，
        # 而 _req 把所有网络失败/HTTP 非 200 统一转成 SpotError 抛出。
        # 于是异常会冒泡出 market_order -> _close(不捕获) -> _step_trend(不捕获)
        # -> _on_bar 捕获 -> 只记一条 engine_error。
        #
        # 后果：_close_fail_count 永远是 0，第 116 轮那条
        # 「平仓连续失败 5 次 -> 停止开新仓」的闸【永远到不了 5】。
        #
        # 而 equity() 是每次平仓【必经】的一次 HTTP 请求（要按账上持币量
        # 截断卖出量）。交易所 API 最容易超时的时刻正是行情剧烈波动的时候——
        # 也就是最需要止损的时候。所以这条路径不是边角，是主路径。
        #
        # 真实事故形态：行情暴动 -> equity() 超时 -> 平仓抛异常 ->
        # 计数器不动 -> 闸不触发 -> 系统一边报 engine_error 一边继续开新仓。
        try:
            fill = await self.ex.market_order(
                order_side, sell_qty, reason="平仓 " + reason,
                reduce_only=True,
                client_id=_close_client_id(
                    "close", "%s|%d" % (reason, int(time.time() * 1000))))
        except Exception as e:
            # 兜住它而不是让它冒泡：冒泡的后果是"整个决策步骤中断"，
            # 而止损是急事——这一轮卖不出去，下一轮必须接着试。
            # 所以这里的行为要和 fill.ok=False 完全一致：计数、退避、再试。
            #
            # ★★ 2026-12-07（死锁修复）：-2022 是**唯一的例外**。
            #   「ReduceOnly Order is rejected」的含义只有一个：
            #   **这个仓已经不存在了**（被人工平掉/已爆仓/已成交）。
            #   把它算进「我们平不掉仓」的连续失败里，是在给一个不存在的
            #   仓位记失败账 —— 而那笔账最终会把系统永久锁死：
            #       streak 到 5 → 禁止开新仓 → 没有仓 → 永远没有平仓成功
            #       → 永远清不掉 → 永远禁止开新仓。
            #   生产实况（2026-12-07）：15:41-15:42 连续 5 次 -2022 把计数推到 5，
            #   之后两小时系统明明有信号（17:00 / 17:15 都产出了计划）却一单不发。
            #   ★ 只对 -2022 开这个口子：其它任何失败（超时/5xx/拒单）
            #     都必须照旧计数 —— 那才是真正的「止损通道失效」。
            if _is_reduce_only_rejected(e):
                if await self._reconcile_after_reduce_only("平仓", e):
                    # 交易所说没有仓，对账也确认没有 → 这不是失败，是「已经平了」。
                    self._close_fail_count = 0
                    self._close_retry_ts = 0
                    self._sync_close_fail_streak()
                    logger.warning("平仓遇 -2022（交易所已无仓位）→ 不计数、立即收口")
                    return True
            now_ms = int(time.time() * 1000)
            self._close_fail_count = int(getattr(self, "_close_fail_count", 0)) + 1
            delay_s = min(3 * (2 ** (self._close_fail_count - 1)), 300)
            self._close_retry_ts = now_ms + delay_s * 1000
            self.db.log_risk(
                "close_failed",
                "%s｜连续第 %d 次（异常路径），%.0f 秒后再试"
                % (str(e)[:180], self._close_fail_count, delay_s))
            logger.error("平仓抛异常（连续第 %d 次）：%s，%.0f 秒后再试",
                         self._close_fail_count, e, delay_s)
            self._sync_close_fail_streak()
            return False
        now_ms = int(time.time() * 1000)
        self.db.log_order({"ts": now_ms, "client_id": "AI-CLOSE-%d" % now_ms,
                           "symbol": self.tcfg.symbol, "side": order_side, "type": "MARKET",
                           "qty": p["qty"], "price": fill.price, "reduce_only": 1,
                           "status": fill.status, "exchange_id": fill.order_id,
                           "reason": reason[:200]})
        if not fill.ok:
            # ★★ 2026-12-07（死锁修复）：-2022 不计数，理由见上面异常路径的长注释。
            #   这一支是**返回失败**路径（异常路径在上面），两条都必须开同一个口子，
            #   否则「哪一种失败」会决定系统锁不锁死 —— 而那正是最难复现的一类差异。
            if _is_reduce_only_rejected(fill.reason):
                if await self._reconcile_after_reduce_only("平仓", fill.reason):
                    self._close_fail_count = 0
                    self._close_retry_ts = 0
                    self._sync_close_fail_streak()
                    logger.warning("平仓遇 -2022（交易所已无仓位）→ 不计数、立即收口")
                    return True
            # 指数退避：3s -> 6s -> 12s ... 上限 300s。
            # 和开仓的退避（60s 起、上限 1800s）不同，止损是急事，
            # 起步必须快，否则一根针就能把浮亏放大一大截。
            self._close_fail_count = int(getattr(self, "_close_fail_count", 0)) + 1
            delay_s = min(3 * (2 ** (self._close_fail_count - 1)), 300)
            self._close_retry_ts = now_ms + delay_s * 1000
            self.db.log_risk("close_failed",
                             "%s｜连续第 %d 次，%.0f 秒后再试"
                             % (fill.reason, self._close_fail_count, delay_s))
            logger.error("平仓失败（连续第 %d 次）：%s，%.0f 秒后再试",
                         self._close_fail_count, fill.reason, delay_s)
            # ★ 止损失效必须自己成为一条闸（第 116 轮）。
            #   只写 risk_events 是不够的：实测看板 /api/trade/state、
            #   哨兵、健康自检、Guard 四个监控面【一个都不读】close_failed。
            #   钱在漏，而所有仪表都指着"正常"。
            self._sync_close_fail_streak()
            return False
        # 平仓成功：清零失败计数
        self._close_fail_count = 0
        self._close_retry_ts = 0
        self._sync_close_fail_streak()

        # 用【实际卖出量】算盈亏，不用计划量。
        # 现货卖出会被 step 取整（向下），实际成交可能比 p["qty"] 少一点点；
        # 拿计划量算，盈亏会被系统性高估。
        # 这和开仓时"记账必须用实际成交量"是同一个道理，只是方向相反。
        sold_qty = fill.qty if (fill.qty and fill.qty > 0) else p["qty"]
        if abs(sold_qty - p["qty"]) > 1e-9:
            logger.info("平仓实际成交 %.8f 与持仓 %.8f 不一致（step 取整残留 %.8f）",
                        sold_qty, p["qty"], p["qty"] - sold_qty)
        # ★★ 2026-12-14（MPIN v2 §5-5 用户要求：越界即市价平**并计滑点**）：
        #   这条路径是按「收盘价」判出来的（thesis.VOID_CLOSE_REASON），
        #   真正成交却只能用市价 —— 两者之差就是这笔的滑点。
        #   记录成 risk_event 而不是只留在 exit_px 里：
        #     exit_px 只是**判定价**，实际成交价在 fills/trades 表；
        #   不写这一条，事后想说清「越界平仓到底滑了多少」只能靠手工 join，
        #   而这类「数据都在、就是拼不起来」的账在本仓库已经吃过多次亏。
        #   符号约定：正数 = 对我们不利（做多卖低了 / 做空买高了）。
        if "void_close" in str(reason or ""):
            try:
                _dir = 1 if p["side"] == "long" else -1
                _ref = float(exit_px or 0.0)
                if _ref > 0:
                    _slip_pct = (_ref - float(fill.price)) / _ref * 100.0 * _dir
                    self.db.log_risk(
                        "mpin_void_slippage",
                        "判定价 %.2f → 成交价 %.2f，滑点 %+.4f%%（%+.1f bp）"
                        % (_ref, float(fill.price), _slip_pct, _slip_pct * 100.0))
            except Exception:
                logger.warning("越界平仓滑点记账失败（不影响平仓结论）",
                               exc_info=True)
        # ★ 统一口径：毛/费/净走 `close_booking()`（和接管仓、挂单仓同一个公式）。
        #   这一份原本就是正确的（`p.fee + fill.fee`），保留为基准；
        #   提成纯函数的目的是让另外两条路能一起对齐，而不是三份实现各自演化。
        gross, fee_total, net = close_booking(
            p, fill.price, fill.fee, sold_qty, p["side"])
        self.db.log_fill({"ts": now_ms, "symbol": self.tcfg.symbol, "side": order_side,
                          "price": fill.price, "qty": sold_qty, "fee": fill.fee,
                          "fee_asset": "USDT", "paper": 1 if self.ex.name == "paper" else 0})
        # ★★ BOOK-1：按 lot 分笔结算，每个 lot 写自己那一行。
        #   汇总值必须和 `close_booking()` 完全一致（均价 × 总量）；
        #   不一致说明 lot 的 qty/entry 汇总关系被破坏了 ——
        #   那正是 id=33 那行「qty=0.02 / entry=58437 / pnl 按 58057 算」的形态。
        _g, _f, _n = self._settle_close(
            p, sold_qty, fill.price, fill.fee, reason,
            exit_ts=now_ms, symbol=self.tcfg.symbol,
            paper=1 if self.ex.name == "paper" else 0,
            strategy=self.tcfg.strategy)
        if abs(_g - gross) > 1e-6 or abs(_f - fee_total) > 1e-6:
            logger.error(
                "按笔结算与整体结算不一致：分笔(毛 %.6f 费 %.6f) vs 整体(毛 %.6f 费 %.6f)"
                "｜持仓 %.6f @ %.2f，lots=%s", _g, _f, gross, fee_total,
                float(p.get("qty") or 0.0), float(p.get("entry") or 0.0),
                [(round(float(l["qty"]), 6), round(float(l["entry"]), 2))
                 for l in self._lots_of(p)])
            try:
                self.db.log_risk(
                    "close_lot_mismatch",
                    "分笔毛 %.6f vs 整体毛 %.6f（qty=%.6f entry=%.2f）"
                    % (_g, gross, float(p.get("qty") or 0.0),
                       float(p.get("entry") or 0.0)))
            except Exception:
                pass
        gross, fee_total, net = _g, _f, _n

        self.risk.day_pnl += net
        if net < 0:
            self.risk.consecutive_losses += 1
            # ★ 2026-12-14（v2 文档 §4 / §9）：阈值按 kind 覆盖，不动全局值。
            #   零成本清：绝大多数 kind 查不到覆盖，回落到 tcfg.max_consecutive_losses，
            #   行为与改动前逐位相同。
            _pause_n = _POLICY.consecutive_loss_pause(
                p.get("kind"), self.tcfg.max_consecutive_losses)
            if self.risk.consecutive_losses >= _pause_n:
                self.risk.cooldown_until = now_ms + self.tcfg.cooldown_min * 60000
                self.risk.consecutive_losses = 0
                self.db.log_risk(
                    "cooldown",
                    "连亏触发冷却 %d 分钟（kind=%s 阈值 %d）"
                    % (self.tcfg.cooldown_min, p.get("kind") or "-", _pause_n))
        else:
            self.risk.consecutive_losses = 0

        logger.info("平仓 %s %s 净 %.4fU (毛 %.4f 费 %.4f)",
                    p["side"], reason, net, gross, fee_total)
        # ★ 进程内先出场 → 撤掉地板单（"谁先发生谁说了算"）。
        #   仓已经平了，这张 reduceOnly 单再触发也开不出反向仓，
        #   但它会白占保证金和挂单数，而且下次同一秒开仓会撞 clientOrderId。
        try:
            await self._cancel_system_stop_order("进程内已平仓：%s" % reason)
        except Exception as e:                           # noqa: BLE001
            logger.warning("[地板] 平仓后撤地板单失败（不影响交易）：%s", e)
        # 钱动了就要叫人（不节流）
        self._push(
            "【平仓】%s %s 净 %+.4fU" % (self.tcfg.symbol, p["side"], net),
            "原因：%s\n成交 %.2f｜毛 %.4f｜费 %.4f"
            % (reason, float(exit_px or 0.0), gross, fee_total))
        # 清持仓【不能】排在查权益后面。
        #
        # 卖单已经成交、成交也已落库 —— 这一笔在事实上结束了，
        # 而 equity() 是 HTTP 调用（现货是 /api/v3/account），它会超时，
        # 而且最容易超时的时刻正是行情剧烈波动的时候。
        # 一旦它抛异常而 self.pos 还挂在后面：
        #   引擎此后认为自己仍持仓 -> 不会在新金叉时进场
        #   （按本文件 412 行的实测，漏掉最好那笔进场 = 总收益少 46%），
        #   还会每 3~300 秒反复去卖一个已经为 0 的余额。
        # 而且 _on_bar 会吞掉这个异常继续跑，所以症状是"安静地卡住"。
        self.pos = None
        try:
            eq = await self.ex.equity()
            eq_now = float(eq["equity"])
        except Exception as e:
            # 拿不到真实权益时用上一次已知值记账，并留下痕迹。
            # 这只是展示字段；下一跳 _step 会把真实权益写进 equity 表。
            eq_now = float(getattr(self, "_last_equity", 0.0) or 0.0)
            logger.warning("平仓后查权益失败，用上一次已知值 %.2f 记账：%s",
                           eq_now, e)
            self.db.log_risk("close_equity_failed", str(e)[:200])
        self._log_decision(bars_by_iv, price, eq_now, now_ms,
                           p.get("signal"), "close",
                           "平仓 %s：净 %.4fU" % (reason, net),
                           gates=[], induce_close=reason)
        # 平完立刻刷新真账，而不是等下一轮对账（最多 5 分钟）。
        # 用户刚看到「平仓」就想看到这一单的分数，等 5 分钟等于没做。
        #
        # ★ 必须是"丢出去"而不是 await：_close() 是在 self._lock 里跑的
        # （_step 的 async with self._lock），在这里等一次 K 线拉取，
        # 就等于把每一次报价、每一个止损判断都按住几秒钟。
        # 止损被延后的代价远大于"报表晚 3 秒"。
        # _ledger_busy 保证同一时刻只有一次同步在跑。
        try:
            asyncio.get_event_loop().create_task(self._sync_live_ledger())
        except Exception:
            logger.error("平仓后调度真账同步失败（不影响交易）", exc_info=True)
        return True

    # ---------------- 记录 ----------------
    def _log_decision(self, bars_by_iv, price, equity, now_ms, signal, action, reason,
                      gates=None, features=None, risk_info=None, signal_reason="",
                      induce_close="", force=False, observe=False) -> None:
        """写一条决策。`observe=True` 表示这是**观察记录**而不是决策本体。

        ★ 为什么要区分（2026-11-24 全链路审查发现）：
          `guard_compare` 以前用 `force=True` 写行，而这条路径会顺带把
          `_last_bar_time` 推进到当前 3s 桶。于是同一 tick 里策略自己那条
          `force=False` 的决策被去重规则挡掉 —— 每 15 分钟丢一条真实决策，
          而顶替它的是一行"观察对照"。时间线看起来更热闹，信息反而更少。

          观察记录必须满足两件事，缺一就会污染它想测量的东西：
            · 不推进去重游标（否则挤掉被测对象的记录）
            · 不计入 `self.decisions`（否则看板上的"决策数"把观察也算进去，
              策略真的卡死时这个数字仍然在涨 —— 一条会撒谎的健康指标）
        """
        bar = bars_by_iv.get(3000)
        bar_time = bar[-1].open_time if bar else now_ms
        if not force and bar_time <= self._last_bar_time:      # 同一根桶只留一条决策
            return
        if not observe and bar_time > self._last_bar_time:
            self._last_bar_time = bar_time
        if not observe:
            self.decisions += 1
        d = {"ts": now_ms, "bar_time": bar_time,
             "feature_time": (features or {}).get("feature_time", bar_time),
             "symbol": self.tcfg.symbol, "price": price, "signal": signal,
             "action": action, "reason": (signal_reason + " | " if signal_reason else "") + reason,
             "gates": gates, "features": features, "risk": risk_info,
             "equity": round(equity, 4)}
        # ★★ 2026-11-30（INV-2 下游核查）：入库前把**非有限浮点**换成 None。
        #
        #   起因是一次真实的可达路径：无止损的接管仓用轨迹止盈离场时，
        #   `risk_info={"buffer": gp.structural_buffer()}` 现在返回 `inf`
        #   （「距爆仓还有几个止损宽度」在没有止损时没有分母）——
        #   而 `trade_db` 用 `json.dumps` 落库，Python 会把它写成
        #   `Infinity`：**不是合法 JSON**，JS 的 `JSON.parse` 直接抛异常，
        #   前端看板读这一行就会白屏。
        #
        #   为什么修在这里而不是修 L4493 那一行：`inf` / `NaN` 可能从
        #   任何一处几何量冒出来，逐个调用点加 sanitize 就是又一次
        #   「每处都记得改」——那正是本项目反复出现的缺陷形状。
        #   入库口是**唯一**的收口处，在这里拦一次就够。
        d = _sanitize_nonfinite(d)
        self.last_decision = d
        self.db.log_decision(d)
        if action.startswith("open") or action in ("close", "reduce"):
            self.feed.hub.publish({"type": "decision", **{
                "ts": now_ms, "action": action, "signal": signal, "reason": d["reason"],
                "price": price, "equity": round(equity, 4),
                "risk": risk_info}})

    def _pos_risk(self, price, equity) -> dict:
        p = self.pos
        if not p:
            return {}
        direction = 1 if p["side"] == "long" else -1
        notional = p["qty"] * p["entry"]
        return {"side": p["side"], "qty": p["qty"], "entry": p["entry"],
                "stop": p["stop"], "target": p["target"],
                "notional": round(notional, 2),
                "leverage": round(notional / equity, 2) if equity else 0.0,
                "stop_pct": round(abs(p["entry"] - p["stop"]) / p["entry"] * 100.0, 3),
                "unrealized": round((price - p["entry"]) * p["qty"] * direction, 4),
                "bars": p["bars"]}

    def trend_state(self) -> dict:
        """把趋势策略的决策因果摊开给看板用。

        这是"我要知道你在做什么"的答案：不是给一个结论，
        而是把【数据 -> 判断 -> 动作 -> 触发条件】整条链都摆出来。
        """
        if not self._is_chan():
            return {"mode": self.tcfg.strategy, "ready": False}
        snap = getattr(self, "_trend_snapshot", None)
        if not snap:
            return {"mode": self.tcfg.strategy, "ready": False}
        return snap

    def guard_state(self) -> dict:
        """安全闸状态，供大屏展示。

        为什么必须上大屏：大屏的趋势链会写
            「动作：空仓等待 / 开多触发线：涨到 X（还需 +Y%）并收盘确认」
        这行字暗示「价格到了就会开」。但六道闸里任何一道拦住，
        实际都不会开——数据源 DOWN、峰值回撤熔断、连亏冷却、当日亏损超限。

        用户的原话是「我要知道你在做什么」。
        一个漏掉「为什么不能开」的因果链不是因果，只是愿望。

        没有 guard 时 can_open 返回 None（未知），绝不默认 True：
        把「不知道」显示成「可以开」是最糟的一种谎。
        """
        if self.guard is None:
            return {"can_open": None, "block_reason": "",
                    "note": "本次运行没有接入安全闸"}
        ok, why = self.guard.can_open()
        snap = self.guard.snapshot()
        return {"can_open": ok, "block_reason": why or "",
                "halted_hard": snap.get("halted_hard"),
                "halt_reason": snap.get("halt_reason") or "",
                "temp_block": snap.get("temp_block") or "",
                "drawdown_pct": snap.get("drawdown_pct"),
                "peak_equity": snap.get("peak_equity"),
                "equity": snap.get("equity"),
                "day_start_equity": snap.get("day_start_equity"),
                "rules": snap.get("rules") or {}}

    def executor_state(self) -> dict:
        """执行器是否已熔断，供大屏展示。

        为什么必须上大屏：SpotExecutor 熔断后所有下单都返回「已熔断」，
        系统就此停止交易。但它的表现是「一直空仓」——
        和大屏上「空仓等待 / 涨到 X 就开」完全一样。
        用户会以为在等信号，其实永远等不到。

        哨兵确实会报（实测 trend_blocked_2h>=1），但那是 2 小时一次的后台提醒；
        人盯着大屏时看到的仍然是"一切正常"。
        和上一轮把 guard 画进因果链是同一个道理：
        状态对了不等于因果说清楚了。
        """
        halted = getattr(self.ex, "halted", "")
        return {"name": getattr(self.ex, "name", ""),
                "halted": bool(halted),
                "reason": str(halted)[:300] if halted else "",
                # 平仓连续失败次数（第 116 轮）。必须上大屏：
                # 止损失效时看板原本显示「一切正常」，因为 halted 只在
                # 余额核对失败时才置位，而平仓失败【不碰 halted】。
                "close_fail_count": int(getattr(self, "_close_fail_count", 0) or 0)}

    def state(self) -> dict:
        # ★ `pos` 只放系统仓（拆仓后的语义），人工仓单独给 `adopted_pos`。
        #   两个都必须吐出去：只给 `pos` 的话，用户明明手上有仓，
        #   看板却显示"空仓" —— 那正是 2026-11-24 用户困惑的来源
        #   （"系统帮我在 61250 出场了，我没明白为什么"）。
        #   `positions` 是给"我到底有多少仓"这个问题用的合计视图。
        return {"trend": self.trend_state(),
                "equity": round(self._last_equity, 4),
                "pos": self.pos,
                "adopted_pos": getattr(self, "adopted_pos", None),
                "positions": [
                    dict(p, slot=s) for s, p in
                    (("system", self.pos),
                     ("adopted", getattr(self, "adopted_pos", None))) if p],
                "block_stats": self.block_stats,
                "guard": self.guard_state(),
                "executor": self.executor_state(),
                "risk": {"day_pnl": round(self.risk.day_pnl, 4),
                                          "consecutive_losses": self.risk.consecutive_losses,
                                          "cooldown_until": self.risk.cooldown_until,
                                          "trades_today": self.risk.trades_today},
                "decisions": self.decisions,
                "last_error": self.last_error,
                "last_error_ts": self.last_error_ts,
                "mode": self.ex.name}

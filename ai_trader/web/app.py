"""Flask 数据端点 + 静态看板。

和 k-trader 的关键差别：不用 Jinja 渲染页面、不用请求-响应轮询，页面本身是一条
原生 WebSocket 长连接，服务端把 3s 桶实时推过去。Flask 只负责历史和健康快照。
"""
from __future__ import annotations

import logging
import os
import time
from types import SimpleNamespace
from typing import Optional

from flask import (Flask, current_app, jsonify, render_template, request,
                   send_from_directory, session)

from ..config import INTERVAL_NAMES, INTERVALS_MS, AppCfg
from ..feed import Feed
from .kbar_api import kbar_bp

logger = logging.getLogger(__name__)

STATIC_DIR = __import__("pathlib").Path(__file__).resolve().parent / "static"


def _forming_1h(symbol):
    """当前还没收盘的那根 1h，直接向币安要。

    为什么不能只查本地库：1h 由聚合器产出，**只在收盘那一刻落库**。
    所以整点之后的这一整小时里，本地库里根本没有当前这根 ——
    只查本地库会让"未完成那根"永远缺失（用户看到的"8 点还只有 7 点"）。

    返回值是引擎要的 6 元组 (ts, o, h, l, c, v)；不是当前桶就返回 None，
    绝不拿上一根冒充（那会把已收盘的桶画两遍）。
    """
    if not symbol:
        return None
    try:
        from .live import _fetch_klines
        rows = _fetch_klines(symbol, "1h", 2)
        if not rows:
            return None
        r = rows[-1]
        ts = int(r[0])
        cur_open = (int(time.time() * 1000) // 3_600_000) * 3_600_000
        if ts != cur_open:
            return None
        return (ts, float(r[1]), float(r[2]), float(r[3]), float(r[4]), float(r[5]))
    except Exception as e:
        logger.warning("取未收盘 1h 失败: %s", str(e)[:120])
        return None


def _now_ms() -> int:
    return int(time.time() * 1000)


# ---------------------------------------------------------------------------
# 「信号出来之后发生了什么」—— 单条计划的时间线推导
# ---------------------------------------------------------------------------
#
# ★★ 2026-12-03（EXEC-FLOW）。全部推导集中在 `_exec_flow_one()` 里，
#    前端只画不猜。理由：这条链路的每一步都有"看起来对其实错"的版本
#    （成交侧判反、把 close 当 place、把 applied=0 当成功），
#    在前端各写一遍就是给自己埋同一批坑。

#: risk 事件的 kind → 人话。**只做映射，不做判断**。
#: 未收录的 kind 会退回显示 detail 本身（那里通常已经是中文），
#: 绝不显示 `pending_xxx_yyy` 这种内部代号 —— 用户看不懂，
#: 而看不懂的原因说明等于没有原因说明。
_RISK_TEXT = {
    # ---- 闸门（还没到交易所就被拦）
    "pending_unaffordable": "仓位算不出来（保证金或风险红线不够）",
    "pending_stale_entry": "入场价已被现价跨过（计划失效）",
    "pending_zombie_plan": "重试超限，判定为僵尸计划",
    "pending_margin_short": "可用保证金不够",
    "pending_margin_stale": "账户快照过期，不拿旧数据开仓",
    "pending_margin_unknown": "读不到可用保证金",
    "pending_margin_reclaimed": "撤了占位单才凑够保证金",
    "pending_foreign_order_cancelled": "撤掉挂着的单腾保证金",
    "cancel_warrant_denied": "差保证金，但不许为超标单撤人工单",
    "pending_blocked_single_position": "已有持仓，单仓门拦下",
    "pending_blocked_by_guard": "风控闸拦下",
    "pending_place_conflict": "和已在管的计划冲突",
    "pending_entry_crossed_voided": "入场价已被跨过，计划作废",
    "pending_entry_crossed_repriced": "入场价已被跨过，改价后重挂",
    # ---- 交易所
    "pending_place_failed": "交易所拒单",
    "pending_cancel_failed": "撤单失败",
    "pending_placed": "交易所已接受",
    # ---- 落库/环境
    "pending_not_wired": "挂单策略没接线",
    "pending_store_error": "落库失败",
    "pending_action_error": "动作执行报错",
    "pending_step_error": "状态机步进报错",
    "pending_source_error": "计划源报错",
    "pending_source_not_wired": "计划源没接线",
    "pending_no_plan": "这一轮没有任何计划成立",
    "pending_set_leverage_failed": "设置杠杆失败",
    "order_failure_backoff": "下单失败后进入退避",
}

#: 状态 → (判定码, 人话)。判定码给前端决定配色，不靠中文匹配。
_STATE_VERDICT = {
    "EXPECTED": ("waiting", "计划已成立，还没挂上"),
    "ARMED": ("placed", "已挂单，等价格走到"),
    "FILLED": ("filled", "已成交，持仓中"),
    "CLOSED_TP": ("done", "已止盈"),
    "CLOSED_SL": ("done", "已止损"),
    "CLOSED_THESIS": ("done", "已按计划退出"),
    "CANCELLED": ("void", "计划已作废"),
    "CANCELED": ("void", "计划已作废"),
    "EXPIRED": ("void", "计划已过期"),
    "REJECTED": ("void", "计划被拒"),
}

#: 终态：计划已经走完，**不再有"还要等多久"这回事**。
_TERMINAL_STATES = {"CLOSED_TP", "CLOSED_SL", "CLOSED_THESIS",
                    "CANCELLED", "CANCELED", "EXPIRED", "REJECTED"}

#: 终态的**人话**。注意：这里只是名字，赚没赚由 `_closed_verdict` 按
#: `net_r` 说（T246）。
_CLOSED_LABEL = {
    "CLOSED_TP": "已止盈",
    "CLOSED_SL": "已止损",
    "CLOSED_THESIS": "已按计划退出",
    "CLOSED_BREAKEVEN": "已保本退出",
}


def _closed_verdict(state, row) -> str:
    """终态标签：**盈亏一律按 net_r 说**，不按 state 说（T246，2026-12-12）。

    ★ 为什么不能直接用 `_STATE_VERDICT["CLOSED_TP"] = "已止盈"`：
      `CLOSED_TP` 是状态机的**结局归因**（打止盈 / 惊喜K / 恐慌盘 /
      观察线拒绝四种都归它），其中 `observation_reject` 按当根收盘价出场，
      **可能是亏的**。生产实测：10 笔已定价的 TP 里有 3 笔净 R 为负
      （-0.727R / -0.313R / -0.118R）—— 直接显示「已止盈」就是在对这三笔
      说假话。

    ★ `priced=0` 时**不显示 R**：平仓价未知时 net_r 恒 0，拿出一个 0.00R
      会被读成「打平」，那是 T162 明令禁止的（显示出来的数字必须可信）。
      宁可不给数，也不给一个假的 0。
    """
    st = str(state or "").upper()
    label = _CLOSED_LABEL.get(st, st or "已结束")
    try:
        priced = int(row.get("priced") or 0) == 1
        net_r = float(row.get("net_r") or 0.0)
    except (TypeError, ValueError, AttributeError):
        return label + "（平仓价未知）"
    if not priced:
        return label + "（平仓价未知）"
    if st == "CLOSED_TP" and net_r < -1e-9:
        # 名字叫止盈、实际亏损：照实说，别让标签替数字撒谎。
        label = "已退出（实际亏损）"
    return "%s %+.2fR" % (label, net_r)

#: 挂单扫描节奏（15m）。重试兜底截止时间按它算。
_SCAN_INTERVAL_MS = 15 * 60 * 1000


def _plan_created_ts(tid, actions, bar_ts) -> int:
    """计划**出生时刻**（信号成立那一刻）。

    ★★ 这个函数存在的唯一原因：`pending_theses.bar_ts` **不能**当出生时刻用。

      引擎每步进一根就 `upsert_thesis(..., bar_ts=ts)` 把它改成"当前那根"
      （engine.py 约 7224 行）。所以它是**滚动值**，表示"最后处理到哪根 K"。
      拿它当"信号成立时间"，一条挂了 3 小时的计划会显示成"3 小时前才出的信号"，
      时间线还会出现「挂单失败 → 信号成立」这种倒序 —— 生产上第一次跑就撞到了。

      权威来源是 `thesis_id` 里的那段时间戳：`plan_key()` 拼的是
      `kind|direction|claim_ts|price`，而 `claim_ts` 就是信号认领时刻，
      它在这个键里是因为**它是身份的一部分**（同形态同向同价同 K 才算同一条计划），
      所以它天然不可变。

    ★ 为什么用"找 13 位整数"而不是按分隔符切：
      `thesis_id` 有**两种拼法** —— 生产的 `plan_key()` 用 `|`，
      `to_thesis()` 的默认值用 `-`（`direction-kind-bar_ts-price`）。
      按位置解析会在其中一种上静默错位。而两种拼法里都只有**一个**
      13 位整数，就是那个时间戳，所以扫 token 对两种都成立。
      这和本项目那条老教训一致：**不要拿一个只对一种情况成立的判据
      去套全部情况**。
    """
    for tok in str(tid or "").split("|") + str(tid or "").replace("-", " ").split():
        tok = tok.strip()
        if len(tok) != 13 or not tok.isdigit():
            continue
        v = int(tok)
        # 合理性窗口：2017-01-01 ~ 2100。挡掉「价格恰好 13 位」这种巧合。
        if 1_483_228_800_000 <= v <= 4_102_444_800_000:
            return v
    # 退路：最早那次动作的登记时刻；再不行只能退回滚动值（并承认它不精确）。
    acts = [int(a.get("created_ts") or a.get("bar_ts") or 0)
            for a in (actions or [])]
    acts = [t for t in acts if t > 0]
    if acts:
        return min(acts)
    return int(bar_ts or 0)


def _thesis_pnl_map(tdb, tids):
    """thesis_id → 这一笔的盈亏（trades 表）。只读，且**只认可信的数**。

    ★★ 2026-12-08 用户原话：「已结束的单子看不出赢还是输、赚了多少 U」。

    在此之前执行链路只显示"已止盈/已止损"这种**计划口径**的判定，
    而用户想知道的是**钱**：赢没赢、多少 U。两者不是一回事 ——
    止盈了也可能因为手续费是净亏，"已结束"更可能是没成交就作废了。

    口径（按仓库既有纪律，不自己发明一套）：
      1. 优先 `pnl_net`（已扣手续费）；拿不到才用 `pnl_gross`。
      2. ★ `exit_price_known = 0` 表示出场价是**占位价**（按入场价抄的），
         这一行的盈亏**不可信** —— T162（2026-12-06）事故就是拿它当真实
         盈亏，把"价未知"算成了"打平"。这种行一律标价未知，**不显示数字**。
         （老库没有这一列时按 trade_db.stats 的同一条约定 COALESCE(...,1) 处理。）
      3. 同一 thesis_id 有多行账（T161 重复记账事故）时，取**已平仓里 id 最大**
         的那一行，绝不把两行相加 —— 相加正是那次的成因。

    ★ 为什么用 `_ro()`：这条关联查询需要的两列（thesis_id / exit_price_known）
      不在 `closed_trades()` 的返回里，而 trade_db.py 正被另一条线改，
      本次不动它。`_ro()` 是它自己的只读连接工厂，用它比自己 connect
      更贴合 —— 库路径、线程参数都只有一处真相。
    """
    out = {}
    if tdb is None or not tids:
        return out
    open_ro = getattr(tdb, "_ro", None)
    if not callable(open_ro):
        return out
    try:
        c = open_ro()
    except Exception:                      # noqa: BLE001
        return out
    try:
        cols = set()
        try:
            for r in c.execute("PRAGMA table_info(trades)").fetchall():
                cols.add(str(r[1]))
        except Exception:                  # noqa: BLE001
            cols = set()
        if "thesis_id" not in cols:
            return out
        sel = ["thesis_id", "id", "exit_ts", "pnl_net", "pnl_gross",
               "close_reason", "paper"]
        sel.append("exit_price_known" if "exit_price_known" in cols else "NULL")
        want = list(dict.fromkeys([str(t) for t in tids if t]))
        if not want:
            return out
        marks = ",".join("?" * len(want))
        sql = ("SELECT %s FROM trades"
               " WHERE COALESCE(thesis_id,'')<>''"
               "   AND thesis_id IN (%s) ORDER BY id DESC" % (",".join(sel), marks))
        rows = c.execute(sql, tuple(want)).fetchall()
    except Exception:                      # noqa: BLE001
        logger.debug("[执行链路] 取平仓盈亏失败，按未知处理", exc_info=True)
        return out
    finally:
        try:
            c.close()
        except Exception:                  # noqa: BLE001
            pass

    for r in rows:
        tid = str(r[0] or "")
        if not tid:
            continue
        rec = {
            "trade_id": int(r[1] or 0),
            "exit_ts": int(r[2] or 0),
            "pnl_net": r[3],
            "pnl_gross": r[4],
            "close_reason": str(r[5] or ""),
            "paper": int(r[6] or 0),
            "exit_price_known": (1 if r[7] is None else int(r[7] or 0)),
        }
        # 已平仓的优先；同为已平仓/未平仓则保留先到的（SQL 已按 id 倒序）
        prev = out.get(tid)
        if prev is None:
            out[tid] = rec
            continue
        if rec["exit_ts"] and not prev["exit_ts"]:
            out[tid] = rec
    return out


def _pnl_payload(rec):
    """trades 记录 → 执行链路卡片要显示的盈亏块。

    返回的四种情形必须**在界面上长得不一样**，因为它们对用户意味着
    完全不同的处置：
      known         真的赢/亏/平，有数字
      price_unknown 出场价占位（exit_price_known=0），盈亏不可信 → 价未知
      no_trade      没有对应的成交记录（例如压根没挂出去就作废了）
      no_pnl        有成交记录但盈亏列是空的（老数据/写账失败）
    """
    if rec is None:
        return {"known": False, "u": None, "outcome": "unknown",
                "reason": "no_trade", "src": "none", "trade_id": 0,
                "exit_price_known": None, "close_reason": "", "paper": 0}
    known_px = int(rec.get("exit_price_known")
                   if rec.get("exit_price_known") is not None else 1)
    base = {"trade_id": int(rec.get("trade_id") or 0),
            "exit_price_known": known_px,
            "close_reason": rec.get("close_reason") or "",
            "paper": int(rec.get("paper") or 0)}
    if not known_px:
        # ★ T162 硬规矩：出场价是占位价时**绝不显示数字**。
        return dict(base, known=False, u=None, outcome="unknown",
                    reason="price_unknown", src="none")
    net, gross = rec.get("pnl_net"), rec.get("pnl_gross")
    if net is None and gross is None:
        return dict(base, known=False, u=None, outcome="unknown",
                    reason="no_pnl", src="none")
    src = "net" if net is not None else "gross"
    try:
        u = round(float(net if net is not None else gross), 4)
    except (TypeError, ValueError):
        return dict(base, known=False, u=None, outcome="unknown",
                    reason="no_pnl", src="none")
    # 打平阈值 0.005U：小于半分钱的差额是浮点噪声，不是"赢了一点点"。
    if abs(u) < 0.005:
        outcome = "flat"
    else:
        outcome = "win" if u > 0 else "loss"
    return dict(base, known=True, u=u, outcome=outcome, reason="ok", src=src)


def _thesis_row_pnl(row, qty=0.0):
    """pending_theses 行自己带着结果 -> 执行链路的盈亏块。

    2026-12-08（用户实测：执行链路历史全是「无成交」）。

      为什么必须有这条回退：_thesis_pnl_map() 是拿 trades.thesis_id 去成交表里
      查的，而 trades.thesis_id 是 2026-12-08 才加上的列。在这之前平掉的那
      十几笔成交，thesis_id 全是空串 —— 一条都配不上，于是历史上所有已结束
      的计划在页面上都显示成「没有对应的成交记录」。用户判断是对的：
      历史数据确实没处理。

      为什么从 thesis 行取而不是去猜：pending_theses 每行就记着自己的结局
      —— state（CLOSED_TP / CLOSED_SL）、exit_price、net_r、和 PRICED-1 的
      priced。这是**同一件事的既有事实来源**；在这里另算一遍（比如拿 K 线
      回放推平仓价）就是造第二个事实源，那是本项目最贵的 bug 类型。

    口径：
      · priced=0  -> 出场价是占位价，**绝不显示数字**（T162 硬规矩）；
      · 只有 net_r 没有 U -> 显示 R 倍数，u 留 None（不拿 R 冒充 U）；
      · 有 order_price/exit_price 且知道 qty -> 用价差算**毛** U。

    U 一律标成毛盈亏：这条路算不出真实手续费，把毛的说成净的比不显示更糟。
    """
    if not row:
        return None
    try:
        priced = int(row.get("priced") or 0)
    except (TypeError, ValueError):
        priced = 0
    exit_px = float(row.get("exit_price") or 0.0)
    net_r = float(row.get("net_r") or 0.0)
    state = str(row.get("state") or "")
    order_px = float(row.get("order_price") or 0.0)
    base = {"trade_id": 0, "exit_price_known": priced,
            "close_reason": state, "paper": 0}
    # 状态说明它**从未成交** -> 说「无成交」，别拿「价未知」去糊。
    #   CANCELLED / EXPIRED / INVALIDATED 都是没进场就结束了；只有
    #   CLOSED_* 才是「成交过、然后平掉」。这两类对用户的处置完全不同：
    #   前者不用查账，后者必须看盈亏。
    if not state.startswith("CLOSED"):
        return dict(base, known=False, u=None, outcome="unknown",
                    reason="no_trade", src="row", net_r=None)
    if not priced:
        return dict(base, known=False, u=None, outcome="unknown",
                    reason="price_unknown", src="row", net_r=None)
    u = None
    try:
        _q = abs(float(qty or 0.0))
        if _q > 0 and order_px > 0 and exit_px > 0:
            _dir = str(row.get("direction") or "").lower()
            _sign = 1.0 if _dir in ("up", "long") else -1.0
            u = round((exit_px - order_px) * _q * _sign, 4)
    except (TypeError, ValueError):
        u = None
    if u is not None:
        outcome = ("flat" if abs(u) < 0.005
                   else ("win" if u > 0 else "loss"))
        return dict(base, known=True, u=u, outcome=outcome, reason="ok",
                    src="row_gross", net_r=round(net_r, 4))
    if abs(net_r) > 1e-12:
        outcome = ("flat" if abs(net_r) < 0.005
                   else ("win" if net_r > 0 else "loss"))
        return dict(base, known=False, u=None, outcome=outcome,
                    reason="r_only", src="row_r", net_r=round(net_r, 4))
    return dict(base, known=False, u=None, outcome="unknown",
                reason="no_pnl", src="row", net_r=None)


def _fmt_ms(ts) -> str:
    ts = int(ts or 0)
    if ts <= 0:
        return "--"
    return time.strftime("%m-%d %H:%M:%S", time.localtime(ts / 1000.0))


def _stoppable_of(row) -> bool:
    """这条计划能不能被人按「终止」（T218 口径：只终止计划、不**平仓**）。

    ★ 唯一判据：**有没有成交事实**（filled_ts）。已成交的不给按钮 ——
      再往下就是平仓，那是另一笔真金白银的动作，不该藏在「终止计划」后面。
    ★ 抽成函数是因为它有两个消费者（`/api/pending/live` 与执行链路）；
      两处各写一份 `filled_ts > 0` 迟早漂，而漂的表现是
      「一个页面给按钮、另一个页面不给」，用户只会以为按钮坏了。
    """
    return not (int((row or {}).get("filled_ts") or 0) > 0)


def _working_order_of(tid, order_by_cid, pcd):
    """★ T224（2026-12-10）：这张计划在**交易所上**那张单的精确事实。

    用户原话：

        「生产有一条 47870.8 的挂单，但是在执行链路看不到？我想取消来着！」

    那张单是我们的 SELL **STOP**（条件单，clientAlgoId=AI-pend-…），
    躺在交易所的 openAlgoOrders 里 —— 普通挂单列表查不到。而面板当时只显示
    「计划的入场价」，于是看到 47870.8 的人既无法确认它属于哪条计划，
    也无法确认它是条件单还是限价单，更没法撤。

    ## 三条纪律

      ① **只认 client_id 的精确匹配**（`pending_client_id(tid)`）：
         绝不用前缀/模糊匹配，也绝不拿计划价冒充挂单价 ——
         那两个「差不多」正是把排查拖成两轮的东西。
      ② **查不到就明确说没有**（返回 None），不返回一个 0 价占位 ——
         「0.00 挂着」和「没挂」是两件完全相反的事。
      ③ **条件单/普通单的判定问下单那一层**（`is_algo_order_type`），
         本函数不自己比字符串。

    Returns:
        dict（order_id/type/price/stop_price/qty/client_id/is_algo）或 None。
        `is_algo` 为 None 表示**判不了**（不许默认成 False = 普通单）。
    """
    if pcd is None:
        return None
    try:
        cid = str(pcd(tid))
    except Exception:                        # noqa: BLE001
        return None
    rec = (order_by_cid or {}).get(cid) if cid else None
    if not rec:
        return None
    out = dict(rec)
    out["client_id"] = cid
    try:
        from ..exchange.live import is_algo_order_type
        out["is_algo"] = bool(is_algo_order_type(rec.get("type")))
    except Exception:                        # noqa: BLE001
        out["is_algo"] = None
    return out


def _exec_flow_one(tid, row, acts, risks, now, max_attempts):
    """把一条计划的「信号 → 闸门 → 下单 → 状态 → 何时被撤」推导成时间线。"""
    row = row or {}
    state = str(row.get("state") or "EXPECTED")
    kind = str(row.get("kind") or "")
    direction = str(row.get("direction") or "")
    side_txt = "做多" if direction == "up" else ("做空" if direction == "down" else "?")
    order_price = float(row.get("order_price") or 0.0)
    stop_price = float(row.get("stop_price") or 0.0)
    target_price = float(row.get("target_price") or 0.0)
    order_type = str(row.get("order_type") or "LIMIT").upper()
    signal_ts = _plan_created_ts(tid, acts, row.get("bar_ts"))
    horizon_min = int(row.get("horizon_min") or 0)
    horizon_bars = int(row.get("horizon_bars") or 0)
    terminal = state in _TERMINAL_STATES

    # ---- 这条计划自己的 risk 事件（detail 以 thesis_id 开头，见 log_risk 调用点）
    mine = [e for e in risks if tid and tid in str(e.get("detail") or "")]

    # ---- 动作流水（按时间正序）
    def _order_key(a):
        return (int(a.get("created_ts") or 0), int(a.get("bar_ts") or 0))

    acts = sorted([a for a in (acts or []) if isinstance(a, dict)], key=_order_key)

    place_acts = [a for a in acts if str(a.get("kind") or "") == "place_order"]
    n_attempts = len(place_acts)
    placed = [a for a in place_acts if int(a.get("applied") or 0) == 1]
    placed_ts = int(placed[0].get("created_ts") or 0) if placed else 0
    placed_price = float(placed[0].get("price") or 0.0) if placed else 0.0

    def _nearest_risk(ts):
        """离这个动作最近的 risk 事件（±120 秒内），用来解释失败原因。"""
        best, best_d = None, None
        for e in mine:
            d = abs(int(e.get("ts") or 0) - int(ts or 0))
            if d <= 120_000 and (best_d is None or d < best_d):
                best, best_d = e, d
        return best

    steps = []

    # ① 信号成立
    if signal_ts:
        steps.append({
            "k": "signal", "ts": signal_ts, "ok": True,
            "label": "信号成立",
            "detail": "%s · %s · %s %s" % (kind, side_txt, order_type,
                                           ("%.2f" % order_price) if order_price else "--"),
        })

    # ② 每次挂单尝试
    for i, a in enumerate(place_acts, 1):
        ts = int(a.get("created_ts") or 0) or int(a.get("bar_ts") or 0)
        ok = int(a.get("applied") or 0) == 1
        if ok:
            px = float(a.get("price") or 0.0)
            steps.append({
                "k": "place", "ts": ts, "ok": True,
                "label": "挂单成功（第 %d 次）" % i,
                "detail": "%s %s @ %.2f" % (side_txt, order_type, px)
                          if px > 0 else "交易所已接受",
            })
        else:
            e = _nearest_risk(ts)
            if e:
                k = str(e.get("kind"))
                raw = str(e.get("detail") or "")
                # 去掉 "thesis_id: " 前缀，只留原因本身。
                #
                # ★ 这里**不用** `raw.startswith(tid)` 去判：那既不是我要做的事
                #   （我只是剥前缀，不判归属），也会被
                #   `test_account_single_source.test_归属判定只在唯一载体里发生`
                #   正确地拦下来 —— 那道闸的判据是"非字面量 startswith 一律算
                #   归属判定"，因为「非我方 → 可丢弃」是这个项目最贵的一类 bug。
                #   按分隔符切分反而更准：`log_risk` 的 detail 是
                #   `"%s: %s" % (tid, msg)`，有些调用点还会把 tid 先截断 80 字，
                #   那种情况下 `tid in raw` 会失配、而切分照样正确。
                #   tid 里不会出现 ": "（形如 `kind|up|ts|price`），
                #   消息里即使有冒号也只会在**第一个**之后。
                _parts = raw.split(": ", 1)
                raw = _parts[1].strip() if len(_parts) == 2 else raw.strip()
                head = _RISK_TEXT.get(k, "")
                if head and raw:
                    detail = "%s｜%s" % (head, raw[:180])
                elif head:
                    detail = head
                elif raw:
                    # 未收录的 kind：直接说 detail，**不显示内部代号**
                    detail = raw[:200]
                else:
                    detail = "未挂出（原因未落库）"
            else:
                detail = "未挂出（原因未落库）"
            steps.append({
                "k": "place", "ts": ts, "ok": False,
                "label": "挂单失败（第 %d 次）" % i, "detail": detail,
            })

    # ③ 撤单 / 平仓
    for a in acts:
        k = str(a.get("kind") or "")
        if k not in ("cancel", "close"):
            continue
        ts = int(a.get("created_ts") or 0) or int(a.get("bar_ts") or 0)
        applied = int(a.get("applied") or 0) == 1
        after = str(a.get("state_after") or "")
        if k == "cancel":
            label = "撤单" if applied else "撤单（未执行）"
            detail = "撤单后状态 → %s" % after if after else ""
        else:
            label = "平仓" if applied else "平仓（未执行）"
            detail = "平仓后状态 → %s" % after if after else ""
        steps.append({"k": k, "ts": ts, "ok": applied,
                      "label": label, "detail": detail})

    steps.sort(key=lambda s: int(s.get("ts") or 0))
    # 同一毫秒内的动作保持"①信号 → ②挂单 → ③撤单/平仓"的语义顺序
    _prio = {"signal": 0, "place": 1, "cancel": 2, "close": 3}
    steps.sort(key=lambda s: (int(s.get("ts") or 0), _prio.get(s.get("k"), 9)))

    # ★ 只留最近 14 步，但**开头那条"信号成立"永远保留**。
    #   纯 `steps[-14:]` 会把信号那一步截掉，剩下满屏"挂单失败（第 N 次）"
    #   而看不出这到底是什么计划、什么时候开始的 —— 那是这条时间线的头。
    if len(steps) > 14:
        head = [s for s in steps if s["k"] == "signal"][:1]
        tail = [s for s in steps if s not in head][-(14 - len(head)):]
        steps = head + tail

    # ---- 判定
    code, verdict = _STATE_VERDICT.get(state, ("waiting", state or "未知"))
    # ★★ T246（2026-12-12）：终态的文案按 net_r 说真话，见 `_closed_verdict`。
    if code == "done":
        verdict = _closed_verdict(state, row)
    if code == "waiting" and placed_ts:
        code, verdict = "placed", "已挂单，等价格走到"
    if code == "waiting" and n_attempts and not placed_ts:
        code = "blocked"
        last_fail = [s for s in steps if s["k"] == "place" and not s["ok"]]
        verdict = "连续 %d 次没挂出去" % len(last_fail) if last_fail else "还没挂出去"
    # ★★ 2026-12-09（用户现场反馈）：「既然我有开仓持有中，为什么还在倒计时尝试」。
    #
    #   真相：有接管的人工仓时引擎**根本不会下这张单**（`engine.py` 的
    #   `_adopted` 压制分支），但那句话只写进日志、页面上一片「等待中」——
    #   再配上一个真实的 `horizon_min` 倒计时，读起来就是「马上要下单了」。
    #
    #   引擎现在会在首次压制时落 `pending_suppressed_by_adopted`，这里据此
    #   把状态说清楚。倒计时**保留**（那是 horizon 的真实期限，不是编的），
    #   但结论必须写明白：它不会下单。
    #   ★ 必须把 `"placed"` 也包进来：`_STATE_VERDICT["ARMED"]` 映射成
    #     ("placed", "已挂单，等价格走到") —— 但被压制的计划状态一直是
    #     ARMED（它"武装好了"，却**从没发出去过**），于是页面显示
    #     「已挂单」。用户看到的「等待中」背后其实是这句谎话。
    #     判据是 `placed_ts == 0`：**没有真实的挂单动作**，就不许说已挂单。
    if (not terminal and not placed_ts
            and code in ("waiting", "blocked", "placed")):
        if any(str(e.get("kind") or "") == "pending_suppressed_by_adopted"
               for e in mine):
            code = "suppressed_adopted"
            verdict = ("被接管仓挡住，不会下单"
                       "（人工仓平掉后条件仍成立会自动重挂）")

    # ---- 「预计剩余等待时间 / 何时撤单」
    #
    # ★ 终态（已止盈/已止损/已作废/已过期）**没有"还要等多久"这回事**。
    #   给一条已经结束的计划画倒计时，页面会显示"已到期"+一条空进度条，
    #   读起来像"这条计划出问题了"，而它其实好好地走完了。
    #   终态改说"用了多久" —— 那才是回头看时真正想知道的。
    #
    # 三个来源，**优先级不能反**：
    #   ① horizon_min（HORIZON-1 之后的新口径）—— 有就按它算，这是真规则；
    #   ② 没挂上时用重试兜底：第 1 次尝试 + MAX_PLACE_ATTEMPTS × 15m
    #      （2026-12-03 新加的僵尸判据，它在 `_gate_pending_margin` 里）；
    #   ③ 都没有 → 明确写"无上限"，而不是编一个数出来。
    deadline_ts, deadline_src = 0, "none"
    finished_ts, duration_s = 0, 0
    if terminal:
        ends = [int(a.get("created_ts") or a.get("bar_ts") or 0)
                for a in acts if str(a.get("kind") or "") in ("cancel", "close")]
        ends = [t for t in ends if t > 0]
        finished_ts = max(ends) if ends else 0
        if finished_ts and signal_ts and finished_ts > signal_ts:
            duration_s = int((finished_ts - signal_ts) / 1000)
        deadline_src = "finished"
    elif horizon_min > 0:
        base = placed_ts or signal_ts
        deadline_ts = base + horizon_min * 60_000
        deadline_src = "horizon"
    elif horizon_bars > 0:
        # 老行退回旧语义：细周期 5 分钟/根。
        base = placed_ts or signal_ts
        deadline_ts = base + horizon_bars * 5 * 60_000
        deadline_src = "horizon_legacy"
    elif n_attempts and not placed_ts:
        first_ts = int(place_acts[0].get("created_ts") or 0) or signal_ts
        deadline_ts = first_ts + max_attempts * _SCAN_INTERVAL_MS
        deadline_src = "retry_cap"

    remain_s = 0
    if deadline_ts > 0:
        remain_s = int((deadline_ts - now) / 1000)

    return {
        "id": tid,
        "kind": kind,
        "side": side_txt,
        "direction": direction,
        "order_type": order_type,
        "state": state,
        "signal_ts": signal_ts,
        "signal_at": _fmt_ms(signal_ts),
        "order_price": order_price,
        "stop_price": stop_price,
        "target_price": target_price,
        "attempts": n_attempts,
        "max_attempts": max_attempts,
        "placed": bool(placed_ts),
        "placed_ts": placed_ts,
        "placed_at": _fmt_ms(placed_ts) if placed_ts else "",
        "placed_price": placed_price,
        "verdict_code": code,
        "verdict": verdict,
        "deadline_ts": deadline_ts,
        "deadline_src": deadline_src,
        "deadline_at": _fmt_ms(deadline_ts) if deadline_ts else "",
        "remain_s": remain_s,
        "finished_ts": finished_ts,
        "finished_at": _fmt_ms(finished_ts) if finished_ts else "",
        "duration_s": duration_s,
        "terminal": terminal,
        "steps": steps[-14:],
    }


def create_app(cfg: AppCfg, feed: Feed, engine=None, tdb=None, journal=None,
               guard=None, range_db=None, settings=None, store=None,
               loop=None, account=None) -> Flask:
    app = Flask(__name__, static_folder=None)
    app.config["CFG"] = cfg
    app.config["FEED"] = feed
    app.config["ENGINE"] = engine
    app.config["TDB"] = tdb
    app.config["JOURNAL"] = journal
    app.config["GUARD"] = guard
    app.config["ACCOUNT"] = account
    app.config["MARKET_STORE"] = store or getattr(feed, "store", None)
    # ★ T218：登录装饰器必须在**所有用到它的路由之前**绑定。
    #   它原本只 import 在文件末尾（/decisions 那一块），而新加的人工终止
    #   路由排在更前面 —— 于是 create_app() 执行到那条 @_login_required 时
    #   会 NameError。py_compile 查不出这类运行时错，只有真跑一遍才暴露。
    from .auth import login_required as _login_required
    # Flask 跑在 waitress 的线程池里，而执行器（aiohttp 会话）属于主线程的
    # 事件循环。跨线程调协程必须走 run_coroutine_threadsafe，否则
    # 要么 "no running event loop"，要么在错误的循环上创建任务。
    # 引擎没起来时（只采集模式）这里是 None，页面照样能看，只是不能手动刷新。
    app.config["LOOP"] = loop

    # 模板过滤器：毫秒时间戳 → 本地时间字符串，秒数 → 人读的时长。
    #
    # 放在 create_app 里而不是模板内联，是因为内联写法（strftime + timedelta）
    # 在 Jinja 里既难读又容易把毫秒/秒搞混——而这个页面上的时间戳
    # 一个来错单位就会显示成 1970 年，且不会报错。
    @app.template_filter("ts")
    def _f_ts(ms):
        if not ms:
            return "—"
        try:
            import datetime as _dt
            return _dt.datetime.fromtimestamp(int(ms) / 1000.0).strftime(
                "%m-%d %H:%M:%S")
        except (TypeError, ValueError, OSError):
            return "—"

    @app.template_filter("dur")
    def _f_dur(sec):
        try:
            s = int(sec or 0)
        except (TypeError, ValueError):
            return "—"
        if s <= 0:
            return "0 分"
        if s < 3600:
            return "%d 分" % (s // 60)
        if s < 86400:
            return "%d 时 %d 分" % (s // 3600, (s % 3600) // 60)
        return "%d 天 %d 时" % (s // 86400, (s % 86400) // 3600)

    # 空令牌 = 全裸。这在生产上真实发生过：/etc/ai-trader/env 里
    # AI_WEB_TOKEN= 后面是空的，整个看板和所有接口匿名可访问，
    # 而且**没有任何提示**——.env 里那行长得跟配好了一样。
    # 更严重的是 /api/config/sizing 能改本金/风险/杠杆：
    # 匿名 POST 一次就能把 5% 风险改成 100%。
    # 所以这里不是"允许但记一笔"，而是每次启动都把这件事喊出来。
    if not cfg.web.auth_token:
        logger.warning("=" * 62)
        logger.warning("AI_WEB_TOKEN 为空：所有 /api/* 匿名可访问，包括")
        logger.warning("  /api/config/sizing （可改本金/风险/杠杆）")
        logger.warning("  /api/guard/reset    （可清除熔断闸）")
        logger.warning("要立刻关掉这个口子：在 env 里设 AI_WEB_TOKEN=<随机串> 后重启。")
        logger.warning("=" * 62)

    def _check_token() -> bool:
        """这个请求能不能碰 /api/*。两条通道，缺一不可。

        ## 通道 1：令牌（机器用）
          `X-Auth-Token` 头或 `?token=` —— 看板、脚本、外部集成用的。
          无状态、可轮换，不需要 cookie。

        ## 通道 2：已登录 session（人用）—— ★ 2026-12-08 补回
          用户点导航在页面之间跳转时，浏览器**不会**自动带令牌头。
          审计 A1 把 `data-token` 从 HTML 里清掉、导航链接也去掉了
          `?token=`（防令牌泄漏到历史/Referer/access log），
          于是人这一头**唯一**的令牌来源只剩下 localStorage；
          新浏览器/清过缓存的人一进 /account，页面上每个 fetch 都没令牌，
          整页显示 {"error":"unauthorized"}。

          这是「把口子关了却没修通道」——而 `web/auth.py` 的模块注释
          早就写明分工：「登录 session -> 人用：浏览器输一次，之后靠
          cookie，页面之间跳转不再带 token」。所以这里认 session
          不是放宽安全，是**补回文档里已经声明的设计**。

          安全性没有下降：拿到 session cookie 的前提是先过 /login 的
          用户名口令（`AI_WEB_PASS` 没配就登不进去），强度不低于令牌。
        """
        if not cfg.web.auth_token:
            return True
        # 人用通道：已经过 /login 的浏览器。
        try:
            if session.get("logged_in"):
                return True
        except Exception:  # noqa: BLE001  无 session 上下文时按匿名处理
            pass
        tok = request.headers.get("X-Auth-Token") or request.args.get("token")
        return tok == cfg.web.auth_token

    @app.before_request
    def _require_token_for_every_api():
        """所有 /api/* 一律要令牌（第 129 轮）。

        ★ 为什么不是每个路由自己调一次 _check_token()：
          原来只有三个只读端点调了它；/api/guard/reset、/api/trade/state、
          /api/journal 等九个端点一次都没调。而 reset() 清的是
          halted_hard / halt_kind / halt_ts / temp_reasons / daily_halt_day ——
          第 122/123/127 轮做的那些闸，一个匿名 POST 就能全开。

          这是这一族的老形状：防护写好了，但没接到所有入口上
          （同第 124 轮 _close 只包了一半 try、第 125 轮哨兵只读一个表）。
          逐路由挂检查，下一个新端点照样会漏；挂在 before_request 上，
          新端点自动受保护——把「记得挂」这件事从人身上拿掉。

        / 和 /static/* 保持公开：页面本身没有秘密，令牌由用户从地址栏带进来。
        """
        if not request.path.startswith("/api/"):
            return None
        if not _check_token():
            return jsonify({"error": "unauthorized"}), 401
        return None

    @app.get("/")
    def index():
        return send_from_directory(str(STATIC_DIR), "board.html")

    @app.get("/static/<path:p>")
    def static_files(p: str):
        return send_from_directory(str(STATIC_DIR), p)

    # ------------------------------------------------------------ 账户视角
    #
    # ★ 为什么这页不是「一堆数字的表」：
    #   用户的原话是「视角放大一些，别做常规的 UI 设计，高科技、独特的
    #   设计，数据流形式的」。所以页面主体是 Canvas 数据流场，
    #   但底下压着一条**等宽文本证据带** —— 视觉可以粗略，文本必须精确。
    #   「如实展示」这句要求靠证据带兑现，不靠炫酷的视觉。
    @app.get("/account")
    def account_page():
        """账户大屏。**必须持令牌**，与 /api/* 同口径。

        ★ A1（2026-12-08 审计，生产实测确认）：这里原来既不校验令牌、
          又把 `auth_token` 渲染进 HTML 的 `data-token` 属性。
          于是**匿名** `GET /account` 就能拿到真令牌，再拿它去调
          `/api/config/sizing`（改本金/风险/杠杆）与 `/api/guard/reset`（清全部硬停）
          —— 配了令牌等于没配。实测：匿名请求返回 200、正文里 48 字符令牌
          与 `/etc/ai-trader/env` 里的完全一致。

        ★ 为什么不再注入令牌：前端 `account.js:25` / `account_flow.js:165` 的取值
          优先级本来就是「地址栏 ?token= > 服务端注入 > localStorage」。
          去掉服务端注入这一环，用户照旧用 `/account?token=xxx` 打开，
          令牌只存在于他自己那次请求里，不进任何可被匿名抓取的 HTML。
        """
        if not _check_token():
            return jsonify({"error": "unauthorized"}), 401
        return render_template("dash_account.html", auth_token="")

    @app.get("/api/account/state")
    def account_state():
        acct = current_app.config.get("ACCOUNT")
        if acct is None:
            return jsonify({"enabled": False})
        try:
            out = acct.state()
            out["enabled"] = True
            return jsonify(out)
        except Exception as e:
            return jsonify({"enabled": True, "error": str(e)}), 500

    @app.get("/api/account/events")
    def account_events():
        """证据带的历史查询（`since` 补空洞 / `q` 搜索）。"""
        acct = current_app.config.get("ACCOUNT")
        if acct is None:
            return jsonify({"enabled": False, "events": []})
        try:
            since = request.args.get("since", type=int)
            q = (request.args.get("q") or "").strip()
            limit = request.args.get("limit", default=200, type=int)
            if q:
                rows = acct.store.search(q, limit=limit)
            elif since is not None:
                rows = acct.store.since(since, limit=limit)
            else:
                rows = acct.store.recent(limit=limit)
            return jsonify({"enabled": True, "events": rows})
        except Exception as e:
            return jsonify({"enabled": True, "events": [], "error": str(e)}), 500

    @app.get("/api/ws-token")
    def ws_token():
        """把 WebSocket 的连接凭证交给**已登录的浏览器**。

        ★★ 2026-12-08（A1 的回归，用户实测「账户页一直断开，重连中」）。

        真因不是连接本身断了，而是**没有凭证**：
          1. /ws/account 是 aiohttp 那条通道（8091），它只认令牌
             （ws_server.BoardServer._check_token：`?token=` 或 X-Auth-Token）。
          2. A1 审计把 /account 里的 data-token 清空了 —— 那是对的
             （匿名都能抓到真令牌），但人这一头就只剩两条令牌来源：
             地址栏 `?token=` 与 localStorage。
          3. 用户**用登录 session 打开** /account（点导航进来），
             地址栏没有 `?token=`，新浏览器 localStorage 也是空的，
             于是 static/account.js 拼出来的 ws 地址不带令牌 →
             服务端 401 → 前端 onclose → 「断开，重连中…」无限循环。

        修法与 /api/* 的口径保持一致，不新开鉴权体系：
          人这一头先用**已有的登录态**换一次连接凭证，再拿它去建连。
          这条端点自己也在 /api/ 前缀下，_check_token() 的双通道
          （X-Auth-Token / ?token= 与 session['logged_in']）对它同样成立。

        ★ 安全性没有下降：这里没有把令牌放进任何**匿名可抓**的 HTML
          （A1 关掉的就是那个口子），只在**已通过鉴权的请求**里回给调用方；
          而一个已登录 session 本来就能调 /api/guard/reset、
          /api/config/sizing，拿到令牌不增加任何权限。
        ★ 响应 no-store：令牌不进任何中间缓存/磁盘缓存。
        """
        # before_request 已经拦过一次；这里显式再调一次，是为了让
        # 「这条端点必须过鉴权」在代码里可读，而不是只存在于一个全局钩子里。
        if not _check_token():
            return jsonify({"error": "unauthorized"}), 401
        tok = getattr(cfg.web, "auth_token", "") or ""
        resp = jsonify({"token": tok, "empty": not tok})
        resp.headers["Cache-Control"] = "no-store"
        return resp

    @app.get("/api/health")
    def health():
        snap = feed.snapshot()
        return jsonify({
            "ok": True,
            "src": snap["src"],
            "symbol": snap["symbol"],
            "price": snap["price"],
            "ws_connected": snap["ws_connected"],
            # 连上但长时间无数据 = 第三种状态，不要只报 connected
            "ws_stream": snap.get("ws_stream", ""),
            "ws_silent": snap.get("ws_silent", False),
            # 被丢弃的畸形成交数：过滤必须可观测
            "ws_dropped": snap.get("ws_dropped", 0),
            "ws_idle_ms": snap["ws_idle_ms"],
            "rest_latency_ms": snap["rest_latency_ms"],
            "uptime_s": snap["uptime_s"],
            "ticks_total": snap["ticks_total"],
            "rest_ticks": snap["rest_ticks"],
            "subscribers": feed.hub.subscribers,
        })

    @app.get("/api/bars")
    def bars():
        if not _check_token():
            return jsonify({"error": "unauthorized"}), 401
        name = request.args.get("interval", "3m")
        limit = min(int(request.args.get("limit", 500)), 2000)
        before = int(request.args.get("before", 0))
        iv = next((k for k, v in INTERVAL_NAMES.items() if v == name), None)
        if iv is None:
            return jsonify({"error": "bad interval", "allowed": list(INTERVAL_NAMES.values())}), 400
        rows = feed.store.query_bars(iv, limit=limit, before=before)
        return jsonify({"interval": name, "interval_ms": iv, "bars": rows})

    @app.get("/api/events")
    def events():
        if not _check_token():
            return jsonify({"error": "unauthorized"}), 401
        return jsonify({"events": feed.store.recent_events(int(request.args.get("limit", 50)))})

    @app.get("/api/snapshot")
    def snapshot():
        if not _check_token():
            return jsonify({"error": "unauthorized"}), 401
        return jsonify(feed.snapshot())

    @app.get("/api/intervals")
    def intervals():
        return jsonify({"intervals": [{"ms": iv, "name": INTERVAL_NAMES[iv]} for iv in INTERVALS_MS]})

    # ---------------- 交易审计 ----------------
    @app.get("/api/trade/state")
    def trade_state():
        if engine is None:
            return jsonify({"error": "engine disabled"}), 404
        st = engine.state()
        if tdb is not None:
            # 按【当前部署的策略】统计：大屏头条必须是"现在在跑的策略"的战绩。
            # 以前这里不过滤，于是 4 笔已废弃剥头皮的亏损被当成系统战绩显示，
            # 而真正在跑的趋势策略 0 笔——看的人会以为系统在亏钱。
            # 同时保留 by_strategy 分解，整体和分策略都能查。
            st["stats"] = tdb.stats(cfg.trading.strategy)
        return jsonify(st)

    @app.get("/api/trade/decisions")
    def trade_decisions():
        if tdb is None:
            return jsonify({"error": "no trade db"}), 404
        return jsonify({"decisions": tdb.recent_decisions(int(request.args.get("limit", 60)))})

    @app.get("/api/trade/exec-flow")
    def trade_exec_flow():
        """「信号出来之后发生了什么」—— 每条计划一条时间线。

        ★★ 2026-12-03 用户原话：

            「刚才的问题，在账户流场没有体现出：信号出了，一直被拒绝下单或者说
              没下单成功，原因是什么？成功了现在是什么状态，什么时间下的单，
              预计剩余等待时间撤单，这些过程我希望在账户流程表达出来」

        在此之前页面只有两种东西：账户余额/持仓，和「信号总线」那一列事件。
        中间那一段 —— **信号成立 → 被哪道闸拦下 / 交易所拒单 → 挂上了没有
        → 现在什么状态 → 还有多久会被撤** —— 完全不可见。
        于是用户只能看到「单子被撤了」这个结果，看不到原因，
        而原因一直在 `risk_events` 里躺着（只是没有读接口）。

        ★ 口径纪律：**所有推导都在这里做**，前端只负责画。
          时间线的每一步、判定文案、剩余时间都出自这一个函数，
          前端重算就会出现「同一件事两个说法」——那正是本项目最贵的 bug 类型。
        """
        if engine is None:
            return jsonify({"error": "engine disabled"}), 404
        store = getattr(engine, "pending", None)
        if store is None:
            return jsonify({"items": [], "now": _now_ms(),
                            "note": "挂单策略未接线（pending store 不存在）"})

        try:
            from ..trading.engine import MAX_PLACE_ATTEMPTS
        except Exception:                      # noqa: BLE001
            # ★ 2026-12-17 S4：重试上限 12→3（与 engine.MAX_PLACE_ATTEMPTS 单一来源，
            #   这里只是 import 失败时的兜底，必须跟着改）。
            MAX_PLACE_ATTEMPTS = 3

        limit = max(1, min(int(request.args.get("limit", 8) or 8), 40))
        now = _now_ms()

        # risk 事件：只取最近 6 小时，够覆盖一条计划的完整寿命。
        risks = []
        if tdb is not None:
            try:
                risks = tdb.recent_risks(limit=500, since_ts=now - 6 * 3600 * 1000)
            except Exception:                  # noqa: BLE001
                risks = []

        try:
            # ★ 必须用 `recent()`（按 updated_ts 倒序），不能用 `all()` ——
            #   `all()` 是按 bar_ts **升序**取，`all(400)` 拿到的是最老的 400 条，
            #   这块面板会稳定显示几天前那批早已结束的计划。
            rows = store.recent(limit=max(limit * 3, 24)) or []
        except Exception:                      # noqa: BLE001
            rows = []

        # 只保留最近的、有过程可看的那几行（`recent()` 已按"最后有动静"排好）
        rows = rows[:limit]

        # ★★ 2026-12-05：把**下单数量（BTC）**接进执行链路。
        #
        # 用户原话：「执行链路看不到做多做空的BTC数量」。
        # 在此之前这条面板只显示方向/时间/判定/价格，唯独没有「多少张」——
        # 而「这笔要做多大」是执行链路里最该一眼看到的东西之一。
        #
        # 为什么数量不在 `store` 里：`pending_theses` 根本没有 qty 列
        # （`thesis.py` 里也没有 size 字段）。数量是在挂单那一刻由
        # 风险预算算出来的，只存在于**交易所那张单**上。所以这里不自己
        # 推算（推算＝造第二个事实源），而是去账户快照里读交易所的数：
        #   ① 还没成交 → 按 `AI-pend-<tid>` 的 client_id 找那张挂单；
        #   ② 已成交   → 按方向找持仓数量。
        _qty_by_cid, _qty_by_side = {}, {}
        #: ★★ 2026-12-10（T224）：**交易所上那张单**本身，按 client_id 精确索引。
        #:
        #:   用户原话：「生产有一条 47870.8 的挂单，但是在执行链路看不到？
        #:             我想取消来着！」
        #:   那张单是 SELL STOP（条件单），价格只存在于交易所上 ——
        #:   面板原来只显示「计划的入场价」（order_price），于是看到 47870.8
        #:   的人无法确认它属于哪条计划，也无法确认它是条件单还是限价单。
        #:   ★ 不自己推算价格：价格只能来自交易所那张单，推算就是第二个事实源。
        _order_by_cid = {}
        # ★★ 2026-12-08（回归测试抓到的既有缺陷）：这里原来是
        #   "只在账户模块存在时才定义 _pcd"，而下面每条计划都要读它 ——
        #   于是**账户模块没起**（纸面模式/只采集）时，执行链路整条接口
        #   500（UnboundLocalError），页面显示"读不到执行链路"。
        #   实盘 live 有账户镜像，所以生产上看不到；一换模式就炸。
        #   默认值必须是 None（"不知道数量"），不是 0.0（"数量是零"）。
        _pcd = None
        _acct = current_app.config.get("ACCOUNT")
        if _acct is not None:
            try:
                from ..trading.engine import pending_client_id as _pcd
            except Exception:                  # noqa: BLE001
                _pcd = None
            try:
                _snap = dict((_acct.snapshot() or {}))
                for _o in (_snap.get("orders") or []):
                    _cid = str(_o.get("client_id") or "")
                    _q = abs(float(_o.get("qty") or 0.0))
                    if _cid and _q > 0:
                        _qty_by_cid[_cid] = _q
                        _order_by_cid[_cid] = {
                            "order_id": str(_o.get("order_id") or ""),
                            "type": str(_o.get("type") or ""),
                            "price": float(_o.get("price") or 0.0),
                            "stop_price": float(_o.get("stop_price") or 0.0),
                            "qty": round(_q, 6),
                        }
                for _p in (_snap.get("positions") or []):
                    _sd = str(_p.get("side") or "").upper()
                    _q = abs(float(_p.get("qty") or 0.0))
                    if _sd and _q > 0:
                        _qty_by_side[_sd] = _q
            except Exception:                  # noqa: BLE001
                logger.debug("[执行链路] 取数量失败，按未知处理", exc_info=True)

        # ★★ 2026-12-08：终态行要有**钱**（胜/负 + 多少 U）。
        #   计划的"已止盈/已止损"是规则口径，用户问的是盈亏口径 ——
        #   两句话都对，但不能拿前一句去顶后一句。
        _pnl_by_tid = _thesis_pnl_map(
            tdb, [str(r.get("thesis_id") or "") for r in rows])

        items = []
        for r in rows:
            tid = str(r.get("thesis_id") or "")
            try:
                acts = store.actions(tid) or []
            except Exception:                  # noqa: BLE001
                acts = []
            it = _exec_flow_one(tid, r, acts, risks, now,
                                MAX_PLACE_ATTEMPTS)
            # 数量：**只认挂单 client_id 的精确匹配**（2026-12-09 起不再退回持仓量）。
            _q = 0.0
            if _pcd is not None:
                try:
                    _q = _qty_by_cid.get(_pcd(tid), 0.0)
                except Exception:              # noqa: BLE001
                    _q = 0.0
            # ★★ 2026-12-09（用户现场反馈）：**不再退回持仓量**。
            #
            #   原来的回退逻辑是：挂单 `client_id` 匹配不到就按方向取
            #   `_qty_by_side` —— 也就是**把当前持仓量当成这张计划的下单量**
            #   显示。现场后果：一张从没挂出去过的计划，卡片上写着
            #   「做多 0.1 BTC」，而那 0.1 其实是用户自己的持仓。
            #   按 100U 本金 / 48077 算，0.1 BTC 名义约 4807U（≈48 倍），
            #   真按这个量下单是不可能的 —— 反过来说明它就是错的值。
            #
            #   这两个数是**两件事**：计划的量在挂单成功后才存在于交易所，
            #   拿持仓量顶替等于用「账户事实」冒充「计划意图」。认不出来
            #   就留 0，由前端显示「—」，那才是诚实的。

            it["qty"] = round(_q, 6)

            # ★★ 2026-12-10（T224）：「这张计划在交易所上对应哪张单」。
            #   判定抽成模块级 `_working_order_of()`，这样它可以在没有 Flask、
            #   没有引擎、没有真钱的情况下被单独钉住（本文件已经有太多
            #   「推导写在路由里 → 只能靠真跑才发现错」的教训）。
            it["working"] = _working_order_of(tid, _order_by_cid, _pcd)
            it["stoppable"] = _stoppable_of(r)
            it["manual_stop_ts"] = int(r.get("manual_stop_ts") or 0)
            # 盈亏只对**终态**有意义：在途/被拦的计划还没有结果，
            # 给它一个 0 就是拿"还没发生"冒充"没赚没亏"。
            if not it.get("terminal"):
                # 在途/被拦的计划还没有结果。给它 0 就是拿「还没发生」
                # 冒充「没赚没亏」。
                it["pnl"] = None
            else:
                _rec = _pnl_by_tid.get(tid)
                if _rec is not None:
                    it["pnl"] = _pnl_payload(_rec)
                else:
                    # 2026-12-08：成交表里配不上（trades.thesis_id 是今天
                    # 才加的列，历史成交全是空串）-> 回退到 thesis 行自带
                    # 的结局（state / exit_price / net_r / priced）。
                    it["pnl"] = _thesis_row_pnl(r, _q)
            items.append(it)
        return jsonify({"items": items, "now": now,
                        "max_attempts": MAX_PLACE_ATTEMPTS})

    def _live_armed_by_variant():
        """当前**真实在管**的预期条数，按变体名分组。

        ★★ 2026-12-08（用户实测：把「2 张单」看成「69 张单」）。

          策略塔原来那句「在管 N 单」是前端数**决策行**得来的：
          `account_flow.js` 里 `action === "pending"` 的行数。
          可引擎每 5 分钟就写一轮「N 条预期在管」，同一张单会被记成
          几十行 —— 实测 2 张单被显示成「在管 69 单」。

          这不是小数错：它会让人以为有 69 笔仓位在跑，而真实在途是 0。
          用户就是被这个数字带偏的，所以数字必须回到**唯一事实来源**
          —— `pending_theses` 里还没进终态的那些（`store.live()`，
          终态名单也只从 `thesis.TERMINAL_STATES` 来，不在这里再拄一份）。

        读不到就跟「没有」区分开：返回 None，前端显示「--」，
        绝不返回建好的 0（那会把「查不到」冒充成「确实是零」）。
        """
        store = getattr(engine, "pending", None) if engine is not None else None
        if store is None:
            return None
        try:
            rows = store.live(limit=500) or []
        except Exception:                      # noqa: BLE001
            logger.debug("[策略塔] 取在管预期失败，按未知处理", exc_info=True)
            return None
        out = {}
        for r in rows:
            # 变体名必须走唯一判据（`variant_label`）—— 按 kind 分组会把
            # 镜像方向整批并进基准方向而**不报错**（ZERO-5 踩过）。
            try:
                from ..trading.pending_plan import variant_label as _vl
                lab = _vl(SimpleNamespace(
                    kind=str(r.get("kind") or ""),
                    direction=str(r.get("direction") or "")))
            except Exception:                  # noqa: BLE001
                lab = str(r.get("kind") or "")
            out[lab] = out.get(lab, 0) + 1
        out["_total"] = len(rows)
        return out

    @app.get("/api/trade/scan_stats")
    def trade_scan_stats():
        """最近几轮挂单扫描的拒绝统计（策略塔用）。

        ★ 2026-12-03：在此之前「为什么空转」只存在于日志字符串里，
          前端只能显示「空转」一个笼统标签，而「没形态 / 被窗口闸拦 /
          开关没开」三者的处置完全不同（等 / 拆闸 / 改配置）。
          实测就是这样漏掉了「区间反包延续」两天的真 bug。
        """
        if tdb is None:
            return jsonify({"error": "no trade db"}), 404
        return jsonify({"rounds": tdb.recent_scan_stats(
            int(request.args.get("limit", 1))),
            "live": _live_armed_by_variant()})

    @app.get("/api/trade/trades")
    def trade_trades():
        if tdb is None:
            return jsonify({"error": "no trade db"}), 404
        return jsonify({"trades": tdb.closed_trades(int(request.args.get("limit", 100)))})

    @app.get("/api/trade/equity")
    def trade_equity():
        if tdb is None:
            return jsonify({"error": "no trade db"}), 404
        return jsonify({"curve": tdb.equity_curve(int(request.args.get("limit", 1000)))})

    # ---------- 真实持仓回合（第 130 轮）----------
    # 数据来自交易所 userTrades，不是 trades 表。两套账要能各自看，
    # 看板这边只读 live_rounds，不去 join trades —— join 就等于把
    # 「引擎记的那笔」和「交易所真正发生的那笔」抹成一个数，
    # 而它们对不上这件事本身就是最该被看见的信息。
    @app.get("/api/live/rounds")
    def live_rounds_api():
        if tdb is None:
            return jsonify({"error": "no trade db"}), 404
        limit = int(request.args.get("limit", 20))
        return jsonify({
            "rounds": tdb.recent_live_rounds(limit),
            "summary": tdb.live_rounds_summary(limit),
        })

    @app.post("/api/live/rounds/refresh")
    def live_rounds_refresh():
        """手动触发一次真账同步。

        为什么需要它：对账心跳是 300 秒一次，用户刚平完仓想马上看到
        这一单的分数，等 5 分钟等于没这个功能。
        """
        eng = current_app.config.get("ENGINE")
        lp = current_app.config.get("LOOP")
        if eng is None or lp is None:
            return jsonify({"ok": False,
                            "error": "引擎未运行或事件循环不可用"}), 503
        # ★ B10（2026-12-08 审计）：这条端点在 waitress 工作线程里**阻塞**等
        #   事件循环跑完。waitress 只有 8 个线程，几个并发请求就能把看板和
        #   /api/* 全部占死。加一个进程内单飞锁：同一时刻只允许一个请求在等，
        #   其余立刻 429，不再陪着一起阻塞。
        import threading as _th
        _lk = globals().setdefault("_LEDGER_SYNC_LOCK", _th.Lock())
        if not _lk.acquire(blocking=False):
            return jsonify({"ok": False,
                            "error": "上一次刷新真账还没结束，请稍后"}), 429
        try:
            import asyncio as _aio
            fut = _aio.run_coroutine_threadsafe(eng._sync_live_ledger(), lp)
            fut.result(timeout=20)
        except Exception as e:
            logger.warning("手动刷新真账失败: %s", str(e)[:160])
            return jsonify({"ok": False, "error": str(e)[:160]}), 502
        finally:
            _lk.release()
        return jsonify({"ok": True})

    # ---------------------------------------------- 人工终止（T218）
    @app.get("/api/pending/live")
    @_login_required
    def pending_live():
        """还没进终态的计划 —— 看板按钮要知道能对哪几条动手。

        ★ 只返回判定所需的少数几列。整行太大，而且一旦前端拿到全部字段，
          就会有人在页面里自己算状态 —— 状态的判定权在状态机。
        """
        eng = current_app.config.get("ENGINE")
        if eng is None or getattr(eng, "pending", None) is None:
            return jsonify({"ok": False, "error": "引擎未运行"}), 503
        try:
            rows = eng.pending.live(limit=50)
        except Exception as e:
            return jsonify({"ok": False, "error": str(e)[:160]}), 500
        out = []
        for r in rows or ():
            filled = int(r.get("filled_ts") or 0) > 0
            out.append({
                "thesis_id": str(r.get("thesis_id") or ""),
                "kind": str(r.get("kind") or ""),
                "side": str(r.get("side") or ""),
                "state": str(r.get("state") or ""),
                "bar_ts": int(r.get("bar_ts") or 0),
                "order_price": float(r.get("order_price") or 0),
                "filled": filled,
                # 已成交的不给终止按钮（按用户决定：只终止计划、不平仓），
                # 但把事实显示出来，别让人以为按钮坏了。
                "stoppable": _stoppable_of(r),
                "manual_stop_ts": int(r.get("manual_stop_ts") or 0),
            })
        return jsonify({"ok": True, "rows": out})

    @app.post("/api/pending/thesis/stop")
    @_login_required
    def pending_thesis_stop():
        """★ 人工终止一条计划。只终止计划，**不平仓**（用户 2026-12-10 决定）。

        为什么不在这里写撤单逻辑：撤单要 client_id 口径、要区分"撤失败可能是
        已成交"、要按事实落终态 —— 那些交易所知识全仓只有 engine.manual_stop
        有一份。这里只做：读参数、投递、把结果原样告诉人。

        ★ 原因必填：留痕如果只有"人工终止"四个字，三个月后没人知道为什么。
        """
        eng = current_app.config.get("ENGINE")
        lp = current_app.config.get("LOOP")
        if eng is None or lp is None:
            return jsonify({"ok": False, "error": "引擎未运行或事件循环不可用"}), 503
        body = request.get_json(silent=True) or {}
        tid = str(body.get("thesis_id") or "").strip()
        reason = str(body.get("reason") or "").strip()
        if not tid:
            return jsonify({"ok": False, "error": "thesis_id 不能为空"}), 400
        if not reason:
            return jsonify({"ok": False, "error": "原因必填（会写进留痕）"}), 400
        # 单飞：别让几个并发请求把 waitress 的工作线程全堵在同一个计划上。
        import threading as _th
        _lk = globals().setdefault("_MANUAL_STOP_LOCK", _th.Lock())
        if not _lk.acquire(blocking=False):
            return jsonify({"ok": False, "error": "上一次终止还在处理，请稍候"}), 429
        try:
            import asyncio as _aio
            fut = _aio.run_coroutine_threadsafe(
                eng.manual_stop(tid, reason, operator="看板"), lp)
            res = fut.result(timeout=15)
        except Exception as e:
            logger.warning("人工终止失败: %s", str(e)[:160])
            return jsonify({"ok": False, "error": str(e)[:160]}), 502
        finally:
            _lk.release()
        code = 200 if res.get("ok") else 409
        return jsonify(res), code

    @app.get("/api/guard")
    def guard_state():
        if guard is None:
            return jsonify({"error": "no guard"}), 404
        ok, why = guard.can_open()
        st = guard.snapshot()
        st["can_open"] = ok
        st["block_reason"] = why
        return jsonify(st)

    @app.post("/api/guard/reset")
    def guard_reset():
        if guard is None:
            return jsonify({"error": "no guard"}), 404
        guard.reset("人工复位（看板按钮）")
        return jsonify({"ok": True})

    @app.post("/api/guard/release-mismatch")
    def guard_release_mismatch():
        """解除「账实不符」硬停 —— **先对账对齐，再放行**。

        ★ 为什么不是「点一下就把闸抬起来」（用户 2026-12-02 要求的功能）：

          硬停的含义是「我们不知道真实敞口」。用户手工做 T 造成的错配，
          账其实是能对齐的（同一轮里就会接管并算出加权价）——
          那种情况该让他一键放行；但如果账**对不齐**，放行就等于
          既不知道敞口、又允许继续下注。

          所以这个端点做三件事，缺一不可：
            1. 强制跑一次对账（`reconcile_live`），把本地账按交易所修对；
            2. **对账期间只要又报了一次硬停（halt_ts 变了）就拒绝** ——
               那说明账没对齐（来源不明/我方漏账），人还是得看；
            3. 只清硬停四件套，峰值基线一概不动（见 `release_mismatch`）。

        ★ 为什么用 halt_ts 变化当判据：`_halt_hard` 每次都刷新 halt_ts。
          对账成功时它不会再报，halt_ts 保持旧值 → 可以放行。
          这比事后自己去比「持仓相不相等」可靠 —— 那段比较逻辑
          已经在 `_reconcile_positions` 里写过一遍了，重写一份就是
          「同一概念两处计算」，迟早两边判得不一样。
        """
        if guard is None:
            return jsonify({"error": "no guard"}), 404
        eng = current_app.config.get("ENGINE")
        lp = current_app.config.get("LOOP")
        # 用 getattr 取而不是 guard.st.xxx：守卫在测试/降级环境下可能是替身，
        # 少一个属性就让端点 500，比「读不到就当没有」糟得多。
        _st = getattr(guard, "st", None)
        _halt_ts_before = int(getattr(_st, "halt_ts", 0) or 0)
        reconciled = None
        err = ""
        # ★ B10：与「刷新真账」共用一把单飞锁（两者都在等同一个事件循环，
        #   一起阻塞会把 waitress 的 8 个工作线程占死）。抢不到锁就立刻 429，
        #   不再陪着一起等。
        import threading as _th2
        _lk2 = globals().setdefault("_LEDGER_SYNC_LOCK", _th2.Lock())
        if not _lk2.acquire(blocking=False):
            return jsonify({"ok": False, "reconciled": False,
                            "error": "另一项对账正在进行，请稍后重试"}), 429
        try:
            if eng is not None and lp is not None:
                try:
                    import asyncio as _aio
                    fut = _aio.run_coroutine_threadsafe(eng.reconcile_live(), lp)
                    # ★ A3（2026-12-08 审计）：`fut.result()` 不抛异常**不等于**
                    #   对账跑过。`reconcile_live` 在上一轮还没结束时是**正常返回**，
                    #   旧代码正是拿「没抛异常」当「对账通过」，于是在一次对账都没做
                    #   的情况下也会清掉「账实不符」硬停。
                    #   现在只认它回传的 True。老引擎（返回 None）按「没对账」处理 ——
                    #   宁可多拦一次，也不许在不知道敞口时放开下注。
                    reconciled = (fut.result(timeout=60) is True)
                    if not reconciled:
                        err = "本轮对账被跳过（上一轮尚未结束）"
                except Exception as e:                   # noqa: BLE001
                    reconciled = False
                    err = str(e)[:160]
                    logger.warning("解除前强制对账失败: %s", err)
            if reconciled is not True:
                # ★ 没真对账就不许放行。返回 409 而不是静默清闸，
                #   并明确告诉用户「再来一次」——这才是可操作的信息。
                return jsonify({"ok": False, "reconciled": False,
                                "error": "未能完成对账，硬停保持不变，请稍后重试",
                                "detail": err,
                                "halt_reason": getattr(_st, "halt_reason", "")}), 409
            _halt_ts_after = int(getattr(_st, "halt_ts", 0) or 0)
            if _halt_ts_after and _halt_ts_after != _halt_ts_before:
                return jsonify({"ok": False, "reconciled": reconciled,
                                "error": "对账后仍然不一致（闸又报了一次），"
                                         "请先核查持仓再解除",
                                "halt_reason": getattr(_st, "halt_reason", ""),
                                "detail": err}), 409
            ok, why = guard.release_mismatch(
                "账户看板按钮" + ("（对账已通过）" if reconciled else ""))
            return jsonify({"ok": ok, "reason": why, "reconciled": reconciled,
                            "can_open": guard.can_open()[0]}), (200 if ok else 409)
        finally:
            _lk2.release()

    @app.get("/api/journal")
    def journal_list():
        if journal is None:
            return jsonify({"entries": []})
        return jsonify({"entries": journal.recent(int(request.args.get("limit", 60)))})

    # ---------------- 区间演化（v11 四线）----------------
    #
    # 页面公开、数据要令牌——与 /api/* 的既有约定一致（见 before_request）。
    @app.get("/range")
    def range_page():
        return send_from_directory(str(STATIC_DIR), "range.html")

    @app.get("/config")
    def config_page():
        return send_from_directory(str(STATIC_DIR), "config.html")

    def _range_symbol() -> str:
        return request.args.get("symbol") or cfg.trading.symbol

    @app.get("/api/range/evo")
    def range_evo():
        """一次给齐画图三件套：K 线、四线、事件。

        分三个端点会让前端要发三次请求并自己对齐时间轴，
        而这三者本来就必须落在同一个 ts 上才有意义。
        """
        if range_db is None:
            return jsonify({"error": "range_db 未注入"}), 503
        sym = _range_symbol()
        # 畸形参数必须 400，不能 500。
        # 曾因为在 query string 里拼错（?symbol=X&days=7?token=Y）就抛
        # ValueError -> 500，运维看到 500 会去查服务，而问题只在参数上。
        try:
            days = int(request.args.get("days", 14))
        except (TypeError, ValueError):
            return jsonify({"error": "days 必须是整数，收到 %r"
                            % request.args.get("days")}), 400
        days = max(1, min(days, 120))
        states = range_db.states(sym)
        bars = range_db.bars_1h(sym)
        events = range_db.events(sym)
        # 未完成的那根 1h：库里没有（故意不写，见 range/live.py），
        # 这里现算一次附在尾部，页面才能看到"跳动的最后一根"。
        tail = None
        try:
            from ..range.live import compute as _rcompute
            mk = current_app.config.get("MARKET_STORE")
            _s, _e, tail = _rcompute(range_db, mk, sym,
                                     forming=_forming_1h(sym))
        except Exception as e:
            logger.warning("算未完成 1h 失败: %s", str(e)[:120])
            tail = None
        if not states and not bars:
            return jsonify({"ok": True, "symbol": sym, "empty": True,
                            "bars": [], "states": [], "events": [],
                            "hint": "该品种暂无区间数据（先跑回填）"})
        # 只回传窗口内的数据；窗口按最后一根的 ts 往前推
        last = max([r[0] for r in states] + [r[0] for r in bars])
        since = last - days * 86400 * 1000
        return jsonify({
            "ok": True, "symbol": sym, "empty": False,
            "bars": [r for r in bars if r[0] >= since],
            "states": [r for r in states if r[0] >= since],
            "events": [r for r in events if r[0] >= since],
            "tail": tail,
        })

    @app.get("/api/range/asof")
    def range_asof():
        """给指定时间，回答「当时区间是什么」。

        when 支持 "YYYY-MM-DD HH:MM"（北京时区）或 UTC 毫秒。
        这是功能型入口：不看现在，只看那一刻。
        """
        if range_db is None:
            return jsonify({"error": "range_db 未注入"}), 503
        sym = _range_symbol()
        when = (request.args.get("when") or "").strip()
        if not when:
            return jsonify({"error": "缺少 when 参数（如 2026-10-23 00:00）"}), 400
        try:
            if when.isdigit():
                ts = int(when)
            else:
                from ..range import engine as _E
                ts = _E.lab(when)
        except Exception as e:
            return jsonify({"error": "时间格式无法解析: %s (%s)" % (when, e)}), 400
        got = range_db.state_at_dict(sym, ts)
        if got is None:
            return jsonify({"ok": False, "error": "该时间点之前没有区间数据",
                            "when": when}), 404
        return jsonify({"ok": True, "requested": when, "symbol": sym, "state": got})

    # ---------------- 仓位参数配置（实时生效）----------------
    @app.get("/api/config/sizing")
    def config_sizing_get():
        if settings is None:
            return jsonify({"error": "settings 未注入"}), 503
        s = settings.sizing()
        # 带参数时是「试算」：页面调参过程中实时预览四行派生，
        # 但仍由 Python 侧计算——绝不在 JS 里重写一遍公式（两套公式必然分叉）。
        try:
            if request.args.get("capital") is not None:
                p = settings.preview(float(request.args["capital"]),
                                     float(request.args["risk_pct"]),
                                     float(request.args["leverage"]))
            else:
                p = settings.preview(s["sizing.capital"], s["sizing.risk_pct"],
                                     s["sizing.leverage"])
        except (TypeError, ValueError, KeyError) as e:
            p = {"ok": False, "error": "试算参数不完整: %s" % e}
        return jsonify({"ok": True, "sizing": s, "derived": p,
                        "strategy": settings.strategy(),
                        "live": {"risk_pct": cfg.trading.risk_pct,
                                 "max_leverage": cfg.trading.max_leverage,
                                 "paper_balance": cfg.trading.paper_balance,
                                 "surprise_pts": cfg.trading.surprise_pts}})

    @app.post("/api/config/sizing")
    def config_sizing_post():
        """改三个数：本金 / 每笔风险% / 杠杆。

        校验委托 settings.validate（最终落到 SizingConfig.__post_init__），
        非法值一律 400 并原样回传原因，不静默夹取——静默夹取会让用户
        以为自己设的是 A，实际生效的是 B。
        """
        if settings is None:
            return jsonify({"error": "settings 未注入"}), 503
        body = request.get_json(silent=True) or {}
        try:
            capital = float(body.get("capital"))
            risk_pct = float(body.get("risk_pct"))
            leverage = float(body.get("leverage"))
        except (TypeError, ValueError):
            return jsonify({"ok": False, "error": "capital / risk_pct / leverage 必须是数字"}), 400

        ok, why = settings.set_sizing(capital, risk_pct, leverage)
        if not ok:
            return jsonify({"ok": False, "error": why}), 400

        # ★ 惊喜K线阈值：**可选**。不传就不动它 ——
        #   老调用方（脚本/旧页面）只传三个数，不能因为它们没传就把用户
        #   在页面上设好的 1200 静默改回 500。但传了就必须合法：非法一律 400。
        if body.get("surprise_pts") is not None:
            ok2, why2 = settings.set_surprise(body.get("surprise_pts"))
            if not ok2:
                return jsonify({"ok": False, "error": why2}), 400

        applied = settings.apply_to(cfg.trading)
        logger.info("仓位参数已改并生效: %s", applied)
        p = settings.preview(capital, risk_pct, leverage)
        return jsonify({"ok": True, "sizing": applied, "derived": p,
                        "strategy": settings.strategy(),
                        "live": {"risk_pct": cfg.trading.risk_pct,
                                 "max_leverage": cfg.trading.max_leverage,
                                 "paper_balance": cfg.trading.paper_balance,
                                 "surprise_pts": cfg.trading.surprise_pts}})

    # ---------- 后台（带登录）----------
    # 与公开的 /、/range、/config 并存，互不影响：
    # 公开页靠 ?token=，后台靠 session。换掉根路径会让运维正在用的页面当场失效，
    # 所以先加、再切，两步走。
    from .auth import auth_bp
    from .dashboard import dash_bp
    from .live import live_bp

    app.secret_key = (os.environ.get("AI_SECRET_KEY")
                      or cfg.web.auth_token
                      or "ai-trader-dev-only-secret")
    if not os.environ.get("AI_SECRET_KEY") and not cfg.web.auth_token:
        logger.warning("AI_SECRET_KEY 与 AI_WEB_TOKEN 都为空，session 用开发默认密钥——"
                       "任何人都能伪造登录态，生产必须设置其中之一")

    app.config["CFG"] = cfg
    app.config["FEED"] = feed
    app.config["TDB"] = tdb
    app.config["GUARD"] = guard
    app.config["SETTINGS"] = settings
    app.config["RANGE_DB"] = range_db

    app.register_blueprint(auth_bp)
    app.register_blueprint(dash_bp)
    app.register_blueprint(live_bp)
    # K 线演化的只读回看接口。单独一个蓝图，是因为它读的是 **kbar.db**
    # 而不是实时行情：两套数据源混在一个蓝图里，迟早有人把演化数据
    # 当成"现在的行情"用。
    app.register_blueprint(kbar_bp)

    # ---------------- 决策流看板（第 131 轮）----------------
    #
    # 为什么要有这一页：`decisions` 表每根 K 线都写一行（开仓/平仓/等待/跳过/
    # 观望全记），但此前**没有任何页面读它** —— `/api/trade/decisions` 是个孤儿
    # 接口，返回的 JSON 没有消费者。后果是「系统不停、决策不止」这件事在 Web 端
    # 完全看不见：要知道系统为什么没开仓，只能登服务器翻库。
    #
    # 只新增、不改任何现有路由：路径取 /decisions（不是 /admin/decisions），
    # 因为 dashboard.py 正被另一条线改，蓝图里加不了；这里自己挂 login_required，
    # 效果与 /admin/* 一致（未登录 302 到登录页）。
    #
    # 页面里的令牌：该页与 /admin/* 一样需要登录，令牌只为它内部轮询
    # /api/* 用（before_request 对所有 /api/* 要令牌）。匿名可访问的 / 与
    # /static/* 不掺这个 —— 那边的红线是「令牌不能进公开页面 HTML」。
    # （_login_required 已在工厂开头 import，见那里的注释）

    @app.get("/decisions")
    @_login_required
    def decisions_page():
        return render_template(
            "dash_decisions.html",
            token=getattr(cfg.web, "auth_token", "") or "")

    def _sizing_view(s):
        """把 4 个仓位参数算成页面要显示的全部派生量。

        必须是服务端算：页面显示的数和闸门实际用的数，
        一定要出自同一份 sizing.derive()。前端重算一遍迟早分叉。
        """
        try:
            from ..trading.sizing import SizingConfig, derive
            c = SizingConfig(capital=float(s.get("sizing.capital", 0) or 0),
                             risk_pct=float(s.get("sizing.risk_pct", 0) or 0),
                             leverage=float(s.get("sizing.leverage", 0) or 0))
            d = derive(c)
            return {"capital": c.capital, "risk_pct": c.risk_pct,
                    "leverage": c.leverage,
                    "risk_per_trade": d.risk_per_trade,
                    "liq_distance_pct": d.liq_distance_pct,
                    "max_stop_distance_pct": d.max_stop_distance_pct,
                    "margin_cap_amount": d.margin_cap_amount,
                    "lives": d.lives}
        except Exception:
            # 参数非法时页面不能瞎算，也不该 500。给一组 0 并让模板显示出来。
            logger.warning("仓位派生计算失败", exc_info=True)
            return {"capital": 0.0, "risk_pct": 0.0, "leverage": 0.0,
                    "risk_per_trade": 0.0, "liq_distance_pct": 0.0,
                    "max_stop_distance_pct": 0.0, "margin_cap_amount": 0.0,
                    "lives": 0}

    @app.context_processor
    def _inject_globals():
        """模板里统一可用的几个值，避免每个视图重复传。"""
        s = {}
        try:
            if settings is not None:
                s = settings.sizing()
        except Exception:
            s = {}
        return {
            "cfg_token": getattr(cfg.web, "auth_token", "") or "",
            "shop_capital": s.get("sizing.capital", 0.0),
            "shop_risk": s.get("sizing.risk_pct", 0.0),
            "shop_lev": s.get("sizing.leverage", 0.0),
            "shop_lives": int(s["sizing.capital"] // max(1.0, s["sizing.capital"]
                            * s["sizing.risk_pct"] / 100.0))
                          if s.get("sizing.capital") else 0,
            "sz": _sizing_view(s),
            "shop_surprise": (settings.strategy().get("strategy.surprise_pts", 0.0)
                              if settings is not None else 0.0),
            "shop_mode": cfg.trading.mode,
            "shop_strategy": cfg.trading.strategy,
            "shop_market": cfg.trading.exec_market,
        }

    return app
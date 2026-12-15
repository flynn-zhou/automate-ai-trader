# -*- coding: utf-8 -*-
"""`pending_theses`：把一条预期（thesis）的推进状态落库，重启能接上。

★ 为什么必须有这张表

  `thesis.run()` 是一条纯函数：给它一段 K，它返回终态。整个生命周期只活在
  一次调用里 —— **生产环境里这不够**：

    · 引擎每根 K 推进一次，两次推进之间进程可能重启；
    · 挂单价已经发出去了（交易所那头有一张真实的单），本地却把状态忘了，
      重启后要么重复挂单（同一笔仓两个止损 → 后触发的把剩仓反向开出去），
      要么永远等一个不存在的「成交」；
    · 纸面模式同理，而且更隐蔽：重启后 `PaperExecutor` 从库里恢复仓位，
      但没人知道那条 thesis 推进到哪了，于是它永远不会被平仓。

★ 幂等怎么做

  不用「重放后去重」（那要求动作可比较、且重放必须逐字一致），而是
  两条更硬的规矩：

    1. **游标**：`next_index` 是「已判过的最后一根 + 1」。续跑从它开始，
       所以同一根 K 不会被判两次。
    2. **动作 id**：每个动作带 `thesis_id:bar_ts:kind` 的稳定 id，
       真的重复了也能在落库时用主键挡住（`INSERT OR IGNORE`）。

  两条加起来，重复推进是**幂等**的；而「跳过一根」比「重复一根」危险得多，
  所以游标只在动作真的落地之后才前移（见 `commit`）。
"""
from __future__ import annotations

import json
import logging
import os
import sqlite3
import time
from typing import Any, Dict, List, NamedTuple, Optional, Sequence, Tuple

logger = logging.getLogger(__name__)

SCHEMA = """
CREATE TABLE IF NOT EXISTS pending_theses (
    thesis_id       TEXT PRIMARY KEY,
    -- 计划本身（重放时要能原样重建 Thesis，所以这些字段必须存全）
    kind            TEXT NOT NULL DEFAULT '',
    direction       TEXT NOT NULL DEFAULT '',
    family          TEXT NOT NULL DEFAULT '',
    order_price     REAL NOT NULL DEFAULT 0,
    stop_price      REAL NOT NULL DEFAULT 0,
    target_price    REAL NOT NULL DEFAULT 0,
    order_type      TEXT NOT NULL DEFAULT 'LIMIT',
    -- 挂单存活时间闸。★ HORIZON-1（2026-12-02）：`horizon_min`（分钟）是
    --   现在的口径；`horizon_bars`（根数）只给 2026-12-02 之前的老行退回旧
    --   语义用。两者**不同时生效**：写了 horizon_min 就把 horizon_bars 清 0。
    --
    --   为什么必须换单位：同一个数字在两条路径上是两个时长 ——
    --   细周期（5m 挂单）12 根 = 60 分钟，粗周期（15m 挂单）12 根
    --   = 180 分钟，**差 3 倍且不报错**。用户口径是 90 分钟，两条都错。
    horizon_min     INTEGER NOT NULL DEFAULT 0,
    horizon_bars    INTEGER NOT NULL DEFAULT 0,
    stale_distance  REAL NOT NULL DEFAULT 0,
    surprise_pts    REAL NOT NULL DEFAULT 0,
    bar_ts          INTEGER NOT NULL DEFAULT 0,
    -- 状态机游标
    state           TEXT NOT NULL DEFAULT 'EXPECTED',
    next_index      INTEGER NOT NULL DEFAULT 0,
    armed_at_bar    INTEGER,
    armed_ref_close REAL,
    -- 挂单那一刻的 5m 子 K 时间戳（成交守卫的主锚点，见 thesis.step）
    --
    -- ★ 2026-11-25 补：这一列以前**不存在**，`armed_at_sub_ts` 只活在内存里，
    --   重启/重建 `Thesis` 后永远是 None，于是守卫的时间戳分支在生产是
    --   死代码 —— 只剩 `armed_at_bar` 这个**数组下标**在扛。
    --   下标会随缓冲前移而漂移（事故现场就是 next_index 被重算到 386
    --   而 armed_at_bar 是 399），时间戳不会。所以必须落库。
    armed_at_sub_ts INTEGER,
    -- 挂单那一刻**粗周期那根**的 open_time（成交守卫的兜底锚点）
    --
    -- ★★★ 2026-11-26 补（FREEZE-1，真钱事故根因）：
    --   粗粒度 arming 分支（thesis.py 的「粗周期确认」那条）**从来不设**
    --   `armed_at_sub_ts`，只设 `armed_at_bar = i`。于是成交守卫退回下标比较
    --   `i <= armed_at_bar`。而粗粒度挂单一定发生在**当前最新那根 15m**
    --   收盘时，也就是 `armed_at_bar` 恒等于缓冲末尾下标（400 根缓冲 → 399）。
    --   deque 每来一根新 K 整体左移，399 永远指着队尾 →
    --   **每一根都被 `i <= 399` 跳过，成交永远判不出来**，状态机永久停在
    --   ARMED，`_close_position`（止损/止盈/保本棘轮/恐慌盘/缩量停滞）
    --   一次都进不去。生产实证：上涨三引线|down|1795656300000 自 11-26
    --   01:57 成交到 17:00 仍是 ARMED / filled_ts=0，而交易所那张单
    --   早已 FILLED、引擎已有一笔 0.01 空单 —— 那笔仓当时唯一的出场
    --   只剩交易所地板单，止盈 59487.6 没有任何执行者。
    --   时间戳不会随缓冲滑动而漂移，所以粗粒度锚点也必须落库。
    armed_bar_ts    INTEGER,
    -- 成交那根 **5m** 的开盘时刻（EXIT-1 的锚点）
    --
    -- ★★★ 2026-11-26 补（FREEZE-1 收尾，EXIT-1 的精确锚点一直没落库）：
    --   `thesis.step()` 早就在读 `p.get("fill_bar_ts")`（见 thesis.py 的
    --   「EXIT-1：成交那根的开盘时刻必须跨调用/跨重启传下去」），
    --   但这一列**从来不存在** → `progress_of()` 拿不到 → 那句读是死代码，
    --   恒为 None，于是每一轮都退回引擎的 `_pending_fill_bar_ts()` 推断。
    --
    --   而那个推断只认 `pos.entry_ts`，它自己的 docstring 就写着
    --   「`entry_ts` 是落账那一刻，可能比真实成交晚一根」。晚一根的代价是
    --   锚点晚一根开始找 —— 「收盘跌破」这条判据最坏退化成用下一根的收盘
    --   判跌破，回测与实盘悄悄分叉（不报错、不告警）。
    --
    --   状态机自己「亲眼看到成交」那条路径是**精确**的（`res.fill_bar_ts`），
    --   落库之后重启也还在，引擎的推断降级成兜底。
    fill_bar_ts    INTEGER NOT NULL DEFAULT 0,
    -- 状态机游标的**绝对时间戳**：「已判过的最后一根」的 open_time。
    --
    -- ★★★ 2026-12-02 补（CURSOR-1）：`next_index` 是**滚动缓冲里的下标**，
    --   而缓冲是 `deque(maxlen=400)` —— 每来一根新 K 整体左移，
    --   同一根 K 的下标就小一格。下标不是身份，时间戳才是。
    --
    --   生产实证（12-02 同一条计划，每 5 分钟一轮）：
    --     08:05  真实起点 399      08:10  真实起点 396      09:00  真实起点 395
    --   而每轮落库的都是 `next_index=400`（= 缓冲长度）。于是：
    --     · 写入方认为 400 是「缓冲内的都判完了」（合法终态）；
    --     · 读取方认为 >= len 是「哨兵值泄漏」（脏数据，清回 0 重算）；
    --   两块补丁互相打 —— 每 5 分钟 WARNING 一次，然后从计划那根重扫。
    --   漂移期间中间那几根**从来没被走到**（静默跳根），而
    --   `pending_thesis_store` 自己开篇就写着「跳过一根比重复一根危险得多」。
    --
    --   同一张表里的 `armed_at_bar` 早已因为同样的理由改成时间戳
    --   （`armed_at_sub_ts` / `armed_bar_ts`，见上面两段），游标是漏项。
    --
    --   0 表示「不知道判到哪了」（老行）—— 由引擎退回按计划时间戳定位，
    --   老行第一次步进就会写上真实值，自然迁移。
    next_bar_ts    INTEGER NOT NULL DEFAULT 0,
    -- 成交与出场的事实（引擎侧写，状态机侧只读）
    filled_ts       INTEGER NOT NULL DEFAULT 0,
    -- ★★ 2026-12-15：这一列现在是 Thesis.fill_price 的落库位 ——
    --   **R 宽度与惊喜K基准的锚点**（以前 R 只认 order_price，而成交价
    --   在 F2 修好之后就不再等于计划价了：实测 78115.69 vs 78115.12）。
    --   写入方只有 set_fill()（first-wins，交易所回报的成交价）；
    --   读回来由 thesis_of() 搬进 Thesis。0 = 还没有成交事实。
    filled_price    REAL NOT NULL DEFAULT 0,
    exit_ts         INTEGER NOT NULL DEFAULT 0,
    exit_price      REAL NOT NULL DEFAULT 0,
    net_r           REAL NOT NULL DEFAULT 0,
    -- ★★ PRICED-1（2026-12-03）：`exit_price` 这一列里到底是不是**真价**。
    --
    --   0 = 未定价（交易所查不到成交价，`exit_price` 是**入场价占位**或 0）
    --   1 = 已定价（`exit_price` 是真实平仓成交价）
    --
    --   为什么必须单开一列（这是本项目第十次踩的「同一字段两个语义」）：
    --   原来「价未知」的处理是把**入场价**写进 `exit_price`、`net_r` 记 0。
    --   于是同一列里混着两种东西：真平仓价，和"看起来像平仓价的入场价"。
    --   下游任何读 `exit_price` 的人都没法区分 —— 生产实测
    --   12-01 10:15 那条：`exit_price=59640.00` 与 `order_price` 一模一样，
    --   而 note 里写着「平仓价未知」。同一个 0.0 同时是"打平"和"没记"。
    --
    --   ★ 选列而不是选"写 0"：写 0 会让历史行和「真的平在 0」混在一起，
    --     而且改写了既有语义；加一列是纯增量，老行按 note 回填即可。
    priced          INTEGER NOT NULL DEFAULT 0,
    -- ★★ T217（2026-12-10）：分批止盈的分腿离场明细，JSON 数组。
    --
    --   ''（空串）= 没有分腿信息（老行，以及开关关闭时的新行）。
    --   非空      = [{ts, price, qty}, ...]，按成交先后排列。
    --
    --   为什么不能用单值 `exit_price` 表达分腿出场：
    --   分批止盈是「同一笔仓在几个价位各平一部分」。一旦分腿，
    --   `exit_price` 只能记一个数，而 net_r 必须按**加权**离场价算。
    --   把加权价算完只留结果、丢掉腿，等于把「怎么来的」扔了 ——
    --   这正是本项目反复踩的「同一字段两个语义」的反面：
    --   这里做法是**明细与汇总都留**，汇总可随时由明细重算校验。
    --
    --   ★ 硬不变式（见 weighted_exit_price / validate_exit_legs）：
    --     ① sum(qty) 必须等于开仓量；
    --     ② 单腿时加权价**逐字等于**那一腿的价格（不做任何算术）。
    exit_legs       TEXT NOT NULL DEFAULT '',
    -- ★★ T218（2026-12-10）：**人工终止的粘性标记**。
    --
    --   0 = 没有人工终止过（老行、以及引擎自己判失效的行都走这条）。
    --   >0 = 用户在某毫秒单方面终止过这一条，之后**永远不许再被重算复活**。
    --
    --   为什么必须单独一列，而不是只把 state 写成 CANCELLED：
    --   state 是**状态机算出来的结果**，引擎每轮都会重算并 upsert。
    --   撤单有可能失败（交易所拒、断线），失败时状态会退回 EXPECTED，
    --   于是「人工终止」这件事在库里就消失了 —— 用户以为按过了，
    --   下一轮系统又把单挂出去。这不是显示问题，是**把人的意志丢了**。
    --   所以意图必须与执行结果分开存，且优先级高于状态机。
    manual_stop_ts   INTEGER NOT NULL DEFAULT 0,
    manual_stop_note TEXT NOT NULL DEFAULT '',
    -- 记账
    ambiguous       INTEGER NOT NULL DEFAULT 0,
    note            TEXT NOT NULL DEFAULT '',
    updated_ts      INTEGER NOT NULL DEFAULT 0,
    -- ★★ 2026-12-08（T189 三引线抬价）：追价参数。
    --   0 = 这条 thesis 不追价（老行、非 5m 路径、以及非三引线形态都写 0）。
    --   chase_base_price 是抬价的基准（= 两引线极值 + 10），
    --   chase_step_pts 每 chase_every_bars 根加一次，加到 chase_max_pts 封顶。
    chase_step_pts   REAL NOT NULL DEFAULT 0,
    chase_max_pts    REAL NOT NULL DEFAULT 0,
    chase_base_price REAL NOT NULL DEFAULT 0,
    chase_every_bars INTEGER NOT NULL DEFAULT 1,
    -- ★★ 2026-12-14：平仓后规则参数（0 = 不启用）。见 thesis.Thesis 上的长注释。
    --   不落库的后果与 T189 那次一模一样：引擎每根 K 都从行重建 Thesis，
    --   少一列就退回默认 0 —— 规则**静默失效**，不报错、不告警。
    invalid_close_price REAL NOT NULL DEFAULT 0,
    postfill_stall_bars INTEGER NOT NULL DEFAULT 0,
    -- ★★★ T266（2026-12-14）：「15m回调通道多」的执行语义。
    --
    --   前三列是**形态配置**（谁配了谁生效，空串/0 = 未配置）；
    --   后三列是**运行时状态**（成交之后才写），必须与状态机一一对应 ——
    --   引擎每根 K 都用 `thesis_of(row)` 重建 Thesis，少一列就退回 0：
    --   · 破位止损价丢了 → 仓位裸着开在交易所上（而"止损消失"在日志里
    --     和"没到条件"长得一样）；
    --   · 破位锚点丢了 → 永远数不到第 3 根 5m，有效跌破静默变回"死扛"。
    --   这两件事都是本项目反复出事的形状，所以宁可多三列。
    -- ★★ 2026-12-15（接线）：通道失效线。计划侧的唯一载体是
    --   evidence['invalid_price']，由 to_thesis() 搬进 Thesis.chan_level。
    --   不落库的后果：引擎每根 K 都用 thesis_of(row) 重建 Thesis，
    --   少一列就退回 0 →「3 根 5m 确认有效跌破」与「low_stop 破位止损」
    --   两条出场静默失效（实测 0 次触发），而「没触发」和「没到条件」
    --   在日志里长得一样。
    chan_level       REAL NOT NULL DEFAULT 0,
    chan_exit_mode   TEXT NOT NULL DEFAULT '',
    chan_horizon_bars INTEGER NOT NULL DEFAULT 0,
    chan_stop_price  REAL NOT NULL DEFAULT 0,
    chan_break_ts    INTEGER NOT NULL DEFAULT 0,
    chan_confirm_ts  INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS pending_thesis_actions (
    action_id   TEXT PRIMARY KEY,
    thesis_id   TEXT NOT NULL,
    kind        TEXT NOT NULL DEFAULT '',
    state_after TEXT NOT NULL DEFAULT '',
    bar_ts      INTEGER NOT NULL DEFAULT 0,
    price       REAL NOT NULL DEFAULT 0,
    payload     TEXT NOT NULL DEFAULT '{}',
    applied     INTEGER NOT NULL DEFAULT 0,
    created_ts  INTEGER NOT NULL DEFAULT 0
);

CREATE INDEX IF NOT EXISTS idx_pta_thesis ON pending_thesis_actions(thesis_id);
"""

#: 落库时跟着 thesis 一起存的字段名（顺序即建表顺序）
FIELDS = ("kind", "direction", "family", "order_price", "stop_price",
          "target_price", "order_type", "horizon_bars", "stale_distance",
          "surprise_pts", "bar_ts",
          # ★★ 2026-12-08（T189 三引线抬价）：追价四字段必须落库。
          #   引擎每根 K 都用 `thesis_of(row)` 逐字段重建 Thesis，
          #   少了这几列就退回默认 0 —— 抬价在实盘**静默失效**：
          #   不报错、不告警，只是永远按原价挂着。
          #   这就是「功能实现了但没接线」的典型形态。
          "chase_step_pts", "chase_max_pts", "chase_base_price",
          "chase_every_bars",
          # ★★ 2026-12-14：平仓后两条规则的参数，同样必须落库（同上）。
          "invalid_close_price", "postfill_stall_bars",
          # ★★ T266：「15m回调通道多」的六列（三条配置 + 三条运行时状态），
          #   同一个理由必须落库 —— 见 SCHEMA 里那一段注释。
          "chan_level", "chan_exit_mode", "chan_horizon_bars",
          "chan_stop_price", "chan_break_ts", "chan_confirm_ts",
          # ★★ 2026-12-15：**实际成交价**（R 宽度 / 惊喜K基准的锚点）。
          #
          #   它原来是「只由 set_fill 写、不进 FIELDS」的列。现在进 FIELDS
          #   是为了让 row_of() → add_if_new() 这条**插入**路径也带上它
          #   （否则新行的这一列只靠 NOT NULL DEFAULT 0 兜着，读的人看不出
          #   「这里本该有一个事实」）。
          #
          #   ★ 但 UPDATE 侧绝不能照抄 excluded —— 状态机那侧的 thesis 是
          #     **上一轮**从库里读出来的（fill_price 可能是 0），而成交事实
          #     由 set_fill 单独写。照抄就等于「下一轮 upsert 把成交价抹成 0」，
          #     于是 R 宽度悄悄退回计划价、而且不报错。所以
          #     upsert_thesis() 对这一列用的是「0 不覆盖非 0」的写法。
          "filled_price")


def is_priced_row(row) -> bool:
    """这一行 thesis 的 `exit_price` 是不是**真实平仓价**（而不是占位）。

    ★★ 这是 `priced` 语义的**唯一判定处**（PRICED-1，2026-12-03）。

      为什么要抽成函数：这个判断有两个使用者 ——
        ① `PendingThesisStore._backfill_priced()`（给历史行判）
        ② `DecisionEngine._book_thesis_exit()`（决定能不能用真价覆盖）
      两处各写一份就是"同一事实两个来源"，而它们**必须**一致：
      否则会出现「引擎认为这行未定价该覆盖、回填却认为它已定价」，
      结果是覆盖写进去又被下次启动改回来，来回翻。

      判据（顺序即优先级）：
        ① 有 `priced` 列且为 0/1  → 直接采信（新行都有，最权威）
        ② note 说「未知」/「占位」 → 未定价
        ③ `exit_price <= 0`        → 未定价
        ④ `exit_price == 入场价` 且 `net_r == 0` → 未定价（占位特征）
        ⑤ 其余                      → 已定价

      ★ ④ 为什么要跟 `net_r==0` 联合判：真价恰好回到入场价是**合法**的，
        只有「价==入场价」且「净R==0」才像占位。判错也只是把真价标成
        未定价（保守方向），不会把占位当真价。
    """
    if not row:
        return False
    # ① 有显式列就采信它（`dict.get` 在 SimpleNamespace 转换后的 dict 上也行）
    try:
        if "priced" in row:
            return bool(int(row.get("priced") or 0))
    except (TypeError, ValueError):
        pass
    note = str(row.get("note") or "")
    xp = float(row.get("exit_price") or 0.0)
    nr = float(row.get("net_r") or 0.0)
    entry = float(row.get("filled_price") or 0.0) \
        or float(row.get("order_price") or 0.0)
    if ("未知" in note) or ("占位" in note):
        return False
    if xp <= 0:
        return False
    if entry > 0 and abs(xp - entry) < 1e-9 and abs(nr) < 1e-12:
        return False
    return True


def action_id(thesis_id: str, bar_ts: int, kind: str) -> str:
    """★ 稳定的动作 id。

    为什么要「稳定」而不是 uuid：重启后同一条动作会被重新算出来一次，
    两次必须是同一个 id，否则「已经做过」这件事永远判不出来，
    止损会被平两次（第二次变成反向开仓）。
    """
    return "%s:%d:%s" % (thesis_id, int(bar_ts), kind or "")

# --------------------------------------------------------- 分批止盈（T217 骨架）
#: T217 开关。**默认关** —— 关着时 set_exit 的行为与加这个功能之前逐字一致。
#:
#: 为什么先做成环境变量而不是 config 字段：这一步只跑回测/纸面，还没到
#: 「库里能改、无需重启」那一步。等回测证明分腿本身有正边际，再升级成
#: config 字段（对照 risk_pct_engulf 的成熟度差别，别提前给生产一把能开的枪）。
PARTIAL_EXIT_ENV = "AI_PARTIAL_EXIT"


def partial_exit_enabled() -> bool:
    """分批止盈是否启用。**默认关**（未设置/空/0/false 都是关）。"""
    return str(os.environ.get(PARTIAL_EXIT_ENV, "")).strip().lower() in (
        "1", "true", "yes", "on")


class ExitLeg(NamedTuple):
    """一条分腿离场事实。qty 是**这一腿平掉的量**，不是剩余量。"""

    ts: int
    price: float
    qty: float


def parse_exit_legs(raw: Any) -> List[ExitLeg]:
    """把库里的 exit_legs 文本解析成腿列表。空/坏数据 → []。

    ★ 不抛异常：这一列是**附带信息**，读它的地方（报表、复盘）不该因为
      一行老数据格式不对就整条崩掉。真要严格校验，用 validate_exit_legs。
    """
    if not raw:
        return []
    if isinstance(raw, (list, tuple)):
        items = list(raw)
    else:
        try:
            items = json.loads(str(raw))
        except (ValueError, TypeError):
            logger.warning("exit_legs 不是合法 JSON，按空处理：%r", str(raw)[:80])
            return []
    out: List[ExitLeg] = []
    for it in items or []:
        try:
            if isinstance(it, dict):
                out.append(ExitLeg(int(it.get("ts") or 0),
                                   float(it.get("price") or 0.0),
                                   float(it.get("qty") or 0.0)))
            else:
                out.append(ExitLeg(int(it[0]), float(it[1]), float(it[2])))
        except (TypeError, ValueError, IndexError, KeyError):
            logger.warning("exit_legs 有一条腿读不出来，跳过：%r", it)
    return out


def dump_exit_legs(legs: Sequence[Any]) -> str:
    """腿列表 → JSON 文本。空列表 → ''（与「没有分腿信息」同一个值）。"""
    items = []
    for leg in legs or []:
        if isinstance(leg, ExitLeg):
            items.append({"ts": int(leg.ts), "price": float(leg.price),
                          "qty": float(leg.qty)})
        elif isinstance(leg, dict):
            items.append({"ts": int(leg.get("ts") or 0),
                          "price": float(leg.get("price") or 0.0),
                          "qty": float(leg.get("qty") or 0.0)})
        else:
            items.append({"ts": int(leg[0]), "price": float(leg[1]),
                          "qty": float(leg[2])})
    if not items:
        return ""
    return json.dumps(items, ensure_ascii=False, sort_keys=True)


def validate_exit_legs(legs: Sequence[ExitLeg],
                       total_qty: Optional[float] = None) -> None:
    """校验分腿是否自洽。不合法 → ValueError（**不静默修正**）。

    检查项：
      ① 至少一条腿；
      ② 每腿 price > 0 且 qty > 0（0 量的腿是记账错误，不是「没平」）；
      ③ 给了 total_qty 时：sum(qty) 必须等于它（相对容差 1e-9）。

    ★ 为什么③必须是硬错而不是警告：腿和总量对不上，意味着要么漏记了一腿、
      要么同一腿记了两次。这两种情况加权价都是错的，而加权价直接进 net_r。
      记账错了却继续算，比报错停下来危险得多。
    """
    if not legs:
        raise ValueError("分批止盈至少要一条腿")
    tot = 0.0
    for i, leg in enumerate(legs):
        if not (float(leg.price) > 0):
            raise ValueError("第 %d 腿价格必须 > 0（拿到 %r）" % (i, leg.price))
        if not (float(leg.qty) > 0):
            raise ValueError("第 %d 腿数量必须 > 0（拿到 %r）" % (i, leg.qty))
        tot += float(leg.qty)
    if total_qty is not None:
        want = float(total_qty)
        if want <= 0:
            raise ValueError("开仓量必须 > 0（拿到 %r）" % total_qty)
        if abs(tot - want) > 1e-9 * max(1.0, abs(want)):
            raise ValueError(
                "分腿数量之和 %r 不等于开仓量 %r（差 %r）"
                % (tot, want, tot - want))


def weighted_exit_price(legs: Sequence[ExitLeg]) -> float:
    """按数量加权算离场价。

    ★★ 单腿走**原值返回**，不做任何算术 —— 这是硬不变式，不是优化。

    为什么较真：net_r 是用离场价算出来的。单腿时如果写成
    sum(p*q)/sum(q)，p*q/q 在浮点下不保证还原成 p（例如
    p=0.1, q=3 → 0.30000000000000004/3 = 0.10000000000000001）。
    那样「开关打开但只有一腿」的历史账就会与开关关闭时**差最后几位**，
    而本项目的历史账正是靠「逐字一致」来判定重放是否可信的。
    所以：一腿就直接 return 那一腿的价格。
    """
    if not legs:
        raise ValueError("没有腿就算不出加权离场价")
    if len(legs) == 1:
        return float(legs[0].price)
    tot = 0.0
    acc = 0.0
    for leg in legs:
        q = float(leg.qty)
        acc += float(leg.price) * q
        tot += q
    if tot <= 0:
        raise ValueError("分腿数量之和必须 > 0")
    return acc / tot

class PendingThesisStore:
    """一张表的增删查改。刻意不碰 TradeDB 的连接池 —— 引擎那条写入是
    异步队列、这一条要同步读回，混在一起会互相拖死（第 131 轮 same lesson）。
    """

    def __init__(self, path: str):
        self._path = path
        self._conn = sqlite3.connect(path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.executescript(SCHEMA)
        self._conn.commit()
        self._migrate()

    def _migrate(self) -> None:
        """给**已存在**的库补新列。幂等：重复跑不出错。

        ★ 为什么不能只改 `SCHEMA`：`CREATE TABLE IF NOT EXISTS` 对已经存在的
          表没有任何作用，生产库是 11-25 之前建的，改完 SCHEMA 那一列
          依然不存在 —— 而 `upsert_thesis` 会因为「表里没这列」直接报错。
          所以必须显式 ALTER。

        ★ 为什么用 ALTER 补而不是重建表：补一列可以保留全部历史行
          （这些预期的历史状态是事故复盘和重放量具的输入，不能丢）。
        """
        have = {r[1] for r in self._conn.execute(
            "PRAGMA table_info(pending_theses)")}
        if "armed_at_sub_ts" not in have:
            self._conn.execute(
                "ALTER TABLE pending_theses ADD COLUMN armed_at_sub_ts INTEGER")
            self._conn.commit()
        # ★ FREEZE-1（2026-11-26）：粗周期挂单锚点。缺了这一列，
        #   `upsert_thesis` 会因「表里没这列」直接抛错 —— 而下单路径
        #   上的抛错会变成每轮刷一次 ERROR，所以 SQL 和 ALTER 必须成对。
        if "armed_bar_ts" not in have:
            self._conn.execute(
                "ALTER TABLE pending_theses ADD COLUMN armed_bar_ts INTEGER")
            self._conn.commit()
        # ★ FREEZE-1 收尾（2026-11-26）：EXIT-1 的精确锚点。
        #   与 `armed_bar_ts` 同款 —— SCHEMA 改了但老库不会自动长列，
        #   而 `upsert_thesis` 只要引用了这一列就会「表里没这列」抛错，
        #   抛在下单路径上就是每轮刷 ERROR。SQL 与 ALTER 必须成对。
        #
        #   ★ 这里**不回填**：`fill_bar_ts` 是「成交那根」的锚点，
        #     只能由状态机亲眼看到成交时写出；从 `filled_ts` 或
        #     `pos.entry_ts` 反推都是**猜测**（那正是这次要替掉的坏口径）。
        #     老行保持 0，由引擎的推断兜底 —— 与补列之前的行为一致。
        # ★★ 2026-12-08（T189）：追价四字段。与下面几条同款 ——
        #   SCHEMA 只对新库有效，生产库那张表早就存在，必须显式 ALTER；
        #   而 `upsert_thesis` 的 SQL 一旦引用这四列就会「表里没这列」抛错，
        #   那个抛错发生在下单路径上，会变成每轮一条 ERROR。
        for _col, _ddl in (
                ("chase_step_pts",
                 "ALTER TABLE pending_theses ADD COLUMN "
                 "chase_step_pts REAL NOT NULL DEFAULT 0"),
                ("chase_max_pts",
                 "ALTER TABLE pending_theses ADD COLUMN "
                 "chase_max_pts REAL NOT NULL DEFAULT 0"),
                ("chase_base_price",
                 "ALTER TABLE pending_theses ADD COLUMN "
                 "chase_base_price REAL NOT NULL DEFAULT 0"),
                ("chase_every_bars",
                 "ALTER TABLE pending_theses ADD COLUMN "
                 "chase_every_bars INTEGER NOT NULL DEFAULT 1"),
                ("invalid_close_price",
                 "ALTER TABLE pending_theses ADD COLUMN "
                 "invalid_close_price REAL NOT NULL DEFAULT 0"),
                ("postfill_stall_bars",
                 "ALTER TABLE pending_theses ADD COLUMN "
                 "postfill_stall_bars INTEGER NOT NULL DEFAULT 0"),
                # ★★ T266（2026-12-14）：「15m回调通道多」的执行语义。
                #   与上面几条同款 —— SCHEMA 只对新库有效，生产库那张表
                #   早就存在，必须显式 ALTER；`upsert_thesis` 的 SQL 一旦
                #   引用这几列就会「表里没这列」抛错，而那个抛错发生在
                #   下单路径上，会变成每轮一条 ERROR。
                #
                #   ★ 老行补列后的取值是「未配置 / 没有运行时状态」，
                #     也就是补列之前的行为（这些规则只在 kind 对上时生效）——
                #     向后兼容，不会把别的形态的老计划判错。
                # ★★ 2026-12-15（接线）：通道失效线。不补列 → upsert_thesis 的
                #   SQL 引用它时「表里没这列」抛错，而抛错发生在下单路径上。
                ("chan_level",
                 "ALTER TABLE pending_theses ADD COLUMN "
                 "chan_level REAL NOT NULL DEFAULT 0"),
                ("chan_exit_mode",
                 "ALTER TABLE pending_theses ADD COLUMN "
                 "chan_exit_mode TEXT NOT NULL DEFAULT ''"),
                ("chan_horizon_bars",
                 "ALTER TABLE pending_theses ADD COLUMN "
                 "chan_horizon_bars INTEGER NOT NULL DEFAULT 0"),
                ("chan_stop_price",
                 "ALTER TABLE pending_theses ADD COLUMN "
                 "chan_stop_price REAL NOT NULL DEFAULT 0"),
                ("chan_break_ts",
                 "ALTER TABLE pending_theses ADD COLUMN "
                 "chan_break_ts INTEGER NOT NULL DEFAULT 0"),
                ("chan_confirm_ts",
                 "ALTER TABLE pending_theses ADD COLUMN "
                 "chan_confirm_ts INTEGER NOT NULL DEFAULT 0"),
                # ★★ 2026-12-15：实际成交价（Thesis.fill_price 的落库位）。
                #   这一列在 SCHEMA 里一直有，但它现在进了 FIELDS —— 也就是
                #   upsert_thesis 的 INSERT 列清单会引用它。真有一个比它更老
                #   的库（11-25 之前建的），那条 SQL 就会「表里没这列」抛错，
                #   而抛错发生在下单路径上 = 每轮一条 ERROR。所以 ALTER 与
                #   SQL 成对补齐，和上面几列同一个规矩。
                ("filled_price",
                 "ALTER TABLE pending_theses ADD COLUMN "
                 "filled_price REAL NOT NULL DEFAULT 0")):
            if _col not in have:
                self._conn.execute(_ddl)
                self._conn.commit()
        if "fill_bar_ts" not in have:
            self._conn.execute(
                "ALTER TABLE pending_theses"
                " ADD COLUMN fill_bar_ts INTEGER NOT NULL DEFAULT 0")
            self._conn.commit()
        # ★ T217（2026-12-10）：分批止盈的分腿明细。与上面几列同款 ——
        #   SCHEMA 只对新库有效，生产库那张表早就存在，必须显式 ALTER；
        #   而 set_exit 的 SQL 一旦引用这一列就会「表里没这列」抛错，
        #   抛在平仓路径上就是每轮一条 ERROR。
        #
        #   ★ 这里**不回填**：老行没有分腿事实，回填成「单腿 = 全部量」
        #     看起来最省事，但那等于**编造**一件没发生过的事 ——
        #     当年那笔到底是一次平完还是分批平完，库里根本没有这个信息。
        #     老行保持空串（= 没有分腿信息），加权价由 exit_price 承担，
        #     语义与补列之前一致。
        if "exit_legs" not in have:
            self._conn.execute(
                "ALTER TABLE pending_theses"
                " ADD COLUMN exit_legs TEXT NOT NULL DEFAULT ''")
            self._conn.commit()
        # ★ T218（2026-12-10）：人工终止的粘性标记。与上面同款幂等 ALTER。
        #   ★ 这里也**不回填**：历史行从来没有"人工终止"这回事，
        #     回填 0 是事实（不是猜测），所以默认值本身就够，不必额外 UPDATE。
        for _col, _ddl in (
                ("manual_stop_ts",
                 "ALTER TABLE pending_theses ADD COLUMN "
                 "manual_stop_ts INTEGER NOT NULL DEFAULT 0"),
                ("manual_stop_note",
                 "ALTER TABLE pending_theses ADD COLUMN "
                 "manual_stop_note TEXT NOT NULL DEFAULT ''")):
            if _col not in have:
                self._conn.execute(_ddl)
                self._conn.commit()
        # ★ CURSOR-1（2026-12-02）：游标的绝对时间戳。
        #   与上面三列同款，SCHEMA 改了但老库不会自动长列。
        #
        #   ★ 这里**不回填**：`next_index` 是一个滚动缓冲里的下标，
        #     光有它、没有「当时缓冲的第 0 根是哪一根」，就推不出它对应的
        #     时间戳 —— 任何反推都是猜（拿当前缓冲去套历史下标，
        #     正好会把「已经判过的」错算成「还没判到的」，也就是跳根）。
        #     老行保持 0，由引擎退回按计划时间戳定位；它们第一次步进时
        #     就会写上真实值，自然迁移。
        if "next_bar_ts" not in have:
            self._conn.execute(
                "ALTER TABLE pending_theses"
                " ADD COLUMN next_bar_ts INTEGER NOT NULL DEFAULT 0")
            self._conn.commit()
        # ★ HORIZON-1（2026-12-02）：挂单存活时间闸改用**分钟**。
        #   与上面几列同款，SCHEMA 改了但老库不会自动长列。
        #
        #   ★ 这里**不回填**：`horizon_bars` 是「根数」，而它在两条路径上
        #     是两个时长（5m 路径 12 根 = 60 分钟，15m 路径 12 根
        #     = 180 分钟）—— 光看一个数字推不出「当时挂单用的是哪条时钟」，
        #     任何反推都是猜。老行保持 `horizon_min=0`，由 `_horizon_expired`
        #     退回按根数判（行为不变），它们下次重新挂单就写上分钟，自然迁移。
        if "horizon_min" not in have:
            self._conn.execute(
                "ALTER TABLE pending_theses"
                " ADD COLUMN horizon_min INTEGER NOT NULL DEFAULT 0")
            self._conn.commit()
        # ★★ PRICED-1（2026-12-03）：`exit_price` 是否真价。
        #
        #   与上面几列同款：SCHEMA 改了，老库不会自动长列。
        #
        #   ★ 这里**要回填**（与 armed_bar_ts 那几列不同）——理由是这条
        #     信息**没有丢**：占位记账的 note 里明明白白写着「平仓价未知」
        #     或「按入场价占位」，而真价记账写的是「R = 净盈亏 ÷ …」。
        #     有据可查就不该留 0（留 0 等于把"未定价"和"没跑过迁移"
        #     混成一件事，正是这次要消灭的形状）。
        #
        #   回填判据（按顺序，第一个命中就定）：
        #     ① note 含「未知」/「占位」        → priced=0（未定价）
        #     ② exit_price <= 0                → priced=0（压根没价）
        #     ③ exit_price == filled_price/order_price 且 net_r==0
        #                                       → priced=0（占位，见下）
        #     ④ 其余                            → priced=1（真价）
        #
        #   ③ 为什么要跟 net_r==0 联合判：真价恰好等于入场价（价格回到
        #   原点）是**合法**的，只有「价 == 入场价」且「净R == 0」才像占位。
        #   即使判错也只是把一个真价标成未定价（保守方向，不会把占位
        #   当真价）。
        if "priced" not in have:
            self._conn.execute(
                "ALTER TABLE pending_theses"
                " ADD COLUMN priced INTEGER NOT NULL DEFAULT 0")
            self._conn.commit()
            self._backfill_priced()
        self.backfill_armed_bar_ts()

    def _backfill_priced(self) -> int:
        """★★ PRICED-1：给历史行判定 `priced`（`exit_price` 是真价还是占位）。

        判据见 `_migrate()` 里那段长注释。核心是**有据才判**：

          · note 说「未知」/「占位」 → 未定价
          · 没有 exit_price            → 未定价
          · exit_price == 入场价 且 net_r == 0 → 未定价（占位特征）
          · 其余                        → 真价

        ★ 只处理**已经进终态**的行（`exit_ts > 0`）：没出场的行
          `exit_price` 本来就是 0，那不是"占位"，是"还没发生"。
          把两者混成一件事，正是这次要修的毛病。

        Returns: 判定为已定价的行数（幂等：重复跑结果相同）。
        """
        try:
            rows = self._conn.execute(
                "SELECT thesis_id, note, exit_price, net_r, order_price, "
                "filled_price, priced FROM pending_theses WHERE exit_ts > 0"
            ).fetchall()
            n_priced = 0
            for r in rows:
                # ★ 判据只在 `is_priced_row()` 里写一次，这里不许重写一份
                #   （否则会和引擎的覆盖判据漂移，见该函数的长注释）。
                d = {"note": r[1], "exit_price": r[2], "net_r": r[3],
                     "order_price": r[4], "filled_price": r[5]}
                # 已存在 `priced` 列时它是权威；但本函数正是要在迁移后
                # 重判一遍，所以先按**不含 priced** 的口径判，
                # 再决定是否采信旧值 —— 旧值本身就可能是错的（全 0）。
                priced = is_priced_row(d)
                n_priced += 1 if priced else 0
                self._conn.execute(
                    "UPDATE pending_theses SET priced=? WHERE thesis_id=?",
                    (1 if priced else 0, r[0]))
            self._conn.commit()
            return n_priced
        except Exception:
            # 回填失败绝不能挡住启动：保持默认 0（= 未定价，保守方向）。
            return 0

    def backfill_armed_bar_ts(self) -> int:
        """★ FREEZE-1：给「11-26 之前挂单」的行回填粗周期时间戳锚点。

        数据来源是 `pending_thesis_actions` 里 `kind='place_order'` 的
        `bar_ts` —— 那条 action 就是**挂单那一刻**写的，它的 bar_ts
        正是挂单那根 15m 的 open_time。生产实证：

            thesis_id = 上涨三引线假突破限价单|down|1795656300000|60880.8000
            place_order.bar_ts = 1795657200000   ← 真实挂单根
            pending_theses.armed_at_bar = 399, armed_at_sub_ts = NULL

        ★ 为什么**不能**用 `pending_theses.bar_ts`：它是「末次推进到的根」，
          会一直往前移。同一行生产里是 1795688100000，比真实挂单根晚
          5 小时；拿它当锚点会把 5 小时的历史成交全部跳过 ——
          换个姿势继续冻结，而且这次连「停在 ARMED」都看不出来。

        ★ 为什么取 `MIN`：挂单可能重试多次（`failed_place` 之后重挂），
          最早那一次才是 arming 的时刻。

        ★ 只回填**非终态**行：终态行的锚点已经不影响任何判决，
          改动历史记录只会让复盘对不上账。

        Returns: 实际回填的行数（0 表示没有需要回填的，幂等）。
        """
        try:
            has_actions = self._conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
                " AND name='pending_thesis_actions'").fetchone()
            if not has_actions:
                return 0
            cur = self._conn.execute(
                "UPDATE pending_theses SET armed_bar_ts = ("
                "  SELECT MIN(a.bar_ts) FROM pending_thesis_actions a"
                "   WHERE a.thesis_id = pending_theses.thesis_id"
                "     AND a.kind = 'place_order'"
                "     AND a.bar_ts IS NOT NULL AND a.bar_ts > 0)"
                " WHERE armed_bar_ts IS NULL"
                "   AND armed_at_bar IS NOT NULL"
                "   AND state NOT IN ('CLOSED_TP', 'CLOSED_SL',"
                "                     'CLOSED_THESIS', 'CANCELLED',"
                "                     'EXPIRED', 'REJECTED')")
            self._conn.commit()
            return int(cur.rowcount or 0)
        except Exception:                    # noqa: BLE001
            # 回填是**尽力而为**：失败只影响老行（新行在 arming 时就写好了），
            # 绝不能让「补一列历史数据」把服务启动搞挂。
            return 0

    def close(self) -> None:
        try:
            self._conn.close()
        except Exception:
            pass

    # ---------------------------------------------------------------- 写
    #: ★★ 2026-12-09：这些状态表示「这条预期已经不能重新武装了」。
    #:   ARMED / EXPECTED 之前的两个前置状态 —— 一旦走到后面，往回写
    #:   就等于宣布"那笔单还没挂出去 / 还没成交"，而交易所那头可能
    #:   已经有了一张成交过的单，或者这笔仓已经平掉了。
    _NO_REWIND_TO = ("ARMED", "EXPECTED")

    def _block_state_rewind(self, thesis_id: str, want_state: str
                            ) -> Optional[str]:
        """★★ 2026-12-09：拦截「已有成交/平仓事实的行被写回 ARMED」。

        事故（12-09，pending_theses 里的
        "15m反包K|down|1796748300000|46287.7900" 那一行）：
        它已经有 filled_ts（02:11:45）和 exit_ts（02:11:46@47763.2），
        但 state 又被写回 **ARMED / 期望态**。后果不是显示不好看：

          · 状态机认为"单还挂着"，于是每一轮都重算一次挂单/撤单/平仓；
          · 平仓重试因此**永不终止**（界面上的「尝试 1/12」就是它）；
          · 已成交的单被重新挂出去，等于同一笔风险下两次（反手开仓）。

        ★ 判据只用**事实列**（filled_ts / exit_ts）与现有终态，
          不看 note 的中文措辞 —— 自由文本不能当判据（T162 的教训）。
        ★ 拒绝时**只拦 state 这一列**：其余字段（游标、锚点）照常写入。
          整条拒绝会让状态机失去游标推进，反而制造新的冻结。

        Returns: 实际应当写入的 state（要么是 want_state，要么是原值的回退）。
        """
        try:
            cur = self._conn.execute(
                "SELECT state, filled_ts, exit_ts, manual_stop_ts"
                " FROM pending_theses WHERE thesis_id=?",
                (str(thesis_id),)).fetchone()
        except Exception:                           # noqa: BLE001
            return want_state
        if cur is None:
            return want_state
        old_state = str(cur[0] or "")
        try:
            filled_ts = int(cur[1] or 0)
            exit_ts = int(cur[2] or 0)
            manual_stop_ts = int(cur[3] or 0)
        except (TypeError, ValueError):
            filled_ts = exit_ts = manual_stop_ts = 0
        want = str(want_state or "")
        if want not in self._NO_REWIND_TO:
            return want_state
        from .thesis import TERMINAL_STATES
        reason = ""
        # ★★ T218：人工终止优先于一切。哪怕撤单还没成功、哪怕状态是 EXPECTED，
        #   被人工终止过的行也不许再被写成"活着"的状态 —— 否则用户按了终止、
        #   系统下一轮又把它挂出去，人的意志就被状态机覆盖了。
        if manual_stop_ts > 0:
            reason = "manual_stop_ts=%d（人工终止）" % manual_stop_ts
        elif filled_ts > 0:
            reason = "filled_ts=%d" % filled_ts
        elif exit_ts > 0:
            reason = "exit_ts=%d" % exit_ts
        elif str(old_state).upper() in {str(s).upper() for s in TERMINAL_STATES}:
            reason = "state=%s 已是终态" % old_state
        if not reason:
            return want_state
        logger.error(
            "[挂单] 拒绝把 %s 的状态写回 %s（%s）—— 已有成交/平仓事实的行"
            "不许重新武装，保持 %s", thesis_id, want, reason, old_state)
        # 留痕只用日志：本模块只持有 pending_theses 这一个库，
        # risk_events 在另一本账上（trades DB）—— 硬插会静默失败，
        # 那种"以为留了痕其实没有"比不留更糟。
        return old_state

    #: ★★ T223（2026-12-12）：`note` 列的「裸动作流水」形态。
    #:
    #:   引擎每轮都会用 `",".join(placed)` 写一次 note —— 那是「这一轮做了
    #:   什么动作」，不是「这条计划为什么结束」。生产实测（116 条里 19 条，
    #:   占 25%）终态行的 note 只剩 `cancel` 或空串，于是「作废原因对不对」
    #:   这个问题**根本无法回答**：原因在落库那一刻被同一轮的流水覆盖掉了。
    #:
    #:   这就是 T223 要拦的东西。判据只用「形态」，不猜中文语义：
    #:     · 只有动作名（place_order / cancel / ...）→ 裸流水
    #:     · 带 `:`（如 `cancel:thesis_expired`）→ 带原因，不是裸流水
    _ACTION_TOKENS = frozenset((
        "place_order", "cancel", "close", "chase_reprice",
        "place_failed", "selfcheck_cancel", "repriced",
    ))

    @classmethod
    def _is_action_dump(cls, note: Any) -> bool:
        """这条 note 是不是「只有动作名、没有原因」的裸流水（空串也算）。"""
        s = str(note or "").strip()
        if not s:
            return True
        if ":" in s:
            return False
        parts = [p.strip() for p in s.replace(";", ",").split(",") if p.strip()]
        return bool(parts) and all(p in cls._ACTION_TOKENS for p in parts)

    def _keep_note(self, thesis_id: str, want_note: Any) -> Any:
        """★★ T223：终态行/已有事实的行，note 不许被同轮的裸流水覆盖。

        事故（2026-12-12 复盘 76 条作废单）：19 条（25%）的 note 只剩
        `cancel` / `''`。它们其实都有原因 —— 状态机的 `Action.reason`
        （`thesis_expired` 等）与「入场价已被穿过」那段写的中文说明都在，
        但下一轮 upsert 拿 `",".join(placed)` 把整列覆盖掉了。后果是
        「这批作废对不对」这类必须靠原因回答的问题，事后**无法回答**。

        ★ 只拦 note 这一列：state / 游标 / 锚点照常写入（与
          `_block_state_rewind` 同一条原则 —— 整条拒绝会制造新的冻结）。
        ★ 只在「旧 note 有意义」且「这行已有事实或已进终态」时拦截：
          否则活行被一条过期的失败原因永久粘住，反而误导。

        Returns: 实际应当写入的 note。
        """
        if not self._is_action_dump(want_note):
            return want_note
        try:
            cur = self._conn.execute(
                "SELECT state, note, filled_ts, exit_ts"
                " FROM pending_theses WHERE thesis_id=?",
                (str(thesis_id),)).fetchone()
        except Exception:                           # noqa: BLE001
            return want_note
        if cur is None:
            return want_note
        old_state = str(cur[0] or "")
        old_note = str(cur[1] or "")
        if not old_note.strip() or self._is_action_dump(old_note):
            return want_note
        try:
            filled_ts = int(cur[2] or 0)
            exit_ts = int(cur[3] or 0)
        except (TypeError, ValueError):
            filled_ts = exit_ts = 0
        from .thesis import TERMINAL_STATES
        has_fact = (filled_ts > 0 or exit_ts > 0
                    or old_state.upper() in {str(s).upper() for s in TERMINAL_STATES})
        if not has_fact:
            return want_note
        logger.info(
            "[挂单] 保留 %s 的 note（%s）—— 拒绝用裸动作流水 %r 覆盖已有原因",
            thesis_id, old_state, str(want_note or ""))
        return old_note

    def upsert_thesis(self, row: Dict[str, Any]) -> None:
        """把一条 thesis 的当前状态写进去（按 thesis_id 覆盖）。

        ★★ 2026-12-09：**状态迁移要守门**。已经有 filled_ts / exit_ts
        的行不许被写回 ARMED / EXPECTED（见 `_block_state_rewind`，
        事故见那段注释）。
        ★★ 2026-12-12（T223）：**note 也要守门** —— 终态行的原因不许被
        同一轮的裸动作流水覆盖（见 `_keep_note`）。
        """
        cols = ", ".join(FIELDS)
        marks = ", ".join("?" for _ in FIELDS)
        # ★★ 2026-12-15：`filled_price` 的 UPDATE 语义必须是「0 **不**覆盖非 0」。
        #
        #   理由（这是一个会静默发生的丢事实）：这一列由 `set_fill()` 单独写
        #   （成交回报，first-wins），而引擎同一轮里还会 `upsert_thesis()` 一次。
        #   那次 upsert 的 thesis 是**读到 set_fill 之前**那一版库行重建的，
        #   `fill_price` 还是 0。如果这里照抄 `excluded.filled_price`，
        #   成交价当场被抹成 0 —— 而这不会报错：R 宽度只是悄悄退回计划价，
        #   保本棘轮的 1R 与记账 net_r 的分母同时变回旧口径。
        #
        #   ★ 只对这一个字段特殊处理，不是通用规则：别的字段的 0 都是真值
        #     （「没配」「没抬价」），必须能写回去。
        _keep_nonzero = ("filled_price",)
        sets = ", ".join(
            ("%s=CASE WHEN excluded.%s > 0 THEN excluded.%s"
             " ELSE pending_theses.%s END" % (f, f, f, f))
            if f in _keep_nonzero else "%s=excluded.%s" % (f, f)
            for f in FIELDS)
        extra = ("state", "next_index", "next_bar_ts", "armed_at_bar",
                 "armed_at_sub_ts",
                 # ★ HORIZON-1（2026-12-02）：挂单存活时间闸改用分钟口径。
                 #   `horizon_bars` 已经在 `FIELDS` 里（建表顺序），这里不能
                 #   再写一次 —— 重复列名会让 INSERT 直接报错。它是「根数」
                 #   旧口径，只给 2026-12-02 之前的老行退回旧语义用。
                 "horizon_min",
                 "armed_bar_ts", "fill_bar_ts",
                 "armed_ref_close", "ambiguous", "note", "updated_ts")
        cols2 = cols + ", " + ", ".join(extra)
        marks2 = marks + ", " + ", ".join("?" for _ in extra)
        sets2 = sets + ", " + ", ".join("%s=excluded.%s" % (f, f) for f in extra)
        vals = [row.get(f, 0) for f in FIELDS]
        # ★★ 2026-12-09：状态迁移守门（只影响 state 这一列，其余字段照写）。
        _state = self._block_state_rewind(row["thesis_id"],
                                          row.get("state", "EXPECTED"))
        vals += [_state, int(row.get("next_index", 0)),
                 int(row.get("next_bar_ts") or 0),
                 row.get("armed_at_bar"), row.get("armed_at_sub_ts"),
                 int(row.get("horizon_min") or 0),
                 row.get("armed_bar_ts"),
                 int(row.get("fill_bar_ts") or 0),
                 row.get("armed_ref_close"),
                 1 if row.get("ambiguous") else 0,
                 # ★★ T223：终态原因不许被同轮的裸动作流水覆盖。
                 self._keep_note(row["thesis_id"], row.get("note", "")),
                 int(row.get("updated_ts") or time.time() * 1000)]
        self._conn.execute(
            "INSERT INTO pending_theses (thesis_id, %s) VALUES (?, %s) "
            "ON CONFLICT(thesis_id) DO UPDATE SET %s"
            % (cols2, marks2, sets2), [row["thesis_id"]] + vals)
        self._conn.commit()

    def set_fill(self, thesis_id: str, ts: int, price: float) -> bool:
        """写成交事实。**首次成交才写**，已有 filled_ts 的行不再改写。

        返回 True = 本次写入了（这行原来没有成交时刻）；
             False = 已有成交时刻，保持原值不动（本次什么都没做）。

        ★★ 2026-12-09 改成 first-wins（原来是无条件 UPDATE）。

        事故：12-09 那笔 15m反包K 做空，`filled_ts` 本来是 01:15:08，
        到 02:11 被一条**过期的重复认领**改写成了 02:11:45 —— 同一行
        同时还被写进了别人仓的出场价（net_r -5.3185 就是这么来的）。
        `filled_ts` 的语义是「这一笔**成交**于何时」，不是「最后一次有人
        碰它是什么时候」；被改写之后它同时指代两件不同的事，而 engine 里
        多处拿它当「落过账的持久化证据」用（见 engine.py:1355 附近）。
        改成 first-wins 之后，重复认领即便漏过了认领闸，也**写不动**这条事实。

        ★ 为什么不做成「保留最早、价格取最新」：filled_price 必须与
        filled_ts 描述**同一次**成交，否则又是一条自相矛盾的事实。
        部分成交的增量由 trades 表的多条 lot 表达，不由这一列表达。
        """
        _row = self._conn.execute(
            "SELECT filled_ts FROM pending_theses WHERE thesis_id=?",
            (thesis_id,)).fetchone()
        if _row and int(_row[0] or 0) > 0:
            return False
        self._conn.execute(
            "UPDATE pending_theses SET filled_ts=?, filled_price=?, "
            "updated_ts=? WHERE thesis_id=?", (int(ts), float(price),
                                               int(time.time() * 1000), thesis_id))
        self._conn.commit()
        return True

    def set_exit(self, thesis_id: str, ts: int, price: float, net_r: float,
                 note: str = "", priced: Optional[bool] = None,
                 legs: Optional[Sequence[Any]] = None,
                 total_qty: Optional[float] = None) -> None:
        """写平仓事实。

        ★★ `priced`（PRICED-1，2026-12-03）：`price` 是不是**真实成交价**。

            None（缺省）= 按旧口径推断，只为兼容既有调用方：
                           `price > 0 且 net_r != 0` 才算真价。
            True        = 明确是真价。
            False       = 明确是**占位价**（价未知时按入场价占位）。

        ★ 为什么不能只靠 `price > 0`：
          价未知时的老做法就是把入场价写进来当占位，所以 `price > 0`
          在"真价"和"占位价"两种情况下都成立 —— 这正是要修的那个歧义。
          新增一列把语义显式化，读的人不必再去猜 note 的中文措辞。

        ★ 为什么缺省值是"推断"而不是"True/False"：
          这个函数有 4 个调用点，改动它们要同时保证不破坏既有行为。
          推断规则（`价>0 且 净R!=0`）对"真价但恰好打平"会给出 False
          （保守：把真价当未定价，不会把占位当真价），而显式传参的
          调用点没有这个歧义。下一轮会把所有调用点改成显式。

        ★★ T217（2026-12-10）：分批止盈 —— `legs` / `total_qty`。

          传 `legs`（[ExitLeg 或 (ts, price, qty) 或同名字典]）时：
            · 开关 `AI_PARTIAL_EXIT` **关着 → 整段忽略**，不改价、不写列，
              行为与加这个功能之前逐字一致（回测里安全地批量传腿）；
            · 开着 → 校验（每腿量价 > 0、sum(qty) 必须等于 `total_qty`）后，
              把 `exit_price` 写成**按量加权的离场价**，并把明细落进
              `exit_legs`。腿是权威，传进来的 `price` 会被覆盖。

          ★ 单腿时加权价**逐字等于**那一腿价格（`weighted_exit_price`
            走原值返回，不做 p*q/q 的算术）—— 否则「开关打开但只有一腿」
            的历史账会与开关关闭时差最后几位，而本项目的重放可信度
            正是靠"逐字一致"判定的。

          ★ 本函数只保证 `exit_price` 与 `exit_legs` 自洽；`net_r` 仍由
            调用方用**加权后的离场价**代入原公式算（公式不变，只换输入）。
            正确顺序：先算 weighted_exit_price → 再算 net_r → 一起传进来。
        """
        # ---- T217（2026-12-10）：分批止盈 ----------------------------------
        # 开关关着时，这一段**完全不进入**：SQL 与参数与加这个功能之前逐字一致，
        # 连 exit_legs 列都不碰（保持老行的空串语义）。
        legs_text = ""
        use_legs = bool(legs) and partial_exit_enabled()
        if use_legs:
            parsed = parse_exit_legs(dump_exit_legs(list(legs or [])))
            # 硬错直接抛：腿与总量对不上时加权价是错的，而它直接进 net_r。
            validate_exit_legs(parsed, total_qty=total_qty)
            # ★ 分腿时以腿为权威，price 参数被加权价覆盖（不是"取更差的那个"）。
            price = weighted_exit_price(parsed)
            legs_text = dump_exit_legs(parsed)
            if priced is None:
                # 腿都是真实成交价；计价方式明确，不必再靠 note 措辞推断。
                priced = True
        elif legs:
            # 传了腿但开关关着：**不写、不改价**，保持与加功能前一致。
            # 记 debug 而不是 warning：回测里批量传腿是正常用法。
            logger.debug("分批止盈开关未开，忽略 %d 条腿", len(list(legs)))

        if priced is None:
            priced = bool(float(price) > 0 and abs(float(net_r)) > 1e-12)
        if use_legs:
            self._conn.execute(
                "UPDATE pending_theses SET exit_ts=?, exit_price=?, net_r=?, "
                "priced=?, note=?, exit_legs=?, updated_ts=? WHERE thesis_id=?",
                (int(ts), float(price), float(net_r), 1 if priced else 0,
                 note, legs_text, int(time.time() * 1000), thesis_id))
        else:
            self._conn.execute(
                "UPDATE pending_theses SET exit_ts=?, exit_price=?, net_r=?, "
                "priced=?, note=?, updated_ts=? WHERE thesis_id=?",
                (int(ts), float(price), float(net_r), 1 if priced else 0,
                 note, int(time.time() * 1000), thesis_id))
        self._conn.commit()
        # ★★ T246（2026-12-12）：口径金丝雀。
        #
        #   `CLOSED_TP` 是**状态机的结局归因**（哪条规则结束的计划），
        #   不是「赚了钱」。这个桶里混着四种结局：打止盈 / 惊喜K / 恐慌盘 /
        #   观察线拒绝，最后那种（`observation_reject`，见 thesis.py:2372）
        #   按收盘价出场，**可能是亏的** —— 生产实测 10 笔已定价的 TP 里
        #   就有 3 笔净 R 为负。
        #
        #   这里不改 state：把 TP 按盈亏改成 SL 正是项目禁的「静默归档」
        #   （thesis.py:184-189 那条注释为证），而且会让「打到止盈」和
        #   「止损」在库里再也分不开。要改的是**读的人**，见 pnl_outcome。
        #
        #   但矛盾本身要留痕：拿 state 当胜率的人必须能查到这件事发生过。
        if priced and float(net_r) < -1e-9:
            try:
                _st = self._conn.execute(
                    "SELECT state FROM pending_theses WHERE thesis_id=?",
                    (str(thesis_id),)).fetchone()
                if _st and str(_st[0] or "").upper() == "CLOSED_TP":
                    logger.warning(
                        "[挂单] %s 结局记为 CLOSED_TP（规则满意），但真实净 %+.3fR"
                        " 是亏损 —— state 只表示归因，盈亏只看 net_r",
                        thesis_id, float(net_r))
            except Exception:                        # noqa: BLE001
                pass

    @staticmethod
    def pnl_outcome(row: Any) -> str:
        """**盈亏的唯一口径**：从一行 thesis 判 win / loss / flat / unknown。

        ★★ T246（2026-12-12）：为什么需要这个函数

          库里同时存在两条互相矛盾的约定，谁读到哪条全凭运气：

            · 状态机（thesis.py）：`state` 是**结局归因** —— 哪条规则结束了
              这条计划。`CLOSED_TP` 由 `emit(CLOSED_TP, SATISFIED, ...)` 写，
              覆盖「打止盈 / 惊喜K / 恐慌盘 / 观察线拒绝」四种；其中
              `observation_reject` 按当根收盘价出场，**可能亏钱**。
            · 平仓回写（engine._book_thesis_exit）：`state` 按 `net_r > 0` 反推，
              即「赚钱就叫 TP」。

          两者都叫 state，含义不同。生产实证：10 笔已定价的 CLOSED_TP 里
          3 笔净 R 为负（-0.727R / -0.313R / -0.118R）。任何「数 CLOSED_TP
          算胜率」的统计都会高估 —— 那不是数字不准，是**口径错了**。

        ★ 定下来的口径（不要再改）：
            state = 结局归因，永不表示盈亏方向；
            net_r = 盈亏的唯一口径，且必须 `priced=1` 才可信。

        ★ 为什么 `priced=0` 返回 "unknown" 而不是 "flat"：
          平仓价未知时 net_r 恒 0，把它当打平会稀释分母、把胜率往中间拉。
          「量不了」必须和「打平」分开 —— 同一个 0.0 不许有两种意思
          （PRICED-1 的老教训，见 set_exit 的 docstring）。
        """
        try:
            if int(row.get("priced") or 0) != 1:
                return "unknown"
            r = float(row.get("net_r") or 0.0)
        except (TypeError, ValueError, AttributeError):
            return "unknown"
        if r > 1e-9:
            return "win"
        if r < -1e-9:
            return "loss"
        return "flat"


    # ------------------------------------------------ 人工终止（T218）
    def set_manual_stop(self, thesis_id: str, ts: int, note: str = "") -> bool:
        """记录「人工终止」的意图。返回 True = 这一行存在且写入了。

        ★ 只写**意图**，不撤单。撤单由引擎的动作队列执行
          （_apply_pending_action -> _pending_cancel），因为撤单必须走交易所
          接口，还要处理"撤的时候发现其实已成交"这种情形 —— 那是执行链路
          的知识，不该在存储层重写一份。

        ★ 为什么意图要单独存：见 SCHEMA 里 manual_stop_ts 那段。一句话，
          执行可能失败、可能是慢的，但"人已经按过终止"这件事必须立刻、
          永久地成立，并且优先级高于状态机。

        ★ 幂等：重复调用只是刷新时间与原因，不会产生第二条撤单动作
          （动作的幂等由 action_id 保证，见 put_action）。
        """
        cur = self._conn.execute(
            "UPDATE pending_theses SET manual_stop_ts=?, manual_stop_note=?,"
            " updated_ts=? WHERE thesis_id=?",
            (int(ts), str(note or "")[:500], int(time.time() * 1000),
             str(thesis_id)))
        self._conn.commit()
        return bool(cur.rowcount)

    def mark_terminal(self, thesis_id: str, state: str,
                      note: str = "") -> bool:
        """由**外部事实**（交易所 / 账本核对）把一条计划推进终态。
        返回 True = 真的改了。

        ★★ 为什么需要这条路径（2026-12-10 生产实证）：

          17:30:11 系统挂出 AI-pend-26e6835246f368b6（BUY LIMIT 47491.20）。
          17:31:06 这张单在交易所侧变成 CANCELED。17:31:12 账本核对
          **明确发现了**并回写了 order_ledger —— 但 pending_theses
          那一行的 state 一直停在 ARMED，到 18:00 还在被每根 K 推进。

          于是同一个事实有了两个消费者：账户账本知道，状态机不知道。
          而挂单对账（engine._reconcile_orders）比的是 working_orders 与
          交易所，**压根不覆盖 thesis 这一层** —— 一条 ARMED 但单子已经
          没了的计划，刚好落在两套账的交界处，谁都不报。

          危害不是「多一条陈旧记录」：那条计划的入场价在现价下方，
          价格一旦触及，状态机会按「价格穿过 = 成交」判成持仓，
          再给一个**不存在的仓位**挂止损 —— 2026-11-24 就是这个形状。

        ★ 只允许写终态：本方法的语义是「事实已经终结了这条计划」。
          想写回 EXPECTED / ARMED 是另一个需求，该走 upsert_thesis
          （那里有 _block_state_rewind 守门）。

        ★ 已经是终态的行**不覆盖**：第一次的原因（成交/撤单/过期）比
          后到的核对更接近事实，覆盖只会让复盘对不上账。
        """
        from .thesis import TERMINAL_STATES
        want = str(state or "").upper()
        terms = {str(s).upper() for s in TERMINAL_STATES}
        if want not in terms:
            raise ValueError("mark_terminal 只接受终态，收到 %r" % (state,))
        try:
            r = self._conn.execute(
                "SELECT state FROM pending_theses WHERE thesis_id=?",
                (str(thesis_id),)).fetchone()
        except Exception as e:                       # noqa: BLE001
            logger.error("[挂单] %s 读状态失败，无法推进终态：%s",
                         thesis_id, e)
            return False
        if r is None:
            return False
        old = str(r[0] or "")
        if old.upper() in terms:
            return False
        cur = self._conn.execute(
            "UPDATE pending_theses SET state=?, note=?, updated_ts=?"
            " WHERE thesis_id=?",
            (want, str(note or "")[:400], int(time.time() * 1000),
             str(thesis_id)))
        self._conn.commit()
        return bool(cur.rowcount)

    def unpriced_closed(self, limit: int = 50) -> List[Dict[str, Any]]:
        """终态但**未定价**的行（`priced=0`）—— 出场价自愈扫描的输入。

        ★ 为什么需要它：平仓那一刻拿不到价的路径是真实存在的（对账发现
          交易所已无此仓、我方平仓单已不可查）。那些行按 PRICED-1 的口径
          写 `exit_price=0` + `priced=0`，**不编价**——这是对的。
          但"当时不知道"不等于"永远查不到"：交易所的成交流水是独立、
          更权威的事实源，晚几分钟就拉得到了。

          旧代码缺的是**回头再看一眼**的人：终态闸允许"未定价被真价覆盖"
          （见 _settle_pending_close 的早退条件），可那段逻辑只在那条 thesis
          的平仓路径**再被走到**时才会执行；计划一旦终态、仓一旦清空，
          没有任何入口会再碰它 —— 于是"未定价"就永久钉在那里。

        ★ 只返回自愈所需的列，不返回整行：调用方一旦拿到全部字段，
          就会忍不住自己判状态（状态判定权在状态机）。
        """
        # ★★★ 只认 CLOSED_*，不许用 TERMINAL_STATES。
        #
        #   第一版就是拿 TERMINAL_STATES 过滤的，生产上立刻暴雷：
        #   CANCELLED / EXPIRED / INVALIDATED 也是终态，而它们**天然**没有
        #   出场价（计划压根没成交），priced=0 是它们正确的常态。
        #   于是查询按 bar_ts 倒序先捞满 40 条作废计划，真正的 23 条已平仓
        #   一条都进不来 —— 自愈每轮都在「查了 40 条、可用 0 条」上空转，
        #   日志上还安安静静（因为「无平仓时刻的行」正是静默跳过的那条）。
        #
        #   语义上也该这样：「未定价」只在**有出场这件事**的前提下才成立。
        #   一条从来没成交、也没平过仓的计划，谈不上「出场价丢了」。
        closed = ("CLOSED_TP", "CLOSED_SL", "CLOSED_THESIS",
                  "CLOSED_BREAKEVEN")
        ph = ",".join("?" * len(closed))
        rows = self._conn.execute(
            "SELECT thesis_id, bar_ts, state, exit_ts, filled_ts, direction,"
            " order_price, stop_price, filled_price, exit_price, note"
            " FROM pending_theses WHERE priced=0 AND upper(state) IN (%s)"
            " ORDER BY bar_ts DESC LIMIT ?" % ph,
            closed + (int(limit),)).fetchall()
        out = []
        for r in rows:
            out.append({"thesis_id": str(r[0] or ""), "bar_ts": int(r[1] or 0),
                        "state": str(r[2] or ""), "exit_ts": int(r[3] or 0),
                        "filled_ts": int(r[4] or 0),
                        "direction": str(r[5] or ""),
                        "order_price": float(r[6] or 0),
                        "stop_price": float(r[7] or 0),
                        "filled_price": float(r[8] or 0),
                        "exit_price": float(r[9] or 0),
                        "note": str(r[10] or "")})
        return out

    def thesis_brief(self, thesis_id: str) -> Optional[Dict[str, Any]]:
        """读一条 thesis 的极小快照（人工终止入口用来判断能不能动手）。

        只返回判断所需的列，**不返回整行**：整行太大，而且调用方一旦能
        拿到全部字段就会忍不住在入口里自己算状态 —— 状态的判定权在状态机。
        """
        try:
            r = self._conn.execute(
                "SELECT state, filled_ts, exit_ts, manual_stop_ts,"
                " manual_stop_note, order_price, stop_price"
                " FROM pending_theses WHERE thesis_id=?",
                (str(thesis_id),)).fetchone()
        except Exception as e:                      # noqa: BLE001
            # ★ 不许静默返回 None：None 在上层的意思是"没有这条计划"，
            #   而这里其实是"读不出来"。两者混一起，会把库/迁移故障
            #   伪装成"用户点了一条不存在的计划"，排查会朝错方向跑。
            logger.error("[挂单] 读 thesis_brief 失败 %s：%s", thesis_id, e)
            raise
        if r is None:
            return None
        return {"state": str(r[0] or ""), "filled_ts": int(r[1] or 0),
                "exit_ts": int(r[2] or 0), "manual_stop_ts": int(r[3] or 0),
                "manual_stop_note": str(r[4] or ""),
                "order_price": float(r[5] or 0), "stop_price": float(r[6] or 0)}

    def put_action(self, *, thesis_id: str, kind: str, state_after: str,
                   bar_ts: int, price: float = 0.0,
                   payload: Optional[Dict[str, Any]] = None) -> bool:
        """记一条待执行动作。返回 True = **这次是新插入的**。

        ★ 返回值是幂等的关键：False 表示「这条动作以前算出来过」，
          调用方据此**跳过执行**（否则止损会被平第二次）。
        """
        aid = action_id(thesis_id, bar_ts, kind)
        cur = self._conn.execute(
            "INSERT OR IGNORE INTO pending_thesis_actions "
            "(action_id, thesis_id, kind, state_after, bar_ts, price, payload, "
            " applied, created_ts) VALUES (?,?,?,?,?,?,?,0,?)",
            (aid, thesis_id, kind, state_after, int(bar_ts), float(price),
             json.dumps(payload or {}, ensure_ascii=False, sort_keys=True),
             int(time.time() * 1000)))
        self._conn.commit()
        return cur.rowcount > 0

    def mark_applied(self, thesis_id: str, kind: str, bar_ts: int) -> None:
        self._conn.execute(
            "UPDATE pending_thesis_actions SET applied=1 WHERE action_id=?",
            (action_id(thesis_id, bar_ts, kind),))
        self._conn.commit()

    # ---------------------------------------------------------------- 读
    def get(self, thesis_id: str) -> Optional[Dict[str, Any]]:
        r = self._conn.execute(
            "SELECT * FROM pending_theses WHERE thesis_id=?",
            (thesis_id,)).fetchone()
        return dict(r) if r else None

    def live(self, limit: int = 200) -> List[Dict[str, Any]]:
        """还没进终态的那些 —— 引擎每根 K 要推进的就是它们。"""
        # ★★ 终态必须从 `thesis.TERMINAL_STATES` 来，
        # 不能这里再拄一份。
        #
        #   这里曾经是硬编码的六个状态。
        #   S5 加了 `CLOSED_BREAKEVEN` 之后，被保本棘轮平掉的仓位
        #   **不在这个名单里** → `live()` 仍然把它们当成活的，
        #   于是每根 5m 都会去推进一个已经平掉的仓位，
        #   并且把重算出的动作再执行一次。
        #
        #   这正是项目里反复出事的「同一事实两个来源」。
        #   现在只保留一个来源。
        from .thesis import TERMINAL_STATES
        terms = tuple(sorted(TERMINAL_STATES))
        marks = ", ".join("?" for _ in terms)
        rows = self._conn.execute(
            "SELECT * FROM pending_theses WHERE state NOT IN (%s) "
            "ORDER BY bar_ts LIMIT ?" % marks, list(terms) + [int(limit)])
        return [dict(r) for r in rows]

    def add_if_new(self, row: Dict[str, Any]) -> bool:
        """只在不存在时插入。返回 True = 真的新增了。

        ★★ 为什么不能用 `upsert_thesis()`
          `upsert_thesis` 是 `ON CONFLICT … DO UPDATE`，它的用途是“推进之后
          更新游标”。拿它来插新计划，一旦 thesis_id 碰巧重复
          （比如重启后重算同一根 K），就会把一条**已经平掉的**
          预期重置回 EXPECTED，然后重新挂单、重新成交 —— 一次开仓变两次。
        """
        cols = list(row.keys())
        sql = ("INSERT OR IGNORE INTO pending_theses (%s) VALUES (%s)"
               % (", ".join(cols), ", ".join("?" for _ in cols)))
        cur = self._conn.execute(sql, [row[c] for c in cols])
        self._conn.commit()
        return cur.rowcount > 0

    def all(self, limit: int = 1000) -> List[Dict[str, Any]]:
        rows = self._conn.execute(
            "SELECT * FROM pending_theses ORDER BY bar_ts LIMIT ?", (int(limit),))
        return [dict(r) for r in rows]

    def recent(self, limit: int = 20) -> List[Dict[str, Any]]:
        """**最近还在动**的计划，新的在前。给「执行链路」页用。

        ★★ 2026-12-03（EXEC-FLOW）：为什么不能用 `all(limit)`。

          `all()` 是 `ORDER BY bar_ts LIMIT ?` —— **升序**。
          也就是说 `all(400)` 返回的是"最老的 400 条"，不是"最新的"。
          用它来喂一个叫「现在在发生什么」的面板，会稳定地显示
          几天前那批早已结束的计划，而把正在跑的那条挤在外面。
          这个错误不会报错、不会变红，只会让人看着一块"很合理"的旧数据。

        ★ 为什么按 `updated_ts` 而不是 `bar_ts` 排：
          `bar_ts` 是**滚动更新**的（引擎每步进一根就把它写成当前那根，
          见 `upsert_thesis(..., bar_ts=ts)`），它表示"最后处理到哪根 K"，
          **不是**计划的出生时间。用它排序会把长命的僵尸计划排到最前，
          而刚刚生成的计划排在后面。
          `updated_ts` 每次落库都会刷新，正好是"这条计划最后一次有动静"，
          也就是这个面板真正要的东西。
        """
        rows = self._conn.execute(
            "SELECT * FROM pending_theses ORDER BY updated_ts DESC, rowid DESC"
            " LIMIT ?", (int(limit),))
        return [dict(r) for r in rows]

    def actions(self, thesis_id: str = "",
                applied: Optional[bool] = None, limit: int = 500
                ) -> List[Dict[str, Any]]:
        """动作流水，**包含已执行的**。``applied=None`` = 全部。

        ★ 为什么需要它（2026-11-17 补）：`pending_actions()` 只返回
          `applied=0`，那是「还没做的」。而 dry-run（只出计划不挂单）
          会把动作**立刻标成 applied**，于是它在 `pending_actions()` 里
          查不到 —— 用户第一轮就跑 dry-run，结果**没有任何地方能看到
          「它本来会做什么」**。那就不是「只出计划」，是「什么都没发生」。
        """
        sql = "SELECT * FROM pending_thesis_actions WHERE 1=1"
        args: List[Any] = []
        if thesis_id:
            sql += " AND thesis_id=?"
            args.append(thesis_id)
        if applied is not None:
            sql += " AND applied=?"
            args.append(1 if applied else 0)
        sql += " ORDER BY bar_ts, action_id LIMIT ?"
        args.append(int(limit))
        return [dict(r) for r in self._conn.execute(sql, tuple(args))]

    def pending_actions(self, thesis_id: str = "") -> List[Dict[str, Any]]:
        if thesis_id:
            rows = self._conn.execute(
                "SELECT * FROM pending_thesis_actions WHERE thesis_id=? "
                "AND applied=0 ORDER BY bar_ts", (thesis_id,))
        else:
            rows = self._conn.execute(
                "SELECT * FROM pending_thesis_actions WHERE applied=0 "
                "ORDER BY bar_ts")
        return [dict(r) for r in rows]


def row_of(thesis, *, state: str, next_index: int,
           next_bar_ts: int = 0,
           armed_at_bar: Optional[int] = None,
           armed_at_sub_ts: Optional[int] = None,
           armed_bar_ts: Optional[int] = None,
           fill_bar_ts: int = 0,
           armed_ref_close: Optional[float] = None,
           # ★★ T266：「15m回调通道多」的三条**运行时**状态。
           #
           #   ★ 为什么是显式参数而不是从 thesis 上读：这三个值是状态机这一轮
           #     **刚算出来的**（`RunResult.chan_*`），而入参 thesis 是**上一轮**
           #     重建的对象。从 thesis 读 = 每轮写回旧值，破位止损永远挂不上、
           #     确认根数永远是 0，而且不报错。
           #   None = 「这一轮没交出新值」→ 退回 thesis 上的值（老调用点/测试桩）。
           chan_stop_price: Optional[float] = None,
           chan_break_ts: Optional[int] = None,
           chan_confirm_ts: Optional[int] = None,
           bar_ts: int = 0, ambiguous: bool = False,
           note: str = "") -> Dict[str, Any]:
    """把 `Thesis` + 游标拼成一行。字段名与 `FIELDS` 一一对应。

    `bar_ts` 要**显式给**：`Thesis` 里没有这个字段（它属于计划，
    `run()` 只认「从第几根开始」）。默认 0 只是为了让单测好写，
    生产路径必须传计划那根的时间戳 —— 否则重启后按时间查不到它。

    ★ `next_bar_ts`（2026-12-02，CURSOR-1）：**已判过的最后一根**的
      open_time。`next_index` 仍然照写（观测/复盘用），但**不再被读回来
      当下标押**—— 它指向的是「当时那个缓冲」的第几根，缓冲一滚就错位。
      0 表示「不知道判到哪了」（老行），引擎会退回按计划时间戳定位。
    """
    return {
        "thesis_id": thesis.thesis_id,
        "kind": thesis.kind, "direction": thesis.direction,
        "family": thesis.family, "order_price": thesis.order_price,
        "stop_price": thesis.stop_price, "target_price": thesis.target_price,
        "order_type": thesis.order_type,
        # ★ HORIZON-1：两个口径都写。`horizon_min` 是现在的真相，
        #   `horizon_bars` 是 2026-12-02 之前的老语义（根数），
        #   新对象上它恒为 0（`to_thesis` 里写明）。
        "horizon_min": int(getattr(thesis, "horizon_min", 0) or 0),
        "horizon_bars": int(getattr(thesis, "horizon_bars", 0) or 0),
        "stale_distance": float(thesis.stale_distance),
        "surprise_pts": float(getattr(thesis, "surprise_pts", 0.0) or 0.0),
        "bar_ts": int(bar_ts or 0),
        # ★★ 2026-12-08（T189）：追价四字段原样落库，
        #   口径与 thesis 上的属性一一对应，不做任何换算。
        "chase_step_pts": float(getattr(thesis, "chase_step_pts", 0.0) or 0.0),
        "chase_max_pts": float(getattr(thesis, "chase_max_pts", 0.0) or 0.0),
        "chase_base_price": float(getattr(thesis, "chase_base_price", 0.0) or 0.0),
        "chase_every_bars": int(getattr(thesis, "chase_every_bars", 1) or 1),
        # ★★ 2026-12-14：平仓后规则参数（0 = 不启用）
        "invalid_close_price": float(
            getattr(thesis, "invalid_close_price", 0.0) or 0.0),
        "postfill_stall_bars": int(
            getattr(thesis, "postfill_stall_bars", 0) or 0),
        # ★★ T266：「15m回调通道多」的六列。
        #   前三个跟着 thesis（形态配置），后三个优先用**本轮算出来的**值。
        #   ★ 2026-12-15：chan_level 是**计划侧**的通道线（不是运行时状态），
        #     原样落库；不写它 → 重启后破位判据的 level 变成 0。
        "chan_level": float(getattr(thesis, "chan_level", 0.0) or 0.0),
        "chan_exit_mode": str(getattr(thesis, "chan_exit_mode", "") or ""),
        "chan_horizon_bars": int(
            getattr(thesis, "chan_horizon_bars", 0) or 0),
        "chan_stop_price": float(
            (getattr(thesis, "chan_stop_price", 0.0) or 0.0)
            if chan_stop_price is None else chan_stop_price),
        "chan_break_ts": int(
            (getattr(thesis, "chan_break_ts", 0) or 0)
            if chan_break_ts is None else chan_break_ts),
        "chan_confirm_ts": int(
            (getattr(thesis, "chan_confirm_ts", 0) or 0)
            if chan_confirm_ts is None else chan_confirm_ts),
        # ★★ 2026-12-15：**实际成交价**（Thesis.fill_price → 库列 filled_price）。
        #   ★ 它**不是**这一轮新算出的事实，而是上一轮 set_fill 写下的那一个，
        #     所以这里只是「原样带过去」，且 upsert 侧做了「0 不覆盖非 0」。
        "filled_price": float(getattr(thesis, "fill_price", 0.0) or 0.0),
        "state": state, "next_index": int(next_index),
        "next_bar_ts": int(next_bar_ts or 0),
        "armed_at_bar": armed_at_bar, "armed_at_sub_ts": armed_at_sub_ts,
        "armed_bar_ts": armed_bar_ts,
        "fill_bar_ts": int(fill_bar_ts or 0),
        "armed_ref_close": armed_ref_close,
        "ambiguous": ambiguous, "note": note,
    }


def thesis_of(row: Dict[str, Any]):
    """从库里的一行重建 `Thesis`。**必须是原样重建**，否则重放结果会变。"""
    from . import thesis as T
    return T.Thesis(
        thesis_id=row["thesis_id"], kind=row["kind"],
        direction=row["direction"], order_price=float(row["order_price"]),
        stop_price=float(row["stop_price"]),
        target_price=float(row["target_price"]),
        order_type=row["order_type"],
        # ★ HORIZON-1：两个口径都要原样重建 —— 少接一个，老行就会
        #   从「按根数超期」退化成「永不过期」（静默）。
        horizon_min=int(row.get("horizon_min") or 0),
        horizon_bars=int(row["horizon_bars"]),
        stale_distance=float(row["stale_distance"]),
        surprise_pts=float(row.get("surprise_pts") or 0.0),
        # ★★ 2026-12-08（T189）：原样重建。少接一个，抬价就退化成不抬价。
        chase_step_pts=float(row.get("chase_step_pts") or 0.0),
        chase_max_pts=float(row.get("chase_max_pts") or 0.0),
        chase_base_price=float(row.get("chase_base_price") or 0.0),
        chase_every_bars=int(row.get("chase_every_bars") or 1),
        # ★★ 2026-12-14：原样重建，少接一个就退化成「规则不存在」
        invalid_close_price=float(row.get("invalid_close_price") or 0.0),
        postfill_stall_bars=int(row.get("postfill_stall_bars") or 0),
        # ★★ T266：「15m回调通道多」六列。
        #   ★ 三条运行时状态不接回来，状态机每轮都从 0 开始：破位止损消失、
        #     5m 确认永远数不到第 3 根 —— 而且"没生效"和"没到条件"长得一样。
        #   ★ 2026-12-15：chan_level 不接回来 → 破位判据的 level 恒 0 →
        #     「3 根 5m 确认」与「low_stop」两条出场静默失效（老行是 0，
        #     由 thesis.run() 回退 invalid_close_price，行为不变）。
        chan_level=float(row.get("chan_level") or 0.0),
        chan_exit_mode=str(row.get("chan_exit_mode") or ""),
        chan_horizon_bars=int(row.get("chan_horizon_bars") or 0),
        chan_stop_price=float(row.get("chan_stop_price") or 0.0),
        chan_break_ts=int(row.get("chan_break_ts") or 0),
        chan_confirm_ts=int(row.get("chan_confirm_ts") or 0),
        # ★★ 2026-12-15：实际成交价。不接回来 = 重建出来的 thesis 里
        #   入场价永远等于挂单价 → R 宽度 / 惊喜K基准在**每一轮**都锚在
        #   计划价上（回放里看不出来，因为回放的 thesis 本来就没落库）。
        fill_price=float(row.get("filled_price") or 0.0),
        family=row["family"])


def progress_of(row: Dict[str, Any]) -> Dict[str, Any]:
    """库里的行 → `thesis.step()` 认的 progress 字典。"""
    return {"state": row["state"], "next_index": int(row["next_index"]),
            # ★ CURSOR-1（2026-12-02）：游标的**绝对时间戳**。
            #   引擎用它现算下标（`bisect_right`），不再信任 `next_index` ——
            #   那个下标指的是「当时那个滚动缓冲」的第几根，缓冲一滚就错位。
            #   老行没有这列值时补 0，引擎退回按计划时间戳定位。
            "next_bar_ts": int(row.get("next_bar_ts") or 0),
            "armed_at_bar": row["armed_at_bar"],
            # ★ 旧行没有这一列值时补 None：`step()` 里 None 会退回
            #   `armed_at_bar` 判据（见 thesis.step 的 elif 分支），
            #   也就是补列之前的行为 —— 向后兼容，不会把老预期判错。
            "armed_at_sub_ts": row.get("armed_at_sub_ts"),
            # ★ FREEZE-1：粗周期挂单锚点。旧行没有这列值时补 None，
            #   由 `thesis.step()` 回退到 `armed_bar_ts_fallback()` 的时间戳
            #   推断（用 plan bar_ts），再退到 `armed_at_bar` 下标判据。
            "armed_bar_ts": row.get("armed_bar_ts"),
            # ★ FREEZE-1 收尾（2026-11-26）：成交那根 5m 的锚点。
            #   以前不交出去 → `step()` 里 `p.get("fill_bar_ts")` 是死代码，
            #   每轮都退回引擎按 `pos.entry_ts` 推断（晚一根）。
            #   0 表示「还没成交」或「老行」——`step()` 会继续退回推断，
            #   所以补列前后行为一致，只是新行开始用精确值。
            "fill_bar_ts": int(row.get("fill_bar_ts") or 0),
            # ★★ 2026-12-15：通道线（计划侧配置，不是运行时状态）。
            #   step() 不消费它（Thesis 由 thesis_of(row) 重建时已经带上），
            #   这里原样交出去是为了「库 → 游标」这条链不丢字段、便于对账；
            #   缺列的老行补 0，行为与补列之前一致。
            "chan_level": float(row.get("chan_level") or 0.0),
            # ★★ T266：「15m回调通道多」的三条运行时状态。
            #   0 = 老行 / 没发生过（破位止损没挂、没有待确认的破位）。
            "chan_stop_price": float(row.get("chan_stop_price") or 0.0),
            "chan_break_ts": int(row.get("chan_break_ts") or 0),
            "chan_confirm_ts": int(row.get("chan_confirm_ts") or 0),
            # ★★ 2026-12-15：实际成交价（R 宽度锚点）。
            #   `step()` 本身不消费它（Thesis 由 thesis_of(row) 重建时已经
            #   带上），这里原样交出去是为了「库 → 游标」这条链不静默丢字段
            #   —— 与 chan_level 同一个理由：丢字段时没有任何东西会报错。
            "filled_price": float(row.get("filled_price") or 0.0),
            "armed_ref_close": row["armed_ref_close"]}

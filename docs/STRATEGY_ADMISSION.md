# 策略准入与下线口径（S1–S5，2026-12-17 用户裁决）

> 定位：本文件是「一条策略凭什么上线跑、凭什么下线、下线之后怎么研究回来、
> 新策略怎么加」的唯一口径出处。2026-12-17 晚会话产出，所有条款均对应用户裁决原文。
> 相关：`reports/strategy_game_theory_analysis_2026-12-17.md`（证据与 S1–S8 提案）、
> `reports/strategy_direction_proposals_2026-12-17.md`（方向优化提案）、
> `reports/prod_strategy_whatif_analysis_2026-12-17.md`（48 笔实盘样本的费后归因）。

## 0. 目标定位（先写清楚，免得后面所有口径被误读）

用户原话：「我们就是上线跑不成熟的策略用来跑通系统，目的不是赚钱」。

所以本文档**不是**「只让赚钱的策略上线」。这五条裁决的真实目的是：

1. **跑通系统** —— 信号 → 计划 → 出生预检 → 挂单/成交 → 记账 → 出场 → 统计告警
   全链路要真的被策略流过；样本量比单笔盈亏更重要（跑通 ≠ 赚钱）。
2. **不做无效消耗** —— 明知是追突破的 STOP 族（毛 R 为负且费后更差）不再实盘烧手续费与保证金；
   停下是为了「重新研究」，不是永远封杀。
3. **口径统一** —— 研究、回测、生产同一套费用；准入有硬数字门槛，不靠感觉。

## 1. S1 · STOP 追突破族暂停、下线重新研究

用户原话：「S1：暂停，下线重新研究！」

**下线范围（3 条，全部 STOP 追价 / taker）：**

| 策略 | 代码位置 | 下线开关（单一来源） |
|---|---|---|
| 倒V反包（inverse_v） | `ai_trader/trading/pending_plan.py` `RETIRED_KINDS` | 从 `ENABLED_KINDS` 移除，列入 `RETIRED_KINDS` |
| EMA 多次拒绝（ema_reject） | 同上 | 同上 |
| 区间突破失败·反包延续（fbk） | `ai_trader/trading/fbk_continue.py` `OFFLINE = True` | 总闸优先：`is_enabled()` / `enabled_from()` 恒 False |

**不动的**：`DETECTORS` / `PATTERN_SPEC` 全部保留（重新研究要能直接复用）；
三引线（LIMIT，留）、15m反包K（LIMIT，留）、1h跌破支撑（LIMIT，留）、
15m回调通道多（chan_pb_long，LIMIT，留）、熊市1h反弹ema200做空（bear_1h，留）、
MPIN（设计上不开，留）。

**为什么停**（证据见 `reports/strategy_game_theory_analysis_2026-12-17.md` §2）：

- STOP 族实盘 19 笔：毛 `−3.04R`，费后 `−5.46R`（胜率 21%）；LIMIT 族 29 笔：毛 `+2.99R`，费后 `+0.16R`。
- 单笔费后成本中位 `0.11R`（均值 CI [0.091, 0.128]），STOP 入场付 taker + 滑点，成本结构上更差。

**下线后的可观测性（不许静默）**：

- 计划源统计必须出现中文键：`倒V:已下线` / `EMA拒绝:已下线` / `反包tag:已下线`；
  生产日志打「计划源：区间反包延续**已下线**（…）」。
- 账户流场 5 个通道标记 `retired: true`（v_dn / v_up / ema_dn / ema_up / fbk），
  前端给出「已下线（S1）」提示；通道保留只为历史归因与对账，不再出新计划。

**重新上线唯一入口**：研究通过（见 §2 准入规则）后，把形态从 `RETIRED_KINDS` 挪回
`ENABLED_KINDS`（或把 `OFFLINE` 改回 False）一处即可，不需要改其他判据。

## 2. S2 · 统一费用口径 + 策略准入规则

用户原话：「S2/S4/S5确认」。

**统一费用（单一来源 `ai_trader/trading/research_fees.py`，从 `PendingParams` 读）**：

| 项 | 值 | 说明 |
|---|---|---|
| 挂单 maker | 0.02% | LIMIT 入场 / 止盈出场 |
| 吃单 taker | 0.05% | STOP / 市价入场；止损出场 |
| 滑点 | 1.0 点 | 10 tick × tick_size 0.1 |

- 回测（`tools/backtest.py`）与回放（`tools/replay_engine.py`）统一调用 `research_fees`，
  不再各自写死费率（旧代码里的 `TAKER=0.0005 / SLIP=0.0002`、`taker_fee=0.001` 已删）。
- 单笔口径：`cost_r = 往返费+滑点（点） / 1R`；入场费种按 `order_type`（非 LIMIT = taker），
  出场止盈 = maker、止损 = taker + 滑点。
- **净 R = 毛 R − cost_r**；研究/归因/准入一律用净 R（毛 R 只作对照）。

**准入规则（写进代码，不靠人拍）**：

- 达标：样本 `n ≥ 30`、净 R 均值 > 0、且 95% CI 下界 > 0 → `ADMIT`。
- 拒绝：95% CI 上界 < 0 → `REJECT`。
- 其余（样本不足或 CI 跨 0）→ `INCONCLUSIVE`：**不新上实盘**，只能继续观察/纸面。
- CLI：`python tools/strategy_eval.py trades.json [--group-by kind] [--min-n 30] [--json]`
  （退出码 0 达标 / 1 不确定 / 2 拒绝 / 3 输入错误）。
- 依据：要达到 95% 置信、单笔净 R 标准差约 0.5R 时，`n ≈ (1.96×0.5/Δ)²`。
  Δ=0.2R 要 ~24 笔，Δ=0.15R 要 ~43 笔 —— 所以 n<30 的漂亮均值只能叫线索。

> 已知边界（本轮未改，登记为后续）：引擎 `net_r` 兜底写入处
> （`_book_thesis_exit` / `_heal_unpriced_exits`）仍写毛 R；研究侧净 R 由
> `research_fees.evaluate` 从原始字段重算，生产账本净 R 口径统一留到下一轮。

## 3. S4 · 计划出生即预检 + 同向多单限制 + 保证金预检 + 重试上限

用户原话：「S2/S4/S5确认」。

**出生预检 `DecisionEngine._birth_precheck(pl, b15, b5)`（挂单落库前，四道）**：

| 码 | 中文标签 | 判什么 | 不过怎么办 |
|---|---|---|---|
| `stale_side` | 价格带外 | 入场方向与该侧「往下/往上成交」相反（`thesis.entry_stale_reason`）；取价 `last_price → b15 close → b5 close` | 不落库，统计 `本轮:价格带外`，risk `pending_birth_stale_side` |
| `same_dir` | 同向受限 | 同方向存活计划数 ≥ `MAX_SAME_DIR_LIVE`（默认 2）或同向新价距最近同向存活计划 < `SAME_DIR_MIN_GAP_PTS`（默认 100 点）；排除自己（thesis_id） | 不落库，`本轮:同向受限`，risk `pending_birth_same_dir` |
| `sizing_fail` | 定仓不可行 | `_pending_size` 返回 qty≤0 且给出原因 | 不落库，`本轮:定仓不可行`，risk `pending_birth_sizing_fail` |
| `margin_short` | 保证金不足 | 账户快照非 stale、可用保证金已知且 < 所需保证金，且 **S3 追保撤回令 `judge_cancel_warrant` 不放行** | 不落库，`本轮:保证金不足`，risk `pending_birth_margin_short` |

- **S3 保持原样（关键）**：出生时保证金不够**不等于**死 —— 如果下单侧能走
  「追保 / 撤单 warrant」流程（`judge_cancel_warrant` 放行），计划必须继续带到挂单侧，
  由既有 reclaim 流程处理；只在 warrant 也拒绝时才判 `margin_short`。这保持系统仓/人工仓隔离不动。
- 四码同时计入 `_round` / `_lab` 与 harvest 统计（`本轮:<label>:*`），
  任何跳过都有码、有统计、有 risk 事件，不静默过滤。
- **同向闸补的真 bug**：生产 `pending_theses` 行字段是 `direction` + `order_price`，
  旧 `_gate_pending_same_dir` 只认 `side` + `entry` —— 闸在生产实际从未生效；
  现 `_same_dir_reason` 两套字段都识别（`side/entry` 与 `direction/order_price`），并用 `thesis_id` 排除自己。
- **重试上限 12 → 3**：`MAX_PLACE_ATTEMPTS = 3`（`engine.py`，`web/app.py` 兜底同值）；
  `STALE_KILL_AFTER_FAILURES = 2`（保持 STALE < MAX：连续 2 次跑偏即失效，最多 3 次尝试后放弃转终态）。
  超限即 `INVALIDATED`（不再永远重试）。

## 4. S5 · 风险预算跟随实时权益

用户原话：「S2/S4/S5确认」（方案：`capital = min(配置本金, 实时权益)`）。

- **有效本金**: `_effective_capital(engine, params)` / `DecisionEngine._sizing_capital`:
  - 配置本金优先取 `params["sizing.capital"]` ≥ 0，否则引擎配置；
  - 若 `_last_equity > 0` 且 `_equity_stale == False` → `min(配置本金, 实时权益)`；
  - 权益涨过配置本金**不放大**（只缩不放大，否则等于偷偷加杠杆）；
  - 权益未知（0）或 stale → 退回配置本金（过期权益不当依据）。
- `_pending_size` 用有效本金定手数；`out` 写入 `capital_used` / `capital_configured` /
  `equity_live` 留痕，触发缩小时 INFO 日志「[定仓] S5 风险本金跟随实时权益」。
- **不动的口径**：`_min_qty_for` 仍按配置本金（2026-12-03 旧裁决）；`_pending_place` meta 不改。
- 生产当前：权益 `157.61U`、配置本金 `100U` → `min(100, 157.61) = 100U`（暂不缩，待权益跌破 100 才生效）。

## 5. 三条闸门的操作顺序（新策略接入必看）

1. 研究：`tools/backtest.py` / `tools/replay_engine.py`（统一费）→ 用 `strategy_eval` 判 ADMIT。
2. 准入：n ≥ 30、净 R CI 下界 > 0，才允许把 kind 加进 `ENABLED_KINDS`（或新建独立计划源并走 `enabled_from` 环境变量）。
3. 生产：出生预检四道 → 同向闸/保证金闸 → 重试上限 3 → 任何拒绝都落中文统计键 + risk 事件。
4. 下线：STOP 族或准入复审不过 → 移进 `RETIRED_KINDS` / `OFFLINE=True` 一处，保留探测器与历史归因。
5. 文档：`ai_trader/web/strategy_doc.py`（策略树 + 参数/闸门行号）与 `account_flow.js`
   同步更新；改动部署后跑 `tools/verify_alive.py` 与页面渲染测试。

## 6. 相关文件

| 文件 | 作用 |
|---|---|
| `ai_trader/trading/research_fees.py` | S2 费用唯一来源 + 准入规则 `evaluate()` |
| `tools/strategy_eval.py` | S2 准入 CLI |
| `ai_trader/trading/pending_plan.py` | S1 `ENABLED_KINDS` / `RETIRED_KINDS` |
| `ai_trader/trading/fbk_continue.py` | S1 `OFFLINE` 总闸 |
| `ai_trader/trading/engine.py` | S4 `_birth_precheck` / `_same_dir_reason` / 重试上限；S5 `_effective_capital` |
| `ai_trader/trading/thesis.py` | S4 `entry_stale_reason` |
| `ai_trader/web/strategy_doc.py` | 策略树：已下线标记、闸门与行号 |
| `tests/test_stop_family_retired_1217.py` | S1 守门 |
| `tests/test_research_fees_1217.py` | S2 守门 |
| `tests/test_birth_precheck_1217.py` | S4 守门 |
| `tests/test_effective_capital_1217.py` | S5 守门 |

# 生产策略「停止演化」根因 + 三天 theses what-if 复盘 + 修复方案（2026-12-17）

> 配套：`reports/prod_strategy_trades_analysis_2026-12-17.md`（手工单 159–168 逐笔分析、账户/杠杆/止损缺失）。
> 本文回答：① 为什么策略成交 0 笔、K线演化停摆的根因；② 三天 10 条计划「如果当时成交了」的成交/离场路径/盈亏；
> ③ 亏在哪、赢的出场合不合适；④ 策略 bug/漏洞清单；⑤ 修复方案（**等你确认后再动代码/生产**）。
> 方法：全部回放复用生产状态机 `T.step()`（成交/出场判定与生产同一份代码）；数据是生产 12-03 21:28~12-17 21:28 的四库快照。

## 0. 结论摘要

1. **「停止演化」根因 = `tools/kbar_tick.sh` 丢了可执行位，systemd 起不来**：
   git 里它是 `100644`；12-16 13:46:45 部署覆盖后服务器上变成 `0666`；`ai-trader-kbar.service` 的 `ExecStart` 直接执行它，
   从 12-16 13:50:01 起每 5 分钟 `203/EXEC Permission denied`（到 12-17 21:45 journal 里 384 条）。
   → `kbar_evolution` 冻结在 12-16 13:40(5m)/13:30(15m)；而 `plan_source.context()` 的 **bars15/bars5 就取自 kbar_evolution**
   （`plan_source.py:336-337`）→ 所有探测器反复扫冻结的旧 K 线 → 计划 id 重复被去重 → 扫描显示「检视 19（历史计划 19｜候选 0）」，
   **最后一条新计划 = 12-16 10:15**。S5 的 panic/stall 出场也读 kbar → 同时哑火。
   唯一哨兵 `kbar_freshness.py` 写在 kbar_tick.sh 里（in-band，脚本不跑哨兵也不跑）；healthcheck.sh 只查 market.db/decisions；
   verify_alive.py 不查 kbar → 31.9h 静默。这解释了「上次出过一次、没找到根因」：**每次增量部署覆盖 kbar_tick.sh 就会复发**
   （`install_server.sh` 有 `chmod +x`，增量部署流程没有）。
2. **新策略「熊市1h反弹ema200做空」另有独立 bug**：`plan_source.py:601` 读 `getattr(ctx, "bars_1h", ())`，
   但 `PlanContext` 根本没有 `bars_1h` 属性（1h 存在 `_h1`，`pending_plan.py:1961-1964`）→ 永远 `:no_bars`；
   上线至今（12-16 20:33 起）每轮扫描统计都是 `熊市1h反弹ema200做空:no_bars: 1`。wiring 测试用 `SimpleNamespace(bars_1h=…)` 绕过了真类，所以测试是绿的。
3. **三天 10 条计划 what-if（假设 claim 时就能立刻挂上单、忽略保证金/杠杆/人工仓闸）**：
   9 条成交、1 条撤单（#8）；**1 盈 8 亏，ΣR = −0.264R，ΣU ≈ −5.11U**（qty 有记录用真值、其余按 0.02 假设；扣费前）。
   最大亏 #10 −7.04U，最大盈 #4 +7.92U。**策略本身这三天基本是打平的，不是亏钱源头。**
4. **亏在哪**：9 笔里 7 笔是 EXIT-1「收盘跌破回抽位」的 −0.01~−0.03R 微小止损（按设计快速证伪，成本 ≈0.02R）；
   #1 −0.70R 是挂单后 10 分钟被失效规则推翻；#10 −0.42R 是 3 根确认在 44902.8 尖峰附近市价平（之后价格跌到 42891.9 止盈）。
   48 笔（12-04~12-17 全部 67 条计划）反事实：**EXIT-1 贡献 +3.52R、观察线拒绝贡献 +2.06R**（关掉任一条样本都明显变差）→
   **不建议改出场规则**；三天窗口的小亏是「STOP 追突破入场后立刻反向」的入场质量问题（EMA拒绝 STOP −0.32R、区间突破失败 STOP −3.14R），
   按 12-09 用户裁决继续跑攒样本、不调参。
5. **要修的 bug**：P1 kbar 可执行位 + 带外告警（根因）；P2 PlanContext.bars_1h；P3 `_touch_price` 做空侧取价倒置（已文档化缺陷，回放零影响）；
   P4（可选）计划创建不做侧向校验（4/57 条 stale-side，实盘价格带闸已拦住）；P5（可选）`15m反包K:no_bar` 统计标签误导。
6. **新策略 bear_1h 三天 what-if**：78 次 1h 收盘用真实 `bars_1h`（市场库，3231 行）跑 `BS.evaluate`：**0 个信号**（门控 dd 在 −36.8%~−15.1%，
   多数时间满足 ≤−30%）。→ 0 信号属实，不是第二个 bug；修好 P2 后它才有机会出单，但三天内照样不会有交易。
7. **钱是手工亏的（见配套报告）**：手工单 10 笔净 −44.04U、有效杠杆 16–82x 峰值 163x、全部 0 止损/0 止盈；系统策略 what-if 只 −5.1U 且 7 笔是 −0.02R 级。

---

## 1. 「停止演化」证据链

| 证据 | 内容 |
|---|---|
| git 模式 | `git ls-files -s tools/kbar_tick.sh` → `100644`（无执行位）；最后改动 12-11 10:10 (`793c8cf`) |
| 服务器文件 | `tools/kbar_tick.sh` 模式 `0666`，ctime `12-16 13:46:45`（= 12-16 13:42 提交 `185ab0c` 后 13:46 部署覆盖） |
| systemd | `ExecStart=/home/cryptobot/ai-trader/tools/kbar_tick.sh`（`deploy/ai-trader-kbar.service:12` 同）；首条 203/EXEC 12-16 13:50:01；到 12-17 21:45 journal 384 条 `status=203/EXEC`；timer `active`（每 5 分钟） |
| 数据 | `kbar_evolution` max ts：15m `12-16 13:30`、5m `12-16 13:40`（停滞 31.8h）；`market.db` bars 新鲜（5m 21:35、15m 21:15、1h 20:00）；`market_range.db.range_evolution` 新鲜（20:00）；`bars_1h` 新鲜（20:00，3231 行） |
| 代码 | `plan_source.context()`：`b15 = self._evolution(900_000, dn)`、`b5 = self._evolution(300_000, dn*4)`，均读 `kbar.db.kbar_evolution`（`plan_source.py:204-220, 320-339`）；1h 读 `market_range.db.bars_1h`（新鲜） |
| 现象 | 最后新计划 12-16 10:15；最新一轮 scan `本轮:检视 19（历史计划 19｜候选 0）`；无僵尸计划（130 条 theses 全部终态：CANCELLED 63 / CLOSED_TP 21 / INVALIDATED 17 / CLOSED_SL 16 / EXPIRED 9 / CLOSED_THESIS 4） |
| 盲区 | `tools/kbar_tick.sh:75` 调 `tools/kbar_freshness.py`（超 2h 推飞书）—— 脚本起不来哨兵就不跑；`deploy/healthcheck.sh`（/etc/cron.d/ai-trader 每 10 分钟）只查 decisions / market.db 3s K / 时钟 / 磁盘；`tools/verify_alive.py` 不查 kbar；看板/扫描只显示「候选 0」 |
| 影响面 | 12-16 13:40 后：**所有依赖 kbar_evolution 的探测器无新计划**（全部形态）；S5 panic/stall 出场无 kbar 视图（不触发）；kbar 页面/演化分析在旧数据上照常渲染 |

> 注：12-16 10:15~13:30 的 plan 有产出但被闸门挡住（见 §2）；13:40 之后是「根本没有新计划」——两种「0 成交」叠加。

## 2. 三天 10 条计划：实盘为什么 0 成交 + what-if 逐笔

口径：what-if 假设 **claim 时立即按计划价挂单**（忽略实盘的保证金闸/杠杆未收敛/人工仓抑制/价格带闸重试延迟）；
成交/出场判据用生产 `T.step()`；R = (出场−入场)×方向 / |入场−止损|，扣费前；U = R × qty × |入场−止损|（qty：decisions 有记录用真值，其余 0.02 假设）。
反事实「纯括号」= 只保留止损/止盈（忽略 EXIT-1/观察线/失效/棘轮等）。

| # | 计划时间 · 形态 · 方向/类型 | 挂单 / 止损 / 目标 | 实盘终态 + 为什么没成交 | what-if 成交→出场 · 出场规则 | R / U | 纯括号反事实 |
|---|---|---|---|---|---|---|
| 1 | 12-14 23:45 · 区间突破失败·反包延续 · down STOP | 46976.8 / 47211.68 / 46507.03 | INVALIDATED 00:10（00:00 挂上单，随后预期被推翻；未成交） | 00:00 @46976.8 → 00:00 @47141.9 · `thesis_invalidated` | −0.703R / −3.96U (qty 0.024) | SL @00:15 (−1R) |
| 2 | 12-15 06:45 · 跌破左侧支撑回撤挂单 · down LIMIT | 45737.3 / 46444.6 / 44322.7 | INVALIDATED 08:40：价格带闸——入场 45737.30 低于现价 45737.73（down LIMIT 往上成交）→ 失效；07:00 起多次挂单失败 | 07:45 @45737.3 → 08:05 @45752.06 · `closed_below_entry` | −0.021R / −0.30U (0.02) | TP @14:00 (+2R) |
| 3 | 12-15 07:15 · 下跌逆向倒V反包突破限价单 · up STOP | 45462.1 / 44731.3 / 46923.7 | INVALIDATED 07:55：价格带闸——入场 45462.10 低于现价 45694.50（up STOP 往上成交）→ 失效 | 07:30 @45462.1 → 10:40 @45449.49 · `closed_below_entry` | −0.017R / −0.25U (0.02 假设) | SL @12:05 (−1R) |
| 4 | 12-15 12:45 · 跌破左侧支撑回撤挂单 · down LIMIT | 44801.85 / 45203.7 / 43998.15 | INVALIDATED 15:40：可用保证金闸——同一条计划已失败挂单 12 次（上限 12）→ 僵尸计划 | 13:00 @44801.85 → 13:30 @44405.6 · `observation_reject` | +0.986R / +7.92U (0.02) | TP @14:35 (+2R) |
| 5 | 12-15 23:45 · 下跌中继EMA多次拒绝上引线 · down STOP | 44909.5 / 46168.9 / 42390.7 | INVALIDATED 12-16 00:25：价格带闸——入场 44909.50 高于现价 44864.00（down STOP 往下成交）→ 失效 | 00:00 @44909.5 → 00:10 @44924.64 · `closed_below_entry` | −0.012R / −0.30U (0.02 假设) | 未到 TP/SL（24h 内 MFE +2270.6） |
| 6 | 12-16 00:15 · 同上 down STOP | 44857.8 / 46168.9 / 42235.6 | INVALIDATED 02:25（00:25~02:10 挂单 8 次未成交，随后失效） | 00:30 @44857.8 → 00:40 @44878.67 · `closed_below_entry` | −0.016R / −0.42U (0.02 假设) | 未到 TP/SL（MFE +2335.8） |
| 7 | 12-16 00:45 · 同上 down STOP | 44875.1 / 45387.35 / 43850.6 | INVALIDATED 02:25（00:55~02:10 挂单 6 次未成交，随后失效） | 01:05 @44875.1 → 01:25 @44889.81 · `closed_below_entry` | −0.029R / −0.29U (0.02 假设) | SL @02:00 (−1R)（之后 17:15 到 TP） |
| 8 | 12-16 01:45 · 同上 down STOP | 44978.7 / 45417.75 / 44100.6 | INVALIDATED 02:25（01:55~02:10 挂单失败） | 未成交（what-if 也 CANCELLED：失效前没走到） | — | — |
| 9 | 12-16 10:00 · 同上 down STOP | 44533.4 / 45380.4 / 42839.4 | CANCELLED 10:00：人工仓抑制——存在接管的人工仓（用户持有）→ 作废不挂单 | 10:30 @44533.4 → 10:35 @44556.93 · `closed_below_entry` | −0.028R / −0.47U (0.02 假设) | TP @23:35 (+2R) |
| 10 | 12-16 10:15 · 同上 down STOP | 44550.9 / 45380.4 / 42891.9 | CANCELLED 10:15：人工仓抑制——同上 | 10:30 @44550.9 → 10:50 @44902.8 · `effective_break` | −0.424R / −7.04U (0.02 假设) | TP @23:30 (+2R) |

**合计（9 成交）**：1 盈 8 亏，ΣR = −0.264R，ΣU ≈ −5.11U（扣费前）。7 笔 |R| < 0.03；#1 −0.70R；#10 −0.42R。

> 说明与 caveat：
> - **#3 倒V 是 stale-side 计划**：创建/领取时现价 45652.7 已高于 up STOP 触发价 45462.1（入场价在现价错误一侧），实盘价格带闸必拒（它确实被拒了）；
>   回放按挂单价记账偏乐观——若按 07:30 K 线开盘 45652.7 成交，这笔是 −0.22R 而非 −0.02R。**这条不能算可达成交易。** 67 条里同类 4 条（三引线 2、EMA 1、倒V 1）。
> - 实盘这些计划**没有成交不是执行链路坏了**：pending_theses/actions/decisions/scan_stats 每轮都有记录（10 条全部终态、无僵尸）；挡单原因是
>   可用保证金闸（可用 0.42U）、杠杆未收敛、价格带闸、人工仓抑制；而 12-16 13:40 之后是**没有新计划**（kbar 冻结，见 §1）。
> - 手续费/资金费未计（每笔约 0.01–0.03U，可忽略）。
> - 回放与 13 条历史真实成交逐笔核对过（0/13 逐位一致，差异来自生产挂单被闸延迟到更晚的 bar 才成交、以及 12-07/12-08 之后新增的出场规则）；
>   回放引擎是生产同一份 `T.step`，成交/出场机制可信，具体到单笔的先后时间点以实盘为准。

## 3. 反推：亏在哪 / 赢的出场合不合适（48 笔反事实）

### 3.1 出场规则反事实（12-04~12-17，67 条计划、48 笔成交；what-if 立即挂单）

| 变体 | ΣR | 均值 | 胜率 | 出场分布 |
|---|---|---|---|---|
| **base（现状）** | **−0.051** | −0.001 | 31.2% | EXIT1_closed_below 17 / TP 8 / EXIT1_confirmed 5 / OBS_reject 11 / SL 4 / BREAKEVEN 1 / PANIC 1 / INVALID 1 |
| no_exit1（关 EXIT-1） | −3.575 | −0.074 | 43.8% | SL 14 / TP 9 / OBS 15 / BREAKEVEN 1 / PANIC 3 / INVALID 6 |
| no_obs（关观察线拒绝） | −2.113 | −0.044 | 22.9% | EXIT1_cb 21 / TP 9 / EXIT1_cnf 7 / SL 7 / BE 1 / PANIC 2 / INVALID 1 |
| no_both（都关） | −2.762 | −0.058 | 39.6% | SL 21 / TP 14 / BE 2 / PANIC 5 / INVALID 6 |

**结论：EXIT-1（+3.52R）和观察线拒绝（+2.06R）在样本上是净正贡献，不要关、不要调。**
三天窗口里它们「砍掉后来会到 2R 的单」是真实存在的代价（#2 #9 #10 出场后 24h 内 MFE 2044~2353 点、纯括号可达 TP），
但换来的是把 17 笔本该 1R 的亏损压到 0.02R——样本上整体赢。

### 3.2 按形态（base，48 笔）

| 形态/类型 | n | ΣR | 胜率 |
|---|---|---|---|
| 15m反包K LIMIT（多 10 / 空 7） | 17 | +3.11 | 53% |
| 跌破左侧支撑回撤 LIMIT | 3 | +0.92 | — |
| 下跌逆向倒V反包 STOP | 3 | +0.41 | — |
| 三引线假突破 LIMIT（多 4 / 空 3） | 7 | −0.99 | — |
| 突破左侧阻力回撤 LIMIT | 2 | −0.05 | — |
| EMA多次拒绝 STOP | 10 | −0.32 | 20% |
| 区间突破失败·反包延续 STOP | 6 | −3.14 | 17% |

**读法**：亏损集中在 STOP 追突破类（EMA拒绝 / 区间突破失败）——入场成交后立刻反向，EXIT-1 以 ~0.02R 代价快速止损；
这不是出场规则的问题，是**入场质量**（追突破/假突破环境）的问题。按 12-09 用户裁决「不管期望，先跑通路径攒样本」不调参；
若要研究，方向是「STOP 入场要求价格站稳 1~2 根」之类，属策略研究、不在本次 bug 修复范围。

### 3.3 亏损逐笔归因（what-if）

- **7 笔 −0.01~−0.03R（#2 #3 #5 #6 #7 #9 + #2）**：EXIT-1 `closed_below_entry`（5m 收盘回到入场价另一侧）→ 按设计证伪。
  代价 0.02R，避免了可能 −1R；纯括号下这 7 笔里 #2 #9 会 TP +2R、#3 #7 会 SL −1R、#5 #6 两边都不碰。**规则无 bug。**
- **#1 −0.703R**：00:00 触及 46976.8 成交，同一根 15m 内 00:10 被失效规则推翻（收盘 47141.9）→ 出场；纯括号下 00:15 就会打止损 −1R，规则其实少亏 0.3R。**规则无 bug**（假突破 STOP 入场的固有风险）。
- **#10 −0.424R**：10:30 成交 44550.9，10:50 收盘 44902.8 站稳 3 根 → `effective_break` 市价平；之后价格一路跌到 42891.9（23:30 止盈）。
  **读法**：3 根确认把亏损实现在了尖峰附近（没到止损 45380.4），之后行情回归 —— 这是「3 根确认」机制性的 whipsaw 成本，
  48 笔里 EXIT1_confirmed 5 笔平均约 −0.55R（比等 1R 止损好）；要优化只能是「确认根数/确认后反手」这类策略研究，不是 bug。
- **#8**：what-if 也 CANCELLED（失效前未走触及价）——一致，无异常。

### 3.4 赢的出场（#4 +0.986R）

- 13:00 成交 44801.85 做空；13:30 价格打到前低观察线 44400 被拒绝（`observation_reject`）→ 13:30 离场 44405.6（+0.986R）；
  目标 43998.15 在 14:35 到达（→ 纯括号 +2R）。**少赚约 1R，但它是按规则「遇观察线拒绝就走」的执行**；
  样本上关掉观察线拒绝 ΣR −2.113（变差 2.06R）→ **保持不动**。
- 其它 8 笔全是小亏；没有「止盈设置过早」的实证损失。

## 4. 策略 bug / 漏洞清单

| # | 项 | 状态/证据 | 定性 |
|---|---|---|---|
| B1 | **kbar_evolution 停摆 31.9h**（见 §1） | systemd 203/EXEC 384 次；kbar 冻结；plan_source.context() 依赖它 | **必修（根因）** → P1 |
| B2 | **bear_1h `ctx.bars_1h` 不存在 → 永远 `no_bars`** | `plan_source.py:601` vs `pending_plan.py:1961-1964`（1h 存 `_h1`）；`PlanContext` 无此属性；wiring 测试用 SimpleNamespace 掩盖 | **必修** → P2 |
| B3 | **bear_1h 三天 what-if = 0 信号** | 78 次 1h 收盘（12-14 18:45~12-17 20:45）用真实 `bars_1h` 评估：0 信号；dd −36.8%~−15.1%；门控多数时间开 | 非 bug；修 B2 后预期仍 0 信号 |
| B4 | **`_touch_price` 做空侧取价倒置** | `thesis.py:407-420`：sell+LIMIT 应 `max(order,open)` 实给 `min`；sell+STOP 应 `min` 实给 `max`。`tests/test_fill_caliber_snapshot_1215.py:278-299` 已记为「已知口径缺陷（本轮只收口不修）」并钉死"乐观格" | 已文档化缺陷；只影响 `_entry_ref_price`（成交当根惊喜K/棘轮基准）；48 笔回放零变化 → P3（建议修） |
| B5 | **计划创建不校验入场价在现价哪一侧** | 4/57 条创建时 stale-side（三引线 down/up 各 1、EMA 1、倒V 1）；实盘被价格带闸拦住（窗口内倒V 即为此例）；回放对它们记账偏乐观 | 数据/研究口径问题 → P4（可选，建议先不动产单） |
| B6 | **`15m反包K:no_bar` 统计标签误导** | `engulf.detect` `for i in range(len(bars))` 从 0 开始，`detect_engulf(0)` 返回 `no_bar` → 每轮恒 1 条；实际只是「首根跳过」 | 无功能影响 → P5（可选） |
| — | `反包tag:no_tag` | `range_evolution` 新鲜（20:00），`tag=反包` 最后 DOWN 12-14 22:00 / UP 12-13 04:00；当前最新小时是 forming/其它 tag | 真实无 tag，非 bug |
| — | `15m回调通道多:扫描总数: 0` | 该独立通道多/空双门控（CH 启用/窗口）导致 | 非 bug |
| — | bear_1h 1h 对账 1e-9 精确比较 | DB 已有该小时行时 6/72 小时因末根 15m 收盘修订几美分而拒；生产扫描在 HH:00:0x（`bars_1h` 行 created_at 约 :43 秒才写入）→ 走 append-cur 分支，暂不触发 | 低风险，可选放宽 |
| — | 无僵尸计划 | 130 条 theses 全部终态 | 正常 |

## 5. 修复方案（**等你确认后再执行**）

### P1（必修）kbar 管线：可执行位 + 带外告警

**a. 生产立即恢复（不改代码，1 分钟）**
```bash
chmod 755 /home/cryptobot/ai-trader/tools/kbar_tick.sh
systemctl start ai-trader-kbar.service
```
验证：`journalctl -u ai-trader-kbar.service -n 20` 无 203/EXEC；`kbar_evolution` 15m/5m `MAX(ts)` 追到当前（首次整点会跑全量，可能几分钟；`kbar_tick.sh` 的增量路径会补 31h 缺口）；
`logs/kbar_tick.log` 有「开始」与 freshness 退出码 0；`ai-trader.log` 无新增 ERROR；下一轮 scan 应出现新的候选/计划。**不重启 ai-trader**（下一轮自然读到新 K）。

**b. 配置/代码（3 处，防止复发）**
1. `deploy/ai-trader-kbar.service:12` 改为 `ExecStart=/bin/bash /home/cryptobot/ai-trader/tools/kbar_tick.sh`（脚本 shebang 就是 `/bin/bash`；此后即使文件权限是 0666 或被 Windows tar 覆盖也不 203/EXEC）；
   同步改服务器 `/etc/systemd/system/ai-trader-kbar.service` + `systemctl daemon-reload`。
2. `git update-index --chmod=+x tools/kbar_tick.sh`（变 100755）；`docs/DEPLOY.md` 在 tar 展开后加 `chmod +x tools/*.sh deploy/*.sh`（并注明增量部署后 `systemctl daemon-reload`）。
3. 带外告警（防静默）：
   - `deploy/healthcheck.sh` 的 DATA_CHK python 块追加：`data/kbar.db` 的 `kbar_evolution` 15m 与 5m `MAX(ts)` 距今 > 20 分钟 → `kbar 停滞 Ns`；`systemctl is-failed --quiet ai-trader-kbar.service` → `kbar 定时任务失败`。经现成 PROBLEMS 通道进研究日志 alert + `logs/healthcheck.log`。
   - `tools/verify_alive.py`：服务清单加 `ai-trader-kbar.timer`（active）与 `ai-trader-kbar.service`（非 failed）；加一条 kbar 新鲜度检查。
   - 可选：`plan_source.context()` 加陈旧计数（b15 最后一根距今 > 30min → `stats["数据陈旧:kbar_15m_stale"]` + 每小时 ERROR 一次），让扫描日志不再看着像「没形态」。
4. 测试：`tests/test_deploy_kbar_installed.py` 加断言（unit ExecStart 含 `/bin/bash`；healthcheck.sh 含 kbar 检查）；跑全量 pytest。

**影响面/风险**：仅 kbar 启动方式与运维告警，不改变策略逻辑；unit 改动需 root + daemon-reload；回滚 = 恢复原 ExecStart / 去掉告警块。

### P2（必修）bear_1h：让 `PlanContext.bars_1h` 真实存在

- `ai_trader/trading/pending_plan.py`（`set_bars_1h` 之后 ~1965）加只读属性：
  ```python
  @property
  def bars_1h(self):
      """1h 序列（只读）。set_bars_1h 存在 _h1；探测器只读公开名。"""
      return self._h1
  ```
  `plan_source.py:601` 的 `getattr(ctx, "bars_1h", ())` 保持兼容不动。
- 测试 `tests/test_bear_1h_short_wiring_1216.py`：把 `SimpleNamespace(bars15=…, bars_1h=…)` 换真实 `P.PlanContext(bars15=…, book=T.LineBook(), bars_1h=…)`；
  新增：① 1h 收盘 :45 且 `BS.evaluate` 有信号（monkeypatch）→ 产出 1 条 plan、stats 含 `:产出` 不含 `:no_bars`；② 空 1h → `:no_bars` 防回归。
- 验证：单测 + 全套 pytest；部署后 scan_stats 出现 `熊市1h反弹ema200做空:扫描总数`（不再是 `:no_bars`），本地 78 根 1h 收盘 0 信号结论一致。
- 影响面：只影响 bear_1h（当前死路径）；属性纯增量，不动其它 1h 访问方式（`_h1`/helpers）。

### P3（建议一起修）`_touch_price` 做空侧取价

- `ai_trader/trading/thesis.py:420`：`return lo if ((side == "buy") == bool(falls)) else hi` → `return lo if bool(falls) else hi`（`falls` 已由方向+订单类型决定，`side` 项多余且把 sell 两格弄反）。
- `tests/test_fill_caliber_snapshot_1215.py:278-299`：4 条期望与注释更新（"乐观格/已知缺陷"→正确值 + 注明已修）；其余断言（`fill_allowed == _entry_ref_price` 等）天然仍绿。
- 影响面/风险：`fill_allowed()` 返回值（现仅作 bool）与 `_entry_ref_price()`（成交当根惊喜K/棘轮基准）→ 做空单成交当根基准变正确；48 笔 what-if 回放 base 结果**逐位不变**（ΣR −0.051 不变）；单独 commit。

### P4（可选，建议先不动产单）计划侧向校验

- 现状：4/57 条创建时入场价已在现价错误侧；实盘引擎价格带闸已拦住（不会真下单），但回放会按挂单价记账偏乐观（倒V #3 −0.02R vs 实际开盘价 −0.22R）。
- 方案 A（推荐）：只在回放/研究口径里标注 stale-side 并按开盘价记账；B：`Plan.validate(ref_price)` 或产单后加侧向校验 → 拒发 + `stats[":价格带外"]`（减少垃圾计划，但改变产单统计）。

### P5（可选，低优先）统计标签

- `engulf.detect` 的 `for i in range(len(bars))` 从 `range(1, len(bars))` 开始（或把 `no_bar` 键改名），消除每轮恒 1 条的误导性 `15m反包K:no_bar`。

---

## 6. 实施记录（2026-12-17 22:20–22:35 CST，用户已确认 P1–P5）

| 项 | 改动 | 状态 |
|---|---|---|
| P1a | 生产 `chmod 755 tools/kbar_tick.sh` + `systemctl start ai-trader-kbar.service`（22:20:52）→ 22:22 补算完成（lines 15261 / facts 22 / 整点全量 8 层 persisted 全 0 错），`kbar_freshness` 正常（5m 落后 0.1h、15m 落后 0.2h、覆盖 223.4 天）；22:25/22:30 定时器正常每 5 分钟跑完 rc=0 | ✅ |
| P1b | `deploy/ai-trader-kbar.service` `ExecStart=/bin/bash …/kbar_tick.sh`；服务器 `/etc/systemd/system/ai-trader-kbar.service` 同步 + `daemon-reload`（md5 7d3d09ec… 一致）；`git update-index --chmod=+x tools/kbar_tick.sh`（100755）；`docs/DEPLOY.md` 4.2 增 `chmod +x tools/*.sh deploy/*.sh && systemctl daemon-reload` 与说明、5.1 表增 `ai-trader-kbar.timer` 行；`docs/README.md` 行数 341→350 | ✅ |
| P1c | 带外告警：`deploy/healthcheck.sh` 增 kbar_evolution 15m/5m 停滞>20min、`ai-trader-kbar.timer` 未运行、`ai-trader-kbar.service` failed（`is-failed`）→ PROBLEMS（研究日志 alert + healthcheck.log）；`tools/verify_alive.py` 服务清单加 `ai-trader-kbar.timer`、加 `ai-trader-kbar.service` is-failed 检查、新增「3b. kbar 演化（15m/5m 新鲜度）」检查 | ✅ |
| P2 | `pending_plan.PlanContext` 新增 `@property bars_1h → self._h1`（`pending_plan.py:1966` 附近）；`tests/test_bear_1h_short_wiring_1216.py` 改真实 `PlanContext` + 新增 `test_plan_context_exposes_bars_1h_property` / `test_plan_source_no_bars_when_1h_empty` | ✅ |
| P3 | `thesis._touch_price` 改为 `lo if bool(falls) else hi`；`tests/test_fill_caliber_snapshot_1215.py` 做空 4 格期望与注释更新（down+limit 触及 99→100、跳空高开 100→103、down+stop 跌破 101→100、跳空低开 100→97）；`tests/test_chan_pb_exit_guard_1215.py` 行号锚点 2460→2470 | ✅ |
| P5 | `engulf.detect` 循环 `range(1, len(bars))`，不再每轮恒出 `15m反包K:no_bar` | ✅ |
| P4 | 不动产单侧；回放/研究口径标注 stale-side（本报告 §2 注） | 记录 |
| 测试 | 定向 238 passed；全量 `5326 passed, 2 skipped, 2 failed`（两条均为本次改动的行号/行数锚点：`test_chan_pb_exit_guard_1215` 2460→2470、`test_docs_handoff` DEPLOY.md 341→350；修复后单跑 77 passed） | ✅ |
| 部署 | 12 个文件逐文件 scp 到 47.76.238.212（md5 双向一致、chown cryptobot、healthcheck.sh/kbar_tick.sh 755）；`import ai_trader.main` ok；`systemctl restart ai-trader` → active；`/api/health` ok；`verify_alive` 13 OK / 4 已知陈旧 FAIL（healthcheck.timer、snapshot.timer、大屏 API 401、AI_STRATEGY pending），kbar 15m/5m 新鲜度 OK | ✅ |
| 观察 | 22:45 起扫描日志应出现 `熊市1h反弹ema200做空:扫描总数`（不再 `:no_bars`），kbar 每 5 分钟正常 | 待观察 |

**新增**：`reports/strategy_game_theory_analysis_2026-12-17.md`（策略层博弈论/上下游分析：费用结构、STOP vs LIMIT、定仓/闸门、出场/盈亏比、优化建议 S1–S8）。

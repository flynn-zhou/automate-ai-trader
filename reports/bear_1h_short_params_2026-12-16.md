# 熊市1h反弹ema200做空 · 参数与口径定稿（2026-12-16）

> 口径总表 & 单一真源：《策略对齐标准》`reports/strategy_alignment_standard_2026-12-14.md`；
> 代码：`ai_trader/trading/bear_1h_short.py`；守门测试：`tests/test_bear_1h_short_1216.py` + `tests/test_bear_1h_short_wiring_1216.py`。

## 结论块

| 项 | 结论 |
|---|---|
| 策略名 | **熊市1h反弹ema200做空**（用户 2026-12-16 指定） |
| 上线 | **单独上线**（用户 2026-12-16 裁决）；公共止盈豁免；只做空 |
| §6 统计门槛 | **未达标**（2025 年 t<2）—— 用户知情后裁决上线，本文件如实记录 |
| 主样本（因果 · 4h 枢轴高门控） | 2026：n=23 胜 17 总 **+463.7U** 去最大 **+361.9U** t=3.45；2025：n=9 胜 2 **−7.8U** 去最大 −91.7 t=−0.40 |
| 当前门控（2026-12-16） | **放行**：BTC dd −36.8% / ETH −32.6% / SOL −34.1% / BNB −32.2%（≤−30%） |

## 0. 一句话

1h EMA200 三线空头排列（e144<e169<e200、近 200 根不交叉）下，对「反弹站上 e200 后失败」或
「下方运行中上影触及 e200 后仍收在下方」的 1h 事件，**在事件 1h 收盘价做空**，止损放反弹高点，
**30m 放量（≥ 前 48 根 30m 最大量）在该 30m 收盘平仓**；只在「自上一个已确认 4h 枢轴高回撤 ≥30%」
的大结构熊市段里出手（4h ZigZag 15% + T=84 + weekly10 状态机，`_band_detect` 原样移植）。

## 1. 口径修正：删掉 v12 的「15m 结构优化入场」（前视）

v10–v12 研究的入场规则是「在信号 1h bar 之内的 4 根 15m 里找结构触发（吞没/破位）→ 早入场，
否则 1h 收盘入场」。但信号（含 `e200[i]` 与背景条件）只在**该 1h 收盘**才成立：
信号小时内第 2、3 根 15m 的收盘分别发生在 1h 收盘前 45、30 分钟（实测 BTC 25 条里 20 条
offset∈{1,2}、ETH 17/34、SOL 19/40、BNB 13/17 ≈ 60% 的入场落在信号确认之前）。

**v13（本文件）：删除 15m 结构层，全部按事件 1h 收盘价入场。** 因果重算与 v12 对比：

| 口径（4h 枢轴高门控） | 年 | n | 胜 | 总U | 去最大U | t(pnl) |
|---|---|---|---|---|---|---|
| v12（有 15m 前视） | 2026 | 23 | — | +435.9 | +334.1 | 3.73 |
| **v13 因果** | 2026 | 23 | 17 | **+463.7** | **+361.9** | **3.45** |
| v12（有 15m 前视） | 2025 | 9 | — | −17.3 | −86.6 | −0.25 |
| **v13 因果** | 2025 | 9 | 2 | **−7.8** | −91.7 | −0.40 |

结论不变（2026 正、2025 基本打平），前视不是收益的主要来源；但口径必须换。

**无门控（只做 1h 信号）**：2026 n=44 胜 27 **+377.5U** 去最大 +275.7 t=2.36；
2025 n=57 胜 22 −184.3 去最大 −268.2 t=0.17。→ 2026 的利润来自门控段（无门控的 21 条
2026 交易 n=21 胜 10 **−86.2U** t=−0.80，被门控剔掉）。

**分币（v13 因果 + 门控）**

| 年 | BTC | ETH | SOL | BNB |
|---|---|---|---|---|
| 2026 | n=7 +161.3（去最大 +92.4） | n=7 +227.4（+125.7） | n=5 −4.8（−18.6） | n=4 +79.7（+30.9） |
| 2025 | n=0 | n=1 −9.2 | n=5 +28.4（−55.5） | n=3 −27.0（−23.9） |

**2026 门控后逐笔（UTC+8，入场 = 15m 桶起始 = 1h 收盘前 15 分钟）**

| # | 币 | 入场时刻 | dd(入场时) | U |
|---|---|---|---|---|
| 1 | ETH | 2026-02-14 01:45 | −49.0% | −0.0 |
| 2 | BTC | 2026-02-14 21:45 | −38.7% | −20.9 |
| 3 | BNB | 2026-02-15 16:45 | −40.4% | +21.1 |
| 4 | SOL | 2026-02-16 02:45 | −54.8% | +4.7 |
| 5 | ETH | 2026-02-18 17:45 | −49.0% | +15.1 |
| 6 | SOL | 2026-02-20 19:45 | −54.8% | +8.2 |
| 7 | SOL | 2026-02-21 11:45 | −54.8% | −21.0 |
| 8 | ETH | 2026-02-22 03:45 | −49.0% | +101.8 |
| 9 | SOL | 2026-06-12 23:45 | −39.0% | −10.5 |
| 10 | BTC | 2026-07-02 07:45 | −30.2% | −20.6 |
| 11 | BTC | 2026-11-23 22:45 | −36.9% | +55.7 |
| 12 | BNB | 2026-11-23 22:45 | −37.9% | +48.7 |
| 13 | ETH | 2026-11-24 00:45 | −45.3% | +33.4 |
| 14 | SOL | 2026-11-24 04:45 | −48.1% | +13.8 |
| 15 | ETH | 2026-11-27 19:45 | −45.3% | +43.1 |
| 16 | BTC | 2026-11-27 22:45 | −36.9% | +2.2 |
| 17 | BNB | 2026-11-27 22:45 | −37.9% | −7.3 |
| 18 | BTC | 2026-11-30 03:45 | −36.9% | +24.8 |
| 19 | BNB | 2026-11-30 04:45 | −37.9% | +17.2 |
| 20 | BTC | 2026-12-02 05:45 | −36.9% | +51.1 |
| 21 | BTC | 2026-12-10 03:45 | −36.8% | +69.0 |
| 22 | ETH | 2026-12-10 03:45 | −32.6% | +31.3 |
| 23 | ETH | 2026-12-13 18:45 | −32.6% | +2.8 |

（同一时刻多币同时持仓：研究按**每币独立串行**统计；生产由现有并发/互斥闸管理，
见 §6。）

## 2. 参数总表（六列：环节 / 参数名 / 取值 / 代码位置 / 守门测试名 / 状态）

| 环节 | 参数名 | 取值 | 代码位置 | 守门测试名 | 状态 |
|---|---|---|---|---|---|
| 身份 | kind | `熊市1h反弹ema200做空` | `bear_1h_short.py:50` · `pending_plan.KIND_BEAR_1H_SHORT` | `test_kind_and_name` | 已实现 |
| 身份 | 公共止盈豁免 | True | `bear_1h_short.py:53` · `policy.KIND_POLICY_EXTRA` | `test_public_tp_exempt`（接线测试） | 已实现 |
| 身份 | 方向 | 只做空 (DOWN) | `bear_1h_short.py:55,94` | `test_kind_and_name` | 已实现 |
| 1h 信号 | EMA 三线 | 144 / 169 / 200（收盘，种子=首值） | `bear_1h_short.py:70-72,122` | `test_production_params_frozen` | 已实现 |
| 1h 信号 | 背景不交叉窗口 M | 200 根（须已交叉且距上次 ≥M） | `bear_1h_short.py:74,135` | `test_production_params_frozen` | 已实现 |
| 1h 信号 | touch 阈值 TAU | 0.3%（high ≥ e200·(1+TAU%)） | `bear_1h_short.py:76,166` | `test_touch_event_on_last_bar` | 已实现 |
| 1h 信号 | 反弹强度 REB | 4.0%（反弹高/下方最低 −1） | `bear_1h_short.py:78` | `test_production_params_frozen` | 已实现 |
| 1h 信号 | E1 phase / E2 touch | p1.high<p0.high / 下一根收盘<e200 | `bear_1h_short.py:197-252` | `test_phase_event_on_last_bar`·`test_touch_event_on_last_bar` | 已实现 |
| 1h 信号 | 止损 | phase=max(p1.high, r1[i].high)；touch=max(high[s0..i]) | `bear_1h_short.py:216,246` | 两条事件测试 | 已实现 |
| 入场 | 入场价/时刻 | 事件 1h **收盘价**（严格因果，无 15m 结构层） | `bear_1h_short.py:258,664` | `test_entry_is_signal_bar_close`·`test_event_prefix_invariance` | 已实现 |
| 门控 | 4h 枢轴带 | ZigZag 15% + T=84 + weekly10(th_w=10%) | `bear_1h_short.py:80-84,307,328,376` | `test_gate_uses_confirmed_band_not_live` | 已实现 |
| 门控 | 回撤阈值 | dd ≤ −30%（自上一个**已确认** dir=+1 带高点；只收收盘≤t 的 4h；跳过 live 带） | `bear_1h_short.py:86,571,602` | 同上·`test_gate_closed_without_confirmed_high`·`test_gate_online_prefix_stable` | 已实现 |
| 出场 | 30m 放量 | 30m 量 ≥ 前 W=48 根中第 rank=1 大 → 该 30m 收盘平仓 | `bear_1h_short.py:88-90,617,634` | `test_vol_thresholds_rank1`·`test_resample_30m_sums_volume` | 已实现（纯函数） |
| 出场 | 止损出场 | 15m high ≥ stop → 按 stop 价平（同根先到止损算止损） | `thesis.py` 新分支 | `test_bear_1h_short_wiring_1216.py` | 已接线 |
| 出场 | 固定止盈 | 无（target_price=0） | `pending_plan.Plan` 允许 target=0 | `test_public_tp_exempt` | 已实现 |
| 成本 | 研究成本口径 | 0.07%/笔（生产费率按引擎记账） | `bear_1h_short.py:92` | `test_production_params_frozen` | 已实现 |
| 仓位 | 仓位系数 | `POSITION_MULT[KIND]` 见 §6 | `pending_plan.POSITION_MULT` | `test_wiring_registered` | 已接线 |
| 作息 | 启用开关 | `BEAR_1H_SHORT_ENABLED` | `pending_plan.py` · `plan_source.plans()` | `test_wiring_registered` | 已接线 |

## 3. §6 统计门槛审查（详见 `reports/bear_1h_short_standard_audit_2026-12-16.md`）

| # | 检查 | 结果 | 达标 |
|---|---|---|---|
| 1 | 每一年 t>2 | 2026 t=3.45 ✓；2025 t=−0.40 ✗ | **✗** |
| 2 | 成本 0.12% t>2 | 见审查报告 | 见审查报告 |
| 3 | 截断验证 | 见审查报告（事件/门控前缀一致已钉死） | 见审查报告 |
| 4 | 互斥口径接近 | 见审查报告 | 见审查报告 |
| 5 | 参数邻域平滑 | 见审查报告（REB/TAU/M 已测；W 已知不平滑） | 见审查报告 |
| 6 | 成交模型可复述 | 事件 1h 收盘价入场（STOP 单挂该价，触价按计划价记账） | ✓ |

**结论：统计门槛未达标。**

## 4. 用户裁决（2026-12-16）

> 用户原话：「我的意见，单独上，策略名：熊市1h反弹ema200做空，按照策略标准做上线开发吧」

- 用户已知 §6 未达标（2025 年亏损、参数邻域不平滑），仍裁决**单独上线**（与 2026-12-15
  「15m回调通道多」同一处理方式：`统计门槛 未达标` 与 `已批准上线` 分开记录）。
- 只做空；不与其他策略合并；公共止盈豁免；仓位系数沿用统一表（见 §6）。

## 5. 已知弱点（必须随上线保留）

1. **2025 年不灵**：门控后 n=9 合计 −7.8U（去最大 −91.7U），t=−0.40。策略依赖「大结构回撤≥30%」的
   熊市段；牛年/震荡年几乎不出手（2025 门控后仅 9 笔）。
2. **利润集中**：2026 去最大后 +361.9U（总 +463.7），仍正；但 23 笔里 8 笔来自 2026-11-23～12-13
   的同一次下跌（多币并发），本质是「一轮熊市 = 一批同向交易」。
3. **门控参数邻域不平滑**：回撤阈值 30% 是拍板值（来自大结构文档），25%/35% 未验证。
4. **出场 W=48/rank=1 不稳**：研究里 W∈{24,48,96} 在 2025 上变号（24: +24.5 / 48: −86.1 / 96: −187.1，
   有前视版；因果版见审查报告），属「选出来的参数」。
5. **入场成交模型**：生产为 SELL STOP @ 信号 1h 收盘价（触价按计划价成交，跳空按现有口径）；
   若信号后价格直接上行再不回踩，生产可能不成交（研究按收盘价必然成交）→ 生产比研究略保守。
6. **30m 量能依赖 15m K 的 volume**：生产 pending 路径需要把 volume 透传进状态机（已接线），
   若行情源 volume 为 0 则放量出场永不触发（只有止损）—— 必须监控。

## 6. 接线状态

| 模块 | 改动 | 状态 |
|---|---|---|
| `bear_1h_short.py` | 新增纯策略模块（参数/信号/门控/出场工具） | 已实现 |
| `pending_plan.py` | `KIND_BEAR_1H_SHORT` / `BEAR_1H_SHORT_ENABLED` / `STANDALONE_KINDS` / `standalone_enabled` / `POSITION_MULT` | 已接线 |
| `policy.py` | `KIND_POLICY_EXTRA` 注册公共止盈豁免（不改被 `==` 钉死的集合） | 已接线 |
| `plan_source.py` | `_bear_1h_short_plans(ctx)`：仅当最后一根已收盘 15m 是整点后第 45 分（1h 收盘）+ 1h 事件 + 门控放行 → 产 STOP 单 @ 1h 收盘价，止损 = 信号止损 | 已接线 |
| `thesis.py` | 新 kind 分支：STOP 单按 `fill_allowed`（触价成交@计划价）；持仓期间 15m high≥stop 按 stop 平；30m 放量按该 30m 收盘平 | 已接线 |
| `engine.py` | `_Bar`/`_to_pending_bars` 透传 volume（供 30m 放量出场）；新 kind 接单/挂单走现有 pending 通道 | 已接线 |
| web（`strategy_doc.py` / `strategy_doc_more.json` / `account_flow.js`） | 12 项同步 | **未接线（T272，待做）** |

## 7. 守门测试

- `tests/test_bear_1h_short_1216.py`（纯模块）：`test_kind_and_name`、`test_production_params_frozen`、
  `test_pure_module_no_io`、`test_touch_event_on_last_bar`、`test_phase_event_on_last_bar`、
  `test_entry_is_signal_bar_close`、`test_event_prefix_invariance`、`test_decision_ts_uses_cur15`、
  `test_gate_uses_confirmed_band_not_live`、`test_gate_closed_without_confirmed_high`、
  `test_gate_online_prefix_stable`、`test_vol_thresholds_rank1`、`test_resample_30m_sums_volume`。
- `tests/test_bear_1h_short_wiring_1216.py`（接线，22 条）：`test_wiring_registered` / `test_plan_source_emits_at_hour_close` / `test_plan_source_no_plan_off_hour_close` / `test_plan_source_gate_closed_no_plan` / `test_plan_source_disabled_no_plan` / `test_to_thesis_zeroes_horizon_and_stale` / `test_thesis_limit_fill_then_vol_exit` / `test_thesis_no_vol_no_exit_then_stop` / `test_thesis_volume_threshold_not_met`。
- 待做（T272/T273）：web 12 项同步 + 守门测试 `tests/test_web_strategy_sync_1216.py`；§6 审查报告 `reports/bear_1h_short_standard_audit_2026-12-16.md`。

## 8. 改参数纪律

1. 本文件的 §2 参数表是**唯一真源**；改任何参数 = 换一条策略 → 必须重跑研究（v13 因果口径）、
   更新本文件与审查报告、同步 `test_production_params_frozen`。
2. 指标口径：**去最大一笔**（用户 2026-12-16 指定的单币验收线）+ 逐年 t + 成本敏感性。
3. 不得把 15m 结构层加回来（有前视）；若要按 1h 收盘之后的 15m 找结构，属于新策略，须重新研究。

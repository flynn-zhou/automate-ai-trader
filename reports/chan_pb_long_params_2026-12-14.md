# 「15m回调通道多」生产参数表（2026-12-14）

> 状态：**参数冻结、代码就位、产单未接线**。
> 代码：`ai_trader/trading/chan_pb_long.py`（纯计算）+ `pending_plan` / `policy` 的按 kind 登记。
> 接线缺口见 §6 —— 现在 `CHAN_PB_ENABLED=True` **不产生任何计划**。

## 0. 一句话

`multipin_plan`（多针吞没通道回踩限价单）实现了「站上通道 → 数针 → 通道上方回踩挂限价」
的完整口径。研究在 2026-12-14 收敛到一组参数，本报告把那一组固化成生产形态
**「15m回调通道多」（只做多）**：kind 与参数都不许再随手改，改 = 换一条策略。

研究结论一句话：**边际全部在做多侧**（做多 +0.851% vs 做空 −0.002%），
而整体 t=1.68 **没有过** `docs` 指南 §6 的门槛 —— 所以它是一条「小额跑、攒执行样本」
的线（仓位 0.2），不是「已验证正期望」的线。这一点在 §4 展开。

## 1. 参数总表

参数唯一载体是 `chan_pb_long.production_params()`（返回 `MpinParams`，frozen）。
`tests/test_chan_pb_long_1214.py::test_production_params_frozen` 逐项钉死。

**来源列的口径**：『用户口径』= 2026-12-14 用户原话落地的研究口径（实现在
`multipin_plan.py` 的字段注释里）；『A/B』= 同一份报告里跑过对照的选定值
（`reports/mpin_new_spec_2026-12-14.md` §4j / §4n / §4m）；『研究收敛』= 本轮交接
给出的定稿值。

### 1.1 形态识别（什么样的针算针）

| 参数 | 取值 | 含义 | 来源 |
|---|---|---|---|
| `interval` | `"15m"` | 全部判据在 15m 上定义（5m 只用于急跌闸与破位确认） | 用户口径 |
| `wick_atr_mult` | `0.30` | 影线长度 ≥ 0.30 × 因果滚动中位 ATR(14) 才算「针」 | 研究收敛 |
| `wick_shadow_pct` | `0.60` | 影线占整根振幅 ≥ 60%，且不短于反向影线 | 研究收敛 |
| `confirm_bars` | `48` | 针之后的**确认根**窗口：做多要某根 `high > 针尖`（12 小时） | 研究收敛 |
| `pin_count_trigger` | `3` | 站上通道之后**第 3 根**针才出单（「多针」的量化定义） | 用户口径「站上就算，开始数针」 |
| `allow_short` | `False` | **只做多**；`detect(side="down")` 直接抛 `ValueError` | 本轮（§3 的实测） |

### 1.2 挂单（挂在哪、挂多久）

| 参数 | 取值 | 含义 | 来源 |
|---|---|---|---|
| `entry_mode` | `"band60"` | 挂单价 = 通道 **60% 分位**（`下沿 + 0.6×(上沿−下沿)`） | A/B：band60 +0.3918% > ema144 +0.2780% > band40 +0.1716%（§4n） |
| `entry_atr_mult` | `0.0` | 偏移归零（不再用 ATR/最小振幅外扩）；保留倍数字段只为邻域实验 | 用户口径（第五轮） |
| `range_lookback` | `20` | 挂单侧振幅统计窗口（下表的止损窗口是**另一个** 10 根，别混用） | 用户口径 |
| `ttl` | `6` | 从确认根起 6 根 15m（1.5 小时）没成交就撤 | 研究收敛 |
| `require_valid_buy_point` | `True` | 每次重挂都重算通道；通道已下移穿破买点就不许再成交 | 用户口径 |
| `fill_at_limit_price` | `True` | **守约成交**：限价单只按挂单价成交，跳空不许白拿更便宜的 open | 用户口径（§4e 决定性） |

### 1.3 止损

| 参数 | 取值 | 含义 | 来源 |
|---|---|---|---|
| `stop_range_n` | `10` | 止损振幅取近 **10** 根 15m 的**最大**单根 `high−low`（不是 ATR 均值） | 用户口径 |
| `avg_atr_n` | `14` | 平均 ATR 窗口（供其它距离计算，止损不用它的均值） | 研究收敛 |
| `min_stop_pct` | `0.21` | 止损距离下限 0.21%：与结构位比，**取远的**（只推远、不收窄） | 用户口径（2026-12-13 定稿） |
| `stop_channel_buffer` | `0.1` | 通道结构止损再往外让 0.1 ×（近 10 根最大振幅），保证止损在通道下沿**之外** | 用户口径（§4b 批准） |

#### 止损的实际算法（`resolve_stop`，候选取**最远**）

```
dist = max(
    0.21% × entry,                      # 风险下限
    近 10 根最大单根振幅,                 # 波动率
    entry − 上一次买点附近的最低极值,      # 二次入场（距离上限 prev_extreme_max_atr=3×ATR）
    entry − (通道下沿 − 0.1 × 最大振幅),   # 结构位（与失效判据同源）
)
stop = entry − dist
```

取最远的理由：这几个价位的语义都是「跌到这里我就错了」，取近的那个等于在「还没错」的
位置被打掉 —— 用结构位换了噪音位。止损被推远时仓位按固定风险自动变小，**风险金额不变**。

### 1.4 出场（没有固定止盈）

| 参数 | 取值 | 含义 | 来源 |
|---|---|---|---|
| `exit_cross_mode` | `"chan"` | 自然出场 = 收盘跌破通道下沿（不是均线死叉判据） | 用户口径 |
| `break_confirm_bars` | `3` | 「有效跌破」= 收盘破 + 3 根仍破才算（碰通道不算破） | 用户口径 |
| `break_confirm_ms` | `5` | 用 **5m** K 线做那 3 根确认（15m × 3 = 45 分钟太迟钝） | 用户口径（§4i-3） |
| `chan_exit_mode` | `"low_stop"` | 破位后**不砸收盘**，改挂「破位当根最低价」止损，触到才市价平 | A/B：与 `close` 打平（0.3900 vs 0.3918），取更贴合实盘挂单语义的一条（§4j/§4n） |
| `chan_exit_be` | `"none"` | 破位后不挂保本单 | 用户口径（选项 1） |
| `chan_exit_all` | `False` | 上述破位括号单只作用于「成交当根破位」，其余破位仍按确认收盘平 | 用户口径 |
| `exit_narrow` | `False` | 「死叉前离场（连续收窄 + 光头阳K）」**关闭** —— 实测显著变差（§4l-2） | A/B |
| `tp_flat_bald` | `False` | 「通道走平 + 光头阳K」专属止盈**关闭** | A/B |
| `weak_filter` | `False` | 弱化过滤器关闭（新入场上移到通道内，这条判据会与正常回调冲突） | 用户口径 |
| `horizon` | `192` | **48 小时**时间上限：到期无论盈亏市价平（192 根 15m） | 用户口径 |

### 1.5 急跌闸（只在「砸下来」的行情挂单）

| 参数 | 取值 | 含义 | 来源 |
|---|---|---|---|
| `crash_tf` | `"5m"` | 急跌闸在 **5m** 上判读（15m 版太粗） | 用户口径（§4l-1 / §4m-1） |
| `crash_win_5m` | `18` | 窗口 = 18 根 5m（1.5 小时） | 用户口径 |
| `crash_near` | `5` | 看最近 **5** 根 5m | 用户口径（§4m-1 纠正） |
| `crash_top_min` | `1` | 窗口内**振幅 top2** 里至少 1 根必须落在最近 5 根内 | 用户口径（§4m-1） |
| `crash_mult` | `1.0` | 强度倍数 1.0 = 用户原口径（调小=放宽，调大=收紧） | 用户口径 |

急跌闸的语义：**缓慢阴跌是趋势正常推进，急跌才是砸出坑**。只有后者才值得在下方挂限价接。

### 1.6 成本与仓位

| 参数 | 取值 | 含义 | 来源 |
|---|---|---|---|
| `cost_pct` | `0.07` | 往返成本 = maker 进 0.02% + taker 出 0.05% | 用户口径 |
| `POSITION_MULT[KIND]` | ~~`0.2`~~ → **无条目 = 1.0** | 仓位系数。12-14 是与 MPIN 同档的 0.2；**2026-12-15 用户裁决取消降档**（原话「我要真实上线，该多少仓位就多少仓位！」），条目已从 `POSITION_MULT` 删除，走「无条目 = 全额」那一条规则 | 12-14 用户口径「研究期建议 0.2」→ 12-15 覆盖 |

## 2. 策略流程

```
每根 15m 收盘后（全部只用已收盘数据）：

1) 趋势闸   ema20 与 ema50 **整组站上**通道（> max(ema144, ema169)）
           ├─ 不成立 → 状态与计数一起重置，不出单
           └─ 成立   → 进入计数态（「站上就算，开始算针」）

2) 数针     站上期间，每出现一根「确认过的针」计数 +1
           针 = 上影 ≥ 0.30×中位ATR 且 上影/振幅 ≥ 0.60 且 上影 ≥ 下影
           确认 = 之后 confirm_bars(48) 根内某根 high > 针尖

3) 急跌闸   18 根 5m 窗口内「振幅 top2」至少 1 根落在最近 5 根 → 是砸下来的
           不通过就**不出单**（计数保留）

4) 第 3 根针 计数到 3 → 挂限价买单
           挂单价 = 通道 60% 分位（band60），有效期 ttl=6 根 15m

5) 撤单重挂 每根 15m 收盘按**新通道**重算挂单价（ttl 内），
           并检查买点是否仍然有效（通道下移穿破则作废）

6) 成交     价格触及挂单价 → 按**挂单价**成交（守约，不许拿跳空的 open）
           成交同时算好止损（§1.3 的「取最远」）

7) 止损     盘内触及 stop → 市价平（成交当根触发按 stop 价，不用 open）

8) 破位     「收盘破通道下沿 + 3 根 5m 确认」= 有效跌破
           成交当根就破位 → 改挂「破位当根最低价」止损（low_stop），触到才平
           其余破位 → 确认那根的收盘价平

9) 48h 熔断 成交后 192 根 15m（48 小时）仍没触发止损/破位 → 市价平
```

**没有固定止盈。** 这是刻意的：它的右尾极肥（正收益集中在少数几笔），任何固定点数
止盈都在砍右尾。所以 `policy.PUBLIC_TP_EXEMPT_KINDS` 一侧必须按 kind 豁免
（5m 尖峰 600 点止盈 + 轨迹止盈），由 `policy.is_public_tp_exempt(KIND)` 判定。

## 3. 为什么只做多

同一组参数、同一段样本拆方向：

| 方向 | 净收益 | 结论 |
|---|---|---|
| 做多（up） | **+0.851%** | 边际的全部来源 |
| 做空（down） | **−0.002%** | 约等于零，纯噪音 |
| 合计 | +0.4285%（107 笔 / t=1.68） | 拆开之后才知道边际在哪一侧 |

报告 §4n 的六种口径里也是同一个结论（做多 +0.42~+0.85 vs 做空 −0.04~−0.27）：

| 挂单 + 破位 | 做多 | 做空 |
|---|---|---|
| ema144 + close | +0.722 | −0.211 |
| ema144 + low_stop | +0.764 | −0.271 |
| **band60 + close** | +0.810 | −0.043 |
| **band60 + low_stop** | **+0.853** | −0.091 |
| band40 + close | +0.418 | −0.065 |
| band40 + low_stop | +0.462 | −0.111 |

机制上也对得上：这套形态的语义是「急跌砸出坑 → 冲高探针被吞没 → 在通道上方接回踩」，
买的是**砸下来之后的反弹回踩**。反过来用（做空 = 冲高之后在通道下方接回落）没有对应的
资金行为支撑 —— 它只是同一个模板的镜像，而镜像那侧没有边际。

所以「只做多」不是偏好，是**用代码焊死**的约束：

```python
# MpinParams.allow_short=False
MP.detect(bars, "down", chan_pb_long.production_params())   ->  ValueError
chan_pb_long.detect_long(bars)   # 只调 side="up"，返回前再 filter(is_long)
```

★ 为什么抛异常而不是返回空列表：返回空列表时，「方向写反」在观测面上与「这段时间没信号」
长得一模一样 —— 那是本项目反复吃亏的静默失效。

## 4. 已知弱点（别把它当「已验证正期望」）

| 项 | 数值 | 含义 |
|---|---|---|
| 样本 | 107 笔 | 只有一个样本集，没有留出段 |
| 净收益 | +0.4285% | 总量级很小 |
| t | 1.68 | **没过**指南 §6 的 t>2 |
| 去最大一笔 | t=1.38 | 单笔依赖明显 |
| 去最大三笔 | t=0.65 | 正收益集中在 3 笔 |
| 胜率/止损率 | 守约成交口径下约 **80%** 被止损结束 | 几何决定的（入场在通道内、止损在通道外） |
| 成本敏感 | 0.07% → 更高即恶化 | 报告 §5：成本 0.12% 时净 t 已转负 |

结论（12-14）：**先 0.2 倍仓位跑真实执行**，攒够样本（尤其真实滑点/成交率）再谈加仓。

★ **2026-12-15 用户裁决覆盖了「先 0.2 倍」这一半**：原话「我要真实上线，该多少仓位就多少仓位！」
→ 降档取消，这条 kind 在 `POSITION_MULT` 里**没有条目**，`position_mult_for()` 返回 1.0（全额）。
「攒够样本再谈加仓」这一半没有被覆盖：不加仓仍然成立，只是不再用小仓位试探。
其余「顺手放宽止损」的改动照样必须重跑回测并更新本报告。

## 5. 代码落点

| 文件 | 本次做了什么 |
|---|---|
| `ai_trader/trading/multipin_plan.py` | 新增 `MpinParams.allow_short: bool = True`（默认不动旧行为）；`detect(side="down")` 在 `allow_short=False` 时抛 `ValueError` |
| `ai_trader/trading/chan_pb_long.py` | **新增**：`KIND` / `STRATEGY_NAME` / `PUBLIC_TP_EXEMPT` / `production_params()` / `detect_long()`；纯计算、无 I/O、无全局状态 |
| `ai_trader/trading/pending_plan.py` | `KIND_CHAN_PB`、`CHAN_PB_ENABLED=True`、`STANDALONE_KINDS`（独立通道启用白名单）+ `standalone_enabled()`、~~`POSITION_MULT[KIND_CHAN_PB]=0.2`~~（2026-12-15 已删除：用户裁决全额上线，无条目 = 1.0） |
| `ai_trader/trading/policy.py` | 公共止盈豁免 + 连亏阈值 8（见 §6 的「载体」说明） |
| `ai_trader/trading/plan_source.py` | `_chan_pb_plans()` 适配器**骨架** + TODO；`plans()` 里加了一条「未接线」可见统计 |
| `tests/test_chan_pb_long_1214.py` | **新增** 8 条守门测试 |
| `ai_trader/web/strategy_doc.py` | **新增**第 11 条策略正文 + 第 15 个决策点（`S-CHANPB`，非塔链——因为未接线）；页面参数表由 `CHAN_PB_ROWS` **一处派生**，与 `production_params()` 同源 |
| `reports/strategy_alignment_standard_2026-12-14.md` | **新增**：策略描述 ↔ 代码实现的对齐标准（**以本策略为范例模板**）；本策略当前的对齐结论在它的第 7 节 |

★ `KIND_CHAN_PB` 与 `chan_pb_long.KIND` 必须是同一个字符串，测试里钉死了；
  `KIND_CHAN_PB` **不能**进 `KINDS` / `ENABLED_KINDS` —— 那条路径要 `PATTERN_SPEC`，
  进去就是 T261 那个 KeyError（整条计划源停产）的形状。

## 6. 接线状态（真实状态，不许含糊）

### 6.1 已经接上（真生效）

| 能力 | 载体 | 验证 |
|---|---|---|
| kind 与参数冻结 | `chan_pb_long.KIND` / `production_params()` | `test_kind_name` / `test_production_params_frozen` |
| 只做多（焊死） | `MpinParams.allow_short=False` + `detect_long()` | `test_long_only` / `test_detect_long_rejects_allow_short_params` |
| 启用白名单 + 开关 | `pending_plan.STANDALONE_KINDS` + `standalone_enabled()` | `test_plan_plumbing` |
| 仓位系数 = 1.0（2026-12-15 取消 0.2 降档，无条目即全额） | `pending_plan.POSITION_MULT`（无条目） | `test_plan_plumbing` |
| 公共止盈豁免 | `policy.is_public_tp_exempt(KIND)` | `test_plan_plumbing` |
| 连亏阈值 8 | `policy.consecutive_loss_pause(KIND, 3) == 8` | `test_plan_plumbing` |

★ **豁免/连亏阈值的载体说明**（必须写清，否则下一个人会以为是笔误）：
`tests/test_mpin_plan_1213.py` 用 `==` 把 `PUBLIC_TP_EXEMPT_KINDS` 与
`CONSECUTIVE_LOSS_PAUSE_OVERRIDE` 钉成了「MPIN 是唯一一个」，而本轮约束是
「不许改既有测试的断言」。所以这条策略走 `policy.KIND_POLICY_EXTRA` 追加登记，
两个判定入口（`is_public_tp_exempt` / `consecutive_loss_pause`）仍然只有一处。
`policy.py` 里留了 TODO：那两条断言放宽成「MPIN 在集合里」之后，应把追加登记并回去。

### 6.2 **没有接上**（差什么，逐条）

**`plan_source.PlanSource.plans()` 不产出这条策略的计划。** `_chan_pb_plans()` 是
适配器骨架（无 I/O、可直接复用），但**没有调用点**；`CHAN_PB_ENABLED=True` 目前
只被这个骨架和一条统计消费。也就是说：**现在打开开关，一张单都不会出。**

要真的接上，缺的是**执行侧**（`thesis` / `engine`），不是产单侧：

1. **「有效跌破用 5m 三根确认」**：`thesis` 现在只有 `invalid_close_price`
   （单根收盘越界即平）。要表达「收盘破 + 3 根 5m 仍破」，得加字段、落库
   （`pending_thesis_store.FIELDS`）、加状态机判定。
2. **「破位后改挂破位当根最低价止损」**（`chan_exit_mode="low_stop"`）：
   `Plan` 只表达「一个限价单 + 一个固定止损」，表达不了「破位后换挂另一张单」。
   要做需要盘中状态机（或把最低价止损预先算进 thesis 的第二个价位字段）。
3. **48 小时时间上限**（`horizon=192`）：现有 `postfill_stall_bars` 是按根数计的
   时间止损，语义接近，但需要确认它与 `horizon` 的时钟口径一致（15m vs 5m），
   并且这条策略要求的是「192 根 15m」而不是别的周期。
4. **每根收盘撤单重挂**（`ttl` 内按新通道改价）：生产挂单一旦挂出就不动；
   不重挂就等于跑另一条规格（实测过：通道上移后那条线早已不是买点，却还挂在簿上）。
5. **成本口径**：研究用 0.07%（maker 进 / taker 出），生产要接真实费率。
   这条线对成本极敏感（§4），必须先确认费率再接线。

★ 在这些落地之前，把 `_chan_pb_plans()` 接进 `plans()` 就是**拿一套近似口径冒充研究口径**。
  所以这里明确写着「未接」，并有一条测试（`test_plan_source_adapter_is_skeleton_only`）
  钉住这个状态：真接上的那天它会红，提醒同步改本节与代码注释。

★ 顺带一条与 MPIN 的对照：`MPIN_ENABLED=False`（因为「确认根内先触线还是先确认」这个
  事实已证否，见板上 T260 / 交接）。本策略**不受那条结论直接影响**（它的成交假设是
  `fill_at_limit_price=True` 的守约口径，且已按 5m 急跌闸重跑），但执行侧同样缺口一堆 ——
  两条线的差别是「证据强度」，不是「接线完成度」。

## 7. 守门测试

```
python -m pytest tests/test_chan_pb_long_1214.py tests/test_mpin_plan_1213.py \
                 tests/test_postfill_rules_1214.py tests/test_kind_plumbing_1214.py -q
# -> 29 passed
   其中 tests/test_chan_pb_long_1214.py 8 条：
     test_kind_name
     test_production_params_frozen
     test_long_only
     test_detect_long_is_long_only_on_real_bars
     test_detect_long_rejects_allow_short_params
     test_plan_plumbing
     test_module_is_pure
     test_plan_source_adapter_is_skeleton_only
```

邻域回归（口径登记 / 仓位 / 扫描统计 / 计划源接线）：
`tests/test_policy_single_source.py`、`tests/test_position_mult.py`、
`tests/test_scan_stats.py`、`tests/test_kind_wiring.py`、`tests/test_engulf.py`、
`tests/test_multipin_1212.py` —— 全部通过。

### 7.1 一次真实数据的冒烟（不是回测，只是确认链路不抛）

最近 4000 根 15m（`data/mp_klines.db`）：

```
chan_pb_long.detect_long(bars)              -> 3 条信号，全部 is_long，kind 全部 = 「15m回调通道多」
plan_source.PlanSource._chan_pb_plans(ctx) -> 0 条计划（本根没有新确认根）
                                              stats = {扫描总数: 3, 本根候选: 0}
```

★ 「本根候选 0」是**预期**：适配器只把「刚收盘那根上刚成立」的信号翻成计划，
  更早的信号在实盘早就过了 ttl 窗口。这条不是「坏了」，是它只取新信号。

## 8. 改参数的纪律

1. 参数只住在 `chan_pb_long.production_params()` 一处；别在回测脚本里另抄一份。
2. 改任何一个值都要：重跑回测（含守约成交口径 `fill_at_limit_price=True`）→
   更新本报告的表 → 同步 `tests/test_chan_pb_long_1214.py` 的冻结断言。
3. 不要为了「多出单」放宽 `min_stop_pct` 或 `wick_shadow_pct`：这两条直接决定
   单笔风险与形态质量，放宽它们等于换一条没验证过的策略。

# 审计修复方案 · 2026-11-28（第二轮）

> 基线：`main` @ `03288fe`
> 来源：全项目四线审计（跑通全流程 / 策略稳定 / 决策留痕 / 实现-文档一致性 + 测试方法与前视偏差 + 跨模块口径引用），
> 三路独立只读审计 + 主审复核。**每条都在代码里定位到行；未经复核的推断不列入。**
> 状态：用户已确认范围，待执行。

---

## 0 · 排在最前面的 P0-0：上一轮我自己引入的回归（未部署）

**问题**：把「交易所真实杠杆」塞进了 `sizing.leverage` 这一个字面键
（`engine.py:6748` `"sizing.leverage": self._eff_leverage()`），
而这个键同时是两种语义：

| 下游 | 位置 | 语义 | 喂真实杠杆后的后果 |
|---|---|---|---|
| `derive().max_stop_distance_pct` | `engine.py:6792` → `pending_plan.py:465-478` | **止损距离的计算基数**（不是闸门） | d_max 1.618% → 0.188%，挂单止损 **1.543% → 0.113%（926点→68点）** |
| `lev_cap` → `resolve_leverage(cap=)` | `engine.py:5708` / `5744` / `6325` | **配置允许的杠杆上限**（`sizing.py:319/349/359` 三处明写） | 103x 被当上限 → 手数放大 6.7 倍，系统主动 `set_leverage(87.7)` |

我原来的说法「让 `plan_position` 的 `max_stop_distance_pct` 自然判止损放不下」**不成立**：
`engine.py:5766-5768` 自己写着「止损已让出成本，risk_frac≈d_max，正好贴着上限，不会超」——
这道闸对挂单路径结构上不可能触发。喂真实杠杆的唯一净效果是缩止损、加杠杆。

### 改法

1. `engine.py:6748` 恢复 `"sizing.leverage": float(getattr(self.tcfg, "max_leverage", 0.0) or 0.0)`。
2. 保留 `_eff_leverage()` / `_refresh_real_leverage()`（每轮现查仍有价值），但**只用于收敛校验**：
   新增 `async _converge_leverage(intent) -> tuple[bool, str]`，实现上面 ①②③ 那条链条：
   - 目标 = `float(getattr(self.tcfg, "max_leverage", 0.0) or 0.0)`（**不是**真实杠杆）
   - 真实杠杆 != 目标 → `set_leverage(目标)`；
     `skipped_orders` → `_clear_foreign_orders()` → 重试（最多 2 次）；
     `skipped_position` → **尽力降**：先撤「占保证金的挂单」（排除 reduce_only），
     再重试（最多 2 次）；仍失败才返回 `(False, "has_position")` 并记 risk_event
   - **缺口（本轮必须补）**：`_reclaim_margin` 的过滤器是**正确**的
     （`engine.py:6131-6133` 明写「另跳过 N 张 reduceOnly 外来单：撤它只会让持仓失去保护」），
     但它只撤**外来单**、且只被保证金闸调用，`skipped_position` 这条路什么都不做。
     → 抽出共用的 `_cancel_margin_consuming_orders(include_own: bool)`：
     判据 = open_orders 里 **排除 reduce_only**（复用上面已验证的过滤口径，不另造），
     `include_own=True` 时才含我方 `AI-pend-*` 进场单。
     两条路径共用同一个过滤函数（同一个事实只有一个来源）。
   - 同时：`live.py` 的 `has_pos` 加**最小仓量阈值**
     （`|positionAmt| < 最小下单量` 视为空仓，用户 2026-11-28 拍板），
     否则一笔灰尘残仓会永久阻断降杠杆
   - 调完**复读真实杠杆**，只有在 `== 目标` 时才返回 True
   - 调用点：`_place_pending_order` 真正下单前；返回 False 则**不下单**，
     写 `risk_events("leverage_not_converged")`，日志给出三个数（真实杠杆 / 目标 / 爆仓距离）
3. 爆仓距离复核（可选加强）：收敛成功后用真实杠杆算一次
   `liq_dist_pct = (1/lev - mmr)*100`，若 `策略止损距离 >= liq_dist_pct / SAFETY_MULT`
   说明**目标倍数本身配置得过高**（不是账户问题），写 `risk_events("target_leverage_too_high")`。
   这条只报警不改行为——因为在这种情形下策略止损才是该被质疑的那一方。
3. 行为说明（**2026-11-28 用户再次纠正后改写**）：

   **正确口径是「系统优先」，不是「停手」。** 用户多次强调的规则：
   > 没有持仓时，以系统优先。合约金额和杠杆不对的时候，可以撤掉之前的限价挂单，
   > 调整杠杆到系统要求的倍数，再下单。

   因此 103x 不可能成为「停止开仓」的理由。开仓前的正确链条是：

   ```
   ① 读交易所真实杠杆（_refresh_real_leverage）
   ② 若真实杠杆 != 目标倍数（tcfg.max_leverage，当前 22x）：
      调 set_leverage(target)
        - 成功            → 继续
        - 返回 skipped_orders（被挂单占着保证金）
              → _clear_foreign_orders() 撤掉挡路的挂单
              → 重试 set_leverage(target)（带次数上限，不要无限重试）
        - 返回 skipped_position（有持仓，降杠杆需更多起始保证金）
              → **尽力先降**（2026-11-28 用户纠正：不许把这当放弃的理由）：
                  撤掉**占保证金**的挂单 = 全部 open_orders 里
                  **排除 reduce_only 的单**（保护单不占保证金，必须留着；
                  要撤的是进场挂单：多头 BUY LIMIT / 空头 SELL STOP，
                  包括我们自己的 `AI-pend-*` 与非我方的人工单）
                  → 重试 set_leverage(目标)（上限 2 次）
              → 仍失败（仓自身占的保证金腾不出来，−2028 照旧）
                  → 才跳过本次开仓并记 risk_event("leverage_not_converged")
                    （此时止损仍在爆仓价之外，开了也没有保护）
   ③ 调整后**复读一次真实杠杆，验它确实等于目标**（不能只看返回值就当成功）
      - 等于目标 → 继续开仓（此时爆仓距离 = 1/22 推出的 4.045% > 止损 1.543%，安全）
      - 仍不等于 → 不开仓，写 risk_events("leverage_not_converged")
   ④ 只有第③步确认收敛之后，才允许下单
   ```

   关键点：**它靠「先降杠杆」来满足不变量，而不是靠「拒单」来回避风险。**
   我上一版写的「103x 下系统会停止开仓、这是正确代价」是错的——
   那等于把「该调整的东西」变成「该放弃的机会」，与用户反复强调的规则相反。

   仍然成立的部分：`_eff_leverage()` 喂进 `sizing.leverage` 是 bug（缩止损+放大手数），
   必须撤；真实杠杆只用于 ②③ 的**收敛校验**与 ④ 之后的爆仓距离复核，
   **不参与止损距离与手数的计算**。

   现有代码已实现 ② 的 `skipped_orders → _clear_foreign_orders → 重试`
   但**从未在实盘跑过**（`HANDOFF` 记「只验证了无信号→跳过」），
   因此本轮必须补上 ③ 的复读校验与 ④ 的门禁，并补测试覆盖三条分支。

### 验证
- 新增 `tests/test_pending_leverage_guard.py`：
  - `_real_lev=103` + 1.5% 止损 → 不下单、写 risk_event、`set_leverage` 不被调成 87.7
  - `_real_lev=22` → 正常下单
  - `_real_lev=0`（查不到）→ 回退配置值，正常下单（离线/纸面不受影响）
- 断言 `sizing.leverage` 与 `derive()` 用的仍是 `tcfg.max_leverage`。

---

## 1 · P0-1：出场有两个执行者，只有一个写留痕

**问题**：挂单仓真正的止损执行者是交易所地板单 `STOP_MARKET`（`_maintain_system_protection`，
`engine.py:2419` 每 3 秒、`:7560` 对 `self.pos` 挂，与 `strategy` 无关）。
触发后走对账路径 `engine.py:1578-1605` `_settle_close` + `:1609` `self.pos=None`，**全程不碰 `pending_theses`**。
下一根 5m：`engine.py:4627-4643` 见 `state=="FILLED" and not filled_ts and not self.pos`
→ 写 `pending_phantom_filled` + 改 `CANCELLED`。
而 `filled_ts` 的唯一写入者 `pending_thesis_store.set_fill()`（`:272-277`）**零调用**。

**后果（比「字段恒 0」严重）**：
- 亏损单的 `net_r` 基本进不了库 → `pending_theses` 只剩赢的样本，**方向性乐观**（生产 19 条已平仓 18 条 0 就是这个）
- 真实成交被判成「幽灵成交」，`CANCELLED` 的语义（`thesis.py:39-42`「根本没挂过单」）被用在真实持仓上
- 三处留痕（thesis / trades / risk_events）互相矛盾

### 改法（三处，缺一不可）
1. **补 `set_fill`**：`_pending_book_fill` 落账成功后调
   `self.pending.set_fill(th.thesis_id, fill_ts, fill_price)`，`fill_ts` 用**交易所成交时刻**（见 §6），
   `fill_price` 用**真实均价**（见 §5）。
2. **地板单平仓回写**：在 `_settle_close` 或其后，若平的是挂单仓（`pos["origin"]==ORIGIN_SYSTEM`
   且 `pos.get("thesis_id")`），必须
   `set_exit(thesis_id, exit_ts, exit_price, net_r)` + 落终态（TP/SL 按触发来源判定）。
   找不到 `thesis_id` 时写 `risk_events("pending_exit_unattributed")`，**不许静默**。
3. **幽灵判定收紧**：`engine.py:4627` 那段在判 `CANCELLED` 之前，必须先去交易所查该 `client_id`
   的真实状态（`query_order`）：
   - `FILLED` → 走「补落账」而不是判幽灵
   - `CANCELED/EXPIRED` → 才允许判幽灵
   - 查不到 → 不判定，记 `pending_phantom_unverified` 等下一轮

### 验证
- `tests/test_pending_floor_exit.py`：地板单平仓 → `net_r` 有值、`filled_ts` 非 0、thesis 落终态
- `tests/test_pending_phantom.py`：`FILLED` 但 `filled_ts==0` 不许判 CANCELLED；`CANCELED` 才判
- 回归现有 `test_pending_freeze_tail.py` / `test_pending_chain.py`

---

## 2 · P0-2：生产与文档/回测不是同一个策略（行为变更，单独一轮）

这三条会**改变实盘行为**，必须带回测对照，不能和留痕修复混在一起上。

### 2.1 `WINDOW_VOL_MULT` 1.5 vs 定案 3.0
- `plan_source.py:76-78` 自己定义了 `WINDOW_VOL_MULT = 1.5`，并在 `:244-247` **显式覆盖**了
  `pending_plan.build_open_windows` 的默认值 3.0（那里注释写「常数在这里是唯一来源」）。
- VOL-1（`3011890`）定案 1.5 → 3.0，依据 `tools/calibrate_vol_gate2.py`；`tests/test_vol_gate_rule.py:165` 也断言 3.0。
- `git show 3011890 -- plan_source.py` 只改了 `kinds=`，**没改这两行** → 定案从未生效。
- 改法：`plan_source.py:77-78` 改为引用 `P.WINDOW_VOL_MULT` / `P.WINDOW_VOL_WIN`，删除本地副本。

### 2.2 `claim_on_entry` 没接进生产 → 倒V/三引线 实际是 15m 挂单
- `engine.py:4752-4754` 调 `_T.step(th, b15, book, ...)`，**`claim` 与 `claim_on_entry` 都没传**；
  `pending_plan.claim_for()` 全仓无人调用；`to_thesis()` 不往外传 `claim_on_entry`（`Thesis` 无此字段）。
- 于是 `thesis.py:1254` `ask = ask_on_subs or (sb is bar)` 走粗周期分支，只设 `armed_bar_ts`、
  不设 `armed_at_sub_ts`；`_pending_start_index` 用 `bisect_left(b15_ts, bar_ts)`。
- 具体后果：三引线 10:05 信号 → 落到 10:15 那根 15m → **10:30 才挂单**（文档说 5m 收盘即挂）。
  倒V 是 STOP 单，这段窗口里触价被穿过 = 实盘变成「挂出即成交」的追单，
  而回测里这些样本已按 `already_triggered` 丢弃 → **回测样本与实盘样本不是同一批**。
- 改法：`Thesis` 加 `claim_on_entry` 字段；`to_thesis()` 透传；`engine` 在 `_step_pending` 里调
  `_T.step(..., claim=_P.claim_for(plan/row), claim_on_entry=...)`；`run_plan()` 与生产共用同一路径。
- **附带影响**：`horizon_bars=12` 的单位随路径变（细周期 12×5m=1h，粗周期 12×15m=3h）。
  接上 `claim_on_entry` 后倒V/三引线会从 3h 变成 1h 存活期 —— 这是文档与 `HANDOFF §26-16` 的口径，
  但要先确认这是不是想要的。**这一条需要在动手前拍一次板。**

### 2.3 三引线不去重（声称已修，实际未落地）
- `WINDOW_GATE[KIND_WICKS]=False` → `dedupe_plans` 里 `wkey=None` 直接 `continue`（`pending_plan.py:2212`）。
- `3011890` 提交信息说「顺带修掉」，`git show` 证明 `dedupe_plans`/`WINDOW_GATE` 未被改。
- 11-28 三引线已重新启用 → 同一 setup 可连续出 N 条、挂 N 张同价单 = N 倍仓位（§23.19 记录过的事故形态）。
- 改法：三引线用一个自造的「近邻键」（如 `(kind, direction, floor(claim_ts / (5*60_000)))`）参与去重，
  而不是继续用 `None` 走「不去重」分支。

---

## 3 · P1：回测口径错，导致结论量级错 15 倍

### 3.1 `bt_wicks_ab` 用 legacy 止损几何
- `tools/bt_wicks_ab.py:151` 传裸 `P.PendingParams()`，`max_stop_pct=0`
  → `pending_plan.py:466` 止损落回「振幅×0.25」旧规则，止盈走 legacy 分支。
- 生产必须带 `max_stop_pct`（`tests/test_pending_wiring.py:562` 就守着这件事）。
- 实测（同一批信号、只换这一个参数，n 都是 561/642）：
  | 口径 | up 均R净 | down 均R净 |
  |---|---|---|
  | legacy（工具原样） | −0.716 | −0.767 |
  | 生产（max_stop_pct=1.618） | **−0.046** | **−0.059** |
- 改法：工具改为从 `sizing.derive()` 取生产参数（与 `_pending_params()` 同源），
  并把 `test_vol_gate_rule.py:183-186` 里写死的 −0.716/−0.767/−894R 一并更正。
- **注意**：方向结论（负期望）不变，量级差 15 倍。此前基于 −0.716R 做的「要不要关掉」判断需要重看。

### 3.2 `bt_engulf_ab` 手续费平铺
- `tools/bt_engulf_ab.py:129` `fee_r = entry*0.0007/risk` 对每笔平铺 taker 往返；
  生产用 `pending_plan.round_trip_costs`（赢的一路 maker 进 + maker 出）。
- 实测：UP +0.268 → **+0.339**；DOWN −0.072 → **−0.017**；合并 +0.107 → **+0.170**。
- 改法：调用 `round_trip_costs()` 按赢/亏分路计费。
- 含义：「做空把 +0.268 拉到 +0.107」应更正为「+0.339 → +0.170」；做空并非「明显差」。

### 3.3 ERM 结构边界：回测与生产取相反极值
- `tools/bt_erm.py:110` 空单取前 16 根**最高价**；`expectation.py:165-167` 空单取**最低点**。
- 生产走 `expectation.boundary_from_bars`（`engine.py:8142`）。
- 实测 ③（`(c-boundary)*d <= 0`）单根命中率：**生产口径 94.6% vs 回测口径 5.0%**。
  生产里 ③ 近乎恒真 → 「三项齐备」退化成两项；`MFE_ACTIVATE_R=1.0` / `STAND_BACK_N=1`
  是在回测那套规则上选的、在生产那套上跑。
- 测试各钉一个、都绿：`tests/test_erm_tools.py:97`（110.0=最高价）vs
  `tests/test_erm_expectation.py:206`（99.0=最低点）。
- 改法：**先拍板口径**（③ 的边界到底是「反抽回前高」还是「跌破后回到前低下方」），
  然后两侧共用一个函数，删掉另一份实现；两份测试改成同一组断言。
- **这一条需要用户裁决，不是纯技术选择** —— 它决定 ERM 是「频繁离场」还是「稀有离场」。

### 3.4 `detect_inverse_v` 守卫的时钟不一致
- `pending_plan.py:2688` 用 `close_ms = decision_ts`（信号 5m 收盘）✅
- `pending_plan.py:2726` `close = float(bar.c)`，而 `bar` 是 `bisect_right(...)-1` 取到的
  **包含信号 5m 的那根 15m 桶** → 收盘时刻晚 5~10 分钟。
- 实测：只改这个 15m 收盘价，判定从 `ok` 翻成 `precondition:not_below_ema30m_for_down_background`。
- 夹具 `flat15` 把 15m 收盘铺成常量，**结构上测不出该缺陷**，12 条 `test_inverse_v_*` 都建在它上面。
- 改法：守卫用「`<= decision_ts` 的最后一根 15m 收盘」（或直接用信号 5m 收盘），
  并把 `_v_ctx` 改成 15m 收盘随 i 变化。
- **前置确认**：生产 `kbar_evolution` 是否含未收盘根（`SELECT max(ts)+900000 > now FROM kbar_evolution WHERE interval_ms=900000`）
  —— 含则性质是前视，不含则是陈旧价，两种都要改但描述不同。

### 3.5 假绿测试
- `tests/test_live_pending_orders.py:156-173` `test_cancel_after_fill_...`：`cancel_order` 的返回值从未断言。
  改为 `assert (await ex.cancel_order(...)) is False`。
- 整体：`tools/bt_*.py` 6 个文件产出本项目所有 R 数字，`run()/scan()/settle()/simulate()` **零覆盖**，
  且「回测口径 == 生产口径」这一层没有任何对拍测试。新增一个对拍测试：
  同一批信号 → 生产路径与回测路径 → 比 `stop/target/target_ok` 逐字段相等。

---

## 4 · P1：留痕可用性（改动小、收益大）

| 项 | 位置 | 改法 |
|---|---|---|
| 成交价用计划价 | `engine.py:5405-5406` `entry = float(th.order_price) or entry` 无条件覆盖 | 优先用 `query_order(client_id).avg_price`；取不到才回退计划价，并记 `pending_fill_price_planned` |
| `entry_ts` 是落账时刻 | `engine.py:5380` `now_ms` → `:5428` trades.entry_ts | 改用交易所成交时刻；同时把 `live_ledger.TRADE_MATCH_TOL_MS=180_000` 的匹配改成「先按 client_id 关联，再按时间兜底」 |
| `decisions` 无 thesis_id | `engine.py:5002` `tid.split("|")[0][:12]` | `trade_db.decisions` 加 `thesis_id` 列；`_log_decision` 传真 id |
| `orders.decision_id`/`trades.decision_id` 恒 NULL | `trade_db.py:145/182` | 挂单路径补写 `orders` 行（当前 `_place_pending_order` 完全不写），并带 `decision_id` |
| 4R 止盈基数 | `pending_plan.py:521-531` 止损 `d_max-cost` / 止盈 `d_max*4` | 统一基数（建议都减 cost），使 R:R 恒为 4.0；否则杠杆越高止盈越远（22x=4.19R、103x=6.65R） |
| 单仓门不拦已挂单 | `engine.py:5972-5996` 只看 `self.pos`/`adopted_pos` | 增加「已有同 kind 的 ARMED 计划」也拦 |

---

## 5 · P2：文档与消费侧

- **三个形态没有 SPEC**：三引线 / 倒V / EMA拒绝 只有 HANDOFF 讨论章节。
  11-20 三引线整段重写后，`§18.2`（连续三根）、`§21.1`（−1tick 挂单）、`§21.5`（`wick_bars`/`wick_min_pct`）
  **全部过期且未标作废**。至少加「已作废，见 §26-16」。
- `SPEC-15m反包K策略.md`：头部「代码尚未实现」、`§2.5/§3` 的 24h 超时闸（代码里**不存在**且是用户裁决删除的）、
  `§4` 的 C1-C10 待实现清单（C10 风险键与 v1.3 冲突）。
- `SPEC-反包K-改造方案.md` 整篇过期且自相矛盾（0.8 档 vs 代码 0.9），建议标注「已被 SPEC-15m反包K策略.md 取代」。
- `engulf.is_down_engulfing` docstring「当前未启用」→ 它正是生产做空反包的判据；`SPEC-SnR-吞没位.md:47` 照抄了这句。
- `pending_plan.py:1364/1471-1472`：`ref_wick` 误写成 `wick_b`（应与 `confirm_wick` 不同）。
- `unresolved_reason` / `transitions` / `trace` 引擎零消费（`thesis.py:1558` 赋值，docstring 写着「引擎必须显式处理」）；
  `Transition.evidence`（自称「可回溯的全部」）一条没落库。

---

## 6 · 执行顺序与门禁

| 批次 | 内容 | 是否改实盘行为 | 门禁 |
|---|---|---|---|
| **A** | P0-0 撤销回归 + 杠杆**收敛链**（撤挡路挂单→调到目标→复读校验→才下单） | 是（首次真正跑 `skipped_orders` 分支） | 全量绿 + 单元测试覆盖三条分支 + 部署后盯 `杠杆已设置为 Nx` / `leverage_not_converged` |
| **B** | P0-1 地板单/`set_fill`/幽灵判定 | 否（只改留痕） | 全量绿 + 生产库自查 SQL |
| **C** | §3 回测口径 + §4 留痕 | 否 | 重跑所有 bt_*，把更正后的数字写回文档与测试 |
| **D** | P0-2 三条行为变更（2.2/2.3/2.1） | **是** | 需先拍板 2.2 的 horizon 口径；带回测对照单独一轮 |
| **E** | §5 文档 | 否 | 无 |

**A 与 B 可以同一轮做完再部署；C 必须在「再引用任何 R 数字」之前完成。**

### 需要用户拍板的两处 —— 已拍板（2026-11-28）

1. **§2.2 `horizon_bars` 时钟** → **按声明时钟：12 根 5m = 1 小时**。
   接上 `claim_on_entry` 后，倒V/三引线 的挂单存活期从现状 3h 变为 1h，与文档、`HANDOFF §26-16`
   及回测口径一致。`thesis.py:1495-1496/1696-1708` 的粗周期分支保留（反包K/EMA拒绝 是 15m 声明，
   仍按 15m 计数），但两条分支的口径必须在 docstring 里写清「按声明时钟的根数」，
   并删掉 `pending_plan.py:293-300` 里「12 = 3 小时」的绝对表述。

2. **§3.3 ERM ③ 边界** → **取前 N 根最高价（回测口径）**。
   即：空单 `boundary = max(high[prior N])`（③ = `c >= boundary`，稀有）
   多单 `boundary = min(low[prior N])`（③ = `c <= boundary`，稀有）
   与 `tools/bt_erm.py:110` 一致；**改的是生产侧** `expectation.py:165-167`（现状对两个方向都取了相反的极值，
   使 ③ 近乎恒真、命中率 94.6%）。
   注意连带影响：③ 从「近乎白送」变成「稀有事件」后，`MFE_ACTIVATE_R=1.0` / `STAND_BACK_N=1` / `REBOUND_R=0.5`
   这组参数需要**重新标定**，因为 `docs/REPORT-ERM-回测.md` 的「#41 +0.93R 改善」在生产口径下不可复现。
   → 落地顺序：先改边界并让两侧共用同一函数、两份测试改成同一组断言，**再单独一轮重标定 ERM 参数**。

---

## 附：不受影响、已复核排除的点（避免下一轮重复审）

- 探测器不读未来下标；`build_open_windows` 的 `hours[i+1:]` 逐步等价于因果重算。
- `LineBook.at()` 有 `ready_ms <= close_ms` 硬过滤；`engulf.regime_ok` 取 `i-1` 且测试能区分 i 与 i-1。
- 同根歧义两个 bt 工具都「先止损后止盈」= 保守，正确。
- 无「信号根同根成交」（`range(i+1, …)` / `start = bar_index+1`）。
- 「两个 R 并存」（定仓/记账=止损R，反包止盈=振幅R）有 `docs/CONVENTION-两个R.md` 定案，三处 docstring 同步，不报。
- `tools/bt_engulf_ab.py` 的 R 单位与实盘 `net_r` 一致，回测与实盘在这条上没有分叉。
- 交易所「桩绕过生产校验」在本仓库基本不存在（`tools/fake_binance.py:510-512` 真按币安报文拒 `stopPrice`）。
- 多空方向镜像（`triggers_when_price_falls`、`_stop_hit`、`_target_hit`、ratchet、panic、
  `break_rules.assess`、`tranche_prices` DOWN 分支、`regime_ok` G3/G4）逐个看过，无写反。

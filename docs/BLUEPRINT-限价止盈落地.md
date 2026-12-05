# 落地蓝图：成交后挂 reduce_only 限价止盈（T153）

> 状态：**已实施**（2026-12-05，本地全绿，待部署）。实施记录见文末「落地实况」。

## 为什么做

`docs/REPORT-跌破支撑策略.md` 第十/十一节，`tools/bt_maker_exit_15m.py`：

    15m n=470   净期望 +0.0509R → +0.1014R
    毛期望与胜率完全不变（+0.3257 / 44.3%），只把 44% 的 target 出场
    从 taker 0.05% 换成 maker 0.02%
    选参段 +0.1325 / 留出段 +0.0289 —— 本策略首个两段同正

止盈触发点扫 0%~98% 六档**一字不差** ⇒ **不需要触发单**，成交后直接挂即可。
止损侧不要改限价：每一档都输给只改止盈（② +0.1014 vs ③ 最好 +0.0778）。

## 落点（全部已确认）

| 位置 | 用途 |
|---|---|
| `engine.py:7937` `_pending_book_fill()` | 挂单成交落账主函数，末尾 `return "booked"` 在 **8196** |
| `engine.py:8151-8165` | `self.pos` 建仓处，含 `stop` / `target` / `side` / `qty` / `thesis_id` |
| `engine.py:8182` `self.pending.set_fill(...)` | 成交时刻落库，就在这后面挂止盈单最合适 |
| `engine.py:10962-10966` | **交易所侧下单的现成范式**（地板单） |
| `engine.py:9576-9579` | 平仓专用入口 `market_order(reduce_only=True)` |

下单范式（照抄 `_place_floor` 那段）：

```python
order, err = await place_fn(
    close_side, qty,
    order_type="LIMIT",
    price=target_q,          # 目标价，round 到 tick
    reduce_only=True,        # ★ 双保险之一：只减仓
    client_id=target_client_id(tid),   # 新前缀，例如 AI-tp-<tid>
    time_in_force="GTC",
    working_type="CONTRACT_PRICE",
)
```

`close_side` 必须与持仓相反：`long → SELL`、`short → BUY`。

## 必须处理的六件事（少一件就是坑）

1. **不许变成反向开仓**：`reduce_only=True` + `close_side` 方向双保险。
2. **挂失败不许静默**：`logger.error` + `db.log_risk("pending_target_order_failed")`
   + `_push`。否则止盈无人执行，只剩地板单，而日志里看不出来。
3. **止盈单必须是「目标价的挂单」，不是「目标价的触发出场」** —— 前者
   maker（0.02%），后者 taker（0.05%）。这是整个改造唯一的目的。
4. **目标价变更时要撤旧改新**：加仓那段（`engine.py:8113-8130`）会收紧
   `self.pos["target"]`，此时旧止盈单的价格已经过期，必须撤掉重挂，
   否则止盈挂在过时价位上。
5. **仓位消失时撤残留止盈单**：否则下一笔仓会被它误平。参考
   `_cancel_system_stop_order` 的做法，加一个 `_cancel_system_target_order`。
6. **兜底必须仍在**：本地 `_pending_close` 的市价平仓路径**保留**。
   限价单可能挂不上、可能被跳过，那就退回现在的行为 —— 不许让仓位
   变成「没有出场」。这条是整个改动的前提，删掉它就是拿仓位安全换手续费。

## 验收

- 单测：成交后是否挂出 reduce_only LIMIT @ target_price；方向是否相反；
  rejected 时是否落风险事件 + 推送；仓位消失时是否撤残留单。
- 变异闸新增锚点，例如把 `reduce_only=True` 改成 `False` 必须变红。
- 全库 pytest（当前基线 4091 passed / 2 skipped）+ 口径闸 24/0 + 变异闸。
- 部署后用 `tools/verify_deploy_evidence.py` 在**日志**里确认出现
  reduce_only 目标单，不许只看 `systemctl is-active`。
- 部署后要能回答：这笔仓现在有几个出场兜底？答案必须是「至少一个」。

## 一个必须提前想好的问题

限价止盈挂在目标价上，如果价格**跳空越过**目标价（gapper），限价单会以
**更好**的价格成交（对交易者有利），这是好事。但如果价格到目标价附近
**从未逐笔穿过**（例如只差一个 tick），限价单不成交，而本地 `_pending_close`
的市价路径会在同一根 K 上把仓位平掉 —— 那就是 taker。

所以线上要观察的指标：**target 出场里 maker 占比**。回测假设 100%，
实盘一定低于 100%，净期望的改善会按这个比例打折。

---

## 落地实况（2026-12-05）

### 与蓝图的三个偏差（都是故意的）

1. **挂单不放在 `_pending_book_fill` 末尾，而是放进 3 秒链路的收敛循环**
   （`_maintain_system_target`）。理由：落账只发生一次，而"维修那张单"是
   另一件事 —— 重启后内存是空的、加仓后目标价收紧了、仓位被系统外平掉了，
   这三种都与落账无关。写成"落账后挂一次"会漏掉全部三种。
   代价是最坏 3 秒延迟（成交到挂上）。
2. **多了「成交回填」这一步**（`_reap_system_target_fill`）。蓝图只写了挂单，
   没写"这张单成交了怎么办"。这一步是必需的：不记账的话对账会把"止盈正常
   兑现"判成"我方单成交、回报丢了" → `guard.position_mismatch` → **硬停**。
   止盈是 44% 的出场方式，不能每笔止盈都硬停一次。
   `_pending_close` 开头也会先问一次，避免"止盈已成交还市价砸一遍"。
3. **平仓记账抽成了 `_book_pending_exit`**。市价出场和限价出场是同一个事实
   （这笔仓平在什么价、付了多少费）的两个来源，本项目「同一事实两个来源」
   已经出事过 8 次。两个来源都只交出 `(exit_price, fill_fee)`，记账只有一份。

### clientOrderId

`AI-TPT-<entry_ts>`（`SYSTEM_TARGET_CID_PREFIX`）。与地板单 `AI-SLP-`
**必须不同前缀**：两者都按 entry_ts 命名，同一秒开仓会撞 id，事后反查
"谁平的"就会查到错的那张单。

### 平仓费口径

限价单成交时只能拿到 `/fapi/v1/order` 的回报，它**不带 commission**，
所以平仓费按 **maker 费率**估算（`_est_target_fee`），日志里写明是估算值。
方向安全：maker(0.02%) < taker(0.05%)，按 maker 估只会让净盈亏略微乐观
一点点（0.03% 量级），不会伪造盈利。

### 现在的出场兜底（部署后要能回答的那一问）

一笔策略仓同时有三个出口，**任何单张单失效都还有别的**：

1. 交易所侧 `AI-TPT-<entry_ts>`：reduceOnly 限价单挂在目标价（maker，主路径）
2. 交易所侧 `AI-SLP-<entry_ts>`：reduceOnly STOP_MARKET（止损，taker）
3. 进程内 `_pending_close`：市价平仓（taker，兜底；限价单挂不上时就是它）

### 闸门结果

| 闸 | 结果 |
|---|---|
| 全库 pytest | **4109 passed / 2 skipped**（基线 4091 + 新增 17 条 + 其他） |
| 口径闸 `tools/diag_caliber_audit.py` | **24 通过 / 0 违规** |
| 变异闸 `tools/diag_mutation_gate.py` | **166 抓住 / 0 存活 / 0 无效**（新增 10 条止盈单锚点） |

---

## 部署记录（2026-12-05 12:53 北京时间）

| 步骤 | 结果 |
|---|---|
| 生产 engine.py 与仓库 HEAD~1（4a8d16a）逐字符比对 | **完全一致**（先确认服务器上没有 git 之外的hotfix，才敢覆盖）|
| 备份 | `ai_trader/trading/engine.py.bak-t153`（回滚就 `cp` 回来 + restart） |
| 上传 + 双向 md5 | `f80772a1cc17c84c6b01874e694b76fe` 两边一致 |
| 服务端导入自检 | `IMPORT_OK`；`SYSTEM_TARGET_CID_PREFIX = AI-TPT-`、`_maintain_system_target` 存在 |
| 重启前持仓 | **空仓**（10:15:06 那笔已平），重启不会留下无人管的仓 |
| `systemctl restart ai-trader` | active（SSH 会掉一次，是文档里写明的现象）|
| 重启后日志 | 实盘对账通过（持仓 0 与库一致）、5 条不变量自检通过、**ERROR/CRITICAL 0 条**、POLL_STALE 0 条 |
| 生产 venv 里跑真实代码路径（替身执行器，不发单） | 挂出 `LIMIT reduce_only BUY 0.021 @ 44109.50, cid=AI-TPT-1796430600000`（目标价量化到 tick）；模拟成交后按 44109.46 关账，毛 +10.78 / 费 0.372（开仓 0.187 + maker 0.185）/ 净 +10.41 —— **两段路径都跑通** |
| 新观测工具 `tools/check_target_maker_share.py` | 已部署并跑出**上线前基线**：最近 7 天 42 笔已平，target 出场 maker **0** / taker **5**（净 −4.11U），其它 37 笔 |

### 上线后必须盯的两个数

1. **maker 占比**：`python tools/check_target_maker_share.py --days 7`。
   第一次出现 `target 出场 · maker` 且占比 > 0，才算这条改造在生产上真的生效了。
   改善量 ≈ `0.0505R × 占比`，低于 90% 要回去查 `pending_target_order_failed`。
2. **`pending_target_ordered` 风险事件**（每挂一张单一条）与
   `[止盈单] 交易所侧限价止盈单已挂` 日志行：这是"单子真的躺在交易所上"的直接证据。

### 回滚

```bash
cd /home/cryptobot/ai-trader
cp -a ai_trader/trading/engine.py.bak-t153 ai_trader/trading/engine.py
systemctl restart ai-trader
```
回滚后止盈回到「本地判断 + 市价平仓（taker）」，与 12-05 之前的线上行为一致；
交易所上**已挂出的 AI-TPT- 单**不会被自动撤，需要手工撤一次
（或用回滚前先跑一遍维护让仓位消失分支去撤）—— 它们都是 reduceOnly，不会开新仓。

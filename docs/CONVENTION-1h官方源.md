# 约定：1h K 线只认交易所官方源

> 定于 2026-11-27。起因是一次真实事故：`bars_1h` 里 143/2746 根与交易所不一致，
> 其中 117 根振幅不足真值的 80%，最坏一根 **0.1 点 vs 官方 1334.7 点**。
> 而这些 high/low 会被拿去算止损和止盈。

## 一句话规则

**1h 的 OHLC 只有两个合法来源：交易所官方 K 线（`src='official'`），
或者"明确标注为未验证"的本地聚合（`src='local'`）。后者不能覆盖前者，
也不能单独作为开仓依据。**

## 为什么 1h 单独需要这条规则（15m / 5m 不需要）

本地聚合（`market/agg.py`）用"**收到的第一笔成交价**"当 open，high/low 只覆盖
收到的成交。所以：

| 周期 | 一个桶需要连续积累 | 与币安实测一致率 | 振幅不足 80% 的比例 |
|------|------------------|----------------|-------------------|
| 5m   | 5 分钟           | 96.3%          | 2.5%              |
| 15m  | 15 分钟          | **99.8%**      | **0%**            |
| 1h   | 60 分钟          | 76.3%          | 19.4%             |

桶越长，要求"这 60 分钟内一次都不断线"就越苛刻。WS 一断、进程一重启，
这一小时就永久缺了那一段成交，**而且再也补不回来**（那个时段已经过去）。

15m 干净到可以直接用，所以**反包（15m）不吃 1h**，不受这条规则约束 ——
这是刻意的：不要因为"1h 有问题"就把反包也停掉。

## 这条数据会一路影响到哪里（改之前必须知道）

```
bars_1h.high/low
  └─ range/engine.build()        → 区间四线（soft/hard 边界由 high/low 推出）
  └─ PlanContext.h1_prev2_amp()  → 前两根已收盘 1h 里较大的振幅
       └─ plan_prices()
            stop   = max(1h_amp × stop_frac, amp5 × stop_floor_mult)
            target = 1h_amp × target_mult
```

振幅偏小的后果：**止盈贴脸、止损静默退化到 5m 下限，而账上仍按 1R 记账**。
`evidence` 里只会记 `floor_binds`，不会报错。

## 三层防线（缺一层就会静默退化）

1. **唯一取法** `ai_trader/market/official.py`
   官方 K 线的下载与校验只有这一份实现（4h 趋势和 1h 区间共用）。
   三条校验：未收盘拒绝、0/负价拒绝、`h < max(o,c)` 或 `l > min(o,c)` 拒绝。
   `SRC_OFFICIAL` / `SRC_LOCAL` 两个标记也只在这里定义。

2. **写入优先级** `range/store.py::upsert_bars_1h`
   `ON CONFLICT DO UPDATE ... WHERE bars_1h.src IS NOT 'official'
   OR excluded.src = 'official'`
   —— 官方永远能覆盖本地，本地永远不能覆盖官方。删掉这个 WHERE 就全废了，
   所以 `tests/test_h1_official_source.py` 里有一条专门钉它。

3. **决策闸** `PlanContext.h1_prev2_amp`
   这两根里只要有一根 `src != 'official'`，就返回 None 并向 stats 记
   `h1_unverified` → 该形态本根不出计划。**fail-closed**：
   宁可不做这笔，也不拿没对过账的振幅定价。

## 在线对账 vs 历史重刷（两件事，别混）

- **在线**（`range/live.py::poll_official` + `reconcile_official`）
  只负责"最近这一小时是权威的"。网络请求全部在一个**独立 asyncio 任务**里、
  在 executor 线程里跑；`advance()` 只读 `_off_cache`，一行网络代码都没有 ——
  否则每小时会卡住交易主循环最长 15 秒。
- **历史**（`tools/rebuild_range_1h.py`）
  整段重刷 + 重算四线，会**改变四线数值**（边界来自 high/low，这是必然结果）。
  流程：`--dry-run` 看差异 → 备份 → 停服 → 重刷 → 起服 → 按官方逐根验收。

## 开关

`AI_OFFICIAL_1H=off` 只给离线回放和单元测试用。**生产不要关**：
关掉等于允许拿本地聚合的 1h 定价，而这正是本约定要消灭的那件事。
它已写进 `deploy/env.server.example` 与 `deploy/install_server.sh`，
`tests/test_deploy_env_completeness.py` 会盯着"代码读了但模板没写"。

## 改这块代码时的自检清单

1. 有没有别的地方**自己写了一份** `official` / `local` 字面量？（会静默失效）
2. 新加的 1h 读写路径，传了 `src` 吗？不传 = 保留原标记（不会降级，但新行是 NULL）
3. 有没有在 `advance()` 的调用链里引入网络 I/O？（那是同步跑的）
4. `python -m pytest tests/test_h1_official_source.py -q` 是否全绿？

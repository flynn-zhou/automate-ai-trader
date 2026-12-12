# 为什么生产 kbar_evolution 只剩 3 天（2026-12-13 定位）

## 一句话

演化层是**只接尾巴、从不重建**的：每 5 分钟一轮，每轮只算 22 根
（1 根新 bar + 21 根预热）。所以它一旦被清空，就只能靠自己每 5 分钟长回 1 根 ——
永远补不回历史。而新鲜度闸只检查 `MAX(ts)`（落后几小时），**从不检查覆盖深度**，
于是"只剩 3 天"这件事对监控完全隐形。

## 事实链（全部有库内或 journald 证据）

### 1. 运行时不写演化层，只有定时任务写

`ai_trader/**` 里没有任何 `build_and_persist_facts` 调用点。唯一的写入方是：

```
ai-trader-kbar.timer  (OnCalendar=*-*-* *:00/5:00)
  └─ ai-trader-kbar.service
      └─ tools/kbar_tick.sh
          ├─ 每 5 分钟： ingest_kbar.py --until facts        （增量）
          └─ 每整点：   ingest_kbar.py（无 --until）           （下游层全表重算）
```

### 2. facts 层是纯增量，每轮 22 根

库内自证：

| meta 键 | 值 |
|---|---|
| `source:BTCUSDT:5m:facts` | `{"bars": 22, ...}` |
| `last_build_facts:BTCUSDT:5m` | `{"bars_in": 22, ...}` |
| `source:BTCUSDT:5m:lines` | `{"bars": 1501, ...}` |

22 = 1 根新 bar + 21 根预热（`facts.VOL_REL_N=20` 需要前 20 根算量比）。
**这是设计如此**：增量补算便宜、5m 收盘后几秒就能读到。
但它有一个未被写明的推论 —— **这一层没有"回填历史"的能力**。
历史上任何一次清空都无法自愈。

### 3. 下游层从演化层重算，跟着一起缩水

| 层 | 15m bars_in | 5m bars_in |
|---|---|---|
| `last_build_event` | **19503** | **56686** |
| `last_build_reaction` | 325 | 932 |
| `last_build_forward` | 325 | 932 |
| `last_build_shape` | 325 | 932 |
| `last_build_verify` | 325 | 932 |

`event` 那 19503/56686 是**全量约 200 天**的数字 —— 说明演化层曾经是满的。
其余四层的 325/932 恰好等于当前演化层行数 —— 它们是"从演化层重算"的，
演化层短，它们就短。

### 4. 截断发生在 2026-12-09 21:10:07，且有崩溃证据

· 演化层现存最早几行的 `created_at` = `2026-12-09T13:10:07.269Z` = **21:10:07 CST**。
· journald 同一秒：`ai-trader-kbar.service: Main process exited, code=exited,
  status=1/FAILURE` / `Failed to start`。
· 现存最底的 bar 是 12-09 19:20（= 21:10 往前 22 根），正好一轮的量。

结论：那一轮开始时表里**没有更早的行**，它写了最初 22 行然后挂掉。
也就是说清空发生在那次运行之前或之中。

### 5. 唯一能整表删的代码路径，以及它的真实风险

全仓只有 `KBarStore.delete_evolution()`（`kbar/store.py:575`）会整表删，
它只被 `build_and_persist_facts(rebuild=True)` 调用，而 `rebuild=True` 只有
`tools/backfill_kbar_facts.py --rebuild` 会传。**`kbar_tick.sh` 从不传**
（`git log -p tools/kbar_tick.sh` 只有 `793c8cf` 一次改动，且只改注释）。

★ 真正的结构性缺陷在这里：`delete_evolution()` 先 `commit()`（store.py:580），
  随后才计算并写入（build.py:566-585）。**两步不在同一事务里。**
  一旦中间崩溃 / 超时（`TimeoutStartSec=600`）/ OOM，留下的就是一张近乎空的表，
  而且没有任何回滚。12-09 21:10:07 那次 `status=1` 与这个形状完全吻合。

★ 谁发起了那次 rebuild：**无法确证**。`/root/.bash_history` 与
  `cryptobot` 的历史都读不到（空/无权限），`logs/kbar_tick.log` 已被
  `tail -2000` 滚掉。能确定的只有"只有这条路能删，且它删完没写回来"。

## 为什么 4 天没人发现

`tools/kbar_freshness.py:46` 只做一件事：

```sql
SELECT MAX(ts) FROM kbar_evolution WHERE interval_ms=?
```

它量的是**尾巴离现在多远**，不是**这一层有多深**。
一张只剩 3 天、但每 5 分钟都在追加的表，`lag_hours` 永远是 0 → 永远 `ok`。
这正是本项目反复吃过的那类失效：**沉默的失效比报错危险**。
（本文件的模块 docstring 自己就写着这句话，讽刺的是它只防住了"停更"，没防"缩水"。）

## 建议（按风险从低到高）

1. **给新鲜度闸加深度检查（只读、不改数据）**
   在 `kbar_meta` 里记 `max_rows_seen:<sym>:<iv>`，每轮更新；
   发现 `rows` 比历史峰值少超过阈值（比如 20%）就告警并置 failed。
   这条能抓住**任何**原因导致的缩水，不依赖猜到触发者。

2. **把 delete + 写入改成单事务**
   `build_and_persist_facts(rebuild=True)` 里删与写必须同一个事务提交，
   崩溃时回滚到删之前。现在这个顺序下，rebuild 是"先炸掉再说"的。

3. **恢复深度（需要你点头，会写生产库）**
   用 `tools/backfill_kbar_facts.py --rebuild` 按全量历史重跑一次，
   再按 docs 规定的 2 → 3 → 4 顺序补 reactions/events/forward/shape，
   否则那几列（n_touch 等）会缺。**这会动 `data/kbar.db`（630M）**，
   建议先照 `rebuild_range_1h.py` 的做法用 sqlite online backup 备份。

## 对回测的影响

任何时候用 `data/kbar.db` 当 `--db` 跑回测，拿到的都是**最近 3 天**的样本，
而且不会有任何报错。要跑长历史必须显式指定别的库，例如
`--db backup/kbar_20261116_232948.db`（演化层覆盖 2026-05-08 ~ 11-10）。
本次入场质量回测（`reports/edge_buckets_1213.md`）就是因此改用备份库才跑起来的。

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


---

## 修复与回填结果（2026-12-13 01:44 完成）

### 三处改动（提交 f465f7f）

| # | 文件 | 改了什么 |
|---|---|---|
| ① | `tools/kbar_freshness.py` | 新增 `_depth()`（COUNT/MIN/MAX → rows/span_days）；
|   |  | `check(prev=…, shrink_tol=0.20)` 维护**只增不减**的 `peak_rows`，
|   |  | 跌破 峰值×0.8 判 `shrunk` → `ok=False`（systemd failed）+ 飞书 + 给回填命令 |
| ② | `ai_trader/kbar/store.py` | 新增 `atomic()` 上下文管理 + `_commit_unless_txn()`；
|   |  | `delete_evolution`/`upsert_evolution` 在事务内不再自行 commit |
| ③ | `ai_trader/kbar/build.py` | `build_and_persist_facts` 改为**先算、后删**，删+写同一事务 |

新增 `tests/test_kbar_depth_txn_1213.py`（7 条），并做**变异证明**：
拆掉 delete 的事务守卫 → 回滚测试变红；把 `shrink` 改成 `False` → 缩水测试变红；还原后全绿。

验收：全量 **4942 passed**（h1 2625 + h2 2317），17 个失败与改动前基线逐条一致
（`test_ingest_kbar_cli.py` ×13 + `test_docs_handoff.py` ×4，均为本地 GBK 控制台编码问题；
置 `PYTHONIOENCODING=utf-8` 后 19/19 全绿）。零回归。

### 生产回填（先备份 630M → 再重建）

备份：`_deploy_bak/20261213-t251/kbar.db`（sqlite online backup，630 MB）。

数据源（关键：**带量能**的 CSV 才是对的，`range_bars_15m.csv` 无 v 列）：

| 周期 | market.db 原生 | CSV | 合并后 |
|---|---|---|---|
| 15m | 4,536 根（10-26 起） | `range_bars_15m_full.csv` 17,100 根 | **20,981 根 / 218 天** |
| 5m | 9,383 根（11-10 起） | `range_bars_5m.csv` 53,565 根 | **62,943 根 / 218 天** |

★ `range_bars_5m.csv` 的 53,565 根**正好等于** `backup/kbar_20261116_232948.db` 的 5m 演化行数
（53,565）—— 那就是 11-16 之前的历史导出。

★ 陷阱：`backfill_kbar_facts.py --interval 5m` 若不带 `--no-csv`，会把 15m 的 CSV 当 5m 合并进去
（`load_csv_bars()` 不看周期，`merge_bars` 只按 ts 合并）—— 造出错误节奏。5m 必须用 5m 口径的 CSV。

重建顺序与结果（按 2 → 3 → 4 的顺序，否则 n_touch 缺）：

| 层 | 5m | 15m | 覆盖 |
|---|---|---|---|
| evolution | **939 → 62,943** | **327 → 20,981** | 05-08 → 12-12 |
| reaction | 81,003 → 80,414 | 29,719 → 29,371 | 05-08 → 12-12 |
| event | 59,989 → **67,221**（原卡在 11-20） | 21,051 → **22,790**（原卡在 11-27） | 05-08 → 12-12 |
| forward | 62,937 | 20,981 | 05-08 → 12-12 |
| shape | 62,944 | 20,981 | 05-08 → 12-12 |
| verify | 113,402 | 38,706 | 05-08 → 12-12 |
| dims | 56,701 | 19,353 | 05-08 → 12-12 |

空洞检查：5m 62,943 根里**只有 1 处缺 1 根**（11-24 05:30，market.db 本来就没有）；15m **零空洞**。
`n_touch` 一致性：5m 39,256 = 39,256；15m 13,527 = 13,527（表 1 与表 2 对齐）。

新闸基线：`5m rows=62,943 peak=62,943 span=218.6天`、`15m rows=20,981 peak=20,981 span=218.5天`，`ok=True`。
运维：`ai-trader-kbar.timer` active，`ai-trader` active / `NRestarts=0`，无 ERROR，kbar.db 630M → 644M。

### ★ 一处自我更正（影响我此前的判断）

我在第一版报告里写「实盘引擎也受影响」，**这是错的**。

`ai_trader/trading/kbar_view.py:132` 读的是 **`kbar_shape`**（再 join `kbar_reaction` 取方向），
不是 `kbar_evolution`：

```sql
select ts, label, vol_rel from kbar_shape where interval_ms=? order by ts
```

而 `kbar_shape` 是**只 upsert、从不删**的，事故期间它一直保有 05-08 起的全量行。
证据：引擎日志在回填**之前**就已经写着「S5 K 线视图：62,926 根」（00:45），
`load_kbar_view()` 实测 len=62,944。

所以准确的影响面是：

| 受影响的 | 不受影响的 |
|---|---|
| 任何直接读 `kbar_evolution` 的分析/回测（含 `dims` 聚合、event 派生） | 实盘引擎的出/入场判据（读 shape+reaction） |
| 下游层的**重新计算**（老 bar 无法重算，只能沿用旧值） | 页面渲染 |
| `last_build_*` 里记录的每轮输入量（造成"下游也缩水了"的误读） | `kbar_line`/`shape`/`reaction` 的表内覆盖 |

换句话说：**表没坏，源没了**。这也是它更隐蔽的原因 —— 引擎照常跑、页面照常画，
只有"想重算历史"的人才会撞墙。

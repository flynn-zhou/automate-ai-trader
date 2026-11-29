# 约定：回测口径自检（C1~C4）

> 2026-11-29 · 门禁：`tests/test_caliber_audit.py` · 工具：`tools/diag_caliber_audit.py`

## 为什么要有这条约定

回测口径与生产不一致时，**代码不会报错**，只会安静地给出好看或难看的数字。
本项目已经因此吃过三次亏，每次都是事后才发现：

| 事故 | 症状 | 真相 | 差距 |
|------|------|------|------|
| C 批：`bt_wicks_ab` 传裸 `PendingParams()` | `max_stop_pct=0`，不报错 | 止损静默落回振幅规则 | 三引线 −0.716R vs **−0.046R**，差 **15 倍**；错数字还进了测试当权威 |
| 跨时钟索引：`settle` 用 `plan.bar_index` 索引 5m | 倒V/EMA **胜率 100%**、均 +2.7R | `bar_index` 属 `bar_space` 序列，15m 下标索引 5m → 起点提前 2~15 小时 → 拿信号**之前**的行情判成交（前视偏差） | 倒V +299R → **−10.87R** |
| 费种写死：`settle` 传字面量 `"LIMIT"` | 紧邻注释已写明「换成 STOP 入场的形态是 0.0010，写死会低估成本」 | 注释描述了修复，**代码没做** | 倒V/EMA 成本低估 0.0003 |

共同形状：**同一判定两个来源**。

> ⚠ 看到「100% 胜率」要当成 bug 签名，不是好消息。

## 四条检查

| 编号 | 检查 | 正确做法 |
|------|------|----------|
| **C1** | 起点定位不用 `plan.bar_index` | 按 `bar_ts` / `claim_ts` 二分定位。`bar_index` 属于 `plan.bar_space` 那条序列，序列一改就漂 |
| **C2** | 费种不写死 | `fee_r(entry, risk, plan.order_type, "MARKET")`，跟单子自己的类型走 |
| **C3** | 不裸建 `PendingParams()` | 用 `bt_params.prod_pending_params()`；`max_stop_pct=0` 会静默落回振幅规则 |
| **C4** | 不重写扫描/结算循环 | 复用 `bt_wicks_ab.scan(bars, ctx, direction, kind=..., params=...)` / `settle` |

自检范围（`tools/diag_caliber_audit.py::SCOPE`）= **仍在使用且引用生产挂单口径**的
17 个工具。不是全目录 300 个脚本——一次性研究脚本不在决策链上，纳入只会淹没信号。

## 怎么用

```bash
python tools/diag_caliber_audit.py -v      # 人工查看
python -m pytest tests/test_caliber_audit.py -q   # CI 门禁
```

门禁失败会直接打印「哪个文件、哪一行、哪条口径问题」。

## 豁免机制

确实无法避免的地方，在**代码那一行**写：

```python
params = P.PendingParams()  # caliber-allow: C3 <必须说明理由>
```

理由为空视为无效（等于没写）。**不设集中的白名单文件**——集中的白名单
改代码的人看不见，等于"眼不见为净"。

当前用掉的两处豁免，都带实测证据：

| 位置 | 理由 | 证据 |
|------|------|------|
| `bt_params.py::prod_pending_params` | 算不出生产 `max_stop_pct` 时的显式降级 | 调用方已打印警告，不静默 |
| `bt_engulf_ab.py::run` | 反包K 止损走 `engulf.tranche_prices`（结构性：最低点 − 1 tick），`max_stop_pct` 在 `engulf.py` 里出现 **0 次** | `tools/diag_engulf_caliber.py` 实测：两口径 n=90 / +10.36R / 止损距完全一致 |

## 新增回测工具时的检查表

1. 参数来自 `bt_params.prod_pending_params()`，不是裸 `PendingParams()`
2. 起点按 `bar_ts`/`claim_ts` 定位，不按 `bar_index`
3. 费种跟 `order_type`，不写字面量
4. 扫描/结算复用 `bt_wicks_ab.scan`/`settle`，不自己写
5. 跑一次 `python tools/diag_caliber_audit.py`，四项全过再谈结论
6. 结论依赖某个数之前，先做一次**归零验证**（改回去必须变、基线必须不动）
   —— 例：修跨时钟那轮，三引线必须逐字不变（0/727 起点不一致、R 变化 0 条）

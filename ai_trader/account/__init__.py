"""账户模块：给系统一个**账户视角**。

为什么要这个包（2026-12-01 生产事故）：

    用户挂着两张低位做多单（0.04@56423、0.03@56823）。系统为了挂出自己
    那张 SELL 0.02@59640，在一秒内把两张都撤了；空单随后成交，以
    60310.10 平掉，亏 13.4U（权益的 12.5%）。而撤单前 1 秒，系统自己
    刚算出「兜底使实际风险 19.3U > 设定 R 8.0U」。

三个缺失同时咬合：

1. **看不见** —— 全仓库零处 `listenKey`，用户在 App 上的动作系统一概不知
2. **没账本** —— 归属靠 `client_id.startswith("AI-")`，撤单没有任何
   「凭什么」的记录
3. **没通知** —— 撤了两张单，一条推送都没有

本包分别给出：`mirror`（账户视角）、`ledger`/`provenance`（归属）、
`watchdog`（兜底的兜底）。

设计文档：`docs/SPEC-账户模块.md`
"""
from . import events, mirror, policy, provenance, store, watchdog  # noqa: F401

__all__ = ["events", "mirror", "policy", "provenance", "store", "watchdog"]

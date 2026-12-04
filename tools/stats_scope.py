# -*- coding: utf-8 -*-
"""P1-1：统计侧排除「占位出场价」的行。

## 为什么必须排

12-04 那 6 笔里，**−55.83 U 是对账/接管的账务修复**，不是策略交易。
把它们混进策略统计，会得出「策略在亏钱」的错误结论。

更糟的是 #76：`exit_price` 被填成入场价、`pnl_gross` 记 0，
真实是亏是赚没人知道 —— 它在统计里和「真打平」长得一模一样。

`exit_price_known` 就是用来把这两类分开的：
    1 = 真实成交价，可用于盈亏统计
    0 = 价未知按入场价占位，盈亏不可信

## 为什么抽成公共函数

过滤条件如果每个工具各写一遍，就是本仓库反复栽的
「同一事实两个来源」—— 迟早某个工具忘了加，它的结论就悄悄变了，
而且不报错。所以统一放这里，工具 import 它。

## ★ 列不存在时怎么办（别静默降级）

本地有一份旧副本库，没有 `exit_price_known` 这一列。第一版直接
`COALESCE(exit_price_known, 1)` —— 列不存在时 SQL 直接报错；
而如果换成「try 一下、失败就当全部可信、什么都不说」，那就是
本仓库最贵的那类缺陷：**沉默的失效**。

所以这里显式返回一个 `StatsScope`，带 `migrated` 标志；
调用方**必须**把「这个库还没迁移过、分母里含占位行」讲出来。
数字照给，但读者一定知道它不可靠。

## 只对统计/分析用

对账、审计、回溯**不许**用它过滤：那些地方恰恰要看见「这笔价未知」，
否则等于把问题藏起来。
"""
import sqlite3

#: 看到这一列才算「库已迁移」
_COL = "exit_price_known"


class StatsScope(object):
    """一次统计口径的快照。"""

    def __init__(self, migrated, ok_rows, unpriced_rows, total_closed):
        self.migrated = bool(migrated)
        self.ok_rows = int(ok_rows)
        self.unpriced_rows = int(unpriced_rows)
        self.total_closed = int(total_closed)

    @property
    def where(self):
        """可直接拼进 `WHERE ...` 的过滤条件。"""
        if self.migrated:
            return "exit_ts IS NOT NULL AND COALESCE(%s, 1) = 1" % _COL
        # 没迁移过：没有可信度信息，只能全收 —— 但调用方已被标记
        return "exit_ts IS NOT NULL"

    @property
    def where_unpriced(self):
        if not self.migrated:
            return "1 = 0"
        return "exit_ts IS NOT NULL AND COALESCE(%s, 1) = 0" % _COL

    def warning(self):
        """返回一句人话；没问题时返回空串。"""
        if not self.migrated:
            return ("⚠ 这个库还没有 %s 列（未迁移）：统计里**包含**占位出场价的行，"
                    "盈亏不可全信。生产库已迁移，本地旧副本会看到这句。" % _COL)
        if self.unpriced_rows:
            return ("ℹ 已排除 %d 笔「出场价未知、按入场价占位」的记录"
                    "（共 %d 笔已平仓）—— 这些行的盈亏是占位值，"
                    "混进来会歪曲结论。"
                    % (self.unpriced_rows, self.total_closed))
        return ""


def inspect(db_path):
    """读一次口径。列不存在时**不抛**，而是如实报告「未迁移」。"""
    con = sqlite3.connect(db_path)
    try:
        cols = [r[1] for r in con.execute("PRAGMA table_info(trades)")]
        migrated = _COL in cols
        total = con.execute("SELECT COUNT(*) FROM trades WHERE exit_ts IS NOT NULL"
                            ).fetchone()[0]
        if migrated:
            unpriced = con.execute(
                "SELECT COUNT(*) FROM trades WHERE exit_ts IS NOT NULL "
                "AND COALESCE(%s, 1) = 0" % _COL).fetchone()[0]
        else:
            unpriced = 0
        return StatsScope(migrated, total - unpriced, unpriced, total)
    finally:
        con.close()

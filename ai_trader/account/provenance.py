"""归属判定：这张单是谁发的。

## 唯一口径

**「我的账本里记不记得发过这张单」** —— 有就是 `SYSTEM`，没有就是 `MANUAL`。

这条口径的力量在于它是**事实**（我们自己写下的记录），而不是**约定**
（字符串前缀）。前缀是请求里我们自己填的字段：第三方工具、历史脚本、
遗留代码都可能撞上或在别的方向漏掉。

## 本期的过渡状态（必须写清楚，否则三个月后没人知道）

第 1 期还没接 `OrderGateway`，引擎仍然直接调 `LiveExecutor`，
所以 `order_ledger` 里没有新单。为了界面能先跑起来，本期允许一条
**过渡线索**：`AI-` 前缀也算我方。

这条线索的失效方向是**乐观**的（可能把别人的单误认成我的），所以：
- 它只在账本查不到时才用（账本优先）
- 它有一个单独的函数，第 3 期删掉它只需要改这一处
- 有测试钉住「账本命中时前缀不参与判定」

第 3 期把 `order_ledger` 接上之后，`classify()` 的第二个分支消失。
"""
from __future__ import annotations

from typing import Set

from .policy import LEGACY_CLIENT_PREFIX

SYSTEM = "SYSTEM"
MANUAL = "MANUAL"

#: 过渡期的用途推断。第 3 期由账本里的 `purpose` 字段取代。
#:
#: ★★ 2026-12-06 补两条（T158 查账本时发现的真错）：
#:   前缀表里一直只有 `AI-SL-` 和 `AI-TP-`，但引擎实际发的是
#:   `AI-SLP-`（地板止损）和 `AI-TPT-`（限价止盈）—— 多了一个字母。
#:   两者**不是**前缀包含关系（`AI-SLP-xxx` 不以 `AI-SL-` 开头，
#:   第 6 个字符是 P 而不是 -），所以匹配直接落空，账本里被记成
#:   **「人工」**：一张系统自己的止损单，账本说它是人手工下的。
#:   看着像显示小毛病，但它让"这是系统的保护单吗"在账本里没有可靠答案。
#:
#: ★ T159 新增 `AI-cls-`：策略平仓原来复用 `AI-pend-`（见
#:   engine._pending_close），按前缀分不清入场还是出场。
_PURPOSE_HINTS = (
    ("AI-SLP-", "止损"),
    ("AI-SLT-", "止损"),
    ("AI-TPT-", "止盈"),
    ("AI-pend-", "开仓"),
    ("AI-cls-", "策略平仓"),
    ("AI-SL-", "止损"),
    ("AI-TP-", "止盈"),
    ("AI-adopt-", "接管平仓"),
    ("AI-trend-", "趋势"),
    ("AI-donchian-", "唐奇安"),
)


def classify(client_id: str, ledger_ids: Set[str],
             prefix: str = LEGACY_CLIENT_PREFIX) -> str:
    """判定一张挂单的归属。

    Args:
        client_id:  交易所上的 clientOrderId
        ledger_ids: 我方账本里的 client_id 集合
        prefix:     过渡线索（第 3 期删除）
    """
    cid = str(client_id or "")
    if not cid:
        # 没有 client_id 的挂单不可能是我们发的 —— 我们发单一定会带 id
        return MANUAL
    if ledger_ids and cid in ledger_ids:
        # `ledger_ids` 允许传 None：调用方读账本失败时退回前缀判定，
        # 而不是让撤单链路抛异常（归属判断坏了不该让整条链断掉）。
        return SYSTEM
    if prefix and cid.startswith(prefix):
        return SYSTEM          # ← 过渡线索：第 3 期删除这个分支
    return MANUAL


def guess_purpose(client_id: str) -> str:
    """从 client_id 猜用途（**只用于显示，不参与任何判定**）。"""
    cid = str(client_id or "")
    for pre, name in _PURPOSE_HINTS:
        if cid.startswith(pre):
            return name
    return "人工" if cid else "-"

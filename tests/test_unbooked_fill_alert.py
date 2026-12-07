# -*- coding: utf-8 -*-
"""误判成交告警的措辞与级别（T169，2026-12-07）。

## 现场

12-07 12:00:15 一条 ERROR：

    15m反包K|up|1796614200000|47034.7700 已成交但查不到持仓量，无法落账

然后 3 秒后：

    对账：状态机误判成交（交易所状态 'NEW'）→ 已改回 ARMED

## 结论：行为是对的，一个字都不改

这条分支做了三件正确的事：
  1. 拒绝落账 —— 编一个量会让后面的止损保护一个不存在的仓，比不记账更危险
  2. 留痕 —— risk_events(pending_fill_unbooked)
  3. 回读交易所定论 —— 三种结局都不丢账（phantom 撤信念 / unknown 留一轮 /
     真成交不会被误判成 phantom 从而被重挂）

## 要改的只有措辞和级别

  · 措辞：「已成交但查不到持仓量，无法落账」读起来像**我们弄丢了一笔成交**。
    实际什么都没丢。这才是它值得改的唯一理由 —— 它会**误导**下一个看日志的人。
  · 级别：ERROR → WARN。全日志只出现 1 次且每次都自愈，
    ERROR 会稀释真 ERROR 的份量（第 ⑨ 类：告警疲劳）。
"""
import inspect
import pathlib
import re

from ai_trader.trading import engine as E


def _src() -> str:
    return inspect.getsource(E.DecisionEngine)


def test_措辞不许再说_无法落账():
    """「无法落账」会让人以为成交丢了 —— 实际三种结局都不丢账。"""
    src = _src()
    # ★ 只看**代码行**：注释里引用旧措辞是故意的（那是"为什么改"的证据），
    #   把它也算成违规，等于逼着后来人删掉解释 —— 我第一版就这么写了。
    code = chr(10).join(ln.split("#")[0] for ln in src.splitlines())
    assert '已成交但查不到持仓量，无法落账' not in code, (
        '仍是旧措辞：它读起来像「我们弄丢了一笔成交」，实际什么都没丢')


def test_新措辞必须说明不是丢账():
    """措辞要能一口气回答「账有没有丢」。"""
    src = _src()
    assert '不是丢账' in src, (
        '新措辞没说清「不是丢账」→ 下一个看日志的人还要推断一遍')


def test_级别是WARN不是ERROR():
    """全日志只 1 次且自愈 → ERROR 会稀释真 ERROR（第 ⑨ 类）。"""
    src = _src()
    # 找到这条告警所在的那次 logger 调用，断言是 warning
    idx = src.find('已拒绝落账')
    assert idx > 0, '找不到新告警'
    head = src[max(0, idx - 400):idx]
    m = list(re.finditer(r'logger\.(error|warning)\(', head))
    assert m, '这条告警的 logger 调用没找到'
    assert m[-1].group(1) == 'warning', (
        '级别仍是 %s：这条每次都自愈，不该占 ERROR 的位置' % m[-1].group(1))


def test_留痕不许因为写库失败就中断():
    """记风险是附加功能，写不进去也不能让成交判定流程崩掉。"""
    src = _src()
    idx = src.find('pending_fill_unbooked')
    assert idx > 0
    tail = src[idx:idx + 300]
    assert 'except' in tail, (
        'log_risk 没兜住异常 → risk 表写不进去就会把成交判定搞崩')


def test_拒绝落账的三个分支都还在():
    """措辞可以改，行为不许动：phantom / unknown / 留待自愈。"""
    src = _src()
    for need in ('return "phantom"', 'return "unknown"', '_phantom_outcome'):
        assert need in src, '丢了 %r —— 这属于改行为，T169 明令不动行为' % need

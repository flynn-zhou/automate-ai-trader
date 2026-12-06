# -*- coding: utf-8 -*-
"""源码里不许留变异体（2026-12-06 生产事故现场）。

## 事故

tools/diag_mutation_gate.py 的工作方式是：把某一行改坏 → 跑测试 → 期待变红
→ **还原**。2026-12-06 我连跑了几轮变异闸，其中一轮被中途杀掉，
**还原没执行**，于是 ai_trader/account/ledger_settler.py 里留下：

    if False:
        continue        # ← 本该是 if not self._due(cid, now): continue

而我当时只看了「测试全绿」和「变异闸 4/4 抓住」，没有看源码本身 ——
于是这个变异体被我**提交进 HEAD 并部署到生产**。生产上它的后果是：
账本核对器失去「同一张单 60 秒内只查一次」的限制，每 3 秒对全部未结单
各打一次接口（账本里几十张单就是几十倍请求）。

这正是交接文档里的第 6 类：**空跑的门禁比没有门禁更危险**
—— 闸门坏了，但它给出的结论（「全部抓住」）看起来是绿的。

## 这道闸做什么

扫描 ai_trader/ 下所有生产源码，出现变异闸惯用的「恒定假」写法就报错。
变异闸的变异都是这类把判据换成常量的形式，正常业务代码里不该出现。

★ 为什么不是「只在跑完闸门后检查」：事故的成因恰恰是**没人记得检查**。
  把它做成 pytest 的一条用例，任何一次全量跑测试都会顺带扫一遍。
"""
import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / 'ai_trader'

#: 变异闸惯用的「恒定假」写法。正常代码里出现这些，几乎一定是变异体残留。
PATTERNS = [
    (re.compile(r'^\s+if False:\s*$'), 'if False:'),
    (re.compile(r'^\s+while False:\s*$'), 'while False:'),
]


def _iter_sources():
    for p in sorted(SRC.rglob('*.py')):
        yield p


def test_生产源码里没有变异体残留():
    hits = []
    for p in _iter_sources():
        try:
            lines = p.read_text(encoding='utf-8').splitlines()
        except (OSError, UnicodeDecodeError):
            continue
        for i, line in enumerate(lines, 1):
            for pat, label in PATTERNS:
                if pat.match(line):
                    hits.append('%s:%d  %s' % (p.relative_to(ROOT), i, line.strip()))
    assert not hits, (
        '生产源码里发现了变异体残留 —— 变异闸被中断后没还原，'
        '这类写法会让判据恒定失效（2026-12-06 就因此把 if False '
        '提交进了 HEAD 并上了生产）：' + ' | '.join(hits))


def test_这道闸能抓到变异体():
    '闸门自己也要有测试 —— 否则它坏了仍然放行（第 6 类）。'
    bad = SRC / '_mutant_probe.py'
    bad.write_text('def f():\n    if False:\n        return 1\n    return 2\n',
                   encoding='utf-8')
    try:
        with pytest.raises(AssertionError, match='变异体残留'):
            test_生产源码里没有变异体残留()
    finally:
        bad.unlink()

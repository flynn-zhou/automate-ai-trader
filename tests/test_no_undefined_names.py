# -*- coding: utf-8 -*-
"""门禁：生产代码里不许出现「哪个作用域都没有定义」的名字。

## 为什么这条门禁值得存在

2026-12-01 修 `_pending_harvest` 的 `now_ms` 时，回头看了一眼它是怎么活下来的：

    elif stats:
        _now_s = int(now_ms // 1000)      # now_ms 是隔壁函数的形参

`NameError` → 被外层 `except` 吞成一行「记录拒绝原因失败」→
**只要本轮有新计划产出，每道闸的拒绝原因统计就全丢**。

它躲过了：逐行审查、组件审查、调用链审查、以及它自己上面三行
「禁止静默过滤」的注释。因为那些审查问的都是「这一行对不对」，
而这个缺陷的答案在「这个名字属于哪个作用域」里 —— 一个没人问的问题。

同理还揪出 `_pending_size` 的 `Dict`/`Tuple`：`from __future__ import
annotations` 把它们变成惰性字符串，所以运行时不炸，但
`typing.get_type_hints()` 一调就 NameError。**延迟引爆的同类缺陷。**

## 这个检查器的射程（写清楚，免得被当成万能）

抓：名字在任何作用域里都不存在。
不抓：`if` 分支里才赋值（可能未绑定）、`self.` 打错、运行时类型错、
      以及文件里的星号导入（`tests/` 大量使用，所以本门禁只扫
      `ai_trader/` 与 `tools/`）。

## 反自证

下面三个用例专门验证「检查器不是橡皮图章」：
真缺陷必须报出来，闭包与类属性默认值必须放行。少了这三个，
一个永远返回 [] 的检查器也能让主断言常绿。
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tools.diag_undefined_names import scan_paths, scan_source  # noqa: E402

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def test_production_code_has_no_undefined_names():
    """`ai_trader/` 与 `tools/` 必须零命中。"""
    found = scan_paths([os.path.join(_ROOT, "ai_trader"),
                        os.path.join(_ROOT, "tools")])
    lines = ["%s:%d  %s()  未定义的名字 %r" % (f, line, fn, name)
             for f, hits in found.items() for fn, line, name in hits]
    assert not lines, (
        "生产代码里有作用域中根本不存在的名字（运行到就 NameError，"
        "通常还会被 except 吞掉）：\n  " + "\n  ".join(lines))


def test_the_checker_catches_a_name_borrowed_from_the_neighbouring_function():
    """★ 复刻 2026-11-25 那个 `now_ms`：检查器必须抓住它。

    没有这一条，主断言可以被一个「永远返回空」的检查器骗过。
    """
    src = ("def _step_pending(self, now_ms):\n"
           "    return now_ms\n"
           "\n"
           "def _pending_harvest(self, b15):\n"
           "    if b15:\n"
           "        _now_s = int(now_ms // 1000)\n"
           "    return _now_s\n")
    hits = scan_source(src)
    # 行号是**使用**它的那一行（第 6 行），不是 `def`（第 4 行）——
    # 200 行的函数只说「这个函数有问题」等于没说。
    assert ("_pending_harvest", 6, "now_ms") in hits, (
        "检查器没抓住跨函数借名字，实际：%s" % (hits,))


def test_the_checker_allows_closures():
    """闭包（内层用外层形参）必须放行 —— 这是最常见的合法形态。"""
    src = ("def outer(now_ms):\n"
           "    def inner():\n"
           "        return int(now_ms // 1000)\n"
           "    return inner\n")
    assert scan_source(src) == []


def test_the_checker_allows_class_attribute_as_a_default_value():
    """`def f(self, base=BASE)` 里类体的 BASE 是合法的（在 class 体求值）。"""
    src = ("class F:\n"
           "    BASE = 'x'\n"
           "    def __init__(self, base: str = BASE):\n"
           "        self.base = base\n")
    assert scan_source(src) == []


def test_the_checker_is_not_blind_inside_classes():
    """★★ 类里的方法**不能**看见兄弟方法的形参。

    这条钉的是我自己写出来的 bug：第一版用「整棵子树收绑定名」算类体名字，
    于是 `DecisionEngine` 里所有方法的形参都被算成了类名 → 任何名字都
    「可见」→ 门禁在类里彻底失效，`now_ms` 那种缺陷一条都抓不到。
    变异测试当场活了一条（`名字_跨作用域借用`）才发现。

    ★ 这个仓库 99% 的代码在类里。一个在类里失效的检查器等于没有。
    """
    src = ("class E:\n"
           "    def a(self, now_ms):\n"
           "        return now_ms\n"
           "    def b(self, b15):\n"
           "        return int(now_ms // 1000)\n")
    hits = scan_source(src)
    assert ("b", 5, "now_ms") in hits, (
        "检查器在类里失效了：兄弟方法的形参被当成本方法的可见名，实际：%s"
        % (hits,))


def test_comprehension_target_does_not_leak_into_the_function_scope():
    """★★ 2026-12-15：推导式的循环变量只在**那个表达式**里存在。

    Python 3 的 list/set/dict/generator 推导式自有作用域。旧扫描器把所有
    Store 名一律收进「本函数绑定集合」，于是下面这段的 `b` 被算成已绑定，
    同函数里任何地方的 b 都算「可见」→ 真实的 NameError 完全隐形。

    事故现场（engine.py）:

        closes = [float(b.c) for b in bars]     # b 只活在推导式里
        ...
        table[int(b.ts)] = ...                  # 11080 行，b 根本不存在

    实测：原文 scan_source() 对 engine.py 命中 0；只把推导式变量改名为 bb，
    第 11080 行立刻被扫出来 —— 说明失明的原因就是这条作用域模型，不是别的。

    ★ 这条用例同时是**反自证**：它必须在「推导式 target 外泄」时红。
      若哪天有人把 _bindings 的推导式分支删掉，这里立刻失败。
    """
    src = ("def f(bars):\n"
           "    closes = [float(b.c) for b in bars]\n"
           "    table = {}\n"
           "    table[int(b.ts)] = 1\n"
           "    return closes, table\n")
    hits = scan_source(src)
    assert ("f", 4, "b") in hits, (
        "推导式变量外泄成了函数级绑定 → 门禁对这类 NameError 失明：%s" % (hits,))
    # 反证的另一半：推导式**内部**用 target 是合法的，不许误报。
    assert scan_source("def g(bars):\n"
                       "    return [float(b.c) for b in bars]\n") == []
    # 嵌套推导式同理（内层看得见外层 target，外层不算被内层绑定）。
    assert scan_source("def h(x):\n"
                       "    return [[y for y in z] for z in x]\n") == []


def test_the_checker_reports_the_annotation_only_typing_names():
    """`from __future__ import annotations` 下未导入的 typing 名仍要报。

    它运行时不炸（注解是字符串），但 `typing.get_type_hints()` 会炸 ——
    正是 `_pending_size` 的 `Dict`/`Tuple`。
    """
    src = "def f(x) -> Dict[str, Any]:\n    return {}\n"
    hits = scan_source(src)
    assert any(name == "Dict" for _, _, name in hits), hits

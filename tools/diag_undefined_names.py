# -*- coding: utf-8 -*-
"""静态检查：函数里用了**哪个作用域都没有定义**的名字。

## 为什么需要它

2026-12-01 修 `engine.py` 的 `_pending_harvest` 时发现：

    elif stats:
        _now_s = int(now_ms // 1000)      # ← 这个函数里根本没有 now_ms

`now_ms` 是隔壁 `_step_pending` 的形参。这里用了它 → `NameError` →
被外层 `except` 吞成一行「记录拒绝原因失败」→ **只要本轮有新计划产出，
每道闸的拒绝原因统计就全丢**。

它的恶毒之处：
  · 不抛到用户面前（被 except 吞掉）；
  · 只在「有信号的那些轮次」发生 —— 没信号的轮次那条分支不执行，
    所以偶尔看一眼日志是好的，更容易认定「没问题」；
  · 它上面三行注释声明要防的正是「禁止静默过滤」。

人眼逐行审过很多遍，从来没看见它 —— 因为审的是「这一行对不对」，
而这种缺陷活在「这个名字属于哪个作用域」里。

## 判据（保守，只报真错）

一个 `Load` 名字算「有定义」，当且仅当它出现在下面任一处：
  1. 本函数的形参 / 赋值 / for 目标 / with-as / except-as / 嵌套 def 名；
  2. **任一外层函数**的上述集合（闭包）；
  3. 模块顶层：import、顶层赋值、顶层 def/class；
  4. 内建名字；
  5. **推导式内部的循环变量**（只在该推导式内部有效）。

★★ 2026-12-15：第 5 条是补上的一个**模型错误**。原来把所有 Store 名
（含 ListComp/SetComp/DictComp/GeneratorExp 的 target）一律收进「本函数
绑定集合」，于是:

    closes = [float(b.c) for b in bars]     # b 只活在这个推导式里
    ...
    table[int(b.ts)] = ...                  # 4000 行后，b 根本不存在

后一处被判成「b 已绑定」→ 门禁对真实的 NameError 完全失明（engine.py
的通道重算回调就是这样静默失效的）。Python 3 的推导式**自有作用域**，
target 不许外泄；而推导式内部对 target 的使用仍然是合法的，所以
`_loads` 也要带着推导式作用域往下走（两处必须成对改）。

已知**未**建模的同类作用域：lambda 的形参（`lambda t: t.x` 里的 t 仍会
被收进函数级绑定集合 —— 只会漏报，不会误报；见 tests 里那条反自证）。

保守的地方：只要本函数**任何位置**（含嵌套函数内）赋值过这个名字，
就算有定义 —— 宁可漏报，不许误报。所以它抓不到「在 if 分支里才赋值」
这类更细的作用域错，那是另一类问题，不在本检查的射程内。

## 用法

    python tools/diag_undefined_names.py [路径...]      # 默认扫 ai_trader/

退出码 1 = 有命中。`tests/test_no_undefined_names.py` 把它接成了回归门禁。
"""
from __future__ import annotations

import ast
import builtins
import sys
from pathlib import Path
from typing import Dict, List, Set, Tuple

#: 自带作用域的推导式节点。target 只在这**一个表达式**内部有效。
_COMPREHENSIONS = (ast.ListComp, ast.SetComp, ast.DictComp,
                   ast.GeneratorExp)


def _comp_parts(node: ast.AST) -> List[ast.AST]:
    """推导式里**仍属于外层作用域**的部分（不含各 generator 的 target）。"""
    parts: List[ast.AST] = []
    for gen in node.generators:
        parts.append(gen.iter)
        parts.extend(gen.ifs)
    if isinstance(node, ast.DictComp):
        parts.extend([node.key, node.value])
    else:
        parts.append(node.elt)
    return parts


def _target_names(node: ast.AST) -> Set[str]:
    """赋值目标绑定的名字（支持 `for (a, b) in ...` 这种解包）。"""
    if isinstance(node, ast.Name):
        return {node.id}
    out: Set[str] = set()
    for child in ast.iter_child_nodes(node):
        out |= _target_names(child)
    return out


def _module_globals(tree: ast.Module) -> Set[str]:
    """模块顶层可见的名字（import / 顶层赋值 / 顶层 def·class）。"""
    names: Set[str] = set(dir(builtins))
    # ★ 模块级 dunder 由解释器注入，源码里当然不会赋值 —— 不白名单就是误报
    #   （实测 3/5 命中是 `__file__`）。
    names.update({
        "__file__", "__name__", "__doc__", "__package__", "__spec__",
        "__loader__", "__builtins__", "__path__", "__all__", "__cached__",
    })
    # ★ 顶层 import / 赋值可能藏在 if/try 里，用统一的作用域收集器走一遍；
    #   `prune_functions=True` 表示**不进入函数体** —— 函数里的局部名
    #   不是模块级的。
    names |= _bindings(tree.body, prune_functions=True)
    # ★ `global X` 出现在函数体里，但 X 是模块级的 —— 不收就是误报
    #   （实测 `tools/_verify_h1_official.py` 的 `_API` 就是这么漏进来的）。
    for node in ast.walk(tree):
        if isinstance(node, ast.Global):
            names.update(node.names)
    return names


def _bindings(nodes, prune_functions: bool) -> Set[str]:
    """收集这批语句会在**当前作用域**绑定哪些名字。

    Args:
        nodes: 要遍历的语句列表。
        prune_functions: True = 遇到 def/class 只收它的**名字**，不进入函数体
            （用于模块级与类体：方法的形参不是模块/类的名字）；
            False = 进入（用于「本函数里到底绑过哪些名字」）。

    ★ 这个参数是本文件最容易写错的地方，第一次就写错了两遍：
      1. 类体用「整棵子树收绑定名」→ 把所有方法的形参都收成了类名字，
         于是每个方法里任何名字都算「可见」，门禁在类里彻底失效；
      2. 修 1 时把「顶层 def 名」那一行删了，于是 `main() 调 draw()`
         被报成未定义。
      两次都是 `test_no_undefined_names.py` 里的反自证用例抓出来的 ——
      这就是为什么那几条用例不是摆设。
    """
    names: Set[str] = set()
    todo = list(nodes)
    while todo:
        n = todo.pop()
        if isinstance(n, _COMPREHENSIONS):
            # ★★ 2026-12-15：推导式**自有作用域**。`[b.c for b in bars]`
            #   里的 b 只活在那一个表达式内部，收进「本函数绑定过 b」
            #   就会让同函数里任何地方的 b 都算「已定义」——实测让
            #   engine.py 的一处真实 NameError 完全隐形。
            #   `:=`（NamedExpr）绑定在外层，所以 iter/ifs/elt 仍要遍历，
            #   只跳掉各 generator 的 target。
            todo.extend(_comp_parts(n))
            continue
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            names.add(n.name)
            if prune_functions:
                continue
        elif isinstance(n, ast.Name) and isinstance(n.ctx, (ast.Store, ast.Del)):
            names.add(n.id)
        elif isinstance(n, ast.arg):
            names.add(n.arg)
        elif isinstance(n, ast.alias):
            names.add((n.asname or n.name).split(".")[0])
        elif isinstance(n, ast.ExceptHandler) and n.name:
            names.add(n.name)
        elif isinstance(n, (ast.Global, ast.Nonlocal)):
            names.update(n.names)
        todo.extend(ast.iter_child_nodes(n))
    return names


def _own_names(func: ast.AST) -> Set[str]:
    """本函数（含其嵌套作用域）里出现过的所有绑定名。"""
    return _bindings([func], prune_functions=False)


def _loads(func: ast.AST) -> Dict[str, int]:
    """名字 → 它第一次被**使用**的行号（不是函数定义行）。

    ★ 报使用行而不是 `def` 行：一个 200 行的函数只说「第 6451 行有问题」
      等于没说，人还得自己找。
    ★★ 2026-12-15：推导式内部的循环变量**在这个推导式里是已定义的**
      （`[b.c for b in bars]` 的 b 完全合法），但那不代表它在函数里
      也绑定了。所以这里带着「当前推导式作用域内已绑定的名字」往下走，
      与 `_bindings` 的 target 不外泄**成对**：只改一边，要么误报一片
      （推导式里的 b 被报未定义），要么回到原来的失明状态。
    """
    out: Dict[str, int] = {}

    def walk(node: ast.AST, in_expr: Set[str]) -> None:
        if isinstance(node, ast.Name):
            if isinstance(node.ctx, ast.Load) and node.id not in in_expr:
                if node.id not in out or node.lineno < out[node.id]:
                    out[node.id] = node.lineno
            return
        if isinstance(node, _COMPREHENSIONS):
            local = set(in_expr)
            for gen in node.generators:
                # 第一个 iter 在外层求值、后面的 iter 看得见前面的 target：
                # 统一按「已绑定」往下走 —— 宁可漏报，不许误报。
                walk(gen.iter, local)
                local |= _target_names(gen.target)
                for cond in gen.ifs:
                    walk(cond, local)
            body = ((node.key, node.value) if isinstance(node, ast.DictComp)
                    else (node.elt,))
            for part in body:
                walk(part, local)
            return
        for child in ast.iter_child_nodes(node):
            walk(child, in_expr)

    walk(func, set())
    return out


def scan_source(src: str, filename: str = "<src>") -> List[Tuple[str, int, str]]:
    """返回 [(函数名, 行号, 未定义名)]，按行号排序。"""
    tree = ast.parse(src, filename=filename)
    globs = _module_globals(tree)
    hits: List[Tuple[str, int, str]] = []

    def visit(node: ast.AST, visible: Set[str]) -> None:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            own = _own_names(node)
            for name, line in sorted(_loads(node).items()):
                if name not in own and name not in visible and name not in globs:
                    hits.append((node.name, line, name))
            inner = visible | own          # 闭包：外层可见的继续往下传
            for child in ast.iter_child_nodes(node):
                visit(child, inner)
        elif isinstance(node, ast.ClassDef):
            # 类体里的名字对方法**不可见**（要靠 self.），所以不并入各自的 own。
            # ★ 但它对**默认参数表达式**是可见的 —— 默认值在 class 体执行时求值：
            #       class F:
            #           BASE = "https://..."
            #           def __init__(self, base: str = BASE): ...   # ← 合法
            #   检查器不区分「签名里的默认值」和「方法体里裸用」，于是把这类
            #   合法写法也算进 visible。这是**故意放宽**：宁可漏报一类
            #   「方法体裸用类属性」，也不要让门禁常年红着被人关掉。
            class_names = _bindings(node.body, prune_functions=True)
            for child in ast.iter_child_nodes(node):
                visit(child, visible | class_names)
        else:
            for child in ast.iter_child_nodes(node):
                visit(child, visible)

    visit(tree, set())
    return sorted(hits, key=lambda h: h[1])


def scan_paths(paths: List[str]) -> Dict[str, List[Tuple[str, int, str]]]:
    out: Dict[str, List[Tuple[str, int, str]]] = {}
    for p in paths:
        root = Path(p)
        files = sorted(root.rglob("*.py")) if root.is_dir() else [root]
        for f in files:
            try:
                src = f.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError):
                continue
            try:
                hits = scan_source(src, str(f))
            except SyntaxError:
                continue
            if hits:
                out[str(f)] = hits
    return out


def main(argv: List[str]) -> int:
    paths = argv[1:] or ["ai_trader"]
    found = scan_paths(paths)
    total = 0
    for f, hits in found.items():
        for func, line, name in hits:
            print("%s:%d  %s()  未定义的名字 %r" % (f, line, func, name))
            total += 1
    if total:
        print("\n共 %d 处。判据见本文件顶部 docstring。" % total)
        return 1
    print("扫描 %d 个路径：没有「作用域里根本不存在的名字」。" % len(paths))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))

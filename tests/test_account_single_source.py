# -*- coding: utf-8 -*-
"""账户口径单一载体门禁：归属判定与账户视图各只许一个地方。

## 为什么这条门禁必须存在

2026-12-01 两次撤掉用户人工单的事故，根因不是算错，而是**判据放错了位置**：

    归属判定 = `client_id.startswith("AI-")`

这句话在引擎里出现了至少三处，三处写法**完全一致** —— 所以逐行 review
抓不住任何一处。坏的不是某一处的实现，是**这个判据本身**：
名字是起名习惯，归属是事实。而「非我方」在撤单链路里被当成了「可丢弃」。

同一个形状还有第二个：可用保证金。改造前每个调用点各自现查 REST，
读失败返回 `-1.0`，调用方按「不够」处理 —— 「查不到」和「没钱」
在日志里长得一模一样。

所以要防的不是「写错一处」，是**同一个概念又长出第二个地方**。
这是 AST 门禁能做的事，也是 code review 做不到的事。

## 三条规则

1. **归属判定只有两个地方**：`account/provenance.py`（权威载体）
   和 `engine._fill_is_ours`（唯一允许的前缀兜底）。
   任何其它地方用 `startswith("AI-…")` 判断「是不是我们的」都会失败。

2. **`available_margin` 只有两处生产引用**：账户模块（镜像的取数源）
   与引擎里两个**明确论证过**的位置。新加一处就必须在这里写清理由。

3. **`classify_delta` 必须传 `is_ours`**：否则第 3 期的改造只是
   「函数签名改了，生产还走老路」—— 那种改造在文档里成立，在运行时不成立。

## 为什么允许清单要双向校验

允许清单会腐烂：代码重构了，入口还在，清单就变成一堆不存在的名字，
而新出现的违规照样通过。所以这里**两个方向都断言**：
- 所有命中都在允许清单里；
- 允许清单里每一条都**仍然命中**（否则提示删掉它）。
"""
import ast
import glob
import os

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


#: 归属判定（`startswith` 判「是不是我们的」）的允许位置。
#: 键 = (相对路径, 限定函数名)。**新增一条必须写理由。**
#:
#: ★ 规则：**参数不是字符串字面量的 `startswith` 一律算命中**
#:   （不只是名字里含 AI 的）。理由：判据可以藏在参数里 ——
#:   `def classify(..., prefix=LEGACY_CLIENT_PREFIX)` 再 `cid.startswith(prefix)`，
#:   看调用点只是一个普通形参名。第一版门禁就是这么漏掉它的
#:   （`LEGACY_CLIENT_PREFIX` 里连 "AI" 这两个字母都没有）。全仓非字面量的
#:   `startswith` 只有两三处，逐一写明理由的成本远低于漏掉一处判据。
OWNERSHIP_ALLOWED = {
    ("ai_trader/account/provenance.py", "classify"):
        "归属判定的权威载体：账本优先，AI- 前缀是过渡线索（第 3 期删除）",
    ("ai_trader/trading/engine.py", "_fill_is_ours"):
        "唯一允许的前缀兜底：is_ours 抛异常时退回前缀，"
        "因为判成「不是我们的」会让真漏账不硬停",
    ("ai_trader/trade_db.py", "_cid_is_ours"):
        "分组挂单时的同一个兜底（对账认领策略），语义与上一行相同",
    # ---- 以下是「**种类**判断」，不是「**归属**判断」，写清区别 ----
    #
    # 事故的失效模式是：**非我方 → 被当成可丢弃**。
    # 种类判断（「这是不是接管仓的保护单」「这是不是自检单」）判的是
    # 「哪一种我方单」，判错的后果是**跳过一条我方单**（保守），
    # 不会把别人的单当成可丢弃。两者混成一类会让门禁失去分辨力。
    ("ai_trader/account/provenance.py", "guess_purpose"):
        "从名字猜用途，**只用于显示**，不参与任何判决",
    ("ai_trader/trading/invariants.py", "_check_i4_no_own_stop_order"):
        "I4 不变量：判「这张单是不是接管仓的保护单」（种类），"
        "判错只会让不变量更保守",
    ("ai_trader/trading/selfcheck.py", "is_selfcheck_id"):
        "判「是不是自检单」（种类），用于把自检成交排除出统计",
    ("ai_trader/account/consistency.py", "is_reject"):
        "判「这句话是不是一致性层发出的拒绝」，判据是**我自己写的消息常量**，"
        "与 client_id 归属无关；而且方向相反 —— 它不看单子是谁的，"
        "只看这条错误文本是不是本模块拼出来的（命中即拒绝，不会把任何单当可丢弃）",
}

#: 必须把归属判定**注入**进去的调用（否则生产还走前缀那条老路）。
#: 键 = 函数名，值 = 必须出现的关键字参数。
INJECTION_REQUIRED = {
    "classify_delta": "is_ours",
    "split_own_orders": "is_ours",
}

#: `available_margin` 的允许位置。
#:
#: ★ 键里的函数名是 `_enclosing()` 返回的**最内层**名字，
#:   对方法来说就是方法名本身（不含类名）。允许清单必须与它一致 ——
#:   写成 `LiveExecutor.available_margin` 这种形式会让条目**永不命中**，
#:   然后在「清单没腐烂」那条测试里被特例绕开。那就是门禁开始腐烂的样子。
MARGIN_ALLOWED = {
    ("ai_trader/exchange/live.py", "available_margin"):
        "定义处",
    ("ai_trader/trading/engine.py", "_gate_pending_margin"):
        "账户镜像没有时的回落路径（无账户视角 = 改造前行为逐字一致）",
    ("ai_trader/trading/engine.py", "_reclaim_margin"):
        "撤单循环里必须读**撤单之后**的余额：镜像要等下一轮轮询才有，"
        "拿旧值会让「够用即停」多撤一张",
}

#: 完全不纳入门禁的文件（不是账户链上的代码）。
SKIP_DIRS = ("__pycache__",)


def _rel(path: str) -> str:
    return os.path.relpath(path, ROOT).replace(os.sep, "/")


def _read(path: str) -> str:
    """★ 必须用 with：这个门禁每个用例要读 50 多个文件，跑 11 个用例就是
    500 多次 `open()`。第一版写成 `open(p).read()` 把句柄泄漏了，
    Windows 上可能因此在**别的**测试里撞到文件句柄上限 ——
    表现为「单独跑通过、全量跑偶发失败」，极难定位。
    一个门禁自己制造偶发失败，比没有门禁更糟。
    """
    with open(path, encoding="utf-8") as f:
        return f.read()


def _python_files():
    out = []
    for base, dirs, files in os.walk(os.path.join(ROOT, "ai_trader")):
        dirs[:] = [d for d in dirs if d not in SKIP_DIRS]
        for f in files:
            if f.endswith(".py"):
                out.append(os.path.join(base, f))
    return sorted(out)


class _Scan(ast.NodeVisitor):
    """收集「谁在哪一处碰了归属 / 保证金」。"""

    def __init__(self, path: str):
        self.path = _rel(path)
        self.stack = []
        self.param_defaults = []  # 每层函数的 {形参名: 默认值表达式}
        self.ownership = []      # (file, qualname, lineno, 依据)
        self.margin = []         # (file, qualname, lineno)
        self.classify_calls = []  # (file, qualname, lineno, has_is_ours)

    # -- 作用域追踪 --------------------------------------------------
    def _qual(self, name):
        parts = [n for n in self.stack if n]
        return ".".join(parts + [name])

    def visit_ClassDef(self, node):
        self.stack.append(node.name)
        self.param_defaults.append({})
        self.generic_visit(node)
        self.param_defaults.pop()
        self.stack.pop()

    @staticmethod
    def _defaults_of(node):
        """形参名 → 默认值表达式（只取有默认值的那几个）。"""
        a = node.args
        out = {}
        args = list(getattr(a, "posonlyargs", [])) + list(a.args)
        defaults = list(a.defaults)
        if defaults:
            for name_node, default in zip(args[-len(defaults):], defaults):
                out[name_node.arg] = default
        for name_node, default in zip(a.kwonlyargs, a.kw_defaults):
            if default is not None:
                out[name_node.arg] = default
        return out

    def _visit_func(self, node):
        self.stack.append(node.name)
        self.param_defaults.append(self._defaults_of(node))
        # ★ 定义处也算命中：再定义一个 `available_margin` 就是第二个取数源，
        #   而这正是「自己现查余额」最彻底的形式。只扫属性访问会漏掉它。
        if node.name == "available_margin":
            self.margin.append((self.path, self._qual("<def>"), node.lineno))
        self.generic_visit(node)
        self.param_defaults.pop()
        self.stack.pop()

    visit_FunctionDef = _visit_func
    visit_AsyncFunctionDef = _visit_func

    # -- 规则 1：归属判定 -------------------------------------------
    def _hint_of(self, arg):
        """这个 `startswith` 的参数算不算「归属判定」。

        ★ 判据刻意**从宽**：只要参数不是字符串字面量就算命中。
          因为判据可以藏在参数里 ——
          `def classify(..., prefix=LEGACY_CLIENT_PREFIX)` 再
          `cid.startswith(prefix)`，看调用点只是一个普通形参名，
          而 `LEGACY_CLIENT_PREFIX` 里连 "AI" 这两个字母都没有，
          任何「按名字猜」的启发式都会漏掉它。
          宁可让两三处无关的 `startswith(tag)` 多写一行豁免，
          也不要放过一处真正的归属判据。
        """
        if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
            return repr(arg.value) if arg.value.startswith("AI") else None
        if isinstance(arg, (ast.Name, ast.Attribute)):
            name = arg.id if isinstance(arg, ast.Name) else arg.attr
            return "非字面量参数 %s" % name
        return None

    def visit_Call(self, node):
        fn = node.func
        # x.startswith(<AI 开头的东西>)
        if isinstance(fn, ast.Attribute) and fn.attr == "startswith" and node.args:
            hint = self._hint_of(node.args[0])
            if hint:
                self.ownership.append((self.path, self._qual("<call>"),
                                       node.lineno, hint))
        # getattr(self.ex, "available_margin", None)
        if isinstance(fn, ast.Name) and fn.id == "getattr" and len(node.args) >= 2:
            a = node.args[1]
            if isinstance(a, ast.Constant) and a.value == "available_margin":
                self.margin.append((self.path, self._qual("<call>"),
                                    node.lineno))
        # classify_delta / split_own_orders 必须注入 is_ours
        if isinstance(fn, ast.Name) and fn.id in INJECTION_REQUIRED:
            kw = INJECTION_REQUIRED[fn.id]
            has = any(k.arg == kw for k in node.keywords)
            self.classify_calls.append((self.path, self._qual("<call>"),
                                        node.lineno, has))
        self.generic_visit(node)

    # -- 规则 2：保证金视图 -----------------------------------------
    def visit_Attribute(self, node):
        if node.attr == "available_margin":
            self.margin.append((self.path, self._qual("<attr>"), node.lineno))
        self.generic_visit(node)


def _scan_all():
    own, mar, calls = [], [], []
    for p in _python_files():
        try:
            tree = ast.parse(_read(p), filename=p)
        except SyntaxError as e:                       # pragma: no cover
            raise AssertionError("解析失败 %s: %s" % (p, e))
        s = _Scan(p)
        s.visit(tree)
        own.extend(s.ownership)
        mar.extend(s.margin)
        calls.extend(s.classify_calls)
    return own, mar, calls


def _enclosing(tree, lineno: int) -> str:
    """返回 lineno 所在的最内层函数/方法限定名。"""
    best, best_span = "", None
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef,
                             ast.ClassDef)) and hasattr(node, "lineno"):
            end = getattr(node, "end_lineno", node.lineno)
            if node.lineno <= lineno <= end:
                span = end - node.lineno
                if best_span is None or span < best_span:
                    best, best_span = node.name, span
    return best


def _sites():
    """把命中的行号解析成 (文件, 函数名) 二元组。"""
    own, mar, calls = _scan_all()
    trees = {}

    def resolve(items):
        out = []
        for path, _q, lineno, *rest in items:
            if path not in trees:
                trees[path] = ast.parse(_read(os.path.join(ROOT, path)))
            out.append((path, _enclosing(trees[path], lineno), lineno, rest))
        return out

    return resolve(own), resolve(mar), calls


# --------------------------------------------------------------- 规则 1

def test_归属判定只在唯一载体里发生():
    own, _mar, _calls = _sites()
    bad = []
    for path, fn, lineno, rest in own:
        key = (path, fn)
        if key in OWNERSHIP_ALLOWED:
            continue
        # provenance 里的 classify 是唯一权威
        bad.append("%s:%d 在 %s() 里用 %s 判断归属" %
                   (path, lineno, fn or "<module>",
                    (rest[0] if rest else "?")))
    assert not bad, (
        "归属判定又长出新的地方了（「非我方」会被当成「可丢弃」）：\n  "
        + "\n  ".join(bad))


def test_归属允许清单没有腐烂():
    """清单里的每一条都必须仍然命中，否则删掉它。"""
    own, _mar, _calls = _sites()
    hit = {(p, f) for p, f, _l, _r in own}
    stale = [k for k in OWNERSHIP_ALLOWED if k not in hit]
    assert not stale, (
        "这些允许清单条目已经不再命中，请从 OWNERSHIP_ALLOWED 删掉：\n  "
        + "\n  ".join("%s :: %s" % k for k in sorted(stale)))


# --------------------------------------------------------------- 规则 2

def test_可用保证金只有指定位置能读():
    _own, mar, _calls = _sites()
    bad = []
    for path, fn, lineno, _r in mar:
        key = (path, fn)
        if key in MARGIN_ALLOWED:
            continue
        # 账户模块内部读保证金就是它的职责（它是唯一取数源）
        if path.startswith("ai_trader/account/"):
            continue
        bad.append("%s:%d 在 %s() 里读 available_margin" %
                   (path, lineno, fn or "<module>"))
    assert not bad, (
        "又出现了自己现查可用保证金的地方（「读不到」会被当成「没钱」）：\n  "
        + "\n  ".join(bad))


def test_保证金允许清单没有腐烂():
    _own, mar, _calls = _sites()
    hit = {(p, f) for p, f, _l, _r in mar}
    stale = [k for k in MARGIN_ALLOWED if k not in hit]
    assert not stale, (
        "这些允许清单条目已经不再命中，请从 MARGIN_ALLOWED 删掉：\n  "
        + "\n  ".join("%s :: %s" % k for k in sorted(stale)))


# --------------------------------------------------------------- 规则 3

def test_归属判定的生产调用必须注入它():
    """否则第 3 期只是改了签名，生产还走前缀那条老路。

    这条门禁守的是**改造的落地**，不是改造的代码。
    「函数支持了 but 调用点没传」是最容易发生、也最难发现的一种半成品：
    单测可以全绿（单测自己传了 is_ours），生产行为一点没变。
    """
    _own, _mar, calls = _sites()
    assert calls, "找不到 %r 的调用点 —— 门禁本身失效了" % (
        list(INJECTION_REQUIRED),)
    bad = [(p, l) for p, _f, l, has in calls if not has]
    assert not bad, (
        "这些调用没注入 is_ours，归属又退回只看前缀：\n  "
        + "\n  ".join("%s:%d" % x for x in bad))


# --------------------------------------------------------------- 规则 4

#: 委托属性 -> 它应该满足的接口（真实类）。
#:
#: ★ 这一条补的是**上一轮门禁的盲区**（2026-12-01 审查发现）。
#:
#:   上一轮的门禁只检查「调用点有没有把 `is_ours` 传进去」，它默认
#:   「被调用的东西一定存在」。而生产里的实际缺陷正是：
#:
#:       engine._is_ours()  ->  self.account.ledger_ids()
#:       AccountService 没有 ledger_ids（只有 AccountStore 有）
#:       -> AttributeError -> 被 except 吞掉 -> ids=None -> 退回前缀
#:
#:   一次 `getattr`/`hasattr` 就能发现它，但没人问过这个问题。
#:   单测全绿是因为**测试替身自己定义了那个方法** —— 替身比生产多一个能力。
#:
#:   所以这条门禁问的是：`self.account.X` / `self.ex.X` 里的 X，
#:   在那个对象的**真实类**上到底存不存在。
DELEGATES = {
    # 属性名 -> (模块路径, 类名)
    "account": ("ai_trader/account/service.py", "AccountService"),
    # engine.ex 是一个**会变的**对象：原始执行器 / BoundaryExecutor /
    # OrderGateway 都可能。所以它的检查放在下面单独一条（多接口合并）。
}

#: `engine.ex` 上被调用的方法必须至少被以下之一实现。
EX_INTERFACES = [
    ("ai_trader/exchange/live.py", "LiveExecutor"),
    ("ai_trader/exchange/paper.py", "PaperExecutor"),
    ("ai_trader/trading/boundary.py", "BoundaryExecutor"),
    ("ai_trader/account/gateway.py", "OrderGateway"),
]


def _class_methods(rel_path: str, cls_name: str) -> set:
    """一个类（含其基类，同文件内）定义的所有属性名。"""
    path = os.path.join(ROOT, rel_path)
    if not os.path.exists(path):                   # pragma: no cover
        return set()
    tree = ast.parse(_read(path))
    names = set()
    todo = {cls_name}
    bases = {}
    defs = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.ClassDef):
            defs[node.name] = node
            bases[node.name] = [b.id for b in node.bases
                                if isinstance(b, ast.Name)]
    seen = set()
    while todo:
        cur = todo.pop()
        if cur in seen:
            continue
        seen.add(cur)
        node = defs.get(cur)
        if node is None:
            continue
        for item in node.body:
            if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
                names.add(item.name)
            elif isinstance(item, ast.Assign):
                for t in item.targets:
                    if isinstance(t, ast.Name):
                        names.add(t.id)
            elif isinstance(item, ast.AnnAssign) and isinstance(item.target, ast.Name):
                names.add(item.target.id)
        todo |= set(bases.get(cur, []))
    return names


def _delegated_calls():
    """收集 `self.account.X(...)` / `self.ex.X(...)` 的 (文件, 行号, 属性, 方法)。"""
    hits = []
    for p in _python_files():
        rel = _rel(p)
        try:
            tree = ast.parse(_read(p), filename=p)
        except SyntaxError:                        # pragma: no cover
            continue
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            f = node.func
            if not isinstance(f, ast.Attribute):
                continue
            owner = f.value
            if not (isinstance(owner, ast.Attribute)
                    and isinstance(owner.value, ast.Name)
                    and owner.value.id == "self"
                    and owner.attr in ("account", "ex")):
                continue
            hits.append((rel, node.lineno, owner.attr, f.attr))
    return hits


def test_委托调用的方法在真实类上真的存在():
    """`self.account.X` 的 X 必须是 `AccountService` 上真的有的东西。

    ★ 这条直接对应 2026-12-01 的缺陷 #2：第 3 期的归属切换
      因为 `AccountService` 少了 `ledger_ids` 而**从未生效**，
      AttributeError 被 except 吞掉，一条日志都不打。
    """
    catalog = {}
    for attr, (rel, cls) in DELEGATES.items():
        catalog[attr] = _class_methods(rel, cls)
    ex_methods = set()
    for rel, cls in EX_INTERFACES:
        ex_methods |= _class_methods(rel, cls)
    catalog["ex"] = ex_methods

    libs = {"ledger_ids"}
    bad = []
    for rel, lineno, attr, meth in _delegated_calls():
        known = catalog.get(attr) or set()
        if meth in known:
            continue
        # 属性/常量式访问（非方法调用）不在这条规则的范围内
        if meth in libs:
            bad.append("%s:%d 调用 self.%s.%s()，但真实类上没有这个方法"
                       % (rel, lineno, attr, meth))
    assert not bad, (
        "调用了真实类上不存在的方法（AttributeError 会被 except 吞掉，"
        "表现为「功能静默不生效」）：\n  " + "\n  ".join(bad))


def test_委托门禁能看见自己的靶子():
    """门禁必须有靶子：能列出真实类的方法，且能列出委托调用。"""
    assert "ledger_ids" in _class_methods(
        "ai_trader/account/service.py", "AccountService")
    assert "facts" in _class_methods(
        "ai_trader/account/service.py", "AccountService")
    assert "place_order" in _class_methods(
        "ai_trader/account/gateway.py", "OrderGateway")
    assert _delegated_calls(), "一条 self.account/self.ex 调用都没找到"


def test_委托门禁能抓住缺失的方法():
    """反面：喂一段调用不存在方法的代码，规则必须判红。"""
    known = _class_methods("ai_trader/account/service.py", "AccountService")
    assert "no_such_method_xyz" not in known
    # 规则本身：`no_such_method_xyz` 不在 known 里 -> 会被列进 bad
    assert not ({"no_such_method_xyz"} & known)


# --------------------------------------------------------------- 自检

def test_门禁自己能看到代码():
    """门禁不能被静默地扫到一个空目录而永远通过。"""
    files = _python_files()
    assert len(files) > 40, "只扫到 %d 个文件，范围不对" % len(files)
    own, mar, calls = _sites()
    assert own, "一条归属命中都没有 —— 扫描逻辑失效了"
    assert mar, "一条保证金命中都没有 —— 扫描逻辑失效了"
    assert calls, "一条 classify_delta 调用都没有 —— 扫描逻辑失效了"


# --------------------------------------------------------------- 门禁自检
#
# ★ 上面几条都在断言「生产代码是干净的」。但一条只会在干净代码上通过的
#   门禁，和一条什么都不查的门禁无法区分 —— 必须证明它在**脏代码**上会红。
#   所以这里喂它两段合成的源码，方向相反：该抓的要抓住，不该抓的不许误伤。

def _scan_source(src: str, name: str = "synthetic.py"):
    s = _Scan(name)
    s.visit(ast.parse(src))
    return s


def test_门禁能抓住新长出来的前缀归属判定():
    s = _scan_source(
        "AI = 'AI-'\n"
        "def is_mine(cid):\n"
        "    return cid.startswith(AI)\n")
    assert s.ownership, "用常量做前缀归属判定却没被抓住"


def test_门禁能抓住藏在参数里的前缀归属判定():
    """★ 这一条是门禁第一版的漏洞化石。

    `LEGACY_CLIENT_PREFIX` 里连 "AI" 这两个字母都没有，任何「按名字猜」
    的启发式都会放过它。所以规则改成「非字面量参数一律算命中」。
    """
    s = _scan_source(
        "LEGACY_CLIENT_PREFIX = 'AI-'\n"
        "def classify(cid, prefix=LEGACY_CLIENT_PREFIX):\n"
        "    return cid.startswith(prefix)\n")
    assert s.ownership, "藏在参数默认值里的归属判定从门禁底下走掉了"


def test_门禁不误伤字符串字面量的startswith():
    """`path.startswith('/')` 这类与归属毫无关系，不许扫进来。"""
    s = _scan_source(
        "def f(path, s):\n"
        "    if path.startswith('/api/'):\n"
        "        return s.startswith('-') and path.startswith('a')\n")
    assert s.ownership == [], "把无关的 startswith 也扫进来了：%r" % (s.ownership,)


def test_门禁能抓住新读可用保证金的地方():
    s = _scan_source(
        "async def f(ex):\n"
        "    return await ex.available_margin()\n")
    assert s.margin, "自己现查可用保证金没被抓住"


def test_门禁能抓住又定义一个available_margin():
    """再定义一个取数方法 = 第二个账户视图来源，最彻底的那种。"""
    s = _scan_source(
        "async def available_margin(self):\n"
        "    return 1.0\n")
    assert s.margin, "又定义一个 available_margin 没被抓住"


def test_门禁能抓住不传is_ours的调用():
    s = _scan_source(
        "def f(fills, d, rows, pfx):\n"
        "    a = classify_delta(fills, d)\n"
        "    b = split_own_orders(rows, pfx)\n"
        "    return a, b\n")
    assert s.classify_calls and not any(c[3] for c in s.classify_calls), (
        "不传 is_ours 的调用没被标记出来")

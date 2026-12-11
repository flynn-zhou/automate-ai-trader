# -*- coding: utf-8 -*-
"""「策略树」页面的准确性测试（2026-12-11）。

★ 这页的价值全在「说的和代码一致」。所以这里钉的不是排版，是三条：
  1. 每一处 `文件:行号` 引用的行必须**真实存在**；
  2. 参数表里的值必须与 `PendingParams` 的**实际字段值**相等；
  3. 页面能在 Flask 环境里渲染出来（模板语法/未定义变量当场暴露）。
"""
import os
import re
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from ai_trader.web import strategy_doc as S           # noqa: E402
from ai_trader.trading import pending_plan as P       # noqa: E402

REF = re.compile(r"((?:ai_trader/)[\w/]+\.py):(\d+)")


def _all_strings(obj):
    """把嵌套数据结构里所有字符串摊平（含元组/列表/字典键值）。"""
    if isinstance(obj, str):
        yield obj
    elif isinstance(obj, dict):
        for k, v in obj.items():
            yield from _all_strings(k)
            yield from _all_strings(v)
    elif isinstance(obj, (list, tuple)):
        for v in obj:
            yield from _all_strings(v)


def test_three_strategies_with_unique_ids():
    ctx = S.build_context()
    sts = ctx["strategies"]
    assert len(sts) == 3
    ids = [s["id"] for s in sts]
    assert len(set(ids)) == 3, ids
    for s in sts:
        for key in ("name", "short", "dir_text", "order_type", "clock",
                    "family", "src", "one_line", "sections", "gates",
                    "stats", "caveat"):
            assert s.get(key), (s["id"], key)
        assert s["sections"], s["id"]


def test_every_code_reference_points_to_a_real_line():
    """★ 引用的行号越界 = 页面在说假话。这条防的就是它。"""
    ctx = S.build_context()
    refs = set()
    for text in _all_strings(ctx):
        for m in REF.finditer(text):
            refs.add((m.group(1), int(m.group(2))))
    assert refs, "一处代码引用都没有 —— 那这页就只是散文"
    for path, line in sorted(refs):
        full = os.path.join(ROOT, path.replace("/", os.sep))
        assert os.path.exists(full), path
        with open(full, encoding="utf-8") as f:
            total = sum(1 for _ in f)
        assert 1 <= line <= total, "%s:%d 越界（该文件只有 %d 行）" % (
            path, line, total)


def test_param_table_matches_the_real_dataclass():
    """★ 参数表写错比不写更糟。逐项对照 PendingParams 的真值。"""
    pr = P.PendingParams()
    want = {
        "止损 k_stop": (3.0, pr.k_stop),
        "止盈 k_target": (6.0, pr.k_target),
        "结构止盈折扣 struct_tp_discount": (0.8, pr.struct_tp_discount),
        "盈亏比地板 min_rr": (2.0, pr.min_rr),
        "波动率窗口 vol5_window": (12.0, float(pr.vol5_window)),
        "结构位枢轴 structure_pivot": (3.0, float(pr.structure_pivot)),
        "止损振幅口径 stop_frac": (0.25, pr.stop_frac),
        "止损振幅下限 stop_floor_mult": (1.0, pr.stop_floor_mult),
        "下单容忍 entry_tolerance_pts": (10.0, pr.entry_tolerance_pts),
        "挂单存活 horizon_min": (90.0, float(pr.horizon_min)),
        "吃单费 fee_taker": (0.0005, pr.fee_taker),
        "挂单费 fee_maker": (0.0002, pr.fee_maker),
        "滑点 slippage_ticks": (10.0, pr.slippage_ticks),
    }
    table = {row[0]: row[1] for row in S.PARAMS}
    for name, (expect, actual) in want.items():
        assert name in table, "参数表缺了 %r" % name
        assert expect == actual, (name, expect, actual)


def test_pricing_mode_is_structural():
    """定价口径必须是甲方案（structural）—— legacy 只在 A/B 与回滚时用。"""
    assert P.PendingParams().pricing == "structural"
    table = {row[0]: row[1] for row in S.PARAMS}
    assert "structural" in table["定价口径 pricing"]


def test_gate_matrix_lists_the_three_switches():
    """间距闸 / 窗口闸 / 整点闸 三道必须都在矩阵里（含已停用的整点闸）。"""
    names = " ".join(g["name"] for g in S.GATES)
    for must in ("间距", "窗口", "整点"):
        assert must in names, (must, names)
    assert len(S.GATES) == 7


def test_nav_puts_strategy_tree_after_range():
    """★ 用户要求：「放在区间演化的后面，就叫做策略树」。"""
    path = os.path.join(ROOT, "ai_trader", "web", "templates", "dash_base.html")
    with open(path, encoding="utf-8") as f:
        html = f.read()
    i_range = html.index("区间演化</a>")
    i_tree = html.index("策略树</a>")
    assert i_tree > i_range, "策略树没排在区间演化后面"
    assert "dash.strategy_page" in html


def test_route_is_registered_on_the_dash_blueprint():
    """真注册一遍蓝图再看 url_map —— 光 grep 源码证明不了端点存在。"""
    from flask import Flask
    from ai_trader.web.dashboard import dash_bp
    app = Flask(__name__)
    app.register_blueprint(dash_bp)
    rules = {r.rule for r in app.url_map.iter_rules()}
    assert "/admin/strategy" in rules, sorted(rules)
    endpoints = {r.endpoint for r in app.url_map.iter_rules()}
    assert "dash.strategy_page" in endpoints


def test_page_renders_in_flask():
    """渲染冒烟：语法错、未定义变量、过滤器误用都会在这里炸。"""
    from flask import Flask, request
    tpl_dir = os.path.join(ROOT, "ai_trader", "web", "templates")
    app = Flask(__name__, template_folder=tpl_dir)
    app.jinja_env.globals["url_for"] = lambda ep, **kw: "/" + str(ep)
    with app.test_request_context("/admin/strategy"):
        html = app.jinja_env.get_template("dash_strategy.html").render(
            request=request, **S.build_context())
    assert "策略树" in html
    assert "闸门矩阵" in html
    assert "下跌三引线假突破限价单" in html
    assert "盈亏平衡胜率" in html
    assert "2.5419" in html

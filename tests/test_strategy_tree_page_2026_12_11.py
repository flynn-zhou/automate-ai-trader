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


def test_all_strategies_have_unique_ids_and_full_fields():
    """★ 2026-12-11 从 3 条扩到 9 条（正文）；13 个决策点的完整性在
    `test_strategy_tree_graph_2026_12_11.py` 里对着账户流场的塔位对账。
    """
    ctx = S.build_context()
    sts = ctx["strategies"]
    #: ★ 2026-12-14：10 → 11（新增「15m回调通道多」正文 / 第 15 个决策点）。
    #: ★ 2026-12-16：11 → 12（新增「熊市1h反弹ema200做空」正文 / 第 16 个决策点）。
    assert len(sts) == 12, [s["id"] for s in sts]
    ids = [s["id"] for s in sts]
    assert len(set(ids)) == 12, ids
    for s in sts:
        for key in ("name", "short", "dir_text", "order_type", "clock",
                    "family", "src", "one_line", "sections", "gates",
                    "caveat"):
            assert s.get(key), (s["id"], key)
        #: ★ 2026-12-11：新加的 6 条里有的没有参与那次统一重测，
        #:   stats 是空的 —— 但**必须**给 stats_note 说明为什么空。
        #:   「没有数字」可以接受，「不解释为什么没有」不行。
        assert s.get("stats") or s.get("stats_note"), (
            s["id"], "既没有实测数字，也没说明为什么没有")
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
        # ★ 2026-12-11 修订新增：第一版漏了这批，因为照 docstring 抄。
        "影线门槛 min_wick_ratio": (0.10, pr.min_wick_ratio),
        "倒V 影线门槛 v_min_wick_pct": (0.50, pr.v_min_wick_pct),
        "倒V 回看 v_lookback": (3.0, float(pr.v_lookback)),
        "拒绝根影线门槛 wick_min_pct": (0.35, pr.wick_min_pct),
        "拒绝次数 reject_min_bars": (2.0, float(pr.reject_min_bars)),
        "拒绝窗口 reject_window": (10.0, float(pr.reject_window)),
        "结构回看 struct_lookback": (0.0, float(pr.struct_lookback)),
        "口袋容差 wick_proximity_pts": (20.0, pr.wick_proximity_pts),
        "扫新低回看 sweep_lookback_bars": (2.0, float(pr.sweep_lookback_bars)),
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
    #: ★ 2026-12-11：从 7 道扩到 25 道 —— 另外四条执行链（反包K / 1h /
    #: 反包延续 / 剥头皮）不走 detect_all，它们自己的闸门一道都不在 1~7 里。
    #: 再补上 5 道**执行链路闸**（无人值守/保证金/权益/现价/跑偏撤销）。
    assert len(S.GATES) >= 25, len(S.GATES)
    assert len({g["alias"] for g in S.GATES}) == len(S.GATES)


def _doc_text():
    return "\n".join(_all_strings(S.build_context()))


def test_wicks_wick_ratio_is_documented_not_denied():
    """★ 第一版的假话：写「没有可调百分比」。

    真实代码 :2299 / :2324 对 A、B 两根都查 min_wick_ratio=0.10。
    这里同时钉两头：文档必须提到这道门槛，且**不许**再出现「没有可调百分比」。
    """
    import ai_trader.trading.pending_plan as PP
    assert PP.PendingParams().min_wick_ratio == 0.10
    txt = _doc_text()
    assert "min_wick_ratio" in txt
    assert "0.10" in txt
    # ★ 只查「策略描述」本身，不查缺陷节 —— 缺陷节里要**引用**那句过期 docstring
    #   才说得清错在哪，把它也一并禁掉等于禁止记录错误本身。
    st_txt = "\n".join(_all_strings(S.STRATEGIES))
    assert "没有可调百分比" not in st_txt, "策略描述又写回第一版那句假话"


def test_inverse_v_clock_is_documented_as_5m():
    """★ 第一版照抄过期 docstring，把已修的 15m 行为当成现行。

    真实代码 :2536-2558：decision_ts = cur.ts + 5m，claim_on_entry=True。
    """
    txt = _doc_text()
    assert "信号那根 5m 自己的收盘" in txt
    assert "claim_on_entry" in txt
    # 旧行为必须被写成「已修」，而不是现行口径
    assert "已修" in txt


def test_ema_trigger_is_the_rejection_bar_itself():
    """★ 第一版写「往前找 struct_lookback 根」—— 那是 11-17 之前的老口径。

    生产 struct_lookback = 0 → a = 最后一根拒绝 K 自己的低点。
    """
    import ai_trader.trading.pending_plan as PP
    assert PP.PendingParams().struct_lookback == 0
    txt = _doc_text()
    assert "struct_lookback" in txt
    assert "拒绝 K 自己的低点" in txt


def test_known_defects_are_listed():
    """三条读代码发现的缺陷必须在页面上，不许只在聊天里说过。"""
    ids = [d["id"] for d in S.DEFECTS]
    assert "why" in ids          # why 被覆盖 → 报最远候选的原因
    assert "docstring" in ids    # docstring 与实现矛盾（本页出错之源）
    assert "minmax" in ids       # 三引线定价 min() 死分支
    assert "param_alias" in ids  # wick_tolerance_bars 一参两义
    for d in S.DEFECTS:
        # ★ 2026-12-11 全部修完后，字段从「fix = 建议修法」变成
        #   「fixed = 怎么修的 + proof = 怎么证明修住了」。
        #   留着一个只有建议、没有证明的缺陷条目，等于没修。
        for k in ("title", "where", "what", "impact", "fixed", "proof", "status"):
            assert d.get(k), (d["id"], k)


def test_all_four_defects_are_fixed_with_proof():
    """四个缺陷必须都标已修，且每条都有可执行的证明。"""
    assert len(S.DEFECTS) == 4
    for d in S.DEFECTS:
        assert d["status"] == "已修", (d["id"], d["status"])
        assert "变异" in d["proof"], ("proof 必须说明去掉修复会红", d["id"])


def test_sync_marker_says_which_code_baseline_was_checked():
    """★ 「标记同步数据」：页面必须能自证对着哪一版代码核过。"""
    sync = S.build_sync()
    assert sync["verified_at"]
    assert sync["baseline"], "基线不许为空 —— 宁可写「无 git 元数据」"
    assert len(sync["checks"]) >= 10, "核对条目太少，等于没逐条核"
    for it in sync["checks"]:
        assert it["status"] == "已同步", it
        assert it["code"] and it["doc"] and it["item"]
    assert sync["open"] == [], "还有未修缺陷时同步表不该显示全部已修"
    assert set(sync["fixed"]) == {"why", "docstring", "param_alias", "minmax"}


def test_sync_baseline_degrades_honestly_outside_git():
    """生产服务器不是 git 仓库 —— 读不到基线时必须**明说**，不许假装。"""
    assert isinstance(S.code_baseline(), str)
    assert S.code_baseline().strip()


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
    assert "代码缺陷" in html
    assert "min_wick_ratio" in html
    assert "同步标记" in html
    assert "代码基线" in html
    assert "怎么证明修住了" in html

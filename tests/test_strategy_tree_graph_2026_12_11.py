# -*- coding: utf-8 -*-
"""策略树图谱的完整性测试（2026-12-11）。

用户原话：「我发现你文字版的也少了很多策略，1h突破、反包K等，我要的是
所有的策略树，你策略塔里面的是不是都要列出来？我要很清楚的把系统代码
翻译到这边，好处就是可能有对不上的就发现了！」

★ 所以这里最硬的一条是 `test_every_tower_slot_has_a_leaf`：它**直接去读**
  `web/static/account_flow.js` 的 `CHANNELS`（账户流场认的塔位清单），
  与策略树的叶子做集合比对。这条测试如果早点存在，上一版漏掉
  反包K / 1h突破 / 区间反包延续 就会被当场抓住。

★ 第二条硬的是反向索引一致性：手写两份数据一定会分叉，所以 `used_by`
  必须是算出来的 —— 这里检查它与正向完全对称。
"""
import os
import re
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from ai_trader.web import strategy_doc as S           # noqa: E402

FLOW_JS = os.path.join(ROOT, "ai_trader", "web", "static", "account_flow.js")


def _tower_keys_from_account_flow():
    """从账户流场的 CHANNELS 里抠出塔位 key（唯一权威观测面）。"""
    with open(FLOW_JS, encoding="utf-8") as f:
        src = f.read()
    head = src.index("var CHANNELS")
    tail = src.index("];", head)
    block = src[head:tail]
    return set(re.findall(r'key:\s*"([a-z0-9_]+)"', block))


def test_every_tower_slot_has_a_leaf():
    """★ 塔上有的格子，策略树里必须有一条叶子。缺一条就是漏策略。

    这是本文件最重要的一条：它把「页面完整性」变成可执行断言，
    而不是靠谁记得去看一眼页面。
    """
    want = _tower_keys_from_account_flow()
    assert want, "没从 account_flow.js 里解析到塔位 —— 正则或格式变了"
    have = {leaf["tower"] for leaf in S.LEAVES if leaf["tower"] != "—"}
    missing = want - have
    extra = have - want
    assert not missing, ("账户流场有这些塔位，策略树里却没有对应叶子：%r" % sorted(missing))
    assert not extra, ("策略树里有 account_flow.js 根本不认的塔位：%r" % sorted(extra))


def test_fifteen_decision_points():
    """12 个塔位 + 3 条不进塔的执行链 = 15。

    2026-12-13：多针吞没（MPIN）新增第 11 格塔位，13 → 14。
    2026-12-14：「15m回调通道多」作为第 4 条**非塔链**进来，14 → 15。
      ★ 当时不进塔是**事实**不是遗漏：plan_source 里只有适配器骨架、
        plans() 没有调用点，加一格只会显示「永远为 0 的空转」。
    2026-12-15：T265/T266 已把产单与执行侧都接上（plans() 有调用点、
      thesis 有 chan_pb 分支），那个理由失效 → 它进塔
      （tower = "chan_pb"，与 CHANNELS 的键逐字相同）：
      塔位 11 → 12、非塔链 4 → 3，总数仍是 15。
      ★ 这三行数字跟事实走：漏加 CHANNELS 会先让
        test_every_tower_slot_has_a_leaf 红；漏改这里则本条红。
    2026-12-16：T272「熊市1h反弹ema200做空」进塔（tower = "bear_1h_short"，
      CHANNELS 键逐字相同）：塔位 12 → 13、非塔链 3、总数 15 → 16。
    """
    towers = [l for l in S.LEAVES if l["tower"] != "—"]
    others = [l for l in S.LEAVES if l["tower"] == "—"]
    assert len(towers) == 13, len(towers)
    assert len(others) == 3, [l["alias"] for l in others]
    assert len(S.LEAVES) == 16


def test_non_tower_leaves_are_the_three_other_chains():
    """不进塔的三条必须正好是 4h SMA / 1h 唐奇安 / 剥头皮。

    ★ 2026-12-14 这里曾有第 4 条「15m回调通道多」：它当时未接线，
      不属于生产塔的任何一格。2026-12-15 接线确认后它归塔
      （tower = "chan_pb"），非塔链回到三条 —— 这一条跟着事实走，
      不跟着「谁记得去改」走。
    """
    others = {l["alias"] for l in S.LEAVES if l["tower"] == "—"}
    assert others == {"S-TREND", "S-DONCHIAN", "S-SCALP"}, others


def test_leaf_aliases_are_unique():
    aliases = [l["alias"] for l in S.LEAVES]
    assert len(aliases) == len(set(aliases)), "叶子别名重复，点击会亮错节点"


def test_mirror_leaves_point_at_a_real_family():
    """镜像叶子必须挂在一个真实存在的家族上，否则点亮时找不到判据。"""
    fams = {s["alias"] for s in S.STRATEGIES}
    for leaf in S.LEAVES:
        assert leaf["parent"] in fams, (leaf["alias"], leaf["parent"])
        #: 详细判据锚点必须是真实策略 id，否则页面里那个 "看判据" 是死链。
        ids = {s["id"] for s in S.STRATEGIES}
        assert leaf["detail"] in ids, (leaf["alias"], leaf["detail"])


def test_every_strategy_has_a_prefixed_alias():
    for s in S.STRATEGIES:
        assert s.get("alias"), s["id"]
        assert s["alias"].startswith("S-"), (s["id"], s["alias"])
    seen = [s["alias"] for s in S.STRATEGIES]
    assert len(seen) == len(set(seen)), seen


def test_gate_aliases_unique_and_prefixed():
    seen = [g["alias"] for g in S.GATES]
    assert len(seen) == len(set(seen)), "闸门别名重复"
    for g in S.GATES:
        assert g["alias"].startswith("G-"), g


def test_all_thirteen_strategies_are_documented():
    """13 个叶子里出现的每条家族，都必须有正文（不能只有个名字）。"""
    aliases = {s["alias"] for s in S.STRATEGIES}
    fams = {l["parent"] for l in S.LEAVES}
    assert fams <= aliases, ("这些家族没有正文：%r" % sorted(fams - aliases))
    for s in S.STRATEGIES:
        assert s["sections"], s["id"]
        #: 有实测数据的给 stats，没有的必须给 stats_note 说明为什么空 ——
        #: 空着不说 = 让读者以为「没测」或「忘了」，两者都不该发生。
        assert s["stats"] or s.get("stats_note"), (
            s["id"], "既没有实测数字，也没说明为什么没有")


def test_param_aliases_point_at_real_params():
    names = {row[0] for row in S.PARAMS}
    for name, alias in S.PARAM_ALIAS.items():
        assert name in names, ("参数别名指向了不存在的参数：%r" % name)
        assert alias.startswith("P-"), alias


def test_links_are_not_dangling():
    """悬空别名 = 页面上点不到任何东西。build_graph 会直接抛，这里再钉一次。"""
    g = S.build_graph()
    assert g["nodes"], "图谱一个节点都没有"
    for s_alias, deps in g["links"].items():
        assert s_alias in g["nodes"], s_alias
        for group in ("gates", "params", "backgrounds", "signals"):
            for d in deps.get(group, []):
                assert d in g["nodes"], (s_alias, group, d)


def test_reverse_index_is_symmetric():
    """★ 反向索引必须与正向完全对称 —— 否则点策略和点闸门的结果不一致。

    这正是「手写第二份数据」必然分叉的地方，所以它必须是算出来的。
    """
    g = S.build_graph()
    for s_alias, deps in g["links"].items():
        for group in ("gates", "params", "backgrounds", "signals"):
            for d in deps.get(group, []):
                assert s_alias in g["used_by"][d], (
                    "%s 依赖 %s，但反向索引里没有它" % (s_alias, d))
    for alias, users in g["used_by"].items():
        for s_alias in users:
            node = g["nodes"][alias]
            group = {"gate": "gates", "param": "params",
                     "background": "backgrounds", "signal": "signals"}[node["kind"]]
            assert alias in g["links"][s_alias].get(group, []), (
                "反向索引说 %s 用了 %s，但正向没有" % (s_alias, alias))


def test_no_orphan_gate_except_the_known_disabled_one():
    """★ 每道闸都必须至少被一条策略用上，否则它是个「没人用的闸门」。

    唯一的例外是已停用的整点闸：机制保留、HOUR_CLOSE_GATE={}，
    所以它出现在矩阵里是**记录历史**，不是漏接线。有新的孤儿必须红。
    """
    g = S.build_graph()
    known_ok = {"G-HOURCLOSE"}
    orphans = [a for a, n in g["nodes"].items()
               if n["kind"] == "gate" and not g["used_by"][a]]
    assert set(orphans) <= known_ok, ("这些闸门没有任何策略在用：%r" % sorted(orphans))


def test_backgrounds_and_signals_are_all_used():
    g = S.build_graph()
    for kind in ("background", "signal"):
        orphan = [a for a, n in g["nodes"].items()
                  if n["kind"] == kind and not g["used_by"][a]]
        assert not orphan, ("这些%s节点没有任何策略在用：%r" % (kind, sorted(orphan)))


def test_mirror_and_base_share_the_same_gates():
    """镜像方向只是方向相反，闸门与参数**必须完全共用**。

    共用的实现方式是镜像叶子挂同一个 parent —— 这条测试防的是
    「有人给镜像方向单独加了一道闸」，那会让两个方向不可比。
    """
    pairs = [("S-TRI-DN", "S-TRI-UP", "S-WICKS"),
             ("S-V-DN", "S-V-UP", "S-V"),
             ("S-EMA-DN", "S-EMA-UP", "S-EMA"),
             ("S-BS-DN", "S-BS-UP", "S-BS")]
    leaf = {l["alias"]: l for l in S.LEAVES}
    for a, b, fam in pairs:
        assert leaf[a]["parent"] == fam, (a, leaf[a]["parent"])
        assert leaf[b]["parent"] == fam, (b, leaf[b]["parent"])
        assert bool(leaf[b].get("mirror")) is True, b


def test_page_renders_the_tree_and_the_animation_hooks():
    """渲染冒烟 + 动画契约：没有 data-alias 就没有联动，没有 .nx 就没有样式。"""
    from flask import Flask, request
    tpl = os.path.join(ROOT, "ai_trader", "web", "templates")
    app = Flask(__name__, template_folder=tpl)
    app.jinja_env.globals["url_for"] = lambda ep, **kw: "/" + str(ep)
    with app.test_request_context("/admin/strategy"):
        html = app.jinja_env.get_template("dash_strategy.html").render(
            request=request, **S.build_context())
    # 2026-12-16：15 → 16（新增「熊市1h反弹ema200做空」决策点 S-BEAR1H）
    assert "策略树（16" in html
    assert "塔位 ↔ 策略树 对照" in html
    #: 每个叶子都得能在 DOM 里被点到。
    for leaf in S.LEAVES:
        assert 'data-alias="%s"' % leaf["alias"] in html, leaf["alias"]
    #: 动画与联动所依赖的东西。
    assert "@keyframes nx-pulse" in html
    assert "prefers-reduced-motion" in html, "没有尊重系统的减弱动效设置"
    assert "used_by" in html and "leafParent" in html
    #: 13 条正文都得在页面上有锚点。
    for s in S.STRATEGIES:
        assert 'id="%s"' % s["id"] in html, s["id"]


def test_every_gate_alias_is_rendered_in_the_matrix():
    """闸门表的别名列必须真的渲染出来（点图谱时靠它对照）。"""
    from flask import Flask, request
    tpl = os.path.join(ROOT, "ai_trader", "web", "templates")
    app = Flask(__name__, template_folder=tpl)
    app.jinja_env.globals["url_for"] = lambda ep, **kw: "/" + str(ep)
    with app.test_request_context("/admin/strategy"):
        html = app.jinja_env.get_template("dash_strategy.html").render(
            request=request, **S.build_context())
    for g in S.GATES:
        assert g["alias"] in html, g["alias"]


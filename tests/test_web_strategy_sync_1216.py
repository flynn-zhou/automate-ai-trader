# -*- coding: utf-8 -*-
"""「熊市1h反弹ema200做空」上线时 Web 端 12 项同步的守门测试（2026-12-16，T272）。

照 tests/test_web_strategy_sync_1214.py 的形状：把本策略的同步点逐条钉住，
并为每条做「删掉就红」的反证。检查一律读磁盘文件 + 只读 import 策略树模块。

12 项（与 1214 同清单，外加上线项目自己的两条）：
  1  CHANNELS 注册表：key/name/scan/match/okKey 与生产 kind 对得上
  2  match 两两互不包含（决策流不串味）
  3  scan 两两互不包含（统计不串味）
  4  okKey 在生产侧真有人写（plan_source 的 <kind>:扫描总数）
  5  strategy_doc_more.json 的 leaves 有 S-BEAR1H 且字段齐
  6  决策点 detail/parent 指向真实正文
  7  塔位 ↔ 决策点双向一一对应（缺口清单为空）
  8  Flask 真渲染：出现在「塔位 bear_1h_short」那一栏
  9  反证：删 CHANNELS 条目 → 缺口清单必须红
 10  反证：删 leaves 条目 → 缺口清单必须红
 11  反证：清空决策点字段 → 必须报缺字段
 12  正面串味：形态名只命中自己这一格；真实决策流文本命中恰好这一格
 13  参数表 BEAR_1H_SHORT_ROWS ↔ BearShortParams.production_params() 逐项对住
 14  参数别名 / 闸门别名 / LINKS 都能在图谱上解析（非悬空）
"""
import io
import json
import os
import re
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from ai_trader.web import strategy_doc as S           # noqa: E402

FLOW_JS = os.path.join(ROOT, "ai_trader", "web", "static", "account_flow.js")
MORE_JSON = os.path.join(ROOT, "ai_trader", "web", "strategy_doc_more.json")
PLAN_SRC = os.path.join(ROOT, "ai_trader", "trading", "plan_source.py")

CH_KEY = "bear_1h_short"
CH_ALIAS = "S-BEAR1H"
CH_OK_KEY = "扫描总数"

LEAF_FIELDS = ("alias", "name", "tower", "parent", "detail", "dir", "note")


def _read(path):
    with io.open(path, encoding="utf-8") as fh:
        return fh.read()


def _json_raw():
    with io.open(MORE_JSON, encoding="utf-8") as fh:
        return json.load(fh)


def _kind():
    from ai_trader.trading import pending_plan as P
    return P.KIND_BEAR_1H_SHORT


_ENTRY = re.compile(
    r'\{\s*key:\s*"([a-z0-9_]+)",\s*name:\s*"([^"]+)",\s*match:\s*"([^"]+)"'
    r'(?:,\s*scan:\s*"([^"]+)")?(?:,\s*okKey:\s*"([^"]+)")?'
    r'(?:,\s*retired:\s*(?:true|false))?\s*\}',
    re.S)


def _channels(src=None):
    src = _read(FLOW_JS) if src is None else src
    if "var CHANNELS" not in src:
        return []
    head = src.index("var CHANNELS")
    tail = src.index("];", head)
    out = []
    for m in _ENTRY.finditer(src[head:tail]):
        out.append({"key": m.group(1), "name": m.group(2), "match": m.group(3),
                    "scan": m.group(4), "okKey": m.group(5) or "ok"})
    return out


def _tower_keys(leaves):
    return [str(l.get("tower") or "") for l in leaves
            if str(l.get("tower") or "") not in ("", "—")]


def _sync_gaps(channels_src, json_leaves):
    gaps = []
    chs = _channels(channels_src)
    if not chs:
        return ["没从 account_flow.js 解析到 CHANNELS（正则或格式变了）"]
    keys = [c["key"] for c in chs]
    for dup in sorted({k for k in keys if keys.count(k) > 1}):
        gaps.append("注册表键重复：%r" % dup)
    for c in chs:
        if not c["match"] or c["match"] not in c["name"]:
            gaps.append("%s：match %r 不在通道名 %r 里，决策流永远命中 0"
                        % (c["key"], c["match"], c["name"]))
    for i, a in enumerate(chs):
        for b in chs[i + 1:]:
            if a["match"] == b["match"]:
                gaps.append("%s 与 %s 用了同一个 match %r" % (a["key"], b["key"], a["match"]))
            elif a["match"] in b["match"] or b["match"] in a["match"]:
                gaps.append("%s 的 match %r 与 %s 的 %r 互相包含（会串味）"
                            % (a["key"], a["match"], b["key"], b["match"]))
    towers = _tower_keys(json_leaves)
    for k in keys:
        if k not in towers:
            gaps.append("注册表有 %r，但策略树里没有一条 tower=%r 的决策点" % (k, k))
    for t in towers:
        if t not in keys:
            gaps.append("策略树有 tower=%r 的决策点，但注册表里没有这一格" % t)
    for l in json_leaves:
        if str(l.get("tower") or "") in ("", "—"):
            continue
        miss = [f for f in LEAF_FIELDS if not l.get(f)]
        if miss:
            gaps.append("%s 的决策点条目缺字段 %r" % (l.get("alias"), miss))
    return gaps


def test_registry_has_the_new_strategy():
    kind = _kind()
    by = {c["key"]: c for c in _channels()}
    assert CH_KEY in by, ("账户流场注册表里没有 %r。现有：%r" % (CH_KEY, sorted(by)))
    c = by[CH_KEY]
    assert c["name"] == kind, ("name 必须等于生产 kind：%r vs %r" % (c["name"], kind))
    assert c["scan"] and c["scan"] in kind, c
    assert c["match"] in c["name"], c


def test_match_strings_are_mutually_exclusive():
    chs = _channels()
    bad = []
    for i, a in enumerate(chs):
        for b in chs[i + 1:]:
            if a["match"] == b["match"]:
                bad.append((a["key"], b["key"], a["match"]))
            elif a["match"] in b["match"] or b["match"] in a["match"]:
                bad.append((a["key"], a["match"], b["key"], b["match"]))
    assert not bad, "这些通道的 match 会串味：%r" % (bad,)


def test_scan_keys_are_mutually_exclusive():
    chs = _channels()
    bad = []
    for i, a in enumerate(chs):
        for b in chs[i + 1:]:
            sa, sb = str(a["scan"] or ""), str(b["scan"] or "")
            if not sa or not sb:
                continue
            if sa == sb or sa in sb or sb in sa:
                bad.append((a["key"], sa, b["key"], sb))
    assert not bad, "这些通道的 scan 会互相覆盖统计：%r" % (bad,)


def test_ok_key_really_exists_in_the_producer():
    by = {c["key"]: c for c in _channels()}
    assert by[CH_KEY]["okKey"] == CH_OK_KEY, by[CH_KEY]
    js = _read(FLOW_JS)
    assert '(ch.okKey || "ok")' in js
    ps = _read(PLAN_SRC)
    assert '"%s:扫描总数" % kk' in ps, (
        "plan_source 里找不到 <kind>:扫描总数 这条统计键（_bear_1h_short_plans）")


def test_leaf_entry_in_json_is_complete():
    raw = {str(l.get("alias")): l for l in _json_raw()["leaves"]}
    assert CH_ALIAS in raw, "strategy_doc_more.json 的 leaves 里没有 %r" % CH_ALIAS
    leaf = raw[CH_ALIAS]
    for f in LEAF_FIELDS:
        assert leaf.get(f), "%s 缺字段 %r：%r" % (CH_ALIAS, f, leaf)
    assert leaf["tower"] == CH_KEY, (leaf["tower"], CH_KEY)


def test_leaf_points_at_a_real_strategy_body():
    raw = {str(l.get("alias")): l for l in _json_raw()["leaves"]}[CH_ALIAS]
    ids = {s["id"] for s in S.STRATEGIES}
    aliases = {s["alias"] for s in S.STRATEGIES}
    assert raw["detail"] in ids, raw["detail"]
    assert raw["parent"] in aliases, raw["parent"]
    assert CH_ALIAS in aliases


def test_tower_and_registry_agree_in_both_directions():
    gaps = _sync_gaps(_read(FLOW_JS), _json_raw()["leaves"])
    assert gaps == [], ("Web 端同步缺口：\n  - " + "\n  - ".join(gaps))
    keys = [c["key"] for c in _channels()]
    towers = _tower_keys(S.LEAVES)
    assert sorted(keys) == sorted(towers), (
        sorted(set(keys) - set(towers)), sorted(set(towers) - set(keys)))


def test_page_render_puts_it_in_the_tower_slot():
    from flask import Flask, request
    tpl = os.path.join(ROOT, "ai_trader", "web", "templates")
    app = Flask(__name__, template_folder=tpl)
    app.jinja_env.globals["url_for"] = lambda ep, **kw: "/" + str(ep)
    with app.test_request_context("/admin/strategy"):
        html = app.jinja_env.get_template("dash_strategy.html").render(
            request=request, **S.build_context())
    assert "塔位 %s" % CH_KEY in html, "渲染出来的页面里没有「塔位 %s」" % CH_KEY
    assert 'data-alias="%s"' % CH_ALIAS in html
    n_tower = len(_tower_keys(S.LEAVES))
    n_other = len(S.LEAVES) - n_tower
    assert "策略塔 %d 格" % n_tower in html
    assert "加上不进塔的 %d 条执行链" % n_other in html
    assert "策略树（%d 个决策点" % len(S.LEAVES) in html


def test_removing_the_registry_entry_reports_a_gap():
    src = _read(FLOW_JS)
    leaves = _json_raw()["leaves"]
    assert _sync_gaps(src, leaves) == []
    mutated = re.sub(r'\{\s*key:\s*"bear_1h_short".*?\}\s*,?', "", src,
                     count=1, flags=re.S)
    assert len(_channels(mutated)) == len(_channels(src)) - 1, "变异没生效"
    gaps = _sync_gaps(mutated, leaves)
    assert any(CH_KEY in g for g in gaps), gaps


def test_removing_the_leaf_entry_reports_a_gap():
    src = _read(FLOW_JS)
    leaves = [l for l in _json_raw()["leaves"] if l["alias"] != CH_ALIAS]
    gaps = _sync_gaps(src, leaves)
    assert any(CH_KEY in g for g in gaps), gaps


def test_removing_a_required_field_reports_a_gap():
    src = _read(FLOW_JS)
    leaves = [dict(l) for l in _json_raw()["leaves"]]
    for l in leaves:
        if l["alias"] == CH_ALIAS:
            l["dir"] = ""
    gaps = _sync_gaps(src, leaves)
    assert any("缺字段" in g for g in gaps), gaps


def test_each_kind_text_hits_exactly_one_channel():
    chs = _channels()
    assert len(chs) >= 13, ("注册表只有 %d 格" % len(chs))

    def hits(text):
        return [c["key"] for c in chs if c["match"] in text]

    for c in chs:
        got = hits(c["name"])
        assert got == [c["key"]], (c["name"], got)
    kind = _kind()
    got = hits(kind + " 挂单待成交 pending ")
    assert got == [CH_KEY], (kind, got)


def test_param_table_matches_production_params():
    from ai_trader.trading import bear_1h_short as B
    p = B.production_params()
    rows = {r[1]: r[2] for r in S.BEAR_1H_SHORT_ROWS}
    checks = [
        ("ema_trend_a / ema_trend_b / ema_slow",
         "%d / %d / %d" % (p.ema_trend_a, p.ema_trend_b, p.ema_slow)),
        ("bg_no_cross_bars", str(p.bg_no_cross_bars)),
        ("touch_tau_pct", "%g" % p.touch_tau_pct),
        ("rebound_min_pct", "%.1f" % p.rebound_min_pct),
        ("gate_tf_ms / gate_zigzag_th", "%g%%" % (p.gate_zigzag_th * 100.0)),
        ("gate_struct / gate_th_w", p.gate_struct),
        ("gate_struct / gate_th_w", "%g%%" % (p.gate_th_w * 100.0)),
        ("gate_dd_max_pct", "%g%%" % p.gate_dd_max_pct),
        ("exit_tf_ms / exit_vol_window / exit_vol_rank", str(p.exit_vol_window)),
        ("cost_pct", "%.2f" % p.cost_pct),
        ("direction", p.direction),
    ]
    for key, want in checks:
        assert key in rows, key
        assert want in rows[key], (key, want, rows[key])


def test_param_aliases_and_links_are_resolvable():
    g = S.build_graph()
    deps = g["links"][CH_ALIAS]
    for group in ("gates", "params", "backgrounds", "signals"):
        assert deps.get(group), (CH_ALIAS, group)
        for d in deps[group]:
            assert d in g["nodes"], (CH_ALIAS, group, d)
    assert "S-BEAR1H" in {s["alias"] for s in S.STRATEGIES}
    assert any(s["id"] == "bear_1h_short" for s in S.STRATEGIES)

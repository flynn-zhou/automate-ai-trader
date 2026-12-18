# -*- coding: utf-8 -*-
"""「新策略上线，Web 端必须同步哪几处」的守门测试（2026-12-15）。

★ 为什么要有这一份：`15m回调通道多`（2026-12-14 上线）把「参数表 / 代码 /
  守门测试」三面都齐了，**Web 端漏了两处**：

  1. `static/account_flow.js` 的 `CHANNELS` 里没有它 —— 账户流场（生产观测面）
     按 `match` 分组决策流、按 `scan` 取扫描统计，两处都取不到 →
     它的成交**没有归属格**，运维看不见这条策略在跑；
  2. 策略树页面上还写着「未接线」—— 页面在说假话（产单侧 12-14 就接上了）。

  两者的共同点：**漏了不报错**。不报错的东西只能靠断言守。

★ 这里钉五类事：
  1. 注册表：CHANNELS 里有这一条，name/scan 与生产 kind 对得上，okKey 真存在；
  2. 串味：所有 match 两两**互不包含**（集合 include 真算，不是看注释）；
  3. 决策点：strategy_doc_more.json 的条目存在且字段齐全，并与 CHANNELS 的
     key 双向一一对应（塔位 ↔ 决策点）；
  4. 渲染：Flask 真渲染一遍，它必须出现在**塔位**那一栏里（不是「其它执行链」）；
  5. 反证：把注册表 / JSON 里那一条删掉时，同一段检查必须报出缺口 ——
     证明断言真的会红，而不是恰好绿。

★ 检查一律读**磁盘上的文件**（外加只读 import 策略树模块），不跑 node、不起服务，
  所以 CI 里裸跑即可。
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

#: 本轮的被守护对象（下一条新策略照抄这个形状，把三行改成自己的）。
CH_KEY = "chan_pb"          #: account_flow.js 的 CHANNELS[].key = 塔位 key
CH_ALIAS = "S-CHANPB"       #: 策略树里的节点别名
CH_OK_KEY = "扫描总数"       #: 它的「形态成立」记在哪个统计键后缀里

#: 一条决策点必须齐的字段（照 strategy_doc_more.json 的 leaves 形状）。
LEAF_FIELDS = ("alias", "name", "tower", "parent", "detail", "dir", "note")


def _read(path):
    with io.open(path, encoding="utf-8") as fh:
        return fh.read()


def _json_raw():
    with io.open(MORE_JSON, encoding="utf-8") as fh:
        return json.load(fh)


def _kind():
    """生产 kind 的**唯一来源**（不在这里写死字符串）。"""
    from ai_trader.trading import pending_plan as P
    return P.KIND_CHAN_PB


#: CHANNELS 的一条：`{ key: "...", name: "...", match: "...", scan: "...", okKey?: "..." }`
#: ★ 用 re.S：条目可以跨行（新策略那条就是两行），格式一改这里会先炸。
_ENTRY = re.compile(
    r'\{\s*key:\s*"([a-z0-9_]+)",\s*name:\s*"([^"]+)",\s*match:\s*"([^"]+)"'
    r'(?:,\s*scan:\s*"([^"]+)")?(?:,\s*okKey:\s*"([^"]+)")?'
    r'(?:,\s*retired:\s*(?:true|false))?\s*\}',
    re.S)


def _channels(src=None):
    """从 account_flow.js 的 CHANNELS 数组里解析出通道清单。

    ★ 只解析数组区段（`var CHANNELS` 到第一个 `];`）：文件别处的正则/注释里
      也出现 key: 字样的话，全文件匹配会把它算进来。
    """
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
    """决策点里「进塔」的那些的 tower 值（`—` = 不进塔）。"""
    return [str(l.get("tower") or "") for l in leaves
            if str(l.get("tower") or "") not in ("", "—")]


def _sync_gaps(channels_src, json_leaves):
    """Web 端同步缺口的**唯一判据**。空清单 = 这一面齐了。

    ★ 为什么抽成纯函数：反证要用**同一段逻辑**跑变异体。断言写一份、反证另写
      一份的话，两边会分叉 —— 最后「删掉也不红」可以一直没人发现。
    """
    gaps = []
    chs = _channels(channels_src)
    if not chs:
        return ["没从 account_flow.js 解析到 CHANNELS（正则或格式变了）"]
    keys = [c["key"] for c in chs]
    for dup in sorted({k for k in keys if keys.count(k) > 1}):
        gaps.append("注册表键重复：%r" % dup)

    # 1) match 必须能命中自己那一格。命中不了 = 塔上永远空转，
    #    而「空转」与「没信号」在观测面上同形（本项目最贵的一类静默失效）。
    for c in chs:
        if not c["match"] or c["match"] not in c["name"]:
            gaps.append("%s：match %r 不在通道名 %r 里，决策流永远命中 0"
                        % (c["key"], c["match"], c["name"]))

    # 2) 串味检查（本文件 :49 那条纪律的可执行版）：两两互不包含。
    for i, a in enumerate(chs):
        for b in chs[i + 1:]:
            if a["match"] == b["match"]:
                gaps.append("%s 与 %s 用了同一个 match %r"
                            % (a["key"], b["key"], a["match"]))
            elif a["match"] in b["match"] or b["match"] in a["match"]:
                gaps.append("%s 的 match %r 与 %s 的 %r 互相包含（会串味）"
                            % (a["key"], a["match"], b["key"], b["match"]))

    # 3) 塔位 ↔ 决策点双向对齐（缺一边就是「塔上有一格、策略树里没有」）。
    towers = _tower_keys(json_leaves)
    for k in keys:
        if k not in towers:
            gaps.append("注册表有 %r，但策略树里没有一条 tower=%r 的决策点" % (k, k))
    for t in towers:
        if t not in keys:
            gaps.append("策略树有 tower=%r 的决策点，但注册表里没有这一格" % t)

    # 4) 决策点字段必须齐（字段缺一半的条目在页面上就是空一行）。
    for l in json_leaves:
        if str(l.get("tower") or "") in ("", "—"):
            continue
        miss = [f for f in LEAF_FIELDS if not l.get(f)]
        if miss:
            gaps.append("%s 的决策点条目缺字段 %r" % (l.get("alias"), miss))
    return gaps


# ==================================================================== #
# 1 · 注册表：新策略在场，且与生产 kind 对得上
# ==================================================================== #

def test_registry_has_the_new_strategy():
    """账户流场塔上必须有这一格，且名字/统计前缀能命中生产 kind。

    ★ 三处都不许写死：
      · `name` 是「在管 N 单」的取值键（`liveCount()` 按服务端的变体名取，
        变体名就是 kind），写错一个字 → 那一格永远显示「无在管」；
      · `scan` 是扫描统计的键前缀（`<kind>:...`），写错 → 永远取不到统计；
      · `match` 是决策流的分组串，写错 → 成交落进「未分类」。
    """
    kind = _kind()
    by = {c["key"]: c for c in _channels()}
    assert CH_KEY in by, ("账户流场注册表里没有 %r —— 这条策略的成交在塔上"
                          "没有归属格（观测面上看不见它在跑）。现有：%r"
                          % (CH_KEY, sorted(by)))
    c = by[CH_KEY]
    assert c["name"] == kind, ("name 必须等于生产 kind（变体名就是 kind）：%r vs %r"
                               % (c["name"], kind))
    assert c["scan"], "%s 没有 scan：扫描统计会一个都取不到" % CH_KEY
    assert c["scan"] in kind, ("scan %r 不是 kind %r 的前缀/子串："
                               "统计键永远匹配不上" % (c["scan"], kind))
    assert c["match"] in c["name"], ("match %r 不在名字里：决策流分组永远命中 0"
                                     % c["match"])


def test_match_strings_are_mutually_exclusive():
    """★ 串味判据：12 条 match **两两互不包含**（集合 include 真算）。

    `match` 是「包含匹配」（`bucketize()` 用 indexOf）—— 一旦 A 的串是 B 的串
    的子串，B 的成交会同时落进 A 那格，两格的读数都不再是它自己。
    本文件 :49 的注释就是这么解释「15m反包K」与「反包K」为什么不冲突的；
    这条测试把那个说法变成可执行的检查（注释会过期，断言不会）。
    """
    chs = _channels()
    assert len(chs) >= 2, chs
    bad = []
    for i, a in enumerate(chs):
        for b in chs[i + 1:]:
            if a["match"] == b["match"]:
                bad.append((a["key"], b["key"], "同一个 match：%r" % a["match"]))
            elif a["match"] in b["match"] or b["match"] in a["match"]:
                bad.append((a["key"], a["match"], b["key"], b["match"]))
    assert not bad, ("这些通道的 match 会串味（互相包含）：%r" % (bad,))


def test_scan_keys_are_mutually_exclusive():
    """scan 同样不许互相包含：统计键是 `startswith` 语义。

    ★ 与 match 分开测：两者**故意**可以不同形（区间反包延续的 match 是
      「反包延续」、scan 是「反包tag」），所以不能合成一条判据。
    """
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
    """「形态成立」那个数必须真有人写：`.ft-ok` 不许永远是 `--`。

    ★ 15m回调通道多 不走 `detect_all`，所以没有 `:ok` 键，它记在
      `<kind>:扫描总数`。okKey 是**声明**，这里再对一次生产者真写过这个键。
    """
    by = {c["key"]: c for c in _channels()}
    assert by[CH_KEY]["okKey"] == CH_OK_KEY, by[CH_KEY]
    js = _read(FLOW_JS)
    assert '(ch.okKey || "ok")' in js, (
        "scanOk 没读 okKey —— okKey 就成了一句装饰品")
    ps = _read(PLAN_SRC)
    assert '"%s:扫描总数" % CH.KIND' in ps, (
        "plan_source 里找不到 `<kind>:扫描总数` 这条统计键："
        "okKey 指向的键没人写的话，塔上那一格永远显示「不知道」")


# ==================================================================== #
# 2 · 决策点：JSON 里有条目、字段齐全、与注册表 key 对得上
# ==================================================================== #

def test_leaf_entry_in_json_is_complete():
    """决策点必须住在 strategy_doc_more.json 的 `leaves` 里，且字段齐。

    ★ 为什么在 JSON 而不在 .py 里追加：JSON 的 `leaves` 是「决策点清单」的
      唯一资源（其它 14 条都在那儿）。只在 .py 里 append，会让「叶子在不在
      JSON」这个问题有两套答案，下一个人加策略就得记住两个地方。
    """
    raw = {str(l.get("alias")): l for l in _json_raw()["leaves"]}
    assert CH_ALIAS in raw, ("strategy_doc_more.json 的 leaves 里没有 %r："
                             "策略树塔位表会空一行" % CH_ALIAS)
    leaf = raw[CH_ALIAS]
    for f in LEAF_FIELDS:
        assert leaf.get(f), ("%s 的决策点条目缺字段 %r：%r" % (CH_ALIAS, f, leaf))
    assert leaf["tower"] == CH_KEY, (
        "tower 必须是注册表里的 key（不是显示名）：%r vs %r"
        % (leaf["tower"], CH_KEY))


def test_leaf_points_at_a_real_strategy_body():
    """决策点的 `detail` / `parent` 必须指向真实存在的正文，否则「看判据」是死链。

    ★ 正文（sections）**故意不搬进 JSON**：它的参数表由 `CHAN_PB_ROWS` 派生，
      搬进 JSON 就得在 JSON 里再存一份值 = 第二份真源（见 strategy_doc.py 的
      注释）。所以这里要求的是「决策点在 JSON、正文在 .py」，两头都要在。
    """
    raw = {str(l.get("alias")): l for l in _json_raw()["leaves"]}[CH_ALIAS]
    ids = {s["id"] for s in S.STRATEGIES}
    aliases = {s["alias"] for s in S.STRATEGIES}
    assert raw["detail"] in ids, ("detail %r 不是任何一条正文的 id：%r"
                                  % (raw["detail"], sorted(ids)))
    assert raw["parent"] in aliases, ("parent %r 不是任何一条正文的别名：%r"
                                      % (raw["parent"], sorted(aliases)))
    assert CH_ALIAS in aliases, "策略正文里没有 %r —— 塔位点了没有判据可看" % CH_ALIAS


def test_tower_and_registry_agree_in_both_directions():
    """塔位 ↔ 决策点必须双向一一对应，且缺口清单为空。

    ★ 单向检查会漏两件事：注册表多一格（塔上一格永远空转）、
      决策点多一格（策略树里有个格子在观测面上不存在）。
    """
    gaps = _sync_gaps(_read(FLOW_JS), _json_raw()["leaves"])
    assert gaps == [], ("Web 端同步缺口：\n  - " + "\n  - ".join(gaps))
    keys = [c["key"] for c in _channels()]
    towers = _tower_keys(S.LEAVES)
    assert sorted(keys) == sorted(towers), (
        "注册表与决策点集合不一致：注册表多 %r / 决策点多 %r"
        % (sorted(set(keys) - set(towers)), sorted(set(towers) - set(keys))))


# ==================================================================== #
# 3 · 渲染：真渲染一遍，它必须出现在「塔位」那一栏
# ==================================================================== #

def test_page_render_puts_it_in_the_tower_slot():
    """Flask 真渲染：S-CHANPB 必须带 `塔位 chan_pb` 出现在塔位栏里。

    ★ 只断言 `data-alias="S-CHANPB"` 是不够的 —— 它原来就在「其它执行链」
      那一栏里，所以那条断言**改之前也是绿的**。要卡的是它属于哪一栏：
      模板给塔位叶子写的 title 是 `别名 · 塔位 <key>`，不进塔的没有这一段。
    """
    from flask import Flask, request
    tpl = os.path.join(ROOT, "ai_trader", "web", "templates")
    app = Flask(__name__, template_folder=tpl)
    app.jinja_env.globals["url_for"] = lambda ep, **kw: "/" + str(ep)
    with app.test_request_context("/admin/strategy"):
        html = app.jinja_env.get_template("dash_strategy.html").render(
            request=request, **S.build_context())
    assert "塔位 %s" % CH_KEY in html, (
        "渲染出来的页面里没有「塔位 %s」：它没进塔位栏" % CH_KEY)
    assert 'data-alias="%s"' % CH_ALIAS in html
    n_tower = len(_tower_keys(S.LEAVES))
    n_other = len(S.LEAVES) - n_tower
    assert "策略塔 %d 格" % n_tower in html, (
        "页面上的塔位格数不是现算的（或对不上 %d 格）" % n_tower)
    assert "加上不进塔的 %d 条执行链" % n_other in html, n_other
    assert "策略树（%d 个决策点" % len(S.LEAVES) in html


# ==================================================================== #
# 4 · 反证：把这一条删掉，同一段检查必须红
# ==================================================================== #

def test_removing_the_registry_entry_reports_a_gap():
    """★★ 反证 1：从 CHANNELS 里抹掉这一条 → `_sync_gaps()` 必须报出来。

    ★ 这条测的不是「函数能返回字符串」，而是**断言的分辨力**：如果删掉注册表
      条目以后所有检查还都是绿的，那前面那些 assert 只是恰好成立，
      下一次漏同步照样没人知道。
    """
    src = _read(FLOW_JS)
    leaves = _json_raw()["leaves"]
    assert _sync_gaps(src, leaves) == []        # 现状：没有缺口

    mutated = re.sub(r'\{\s*key:\s*"chan_pb".*?\}\s*,?', "", src,
                     count=1, flags=re.S)
    assert len(_channels(mutated)) == len(_channels(src)) - 1, (
        "变异没生效：没能从 CHANNELS 里删掉这一条")
    gaps = _sync_gaps(mutated, leaves)
    assert any(CH_KEY in g for g in gaps), (
        "把注册表条目删掉了，缺口清单却是空的 —— 这些断言抓不住漏同步：%r"
        % (gaps,))


def test_removing_the_leaf_entry_reports_a_gap():
    """★★ 反证 2：从 JSON 的 leaves 里抹掉决策点 → 缺口清单必须报出来。

    ★ 与反证 1 分开：一个守「注册表漏了」，一个守「决策点漏了」。
      只做一个方向，另一侧的漏项仍然是静默的。
    """
    src = _read(FLOW_JS)
    leaves = [l for l in _json_raw()["leaves"] if l["alias"] != CH_ALIAS]
    gaps = _sync_gaps(src, leaves)
    assert any(CH_KEY in g for g in gaps), (
        "注册表有这一格、决策点里没有，缺口清单却是空的：%r" % (gaps,))


def test_removing_a_required_field_reports_a_gap():
    """★★ 反证 3：条目还在但字段被清空 → 必须报「缺字段」。

    ★ 只检查「条目存在」不够：一条 `{"alias": "S-CHANPB"}` 也能通过存在性断言，
      而在页面上就是空一行（没有名字 / 没有方向 / 点不到判据）。
    """
    src = _read(FLOW_JS)
    leaves = [dict(l) for l in _json_raw()["leaves"]]
    for l in leaves:
        if l["alias"] == CH_ALIAS:
            l["dir"] = ""
    gaps = _sync_gaps(src, leaves)
    assert any("缺字段" in g for g in gaps), gaps

def test_each_kind_text_hits_exactly_one_channel():
    """★ 串味的**正面**证明：拿每条通道自己的形态名当决策流文本，
    命中的通道必须正好一个（就是它自己）。

    ★ 与「两两不包含」不是重复：那一条是证明**手段**，这一条是钉子要保住的
      **行为**。将来有人把某条 match 改成 "通道"（这个词同时出现在三条策略的
      文本里），两两包含检查有可能因为对方也被一起改而不报，而这一条必红。
    """
    chs = _channels()
    assert len(chs) >= 12, ("注册表只有 %d 格：新策略大概率又漏了" % len(chs))

    def hits(text):
        return [c["key"] for c in chs if c["match"] in text]

    for c in chs:
        got = hits(c["name"])
        assert got == [c["key"]], (
            "形态名 %r 同时命中 %r —— 那一格的成交会串到别的格子"
            % (c["name"], got))

    # 真实决策流文本：signal + reason 拼起来，形态名通常就是 kind 全串。
    kind = _kind()
    got = hits(kind + " 挂单待成交 pending ")
    assert got == [CH_KEY], (
        "真实决策流文本（%r…）命中了 %r，必须正好是 %r" % (kind, got, CH_KEY))
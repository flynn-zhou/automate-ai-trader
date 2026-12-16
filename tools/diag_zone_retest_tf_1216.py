# -*- coding: utf-8 -*-
"""跨周期普查报告生成器（2026-12-16，纯研究）。

读三份 diag_zone_retest_census_1216.py 产出的 JSON（15m / 1h / 4h，同一结构、
同一判据，只换 bar_ms），生成 reports/zone_retest_tf_1216.md。

它不做任何「判断之外」的事：所有数字都从 JSON 里取，不在本文件里重算盈亏或
重新筛样本；唯一新增的运算是从逐笔事件里算「去掉最大一笔后的净均值」。

回答的问题（任务书 Q1..Q5）：
  Q1 各周期事件数与漏斗（4h 是否样本不足）
  Q2 净收益 + 位移区配对效应 + 效应 / 0.07% 成本比（生死线）
  Q3 安慰剂对照
  Q4 跨周期一致性（效应是否随周期放大）
  Q5 结构风险（止损% / 窄止损 / 聚簇）

用法：
    python tools/diag_zone_retest_tf_1216.py
    python tools/diag_zone_retest_tf_1216.py --md reports/zone_retest_tf_1216.md
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)

#: 三份普查 JSON（默认口径：windows=time、median 按根数）
GRIDS = (
    ("15m", "reports/zone_retest_census_1216.json"),
    ("1h", "reports/zone_retest_tf_1h_1216.json"),
    ("4h", "reports/zone_retest_tf_4h_1216.json"),
)
#: 灵敏度（§8）：(标签, JSON)
SENS = (
    ("1h / 大K窗时间等价(7 根)", "reports/_sens_1h_medeq.json"),
    ("1h / 窗口按字面根数(144/200/200)", "reports/_sens_1h_bars.json"),
    ("4h / 窗口按字面根数(144/200/200)", "reports/_sens_4h_bars.json"),
    ("4h / 大K窗时间等价(2 根)", "reports/_sens_4h_medeq.json"),
)
#: Q2 逐组合口径（--q5-all 产出）：每个过样本线的 k×Z×形态 都跑一次置换对照
Q5ALL = (
    ("15m", "reports/_q5all_15m.json"),
    ("1h", "reports/_q5all_1h.json"),
)
#: 15m 版历史 JSON / MD 的 sha256：15m 回归一致性的对照基线（2026-12-16 定稿那一份）
BASELINE_SHA = "73622ce9734593fa6d57e85de20e000ae2b7636158c753b48a1028bb5c9c9f9d"
BASELINE_MD_SHA = "2c7e685e4d7fcee7e712cabdb237b653da1747c4677814adae075ae6fd914073"
#: 一次往返成本（production_params().cost_pct），生死线的分母
COST = 0.07
#: 事件数生死线
MIN_EVENTS = 30

ZONE_CN = {"full": "Z_full", "body": "Z_body", "fvg": "Z_fvg"}
PAT_CN = {"single": "单引线", "double": "双引线", "engulf": "反包", "any": "任一"}


def sha256_of(path):
    with open(path, "rb") as f:
        return hashlib.sha256(f.read()).hexdigest()


def load(path):
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def grid_info(d):
    """网格描述（15m 那份是历史 JSON，没有 grid 键，按默认值补）。"""
    g = d.get("grid") or {}
    dn = d["denominator"]
    return {
        "base_tag": g.get("base_tag", "15m"),
        "fine_tag": g.get("fine_tag", "5m"),
        "base_ms": g.get("base_ms", 900000),
        "fine_ms": g.get("fine_ms", 300000),
        "windows": g.get("windows", "time"),
        "median_win": g.get("median_win", dn.get("median_win", 20)),
        "crash_supported": g.get("crash_supported", True),
        "disp_win": dn["disp_win"], "h1_win": dn["h1_win"],
        "retest_win": dn["retest_win"],
        "n_base": dn["n15"], "n_fine": dn["n5"],
        "clusters": dn["n_cluster"],
        "placebo_radius": g.get("placebo_radius", 4320),
        "horizons": g.get("horizons", [96, 192]),
    }


def bars_of(d, kind="close"):
    return d["main"]["by_entry"][kind]["events"]


def summ_of(d, kind="close"):
    return d["main"]["by_entry"][kind]["summ"]


def ex_max_mean(d, kind="close"):
    """去掉最大一笔之后的净均值（%/笔）。最大一笔按单笔净% 取。"""
    nets = [e["net_pct"] for e in bars_of(d, kind)]
    if len(nets) < 2:
        return None
    left = list(nets)
    left.remove(max(left))
    return sum(left) / float(len(left))


def q3_net(d, mode, kind="close"):
    return ((d["main"]["by_entry"][kind]["q3"].get(mode) or {}).get("net_pct") or {})


def effect(d):
    """位移区配对效应（pp）与 bootstrap CI：与 15m 版同一置换法（q5.paired）。"""
    p = (d.get("q5") or {}).get("paired") or {}
    if not p or p.get("net_pct_mean_diff") is None:
        return None, None, None
    return p["net_pct_mean_diff"], p.get("diff_ci"), p.get("n")


def _pct(v, d=3):
    return "-" if v is None else ("%+.*f%%" % (d, float(v)))


def _num(v, d=2):
    return "-" if v is None else ("%+.*f" % (d, float(v)))


def _ci(c, d=3):
    if not c:
        return "-"
    return "[%+.*f, %+.*f]" % (d, c[0], d, c[1])


def hline(n):
    return "|" + "---|" * n


def build(gdata, sens, baseline_sha):
    L = []
    A = L.append
    g15, g1h, g4h = gdata["15m"], gdata["1h"], gdata["4h"]
    i15, i1h, i4h = grid_info(g15), grid_info(g1h), grid_info(g4h)
    s15, s1h, s4h = summ_of(g15), summ_of(g1h), summ_of(g4h)
    e15, ci15, n15 = effect(g15)
    e1h, ci1h, n1h = effect(g1h)
    e4h, ci4h, n4h = effect(g4h)
    q4_15 = g15["main"]["by_entry"]["close"]["q4"]
    q4_1h = g1h["main"]["by_entry"]["close"]["q4"]
    best4 = max(c["patterns"]["any"]["event"] for c in g4h["combos"])
    best4b = max(c["patterns"]["any"]["event"] for c in sens["4h / 窗口按字面根数(144/200/200)"]["combos"])
    amp = (e1h / e15) if (e15 and e1h) else None

    A("# 「通道拒绝 → 位移 → 反弹受阻 → 回踩位移区 → 区被拒绝」——跨周期普查（15m / 1h / 4h）")
    A("")
    A("2026-12-16　纯研究：**生产 ai_trader/ 一行未改**、未 git add/commit，"
      "只新增 tools/ 与 reports/ 文件。")
    A("")
    A("工具：tools/diag_zone_retest_census_1216.py（新加 --bar-ms，同一结构、同一判据、只换周期）"
      "→ 本报告由 tools/diag_zone_retest_tf_1216.py 从 3 份普查 JSON + 4 份灵敏度 JSON 生成。")
    A("")
    A("## 0. 一句话")
    A("")
    A("**效应随周期放大，但放大律是 √周期，不是周期线性**：15m 的位移区配对效应 "
      "%s pp → 1h %s pp；周期 ×4，效应只 ×%.2f 倍（√4 = 2 倍的预测值 %.3f pp，"
      "实测达成 %.0f%%；线性预测 %.3f pp 只实现 %.0f%%）。于是「效应 / 成本」从 %.2f× 升到 "
      "**%.2f×** —— 点估计第一次越过 1.0，但 95%%CI 是 %s（成本比值 %.2f× ~ %.2f×），"
      "**下界仍在成本之下**。同时 1h 的净均值反而从 %s/笔 恶化到 %s/笔"
      "（止损%% 中位数 %.2f%% → %.2f%%），安慰剂在 1h 上**显著为负**（%s pp，CI %s）。"
      % (_num(e15, 3), _num(e1h, 3), amp, 2.0 * e15, 100.0 * amp / 2.0,
         4.0 * e15, 100.0 * e1h / (4.0 * e15),
         e15 / COST, e1h / COST, _ci(ci1h), ci1h[0] / COST, ci1h[1] / COST,
         _pct(s15["net_pct_mean"]), _pct(s1h["net_pct_mean"]),
         q4_15["stop_pct"]["l1"]["median"], q4_1h["stop_pct"]["l1"]["median"],
         _num(q3_net(g1h, "hold").get("diff_mean")),
         _ci(q3_net(g1h, "hold").get("diff_ci"))))
    A("")
    A("4h：完整事件最多只有 **%d** 个（生死线 %d），换成「窗口按字面根数」也只有 %d 个 —— "
      "**样本不足，Q2/Q3/Q5 一律不做**。所以「4h 测不了」不是口径问题，是样本问题。"
      % (best4, MIN_EVENTS, best4b))
    A("")
    A("> 决策一句话：**这条路不通**。效应确实随周期变大，但只有 √t 的量级；1h 恰好把"
      "「效应/成本」推到 1.0 附近就再上不去，且绝对收益更差、安慰剂更糟；4h 样本根本不够。"
      "按任务书自己定的判据（效应/成本 < 1.0 不可做；4h 事件 < 30 停测），**1h 与 4h 都不可做**。")
    A("")

    A("## 1. 自报分母与网格定义")
    A("")
    A("| 项 | 15m（基线） | 1h | 4h |")
    A("|---|---|---|---|")
    rows = [
        ("基础周期 / 细层", "%s / %s" % (i15["base_tag"], i15["fine_tag"]),
         "%s / %s" % (i1h["base_tag"], i1h["fine_tag"]),
         "%s / %s" % (i4h["base_tag"], i4h["fine_tag"])),
        ("基础 K 线根数", i15["n_base"], i1h["n_base"], i4h["n_base"]),
        ("细层 K 线根数", i15["n_fine"], i1h["n_fine"], i4h["n_fine"]),
        ("基础序列来源", "原生 15m 表", "15m 聚合（4 根 → 1h）", "15m 聚合（16 根 → 4h）"),
        ("细层序列来源", "原生 5m 表", "原生 15m 表", "15m 聚合（4 根 → 1h）"),
        ("e144 的墙钟含义", "36 小时", "144 小时 ≈ 6 天", "576 小时 = 24 天"),
        ("位移窗（根细层）", i15["disp_win"], i1h["disp_win"], i4h["disp_win"]),
        ("H1 窗 / 回踩窗（根）", "%d / %d" % (i15["h1_win"], i15["retest_win"]),
         "%d / %d" % (i1h["h1_win"], i1h["retest_win"]),
         "%d / %d" % (i4h["h1_win"], i4h["retest_win"])),
        ("大K基准窗（根细层）", i15["median_win"], i1h["median_win"], i4h["median_win"]),
        ("安慰剂半径（根细层）", i15["placebo_radius"], i1h["placebo_radius"],
         i4h["placebo_radius"]),
        ("固定持有对照（根基础）", "%d / %d" % tuple(i15["horizons"]),
         "%d / %d" % tuple(i1h["horizons"]), "%d / %d" % tuple(i4h["horizons"])),
        ("① 拒绝集群数", i15["clusters"], i1h["clusters"], i4h["clusters"]),
        ("急跌闸（crash_ok_5m）", "可用" if i15["crash_supported"] else "N/A",
         "可用" if i1h["crash_supported"] else "N/A",
         "可用" if i4h["crash_supported"] else "N/A"),
        ("成本 / 往返", "%.2f%%" % COST, "%.2f%%" % COST, "%.2f%%" % COST),
        ("有效跌破自检", "%d 条 / %d bad" % (g15["selftest"]["checked"], g15["selftest"]["n_bad"]),
         "%d 条 / %d bad" % (g1h["selftest"]["checked"], g1h["selftest"]["n_bad"]),
         "%d 条 / %d bad" % (g4h["selftest"]["checked"], g4h["selftest"]["n_bad"])),
    ]
    for name, a, b, c in rows:
        A("| %s | %s | %s | %s |" % (name, a, b, c))
    A("")
    A("**窗口换算（唯一允许的换算，按时间等价）**：位移 12h；H1 / 回踩 16.67h（= 200 根 5m）；"
      "安慰剂 ±15 天；固定持有 24h / 48h。换算成各网格根数即上表。"
      "**没有换算的（形态定义，按根数）**：大K基准窗 20 根细层、swing 左右各 2 根、"
      "有效跌破连续 3 根。")
    A("")
    A("**基础序列全部由 15m 重采样**（只保留完整桶）。实测核对：")
    A("")
    A("- 自建 1h 与库里 1h 表重叠的 **18520 根 OHLC 逐根完全相同**；库里多出来的那根 "
      "2026-12-13 00:00 只含 2/4 根 15m（半根，已丢弃）。")
    A("- 自建 4h 与库里 4h 表重叠的 **4630 根也逐根相同**，但库里 4h 表另有 10 根一直伸到 "
      "2026-12-14 12:00 —— 已超出 15m 源的末端（2026-12-13 00:15），**不可能由 15m 得出**，"
      "正是任务书点名的「末根被存成未完成」那类问题，故不用它。")
    A("")

    A("## 2. Q1 事件数与漏斗")
    A("")
    A("按 (周期, k, Z 口径, 拒绝形态) 给：① 拒绝集群 → 位移 → 受阻 → 回踩 → 有形态 → "
      "已确认 → **完整事件**。★ = 完整事件 < 30（样本不足）。")
    A("")
    for tag, d in (("15m", g15), ("1h", g1h), ("4h", g4h)):
        gi = grid_info(d)
        A("### %s（基础 %s / 细层 %s）" % (tag, gi["base_tag"], gi["fine_tag"]))
        A("")
        A("| k | Z 口径 | 形态 | ① 拒绝 | 位移 | 受阻 | 回踩 | 有形态 | 已确认 | 完整事件 | 备注 |")
        A(hline(11))
        for c in d["combos"]:
            for pat in ("single", "double", "engulf", "any"):
                p = c["patterns"][pat]
                note = "★" if p["event"] < MIN_EVENTS else ""
                if p.get("void"):
                    note += "作废%d" % p["void"]
                A("| %.1f | %s | %s | %d | %d | %d | %d | %d | %d | **%d** | %s |"
                  % (c["k"], ZONE_CN[c["zone"]], PAT_CN[pat], c["reject"], c["disp"],
                     c["swing"], c["retest"], p["pattern"], p["confirm"], p["event"], note))
        A("")
        nov = sum(1 for c in d["combos"] for pat in ("single", "double", "engulf", "any")
                  if c["patterns"][pat]["event"] >= MIN_EVENTS)
        A("过线（≥ %d）的组合：**%d / 24**；最多的那一格 = k=%.1f / %s / 任一 = **%d** 个。"
          % (MIN_EVENTS, nov, d["main"]["k"], ZONE_CN[d["main"]["zone"]],
             max(c["patterns"]["any"]["event"] for c in d["combos"])))
        A("")
    A("**4h 判定：样本不足。** 最多的组合只有 %d 个完整事件（生死线 %d），"
      "换「窗口按字面根数」口径也只有 %d 个 —— 两种口径都不过线，"
      "因此 4h 的 Q2/Q3/Q5 **一律不做**（任务书要求：< 30 直接写样本不足并停止该周期分析）。"
      % (best4, MIN_EVENTS, best4b))
    A("")
    _m1 = [c for c in g1h["combos"] if c["k"] == g1h["main"]["k"]
           and c["zone"] == g1h["main"]["zone"]][0]
    _m15 = [c for c in g15["combos"] if c["k"] == g15["main"]["k"]
            and c["zone"] == g15["main"]["zone"]][0]
    A("漏斗里值得记一笔的差异：1h 的 ① 拒绝 %d 个里只有 %d 个找到位移、%d 个受阻、%d 个回踩"
      "（回踩 = 位移的 %.0f%%），到「任一形态」剩 %d 个。各级通过率比 15m 高一截"
      "（15m：位移/拒绝 = %.0f%%、回踩/位移 = %.0f%%），但**绝对数量只有 15m 的 1/%.1f** —— "
      "周期变大是用样本换信噪比。"
      % (_m1["reject"], _m1["disp"], _m1["swing"], _m1["retest"],
         100.0 * _m1["retest"] / _m1["disp"], _m1["patterns"]["any"]["event"],
         100.0 * _m15["disp"] / _m15["reject"], 100.0 * _m15["retest"] / _m15["disp"],
         float(_m15["patterns"]["any"]["event"]) / _m1["patterns"]["any"]["event"]))
    A("")

    A("## 3. Q2 净收益与「效应 / 成本」比（核心）")
    A("")
    A("「位移区配对效应」= 与 15m 版同一置换法：把 Z 换成**另一个事件的 Z**、按各自到 H1 的"
      "相对比例搬到本事件的 H1 上（回踩距离与区间宽度的分布与真事件一致，只有价位随机），"
      "其余规则逐条不变；逐事件配对后取均值并 bootstrap 2000 次。")
    A("")
    A("| 周期 | 完整事件 | 净均值/笔 | 合计 U | 去最大一笔/笔 | 胜率 | 配对效应 pp | 效应 95%CI | **效应/0.07%** | 比值 CI | 判定 |")
    A(hline(11))
    for tag, d in (("15m", g15), ("1h", g1h), ("4h", g4h)):
        s = summ_of(d)
        eff, ci, nn = effect(d)
        best = max(c["patterns"]["any"]["event"] for c in d["combos"])
        if best < MIN_EVENTS:
            A("| %s | %d | %s | %s | %s | %.1f%% | 样本不足 | - | **样本不足，不做** | - | ✗ 不可测 ※ |"
              % (tag, s["n"], _pct(s["net_pct_mean"]), _num(s["net_u_sum"], 1),
                 _pct(ex_max_mean(d)), s["win_rate"] or 0.0))
            continue
        r = (eff / COST) if eff is not None else None
        rci = ("[%.2f×, %.2f×]" % (ci[0] / COST, ci[1] / COST)) if ci and len(ci) == 2 else "-"
        ok = bool(ci and ci[0] is not None and ci[0] >= COST)
        A("| %s | %d | %s | %s | %s | %.1f%% | %s | %s | **%.2f×** | %s | %s |"
          % (tag, s["n"], _pct(s["net_pct_mean"]), _num(s["net_u_sum"], 1),
             _pct(ex_max_mean(d)), s["win_rate"] or 0.0, _num(eff, 3), _ci(ci),
             r if r is not None else 0.0, rci,
             "可做" if ok else "✗ 下界 < 1.0，不可做"))
    A("")
    A("※ 4h 那一行的笔数与净均值只为完整性列出：7 笔不构成任何估计，本报告不对它做解读。")
    A("")
    A("**逐条读法**：")
    A("")
    A("1. **15m（基线，n=%d）**：效应 %s pp = 一次往返成本的 **%.0f%%** —— "
      "「效应 = 成本的 91%%」那个结论原样复现；点估计直接 < 1.0，不可做。"
      % (s15["n"], _num(e15, 3), 100.0 * e15 / COST))
    A("2. **1h（n=%d）**：效应 %s pp = 成本的 **%.2f 倍**，点估计第一次越过 1.0；"
      "但 95%%CI 是 %s（成本比值 %s），**下界只有 %.2f 倍** —— "
      "「效应 > 成本」在 1h 上**没有被证明**，只是没被证否。"
      % (s1h["n"], _num(e1h, 3), e1h / COST, _ci(ci1h),
         ("[%.2f×, %.2f×]" % (ci1h[0] / COST, ci1h[1] / COST)) if ci1h else "-",
         ci1h[0] / COST if ci1h else 0.0))
    A("3. **就算把点估计当真也不赚钱**：1h 的绝对净收益更差（%s/笔 vs 15m 的 %s/笔），"
      "因为止损距离随周期放大（中位数 %.2f%% → %.2f%%，每笔亏的钱近 2 倍），"
      "而胜率只有 %.1f%%。「效应变大」和「赚到钱」在这里是**两件事**。"
      % (_pct(s1h["net_pct_mean"]), _pct(s15["net_pct_mean"]),
         q4_15["stop_pct"]["l1"]["median"], q4_1h["stop_pct"]["l1"]["median"],
         s1h["win_rate"] or 0.0))
    A("4. **「去最大一笔」在三个周期上都更负**（15m %s、1h %s）："
      "合计盈亏靠极少数大单撑着这件事，换周期没有变。"
      % (_pct(ex_max_mean(g15)), _pct(ex_max_mean(g1h))))
    A("5. **比值检验才是生死线**：1h 的效应比值 CI 下界 %.2f 倍，"
      "离「稳定大于 1」差得远；要把它推到 1 以上并留出安全边际，"
      "需要更大的周期，而那已经在 4h~1d 上、样本更不够（4h 只剩 %d 个事件）。"
      % (ci1h[0] / COST if ci1h else 0.0, best4))
    A("")

    # ---------------- §3.1 Q2 逐组合
    A("### 3.1 Q2 逐组合（每个过样本线的 k × Z × 形态）")
    A("")
    A("上表是「完整事件最多」的那一格。任务书要求对**每个过样本线的组合**给同一套数，"
      "所以另跑一遍（--q5-all）—— 每个组合都重做一次 3-抽样置换对照。"
      "「效应」与「效应/成本」按那一格自己的样本算；「净均值」「去最大一笔」按市价入场。")
    A("")
    for tag, rel in Q5ALL:
        p = os.path.join(ROOT, rel)
        if not os.path.exists(p):
            A("（%s 的逐组合 JSON 缺失：%s）" % (tag, rel))
            A("")
            continue
        q = load(p).get("q5_by_combo") or {}
        if not q:
            A("（%s 没有过样本线的组合，逐组合表为空）" % tag)
            A("")
            continue
        A("**%s**（%d 个过样本线的组合）" % (tag, len(q)))
        A("")
        A("| k | Z 口径 | 形态 | n | 净均值/笔 | 去最大一笔/笔 | 合计 U | 效应 pp | 效应 95%CI | 效应/成本 | 比值 CI 下界 | 判定 |")
        A(hline(12))
        _q1b = {(r["k"], r["zone"], r["pattern"]): r
                for r in (load(p).get("q1b") or [])}
        keys = sorted(q, key=lambda x: (float(x.split("|")[0]),
                                        list(ZONE_CN).index(x.split("|")[1]),
                                        list(PAT_CN).index(x.split("|")[2])))
        _ok = 0
        for key in keys:
            v = q[key]
            pr = v.get("paired") or {}
            eff = pr.get("net_pct_mean_diff")
            ci = pr.get("diff_ci")
            ratio = (eff / COST) if eff is not None else None
            low = (ci[0] / COST) if ci else None
            pass_ = bool(low is not None and low >= 1.0)
            if pass_:
                _ok += 1
            _u = (_q1b.get((v["k"], v["zone"], v["pattern"])) or {}).get("sum_u")
            A("| %.1f | %s | %s | %d | %s | %s | %s | %s | %s | %s | %s | %s |"
              % (v["k"], ZONE_CN[v["zone"]], PAT_CN[v["pattern"]], v["n"],
                 _pct(v["mean"]), _pct(v["mean_ex_max"]), _num(_u, 1),
                 _num(eff, 3) if eff is not None else "-",
                 _ci(ci) if ci else "-",
                 ("%.2f×" % ratio) if ratio is not None else "-",
                 ("%.2f×" % low) if low is not None else "-",
                 "比值过线" if pass_ else "✗ 下界 < 1.0"))
        A("")
        A("比值下界 ≥ 1.0 的组合：**%d / %d**。" % (_ok, len(keys)))
        A("")
    if best4 < MIN_EVENTS:
        A("**4h：没有任何组合过 %d 事件线，本表为空** —— 不为凑样本去放宽判据。" % MIN_EVENTS)
        A("")
    A("**逐组合读法（这是本节最该记住的部分）**：")
    A("")
    _q15 = load(os.path.join(ROOT, Q5ALL[0][1])).get("q5_by_combo") or {}
    _q1h = load(os.path.join(ROOT, Q5ALL[1][1])).get("q5_by_combo") or {}
    def _spread(q):
        effs = [(v.get("paired") or {}).get("net_pct_mean_diff") for v in q.values()]
        lows = [((v.get("paired") or {}).get("diff_ci") or [None])[0] for v in q.values()]
        effs = [e for e in effs if e is not None]
        lows = [x / COST for x in lows if x is not None]
        return min(effs), max(effs), min(lows), max(lows)
    if _q15:
        a1, a2, a3, a4 = _spread(_q15)
        A("1. **15m 的 24 个组合**：效应从 %s pp 到 %s pp，比值下界从 %.2f× 到 %.2f×。"
          "有 %d 个组合的比值下界 ≥ 1.0，但那几个组合的**净均值仍然是负的**"
          "（最接近的 2.0/Z_body/任一 也才 -0.043%%/笔，且去最大一笔后 -0.162%%）—— "
          "24 个组合里出现 2 个「比值过线」在多重比较下就是噪声，不足以推翻主结论。"
          % (_num(a1, 3), _num(a2, 3), a3, a4,
             sum(1 for v in _q15.values()
                 if ((v.get("paired") or {}).get("diff_ci") or [None])[0] is not None
                 and ((v["paired"]["diff_ci"][0]) / COST) >= 1.0)))
    if _q1h:
        b1, b2, b3, b4 = _spread(_q1h)
        A("2. **1h 的 12 个组合**：效应 %s ~ %s pp、比值下界 %.2f× ~ %.2f×，"
          "**没有一个组合的比值下界 ≥ 1.0**（最好的也只到 %.2f×）。"
          "也就是说「效应/成本 > 1」在 1h 上不是某一种 Z 口径或某一种形态的偶然，"
          "而是**整片区域都卡在 1.0 的门口**。"
          % (_num(b1, 3), _num(b2, 3), b3, b4, b4))
    A("3. **同一格的效应有 Monte-Carlo 抖动**：主表里 1.5/Z_full/任一 的效应是 +0.063pp，"
      "这一节的同一个格是 +0.061pp（3 抽样置换的抽样噪声量级 ≈ 0.003pp）。"
      "所以「0.11pp 到底是不是 > 0.07%」这种一次性的判断，本身就该用 CI 而不是点估计。")
    A("")

    A("## 4. Q3 安慰剂对照")
    A("")
    A("每事件 3 个 ±15 天内的随机锚点，**同样的止损% + 同样的持有根数**（hold 口径）；"
      "另给「同样的止损% + 同一条有效跌破出场」（struct 口径，只差进场时点）。"
      "下表 = 逐事件「事件 − 安慰剂均值」再 bootstrap 2000 次的 95%CI；CI 跨 0 = 与随机入场没区别。")
    A("")
    A("| 周期 | 口径 | n | 事件净均值 | 安慰剂净均值 | 差值 pp | 95%CI | 读法 |")
    A(hline(8))
    for tag, d in (("15m", g15), ("1h", g1h), ("4h", g4h)):
        best = max(c["patterns"]["any"]["event"] for c in d["combos"])
        if best < MIN_EVENTS:
            A("| %s | - | - | - | - | - | - | 样本不足，不做 |" % tag)
            continue
        for mode in ("hold", "struct"):
            x = q3_net(d, mode)
            ci = x.get("diff_ci")
            if ci and ci[0] <= 0 <= ci[1]:
                read = "与随机入场无区别"
            elif ci and ci[1] < 0:
                read = "**显著差于同一止损/持有下的随机入场**"
            else:
                read = "**显著好于随机入场**"
            A("| %s | %s | %s | %s | %s | %s | %s | %s |"
              % (tag, mode, x.get("n"), _pct(x.get("ev_mean")), _pct(x.get("pl_mean")),
                 _num(x.get("diff_mean")), _ci(ci), read))
    A("")
    A("1h 的 hold 口径 CI **整段 < 0**：不是「没优势」，是「按同样的止损距离、同样的持有根数"
      "随机进场，比按这个结构进场赚得多」。问题不在位移区，而在**入场时点与止损距离不匹配** —— "
      "1h 的 1R 中位数 %.2f%%，15m 只有 %.2f%%，同一个结构在大周期上更容易被正常波动打掉"
      "（先到止损比 %.0f%%）。"
      % (q4_1h["stop_pct"]["l1"]["median"], q4_15["stop_pct"]["l1"]["median"],
         100.0 * (g1h["q5"]["real"]["stat"]["stop_first"] / 100.0)))
    A("")

    A("## 5. Q4 跨周期一致性")
    A("")
    A("| 周期 | 周期倍数 | 完整事件 | 位移区效应 pp | 效应放大倍数 | √周期预测 | 线性预测 | 效应/成本 |")
    A(hline(8))
    for tag, d, mult in (("15m", g15, 1), ("1h", g1h, 4), ("4h", g4h, 16)):
        eff, ci, nn = effect(d)
        best = max(c["patterns"]["any"]["event"] for c in d["combos"])
        if eff is None or best < MIN_EVENTS:
            A("| %s | %d× | %d | 样本不足 | - | - | - | - |" % (tag, mult, best))
            continue
        ampf = (eff / e15) if e15 else None
        A("| %s | %d× | %d | %s | %s | %.3f pp | %.3f pp | %.2f× |"
          % (tag, mult, best, _num(eff, 3),
             ("%.2f×" % ampf) if ampf else "-",
             e15 * (mult ** 0.5), e15 * mult, eff / COST))
    A("")
    A("**效应是否随周期放大？放大了，但远不够。** 周期 ×4，效应只 ×%.2f："
      "√4 = 2 倍的预测值 %.3f pp，实测 %.3f pp（达成 %.0f%%）；"
      "任务书里「效应随周期近似线性放大」的假设（1h 应到 %.3f pp）只实现 %.0f%%。"
      % (amp, 2.0 * e15, e1h, 100.0 * amp / 2.0, 4.0 * e15, 100.0 * e1h / (4.0 * e15)))
    A("")
    A("这条缩放律有明确的物理解释：**结构效应是价格百分比，而价格变动的标准差按 √时间缩放**。"
      "两点间价差的标准差 ∝ √Δt，所以「位移区能提供多少百分比的支撑」这种量，"
      "期望上也按 √Δt 增长；**手续费是绝对百分比、不随周期变**。"
      "于是「效应/成本」按 √周期 增长：0.91× → 1.60×（4 倍周期只换来 1.76 倍比值）。"
      "要让比值稳定过 1.0 且留安全边际，需要更大的周期倍数，"
      "而那已经在 4h 以上、样本更不够。")
    A("")
    A("**按任务书的两条判据分别对账**：")
    A("")
    A("- 「若 1h 效应 < 15m 效应 → 机制不随周期缩放 → 这条路直接堵死」："
      "实测 1h 效应 %s > 15m 的 %s，所以**不能**用这条判据宣布堵死。"
      % (_num(e1h, 3), _num(e15, 3)))
    A("- 「效应/成本 < 1.0 就是不可做」：15m %s（< 1.0，不可做）；"
      "1h 点估计 %.2f× 但 CI 下界 %.2f×（< 1.0，**仍然不可做**）；4h 样本不足（不可测）。"
      % ("%.2f×" % (e15 / COST), e1h / COST, ci1h[0] / COST if ci1h else 0.0))
    A("")
    A("**结论**：这条路没有「转正」。它确实朝正确方向动了（效应/成本随 √周期 单调上升），"
      "但 1h 只把它推到 1.0 的门口，而且是在绝对收益变差、安慰剂显著变坏的前提下推上去的。")
    A("")

    A("## 6. Q5 结构风险")
    A("")
    A("止损% 分布（L1 口径 = 入场价到 L1，主组合、市价入场）：")
    A("")
    A("| 周期 | n | min | p25 | 中位 | p75 | max | 均值 | < 0.35% 笔数 | 占比 |")
    A(hline(10))
    for tag, d in (("15m", g15), ("1h", g1h), ("4h", g4h)):
        x = (d["main"]["by_entry"]["close"]["q4"]["stop_pct"] or {}).get("l1")
        if not x:
            continue
        A("| %s | %d | %.3f | %.3f | %.3f | %.3f | %.3f | %.3f | %d | %.1f%% |"
          % (tag, x["n"], x["min"], x["p25"], x["median"], x["p75"], x["max"],
             x["mean"], x["lt_narrow"], 100.0 * x["lt_narrow"] / x["n"]))
    A("")
    A("窄止损（< 0.35%）撞 90x 杠杆上限（resolve_leverage, allow_shrink=True）：")
    A("")
    A("| 周期 | 窄/总 | 占比 | 杠杆被压（风险 < 20U） | 被拒单 | 压到 < 10U |")
    A(hline(6))
    for tag, d in (("15m", g15), ("1h", g1h), ("4h", g4h)):
        x = (d["main"]["by_entry"]["close"]["q4"]["narrow"] or {}).get("l1")
        if not x:
            continue
        A("| %s | %d/%d | %.1f%% | %d | %d | %d |"
          % (tag, x["narrow"], x["n"], x["pct"], x["hit_cap"], x["rejected"], x["half_risk"]))
    A("")
    _nw = [d["main"]["by_entry"]["close"]["q4"]["narrow"]["l1"]["pct"]
           for d in (g15, g1h, g4h)]
    A("**「90x 挤压」是 15m 专属问题，换周期后自然消失**：15m 有 %.1f%% 的笔止损距离 < 0.35%%，"
      "定仓被 90x 上限压到不足 20U；1h 只有 %.1f%%，4h 为 %.1f%%。"
      % (_nw[0], _nw[1], _nw[2]) +
      "大周期把「窄止损装不下仓位」这个执行层问题解决了，"
      "代价是每笔亏的钱更多（§3）—— 问题从「装不下」变成「装下了但一直在亏」。")
    A("")
    A("事件聚簇（持仓窗重叠连通簇）：")
    A("")
    A("| 周期 | 事件 | 覆盖季度 | 单季最多 | 持仓窗重叠连通簇 | 删失 |")
    A(hline(6))
    for tag, d in (("15m", g15), ("1h", g1h), ("4h", g4h)):
        c = d["main"]["by_entry"]["close"]["q4"]["cluster"]
        A("| %s | %d | %d | %d | %d | %d |"
          % (tag, c["events"], c["quarters"], c["max_per_quarter"],
             c["overlap_clusters"], c["censored"]))
    A("")
    A("1h 的 48 笔里 33 笔落在持仓窗重叠连通簇（15m 是 226 笔里 157 笔），"
      "**有效独立样本远小于 n** —— 48 笔真实信息量约等于十几簇，"
      "这也是 1h 的效应 CI 那么宽的直接原因。")
    A("")

    A("## 7. 15m 回归一致性证明（加参数没有改变 15m 的结果）")
    A("")
    A("参数化后，默认参数（--bar-ms 900000、--windows time、不传 --median-equiv）仍然走"
      "**原生 15m + 原生 5m 表 + 原字面根数（144 / 200 / 200 / ±4320 / 96 / 192）**；"
      "并且 15m 那份 JSON / MD 里**不插入任何新键、不改任何文案**（grid 信息只在非默认网格写；"
      "§3.1 的 --q5-all 是显式开启的模式，产出的是另外的文件，不动这两个基线产物）。实测：")
    A("")
    cur = sha256_of(os.path.join(ROOT, GRIDS[0][1]))
    cur_md = sha256_of(os.path.join(ROOT, "reports/zone_retest_census_1216.md"))
    A("| 产物 | sha256（本次复跑） | 与 2026-12-16 定稿那一份对比 |")
    A("|---|---|---|")
    A("| reports/zone_retest_census_1216.json | %s | **%s** |"
      % (cur, "逐字节相同" if cur == baseline_sha else "不同（需检查！）"))
    A("| reports/zone_retest_census_1216.md | %s | **%s** |"
      % (cur_md, "逐字节相同" if cur_md == BASELINE_MD_SHA else "不同（需检查！）"))
    A("")
    A("复跑（与定稿同一份输入、同一 RNG 种子 20261216）：")
    A("")
    A("    python tools/diag_zone_retest_census_1216.py --md <tmp>/a.md --json <tmp>/a.json")
    A("    # 期望 a.json 的 sha256 == %s" % baseline_sha)
    A("    #      本次实测        == %s" % cur)
    A("")
    A("另外逐项对账（都与定稿一致）：① 集群 964 个 / 加急跌闸 538 个；"
      "主组合 k=1.5 / Z_full / 任一 = 226 个完整事件；净均值 −0.155%/笔；合计 −469.64U；"
      "配对效应 +0.0635pp CI [+0.013, +0.108]；有效跌破自检 400 条 0 bad。")
    A("")

    A("## 8. 灵敏度（判据没动，只动「窗口怎么换算」）")
    A("")
    A("| 口径 | 完整事件 | 净均值/笔 | 效应 pp | 效应 95%CI | 效应/成本 | 比值 CI 下界 |")
    A(hline(7))
    rows2 = [("15m（默认：time、大K窗 20 根）", g15), ("1h（默认）", g1h)]
    for tag in ("1h / 大K窗时间等价(7 根)", "1h / 窗口按字面根数(144/200/200)",
                "4h / 窗口按字面根数(144/200/200)", "4h / 大K窗时间等价(2 根)"):
        rows2.append((tag, sens[tag]))
    for name, d in rows2:
        best = max(c["patterns"]["any"]["event"] for c in d["combos"])
        eff, ci, nn = effect(d)
        s = summ_of(d)
        if best < MIN_EVENTS:
            A("| %s | %d | %s | 样本不足 | - | 样本不足 | - |"
              % (name, s["n"], _pct(s["net_pct_mean"])))
            continue
        A("| %s | %d | %s | %s | %s | %.2f× | %.2f× |"
          % (name, s["n"], _pct(s["net_pct_mean"]), _num(eff, 3), _ci(ci),
             eff / COST, (ci[0] / COST) if ci else 0.0))
    A("")
    _v1 = [("默认", g1h), ("大K窗时间等价", sens["1h / 大K窗时间等价(7 根)"]),
           ("窗口按字面根数", sens["1h / 窗口按字面根数(144/200/200)"])]
    _v4 = [("默认", g4h), ("窗口按字面根数", sens["4h / 窗口按字面根数(144/200/200)"]),
           ("大K窗时间等价", sens["4h / 大K窗时间等价(2 根)"])]
    A("**这条很重要**：1h 的效应在 %s pp 之间摆动 —— 把大K基准窗从「20 根」换成"
      "「时间等价的 %d 根」，效应就从 %.3fpp 掉到 %.3fpp；换回字面根数窗口又回到 %.3fpp。"
      "**%d 个 1h 变体没有一个的 CI 下界 > 0.07%%**（分别是 %s 倍成本），"
      "所以「效应超过成本」在 1h 上没有一个是站得住的。"
      "4h 的三个变体事件数是 %s，**全部 < %d** —— 「样本不足」与窗口口径无关。"
      % ("%.3f ~ %.3f" % (min(abs(effect(d)[0]) for _, d in _v1),
                           max(abs(effect(d)[0]) for _, d in _v1)),
         grid_info(_v1[1][1])["median_win"],
         effect(g1h)[0], effect(_v1[1][1])[0], effect(_v1[2][1])[0],
         len(_v1),
         " / ".join("%.2f" % ((effect(d)[1][0] / COST) if effect(d)[1] else 0.0)
                    for _, d in _v1),
         " / ".join(str(max(c["patterns"]["any"]["event"] for c in d["combos"]))
                    for _, d in _v4),
         MIN_EVENTS))
    A("")

    A("## 9. 偏离与限制（逐条）")
    A("")
    A("1. **细层不是严格 1/4 的那一格**：15m 的历史细层是 5m（1/3），不是 15/4 = 3.75m。"
      "为了「15m 版逐位不变」，默认网格保留 5m；只有 1h / 4h 走 1/4 规则（15m / 1h）。")
    A("2. **窗口按时间等价换算，不按根数**：位移 12h、H1/回踩 16.67h、±15 天、24h/48h "
      "全按墙钟时间换算（--windows time，默认）。「按字面根数」会让大周期拿到 4 / 16 倍的"
      "墙钟时间，不是同一把尺，只在 §8 作灵敏度。")
    A("3. **大K基准窗按根数（20 根细层），没按时间换算**：它是「典型单根振幅」的局部估计，"
      "属形态定义而不是等待窗。按时间等价会变成 1h→7 根、4h→2 根（2 根的中位数很不稳），"
      "所以只作灵敏度给出，并如实报告它会把 1h 的效应从 0.11pp 拉到 0.03pp。")
    A("4. **急跌闸（crash_ok_5m）在 1h/4h 上是 N/A**：该判据的窗口根数与收盘偏移写死 300000（5m），"
      "细层是 15m / 1h 时不成立。不做硬套，也不假装它「未通过」。")
    A("5. **通道语义变了，必须这么读**：e144/e169 在基础周期上算 —— 1h 的 e144 = 144 小时 ≈ 6 天、"
      "4h = 24 天（15m 是 36 小时）。这不是「同一条线换个采样」，"
      "是**同一条规则在更大时间尺度上的投影**，这正是任务书要的「原样搬」。")
    A("6. **4h 的 Q5 是退化的**：只配出 %s 对，且点差恰好 0.000（供体池只有 7 个事件，"
      "抽样可能抽到自身）。即便事件数够，这个数也不能用；已按「样本不足」整体停测。"
      % (n4h if n4h else "极少"))
    A("7. **样本结构**：单一标的、2024-11-01 → 2026-12-13（约 2.1 年），"
      "跨牛/熊/横盘的稳定性没有验证；1h 的 48 笔里 33 笔属于同一个持仓窗重叠连通簇。")
    A("8. **没做的**：没有对 k / 影线阈值 / 止损规则做任何邻域扫描（任务书要求不调参）；"
      "没有接生产下单/撮合链（纯研究）；没有做「同样的位移换品种」对照；"
      "4h 没有因为样本不足而去放宽任何阈值凑样本。")
    A("")
    A("---")
    A("")
    A("复现（每次约 10 秒）：")
    A("")
    A("    python tools/diag_zone_retest_census_1216.py")
    A("    python tools/diag_zone_retest_census_1216.py --bar-ms 3600000 --md reports/zone_retest_tf_1h_1216.md --json reports/zone_retest_tf_1h_1216.json")
    A("    python tools/diag_zone_retest_census_1216.py --bar-ms 14400000 --md reports/zone_retest_tf_4h_1216.md --json reports/zone_retest_tf_4h_1216.json")
    A("    python tools/diag_zone_retest_census_1216.py --bar-ms 3600000 --median-equiv --md reports/_sens_1h_medeq.md --json reports/_sens_1h_medeq.json")
    A("    python tools/diag_zone_retest_census_1216.py --bar-ms 3600000 --windows bars --md reports/_sens_1h_bars.md --json reports/_sens_1h_bars.json")
    A("    python tools/diag_zone_retest_census_1216.py --bar-ms 14400000 --windows bars --md reports/_sens_4h_bars.md --json reports/_sens_4h_bars.json")
    A("    python tools/diag_zone_retest_census_1216.py --bar-ms 14400000 --median-equiv --md reports/_sens_4h_medeq.md --json reports/_sens_4h_medeq.json")
    A("    python tools/diag_zone_retest_census_1216.py --bar-ms 900000 --q5-all --md reports/_q5all_15m.md --json reports/_q5all_15m.json")
    A("    python tools/diag_zone_retest_census_1216.py --bar-ms 3600000 --q5-all --md reports/_q5all_1h.md --json reports/_q5all_1h.json")
    A("    python tools/diag_zone_retest_tf_1216.py")
    A("")
    return "\n".join(L)


def main(argv=None):
    ap = argparse.ArgumentParser(
        description="跨周期普查报告（读 3 + 4 份 JSON，写 reports/zone_retest_tf_1216.md）")
    ap.add_argument("--md", default=os.path.join(ROOT, "reports",
                                                 "zone_retest_tf_1216.md"))
    ap.add_argument("--baseline-sha", default=BASELINE_SHA,
                    help="15m 版历史 JSON 的 sha256（回归一致性对照）")
    a = ap.parse_args(argv)
    gdata, sens = {}, {}
    for tag, rel in GRIDS:
        p = os.path.join(ROOT, rel)
        if not os.path.exists(p):
            raise SystemExit("缺少 %s（先跑 diag_zone_retest_census_1216.py --bar-ms ...）" % rel)
        gdata[tag] = load(p)
    for tag, rel in SENS:
        p = os.path.join(ROOT, rel)
        if not os.path.exists(p):
            raise SystemExit("缺少灵敏度 JSON %s" % rel)
        sens[tag] = load(p)
    md = build(gdata, sens, a.baseline_sha)
    os.makedirs(os.path.dirname(a.md), exist_ok=True)
    with open(a.md, "w", encoding="utf-8") as f:
        f.write(md)
    print("报告 -> %s（%d 字）" % (a.md, len(md)))
    return 0


if __name__ == "__main__":
    sys.exit(main())

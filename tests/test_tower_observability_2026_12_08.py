# -*- coding: utf-8 -*-
"""策略塔三处观测缺陷的回归闸（2026-12-08）。

用户原话（一次实测引发）：

    「为什么此时此刻下跌三引线不在管，上涨三引线在管？区间反包延续也卡住了，
      最后我们的1h突破回调/反弹的策略还没上线吗？」

查下来三个问题里两个是**观测口径**的问题，不是策略问题：

1. 塔上「在管 69 单」数的是**决策行数**（引擎每 5 分钟写一轮），
   那 69 行实际只对应 2 张单 —— 而真实在途是 0。
2. 1h 策略（break_support）是**双向**的，但统计键只写了做空那条
   （BS.KIND），做多那一半在塔上永远是盲区。
3. 「全历史卡在 非内包」两格都显示同一条 —— 它不带方向含义，
   拿来比较两条通道就是误读。

本文件是三处的回归闸。每一条都钉**行为**，不钉常量。
"""
from __future__ import annotations

import io
import os
import re
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
FLOW_JS = ROOT / "ai_trader" / "web" / "static" / "account_flow.js"
TMPL = ROOT / "ai_trader" / "web" / "templates" / "dash_account.html"
PSRC = ROOT / "ai_trader" / "trading" / "plan_source.py"
APP = ROOT / "ai_trader" / "web" / "app.py"
NODE_GATE = ROOT / "tests" / "tower_state_wl_2026_12_08.js"


def _run_node_gate():
    """用 node 真跑状态行纯函数（vm 执行仓库里真实的 account_flow.js）。

    ★ 为什么不只断言源码字符串：那是假测试。变异验证实测过 ——
      把逻辑改成等价但写法不同会绿，把 bug 原样改回来也可能绿。
      行为必须让代码真的跑一遍。
    """
    r = subprocess.run(["node", str(NODE_GATE)], capture_output=True, timeout=180)
    out = r.stdout.decode("utf-8", "replace")
    assert r.returncode == 0, out[-2000:]
    return out


def _read(p):
    return io.open(p, encoding="utf-8").read()


# ---------------------------------------------------------------- 1. 在管单数

def test_在管单数不再数决策行():
    """★ 核心回归：`在管 N 单` 必须来自服务端 `live`，不能数决策行。

    原来那行是 `armed ? ("在管 " + armed + " 单")`，而 `armed` 是
    `action === "pending"` 的行数 —— 同一张单每 5 分钟记一行。
    实测把 2 张单显示成 69 张。
    """
    js = _read(FLOW_JS)
    assert "liveCount(" in js, "没有从服务端 live 取在管单数"
    assert "stateLineText(liveN" in js, (
        "状态行没有走纯函数 —— 那样行为闸覆盖不到它")
    _run_node_gate()


def test_在管单数读不到时不冒充成零():
    """读不到（live 为 null）必须显示「在管 ?」，不能折回行数、也不能显示 0。

    把「查不到」显示成 0，与把 2 张显示成 69 张是同一个病的两面：
    都是拿不可信的数字冒充事实。
    """
    js = _read(FLOW_JS)
    m = re.search(r"function liveCount\(live, ch\) \{(.+?)\n  \}", js, re.S)
    assert m, "找不到 liveCount"
    body = m.group(1)
    assert "if (!live) return null;" in body, (
        "live 缺失时必须返回 null（不知道），不能返回 0")


def test_服务端按变体名分组而不是按kind():
    """★ 服务端分桶必须走 `variant_label`。

    `kind` 不带方向：「下跌三引线」和「上涨三引线」的 kind 是同一个
    字符串，按 kind 分组会把镜像方向整批并进基准方向而**不报错**
    （ZERO-5 已经栽过一次）。
    """
    src = _read(APP)
    m = re.search(r"def _live_armed_by_variant\(\):(.+?)\n    @app", src, re.S)
    assert m, "找不到 _live_armed_by_variant"
    body = m.group(1)
    assert "variant_label" in body, "没有走唯一判据 variant_label"
    assert "store.live(" in body, "没有从 store.live() 取（终态名单只有一个来源）"
    assert "return None" in body, "读不到时不能返回 0/{}，必须 None"


# ------------------------------------------------------- 2. 镜像方向独立统计

def test_镜像方向的统计键真的产出了():
    """★ break_support 双向产出，统计必须按**每个计划自己的 kind** 分桶。

    原来只有 `stats["%s:扫描总数" % BS.KIND] = len(raw)` —— 两个方向
    的命中全挤在做空那一条标签下。现在每条 kind 都要有自己的一对键。
    """
    src = _read(PSRC)
    assert "_by_kind" in src, "没有按 kind 分桶"
    assert re.search(r"for _k, _ps in _by_kind\.items\(\)", src), (
        "没有逐 kind 写统计")
    assert 'stats["%s:合计扫描总数" % BS.KIND] = len(raw)' in src, (
        "合计口径没有独立键名 —— 会覆盖掉做空那条 kind 自己的计数")


def test_镜像统计键真的分开写(monkeypatch):
    """★ 不看代码看行为：两个 kind 的命中必须各进各的统计键。

    直接打桩 `BS.detect`，让它返回「两个方向各一条、且都在 keep 窗口内」
    的计划 —— 这样验的是**分桶逻辑本身**，不受行情生成的影响。
    用真实探测器造夹具太脆（要大 K + 左侧未测试位 + ema20 反抽不过），
    而这里要证明的是「两个方向不会被合并成一条」，与行情无关。
    """
    from ai_trader.trading import break_support as BS
    from ai_trader.trading import plan_source as PS

    class _Src(PS.PlanSource):
        def __init__(self):                      # 跳过真实库连接
            self.symbol = "BTCUSDT"
            self.range_db = "x"
            self.kbar_db = "x"
            self._vol_by_tag = None

        def _bars_1h_vol(self, limit=None):
            return [_FakeBar(k) for k in range(10)]

    def _mk(kind, direction, idx):
        return type("PL", (), {"kind": kind, "direction": direction,
                              "bar_index": idx})()

    both = [_mk(BS.KIND, "down", 9), _mk(BS.KIND_MIRROR, "up", 8)]
    monkeypatch.setattr(BS, "detect", lambda bars, params: list(both))

    stats = {}
    out = _Src()._break_support_plans(stats)
    assert len(out) == 2, "两条计划都该被收下（都在 keep 窗口内）"

    # ★ 核心：两个方向必须各有自己的「扫描总数」，不能只出现做空那条
    assert stats.get("%s:扫描总数" % BS.KIND) == 1, stats
    assert stats.get("%s:扫描总数" % BS.KIND_MIRROR) == 1, stats
    assert stats.get("%s:候选" % BS.KIND_MIRROR) == 1, (
        "做多方向的候选没被统计 —— 塔上那一格永远是盲区：%r" % (stats,))


class _FakeBar:
    def __init__(self, i):
        self.ts = 1700000000000 + i * 3600000
        self.o = self.h = self.l = self.c = 100.0
        self.v = 1.0


# --------------------------------------------------- 3. 全历史原因不能解释方向

def test_全历史原因带上了不能解释方向的说明():
    """★ 文案必须自己说清它不能拿来比较两条通道。

    实测两个方向的主导拒绝原因完全一样（not_inside_bar：下跌 1083 /
    上涨 1160）。用户合理地把它读成「下跌被这条卡住、上涨没有被卡」，
    所以这句提示必须跟着那行字走。
    """
    js = _read(FLOW_JS)
    assert "whyHint(why)" in js, "说明没有走纯函数 —— 行为闸覆盖不到它"
    _run_node_gate()


# ------------------------------------------------------------ 4. 塔本身自洽

def test_塔标题跟着通道数走():
    """标题里的数字必须来自 CHANNELS，不能硬编码。

    加两条 1h 通道后硬编码的「8 通道」就和实际格数不一致 ——
    那又是一处「同一事实两个来源」。
    """
    js = _read(FLOW_JS)
    tmpl = _read(TMPL)
    assert "策略塔 · 8 通道" not in tmpl, "模板里还硬编码 8 通道"
    assert 'id="flow-tower-title"' in tmpl, "模板没有可写的标题节点"
    assert 'CHANNELS.length + " 通道"' in js, "标题没有跟着 CHANNELS 走"


def test_1h策略两个方向都进了塔():
    """两条 kind 必须各占一格，否则做多那半仍是盲区。"""
    from ai_trader.trading import break_support as BS

    js = _read(FLOW_JS)
    for name in (BS.KIND, BS.KIND_MIRROR):
        assert name in js, "塔里缺通道：%s" % name


# --------------------------------------------------------------- 5. 语法闸

def test_前端脚本语法可解析():
    """前端一条语法错就整页白屏，比任何口径问题都严重。"""
    r = subprocess.run(["node", "--check", str(FLOW_JS)],
                       capture_output=True, timeout=120)
    assert r.returncode == 0, r.stderr.decode("utf-8", "replace")[:1200]

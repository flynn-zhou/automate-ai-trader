# -*- coding: utf-8 -*-
"""ERM 保护位：**引擎方法本体**的测试（不只是纯函数）。

为什么要单独一层
----------------
`tests/test_erm_protect.py` 测的是 `expectation.protect_level/protect_hit`
两个纯函数，再靠源码断言确认引擎"接线对了"。
但源码断言只能证明「代码里出现了 stop0、出现了 _erm_protect」，
**证明不了方法跑起来的行为是对的** —— 接线对了但状态机写错，
照样能让保护位永远不触发、或者每轮都触发。

所以这里直接调用 `DecisionEngine._erm_protect_should_exit` 本体：
  · 未到 1.5R：不出场、且不写 `_erm_protect`
  · 到 1.5R：写入保护位，价格未触及不出场
  · 触及：返回 True，并把原因串放进 `p["_erm_reason"]`
  · 棘轮：极值回落时保护位**不许**退回去
  · R 锚点：`p["stop"]` 被抬高也不影响 R（用 stop0）
  · 异常：坏输入不许抛（保护逻辑出错不能带崩止损）

★ 用未绑定调用（`DecisionEngine._erm_protect_should_exit(fake_self, ...)`）
  而不是构造完整引擎：这个方法只碰 `self.tcfg.symbol`、logger 和 `p`，
  构造完整引擎只会引入一堆无关依赖让测试变脆。
  最后一条用例会确认真实引擎上确实挂着这个方法（防改名/搬走后失联）。

★★ 必须用 `@pytest.mark.asyncio`，**不能**用 `asyncio.run()`（踩过）：
   `asyncio.run()` 结束时会关掉当前事件循环，而 `test_executor_halt_alert.py`
   依赖主线程存在 current loop（`asyncio.get_event_loop()`）。
   我第一版用 `asyncio.run()`，单跑全绿、但和那个文件一起跑时它 5 条全红
   （RuntimeError: There is no current event loop in thread 'MainThread'）。
   这种"污染别的测试"的写法比测试失败更难查，所以固定用插件管理循环。
"""
from __future__ import annotations

import os
import sys
import types

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from ai_trader.trading import expectation as EX      # noqa: E402
from ai_trader.trading.engine import DecisionEngine  # noqa: E402


def _self():
    """够用的假 self：方法只读 tcfg.symbol。"""
    return types.SimpleNamespace(tcfg=types.SimpleNamespace(symbol="BTCUSDT"))


def _pos(side="long", entry=100.0, stop=90.0, best=None, **kw):
    p = {"side": side, "entry": entry, "stop": stop, "qty": 0.01}
    if best is not None:
        p["best"] = best
    p.update(kw)
    return p


async def _call(p, price, bars=None):
    return await DecisionEngine._erm_protect_should_exit(
        _self(), p, bars or {}, float(price))


# ------------------------------------------------------------------ 激活

@pytest.mark.asyncio
async def test_未到激活线不出场也不写保护位():
    p = _pos(best=110.0)              # 1.0R < 1.5R
    assert await _call(p, 100.0) is False
    assert "_erm_protect" not in p, "没激活就写了保护位"
    # MFE 仍要记录（可观测性），它是诊断用的
    assert p["_erm_mfe_r"] == pytest.approx(1.0)


@pytest.mark.asyncio
async def test_激活后写入保护位但价格没到不出场():
    p = _pos(best=120.0)              # 2.0R → 保护位 115
    assert await _call(p, 118.0) is False
    assert p["_erm_protect"] == pytest.approx(115.0)


@pytest.mark.asyncio
async def test_价格触及保护位就出场并给出原因():
    p = _pos(best=120.0)
    assert await _call(p, 114.9) is True
    assert p["_erm_protect"] == pytest.approx(115.0)
    reason = p.get("_erm_reason") or ""
    assert "保护位" in reason, "出场原因必须能看出是保护位而不是别的原因"
    assert "115" in reason
    assert EX.PROTECT_REASON in reason


@pytest.mark.asyncio
async def test_空单方向对称():
    p = _pos(side="short", entry=100.0, stop=110.0, best=80.0)  # 2.0R → 85
    assert await _call(p, 82.0) is False
    assert p["_erm_protect"] == pytest.approx(85.0)
    assert await _call(p, 85.1) is True


# ------------------------------------------------------------------ 棘轮

@pytest.mark.asyncio
async def test_极值回落时保护位不许退():
    """★ 保护位只进不退。没有棘轮的话，极值回落会让出场价退回去，
    等于那一段最有利的行情白赚 —— 保护形同虚设。
    """
    p = _pos(best=120.0)
    await _call(p, 118.0)
    assert p["_erm_protect"] == pytest.approx(115.0)

    # 极值回落到 117（新算出来只有 112），但保护位必须停在 115
    p["best"] = 117.0
    assert await _call(p, 116.0) is False
    assert p["_erm_protect"] == pytest.approx(115.0), (
        "保护位从 115 退到 %r —— 棘轮失效" % (p["_erm_protect"],))


@pytest.mark.asyncio
async def test_极值更高时保护位继续抬高():
    p = _pos(best=120.0)
    await _call(p, 118.0)
    p["best"] = 130.0
    await _call(p, 128.0)
    assert p["_erm_protect"] == pytest.approx(125.0)


# ------------------------------------------------- ★ R 锚点（stop0）

@pytest.mark.asyncio
async def test_stop_被抬高也不改变_R_锚点():
    """★★ 这条是改造里最容易错的地方。

    引擎首次判定会把原始止损钉进 `p["stop0"]`。之后别处若为了移动止损
    把 `p["stop"]` 抬高，**R 的长度必须仍是原始那一段**，否则：
      · R 变小 → 同一个极值算出的 mfe_r 放大 → 提前激活；
      · 回撤带宽被压窄（0.5×R）→ 一根普通影线就能把仓打出去。

    这里模拟：原始 stop=90（R=10），best=110 真实只有 1.0R（不该激活），
    即便 `p["stop"]` 被抬到 104，也必须**不激活**。
    """
    p = _pos(best=110.0)
    await _call(p, 105.0)                 # 首次判定钉住 stop0=90
    assert p["stop0"] == pytest.approx(90.0)
    assert "_erm_protect" not in p, "1.0R 不该激活"

    p["stop"] = 104.0                     # 别处抬高了止损
    assert await _call(p, 105.0) is False
    assert p["_erm_mfe_r"] == pytest.approx(1.0), (
        "R 锚点被抬高后的 stop 污染了：mfe_r=%r（应为 1.0）"
        % (p["_erm_mfe_r"],))
    assert "_erm_protect" not in p, "用错锚点导致提前激活"


@pytest.mark.asyncio
async def test_首次判定时钉住_stop0():
    p = _pos(best=120.0)
    assert "stop0" not in p
    await _call(p, 118.0)
    assert p["stop0"] == pytest.approx(90.0)


# ------------------------------------------------------------------ 健壮性

@pytest.mark.asyncio
async def test_坏输入不抛异常且不出场():
    """预期现实管理是「额外的保护」，它自己出错绝不能带崩止损/止盈。"""
    for bad in ({"side": "long"},                            # 缺 entry/stop
                {"side": "long", "entry": 0, "stop": 0},
                {"side": "long", "entry": 100, "stop": 100},  # R=0
                {"side": "long", "entry": 100, "stop": 90, "best": 0}):
        assert await _call(bad, 100.0) is False


# ------------------------------------------------------------ 接线仍在

def test_真实引擎上确实挂着这个方法():
    """防止后续重构把它改名/搬走而这里的未绑定调用悄悄失去意义。"""
    assert hasattr(DecisionEngine, "_erm_protect_should_exit")
    fn = getattr(DecisionEngine, "_erm_protect_should_exit")
    import asyncio
    assert asyncio.iscoroutinefunction(fn), "判定方法必须是协程"
    assert not hasattr(DecisionEngine, "_erm_3warn_should_exit"), (
        "旧的三次警惕方法还在 —— 两个来源必然漂移")

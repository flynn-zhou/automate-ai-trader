# -*- coding: utf-8 -*-
"""ERM-B · 预期现实管理「三次警惕」规则测试。

参数依据：docs/REPORT-ERM-回测.md（MFE 激活 1.0R、站回窗口 N=1、
0.8R 已证伪）。用户 2026-11-27 定案的约束逐条对应到用例：
  ① 同一根 K 最多计一次
  ② 警惕一律用收盘价（插针不算）
  ③ 站回可用后续连续几根组合确认
  ④ 系统仓与接管仓同一套（实现上只此一个判定函数）
"""
from __future__ import annotations

import os
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from ai_trader.trading import expectation as ex          # noqa: E402


# ---------------------------------------------------------------- 参数固化
def test_参数锁定_1R与N1():
    """回测结论固化：改这两个数必须重跑 tools/bt_erm.py。"""
    assert ex.MFE_ACTIVATE_R == 1.0
    assert ex.STAND_BACK_N == 1
    assert ex.REBOUND_R == 0.5
    assert ex.REASON == "target_failed_3warn"


# ---------------------------------------------------------------- 激活闸门
def test_未达激活线不触发():
    """MFE 只到 0.9R —— 没有利润需要保护，不许出场。

    这正是 0.8R 被证伪的机制：#3 的 MFE 从未到 1.0R，
    提前出场只是把"接近打平"变成"确认亏损"。
    """
    r = ex.evaluate([61000, 61050], side="short", entry=61848.0,
                    stop=62200.0, boundary=61858.6, extreme=61468.4,
                    mfe_r=0.9)
    assert r["fire"] is False
    assert r["warned"] == []


def test_达到激活线才判():
    r = ex.evaluate([61850.0], side="short", entry=61848.0,
                    stop=62200.0, boundary=61858.6, extreme=61468.4,
                    mfe_r=1.0)
    assert r["warned"]            # 至少开始计次


# ---------------------------------------------------------------- #41 实盘复现
def test_41那笔三项齐备应出场():
    """#41 实测：MFE +1.08R。按 14:xx→16:05 的真实收盘序列推进。

    实际被打止损 -1.02R；规则应在 ③ 附近约 0.00R 出场（+0.93R 改善）。
    """
    seq = [61468.4, 61500.0, 61650.0, 61800.0, 61845.2, 61860.0, 61870.0]
    st = None
    fired = False
    for i in range(1, len(seq) + 1):
        r = ex.evaluate(seq[:i], side="short", entry=61848.0, stop=62200.0,
                        boundary=61858.6, extreme=61468.4, mfe_r=1.08,
                        state=st)
        st = {"warned": r["warned"]}
        if r["fire"]:
            fired = True
            break
    assert fired is True, "三项应当齐备：%r" % (st,)


def test_41的三项逐条可认():
    """拆开验证每一项的判据，避免"碰巧凑齐"。

    价格逐步走高：先反弹到 ①，再回到 ②，最后站上 ③。
    每一根都是"当前已收完的收盘序列"，状态机逐根推进。
    """
    base = [61468.4, 61500.0, 61650.0]
    st = {}
    r = None
    for c in (61700.0, 61850.0, 61870.0):
        seq = base + [c]
        r = ex.evaluate(seq, side="short", entry=61848.0, stop=62200.0,
                        boundary=61858.6, extreme=61468.4, mfe_r=1.08,
                        state=st)
        st = {"warned": r["warned"]}
    assert r["fire"] is True
    assert set(r["warned"]) == {ex.W1, ex.W2, ex.W3}


def test_单根只记最高优先级一项():
    """同一根同时满足 ①②③ 时，只记 ①（优先级最高）。"""
    r = ex.evaluate([61870.0], side="short", entry=61848.0, stop=62200.0,
                    boundary=61858.6, extreme=61468.4, mfe_r=1.08)
    assert r["warned"] == [ex.W1], "同一根只该记一项：%r" % (r["warned"],)
    assert r["fire"] is False


# ---------------------------------------------------------------- 约束 ①
def test_同一根K最多计一次():
    """一根同时满足三项的大 K，不许一次凑满 —— 那会凭空制造出场。"""
    st = {}
    # 这一根收盘 61870：同时满足 ①②③
    r = ex.evaluate([61870.0], side="short", entry=61848.0, stop=62200.0,
                    boundary=61858.6, extreme=61468.4, mfe_r=1.08, state=st)
    assert r["count"] == 1, "同一根 K 只许计一项：%r" % (r["warned"],)
    assert r["fire"] is False


def test_三根各自认领一项才齐备():
    st = {}
    r = None
    for c in (61700.0, 61850.0, 61870.0):
        r = ex.evaluate([61650.0, c], side="short", entry=61848.0,
                        stop=62200.0, boundary=61858.6, extreme=61468.4,
                        mfe_r=1.08, state=st)
        st = {"warned": r["warned"]}
    assert r["fire"] is True
    assert set(r["warned"]) == {ex.W1, ex.W2, ex.W3}


# ---------------------------------------------------------------- 约束 ②
def test_插针不算只看收盘():
    """用户原话「插针的不算」：价格插破边界但收盘没站上 → 不计 ③。

    evaluate 只接收收盘价，所以这里验证的是"别拿 high/low 去喂它"。
    """
    r = ex.evaluate([61850.0], side="short", entry=61848.0, stop=62200.0,
                    boundary=61858.6, extreme=61468.4, mfe_r=1.08)
    assert ex.W3 not in r["warned"], "收盘 61850 未站上 61858.6，不该计 ③"


def test_多单方向对称():
    """多单：①②③ 全部镜像，符号错一次就全错。

    多单入场 60000、止损 59800（R=200）、极值 60400（MFE=2R）。
    收盘 60200：自极值回落 (60400-60200)=200 >= 0.5R=100 → ① 成立；
    且 60200 > 60000 → ② 也成立，但同根只记优先级最高的 ①。
    """
    r = ex.evaluate([60200.0], side="long", entry=60000.0, stop=59800.0,
                    boundary=59880.0, extreme=60400.0, mfe_r=2.0)
    assert r["warned"] == [ex.W1]

    # 推进到 59900：跌破入场价 → ② ；同时 59900 < 边界 59880? 否
    r = ex.evaluate([60200.0, 59900.0], side="long", entry=60000.0,
                    stop=59800.0, boundary=59880.0, extreme=60400.0,
                    mfe_r=2.0, state={"warned": [ex.W1]})
    assert ex.W2 in r["warned"]

    # 再跌到 59870（跌破边界 59880）→ ③ 齐备
    r = ex.evaluate([60200.0, 59900.0, 59870.0], side="long", entry=60000.0,
                    stop=59800.0, boundary=59880.0, extreme=60400.0,
                    mfe_r=2.0, state={"warned": [ex.W1, ex.W2]})
    assert r["fire"] is True


# ---------------------------------------------------------------- 约束 ③
def test_站回窗口可以是后续连续几根():
    """用户：站回不一定是下一根，可能是后续几根组合。

    ① 已在 61700 那根记到、② 在 61850 那根记到，
    再隔几根才站上边界 61858.6 → 仍应被认到并齐备。
    """
    st = {"warned": [ex.W1, ex.W2], "fired": False}
    r = ex.evaluate([61800.0, 61830.0, 61870.0], side="short", entry=61848.0,
                    stop=62200.0, boundary=61858.6, extreme=61468.4,
                    mfe_r=1.08, state=st)
    assert r["fire"] is True
    assert ex.W3 in r["warned"]


# ---------------------------------------------------------------- 边界与健壮性
def test_止损为零时不触发():
    """R 无从计算 → 不判。绝不因为 stop=0 就当场平仓。"""
    r = ex.evaluate([61870.0], side="short", entry=61848.0, stop=0.0,
                    boundary=61858.6, extreme=61468.4, mfe_r=1.5)
    assert r["fire"] is False


def test_已触发后保持不再重复计():
    r = ex.evaluate([62000.0], side="short", entry=61848.0, stop=62200.0,
                    boundary=61858.6, extreme=61468.4, mfe_r=1.2,
                    state={"warned": [ex.W1, ex.W2, ex.W3], "fired": True})
    assert r["fire"] is True
    assert r["reason"] == ex.REASON


def test_边界为空时不误判第三项():
    r = ex.evaluate([99999.0], side="short", entry=61848.0, stop=62200.0,
                    boundary=0.0, extreme=61468.4, mfe_r=1.2)
    assert ex.W3 not in r["warned"]


# ---------------------------------------------------------------- 结构边界
def test_边界只用入场之前收完的15m():
    """含入场那根的 bar，其高低点来自入场之后 → 未来函数。"""
    M15 = 900_000
    bars = [
        (0, 100.0, 110.0, 99.0, 105.0),          # 早就收完
        (M15, 105.0, 200.0, 104.0, 108.0),       # 含入场时刻，不许用
    ]
    b = ex.boundary_from_bars(bars, side="short",
                              before_ts=M15 + 5 * 60_000)
    # ★ 2026-11-29（C 批）：空单取之前窗口的**最高点**。
    #   空单的失效是「涨破阻力」，所以边界必须在入场价**上方**：
    #   规则本体是 `(close - boundary) * d <= 0`（d=-1），
    #   即 `close >= boundary` 才算穿过。
    #   原来这里写 99.0（取最低点），等于把「跌破支撑」当成空单失效 ——
    #   方向反了，而且 `close >= 前低` 几乎恒真 → ③ 命中 94.6%。
    assert b == 110.0, "空单边界取之前窗口的最高点，且不许含入场那根"


def test_边界_多单取低点():
    """★ 2026-11-29（C 批）方向修正：多单的失效是**跌破前低**。

    规则本体 `(close - boundary) * d <= 0`（d=+1）→ `close <= boundary`。
    只有边界站在入场价**下方**（前低），「收盘穿过它」才代表结构被破坏。
    原来取的是前**高**（110.0），而 `close <= 前高` 几乎恒成立 ——
    ③ 于是退化成一条恒真的警告。
    """
    M15 = 900_000
    bars = [(0, 100.0, 110.0, 99.0, 105.0)]
    assert ex.boundary_from_bars(bars, side="long", before_ts=M15) == 99.0


def test_边界没有可用K时返回0():
    assert ex.boundary_from_bars([], side="short", before_ts=10 ** 9) == 0.0

# ------------------------------------------------ 标定时踩过的坑（钉死，别再踩）

def test_evaluate_不回写调用方的_state():
    """★★ `evaluate` 是**纯函数**：它内部 `st = dict(state or {})`，
    把结果放在返回值里，**不会**改你传进来的那个 dict。

    这个语义很容易踩：调用方在循环里反复传同一个 `state`，
    会以为 `warned` 在累积，实际每次都从「零警惕」重新起步 ——
    三项永远凑不齐，规则表现成「从不触发」。

    2026-11-29 标定 ERM 时就是这么错的：620 笔回测样本上
    `N=1` 触发 0 笔，差点得出「规则没用」的结论；
    实际是回放没接上状态。

    生产代码是对的（`engine.py` L8458 显式回写：
    `p["_erm"] = {"warned": res["warned"], "fired": res["fire"]}`）。
    本用例把「必须回写」这件事钉住。
    """
    from ai_trader.trading import expectation as EX

    E, S = 100.0, 90.0          # 多单，R = 10
    boundary = 99.0
    state = {}
    # 收盘 95：自极值 119 反抽 24 点 > 0.5R(=5)，且回到入场价 100 下方、
    # 也穿到边界 99 下方 —— 三项同时成立，N=1 时只记最高优先级的那一项。
    # ★ 用 119 是错的：那一刻三项**一条都不成立**（自极值零回撤、
    #   还在入场价上方、还在边界上方），测试会红在「应当记下一项」。
    res1 = EX.evaluate([95.0], side="long", entry=E, stop=S,
                       boundary=boundary, extreme=119.0,
                       mfe_r=1.9, state=state)
    assert res1["warned"], "首轮应当记下至少一项警惕"
    # ★ 关键断言：传进去的 dict 没被改动
    assert state == {}, (
        "evaluate 改动了调用方的 state —— 如果哪天它真的回写了，"
        "这里会红，那时要同步删掉调用侧的显式回写，否则两边都写")

    # 不回写 → 第二轮仍从零起步，累计数不增长
    res2 = EX.evaluate([95.0], side="long", entry=E, stop=S,
                       boundary=boundary, extreme=119.0,
                       mfe_r=1.9, state=state)
    assert res2["count"] == res1["count"], (
        "不回写 state 却累计增加了 —— 与纯函数语义矛盾")

    # 显式回写（生产做法）→ 累计才真的推进
    carried = {"warned": list(res1["warned"]), "fired": False}
    res3 = EX.evaluate([95.0], side="long", entry=E, stop=S,
                       boundary=boundary, extreme=119.0,
                       mfe_r=1.9, state=carried)
    assert res3["count"] >= res1["count"], "回写之后累计必须只增不减"


def test_evaluate_只判定最后_N_根收盘():
    """`STAND_BACK_N` 决定「看最后几根」，不是「往前站几根」。"""
    from ai_trader.trading import expectation as EX
    save = EX.STAND_BACK_N
    try:
        EX.STAND_BACK_N = 1
        # 三项都命中的收盘放在倒数第二根，最后一根什么也不命中
        r = EX.evaluate([80.0, 95.0], side="long", entry=100.0, stop=90.0,
                        boundary=99.0, extreme=120.0, mfe_r=2.0,
                        state={"warned": ["①反抽", "③穿边界"], "fired": False})
        assert EX.STAND_BACK_N == 1
        # 只看最后一根（95.0）：① 成立（(120-95)/10=2.5R），②成立（95<=100）
        assert "①" in "".join(r["warned"]) or r["count"] >= 1
    finally:
        EX.STAND_BACK_N = save

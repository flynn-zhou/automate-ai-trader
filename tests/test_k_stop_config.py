# -*- coding: utf-8 -*-
"""R 乘数可配（T149，2026-12-07 用户裁决「两件存量都做」）。

## T148 的结论（716 笔 / 210 天）

全样本毛期望 **−0.0136R**，CI95 [−0.061, +0.034] 跨 0：
「这是一台抛硬币的机器，而且连反过来做都不行」（t = −0.56）。

  ① **降频提纯走不通** —— 9 个维度全部分桶，没有任何子集存在可确认的正毛期望。
     砍交易只会砍样本量，不会提高胜率。
  ② 唯一有数据支撑的动作是**放宽 R**：费 ≈ 0.0007 / R%，实测单调，
     R% < 0.20 时费 0.5229R，R% ≥ 0.70 时 0.0771R（6.8 倍）。
  ③ 真正的动作是换信号（毛边际 −0.014R 意味着形态没有方向信息）。

## 本文件钉住的两件事

1. **R:R 耦合不许被单边改动**。
   R:R = k_target / k_stop = 6/3 = 2:1。T148 说把 k_stop 提到 6 能降费，
   但同一句话里 R:R 会变成 1:1 —— 那是另一套策略，不是「同一策略少付点费」。
2. **默认值一个都不动**。想换口径走环境变量，启动日志会打印生效值。
"""
import pytest

from ai_trader.trading.pending_plan import PendingParams as P


def test_出厂默认就是今天生产在跑的():
    """★ 默认值不许因为「T148 建议 6」就悄悄改掉。"""
    p = P.from_env()
    assert p.k_stop == 3.0, 'k_stop 默认被改了 → R:R 跟着变，而没人拍过这个板'
    assert p.k_target == 6.0
    assert p.k_target / p.k_stop == pytest.approx(2.0), (
        'R:R 必须是 2:1 —— 这是整套止盈/定仓的尺度基准')


def test_环境变量能覆盖k_stop(monkeypatch):
    monkeypatch.setenv('AI_K_STOP', '6')
    assert P.from_env().k_stop == 6.0
    assert P.from_env().k_target / P.from_env().k_stop == pytest.approx(1.0), (
        'k_stop=6 时 R:R 就是 1:1 —— 这个代价必须显式可见，不能藏在代码里')


def test_环境变量能覆盖k_target(monkeypatch):
    monkeypatch.setenv('AI_K_TARGET', '9')
    assert P.from_env().k_target == 9.0


def test_空白环境变量按默认值(monkeypatch):
    'env 文件里写 `AI_K_STOP=` 这种事真的会发生。'
    monkeypatch.setenv('AI_K_STOP', '   ')
    assert P.from_env().k_stop == 3.0


def test_非数字直接拒绝启动(monkeypatch):
    """★ 静默的 k_stop=0 会让止损距离退化成 0，跑出来的每一笔都不是那套策略。"""
    monkeypatch.setenv('AI_K_STOP', 'six')
    with pytest.raises(ValueError) as e:
        P.from_env()
    assert 'AI_K_STOP' in str(e.value), '报错必须点名字段，否则没人知道改哪个'


@pytest.mark.parametrize('bad', ['0', '-3', '1000', '1e9'])
def test_离谱值直接拒绝启动(monkeypatch, bad):
    'R 乘数直接缩放止损距离与杠杆，离谱值会让定仓和风控同时失效。'
    monkeypatch.setenv('AI_K_TARGET', bad)
    with pytest.raises(ValueError):
        P.from_env()


def test_overrides优先级最高(monkeypatch):
    monkeypatch.setenv('AI_K_STOP', '6')
    p = P.from_env(k_stop=4.5, max_stop_pct=1.618)
    assert p.k_stop == 4.5
    assert p.max_stop_pct == pytest.approx(1.618)


def test_生产入口真的读环境变量(monkeypatch):
    """★ 行为测试，不是源码扫描。

    第一版我写的是 `'from_env' in src` —— 而 `_pending_params` 里有**两处**
    return，只要有一处带 from_env 扫描就过，另一处照样绕过。变异验证当场
    抓到（把 return PendingParams.from_env() 改回去，测试全绿）。
    """
    import types

    from ai_trader.trading import engine as E

    st = types.SimpleNamespace()
    st._sizing_params = lambda: None      # 走「拿不到仓位参数」那条分支
    monkeypatch.setenv('AI_K_STOP', '7')
    p = E.DecisionEngine._pending_params(st)
    assert p.k_stop == 7.0, (
        '生产入口没走 from_env → 改了环境变量也不生效，而日志里看不出为什么')

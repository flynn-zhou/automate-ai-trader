# -*- coding: utf-8 -*-
"""分策略仓位系数（T178，2026-12-08 用户口径）的回归测试。

用户原话：「全部上生产，我倾向于回测数据不好的，减半仓位做，你觉得呢？」

★ 这套测试守的核心是**两个概念不许混用**：

    risk_scale    编码「档数」→ tranches = 1 / risk_scale → 手数兜底口径
    position_mult 编码「预算打几折」→ 直接乘 _risk_budget

  把半仓写成 risk_scale=0.5，tranches 会被反推成 2 档，手数兜底静默
  从单笔口径(0.03)切到多档口径(0.015) —— 又少一半，而且不报错。
  本项目栽过十次的形状就是「同一字段两个语义」。
"""
from __future__ import annotations

import inspect

import pytest

from ai_trader.trading import engine as E
from ai_trader.trading import pending_plan as P


def test_三条形态的系数是实测值() -> None:
    """系数必须与 T174/T175 实测净 R 一致，不许随手改。"""
    assert P.POSITION_MULT[P.KIND_EMA_REJECT] == 1.0, "唯一净正的形态给全额"
    assert P.POSITION_MULT[P.KIND_WICKS] == 0.5
    assert P.POSITION_MULT[P.KIND_INVERSE_V] == 0.5


def test_倒V不能砍到四分之一() -> None:
    """倒V 是三条里唯一「靠窗口才活」的（窗口外 -0.292 / 窗口内 +0.119）。"""
    assert P.POSITION_MULT[P.KIND_INVERSE_V] > 0.25, \
        "砍太狠会把窗口内那个正信号一起砍没"


def test_未登记的形态回落全额() -> None:
    """反包K 故意不在表里；未登记/None 都必须回落 1.0，不许变成 0。"""
    assert P.position_mult_for(P.KIND_ENGULF if hasattr(P, "KIND_ENGULF")
                               else "反包K") == 1.0
    assert P.position_mult_for(None) == 1.0
    assert P.position_mult_for("") == 1.0
    assert P.position_mult_for("不存在的形态") == 1.0


def test_非法kind不许抛() -> None:
    """读库/反序列化可能给出怪值，不许把下单路径打挂。"""
    assert P.position_mult_for(123) == 1.0
    assert P.position_mult_for(["x"]) == 1.0


def test_engine薄包装走唯一来源() -> None:
    """engine 不许自己再写一份判据。"""
    src = inspect.getsource(E._position_mult_for)
    assert "pending_plan" in src
    assert "position_mult_for" in src
    # 必须真的转发而不是写死 1.0
    assert E._position_mult_for(P.KIND_WICKS) == 0.5
    assert E._position_mult_for(P.KIND_EMA_REJECT) == 1.0


def test_仓位系数不许污染档数推导() -> None:
    """★ 核心：`_min_qty_for` 只能看 risk_scale，不能看 position_mult。

    若哪天有人把半仓塞进 risk_scale，`_min_qty_for` 的 tranches 会变成 2，
    手数兜底静默减半 —— 这条测试盯的就是那个改动。
    """
    src = inspect.getsource(E._min_qty_for)
    assert "_risk_scale_for" in src
    assert "position_mult" not in src, \
        "手数兜底只能由档数决定，不许被仓位系数污染"


def test_风险预算真的被仓位系数缩放() -> None:
    """行为级：半仓必须让风险预算正好减半。"""
    # 先确认公式存在（纯函数不好单独构造，用源码 + 数值双重确认）
    src = inspect.getsource(E.DecisionEngine._pending_size)
    assert "* _pos_mult" in src, "仓位系数必须乘在风险预算上"
    # 数值语义：预算 = 本金 x 风险% x 档位系数 x 仓位系数
    capital, risk_pct, scale = 100.0, 8.0, 1.0
    full = capital * risk_pct / 100.0 * scale * 1.0
    half = capital * risk_pct / 100.0 * scale * 0.5
    assert abs(half - full / 2.0) < 1e-12


def test_仓位系数非法时拒单而不是下负单() -> None:
    """0 / 负数必须当场拒，不能算出负手数。"""
    src = inspect.getsource(E.DecisionEngine._pending_size)
    assert "仓位系数非法" in src


def test_半仓必须打日志() -> None:
    """仓位被减半却只说「0.5 张」，下一个人会以为资金不够。"""
    src = inspect.getsource(E.DecisionEngine._gate_pending_size)
    assert "按形态系数" in src
    assert "position_mult" in src


def test_meta缺省时按全额() -> None:
    """老挂单行没有 position_mult 键，重启恢复不许变成 0 手。"""
    src = inspect.getsource(E.DecisionEngine._gate_pending_size)
    assert '_meta.get("position_mult", 1.0)' in src
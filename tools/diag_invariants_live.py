# -*- coding: utf-8 -*-
"""一次性诊断：确认不变量自检在**生产代码路径**上真的会跑、会响。

★ 为什么需要：自检「一切正常」时只在首轮留一行，之后静默 ——
  所以光看日志很难确认「没违规」还是「没跑」。这个脚本直接调真代码来区分。

★ 快照必须**照抄引擎 `_invariant_snapshot()` 的字段**，尤其是
  `initial_risk`：漏掉它会让 I3 把「字段缺失」误报成「1R 不是有限正数」，
  于是一个正确的实现在诊断里显得像坏的。
  （第一版就犯了这个错 —— 诊断工具自己也得对，否则它只会制造假警报。）
"""
from ai_trader.trading import invariants as I
from ai_trader.trading.position_guard import GuardConfig

ENTRY, QTY, USER_STOP = 59587.0, 0.001, 58500.0
#: 正确口径：用户在 58500 的真实止损 → 1R = 1087 点 × 0.001
RIGHT_1R = abs(ENTRY - USER_STOP) * QTY


def _slot(**kw):
    """线上那笔人工仓的完整槽位（字段与引擎快照对齐）。"""
    s = {"side": "long", "qty": QTY, "entry": ENTRY, "stop": 0.0,
         "user_stop": USER_STOP, "r_dist": 1087.0,
         "initial_risk": RIGHT_1R, "liq": 58100.0}
    s.update(kw)
    return s


def run(name, snap):
    vs = I.check(snap)
    print("%-26s %s" % (name, I.summary(vs)))
    for v in vs:
        print("    " + v.line())


base = dict(price=59600.0, guard_cfg=GuardConfig(), skip_reachability=True)

run("线上当前(已修好)", I.Snapshot(adopted=_slot(), **base))
run("事故A 派生止损写回", I.Snapshot(adopted=_slot(stop=58622.774), **base))
run("事故B 重启恢复旧止损", I.Snapshot(
    adopted=_slot(stop=58622.774, user_stop=USER_STOP), **base))
run("事故D 看不见用户止损", I.Snapshot(
    adopted=_slot(user_stop=0.0, r_dist=0.0,
                  initial_risk=abs(ENTRY - 58100.0) * QTY / 2.5), **base))
run("事故E 名义金额当1R", I.Snapshot(
    adopted=_slot(initial_risk=ENTRY * QTY, r_dist=0.0), **base))
run("事故F 还挂着我们的单", I.Snapshot(
    adopted=_slot(),
    own_stop_orders=(("AI-SL-1796024235367", 58622.774),), **base))
run("用户自己的aos_单不算违规", I.Snapshot(
    adopted=_slot(),
    own_stop_orders=(("aos_mBW4FzigEhHkA3l4OAgn", USER_STOP),), **base))

print("I5 探针命中:", I.probe_actions())
print("I5 违规:", I._check_i5_reachability() or "无（全分支可达）")

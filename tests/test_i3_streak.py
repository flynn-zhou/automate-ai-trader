# -*- coding: utf-8 -*-
"""I3 的致命判定：溯源 + 同一轮重算 + 连续 3 轮（T168，2026-12-07 用户裁决）。

## 现场

生产两次报「致命」，都是接管/合并后**同一轮**的瞬时态：

  10:32:28  1R 22.114821 vs 止损档 8.500000   （2.60 倍，差 160.2%）
  14:19:46  1R 15.540000 vs 止损档 24.195000  （0.64 倍，差 35.8%）

14:19:46 那次，id=104 是 14:19:45 落账的 —— **只隔 1 秒**。
此后 25 分钟未再复现 → 下一轮桥接自己修好了。

引擎 12-02 的注释里已经写过这个形状：合并接管后 entry 变了，
而 r_dist / initial_risk 还是按旧 entry 算的派生值。

## 用户裁决（三件事）

  ① 溯源：文案要能看出两个操作数各自的来历（以前只有「两个数不一致」，
     查不出是谁旧了 —— 这正是两次都查不实的原因）
  ② 同一个轮次内重算 initial_risk（不是等下一轮桥接）
  ③ 连续 3 轮都报才升 FATAL，只报 1 轮就自愈的降 WARN

★ 判据本身**不动**：T165 删掉 MFE 之后，人工仓还靠 2R 分批止盈，
  而 2R 完全依赖 1R —— 1R 错了那条止盈会静默死亡。所以它必须仍是致命，
  只是「什么时候算致命」要改。
"""
from ai_trader.trading import invariants as INV
from ai_trader.trading.position_guard import GuardConfig

ENTRY = 59900.0
QTY = 0.001
USER_STOP = 59200.0


def _snap(r_dist=700.0, initial_risk=None, entry=ENTRY, qty=QTY,
          user_stop=USER_STOP):
    if initial_risk is None:
        initial_risk = r_dist * qty
    return INV.Snapshot(
        adopted={'side': 'long', 'qty': qty, 'entry': entry, 'stop': 0.0,
                 'user_stop': user_stop, 'r_dist': r_dist,
                 'initial_risk': initial_risk, 'liq': 58100.0},
        price=entry, guard_cfg=GuardConfig())


def _i3(snap):
    return [v for v in INV.check(snap) if v.code == 'I3']


# ------------------------------------------------------- 1. 连续 3 轮才致命

def test_第一轮只提示不致命():
    """★★ 事故回归：14:19:46 那条「致命」离落账只隔 1 秒。"""
    got = _i3(_snap(r_dist=765.98))          # 1R 与 |entry-stop| 不符
    assert got, '不符却没报，这条闸就废了'
    assert got[0].severity == INV.WARN, (
        '第 1 轮就喊致命 → 合并接管后必刷一条假致命，人很快学会无视它')


def test_连续三轮才升致命():
    snap = _snap(r_dist=765.98)
    sevs = []
    for _ in range(3):
        got = _i3(snap)
        sevs.append(got[0].severity if got else None)
    assert sevs == [INV.WARN, INV.WARN, INV.FATAL], (
        '连续轮次的严重度递进不对：%r' % (sevs,))


def test_自愈后计数归零():
    """中间好了一轮，就得从第 1 轮重新数 —— 「连续」是字面意思。"""
    snap = _snap(r_dist=765.98)
    for _ in range(2):
        _i3(snap)
    # 这一轮 1R 与止损档一致（桥接修好了）
    snap.adopted['initial_risk'] = abs(ENTRY - USER_STOP) * QTY
    assert not _i3(snap), '修好了还在报'
    # 又坏了 → 必须从头数，不许继承之前的 2 轮
    snap.adopted['initial_risk'] = 765.98 * QTY
    got = _i3(snap)
    assert got[0].severity == INV.WARN, (
        '自愈后没有归零 → 攒够 3 轮就永久致命，而问题早就没了')


def test_仓位变化当轮归零重数():
    """合并接管/加仓/部分平仓的**同一轮**：entry 或 qty 刚变，
    此时 1R 还没跟上是**预期的**，不该延续上一轮的计数。
    """
    snap = _snap(r_dist=765.98)
    for _ in range(2):
        _i3(snap)
    # 加仓：qty 变了（1R 肯定还没跟上）
    snap.adopted['qty'] = 0.002
    got = _i3(snap)
    assert got[0].severity == INV.WARN, (
        '仓位刚变就接着数 → 加仓后立刻刷一条致命')


# ------------------------------------------------------------- 2. 溯源

def test_文案要说清1R的来历():
    """用户裁决 ①：两个操作数各自的来历必须印出来。

    没有它就只知道「不一致」，查不出是谁旧了 —— 这正是两次查不实的原因。
    """
    got = _i3(_snap(r_dist=765.98))
    d = got[0].detail
    for need in ('entry', 'qty', 'user_stop', 'R 来源', '连续'):
        assert need in d, '文案缺 %r：%r' % (need, d)
    assert 'initial_risk' in d, '没说 1R 是从哪个来源取的：%r' % (d,)


def test_来源退化时要标出来():
    """没有 initial_risk 时是从 r_dist×qty 回的 —— 必须标，
    因为「缓存值」和「当场算」的可信度不同。
    """
    got = _i3(_snap(r_dist=765.98, initial_risk=0.0))
    assert 'r_dist' in got[0].detail, (
        '从 r_dist 回退取值却没标出来：%r' % (got[0].detail,))


def test_文案保留原有的倍数与百分比():
    'T168 只加溯源，不许把 12-02 修好的「几倍/百分比」又丢掉。'
    d = _i3(_snap(r_dist=765.98))[0].detail
    assert '倍' in d and '%' in d, d


# ------------------------------------------------------------- 3. 不许误伤

def test_一致时不报也不计数():
    snap = _snap(r_dist=700.0)               # r_dist×qty = 0.7 = 真实风险
    for _ in range(5):
        assert not _i3(snap), '1R 与止损档一致却在报'
    assert snap.i3_streak == {}, '一致时不该留下计数'


def test_策略仓不走这条对账():
    '这条对账只针对接管仓（人工仓），策略仓有自己的 1R 口径。'
    snap = INV.Snapshot(
        pos={'side': 'long', 'qty': QTY, 'entry': ENTRY, 'stop': 59200.0,
             'initial_risk': 999.0},
        price=ENTRY, guard_cfg=GuardConfig())
    got = [v for v in INV.check(snap)
           if v.code == 'I3' and '不一致' in v.detail]
    assert not got, '策略仓被套上了人工仓的对账口径'

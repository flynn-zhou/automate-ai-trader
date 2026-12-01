"""账户镜像：新鲜度判据、快照、归属。

这个文件守的是整个账户模块最核心的一条区分：

    「读不到」 ≠ 「没有」
    「安静」  ≠ 「失联」

把这两组混成一个数字（改造前的 `available_margin()` 返回 `-1.0`），
就会把「查不到」说成「没钱」，然后一路追错方向。
"""
from __future__ import annotations

import pytest

from ai_trader.account import events as EV
from ai_trader.account import policy as P
from ai_trader.account import provenance
from ai_trader.account.mirror import (AccountMirror, check_data_ts,
                                      evaluate_fresh)


# --------------------------------------------------------------- 时间戳可信度

def test_时间戳倒退判为缓存回放():
    """形态 3 的唯一可靠判据：**回到过去**。

    交易所给的 updateTime 如果比我们上一轮已经见过的还旧，说明这份响应
    比手里的还老 —— 那才是缓存回放的真实特征。
    """
    ok, why = check_data_ts(new_ts=1000, last_ts=5000, now_ms=9000)
    assert not ok and why == "data_old"


def test_时间戳超前判为异常():
    ok, why = check_data_ts(new_ts=99_000, last_ts=0, now_ms=1000,
                            skew_ms=P.DATA_TS_FUTURE_SKEW_MS)
    assert not ok and why == "data_future"


def test_端点不带时间戳时不假装能判断():
    """沉默比编一个结论好。`updateTime` 缺失就跳过这项判断。"""
    ok, why = check_data_ts(new_ts=0, last_ts=5000, now_ms=9000)
    assert ok and why == ""


def test_时间戳原地不动是正常的_账户安静不等于失联():
    """**这条是反假警报的关键。**

    `/fapi/v2/account` 的 `updateTime` 是「最后一次账户变动」的时间。
    账户一整天没动，它就是 24 小时前 —— 而数据完全新鲜。
    如果用「updateTime 老了 = 陈旧」判，一天会报几十次，人很快学会无视它。
    """
    now = 1_000_000_000
    m = AccountMirror()
    assert m.apply_account({"updateTime": now - 86_400_000,
                            "totalWalletBalance": 117.0,
                            "availableBalance": 52.72}, now)
    m.note_poll_ok(now)
    snap = m.snapshot(now)
    assert snap["stale"] is False, (
        "账户 24 小时没变动被误判成陈旧 —— 这正是会让警报失去意义的误报")
    assert snap["available"] == pytest.approx(52.72)


# --------------------------------------------------------------- 综合新鲜度

def test_从没成功过不算新鲜():
    stale, why, _deg = evaluate_fresh(now_ms=1000, last_ok_ts=0,
                                      interval_s=45, stream_ok=False,
                                      stream_last_ts=0)
    assert stale and why == "never_synced"


def test_最后成功太老判轮询超时_抓活着但卡住():
    """形态 2：task 没死（done() 为 False），但 await 永不返回。"""
    stale, why, _deg = evaluate_fresh(now_ms=200_000, last_ok_ts=0,
                                      interval_s=45, stream_ok=False,
                                      stream_last_ts=0)
    assert stale and why == "never_synced"
    stale, why, _deg = evaluate_fresh(now_ms=200_000, last_ok_ts=1,
                                      interval_s=45, stream_ok=False,
                                      stream_last_ts=0)
    assert stale and why == "poll_timeout", (
        "超过 3×周期没成功必须判陈旧，否则「活着但卡住」永远抓不到")


def test_推流断了但轮询正常只是降级_不是陈旧():
    """★ 这两件事必须分开报。

    混成一个「账户不可信」，推流抖一下就和真的失联看起来一样，
    警报失去分级意义。
    """
    now = 500_000
    stale, why, deg = evaluate_fresh(now_ms=now, last_ok_ts=now - 1_000,
                                     interval_s=45, stream_ok=False,
                                     stream_last_ts=now - P.STREAM_STALE_MS - 1)
    assert stale is False, "轮询还新鲜，不该判陈旧"
    assert why == "stream_degraded"
    assert deg is True


def test_推流刚断还没到阈值时一切正常():
    now = 500_000
    stale, why, deg = evaluate_fresh(now_ms=now, last_ok_ts=now - 1_000,
                                     interval_s=45, stream_ok=False,
                                     stream_last_ts=now - 1_000)
    assert (stale, why, deg) == (False, "", False)


# --------------------------------------------------------------- 快照

def test_快照是同步的且包含界面要的全部字段():
    m = AccountMirror()
    now = 1_700_000_000_000
    m.apply_account({"updateTime": now - 100, "totalWalletBalance": 117.0,
                     "totalUnrealizedProfit": -10.06,
                     "availableBalance": 52.72,
                     "totalOpenOrderInitialMargin": 0.0}, now)
    m.apply_positions([{"symbol": "BTCUSDT", "positionAmt": "-0.02",
                        "entryPrice": 59000.0, "markPrice": 59640.0,
                        "unRealizedProfit": -12.8,
                        "liquidationPrice": 0.0, "leverage": 21}])
    m.note_poll_ok(now)
    snap = m.snapshot(now)
    assert snap["equity"] == pytest.approx(106.94), "权益必须=余额+浮盈亏"
    assert snap["available"] == pytest.approx(52.72)
    assert snap["stale"] is False
    assert snap["age_ms"] == 0
    pos = snap["positions"][0]
    assert pos["side"] == "SHORT" and pos["qty"] == pytest.approx(0.02)
    for k in ("ts", "balance", "unrealized", "equity", "available",
              "open_order_margin", "stale", "stale_reason", "age_ms",
              "data_ts", "positions", "orders"):
        assert k in snap, "界面契约缺字段 %s" % k


def test_零持仓不出现在快照里():
    m = AccountMirror()
    m.apply_positions([{"symbol": "BTCUSDT", "positionAmt": "0",
                        "entryPrice": "0", "markPrice": "0",
                        "unRealizedProfit": "0", "liquidationPrice": "0",
                        "leverage": "21"}])
    assert m.snapshot(1000)["positions"] == []


def test_强制置陈旧后快照立刻带原因():
    m = AccountMirror()
    now = 1_700_000_000_000
    m.apply_account({"updateTime": now, "totalWalletBalance": 1.0}, now)
    m.note_poll_ok(now)
    assert m.snapshot(now)["stale"] is False
    m.mark_stale("loop_crashed")
    snap = m.snapshot(now)
    assert snap["stale"] is True and snap["stale_reason"] == "loop_crashed"


# --------------------------------------------------------------- 推流健康

def test_推流连着但没有事件不算降级():
    """★ 2026-12-01 生产暴露：安静账户被挂了常年的「推流降级」。

    `touch_stream()` 只在解析出事件后调；一个没有成交、没有资金费、
    没有挂单变化的账户本来一条事件都不会有。把「没有说话」当成「坏了」，
    界面就永远显示降级 —— 和 `POLL_STALE` 那次误报同一个错误。
    """
    now = 500_000
    m = AccountMirror()
    m.note_poll_ok(now)
    m.note_stream_up()                     # 握手成功，但一条事件都没收到
    stale, why, deg = evaluate_fresh(now_ms=now, last_ok_ts=now,
                                     interval_s=45, stream_ok=m.stream_ok(),
                                     stream_last_ts=m.stream_last_ts())
    assert stale is False and deg is False, (
        "连着但安静的推流被判成降级（reason=%s）" % why)


def test_推流断了才算降级():
    now = 500_000
    m = AccountMirror()
    m.note_stream_up()
    m.note_stream_down()
    m._stream_last_ts = now - P.STREAM_STALE_MS - 1
    stale, why, deg = evaluate_fresh(now_ms=now, last_ok_ts=now,
                                     interval_s=45, stream_ok=m.stream_ok(),
                                     stream_last_ts=m.stream_last_ts())
    assert deg is True and why == "stream_degraded"


def test_快照里stale_reason与stale不许自相矛盾():
    """`stale=false` 而 `stale_reason=stream_degraded` 会让只读其中一个字段的
    客户端做出相反判断 —— 一个字段不许同时表达两件事。"""
    m = AccountMirror()
    now = 1_700_000_000_000
    m.apply_account({"updateTime": now, "totalWalletBalance": 92.7}, now)
    m.note_poll_ok(now)
    m.note_stream_up()
    snap = m.snapshot(now)
    assert snap["stale"] is False
    assert snap["stale_reason"] == "", (
        "不陈旧却带着陈旧原因（%r）—— 会被读成「有问题」"
        % snap["stale_reason"])


def test_stream连接成功后必须把镜像标记为健康():
    """光有 `note_stream_up()` 不算数：得证明连接成功那条路径真的调了它。

    ★ 这个断言用 AST 而不是跑真连接：`UserDataWS.run()` 是个永不返回的
      重连循环，测试里起它会引入一堆时序不确定性。而这里要守的事实很窄 ——
      「握手成功之后有没有通知镜像」。静态检查足够，且不会假绿
      （改成 `pass` 或改成 `note_stream_down()` 都会让它红）。
    """
    import ast
    import inspect
    from ai_trader.account import stream as ST
    src = inspect.getsource(ST.UserDataWS)
    tree = ast.parse("\n".join(
        _strip_one_indent(src).splitlines()))
    names = [n.func.attr for n in ast.walk(tree)
             if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)]
    assert "note_stream_up" in names, (
        "连接成功却没通知镜像 —— 安静账户会永远显示「推流降级」")
    assert "note_stream_down" in names, "断开时没通知镜像"


def _strip_one_indent(src: str) -> str:
    lines = src.splitlines()
    pad = min((len(l) - len(l.lstrip())) for l in lines if l.strip())
    return "\n".join(l[pad:] if l.strip() else l for l in lines)


# --------------------------------------------------------------- 推流应用

def test_推流更新要先取旧值再应用_否则差永远是零():
    """顺序错了会让所有 BALANCE_CHANGED 静默消失。"""
    m = AccountMirror()
    m.apply_account({"updateTime": 1, "totalWalletBalance": 117.0,
                     "availableBalance": 50.0}, 1_000_000)
    prev_bal, prev_pos = m.stream_state()
    assert prev_bal == pytest.approx(117.0)
    msg = {"e": "ACCOUNT_UPDATE", "E": 1_000_100,
           "a": {"m": "FUNDING_FEE",
                 "B": [{"a": "USDT", "wb": "116.9588"}],
                 "P": []}}
    evs = EV.from_account_update(msg, prev_bal, prev_pos)
    assert len(evs) == 1 and evs[0].kind == EV.BALANCE_CHANGED
    assert "FUNDING_FEE" in evs[0].text
    assert evs[0].payload["delta"] == pytest.approx(-0.0412, abs=1e-6)
    m.apply_stream_update(msg)
    assert m.stream_state()[0] == pytest.approx(116.9588)


def test_推流持仓没变就不发事件_防止噪声埋掉真事件():
    """币安每笔订单动作后都推 ACCOUNT_UPDATE，不去重会刷屏。"""
    msg = {"e": "ACCOUNT_UPDATE", "E": 1,
           "a": {"m": "ORDER", "B": [],
                 "P": [{"s": "BTCUSDT", "pa": "-0.02", "ep": "59000",
                        "up": "-12.8"}]}}
    evs = EV.from_account_update(msg, 117.0,
                                 {"BTCUSDT": -0.02})     # 数量没变
    assert evs == [], "持仓没变却发了事件 —— 真事件会被埋掉"


# --------------------------------------------------------------- 归属

def test_归属只认账本_不认字符串前缀():
    cid = "AI-pend-abc123"
    assert provenance.classify(cid, set()) == provenance.SYSTEM, (
        "过渡期允许前缀作线索（第 3 期删除）")
    assert provenance.classify(cid, {cid}) == provenance.SYSTEM


def test_账本命中时判定与前缀无关():
    """★ 第 3 期的目标状态：前缀完全退出判定。

    这里用一条**不带 AI- 前缀**但记在账本里的单，证明账本优先。
    """
    cid = "mybot-00042"
    assert provenance.classify(cid, {cid}) == provenance.SYSTEM


def test_人工单aos前缀判为人工():
    for cid in ("aos_mjkqhAO77hwbHd9tiAcN", "aos_coin_AtUQrwM0kikvv3u85WVr",
                "aos_jZE1mQhsfRj4lOo92xqh"):
        assert provenance.classify(cid, set()) == provenance.MANUAL, cid


def test_没有_client_id_的单不可能是我们的():
    assert provenance.classify("", set()) == provenance.MANUAL


def test_用途推断只用于显示():
    assert provenance.guess_purpose("AI-pend-1") == "开仓"
    assert provenance.guess_purpose("AI-SL-1") == "止损"
    assert provenance.guess_purpose("aos_x") == "人工"

def test_本地事件不传ts也不落到1970():
    """★ 2026-12-01 上线后发现：`local_event` 的 `ts` 默认 0，
    调用方一漏传就落库成 `ts=0` —— 界面证据带显示 1970 年，
    时间轴对它毫无意义。

    一次漏传就是一次静默的数据损坏，所以缺省语义改成「现在」。
    """
    import time

    from ai_trader.account import events as EV

    ev = EV.local_event(EV.LEDGER_DRIFT, "x")
    assert ev.ts > 0, "本地事件没传 ts 就落成 0（1970）"
    assert abs(ev.ts - int(time.time() * 1000)) < 10_000
    # 显式传入必须被尊重（既有调用方全靠它）
    assert EV.local_event(EV.LEDGER_DRIFT, "x", ts=12345).ts == 12345
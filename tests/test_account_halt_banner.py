# -*- coding: utf-8 -*-
"""账户页必须把「硬停」摆在最显眼的位置（2026-12-01 用户要求）。

用户原话：

> 硬停后的状态放在 web 端显眼的位置，让我能容易看到

在此之前，硬停的唯一可见入口是飞书通知（会滚走）和 `/api/guard`（要另外去敲）。
用户当天是**通过交易停摆**才发现的 —— 一个能停掉整个系统的状态，
却只能靠"感觉不对劲"来发现，这不合逻辑。

本文件钉三件事：
  1. 数据层：`guard_status()` 真的把闸状态交出来，且**读失败不抛**
     （这一格坏了不该把整页打成 500）。
  2. 接线：`main.py` 必须注入 provider（不注入 → 页面永远显示"未知"）。
  3. 首帧：`account_hello` 就带 guard，不能只靠节拍（节拍只在队列空闲时发）。
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _svc(tmp_path):
    from types import SimpleNamespace

    from ai_trader.account.service import AccountService

    cfg = SimpleNamespace(
        store=SimpleNamespace(path=str(tmp_path / "market.db")),
        market=SimpleNamespace(http_proxy=""))

    class _Ex:
        async def _req(self, *a, **k):
            raise RuntimeError("no network in test")

    return AccountService(cfg, _Ex(), hub=SimpleNamespace(publish=lambda m: None),
                          store_path=str(tmp_path / "account.db"),
                          enable_stream=False)


def test_没注入provider时明确说不知道(tmp_path):
    """★ 关键：`known=False` 而不是 `halted_hard=False`。

    「我读不到闸状态」和「闸没停」是两件事。前者渲染成"没事"，
    就是把「看不见」伪装成「正常」——本项目反复付代价的那类错误。
    """
    svc = _svc(tmp_path)
    st = svc.guard_status()
    assert st == {"known": False}, st


def test_注入了provider就把闸状态交出来(tmp_path):
    svc = _svc(tmp_path)
    svc.guard_provider = lambda: {"halted_hard": True,
                                  "halt_reason": "实盘对账不一致",
                                  "halt_kind": "mismatch",
                                  "release_in_days": None}
    st = svc.guard_status()
    assert st["known"] is True
    assert st["halted_hard"] is True
    assert st["halt_reason"] == "实盘对账不一致"
    # state() 也要带上，/api/account/state 才有得返回
    assert svc.state()["guard"]["halted_hard"] is True


def test_provider抛异常时不影响整页(tmp_path):
    """闸状态读不出来 → 返回 known=False，绝不让 /api/account/state 变 500。

    这一格的用途是「让我看见」。它自己坏掉，也不该把整页打掉 ——
    那会让人连账户数字都看不到（比少一个横幅糟得多）。
    """
    svc = _svc(tmp_path)

    def _boom():
        raise RuntimeError("guard 崩了")
    svc.guard_provider = _boom
    st = svc.guard_status()
    assert st == {"known": False}
    assert svc.state()["snapshot"] is not None      # 整页数据仍然可用


def test_main_必须注入guard_provider():
    """接线检查。不注入 → 生产上 `guard_status()` 永远 known=False，
    横幅永远不出现，而用户以为"系统没停"。

    ★ 为什么盯源码而不是跑 main()：`main()` 要真连交易所。
      这个仓库的老账是「函数写好了但没人调」，只有这种结构断言拦得住。
    """
    src = open(os.path.join(ROOT, "ai_trader", "main.py"), encoding="utf-8").read()
    assert "account.guard_provider" in src, (
        "main.py 没有把 guard 快照注入账户服务 —— "
        "账户页的硬停横幅在生产上永远不会出现")


def test_ws首帧就带guard():
    """★ 只靠节拍下发不够：节拍在 `q.get` 超时（队列空闲）时才发。

    开仓动作多、事件不断的时候队列一直不空闲，页面可能很久收不到节拍。
    而「系统已经不交易了」这件事必须在**首帧**就说清楚。
    另外 account_hello 是唯一的首帧消息，漏了它就要等到下一次空闲。

    ★ 必须检查**每一处** account_hello：这条测试第一版只查第一处，
      而第一处是「账户模块未启用」的分支 —— 真分支漏了 guard 照样绿。
      两个分支都要带（未启用时必须是 known=False，不是省略字段）。

    ★ 判据必须是「调了 `guard_status()`」而不是「出现了 "guard" 这个键」：
      变异门禁当场抓到过 —— 把 `acct.guard_status()` 换成常量
      `{"known": False}`，"guard" 这个键还在，测试照样全绿。
      而那个变异正是最危险的一种：字段在、值永远是"不知道"，
      横幅永远不出现，看起来"没写错"。
    """
    src = open(os.path.join(ROOT, "ai_trader", "ws_server.py"),
               encoding="utf-8").read()
    n_hello = src.count('"account_hello"')
    assert n_hello >= 2, "预期两处（启用/未启用），实际 %d" % n_hello
    pos = -1
    for _i in range(n_hello):
        pos = src.index('"account_hello"', pos + 1)
        seg = src[pos:pos + 900]
        assert '"guard"' in seg, (
            "有一处 account_hello 没带 guard（第 %d 处）：页面要等节拍才知道"
            "系统已硬停，而节拍只在队列空闲时才发" % (_i + 1))
    # 至少有一处（启用分支）必须是**真的去取**当前闸状态。
    # 判据必须落在**同一段**里：`acct.guard_status()` 在节拍里也出现，
    # 用全文搜索的话，把首帧那处换成常量照样绿（变异门禁抓到过）。
    pos = -1
    while True:
        pos = src.find('"account_hello"', pos + 1)
        if pos < 0:
            break
        seg = src[pos:pos + 900]
        if "snapshot\": {}" in seg:          # 「未启用」分支
            continue
        assert "acct.guard_status()" in seg, (
            "启用分支的 account_hello 里的 guard 是常量而不是 "
            "`acct.guard_status()` —— 字段在、值永远是「不知道」，"
            "横幅永远不出现")
        break
    j = src.index('"account_beat"')
    seg2 = src[j:j + 1400]
    assert '"guard"' in seg2, "account_beat 没带 guard：硬停状态不会实时更新"
    assert "acct.guard_status()" in seg2, (
        "account_beat 里的 guard 是常量而不是实时取值")


def test_页面有硬停横幅且比stale带更靠前():
    """视觉优先级：硬停必须排在 stale 之前（更靠上、更重）。

    stale = 数据旧了，数字本身在提示你；
    硬停 = 系统不交易了，而屏幕上一切都看起来正常。
    """
    html = open(os.path.join(ROOT, "ai_trader", "web", "templates",
                             "dash_account.html"), encoding="utf-8").read()
    i_halt = html.index('id="acct-halt-band"')
    i_stale = html.index('id="acct-stale-band"')
    assert i_halt < i_stale, "硬停横幅必须排在 stale 带之前（更靠上）"
    for el in ("acct-halt-title", "acct-halt-reason",
               "acct-halt-meta", "acct-halt-fix"):
        assert 'id="%s"' % el in html, "硬停横幅缺元素 %s" % el

    css = open(os.path.join(ROOT, "ai_trader", "web", "static",
                            "account.css"), encoding="utf-8").read()
    assert "#acct-halt-band" in css
    # z-index 必须高于 stale 带（6）与 HUD，否则会被压在下面看不见
    seg = css[css.index("#acct-halt-band {"):]
    seg = seg[:seg.index("}")]
    z = int(seg.split("z-index:")[1].split(";")[0].strip())
    assert z > 6, "硬停横幅 z-index=%d 会被 stale 带盖住" % z


def test_js_每帧重画硬停而不是只画一次():
    """硬停是**状态**不是事件：只画一次的话，人错过那一瞬间就再也看不见，
    而屏幕上的数字会继续正常跳动。

    钉法：`renderHaltBand` 必须被 `refreshHud`（每 200ms 跑一次）调用。
    """
    js = open(os.path.join(ROOT, "ai_trader", "web", "static",
                           "account.js"), encoding="utf-8").read()
    assert "renderHaltBand()" in js
    i_hud = js.index("function refreshHud() {")
    i_next = js.index("function ", i_hud + 10)
    assert "renderHaltBand()" in js[i_hud:i_next], (
        "renderHaltBand 没有被 refreshHud 调用 —— 硬停横幅不会实时刷新")

    # guard 状态必须**直接赋值**（状态会解除）：合并/取 max/仅在停着时赋值，
    # 都会让横幅在解除后一直挂着。
    # ★ 判据必须是**整行精确匹配**：只查 `S.guard = msg.guard` 是子串，
    #   把它包进 `if (msg.guard.halted_hard) ...` 里照样通过（变异门禁抓到过）。
    i_beat = js.index("function applyBeat(")
    seg = js[i_beat:js.index("function ", i_beat + 10)]
    line = 'if (msg.guard && typeof msg.guard === "object") S.guard = msg.guard;'
    assert line in seg, (
        "节拍里的 guard 不是无条件直接赋值 —— 硬停解除后横幅会一直挂着。"
        "实际写成了：%r" % ([l.strip() for l in seg.splitlines()
                              if "S.guard" in l],))

"""人工单的账本行退休（T213，2026-12-09）。

生产实测的缺陷：2026-12-01 的「纳管」把用户手工单登记成 MANUAL/NEW，
但**没有任何路径让它退休** —— 用户撤单/成交/过期之后，账本里永远是 NEW。
3 天里 49 张 aos_* 停在 NEW（只有 3 张 CANCELED），ghost 集合只增不减，
LEDGER_DRIFT 每天 32~62 条，而「已挂额度」也一直是错的。

这组测试盯三件事：**该退休的退休**、**不该退休的绝不退休**、**退休了不刷屏**。
"""
import pytest


def _svc(tmp_path, ledger, alive, fresh=True):
    """造一个只关心漂移扫描的服务。`fresh=False` 用来模拟挂单簿不新鲜。"""
    from types import SimpleNamespace

    from ai_trader.account.service import AccountService

    cfg = SimpleNamespace(
        store=SimpleNamespace(path=str(tmp_path / "market.db")),
        market=SimpleNamespace(http_proxy=""))
    ex = SimpleNamespace()

    async def _req(*a, **k):
        raise RuntimeError("no network in test")
    ex._req = _req
    svc = AccountService(cfg, ex, hub=SimpleNamespace(publish=lambda m: None),
                         store_path=str(tmp_path / "account.db"),
                         enable_stream=False)
    for row in ledger:
        svc.store.ledger_upsert(
            client_id=row["client_id"], origin=row["origin"],
            purpose="engine", thesis_id="", symbol="BTCUSDT",
            side="BUY", otype="LIBERAL" if False else "LIMIT", qty=0.5,
            price=100.0, stop_price=0.0, reduce_only=False,
            status=row["status"], ts=1, raw={})
    svc.mirror.apply_orders([
        {"client_id": c, "status": "NEW", "symbol": "BTCUSDT"} for c in alive
    ])
    svc.mirror.apply_account({
        "updateTime": int(__import__("time").time() * 1000),
        "totalWalletBalance": 1000.0})
    if fresh:
        # 只有真正成功的一轮轮询才会推进新鲜度（note_poll_ok 只能由 poller 调）。
        svc.mirror.note_poll_ok()
    return svc


def test_人工单撤掉后账本行被退休(tmp_path):
    """核心缺陷：用户撤了单，账本不能永远说它还活着。"""
    svc = _svc(tmp_path, [{"client_id": "aos_A", "origin": "MANUAL",
                          "status": "NEW"}], alive=[])
    out = svc.verify_invariants()
    assert out["manual_retired"] == ["aos_A"]
    assert out["ghost"] == [], "退休之后它不该再算幽灵"
    assert out["ok"] is True
    assert svc.store.ledger_row("aos_A")["status"] == "GONE"


def test_退休不删行且保留原始字段(tmp_path):
    """撤单历史是审计证据；退休只改状态，不许抹掉「这张单多大、什么价」。"""
    svc = _svc(tmp_path, [{"client_id": "aos_A", "origin": "MANUAL",
                          "status": "NEW"}], alive=[])
    svc.verify_invariants()
    row = svc.store.ledger_row("aos_A")
    assert row["status"] == "GONE"
    assert float(row["qty"]) == 0.5, "退休把 qty 抹掉了 —— 变成一条没内容的残行"
    assert float(row["price"]) == 100.0


def test_挂单簿陈旧时不许退休(tmp_path):
    """★ 最危险的一种写法：stale 时 exchange_alive 是空的，
    照此退休会把用户**还挂着**的单全判死 —— 比不修更糟。
    """
    svc = _svc(tmp_path, [{"client_id": "aos_A", "origin": "MANUAL",
                          "status": "NEW"}], alive=[], fresh=False)
    out = svc.verify_invariants()
    assert out["manual_retired"] == []
    assert out["ghost"] == ["aos_A"], "不新鲜时它仍然要作为幽灵被看见"
    assert svc.store.ledger_row("aos_A")["status"] == "NEW", (
        "挂单簿不新鲜却把人工单判死了 —— 用户还挂着的单会被系统当已撤")


def test_从未成功同步过不许退休(tmp_path):
    """一次成功轮询都没有（age_ms = -1）→「交易所没有挂单」只是不知道。

    ★ 这里刻意不调 note_poll_ok：镜像从没成功过，挂单视图是空的，
      而空视图与「真的没有任何挂单」长得一模一样。拿它退休，
      会把账本里所有人工单一次性抹掉。
    """
    from types import SimpleNamespace

    from ai_trader.account.service import AccountService

    cfg = SimpleNamespace(
        store=SimpleNamespace(path=str(tmp_path / "market.db")),
        market=SimpleNamespace(http_proxy=""))
    ex = SimpleNamespace()

    async def _req(*a, **k):
        raise RuntimeError("no network in test")
    ex._req = _req
    svc = AccountService(cfg, ex, hub=SimpleNamespace(publish=lambda m: None),
                         store_path=str(tmp_path / "account.db"),
                         enable_stream=False)
    svc.store.ledger_upsert(client_id="aos_A", origin="MANUAL",
                            purpose="engine", thesis_id="", symbol="BTCUSDT",
                            side="BUY", otype="LIMIT", qty=0.5, price=100.0,
                            stop_price=0.0, reduce_only=False,
                            status="NEW", ts=1, raw={})
    out = svc.verify_invariants()
    assert out["manual_retired"] == []
    assert svc.store.ledger_row("aos_A")["status"] == "NEW"


def test_账户响应没有_updateTime_也照样能退休(tmp_path):
    """★ 生产踩到的坑（2026-12-09 上线后诊断）：

    本交易所这个账户的 `/fapi/v2/account` **不返回 updateTime**，
    于是镜像的 data_ts 恒为 0。第一版守卫要求 data_ts > 0，结果
    「一个看起来很谨慎的条件」把整个修复静默关掉了 —— 线上表现是
    ghost 依旧 20 张、MANUAL_ORDER_RETIRED 一条不发。

    新鲜度的正确判据是「最近一次成功同步距今多久」（age_ms），
    它已经完整表达了「有没有成功同步过」，data_ts 是多余的第二个来源。
    """
    from types import SimpleNamespace

    from ai_trader.account.service import AccountService

    cfg = SimpleNamespace(
        store=SimpleNamespace(path=str(tmp_path / "market.db")),
        market=SimpleNamespace(http_proxy=""))
    ex = SimpleNamespace()

    async def _req(*a, **k):
        raise RuntimeError("no network in test")
    ex._req = _req
    svc = AccountService(cfg, ex, hub=SimpleNamespace(publish=lambda m: None),
                         store_path=str(tmp_path / "account.db"),
                         enable_stream=False)
    svc.store.ledger_upsert(client_id="aos_A", origin="MANUAL",
                            purpose="engine", thesis_id="", symbol="BTCUSDT",
                            side="BUY", otype="LIMIT", qty=0.5, price=100.0,
                            stop_price=0.0, reduce_only=False,
                            status="NEW", ts=1, raw={})
    svc.mirror.apply_orders([])          # 挂单簿：确实没有单
    svc.mirror.note_poll_ok()            # 但这一轮同步是成功的
    assert svc.facts().orders_fresh is True, (
        "账户不返回 updateTime 就让 orders_fresh 恒为 False —— "
        "整个退休逻辑被静默关掉（正是上线后遇到的）")
    out = svc.verify_invariants()
    assert out["manual_retired"] == ["aos_A"]
    assert svc.store.ledger_row("aos_A")["status"] == "GONE"

def test_SYSTEM的幽灵不许自动退休(tmp_path):
    """SYSTEM 单从挂单簿消失**可能是成交**；拿「不在簿上」写死它，
    会把一笔真成交判成撤单（那是 pending_fill_unbooked 的领域）。
    """
    svc = _svc(tmp_path, [{"client_id": "AI-pend-1", "origin": "SYSTEM",
                          "status": "NEW"}], alive=[])
    out = svc.verify_invariants()
    assert out["manual_retired"] == [], "系统单被当成人工单退休了"
    assert out["ghost"] == ["AI-pend-1"], "系统单的幽灵必须继续被看见"
    assert svc.store.ledger_row("AI-pend-1")["status"] == "NEW"


def test_退休之后不刷屏(tmp_path):
    """退休是一次性收敛：第二轮开始 ghost 为空、签名清空、不再发事件。"""
    svc = _svc(tmp_path, [{"client_id": "aos_A", "origin": "MANUAL",
                          "status": "NEW"}], alive=[])
    svc.verify_invariants()
    n1 = len([e for e in svc.recent(50) if e["kind"] == "MANUAL_ORDER_RETIRED"])
    for _ in range(4):
        out = svc.verify_invariants()
        assert out["manual_retired"] == []
        assert out["ghost"] == []
    n2 = len([e for e in svc.recent(50) if e["kind"] == "MANUAL_ORDER_RETIRED"])
    assert n1 == n2 == 1, "同一次退休被反复上报（%d → %d）" % (n1, n2)
    drift = [e for e in svc.recent(50) if e["kind"] == "LEDGER_DRIFT"]
    assert drift == [], "退休之后不该再报账本漂移"


def test_人工单还在簿上时不退休(tmp_path):
    """反方向：单还挂着（交易所也报它活着）→ 绝不能退休。"""
    svc = _svc(tmp_path, [{"client_id": "aos_A", "origin": "MANUAL",
                          "status": "NEW"}], alive=["aos_A"])
    out = svc.verify_invariants()
    assert out["manual_retired"] == []
    assert out["alive"] == ["aos_A"]
    assert svc.store.ledger_row("aos_A")["status"] == "NEW"


def test_误退休后交易所再报它活着会自愈(tmp_path):
    """★ 万一某轮挂单簿抖动把还在的单误退休了，**下一轮必须自己长回来**。

    机制：退休只写 GONE，不删行；下一轮交易所再报这张单 → 它落进
    unknown（交易所活、账本不活）→ 纳管走 ledger_upsert 覆盖回 NEW。
    这条契约不成立的话，一次抖动就会让账本永远少一张真实在挂的单。
    """
    svc = _svc(tmp_path, [{"client_id": "aos_A", "origin": "MANUAL",
                          "status": "NEW"}], alive=[])
    assert svc.verify_invariants()["manual_retired"] == ["aos_A"]
    assert svc.store.ledger_row("aos_A")["status"] == "GONE"

    # 交易所又报它活着（抖动过去了 / 用户重挂了同一张）
    svc.mirror.apply_orders([{"client_id": "aos_A", "status": "NEW",
                             "symbol": "BTCUSDT"}])
    svc.mirror.note_poll_ok()
    out = svc.verify_invariants()
    assert out["manual_registered"] == ["aos_A"], "没有自愈 —— 账本少了一张在挂的单"
    row = svc.store.ledger_row("aos_A")
    assert row["status"] == "NEW"
    assert row["origin"] == "MANUAL", "自愈时归属被改成 SYSTEM 了"


def test_淹没在500行之外的人工单仍能被退休(tmp_path):
    """★ 第二层缺陷（2026-12-09 上线后实测发现）：

    `ledger_view()` 是「最近 500 行」的时间窗视图。生产账本 1134 行，
    154 张自称活着的人工单里 **150 张落在 500 名之外** —— 漂移扫描
    根本看不见它们，于是它们永不退休、永不被人发现。
    一个为了省内存的 LIMIT 静默地把正确性截断了。

    这条测试把「老的人工单 + 600 行新流水」摆出来：用 ledger_view(500)
    它落在窗口外（看不见），用 ledger_alive_view() 它必须在窗口内。
    """
    svc = _svc(tmp_path, [], alive=[], fresh=False)
    # 老的人工单：最早更新 → 一定落在「最近 500 行」之外
    svc.store.ledger_upsert(client_id="aos_OLD", origin="MANUAL",
                            purpose="人工", thesis_id="", symbol="BTCUSDT",
                            side="BUY", otype="LIMIT", qty=0.5, price=100.0,
                            stop_price=0.0, reduce_only=False,
                            status="NEW", ts=1, raw={})
    # 600 行更新的历史流水（把老的挤出时间窗）
    for i in range(600):
        svc.store.ledger_upsert(client_id="AI-old-%d" % i, origin="SYSTEM",
                                purpose="engine", thesis_id="", symbol="BTCUSDT",
                                side="SELL", otype="LIMIT", qty=0.1, price=100.0,
                                stop_price=0.0, reduce_only=False,
                                status="FILLED", ts=1000 + i, raw={})
    # 前提自证：它确实被时间窗挡住了（否则这条测试测不到那个缺陷）
    assert "aos_OLD" not in svc.store.ledger_view(500), (
        "前提不成立：aos_OLD 还在 ledger_view 的窗口内，测不到那个缺陷")
    assert "aos_OLD" in svc.store.ledger_alive_view(), (
        "活单视图漏掉了它 —— 那它永远不会被退休")

    svc.mirror.apply_orders([])
    svc.mirror.note_poll_ok()
    out = svc.verify_invariants()
    assert out["manual_retired"] == ["aos_OLD"], (
        "被 LIMIT 挡在窗口外的幽灵单没有被退休")
    assert svc.store.ledger_row("aos_OLD")["status"] == "GONE"

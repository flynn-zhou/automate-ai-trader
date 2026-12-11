"""实盘执行器（币安 USDT-M 永续）。

设计原则只有一条：**不信任下单返回值，只信任交易所的持仓状态。**

k-trader 的教训是"下单接口返回成功"和"仓真的开了"是两件事：网络超时、
精度被拒、只减仓标志生效，都会让回报看起来成功。这里的做法是：
下单 -> 立刻查真实持仓 -> 和期望比对 -> 不符就立刻反向平掉并熔断。
钱在交易所里，唯一可信的事实是持仓查询的结果。
"""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import math
import time
from typing import List, Optional, Tuple
from urllib.parse import urlencode

import aiohttp

from .base import (CANCELED, FAILED, FILLED, GONE, CancelReport, Executor,
                     FillResult, PendingOrder)

logger = logging.getLogger(__name__)


#: 会被下成**条件单（Algo Order）**的 order_type。
#:
#: ★★ 2026-12-10（T224）用户原话：
#:     「生产有一条 47870.8 的挂单，但是在执行链路看不到？我想取消来着！」
#:   查下去那张单是我们自己挂的 SELL STOP（clientAlgoId=AI-pend-…），
#:   它躺在 /fapi/v1/openAlgoOrders 里，普通 openOrders 查不到 ——
#:   于是执行链路显示不出「这张计划在交易所上对应哪张单」。
#:
#: ★ 判据只准从这里出：下单（`LiveExecutor._algo_needs_price`）与展示
#:   （执行链路）必须问同一个函数。两处各写一份 `== "STOP"` 迟早漂，
#:   而漂的表现正是「界面说普通单、交易所上是条件单」。
ALGO_ORDER_TYPES = ("STOP",)


def is_algo_order_type(order_type: str) -> bool:
    """这个 order_type 会被下成条件单吗？（下单与展示共用的唯一判据）"""
    return (order_type or "").strip().upper() in ALGO_ORDER_TYPES

#: 认定成交归属时，往回找挂单的时间跨度。
#:
#: ★ 为什么是 7 天而不是「成交时间前 1 分钟」（2026-12-02 生产事故）：
#:   用户手工挂的限价单可以在交易所上挂几天才成交，下单时间远早于成交时间。
#:   窗口太窄 → 那张单查不到 clientOrderId → 成交判 unknown → 硬停，
#:   而 mismatch 永不自动解除。7 天是 `/fapi/v1/allOrders` 单次跨度上限。
_ORDER_LOOKBACK_MS = 7 * 86400 * 1000
#: allOrders 单次请求允许的最大时间跨度（币安硬限制 7 天）。
_ORDER_CHUNK_MS = 7 * 86400 * 1000
#: 一次归属查询最多发几个 allOrders 请求（对账链路里，不能打光配额）。
_ORDER_MAX_REQUESTS = 6
#: allOrders 查不到时，最多再逐笔问多少张单。
_ORDER_MAX_LOOKUPS = 12


class LiveError(RuntimeError):
    pass


class LiveExecutor(Executor):
    supports_pending = True
    supports_fill_history = True

    name = "live"

    def __init__(self, feed, cfg, api_key: str, api_secret: str,
                 base: str = "https://fapi.binance.com", proxy: str = ""):
        self.feed = feed
        self.cfg = cfg
        self._key = api_key
        self._secret = api_secret
        self._base = base.rstrip("/")
        self._proxy = proxy or None
        self._session: Optional[aiohttp.ClientSession] = None
        self._spec_cache = None
        self._lev_set = 0.0
        #: 已设成**整数倍**的杠杆。缓存比较用这个而不是浮点，
        #: 否则 22.90 与 22.97 会被判成"变了"而重复打接口，
        #: 且日志会说设成了 23（round）而实际是 22（详见 set_leverage）。
        self._lev_set_int = 0
        self.halted: str = ""          # 非空 = 已熔断，不再开仓
        # 熔断置位时刻 + 自动过期时长，理由与 spot.py 的 _maybe_clear_halt 完全一致：
        # 熔断只该拦开仓，不该拦平仓；否则一次瞬态核对失败就让止损失效，
        # 而 halted 没人清除，等于 7x24 运行必须靠人工重启才能恢复。
        self.halted_ts: float = 0.0
        self.halt_ttl_s: float = 600.0
        self._transport = None         # 测试注入点：(method, path, params, signed) -> dict

    # ---------------- HTTP ----------------
    async def _sess(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=12),
                connector=aiohttp.TCPConnector(limit=4, ttl_dns_cache=300),
            )
        return self._session

    async def close(self) -> None:
        if self._session and not self._session.closed:
            await self._session.close()

    def _sign(self, params: dict) -> str:
        qs = urlencode(params)
        sig = hmac.new(self._secret.encode(), qs.encode(), hashlib.sha256).hexdigest()
        return qs + "&signature=" + sig

    async def _req(self, method: str, path: str, params: Optional[dict] = None,
                   signed: bool = True):
        p = dict(params or {})
        body = ""
        headers = {}
        if signed:
            p["timestamp"] = int(time.time() * 1000)
            p["recvWindow"] = 5000
            body = self._sign(p)
            headers = {"X-MBX-APIKEY": self._key}
        elif p:
            body = urlencode(p)
        # 允许注入假传输层：实盘逻辑必须能在没有真钱的情况下被测试
        if self._transport is not None:
            return await self._transport(method, path, p, signed)
        try:
            s = await self._sess()
            url = self._base + path
            if method == "GET":
                async with s.get(url + ("?" + body if body else ""),
                                 headers=headers, proxy=self._proxy) as r:
                    txt = await r.text()
                    if r.status != 200:
                        raise LiveError("HTTP %s %s: %s" % (r.status, path, txt[:300]))
                    return json.loads(txt)
            # 撤单必须用 DELETE。原来这里只有 GET / 其它，所有非 GET 请求都
            # 走 POST —— 撤单会被发成 "POST /fapi/v1/order?...&orderId=..."
            # 而币安对这个组合的解读是「新建一张市价单」，**不是撤单**。
            # 结果就是：想撤单却开了个反向仓，而且 HTTP 200 看不出来。
            fn = s.delete if method == "DELETE" else s.post
            async with fn(url + ("?" + body if method == "DELETE" and body else ""),
                          data=(None if method == "DELETE" else body),
                          headers=headers, proxy=self._proxy) as r:
                txt = await r.text()
                if r.status != 200:
                    raise LiveError("HTTP %s %s: %s" % (r.status, path, txt[:300]))
                return json.loads(txt)
        except LiveError:
            raise
        except Exception as e:
            raise LiveError("网络失败 %s: %s" % (path, e))

    # ---------------- 交易规格 ----------------
    async def spec(self) -> dict:
        """数量步长/最小数量/最小名义/价格步长。下错精度的单会被直接拒绝。"""
        if self._spec_cache:
            return self._spec_cache
        d = await self._req("GET", "/fapi/v1/exchangeInfo", signed=False)
        sym = self.cfg.trading.symbol
        for x in d.get("symbols", []):
            if x.get("symbol") != sym:
                continue
            f = {y["filterType"]: y for y in x.get("filters", [])}
            lot = f.get("LOT_SIZE", {})
            mkt = f.get("MARKET_LOT_SIZE", {})
            prc = f.get("PRICE_FILTER", {})
            notional = f.get("MIN_NOTIONAL", {})
            self._spec_cache = {
                "step": float(lot.get("stepSize") or mkt.get("stepSize") or 0.001),
                "min_qty": float(lot.get("minQty") or 0.001),
                "tick": float(prc.get("tickSize") or 0.1),
                "min_notional": float(notional.get("notional") or notional.get("minNotional") or 5.0),
                "qty_precision": int(x.get("quantityPrecision", 3)),
                "price_precision": int(x.get("pricePrecision", 1)),
                # 与 SpotExecutor.spec() 保持同一套键。
                # 少这两个键的实际代价：tools/preflight_live.py 里
                # spec["base"] 直接 KeyError，体检跑到「资金」一节就崩，
                # 而前面每一节都显示 GO —— 看起来像「几乎通过」。
                "base": x.get("baseAsset", "BTC"),
                "quote": x.get("quoteAsset", "USDT"),
            }
            return self._spec_cache
        raise LiveError("找不到交易对规格 %s" % sym)

    def round_qty(self, qty: float, step: float) -> float:
        """向下取整到步长。宁可小一点，也不能超——超了就是拒单。"""
        if step <= 0:
            return qty
        n = int(round(qty / step, 9) // 1)
        return round(n * step, 10)

    # ---------------- 账户与持仓 ----------------
    async def position(self) -> dict:
        """真实持仓（唯一可信事实来源）。

        ★ 2026-11-24 BUS-D：补上 `liquidationPrice`（用户裁决「要」）。

        为什么这一行很重要：`position_guard` 的整套 P0 保命逻辑
        （"离爆仓还有几个止损宽度"）唯一的事实来源就是爆仓价。
        以前这里把它**读出来后丢掉**，于是守卫只能用配置推算出的
        `(1/杠杆 - 维持保证金)` 近似值 —— 而真实爆仓价还受逐仓/全仓、
        维持保证金率档位、未实现盈亏的影响，在极端行情下能和推算值差好几个点。

        推算值与真实值的差别不是学术问题：11-24 那次事故里，
        推算 4.0455% 而实测逐仓 4.15%、全仓 5.48%。
        用推算值判"还安全"的仓位，可能已经在真实爆仓线的危险一侧。

        `liquidationPrice` 在无仓时返回 "0"，这里统一成 float 0.0，
        调用方用 `> 0` 判有效性，不要用真假值判。

        ★ 字段是**实测**过的，不是照文档抄的。2026-11-24 用只读探针
          打了一次 `/fapi/v2/positionRisk`（真实账户，22x 逐仓），
          返回里确认存在的字段：
              symbol / positionAmt / entryPrice / liquidationPrice /
              unRealizedProfit / leverage / marginType
          而 **`maintMargin` 不存在** —— 所以这里不取它。
          （一度写过 `p.get("maintMargin", 0)`，那是一行永远返回 0 的
            死字段：看起来"守卫可以核对维持保证金"，实际上是凭空捏造。
            这类"装成数据源"的假字段比缺字段更危险。）
        """
        d = await self._req("GET", "/fapi/v2/positionRisk",
                            {"symbol": self.cfg.trading.symbol})
        for p in (d if isinstance(d, list) else [d]):
            amt = float(p.get("positionAmt", 0) or 0)
            if abs(amt) > 0:
                return {"qty": amt,
                        "entry": float(p.get("entryPrice", 0) or 0),
                        "side": "long" if amt > 0 else "short",
                        # ★ 真实爆仓价（标记价口径）。0 = 交易所未给出。
                        "liq_price": float(p.get("liquidationPrice", 0) or 0),
                        # 未实现盈亏：逐仓下它会影响真实爆仓价随浮盈移动
                        "unrealized": float(
                            p.get("unRealizedProfit", 0) or 0)}
        return {"qty": 0.0, "entry": 0.0, "side": "", "liq_price": 0.0,
                "unrealized": 0.0}

    async def mark_price(self) -> float:
        """交易所权威标记价（premiumIndex.markPrice）。

        **用途：记账与风控口径，不是止损复核。**

        ★ A2（2026-11-25 交易域审查）：这个 docstring 以前写着
          "引擎在触发止损时会用本方法复核一次" —— 那句话现在**是错的**，
          止损复核已经改用 `last_trade_price()`（见那个方法的说明）。
          为什么必须改：币安 STOP/STOP_MARKET 的触发口径是
          `workingType=CONTRACT_PRICE`（最新成交价），不是标记价；
          而本地触发价也来自成交。拿标记价去复核一张按成交价触发的止损，
          在快跌时会得出"本地已触发、交易所未触发"，于是判成"行情陈旧"
          并且**拒绝平仓** —— 恰好在最该平的那一秒。

          标记价仍是这里该用的东西：平仓记账要用权威价，
          不能让一个偏掉的成交价污染账本（`_adopted_close` 的兜底价用它）。

        端点选择：用 /fapi/v1/premiumIndex 而不是 /fapi/v1/ticker/price ——
        前者与强平/风控同一口径，剧烈波动时不会与真实结算价偏离。
        """
        d = await self._req("GET", "/fapi/v1/premiumIndex",
                            {"symbol": self.cfg.trading.symbol}, signed=False)
        px = float((d or {}).get("markPrice", 0) or 0)
        if px > 0:
            return px
        return float(getattr(self.feed, "last_price", 0.0) or 0.0)

    async def equity(self) -> dict:
        """账户权益快照。**顺带把真实爆仓价带回来。**

        ★ A3（2026-11-25 交易域审查）：这里本来就已经调了一次
          `position()`（为了拿 `position_qty` 做按账截断），而
          `position()` 会返回 `liquidationPrice`。也就是说：
          **每个 tick 都已经付过这次 HTTP 的钱了**，但爆仓价被丢掉，
          于是 P0（离爆仓还有几个止损宽度，唯一的保命判断）只能去
          读一个 5 分钟 TTL 的缓存。

          22 倍杠杆下这笔账很清楚：4.05% 的爆仓距离、1.6% 的止损，
          「爆仓价」在 5 分钟里能因为总权益变动而挪动好几个百分点
          （11-24 实测同一笔仓逐仓 4.15% / 全仓 5.48%）。
          最该新鲜的一个数字，反而是链上最旧的一个。

          所以这里把 `liq_price` 一起返回，调用方（`_step`）用它喂缓存，
          正常运行时再也不需要为爆仓价单独发一次请求。
        """
        d = await self._req("GET", "/fapi/v2/account")
        bal = float(d.get("totalWalletBalance", 0) or 0)
        unreal = float(d.get("totalUnrealizedProfit", 0) or 0)
        pos = await self.position()
        return {"balance": round(bal, 6), "unrealized": round(unreal, 6),
                "equity": round(bal + unreal, 6),
                "position_qty": pos["qty"], "position_side": pos["side"],
                # ★ 与 `position()["liq_price"]` 同一个来源、同一次请求。
                #   0 表示交易所未给出（无仓或该字段为空），调用方用 > 0 判有效。
                "liq_price": float(pos.get("liq_price") or 0.0),
                # ★ MGN-1（2026-11-25）：**可用保证金**。
                #
                #   在这之前这个数从来没被读过一眼 —— 重要性不在于"少一个字段"，
                #   而在于「还能不能再开一张单」这个问题的答案只有交易所知道，
                #   而我们一直在靠它回 -2019 才知道不够。
                #
                #   语义（币安 USDT 本位）：`availableBalance` 已经扣掉了
                #   ①持仓占用的起始保证金 ②**所有挂着未成交委托**占用的保证金。
                #   所以「一张遗留挂单吃光余额」这件事，在这个数上直接可见，
                #   不需要我们自己去减一遍挂单占用（自己减就会有两个来源）。
                "available_balance": float(d.get("availableBalance", 0) or 0.0),
                # 仅供可观测/记账：挂单占用的那部分是多少。
                # ★ 不参与判定 —— 判据只用 available_balance 一个数。
                "open_order_margin": float(
                    d.get("totalOpenOrderInitialMargin", 0) or 0.0)}

    async def available_margin(self) -> float:
        """**可用保证金**（`availableBalance`），下单前现读。

        ★ 为什么不复用 `equity()`：它内部还要再调一次 `position()`。
          下单前的判定只需要一个数，多一次 HTTP 就多一次失败可能，
          而失败会让「够不够」变成未知 —— 未知必须按「不够」处理，
          于是白白拦掉一笔本可以下的单。

        ★ 返回 `-1.0` 表示**读不到**（网络/鉴权失败），调用方必须把它
          与「可用为 0」区分开：0 是事实（真的没钱），-1 是未知。
          这两者混成一个数，就会把「查不到」说成「没钱」。
        """
        try:
            d = await self._req("GET", "/fapi/v2/account")
        except LiveError as e:
            logger.warning("[实盘] 读可用保证金失败：%s", e)
            return -1.0
        v = (d or {}).get("availableBalance")
        if v is None:
            return -1.0
        try:
            return float(v)
        except (TypeError, ValueError):
            return -1.0

    async def last_trade_price(self) -> float:
        """交易所的**最新成交价**（`/fapi/v1/ticker/price`）。

        ★ A2（2026-11-25 交易域审查）：止损复核必须与触发价**同源**。

          触发用的是本地行情（`feed.agg.current(3000).close`，成交驱动）；
          复核原来用 `mark_price()`（`/fapi/v1/premiumIndex` 的
          markPrice —— 指数价 + 基差平滑）。两个不是同一个东西：

              快跌时 last 先到、mark 慢半拍，
              于是「本地触发、交易所未触发」→ 判成「行情陈旧」→
              **拒绝平仓**。而那正是最该平的那一秒。

          更关键的是：币安 STOP/STOP_MARKET 的默认触发口径就是
          `workingType=CONTRACT_PRICE` = **最新成交价**，不是标记价。
          用标记价去复核一张按最新成交价触发的止损，本身就对不上。

          所以复核也取最新成交价：同源之后，"两个价格不同"才真正
          等于"其中一个是陈旧的"。`mark_price()` 继续保留给记账兜底用
          （那里要的是权威价，不是可成交价）。
        """
        d = await self._req("GET", "/fapi/v1/ticker/price",
                            {"symbol": self.cfg.trading.symbol}, signed=False)
        px = float((d or {}).get("price", 0) or 0)
        if px > 0:
            return px
        # 端点拿不到就退回本地最后价 —— 调用方靠 0 判"无法确认"，
        # 所以这里只在本地也拿不到时才返回 0。
        return float(getattr(self.feed, "last_price", 0.0) or 0.0)

    async def _leverage_and_position(self):
        """查交易所当前的**杠杆**与**是否有持仓**。

        Returns:
            (leverage:int, has_position:bool)；查不到时抛异常由调用方兜。

        ★ 为什么单独查一次 `/fapi/v2/positionRisk` 而不复用 `position()`：
          `position()` 的契约是"返回持仓四件套"，里面**没有 leverage**
          这个字段。往它里面塞会导致所有调用方都要重新审一遍；
          而这里只需要两个数，单独查询语义更清楚。

        ★ 为什么不缓存：杠杆可能被人工在 App 里改过（用户 2026-11-28
          实测当前是 103x，而我们把 `_lev_set_int` 记成 55 —— 缓存不可信）。
          "当前交易所真实杠杆"只能现查。
        """
        d = await self._req("GET", "/fapi/v2/positionRisk",
                            {"symbol": self.cfg.trading.symbol})
        rows = d if isinstance(d, list) else [d]
        lev, has_pos = 0, False
        # ★ 残仓阈值（2026-11-28 用户拍板）：
        #   原来只要 `positionAmt` 非 0 就判「有仓」，于是一笔灰尘残仓
        #   （例如 0.0001）会**永久**把降杠杆挡在 `skipped_position` 上，
        #   而杠杆降不下来又会让止损落在爆仓价之外 —— 一个小数点卡死整条链。
        #   阈值取最小下单量：低于它的量在交易所侧根本平不掉，不算仓位。
        #   取不到配置时退回 1e-9（等价于「非零即有仓」的旧行为，不放大风险）。
        _min_qty = 0.0
        for _a in ("min_qty", "qty_step", "step_size"):
            try:
                _v = float(getattr(self, _a, 0.0) or 0.0)
            except (TypeError, ValueError, AttributeError):
                _v = 0.0
            if _v > 0:
                _min_qty = _v
                break
        if _min_qty <= 0:
            _min_qty = 1e-9
        for p in rows:
            if not isinstance(p, dict):
                continue
            try:
                lv = int(float(p.get("leverage") or 0))
            except (TypeError, ValueError):
                lv = 0
            if lv > 0:
                lev = lv
            try:
                amt = abs(float(p.get("positionAmt") or 0))
            except (TypeError, ValueError):
                amt = 0.0
            if amt >= _min_qty:
                has_pos = True
        return lev, has_pos

    async def set_leverage(self, lev: float) -> None:
        """把交易所杠杆设成 `lev`。**向下取整**，绝不向上。

        ★★ 为什么必须 floor（2026-11-26）：

          杠杆决定爆仓距离 ``liq_dist = (1/L − mmr) × 100%``，要求
          ``liq_dist >= 安全倍数 × 止损%``。反解出的是**连续值**：

              三引线止损 1.547% → 安全上限 22.90 倍

          若四舍五入成 23 倍：``1/23 − 0.005 = 3.848%``，
          ``3.848 / 2.5 = 1.539% < 1.547%`` → **爆仓早于止损**，
          止损单永远不会触发，仓位先被强平。

          向上取整会让「刚好算出来的安全上限」变成不安全 —— 方向正好错。
          向下取整只会让爆仓距离更远（保证金多一点），永远是安全那一侧。

        ★ 缓存比较用**取整后**的值：以前比的是取整前的 `lev`，于是
          22.90 与 22.97 会被判成"变了"而重复发请求，但两次都设成 22 ——
          白打一次接口，且日志会说设成了 23（`round`）而实际是 22。
        """
        cap = float(self.cfg.trading.max_leverage)
        want = max(1.0, min(float(lev), cap))
        # 向下取整到整数倍（交易所只认整数），且不低于 1
        as_int = int(math.floor(want))
        if as_int < 1:
            as_int = 1
        if as_int == self._lev_set_int:
            return "same"

        # ---- 有持仓时：只允许调大，绝不允许调低（2026-11-28 用户裁决） ----
        #
        # 用户原话：「有持仓的时候不要调低现有逐仓下的杠杆，不会成功的，
        #   只有调大的可能，也不一定成功！」
        #
        # 为什么调低必然失败：逐仓下杠杆一变，交易所要按**新杠杆重算**
        #   这张仓位的起始保证金。调低 = 需要更多保证金，而持仓已经把
        #   保证金占住了，余下的可用不够 → `-2028 insufficient margin balance`。
        #   这不是网络抖动，重试一万次也不会成。
        #
        # 实测（2026-11-28）：账户 103x、空仓、可用 51.60U，
        #   一张人工 LIMIT BUY 0.09 BTC @57859（名义 5207U，按 103x 占 50.6U）
        #   把可用吃光，于是每次启动都报 −2028。日志里那三条 ERROR 就是它。
        #
        # ★ 调大也**不一定**成功（可能被最大杠杆上限、保证金档位拒绝），
        #   所以这里只是"尝试"，异常仍由调用方捕获并回落 —— 不在这里吞。
        try:
            cur_lev, has_pos = await self._leverage_and_position()
        except Exception as e:                      # 查不到就不阻断原逻辑
            cur_lev, has_pos = 0, False
            logger.warning("[实盘] 查当前杠杆失败，按无持仓处理（目标 %dx）：%s",
                           int(as_int), e)

        if has_pos and cur_lev > 0 and as_int == cur_lev:
            self._lev_set_int = int(cur_lev)
            self._lev_set = float(cur_lev)
            return

        # ---- 调低杠杆的两道否决（2026-11-28 用户裁决） ----
        #
        # 用户原话：「有持仓的时候不要调低现有逐仓下的杠杆，不会成功的，
        #   只有调大的可能，也不一定成功！」
        #
        # 为什么调低必然失败：逐仓下杠杆一变，交易所要按**新杠杆重算**
        #   起始保证金。调低 = 需要更多保证金，而账户里的保证金已被
        #   **持仓或挂单**占住，余下的可用不够 →
        #   `-2028 Leverage is smaller than permitted: insufficient margin balance`。
        #   这不是网络抖动，重试一万次也不会成。
        #
        # 实测（2026-11-28）：账户 103x、**空仓**、可用 51.60U，
        #   一张人工 LIMIT BUY 0.09 BTC @57859（名义 5207U，103x 下占 50.6U）
        #   把可用吃光 → 每次启动都报 −2028。日志里那三条 ERROR 就是它。
        #
        # ★ 所以否决判据不能只看"有没有持仓"：**空仓但有挂单也一样失败**。
        #   两块都要查，否则修完 -2028 照旧。
        #
        # ★ 调大仍走原路径（也**不一定**成功），异常交给调用方捕获回落，
        #   不在这里吞掉——"没设成"必须留痕。
        skip_reason = ""
        skip_kind = ""
        if cur_lev > 0 and as_int < cur_lev:
            if has_pos:
                skip_reason = "有持仓（逐仓下调低杠杆会要求追加保证金）"
                skip_kind = "position"
            else:
                has_orders = True
                try:
                    rows = await self.open_orders()
                    has_orders = bool(rows)
                except Exception as e:
                    # 查不到挂单就按"有"处理：保守跳过，宁可保持现状
                    # 也不要在启动时反复制造 −2028 噪音。
                    logger.warning("[实盘] 查挂单失败，按有挂单处理（跳过降杠杆）：%s", e)
                if has_orders:
                    skip_reason = "有挂单占着保证金（降杠杆会要求追加保证金）"
                    skip_kind = "orders"

        if skip_reason:
            logger.info("[实盘] 不调低杠杆（当前 %dx → 目标 %dx，已跳过）：%s",
                        cur_lev, int(as_int), skip_reason)
            # 缓存记**交易所真实值**而不是目标值：下次拿目标值比较才不会再发请求，
            # 同时 `_lev_set` 对外报的是真实生效杠杆，不是"我们想要的那个"。
            self._lev_set_int = int(cur_lev)
            self._lev_set = float(cur_lev)
            # ★ 返回值让调用方能分辨"跳过原因"（2026-11-28）：
            #   下单路径在**空仓**时按用户裁决「系统优先」——
            #   `skipped_orders` 可以先撤外来占位单再重试；而
            #   `skipped_position` 绝不能撤单（撤了会制造裸仓），必须放弃。
            return "skipped_%s" % skip_kind

        await self._req("POST", "/fapi/v1/leverage",
                        {"symbol": self.cfg.trading.symbol,
                         "leverage": int(as_int)})
        self._lev_set_int = int(as_int)
        self._lev_set = float(as_int)
        if has_pos:
            logger.info("[实盘] 有持仓，尝试调高杠杆 %dx → %dx",
                        cur_lev, int(as_int))
        logger.info("[实盘] 杠杆已设置为 %dx（请求 %.2f 倍，向下取整）",
                    int(as_int), want)
        return "set"

    def _maybe_clear_halt(self) -> None:
        """让熔断自己过期（与 spot.py 同款，理由见那里的长注释）。"""
        if not self.halted:
            return
        age = time.time() - (self.halted_ts or 0.0)
        if self.halted_ts and age >= self.halt_ttl_s:
            logger.warning("[实盘] 熔断已持续 %.0f 秒，自动解除后重试；原原因：%s",
                           age, self.halted[:120])
            self.halted = ""
            self.halted_ts = 0.0

    # ---------------- 下单（verify-first） ----------------
    async def _commission_of(self, order_id: str) -> float:
        """一笔订单的真实手续费合计（计价币）。拿不到返回 0，由调用方退回估算。

        为什么不能拿 avg*qty*费率代替：永续的 maker 是 0.02%、taker 是 0.05%，
        差 2.5 倍。用户手工挂的限价单成交是 maker，我们自己的市价单是 taker，
        同一笔持仓的开、平两侧费率不同，用单一费率估必然错。
        /fapi/v1/userTrades 是唯一给出真实 commission 的地方。

        手续费被折成别的币（BNB 抵扣）时返回 0 —— 我们不做汇率换算，
        宁可退回"按 taker 估算"（偏保守），也不编一个数。
        """
        try:
            rows = await self._req("GET", "/fapi/v1/userTrades",
                                   {"symbol": self.cfg.trading.symbol,
                                    "orderId": order_id})
        except Exception as e:
            logger.warning("[实盘] 查订单 %s 的手续费失败：%s", order_id, e)
            return 0.0
        if not isinstance(rows, list) or not rows:
            return 0.0
        quote = str((self._spec_cache or {}).get("quote") or "USDT")
        total = 0.0
        for t in rows:
            asset = str(t.get("commissionAsset") or "")
            if asset and asset != quote:
                logger.warning("[实盘] 订单 %s 的手续费以 %s 计价，不换算，退回估算",
                               order_id, asset)
                return 0.0
            try:
                total += float(t.get("commission", 0) or 0)
            except (TypeError, ValueError):
                return 0.0
        return abs(total)

    async def recent_fills(self, hours: int = 168) -> list:
        """最近成交，按**时间倒序**返回：``ts/side/qty/price/client_id``。

        为什么需要它（2026-11-19，硬停调查）：`reconcile_live()` 发现
        「交易所有仓、库里没有」时，有两种完全不同的成因，而在数据库里
        长得一模一样：

          1. **用户手工开的仓** —— §13.2 的约定是：接管、不判策略出场、
             只保留熔断止损。**不许硬停**，否则用户每在手机上开一次仓，
             系统就把自己停一次（mismatch 硬停永不自动解除）。
          2. **我们自己下的单，成交回报丢了** —— 这是真故障，
             我们不知道自己的敞口，必须硬停等人看。

        唯一分得清的地方是交易所的 `clientOrderId`：我们下的单一律以
        ``AI-`` 开头（见 ``_open``/``_close`` 的 ``AI-`` 前缀），
        用户在手机 App 上下的单这一栏是空字符串。所以这里把原始成交
        交回给引擎，由引擎按**错配差额**去归类（只看差额，不看整笔持仓，
        否则系统自己正常的成交会把人工仓一起污染成「我们的」）。

        ★ 7 天上限：币安 ``/fapi/v1/userTrades`` 的 ``startTime``/``endTime``
        跨度超过 7 天直接 400，所以 hours 被夹在 168 以内。
        代价是「开了超过 7 天、一直没被对账发现」的仓归类不出来，
        会落到 conservative 的 unknown → 仍然硬停。
        """
        hours = max(1, min(int(hours or 168), 168))
        end_ms = int(time.time() * 1000)
        start_ms = end_ms - hours * 3600 * 1000
        rows = await self._req("GET", "/fapi/v1/userTrades",
                               {"symbol": self.cfg.trading.symbol,
                                "startTime": start_ms, "endTime": end_ms,
                                "limit": 1000})
        if not isinstance(rows, list):
            raise ValueError("userTrades 返回的不是列表：%r" % type(rows))
        out = []
        for t in rows:
            try:
                out.append({
                    "ts": int(t.get("time") or 0),
                    "side": str(t.get("side") or "").upper(),
                    "qty": float(t.get("qty") or 0),
                    "price": float(t.get("price") or 0),
                    # ★ userTrades 不带 clientOrderId（见 _attach_client_ids），
                    #   这里取到的必然是空，真正的归属由 order_id 反查补上。
                    "client_id": str(t.get("clientOrderId") or ""),
                    # orderId 是唯一能连回 clientOrderId 的键。
                    "order_id": t.get("orderId"),
                })
            except (TypeError, ValueError):
                # 单笔字段异常不能让整次对账失明：丢掉这一笔，
                # 归类会因为「凑不出差额」落到 unknown，仍是保守方向。
                continue
        await self._attach_client_ids(out)
        out.sort(key=lambda x: x["ts"], reverse=True)
        return out

    async def _attach_client_ids(self, fills) -> None:
        """给成交补上 `client_id`：``/fapi/v1/userTrades`` **没有这个字段**。

        ★ 2026-11-25 生产实证（真钱自检单，最贵的一次证据）：

          `/fapi/v1/userTrades` 的返回键是

              baseQty buyer commission commissionAsset id maker
              marginAsset orderId pair positionSide price qty
              quoteQty realizedPnl side symbol time

          —— **没有 `clientOrderId`**。所以原来那句
          ``"client_id": str(t.get("clientOrderId") or "")`` 永远得到空串。

          后果不是「少一个字段」，而是整条归因链反向：

            1. 我们自己的成交 → client_id="" → `classify_delta` 判 manual
            2. → 系统自己的仓被当「用户手工仓」接管（§13.2 接管、不硬停）
            3. → 挂单预期看到有仓 → 压制自己 → 永远不落账、net_r 永远 0
            4. 而「成交回报真丢了」这种必须硬停的故障，**永远不会硬停**

        正确来源是 ``/fapi/v1/allOrders``（同一窗口，实测带 `clientOrderId`）。
        用它建 `orderId -> clientOrderId` 映射再回填，一次请求。

        ★ 补不上的成交把 `client_id` 置 None（**不是**空串）：
          空串的含义是「交易所明确说这是用户手单」，None 的含义是「我们
          不知道」。下游 `classify_delta` 必须把两者分开 —— 不知道就往
          保守方向（unknown → 硬停），不能猜成 manual。
        """
        want = [f for f in fills if f.get("ts") and f.get("client_id") == ""]
        if not want:
            return
        # ★★ 2026-12-02（生产事故：手工做 T 必硬停）：窗口必须往回找挂单，
        #   不能只取「成交时间前 1 分钟」。
        #
        #   原来 start_ms = min(成交ts) - 60000。用户手工挂的限价单可以在
        #   交易所上挂几天才成交，**下单时间远早于成交时间** —— 那张单根本
        #   不在窗口里，orderId 查不到 clientOrderId，成交被判 unknown。
        #   一次手工做 T 会拆成很多笔小额成交，只要其中一笔是这样，
        #   整笔差额就判 unknown → 硬停，而 mismatch **永不自动解除**。
        #
        #   实测对照（同一账号、同一小时）：
        #     07:37 差 0.035 / 49 笔解释 → unknown → 硬停
        #     07:44 差 0.015 / 1 笔解释  → manual  → 只记事件
        #   差额越大要凑的成交越多，越容易碰上一张「早挂晚成」的单。
        end_ms = max(f["ts"] for f in want) + 1000
        start_ms = min(f["ts"] for f in want) - _ORDER_LOOKBACK_MS
        by_id = await self._orders_client_ids(start_ms, end_ms)
        misses = []
        for f in want:
            cid = by_id.get(str(f.get("order_id")))
            if cid is None:
                misses.append(f)
            else:
                f["client_id"] = cid
        # 兜底：allOrders 仍查不到的，逐笔问交易所（限次）。
        if misses:
            await self._lookup_client_ids_by_order(misses)
        # ★★ 仍然查不到归属的，必须**显式置 None**。
        #
        #   这是本次改动最容易漏、后果最坏的一格：`want` 里这些成交的
        #   `client_id` 初始值是 `""`（userTrades 本来就没有这个字段）。
        #   如果这里只是「查到就赋值、查不到就不动」，那些成交会**保持空串**
        #   —— 而空串在 `classify_delta` 里的语义是「交易所明确说这是手单」。
        #   等于把「我们不知道」当成了「不是我们的」：真漏账（我们发过单、
        #   回报丢了）将不再硬停。方向正好反了。
        #
        #   （自我审查发现：写完之后我把测试替身补齐，两个「查不到」的用例
        #    立刻报 `assert '' is None` —— 判据没生效。如果只看「查到了」的
        #    用例，这条会带着一个反向的安全洞上线。）
        for f in want:
            if f.get("client_id") == "":
                f["client_id"] = None
        unknown = sum(1 for f in want if f["client_id"] is None)
        if unknown:
            logger.warning("[实盘] %d/%d 笔成交查不到归属"
                           "（按 unknown 保守处理）", unknown, len(want))

    async def _orders_client_ids(self, start_ms: int, end_ms: int) -> dict:
        """查 ``[start_ms, end_ms]`` 内的 ``orderId -> clientOrderId`` 映射。

        ★ 两个坑都踩过，表现一模一样（成交归属未知 → 硬停），成因却是两个：

          1. **窗口太窄**：早挂晚成的限价单不在窗口里（见调用处注释）；
          2. **limit 1000 截断**：窗口够宽但单量超过一页，后面的永远查不到。

        所以这里既分块（`/fapi/v1/allOrders` 单次时间跨度上限 7 天），
        也分页（返回满 1000 条就用本批最小 `time` 往回翻）。
        请求数有硬上限：这是在对账链路里，不能为一个归属把配额打光。
        """
        out = {}
        cur_end = int(end_ms)
        reqs = 0
        while cur_end > start_ms and reqs < _ORDER_MAX_REQUESTS:
            cur_start = max(int(start_ms), cur_end - _ORDER_CHUNK_MS)
            page_end = cur_end
            while reqs < _ORDER_MAX_REQUESTS:
                try:
                    rows = await self._req(
                        "GET", "/fapi/v1/allOrders",
                        {"symbol": self.cfg.trading.symbol,
                         "startTime": cur_start,
                         "endTime": page_end, "limit": 1000})
                    reqs += 1
                except Exception as e:              # noqa: BLE001
                    # 查失败就用手上已有的部分映射；剩下的交给逐笔兜底 /
                    # unknown。绝不因为「这一次没查到」就放弃整批。
                    logger.warning("[实盘] 补成交归属失败（allOrders）：%s", e)
                    return out
                _min_t = None
                for o in (rows or []):
                    try:
                        oid = str(int(o.get("orderId")))
                        t = int(o.get("time") or 0)
                    except (TypeError, ValueError):
                        continue
                    out[oid] = str(o.get("clientOrderId") or "")
                    if t and (_min_t is None or t < _min_t):
                        _min_t = t
                # 没满一页 = 这一块查完了；最小时间没前进 = 再翻也是同一批。
                if len(rows or []) < 1000 or not _min_t or _min_t <= cur_start:
                    break
                page_end = _min_t - 1
            cur_end = cur_start - 1
        return out

    async def _lookup_client_ids_by_order(self, fills) -> None:
        """对 allOrders 查不到的成交，按 ``orderId`` 逐笔问交易所补 ``client_id``。

        ★ 为什么值得多发几次请求：查不到的唯一后果是「成交归属未知」，
          而那个后果是硬停（mismatch 永不自动解除，只能人工介入）。
          用几次请求换掉一次人工介入是划算的 —— 但**必须有上限**，
          否则一次大范围补查会把配额打光。

        ★ 查不到 / 查失败一律**保持 None**：None 的含义是「我们不知道」，
          不是「不是我们的」。这一格只能往保守方向错。

        ★ 必须按 orderId 建映射再**回填到每一笔**，不能「查一笔填一笔」：
          一张单的多次部分成交共享同一个 orderId，逐笔查既浪费配额，
          也只会填到循环里那一个 dict 上，同组的其它成交流在空串上
          （= 被判成人工仓，方向反了）。
        """
        # key=str(orderId) 用于去重；请求里仍传**原始值**（int），少一层转换。
        todo = {}
        for f in fills:
            raw = f.get("order_id")
            key = str(raw)
            if key in ("None", ""):
                continue
            if key in todo:
                continue                 # 同一张单的多笔部分成交只问一次
            todo[key] = raw
            if len(todo) >= _ORDER_MAX_LOOKUPS:
                break
        got = {}
        for key, raw in todo.items():
            try:
                cur = await self._req(
                    "GET", "/fapi/v1/order",
                    {"symbol": self.cfg.trading.symbol, "orderId": raw})
            except Exception:                # noqa: BLE001
                continue                     # 保持未知（保守）
            if not isinstance(cur, dict):
                continue
            if "clientOrderId" not in cur:
                continue                     # 形状不对：宁可未知，不猜
            got[key] = str(cur.get("clientOrderId") or "")
        for f in fills:
            cid = got.get(str(f.get("order_id")))
            if cid is not None:
                f["client_id"] = cid

    async def _fill_truth(self, r: dict, px: float, want_qty: float):
        """取真实成交量 / 成交价 / 手续费；取不到就按保守口径补齐。

        为什么必须有这一步（第 129 轮，真金白银的 bug）：
        POST /fapi/v1/order 不指定 newOrderRespType 时，币安永续返回 ACK ——
        只有 orderId/symbol/status，executedQty 和 avgPrice 都是 "0"。于是

            filled = 0  ->  fee = abs(avg * 0) * taker_fee = 0

        【每一笔】永续成交的手续费都被记成 0，方向恒定地让亏损看起来更小。
        而 qty 侥幸没错，是因为 engine._close() 里有 `fill.qty > 0` 的兜底 ——
        fee 这一侧没有任何兜底。

        生产实证（11-12 两笔，账户 292U）：
            日志 "[实盘] sell 0.000000 @ 72479.4"        <- filled=0
            trades 里 fee=0.0，两笔记成 +0.33 / +3.63
            交易所 userTrades 真实 commission 合计 6.305
            真实净额 -3.4826 / +1.1251，合计 -2.3575
            账户权益变化 294.951699 -> 292.594233 = -2.357466，完全吻合
        库里凭手续费多记了 6.32U 的"利润"，占本金 2.2%。

        三步补齐，前一步拿不到就走下一步：
          1) POST 回报（已让 newOrderRespType=RESULT，正常情况下够了）
          2) GET /fapi/v1/order?orderId=   —— 权威成交结果
          3) GET /fapi/v1/userTrades?orderId= —— 真实 commission
        第 3 步拿不到才退回"按 taker 费率估算"。估算的方向是偏保守的
        （maker 0.02% 会被按 0.05% 记）：宁可把成本记高，也绝不能记成 0。
        """
        r = r or {}
        filled = float(r.get("executedQty", 0) or 0)
        avg = float(r.get("avgPrice", 0) or 0)
        cum = float(r.get("cumQuote", 0) or 0)
        oid = str(r.get("orderId", "") or "")

        if (filled <= 0 or avg <= 0) and oid:
            try:
                q = await self._req("GET", "/fapi/v1/order",
                                    {"symbol": self.cfg.trading.symbol, "orderId": oid})
                q = q or {}
                filled = float(q.get("executedQty", 0) or 0) or filled
                avg = float(q.get("avgPrice", 0) or 0) or avg
                cum = float(q.get("cumQuote", 0) or 0) or cum
            except Exception as e:
                logger.warning("[实盘] 补查订单 %s 的成交结果失败：%s", oid, e)

        if avg <= 0 and cum > 0 and filled > 0:
            avg = cum / filled
        if avg <= 0:
            avg = float(px or 0.0)

        fee = 0.0
        if oid and filled > 0:
            fee = await self._commission_of(oid)
        if fee <= 0:
            # 成交量也拿不到时，用【请求量】当基数。这是"这次成交大概付了多少"
            # 的估算，比记 0 强得多——记 0 等于假装交易免费。
            basis = filled if filled > 0 else float(want_qty or 0)
            fee = abs(avg * basis) * float(self.cfg.trading.taker_fee)
            if filled > 0:
                logger.warning("[实盘] 订单 %s 拿不到真实手续费，按 taker %.3f%% 估算 %.6f"
                               "（maker 成交会被高估，方向偏保守）",
                               oid, float(self.cfg.trading.taker_fee) * 100, fee)
        return filled, avg, fee

    # ---------------- 真实成交 / 资金费 / K 线（第 130 轮） ----------------
    #
    # 三个接口只为一件事：把「真实持仓那一单」还原出来。
    #
    # 为什么必须走交易所，不能用本地 trades 表
    # ----------------------------------------
    # 生产实证（11-11 09:04 → 11-12 22:57）：
    #   userTrades 25 笔，实现盈亏 +109.80，手续费 -16.92，资金费 -0.30 → 净 ≈ +92.59
    #   trades 表同区间 4 条记录                                      → 净 -20.46
    # 差 113U。trades 只记「引擎经手过的」仓，用户手工来回买卖的
    # 大多数根本没进库。所以真账只能从交易所拉。

    async def user_trades(self, days_back: int = 30,
                          max_pages: int = 10) -> list:
        """交易所真实成交（逐笔含 commission），按时间升序返回。

        为什么要分页往回收：不带 startTime 时币安只返回最近 7 天。
        只取 7 天会让跨越 7 天边界的回合缺掉前半段，
        还原出来的入场价是错的——而错得很安静，不会报错。

        每页最多 7 天（币安单次时间跨度上限），最多翻 max_pages 页。
        """
        sym = self.cfg.trading.symbol
        end = int(time.time() * 1000)
        floor = end - int(days_back) * 86400 * 1000
        out: list = []
        seen: set = set()
        for _ in range(max_pages):
            start = max(floor, end - 7 * 86400 * 1000)
            rows = await self._req("GET", "/fapi/v1/userTrades",
                                   {"symbol": sym, "startTime": start,
                                    "endTime": end, "limit": 1000})
            fresh = [r for r in (rows or []) if r.get("id") not in seen]
            for r in fresh:
                seen.add(r.get("id"))
            out = fresh + out
            if not fresh or start <= floor:
                break
            end = start - 1
        out.sort(key=lambda r: (int(r.get("time") or 0), int(r.get("id") or 0)))
        return [{
            "id": int(r.get("id") or 0),
            "order_id": str(r.get("orderId") or ""),
            "ts": int(r.get("time") or 0),
            "side": str(r.get("side") or "").upper(),
            "qty": abs(float(r.get("qty") or 0.0)),
            "price": float(r.get("price") or 0.0),
            "realized_pnl": float(r.get("realizedPnl") or 0.0),
            "commission": abs(float(r.get("commission") or 0.0)),
            "asset": r.get("commissionAsset") or "",
            "maker": bool(r.get("maker")),
        } for r in out]

    async def funding_income(self, days_back: int = 30,
                             max_pages: int = 10) -> list:
        """资金费（永续持仓每 8 小时一次）。负数表示付出。

        单独拉是因为它【不在】 userTrades 里：手续费是每笔成交的，
        资金费是按持仓时长扣的。只看手续费会漏掉这部分持仓成本。
        """
        sym = self.cfg.trading.symbol
        end = int(time.time() * 1000)
        floor = end - int(days_back) * 86400 * 1000
        out: list = []
        seen: set = set()
        for _ in range(max_pages):
            start = max(floor, end - 7 * 86400 * 1000)
            rows = await self._req("GET", "/fapi/v1/income",
                                   {"symbol": sym,
                                    "incomeType": "FUNDING_FEE",
                                    "startTime": start, "endTime": end,
                                    "limit": 1000})
            fresh = [r for r in (rows or [])
                     if (r.get("tranId"), r.get("time")) not in seen]
            for r in fresh:
                seen.add((r.get("tranId"), r.get("time")))
            out = fresh + out
            if not fresh or start <= floor:
                break
            end = start - 1
        return [{"ts": int(r.get("time") or 0),
                 "income": float(r.get("income") or 0.0)} for r in out]

    async def klines_1m(self, start_ms: int, end_ms: int,
                        max_pages: int = 4) -> list:
        """1m K 线，只用来算持仓期间的 MFE/MAE。

        公开端点、不需要签名。单次上限 1500 根，所以按 1500 分钟翻页——
        一单持仓通常几分钟到几小时，一般一次就够。
        """
        sym = self.cfg.trading.symbol
        out: list = []
        # ★ 起点必须【向下取整到分钟】，否则包含入场那一刻的那根 K 线会被漏掉。
        #
        # 币安 /fapi/v1/klines 的 startTime 是"只返回 openTime >= startTime 的"，
        # 而 openTime 永远落在整分钟上。所以只要入场时刻不是整分整秒，
        # 装着入场价的那根 K 线 openTime < startTime，就被排除了。
        #
        # 后果不是"精度差一点"：持仓 20 秒的单，窗口内一根整分钟 K 线都没有，
        # 接口返回空 → MFE/MAE 算不出来 → 那一单永远没有分数。
        # 而"持仓几十秒"正是用户手工来回买卖的典型形态，等于把最该被看见的
        # 那批单排除在分析之外。长单也系统性丢掉首尾两根。
        #
        # 生产实证（第 130 轮部署后）：30 单里唯一缺 K 线的就是那笔 20 秒的单。
        cur = (int(start_ms) // 60_000) * 60_000
        end_ms = int(end_ms)
        for _ in range(max_pages):
            if cur > end_ms:
                break
            rows = await self._req("GET", "/fapi/v1/klines",
                                   {"symbol": sym, "interval": "1m",
                                    "startTime": cur, "endTime": end_ms,
                                    "limit": 1500}, signed=False)
            if not rows:
                break
            out.extend(rows)
            last = int(rows[-1][0])
            if last <= cur:
                break
            cur = last + 60_000
        return [[int(r[0]), float(r[2]), float(r[3])] for r in out]

    async def market_order(self, side: str, qty: float, reason: str = "",
                           reduce_only: bool = False,
                           client_id: str = "") -> FillResult:
        """市价单（平仓/止损）。`client_id` 是**成交归属的唯一凭证**。

        ★ 2026-11-25 为什么必须能传（真钱自检单查出来）：
          这里原来不下发 `newClientOrderId`，于是币安给这张单自己生成一个
          随机 id（实测 `8sgedyZgQSvDXiO9Sn1luN`）。成交归因按 `AI-`
          前缀认领，认不到 → 我们自己砸出去的市价单成交被判成
          **用户手工仓**。而市价单正是平仓和止损 —— 认错方向比认不出更糟：
          一笔止损成交会被当成人手单接管，然后 §13.2 的规矩接管仓不判策略
          出场，等于止损失效。
          「我们不知道自己平了仓」是必须硬停的故障，绝不能静默接管。
        """
        self._maybe_clear_halt()
        if self.halted and not reduce_only:
            return FillResult(ok=False, reason="已熔断：" + self.halted)
        if self.halted and reduce_only:
            # 熔断期间放行减仓。拒绝平仓的后果是止损失效、敞口无上限，
            # 比「账目暂时不准」危险得多；而且永续下单前已按真实持仓截断，
            # 放行减仓不会造成反向开仓。
            logger.warning("[实盘] 熔断期间放行减仓（%s）：%s", side, self.halted[:80])
        spec = await self.spec()
        qty = self.round_qty(qty, spec["step"])
        if qty <= 0:
            return FillResult(ok=False, reason="数量取整后为 0（step=%.6f）" % spec["step"])

        before = await self.position()
        px = self.feed.last_price or 0.0
        if px and not reduce_only and qty * px < spec["min_notional"]:
            return FillResult(ok=False,
                              reason="名义 %.2fU < 最小 %.2fU" % (qty * px, spec["min_notional"]))

        params = {"symbol": self.cfg.trading.symbol, "side": side.upper(),
                  "type": "MARKET", "quantity": ("%.*f" % (spec["qty_precision"], qty)),
                  # ★ 不传这个，币安永续默认返回 ACK：executedQty/avgPrice 都是 "0"。
                  #   RESULT 才会带回真实成交量与成交均价（见 _fill_truth 的长注释）。
                  "newOrderRespType": "RESULT"}
        if reduce_only:
            params["reduceOnly"] = "true"
        if client_id:
            params["newClientOrderId"] = client_id
        try:
            r = await self._req("POST", "/fapi/v1/order", params)
        except LiveError as e:
            logger.error("[实盘] 下单失败 %s %.6f: %s", side, qty, e)
            return FillResult(ok=False, reason=str(e)[:200])

        filled, avg, fee = await self._fill_truth(r, px, qty)

        # 关键一步：不信返回值，用真实持仓核对
        await asyncio.sleep(0.35)
        after = await self.position()
        signed = qty if side.lower() == "buy" else -qty
        expected = before["qty"] + signed
        tol = max(spec["step"], abs(expected) * 0.02)
        if abs(after["qty"] - expected) > tol:
            msg = ("持仓核对失败：期望 %+.6f，实际 %+.6f（下单前 %+.6f，成交回报 %.6f）"
                   % (expected, after["qty"], before["qty"], filled))
            logger.critical("[实盘] %s", msg)
            # 立刻把仓位拉回下单前的状态，然后熔断
            try:
                back = -after["qty"]
                if abs(back) > 0:
                    await self._req("POST", "/fapi/v1/order", {
                        "symbol": self.cfg.trading.symbol,
                        "side": "SELL" if back < 0 else "BUY", "type": "MARKET",
                        "quantity": "%.*f" % (spec["qty_precision"], abs(back)),
                        "reduceOnly": "true"})
            except Exception:
                logger.critical("[实盘] 回滚平仓也失败，需人工介入", exc_info=True)
            self.halted = msg
            self.halted_ts = time.time()
            return FillResult(ok=False, reason=msg)

        # fee 已在 _fill_truth 里取到【真实 commission】或保守估算。
        # 原来这里是 abs(avg * filled) * taker_fee —— filled 为 0 时直接归零，
        # 这就是 11-12 那两笔手续费整体消失的原因。
        logger.info("[实盘] %s %.6f @ %.1f 费 %.6f 持仓 %+.6f (%s)",
                    side, filled, avg, fee, after["qty"], reason[:40])
        return FillResult(ok=True, price=avg, qty=filled, fee=fee,
                          order_id=str(r.get("orderId", "")),
                          status="filled", reason=reason)

    # ---------------- 挂单（限价 / 止损） ----------------
    #
    # ★ 这一组方法**刻意不**复用 market_order 那条「发单 → sleep 0.35s →
    #   核对真实持仓 → 对不上就回滚平仓 + 熔断」的路。原因是判据不成立：
    #   未成交的挂单，持仓**本来就不该变**。用「持仓必须变」去核对，
    #   每一张正常挂单都会被判成异常，然后回滚 + 熔断 ——
    #   一个保护机制直接变成「一挂单就停机」，而且是永久停机。
    #
    #   挂单成交之后持仓怎么对账，属于启动对账（working_orders）的职责：
    #   重启时拉 openOrders + 真实持仓，两个方向都补齐。
    #
    #   仍然保留熔断语义：熔断期间不许用挂单开仓（否则熔断可被绕过），
    #   但放行 reduceOnly（止损单必须能挂上去，不然敞口没有上限）。

    _PENDING_TYPES = ("LIMIT", "STOP_MARKET", "STOP", "TAKE_PROFIT_MARKET")

    #: 必须走 **Algo Order** 端点的条件单类型。
    #:
    #: ★★ 2026-11-25 生产实测（不是猜的）：币安已把条件单从 `/fapi/v1/order`
    #:    下线，旧端点一律返回
    #:        -4120 Order type not supported for this endpoint.
    #:              Please use the Algo Order API endpoints instead.
    #:    证据：`tools/probe_algo_order.py` 在同一账户上跑出来的对照 ——
    #:        ① POST /fapi/v1/order  STOP_MARKET → HTTP 400 -4120
    #:        ② POST /fapi/v1/algoOrder（algoType=CONDITIONAL） → HTTP 200
    #:           {"algoId": 3000002442338017, "algoStatus": "NEW", ...}
    #:        ③ GET  /fapi/v1/openAlgoOrders 能看到它
    #:        ④ DELETE /fapi/v1/algoOrder?algoId= 撤得掉
    #:
    #:    后果（这一条很重要）：A1 那版「接管仓交易所侧保护单」自上线起
    #:    **一次都没挂成功过** —— 近 1 小时 1725 条 adopted_stop_order_failed，
    #:    也就是说人工仓在交易所侧从来没有保护，进程内 3 秒轮询是唯一防线。
    #:    这不是"某个接口偶尔失败"，是端点整体迁移，所以走类型分流而不是重试。
    _ALGO_TYPES = ("STOP_MARKET", "STOP", "TAKE_PROFIT_MARKET")

    @classmethod
    def _needs_algo(cls, order_type: str) -> bool:
        return (order_type or "").upper() in cls._ALGO_TYPES

    #: **限价**型条件单：除了触发价，交易所还要求给委托价 `price`。
    #:
    #: ★★ 2026-12-03 生产事故（FBK-1）：`_place_algo` 只发了 `triggerPrice`，
    #:    于是 `STOP` 单被交易所一律拒绝：
    #:        {"code":-1102,"msg":"Mandatory parameter 'price' was not sent, ..."}
    #:    后果：反包（`fbk_continue`，用 `T.ORDER_STOP`）117 天里 tag 发生
    #:    51 次、**零成交**。日志只有一行「下单失败：HTTP 400」，
    #:    看上去像"交易所抽风"，实际是这张单从第一天起就长错了参数。
    #:
    #:    为什么 `STOP_MARKET` 不受影响：市价条件单成交价由市场决定，
    #:    本来就没有"委托价"这个概念。所以这两种必须分开处理，
    #:    不能给所有条件单都硬塞 `price`（`STOP_MARKET` 会反过来被拒）。
    #:
    #:    ★ 只登记**当前真正支持**的类型。`TAKE_PROFIT`（限价止盈）不在
    #:      `_ALGO_TYPES` 里，项目也没用到它 —— 这里不预先加支持，
    #:      否则会造出"代码声称支持、实际走不到"的假分支。
    _ALGO_LIMIT_TYPES = ("STOP",)

    @classmethod
    def _algo_needs_price(cls, order_type: str) -> bool:
        # ★ 2026-12-10（T224）：判据收敛到模块级 `is_algo_order_type()`。
        #   展示层（执行链路）要回答「这张单是普通单还是条件单」，
        #   它必须问**下单那一层**同一个函数，而不是自己写 `== "STOP"`。
        #   两处各写一份迟早漂，而漂的表现是「界面写普通单、交易所上是
        #   条件单」—— 12-10 那天排查卡了两轮就是因为这个。
        return is_algo_order_type(order_type)

    @staticmethod
    def _as_algo_pending(d: dict, fallback_client: str = "") -> PendingOrder:
        """把 Algo Order 的响应/查询结果翻译成 `PendingOrder`。

        ★ 字段名**全部不同**，这是最容易写错的地方（写错了不报错，
          只会让"已挂上"被读成"没挂上"，于是每 3 秒重挂一张）：
            orderId    → algoId
            clientOrderId → clientAlgoId
            type       → orderType
            stopPrice  → triggerPrice
            status     → algoStatus（NEW / TRIGGERED / FINISHED / CANCELLED…）
            origQty    → quantity
            executedQty → actualQty
        """
        return PendingOrder(
            order_id=str(d.get("algoId", "") or ""),
            client_id=str(d.get("clientAlgoId", "") or fallback_client),
            symbol=str(d.get("symbol", "") or ""),
            side=str(d.get("side", "") or ""),
            type=str(d.get("orderType", "") or ""),
            qty=float(d.get("quantity", 0) or 0),
            executed_qty=float(d.get("actualQty", 0) or 0),
            price=float(d.get("price", 0) or 0),
            stop_price=float(d.get("triggerPrice", 0) or 0),
            # Algo 单的成交价在触发后由 `actualOrderId` 指向的真实单承载；
            # 这里没有 avgPrice 字段，保持 0 —— 调用方靠 `actual_order_id`
            # 去 /fapi/v1/order 取真实成交价（见 `_resolve_closed_slot_price`）。
            avg_price=0.0,
            status=str(d.get("algoStatus", "") or ""),
            reduce_only=bool(d.get("reduceOnly", False)),
            update_time=int(d.get("updateTime", 0) or 0),
            # 触发后指向真实订单：还原成交价只能靠它（Algo 响应本身没有均价）
            actual_order_id=str(d.get("actualOrderId", "") or ""),
        )

    @staticmethod
    def _as_pending(d: dict, fallback_client: str = "") -> PendingOrder:
        return PendingOrder(
            order_id=str(d.get("orderId", "") or ""),
            client_id=str(d.get("clientOrderId", "") or fallback_client),
            symbol=str(d.get("symbol", "") or ""),
            side=str(d.get("side", "") or ""),
            type=str(d.get("type", "") or ""),
            qty=float(d.get("origQty", 0) or 0),
            executed_qty=float(d.get("executedQty", 0) or 0),
            price=float(d.get("price", 0) or 0),
            stop_price=float(d.get("stopPrice", 0) or 0),
            avg_price=float(d.get("avgPrice", 0) or 0),
            status=str(d.get("status", "") or ""),
            reduce_only=bool(d.get("reduceOnly", False)),
            update_time=int(d.get("updateTime", 0) or 0),
        )

    def _round_px(self, px: float, spec: dict) -> float:
        tick = spec["tick"]
        if tick <= 0:
            return px
        return round(round(px / tick) * tick, spec["price_precision"])

    async def round_price(self, px: float) -> float:
        """把价格量化成**交易所会承认的那个值**（公开入口）。

        ★ 为什么需要它（2026-11-29 实测真 bug）：
          交易所按 tickSize 取整，BTCUSDT 永续是 0.1，所以
          `stop_price=62848.81` 挂上去，查回来是 **62848.80**。

          调用方如果拿「我想要的价」和「交易所查回来的价」做**精确相等**
          比较，这个比较**永远不成立**（差 0.01 ≫ 1e-9）。表现是：
          每次重启，引擎都认为"交易所那张单的参数和我要的不一样"，
          于是撤旧挂新 —— 白撤一次、白挂一次，而且中间有一段
          「仓在裸奔」的窗口。

          11-27 生产实录：同一个 `AI-SL-1795757682391` 在 13:34、15:16、15:23
          被挂了三次，后两次正好在 15:16:33 / 15:23:19 两次重启之后 3 秒。

          所以「比较价格」这件事必须走同一个量化口径，
          而不是各自 `abs(a - b) < 1e-9`。
        """
        try:
            spec = await self.spec()
        except Exception:
            return float(px)
        return self._round_px(float(px), spec)

    async def place_order(self, side: str, qty: float,
                          order_type: str = "LIMIT",
                          price: Optional[float] = None,
                          stop_price: Optional[float] = None,
                          reduce_only: bool = False,
                          client_id: str = "",
                          working_type: str = "CONTRACT_PRICE",
                          ) -> Tuple[PendingOrder, str]:
        """挂一张单。返回 (订单, 错误说明)。成功时错误说明为空串。

        不抛异常：策略层在「挂不上」和「挂上了」之间必须能区分处理，
        而且挂单失败不该让主循环崩 —— 崩了就等于策略停了但仓位还在。
        """
        self._maybe_clear_halt()
        if self.halted and not reduce_only:
            return PendingOrder(status="REJECTED"), "已熔断：" + self.halted
        if self.halted and reduce_only:
            logger.warning("[实盘] 熔断期间放行挂止损单：%s", self.halted[:80])

        order_type = (order_type or "").upper()
        side = (side or "").upper()
        if side not in ("BUY", "SELL"):
            return PendingOrder(status="REJECTED"), "方向非法：%r" % side
        if order_type not in self._PENDING_TYPES:
            return (PendingOrder(status="REJECTED"),
                    "不支持挂单类型 %r（只支持 %s）"
                    % (order_type, "/".join(self._PENDING_TYPES)))
        if order_type == "LIMIT" and not price:
            return PendingOrder(status="REJECTED"), "限价单必须给 price"
        if order_type != "LIMIT" and not stop_price:
            return PendingOrder(status="REJECTED"), "%s 必须给 stop_price" % order_type

        spec = await self.spec()
        qty = self.round_qty(qty, spec["step"])
        if qty <= 0:
            return (PendingOrder(status="REJECTED"),
                    "数量取整后为 0（step=%.6f）" % spec["step"])

        px_now = self.feed.last_price or 0.0
        if px_now and not reduce_only and qty * px_now < spec["min_notional"]:
            return (PendingOrder(status="REJECTED"),
                    "名义 %.2fU < 最小 %.2fU" % (qty * px_now, spec["min_notional"]))

        params = {"symbol": self.cfg.trading.symbol, "side": side,
                  "type": order_type,
                  "quantity": "%.*f" % (spec["qty_precision"], qty),
                  "newOrderRespType": "RESULT"}
        if order_type == "LIMIT":
            params["price"] = "%.*f" % (spec["price_precision"],
                                        self._round_px(float(price), spec))
            params["timeInForce"] = "GTC"
        if stop_price:
            params["stopPrice"] = "%.*f" % (spec["price_precision"],
                                            self._round_px(float(stop_price), spec))
            params["workingType"] = working_type
        if reduce_only:
            params["reduceOnly"] = "true"
        if client_id:
            params["newClientOrderId"] = client_id

        if self._needs_algo(order_type):
            return await self._place_algo(side, qty, order_type, stop_price,
                                          reduce_only, client_id, working_type,
                                          spec, price=price)

        try:
            r = await self._req("POST", "/fapi/v1/order", params)
        except LiveError as e:
            logger.error("[实盘] 挂单失败 %s %s %.6f: %s", order_type, side, qty, e)
            return PendingOrder(status="REJECTED"), str(e)[:200]

        o = self._as_pending(r or {}, client_id)
        logger.info("[实盘] 挂单 #%s %s %s %.6f 价 %s 触发 %s → %s",
                    o.order_id, o.side, o.type, o.qty,
                    params.get("price", "-"), params.get("stopPrice", "-"),
                    o.status)
        return o, ""

    async def _place_algo(self, side, qty, order_type, stop_price,
                          reduce_only, client_id, working_type, spec,
                          price=None):
        """条件单走 Algo Order 端点（字段名与旧端点不同，见 `_ALGO_TYPES`）。

        Args:
            price: **限价**型条件单（`STOP` / `TAKE_PROFIT`）的委托价。
                `STOP_MARKET` / `TAKE_PROFIT_MARKET` 不需要，传了也会忽略。

        ★ FBK-1（2026-12-03）：这个参数以前根本不存在 —— `place_order`
          收下 `price` 后在这里**把它丢了**，于是 `STOP` 单永远缺 `price`，
          被交易所 -1102 拒。反包 51 次 tag 零成交的全部原因。
        """
        algo = {"algoType": "CONDITIONAL",
                "symbol": self.cfg.trading.symbol,
                "side": side,
                "type": order_type,
                "quantity": "%.*f" % (spec["qty_precision"], qty),
                "triggerPrice": "%.*f" % (spec["price_precision"],
                                          self._round_px(float(stop_price), spec)),
                "workingType": working_type}
        if self._algo_needs_price(order_type):
            # ★ 委托价取调用方给的 `price`；没给就退回触发价 ——
            #   这不是"兜底凑数"，而是本项目既定的口径：
            #   `engine.py:8684` 明确写着「STOP 单按触价即市价成交的口径，
            #   price 与 stop_price 取同一个值」。
            #   宁可退到同值也不许**不发**：不发就是 -1102 拒单。
            _px = float(price) if price else float(stop_price)
            algo["price"] = "%.*f" % (spec["price_precision"],
                                      self._round_px(_px, spec))
            algo["timeInForce"] = "GTC"
        if reduce_only:
            algo["reduceOnly"] = "true"
        if client_id:
            # ★ 不是 newClientOrderId：字段名不同，混用会被静默忽略，
            #   于是重启后按 clientOrderId 查回来变成"查不到"→ 重挂第二张。
            algo["clientAlgoId"] = client_id
        try:
            r = await self._req("POST", "/fapi/v1/algoOrder", algo)
        except LiveError as e:
            logger.error("[实盘] 挂条件单失败 %s %s %.6f 触发 %s: %s",
                         order_type, side, qty, algo.get("triggerPrice"), e)
            return PendingOrder(status="REJECTED"), str(e)[:200]
        o = self._as_algo_pending(r or {}, client_id)
        logger.info("[实盘] 挂条件单 algo=%s %s %s %.6f 触发 %s → %s",
                    o.order_id, o.side, o.type, o.qty, algo.get("triggerPrice"),
                    o.status)
        return o, ""

    async def cancel_order(self, order_id: str = "", client_id: str = "",
                           symbol: Optional[str] = None) -> bool:
        """撤单。**只把「撤掉/本来就不在」算成功，已成交一律返回 False。**

        ★ 2026-12-04 生产事故把这里改对了（原来写错了）：
          旧实现 `if cur is None or not cur.working: return True` 把
          「已成交」和「已撤销」合并成同一条 return True —— 而本函数的
          docstring 早就写明「后者绝不能当撤单成功」，注释对、实现错。

          实际后果：地板单 3000002488341828 已经成交、仓位已经平了，
          这里返回 True → 上层以为「单撤了、仓还在」→ 清掉本地 oid →
          「止损已穿过」分支只打了一句「交给进程内立即平仓」的空日志 →
          3 分钟后对账才发现漏成交回报 → guard_halt 硬停 3 小时 58 分。

          要判断「成交了没有」必须看 `status`，不能只看 `working` ——
          FILLED 和 CANCELED 的 `working` 都是 False。
        """
        rep = await self.cancel_order_report(
            order_id=order_id, client_id=client_id, symbol=symbol)
        return rep.ok

    async def cancel_order_report(self, order_id: str = "",
                                  client_id: str = "",
                                  symbol: Optional[str] = None) -> CancelReport:
        """撤单并返回三态报告（CANCELED / GONE / FILLED / FAILED）。

        判别依据是交易所原生的 `status`：
            NEW / PARTIALLY_FILLED  → 还挂着 → 继续撤
            FILLED                  → ★ 已成交 → FILLED（不是撤单成功）
            CANCELED / EXPIRED / REJECTED → 不会再成交 → CANCELED / GONE
        查不到（None）→ GONE（本来就不在）。

        ★ 「查不到」为什么算 GONE 而不是 FILLED：查不到只证明单子不在
          挂单簿上，不证明它成交了。把「查不到」当成交会伪造一笔平仓，
          那是比漏记更糟的错误（账面上多出一笔不存在的平仓）。
          真要确认成交必须去查成交流水（`closed_order_by_client_id`）。
        """
        if not order_id and not client_id:
            logger.error("[实盘] 撤单既没给 order_id 也没给 client_id")
            return CancelReport(state=FAILED, detail="没给 order_id / client_id")
        sym = symbol or self.cfg.trading.symbol
        oid = order_id or client_id
        params = {"symbol": sym}
        if order_id:
            params["orderId"] = str(order_id)
        else:
            params["origClientOrderId"] = client_id
        try:
            await self._req("DELETE", "/fapi/v1/order", params)
            return CancelReport(state=CANCELED, detail="DELETE 成功")
        except LiveError as e:
            # ★ 条件单不在旧端点（2026-11-25 实测）：id 是 algoId，
            #   要发 DELETE /fapi/v1/algoOrder?algoId= 或 clientAlgoId=。
            if await self._cancel_algo(order_id, client_id, sym):
                return CancelReport(state=CANCELED, detail="按 algoId 撤成功")
            cur = await self.query_order(order_id=order_id,
                                         client_id=client_id, symbol=sym)
            if cur is None:
                logger.info("[实盘] 撤单时查不到该单（%s），按「本就不在」处理",
                            oid)
                return CancelReport(state=GONE, detail="查不到该单")
            status = str(getattr(cur, "status", "") or "").upper()
            # ★★ 2026-12-11（T244）：条件单的终态用**另一套词表**表达 ——
            #   _as_algo_pending 把 algoStatus 原样写进 status，而
            #   algoStatus ∈ NEW / TRIGGERED / FINISHED / CANCELLED，
            #   没有 "FILLED" 这个词。
            #   于是「地板单已成交」的 status 是 FINISHED，会掉进下面
            #   「未知状态 → 按不在处理」的分支被读成 GONE —— 与「撤掉了」
            #   同一个结论，仓位变了却没人记账。
            #   FINISHED 表示触发后的真实订单已执行完，actualQty>0 即成交。
            _fq_algo = float(getattr(cur, "executed_qty", 0.0) or 0.0)
            if (status == "FINISHED" and _fq_algo > 0) or status in (
                    "FILLED", "PARTIALLY_FILLED"):
                # ★★ 这里就是那个 bug 的位置：绝不能再返回「成功」。
                fq = float(getattr(cur, "executed_qty", 0.0) or 0.0)
                fp = float(getattr(cur, "avg_price", 0.0) or 0.0)
                logger.error(
                    "[实盘] 撤单发现该单**已经成交**（%s status=%s 量=%s 均价=%s）"
                    "—— 仓位已变动，调用方必须记账，不能当撤单成功",
                    oid, status, fq, fp)
                return CancelReport(state=FILLED, order=cur, filled_qty=fq,
                                    avg_price=fp,
                                    detail="已成交 status=%s" % status)
            # CANCELLED 是条件单的双 L 拼法（algoStatus），普通单是 CANCELED
            if status in ("CANCELED", "CANCELLED", "EXPIRED", "REJECTED"):
                return CancelReport(state=GONE, order=cur,
                                    detail="已是 %s" % status)
            if getattr(cur, "working", False):
                logger.error("[实盘] 撤单失败 %s: %s", oid, e)
                return CancelReport(state=FAILED, order=cur,
                                   detail=str(e)[:180])
            # 未知 status 但也不挂了：保守按「不在」处理，但要留痕
            logger.warning("[实盘] 撤单遇到未知状态 %s status=%r，按「不在」处理",
                           oid, status)
            return CancelReport(state=GONE, order=cur,
                               detail="未知状态 %r" % status)

    async def _cancel_algo(self, order_id: str, client_id: str,
                           sym: str) -> bool:
        """按 algoId / clientAlgoId 撤条件单。撤不掉返回 False（不抛）。"""
        p = {"symbol": sym}
        if order_id:
            p["algoId"] = str(order_id)
        elif client_id:
            p["clientAlgoId"] = client_id
        else:
            return False
        try:
            await self._req("DELETE", "/fapi/v1/algoOrder", p)
        except LiveError as e:
            # ★★ 2026-12-11（生产硬停根因，T244）：-2013「Order does not
            #   exist」有两种**后果完全相反**的含义 ——
            #     · 已经触发成交（algo 单从挂单簿消失） → 仓位已变，必须记账
            #     · 已经撤销 / 过期                       → 仓位未变，可以重挂
            #
            #   以前这里一律 return True（"目的达成，按撤单成功处理"），
            #   于是「已成交」被读成「撤掉了」—— 这正是 12-04 那条 bug
            #   （旧 bool 把 FILLED 也算成功）在条件单路径上的另一个入口。
            #
            #   实证（2026-12-11 07:00:45）：地板单 AI-SLP-1796943618421
            #   在 46670 成交 → 撤单走到这里 → 上层以为「单撤了、仓还在」
            #   → 市价平仓被 -2022 拒 → 对账发现「自己地板单平的、漏了回报」
            #   → CRITICAL + position_mismatch → 硬停（kind=mismatch
            #   永不自动解除），到 19:00 仍停着。
            #
            #   现在返回 False：把「到底成交了没有」交给调用方去查真实终态。
            #   cancel_order_report 会按 clientAlgoId 查 algoStatus，
            #   FINISHED 且 actualQty>0 判 FILLED，CANCELED 判 GONE。
            #   代价只是多一次查询，换的是「绝不把成交读成撤单」。
            if "-2013" in str(e) or "Order does not exist" in str(e):
                logger.info(
                    "[实盘] 条件单查不到（%s）—— 已触发成交与已撤销都可能，"
                    "不当作撤单成功，交由调用方核实终态",
                    order_id or client_id)
                return False
            logger.debug("[实盘] 撤条件单失败 %s：%s",
                         order_id or client_id, e)
            return False
        logger.info("[实盘] 已撤条件单 %s", order_id or client_id)
        return True

    async def open_algo_orders(self, symbol: Optional[str] = None
                              ) -> List[PendingOrder]:
        """交易所里还挂着的**条件单**（Algo Order）。

        ★ 必须单独拉（2026-11-25 实测）：Algo 单**不出现在**
          `/fapi/v1/openOrders` 里 —— 两个挂单簿是分开的。只看旧列表就会
          得出"没有保护单"的错误结论，然后重挂第二张。
        """
        sym = symbol or self.cfg.trading.symbol
        try:
            rows = await self._req("GET", "/fapi/v1/openAlgoOrders",
                                   {"symbol": sym})
        except LiveError as e:
            # 拉不到**不能**返回空列表：那等于告诉调用方"没有保护单"，
            # 于是每 3 秒重挂一张。抛出去让调用方按"未知"处理（保留本地记录）。
            logger.error("[实盘] 拉条件单列表失败：%s", e)
            raise
        return [self._as_algo_pending(d) for d in (rows or [])]

    async def open_orders(self, symbol: Optional[str] = None
                          ) -> List[PendingOrder]:
        """交易所里还挂着的单 —— **两个挂单簿合并**（普通 + 条件单）。"""
        sym = symbol or self.cfg.trading.symbol
        try:
            rows = await self._req("GET", "/fapi/v1/openOrders", {"symbol": sym})
        except LiveError as e:
            logger.error("[实盘] 拉挂单列表失败：%s", e)
            raise
        out = [self._as_pending(d) for d in (rows or [])]
        try:
            out.extend(await self.open_algo_orders(sym))
        except LiveError:
            # 条件单簿拉不到 → 至少把普通挂单交出去（部分真相好过没有），
            # 但要留痕：调用方据此判断"这次看到的不是全貌"。
            logger.warning("[实盘] 条件单簿不可用，本次挂单列表只有普通单")
        return out

    async def query_order(self, order_id: str = "", client_id: str = "",
                          symbol: Optional[str] = None
                          ) -> Optional[PendingOrder]:
        """查一张单的当前状态。查不到返回 None（不抛）。

        ★ 条件单要拐一次（2026-11-25 实测）：币安**没有**单张查询 Algo 单的
          接口（`GET /fapi/v1/algoOrder` 一律 -2013 / 404），只能拉
          `openAlgoOrders` 列表再按 `clientAlgoId` 匹配。
          所以这里先按普通订单查，查不到再退到条件单列表。
        """
        if not order_id and not client_id:
            return None
        sym = symbol or self.cfg.trading.symbol
        params = {"symbol": sym}
        if order_id:
            params["orderId"] = str(order_id)
        else:
            params["origClientOrderId"] = client_id
        try:
            d = await self._req("GET", "/fapi/v1/order", params)
            return self._as_pending(d or {}, client_id)
        except LiveError as e:
            logger.debug("[实盘] 普通订单查不到 %s（%s），改查条件单",
                         order_id or client_id, e)
        if not client_id:
            return None
        try:
            for o in await self.open_algo_orders(sym):
                if o.client_id == client_id:
                    return o
        except LiveError:
            return None
        # ★★ 2026-12-06（T158 生产事故）：条件单**撤销/过期之后**会从
        #   openAlgoOrders 里消失，而普通 /fapi/v1/order 根本不认识它 ——
        #   于是这张单的"真实终态"永远查不清，本地账本停在 NEW。
        #
        #   实测（不是推测）：AI-SLP-1796449815341 在交易所侧
        #   algoStatus=CANCELED（algoId=3000002500005544，updateTime 14:37:44），
        #   而本地账本一直显示 NEW，于是「账本说止损还在、交易所说已经没了」
        #   这个双源差异永远差一边。
        #
        #   上面 docstring 那句「没有单张查询条件单的接口、一律 -2013」
        #   是**错的**（2026-12-06 实测 GET /fapi/v1/algoOrder?clientAlgoId=
        #   返回完整记录，含 algoStatus 与 updateTime）。已就地改正。
        try:
            d = await self._req("GET", "/fapi/v1/algoOrder",
                                {"clientAlgoId": client_id})
        except LiveError as e:
            logger.debug("[实盘] 单查条件单也不可用 %s（%s）", client_id, e)
            return None
        if not d:
            return None
        return self._as_algo_pending(d, client_id)

    async def closed_order_by_client_id(self, client_id: str,
                                        symbol: Optional[str] = None
                                        ) -> Optional[PendingOrder]:
        """按 clientOrderId 找**已经成交**的单（含条件单触发出来的真实单）。

        用途只有一个：仓位在交易所侧消失时，反查"是谁平的、平在什么价"
        （`engine._resolve_closed_slot_price`）。

        尝试顺序（每一层都只认**精确 id 匹配**，绝不按时间/价格猜）：
          1. `GET /fapi/v1/order?origClientOrderId=` —— 普通单（含已成交）
          2. `GET /fapi/v1/allOrders` —— 兜底，处理"普通单接口查不到但确实存在"
          3. `GET /fapi/v1/openAlgoOrders` —— 还没触发的条件单

        ★ 查不到返回 None，**不猜价**：调用方退回占位记账并记风险事件，
          那笔交易的盈亏会被标记成"未定价"，而不是伪造一个 0。
        """
        if not client_id:
            return None
        sym = symbol or self.cfg.trading.symbol
        try:
            d = await self._req("GET", "/fapi/v1/order",
                                {"symbol": sym, "origClientOrderId": client_id})
            if d:
                return self._as_pending(d, client_id)
        except LiveError:
            pass
        try:
            rows = await self._req("GET", "/fapi/v1/allOrders",
                                   {"symbol": sym, "limit": 200})
            for d in (rows or []):
                if str(d.get("clientOrderId", "") or "") == client_id:
                    return self._as_pending(d, client_id)
        except LiveError as e:
            logger.debug("[实盘] allOrders 查不到 %s：%s", client_id, e)
        try:
            for o in await self.open_algo_orders(sym):
                if o.client_id == client_id:
                    return o
        except LiveError:
            pass
        return None

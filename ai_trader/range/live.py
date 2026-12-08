# -*- coding: utf-8 -*-
"""区间演化的实时推进。

为什么需要这个模块
------------------
engine.build(bars) 是纯函数，只认已收盘的 1h 桶，自己没有"定时重算"的能力。
只要没人喂数据，range_evolution 表就永远停在最后一次回填的时刻 ——
用户看到的就是"区间演化 K 线只有昨天 23 点，少了两根"。

数据从哪来（这里踩过坑，写清楚）
------------------------------
两个库各管一段，不能只读一个：
  market_range.db 的 bars_1h：回填 + 历次推进累积的 **已收盘 1h**，是历史底座（2000+ 根）。
  market.db 的 bars：实时采集的原始行情，里面有**当前还没收盘的那根 1h**。
曾经只读 market.db，那里 1h 只有 100 来根（刚上线），低于 build 需要的最小
历史长度，于是推进每次都空转、一行都不写，而且只留一条 warning —— 表面上看
服务是好的，实际区间演化根本没动。

关于"未完成的那根"
------------------
未收盘的 1h 桶每 3 秒都在变（close 就是现价），它对应的区间状态也在变。
但它不能写进历史表：历史表一旦写进一个尚未定稿的桶，收盘后实际值和表里
就不一致了，而且再也纠正不回来（只增不改）。

所以对未完成桶的做法是：作尾行附加在返回结果里交给页面（live 标记），
库里只写已收盘的桶。页面把它画成跳动的最后一根，收盘后它自然被正式写库。
"""
from __future__ import annotations

import asyncio
import logging
import os
import time
from typing import Dict, List, Optional, Sequence, Tuple

from ..market import official as _off
from .engine import build, ts8
from .store import (SRC_LOCAL, SRC_OFFICIAL, rows_from_bars,
                    rows_from_events, rows_from_states)

logger = logging.getLogger(__name__)

H1_MS = 3_600_000
# build() 需要一定历史才有意义；实测 150 个桶就能产出 states/events。
MIN_BARS = 150

#: 每次推进回写多少根已收盘 1h（见 `advance` 里 B8 的说明）。
#: 留 48 根 = 2 天：足够覆盖交易所回补，又不随库增长线性放大写量。
BARS_REWRITE_TAIL = 48

#: 每小时最多对账几根（含"上一根当时没取到"的补偿）。2 是刻意的小：
#: 对账是"补漏"，不是"重拉历史"，历史由 tools/rebuild_range_1h.py 负责。
RECONCILE_LOOKBACK = 2


def _official_enabled() -> bool:
    """`AI_OFFICIAL_1H=off` 时完全不对账（离线回放 / 单元测试用）。

    默认**开**：这条链路的权威源是交易所，关掉它就等于允许用本地聚合数据
    定价 —— 那正是要修的 bug。
    """
    return (os.environ.get("AI_OFFICIAL_1H") or "").strip().lower() not in (
        "off", "0", "none", "no", "false")


#: 最近几根已收盘 1h 的**官方**值：`{ts: (ts,o,h,l,c,v)}`。
#:
#: ★ 为什么用缓存，而不是在 `advance()` 里直接打 REST：
#:   `advance()` 在 `run_forever()` 里是**同步**调用的（同一个事件循环任务），
#:   一次 REST 超时 15s 就会把交易主循环整段卡住 —— 期间不处理行情、
#:   不检查持仓止损。所以网络 I/O 全部收敛到 `poll_official()`，
#:   它在 `run_in_executor` 里跑；`advance()` 只读这个 dict，一行网络代码都没有。
_off_cache: Dict[int, Tuple] = {}
_OFF_CACHE_KEEP = 64


def _fetch_official_1h(symbol: str, ts: int) -> Optional[Tuple]:
    """取某一根已收盘 1h 的官方 OHLCV。失败/不可用返回 None（绝不抛）。

    **只允许在 executor 线程里调用**（见 `poll_official`）——
    直接在主流程调它等于让一次网络超时阻塞整个事件循环。
    """
    try:
        got = _off.fetch_one(_off.DEFAULT_FAPI, symbol, "1h", int(ts),
                             interval_ms=H1_MS)
    except Exception as e:                     # fetch_one 内部已兜底，双保险
        logger.warning("取官方 1h 异常（t=%s）：%s", ts, e)
        return None
    return got


def last_closed_h1_ts(now_ms: int) -> int:
    """当前时刻之前**最近一根已收盘** 1h 的开盘时刻（整点毫秒）。"""
    return (int(now_ms) // H1_MS) * H1_MS - H1_MS


async def poll_official(symbol: str, interval_s: float = 60.0) -> None:
    """定期把最近几根已收盘 1h 的官方值放进缓存 —— 本模块**唯一**的网络出口。

    覆盖窗口 = 最近 `RECONCILE_LOOKBACK` 根。这不是为了省流量，而是为了
    划清责任：**在线只保证"最近这一小时是权威的"**，历史坏账由
    `tools/rebuild_range_1h.py` 整段重刷。两件事混在一起（在线补历史）
    会让每次重启都变成一次全量回填，谁也说不清某个时刻图上是什么数据。
    """
    loop = asyncio.get_running_loop()
    logger.info("1h 官方对账轮询启动: %s 每 %.0f 秒", symbol, interval_s)
    while True:
        try:
            if _official_enabled():
                last = last_closed_h1_ts(time.time() * 1000)
                for ts in (last, last - H1_MS):
                    if ts in _off_cache:
                        continue
                    got = await loop.run_in_executor(
                        None, _fetch_official_1h, symbol, ts)
                    if got is not None:
                        _off_cache[int(got[0])] = got
                        if len(_off_cache) > _OFF_CACHE_KEEP:
                            for k in sorted(_off_cache)[:-_OFF_CACHE_KEEP]:
                                _off_cache.pop(k, None)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            # 轮询挂掉绝不能带走主循环，也不能静默 —— 它挂了闸门就会一直拦计划
            logger.warning("1h 官方对账轮询出错（下轮继续）: %s", str(e)[:150])
        await asyncio.sleep(interval_s)


def reconcile_official(range_db, symbol: str,
                       closed: Sequence[Sequence]) -> List[Sequence]:
    """把最近还没对过账的已收盘 1h 换成**交易所官方**值，并返回修正后的序列。

    **纯本地操作**：只读 `_off_cache`，不发任何网络请求（理由见 `_off_cache`）。

    为什么要在这里做（而不是只在写库时做）：区间四线的边界是从 high/low
    推出来的（`range/engine.build`），所以"用哪一份高低"必须**在计算之前**
    定下来。只修库不修内存里的 `closed`，这一轮的 states 仍然是按本地聚合值
    算的 —— 图上蜡烛对了、四线却是错的，比两者都错更难查。
    """
    if not closed or not _official_enabled():
        return list(closed)

    try:
        have = {int(r[0]): (r[7] if len(r) > 7 else None)
                for r in range_db.bars_1h(symbol)}
    except Exception:
        have = {}

    by_ts = {int(b[0]): b for b in closed}
    fixed = 0
    for ts in [int(b[0]) for b in closed[-RECONCILE_LOOKBACK:]][::-1]:
        if have.get(ts) == SRC_OFFICIAL:
            continue
        got = _off_cache.get(ts)
        if got is None:
            # 轮询还没拿到这一根：本根继续用本地值，决策闸会拦住它。
            # 这里**不许**退化成"直接拉一次" —— 那就把网络塞回主循环了。
            continue
        local = by_ts.get(ts)
        if local is not None:
            # 留痕：本地聚合把振幅截断了多少。这是"数据坏了"的唯一现场证据，
            # 不打这一行，事后只能看到图不对、说不出原因。
            la = float(local[2]) - float(local[3])
            oa = float(got[2]) - float(got[3])
            if oa > 0 and la < oa * 0.8:
                logger.warning(
                    "1h 本地聚合振幅只有官方 %.0f%%（t=%s 本地 %.1f / 官方 %.1f），"
                    "已改用官方", la / oa * 100.0, ts, la, oa)
        by_ts[ts] = got
        range_db.upsert_bars_1h(symbol, rows_from_bars([got], ts8_of),
                                src=SRC_OFFICIAL)
        fixed += 1

    if fixed:
        logger.info("1h 对账：%d 根改用交易所官方值（symbol=%s）", fixed, symbol)
    return [by_ts[k] for k in sorted(by_ts)]


# 直接复用引擎的 ts8（引擎内部用的是 gmt+TZ，即北京时间）。
# 自己另写一份 utcfromtimestamp 会得到 UTC 字符串 —— 库里一半北京一半 UTC，
# 时间轴看上去"差 8 小时"，而这种错不会报任何异常。
ts8_of = ts8


def _forming_from_market(market_store, symbol: str, cur_open: int):
    """从实时行情库取当前这个 1h 桶（还没收盘的那根）。取不到返回 None。"""
    if market_store is None:
        return None
    try:
        rows = market_store.query_bars(H1_MS, limit=10, symbol=symbol)
    except Exception as e:
        logger.warning("读实时 1h 失败: %s", str(e)[:100])
        return None
    for r in rows:
        # Store.query_bars 返回的字典键是 t/o/h/l/c/v —— 不是 open_time。
        # 写成 open_time 会 KeyError，而它被外层 except 吞成一条 warning，
        # 表现为"推进在跑但一行都没写"。
        ts = int(r["t"]) if isinstance(r, dict) else int(r[0])
        if ts != cur_open:
            continue
        if isinstance(r, dict):
            return (ts, r["o"], r["h"], r["l"], r["c"], r.get("v"))
        return (ts, r[2], r[3], r[4], r[5], r[6] if len(r) > 6 else None)
    return None


def load_series(range_db, market_store, symbol: str):
    """返回 (已收盘 1h 列表, 当前未收盘那根或 None)。

    两个来源必须合并，缺一个都会出问题：
      market_range.db/bars_1h —— 回填来的历史底座（2000+ 根），但回填之后就再不更新；
      market.db/bars(1h)      —— 实时采集，只有最近 100 来根，但一直在长。

    只读前者：时间永远停在回填时刻（用户看到的"只有昨天 23 点"就是这个）。
    只读后者：历史长度不够 build() 的最小要求，每次都空转。
    """
    by_ts = {}
    official_ts = set()

    for r in range_db.bars_1h(symbol):
        # bars_1h 行 = (ts, ts_h, open, high, low, close, volume, src)
        ts, o, h, l, c = r[0], r[2], r[3], r[4], r[5]
        by_ts[int(ts)] = (int(ts), o, h, l, c, r[6] if len(r) > 6 else None)
        if len(r) > 7 and r[7] == SRC_OFFICIAL:
            official_ts.add(int(ts))

    if market_store is not None:
        try:
            rows = market_store.query_bars(H1_MS, limit=4000, symbol=symbol)
        except Exception as e:
            logger.warning("读实时 1h 失败: %s", str(e)[:100])
            rows = []
        for r in rows:
            if isinstance(r, dict):
                # Store.query_bars 的键是 t/o/h/l/c/v，不是 open_time。
                ts = int(r["t"])
                bar = (ts, r["o"], r["h"], r["l"], r["c"], r.get("v"))
            else:
                ts = int(r[0])
                bar = (ts, r[2], r[3], r[4], r[5],
                       r[6] if len(r) > 6 else None)
            # ★ 官方已对账的那一根，**不许**被本地聚合覆盖。
            #
            # 这不是优化：本地 1h 是逐笔聚合的，断线/重启会丢成交，
            # 实测 19.4% 的小时振幅不足真值 80%（最坏 0.1 点 vs 1334.7 点）。
            # 覆盖一次就把对好账的数据变成坏数据，而图上完全看不出来
            # —— 它长得和正常 K 线一样，只是影线短了。
            if ts in official_ts:
                continue
            by_ts[ts] = bar

    cur_open = (int(time.time() * 1000) // H1_MS) * H1_MS
    closed = [b for ts, b in sorted(by_ts.items()) if ts < cur_open]
    forming = by_ts.get(cur_open)
    return closed, forming


def follow_enabled() -> bool:
    """区间跟随开关（2026-12-04，用户口径「区间跟随，新鲜行情还在走」）。

    默认**开**。`RANGE_FOLLOW=0` 可回退到 v11 基线行为 —— 金标准测试跑的
    就是基线，所以回退路径永远有测试守着。

    为什么做成开关而不是直接改行为：`engine.build` 的 v11 四线
    （soft_up/soft_dn/hard_up/hard_dn/key）被金标准库逐根锁死，那是
    迁移保真契约；跟随模式会改这四线。两个行为各有各的锁，才不会出现
    「为了上新行为把保真测试删掉」。
    """
    return os.environ.get("RANGE_FOLLOW", "1").strip().lower() not in (
        "0", "false", "no", "off")


def compute(range_db, market_store, symbol: str, forming=None):
    """算一次：返回 (已收盘 states 行, events 行, 未完成桶的附加状态)。

    forming 可以由调用方传入。**这一条是必须的**：1h 聚合只在收盘时才落库，
    所以整点之后的这一整小时里，本地行情库里根本没有当前这根 1h。
    只查本地库的结果就是 filing 永远是 None、页面永远少最后一根
    （用户看到的就是"8 点了，还是只有 7 点那根"）。
    旧版的做法是直接向币安要：/api/live_klines?interval=1h&limit=2。
    """
    closed, local_forming = load_series(range_db, market_store, symbol)
    if forming is None:
        forming = local_forming
    if len(closed) < MIN_BARS:
        logger.info("区间演化推进暂缓: 已收盘 1h 只有 %d 根，需要 %d",
                    len(closed), MIN_BARS)
        return [], [], None

    _follow = follow_enabled()
    events, states = build(closed, follow=_follow)
    st_rows = rows_from_states(states, ts8_of)
    ev_rows = rows_from_events(events, ts8_of)

    tail = None
    if forming is not None and states:
        # 未完成桶：接在已收盘序列后面再算一次，取最后一行。
        # 这不是猜 —— build 是纯函数，喂什么算什么；只是这一行要到收盘才定稿，
        # 所以只给页面看，不写库。
        # ★ 必须和上面同一口径（同 follow），否则「末根预览」和「收盘后落库」
        #   会算出两个不同的上沿，页面在整点会跳一下。
        _ev2, st2 = build(closed + [forming], follow=_follow)
        if st2:
            last = rows_from_states(st2, ts8_of)[-1]
            tail = {
                "ts": last[0], "ts_h": last[1],
                "soft_up": last[2], "soft_dn": last[3],
                "hard_up": last[4], "hard_dn": last[5],
                "key": last[6], "family": last[7], "segment": last[8],
                "direction": last[9],
                "ohlc": [forming[1], forming[2], forming[3], forming[4]],
                "live": True,
            }
    return st_rows, ev_rows, tail


def advance(range_db, market_store, symbol: str) -> int:
    """跑一次并写库。返回写入的状态行数。"""
    closed, forming = load_series(range_db, market_store, symbol)
    if len(closed) < MIN_BARS:
        return 0

    # ★ 先对账、再计算。四线边界是从 high/low 推出来的，所以"用哪一份高低"
    #   必须在 build() 之前就定下来。只修库不修内存里的 closed，
    #   这一轮 states 仍是按本地聚合值算的 —— 蜡烛对了、四线错，更难查。
    closed = reconcile_official(range_db, symbol, closed)

    # ★ 必须和 compute() 同一口径。这里是**真正落库**的那条路径，
    #   漏了它的话 compute（页面预览）跟随、advance（写库）不跟随，
    #   用户会看到「页面上的箱子和库里的箱子不一样」——上线第一轮就是这个：
    #   部署完 0 条「软边界跟随」事件，因为事件是 advance 写进去的。
    events, states = build(closed, follow=follow_enabled())
    if not states:
        return 0
    # 把已收盘的桶落进区间库：这些桶可能是从实时库合并来的（区间库自己没有），
    # 不写的话 API 的 K 线永远少最后一根 —— 状态在动、蜡烛不动，很怪。
    #
    # ★ 标 `local`：新出现的桶是"没对过账"的。store 的优先级条款保证
    #   它**不会**覆盖已经 official 的行，所以标记只会往上加、不会降级。
    #   决策闸（`PlanContext.h1_prev2_amp`）只认 official。
    # ★ B8（2026-12-08 审计）：**只回写最近这一段，不再每分钟全表重写**。
    #
    #   原来每次都把 `closed`（数千根、随库增长）整段 upsert 一遍，60 秒一轮：
    #   写放大随时间线性增长，而其中 99% 的行（几十天前的 K 线）值根本没变。
    #   另一个副作用更隐蔽：`src` 参数是 `local`，老行原本是 NULL/official，
    #   一次全表写就把历史行也打上 `local` —— 等于把「哪些行对过账」的痕迹
    #   越写越模糊（`store` 的优先级条款只保证不 downgrade official，
    #   对 NULL 是照写的）。
    #
    #   为什么留 48 根（2 天）：足够覆盖「交易所回补/晚到的 1h 数据」，
    #   那才是真正需要重写的行。更早的对账由 `reconcile_official` 单独负责。
    range_db.upsert_bars_1h(symbol,
                            rows_from_bars(closed[-BARS_REWRITE_TAIL:], ts8_of),
                            src=SRC_LOCAL)
    n = range_db.upsert_states(symbol, rows_from_states(states, ts8_of))
    # events 表没有唯一约束（同一根上可以记录多个事件），所以仓储层只提供
    # replace_events（整段重写）。这里是增量推进，绝不能 replace —— 那会把
    # 回填出来的历史事件整段抹掉。所以先读现有 (ts, event) 键，只写新的。
    if events:
        new_rows = rows_from_events(events, ts8_of)
        try:
            have = range_db.events(symbol)
        except Exception:
            have = []
        seen = set((r[0], r[3]) for r in have if len(r) > 3)
        fresh = [r for r in new_rows if (r[0], r[3]) not in seen]
        if fresh:
            range_db.append_events(symbol, fresh)
    # 未完成桶**一律不写库**，连 OHLC 也不写。
    # 实测写进去以后它会以"未来时刻"的 ts 落在表尾，把"最新已收盘"判断搞乱，
    # 于是下一次推进又把它当成已收盘算一遍 —— 自激。未完成桶只走 tail 给页面看。
    return n


async def run_forever(range_db, market_store, symbol: str,
                      interval_s: float) -> None:
    """主循环。异常绝不能让推进停掉 —— 记完继续下一轮。"""
    logger.info("区间演化实时推进启动: %s 每 %.0f 秒", symbol, interval_s)
    warned = False
    # ★ 官方对账是**独立的**任务：它要发网络请求，而下面的推进是在事件循环里
    #   同步跑的。放在同一个任务里 = 每小时卡主循环一次（最长 15s 不处理行情）。
    poller = asyncio.ensure_future(poll_official(symbol, interval_s))
    try:
        while True:
            try:
                n = advance(range_db, market_store, symbol)
                if n:
                    logger.debug("区间演化推进: 写入 %d 行", n)
                    warned = False
            except asyncio.CancelledError:
                raise
            except Exception as e:
                if not warned:
                    logger.warning("区间演化推进失败: %s", str(e)[:200])
                    warned = True
            await asyncio.sleep(interval_s)
    finally:
        poller.cancel()
        try:
            await poller
        except (asyncio.CancelledError, Exception):
            pass
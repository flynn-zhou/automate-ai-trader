# -*- coding: utf-8 -*-
"""交易所官方 K 线：**长周期的唯一权威源**。

为什么需要这个模块
------------------
本地 `market.db` 的 K 线是**逐笔聚合**出来的（`market/agg.py`）。短周期基本正确
（实测 15m 与币安官方 99.8% 一致），但周期越长越不可靠：一个 1h 桶要连续在线
60 分钟才攒得对，一次重启、一次 WS 断线，那一段行情就**永久**丢了 —— 桶里剩下
的成交只能给出"我们收到的"高低，不是真实高低。

2026-11-27 实测（2746 根 1h 逐根对币安官方）：

    OHLC 完全一致        76.3%
    振幅不足真值 80%     19.4%（最坏一根 0.1 点，官方 1334.7 点）
    偏差 中位 / 最大     262 点 / 1586 点（≈2.7%）

同一时刻 15m 的不一致率只有 0.2%。所以问题不是"聚合器坏了"，是
**长周期对连续在线的要求高得多**，而 1h 从来没有和交易所对过账。

这不是显示问题：`bars_1h` 的 high/low 会被 `PlanContext.h1_prev2_amp()` 拿去当
止损参照振幅，`plan_prices()` 里 `target = 1h_amp × target_mult`、
`stop = max(1h_amp × stop_frac, amp5 × floor)`。振幅被截断 →
止盈按同一比例缩小、止损静默退化到 5m 下限，而账上记的仍是「1R」。

4h 趋势 K 线早就改用官方数据了（`trend.fetch_official_bar`，源码注释原话：
「回测就是用官方 K 线跑的，线上若用本地聚合，等于让线上和回测吃不同构造的输入」）。
只有 1h / 区间演化这一层漏了。本模块把那套取法与校验抽出来**共用一份**，
避免「同一规则两处实现」——那是本仓库反复发作的老毛病。

校验三条（与 `trend.bar_from_kline` 完全一致，**改一边必须改另一边**；
现在两边都调这里的 `parse_ohlcv`，所以物理上只有一份）：
  1. 未收盘的 K 不能当已实现数据用
  2. 0 价 / 负价一律拒绝（畸形报文防线，见 agg.py 的注释）
  3. 必须有 low <= min(open, close) 且 high >= max(open, close)

取不到官方数据时本模块只返回 None，**从不抛异常给调用方**，也不伪造 bar：
"没有权威数据"和"权威数据说价格是 0"是两件完全不同的事。
"""
from __future__ import annotations

import json
import logging
import os
import time
import urllib.parse
import urllib.request
from typing import Any, Dict, List, Optional, Sequence, Tuple

logger = logging.getLogger(__name__)

#: 币安永续合约基址（与 `web/live.py`、`trend.fapi_base` 同一个：永续 fapi）
DEFAULT_FAPI = "https://fapi.binance.com"

#: 这段 OHLC 来自**交易所官方** K 线（权威，可以单独作为决策依据）
SRC_OFFICIAL = "official"
#: 来自本地逐笔聚合（`market.db`）。长周期会因断线/重启丢成交而偏窄，
#: 所以它不能覆盖 official，也不能单独作为开仓依据。
SRC_LOCAL = "local"

#: 币安 fapi 单次 klines 上限
MAX_LIMIT = 1500


def _opener(proxy: Optional[str]):
    """按 `AI_HTTP_PROXY` 决定走不走代理（与 `web/live.py` 同一套开关语义）。

        未设置 / 空  → 沿用 urllib 默认（读系统代理）
        "off"/"none"/"direct"/"0" → 强制直连
        其它字符串   → 显式代理

    为什么要跟 web 层保持同一套：同一台机器上"Web 拉得到、引擎拉不到"是最难
    查的一类故障，而它通常就来自两处各写一份代理判断。
    """
    raw = proxy if proxy is not None else (
        os.environ.get("AI_HTTP_PROXY") or "").strip()
    if raw and raw.lower() in ("off", "none", "direct", "0"):
        return urllib.request.build_opener(urllib.request.ProxyHandler({}))
    if raw:
        return urllib.request.build_opener(
            urllib.request.ProxyHandler({"http": raw, "https": raw}))
    return urllib.request.build_opener()


def _get(fapi: str, params: Dict[str, Any], proxy: Optional[str],
         timeout: float) -> List[Sequence]:
    """发一次 klines 请求。失败返回 []（调用方据此回退本地数据）。"""
    url = "%s/fapi/v1/klines?%s" % (fapi, urllib.parse.urlencode(params))
    req = urllib.request.Request(url, headers={"User-Agent": "ai-trader/1.0"})
    try:
        with _opener(proxy).open(req, timeout=timeout) as r:
            rows = json.loads(r.read())
    except Exception as e:                       # 网络/限频/证书都走这里
        logger.warning("取官方 K 线失败 %s：%s", params.get("interval"), e)
        return []
    if not isinstance(rows, list):
        logger.warning("官方 K 线返回非数组：%r", type(rows))
        return []
    return rows


def parse_ohlcv(raw: Sequence, interval_ms: int,
                now_ms: Optional[int] = None
                ) -> Optional[Tuple[int, float, float, float, float, float]]:
    """币安 kline 数组 -> (ts, o, h, l, c, v)；不可用返回 None。

    这是**全仓库唯一一份**官方 K 线校验。`trend.bar_from_kline` 也调它，
    所以"4h 用一套规则、1h 用另一套"在结构上不可能发生。
    """
    if not raw or len(raw) < 6:
        return None
    try:
        ts = int(raw[0])
        o = float(raw[1])
        h = float(raw[2])
        low = float(raw[3])
        c = float(raw[4])
        v = float(raw[5])
        close_time = int(raw[6]) if len(raw) > 6 else ts + int(interval_ms) - 1
    except (TypeError, ValueError, IndexError):
        return None
    # ① 未收盘的 K 不能当已实现数据用
    if close_time >= (int(now_ms) if now_ms is not None
                      else int(time.time() * 1000)):
        return None
    # ② 0 价/负价一律拒绝
    if not (o > 0 and h > 0 and low > 0 and c > 0):
        return None
    # ③ 高低必须包住开收。错了宁可没有，也不许把错的当真的用。
    if low > min(o, c) or h < max(o, c):
        return None
    return (ts, o, h, low, c, v)


def fetch_one(fapi: str, symbol: str, interval: str, open_time: int,
              proxy: Optional[str] = None, timeout: float = 15.0,
              interval_ms: Optional[int] = None,
              now_ms: Optional[int] = None) -> Optional[Tuple[int, float,
                                                             float, float,
                                                             float, float]]:
    """取**指定那一根**官方 K 线并校验。失败/不可用返回 None。

    同步实现，调用方需放到线程里跑，不能阻塞事件循环。
    """
    rows = _get(fapi, {"symbol": symbol, "interval": interval,
                       "startTime": int(open_time), "limit": 1},
                proxy, timeout)
    if not rows:
        return None
    if interval_ms is None:
        interval_ms = _interval_ms(interval)
    # startTime 是"从这一根开始"，返回的第一根就是它；仍按 ts 校验一次，
    # 免得交易所把它归到相邻桶时我们张冠李戴。
    for row in rows:
        if int(row[0]) != int(open_time):
            continue
        return parse_ohlcv(row, interval_ms, now_ms=now_ms)
    return None


def fetch_range(fapi: str, symbol: str, interval: str,
                start_ms: int, end_ms: Optional[int] = None,
                proxy: Optional[str] = None, timeout: float = 20.0,
                pause: float = 0.25) -> List[Sequence]:
    """分页拉一段官方 K 线（**原始行，不校验**），按 ts 升序去重返回。

    供"全量重刷"用：一次重刷上千根，单次 limit 装不下。
    校验交给 `parse_ohlcv`，调用方逐根过一遍 —— 这样"拉取"和"取舍"
    是两个独立步骤，重刷失败时能分别定位是网络的错还是数据的错。
    """
    out: Dict[int, Sequence] = {}
    cur = int(start_ms)
    pages = 0
    while True:
        pages += 1
        if pages > 200:                       # 防死循环：真的需要 300 万根再说
            logger.warning("官方 K 线翻页超过 200 页，提前停止")
            break
        params = {"symbol": symbol, "interval": interval,
                  "startTime": cur, "limit": MAX_LIMIT}
        if end_ms is not None:
            params["endTime"] = int(end_ms)
        rows = _get(fapi, params, proxy, timeout)
        if not rows:
            break
        for r in rows:
            out[int(r[0])] = r
        last = int(rows[-1][0])
        if last < cur:                        # 没前进 -> 立即停，别空转
            break
        if len(rows) < MAX_LIMIT:
            break                             # 已到数据末尾
        if end_ms is not None and last >= int(end_ms):
            break
        cur = last + 1
        time.sleep(pause)                     # 别把配额打爆
    return [out[k] for k in sorted(out)]


_INTERVAL_MS = {
    "1m": 60_000, "3m": 180_000, "5m": 300_000, "15m": 900_000,
    "30m": 1_800_000, "1h": 3_600_000, "2h": 7_200_000,
    "4h": 14_400_000, "6h": 21_600_000, "8h": 28_800_000,
    "12h": 43_200_000, "1d": 86_400_000,
}


def _interval_ms(interval: str) -> int:
    """周期字符串 -> 毫秒。认不出就当 1h，宁可校验偏松也不要 TypeError。"""
    return _INTERVAL_MS.get(str(interval).lower(), 3_600_000)


def interval_ms(interval: str) -> int:
    """公开版：给调用方（store 迁移、测试）用同一个映射表。"""
    return _interval_ms(interval)

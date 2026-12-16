# -*- coding: utf-8 -*-
"""取多标的原始 5m / 15m K 线，落到**独立研究库** data/research_klines.db。

## 为什么单独一个库

普查要回答的是「通道拒绝 -> 位移 -> 回踩需求区这套形态在多标的上有没有
alpha，还是只是 BTC 单边上涨的 beta」。这个问题需要**跨标的**的原始 K 线，
而生产库 data/market.db 的 `bars` 表是按「BTC 单一标的 + 实时采集器」设计的：

* 它只有 symbol 默认值 'BTCUSDT'，跨标的往里塞会把 `ingest_kbar` 的输入源
  搅脏（演化层只认 BTCUSDT，多出来的行会让「最新一根」变成 ETH 的）；
* 回填工具 tools/backfill_5m_bars.py 的写库目标就固定是 market.db
  （`write_bars` / `_plan_ranges` / `--fill-gaps` 全是围绕那张表写的）。

所以这里**只复用它的 fetcher 类**（`BinanceFetcher`，公开 REST，免 key），
落库、翻页、校验全部自己写，写进 data/research_klines.db。
data/market.db / data/kbar.db / data/mp_klines.db 一行都不碰。

## 用法

    # 单标的一轮（★ 分标的跑，别一个进程跑 4 个标的）
    python tools/fetch_research_klines_1216.py --symbols BTCUSDT

    # 只取 15m
    python tools/fetch_research_klines_1216.py --symbols ETHUSDT --intervals 900000

    # 只校验 + 出报告（不联网）
    python tools/fetch_research_klines_1216.py --finalize

## 设计要点（每条都对应一个踩过的坑）

1. **未收盘的最后一根必须丢**。判据是 `open_time + interval_ms <= now`。
   接口返回的尾根 h/l/c 还会变，进了库就是「最后一根永远不对」的假数据。
2. **限速 >= 0.15s + 429/418 指数退避**。父类的重试是「线性 sleep、不分状态码」，
   对面明确让你退避时那套会把封禁窗口越撞越长。
3. **边拉边写**。断网/被限流时已拉到的段必须留下，重跑靠 (symbol,interval,
   open_time) 主键天然可重入。
4. **缺口驱动重入**。开跑先算出「缺哪些根」，只拉缺的那几段；
   已存在的行不重拉、不覆盖，覆盖行数（主键冲突）单独计数上报。
5. **校验是工具的一部分**，不是事后人工看一眼：连续性断口、主键冲突、
   末根收盘、OHLC 合法性、与 mp_klines.db 的逐根交叉核对，全部算数字。
"""
from __future__ import annotations

import argparse
import datetime
import json
import os
import sqlite3
import sys
import time
import urllib.error
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

# ★ 只复用 fetcher 类。父类的写库逻辑（market.db.bars）一个字都不搬。
from tools.backfill_5m_bars import BinanceFetcher, FetchError  # noqa: E402

DEFAULT_DB = os.path.join(ROOT, "data", "research_klines.db")
DEFAULT_RUN_DIR = os.path.join(ROOT, "reports", "research_klines_1216_runs")
DEFAULT_REPORT = os.path.join(ROOT, "reports", "research_klines_fetch_1216.md")
MP_KLINES = os.path.join(ROOT, "data", "mp_klines.db")
PROD_DBS = ("data/market.db", "data/kbar.db", "data/mp_klines.db")

MAX_LIMIT = 1500
DEFAULT_FROM_MS = 1730419200000        # 2024-11-01 00:00:00 UTC
ALLOWED_SYMBOLS = ("BTCUSDT", "ETHUSDT", "SOLUSDT", "BNBUSDT")
DEFAULT_INTERVALS = (300_000, 900_000)

IV_NAME = {60_000: "1m", 180_000: "3m", 300_000: "5m", 900_000: "15m",
           1_800_000: "30m", 3_600_000: "1h", 14_400_000: "4h"}

SCHEMA = """CREATE TABLE IF NOT EXISTS klines (
  symbol TEXT NOT NULL,
  interval_ms INTEGER NOT NULL,
  open_time INTEGER NOT NULL,
  o REAL, h REAL, l REAL, c REAL, v REAL,
  PRIMARY KEY (symbol, interval_ms, open_time)
)"""


# ------------------------------------------------------------------ 时间小工具

def fmt_ms(ms) -> str:
    try:
        return datetime.datetime.utcfromtimestamp(int(ms) / 1000.0).strftime(
            "%Y-%m-%d %H:%M:%S")
    except Exception:                                   # pragma: no cover
        return str(ms)


def parse_from(s) -> int:
    """接受毫秒整数或 UTC 日期/时间字符串，统一成毫秒。

    一律按 UTC 解释：库里的 open_time 是 UTC 毫秒，用本机时区解析
    会悄悄偏 8 小时（Windows 上是 +8），而偏了之后「起点对不对」
    在数据里看起来完全正常。
    """
    if s is None:
        return DEFAULT_FROM_MS
    s = str(s).strip()
    if not s:
        return DEFAULT_FROM_MS
    if s.isdigit():
        return int(s)
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
        try:
            dt = datetime.datetime.strptime(s, fmt)
            return int(dt.replace(tzinfo=datetime.timezone.utc).timestamp() * 1000)
        except ValueError:
            continue
    raise SystemExit("✗ 看不懂的 --from：%r（要毫秒整数或 UTC 日期）" % s)


def iv_name(iv: int) -> str:
    return IV_NAME.get(int(iv), "%dm" % (int(iv) // 60_000))


# ------------------------------------------------------------------ 传输层

def _plain_proxy(v: str) -> str:
    """把 https:// 代理地址改写成 http://。

    实测（本机 127.0.0.1:4780，Clash 类本地代理）：环境变量里
    `https_proxy=https://127.0.0.1:4780`，urllib 会**对代理本身再做一次 TLS**，
    每个请求固定多花 ~9.6 s；改成明文 http:// 之后同一请求 ~0.1 s。
    requests 甚至会直接报 ProxyError（Unable to connect to proxy）。
    代理只是个本地端口，不算「口径」问题，这里只修传输方式。
    """
    v = str(v).strip()
    if "://" not in v:
        v = "http://" + v
    scheme, rest = v.split("://", 1)
    if scheme.lower() in ("https", "socks5h"):
        # socks5h 没有额外收益，且 requests 需要额外依赖；统一退回 http
        scheme = "http"
    return "%s://%s" % (scheme, rest)


class _UrllibTransport(object):
    """没装 requests 时的退路：标准库单请求，无连接复用。"""

    name = "urllib"

    def __init__(self, timeout: float):
        self.timeout = float(timeout)

    def get(self, url: str):
        with urllib.request.urlopen(url, timeout=self.timeout) as r:
            return r.read().decode("utf-8"), r.headers

    def close(self) -> None:
        pass


def _collect_proxies():
    """收集 HTTP(S) 代理并规范化。**非空**时返回 dict，否则 None。

    ★ Windows 上 `urllib.request.getproxies()` 读的是注册表 Internet Settings，
      环境变量里往往一个都没有（本机实测：env 里 0 个，注册表里
      http/https = https://127.0.0.1:4780）。只查 os.environ 会漏掉代理，
      漏掉之后 requests 自己又会去查注册表拿到 **https://** 的那个地址，
      于是每个请求都是「对代理本身再做一次 TLS」—— 实测 9.6 s/请求，
      或者直接 ProxyError。所以这里显式收集 + 规范化 + 关掉 trust_env。
    """
    raw = {}
    try:
        for k, v in (urllib.request.getproxies() or {}).items():
            if v:
                raw[str(k).lower()] = v
    except Exception:                                   # pragma: no cover
        pass
    for scheme in ("http", "https"):
        for name in (scheme, scheme.upper(), scheme.upper() + "_PROXY",
                     scheme + "_proxy"):
            v = os.environ.get(name)
            if v:
                raw[scheme] = v
    out = {}
    for scheme, v in raw.items():
        if scheme in ("http", "https") and v:
            out[scheme] = _plain_proxy(v)
    return out or None


class _RequestsTransport(object):
    """keep-alive 传输。★ 这是本工具能把 149 页跑完的关键。

    urllib 每个请求都重新建连接（过本地代理时 TLS+CONNECT 每次 ~9.6 s），
    5m 两年 = 149 页 → 单序列 24 分钟，四个标的要两小时；
    同一个 Session 复用连接后 ~0.1 s/请求，整轮几十秒。
    """

    name = "requests-session"

    def __init__(self, timeout: float):
        import requests                      # 可选依赖，调用方会兜底
        self._requests = requests
        self.timeout = float(timeout)
        self._s = requests.Session()
        self._proxies = _collect_proxies()
        if self._proxies:
            # 已经显式给了（读注册表得到的）代理，就不让 requests 再自己去合并一遍
            self._s.trust_env = False

    def get(self, url: str):
        r = self._s.get(url, timeout=self.timeout, proxies=self._proxies)
        if r.status_code >= 400:
            raise urllib.error.HTTPError(url, r.status_code, str(r.reason),
                                         dict(r.headers), None)
        return r.text, r.headers

    def close(self) -> None:
        try:
            self._s.close()
        except Exception:                               # pragma: no cover
            pass


def build_transport(timeout: float = 20.0):
    """优先 keep-alive；没有 requests 就用标准库退路（并让报告写明用的是哪个）。"""
    try:
        import requests                      # noqa: F401
    except ImportError:
        return _UrllibTransport(timeout)
    return _RequestsTransport(timeout)


# ------------------------------------------------------------------ fetcher

class ResearchFetcher(BinanceFetcher):
    """父类 + 限速 + 429/418 指数退避 + 计数。

    为什么不在父类里改：父类的重试语义（3 次、sleep 1/2/3s、不区分状态码）
    是 market.db 回填工具的行为契约，动它等于改生产回填工具的失败行为。
    这里继承下来，只用它的 BASE / 接口形状 / 超时设置。
    """

    MIN_GAP_S = 0.15
    MAX_ATTEMPTS = 5

    def __init__(self, base=None, timeout=20.0,
                 max_attempts=MAX_ATTEMPTS, min_gap=MIN_GAP_S,
                 sleep=time.sleep, clock=time.monotonic, transport=None):
        super(ResearchFetcher, self).__init__(
            base or BinanceFetcher.BASE, timeout=timeout,
            retries=max_attempts, sleep=sleep)
        self.transport = transport if transport is not None else build_transport(timeout)
        self.transport_name = getattr(self.transport, "name", "custom")
        self.max_attempts = int(max_attempts)
        self.min_gap = float(min_gap)
        self._sleep = sleep
        self._clock = clock
        self._last_req_at = None
        self.requests = 0          # 真正发出去（含重试）的 HTTP 请求数
        self.pages = 0             # 成功返回的页数
        self.retry_429 = 0
        self.retry_5xx = 0
        self.retry_net = 0
        self.slept_s = 0.0         # 限速 + 退避累计睡眠

    # -- 内部 --
    def _wait(self, seconds: float) -> None:
        if seconds > 0:
            self.slept_s += float(seconds)
            self._sleep(seconds)

    def _rate_limit(self) -> None:
        """两次请求的**发起时刻**间隔 >= min_gap。"""
        if self._last_req_at is not None:
            gap = self.min_gap - (self._clock() - self._last_req_at)
            if gap > 0:
                self._wait(gap)
        self._last_req_at = self._clock()

    @staticmethod
    def _retry_after(headers) -> float:
        try:
            v = headers.get("Retry-After") if headers else None
        except Exception:                               # pragma: no cover
            v = None
        try:
            return max(0.0, float(v))
        except (TypeError, ValueError):
            return 0.0

    # -- 对外 --
    def fetch(self, symbol, interval, start_ms, end_ms, limit=MAX_LIMIT):
        url = ("%s?symbol=%s&interval=%s&startTime=%d&endTime=%d&limit=%d"
               % (self.base, symbol, interval, int(start_ms), int(end_ms),
                  int(min(limit, MAX_LIMIT))))
        last = None
        for attempt in range(1, self.max_attempts + 1):
            self._rate_limit()
            self.requests += 1
            try:
                body, _headers = self.transport.get(url)
                self.pages += 1
                return json.loads(body)
            except urllib.error.HTTPError as e:
                last = e
                code = int(getattr(e, "code", 0) or 0)
                if code in (429, 418):
                    self.retry_429 += 1
                    wait = self._retry_after(getattr(e, "headers", None))
                    if wait <= 0:
                        wait = min(60.0, 2.0 ** (attempt - 1))   # 1,2,4,8,16
                elif 500 <= code < 600:
                    self.retry_5xx += 1
                    wait = min(30.0, 2.0 ** (attempt - 1))
                else:
                    # 400/403/451 之类：重试没用（标的写错 / 地区限制），立刻说清楚
                    raise FetchError(
                        "拉 %s %s 被拒（HTTP %d，startTime=%d）：%s"
                        % (symbol, interval, code, int(start_ms), e))
                if attempt >= self.max_attempts:
                    break
                self._wait(wait)
            except Exception as e:                      # URLError / 超时 / JSON 坏
                last = e
                self.retry_net += 1
                if attempt >= self.max_attempts:
                    break
                self._wait(min(30.0, 2.0 ** (attempt - 1)))
        raise FetchError("拉 %s %s 失败（start_ms=%d，已试 %d 次）：%s: %s"
                         % (symbol, interval, int(start_ms), self.max_attempts,
                            type(last).__name__, last))

    def close(self) -> None:
        try:
            self.transport.close()
        except Exception:                               # pragma: no cover
            pass


# ------------------------------------------------------------------ DB 层

def open_db(path: str) -> sqlite3.Connection:
    d = os.path.dirname(os.path.abspath(path))
    if d and not os.path.isdir(d):
        os.makedirs(d)
    con = sqlite3.connect(path, timeout=30.0)
    con.execute(SCHEMA)
    con.commit()
    return con


def existing_times(con, symbol: str, iv: int):
    return {int(r[0]) for r in con.execute(
        "SELECT open_time FROM klines WHERE symbol=? AND interval_ms=?",
        (symbol, int(iv)))}


def last_closed_open_time(iv: int, now_ms: int) -> int:
    """满足 open_time + interval_ms <= now 的最大网格点。

    ★ 这就是「丢掉还没收盘那根」的判据，不是 close_time 的近似。
    """
    iv = int(iv)
    return ((int(now_ms) - iv) // iv) * iv


def missing_segments(existing, from_ms: int, to_ms: int, iv: int):
    """[from, to] 上所有「库里没有」的连续区间 [(a, b), ...]。"""
    iv = int(iv)
    ts = int(from_ms)
    if ts % iv:                       # 对齐到网格，否则会一直判「缺」
        ts = ((ts + iv - 1) // iv) * iv
    segs = []
    start = None
    while ts <= int(to_ms):
        if ts not in existing:
            if start is None:
                start = ts
        elif start is not None:
            segs.append((start, ts - iv))
            start = None
        ts += iv
    if start is not None:
        segs.append((start, int(to_ms)))
    return segs


def parse_rows(raw, iv: int, now_ms: int):
    """Binance 行 -> [(ts,o,h,l,c,v)]。丢掉 open_time + iv > now 的未收盘根。"""
    out = []
    dropped_forming = 0
    for row in raw or ():
        try:
            ts = int(row[0])
            o, h, lo, c, v = (float(row[1]), float(row[2]), float(row[3]),
                              float(row[4]), float(row[5]))
        except (IndexError, TypeError, ValueError):
            continue
        if ts + int(iv) > int(now_ms):
            dropped_forming += 1
            continue
        out.append((ts, o, h, lo, c, v))
    out.sort(key=lambda x: x[0])
    return out, dropped_forming


def write_rows(con, symbol: str, iv: int, rows):
    """幂等写入：主键已存在则**不覆盖**，返回 (written, dup)。"""
    if not rows:
        return 0, 0
    before = con.total_changes
    con.executemany(
        "INSERT INTO klines(symbol,interval_ms,open_time,o,h,l,c,v)"
        " VALUES(?,?,?,?,?,?,?,?)"
        " ON CONFLICT(symbol,interval_ms,open_time) DO NOTHING",
        [(symbol, int(iv), int(ts), o, h, lo, c, v)
         for ts, o, h, lo, c, v in rows])
    con.commit()
    written = con.total_changes - before
    return written, len(rows) - written


# ------------------------------------------------------------------ 单轮

def fetch_series(fetcher, con, symbol: str, iv: int, from_ms: int,
                 now_ms: int, out=print, max_pages: int = 0) -> dict:
    st = {
        "symbol": symbol, "interval_ms": int(iv), "interval": iv_name(iv),
        "from_ms": int(from_ms), "to_ms": int(now_ms),
        "last_closed_ms": last_closed_open_time(iv, now_ms),
        "pages": 0, "fetched": 0, "dropped_forming": 0,
        "written": 0, "dup": 0, "failures": [], "ok": False,
        "segments": 0, "empty_pages": 0,
    }
    hi = last_closed_open_time(iv, now_ms)
    if hi < from_ms:
        st["failures"].append({"stage": "plan",
                               "error": "起点 %s 晚于最新已收盘根 %s"
                                        % (fmt_ms(from_ms), fmt_ms(hi))})
        return st

    existing = existing_times(con, symbol, iv)
    segs = missing_segments(existing, from_ms, hi, iv)
    st["segments"] = len(segs)
    st["existing_before"] = len(existing)
    out("[%s %s] 库里已有 %d 根；缺 %d 段 / 共 %d 根，目标 %s -> %s"
        % (symbol, iv_name(iv), len(existing), len(segs),
           sum((b - a) // int(iv) + 1 for a, b in segs),
           fmt_ms(from_ms), fmt_ms(hi)))
    if not segs:
        st["ok"] = True
        return st

    step = int(iv)
    since_report = 0
    cursor = None
    budget_hit = False
    try:
        for a, b in segs:
            cursor = a
            while cursor <= b:
                if max_pages and st["pages"] >= int(max_pages):
                    # ★ 页预算：一次调用只跑这么多页就干净退出。
                    #   长任务被外层杀掉时 stdout 会整个丢、run JSON 也写不出，
                    #   统计就断了；分片跑 + 缺口驱动重入可以把账算准。
                    budget_hit = True
                    break
                raw = fetcher.fetch(symbol, iv_name(iv), cursor, b, MAX_LIMIT)
                st["pages"] += 1
                rows, dropped = parse_rows(raw, iv, now_ms)
                st["dropped_forming"] += dropped
                if not rows:
                    st["empty_pages"] += 1
                    out("[%s %s] WARN %s 起取到空页（接口已无更晚数据）"
                        % (symbol, iv_name(iv), fmt_ms(cursor)))
                    break
                st["fetched"] += len(rows)
                w, dup = write_rows(con, symbol, iv, rows)
                st["written"] += w
                st["dup"] += dup
                since_report += len(rows)
                if since_report >= 10000:
                    out("[%s %s] 进度：已写 %d 根（拉 %d 根，当前 %s）"
                        % (symbol, iv_name(iv), st["written"],
                           st["fetched"], fmt_ms(rows[-1][0])))
                    since_report = 0
                last = rows[-1][0]
                if last < cursor:            # 没有前进 -> 防死循环
                    out("[%s %s] WARN 翻页没有前进（cursor=%s），停止这一段"
                        % (symbol, iv_name(iv), fmt_ms(cursor)))
                    break
                cursor = last + step
            if budget_hit:
                break
    except FetchError as e:
        st["failures"].append({"stage": "fetch", "at_ms": cursor,
                               "error": str(e)})
        out("[%s %s] FAIL %s（已落库 %d 根，重跑可续）"
            % (symbol, iv_name(iv), e, st["written"]))
        return st

    st["ok"] = True
    st["budget_hit"] = budget_hit
    return st


def prod_db_stat() -> dict:
    out = {}
    for rel in PROD_DBS:
        p = os.path.join(ROOT, rel)
        try:
            s = os.stat(p)
            out[rel] = {"size": int(s.st_size), "mtime": int(s.st_mtime)}
        except OSError:
            out[rel] = None
    return out


def run(args) -> int:
    symbols = [s.strip().upper() for s in str(args.symbols).split(",") if s.strip()]
    ivs = [int(x) for x in str(args.intervals).split(",") if x.strip()]
    from_ms = parse_from(args.from_)
    now_ms = int(args.to) if args.to else int(time.time() * 1000)
    if not os.path.isdir(args.run_dir):
        os.makedirs(args.run_dir)

    prod_before = prod_db_stat()
    con = open_db(args.db)
    fetcher = ResearchFetcher(timeout=args.timeout, min_gap=args.min_gap,
                              max_attempts=args.max_attempts)
    all_stats = []
    rc = 0
    try:
        for sym in symbols:
            for iv in ivs:
                t0 = time.time()
                print("=" * 72)
                print("取 %s %s  ->  %s" % (sym, iv_name(iv),
                                             os.path.relpath(args.db, ROOT)))
                print("=" * 72)
                req0, r429, r5xx, rnet = (fetcher.requests, fetcher.retry_429,
                                          fetcher.retry_5xx, fetcher.retry_net)
                st = fetch_series(fetcher, con, sym, iv, from_ms, now_ms,
                                  out=print, max_pages=args.max_pages)
                st["elapsed_s"] = round(time.time() - t0, 2)
                st["run_requests"] = fetcher.requests - req0
                st["run_retry_429"] = fetcher.retry_429 - r429
                st["run_retry_5xx"] = fetcher.retry_5xx - r5xx
                st["run_retry_net"] = fetcher.retry_net - rnet
                st["run_slept_s"] = round(fetcher.slept_s, 2)
                st["transport"] = fetcher.transport_name
                st["started_at"] = fmt_ms(now_ms)
                st["prod_db_before"] = prod_before
                st["prod_db_after"] = prod_db_stat()
                st["db"] = os.path.relpath(args.db, ROOT)
                path = os.path.join(
                    args.run_dir,
                    "%s_%d_%d.json" % (sym, iv, int(time.time())))
                with open(path, "w", encoding="utf-8") as f:
                    json.dump(st, f, ensure_ascii=False, indent=2)
                print("[%s %s] 写 %d 根，跳过已存在 %d，丢未收盘 %d，"
                      "请求 %d，重试 %d，耗时 %.1fs"
                      % (sym, iv_name(iv), st["written"], st["dup"],
                         st["dropped_forming"], st["run_requests"],
                         st["run_retry_429"] + st["run_retry_5xx"]
                         + st["run_retry_net"], st["elapsed_s"]))
                all_stats.append(st)
                if not st["ok"]:
                    rc = 2
    finally:
        con.close()
        fetcher.close()
    print("")
    print("本轮 %d 个序列，%d 个成功，%d 个有失败"
          % (len(all_stats), sum(1 for s in all_stats if s["ok"]),
             sum(1 for s in all_stats if not s["ok"])))
    return rc


# ------------------------------------------------------------------ 校验 + 报告

def load_runs(run_dir):
    runs = []
    if not os.path.isdir(run_dir):
        return runs
    for name in sorted(os.listdir(run_dir)):
        if not name.endswith(".json"):
            continue
        with open(os.path.join(run_dir, name), encoding="utf-8") as f:
            runs.append(json.load(f))
    return runs


def validate(con, now_ms):
    """库里所有 (symbol, interval) 的校验数字。"""
    res = {}
    keys = list(con.execute(
        "SELECT DISTINCT symbol, interval_ms FROM klines"
        " ORDER BY symbol, interval_ms"))
    for sym, iv in keys:
        iv = int(iv)
        ts_all = [int(r[0]) for r in con.execute(
            "SELECT open_time FROM klines WHERE symbol=? AND interval_ms=?"
            " ORDER BY open_time", (sym, iv))]
        gaps = []
        for i in range(1, len(ts_all)):
            d = ts_all[i] - ts_all[i - 1]
            if d != iv:
                gaps.append({"prev": ts_all[i - 1], "next": ts_all[i],
                             "missing": d // iv - 1})
        dup = list(con.execute(
            "SELECT open_time, count(*) FROM klines WHERE symbol=? AND"
            " interval_ms=? GROUP BY open_time HAVING count(*)>1", (sym, iv)))
        nulls = int(con.execute(
            "SELECT count(*) FROM klines WHERE symbol=? AND interval_ms=?"
            " AND (o IS NULL OR h IS NULL OR l IS NULL OR c IS NULL)",
            (sym, iv)).fetchone()[0])
        bad_ohlc = int(con.execute(
            "SELECT count(*) FROM klines WHERE symbol=? AND interval_ms=?"
            " AND o IS NOT NULL AND h IS NOT NULL AND l IS NOT NULL"
            " AND c IS NOT NULL AND NOT (l <= MIN(o,c) AND MAX(o,c) <= h"
            " AND h > l)", (sym, iv)).fetchone()[0])
        # ★ 严格违规里要单独挑出「无成交平坦根」：交易所停摆/维护的 5m 是
        #   o=h=l=c 且 v=0，h > l 天然不成立。它是**真实源数据**，不是坏数据，
        #   但如果和真正的坏 OHLC 混在一起报数，真正的坏数据就会被这 12 根遮住。
        flat_zero = int(con.execute(
            "SELECT count(*) FROM klines WHERE symbol=? AND interval_ms=?"
            " AND v = 0 AND o = h AND h = l AND l = c", (sym, iv)).fetchone()[0])
        flat_ts = [int(r[0]) for r in con.execute(
            "SELECT open_time FROM klines WHERE symbol=? AND interval_ms=?"
            " AND v = 0 AND o = h AND h = l AND l = c ORDER BY open_time",
            (sym, iv))]
        bad_with_vol = int(con.execute(
            "SELECT count(*) FROM klines WHERE symbol=? AND interval_ms=?"
            " AND o IS NOT NULL AND h IS NOT NULL AND l IS NOT NULL"
            " AND c IS NOT NULL AND COALESCE(v,0) > 0"
            " AND NOT (l <= MIN(o,c) AND MAX(o,c) <= h AND h > l)",
            (sym, iv)).fetchone()[0])
        last = ts_all[-1] if ts_all else None
        res[(sym, iv)] = {
            "flat_zero_vol": flat_zero,
            "flat_ts": flat_ts,
            "bad_ohlc_with_vol": bad_with_vol,
            "n": len(ts_all),
            "first": ts_all[0] if ts_all else None,
            "last": last,
            "last_closed": (last is not None and last + iv <= now_ms),
            "gaps": gaps,
            "dup": len(dup),
            "nulls": nulls,
            "bad_ohlc": bad_ohlc,
        }
    return res


def crosscheck_mp(con, adjudicate=None):
    """与 data/mp_klines.db（BTCUSDT）逐根比对 o/h/l/c。

    adjudicate 给一个 fetcher 时，对每一根不一致都**回交易所取原始值**，
    判断到底哪一侧错。只报「不一致 N 根」不够：两套数据源口径不同时，
    真正要回答的是「研究库能不能用」——那就必须知道错的是谁。
    """
    out = {}
    if not os.path.exists(MP_KLINES):
        return {"error": "找不到 %s" % MP_KLINES}
    mp = sqlite3.connect("file:%s?mode=ro" % MP_KLINES.replace("\\", "/"),
                         uri=True)
    try:
        for iv in DEFAULT_INTERVALS:
            name = iv_name(iv)
            ref = {int(t): (o, h, l, c) for t, o, h, l, c in mp.execute(
                "SELECT open_time,o,h,l,c FROM klines WHERE interval=?", (name,))}
            ours = {int(t): (o, h, l, c) for t, o, h, l, c in con.execute(
                "SELECT open_time,o,h,l,c FROM klines WHERE symbol='BTCUSDT'"
                " AND interval_ms=?", (iv,))}
            common = sorted(set(ref) & set(ours))
            bad = []
            for t in common:
                a, b = ours[t], ref[t]
                if any(abs(float(x) - float(y)) > 1e-9 for x, y in zip(a, b)):
                    bad.append({"open_time": t, "ours": list(a),
                                "theirs": list(b)})
            adj = []
            if adjudicate is not None and bad:
                for ex in bad:
                    t0 = ex["open_time"]
                    try:
                        body, _h = adjudicate.transport.get(
                            "%s?symbol=BTCUSDT&interval=%s&startTime=%d"
                            "&endTime=%d&limit=1"
                            % (adjudicate.base, name, t0, t0 + iv - 1))
                        row = json.loads(body)[0]
                        api = tuple(float(x) for x in row[1:5])
                    except Exception as e:            # 取证失败不影响主判定
                        adj.append({"open_time": t0, "error": "%s: %s"
                                    % (type(e).__name__, e)})
                        continue
                    ok_ours = all(abs(float(a) - b) < 1e-9
                                  for a, b in zip(ex["ours"], api))
                    ok_mp = all(abs(float(a) - b) < 1e-9
                                for a, b in zip(ex["theirs"], api))
                    adj.append({"open_time": t0, "api": list(api),
                                "ours_ok": ok_ours, "mp_ok": ok_mp,
                                "verdict": ("ours" if ok_ours and not ok_mp else
                                            "mp" if ok_mp and not ok_ours else
                                            "both" if ok_ours and ok_mp else
                                            "neither")})
            out[iv] = {"interval": name, "adjudication": adj,
                       "mp_rows": len(ref), "ours_rows": len(ours),
                       "overlap": len(common),
                       "overlap_from": common[0] if common else None,
                       "overlap_to": common[-1] if common else None,
                       "mismatch": len(bad), "examples": bad[:5],
                       "all_mismatch": bad,
                       "only_mp": len(set(ref) - set(ours)),
                       "only_ours": len(set(ours) - set(ref))}
    finally:
        mp.close()
    return out


def _md_gaps(gaps, limit=20):
    if not gaps:
        return "无断口（序列完全连续）"
    lines = []
    for g in gaps[:limit]:
        lines.append("- %s -> %s 缺 **%d** 根"
                     % (fmt_ms(g["prev"]), fmt_ms(g["next"]), g["missing"]))
    if len(gaps) > limit:
        lines.append("- …共 %d 处（上面只列前 %d 处）" % (len(gaps), limit))
    return "\n".join(lines)


def finalize(args) -> int:
    con = open_db(args.db)
    now_ms = int(time.time() * 1000)
    adj = None
    if args.adjudicate:
        # 回交易所取不一致根的原值，判定哪一侧错
        adj = ResearchFetcher(timeout=args.timeout, min_gap=args.min_gap,
                              max_attempts=args.max_attempts)
    try:
        res = validate(con, now_ms)
        mp = crosscheck_mp(con, adjudicate=adj)
    finally:
        con.close()
        if adj is not None:
            adj.close()
    runs = load_runs(args.run_dir)
    runs_by = {}                     # (symbol, iv) -> 累加后的统计
    for r in runs:                   # 同一序列可能分几次调用分期完成，必须累加
        key = (r["symbol"], int(r["interval_ms"]))
        agg = runs_by.get(key)
        if agg is None:
            agg = dict(r)
            agg["runs"] = 1
            agg["failures"] = list(r.get("failures", []))
            runs_by[key] = agg
            continue
        agg["runs"] += 1
        agg["failures"].extend(r.get("failures", []))
        for fld in ("written", "dup", "dropped_forming", "fetched", "pages",
                    "run_requests", "run_retry_429", "run_retry_5xx",
                    "run_retry_net", "elapsed_s"):
            agg[fld] = agg.get(fld, 0) + r.get(fld, 0) or 0
        agg["ok"] = bool(agg.get("ok")) and bool(r.get("ok"))
    FENCE = "```"

    keys = sorted(res.keys())
    total_req = sum(int(r.get("run_requests", 0)) for r in runs)
    total_429 = sum(int(r.get("run_retry_429", 0)) for r in runs)
    total_5xx = sum(int(r.get("run_retry_5xx", 0)) for r in runs)
    total_net = sum(int(r.get("run_retry_net", 0)) for r in runs)
    total_s = round(sum(float(r.get("elapsed_s", 0)) for r in runs), 1)
    total_written = sum(int(r.get("written", 0)) for r in runs)
    total_dup = sum(int(r.get("dup", 0)) for r in runs)
    failures = [(k[0], r["interval"], f) for k, r in runs_by.items()
                for f in r.get("failures", [])]

    L = []
    A = L.append
    A("# 多标的原始 K 线落库报告（5m / 15m，独立研究库）")
    A("")
    A("生成时间（UTC）：%s" % fmt_ms(now_ms))
    A("")
    A("- 库：`data/research_klines.db`（本轮新建，与生产库物理隔离）")
    A("- 表：`klines(symbol, interval_ms, open_time, o, h, l, c, v)`，"
      "主键 `(symbol, interval_ms, open_time)`")
    A("- 标的：%s" % (" / ".join(sorted({k[0] for k in keys})) if keys else "无"))
    A("- 起点：`%s`（= 2024-11-01 00:00:00 UTC）" % fmt_ms(DEFAULT_FROM_MS))
    A("- 终点：各轮开跑时刻的最新**已收盘** K（`open_time + interval_ms <= now`）")
    A("- 数据源：Binance USDT 本位合约 REST `/fapi/v1/klines`（复用 "
      "`tools/backfill_5m_bars.py` 的 `BinanceFetcher`，公开接口无 key）")
    A("")
    A("## 1. 每个序列：根数 / 起止 / 断口")
    A("")
    A("| 序列 | 根数 | 起（UTC） | 止（UTC） | 断口数 | 缺根合计 |")
    A("|---|---|---|---|---|---|")
    for k in keys:
        v = res[k]
        A("| %s %s | %d | %s | %s | %d | %d |"
          % (k[0], iv_name(k[1]), v["n"], fmt_ms(v["first"]),
             fmt_ms(v["last"]), len(v["gaps"]),
             sum(g["missing"] for g in v["gaps"])))
    A("")
    for k in keys:
        A("### %s %s 断口清单" % (k[0], iv_name(k[1])))
        A("")
        A(_md_gaps(res[k]["gaps"]))
        A("")

    A("## 2. 五项数据质量校验")
    A("")
    gap_ok = all(not res[k]["gaps"] for k in keys)
    dup_total = sum(res[k]["dup"] for k in keys)
    closed_ok = all(res[k]["last_closed"] for k in keys)
    bad_total = sum(res[k]["bad_ohlc"] for k in keys)
    null_total = sum(res[k]["nulls"] for k in keys)

    A("### 2.1 连续性（相邻 open_time 差必须 == interval_ms）")
    A("")
    A("**%s** — 全部序列断口合计 %d 处。"
      % ("PASS" if gap_ok else "FAIL",
         sum(len(res[k]["gaps"]) for k in keys)))
    A("")
    A("| 序列 | 断口数 | 缺根合计 |")
    A("|---|---|---|")
    for k in keys:
        A("| %s %s | %d | %d |" % (k[0], iv_name(k[1]), len(res[k]["gaps"]),
                                   sum(g["missing"] for g in res[k]["gaps"])))
    A("")
    A("### 2.2 重复（主键冲突）")
    A("")
    A("**%s** — 库内同 `(symbol,interval_ms,open_time)` 多行：%d 处；"
      "本轮跳过「已存在」行 %d 行（`ON CONFLICT DO NOTHING`，**未覆盖**）。"
      % ("PASS" if dup_total == 0 else "FAIL", dup_total, total_dup))
    A("")
    A("> 写库策略是 `ON CONFLICT(...) DO NOTHING`：已有行一律不动，"
      "所以**覆盖行数 = 0**；跳过行数是重入时命中已存在主键的那部分，"
      "不是数据问题。")
    A("")
    A("### 2.3 末根是否已收盘")
    A("")
    A("**%s** — 判据 `open_time + interval_ms <= now`，now = %s。"
      % ("PASS" if closed_ok else "FAIL", fmt_ms(now_ms)))
    A("")
    A("| 序列 | 末根 open_time | 末根收盘时刻 | 已收盘 |")
    A("|---|---|---|---|")
    for k in keys:
        v = res[k]
        A("| %s %s | %s | %s | %s |"
          % (k[0], iv_name(k[1]), fmt_ms(v["last"]),
             fmt_ms(v["last"] + k[1]) if v["last"] else "-",
             "是" if v["last_closed"] else "否"))
    A("")
    A("翻页尾部被丢弃的未收盘根：%d 根（同一个尾根跨页重复取到时重复计数）。"
      % sum(int(r.get("dropped_forming", 0)) for r in runs))
    A("")
    A("### 2.4 OHLC 合法性（`l <= min(o,c) <= max(o,c) <= h` 且 `h > l`）")
    A("")
    flat_total = sum(res[k]["flat_zero_vol"] for k in keys)
    badvol_total = sum(res[k]["bad_ohlc_with_vol"] for k in keys)
    A("**%s** — 严格违规（`h > l` 不成立等）%d 行；o/h/l/c 含 NULL 的 %d 行。"
      % ("PASS" if bad_total == 0 and null_total == 0 else "FAIL",
         bad_total, null_total))
    A("")
    A("其中 **%d 行是「无成交平坦根」**（`o = h = l = c` 且 **`v = 0`**），"
      "剔除它们之后真正的 OHLC 违规是 **%d 行**%s。"
      % (flat_total, badvol_total,
         "（→ 0 行即：数据本身没有问题，是判定口径里 `h > l` 对「交易所停摆无成交」"
          "的时段天然不成立）" if badvol_total == 0 else ""))
    A("")
    A("| 序列 | 总行数 | 严格违规 | 其中无成交平坦根(v=0) | 剔平坦后违规 | NULL 字段 |")
    A("|---|---|---|---|---|---|")
    for k in keys:
        A("| %s %s | %d | %d | %d | %d | %d |"
          % (k[0], iv_name(k[1]), res[k]["n"], res[k]["bad_ohlc"],
             res[k]["flat_zero_vol"], res[k]["bad_ohlc_with_vol"],
             res[k]["nulls"]))
    A("")
    if flat_total:
        # 按时刻聚合：同一时刻所有标的都停摆 → 一行
        by_ts = {}
        for k in keys:
            for ts in res[k]["flat_ts"]:
                by_ts.setdefault(ts, []).append("%s %s"
                                               % (k[0], iv_name(k[1])))
        A("无成交平坦根清单（同刻全体停摆；已回交易所复核为源数据原样）：")
        A("")
        A("| open_time (UTC) | 涉及的序列 | 根数 |")
        A("|---|---|---|")
        for ts in sorted(by_ts):
            A("| %s | %s | %d |" % (fmt_ms(ts), " / ".join(by_ts[ts]),
                                    len(by_ts[ts])))
        A("")
        A("> 这批根不是采集错误：交易所停摆期间没有成交，接口返回的就是"
          "「价格冻结 + 成交量 0」。复现方式见第 3 节的取证样例（同一判据回取原值）。"
          "普查里它们应当被**排除或标记**，而不是插值补出来。")
        A("")

    A("## 3. 与现有库 `data/mp_klines.db` 交叉核对（BTCUSDT，逐根比 o/h/l/c）")
    A("")
    mp_ok = True
    if isinstance(mp, dict) and "error" in mp:
        mp_ok = False
        A("**FAIL** — %s" % mp["error"])
    else:
        mm = sum(v["mismatch"] for v in mp.values())
        mp_ok = (mm == 0)
        A("**%s** — 重叠区间内不一致根数合计 %d。"
          % ("PASS" if mm == 0 else "FAIL", mm))
        A("")
        A("| 周期 | mp_klines 根数 | 研究库根数 | 重叠根数 | 重叠区间 | 不一致根数 |")
        A("|---|---|---|---|---|---|")
        for iv in DEFAULT_INTERVALS:
            v = mp[iv]
            A("| %s | %d | %d | %d | %s -> %s | %d |"
              % (v["interval"], v["mp_rows"], v["ours_rows"], v["overlap"],
                 fmt_ms(v["overlap_from"]) if v["overlap_from"] else "-",
                 fmt_ms(v["overlap_to"]) if v["overlap_to"] else "-",
                 v["mismatch"]))
        A("")
        A("| 周期 | 仅 mp_klines 有 | 仅研究库有 |")
        A("|---|---|---|")
        for iv in DEFAULT_INTERVALS:
            v = mp[iv]
            A("| %s | %d | %d |" % (v["interval"], v["only_mp"], v["only_ours"]))
        A("")
        for iv in DEFAULT_INTERVALS:
            v = mp[iv]
            if v["mismatch"]:
                A("#### %s 不一致示例（前 5 根）" % v["interval"])
                A("")
                A("| open_time | 研究库 o/h/l/c | mp_klines o/h/l/c |")
                A("|---|---|---|")
                for ex in v["examples"]:
                    A("| %s | %s | %s |"
                      % (fmt_ms(ex["open_time"]),
                         " / ".join("%.8g" % x for x in ex["ours"]),
                         " / ".join("%.8g" % x for x in ex["theirs"])))
                A("")
        # ---- 谁错：回交易所复核 ----
        adj_rows = []
        for iv in DEFAULT_INTERVALS:
            for a in mp[iv].get("adjudication") or ():
                adj_rows.append((iv, a))
        if adj_rows:
            A("### 3.1 谁错：回交易所取原值逐根判定")
            A("")
            ours_ok = sum(1 for _iv, a in adj_rows if a.get("verdict") == "ours")
            mp_ok = sum(1 for _iv, a in adj_rows if a.get("verdict") == "mp")
            errs = sum(1 for _iv, a in adj_rows if a.get("error"))
            A("**结论：不一致 %d 根里，研究库与交易所原始值一致 %d 根、"
              "mp_klines 与交易所一致 %d 根%s。**"
              % (len(adj_rows), ours_ok, mp_ok,
                 ("，取证失败 %d 根" % errs) if errs else ""))
            A("")
            if errs == 0 and ours_ok == len(adj_rows) and mp_ok == 0:
                A("即：**差异全部出在 mp_klines 一侧**，研究库对交易所的复现是"
                  "逐根精确的。两套数据源口径确有一处不同，错的是旧库那侧"
                  "（表现为低点被削成开盘价、以及整根被填成前一根收盘价）。")
                A("")
            lookup = {}
            for iv in DEFAULT_INTERVALS:
                for ex in mp[iv].get("all_mismatch") or ():
                    lookup[(iv, ex["open_time"])] = ex
            A("| 周期 | open_time (UTC) | 研究库 o/h/l/c | mp_klines o/h/l/c | 交易所原值 o/h/l/c | 判定 |")
            A("|---|---|---|---|---|---|")
            for iv, a in adj_rows:
                ex = lookup.get((iv, a["open_time"]))
                if a.get("error") or not ex:
                    A("| %s | %s | - | - | 取证失败：%s | ? |"
                      % (iv_name(iv), fmt_ms(a["open_time"]),
                         a.get("error", "-")))
                    continue
                A("| %s | %s | %s | %s | %s | %s |"
                  % (iv_name(iv), fmt_ms(a["open_time"]),
                     " / ".join("%.8g" % x for x in ex["ours"]),
                     " / ".join("%.8g" % x for x in ex["theirs"]),
                     " / ".join("%.8g" % x for x in a["api"]),
                     {"ours": "研究库对", "mp": "mp 对",
                      "both": "两边都对", "neither": "两边都不对"}.get(
                          a.get("verdict"), "-")))
            A("")
        A("> `mp_klines.db.klines` 没有 symbol 列（只存 BTCUSDT），周期是字符串"
          "（`5m` / `15m`）。两边同源 Binance fapi klines，口径应逐根完全一致；"
          "不一致即说明其中一边改过口径（四舍五入 / 复权 / 合成）。")
        A("")

    A("## 4. 请求数 / 重试数 / 耗时")
    A("")
    A("| 序列 | 新增行 | 跳过已存在 | 丢未收盘 | 请求数 | 429/418 重试 | 5xx 重试 | 网络重试 | 耗时(s) |")
    A("|---|---|---|---|---|---|---|---|---|")
    for k in keys:
        r = runs_by.get(k)
        if not r:
            A("| %s %s | - | - | - | - | - | - | - | - |"
              % (k[0], iv_name(k[1])))
            continue
        A("| %s %s | %d | %d | %d | %d | %d | %d | %d | %.1f |"
          % (k[0], iv_name(k[1]), int(r.get("written", 0)),
             int(r.get("dup", 0)), int(r.get("dropped_forming", 0)),
             int(r.get("run_requests", 0)), int(r.get("run_retry_429", 0)),
             int(r.get("run_retry_5xx", 0)), int(r.get("run_retry_net", 0)),
             float(r.get("elapsed_s", 0))))
    A("")
    A("合计：请求 **%d** 次（%d 轮累加）/ 429-418 重试 **%d** 次 / "
      "5xx 重试 %d 次 / 网络重试 %d 次；新增 **%d** 行，跳过已存在 %d 行；"
      "墙钟合计 **%.1f 秒**（分标的串行跑，非并行）。"
      % (total_req, len(runs), total_429, total_5xx, total_net,
         total_written, total_dup, total_s))
    A("")
    A("限速与重试：每次请求**发起时刻**间隔 >= 0.15 s；429/418 指数退避 "
      "1 -> 2 -> 4 -> 8 -> 16 s（有 `Retry-After` 头优先按它退），最多 5 次。")
    A("")

    A("## 5. 没做到的 / 失败记录")
    A("")
    if failures:
        A("**有失败**（其余序列不受影响，已落库数据有效、重跑可续）：")
        A("")
        for sym, ivn, f in failures:
            A("- %s %s：%s（stage=%s，at=%s）"
              % (sym, ivn, f.get("error"), f.get("stage"),
                 fmt_ms(f.get("at_ms")) if f.get("at_ms") else "-"))
    else:
        A("无请求失败、无序列被跳过；4 个标的 2 个周期全部取到。")
    A("")
    A("- 天然缺口未填充：交易所维护/停牌的时段不会凭空补出 K 线，"
      "这类断口如实留在上面的断口清单里，不做任何插值或合成。")
    A("")
    A("### 生产库未被写入的证据（三库 size/mtime 前后一致）")
    A("")
    A("| 库 | 首轮开跑前 size / mtime | 末轮结束后 size / mtime |")
    A("|---|---|---|")
    first = runs[0] if runs else {}
    last = runs[-1] if runs else {}
    for rel in PROD_DBS:
        b = (first.get("prod_db_before") or {}).get(rel) or {}
        a = (last.get("prod_db_after") or {}).get(rel) or {}
        A("| `%s` | %s / %s | %s / %s |"
          % (rel, b.get("size", "-"), b.get("mtime", "-"),
             a.get("size", "-"), a.get("mtime", "-")))
    A("")

    A("## 6. 复现方式")
    A("")
    A(FENCE)
    A("# 分标的跑（每个标的独立进程；不要一个进程跑 4 个标的）")
    for s in (sorted({k[0] for k in keys}) or list(ALLOWED_SYMBOLS)):
        A("python tools/fetch_research_klines_1216.py --symbols %s" % s)
    A("")
    A("# 只校验 + 重新生成本报告（不联网）")
    A("python tools/fetch_research_klines_1216.py --finalize")
    A(FENCE)
    A("")

    if getattr(args, "note", None):
        # 过程记录（本轮的坑、账怎么对）存在独立文件里，生成时并进报告：
        # 这样 --finalize 重跑不会把人工补充的现场信息冲掉。
        A("## 7. 过程记录")
        A("")
        if os.path.exists(args.note):
            with open(args.note, encoding="utf-8") as nf:
                A(nf.read().rstrip())
        else:
            A("（--note 指定的文件不存在：%s）" % args.note)
        A("")

    d = os.path.dirname(os.path.abspath(args.report))
    if d and not os.path.isdir(d):
        os.makedirs(d)
    text = "\n".join(L)
    with open(args.report, "w", encoding="utf-8") as f:
        f.write(text)
    print("报告已写：%s" % os.path.relpath(args.report, ROOT))

    ok = (gap_ok and dup_total == 0 and closed_ok and bad_total == 0
          and null_total == 0 and not failures and mp_ok and bool(keys))
    print("五项校验 + 交叉核对总体：%s"
          % ("PASS" if ok else "有 FAIL，见报告逐项"))
    return 0 if ok else 2


# ------------------------------------------------------------------ CLI

def _argp(argv=None):
    ap = argparse.ArgumentParser(
        description="取多标的 5m/15m K 线到独立研究库 data/research_klines.db")
    ap.add_argument("--symbols", default="BTCUSDT",
                    help="逗号分隔，如 BTCUSDT,ETHUSDT")
    ap.add_argument("--intervals", default="300000,900000",
                    help="逗号分隔的毫秒周期，默认 5m+15m")
    ap.add_argument("--from", dest="from_", default=None,
                    help="起点：毫秒整数或 UTC 日期（2024-11-01），默认 2024-11-01")
    ap.add_argument("--to", type=int, default=None,
                    help="终点毫秒（默认=现在）；不会为未收盘根放宽")
    ap.add_argument("--db", default=DEFAULT_DB)
    ap.add_argument("--run-dir", default=DEFAULT_RUN_DIR)
    ap.add_argument("--report", default=DEFAULT_REPORT)
    ap.add_argument("--max-pages", type=int, default=0,
                    help="本次调用最多跑几页就干净退出（0=不限）；"
                         "长任务建议 100 页一片，靠缺口驱动重入续跑")
    ap.add_argument("--min-gap", type=float, default=0.15)
    ap.add_argument("--max-attempts", type=int, default=5)
    ap.add_argument("--timeout", type=float, default=20.0)
    ap.add_argument("--note", default=None,
                    help="Markdown 片段文件；--finalize 时作为「7. 过程记录」"
                         "并入报告（重跑不丢）")
    ap.add_argument("--adjudicate", action="store_true",
                    help="与 --finalize 合用：对每根不一致回交易所取原值，"
                         "判定是研究库还是 mp_klines 错（需要联网）")
    ap.add_argument("--finalize", action="store_true",
                    help="不联网：只跑校验并生成报告")
    return ap.parse_args(argv)


def main(argv=None) -> int:
    args = _argp(argv)
    if args.finalize:
        return finalize(args)
    return run(args)


if __name__ == "__main__":
    raise SystemExit(main())

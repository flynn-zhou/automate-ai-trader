# -*- coding: utf-8 -*-
"""计划源：从库里**产出**新计划，而不只是推进已有预期。

这个缺口有多严重
----------------

`engine._step_pending()` 只做一件事：把**已经存在**的 live 预期往前推一根。
它从不产出新预期。也就是说，如果没有人另外往 `pending_theses` 里插行，
系统会「完美地管理一个空集合」——

  · 引擎每根 5m 都在跑，日志正常，看板正常
  · 永远没有新计划 → 永远不下单 → 用户看到的只是「策略没信号」

这和「策略确实没信号」在事后**完全无法区分**。所以计划源不能被省掉。

为什么放在包里而不是 tools 里
-----------------------------

`tools/_smoke_pending_plan.py` 里已经有一份等价的加载逻辑（离线冒烟用）。
生产要用的必须是**同一份**：两份 SQL 各自演化，迟早一份改了列名、
另一份还在读旧列 —— 而这个项目已经因为「同一事实两个来源」出过 14 次事。
所以：
  · 数据加载与窗口构建的**唯一实现**在 `plan_source.py`
  · `tools/_smoke_pending_plan.py` 反过来 import 它

口径提醒（都不是我定的，是既有实现）
------------------------------------

- 1h 来自**区间库**的 `bars_1h`，列名是 `open/high/low/close/volume`
  （不是 `o/h/l/c/v`）。读错不报错，只会全变成 NaN。
- 15m / 5m 来自 **kbar 库**的 `kbar_evolution`（列名 `o/h/l/c/vol`）。
- 开仓窗口的 `tag` 来自**区间库**的 `range_evolution`，方向与「区间是否形成」
  由区间引擎写库时算好，这里**不重新推导**。
- `LinePoint` 的字段顺序是 `(price, src_ts, ready_ms)` —— **一律关键字传**，
  按位置传不会报错，只会把 price 变成时间戳，于是所有形态静默归零。
"""
from __future__ import annotations

import os
import sqlite3
import time
import logging
from typing import Any, Dict, List, Optional, Sequence, Tuple

from . import pending_plan as P
from . import thesis as T

logger = logging.getLogger(__name__)

#: 生产库默认路径（相对仓库根）。
DEFAULT_KBAR_DB = os.path.join("data", "kbar.db")
#: ★ 权威口径：区间库在生产上叫 `market_range.db`
#:   （见 `ai_trader/kbar/build.py: DEFAULT_RANGE_DB`）。
#:   `market_range_rebuilt.db` 是**本地分析产物**，不是生产文件。
#:   ★ 我第一版把它当默认值，直接导致计划源在
#:     服务器上返回 None —— 本地跑得通，上线就哑。
DEFAULT_RANGE_DB = os.path.join("data", "market_range.db")

#: 区间库候选名（按优先序）。生产用第一个；
#: 第二个只是本地分析副本，为了让本地回放能跑。
RANGE_DB_CANDIDATES = ("market_range.db", "market_range_rebuilt.db")

#: 回看根数。**None = 取全量历史**。
#:
#: ★ 这里碰到过一个非常典型的陷阱：
#:   最初拿 240 根 15m（= 2.5 天）当回看，结果产出 **0 条计划**。
#:   原因不是代码错，是开仓窗口本来就稀有：
#:   180 天里只有 **7 个**，而最后一个距今 **43 天**。
#:   于是“回看 2.5 天”在数据上是合法的，却永远不可能碰到窗口。
#:   这种失败不报错，只表现为「策略没信号」—— 和真没信号一模一样。
#:
#:   全量也不贵：1h 4319 行 + 15m 6000 行，内存量级完全可以。
#:   真要限制就显式传，不要用一个“看起来合理”的默认值。
LOOKBACK_15M: Optional[int] = None

#: ★★ 1+2 修复（2026-12-08）：**探测器扫描**用多少根 15m。
#:
#:   为什么不能只靠 `LOOKBACK_15M`：那个是**窗口构建**的回看，必须全历史
#:   （180 天只有 7 个窗口，砍短就永远碰不到窗口 —— 见上一条注释）。
#:   但同一个切片也被拿去给探测器逐根扫描，于是每轮产出 **1156 条**计划，
#:   而引擎只收 `claim_ts == 当前根` 的那一条 → 99.9% 当场丢弃，
#:   每轮白扫 7 个月。
#:
#:   所以两件事必须分开：
#:     · `LOOKBACK_15M`     → 窗口构建（保持 None = 全历史）
#:     · `DETECT_LOOKBACK_15M` → 探测器扫描（有界）
#:
#:   取 600 根 15m（≈ 6 天）：三条形态最长的回看需求是
#:   `reject_window=10`（EMA 拒绝）、`v_lookback=3`（倒V）、
#:   `wick_tolerance_bars=2`（三引线），再加 100m 的重定价窗口，
#:   600 根留有 50 倍余量。**探测器只看过去**（`series[k] for k < i`），
#:   所以切片不影响任何一根的判据 —— 这一点由现有测试锁住。
DETECT_LOOKBACK_15M: int = 600

#: 建窗口用的量能口径。
#:
#: ★★ 2026-11-29 修正（D 批）：这里原来写死 `1.5`，与
#:    `PendingParams` 的 `3.0` **不一致** —— 而上一行注释自己就写着
#:    「与 `PendingParams` 一致，**不许在这里另调**」。注释是对的，值是错的。
#:
#:    后果：`build_open_windows` 用 1.5 判放量，`PendingParams.vol_mult`
#:    用 3.0 判，于是 VOL-1（用户 2026-11-26 重新定的「均量 3 倍」门槛）
#:    **从来没有真正生效过** —— 窗口是按 1.5 建的，谁都没比较过这两个数。
#:    用户原话：「量能门槛要跟最近相比大于 3 就行…1.5 是噪声级」。
#:
#:    现在直接引用 `pending_plan` 的常量，物理上不可能再分叉
#:    （不是「两份一样的值」，是**同一个对象**）。
WINDOW_VOL_MULT = P.WINDOW_VOL_MULT
WINDOW_VOL_MULT_BY_TAG = P.WINDOW_VOL_MULT_BY_TAG
WINDOW_VOL_WIN = P.WINDOW_VOL_WIN


class _H1Bar(object):
    """1h K 线的轻量载体（带成交量）。

    ★ 为什么要有这个类：`P._Bar` 只有 `ts/o/h/l/c`，**没有 v**。
      而 `build_open_windows` 与 `break_support` 都要读量能；缺属性不抛错，
      会走 `getattr(..., 0.0)` 兜底 → 量能恒为 0 → 判据静默失效。
      所以量能必须在这里显式注入，不允许靠 `_Bar` 自己带。

    ★ 2026-12-08：原来这是 `_windows()` **内部**的类，局部于那个方法。
      新增 `_bars_1h_vol()` 复用时会 NameError —— 那种错误在源码字符串式
      测试下看不出来，只在真跑时才炸。提到了模块级。
    """

    __slots__ = ("ts", "o", "h", "l", "c", "v")

    def __init__(self, b: Any, vols: Optional[Dict[int, float]] = None) -> None:
        self.ts, self.o, self.h, self.l = b.ts, b.o, b.h, b.l
        self.c = b.c
        _m = vols or {}
        self.v = float(_m.get(int(b.ts),
                            float(getattr(b, "v", 0.0) or 0.0)) or 0.0)


def resolve_range_db(directory: str) -> str:
    """在 `directory` 里找区间库，返回绝对路径；找不到返回 ""。

    ★ 为什么要一个函数而不是一个常量：
      区间库的**目录**由交易库位置推导（与 kbar 库同一个口径），
      不能再开一个 env（多一个 env 就多一个“代码读了但模板没写”的缺口）。
    """
    if not directory:
        return ""
    for name in RANGE_DB_CANDIDATES:
        cand = os.path.join(directory, name)
        if os.path.exists(cand):
            return cand
    return ""


def _ro(path: str) -> sqlite3.Connection:
    if not os.path.exists(path):
        raise FileNotFoundError("库不存在：%s" % path)
    return sqlite3.connect("file:%s?mode=ro" % path, uri=True)


class PlanSource:
    """从 kbar / 区间两个库产出待挂单计划。

    用法（生产）：

        src = PlanSource(book_provider=self.pending_lines, symbol="BTCUSDT")
        plans, stats = src.plans(now_ms, self._pending_params())
    """

    def __init__(self, book_provider=None,
                 kbar_db: str = DEFAULT_KBAR_DB,
                 range_db: str = DEFAULT_RANGE_DB,
                 symbol: str = "BTCUSDT",
                 lookback_15m: Optional[int] = LOOKBACK_15M,
                 vol_by_tag_provider=None,
                 trade_db: Optional[str] = None,
                 shadow_db: Optional[str] = None):
        """
        Args:
            vol_by_tag_provider: ``() -> Dict[str, float]``，每轮现读的
                量能门槛表。默认返回常态表 `WINDOW_VOL_MULT_BY_TAG`。

                ★ 为什么是**可调用**而不是一个值：样本生成模式会在预算打穿时
                  **自己关掉**，那个「关」必须能被每轮读到；写成构造时的值
                  就变成「改完要重启」，而重启会让模式复活。
        """
        self.book_provider = book_provider
        self.vol_by_tag_provider = (vol_by_tag_provider
                                    or (lambda: dict(WINDOW_VOL_MULT_BY_TAG)))
        self.kbar_db = kbar_db
        self.range_db = range_db
        # ★ 连赢影子观测的两个库。默认与**区间库同目录** —— 生产上
        #   market_range / market_trade / market_pending 都在 data/ 下，
        #   所以不必再让 main.py 多传两个路径（少一处可漂移的配置）。
        #   显式传空串 = 关掉观测（测试与离线回放用）。
        _ddir = os.path.dirname(range_db) or os.path.join("data")
        self.trade_db = (trade_db if trade_db is not None
                         else os.path.join(_ddir, "market_trade.db"))
        self.shadow_db = (shadow_db if shadow_db is not None
                          else os.path.join(_ddir, "streak_shadow.db"))
        self.symbol = symbol
        self.lookback_15m = (None if lookback_15m is None
                             else int(lookback_15m))

    # ------------------------------------------------------------ 数据加载

    def _evolution(self, interval_ms: int,
                   limit: Optional[int] = None) -> List[Any]:
        """kbar 库里的演化 K 线（列名 `o/h/l/c/vol`）。"""
        con = _ro(self.kbar_db)
        sql = ("select ts,o,h,l,c,vol from kbar_evolution"
               " where symbol=? and interval_ms=? order by ts desc")
        args = [self.symbol, int(interval_ms)]
        if limit is not None:
            sql += " limit ?"
            args.append(int(limit))
        try:
            rows = con.execute(sql, args).fetchall()
        finally:
            con.close()
        rows.reverse()                     # 取最近 N 根，再按时间正序
        return [P._Bar(int(r[0]), float(r[1]), float(r[2]), float(r[3]),
                       float(r[4])) for r in rows]

    def _bars_1h(self, limit: Optional[int] = None) -> List[Any]:
        """区间库的 1h（★ 列名是完整单词，不是 o/h/l/c/v）。"""
        con = _ro(self.range_db)
        sql = ("select ts,open,high,low,close,volume from bars_1h"
               " where symbol=? order by ts desc")
        args = [self.symbol]
        if limit is not None:
            sql += " limit ?"
            args.append(int(limit))
        try:
            rows = con.execute(sql, args).fetchall()
        finally:
            con.close()
        rows.reverse()
        return [P._Bar(int(r[0]), float(r[1]), float(r[2]), float(r[3]),
                       float(r[4])) for r in rows]

    def _h1_src_map(self) -> Dict[int, Optional[str]]:
        """`{ts: 'official'|'local'|None}` —— 每根 1h 的数据来源。

        决策闸要用它：`PlanContext.h1_prev2_amp()` 只接受 official 的振幅，
        因为本地 1h 是逐笔聚合出来的，长周期会因断线丢成交而偏窄
        （实测 19.4% 的小时振幅不足真值 80%）。

        取不到 src 列（老库还没迁移）时返回 **{}**，也就是"全部未验证"。
        这是刻意的 fail-closed：宁可暂时不出三引线计划，也不要拿没对过账的
        振幅定价。空 dict 与 None 的区别就在这 —— None 表示"不启用闸门"，
        只有测试/回测才会那样构造上下文。
        """
        con = _ro(self.range_db)
        try:
            rows = con.execute(
                "select ts, src from bars_1h where symbol=?",
                (self.symbol,)).fetchall()
        except Exception as e:
            logger.warning("读 bars_1h.src 失败（将按「全部未验证」处理，"
                           "三引线暂不出计划）：%s", str(e)[:120])
            return {}
        finally:
            con.close()
        return {int(r[0]): (r[1] if len(r) > 1 else None) for r in rows}

    def _tags(self) -> Dict[int, Tuple[str, str]]:
        """`range_evolution` 的 `(tag, direction)`，按 1h 整点索引。"""
        con = _ro(self.range_db)
        try:
            rows = con.execute(
                "select ts,tag,direction from range_evolution"
                " where symbol=? order by ts", (self.symbol,)).fetchall()
        finally:
            con.close()
        return {int(r[0]): ((r[1] or ""), (r[2] or "")) for r in rows}

    def _h1_volumes(self) -> Dict[int, float]:
        """1h 量能：直接读区间库的 bars_1h.volume（全历史）。

        ★★ 2026-12-10（T216）改：原来是从 kbar.db 的 kbar_evolution
          按 15m 行聚合，理由是「bars_1h.volume 常为 0」。

          这个理由**在生产库上已不成立**：实测 bars_1h 3057 根（08-04 →
          12-10），3057 根全部有量。而 kbar_evolution 只有最近约 24 小时
          —— 它是**增量写入的派生表**，每次构建只喂 22 根
          （见 kbar_meta 的 source:BTCUSDT:15m:facts，bars=22）。

          后果不是报错，是**开仓窗口几乎全部消失**：
          build_open_windows 里 ref <= 0 直接 continue，于是
          「量能参考缺失」和「这根确实没量」长得一模一样，一声不响。
          实测按旧路径建窗只有 **1** 个窗口；按 bars_1h 口径有 **52** 个。

        ★ 两个来源是**同一份真值**，这点逐小时核对过：重叠的 24 小时里
          22 个小时比值精确 1.0000，另 2 小时是 15m 根不全（0.744 / 0.90）。
          所以这次换的不是「口径」，是「覆盖」——同一份数的更长历史。

        ★ 为什么量缺失时**只告警、不回退**到 15m 聚合：回退会造出第二个
          真值来源，正是本仓库反复吃亏的「同一事实两个来源」。缺量就该
          fail-closed（跳过那个小时），但必须**看得见** —— 所以有 0 就喊一次，
          计数变了才再喊，避免每小时刷屏。
        """
        con = _ro(self.range_db)
        try:
            rows = con.execute(
                "select ts, volume from bars_1h where symbol=?",
                (self.symbol,)).fetchall()
        finally:
            con.close()
        vols = {int(r[0]): float(r[1] or 0.0) for r in rows}
        zero = sum(1 for v in vols.values() if v <= 0)
        if zero and zero != getattr(self, "_vol_zero_logged", None):
            self._vol_zero_logged = zero
            logger.warning(
                "1h 量能有 %d/%d 根为 0（%s）：这些小时的开仓窗口会被判"
                "「量能参考缺失」而跳过。若这个数突然变大到接近全库，"
                "说明 bars_1h 的量能掉空了 —— 窗口会静默消失。",
                zero, len(vols), self.symbol)
        return vols

    # ------------------------------------------------------------ 上下文

    def context(self) -> P.PlanContext:
        """把三个库拼成一个 `PlanContext`（含开仓窗口）。

        ★ 1+2（2026-12-08）：**窗口用全历史、探测器用短回看**，两者分开。
          以前同一个 `self.lookback_15m` 同时决定这两件事，于是要么窗口碰不到
          （短），要么每轮产出上千条历史计划（长）—— 二选一都是错。
        """
        n = self.lookback_15m           # 窗口构建的回看（默认 None = 全历史）
        b1h = self._bars_1h(None if n is None else max(96, n // 4 + 96))
        book = self.book_provider() if self.book_provider else T.LineBook()
        if book is None:
            book = T.LineBook()
        # 窗口必须先按**全历史** 1h 建好，否则会漏掉几个月前的突破。
        windows = self._windows(b1h, book)
        # 探测器只在其上扫最近 `DETECT_LOOKBACK_15M` 根。
        dn = int(DETECT_LOOKBACK_15M)
        b15 = self._evolution(900_000, dn)
        b5 = self._evolution(300_000, dn * 4)
        return P.PlanContext(bars15=b15, book=book, bars_1h=b1h, bars_5m=b5,
                             windows=windows, h1_src=self._h1_src_map())

    def _windows(self, b1h: Sequence[Any], book: Any) -> List[Any]:
        """开仓窗口：只在「顺向带量突破 → 下一个区间形成过程」里出计划。"""
        tags = self._tags()
        vols = self._h1_volumes()

        def tag_of(ts):
            return tags.get(((int(ts) // 3_600_000) * 3_600_000), ("", ""))

        def line_of(ts, key):
            pt = book.at(key, int(ts) + 3_600_000)   # 该 1h 收盘时已就绪
            return None if pt is None else float(pt.price)

        # ★★ LA1 收口（2026-12-10 审计，用户裁决「都一起改」）：
        #   **`vol_future` 从 2 改成 0，生产不再向突破根之后看量。**
        #
        #   旧注释（已作废，留在这里是因为它错得很有教育意义）说：
        #   「实盘的数据末端就是现在，之后 2 小时的量根本还不存在，
        #    `peak` 想含也含不到 —— 所以对生产而言 vol_future=2 与 0
        #    在数据层面是同一件事」。**这句只对最近 2 小时的突破成立。**
        #
        #   反例：一个 5 小时前的突破，它「之后 2 小时」的量早就进了库，
        #   `peak` 照样能把它们算进去。于是那个窗口是靠事后才发生的量
        #   成立的，而 `_windows()` 每轮都重建全历史窗口集 ——
        #   窗口会被**追溯性地**创建出来，与回测（vol_future=0）口径不一致。
        #   真实影响被量化过：70 个突破小时里 10 个（20%）属于这种情况。
        #
        #   现在两侧统一走干净口径（只看突破根收盘时已知的量）。
        #   门槛已按窗口数等价换算：突破 3.0→2.2、反转 1.5→1.2，
        #   见 `pending_plan.WINDOW_VOL_MULT` / `WINDOW_VOL_MULT_BY_TAG`。
        #
        #   ★ `WINDOW_VOL_NEAR=2` 保留不动，含义变了但正是用户原意：
        #     它是「附近」的半径，配上 vol_future=0 之后是**只看过去**的
        #     2 根 + 本根 —— 对应用户 2026-11-26 的「先扫后破」（量可能落在
        #     突破根前一根）。向后的那一半从来就没法在决策时知道。
        return P.build_open_windows(
            [_H1Bar(b, vols) for b in b1h], tag_of, line_of,
            vol_mult=WINDOW_VOL_MULT, vol_win=WINDOW_VOL_WIN,
            vol_future=0,
            vol_mult_by_tag=self.vol_by_tag_provider(),
            extra_bars=P.WINDOW_EXTRA_BARS)

    # ------------------------------------------------- break_support（1h）

    def _bars_1h_vol(self, limit: Optional[int] = None) -> List[Any]:
        """1h K 线**带成交量** —— break_support 的「大 K + 量能」判据需要它。

        ★ 为什么不能直接用 `_bars_1h()`：那个函数的 `P._Bar` 只有
          `ts/o/h/l/c`，没有 `v`。而 `break_support.median_volume()` 会去读
          `b.v`；缺属性不是抛错而是走 `getattr(..., 0.0)` 兜底 → 量能基准
          恒为 0 → `vol_rel` 恒为 0 → 所有量能判断静默失效。
          这正是本仓库反复出事的「沉默失效」，所以这里显式补上 volume。
        """
        vols = self._h1_volumes()
        return [_H1Bar(b, vols) for b in self._bars_1h(limit)]

    def _break_support_plans(self, stats: Dict[str, int]) -> List[P.Plan]:
        """1h 突破/跌破左侧未破位 + ema20 反抽不过 + 回撤挂单（不进窗口闸）。

        ★ 为什么不进窗口闸：这套判据自带三重条件（大 K、左侧未测试位、
          ema20 反抽不过），本身已经是完整的入场判据；再套一层 1h 量能窗口
          等于二次过滤。它历史上出单率约 0.5~0.7 笔/天，本来就是低频。

        ★★ 挂单存活时间：这里**只取最近 `PRODUCTION[wait]` 根之内的计划**。
          理由不是省 CPU，而是正确性：计划在突破根之后 `wait` 根内没成交就
          作废，把 5 根前的计划再交上去挂一遍，会让「已过期」变成「刚生成」。
          引擎的 `horizon_min=90`（分钟）与这里的 3 根 1h（=180 分钟）不同口径，
          两者都会生效，取**更短**的那个 —— 也就是说实际有效期是 90 分钟。
          这是当前执行的既有行为，不改它（改挂单存活时间会影响全部形态）；
          只在这里写明，免得下一个人以为 3 小时真的生效了。
        """
        from . import break_support as BS
        try:
            bars = self._bars_1h_vol(None)
        except Exception as e:          # 读库失败不许把整轮计划打掉
            logger.warning("break_support 读 1h 失败，本轮跳过：%s",
                           str(e)[:120])
            stats["%s:read_failed" % BS.KIND] = 1
            return []
        if not bars:
            stats["%s:no_bars" % BS.KIND] = 1
            return []
        params = BS.BreakSupportParams(**BS.PRODUCTION)
        try:
            raw = BS.detect(bars, params)
        except Exception as e:
            logger.warning("break_support 探测异常，本轮跳过：%s",
                           str(e)[:120])
            stats["%s:detect_failed" % BS.KIND] = 1
            return []
        keep_from = len(bars) - 1 - int(params.wait)
        out = []
        for p in raw:
            if int(getattr(p, "bar_index", -1)) < keep_from:
                continue
            out.append(p)
        # ★★ 2026-12-08（用户实测：塔上看不到做多那一半）。
        #
        #   原来这两行只写 `BS.KIND`（= 「跌破左侧支撑回撤挂单」），
        #   而 `BS.detect()` 是 `for short in (True, False)` **双向**产出
        #   （镜像 kind 是「突破左侧阻力回撤挂单」）。于是两个方向的命中
        #   全被记在做空那一条标签下：塔上做多那半永远是盲区，
        #   而且「扫描总数 85」到底是哪一边的 85，谁也说不清。
        #
        #   现在按**每个计划自己的 kind** 分桶 —— 判据只有 `p.kind` 一处，
        #   不在这里重新推方向（推一遍就等于造第二个事实源）。
        #   合计键保留，既有读数与历史对比不因加了两行而断。
        _by_kind: Dict[str, List[Any]] = {}
        for p in raw:
            _k = str(getattr(p, "kind", "") or BS.KIND)
            _by_kind.setdefault(_k, []).append(p)
        for _k, _ps in _by_kind.items():
            stats["%s:扫描总数" % _k] = len(_ps)
            stats["%s:候选" % _k] = sum(
                1 for p in _ps
                if int(getattr(p, "bar_index", -1)) >= keep_from)
        # ★★ 合计口径必须用**独立的键名**。
        #
        #   第一版把合计写进 `BS.KIND`（= 做空那条 kind 的名字），结果
        #   循环里刚写好的「跌破:扫描总数 = 1」被覆盖成 2 —— 做空那格
        #   把**镜像方向的命中也算进了自己头上**。那比原来的盲区更坏：
        #   做多看不见，做空还多算一倍。
        #
        #   `BS.KIND` 这个名字只能属于做空那一条 kind；合计另起一个
        #   一眼能看出是合计的键（带 `合计` 后缀，不会与任何 kind 撞名）。
        stats["%s:合计候选" % BS.KIND] = len(out)
        stats["%s:合计扫描总数" % BS.KIND] = len(raw)
        # ★★ 连赢影子拦截观测（2026-12-09 用户裁定）—— **只记录，不拦截**。
        #
        #   用户问「连赢两单之后拦第三单，会不会把期望跑正」。回测方向对得上
        #   （连赢两单之后那一单：10 笔 9 亏，条件期望 -0.6934R），但 n=10、
        #   p=0.048 卡在边界、无法留出验证。现在真拦就等于拿 14% 的单量下注，
        #   而用户要的是「先把各种路径跑通」。所以：照常出单，只记事件，
        #   攒够 30 次再用**真实成交**判。
        #
        #   ★ 为什么挂在这里：此刻的 `out` 就是「本轮要交上去的计划」，
        #     记录点与出单点是同一份事实。放到引擎里再筛一遍 = 第二个事实源。
        #   ★ try 兜住全部异常：观测失败绝不许把计划打掉。
        try:
            from . import streak_shadow as _SS
            _obs = _SS.observe(out, trade_db=self.trade_db,
                               shadow_db=self.shadow_db,
                               now_ms=int(time.time() * 1000))
            if _obs.get("added"):
                logger.info("连赢影子拦截：新增 %d 条（连赢 %d 单）",
                            _obs["added"], _obs.get("streak", 0))
            if _obs.get("error"):
                logger.warning("连赢影子拦截观测失败：%s", _obs["error"])
        except Exception as _e:
            logger.warning("连赢影子拦截观测异常：%s", str(_e)[:120])
        return out

    # --------------------------------- 15m回调通道多（独立通道形态，已接线）

    #: ★★ 2026-12-14（T265）：「15m回调通道多」的产单适配器 —— **已接线**。
    #:
    #:   ## 状态
    #:
    #:   `plans()` 里有调用点，受 `pending_plan.CHAN_PB_ENABLED` 控制
    #:   （经 `standalone_enabled()` 双闸：白名单 `STANDALONE_KINDS` + 开关）。
    #:   此前这里只是**骨架**：开关 True、代码在跑，而一张单都不产生 ——
    #:   那和「策略没信号」在观测面上完全同形，是本仓库反复吃亏的形状，
    #:   所以本轮把它接上了。
    #:
    #:   ★ 接线 ≠ 口径完整：产单那一侧是研究口径，**执行侧还缺三条出场**
    #:     （见下面「引擎侧待支持」）。缺的部分不假装接好。
    #:
    #:   ## 数据契约（引擎消费方按这个形状读）
    #:
    #:   · `order_price` = `sig.entry`（band60 = 通道 60% 分位）。
    #:     `fill_at_limit_price=True` 保证 `entry == entry_line`
    #:     —— 限价单不会比自己的挂单价成交得更好，这是守约假设；
    #:   · `stop_price`  = `sig.stop`（通道下沿外 buffer / 近 10 根最大振幅 /
    #:     上一次买点极值 三者取**最远**，**没有下限兜底**，见
    #:     `multipin_plan.resolve_stop` —— 2026-12-14 用户裁决删掉了
    #:     「最小止损」这个概念，止损只由结构决定）。
    #:     这一腿**可执行**：引擎按 stop_price 挂结构化止损；
    #:   · `target_price` = **0** = 没有固定止盈。这是**已支持**的语义
    #:     （不是缺口）：`pending_plan.Plan.validate` 放行 0、
    #:     `thesis._hit_target` 对 <=0 恒返回假、engine 在 target<=0 时不下
    #:     止盈单；公共止盈再按 kind 豁免（`policy.is_public_tp_exempt`）；
    #:   · `claim_ts` = 确认根 ts —— 决策时刻就是那根收盘，不提前、不推后；
    #:   · `kind` = `chan_pb_long.KIND`（= `pending_plan.KIND_CHAN_PB`）；
    #:   · `direction` 恒 `UP`：只做多，方向被 `allow_short=False` 焊死。
    #:
    #:   ## 引擎侧待支持（**一条都没接**，逐条列清楚）
    #:
    #:   ① 引擎侧待支持：有效跌破 = 收盘破通道下沿 + **3 根 5m 确认**。
    #:      `thesis` 只有 `invalid_close_price`（**单根**收盘越界即市价平），
    #:      没有「等 3 根 5m 确认」这种表达。所以这里**故意不写**
    #:      `evidence["invalid_close_price"]` —— 写进去就是拿单根口径冒充
    #:      研究口径（两者不是一回事：越界当根就砸收盘会多吃两根的亏损，
    #:      见 `multipin_plan.exit_of` 里「成交当根破位」那段）。
    #:   ② 引擎侧待支持：破位后 `chan_exit_mode="low_stop"` 的括号单 ——
    #:      研究口径是**不砸收盘**，改挂「破位当根最低价」止损、触到才市价平
    #:      （同根同时触及止损与保本单时按止损先成交，不做有利假设）。
    #:      引擎目前没有这条，也没有 `chan_exit_be`。
    #:   ③ 引擎侧待支持：**48 小时**时间上限（horizon=192 根 15m）到期市价平。
    #:      `thesis.horizon_min` 只管**挂单存活**（PENDING 超期撤单），成交之后
    #:      没有任何持仓时长上限；`postfill_stall_bars` 也**不写** —— 那是另一条
    #:      口径（形态边际在 N 根内兑现），与研究口径的 48h 不是一回事，
    #:      填进去等于换一条策略。
    #:   ④ 引擎侧待支持：每根收盘**撤单重挂** + 买点有效性。
    #:      研究侧每根按 j-1 的通道重算挂单价；生产挂单是「挂出就不动」。
    #:      不重挂 = 跑的是另一条规格（实测：ema144 上移后那条线早就不是买点了，
    #:      却还挂在簿上）。买点有效性也只在 `entry_mode="ema144"` 下生效
    #:      （见 `multipin_plan._fill_scan`），band60 没有对应判据。
    #:   ⑤ 引擎侧待支持：真实费率。研究用 0.07%（maker 进 0.02 + taker 出 0.05），
    #:      生产要走真实费率 —— 这条线对成本极敏感
    #:      （见 `reports/chan_pb_long_params_2026-12-14.md` §成本）。
    #:
    #:   ★ 结论：在上述落地之前，**能执行的只有「挂限价单 + 结构化止损」这一半**。
    #:     成交后若既不破止损、也不回抽到止损，仓位会一直挂着（没有通道出场、
    #:     没有 48h 上限）。这不是「差不多能用」，是必须写进报告的缺口。
    #:
    #:   ## 互斥占位（同一时间只允许一笔）
    #:
    #:   研究/回测是**串行**模拟（`free_from` 写法：挂单中或持仓中都算占用，
    #:   见 `tools/bt_multipin.py::simulate` 的「同一时间只允许一单」）。
    #:   计划源只看得到「计划」，看不到成交与持仓，所以只占**能看见的那一段**：
    #:
    #:     · 一轮里最多一笔（`fresh` 只取「确认桶 == 最后一根已收盘 15m」，
    #:       判据用时间戳 `bucket_ts`）；
    #:     · 跨轮用水位线 `_chan_pb_busy_until_ts`：产出一笔后在 `ttl` 根 15m
    #:       （= 挂单存活窗）内不再产出新的。
    #:
    #:   ★ 局限（写在这里，不许当成已解决）：水位线是**进程内**的，重启即失忆；
    #:     而且它只覆盖「挂单存活窗」这一段 —— 成交之后的「同时只持一笔」由
    #:     引擎保证（`engine.pos` 是单个仓位，系统本来就不能同时持两笔）。
    #:     研究口径里「持仓期间也不许开新仓」需要持仓侧信息，计划源拿不到，
    #:     这里**不假装**拿到了。

    #: 「15m回调通道多」的 claim 时钟步长：15m 一根（互斥占位的换算用它）。
    CHAN_PB_BAR_MS: int = 900_000

    def _bear_1h_short_plans(self, ctx):
        """「熊市1h反弹ema200做空」的信号 → 计划（plans() 的追加分支）。

        只读 ctx.bars15（最近 600 根 15m）与 ctx.bars_1h（全历史），不碰库、不碰网络。
        口径（唯一来源 reports/bear_1h_short_params_2026-12-16.md）：
          · 只在 **1h 收盘**那一刻判：最后一根已收盘 15m 必须是 :45（整点后第 45 分），
            此时 1h 事件才刚刚成立（事件 1h 的收盘价 = 这根 15m 的收盘价）；
          · 当前 1h bar 用最后 4 根 15m 现拼（o=第一根 open，h/l=极值，c=最后一根 close）；
            若 bars_1h 里已有同一根，必须与拼出来的逐位对账（对不上 = 同一事实两个来源
            → 本轮不产单、留计数）；
          · 事件存在 且 自上一个已确认 4h 枢轴高回撤 ≤ −30% → 计划：
            SELL **LIMIT** @ 事件 1h 收盘价（= 与研究的「收盘价做空」最贴近的可挂单价：
            市价在挂单价上方 → 立即成交；在下方 → 等反弹回该价成交），止损 = 事件止损
            （反弹高点），无固定止盈（target_price=0），family=reversal（状态机不判
            ema 失效），horizon/stale 在 to_thesis 里对本 kind 置 0；
          · claim_ts = bar_ts = 最后一根已收盘 15m 的 ts（:45 的桶）→ 引擎在这一根
            收盘（= 1h 收盘）把计划变 ARMED 并挂单，下一根 15m 起判成交。
        """
        from . import bear_1h_short as BS
        plans: List[P.Plan] = []
        stats: Dict[str, int] = {}
        kk = BS.KIND
        if not P.standalone_enabled(kk):
            stats["%s:未启用" % kk] = 1
            return plans, stats
        b15 = list(getattr(ctx, "bars15", ()) or ())
        b1h = list(getattr(ctx, "bars_1h", ()) or ())
        if len(b15) < 4 or not b1h:
            stats["%s:no_bars" % kk] = 1
            return plans, stats
        last = b15[-1]
        lts = int(last.ts)
        HOUR = 3_600_000
        if lts % HOUR != 45 * 60_000:
            stats["%s:非整点收盘" % kk] = 1
            return plans, stats
        hour_ts = lts - 45 * 60_000
        q = b15[-4:]
        if any(int(x.ts) != hour_ts + k * 900_000 for k, x in enumerate(q)):
            stats["%s:15m不连续" % kk] = 1
            return plans, stats
        cur = (hour_ts, float(q[0].o), max(float(x.h) for x in q),
               min(float(x.l) for x in q), float(last.c))
        eff = [(int(x.ts), float(x.o), float(x.h), float(x.l), float(x.c))
               for x in b1h]
        if eff and eff[-1][0] == hour_ts:
            prev = eff[-1]
            if any(abs(prev[k] - cur[k]) > 1e-9 for k in (1, 2, 3, 4)):
                stats["%s:1h对账失败" % kk] = 1
                logger.warning(
                    "%s 当前 1h 与 15m 拼出来的那根对不上（%.4f/%.4f/%.4f/%.4f vs"
                    " %.4f/%.4f/%.4f/%.4f），本轮不产单",
                    kk, prev[1], prev[2], prev[3], prev[4],
                    cur[1], cur[2], cur[3], cur[4])
                return plans, stats
        elif not eff or eff[-1][0] < hour_ts:
            eff.append(cur)
        else:
            stats["%s:1h时间倒挂" % kk] = 1
            return plans, stats
        stats["%s:扫描总数" % kk] = 1
        try:
            r = BS.evaluate(eff, t=lts)
        except Exception as e:
            logger.warning("%s 评估异常，本轮跳过：%s", kk, str(e)[:120])
            stats["%s:detect_failed" % kk] = 1
            return plans, stats
        sig = r.get("signal")
        if not sig:
            return plans, stats
        stats["%s:信号" % kk] = 1
        if not r.get("gate_ok"):
            stats["%s:门控关闭" % kk] = 1
            return plans, stats
        entry = float(r["entry_price"])
        stop = float(r["stop_price"])
        if not (stop > entry > 0):
            stats["%s:止损不合法" % kk] = 1
            return plans, stats
        plan = P.Plan(
            kind=kk, direction=P.DOWN, order_type=T.ORDER_LIMIT,
            bar_index=len(b15) - 1, bar_ts=lts,
            order_price=entry, stop_price=stop, target_price=0.0,
            bar_space="15m", claim_ts=lts, claim_on_entry=False,
            family=T.FAMILY_REVERSAL,
            evidence={
                "detector": "bear_1h_short.evaluate",
                "event_kind": sig.get("kind"), "event_i": sig.get("i"),
                "reb": sig.get("reb"), "gap": sig.get("gap"),
                "dd": r.get("dd"), "gate_ok": True,
                "entry_price": entry, "stop_price": stop,
                "signal_ts": hour_ts + HOUR,
                "docs": "reports/bear_1h_short_params_2026-12-16.md",
            })
        plans.append(plan)
        stats["%s:产出" % kk] = 1
        return plans, stats

    def _chan_pb_plans(self, ctx, params=None):
        """把「15m回调通道多」的信号翻成计划（`plans()` 的追加分支）。

        Args:
            ctx: `PlanContext`。只读 `bars15` / `bars5`，**不碰库、不碰网络**。
            params: `MpinParams`；默认 `chan_pb_long.production_params()`。

        Returns:
            `(plans, stats)`。`stats` 的键是 `「kind:原因」`，与 `detect_all`
            同风格。★ 每一条被跳过的信号都必须留下计数 —— 静默过滤是本项目
            最贵的一类 bug（少了一千条没人知道，比报错难查得多）。

        ★★ claim 时钟：为什么 `claim_ts` 是**确认所在的 15m 桶**，不是 5m 确认时刻
        ------------------------------------------------------------------
        2026-12-15 入场确认改到 **5m** 网格（见 `multipin_plan` 模块 docstring）。
        「事件什么时候被观测到」因此精确到 5 分钟，但**下单时刻**受两条硬约束：

          ① `thesis` 只在**粗周期收盘**时把计划变成 ARMED（`thesis.run` 的
             「预期成立」两处发射点：子根路径与粗周期路径），
          ② 引擎的待挂单游标起点 = `bisect_left(15m 开盘序列, claim_ts)`
             （`engine._pending_start_index`），它只能落在 **15m 的开盘时刻**上。

        把 `claim_ts` 设成 5m 确认时刻的后果（已实测，不是推测）：当确认落在桶内
        第 2/3 根 5m 时，`bisect_left` 会指向**下一个桶**，状态机从那里才开始走，
        于是 ARMED 被推迟**整整一根 15m（15 分钟）**；若把 `claim_on_entry` 打开
        改成 5m 时钟，这类信号又会被 `lag > step(300s)` 判成「时钟偏移」直接丢弃。
        两条路都比现状差 —— 而 engine.py 本次不在可改范围内。

        所以这里取：**事件在 5m 上观测（`confirm_ts`/`bar_ts` 都是 5m 时间戳，
        进 evidence 可核对），下单锚点用事件所在的 15m 桶（`bucket_ts`）**。
        结论：改造前后**决策逐条一致**（实测 47/47 的 wick/锚点/成交根/挂单价完全相同），
        差别只是「我们多早**知道**」——这也是这次改动的真实收益，不许吹成「更早下单」。
        真要更早下单，必须先让 thesis/engine 支持子根 ARMED（不在本次范围）。
        """
        from . import chan_pb_long as CH
        # 拒单/降级计数键的**唯一来源**在 multipin_plan（不在这里重写字符串）。
        from . import multipin_plan as MP

        plans: List[P.Plan] = []
        stats: Dict[str, int] = {}
        # ★ 双闸：白名单（STANDALONE_KINDS）+ 开关（CHAN_PB_ENABLED）。
        #   走 `standalone_enabled()` 而不是直接读布尔：那条路径同时挡掉
        #   「没登记的 kind」，判据只有一份实现。
        if not P.standalone_enabled(CH.KIND):
            stats["%s:未启用" % CH.KIND] = 1
            return plans, stats
        # ★ 一律 getattr：本方法是 `plans()` 的**追加分支**，而大量既有用例
        #   （反包开关 / kind 接线 / 离线回放）构造的 ctx 只有 `bars15=[]`
        #   或压根没有 `bars5`。缺属性必须退化成「本轮没数据」，绝不许把整条
        #   计划源打掉 —— 一次 AttributeError 会让四条既有形态一起停产，
        #   而它在日志里只是一行「计划源出错」。
        bars = list(getattr(ctx, "bars15", ()) or ())
        fine5 = list(getattr(ctx, "bars5", ()) or ())
        if len(bars) < 2:
            stats["%s:no_bars" % CH.KIND] = 1
            return plans, stats
        prm = CH.production_params() if params is None else params
        # ★ 探测侧的计数容器（拒单原因 + 「确认退回 15m」降级次数）。必须传：
        #   降级不报错、只把口径悄悄变宽，只有计数器能看出来。
        _drop: Dict[str, int] = {}
        try:
            sigs = CH.detect_long(bars, fine5=fine5 or None, params=prm,
                                  drop=_drop)
        except Exception as e:          # 探测失败不许把整轮计划打掉
            logger.warning("15m回调通道多 探测异常，本轮跳过：%s", str(e)[:120])
            stats["%s:detect_failed" % CH.KIND] = 1
            return plans, stats
        stats["%s:扫描总数" % CH.KIND] = len(sigs)
        # ★★ 确认**降级到 15m**的次数（只有本轮没有 5m 数据时才会 > 0）。
        #   它是「口径变了」的唯一信号 —— 静默降级是本仓最贵的一类 bug。
        _fb = int(_drop.get(MP.REJECT_CONFIRM_FALLBACK_15M, 0) or 0)
        if _fb:
            stats["%s:确认退回15m" % CH.KIND] = _fb
        # ★ 只把「刚收盘那根上刚成立」的信号翻成计划：更早的信号在实盘里
        #   早就过了挂单窗口（ttl=6 根），把它们也交上去 = 让「已过期」变成
        #   「刚生成」（`break_support` 侧踩过同一个坑，见那里的注释）。
        #   引擎那一侧只收 `claim_ts` 落后一个周期以内的计划 —— 那个宽限是
        #   给调度迟到的，不是给历史信号的。
        last = len(bars) - 1
        # ★ 「本根刚成立」的判据用**时间戳**：`bucket_ts` = 确认事件所在的 15m 桶
        #   的开盘时刻；它等于最后一根已收盘 15m 的开盘时刻 ⇔ 本根刚成立。
        #   ★ 值上等价于旧的 `confirm_i == last`（arm_i 就是那个桶的下标），
        #     但生产判定不再经过「下标」这个中间量 —— 确认改到 5m 网格之后，
        #     「下标」有两个位数不同的候选空间，让它退出生产路径是这次改动的
        #     语义目标之一（见 multipin_plan.MpinSignal 的字段注释）。
        _last_ts = int(bars[last].ts)
        fresh = [s for s in sigs if int(s.bucket_ts) == _last_ts]
        stats["%s:本根候选" % CH.KIND] = len(fresh)
        _stale = len(sigs) - len(fresh)
        if _stale:
            stats["%s:非本根(已过期)" % CH.KIND] = _stale
        # ★★ 待成交候选（2026-12-16）：这是本分支**真正**要产出的那一种。
        #
        #   改造前这里每一轮都是 0（扫描 30 / 本根候选 0 / 非本根 30）：
        #   `detect()` 只在成交之后吐信号，而成交根恒晚于锚点桶，两者互斥。
        #   现在 `detect()` 在锚点桶收盘那一轮额外产出 `pending=True` 的候选，
        #   它们的 `bucket_ts` 必然等于最后一根已收盘 15m —— 也就是这里的 fresh。
        #
        #   ★ 两个计数必须分开报：「本轮没有候选」与「本轮有候选但已成交」
        #     在观测面上是完全不同的两件事，混成一个数字就再也查不出来。
        _pend = [s for s in fresh if bool(getattr(s, "pending", False))]
        stats["%s:待成交候选" % CH.KIND] = len(_pend)
        _fresh_filled = len(fresh) - len(_pend)
        if _fresh_filled:
            # ★ 理论上恒为 0：本根候选意味着「成交根还没发生」，而 fill 了的信号
            #   必然带一个晚于锚点的成交根。真出现就是判据分叉，必须响。
            stats["%s:本根候选却已成交" % CH.KIND] = _fresh_filled
        # ---- 互斥占位：同一时间只允许一笔（见上面「互斥占位」那段）----
        # `ttl` 根 15m = 挂单存活窗。窗内再出单 = 同一段回踩挂两次限价单。
        _busy_until = int(getattr(self, "_chan_pb_busy_until_ts", 0) or 0)
        _busy_span = max(1, int(getattr(prm, "ttl", 1) or 1)) * self.CHAN_PB_BAR_MS
        #: 指标序列**懒建一次**：只有真要产单的那一轮才付这份钱。
        #: 每轮无条件 build 一遍在 7 万根历史上是 O(n)/轮的常数税，而本分支
        #: 绝大多数轮次一张单都不产（实测 47 笔 / 2 年），不值得。
        _series = None
        for s in fresh:
            ci = int(s.confirm_i)              # 只用于 Plan.bar_index（同一条 15m 序列）
            claim_ts = int(s.bucket_ts)        # ★ 生产判定只用时间戳
            # ★ 一致性守卫（不变量）：时间戳与下标记的必须是**同一个 15m 桶**。
            #   两者一旦分叉，就说明「同一字段两个下标空间」已经发生 ——
            #   宁可当轮不产单并计数，也不许拿错的时间去挂单。
            if claim_ts <= 0 or claim_ts != int(bars[ci].ts):
                _k = "%s:时间戳与下标不一致" % CH.KIND
                stats[_k] = stats.get(_k, 0) + 1
                continue
            if claim_ts < _busy_until:
                _k = "%s:占用中跳过" % CH.KIND
                stats[_k] = stats.get(_k, 0) + 1
                continue
            # ★★ 2026-12-15：这里**删掉**了「成交根必须等于确认根，否则丢弃」
            #   那条判据（连同它那个 kind:成交根不等于确认根 的计数器）。
            #
            #   为什么删：`_fill_scan` 现在从 `ci + 1` 扫到 `ci + ttl - 1`
            #   （挂单在确认根收盘之后才存在），所以 `fill_i > ci` 是**常态**，
            #   不是异常。真正的成交时点由 `thesis` 的 armed 锚点 +
            #   `fill_allowed()` 判（唯一实现），plan_source 不在这里做第二次判定。
            #
            #   ★ 它以前从不命中，不是因为它对，而是因为它与 `_fill_scan` 里
            #     「从 ci 起扫」互为前提：截断到确认根时扫描窗只剩 ci 一根，
            #     于是「fresh 信号」**必然**满足 fill_i == ci。两处一起改才是
            #     去掉同一对前视；只改一处会让这一分支要么恒真丢弃、要么恒假空转。
            # ★★ 2026-12-16：挂单价按**待成交候选**的口径从已收盘 15m 重算一遍。
            #
            #   为什么不在 detect() 里算完直接搬过来：挂单价是这张单**唯一**
            #   会被交易所执行的价格，它必须只由「此刻已收盘的 15m」决定。
            #   在这里独立算一遍 + 与信号自带的数**逐位对账**，等于把
            #   「探测器读了下标 ci+1 之后的数据」这种失效变成一条可见的统计，
            #   而不是一张价格错位的单。
            #
            #   已成交的信号（pending=False）走 else 分支，用信号自己的成交价 ——
            #   那种信号的挂单价定义在**成交根**上（每根收盘撤单重挂），
            #   与本轮已收盘的 15m 无关，重算没有意义。
            if bool(getattr(s, "pending", False)):
                # ★★ 不许读未收盘的 15m：只有 ci 就是最后一根时，
                #   `entry_line_at(series, ci + 1, ...)` 用到的 e144[ci] /
                #   bars[..ci+1] 才全是已收盘的量。这里显式断言一次，
                #   而不是指望上面那条「时间戳与下标一致」的守卫顺带保证。
                if ci != last:
                    _k = "%s:锚点不是最后收盘的15m" % CH.KIND
                    stats[_k] = stats.get(_k, 0) + 1
                    logger.warning(
                        "15m回调通道多 待成交候选的锚点不是最后一根已收盘 15m"
                        "（ci=%d / last=%d），本轮不产单以免前视", ci, last)
                    continue
                if _series is None:
                    _series = MP.MpinSeries.build(bars, prm)
                _line = MP.entry_line_at(_series, ci + 1, MP.SIDE_UP, prm, bars)
                if _line is None:
                    _k = "%s:挂单价算不出" % CH.KIND
                    stats[_k] = stats.get(_k, 0) + 1
                    continue
                if abs(float(_line) - float(s.entry_line)) > 1e-9:
                    # ★ 分叉就是缺陷：同一个量两个来源。宁可本轮不产单也不许
                    #   拿一个来源不明的价挂出去（挂错价不会报错，只会成交在
                    #   一个没人算过的位置）。
                    _k = "%s:挂单价与信号不一致" % CH.KIND
                    stats[_k] = stats.get(_k, 0) + 1
                    logger.warning(
                        "15m回调通道多 挂单价分叉：产单侧 %.6f vs 信号 %.6f"
                        "（本轮不产单）", float(_line), float(s.entry_line))
                    continue
                order_price = float(_line)
            else:
                # ★ 已成交信号：挂单价 = 成交价（band60 线）。这类信号里
                #   `entry == entry_line`（fill_at_limit_price=True）。
                order_price = float(s.entry)
            plan = P.Plan(
                kind=CH.KIND, direction=P.UP, order_type=T.ORDER_LIMIT,
                bar_index=ci, bar_ts=claim_ts,
                order_price=order_price,
                stop_price=float(s.stop),
                target_price=0.0,                  # 0 = 无固定止盈（见上）
                bar_space="15m",
                evidence=s.evidence({
                    "detector": "chan_pb_long.detect_long",
                    # ★★ 止损/通道线的**取值时刻**（2026-12-16）。
                    #   "prefill_anchor" = 方案 A：锚点桶收盘那一刻算定，
                    #       窗口是 `bars[ci+1-stop_range_n : ci+1]`，通道线是
                    #       e144/e169[ci]。挂单那一刻就能确定，所以这是生产
                    #       **唯一可执行**的口径。
                    #   "fill_bar"       = 方案 B（研究口径）：窗口右端换成
                    #       成交根 fk，通道线取 e144/e169[fk]。挂单时 fk 还不知道。
                    #   两个口径的逐笔差见 reports/prefill_plan_ab_1216.md。
                    "stop_caliber": ("prefill_anchor"
                                     if bool(getattr(s, "pending", False))
                                     else "fill_bar"),
                    # ★ 研究口径的出场参数**放进 evidence**（不是 thesis 字段）：
                    #   引擎还消费不了它们，但接线时不用再翻参数表，也不会与
                    #   「计划上真正生效的」价位分叉。
                    #   注意键名**不是** `invalid_close_price` /
                    #   `postfill_stall_bars` —— 那两个是 thesis 会**真的执行**
                    #   的规则（单根收盘越界 / N 根后时间止损），与本策略的
                    #   「3 根 5m 确认」+「low_stop 括号单」+「48h」不是一回事。
                    "invalid_price": round(float(s.invalid_price), 4),
                    "band_lo": round(float(s.band_lo), 4),
                    "band_hi": round(float(s.band_hi), 4),
                    "chan_exit_mode": str(prm.chan_exit_mode),
                    "chan_exit_be": str(prm.chan_exit_be),
                    "exit_cross_mode": str(prm.exit_cross_mode),
                    "break_confirm_bars": int(prm.break_confirm_bars),
                    "break_confirm_ms": int(prm.break_confirm_ms),
                    "horizon_bars": int(prm.horizon),
                    "horizon_min_research": int(prm.horizon) * 15,
                    "cost_pct": float(prm.cost_pct),
                    "engine_exit_supported": False,
                }),
                claim_ts=claim_ts, claim_on_entry=False,
                family=T.FAMILY_TREND)
            try:
                plan.validate(ref_price=None)
            except ValueError as e:
                _k = "%s:invalid_price" % CH.KIND
                stats[_k] = stats.get(_k, 0) + 1
                logger.warning("15m回调通道多 计划价位不自洽，丢弃：%s",
                               str(e)[:120])
                continue
            plans.append(plan)
            # 占位到「这一笔的挂单窗结束」为止。用 claim_ts 而不是 now：
            # 重放/回放时行为必须与实盘一致。
            self._chan_pb_busy_until_ts = claim_ts + _busy_span
        stats["%s:产出" % CH.KIND] = len(plans)
        return plans, stats

    # ------------------------------------------------------------ 产出

    def plans(self, params: Optional[P.PendingParams] = None,
              ctx: Optional[P.PlanContext] = None
              ) -> Tuple[List[P.Plan], Dict[str, int]]:
        """产出计划。`require_window=True` 是**硬要求**，见 `detect_all`。

        ★ `kinds` 必须走 `P.ENABLED_KINDS`（唯一来源）。用 `detect_all` 的
          默认值 `KINDS` 等于把已停用的三引线又放回生产 —— 而三引线
          在 758 笔真实样本上均 R 为 -0.515（见 `ENABLED_KINDS` 的注释）。
        """
        ctx = ctx if ctx is not None else self.context()
        plans, stats = P.detect_all(ctx, params, kinds=P.ENABLED_KINDS,
                                    require_window=True, include_mirror=True)
        # ★★ 2026-12-03：已下线的形态必须留一条统计。
        #
        #   它们被从 `ENABLED_KINDS` 里摘掉了，于是 `detect_all` 根本不会
        #   提到它们 —— 而「已下线」「坏了」「没信号」在观测面上又是同形的。
        #   本轮修的就是这类毛病（「区间反包延续」静默了两天）。
        #   这里补一条，策略塔就能显示「已下线」而不是「空转」。
        for _k in P.RETIRED_KINDS:
            stats["%s:已下线" % _k] = 1
        # ---- 15m回调通道多（独立通道形态：不进 detect_all、不过窗口闸）----
        #
        # ★★ 2026-12-14（T265）：**已接线**。此前这里只写了一条
        #   `stats["…:未接线"]=1` 的可见统计 —— 那种状态最坏：开关 True、
        #   代码在跑、而一张单都不产生，并且与「策略没信号」在观测面上同形。
        #
        # ★ 为什么是**追加**而不是塞进 `detect_all`：
        #   ① 它没有 `PATTERN_SPEC` / `DETECTORS` 条目，进去第一行就
        #      KeyError（T261 实测：整条计划源停产，四条既有形态全部哑火）；
        #   ② 它是**独立一套**入场/止损/出场，入场定义在 15m 通道上，而
        #      `detect_all` 的循环里 `apply_range_target(plan, ctx.book)` 会把
        #      target 覆盖成区间线价 —— 这条线的 target 必须是 0（无固定止盈）。
        # ★ 开关只在 `_chan_pb_plans()` 里查（`standalone_enabled()` 双闸：
        #   白名单 + CHAN_PB_ENABLED）。这里不再判一次布尔：同一事实两个来源，
        #   改一处忘一处不会报错，只会让「关掉了却还在出单」永远查不出来。
        # ★ try 兜住：一条新形态的异常不许把整条计划源打掉（那会让四条既有
        #   形态一起停产）。失败必须留计数 —— 静默吞异常等于没接线。
        try:
            _cp_plans, _cp_stats = self._chan_pb_plans(ctx)
        except Exception as _cp_e:
            logger.warning(
                "15m回调通道多 产单异常，本轮跳过（其余形态不受影响）：%s",
                str(_cp_e)[:160])
            _cp_plans = []
            _cp_stats = {"%s:produce_failed" % P.KIND_CHAN_PB: 1}
        plans.extend(_cp_plans)
        for _cp_k, _cp_v in _cp_stats.items():
            stats[_cp_k] = stats.get(_cp_k, 0) + _cp_v
        # ---- 熊市1h反弹ema200做空（独立通道，追加分支；只在 1h 收盘那一根判）----
        try:
            _bs_plans, _bs_stats = self._bear_1h_short_plans(ctx)
        except Exception as _bs_e:
            logger.warning(
                "%s 产单异常，本轮跳过（其余形态不受影响）：%s",
                P.KIND_BEAR_1H_SHORT, str(_bs_e)[:160])
            _bs_plans = []
            _bs_stats = {"%s:produce_failed" % P.KIND_BEAR_1H_SHORT: 1}
        plans.extend(_bs_plans)
        for _bs_k, _bs_v in _bs_stats.items():
            stats[_bs_k] = stats.get(_bs_k, 0) + _bs_v
        # ---- 15m反包K（单档限价，**不进窗口闸**）----
        #
        # ★ 为什么是「追加」而不是「加进 detect_all」：
        #   `detect_all` 里三条形态都强制过开仓窗口闸，而反包是**无背景**的
        #   价格形态（它自带 G3 regime 闸，不靠开仓窗口）。塞进去要么放开
        #   窗口闸（会让原有三条形态的计划数暴涨，正是历史上踩过的坑），
        #   要么到处写 `if kind == ...` 分支。
        #
        #   ★★ 还有一条更硬的理由：`detect_all` 的循环里有
        #   `apply_range_target(plan, ctx.book)`，它会把 target 覆盖成区间线
        #   价位。而反包的止盈基数是**振幅**（`target = 入场 + 0.6 × 振幅`），
        #   一旦进了那个循环就会被静默改掉 —— 不报错，只是止盈基准换了。
        #   这正是本项目反复吃亏的「同一事实两个来源」。
        #
        # ★ 单档（2026-11-26 改成单档，原三档 0%/50%/30% 已废除：
        #   实测毛值已经 −0.131/−0.234R，分档只是在放大亏损）。
        #   `RISK_SCALE = 1.0` → 每笔吃满风险预算，不需要按档摊。
        #
        # ★ 为什么必须传 params：档位定价要用 `tick_size` 算「最低点 - 1tick」，
        #   缺省会落回 0.1 的兜底值 —— 对 BTC 恰好对，对别的品种就错。
        #   兜底值存在只是为了不抛异常，不是可以省略的理由。
        from . import engulf as E
        # ★ 2026-11-28 用户要求打开反包做空：`direction=None` 表示两向都跑。
        #   关回去只需把 `P.ENGULF_SHORT_ENABLED` 置 False（唯一来源）。
        _dir = None if getattr(P, "ENGULF_SHORT_ENABLED", False) else "UP"
        eplans, estats = E.detect(ctx, params, direction=_dir)
        plans.extend(eplans)
        for k, v in estats.items():
            stats[k] = stats.get(k, 0) + v

        # ---- 1h 跌破/突破左侧未破位 + ema20 反抽不过 + 回撤挂单 ----
        #
        # ★★ 2026-12-08 用户要求上线（原话「我那个1h的策略也可以上线」）。
        #    这套策略此前只在回测/诊断工具里被 import，生产从未接线 ——
        #    是唯一一条「写好了、测过、没上线」的策略。
        #
        # ★ 与上面 engulf 同理，用**追加**而不是塞进 `detect_all`：
        #   它不进开仓窗口闸（自带判据），而且它工作在 **1h 空间**，
        #   与 detect_all 的 5m/15m 形态不是同一套 K 线。
        plans.extend(self._break_support_plans(stats))

        # ---- 数据质量闸的**可见性** ----
        # 闸门本身在 `PlanContext.h1_prev2_amp()` 里（拒收未对账的 1h 振幅），
        # 那里只能让形态返回 None，形态自己不会喊。这里补一次告警：
        # 否则"1h 没验证过 → 三引线不出计划"在线上和"这几天没形态"
        # 长得一模一样 —— 沉默的失效比报错危险得多。
        # 按 1h 节流：一个坏小时只喊一次，不刷屏。
        # ★ stats 的键是 `形态名:原因`（detect_all 里 `"%s:%s" % (label, why)`），
        #   所以必须按后缀数，不能 `stats.get("h1_unverified")` —— 那样恒为 0，
        #   告警永远不会响，闸门就变成静默失效（本仓库栽过好几次的那个坑）。
        _bad = sum(int(v) for k, v in stats.items()
                   if str(k).endswith(":h1_unverified"))
        if _bad:
            _now = int(time.time())
            if _now - int(getattr(self, "_h1_warn_ts", 0) or 0) >= 3600:
                self._h1_warn_ts = _now
                logger.warning(
                    "1h 数据未对账：本根 %d 个形态因 h1_prev2_amp 被拒"
                    "（stops/targets 依赖它的振幅）。跑 tools/rebuild_range_1h.py "
                    "把 bars_1h 刷成交易所官方值；在此之前三引线不出计划。", _bad)
        return plans, stats

    @staticmethod
    def plan_key(plan: P.Plan) -> str:
        """计划的稳定身份 —— 去重/幂等靠它。

        ★ `Plan` 上**没有** `plan_id` 字段，所以键必须由内容构造。
          用 `(kind, direction, order_price, bar_ts)`：
          同一形态、同一方向、同一挂单价、同一根 K = 同一条计划。
          不要用 `bar_index` —— 它属于某条序列的下标，序列一改就漂。
        """
        return "%s|%s|%s|%.4f" % (plan.kind, plan.direction,
                                  int(plan.effective_claim_ts),
                                  float(plan.order_price))

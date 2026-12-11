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

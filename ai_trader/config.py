"""配置加载：YAML + 环境变量覆盖。"""
from __future__ import annotations

import logging
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import List

import yaml

from .trading.policy import (SURGE_AMPLITUDE_PTS, SURGE_AMPLITUDE_PTS_MANUAL,
                             SURPRISE_PTS)
# ★★ 仓位口径三个数字的**唯一真源**（2026-12-14 用户裁决）。
#   别处不许再写这三个数：本文件也只引用，不写字面量。
from .trading.constants import (DEFAULT_CAPITAL_U, DEFAULT_MAX_LEVERAGE,
                                DEFAULT_RISK_PCT)

logger = logging.getLogger(__name__)

ROOT = Path(__file__).resolve().parent.parent


@dataclass
class MarketCfg:
    symbol: str = "BTCUSDT"
    # 曾经这里有个 tick_bucket_ms=3000，从没被读过——3 秒桶是结构不变量，
    # 由下面的 INTERVALS_MS 和 market/agg.py 的断言决定（"3s 必须是原子周期"）。
    # 留一个改不动的旋钮比没有旋钮更糟：它让人以为自己控制着什么。
    ws_url: str = "wss://fstream.binance.com/ws"
    fapi_base: str = "https://fapi.binance.com"
    rest_poll_ms: int = 3000
    tick_mode: str = "auto"         # auto | ws | rest（auto = WS 有数据走 WS，否则走 REST 逐笔）
    enable_ws: bool = True
    enable_rest_fallback: bool = True
    rest_tick_bootstrap: int = 300  # 冷启动时回补的逐笔条数
    ws_stale_ms: int = 10000        # WS 超过这么久没消息 -> 判定降级
    # 逐笔流名：aggTrade（聚合成交）或 trade（逐笔成交）。
    # 2026-11-02 实测：本环境下永续 @aggTrade 连得上但一条不推
    # （45 秒 0 条；同一时刻 @trade 45 秒 195 条），所以线上用 trade。
    # 两种事件的字段兼容（p/q/T/m），ws.py 都接受。
    ws_stream: str = "aggTrade"
    http_proxy: str = ""            # 生产留空；本机经 clash 填 http://127.0.0.1:4780


#: ★ 惊喜K线阈值的字面量（点）。只能定义在这一处，其他地方引用它。
#:
#: ★ 2026-11-30（INV-2 口径单一载体）：真正的定义搬到了
#:   `ai_trader/trading/policy.py`，这里只是**别名**。
#:   理由：这两个值都是「用户裁决的口径」，而口径必须只有一份定义 ——
#:   以前 500/600 在本文件、`position_guard`、`engine` 各有副本，
#:   改一处不改另一处就出现「配置写了 600、实际按 500 判」的静默分歧。
#:   保留别名是为了不打断既有的 `from ai_trader.config import DEFAULT_*` 调用方。
DEFAULT_SURPRISE_PTS = SURPRISE_PTS
#: 5m 单根顺向**振幅**止盈阈值（点）。用户 2026-11-30 定 600，
#: 语义见 `TradingCfg.surge_amplitude_pts` 的注释（与 surprise_pts 不同判据）。
DEFAULT_SURGE_AMPLITUDE_PTS = SURGE_AMPLITUDE_PTS
#: 人工仓专用（用户 2026-12-09 裁决：人工单 900，系统单不变）。
DEFAULT_SURGE_AMPLITUDE_PTS_MANUAL = SURGE_AMPLITUDE_PTS_MANUAL


@dataclass
class StoreCfg:
    path: str = str(ROOT / "data" / "market.db")
    tick_retention_hours: int = 168


@dataclass
class WebCfg:
    host: str = "0.0.0.0"
    port: int = 8090
    auth_token: str = ""


@dataclass
class TradingCfg:
    mode: str = "paper"              # paper | live
    symbol: str = "BTCUSDT"
    # ★★ C4（2026-12-08 审计）：上面这段注释曾经写「本金固定 50U、单笔风险
    #   risk_pct 5% = 2.5U」，与**生产实际**差了 3 倍风险、2 倍本金。
    #   它不会报错，只会让后来读代码的人按错的数量级推预算 ——
    #   审计时确实有人据此得出「实际风险是预算 8 倍」的错误结论。
    #
    # ★★ 2026-12-14 用户裁决：这几个数**只在一个地方定义** ——
    #   `ai_trader/trading/constants.py`。本文件只引用常量，**不许写字面量**。
    #   改动前 config / settings.DEFAULTS / sizing.SizingConfig 各写一份，
    #   改一处不改另一处就是「页面显示 A、实际按 B 下单」，而且不报错。
    #   历史：本金 100 -> 50（2026-11-17「开仓机会少」）-> 100（本次裁决）。
    #   注意 `min_notional = 50.0`：小本金 + 紧止损下名义容易触到最小下单量，
    #   这是真实的约束，不由本金默认值决定。
    paper_balance: float = DEFAULT_CAPITAL_U
    # 单笔风险 = 本金 × risk_pct。**risk_pct 是百分比，不是 U** ——
    #   用户 2026-12-14 原话「单笔风险金额不是 20U 而是 20%」。
    #   100U 本金时 20% 与 20U 数字相同，所以以前混着写没人发现；
    #   本金变成 300U 就差 3 倍。
    #
    # ★ 风险值**只有一个来源**：`sizing.risk_pct`（DB/配置页，缺省取上面的
    #   常量）。代码不读任何环境变量覆盖它。
    #   旧注释在这里写着「生产用 AI_RISK 环境变量覆盖（当前 15%）」——
    #   那个变量**从来没有一行代码读过**，是一条骗人的注释。2026-12-14 已删除，
    #   并加了守门测试禁止它以任何形式回到 `ai_trader/`（见
    #   `tests/test_sizing_single_source_1214.py`）。
    #   唯一还从 env 读的值是 `AI_PAPER_BALANCE`（见 `load()`），
    #   而且它只做「首次播种」的初始值，之后库是唯一权威。
    #   历史：35（3 条命）-> 5（2026-11）-> 20（本次）。
    risk_pct: float = DEFAULT_RISK_PCT
    #: ★★ 15m反包K **专属**的单笔风险%（0 = 未设置 → 沿用上面的 `risk_pct`）。
    #:
    #:   为什么要单独的字段：`risk_pct` 是所有挂单形态共用的。反包K 按用户
    #:   2026-11-26 裁决要 20U 风险（本金 100U 时 = 20%），而三引线/倒V/
    #:   EMA 拒绝 仍在 8.0 上实盘跑。共用一个键就必然互相改 —— 实测把共用键
    #:   抬到 20% 会让老形态在 0.5% 止损带仓位放大 1.90 倍、0.3% 带变拒单。
    #:
    #:   由 `SettingsStore.apply_to()` 从库里写进来（键
    #:   `sizing.risk_pct_engulf`），所以可以在库里改、无需重启。
    risk_pct_engulf: float = 0.0
    # 杠杆**硬上限**（用户 2026-12-14 裁决 100X）。实际杠杆仍是「结果」：
    # 挂单链路由 `sizing.resolve_leverage()` 按止损距离逐笔推导
    # （min(本上限, 1/(2.5 × 止损% + 维持保证金率))），这里只做报单上限。
    #
    # ★ 旧注释「22x 下爆仓距离 = 1/22 - 0.5% = 4.045%；止损上限 1.618%」在
    #   100X 下已经失效（4.045% -> 0.500%，1.618% -> 0.200%），直接删掉：
    #   失效的口径注释会被下一个人当成真值去推预算。
    # ★ 所以 `derive()` 用本字段算出的「止损距离上限」只是配置页的**展示**；
    #   引擎逐笔传给 `plan_position()` 的是推导出的**实际杠杆**
    #   （见 `engine._pending_size`），不是本字段。
    max_leverage: float = DEFAULT_MAX_LEVERAGE
    daily_loss_pct: float = 50.0
    #: ★★ 2026-12-14 用户裁决：「最小止损这个参数从全系统删除！！！！」
    #:   这里曾经有一个「最小止损距离 = 0.8%」的字段，连同
    #:   `multipin` / `multipin_plan` / `chan_pb_long` 的同类字段一起删掉了。
    #:   它不是被改成 0，而是**这个概念不存在**：止损只由结构决定（波动多大
    #:   就多宽），杠杆 = 单笔风险 ÷ 止损距离逐笔算出。留一个「最小止损」的
    #:   旋钮，等于允许它再次把结构止损顶平、让杠杆退化成常数。
    #:   守门测试：`tests/test_sizing_single_source_1214.py` 扫 `ai_trader/`
    #:   全树，那个字段名必须 0 命中（扫描断言就在该文件里）。
    max_stop_pct: float = 3.0
    stop_buffer_pct: float = 0.05
    #: ★★ 同向多单限制（2026-12-09 用户裁决「策略参数：要限制同向多单」）。
    #:
    #:   事故形状：同一波里两根不同的 15m K 各出一个空单计划，限价 47585.6 与
    #:   47528.6（相差 57 点），各 0.02 —— 等于对**同一个观点下了两次注**，
    #:   合起来 0.04。用户原话：「两单0.02BTC的空限价单，价格相差在100以内」。
    #:
    #:   这不是去重失效：`pending_plan` 去重合并的是**同一根 bar** 上的重复
    #:   计划，那两条分属 1796796900000 / 1796764800000，是两个合法独立信号。
    #:   所以要拦的是「同向累积暴露」，不是「重复」。
    #:
    #: `max_same_dir_live`：同向允许同时存活几张挂单（0 = 用引擎内置缺省 2）。
    #: `same_dir_min_gap_pts`：与某张同向活单的限价相差不到这个点数，就视为
    #:   同一笔、只保留先挂出去的那张（0 = 用内置缺省 100 点）。
    #:
    #: 两个都能在库里改、无需改代码（见 `SettingsStore.apply_to()`）。
    max_same_dir_live: int = 2
    same_dir_min_gap_pts: float = 100.0
    rr_target: float = 1.6           # 赔率必须 >1：手续费按名义收，赔率<1 时胜率再高也填不平
    # 费率必须分市场：币安现货 taker 是 0.10%，永续 VIP0 约 0.04-0.05%。
    #
    # 以前只有一个 taker_fee=0.0005（永续的费率），而线上跑的是现货：
    #   纸面每笔按 0.05% 收，现实收 0.10% —— 少收一半。
    # 后果不是"数字差一点"，是【纸面样本和回测说的不是同一件事】：
    #   所有测试和 tools/replay_engine 都显式设 0.001，
    #   回测也按 0.001 算，只有线上纸面在用 0.0005。
    # 而成本敏感性实测：每边 0.05% -> 累计 +1298%，0.10% -> +1032%，
    # 差 266 个百分点——正好是这两种费率的距离。
    #
    # 所以费率不再是一个数，而是一个市场一个数，用 taker_fee_for() 取。
    taker_fee: float = 0.0005        # 永续（perp）
    spot_taker_fee: float = 0.0010   # 现货：币安 BNB 未抵扣的 taker 费率
    # ★ 2026-11-17：挂单能力上线后，**maker 与 taker 必须分开**。
    #
    #   「提前挂单」的赢的一路走的就是限价单成交 = maker（0.02%），
    #   而止损是触发式市价单 = taker（0.05%）。以前只有一个 taker，
    #   等于把赢的那一路按 2.5 倍费率收费 —— 成本模型会算出偏悲观的结果，
    #   而 `PricePlan` 的成本字段是按 0.02%/0.05% 建的，两边必须一致。
    #
    #   现货 VIP0 的 maker 与 taker 同价（0.10%），所以这里给两个不同的默认值。
    maker_fee: float = 0.0002        # 永续（perp）maker
    spot_maker_fee: float = 0.0010   # 现货 maker
    slippage_bps: float = 1.0

    def fee_maker_for(self, is_spot: bool) -> float:
        """按市场取 maker 费率（挂单成交）。"""
        return self.spot_maker_fee if is_spot else self.maker_fee

    def taker_fee_for(self, is_spot: bool) -> float:
        """按市场取 taker 费率。现货和永续差一倍，不能混用。

        注意：实盘成交回报里带了真实 commission 时，以交易所给的为准；
        这个函数只用于【估算】（纸面撮合、缺回报时的兜底、成本闸门）。
        """
        return self.spot_taker_fee if is_spot else self.taker_fee
    api_key: str = ""                # 实盘凭证，只从环境变量读，不落配置文件
    api_secret: str = ""
    #: ★ 2026-11-17 用户裁决：**只做合约（永续），现货路径从代码上断开**。
    #:
    #: 原话：「我们是合约账户做交易，我不想看到现货相关的东西影响到我们了！」
    #:
    #: 为什么不是「把默认值改成 perp」就完事：`spot` 不只影响「用哪个执行器」，
    #: 它通过 `engine._is_spot()` 改了 **7 处交易语义** ——
    #: `_qty_step`（0.00001 vs 0.001，差 100 倍）、`_fee_buffer`（0.3% vs 0.1%）、
    #: `_min_notional`（5U vs 55U）、`_plan_leverage`（锁死 1.0）、
    #: 资金不足提示、`dust` 清理。留着这个值，任何一处漏改都会静默按现货记账。
    #:
    #: 所以：**白名单里只剩 perp**（见 `load()` 的 `_pick`），填 spot 直接拒绝启动。
    #: 这与「拼错策略名拒绝启动」是同一条纪律：配错不能被静默当成另一个市场来跑。
    #:
    #: 历史沿革（保留，别再拿它当借口切回现货）：
    #: 最初走现货是因为只做多策略的资金费长期正费率（多头付钱）年化 11.6%，
    #: 实测六年现货 1x 卡玛 0.61 优于永续 1.5x 的 0.43。那条结论的前提是
    #: 「只做多」+ 「1x」+ 「4h 趋势」。现在的 pending 策略**多空都做**，
    #: 现货根本不能做空（11 条计划里约一半是 DOWN），前提不成立了。
    #: ★ 挂单策略的「只出计划不挂单」开关。**默认 True**。
    #:
    #: 2026-11-17 用户裁决（上生产的步奏）：
    #:   「先「只出计划不挂单」跑一轮，确认后开真单」
    #:
    #: 为什么默认必须是 True：这个开关的两侧代价完全不对称。
    #:   默认 False（直接真单）而忘了配 -> 没验证过的策略直接下真钱；
    #:   默认 True 而忘了配 -> 只是没下单，看板上会显示 dry-run。
    #: 要开真单必须显式写 `AI_PENDING_DRY_RUN=0` —— “要不要下真单”这种事
    #: 不该靠“没配”来决定。
    pending_dry_run: bool = True
    exec_market: str = "perp"
    cost_multiple: float = 3.0
    # ---- 策略选择 ----
    # scalp = 3s 微型动量（已被回测证伪：扣成本后负期望，仅保留作对照）
    # trend = 4h SMA 只做多趋势跟随（6 年样本外验证：+666%/回撤 30-47%）
    # 默认值必须是安全的那一边。scalp 是回测里已被否决的负期望策略
    # （胜率低且成本吃掉全部边际），把它当默认意味着：
    # 任何没显式配置策略的环境（手动脚本、新机器、漏了 env 文件）
    # 都会静默跑一个已知亏钱的策略，而且不会报错。
    # 这已经坑过一次：日志里同时存在 scalp 和 trend 的记录，
    # 原因是手动执行读不到 systemd 的 EnvironmentFile。
    strategy: str = "trend"
    sma_lookback: int = 200          # 4h SMA 周期
    # 现货 1x。加杠杆在永续上是负收益：资金费按名义线性收（年化 11.6%），
    # 杠杆等比例放大它，实测六年卡玛 1x=0.61 反而高于 1.5x=0.43、2x=0.40。
    trend_leverage: float = 1.0
    trend_stop_pct: float = 25.0     # 熔断止损：只有极端情况才用（正常靠 SMA 交叉平仓）
    trend_min_notional: float = 55.0 # 币安合约最小名义，留 10% 余量
    # ---- 唐奇安通道（AI_STRATEGY=donchian）----
    # 回测依据见 donchian.py 的模块 docstring。默认值必须是实测最优的那一组，
    # 不能是"也还行"的邻居：(150/75) 每笔 +2.42%、复利 +978%，
    # (100/50) 只有 +0.87%、复利腰斩且滚动窗 5/7。
    donchian_entry: int = 150
    donchian_exit: int = 75
    # 主周期 1h。5m/15m 上同类策略扣成本后全负，4h 上笔数太少——
    # 这个值不是随口挑的，换算成别的周期等于换了一个没验证过的策略。
    donchian_interval_ms: int = 3600000
    # 做空 / 硬停损 / 持仓上限三项都【刻意不做】，而且【刻意不留配置开关】。
    # 理由写在 donchian.py 模块 docstring，数据是：
    #   双向   笔数 x2、每笔腰斩、回撤 28.4% -> 51.4%
    #   2ATR  笔数 128->189、每笔 2.42%->1.39%、100U 终值 689->559
    #   240h  每笔 2.42%->1.68%
    # 不留开关不是偷懒：一个从没被读取的配置项会让运维以为"这个能调"，
    # 而实际调了没效果——tests/test_no_dead_config.py 就是钉这条的。
    # 滞回带半宽（%）。0 = 现行规则：收盘 > SMA 就进、收盘 < SMA 就出。
    # >0 时：收盘 > SMA*(1+h) 才进、收盘 < SMA*(1-h) 才出。
    #
    # 为什么要有：一次往返手续费 0.2%（现货 taker 实测 0.100%/边）。
    # 收盘只比均线高 0.03% 的那种交叉，赚的钱大概率不够付手续费，
    # 却照样触发一次完整往返。这不是"更保守"，是让信号门槛长得像成本。
    #
    # 实测（服务器 6.84 年，h=0.2%）：笔数 213->147，净 CAGR 41.70%->45.06%，
    # 最大回撤 47.8%->46.1%，毛收益只动 +0.62pp（说明没改逻辑、只少做了擦边单）。
    # 按项目自己的时代尺子：三个时代全部"收益与回撤同时改善"（3/3），
    # 而当年被否决的"连续 N 根确认"是 0/3。
    # 默认值必须是被采纳的那一侧——这条规矩上面 strategy 已经立过了，
    # 而这里以前写着 0.0，正好是实测更差的那档。后果：
    # 任何没配 AI_TREND_HYST 的环境（新机器、重建 env、手动脚本）
    # 都会静默跑 h=0，CAGR 少 3.36pp、手续费多 21.7%，且没有任何提示。
    # 标定值单点放在 wait_stats.CALIBRATED_HYST_PCT，由
    # tests/test_deploy_env_completeness.py 保证两边不分叉。
    trend_hysteresis_pct: float = 0.2

    max_consecutive_losses: int = 3
    cooldown_min: int = 30
    qty_step: float = 0.001
    min_notional: float = 50.0
    #: ★★ 惊喜K线阈值（点）：单根 5m **顺向**幅度到了就立即止盈。
    #:
    #: 2026-11-17 用户原话：
    #:   「任何一根 5m 的持仓顺向涨跌幅达到 500U，都要立即止盈，
    #:     因为很难得！我们不是长线，遇到这种惊喜K线必须走」
    #:   「500 会调整的，放在 web 配置里面，我经常看到的就是 500，700，1200
    #:    这种 5m 的大K线！」
    #:
    #: ★ 为什么是「点」不是「U」：仓位是 100U 本金 + 按风险反推的 qty，
    #:   同一个百分比在不同仓位上折出来的 U 完全不同；
    #:   用点数做判据，策略才不会随仓位漂移。
    #:
    #: ★★ 这里是**唯一的字面量**。`pending_plan.PendingParams` 引用它，
    #:   Web 配置的 `strategy.surprise_pts` 库里没值时也落回它。
    #:   两处各写一个 500 是这个项目反复出事的那类错（同一事实两个来源）：
    #:   改了一处、另一处还在按旧值跑，而且不报错。
    surprise_pts: float = DEFAULT_SURPRISE_PTS
    #: ★★ 5m 单根**顺向振幅**止盈阈值（点）：形成过程中碰到就平，不等收盘。
    #:
    #: 2026-11-30 用户原话：
    #:   「5m 单根上涨或下跌振幅600点，要接到所有持仓，不管是人工还是系统单。
    #:     我不是说收盘600，是单根振幅到了这个数，可能会收针的，但是一到
    #:     600点就平仓没毛病，别等收盘了又错过了！所以是在 5m 形成过程中
    #:     做止盈决策，不是等收盘！」
    #:
    #: ★ 与上面 `surprise_pts` 的分工（两个不同的判据，别合并）：
    #:   · `surprise_pts`   —— 收盘价 vs 开盘价，收盘后给挂单状态机判的，
    #:     成交也按收盘价，口径保守（见 `thesis._surprise_hit`）。
    #:   · `surge_amplitude_pts` —— 形成中那根 5m 的极值，盘中只要碰到就平，
    #:     用来抢「会收针」的那一段（见 `position_guard.amplitude_tp`）。
    #:   同一根 K 线在两条链上有两个判据是**故意的**，不是"同一事实两个来源"：
    #:   它们判的不是同一件事（收盘确认 vs 盘中抢跑）。
    surge_amplitude_pts: float = DEFAULT_SURGE_AMPLITUDE_PTS
    #: ★★ 人工仓（接管仓）专用的 5m 单根振幅止盈门槛（点）。
    #:
    #:   用户 2026-12-09 裁决：「人工仓止盈门槛改成1100点，系统原先700改600点！」
    #:
    #:   系统仓用上面的 `surge_amplitude_pts`（600），人工仓用这个（900）。
    #:   解析入口是 `policy.surge_amplitude_pts_manual()` —— 别在调用点自己
    #:   getattr，那会绕开「绝不返回 0/None」的保证。
    surge_amplitude_pts_manual: float = DEFAULT_SURGE_AMPLITUDE_PTS_MANUAL
    max_hold_bars: int = 600          # 仅在没有 σ 数据时的兜底
    max_hold_hours: float = 24.0      # 持仓硬上限（小时），远超则强平
    reach_min_bars: int = 60          # 可达性门：目标至少要能在这个根数内被行情够到         # 3s 桶数 = 30 分钟
    breakout_vol_z: float = 1.0
    micro_move_pct: float = 0.05      # （保留）绝对位移下限
    micro_vol_x: float = 0.9          # 近 6 根量能相对基准倍数
    micro_sigma: float = 3.0          # 位移以自身 σ 为单位：3σ 才算异动
    stop_sigma_mult: float = 4.0      # 止损至少放在 4σ 之外
    fakeout_pierce_pct: float = 0.03
    min_atr_pct: float = 0.0005
    max_atr_pct: float = 0.35
    trail_after_r: float = 1.5
    breakeven_r: float = 1.0
    account_mmr: float = 0.004       # 维持保证金率（首档）
    # 这里曾有个 initial_leverage=150，scalp 时代的遗留，从没被读过。
    # 趋势策略实际用的是 trend_leverage（现货 1x）。删掉它是为了避免
    # 有人把"150 倍账户侧杠杆"当成生效中的设置。


@dataclass
class AppCfg:
    env: str = "dev"
    log_level: str = "INFO"
    market: MarketCfg = field(default_factory=MarketCfg)
    store: StoreCfg = field(default_factory=StoreCfg)
    web: WebCfg = field(default_factory=WebCfg)
    trading: TradingCfg = field(default_factory=TradingCfg)


def _apply(obj, data) -> None:
    for k, v in (data or {}).items():
        if not hasattr(obj, k):
            continue
        cur = getattr(obj, k)
        if hasattr(cur, "__dataclass_fields__") and isinstance(v, dict):
            _apply(cur, v)
        else:
            setattr(obj, k, v)


def _pick(env: str, default: str, allowed=()) -> str:
    """读一个【枚举型】环境变量，并在拼错时大声失败。

    为什么需要（第 100 轮）：
      以前是 os.environ.get(env, default)。这行有个隐蔽后果：
      环境变量一旦被设成【拼错】或【空字符串】，default 根本不生效，
      而错值会一路流进业务逻辑，走另一条分支，且不报错。

      实测过三种真实事故：
        AI_STRATEGY=''      -> 掉进 scalp 分支（回测已证伪的负期望策略）
        AI_STRATEGY='Trand' -> 同上
        AI_EXEC_MARKET='Spot' -> main.py:73 判 'spot' 失败，去建【永续】执行器，
                                而永续在 100U 上 1x 根本开不出仓（见 DECISION_MARKET）

      三种都是「服务活着、日志干净、策略错了」。所以这里把它变成启动即失败。

    规则：
      - 空/全空白 -> 用默认值（env 文件里写 `AI_STRATEGY=` 这种事真的会发生），
        默认值必须是安全的那一边；
      - 大小写、首尾空白 -> 自动归一（' Trend ' 当作 'trend'）；
      - 其余不认识的值 -> ValueError，宁可起不来也不要跑错策略。
    """
    raw = os.environ.get(env)
    if raw is None:
        val = default
    else:
        val = str(raw).strip().lower()
        if not val:
            logger.warning("%s 是空字符串，按默认值 %r 运行", env, default)
            val = default
        elif allowed and val not in allowed:
            raise ValueError(
                "%s=%r 不是合法取值（只接受 %s）。"
                "拼错会被静默当成另一条策略/另一个市场来跑，所以这里直接拒绝启动。"
                % (env, raw, "/".join(allowed)))
    return val


def load(path: str = "") -> AppCfg:
    cfg = AppCfg()
    p = Path(path) if path else (ROOT / "config" / "config.yaml")
    if p.exists():
        with open(p, "r", encoding="utf-8") as f:
            _apply(cfg, yaml.safe_load(f) or {})
    if not cfg.store.path:
        cfg.store.path = str(ROOT / "data" / "market.db")
    cfg.market.symbol = os.environ.get("AI_SYMBOL", cfg.market.symbol).upper()
    cfg.market.http_proxy = os.environ.get("AI_HTTP_PROXY", cfg.market.http_proxy)
    cfg.market.ws_stream = os.environ.get("AI_WS_STREAM", cfg.market.ws_stream)
    cfg.store.path = os.environ.get("AI_DB_PATH", cfg.store.path)
    cfg.web.port = int(os.environ.get("AI_WEB_PORT", cfg.web.port))
    cfg.web.auth_token = os.environ.get("AI_WEB_TOKEN", cfg.web.auth_token)
    # ★ A2（2026-12-08 审计）：host 原来**硬编码** "0.0.0.0"，没有任何 env
    #   能改，于是「只在本机调试」这件事在代码层面做不到。现在可覆盖，
    #   默认值保持不变以免破坏既有部署。
    cfg.web.host = os.environ.get("AI_WEB_HOST", cfg.web.host) or cfg.web.host
    cfg.trading.mode = os.environ.get("AI_TRADE_MODE", cfg.trading.mode)
    cfg.trading.paper_balance = float(os.environ.get("AI_PAPER_BALANCE", cfg.trading.paper_balance))
    # donchian 是 2026-11-02 在 7.15 年 1h K 线上唯一通过全部五道关的策略
    # （逐年/滚动/样本外/参数邻域/100U 真实账户）。加进白名单时必须一起加，
    # 否则配了 AI_STRATEGY=donchian 会直接拒绝启动——这是刻意的：
    # 拼错策略名被静默当成另一个策略跑，比启动失败危险得多。
    cfg.trading.strategy = _pick("AI_STRATEGY", cfg.trading.strategy,
                                  ("trend", "scalp", "donchian", "pending"))
    cfg.trading.donchian_entry = int(
        os.environ.get("AI_DONCHIAN_ENTRY", cfg.trading.donchian_entry))
    cfg.trading.donchian_exit = int(
        os.environ.get("AI_DONCHIAN_EXIT", cfg.trading.donchian_exit))
    cfg.trading.api_key = os.environ.get("AI_API_KEY", cfg.trading.api_key)
    cfg.trading.api_secret = os.environ.get("AI_API_SECRET", cfg.trading.api_secret)
    #: ★ 只接受 perp：现货不能做空，而 pending 策略约一半计划是 DOWN。
    #: 填 "spot" 会被 `_pick` 直接拒绝启动（不是警告、不是回退）。
    cfg.trading.exec_market = _pick("AI_EXEC_MARKET", cfg.trading.exec_market,
                                    ("perp",))
    cfg.trading.trend_hysteresis_pct = float(
        os.environ.get("AI_TREND_HYST", cfg.trading.trend_hysteresis_pct))
    # ★ 「只出计划不挂单」开关。只有显式的真值才关闭 dry-run ——
    #   拼错（`AI_PENDING_DRY_RUN=ture`）会落回 True，也就是**更安全**的那一侧。
    #   这与 `_pick` 的纪律一致：不确定的时候不冒险。
    _dry = str(os.environ.get("AI_PENDING_DRY_RUN", "") or "").strip().lower()
    if _dry:
        cfg.trading.pending_dry_run = _dry not in ("0", "false", "no", "off")
    cfg.trading.surprise_pts = float(
        os.environ.get("AI_SURPRISE_PTS", cfg.trading.surprise_pts))
    cfg.log_level = os.environ.get("AI_LOG_LEVEL", cfg.log_level)
    Path(cfg.store.path).parent.mkdir(parents=True, exist_ok=True)
    return cfg


# 1h 加在 4h 之前：唐奇安策略的主周期是 1h（2026-11-02 五道关验证通过）。
# 加它的直接后果是本地聚合器多维护一个桶，看板 /api/bars?interval=1h 也能查。
# ★ 3s 仍是原子周期，只是列表变长——agg.py 的断言管的就是"3s 必须排第一"。
#
# 5m（300000）在 2026-11-09 由用户确认加入。加它是为了让 5m 成为**原生周期**：
# 从 3s 桶聚合出来，落进生产 market.db，K 线演化层就能跟着实时长，
# 不必再靠离线重建整周期。放在 180000 之后保持单调递增。
# ⚠ 顺序有意义：列表必须严格递增，agg 按它建桶；3000 必须留在第一个。
INTERVALS_MS: List[int] = [3000, 15000, 60000, 180000, 300000, 900000,
                           3600000, 14400000]
INTERVAL_NAMES = {3000: "3s", 15000: "15s", 60000: "1m", 180000: "3m",
                  300000: "5m", 900000: "15m", 3600000: "1h",
                  14400000: "4h"}

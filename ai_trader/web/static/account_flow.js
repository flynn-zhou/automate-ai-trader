/* 账户流场 · 决策流三块（2026-12-03 第二次布局改造）

 * 数据来源只有一个：`/api/trade/decisions`。
 *   · signal + reason → 哪条策略产生的这个决策（策略塔的分组键）
 *   · action    → 决策结果（pending / pending_blocked / skip ...）
 *   · reason    → 人话解释（总线上的文字）
 *   · gates     → 被哪道闸拦下（总线的红点 + 拒绝原因）
 *   · risk      → 定仓过程（演算面板的**唯一**数据源）
 *
 * ★ 四条纪律：
 *   1. 前端**不重算**任何定仓数字。`risk` 里有什么就画什么，没有就写「暂无数据」。
 *   2. **空转必须可见**：8 条通道永远是固定 8 格。没决策时它显示空转 + 呼吸
 *      微光——那是「系统在运行但这条策略没出信号」，不是「界面坏了」。
 *   3. 被闸拦下 ≠ 策略失效。两者不同颜色。
 *   4. 令牌键是 `ai_token`（BOOT 值在 `#acct-root[data-token]`），
 *      不是自造的键 —— 写错就是 401，而页面只会静默空着。
 *
 * ★★ 2026-12-03 第二次改版（用户：「信号总线可以是聊天室的形式往上翻吗，
 *    老的记录要往上翻才能看到之类的，策略塔现在是平铺列表，太常规了」）：
 *
 *    · 策略塔：平铺 6 列表格 → **横向脉动导轨**（8 格 + 活跃火花线 + 状态球）
 *    · 信号总线：固定 24 条列表 → **聊天室流**（最新在底部，往上滚看历史）
 *    · 定仓演算：常驻卡片 → **可折叠横条**（低频数据，默认收一行）
 *
 *    聊天流的三条硬要求（都是聊天软件里被验证过的行为）：
 *      a. 默认贴底（最新可见）；
 *      b. 用户滚上去看历史时**绝不**把他拽回底部；
 *      c. 有新消息时用"N 条新消息"药丸提示，点了才回去。
 *    没有 c 就只能在"永远拽回底部"和"新消息看不见"之间二选一。
 */
(function () {
  "use strict";

  var REFRESH_MS = 5000;

  /* 通道的**固定清单**。顺序即塔的层序。
   * match 用「包含匹配」：形态名可能出现在 signal 或 reason 里。 */
  /* ★★ 这条清单必须等于**生产中真实存在的 strategy kind 数**，不多不少。
   *   （2026-12-03 时是 8 条；之后每一轮上线策略都在这里加格，
   *    现在 12 条 —— 数一条写死一条，别信这行注释里的数字，
   *    以数组长度为准；标题里的「N 通道」也是现算的。）
   *
   *   上一版第 8 条写的是「镜像（三个反向）」—— 那是我凭空造的：
   *   镜像版就是「上涨三引线 / 上涨逆向倒V / 上涨中继EMA」本身，
   *   它们已经是独立通道了。多出来那一条**永远命中 0 条**，
   *   于是塔上平白多一格「空转」，看起来像有个策略死了。
   *
   *   另外上一版把 EMA 写成一条 `match:"EMA"`，会把上涨/下跌两条
   *   混成一格 —— 而它们的期望值差得很远（基准 +0.010R / 镜像 −0.121R），
   *   混在一起看就把问题掩盖了。必须分开。
   *
   *   匹配串注意：「区间突破失败·反包延续」含「反包延续」，
   *   「15m反包K」含「反包K」，两者互不含对方的串，不会串味。
   */
  /* ★ `match` 用于分组决策流（`signal`/`reason` 里含这个串）；
   *   `scan`  用于分组**扫描统计**（`/api/trade/scan_stats` 的键前缀）。
   *
   *   两者**故意分开**：区间反包延续的统计键是 `反包tag:*`
   *   （`FbkSource.plans()` 打的前缀），而它的决策流形态名是
   *   「区间突破失败·反包延续」。用同一个串会两边都匹配不上 ——
   *   这正是这一轮要修的东西。
   */
  var CHANNELS = [
    { key: "tri_dn", name: "下跌三引线", match: "下跌三引线", scan: "下跌三引线" },
    { key: "tri_up", name: "上涨三引线", match: "上涨三引线", scan: "上涨三引线" },
    /* ★★ 2026-12-17（用户裁决 S1）：STOP 追突破族**暂停实盘、下线重新研究**。
     *   用户原话：「S1：暂停，下线重新研究！」
     *   依据 reports/strategy_game_theory_analysis_2026-12-17.md：STOP 族 19 笔
     *   毛 −3.04R / 净 −5.46R；区间反包延续 6 笔毛 −3.14R / 净 −4.14R。
     *   倒V / EMA拒绝 → `retired: true`（与 pending_plan.RETIRED_KINDS 对应，
     *   服务端仍会给 `<kind>:已下线` 统计）；区间反包延续 → 服务端
     *   `fbk_continue.OFFLINE` + `反包tag:已下线`。重新上线时两处同步去掉即可。
     *   三引线（LIMIT 反转族）照 12-08 裁决继续跑，不在这份下线名单里。 */
    { key: "v_dn", name: "下跌逆向倒V", match: "下跌逆向倒V", scan: "下跌逆向倒V", retired: true },
    { key: "v_up", name: "上涨逆向倒V", match: "上涨逆向倒V", scan: "上涨逆向倒V", retired: true },
    { key: "ema_dn", name: "下跌中继EMA", match: "下跌中继EMA", scan: "下跌中继EMA", retired: true },
    { key: "ema_up", name: "上涨中继EMA", match: "上涨中继EMA", scan: "上涨中继EMA", retired: true },
    { key: "engulf", name: "15m反包K", match: "反包K", scan: "15m反包K" },
    { key: "fbk", name: "区间反包延续", match: "反包延续", scan: "反包tag", retired: true },
    /* ★★ 2026-12-08（用户实测：1h 那条策略做多那一半在塔上是盲区）。
     *
     *   1h 策略（`break_support`）是**双向**的，产出两个 kind：
     *       跌破左侧支撑回撤挂单（做空）
     *       突破左侧阻力回撤挂单（做多）
     *   而这里原来一条都没有 —— 两条方向都进不来塔。现在各占一格，
     *   与另外三条形态「基准/镜像分开」的口径一致。
     *
     *   `scan` 用各自的 kind：`plan_source` 已按 `p.kind` 分了统计桶，
     *   所以两格各自拿到自己的「扫描总数/候选」，不再合并成一条。 */
    { key: "bs_dn", name: "跌破左侧支撑", match: "跌破左侧支撑", scan: "跌破左侧支撑" },
    { key: "bs_up", name: "突破左侧阻力", match: "突破左侧阻力", scan: "突破左侧阻力" },
    /* ★★ 2026-12-13：新增第 11 格 —— 多针吞没（MPIN）。
     *
     *   15m 通道回踩：无量的行情里插针被更晚的针吞没后，在 EMA144/169 通道内挂单，
     *   做插针方向的那一笔。定稿实测 n=459、均 +0.1407%、t=3.75、
     *   样本外 2026 t=3.20（证据见 reports/mpin_2026-12-13.md §11）。
     *
     *   这条策略没有固定止盈，且豁免公共止盈（600 点尖峰止盈与轨迹止盈都不执行）——
     *   实测施加 600 点止盈会把 t 从 1.98 打到 1.15，因为它的 MFE 中位 2068 点，
     *   而 600 点只有中位止损的 4.5 倍。豁免集合在 policy.PUBLIC_TP_EXEMPT_KINDS。
     *
     *   出场有三条：结构止损 / 通道失效 / 时间止损（成交后 12 根收盘仍在通道内则平）。
     *
     *   match 与 scan 都用「多针吞没」：决策流形态名与统计键都由
     *   pending_plan.KIND_MPIN（含「多针吞没」字样）派生，两边同时命中。
     *   ★ 与 pending_plan.ENABLED_KINDS 必须同一次改完，否则会出现
     *     「塔上有一格、决策流永远空着」——文档头警告过的那个错位。 */
    { key: "mpin", name: "多针吞没", match: "多针吞没", scan: "多针吞没" },
    /* ★★ 2026-12-15：新增第 12 格 —— 15m回调通道多（chan_pb）。
     *
     *   这条策略是 MPIN 的**只做多**生产形态（kind 固定为「15m回调通道多」，
     *   参数冻结在 chan_pb_long.production_params()）。它 2026-12-14 上线时
     *   **漏登记了这里**，于是它的成交在塔上没有格子：
     *   bucketize() 按 `match` 归类，没有匹配串的成交只能落进「未分类」，
     *   而 scanOk / scanReason 按 `scan` 取统计 —— 两边都取不到，
     *   结果就是「策略在出单，观测面上看不见它在跑」。这正是塔要防的第一件事。
     *
     *   ★ 为什么当时会漏：它先以「未接线（plan_source 只有骨架）」的身份
     *     进了策略树，所以故意没进塔（免得显示一格恒为 0 的空转）。
     *     12-14 把产单接进 `plans()` 之后，那个理由就不成立了，
     *     而 web 端没人回来补这一格 —— 状态变了、观测面没跟。
     *
     *   ★ match 取「回调通道多」（不是整串、也不是「通道回踩」）：
     *     · 整串「15m回调通道多」也能用，但决策流的 reason 里偶尔会省掉
     *       「15m」前缀，取中间这一段两种写法都能命中；
     *     · **不能**取「通道回踩」—— MPIN（多针吞没）的说明文字里就写着
     *       「15m 通道回踩」，取它会把 MPIN 的决策行串进这一格；
     *     · 与其它 11 条互不含对方（本文件头「匹配串注意」那条纪律）：
     *       「回调通道多」不含「反包K / 反包延续 / 多针吞没 / 三引线 /
     *       倒V / 中继EMA / 跌破左侧支撑 / 突破左侧阻力」，反向也不含。
     *       ★ 这条不靠注释保证：tests/test_web_strategy_sync_1214.py
     *       把 12 条的 match 两两 include 真算一遍（串味就红）。
     *
     *   ★ scan 用**整个 kind**（「15m回调通道多」）：plan_source._chan_pb_plans
     *     的统计键是 `"%s:产出" % P.KIND_CHAN_PB` 这一族，前缀就是 kind 全串。
     *     与 engulf（match 短名「反包K」/ scan 全名「15m反包K」）同一个形状。
     *
     *   ★ okKey：这条的「形态成立」次数不叫 `ok`（它不走 detect_all），
     *     探测器的信号数记在 `<kind>:扫描总数` 里。不给 okKey 就会永远
     *     显示 `--`（「不知道」），把「有数」冒充成「没数」。
     *
     *   ★ 它与塔上其它格的关系：kind 不在 ENABLED_KINDS 里、也不进
     *     detect_all（独立通道，见 pending_plan.STANDALONE_KINDS）；
     *     但它在生产里**真的出单** —— 「不进 detect_all」不等于「不在跑」，
     *     这两件事在这个分支上必须分清。 */
    { key: "chan_pb", name: "15m回调通道多", match: "回调通道多",
      scan: "15m回调通道多", okKey: "扫描总数" },
    /* ★★ 2026-12-16：新增第 13 格 —— 熊市1h反弹ema200做空（bear_1h_short）。
     *
     *   独立策略：kind 固定为「熊市1h反弹ema200做空」，只做空，参数冻结在
     *   bear_1h_short.production_params()。2026-12-16 用户裁决单独上线（§6 未达标）。
     *
     *   ★ match 取「熊市1h反弹」（name 的中间段）：
     *     · 与其它 12 格两两互不包含（tests/test_web_strategy_sync_1216.py 真算）；
     *     · 决策流文本里若省略 ema200 后缀也能命中。
     *   ★ scan 用整个 kind（「熊市1h反弹ema200做空」）：plan_source 的统计键是
     *     「<kind>:扫描总数 / 信号 / 门控关闭 / 产出」，前缀就是 kind 全串。
     *   ★ okKey 指向 <kind>:扫描总数 这个键（这条不走 detect_all，没有 :ok 键）。 */
    { key: "bear_1h_short", name: "熊市1h反弹ema200做空", match: "熊市1h反弹",
      scan: "熊市1h反弹ema200做空", okKey: "扫描总数" }
  ];

  /* 拒绝原因 → 人话。处置完全不同，所以必须分开显示：
   *   窗口外 → 等（闸按设计在工作）
   *   无形态 → 等（市场没形态）
   *   未启用 → 改配置（真 bug，这一轮就是它）
   */
  var REASON_CN = {
    outside_window: "窗口外",
    no_engulf: "无吞没形态",
    not_inside_bar: "非内包",
    no_tag: "无区间标签",
    "未启用": "未启用",
    ok: "命中",
    空: "空",
    no_bar: "无收盘价",
    no_trend_line: "无趋势线",
    risk_zero: "风险为 0",
    validate_fail: "自洽不过",
    no_cur15: "无时钟",
    "品种不在白名单": "品种不在白名单",
    "方向不明": "方向不明",
    /* ★ 2026-12-15：15m回调通道多（chan_pb）自己的原因词。
     *   它不走 detect_all，所以它报的原因码是另一套；不映射就会在塔上
     *   显示成英文裸码（「全历史卡在 fill_not_confirm」），读者得去翻代码。
     *   ★ 只补「会出现且含义固定」的；`扫描总数 / 本根候选 / 产出` 是计数，
     *     已经由 isCounterKey 排除，不进这张表（进了反而说明判据重叠）。 */
    no_bars: "无 K 线数据",
    detect_failed: "探测器异常",
    produce_failed: "产单异常",
    /* ★ 2026-12-15：`fill_not_confirm` 这条丢弃判据已删除（成交根晚于锚点
     *   是常态，不是异常）。保留映射只为读旧日志时不是裸码。 */
    fill_not_confirm: "成交根≠确认根（旧判据，已删除）",
    invalid_price: "挂单价不自洽",
    "占用中跳过": "占位窗内（同时间只许一笔）",
    "非本根(已过期)": "信号已过期（非刚收盘那根）",
    /* ★★ 2026-12-15：入场确认改到 5m 网格后新增的两个原因码。
     *   前者是**降级**（没有 5m 数据才退回 15m）—— 必须看得见，
     *   否则「按另一套周期在算」这种失效在页面上完全隐身。
     *   后者是**不变量被破**（时间戳与下标指向不同桶）→ 当轮不产单。 */
    "确认退回15m": "确认退回 15m（缺 5m 数据·降级）",
    "时间戳与下标不一致": "时间戳与下标不一致（不变量被破）",
    /* ★★ 2026-12-16：熊市1h反弹ema200做空（bear_1h_short）自己的原因词。 */
    bear_vol_spike: "30m 放量出场",
    "门控关闭": "大结构门控关闭（回撤未达 30%）",
    "非整点收盘": "非整点收盘（等 1h 收盘再判）",
    "15m不连续": "15m 序列不连续",
    "1h对账失败": "1h 与 15m 对账失败（不产单）",
    "1h时间倒挂": "1h 时间倒挂",
    "止损不合法": "止损不合法（stop ≤ entry）",
    "信号": "信号成立"
  };

  /* 火花线的分桶：最近 SPARK_H 小时切成 SPARK_N 桶。
   * 24 桶 ≈ 每桶 15 分钟 —— 与 15m K 线同一粒度，
   * 看起来"这一格刚刚动过"就是真的刚刚动过。 */
  var SPARK_N = 24;
  var SPARK_H = 6;

  function fmtK(n) {
    n = num(n);
    if (n >= 1000000) return (n / 1000000).toFixed(1) + "m";
    if (n >= 1000) return (n / 1000).toFixed(1) + "k";
    return String(n);
  }

  /** 不是拒绝原因的那些统计键（**唯一一份**判据）。
   *
   *  ★★ 2026-12-04（CAL-1）：这里原来只按「包含通道名」筛，于是 `ok`
   *    （形态命中）也会参选，而它是**最大**的那个 —— 塔上就变成
   *    「卡在 命中 721 次」，读起来像在干活，实际一条都没落库。
   *
   *  ★★ 2026-12-09（策略塔上真的出现了这行错文案）。`break_support` 的
   *    统计键是「<kind>:扫描总数 / <kind>:候选 / <kind>:合计扫描总数 /
   *    <kind>:合计候选」—— 其中**没有一个是拒绝原因**，全是计数。
   *    可旧规则只排除了 ok / 命中，于是这两格显示成
   *        全历史卡在 合计扫描总数
   *        全历史卡在 扫描总数
   *    读起来像「被扫描总数这道闸卡住了」，而那是句废话。
   *
   *  ★ 为什么只有这一处判据：第一版同时写了「精确表」和「后缀正则」，
   *    两者互相兜底 —— 变异验证时删掉任何一边行为都不变，于是**测不出**
   *    回归（两条变异都漏报）。判据必须唯一，否则它就是不可测的。
   *    现在：前缀类（ok/命中/本轮）用表，计数类用后缀，各管各的、不重叠。
   */
  /* ★ 2026-12-15：`产出` 也是计数，不是闸。
   *
   *   plan_source._chan_pb_plans 每轮都写一条 `<kind>:产出`（本轮落库几笔）。
   *   它不在 `扫描总数 / 候选` 这两个后缀里，所以会参选「全历史卡在 X」——
   *   于是塔上会出现「全历史卡在 产出」，与 2026-12-09 那句
   *   「全历史卡在 扫描总数」是同一个病：把计数当成闸门看。
   *
   *   ★ 为什么加进精确表而不是加后缀：`产出` 是泛词，将来谁写
   *   `…:合计产出` 也照样能被这条挡住；而当后缀太宽（正经原因里也可能
   *   出现「产出」二字），会把真闸一起挤掉。判据必须唯一，才可测
   *   （见上面 :158 那段：精确表与后缀各管一边，不重叠）。 */
  var NOT_A_REASON = { ok: 1, "命中": 1, "产出": 1 };

  /** 计数类后缀：`扫描总数` / `候选` 结尾的键都不是闸门。
   *
   *  用后缀而不是写死通道名 —— 以后任何通道加 `<kind>:扫描总数`
   *  都能自动排除，不需要回来维护白名单。`合计扫描总数` 也以
   *  `扫描总数` 结尾，所以同一规则就覆盖了。
   */
  var COUNTER_SUFFIX = /(扫描总数|候选)$/;

  /** 这个统计键是不是「不是拒绝原因」的那一类？
   *
   *  `本轮:` 前缀的流水（候选/落库/重复也不参选 —— 它们会
   *  把真正的闸挤下去）。
   */
  function isCounterKey(key) {
    var tail = String(key).split(":").pop();
    if (String(key).indexOf("本轮:") === 0) return true;
    if (NOT_A_REASON[tail]) return true;
    return COUNTER_SUFFIX.test(tail);
  }

  function scanReason(round, ch) {
    if (!round || !round.stats) return null;
    var best = null, bestN = -1;
    Object.keys(round.stats).forEach(function (k) {
      if (String(k).indexOf(ch.scan) < 0) return;
      if (String(k).indexOf("本轮:") === 0) return;
      if (isCounterKey(k)) return;
      var n = num(round.stats[k]);
      if (n > bestN) { bestN = n; best = k; }
    });
    if (best === null) return null;
    var tail2 = String(best).split(":").pop();
    return { code: tail2, label: REASON_CN[tail2] || tail2, n: bestN };
  }

  /** 本轮真正落库的条数（`本轮:<变体名>:落库`）。
   *
   *  ★ 为什么单独取：`ok` 是**全历史**口径（PlanSource 的
   *    `LOOKBACK_15M=None`，每轮扫 62 天），拿它当「本轮出了多少信号」
   *    会得出「721 个信号被卡住」的错觉。本轮只有这里能给。
   */
  function scanRoundAdded(round, ch) {
    if (!round || !round.stats) return null;
    var sum = null;
    Object.keys(round.stats).forEach(function (k) {
      var s = String(k);
      if (s.indexOf("本轮:") !== 0) return;
      if (s.indexOf(ch.scan) < 0) return;
      if (s.split(":").pop() !== "落库") return;
      sum = (sum === null ? 0 : sum) + num(round.stats[k]);
    });
    return sum;
  }

  function $(id) { return document.getElementById(id); }

  /* 令牌：与 account.js 同一口径（BOOT > localStorage.ai_token） */
  function token() {
    var root = $("acct-root");
    var boot = (root && root.getAttribute("data-token")) || "";
    if (boot) return boot;
    try { return localStorage.getItem("ai_token") || ""; } catch (e) { return ""; }
  }

  function fmtTs(ts) {
    if (!ts) return "--";
    var d = new Date(Number(ts));
    if (isNaN(d.getTime())) return "--";
    var p = function (n) { return (n < 10 ? "0" : "") + n; };
    return p(d.getHours()) + ":" + p(d.getMinutes()) + ":" + p(d.getSeconds());
  }

  function dayKey(ts) {
    var d = new Date(Number(ts));
    return d.getFullYear() + "-" + d.getMonth() + "-" + d.getDate();
  }
  function dayLabel(ts) {
    var d = new Date(Number(ts));
    var n = new Date();
    var sameDay = d.getFullYear() === n.getFullYear()
      && d.getMonth() === n.getMonth() && d.getDate() === n.getDate();
    var p = function (x) { return (x < 10 ? "0" : "") + x; };
    return (sameDay ? "今天" : (p(d.getMonth() + 1) + "/" + p(d.getDate())))
      + " " + p(d.getHours()) + ":" + p(d.getMinutes());
  }

  function num(v, dft) {
    var n = Number(v);
    return isFinite(n) ? n : (dft === undefined ? 0 : dft);
  }

  function isToday(ts) {
    var d = new Date(Number(ts)), n = new Date();
    return d.getFullYear() === n.getFullYear()
      && d.getMonth() === n.getMonth()
      && d.getDate() === n.getDate();
  }

  /* ==================================================================
     策略塔 · 横向脉动导轨
     ================================================================== */

  function bucketize(rows) {
    var buckets = {};
    CHANNELS.forEach(function (c) { buckets[c.key] = []; });
    rows.forEach(function (r) {
      // ★ 分组键必须 signal + reason 一起看：实测 signal 多数行是
      //   `pending` / `pending_adopted` 这类**动作名**，形态名写在 reason 里。
      //   只看 signal 会让 8 条通道全部显示空转 —— 那比没有塔更坏。
      var text = String(r.signal || "") + " " + String(r.reason || "");
      CHANNELS.forEach(function (c) {
        if (text.indexOf(c.match) >= 0) buckets[c.key].push(r);
      });
    });
    return buckets;
  }

  /** 从一轮扫描统计里取出这条通道的 `ok`（探测器成立）次数。 */
  function scanOk(round, ch) {
    if (!round || !round.stats) return null;
    var best = -1;
    Object.keys(round.stats).forEach(function (k) {
      if (String(k).indexOf(ch.scan) < 0) return;
      /* 默认按 ":ok" 取（detect_all 那一族都是这个键）。
         独立通道不一定用 ok：15m回调通道多 不走 detect_all，探测器的
         信号数记在 "<kind>:扫描总数" —— 所以由通道自己声明 okKey。
         ★ 不给它兜底 `本根候选`：那个数只覆盖刚收盘那一根，拿它当
           「形态成立次数」会让一格显示成 0，而全历史其实有几百个。 */
      if (String(k).split(":").pop() !== (ch.okKey || "ok")) return;
      best = Math.max(best, num(round.stats[k]));
    });
    return best < 0 ? null : best;
  }

  var SVGNS = "http://www.w3.org/2000/svg";
  function svgEl(tag, attrs) {
    var e = document.createElementNS(SVGNS, tag);
    Object.keys(attrs || {}).forEach(function (k) { e.setAttribute(k, attrs[k]); });
    return e;
  }

  /**
   * 活跃火花线：把「这条通道最近什么时候动过」画成 24 根柱。
   *
   * ★ 为什么值得画：原来只有一个「最近 07:13」的时间戳和一个今日条数，
   *   两者都看不出**节奏**——是"刚刚密集动了 5 分钟然后停了"，
   *   还是"一整晚每半小时动一次"？这两件事的处置完全不同。
   *   柱状波形是唯一能在 1 格×16px 里表达节奏的形状。
   */
  function sparkSvg(list, now) {
    var span = SPARK_H * 3600 * 1000;
    var bin = span / SPARK_N;
    var bins = new Array(SPARK_N);
    for (var i = 0; i < SPARK_N; i++) bins[i] = 0;
    list.forEach(function (r) {
      var age = now - num(r.ts);
      if (age < 0 || age >= span) return;
      // 第 0 桶 = 最老，最后一桶 = 现在
      var idx = SPARK_N - 1 - Math.floor(age / bin);
      if (idx >= 0 && idx < SPARK_N) bins[idx]++;
    });
    var mx = 1;
    bins.forEach(function (v) { if (v > mx) mx = v; });

    var W = 100, H = 16, bw = W / SPARK_N;
    var svg = svgEl("svg", {
      "class": "ft-spark", viewBox: "0 0 " + W + " " + H,
      preserveAspectRatio: "none", "aria-hidden": "true"
    });
    bins.forEach(function (v, k) {
      if (!v) return;
      var h = Math.max(1.5, (v / mx) * H);
      var bar = svgEl("rect", {
        "class": "sp-bar" + (v === mx && mx > 1 ? " hot" : ""),
        x: (k * bw + bw * 0.16).toFixed(2),
        y: (H - h).toFixed(2),
        width: (bw * 0.68).toFixed(2),
        height: h.toFixed(2),
        rx: 0.6
      });
      svg.appendChild(bar);
    });
    return svg;
  }

  /** 某条通道**当前真实在管**的单数（服务端 `live` 块）。
   *
   *  ★ 为什么必须按变体名取、而不是按 `kind`：`kind` 不带方向，
   *    「下跌三引线」和「上涨三引线」的 kind 是**同一个字符串**，
   *    按 kind 取会把镜像方向整批并进基准方向而不报错（ZERO-5 踩过）。
   *    服务端已经按 `variant_label` 分好组，这里只按名字取。
   *
   *  返回 null = **不知道**（接口没给 / 读库失败），与 0 严格区分：
   *  0 是「确实没有在管」，null 是「查不到」，两者处置不同。
   */
  function liveCount(live, ch) {
    if (!live) return null;
    var v = live[ch.name];
    if (v === undefined) {
      // 通道名与服务端变体名可能差一个字（例如区间反包延续的 kind 是
      // 「区间突破失败·反包延续」）。这时按包含关系找，仍找不到就当 0 ——
      // 「服务端给了 live 但里面没有这条通道」= 这条通道确实没有在管单。
      var hit = null;
      Object.keys(live).forEach(function (k) {
        if (k === "_total") return;
        if (k.indexOf(ch.name) >= 0 || ch.name.indexOf(k) >= 0) hit = k;
      });
      return hit === null ? 0 : num(live[hit]);
    }
    return num(v);
  }


  /* ================================================================
     状态行：文字与说明（★ 抽成纯函数，为了能被 node 真跑断言）

     ★★ 为什么必须抽出来（2026-12-08）：
        这两件事以前写在 `renderTower` 里面。而「在管 N 单」被错算成
        决策行数（2 张单显示成 69 张）这件事，恰恰是**没有测试能抓住**
        它 —— 因为要验它就得真的跑一遍 renderTower，而 renderTower
        要 DOM、要画布。最后只能用「源码里有没有这个字符串」来断言，
        那是假测试：把逻辑改成等价但写法不同就绿，把 bug 改回来也可能绿。

        抽成纯函数之后，node 可以直接喂参数、读返回值 —— 变异必被抓住。
     ================================================================ */

  /** 状态行主文案。
   *
   *  `liveN` 语义必须三态，不能两态：
   *      > 0  → 「在管 N 单」（真实在管）
   *      = 0  → 「无在管」（确实没有）
   *      null → 「在管 ?」（**不知道**，接口没给 / 读库失败）
   *
   *  ★ 为什么 null 不能退化成 0：把「查不到」显示成「没有」，和把
   *    2 张显示成 69 张是同一个病 —— 都是拿不可信的数字冒充事实。
   *    这条是本次事故的直接教训。
   */
  function stateLineText(liveN, blocked, idle, why) {
    if (idle) {
      return why ? ("全历史卡在 " + why.label) : "空转·待机";
    }
    // 被拦次数仍然是决策行计数：它数的是「拦了几次」，本来就可重复。
    var blockedTxt = blocked ? ("被拦 " + blocked + " 次") : "";
    if (liveN === null || liveN === undefined) {
      return blockedTxt || "在管 ?";
    }
    if (liveN > 0) {
      return "在管 " + liveN + " 单";
    }
    return blockedTxt || "无在管";
  }

  /** 「全历史卡在 X」这句的悬停说明。
   *
   *  ★★ 用户实测的误读就在这句上：他看到下跌三引线那格写「全历史卡在
   *    非内包」、上涨那格写「在管」，于是合理推断「下跌被非内包卡住了，
   *    上涨没有」。但实测两个方向的主导拒绝原因**完全一样**
   *    （not_inside_bar：下跌 1083 次 / 上涨 1160 次，45% vs 48%）。
   *
   *    所以说明里必须有一句**明确否定**：这个数不能拿来比较两条通道。
   *    少这一句，下一次还会有人做同样的推断。
   */
  function whyHint(why) {
    if (!why) return "";
    return "「" + why.label + "」是全历史扫描里出现最多的拒绝原因（"
      + why.n + " 次）。两条方向用的是同一套形态判据，所以这个数"
      + "在两侧通常一样，不能用来比较谁被拦得多。要判断「这条通道"
      + "现在为什么不动」，看本轮落库与本轮回执，不要看它。";
  }
  function renderTower(rows, round, live) {
    var host = $("flow-tower");
    if (!host) return;
    var now = Date.now();
    var buckets = bucketize(rows);

    /* 通道数由 CHANNELS 决定，标题跟着走 —— 硬编码的数字和实际格数
       一旦对不上，就又是一处「同一事实两个来源」。 */
    var titleEl = $("flow-tower-title");
    if (titleEl) titleEl.textContent = "策略塔 · " + CHANNELS.length + " 通道";

    host.innerHTML = "";

    var todayTotal = 0;

    CHANNELS.forEach(function (c) {
      var list = buckets[c.key];
      var last = list[0] || null;
      var armed = 0, blocked = 0, today = 0;
      list.forEach(function (r) {
        var a = String(r.action || "");
        if (a === "pending") armed++;
        if (a === "pending_blocked") blocked++;
        if (isToday(r.ts)) today++;
      });
      todayTotal += today;

      var idle = !last || (now - num(last.ts)) > 6 * 3600 * 1000;
      var state = idle ? "idle" : (armed ? "live" : (blocked ? "blocked" : "live"));

      /* ★ 2026-12-03：空转必须说清楚**卡在哪一道闸**。
       *
       *   以前只显示「空转」两个字 —— 而「没形态」「被窗口闸拦」
       *   「开关没打开」三件事的处置完全不同（等 / 拆闸 / 改配置）。
       *   实测就是因为这个笼统标签，漏掉了「区间反包延续」两天的真 bug：
       *   日志每轮都写「已启用」，代码里那个开关却是 False。
       */
      var why = idle ? scanReason(round, c) : null;
      var ok = scanOk(round, c);
      var radd = scanRoundAdded(round, c);
      // 已下线的形态：状态是「已下线」，不是「空转」——两者处置不同。
      var retired = !!c.retired;

      /* ★★ 真实在管单数来自服务端 `live`（`pending_theses` 里没进终态的
       *   那些，按变体名分组）。**不是**这里数出来的决策行 —— 引擎每 5
       *   分钟写一轮「N 条预期在管」，同一张单会被记几十行，实测把 2 张
       *   单显示成「在管 69 单」，用户据此以为有 69 笔仓位在跑。
       *
       *   读不到时 `liveCount` 返回 null = 不知道，绝不折回行数。 */
      var liveN = liveCount(live, c);

      var cell = document.createElement("div");
      cell.className = "ft-cell ft-" + (retired ? "retired" : state);
      cell.title = (c.name
        + (retired ? "｜已下线（暂停实盘；原因见 reports/strategy_game_theory_analysis_2026-12-17.md）"
                   : (last ? "｜最近 " + fmtTs(last.ts) + "｜今日 " + today + " 条｜"
                             + String(last.reason || "").slice(0, 140)
                           : "｜6 小时内无决策"))
        + "\n形态成立(ok) = " + (ok === null ? "无统计" : ok)
        + " 次 ｜ 今日落库决策 = " + today + " 条"
        + "\n本轮落库 = " + (radd === null ? "无统计" : radd) + " 条"
        + (why ? ("\n全历史主要卡在：" + why.label + "（" + why.n + " 次）")
               : "\n全历史主要卡在：无统计")
        + "\n★ ok 是「形态成立」的**全历史**累计（扫全序列），不是本轮信号数；"
        + "本轮落库才是这一轮真正写进预期的条数。");

      // ---- 头行：状态球 + 通道名 ----
      var top = document.createElement("div");
      top.className = "ft-cell-top";
      var orb = document.createElement("span");
      orb.className = "ft-orb";
      top.appendChild(orb);
      var nm = document.createElement("span");
      nm.className = "ft-name";
      nm.textContent = c.name;
      top.appendChild(nm);
      cell.appendChild(top);

      // ---- 火花线 ----
      if (!retired) cell.appendChild(sparkSvg(list, now));

      // ---- 底行：形态 ok 与 今日决策 必须分居两处，绝不合并 ----
      var bot = document.createElement("div");
      bot.className = "ft-cell-bot";
      var okEl = document.createElement("span");
      okEl.className = "ft-ok";
      okEl.textContent = retired ? "—" : (ok === null ? "--" : fmtK(ok));
      okEl.title = "形态成立次数（探测器 ok），不是下单数";
      bot.appendChild(okEl);
      var cnt = document.createElement("span");
      cnt.className = "ft-cnt" + (today ? "" : " zero");
      cnt.textContent = retired ? "—" : (today + " 条");
      cnt.title = "今日真正写进 decisions 的条数";
      bot.appendChild(cnt);
      cell.appendChild(bot);

      // ---- 状态行 ----
      var st = document.createElement("div");
      st.className = "ft-state";
      if (retired) {
        st.textContent = "已下线";
      } else {
        st.textContent = stateLineText(liveN, blocked, idle, why);
        if (why) {
          if (idle) st.classList.add("ft-why");
          st.title = whyHint(why);
        }
      }
      cell.appendChild(st);

      host.appendChild(cell);
    });

    /* 脚注：本轮**真正产出**了几条计划 —— 用引擎写的 `n_plans`（权威），
     * 不拿各通道 ok 相加（那是两回事，加出来会假装成订单数）。 */
    var note = $("flow-note");
    if (note) {
      var np = round ? num(round.n_plans) : null;
      note.textContent = (np === null
        ? "本轮产出 -- 条计划（扫描统计还没落库）"
        : ("本轮产出 " + np + " 条计划 ｜ 形态成立 ≠ 下单，中间有去重与各道闸"))
        + (round && round.bar_ts ? ("｜扫至 " + fmtTs(round.bar_ts)) : "");
    }

    var tot = $("flow-today");
    if (tot) {
      tot.textContent = "今日决策 " + todayTotal + " 条"
        + (round && round.bar_ts ? ("｜扫至 " + fmtTs(round.bar_ts)) : "");
    }
  }

  /* ==================================================================
     信号电弧 —— 「信号总线」这个名字的视觉兑现
     ==================================================================
     ★ 用户给这块起名叫「信号总线」。总线是一根**会通电的线**，
       但改版前它只是一列静止文字，谁也没看见"信号在流"。

     电弧把「塔产生信号 → 沿总线落到最新一条」画出来：
     每次有新决策落进聊天流，就沿画布与聊天栏之间那道缝打一道电弧，
     终点是**刚落地那条消息**。

     ★ 四个必须守的约束（少一条它就从"信息"退化成"装饰"，甚至有害）：

       1. `pointer-events:none`（在 CSS 里）—— 覆盖层绝不能挡住
          聊天流的滚动/点击/过滤器。"好看但没法用"是最经典的翻车。
       2. **节流** —— 一轮轮询可能一次追加几十条（首屏 200 条全算"新"）。
          不节流会同时打几十道弧：屏幕变迪厅，而且掉帧。
       3. **首屏不打** —— 首次加载是历史回填，不是"新信号到达"。
          首屏放电弧等于每次刷新都谎报一次"刚刚有信号"。
       4. 只用**一条**电弧表达一轮到达，挑最高的那条语义（见 ARC_PRIORITY）。
          按条数打弧会让"西方 1 条重要信号"和"200 条观望"看起来一样响。
  */

  var ARC_SVG = null;
  var ARC_LAST_MS = 0;
  var ARC_MIN_GAP = 320;        // 同一轮/相邻轮最多 320ms 一道
  var ARC_LIVE_MS = 620;        // 与 CSS 动画时长对齐，到点清掉节点

  /* 一轮里挑了多条新消息时，用哪个颜色 —— 语义优先级，不是数量。 */
  var ARC_PRIORITY = ["armed", "blocked", "other", "watch"];

  function reducedMotion() {
    try {
      return !!(window.matchMedia
        && window.matchMedia("(prefers-reduced-motion: reduce)").matches);
    } catch (e) { return false; }
  }

  function arcHost() {
    if (ARC_SVG && ARC_SVG.parentNode) return ARC_SVG;
    var wrap = $("acct-wrap");
    if (!wrap) return null;
    ARC_SVG = svgEl("svg", { id: "acct-arc", "aria-hidden": "true" });
    wrap.appendChild(ARC_SVG);
    return ARC_SVG;
  }

  /**
   * 打一道电弧：从塔底沿「画布↔聊天栏」的缝落到最新一条消息。
   *
   * @param {string} kind rowClass() 的返回值，决定颜色与优先级
   */
  function fireArc(kind) {
    if (reducedMotion()) return;
    var now = Date.now();
    if (now - ARC_LAST_MS < ARC_MIN_GAP) return;
    ARC_LAST_MS = now;

    var svg = arcHost();
    var wrap = $("acct-wrap"), chat = $("acct-chat"), tower = $("acct-tower-rail");
    if (!svg || !wrap || !chat || !tower) return;

    var w = wrap.clientWidth, h = wrap.clientHeight;
    if (!w || !h) return;
    // viewBox 用真实像素尺寸 → 1 单位 = 1px，坐标不用换算
    svg.setAttribute("viewBox", "0 0 " + w + " " + h);
    svg.setAttribute("width", w);
    svg.setAttribute("height", h);

    var wr = wrap.getBoundingClientRect();
    var cr = chat.getBoundingClientRect();
    var tr = tower.getBoundingClientRect();
    var seamX = cr.left - wr.left;               // 缝的 x（聊天栏左边界）
    var y0 = Math.max(0, tr.bottom - wr.top);    // 起点：塔的下沿

    // 终点：最新那条消息的垂直中心。取不到就退到聊天区一半高。
    var host = $("flow-bus");
    var y1 = h * 0.5;
    if (host) {
      var msgs = host.querySelectorAll(".chat-msg");
      var last = msgs.length ? msgs[msgs.length - 1] : null;
      if (last) {
        var mr = last.getBoundingClientRect();
        y1 = mr.top - wr.top + mr.height / 2;
      }
    }
    // 夹进可见范围，并保证至少有 40px 长度（否则"电弧"看起来像噪点）
    y1 = Math.min(h - 6, Math.max(y0 + 40, y1));

    var color = kind === "armed" ? "#5ee6b0"
      : (kind === "blocked" ? "#f0c56a" : "#6f93b8");
    var d = arcPath(seamX, y0, y1);

    var path = svgEl("path", {
      "class": "acct-arc-path",
      d: d,
      stroke: color,
      "stroke-width": kind === "armed" ? 2 : 1.4
    });
    path.style.filter = "drop-shadow(0 0 5px " + color + ")";
    svg.appendChild(path);

    // 落点火花：告诉眼睛"信号落在哪一条"
    var head = svgEl("circle", {
      "class": "acct-arc-head",
      cx: seamX, cy: y1, r: kind === "armed" ? 3.2 : 2.2,
      fill: color
    });
    head.style.filter = "drop-shadow(0 0 7px " + color + ")";
    svg.appendChild(head);

    setTimeout(function () {
      if (path.parentNode) path.parentNode.removeChild(path);
      if (head.parentNode) head.parentNode.removeChild(head);
    }, ARC_LIVE_MS);
  }

  /**
   * 生成一条**锯齿**折线（直线不是电弧，是"线"）。
   *
   * 抖动幅度按 `sin(t·π)` 收放：两端稳、中间抖 ——
   * 这是真实电弧的形状（电极处收敛、空中乱窜）。
   * 端点抖动强制为 0，否则电弧会和塔/消息错开，看起来像bug。
   */
  function arcPath(x, y0, y1) {
    var segs = 15;
    var span = y1 - y0;
    var pts = ["M " + x.toFixed(1) + " " + y0.toFixed(1)];
    for (var i = 1; i <= segs; i++) {
      var t = i / segs;
      var y = y0 + span * t;
      var amp = Math.sin(t * Math.PI) * 15;          // 中间最抖
      var jitter = (Math.random() * 2 - 1) * amp;
      if (i === segs) jitter = 0;                    // 落点必须精确
      pts.push("L " + (x + jitter).toFixed(1) + " " + y.toFixed(1));
    }
    return pts.join(" ");
  }

  /**
   * 从本轮新到达的消息里挑出**语义最高**的那一条，打一道电弧。
   *
   * ★ 为什么只挑一条而不是逐条打：一轮里可能同时到达 1 条「在管」
   *   和 40 条「观望」。按条数打弧会让这两种情况看起来一模一样响，
   *   而它们的含义天差地别。电弧是"总线通电"的信号，不是计数器。
   */
  function fireArcFor(freshRows) {
    if (!freshRows || !freshRows.length) return;
    var best = "watch";
    var bestRank = ARC_PRIORITY.length;
    freshRows.forEach(function (r) {
      var k = rowClass(r);
      var rank = ARC_PRIORITY.indexOf(k);
      if (rank < 0) rank = ARC_PRIORITY.length;
      if (rank < bestRank) { bestRank = rank; best = k; }
    });
    fireArc(best);
  }

  /* ==================================================================
     信号总线 · 聊天室流
     ==================================================================
     ★ 三个状态必须分开维护，混在一起就会出现"滚上去被拽回来"：
         CHAT_ROWS  : 已渲染到 DOM 里的行（升序，最后一条最新）
         CHAT_SEEN  : 已经渲染过的 key（防止 5s 轮询重复追加）
         CHAT_UNREAD: 用户滚上去期间到达的条数（喂给"新消息"药丸）
     过滤器变化时三个一起清空重来 —— 半清空会出现重复行。
  */

  var CHAT_ROWS = [];
  var CHAT_SEEN = {};
  var CHAT_UNREAD = 0;
  var CHAT_FILTER = "all";
  var CHAT_LAST_DAY = "";
  /* 首屏标记：只有它为 true 时才允许打电弧（见 renderBus 与 fireArc 的注释） */
  var CHAT_BOOTED = false;

  /* DOM 上限。页面开着不动会一直往 DOM 里追加（这正是"往上翻看历史"
   * 的实现方式），但必须有个上限，否则开一整天会堆到几万节点、
   * 滚动条卡顿。400 条 ≈ 生产 200 条窗口的 2 倍，够翻很久了。
   * ★ 只删 DOM 节点、**不删 CHAT_SEEN** —— 删了 SEEN 被淘汰的老行
   *   会在下一轮轮询里被当成"新消息"再追加一次（重复刷屏）。 */
  var CHAT_MAX = 400;

  function trimChat() {
    var host = $("flow-bus");
    if (!host) return;
    var msgs = host.querySelectorAll(".chat-msg");
    if (msgs.length <= CHAT_MAX) return;
    var drop = msgs.length - CHAT_MAX;
    for (var i = 0; i < drop; i++) {
      var n = host.querySelector(".chat-msg");
      if (!n) break;
      // 连带删掉它前面那条日期分隔（否则会留下"今天"却没有消息）
      var prev = n.previousElementSibling;
      if (prev && prev.classList.contains("chat-day")) prev.remove();
      n.remove();
    }
  }

  function rowKey(r) {
    return String(r.ts) + "|" + String(r.signal || "") + "|"
      + String(r.action || "") + "|" + String(r.reason || "").slice(0, 60);
  }

  function rowClass(r) {
    var a = String(r.action || "");
    if (a.indexOf("blocked") >= 0) return "blocked";
    if (a === "pending" || a === "pending_adopted") return "armed";
    /* ★ 2026-12-03 实测生产分布：200 条里 watch=116 / pending=63 /
     *   pending_blocked=19 / guard_compare=2。「观望」占了 58%，
     *   如果和真决策一样重，聊天流会被冲淡成一片灰。
     *   所以单独一个 watch 类**画暗**——但**不隐藏**：
     *   「这条策略这一轮看了但没动手」本身是有信息量的
     *   （能看出它在盯，不是死了），只是不该和真决策抢注意力。 */
    if (a === "watch" || a === "guard_compare") return "watch";
    return "other";
  }

  function rowKind(r) {
    var kn = String(r.signal || "");
    if (!kn || kn.indexOf("pending") === 0) {
      var mt = String(r.reason || "").match(/^([^|：:]{2,24})/);
      kn = (mt && mt[1]) || kn || String(r.action || "") || "--";
    }
    return kn;
  }

  /** 从 gates 里抽出**失败**的闸，拼成人话。解析不了就返回空串。 */
  function gatesText(r) {
    if (!r.gates) return "";
    var why = "";
    try {
      var gs = typeof r.gates === "string" ? JSON.parse(r.gates) : r.gates;
      (gs || []).forEach(function (g) {
        if (g && g.ok === false) {
          why += "【" + (g.gate || "闸") + "】" + (g.detail || "") + "\n";
        }
      });
    } catch (e) { /* 解析不了就退回 reason，不猜 */ }
    return why.replace(/\n$/, "");
  }

  function nearBottom(el) {
    return (el.scrollHeight - el.scrollTop - el.clientHeight) < 64;
  }

  function hideJump() {
    var j = $("chat-jump");
    if (j) j.classList.add("acct-hide");
    CHAT_UNREAD = 0;
  }

  function showJump() {
    var j = $("chat-jump"), n = $("chat-jump-n");
    if (!j) return;
    if (n) n.textContent = String(CHAT_UNREAD);
    j.classList.remove("acct-hide");
  }

  function scrollToBottom(force) {
    var host = $("flow-bus");
    if (!host) return;
    if (force || nearBottom(host)) {
      host.scrollTop = host.scrollHeight;
      hideJump();
    }
  }

  /** 造一条消息 DOM。daySep=true 时先插一条日期分隔。 */
  function msgEl(r, daySep) {
    var frag = document.createDocumentFragment();
    if (daySep) {
      var d = document.createElement("div");
      d.className = "chat-day";
      d.textContent = dayLabel(r.ts);
      frag.appendChild(d);
    }
    var cls = rowClass(r);
    var item = document.createElement("div");
    item.className = "chat-msg " + cls;

    var meta = document.createElement("div");
    meta.className = "chat-meta";

    var t = document.createElement("span");
    t.className = "chat-ts";
    t.textContent = fmtTs(r.ts);
    meta.appendChild(t);

    var k = document.createElement("span");
    k.className = "chat-kind";
    k.textContent = rowKind(r);
    meta.appendChild(k);

    var act = document.createElement("span");
    act.className = "chat-act";
    act.textContent = String(r.action || "--").replace(/^pending_?/, "") || "ok";
    meta.appendChild(act);

    item.appendChild(meta);

    var body = document.createElement("div");
    body.className = "chat-body";
    body.textContent = String(r.reason || "").slice(0, 300);
    item.appendChild(body);

    var gt = gatesText(r);
    if (gt) {
      var gg = document.createElement("div");
      gg.className = "chat-gate";
      gg.textContent = gt;
      item.appendChild(gg);
    }

    frag.appendChild(item);
    return frag;
  }

  /** 空载：不是"坏了"，是"系统在跑但没货"。画一条流动的虚线波。 */
  function renderBusIdle(host) {
    var note = document.createElement("div");
    note.className = "chat-idle-note";

    var svg = svgEl("svg", {
      "class": "chat-idle-wave", viewBox: "0 0 200 26",
      preserveAspectRatio: "none", "aria-hidden": "true"
    });
    svg.appendChild(svgEl("path", {
      d: "M0 13 Q 12.5 2, 25 13 T 50 13 T 75 13 T 100 13 "
        + "T 125 13 T 150 13 T 175 13 T 200 13"
    }));
    note.appendChild(svg);

    var b = document.createElement("b");
    b.textContent = "总线空载";
    note.appendChild(b);
    note.appendChild(document.createTextNode(
      "系统在运行，当前没有决策输入\n（不是界面坏了）"));
    host.appendChild(note);
  }

  function renderBus(rows) {
    var host = $("flow-bus");
    if (!host) return;

    // 升序：最老在上，最新在下（聊天室方向）
    var asc = rows.slice().reverse().filter(function (r) {
      if (CHAT_FILTER === "all") return true;
      var cls = rowClass(r);
      if (CHAT_FILTER === "armed") return cls === "armed";
      if (CHAT_FILTER === "blocked") return cls === "blocked";
      return true;
    });

    if (!asc.length) {
      host.innerHTML = "";
      // 有数据但**当前筛选下没有**，与"整条总线没数据"是两件事：
      // 前者要告诉用户"换个筛选看看"，后者要告诉用户"系统在跑但没货"。
      if (CHAT_ROWS.length) {
        var none = document.createElement("div");
        none.className = "chat-idle-note";
        var nb = document.createElement("b");
        nb.textContent = "当前筛选下没有记录";
        none.appendChild(nb);
        none.appendChild(document.createTextNode(
          "换成「全部」可看到其余 " + CHAT_ROWS.length + " 条"));
        host.appendChild(none);
      } else {
        renderBusIdle(host);
      }
      var cnt0 = $("chat-count");
      if (cnt0) cnt0.textContent = CHAT_ROWS.length + " 条";
      return;
    }

    // 追底判断必须在**插入之前**做，否则插入后 scrollHeight 变了会误判
    var wasBottom = nearBottom(host);

    var appended = 0;
    var fresh = [];                 // 本轮真正**新到达**的行（喂给电弧）
    var needDay = !CHAT_LAST_DAY;
    asc.forEach(function (r) {
      var key = rowKey(r);
      if (CHAT_SEEN[key]) return;
      CHAT_SEEN[key] = 1;
      // 跨天要插一条分隔线
      var dk = dayKey(r.ts);
      var sep = needDay || dk !== CHAT_LAST_DAY;
      if (sep) {
        CHAT_LAST_DAY = dk;
        needDay = false;
      }
      host.appendChild(msgEl(r, sep));
      CHAT_ROWS.push(r);
      fresh.push(r);
      appended++;
    });

    var cnt = $("chat-count");
    if (cnt) cnt.textContent = CHAT_ROWS.length + " 条";

    if (appended) {
      trimChat();
      if (wasBottom) {
        scrollToBottom(true);
      } else {
        CHAT_UNREAD += appended;
        showJump();
      }
      /* ★ 首屏不打电弧：首次加载是**历史回填**，不是"新信号到达"。
       *   首屏放电弧等于每次刷新都谎报一次"刚刚有信号"。
       *   `CHAT_BOOTED` 在第一次 renderBus 结束时置位。 */
      if (CHAT_BOOTED) fireArcFor(fresh);
    }
    CHAT_BOOTED = true;
  }

  function resetChat() {
    var host = $("flow-bus");
    if (host) host.innerHTML = "";
    CHAT_ROWS = [];
    CHAT_SEEN = {};
    CHAT_LAST_DAY = "";
    hideJump();
  }

  function bindChat() {
    var host = $("flow-bus");
    if (host) {
      // 用户一滚回底部，药丸立刻消失（不然会出现"明明看到最新了还提示"）
      host.addEventListener("scroll", function () {
        if (nearBottom(host)) hideJump();
      }, { passive: true });
    }
    var jump = $("chat-jump");
    if (jump) {
      jump.addEventListener("click", function () { scrollToBottom(true); });
    }
    var filter = $("chat-filter");
    if (filter) {
      filter.addEventListener("click", function (ev) {
        var btn = ev.target && ev.target.closest ? ev.target.closest("button") : null;
        if (!btn) return;
        var f = btn.getAttribute("data-f");
        if (!f || f === CHAT_FILTER) return;
        CHAT_FILTER = f;
        Array.prototype.forEach.call(filter.querySelectorAll("button"), function (b) {
          b.classList.toggle("on", b === btn);
        });
        resetChat();
        if (LAST_ROWS.length) renderBus(LAST_ROWS);
      });
    }
  }

  /* ==================================================================
     定仓演算 · 可折叠横条
     ================================================================== */

  function renderSizing(rows) {
    var host = $("flow-sizing");
    if (!host) return;
    host.innerHTML = "";
    var items = [];
    rows.forEach(function (r) {
      if (!r.risk) return;
      try {
        var o = typeof r.risk === "string" ? JSON.parse(r.risk) : r.risk;
        (o.items || []).forEach(function (it) {
          if (it && it.stop_pct !== undefined) {
            it._ts = r.ts;
            items.push(it);
          }
        });
      } catch (e) { /* 坏行跳过，不猜 */ }
    });

    if (!items.length) {
      host.innerHTML = '<div class="fs-empty">定仓过程暂无数据：'
        + '`risk` 只在**采集到新计划**时写入。'
        + '最近没有新计划 → 这里就是空的（不是坏了）。</div>';
      var sz0 = $("flow-stamp");
      if (sz0) sz0.textContent = "暂无新计划";
      return;
    }

    items.slice(0, 4).forEach(function (it) {
      var card = document.createElement("div");
      card.className = "fs-card";

      var head = document.createElement("div");
      head.className = "fs-head";
      head.textContent = (it.kind || "未知形态") + "  ·  " + fmtTs(it._ts);
      card.appendChild(head);

      var line = document.createElement("div");
      line.className = "fs-line";
      line.innerHTML =
        '<b>' + num(it.capital).toFixed(1) + 'U</b> × <b>'
        + num(it.risk_pct).toFixed(1) + '%</b> = 预算 <b>'
        + num(it.risk_budget).toFixed(2) + 'U</b>';
      card.appendChild(line);

      var line2 = document.createElement("div");
      line2.className = "fs-line";
      line2.innerHTML =
        '止损 <b>' + num(it.stop_pct).toFixed(3) + '%</b> → 杠杆 <b>'
        + num(it.leverage).toFixed(1) + '×</b> → 装下 <b>'
        + num(it.risk_usd).toFixed(2) + 'U</b> → 实际 <b>'
        + num(it.risk_actual).toFixed(2) + 'U</b>';
      card.appendChild(line2);

      if (it.leverage_reason) {
        var why = document.createElement("div");
        why.className = "fs-why";
        why.textContent = String(it.leverage_reason).slice(0, 200);
        card.appendChild(why);
      }
      host.appendChild(card);
    });

    // 折叠状态下也要能看出"有没有新东西"：摘要写在按钮上
    var stamp = $("flow-stamp");
    if (stamp) {
      var it0 = items[0];
      stamp.textContent = "最新 " + fmtTs(it0._ts) + " · 预算 "
        + num(it0.risk_budget).toFixed(2) + "U · 止损 "
        + num(it0.stop_pct).toFixed(3) + "%";
    }
  }

  function bindSizing() {
    var sec = $("acct-sizing"), btn = $("sizing-toggle");
    if (!sec || !btn) return;
    btn.addEventListener("click", function () {
      var open = sec.classList.toggle("open");
      btn.setAttribute("aria-expanded", open ? "true" : "false");
    });
  }

  /* ==================================================================
     拉取
     ================================================================== */

  var BUSY = false;
  var LAST_ROWS = [];

  function refreshFlow() {
    if (BUSY) return;
    BUSY = true;
    var headers = {};
    var tk = token();
    if (tk) headers["X-Auth-Token"] = tk;
    var opt = { headers: headers, credentials: "same-origin" };

    /* ★ 两个接口一起取：决策流回答「出了什么信号」，
     *   扫描统计回答「没出信号是卡在哪一道闸」。少一个就只能显示「空转」。
     *   扫描统计失败**不许**拖垮整个塔 —— 用 catch 兜成 null。 */
    Promise.all([
      fetch("/api/trade/decisions?limit=200", opt)
        .then(function (r) { return r.ok ? r.json() : Promise.reject(r.status); }),
      fetch("/api/trade/scan_stats?limit=1", opt)
        .then(function (r) { return r.ok ? r.json() : { rounds: [] }; })
        .catch(function () { return { rounds: [] }; })
    ])
      .then(function (res) {
        var d = res[0];
        var rows = (d && d.decisions) || [];
        var round = ((res[1] && res[1].rounds) || [])[0] || null;
        rows.sort(function (a, b) { return num(b.ts) - num(a.ts); });
        LAST_ROWS = rows;
        renderTower(rows, round, (res[1] && res[1].live) || null);
        renderBus(rows);
        renderSizing(rows);
      })
      .catch(function (e) {
        var stamp = $("flow-stamp");
        if (stamp) stamp.textContent = "取数失败 " + e;
        // 失败也要画塔：8 条通道照常显示，状态是「未知」而不是消失。
        renderTower([], null, null);
      })
      .then(function () { BUSY = false; });
  }

  function boot() {
    bindChat();
    bindSizing();
    refreshFlow();
    setInterval(refreshFlow, REFRESH_MS);
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", boot);
  } else {
    boot();
  }
})();

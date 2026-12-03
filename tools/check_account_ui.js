#!/usr/bin/env node
/**
 * 账户流场 · 持仓体 / 保护气场 / 请求谱 的不变量自检。
 *
 * 用法：node tools/check_account_ui.js
 *
 * 为什么要有它
 * ------------
 * 这三块 UI 的**核心不是画得好看，是「看不见的状态」必须看得见**：
 *   · 持仓裸奔 vs 被保护 —— 以前画面上**完全一样**；
 *   · 半保护 —— 以前根本不存在这个概念，而它比没保护更危险
 *     （看起来像保护了）；
 *   · 请求谱 —— 以前只有逐条流水，看不出「系统在跑什么」。
 *
 * 所以本工具查的不是像素，是**判据**：
 *   1. 保护性挂单必须用 `reduce_only`（交易所真值）判，
 *      **不许**用 `purpose === "止损"`（从 client_id 前缀猜的，
 *      provenance.py 自己注明「只用于显示，不参与任何判定」）。
 *   2. 半保护必须在护盾上**看得出缺口**（边数 = round(frac*6)），
 *      画成完整六边形 = 撒谎。
 *   3. 「无保护」角标必须**常驻**，不许用定时器闪一下。
 *   4. 请求谱的时间轴不许撒谎：空秒要补桶、乱序要丢弃。
 *   5. 四个新渲染函数必须真的被 `draw()` 调到（定义但零调用 = 死代码）。
 */
"use strict";

const fs = require("fs");
const path = require("path");

const ROOT = path.resolve(__dirname, "..");
const JS = path.join(ROOT, "ai_trader/web/static/account.js");
const CSS = path.join(ROOT, "ai_trader/web/static/account.css");
const HTML = path.join(ROOT, "ai_trader/web/templates/dash_account.html");

const js = fs.readFileSync(JS, "utf8");
const css = fs.readFileSync(CSS, "utf8");
const html = fs.readFileSync(HTML, "utf8");

let bad = 0;
let checks = 0;
function ok(cond, msg, detail) {
  checks++;
  if (cond) {
    console.log("  ✅ " + msg);
  } else {
    bad++;
    console.log("  ❌ " + msg + (detail ? "\n       " + detail : ""));
  }
}
function has(hay, needle, msg) {
  ok(hay.indexOf(needle) >= 0, msg, "找不到: " + needle);
}
function hasNot(hay, needle, msg) {
  ok(hay.indexOf(needle) < 0, msg, "不该出现: " + needle);
}

console.log("=".repeat(78));
console.log("账户流场 · 持仓 / 保护 / 请求谱 自检");
console.log("=".repeat(78));

/* 取一个函数的函数体（到下一个顶层 "  function " 为止） */
function body(fnName) {
  const i = js.indexOf("function " + fnName + "(");
  if (i < 0) return "";
  const j = js.indexOf("\n  function ", i + 10);
  return js.slice(i, j < 0 ? js.length : j);
}

console.log("\n[1] 判据：保护性挂单 = reduce_only（不是猜出来的 purpose）");
const po = body("protectOrders");
ok(po.length > 0, "protectOrders 存在");
has(po, "reduce_only", "按 reduce_only 判定");
hasNot(po, 'purpose === "止损"', "不用 purpose 做判定（它是猜的）");
has(body("openPosition"), "protectName", "侧栏里 purpose 只用来起名字");

console.log("\n[2] 半保护必须看得出缺口");
const sh = body("drawShield");
has(sh, "Math.round(cov.frac * 6)", "护盾边数 = round(覆盖率 × 6)");
has(sh, "未保护 ", "把未保护百分比写出来");
has(sh, "edges", "只点亮覆盖到的边（不是整圈）");
has(sh, "noprotEl.classList.remove", "无保护时显示角标");
ok(sh.indexOf("setTimeout") < 0 && sh.indexOf("setInterval") < 0,
   "角标不用定时器（常驻，不是闪一下）");

console.log("\n[3] 请求谱：时间轴不许撒谎");
const sp = body("spectrumPush");
has(sp, "SPECTRUM.push({ t: last.t + 1 + g, m: {} })", "空秒补空桶");
has(sp, "return", "乱序时直接丢弃（不许把时间轴画乱）");
has(sp, "shift()", "窗口封顶 120 秒（超了丢最旧）");
has(body("visibleRecs"), "specFilter", "图例点选后过滤证据带");

console.log("\n[4] 四个新渲染层必须真的被调用（定义但零调用 = 死代码）");
const draw = body("draw");
["drawHeartbeat", "drawPositions", "drawShield", "drawSpectrum"].forEach(
  function (f) {
    has(draw, f + "(now)", f + " 在 draw() 里被调用");
  });
has(body("ingestEvent"), "spectrumPush(rec)", "事件入谱接到 ingestEvent");

console.log("\n[5] 不推断：算不出来就显示占位");
has(body("openPosition"), '"无行情"', "没有 mark 时显示「无行情」，不拿 entry 冒充");
has(body("posGeom"), "liq_price", "强平价来自 snapshot.liq_price");
has(body("posGeom"), "entry", "杆长来自 entry→mark 的真实位移");

console.log("\n[6] DOM 契约（JS 取不到的 id = 整块静默失效）");
[["acct-spectrum-canvas", "请求谱画布"],
 ["acct-spectrum-legend", "请求谱图例"],
 ["acct-spectrum-rate", "请求谱速率"],
 ["acct-noprot", "无保护角标"],
 ["acct-protect", "HUD 保护一栏"]].forEach(function (p) {
  has(html, 'id="' + p[0] + '"', "HTML 有 " + p[0] + "（" + p[1] + "）");
  has(js, '"' + p[0] + '"', "JS 取了 " + p[0]);
});

console.log("\n[7] 样式契约");
["#acct-spectrum", "#acct-spectrum-canvas", "#acct-spectrum-legend",
 "#acct-spectrum-rate", ".spec-k", "#acct-noprot", ".side-sec"].forEach(
  function (sel) {
    has(css, sel, "CSS 有 " + sel);
  });

console.log("\n[8] 性能：请求谱只在新事件时重建图例（不许每帧 innerHTML）");
has(body("drawSpectrum"), "specSig", "图例用签名短路");
has(body("drawSpectrum"), "specLegend.textContent = \"\"", "只在签名变化时清空重建");

console.log("\n[9] 现价：位置 / 来源诚实性 / 动效重启动");
[
  ["acct-px", "现价容器"],
  ["acct-px-k", "现价标签"],
  ["acct-px-v", "现价数值"],
  ["acct-px-d", "现价增量"]
].forEach(function (p) {
  has(html, 'id="' + p[0] + '"', "HTML 有 " + p[0] + "（" + p[1] + "）");
  has(js, '"' + p[0] + '"', "JS 取了 " + p[0]);
});
/* ★ 位置：必须在「已连接」chip 之前 —— 用户明确要求放在它左边。
   用「两者在 HTML 里的下标」判定，不靠 CSS 顺序猜。 */
(function () {
  var iConn = html.indexOf('id="acct-chip-conn"');
  var iPx = html.indexOf('id="acct-px"');
  ok(iPx > 0 && iConn > 0 && iPx < iConn,
     "现价在「已连接」之前（DOM 顺序 = 视觉左侧）",
     "acct-px@" + iPx + " / acct-chip-conn@" + iConn);
})();
/* ★ 来源诚实性：现价只允许 mark（持仓）→ 限价单价格，
   **不许**退回 entry / liq_price / 余额 —— 那是别的语义，冒充现价就是撒谎。 */
(function () {
  var b = body("currentPrice");
  ok(/mark/.test(b), "现价优先取持仓 mark");
  ok(/orders/.test(b), "无持仓时退回挂单价格");
  ok(!/entry/.test(b), "现价**不许**退回 entry（成交价 ≠ 现价）");
  ok(!/liq_price/.test(b), "现价**不许**退回强平价");
  ok(!/balance|equity|available/.test(b), "现价**不许**退回账户金额字段");
})();
has(body("refreshPrice"), "cur.src === \"order\"",
    "无持仓时标签改成「挂单价」（标注来源，不冒充现价）");
/* ★ 动效：同一帧内连续两次变化必须都能重启动画 → 必须有强制 reflow。
   去掉它的话浏览器会合并 class 变化，第二次跳动不闪（看起来像卡住了）。 */
has(body("refreshPrice"), "void el.offsetWidth",
    "挂 px-tick 前强制 reflow（否则连续两次变化只闪一次）");
has(body("refreshPrice"), "px-tick", "变化时挂 px-tick 触发动画");
has(body("refreshPrice"), "className = cls", "价格不变时清掉上色（不许残留涨跌色）");
has(css, "@keyframes acctPxPop", "有数字弹出动画");
has(css, "@keyframes acctPxSweep", "有扫光动画");
has(css, "@keyframes acctPxRing", "有光环扩散动画");
has(css, ".px-up", "涨用青色");
has(css, ".px-down", "跌用琥珀色");
/* ★ 可读性：价格数字必须比正文大得多、且等宽（跳动时不抖）。 */
has(css, "#acct-status .acct-px .px-v", "现价数值有独立样式");
has(css, "font-variant-numeric: tabular-nums", "现价等宽数字（跳动不抖）");
ok(/px-v\s*\{[^}]*font-size:\s*3[0-9]px/.test(css),
   "现价字号 ≥30px（用户要求：字号大一些）");
/* ★ 底衬：画布上的价格标记必须有底板，否则压在高频流场上读不清。 */
has(body("txtPlate").length ? js : js, "function txtPlate", "有带底衬的文字绘制助手");
ok(/txtPlate\(ctx,\s*"☠ "/.test(js), "强平价标记用了底衬");
ok(/txtPlate\(ctx,\s*fx\(num\(p\.entry/.test(js), "entry→mark 标记用了底衬");

/* ============================================================
   组 10 · 信号电弧（UI-BUS-A）
   ============================================================
   电弧是个**覆盖层**，这类东西出错的代价不对称：
   画得难看只是丑，抢了交互就是不能用，谎报"刚有信号"就是误导。
   所以这里查的不是画得好不好，是那四条约束有没有被守住。

   另外查一条纯逻辑不变量：**锯齿折线的端点抖动必须为 0**。
   端点抖了，电弧就和塔/消息错开 —— 看起来像渲染 bug，
   而且会让人以为信号落到了**错误的那一条**上。 */
(function () {
  console.log("\n【组 10】信号电弧（总线通电的视觉）");
  const flowJs = fs.readFileSync(
    path.join(ROOT, "ai_trader/web/static/account_flow.js"), "utf8");
  const flowCss = fs.readFileSync(
    path.join(ROOT, "ai_trader/web/static/account_flow.css"), "utf8");

  has(flowJs, 'id: "acct-arc"', "电弧层被创建（#acct-arc）");
  has(flowCss, "#acct-arc", "电弧层有样式");
  /* ★ 约束 1：绝不能抢交互
   *
   * ★★ 这里必须**块级**判定，不能全文件搜字符串 —— 我第一版就是这么写的，
   *    结果被自己的变异测试打回：CSS 顶部那段说明注释里本来就写着
   *    `pointer-events: none`（讲道理用的），于是把真规则改成 auto 之后
   *    `/pointer-events:\s*none/.test(css)` 仍然命中注释 → 闸照样全绿。
   *    这正是本项目反复栽的那个形状：**门禁只能查它被写出来查的东西**，
   *    而"文档里提到了"和"代码里做了"是两件事。
   *    现在先把 `#acct-arc { ... }` 那段规则抠出来，只在段内找。 */
  (function () {
    const m = flowCss.match(/#acct-arc\s*\{([^}]*)\}/);
    const blob = m ? m[1] : "";
    ok(/pointer-events:\s*none/.test(blob),
       "电弧层 pointer-events:none（绝不挡住聊天流的滚动与点击）",
       "判定范围仅限 #acct-arc 规则块，不匹配说明注释");
  })();
  ok(/#acct-wrap\s*\{[^}]*position:\s*relative/.test(flowCss),
     "#acct-wrap 建立了定位上下文（否则电弧按错误坐标画）");
  /* ★ 约束 2：节流 */
  has(flowJs, "ARC_MIN_GAP", "有节流常量（一轮几十条不会同时打几十道弧）");
  ok(/now - ARC_LAST_MS < ARC_MIN_GAP/.test(flowJs), "节流判据真的被用上");
  /* ★ 约束 3：首屏不打 */
  has(flowJs, "CHAT_BOOTED", "有首屏标记");
  ok(/if \(CHAT_BOOTED\) fireArcFor\(fresh\)/.test(flowJs),
     "首屏（历史回填）不许打电弧 —— 否则每次刷新都谎报一次「刚有信号」");
  /* ★ 约束 4：一轮只挑语义最高的一条 */
  has(flowJs, "ARC_PRIORITY", "有语义优先级（在管 > 被拦 > 其他 > 观望）");
  has(flowJs, "function fireArcFor", "有按优先级挑一条的入口");
  /* ★ 可访问性：前庭敏感用户 */
  ok(/prefers-reduced-motion[\s\S]{0,400}#acct-arc\s*\{\s*display:\s*none/.test(flowCss),
     "prefers-reduced-motion 下整层不显示",
     "用 display:none 而不是 animation:none —— 后者会把路径冻在 opacity 1，留下静止锯齿");
  /* ★ 端点必须精确：锯齿的抖动幅度按 sin(t·π) 收放，两端为 0 */
  has(flowJs, "Math.sin(t * Math.PI)", "抖动幅度两端收放（电弧形状，不是直线）");
  ok(/if \(i === segs\) jitter = 0/.test(flowJs),
     "落点抖动强制为 0（否则电弧指向错误的那条消息）");
  ok(/M " \+ x\.toFixed\(1\)/.test(flowJs), "起点抖动为 0");
})();

/* ==========================================================================
 * 组 11 · 光条可抓性（2026-12-04 用户投诉两条）
 *
 *   「每个账户事件停下来的区域太小了，且 tooltip 字体太小！」
 *
 *   这两条都是**手感问题，但能写成硬判据**：
 *     · 命中带必须有明确的最小宽度，且必须比光条本身（2.1px）宽得多 ——
 *       否则就是要求用户拿鼠标打靶；
 *     · tooltip 字号必须 ≥ 13px —— 11px 在深色流场背景上读不动；
 *     · 光标下的那一条必须**停住**，否则"抓到"这件事在物理上不成立。
 *
 *   ★ 判定方式同组 10：抠出函数体再在体内找，不在全文件搜字符串。
 *     因为注释里也会出现 "band = 9" 这种说明，全文件搜会被自己的文档骗过。
 * ========================================================================== */
(function () {
  function bodyOf(name) {
    const m = js.match(new RegExp("function\\s+" + name + "\\s*\\([^)]*\\)\\s*\\{"));
    if (!m) return "";
    let i = m.index + m[0].length, depth = 1;
    while (i < js.length && depth > 0) {
      const ch = js[i];
      if (ch === "{") depth++;
      else if (ch === "}") depth--;
      i++;
    }
    return js.slice(m.index, i);
  }

  const hitBody = bodyOf("hitTestRibs");
  ok(hitBody.length > 0, "能定位 hitTestRibs 函数体");
  const bandM = hitBody.match(/band\s*=\s*(\d+)/);
  const band = bandM ? parseInt(bandM[1], 10) : 0;
  ok(band >= 8, "光条命中带 ≥ ±8px（原 ±4px 等于要求用户打靶）", "实测 band=" + band);
  ok(/y\s*>=\s*r\.y\s*-\s*band/.test(hitBody) && /y\s*<=\s*r\.y\s*\+\s*band/.test(hitBody),
     "命中带真的被用在 y 判据里（不是只定义不用）");

  const ttBody = bodyOf("drawTooltip");
  ok(ttBody.length > 0, "能定位 drawTooltip 函数体");
  const fsM = ttBody.match(/FS\s*=\s*(\d+)/);
  const fs2 = fsM ? parseInt(fsM[1], 10) : 0;
  ok(fs2 >= 13, "tooltip 字号 ≥ 13px（原 11px 读不动）", "实测 FS=" + fs2);
  ok(new RegExp("ctx\\.font\\s*=\\s*FS\\s*\\+").test(ttBody),
     "字号变量真的被用在 ctx.font 里（不是只定义不用）");
  const lhM = ttBody.match(/LH\s*=\s*(\d+)/);
  ok(lhM && parseInt(lhM[1], 10) >= 18,
     "行高随之放宽（字号变大了行高不跟着变会挤成一条）",
     "实测 LH=" + (lhM ? lhM[1] : 0));

  /* 光标下的光条必须停住，否则"抓得住"是假的 */
  const stepBody = bodyOf("stepSim");
  ok(/hovered\s*&&\s*hovered\.rec\s*===\s*rib\.rec/.test(stepBody),
     "光标压住的那条不推进（停了才读得到 tooltip）");
  ok(/S\.mouse\s*=\s*\{\s*x:\s*p\.x,\s*y:\s*p\.y\s*\}/.test(js),
     "onMove 每帧记录光标位置（stepSim 依赖它）");
})();

/* ==========================================================================
 * 组 12 · 口径：本轮 vs 全历史（CAL-1，2026-12-04）
 * --------------------------------------------------------------------------
 * 用户原话：「为什么策略只有下跌三引线在管，其他都是卡在外？」
 *
 * 查下去三件事都出在**观测面**上，而且都不报错：
 *   ① `stats` 来自 `detect_all`，而 `PlanSource` 的 `LOOKBACK_15M=None`
 *      → 每轮扫**全历史**（62 天 / 6000 根 15m）。`三引线:ok=721` 是
 *      62 天累计，**不是本轮**。
 *   ② `scanReason` 只按「包含通道名」筛，于是 `ok`（命中）也参选，
 *      而它是**最大**的那个 —— 塔上写「卡在 命中 721 次」，
 *      读起来像在干活，实际一条都没落库。
 *   ③ `本轮:` 流水键若混进拒绝原因排名，会在「本轮确实没有拒绝」时
 *      顶替真正的闸门。
 *
 * 这三条都不会让任何 Python 测试变红，也不会报错 —— 只能靠这一组盯。
 * ========================================================================== */
console.log("\n【组 12】口径：本轮 vs 全历史不许互相冒充");
(function () {
  const FLOW = path.join(ROOT, "ai_trader/web/static/account_flow.js");
  const flow = fs.readFileSync(FLOW, "utf8");

  /* 判定方式同组 10/11：抠出函数体再在体内找，不在全文件搜字符串
     （注释里也写着 `ok` / `本轮:`，全文件搜会被自己的文档骗过）。 */
  function bodyOf2(name) {
    const m = new RegExp("function\\s+" + name + "\\s*\\(").exec(flow);
    if (!m) return "";
    const start = m.index;
    let depth = 0, seen = false;
    for (let i = start; i < flow.length; i++) {
      const c = flow[i];
      if (c === "{") { depth++; seen = true; }
      else if (c === "}") { depth--; if (seen && depth === 0) return flow.slice(start, i + 1); }
    }
    return flow.slice(start);
  }

  const reason = bodyOf2("scanReason");
  ok(reason.length > 0, "能定位 scanReason 函数体");
  ok(/NOT_A_REASON\[tail\]/.test(reason),
     "scanReason 用白名单排除「不是拒绝原因」的键（ok / 命中）",
     "没有这一步时，塔上会把「命中 721」写成拒绝原因");
  ok(/indexOf\("本轮:"\)\s*===\s*0/.test(reason),
     "scanReason 排除 本轮: 流水键（它是流水，不是闸门）");

  const nm = /var\s+NOT_A_REASON\s*=\s*\{([^}]*)\}/.exec(flow);
  ok(!!nm, "能定位 NOT_A_REASON 定义");
  if (nm) {
    ok(/\bok\s*:\s*1\b/.test(nm[1]),
       "NOT_A_REASON 明确包含 ok（形态命中不是拒绝）", nm[1].trim());
  }

  /* 本轮落库必须单独取：ok 是全历史，拿它当本轮信号数会得出
     「721 个信号被卡住」的错觉。 */
  const radd = bodyOf2("scanRoundAdded");
  ok(radd.length > 0, "存在 scanRoundAdded（本轮落库的唯一来源）");
  ok(/indexOf\("本轮:"\)\s*!==\s*0/.test(radd),
     "scanRoundAdded 只看 本轮: 键（不许读全历史）");
  ok(/"落库"/.test(radd), "scanRoundAdded 只统计 `落库` 尾键");

  /* 文案：全历史与本轮必须分开写，否则数字对了也会被读错 */
  ok(/全历史卡在/.test(flow),
     "空转状态文案标明「全历史卡在」（不是「本轮卡在」）");
  ok(/本轮落库\s*=/.test(flow), "tooltip 单独给出「本轮落库」");
  ok(/不是本轮/.test(flow), "tooltip 明确写「ok 是全历史、不是本轮」");
})();

console.log("\n【组 13】权益轨迹：24h 档必须有历史回填（CAL-2）");
(function () {
  /* 用户原话：「权益轨迹怎么没有曲线出来，手工都亏了好几笔了！」
   *
   * 面板上摆着 60s / 5m / 1h / 24h 四档，而 `EQ` 只在**页面存活期间**
   * 增长 —— 页面开 10 分钟，1h 和 24h 两档就永远补不出数据。
   * 他手工亏的那几笔（105.42 → 94.89）发生在几小时前，正好落在这个
   * 「结构上看不到」的区间里。
   *
   * 库里的 `equity` 表一直有采样（6 秒一个点，24h 约 1.4 万点），
   * 同一个 poller、同一个价源，所以回填不是插值也不是外推。
   */
  ok(/function\s+seedEquity\s*\(/.test(js), "存在 seedEquity（历史采样回填）");
  ok(/\/api\/trade\/equity\?limit=/.test(js),
     "回填真的去读 /api/trade/equity（不是自己造点）");

  const seed = body("seedEquity");
  ok(seed.length > 0, "能定位 seedEquity 函数体");
  ok(/X-Auth-Token/.test(seed), "回填带鉴权头（不带会 401，静默无数据）");
  ok(/t\s*<\s*cut/.test(seed), "回填只收本档窗口内的点（越界会把坐标拉坏）");
  ok(/\.sort\(/.test(seed), "合并后按 ts 排序（eqSamples 依赖升序）");
  ok(/_eqSeedBusy/.test(seed) && /_eqSeedFor/.test(seed),
     "有「已补过/正在补」标记（否则每帧都发请求）");
  ok(/console\.error/.test(seed), "回填失败必须留痕，不许静默");

  const tg = body("toggleEq");
  ok(/seedEquity\(S\.eqRange\)/.test(tg),
     "打开面板就回填当前档（这是用户点开的那一下）");
  /* ★ 必须数**调用点数**：只搜全文件的话，`toggleEq` 里那一次会把
   *   换档按钮那次顶住 —— 删掉后者测试照样绿（第一次就是这么放过去的）。 */
  const seedCalls = (js.match(/seedEquity\(S\.eqRange\)/g) || []).length;
  ok(seedCalls >= 2, "换档按钮也回填（两处调用：打开 + 切档）",
     "实测只有 " + seedCalls + " 处调用");

  /* 平线必须说人话：一条居中直线和「没数据」在视觉上完全同形 */
  ok(/一笔没变|无变化/.test(js), "窗口内权益无变化时有显式文案");
  ok(/flat\s*=\s*\(mx\s*-\s*mn\)\s*<\s*1e-9/.test(js),
     "用 flat 标记区分「平的」与「没数据」");
})();

console.log("\n" + "-".repeat(78));
/* ★★ 2026-12-04：组 13 第一次写进来时，结尾写成 `});` 而不是 `})();`
 *   —— 函数定义了但**从来没被调用**，于是它一项都没跑，而脚本照样打印
 *   「✅ 全部成立（13 组）」。
 *
 *   空跑的门禁比没有门禁更危险：它给出的是「已经验过了」的错觉。
 *   这里加一条总断言数地板值 —— 任何一组被写成空跑、或者被整块删掉，
 *   总数掉下来就立刻变红。
 */
const MIN_CHECKS = 105;
if (checks < MIN_CHECKS) {
  bad++;
  console.log("❌ 断言总数 " + checks + " < 地板值 " + MIN_CHECKS +
              " —— 有组没跑（写成 `});` 而不是 `})();`？）");
}
console.log("共 " + checks + " 项断言");
if (bad) {
  console.log("❌ " + bad + " 项不成立");
  process.exit(1);
}
console.log("✅ 全部成立（" + 13 + " 组）");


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
function ok(cond, msg, detail) {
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

console.log("\n" + "-".repeat(78));
if (bad) {
  console.log("❌ " + bad + " 项不成立");
  process.exit(1);
}
console.log("✅ 全部成立（" + 9 + " 组）");

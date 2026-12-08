/* 策略塔状态行的行为闸（2026-12-08）。
 *
 * ★ 为什么要有这个文件：
 *   这次的事故是「2 张单被显示成在管 69 单」。而它**跑不进 pytest**
 *   —— renderTower 要 DOM、要画布。所以第一版测试只能断言
 *   「源码里有没有某个字符串」，那是假测试：
 *     · 逻辑改成等价但写法不同 → 绿（漏报）
 *     · 把 bug 原样改回来          → 也可能绿（漏报）
 *   实测变异验证就把这个缺陷暴露了（4 条变异只抓住 2 条）。
 *
 *   所以把「状态行文字」和「全历史原因的说明」抽成了 account_flow.js
 *   里的纯函数 `stateLineText` / `whyHint`，由本文件用 vm 真跑断言。
 *   纯函数不碰 DOM，也不需要画布。
 */

const fs = require("fs");
const path = require("path");
const vm = require("vm");

const ROOT = path.resolve(__dirname, "..");
const SRC = path.join(ROOT, "ai_trader", "web", "static", "account_flow.js");

let failures = 0;
function check(ok, label, extra) {
  if (ok) {
    console.log("  ✅ " + label + (extra ? "（" + extra + "）" : ""));
  } else {
    failures++;
    console.log("  ❌ " + label + (extra ? "（" + extra + "）" : ""));
  }
}

/* ---------- 从 account_flow.js 里把纯函数抠出来执行 ----------
 *
 * 不 require 整个文件：它启动时会绑定 DOM（`boot()`），没有 document
 * 就抛。这里只截出两个纯函数的定义体，单独求值。
 * 这样测的是**仓库里真实的源码**，不是复制的副本。
 */
function extractFn(src, name) {
  const start = src.indexOf("function " + name + "(");
  if (start < 0) throw new Error("找不到函数：" + name);
  let i = src.indexOf("{", start);
  let depth = 0;
  for (let k = i; k < src.length; k++) {
    const ch = src[k];
    if (ch === "{") depth++;
    else if (ch === "}") {
      depth--;
      if (depth === 0) return src.slice(start, k + 1);
    }
  }
  throw new Error("函数未闭合：" + name);
}

const src = fs.readFileSync(SRC, "utf8");
const box = {};
vm.createContext(box);
// `isCounterKey` 依赖两个模块级常量（NOT_A_REASON 表 + COUNTER_SUFFIX
// 正则），必须一起求值 —— 少求一个就是 ReferenceError。
for (const pat of [/var NOT_A_REASON = \{[^}]*\};/,
                   /var COUNTER_SUFFIX = \/[^;]*;/]) {
  const hit = src.match(pat);
  if (!hit) throw new Error("抠不到模块级常量：" + pat);
  vm.runInContext(hit[0], box, { filename: "account_flow.js:const" });
}
for (const name of ["stateLineText", "whyHint", "isCounterKey"]) {
  vm.runInContext(extractFn(src, name), box, { filename: "account_flow.js:" + name });
}
const stateLineText = box.stateLineText;
const whyHint = box.whyHint;
const isCounterKey = box.isCounterKey;
if (typeof stateLineText !== "function" || typeof whyHint !== "function"
    || typeof isCounterKey !== "function") {
  throw new Error("纯函数没有暴露出来");
}

console.log("");
console.log("【1 · 在管单数：三态，不许两态】");

/* ★ 这次事故的核心：2 张单显示成 69 张。
 *   断言「有在管时说的是真实单数」，而不是决策行数。 */
check(stateLineText(2, 0, false, null) === "在管 2 单",
      "★ 有 2 张在管就说 2 单（不是决策行数的 69）",
      stateLineText(2, 0, false, null));

check(stateLineText(0, 0, false, null) === "无在管",
      "0 张就说「无在管」", stateLineText(0, 0, false, null));

/* ★ 关键：null = 不知道。
 *   把「查不到」显示成「没有」，和把 2 张显示成 69 张是同一个病。 */
const unknown = stateLineText(null, 0, false, null);
check(unknown === "在管 ?",
      "★ 读不到时显示「在管 ?」（不知道），不许显示 0", unknown);
check(unknown.indexOf("0") < 0,
      "★ 不知道时界面里连一个 0 都不该出现", unknown);
check(stateLineText(undefined, 0, false, null) === "在管 ?",
      "undefined 也按「不知道」处理（老接口没有 live 字段）");

/* 被拦次数仍是可重复计数 —— 它数的是「拦了几次」，不是单数。 */
check(stateLineText(0, 7, false, null) === "被拦 7 次",
      "没有在管但有被拦 → 说被拦次数", stateLineText(0, 7, false, null));
check(stateLineText(3, 7, false, null) === "在管 3 单",
      "★ 有在管单时，被拦次数不许盖过真实单数",
      stateLineText(3, 7, false, null));

console.log("");
console.log("【2 · 全历史原因：必须自己说清不能比较方向】");

/* ★ 用户实测的误读：下跌那格写「全历史卡在 非内包」、上涨写「在管」，
 *   于是他推断「下跌被非内包卡住了、上涨没有」。而实测两侧的主导
 *   拒绝原因完全一样（not_inside_bar：1083 vs 1160）。 */
const hint = whyHint({ label: "非内包", n: 1083 });
check(hint.indexOf("非内包") >= 0, "说明里带上了具体原因", hint.slice(0, 40));
check(hint.indexOf("1083") >= 0, "说明里带上了次数");
check(hint.indexOf("不能用来比较") >= 0,
      "★ 明确写出「不能用来比较」—— 少这一句，下次还会有人这样推断");
check(hint.indexOf("同一套形态判据") >= 0,
      "并给出了理由：两条方向用的是同一套判据");

check(whyHint(null) === "", "没有原因时不给说明（不编空话）");

/* 空转状态下必须把这句说明挂上去，否则用户还是只能看到那半句。 */
const idleTxt = stateLineText(0, 0, true, { label: "非内包", n: 1083 });
check(idleTxt === "全历史卡在 非内包", "空转时的主文案保持原样", idleTxt);


console.log("");
console.log("【3 · 计数键不许被当成拒绝原因】");

/* ★★ 2026-12-09 生产实测：策略塔上真的出现了这两行
 *      「全历史卡在 合计扫描总数」
 *      「全历史卡在 扫描总数」
 *   break_support 的统计键全是计数（扫描总数/候选），一个都不是闸门。
 *   而旧规则只排除了 ok / 命中 —— 于是最大的那个计数被当成拒绝原因。 */
check(isCounterKey("跌破左侧支撑回撤挂单:扫描总数") === true,
      "★ 扫描总数 是计数，不许当拒绝原因");
check(isCounterKey("跌破左侧支撑回撤挂单:合计扫描总数") === true,
      "★ 合计扫描总数 是计数，不许当拒绝原因");
check(isCounterKey("跌破左侧支撑回撤挂单:候选") === true,
      "候选 是计数，不许当拒绝原因");
check(isCounterKey("跌破左侧支撑回撤挂单:合计候选") === true,
      "合计候选 是计数，不许当拒绝原因");
check(isCounterKey("下跌三引线:ok") === true, "ok 仍然排除（CAL-1 的老账）");
check(isCounterKey("下跌三引线:命中") === true, "命中 仍然排除");
/* 本轮流水的「落库」尾段不在计数后缀里，也不在表里 ——
 * 而它是**每轮都写**的小计数。不排除它，真正的主导闸就会被
 * 一堆「落库 1」挤下去（CAL-1 就是这类误读）。 */
check(isCounterKey("本轮:下跌三引线:落库") === true,
      "★ 本轮: 前缀的流水一律不参选");
check(isCounterKey("本轮:下跌三引线:候选") === true,
      "本轮: 前缀即使尾段像计数也不参选");

/* 真的拒绝原因一个都不能被误排除 —— 否则通道永远显示「空转」。 */
const realReasons = ["not_inside_bar", "wick_too_short", "outside_window",
                     "no_tag", "trend_wrong_side", "ref_too_far"];
realReasons.forEach(function (r) {
  check(isCounterKey("下跌三引线:" + r) === false,
        "拒绝原因 " + r + " 必须仍参选");
});
console.log("");
console.log("-".repeat(64));
if (failures === 0) {
  console.log("✅ 策略塔状态行全部成立");
  process.exit(0);
}
console.log("❌ " + failures + " 项不成立");
process.exit(1);

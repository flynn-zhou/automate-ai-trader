#!/usr/bin/env node
/* 执行链路（EXEC-FLOW）渲染闸 —— 用最小 DOM 桩跑真实渲染代码。
 *
 * ★ 为什么要有它（而不是靠截图）：
 *   这块面板的错法全是"静默"的：
 *     · 折叠逻辑写反 → 5 条全展开，区域挤爆（用户第一版投诉的就是这个）
 *     · `cardHtml` 抛异常 → 被 `.catch` 吞掉 → 页面**空白**
 *       （本次真踩到了：`openSet.has` 调在普通对象上，render 抛 TypeError，
 *         页面全白、控制台一声不响，看起来跟"还没有计划"一模一样）
 *     · 方向/时间渲染成 "undefined" → 看着像有数据，其实没有
 *   这三类都不会让任何 Python 测试变红，也不会报错。
 *
 *   所以判据不是"像不像"，而是"**渲染出来的字符串里有没有该有的东西**"。
 *
 * ★ 两轮场景：默认只展开前 3 条，所以"终态"和"无期限"不可能同屏出现，
 *   一轮场景看不全 —— 必须换一份数据再渲染一次。
 *
 * 用法：node tools/check_execflow_ui.js
 */
"use strict";

const fs = require("fs");
const path = require("path");
const vm = require("vm");

const SRC = path.join(__dirname, "..", "ai_trader", "web", "static",
                     "account_execflow.js");

let failures = 0;
function ok(name, extra) {
  console.log("  ✅ " + name + (extra ? "（" + extra + "）" : ""));
}
function bad(name, extra) {
  failures++;
  console.log("  ❌ " + name + (extra ? "（" + extra + "）" : ""));
}
function check(cond, name, extra) {
  cond ? ok(name, extra) : bad(name, extra);
}

/* ------------------------------------------------------------ DOM 桩 */

function makeEl(id) {
  return {
    id: id,
    _html: "",
    _attrs: {},
    textContent: "",
    className: "",
    style: {},
    get innerHTML() { return this._html; },
    set innerHTML(v) { this._html = String(v); },
    setAttribute(k, v) { this._attrs[k] = String(v); },
    getAttribute(k) {
      return Object.prototype.hasOwnProperty.call(this._attrs, k) ? this._attrs[k] : null;
    },
    addEventListener() {},
    appendChild() {},
    insertBefore() {},
    remove() {},
    querySelector() { return null; },
    querySelectorAll() { return []; },
    closest() { return null; },
  };
}

const B = 1796297600000;

function step(k, ts, okk, label, detail) {
  return { k: k, ts: ts, ok: okk, label: label, detail: detail || "" };
}

/* 用一份数据渲染一次，返回 #xf-list 的 innerHTML。
   每次都是全新的 vm 上下文 + 全新 DOM 桩，互不污染。 */
async function renderOnce(items) {
  const els = {
    "acct-root": makeEl("acct-root"),
    "xf-list": makeEl("xf-list"),
    "xf-dot": makeEl("xf-dot"),
    "xf-sub": makeEl("xf-sub"),
    "xf-stats": makeEl("xf-stats"),
  };
  els["acct-root"].setAttribute("data-token", "test");

  const payload = { now: B, max_attempts: 12, items: items };

  /* 时间必须可构造：渲染里用 `new Date(ms)` 格式化时间戳 */
  function FakeDate() {
    const args = Array.prototype.slice.call(arguments);
    return new (Function.prototype.bind.apply(Date, [null].concat(args)))();
  }
  FakeDate.now = () => B;

  const sandbox = {
    console: console,
    setTimeout: (fn) => { fn(); return 0; },
    setInterval: () => 0,
    clearInterval: () => {},
    Date: FakeDate,
    Promise: Promise,
    document: {
      readyState: "complete",
      hidden: false,
      getElementById: (id) => els[id] || null,
      createElement: (tag) => makeEl("_" + tag),
      addEventListener: () => {},
    },
    window: {
      addEventListener: () => {},
      innerWidth: 1920,
      console: console,          // 生产代码用的是 window.console，桩里必须给
    },
    localStorage: { getItem: () => "" },
    fetch: () => Promise.resolve({
      ok: true,
      json: () => Promise.resolve(payload),
    }),
  };
  sandbox.window.document = sandbox.document;
  sandbox.globalThis = sandbox;

  const code = fs.readFileSync(SRC, "utf8");
  try {
    vm.runInNewContext(code, sandbox, { filename: "account_execflow.js" });
  } catch (e) {
    bad("渲染脚本执行不抛异常", String(e && e.message));
    return "";
  }
  /* 用真实宏任务等待：vm 的微任务队列与宿主共享事件循环，
     只 `await Promise.resolve()` 不保证排空。 */
  await new Promise((r) => setTimeout(r, 30));
  return els["xf-list"].innerHTML || "";
}

/* ------------------------------------------------------- 场景 A：默认折叠 */

const A = [
  { id: "T1", kind: "下跌三引线假突破限价单", side: "做多", direction: "up",
    order_type: "LIMIT", state: "EXPECTED", signal_ts: B - 3600000,
    signal_at: "12-03 18:25:00", order_price: 53478.1, stop_price: 53365.77,
    target_price: 52800, attempts: 10, max_attempts: 12, placed: false,
    placed_ts: 0, placed_at: "", placed_price: 0, verdict_code: "blocked",
    verdict: "连续 10 次没挂出去", deadline_ts: B + 7380000,
    deadline_src: "retry_cap", deadline_at: "12-04 02:14:00", remain_s: 7380,
    terminal: false, duration_s: 0,
    steps: [step("signal", B - 3600000, true, "信号成立", "三引线的说明"),
            step("place", B - 600000, false, "挂单失败（第 10 次）", "可用保证金不够")] },
  { id: "T2", kind: "15m反包K", side: "做空", direction: "down",
    order_type: "LIMIT", state: "ARMED", signal_ts: B - 5400000,
    signal_at: "12-03 22:25:00", order_price: 55913.95, stop_price: 56237.7,
    target_price: 55698.13, attempts: 1, max_attempts: 12, placed: true,
    placed_ts: B - 5100000, placed_at: "12-03 22:30:07", placed_price: 55913.95,
    verdict_code: "placed", verdict: "已挂单，等价格走到",
    deadline_ts: B + 2400000, deadline_src: "horizon",
    deadline_at: "12-04 00:00:07", remain_s: 2400, terminal: false, duration_s: 0,
    steps: [step("signal", B - 5400000, true, "信号成立", ""),
            step("place", B - 5100000, true, "挂单成功（第 1 次）", "")] },
  /* 第 3 条钉「已挂上但 horizon=0」：没有撤单期限必须明说，
     不能画假的倒计时（那会让人以为迟早会被撤）。 */
  { id: "T5", kind: "区间突破失败·反包延续", side: "做空", direction: "down",
    order_type: "LIMIT", state: "ARMED", signal_ts: B - 7200000,
    signal_at: "12-03 21:00:00", order_price: 55000, stop_price: 55300,
    target_price: 54600, attempts: 1, max_attempts: 12, placed: true,
    placed_ts: B - 7000000, placed_at: "12-03 21:05:00", placed_price: 55000,
    verdict_code: "placed", verdict: "已挂单，等价格走到",
    deadline_ts: 0, deadline_src: "none", deadline_at: "", remain_s: 0,
    terminal: false, duration_s: 0,
    steps: [step("signal", B - 7200000, true, "信号成立", ""),
            step("place", B - 7000000, true, "挂单成功（第 1 次）", "")] },
  { id: "T3", kind: "区间突破失败·反包延续", side: "做空", direction: "down",
    order_type: "STOP", state: "CLOSED_TP", signal_ts: B - 15 * 3600000,
    signal_at: "12-03 12:45:00", order_price: 56379, stop_price: 58955.01,
    target_price: 55792.38, attempts: 16, max_attempts: 12, placed: true,
    placed_ts: B - 14 * 3600000, placed_at: "12-03 13:30:11", placed_price: 56379,
    verdict_code: "done", verdict: "已止盈", deadline_ts: 0,
    deadline_src: "finished", deadline_at: "", remain_s: 0, terminal: true,
    duration_s: 9900,
    steps: [step("signal", B - 15 * 3600000, true, "信号成立", ""),
            step("close", B - 14 * 3600000, true, "平仓", "平仓后状态 → CLOSED_TP")] },
  { id: "T4", kind: "上涨中继EMA多次拒绝上引线突破限价单", side: "做多",
    direction: "up", order_type: "LIMIT", state: "CANCELLED",
    signal_ts: B - 20 * 3600000, signal_at: "12-03 08:10:00",
    order_price: 52000, stop_price: 51800, target_price: 52500, attempts: 2,
    max_attempts: 12, placed: false, placed_ts: 0, placed_at: "",
    placed_price: 0, verdict_code: "void", verdict: "计划已作废",
    deadline_ts: 0, deadline_src: "finished", deadline_at: "", remain_s: 0,
    terminal: true, duration_s: 600,
    steps: [step("signal", B - 20 * 3600000, true, "信号成立", "")] },
];

/* ------------------------------------- 场景 B：终态与超限（要顶上才看得见） */

const B_ITEMS = [
  { id: "T3", kind: "区间突破失败·反包延续", side: "做空", direction: "down",
    order_type: "STOP", state: "CLOSED_TP", signal_ts: B - 15 * 3600000,
    signal_at: "12-03 12:45:00", order_price: 56379, stop_price: 58955.01,
    target_price: 55792.38, attempts: 16, max_attempts: 12, placed: true,
    placed_ts: B - 14 * 3600000, placed_at: "12-03 13:30:11", placed_price: 56379,
    verdict_code: "done", verdict: "已止盈", deadline_ts: 0,
    deadline_src: "finished", deadline_at: "", remain_s: 0, terminal: true,
    duration_s: 9900,
    steps: [step("signal", B - 15 * 3600000, true, "信号成立", ""),
            step("place", B - 14 * 3600000, true, "挂单成功（第 16 次）", ""),
            step("close", B - 14 * 3600000 + 9900000, true, "平仓",
                 "平仓后状态 → CLOSED_TP")] },
  { id: "T4", kind: "上涨中继EMA多次拒绝上引线突破限价单", side: "做多",
    direction: "up", order_type: "LIMIT", state: "CANCELLED",
    signal_ts: B - 20 * 3600000, signal_at: "12-03 08:10:00",
    order_price: 52000, stop_price: 51800, target_price: 52500, attempts: 2,
    max_attempts: 12, placed: false, placed_ts: 0, placed_at: "",
    placed_price: 0, verdict_code: "void", verdict: "计划已作废",
    deadline_ts: 0, deadline_src: "finished", deadline_at: "", remain_s: 0,
    terminal: true, duration_s: 600,
    steps: [step("signal", B - 20 * 3600000, true, "信号成立", "")] },
];

/* ------------------------------------------------------------------ 跑 */

async function run() {
  const htmlA = await renderOnce(A);
  if (!htmlA) {
    bad("场景 A 渲染出内容");
    return;
  }

  const cards = (htmlA.match(/class="xf-card"/g) || []).length;
  const open = (htmlA.match(/data-open="1"/g) || []).length;
  const folded = (htmlA.match(/data-open="0"/g) || []).length;
  const briefs = (htmlA.match(/class="xf-brief"/g) || []).length;

  console.log("\n【场景 A · 默认折叠策略】");
  check(cards === 5, "5 条计划全部渲染", "cards=" + cards);
  check(open === 3, "默认只展开最近 3 条", "open=" + open);
  check(folded === 2, "其余折叠", "folded=" + folded);
  check(briefs === 2, "折叠态仍有最近一步说明（收起≠看不见）", "briefs=" + briefs);
  check(htmlA.indexOf("还有 2 条已折叠") >= 0, "底部提示还有几条被折叠");

  console.log("\n【场景 A · 优先信息：方向 / 时间 / 判定】");
  check(htmlA.indexOf('class="xf-side" data-s="多"') >= 0, "做多有独立胶囊");
  check(htmlA.indexOf('class="xf-side" data-s="空"') >= 0, "做空有独立胶囊");
  check(htmlA.indexOf("12-03 18:25:00") >= 0, "头行显示信号时间");
  check(htmlA.indexOf(">被拦<") >= 0 && htmlA.indexOf(">已挂单<") >= 0,
        "判定胶囊按状态给文案");

  console.log("\n【场景 A · 没有 undefined / null 泄漏到界面】");
  ["undefined", "null", "NaN", "[object Object]"].forEach(function (w) {
    check(htmlA.indexOf(w) < 0, "界面不出现 " + w);
  });

  console.log("\n【场景 A · 截止口径分开说】");
  check(htmlA.indexOf("重试兜底到") >= 0, "没挂上 → 「重试兜底到」");
  check(htmlA.indexOf("预计撤销") >= 0, "已挂上 → 「预计撤销」");
  check(htmlA.indexOf("无撤单期限") >= 0, "horizon=0 → 明说无期限");

  console.log("\n【场景 A · 时间线可读性】");
  check(htmlA.indexOf('class="xf-step"') >= 0, "有步骤节点");
  check(htmlA.indexOf('data-k="signal"') >= 0, "信号成立那步永远保留");
  check(htmlA.indexOf("可用保证金不够") >= 0, "失败原因原文展示");

  const htmlB = await renderOnce(B_ITEMS);
  console.log("\n【场景 B · 终态与尝试超限】");
  check(htmlB.indexOf("已止盈") >= 0, "终态判定文案");
  check(htmlB.indexOf("历时") >= 0, "终态说历时，不画倒计时");
  check(htmlB.indexOf("预计撤销") < 0 && htmlB.indexOf("重试兜底到") < 0,
        "终态绝不出现倒计时措辞");
  check(htmlB.indexOf("尝试 16 次·超限 12") >= 0, "尝试超限时换说法（不写 16/12）");
  check(htmlB.indexOf("计划已作废") >= 0, "作废态有自己的判定");
}

run().then(function () {
  console.log("\n" + "-".repeat(70));
  if (failures === 0) {
    console.log("✅ 执行链路渲染全部成立");
    process.exit(0);
  }
  console.log("❌ " + failures + " 项不成立");
  process.exit(1);
}).catch(function (e) {
  console.log("❌ 闸自身异常：" + (e && e.stack || e));
  process.exit(1);
});

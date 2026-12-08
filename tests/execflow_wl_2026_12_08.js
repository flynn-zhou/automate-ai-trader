#!/usr/bin/env node
/* 执行链路 · 终态盈亏（胜/负/平 + U 数）渲染闸 —— 2026-12-08
 *
 * 用户原话：「已结束的单子看不出赢还是输、赚了多少 U」。
 *
 * ★ 为什么必须真跑一遍渲染，而不是查源码里有没有那个字段：
 *   这块面板的错法全是"静默"的 ——
 *     · 后端给了 pnl，前端没画 → 用户还是看不到（页面不报错）
 *     · exit_price_known=0 的行画了一个数字 → 看起来像真的（T162 事故形状）
 *     · 没有成交的行画成 "0.00U" → 把"没有这一笔"说成"打平"
 *   这三类都不会让任何 Python 测试变红。
 *
 * 用法：node tests/execflow_wl_2026_12_08.js
 *   退出码 0 = 全部成立；1 = 有不成立项（stdout 里逐条列出）。
 */
"use strict";

const fs = require("fs");
const path = require("path");
const vm = require("vm");

const ROOT = path.join(__dirname, "..");
const SRC = path.join(ROOT, "ai_trader", "web", "static", "account_execflow.js");

let failures = 0;
function check(cond, name, extra) {
  if (cond) {
    console.log("  ✅ " + name + (extra ? "（" + extra + "）" : ""));
  } else {
    failures++;
    console.log("  ❌ " + name + (extra ? "（" + extra + "）" : ""));
  }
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

function pnl(o) {
  return Object.assign({ known: false, u: null, outcome: "unknown",
                         reason: "no_trade", src: "none", trade_id: 0,
                         exit_price_known: null, close_reason: "", paper: 0 }, o);
}

function item(id, extra) {
  return Object.assign({
    id: id, kind: "15m反包K", side: "做空", direction: "down",
    order_type: "LIMIT", state: "CLOSED_TP", signal_ts: B - 3600000,
    signal_at: "12-08 09:00:00", order_price: 55000, stop_price: 55300,
    target_price: 54600, attempts: 1, max_attempts: 12, placed: true,
    placed_ts: B - 3000000, placed_at: "12-08 09:10:00", placed_price: 55000,
    verdict_code: "done", verdict: "已止盈", deadline_ts: 0,
    deadline_src: "finished", deadline_at: "", remain_s: 0,
    terminal: true, duration_s: 1200, qty: 0.0012,
    steps: [{ k: "signal", ts: B - 3600000, ok: true, label: "信号成立", detail: "" }],
  }, extra || {});
}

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
    window: { addEventListener: () => {}, innerWidth: 1920, console: console },
    localStorage: { getItem: () => "" },
    fetch: () => Promise.resolve({ ok: true, json: () => Promise.resolve(payload) }),
  };
  sandbox.window.document = sandbox.document;
  sandbox.globalThis = sandbox;

  const code = fs.readFileSync(SRC, "utf8");
  try {
    vm.runInNewContext(code, sandbox, { filename: "account_execflow.js" });
  } catch (e) {
    check(false, "渲染脚本执行不抛异常", String(e && e.message));
    return "";
  }
  await new Promise((r) => setTimeout(r, 30));
  return els["xf-list"].innerHTML || "";
}

function cardOf(html, id) {
  const parts = html.split('<article class="xf-card"');
  for (const p of parts) {
    if (p.indexOf('data-toggle="' + id + '"') >= 0) return p;
  }
  return "";
}

async function run() {
  /* 一屏把四种情形都放进去（默认只展开前 3 条，但**折叠态也带头行与徽标**，
     所以即使被折叠，判定与盈亏仍然必须可见 —— 这正是用户要的"一行能看出来"）。 */
  const items = [
    item("W1", { state: "CLOSED_TP", verdict: "已止盈",
                 pnl: pnl({ known: true, u: 1.23, outcome: "win", reason: "ok",
                            src: "net", trade_id: 11, exit_price_known: 1 }) }),
    item("L1", { state: "CLOSED_SL", verdict: "已止损",
                 pnl: pnl({ known: true, u: -7.91, outcome: "loss", reason: "ok",
                            src: "net", trade_id: 12, exit_price_known: 1 }) }),
    item("F1", { state: "CLOSED_THESIS", verdict: "已按计划退出",
                 pnl: pnl({ known: true, u: 0, outcome: "flat", reason: "ok",
                            src: "gross", trade_id: 13, exit_price_known: 1 }) }),
    item("U1", { state: "CLOSED_SL", verdict: "已止损",
                 pnl: pnl({ known: false, u: null, outcome: "unknown",
                            reason: "price_unknown", src: "none",
                            trade_id: 14, exit_price_known: 0 }) }),
    item("N1", { state: "CANCELLED", verdict: "计划已作废", placed: false,
                 pnl: pnl({ reason: "no_trade" }) }),
    item("A1", { state: "ARMED", verdict: "已挂单，等价格走到",
                 verdict_code: "placed", terminal: false, pnl: null }),
  ];

  const html = await renderOnce(items);
  if (!html) { check(false, "渲染出内容"); return; }

  const w = cardOf(html, "W1");
  const l = cardOf(html, "L1");
  const f = cardOf(html, "F1");
  const u = cardOf(html, "U1");
  const n = cardOf(html, "N1");
  const a = cardOf(html, "A1");

  console.log("\n【盈利行】");
  check(w.indexOf('data-o="win"') >= 0, "盈利行有「胜」标记（data-o=win）");
  check(w.indexOf("胜") >= 0, "盈利行有「胜」字");
  check(w.indexOf("+1.23U") >= 0, "盈利行显示正数金额 +1.23U", w.match(/\+1\.23U/));
  check(w.indexOf("0.00U") < 0, "盈利行不出现 0.00U");

  console.log("\n【亏损行】");
  check(l.indexOf('data-o="loss"') >= 0, "亏损行有「负」标记");
  check(l.indexOf("负") >= 0, "亏损行有「负」字");
  check(l.indexOf("-7.91U") >= 0, "亏损行显示负数金额 -7.91U");

  console.log("\n【打平行】");
  check(f.indexOf('data-o="flat"') >= 0, "打平行有「平」标记");
  check(f.indexOf("平") >= 0, "打平行有「平」字");
  check(f.indexOf("0.00U") >= 0, "打平行金额显示 0.00U（不是空白）");

  console.log("\n【价未知行（T162 硬规矩）】");
  check(u.indexOf('data-why="price_unknown"') >= 0, "价未知行标明原因 price_unknown");
  check(u.indexOf("价未知") >= 0, "价未知行写「价未知」");
  check(!/\d+\.\d\dU/.test(u), "★ 价未知行绝对不显示任何金额",
        (u.match(/[-+]?\d+\.\d\dU/) || [""])[0]);
  check(u.indexOf('data-o="unknown"') >= 0, "价未知行不给胜/负判定");

  console.log("\n【无成交行】");
  check(n.indexOf("无成交") >= 0, "没有成交的行说「无成交」，不说 0.00U");
  check(!/\d+\.\d\dU/.test(n), "无成交行不显示金额");

  console.log("\n【在途行】");
  check(a.indexOf("xf-wl") < 0, "还没结束的计划不显示胜负（还不知道）");
  check(a.indexOf("<b>") < 0 || a.indexOf("U</b>") < 0, "在途行没有金额");

  console.log("\n【通用纪律】");
  ["undefined", "NaN", "null", "[object Object]"].forEach(function (t) {
    check(html.indexOf(t) < 0, "界面不出现 " + t);
  });

  const strip = (s) => s.replace(/<[^>]*>/g, "");
  const wPlain = strip(w);
  const lPlain = strip(l);
  check(wPlain.indexOf("胜") < wPlain.indexOf("+1.23U"),
        "金额跟在胜负标记后面（先看输赢再看多少）", wPlain.slice(0, 60));
  check(lPlain.indexOf("负") >= 0, "亏损行的胜负字在纯文本里也读得到");
}

run().then(function () {
  console.log("\n" + "-".repeat(64));
  if (failures === 0) {
    console.log("✅ 终态盈亏渲染全部成立");
    process.exit(0);
  }
  console.log("❌ " + failures + " 项不成立");
  process.exit(1);
}).catch(function (e) {
  console.log("❌ 闸自身异常：" + (e && e.stack || e));
  process.exit(1);
});

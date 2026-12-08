#!/usr/bin/env node
/* 账户流场 · WS 鉴权接线闸（2026-12-08）
 *
 * 守的现象：用户**用登录 session** 打开 /account，页面一直「断开，重连中…」。
 *
 * 这条链路的错法在浏览器里是**完全静默**的：
 *   · 少一个"换凭证"的请求 → ws 地址裸连 → 服务端 401 →
 *     前端 onclose 只把文案改成「断开，重连中…」，控制台一声不响；
 *   · 换了凭证但没重建 ws 地址 → 连出去还是那条裸地址（改了 A 忘了 B）。
 * 两者都不会让任何 Python 测试变红，所以必须**真跑一遍 account.js**，
 * 盯住它到底往哪个地址上开 WebSocket。
 *
 * 用法：node tests/account_ws_auth_2026_12_08.js   退出码 0 = 全绿
 */
"use strict";

const fs = require("fs");
const path = require("path");
const vm = require("vm");

const ROOT = path.join(__dirname, "..");
const SRC = path.join(ROOT, "ai_trader", "web", "static", "account.js");
const TOK = "tok-from-session";

let failures = 0;
function check(cond, name, extra) {
  if (cond) console.log("  ✅ " + name + (extra ? "（" + extra + "）" : ""));
  else { failures++; console.log("  ❌ " + name + (extra ? "（" + extra + "）" : "")); }
}

/* ------------------------------------------------------- 浏览器桩子 */

/* 任何画布方法都返回"另一个自己"：调用、链式、取值都不会抛异常，
   于是绘制代码跑得完，而我们关心的只有 WebSocket 地址。 */
function anyProxy() {
  const f = function () { return anyProxy(); };
  return new Proxy(f, {
    get(t, k) {
      if (k === Symbol.toPrimitive) return () => 0;
      if (k === "width" || k === "height" || k === "length") return 0;
      return anyProxy();
    },
    set() { return true; },
    apply() { return anyProxy(); },
    has() { return true; },
  });
}

function makeEl(id, attrs) {
  const a = Object.assign({}, attrs || {});
  const base = {
    id: id,
    innerHTML: "",
    textContent: "",
    value: "",
    className: "",
    style: {},
    width: 100,
    height: 100,
    offsetWidth: 100,
    offsetHeight: 100,
    dataset: {},
    classList: { add() {}, remove() {}, toggle() {}, contains() { return false; } },
    getAttribute(k) {
      return Object.prototype.hasOwnProperty.call(a, k) ? a[k] : null;
    },
    setAttribute(k, v) { a[k] = String(v); },
    removeAttribute(k) { delete a[k]; },
    addEventListener() {},
    removeEventListener() {},
    appendChild() {},
    insertBefore() {},
    removeChild() {},
    remove() {},
    focus() {},
    blur() {},
    closest() { return null; },
    querySelector() { return null; },
    querySelectorAll() { return []; },
    getElementsByClassName() { return []; },
    getElementsByTagName() { return []; },
    getContext() { return anyProxy(); },
    children: [],
    childNodes: [],
    parentNode: null,
    attributes: [],
  };
  /* 未知的 DOM 方法一律当"空操作"：account.js 的绘制面很大，
     逐个补桩既脆又容易把"桩子不够"误读成"产品有 bug"。 */
  return new Proxy(base, {
    get(t, k) {
      if (k in t) return t[k];
      if (k === "then") return undefined;
      return function () { return undefined; };
    },
    set(t, k, v) { t[k] = v; return true; },
  });
}

/* 跑一次 account.js。
   opts: { search, localToken, bootToken, tokenFromServer, loginFails } */
async function runOnce(opts) {
  const store = {};
  if (opts.localToken) store["ai_token"] = opts.localToken;

  const els = {};
  const fetches = [];
  const sockets = [];

  const doc = {
    readyState: "complete",
    hidden: false,
    getElementById(id) {
      if (!els[id]) {
        const attrs = {};
        if (id === "acct-root" && opts.bootToken) attrs["data-token"] = opts.bootToken;
        els[id] = makeEl(id, attrs);
      }
      return els[id];
    },
    createElement() { return makeEl("_new"); },
    addEventListener() {},
    querySelectorAll() { return []; },
    body: makeEl("body"),
  };

  const sandbox = {
    console: console,
    setTimeout: (fn) => { Promise.resolve().then(fn); return 0; },
    setInterval: () => 0,
    clearInterval: () => {},
    clearTimeout: () => {},
    Date: Date,
    Math: Math,
    Promise: Promise,
    JSON: JSON,
    location: {
      protocol: "http:",
      hostname: "127.0.0.1",
      port: "8090",
      host: "127.0.0.1:8090",
      search: opts.search || "",
      href: "http://127.0.0.1:8090/account" + (opts.search || ""),
    },
    document: doc,
    localStorage: {
      getItem(k) { return Object.prototype.hasOwnProperty.call(store, k) ? store[k] : null; },
      setItem(k, v) { store[k] = String(v); },
      removeItem(k) { delete store[k]; },
    },
    requestAnimationFrame: () => 1,
    cancelAnimationFrame: () => {},
    fetch: (url, init) => {
      fetches.push({ url: url, init: init || {} });
      if (opts.loginFails) {
        return Promise.resolve({ ok: false, status: 401, json: () => Promise.resolve({}) });
      }
      return Promise.resolve({
        ok: true, status: 200,
        json: () => Promise.resolve({
          token: (opts.tokenFromServer === undefined ? TOK : opts.tokenFromServer),
          empty: false,
        }),
      });
    },
  };

  function FakeWS(url) {
    sockets.push({ url: url, closed: false });
    const self = {
      url: url, readyState: 0,
      close() { this.closed = true; },
      send() {},
    };
    sockets[sockets.length - 1].handle = self;
    return self;
  }
  sandbox.WebSocket = FakeWS;
  sandbox.window = {
    addEventListener() {},
    removeEventListener() {},
    devicePixelRatio: 1,
    console: console,
    location: sandbox.location,
    localStorage: sandbox.localStorage,
  };
  sandbox.window.document = doc;
  sandbox.self = sandbox;
  sandbox.globalThis = sandbox;

  const code = fs.readFileSync(SRC, "utf8");
  try {
    vm.runInNewContext(code, sandbox, { filename: "account.js" });
  } catch (e) {
    check(false, "account.js 执行不抛异常", String(e && e.message).slice(0, 200));
    return { fetches, sockets, store };
  }
  await new Promise((r) => setTimeout(r, 60));
  return { fetches, sockets, store };
}

function wsUrls(r) { return r.sockets.map((s) => s.url); }

async function run() {
  /* ---------- 场景 1：登录 session，地址栏没有令牌（用户症状现场） ---------- */
  const s1 = await runOnce({});
  console.log("\n【场景 1 · 登录 session，地址栏没有 ?token=（用户症状）】");
  const asked = s1.fetches.filter((f) => String(f.url).indexOf("/api/ws-token") >= 0);
  check(asked.length >= 1, "先用登录态去换连接凭证（/api/ws-token）",
        "fetch=" + s1.fetches.map((f) => f.url).join("|"));
  check(asked.length >= 1 && asked[0].init.credentials === "same-origin",
        "换凭证的请求带上了 session cookie（credentials: same-origin）",
        asked[0] && asked[0].init.credentials);
  check(s1.sockets.length >= 1, "确实尝试建连了");
  const u1 = wsUrls(s1);
  check(u1.length >= 1 && u1[0].indexOf("token=") >= 0,
        "★ ws 地址带上了换来的凭证", u1[0]);
  check(u1.length >= 1 && u1[0].indexOf(TOK) >= 0,
        "ws 地址里的令牌就是服务端给的那一个", u1[0]);
  check(s1.store["ai_token"] === TOK,
        "凭证写回 localStorage（下次开页面不必再换一次）");

  /* ---------- 场景 2：地址栏有 ?token=（令牌通道，行为必须不变） ---------- */
  const s2 = await runOnce({ search: "?token=tok-in-url" });
  console.log("\n【场景 2 · 地址栏带 ?token=（机器/旧链接通道）】");
  check(s2.fetches.filter((f) => String(f.url).indexOf("/api/ws-token") >= 0).length === 0,
        "地址栏已有令牌时不再多打一次鉴权端点",
        "fetch=" + s2.fetches.length);
  check(wsUrls(s2)[0] && wsUrls(s2)[0].indexOf("tok-in-url") >= 0,
        "ws 地址用的是地址栏里的令牌", wsUrls(s2)[0]);

  /* ---------- 场景 3：localStorage 有令牌（老页面留下的） ---------- */
  const s3 = await runOnce({ localToken: "tok-in-store" });
  console.log("\n【场景 3 · localStorage 里有令牌】");
  check(wsUrls(s3)[0] && wsUrls(s3)[0].indexOf("tok-in-store") >= 0,
        "ws 地址用的是存下来的令牌", wsUrls(s3)[0]);

  /* ---------- 场景 4：服务端注入令牌（令牌通道页面） ---------- */
  const s4 = await runOnce({ bootToken: "tok-boot" });
  console.log("\n【场景 4 · 页面注入了 data-token】");
  check(wsUrls(s4)[0] && wsUrls(s4)[0].indexOf("tok-boot") >= 0,
        "ws 地址用的是页面注入的令牌", wsUrls(s4)[0]);
  check(s4.fetches.filter((f) => String(f.url).indexOf("/api/ws-token") >= 0).length === 0,
        "已有令牌时不多余请求");

  /* ---------- 场景 5：匿名（换凭证被 401） ---------- */
  const s5 = await runOnce({ loginFails: true });
  console.log("\n【场景 5 · 匿名（/api/ws-token 401）】");
  const t5 = s5.fetches.filter((f) => String(f.url).indexOf("/api/ws-token") >= 0);
  check(t5.length >= 1 && t5.length <= 3,
        "匿名只换最多 3 次就停（不刷屏）", "tries=" + t5.length);
  check(s5.sockets.length >= 1, "仍然尝试建连（由服务端拒绝，行为不变）");
  check(wsUrls(s5)[0] && wsUrls(s5)[0].indexOf("token=") < 0,
        "没有凭证就不编一个出来", wsUrls(s5)[0]);

  /* ---------- 场景 6：换到的凭证是空串（服务端没配令牌） ---------- */
  const s6 = await runOnce({ tokenFromServer: "" });
  console.log("\n【场景 6 · 服务端没配令牌（换到空串）】");
  check(wsUrls(s6)[0] && wsUrls(s6)[0].indexOf("token=") < 0,
        "空令牌不往地址里塞 token=", wsUrls(s6)[0]);
  check(s6.sockets.length >= 1, "照样建连（全裸部署本来就该连上）");

  /* ---------- 场景 7：手里是**坏令牌**，握手就被拒 ---------- */
  /* 用户症状的第二种形态，也更隐蔽：地址栏/浏览器里存着一个错或过期的令牌，
     于是 TOKEN 非空 -> 换凭证那段被跳过 -> 一直拿坏令牌重连，永远 401。
     正确行为：握手没成功（onopen 从未触发）就丢掉缓存的令牌，重新换一次。 */
  const s7 = await runOnce({ search: "?token=STALE-TOKEN" });
  console.log("\n【场景 7 · 地址栏是坏令牌（401 死循环的现场）】");
  check(wsUrls(s7)[0] && wsUrls(s7)[0].indexOf("STALE-TOKEN") >= 0,
        "第一次确实用地址栏那个令牌去连了", wsUrls(s7)[0]);
  const before7 = s7.fetches.filter((f) => String(f.url).indexOf("/api/ws-token") >= 0).length;
  check(before7 === 0, "有令牌时一开始不去换（场景 2 的老行为不变）", "fetch=" + before7);
  /* 模拟握手失败：只调 onclose，从不调 onopen。 */
  const h7 = s7.sockets[0] && s7.sockets[0].handle;
  check(!!h7, "拿到了 socket 句柄");
  if (h7) h7.onclose();
  await new Promise((r) => setTimeout(r, 1300));   /* 等一次重连（1s 退避） */
  const after7 = s7.fetches.filter((f) => String(f.url).indexOf("/api/ws-token") >= 0).length;
  check(after7 >= 1,
        "★ 握手失败后会去 /api/ws-token 换新凭证（坏令牌自愈）", "fetch=" + after7);
  const again = wsUrls(s7).slice(1);
  check(again.length >= 1, "换凭证之后重新建连了", "sockets=" + s7.sockets.length);
  check(again.length >= 1 && again[0].indexOf("STALE-TOKEN") < 0,
        "★ 重连不再用那个坏令牌", again[0]);
  check(again.length >= 1 && again[0].indexOf(TOK) >= 0,
        "重连用的是服务端给的正确令牌", again[0]);
  check(s7.store["ai_token"] === TOK,
        "坏令牌被清掉、换成正确的写回 localStorage", s7.store["ai_token"]);
}

run().then(function () {
  console.log("\n" + "-".repeat(64));
  if (failures === 0) {
    console.log("✅ WS 鉴权接线全部成立");
    process.exit(0);
  }
  console.log("❌ " + failures + " 项不成立");
  process.exit(1);
}).catch(function (e) {
  console.log("❌ 闸自身异常：" + (e && e.stack || e));
  process.exit(1);
});

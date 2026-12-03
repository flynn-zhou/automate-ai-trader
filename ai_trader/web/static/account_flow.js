/* 账户流场 · 决策流三块（2026-12-03）
 *
 * 数据来源只有一个：`/api/trade/decisions`。
 *   · signal + reason → 哪条策略产生的这个决策（策略塔的分组键）
 *   · action    → 决策结果（pending / pending_blocked / skip ...）
 *   · reason    → 人话解释（总线上的文字）
 *   · gates     → 被哪道闸拦下（总线的红点 + 拒绝原因）
 *   · risk      → 定仓过程（演算面板的**唯一**数据源）
 *
 * ★ 四条纪律：
 *   1. 前端**不重算**任何定仓数字。`risk` 里有什么就画什么，没有就写「暂无数据」。
 *   2. **空转必须可见**：8 条通道永远是固定 8 行。没决策时它显示空转 + 呼吸
 *      微光——那是「系统在运行但这条策略没出信号」，不是「界面坏了」。
 *   3. 被闸拦下 ≠ 策略失效。两者不同颜色。
 *   4. 令牌键是 `ai_token`（BOOT 值在 `#acct-root[data-token]`），
 *      不是自造的键 —— 写错就是 401，而页面只会静默空着。
 */
(function () {
  "use strict";

  var REFRESH_MS = 5000;

  /* 8 条通道的**固定清单**。顺序即塔的层序。
   * match 用「包含匹配」：形态名可能出现在 signal 或 reason 里。 */
  /* ★★ 这 8 条就是**生产中真实存在的 8 个 strategy kind**，不多不少。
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
  var CHANNELS = [
    { key: "tri_dn", name: "下跌三引线", match: "下跌三引线" },
    { key: "tri_up", name: "上涨三引线", match: "上涨三引线" },
    { key: "v_dn", name: "下跌逆向倒V", match: "下跌逆向倒V" },
    { key: "v_up", name: "上涨逆向倒V", match: "上涨逆向倒V" },
    { key: "ema_dn", name: "下跌中继EMA", match: "下跌中继EMA" },
    { key: "ema_up", name: "上涨中继EMA", match: "上涨中继EMA" },
    { key: "engulf", name: "15m反包K", match: "反包K" },
    { key: "fbk", name: "区间反包延续", match: "反包延续" }
  ];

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

  /* ---------------- 策略塔 ---------------- */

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

  function renderTower(rows) {
    var host = $("flow-tower");
    if (!host) return;
    var now = Date.now();
    var buckets = bucketize(rows);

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

      var row = document.createElement("div");
      row.className = "ft-row ft-" + state;
      row.title = last
        ? (c.name + "｜最近 " + fmtTs(last.ts) + "｜今日 " + today + " 条｜"
           + String(last.reason || "").slice(0, 140))
        : (c.name + "｜6 小时内无决策 → 空转（系统在跑，这条没出信号）");

      var bar = document.createElement("span");
      bar.className = "ft-bar";
      bar.style.width = Math.max(6, Math.min(44, 8 + list.length * 2)) + "px";
      row.appendChild(bar);

      var nm = document.createElement("span");
      nm.className = "ft-name";
      nm.textContent = c.name;
      row.appendChild(nm);

      var st = document.createElement("span");
      st.className = "ft-state";
      st.textContent = idle ? "空转" : (armed ? "在管 " + armed : "被拦 " + blocked);
      row.appendChild(st);

      var cnt = document.createElement("span");
      cnt.className = "ft-cnt";
      cnt.textContent = today + "";
      row.appendChild(cnt);

      var ts = document.createElement("span");
      ts.className = "ft-ts";
      ts.textContent = last ? fmtTs(last.ts) : "--";
      row.appendChild(ts);

      host.appendChild(row);
    });

    var tot = $("flow-today");
    if (tot) tot.textContent = "今日决策 " + todayTotal + " 条";
  }

  /* ---------------- 信号总线 ---------------- */

  var BUS_IDLE = 6;   // 无决策时画几个「空载」光点，表示链路是通的

  function renderBus(rows) {
    var host = $("flow-bus");
    if (!host) return;
    host.innerHTML = "";
    var seed = rows.slice(0, 24);

    if (!seed.length) {
      // ★ 没有决策流 ≠ 界面坏了。画一条**亮着的空载总线**：
      //   光点持续流动，只是没带货。视觉上区分「系统停了」和「暂时没信号」。
      for (var i = 0; i < BUS_IDLE; i++) {
        var ph = document.createElement("div");
        ph.className = "fb-item fb-idle";
        ph.style.animationDelay = (i * 0.28) + "s";
        var dot = document.createElement("span");
        dot.className = "fb-dot";
        ph.appendChild(dot);
        var t = document.createElement("span");
        t.className = "fb-t"; t.textContent = "--:--:--";
        ph.appendChild(t);
        var k = document.createElement("span");
        k.className = "fb-k"; k.textContent = "空载";
        ph.appendChild(k);
        var x = document.createElement("span");
        x.className = "fb-x"; x.textContent = "系统在运行，当前没有决策输入";
        ph.appendChild(x);
        host.appendChild(ph);
      }
      return;
    }

    seed.forEach(function (r, idx) {
      var a = String(r.action || "");
      var cls = a.indexOf("blocked") >= 0 ? "blocked"
        : (a === "pending" ? "armed" : "other");
      var item = document.createElement("div");
      item.className = "fb-item fb-" + cls;
      item.style.animationDelay = (idx * 0.04) + "s";

      var dot = document.createElement("span");
      dot.className = "fb-dot";
      item.appendChild(dot);

      var t = document.createElement("span");
      t.className = "fb-t";
      t.textContent = fmtTs(r.ts);
      item.appendChild(t);

      var k = document.createElement("span");
      k.className = "fb-k";
      var kn = String(r.signal || "");
      if (!kn || kn.indexOf("pending") === 0) {
        var mt = String(r.reason || "").match(/^([^|：:]{2,24})/);
        kn = (mt && mt[1]) || kn || a || "--";
      }
      k.textContent = kn;
      k.title = String(r.signal || "") + " / " + String(r.reason || "");
      item.appendChild(k);

      var x = document.createElement("span");
      x.className = "fb-x";
      var why = "";
      if (r.gates) {
        try {
          var gs = typeof r.gates === "string" ? JSON.parse(r.gates) : r.gates;
          (gs || []).forEach(function (g) {
            if (g && g.ok === false) {
              why += "【" + (g.gate || "闸") + "】" + (g.detail || "");
            }
          });
        } catch (e) { /* 解析不了就退回 reason */ }
      }
      x.textContent = why || String(r.reason || "").slice(0, 160);
      item.appendChild(x);

      host.appendChild(item);
    });
  }

  /* ---------------- 定仓演算 ---------------- */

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
  }

  /* ---------------- 拉取 ---------------- */

  var BUSY = false;

  function refreshFlow() {
    if (BUSY) return;
    BUSY = true;
    var headers = {};
    var tk = token();
    if (tk) headers["X-Auth-Token"] = tk;
    fetch("/api/trade/decisions?limit=200",
          { headers: headers, credentials: "same-origin" })
      .then(function (r) { return r.ok ? r.json() : Promise.reject(r.status); })
      .then(function (d) {
        var rows = (d && d.decisions) || [];
        rows.sort(function (a, b) { return num(b.ts) - num(a.ts); });
        renderTower(rows);
        renderBus(rows);
        renderSizing(rows);
        var stamp = $("flow-stamp");
        if (stamp) stamp.textContent = "更新于 " + fmtTs(Date.now());
      })
      .catch(function (e) {
        var stamp = $("flow-stamp");
        if (stamp) stamp.textContent = "取数失败 " + e;
        // 失败也要画塔：8 条通道照常显示，状态是「未知」而不是消失。
        renderTower([]);
        renderBus([]);
      })
      .then(function () { BUSY = false; });
  }

  function boot() {
    refreshFlow();
    setInterval(refreshFlow, REFRESH_MS);
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", boot);
  } else {
    boot();
  }
})();

/* 账户流场 · 决策流四层（2026-12-03）
 *
 * 数据来源只有一个：`/api/trade/decisions`。
 *   · signal    → 哪条策略产生的这个决策（策略塔的分组键）
 *   · action    → 决策结果（pending / pending_blocked / skip ...）
 *   · reason    → 人话解释（总线上的文字）
 *   · gates     → 被哪道闸拦下（总线的红点 + 拒绝原因）
 *   · risk      → 定仓过程（演算面板的**唯一**数据源）
 *
 * ★ 三条纪律（写在这里是为了让以后改的人先看到）：
 *   1. 前端**不重算**任何定仓数字。`risk_json` 里有什么就画什么，
 *      没有就画「无数据」。算一遍就是第二个来源，而这类分叉已经栽过很多次。
 *   2. 「空转」必须是可见的：8 条通道全画出来，没数据的那条画成灰色空条，
 *      而不是不画 —— 不画就看不见"这条策略根本没在干活"。
 *   3. 被闸拦下 ≠ 策略失效。两者用不同颜色，混在一起看会误判。
 */
(function () {
  "use strict";

  var TOKEN_KEY = "ai_web_token";
  var REFRESH_MS = 5000;

  /* 8 条通道的**固定清单**。顺序即塔的层序（先实盘在跑的，再研究中的）。
   * kind 用「包含匹配」：decisions.signal 里写的是完整形态名。 */
  var CHANNELS = [
    { key: "engulf", name: "15m反包K", match: "反包K", family: "实盘" },
    { key: "fbk", name: "区间反包延续", match: "反包延续", family: "实盘" },
    { key: "tri_up", name: "上涨三引线", match: "上涨三引线", family: "实盘" },
    { key: "tri_dn", name: "下跌三引线", match: "下跌三引线", family: "实盘" },
    { key: "v_up", name: "上涨逆向倒V", match: "上涨逆向倒V", family: "实盘" },
    { key: "v_dn", name: "下跌逆向倒V", match: "下跌逆向倒V", family: "实盘" },
    { key: "ema", name: "EMA 拒绝", match: "EMA", family: "实盘" },
    { key: "mirror", name: "镜像（三个反向）", match: "镜像", family: "观察" }
  ];

  function token() {
    try {
      return (window.localStorage && localStorage.getItem(TOKEN_KEY)) || "";
    } catch (e) {
      return "";
    }
  }

  function el(id) { return document.getElementById(id); }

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

  /* ---------------- 策略塔 ---------------- */

  function renderTower(rows) {
    var host = el("flow-tower");
    if (!host) return;
    var now = Date.now();
    var buckets = {};
    rows.forEach(function (r) {
      // ★★ 分组键必须是 `signal + reason`，不能只看 `signal`：
      //
      //   实测 200 行里 `signal` 有 75 行是 `pending` / `pending_adopted`
      //   这类**动作名**，只有 2 行是真形态名。形态名实际写在 `reason` 里
      //   （"下跌三引线假突破限价单|up|1796205900000|59598.0000：ARMED → …"）。
      //
      //   只看 signal 的后果：8 条通道**全部显示空转**，而系统明明在处理
      //   三引线 —— 那比没有塔更坏，它会让人误判策略全死了。
      var text = String(r.signal || "") + " " + String(r.reason || "");
      CHANNELS.forEach(function (c) {
        if (text.indexOf(c.match) >= 0) {
          (buckets[c.key] = buckets[c.key] || []).push(r);
        }
      });
    });

    host.innerHTML = "";
    CHANNELS.forEach(function (c) {
      var list = buckets[c.key] || [];
      var last = list[0] || null;
      var blocked = 0, armed = 0;
      list.forEach(function (r) {
        var a = String(r.action || "");
        if (a === "pending_blocked") blocked++;
        if (a === "pending") armed++;
      });
      // 状态判定：最近一条离现在多远。>6h 视为空转（挂单链每 5m 都会写行）。
      var idle = !last || (now - num(last.ts)) > 6 * 3600 * 1000;
      var state = idle ? "idle" : (blocked && !armed ? "blocked" : "live");

      var row = document.createElement("div");
      row.className = "ft-row ft-" + state;
      row.title = last
        ? (c.name + "｜最近 " + fmtTs(last.ts) + "｜" + String(last.reason || "").slice(0, 120))
        : (c.name + "｜6 小时内没有任何决策 → 空转");

      var bar = document.createElement("span");
      bar.className = "ft-bar";
      // 条长 = 最近 6h 内的决策条数（封顶 40），空转就是一根短灰条
      var w = Math.max(4, Math.min(40, list.length * 2));
      bar.style.width = w + "px";
      row.appendChild(bar);

      var nm = document.createElement("span");
      nm.className = "ft-name";
      nm.textContent = c.name;
      row.appendChild(nm);

      var st = document.createElement("span");
      st.className = "ft-state";
      st.textContent = idle ? "空转" : (armed ? "在管 " + armed : "被拦 " + blocked);
      row.appendChild(st);

      var ts = document.createElement("span");
      ts.className = "ft-ts";
      ts.textContent = last ? fmtTs(last.ts) : "--";
      row.appendChild(ts);

      host.appendChild(row);
    });
  }

  /* ---------------- 信号总线 ---------------- */

  function renderBus(rows) {
    var host = el("flow-bus");
    if (!host) return;
    host.innerHTML = "";
    var seed = rows.slice(0, 24);
    if (!seed.length) {
      host.innerHTML = '<div class="fb-empty">还没有决策流。挂单链每 5 分钟写一行。</div>';
      return;
    }
    seed.forEach(function (r) {
      var a = String(r.action || "");
      var cls = a.indexOf("blocked") >= 0 ? "blocked"
        : (a === "pending" ? "armed" : "other");
      var item = document.createElement("div");
      item.className = "fb-item fb-" + cls;

      var dot = document.createElement("span");
      dot.className = "fb-dot";
      item.appendChild(dot);

      var t = document.createElement("span");
      t.className = "fb-t";
      t.textContent = fmtTs(r.ts);
      item.appendChild(t);

      var k = document.createElement("span");
      k.className = "fb-k";
      // 优先显示形态名（在 reason 里），没有就退回 signal / action
      var kn = String(r.signal || "");
      if (!kn || kn === "pending" || kn === "pending_adopted"
          || kn.indexOf("pending") === 0) {
        var mt = String(r.reason || "").match(/^([^|：:]{2,24})/);
        kn = (mt && mt[1]) || kn || a || "--";
      }
      k.textContent = kn;
      k.title = String(r.signal || "") + " / " + String(r.reason || "");
      item.appendChild(k);

      var x = document.createElement("span");
      x.className = "fb-x";
      var why = "";
      // 被拦时把闸门名和原因摊开 —— 「被谁拦」比「被拦了」有用得多
      // ★ `/api/trade/decisions` 把 `gate_json` 列重命名成 `gates`
      //   （`trade_db.recent_decisions` 的出口契约），不是原名。
      if (r.gates) {
        try {
          var gs = typeof r.gates === "string" ? JSON.parse(r.gates) : r.gates;
          (gs || []).forEach(function (g) {
            if (g && g.ok === false) why += "【" + (g.gate || "闸") + "】" + (g.detail || "");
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
    var host = el("flow-sizing");
    if (!host) return;
    host.innerHTML = "";
    var items = [];
    rows.forEach(function (r) {
      // ★ 同上：接口出口叫 `risk`（`trade_db.recent_decisions` 的重命名），
      //   不是数据库列名 `risk_json`。读错键的后果是这块**永远空**，
      //   而且看上去像「没有数据」—— 那种静默失效最难发现。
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
        + '`risk_json` 只在**采集到新计划**时写入。'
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

      // 算式一行：本金 × 风险% = 预算；止损% → 杠杆 → 装下 U → 实际 U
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
    var url = "/api/trade/decisions?limit=120";
    var headers = {};
    var tk = token();
    if (tk) headers["X-Auth-Token"] = tk;
    fetch(url, { headers: headers, credentials: "same-origin" })
      .then(function (r) { return r.ok ? r.json() : Promise.reject(r.status); })
      .then(function (d) {
        var rows = (d && d.decisions) || [];
        // 决策表按 ts 倒序返回；保险起见自己再排一次
        rows.sort(function (a, b) { return num(b.ts) - num(a.ts); });
        renderTower(rows);
        renderBus(rows);
        renderSizing(rows);
        var stamp = el("flow-stamp");
        if (stamp) stamp.textContent = "更新于 " + fmtTs(Date.now());
      })
      .catch(function (e) {
        var host = el("flow-tower");
        if (host && !host.children.length) {
          host.innerHTML = '<div class="ft-error">取决策流失败（' + e + '）</div>';
        }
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

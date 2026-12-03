/* 账户流场 · 执行链路（EXEC-FLOW，2026-12-03）
 *
 * 只做三件事：拉数据、画时间线、走倒计时。
 *
 * ★★ 纪律（写完再读一遍，别破坏它）：
 *
 *   1. **不重算任何规则**。哪一步、判定文案、截止时间、剩余秒数
 *      全部由 `/api/trade/exec-flow` 在服务端算好（`_exec_flow_one`）。
 *      前端只做 `now - deadline` 这种**视觉补间**，不做业务推导。
 *      理由：这条链路的每一步都有"看起来对其实错"的版本
 *      （成交侧判反、把 applied=0 当成功、把 close 当 place），
 *      在前端各写一遍就是把同一批坑埋第二遍。
 *
 *   2. **失败比成功显眼**。用户来这块是查"为什么没成"，
 *      所以失败节点红、失败卡片左侧红条、失败原因完整显示。
 *
 *   3. **每秒只动倒计时那一小块**。整卡重绘会在滚动时抖、也会抢选中。
 *      所以结构只在数据指纹变化时重建，倒计时走单独的一遍轻量更新。
 *
 *   4. **不碰 account.js / account_flow.js 的任何全局**。
 *      自己找 DOM、自己拉 token，互不依赖 —— 那两块各有自己的轮询。
 */
(function () {
  "use strict";

  var POLL_MS = 4000;         // 数据轮询
  var TICK_MS = 1000;         // 倒计时本地步进
  var LIST_MAX = 8;

  var elList = null, elDot = null, elSub = null, elStats = null;
  var lastSig = "";           // 数据指纹：变了才重建 DOM
  var lastItems = [];         // 最近一次数据（倒计时 tick 用）
  var timerPoll = 0, timerTick = 0;
  var root = null;

  /* ------------------------------------------------------------ 工具 */

  function token() {
    var boot = (root && root.getAttribute("data-token")) || "";
    if (boot) return boot;
    try { return localStorage.getItem("ai_token") || ""; } catch (e) { return ""; }
  }

  function esc(s) {
    return String(s == null ? "" : s).replace(/[&<>"']/g, function (c) {
      return ({ "&": "&amp;", "<": "&lt;", ">": "&gt;",
                '"': "&quot;", "'": "&#39;" })[c];
    });
  }

  function px(v) {
    var n = Number(v);
    if (!isFinite(n) || n <= 0) return "--";
    return n >= 1000 ? n.toFixed(2) : n.toFixed(3);
  }

  /* 秒 → 「42 分」「1 小时 07 分」「38 秒」。只在展示层做，不改判定。 */
  function fmtRemain(sec) {
    sec = Math.max(0, Math.floor(sec));
    if (sec >= 3600) {
      var h = Math.floor(sec / 3600), m = Math.floor((sec % 3600) / 60);
      return h + " 小时 " + (m < 10 ? "0" : "") + m + " 分";
    }
    if (sec >= 60) return Math.floor(sec / 60) + " 分 " + (sec % 60) + " 秒";
    return sec + " 秒";
  }

  /* ------------------------------------------------------- 单卡渲染 */

  var VERDICT_LABEL = {
    blocked: "被拦", placed: "已挂单", filled: "持仓中",
    done: "已结束", void: "已作废", waiting: "等待中"
  };

  function cardHtml(it, isLive) {
    var v = it.verdict_code || "waiting";
    var sideChar = it.side === "做多" ? "多" : (it.side === "做空" ? "空" : "?");

    var steps = (it.steps || []).map(function (s) {
      var ok = s.ok ? "1" : "0";
      return '<div class="xf-step" data-ok="' + ok + '" data-k="' + esc(s.k) + '">' +
        '<div class="xf-step-h">' +
          '<span class="xf-step-t">' + esc((s.ts ? timeOf(s.ts) : "")) + '</span>' +
          '<span class="xf-step-l">' + esc(s.label || "") + '</span>' +
        '</div>' +
        (s.detail ? '<div class="xf-step-d">' + esc(s.detail) + '</div>' : "") +
      '</div>';
    }).join("");

    var tries = Number(it.attempts || 0);
    var max = Number(it.max_attempts || 12);
    /* ★ 尝试次数可能**超过**上限（上限是 2026-12-03 才加的判据，
       在此之前的老计划已经试了十几次）。写 "16/12" 看起来像算错了，
       所以超限时换个说法 —— 它本身就是"这条计划太久没成"的强信号。 */
    var triesTxt = tries > max
      ? ("尝试 " + tries + " 次·超限 " + max)
      : ("尝试 " + tries + "/" + max);
    var warn = tries >= max ? "2" : (tries >= Math.max(3, max - 3) ? "1" : "0");

    return '<article class="xf-card" data-v="' + esc(v) + '"' +
             (isLive ? ' data-live="1"' : "") + '>' +
      '<div class="xf-row1">' +
        '<span class="xf-kind" title="' + esc(it.kind) + '">' + esc(it.kind || "--") + '</span>' +
        '<span class="xf-side" data-s="' + sideChar + '">' + esc(it.side || "") + '</span>' +
        '<span class="xf-verdict">' + esc(VERDICT_LABEL[v] || v) + '</span>' +
      '</div>' +
      '<div class="xf-px">' +
        '<div><span>入场</span><b>' + px(it.order_price) + '</b></div>' +
        '<div><span>止损</span><b>' + px(it.stop_price) + '</b></div>' +
        '<div><span>目标</span><b>' + px(it.target_price) + '</b></div>' +
      '</div>' +
      '<div class="xf-tl">' + steps + '</div>' +
      '<div class="xf-foot">' +
        '<span class="xf-tries" data-w="' + warn + '">' + esc(triesTxt) + '</span>' +
        etaHtml(it) +
      '</div>' +
    '</article>';
  }

  /* 底部：何时撤单 + 还剩多久。`data-src` 决定文案口径，
     ★ 三种口径必须说清 —— 把"重试兜底"说成"计划到期"就是骗人。

     ★ 终态（已止盈/已止损/已作废）**不画倒计时**：给一条已经走完的计划
       画一条空进度条 + "已到期"，读起来像"出问题了"，而它其实好好地结束了。
       终态改说"用了多久"，那才是回头看时想知道的。 */
  function etaHtml(it) {
    var src = it.deadline_src || "none";
    if (src === "finished" || it.terminal) {
      var dur = Number(it.duration_s || 0);
      var txt = dur > 0
        ? (it.verdict + " · 历时 " + fmtRemain(dur))
        : it.verdict;
      return '<span class="xf-eta" data-none="1">' + esc(txt) + '</span>';
    }
    var remain = Number(it.remain_s || 0);
    if (src === "none" || !it.deadline_ts) {
      return '<span class="xf-eta" data-none="1" data-dl="' + esc(it.id) + '">' +
        '无撤单期限（horizon=0）</span>';
    }
    var totalMs = etaSpanMs(it);
    var pct = totalMs > 0
      ? Math.max(0, Math.min(100, (remain * 1000 / totalMs) * 100))
      : 0;
    var urgent = remain <= 0 ? "2" : (remain <= 300 ? "2" : (remain <= 900 ? "1" : "0"));
    var word = src === "retry_cap" ? "重试兜底到" : "预计撤销";
    return '<span class="xf-eta" data-urgent="' + urgent + '" data-dl="' + esc(it.id) + '"' +
             ' data-ts="' + (it.deadline_ts || 0) + '" data-span="' + totalMs + '">' +
      '<span class="xf-bar"><i style="width:' + pct.toFixed(1) + '%"></i></span>' +
      (remain > 0
        ? esc(word + " " + (it.deadline_at || "") + "（还剩 " + fmtRemain(remain) + "）")
        : esc(word + " " + (it.deadline_at || "") + "（已到期）")) +
    '</span>';
  }

  /* 总时长：截止 - 起点。起点取"挂单时刻 or 信号时刻"，与服务端口径一致。 */
  function etaSpanMs(it) {
    var base = Number(it.placed_ts || 0) || Number(it.signal_ts || 0);
    var dl = Number(it.deadline_ts || 0);
    if (!base || !dl || dl <= base) return 0;
    return dl - base;
  }

  function timeOf(ms) {
    var d = new Date(Number(ms));
    if (isNaN(d.getTime())) return "";
    function p(n) { return (n < 10 ? "0" : "") + n; }
    return p(d.getHours()) + ":" + p(d.getMinutes()) + ":" + p(d.getSeconds());
  }

  /* ------------------------------------------------------- 列表渲染 */

  function counts(items) {
    var c = { blocked: 0, placed: 0, filled: 0, active: 0 };
    items.forEach(function (it) {
      var v = it.verdict_code;
      if (v === "blocked") c.blocked++;
      if (v === "placed") c.placed++;
      if (v === "filled") c.filled++;
      if (v === "blocked" || v === "placed" || v === "waiting") c.active++;
    });
    return c;
  }

  function sigOf(items) {
    /* 指纹只取"会改变结构"的字段。倒计时变化不该触发重建。 */
    return items.map(function (it) {
      return [it.id, it.state, it.verdict_code, it.attempts,
              (it.steps || []).length,
              (it.steps || []).map(function (s) { return s.label; }).join("|")].join("~");
    }).join("@@");
  }

  function render(items, meta) {
    lastItems = items || [];
    var c = counts(lastItems);

    if (elDot) elDot.setAttribute("data-live", c.active > 0 ? "1" : "0");
    if (elSub) {
      elSub.textContent = c.active > 0 ? (c.active + " 条在途") : "无在途计划";
    }
    if (elStats) {
      elStats.innerHTML =
        '<span class="xf-stat" data-k="blocked"><b>' + c.blocked + '</b>被拦</span>' +
        '<span class="xf-stat" data-k="placed"><b>' + c.placed + '</b>已挂</span>' +
        '<span class="xf-stat" data-k="filled"><b>' + c.filled + '</b>持仓</span>';
    }

    if (!elList) return;
    if (!lastItems.length) {
      elList.innerHTML =
        '<div class="xf-empty">' +
          '<div class="xf-empty-t">还没有任何计划</div>' +
          '<div class="xf-empty-d">信号成立后会在这里逐条展开：' +
          '被哪道闸拦下、交易所怎么回、挂上了没有、还有多久被撤。</div>' +
        '</div>';
      return;
    }

    elList.innerHTML = lastItems.map(function (it, i) {
      return cardHtml(it, i === 0);
    }).join("");
  }

  /* -------------------------------------------------- 倒计时步进 */

  function tick() {
    var nodes = elList ? elList.querySelectorAll(".xf-eta[data-ts]") : [];
    var now = Date.now();
    Array.prototype.forEach.call(nodes, function (n) {
      var dl = Number(n.getAttribute("data-ts") || 0);
      var span = Number(n.getAttribute("data-span") || 0);
      if (!dl) return;
      var remain = Math.max(0, Math.round((dl - now) / 1000));
      var i = n.querySelector("i");
      if (i && span > 0) {
        i.style.width = Math.max(0, Math.min(100, (remain * 1000 / span) * 100)).toFixed(1) + "%";
      }
      n.setAttribute("data-urgent", remain <= 0 || remain <= 300 ? "2"
                              : (remain <= 900 ? "1" : "0"));
      var txt = n.lastChild;
      if (txt && txt.nodeType === 3) {
        var word = n.textContent.indexOf("重试兜底") >= 0 ? "重试兜底到" : "预计撤销";
        var at = n.getAttribute("data-at") || "";
        txt.nodeValue = " " + (remain > 0
          ? (word + " " + at + "（还剩 " + fmtRemain(remain) + "）")
          : (word + " " + at + "（已到期）"));
      }
    });
  }

  /* 让 tick 能读到截止时刻文案（它不在 data 属性里，避免二次解析 HTML） */
  function stampAt() {
    if (!elList) return;
    Array.prototype.forEach.call(
      elList.querySelectorAll(".xf-eta[data-ts]"), function (n) {
        if (n.getAttribute("data-at")) return;
        var m = /(\d\d-\d\d \d\d:\d\d:\d\d)/.exec(n.textContent || "");
        if (m) n.setAttribute("data-at", m[1]);
      });
  }

  /* ------------------------------------------------------------ 拉取 */

  function fetchFlow() {
    var tk = token();
    var headers = { "Accept": "application/json" };
    if (tk) headers["X-Auth-Token"] = tk;
    return fetch("/api/trade/exec-flow?limit=" + LIST_MAX,
                 { headers: headers, credentials: "same-origin" })
      .then(function (r) {
        if (!r.ok) throw new Error("HTTP " + r.status);
        return r.json();
      });
  }

  function refresh() {
    fetchFlow().then(function (d) {
      var items = (d && d.items) || [];
      var sig = sigOf(items);
      if (sig !== lastSig) {
        lastSig = sig;
        render(items, d);
        stampAt();
      } else {
        lastItems = items;   // 结构没变，但 remain_s 可能更新
      }
      tick();
    }).catch(function (e) {
      if (!elList) return;
      /* 出错时**不要**清空已有卡片：一次超时不该让用户以为计划消失了。
         只在原本就空的时候显示错误。 */
      if (!lastItems.length) {
        elList.innerHTML =
          '<div class="xf-empty" data-err="1">' +
            '<div class="xf-empty-t">读不到执行链路</div>' +
            '<div class="xf-empty-d">' + esc(String(e && e.message || e)) +
            ' —— 会自动重试。</div>' +
          '</div>';
      }
    });
  }

  /* ------------------------------------------------------------ 启动 */

  function boot() {
    root = document.getElementById("acct-root");
    elList = document.getElementById("xf-list");
    elDot = document.getElementById("xf-dot");
    elSub = document.getElementById("xf-sub");
    elStats = document.getElementById("xf-stats");
    if (!elList) return;

    refresh();
    timerPoll = setInterval(refresh, POLL_MS);
    timerTick = setInterval(function () { tick(); }, TICK_MS);

    /* 页面隐藏时不轮询：后台标签页跑轮询纯属浪费 CPU，
       回来时 refresh() 一次就补齐了（数据本来是幂等快照）。 */
    document.addEventListener("visibilitychange", function () {
      if (document.hidden) {
        clearInterval(timerPoll); clearInterval(timerTick);
        timerPoll = timerTick = 0;
      } else if (!timerPoll) {
        refresh();
        timerPoll = setInterval(refresh, POLL_MS);
        timerTick = setInterval(function () { tick(); }, TICK_MS);
      }
    });
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", boot);
  } else {
    boot();
  }
})();

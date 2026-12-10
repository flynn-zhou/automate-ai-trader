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
 *   2. **失败比成功显眼**。用户来这块是查"为什么没成"。
 *
 *   3. **默认只展开最近 3 条**（用户 2026-12-04 原话：
 *      「默认展开最近 3 个卡，其余的默认折叠，这块区域放不下几块」）。
 *      折叠态**仍然显示方向、时间、判定**和最近一步的说明 ——
 *      收起不等于看不见，只是不占高度。
 *
 *   4. **展开状态是用户的，不是数据的**。轮询重绘必须保留用户手动
 *      展开/收起的卡，否则每次 4 秒一到就"弹回去"，人根本没法读。
 *
 *   5. **不碰 account.js / account_flow.js 的任何全局**。
 */
(function () {
  "use strict";

  var POLL_MS = 4000;         // 数据轮询
  var TICK_MS = 1000;         // 倒计时本地步进
  /* 2026-12-08: 原来 12 条，历史全在窗口外（用户实测：已结束的翻不到）。
   放到 30 —— 竖排卡片，30 条仍在可滚动范围内。 */
  var LIST_MAX = 30;
  var DEFAULT_OPEN = 3;       // 默认展开最近几条

  var elList = null, elDot = null, elSub = null, elStats = null;
  var lastSig = "";
  var lastItems = [];
  var timerPoll = 0, timerTick = 0;
  var root = null;
  var openSet = null;         // null = 还没初始化过（首次渲染时展开前 3 条）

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

  function fmtRemain(sec) {
    sec = Math.max(0, Math.floor(sec));
    if (sec >= 3600) {
      var h = Math.floor(sec / 3600), m = Math.floor((sec % 3600) / 60);
      return h + " 小时 " + (m < 10 ? "0" : "") + m + " 分";
    }
    if (sec >= 60) return Math.floor(sec / 60) + " 分 " + (sec % 60) + " 秒";
    return sec + " 秒";
  }

  function timeOf(ms) {
    var d = new Date(Number(ms));
    if (isNaN(d.getTime())) return "";
    function p(n) { return (n < 10 ? "0" : "") + n; }
    return p(d.getHours()) + ":" + p(d.getMinutes()) + ":" + p(d.getSeconds());
  }

  /* ------------------------------------------------------- 单卡渲染 */

  var VERDICT_LABEL = {
    blocked: "被拦", placed: "已挂单", filled: "持仓中",
    done: "已结束", void: "已作废", waiting: "等待中"
  };

  /* openSet 是**普通对象**（id → 1），不是 Set。
     ★ 2026-12-04：这里原来写 `openSet.has(id)`，而赋值处早就换成对象了，
       于是第一次渲染就抛 TypeError，被 `.catch` 吞掉 → 整块面板全白。
       闸（tools/check_execflow_ui.js）现在会盯死这个。 */
  function isOpen(id) {
    return !!(openSet && openSet[id]);
  }

  /* 数量（BTC）。0 表示「不知道」，显示 — 而不是 0 —— 未知不等于零。 */
  function fmtQty(v) {
    var q = Number(v);
    if (!isFinite(q) || q <= 0) return "—";
    /* 币安 BTC 永续最小单位 0.001，但用 6 位能同时表达 0.001 与小仓，
       末尾多余的 0 去掉，避免 0.020000 这种读起来像精度的噪声。 */
    return q.toFixed(6).replace(/0+$/, "").replace(/\.$/, "") + " BTC";
  }

  /* --------------------------------------------------- 终态盈亏（胜负 + U） */

  /* ★★ 2026-12-08 用户原话：「已结束的单子看不出赢还是输、赚了多少 U」。

     口径全部由后端给（/api/trade/exec-flow 的 it.pnl），前端只负责画 ——
     在这里重算一遍就会和 trades 表出现两个说法，而"同一件事两个说法"
     正是这个项目最贵的一类 bug。

     四种情形必须在界面上**长得不一样**，因为它们要的处置完全不同：
       win / loss / flat  真的结算了，有数字
       price_unknown      出场价是占位价（exit_price_known=0）→ 盈亏不可信
                          ★ T162 事故：这种行显示一个假数字比不显示危险得多
       no_trade           压根没有成交记录（例如没挂出去就作废了）
       no_pnl             有成交记录但盈亏列为空（老数据/写账失败）
     后三种一律**不显示数字**，只说"不知道"，并且说清是哪一种不知道。 */
  var PNL_LABEL = { win: "胜", loss: "负", flat: "平" };
  var PNL_WHY = {
    price_unknown: "出场价是占位价（exit_price_known=0），这一笔的盈亏不可信，不显示数字",
    no_trade: "没有对应的成交记录（这条计划没有真的成交）",
    no_pnl: "有成交记录，但盈亏字段是空的",
    r_only: "这一笔只有 R 倍数记录，没有可靠的成交金额"
  };

  function fmtU(v) {
    var n = Number(v);
    if (!isFinite(n)) return "";
    /* 正数显式带 +：胜负靠标记判，金额靠符号读，两者都不许靠猜。 */
    return (n > 0 ? "+" : (n < 0 ? "-" : "")) + Math.abs(n).toFixed(2) + "U";
  }

  function pnlHtml(it) {
    var p = it && it.pnl;
    if (!p) return "";
    var o = p.outcome || "unknown";
    /* 毛/净按后端给的口径说，不自己猜：row_gross 是「由出场价与入场价算得」，
       同样不含手续费；row_r 只有 R 倍数，根本没有金额。 */
    var srcTxt = (p.src === "gross")
      ? "毛盈亏（pnl_gross，未扣手续费）"
      : (p.src === "row_gross"
         ? "毛盈亏（由出场价与入场价算得，未扣手续费）"
         : (p.src === "row_r"
            ? "只有 R 倍数，没有可靠的金额"
            : "净盈亏（pnl_net，已扣手续费）"));
    if (p.known && PNL_LABEL[o]) {
      return '<span class="xf-wl" data-o="' + esc(o) + '"' +
             ' data-src="' + esc(p.src || "") + '"' +
             ' title="' + esc((PNL_LABEL[o]) + " · " + srcTxt) + '">' +
             esc(PNL_LABEL[o]) + ' <b>' + esc(fmtU(p.u)) + '</b></span>';
    }
    /* 只有 R 倍数：胜负照显示，金额位置写 R，不拿 R 冒充 U。
       历史行（trades.thesis_id 是今天才加的列，老成交配不上）走这条。 */
    if (p.reason === "r_only" && PNL_LABEL[o]) {
      var _r = Number(p.net_r);
      var _rtxt = isFinite(_r)
        ? ((_r > 0 ? "+" : "") + _r.toFixed(2) + "R") : "R";
      return '<span class="xf-wl" data-o="' + esc(o) + '"' +
             ' data-src="row_r" title="' + esc(PNL_LABEL[o] + " · " + srcTxt) + '">' +
             esc(PNL_LABEL[o]) + ' <b>' + esc(_rtxt) + '</b></span>';
    }
    /* 不知道就说"不知道"，而且说清是哪一种不知道 ——
       「价未知」「无成交」「盈亏未知」三者在用户眼里是三条不同的处置。 */
    var txt = p.reason === "price_unknown" ? "价未知"
            : (p.reason === "no_trade" ? "无成交" : "盈亏未知");
    return '<span class="xf-wl" data-o="unknown" data-why="' +
           esc(p.reason || "") + '" title="' +
           esc(PNL_WHY[p.reason] || "盈亏未知") + '">' + esc(txt) + '</span>';
  }

  function cardHtml(it, isLive) {
    var v = it.verdict_code || "waiting";
    var sideChar = it.side === "做多" ? "多" : (it.side === "做空" ? "空" : "?");
    var open = isOpen(it.id);

    /* ★ 头行是**读数线**：方向 → 数量 → 时间 → 判定。
       ★ 2026-12-05：用户「执行链路看不到做多做空的BTC数量」——
         数量进头行，紧跟方向之后，因为它和方向共同定义「这一笔是什么」。 */
    var head =
      '<button type="button" class="xf-head" data-toggle="' + esc(it.id) + '"' +
        ' aria-expanded="' + (open ? "true" : "false") + '">' +
        '<span class="xf-caret">▶</span>' +
        '<span class="xf-side" data-s="' + sideChar + '">' + esc(it.side || "?") + '</span>' +
        '<span class="xf-qty" title="下单数量（来自交易所那张单/持仓）">' +
          esc(fmtQty(it.qty)) + '</span>' +
        '<span class="xf-time">' + esc(it.signal_at && it.signal_at !== "--" ? it.signal_at : "--") + '</span>' +
        '<span class="xf-verdict">' + esc(VERDICT_LABEL[v] || v) + '</span>' +
      '</button>' +
      /* ★ 2026-12-08：胜/负 + U 数**独占一行**，不挤进上面那条读数线。
         头行已经很满（方向/数量/时间/判定），再塞一个金额必然把某一格挤掉；
         而这一格是用户专门要来看的，不能被挤。折叠态同样可见。 */
      pnlHtml(it) +
      '<span class="xf-kind" title="' + esc(it.kind) + '">' + esc(it.kind || "--") + '</span>';

    /* 折叠态：仍然给最近一步的说明，收起不等于看不见 */
    if (!open) {
      return '<article class="xf-card" data-v="' + esc(v) + '" data-open="0"' +
               (isLive ? ' data-live="1"' : "") + '>' +
        head + '<span class="xf-brief">' + briefHtml(it) + '</span></article>';
    }

    return '<article class="xf-card" data-v="' + esc(v) + '" data-open="1"' +
             (isLive ? ' data-live="1"' : "") + '>' +
      head +
      bodyHtml(it, stepsHtmlOf(it)) +
    '</article>';
  }

  /* ★★ T224（2026-12-10）：「这张计划在交易所上对应哪张单」。

     用户原话：「生产有一条 47870.8 的挂单，但是在执行链路看不到？
               我想取消来着！」
     那张单是 SELL STOP（条件单），价格只存在于交易所上：面板原来只显示
     **计划的入场价**，于是看到 47870.8 的人无法确认它属于哪条计划，
     也无法确认自己是条件单还是限价单 —— 更别说撤它。

     ★ 这里**只画后端给的 `it.working`**，绝不自己推算价格：
       价格只能来自交易所那张单，推算就是第二个事实源。
     ★ `is_algo` 为 null 时显示「类型未知」，不许默认成普通单。 */
  function workHtml(it) {
    var w = it.working;
    if (!w) {
      return '<div class="xf-work" data-none="1">' +
        '<span>交易所挂单</span>' +
        '<b>无 —— 这张计划当前在交易所上没有对应的单</b></div>';
    }
    var isStop = String(w.type || "").toUpperCase() === "STOP";
    var tag = w.is_algo === true ? "条件单"
            : (w.is_algo === false ? "普通单" : "类型未知");
    var pxTxt = (isStop && Number(w.stop_price || 0) > 0)
      ? ("触发 " + px(Number(w.stop_price || 0)))
      : px(Number(w.price || 0));
    var dead = Number(it.manual_stop_ts || 0) > 0;
    var btn = (it.stoppable && !dead)
      ? '<button type="button" class="xf-stop" data-tid="' + esc(it.id) +
        '">终止该计划</button>'
      : (dead ? '<span class="dim">已人工终止</span>' : '');
    return '<div class="xf-work">' +
      '<span>交易所挂单</span>' +
      '<b>' + esc(String(w.type || "?")) + ' ' + pxTxt +
      ' × ' + esc(fmtQty(w.qty)) +
      ' <em>' + esc(tag) + '</em></b>' + btn + '</div>';
  }

  /* 终止：复用 T218 的唯一入口 /api/pending/thesis/stop（不在这里写撤单逻辑）。
     撤单要 client_id 口径、要判「撤失败可能是已成交」、要按事实落终态 ——
     那些交易所知识全仓只有 engine.manual_stop 一份。 */
  function onStop(ev) {
    var btn = ev.target.closest ? ev.target.closest(".xf-stop") : null;
    if (!btn) return;
    ev.preventDefault();
    ev.stopPropagation();
    var tid = btn.getAttribute("data-tid");
    if (!tid) return;
    var reason = window.prompt("人工终止原因（必填，会写进留痕）：\n" + tid);
    if (reason === null) return;
    reason = String(reason).trim();
    if (!reason) {
      window.alert("原因必填 —— 三个月后要能看懂为什么终止。");
      return;
    }
    if (!window.confirm("确认单方面终止？\n只终止计划，不平仓。\n\n" + tid)) return;
    btn.disabled = true;
    var tk = token();
    var headers = { "Content-Type": "application/json",
                    "Accept": "application/json" };
    if (tk) headers["X-Auth-Token"] = tk;
    fetch("/api/pending/thesis/stop", {
      method: "POST",
      headers: headers,
      credentials: "same-origin",
      body: JSON.stringify({ thesis_id: tid, reason: reason })
    }).then(function (r) {
      return r.json().then(function (d) { return { ok: r.ok, d: d }; });
    }).then(function (x) {
      btn.disabled = false;
      var ok = x.ok && x.d && x.d.ok;
      window.alert(ok
        ? ("已终止：" + (x.d.detail || x.d.state || "ok"))
        : ("终止失败：" + ((x.d && (x.d.error || x.d.detail)) || "未知")));
      lastSig = "";
      refresh();
    }).catch(function (e) {
      btn.disabled = false;
      window.alert("终止请求失败：" + String((e && e.message) || e));
    });
  }

  /* 展开体单独一份，是为了**就地展开**（见 onToggle）：
     折叠卡点开时不必重绘整张列表，否则滚动条会跳。 */
  function bodyHtml(it, stepsHtml) {
    var tries = Number(it.attempts || 0);
    var max = Number(it.max_attempts || 12);
    var triesTxt = tries > max
      ? ("尝试 " + tries + " 次·超限 " + max)
      : ("尝试 " + tries + "/" + max);
    var warn = tries >= max ? "2" : (tries >= Math.max(3, max - 3) ? "1" : "0");
    return '<div class="xf-body">' +
      '<div class="xf-px">' +
        '<div><span>入场</span><b>' + px(it.order_price) + '</b></div>' +
        '<div><span>止损</span><b>' + px(it.stop_price) + '</b></div>' +
        '<div><span>目标</span><b>' + px(it.target_price) + '</b></div>' +
      '</div>' +
      workHtml(it) +
      '<div class="xf-tl">' + stepsHtml + '</div>' +
      '<div class="xf-foot">' +
        '<span class="xf-tries" data-w="' + warn + '">' + esc(triesTxt) + '</span>' +
        etaHtml(it) +
      '</div>' +
    '</div>';
  }

  /* 折叠态那一行附注（收起≠看不见） */
  function briefHtml(it) {
    var last = (it.steps && it.steps.length) ? it.steps[it.steps.length - 1] : null;
    return last
      ? (esc(last.label) + (last.detail ? '：<b>' + esc(last.detail) + "</b>" : ""))
      : "（还没有动作）";
  }

  function stepsHtmlOf(it) {
    return (it.steps || []).map(function (s) {
      return '<div class="xf-step" data-ok="' + (s.ok ? "1" : "0") + '" data-k="' + esc(s.k) + '">' +
        '<div class="xf-step-h">' +
          '<span class="xf-step-t">' + esc((s.ts ? timeOf(s.ts) : "")) + '</span>' +
          '<span class="xf-step-l">' + esc(s.label || "") + '</span>' +
        '</div>' +
        (s.detail ? '<div class="xf-step-d">' + esc(s.detail) + '</div>' : "") +
      '</div>';
    }).join("");
  }

  function etaHtml(it) {
    var src = it.deadline_src || "none";
    if (src === "finished" || it.terminal) {
      var dur = Number(it.duration_s || 0);
      return '<span class="xf-eta" data-none="1">' +
        esc(dur > 0 ? (it.verdict + " · 历时 " + fmtRemain(dur)) : it.verdict) +
      '</span>';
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
    var urgent = remain <= 300 ? "2" : (remain <= 900 ? "1" : "0");
    var word = src === "retry_cap" ? "重试兜底到" : "预计撤销";
    return '<span class="xf-eta" data-urgent="' + urgent + '" data-dl="' + esc(it.id) + '"' +
             ' data-ts="' + (it.deadline_ts || 0) + '" data-span="' + totalMs + '"' +
             ' data-at="' + esc(it.deadline_at || "") + '" data-word="' + esc(word) + '">' +
      '<span class="xf-bar"><i style="width:' + pct.toFixed(1) + '%"></i></span>' +
      '<span class="xf-eta-t">' + esc(etaText(word, it.deadline_at, remain)) + '</span>' +
    '</span>';
  }

  function etaText(word, at, remain) {
    return remain > 0
      ? (word + " " + (at || "") + "（还剩 " + fmtRemain(remain) + "）")
      : (word + " " + (at || "") + "（已到期）");
  }

  function etaSpanMs(it) {
    var base = Number(it.placed_ts || 0) || Number(it.signal_ts || 0);
    var dl = Number(it.deadline_ts || 0);
    if (!base || !dl || dl <= base) return 0;
    return dl - base;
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

  /* 指纹只取"会改变结构"的字段 —— 倒计时变化不该触发重建，
     展开状态变化由用户操作直接改 DOM（见 onToggle）。 */
  function sigOf(items) {
    return items.map(function (it) {
      return [it.id, it.state, it.verdict_code, it.attempts,
              (it.steps || []).length,
              (it.steps || []).map(function (s) { return s.label; }).join("|"),
              /* ★★ T224：**交易所上那张单**也是要画的事实。不纳入签名，
                 单子被撤/被换之后签名不变 → 面板不重绘 → 用户又变成
                 「看不到那张单」，而数据其实早就变了。 */
              (it.working
                ? [it.working.type, it.working.price, it.working.stop_price,
                   it.working.qty, it.working.is_algo].join("/")
                : "-"),
              Number(it.manual_stop_ts || 0)].join("~");
    }).join("@@");
  }

  function ensureDefaults(items) {
    if (openSet === null) {
      openSet = {};
      items.slice(0, DEFAULT_OPEN).forEach(function (it) { openSet[it.id] = 1; });
    }
  }

  function render(items) {
    lastItems = items || [];
    ensureDefaults(lastItems);

    var c = counts(lastItems);
    if (elDot) elDot.setAttribute("data-live", c.active > 0 ? "1" : "0");
    if (elSub) elSub.textContent = c.active > 0 ? (c.active + " 条在途") : "无在途计划";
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

    var openN = lastItems.filter(function (it) { return isOpen(it.id); }).length;
    var folded = lastItems.length - openN;

    elList.innerHTML = lastItems.map(function (it, i) {
      return cardHtml(it, i === 0);
    }).join("") + (folded > 0
      ? '<div class="xf-more">还有 ' + folded + ' 条已折叠 · 点标题行展开</div>'
      : "");

    stampTicks();
  }

  /* 让倒计时步进能拿到文案片段（避免二次解析 innerHTML） */
  function stampTicks() {
    Array.prototype.forEach.call(
      elList.querySelectorAll(".xf-eta[data-ts]"), function (n) {
        n.setAttribute("data-ok", "1");
      });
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
      n.setAttribute("data-urgent", remain <= 300 ? "2" : (remain <= 900 ? "1" : "0"));
      var t = n.querySelector(".xf-eta-t");
      if (t) {
        t.textContent = etaText(n.getAttribute("data-word") || "预计撤销",
                               n.getAttribute("data-at") || "", remain);
      }
    });
  }

  /* ------------------------------------------------------ 折叠交互 */

  function onToggle(ev) {
    var btn = ev.target.closest ? ev.target.closest("[data-toggle]") : null;
    if (!btn) return;
    var id = btn.getAttribute("data-toggle");
    if (!id) return;
    if (openSet[id]) delete openSet[id];
    else openSet[id] = 1;
    var card = btn.closest(".xf-card");
    if (!card) return;
    var open = !!openSet[id];
    card.setAttribute("data-open", open ? "1" : "0");
    btn.setAttribute("aria-expanded", open ? "true" : "false");

    var it = lastItems.filter(function (x) { return x.id === id; })[0];
    var body = card.querySelector(".xf-body");
    var brief = card.querySelector(".xf-brief");

    if (open && !body) {
      /* ★ 就地插入展开体，**不整表重绘**：
         重绘会让这块列表的 scrollTop 跳走 —— 用户正在第 6 条上点开，
         结果视线被甩回顶部，等于没点成功。
         （2026-12-04 用户投诉「下面的卡片点击高度只能看到一行内容」，
           查下来一半是被 flex 压扁，另一半就是这种重绘/跳动的观感。） */
      if (brief) brief.remove();
      var wrap = document.createElement("div");
      wrap.innerHTML = it ? bodyHtml(it, stepsHtmlOf(it)) : "";
      if (wrap.firstChild) card.appendChild(wrap.firstChild);
    } else if (!open && body) {
      body.remove();
      var span = document.createElement("span");
      span.className = "xf-brief";
      span.innerHTML = it ? briefHtml(it) : "（还没有动作）";
      card.appendChild(span);
    }
    tick();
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
        render(items);
      } else {
        lastItems = items;
      }
      tick();
    }).catch(function (e) {
      if (!elList) return;
      /* ★★ 绝不静默（2026-12-04 真踩到）：
         这里原来只写「没数据才显示错误」，于是**渲染抛异常时页面全白、
         控制台一声不响** —— fetch 回来了、数据也在，就是没卡片，
         而且看起来跟"还没有计划"一模一样。这正是这个项目最贵的 bug 类型：
         沉默的失效比报错危险得多。

         现在：无论有没有旧数据都留痕（console），并且页面给可见告警。 */
      if (window.console && console.error) {
        console.error("[exec-flow] 执行链路渲染失败", e);
      }
      var hint = String((e && (e.message || e)) || "未知错误");
      if (!lastItems.length) {
        elList.innerHTML =
          '<div class="xf-empty" data-err="1">' +
            '<div class="xf-empty-t">读不到执行链路</div>' +
            '<div class="xf-empty-d">' + esc(hint) + ' —— 会自动重试。</div>' +
          '</div>';
      } else {
        /* 有旧卡片就保留（一次解析失败不该把历史清空），
           但在顶部挂一条可见告警，免得用户把陈旧数据当真。 */
        var bar = elList.querySelector(".xf-errbar");
        if (!bar) {
          bar = document.createElement("div");
          bar.className = "xf-errbar";
          elList.insertBefore(bar, elList.firstChild);
        }
        bar.textContent = "本轮刷新失败，下面可能是旧数据：" + hint.slice(0, 120);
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

    elList.addEventListener("click", onToggle);
    elList.addEventListener("click", onStop);   // T224：交易所挂单的终止按钮

    refresh();
    timerPoll = setInterval(refresh, POLL_MS);
    timerTick = setInterval(tick, TICK_MS);

    document.addEventListener("visibilitychange", function () {
      if (document.hidden) {
        clearInterval(timerPoll); clearInterval(timerTick);
        timerPoll = timerTick = 0;
      } else if (!timerPoll) {
        refresh();
        timerPoll = setInterval(refresh, POLL_MS);
        timerTick = setInterval(tick, TICK_MS);
      }
    });
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", boot);
  } else {
    boot();
  }
})();

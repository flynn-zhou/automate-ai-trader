/* 账户数据流场（docs/SPEC-账户模块.md §7）。
   ---------------------------------------------------------------- 设计立场
   §7.1 的张力是「炫酷 ↔ 如实」。做法不是折中，而是分两层：
     · 视觉层（Canvas 2D，占满屏）：一眼看清账户此刻的**形状**，可以粗略；
     · 证据层（底部等宽文本带）：一行不差，可搜索可回溯，**必须精确**。
   所以本文件里所有视觉元素都从真实字段算出来（§7.4 第 1 条）：
     核心半径 = log(equity)…         ← snapshot.equity
     内核亮度 = available/equity     ← snapshot.available
     轨道半径 = notional/equity      ← order.notional（缺失时 qty*price）
     轨道角度 = 距成交的百分比        ← order.price vs 持仓的 mark
     壳厚度   = 仓位名义/权益         ← position.qty*mark / equity
     壳颜色   = 浮盈浮亏连续插值      ← position.upnl
     河流光条 = kind/金额/时间        ← event.kind / payload / ts
   算不出来的就不画（例如没有 mark 价时，光点画成空心圆并标注「无行情」），
   不做任何装饰性运动；唯一允许的例外是层 0 那层极低对比度的粒子噪声（代表时间在走）。

   数据只来自 /ws/account 的四种消息；seq 空洞一律在证据带插红色 [GAP] 记录。 */
(function () {
  "use strict";

  /* ============================================================ 0. 令牌与地址
     与 board.js 完全同一套规则（第 N 轮结论）：
       https（走域名/反代）-> 同源 wss://<location.host>/...
       http （本地直连 8090）-> 端口 +1（8091）
       令牌：地址栏 ?token= > 服务端注入 > localStorage > **登录态换来的**
     路径换成 /ws/account（后端的鉴权与端口完全复用，不用另开一套）。

     ★ 2026-12-08（A1 的回归）：服务端不再往 HTML 里注入令牌（A1 审计关掉的
       口子，对的），于是**用登录 session 打开 /account** 的人这一头没有任何
       令牌来源 → ws 地址裸连 → 服务端 401 → 页面永远「断开，重连中…」。
       修法与 /api/* 同一个双通道口径：拿已有的登录态去换一次连接凭证
       （见下面 0b 段），不新开第二套鉴权。 */
  var WS_PORT = (location.port ? parseInt(location.port, 10) + 1 : 8091);
  var ROOT = document.getElementById("acct-root");
  var BOOT_TOKEN = (ROOT && ROOT.getAttribute("data-token")) || "";

  var TOKEN = (function () {
    var m = /[?&]token=([^&#]+)/.exec(location.search || "");
    if (m) {
      var v = decodeURIComponent(m[1]);
      try { localStorage.setItem("ai_token", v); } catch (e) {}
      return v;
    }
    if (BOOT_TOKEN) {                     /* 登录态页面拿到的服务端现值，比 localStorage 可靠 */
      try { localStorage.setItem("ai_token", BOOT_TOKEN); } catch (e) {}
      return BOOT_TOKEN;
    }
    try { return localStorage.getItem("ai_token") || ""; } catch (e) { return ""; }
  })();

  /* ★★ 2026-12-08：地址改成**可重建**的。
     原来它是启动时拼一次的常量；而令牌现在是**启动之后**才可能换到的
     （见下面 0b 段）。只改 TOKEN 不重算地址，连出去还是那条不带令牌的
     裸地址 —— 这是本仓库反复栽过的「改了 A 忘了 B」。 */
  function buildWsUrl(tk) {
    var scheme = location.protocol === "https:" ? "wss://" : "ws://";
    var host = location.protocol === "https:" ? location.host
                                              : location.hostname + ":" + WS_PORT;
    return scheme + host + "/ws/account" +
           (tk ? "?token=" + encodeURIComponent(tk) : "");
  }

  var WS_URL = buildWsUrl(TOKEN);

  /* ============================================================ 0b. 登录态换连接凭证
     ★★ 为什么需要这一段（2026-12-08 用户实测：账户页一直「断开，重连中」）：

       · 这条连接是 aiohttp 的 /ws/account（端口 +1），它的鉴权在
         ws_server.BoardServer._check_token 里，**只认令牌**；
       · 而 A1 审计之后 /account 的 HTML 里不再有 data-token，
         地址栏也没有 ?token=（用户是点导航进来的）；
       · 于是 TOKEN 是空串、ws 地址不带令牌 → 服务端 401 → onclose
         → 「断开，重连中…」，每 1/2/4/8 秒重来一次，永远连不上。

     做法：**用同一个登录态换一次令牌**（/api/ws-token，走 _check_token 的
     双通道：令牌或 session）。匿名请求会拿到 401，所以这不是放宽鉴权，
     只是把「人这一头怎么拿到凭证」这条通道补回来。
     换不到就照原样连（匿名本就该被拒，行为不变）。 */
  var wsTokenTries = 0, wsTokenFetching = false;
  /* ★★ 2026-12-08（用户实测：带上地址里的 ?token= 就一直「断开，重连中」）。

     上面那条换凭证的路只在 TOKEN **为空**时才走。可地址栏或 localStorage
     里一旦有个**错/过期**的令牌，TOKEN 就永远非空 —— 于是永远不去换新的，
     拿着坏令牌无限重连：服务端 401 -> onclose -> 重连 -> 401 ……
     实测服务端本身是好的：带正确令牌 400（握手头不全，鉴权已过）、
     带错令牌 401、裸连 401。所以死循环完全出在「不肯换掉手里的坏令牌」。

     修法：**握手没成功**（onopen 从未触发）就丢掉缓存的令牌，允许重新换一次。
     限 2 次：真的是匿名/服务端没配令牌时，不能变成刷鉴权端点。 */
  var wsHealTries = 0, WS_HEAL_MAX = 2;
  var wsOpened = false;

  function fetchWsToken(done) {
    var finish = function (v) { try { done(v || ""); } catch (e) {} };
    try {
      fetch("/api/ws-token", {
        credentials: "same-origin",       /* 关键：把登录 session 的 cookie 带上 */
        headers: { "Accept": "application/json" }
      }).then(function (r) {
        return r && r.ok ? r.json() : null;
      }).then(function (d) {
        finish(d && d.token);
      }).catch(function () { finish(""); });
    } catch (e) { finish(""); }
  }

  /* ============================================================ 1. DOM & 常量 */
  function $(id) { return document.getElementById(id); }
  var cv = $("acct-canvas");
  var ctx = cv ? cv.getContext("2d") : null;
  var drawer = $("acct-drawer"), latestEl = $("acct-latest");
  var listEl = $("acct-list"), searchEl = $("acct-search"), countEl = $("acct-count");
  var eqPanel = $("acct-eq-panel"), eqc = $("acct-eq-canvas");
  var eqNote = $("acct-eq-note"), eqLast = $("acct-eq-last");
  var sideEl = $("acct-side"), sideBody = $("acct-side-body"), sideTitle = $("acct-side-title");
  var staleBand = $("acct-stale-band"), staleText = $("acct-stale-text"), staleExtra = $("acct-stale-extra");
  var toastEl = $("acct-toast");
  var elFps = $("acct-fps"), elParts = $("acct-particles"), elDegrade = $("acct-degrade");
  var elChips = {
    conn: $("acct-chip-conn"), stale: $("acct-chip-stale"),
    stream: $("acct-chip-stream"), beat: $("acct-chip-beat"), gap: $("acct-chip-gap"),
    conflict: $("acct-chip-conflict")
  };
  var hud = {
    equity: $("acct-equity"), avail: $("acct-avail"), balance: $("acct-balance"),
    upnl: $("acct-upnl"), orders: $("acct-orders"), positions: $("acct-positions"),
    protect: $("acct-protect")
  };
  /* 现价区块（在「已连接」左边，字号最大的一处数字）。
     PX 记住上一次的价格/方向，用来判定涨跌与是否重启动画。 */
  var pxEl = $("acct-px"), pxK = $("acct-px-k"), pxV = $("acct-px-v"), pxD = $("acct-px-d");
  var PX = { last: 0, src: "", lastShownAt: 0 };
  var specCv = $("acct-spectrum-canvas"), specLegend = $("acct-spectrum-legend");
  var specRate = $("acct-spectrum-rate"), noprotEl = $("acct-noprot");

  var CAP = 2000;                 /* SPEC §7.5：前端环形缓冲保留最近 2000 条事件 */
  var RB_LIFE = 11000;            /* 光条寿命（ms），§7.2「8~12s 淡出」 */
  var REF_DIST_PCT = 2.0;         /* 距成交的百分比满量程：2% 之外视作「离得很远」 */
  var ROW_CAP = 600;              /* 证据带一次最多渲染多少行（其余靠搜索缩小） */
  var BAND_OPEN_FRAC = 0.4;       /* §7.2 层 5：展开到约 40% 高度 */

  var GROUP = {
    BALANCE_CHANGED: "balance",
    POSITION_CHANGED: "pos",
    ORDER_NEW: "order", ORDER_PARTIAL: "order", LEVERAGE_CHANGED: "order",
    ORDER_FILLED: "fill",
    ORDER_CANCELED: "cancel", ORDER_EXPIRED: "cancel",
    MARGIN_CALL: "risk", ACCOUNT_DIVERGENCE: "risk",
    LOOP_HEARTBEAT: "loop", LOOP_DIED: "loop", LOOP_SILENT: "loop",
    STREAM_GAP: "stale", POLL_STALE: "stale"
  };
  var GC = {
    balance: "#3fe0d0", pos: "#4aa3ff", order: "#8f7bff", fill: "#e8f2ff",
    cancel: "#f0b429", risk: "#ff5566", loop: "#3a4655", stale: "#8b98a7", other: "#7f8fa0"
  };
  /* 每条光条有固定「泳道」：颜色之外还有位置编码（§7.4 第 4 条色盲可用） */
  var GLANE = { balance: 0.26, pos: 0.36, order: 0.46, fill: 0.56,
                cancel: 0.66, risk: 0.75, loop: 0.84, stale: 0.90, other: 0.50 };
  var GLOWALPHA = { loop: 0.10, stale: 0.40 };

  var REASON_CN = {
    "": "正常", stream_down: "推流断开", poll_timeout: "轮询超时", poll_failed: "轮询失败",
    data_old: "数据陈旧", loop_crashed: "同步循环崩溃", loop_died: "同步循环已退出",
    never_synced: "从未同步", stream_degraded: "推流降级"
  };

  /* ============================================================ 2. 工具 */
  function num(v, d) {
    var n = Number(v);
    return isFinite(n) ? n : (d === undefined ? 0 : d);
  }
  function clamp(v, a, b) { return v < a ? a : (v > b ? b : v); }
  function pad(n, w) { var s = String(n); while (s.length < w) s = "0" + s; return s; }
  function fmtTs(ts) {
    var t = num(ts, 0);
    if (!t) return "--:--:--.---";
    var d = new Date(t);
    return pad(d.getHours(), 2) + ":" + pad(d.getMinutes(), 2) + ":" +
           pad(d.getSeconds(), 2) + "." + pad(d.getMilliseconds(), 3);
  }
  function fx(v, dp) { return num(v, 0).toFixed(dp === undefined ? 2 : dp); }
  function fs(v, dp) { var n = num(v, 0); return (n >= 0 ? "+" : "") + n.toFixed(dp === undefined ? 2 : dp); }
  function wrapText(s, n) {
    var out = [], i;
    s = String(s == null ? "" : s);
    if (!s) return [""];
    for (i = 0; i < s.length; i += n) out.push(s.slice(i, i + n));
    return out;
  }
  function emptySnap() {
    return {
      ts: 0, balance: 0, unrealized: 0, equity: 0, available: 0,
      open_order_margin: 0, stale: false, stale_reason: "", age_ms: 0,
      positions: [], orders: []
    };
  }

  /* ============================================================ 3. 状态 */
  var S = {
    snap: emptySnap(), hasSnap: false,
    lastSeq: 0, gapCount: 0, unknownMsg: 0,
    /* 一致性矛盾计数：从 `ORDER_CONFLICT` 事件累加，也从
       `/api/account/state` 的 `gateway.conflicts` 校正（页面先开、
       事件已滚走时也能显示真实总数）。 */
    conflictCount: 0,
    /* 无人值守闸的状态（硬停/临时限制）。由 account_hello 首帧与
       account_beat 节拍共同更新 —— 两路都要，缺一路就会出现
       「页面打开了一阵子还是没显示硬停」。 */
    guard: { known: false },
    stale: false, staleReason: "", staleSince: 0, streamDegraded: false,
    frozen: false, degraded: false,
    bandOpen: false, eqOpen: false, sideOpen: false,
    eqRange: 60000,
    hover: null, dragging: false,
    view: { panX: 0, panY: 0, zoom: 1 },
    lastMsgAt: 0, conn: "连接中", wsOk: false, reconnect: 0,
    beat: null, lastShockAt: 0, disabled: false
  };

  /* 事件环形缓冲：EV 定长 2000，evHead 为下一个写入位 */
  var EV = new Array(CAP), evHead = 0, evN = 0;
  var RIBS = [];        /* 层 4 光条 */
  var SPARKS = [];      /* 爆炸/冲击粒子 */
  var WAVES = [];       /* 层 1 冲击波 */
  var ORB = {};         /* 层 2 每张挂单的动画态，key = client_id */
  var EQ = [];          /* 权益采样（只有 account_snapshot 里带 equity） */
  var NOISE = [];       /* 层 0 粒子噪声 */
  var DENS = new Array(60); for (var di = 0; di < 60; di++) DENS[di] = 0;
  var densSec = Math.floor(Date.now() / 1000);

  var W = 0, H = 0, DPR = 1;
  var LAY = { cx: 0, cy: 0, coreR: 40, playH: 300, bandH: 26 };
  var HIT = { dots: [], ribs: [] };
  var simNow = Date.now();
  var rafId = 0, lastReal = 0;
  var bandDirty = true, hudDirty = true;
  var lastHudPush = 0, lastBandPush = 0;
  var toastTimer = 0;
  var frameErr = 0;

  /* ============================================================ 4. 事件接入 */
  function evCount() { return evN; }
  function evNewest(i) {
    if (i < 0 || i >= evN) return null;
    return EV[((evHead - 1 - i) % CAP + CAP) % CAP];
  }
  function pushRec(r) {
    EV[evHead] = r;
    evHead = (evHead + 1) % CAP;
    if (evN < CAP) evN++;
    bumpDensity(r);
    bandDirty = true;
  }
  function rollDensity(nowSec) {
    while (densSec < nowSec) {
      DENS.shift();
      DENS.push(0);
      densSec++;
    }
  }
  function bumpDensity(r) {
    var s = Math.floor(num(r.ts, Date.now()) / 1000);
    var nowSec = Math.floor(Date.now() / 1000);
    if (s > nowSec) s = nowSec;                 /* 交易所时钟略快时归到当前秒 */
    var ago = nowSec - s;
    if (ago < 0 || ago >= 60) return;          /* 60 秒窗口外的旧事件不计密度（不编造） */
    DENS[59 - ago] = (DENS[59 - ago] || 0) + 1;
  }

  function normRec(e) {
    var payload = (e.payload && typeof e.payload === "object") ? e.payload : {};
    return {
      seq: num(e.seq, 0),
      ts: num(e.ts, 0),
      kind: String(e.kind || ""),
      client_id: String(e.client_id || ""),
      reason: String(e.reason || ""),
      payload: payload,
      /* text 是「如实」的唯一承载：原样保存，前端绝不重新格式化覆盖它 */
      text: (e.text === undefined || e.text === null) ? "" : String(e.text),
      gap: false,
      _hay: null
    };
  }

  function ingestEvent(raw, seeding) {
    if (!raw || typeof raw !== "object") return;
    var rec = normRec(raw);
    var seq = rec.seq;

    /* --- seq 连续性：空洞必须肉眼可见（SPEC §7.6 一致性断言） ---
       先判定、再入列、最后把 [GAP] 记录压在最上面：
       这样收起状态下那一行就是它，不会被紧随其后的事件顶掉。
       另外状态行有一个常驻的 GAP 计数（见 refreshHud），不会随时间滚走。 */
    var hole = null;
    if (seq > 0 && S.lastSeq > 0) {
      if (seq === S.lastSeq + 1) { /* 连续 */ }
      else if (seq > S.lastSeq + 1) hole = { gap: true, from: S.lastSeq, to: seq };
      else if (seq === S.lastSeq) return;        /* 同一条重发（重连后 hello 重叠），丢弃 */
      else hole = { gap: false, from: S.lastSeq, to: seq };
    }
    if (seq > 0) S.lastSeq = seq;

    if (rec.kind === "BALANCE_CHANGED") applyBalanceEvent(rec);
    /* 一致性矛盾累计。★ 只从事件累加是「活着的时候」的视角；
       页面后开（事件已滚走）要靠 `/api/account/state` 的
       `gateway.conflicts` 校正 —— 两处都不许单独成立，
       否则「界面显示 0 条矛盾」可能只是「你打开得晚」。 */
    if (rec.kind === "ORDER_CONFLICT" && !seeding) S.conflictCount++;
    applyEventToOrbit(rec);
    spectrumPush(rec);
    pushRec(rec);
    spawnRibbon(rec, !!seeding);
    if (hole) {
      if (hole.gap) pushGap(hole.from, hole.to, rec.ts);
      else pushSeqReset(hole.from, hole.to, rec.ts);   /* seq 回退 = 重启/清表，也是事实 */
    }
  }

  function pushGap(from, to, ts) {
    var rec = {
      seq: to, ts: num(ts, Date.now()), kind: "GAP", client_id: "", reason: "seq_gap",
      payload: {}, gap: true,
      text: "[GAP seq " + from + "→" + to + "]（前端收到的序号不连续，中间 " +
            (to - from - 1) + " 条没有到；这不是幻觉，去 account_events 表按 seq 区间查）",
      _hay: null
    };
    S.gapCount++;
    pushRec(rec);
    if (window.console && console.warn) console.warn("[account] seq 空洞 " + from + " → " + to);
  }
  function pushSeqReset(from, to, ts) {
    var rec = {
      seq: to, ts: num(ts, Date.now()), kind: "SEQ_RESET", client_id: "", reason: "seq_reset",
      payload: {}, gap: true,
      text: "[SEQ 回退 " + from + "→" + to + "]（序号从头开始：服务端重启或事件表被清空）",
      _hay: null
    };
    pushRec(rec);
    if (window.console && console.warn) console.warn("[account] seq 回退 " + from + " → " + to);
  }

  function spawnRibbon(rec, backfill) {
    if (!rec) return;
    var speed = (W > 0 ? W + 60 : 1000) / (RB_LIFE / 1000);
    var age = 0;
    /* hello 带回的 recent 是历史：只有「此刻仍在河流窗口内」的才画，
       且位置按它自己的时间戳回退——不把旧事件伪装成刚发生。 */
    if (backfill) {
      age = simNow - num(rec.ts, simNow);
      if (age < 0) age = 0;
      if (age > RB_LIFE) return;
    }
    var g = GROUP[rec.kind] || "other";
    var mag = evMagnitude(rec);
    var w = 26 + 150 * clamp(Math.log1p(mag) / Math.log1p(3000), 0, 1);
    var jitter = (((rec.seq || 1) * 2654435761) % 1000) / 1000 - 0.5;
    RIBS.push({
      rec: rec, g: g, w: w,
      x: (W > 0 ? W - 26 : 800) - speed * (age / 1000),
      lane: (GLANE[g] !== undefined ? GLANE[g] : 0.5) + jitter * 0.024,
      t0: simNow - age, life: RB_LIFE
    });
    while (RIBS.length > 420) RIBS.shift();     /* 极端风暴下也不能把内存吃光 */
  }

  /* 光条宽度 ∝ 金额/数量：按优先级取第一个有意义的量纲（全都是后端原字段） */
  function evMagnitude(rec) {
    var p = rec.payload || {};
    var m = num(p.notional, 0);
    if (!m) m = Math.abs(num(p.amount, 0));
    if (!m) m = Math.abs(num(p.delta, 0));
    if (!m) m = Math.abs(num(p.qty, 0) * num(p.price, 0));
    if (!m) m = Math.abs(num(p.qty, 0));
    if (!m) m = Math.abs(num(p.upnl, 0));
    return m;
  }

  /* 余额变化 → 冲击波：涨=青色向外扩散，跌=琥珀色向内收缩（0.6s 衰减） */
  function applyBalanceEvent(rec) {
    var p = rec.payload || {};
    var d = num(p.delta, 0);
    if (!d) d = num(p.amount, 0);
    if (!d) d = num(p.balance, 0);
    if (d) shock(d);
    S.lastShockAt = simNow;
  }
  function shock(delta) {
    if (!delta) return;
    WAVES.push({
      dir: delta > 0 ? 1 : -1,
      color: delta > 0 ? "#3fe0d0" : "#f0b429",
      power: clamp(Math.abs(delta) / 20, 0.15, 1),
      t0: simNow
    });
    if (WAVES.length > 12) WAVES.shift();
  }

  function applyEventToOrbit(rec) {
    var id = rec.client_id;
    if (!id) return;
    var st = ORB[id];
    if (rec.kind === "ORDER_CANCELED" || rec.kind === "ORDER_EXPIRED") {
      if (st) { st.state = "absorb"; st.t0 = simNow; }
    } else if (rec.kind === "ORDER_FILLED") {
      if (st) { st.state = "burst"; st.t0 = simNow; }
    } else if (rec.kind === "ORDER_PARTIAL") {
      if (st) sparkBurst(st.lx, st.ly, "#e8f2ff", 8, 0.6);
    } else if (rec.kind === "ORDER_NEW") {
      if (!st) ORB[id] = newOrbState();
    }
  }

  function newOrbState() {
    return {
      ang: Math.PI * 0.5, angT: Math.PI * 0.5, contact: 0, contactT: 0,
      trail: [], state: "live", t0: 0, seenAt: simNow, lastPush: 0,
      lx: LAY.cx, ly: LAY.cy, distPct: -1, unknown: true, spawned: false
    };
  }

  /* ---------------- snapshot ---------------- */
  function applySnapshot(s) {
    if (!s || typeof s !== "object") return;
    var prev = S.snap;
    var n = emptySnap();
    n.ts = num(s.ts, 0);
    n.balance = num(s.balance, 0);
    n.unrealized = num(s.unrealized, 0);
    n.equity = num(s.equity, 0);
    n.available = num(s.available, 0);
    n.open_order_margin = num(s.open_order_margin, 0);
    n.stale = !!s.stale;
    n.stale_reason = String(s.stale_reason || "");
    n.age_ms = num(s.age_ms, 0);
    n.positions = Array.isArray(s.positions) ? s.positions : [];
    n.orders = Array.isArray(s.orders) ? s.orders : [];

    /* 余额对不上的情况（轮询快照才看得出）：只在最近 3 秒没有 BALANCE_CHANGED 时补一次冲击波，
       避免同一笔余额变化被「事件 + 快照差值」渲染两遍。 */
    if (prev.ts && prev.balance !== 0 && n.balance !== 0 &&
        n.balance !== prev.balance && simNow - S.lastShockAt > 3000) {
      shock(n.balance - prev.balance);
    }

    S.snap = n;
    S.hasSnap = true;
    pushEquity(n.ts || Date.now(), n.equity);
    computeStale();
    hudDirty = true;
  }

  function computeStale() {
    var sn = S.snap || emptySnap();
    var reason = String(sn.stale_reason || "");
    var st = !!sn.stale;
    /* SPEC §6.2 / §7.3：stream_degraded 是降级不是失联，绝不能当成 stale */
    if (reason === "stream_degraded") st = false;
    S.streamDegraded = (reason === "stream_degraded");
    if (st && !S.stale) S.staleSince = Date.now();
    if (!st) S.staleSince = 0;
    S.stale = st;
    S.staleReason = reason;
    if (cv) {
      if (st) cv.classList.add("acct-stale"); else cv.classList.remove("acct-stale");
    }
    if (ROOT) {
      if (st) ROOT.classList.add("acct-stale-mode"); else ROOT.classList.remove("acct-stale-mode");
    }
  }

  /* 权益采样：只收 account_snapshot 里真实出现的 equity，不插值、不外推。
     超过 7200 点（约 2 小时 1s 级）后抽稀一半——分辨率自动变粗，仍然全是真采样。 */
  function pushEquity(ts, eq) {
    if (!isFinite(eq) || eq <= 0) return;
    ts = num(ts, Date.now()) || Date.now();
    if (EQ.length && ts - EQ[EQ.length - 1].t < 900) return;
    EQ.push({ t: ts, eq: eq });
    if (EQ.length > 7200) {
      var out = [], i;
      for (i = 0; i + 1 < EQ.length; i += 2) out.push(EQ[i]);
      EQ = out;
    }
  }
  function eqSamples(spanMs) {
    var cut = simNow - spanMs, out = [], i;
    for (i = EQ.length - 1; i >= 0; i--) {
      if (EQ[i].t >= cut) out.push(EQ[i]);
      else break;
    }
    out.reverse();
    return out;
  }

  /* ★★ 2026-12-04：24h 视图**不可能**由「页面打开至今」的环形缓冲拼出来。
   *
   *   面板上摆着 60s / 5m / 1h / 24h 四个刻度，而 `EQ` 只在页面存活期间增长：
   *   页面开 10 分钟，1h 和 24h 两档就永远是空的、或者一条直线。
   *   用户原话「权益轨迹怎么没有曲线出来，手工都亏了好几笔了」——
   *   原因就是这个：他手工亏的那几笔（105.42 → 94.89）发生在几小时前，
   *   正好落在面板**结构上看不到**的那段时间里。
   *
   *   历史采样一直在库里（`equity` 表，6 秒一个点，24 小时约 1.4 万点），
   *   由同一个 poller 写、同一个价源。所以回填**不是插值也不是外推**，
   *   就是把同一份真实采样读回来 —— 与页面上那句「不插值、不外推」并不冲突。
   *
   *   `_eqSeedFor` 记住哪一档已经补过，避免每帧都发请求。
   */
  var _eqSeedFor = 0, _eqSeedBusy = 0;

  function seedEquity(spanMs) {
    if (!spanMs) return;
    if (_eqSeedFor === spanMs || _eqSeedBusy === spanMs) return;
    _eqSeedBusy = spanMs;
    /* 6 秒一个点 → 一个窗口约 span/6000 点，再加一点余量 */
    var want = Math.max(20, Math.min(20000, Math.round(spanMs / 6000) + 60));
    fetch("/api/trade/equity?limit=" + want, { headers: { "X-Auth-Token": TOKEN } })
      .then(function (r) { return r.json(); })
      .then(function (j) {
        var curve = (j && j.curve) || [];
        var cut = Date.now() - spanMs, seed = [];
        curve.forEach(function (p) {
          var t = num(p.ts, 0), e = num(p.equity, 0);
          if (!t || !(e > 0)) return;
          if (t < cut) return;              /* 只要这一档窗口内的 */
          seed.push({ t: t, eq: e });
        });
        _eqSeedBusy = 0;
        if (!seed.length) { _eqSeedFor = spanMs; return; }
        /* 与实时采样合并：按 t 升序，同一毫秒只留一个（实测有重复 ts） */
        var seen = {}, out = [];
        seed.concat(EQ).forEach(function (p) {
          var k = String(p.t);
          if (seen[k]) return;
          seen[k] = 1;
          out.push(p);
        });
        out.sort(function (a, b) { return a.t - b.t; });
        if (out.length > 20000) out = out.slice(out.length - 20000);
        EQ = out;
        _eqSeedFor = spanMs;
      })
      .catch(function (e) {
        _eqSeedBusy = 0;
        console.error("[account] 权益历史回填失败（只影响这几档视图）", e);
      });
  }

  function applyBeat(msg) {
    S.beat = { ts: num(msg.ts, Date.now()), stats: (msg.stats && typeof msg.stats === "object") ? msg.stats : {} };
    /* 矛盾计数以服务端为准（含页面打开之前发生过的）。
       ★ 取 max 而不是直接赋值：事件累加与节拍校正两条路都在跑，
         较小的那个一定是「还没收到」而不是「变少了」——
         这个数是单调累计量，不可能下降。 */
    if (msg.gateway && typeof msg.gateway === "object") {
      var srv = num(msg.gateway.conflicts, 0);
      if (srv > S.conflictCount) S.conflictCount = srv;
    }
    /* 硬停状态：**直接赋值**而不是 max/合并 —— 它是状态，会解除。
       用 max 之类的合并就会导致「解除之后横幅还挂着」，
       那比不显示更糟（人会以为系统还停着，于是不去看真实原因）。 */
    if (msg.guard && typeof msg.guard === "object") S.guard = msg.guard;
    hudDirty = true;
  }

  function ingestRecent(list) {
    if (!list || !list.length) return;
    var i;
    if (!S.lastSeq) {
      /* 首次连接：把 recent 当作基线，不报空洞（前端本来就没有前文） */
      for (i = 0; i < list.length; i++) ingestEvent(list[i], true);
      return;
    }
    for (i = 0; i < list.length; i++) ingestEvent(list[i], true);
  }

  /* ============================================================ 5. 布局 */
  function layout() {
    var w = (ROOT && ROOT.clientWidth) || window.innerWidth || 1024;
    var h = (ROOT && ROOT.clientHeight) || window.innerHeight || 700;
    DPR = Math.min(2, window.devicePixelRatio || 1);
    if (w !== W || h !== H) {
      W = w; H = h;
      if (cv) {
        cv.width = Math.max(1, Math.round(W * DPR));
        cv.height = Math.max(1, Math.round(H * DPR));
      }
      /* 降级后不许被 resize 顺手复活：NOISE 被清空是「已关掉」，不是「还没建」 */
      if (!NOISE.length && !S.degraded) initNoise();
    }
    var bandH = drawer ? drawer.offsetHeight : 26;
    LAY.bandH = bandH;
    if (ROOT) ROOT.style.setProperty("--band-h", bandH + "px");
    LAY.playH = Math.max(140, H - bandH);
    LAY.cx = W * 0.42 + S.view.panX;
    LAY.cy = LAY.playH * 0.5 + S.view.panY;

    var base = Math.min(W, LAY.playH) * 0.125;
    var eq = num(S.snap.equity, 0);
    /* 半径 ∝ log(equity)：线性会让 106.94 → 104.2 看不出变化（§7.2 层 1） */
    var r = eq > 0 ? base * (1 + 1.6 * Math.log(eq / 100)) : base * 0.5;
    LAY.coreR = clamp(r, base * 0.42, base * 2.2) * S.view.zoom;
  }

  function initNoise() {
    NOISE = [];
    var i;
    for (i = 0; i < 140; i++) {
      NOISE.push({
        x: Math.random(), y: Math.random(),
        vx: (Math.random() - 0.5) * 0.005,
        vy: (Math.random() - 0.5) * 0.003,
        a: 0.014 + Math.random() * 0.03
      });
    }
  }

  /* ============================================================ 6. 每帧推进 */
  function stepSim(dt) {
    var i;

    /* 层 4 光条左移
     *
     * ★★ 2026-12-04 用户原话：「动画区域我看到有一堆游动的小短横线在往右走，
     *    不知道是什么，鼠标也抓不住」。
     *
     *    抓不住的原因不是没有命中区（`hitTestRibs` 一直在），而是**它们在动**：
     *    光条以 (W+60)/RB_LIFE 的速度横穿整屏，等你的鼠标移过去，那条早就
     *    滑走了 —— 一个"追不上的目标"，就算有 tooltip 也等于没有。
     *
     *    所以这里让**光标下的那一条停住**。命中用的是上一帧的 HIT（每帧重建），
     *    因此延迟一帧，肉眼看不出来。停住之后 tooltip 就能读，
     *    用户也能确认"我抓到的就是这一条"。
     */
    var speed = (W + 60) / (RB_LIFE / 1000);
    var hovered = (S.mouse && !S.dragging) ? hitTestRibs(S.mouse.x, S.mouse.y) : null;
    for (i = RIBS.length - 1; i >= 0; i--) {
      var rib = RIBS[i];
      /* 光标压住的那条不推进：它此刻是"可读对象"，不是流的一部分 */
      if (!(hovered && hovered.rec === rib.rec)) rib.x -= speed * dt;
      if (rib.x + rib.w < -40 || simNow - rib.t0 > rib.life) RIBS.splice(i, 1);
    }

    /* 粒子 */
    var cap = S.degraded ? 300 : 800;
    for (i = SPARKS.length - 1; i >= 0; i--) {
      var p = SPARKS[i];
      p.life += dt * 1000;
      if (p.life >= p.ttl) { SPARKS.splice(i, 1); continue; }
      p.x += p.vx * dt;
      p.y += p.vy * dt;
      p.vx *= 0.985;
      p.vy *= 0.985;
      p.vy += 6 * dt;
    }
    while (SPARKS.length > cap) SPARKS.shift();
    while (WAVES.length && simNow - WAVES[0].t0 > 700) WAVES.shift();

    /* 层 0 噪声漂移（允许的「时间在走」，对比度极低） */
    if (!S.degraded) {
      for (i = 0; i < NOISE.length; i++) {
        var n = NOISE[i];
        n.x += n.vx * dt; n.y += n.vy * dt;
        if (n.x < 0) n.x += 1; if (n.x > 1) n.x -= 1;
        if (n.y < 0) n.y += 1; if (n.y > 1) n.y -= 1;
      }
    }

    stepOrbits(dt);
  }

  function stepOrbits(dt) {
    var orders = S.snap.orders || [];
    var eq = Math.max(1, num(S.snap.equity, 0));
    var mark = 0, i;
    var ps = S.snap.positions || [];
    for (i = 0; i < ps.length; i++) {
      var m = num(ps[i].mark, 0);
      if (m > 0) { mark = m; break; }
    }
    var seen = {};

    for (i = 0; i < orders.length; i++) {
      var o = orders[i] || {};
      var id = String(o.client_id || o.order_id || ("__" + i));
      seen[id] = 1;
      var st = ORB[id];
      if (!st) st = ORB[id] = newOrbState();
      st.seenAt = simNow;

      /* 距成交的百分比：真实字段（标记价 vs 挂单价）。没有标记价就是「算不出来」，
         光点画空心圆，面板里写「无行情」，绝不猜一个数出来。 */
      var px = num(o.price, 0);
      var distPct = (px > 0 && mark > 0) ? Math.abs(px - mark) / px * 100 : -1;
      st.distPct = distPct;
      st.unknown = distPct < 0;
      var closeness = distPct < 0 ? 0 : clamp(1 - distPct / REF_DIST_PCT, 0, 1);
      st.contactT = closeness;
      st.angT = -Math.PI * 0.5 + (1 - closeness) * Math.PI * 2;

      st.ang += (st.angT - st.ang) * Math.min(1, dt * 5);
      st.contact += (st.contactT - st.contact) * Math.min(1, dt * 4);

      /* 尾迹只在「数据推动」时留痕：没有数据变化就不该有运动（§7.4 第 1 条） */
      var trailCap = S.degraded ? 8 : 16;      /* 降级：尾迹减半 */
      if (st.state === "live" && Math.abs(st.angT - st.ang) > 0.006 && simNow - st.lastPush > 34) {
        st.trail.push({ a: st.ang, k: st.contact, t: simNow });
        st.lastPush = simNow;
        while (st.trail.length > trailCap) st.trail.shift();
      }
      if (st.state === "live") st.spawned = false;
      if (st.state === "burst" && !st.spawned) {
        st.spawned = true;
        sparkBurst(st.lx, st.ly, "#e8f2ff", 26, 1);
      }
    }

    for (var id2 in ORB) {
      if (!Object.prototype.hasOwnProperty.call(ORB, id2)) continue;
      var s2 = ORB[id2];
      if (s2.state === "live" && !seen[id2] && simNow - s2.seenAt > 1500) {
        s2.state = "absorb";      /* 快照里没了（撤了/成交了）：吸进核心 */
        s2.t0 = simNow;
      }
      /* 已经不在快照里的单（成交后立刻消失）：粒子也得炸出来，否则「成交」就没画面 */
      if (s2.state === "burst" && !s2.spawned) {
        s2.spawned = true;
        sparkBurst(s2.lx, s2.ly, "#e8f2ff", 26, 1);
      }
      if (s2.state === "absorb" && simNow - s2.t0 > 700) delete ORB[id2];
      else if (s2.state === "burst" && simNow - s2.t0 > 60) delete ORB[id2];
    }
  }

  function sparkBurst(x, y, color, n, scale) {
    var i, cap = S.degraded ? 300 : 800;
    if (x === undefined || y === undefined) return;
    if (PART_LEN() >= cap) return;
    for (i = 0; i < n && PART_LEN() < cap; i++) {
      var a = Math.random() * Math.PI * 2;
      var sp = (30 + Math.random() * 130) * (scale || 1);
      SPARKS.push({
        x: x, y: y,
        vx: Math.cos(a) * sp, vy: Math.sin(a) * sp,
        life: 0, ttl: 600 + Math.random() * 700,
        color: color, r: 1 + Math.random() * 1.8
      });
    }
  }
  function PART_LEN() { return SPARKS.length; }

  /* ============================================================ 7. 绘制 */
  function draw(now) {
    if (!ctx || !W || !H) return;
    ctx.setTransform(DPR, 0, 0, DPR, 0, 0);
    ctx.clearRect(0, 0, W, H);
    HIT.dots.length = 0;
    HIT.ribs.length = 0;

    drawField(now);
    drawShells(now);
    drawOrbits(now);
    drawCore(now);
    drawHeartbeat(now);        /* 心跳：系统活着的证据 */
    drawPositions(now);        /* 持仓体：仓位有形状 */
    drawShield(now);           /* 保护气场：被保护 / 裸奔 一眼可辨 */
    drawSparks(now);
    drawRiver(now);
    drawDensity(now);
    drawSpectrum(now);         /* 请求谱：经过账户的各种请求 */
    drawEdgePulse(now);
    drawTooltip();
    drawLegend(now);           /* 图例必须在 tooltip 之上：它是常驻说明 */
    drawFrozenTag(now);
  }

  /* ---- 层 0 · 场底 ---- */
  function drawField(now) {
    var g = ctx.createRadialGradient(LAY.cx, LAY.cy, 0, LAY.cx, LAY.cy, Math.max(W, LAY.playH) * 0.9);
    g.addColorStop(0, "#0b141d");
    g.addColorStop(0.45, "#070d14");
    g.addColorStop(1, "#03060a");
    ctx.fillStyle = g;
    ctx.fillRect(0, 0, W, LAY.playH);

    /* 网格：stale 时抖动 —— 「过期」必须能在画面上看见，不能只靠一条红带 */
    var jx = S.stale ? Math.sin(now * 0.031) * 2.2 : 0;
    var jy = S.stale ? Math.cos(now * 0.027) * 2.2 : 0;
    var gs = 64 * S.view.zoom;
    if (gs < 22) gs = 22;
    var ox = (((LAY.cx + jx) % gs) + gs) % gs;
    var oy = (((LAY.cy + jy) % gs) + gs) % gs;
    ctx.strokeStyle = S.stale ? "rgba(130,95,105,.10)" : "rgba(70,110,140,.075)";
    ctx.lineWidth = 1;
    ctx.beginPath();
    var x, y, guard = 0;
    for (x = ox; x < W && guard < 400; x += gs, guard++) {
      ctx.moveTo(Math.round(x) + 0.5, 0);
      ctx.lineTo(Math.round(x) + 0.5, LAY.playH);
    }
    guard = 0;
    for (y = oy; y < LAY.playH && guard < 400; y += gs, guard++) {
      ctx.moveTo(0, Math.round(y) + 0.5);
      ctx.lineTo(W, Math.round(y) + 0.5);
    }
    ctx.stroke();

    /* 粒子噪声：唯一允许的装饰性元素（§7.4 第 1 条例外），对比度压到极低 */
    if (!S.degraded) {
      for (var i = 0; i < NOISE.length; i++) {
        var p = NOISE[i];
        ctx.globalAlpha = p.a;
        ctx.fillStyle = "#7fc4e0";
        ctx.fillRect(p.x * W, p.y * LAY.playH, 1.4, 1.4);
      }
      ctx.globalAlpha = 1;
    }
  }

  /* ---- 层 3 · 壳（持仓） ---- */
  function drawShells(now) {
    var pos = S.snap.positions || [];
    if (!pos.length) return;
    var eq = Math.max(1, num(S.snap.equity, 0));
    var cx = LAY.cx, cy = LAY.cy, R = LAY.coreR;

    for (var i = 0; i < pos.length; i++) {
      var p = pos[i] || {};
      var mark = num(p.mark, 0) || num(p.entry, 0);
      var notional = Math.abs(num(p.qty, 0) * mark);
      var frac = clamp(notional / eq, 0.005, 0.5);
      var thick = Math.max(2.5, R * (0.10 + 0.55 * frac));

      /* 颜色：浮盈浮亏 青 → 红 连续插值（±8% 权益为满量程） */
      var pnlRatio = num(p.upnl, 0) / eq;
      var u = clamp(0.5 - pnlRatio * 6, 0, 1);
      var hue = Math.round(172 - 180 * u);
      var col = "hsl(" + hue + ",85%," + Math.round(58 - 8 * u) + "%)";

      var r = R + thick * 0.5 + 4 + i * (thick + 6);
      /* 弧壳而不是整环：四段带缺口 —— 形状上和核心外圈那条权益轨迹区分得开 */
      ctx.strokeStyle = col;
      ctx.globalAlpha = 0.42;
      ctx.lineWidth = thick;
      ctx.beginPath();
      for (var seg = 0; seg < 4; seg++) {
        var a0 = seg * (Math.PI / 2) + 0.09;
        var a1 = (seg + 1) * (Math.PI / 2) - 0.09;
        ctx.arc(cx, cy, r, a0, a1);
      }
      ctx.stroke();
      ctx.globalAlpha = 0.75;
      ctx.lineWidth = 1;
      ctx.beginPath();
      ctx.arc(cx, cy, r + thick * 0.5, 0, Math.PI * 2);
      ctx.stroke();
      ctx.globalAlpha = 1;

      /* 壳上的移动刻度 = 爆仓距离：越靠外越远，越靠内越危险。
         阈值：liq 距离 < 2.5×止损宽度；契约里没有止损字段，回落到 3%（SPEC §7.2）。 */
      var liq = num(p.liq_price, 0);
      var distPct = (liq > 0 && mark > 0) ? Math.abs(liq - mark) / mark * 100 : -1;
      if (distPct >= 0) {
        var stopPct = num(p.stop_pct, 0);            /* 后端将来若给止损宽度，这里自动切到 2.5× */
        var thresh = stopPct > 0 ? 2.5 * stopPct : 3.0;
        var warn = distPct < thresh;
        var ang = (String(p.side || "LONG").toUpperCase() === "SHORT") ? Math.PI : 0;
        var tickR = r + 6 + clamp(distPct, 0, 12) / 12 * (R * 0.45);
        var tx = cx + Math.cos(ang) * (r + thick * 0.5);
        var ty = cy + Math.sin(ang) * (r + thick * 0.5);
        var ex = cx + Math.cos(ang) * tickR;
        var ey = cy + Math.sin(ang) * tickR;

        ctx.strokeStyle = warn ? "#ff5566" : "rgba(190,235,255,.55)";
        ctx.globalAlpha = warn ? (0.45 + 0.55 * Math.abs(Math.sin(now * 0.008))) : 0.75;
        ctx.lineWidth = warn ? 2.4 : 1.4;
        ctx.beginPath();
        ctx.moveTo(tx, ty);
        ctx.lineTo(ex, ey);
        ctx.stroke();

        if (warn) {
          /* 警告弧：三段，形状编码（不靠颜色也能看出危险） */
          ctx.beginPath();
          for (var k = 0; k < 3; k++) {
            var a0 = ang - 0.5 + k * 0.34;
            ctx.arc(cx, cy, r + thick * 0.5 + 3, a0, a0 + 0.2);
          }
          ctx.lineWidth = 2;
          ctx.stroke();
        }
        ctx.globalAlpha = 1;

        ctx.fillStyle = warn ? "#ff8d99" : "rgba(180,220,245,.6)";
        ctx.font = "10px " + monoFont();
        ctx.textAlign = "left";
        ctx.textBaseline = "middle";
        ctx.fillText("爆仓距离 " + distPct.toFixed(2) + "%", ex + 5, ey);
        ctx.textAlign = "start";
        ctx.textBaseline = "alphabetic";
      }
    }
  }

  /* ---- 层 2 · 轨道（挂单） ---- */
  function orbitGeom(st, notional, eq, manualSlot, manual) {
    var ratio = clamp(notional / eq, 0, 12);
    var k = Math.log1p(ratio) / Math.log(13);
    var baseR = manual ? LAY.coreR * (2.35 + 0.30 * k) + manualSlot * 9
                       : LAY.coreR * (1.35 + 0.85 * k);
    /* 越接近成交越靠内（§7.2 层 2） */
    return baseR * (1 - 0.22 * st.contact);
  }

  function drawOrbits(now) {
    var orders = S.snap.orders || [];
    var eq = Math.max(1, num(S.snap.equity, 0));
    var cx = LAY.cx, cy = LAY.cy;
    var manualSlot = 0;

    for (var i = 0; i < orders.length; i++) {
      var o = orders[i] || {};
      var id = String(o.client_id || o.order_id || ("__" + i));
      var st = ORB[id];
      if (!st) continue;
      var manual = String(o.origin || "").toUpperCase() === "MANUAL";
      var notional = num(o.notional, 0) || Math.abs(num(o.qty, 0) * num(o.price, 0));
      var ringR = orbitGeom(st, notional, eq, manual ? manualSlot++ : 0, manual);
      var rx = ringR, ry = ringR * 0.36;

      var alpha = 1, x, y;
      var absorbP = 0;
      if (st.state === "absorb") {
        absorbP = clamp((now - st.t0) / 700, 0, 1);
        alpha = 1 - absorbP;
      } else if (st.state === "burst") {
        continue;                      /* 已经炸成粒子，光点本身不再画 */
      }

      x = cx + rx * Math.cos(st.ang);
      y = cy + ry * Math.sin(st.ang);
      if (absorbP > 0) {
        x = x + (cx - x) * absorbP;
        y = y + (cy - y) * absorbP;
      }
      st.lx = x; st.ly = y;

      var col = manual ? "#f0b429" : "#3fe0d0";

      /* 轨道本身极淡；人工单用虚线（形状编码：外侧 + 双环 + 虚线） */
      ctx.globalAlpha = 0.16 * alpha;
      ctx.strokeStyle = col;
      ctx.lineWidth = 1;
      ctx.beginPath();
      ctx.ellipse(cx, cy, rx, ry, 0, 0, Math.PI * 2);
      if (manual) ctx.setLineDash([3, 7]);
      ctx.stroke();
      ctx.setLineDash([]);

      /* 我方单尾迹：只有数据推动时才有（不做无源运动） */
      if (!manual && st.trail.length > 1) {
        ctx.beginPath();
        for (var t = 0; t < st.trail.length; t++) {
          var tr = st.trail[t];
          var rr = orbitGeom({ contact: tr.k }, notional, eq, 0, false);
          var tp = tr.a, txp = cx + rr * Math.cos(tp), typ = cy + rr * 0.36 * Math.sin(tp);
          if (t === 0) ctx.moveTo(txp, typ); else ctx.lineTo(txp, typ);
        }
        ctx.strokeStyle = col;
        ctx.globalAlpha = 0.3 * alpha;
        ctx.lineWidth = 1.6;
        ctx.stroke();
      }

      /* 光点 */
      ctx.globalAlpha = alpha;
      ctx.fillStyle = col;
      ctx.beginPath();
      ctx.arc(x, y, manual ? 4.2 : 3.4, 0, Math.PI * 2);
      ctx.fill();
      if (st.unknown) {
        /* 没有标记价 → 空心：这个点「算不出距成交」，不假装知道 */
        ctx.globalAlpha = alpha;
        ctx.strokeStyle = col;
        ctx.lineWidth = 1.2;
        ctx.beginPath();
        ctx.arc(x, y, manual ? 4.2 : 3.4, 0, Math.PI * 2);
        ctx.stroke();
        ctx.beginPath();
        ctx.arc(x, y, 1, 0, Math.PI * 2);
        ctx.fill();
      } else {
        ctx.globalAlpha = 0.25 * alpha;
        ctx.beginPath();
        ctx.arc(x, y, (manual ? 4.2 : 3.4) * 2.6, 0, Math.PI * 2);
        ctx.fill();
      }
      if (manual) {                   /* 双环标记 */
        ctx.globalAlpha = alpha;
        ctx.strokeStyle = col;
        ctx.lineWidth = 1.1;
        ctx.beginPath();
        ctx.arc(x, y, 7.4, 0, Math.PI * 2);
        ctx.stroke();
      }
      ctx.globalAlpha = 1;

      if (S.view.zoom > 1.35) {
        ctx.fillStyle = "rgba(200,225,245,.62)";
        ctx.font = "10px " + monoFont();
        ctx.fillText(id.slice(0, 18), x + 9, y - 6);
      }

      HIT.dots.push({ x: x, y: y, id: id, order: o, manual: manual });
    }
  }

  /* ---- 层 1 · 核心（权益） ---- */
  function drawCore(now) {
    var cx = LAY.cx, cy = LAY.cy;
    var eq = num(S.snap.equity, 0);
    var lit = eq > 0 ? clamp(num(S.snap.available, 0) / eq, 0, 1) : 0.1;

    /* 冲击波 */
    for (var i = WAVES.length - 1; i >= 0; i--) {
      var w = WAVES[i];
      var p = clamp((now - w.t0) / 600, 0, 1);
      if (p >= 1) { WAVES.splice(i, 1); continue; }
      var rr = w.dir > 0 ? LAY.coreR * (0.85 + 2.1 * p) : LAY.coreR * (3.0 - 2.15 * p);
      ctx.beginPath();
      ctx.arc(cx, cy, rr, 0, Math.PI * 2);
      ctx.strokeStyle = w.color;
      ctx.globalAlpha = (1 - p) * 0.6 * (0.5 + 0.5 * w.power);
      ctx.lineWidth = 1 + 2.6 * (1 - p) * (0.4 + w.power);
      ctx.stroke();
      if (w.dir < 0) {                 /* 向内收缩再叠一圈虚线：方向不靠颜色也读得出 */
        ctx.setLineDash([4, 7]);
        ctx.beginPath();
        ctx.arc(cx, cy, rr * 0.88, 0, Math.PI * 2);
        ctx.stroke();
        ctx.setLineDash([]);
      }
      ctx.globalAlpha = 1;
    }

    /* 光晕 */
    var pg = LAY.coreR * (1 + 0.02 * Math.sin(now * 0.0016));
    var gg = ctx.createRadialGradient(cx, cy, pg * 0.06, cx, cy, pg * 2.7);
    gg.addColorStop(0, "rgba(150,235,255," + (0.22 + 0.34 * lit).toFixed(3) + ")");
    gg.addColorStop(0.36, "rgba(70,170,210," + (0.08 + 0.16 * lit).toFixed(3) + ")");
    gg.addColorStop(1, "rgba(10,30,45,0)");
    ctx.fillStyle = gg;
    ctx.beginPath();
    ctx.arc(cx, cy, pg * 2.7, 0, Math.PI * 2);
    ctx.fill();

    /* 内核：亮度 ∝ available/equity */
    var bg = ctx.createRadialGradient(cx - pg * 0.22, cy - pg * 0.3, pg * 0.04, cx, cy, pg);
    bg.addColorStop(0, "hsla(190,72%," + Math.round(26 + 30 * lit) + "%,.95)");
    bg.addColorStop(0.62, "hsla(200,70%," + Math.round(14 + 14 * lit) + "%,.92)");
    bg.addColorStop(1, "hsla(210,80%,5%,.85)");
    ctx.fillStyle = bg;
    ctx.beginPath();
    ctx.arc(cx, cy, pg, 0, Math.PI * 2);
    ctx.fill();

    ctx.beginPath();
    ctx.arc(cx, cy, pg, 0, Math.PI * 2);
    ctx.strokeStyle = "rgba(150,235,255," + (0.28 + 0.38 * lit).toFixed(3) + ")";
    ctx.lineWidth = 1.2;
    ctx.stroke();

    /* 外圈细环 = 权益过去 60 秒轨迹（就在环形缓冲的采样点上画，不插值补点） */
    var r0 = pg * 1.28;
    var pts = eqSamples(60000);
    if (pts.length < 2) {
      ctx.beginPath();
      ctx.arc(cx, cy, r0, 0, Math.PI * 2);
      ctx.strokeStyle = "rgba(90,150,180,.20)";
      ctx.lineWidth = 1;
      ctx.stroke();
    } else {
      var mn = pts[0].eq, mx = pts[0].eq, k;
      for (k = 1; k < pts.length; k++) {
        if (pts[k].eq < mn) mn = pts[k].eq;
        if (pts[k].eq > mx) mx = pts[k].eq;
      }
      var span = Math.max(1e-9, mx - mn);
      ctx.beginPath();
      for (k = 0; k < pts.length; k++) {
        var a = -Math.PI * 0.5 + (k / (pts.length - 1)) * Math.PI * 2;
        var off = ((pts[k].eq - mn) / span - 0.5) * (pg * 0.16);
        var px = cx + Math.cos(a) * (r0 + off);
        var py = cy + Math.sin(a) * (r0 + off);
        if (k === 0) ctx.moveTo(px, py); else ctx.lineTo(px, py);
      }
      ctx.strokeStyle = "rgba(150,235,255,.48)";
      ctx.lineWidth = 1.3;
      ctx.stroke();
    }

    /* 核心脚下的精确值：视觉层给形状，数字仍然要有出处 */
    ctx.textAlign = "center";
    if (S.hasSnap) {
      ctx.fillStyle = "rgba(190,225,245,.72)";
      ctx.font = "12px " + monoFont();
      ctx.fillText("权益 " + fx(eq) + " · 可用 " + fx(num(S.snap.available, 0)), cx, cy + pg * 1.28 + 20);
      ctx.fillStyle = "rgba(120,150,175,.5)";
      ctx.font = "10px " + monoFont();
      ctx.fillText("半径 ∝ log(equity) · 亮度 ∝ available/equity", cx, cy + pg * 1.28 + 34);
    } else {
      ctx.fillStyle = "rgba(140,170,195,.62)";
      ctx.font = "12px " + monoFont();
      ctx.fillText(S.disabled ? "账户模块未启用：通道已连上，但后端没有账户镜像（不白屏，也不编数据）"
                              : "等待 /ws/account 快照（此刻没有任何数据）", cx, cy + pg + 26);
      ctx.strokeStyle = "rgba(120,170,200,.3)";
      ctx.setLineDash([5, 6]);
      ctx.beginPath();
      ctx.arc(cx, cy, pg, 0, Math.PI * 2);
      ctx.stroke();
      ctx.setLineDash([]);
    }
    ctx.textAlign = "start";
  }

  /* ---- 粒子 ---- */
  function drawSparks(now) {
    for (var i = 0; i < SPARKS.length; i++) {
      var p = SPARKS[i];
      var t = clamp(p.life / p.ttl, 0, 1);
      ctx.globalAlpha = (1 - t) * 0.85;
      ctx.fillStyle = p.color;
      ctx.beginPath();
      ctx.arc(p.x, p.y, p.r * (1 - 0.5 * t), 0, Math.PI * 2);
      ctx.fill();
    }
    ctx.globalAlpha = 1;
  }

  /* ---- 层 4 · 事件河流 ---- */
  function drawRiver(now) {
    for (var i = 0; i < RIBS.length; i++) {
      var rb = RIBS[i];
      var age = now - rb.t0;
      if (age > rb.life) continue;
      var prog = clamp(age / rb.life, 0, 1);
      var alpha = 1 - prog;
      if (age < 160) alpha *= age / 160;
      var y = LAY.playH * rb.lane;
      var baseA = (GLOWALPHA[rb.g] !== undefined) ? GLOWALPHA[rb.g] : 0.85;
      ctx.globalAlpha = clamp(alpha * baseA, 0, 1);
      ctx.strokeStyle = GC[rb.g] || GC.other;
      ctx.lineWidth = 2.1;
      ctx.beginPath();
      if (rb.g === "stale") {
        /* 灰噪：断续光条，形状上就能和实线区分 */
        for (var d = 0; d < rb.w; d += 9) {
          ctx.moveTo(rb.x + d, y);
          ctx.lineTo(rb.x + Math.min(rb.w, d + 4), y);
        }
      } else if (rb.g === "loop") {
        for (var d2 = 0; d2 < rb.w; d2 += 12) {
          ctx.moveTo(rb.x + d2, y);
          ctx.lineTo(rb.x + Math.min(rb.w, d2 + 2), y);
        }
      } else {
        ctx.moveTo(rb.x, y);
        ctx.lineTo(rb.x + rb.w, y);
        /* 光条头部一个小方块，方向（往左走）看得见 */
        ctx.moveTo(rb.x + rb.w, y - 2.4);
        ctx.lineTo(rb.x + rb.w, y + 2.4);
      }
      ctx.stroke();
      HIT.ribs.push({ x: rb.x, w: rb.w, y: y, rec: rb.rec });
    }
    ctx.globalAlpha = 1;
  }

  /* ---- 层 4 右沿：过去 60 秒每秒事件密度 ---- */
  function drawDensity(now) {
    var x = W - 8;
    var top = LAY.playH * 0.18;
    var span = LAY.playH * 0.6;
    var max = 1, i;
    for (i = 0; i < 60; i++) if (DENS[i] > max) max = DENS[i];
    var step = span / 60;
    for (i = 0; i < 60; i++) {
      var c = DENS[i];
      var wbox = 2 + 6 * (c / max);
      ctx.globalAlpha = 1;
      ctx.fillStyle = c > 0 ? "rgba(140,215,240,.6)" : "rgba(90,120,140,.13)";
      ctx.fillRect(x - wbox, top + i * step, wbox, Math.max(1, step - 1));
    }
    ctx.fillStyle = "rgba(110,140,165,.5)";
    ctx.font = "9px " + monoFont();
    ctx.textAlign = "right";
    ctx.fillText("60s 事件密度", x - 2, top - 6);
    ctx.textAlign = "start";
  }

  /* ---- stale 边缘脉冲环 ---- */
  function drawEdgePulse(now) {
    if (!S.stale) return;
    var a = 0.16 + 0.22 * Math.abs(Math.sin(now * 0.0042));
    ctx.strokeStyle = "rgba(255,85,102," + a.toFixed(3) + ")";
    ctx.lineWidth = 3;
    ctx.strokeRect(1.5, 1.5, W - 3, LAY.playH - 3);
    ctx.lineWidth = 1;
    ctx.strokeStyle = "rgba(255,85,102," + (a * 0.5).toFixed(3) + ")";
    ctx.strokeRect(7.5, 7.5, W - 15, LAY.playH - 15);
  }

  function drawFrozenTag(now) {
    if (!S.frozen) return;
    ctx.fillStyle = "rgba(240,180,41,.85)";
    ctx.font = "11px " + monoFont();
    ctx.fillText("画面已冻结（空格恢复；数据仍在进）", 14, LAY.playH - 12);
  }

  /* ---- 层 9 · 图例：把「这些动来动去的东西是什么」写在画面上 ----
   *
   * ★★ 2026-12-04 用户原话：「动画区域我看到有一堆游动的小短横线在往右走，
   *    不知道是什么，鼠标也抓不住」。
   *
   *    「不知道是什么」是设计缺陷，不是用户的问题：一块画满编码（粗细、颜色、
   *    方位、长度各有含义）的画布，如果没有任何一处说明，它对新用户就是一坨
   *    没有名字的运动。而这个项目的老教训正是「沉默的失效比报错危险得多」——
   *    看不懂的视觉编码等于失效的视觉编码。
   *
   *    所以这里给一行**常驻**图例，把四个主要编码点名。
   *    颜色用小方块直接取自绘制用的色板，读图例就能对上画面。
   */
  function drawLegend(now) {
    /* 冻结时让位给「画面已冻结」那条更紧急的提示（同一行位置） */
    if (S.frozen) return;
    var y = LAY.playH - 13;
    var x = 12;
    var items = [
      /* 光条本身按事件类别上色，图例里用中性填充色代表「一整个类别」 */
      { c: GC.fill, t: "光条＝账户事件（宽度∝金额，可悬停）" },
      { c: "rgba(140,215,240,.6)", t: "右沿＝60s 事件密度" },
      { c: GC.order, t: "圆点＝挂单" },
      { c: "rgba(190,225,245,.75)", t: "核心＝权益" }
    ];
    ctx.globalAlpha = 1;
    ctx.textAlign = "left";
    ctx.font = "10px " + monoFont();
    for (var i = 0; i < items.length; i++) {
      var it = items[i];
      ctx.fillStyle = it.c;
      ctx.fillRect(x, y - 5.5, 5, 5);
      ctx.fillStyle = "rgba(130,160,185,.62)";
      ctx.fillText(it.t, x + 8, y);
      x += 8 + ctx.measureText(it.t).width + 14;
    }
  }

  function drawTooltip() {
    var hv = S.hover;
    if (!hv || !hv.rec) return;
    var r = hv.rec;
    var lines = [];
    lines.push("#" + (r.seq || "-") + "  " + fmtTs(r.ts) + "  " + (r.gap ? "GAP" : (r.kind || "?")) +
               (r.reason ? "  reason=" + r.reason : ""));
    if (r.client_id) lines.push("client_id: " + r.client_id);
    var txt = r.text === "" ? "(服务端未提供 text 字段)" : r.text;
    /* ★ 字号 11 → 13px、行高 15 → 19、每行 74 → 52 字
       （2026-12-04 用户原话：「tooltip 字体太小！」）。
       字号变大后每行能放的字自然变少，所以折行宽度同步缩小，
       否则框会横向拉出画布。 */
    var FS = 13, LH = 19, PAD_X = 11, PAD_Y = 13;
    var wrapped = wrapText(txt, 52);
    for (var i = 0; i < wrapped.length && i < 5; i++) lines.push(wrapped[i]);
    if (wrapped.length > 5) lines.push("…（更长，完整内容见证据带）");

    ctx.font = FS + "px " + monoFont();
    var wMax = 0, k;
    for (k = 0; k < lines.length; k++) {
      var m = ctx.measureText(lines[k]).width;
      if (m > wMax) wMax = m;
    }
    var bw = wMax + PAD_X * 2, bh = lines.length * LH + PAD_Y * 2 - 4;
    var bx = clamp(hv.mx + 14, 4, Math.max(4, W - bw - 4));
    var by = clamp(hv.my - bh - 14, 4, Math.max(4, LAY.playH - bh - 4));

    ctx.fillStyle = "rgba(5,9,14,.96)";
    ctx.strokeStyle = "rgba(110,170,215,.65)";
    ctx.lineWidth = 1;
    ctx.fillRect(bx, by, bw, bh);
    ctx.strokeRect(bx + 0.5, by + 0.5, bw - 1, bh - 1);

    ctx.textAlign = "left";
    for (k = 0; k < lines.length; k++) {
      ctx.fillStyle = k === 0 ? "#8fd7ff" : "#dbe8f4";
      ctx.fillText(lines[k], bx + PAD_X, by + PAD_Y + k * LH + 2);
    }
  }

  function monoFont() {
    return '"JetBrains Mono","Cascadia Mono",Consolas,Menlo,monospace';
  }

  /* 带底衬的文字 —— 画布上的数字直接压在高频流场背景上根本读不清
     （用户反馈「连价格标记都看不清」）。做法：先铺一块半透明深色圆角底，
     再写亮色文字。★ 底衬不参与 hover / 命中测试，纯粹是给眼睛用的。 */
  function txtPlate(ctx, text, x, y, color, size, opt) {
    var o = opt || {};
    var fs = size || 12.5;
    ctx.save();
    ctx.font = (o.bold === false ? "" : "700 ") + fs + "px " + monoFont();
    var w = ctx.measureText(text).width;
    var pad = 5, h = fs + 7;
    var bx = o.align === "center" ? x - w / 2 : x;
    var by = o.baseline === "middle" ? y - h / 2 : y - fs;
    ctx.globalAlpha = (o.alpha === undefined ? 0.86 : o.alpha);
    ctx.fillStyle = "#050a10";
    var r = 3;
    ctx.beginPath();
    ctx.moveTo(bx - pad + r, by);
    ctx.lineTo(bx + w + pad - r, by);
    ctx.quadraticCurveTo(bx + w + pad, by, bx + w + pad, by + r);
    ctx.lineTo(bx + w + pad, by + h - r);
    ctx.quadraticCurveTo(bx + w + pad, by + h, bx + w + pad - r, by + h);
    ctx.lineTo(bx - pad + r, by + h);
    ctx.quadraticCurveTo(bx - pad, by + h, bx - pad, by + h - r);
    ctx.lineTo(bx - pad, by + r);
    ctx.quadraticCurveTo(bx - pad, by, bx - pad + r, by);
    ctx.closePath();
    ctx.fill();
    if (o.border) {
      ctx.strokeStyle = o.border;
      ctx.lineWidth = 1;
      ctx.stroke();
    }
    ctx.globalAlpha = 1;
    ctx.fillStyle = color || "#e4eefa";
    ctx.textAlign = o.align === "center" ? "center" : "left";
    ctx.textBaseline = o.baseline === "middle" ? "middle" : "alphabetic";
    ctx.fillText(text, o.align === "center" ? x : bx + pad - 3,
                 o.baseline === "middle" ? y : y - 4);
    ctx.restore();
    ctx.textAlign = "start";
    ctx.textBaseline = "alphabetic";
  }


  /* ==================================================== 7b. 持仓 / 保护 / 请求谱
     ------------------------------------------------------------------ 为什么有这块
     用户 2026-12-02：「是不是要把经过账户请求的各种都列出来，特别是当有持仓的时候，
     要把持仓可视化出来，有止损挂单保护的时候也有相对应的 UI 视觉保护气场」。

     在此之前：持仓只有一个计数，**止损单和开仓单画得一模一样**（都是轨道光点）。
     也就是说「我被保护着」和「我在裸奔」在画面上**完全一样** —— 这类
     「看不见的状态」正是这个仓库反复吃亏的地方（硬停当初也是这样：屏幕上一
     切正常，人只能通过交易停摆才发现）。

     ★ 判据纪律：保护性挂单 = `reduce_only === true`（交易所真实字段），
       **不是** `purpose === "止损"`。`purpose` 是从 client_id 前缀**猜**的
       （account/provenance.py:66 原注释：「只用于显示，不参与任何判定」），
       拿猜出来的值做判定 = 判据里混进被判定对象。purpose 只用来给护盾**起名字**。
  */

  /* 每个持仓符号的动画态（角度、呼吸相位） */
  var POSV = {};
  /* 请求谱：120 个 1 秒桶，每桶 { t: 秒, m: { kind: 条数 } } */
  var SPECTRUM = [];
  var SPEC_SPAN = 120;                 /* 窗口 120 秒 */
  var specFilter = "";                 /* 点图例后只看某一种 kind */
  var specSig = "";                    /* 图例签名，变了才重建 DOM */

  /* 保护性挂单：只看 reduce_only（交易所真值），不看猜出来的 purpose */
  function protectOrders() {
    var out = [], os = S.snap.orders || [], i;
    for (i = 0; i < os.length; i++) {
      if (os[i] && os[i].reduce_only) out.push(os[i]);
    }
    return out;
  }

  /* 用途名（只用于给护盾起名字，不参与判定） */
  function protectName(o) {
    var p = String((o && o.purpose) || "");
    if (p === "止损") return "止损护盾";
    if (p === "止盈") return "止盈护盾";
    return "减仓护盾";
  }

  /* 保护覆盖率 = Σ reduce_only 挂单量 / Σ 持仓量。
     ★ 半保护比没保护**更危险** —— 它看起来像保护了。所以这个数必须算出来
       并且一直显示（HUD 的「保护」一栏 + 护盾的缺口）。 */
  function protectCoverage() {
    var ps = S.snap.positions || [], po = protectOrders(), i;
    var tot = 0, cov = 0;
    for (i = 0; i < ps.length; i++) tot += Math.abs(num(ps[i] && ps[i].qty, 0));
    for (i = 0; i < po.length; i++) cov += Math.abs(num(po[i] && po[i].qty, 0));
    return { tot: tot, cov: cov, frac: tot > 0 ? clamp(cov / tot, 0, 1) : 0 };
  }

  /* ---- 请求谱：按秒聚合 ---- */
  function spectrumPush(rec) {
    if (!rec || !rec.kind) return;
    var sec = Math.floor(num(rec.ts, Date.now()) / 1000);
    var last = SPECTRUM.length ? SPECTRUM[SPECTRUM.length - 1] : null;
    if (last && last.t === sec) {
      last.m[rec.kind] = (last.m[rec.kind] || 0) + 1;
      return;
    }
    if (!last || sec > last.t) {
      /* ★ 中间空秒必须补空桶：不补的话柱子会挤在一起，时间轴就是在撒谎
         （和「不许插值」是同一条纪律的反面 —— 时间轴上不能没有时间）。 */
      var gap = last ? Math.min(SPEC_SPAN, sec - last.t - 1) : 0, g;
      for (g = 0; g < gap; g++) SPECTRUM.push({ t: last.t + 1 + g, m: {} });
      SPECTRUM.push({ t: sec, m: {} });
      SPECTRUM[SPECTRUM.length - 1].m[rec.kind] = 1;
      while (SPECTRUM.length > SPEC_SPAN) SPECTRUM.shift();
      return;
    }
    /* 乱序（时钟回拨 / 重放）：按秒找桶，找不到就丢弃 ——
       宁可不画，也不许把时间轴画乱。 */
    var i;
    for (i = SPECTRUM.length - 1; i >= 0; i--) {
      if (SPECTRUM[i].t === sec) {
        SPECTRUM[i].m[rec.kind] = (SPECTRUM[i].m[rec.kind] || 0) + 1;
        return;
      }
      if (SPECTRUM[i].t < sec) return;
    }
  }

  function spectrumRate() {
    var k = Math.min(10, SPECTRUM.length), n = 0, i, j, b;
    if (k <= 0) return 0;
    for (i = SPECTRUM.length - k; i < SPECTRUM.length; i++) {
      if (i < 0) continue;
      b = SPECTRUM[i].m;
      for (j in b) {
        if (Object.prototype.hasOwnProperty.call(b, j)) n += b[j];
      }
    }
    return n / k;
  }

  function spectrumKinds() {
    var tot = {}, i, j, b;
    for (i = 0; i < SPECTRUM.length; i++) {
      b = SPECTRUM[i].m;
      for (j in b) {
        if (!Object.prototype.hasOwnProperty.call(b, j)) continue;
        tot[j] = (tot[j] || 0) + b[j];
      }
    }
    return Object.keys(tot).sort(function (a, c) {
      return tot[c] - tot[a];
    }).map(function (k) {
      return { kind: k, n: tot[k], group: GROUP[k] || "other" };
    });
  }

  /* ---- 几何 ---- */

  /* 价格变动百分比 → 杆长（**对数**刻度：线性会让 0.1% 和 1% 看不出差别，
     而首仓的小波动恰恰是最该看见的） */
  function moveLen(pct) {
    return clamp(34 + 150 * Math.log1p(pct * 40) / Math.log(41), 34, 190);
  }

  function posGeom(pos, i, n) {
    var entry = num(pos && pos.entry, 0), mark = num(pos && pos.mark, 0);
    var long = String((pos && pos.side) || "LONG").toUpperCase() === "LONG";
    /* 多：右上 45°；空：左下 45°。多个符号按角度均分 */
    var base = long ? -Math.PI / 4 : Math.PI * 0.75;
    if (n > 1) base += (i - (n - 1) / 2) * (Math.PI / 6);
    var pct = entry > 0 ? Math.abs(mark - entry) / entry : 0;
    var liqPct = 0;
    if (entry > 0 && num(pos && pos.liq_price, 0) > 0) {
      liqPct = Math.abs(num(pos.liq_price, 0) - entry) / entry;
    }
    var upnl = num(pos && pos.upnl, 0);
    return {
      long: long, ang: base,
      len: moveLen(pct), pct: pct, liqPct: liqPct, upnl: upnl,
      w: clamp(num(pos && pos.notional, 0) /
               Math.max(1, num(S.snap.equity, 0)) * 26, 3, 14),
      col: upnl >= 0 ? "#3ddc84" : "#ff4d6a"
    };
  }

  function hexPoints(cx, cy, r, rot) {
    var pts = [], i, a;
    for (i = 0; i < 6; i++) {
      a = rot + i * Math.PI / 3;
      pts.push([cx + Math.cos(a) * r, cy + Math.sin(a) * r]);
    }
    return pts;
  }

  function poly(pts, close) {
    var i;
    ctx.beginPath();
    ctx.moveTo(pts[0][0], pts[0][1]);
    for (i = 1; i < pts.length; i++) ctx.lineTo(pts[i][0], pts[i][1]);
    if (close) ctx.closePath();
  }

  /* ---- 层 6 · 持仓体（场景 S2）----
     为什么是「杆」不是「弧」：轨道（挂单）是**环形**的，表示「围绕核心的待办」；
     持仓是**单向**的（只有多或空），必须用**方向性**几何表达，一眼可辨。 */
  function drawPositions(now) {
    if (!HIT.pos) HIT.pos = [];
    HIT.pos.length = 0;
    var ps = S.snap.positions || [], n = ps.length, i;
    if (!n) return;
    var cov = protectCoverage();
    var r0base = LAY.coreR * 1.06 + 10;
    for (i = 0; i < n; i++) {
      var p = ps[i] || {};
      var g = posGeom(p, i, n);
      var zoom = S.view.zoom || 1;
      var r0 = r0base * zoom;
      var r1 = r0 + g.len * zoom;
      var ca = Math.cos(g.ang), sa = Math.sin(g.ang);
      var x0 = LAY.cx + ca * r0, y0 = LAY.cy + sa * r0;
      var x1 = LAY.cx + ca * r1, y1 = LAY.cy + sa * r1;
      var danger = g.liqPct > 0 && g.liqPct < 0.15;
      var col = danger ? "#ff2d55" : g.col;

      /* 杆：先画一层柔光（体现「有仓位在承重」），再画实心 */
      ctx.globalAlpha = 0.22;
      ctx.strokeStyle = col;
      ctx.lineWidth = g.w + 8;
      ctx.lineCap = "round";
      ctx.beginPath(); ctx.moveTo(x0, y0); ctx.lineTo(x1, y1); ctx.stroke();

      ctx.globalAlpha = 0.9;
      ctx.lineWidth = g.w;
      ctx.beginPath(); ctx.moveTo(x0, y0); ctx.lineTo(x1, y1); ctx.stroke();

      /* 无保护 → 杆变虚线（形状编码，不靠颜色） */
      if (cov.tot > 0 && cov.frac <= 0) {
        ctx.globalAlpha = 0.35;
        ctx.strokeStyle = "#8b98a7";
        ctx.lineWidth = 1.5;
        ctx.setLineDash([4, 5]);
        ctx.beginPath(); ctx.moveTo(x0, y0); ctx.lineTo(x1, y1); ctx.stroke();
        ctx.setLineDash([]);
      }

      /* 远端标记（现价） */
      ctx.globalAlpha = 1;
      ctx.fillStyle = col;
      ctx.beginPath(); ctx.arc(x1, y1, Math.max(3, g.w * 0.62), 0, Math.PI * 2); ctx.fill();

      /* 强平刻痕：在**亏损方向**（杆的反向）上，距离 = |liq − entry| / entry。
         ★ 越近越红、越近闪得越快 —— 「离爆仓还有多远」是仓位唯一的生死线。 */
      if (g.liqPct > 0) {
        var lLen = moveLen(g.liqPct) * zoom;
        var lx = x0 - ca * lLen, ly = y0 - sa * lLen;
        var blink = danger ? (0.35 + 0.65 * Math.abs(Math.sin(now / 160))) : 0.55;
        ctx.globalAlpha = blink;
        ctx.strokeStyle = danger ? "#ff2d55" : "#f0b429";
        ctx.lineWidth = danger ? 3 : 2;
        ctx.beginPath();
        ctx.moveTo(lx - sa * -7, ly + ca * -7);
        ctx.lineTo(lx + sa * -7, ly - ca * -7);
        ctx.stroke();
        ctx.globalAlpha = 0.85;
        ctx.fillStyle = danger ? "#ff2d55" : "#f0b429";
        /* ★ 价格标记必须有底衬 + 更大字号：原来 10px 压在流场上读不清。 */
        txtPlate(ctx, "☠ " + fx(num(p.liq_price, 0)), lx + 7, ly - 5,
                 danger ? "#ff6072" : "#f5bd3c", 12.5, { border: danger ? "#6d2830" : "#6b5624" });
      }

      /* 文字：entry → mark 与 uPnL（精确值，不许插值） */
      ctx.globalAlpha = 0.95;
      txtPlate(ctx, fx(num(p.entry, 0)) + " → " + fx(num(p.mark, 0)),
               x1 + 10, y1 - 5, col, 12.5, {});
      txtPlate(ctx, (g.upnl >= 0 ? "+" : "") + fx(g.upnl) + " U",
               x1 + 10, y1 + 19, g.upnl >= 0 ? "#3ddc84" : "#ff4d6a", 12.5,
               { border: g.upnl >= 0 ? "#1d5a3f" : "#6d2830" });

      if (!HIT.pos) HIT.pos = [];
      HIT.pos.push({ x: x1, y: y1, pos: p });
    }
    ctx.globalAlpha = 1;
  }

  /* ---- 层 7 · 保护气场（场景 S3 / S4）----
     六边形而不是圆形：圆形已经被核心、轨道、权益壳层占满了，再用圆会和它们混。
     用户 2026-12-02 确认六边形 + 「无保护」常驻显示。 */
  function drawShield(now) {
    var ps = S.snap.positions || [], po = protectOrders(), i;
    if (!ps.length) {
      if (noprotEl) noprotEl.classList.add("acct-hide");
      return;
    }
    var cov = protectCoverage();
    var dangerAll = false;
    for (i = 0; i < ps.length; i++) {
      var gg = posGeom(ps[i], i, ps.length);
      if (gg.liqPct > 0 && gg.liqPct < 0.15) dangerAll = true;
    }

    /* 没有保护单：持仓体「裸奔」提示（用户要求常驻，不是闪一下） */
    if (noprotEl) {
      if (cov.frac <= 0) {
        noprotEl.classList.remove("acct-hide");
        noprotEl.textContent = "⚠ 无保护 · 持仓 " + ps.length + " 个";
        noprotEl.className = "acct-noprot" + (dangerAll ? " danger" : "");
      } else {
        noprotEl.classList.add("acct-hide");
      }
    }
    if (cov.frac <= 0) return;

    var zoom = S.view.zoom || 1;
    var r0base = LAY.coreR * 1.06 + 10;
    for (i = 0; i < ps.length; i++) {
      var p = ps[i] || {};
      var g = posGeom(p, i, ps.length);
      var r1 = r0base * zoom + g.len * zoom;
      var mx = LAY.cx + Math.cos(g.ang) * r1;
      var my = LAY.cy + Math.sin(g.ang) * r1;
      var danger = g.liqPct > 0 && g.liqPct < 0.15;
      var breathe = 1 + 0.06 * Math.sin(now / 380 + i * 1.7);
      var R = clamp(g.len * 0.55, 26, 92) * breathe;
      var col = danger ? "#ff2d55" : (String(p.purpose || "") === "止盈"
                                     ? "#4dd0e1" : "#ffb82e");
      var pts = hexPoints(mx, my, R, -Math.PI / 2);

      /* 底：整圈极淡（「护盾存在」） */
      ctx.globalAlpha = 0.13;
      ctx.strokeStyle = col;
      ctx.lineWidth = 1.5;
      poly(pts, true);
      ctx.stroke();

      /* 覆盖：按覆盖率点亮前 N 条边。
         ★ 半保护必须看得出「有缺口」—— 画成完整护盾就是在撒谎。 */
      var edges = Math.round(cov.frac * 6);
      ctx.globalAlpha = danger ? (0.42 + 0.38 * Math.abs(Math.sin(now / 130)))
                               : 0.62;
      ctx.lineWidth = 2.6;
      ctx.strokeStyle = col;
      for (var e = 0; e < edges; e++) {
        ctx.beginPath();
        ctx.moveTo(pts[e][0], pts[e][1]);
        ctx.lineTo(pts[(e + 1) % 6][0], pts[(e + 1) % 6][1]);
        ctx.stroke();
      }

      /* 填充 + 顶点流动光点（「系统在跑」） */
      ctx.globalAlpha = 0.05;
      ctx.fillStyle = col;
      poly(pts, true);
      ctx.fill();
      ctx.globalAlpha = 0.75;
      ctx.fillStyle = col;
      var ph = (now / 1400 + i * 0.3) % 1;
      var seg = ph * 6, si = Math.floor(seg) % 6, sf = seg - Math.floor(seg);
      var ax = pts[si][0] + (pts[(si + 1) % 6][0] - pts[si][0]) * sf;
      var ay = pts[si][1] + (pts[(si + 1) % 6][1] - pts[si][1]) * sf;
      ctx.beginPath(); ctx.arc(ax, ay, 2.2, 0, Math.PI * 2); ctx.fill();

      /* 名字（purpose 只用于显示） */
      ctx.globalAlpha = 0.8;
      ctx.font = "10px " + monoFont();
      ctx.textAlign = "center";
      ctx.fillStyle = col;
      ctx.fillText(protectName(po[0]), mx, my - R - 8);
    }
    /* 半保护：把未保护的百分比写出来 */
    if (cov.frac < 0.999) {
      ctx.globalAlpha = 0.85;
      ctx.font = "11px " + monoFont();
      ctx.textAlign = "center";
      ctx.fillStyle = "#f0b429";
      ctx.fillText("未保护 " + Math.round((1 - cov.frac) * 100) + "%",
                   LAY.cx, LAY.cy - LAY.coreR - 30);
    }
    ctx.globalAlpha = 1;
  }

  /* ---- 层 8 · 心跳扫描环（「系统活着」的证据）----
     守卫巡检 10 秒一拍，环就 10 秒扫一圈。没有拍就画不出来 —— 不编运动。 */
  function drawHeartbeat(now) {
    if (!S.beat || !num(S.beat.ts, 0)) return;
    var period = 10000;
    var ph = ((now - num(S.beat.ts, 0)) % period) / period;
    if (ph < 0) ph += 1;
    var R = LAY.coreR * 1.12;
    var a0 = -Math.PI / 2 + ph * Math.PI * 2;
    ctx.globalAlpha = 0.26 * (1 - ph);
    ctx.strokeStyle = "#3fe0d0";
    ctx.lineWidth = 2;
    ctx.beginPath();
    ctx.arc(LAY.cx, LAY.cy, R, a0, a0 + Math.PI * 0.42);
    ctx.stroke();
    ctx.globalAlpha = 1;
  }

  /* ---- 层 9 · 请求谱（「经过账户的各种请求」）---- */
  function drawSpectrum(now) {
    if (!specCv) return;
    var w = specCv.clientWidth, h = specCv.clientHeight;
    if (!w || !h) return;
    if (specCv.width !== Math.round(w * DPR) ||
        specCv.height !== Math.round(h * DPR)) {
      specCv.width = Math.round(w * DPR);
      specCv.height = Math.round(h * DPR);
    }
    var c2 = specCv.getContext("2d");
    c2.setTransform(DPR, 0, 0, DPR, 0, 0);
    c2.clearRect(0, 0, w, h);

    var kinds = spectrumKinds();
    var sig = kinds.map(function (k) { return k.kind; }).join(",");
    if (sig !== specSig && specLegend) {
      specSig = sig;
      specLegend.textContent = "";
      kinds.slice(0, 6).forEach(function (k) {
        var el = document.createElement("button");
        el.type = "button";
        el.className = "spec-k" + (specFilter === k.kind ? " on" : "");
        el.style.color = GC[k.group] || GC.other;
        el.textContent = k.kind + " " + k.n;
        el.onclick = function () {
          specFilter = (specFilter === k.kind) ? "" : k.kind;
          specSig = "";              /* 强制重建图例高亮 */
          renderTable();
        };
        specLegend.appendChild(el);
      });
    }
    if (specRate) {
      specRate.textContent = spectrumRate().toFixed(1) + " 条/s";
    }

    var n = SPECTRUM.length;
    if (!n) {
      c2.globalAlpha = 0.4;
      c2.fillStyle = "#8b98a7";
      c2.font = "11px " + monoFont();
      c2.textAlign = "left";
      c2.fillText("等待 /ws/account 事件…", 6, h / 2 + 4);
      return;
    }

    var maxV = 1, i, b, j;
    for (i = 0; i < n; i++) {
      b = SPECTRUM[i].m;
      var sum = 0;
      for (j in b) {
        if (Object.prototype.hasOwnProperty.call(b, j)) sum += b[j];
      }
      if (sum > maxV) maxV = sum;
    }
    var cw = Math.max(1, w / SPEC_SPAN);
    var order = ["balance", "pos", "order", "fill", "cancel", "risk",
                 "loop", "stale", "other"];
    for (i = 0; i < n; i++) {
      var bucket = SPECTRUM[i];
      var x = w - (n - i) * cw;
      var y = h;
      for (var oi = 0; oi < order.length; oi++) {
        var grp = order[oi];
        var cnt = 0, kk;
        for (kk in bucket.m) {
          if (!Object.prototype.hasOwnProperty.call(bucket.m, kk)) continue;
          if ((GROUP[kk] || "other") === grp) cnt += bucket.m[kk];
        }
        if (!cnt) continue;
        var hh = (cnt / maxV) * (h - 4);
        c2.globalAlpha = 0.85;
        c2.fillStyle = GC[grp] || GC.other;
        c2.fillRect(x, y - hh, Math.max(1, cw - 0.7), hh);
        y -= hh;
      }
    }
    c2.globalAlpha = 1;
  }

  /* ============================================================ 8. 权益曲线面板 */
  function drawEqPanel(now) {
    if (!S.eqOpen || !eqc) return;
    var w = eqc.clientWidth, h = eqc.clientHeight;
    if (!w || !h) return;
    if (eqc.width !== Math.round(w * DPR) || eqc.height !== Math.round(h * DPR)) {
      eqc.width = Math.round(w * DPR);
      eqc.height = Math.round(h * DPR);
    }
    var g = eqc.getContext("2d");
    if (!g) return;
    g.setTransform(DPR, 0, 0, DPR, 0, 0);
    g.clearRect(0, 0, w, h);

    var pts = eqSamples(S.eqRange);
    g.strokeStyle = "rgba(60,90,115,.28)";
    g.lineWidth = 1;
    var i;
    for (i = 0; i <= 4; i++) {
      var yy = 8 + (h - 26) * i / 4;
      g.beginPath(); g.moveTo(34, yy); g.lineTo(w - 8, yy); g.stroke();
    }

    if (pts.length < 2) {
      g.fillStyle = "rgba(140,170,195,.6)";
      g.font = "11px " + monoFont();
      g.fillText("采样点不足 2 个 · 等下一次快照推送，或换 24h（历史采样会补进来）", 36, h / 2);
      if (eqNote) eqNote.textContent = "采样 " + pts.length + " 点 · 来源：account_snapshot.equity";
      return;
    }

    var mn = pts[0].eq, mx = pts[0].eq;
    for (i = 1; i < pts.length; i++) {
      if (pts[i].eq < mn) mn = pts[i].eq;
      if (pts[i].eq > mx) mx = pts[i].eq;
    }
    /* ★ 窗口内权益一点没变时，画出来的是一条居中直线 —— 和「没数据」在
     *   视觉上完全一样。不做标记的话，用户会以为面板坏了（实测就是
     *   「权益轨迹怎么没有曲线出来」）。这里把「平的」说出来。 */
    var flat = (mx - mn) < 1e-9;
    var flatEq = mn;
    if (flat) { mx = mn + 0.5; mn = mn - 0.5; }    var pad = (mx - mn) * 0.12;
    mn -= pad; mx += pad;
    var x0 = 34, x1 = w - 8, y0 = 8, y1 = h - 18;

    g.beginPath();
    for (i = 0; i < pts.length; i++) {
      var px = x0 + (x1 - x0) * (i / (pts.length - 1));
      var py = y1 - (y1 - y0) * ((pts[i].eq - mn) / (mx - mn));
      if (i === 0) g.moveTo(px, py); else g.lineTo(px, py);
    }
    g.strokeStyle = "#5fd0e6";
    g.lineWidth = 1.6;
    g.stroke();

    g.fillStyle = "rgba(120,150,175,.75)";
    g.font = "10px " + monoFont();
    g.fillText(mx.toFixed(2), 2, y0 + 8);
    g.fillText(mn.toFixed(2), 2, y1);
    g.fillText(fmtTs(pts[0].t), x0, h - 4);
    g.textAlign = "right";
    g.fillText(fmtTs(pts[pts.length - 1].t), x1, h - 4);
    g.textAlign = "start";

    if (eqLast) eqLast.textContent = fx(pts[pts.length - 1].eq);
    if (eqNote) {
      var win = (S.eqRange >= 3600000
                 ? (S.eqRange / 3600000) + " 小时" : (S.eqRange / 1000) + " 秒");
      eqNote.textContent = flat
        ? ("窗口内权益无变化（" + pts.length + " 点全为 " + fx(flatEq)
           + "）· 换 24h 看历史 · 不插值、不外推")
        : ("采样 " + pts.length + " 点 · 区间 " + win
           + " · 来源：equity 采样（不插值、不外推）");
    }
  }

  /* ============================================================ 9. HUD / 证据带 / 侧栏 */
  function setText(el, s) { if (el && el.textContent !== s) el.textContent = s; }
  function setTone(el, tone) {
    if (!el) return;
    var cls = el.className.replace(/\s*(up|down|dim)\b/g, "");
    el.className = cls + (tone ? " " + tone : "");
  }


  /* ---------------- 现价（大号 + 跳动动效） ----------------
     ★ 来源优先级：持仓 mark > 限价单 price > 无。
       三者语义不同，所以标签会变（"现价" / "挂单价"），不给用户假货。
     ★ 为什么不在 tick 里直接改 DOM：报价频率远高于屏幕刷新。
       这里只记录最新值，由 refreshHud（跟随 rAF 的 hudDirty 节流）落地。 */
  function currentPrice() {
    var sn = S.snap || emptySnap();
    var ps = sn.positions || [], i;
    for (i = 0; i < ps.length; i++) {
      var m = num(ps[i].mark, 0);
      if (m > 0) return { px: m, src: "mark", sym: String(ps[i].symbol || "") };
    }
    var os = sn.orders || [];
    for (i = 0; i < os.length; i++) {
      var q = num(os[i].price, 0);
      if (q > 0) return { px: q, src: "order", sym: String(os[i].symbol || "") };
    }
    return { px: 0, src: "", sym: "" };
  }

  function refreshPrice() {
    if (!pxEl) return;
    var cur = currentPrice();
    var el = pxEl;
    if (!cur.px) {
      /* 无行情：清掉动效与颜色，避免残留上一次的绿/琥珀让人误读。 */
      if (PX.last !== 0) { PX.last = 0; }
      setText(pxK, "现价");
      /* ★ 2026-12-03：这里原来写 "--"。
         `--` 读起来像「还没加载 / 坏了」，而真实情况是**账户事实** ——
         没有持仓、也没有挂单，本来就不存在价格来源。两者该采取的动作
         完全不同：前者去查故障，后者什么都不用做。所以写「无源」。 */
      setText(pxV, "无源");
      setText(pxD, "");
      el.className = "acct-px px-nosrc";
      el.title = "现价：当前没有任何持仓或挂单，拿不到标记价（账户事实，不是故障）";
      return;
    }
    var prev = PX.last;
    var dir = 0;
    if (prev > 0 && cur.px !== prev) dir = cur.px > prev ? 1 : -1;
    PX.last = cur.px;

    setText(pxK, cur.src === "order" ? "挂单价" : "现价");
    setText(pxV, fx(cur.px, decOf(cur.px)));
    el.title = (cur.src === "order"
      ? "现价：无持仓，取挂单价格（" + (cur.sym || "-") + "）"
      : "现价：持仓标记价 mark（" + (cur.sym || "-") + "）");

    /* 增量：绝对点位 + 相对 bp —— 只显示「这次跳动」，不累计。 */
    if (dir && prev > 0) {
      var d = cur.px - prev;
      var bp = Math.abs(d) / prev * 10000;
      setText(pxD, (d > 0 ? "▲ +" : "▼ −") + fx(Math.abs(d), decOf(cur.px))
              + " · " + bp.toFixed(1) + "bp");
    } else if (!dir) {
      setText(pxD, "");
    }

    var cls = "acct-px" + (dir > 0 ? " px-up" : (dir < 0 ? " px-down" : ""));
    el.className = cls;
    if (dir) {
      /* 强制 reflow 再挂 px-tick：同一帧内连续两次变化也能重启动画
         （去掉 class 不 reflow 的话浏览器会把两次变化合并 → 第二次不闪）。 */
      void el.offsetWidth;
      el.className = cls + " px-tick";
      PX.lastShownAt = simNow;
      /* 动画结束就摘掉 px-tick，留着会让下一次 className 覆盖失效/残留。 */
      if (el._pxT) clearTimeout(el._pxT);
      el._pxT = setTimeout(function () {
        if (pxEl) pxEl.className = pxEl.className.replace(" px-tick", "");
      }, 620);
    }
  }

  /* 按数量级选小数位：BTC 2 位够，DOGE 要 5 位 —— 写死 2 位会把小额币显示成同一个数。 */
  function decOf(v) {
    v = Math.abs(num(v, 0));
    if (v >= 1000) return 1;
    if (v >= 10) return 2;
    if (v >= 1) return 4;
    return 5;
  }

  function refreshHud() {
    var sn = S.snap;
    var has = S.hasSnap;
    setText(hud.equity, has ? fx(sn.equity) : "--");
    setText(hud.avail, has ? fx(sn.available) : "--");
    setText(hud.balance, has ? fx(sn.balance) : "--");
    setText(hud.upnl, has ? fs(sn.unrealized) : "--");
    setTone(hud.upnl, has ? (sn.unrealized > 0 ? "up" : (sn.unrealized < 0 ? "down" : "dim")) : "dim");
    setText(hud.orders, has ? String((sn.orders || []).length) : "--");
    setText(hud.positions, has ? String((sn.positions || []).length) : "--");
    /* 保护覆盖率：半保护比没保护更危险（看起来像保护了），必须一直显示。 */
    var _cov = protectCoverage();
    if (!has || !_cov.tot) {
      setText(hud.protect, "--"); setTone(hud.protect, "dim");
    } else if (_cov.frac <= 0) {
      setText(hud.protect, "⚠ 无保护"); setTone(hud.protect, "down");
    } else if (_cov.frac < 0.999) {
      setText(hud.protect, Math.round(_cov.frac * 100) + "% 半保护");
      setTone(hud.protect, "dim");
    } else {
      setText(hud.protect, "✓ 全保护"); setTone(hud.protect, "up");
    }

    refreshPrice();

    if (elChips.conn) {
      var cn = S.conn + (S.disabled ? "（账户模块未启用）" : "");
      setText(elChips.conn, cn);
      elChips.conn.className = "chip2 " + (S.wsOk ? "ok" : (S.lastMsgAt ? "bad" : ""));
    }
    if (elChips.stale) {
      if (S.stale) {
        var secs = staleSeconds();
        setText(elChips.stale, "stale " + secs + "s · " + (REASON_CN[S.staleReason] || S.staleReason || "未知"));
        elChips.stale.className = "chip2 bad";
      } else {
        setText(elChips.stale, has ? "stale 否（" + fx(sn.age_ms / 1000, 1) + "s）" : "stale --");
        elChips.stale.className = "chip2 ok";
      }
    }
    if (elChips.stream) {
      if (S.streamDegraded) elChips.stream.classList.remove("acct-hide");
      else elChips.stream.classList.add("acct-hide");
    }
    /* GAP 常驻计数：证据带里的红色行会随时间滚走，这一格不会 ——
       「漏事件也要被看见」不能只靠那一瞬间。 */
    if (elChips.gap) {
      if (S.gapCount > 0) {
        elChips.gap.className = "chip2 bad";
        setText(elChips.gap, "GAP " + S.gapCount + " 段 seq 不连续");
      } else {
        elChips.gap.className = "chip2 acct-hide";
      }
    }
    /* 一致性矛盾常驻计数：系统请求的操作与账户事实对不上。
       ★ 为什么不跟其它 chip 合并：这不是「连接坏了」也不是「数据旧了」，
         而是「我们对账户的认知和现实不一致」—— 处置方式完全不同
         （前者重连/等待，后者要去查是哪条意图错了）。 */
    if (elChips.conflict) {
      var cf = num(S.conflictCount, 0);
      if (cf > 0) {
        elChips.conflict.className = "chip2 bad";
        setText(elChips.conflict, "矛盾 " + cf);
      } else {
        elChips.conflict.className = "chip2 acct-hide";
      }
    }
    if (elChips.beat) {
      var b = S.beat;
      if (b) {
        var st = b.stats || {};
        setText(elChips.beat, "轮询 " + num(st.poller_ok, 0) + "/失败 " + num(st.poller_fail, 0) +
          " · 推流 " + num(st.stream_events, 0) + " · 断 " + num(st.stream_reconnects, 0) +
          " · 最后成功 " + fx(num(st.last_ok_age_ms, 0) / 1000, 1) + "s 前");
      } else {
        setText(elChips.beat, "心跳 --");
      }
    }
    /* stale 红带：账户状态过期 N 秒（原因：xxx） */
    if (staleBand && staleText) {
      if (S.stale) {
        staleBand.classList.remove("acct-hide");
        setText(staleText, "账户状态过期 " + staleSeconds() + " 秒（原因：" +
          (REASON_CN[S.staleReason] || S.staleReason || "未给出 stale_reason") + "）");
        setText(staleExtra, "stale_reason=" + (S.staleReason || '""') +
          " · 视觉层已抽走 40% 饱和度，证据带不受影响");
      } else {
        staleBand.classList.add("acct-hide");
      }
    }
    renderHaltBand();
  }

  /* ====================================================== 硬停横幅
     用户要求：「硬停后的状态放在 web 端显眼的位置，让我能容易看到」。

     ★ 为什么必须**每帧重画**而不是「收到一次通知就画一次」：
       硬停是一个持续**状态**。只在它发生时推一条消息，人错过了就再也
       看不见 —— 而屏幕上的数字会继续正常跳动，看起来一切正常。
       用户当天正是靠「怎么不成交了」才发现自己被硬停的。

     ★ 为什么 `known === false` 时不是隐藏而是显示「未知」：
       拿不到闸状态时隐藏横幅，等于把「我看不见」伪装成「没事」。
       这正是本项目反复付代价的那类错误（把一个侧面信号的缺失
       当成好消息）。 */
  function renderHaltBand() {
    var band = $("acct-halt-band");
    if (!band) return;
    var g = S.guard || {};
    var halted = !!g.known && (g.halted_hard === true);
    var temp = !!g.known && (g.temp_block === true) && !halted;
    var root = $("acct-root");
    if (root) {
      if (halted || temp) root.classList.add("acct-halt-mode");
      else root.classList.remove("acct-halt-mode");
    }
    if (!halted && !temp) {
      band.classList.add("acct-hide");
      return;
    }
    band.classList.remove("acct-hide");
    var kindEl = $("acct-halt-kind");
    var titleEl = $("acct-halt-title");
    setText(titleEl, halted ? "⛔ 系统已硬停 —— 所有新开仓被拒绝"
                             : "⏸ 临时限制 —— 新开仓被暂时拒绝");
    setText(kindEl, "kind=" + (g.halt_kind || (halted ? "?" : "temp")));
    var reason = g.halt_reason || g.block_reason ||
      (halted ? "（闸没有给出 halt_reason —— 这本身是个缺陷）" : "");
    setText($("acct-halt-reason"), reason);

    /* 元信息：从什么时候开始、自动解除还剩多久。
       ★ release_in_days === null 且是硬停 → 「不会自动解除」，
         与「等 30 天自己好」是两种完全相反的处理方式，必须说清。 */
    var meta = [];
    if (g.halt_ts) {
      var d = new Date(num(g.halt_ts, 0));
      meta.push("自 " + d.toLocaleString());
      meta.push("已停 " + fmtDur((Date.now() - num(g.halt_ts, 0)) / 1000));
    }
    if (halted) {
      if (g.release_in_days === null || g.release_in_days === undefined) {
        meta.push("不会自动解除");
      } else {
        meta.push("冷却期还剩 " + fx(num(g.release_in_days, 0), 2) + " 天");
      }
    }
    setText($("acct-halt-meta"), meta.join(" · "));

    var fixEl = $("acct-halt-fix");
    if (fixEl) {
      if (halted && (g.halt_kind === "mismatch")) {
        /* 账实不符：点按钮后端会**先强制对账**，对账通过才解除。
           仍然要把「为什么它需要确认」写在脸上 —— 按钮不是万能钥匙。 */
        fixEl.innerHTML = "手工做 T 造成的错配可以一键解除（按钮会先按交易所持仓" +
          "强制对账，<b>对账通过才放行</b>）；对账后仍不一致说明来源查不清，" +
          "会拒绝解除并告诉你差多少。";
      } else if (halted) {
        fixEl.innerHTML = "解除：<code>POST /api/guard/reset</code>（冷却期内也可人工复位）";
      } else {
        fixEl.innerHTML = "临时限制会自行到期，无需操作";
      }
    }

    /* 解除按钮：只对 mismatch 出现。回撤硬停/止损失效硬停不给按钮——
       那些必须人真复盘过，不能一点就开（第 122/123/127 轮的闸）。 */
    var relBtn = $("acct-halt-release");
    if (relBtn) {
      if (halted && (g.halt_kind === "mismatch")) {
        relBtn.classList.remove("acct-hide");
        if (!relBtn.disabled) {
          relBtn.textContent = "⟳ 按交易所账对齐并解除";
          relBtn.onclick = function () { releaseMismatch(relBtn); };
        }
      } else {
        relBtn.classList.add("acct-hide");
        relBtn.onclick = null;
      }
    }
  }

  /* 解除「账实不符」硬停：后端先强制对账，账对不齐返回 409。
     ★ 不做本地乐观清状态再等推送：这道闸是拿真钱放的，
       必须以接口返回的 ok 为准。解除成功后下一拍推送会重画横幅。 */
  function releaseMismatch(btn) {
    if (!window.confirm(
      "将先按交易所真实持仓强制对账一次；\n" +
      "对账通过才解除硬停（对账后仍不一致会拒绝）。\n" +
      "只解这一道闸，历史峰值与回撤基线不动。\n\n继续？")) return;
    var old = btn.textContent;
    btn.disabled = true;
    btn.textContent = "对账中…";
    fetch("/api/guard/release-mismatch", {
      method: "POST",
      headers: { "X-Auth-Token": TOKEN }
    }).then(function (r) {
      return r.json().then(function (j) {
        return { status: r.status, body: j };
      });
    }).then(function (x) {
      var b = x.body || {};
      if (b.ok) {
        btn.textContent = "已解除";
        if (S.guard) {
          S.guard.halted_hard = false;
          S.guard.halt_kind = "";
          S.guard.halt_reason = "";
        }
        renderHaltBand();
        refreshHud();
        return;
      }
      btn.disabled = false;
      btn.textContent = old;
      window.alert("未解除：" + (b.error || b.reason || ("HTTP " + x.status)) +
        (b.halt_reason ? ("\n当前停因：" + b.halt_reason) : ""));
    }).catch(function (e) {
      btn.disabled = false;
      btn.textContent = old;
      window.alert("请求失败：" + e);
    });
  }

  function fmtDur(sec) {
    sec = Math.max(0, Math.round(num(sec, 0)));
    var d = Math.floor(sec / 86400), h = Math.floor((sec % 86400) / 3600);
    var m = Math.floor((sec % 3600) / 60), s = sec % 60;
    if (d > 0) return d + "天" + h + "小时";
    if (h > 0) return h + "小时" + m + "分";
    if (m > 0) return m + "分" + s + "秒";
    return s + "秒";
  }

  function staleSeconds() {
    var sn = S.snap || emptySnap();
    var a = num(sn.age_ms, 0) / 1000;
    var b = S.staleSince ? (Date.now() - S.staleSince) / 1000 : 0;
    return Math.max(0, Math.round(Math.max(a, b)));
  }

  function recHay(r) {
    if (r._hay) return r._hay;
    var parts = [r.kind, r.client_id, r.reason, r.text];
    var p = r.payload || {}, k;
    for (k in p) {
      if (!Object.prototype.hasOwnProperty.call(p, k)) continue;
      var v = p[k];
      if (v === null || v === undefined || typeof v === "object") continue;
      parts.push(k + "=" + v);
      if (typeof v === "number") parts.push(String(v));
    }
    r._hay = parts.join(" ").toLowerCase();
    return r._hay;
  }

  function refreshLatest() {
    if (!latestEl) return;
    var r = evNewest(0);
    var t = latestEl.getElementsByClassName("t")[0];
    var k = latestEl.getElementsByClassName("k")[0];
    var x = latestEl.getElementsByClassName("x")[0];
    if (!r) {
      latestEl.className = "";
      setText(t, "--");
      setText(k, "--");
      setText(x, S.disabled ? "账户模块未启用（/ws/account 通着，但后端没有账户镜像）"
                            : (S.wsOk ? "已连接 /ws/account，暂无事件" : "等待 /ws/account 数据…"));
      return;
    }
    latestEl.className = r.gap ? "gap" : "";
    setText(t, fmtTs(r.ts));
    setText(k, r.gap ? r.kind : (r.kind || "?"));
    setText(x, r.text === "" ? "(服务端未提供 text 字段，payload=" + JSON.stringify(r.payload || {}) + ")" : r.text);
  }

  function visibleRecs(limit) {
    var q = (searchEl && searchEl.value ? searchEl.value : "").trim().toLowerCase();
    var out = [], i, r;
    for (i = 0; i < evN; i++) {
      r = evNewest(i);
      if (!r) continue;
      if (q && recHay(r).indexOf(q) < 0) continue;
      /* 请求谱图例点选后只看该 kind（再点取消） */
      if (specFilter && r.kind !== specFilter) continue;
      out.push(r);
      if (out.length >= limit) break;
    }
    out.reverse();                       /* 旧 → 新，最新在底部（跟随滚动最自然） */
    return out;
  }

  function renderTable() {
    if (!S.bandOpen || !listEl) return;
    var el = listEl;
    var atBottom = (el.scrollHeight - el.scrollTop - el.clientHeight) < 48;
    var rows = visibleRecs(ROW_CAP);
    var q = (searchEl && searchEl.value ? searchEl.value.trim() : "");
    var total = 0, i;
    if (q) {
      for (i = 0; i < evN; i++) if (recHay(evNewest(i)).indexOf(q.toLowerCase()) >= 0) total++;
    } else {
      total = evN;
    }
    setText(countEl, total + " 条" + (total > rows.length ? "（显示最近 " + rows.length + "）" : ""));

    var frag = document.createDocumentFragment();
    if (!rows.length) {
      var empty = document.createElement("div");
      empty.className = "ev-empty";
      empty.textContent = q ? ("没有匹配「" + q + "」的事件") : "还没有事件（等待 account_event）";
      frag.appendChild(empty);
    } else {
      for (i = 0; i < rows.length; i++) frag.appendChild(buildRow(rows[i]));
    }
    while (el.firstChild) el.removeChild(el.firstChild);
    el.appendChild(frag);
    if (atBottom) el.scrollTop = el.scrollHeight;
  }

  function buildRow(r) {
    var row = document.createElement("div");
    row.className = "ev-row" + (r.gap ? " gap" : "") +
      (r.kind === "LOOP_HEARTBEAT" ? " heartbeat" : "") +
      ((GROUP[r.kind] === "stale") ? " stale" : "") +
      ((GROUP[r.kind] === "risk") ? " risk" : "");
    row._rec = r;
    var t = document.createElement("span"); t.className = "t"; t.textContent = fmtTs(r.ts);
    var k = document.createElement("span"); k.className = "k"; k.textContent = r.kind || "?";
    var s = document.createElement("span"); s.className = "s"; s.textContent = "#" + (r.seq || "-");
    var x = document.createElement("span"); x.className = "x";
    /* text 原样显示：textContent，不拼 HTML，不改写 */
    x.textContent = r.text === "" ? "(服务端未提供 text 字段)" : r.text;
    row.appendChild(t); row.appendChild(k); row.appendChild(s); row.appendChild(x);
    return row;
  }

  function setBandOpen(open) {
    S.bandOpen = !!open;
    if (!drawer) return;
    if (S.bandOpen) drawer.classList.add("open"); else drawer.classList.remove("open");
    if (S.bandOpen) renderTable(); else refreshLatest();
  }

  function showToast(msg) {
    if (!toastEl) return;
    setText(toastEl, msg);
    toastEl.classList.remove("acct-hide");
    if (toastTimer) clearTimeout(toastTimer);
    toastTimer = setTimeout(function () { toastEl.classList.add("acct-hide"); }, 1800);
  }

  function copyText(s) {
    s = String(s === undefined || s === null ? "" : s);
    var ok = function () { showToast("已复制：" + (s.length > 48 ? s.slice(0, 48) + "…" : s)); };
    if (navigator.clipboard && navigator.clipboard.writeText) {
      navigator.clipboard.writeText(s).then(ok, function () { fallbackCopy(s); ok(); });
    } else { fallbackCopy(s); ok(); }
  }
  function fallbackCopy(s) {
    try {
      var ta = document.createElement("textarea");
      ta.value = s;
      ta.style.position = "fixed";
      ta.style.left = "-9999px";
      document.body.appendChild(ta);
      ta.select();
      document.execCommand("copy");
      document.body.removeChild(ta);
    } catch (e) {}
  }

  /* ---- 挂单侧栏 ---- */
  function findOrder(id) {
    var orders = S.snap.orders || [], i;
    for (i = 0; i < orders.length; i++) {
      if (String(orders[i].client_id || orders[i].order_id) === String(id)) return orders[i];
    }
    return null;
  }
  function kv(label, value) {
    var d = document.createElement("div");
    d.className = "kv";
    var a = document.createElement("span"); a.textContent = label;
    var b = document.createElement("b"); b.textContent = value;
    d.appendChild(a); d.appendChild(b);
    return d;
  }
  function openSide(id) {
    if (!sideEl || !sideBody) return;
    S.sideOpen = true;
    sideEl.classList.remove("acct-hide");
    var o = findOrder(id);
    setText(sideTitle, "挂单 " + (id || "-"));
    while (sideBody.firstChild) sideBody.removeChild(sideBody.firstChild);

    if (!o) {
      var p0 = document.createElement("div");
      p0.className = "ev-empty";
      p0.textContent = "当前快照里已没有这张单（可能刚撤销/成交）。下面只列事件带里它的历史。";
      sideBody.appendChild(p0);
    } else {
      var origin = String(o.origin || "-");
      var manual = origin.toUpperCase() === "MANUAL";
      var notional = num(o.notional, 0) || Math.abs(num(o.qty, 0) * num(o.price, 0));
      sideBody.appendChild(kv("client_id", String(o.client_id || "-")));
      sideBody.appendChild(kv("归属 origin", origin + (manual ? "（人工单：外侧轨道 + 双环 + 虚线）" : "（我方单：内侧轨道 + 尾迹）")));
      sideBody.appendChild(kv("意图 purpose", String(o.purpose || "-")));
      sideBody.appendChild(kv("方向/类型", String(o.side || "-") + " / " + String(o.otype || "-")));
      sideBody.appendChild(kv("数量 qty", fx(o.qty, 6)));
      sideBody.appendChild(kv("价格 price", num(o.price, 0) > 0 ? fx(o.price, 2) : "-（市价/无价）"));
      sideBody.appendChild(kv("名义 notional", fx(notional, 2) + " U"));
      /* 契约里没有 margin 字段：有才显示，没有就不写一行 0.00（宁可少一行，不编一个数） */
      if (o.margin !== undefined && o.margin !== null) {
        sideBody.appendChild(kv("挂单保证金", fx(o.margin, 2) + " U"));
      }
      sideBody.appendChild(kv("状态 status", String(o.status || "-")));
      sideBody.appendChild(kv("reduce_only", o.reduce_only ? "是" : "否"));
      sideBody.appendChild(kv("thesis_id", String(o.thesis_id || "-")));

      var mark = 0, ps = S.snap.positions || [], i;
      for (i = 0; i < ps.length; i++) {
        var mk = num(ps[i].mark, 0);
        if (mk > 0) { mark = mk; break; }
      }
      var px = num(o.price, 0);
      if (px > 0 && mark > 0) {
        var dp = Math.abs(px - mark) / px * 100;
        sideBody.appendChild(kv("距成交", dp.toFixed(3) + "%（标记价 " + fx(mark) + "，满量程 " + REF_DIST_PCT + "%）"));
      } else {
        sideBody.appendChild(kv("距成交", "算不出（快照里没有可用标记价）"));
      }
    }

    var h5 = document.createElement("h5");
    h5.textContent = "事件带里的生命周期（环形缓冲，最多 2000 条）";
    sideBody.appendChild(h5);

    var found = 0, j, r;
    for (j = 0; j < evN; j++) {
      r = evNewest(j);
      if (!r || String(r.client_id) !== String(id)) continue;
      var line = document.createElement("div");
      line.className = "life";
      var lt = document.createElement("span"); lt.className = "t"; lt.textContent = fmtTs(r.ts);
      var lk = document.createElement("span"); lk.className = "k"; lk.textContent = r.kind;
      var lx = document.createElement("span"); lx.className = "x";
      lx.textContent = r.text === "" ? "(无 text)" : r.text;
      line.appendChild(lt); line.appendChild(lk); line.appendChild(lx);
      sideBody.appendChild(line);
      found++;
      if (found > 200) break;
    }
    if (!found) {
      var none = document.createElement("div");
      none.className = "ev-empty";
      none.textContent = "环形缓冲里没有这张单的事件（可能早于 2000 条窗口）";
      sideBody.appendChild(none);
    }
  }
  function closeSide() {
    S.sideOpen = false;
    if (sideEl) sideEl.classList.add("acct-hide");
  }

  function toggleEq(force) {
    S.eqOpen = (force === undefined) ? !S.eqOpen : !!force;
    if (!eqPanel) return;
    if (S.eqOpen) eqPanel.classList.remove("acct-hide"); else eqPanel.classList.add("acct-hide");
    /* 打开就把这一档的历史采样补进来 —— 否则 1h / 24h 两档永远是空的 */
    if (S.eqOpen) seedEquity(S.eqRange);
  }

  /* ============================================================ 10. 交互 */
  var downPos = null, downAt = 0, movedFar = false;

  function canvasPos(ev) {
    var r = cv.getBoundingClientRect();
    return { x: ev.clientX - r.left, y: ev.clientY - r.top };
  }

  function onDown(ev) {
    if (ev.button !== 0) return;
    var p = canvasPos(ev);
    downPos = p;
    downAt = Date.now();
    movedFar = false;
    S.dragging = true;
  }
  function onMove(ev) {
    var p = canvasPos(ev);
    /* ★ 光标位置每帧都要记：`stepSim` 用它冻结光标下的光条，
       否则光条跑得比鼠标快，「抓不住」永远治不好。 */
    S.mouse = { x: p.x, y: p.y };
    if (S.dragging && downPos) {
      var dx = p.x - downPos.x, dy = p.y - downPos.y;
      if (Math.abs(dx) > 3 || Math.abs(dy) > 3) movedFar = true;
      if (movedFar) {
        S.view.panX += dx;
        S.view.panY += dy;
        downPos = p;
        S.hover = null;
        if (cv) cv.style.cursor = "grabbing";
        return;
      }
    }
    /* 悬停命中：先看光点，再看光条 */
    var hitDot = hitTestDots(p.x, p.y);
    if (hitDot) {
      S.hover = null;
      if (cv) cv.style.cursor = "pointer";
      return;
    }
    var hitRib = hitTestRibs(p.x, p.y);
    if (hitRib) {
      S.hover = { rec: hitRib.rec, mx: p.x, my: p.y };
      if (cv) cv.style.cursor = "pointer";
    } else {
      S.hover = null;
      if (cv) cv.style.cursor = "grab";
    }
  }
  function onUp(ev) {
    var wasDragging = S.dragging;
    S.dragging = false;
    if (!wasDragging || !downPos) return;
    var quick = (Date.now() - downAt) < 320 && !movedFar;
    var p = canvasPos(ev);
    S.view.panX = clamp(S.view.panX, -W * 1.6, W * 1.6);
    S.view.panY = clamp(S.view.panY, -LAY.playH * 1.2, LAY.playH * 1.2);
    if (quick) {
      var posHit = hitTestPos(p.x, p.y);
      if (posHit) { openPosition(posHit.pos); return; }
      var dot = hitTestDots(p.x, p.y);
      if (dot) { openSide(dot.id); return; }
      var dx = p.x - LAY.cx, dy = p.y - LAY.cy;
      if (Math.sqrt(dx * dx + dy * dy) < LAY.coreR * 1.35) { toggleEq(); return; }
      if (S.eqOpen) toggleEq(false);
    }
  }


  function hitTestPos(x, y) {
    var i, d, dx, dy;
    if (!HIT.pos) return null;
    for (i = 0; i < HIT.pos.length; i++) {
      d = HIT.pos[i];
      dx = d.x - x; dy = d.y - y;
      if (dx * dx + dy * dy < 14 * 14) return d;
    }
    return null;
  }

  /* 点持仓体 → 侧栏：持仓事实 + 保护它的挂单。
     ★ 没有 mark 时显示「无行情」，不拿 entry 冒充（算不出来就不画）。 */
  function openPosition(pos) {
    if (!pos || !sideEl || !sideBody) return;
    var cov = protectCoverage();
    var po = protectOrders();
    var rows = [
      ["品种", String(pos.symbol || "-")],
      ["方向", String(pos.side || "-")],
      ["数量", fx(num(pos.qty, 0), 6)],
      ["开仓均价", num(pos.entry, 0) ? fx(num(pos.entry, 0)) : "无行情"],
      ["标记价", num(pos.mark, 0) ? fx(num(pos.mark, 0)) : "无行情"],
      ["未实现盈亏", num(pos.mark, 0) ? fs(num(pos.upnl, 0)) + " U" : "无行情"],
      ["强平价", num(pos.liq_price, 0) ? fx(num(pos.liq_price, 0)) : "无"],
      ["杠杆", num(pos.leverage, 0) ? fx(num(pos.leverage, 0), 0) + "x" : "-"],
      ["保护", cov.frac <= 0 ? "⚠ 无保护"
        : (Math.round(cov.frac * 100) + "%（" + protectName(po[0]) + "）")]
    ];
    if (sideTitle) sideTitle.textContent = "持仓 " + String(pos.symbol || "");
    sideBody.textContent = "";
    rows.forEach(function (r) {
      sideBody.appendChild(kv(r[0], r[1]));
    });
    if (po.length) {
      var hd = document.createElement("div");
      hd.className = "side-sec";
      hd.textContent = "保护性挂单";
      sideBody.appendChild(hd);
      po.forEach(function (o) {
        sideBody.appendChild(kv(
          String(o.client_id || "-").slice(0, 24),
          String(o.side || "") + " " + fx(num(o.qty, 0), 6) +
          " @ " + fx(num(o.price, 0))));
      });
    }
    sideEl.classList.remove("acct-hide");
    S.sideOpen = true;
  }

  function hitTestDots(x, y) {
    var best = null, bestD = 11 * 11, i;
    for (i = 0; i < HIT.dots.length; i++) {
      var d = HIT.dots[i];
      var dx = d.x - x, dy = d.y - y, dd = dx * dx + dy * dy;
      if (dd < bestD) { bestD = dd; best = d; }
    }
    return best;
  }
  function hitTestRibs(x, y) {
    var i, r;
    /* ★ 命中带放宽（2026-12-04 用户原话：「每个账户事件停下来的区域太小了」）。
       原来只有 y ±4px —— 一条 2.1px 厚的光条，要求鼠标精确压在 8px 的带子里，
       手一抖就滑出去了。现在 ±9px，并且左右各留 6px 余量，
       让"去抓那条线"这件事变成一个能完成的手部动作，而不是打靶。 */
    var band = 9;
    for (i = HIT.ribs.length - 1; i >= 0; i--) {
      r = HIT.ribs[i];
      if (y >= r.y - band && y <= r.y + band &&
          x >= r.x - 6 && x <= r.x + r.w + 6) return r;
    }
    return null;
  }

  function onWheel(ev) {
    ev.preventDefault();
    var p = canvasPos(ev);
    var old = S.view.zoom;
    var z = clamp(old * (ev.deltaY < 0 ? 1.12 : 1 / 1.12), 0.35, 4);
    if (z === old) return;
    /* 以光标为锚点缩放：屏幕 = 核心中心 + 世界坐标×zoom，
       核心中心 = (W*0.42 + panX, playH*0.5 + panY)，反解出新的 pan 即可。 */
    var wx = (p.x - LAY.cx) / old, wy = (p.y - LAY.cy) / old;
    S.view.zoom = z;
    S.view.panX = (p.x - wx * z) - W * 0.42;
    S.view.panY = (p.y - wy * z) - LAY.playH * 0.5;
    S.view.panX = clamp(S.view.panX, -W * 1.6, W * 1.6);
    S.view.panY = clamp(S.view.panY, -LAY.playH * 1.2, LAY.playH * 1.2);
  }

  function onKey(ev) {
    var tag = (ev.target && ev.target.tagName) ? ev.target.tagName.toUpperCase() : "";
    var typing = (tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT");
    var k = ev.key || "";
    if (k === "Escape") {
      if (S.sideOpen) closeSide();
      else if (S.eqOpen) toggleEq(false);
      else if (S.bandOpen) setBandOpen(false);
      if (typing && searchEl) searchEl.blur();
      return;
    }
    if (typing) return;                       /* 搜索框里打字不要抢键 */
    if (k === " " || ev.code === "Space") {
      ev.preventDefault();
      S.frozen = !S.frozen;
      return;
    }
    var low = k.toLowerCase();
    if (low === "l") { setBandOpen(!S.bandOpen); return; }
    if (low === "f") {
      try {
        if (document.fullscreenElement) document.exitFullscreen();
        else if (ROOT && ROOT.requestFullscreen) ROOT.requestFullscreen();
      } catch (e) {}
      return;
    }
  }

  function bindDom() {
    if (cv) {
      cv.addEventListener("mousedown", onDown);
      window.addEventListener("mousemove", onMove);
      window.addEventListener("mouseup", onUp);
      cv.addEventListener("wheel", onWheel, { passive: false });
      cv.addEventListener("mouseleave", function () { S.hover = null; });
    }
    window.addEventListener("keydown", onKey);
    if (latestEl) latestEl.addEventListener("click", function () { setBandOpen(true); });
    if (searchEl) {
      searchEl.addEventListener("input", function () { renderTable(); });
      searchEl.addEventListener("keydown", function (e) {
        if (e.key === "Escape") { searchEl.value = ""; renderTable(); searchEl.blur(); }
      });
    }
    if (listEl) {
      listEl.addEventListener("click", function (e) {
        var node = e.target;
        while (node && node !== listEl && !node._rec) node = node.parentNode;
        if (node && node._rec) {
          var r = node._rec;
          copyText(fmtTs(r.ts) + "  " + (r.kind || "") + "  " + (r.text || ""));
        }
      });
    }
    if (eqPanel) {
      var btns = eqPanel.querySelectorAll(".eqrange button");
      Array.prototype.forEach.call(btns, function (b) {
        b.addEventListener("click", function () {
          S.eqRange = num(b.getAttribute("data-range"), 60000);
          /* 换档就补这一档的历史（60s 已经有实时采样，补一次也无害） */
          seedEquity(S.eqRange);
          Array.prototype.forEach.call(btns, function (o) { o.className = ""; });
          b.className = "on";
          drawEqPanel(simNow);
        });
      });
      var eqClose = $("acct-eq-close");
      if (eqClose) eqClose.addEventListener("click", function () { toggleEq(false); });
    }
    var sideClose = $("acct-side-close");
    if (sideClose) sideClose.addEventListener("click", closeSide);
  }

  /* ============================================================ 11. 主循环 */
  function frame(t) {
    rafId = requestAnimationFrame(frame);
    var real = t || Date.now();
    if (!lastReal) lastReal = real;
    var dtReal = Math.max(0.0005, (real - lastReal) / 1000);
    lastReal = real;

    try {
      fpsTick(dtReal);
      layout();
      if (!S.frozen) {
        simNow = real;
        stepSim(Math.min(0.06, dtReal));
      }
      rollDensity(Math.floor(Date.now() / 1000));
      draw(simNow);
      drawEqPanel(simNow);
    } catch (e) {
      frameErr++;
      if (frameErr <= 3 && window.console) {
        console.error("[account] 渲染异常（画面继续跑，错误不吞）", e);
        showToast("渲染异常：" + (e && e.message ? e.message : e));
      }
    }

    if (real - lastHudPush > 200) { lastHudPush = real; refreshHud(); }
    /* 证据带重建有成本（几百行 DOM）：事件量大的时候把节流放宽，
       画面优先；「如实」靠的是不丢记录，不是每 120ms 重画一次。 */
    var bandWait = (S.bandOpen && evN > 400) ? 260 : 120;
    if (bandDirty && real - lastBandPush > bandWait) {
      bandDirty = false;
      lastBandPush = real;
      if (S.bandOpen) renderTable(); else refreshLatest();
    }
  }

  /* 性能降级（§7.4 第 3 条）：fps < 30 连续 3 次采样 → 关粒子噪声、减尾迹、粒子上限 800→300 */
  var fpsAcc = 0, fpsN = 0, fpsShow = 60, lowStreak = 0;
  function fpsTick(dt) {
    var f = 1 / dt;
    fpsAcc += f; fpsN++;
    if (fpsN >= 30) {
      fpsShow = Math.round(fpsAcc / fpsN);
      fpsAcc = 0; fpsN = 0;
      if (fpsShow < 30) lowStreak++; else lowStreak = 0;
      if (!S.degraded && lowStreak >= 3) {
        S.degraded = true;
        NOISE = [];
        var i;
        for (i = 0; i < SPARKS.length && SPARKS.length > 300; i++) SPARKS.shift();
        if (elDegrade) elDegrade.classList.remove("acct-hide");
        if (window.console) console.warn("[account] fps<30，已降级：关粒子噪声 / 尾迹减半 / 粒子上限 300");
      }
      if (elFps) setText(elFps, "fps " + fpsShow);
    }
    if (elParts) setText(elParts, "粒子 " + SPARKS.length);
  }

  /* ============================================================ 12. WebSocket */
  var ws = null, reconnectTimer = 0;

  function setConn(txt, ok) {
    S.conn = txt;
    S.wsOk = !!ok;
    hudDirty = true;
    bandDirty = true;      /* 收起状态下那一行也在讲「连没连上」，状态变了就要重画 */
  }

  /* 最多换 3 次凭证：一次正常 + 令牌轮换/会话刚建好时还有两次机会。
     超过就按裸地址连 —— 反复打鉴权端点只会让「连不上」变成「连不上且刷屏」。 */
  var WS_TOKEN_TRIES_MAX = 3;

  function connect() {
    if (reconnectTimer) { clearTimeout(reconnectTimer); reconnectTimer = 0; }
    /* 地址里没有令牌 = 很可能是**登录态**打开的页面。
       先用登录态换一次，再建连（见 0b 段）。 */
    if (!TOKEN && wsTokenTries < WS_TOKEN_TRIES_MAX && !wsTokenFetching) {
      wsTokenTries++;
      wsTokenFetching = true;
      fetchWsToken(function (tk) {
        wsTokenFetching = false;
        if (tk) {
          TOKEN = tk;
          try { localStorage.setItem("ai_token", tk); } catch (e) {}
          WS_URL = buildWsUrl(tk);
        }
        connect();
      });
      return;
    }
    wsOpened = false;                 /* 每次建连重置：onopen 才算真的通了 */
    try {
      ws = new WebSocket(WS_URL);
    } catch (e) {
      setConn("连接失败，重试中", false);
      scheduleReconnect();
      return;
    }
    setConn("连接中…", false);

    ws.onopen = function () {
      wsOpened = true;
      wsHealTries = 0;   /* 通了就清零，下次断了还能再自愈 */
      S.reconnect = 0;
      setConn("已连接", true);
      refreshHud();
    };
    ws.onmessage = function (ev) {
      var msg;
      try { msg = JSON.parse(ev.data); } catch (e) { return; }
      if (!msg || typeof msg !== "object") return;
      S.lastMsgAt = Date.now();
      if (msg.type === "account_hello") {
        /* 后端在 account 服务没起来时会推 {snapshot:{}, recent:[], disabled:true}：
           通道是通的，但没有账户视角。这件事要说出来，不能让画面empty得像在等数据。 */
        S.disabled = !!msg.disabled;
        if (msg.guard && typeof msg.guard === "object") S.guard = msg.guard;
        if (msg.gateway && typeof msg.gateway === "object") {
          var _srv0 = num(msg.gateway.conflicts, 0);
          if (_srv0 > S.conflictCount) S.conflictCount = _srv0;
        }
        applySnapshot(msg.snapshot);
        ingestRecent(msg.recent);
        setConn("已连接", true);
        hudDirty = true;      /* 首帧就把硬停横幅画出来，不等下一拍 */
      } else if (msg.type === "account_snapshot") {
        applySnapshot(msg.snapshot);
      } else if (msg.type === "account_event") {
        ingestEvent(msg.event, false);
      } else if (msg.type === "account_beat") {
        applyBeat(msg);
      } else {
        /* 不认识的类型别静默丢掉：计数并留在控制台 */
        S.unknownMsg++;
        if (window.console) console.warn("[account] 未识别的下行消息类型：" + msg.type);
      }
    };
    ws.onclose = function () {
      /* ★ 握手都没成功 = 十有八九是握手阶段就被拒（401）：手里的令牌是坏的。
         丢掉它，下一轮 connect() 会重新向 /api/ws-token 换一次。
         这条**不能**只在 TOKEN 为空时做 —— 坏令牌恰恰是"非空"的那种。 */
      if (!wsOpened && wsHealTries < WS_HEAL_MAX) {
        wsHealTries++;
        TOKEN = "";
        wsTokenTries = 0;
        try { localStorage.removeItem("ai_token"); } catch (e) {}
        WS_URL = buildWsUrl("");
      }
      var _hint = wsOpened ? "" :
        (wsHealTries >= WS_HEAL_MAX
         ? "（已自动更换凭证仍连不上：地址栏若有 ?token= 请删掉它）"
         : "（正在更换连接凭证…）");
      setConn(S.reconnect >= 2 ? ("断开，重连中…" + _hint) : "断开，重连中…", false);
      scheduleReconnect();
    };
    ws.onerror = function () {
      try { ws.close(); } catch (e) {}
    };
  }

  function scheduleReconnect() {
    if (reconnectTimer) return;
    S.reconnect++;
    var wait = Math.min(8000, 1000 * Math.pow(2, Math.min(3, S.reconnect - 1)));
    reconnectTimer = setTimeout(function () {
      reconnectTimer = 0;
      connect();
    }, wait);
  }

  /* ============================================================ 13. 启动 */
  function boot() {
    if (!cv || !ctx) return;
    initNoise();
    bindDom();
    refreshHud();
    refreshLatest();
    if (eqPanel) eqPanel.classList.add("acct-hide");
    connect();
    rafId = requestAnimationFrame(frame);
    window.addEventListener("resize", function () { /* layout() 每帧自适，无需处理 */ });
  }

  boot();
})();

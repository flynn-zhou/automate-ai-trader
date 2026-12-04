// 波动率面板脚本的**行为**检查（不是语法检查）。
//
// 为什么需要它：这个面板在生产上出过一次真实故障 ——
// /admin/ 页面把各面板的 <script> 内联在 body 里，而
// `<script src=".../echarts.min.js">` 出现在**更靠后**的位置（实测第 1011 行，
// 面板脚本在 843 行）。第一版写成「一上来没有 echarts 就报错」，
// 用户看到的是「图表库 echarts 未加载，无法绘制」，而它几毫秒后就到了。
//
// 本脚本用最小 DOM 桩把模板里那段脚本真跑一遍：
//   阶段一：还不给 echarts —— 不许出现「无法绘制」这种判决式文案
//   阶段二：给 echarts —— 必须建图，且数据点原样上屏（不许被聚合/改动）
//
// 用法：node tools/check_vol_panel.js
"use strict";

const fs = require("fs");
const path = require("path");
const vm = require("vm");

const ROOT = path.dirname(__dirname);
const TPL = path.join(ROOT, "ai_trader", "web", "templates", "_vol_curve.html");

function extractScript() {
  const html = fs.readFileSync(TPL, "utf8");
  // 先剥 Jinja 注释：注释里**故意**提到 <script src=...> 做解释，
  // 不剥会把注释文字当成 JS 抽出来（第一版就抓错了）。
  const body = html.replace(/\{#[\s\S]*?#\}/g, "");
  const blocks = [];
  const re = /<script>([\s\S]*?)<\/script>/g;
  let m;
  while ((m = re.exec(body)) !== null) { blocks.push(m[1]); }
  if (!blocks.length) { throw new Error("模板里没有内联脚本"); }
  return blocks[blocks.length - 1];
}

function run() {
  const js = extractScript();
  const els = {};
  const options = [];
  const mk = (id) => ({ id, textContent: "", style: {}, addEventListener() {} });

  const sandbox = {
    console,
    setTimeout,
    clearTimeout,
    Date,
    Promise,
    document: {
      getElementById(id) {
        if (!els[id]) { els[id] = mk(id); }
        return els[id];
      },
    },
    // 故意先不给 echarts，模拟真实页面
    window: { addEventListener() {} },
    fetch() {
      return Promise.resolve({
        ok: true,
        json: () => Promise.resolve({
          ok: true,
          win: 12, drop_low: 2, damp: 0.8,
          last_ts: 1796367300000,
          points: [
            { ts: 1796366700000, v: 0.724, raw: 1.10 },
            { ts: 1796367000000, v: 0.770, raw: 0.95 },
            { ts: 1796367300000, v: 0.762, raw: 1.20 },
          ],
        }),
      });
    },
  };
  sandbox.globalThis = sandbox;
  vm.createContext(sandbox);
  vm.runInContext(js, sandbox);

  const fails = [];
  const p = new Promise((resolve) => {
    setTimeout(() => {
      const before = els["vol-msg"] ? els["vol-msg"].textContent : "";
      if (/无法绘制/.test(before)) {
        fails.push("echarts 还没到就报「无法绘制」了（应显示等待中）：" + before);
      }

      sandbox.window.echarts = {
        init() {
          return { setOption(o) { options.push(o); }, clear() {}, resize() {} };
        },
      };

      setTimeout(() => {
        const msg = els["vol-msg"] ? els["vol-msg"].textContent : "";
        const lastTxt = els["vol-last"] ? els["vol-last"].textContent : "";
        if (options.length !== 1) {
          fails.push("echarts 到位后没有建图（setOption 次数=" + options.length + "）");
        } else {
          const ser = options[0].series && options[0].series[0];
          if (!ser || !ser.data || ser.data.length !== 3) {
            fails.push("数据点数量不对（应为 3 个 5m 点）");
          } else if (ser.data.join(",") !== "0.724,0.77,0.762") {
            fails.push("数据被改动了：" + ser.data.join(","));
          }
        }
        if (!/3 个点/.test(msg)) { fails.push("说明文字没更新：" + msg); }
        if (!/0\.762%/.test(lastTxt)) { fails.push("末根读数没显示：" + lastTxt); }
        resolve();
      }, 300);
    }, 250);
  });

  return p.then(() => fails);
}

run().then((fails) => {
  if (fails.length) {
    console.log("❌ 波动率面板检查未通过：");
    for (const f of fails) { console.log("   · " + f); }
    process.exit(1);
  }
  console.log("✅ 波动率面板：等 echarts 到位后建图，3 个 5m 点原样上屏");
}).catch((e) => {
  console.log("❌ 检查脚本自身出错：" + (e && e.message));
  process.exit(1);
});

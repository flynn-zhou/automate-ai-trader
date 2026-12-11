#!/bin/bash
# K 线演化增量补算 + 新鲜度闸。
#
# 为什么要有这个定时器：2026-11-10 ~ 11-16，kbar.db 静默停摆 6.5 天，
# 期间页面照常渲染、所有分析都在旧数据上跑，而没有任何告警。
# 根因是一个必崩的变量遮蔽 bug（已修，见 tests/test_ingest_kbar_cli.py），
# 但**没人盯着这一层**才是它能活 6 天的原因。这个 timer 就是那道盯梢。
#
# 节奏（2026-11-17 改）：
#   每 5 分钟 → 只跑 lines + facts（--until facts，增量、便宜）
#   每整点   → 再跑剩余的全量重算层（reactions/events/forward/shape/verify/
#              survival/dims）。这几层是全表重算，几分钟量级，不能每 5 分钟一遍。
#
# 为什么必须 5 分钟：用户定了「入场全部在 5m K」。演化层晚一小时就绪，
# 等于挂单晚一小时 —— 那不是慢，是策略失效。5m 收盘后几秒内就该能读到。
set -u
cd /home/cryptobot/ai-trader || exit 1
set -a; . /etc/ai-trader/env 2>/dev/null || true; set +a
export PYTHONIOENCODING=utf-8

LOG=logs/kbar_tick.log
HOUR_STAMP=logs/.kbar_full_hour
mkdir -p logs
echo "===== $(date '+%F %T') 开始 =====" >> "$LOG"

RC=0
fail() { echo "  $1 退出码 $2" >> "$LOG"; if [ "${2:-0}" -ne 0 ]; then RC=$2; fi; }

# ---- 轻量路径：lines + facts ------------------------------------------------
# ★ 5m 的 `--from-1m` 是**兜底**，不是主路径。别把它读成「必须走 1m 聚合」：
#   `_load_bars` 的分支顺序是 from_kbar_15m → native(>100 根) → from_1m → 原生，
#   所以 market.db 里只要有超过 100 根原生 5m（2026-11-09 起 config.INTERVALS_MS
#   才含 300000），**原生分支就赢**，`--from-1m` 根本不生效。
#   生产实测（2026-12-10）：原生 5m 8773 根 → 实际来源是原生 5m，
#   而 kbar_evolution 的 5m 与 market.db 原生 5m 逐根一致（0 处差异）。
#
#   保留这个 fallback 的原因只有一个：老库 / 刚部署时原生 5m 还没有，
#   没有它输入源就是空的 —— 2026-11-01 那次 5m 演化层停了 7 天、每小时任务
#   全部报成功，就是这么来的（空输入当时被当成功；现在空源 → 退出码 2）。
#
#   ★ 但这条路**不等价**：1m 库有空洞时拼出来的桶会缺子 K。
#     ingest 侧已经把这种桶挡住了（`_bucket_rows`：末桶丢弃、中间桶上报），
#     这里再补一句 —— 一旦真的降级，日志里会出现「⚠ 来源降级」那行，
#     请把它当成「今天 5m 的口径换了」，而不是一条可以忽略的提示。
FAST="--until facts"
for IV in 900000 300000; do
  if [ "$IV" = "300000" ]; then
    .venv/bin/python tools/ingest_kbar.py --interval-ms "$IV" --from-1m $FAST >> "$LOG" 2>&1
  else
    .venv/bin/python tools/ingest_kbar.py --interval-ms "$IV" $FAST >> "$LOG" 2>&1
  fi
  fail "$IV" $?
done

# ---- 整点：剩余的全量重算层 ------------------------------------------------
CUR_HOUR=$(date '+%Y-%m-%d %H')
LAST_HOUR=$(cat "$HOUR_STAMP" 2>/dev/null || echo "")
if [ "$CUR_HOUR" != "$LAST_HOUR" ]; then
  echo "  [整点全量] $CUR_HOUR 开始" >> "$LOG"
  for IV in 900000 300000; do
    if [ "$IV" = "300000" ]; then
      .venv/bin/python tools/ingest_kbar.py --interval-ms "$IV" --from-1m >> "$LOG" 2>&1
    else
      .venv/bin/python tools/ingest_kbar.py --interval-ms "$IV" >> "$LOG" 2>&1
    fi
    fail "$IV(full)" $?
  done
  echo "$CUR_HOUR" > "$HOUR_STAMP"
else
  echo "  [整点全量] 本小时已跑过（$CUR_HOUR），跳过" >> "$LOG"
fi

# ---- 新鲜度闸 --------------------------------------------------------------
# 落后超阈值 → 写 kbar_health.json、推飞书、写主日志、unit 变 failed
.venv/bin/python tools/kbar_freshness.py >> "$LOG" 2>&1
FR=$?
echo "  freshness 退出码 $FR" >> "$LOG"

# 日志留最近 2000 行，避免无限增长
if [ -f "$LOG" ]; then tail -2000 "$LOG" > "$LOG.tmp" && mv "$LOG.tmp" "$LOG"; fi

echo "===== $(date '+%F %T') 结束 rc=$RC/$FR =====" >> "$LOG"
if [ "$RC" -ne 0 ]; then exit "$RC"; fi
exit "$FR"

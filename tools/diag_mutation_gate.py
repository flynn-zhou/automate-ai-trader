# -*- coding: utf-8 -*-
"""变异测试门禁：证明「删掉这行，测试还能全绿」的地方不存在。

## 为什么必须做这一步

「测试全绿」本身**不证明测试有用**。本项目已经踩过一次并且写进了记忆：
反包形态用严格不等号判定实体包含，「今开 == 前收」这种最常见的形态永远
匹配不上，而测试全绿。变异测试是唯一能发现「这行代码/这条断言其实是空转」
的手段 —— 把实现故意改坏，看测试会不会红。

## 纪律（沿用本仓库 mut_* 的历史口径，每一条都有事故背书）

1. **rc=1 且看得到断言失败行（`E   ` 开头）才算抓住。**
   退出码非 0 本身不算证据 —— 桩的 `AttributeError`、`ImportError`
   都会让 pytest 返回 1，但那是测试自己崩了，不是它抓住了 bug。
2. **rc=2/3/4 无效**（收集失败/语法错误/内部错误）—— 测试根本没跑起来。
3. **每轮必须清 `__pycache__`**：本仓库踩过「源码写 A、字节码跑 B」，
   缓存陈旧时「变异存活」的结论是假的。
4. **变异必须打在关键的那一行**，不许打无关紧要的格式改动（那种存活是应该的）。

## 用法

    python tools/diag_mutation_gate.py                  # 跑默认目标
    python tools/diag_mutation_gate.py --target <测试文件>
    python tools/diag_mutation_gate.py -v               # 打印每个变异的输出尾
"""
from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

#: 一个变异 = (名字, 文件, 原文, 替换为, 说明)
#:
#: ★ 全部针对 2026-11-30 修掉的那批缺陷。每一条都是「删掉它测试仍然全绿」
#:   就会被判定为存活 —— 也就是那行代码其实没人守。
MUTATIONS = [
    (
        "凭证_风险超标也要撤_红线失效",
        "ai_trader/trading/cancel_warrant.py",
        "    if r > cap + RISK_EXCESS_TOLERANCE + 1e-9:\n",
        "    if False:\n",
        "把「风险超标禁止撤单换仓」的红线删掉 → 又变成"
        "「为了开一笔自己都说超标的单，去拆用户的多单」"
        "（2026-12-01 09:00 事故，亏 13.4U）",
        "tests/test_cancel_warrant.py",
    ),
    (
        "凭证_不差钱也撤_多余动作",
        "ai_trader/trading/cancel_warrant.py",
        '    if path != "leverage" and short <= 1e-9:\n',
        "    if False:\n",
        "「够用就不许动我的单」失效 → 不差钱也照样撤，"
        "而用户的原话正是「不差钱就不撤手工单」",
        "tests/test_cancel_warrant.py",
    ),
    (
        "凭证_降杠杆不许拿不差钱当借口",
        "ai_trader/trading/cancel_warrant.py",
        '    if path != "leverage" and short <= 1e-9:\n',
        "    if short <= 1e-9:\n",
        "降杠杆路径又被「不差钱」拦住 → 空仓时无法降杠杆，"
        "真实交易被丢弃（2026-12-05 08:45 计划 "
        "15m反包K|down|1796430600000 就是这么没的）",
        "tests/test_cancel_warrant.py",
    ),
    (
        "凭证_保证金闸不校验_直接撤",
        "ai_trader/trading/engine.py",
        '        if warrant is None or not getattr(warrant, "granted", False):\n'
        '            logger.warning(\n'
        '                "[挂单] %s 没有撤单凭证，拒绝撤任何外来挂单（need=%.2fU）",\n'
        '                tid, float(need or 0.0))\n'
        "            return 0, 0, 0\n",
        "",
        "保证金闸这条路不校验凭证 → 撤单回到「没有任何凭什么」的状态",
        "tests/test_cancel_warrant.py",
    ),
    (
        "凭证_降杠杆不校验_红线的后门",
        "ai_trader/trading/engine.py",
        '        if warrant is None or not getattr(warrant, "granted", False):\n'
        '            logger.warning(\n'
        '                "[挂单] %s 没有撤单凭证，拒绝为降杠杆撤任何挂单", tid)\n'
        "            return 0\n",
        "",
        "降杠杆这条路不校验凭证 → 红线形同虚设，"
        "而 09:00 撤掉的第二张单正是从这条路走的",
        "tests/test_cancel_warrant.py",
    ),
    (
        "凭证_撤单不推送_静默销毁",
        "ai_trader/trading/engine.py",
        '            self._push("【撤单】为开仓撤掉了你的人工挂单",\n',
        '            self._push("【撤单】为开仓撤掉了你的人工挂单",  # noqa\n'
        '                       ) if False else None and (\n',
        "撤了用户的人工单却不推送 → 09:00 那次用户 8 小时后才发现",
        "tests/test_cancel_warrant.py",
    ),
    (
        "账户_时间戳倒退不判旧_缓存回放抓不到",
        "ai_trader/account/mirror.py",
        "    if l > 0 and n < l:\n        return False, \"data_old\"\n",
        "    if False:\n        return False, \"data_old\"\n",
        "形态 3「HTTP 200 但数据是旧的」失去唯一可靠的判据 —— "
        "而这正是最隐蔽的一类失效（只看 HTTP 码永远是 200）",
        "tests/test_account_mirror.py",
    ),
    (
        "账户_强制陈旧不粘住_崩溃告警闪一下就消失",
        "ai_trader/account/mirror.py",
        "        if self._forced_reason:\n",
        "        if False:\n",
        "守卫喊的「强制陈旧」被下一次 snapshot 重新算回正常 → "
        "「轮询崩了」这条 CRITICAL 只活一瞬间，人根本看不到",
        "tests/test_account_mirror.py",
    ),
    (
        "账户_推流算作同步成功_轮询死了也看不出来",
        "ai_trader/account/mirror.py",
        "    def note_stream_event(self) -> None:\n"
        "        self.stream_events_total += 1\n"
        "        self.touch_stream()\n",
        "    def note_stream_event(self) -> None:\n"
        "        self.stream_events_total += 1\n"
        "        self.note_poll_ok()\n",
        "推流成功被当成「同步成功」→ 轮询静默死掉后账户看起来仍然新鲜，"
        "形态 1/2 永远抓不到，整个守卫设计归零",
        "tests/test_account_guard.py",
    ),
    (
        "账户_拉不到挂单就清空视图",
        "ai_trader/account/poller.py",
        "        ods = (data or {}).get(\"orders\")\n"
        "        if ods is not None:\n"
        "            self.mirror.apply_orders(ods)\n",
        "        ods = (data or {}).get(\"orders\")\n"
        "        if True:\n"
        "            self.mirror.apply_orders(ods)\n",
        "一次拉取失败被当成「账户上没有挂单」——"
        "「读不到 ≠ 没有」的又一次翻版",
        "tests/test_account_guard.py",
    ),
    (
        "账户_状态过期仍开新仓",
        "ai_trader/trading/engine.py",
        "            if snap.get(\"stale\"):\n",
        "            if False:\n",
        "拿旧账户视图开新风险 —— 明知故犯；"
        "stale 时拒开仓、放行平仓的不对称策略正是第 2 期的全部意义",
        "tests/test_account_decision.py",
    ),
    (
        "账户_循环静默不报_守卫死了没人知道",
        "ai_trader/trading/engine.py",
        "        if silent <= POLICY_LOOP_SILENT_MS:\n",
        "        if True:\n",
        "watchdog 自己死了却没人报 → 兜底和守兜底的一起静默，"
        "系统拿着越来越旧的视图继续决策",
        "tests/test_account_decision.py",
    ),
    (
        "账户_静默检查改成协程_调用点漏掉await",
        "ai_trader/trading/engine.py",
        "    def _watch_account_loop(self) -> None:\n",
        "    async def _watch_account_loop(self) -> None:\n",
        "2026-12-01 生产真实踩过：改成协程而调用处没 await，"
        "整段静默不执行，只留一条 RuntimeWarning；"
        "当次 5 个单测全绿是因为它们 `await` 了它 —— 假绿",
        "tests/test_account_decision.py",
    ),
    (
        "账户_静默检查从决策循环里被删掉",
        "ai_trader/trading/engine.py",
        "        self._watch_account_loop()\n",
        "        pass\n",
        "函数还在、还正确，但没人调用 —— "
        "watchdog 死了之后没有任何东西会知道",
        "tests/test_account_decision.py",
    ),
    (
        "归属_只认前缀不读账本",
        "ai_trader/account/provenance.py",
        "    if ledger_ids and cid in ledger_ids:\n",
        "    if False:\n",
        "第 3 期的全部主张：归属是**账本事实**而不是**起名习惯**。"
        "退回只看 `AI-` 前缀，09:00 那种「非我方被当成可丢弃」就会回来",
        "tests/test_account_mirror.py",
    ),
    (
        "网关_先下单后记账_崩在中间就什么都没有",
        "ai_trader/account/gateway.py",
        "        self._ledger(cid, provenance.SYSTEM, purpose, sym, side, order_type,\n"
        "                     float(qty or 0), price, stop_price, bool(reduce_only),\n"
        "                     status=\"SENDING\", thesis_id=tid)\n",
        "",
        "进程崩在 HTTP 请求中间时账本里一条痕迹都没有 ——"
        "而那张单**已经挂在交易所上了**，正是最需要知道它存在的时候。"
        "（2026-12-01 网关重构后这条变异的锚点变了：现在预写行带 thesis_id）",
        "tests/test_account_gateway_wiring.py",
    ),
    (
        "账户_轮询超时用巡检节拍算_每轮正常轮询都误报",
        "ai_trader/account/watchdog.py",
        "        timeout_ms = int(self._poll_interval * 1000 * P.POLL_TIMEOUT_MULTIPLE)\n",
        "        timeout_ms = int(self._interval * 1000 * P.POLL_TIMEOUT_MULTIPLE)\n",
        "2026-12-01 生产真实误报：10 秒巡检节拍被当成 45 秒轮询周期，"
        "阈值变 30 秒 → 每一轮正常轮询都判超时，警报一直刷，"
        "人很快学会无视它 —— 这是告警疲劳的起源",
        "tests/test_account_guard.py",
    ),
    (
        "账户_推流健康只看有没有事件_安静账户常年降级",
        "ai_trader/account/mirror.py",
        "        self._stream_ok = True\n\n    def note_stream_down(self) -> None:\n",
        "        self._stream_ok = False\n\n    def note_stream_down(self) -> None:\n",
        "2026-12-01 生产暴露：握手成功被当成「还没有事件所以不健康」，"
        "安静账户界面常年挂着「推流降级」——"
        "与 POLL_STALE 误报同一个错误：把「安静」当「坏了」",
        "tests/test_account_mirror.py",
    ),
    (
        "账户_推流断了不判降级_失联与正常看起来一样",
        "ai_trader/account/mirror.py",
        "    if not stream_ok and now_ms - int(stream_last_ts or 0) > P.STREAM_STALE_MS:\n",
        "    if False and now_ms - int(stream_last_ts or 0) > P.STREAM_STALE_MS:\n",
        "「推流抖了一下」和「账户真的失联」必须分开报："
        "降级时数据仍然新鲜（延迟从毫秒级退到 45 秒级），"
        "混成一个就没法分级处置",
        "tests/test_account_mirror.py",
    ),
    (
        "账户_推流连接成功却不标记健康",
        "ai_trader/account/stream.py",
        "                    self.mirror.note_stream_up()\n",
        "                    pass\n",
        "握手成功了却不告诉镜像 —— 安静账户永远是「降级」，"
        "推流真的断了也看不出来（两边同样是 False）",
        "tests/test_account_mirror.py",
    ),
    (
        "归属_成交归因不注入账本_退回只看前缀",
        "ai_trader/trading/engine.py",
        "        return classify_delta(fills, delta, is_ours=self._is_ours,\n"
        "                              since_ts=floor)\n",
        "        return classify_delta(fills, delta, since_ts=floor)\n",
        "对账硬停的归因退回「看名字」—— 网关给我们的单起了别的名字时，"
        "真漏账会被判成人工单而不硬停（敞口还在，没人知道）",
        "tests/test_account_single_source.py",
    ),
    (
        "归属_对账认领不注入账本_退回只看前缀",
        "ai_trader/trading/engine.py",
        "            own, foreign = split_own_orders(res.get(\"adopted\") or (),\n"
        "                                            AI_CLIENT_PREFIX,\n"
        "                                            is_ours=self._is_ours)\n",
        "            own, foreign = split_own_orders(res.get(\"adopted\") or (),\n"
        "                                            AI_CLIENT_PREFIX)\n",
        "补单认领退回只看前缀 —— 账本里有、名字不带 AI- 的我方单"
        "会被当成外来单「只统计不认领」，从此不参与生命周期管理",
        "tests/test_account_single_source.py",
    ),
    (
        "压制_只跳过挂单不丢弃整批",
        "ai_trader/trading/engine.py",
        '                        "[挂单] %s 丢弃本批剩余的 %d 个动作'
        '（它们都以该挂单存在为前提）",\n'
        '                        tid, len(res.actions) - len(placed) - 1)\n'
        '                    break\n',
        '                        "[挂单] %s 丢弃本批剩余的 %d 个动作'
        '（它们都以该挂单存在为前提）",\n'
        '                        tid, len(res.actions) - len(placed) - 1)\n'
        '                    continue\n',
        "被压制时只跳过 place_order、后面同批的成交/出场照跑 → "
        "拿一个不存在的仓位下单（11-24 那 15 条幽灵动作）。"
        "★ 这条变异在 2026-12-01 之前是**存活**的：那个测试当时靠"
        "「计划被作废」碰巧变绿，从没走到这段代码",
        "tests/test_position_split.py",
    ),
    (
        "挂单_穿过就作废_退回二值",
        "ai_trader/trading/engine.py",
        '                        if _rv["ok"]:',
        '                        if False:',
        "「入场价已被穿过」退回 2026-11-25 的二值判据 → 止损仍宽的正常单"
        "被一起扔掉，反包K 再次一条都成交不了（实测 4/5 计划被误杀）",
        "tests/test_pending_ownership.py",
    ),
    (
        "挂单_重定价不挪推进起点",
        "ai_trader/trading/engine.py",
        '                            _force_start = max(0, len(b15) - 1) '
        'if b15 else 0',
        '                            _force_start = None',
        "重定价后仍从计划那根回放 → 拿**现在的价**去安排过去的成交，"
        "是前视，回测里不会出现；这类错只体现在收益虚高，永不报错",
        "tests/test_pending_ownership.py",
    ),
    (
        "挂单_重定价不挪止盈",
        "ai_trader/trading/engine.py",
        '                                             target_price=float(_rv["new_target"]))',
        '                                             target_price=float(\n'
        '                                                 getattr(th, "target_price",\n'
        '                                                         0.0) or 0.0))',
        "重定价只改挂单价、止盈留在旧位置 → 止盈距离与策略定义的"
        "「0.6×振幅」脱钩，R 倍数静默漂移",
        "tests/test_pending_ownership.py",
    ),
    (
        # ★ REPRICE-1（2026-12-03）新增：重定价不许让止损宽到爆仓先触发。
        "挂单_重定价不管止损上限",
        "ai_trader/trading/engine.py",
        '    if float(max_stop_pct) > 0 and \\\n'
        '            out["stop_pct"] * 100.0 > float(max_stop_pct):',
        '    if False:',
        "重定价把止损留在原地而价格已经走远 → 风险距离 8.8 倍（实测 "
        "0.500%→4.569%），21 倍杠杆下爆仓会先于止损触发",
        "tests/test_reprice_rr_floor.py",
    ),
    (
        # ★ 2026-12-07（死锁）：有仓时必须永远保留这条闸。
        "无仓清零_连有仓也清",
        "ai_trader/trading/engine.py",
        "        if self.pos is not None or self.adopted_pos is not None:",
        "        if False:",
        "有仓时把「平仓连续失败」清零 → 止损打不出去的系统被解除禁开新仓，"
        "等于在保护已经失效时继续下注（这条闸存在的全部理由）",
        "tests/test_close_fail_streak_deadlock.py",
    ),
    (
        # ★ 2026-12-08（用户口径：突破才需要量、区间内反转不需要那么多量）：
        #   把分 tag 门槛整个跳过 → 反转又回到 3.0，等于用户这次的要求被静默废掉。
        "分tag量能门槛_反转被跳过",
        "ai_trader/trading/pending_plan.py",
        "            if vol_mult_by_tag and tag in vol_mult_by_tag:",
        "            if False:",
        "反转类 tag 回落到突破的 3.0 门槛 → 「温和反弹不出窗口」这个被用户"
        "指出的问题原样复活，而所有测试仍然全绿（因为默认路径本来就不传字典）",
        "tests/test_window_vol_by_tag.py",
    ),
    (
        # ★ 2026-12-08：反转门槛被设成「不要量」→ 净期望实测由 +0.066 转 -0.047。
        #   常数被随手改成 0.0 必须被抓出来。
        "分tag量能门槛_反转设成不要量",
        "ai_trader/trading/pending_plan.py",
        "WINDOW_VOL_MULT_BY_TAG = {TAG_BREAKOUT: WINDOW_VOL_MULT, TAG_REVERSAL: 1.5}",
        "WINDOW_VOL_MULT_BY_TAG = {TAG_BREAKOUT: WINDOW_VOL_MULT, TAG_REVERSAL: 0.0}",
        "「反转不需要量」被误解成无脑放行：实测净期望因此由正转负"
        "（-0.047R/笔），窗口与样本都会多出一批纯噪声",
        "tests/test_window_vol_by_tag.py",
    ),
    (
        # ★ 2026-12-08（T177）：break_support 接生产。摘掉调用 = 策略又变回
        #   「写好了但没人调」，而所有测试仍然全绿（这就是它沉默两周的原因）。
        "break_support_接线被摘掉",
        "ai_trader/trading/plan_source.py",
        "        plans.extend(self._break_support_plans(stats))",
        "        pass",
        "唯一一条「写好、测过、没上线」的策略再次静默消失：生产里永远看不到"
        "1h 跌破/突破回撤挂单的计划，而它本来就不受量能窗口闸约束，"
        "是低量行情里唯一可能出单的东西",
        "tests/test_break_support_wiring.py",
    ),
    (
        # ★ 2026-12-08：1h 量能字典的 SQL 别名撞上「最高价」列 h → 键变价格。
        "1h量能SQL别名撞列h",
        "ai_trader/trading/plan_source.py",
        '                "select (ts/3600000)*3600000 as hour_ms, sum(vol)"',
        '                "select (ts/3600000)*3600000 as h, sum(vol)"',
        "别名 h 与表里的最高价列同名：group by 到底绑别名还是绑列**取决于"
        "SQLite 版本**。绑到列时整段历史合成一桶、键变成价格 → 量能恒为 0"
        "→ 开仓窗口永远为空，且完全静默",
        "tests/test_break_support_runtime.py",
    ),
    (
        # ★ 2026-12-08（T178）：仓位系数没乘进风险预算 → 「减半仓位」被静默废掉，
        #   而所有测试仍然全绿（因为默认 1.0 路径逐字不变）。
        "分策略仓位系数_没乘进风险预算",
        "ai_trader/trading/engine.py",
        "            _risk_budget = capital * _risk_pct / 100.0 * _scale * _pos_mult",
        "            _risk_budget = capital * _risk_pct / 100.0 * _scale",
        "三引线/倒V 又回到满仓：用户「回测不好的减半」的裁决被静默撤销，"
        "而日志只会显示满仓手数，看不出系数没生效",
        "tests/test_position_mult.py",
    ),
    (
        # ★ 2026-12-08：把半仓塞进 risk_scale → tranches 被反推成 2 档，
        #   手数兜底静默从单笔口径切到多档口径。
        "分策略仓位系数_污染档数推导",
        "ai_trader/trading/engine.py",
        "    rs = _risk_scale_for(kind)",
        "    rs = _risk_scale_for(kind) * _position_mult_for(kind)",
        "「同一字段两个语义」：仓位系数污染档数 → 手数兜底口径静默切换"
        "（0.03 → 0.015），又少一半且不报错",
        "tests/test_position_mult.py",
    ),
    (
        # ★ 2026-12-08：样本模式量能表被误写成常态表 → 「放松闸攒样本」变成
        #   「什么都没发生」，而模式开关显示是开着的。
        "样本模式_量能表没放松",
        "ai_trader/trading/pending_plan.py",
        "    return dict(SAMPLE_VOL_MULT_BY_TAG if on else WINDOW_VOL_MULT_BY_TAG)",
        "    return dict(WINDOW_VOL_MULT_BY_TAG)",
        "样本模式打开了但量能门槛没变松：用户以为在攒样本，实际一笔都没多开，"
        "而开关、日志、配置页全都显示「已开启」",
        "tests/test_sample_mode.py",
    ),
    (
        # ★ 2026-12-08：预算打穿后只在内存里关、不写回库 → 重启即复活，
        #   等于「带预算上限」这个承诺不成立。
        "样本模式_预算打穿不写回库",
        "ai_trader/trading/engine.py",
        "            st.set_sample_mode(False)",
        "            pass",
        "预算打穿只写内存 → 重启一次模式复活、预算重新可用："
        "所谓的「硬上限」变成可以靠重启无限续杯",
        "tests/test_sample_mode.py",
    ),
    (
        # ★ 2026-12-07（死锁）：-2022 说明仓位已不存在，不许计入平仓失败。
        "平仓_2022算作失败",
        "ai_trader/trading/engine.py",
        "            if _is_reduce_only_rejected(e):\n"
        "                if await self._reconcile_after_reduce_only(\u0022平仓\u0022, e):",
        "            if False:",
        "-2022 被当成平仓失败累计，而它恰恰说明仓位已经不存在 → 连续 5 次后"
        "计数永久卡住，禁止开新仓；而没仓就永远不会平仓成功，计数永远清不掉"
        "（生产 2026-12-07 因此停发两小时，17:00/17:15 两单被挡）",
        "tests/test_close_fail_streak_deadlock.py",
    ),
    (
        # ★ 2026-12-07（RR 地板）：结构止损很宽、结构目标取不到时，
        #   目标只剩 6×vol5_med，于是 R:R 掉到 1 以下。
        "定价_盈亏比地板失效",
        "ai_trader/trading/pending_plan.py",
        "        if _floor > 0 and target_dist < _floor:",
        "        if False:",
        "生产 trade 106：R=222.08（15m 结构位）/ 目标=148.32（6×vol5_med 24.72）"
        " → R:R=0.67，赢一次赚 148、输一次亏 222，几何上就亏；"
        "而下游只检查「止损和止盈都在」就放行，不报错、不告警",
        "tests/test_min_rr_floor.py",
    ),
    (
        # ★ REPRICE-1 新增：重定价不许把盈亏比从 2.0 弄成 0.228。
        "挂单_重定价不管盈亏比",
        "ai_trader/trading/engine.py",
        '    if out["rr_after"] < float(min_rr) and out["rr_after"] < out["rr_before"]:',
        '    if False:',
        "止盈距离保住了但风险距离涨了 8.8 倍 → 盈亏比 2.000→0.228，"
        "等于用更大的风险博更小的赔率，而这笔单仍会被挂出去",
        "tests/test_reprice_rr_floor.py",
    ),
    (
        "名字_跨作用域借用",
        "ai_trader/trading/engine.py",
        '                _now_s = int(time.time() * 1000 // 1000)',
        '                _now_s = int(now_ms // 1000)',
        "把 2026-11-25 那个 `now_ms` 放回去（它属于隔壁函数）→ "
        "每道闸的拒绝原因统计在「有信号的轮次」静默全丢；"
        "这一条同时验证「未定义名门禁」真的会咬人",
        "tests/test_no_undefined_names.py",
    ),
    (
        "裁决C_清零_删除",
        "ai_trader/trading/engine.py",
        '        if stop > 0:\n            pos["stop"] = 0.0\n',
        '        if False:\n            pos["stop"] = 0.0\n',
        "`_sync_adopted_stop_order` 不再清零接管仓的系统侧止损 → "
        "重启恢复的旧 stop 会被重新采纳，裁决 C 静默失效",
        "tests/test_adopted_stop_order.py",
    ),
    (
        "桥接_不写user_stop",
        "ai_trader/trading/engine.py",
        '                    slot["user_stop"] = real\n',
        '                    pass\n',
        "止损桥接不再登记用户真实止损 → 1R 退回爆仓预算，止盈判定失真",
        "tests/test_adopted_stop_order.py",
    ),
    (
        "守卫_回撤止盈_门槛失效",
        "ai_trader/trading/position_guard.py",
        "        if peak_fav < float(activate_pts):\n            return False, \"\"\n",
        "        if False:\n            return False, \"\"\n",
        "轨迹止盈的 600 点启用门槛被绕过 → 又会抢在用户口径前面平仓",
        "tests/test_position_guard.py",
    ),
    (
        "哨兵_d_stop_不抛",
        "ai_trader/trading/position_guard.py",
        "        if not self.has_stop:\n            raise NoStopError(\n",
        "        if False:\n            raise NoStopError(\n",
        "无止损时 d_stop 不再抛异常 → 「没有止损」又被算成入场价，P1 会强平",
        "tests/test_no_stop_sentinel.py",
    ),
    (
        "哨兵_metrics_不降级",
        "ai_trader/trading/position_guard.py",
        "    if not pos.has_stop:\n        return {\n            \"price\": price,",
        "    if False:\n        return {\n            \"price\": price,",
        "_metrics 在无止损时不再降级 → 每个 tick 崩一次，止盈链整体失效",
        "tests/test_no_stop_sentinel.py",
    ),
    (
        "不变量_I1_失效",
        "ai_trader/trading/invariants.py",
        "    if stop <= 0:\n        return []\n    return [Violation(\n        \"I1\"",
        "    if stop <= 0:\n        return []\n    return [] and [Violation(\n        \"I1\"",
        "I1 不再报「系统侧止损被写回」→ 裁决 C 被推翻时无人知晓",
        "tests/test_invariant_incident_replay.py",
    ),
    (
        "下游_sanitize_失效",
        "ai_trader/trading/engine.py",
        "        d = _sanitize_nonfinite(d)\n",
        "        pass\n",
        "决策入库前不再洗非有限浮点 → inf 被 json.dumps 写成 Infinity，"
        "前端 JSON.parse 抛异常、看板白屏（服务端测试看不见）",
        "tests/test_no_stop_sentinel.py",
    ),
    (
        "启动_不打印口径",
        "ai_trader/trading/engine.py",
        '        logger.info("[引擎] %s", _POLICY.describe())\n',
        "        pass\n",
        "启动不再打出当前口径 → 「配置改了、行为没变」这类静默事后无法追查",
        "tests/test_policy_single_source.py",
    ),
    # ------------------------------------------------ INV-3 生产边界
    (
        "边界_不接线",
        "ai_trader/trading/engine.py",
        "            self.ex = _make_boundary_executor(executor, boundary, self)\n",
        "            self.ex = executor\n",
        "引擎不再把边界包到执行器上 → 边界成了只被测试调用、生产不用的死代码"
        "（这正是本项目「写好零调用」的老形状）",
        "tests/test_boundary_wiring.py",
    ),
    (
        "边界_平仓也被拦",
        "ai_trader/trading/boundary.py",
        '        if kw.get("reduce_only"):\n            return await self._inner.market_order(side, qty, **kw)\n',
        '        if False:\n            return await self._inner.market_order(side, qty, **kw)\n',
        "kill switch 连平仓也拦 → 停手时连仓都平不掉，保护本身变成最大风险",
        "tests/test_boundary_wiring.py",
    ),
    (
        "边界_影子不留痕",
        "ai_trader/trading/boundary.py",
        '        self._record(v, "place_order")\n',
        '        if not v.allowed:\n            self._record(v, "place_order")\n',
        "影子模式只在真拦时记录 → 影子期一条都观察不到，"
        "与「这一层根本没接」在日志上无法区分",
        "tests/test_boundary.py",
    ),
    (
        "边界_kill失效",
        "ai_trader/trading/boundary.py",
        "                if os.path.exists(path):\n",
        "                if False:\n",
        "kill switch 文件存在也不停手 → 唯一的进程外停手手段失效",
        "tests/test_boundary.py",
    ),
    (
        "边界_上限失效",
        "ai_trader/trading/boundary.py",
        "                if float(notional) > cap:\n",
        "                if False:\n",
        "名义金额上限不再生效 → 硬上限这条兜底形同虚设",
        "tests/test_boundary.py",
    ),
    # ------------------------- 生产口径（用户裁决 50× / 60%）
    (
        "边界_百分比亏损失效",
        "ai_trader/trading/boundary.py",
        "                if loss_pct >= cap:\n",
        "                if False:\n",
        "当日亏损 60% 的判据失效 → 用户 11-30 裁决里最要紧的那条不再生效",
        "tests/test_boundary_wiring.py",
    ),
    (
        "边界_基准未知静默",
        "ai_trader/trading/boundary.py",
        "                if day_start_equity is None or float(day_start_equity) <= 0:\n",
        "                if False:\n",
        "当日基准未知时不再产出 daily_basis_unknown → "
        "「亏损保护没在算」与「在算且没到线」在日志上无法区分（静默放行）",
        "tests/test_boundary.py",
    ),
    (
        "边界_名义不累加持仓",
        "ai_trader/trading/boundary.py",
        "            notional=held + this,\n",
        "            notional=this,\n",
        "名义上限只看本笔、不算已有敞口 → 已有 49× 时再加 6× 也能过 50×",
        "tests/test_boundary_wiring.py",
    ),
    (
        "边界_facts不接线",
        "ai_trader/trading/engine.py",
        "    return BoundaryExecutor(executor, boundary, log=_log, on_block=_on_block,\n"
        "                            facts=_facts)\n",
        "    return BoundaryExecutor(executor, boundary, log=_log, on_block=_on_block)\n",
        "引擎不再把账户事实交给边界 → 当日基准恒为「未知」，"
        "60% 亏损闸永远判不了（又一个「写好零调用」）",
        "tests/test_boundary_wiring.py",
    ),
    (
        "守卫_当日亏损不引用policy",
        "ai_trader/guard.py",
        "        self.daily_loss_halt_pct = MAX_DAILY_LOSS_PCT * 100.0\n",
        "        self.daily_loss_halt_pct = 50.0\n",
        "guard 又写死 50% → 同一个当日亏损口径又变成两份（50 软闸 / 60 硬闸），"
        "两边都不知道对方存在",
        "tests/test_guard.py",
    ),
    (
        "边界_基准未知短路后续判据",
        "ai_trader/trading/boundary.py",
        '                    unknown.append(\n'
        '                        "当日基准权益未知（%r），百分比亏损上限无法判定"\n'
        '                        % (day_start_equity,))\n',
        '                    return Verdict(True, DAILY_BASIS_UNKNOWN,\n'
        '                                   "当日基准权益未知（%r）"\n'
        '                                   % (day_start_equity,))\n',
        "「判不了」直接 return → 后面的名义金额上限整条不执行，"
        "69× 也报 daily_basis_unknown。这是本项目缺陷分类里的"
        "「优先级链早退」，我在这条判据的第一版里又造了一个",
        "tests/test_boundary.py",
    ),
    (
        "名义上限又写回死数字",
        "ai_trader/trading/policy.py",
        "MAX_NOTIONAL_MULTIPLE = RISK_PCT_ENGULF / ENGULF_MARGIN_FLOOR_PCT\n",
        "MAX_NOTIONAL_MULTIPLE = 50.0\n",
        "上限退回写死的 50× → 又一次与反包K 的仓位公式（59.4×）打架，"
        "实盘 4/5 条计划会被自己的保护闸拦掉。用户 12-01 的裁决是"
        "「改成跟反包K一致的倍数」，派生关系一旦断掉，这个数就重新"
        "变成没人验算的孤立数字",
        "tests/test_boundary_wiring.py",
    ),
    # ---------------- 2026-12-01 账户模块接入审查 ----------------
    (
        "装配_网关包原始执行器_把生产边界挤掉",
        "ai_trader/main.py",
        "                _before = engine.ex\n",
        "                _before = executor\n",
        "网关用**原始执行器**而不是 `engine.ex` 重新赋值 → 生产边界代理"
        "整个从链上消失：KILL 文件、名义额上限、当日亏损闸全部失效。"
        "而且只在 live + 账户服务起得来这一个组合下发生（测试默认纸面、"
        "account=None），所以单测永远绿。用户原话："
        "「系统要增删改查单子必须走账户模块」",
        "tests/test_account_gateway_wiring.py",
    ),
    (
        "装配_边界代理只读不写_属性落在代理上",
        "ai_trader/trading/boundary.py",
        "        target = object.__getattribute__(self, \"_inner\")\n"
        "        seen = set()\n",
        "        object.__setattr__(self, name, value)\n"
        "        return\n"
        "        target = object.__getattribute__(self, \"_inner\")\n"
        "        seen = set()\n",
        "代理套代理时属性只写在**代理对象**上 → 真实执行器收不到，"
        "而读的时候经 __getattr__ 又读得到：写一份、读穿全层，"
        "表现为「某个字段偶尔是旧的」，永远不报错",
        "tests/test_account_gateway_wiring.py",
    ),
    (
        "归属_服务少一个ledger_ids_切换静默失效",
        "ai_trader/account/service.py",
        "    def ledger_ids(self) -> Set[str]:\n",
        "    def _ledger_ids_renamed(self) -> Set[str]:\n",
        "`AccountService` 少一个 `ledger_ids` → `engine._is_ours()` 抛 "
        "AttributeError 被 except 吞掉 → ids=None → 退回 AI- 前缀。"
        "第 3 期的归属切换**从未生效**且一条日志都不打。"
        "单测绿是因为替身自己定义了这个方法（测试比生产多一个能力）",
        "tests/test_account_single_source.py",
    ),
    (
        "账本_成交不回写状态_单子永远NEW",
        "ai_trader/account/service.py",
        "            self._writeback_order_status(o, cid)\n",
        "            pass\n",
        "推流收到成交/撤单却不回写账本状态 → 账本里一张早就成交的单"
        "永远显示 NEW，回溯工具据此报出错误生命周期；"
        "而「账本说活、交易所说没了」会让一致性判定的双源确认永远差一边",
        "tests/test_account_gateway_wiring.py",
    ),
    (
        "账本_回写用upsert_抹掉订单参数",
        "ai_trader/account/store.py",
        "                \"UPDATE order_ledger SET status=?, updated_ts=?\"\n",
        "                \"UPDATE order_ledger SET status=?, updated_ts=?, qty=0, price=0\"\n",
        "状态回写顺手把 qty/price 也写掉 → 账本里的「这张单多大、什么价」"
        "被一次状态更新抹平。回写只该改状态",
        "tests/test_account_gateway_wiring.py",
    ),
    (
        "矛盾_重复下单不拦_同一条计划挂两张",
        "ai_trader/account/consistency.py",
        "        if confirmed:\n",
        "        if False:\n",
        "同一个 thesis 已有活单（且交易所确认）仍放行 → 同一条计划"
        "挂两张单，各占一份保证金、各自触发。用户原话："
        "「已经挂了一单，再审挂一单之类的」",
        "tests/test_account_consistency.py",
    ),
    (
        "矛盾_只有账本说活就拦_一次漂移永久不成交",
        "ai_trader/account/consistency.py",
        "    if cid and facts.ledger_confirmed_alive(cid) and cid in (facts.exchange_alive or set()):\n",
        "    if cid and facts.ledger_confirmed_alive(cid):\n",
        "★ 反过来错：把「只有账本说活」也当成重复证据 → 成交后账本没回写"
        "状态（漂移）会让策略**永远开不出仓**。用户接受方案时特别提醒："
        "「这里容易出 bug，导致下单不成交！」"
        "误拦的代价是策略失去成交，且没有任何告警能说清",
        "tests/test_account_consistency.py",
    ),
    (
        "矛盾_SENDING当重复证据_一次超时变永久不成交",
        "ai_trader/account/consistency.py",
        "ALIVE_CONFIRMED = frozenset({\"NEW\", \"PARTIALLY_FILLED\", \"SENT\"})\n",
        "ALIVE_CONFIRMED = frozenset({\"NEW\", \"PARTIALLY_FILLED\", \"SENT\", \"SENDING\"})\n",
        "把 SENDING（写好了账本但不知道交易所收没收到）当成重复证据 → "
        "一次网络超时后的重试被自己永久拦住。"
        "「一次抖动变成永久不成交」比多挂一张单糟得多",
        "tests/test_account_consistency.py",
    ),
    (
        "矛盾_视图陈旧照样开仓_陈旧当正常",
        "ai_trader/account/consistency.py",
        "    # ---- 4. 视图陈旧：**已知的坏状态**，增风险一律拦\n"
        "    if facts.stale:\n",
        "    # ---- 4. 视图陈旧：**已知的坏状态**，增风险一律拦\n"
        "    if False:\n",
        "账户视图陈旧（已知的坏状态）时仍然允许增加风险 → "
        "拿一份可能是几分钟前的持仓/挂单去开新仓，"
        "而开仓前所有保证金与单仓判定都基于陈旧事实",
        "tests/test_account_consistency.py",
    ),
    (
        "矛盾_陈旧时平仓也被拦_平不掉仓是无限风险",
        "ai_trader/account/consistency.py",
        "    if reduce_only or stop_price > 0:\n",
        "    if False:\n",
        "把减风险单也纳入一致性判定 → 视图陈旧时**平不掉仓**。"
        "平仓是无限风险，任何「为了安全而拦平仓」的设计都是反的；"
        "INV-3 的不对称必须硬到底",
        "tests/test_account_consistency.py",
    ),
    (
        "矛盾_撤人工单不校验凭证_红线后门",
        "ai_trader/account/consistency.py",
        "    if is_ours is False:\n",
        "    if False:\n",
        "网关层不校验「撤人工单必须带已授权凭证」→ 09:00 事故的"
        "红线只剩引擎里那两个调用点自律，第三个调用点会静默绕过"
        "（SPEC §5.7 要求网关层拦）",
        "tests/test_account_consistency.py",
    ),
    (
        "矛盾_撤单结论不区分_两种事实一句话",
        "ai_trader/account/gateway.py",
        "        if v.code == CN.NO_SUCH_ORDER:\n",
        "        if False:\n",
        "「本来就不在挂单簿」与「本次撤掉了」用同一句话 → "
        "系统对现实的认知错了，日志却说一切正常。"
        "用户点名的那种矛盾必须能被读出来",
        "tests/test_account_gateway_wiring.py",
    ),
    (
        "矛盾_判定器抛异常就拦_判据坏了不许停摆",
        "ai_trader/account/gateway.py",
        "        except Exception:\n"
        "            self.stats[\"judge_fail\"] = int(self.stats.get(\"judge_fail\", 0)) + 1\n",
        "        except Exception:\n"
        "            self.stats[\"judge_fail\"] = int(self.stats.get(\"judge_fail\", 0)) + 1\n"
        "            return CN.Verdict(CN.BAD_ARGS, CN.BLOCK, \"judge broke\")\n",
        "判定器自己抛异常时拒绝下单 → 一次判据 bug 就让整个系统停止成交，"
        "而且看起来像「交易所在拒单」。不对称 3：判据坏了必须放行"
        "（用户原话：「这里容易出 bug，导致下单不成交」）",
        "tests/test_account_gateway_wiring.py",
    ),
    (
        "启动_对账挂到web开关上_无人值守不对账",
        "ai_trader/main.py",
        "    if engine is not None and not feed_only:\n"
        "        try:\n"
        "            await engine.reconcile_live()\n",
        "    if engine is not None and not feed_only and with_web:\n"
        "        try:\n"
        "            await engine.reconcile_live()\n",
        "★ 第一版真实犯过：把启动对账移进了 `if with_web` 里 → "
        "`with_web=False` 启动（无人值守、没有界面可比对）时**再也不对账**。"
        "把一个不变量挂到无关条件上，读代码毫无违和感",
        "tests/test_live_startup_e2e.py",
    ),
    (
        "启动_改杠杆握原始执行器_绕过网关与边界",
        "ai_trader/main.py",
        "            await engine.ex.set_leverage(engine._plan_leverage())\n",
        "            await executor.set_leverage(engine._plan_leverage())\n",
        "改杠杆用**原始 executor** → 永远绕过订单网关（账本查不到这次变更）"
        "和生产边界（改杠杆同样改变风险），而引擎别处都走 self.ex。"
        "同一个东西两个变量名，只有一处会被包进去",
        "tests/test_wiring.py",
    ),
    (
        "矛盾_账本视图漏origin_把我方单当人工单",
        "ai_trader/account/store.py",
        "                \"SELECT client_id, status, thesis_id, side, reduce_only, origin\"\n",
        "                \"SELECT client_id, status, thesis_id, side, reduce_only, client_id\"\n",
        "账本视图不取 origin → 网关把我方单判成人工单 → "
        "**撤自己的单也被凭证闸拦死**：撤不掉就腾不出保证金、平不掉仓。"
        "这类误拦比漏拦更糟（自测当场抓到过）",
        "tests/test_account_gateway_wiring.py",
    ),
    (
        "漂移_每轮都报_正常手工单刷成告警",
        "ai_trader/account/service.py",
        "        if emit and (ghost or unknown) and changed:\n",
        "        if emit and (ghost or unknown):\n",
        "★ 上线后真实出现过：每轮轮询都发 LEDGER_DRIFT，而用户自己挂一张"
        "手工单就让 unknown 恒为 1 → 每 45 秒一条，一天 1900+ 条。"
        "「一个正常状态被报成告警」是本项目反复付代价的形状"
        "（POLL_STALE 误报、推流降级常年挂着同族）",
        "tests/test_account_gateway_wiring.py",
    ),
    (
        "漂移_恢复正常不清签名_下次出现永久静默",
        "ai_trader/account/service.py",
        "        if not ghost and not unknown:\n            self._drift_sig = None\n",
        "        if False:\n            self._drift_sig = None\n",
        "去重做过头：恢复正常后不清空签名 → 同一张单再出现时永久静默。"
        "「不再刷屏」不能变成「不再报告」",
        "tests/test_account_gateway_wiring.py",
    ),
    (
        "事件_本地事件ts默认0_落库变1970",
        "ai_trader/account/events.py",
        "    _ts = int(ts or 0) or int(_t.time() * 1000)\n",
        "    _ts = int(ts or 0)\n",
        "★ 上线后真实出现过：调用方漏传 ts 就落成 ts=0，界面证据带显示"
        "1970 年、时间轴对它毫无意义。一次漏传 = 一次静默的数据损坏，"
        "所以缺省语义必须是「现在」",
        "tests/test_account_mirror.py",
    ),
    (
        "人工平仓_硬停前不问来源",
        "ai_trader/trading/engine.py",
        "                _prov_s, _used_s = await self._classify_position_delta(delta)\n",
        "                _prov_s, _used_s = PROV_UNKNOWN, ()\n",
        "★ 用户裁决 A：硬停前必须先问来源。取消这一步 → 用户手工平仓又变成永久硬停"
        "（当天所有新开仓被挡死就是这个原因）",
        "tests/test_manual_close_no_halt.py",
    ),
    (
        "人工平仓_我方单也当人工平仓",
        "ai_trader/trading/engine.py",
        "                elif _prov_s == PROV_OURS:\n",
        "                elif False:\n",
        "安全阀：这笔减少里有我们自己的成交 = 我们漏了成交回报。把它当成用户"
        "手工平仓 → 把漏账洗白，从此没人知道敞口消失过",
        "tests/test_manual_close_no_halt.py",
    ),
    (
        "人工平仓_先吃系统仓再吃人工仓",
        "ai_trader/trading/engine.py",
        "        for _which in (\"adopted\", \"pos\"):\n",
        "        for _which in (\"pos\", \"adopted\"):\n",
        "归属顺序反了 → 用户的动作**悄悄改小系统仓**，策略之后的出场计算"
        "全建立在错的数量上",
        "tests/test_manual_close_no_halt.py",
    ),
    (
        "人工平仓_价未知时编一个价",
        "ai_trader/trading/engine.py",
        "        exit_px = (_wsum / _wq) if (_wq > 0 and _wsum > 0) else 0.0\n",
        "        exit_px = (_wsum / _wq) if (_wq > 0 and _wsum > 0) else 1.0\n",
        "成交流水没有价时编一个价 → 假盈亏看起来像真的，比不记更危险",
        "tests/test_manual_close_no_halt.py",
    ),
    (
        "人工平仓_量对不上也当人工平仓",
        "ai_trader/trading/engine.py",
        "        if left > 1e-9:\n",
        "        if False:\n",
        "槽里的量比差额还小 = 这笔减少另有来源，却当成人工平仓糊过去",
        "tests/test_manual_close_no_halt.py",
    ),
    (
        "纳管_把人工单登记成SYSTEM",
        "ai_trader/account/service.py",
        "                    origin=_ORIGIN_MANUAL,\n",
        "                    origin=provenance.SYSTEM,\n",
        "★ 用户的手工单被登记成 SYSTEM → 归属判据被污染，系统从此会以主人的"
        "身份去撤用户的单、改用户的止损",
        "tests/test_account_gateway_wiring.py",
    ),
    (
        "纳管_不登记只看一眼",
        "ai_trader/account/service.py",
        "            registered = self._register_manual_orders(unknown, f)\n",
        "            registered = []\n",
        "回到改造前：未留痕单只是被 +1 计数，账户视角里缺一张真实占着"
        "保证金的单（而它不会报错）",
        "tests/test_account_gateway_wiring.py",
    ),
    (
        "硬停横幅_读不到闸状态当成没事",
        "ai_trader/account/service.py",
        "        fn = getattr(self, \"guard_provider\", None)\n        if fn is None:\n            return {\"known\": False}\n",
        "        fn = getattr(self, \"guard_provider\", None)\n        if fn is None:\n            return {\"known\": True, \"halted_hard\": False}\n",
        "★ 读不到闸状态时返回 halted_hard=False，等于拿「我没有数据」冒充"
        "「系统没停」—— 用户会以为可以交易",
        "tests/test_account_halt_banner.py",
    ),
    (
        "硬停横幅_provider异常把整页打掉",
        "ai_trader/account/service.py",
        "        except Exception:                                   # noqa: BLE001\n            logger.debug(\"[账户] 读闸状态失败\", exc_info=True)\n            return {\"known\": False}\n",
        "        except Exception:                                   # noqa: BLE001\n            raise\n",
        "读闸状态失败不该把 /api/account/state 打成 500：那会让人连账户数字"
        "都看不到，比少一个横幅糟得多",
        "tests/test_account_halt_banner.py",
    ),
    (
        "硬停横幅_首帧不带",
        "ai_trader/ws_server.py",
        "                                \"guard\": acct.guard_status(),\n",
        "                                \"guard\": {\"known\": False},\n",
        "首帧就说已知 → 页面要等节拍才知道系统已硬停，而节拍只在队列空闲时才发",
        "tests/test_account_halt_banner.py",
    ),
    (
        "硬停横幅_解除后不撤掉",
        "ai_trader/web/static/account.js",
        "    if (msg.guard && typeof msg.guard === \"object\") S.guard = msg.guard;\n    hudDirty = true;",
        "    if (msg.guard && msg.guard.halted_hard) S.guard = msg.guard;\n    hudDirty = true;",
        "硬停解除后横幅一直挂着 → 人会以为系统还停着，不去看真实原因",
        "tests/test_account_halt_banner.py",
    ),
    (
        "硬停横幅_不接进账户页数据",
        "ai_trader/account/service.py",
        "                \"guard\": self.guard_status(),\n",
        "                \"guard\": {\"known\": False},\n",
        "/api/account/state 不带 guard → 页面拿不到闸状态，横幅永远不出现",
        "tests/test_account_halt_banner.py",
    ),
    (
        "硬停横幅_main不注入provider",
        "ai_trader/main.py",
        "                account.guard_provider = engine.guard.snapshot\n",
        "                pass\n",
        "★ 函数写好了但没人调（本仓库老账）：生产上 guard_status() 永远"
        "known=False，横幅永远不出现，而用户以为系统没停",
        "tests/test_account_halt_banner.py",
    ),
    # ------------------------------------------------------------------
    # 2026-12-01：挂单状态的四个判据（「每 10 分钟一条 ERROR」事故）
    # ------------------------------------------------------------------
    (
        "幽灵成交_只看持久化状态",
        "ai_trader/trading/engine.py",
        "        _has_belief = (str(row.get(\"state\") or \"\").upper() == \"FILLED\"\n"
        "                       or int(row.get(\"fill_bar_ts\") or 0) > 0)\n",
        "        _has_belief = (str(row.get(\"state\") or \"\").upper() == \"FILLED\")\n",
        "判据退回「只认 state == FILLED」→ 状态被 failed_place 改写成 "
        "EXPECTED 之后，这条预期永远进不了自愈通道，"
        "每轮把假成交重判一次（生产卡了 2 小时）",
        "tests/test_pending_ghost_fill_loop.py",
    ),
    (
        "幽灵成交_把真成交判成幽灵",
        "ai_trader/trading/engine.py",
        "                    and not float(row.get(\"filled_ts\") or 0)\n",
        "                    and True\n",
        "落过账的真实成交被当成幽灵清掉 → 11-29 B-3 修掉的方向性偏差"
        "（亏损单净R恒 0）又回来了",
        "tests/test_pending_ghost_fill_loop.py",
    ),
    (
        "落账_幂等闸失效",
        "ai_trader/trading/engine.py",
        "                and not int(prog.get(\"filled_ts\") or 0))\n",
        "                and True)\n",
        "★ 同一笔成交会被落账两次：状态被终态闸/failed_place 回滚后"
        "「刚跳变」又成立 → 本地 −0.04 / 交易所 −0.02 → 硬停挡住全天开仓"
        "（2026-12-01 10:12 事故的起点）",
        "tests/test_pending_ghost_fill_loop.py",
    ),
    (
        "落账_重定价撤单被当成终止",
        "ai_trader/trading/engine.py",
        "    _terminal = {\"EXPIRED\", \"CANCELLED\", \"CANCELED\",\n",
        "    _terminal = {\"EXPIRED\", \"CANCELLED\", \"CANCELED\", \"ARMED\",\n",
        "重定价（撤旧单→按新价重挂）被误判成终止 → 该重挂的单不挂了，"
        "策略静默停摆",
        "tests/test_pending_ghost_fill_loop.py",
    ),
    (
        "落账_无仓时不给信念交代",
        "ai_trader/trading/engine.py",
        "            _outcome, _why = await DecisionEngine._phantom_outcome(self, th.thesis_id)\n",
        "            _outcome, _why = (\"unknown\", \"跳过\")\n",
        "落不了账时不再问交易所 → 成交信念留在库里，下一轮拿它再判一次成交"
        "（死循环的另一半）",
        "tests/test_pending_ghost_fill_loop.py",
    ),
    (
        "成交锚点_推断当事实落库",
        "ai_trader/trading/engine.py",
        "        if (booked_now\n"
        "                or int(prog.get(\"filled_ts\") or 0) > 0\n",
        "        if (True\n"
        "                or int(prog.get(\"filled_ts\") or 0) > 0\n",
        "状态机推断出来的 fill_bar_ts 直接落库 → 每轮把假成交灌回状态机，"
        "就是那个每 10 分钟一条 ERROR 的死循环",
        "tests/test_pending_freeze_tail.py",
    ),    (
        "落账_读仓位失败也判幽灵",
        "ai_trader/trading/engine.py",
        "            if _read_failed:\n"
        "                return \"unknown\"\n",
        "            if False:\n"
        "                return \"unknown\"\n",
        "★ 读不到仓位 ≠ 没成交：判幽灵会清锚点并重挂，真成交被反手开仓"
        "（比少记一笔危险得多）",
        "tests/test_pending_ghost_fill_loop.py",
    ),
    (
        "跳过挂单_把终止撤单一起吞掉",
        "ai_trader/trading/engine.py",
        "                    except Exception:            # noqa: BLE001\n"
        "                        pass\n"
        "                    continue\n",
        "                    except Exception:            # noqa: BLE001\n"
        "                        pass\n"
        "                    break\n",
        "跳过注定要撤的 place_order 时用了 break → 同批那条 terminate "
        "cancel 也被跳过，这条预期永远终止不了，"
        "变成「每轮跳过、每轮不终止」的新死循环",
        "tests/test_pending_ghost_fill_loop.py",
    ),
    (
        "arming埋点_正常路径又变告警",
        "ai_trader/trading/engine.py",
        "                    logger.debug(\n"
        "                        \"[挂单] %s 粗粒度 arming：armed_bar_ts=%s \"\n",
        "                    logger.warning(\n"
        "                        \"[挂单] %s 粗粒度 arming：armed_bar_ts=%s \"\n",
        "★ 粗粒度 arming 每轮都成立（sub_ts 只属于子根分支），"
        "用 warning 记 → 硬停期间每 5 分钟刷一条，"
        "人学会无视真告警（生产实测 62 条噪声）",
        "tests/test_pending_freeze_tail.py",
    ),
    (
        "arming埋点_真危险没人喊",
        "ai_trader/trading/engine.py",
        '            if getattr(res, "freeze_anchor_missing", False):\n',
        "            if False:\n",
        "★ 两条时间戳锚点都缺、退回会漂的下标判据时不再报警 → "
        "状态机可能永久停在 ARMED 而出场闸全部不工作，"
        "且「冻结」与「没到条件」在日志里长得一模一样",
        "tests/test_pending_freeze_tail.py",
    ),
    # ---- 2026-12-02：成交归属窗口 + 账实不符硬停的人工解除 ----
    (
        "归属窗口_又只往前一分钟",
        "ai_trader/exchange/live.py",
        '        start_ms = min(f["ts"] for f in want) - _ORDER_LOOKBACK_MS\n',
        '        start_ms = min(f["ts"] for f in want) - 60000\n',
        "★ 早挂晚成的手工限价单不在窗口里 → orderId 查不到 → client_id=None "
        "→ classify_delta 判 unknown → 硬停，而 mismatch 永不自动解除。"
        "生产实证：07:37 差 0.035/49 笔 → 硬停；07:44 差 0.015/1 笔 → 只记事件",
        "tests/test_fill_attribution_window.py",
    ),
    (
        "归属查询_满页也不再往回翻",
        "ai_trader/exchange/live.py",
        '                if len(rows or []) < 1000 or not _min_t or _min_t <= cur_start:\n'
        '                    break\n',
        '                if True:\n'
        '                    break\n',
        "★ allOrders 一页 1000 条；单量超过一页时后面的单永远查不到 → "
        "同样落到 unknown 硬停。窗口改宽了但不翻页，等于只修了一半",
        "tests/test_fill_attribution_window.py",
    ),
    (
        "归属查询_查不到却留在空串",
        "ai_trader/exchange/live.py",
        '        for f in want:\n'
        '            if f.get("client_id") == "":\n'
        '                f["client_id"] = None\n',
        '        for f in want:\n'
        '            if f.get("client_id") == "" and False:\n'
        '                f["client_id"] = None\n',
        "★ 查不到就留在空串 → 空串的语义是「交易所明确说是手单」→ "
        "真漏账（我们发过单、回报丢了）不再硬停。方向正好反了的那一格",
        "tests/test_fill_attribution_window.py",
    ),
    (
        "逐笔兜底_只填第一笔",
        "ai_trader/exchange/live.py",
        '        for f in fills:\n'
        '            cid = got.get(str(f.get("order_id")))\n'
        '            if cid is not None:\n'
        '                f["client_id"] = cid\n',
        '        for f in fills[:1]:\n'
        '            cid = got.get(str(f.get("order_id")))\n'
        '            if cid is not None:\n'
        '                f["client_id"] = cid\n',
        "★ 一张单的多次部分成交共享 orderId；只填第一笔，"
        "同组其它成交流在空串上 → 被当成人工仓（方向反了）",
        "tests/test_fill_attribution_window.py",
    ),
    (
        "解除账实不符_顺手把基线推平",
        "ai_trader/guard.py",
        '            return False, (u"这条硬停是 kind=%r，不属于账实不符；"\n'
        '                           u"只能用 reset()（人工复盘后）" % (kind or "unknown"))\n'
        '        was = self.st.halt_reason\n'
        '        self.st.halted_hard = False\n',
        '            return False, (u"这条硬停是 kind=%r，不属于账实不符；"\n'
        '                           u"只能用 reset()（人工复盘后）" % (kind or "unknown"))\n'
        '        was = self.st.halt_reason\n'
        '        self.st.baseline_ts = int(time.time() * 1000)\n'
        '        self.st.halted_hard = False\n',
        "★ 用 reset() 的语义去解账实不符 → 历史峰值被抹成当前权益"
        "（生产那次是 124.65 → 110.80）。手工做 T 不该付这个代价",
        "tests/test_guard_release_mismatch.py",
    ),
    (
        "解除账实不符_不校验kind",
        "ai_trader/guard.py",
        '        if kind != "mismatch":\n',
        '        if False:\n',
        "★ 回撤硬停、止损失效硬停也能一键开闸 —— 第 122/123/127 轮做的闸"
        "重新变成装饰。真亏了钱必须人真复盘过",
        "tests/test_guard_release_mismatch.py",
    ),
    # ---- 2026-12-02：重启恢复必须合并同源多行（RESTART-1）----
    (
        "重启恢复_又只留一行",
        "ai_trader/trading/engine.py",
        '        self.adopted_pos = self._merge_open_rows(_adopt_rows, adopted=True)\n',
        '        self.adopted_pos = (self._merge_open_rows(_adopt_rows[:1],'
        ' adopted=True) if _adopt_rows else None)\n',
        "★ 生产事故原样：只留最新一行 → 本地账小于真实持仓 → 对账把少掉的"
        "当外来成交再接管一次 → 又写一行，而那一行描述的正是刚被丢掉的那笔量。"
        "0.05→0.065→0.08→0.115，每重启一次多记一份",
        "tests/test_restart_adopt_merge.py",
    ),
    (
        "重启恢复_合计口径写成最后一行的量",
        "ai_trader/trading/engine.py",
        '        total = sum(float(l["qty"]) for l in lots)\n'
        '        if total <= 0:\n'
        '            return None\n',
        '        total = float(lots[-1]["qty"])\n'
        '        if total <= 0:\n'
        '            return None\n',
        "★ lots 拼起来了但汇总仍按单行算 → 仓位量少记，"
        "多变的部分被当成外来成交再接管一次",
        "tests/test_restart_adopt_merge.py",
    ),
    (
        "重启恢复_入场价不按量加权",
        "ai_trader/trading/engine.py",
        '        entry = (sum(float(l["qty"]) * float(l["entry"]) for l in lots)\n'
        '                 / total)\n',
        '        entry = float(lots[0]["entry"])\n',
        "★ 均价退化成第一腿的价 → 盈亏与 R 全部按错成本算（BOOK-1 的 id=33："
        "盈亏算对了、entry 记错了，同一行内部自相矛盾）",
        "tests/test_restart_adopt_merge.py",
    ),
    (
        "重启恢复_多空两行被直接相加",
        "ai_trader/trading/engine.py",
        '        if len(sides) > 1:\n',
        '        if False:\n',
        "★ 方向相反的两行相加 = 凭空造出一个更大的仓；本地账只能有一个方向",
        "tests/test_restart_adopt_merge.py",
    ),
    (
        "重启恢复_读行数又退回五行",
        "ai_trader/trading/engine.py",
        '            _open_rows = self.db.open_trades(limit=_RESTORE_OPEN_LIMIT)\n',
        '            _open_rows = self.db.open_trades(limit=5)\n',
        "★ 一行 = 一个 lot，生产单日就攒到 4 行；读不全又是一次静默丢行",
        "tests/test_restart_adopt_merge.py",
    ),
    (
        "平仓_不按行id精确关账",
        "ai_trader/trading/engine.py",
        '                        "id": l.get("id"),\n',
        '                        "id": None,\n',
        "★ 退回 (entry_ts, side) 模糊匹配；而同一毫秒被接管的两笔成交 "
        "entry_ts 完全相同 → 第二腿的平仓数据盖到第一腿那行上，"
        "剩下那行还开着，下次重启又被接管",
        "tests/test_restart_adopt_merge.py",
    ),
    (
        "平仓_lot丢掉行id",
        "ai_trader/trading/engine.py",
        '                    if l.get("id"):\n'
        '                        _lot["id"] = int(l["id"])\n',
        '                    if False:\n'
        '                        _lot["id"] = int(l["id"])\n',
        "★ `_lots_of` 是 lot 的归一化入口，在这里丢 id 等于全链路都拿不到，"
        "精确关账静默失效",
        "tests/test_restart_adopt_merge.py",
    ),
    # ---- 2026-12-02：I3 的 1R 口径（RESTART-2）----
    (
        "I3_没有用户止损就判致命",
        "ai_trader/trading/invariants.py",
        '            out.append(Violation(\n'
        '                "I3", WARN,\n'
        '                "%s的 1R 无法确定（既没有用户止损，也没有爆仓预算）" % name,\n',
        '            out.append(Violation(\n'
        '                "I3", FATAL,\n'
        '                "%s的 1R 无法确定（既没有用户止损，也没有爆仓预算）" % name,\n',
        "★ 算不出来 ≠ 1R 坏了（那件事 I2 已经报过）。用查不出问题的判据"
        "喊致命，代价是每次重启刷一条，人很快学会无视这条闸",
        "tests/test_adopt_risk_1r.py",
    ),
    (
        "I3_用户止损已知时不兜底算",
        "ai_trader/trading/invariants.py",
        '        if not _finite_positive(risk) and user_stop > 0 and entry > 0:\n'
        '            risk = abs(entry - user_stop) * qty\n',
        '        if False:\n'
        '            risk = abs(entry - user_stop) * qty\n',
        "★ 刚重启、桥接还没跑时 1R 明明算得出来，却退化成「无法确定」",
        "tests/test_adopt_risk_1r.py",
    ),
    (
        "I3_与用户止损不符不再致命",
        "ai_trader/trading/invariants.py",
        '            if expect > 0 and abs(risk - expect) > max(1e-9, 0.02 * expect):\n',
        '            if False:\n',
        "★ 闸变哑：1R 被换成名义金额/爆仓预算时不再报警，"
        "按 R 的止盈静默死亡（11-30 那次 55 倍的偏差就是被这道闸抓到的）",
        "tests/test_adopt_risk_1r.py",
    ),
    (
        "I3_文案又写成差几倍",
        "ai_trader/trading/invariants.py",
        '                    "是它的 %.2f 倍（相差 %.1f%%）"\n',
        '                    "差 %.1f 倍"\n',
        "★ 把比值当倍数差印出来：3% 的偏差写成「差 1.0 倍」，"
        "会让人去查「谁换了口径」，真凶只是 entry 变了",
        "tests/test_adopt_risk_1r.py",
    ),
    (
        "桥接_止损没变就不刷新r_dist",
        "ai_trader/trading/engine.py",
        '                    entry_now = float(slot.get("entry") or 0.0)\n'
        '                    if entry_now > 0:\n'
        '                        slot["r_dist"] = abs(entry_now - real)\n'
        '                        slot["initial_risk"] = slot["r_dist"] * qty\n'
        '                    if abs(real - float(slot.get("user_stop") or 0.0)) < 1e-6:\n'
        '                        continue\n',
        '                    if abs(real - float(slot.get("user_stop") or 0.0)) < 1e-6:\n'
        '                        continue\n',
        "★ r_dist 是 (entry, 用户止损) 的派生值，不是常量；entry 一变就漂，"
        "于是 I3 每 5 分钟报一次「1R 与你的止损不符」（12-02 生产实测）",
        "tests/test_adopt_risk_1r.py",
    ),
    (
        "恢复接管仓_又派生系统止损",
        "ai_trader/trading/engine.py",
        '        if stop <= 0 and _is_adopted_row:\n',
        '        if False:\n',
        "★ 推一个止损出来只为了被 `_sync_adopted_stop_order` 原地清零，"
        "中间白打两条 CRITICAL「人工仓无止损价…」（生产每次重启 2 条，"
        "一行 lot 一条）。用 CRITICAL 描述裁决 C 的正常状态，"
        "这条日志就再也提示不了真正的缺失",
        "tests/test_restart_adopt_merge.py",
    ),
    (
        "恢复策略仓_不再兜底止损",
        "ai_trader/trading/engine.py",
        '        elif stop <= 0:\n'
        '            # 止损价绝不能是 0。0 的含义是"价格跌到 0 才止损"，\n',
        '        elif False:\n'
        '            # 止损价绝不能是 0。0 的含义是"价格跌到 0 才止损"，\n',
        "★ 改过头：策略仓缺止损是真缺失，0 的含义是「跌到 0 才止损」"
        "= 保护静默消失，仓位会一直挂到跌破 SMA 才出场",
        "tests/test_restart_adopt_merge.py",
    ),
    # ---- 2026-12-02：真账回合的身份与「同步必须权威」（ROUNDS-1）----
    (
        "回合key_把数量当成身份",
        "ai_trader/live_ledger.py",
        '    cur["round_key"] = "%s|%d|%s" % (\n'
        '        cur["symbol"], int(cur["entry_ts"] or 0), cur["side"])\n',
        '    cur["round_key"] = "%s|%d|%s|%.8f" % (\n'
        '        cur["symbol"], int(cur["entry_ts"] or 0), cur["side"], qty)\n',
        "★ qty 对未平仓回合是「当前累计数量」，每加一笔成交就变一次 → "
        "同一笔仓每次同步换一个 key，旧 key 变成永远 exit_ts=NULL 的僵尸行"
        "（生产 12-02：一笔 0.115 的多单留下 4 条假的「持仓中」）",
        "tests/test_live_ledger.py",
    ),
    (
        "回合key_撞车不加后缀",
        "ai_trader/live_ledger.py",
        '        if n > 1:\n'
        '            r["round_key"] = "%s#%d" % (k, n)\n',
        '        if False:\n'
        '            r["round_key"] = "%s#%d" % (k, n)\n',
        "★ 同一毫秒两个同向回合撞成同一个 key，第二个在 upsert 时把第一个"
        "静默覆盖 —— 少记一单，方向还是「让账看起来更少」",
        "tests/test_live_ledger.py",
    ),
    (
        "同步_不再退休旧行",
        "ai_trader/live_ledger.py",
        "    if fills:\n"
        "        oldest = min(int(f.get(\"ts\") or 0) for f in fills)\n",
        "    if False:\n"
        "        oldest = min(int(f.get(\"ts\") or 0) for f in fills)\n",
        "★ 只 upsert 不删除 → 「这次没算出来的行」永远留着，"
        "生产表里积了 37 条 exit_ts IS NULL（最早到 10-30）",
        "tests/test_live_ledger.py",
    ),
    (
        "同步_空成交也退休",
        "ai_trader/live_ledger.py",
        '    if fills:\n'
        '        oldest = min(int(f.get("ts") or 0) for f in fills)\n',
        '    if True:\n'
        '        oldest = min([int(f.get("ts") or 0) for f in fills] or [1])\n',
        "★ 空列表更像接口坏了而不是「从没交易过」；照删就是一次抖动"
        "抹掉整段账，而页面看起来只是「没数据」",
        "tests/test_live_ledger.py",
    ),
    (
        "同步_退休范围扩大到请求窗口",
        "ai_trader/live_ledger.py",
        '        oldest = min(int(f.get("ts") or 0) for f in fills)\n',
        '        oldest = int(now - days_back * 86400 * 1000)\n',
        "★ 交易所若只返回 7 天，按 30 天删会把 7~30 天的账整段抹掉",
        "tests/test_live_ledger.py",
    ),
    (
        "退休_忘记按同步戳区分新旧",
        "ai_trader/trade_db.py",
        '                        " AND entry_ts>=? AND synced_ts<?",\n',
        '                        " AND entry_ts>=? AND ?<?",\n',
        "★ 不按 synced_ts 区分就是「把本次刚写的行也当旧行删掉」，"
        "同步一次清空一次，页面永远空白",
        "tests/test_live_ledger.py",
    ),
    # ---- 2026-12-02：解释差额的成交必须晚于本地账最后一笔记账（ATTR-1）----
    (
        "归因_不看成交时间",
        "ai_trader/trading/engine.py",
        '        if _floor > 0:\n'
        '            try:\n'
        '                if int(f.get("ts") or 0) <= _floor:\n'
        '                    continue\n',
        '        if False:\n'
        '            try:\n'
        '                if int(f.get("ts") or 0) <= _floor:\n'
        '                    continue\n',
        "★ 生产 12-02：仓建于 06:37，却用前一天 22:41/23:07 的成交解释差额，"
        "同一笔还被用了两次；每「解释」成功一次就凭空多出一笔 lot —— "
        "这正是「本地账 0.080 vs 交易所 0.050」与「4 笔持仓中」的共同根",
        "tests/test_fill_explanation_window.py",
    ),
    (
        "归因_界写成了严格小于",
        "ai_trader/trading/engine.py",
        '                if int(f.get("ts") or 0) <= _floor:\n',
        '                if int(f.get("ts") or 0) < _floor:\n',
        "★ 边界上那一笔恰好是「本地账最后一笔记账」自己，它已经入过账了，"
        "再拿它解释一次就是重复记账",
        "tests/test_fill_explanation_window.py",
    ),
    (
        "归因_对账没把界传下去",
        "ai_trader/trading/engine.py",
        "        return classify_delta(fills, delta, is_ours=self._is_ours,\n"
        "                              since_ts=floor)\n",
        "        return classify_delta(fills, delta, is_ours=self._is_ours)\n",
        "★ 只改纯函数、不在生产调用点接线，修复就只在文档里成立"
        "（`is_ours` 那次已经吃过一次）",
        "tests/test_fill_explanation_window.py",
    ),
    (
        "归因界_取最小而不是最大",
        "ai_trader/trade_db.py",
        '                " UNION ALL SELECT MAX(ts) AS ts FROM fills" + where + ")",\n',
        '                " UNION ALL SELECT MIN(ts) AS ts FROM fills" + where + ")",\n',
        "★ 界取最小值会偏早 → 早于真实记账时刻 → 又放进本不该参与的旧成交",
        "tests/test_fill_explanation_window.py",
    ),
    (
        "归因界_不按品种过滤",
        "ai_trader/trade_db.py",
        '            if symbol:\n'
        '                where += " AND symbol=?"\n'
        '                sql_args.append(symbol)\n',
        '            if False:\n'
        '                where += " AND symbol=?"\n'
        '                sql_args.append(symbol)\n',
        "★ 别的品种的成交会把界抬高，把本品种的真成交挡在外面 → "
        "人工仓再也接管不了",
        "tests/test_fill_explanation_window.py",
    ),
    # ---- 2026-12-02：挂单游标改用绝对时间戳（CURSOR-1）----
    (
        "游标_读回来还用旧下标",
        "ai_trader/trading/engine.py",
        "            ni = bisect.bisect_right(arr_ts, last_done_ts)\n",
        "            ni = int(prog.get(\"next_index\") or 0)\n",
        "★ 生产 12-02：每轮落库 next_index=400（=缓冲长度），下一轮被判成"
        "哨兵泄漏清回 0 重扫，中间那几根从来没被走到（静默跳根）",
        "tests/test_pending_cursor_ts.py",
    ),
    (
        "游标_边界写成了bisect_left",
        "ai_trader/trading/engine.py",
        "            ni = bisect.bisect_right(arr_ts, last_done_ts)\n",
        "            ni = bisect.bisect_left(arr_ts, last_done_ts)\n",
        "★ 用 left 会把「已判过那根」再判一遍 —— 同一根出两次动作",
        "tests/test_pending_cursor_ts.py",
    ),
    (
        "游标_落库时取了下一根而不是已判过那根",
        "ai_trader/trading/engine.py",
        '            return int(getattr(b15[int(next_index) - 1], "ts", 0) or 0)\n',
        '            return int(getattr(b15[int(next_index)], "ts", 0) or 0)\n',
        "★ 差一就是跳过一根 —— 本模块开篇写着「跳过一根比重复一根危险得多」",
        "tests/test_pending_cursor_ts.py",
    ),
    (
        "游标_掉出缓冲时从0重放",
        "ai_trader/trading/engine.py",
        "                out[\"lost_ts\"] = last_done_ts\n"
        "                ni = nb\n",
        "                out[\"lost_ts\"] = last_done_ts\n"
        "                ni = 0\n",
        "★ 进程停机超过 4 天后中间那些 K 已经不在缓冲里，从 0 重放 = "
        "11-24 拿 4 天前的结论平今天的真实持仓",
        "tests/test_pending_cursor_ts.py",
    ),
    (
        "游标_判到末尾仍当哨兵自愈",
        "ai_trader/trading/engine.py",
        "            if ni == 0 and nb > 0:\n",
        "            if ni >= nb and nb > 0:\n",
        "★ 判到末尾本来是合法的「本轮没新 K」，当哨兵自愈就变成每 5 分钟"
        "一条 WARNING + 从计划那根重扫",
        "tests/test_pending_cursor_ts.py",
    ),
    (
        "游标_补列时瞎回填",
        "ai_trader/trading/pending_thesis_store.py",
        '                " ADD COLUMN next_bar_ts INTEGER NOT NULL DEFAULT 0")\n',
        '                " ADD COLUMN next_bar_ts INTEGER NOT NULL DEFAULT 0")\n'
        '            self._conn.execute(\n'
        '                "UPDATE pending_theses SET next_bar_ts=bar_ts")\n',
        "★ 拿当前 bar_ts 回填 = 把「已判过的」错算成「还没判到的」，"
        "也就是跳根；老行必须保持 0 由引擎按计划时间戳定位",
        "tests/test_pending_cursor_ts.py",
    ),
    (
        "游标_写库时没带时间戳",
        "ai_trader/trading/pending_thesis_store.py",
        '        vals += [row.get("state", "EXPECTED"), int(row.get("next_index", 0)),\n'
        '                 int(row.get("next_bar_ts") or 0),\n',
        '        vals += [row.get("state", "EXPECTED"), int(row.get("next_index", 0)),\n'
        '                 0,\n',
        "★ DO UPDATE 里「没传 = 写成 0」：少传这一格，游标就永远停在"
        "「不知道判到哪」，每轮从计划那根重扫",
        "tests/test_pending_cursor_ts.py",
    ),
    # ---- 2026-12-02：守卫线不许跟着数据可用性漂（GLINE-1）----
    (
        "守卫线_退回按数据降级",
        "ai_trader/trading/pending_plan.py",
        "    key = str(explicit_key or GUARD_LINE_KEY)\n",
        "    key = str(explicit_key or (T.FAST_LINE_KEY"
        " if book.at(T.FAST_LINE_KEY, int(close_ms)) is not None"
        " else GUARD_LINE_KEY))\n",
        "★ 这就是被修掉的那条降级链：本地 kbar.db 有 ema20@30m、生产没有，"
        "于是回测与生产用了不同的守卫线，ZERO 系列据此量出「三形态零期望」",
        "tests/test_wicks_rewrite.py",
    ),
    (
        "守卫线_忽略显式指定",
        "ai_trader/trading/pending_plan.py",
        "    key = str(explicit_key or GUARD_LINE_KEY)\n",
        "    key = str(GUARD_LINE_KEY)\n",
        "★ EMA 拒绝族必须用「被拒绝的那条线」；忽略它就等于所有族共用 ema20，"
        "拒绝原因里的 @line 标签也会撒谎",
        "tests/test_wicks_rewrite.py",
    ),
    (
        "守卫线_取不到静默退回默认线",
        "ai_trader/trading/pending_plan.py",
        "    pt = book.at(key, int(close_ms))\n"
        "    if pt is None:\n"
        "        return None, None\n",
        "    pt = book.at(key, int(close_ms))\n"
        "    if pt is None:\n"
        "        pt = book.at(GUARD_LINE_KEY, int(close_ms))\n"
        "    if pt is None:\n"
        "        return None, None\n",
        "★ 显式线取不到就退默认线 = 静默换判据，正是 2026-11-20 修掉的那个缺陷",
        "tests/test_wicks_rewrite.py",
    ),
    (
        "守卫线_默认线选成生产没有的那条",
        "ai_trader/trading/pending_plan.py",
        "GUARD_LINE_KEY: str = T.SLOW_LINE_KEY          # ema20@15m\n",
        "GUARD_LINE_KEY: str = T.FAST_LINE_KEY          # ema20@30m\n",
        "★ ema20@30m 在生产 kbar_line 里从来没写过 → 整道闸对每条候选都返回 "
        "no_fast_line → 生产永远出不了计划",
        "tests/test_wicks_rewrite.py",
    ),
    # ---------------------------------------------------------------- HORIZON-1
    (
        "超期_只按根数不按分钟",
        "ai_trader/trading/thesis.py",
        "    hz_min = int(getattr(thesis, \"horizon_min\", 0) or 0)\n"
        "    if hz_min > 0:\n"
        "        return ms >= hz_min * _MINUTE_MS, ms\n",
        "    hz_min = int(getattr(thesis, \"horizon_min\", 0) or 0)\n"
        "    if False:\n"
        "        return ms >= hz_min * _MINUTE_MS, ms\n",
        "★ 忽略分钟口径 = 退回「同一字段两种时长」（5m 路径 60 分钟 / 15m 路径 "
        "180 分钟），用户口径是 90 分钟，两条全错",
        "tests/test_pending_horizon.py",
    ),
    (
        "超期_分钟换算成秒",
        "ai_trader/trading/thesis.py",
        "        return ms >= hz_min * _MINUTE_MS, ms\n",
        "        return ms >= hz_min * 1000, ms\n",
        "★ 90 分钟当 90 秒 = 90 秒就撤单，所有挂单都活不到成交",
        "tests/test_pending_horizon.py",
    ),
    (
        "超期_老行永不超期",
        "ai_trader/trading/thesis.py",
        "    nb = int(getattr(thesis, \"horizon_bars\", 0) or 0)\n",
        "    nb = 0\n",
        "★ 老行（horizon_min=0）退回根数这条腿断了 → 2026-12-02 之前落库的"
        "挂单**永不过期**，而且完全静默",
        "tests/test_pending_horizon.py",
    ),
    (
        "超期_挂单参数退回根数口径",
        "ai_trader/trading/pending_plan.py",
        "    horizon_min: int = 90\n",
        "    horizon_min: int = 0\n",
        "★ 0 = 不设闸；生产参数退回 0 等于挂单永不过期（静默失效）",
        "tests/test_pending_horizon.py",
    ),
    (
        "超期_落库两个口径同时写",
        "ai_trader/trading/pending_plan.py",
        "                  horizon_min=int(params.horizon_min),\n"
        "                  horizon_bars=0,\n",
        "                  horizon_min=int(params.horizon_min),\n"
        "                  horizon_bars=12,\n",
        "★ 两条闸同时生效 → 实际等多久取决于哪条先到，而它们差 3 倍",
        "tests/test_pending_horizon.py",
    ),
    # ---------------------------------------------------------------- THREEPUSH-1
    (
        "三推_均量含当根",
        "ai_trader/trading/three_push.py",
        "    prior = [float(getattr(b, \"v\", 0.0) or 0.0) for b in bars[lo:i]]\n",
        "    prior = [float(getattr(b, \"v\", 0.0) or 0.0) for b in bars[lo:i + 1]]\n",
        "★ 均量含当根 = 天量把自己稀释掉（分子分母同时变大），"
        "「放量」永远判不出来",
        "tests/test_three_push.py",
    ),
    (
        "三推_没有回撤也算新推",
        "ai_trader/trading/three_push.py",
        "                elif retrace >= float(pullback_frac) * prev_span:\n",
        "                elif True:\n",
        "★ 回撤条件去掉 = 单边趋势里每根新高都算一推（实测第 4 推 229 个），"
        "「三推」这个词彻底失去意义",
        "tests/test_three_push.py",
    ),
    (
        "三推_力竭后不重置序列",
        "ai_trader/trading/three_push.py",
        "            if push_no >= int(max_pushes):\n"
        "                # ★ 结构**完成**（三推到位 = 力竭）。之后同向的新极值\n"
        "                #   属于**下一段**结构，从第 1 推重新数。\n"
        "                state.pop(direction, None)\n",
        "            if False:\n"
        "                state.pop(direction, None)\n",
        "★ 序列永不结束 → push_no 一路数到 75（实测），"
        "「第几推」不再有任何含义",
        "tests/test_three_push.py",
    ),
    (
        "三推_回撤门槛用累计幅度",
        "ai_trader/trading/three_push.py",
        "                elif retrace >= float(pullback_frac) * prev_span:\n",
        "                elif retrace >= float(pullback_frac) * struct_span:\n",
        "★ 累计幅度越推越大 → 门槛一路抬高到永远够不着，"
        "123.9 天只剩 3 个事件（实测）",
        "tests/test_three_push.py",
    ),
    (
        "安慰剂_flip不改方向_对照变成自己",
        "tools/bt_zero_placebo.py",
        "                            up=not _is_up(pl),\n",
        "                            up=_is_up(pl),\n",
        "翻向组方向没翻 → 对照组与真实组是同一批交易，"
        "「差」恒等于 0，于是永远判「分不开」，"
        "「方向有没有信息」这个问题被静默地答成「没有」",
        "tests/test_bt_zero_placebo.py",
    ),
    (
        "安慰剂_后挪照抄点数_成本结构不可比",
        "tools/bt_zero_placebo.py",
        "                            risk=new_entry * risk_pct, rr=rr,\n",
        "                            risk=risk, rr=rr,\n",
        "挪到低价区时风险距凭空变大 → 费/1R 与真实组不同，"
        "「同赔付结构」这条实验前提破掉，差里混进成本差",
        "tests/test_bt_zero_placebo.py",
    ),
    (
        "安慰剂_起点越界静默取0_回到ZERO-1",
        "tools/bt_zero_placebo.py",
        "    i = _bisect(ts_list, ts)\n"
        "    return i if i < len(ts_list) else None\n",
        "    i = _bisect(ts_list, ts)\n"
        "    return i if i < len(ts_list) else 0\n",
        "★ 越界返回 0 = 从数据第一根开始跑，正是 ZERO-1 量出"
        "「三引线 −0.048 变 −0.487」的那个 bug；"
        "对照组会静默用上几个月前的价格",
        "tests/test_bt_zero_placebo.py",
    ),
    (
        "安慰剂_显著也说分不开_结论永远安全",
        "tools/bt_zero_placebo.py",
        "    if abs(t) < 1.96:\n        return \"分不开\"\n",
        "    if True:\n        return \"分不开\"\n",
        "判定退化成恒真 → 任何对照都「分不开」，"
        "表格看着齐全但一个问题都没回答；"
        "这正是「沉默的失效」最危险的一种：它给出的是保守结论，没人会去查",
        "tests/test_bt_zero_placebo.py",
    ),
    # ------------------------------------------------------------------
    # 2026-12-03：仓库消失的硬停判据（「每结束一单就硬停一次」事故）
    #
    # 三条各钉一个方向。事故本身是**自指**：判据要求一笔成交去解释
    # 我们刚刚亲手关掉、亲手记完账的平仓，而记账把归因的时间界推到了
    # 那笔成交自己身上 → 永远 unknown → 永远硬停。
    # 所以这三条里前两条守「保护不许松」，第三条守「别把已解释的当未知」。
    # ------------------------------------------------------------------
    (
        "仓库消失_价未知也不再硬停",
        "ai_trader/trading/engine.py",
        "                _unpriced.append(\"%s %s qty=%.8f\"\n"
        "                                 % (_which, _slot[\"side\"],\n"
        "                                    float(_slot[\"qty\"] or 0.0)))\n",
        "                pass\n",
        "价未知（只能按入场价占位、盈亏记 0）也不再硬停 → 系统拿一笔"
        "编出来的盈亏当真实权益继续算仓位，保护的正是这种「说不清怎么消失」",
        "tests/test_position_disappeared_halt.py",
    ),
    (
        "仓库消失_我们自己的单漏账也不硬停",
        "ai_trader/trading/engine.py",
        "                elif _priced_ours:\n",
        "                elif False:\n",
        "「平仓成交里有我们自己的单」被放行 → 我们漏了成交回报却继续交易，"
        "整条对账链路唯一敢说「我们的敞口在哪」的机会被跳过",
        "tests/test_position_disappeared_halt.py",
    ),
    (
        "仓库消失_价已还原仍判成未知",
        "ai_trader/trading/engine.py",
        "                    (_priced_ours if _mine else _priced_manual).append(\n",
        "                    (_priced_ours if _mine else _unpriced).append(\n",
        "★ 这条复现 2026-12-03 事故本身：价已按真实成交还原的仓位也被算进"
        "「价未知」→ 每次仓位结束都硬停一次。"
        "生产实测同一秒里 trades.close_reason 写「已按成交流水还原」、"
        "risk_events 写「无法归因」—— 同一件事两种结局",
        "tests/test_position_disappeared_halt.py",
    ),
    # ------------------------------------------------------------------
    # 2026-12-03：保证金上限「同一字段两个值」（配置页 40U / 引擎 100U）
    # ------------------------------------------------------------------
    (
        "保证金上限_单一来源被改回40",
        "ai_trader/trading/sizing.py",
        "DEFAULT_MARGIN_CAP_PCT = 90.0\n",
        "DEFAULT_MARGIN_CAP_PCT = 40.0\n",
        "把唯一来源改回 40% → 配置页又会显示一个引擎从不执行的数（同一字段两个值），"
        "且 40% 与 0.020 兜底在低杠杆下互斥",
        "tests/test_sizing_display.py",
    ),
    (
        "单笔兜底_被改回0.030",
        "ai_trader/trading/sizing.py",
        "MIN_QTY_SINGLE_PER_100U = 0.020\n",
        "MIN_QTY_SINGLE_PER_100U = 0.030\n",
        "单笔兜底改回 0.030 → 用户 2026-12-03 定的 0.02 BTC 失效，"
        "手数比要求大三成（「开单太大」投诉的原始来源）",
        "tests/test_sizing_migrated.py",
    ),
    # ------------------------------------------------------------------
    # 2026-12-03：执行链路面板 —— 两个「不会报错、只会显示旧数据」的口径坑
    # ------------------------------------------------------------------
    (
        "执行链路_取数改回按bar_ts升序",
        "ai_trader/trading/pending_thesis_store.py",
        '            "SELECT * FROM pending_theses ORDER BY updated_ts DESC, rowid DESC"\n',
        '            "SELECT * FROM pending_theses ORDER BY bar_ts DESC, rowid DESC"\n',
        "改回按 bar_ts 排序 → 「现在在发生什么」的面板会稳定显示几天前"
        "那批早已结束的计划（bar_ts 还是每步滚动的值），不报错、不变红",
        "tests/test_exec_flow.py",
    ),
    (
        "执行链路_信号时间改回用滚动bar_ts",
        "ai_trader/web/app.py",
        '    for tok in str(tid or "").split("|") + str(tid or "").replace("-", " ").split():\n',
        "    for tok in []:\n",
        "不再从 thesis_id 取 claim 时间 → 退回用滚动 bar_ts，"
        "时间线会出现「挂单失败 → 信号成立」的倒序（生产第一次跑就撞到）",
        "tests/test_exec_flow.py",
    ),
    (
        "执行链路_终态也画倒计时",
        "ai_trader/web/app.py",
        "    if terminal:\n",
        "    if False:\n",
        "让已止盈/已止损的计划也画倒计时 → 页面给它一条空进度条 + 「已到期」，"
        "读起来像「这条出问题了」，而它其实好好地结束了",
        "tests/test_exec_flow.py",
    ),
    # ------------------------------------------------------------------
    # 2026-12-03：僵尸计划 —— 先判死，绝不先撤用户的手工单
    # ------------------------------------------------------------------
    (
        "僵尸计划_重试上限被改成无穷大",
        "ai_trader/trading/engine.py",
        "MAX_PLACE_ATTEMPTS = 12\n",
        "MAX_PLACE_ATTEMPTS = 10 ** 9\n",
        "把重试上限改成无穷大 → 僵尸计划又能无限重试，"
        "每一轮都先撤用户的手工单再撞墙（20:00:20 / 20:15:05 两次）",
        "tests/test_pending_stale_entry.py",
    ),
    (
        "僵尸计划_成交侧判反",
        "ai_trader/trading/engine.py",
        "        if falls and entry > ref:\n",
        "        if falls and entry < ref:\n",
        "把「LIMIT 买挂在现价上方」的判据反过来 → 真正失效的计划被放行，"
        "正常计划反而被判死（-4016 就是这么来的）",
        "tests/test_pending_stale_entry.py",
    ),
    (
        "止盈单_改成非reduceOnly",
        "ai_trader/trading/engine.py",
        "            order, err = await place_fn(\n                close_side, qty, order_type=\"LIMIT\", price=target_q,\n                reduce_only=True, client_id=cid)",
        "            order, err = await place_fn(\n                close_side, qty, order_type=\"LIMIT\", price=target_q,\n                reduce_only=False, client_id=cid)",
        "止盈单不是 reduceOnly 就可能变成反向开仓 —— 这是本改动唯一不能错的一行",
        "tests/test_pending_target_order.py",
    ),
    (
        "止盈单_退化成触发单",
        "ai_trader/trading/engine.py",
        "            order, err = await place_fn(\n                close_side, qty, order_type=\"LIMIT\", price=target_q,\n                reduce_only=True, client_id=cid)",
        "            order, err = await place_fn(\n                close_side, qty, order_type=\"STOP_MARKET\", stop_price=target_q,\n                reduce_only=True, client_id=cid)",
        "写成触发单就是 taker（0.05%）—— 整个改造的唯一目的就丢了（回测 +0.0509R → +0.1014R 靠的就是这笔 maker）",
        "tests/test_pending_target_order.py",
    ),
    (
        "止盈单_方向搞反",
        "ai_trader/trading/engine.py",
        "        close_side = \"SELL\" if is_long else \"BUY\"\n        base_cid = _system_target_cid(pos.get(\"entry_ts\"))",
        "        close_side = \"BUY\" if is_long else \"SELL\"\n        base_cid = _system_target_cid(pos.get(\"entry_ts\"))",
        "方向反了：多头仓挂 BUY 止盈单 —— reduceOnly 会救一次，但那次拒绝意味着这张止盈单根本不存在，止盈路径悄悄消失",
        "tests/test_pending_target_order.py",
    ),
    (
        "止盈单_目标价已穿过还挂",
        "ai_trader/trading/engine.py",
        "        if price > 0 and ((is_long and price >= target)",
        "        if False and ((is_long and price >= target)",
        "价格已经越过目标价还挂限价单 → 立刻吃对手盘（taker），而且和本地市价平仓同时下单",
        "tests/test_pending_target_order.py",
    ),
    (
        "止盈单_仓位没了不撤",
        "ai_trader/trading/engine.py",
        "            if st.get(\"oid\") or st.get(\"cid\"):\n                await self._cancel_system_target_order(\"已无策略仓\")\n            await self._sweep_orphan_exit_orders()",
        "            await self._sweep_orphan_exit_orders()",
        "仓位在别处消失（强平/手工平）而内存里还记着那张止盈单 → 记录不清、下一轮仍按旧 id 收敛，残留单无人撤",
        "tests/test_pending_target_order.py",
    ),
    (
        "止盈单_成交了不记账",
        "ai_trader/trading/engine.py",
        "        if order is not None and status == \"FILLED\":",
        "        if False:",
        "止盈成交了却不记账 → 对账看到「我方单成交、回报丢了」→ guard.position_mismatch 硬停；而止盈是 44% 的出场方式",
        "tests/test_pending_target_order.py",
    ),
    (
        "止盈单_部分成交当整仓关",
        "ai_trader/trading/engine.py",
        "        if got > 0 and got + 1e-9 < pos_qty:",
        "        if False:",
        "部分成交就把整笔仓关掉 → 账与交易所分叉（仓位还在、库里已平）",
        "tests/test_pending_target_order.py",
    ),
    (
        "止盈单_挂失败不喊",
        "ai_trader/trading/engine.py",
        "        if err or not oid:\n            # ★★ T170：-2022 = 交易所明确说「没有仓位可减」。",
        "        if False:\n            # ★★ T170：-2022 = 交易所明确说「没有仓位可减」。",
        "挂失败当成成功 → 止盈静默退回 taker，日志和风险事件里都看不出来",
        "tests/test_pending_target_order.py",
    ),
    (
        "平仓前不确认止盈单",
        "ai_trader/trading/engine.py",
        "        if await self._reap_system_target_fill(\"平仓前确认止盈单\"):\n            return\n\n",
        "",
        "止盈单已经成交还市价平一遍 → 交易所按 reduceOnly 拒单 → 平仓失败刷屏，而账一直开着（随后对账硬停）",
        "tests/test_pending_target_order.py",
    ),
    (
        "止盈单_平仓费按taker估",
        "ai_trader/trading/engine.py",
        "            _rate = float(self.tcfg.fee_maker_for(_is_spot))",
        "            _rate = 0.0005",
        "maker 成交却按 taker 记费 → 白改：净期望的改善被自己写进账里抹掉",
        "tests/test_pending_target_order.py",
    ),
    (
        "止盈单_按cid查而不是按orderId查",
        "ai_trader/trading/engine.py",
        "        if st.get(\"oid\"):\n            order = await self._query_system_target_order(oid=str(st[\"oid\"]))\n        else:\n            order = await self._find_system_target_on_exchange(base_cid)",
        "        order = await self._query_system_target_order(cid=base_cid)",
        "改回按 cid 查 → 币安返回同 cid 里最早那张（已撤的旧单）→ 对齐判断永不成立 → 每 3 秒撤挂一次，2026-12-05 空转 30 分钟",
        "tests/test_pending_target_order.py",
    ),
    (
        "止盈单_对齐判断里带上cid",
        "ai_trader/trading/engine.py",
        "        if (st.get(\"oid\")\n                and abs(float(st.get(\"px\") or 0.0) - target_q) < 1e-9",
        "        if (st.get(\"oid\") and st.get(\"cid\") == cid\n                and abs(float(st.get(\"px\") or 0.0) - target_q) < 1e-9",
        "每次挂新都换 cid，却拿 cid 参与相等判断 → 已对齐永远不成立 → 空转",
        "tests/test_pending_target_order.py",
    ),
    (
        "止盈单_重挂复用同一个cid",
        "ai_trader/trading/engine.py",
        "        self._target_seq = int(getattr(self, \"_target_seq\", 0) or 0) + 1\n        if int(self._target_seq) > 1:\n            cid = \"%s-%d\" % (base_cid, int(self._target_seq))",
        "        pass",
        "重挂复用同一个 cid → 按 cid 查会串到最早那张；币安也可能直接 -4116 拒单",
        "tests/test_pending_target_order.py",
    ),
    (
        "跌破支撑_量能过滤方向写反",
        "ai_trader/trading/break_support.py",
        "            if vol_rel < p.vol_mult:",
        "            if vol_rel > p.vol_mult:",
        "过滤方向写反 → 只留下没量的假突破，等于把信号反过来选",
        "tests/test_break_support.py",
    ),
    (
        "跌破支撑_结构位目标取最远而不是最近",
        "ai_trader/trading/break_support.py",
        "        cands = [v for v in low_val if v < entry]\n        cand = max(cands) if cands else None",
        "        cands = [v for v in low_val if v < entry]\n        cand = min(cands) if cands else None",
        "空头目标取到最远的摆动低点 → 目标永远到不了，出场全变成超时",
        "tests/test_break_support.py",
    ),
    (
        "跌破支撑_结构位太近不退回R倍数",
        "ai_trader/trading/break_support.py",
        "        if cand is not None and (entry - cand) >= float(min_struct_r) * risk:",
        "        if cand is not None:",
        "0.1R 的结构位也当目标 → 手续费吃掉一半，且那不是结构位交易",
        "tests/test_break_support.py",
    ),
    (
        "清场_无仓时不清残留出场单",
        "ai_trader/trading/engine.py",
        "        if self.pos:\n            return                               # 有仓时由各自的维护链路处理",
        "        return",
        "无仓时不扫交易所 → 残留出场单成交即开反向仓（2026-12-06 用户报告的事故）",
        "tests/test_pending_target_order.py",
    ),
    (
        "清场_重启后内存为空就跳过",
        "ai_trader/trading/engine.py",
        "            if st.get(\"oid\") or st.get(\"cid\"):\n                await self._cancel_system_target_order(\"已无策略仓\")\n            await self._sweep_orphan_exit_orders()",
        "            if st.get(\"oid\") or st.get(\"cid\"):\n                await self._cancel_system_target_order(\"已无策略仓\")",
        "内存为空就 return → 「重启 + 已平仓」下残留单永远不撤（那正是这次踩到的组合）",
        "tests/test_pending_target_order.py",
    ),
    (
        "清场_不验reduceOnly",
        "ai_trader/trading/engine.py",
        "        ro_ok = await self._verify_reduce_only(oid)",
        "        ro_ok = True",
        "不回读 reduceOnly → 参数没生效就静默退化成普通限价单，成交即开仓",
        "tests/test_pending_target_order.py",
    ),
    (
        "清场_撤单不分辨已成交",
        "ai_trader/trading/engine.py",
        "                if rep is not None and str(getattr(rep, \"state\", \"\")) == \"FILLED\":\n                    logger.critical(\n                        \"[清场] ★ 残留出场单 %s 在撤单时发现**已成交**\"",
        "                if False:\n                    logger.critical(\n                        \"[清场] ★ 残留出场单 %s 在撤单时发现**已成交**\"",
        "撤单时发现已成交却当成撤单成功 → 仓位已经变了而账不知道",
        "tests/test_pending_target_order.py",
    ),
    (
        "清场_连开仓单也撤",
        "ai_trader/trading/engine.py",
        "            if (_prov.classify(cid, set(), prefix=\"AI-TPT-\") != _prov.SYSTEM\n                    and _prov.classify(cid, set(), prefix=\"AI-SLP-\") != _prov.SYSTEM):",
        "            if False:",
        "不区分出场单与开仓单 → 把入场挂单也撤掉，策略意图被悄悄改变",
        "tests/test_pending_target_order.py",
    ),
    (
        "条件单_撤销后不单查终态",
        "ai_trader/exchange/live.py",
        "        try:\n            d = await self._req(\"GET\", \"/fapi/v1/algoOrder\",\n                                {\"clientAlgoId\": client_id})",
        "        try:\n            d = None",
        "条件单撤销后从 openAlgoOrders 消失，不单查 → 终态永远查不清 → 账本永远停在 NEW（T158）",
        "tests/test_algo_conditional_orders.py",
    ),
    (
        "条件单_查不清就猜成已撤销",
        "ai_trader/exchange/live.py",
        "        if not d:\n            return None\n        return self._as_algo_pending(d, client_id)",
        "        if not d:\n            return PendingOrder(status=\"CANCELED\")\n        return self._as_algo_pending(d, client_id)",
        "把「查不清」写成「已撤销」→ 一张可能已成交的单从此消失，账面上少一笔真实平仓",
        "tests/test_algo_conditional_orders.py",
    ),
    (
        "账本核对_查不清就改账本",
        "ai_trader/account/ledger_settler.py",
        "            if cur is None:\n                # ★ 查不清就**不改**。这条比什么都重要，见模块 docstring。\n                self.stats[\"unknown\"] = int(self.stats.get(\"unknown\", 0)) + 1\n                continue",
        "            if cur is None:\n                store.ledger_set_status(cid, \"CANCELED\", ts=now)\n                continue",
        "把「查不到」当成「已撤销」→ 一张可能已经成交的单从此消失，账面上凭空少一笔真实平仓",
        "tests/test_ledger_settler.py",
    ),
    (
        "账本核对_中间态也回写",
        "ai_trader/account/ledger_settler.py",
        "            if st not in FINAL_STATES:\n                continue                             # 还是中间态，账本没说错",
        "            if False:\n                continue",
        "把 NEW/PARTIALLY_FILLED 也写回去 → 用一次查询把「刚下的单」钉成「还挂着」，账本永远不会前进",
        "tests/test_ledger_settler.py",
    ),
    (
        "账本核对_不隔开就狂查",
        "ai_trader/account/ledger_settler.py",
        "            if not self._due(cid, now):\n                continue",
        "            if False:\n                continue",
        "3 秒一轮每轮都查全部未结单 → 账本几十张单直接打爆交易所限频",
        "tests/test_ledger_settler.py",
    ),
    (
        "账本核对_查询异常当查清",
        "ai_trader/account/ledger_settler.py",
        "            except Exception as e:                   # noqa: BLE001\n                logger.debug(\"[账本核对] 查 %s 失败：%s\", cid, e)",
        "            except Exception as e:                   # noqa: BLE001\n                store.ledger_set_status(cid, \"CANCELED\", ts=now)",
        "查询失败（网络抖动）被当成「单子没了」→ 保护单还在交易所上，账本却记成已撤销",
        "tests/test_ledger_settler.py",
    ),
    (
        "身份_平仓复用开仓前缀",
        "ai_trader/trading/engine.py",
        "    return _close_client_id(\"cls\", thesis_id)",
        "    return _close_client_id(\"pend\", thesis_id)",
        "平仓单用 AI-pend- 前缀 → 与开仓单同哈希只差截断长度，按 cid 查会串到方向相反那张（T159）",
        "tests/test_order_identity.py",
    ),
    (
        "身份_用途表漏掉真实前缀",
        "ai_trader/account/provenance.py",
        "    (\"AI-SLP-\", \"止损\"),\n    (\"AI-SLT-\", \"止损\"),\n    (\"AI-TPT-\", \"止盈\"),",
        "    (\"AI-SL-\", \"止损\"),",
        "前缀表只有 AI-SL-/AI-TP- 而引擎发 AI-SLP-/AI-TPT- → 系统自己的止损单在账本里被记成「人工」",
        "tests/test_order_identity.py",
    ),
    (
        "身份_状态不统一大小写",
        "ai_trader/account/store.py",
        "                 1 if reduce_only else 0, str(status or \"\").upper(),",
        "                 1 if reduce_only else 0, status,",
        "FILLED 与 filled 并存 → 同一个事实两种写法，任何精确比较都会漏掉一半",
        "tests/test_order_identity.py",
    ),
    (
        "身份_未结单查询漏掉小写",
        "ai_trader/account/store.py",
        "                \" WHERE origin='SYSTEM' AND UPPER(status) IN\"",
        "                \" WHERE origin='SYSTEM' AND status IN\"",
        "老的小写 new 被漏扫 → 这张单永远不会被账本核对器发现（17 小时假象的来源）",
        "tests/test_order_identity.py",
    ),
    (
        "去重_不带fill_key就不用OR_IGNORE",
        "ai_trader/trade_db.py",
        "                        (\"INSERT OR IGNORE\" if _fk else \"INSERT\") +",
        "                        \"INSERT\" +",
        "永远不走 OR IGNORE → 同一笔成交记两次都不拦，0.052 那个错会再发生",
        "tests/test_trade_dedup.py",
    ),
    (
        "去重_重复了也不留痕",
        "ai_trader/trade_db.py",
        "                    if _fk and int(cur.rowcount or 0) == 0:",
        "                    if False:",
        "重复被静默吞掉 → 又会以为「从来没重复过」，事故就是这样没人发现的",
        "tests/test_trade_dedup.py",
    ),
    (
        "去重_唯一索引不建",
        "ai_trader/trade_db.py",
        "                \"CREATE UNIQUE INDEX IF NOT EXISTS idx_trade_fill\"",
        "                \"SELECT 1 FROM trades WHERE 1 AND 0\" +",
        "索引没建 → 这道闸是关着的（空跑的门禁比没有更危险）",
        "tests/test_trade_dedup.py",
    ),
    (
        "去重_挂单填键截断跟本体无关",
        "ai_trader/trading/engine.py",
        "    return (\"P|%s\" % (thesis_id or \"\"))[:120]",
        "    return (\"P|%s\" % (thesis_id or \"\"))[:6]",
        "填键截太短 → 不同 thesis 撞成同一个键，真两笔会被误判成重复",
        "tests/test_trade_dedup.py",
    ),
    (
        "出场价_默认值又变成可信",
        "ai_trader/trade_db.py",
        "     \"ALTER TABLE trades ADD COLUMN exit_price_known INTEGER DEFAULT 0\"),",
        "     \"ALTER TABLE trades ADD COLUMN exit_price_known INTEGER DEFAULT 1\"),",
        "默认 1 = 「没说就可信」→ 占位价天然带谎",
        "tests/test_exit_price_known.py",
    ),
    (
        "出场价_平仓不回写不可信",
        "ai_trader/trade_db.py",
        "                    if _k is None:\n                        _k = 1 if d.get(\"exit_price\") else 0",
        "                    if _k is None:\n                        _k = 1",
        "平仓时把「价未知」写回成「可信」→ 真实亏损看起来像打平",
        "tests/test_exit_price_known.py",
    ),
    (
        "出场价_没写这一列_按id",
        "ai_trader/trade_db.py",
        "                            \" stop_price=?, target_price=?, exit_price_known=? WHERE id=?\",",
        "                            \" stop_price=?, target_price=? WHERE id=?\",",
        "UPDATE 不写这一列 → 开仓默认值一直留着，平仓改不动它（原来的 bug）",
        "tests/test_exit_price_known.py",
    ),
    (
        "钳位_本地超量照挂",
        "ai_trader/trading/engine.py",
        "    if float(qty) > real + 1e-12:",
        "    if False:",
        "本地量超过真实持仓也照挂 → algo 条件单不被裁剪，保护单数量错（T163 事故）",
        "tests/test_protection_qty_clamp.py",
    ),
    (
        "钳位_不向下取整",
        "ai_trader/trading/engine.py",
        "            clamped = round(float(int(real / step + 1e-9)) * step, 12)",
        "            clamped = real",
        "不按步长向下取整 → 碎量被交易所拒单，保护单挂不上去",
        "tests/test_protection_qty_clamp.py",
    ),
    (
        "钳位_留痕失败就崩",
        "ai_trader/trading/engine.py",
        "            log_risk(\n                \"protection_qty_clamped\",",
        "            raise RuntimeError(\"boom\")\n            log_risk(\n                \"protection_qty_clamped\",",
        "留痕抛异常会打断下单流程 → 保护单反而没挂出去",
        "tests/test_protection_qty_clamp.py",
    ),
    (
        "钳位_地板单调用点没接",
        "ai_trader/trading/engine.py",
        "        qty = await _clamp_qty_to_real_pos(\n            self.ex, self.db.log_risk, qty, \"地板单\", step)",
        "        pass",
        "地板单下单前没钳位 → 本地 0.052 就挂 0.052",
        "tests/test_system_stop_floor.py",
    ),
    (
        "钳位_止盈单调用点没接",
        "ai_trader/trading/engine.py",
        "        qty = await _clamp_qty_to_real_pos(\n            self.ex, self.db.log_risk, qty, \"止盈单\", step)",
        "        pass",
        "止盈单下单前没钳位 → 依赖交易所裁剪，本地账与交易所长期不一致",
        "tests/test_system_stop_floor.py",
    ),
    (
        "人工仓_MFE回撤又被接回来",
        "ai_trader/trading/engine.py",
        "        # 2026-12-07: trail_tp 的 import 已删",
        "        if (pos.get(\"best\") or 0) and float(price) < float(pos[\"best\"]):\n            from .position_guard import trail_tp as _t\n            _h, _w = _t(gp, float(price), float(pos[\"best\"]),\n                       activate_pts=_surge_pts_of(self.tcfg))\n            if _h:\n                await self._adopted_close(qty, side, entry, _w)\n                return\n        # 2026-12-07: trail_tp 的 import 已删",
        "MFE 回撤止盈被接回人工仓 → 用户赚20U的仓又会被三成回吐平掉（2026-12-07 用户裁决）",
        "tests/test_guard_exit_execution.py",
    ),
    (
        "人工仓_5m尖峰止盈被顺手删掉",
        "ai_trader/trading/engine.py",
        "        _amp = _pg_surge_tp(getattr(self, \"feed\", None), side, entry,\n                            getattr(self, \"tcfg\", None))\n        if _amp is not None:",
        "        _amp = None\n        if _amp is not None:",
        "删 MFE 的时候把 5m 单根尖峰止盈一起删了 → 用户点名要保留的那条没了",
        "tests/test_guard_exit_execution.py",
    ),
    (
        "挂单MFE_仍取内存best_worst",
        "ai_trader/trading/engine.py",
        "            mfe_mae=(not _has_bars),",
        "            mfe_mae=True,",
        "挂单仓平仓又回去取内存 best/worst → mfe/mae 恒 0（id 92/88 那两行）",
        "tests/test_pending_exit_mfe.py",
    ),
    (
        "挂单MFE_回算值没传下去",
        "ai_trader/trading/engine.py",
        "            mfe_override=(_bm if _has_bars else None),\n            mae_override=(_ba if _has_bars else None),",
        "            mfe_override=None,\n            mae_override=None,",
        "回算了却不用 → 白拉一次 1m K 线，MFE 仍然记错",
        "tests/test_pending_exit_mfe.py",
    ),
    (
        "判定价_守卫整个失效",
        "ai_trader/trading/engine.py",
        "        if _why in PENDING_PROFIT_TAKE_REASONS:",
        "        if False:",
        "止盈判定价被跑远也照常 taker 市价平 → 把止盈做成亏损（id 92/88）",
        "tests/test_pending_judge_price.py",
    ),
    (
        "判定价_容差不生效",
        "ai_trader/trading/engine.py",
        "                if _worse > _tol:",
        "                if False:",
        "容差形同虚设 → 任何时候都重挂，止盈永远不成交",
        "tests/test_pending_judge_price.py",
    ),
    (
        "判定价_止损类被塞进止盈集合",
        "ai_trader/trading/engine.py",
        "PENDING_PROFIT_TAKE_REASONS = (\"target\", \"panic_bar\")",
        "PENDING_PROFIT_TAKE_REASONS = (\"target\", \"panic_bar\", \"stop\", \"closed_below_entry\")",
        "止损类也走守卫 → 亏损扩大时因为「价格不好」拒绝离场，第二个事故",
        "tests/test_pending_judge_price.py",
    ),
    (
        "判定价_重挂失败不兜底",
        "ai_trader/trading/engine.py",
        "            return False\n        # ★ 回读 reduceOnly",
        "            return True\n        # ★ 回读 reduceOnly",
        "重挂失败也当成功 → 仓位裸奔没有出场通道",
        "tests/test_pending_judge_price.py",
    ),
    (
        "I3_第一轮就当致命",
        "ai_trader/trading/invariants.py",
        "                if streak < I3_FATAL_ROUNDS:",
        "                if False:",
        "瞬时态当致命报 → 合并接管后必刷一条假致命（告警疲劳）",
        "tests/test_i3_streak.py",
    ),
    (
        "I3_自愈后不归零",
        "ai_trader/trading/invariants.py",
        "                snap.i3_streak.pop(name, None)",
        "                pass",
        "自愈后仍留着计数 → 攒够 3 轮就永久致命，而问题早没了",
        "tests/test_i3_streak.py",
    ),
    (
        "I3_仓位变化不归零",
        "ai_trader/trading/invariants.py",
        "                if st_rec.get(\"sig\") != sig:\n                    streak = 1",
        "                if False:\n                    streak = 1",
        "加仓/合并当轮接着数 → 仓位一变化就误报致命",
        "tests/test_i3_streak.py",
    ),
    (
        "I3_文案丢了溯源",
        "ai_trader/trading/invariants.py",
        "                    \"［entry %.2f｜qty %.6f｜user_stop %.2f｜R 来源 %s｜连续 %d 轮］\"",
        "                    \"\"",
        "只报「不一致」不说来历 → 事后查不出是谁旧了（这正是两次查不实的原因）",
        "tests/test_i3_streak.py",
    ),
    (
        "误判成交_级别退回ERROR",
        "ai_trader/trading/engine.py",
        "            logger.warning(\n                \"[挂单] %s 状态机判了成交，但交易所查不到这笔仓位 → \"",
        "            logger.error(\n                \"[挂单] %s 状态机判了成交，但交易所查不到这笔仓位 → \"",
        "自愈型告警占 ERROR 位置 → 稀释真 ERROR（第 ⑨ 类：告警疲劳）",
        "tests/test_unbooked_fill_alert.py",
    ),
    (
        "误判成交_留痕不兜异常",
        "ai_trader/trading/engine.py",
        "            try:\n                self.db.log_risk(\"pending_fill_unbooked\", str(th.thesis_id)[:200])\n            except Exception:                              # noqa: BLE001\n                pass",
        "            self.db.log_risk(\"pending_fill_unbooked\", str(th.thesis_id)[:200])",
        "risk 表写不进去就把成交判定搞崩 —— 附加功能拖垮主流程",
        "tests/test_unbooked_fill_alert.py",
    ),
    (
        "2022_判据太宽",
        "ai_trader/trading/engine.py",
        "    return any(m in s for m in REDUCE_ONLY_REJECTED_MARKS)",
        "    return True",
        "把任何错误都当成「仓位没了」→ 放弃本来能成交的单，仓位失去出场通道",
        "tests/test_reduce_only_rejected.py",
    ),
    (
        "2022_仓位清空仍重试",
        "ai_trader/trading/engine.py",
        "            gone = q <= 0",
        "            gone = False",
        "仓位已清空却仍要继续重试 → 又是 142 条 ERROR 那 7 分钟",
        "tests/test_reduce_only_rejected.py",
    ),
    (
        "2022_不立刻对账",
        "ai_trader/trading/engine.py",
        "await self.reconcile_live()\n        except Exception as e:                          # noqa: BLE001\n            # 对账失败不是这里的失败",
        "pass\n        except Exception as e:                          # noqa: BLE001\n            # 对账失败不是这里的失败",
        "收到 -2022 不等对账 → 要等 3 分钟周期，那就是事故本身",
        "tests/test_reduce_only_rejected.py",
    ),
    (
        "2022_止盈单路径没接",
        "ai_trader/trading/engine.py",
        "            if _is_reduce_only_rejected(err):\n                if await self._reconcile_after_reduce_only(\"止盈单\", err):",
        "            if False:\n                if await self._reconcile_after_reduce_only(\"止盈单\", err):",
        "止盈单路径不识别 -2022 → 每 3 秒白试一次（15:41 那 33 条）",
        "tests/test_system_stop_floor.py",
    ),
    (
        "2022_地板单路径没接",
        "ai_trader/trading/engine.py",
        "            if _is_reduce_only_rejected(err):\n                if await self._reconcile_after_reduce_only(\"地板单\", err):",
        "            if False:\n                if await self._reconcile_after_reduce_only(\"地板单\", err):",
        "地板单路径不识别 -2022 → 保护已成功却报保护失败",
        "tests/test_system_stop_floor.py",
    ),
    (
        "缺口_半桶也补",
        "tools/fix_kbar_gaps.py",
        "        (missing if counts[k] == per_bucket else partial).append(k)",
        "        missing.append(k)",
        "半桶也补 → 造出一根看起来合法、实际少了下影线的假 K 线",
        "tests/test_fix_kbar_gaps.py",
    ),
    (
        "缺口_把不知道写成0",
        "tools/fix_kbar_gaps.py",
        "\"VALUES (?,?,?,?,?,?,?,?,NULL,NULL,NULL,NULL,?)\")",
        "\"VALUES (?,?,?,?,?,?,?,?,0,0,0,0,?)\")",
        "把「不知道」写成 0 → 下游当成零成交",
        "tests/test_fix_kbar_gaps.py",
    ),
    (
        "缺口_默认就写库",
        "tools/fix_kbar_gaps.py",
        "        if not a.apply:",
        "        if False:",
        "不带 --apply 也改生产数据 → 修数据的工具默认只读是底线",
        "tests/test_fix_kbar_gaps.py",
    ),
    (
        "缺口_不复核",
        "tools/fix_kbar_gaps.py",
        "        if left:",
        "        if False:",
        "补完不复核 → 「修好了」只是错觉，管线照样停摆",
        "tests/test_fix_kbar_gaps.py",
    ),
    (
        "R乘数_默认被悄悄改",
        "ai_trader/trading/pending_plan.py",
        "    k_stop: float = 3.0             # 止损波动率乘数（R:R 的分母）",
        "    k_stop: float = 6.0             # 止损波动率乘数（R:R 的分母）",
        "默认值被改成 6 → R:R 从 2:1 变 1:1，而没人拍过这个板",
        "tests/test_k_stop_config.py",
    ),
    (
        "R乘数_环境变量不生效",
        "ai_trader/trading/pending_plan.py",
        "            k_stop=_num(\"AI_K_STOP\", base.k_stop, 0.1, 100.0),",
        "            k_stop=base.k_stop,",
        "改了环境变量不生效，日志里看不出为什么",
        "tests/test_k_stop_config.py",
    ),
    (
        "R乘数_离谱值放行",
        "ai_trader/trading/pending_plan.py",
        "            if not (lo <= val <= hi):",
        "            if False:",
        "k_stop=0 或 1000 被放行 → 定仓和风控同时失效",
        "tests/test_k_stop_config.py",
    ),
    (
        "R乘数_生产入口绕过",
        "ai_trader/trading/engine.py",
        "            return PendingParams.from_env()",
        "            return PendingParams()",
        "生产入口不走 from_env → 环境变量永远不生效",
        "tests/test_k_stop_config.py",
    ),
    (
        # ★ 2026-12-08（审计 A3）：仓位系数不归一化镜像变体名 →
        #   上涨方向取默认 1.0 = **2 倍仓位**，用户「减半」裁决只生效一半。
        #   生产 pending_theses 实测三引线 下跌 37 / 上涨 16，不是理论问题。
        "审计_仓位系数没归一化镜像名",
        "ai_trader/trading/pending_plan.py",
        "        base = table.get(key, key)",
        "        base = key",
        "镜像方向静默拿全额仓位：同一形态上涨按 2 倍下单，日志/配置页都正常",
        "tests/test_audit_fixes_2026_12_08.py",
    ),
    (
        # ★ 2026-12-08（审计 A1）：窗口末端退回严格小于 → 唯一可判定的那根
        #   15m 被排除，倒V/中继EMA 生产上**从未被评估过**。
        "审计_窗口末端排除可判定那根",
        "ai_trader/trading/pending_plan.py",
        "        return self.start_ms <= int(ts) <= self.end_ms",
        "        return self.start_ms <= int(ts) < self.end_ms",
        "窗口闸把那根唯一能与当前 15m 时钟重合的 K 排除掉：形态整条通路空转",
        "tests/test_audit_fixes_2026_12_08.py",
    ),
    (
        # ★ 2026-12-08（审计 A2）：声明时刻退回 None → 回落成突破 1h 的
        #   **开盘**，与引擎的 15m 时钟永不相交。
        "审计_跌破支撑声明时钟错位",
        "ai_trader/trading/break_support.py",
        "                claim_ts=int(_ts(b)) + H1_MS - M15_MS,",
        "                claim_ts=None,",
        "声明时刻落在突破 1h 的起点：永远比引擎时钟旧 45 分钟以上，一条也挂不出去",
        "tests/test_audit_fixes_2026_12_08.py",
    ),
    (
        # ★ 2026-12-08（审计 A5）：cap 不再复查 1R 下限 → 止盈可落到 0.19R，
        #   而 evidence 仍写「地板」。
        "审计_止盈cap压穿1R",
        "ai_trader/trading/pending_plan.py",
        "        _cap_ok = (_cap_min <= 0 or cap_dist >= _cap_min)",
        "        _cap_ok = True",
        "止盈被收到负盈亏比（实测 0.189R）而下游只查两条线都在就放行，不报错",
        "tests/test_audit_fixes_2026_12_08.py",
    ),
    (
        # ★ 2026-12-08（用户裁决 A）：形成段仍在进行时窗口必须开口。
        #   关掉它 → 倒V/EMA 又回到「只有窗口关闭那一根可采」，生产 0 条。
        "裁决A_窗口开口被取消",
        "ai_trader/trading/pending_plan.py",
        "                still_forming = end is not None",
        "                still_forming = False",
        "窗口不开口 → 只有窗口关闭那一根能被实时采到，而实测 51 个窗口末端",
        "tests/test_window_open_ended.py",
    ),
    (
        # ★ 2026-12-08（用户裁决 A）：开口窗口不许有上界。
        "裁决A_开口窗口被加了上界",
        "ai_trader/trading/pending_plan.py",
        "        if self.open_ended:",
        "        if False:",
        "开口窗口退回闭合 → 形成过程中更新的 15m 又被判在窗口外，通路恢复空转",
        "tests/test_window_open_ended.py",
    ),
    (
        # ★ 2026-12-08（审计 LA1）：量能闸又向突破根**之后**看 2 小时。
        #   这是本次审计最贵的一处前视：20% 的窗口纯靠「之后才发生的量」成立。
        "审计LA1_量能闸又偷看未来",
        "ai_trader/trading/pending_plan.py",
        "            near_hi = min(len(all_vols), i + _vf + 1)",
        "            near_hi = min(len(all_vols), i + _vf + 3)",
        "回测窗口又建立在未来成交量上（截断不变式会红）",
        "tests/test_lookahead_invariant.py",
    ),
    (
        # ★ 2026-12-08（审计 LA2）：窗口起点又回填到突破根。
        #   那一刻窗口还不可知（要等下一根 tag），回测会多算 17% 的槽位。
        "审计LA2_窗口起点又回填突破根",
        "ai_trader/trading/pending_plan.py",
        "                if str(start_at) == \"forming\" and _first_forming is not None:",
        "                if False:",
        "窗口起点退回突破根：在「窗口还不存在」的那一小时里就能开仓",
        "tests/test_lookahead_invariant.py",
    ),
    (
        # ★ 2026-12-08（审计 A3）：对账被跳过时不再回传 False。
        #   调用方会把「没抛异常」当成「对账通过」，一次都没对账就把硬停清掉。
        "审计A3_跳过对账不回传False",
        "ai_trader/trading/engine.py",
        "            return False\n        self._reconciling = True",
        "            return\n        self._reconciling = True",
        "账实不符硬停可以在「一次对账都没跑」时被解除，且回报 reconciled:true",
        "tests/test_audit_p0_security_2026_12_08.py",
    ),
    (
        # ★ 2026-12-08（审计 A4 补）：INSERT 不写 exit_price_known。
        #   这一列 DEFAULT 0，于是所有新交易都被当成「出场价未知」的行，
        #   A4 的胜率过滤会把它们全部排除 —— 胜率变成 0 笔。
        "审计A4_新交易不写出场价已知标记",
        "ai_trader/trade_db.py",
        "                             1 if (d.get(\"exit_ts\") and float(d.get(\"exit_price\") or 0) > 0)",
        "                             0 if (d.get(\"exit_ts\") and float(d.get(\"exit_price\") or 0) > 0)",
        "所有新成交都落成占位行，大屏战绩变成 0 笔",
        "tests/test_adopted_position_not_managed.py",
    ),
    (
        # ★ 2026-12-08（1+2）：收单闸退回「精确相等」。
        #   生产连续 18 天「检视 1156（历史计划 1156｜候选 0）」：
        #   数据迟到一根，那根的计划就永久丢失 —— 倒V/EMA 全历史只有
        #   35/14 条计划，撞不上就永远是 0 单。
        "修复12_收单闸退回精确相等",
        "ai_trader/trading/engine.py",
        "            if _lag is None or _lag < 0 or _lag > _step:",
        "            if _lag is None or _lag != 0:",
        "数据迟到一根的计划被永久丢弃，稀疏形态永远开不出单",
        "tests/test_pending_harvest_stats.py::test_迟到一根的计划必须被收下",
    ),
    (
        # ★ 2026-12-08（1+2 反向）：宽限被放大成「任意迟都收」。
        #   迟到的过期计划会被当成今天的信号挂出去 —— 比漏单危险得多。
        "修复12_宽限被放大成任意迟",
        "ai_trader/trading/engine.py",
        "            if _lag is None or _lag < 0 or _lag > _step:",
        "            if _lag is None or _lag < 0:",
        "三天前的过期计划会被当成新挂单发出去",
        "tests/test_pending_harvest_stats.py::test_迟到两根的计划必须被丢掉",
    ),
    (
        # ★ 2026-12-08（1+2）：探测器扫描退回全历史。
        #   每轮产出上千条历史计划、白扫 7 个月，日志里「候选 0」被
        #   「历史计划 1156」淹没，真问题看不出来。
        "修复12_探测器扫描退回全历史",
        "ai_trader/trading/plan_source.py",
        "        b15 = self._evolution(900_000, dn)",
        "        b15 = self._evolution(900_000, None)",
        "每轮白扫全历史，日志被上千条历史计划淹没",
        "tests/test_pending_harvest_stats.py::test_探测器扫描范围有界且窗口仍用全历史",
    ),
]


def _purge_pycache():
    """★ 必须清：源码写 A、字节码跑 B 会让「存活」的结论是假的。"""
    for dirpath, dirnames, _ in os.walk(ROOT):
        if os.path.basename(dirpath) in (".git", "node_modules", ".venv"):
            dirnames[:] = []
            continue
        for d in list(dirnames):
            if d == "__pycache__":
                shutil.rmtree(os.path.join(dirpath, d), ignore_errors=True)
                dirnames.remove(d)


def _run_test(test_file: str):
    env = dict(os.environ)
    env["PYTHONPATH"] = os.pathsep.join(
        [ROOT, env.get("PYTHONPATH", "")])
    p = subprocess.run(
        [sys.executable, "-m", "pytest", test_file,
         "-q", "-p", "no:cacheprovider", "--tb=short", "-x"],
        cwd=ROOT, env=env, capture_output=True, text=True,
        encoding="utf-8", errors="replace")
    out = (p.stdout or "") + (p.stderr or "")
    return p.returncode, out


def _verdict(rc: int, out: str):
    """按纪律判定：抓住 / 存活 / 无效。"""
    if rc in (2, 3, 4):
        return "无效", "pytest 自己没跑起来（rc=%d）" % rc
    has_assert_line = any(
        ln.startswith("E   ") or ln.startswith("E  ") or "AssertionError" in ln
        for ln in out.splitlines())
    if rc == 1 and has_assert_line:
        return "抓住", "断言失败"
    if rc == 1 and not has_assert_line:
        return "无效", "rc=1 但没有断言失败行（多半是替身 AttributeError）"
    if rc == 0:
        return "存活", "测试仍然全绿 —— 这行代码没有测试在守"
    return "无效", "未知 rc=%d" % rc


_MUTANT_MARKERS = ("if False:", "while False:")


def _scan_mutants() -> list:
    """扫一遍所有会被变异的目标文件，看有没有**上几轮残留的变异体**。

    ★★ 2026-12-06：这一条是被事故逼出来的。变异闸把源码改坏后靠 finally
      还原，而 finally 挡不住 SIGKILL —— 我那天连跑几轮、中途被杀，
      ai_trader/account/ledger_settler.py 里就留着 if False:，
      而我只看闸门的结论（「全部抓住」），把它提交并部署到了生产。
      所以：开机先自检，发现残留直接拒绝运行，并给出人话指令。
    """
    found = []
    targets = sorted({m[1] for m in MUTATIONS})
    for rel in targets:
        full = os.path.join(ROOT, rel)
        try:
            with open(full, encoding="utf-8") as f:
                src = f.read()
        except OSError:
            continue
        for line in src.splitlines():
            s = line.strip()
            for mk in _MUTANT_MARKERS:
                if s.startswith(mk):
                    found.append("%s: %s" % (rel, s))
                    break
    return found


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--target", default="", help="只为这个测试文件跑全部变异")
    ap.add_argument("-v", "--verbose", action="store_true")
    args = ap.parse_args()

    # ★★ 开机自检：上几轮被强杀时可能把变异体留在源码里（2026-12-06 事故）。
    #   发现了就直接拒绝运行 —— 在变异体上跑变异测试，结论全是假的，
    #   而且它可能已经被提交/部署出去了。
    _leftovers = _scan_mutants()
    if _leftovers:
        print("❌ 源码里发现变异体残留，拒绝运行：")
        for _x in _leftovers:
            print("   · %s" % _x)
        print("")
        print("   多半是上一次变异闸被中途杀掉、还原没执行。请先执行：")
        print("     git checkout -- <上面列出的文件>")
        print("   然后确认这些文件没有被 commit / 部署过。")
        return 2

    # 先确认基线是绿的：基线不绿时所有「抓住」结论都不可信
    print("=" * 78)
    print("变异测试门禁")
    print("=" * 78)
    _purge_pycache()
    targets = sorted({m[5] for m in MUTATIONS})
    for t in targets:
        rc, out = _run_test(t)
        kind, why = _verdict(rc, out)
        status = "✅ 基线绿" if rc == 0 else "❌ 基线不绿"
        print("%-46s %s  (%s)" % (t, status, why if rc else "全部通过"))
        if rc != 0:
            print("    ⚠ 基线不绿时，「抓住」的结论不可信 —— 先修基线")
            if args.verbose:
                print(out[-1500:])
            return 1

    results = []
    for name, path, old, new, why, test_file in MUTATIONS:
        if args.target and args.target != test_file:
            continue
        full = os.path.join(ROOT, path)
        with open(full, encoding="utf-8") as f:
            src = f.read()
        if old not in src:
            results.append((name, "无效", "变异点找不到（代码已变），需更新本工具"))
            print("%-34s %s  %s" % (name, "⚠ 无效", "变异点找不到"))
            continue
        if src.count(old) > 1:
            results.append((name, "无效", "变异点出现 %d 次，无法唯一定位"
                            % src.count(old)))
            print("%-34s %s  %s" % (name, "⚠ 无效", "变异点不唯一"))
            continue

        backup = src
        try:
            with open(full, "w", encoding="utf-8") as f:
                f.write(src.replace(old, new, 1))
            _purge_pycache()
            rc, out = _run_test(test_file)
            kind, detail = _verdict(rc, out)
        finally:
            with open(full, "w", encoding="utf-8") as f:
                f.write(backup)
            _purge_pycache()
            # ★★ 2026-12-06 事故：finally 挡不住**进程被强杀**。
            #   那天几轮闸门被中途杀掉，还原没执行，变异体（if False:）留在了
            #   ai_trader/account/ledger_settler.py 里 —— 而我只看了「全部抓住」，
            #   于是把它**提交进 HEAD 并部署到生产**。
            #   还原之后必须自己验一遍：文件真的回到原样了吗？
            try:
                with open(full, encoding="utf-8") as f:
                    now_src = f.read()
            except OSError:
                now_src = None
            if now_src != backup:
                print("")
                print("❌ 还原失败：%s 的内容与变异前不一致。" % path)
                print("   变异体可能还在代码里 —— 请立刻 git checkout 该文件，"
                      "并检查有没有提交/部署过。")
                return 2

        results.append((name, kind, detail))
        mark = {"抓住": "✅ 抓住", "存活": "❌ 存活", "无效": "⚠ 无效"}[kind]
        print("%-34s %s  %s" % (name, mark, detail))
        print("%-34s    %s" % ("", why))
        if args.verbose:
            print("\n".join(out.splitlines()[-12:]))

    print("-" * 78)
    caught = [r for r in results if r[1] == "抓住"]
    alive = [r for r in results if r[1] == "存活"]
    invalid = [r for r in results if r[1] == "无效"]
    print("抓住 %d / 存活 %d / 无效 %d（共 %d）"
          % (len(caught), len(alive), len(invalid), len(results)))
    # ★★ 2026-12-06（T163 时撞见）：指定 --target 却没有匹配的锚点时，
    #   结果是「共 0」，而下面的判据只看 alive/invalid —— 于是打印
    #   「✅ 全部变异都被抓住」。那是**空跑的门禁**：什么都没测，报全绿。
    #   这正是交接文档第 6 类，也是这个仓库反复吃亏的类型。
    if not results:
        print("❌ 选中 0 个变异（--target=%s）：什么都没测，不能算通过"
              % (args.target or "全部"))
        print("   多半是锚点里的 test_file 写错、或这个文件还没有锚点。")
        return 1
    if alive:
        print("❌ 存活 = 这些代码没有测试在守：")
        for name, _, detail in alive:
            print("   · %s：%s" % (name, detail))
        return 1
    if invalid:
        print("⚠ 无效结果不算通过：")
        for name, _, detail in invalid:
            print("   · %s：%s" % (name, detail))
        return 1
    print("✅ 全部变异都被抓住：删掉任一行，对应的测试立刻变红")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

# -*- coding: utf-8 -*-
"""后台：总览 / 区间演化 / 仓位配置（带登录）。

为什么挂在 /admin/* 而不是直接占掉 /
-------------------------------------
现有 /、/range、/config 是免登录的只读快速查看页（靠 ?token=），
运维正靠它看行情。把根路径换掉会让它们当场失效。
所以后台先独立挂在 /admin，两者并存；确认后台够用了再把根路径指过来。
这样"加东西"和"换东西"分两步，出问题能退回。

数据全部从 current_app.config 取（create_app 注入的那几个），
不在这个模块里重新开库——避免又出现"两个连接、两套口径"。
"""
from __future__ import annotations

import logging

from flask import (Blueprint, current_app, redirect, render_template, request,
                   session, url_for)

from . import strategy_doc
from .auth import login_required

logger = logging.getLogger(__name__)

dash_bp = Blueprint("dash", __name__, url_prefix="/admin")


def _pack_url():
    """数据包端点的完整路径。用 url_for 而不是手写字符串：
    蓝图前缀改了这里会自动跟上，手写就会静默 404。"""
    return url_for("live.pack_api")


def _cfg(name):
    return current_app.config.get(name)


@dash_bp.get("/")
@login_required
def home():
    """总览：把"现在值不值得看"的几件事摆在一屏。"""
    feed = _cfg("FEED")
    tdb = _cfg("TDB")
    guard = _cfg("GUARD")
    cfd = _cfg("CFG")

    snap = {}
    try:
        snap = feed.snapshot() if feed is not None else {}
    except Exception as e:
        logger.warning("总览取快照失败: %s", str(e)[:100])

    cards = []
    if cfd is not None:
        cards = cfd.sizing_preview() if hasattr(cfd, "sizing_preview") else []
    return render_template("dash_home.html", snap=snap, cards=cards,
                           cfg=cfd, guard=guard, tdb=tdb,
                           pack_url=_pack_url(), default_interval="3m")


@dash_bp.get("/live")
@login_required
def live_page():
    """准实时行情独立页。

    内容已并入总览（导航里不再单独列出），但路由保留：
    旧书签和外部直链不至于 404。两处共用同一份模板片段，不会分叉。
    """
    return render_template("dash_live.html",
                           pack_url=_pack_url(), default_interval="3m")


@dash_bp.get("/live-rounds")
@login_required
def live_rounds_page():
    """真实持仓：最近 20 单的账与评分。

    数据只来自 live_rounds（由交易所 userTrades 还原），
    不读 trades 表——两套账各自独立，对不上才有信息。
    """
    tdb = _cfg("TDB")
    limit = 20
    rounds, summary, err = [], {}, ""
    if tdb is None:
        err = "交易库未注入"
    else:
        try:
            rounds = tdb.recent_live_rounds(limit)
            summary = tdb.live_rounds_summary(limit)
        except Exception as e:
            logger.warning("读真实持仓失败: %s", str(e)[:160])
            err = "读取失败：%s" % str(e)[:160]
    return render_template("dash_live_rounds.html", rounds=rounds,
                           summary=summary, err=err, limit=limit)


@dash_bp.get("/range")
@login_required
def range_page():
    token = ""
    cfd = _cfg("CFG")
    if cfd is not None:
        token = getattr(cfd.web, "auth_token", "") or ""
    return render_template("dash_range.html", token=token)


@dash_bp.get("/strategy")
@login_required
def strategy_page():
    """策略树：三条 pending 策略的完整逻辑（背景 / 判据 / 定价 / R / 闸门）。

    内容源在 `strategy_doc.py`，**不写在这个文件里**：那里标注了每一节的
    真实 `文件:行号`，后续接可探索图谱时节点 id 也复用同一份定义。
    """
    return render_template("dash_strategy.html", **strategy_doc.build_context())


@dash_bp.post("/config")
@login_required
def config_save():
    settings = _cfg("SETTINGS")
    cfd = _cfg("CFG")
    if settings is None or cfd is None:
        return render_template("dash_config.html", error="配置存储未注入",
                               settings={}, derived=None), 503
    try:
        capital = float(request.form.get("capital", ""))
        risk = float(request.form.get("risk_pct", ""))
        lev = float(request.form.get("leverage", ""))
    except (TypeError, ValueError):
        return render_template("dash_config.html",
                               error="三个参数都要填数字",
                               settings=settings.sizing(),
                               derived=settings.preview(
                                   settings.sizing()["sizing.capital"],
                                   settings.sizing()["sizing.risk_pct"],
                                   settings.sizing()["sizing.leverage"])), 400
    # ★ 惊喜K线阈值：表单里有就校验，没有就不动（可选字段）。
    surprise_raw = (request.form.get("surprise_pts") or "").strip()
    if surprise_raw:
        ok3, why3 = settings.set_surprise(surprise_raw)
        if not ok3:
            return render_template("dash_config.html", error=why3,
                                   settings=settings.sizing(),
                                   strategy_pts=settings.strategy(),
                                   derived=settings.preview(capital, risk, lev)), 400
    ok, why = settings.set_sizing(capital, risk, lev)
    if not ok:
        # 原样把理由显示出来，不静默取整、不静默夹紧
        return render_template("dash_config.html", error=why,
                               settings=settings.sizing(),
                               strategy_pts=settings.strategy(),
                               derived=settings.preview(capital, risk, lev)), 400
    settings.apply_to(cfd.trading)
    logger.info("后台改仓位参数: %.2fU / %.2f%% / %.1fx / 惊喜K线 %s点",
                capital, risk, lev, settings.strategy()["strategy.surprise_pts"])
    d = settings.preview(capital, risk, lev)
    return render_template("dash_config.html", saved="已保存并立即生效",
                           settings=settings.sizing(),
                           strategy_pts=settings.strategy(), derived=d)


@dash_bp.get("/config")
@login_required
def config_page():
    settings = _cfg("SETTINGS")
    if settings is None:
        return render_template("dash_config.html", error="配置存储未注入",
                               settings={}, derived=None), 503
    s = settings.sizing()
    d = settings.preview(s["sizing.capital"], s["sizing.risk_pct"],
                         s["sizing.leverage"])
    return render_template("dash_config.html", settings=s,
                           strategy_pts=settings.strategy(), derived=d)
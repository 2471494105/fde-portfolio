#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""分页取数接口 + 客户端三页。

接口是第三条取数路，信号最弱的一条；客户端页面挂在同一个进程上，
不是另造一份假数据——页面上看到的每个数字，都是 ro_reader 从这个库里读出来的。
"""
from __future__ import annotations

import os
import time
from datetime import date, datetime
from pathlib import Path
from typing import Any

import psycopg
from fastapi import FastAPI, Query, Request, Response
from fastapi.staticfiles import StaticFiles
from psycopg.rows import dict_row

try:  # uvicorn api.app:app
    from . import demo, logs, obs, problems
except ImportError:  # 直接 python api/app.py 的旧用法
    import demo  # type: ignore
    import logs  # type: ignore
    import obs  # type: ignore
    import problems  # type: ignore

DSN = os.environ.get(
    "FDE_CLIENT_RO_DSN",
    "postgresql://ro_reader:roreader2026pw@localhost:5432/fde_client",
)

# 集合名 -> (表名, 排序键, 可搜索列)
TABLES = {
    "devices": ("md_device", "equip_no", ("equip_no", "prod_line", "work_station", "lamp_type")),
    "defect_records": ("biz_defect_record", "rec_id", ("rec_id", "equip_no", "defect_name", "lot_no", "judge")),
    "work_orders": ("biz_work_order", "wo_no", ("wo_no", "equip_no", "station_no", "state", "stage_id")),
    "remediation_orders": (
        "gov_remediation_order",
        "rm_no",
        ("rm_no", "contract_id", "table_name", "field_name", "owner", "state"),
    ),
    "check_runs": ("gov_check_run", "ran_at", ("check_id", "status", "dataset")),
    # 中控台读的是事件，不是原始判据输出：页面不重算判据，避免出现第二套口径
    "alerts": ("gov_alert", "last_seen", ("title", "check_id", "state", "owner", "severity", "kind")),
    # 常见问题目录：客户侧的类别清单（页面用它回答「这台库一共有多少种毛病」）
    "issue_catalog": ("gov_issue_catalog", "sort_no", ("issue_id", "name", "check_id", "owner")),
    # 报警闭环那一类（判据 L）要能按 equip_no / 编号翻到原始行：明细页的「目标数据」跳这里
    "alarms": ("biz_alarm", "alarm_id", ("alarm_id", "equip_no", "code", "level")),
}

# 台账类视图按时间倒序：翻到第一页就是最近的运行，而不是最老的
DESC = {"check_runs", "alerts"}

app = FastAPI(title="Mock MES Read API", version="3.0", description="第三条取数路：分页接口 + 客户端 + 观测")

# 进程启动时刻：/ping 用它答「这个进程活了多久」。
# 重启循环里 uptime 一直是个位数秒，比报警本身更早暴露问题。
_BOOT_TS = time.time()

# 探针路径不进指标样本：探针有自己的固定节奏（5 s 一次 = 一天 1.7 万条），
# 混进 p50/p95 会把「接口快不快」变成「探针快不快」。
# /v1/obs 同理——读指标不能污染指标。
_PROBE_PATHS = ("/ping", "/healthz")


@app.middleware("http")
async def observe(request: Request, call_next):
    """每个请求记一条样本；探针路径与 /v1/obs 自己不记。"""
    t0 = time.perf_counter()
    response = await call_next(request)
    ms = (time.perf_counter() - t0) * 1000
    path = request.url.path
    # 观测面自己的读请求不进样本：它们答的是「页面怎么画」，不是「客户接口快不快」。
    # 一次 /v1/logs 要扫几十个文件，混进 p95 会让页面一打开就把自己的指标抬高。
    if not (path.startswith(("/v1/obs", "/v1/logs")) or path in _PROBE_PATHS):
        obs.record(path, response.status_code, ms)
    response.headers["X-Resp-Ms"] = f"{ms:.1f}"
    return response


@app.get("/ping")
def ping():
    """存活探针：不碰库、不碰任何外部依赖，只证明进程还能响应。

    和 /healthz 的区别不是「两个端点」，是两件不同的事：
    /ping 失败 → 重启进程；/healthz 失败 → 摘流量但不重启。
    库挂了的时候进程是健康的，重启它不解决任何问题，只会把一次故障变成一串重启。
    """
    return {"ok": True, "uptime_s": round(time.time() - _BOOT_TS, 1)}


def _probe_connect(dsn: str, timeout: int = 2):
    """探针专用连接：连不上必须尽快 503，不能比探针周期还慢。

    不带 connect_timeout 时，目标端口被防火墙丢掉（不是 RST）会一直挂着，
    编排器看到的是「探针超时」而不是「库不可用」——两种故障的处理完全不同，
    readiness 该做的是立刻 503 摘流量，而不是把探针线程也一起卡死。
    DSN 自己写了 connect_timeout 就不覆盖：客户的连法优先。
    """
    kw = {} if "connect_timeout" in dsn else {"connect_timeout": timeout}
    return psycopg.connect(dsn, **kw)


def _deep_layers() -> dict:
    """三层一次答全：就绪 / 数据新鲜度 / 判据有没有在跑、跑成了什么。

    判据静默和数据问题**都不进 503**：库能读、接口能答，摘流量只会让客户看不到「哪儿脏」。
    数据脏是业务告警，可用性故障是运维事件——处理人和处理方式都不一样的两种事，
    混成一个状态码，等于让客户的监控系统替你选责任人。

    新鲜度按登记表分两类：`static: true` 的表是 2026-11 的静态种子，
    任何 24 小时阈值都必然判陈旧，那是样本身份决定的，不是客户数据漂了。
    只有 `static: false`（现在只有 gov_check_run）的陈旧才算信号。
    这条不是这里发明的，是 freshness_map.json 里写下的口径。
    """
    fresh = obs.freshness(DSN)
    runs = obs.runs(DSN, limit=50)
    silent = [c["check_id"] for c in runs["checks"] if c.get("silent")]
    worst = max((c["hours_since"] for c in runs["checks"]), default=None)

    latest_status: dict[str, str] = {}
    for r in runs["recent"]:
        latest_status.setdefault(r["check_id"], r["status"])
    red = sorted(k for k, v in latest_status.items() if v in ("fail", "error"))

    static_of = {t["table"]: bool(t.get("static")) for t in fresh["tables"]}
    stale_signal = [t for t in fresh["stale"] if not static_of.get(t, True)]
    stale_static = [t for t in fresh["stale"] if static_of.get(t, True)]

    degraded = bool(silent or red or stale_signal)
    return {
        "verdict": "degraded" if degraded else "ok",
        "alerts_needed": bool(silent or red or stale_signal),
        "freshness": {
            "threshold_hours": fresh["threshold_hours"],
            "stale_signal": stale_signal,
            "stale_static": stale_static,
            "future": fresh["future"],
            "checked_tables": len(fresh["tables"]),
        },
        "checks": {
            "threshold_hours": runs["threshold_hours"],
            "silent": silent,
            "latest_red": red,
            "last_status": latest_status,
            "worst_hours_since": worst,
            "known_checks": len(runs["checks"]),
        },
    }


@app.get("/healthz")
def healthz(response: Response, deep: bool = False):
    """就绪探针：能取数才算活着。分开「进程在」与「库连得上」两件事。

    `?deep=1` 一次答全三层：readiness（库连不连得上）、新鲜度（数据多旧）、
    判据（巡检还在不在跑）。给外部监控抓一次就够，不用它去打开你的页面。
    """
    t0 = time.perf_counter()
    try:
        with _probe_connect(DSN) as conn:
            conn.execute("select 1").fetchone()
    except Exception as e:
        response.status_code = 503
        return {"status": "down", "reason": f"{type(e).__name__}: {e}"}
    out = {"status": "ok", "db_ms": round((time.perf_counter() - t0) * 1000, 1)}
    if deep:
        out.update(_deep_layers())
    return out


@app.get("/v1/obs/summary")
def obs_summary(response: Response):
    """三件事一次取全：接口指标 / 数据新鲜度 / 判据运行。"""
    try:
        return {
            "api": obs.api_snapshot(),
            "freshness": obs.freshness(DSN),
            "runs": obs.runs(DSN),
            "generated_at": datetime.now().isoformat(sep=" ", timespec="seconds"),
        }
    except Exception as e:
        response.status_code = 503
        return {"status": "down", "reason": f"{type(e).__name__}: {e}"}


@app.get("/v1/obs/api")
def obs_api():
    return obs.api_snapshot()


@app.get("/v1/obs/freshness")
def obs_freshness():
    return obs.freshness(DSN)


@app.get("/v1/obs/runs")
def obs_runs(limit: int = Query(20, ge=1, le=200)):
    return obs.runs(DSN, limit=limit)


@app.get("/v1/logs/patrol")
def logs_patrol(day: str = Query("", pattern=r"^$|^\d{8}$"),
                limit: int = Query(14, ge=1, le=60)):
    """巡检日志 → 每一轮的结构：谁在什么时候跑、几红几绿、推了几条、exit 几、花了多久。

    另带 `unparsed`：认不出的原文行。它通常是空的——一旦不是空的，说明脚本输出了
    新格式而解析器没跟上，这时候页面必须能看见那几行，而不是显示「这轮没红」。
    """
    return logs.patrol(day=day, limit=limit)


@app.get("/v1/logs/trace")
def logs_trace(limit: int = Query(20, ge=1, le=100), q: str = Query("", max_length=32)):
    return logs.traces(limit=limit, q=q)


@app.get("/v1/logs/daily")
def logs_daily(days: int = Query(7, ge=1, le=60)):
    """按天汇总诊断轨迹：几条 / 多少 token / 总耗时 / 几条出错。

    「今天花了多少」是运维第一个问的问题，但它不该以把 785 份轨迹读全为代价：
    只读每份文件的头一行与尾 4 KB（`run_start.model` + `run_end`）。
    """
    return logs.daily(days=days)


@app.get("/v1/logs/trace/{run_id}")
def logs_trace_one(run_id: str, response: Response):
    res = logs.trace(run_id)
    if res is None:
        # 不合白名单（含 `../`）一律 404，不给「你到底想看什么」的提示
        response.status_code = 404
        return {"detail": "no such run: %s" % run_id[:64]}
    return res


def jsonable(v: Any) -> Any:
    # date 与 datetime 都走这里，但 isoformat(sep=) 只认 datetime / time，
    # 纯日期列（install_dt）传 sep 会 TypeError —— 两条分支必须分开。
    if isinstance(v, datetime):
        return v.isoformat(sep=" ")
    if isinstance(v, date):
        return v.isoformat()
    return v


@app.get("/v1/{name}")
def list_rows(
    name: str,
    request: Request,
    response: Response,
    page: int = Query(1, ge=1),
    size: int = Query(20, ge=1, le=500),
    q: str = Query("", max_length=64),
    view: str = Query("full", pattern="^(full|thin)$"),
    omit_null: int = Query(0, ge=0, le=1),
):
    if name not in TABLES:
        response.status_code = 404
        return {"detail": "unknown collection: %s" % name}
    table, key, searchable = TABLES[name]
    offset = (page - 1) * size

    where, params = "", []
    if q.strip():
        clauses = ["%s::text ilike %s" % (c, "%s") for c in searchable]
        where = "where " + " or ".join(clauses)
        params = ["%%%s%%" % q.strip()] * len(searchable)

    with psycopg.connect(DSN, row_factory=dict_row) as conn:
        total = conn.execute("select count(*) as n from %s %s" % (table, where), params).fetchone()["n"]
        order = "desc" if name in DESC else "asc"
        rows = conn.execute(
            "select * from %s %s order by %s %s limit %d offset %d" % (table, where, key, order, size, offset),
            params,
        ).fetchall()

    items = []
    for r in rows:
        item = {k: jsonable(v) for k, v in r.items()}
        if view == "thin":
            item = {k: v for k, v in item.items() if k not in ("work_station", "lot_no", "is_ok")}
        if omit_null:
            item = {k: v for k, v in item.items() if v is not None}
        items.append(item)

    links = []
    base = str(request.url).split("?")[0]
    qs = "size=%d&view=%s&omit_null=%d&q=%s" % (size, view, omit_null, q)
    if page > 1:
        links.append('<%s?page=%d&%s>; rel="prev"' % (base, page - 1, qs))
    if offset + len(items) < total:
        links.append('<%s?page=%d&%s>; rel="next"' % (base, page + 1, qs))
    if links:
        response.headers["Link"] = ", ".join(links)
    response.headers["X-Total-Count"] = str(total)

    return {"page": page, "size": size, "view": view, "total": total,
            "keys": sorted(items[0].keys()) if items else [], "items": items}


@app.get("/v1/problem/{alert_id}")
def problem(alert_id: int, response: Response,
            size: int = Query(50, ge=1, le=200), page: int = Query(1, ge=1)):
    """一条事件 → 它点到的那几行。只按编号回查，不重算判据（口径在 problems.py）。"""
    try:
        res = problems.problem(DSN, alert_id, size=size, page=page)
    except Exception as e:
        response.status_code = 503
        return {"status": "down", "reason": f"{type(e).__name__}: {e}"}
    if not res:
        response.status_code = 404
        return {"detail": "no such alert: %s" % alert_id}
    return res


@app.get("/v1/problem/{alert_id}/export.csv")
def problem_export(alert_id: int, response: Response):
    """一条事件 → 待处置清单（CSV）。**只导出，不写回。**

    为什么只有导出、没有「认领」按钮：关闭只认同一道判据复跑归零，不认人点一下。
    这张表给人拿去分工干活，能不能销账由判据下一轮说了算。
    """
    import csv
    import io
    import json as _json

    res = problems.problem(DSN, alert_id, size=200, page=1)
    if res is None:
        response.status_code = 404
        return {"detail": "no such alert: %s" % alert_id}

    # 一条事件的编号可能超过 200（工位归属 362 条），按页取全，不截断
    groups = res["groups"]
    for g in groups:
        page = 1
        while len(g["rows"]) < g["matched"] and page < 20:
            page += 1
            nxt = problems.problem(DSN, alert_id, size=200, page=page)
            if nxt is None:
                break
            g2 = next((x for x in nxt["groups"] if x["table"] == g["table"]), None)
            if g2 is None or not g2["rows"]:
                break
            g["rows"].extend(g2["rows"])

    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["事件编号", "判据", "类别", "严重度", "事件标题", "负责人", "先做这一步",
                "目标表", "定位键", "定位值", "改哪一栏", "该行原值(JSON)", "台账run", "判据跑的时间"])
    a, i, run = res["alert"], res["issue"], (res["run"] or {})
    for g in groups:
        for row in g["rows"]:
            w.writerow([
                a["alert_id"], a["check_id"], a["issue_short"] or (i["short"] or ""),
                a["severity"], a["title"], a["owner"] or (i["owner"] or ""),
                a["first_step"] or (i["first_step"] or ""),
                g["label"], g["key"], row.get(g["key"]), g["fix"] or "",
                _json.dumps({k: row.get(k) for k in g["cols"]}, ensure_ascii=False, default=str),
                run.get("run_id"), run.get("ran_at"),
            ])

    body = ("\ufeff" + buf.getvalue()).encode("utf-8")
    fname = "action-list-alert-%d.csv" % alert_id
    response.headers["Content-Disposition"] = 'attachment; filename="%s"' % fname
    return Response(content=body, media_type="text/csv; charset=utf-8")


STATIC = Path(__file__).resolve().parent / "static"
app.mount("/app", StaticFiles(directory=str(STATIC), html=True), name="app")


@app.get("/console", include_in_schema=False)
def console():
    """中控台与作业页同一个进程、同一个端口、同一套只读账号：不另开服务。"""
    from fastapi.responses import FileResponse

    return FileResponse(STATIC / "console.html")


@app.get("/problem", include_in_schema=False)
def problem_page():
    """明细页：从中控台上点一条事件进来，看到具体哪几行、值的原样、该改哪一栏。"""
    from fastapi.responses import FileResponse

    return FileResponse(STATIC / "problem.html")


@app.get("/demo", include_in_schema=False)
def demo_page():
    """答辩控制台：同端口开一个新窗口，按钮跑 fde 侧既有脚本。

    只在本机、只走白名单、一次只跑一个；客户环境设 `FDE_DEMO_OFF=1` 整页关掉。
    它本身不写客户库——8021 的读面仍是 `ro_reader`（`DOC-79`）。
    """
    from fastapi.responses import FileResponse

    return FileResponse(STATIC / "demo.html")


@app.post("/demo/api/run/{action}")
def demo_run(action: str, request: Request, response: Response):
    code, body = demo.start(
        action,
        request.client.host if request.client else None,
        request.headers.get("x-demo-token"),
    )
    response.status_code = code
    return body


@app.get("/demo/api/state")
def demo_state():
    """三盏灯：在开事件数、最近一次巡检、当前动作。只读，不重算判据。"""
    return demo.snapshot(DSN)


@app.get("/demo/api/log")
def demo_log(since: int = Query(0, ge=0)):
    return demo.log_since(demo.RUN["log"], since)
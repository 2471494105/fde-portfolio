"""Web 界面：FastAPI + 单页 HTML，无前端框架、无外部 CDN，断网也能演示。

四个接口：
- POST /api/diagnose  跑一轮，返回结论 + 轨迹摘要 + thread_id
- GET  /api/runs      列出历史轨迹
- GET  /api/runs/{id} 取某次运行的完整事件序列（回放用）
- GET  /api/data-health 数据面判据的最近一轮（K-19，2026-12-12 加）

为什么第四个必须存在：这一页原先只显示「诊断跑了几轮」，`gov_check_run` 一行都没上过页面。
K-14 的第五态 `skipped`、K-16 的红黄分列、K-18 的 `reason` 正交、K-13 的语料身份，
全都只写不读——`runlog.STATUSES` 的注释里那句失效条件（「下游一处都不显示 skipped，
它就是只进不出的死状态」）指的就是这里。

多轮怎么走：前端在 localStorage 里存一个 session_id，每次请求带上，
后端原样当 thread_id 传给图。没有它就开一次性会话——所以刷新页面不丢会话，
点"新会话"只是换一个 uuid。

身份：四个 `/api/*` 接口都挂了 `app.auth` 的依赖（看轨迹要任一角色，发起诊断要
质量/值班）。首页 `/` 不拦——页面本身没有数据，拦了只会让人看不到 401 的原因。
本地演示用 `FDE_AUTH=off`（`scripts/start.ps1` 会显式设置），生产默认 gateway。

并发：两个诊断接口另挂 `_thread_guard`（`app.thread_lock`）：同一个 session_id
同时只允许一轮在跑，第二个请求立即 409，不排队——状态持久化和互斥都在同一个
PostgreSQL 里，进程崩了锁跟着会话一起释放。
"""

import json
import re
import time
from pathlib import Path
from typing import Iterator

from fastapi import Depends, FastAPI, HTTPException
from fastapi.responses import FileResponse, StreamingResponse
from pydantic import BaseModel

from app import auth, trace
from app.thread_lock import ThreadLock, try_lock
from app.auth import Identity, require
from app.graph.build import build_graph, result_event, run
from app.graph.llm import BASE_URL, MODEL, PROVIDER
from app.graph.persistence import new_thread_id
from app.entry.labels import _brief, tool_cn
from app.entry.stream import iter_events
from app.meta import stamp as _stamp

STATIC = Path(__file__).resolve().parent / "static"

# 进程指纹（F7，2026-12-02）：import 时算一次，不是每次请求现算。
# 现算读到的是磁盘上最新的代码——一个跑着旧代码的进程也会报出新 hash，
# 那正好把"这个页面是哪一版"藏起来。附 code_hash 与 commit，排障时能直接对上报告。
_START_STAMP = _stamp()
_START_TS = time.strftime("%Y-%m-%d %H:%M:%S")

# 只允许这两类标识符，顺便挡掉 ../../ 这类路径拼接
_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,80}$")

app = FastAPI(title="视觉检测设备故障诊断 Agent", version="1.0")


class DiagnoseIn(BaseModel):
    msg: str
    session_id: str | None = None


def _thread_guard(req: DiagnoseIn) -> Iterator[ThreadLock]:
    """会话级并发闸（DOC-90）。

    抢不到就立刻 409，不排队：第二个请求该看到"这个会话正在跑"，而不是等 120 s
    才发现自己是第 41 个。用 yield 依赖是为了让释放点在响应结束之后——流式接口
    也一样（SSE 跑完才解锁），客户端中途断开也会走到 finally。

    依赖在路由体之前执行，所以锁定发生在 `run()` 之前；`_validate` 之后 400 的
    请求也会走 finally 释放，不会占着锁。
    """
    sid = (req.session_id or "").strip() or None
    try:
        lock = try_lock(sid)
    except Exception as exc:  # 闸所在库连不上，宁可拒绝也不假装放行
        raise HTTPException(503, f"并发闸不可用（PostgreSQL 连不上）：{exc}")
    if not lock.ok:
        raise HTTPException(409, "这个会话正在跑（同一 session_id 已在执行），等它结束或点「新会话」")
    try:
        yield lock
    finally:
        lock.release()


_thread_guard.is_thread_dependency = True


@app.get("/health")
def health():
    """进程指纹：这个 8020 跑的是哪一版代码。

    不加鉴权：它不返回业务数据，只返回文件 hash 与 commit——而"页面是不是旧版"
    这件事，恰恰要在 401 之前就能看见（鉴权模式没配对时 `/` 照常 200，很容易
    以为部署好了，实际跑的是老进程）。
    """
    return {"service": "web", "since": _START_TS,
            "auth_mode": auth.mode(), "stamp": _START_STAMP}


@app.get("/")
def index():
    # 加 no-cache：改了前端页面，浏览器拿旧缓存会让人以为改没生效（实测踩过）
    return FileResponse(STATIC / "index.html", media_type="text/html; charset=utf-8",
                        headers={"Cache-Control": "no-cache, must-revalidate"})


@app.get("/api/whoami")
def whoami(ident: Identity = Depends(require(*auth.READ_ROLES))):
    """我是谁：演示时用来把「401 / 403 / 200」三种状态当场翻给客户看。

    也是排障入口——现场若页面报 401，先看这里的 mode 是不是没设成 off。
    """
    return ident.as_dict()


def _validate(req: DiagnoseIn) -> str | None:
    """输入校验，两个接口共用——流式版单独写一份迟早会和同步版走偏。"""
    if not req.msg.strip():
        raise HTTPException(400, "输入不能为空")
    if len(req.msg) > 2000:
        raise HTTPException(400, "输入过长（上限 2000 字）")
    sid = (req.session_id or "").strip() or None
    if sid and not _ID_RE.match(sid):
        raise HTTPException(400, "session_id 不合法")
    return sid


@app.post("/api/diagnose", dependencies=[Depends(_thread_guard)])
def diagnose(req: DiagnoseIn, ident: Identity = Depends(require(*auth.RUN_ROLES))):
    sid = _validate(req)
    state = run(req.msg, thread_id=sid)
    # 第三个出口，原来也手抄了一份，和 Web 流式那帧早就对不上：
    # 这里没有 stop_reason / check_rounds / device_ids / slots 也不全。
    # 公共字段统一从 result_event 取——final 出去时已经是序列化好的字符串，
    # 前端拿到的形态和以前一致。
    return {
        **result_event(state),
        "evidence": _brief(state.get("evidence", [])),
        "trace_id": state.get("trace_id", ""),
        "thread_id": state.get("thread_id", ""),
    }


def _frame(obj) -> str:
    return "data: " + json.dumps(obj, ensure_ascii=False, default=str) + "\n\n"


def _sse(msg: str, sid: str | None):
    """SSE 编码层：帧由 app.entry.stream.iter_events 统一产出。

    抽层前（DOC-37 W1）这里既取图事件、又拼 SSE、还要为 Starlette 的线程池
    补 contextvar（每次 next 前重新 activate）；抽层后只剩 "data: {json}" 这一层编码。
    改造前抓过基线：22 帧（open + 9 组 node_start/node_end + done），改造后逐项对齐。
    """
    for frame in iter_events(msg, sid):
        yield _frame(frame)

@app.post("/api/diagnose/stream", dependencies=[Depends(_thread_guard)])
def diagnose_stream(req: DiagnoseIn, ident: Identity = Depends(require(*auth.RUN_ROLES))):
    sid = _validate(req)
    return StreamingResponse(
        _sse(req.msg, sid),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@app.get("/api/data-health")
def data_health(ident: Identity = Depends(require(*auth.READ_ROLES))):
    """数据面判据：每个 check_id 的最近一轮 + 「未跑过」的行（K-19）。

    只读，且只读取侧（`app/ds/board.py`）：这一层不改任何写侧，也不在这里算新口径——
    档位、件数、没判、静默四件事的定义都在 `board` 里写死了，页面只负责显示。

    读不到库时返回 503 而不是空列表：空列表在页面上长得跟「一条判据都没问题」一样，
    那正是这一批改动要消灭的那类假绿。
    """
    from app.ds import board as _board

    try:
        return _board.board()
    except Exception as exc:
        raise HTTPException(503, f"台账读不到：{type(exc).__name__}: {exc}")


@app.get("/api/runs")
def runs(ident: Identity = Depends(require(*auth.READ_ROLES))):
    items = []
    for p in trace.list_runs()[:30]:
        ev = trace.load(p)
        head = next((x for x in ev if x["event"] == "run_start"), {})
        end = next((x for x in ev if x["event"] == "run_end"), {})
        res = next((x for x in ev if x["event"] == "result"), {})
        items.append({
            "id": p.stem,
            "msg": head.get("user_msg", ""),
            "elapsed_ms": end.get("elapsed_ms", 0),
            "tokens": end.get("tokens_total", 0),
            # 流式接口不记 token（模型 usage 在节点内部，debug 事件不携带），
            # 前端要靠 note 区分"确实是 0"和"没记录"
            "note": head.get("note", ""),
            "steps": res.get("steps", 0),
            "blocked": res.get("blocked", []),
            "misquoted": res.get("misquoted", []),
        })
    return {"runs": items}


@app.get("/api/runs/{run_id}")
def run_detail(run_id: str, ident: Identity = Depends(require(*auth.READ_ROLES))):
    # 原来是直接拼路径，只靠 .jsonl 后缀和 exists() 兜着；这里收紧成白名单
    if not _ID_RE.match(run_id):
        raise HTTPException(400, "run_id 不合法")
    p = trace.RUNS_DIR / f"{run_id}.jsonl"
    if not p.exists():
        raise HTTPException(404, "轨迹不存在")
    evs = trace.load(p)
    # 轨迹页是给人回看的：工具名补一份中文，原字段 name 一字不改（审计要对得上原始轨迹）
    for e in evs:
        if e.get("event") == "tool" and e.get("name"):
            e["name_cn"] = tool_cn(e["name"])
        elif e.get("event") == "plan" and e.get("calls"):
            e["calls_cn"] = [tool_cn(c) for c in e["calls"]]
    return {"events": evs}

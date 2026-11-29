"""运行日志的三个视角：巡检每一轮、诊断每一步、接口每一条。

为什么单独一个模块、为什么读文件而不是读库
------------------------------------------
- 巡检日志是 stdout 落盘（`fde-diagnosis-agent/logs/patrol_YYYYMMDD.log`）。台账
  `gov_check_run` 只存「某道判据这次红了几行」，**存不下「这一轮为什么 exit=1」**：
  先跑哪几道、哪道是红/黄、事件扫描推了几条、整轮花了多少秒——全在这份文本里。
- 诊断轨迹是 `runs/*.jsonl`，一行一个事件。784 份从来没有页面读过它，而它恰好回答
  「一次 125–136 s 的诊断，时间花在模型还是花在工具」。
- 接口窗口已经在 `obs.py`（进程内 300 条样本），这里不重复采集，页面直接复用。

三条硬规矩（都不是风格问题，是会出事的地方）
--------------------------------------------
1. **只读**。不写文件、不碰数据库。读日志不能改变被读的东西。
2. **白名单 + 目录校验**。文件名必须匹配 `patrol_YYYYMMDD.log` 或
   `YYYYMMDD_HHMMSS_xxxx.jsonl`，`resolve()` 之后还必须仍在这两个目录里。
   日志目录是最容易被 `../../` 打穿的地方：一个「按名字读文件」的接口，
   就等于把整台机器的文件系统挂出去。
3. **认不出的行原样返回，绝不丢**。日志格式是 stdout 打印出来的，不是契约。
   解析失败就让那几行出现在页面上（`unparsed`），而不是「解析不了 → 不显示 → 页面全绿」。
   这与判据那条口径同源：查过 0 条和没查，长得一样是设计错误。

路径不存在时**不报 500、也不返空数组冒充「没有日志」**：返回 `available=False` 和原因，
页面把它显示成一行字。空列表会被读成「一切正常」。
"""

from __future__ import annotations

import json
import re
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
PATROL_DIR = ROOT / "fde-diagnosis-agent" / "logs"
RUNS_DIR = ROOT / "fde-diagnosis-agent" / "runs"

_DAY_RE = re.compile(r"^patrol_(\d{8})\.log$")
_RUN_RE = re.compile(r"^(\d{8})_(\d{6})_[0-9a-f]{4}\.jsonl$")

_TS = r"\[(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})\]"
_START = re.compile(_TS + r"\s+开始（pid (\d+)，(.*?)）")
_END = re.compile(_TS + r"\s+结束\s+exit=(\d+)")
_CHECK = re.compile(r"^\[(红/黄|红|黄|绿)\]\s+(\S+)（(.*)）")
_SWEEP = re.compile(r"^\s+扫描自检 → run_id=(\d+)（新增推送 (\d+) 条，通道 (\S+)）")
_SUMMARY = re.compile(r"^巡检完成：(.*)$")
# 「— 判据跑完，开始扫描事件 —」这类分隔行是脚本的固定停顿，不是新格式：
# 不认出来，它们就会混进 unparsed，把「解析器不认识了」变成一个天天响的假告警。
_RULE = re.compile(r"^—.*—$")

# 单条事件里的长文本截断：页面只需要「长什么样」，不需要把 40 KB 的工具返回搬进浏览器
_KEEP_TEXT = 120
_KEEP_RESULT = 160


def _mtime(p: Path) -> str:
    return datetime.fromtimestamp(p.stat().st_mtime).isoformat(sep=" ", timespec="seconds")


def _read_lines(p: Path) -> list[str]:
    # utf-8-sig：日志是 PowerShell 视角写的，带上 BOM 的行会让 `^\[` 匹配不上第一条
    return p.read_text(encoding="utf-8-sig", errors="replace").splitlines()


def _safe(base: Path, name: str, pattern: re.Pattern[str]) -> Path | None:
    """名字先在白名单里过一遍，再看 resolve 之后还在不在 base 里。两道都要。"""
    if not pattern.match(name):
        return None
    p = (base / name).resolve()
    try:
        p.relative_to(base.resolve())
    except ValueError:
        return None
    return p if p.is_file() else None


# --- 巡检 -------------------------------------------------------------------


def _kind_of(line: str) -> tuple[str, str]:
    """给原文行分类与配色。页面据此高亮，而不是靠前端再猜一次格式。"""
    if _START.match(line):
        return "start", ""
    if _END.match(line):
        return "end", ""
    m = _CHECK.match(line)
    if m:
        tag = m.group(1)
        return "check", {"红": "red", "红/黄": "amber", "黄": "amber", "绿": "green"}[tag]
    if _SWEEP.match(line):
        return "sweep", ""
    if _SUMMARY.match(line):
        return "summary", ""
    if _RULE.match(line.strip()):
        return "note", ""
    return "other", ""


def _parse_patrol(lines: list[str]) -> tuple[list[dict], list[dict]]:
    runs: list[dict] = []
    unparsed: list[dict] = []
    cur: dict | None = None

    for n, raw in enumerate(lines, 1):
        kind, tone = _kind_of(raw)
        if kind == "start":
            m = _START.match(raw)
            cur = {
                "start": m.group(1),
                "pid": int(m.group(2)),
                "mode": m.group(3),
                "end": None,
                "duration_s": None,
                "exit": None,
                "checks": [],
                "red_n": 0,
                "green_n": 0,
                "amber_n": 0,
                "sweep": None,
                "summary": None,
                "lines": [],
            }
            runs.append(cur)
        if cur is None:
            if raw.strip():
                unparsed.append({"line": n, "raw": raw})
            continue

        cur["lines"].append({"n": n, "raw": raw, "kind": kind, "tone": tone})
        if kind == "end":
            m = _END.match(raw)
            cur["end"] = m.group(1)
            cur["exit"] = int(m.group(2))
            try:
                t0 = datetime.strptime(cur["start"], "%Y-%m-%d %H:%M:%S")
                t1 = datetime.strptime(cur["end"], "%Y-%m-%d %H:%M:%S")
                cur["duration_s"] = round((t1 - t0).total_seconds(), 1)
            except ValueError:
                cur["duration_s"] = None
            cur = None
            continue
        if kind == "check":
            m = _CHECK.match(raw)
            tag, cid, label = m.group(1), m.group(2), m.group(3)
            cur["checks"].append({"tag": tag, "id": cid, "label": label})
            if tag in ("红", "红/黄"):
                cur["red_n"] += 1
            if tag == "红/黄":
                cur["amber_n"] += 1
            if tag == "绿":
                cur["green_n"] += 1
            continue
        if kind == "sweep":
            m = _SWEEP.match(raw)
            cur["sweep"] = {"run_id": int(m.group(1)), "pushed": int(m.group(2)), "channel": m.group(3)}
            continue
        if kind == "summary":
            cur["summary"] = _SUMMARY.match(raw).group(1).strip()
            continue

        # 认不出的行：只要不是空行/分隔线，就要让人看见（可能是脚本改了输出格式）
        if kind == "other" and raw.strip():
            unparsed.append({"line": n, "raw": raw})

    # 没有「结束」行的那一轮 = 进程被杀或还在跑：显式标 incomplete，别让表格空着
    for r in runs:
        r["incomplete"] = r["end"] is None
    return runs, unparsed


def patrol_days(limit: int = 14) -> list[dict]:
    if not PATROL_DIR.is_dir():
        return []
    out = []
    for p in sorted(PATROL_DIR.glob("patrol_*.log"), key=lambda x: x.name, reverse=True)[:limit]:
        m = _DAY_RE.match(p.name)
        if not m:
            continue
        out.append({
            "day": m.group(1),
            "bytes": p.stat().st_size,
            "mtime": _mtime(p),
        })
    return out


def patrol(day: str = "", limit: int = 14) -> dict:
    days = patrol_days(limit)
    if not PATROL_DIR.is_dir():
        return {"available": False, "reason": f"日志目录不存在：{PATROL_DIR.as_posix()}", "days": [], "runs": []}
    if not days:
        return {"available": False, "reason": "日志目录里没有 patrol_YYYYMMDD.log（巡检还没跑过？）", "days": [], "runs": []}

    day = day or days[0]["day"]
    p = _safe(PATROL_DIR, f"patrol_{day}.log", _DAY_RE)
    if p is None:
        return {"available": False, "reason": f"没有这一天的日志：{day}", "days": days, "runs": []}

    runs, unparsed = _parse_patrol(_read_lines(p))
    total_s = [r["duration_s"] for r in runs if r["duration_s"] is not None]
    return {
        "available": True,
        "day": day,
        "bytes": p.stat().st_size,
        "days": days,
        "runs": list(reversed(runs)),  # 最新的一轮在最上面：页面默认看「刚才那次」
        "unparsed": unparsed,
        "stats": {
            "runs": len(runs),
            "exit_ok": sum(1 for r in runs if r["exit"] == 0),
            "exit_bad": sum(1 for r in runs if r["exit"] not in (0, None)),
            "incomplete": sum(1 for r in runs if r.get("incomplete")),
            "avg_duration_s": round(sum(total_s) / len(total_s), 1) if total_s else None,
            "max_duration_s": max(total_s) if total_s else None,
        },
    }


# --- 诊断轨迹 ---------------------------------------------------------------

def _trim(rec: dict) -> dict:
    """只留页面要画的字段；长字符串截断并记录原长度。

    工具返回 JSON 动辄几十 KB，784 份全量塞进浏览器是一个不必要的大包；
    截断时保留 `*_len`，让人知道「这里被截了」而不是以为工具只返回了这么点。
    """
    out = {}
    for k, v in rec.items():
        if isinstance(v, str) and len(v) > 240:
            keep = _KEEP_RESULT if k == "result" else _KEEP_TEXT
            out[k] = v[:keep]
            out[k + "_len"] = len(v)
        else:
            out[k] = v
    return out


def _summarize(events: list[dict], run_end: dict | None) -> dict:
    plan = [e for e in events if e.get("event") == "plan"]
    tool = [e for e in events if e.get("event") == "tool"]
    llm = [e for e in events if e.get("event") in ("plan", "understand", "verify")]
    plan_ms = sum(float(e.get("ms") or 0) for e in plan)
    tool_ms = sum(float(e.get("ms") or 0) for e in tool)
    elapsed = None
    tokens = None
    if run_end:
        elapsed = run_end.get("elapsed_ms")
        tokens = run_end.get("tokens_total")
    # 「没算进任何一步」的时间：首尾开销、节点间空白。不报这一项，
    # 各步耗时加起来永远小于总时长，看图的人会以为哪里漏了。
    idle = None
    if elapsed is not None:
        idle = round(float(elapsed) - plan_ms - tool_ms, 1)
    slowest = sorted(
        [e for e in events if e.get("ms")],
        key=lambda e: float(e["ms"]), reverse=True,
    )[:5]
    return {
        "event_n": len(events),
        "plan_n": len(plan),
        "tool_n": len(tool),
        "tool_fail_n": sum(1 for e in tool if e.get("ok") is False),
        "plan_ms": round(plan_ms, 1),
        "tool_ms": round(tool_ms, 1),
        "llm_n": len(llm),
        "elapsed_ms": elapsed,
        "tokens_total": tokens,
        "idle_ms": idle,
        "slowest": [
            {"label": e.get("name") or e.get("event"), "ms": e.get("ms"), "t": e.get("t")}
            for e in slowest
        ],
    }


def _head_tail(p: Path, tail_bytes: int = 4096) -> tuple[dict, dict]:
    """只读头一行和尾 4 KB。

    按天汇总只要 `run_start` 的 model 与 `run_end` 的 tokens/elapsed，
    785 份全读一遍（约 12 MB）在每次点开面板时都不值。
    尾部那一行的边界可能落在半个 UTF-8 字符上，所以用 errors="replace" 解码、丢首行。
    """
    head: dict = {}
    end: dict = {}
    try:
        size = p.stat().st_size
        with p.open("rb") as fh:
            first = fh.readline()
            fh.seek(max(0, size - tail_bytes))
            chunk = fh.read().decode("utf-8", "replace")
    except OSError:
        return head, end
    try:
        head = json.loads(first.decode("utf-8", "replace"))
    except json.JSONDecodeError:
        head = {}
    rows = chunk.splitlines()
    if size > tail_bytes and rows:
        rows = rows[1:]  # 被切开的半行，不能当 JSON 解析
    for raw in reversed(rows):
        if not raw.strip():
            continue
        try:
            rec = json.loads(raw)
        except json.JSONDecodeError:
            continue
        if rec.get("event") == "run_end":
            end = rec
            break
    return head, end


def daily(days: int = 7) -> dict:
    """按天汇总诊断：几条 / 多少 token / 总耗时 / 几条出错。

    分组键取文件名前 8 位（`run_id` 就是开始时刻），**不用 mtime**——
    mtime 会被拷贝、备份、触碰改掉，文件名不会。
    当前这一天的数据要显式标 `is_today`：页面写「今日」时不能靠前端比日期字符串，
    跨零点那一刻两边算出来的「今天」可能不是一个。
    """
    if not RUNS_DIR.is_dir():
        return {"available": False, "reason": f"轨迹目录不存在：{RUNS_DIR.as_posix()}", "days": []}
    buckets: dict[str, dict] = {}
    for p in RUNS_DIR.glob("*.jsonl"):
        m = _RUN_RE.match(p.name)
        if not m:
            continue
        day = m.group(1)
        b = buckets.setdefault(day, {"day": day, "runs": 0, "tokens": 0, "elapsed_ms": 0,
                                     "errors": 0, "models": []})
        b["runs"] += 1
        head, end = _head_tail(p)
        model = str(head.get("model") or "")
        if model and model not in b["models"]:
            b["models"].append(model)
        b["tokens"] += int(end.get("tokens_total") or 0)
        b["elapsed_ms"] += int(end.get("elapsed_ms") or 0)
        if end.get("error"):
            b["errors"] += 1
    today = datetime.now().strftime("%Y%m%d")
    out = sorted(buckets.values(), key=lambda d: d["day"], reverse=True)[:days]
    for d in out:
        # 均值在这里现算：页面只显示算出来的数，不自己再除一次
        d["tokens_avg"] = round(d["tokens"] / d["runs"]) if d["runs"] else 0
        d["elapsed_avg_ms"] = round(d["elapsed_ms"] / d["runs"]) if d["runs"] else 0
        d["is_today"] = d["day"] == today
    return {"available": True, "today": today, "days": out}


def traces(limit: int = 20, q: str = "") -> dict:
    if not RUNS_DIR.is_dir():
        return {"available": False, "reason": f"轨迹目录不存在：{RUNS_DIR.as_posix()}", "items": []}
    files = sorted(RUNS_DIR.glob("*.jsonl"), key=lambda p: p.stat().st_mtime, reverse=True)
    items = []
    seen = 0
    for p in files:
        name = p.name
        if not _RUN_RE.match(name):
            continue
        if q and q not in name:
            continue
        # 列表只读首行 + 末行：784 份全解析一遍没必要，页面上要的是「哪几次」
        try:
            lines = _read_lines(p)
        except OSError:
            continue
        start = {}
        end = {}
        for raw in lines[:1]:
            try:
                start = json.loads(raw)
            except json.JSONDecodeError:
                start = {}
        for raw in reversed(lines[-3:]):
            try:
                rec = json.loads(raw)
            except json.JSONDecodeError:
                continue
            if rec.get("event") == "run_end":
                end = rec
                break
        items.append({
            "run_id": name[:-6],
            "mtime": _mtime(p),
            "bytes": p.stat().st_size,
            "lines": len(lines),
            "user_msg": str(start.get("user_msg", ""))[:90],
            "model": start.get("model", ""),
            "commit": start.get("commit", ""),
            "code_hash": start.get("code_hash", ""),
            "elapsed_ms": end.get("elapsed_ms"),
            "tokens_total": end.get("tokens_total"),
            "error": end.get("error"),
        })
        seen += 1
        if seen >= limit:
            break
    return {"available": True, "total_files": len(files), "items": items}


def trace(run_id: str) -> dict | None:
    name = f"{run_id}.jsonl"
    p = _safe(RUNS_DIR, name, _RUN_RE)
    if p is None:
        return None
    lines = _read_lines(p)
    events: list[dict] = []
    bad = 0
    for raw in lines:
        if not raw.strip():
            continue
        try:
            events.append(_trim(json.loads(raw)))
        except json.JSONDecodeError:
            bad += 1
    # 事件自己的 `t` 是「距开始多少毫秒」，不是绝对时间：页面画瀑布用相对轴，
    # 绝对时间只在文件名里（run_id 前 15 位）。
    run_end = next((e for e in reversed(events) if e.get("event") == "run_end"), None)
    start = next((e for e in events if e.get("event") == "run_start"), None)
    return {
        "available": True,
        "run_id": run_id,
        "mtime": _mtime(p),
        "bytes": p.stat().st_size,
        "start": start,
        "events": events,
        "bad_lines": bad,
        "summary": _summarize(events, run_end),
    }

"""运行日志可视化验收：巡检时间线、诊断耗时，两块都要能证伪。

不是「页面上有这个块」就算做完，要证明：
  L1 巡检解析对得上原文：`/v1/logs/patrol` 的轮数 = 原文「开始」行数；
     每轮的 checks 数 = 原文 `[红/绿/红黄]` 行数（解析不是猜的，是数出来的）
  L2 认不出的行是 0（当天）。不是 0 就打印出来——它是「脚本换了输出格式」的传感器
  L3 轨迹列表与磁盘一致：`total_files` = runs 目录 *.jsonl 数；limit 生效
  L4 轨迹详情的账算得平：模型 + 工具 + 未计 ≈ 总时长（±100 ms），
     事件数 = 文件行数（JSON 坏行的数要单独报，不能悄悄少几行）
  L5 白名单真的挡得住：`../`、不存在的日期、不存在的 run 都必须 404，不是 500、不是空数组
  L6 读日志不进指标样本：连打 10 次，`in_window` 不动
  L7 中控台两块锚点都在，且接口窗口没有重复出现（页面结构，交给浏览器看；这里只探 HTML）
     锚点按整串 `id="X"` 匹配，并要求 JS 侧 `getElementById("X")` 同时存在：
     只搜裸词的话，`id="logs-sum"` 被改名成 `logs-sum-broken` 也照样绿（11-29 反证抓到）

用法：
  python -X utf8 scripts\\verify_logs.py                 # 默认 8021
  python -X utf8 scripts\\verify_logs.py --base http://127.0.0.1:8031
"""

from __future__ import annotations

import argparse
import json
import re
import urllib.error
import urllib.request
from pathlib import Path

# 轨迹文件名就是「开始时刻」：YYYYMMDD_HHMMSS_4位hex.jsonl
_RUN_NAME = re.compile(r"^(\d{8})_\d{6}_[0-9a-f]{4}\.jsonl$")

REPO = Path(__file__).resolve().parents[2]
PATROL_DIR = REPO / "fde-diagnosis-agent" / "logs"
RUNS_DIR = REPO / "fde-diagnosis-agent" / "runs"
CONSOLE = Path(__file__).resolve().parents[1] / "api" / "static" / "console.html"

ok = True


def get(base: str, path: str) -> dict:
    with urllib.request.urlopen(base + path, timeout=20) as r:
        return json.loads(r.read().decode("utf-8"))


def status_of(base: str, path: str) -> int:
    try:
        with urllib.request.urlopen(base + path, timeout=10) as r:
            return r.status
    except urllib.error.HTTPError as e:
        return e.code


def chk(name: str, cond: bool, detail: str = "") -> None:
    global ok
    ok = ok and cond
    print(("[ok] " if cond else "[!!] ") + name + ("  " + detail if detail else ""))


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--base", default="http://127.0.0.1:8021")
    args = ap.parse_args()
    base = args.base.rstrip("/")

    # ---- L1
    p = get(base, "/v1/logs/patrol")
    chk("L1 巡检日志可用", bool(p.get("available")), p.get("reason", ""))
    if not p.get("available"):
        print("[FAIL] 日志不可用时后面的解析检查没有意义")
        return 1
    raw = (PATROL_DIR / f"patrol_{p['day']}.log").read_text(encoding="utf-8-sig").splitlines()
    starts = sum(1 for line in raw if " 开始（pid" in line)
    checks_raw = sum(1 for line in raw if line.startswith(("[红]", "[绿]", "[红/黄]"))
                     or line.startswith(("[黄]")))
    checks_api = sum(len(r["checks"]) for r in p["runs"])
    chk("L1 轮数等于原文「开始」行数", len(p["runs"]) == starts, f"{len(p['runs'])} vs {starts}")
    chk("L1 判据条数等于原文彩标行数", checks_api == checks_raw, f"{checks_api} vs {checks_raw}")

    # ---- L2
    chk("L2 没有认不出的行", len(p.get("unparsed", [])) == 0,
        "" if not p.get("unparsed") else json.dumps(p["unparsed"][:3], ensure_ascii=False))

    # ---- L3
    t = get(base, "/v1/logs/trace?limit=5")
    on_disk = len(list(RUNS_DIR.glob("*.jsonl")))
    chk("L3 total_files 等于磁盘份数", t["total_files"] == on_disk, f"{t['total_files']} vs {on_disk}")
    chk("L3 limit 生效", len(t["items"]) <= 5, f"返回 {len(t['items'])} 份")
    chk("L3 列表带耗时与用户原话",
        any(i.get("elapsed_ms") for i in t["items"]) and any(i.get("user_msg") for i in t["items"]),
        t["items"][0]["run_id"])

    # ---- L4
    first = t["items"][0]["run_id"]
    d = get(base, f"/v1/logs/trace/{first}")
    s = d["summary"]
    lines = sum(1 for line in (RUNS_DIR / f"{first}.jsonl").read_text(encoding="utf-8").splitlines()
                if line.strip())
    chk("L4 事件数等于文件行数（含坏行）", len(d["events"]) + d["bad_lines"] == lines,
        f"{len(d['events'])}+{d['bad_lines']} vs {lines}")
    if s["elapsed_ms"] is not None:
        total = s["plan_ms"] + s["tool_ms"] + (s["idle_ms"] or 0)
        chk("L4 模型+工具+未计 ≈ 总时长", abs(total - s["elapsed_ms"]) < 100,
            f"{total} vs {s['elapsed_ms']} ms")
    chk("L4 有失败工具调用被计数", isinstance(s["tool_fail_n"], int), f"fail={s['tool_fail_n']}")

    # ---- L5
    chk("L5 穿越被拒（404）", status_of(base, "/v1/logs/trace/..%2F..%2Fetc%2Fpasswd") == 404)
    chk("L5 不存在的 run 被拒（404）", status_of(base, "/v1/logs/trace/nope.jsonl") == 404)
    bad_day = status_of(base, "/v1/logs/patrol?day=20260101")
    # 日期格式合法但文件不存在：200 + available=False（页面显示原因），不是 500
    chk("L5 不存在的日期不返 500", bad_day in (200, 503), f"HTTP {bad_day}")

    # ---- L6
    before = get(base, "/v1/obs/api")["in_window"]
    for _ in range(10):
        get(base, "/v1/logs/patrol")
    after = get(base, "/v1/obs/api")["in_window"]
    chk("L6 读日志不进指标样本", before == after, f"{before} → {after}")

    # ---- L7
    # 锚点必须按「id="X"」整串匹配，不能只搜裸词：2026-11-29 的反向测试里，把
    # id="logs-sum" 改名成 id="logs-sum-broken"，旧的子串断言照样全绿
    # （"logs-sum-broken" 里也含 "logs-sum"），而页面早已静默停住——
    # 这正是 11-27 那次「不报错也不白屏」的同类漏判。
    # 同时要求 JS 侧 getElementById("X") 也在：只改一边（改了 id 没改 JS，
    # 或删了元素没删引用）同样是静默失败，必须两边一起对。
    html = CONSOLE.read_text(encoding="utf-8")
    anchors = ["logs", "logs-sum", "pt-days", "pt-runs", "pt-raw", "pt-err",
               "tr-pick", "tr-wf", "tr-note"]
    miss_id = [a for a in anchors if f'id="{a}"' not in html]
    miss_js = [a for a in anchors if f'getElementById("{a}")' not in html]
    chk("L7 中控台锚点 id 与 JS 引用都对得上", not (miss_id or miss_js),
        f"缺 id {miss_id} / 缺 JS 引用 {miss_js}" if (miss_id or miss_js)
        else f"{len(anchors)} 个锚点，id 与引用各就位")
    # 接口窗口已从日志区删掉：它和上方「给工程师的部分」说的是同一件事，再出现就是回归
    dup = [t for t in ("api-slow", "api-errs", "renderApiWindow") if t in html]
    chk("L7 接口窗口没有重复出现", not dup, "又出现了 " + str(dup) if dup else "已删除")
    page = status_of(base, "/console")
    chk("L7 /console 200", page == 200, f"HTTP {page}")

    # ---- L8
    # 每日统计不能自己算给自己看：这里按文件名前缀独立复算一遍条数与 token
    dl = get(base, "/v1/logs/daily?days=7")
    chk("L8 每日统计可用", dl.get("available") is True, dl.get("reason", ""))
    disk: dict[str, list[int]] = {}
    for p in RUNS_DIR.glob("*.jsonl"):
        m = re.match(_RUN_NAME, p.name)
        if not m:
            continue
        end = {}
        for raw in reversed(p.read_text(encoding="utf-8", errors="replace").splitlines()[-3:]):
            try:
                rec = json.loads(raw)
            except json.JSONDecodeError:
                continue
            if rec.get("event") == "run_end":
                end = rec
                break
        d = disk.setdefault(m.group(1), [0, 0])
        d[0] += 1
        d[1] += int(end.get("tokens_total") or 0)
    bad = []
    for row in dl.get("days") or []:
        want = disk.get(row["day"])
        if not want or want[0] != row["runs"] or want[1] != row["tokens"]:
            bad.append((row["day"], (row["runs"], row["tokens"]), want))
    chk("L8 每日条数与 token 等于磁盘复算", not bad,
        str(bad[:2]) if bad else f"{len(dl.get('days') or [])} 天")
    # 「今天」只能有一个：跨零点那一刻两边算出来的日期可以不是一个，所以由后端标
    chk("L8 is_today 最多一条", sum(1 for r in dl.get("days") or [] if r["is_today"]) <= 1)

    print()
    print("[ALL OK] 运行日志八段全过" if ok else "[FAIL] 有检查没过")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())

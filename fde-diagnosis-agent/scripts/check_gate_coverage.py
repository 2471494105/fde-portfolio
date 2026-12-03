#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""闸的覆盖面与两库同判：一节都没跑过的绿，不是绿。

为什么要有这个脚本
------------------
批 B/C/D 把二十多个闸并成四个聚合入口，收益是"入口少"。但入口少了不等于
**每节都在每次 push 上被判过**：CI 里跑的是其中几个散装薄壳，聚合入口一次
都没进去过。结果是 CI 连续十几轮全绿，而同一批闸在本机一次跑出 7 个红——
不是代码变坏了，是**没有任何东西会告诉你"这节最近一次跑是什么时候、在哪台
机器上"**。

更硬的一层：`ref_integrity` / `defect_fields` / `station_contract` /
`freshness` / `alarm_ack` 五节的主体是 `fde_client`（真客户库）。CI 的
runner 上只有 `fde_rag`，`restore_db.py` 又明确拒绝把 dump 还原到
`fde_client`。所以这五节在 CI 上不是"没跑"，是**结构性地跑不了**。
"跑不了"和"跑了且绿"如果都显示成绿，这套闸就退化成一堆装饰品。

四件事（第 4 件 2026-12-03 补）
------------------------------
1. 按 `eval/gate_env_matrix.json` 逐节判断**这台机器**能不能跑它；
2. 能跑的跑，收集退出码；跑不了的记 `skipped` + 缺哪个依赖；
3. `--parity` 拿两份报告（本地 / CI）比：结论不同必须命中登记表
   `eval/env_parity_registered.json`，否则红——差异被看见，而不是被平均掉。
4. **分清守门员与观测员。** 三十节里混了两类东西，之前按同一把尺子计分：

   - 守门员（默认）：判「我们自己的系统对不对」。红 = 自证体系坏了，必须修。
   - 观测员（`kind: "observer"`）：判「客户数据里有哪些问题」。红 = **产品产出**，
     由 `app/ds/issues.py` 翻成客户问题单报给车间。它红了才对，绿了反而可疑。

   这不是分法上的洁癖：`defect_fields` / `alarm_ack` 在 `issues.py` 的 CATALOG 里
   都是 `scope: "client"` 的问题单，`ref_integrity` 那 1 行孤儿还是
   `verify_ref_integrity.py` R1 的正向根因证据。把它们的红「修成绿」，等于让
   客户问题单凭空消失。

   所以观测员按「预期能不能看到」计分，不看红绿：
     red  + expect=red → observed        绿（看到了该看到的）
     ok   + expect=red → observed-empty  红（该看到的没看到：数据被改了，还是观测器瞎了？）
     unrun / refused                    原样红（观测器自己跑挂，没有任何借口）
   判据本体的退出码一个字不改，`issues.py` 照旧读到 `fail`。

判定口径（沿用仓库既有的 0/1/2/3，不新增编码）
---------------------------------------------
  0 通过 / 1 判定失败 / 2 本节没跑出结论 / 3 本节明确拒判 / None 本环境跑不了

退出码
------
  0 全部通过（"本环境跑不了"按矩阵算设计内，不算违规）
  1 有节红
  2 有节未测成
  3 有节在本机也跑不了 —— 那意味着它**从来没被这台机器跑过**，比红更难发现
    （CI 缺 `fde_client` 是设计；本地也缺，就是这条闸没有主人）

用法
----
    python -X utf8 scripts/check_gate_coverage.py                       # 跑满，出人看的表
    python -X utf8 scripts/check_gate_coverage.py --emit out/ci.json     # 机器可读，供 --parity
    python -X utf8 scripts/check_gate_coverage.py --only schema.alarm_ack
    python -X utf8 scripts/check_gate_coverage.py --parity out/ci.json   # 本地 vs CI 同判
    python -X utf8 scripts/check_gate_coverage.py --summary $GITHUB_STEP_SUMMARY
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import socket
import subprocess
import sys
from pathlib import Path
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[1]
MATRIX = ROOT / "eval" / "gate_env_matrix.json"
REGISTRY = ROOT / "eval" / "env_parity_registered.json"

DEFAULT_DSN = "postgresql://postgres:postgres@localhost:5432/fde_rag"
# 单节上限：最慢的是 criteria_mutants（13 个变异体在副本上跑）与 schema 的
# station_contract（362 行违约要逐行取样）。180 s 是这两者实测上界的 3 倍左右；
# 超过它说明这一节卡在连库重试或死循环上，继续等只会把整轮拖死。
SECTION_TIMEOUT = 180

VERDICT = {0: "ok", 1: "red", 2: "unrun", 3: "refused"}

# 观测员的 expect 只认一个值："red" —— 它必须能看到东西。为什么不认 "any"：
# 观测员看不到任何问题，就等于「这批已知脏行消失了」或者「观测器瞎了」，
# 两件事都必须有人看一眼。给它 "any" 的余地，就是给"静默"发一张执照——
# 而静默正是这个项目反复踩的那个坑（DOC-40 未来时间、DOC-60 判据沉默）。
# 若将来真出现「客户把数据修好了」的正当场景，让红转绿的动作应该是**改登记
# 或删登记**，而不是放宽判据。
OBSERVER_EXPECT = ("red",)

# 八桶。前四桶是守门员的，后两桶是观测员的，最后两桶是"没跑"的。
# 分桶的理由只有一条：把不同的东西放一个桶里，就会把坏消息读成好消息。
BUCKETS = ("ok", "observed", "observed_empty", "red",
           "unrun", "refused", "skipped", "by_design")


# ---------------------------------------------------------------- 读与判

def load_matrix(path: Path = MATRIX) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def sections_of(matrix: dict) -> list[tuple[str, str, dict]]:
    """展平成 [(gate, section, spec)]，顺序即矩阵里的顺序。"""
    out = []
    for gate, body in matrix["gates"].items():
        for name, spec in body["sections"].items():
            out.append((gate, name, spec))
    return out


def _swap_db(dsn: str, db: str) -> str:
    u = urlsplit(dsn)
    return f"postgresql://{u.username}:{u.password}@{u.hostname}:{u.port or 5432}/{db}"


def probe(dep: str) -> tuple[bool, str]:
    """能不能满足这一条依赖。返回 (ok, 缺什么)。"""
    kind, _, target = dep.partition(":")
    if kind == "pg":
        base = os.environ.get("FDE_CLIENT_DSN") if target == "fde_client" else None
        dsn = base or _swap_db(os.environ.get("FDE_PG_DSN") or DEFAULT_DSN, target)
        try:
            import psycopg
        except Exception as exc:  # noqa: BLE001 - 依赖没装，是环境问题不是判定
            return False, f"pg:{target}（psycopg 不可用：{type(exc).__name__}）"
        try:
            with psycopg.connect(dsn, connect_timeout=3):
                return True, ""
        except Exception:  # noqa: BLE001 - 连不上就是连不上，不区分原因
            return False, f"pg:{target}"
    if kind == "http":
        host, _, port = target.rpartition(":")
        host = host or "127.0.0.1"
        try:
            socket.create_connection((host, int(port or target)), timeout=2).close()
            return True, ""
        except (OSError, ValueError):
            return False, f"http:{target}"
    return False, f"未知依赖类型：{dep}"


def run_section(script: str, name: str) -> int:
    """跑一节，返回它的退出码。子进程崩了按 2（没跑出结论），不按 1。"""
    try:
        cp = subprocess.run(
            [sys.executable, "-X", "utf8", script, "--only", name],
            cwd=str(ROOT), capture_output=True, timeout=SECTION_TIMEOUT,
        )
    except subprocess.TimeoutExpired:
        return 2
    except Exception:  # noqa: BLE001 - 起不来也是没跑成
        return 2
    return cp.returncode


def verdict(code) -> str | None:
    return None if code is None else VERDICT.get(int(code), f"code{code}")


def is_observer(spec: dict) -> bool:
    """这一节判的是客户数据，不是我们自己的系统。"""
    return spec.get("kind") == "observer"


def observe_verdict(v: str | None, spec: dict) -> tuple[str, str]:
    """守门员口径的结论 → 观测员口径的结论。返回 (verdict, why)。纯函数，好测。

    只有 red / ok 两种结论对观测员另算：
      red → observed        看到了该看到的，这才叫观测器在工作
      ok  → observed_empty  该看到的一个也没看到，必须有人确认是谁变了
    unrun / refused / skipped / by_design 原样传回：它们不是"观测到了什么"，
    不能借观测员的名义被放行。

    expect 缺失或取值非法 → observer-invalid（红）。读不到的配置只能更严，
    不能更松——和 `judge_quarantine` 那条是同一条规矩。
    """
    exp = (spec.get("observer") or {}).get("expect")
    if exp not in OBSERVER_EXPECT:
        return ("observer-invalid",
                f"observer 未登记 expect，或取值不在 {OBSERVER_EXPECT} 里：{exp!r}")
    if v == "red":
        return "observed", ""
    if v == "ok":
        return ("observed_empty",
                "预期要看到的问题一个都没看到：数据被改了，还是观测器瞎了？")
    return v, ""


def summarize(report: dict) -> dict:
    """逐节结论汇总成桶。

    未知结论落进它自己的桶（setdefault），不许丢、不许折算成绿：没见过的
    退出码已经由 verdict() 承担了一次这个职责，这里不能把它洗掉。
    """
    buckets = {k: [] for k in BUCKETS}
    for key, item in report["sections"].items():
        buckets.setdefault(item["verdict"], []).append(key)
    return buckets


# ---------------------------------------------------------------- 两库同判

def compare_reports(a: dict, b: dict, registry: dict, today: dt.date | None = None) -> dict:
    """两份报告的差异，分成"已登记"和"没人认领"两堆。

    只比 verdict，不比 code 的细节：0 与 0 之间没有语义差别。
    任一侧 skipped 的节不参与比较——那台机器压根没跑它，比了也没信息。
    """
    today = today or dt.date.today()
    live = {}
    for e in registry.get("entries", []):
        try:
            expires = dt.date.fromisoformat(e["expires"])
        except Exception:  # noqa: BLE001 - 登记表写坏了就当没登记
            continue
        if expires >= today:
            live[(e["section"], tuple(sorted(e["verdicts"].items())))] = e

    la, lb = a["env"]["label"], b["env"]["label"]
    same, registered, unregistered, skipped = [], [], [], []
    for key in sorted(set(a["sections"]) | set(b["sections"])):
        ia, ib = a["sections"].get(key), b["sections"].get(key)
        if ia is None or ib is None:
            unregistered.append({"section": key, "why": "只有一侧有这一节——另一侧根本没跑"})
            continue
        # 观测员的 verdict 是换算过的（red → observed），直接比会把「两边都看到了
        # 同一个问题」读成差异。比 raw_verdict —— 判据本体的原结论。
        va = ia.get("raw_verdict") or ia["verdict"]
        vb = ib.get("raw_verdict") or ib["verdict"]
        if va in ("skipped", "by_design") or vb in ("skipped", "by_design"):
            skipped.append(key)
            continue
        if va == vb:
            same.append(key)
            continue
        sig = (key, tuple(sorted({la: va, lb: vb}.items())))
        if sig in live:
            registered.append({"section": key, "verdicts": {la: va, lb: vb},
                               "reason": live[sig]["reason"], "expires": live[sig]["expires"]})
        else:
            unregistered.append({"section": key, "verdicts": {la: va, lb: vb},
                                 "why": "结论不同且登记表里没有这一条"})
    return {"same": same, "registered": registered, "unregistered": unregistered,
            "skipped": skipped}


# ---------------------------------------------------------------- 主流程

def build_report(matrix: dict, only: str | None, is_ci: bool) -> dict:
    cache: dict[str, tuple[bool, str]] = {}
    out = {}
    for gate, name, spec in sections_of(matrix):
        key = f"{gate}.{name}"
        if only and only != key:
            continue
        if spec.get("skip_unless") and spec["skip_unless"] not in sys.argv:
            out[key] = {"verdict": "by_design", "code": None,
                        "why": f"只在 {spec['skip_unless']} 下才成立"}
            continue
        missing = []
        for dep in spec.get("requires", []):
            if dep not in cache:
                cache[dep] = probe(dep)
            ok, why = cache[dep]
            if not ok:
                missing.append(why)
        if missing:
            out[key] = {"verdict": "skipped", "code": None,
                        "why": "本环境跑不了：" + "、".join(missing)}
            continue
        raw = run_section(matrix["gates"][gate]["script"], name)
        # 门与门之间的退出码不一定同义（check_docs 用 2 表示红）。不翻译就会
        # 把红读成"没跑成"，也就是把坏消息降级成没消息。
        cmap = {int(k): v for k, v in matrix["gates"][gate].get("code_map", {}).items()}
        code = cmap.get(raw, raw)
        v = verdict(code)
        if is_observer(spec):
            # raw_verdict 留着原结论：--parity 比的是"两套环境看到的同一件事"，
            # 不是"两套环境各自怎么记分"。换算过的结论拿去比会凭空造出差异。
            ov, why = observe_verdict(v, spec)
            out[key] = {"verdict": ov, "raw_verdict": v, "code": code, "why": why}
        else:
            out[key] = {"verdict": v, "code": code, "why": ""}
    return {
        "gate": "coverage",
        "env": {"label": "ci" if is_ci else "local",
                "db": urlsplit(os.environ.get("FDE_PG_DSN") or DEFAULT_DSN).path.lstrip("/"),
                "python": f"{sys.version_info.major}.{sys.version_info.minor}"},
        "generated_at": dt.datetime.now().replace(microsecond=0).isoformat(),
        "sections": out,
    }


def render(report: dict) -> str:
    s = summarize(report)
    lines = [f"环境：{report['env']['label']}（库 {report['env']['db']}，py {report['env']['python']}）",
             f"{len(report['sections'])} 节：绿 {len(s['ok'])} / 观察 {len(s['observed'])} / "
             f"红 {len(s['red'])} / 空观测 {len(s['observed_empty'])} / "
             f"未测成 {len(s['unrun'])} / 拒判 {len(s['refused'])} / "
             f"跑不了 {len(s['skipped'])} / 按设计不跑 {len(s['by_design'])}"]
    marks = {"ok": "  ok  ", "observed": " 观察 ", "observed_empty": " 空观测",
             "red": " RED  ", "unrun": "  ??  ", "refused": " 拒跑 ",
             "skipped": " 跑不了", "by_design": " 设计内"}
    for key, item in report["sections"].items():
        mark = marks.get(item["verdict"], " ???  ")
        extra = f"  {item['why']}" if item.get("why") else ""
        lines.append(f"[{mark}] {key}{extra}")
    return "\n".join(lines)


def render_summary(report: dict) -> str:
    """给 GitHub Step Summary 用的表：绿的分母必须写在 PR 页面上，不在日志里。"""
    s = summarize(report)
    rows = ["| 节 | 结论 | 说明 |", "|---|---|---|"]
    for key, item in report["sections"].items():
        rows.append(f"| `{key}` | {item['verdict']} | {item.get('why') or ''} |")
    head = (f"**闸覆盖（{report['env']['label']} / 库 {report['env']['db']}）**："
            f"{len(report['sections'])} 节 = 绿 {len(s['ok'])} + 观察 {len(s['observed'])} + "
            f"红 {len(s['red'])} + 空观测 {len(s['observed_empty'])} + "
            f"未测成 {len(s['unrun'])} + 拒判 {len(s['refused'])} + "
            f"本环境跑不了 {len(s['skipped'])} + 按设计不跑 {len(s['by_design'])}")
    return head + "\n\n" + "\n".join(rows) + "\n"


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="闸的覆盖面与两库同判")
    ap.add_argument("--only", help="只跑一节，写成 <gate>.<section>")
    ap.add_argument("--emit", help="把机器可读报告写到这个路径")
    ap.add_argument("--parity", help="与另一份报告比结论（通常是下载下来的 CI 报告）")
    ap.add_argument("--summary", help="把 markdown 表追加到这个文件（GITHUB_STEP_SUMMARY）")
    argv = sys.argv[1:] if argv is None else argv
    args = ap.parse_args(argv)

    is_ci = os.environ.get("CI", "").lower() in ("1", "true", "yes")
    if args.parity:
        a = json.loads(Path(args.parity).read_text(encoding="utf-8"))
        b = build_report(load_matrix(), args.only, is_ci)
        reg = json.loads(REGISTRY.read_text(encoding="utf-8")) if REGISTRY.is_file() else {"entries": []}
        diff = compare_reports(b, a, reg)
        print(f"同判：一致 {len(diff['same'])} 节 / 已登记差异 {len(diff['registered'])} 节 / "
              f"没人认领 {len(diff['unregistered'])} 节 / 一侧跑不了 {len(diff['skipped'])} 节")
        for e in diff["registered"]:
            print(f"  [登记] {e['section']} {e['verdicts']} 理由：{e['reason']}（到期 {e['expires']}）")
        for e in diff["unregistered"]:
            print(f"  [红  ] {e['section']} {e.get('verdicts') or e['why']}")
        if args.emit:
            Path(args.emit).write_text(json.dumps(diff, ensure_ascii=False, indent=2) + "\n",
                                       encoding="utf-8", newline="\n")
        return 1 if diff["unregistered"] else 0

    report = build_report(load_matrix(), args.only, is_ci)
    text = render(report)
    print(text)
    if args.emit:
        p = Path(args.emit)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n",
                     encoding="utf-8", newline="\n")
    if args.summary:
        with open(args.summary, "a", encoding="utf-8", newline="\n") as fh:
            fh.write(render_summary(report))

    s = summarize(report)
    # observer-invalid 是"登记写坏了"，和红线同等级：读不到的配置只能更严。
    red = s["red"] + s.get("observer-invalid", []) + s["observed_empty"]
    if red:
        print("!! 有违反：" + ", ".join(red))
        if s["observed_empty"]:
            print("   （空观测：这几节本该看到问题，却什么都没看到。先查数据是不是被改了，"
                  "再查观测器还在不在。）")
        return 1
    if s["unrun"]:
        print("!! 未测成（不是绿，也不是红）：" + ", ".join(s["unrun"]))
        return 2
    if s["skipped"] and not is_ci:
        # CI 缺 fde_client 是设计；本地也缺，说明这节从没在这台机器上跑过。
        print("!! 本机也跑不了（谁都没有看守）：")
        for key in s["skipped"]:
            print(f"   - {key}：{report['sections'][key]['why']}")
        return 3
    print("跑得到的节全部通过。跑不了的在上面逐条列了原因。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

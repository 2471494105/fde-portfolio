#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""把「已有的判据」接进中控台：跑一遍契约与值域两道，把结果落成台账行。

为什么需要这一层
--------------
判据本身早就有，但它们只把结果打在终端上：中控台读的是 `gov_check_run`，
没落台账的判据在页面上等于不存在。于是客户看到的事件永远只有工单与缺陷两类，
「这台库到底有多少种毛病」这个问题答不出来——不是没判据，是没接线。

这一层只做三件事，不做判定（判定仍在两个独立脚本里，避免第二套口径）：
1. 用子进程跑 `check_data_contract.py --json=…` 与 `check_source_values.py --json=…`；
2. 把它们的结构化结果翻译成台账的四个字段（check_id / status / red_count / ids）；
3. 退出码沿用判据自己的约定（0 绿 / 1 红或黄 / 2 自己出错），不吞、不改写。

口径（写进 DOC-68，页面按这个读）
- `red_count` = **越界或不合规的件数**，不是「行数」也不总是「断言数」：
  契约行 = 失败断言条数 + 隔离区行数；值域行 = 越界列数。
- 严重程度由 `status` 决定（fail → 红，warn → 黄）。值域判据的「黄」是
  「有越界但没到拒跑」，把它写成红，客户会问「你不是说只是提醒吗」。
- 每次跑都会新增一行台账，`ids` 用来和上一次比集合（按编号比，不比条数）。

用法
----
    python -X utf8 scripts/collect_issues.py            # 跑两道并落台账
    python -X utf8 scripts/collect_issues.py --quiet     # 只打结论行
    python -X utf8 scripts/collect_issues.py --no-record # 只看结果，不写台账
    python -X utf8 scripts/collect_issues.py --only=data_contract

退出码：0 都绿 / 1 有红或有黄（预期内）/ 2 判据自己出错（结论不可信）
"""

from __future__ import annotations

# 超级用户 DSN 从代码外面来（见 pgdsn.py 顶部注释）
import sys as _sys
from pathlib import Path as _Path
_sys.path.insert(0, str(_Path(__file__).resolve().parents[1]))
from pgdsn import admin  # noqa: E402

import json
import os
import subprocess
import sys
import tempfile
import time
import traceback
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.ds import runlog  # noqa: E402
from app.ds import red_items as dsred  # noqa: E402
from app.ds import value_domain as vd  # noqa: E402

PY = sys.executable
DSN_DEFAULT = admin(db="fde_client")


def _tmp_json() -> str:
    return str(Path(tempfile.mkdtemp(prefix="issues_")) / "out.json")


def _run_judge(script: str, json_path: str) -> tuple[int, str]:
    p = subprocess.run(
        [PY, "-X", "utf8", str(ROOT / "scripts" / script), f"--json={json_path}"],
        capture_output=True, text=True, encoding="utf-8", timeout=300,
    )
    return p.returncode, (p.stdout or "") + (("\n" + p.stderr) if p.stderr else "")


def _read_json(path: str) -> dict:
    p = Path(path)
    if not p.exists():
        return {}
    return json.loads(p.read_text(encoding="utf-8"))


def from_contract(payload: dict) -> dict:
    """契约判据 → 台账行。隔离区是「被挡住的行」，失败断言是「登记与库不符」。"""
    fails = [str(x) for x in (payload.get("fail") or [])]
    q = payload.get("quarantine") or {}
    reasons = {str(k): int(v) for k, v in (q.get("reasons") or {}).items()}
    q_rows = int(q.get("rows") or 0)
    ids = [f"assert:{f}" for f in fails] + [f"quarantine:{r}" for r in sorted(reasons)]
    red = len(fails) + q_rows
    return {
        "check_id": "data_contract",
        "status": "fail" if red else "ok",
        "red_count": red,
        "dataset": f"{payload.get('db') or 'fde_client'} @ 契约断言 + stg_quarantine",
        "details": {
            "ids": ids,
            "assert_fails": fails,
            "quarantine_rows": q_rows,
            "quarantine_reasons": reasons,
            # 隔离行的原样内容，由 `check_schema --json` 搬过来（每 reason 一条）。
            # 这是 `data_contract` 唯一能让诊断落到设备的入口：`ids` 里的
            # `assert:X` / `quarantine:Y` 是断言名与原因名，都不是行，给不出主键。
            # 只搬不改：设备号怎么读、算不算真设备，仍由 `app/autodiag/sample.py` 判。
            "quarantine_samples": q.get("samples") or {},
            "assert_total": payload.get("total"),
            "checked_at": payload.get("checked_at"),
            # 逐项身份（K-20）：这一道**列不出来**——`ids` 里是断言名与原因名，
            # 不是行；隔离行 `quarantine_rows` 可能 500 行而原样样本每原因只存一条，
            # 拿原因名冒充 500 行的身份，差集会算出「清了 499 行」这种假结论。
            **dsred.payload(None, total=red),
        },
    }


def _as_count(v) -> tuple[int, bool]:
    """`(数, 读懂了没)`——coverage 里的计数只认整数，不 `int()` 强转（B-1 写侧）。

    依据（JSON Schema Validation draft 2020-12 §6.1.1）：“String values MUST be one
    of the six primitive types (`null`, `boolean`, `object`, `array`, `number`, or
    `string`), or `integer` which matches any number with a zero fractional part.”
    ——`"3"` 是 string 不是 number，`3.7` 不是 integer；`int("3")` 能用但那是读错，
    `int(3.7)` 更是把 3.7 悄悄变成 3。读不懂就返回 `(0, False)`，让调用方把
    「读不懂」数出来，而不是让整个作业崩在写台账之前。
    """
    if v is None:
        return 0, True
    if isinstance(v, bool):
        return 0, False
    if isinstance(v, int):
        return (v, True) if v >= 0 else (0, False)
    if isinstance(v, float):
        return (int(v), True) if v.is_integer() and v >= 0 else (0, False)
    return 0, False


def _nj_items(nj_why: dict[str, str]) -> list[str]:
    """`{键: 码}` → `["键=码", …]`，按 `red_items.CAP` 截断（A-7）。

    为什么是字符串列表而不是嵌套 dict：`details` 是 JSONB，键本身带 `表:列:判据`
    三段冒号，再套一层对象会让「键里能不能有冒号」重新变成歧义；一行一个
    `键=码`，页面直接 `join` 就能显示。
    失效条件：若某天键里真的出现 `=`（现在不会——键只由表名/列名/判据名拼），
    必须换成两段式数组，不许在前端 `split('=')` 猜。
    """
    return [f"{k}={v}" for k, v in sorted(nj_why.items())[:dsred.CAP]]


def from_values(payload: dict) -> dict:
    """值域判据 → 台账行。只数 `reason=violation` 的「越界」和「必填却空」。

    判「算不算数」看 `reason`，不看颜色（K-18，2026-12-12）：`not_judged` 的 finding
    （空转、漂移没跑、没登记 temporal_role、列可空所以空值不算错）即使挂着黄色，
    也不进 red/yellow——它是「这一项没判成」，不是「有值越线」。`severity` 只管
    这一条有多响；两件事分两列装。

    但 `note` 级**不能再丢掉**（2026-12-12）：`check_format` 对「库里带时区、登记没写 %z」
    报的是 note——那是「这条判据看不见时区」，不是「数据违规」。它不该升黄（Soda 的
    warn/fail 两档都由**指标值**触发：warn 是越过软阈、fail 是越过硬阈；「我没盯这一项」
    不属于任何一档，Soda 用 error 表示判据自己跑不成，也不叫 warn），但更不该消失：
    丢掉之后页面只剩「红 2 件」，读的人以为值域该看的都看了。所以留 `notes` 与 `coverage`。
    本轮只有 note、没有红也没有黄时记 `skipped`（第五态），不记 `ok`——那种轮次一条结论
    都没下，写成 ok 就是假绿（详见下面 status 那段注）。
    """
    ids: list[str] = []
    item_keys: list[str] = []   # K-20 逐项身份：比 `ids` 多一段判据名，见下面 details 注
    notes: list[str] = []
    nj_why: dict[str, str] = {}  # 没判的格子 → 原因码（K-22，一格子一码）
    nj_conflict: list[str] = []  # 同一格的第二个码（A-4）：不占分桶，只留账
    thin: list[dict] = []      # 判了但没判全的格子（checked != considered）
    base: dict | None = None   # 这一次有没有「过去的自己」
    judged = 0                 # 真正比过的值合计（跨表、跨列）
    considered = 0             # 分母合计（判过的 + 按原因跳过的）
    cov_bad = 0                # coverage 里读不懂的格数（B-1 写侧）：见 `_as_count`
    counts = {"red": 0, "yellow": 0, "breaking": 0}
    for t in payload.get("tables") or []:
        table = t.get("table") or t.get("name") or "?"
        for f in t.get("findings") or []:
            sev = str(f.get("severity") or "")
            # `reason` 与 severity 正交（K-18，2026-12-12）：`not_judged` 的 finding
            # （空转、漂移没跑、没登记 temporal_role、列可空）不进红黄，只进 notes——
            # 「我没判」不许被数成「有值越线」。缺这个字段的老 payload 按 violation：
            # K-18 之前红黄本来就都算违约，语义不变。
            if str(f.get("reason") or "violation") == "not_judged":
                key = f"{table}:{f.get('column')}:{f.get('check')}"
                notes.append(key)
                # K-22：一格一码。老 payload 没有 `why` 时记 `unrecorded`——**它表示
                # 「这一轮记不下来原因」，不是「没有原因」**，页面要照它显示，不许吞掉。
                # A-9：这个码不再写死字符串，从 `value_domain.READ_SIDE_WHY` 取，
                # 前端 `NW` 表与它同源，三处（写侧常量 / 这里 / 页面）由单测对齐。
                code = str(f.get("why") or vd.UNRECORDED)
                # A-4：同一格出现第二个码时，旧代码 `setdefault` 直接把它吞了——
                # 「这一格既像列可空又像没登记事件列」变成静默的单选。现在第一个码
                # 仍占位（分桶要唯一），**第二个码进冲突清单**，页面把格数说出来。
                # 依据（k8s api-conventions Conditions）：“Use of the `Reason` field is
                # required.”——反过来，一旦出现了第二个理由，就不能靠「先到先得」隐掉。
                if key in nj_why and nj_why[key] != code:
                    nj_conflict.append(f"{key}={nj_why[key]}|{code}")
                else:
                    nj_why.setdefault(key, code)
                continue
            if sev in ("red", "breaking"):
                counts["red" if sev == "red" else "breaking"] += 1
            elif sev == "yellow":
                counts["yellow"] += 1
            elif sev == "note":
                notes.append(f"{table}:{f.get('column')}:{f.get('check')}")
                continue
            else:
                continue
            ids.append(f"{table}:{f.get('column')}")
            item_keys.append(f"{table}:{f.get('column')}:{f.get('check')}")
        for c in t.get("coverage") or []:
            # B-1 的写侧同犯：原来 `int(c.get("checked") or 0)`——`"3"` 被悄悄当 3，
            # `[1]` / `"abc"` 直接把整个 collect 作业打崩，而且崩在写台账之前，
            # 上一条 run 就成了「最新的自己」。读不懂就给 0 并记一笔，见 `cov_bad`。
            _chk, _ok1 = _as_count(c.get("checked"))
            _cns, _ok2 = _as_count(c.get("considered"))
            if not (_ok1 and _ok2):
                cov_bad += 1
            judged += _chk
            considered += _cns
            if c.get("checked") != c.get("considered"):
                thin.append({"table": table, "column": c.get("column"),
                             "check": c.get("check"), "checked": c.get("checked"),
                             "considered": c.get("considered"),
                             "skipped": c.get("skipped") or {}})
        b = (t.get("profile") or {}).get("baseline")
        if b and b.get("used"):
            base = {"used": True, "run_at": str(b.get("run_at") or "")}
        elif b and base is None:
            base = {"used": False, "reason": b.get("reason")}
    red = counts["red"] + counts["breaking"]
    yellow = counts["yellow"]
    # 档位顺序即优先级，改写前先想清楚「两个都有」时哪个更该被看见：
    #   有红 → fail（红是违约，优先）；有黄 → warn；只剩 note → skipped；都没有 → ok。
    # `skipped` 是第五态（K-14，2026-12-12）：这一轮**一条结论都没下**，能说的只有
    # 「这一项我没判」（时区看不见、停更判据没登记、必填列没登记）。原先这种轮次记 ok，
    # 页面上一片绿，读的人以为值域/格式/停更全过了一遍。
    # 局限（它看不见什么）：run 级只有一格，同时存在「判过且干净」和「没判」时只能二选一，
    # 这里选 skipped（宁可让人去查，也不给假绿）；两者各占多少留在 details.judged /
    # details.considered / details.notes 里，页面要回答「判了几个值」必须读那三个字段，
    # 不能只看 status。失效条件：若下游只渲染 status 不看 details，skipped 会误导成
    # 「整表没判」——那时应把状态拆到格级，而不是继续挤在这一格。
    if red:
        status = "fail"
    elif yellow:
        status = "warn"
    elif notes:
        status = "skipped"
    else:
        status = "ok"
    return {
        "check_id": "source_values",
        "status": status,
        # K-16（2026-12-12）：红与黄分两列。原来这里写 `red + yellow`，
        # 于是 444 行台账逐行比 `red_count` 与 `details->>'red'`，相等的 0 行；
        # 我自己就按列名读过一次「440 轮每天红 1 件」，多花一轮才纠正。
        "red_count": red,
        "yellow_count": yellow,
        "dataset": f"{payload.get('client') or 'client_a'} @ 登记册值域",
        "details": {
            "ids": sorted(set(ids)),
            "red": counts["red"],
            "breaking": counts["breaking"],
            "yellow": yellow,
            # 件数（红+黄）留在 details：它是「这一轮报了多少件问题」的答案，
            # 而 red_count 只回答「红了几件」。两者都要有，但一个格子只装一个数。
            "violation_count": red + yellow,
            "tables": len(payload.get("tables") or []),
            # 判据看不见的那部分：note 级留痕 + 逐格分母（只收没判全的）。
            # 页面/告警要能回答「这一格判了几个值、几个跳过了」，而不是只看红几件。
            # judged / considered 是整轮合计：`status=skipped` 时靠它区分
            # 「一个值都没判」和「判了 200 个值、只差停更那一项」。
            "notes": sorted(set(notes)),
            # 口径（K-22，2026-12-12 修正）：这里只数 `reason=not_judged` 的格子。
            # 原来写 `len(set(notes))`，而 `notes` 同时装「没判」和「note 级留痕」两类——
            # 今天三个 note 恰好都是 not_judged，所以数没错，但那是巧合：哪天出现一条
            # note 级违约（判了、有值、只是不值得升黄），它会被算进「没判」，
            # 字段名就名不副实了。k8s 的 Condition 把 `Reason`（原因码，必填）与
            # `Message`（人话）分成两列，正是为了让「算不算数」和「怎么描述」不互相冒充。
            # 现在：`notes` 仍是「留痕清单」（两类都在），`not_judged` 只数没判的，
            # 两者不等就是有 note 级违约，这个差本身是信息。
            "not_judged": len(nj_why),
            # 按原因码分桶（K-22）：一张表里「没登记 temporal_role」和「列可空」是两种病，
            # 修复动作一个是补登记册、一个是接受它。只给合计等于让人去查。
            "not_judged_by_why": {k: list(nj_why.values()).count(k)
                                  for k in sorted(set(nj_why.values()))},
            # 逐格身份（A-7）：`not_judged_by_why` 只留 `{码: 个数}`，落库后
            # 「3 格没判」查不出是哪三格——而三格的修复动作可能完全不同。这里补
            # 一份 `键=码` 清单，与 `red_items` 同一套截断口径（`red_items.CAP`）。
            # 依据（GX `result_format` 字段表）：“The total count of unexpected values
            # that violate this Expectation.”（`unexpected_count`，真值）与
            # “A list of up to 20 unexpected values”（`partial_unexpected_list`，样本）
            # 是两个字段——计数与清单从不同一个字段兼得，所以这里也给三件套：
            # 清单 / 真数 / 是否截断。
            "not_judged_items": _nj_items(nj_why),
            "not_judged_items_total": len(nj_why),
            "not_judged_items_truncated": len(nj_why) > dsred.CAP,
            # 同格异码（A-4）：一格同时给出两个原因时的第二个码。分桶只放第一个
            # （一格一码），冲突单独留账——「静默吞掉」与「报出来但只当提醒」是两回事。
            "not_judged_why_conflict": sorted(set(nj_conflict))[:dsred.CAP],
            # 单位（B-2，2026-12-12）：标签是「同格异码 N 格」，所以这里数**格**。
            # 原来写 `len(nj_conflict)` 数的是记录条数：一格出现三个码会追加两条
            # （`k=a|b`、`k=a|c`），同一个单位被数成条目数——A-1 同型错。
            # 去重按「等号前那段」（格子键），不按整条字符串，否则两条仍然算两格。
            # 代价（失效条件）：同格叠了几个码从此看不出来；真要那一位得另加字段，
            # 不许再让一个字段兼两义。
            "not_judged_why_conflict_total": len({x.split("=", 1)[0] for x in nj_conflict}),
            "judged": judged,
            "considered": considered,
            # 读不懂的 coverage 格数（B-1 写侧）：与读侧 `unreadable_fields` 同一个
            # 意思——「0」是读了没有，「N」是没读出来。两者不许合并成一个数。
            "coverage_unreadable": cov_bad,
            "coverage": thin,
            "baseline": base,
            # 逐项身份（K-20）：一项 = 一个越界格子 `表:列:判据`。
            # 键里带 `check` 是必须的：`ids` 只到 `表:列`，同一列被两条判据同时判红
            # 时会映到同一个键（`red_items_dup` 会把它报出来，但那时差集已经不可用了）。
            **dsred.payload(item_keys, total=red + yellow),
        },
    }


JOBS = [
    ("data_contract", "check_data_contract.py", from_contract),
    ("source_values", "check_source_values.py", from_values),
]


def main(argv: list[str]) -> int:
    quiet = "--quiet" in argv
    record = "--no-record" not in argv
    only = ""
    dsn = os.environ.get("FDE_CLIENT_DSN", DSN_DEFAULT)
    for a in argv:
        if a.startswith("--only="):
            only = a.split("=", 1)[1]
        elif a.startswith("--dsn="):
            dsn = a.split("=", 1)[1]

    worst = 0
    rows: list[dict] = []
    for check_id, script, translate in JOBS:
        if only and only != check_id:
            continue
        t0 = time.perf_counter()
        jp = _tmp_json()
        code, out = _run_judge(script, jp)
        if code >= 2:
            print(f"[崩] {check_id}（{script}）exit={code}：", file=sys.stderr)
            print(out[-800:], file=sys.stderr)
            worst = 2
            continue
        row = translate(_read_json(jp))
        row["duration_ms"] = int((time.perf_counter() - t0) * 1000)
        rows.append(row)
        if not quiet:
            for ln in out.splitlines():
                print("    " + ln)
        if row["status"] == "fail":
            worst = max(worst, 1)
        elif row["status"] == "warn" and worst == 0:
            worst = 1

    for r in rows:
        # 红/黄分开显示：`warn` 那一行原来是「4 件」，读起来像四件红（K-16）。
        print(f"[{r['status']:4s}] {r['check_id']:<14} 红 {r['red_count']} / 黄 {r.get('yellow_count', 0)}"
              f"（ids {len(r['details'].get('ids') or [])} 个 · {r['duration_ms']} ms）")
        if record:
            try:
                run_id = runlog.record(
                    r["check_id"], r["status"], r["red_count"], r["duration_ms"],
                    dataset=r["dataset"], details=r["details"], dsn=dsn,
                    yellow_count=r.get("yellow_count", 0),
                )
                print(f"        台账 → run_id={run_id}")
            except Exception as e:  # 写不进去要说出来：缺一条台账，页面就会掉一类
                print(f"[warn] 台账没写进去：{type(e).__name__}: {e}", file=sys.stderr)
                worst = 2
    if not rows:
        print("[warn] 没有跑任何判据（--only 写错？）", file=sys.stderr)
        return 2
    return worst


if __name__ == "__main__":
    try:
        raise SystemExit(main(sys.argv[1:]))
    except SystemExit:
        raise
    except Exception:
        print("接线脚本自己崩了（这一轮不能当「没问题」）：", file=sys.stderr)
        traceback.print_exc()
        raise SystemExit(2)

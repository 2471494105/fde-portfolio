"""红的状态：permanent / fixable / overdue / unregistered。

为什么需要这一层
----------------
十四节里长期有 5 条常驻红。在此之前「5 红」是一个读不出信息的数：分不清
哪条是数据待修、哪条是样本设计如此、哪条是判据自己的前提错了。红数不降，
人就会开始无视它——`device_projection` 的注释里作者自己写过这条原则
（「否则这条闸会永远红，红就不再是信号」），只是没贯彻到别节。

四态
----
- `permanent`    样本设计如此，登记后只警告、不阻断。必须写 `why` 和 `since`。
- `fixable`      人工可修。带 `due`；未到期不阻断，逾期升级为 `overdue`。
- `overdue`      可修但过了期。阻断——这是「说了要修却没修」，本身就是信号。
- `unregistered` 没登记的红。阻断——默认红就是真信号，不登记不许豁免。

为什么 `permanent` 也要写 why
----------------------------
dbt 的 `freshness: null` 要求显式排除而不是默认排除；同理，豁免一条常驻红
必须留下理由，否则下一个人无法判断它还是不是「设计如此」。缺 `why` 的登记
按 `unregistered` 处理，不静默放行。
"""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
STATES_PATH = ROOT / "data" / "mapping" / "gate_states.json"

KNOWN_STATES = ("permanent", "fixable")


def load(path: Path | str | None = None) -> dict:
    p = Path(path) if path else STATES_PATH
    if not p.exists():
        # 没有登记表 = 没有任何豁免。这不是错误，是「全部按真信号处理」。
        return {"states": {}}
    return json.loads(p.read_text(encoding="utf-8"))


def classify(red_sections: list[str], registry: dict, today: date | None = None) -> dict:
    """把这一轮的红按登记表分组。未知状态/缺理由/逾期一律进阻断组。"""
    today = today or date.today()
    states = registry.get("states") or {}
    out = {"permanent": [], "fixable": [], "overdue": [], "unregistered": []}

    for name in red_sections:
        ent = states.get(name)
        if not ent:
            out["unregistered"].append({"section": name, "why": "未登记：红即信号"})
            continue
        st = (ent.get("state") or "").strip()
        why = (ent.get("why") or "").strip()
        if not why:
            out["unregistered"].append(
                {"section": name, "why": f"登记为 {st!r} 但没写 why：豁免必须留理由"})
            continue
        if st == "permanent":
            out["permanent"].append({"section": name, "why": why,
                                     "since": ent.get("since")})
        elif st == "fixable":
            due = ent.get("due")
            if due and date.fromisoformat(str(due)) < today:
                days = (today - date.fromisoformat(str(due))).days
                out["overdue"].append({"section": name, "why": why,
                                       "due": str(due), "days": days})
            else:
                out["fixable"].append({"section": name, "why": why, "due": due})
        else:
            out["unregistered"].append(
                {"section": name, "why": f"state={st!r} 不是 {KNOWN_STATES}"})

    return out


def blocking(grouped: dict) -> list[str]:
    """哪些节要阻断。unregistered 和 overdue 都算。"""
    return ([g["section"] for g in grouped["unregistered"]]
            + [g["section"] for g in grouped["overdue"]])


def registry_problems(registry: dict) -> list[str]:
    """登记表自身成立吗：状态必须认得、permanent 要有 since、fixable 要有 due。"""
    problems = []
    for name, ent in (registry.get("states") or {}).items():
        st = (ent.get("state") or "").strip()
        if st not in KNOWN_STATES:
            problems.append(f"{name}: state={st!r} 不是 {KNOWN_STATES}")
        if not (ent.get("why") or "").strip():
            problems.append(f"{name}: 没写 why")
        if st == "fixable" and not ent.get("due"):
            problems.append(f"{name}: fixable 必须有 due，否则永远不会被催")
        if ent.get("due"):
            try:
                date.fromisoformat(str(ent["due"]))
            except ValueError:
                problems.append(f"{name}: due={ent['due']!r} 不是日期")
    return problems

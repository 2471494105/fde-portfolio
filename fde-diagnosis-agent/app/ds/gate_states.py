"""红的状态：permanent / fixable / external / overdue / unregistered。

为什么需要这一层
----------------
十四节里长期有 5 条常驻红。在此之前「5 红」是一个读不出信息的数：分不清
哪条是数据待修、哪条是样本设计如此、哪条是判据自己的前提错了。红数不降，
人就会开始无视它——`device_projection` 的注释里作者自己写过这条原则
（「否则这条闸会永远红，红就不再是信号」），只是没贯彻到别节。

五态
----
- `permanent`    样本设计如此（判据需要靶子），登记后只警告、不阻断。必须写 `why` 和 `since`。
- `fixable`      人工可修。带 `due`；未到期不阻断，逾期升级为 `overdue`。
- `external`     外部事实：本仓库修不了（客户侧未给 / 需第三方重导）。必须写
                 `why` + `owner` + `review_by`。不阻断，但它不是「放行」——有出口的
                 节，红会变成客户问题单（见 `eval/observer_expect.json` 的 consumer）。
- `overdue`      可修但过了期。阻断——这是「说了要修却没修」，本身就是信号。
- `unregistered` 没登记的红。阻断——默认红就是真信号，不登记不许豁免。

为什么 `permanent` 也要写 why
----------------------------
dbt 的 `freshness: null` 要求显式排除而不是默认排除；同理，豁免一条常驻红
必须留下理由，否则下一个人无法判断它还是不是「设计如此」。缺 `why` 的登记
按 `unregistered` 处理，不静默放行。

为什么 `external` 的 `review_by` 到期不自动阻断（2026-12-13）
------------------------------------------------------------
`ref_integrity` 曾登成 `fixable` 并挂 `due 2026-12-10`，而它红的那一行
（`biz_defect_record#9001 / CX-999`）是 DOC-75 跨表引用判据唯一的靶子。到期后
整轮阻断，从 12-11 起红了三天没人看见——因为到期日制造的是一种「按日历变红」
的信号：它证明时间过去了，不证明事情变坏了。

`external` 等的是别人（客户补录、源端重导），等多久不由本仓库决定，所以到期
只打印一行「需复查」，不阻断。代价写在这里：没人读那行提醒，这条登记就会一直
躺在表里；机器只能提醒，判它是否仍然成立要人读 `why`。
"""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
STATES_PATH = ROOT / "data" / "mapping" / "gate_states.json"

KNOWN_STATES = ("permanent", "fixable", "external")


def load(path: Path | str | None = None) -> dict:
    p = Path(path) if path else STATES_PATH
    if not p.exists():
        # 没有登记表 = 没有任何豁免。这不是错误，是「全部按真信号处理」。
        return {"states": {}}
    return json.loads(p.read_text(encoding="utf-8"))


def state_of(name: str, registry: dict | None = None) -> str:
    """这条判据现在登记成什么；没登记返回 `""`。

    「没登记」返回空串而不是 `"unregistered"`：`unregistered` 是 classify 分组里的一个
    桶，不是一种状态。把两者混成一个词，迟早有人写 `if state == "unregistered"` 去判红。
    """
    reg = load() if registry is None else registry
    ent = (reg.get("states") or {}).get(name) or {}
    return (ent.get("state") or "").strip()


def split_reds(red_sections: list[str], registry: dict,
               today: date | None = None) -> tuple[list[str], list[str]]:
    """把红分成「登记过的」与「新信号」。返回 (known, new)。

    登记的资格只有一种：`state` 属于 `KNOWN_STATES`、写了 `why`、且 fixable 没过期。
    缺 `why` 或状态拼错的条目**不算登记**——那是登记表的错，不是数据的问题，
    但它必须以红出现在屏幕上（否则一条写坏的登记就能永久静音一道闸）。

    依据 SRE Book ch.6「Every page should be actionable」的反面：常驻红是噪音，
    噪音会让人「ignoring a real page that's masked by the noise」。所以常驻红不进退出码；
    但「登记项转绿」（判据失效）由 `check_registry_liveness` 单独盯，两个方向都不静默。
    """
    today = today or date.today()
    grouped = classify(red_sections, registry, today)
    known = [x["section"] for k in ("permanent", "external", "fixable") for x in grouped[k]]
    new = [x["section"] for k in ("overdue", "unregistered") for x in grouped[k]]
    return sorted(known), sorted(new)


def classify(red_sections: list[str], registry: dict, today: date | None = None) -> dict:
    """把这一轮的红按登记表分组。未知状态/缺理由/逾期一律进阻断组。"""
    today = today or date.today()
    states = registry.get("states") or {}
    out = {"permanent": [], "fixable": [], "external": [],
           "overdue": [], "unregistered": []}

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
        elif st == "external":
            out["external"].append({"section": name, "why": why,
                                    "owner": ent.get("owner"),
                                    "review_by": ent.get("review_by")})
        else:
            out["unregistered"].append(
                {"section": name, "why": f"state={st!r} 不是 {KNOWN_STATES}"})

    return out


def blocking(grouped: dict) -> list[str]:
    """哪些节要阻断。unregistered 和 overdue 都算。"""
    return ([g["section"] for g in grouped["unregistered"]]
            + [g["section"] for g in grouped["overdue"]])


ABORT_STATES = ("permanent", "external")


def classify_aborted(sections: list[str], registry: dict) -> dict:
    """拒跑（本节明确不给结论）也要分类（2026-12-13）。

    为什么：`check_schema` 的 15 节里，`device_station` 的前提自检在这份样本上
    恒成立（过半设备横跨多工位），它拒跑，于是整个入口恒退 3。runner 把 3 记
    「未观测」——5 节红 + 1 节拒跑的运行读起来像「什么都没测成」，红就没人看了。

    拒跑不该和红共用一套豁免逻辑：`fixable` 对拒跑没有意义（没有可修的红），
    所以这里只认两种登记——`permanent`（前提在这份样本上就是不成立，设计如此）
    与 `external`（前提靠外部给，等别人）。缺 `why`、缺 `since`/`owner+review_by`
    的一律回到「未登记」，按真信号处理。

    一手依据：JUnit Assumptions——前置不成立是 aborted，不是 failed；但前提要
    显式 assume，不能默认成立。这里是「登记即 assume」。
    """
    states = registry.get("states") or {}
    known, unregistered = [], []
    for name in sections:
        ent = states.get(name)
        st = ((ent or {}).get("state") or "").strip()
        why = ((ent or {}).get("why") or "").strip()
        if not ent:
            unregistered.append({"section": name, "why": "未登记：拒跑即真信号"})
            continue
        if st not in ABORT_STATES:
            unregistered.append(
                {"section": name, "why": f"state={st!r} 不适用拒跑，只认 {ABORT_STATES}"})
            continue
        if not why:
            unregistered.append({"section": name, "why": f"登记为 {st!r} 但没写 why"})
            continue
        if st == "permanent" and not ent.get("since"):
            unregistered.append({"section": name, "why": "permanent 拒跑没写 since"})
            continue
        if st == "external" and not ((ent.get("owner") or "").strip()
                                     and ent.get("review_by")):
            unregistered.append({"section": name, "why": "external 拒跑没写 owner+review_by"})
            continue
        known.append({"section": name, "state": st, "why": why})
    return {"known": known, "unregistered": unregistered}



def review_due(registry: dict, today: date | None = None) -> list[dict]:
    """`external` 里复查日已过的条目。只供打印提醒，不参与阻断（见模块注释）。"""
    today = today or date.today()
    out = []
    for name, ent in (registry.get("states") or {}).items():
        if (ent.get("state") or "").strip() != "external":
            continue
        rb = ent.get("review_by")
        if not rb:
            continue
        try:
            if date.fromisoformat(str(rb)) < today:
                out.append({"section": name, "review_by": str(rb),
                            "owner": ent.get("owner")})
        except ValueError:
            continue
    return out


def registry_problems(registry: dict) -> list[str]:
    """登记表自身成立吗：状态必须认得、理由必填、每态必带它该带的日期/归属。"""
    problems = []
    for name, ent in (registry.get("states") or {}).items():
        st = (ent.get("state") or "").strip()
        if st not in KNOWN_STATES:
            problems.append(f"{name}: state={st!r} 不是 {KNOWN_STATES}")
        if not (ent.get("why") or "").strip():
            problems.append(f"{name}: 没写 why")
        if st == "permanent" and not ent.get("since"):
            problems.append(f"{name}: permanent 必须有 since，否则「设计如此」没有起点")
        if st == "fixable" and not ent.get("due"):
            problems.append(f"{name}: fixable 必须有 due，否则永远不会被催")
        if st != "fixable" and ent.get("due"):
            # 2026-12-13：ref_integrity 是 permanent 却被挂了 due，到期后按日历变红。
            problems.append(f"{name}: 只有 fixable 能挂 due，{st!r} 不该有到期日")
        if st == "external":
            if not (ent.get("owner") or "").strip():
                problems.append(f"{name}: external 必须有 owner，否则没人知道在等谁")
            if not ent.get("review_by"):
                problems.append(f"{name}: external 必须有 review_by，否则永远不会被复查")
        if ent.get("due"):
            try:
                date.fromisoformat(str(ent["due"]))
            except ValueError:
                problems.append(f"{name}: due={ent['due']!r} 不是日期")
        if ent.get("review_by"):
            try:
                date.fromisoformat(str(ent["review_by"]))
            except ValueError:
                problems.append(f"{name}: review_by={ent['review_by']!r} 不是日期")
    return problems

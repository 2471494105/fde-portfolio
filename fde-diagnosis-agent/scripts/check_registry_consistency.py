"""两本登记账必须说同一件事：`data/mapping/gate_states.json` 与 `eval/observer_expect.json`。

为什么需要（2026-12-13）
------------------------
同一节在两本账里各写了一份归属与日期，改一本忘另一本，就会出现三种说法并存：

- `ref_integrity`：红账说 `fixable` + `due 2026-12-10`（逾期即阻断），覆盖账说
  `consumer: null` + `due 2027-03-31`（无主、明年才到期）。12-11 起整轮阻断，
  而它红的 `biz_defect_record#9001 / CX-999` 是 DOC-75 判据唯一的靶子。
- `time_alignment`：覆盖账已判 `registered`（不判），红账还挂着 `due 2026-12-20`。

两本单独看都自洽，合起来错。没有任何一处代码同时读它们——所以这条闸就是那处代码。

五条规则，每条都说清违反时会怎样
--------------------------------
1. 红账里的每一节，覆盖账必须有身份：豁免一条红却没有观测对象，下一轮没人接。
2. 覆盖账独有的节必须在 `ALLOW_OBSERVER_ONLY` 里写明理由（当前只有 `device_station`）。
3. 同一节两边都写了日期（红账 `due`/`review_by`、覆盖账 `due`）时必须同值：
   日期是承诺，不是备注。
4. 定性必须能对上：`fixable`（说好要修）不能同时是 `registered`（说不判）；
   `external`（等别人）必须有出口——覆盖账的 `consumer` 或 `registered`，二者其一。
5. 红账自身成立：复用 `app.ds.gate_states.registry_problems`（未知状态 / 缺 why /
   非 `fixable` 挂 `due`）。

失效条件
--------
- 本闸只比两份 JSON 的**结构**，不比「这条红现在是否还在」。红是否在，由
  `check_schema.py` 与 `check_gate_coverage.py` 各跑一遍真库回答。
- `ALLOW_OBSERVER_ONLY` 是白名单，必须人手维护；加进去的节从此不再被规则 1 管，
  只在理由那行留痕。理由写不清就不许加。
- 两本账都用节名做键（不含 gate 前缀）。改名/拆节时两边必须同时改，本闸会发现。
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.ds import gate_states  # noqa: E402

STATES = ROOT / "data" / "mapping" / "gate_states.json"
OBSERVER = ROOT / "eval" / "observer_expect.json"


# 只在覆盖账里有身份的节。加一条必须写清「为什么不进红账」，写不清就不许加。
ALLOW_OBSERVER_ONLY = {
    "device_station": (
        "拒跑节（exit 3）：前提不成立时明确不给结论、不产红，所以不需要红分登记；"
        "它的「无结论」由覆盖闸的 consumer/due 管（DOC-139 粒度待重定）"
    ),
}


def problems(states_registry: dict, observer: dict) -> list[str]:
    """两本账对不上几处。返回人话，一处一条；空列表 = 一致。"""
    out = list(gate_states.registry_problems(states_registry))
    sts = states_registry.get("states") or {}
    ents = observer.get("entries") or {}

    # 规则 1：红账有、覆盖账没有 → 豁免没有观测对象
    for name in sts:
        if name not in ents:
            out.append(f"{name}: 红账有登记、覆盖账没有身份 —— 豁免没有观测对象，下一轮红没人接")

    # 规则 2：覆盖账独有 → 必须在白名单
    for name in ents:
        if name not in sts and name not in ALLOW_OBSERVER_ONLY:
            out.append(f"{name}: 覆盖账有身份、红账没登记 —— 它红了会被当成未登记（阻断）")

    for name in sorted(set(sts) & set(ents)):
        ent_state = sts[name] or {}
        ent_obs = ents[name] or {}
        st = (ent_state.get("state") or "").strip()
        registered = bool(ent_obs.get("registered"))
        consumer = ent_obs.get("consumer")

        # 规则 3：日期同值
        d_state = ent_state.get("due") or ent_state.get("review_by")
        d_obs = ent_obs.get("due")
        if d_state and d_obs and str(d_state) != str(d_obs):
            out.append(
                f"{name}: 两本账日期不一致（红账 {d_state} / 覆盖账 {d_obs}）"
                f"—— 同一件事只能有一个到期日")

        # 规则 4：定性映射
        if st == "fixable" and registered:
            out.append(f"{name}: 红账说 fixable（要修）而覆盖账说 registered（不判）—— 两种说法并存")
        if st == "external" and not (consumer or registered):
            out.append(f"{name}: 红账说 external（等别人）而覆盖账既没出口也没登记 —— 等的人不会被叫到")

    return out


def main(argv: list[str] | None = None) -> int:
    states = json.loads(STATES.read_text(encoding="utf-8"))
    observer = json.loads(OBSERVER.read_text(encoding="utf-8"))
    found = problems(states, observer)
    n_state = len(states.get("states") or {})
    n_obs = len(observer.get("entries") or {})
    if found:
        print(f"两本账对不上：{len(found)} 处（红账 {n_state} 节 / 覆盖账 {n_obs} 节）")
        for p in found:
            print(f"  ! {p}")
        return 1
    print(f"两本账一致：红账 {n_state} 节 / 覆盖账 {n_obs} 节"
          f"（白名单 {len(ALLOW_OBSERVER_ONLY)} 节：{', '.join(sorted(ALLOW_OBSERVER_ONLY))}）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())


# ── 门籍：`scripts/gate_manifest.py` 扫这个字典（说明见 `DOC-187`）─────────────
# budget_s=60 是 Bazel 的 small→short 档（tests 的 size 决定 timeout），实测本机 0.6 s，
# 留约 100 倍余量。失效条件：这道闸以后若开始读全量日志或连远端库，
# 60 s 就会变成假保证——那时该换环，不是把数字调大。
GATE = {
    "label": "两本账一致",
    "judges": "registry:two_ledgers",
    "ring": 0,
    "deps": "none",
    "severity": "block",
    "owner": "data/mapping/source_schema/",
    "promotion": "blocking",
    "budget_s": 60,
    "prove": "tests.test_registry_consistency.MappingRules.test_fixable_cannot_also_be_registered",
}

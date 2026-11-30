"""工具层冒烟：4 个意图工具逐个真实调库，检查返回结构和关键数字。

改了什么（2026-11-30，DOC-98 / DOC-100）：8 个查询工具合成 `inspect_device`
（"看哪一面"从选工具变成传 aspects），工单的查与建合成 `work_order(action=…)`。
`search_manual` 与 `check_doc_conflict` 刻意没合，名字不变。

这份脚本的价值在"换台机器装完能不能跑通"，所以它必须跟着工具层一起改——
旧版本在合成当天就 ImportError 了，而没人跑它，于是坏了三天没人知道。
"""

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.tools import TOOL_IMPLS  # noqa: E402


def run(name, **kwargs):
    print(f"\n--- {name} {kwargs} ---")
    try:
        res = TOOL_IMPLS[name](**kwargs)
    except Exception as exc:
        print(f"!! 异常: {type(exc).__name__}: {exc}")
        return None
    text = json.dumps(res, ensure_ascii=False, default=str)
    print(text[:600] + ("..." if len(text) > 600 else ""))
    # 查无的分面会挂在 unavailable 上：不报错、但那一面确实没查
    if isinstance(res, dict) and res.get("unavailable"):
        print(f"  [查无] {res['unavailable']}")
    return res


def main():
    # 一次调用四面全查；下面的单面调用用来验分面隔离
    run("inspect_device", device_id="CX-101")

    r = run("inspect_device", device_id="CX-101", aspects="defect", group_by="station")
    if r and r.get("defect", {}).get("groups"):
        top = r["defect"]["groups"][0]
        print(f"  [检查] 1号工位占比最高: {top['key']} = {top['rate']:.1%}")

    r = run("inspect_device", device_id="CX-102", aspects="defect", group_by="batch")
    if r and r.get("defect", {}).get("groups"):
        g = r["defect"]["groups"][0]
        print(f"  [检查] 批次集中: {g['key']} = {g['rate']:.1%}")

    r = run("inspect_device", device_id="CX-104", aspects="calibration")
    cal = (r or {}).get("calibration") or {}
    if cal.get("records"):
        print(f"  [检查] 最近标定漂移: {cal['records'][0]['drift_mm']} mm, 趋势 {cal.get('drift_trend')}")

    r = run("inspect_device", device_id="CX-101", aspects="light")
    light = (r or {}).get("light") or {}
    if "over_life_hours" in light:
        print(f"  [检查] 超出额定 {light['over_life_hours']} 小时")

    r = run("search_manual", query="光源亮度设定标准值", top_k=2)
    if r and r.get("chunks"):
        print(f"  [检查] 命中 {len(r['chunks'])} 块, 首条来源: {r['chunks'][0]['source_doc']}")

    r = run("check_doc_conflict", param_name="光源亮度设定")
    if r:
        print(f"  [检查] has_conflict={r.get('has_conflict')}, 取值数={r.get('value_count')}")

    # 幂等验证：连续建两次单（第二次必须命中 deduped，单号一致）
    payload = dict(
        device_id="CX-101",
        root_cause="光源超额定寿命导致亮度衰减",
        root_cause_code="light_degradation",
        severity="high",
        actions=["更换光源", "复标定并验证 50 件标准样件"],
        evidence_refs=["inspect_device#defect.groups[0].rate", "inspect_device#light.over_life_hours"],
    )
    first = run("work_order", action="create", **payload)
    second = run("work_order", action="create", **payload)
    if first and second and first.get("order_id"):
        print(f"  [检查] 幂等: 第一次 deduped={first['deduped']}, 第二次 deduped={second['deduped']}, "
              f"单号一致={first['order_id'] == second['order_id']}")

    r = run("work_order", action="query", device_id="CX-101")
    if r:
        print(f"  [检查] 查工单 count={r.get('count')} state={r.get('state')}")


if __name__ == "__main__":
    main()

# -*- coding: utf-8 -*-
"""闸：被点名当基线的那份报告，必须是跑全量的。

为什么要这道闸
-------------
F-18 记的是「无金丝雀：新版本直接切全量，坏了才知道」，判据栏挂 ML Test Score 的
I6。复查时先去找载体：这个项目**没有部署、没有灰度**（DOC-145 自己写着
`| I6 | 上线前有金丝雀 | 无部署、无灰度 | 0 |`）。硬造一个"部分流量 → 观察窗口"
的流程，只会得到一套没人用的假流程。

但这个项目里有一样东西等价：**报告**。一次跑批就是一次"上线"，而 README 首页那些
数字（27 条、稳定率、耗时）全部挂在**某一份**报告上。如果那份报告只跑了几条，
首页就等于在拿一个没验过的版本对外宣称结果。金丝雀防的正是这件事——别把没验过的
东西当成品。所以闸落在"基线必须是跑全的"。

`run_eval.py` 已经把这件事记对了：`scope` 按 `len(targets) == len(cases)` 分成
full / subset，`only` 非空就是子集。缺的不是记录，是**没有东西检查这份记录**。
2026-12-12 复查：入库的 88 份报告里，`evaluated` 出现过 1/2/3/4/5/27 各种值，
而带 `scope` 字段的只是最近那批——旧报告连字段都没有，光看文件名和 evaluated
根本分不出"我故意只跑 3 条验证一下"和"跑到第 3 条崩了"。

四条判据
--------
1. README 里点名的基线报告必须存在且能解析。
2. `meta.scope` 必须是 `full` 或 `capability`。`subset` 直接红。
3. `meta.evaluated` 必须等于 `meta.cases_total`。差一条也不算全量。
4. `meta.only` 必须为空。选了子集跑出来的，就不是全量。

口径复用
--------
"点名的哪一份"不在本脚本里重新解析，直接 import `check_readme_numbers.declared_baseline`。
那份函数踩过三次坑（`_only` / `_cap` / k=3 三轮报告的字典序），口径只该有一处；
在这里再抄一遍正则，下一次踩坑就是两个人各改一半。

退出码
------
0 绿 / 1 红 / 3 跑不了（README 读不到、点名文件不在、报告不是合法 JSON）。

    python scripts/check_baseline_full.py

失效条件
--------
- 若某天同时存在"全量基线"与"能力套基线"两套首页数字，本闸只核 README 里第一次
  出现的那份。两套都点名时，要给本脚本加参数，别让它猜。
- 合规性靠 `scope` 这三个字。若 `run_eval.py` 改了字段名而这里没跟，闸会报
  "缺 scope" —— 那是它该有的反应，不是它坏了。
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
for p in (ROOT, ROOT / "scripts"):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

FULL_SCOPES = ("full", "capability")


def check(report: dict, name: str = "") -> list[str]:
    """判据 2-4。纯函数，测试直接调。"""
    out: list[str] = []
    meta = report.get("meta")
    if not isinstance(meta, dict):
        return [f"{name} 没有 meta，判不了它跑的是不是全量"]

    scope = meta.get("scope")
    evaluated = meta.get("evaluated")
    total = meta.get("cases_total")
    only = meta.get("only") or []

    if scope is None:
        # 缺字段不等于跑全了。旧报告确实没有这个字段，所以这里会红——
        # 那是对的：拿一份"看不出跑没跑全"的报告当基线，就等于没有这道闸。
        out.append(f"{name} 的 meta 里没有 scope，无法证明它跑的是全量")
    elif scope not in FULL_SCOPES:
        out.append(f"{name} 的 scope 是 {scope!r}，只有 {'/'.join(FULL_SCOPES)} 能当基线")

    if not isinstance(evaluated, int) or not isinstance(total, int):
        out.append(f"{name} 的 evaluated/cases_total 不是整数（{evaluated!r}/{total!r}）")
    elif evaluated != total:
        out.append(f"{name} 只跑了 {evaluated}/{total} 条——基线必须是跑全的那一份")

    if only:
        out.append(f"{name} 的 only 非空（{only}）——选了子集跑的，不是全量")

    return out


def main() -> int:
    try:
        from check_readme_numbers import declared_baseline
    except Exception as exc:  # noqa: BLE001 —— 跑不了就说跑不了，不装绿
        print(f"[跑不了] 取不到轻基线口径：{exc}")
        return 3

    baseline = declared_baseline()
    if baseline is None:
        print("[红] README 里没有点名任何 report_2*.json 基线")
        print("     首页数字必须挂在某一份具体报告上，匿名的不算。")
        return 1

    try:
        report = json.loads(baseline.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        print(f"[跑不了] 基线报告读不了：{baseline.name}: {exc}")
        return 3

    problems = check(report, baseline.name)
    if problems:
        print(f"红：{len(problems)} 处")
        for p in problems:
            print("  " + p)
        return 1

    meta = report["meta"]
    print(
        f"绿：基线 {baseline.name} 跑全了"
        f"（{meta['evaluated']}/{meta['cases_total']}，scope={meta['scope']}，only 为空）"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())

# ── 门籍：`scripts/gate_manifest.py` 扫这个字典（说明见 `DOC-187`）─────────────
# 只读 README 与一份 json，不连库；0.4 s（实测）。失效条件：README 换点名文件后编号不变即可。
GATE = {
    "label": "基线必须跑全",
    "judges": "baseline:full_run",
    "ring": 0,
    "deps": "none",
    "severity": "block",
    "owner": "eval/",
    "promotion": "blocking",
    "budget_s": 60,
    "prove": "tests.test_baseline_full.基线判据.test_子集不许当基线",
}

# -*- coding: utf-8 -*-
"""跑全部单测，但按「护栏 / 快照」两级报数。

2026-12-01 之前我一直用"761 全绿"当质量结论。那是个总数，把两种完全不同的
东西加在了一起：

- **护栏**：现实变了也不许改的（参考解全绿、三态不进分母、字面量要有来源）。
  它红 = 这份评测此刻不可信，别交付。
- **快照**：钉"现在是什么样"的（60 个关键词、27 条用例、缓存条数）。
  它红 = 有人动了东西，先确认是"改动"还是"漂移"，然后同步照片。

只报总数时，看到"1 红"根本分不清是哪一种，于是两种都按"小问题"处理。

用法
    python -X utf8 scripts/test_report.py          # 分级报数
    python -X utf8 scripts/test_report.py --list   # 列出所有护栏及其理由

退出码：有护栏失败或被跳过 → 1；只有快照红 → 1（但要看清提示）；全绿 → 0。
"""

import io
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
for p in (str(ROOT), str(ROOT / "tests")):
    if p not in sys.path:
        sys.path.insert(0, p)

from gatelib import gate_reason, iter_cases, split  # noqa: E402


def run():
    loader = unittest.TestLoader()
    suite = loader.discover(str(ROOT / "tests"))
    cases = list(iter_cases(suite))
    result = unittest.TextTestRunner(stream=io.StringIO(), verbosity=0).run(suite)
    bad = {t.id() for t, _ in result.failures} | {t.id() for t, _ in result.errors}
    skipped = {t.id() for t, _ in getattr(result, "skipped", [])}
    return cases, bad, skipped, result


def main(argv):
    cases, bad, skipped, result = run()
    gates, snaps = split(cases)

    if "--list" in argv:
        print(f"护栏 {len(gates)} 条：")
        for g in sorted(gates, key=lambda c: c.id()):
            print(f"  {g.id()}\n      {gate_reason(g)}")
        return 0

    g_bad = [g for g in gates if g.id() in bad]
    g_skip = [g for g in gates if g.id() in skipped]
    s_bad = [s for s in snaps if s.id() in bad]
    s_skip = [s for s in snaps if s.id() in skipped]

    print(f"总数     {len(cases)} 条（护栏 {len(gates)} · 快照 {len(snaps)}）")
    print(f"护栏     {len(gates) - len(g_bad) - len(g_skip)}/{len(gates)} 通过"
          f"{f'，跳过 {len(g_skip)}（= 没有看守）' if g_skip else ''}")
    print(f"快照     {len(snaps) - len(s_bad) - len(s_skip)}/{len(snaps)} 通过"
          f"{f'，跳过 {len(s_skip)}' if s_skip else ''}")

    if g_bad or g_skip:
        print("\n!! 护栏没守住——这份评测此刻不可信，别拿它下结论：")
        for g in g_bad:
            print(f"  FAIL {g.id()}\n       {gate_reason(g)}")
        for g in g_skip:
            print(f"  SKIP {g.id()}\n       {gate_reason(g)}（被跳过 = 没在看）")

    if s_bad:
        print("\n快照不一致（先分辨是「改动」还是「漂移」）：")
        for s in s_bad:
            print(f"  FAIL {s.id()}")

    if not (g_bad or g_skip or s_bad or s_skip):
        print("\n全绿。注意这只说明护栏没被破、照片与现实一致，"
              "不说明评测能测出真问题。")
    return 0 if not (g_bad or g_skip or s_bad) else 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))

"""台账状态枚举：写进去的每一档都必须在下游有人认，且枚举本身不许偷偷退化。

为什么单开一个文件：`STATUSES` 是**跨模块契约**（`runlog.record` 只收这几档，
`collect_issues` 只产这几档，`alerts.plan_transition` 按这几档分支）。三处各改一处、
漏一处的后果不是报错，是**某一档悄悄落进 else 分支被当成红**——正是
`al.skipped` 加进来时最容易踩的那一脚（`sev = amber if warn else red`）。

这里钉两件事：
1. 五态齐全且不重名（少一档 → `record` 拒写，巡检整轮丢记录）；
2. `collect_issues` 真产出的状态都在枚举里（产一个枚举外的值 → 台账写入抛异常，
   而异常在巡检里只表现为「这条判据没记录」，看起来像没跑）。
"""

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
for p in (ROOT, ROOT / "scripts"):
    sys.path.insert(0, str(p))

import collect_issues  # noqa: E402
from app.ds import runlog  # noqa: E402


def _payload(findings):
    return {"client": "client_mes",
            "tables": [{"table": "t", "findings": findings, "coverage": [],
                        "profile": {}}]}


class StatusEnum(unittest.TestCase):
    GATE = "枚举少一档/多一档 → record 拒写或静默落进 else 当红"

    def test_five_states_exact(self):
        self.assertEqual(set(runlog.STATUSES),
                         {"ok", "warn", "fail", "error", "skipped"})
        self.assertEqual(len(runlog.STATUSES), len(set(runlog.STATUSES)), "枚举不许重名")

    def test_unknown_status_rejected_before_any_io(self):
        # `skip` 是最容易被误写的那个（少个 ped）。校验必须在连库之前，
        # 否则这条用例会去连一个测试里不存在的库。
        with self.assertRaises(ValueError) as cm:
            runlog.record("source_values", "skip", 0, 1, dsn="postgresql://no/such")
        self.assertIn("skipped", str(cm.exception))

    def test_every_produced_status_is_in_the_enum(self):
        shapes = {
            "ok": [],
            "warn": [{"column": "c", "check": "range", "severity": "yellow"}],
            "fail": [{"column": "c", "check": "range", "severity": "red"}],
            "skipped": [{"column": "(表)", "check": "stale", "severity": "note"}],
        }
        for want, findings in shapes.items():
            row = collect_issues.from_values(_payload(findings))
            self.assertEqual(row["status"], want)
            self.assertIn(row["status"], runlog.STATUSES,
                          f"collect_issues 产了枚举外的状态 {row['status']!r}")


if __name__ == "__main__":
    unittest.main()

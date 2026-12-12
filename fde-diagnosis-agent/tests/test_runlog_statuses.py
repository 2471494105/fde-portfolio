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


DDL_PATH = ROOT / "data" / "schema_gov_check_run.sql"


def _ddl_text() -> str:
    return DDL_PATH.read_text(encoding="utf-8")


class DdlMatchesCode(unittest.TestCase):
    """库里的约束与本文件的枚举必须逐值相同（F-47）。

    2026-12-12 实测过这条线断掉的样子：K-14 在 `STATUSES` 加了 `skipped`，
    库里 CHECK 还停在四值，探针 `insert ... 'skipped'` 直接
    `CheckViolation: gov_check_run_status_check`。代码说得出口、库不认账，
    中间没有任何一处会红——巡检只是少一行记录，看起来像没跑。
    """

    GATE = "改枚举不改 DDL（或反过来） → 新档位写不进库或旧档位被静默拒"

    def test_status_check_lists_exactly_the_enum(self):
        import re
        m = re.search(r"status = ANY \(ARRAY\[([^\]]+)\]\)", _ddl_text())
        self.assertIsNotNone(m, "DDL 里找不到 status 的 CHECK（ARRAY[...] 形状改了？）")
        in_sql = tuple(re.findall(r"'([^']+)'", m.group(1)))
        self.assertEqual(set(in_sql), set(runlog.STATUSES),
                         f"DDL={sorted(in_sql)} 代码={sorted(runlog.STATUSES)}")

    def test_every_insert_column_exists_in_the_ddl(self):
        """`record()` 的 INSERT 列必须都在建表语句里——加列先改 DDL，再改 INSERT。"""
        import re
        src = (ROOT / "app" / "ds" / "runlog.py").read_text(encoding="utf-8")
        m = re.search(r"INSERT INTO gov_check_run \(([^)]+)\)", src)
        self.assertIsNotNone(m, "runlog 里找不到 INSERT（写法改了？）")
        raw = m.group(1).replace('"', " ").replace("\n", " ")
        insert_cols = {c.strip() for c in raw.split(",") if c.strip()}

        ddl = _ddl_text()
        body = ddl[ddl.index("CREATE TABLE IF NOT EXISTS gov_check_run"):]
        body = body[:body.index("\n);")]
        declared = set(re.findall(r"^\s{4}([a-z_]+)\s+[A-Z]", body, flags=re.M))
        # 老库靠 ALTER 补列，新增列也认这条路（否则「DDL 有、ALTER 也有」要先改 CREATE）
        declared |= set(re.findall(r"ADD COLUMN IF NOT EXISTS ([a-z_]+)", ddl))
        self.assertTrue(declared, "DDL 的建表语句里一个列都没解析出来")
        self.assertEqual(insert_cols - declared, set(),
                         f"INSERT 写了 DDL 里没有的列：{sorted(insert_cols - declared)}")

    def test_both_counts_are_declared(self):
        """红与黄各占一列（K-16）：只有一个计数列时，`red_count` 又会开始兼两个含义。"""
        declared = _ddl_text()
        self.assertIn("red_count", declared)
        self.assertIn("yellow_count", declared)


class IssueCount(unittest.TestCase):
    """`issue_count` 是「件数」的唯一算法：红 + 黄。"""

    GATE = "只看 red_count → 只有黄的一轮被读成零问题，warn 永不出事件"

    def test_sums_red_and_yellow(self):
        self.assertEqual(runlog.issue_count({"red_count": 1, "yellow_count": 3}), 4)

    def test_missing_yellow_counts_as_zero(self):
        """老行（K-16 之前）没有这一列：读成 0，不许炸，也不许猜成红。"""
        self.assertEqual(runlog.issue_count({"red_count": 2}), 2)

    def test_none_is_zero(self):
        self.assertEqual(runlog.issue_count({"red_count": None, "yellow_count": None}), 0)
        self.assertEqual(runlog.issue_count({}), 0)



if __name__ == "__main__":
    unittest.main()

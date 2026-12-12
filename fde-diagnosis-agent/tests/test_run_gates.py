"""`run_gates.py` 与门籍的自检：不许漏闸、不许把「未观测」记成绿、不许门籍说谎。

三个要守的东西（最后一个才是这一版新加的）
----------------------------------------
1. **不许漏闸**：磁盘上每道闸要么有门籍、要么在基线 `gate_unclassified.json` 里；
   基线里不许留着已经分类好的（基线只许减，否则它会退化成第二张手写清单）。
2. **不许把「没库」记成「过了」**：那就是 `DOC-185` 的「没观测到 ≠ 没问题」。
3. **门籍不许自相矛盾**：`deps=db` 的闸进不了 R0/R1（TAP 只收 hermetic 的进提交前）；
   `severity=warn` 的闸不能标 blocking（dbt：warning 不是 error）；`owner` 必须指到真东西。
"""

from __future__ import annotations

import io
import sys
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import scripts.gate_manifest as gm  # noqa: E402
import scripts.run_gates as rg  # noqa: E402

DATA_PLANE = ("scripts/check_client_registry.py", "scripts/check_registry_consistency.py",
              "scripts/check_future_breaks.py")


class ManifestTest(unittest.TestCase):
    def setUp(self):
        self.gates, self.unclassified = gm.load()
        self.by_path = {g["path"]: g for g in self.gates}

    def test_every_gate_has_manifest_or_baseline(self):
        base = set(gm.baseline())
        stray = [p for p in self.unclassified if p not in base]
        self.assertEqual(stray, [],
                         "这些闸既没门籍也不在基线里——等于没人知道它该在哪一环、红了拦不拦人")

    def test_baseline_does_not_rot(self):
        base = set(gm.baseline())
        leftovers = sorted(base & set(self.by_path))
        self.assertEqual(leftovers, [], "这些闸已经有门籍了，基线里那行要删掉（基线只许减）")
        gone = sorted(base - set(gm.gate_paths()))
        self.assertEqual(gone, [], "基线里写了磁盘上不存在的脚本")

    def test_manifest_fields_valid(self):
        bad = []
        for g in self.gates:
            bad += gm.problems(g, g["path"])
        self.assertEqual(bad, [])

    def test_data_plane_classified(self):
        for path in DATA_PLANE:
            self.assertIn(path, self.by_path, f"{path} 必须已有门籍，否则「下次跑会提醒」不成立")
        self.assertEqual(self.by_path["scripts/check_client_registry.py"]["deps"], "db")
        self.assertEqual(self.by_path["scripts/check_registry_consistency.py"]["deps"], "none")
        self.assertEqual(self.by_path["scripts/check_future_breaks.py"]["deps"], "none")

    def test_db_gate_never_in_hermetic_ring(self):
        bad = [(g["path"], g["ring"]) for g in self.gates
               if g["deps"] == "db" and g["ring"] in gm.HERMETIC_RINGS]
        self.assertEqual(bad, [], "连库的闸不许进提交前/合并门（TAP eligibility）")

    def test_ring_budgets_are_bazels(self):
        # 数字必须和 Bazel 的 size→timeout 表一致；改这里就得同时改 gate_manifest 的注释依据。
        self.assertEqual({r: gm.RINGS[r]["budget_s"] for r in sorted(gm.RINGS)},
                         {0: 60, 1: 300, 2: 900, 3: 3600})
        self.assertEqual(gm.BATCH_BUDGET_S, 600)

    def test_unclassified_baseline_count_matches(self):
        payload = gm.baseline()
        self.assertEqual(len(payload), len(set(payload)))
        self.assertEqual(len(payload), len(self.unclassified),
                         "基线的行数要和磁盘上未分类的闸数一致；分类一批就删一行")


class ExitCodeTest(unittest.TestCase):
    def _run(self, codes: dict[str, int], argv=()):
        def fake(script, timeout=3600):
            return codes.get(script, 0), f"{script} 的末行"

        buf = io.StringIO()
        with mock.patch.object(rg, "run_one", fake), redirect_stdout(buf):
            code = rg.main(list(argv))
        return code, buf.getvalue()

    def test_all_green(self):
        code, out = self._run({})
        self.assertEqual(code, rg.EXIT_OK)
        self.assertIn("全过", out)

    def test_red_exits_1(self):
        code, out = self._run({"scripts/check_docs.py": 1})
        self.assertEqual(code, rg.EXIT_RED)
        self.assertIn("有红 1 道", out)
        self.assertIn("文档规范", out)

    def test_unobserved_exit_is_not_green(self):
        code, out = self._run({"scripts/check_client_registry.py": 2})
        self.assertEqual(code, rg.EXIT_UNOBSERVED)
        self.assertIn("未观测", out)
        self.assertIn("不算绿", out)

    def test_skip_db_marks_unobserved(self):
        code, out = self._run({}, ["--skip-db"])
        self.assertEqual(code, rg.EXIT_UNOBSERVED)
        self.assertIn("客户库有没有人认领", out)

    def test_red_wins_over_unobserved(self):
        code, _ = self._run({"scripts/check_docs.py": 1, "scripts/check_client_registry.py": 2})
        self.assertEqual(code, rg.EXIT_RED)

    def test_ring_filter_excludes_other_rings(self):
        _, out = self._run({}, ["--ring", "1"])
        self.assertIn("逐节覆盖", out)
        self.assertNotIn("文档规范", out)

    def test_warn_gate_red_is_yellow_not_red(self):
        warn_gate = {"label": "待观察的新闸", "ring": 0, "deps": "none", "severity": "warn",
                     "owner": "docs/", "promotion": "informing", "budget_s": 60,
                     "path": "scripts/check_docs.py"}
        buf = io.StringIO()
        with mock.patch.object(rg.gm, "load", return_value=([warn_gate], [])), \
                mock.patch.object(rg, "run_one", lambda s, timeout=3600: (1, "红了")), \
                redirect_stdout(buf):
            code = rg.main([])
        self.assertEqual(code, rg.EXIT_OK, "warn 闸红了不许拦人（dbt：warning 不是 error）")
        self.assertIn("黄", buf.getvalue())

    def test_over_budget_is_yellow_not_red(self):
        gate = {"label": "跑慢了的闸", "ring": 0, "deps": "none", "severity": "block",
                "owner": "docs/", "promotion": "blocking", "budget_s": 1,
                "path": "scripts/check_docs.py"}
        buf = io.StringIO()
        with mock.patch.object(rg.gm, "load", return_value=([gate], [])), \
                mock.patch.object(rg, "run_one", lambda s, timeout=3600: (0, "过了")), \
                mock.patch.object(rg.time, "monotonic", side_effect=[0, 0, 5, 5]), \
                redirect_stdout(buf):
            code = rg.main([])
        self.assertEqual(code, rg.EXIT_OK)
        self.assertIn("超预算", buf.getvalue())


if __name__ == "__main__":
    unittest.main()

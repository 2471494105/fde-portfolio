"""`run_gates.py` 的自检：清单不许漏、退出码不许把「未观测」记成绿。

这一条脚本的存在理由只有一个——**「提醒会被看到」不能靠人记得跑它**。
所以它自己的两个弱点必须被守住：

1. 清单漏了一道闸（同事新加一道，忘了加进 `GATES`）→ 跑完显示「全过」，而那一门没开。
   `test_data_plane_gates_listed` 钉住数据面三道；`test_listed_scripts_exist` 钉住
   「清单里写的东西必须真的在磁盘上」（防止改名后清单变成一句空话）。
2. 退出码把「没库」记成「过了」→ 重演 `DOC-185` 的「没观测到 ≠ 没问题」。
   `test_unobserved_exit` 钉住这一条。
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

import scripts.run_gates as rg  # noqa: E402

DATA_PLANE = ("scripts/check_client_registry.py", "scripts/check_registry_consistency.py",
              "scripts/check_future_breaks.py")


class ListTest(unittest.TestCase):
    def test_listed_scripts_exist(self):
        missing = [s for _, s, _ in rg.GATES if not (ROOT / s).is_file()]
        self.assertEqual(missing, [], "清单里写了不存在的脚本，等于那一道永远绿")

    def test_data_plane_gates_listed(self):
        listed = {s for _, s, _ in rg.GATES}
        self.assertEqual([s for s in DATA_PLANE if s not in listed], [],
                         "数据面三道必须进清单，否则「下次跑脚本会发现」不成立")

    def test_no_duplicate_entries(self):
        scripts = [s for _, s, _ in rg.GATES]
        self.assertEqual(len(scripts), len(set(scripts)))


class ExitCodeTest(unittest.TestCase):
    def _run(self, codes: dict[str, int], argv=()):
        def fake(script, timeout=300):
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


if __name__ == "__main__":
    unittest.main()

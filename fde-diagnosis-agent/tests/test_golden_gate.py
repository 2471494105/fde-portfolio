"""golden 闸的反例：判据把一条撑不住的 claim 判过，这道闸就白开了。

为什么这条用例要存在（DOC-187 的 P4）
------------------------------------
`eval/check_golden.py` 是「判据刻度」的体检：它拿人工写的标准答案喂 `_verify_claims`，
判据若把没问题的话判错，说明判据坏了。所以它必须**能红**——否则它只是一段每次都说 OK 的打印。

这条用例故意造一条 ref 指不到任何字段的 claim：正确的判据必须把它记成 ref_bad。
它绿了，说明 golden 闸真的会在判据退化时报错；它红了，说明 `_verify_claims` 不再管 ref 了。
"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from eval import check_golden as golden  # noqa: E402


class GoldenCounterexample(unittest.TestCase):
    def test_坏ref会被判红(self):
        """ref 指不到工具/字段 → 必须有 problems，否则这道闸永远绿。"""
        g = {
            "id": "Z9",                       # 不在 EVIDENCE 里：不取任何真实证据，纯离线
            "final_text": "结论：某工位误判 7 条。",
            "claims": [{"text": "某工位误判 7 条", "value": 7, "ref": "no_such_tool#x.y"}],
        }
        cid, problems, _info = golden.check_one(g)
        self.assertEqual(cid, "Z9")
        self.assertTrue(problems, "ref 指不到字段却判绿——golden 闸失去体检能力")

    def test_声明了工具却没准备证据也是红(self):
        """声明 tools_called 但 EVIDENCE 里没准备 → 「声明的工具未准备到证据」。"""
        g = {"id": "Z8", "final_text": "", "claims": [], "tools_called": ["inspect_device"]}
        _cid, problems, _info = golden.check_one(g)
        self.assertTrue(any("未准备到证据" in p for p in problems), problems)


if __name__ == "__main__":
    unittest.main()

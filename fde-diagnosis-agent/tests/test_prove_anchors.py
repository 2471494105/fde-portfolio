"""「证不自己命名对象」那道闸的证。

价值全在成对断言上：写死时间戳名字必须红；名字只出现在 docstring 里不算锚；
显式豁免要真生效；真仓库的台架零命中。2026-12-13 那天 `baseline_full` 的证
就是死在这里的——它指向的报告被 README 换点名之后，证还在，被判对象已经飘走。
"""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

import check_prove_anchors as gate  # noqa: E402


BAD = '''
def mut_baseline_pinned(root):
    """解释用：原先钉在 report_20261204_2241_544e74b.json 上。"""
    p = root / "eval" / "report_20261204_2241_544e74b.json"
    return [str(p)]
'''

GOOD = '''
def mut_baseline_through_registry(root):
    """口径取：不写死哪一份。"""
    p = _declared_baseline(root)
    return [str(p)]
'''

EXEMPT = '''
def mut_something_frozen(root):
    p = root / "docs" / "20260101_01_历史快照.md"   # anchor-ok 只读历史，不再被点名
    return [str(p)]
'''


def _scan(src: str) -> list[tuple[int, str]]:
    return gate.mutant_strings(src)


class AnchorScanTest(unittest.TestCase):
    def test_stamped_literal_in_mutant_is_red(self):
        """函数体里的时间戳名字就是锚：它归别人点名，迟早分叉。"""
        hits = _scan(BAD)
        self.assertEqual(len(hits), 1)
        self.assertIn("report_2026", hits[0][1])

    def test_docstring_mention_is_not_an_anchor(self):
        """docstring 写历史不算锚——否则每解释一次旧事故就多一条红。"""
        hits = _scan(GOOD)
        self.assertEqual(hits, [])

    def test_explicit_exemption_is_honoured(self):
        """行尾 `# anchor-ok` 生效：豁免必须是一行可 review 的理由，不是开关。"""
        hits = _scan(EXEMPT)
        self.assertEqual(hits, [])

    def test_repo_harness_has_no_stamped_anchor(self):
        """真仓库的台架零命中——这条是本闸在真实文件上的落地检查。"""
        self.assertTrue(gate.HARNESS.is_file())
        self.assertEqual(gate.scan_file(gate.HARNESS), [])

    def test_tempfile_scan_matches_stdin_path(self):
        """按路径扫与按文本扫同一件事：`main(argv)` 那种调用方式也要能红。"""
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "harness.py"
            p.write_text(BAD, encoding="utf-8")
            self.assertEqual(gate.scan_file(p), _scan(BAD))


if __name__ == "__main__":
    unittest.main()

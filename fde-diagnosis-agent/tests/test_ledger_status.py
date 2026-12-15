# -*- coding: utf-8 -*-
"""账本对账闸的自证：喂坏账本，闸必须红，且红对那一条。

为什么这些用例值得写：这道闸的全部价值是「有人改完代码忘了改账本，它会叫」。
一条永远绿的闸等于没有闸，所以五条判据各配一条反例，再加两条「第一次跑真仓库
时踩过的坑」——被判据 5 错杀的小节标题、被判据 3 抓出来的 D-16。
"""

import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.check_ledger_status import (  # noqa: E402
    audit,
    read_commits,
    split_entries,
    status_text,
)


def entry(num, header_suffix="", status=None, body_extra=""):
    """拼一条最小的账本条目：标题 + 可选状态行。"""
    lines = ["### %s 某个缺陷%s" % (num, header_suffix), "", "| 项 | 内容 |", "|---|---|"]
    if status is not None:
        lines.append("| 状态 | %s |" % status)
    if body_extra:
        lines.append(body_extra)
    return "\n".join(lines) + "\n"


class SplitTest(unittest.TestCase):
    """切条目：`## ` 只结束当前条目，不自己成为条目。"""

    def test_h2_closes_entry(self):
        text = "# 总表\n\n## 一、批次\n\n### D-1 甲\n\n| 状态 | 未做 |\n\n## 二、别的\n\n### D-2 乙\n"
        entries = split_entries(text.splitlines())
        self.assertEqual([e["header"][:6] for e in entries], ["### D-", "### D-"])

    def test_status_found_first(self):
        self.assertEqual(status_text(["| 状态 | **未做** |"]), "**未做** |")
        self.assertIsNone(status_text(["| 事实 | 无关 |"]))


class AuditTest(unittest.TestCase):
    """五条判据各一条反例，外加健康组。"""

    def test_header_done_status_not_is_red(self):
        """D-7 / D-12 / D-13 的形态：同一节里两个答案。"""
        broken = audit(entry("D-1", " —— **已修（2026-12-02）**", "**未做**"), [])
        self.assertTrue(any("判据1 破" in b and "D-1" in b for b in broken), broken)

    def test_both_done_is_green(self):
        broken = audit(entry("D-1", " —— **已修（2026-12-02）**",
                             "**已修**（2026-12-02，见 §22）"), [])
        self.assertEqual(broken, [])

    def test_done_without_date_is_red(self):
        """没有日期的「已修」对不上任何一次 commit，读者只能信字面。"""
        broken = audit(entry("D-1", " —— **已修**", "**已修**"), [])
        self.assertTrue(any("判据2 破" in b for b in broken), broken)

    def test_status_notdone_but_commit_mentions_is_red(self):
        """D-4 / D-16 的形态：标题不露痕迹，只能拿 git 历史对账。"""
        broken = audit(entry("D-16", "", "**未做**；低危"),
                       [("cd79bc9", "fix(类7+D-16): 补依据与失效条件")])
        self.assertTrue(any("判据3 破" in b and "cd79bc9" in b for b in broken), broken)

    def test_status_notdone_without_commit_is_green(self):
        broken = audit(entry("D-16", "", "**未做**；低危"), [("abc1234", "docs: 改标点")])
        self.assertEqual(broken, [])

    def test_prefix_id_does_not_match_longer_number(self):
        """D-4 的提交不许被当成 D-40 的证据：反向也一样。"""
        broken = audit(entry("D-4", "", "**未做**"),
                       [("abc1234", "fix(D-40): 另一条")])
        self.assertEqual(broken, [], "D-4 被 D-40 的提交误判")

    def test_unregistered_status_word_is_red(self):
        broken = audit(entry("D-1", "", "**进行中（等人）**"), [])
        self.assertTrue(any("判据4 破" in b for b in broken), broken)

    def test_entry_without_status_row_is_red(self):
        broken = audit(entry("D-1", "", None), [])
        self.assertTrue(any("判据5 破" in b for b in broken), broken)

    def test_section_heading_mentioning_ids_is_ignored(self):
        """第一次跑真仓库时的错杀：`### 22.2 批次一（D-7/D-12/D-13）` 没有状态行。

        小节是正文重述，不是一条可做可不做的缺陷。判据 5 只认「首词是编号」的标题。
        """
        text = "### 22.2 批次一（D-7/D-12/D-13 一起修）\n\n正文，没有表格。\n"
        self.assertEqual(audit(text, []), [])

    def test_partial_done_is_not_judged_by_rule3(self):
        """状态写「① 已做、③ 未做」的（D-24）属部分完成，不在判据 3 上重复判。"""
        st = "**① 已做（2026-12-02）**；**③ 未做**"
        broken = audit(entry("D-24", "", st), [("abc1234", "fix(D-24): 容差")])
        self.assertFalse(any("判据3 破" in b for b in broken), broken)


class RealLedgerTest(unittest.TestCase):
    """真账本：三条判据同时对着真文件与真 git 历史跑，必须一致。"""

    def test_real_ledger_is_consistent(self):
        ledger = ROOT / "docs" / "20261125_03_待做总表.md"
        commits, why = read_commits()
        if why:
            self.skipTest("git 不可用：判据 3 未看守（%s）" % why)
        broken = audit(ledger.read_text(encoding="utf-8"), commits)
        self.assertEqual(broken, [], "真账本对不上：\n" + "\n".join(broken))

    def test_ledger_is_in_repo(self):
        # 账本被挪走时，闸会退化成 exit 3（未看守）。这条钉住它还在原处。
        self.assertTrue((ROOT / "docs" / "20261125_03_待做总表.md").exists())


class ReadCommitsTest(unittest.TestCase):
    """判据 3 的证据只算「改过代码」的提交（DOC-168）。

    真事：登记 D-87 的那次提交标题里带着编号、却只改了账本，闸把登记读成了实现，
    新条目一进去就自证违反。这里造一个临时仓把两种情况都摆出来，钉住分界。
    """

    def _git(self, root, *args):
        subprocess.run(["git", "-C", str(root),
                        "-c", "user.name=t", "-c", "user.email=t@t", *args],
                       check=True, capture_output=True, text=True, encoding="utf-8")

    def test_docs_only_commit_is_not_evidence(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            self._git(root, "init", "-q", ".")
            (root / "docs").mkdir()
            (root / "app").mkdir()

            (root / "docs" / "ledger.md").write_text("x\n", encoding="utf-8")
            self._git(root, "add", "-A")
            self._git(root, "commit", "-q", "-m", "台账补 D-900：只是登记")

            (root / "app" / "m.py").write_text("y\n", encoding="utf-8")
            self._git(root, "add", "-A")
            self._git(root, "commit", "-q", "-m", "fix(D-901): 真改代码")

            commits, why = read_commits(root)
            if why:
                self.skipTest("git 不可用：（%s）" % why)
            subjects = [s for _, s in commits]
            self.assertEqual(len(subjects), 1, subjects)
            self.assertIn("D-901", subjects[0])
            self.assertNotIn("D-900", "".join(subjects))

    def test_audit_lets_registered_item_stay_notdone(self):
        # 端到端：状态写「未做」，历史里只有一条纯粹登记它的文档提交 → 不红。
        broken = audit(entry("D-902", "", "未做"), [])
        self.assertEqual(broken, [], broken)


if __name__ == "__main__":
    unittest.main()

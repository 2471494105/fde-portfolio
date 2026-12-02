"""preflight 规则轴（D-34）：改一份体检阈值，指纹必须动。

这条轴要证明的就一件事：**"数据健康 ok" 这句话带不带版本**。在这之前，
改 `data/mapping/check_rules.json` 里的阈值，四根轴一格不动，两份报告看上去
像同一个体检口径，实际一份 ok、一份 not ok。

四组测试分别钉：
1. 算法本身：内容一变，`_hash_files` 就变（用假 reader，不碰仓库里的真文件）；
2. 登记完整性：`rules_hash` == 手工按登记的四个字节算出来的值，且每份都真被读了；
3. 边界：它不进 `REQUIRED_AXES`（进了就等于"任何一次调阈值都把历史基线作废"，
   而那正是 D-27 修掉的病，只是换个位置复发）；
4. `status_policy.json` 走的是**行为轴**而不是规则轴——它改的是去重 WHERE
   和起跑复位挑哪些行，会直接翻 verdict，不能降级成诊断轴。
"""

import ast
import hashlib
import tempfile
import unittest
from pathlib import Path

from app import meta


ROOT = Path(__file__).resolve().parents[1]


def _hex12(s: str) -> bool:
    return len(s) == 12 and all(c in "0123456789abcdef" for c in s)


class HashHelperTest(unittest.TestCase):
    def test_content_change_changes_fingerprint(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "rule.json"

            def reader(rel):
                return (Path(td) / rel).read_bytes()

            p.write_text('{"max_missing": 0.05}', encoding="utf-8")
            a = meta._hash_files(("rule.json",), reader=reader)
            p.write_text('{"max_missing": 0.15}', encoding="utf-8")
            b = meta._hash_files(("rule.json",), reader=reader)
            self.assertNotEqual(a, b, "改一个阈值指纹没变——这条轴等于没加")
            self.assertTrue(_hex12(a) and _hex12(b))

    def test_reader_is_used_not_bypassed(self):
        """注入的 reader 必须真的被调用，否则测试证明的是别的函数。"""
        seen = []

        def reader(rel):
            seen.append(rel)
            return b"x"

        meta._hash_files(("a.json", "b.json"), reader=reader)
        self.assertEqual(seen, ["a.json", "b.json"])


class RulesAxisTest(unittest.TestCase):
    def test_rules_hash_matches_registered_files(self):
        h = hashlib.sha256()
        for rel in meta.PREFLIGHT_RULE_FILES:
            for one in meta._expand(rel):
                h.update((ROOT / one).read_bytes().replace(b"\r\n", b"\n"))
        self.assertEqual(meta.rules_hash(), h.hexdigest()[:12])
        self.assertTrue(_hex12(meta.rules_hash()))

    def test_every_registered_rule_file_exists(self):
        """登记了却读不到，`_bytes_of` 会退化成文件名 hash——
        指纹照样"变"，但变的原因是文件丢了，不是规则改了。

        目录型登记（`source_schema/`）额外要求里面至少一个文件：
        空目录展开成空列表等于这一项没登记，而“没登记”是静默的。
        """
        for rel in meta.PREFLIGHT_RULE_FILES:
            p = ROOT / rel
            if p.is_dir():
                self.assertTrue(meta._expand(rel), f"{rel} 是空目录，等于没登记")
            else:
                self.assertTrue(p.is_file(), f"{rel} 不在仓库里")

    def test_source_schema_dir_is_registered(self):
        """源端登记是**目录**而不是点名的几份文件。

        反证：若只登记当前那 5 份 `client_a_*.json`，新加一个客户的登记文件
        就是在轴外发生的改动——体检判据变了，`rules_hash` 一格不动。
        """
        self.assertIn("data/mapping/source_schema", meta.PREFLIGHT_RULE_FILES)
        expanded = meta._expand("data/mapping/source_schema")
        self.assertGreaterEqual(len(expanded), 2)
        self.assertTrue(all(x.startswith("data/mapping/source_schema/")
                            for x in expanded), expanded)

    def test_dir_expansion_is_sorted_and_platform_stable(self):
        """目录展开按 relative POSIX 字典序：换平台不该换指纹。"""
        expanded = meta._expand("data/mapping/source_schema")
        self.assertEqual(expanded, sorted(expanded))
        self.assertTrue(all("\\" not in x for x in expanded),
                        "路径里出现反斜杠：Windows 与 POSIX 会算出两个指纹")

    def test_stamp_carries_rules_hash(self):
        self.assertEqual(meta.stamp()["rules_hash"], meta.rules_hash())

    def test_rules_hash_is_not_a_comparability_axis(self):
        """诊断轴的唯一证据：它不在 REQUIRED_AXES 里。

        用 AST 读源码而不是 import `eval.run_eval`：那个模块会连带拉起
        图、工具层和模型适配层，为了读一个常量付这个代价不值，而且
        单测里不该有"导入评测主程序"这种副作用。
        """
        src = (ROOT / "eval" / "run_eval.py").read_text(encoding="utf-8")
        tree = ast.parse(src)
        axes = None
        for node in tree.body:
            targets = getattr(node, "targets", []) or []
            names = [t.id for t in targets if isinstance(t, ast.Name)]
            if "REQUIRED_AXES" in names and isinstance(node.value, ast.Tuple):
                axes = [e.value for e in node.value.elts]
        self.assertIsNotNone(axes, "没找到 REQUIRED_AXES（锚点漂了，先修测试）")
        self.assertNotIn("rules_hash", axes,
                          "rules_hash 进了可比性轴：一次调阈值就把历史基线全作废")


class StatusPolicyIsBehaviorTest(unittest.TestCase):
    def test_status_policy_json_registered_as_behavior(self):
        """它改去重 WHERE / 起跑复位挑哪些行 → 直接翻 verdict，必须进行为轴。

        反证思路：同目录下 check_rules / field_rules 只改体检，降级到诊断轴；
        这三份放错位置，症状是"改一句话，报告仍说同代码"。
        """
        self.assertIn("data/mapping/status_policy.json", meta.BEHAVIOR_FILES)
        self.assertNotIn("data/mapping/status_policy.json",
                         meta.PREFLIGHT_RULE_FILES)
        h = hashlib.sha256()
        for rel in meta.BEHAVIOR_FILES:
            h.update((ROOT / rel).read_bytes().replace(b"\r\n", b"\n"))
        self.assertEqual(meta.code_hash(), h.hexdigest()[:12],
                          "code_hash 的输入和登记的 BEHAVIOR_FILES 对不上")


if __name__ == "__main__":
    unittest.main()

"""判据夹具存的是**渲染后的同义组快照**，不是关键词表（2026-12-02，D-39 决定）。

背景：`eval/fixtures/verdict_cases.json` 里每条用例的 `expect.kw_hit` 写成
`"污染/脏污/积尘/积灰/灰尘/清洁度"` 这种**已经拼好的字符串**，而不是
`expect.kw_rate = 1.0` 这种聚合数。两者都能判分，但可读性完全不同：

- 存快照：报告/复盘时能一眼看到"判据当时认哪些词"，同义组加一个词也能看出改了哪；
- 存 rate：只剩一个 1.0，判据变了也是 1.0，等于把"考卷长什么样"从考卷里删掉。

所以本轮决定：**保留快照**，并用测试钉住它的形态。谁要把 `kw_hit` 换成
`kw_rate`，会先撞红这条，再决定是不是真要牺牲可读性——而不是顺手替换后
只看到 `fixture_hash` 变了一串数、不知道为什么变。

失效条件：`fixture_hash` 已经覆盖这份夹具（`meta.FIXTURE_FILES`），
所以改快照本身不需要升 `HASH_SCHEME`——那一步只留给"轴的定义变了"。
"""

import json
import unittest
from pathlib import Path

from app import meta


ROOT = Path(__file__).resolve().parents[1]
CASES = ROOT / "eval" / "fixtures" / "verdict_cases.json"


class KwHitIsRenderedSnapshotTest(unittest.TestCase):
    def test_fixture_is_under_fixture_hash(self):
        """快照改了，`fixture_hash` 必须跟着动；否则"判据换了"在两份报告里看不出来。"""
        self.assertIn("eval/fixtures/verdict_cases.json", meta.FIXTURE_FILES)

    def test_kw_hit_entries_are_group_strings(self):
        data = json.loads(CASES.read_text(encoding="utf-8"))
        cases = data["cases"]
        self.assertGreater(len(cases), 10, "夹具规模掉了，先确认不是被裁剪过")

        groupish = 0
        for c in cases:
            expect = c.get("expect") or {}
            kw_hit = expect.get("kw_hit")
            self.assertIsInstance(kw_hit, list, f"{c['id']} 的 kw_hit 不是列表")
            for item in kw_hit:
                self.assertIsInstance(
                    item, str,
                    f"{c['id']} 的 kw_hit 出现非字符串 {item!r}："
                    "把快照换成了 rate / 词表，先读本测试的文件头再改")
            if any("/" in item for item in kw_hit):
                groupish += 1

        self.assertGreater(groupish, 0,
                           "全部用例都没有 `/` 分隔的同义组——快照形态可能被改掉了")

    def test_positive_expectations_keep_their_snapshot(self):
        """`kw_rate > 0` 的用例必须留下快照。

        空 `kw_hit` 有两种**合法**含义，测试不能一刀切：
        - `kw_rate == 0` 且空列表 = 「一个同义组都不许出现」（I1 负例）；
        - 根本没有 `kw_rate` 键 = 这条不吃措辞分（I3 已撤措辞尺）。
        只有"要得分却说不出靠哪些词"才是丢了快照。
        """
        data = json.loads(CASES.read_text(encoding="utf-8"))
        for c in data["cases"]:
            expect = c.get("expect") or {}
            rate = expect.get("kw_rate")
            if isinstance(rate, (int, float)) and rate > 0:
                self.assertTrue(expect.get("kw_hit"),
                                f"{c['id']} 要求得分却没有 kw_hit 快照")


if __name__ == "__main__":
    unittest.main()

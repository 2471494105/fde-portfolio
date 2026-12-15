"""coverage3 的四档口径：边界、闭合、以及"未判不许算成满分"。

这几条测的是**尺子的刻度**，不是报告好不好看：
- `None`（用例没设期望）必须落进"未判"，一旦被折进"满分"，`gb_rate=1.0`
  就又变回"27 条全中"那句话；
- `0.0`（设了期望、一个都没命中）必须落进"全缺"，不许和 `None` 合并——
  合并之后"没设条件"与"设了没做到"变成同一个数，报告立刻失去归因能力；
- 四档合计必须等于总条数，不闭合要抛，不许照印（AGENTS 十六节：空转不是没问题）。

反证方向：把 `_bucket` 改成 `None -> "full"` 或 `0.0 -> "not_judged"`，
下面每条断言都会红。变异一次即可确认这组测试不是摆设。

写成 unittest 而不是 pytest：CI 跑的是 `python -m unittest discover -s tests`
（`.github/workflows/ci.yml`），venv 里没装 pytest。
"""

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "eval"))

import coverage3  # noqa: E402


def _rows(*vals):
    return [{"id": f"X{i}", "tool_rate": v} for i, v in enumerate(vals)]


class TestCoverage3(unittest.TestCase):
    def test_none_is_not_judged_not_full(self):
        d = coverage3.coverage_3state(_rows(None, None), "tool_rate")
        self.assertEqual(d["not_judged"], 2)
        self.assertEqual(d["full"], 0)
        self.assertEqual(d["judged_n"], 0)
        # 一条都没判时不许给满分率：0/0 不是 100%
        self.assertIsNone(d["full_rate_on_judged"])

    def test_zero_is_missing_not_not_judged(self):
        d = coverage3.coverage_3state(_rows(0.0, None), "tool_rate")
        self.assertEqual(d["zero"], 1)
        self.assertEqual(d["not_judged"], 1)
        self.assertEqual(d["judged_n"], 1)
        self.assertEqual(d["full_rate_on_judged"], 0.0)

    def test_partial_band_exists(self):
        d = coverage3.coverage_3state(_rows(0.5, 0.99, 1.0, 1.2), "tool_rate")
        self.assertEqual(d["partial"], 2)
        self.assertEqual(d["full"], 2)  # 1.0 与 1.2 都算满分：>= 1.0，不是 == 1.0
        self.assertEqual(d["zero"], 0)

    def test_counts_are_closed(self):
        rows = _rows(None, 0.0, 0.3, 1.0)
        d = coverage3.coverage_3state(rows, "tool_rate")
        self.assertEqual(
            d["full"] + d["partial"] + d["zero"] + d["not_judged"], len(rows)
        )
        self.assertEqual(d["n"], len(rows))

    def test_missing_key_counts_as_not_judged(self):
        """报告里没有这一列时按"未判"算，不许当满分。

        这是最容易踩的一条：`r.get(key)` 返回 None，若上层用 `or 1.0` 兜底，
        整个覆盖率会凭空变绿。
        """
        d = coverage3.coverage_3state([{"id": "X"}], "gb_rate")
        self.assertEqual(d["not_judged"], 1)
        self.assertEqual(d["full"], 0)

    def test_non_numeric_raises_instead_of_silently_bucketing(self):
        """列被写成字符串时必须报错，不许静默落进某一档。

        反证方向：把 `_bucket` 的类型检查去掉，`"1.0"` 与 `1.0` 比较会先抛
        TypeError（也不是通过），但 `"abc"` 那种会走进 `v <= 0.0` 的比较错误，
        报错信息就说不清是哪一列坏了——所以这里要求的是**带列语义的 ValueError**。
        """
        with self.assertRaises(ValueError):
            coverage3.coverage_3state([{"id": "X", "gb_rate": "1.0"}], "gb_rate")
        with self.assertRaises(ValueError):
            coverage3.coverage_3state([{"id": "X", "gb_rate": True}], "gb_rate")

    def test_render_line_says_not_applicable_when_nothing_judged(self):
        line = coverage3.render_line(
            "维度四档", coverage3.coverage_3state(_rows(None), "tool_rate")
        )
        self.assertIn("满分率不适用", line)
        self.assertNotIn("100.0%", line)


if __name__ == "__main__":
    unittest.main()

"""容差只有一个定义点（D-24 / D-25）。

这两条不是"数值算错了"，是"同一个策略有两份副本"。所以这里测的重点
不是某个边界值对不对，而是**源码里不存在第二处容差拼装**。
"""

import inspect
import unittest
from pathlib import Path

from app.graph import claims


class 容差只有一个入口(unittest.TestCase):
    def test_绝对值与相对值取宽松(self):
        # 与 math.isclose 同语义：max(rel, abs)
        self.assertAlmostEqual(claims._num_tol(0.6316), 0.02, places=6)
        self.assertAlmostEqual(claims._num_tol(63.16), 0.6316, places=6)
        self.assertAlmostEqual(claims._num_tol(8000), 80.0, places=6)

    def test_num_eq_的边界跟着_num_tol_走(self):
        lim = claims._num_tol(63.16)
        self.assertTrue(claims._num_eq(63.16, 63.16 + lim * 0.9))
        self.assertFalse(claims._num_eq(63.16, 63.16 + lim * 1.1))

    def test_源码里没有第二处容差拼装(self):
        src = Path(inspect.getsourcefile(claims)).read_text(encoding="utf-8")
        # 只允许 _num_tol 内部出现一次
        self.assertEqual(src.count("abs(t) * _NUM_REL_TOL"), 1)
        # 旧写法不允许残留
        self.assertNotIn("abs(t) * 0.01", src)
        self.assertNotIn("max(0.02,", src)
        self.assertNotIn("tol=0.02", src)


class 百分比结论不接受操作数顶替(unittest.TestCase):
    def test_分母不能顶替结论(self):
        ok, why = claims._verify_derived({"expr": "20/27"}, "（=20/27）", 27, "%")
        self.assertFalse(ok)
        self.assertIn("20/27", why)

    def test_正确的百分比仍然过(self):
        ok, _ = claims._verify_derived({"expr": "20/27"}, "（=20/27）", 74, "%")
        self.assertTrue(ok)

    def test_非百分比的计数写法仍然豁免(self):
        # 「5 条中有 4 条（=4/5）」：value 是分子，必须继续放过
        ok, _ = claims._verify_derived({"expr": "4/5"}, "（=4/5）", 4, "条")
        self.assertTrue(ok)


if __name__ == "__main__":
    unittest.main()

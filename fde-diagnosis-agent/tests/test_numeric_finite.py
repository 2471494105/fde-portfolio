"""NaN / ±Inf 不许变成"相等"、"通过"或"0"（F-17）。

这一组的由来：FMEA 里 F-17 写的是"数值出现 NaN/Inf 时判据不炸，悄悄算成 0 或跳过"，
判据栏挂了 ML Test Score 的 Mo5。复查时去追真实路径，找到四处，性质不一样：

1. `claims._as_num` 是结论侧唯一的取数口。它放行 inf 的后果不是"算错一行"——
   `_num_tol(t)` 在 t=inf 时返回 inf，于是**任何数**都满足 `abs(g - t) <= tol`，
   任意一条编出来的数字都会被判"与字段对得上"。这是最严重的一处。
2. `claims._safe_arith` 对 `1e999` 求值得 inf，拿 inf 去比，算式明明对却被判错。
3. `field_checks.conf_pct_range` 里 `nan < lo` 与 `nan > hi` 同时为 False，
   于是越界检查对 NaN **静默通过**。
4. `value_domain._num` / `mapping._conv_real` 让 nan 进统计与进库。

四个地方改法不同但方向一致：**在取数口拒掉非有限值**，不让它走到比较与聚合里。
所以这组用例的重点不是"nan 怎么比"，而是"nan 根本进不了比较"。

`_value_match(inf, 12345)` 那条是反事实：改之前它是 True。
"""
import unittest

from app.graph import claims
from app.ds import field_checks, mapping, value_domain

NAN = float("nan")
INF = float("inf")


class 取数口拒非有限值(unittest.TestCase):
    def test_有限值原样返回(self):
        self.assertEqual(claims._finite(45), 45.0)
        self.assertEqual(claims._finite(-0.5), -0.5)

    def test_nan_返回None(self):
        self.assertIsNone(claims._finite(NAN))

    def test_正负inf_返回None(self):
        self.assertIsNone(claims._finite(INF))
        self.assertIsNone(claims._finite(-INF))

    def test_bool不当数字(self):
        self.assertIsNone(claims._finite(True))
        self.assertIsNone(claims._finite(False))

    def test_字符串不归它管(self):
        self.assertIsNone(claims._finite("45"))


class 结论侧取数(unittest.TestCase):
    def test_正常写法不受影响(self):
        self.assertEqual(claims._as_num("45"), 45.0)
        self.assertEqual(claims._as_num("45%"), 45.0)
        self.assertEqual(claims._as_num("1,234.5"), 1234.5)
        self.assertEqual(claims._as_num(90), 90.0)

    def test_浮点nan被拒(self):
        self.assertIsNone(claims._as_num(NAN))

    def test_字符串nan被拒(self):
        # float("nan") 不抛异常，所以 try/except 这一层挡不住
        self.assertIsNone(claims._as_num("nan"))
        self.assertIsNone(claims._as_num("NaN"))

    def test_字符串inf被拒(self):
        self.assertIsNone(claims._as_num("inf"))
        self.assertIsNone(claims._as_num("Infinity"))
        self.assertIsNone(claims._as_num("-inf"))

    def test_带单位的非有限值被拒(self):
        self.assertIsNone(claims._as_num_claim("nan 天"))
        self.assertIsNone(claims._as_num_claim(INF))

    def test_带单位的正常值不受影响(self):
        self.assertEqual(claims._as_num_claim("90 天"), 90.0)
        self.assertEqual(claims._as_num_claim("63.16%"), 63.16)


class 值匹配不被inf击穿(unittest.TestCase):
    """最严重的一处：t=inf 时容差也是 inf，任何数都"对得上"。"""

    def test_inf_claim_不再匹配任何数(self):
        # 改之前：_num_tol(inf) 是 inf，abs(12345 - inf) <= inf 为 True
        self.assertFalse(claims._value_match(INF, 12345, ""))
        self.assertFalse(claims._value_match(INF, 0, ""))
        self.assertFalse(claims._value_match("inf", 999999, "℃"))

    def test_nan_claim_不匹配(self):
        self.assertFalse(claims._value_match(NAN, 74, "%"))

    def test_正常匹配没被误伤(self):
        self.assertTrue(claims._value_match("90 天", 90, "天"))
        self.assertTrue(claims._value_match("63.16%", 0.6316, "%"))
        self.assertTrue(claims._value_match(74, 0.74, "%"))

    def test_真的对不上仍然False(self):
        self.assertFalse(claims._value_match("90 天", 91, "天"))


class 算式求值(unittest.TestCase):
    def test_溢出成inf按无法求值(self):
        self.assertIsNone(claims._safe_arith("1e999"))
        self.assertIsNone(claims._safe_arith("1e999 * 1e999"))

    def test_nan结果按无法求值(self):
        self.assertIsNone(claims._safe_arith("1e999 - 1e999"))

    def test_正常算式不受影响(self):
        self.assertAlmostEqual(claims._safe_arith("2+3"), 5.0)
        self.assertAlmostEqual(claims._safe_arith("20/27"), 20 / 27)

    def test_除零仍然是None(self):
        self.assertIsNone(claims._safe_arith("1/0"))


class 区间检查不放过nan(unittest.TestCase):
    SPEC = {"min": 0, "max": 100}

    def test_nan被报出来(self):
        rows = [{"id": "A1", "conf_pct": NAN}]
        r = field_checks.conf_pct_range(rows, self.SPEC, "id")
        self.assertEqual(r["checked"], 1)
        self.assertTrue(r["problems"], "nan 必须报，不能静默通过")
        self.assertIn("A1", r["ids"][0])
        self.assertIn("有限", r["problems"][0])

    def test_inf归到不是数字而不是越界(self):
        rows = [{"id": "A2", "conf_pct": INF}]
        r = field_checks.conf_pct_range(rows, self.SPEC, "id")
        self.assertTrue(r["problems"])
        # 分类要在正确的桶里：inf 不是"量纲越界"，是"这个格子没有可用数"
        self.assertIn("有限", r["problems"][0])
        self.assertNotIn("越界", r["problems"][0])

    def test_字符串nan也被报(self):
        rows = [{"id": "A3", "conf_pct": "nan"}]
        r = field_checks.conf_pct_range(rows, self.SPEC, "id")
        self.assertTrue(r["problems"])

    def test_正常值与边界不受影响(self):
        rows = [{"id": "B1", "conf_pct": 50}, {"id": "B2", "conf_pct": 0},
                {"id": "B3", "conf_pct": 100}]
        r = field_checks.conf_pct_range(rows, self.SPEC, "id")
        self.assertEqual(r["problems"], [])

    def test_越界仍然报越界(self):
        rows = [{"id": "C1", "conf_pct": 100.5}]
        r = field_checks.conf_pct_range(rows, self.SPEC, "id")
        self.assertIn("越界", r["problems"][0])

    def test_空值仍然跳过(self):
        # None 是"缺失"，不是"越界"，也不是"不是数字"——这条不能被新检查吃掉
        rows = [{"id": "D1", "conf_pct": None}]
        r = field_checks.conf_pct_range(rows, self.SPEC, "id")
        self.assertEqual(r["problems"], [])


class 统计与入库口(unittest.TestCase):
    def test_value_domain_拒nan(self):
        self.assertIsNone(value_domain._num(NAN))
        self.assertIsNone(value_domain._num("nan"))
        self.assertIsNone(value_domain._num("inf"))

    def test_value_domain_正常(self):
        self.assertEqual(value_domain._num("3.5"), 3.5)
        self.assertEqual(value_domain._num(7), 7.0)
        self.assertIsNone(value_domain._num("abc"))

    def test_conv_real_拒nan(self):
        with self.assertRaises(ValueError):
            mapping._conv_real("nan")
        with self.assertRaises(ValueError):
            mapping._conv_real("inf")

    def test_conv_real_正常(self):
        self.assertEqual(mapping._conv_real("1,234.5"), 1234.5)
        self.assertEqual(mapping._conv_real(3.5), 3.5)


if __name__ == "__main__":
    unittest.main()

"""依赖锁闸的单测：判据 1-4，以及「跑不了不许装绿」。

这里钉的是 `scripts/check_lock.py` 的四件事，不是 pip 的行为：
  - 锁里必须是 `==`（写区间等于没锁）；
  - 同名两版必须叫停（pip 只用一个，另一个是幻觉）；
  - 声明里的直接依赖缺一个就红（锁是改声明之前生成的）；
  - 版本落在区间外就红，且理由里要点出真实版本号。

判据 5（`--check-env`）不在这里测：它读的是**当前解释器实际装了什么**，
把期望写死在用例里，就等于用这台机器的状态去断言另一台机器——
本机 venv 与锁漂了 22 个包（2026-12-12 实测），那正是它该红的地方，不该被断言掩掉。
"""

from __future__ import annotations

import importlib.util
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

LOCK = ROOT / "requirements.lock.txt"
REQ = ROOT / "requirements.txt"


def load_check_lock(name="check_lock_under_test"):
    spec = importlib.util.spec_from_file_location(name, ROOT / "scripts" / "check_lock.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


cl = load_check_lock()


# 一份最小可用的声明/锁，反事实都在它上面改，不碰真文件。
REQ_MIN = """\
# 注释行要能跳过
alpha>=1.0,<2
beta==3.1.4
gamma[extra]>=0.9
"""

LOCK_MIN = """\
# 锁
alpha==1.4.2
beta==3.1.4
gamma==0.9.7
"""


class RealFilesTest(unittest.TestCase):
    """仓库里那两份必须现在就是自洽的。不带这条，闸红了也没人知道是数据还是代码的问题。"""

    def test_real_lock_matches_real_requirements(self):
        red = cl.check(LOCK.read_text(encoding="utf-8"), REQ.read_text(encoding="utf-8"))
        self.assertEqual(red, [], f"真文件不自洽：{red}")

    def test_real_lock_is_all_pinned(self):
        pins = cl.parse_lock(LOCK.read_text(encoding="utf-8"))
        self.assertGreater(len(pins), 10, "锁里包太少，八成解析错了")
        for name, ver in pins.items():
            self.assertRegex(ver, r"^\d", f"{name} 的版本不像版本号：{ver}")


class PinFormatTest(unittest.TestCase):
    def test_range_in_lock_is_not_a_pin(self):
        with self.assertRaises(cl.Unsupported) as ctx:
            cl.parse_lock("alpha>=1.0\n")
        self.assertIn("name==version", str(ctx.exception))

    def test_line_without_version_is_not_a_pin(self):
        with self.assertRaises(cl.Unsupported):
            cl.parse_lock("alpha\n")

    def test_same_package_twice_is_refused(self):
        with self.assertRaises(cl.Unsupported) as ctx:
            cl.parse_lock("alpha==1.0\nalpha==2.0\n")
        self.assertIn("第二版", str(ctx.exception))

    def test_empty_lock_is_refused(self):
        with self.assertRaises(cl.Unsupported):
            cl.parse_lock("# 只有注释\n")


class RequirementCoverageTest(unittest.TestCase):
    def test_minimal_pair_is_green(self):
        self.assertEqual(cl.check(LOCK_MIN, REQ_MIN), [])

    def test_missing_direct_dependency(self):
        red = cl.check("alpha==1.4.2\nbeta==3.1.4\n", REQ_MIN)
        self.assertEqual(len(red), 1)
        self.assertIn("gamma", red[0])

    def test_canonical_name_matches(self):
        # `PyJWT` 与 `pyjwt` 是同一个包，规范化没做对就会假红。
        self.assertEqual(cl.check("pyjwt==2.15.1\n", "PyJWT[crypto]==2.15.1\n"), [])

    def test_extras_do_not_need_their_own_pin(self):
        # `gamma[extra]` 只要求 gamma 在锁里；extra 带出来的包由 pip 解析，
        # 这里不替它算依赖闭包（算就得连网，闸会变得看天）。
        self.assertEqual(cl.check("gamma==0.9.7\n", "gamma[extra]>=0.9\n"), [])


class VersionRangeTest(unittest.TestCase):
    def test_above_upper_bound_is_red(self):
        red = cl.check("alpha==2.0.0\nbeta==3.1.4\ngamma==0.9.7\n", REQ_MIN)
        self.assertEqual(len(red), 1)
        self.assertIn("2.0.0", red[0])
        self.assertIn("<2", red[0])

    def test_below_lower_bound_is_red(self):
        red = cl.check("alpha==0.9.0\nbeta==3.1.4\ngamma==0.9.7\n", REQ_MIN)
        self.assertEqual(len(red), 1)
        self.assertIn("alpha", red[0])

    def test_exact_pin_must_match(self):
        red = cl.check("alpha==1.4.2\nbeta==3.1.5\ngamma==0.9.7\n", REQ_MIN)
        self.assertEqual(len(red), 1)
        self.assertIn("beta", red[0])

    def test_boundary_is_inclusive(self):
        # `>=1.0` 与 `<2` 的端点都算在内：1.0.0 和 1.999 都该绿。
        self.assertEqual(cl.check("alpha==1.0\nbeta==3.1.4\ngamma==0.9.7\n", REQ_MIN), [])
        self.assertEqual(cl.check("alpha==1.999.9\nbeta==3.1.4\ngamma==0.9.7\n", REQ_MIN), [])

    def test_short_version_is_padded(self):
        # `0.7` 与 `0.6.3` 必须可比（锁里真有 `ollama==0.6.3` 配 `>=0.6.3,<0.7`）。
        self.assertEqual(cl.check("alpha==1.0\n", "alpha>=1,<2\n"), [])


class NotUnderstoodTest(unittest.TestCase):
    """跑不了必须说出来——猜一个语义比不查更坏。"""

    def test_tilde_is_not_implemented(self):
        with self.assertRaises(cl.Unsupported):
            cl.check(LOCK_MIN, "alpha~=1.0\n")

    def test_not_equal_is_not_implemented(self):
        with self.assertRaises(cl.Unsupported):
            cl.check(LOCK_MIN, "alpha!=1.4\n")

    def test_prerelease_version_is_not_implemented(self):
        with self.assertRaises(cl.Unsupported):
            cl.check("alpha==1.0rc1\n", "alpha>=1.0\n")

    def test_main_returns_three_when_unreadable(self):
        self.assertEqual(cl.main(["--lock", str(ROOT / "no_such_lock.txt")]), 3)


if __name__ == "__main__":
    unittest.main()

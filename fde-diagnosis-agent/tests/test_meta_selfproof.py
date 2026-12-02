# -*- coding: utf-8 -*-
"""`app/meta.py` 的自证：它是唯一不在任何一根轴里的关键文件，所以它得自己证明自己。

为什么需要这组测试（F6，2026-12-02）：
`app/meta.py` 定义了四根轴（各文件清单 + 各 hash 函数 + `HASH_SCHEME`），
自己却不在任何轴里——改它不会让任何一个 hash 变，报告照样声称「与基线可比」。
把它塞进某根轴是错的（会让「往行为轴加一个文件」顺手改掉 `grader_hash`，
等于把刚拆开的两根轴又焊回去），所以只能靠测试：改它 → 这里红一次。

这套测试钉的是「轴的定义本身」：
1. 同一内容两种行尾必须同 hash（否则 Windows/Linux 两台机器算出两个 code_hash）
2. 文件缺失时退化成文件名（不能让两个不同内容撞成同一个指纹）
3. 四根轴非空且两两不重叠（一个文件同时进两根轴，「改了哪根」就说不清了）
4. `HASH_SCHEME` 形如 `lf-v<N>`（换算法必须换号，否则无法区分「代码变了」和「算法换了」）
5. `app/meta.py` 必须在 OFF_AXIS 里且理由非空（它不在轴上这件事要是登记过的，不是漏登记）
"""

import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
for p in (str(ROOT), str(ROOT / "scripts")):
    if p not in sys.path:
        sys.path.insert(0, p)

from app import meta  # noqa: E402
import check_axis_completeness as axis  # noqa: E402


class BytesOfTest(unittest.TestCase):
    def test_crlf_and_lf_hash_the_same(self):
        """同一行内容，CRLF 与 LF 必须得到同一串字节。"""
        with tempfile.TemporaryDirectory() as td:
            old = meta.ROOT
            try:
                meta.ROOT = Path(td)
                (Path(td) / "a.py").write_bytes(b"x = 1\r\ny = 2\r\n")
                (Path(td) / "b.py").write_bytes(b"x = 1\ny = 2\n")
                self.assertEqual(meta._bytes_of("a.py"), meta._bytes_of("b.py"))
            finally:
                meta.ROOT = old

    def test_missing_file_degrades_to_name(self):
        """读不到就退化成文件名：宁可错成"肯定不等于别人"，也不要撞成同一个指纹。"""
        self.assertEqual(meta._bytes_of("no/such/file.py"), b"no/such/file.py")


class AxesTest(unittest.TestCase):
    AXES = {
        "BEHAVIOR_FILES": meta.BEHAVIOR_FILES,
        "GRADER_FILES": meta.GRADER_FILES,
        "FIXTURE_FILES": meta.FIXTURE_FILES,
        "SEED_FILES": meta.SEED_FILES,
    }

    def test_each_axis_is_non_empty(self):
        for name, files in self.AXES.items():
            self.assertTrue(files, f"{name} 是空的——一根空轴等于没有这根轴")

    def test_axes_are_disjoint(self):
        """一个文件只能属于一根轴：同时进两根，改一次会让两个 hash 一起动。"""
        seen = {}
        for name, files in self.AXES.items():
            for rel in files:
                self.assertNotIn(rel, seen, f"{rel} 同时在 {seen.get(rel)} 与 {name}")
                seen[rel] = name

    def test_meta_py_is_off_axis_with_reason(self):
        """meta.py 不在轴上是**登记过的决定**，不是漏登记。"""
        self.assertIn("app/meta.py", axis.OFF_AXIS,
                      "app/meta.py 不在 OFF_AXIS：它一旦进了某根轴，"
                      "「往行为轴加文件」就会顺带改 grader_hash")
        reason = (axis.OFF_AXIS["app/meta.py"] or "").strip()
        self.assertTrue(reason, "白名单条目必须有理由：空理由等于「没人想过」")

    def test_meta_py_not_in_any_axis(self):
        for name, files in self.AXES.items():
            self.assertNotIn("app/meta.py", files, f"app/meta.py 不该在 {name}")

    def test_hash_scheme_shape(self):
        self.assertRegex(meta.HASH_SCHEME, r"^lf-v\d+$",
                         "换归一化算法必须换 HASH_SCHEME，否则两份报告无法区分"
                         "「代码变了」和「算法换了」")


class StampTest(unittest.TestCase):
    def test_stamp_has_all_four_axes_and_scheme(self):
        s = meta.stamp()
        for key in ("commit", "code_hash", "seed_hash", "grader_hash", "hash_scheme"):
            self.assertIn(key, s)
        for key in ("code_hash", "seed_hash", "grader_hash"):
            self.assertTrue(s[key], f"{key} 是空的：报告会拿一个不存在的指纹声明可比")
        self.assertEqual(s["hash_scheme"], meta.HASH_SCHEME)

    def test_stamp_is_stable_within_process(self):
        """两次调用必须一样——否则「同一版」这件事在进程内部就说不清。"""
        self.assertEqual(meta.stamp(), meta.stamp())


if __name__ == "__main__":
    unittest.main()

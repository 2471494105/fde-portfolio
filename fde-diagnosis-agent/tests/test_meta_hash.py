# -*- coding: utf-8 -*-
"""指纹方案的回归：hash 必须与换行风格无关。

跑法（在项目根目录）：
    venv\\Scripts\\python.exe -m unittest tests.test_meta_hash -v

背景（2026-11-30 实测）：旧实现对工作区字节直接取 hash，于是同一份代码在
`core.autocrlf=true` 的机器上会被 checkout 成 CRLF，指纹随之变成另一串
（`a5b01981482a` vs `bc8c2033ac62`），而两次都没有任何告警。
四轴存在的意义是"这份报告能不能和旧报告横比"，尺子自己会漂就等于没有这把尺子。

这里只测纯函数：给两个内容相同、换行不同的临时目录，要求算出同一个 hash。
"""

import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app import meta  # noqa: E402


class HashSchemeTest(unittest.TestCase):
    """换行风格不该改变指纹；方案换了必须能从 meta 里看出来。"""

    # 用 BEHAVIOR_FILES 里的第一项当探针：只造它一个文件，其余缺失项会退化成
    # 文件名 hash（两次一致），所以两次结果的差异只可能来自这个文件的字节。
    PROBE = meta.BEHAVIOR_FILES[0]

    def _code_hash_of(self, body):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            p = root / self.PROBE
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(body)
            old = meta.ROOT
            meta.ROOT = root
            try:
                meta.code_hash.cache_clear()
                return meta.code_hash()
            finally:
                meta.ROOT = old
                meta.code_hash.cache_clear()

    def test_crlf_does_not_change_hash(self):
        lf = "# 注释\nx = 1\n".encode("utf-8")
        crlf = lf.replace(b"\n", b"\r\n")
        self.assertEqual(
            self._code_hash_of(lf), self._code_hash_of(crlf),
            "换行风格改变了指纹——换台机器（core.autocrlf 不同）基线就静默失效")

    def test_content_change_still_changes_hash(self):
        # 反向断言：归一化不能把"内容真的变了"也抹平，否则这把尺子就废了。
        a = "x = 1\n".encode("utf-8")
        b = "x = 2\n".encode("utf-8")
        self.assertNotEqual(self._code_hash_of(a), self._code_hash_of(b))

    def test_scheme_is_declared(self):
        # 方案换了必须可判：报告 meta 带 hash_scheme，才分得清"代码变了"和"算法换了"。
        self.assertEqual(meta.HASH_SCHEME, "lf-v1")
        self.assertEqual(meta.stamp().get("hash_scheme"), meta.HASH_SCHEME)


if __name__ == "__main__":
    unittest.main()

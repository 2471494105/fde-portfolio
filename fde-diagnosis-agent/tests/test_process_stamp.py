# -*- coding: utf-8 -*-
"""进程指纹核对的四条分支（F7，2026-12-02）。

它拦的是「报告里的 code_hash 和 8010 上跑的那份代码不是同一版」。
这类错在日志里没有任何痕迹——报告记文件 hash，进程只记 PID——所以它只拦不报，
拦错了（比如把不可达当成"没问题"）就等于没拦。四条分支各配一条。
"""

import io
import json
import sys
import unittest
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app import meta  # noqa: E402
from eval.run_eval import _stamp_preflight  # noqa: E402


class _FakeResp(io.RawIOBase):
    def __init__(self, payload):
        self._b = json.dumps(payload).encode("utf-8")

    def read(self, *a):
        return self._b

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class StampPreflightTest(unittest.TestCase):
    def setUp(self):
        self._orig = urllib.request.urlopen

    def tearDown(self):
        urllib.request.urlopen = self._orig

    def _serve(self, payload):
        urllib.request.urlopen = lambda url, timeout=5: _FakeResp(payload)

    def test_unreachable_blocks(self):
        def boom(url, timeout=5):
            raise OSError("connection refused")
        urllib.request.urlopen = boom
        ok, why = _stamp_preflight()
        self.assertFalse(ok)
        self.assertIn("不可达", why)

    def test_missing_stamp_blocks(self):
        """旧版 mock 的 /health 里没有 stamp——不许当作"没这个字段就算了"。"""
        self._serve({"code": 0, "message": "ok", "data": {"service": "mock-qms"}})
        ok, why = _stamp_preflight()
        self.assertFalse(ok)
        self.assertIn("报不出进程指纹", why)

    def test_hash_mismatch_blocks(self):
        self._serve({"code": 0, "message": "ok",
                     "data": {"stamp": {"code_hash": "deadbeef0000", "commit": "abc1234"}}})
        ok, why = _stamp_preflight()
        self.assertFalse(ok)
        self.assertIn("不是这棵树", why)
        self.assertIn(meta.code_hash(), why, "报错里要给出当前磁盘的 hash，否则没法对照")

    def test_same_hash_passes(self):
        self._serve({"code": 0, "message": "ok",
                     "data": {"stamp": {"code_hash": meta.code_hash(),
                                        "commit": meta.git_commit()}}})
        ok, why = _stamp_preflight()
        self.assertTrue(ok, why)
        self.assertIn(meta.code_hash(), why)


if __name__ == "__main__":
    unittest.main()

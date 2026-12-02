"""check_repo_hygiene 的判据测试。

为什么要单测：这道闸的三条判据都只在"出过事的时候"才有价值，平时全绿——而全绿的闸
最容易被人改成"全绿"的样式。这里把三条判据各自"该红的样子"造出来，钉住它们。

判据 1/4 依赖 `git ls-files`，prove_gates 的副本里没有 `.git`（跑不到），所以这里
直接喂假的文件清单与假的文件树验，不走 git。
"""

import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import check_repo_hygiene as hyg   # noqa: E402


class NameTest(unittest.TestCase):
    def test_key_files_are_caught(self):
        files = ["app/.env", "deploy/prod.env", "certs/x.pem", "ssh/id_rsa",
                 "certs/a.key", "cert.p12"]
        self.assertEqual(len(hyg.scan_names(files)), 6)

    def test_example_env_is_not_a_key(self):
        self.assertEqual(hyg.scan_names([".env.example", "docs/env.example"]), [])


class BodyTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def write(self, rel: str, body: str) -> None:
        p = self.root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(body, encoding="utf-8")

    def test_openai_style_key_is_caught(self):
        self.write("app/x.py", 'KEY = "sk-' + "a" * 32 + '"\n')
        hits = hyg.scan_bodies(self.root, ["app/x.py"])
        self.assertTrue(hits)
        self.assertIn("openai_sk", hits[0])

    def test_pem_and_ghp_and_akia_are_caught(self):
        # 字面量分段拼：直接写整段 PEM 头会让卫生闸把这份测试文件判成密钥现场
        self.write("a.txt", "-----BEGIN RSA " + "PRIVATE KEY-----\n")
        self.write("b.txt", "ghp_" + "b" * 36)
        self.write("c.txt", "AKIA" + "C" * 16)
        self.write("d.txt", "Authorization: Bearer " + "d" * 40)
        names = {h.split()[-1] for h in hyg.scan_bodies(
            self.root, ["a.txt", "b.txt", "c.txt", "d.txt"])}
        self.assertEqual(names, {"pem_private", "github_ghp", "aws_akia", "bearer"})

    def test_short_lookalike_is_not_a_key(self):
        self.write("app/y.py", 'x = "sk-short"\n')
        self.assertEqual(hyg.scan_bodies(self.root, ["app/y.py"]), [])

    def test_allowlist_needs_registration(self):
        self.write("docs/demo.md", 'curl -H "Authorization: Bearer ' + "e" * 40 + '"')
        hyg.SECRET_ALLOW[("docs/demo.md", "bearer")] = "演示请求示例，token 是假的"
        try:
            self.assertEqual(hyg.scan_bodies(self.root, ["docs/demo.md"]), [])
        finally:
            hyg.SECRET_ALLOW.clear()

    def test_binary_suffix_is_skipped(self):
        self.write("img/logo.png", "sk-" + "f" * 32)
        self.assertEqual(hyg.scan_bodies(self.root, ["img/logo.png"]), [])


class BigTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def make(self, rel: str, size: int) -> None:
        p = self.root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(b"x" * size)

    def test_hard_and_soft_thresholds(self):
        self.make("big.bin", hyg.BIG_HARD + 1)
        self.make("mid.bin", hyg.BIG_SOFT + 1)
        self.make("small.bin", 1024)
        hard, soft = hyg.scan_big(self.root, ["big.bin", "mid.bin", "small.bin"])
        self.assertEqual(len(hard), 1)
        self.assertEqual(len(soft), 1)


class GitignoreTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_missing_entries_are_reported(self):
        (self.root / ".gitignore").write_text("venv/\n__pycache__/\n", encoding="utf-8")
        missing = hyg.scan_gitignore(self.root)
        self.assertEqual(len(missing), 2)
        self.assertTrue(any(".env" in x for x in missing))

    def test_no_gitignore_is_reported(self):
        self.assertEqual(len(hyg.scan_gitignore(self.root)), 1)

    def test_leading_slash_is_tolerated(self):
        (self.root / ".gitignore").write_text("/venv/\n__pycache__/\n.env\n*.pyc\n",
                                              encoding="utf-8")
        self.assertEqual(hyg.scan_gitignore(self.root), [])


class HygieneTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        (self.root / ".gitignore").write_text("venv/\n__pycache__/\n.env\n*.pyc\n",
                                              encoding="utf-8")

    def tearDown(self):
        self.tmp.cleanup()

    def test_clean_tree_with_explicit_files_is_green(self):
        res = hyg.hygiene(self.root, files=[".gitignore"])
        self.assertTrue(res["ok"], res["hard"])

    def test_tracked_env_file_is_red(self):
        res = hyg.hygiene(self.root, files=[".env"])
        self.assertFalse(res["ok"])
        self.assertTrue(res["hard"])


if __name__ == "__main__":
    unittest.main()

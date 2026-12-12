# -*- coding: utf-8 -*-
"""S3 的闸：破坏性动作只有一个入口，而那个入口不接受自带档位。

这一组测的不是「能不能删」，是**删之前的那个"不许"有没有真的拦住**：
每一条 deny / unknown / ask 的用例都同时断言「退出码对」和「文件还在」。
只看退出码的测法，遇到「判了拒但还是删了」会绿——那正是要防的形状。
"""
from __future__ import annotations

import ast
import unittest
from pathlib import Path

import sys

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "scripts"))

import act  # noqa: E402

BASE = {
    "mode": "confirm-on-demand",
    "source": "human",
    "observed_at": "2026-12-12T17:20:00+08:00",
    "policy_version": 7,
    "allow": ["fs.read"],
    "require_confirm": ["git.push"],
    "deny": ["fs.delete"],
}


class 入口必须先判后动(unittest.TestCase):
    """受害者必须放在**仓库内**：入口的 first check 是「仓外一律不代跑」，
    拿系统临时目录当靶子测不到 allow/apply 这条正路，会在更早的分支就退掉。"""

    def setUp(self):
        import shutil
        import uuid
        self.tmp = REPO / "out" / ("_act_" + uuid.uuid4().hex[:8])
        self.tmp.mkdir(parents=True)
        self._rm = shutil.rmtree
        self.victim = self.tmp / "victim.txt"
        self.victim.write_text("x", encoding="utf-8")
        self.audit = self.tmp / "act.jsonl"

    def tearDown(self):
        self._rm(self.tmp, ignore_errors=True)

    def 跑(self, action, cfg, *, apply=True, token=""):
        return act.evaluate_and_act(action, cfg, target=self.victim, apply=apply,
                                    confirm_token=token, audit_path=self.audit)

    def test_deny_不执行_文件还在(self):
        code, rec = self.跑("fs.delete", BASE)
        self.assertEqual(code, act.EXIT_DENY)
        self.assertEqual(rec["effect"], "deny")
        self.assertTrue(self.victim.exists(), "判了拒，文件却没了——这道闸是摆设")

    def test_拼错的动作按判不了处理_也不动(self):
        code, rec = self.跑("fs.delet", BASE)
        self.assertEqual(code, act.EXIT_UNKNOWN)
        self.assertEqual(rec["effect"], "unknown")
        self.assertTrue(self.victim.exists())

    def test_ask_没令牌不动(self):
        cfg = dict(BASE, deny=[], require_confirm=["fs.delete"])
        code, rec = self.跑("fs.delete", cfg, token="")
        self.assertEqual(code, act.EXIT_NEED_CONFIRM)
        self.assertFalse(rec["confirmed"])
        self.assertTrue(self.victim.exists())

    def test_ask_令牌不对不动(self):
        cfg = dict(BASE, deny=[], require_confirm=["fs.delete"])
        code, _ = self.跑("fs.delete", cfg, token="自己编的")
        self.assertEqual(code, act.EXIT_NEED_CONFIRM)
        self.assertTrue(self.victim.exists())

    def test_ask_令牌对才动(self):
        cfg = dict(BASE, deny=[], require_confirm=["fs.delete"])
        old = act.os.environ.get("FDE_CONFIRM")
        act.os.environ["FDE_CONFIRM"] = "人给的"
        try:
            code, rec = self.跑("fs.delete", cfg, token="人给的")
        finally:
            if old is None:
                act.os.environ.pop("FDE_CONFIRM", None)
            else:
                act.os.environ["FDE_CONFIRM"] = old
        self.assertEqual(code, act.EXIT_OK)
        self.assertTrue(rec["confirmed"])
        self.assertFalse(self.victim.exists(), "令牌对上了却没删——这条路是断的")

    def test_allow_默认只演不做(self):
        cfg = dict(BASE, deny=[], allow=["fs.delete"])
        code, _ = self.跑("fs.delete", cfg, apply=False)
        self.assertEqual(code, act.EXIT_OK)
        self.assertTrue(self.victim.exists(), "dry-run 把文件删了")

    def test_allow_加apply才动(self):
        cfg = dict(BASE, deny=[], allow=["fs.delete"])
        code, _ = self.跑("fs.delete", cfg, apply=True)
        self.assertEqual(code, act.EXIT_OK)
        self.assertFalse(self.victim.exists())

    def test_仓外目标一律不代跑(self):
        import tempfile

        cfg = dict(BASE, deny=[], allow=["fs.delete"])
        with tempfile.TemporaryDirectory() as td:
            outside = Path(td) / "v.txt"
            outside.write_text("x", encoding="utf-8")
            self.assertFalse(act._inside_repo(outside))
            code, rec = act.evaluate_and_act("fs.delete", cfg, target=outside, apply=True,
                                             audit_path=self.audit)
            self.assertEqual(code, act.EXIT_DENY)
            self.assertEqual(rec["reason"], "target-outside-repo")
            self.assertTrue(outside.exists())

    def test_目标不存在按拒处理(self):
        cfg = dict(BASE, deny=[], allow=["fs.delete"])
        self.victim.unlink()
        code, rec = self.跑("fs.delete", cfg)
        self.assertEqual(code, act.EXIT_DENY)
        self.assertEqual(rec["reason"], "target-missing")

    def test_目录不当文件删(self):
        cfg = dict(BASE, deny=[], allow=["fs.delete"])
        code, rec = act.evaluate_and_act("fs.delete", cfg, target=REPO / "scripts",
                                         apply=True, audit_path=self.audit)
        self.assertEqual(code, act.EXIT_DENY)
        self.assertEqual(rec["reason"], "target-not-file")
        self.assertTrue((REPO / "scripts").is_dir())


class 审计要覆盖拒绝而不是只覆盖成功(unittest.TestCase):
    def test_拒的那一笔也留痕(self):
        import json
        import tempfile

        with tempfile.TemporaryDirectory() as td:
            audit = Path(td) / "a.jsonl"
            victim = Path(td) / "v.txt"
            victim.write_text("x", encoding="utf-8")
            act.evaluate_and_act("fs.delete", BASE, target=victim, apply=True, audit_path=audit)
            lines = audit.read_text(encoding="utf-8").strip().splitlines()
            self.assertEqual(len(lines), 1)
            rec = json.loads(lines[0])
            for key in ("ts", "action", "effect", "reason", "mode", "policy_version",
                        "observed_at", "target", "apply", "confirmed", "exit"):
                self.assertIn(key, rec)
            self.assertEqual(rec["exit"], act.EXIT_DENY)
            self.assertEqual(rec["policy_version"], 7)


class 入口不许自带档位(unittest.TestCase):
    """S3 的核心约束：被约束者不能自己给自己发许可。下面两条都是静态断言。"""

    def setUp(self):
        self.src = (REPO / "scripts" / "act.py").read_text(encoding="utf-8")
        self.tree = ast.parse(self.src)

    def test_argparse_里没有档位参数(self):
        bad = []
        for node in ast.walk(self.tree):
            if isinstance(node, ast.Call) and getattr(node.func, "attr", "") == "add_argument":
                for arg in node.args:
                    if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
                        if "mode" in arg.value or "permission" in arg.value:
                            bad.append(arg.value)
        self.assertEqual(bad, [], f"入口带了档位参数 {bad}——等于把 PDP 交回被约束者")

    def test_必须真的调用judge而不是抄一份规则(self):
        calls = [n for n in ast.walk(self.tree)
                 if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
                 and n.func.attr == "judge"]
        self.assertTrue(calls, "act.py 没有调 check_permissions.judge，说明判定是自己另写的一版")
        imported = any(isinstance(n, ast.Import) and any(a.name == "check_permissions" for a in n.names)
                       for n in ast.walk(self.tree))
        self.assertTrue(imported, "act.py 没有 import check_permissions")


class 没接入的动作不许假装做完了(unittest.TestCase):
    def test_git_push_判定过了也只退4(self):
        import tempfile

        with tempfile.TemporaryDirectory() as td:
            old = act.os.environ.get("FDE_CONFIRM")
            act.os.environ["FDE_CONFIRM"] = "人给的"
            try:
                code, rec = act.evaluate_and_act(
                    "git.push", BASE, target=Path("origin/main"), confirm_token="人给的",
                    audit_path=Path(td) / "a.jsonl")
            finally:
                if old is None:
                    act.os.environ.pop("FDE_CONFIRM", None)
                else:
                    act.os.environ["FDE_CONFIRM"] = old
        self.assertEqual(code, act.EXIT_NOT_WIRED)
        self.assertEqual(rec["effect"], "ask")
        self.assertTrue(rec["confirmed"])

    def test_登记与实现不脱节(self):
        self.assertEqual(act.WIRED, {"fs.delete"},
                         "WIRED 变了就要同时补执行函数与反向断言，不能只加个名字")
        self.assertFalse(act.WIRED & act.DECLARED_ONLY, "同一个动作同时出现在两个集合里")

    def test_自检全绿(self):
        self.assertEqual(act.selftest(), 0)


if __name__ == "__main__":
    unittest.main()

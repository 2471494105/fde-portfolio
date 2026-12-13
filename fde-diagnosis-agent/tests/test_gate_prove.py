"""「闸有没有反例」这道闸自己的反例与边界。

三条必须钉住的语义（对应 `scripts/check_gate_prove.py` 头部 ①②③）：
1. 缺证只提示不判红——机制先跑通，别一上线就让整仓红；
2. 白条判红——`prove` 指不到真实用例，比没写更坏（它看起来已经证过了）；
3. 一证多用判红——一条证只证一道闸，共用等于两条都只证了一半。

外加强拦：**真实仓库里所有会拦人的闸一条都不许缺证**（不限环）。
这条比闸本身严格，是有意的：新加闸忘了写证，`unittest` 当场红，不用等这道闸升 block。
"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts import gate_manifest as gm  # noqa: E402
import importlib.util  # noqa: E402

_spec = importlib.util.spec_from_file_location(
    "check_gate_prove", ROOT / "scripts" / "check_gate_prove.py")
gp = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(gp)

REAL_PROVE = "tests.test_lock.VersionRangeTest.test_above_upper_bound_is_red"


def gate(**kw) -> dict:
    base = {"label": "假的闸", "judges": "x:y", "ring": 0, "deps": "none",
            "severity": "block", "owner": "scripts/", "promotion": "blocking",
            "budget_s": 60, "path": "scripts/check_x.py"}
    base.update(kw)
    return base


class NeedsProof(unittest.TestCase):
    def test_blocks_in_hermetic_rings_need_it(self):
        self.assertTrue(gp.needs_proof(gate()))
        self.assertTrue(gp.needs_proof(gate(ring=1)))

    def test_warn_gates_do_not(self):
        self.assertFalse(gp.needs_proof(gate(severity="warn", promotion="informing")))

    def test_slow_rings_also_need_it(self):
        """环不参与门槛：证是 hermetic 单测，闸要不要库与「证跑不跑得起来」是两件事。

        第一版只要求 R0/R1，漏掉的正是数据侧那 6 道——它们「有出口、没证据」。
        """
        self.assertTrue(gp.needs_proof(gate(ring=2)))
        self.assertTrue(gp.needs_proof(gate(ring=3)))

    def test_shells_do_not(self):
        """薄壳不判事，证由它转发的聚合闸承担。"""
        self.assertFalse(gp.needs_proof(gate(judges="delegate:check_docs#doc_refs")))
        shell = gate(judges=["delegate:check_docs#docs_index", "delegate:check_docs#doc_refs"])
        self.assertFalse(gp.needs_proof(shell))
        mixed = gate(judges=["doc:format", "delegate:check_docs#doc_refs"])
        self.assertTrue(gp.needs_proof(mixed), "混写说明它自己也判事，仍要证")


class Audit(unittest.TestCase):
    def test_missing_is_only_listed(self):
        missing, fake, shared = gp.audit([gate()])
        self.assertEqual(len(missing), 1)
        self.assertIn("scripts/check_x.py", missing[0])
        self.assertEqual((fake, shared), ([], []))

    def test_white_slip_is_red(self):
        bad = gate(prove="tests.test_lock.NoSuchClass.test_nope")
        _missing, fake, _shared = gp.audit([bad])
        self.assertEqual(len(fake), 1)
        self.assertIn("没有类 NoSuchClass", fake[0])

    def test_wrong_shape_is_red(self):
        _missing, fake, _shared = gp.audit([gate(prove="test_lock.VersionRangeTest.x")])
        self.assertTrue(fake and "要写成" in fake[0], fake)

    def test_missing_test_file_is_red(self):
        _missing, fake, _shared = gp.audit([gate(prove="tests.test_nope.C.m")])
        self.assertTrue(fake and "不存在" in fake[0], fake)

    def test_one_proof_two_gates_is_red(self):
        a = gate(prove=REAL_PROVE, path="scripts/check_a.py")
        b = gate(prove=REAL_PROVE, path="scripts/check_b.py")
        _missing, fake, shared = gp.audit([a, b])
        self.assertEqual(fake, [])
        self.assertEqual(len(shared), 1)
        self.assertIn("2 道闸共用", shared[0])

    def test_clean_set_is_clean(self):
        self.assertEqual(gp.audit([gate(prove=REAL_PROVE)]), ([], [], []))


class ManifestField(unittest.TestCase):
    def _helper_without_assert(self):
        """给「空方法当证」那条用例做靶子：它会跑、会绿、什么都不判。"""
        return 1

    def test_manifest_accepts_real_prove(self):
        self.assertEqual(gm.problems(gate(prove=REAL_PROVE), "scripts/check_x.py"), [])

    def test_manifest_rejects_white_slip(self):
        bad = gm.problems(gate(prove="tests.test_lock.C.nope"), "scripts/check_x.py")
        self.assertTrue(any("prove" in b for b in bad), bad)
        # 指得到、但方法里一个断言都没有：同样算白条（`def test_x(self): pass` 也「每次都会跑」）
        empty = gm.problems(
            gate(prove="tests.test_gate_prove.ManifestField._helper_without_assert"),
            "scripts/check_x.py")
        self.assertTrue(any("没有任何断言" in b for b in empty), empty)


class RealRepo(unittest.TestCase):
    def test_real_repo_block_gates_all_have_proof(self):
        """硬拦：所有会拦人的闸（含 R2/R3）都必须带证。新闸不加证，这里红。"""
        gates, unclassified = gm.load()
        self.assertEqual(unclassified, [])
        missing, fake, shared = gp.audit(gates)
        self.assertEqual(fake, [], "证的指向必须真实")
        self.assertEqual(shared, [], "一条证只许证一道闸")
        self.assertEqual(missing, [], "这些闸会拦人却没写 prove")

    def test_real_repo_proves_are_resolvable(self):
        """每条真实证都要能被解析到「类 → 方法」，不是只对上前缀。"""
        gates, _ = gm.load()
        for g in gates:
            if "prove" not in g:
                continue
            with self.subTest(gate=g["path"]):
                self.assertIsNone(gm.prove_problem(g["prove"]))


if __name__ == "__main__":
    unittest.main()

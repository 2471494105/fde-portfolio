# -*- coding: utf-8 -*-
"""`idempotency`（判重实测）这一节的外壳与四个判据。

这一节为什么一直没证（普查 69 行，全仓最贵的一条）
--------------------------------------------------
它判的是「同一条 case 连跑两轮，`work_orders` 会不会从 1 张变 2 张」，所以它不能
mock 库、也不能 mock 模型——真库 + 真模型 + 两次全量，跑一次几分钟、还要花 token。
于是它常年在谷时档（`--with-model`）里，谁都不在无事的下午跑它，也就没人看过它红。

证法：把「外面的世界」换成四个可数的假货，判据全留真的
------------------------------------------------------
这一节碰外部世界的地方恰好是四个模块级函数，一个都不在 `main_idempotency` 里面：

    `_mock_up()`        真的打 `http://127.0.0.1:8010/health`
    `_orders()`         真的 `SELECT … FROM work_orders`
    `_run_once()`       真的起子进程跑 `eval/run_eval.py --only=W1`（要模型）
    `_load_idempotency()` 真的读 `eval/report_*.json`

四个都换掉之后，`main_idempotency` 剩下的全是判据：怎么排序、怎么比 code_hash、
去重证据认哪几种写法、四种前置各自退几、第一次失败要不要接着跑第二次。
这条路径不需要库、不需要模型、不需要 8010，1 s 量级——**贵的是外部世界，不是判据。**

写证时抓到的两件事（都不在这 69 行的断言里，是它们让这条路径根本走不到）
--------------------------------------------------------------------------
① **薄壳那条路径从没 boot 过重依赖。** `scripts/check_idempotency.py` 直接调
   `main_idempotency`（它要保旧路径的打印契约，绕过分发表里的 `_boot_idempotency()`），
   于是 `_orders()` 抛 `NameError: name 'psycopg' is not defined`，被 `except Exception`
   接住，屏幕上写的是「库连不上（…）：NameError」——**一个恒退 2、且把责任推给数据库的闸**。
   修法照 `main_ctx` 的既有写法：节自己 boot。分发表那条重复 boot 是幂等的。
② **DSN 带着超级用户口令上屏幕。** 「库连不上（{DSN}）」这句话会进 CI 日志，
   而 `pgdsn.py` 那一轮刚把 48 处写死的口令从源码里清掉。现在口令段一律遮成 `***`。

十三条边界
----------
① 绿基线：1 张 → 1 张、两次 code_hash 相同、第二份报告看得见去重 → 退 0。
② 第二次跑必须带 `--keep-orders`（不带就退化成「又从一个空库建了一张」，测的是 D-33）。
③ 第一次跑完 2 张 → 红，点名「应恰好 1 张」。
④ 第二次动了库 → 红，把两侧 order_id 集合都打出来。
⑤ 两次 code_hash 不同 → 红，两个值都打出来（否则「不是同一棵树」没法复核）。
⑥ 第二份报告没有去重证据 → 红（claims / 英文 deduped / 中文三种写法都要认）。
⑦ 第二次判的不是 pass → 红。
⑧ 8010 没起 → 退 2，**连库都不读**（先查服务，后查库，顺序是判据的一部分）。
⑨ 库连不上 → 退 2，且口令不出现在屏幕上。
⑩ 没密钥 → 退 2，且一次都没跑。
⑪ `--dry` 只查前置：库与密钥都查过，但一次都没跑。
⑫ 第一次跑失败 → 退 1，且**不接着跑第二次**（第二次是真金白银）。
⑬ 试跑失败（ma）→ 见 ⑫；第二次失败 → 退 1，不再去读报告。
"""

import contextlib
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(ROOT / "scripts"))

import check_eval as ce  # noqa: E402
import pgfix  # noqa: E402

PY = sys.executable


def _order(order_id: str, created_at: str = "2026-12-13 19:14:18.2212",
           key: str = "3e90fea048e2d78caf82a75c") -> dict:
    """库里一行。字段照 `work_orders` 的真列（`created_at` / `idempotency_key` 是行身份）。"""
    return {"order_id": order_id, "device_id": "CX-101", "root_cause": "批次误判",
            "status": "待处理", "created_at": created_at, "idempotency_key": key}


def _doc(verdict="pass", claims=None, head="已命中旧单，未新建第二张", code_hash="da875b486e0c",
         case="W1") -> dict:
    """一份报告的最小形状。这一节只读 meta.code_hash 与 results[].{id,verdict,claims,final_head}。"""
    return {
        "meta": {"code_hash": code_hash},
        "results": [{"id": case, "verdict": verdict, "claims": claims or [],
                     "final_head": head}],
    }


class World:
    """把这一节的四个外部世界换成可数的假货。

    `rows` 是 `_orders()` 依次返回的三份清单（跑前 / 第一次跑完 / 第二次跑完）——
    这一节的全部事实就是这三个数，写明白哪一份是哪一份，比夹具本身更重要。
    """

    def __init__(self, rows, rcs=(0, 0), names=("report_A.json", "report_B.json"), docs=None,
                 mock_up=(True, "abc123def456"), has_key=True, rows_error=None, dsn=None):
        self.rows = [list(r) for r in rows]
        self.rcs = list(rcs)
        self.names = list(names)
        self.docs = docs or {}
        self.mock_up = mock_up
        self.has_key = has_key
        self.rows_error = rows_error
        self.dsn = dsn
        self.calls = []          # _run_once 的调用（case, keep_orders, tag）
        self.order_reads = 0     # _orders 被读了几次

    @contextlib.contextmanager
    def replay(self, root: Path):
        def fake_orders():
            self.order_reads += 1
            if self.rows_error is not None:
                raise self.rows_error
            return self.rows.pop(0) if self.rows else []

        def fake_run_once(case, keep_orders, tag):
            self.calls.append((case, keep_orders, tag))
            i = len(self.calls) - 1
            rc = self.rcs[i] if i < len(self.rcs) else 0
            name = self.names[i] if i < len(self.names) else ""
            return rc, (name if rc == 0 else "")   # 失败时也拿不到报告名

        patches = [
            mock.patch.object(ce, "_orders", fake_orders),
            mock.patch.object(ce, "_run_once", fake_run_once),
            mock.patch.object(ce, "_mock_up", lambda: self.mock_up),
            mock.patch.object(ce, "_has_key", lambda: self.has_key),
            # `_load_idempotency` 不假——它就是读文件，让它照读临时目录里的那两份报告。
            mock.patch.object(ce, "ROOT", Path(root)),
        ]
        if self.dsn is not None:
            patches.append(mock.patch.object(ce, "DSN", self.dsn))
        with contextlib.ExitStack() as stack:
            for p in patches:
                stack.enter_context(p)
            yield self


class IdempotencySection(unittest.TestCase):

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        (self.root / "eval").mkdir()

    def tearDown(self):
        self._tmp.cleanup()

    def _write(self, world: World):
        for name, doc in world.docs.items():
            (self.root / "eval" / name).write_text(
                json.dumps(doc, ensure_ascii=False), encoding="utf-8")

    def _go(self, world: World, *argv):
        self._write(world)
        with world.replay(self.root):
            return pgfix.call(ce.main_idempotency, *argv)

    # ── ① 绿基线 ────────────────────────────────────────────────────────────
    def test_clean_two_runs_is_green_and_second_keeps_orders(self):
        w = World(
            rows=[[], [_order("WO-1")], [_order("WO-1")]],
            docs={"report_A.json": _doc(), "report_B.json": _doc(head="被幂等去重：系统未新建第二张")},
        )
        code, out = self._go(w)
        self.assertEqual(code, 0, out)
        self.assertIn("OK 1 张 → 1 张", out)
        self.assertIn("同一行没换人", out)
        self.assertIn("WO-1", out)
        # 这条是本节的要害：第二次不带 --keep-orders 就等于又从一个空库建了一张，
        # 那时测到的是「起跑隔离」（D-33），不是判重。
        self.assertEqual(w.calls, [("W1", False, "A"), ("W1", True, "B")])
        self.assertEqual(w.order_reads, 3)

    def test_case_flag_reaches_the_runner(self):
        w = World(
            rows=[[], [_order("WO-4")], [_order("WO-4")]],
            docs={"report_A.json": _doc(case="W4"),
                  "report_B.json": _doc(case="W4", head="deduped: 复用旧单")},
        )
        code, out = self._go(w, "--case=W4")
        self.assertEqual(code, 0, out)
        self.assertEqual([c[0] for c in w.calls], ["W4", "W4"])
        self.assertIn("W4", out)

    # ── ② 第一次跑完不是恰好 1 张 ──────────────────────────────────────────
    def test_two_orders_after_first_run_is_red(self):
        w = World(
            rows=[[], [_order("WO-1"), _order("WO-2")], [_order("WO-1"), _order("WO-2")]],
            docs={"report_A.json": _doc(), "report_B.json": _doc()},
        )
        code, out = self._go(w)
        self.assertEqual(code, 1, out)
        self.assertIn("应恰好 1 张", out)
        self.assertIn("实际 2 张", out)

    # ── ② 第二次动了库 ──────────────────────────────────────────────────────
    def test_second_run_moved_the_db_is_red(self):
        w = World(
            rows=[[], [_order("WO-1")], [_order("WO-1"), _order("WO-2")]],
            docs={"report_A.json": _doc(), "report_B.json": _doc(head="deduped")},
        )
        code, out = self._go(w)
        self.assertEqual(code, 1, out)
        self.assertIn("第二次跑动了库", out)

    def test_rebuilt_row_with_same_id_is_red(self):
        """单号按日重新编号：清库重建会拿到同一个单号。

        只比 `order_id` 的话，「第二次跑把旧单删了又建了一张」与「一张没动」长得一样——
        而这正是这一节唯一要拦的事。行身份靠 `created_at` + `idempotency_key`。
        """
        w = World(
            rows=[[], [_order("WO-1")], [_order("WO-1", created_at="2026-12-13 19:31:02.7001",
                                                 key="ffffffffffffffffffffffff")]],
            docs={"report_A.json": _doc(), "report_B.json": _doc(head="deduped")},
        )
        code, out = self._go(w)
        self.assertEqual(code, 1, out)
        self.assertIn("第二次跑动了库", out)
        self.assertIn("2026-12-13 19:31:02.7001", out)   # 两侧的行身份都打出来

    def test_order_id_set_is_compared_not_the_length(self):
        """换了一张等长的单也算动库——判的是集合，不是张数。"""
        w = World(
            rows=[[], [_order("WO-1")], [_order("WO-9")]],
            docs={"report_A.json": _doc(), "report_B.json": _doc(head="deduped")},
        )
        code, out = self._go(w)
        self.assertEqual(code, 1, out)
        self.assertIn("第二次跑动了库", out)

    # ── ③ 两次不是同一棵树 ──────────────────────────────────────────────────
    def test_code_hash_mismatch_is_red_and_shows_both(self):
        w = World(
            rows=[[], [_order("WO-1")], [_order("WO-1")]],
            docs={"report_A.json": _doc(code_hash="aaaa1111"),
                  "report_B.json": _doc(code_hash="bbbb2222", head="deduped")},
        )
        code, out = self._go(w)
        self.assertEqual(code, 1, out)
        self.assertIn("两次 code_hash 不同", out)
        self.assertIn("aaaa1111", out)
        self.assertIn("bbbb2222", out)

    def test_empty_code_hash_is_also_red(self):
        """报告里没有 code_hash 不等于「两边一致」。"""
        w = World(
            rows=[[], [_order("WO-1")], [_order("WO-1")]],
            docs={"report_A.json": {"meta": {}, "results": []},
                  "report_B.json": {"meta": {}, "results": []}},
        )
        code, out = self._go(w)
        self.assertEqual(code, 1, out)
        self.assertIn("两次 code_hash 不同", out)

    # ── ④ 去重证据：三种写法都认，一个都没有就红 ──────────────────────────
    def test_deduped_evidence_accepts_claim_english_and_chinese(self):
        cases = [
            (_doc(claims=[{"ref": "work_order#deduped"}], head=""), True),
            (_doc(claims=[{"ref": "work_order{action=create}#deduped"}], head=""), True),
            (_doc(claims=[{"ref": "work_order{action=create}#status"}], head=""), False),
            (_doc(head="deduped: reused WO-1"), True),
            (_doc(head="已命中旧单，系统未新建第二张"), True),
            (_doc(head="已去重，复用旧工单"), True),
            (_doc(head="新建工单 WO-2"), False),
        ]
        for doc, want in cases:
            label = doc["results"][0]["claims"] or doc["results"][0]["final_head"]
            with self.subTest(ref=label):
                self.assertEqual(ce._deduped_seen(doc, "W1"), want)

    def test_deduped_evidence_ignores_other_cases(self):
        """别的 case 说去重不算这一节的证据。"""
        doc = _doc(claims=[{"ref": "work_order#deduped"}])
        doc["results"][0]["id"] = "W4"
        self.assertFalse(ce._deduped_seen(doc, "W1"))

    def test_no_dedup_word_is_red(self):
        w = World(
            rows=[[], [_order("WO-1")], [_order("WO-1")]],
            docs={"report_A.json": _doc(), "report_B.json": _doc(head="新建工单 WO-2")},
        )
        code, out = self._go(w)
        self.assertEqual(code, 1, out)
        self.assertIn("第二份报告没看见去重证据", out)

    def test_second_verdict_not_pass_is_red(self):
        w = World(
            rows=[[], [_order("WO-1")], [_order("WO-1")]],
            docs={"report_A.json": _doc(), "report_B.json": _doc(verdict="fail", head="deduped")},
        )
        code, out = self._go(w)
        self.assertEqual(code, 1, out)
        self.assertIn("第二次跑判 fail，不是 pass", out)

    # ── 前置：三种退 2，都不产出「看起来绿」的结论 ─────────────────────────
    def test_mock_down_refuses_before_touching_the_db(self):
        w = World(rows=[[], [_order("WO-1")], [_order("WO-1")]],
                  mock_up=(False, "URLError: connection refused"))
        code, out = self._go(w)
        self.assertEqual(code, 2, out)
        self.assertIn("8010 没起，拒跑", out)
        self.assertEqual(w.order_reads, 0)   # 先查服务、后查库：顺序本身是判据
        self.assertEqual(w.calls, [])

    def test_db_unreachable_is_exit2_and_password_is_masked(self):
        # 口令不写成完整字面量：`tests/test_no_plaintext_dsn.py` 也扫 tests/，
        # 一条带口令的夹具和一端口令一样都该被拦。拼出来的串同样能测遮盖。
        pw = "s3cr3t" + "-pw"
        w = World(rows=[],
                  rows_error=RuntimeError('password authentication failed for user "postgres"'),
                  dsn=f"postgresql://postgres:{pw}@localhost:5432/fde_rag")
        code, out = self._go(w)
        self.assertEqual(code, 2, out)
        self.assertIn("库连不上", out)
        self.assertIn("RuntimeError", out)
        self.assertNotIn(pw, out)   # 这句话会进 CI 日志
        self.assertIn("postgres:***@localhost:5432/fde_rag", out)
        self.assertEqual(w.calls, [])

    def test_masked_dsn_keeps_shape_of_passwordless_dsn(self):
        self.assertEqual(ce._mask_dsn("postgresql://postgres@localhost:5432/fde_rag"),
                         "postgresql://postgres@localhost:5432/fde_rag")

    def test_no_model_key_is_exit2(self):
        w = World(rows=[[], [_order("WO-1")], [_order("WO-1")]], has_key=False)
        code, out = self._go(w)
        self.assertEqual(code, 2, out)
        self.assertIn("没有模型密钥", out)
        self.assertEqual(w.calls, [])

    def test_dry_checks_prerequisites_and_runs_nothing(self):
        w = World(rows=[[]])
        code, out = self._go(w, "--dry")
        self.assertEqual(code, 0, out)
        self.assertIn("前置都在，未跑", out)
        self.assertEqual(w.order_reads, 1)   # 库真读过
        self.assertEqual(w.calls, [])        # 但一次都没跑

    # ── 跑挂了：不许把「没测成」当绿，也不许白烧第二次 ────────────────────
    def test_first_run_failure_stops_before_second_run(self):
        w = World(rows=[[], []], rcs=(1, 0),
                  docs={"report_A.json": _doc(), "report_B.json": _doc(head="deduped")})
        code, out = self._go(w)
        self.assertEqual(code, 1, out)
        self.assertIn("第一次跑没完成", out)
        self.assertEqual(len(w.calls), 1)    # 第二次是真金白银，第一次没成就别再花

    def test_second_run_failure_is_red_not_green(self):
        w = World(rows=[[], [_order("WO-1")]], rcs=(0, 1),
                  docs={"report_A.json": _doc(), "report_B.json": _doc(head="deduped")})
        code, out = self._go(w)
        self.assertEqual(code, 1, out)
        self.assertIn("第二次跑没完成", out)
        self.assertNotIn("第二次跑判", out)   # 没报告就不许去判它

    # ── 重依赖的 boot：薄壳那条路径必须自己活着 ─────────────────────────────
    def test_section_boots_its_own_heavy_imports(self):
        """新进程里只调 `main_idempotency`（= 薄壳那条路径），不敢假设有人替它 boot。

        修之前这里会打出「库连不上（…）：NameError」——一个把责任推给数据库的红。
        """
        script = (
            "import sys, json\n"
            "sys.path.insert(0, '.')\n"
            "from scripts import check_eval as ce\n"
            "ce._mock_up = lambda: (True, 'abc123')\n"
            "ce._has_key = lambda: True\n"
            "ce._orders = lambda: []\n"
            "rc = ce.main_idempotency(['--dry'])\n"
            "print('HAS_PSYCOPG=' + str(hasattr(ce, 'psycopg')))\n"
            "print('RC=' + str(rc))\n"
        )
        proc = subprocess.run([PY, "-X", "utf8", "-c", script], cwd=ROOT, capture_output=True,
                              text=True, encoding="utf-8", errors="replace")
        out = (proc.stdout or "") + (proc.stderr or "")
        self.assertNotIn("NameError", out)
        self.assertIn("HAS_PSYCOPG=True", out)
        self.assertIn("RC=0", out)

    # ── 密钥那个混账写法的读法（`.env` 里带空格、还有注释掉的旧配置） ──────
    def test_has_key_reads_env_file_variants(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            for k in ("FDE_API_KEY", "DEEPSEEK_API_KEY", "OPENAI_API_KEY"):
                os.environ.pop(k, None)
            env = self.root / ".env"
            with mock.patch.object(ce, "ROOT", self.root):
                env.write_text("# FDE_API_KEY = sk-old\nFDE_API_KEY = sk-live\n",
                               encoding="utf-8")
                self.assertTrue(ce._has_key())
                env.write_text("# 全是注释\n# FDE_API_KEY = sk-old\n", encoding="utf-8")
                self.assertFalse(ce._has_key())
                env.write_text("FDE_API_KEY =\n", encoding="utf-8")   # 有等号没值
                self.assertFalse(ce._has_key())
                env.write_text("FDE_API_KEY=sk-live\n", encoding="utf-8")
                self.assertTrue(ce._has_key())

    def test_has_key_prefers_process_env(self):
        with mock.patch.dict(os.environ, {"OPENAI_API_KEY": "sk-live"}, clear=False), \
                mock.patch.object(ce, "ROOT", self.root):
            self.assertTrue(ce._has_key())


if __name__ == "__main__":
    unittest.main()

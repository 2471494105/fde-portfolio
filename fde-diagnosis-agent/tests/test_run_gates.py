"""`run_gates.py` 与门籍的自检：不许漏闸、不许把「未观测」记成绿、不许门籍说谎。

三个要守的东西（最后一个才是这一版新加的）
----------------------------------------
1. **不许漏闸**：磁盘上每道闸要么有门籍、要么在基线 `gate_unclassified.json` 里；
   基线里不许留着已经分类好的（基线只许减，否则它会退化成第二张手写清单）。
2. **不许把「没库」记成「过了」**：那就是 `DOC-185` 的「没观测到 ≠ 没问题」。
3. **门籍不许自相矛盾**：`deps=db` 的闸进不了 R0/R1（TAP 只收 hermetic 的进提交前）；
   `severity=warn` 的闸不能标 blocking（dbt：warning 不是 error）；`owner` 必须指到真东西。
"""

from __future__ import annotations

import io
import sys
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import scripts.gate_manifest as gm  # noqa: E402
import scripts.run_gates as rg  # noqa: E402

DATA_PLANE = ("scripts/check_client_registry.py", "scripts/check_registry_consistency.py",
              "scripts/check_future_breaks.py")

# `DOC-187` 当时就存在的 36 道闸。基线只许从这里往下减——新闸想混进基线，
# 就得先改这张表（一次看得见的改动），而不是在 JSON 里偷偷加一行。
LEGACY_36 = frozenset({
    "scripts/check_alarm_ack.py",
    "scripts/check_axis_boundary.py",
    "scripts/check_axis_completeness.py",
    "scripts/check_baseline_full.py",
    "scripts/check_coverage_declared.py",
    "scripts/check_criteria_mutants.py",
    "scripts/check_criterion_bindings.py",
    "scripts/check_ctx.py",
    "scripts/check_data_contract.py",
    "scripts/check_db_floor.py",
    "scripts/check_defect_fields.py",
    "scripts/check_ds_delete.py",
    "scripts/check_ds_incremental.py",
    "scripts/check_ds_matrix.py",
    "scripts/check_ds_parity.py",
    "scripts/check_egress_fields.py",
    "scripts/check_eval.py",
    "scripts/check_facts.py",
    "scripts/check_freshness.py",
    "scripts/check_graph_topology.py",
    "scripts/check_idempotency.py",
    "scripts/check_ids_contract.py",
    "scripts/check_ledger_status.py",
    "scripts/check_lock.py",
    "scripts/check_permissions.py",
    "scripts/check_ref_integrity.py",
    "scripts/check_render_contract.py",
    "scripts/check_schema.py",
    "scripts/check_seed_coverage.py",
    "scripts/check_source_schema.py",
    "scripts/check_source_values.py",
    "scripts/check_state_fields.py",
    "scripts/check_station_contract.py",
    "scripts/check_status_policy.py",
    "scripts/check_summary.py",
    "scripts/check_sync.py",
})


class ManifestTest(unittest.TestCase):
    def setUp(self):
        self.gates, self.unclassified = gm.load()
        self.by_path = {g["path"]: g for g in self.gates}

    def test_every_gate_has_manifest_or_baseline(self):
        base = set(gm.baseline())
        stray = [p for p in self.unclassified if p not in base]
        self.assertEqual(stray, [],
                         "这些闸既没门籍也不在基线里——等于没人知道它该在哪一环、红了拦不拦人")

    def test_baseline_does_not_rot(self):
        base = set(gm.baseline())
        leftovers = sorted(base & set(self.by_path))
        self.assertEqual(leftovers, [], "这些闸已经有门籍了，基线里那行要删掉（基线只许减）")
        gone = sorted(base - set(gm.gate_paths()))
        self.assertEqual(gone, [], "基线里写了磁盘上不存在的脚本")

    def test_manifest_fields_valid(self):
        bad = []
        for g in self.gates:
            bad += gm.problems(g, g["path"])
        self.assertEqual(bad, [])

    def test_mutates_field_is_validated(self):
        """`mutates` 只能是 bool，且 true 进不了 R0/R1（会改工作区的不是 hermetic 测试）。"""
        gate = {"label": "会改源码的闸", "judges": "criterion:mutation_probe", "ring": 0,
                "deps": "none", "severity": "block", "owner": "docs/",
                "promotion": "blocking", "budget_s": 60, "mutates": True}
        bad = gm.problems(gate, "scripts/check_x.py")
        self.assertTrue(any("mutates" in b for b in bad), bad)
        gate["ring"] = 3
        self.assertEqual(gm.problems(gate, "scripts/check_x.py"), [])
        gate["mutates"] = "yes"
        self.assertTrue(any("只能是 true/false" in b
                            for b in gm.problems(gate, "scripts/check_x.py")))

    def test_data_plane_classified(self):
        for path in DATA_PLANE:
            self.assertIn(path, self.by_path, f"{path} 必须已有门籍，否则「下次跑会提醒」不成立")
        self.assertEqual(self.by_path["scripts/check_client_registry.py"]["deps"], "db")
        self.assertEqual(self.by_path["scripts/check_registry_consistency.py"]["deps"], "none")
        self.assertEqual(self.by_path["scripts/check_future_breaks.py"]["deps"], "none")

    def test_db_gate_never_in_hermetic_ring(self):
        bad = [(g["path"], g["ring"]) for g in self.gates
               if g["deps"] == "db" and g["ring"] in gm.HERMETIC_RINGS]
        self.assertEqual(bad, [], "连库的闸不许进提交前/合并门（TAP eligibility）")

    def test_mutating_gate_never_in_hermetic_ring(self):
        """会改源码的闸（变异探针）不是 hermetic 测试：结构上进不了 R0/R1。"""
        bad = [(g["path"], g["ring"]) for g in self.gates
               if g.get("mutates") and g["ring"] in gm.HERMETIC_RINGS]
        self.assertEqual(bad, [], "改工作区的闸不许进提交前/合并门")
        with_mutates = {g["path"] for g in self.gates if g.get("mutates")}
        self.assertIn("scripts/check_eval.py", with_mutates,
                      "check_eval 的 criteria_mutants 节会改源码，必须标 mutates")
        self.assertIn("scripts/check_criteria_mutants.py", with_mutates)

    def test_ring_budgets_are_bazels(self):
        # 数字必须和 Bazel 的 size→timeout 表一致；改这里就得同时改 gate_manifest 的注释依据。
        self.assertEqual({r: gm.RINGS[r]["budget_s"] for r in sorted(gm.RINGS)},
                         {0: 60, 1: 300, 2: 900, 3: 3600})
        self.assertEqual(gm.BATCH_BUDGET_S, 600)

    def test_baseline_only_shrinks(self):
        """基线只能减：新闸必须自己写门籍，不许借基线躲过分类。"""
        base = set(gm.baseline())
        self.assertTrue(base <= LEGACY_36,
                        "基线里出现了 DOC-187 之后的新脚本——新闸要自己写 GATE，不许加进基线")
        new_gates = set(gm.gate_paths()) - LEGACY_36
        missing = sorted(p for p in new_gates if p not in self.by_path)
        self.assertEqual(missing, [], "这些闸是 DOC-187 之后加的，却没写门籍")

    def test_unclassified_baseline_count_matches(self):
        payload = gm.baseline()
        self.assertEqual(len(payload), len(set(payload)))
        self.assertEqual(len(payload), len(self.unclassified),
                         "基线的行数要和磁盘上未分类的闸数一致；分类一批就删一行")


class ExitCodeTest(unittest.TestCase):
    def _run(self, codes: dict[str, int], argv=()):
        def fake(script, timeout=3600):
            return codes.get(script, 0), f"{script} 的末行"

        buf = io.StringIO()
        with mock.patch.object(rg, "run_one", fake), redirect_stdout(buf):
            code = rg.main(list(argv))
        return code, buf.getvalue()

    def test_all_green(self):
        code, out = self._run({})
        self.assertEqual(code, rg.EXIT_OK)
        self.assertIn("全过", out)

    def test_red_exits_1(self):
        code, out = self._run({"scripts/check_docs.py": 1})
        self.assertEqual(code, rg.EXIT_RED)
        self.assertIn("有红 1 道", out)
        self.assertIn("文档规范", out)

    def test_unobserved_exit_is_not_green(self):
        code, out = self._run({"scripts/check_client_registry.py": 2})
        self.assertEqual(code, rg.EXIT_UNOBSERVED)
        self.assertIn("未观测", out)
        self.assertIn("不算绿", out)

    def test_skip_db_marks_unobserved(self):
        code, out = self._run({}, ["--skip-db"])
        self.assertEqual(code, rg.EXIT_UNOBSERVED)


    def test_red_wins_over_unobserved(self):
        code, _ = self._run({"scripts/check_docs.py": 1, "scripts/check_client_registry.py": 2})
        self.assertEqual(code, rg.EXIT_RED)

    def test_refused_exit_is_unobserved_not_red(self):
        """退 3 = 本节拒跑（`check_schema` 头部的退出码表）：「无结论」不等于「通过」，也不等于红。"""
        code, out = self._run({"scripts/check_docs.py": 3})
        self.assertEqual(code, rg.EXIT_UNOBSERVED)
        self.assertIn("拒跑", out)
        self.assertIn("不算绿", out)

    def test_ring_filter_excludes_other_rings(self):
        _, out = self._run({}, ["--ring", "1"])
        self.assertIn("逐节覆盖", out)
        self.assertNotIn("文档规范", out)

    def test_warn_gate_red_is_yellow_not_red(self):
        warn_gate = {"label": "待观察的新闸", "ring": 0, "deps": "none", "severity": "warn",
                     "owner": "docs/", "promotion": "informing", "budget_s": 60,
                     "path": "scripts/check_docs.py"}
        buf = io.StringIO()
        with mock.patch.object(rg.gm, "load", return_value=([warn_gate], [])), \
                mock.patch.object(rg, "run_one", lambda s, timeout=3600: (1, "红了")), \
                redirect_stdout(buf):
            code = rg.main([])
        self.assertEqual(code, rg.EXIT_OK, "warn 闸红了不许拦人（dbt：warning 不是 error）")
        self.assertIn("黄", buf.getvalue())

    def test_over_budget_is_yellow_not_red(self):
        gate = {"label": "跑慢了的闸", "ring": 0, "deps": "none", "severity": "block",
                "owner": "docs/", "promotion": "blocking", "budget_s": 1,
                "path": "scripts/check_docs.py"}
        buf = io.StringIO()
        with mock.patch.object(rg.gm, "load", return_value=([gate], [])), \
                mock.patch.object(rg, "run_one", lambda s, timeout=3600: (0, "过了")), \
                mock.patch.object(rg.time, "monotonic", side_effect=[0, 0, 5, 5]), \
                redirect_stdout(buf):
            code = rg.main([])
        self.assertEqual(code, rg.EXIT_OK)
        self.assertIn("超预算", buf.getvalue())


class KnownRedsExplainTest(unittest.TestCase):
    """`known_reds(red)` 只分层、不改退码。

    S2 的原方案「R2 只在未登记红时非零」被 DOC-184 的单一判据原则否掉：退码一旦也看登记表，
    同一个红就被判两次。所以这里只测「话说得对不对」，退码仍由 `ExitCodeTest` 单独钉住。
    """

    def test_splits_known_and_new(self):
        line = rg.known_reds(["ref_integrity", "不存在的判据"])
        self.assertIn("登记过 1 道", line)
        self.assertIn("新信号 1 道", line)
        self.assertIn("ref_integrity", line)
        self.assertIn("不存在的判据", line)

    def test_no_red_keeps_the_whole_registry_note(self):
        """没有红时讲的是「表里都有哪些登记」，不是「本轮有几个红」。"""
        line = rg.known_reds([])
        self.assertIn("登记过的已知红", line)


class LedgerRowTest(unittest.TestCase):
    """P2：跑闸要留下「什么时候跑的、跑了多久、红没红」——不是新开一张表，是接 gov_check_run。"""

    GATE = "跑闸台账：结果翻成 gov_check_run 五态；账写不进去只报黄，不改退出码"

    DOC_GATE = {"label": "文档规范", "judges": "doc:format", "ring": 0, "deps": "none",
            "severity": "block", "owner": "docs/", "promotion": "blocking", "budget_s": 60,
            "path": "scripts/check_docs.py"}

    def test_status_mapping_matches_the_five_states(self):
        # 依据 data/schema_gov_check_run.sql：ok / warn / fail / error / skipped
        want = {"ok": "ok", "over_budget": "warn", "warn": "warn", "fail": "fail",
                "unobserved": "skipped"}
        for outcome, status in want.items():
            row = rg.ledger_row(self.DOC_GATE, outcome, 1200, "尾巴")
            self.assertEqual(row["status"], status, outcome)
            self.assertIn(row["status"], ("ok", "warn", "fail", "error", "skipped"))

    def test_red_and_yellow_counts_are_not_mixed(self):
        fail = rg.ledger_row(self.DOC_GATE, "fail", 900, "红了")
        warn = rg.ledger_row(self.DOC_GATE, "warn", 900, "黄了")
        skipped = rg.ledger_row(self.DOC_GATE, "unobserved", 0, "没库")
        self.assertEqual((fail["red_count"], fail["yellow_count"]), (1, 0))
        self.assertEqual((warn["red_count"], warn["yellow_count"]), (0, 1))
        self.assertEqual((skipped["red_count"], skipped["yellow_count"]), (0, 0),
                         "未观测既不是红也不是黄，记成 skipped")

    def test_check_id_is_stable_and_greppable(self):
        row = rg.ledger_row(self.DOC_GATE, "ok", 300, "过了")
        self.assertEqual(row["check_id"], "gate_check_docs")
        self.assertEqual(row["dataset"], "gates/ring0")
        self.assertEqual(row["details"]["ring"], 0)
        self.assertEqual(row["details"]["judges"], "doc:format")

    def test_ledger_failure_does_not_change_exit_code(self):
        """连不上库：只报黄，退出码还是 0——但必须露头（否则「看着有账、其实没记」）。"""
        buf = io.StringIO()
        with mock.patch.object(rg.gm, "load", return_value=([self.DOC_GATE], [])), \
                mock.patch.object(rg, "run_one", lambda s, timeout=3600: (0, "过了")), \
                mock.patch.object(rg, "write_ledger",
                                  side_effect=OSError("connection refused")), \
                redirect_stdout(buf):
            code = rg.main(["--ledger"])
        out = buf.getvalue()
        self.assertEqual(code, rg.EXIT_OK)
        self.assertIn("台账没写进去", out)
        self.assertIn("[黄]", out)

    def test_ledger_row_lands_in_queue(self):
        buf = io.StringIO()
        seen = []
        with mock.patch.object(rg.gm, "load", return_value=([self.DOC_GATE], [])), \
                mock.patch.object(rg, "run_one", lambda s, timeout=3600: (0, "过了")), \
                mock.patch.object(rg, "write_ledger",
                                  side_effect=lambda rows: seen.extend(rows) or len(rows)), \
                redirect_stdout(buf):
            rg.main(["--ledger"])
        self.assertEqual(len(seen), 1)
        self.assertEqual(seen[0]["check_id"], "gate_check_docs")
        self.assertIn("写了 1 行", buf.getvalue())

    def test_no_ledger_flag_writes_nothing(self):
        buf = io.StringIO()
        with mock.patch.object(rg.gm, "load", return_value=([self.DOC_GATE], [])), \
                mock.patch.object(rg, "run_one", lambda s, timeout=3600: (0, "过了")), \
                mock.patch.object(rg, "write_ledger") as w, redirect_stdout(buf):
            rg.main([])
        w.assert_not_called()


class ResidueTest(unittest.TestCase):
    """跑完比一次源码快照：变异类闸被杀会把变异体留在盘上（2026-12-13 连踩两次）。"""

    GATE = "跑闸收尾：跑出一道新改动的源码就判红，拿不到快照要明说「这次没核对」"

    DOC_GATE = {"label": "文档规范", "judges": "doc:format", "ring": 0, "deps": "none",
                "severity": "block", "owner": "docs/", "promotion": "blocking", "budget_s": 60,
                "path": "scripts/check_docs.py"}

    def _main(self, dirt_seq, code=0):
        """dirt_seq：每次调 `_py_state` 依次返回的值（跑前、跑后）。"""
        seq = list(dirt_seq)
        buf = io.StringIO()
        with mock.patch.object(rg.gm, "load", return_value=([self.DOC_GATE], [])), \
                mock.patch.object(rg, "run_one", lambda s, timeout=3600: (code, "末行")), \
                mock.patch.object(rg, "_py_state", side_effect=seq), \
                redirect_stdout(buf):
            rc = rg.main([])
        return rc, buf.getvalue()

    def test_residue_is_a_snapshot_diff(self):
        before = {"a.py": (1, 10), "b.py": (2, 20)}
        after = {"a.py": (1, 10), "b.py": (2, 21), "c.py": (3, 30)}
        self.assertEqual(rg.residue(before, after), ["b.py", "c.py"],
                         "改了大小、多了文件都要算；没动的不算")
        self.assertEqual(rg.residue(before, dict(before)), [])
        self.assertEqual(rg.residue(None, after), [], "一侧拿不到就不判——不装作核对过")

    def test_new_dirty_source_turns_green_into_red(self):
        """整批口径：闸自己绿了，但跑完源码变了 —— 不许记绿，且要点名文件。"""
        rc, out = self._main([{}, {"fde-diagnosis-agent/app/graph/cite_rule.py": (9, 9)}])
        self.assertEqual(rc, rg.EXIT_RED, "闸自己绿了，但仓库被改了——不许记绿")
        self.assertIn("源码被改动", out)
        self.assertIn("cite_rule.py", out)

    def test_mutating_gate_is_charged_per_gate(self):
        """声明了 `mutates` 的闸：前后各拍一张，改动算在它自己头上（点它的名字）。"""
        mut = dict(self.DOC_GATE, label="变异探针", mutates=True)
        buf = io.StringIO()
        with mock.patch.object(rg.gm, "load", return_value=([mut], [])), \
                mock.patch.object(rg, "run_one", lambda s, timeout=3600: (0, "过了")), \
                mock.patch.object(rg, "_py_state",
                                  side_effect=[{}, {}, {"fde-diagnosis-agent/app/x.py": (1, 1)},
                                               {"fde-diagnosis-agent/app/x.py": (1, 1)}]), \
                redirect_stdout(buf):
            rc = rg.main([])
        out = buf.getvalue()
        self.assertEqual(rc, rg.EXIT_RED)
        self.assertIn("红(残留)", out)
        self.assertIn("变异探针", out)
        self.assertIn("x.py", out)

    def test_already_dirty_file_is_not_charged_to_this_gate(self):
        dirty = {"fde-diagnosis-agent/eval/trials.py": (7, 7)}
        rc, out = self._main([dirty, dict(dirty)])
        self.assertEqual(rc, rg.EXIT_OK, "跑前就脏的文件不算这道闸的账")
        self.assertNotIn("源码被改动", out)

    def test_snapshot_unavailable_is_reported_not_silently_green(self):
        rc, out = self._main([None, None])
        self.assertEqual(rc, rg.EXIT_OK)
        self.assertIn("没核对工作区", out)

    def test_residue_moves_a_yellow_gate_into_red_once(self):
        warn = dict(self.DOC_GATE, label="待观察的新闸", severity="warn",
                    promotion="informing", mutates=True)
        buf = io.StringIO()
        with mock.patch.object(rg.gm, "load", return_value=([warn], [])), \
                mock.patch.object(rg, "run_one", lambda s, timeout=3600: (1, "红了")), \
                mock.patch.object(rg, "_py_state",
                                  side_effect=[{}, {}, {"x.py": (1, 1)}, {"x.py": (1, 1)}]), \
                redirect_stdout(buf):
            rc = rg.main([])
        out = buf.getvalue()
        self.assertEqual(rc, rg.EXIT_RED)
        self.assertIn("红 1 道", out)
        self.assertIn("黄 0", out, "一道闸只进一个桶，黄桶里不许还留着它")


if __name__ == "__main__":
    unittest.main()

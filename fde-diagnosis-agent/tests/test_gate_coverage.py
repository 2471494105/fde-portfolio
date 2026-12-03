#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""`check_gate_coverage.py` 的判据自证。

这三组断言分别守三件不同的事，别混：
1. **矩阵本身是全的** —— 少一节，就等于那一节从分母里消失，而且没人会发现。
2. **四桶分得开** —— 绿 / 红 / 未测成 / 本机跑不了，混桶就是把坏消息降级成没消息。
3. **同判只认已登记的差异** —— 否则这条闸要么永远红（差异是常态），要么永远绿（没人看）。
"""

from __future__ import annotations

import datetime as dt
import json
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts import check_gate_coverage as cgc  # noqa: E402


def _report(label: str, **verdicts) -> dict:
    return {"gate": "coverage", "env": {"label": label, "db": "fde_rag", "python": "3.13"},
            "generated_at": "2026-12-03T00:00:00",
            "sections": {k: {"verdict": v, "code": {"ok": 0, "red": 1, "unrun": 2}.get(v),
                             "why": ""} for k, v in verdicts.items()}}


class MatrixCompletenessTest(unittest.TestCase):
    """矩阵少登记一节 = 这一节从分母里消失，而且不会有任何报错。"""

    def setUp(self):
        self.matrix = cgc.load_matrix()

    def test_every_section_declares_its_environment(self):
        for gate, name, spec in cgc.sections_of(self.matrix):
            with self.subTest(section=f"{gate}.{name}"):
                self.assertIn("requires", spec, "没写 requires：不知道它跑在哪个库上")
                self.assertIsInstance(spec["requires"], list)
                self.assertIn(spec.get("evidence"), ("measured", "inferred"),
                              "evidence 只能是 measured 或 inferred：猜的必须自认是猜的")

    def test_section_names_match_the_aggregate_entry_points(self):
        """矩阵里的节名必须真的在聚合入口里存在，否则是登记了一节不存在的闸。"""
        import importlib
        for gate, body in self.matrix["gates"].items():
            mod = importlib.import_module(body["script"].replace("/", ".").removesuffix(".py"))
            # 两代门面：聚合入口用 RUNNERS 字典，批 A 的 check_docs 用 SECTIONS 元组。
            known = set(getattr(mod, "RUNNERS", {}) or {})
            # SECTIONS 有两种形状：聚合入口是节名字符串，check_docs 是 (名字, 函数)。
            known |= {(x[0] if isinstance(x, tuple) else x)
                      for x in (getattr(mod, "SECTIONS", ()) or ())}
            for name in body["sections"]:
                with self.subTest(gate=gate, section=name):
                    self.assertIn(name, known, f"{gate} 里没有这一节：{name}")

    def test_matrix_covers_what_ci_used_to_run_loose(self):
        """CI 里散装跑的四个薄壳，它们的节必须都在矩阵里 —— 接线不许把已有覆盖弄丢。"""
        keys = {f"{g}.{n}" for g, n, _ in cgc.sections_of(self.matrix)}
        for key in ("eval.graph_topology", "eval.axis_boundary", "eval.state_fields",
                    "eval.axis_completeness", "eval.dual_rulers", "eval.render_contract"):
            self.assertIn(key, keys)


class BucketTest(unittest.TestCase):
    """四桶分不开，就会把"跑不了"读成"绿"。"""

    def test_buckets_are_disjoint(self):
        rep = _report("local", **{"a.ok": "ok", "a.red": "red", "a.unrun": "unrun",
                                  "a.skip": "skipped", "a.design": "by_design",
                                  "a.obs": "observed", "a.empty": "observed_empty"})
        s = cgc.summarize(rep)
        self.assertEqual(s["ok"], ["a.ok"])
        self.assertEqual(s["red"], ["a.red"])
        self.assertEqual(s["unrun"], ["a.unrun"])
        self.assertEqual(s["skipped"], ["a.skip"])
        self.assertEqual(s["by_design"], ["a.design"])
        self.assertEqual(s["observed"], ["a.obs"])
        self.assertEqual(s["observed_empty"], ["a.empty"])
        every = [x for k in cgc.BUCKETS for x in s[k]]
        self.assertEqual(len(every), len(set(every)), "同一节出现在两个桶里")

    def test_unknown_verdict_lands_in_its_own_bucket(self):
        """没见过的结论不许丢、也不许折算成绿：丢一条就是把坏消息降级成没消息。"""
        rep = _report("local", **{"a.what": "code7"})
        s = cgc.summarize(rep)
        self.assertEqual(s.get("code7"), ["a.what"])
        self.assertEqual(s["ok"], [])

    def test_unknown_code_is_not_silently_green(self):
        self.assertEqual(cgc.verdict(0), "ok")
        self.assertEqual(cgc.verdict(7), "code7", "没见过的退出码不许折算成绿")


class ParityTest(unittest.TestCase):
    """同判不是"要求两套环境一样"，是"差异必须有人认领"。"""

    def test_identical_reports_have_no_diff(self):
        a = _report("local", **{"x.y": "ok"})
        b = _report("ci", **{"x.y": "ok"})
        d = cgc.compare_reports(a, b, {"entries": []})
        self.assertEqual(d["unregistered"], [])
        self.assertEqual(d["same"], ["x.y"])

    def test_unregistered_diff_is_red(self):
        a = _report("local", **{"x.y": "red"})
        b = _report("ci", **{"x.y": "ok"})
        d = cgc.compare_reports(a, b, {"entries": []})
        self.assertEqual([e["section"] for e in d["unregistered"]], ["x.y"])

    def test_registered_diff_passes_until_it_expires(self):
        reg = {"entries": [{"section": "x.y", "verdicts": {"local": "red", "ci": "ok"},
                            "reason": "本地库有 302 行历史验收数据", "expires": "2027-01-03"}]}
        a, b = _report("local", **{"x.y": "red"}), _report("ci", **{"x.y": "ok"})
        self.assertEqual(cgc.compare_reports(a, b, reg)["unregistered"], [])
        later = dt.date(2027, 1, 4)
        d = cgc.compare_reports(a, b, reg, today=later)
        self.assertEqual([e["section"] for e in d["unregistered"]], ["x.y"],
                         "登记到期后必须重新露出来，否则它就是永久豁免")

    def test_one_sided_section_is_never_a_match(self):
        a = _report("local", **{"x.y": "ok", "x.z": "ok"})
        b = _report("ci", **{"x.y": "ok"})
        d = cgc.compare_reports(a, b, {"entries": []})
        self.assertEqual([e["section"] for e in d["unregistered"]], ["x.z"],
                         "一侧根本没跑这一节，不许被算成一致")

    def test_skipped_sections_do_not_participate(self):
        a = _report("local", **{"x.y": "ok"})
        b = _report("ci", **{"x.y": "skipped"})
        d = cgc.compare_reports(a, b, {"entries": []})
        self.assertEqual(d["unregistered"], [])
        self.assertEqual(d["skipped"], ["x.y"])


class ObserverTest(unittest.TestCase):
    """观测员判的是「客户数据里有哪些问题」，不是「我们自己的系统对不对」。

    它红了才对。所以这一组守的是三件反面的事：
    1. 观测到问题，不许记成红（否则永远有人想把客户数据"修绿"）；
    2. 没观测到问题，不许记成绿（否则观测器瞎了没人知道）；
    3. 配置读不到/写坏了，不许当放行（读不到证据只能更严）。
    """

    def setUp(self):
        self.obs = {"requires": [], "kind": "observer",
                    "observer": {"expect": "red", "consumer": "x", "why": "w"}}

    def test_red_means_the_observer_is_working(self):
        v, why = cgc.observe_verdict("red", self.obs)
        self.assertEqual(v, "observed")
        self.assertEqual(why, "")

    def test_seeing_nothing_is_red_not_green(self):
        v, why = cgc.observe_verdict("ok", self.obs)
        self.assertEqual(v, "observed_empty")
        self.assertTrue(why, "空观测必须给一句为什么，否则没人知道去查谁")

    def test_unrun_and_refused_are_not_excused_by_being_an_observer(self):
        """观测器跑挂、拒判，不是"观测到了什么"——不许借观测员的名义放行。"""
        for raw in ("unrun", "refused", "skipped", "by_design", "code7"):
            with self.subTest(raw=raw):
                self.assertEqual(cgc.observe_verdict(raw, self.obs)[0], raw)

    def test_missing_or_bogus_expect_falls_back_to_strict(self):
        for spec in ({"requires": [], "kind": "observer"},
                     {"requires": [], "kind": "observer", "observer": {}},
                     {"requires": [], "kind": "observer", "observer": {"expect": "any"}},
                     {"requires": [], "kind": "observer", "observer": {"expect": "green"}}):
            with self.subTest(spec=spec):
                self.assertEqual(cgc.observe_verdict("red", spec)[0], "observer-invalid",
                                 "读不到的配置只能是更严，不能是更松")

    def test_guard_is_not_an_observer(self):
        self.assertFalse(cgc.is_observer({"requires": []}))
        self.assertTrue(cgc.is_observer(self.obs))

    def test_build_report_converts_only_observers_and_keeps_raw(self):
        matrix = {"gates": {"g": {"script": "scripts/x.py", "sections": {
            "obs": self.obs,
            "guard": {"requires": []},
        }}}}
        from unittest.mock import patch
        with patch.object(cgc, "run_section", return_value=1):
            rep = cgc.build_report(matrix, None, False)
        self.assertEqual(rep["sections"]["g.obs"]["verdict"], "observed")
        self.assertEqual(rep["sections"]["g.obs"]["raw_verdict"], "red",
                         "raw_verdict 要留着，--parity 比的是原结论")
        self.assertEqual(rep["sections"]["g.guard"]["verdict"], "red")
        self.assertNotIn("raw_verdict", rep["sections"]["g.guard"])

    def test_main_is_red_when_an_observer_sees_nothing(self):
        matrix = {"gates": {"g": {"script": "scripts/x.py", "sections": {"obs": self.obs}}}}
        from unittest.mock import patch
        with patch.object(cgc, "load_matrix", return_value=matrix), \
                patch.object(cgc, "run_section", return_value=0):
            self.assertEqual(cgc.main([]), 1, "空观测必须让整轮红")

    def test_main_is_green_when_an_observer_sees_the_problem(self):
        matrix = {"gates": {"g": {"script": "scripts/x.py", "sections": {"obs": self.obs}}}}
        from unittest.mock import patch
        with patch.object(cgc, "load_matrix", return_value=matrix), \
                patch.object(cgc, "run_section", return_value=1):
            self.assertEqual(cgc.main([]), 0)

    def test_parity_compares_the_raw_verdict(self):
        """两侧都观测到同一个问题，不该因为记分方式不同被报成差异。"""
        a = _report("local", **{"x.y": "observed"})
        b = _report("ci", **{"x.y": "observed"})
        a["sections"]["x.y"]["raw_verdict"] = "red"
        b["sections"]["x.y"]["raw_verdict"] = "red"
        d = cgc.compare_reports(a, b, {"entries": []})
        self.assertEqual(d["same"], ["x.y"])
        self.assertEqual(d["unregistered"], [])

        # 反向：一侧真绿、一侧真红，仍然要露出来。
        b["sections"]["x.y"]["raw_verdict"] = "ok"
        d = cgc.compare_reports(a, b, {"entries": []})
        self.assertEqual([e["section"] for e in d["unregistered"]], ["x.y"])

    def test_shipped_matrix_marks_observers_with_a_reason(self):
        """矩阵里每一条 observer 都要写清 expect 与 why：没有理由的豁免就是豁免。"""
        matrix = cgc.load_matrix()
        seen = 0
        for gate, name, spec in cgc.sections_of(matrix):
            if not cgc.is_observer(spec):
                continue
            seen += 1
            with self.subTest(section=f"{gate}.{name}"):
                self.assertEqual(spec["observer"].get("expect"), "red")
                self.assertTrue(str(spec["observer"].get("why") or "").strip())
                self.assertIn("consumer", spec["observer"],
                              "要写清这条红最终由谁消费；没人接就写 null，那是待做项不是通过")
        self.assertEqual(seen, 3, "观测员是三条：ref_integrity / defect_fields / alarm_ack")


class RegistryFileTest(unittest.TestCase):
    def test_registry_is_valid_json_with_expiry(self):
        data = json.loads(cgc.REGISTRY.read_text(encoding="utf-8"))
        for e in data.get("entries", []):
            for field in ("section", "verdicts", "reason", "expires"):
                self.assertIn(field, e, f"登记缺 {field}：没有到期日的认领就是豁免")
            dt.date.fromisoformat(e["expires"])


if __name__ == "__main__":
    unittest.main()

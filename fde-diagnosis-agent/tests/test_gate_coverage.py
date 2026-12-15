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
import tempfile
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
        # 登记的形状与 `eval/observer_expect.json` 一致：ids + consumer + due。
        # consumer 是"谁接这条红"，due 是"接到哪天"——两个字段缺一个，下面那些
        # 「红了但不是观察」的分支就无从判起。
        self.entry = {"ids": ["4"],
                      "consumer": "app/ds/issues.py#演示出口",
                      "due": "2099-12-31"}

    def test_red_means_the_observer_is_working(self):
        v, why = cgc.observe_verdict("red", self.obs, self.entry, ["4"])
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
                self.assertEqual(cgc.observe_verdict("red", spec, self.entry, ["4"])[0],
                                 "observer-invalid",
                                 "读不到的配置只能是更严，不能是更松")

    def test_a_new_unregistered_red_is_not_observed(self):
        """红了一条不在登记里的：这是新工单，不许混进 observed 当成"观测器还在工作"。"""
        v, why = cgc.observe_verdict("red", self.obs, self.entry, ["4", "77"])
        self.assertEqual(v, "observer-invalid")
        self.assertIn("多出来 1 条", why)
        self.assertIn("77", why)

    def test_a_registered_red_that_disappeared_is_not_observed(self):
        """登记了却没红：要么客户修好了，要么观测器不判了。两种都得人看一眼。"""
        v, why = cgc.observe_verdict("red", self.obs, self.entry, [])
        self.assertEqual(v, "observer-invalid")
        self.assertIn("少掉 1 条", why)

    def test_red_without_ids_is_not_evidence(self):
        """红了但说不出是哪几条 —— 拿不到证据，按没证据判严，不许按 observed 放行。"""
        v, why = cgc.observe_verdict("red", self.obs, self.entry, None)
        self.assertEqual(v, "observer-invalid")
        self.assertTrue(why)

    def test_red_without_a_registered_identity_is_not_observed(self):
        """没登记身份 = 只知道红了，不知道红的是不是同一批。"""
        v, why = cgc.observe_verdict("red", self.obs, None, ["4"])
        self.assertEqual(v, "observer-invalid")
        self.assertIn("没有身份登记", why)

    def test_only_count_matching_would_pass_a_swapped_set(self):
        """反证「只比个数」为什么不够：个数一样、成员换掉，按个数会判绿。"""
        v, why = cgc.observe_verdict("red", self.obs, {"ids": ["4"]}, ["77"])
        self.assertEqual(v, "observer-invalid")
        self.assertIn("多出来 1 条", why)
        self.assertIn("少掉 1 条", why)

    def test_a_red_nobody_owns_is_its_own_bucket(self):
        """红对了、条目对上了，但 consumer 是 null：它叫无主红，不叫"观察到了"。

        混进 observed 的后果是页面上「观察 N」看不出哪几条根本没人接
        （2026-12-12 实况：6 条观测员里 3 条 consumer 是 null）。
        """
        entry = {"ids": ["4"], "consumer": None, "due": "2099-12-31"}
        v, why = cgc.observe_verdict("red", self.obs, entry, ["4"])
        self.assertEqual(v, "orphan")
        self.assertIn("2099-12-31", why, "无主红必须把到期日说出来，否则没人知道什么时候该催")

    def test_an_expired_claim_goes_back_to_red(self):
        """到期不是"继续无主"：到期就是提醒必须重新认领，否则这条豁免等于永久。"""
        entry = {"ids": ["4"], "consumer": None, "due": "2020-01-01"}
        v, why = cgc.observe_verdict("red", self.obs, entry, ["4"],
                                     today=dt.date(2026, 12, 12))
        self.assertEqual(v, "observer-invalid")
        self.assertIn("已到期", why)

    def test_an_unowned_red_without_a_due_date_is_not_a_state(self):
        entry = {"ids": ["4"], "consumer": None}
        v, why = cgc.observe_verdict("red", self.obs, entry, ["4"])
        self.assertEqual(v, "observer-invalid")
        self.assertIn("没有到期日", why)

    def test_a_broken_due_date_is_not_read_as_no_deadline(self):
        """读不懂的到期日按写坏了判，不许当成"还没到期"。"""
        entry = {"ids": ["4"], "consumer": None, "due": "2027/03/31"}
        v, why = cgc.observe_verdict("red", self.obs, entry, ["4"])
        self.assertEqual(v, "observer-invalid")
        self.assertIn("ISO", why)

    def test_orphan_is_printed_but_does_not_turn_the_round_red(self):
        """无主红不是"判据出事"，所以不改退出码；但它必须出现在那一行计数里。"""
        entry = {"ids": ["4"], "consumer": None, "due": "2099-12-31"}
        matrix = {"gates": {"g": {"script": "scripts/x.py", "sections": {"obs": self.obs}}}}
        from unittest.mock import patch
        with patch.object(cgc, "load_matrix", return_value=matrix), \
                patch.object(cgc, "load_expect", return_value={"obs": entry}), \
                patch.object(cgc, "run_section", return_value=(1, {"red_ids": ["4"]})):
            rep = cgc.build_report(matrix, None, False)
            self.assertEqual(cgc.main([]), 0)
        self.assertEqual(rep["sections"]["g.obs"]["verdict"], "orphan")
        self.assertIn("无主 1 节", cgc.render(rep))
        self.assertIn("无主 1", cgc.render_summary(rep))

    def test_matrix_consumer_matches_the_identity_registry(self):
        """consumer 写在两处（矩阵的 observer 块、身份登记的条目），必须一致。

        两处都写是为了两件事能分开查：矩阵回答"这节是不是观测员"，
        登记回答"这条红谁接、接到哪天"。写岔了就有两把尺子——所以这里对账。
        """
        matrix = cgc.load_matrix()
        exp = cgc.load_expect()
        for gate, name, spec in cgc.sections_of(matrix):
            if not cgc.is_observer(spec):
                continue
            with self.subTest(section=f"{gate}.{name}"):
                self.assertEqual(spec["observer"].get("consumer"), exp[name].get("consumer"),
                                 "矩阵与身份登记对同一条红的承接人说法不一致")

    def test_guard_is_not_an_observer(self):
        self.assertFalse(cgc.is_observer({"requires": []}))
        self.assertTrue(cgc.is_observer(self.obs))

    def test_build_report_converts_only_observers_and_keeps_raw(self):
        matrix = {"gates": {"g": {"script": "scripts/x.py", "sections": {
            "obs": self.obs,
            "guard": {"requires": []},
        }}}}
        from unittest.mock import patch
        with patch.object(cgc, "load_expect", return_value={"obs": self.entry}), \
                patch.object(cgc, "run_section", return_value=(1, {"red_ids": ["4"]})):
            rep = cgc.build_report(matrix, None, False)
        self.assertEqual(rep["sections"]["g.obs"]["verdict"], "observed")
        self.assertEqual(rep["sections"]["g.obs"]["raw_verdict"], "red",
                         "raw_verdict 要留着，--parity 比的是原结论")
        self.assertEqual(rep["sections"]["g.guard"]["verdict"], "red")
        self.assertNotIn("raw_verdict", rep["sections"]["g.guard"])

    def test_observer_section_is_run_with_json(self):
        """观测员节必须多带 --json：只要退出码就分不清"老脏行还在"和"又多了新的"。"""
        matrix = {"gates": {"g": {"script": "scripts/x.py", "sections": {"obs": self.obs}}}}
        from unittest.mock import patch
        with patch.object(cgc, "load_expect", return_value={"obs": self.entry}), \
                patch.object(cgc, "run_section", return_value=(1, {"red_ids": ["4"]})) as rs:
            cgc.build_report(matrix, None, False)
        self.assertTrue(rs.call_args.kwargs.get("want_json"),
                        "观测员节没带 --json，身份比对比的是空")

    def test_main_is_red_when_an_observer_sees_nothing(self):
        matrix = {"gates": {"g": {"script": "scripts/x.py", "sections": {"obs": self.obs}}}}
        from unittest.mock import patch
        with patch.object(cgc, "load_matrix", return_value=matrix), \
                patch.object(cgc, "load_expect", return_value={"obs": self.entry}), \
                patch.object(cgc, "run_section", return_value=(0, {"red_ids": []})):
            self.assertEqual(cgc.main([]), 1, "空观测必须让整轮红")

    def test_main_is_green_when_an_observer_sees_the_registered_problem(self):
        matrix = {"gates": {"g": {"script": "scripts/x.py", "sections": {"obs": self.obs}}}}
        from unittest.mock import patch
        with patch.object(cgc, "load_matrix", return_value=matrix), \
                patch.object(cgc, "load_expect", return_value={"obs": self.entry}), \
                patch.object(cgc, "run_section", return_value=(1, {"red_ids": ["4"]})):
            self.assertEqual(cgc.main([]), 0)

    def test_main_is_red_when_a_drifted_red_appears(self):
        """多红了一条没登记的：整轮必须红，不能因为"反正它本来就该红"就放过去。"""
        matrix = {"gates": {"g": {"script": "scripts/x.py", "sections": {"obs": self.obs}}}}
        from unittest.mock import patch
        with patch.object(cgc, "load_matrix", return_value=matrix), \
                patch.object(cgc, "load_expect", return_value={"obs": self.entry}), \
                patch.object(cgc, "run_section", return_value=(1, {"red_ids": ["4", "77"]})):
            self.assertEqual(cgc.main([]), 1)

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
        self.assertEqual(seen, 6,
                         "观测员是六条：ref_integrity / defect_fields / alarm_ack / "
                         "station_contract / device_station / time_alignment")


class RegisteredTest(unittest.TestCase):
    """登记型：红是已知外部事实、本仓库修不了，所以不判——但必须写清为什么、谁认的、哪天复查。

    这一组守三件反面的事：
    1. 登记型不许悄悄记成 `observed`（那会把"没人接也不需要接"混回"有人接"）；
    2. 登记型不许豁免身份比对（多出来一条仍是新工单，照样红）；
    3. 登记写坏了 / 复查日过了 / 与 consumer·due 并存，按 observer-invalid 判红，
       不许"差不多也算登记"——读不懂的豁免只能是更严。
    """

    def setUp(self):
        self.obs = {"requires": [], "kind": "observer",
                    "observer": {"expect": "red", "consumer": None, "why": "w"}}
        self.entry = {"ids": ["4"], "consumer": None,
                      "registered": {"why": "客户侧分五批造样本留下的时间错位，本仓库修不了",
                                     "owner": "本仓库·数据面",
                                     "review_by": "2099-12-31"}}

    def test_a_registered_red_is_neither_observed_nor_orphan(self):
        v, why = cgc.observe_verdict("red", self.obs, self.entry, ["4"])
        self.assertEqual(v, "registered")
        for bit in ("时间错位", "本仓库·数据面", "2099-12-31"):
            self.assertIn(bit, why, "登记型的结论必须把『为什么不判 / 谁认的 / 哪天复查』一起说出来")

    def test_a_registered_red_that_turned_green_is_stale_not_empty(self):
        """外部事实变绿了不是"观测器瞎了"，是一份过期的登记——单列一档，指向要做的动作。"""
        v, why = cgc.observe_verdict("ok", self.obs, self.entry)
        self.assertEqual(v, "registered_stale")
        self.assertIn("撤", why)

    def test_a_registered_section_still_pins_the_ids(self):
        """登记型只免"谁接"，不免"红的是哪几条"：多出来一条照样是新工单。"""
        v, why = cgc.observe_verdict("red", self.obs, self.entry, ["4", "77"])
        self.assertEqual(v, "observer-invalid")
        self.assertIn("多出来 1 条", why)

    def test_a_registration_missing_its_reason_is_not_a_registration(self):
        for field in cgc.REGISTERED_FIELDS:
            with self.subTest(missing=field):
                entry = {"ids": ["4"], "consumer": None,
                         "registered": {"why": "w", "owner": "o", "review_by": "2099-12-31"}}
                entry["registered"][field] = ""
                self.assertEqual(cgc.observe_verdict("red", self.obs, entry, ["4"])[0],
                                 "observer-invalid", f"缺 {field} 的登记不许放行")

    def test_an_expired_review_date_goes_back_to_red(self):
        """复查日过期 = 这条"不判"必须重新签字；不许用登记型续命。"""
        self.entry["registered"]["review_by"] = "2020-01-01"
        v, why = cgc.observe_verdict("red", self.obs, self.entry, ["4"],
                                     today=dt.date(2026, 12, 12))
        self.assertEqual(v, "observer-invalid")
        self.assertIn("复查", why)

    def test_a_broken_review_date_is_not_read_as_no_deadline(self):
        self.entry["registered"]["review_by"] = "2027/03/31"
        self.assertEqual(cgc.observe_verdict("red", self.obs, self.entry, ["4"])[0],
                         "observer-invalid")

    def test_registered_with_a_consumer_is_two_claims(self):
        self.entry["consumer"] = "app/ds/issues.py#x"
        v, why = cgc.observe_verdict("red", self.obs, self.entry, ["4"])
        self.assertEqual(v, "observer-invalid")
        self.assertIn("一套说法", why)

    def test_registered_with_a_due_is_two_clocks(self):
        self.entry["due"] = "2027-03-31"
        v, why = cgc.observe_verdict("red", self.obs, self.entry, ["4"])
        self.assertEqual(v, "observer-invalid")
        self.assertIn("两个", why)

    def test_registered_is_printed_but_does_not_turn_the_round_red(self):
        """登记型不是判据出事，所以不改退出码；但汇总行与 markdown 头都要有它这一格。"""
        matrix = {"gates": {"g": {"script": "scripts/x.py", "sections": {"obs": self.obs}}}}
        from unittest.mock import patch
        with patch.object(cgc, "load_matrix", return_value=matrix), \
                patch.object(cgc, "load_expect", return_value={"obs": self.entry}), \
                patch.object(cgc, "run_section", return_value=(1, {"red_ids": ["4"]})):
            rep = cgc.build_report(matrix, None, False)
            self.assertEqual(cgc.main([]), 0)
        self.assertEqual(rep["sections"]["g.obs"]["verdict"], "registered")
        self.assertIn("登记 1 节", cgc.render(rep))
        self.assertIn("登记 1", cgc.render_summary(rep))

    def test_a_stale_registration_is_shown_and_still_green(self):
        matrix = {"gates": {"g": {"script": "scripts/x.py", "sections": {"obs": self.obs}}}}
        from unittest.mock import patch
        with patch.object(cgc, "load_matrix", return_value=matrix), \
                patch.object(cgc, "load_expect", return_value={"obs": self.entry}), \
                patch.object(cgc, "run_section", return_value=(0, {"red_ids": []})):
            rep = cgc.build_report(matrix, None, False)
            self.assertEqual(cgc.main([]), 0)
        self.assertEqual(rep["sections"]["g.obs"]["verdict"], "registered_stale")
        self.assertIn("登记空 1 节", cgc.render(rep))
        self.assertIn("登记空 1", cgc.render_summary(rep))

    def test_shipped_time_alignment_is_the_downgraded_one(self):
        """实况一条：`time_alignment` 2026-12-12 降级成登记型，`due` 必须一起撤掉。"""
        matrix = cgc.load_matrix()
        exp = cgc.load_expect()
        self.assertTrue(cgc.is_registered(exp["time_alignment"]))
        self.assertNotIn("due", exp["time_alignment"])
        spec = next(s for _, n, s in cgc.sections_of(matrix) if n == "time_alignment")
        self.assertIsNone(spec["observer"]["consumer"])
        self.assertTrue(cgc.is_observer(spec), "降级只是换桶，矩阵里它照样是观测员节")


class ObserverIdentityTest(unittest.TestCase):
    """观测员的身份账本：`eval/observer_expect.json` 与两处读法。"""

    def test_legacy_ids_key_is_read(self):
        """`ref_integrity` 把编号写在 `ids` 里，`red_ids` 是 2026-12-03 补的别名。"""
        self.assertEqual(cgc.red_ids_of({"ids": "defect_equip#9001"}),
                         ["defect_equip#9001"])
        self.assertEqual(cgc.red_ids_of({"ids": ["b", "a"]}), ["a", "b"])

    def test_no_payload_or_no_ids_means_no_evidence(self):
        for payload in (None, {}, {"status": "fail"}, "not a dict"):
            with self.subTest(payload=payload):
                self.assertIsNone(cgc.red_ids_of(payload))

    def test_ids_sort_naturally_not_lexically(self):
        self.assertEqual(cgc.red_ids_of({"red_ids": ["alarm:102", "alarm:12"]}),
                         ["alarm:12", "alarm:102"])

    def test_shipped_expect_covers_every_observer(self):
        """矩阵里每个观测员都得在登记里有一份身份；缺一个，它就永远只能记 invalid。"""
        matrix = cgc.load_matrix()
        exp = cgc.load_expect()
        names = [n for _, n, s in cgc.sections_of(matrix) if cgc.is_observer(s)]
        self.assertEqual(sorted(names), sorted(exp), "登记与矩阵里的观测员不是同一批")
        for n in names:
            with self.subTest(section=n):
                e = exp[n]
                self.assertTrue(e.get("ids"), f"{n} 没有编号：等于没有身份")
                for field in ("why", "consumer", "note"):
                    self.assertIn(field, e, f"{n} 缺 {field}")
                self.assertTrue(str(e["why"]).strip())
                if cgc.is_registered(e):
                    # 登记型要的是复查日，不是认领人：两套期限并存就是两把尺子。
                    self.assertNotIn("due", e, f"{n} 已降级成登记型，却还写着 due")
                    for field in cgc.REGISTERED_FIELDS:
                        self.assertTrue(str(e["registered"].get(field) or "").strip(),
                                        f"{n} 登记型缺 {field}")
                    dt.date.fromisoformat(e["registered"]["review_by"])
                else:
                    self.assertIn("due", e, f"{n} 既不是登记型，就必须写认领到期日")
                    dt.date.fromisoformat(e["due"])

    def test_shipped_expect_has_no_duplicate_ids(self):
        for n, e in cgc.load_expect().items():
            with self.subTest(section=n):
                self.assertEqual(len(e["ids"]), len(set(e["ids"])), f"{n} 有重复编号")

    def test_broken_expect_file_degrades_to_empty_not_to_loose(self):
        """登记文件坏了 → 空登记 → 每节都缺证据 → 全红。不能"读不到就不比"。"""
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "broken.json"
            p.write_text("{ not json", encoding="utf-8")
            self.assertEqual(cgc.load_expect(p), {})


class RegistryFileTest(unittest.TestCase):
    def _data(self):
        return json.loads(cgc.REGISTRY.read_text(encoding="utf-8"))

    def test_registry_is_valid_json_with_expiry(self):
        for e in self._data().get("entries", []):
            for field in ("section", "verdicts", "reason", "expires"):
                self.assertIn(field, e, f"登记缺 {field}：没有到期日的认领就是豁免")
            dt.date.fromisoformat(e["expires"])

    def test_empty_entries_must_carry_the_evidence_of_a_real_compare(self):
        """空表只有在「真跑过一次对照、且没人认领的差异是 0」时才合法。

        没有 `_last_compare`，空表和「从没对照过」长得一模一样——这是这张表
        最容易退化成装饰的地方，也是残余 #8 的全部内容。
        """
        data = self._data()
        if data.get("entries"):
            return
        last = data.get("_last_compare")
        self.assertIsInstance(last, dict, "entries 为空时必须带 _last_compare")
        for field in ("at", "ci_run", "same", "registered", "unregistered",
                      "one_side_skipped", "verdict", "how", "why"):
            self.assertIn(field, last, f"_last_compare 缺 {field}")
        self.assertEqual(last["unregistered"], 0,
                         "有人认领的差异不是 0 就不许留空表——那说明差异没登记")

    def test_last_compare_adds_up_to_the_shipped_sections(self):
        """它自称的那次对照，必须和矩阵里的节数对得上，且登记的条数字符实。"""
        data = self._data()
        last = data.get("_last_compare")
        if not last:
            return
        total = sum(1 for _ in cgc.sections_of(cgc.load_matrix()))
        later = len(last.get("added_after_compare") or [])
        self.assertEqual(last["same"] + last["one_side_skipped"] + last["registered"] + later,
                         total,
                         f"一致 {last['same']} + 一侧跑不了 {last['one_side_skipped']} + "
                         f"已登记 {last['registered']} + 对照之后新增 {later} 应等于 {total} 节")
        self.assertEqual(last["registered"], len(data.get("entries") or []),
                         "自报的已登记条数要和 entries 对得上")
        at = dt.date.fromisoformat(last["at"])
        self.assertLessEqual(at, dt.date.today(), "_last_compare 的日期不能写到未来")


class RecordingSectionsTest(unittest.TestCase):
    """分桶不许替人「跑过」：`--no-record` 的名单必须与 check_schema 源码对得上。

    名单多一个 → 那一节收到不认识的参数，退 2，分桶把它记成「没测成」，
    而真相是分桶自己把它弄坏了。
    名单少一个 → 那一节的跑动写进 `gov_check_run`，看起来像有人真的逐节跑过。
    两种漂移都不报错，所以必须在这里对账。
    """

    @staticmethod
    def _schema_recording_sections() -> set[str]:
        """从源码里读「既调 runlog.record、又认 --no-record」的节。

        用 AST 不用正则：`--no-record` 在 check_schema.py 的 docstring 里出现很多次
        （用法示例），按文本搜会把没实现开关的节也算进来。
        """
        import ast

        src = (ROOT / "scripts" / "check_schema.py").read_text(encoding="utf-8")
        tree = ast.parse(src)
        runners: dict[str, str] = {}
        for node in ast.walk(tree):
            if isinstance(node, ast.Assign) and any(
                    getattr(t, "id", "") == "RUNNERS" for t in node.targets):
                for k, v in zip(node.value.keys, node.value.values):
                    runners[k.value] = v.id              # type: ignore[union-attr]
        funcs = {n.name: n for n in tree.body if isinstance(n, ast.FunctionDef)}
        hit = set()
        for section, fn_name in runners.items():
            fn = funcs.get(fn_name)
            if fn is None:
                continue
            body = ast.get_source_segment(src, fn) or ""
            consts = {s.value for s in ast.walk(fn)
                      if isinstance(s, ast.Constant) and isinstance(s.value, str)}
            if "--no-record" in consts and "runlog.record" in body:
                hit.add(section)
        return hit

    def test_registry_equals_source(self):
        self.assertEqual(cgc.RECORDING_SECTIONS, self._schema_recording_sections(),
                         "RECORDING_SECTIONS 与 check_schema.py 里写台账的节不一致")

    def test_every_listed_section_is_in_the_matrix(self):
        """名单里的节必须在矩阵里有对应条目，否则这条规则只是纸上的一句话。"""
        in_matrix = {name for _g, name, _s in cgc.sections_of(cgc.load_matrix())}
        self.assertLessEqual(cgc.RECORDING_SECTIONS, in_matrix,
                             "名单里有矩阵没登记的节：那条规则永远不会被执行")

    def test_unknown_parameter_really_turns_a_green_section_into_unrun(self):
        """反向确认「多传一个会炸」是真事，不是注释里的修辞。

        拿 `device_projection` 做样本：不传参数它是绿的（0），传了它退 2。
        两跑对照才说明差异来自这个参数——只跑一次看到 2，分不清是参数炸的
        还是这一节本来就坏。整个名单的正确性都建立在「多传一个会把它弄坏」上，
        这条假设没人验过就等于没有理由。

        前提：这一节得先绿。它要中间层 `stg.devices`（矩阵里登记 stg:devices），
        没建的机器上它按设计退 3（明确拒判）。那种环境里这条对照不成立，跳过并
        写明缺什么——带夹具的 postgres 作业（2026-12-05 起建库含中间层）会真的
        跑到它，而那一条作业反过来要求 skip 数为 0，所以这里不会变成长期黑洞；
        两条不建库的 unittest 作业会跳过它，跳过在那里不算红，但也确实没看守。
        """
        import subprocess

        def run(*extra: str) -> int:
            return subprocess.run(
                [sys.executable, "-X", "utf8", str(ROOT / "scripts" / "check_schema.py"),
                 "--only", "device_projection", *extra],
                cwd=str(ROOT), capture_output=True, text=True,
                encoding="utf-8", errors="replace", timeout=180).returncode

        rc = run()
        if rc != 0:
            self.skipTest(f"本环境 device_projection 退出码 {rc}：对照的控制组要先绿，"
                          "缺 stg.devices（矩阵里登记为 stg:devices）时这条不成立")
        self.assertEqual(run("--no-record"), 2,
                         "它竟然认了 --no-record？那 RECORDING_SECTIONS 该更新")


if __name__ == "__main__":
    unittest.main()

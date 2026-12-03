# -*- coding: utf-8 -*-
"""判据闸的接线：两套夹具都得在"跑全量之前"被真的跑到。

存在的理由：2026-11-30 给 H2 加了反向断言、也写了 8 条夹具，但
`_fixture_preflight()` 只接了 check_criteria。于是"答反了也能过"这种退化
在跑之前不会被任何东西拦住——闸装好了，线没拉。

这组用例只测接线与"该红会红"，不跑模型、不连库。
"""

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from eval import check_criteria, check_verdict  # noqa: E402
from eval import run_eval  # noqa: E402


def _fixture_with(case_id, mutate):
    """把真实夹具复制一份、按 case_id 改一条期望值，写到临时文件。"""
    data = json.loads(check_verdict.FIXTURE.read_text(encoding="utf-8"))
    for c in data["cases"]:
        if c["id"] == case_id:
            mutate(c["expect"])
            break
    else:
        raise AssertionError(f"夹具里没有 {case_id}")
    fd = tempfile.NamedTemporaryFile("w", suffix=".json", delete=False,
                                     encoding="utf-8")
    json.dump(data, fd, ensure_ascii=False)
    fd.close()
    return Path(fd.name)


class VerdictFixtureTest(unittest.TestCase):
    # 元检查（不是夹具，但每条都要在明细里占一行）：空关键词自检、夹具来源 real ≥2、
    # 快照与判据同代（grader_hash）、分支覆盖 + 每用例正例。加第五条时改这里，
    # 别只把数字往上抬——数字对不上是提醒，提醒本身不该靠记性。
    META = {"<self-check>", "<fixture-source>", "<grader-hash>", "<coverage>"}

    def test_all_pass(self):
        details, total = check_verdict.run()
        n = len(json.loads(check_verdict.FIXTURE.read_text(encoding="utf-8"))["cases"])
        self.assertEqual(total, n + len(self.META), f"{n} 条夹具 + {len(self.META)} 条元检查")
        self.assertEqual({d["id"] for d in details if d["id"].startswith("<")}, self.META)
        self.assertEqual([d["id"] for d in details if d["fails"]], [])

    def test_expectation_drift_is_caught(self):
        """把一条期望值改掉，run() 必须报它红——否则闸是哑的。"""
        tmp = _fixture_with("H2-rev-good", lambda e: e.update(reversed=["编造的反向短语"]))
        try:
            details, _ = check_verdict.run(tmp)
            bad = [d["id"] for d in details if d["fails"]]
            self.assertIn("H2-rev-good", bad)
        finally:
            tmp.unlink(missing_ok=True)

    def test_reversed_drift_alone_is_caught(self):
        """kw_rate 没变、只有 reversed 变了，也必须红。

        这正是"答反了也能过"的形状：关键词全中，方向反了。只比通过率的闸看不见。
        """
        tmp = _fixture_with("H2-rev-no-dust", lambda e: e.update(reversed=[]))
        try:
            details, _ = check_verdict.run(tmp)
            bad = [d["id"] for d in details if d["fails"]]
            self.assertIn("H2-rev-no-dust", bad)
        finally:
            tmp.unlink(missing_ok=True)

    def _mutated(self, fn):
        data = json.loads(check_verdict.FIXTURE.read_text(encoding="utf-8"))
        fn(data)
        fd = tempfile.NamedTemporaryFile("w", suffix=".json", delete=False, encoding="utf-8")
        json.dump(data, fd, ensure_ascii=False)
        fd.close()
        return Path(fd.name)

    def test_missing_branch_witness_is_caught(self):
        """删掉 I3 的夹具 → `kw:none` 分支没人证，覆盖闸必须红。

        覆盖闸自己也得被验：没有这条，`BRANCHES` 里少一个分支永远不会有人发现。
        """
        tmp = self._mutated(lambda d: d.update(
            cases=[c for c in d["cases"] if c["case_id"] != "I3"]))
        try:
            details, _ = check_verdict.run(tmp)
            cov = next(d for d in details if d["id"] == "<coverage>")
            self.assertTrue(any("kw:none" in f for f in cov["fails"]), cov["fails"])
        finally:
            tmp.unlink(missing_ok=True)

    def test_stale_grader_hash_is_caught(self):
        """快照头指纹与当前尺子不同代必须红：旧尺子的期望值不能验新尺子。"""
        tmp = self._mutated(lambda d: d.update(grader_hash="deadbeef"))
        try:
            details, _ = check_verdict.run(tmp)
            hh = next(d for d in details if d["id"] == "<grader-hash>")
            self.assertTrue(hh["fails"])
        finally:
            tmp.unlink(missing_ok=True)

    def test_case_without_positive_is_caught(self):
        """有 final_keywords 的用例没有正例 → 判据误杀时没人报警。"""
        def drop_positive(d):
            for c in d["cases"]:
                if c["id"] == "W4-pos":
                    c["expect"]["kw_rate"] = 0.5
                    return
        tmp = self._mutated(drop_positive)
        try:
            details, _ = check_verdict.run(tmp)
            cov = next(d for d in details if d["id"] == "<coverage>")
            self.assertTrue(any("W4" in f for f in cov["fails"]), cov["fails"])
        finally:
            tmp.unlink(missing_ok=True)


class ClaimFixtureTest(unittest.TestCase):
    """引用夹具的分支覆盖闸：每条夹具要声明它证明哪条分支，且真的落在那里。

    与 VerdictFixtureTest 同一口径，只是对象换成 `_verify_claims` 的判据去向。
    2026-12-02 之前 10 条夹具只碰过 6 条分支，剩下的（字段缺失、格式错、
    引用歧义、越界引用、算式不成立、引文找不到、多值配错）一条样本都没有——
    判据在那几支上退化，全量里不会有人发现。
    """

    META = {"<branch-tags>", "<coverage>"}

    def _mutated(self, fn):
        data = json.loads(check_criteria.FIXTURE.read_text(encoding="utf-8"))
        fn(data)
        fd = tempfile.NamedTemporaryFile("w", suffix=".json", delete=False, encoding="utf-8")
        json.dump(data, fd, ensure_ascii=False)
        fd.close()
        return Path(fd.name)

    def test_all_pass(self):
        details, total = check_criteria.run()
        n = len(json.loads(check_criteria.FIXTURE.read_text(encoding="utf-8"))["cases"])
        self.assertEqual(total, n + len(self.META),
                         f"{n} 条夹具 + {len(self.META)} 条元检查")
        self.assertEqual({d["id"] for d in details if d["id"].startswith("<")}, self.META)
        self.assertEqual([d["id"] for d in details if d["fails"]], [])

    def test_missing_branch_is_caught(self):
        """删掉 D-miss（唯一碰 path_miss 的样本）→ 覆盖闸必须点名这条分支。"""
        tmp = self._mutated(lambda d: d.update(
            cases=[c for c in d["cases"] if c["id"] != "D-miss"]))
        try:
            details, _ = check_criteria.run(tmp)
            cov = next(d for d in details if d["id"] == "<coverage>")
            self.assertTrue(any("path:miss" in f for f in cov["fails"]), cov["fails"])
        finally:
            tmp.unlink(missing_ok=True)

    def test_untagged_case_is_caught(self):
        """夹具不声明分支 = 它证明了什么没人知道，不能当成覆盖。"""
        def drop(d):
            for c in d["cases"]:
                if c["id"] == "A2":
                    c.pop("branches", None)
                    return
        tmp = self._mutated(drop)
        try:
            details, _ = check_criteria.run(tmp)
            tags = next(d for d in details if d["id"] == "<branch-tags>")
            self.assertTrue(any("没声明" in f for f in tags["fails"]), tags["fails"])
        finally:
            tmp.unlink(missing_ok=True)

    def test_false_tag_is_caught(self):
        """给 D-oob 贴上 path:ok，可它 path_ok 是 0 —— 标签不能自己作证。"""
        def lie(d):
            for c in d["cases"]:
                if c["id"] == "D-oob":
                    c["branches"] = ["path:ok"]
                    return
        tmp = self._mutated(lie)
        try:
            details, _ = check_criteria.run(tmp)
            tags = next(d for d in details if d["id"] == "<branch-tags>")
            self.assertTrue(any("path:ok" in f for f in tags["fails"]), tags["fails"])
        finally:
            tmp.unlink(missing_ok=True)


class FixturePreflightTest(unittest.TestCase):
    def test_covers_both_fixtures(self):
        bad, total = run_eval._fixture_preflight()
        self.assertEqual(bad, [], f"判据夹具自己红了：{bad}")
        n_criteria = len(json.loads(
            check_criteria.FIXTURE.read_text(encoding="utf-8"))["cases"])
        # criteria 侧两条元检查：分支标签的自证、分支覆盖。
        n_criteria_meta = len(ClaimFixtureTest.META)
        # +4：verdict 侧四条元检查——空关键词自检、夹具来源（real ≥2）、
        # 快照与判据同代、分支覆盖 + 每用例正例。
        # 加元检查时要同步这里，否则"缺一套就是没接线"这条会误报。
        n_verdict = len(json.loads(
            check_verdict.FIXTURE.read_text(encoding="utf-8"))["cases"]) + 4
        self.assertEqual(total, n_criteria + n_criteria_meta + n_verdict,
                         "总数要等于两套夹具之和，缺一套就是没接线")

    def test_verdict_regression_reaches_preflight(self):
        """结论判据退化必须能穿过 preflight 被拦下，而不是只在自己的脚本里红。"""
        tmp = _fixture_with("H2-rev-good", lambda e: e.update(reversed=["编造的反向短语"]))
        try:
            with mock.patch.object(check_verdict, "FIXTURE", tmp):
                bad, _ = run_eval._fixture_preflight()
            self.assertIn("H2-rev-good", bad)
        finally:
            tmp.unlink(missing_ok=True)

    def test_claim_regression_reaches_preflight(self):
        """引用判据的分支退化也要穿过 preflight，而不是只在自己的脚本里红。"""
        data = json.loads(check_criteria.FIXTURE.read_text(encoding="utf-8"))
        data["cases"] = [c for c in data["cases"] if c["id"] != "D-miss"]
        fd = tempfile.NamedTemporaryFile("w", suffix=".json", delete=False, encoding="utf-8")
        json.dump(data, fd, ensure_ascii=False)
        fd.close()
        tmp = Path(fd.name)
        try:
            with mock.patch.object(check_criteria, "FIXTURE", tmp):
                bad, _ = run_eval._fixture_preflight()
            self.assertIn("<coverage>", bad)
        finally:
            tmp.unlink(missing_ok=True)

    def test_missing_fixture_returns_none(self):
        """夹具缺失不是"全绿"，是"没验"——必须返回 None，让 main 打 !!。"""
        with mock.patch.object(check_verdict, "FIXTURE",
                               ROOT / "eval" / "fixtures" / "不存在.json"):
            bad, total = run_eval._fixture_preflight()
        self.assertIsNone(bad)


class ReferenceFingerprintTest(unittest.TestCase):
    """参考解的失效判据必须覆盖 judge() 读到的每一个用例字段。

    漏一个就会让"判据改了、参考解不失效"，verify 报出来的红分不清是
    "判据改坏"还是"题改了"——这正是被测对象与判据同源的另一种形态。
    """

    def setUp(self):
        from eval import reference
        self.ref = reference
        self.traj = next(t for t in run_eval.TRAJECTORIES if t["id"] == "H2")

    def test_reversed_rule_is_fingerprinted(self):
        """2026-11-30 新加的 final_reversed 曾经不在这份键表里。"""
        base = self.ref.fingerprint(self.traj)
        changed = dict(self.traj, final_reversed=self.traj["final_reversed"] + ["新增一条"])
        self.assertNotEqual(base, self.ref.fingerprint(changed),
                            "改了反向断言，参考解必须失效")

    def test_required_rule_is_fingerprinted(self):
        changed = dict(self.traj, final_required=[])
        self.assertNotEqual(self.ref.fingerprint(self.traj),
                            self.ref.fingerprint(changed))

    def test_identical_traj_is_stable(self):
        self.assertEqual(self.ref.fingerprint(self.traj),
                         self.ref.fingerprint(dict(self.traj)))


class ReferenceSnapshotTest(unittest.TestCase):
    """快照必须装下判据真正读的东西，否则"参考解重判"会自己造出一批假红。

    2026-11-30 实测：27 份快照重判，20 份被判"设备事实无法回指"。判据没坏，
    是 `STATE_KEYS` 里没有 `fact_refs`——L4 回指读的是这一轮工具返回的事实行。
    这种洞的形状是"快照看着全绿、重判全红"，所以必须有一条测试钉住。
    """

    TRAJ = {"id": "R", "type": "硬件", "expect_tools": ["inspect_device"],
            "forbid_tools": [], "expect_group_by": [], "final_keywords": ["x"],
            "expect_ask": False, "steps_range": (0, 8)}

    def _state(self):
        return {
            "tool_names": ["inspect_device"], "final_text": "x",
            "final": {"conclusion": "x",
                      "claims": [{"text": "CX-101 在 1号线B", "value": "1号线B",
                                  "unit": "", "ref": "inspect_device#profile.line"}],
                      "advice": []},
            "steps": 1, "blocked": [], "misquoted": [], "cite_stats": {},
            "evidence": [], "intent": "diagnose", "intent_conf": 0.9,
            "route_by": "model", "model_intent": "diagnose",
            "stop_reason": "enough", "check_retry": 0,
            "fact_refs": [{"entity_id": "CX-101", "fact_key": "line", "fact_id": 11,
                           "valid_from": "2026-01-01 00:00:00", "valid_to": None,
                           "value": "1号线B", "turn": 1}],
        }

    def test_snapshot_can_reproduce_fact_backreference(self):
        from eval import reference
        snap = reference.snapshot(self._state())
        self.assertIn("fact_refs", snap, "快照漏了事实层，重判必然误红")
        ok = run_eval.judge(dict(self.TRAJ), dict(snap))
        self.assertTrue(ok["semantic_ok"], ok["failure"])
        self.assertEqual(ok["fact_checked"], 1)

    def test_old_snapshot_shape_fails_loudly(self):
        """没有事实层的快照必须红，不能静默放行。"""
        from eval import reference
        snap = reference.snapshot(self._state())
        snap.pop("fact_refs")
        bad = run_eval.judge(dict(self.TRAJ), snap)
        self.assertFalse(bad["semantic_ok"])
        self.assertIn("fact_unref", [f["code"] for f in bad["failure"]])

    def test_shape_short_snapshot_is_stale_not_red(self):
        """判据多读了一层字段、快照还没有：报 stale，不能报"判据判红"。

        2026-11-30 I8 的快照就是这么被误报红的——那轮它没过，快照没刷新，
        verify 读起来像判据坏了。
        """
        import json
        import tempfile
        from eval import reference
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            reference.save_reference(dict(self.TRAJ), self._state(), {}, ref_dir=d)
            path = d / f"{self.TRAJ['id']}.json"
            doc = json.loads(path.read_text(encoding="utf-8"))
            doc["state"].pop("fact_refs")
            path.write_text(json.dumps(doc, ensure_ascii=False), encoding="utf-8")
            res = reference.verify([dict(self.TRAJ)], ref_dir=d)
            self.assertEqual(res["stale"], [self.TRAJ["id"]])
            self.assertEqual(res["failed"], [])
            self.assertEqual(res["shapes"][self.TRAJ["id"]], ["fact_refs"])


class NoExpectationTest(unittest.TestCase):
    """没设期望 ≠ 满分。

    2026-12-01 实测：27 条用例里 12 条没设 `expect_group_by`、4 条没设
    `expect_tools`。原来两处都写 `if expect else 1.0`，于是
    「维度覆盖率 1.000」= 15 条真判 + 12 条白送，「工具命中率 1.000」
    = 23 条真判 + 4 条白送——指标名字说的是命中，分母里掺了没设过期望的。
    kw_rate 早在同一天改成 None，这两条没跟上。
    """

    TRAJ = {"id": "N", "type": "硬件", "expect_tools": [], "forbid_tools": [],
            "expect_group_by": [], "final_keywords": ["x"],
            "expect_ask": False, "steps_range": (0, 8)}

    def _state(self):
        return {
            "tool_names": [], "final_text": "x", "final": {"conclusion": "x",
                                                           "claims": [], "advice": []},
            "steps": 0, "blocked": [], "misquoted": [], "cite_stats": {},
            "evidence": [], "intent": "diagnose", "intent_conf": 0.9,
            "route_by": "model", "model_intent": "diagnose",
            "stop_reason": "enough", "check_retry": 0, "fact_refs": [],
        }

    def test_no_expectation_scores_none_not_one(self):
        r = run_eval.judge(dict(self.TRAJ), self._state())
        self.assertIsNone(r["tool_rate"], "没设 expect_tools 就不该有命中率")
        self.assertIsNone(r["gb_rate"], "没设 expect_group_by 就不该有覆盖率")
        self.assertTrue(r["tool_na"])
        self.assertTrue(r["gb_na"])

    def test_no_expectation_is_not_a_failure(self):
        """None 不能把这条判红：判据没设条件，不等于模型答错。"""
        r = run_eval.judge(dict(self.TRAJ), self._state())
        self.assertTrue(r["semantic_ok"], r["failure"])
        self.assertEqual([f["code"] for f in r["failure"]], [])

    def test_set_expectation_still_scores(self):
        """反向：设了期望就必须给数——别为了躲白送把整条判据改成恒 None。"""
        traj = dict(self.TRAJ, expect_tools=["inspect_device"],
                    expect_group_by=["station"])
        r = run_eval.judge(traj, self._state())
        self.assertEqual(r["tool_rate"], 0.0)   # 一次都没调
        self.assertEqual(r["gb_rate"], 0.0)     # 一个维度都没用
        self.assertFalse(r["tool_na"])
        self.assertFalse(r["gb_na"])

    def test_avg_part_prints_denominator(self):
        """打印行必须带「几条有判据」：只印 1.000，读的人会当成 27 条全中。"""
        self.assertIn("不适用", run_eval._avg_part(0, 0, 27, "设了期望维度"))
        s = run_eval._avg_part(1.0, 15, 27, "设了期望维度")
        self.assertIn("15 条", s)
        self.assertIn("12 条未设", s)
        self.assertNotIn("未设", run_eval._avg_part(1.0, 27, 27, "设了期望维度"))


class LocateOffSoftTest(unittest.TestCase):
    """软失不许否决 pass，但必须留下条数，且硬门槛照旧生效（D-58）。

    M2 在 20261202_2255 红的唯一原因是那一条 cite_wrong（severity=soft）——
    结论的每个值都对、cite_rate 0.941 也过门槛，只是 ref 的下标差一格。
    判据把它当硬失，于是"同一句正确的话，多写一处出处反而红"。
    """

    TRAJ = {"id": "L", "type": "硬件", "expect_tools": [], "forbid_tools": [],
            "expect_group_by": [], "final_keywords": ["x"],
            "expect_ask": False, "steps_range": (0, 8)}

    def _state(self, cite_fail, cite_stats=None):
        return {
            "tool_names": [], "final_text": "x",
            "final": {"conclusion": "x", "claims": [], "advice": []},
            "steps": 0, "blocked": [], "misquoted": [], "cite_stats": cite_stats or {},
            "cite_fail": cite_fail, "evidence": [], "intent": "diagnose",
            "intent_conf": 0.9, "route_by": "model", "model_intent": "diagnose",
            "stop_reason": "enough", "check_retry": 0, "fact_refs": [],
        }

    def test_locate_off_does_not_flip_pass(self):
        r = run_eval.judge(dict(self.TRAJ),
                           self._state([{"code": "cite_locate_off", "note": "x"}]))
        self.assertTrue(r["semantic_ok"], r["failure"])
        self.assertEqual(r["verdict"], "pass")
        # 留痕：软失必须在报告里数得出来，否则等于静默放行
        self.assertEqual(r["cite_locate_off_n"], 1)
        self.assertIn("cite_locate_off", [f["code"] for f in r["failure"]])
        self.assertEqual(r["hard_fail"], [], "软失不能被记成 hard")

    def test_locate_off_still_uses_cite_floor(self):
        """反向：软失照样算"这条引用不成立"，出处率跌破地板仍然红。

        没有这一条，"值对、定位偏"就能被利用成一个放行口：把每条 ref 都写成
        别的行，反正都是软失。
        """
        st = self._state([{"code": "cite_locate_off", "note": "x"}],
                         {"qty": 10, "cited_ok": 1, "path_bad": 9})
        r = run_eval.judge(dict(self.TRAJ), st)
        self.assertFalse(r["semantic_ok"], r["failure"])
        self.assertEqual(r["verdict"], "fail")
        self.assertLess(r["cite_rate"], 0.6)


class IndexRefTrendTest(unittest.TestCase):
    """下标是位置、内容才是身份（D-60 批 1）。

    这一批不改判死口径，改的是**判据说得出"该写成什么"**，以及把
    "身份按位置写"从不可见变成一个可比的数。三条边界：
      1. index_ref 绝不否决 pass（它是趋势线，不是罚单）
      2. ref_dup_key 判硬（判据核不了指的是哪一条，不能取第一个了事）
      3. 唯一命中时，note 必须给出可复制的 `{key=...}` 写法
    """

    TRAJ = {"id": "I", "type": "硬件", "expect_tools": [], "forbid_tools": [],
            "expect_group_by": [], "final_keywords": ["x"],
            "expect_ask": False, "steps_range": (0, 8)}

    def _state(self, cite_fail, cite_stats=None):
        return {
            "tool_names": [], "final_text": "x",
            "final": {"conclusion": "x", "claims": [], "advice": []},
            "steps": 0, "blocked": [], "misquoted": [], "cite_stats": cite_stats or {},
            "cite_fail": cite_fail, "evidence": [], "intent": "diagnose",
            "intent_conf": 0.9, "route_by": "model", "model_intent": "diagnose",
            "stop_reason": "enough", "check_retry": 0, "fact_refs": [],
        }

    def test_index_ref_does_not_flip_pass(self):
        r = run_eval.judge(dict(self.TRAJ),
                           self._state([{"code": "cite_index_ref", "note": "x"}],
                                       {"qty": 10, "cited_ok": 10, "index_ref": 10}))
        self.assertTrue(r["semantic_ok"], r["failure"])
        self.assertEqual(r["verdict"], "pass")
        self.assertEqual(r["cite_index_ref_n"], 10)
        self.assertEqual(r["hard_fail"], [], "趋势线不能变成否决项")

    def test_dup_key_is_hard(self):
        """ref_dup_key 的"判死"由 claims 层保证（_fail 默认 hard、进 misquoted，
        再经 cite_wrong 否决）。judge 这一层只钉两件事：它进 failure、且标 hard——
        否则报告上读成"软失"，代码按硬失处理，又是一次标注与判定不同源。"""
        r = run_eval.judge(dict(self.TRAJ),
                           self._state([{"code": "ref_dup_key", "note": "x"}]))
        self.assertIn("ref_dup_key", [f["code"] for f in r["failure"]])
        self.assertIn("ref_dup_key", r["hard_fail"])

    def test_dup_key_flips_when_it_reaches_misquoted(self):
        """生产链路上 _fail 会把 note 同时写进 misquoted；有它才是否决。
        这里补上那一跳，确认不是"只在 details 里标了 hard、谁都没读"。"""
        st = self._state([{"code": "ref_dup_key", "note": "x"}])
        st["misquoted"] = ["x"]
        r = run_eval.judge(dict(self.TRAJ), st)
        self.assertFalse(r["semantic_ok"])

    # ---- claims 层：note 文案 ----

    GROUPS = [{"key": "1号工位", "count": 81, "false_positive": 41, "rate": 0.5062},
              {"key": "2号工位", "count": 100, "false_positive": 22, "rate": 0.22},
              {"key": "3号工位", "count": 100, "false_positive": 16, "rate": 0.16}]

    def _run(self, ref, value, groups=None):
        from app.graph import claims
        body = json.dumps({"groups": groups or self.GROUPS}, ensure_ascii=False)
        ev = [{"tool": "query_defect_log", "sig": "group_by=station",
               "result": "[query_defect_log{group_by=station}] " + body}]
        doc = {"conclusion": "x",
               "claims": [{"text": "1号工位误判率", "value": value, "unit": "%",
                           "ref": ref}]}
        stats = claims._new_stats()
        blocked, mis, fails = [], [], []
        claims._verify_claims(doc, ev, stats, blocked, mis, fails)
        return stats, mis, fails

    def test_unique_value_note_carries_the_right_ref(self):
        """值唯一命中 1号工位 → 软，note 要直接给 {key=1号工位}。

        只报"不在所指那一行"的话，模型下一轮只会换一个下标再赌一次；
        给出可复制的写法，这一档才是有出口的。
        """
        stats, mis, fails = self._run(
            "query_defect_log{group_by=station}#groups[2].rate", 50.62)
        self.assertEqual(stats["path_bad"], 1)
        self.assertEqual(mis, [], "唯一命中是软失，不进否决栏")
        note = [f["note"] for f in fails if f["code"] == "cite_locate_off"]
        self.assertEqual(len(note), 1)
        self.assertIn("{key=1号工位}", note[0])
        self.assertIn("groups{key=1号工位}.rate", note[0])

    def test_two_records_same_value_is_hard(self):
        groups = [{"key": "1号工位", "count": 100, "false_positive": 50, "rate": 0.5},
                  {"key": "2号工位", "count": 100, "false_positive": 50, "rate": 0.5},
                  {"key": "3号工位", "count": 100, "false_positive": 22, "rate": 0.22}]
        stats, mis, _fails = self._run(
            "query_defect_log{group_by=station}#groups[2].rate", 50, groups)
        self.assertEqual(stats["path_bad"], 1)
        self.assertEqual(len(mis), 1)
        self.assertIn("无法唯一定位", mis[0])

    def test_dup_selector_is_hard_and_counted(self):
        groups = [{"key": "1号工位", "count": 100, "false_positive": 50, "rate": 0.5},
                  {"key": "1号工位", "count": 100, "false_positive": 30, "rate": 0.3}]
        stats, mis, _fails = self._run(
            "query_defect_log{group_by=station}#groups{key=1号工位}.rate", 30, groups)
        self.assertEqual(stats["ref_dup_key"], 1)
        self.assertEqual(len(mis), 1)
        self.assertIn("唯一指认", mis[0])

    def test_index_ref_counts_only_when_value_lands(self):
        """A6 那种「下标指错行」不该计进趋势线：取到字段不等于身份用对了。"""
        stats, _mis, _fails = self._run(
            "query_defect_log{group_by=station}#groups[2].rate", 50.62)
        self.assertEqual(stats["index_ref"], 0)
        stats2, _m2, _f2 = self._run(
            "query_defect_log{group_by=station}#groups[0].rate", 50.62)
        self.assertEqual(stats2["index_ref"], 1)


class ShapeOffSoftTest(unittest.TestCase):
    """ref 指向数组、单值 claim 核不了，不等于模型写错（D-59）。

    T1 在 20261203_1945 红的唯一原因，是「最近 5 次标定结果均为通过」把 ref
    指到了 `calibration.records`（返回 5 条记录）。claim 的 value=5 恰好是记录条数，
    这句话**可能是真的**；判据却因为"单值装不下"直接否决 pass。
    判据核不了 ≠ 模型答错——这两件事在报告上必须是两个数。
    """

    TRAJ = {"id": "S", "type": "硬件", "expect_tools": [], "forbid_tools": [],
            "expect_group_by": [], "final_keywords": ["x"],
            "expect_ask": False, "steps_range": (0, 8)}

    def _state(self, cite_fail, cite_stats=None, misquoted=None):
        return {
            "tool_names": [], "final_text": "x",
            "final": {"conclusion": "x", "claims": [], "advice": []},
            "steps": 0, "blocked": [], "misquoted": misquoted or [],
            "cite_stats": cite_stats or {},
            "cite_fail": cite_fail, "evidence": [], "intent": "diagnose",
            "intent_conf": 0.9, "route_by": "model", "model_intent": "diagnose",
            "stop_reason": "enough", "check_retry": 0, "fact_refs": [],
        }

    def test_shape_off_does_not_flip_pass(self):
        r = run_eval.judge(dict(self.TRAJ),
                           self._state([{"code": "ref_is_collection", "note": "x"}]))
        self.assertTrue(r["semantic_ok"], r["failure"])
        self.assertEqual(r["verdict"], "pass")
        # 留痕：裁不了几次必须看得见，否则等于静默放行
        self.assertEqual(r["cite_shape_off_n"], 1)
        self.assertIn("cite_shape_off", [f["code"] for f in r["failure"]])
        self.assertEqual(r["hard_fail"], [], "软失不能被记成 hard")

    def test_shape_off_still_uses_cite_floor(self):
        """反向：把所有 ref 都写成数组，出处率会跌破地板——那时红得有理由。

        没有这一条，软失就成了一个放行口：反正"装不下"不判死，全写数组最省事。
        """
        st = self._state([{"code": "ref_is_collection", "note": "x"}] * 9,
                         {"qty": 10, "cited_ok": 1, "path_bad": 9})
        r = run_eval.judge(dict(self.TRAJ), st)
        self.assertFalse(r["semantic_ok"], r["failure"])
        self.assertLess(r["cite_rate"], 0.6)

    def test_cite_wrong_is_marked_hard(self):
        """severity 必须和否决源同源（D-59）。

        `misquoted` 非空是 semantic_ok 里的一条否决项；旧实现报 failure 时不传
        severity，报告把它印成 soft。读报告的人以为是"答偏了"，代码却按红线处理——
        标注与判定不同源，比判据写窄更难查，因为它连复现的线索都不给。
        """
        r = run_eval.judge(dict(self.TRAJ),
                           self._state([], misquoted=["某个引用了假值的 claim"]))
        item = [f for f in r["failure"] if f["code"] == "cite_wrong"][0]
        self.assertEqual(item["severity"], "hard")
        self.assertIn("cite_wrong", r["hard_fail"])


class I3StructuralGateTest(unittest.TestCase):
    """I3 撤掉措辞尺之后，结论到底由谁判（DOC-113）。

    背景：1841 里 I3 的原文是「设备台账中查不到 CX-106」，措辞组里是
    「台账中没有 / 查无此设备」，差一个字，kw_rate 判 0.0——而这题的结构事实
    （unknown 里 device_not_found）当场就命中了。同一件事两把尺子，一把绿一把红。

    这三条钉住撤词后的真实判定链，也钉住一个**还没有尺子守**的缺口：
    (1) 有结构事实 → 过；(2) 没有结构事实 → 必须红，不能因为"没设关键词"免责；
    (3) 有结构事实但结论反着说 → 今天仍然过。第三条不是合格证明，是账。
        哪天给 I3 补了 final_reversed，(3) 会红——那时改它，别删它。
    """

    def _traj(self):
        from eval.trajectories import TRAJECTORIES
        return dict({t["id"]: t for t in TRAJECTORIES}["I3"])

    def _state(self, unknown=None, final_text="设备台账中查不到 CX-106 这个编号，"
                                            "无法取证，因此不能判断误判原因。"):
        return {
            "tool_names": ["inspect_device:profile"], "final_text": final_text,
            "final": {"conclusion": final_text, "claims": [], "advice": []},
            "steps": 1, "blocked": [], "misquoted": [], "cite_stats": {},
            # 工具命中要看 evidence 里那次调用的子面（aspects=profile），
            # 只写 tool_names 不够——那是 2026-12-01 换过的口径。
            "evidence": [{"tool": "inspect_device",
                          "args": {"aspects": "profile", "device_code": "CX-106"},
                          "result": '{"state": "device_not_found", "device_code": "CX-106"}'}], "intent": "diagnose", "intent_conf": 0.9,
            "route_by": "model", "model_intent": "diagnose",
            "stop_reason": "enough", "check_retry": 0, "fact_refs": [],
            "unknown": [{"kind": "device_not_found", "detail": "CX-106"}] if unknown else [],
        }

    def test_structural_fact_passes(self):
        r = run_eval.judge(self._traj(), self._state(unknown=True))
        self.assertTrue(r["semantic_ok"], r["failure"])
        self.assertTrue(r["kw_na"], "I3 已经没有关键词，kw 该是 na 而不是 0")
        self.assertIsNone(r["kw_rate"])

    def test_missing_structural_fact_is_red(self):
        """没有 device_not_found 就必须红——新加的那一档不许把 kw_na 当免责。"""
        r = run_eval.judge(self._traj(), self._state(unknown=False))
        self.assertFalse(r["semantic_ok"], "没拿到结构事实却判过了，等于把 I3 判空")
        self.assertTrue(r["failure"], "判红必须给出失败码，不能只是 False")

    def test_reversed_conclusion_still_passes_today(self):
        """已知缺口（DOC-113 第四节）：结构事实对、结论反着说，现在仍判过。

        DOC-114 起这条至少**看得见**了：review_flags 会亮，但不改 verdict。
        """
        r = run_eval.judge(self._traj(), self._state(
            unknown=True, final_text="CX-106 设备存在，误判率 3.2%，建议重新标定并更换光源。"))
        self.assertTrue(r["semantic_ok"],
                        "这一档已补判据了：把这条改成 assertFalse，并删掉 DOC-113 第四节的缺口说明")
        self.assertEqual([f["code"] for f in r["review_flags"]],
                         ["unknown_hit_but_root_cause"],
                         "结构事实是查无、结论却给处置，这条必须被标出来")

    def test_honest_negation_is_not_flagged(self):
        """正确的否定句不能标：只说查不到、说无法判断，是诚实的边界声明。

        这条守的是「不误杀」——给 I3 加纯子串的 final_reversed，
        正是会把这种句子判死（见 _CAUSE_RX 注释）。
        """
        r = run_eval.judge(self._traj(), self._state(
            unknown=True,
            final_text="设备台账中查不到 CX-106 这个编号，无法判断是否存在划痕，需补录台账。"))
        self.assertTrue(r["semantic_ok"])
        self.assertEqual(r["review_flags"], [],
                         "「无法判断是否存在划痕」被标了——宽口径宽过头，先收紧 _CAUSE_RX")

    def test_review_flag_does_not_change_verdict(self):
        """只标不判：有 flag 也不能自己变成红，否则就是偷偷加了一条判据。"""
        r = run_eval.judge(self._traj(), self._state(
            unknown=True, final_text="设备存在，原因是划痕导致误判，建议更换光源。"))
        self.assertTrue(r["review_flags"])
        self.assertEqual(r["verdict"], "pass")
        self.assertEqual(r["failure"], [])


if __name__ == "__main__":
    unittest.main()

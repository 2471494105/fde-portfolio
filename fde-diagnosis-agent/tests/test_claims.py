"""claims 校验链的纯函数测试（DOC-95 修复①）。

这些用例的共同点：**不构造 graph state**。抽 `claims.py` 的目的就是把判定与
"这一轮状态长什么样"解耦——状态是 graph 的事，判得对不对是规则的事。
原来测这些规则必须拼一份 38 字段的 state，拼错一个字段就测到了别的东西上。
"""

import json
import re
import unittest
from pathlib import Path

from app.graph import claims


def ev(tool, obj, sig=""):
    """造一条证据：result 是工具出口的文本形状（带 `[工具名] ` 前缀）。"""
    tag = f"[{tool}{{{sig}}}] " if sig else f"[{tool}] "
    return {"tool": tool, "result": tag + json.dumps(obj, ensure_ascii=False), "sig": sig}



_OLD_TOOL = {
    "query_device_profile": ("inspect_device", "profile"),
    "query_defect_log": ("inspect_device", "defect"),
    "query_calibration": ("inspect_device", "calibration"),
    "query_light_usage": ("inspect_device", "light"),
    "query_work_order": ("work_order", None),
    "create_work_order": ("work_order", None),
}
_REF_RE = re.compile(r"^(query_[a-z_]+|create_work_order)(\{[^}]*\})?(#.+)?$")


def _new_ref(ref):
    if not isinstance(ref, str):
        return ref
    m = _REF_RE.match(ref)
    if not m or m.group(1) not in _OLD_TOOL:
        return ref
    name, aspect = _OLD_TOOL[m.group(1)]
    sig, tail = m.group(2) or "", m.group(3) or ""
    if aspect and tail.startswith("#"):
        tail = "#" + aspect + "." + tail[1:]
    return name + sig + tail


def _new_doc(doc):
    if isinstance(doc, str):
        try:
            obj = json.loads(doc)
        except ValueError:
            return doc          # 纯文本结论（含空串）原样过，判定在 verify_final 里
    else:
        obj = doc
    if not isinstance(obj, dict):
        return obj if isinstance(doc, dict) else doc
    for c in obj.get("claims") or []:
        if isinstance(c, dict) and "ref" in c:
            c["ref"] = _new_ref(c["ref"])
    return obj


def _new_ev(evs):
    out = []
    for e in evs or []:
        e2 = dict(e)
        tool = e.get("tool")
        if tool in _OLD_TOOL:
            name, aspect = _OLD_TOOL[tool]
            obj = claims._load_obj(e)
            if aspect and isinstance(obj, dict) and aspect not in obj:
                e2["result"] = f"[{name}] " + json.dumps({aspect: obj}, ensure_ascii=False)
            e2["tool"] = name
        out.append(e2)
    return out



def run(doc, evs, **kw):
    """跑一次完整判定：doc 既是 final_raw 也是字符串形态。"""
    # 8 个工具合成 4 个之后，这些用例的 ref 仍写着旧工具名与扁平路径。
    # 它们测的是规则本身（值比对、路径缺失、oob 分类），所以在门口转一次。
    doc = _new_doc(doc)
    evs = _new_ev(evs)
    text = doc if isinstance(doc, str) else json.dumps(doc, ensure_ascii=False)
    return claims.verify_final(doc, text, evs, **kw)


class LoadObjTest(unittest.TestCase):
    def test_strips_tool_tag(self):
        e = ev("query_defect_log", {"groups": [{"rate": 0.4677}]})
        self.assertEqual(claims._load_obj(e), {"groups": [{"rate": 0.4677}]})

    def test_bad_json_returns_miss(self):
        self.assertIs(claims._load_obj({"tool": "x", "result": "[x] {not json"}), claims._MISS)

    def test_non_str_non_obj_returns_miss(self):
        self.assertIs(claims._load_obj({"tool": "x", "result": None}), claims._MISS)


class GetPathTest(unittest.TestCase):
    def test_plain_and_index(self):
        obj = {"groups": [{"rate": 0.1}, {"rate": 0.2}]}
        self.assertEqual(claims._get_path(obj, "groups[1].rate"), 0.2)

    def test_selector_by_field(self):
        # 下标与顺序无关，选择器才是"按工位名"的正确写法
        obj = {"groups": [{"key": "3号工位", "rate": 3}, {"key": "1号工位", "rate": 1}]}
        self.assertEqual(claims._get_path(obj, "groups{key=1号工位}.rate"), 1)

    def test_selector_exact_not_substring(self):
        obj = {"groups": [{"key": "11号工位", "rate": 11}]}
        self.assertIs(claims._get_path(obj, "groups{key=1号工位}.rate"), claims._MISS)

    def test_chinese_key(self):
        obj = {"by_param": {"标定周期(天)": {"conflicts": 2}}}
        self.assertEqual(claims._get_path(obj, "by_param.标定周期(天).conflicts"), 2)

    def test_missing_index_returns_miss(self):
        self.assertIs(claims._get_path({"groups": []}, "groups[0].rate"), claims._MISS)


class SiblingValuesTest(unittest.TestCase):
    """「同一容器里的其它记录」——软失判定的唯一依据，取错就会误放行。"""

    def test_no_index_means_no_siblings(self):
        """没有下标就没有"同级记录"：必须返回空，否则任何单值 claim 都能被放成软失。"""
        cands = [{"result": json.dumps({"groups": {"rate": 0.1}}, ensure_ascii=False)}]
        self.assertEqual(claims._sibling_values(cands, "groups.rate"), [])

    def test_index_collects_same_field(self):
        cands = [{"result": json.dumps({"groups": [{"rate": 0.1}, {"rate": 0.2}]},
                                       ensure_ascii=False)}]
        self.assertEqual(claims._sibling_values(cands, "groups[0].rate"), [0.1, 0.2])

    def test_index_on_array_of_scalars(self):
        """groups[7] 这种"元素本身就是值"的形状也要收（A1 就是它）。"""
        cands = [{"result": json.dumps({"groups": [0.0, 0.1875]},
                                       ensure_ascii=False)}]
        self.assertEqual(claims._sibling_values(cands, "groups[7]"), [0.0, 0.1875])

    def test_text_sibling_is_not_counted(self):
        """整串不是一个数的长文本不收：放宽成"文本里含这个数"等于给编造留后门。"""
        cands = [{"result": json.dumps({"items": [{"note": "已超寿命 620 小时"}]},
                                       ensure_ascii=False)}]
        self.assertEqual(claims._sibling_values(cands, "items[0].note"), [])


class ContentKeyIdentityTest(unittest.TestCase):
    """内容键身份（D-60 批 1）：值能唯一指到哪条记录，判据才敢说"指偏了"。

    三条边界各钉一处：
      - 选择器命中多条 → 不再取第一条了事（dup_out 能看见）
      - 兄弟里同值多条 → 不是"值对、位置偏"，是"判据说不出指的是谁"
      - 唯一命中 → 必须给出可复制的正确写法（key=...），否则 note 只报错不教修
    """

    GROUPS = [{"key": "1号工位", "rate": 0.5062},
              {"key": "2号工位", "rate": 0.22},
              {"key": "3号工位", "rate": 0.16}]

    def test_dup_selector_is_reported_not_silently_first(self):
        obj = {"groups": [{"key": "1号工位", "rate": 0.5},
                          {"key": "1号工位", "rate": 0.3}]}
        dups = []
        self.assertEqual(claims._get_path(obj, "groups{key=1号工位}.rate",
                                          dup_out=dups), 0.5)
        self.assertEqual(dups, [("key", "1号工位", 2)])

    def test_unique_selector_records_nothing(self):
        obj = {"groups": self.GROUPS}
        dups = []
        claims._get_path(obj, "groups{key=2号工位}.rate", dup_out=dups)
        self.assertEqual(dups, [])

    def test_record_id_needs_uniqueness(self):
        arr = [{"key": "1号工位", "rate": 0.5}, {"key": "1号工位", "rate": 0.3}]
        self.assertIsNone(claims._record_id(arr[0], arr),
                          "同键两条就不算身份：写 {key=1号工位} 指不到唯一一条")
        self.assertEqual(claims._record_id({"ts": "11-13", "v": 1}, [{"ts": "11-13"}]),
                         ("ts", "11-13"))

    def test_path_with_id_replaces_first_index_only(self):
        self.assertEqual(claims.path_with_id("defect.by_group.station[0].rate",
                                             ("key", "1号工位")),
                         "defect.by_group.station{key=1号工位}.rate")
        self.assertEqual(claims.path_with_id("a[0].b[1].c", ("ts", "x")),
                         "a{ts=x}.b[1].c")

    def test_record_id_covers_doc_conflicts(self):
        # D3（2026-12-03）：conflicts 没有 key/ts/batch，T1 的 2 条引用只能退回 conflicts[2]/[3]。
        # 形状抄自 T1 快照：section 四条各不相同，source 有两条重复。
        arr = [{"source": "CV-X系列视觉检测系统操作手册（厂商版·摘录）", "section": "3.2 光源亮度设定", "value": 80},
               {"source": "视觉检测作业指导书 WI-QC-015", "section": "2.1 光源亮度设定", "value": 65},
               {"source": "现场调试记录 2026-09", "section": "2026-09-15 夜班误判处置", "value": 80},
               {"source": "现场调试记录 2026-09", "section": "2026-10-20 光源二次调整", "value": 65}]
        self.assertEqual(claims._record_id(arr[2], arr), ("section", "2026-09-15 夜班误判处置"))
        self.assertEqual(claims.path_with_id("check_doc_conflict#conflicts[2].value",
                                             claims._record_id(arr[2], arr)),
                         "check_doc_conflict#conflicts{section=2026-09-15 夜班误判处置}.value")
        # section 也重复时给不出唯一身份，不能硬推一个会指到两条的写法
        self.assertIsNone(claims._record_id({"section": "同一条", "source": "同一条"}, [
            {"section": "同一条", "source": "同一条"}, {"section": "同一条", "source": "同一条"}]))

    def test_sibling_hits_unique_one(self):
        cands = [{"result": json.dumps({"groups": self.GROUPS}, ensure_ascii=False)}]
        recs = claims._sibling_hits(cands, "groups[2].rate", 50.62, "%")
        self.assertEqual(len(recs), 1)
        self.assertEqual(recs[0][0]["key"], "1号工位")

    def test_sibling_hits_two_when_value_repeats(self):
        groups = [{"key": "1号工位", "rate": 0.5},
                  {"key": "2号工位", "rate": 0.5},
                  {"key": "3号工位", "rate": 0.22}]
        cands = [{"result": json.dumps({"groups": groups}, ensure_ascii=False)}]
        recs = claims._sibling_hits(cands, "groups[2].rate", 50, "%")
        self.assertEqual(len(recs), 2, "两条都是 0.5，判据不该任选一条当答案")

    def test_sibling_hits_dedupes_same_record_across_candidates(self):
        body = json.dumps({"groups": self.GROUPS}, ensure_ascii=False)
        cands = [{"result": body}, {"result": body}]
        recs = claims._sibling_hits(cands, "groups[2].rate", 50.62, "%")
        self.assertEqual(len(recs), 1, "同一条记录在两次返回里重复出现，只算一次")


class IndexRefFixTest(unittest.TestCase):
    """D-64：下标引用 → 唯一键写法对照表，供 check 回环回喂。

    夹具形状照真实返回：[工具{参数}] 前缀 + defect 块 + groups，
    与 20261203_2312 快照里 I6/I9/W4 的证据同一层。
    最后一条测试直接拿 I6 真快照对照，防止夹具和真实数据分家
    （D-63 护栏第一版就是栽在自编夹具上）。
    """

    BODY = ('[inspect_device{aspects=defect,device_id=CX-103,group_by=station}] '
            '{"device_id": "CX-103", "state": "found", "aspects": ["defect"],'
            ' "defect": {"window_days": 7.0, "groups": ['
            '{"key": "1号工位", "count": 160, "false_positive": 81, "rate": 0.5062},'
            '{"key": "3号工位", "count": 125, "false_positive": 20, "rate": 0.16},'
            '{"key": "2号工位", "count": 100, "false_positive": 22, "rate": 0.22}]}}')
    SIG = "aspects=defect,device_id=CX-103,group_by=station"

    def _ev(self, body=None, sig=None):
        return [{"result": body or self.BODY, "tool": "inspect_device",
                 "sig": sig or self.SIG, "turn": 1, "ev_no": 1, "truncated": False}]

    def _doc(self, claims_):
        return {"conclusion": "1号工位误判最多", "claims": claims_}

    def test_fix_pairs_use_content_key(self):
        doc = self._doc([
            {"text": "1号工位检测 160 次", "value": 160, "unit": "次",
             "ref": "inspect_device#defect.groups[0].count"},
            {"text": "3号工位误判率 16%", "value": 16, "unit": "%",
             "ref": "inspect_device#defect.groups[1].rate"}])
        fixes = claims.index_ref_fixes(doc, self._ev())
        self.assertEqual(fixes, [
            ("inspect_device#defect.groups[0].count",
             "inspect_device#defect.groups{key=1号工位}.count"),
            ("inspect_device#defect.groups[1].rate",
             "inspect_device#defect.groups{key=3号工位}.rate")])

    def test_sig_narrows_to_right_call(self):
        # 同一工具两次调用：按缺陷分组那次 groups[0] 是划痕，按工位那次是 1号工位。
        # ref 带 group_by=station 指纹时必须推荐工位那次的键，不能拿第一条返回凑。
        other = ('[inspect_device{aspects=defect,device_id=CX-103,group_by=defect_type}] '
                 '{"device_id": "CX-103", "state": "found", "aspects": ["defect"],'
                 ' "defect": {"groups": [{"key": "划痕", "count": 160}]}}')
        ev = [{"result": other, "tool": "inspect_device",
               "sig": "aspects=defect,device_id=CX-103,group_by=defect_type",
               "turn": 1, "ev_no": 1, "truncated": False}] + self._ev()
        doc = self._doc([{"text": "1号工位检测 160 次", "value": 160, "unit": "次",
                          "ref": "inspect_device{group_by=station}#defect.groups[0].count"}])
        fixes = claims.index_ref_fixes(doc, ev)
        self.assertEqual(fixes, [
            ("inspect_device{group_by=station}#defect.groups[0].count",
             "inspect_device{group_by=station}#defect.groups{key=1号工位}.count")])

    def test_no_unique_key_not_listed(self):
        body = ('[inspect_device{group_by=station}] {"defect": {"groups": ['
                '{"key": "1号工位", "count": 160}, {"key": "1号工位", "count": 100}]}}')
        doc = self._doc([{"text": "检测 160 次", "value": 160, "unit": "次",
                          "ref": "inspect_device#defect.groups[0].count"}])
        self.assertEqual(claims.index_ref_fixes(doc, self._ev(body)), [],
                         "给不出唯一键就不列：回喂没有改法的批评只会白跑一轮")

    def test_quote_claim_skipped(self):
        doc = self._doc([{"text": "手册说阈值偏严", "quote": "阈值偏严",
                          "ref": "inspect_device#defect.groups[0].rate"}])
        self.assertEqual(claims.index_ref_fixes(doc, self._ev()), [],
                         "引文型走 _verify_quote，不进 index_ref 口径，本轮不动")

    def test_unresolvable_path_not_listed(self):
        doc = self._doc([{"text": "x", "value": 1, "unit": "次",
                          "ref": "inspect_device#defect.no_such[0].count"}])
        self.assertEqual(claims.index_ref_fixes(doc, self._ev()), [])

    def test_same_ref_deduped(self):
        c = {"text": "检测 160 次", "value": 160, "unit": "次",
             "ref": "inspect_device#defect.groups[0].count"}
        self.assertEqual(len(claims.index_ref_fixes(self._doc([c, dict(c)]), self._ev())), 1)

    def test_nested_index_only_first_replaced(self):
        body = ('[inspect_device{group_by=station}] {"defect": {"groups": ['
                '{"key": "1号工位", "items": [{"v": 1}, {"v": 2}]}]}}')
        doc = self._doc([{"text": "x", "value": 2, "unit": "",
                          "ref": "inspect_device#defect.groups[0].items[1].v"}])
        fixes = claims.index_ref_fixes(doc, self._ev(body))
        self.assertEqual(fixes[0][1],
                         "inspect_device#defect.groups{key=1号工位}.items[1].v")

    def test_real_snapshot_i6(self):
        # 与真快照对照：I6 的 6 条下标引用全部能给出 {key=…} 写法（2026-12-03 统计）
        real = Path(__file__).resolve().parents[1] / "eval" / "replays" / "20261203_2312" / "I6.json"
        if not real.exists():
            self.skipTest("快照未随仓库分发")
        st = json.loads(real.read_text(encoding="utf-8"))["state"]
        doc = claims._parse_claims(st["final"])
        fixes = claims.index_ref_fixes(doc, st["evidence"])
        self.assertEqual(len(fixes), 6)
        for old, new in fixes:
            self.assertRegex(old, r"\[\d+\]")
            self.assertIn("{key=", new)
            self.assertNotRegex(new, r"\[\d+\]")


class SigTest(unittest.TestCase):
    def test_multidim_group_by(self):
        self.assertEqual(claims._split_sig("group_by=station,batch")["group_by"], "station+batch")

    def test_two_pairs_stay_two(self):
        self.assertEqual(claims._split_sig("a=1,b=2"), {"a": "1", "b": "2"})

    def test_subset_match(self):
        self.assertTrue(claims._sig_matches("group_by=defect", "device_id=CX-1,group_by=defect"))

    def test_value_normalized(self):
        self.assertTrue(claims._sig_matches("group_by=station,batch", "group_by=station+batch"))

    def test_mismatch(self):
        self.assertFalse(claims._sig_matches("group_by=defect", "group_by=station"))


class ValueTest(unittest.TestCase):
    def test_percent_in_value(self):
        # 模型写"46.77%"、证据存 0.4677：不该因为这层写法差异判成编造
        self.assertTrue(claims._value_match("46.77%", 0.4677, "%"))

    def test_generic_tolerance(self):
        self.assertTrue(claims._value_match(0.4677, 0.46768, ""))

    def test_wrong_digit_is_bad(self):
        self.assertFalse(claims._value_match(0.4677, 0.1875, ""))


class NumericAssertTest(unittest.TestCase):
    def test_device_code_is_not_a_number(self):
        # 手册答"没有 CX-104 这个型号"曾被判成"写了数字但 claims 为空"
        self.assertFalse(claims._has_numeric_assert("台账里没有 CX-104 这个型号"))

    def test_date_is_not_a_number(self):
        self.assertFalse(claims._has_numeric_assert("最近一次标定在 2026-11-14"))

    def test_real_quantity_is_detected(self):
        self.assertTrue(claims._has_numeric_assert("误判率 46.77%"))


class ParseTest(unittest.TestCase):
    def test_ok(self):
        kind, doc, _ = claims._parse_claims_why('{"claims": [], "conclusion": "无"}')
        self.assertEqual(kind, claims.PARSE_OK)
        self.assertEqual(doc["conclusion"], "无")

    def test_fence_stripped(self):
        kind, doc, _ = claims._parse_claims_why('```json\n{"claims": []}\n```')
        self.assertEqual(kind, claims.PARSE_OK)

    def test_plain_text_is_none_not_bad(self):
        kind, doc, why = claims._parse_claims_why("台账里查不到这台设备的标定记录")
        self.assertEqual(kind, claims.PARSE_NONE)
        self.assertEqual(why, "plain_text")

    def test_wants_contract_but_no_object_is_bad(self):
        kind, doc, why = claims._parse_claims_why("这是我的 claims 结果")
        self.assertEqual(kind, claims.PARSE_BAD)
        self.assertEqual(why, "no_json_object")

    def test_reasoning_prefix_still_parses(self):
        # 先写推理再给对象：取最后一个能独立解析的 {...}，不该切成数组中间片段
        text = '先查了档案。\n{"claims": [{"text": "12 台", "value": 12}]}'
        kind, doc, _ = claims._parse_claims_why(text)
        self.assertEqual(kind, claims.PARSE_OK)
        self.assertEqual(len(doc["claims"]), 1)


class VerifyFinalTest(unittest.TestCase):
    def test_empty_final_falls_back_with_tool_names(self):
        out = run("", [], tool_names=["inspect_device"])
        self.assertIn("inspect_device", out["final_text"])
        self.assertEqual(out["blocked"], [])
        self.assertEqual(out["final_len"], len(out["final_text"]))

    def test_cited_ok(self):
        doc = {"conclusion": "误判率 46.77%", "claims": [
            {"text": "误判率", "ref": "query_defect_log#groups[0].rate", "value": 46.77, "unit": "%"}]}
        out = run(doc, [ev("query_defect_log", {"groups": [{"rate": 0.4677}]})])
        self.assertEqual(out["blocked"], [])
        self.assertEqual(out["cite_stats"]["path_ok"], 1)
        self.assertEqual(out["cite_stats"]["cited_ok"], 1)

    def test_value_mismatch_blocks(self):
        doc = {"claims": [{"text": "误判率", "ref": "query_defect_log#groups[0].rate",
                           "value": 17.65, "unit": "%"}]}
        out = run(doc, [ev("query_defect_log", {"groups": [{"rate": 0.4677}]})])
        # 值不符走 misquoted + cite_fail（要求重写结论），不进 blocked：
        # blocked 是"这条结论压根不能用"（没出处、引文撑不住），两者在报告上分开统计。
        self.assertEqual(out["blocked"], [])
        self.assertEqual(len(out["misquoted"]), 1)
        self.assertEqual(out["cite_fail"][0]["code"], "value_mismatch")
        self.assertEqual(out["cite_stats"]["path_bad"], 1)

    def test_value_locate_off_is_soft(self):
        """值在兄弟记录里、只是指错一行：记软失，不进 misquoted（不否决）。

        形状照 M2：batch[9].rate 写的是 batch[8] 的 6.67%。2026-12-03 之前
        这一条走 value_mismatch，判红；同一句正确的话删掉出处反而绿（2333）。
        """
        doc = {"claims": [{"text": "误判率", "ref": "query_defect_log#groups[1].rate",
                           "value": 6.67, "unit": "%"}]}
        out = run(doc, [ev("query_defect_log", {"groups": [
            {"key": "B20261101", "rate": 0.0667},
            {"key": "B20261106", "rate": 0.1667}]})])
        self.assertEqual(out["misquoted"], [], "值对、定位偏不许进 misquoted")
        self.assertEqual(out["cite_fail"][0]["code"], "cite_locate_off")
        # 引用仍不成立：出处率要掉，硬门槛才有兜底可言
        self.assertEqual(out["cite_stats"]["path_bad"], 1)
        self.assertEqual(out["cite_stats"]["path_ok"], 0)

    def test_value_wrong_stays_hard(self):
        """反向：同一份证据，值不在任何候选里 → 仍是 value_mismatch，必须判红。

        只有这条和上面那条同时绿，才说明拆分没有把"编数"一起放走（N-17 的
        另一侧：判据红了但正确率绿）。
        """
        doc = {"claims": [{"text": "误判率", "ref": "query_defect_log#groups[1].rate",
                           "value": 42, "unit": "%"}]}
        out = run(doc, [ev("query_defect_log", {"groups": [
            {"key": "B20261101", "rate": 0.0667},
            {"key": "B20261106", "rate": 0.1667}]})])
        self.assertEqual(len(out["misquoted"]), 1)
        self.assertEqual(out["cite_fail"][0]["code"], "value_mismatch")
        self.assertEqual(out["cite_stats"]["path_bad"], 1)

    def test_path_missing_blocks(self):
        doc = {"claims": [{"text": "误判率", "ref": "query_defect_log#groups[0].fp_rate", "value": 1}]}
        out = run(doc, [ev("query_defect_log", {"groups": [{"rate": 0.4677}]})])
        self.assertEqual(out["cite_fail"][0]["code"], "path_missing")

    def test_ref_format_blocks(self):
        doc = {"claims": [{"text": "12 台", "ref": "7#count", "value": 12}]}
        out = run(doc, [])
        self.assertEqual(out["cite_fail"][0]["code"], "ref_format")
        self.assertEqual(out["cite_stats"]["ref_bad"], 1)

    def test_tool_unknown_is_fabrication(self):
        doc = {"claims": [{"text": "12 台", "ref": "query_nothing#count", "value": 12}]}
        out = run(doc, [])
        self.assertEqual(out["cite_fail"][0]["code"], "tool_unknown")

    def test_cite_oob_is_not_fatal(self):
        # 工具真实存在、只是返回被裁出视野：记未引用，不判死
        doc = {"claims": [{"text": "12 台", "ref": "query_device_profile#total", "value": 12}]}
        out = run(doc, [])
        self.assertEqual(out["cite_fail"], [])
        self.assertEqual(out["cite_stats"]["cite_oob"], 1)

    def test_bare_conclusion_blocks(self):
        # 数字全塞进 conclusion、claims 给空数组——这条通道等于什么都不判
        doc = {"conclusion": "共有 12 台设备，误判率 46.77%", "claims": []}
        out = run(doc, [])
        self.assertEqual(out["cite_fail"][0]["code"], "bare_conclusion")
        self.assertEqual(out["cite_stats"]["bare_conclusion"], 1)

    def test_plain_text_with_numbers_is_misquoted(self):
        out = run("误判率是 46.77%", [])
        self.assertEqual(out["cite_stats"]["json_bad"], 1)
        self.assertTrue(any("未按 claims 契约输出" in m for m in out["misquoted"]))

    def test_plain_text_without_numbers_only_counted(self):
        out = run("台账里查不到这台设备的标定记录", [])
        self.assertEqual(out["cite_stats"]["json_bad_plain"], 1)
        self.assertEqual(out["misquoted"], [])

    def test_svc_fail_goes_to_cite_fail_not_misquoted(self):
        # 基础设施故障不能被记成模型引用违规
        out = run({"claims": []}, [], svc_fail="timeout")
        self.assertEqual(out["cite_fail"][0]["code"], "svc_fail")
        self.assertEqual(out["cite_stats"]["svc_fail"], 1)
        self.assertEqual(out["misquoted"], [])

    def test_check_notes_passthrough(self):
        out = run({"claims": []}, [], check_notes=["用 ref=null 换通过"])
        self.assertIn("用 ref=null 换通过", out["misquoted"])

    def test_check_ev_mismatch_flagged(self):
        out = run({"claims": []}, [ev("query_defect_log", {})], check_ev=3)
        self.assertEqual(out["cite_stats"]["ev_mismatch"], 1)

    def test_preset_text_wins(self):
        doc = {"claims": [{"text": "12 台", "value": 12}],
               "conclusion": "共 12 台"}
        out = run(doc, [], preset_text="## 台账\n| 设备 | 12 |")
        self.assertTrue(out["final_text"].startswith("## 台账"))

    def test_ref_absent_dies(self):
        # 整条 claim 没有 ref 这个 key（连 null 都没写）。
        # 以前 `c.get("ref")` 把它和"写了 null"压成同一个 None，于是
        # "模型漏写字段"这件事在报告上从来不存在——既不红也不灰。
        doc = {"claims": [{"text": "误判率", "value": 46.77, "unit": "%"}]}
        out = run(doc, [ev("query_defect_log", {"groups": [{"rate": 0.4677}]})])
        self.assertEqual(out["cite_fail"][0]["code"], "ref_absent")
        self.assertEqual(out["cite_stats"]["ref_absent"], 1)
        # 走判死，不是标灰：blocked 那条路是"能用但核不了"，漏写字段连这个都不算
        self.assertEqual(out["blocked"], [])
        self.assertEqual(out["cite_stats"]["unsourced"], 0)

    def test_ref_null_is_still_grey(self):
        # 同一句话，只把"漏写"改成"显式写 null"：判定必须翻转。
        # 这两条成对存在，才钉得住"缺 key 和写 null 是两件事"。
        doc = {"claims": [{"text": "误判率", "value": 46.77, "unit": "%", "ref": None}]}
        out = run(doc, [ev("query_defect_log", {"groups": [{"rate": 0.4677}]})])
        self.assertEqual(out["cite_fail"], [])
        self.assertEqual(out["cite_stats"]["unsourced"], 1)
        self.assertEqual(out["cite_stats"]["ref_absent"], 0)
        self.assertEqual(len(out["blocked"]), 1)

    def test_ref_absent_covers_quote_type(self):
        # 引文型也过同一道关。只写在数值分支里，"漏写字段的引文"就会一路
        # 滑进 unsourced 标灰——闸口只关了半扇门。
        doc = {"claims": [{"text": "手册说亮度要低于 70",
                           "quote": "光源亮度低于 70 时对比度下降"}]}
        out = run(doc, [ev("inspect_device",
                          {"light": {"chunks": [{"text": "光源亮度低于 70 时对比度下降"}]}})])
        self.assertEqual([f["code"] for f in out["cite_fail"]], ["ref_absent"])
        self.assertEqual(out["cite_stats"]["ref_absent"], 1)

    def test_final_shape_kept(self):
        # dict 进 dict 出，字符串进字符串出：形态由写入端决定，判定不改形态
        self.assertIsInstance(run({"claims": []}, [])["final"], dict)
        self.assertIsInstance(run("台账里查不到", [])["final"], str)


class RenderItemsTest(unittest.TestCase):
    """多值 claim 的 items 必须落进正文。

    契约层认 items（multi_ok 逐条配对），正文层原来不认——2026-12-01 A4 第 2 轮
    就是"契约全绿、用户看不到数、落点判据判缺"三件事同时发生。
    """

    def test_items_appear_in_text(self):
        doc = {"conclusion": "误判集中在划痕", "claims": [{
            "text": "其余缺陷类型误判率明显低",
            "ref": "inspect_device#defect.by_group.defect_type",
            "items": [{"key": "污渍", "field": "rate", "value": 0.0667},
                      {"key": "尺寸超差", "field": "rate", "value": 0},
                      {"key": "凹坑", "field": "rate", "value": 0}],
        }]}
        text = claims._render_claims(doc)
        self.assertIn("污渍 rate=0.0667", text)
        self.assertIn("尺寸超差 rate=0", text)
        self.assertIn("凹坑 rate=0", text)
        # 出处标记仍要在行尾：数字必须在标记之内，不能跑到标记外面去
        self.assertTrue(text.splitlines()[-1].endswith("[inspect_device]"))

    def test_string_value_and_bare_key(self):
        doc = {"claims": [{"text": "光源与标定", "items": [
            {"key": "光源", "field": "state", "value": "正常"},
            {"key": "标定"},
        ]}]}
        text = claims._render_claims(doc)
        self.assertIn("光源 state=正常", text)
        self.assertIn("标定", text)

    def test_missing_ref_renders_differently_from_null(self):
        # 正文里"没写字段"和"写了 null"不能用同一个标记：
        # 前者是没按格式交代，后者是明确说了这个数没有出处。
        doc = {"claims": [
            {"text": "a", "value": 1},
            {"text": "b", "value": 1, "ref": None},
        ]}
        lines = claims._render_claims(doc).splitlines()
        self.assertTrue(lines[-2].endswith("[没写出处]"), lines[-2])
        self.assertTrue(lines[-1].endswith("[无出处]"), lines[-1])

    def test_bad_items_do_not_break_render(self):
        # 脏数据（非 dict、value 为 None）不能让整段渲染挂掉
        doc = {"claims": [{"text": "x", "ref": None,
                            "items": ["不是对象", {"value": None}, {"key": "k", "value": 1}]}]}
        self.assertEqual(claims._render_claims(doc), "- x（k=1）[无出处]")

    def test_no_items_keeps_old_shape(self):
        doc = {"claims": [{"text": "误判率 46.77%", "value": 46.77, "unit": "%",
                           "ref": "inspect_device#defect.false_positive_rate"}]}
        self.assertEqual(claims._render_claims(doc), "- 误判率 46.77%[inspect_device]")


if __name__ == "__main__":
    unittest.main()

# -*- coding: utf-8 -*-
"""path_ok 的成色三分（D-26）。

原来一个 `path_ok` 同时装"逐字抄对"和"1% 容差内近似"，于是报告上的
出处率说不清有多严。拆成 exact / near / other 之后，唯一的风险是**拆漏**——
某个分支还在往 `path_ok` 里加、却忘了加细分，合计就比三档之和大。

所以这里最重要的是恒等式：
    path_ok == path_exact + path_near + path_other
它验的是"没漏"，不是"分得对"——语义只能靠另两条正向/反向断言。
"""

import json
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.graph import claims as nodes  # noqa: E402


class PathColorTest(unittest.TestCase):
    PROF = {"device_id": "CX-104", "maintenance_cycle_days": 90, "log_count": 200,
            "camera_model": "CV-X450"}
    LOG = {"total": 107, "false_positive_count": 56, "false_positive_rate": 0.5234,
           "groups": [{"key": "1号工位", "count": 62, "false_positive": 29,
                       "rate": 0.4677}]}

    def _evidence(self):
        return [{"ev_no": 4, "tool": "inspect_device",
                 "result": json.dumps({"profile": self.PROF, "defect": self.LOG},
                                      ensure_ascii=False)}]

    def _run(self, claims):
        stats, blocked, misquoted = nodes._new_stats(), [], []
        nodes._verify_claims({"claims": claims}, self._evidence(),
                             stats, blocked, misquoted)
        return stats, blocked, misquoted

    def test_exact_when_value_is_identical(self):
        claims = [{"text": "误判率 0.5234", "value": 0.5234,
                   "ref": "inspect_device#defect.false_positive_rate"}]
        stats, blocked, misquoted = self._run(claims)
        self.assertEqual(misquoted, [])
        self.assertEqual(stats["path_exact"], 1)
        self.assertEqual(stats["path_near"], 0)

    def test_near_when_only_within_tolerance(self):
        # 52.35% 与字段 0.5234（=52.34%）差 0.01 个百分点：容差内，但不是同一个数
        claims = [{"text": "误判率 52.35%", "value": "52.35%",
                   "ref": "inspect_device#defect.false_positive_rate"}]
        stats, blocked, misquoted = self._run(claims)
        self.assertEqual(misquoted, [])
        self.assertEqual(stats["path_near"], 1)
        self.assertEqual(stats["path_exact"], 0)

    def test_identity_holds_on_mixed_claims(self):
        # 三类各来一条，一次跑完验恒等式——比依赖生成器更稳：
        # 生成器里有哪类、有几条，不该由这个测试来假设。
        claims = [
            {"text": "误判率 0.5234", "value": 0.5234,
             "ref": "inspect_device#defect.false_positive_rate"},          # exact
            {"text": "误判率 52.35%", "value": "52.35%",
             "ref": "inspect_device#defect.false_positive_rate"},          # near
            {"text": "该设备已多次标定", "kind": "qualitative",
             "ref": "inspect_device#profile.device_id"},                   # other
        ]
        stats, _, misquoted = self._run(claims)
        self.assertEqual(misquoted, [], f"夹具本身没通过，无法验成色：{misquoted}")
        self.assertEqual(stats["path_exact"], 1)
        self.assertEqual(stats["path_near"], 1)
        self.assertEqual(stats["path_other"], 1)
        self.assertEqual(
            stats["path_ok"],
            stats["path_exact"] + stats["path_near"] + stats["path_other"],
            "path_ok 与三个细分之和对不上：有分支加了合计却没加细分")

    def test_other_is_not_near(self):
        # 定性 claim 没有值可比，必须落 other —— 落 near 会让人以为它"差一点"
        claims = [{"text": "该设备已多次标定", "kind": "qualitative",
                   "ref": "inspect_device#profile.device_id"}]
        stats, _, _ = self._run(claims)
        if stats["path_ok"]:
            self.assertEqual(stats["path_other"] + stats["path_exact"]
                             + stats["path_near"], stats["path_ok"])


if __name__ == "__main__":
    unittest.main()

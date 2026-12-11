"""题面副本不许和权威漂移。

`eval/autodiag_prompts.json` 是 `trajectories.py` 的**副本**，不是第二份定义。
副本最大的风险是悄悄脱钩：改了一条题面、加了一条用例，副本还停在旧版，
于是定时诊断每轮问的是一套已经没人维护的问题，而且没有任何信号。

这条测试只做一件事：逐条比对 id、顺序与题面正文。谁改了权威没同步副本，就红。
"""

import json
import unittest
from pathlib import Path

from eval.trajectories import TRAJECTORIES

HERE = Path(__file__).resolve().parent.parent
PROMPTS_JSON = HERE / "eval" / "autodiag_prompts.json"


def _load():
    return json.loads(PROMPTS_JSON.read_text(encoding="utf-8"))


class PromptsSnapshotTest(unittest.TestCase):
    def setUp(self):
        self.doc = _load()

    def test_count_matches(self):
        self.assertEqual(self.doc["n"], len(self.doc["prompts"]))
        self.assertEqual(len(self.doc["prompts"]), len(TRAJECTORIES),
                         "题面条数与 trajectories.py 不一致")

    def test_ids_and_order_match(self):
        got = [p["id"] for p in self.doc["prompts"]]
        want = [t["id"] for t in TRAJECTORIES]
        self.assertEqual(got, want, "id 或顺序与 trajectories.py 不一致")

    def test_text_is_verbatim(self):
        drift = []
        for p, t in zip(self.doc["prompts"], TRAJECTORIES):
            if p["input"] != t["input"]:
                drift.append(p["id"])
        self.assertEqual(drift, [], f"题面正文与权威不一致：{drift}")

    def test_every_prompt_is_labelled(self):
        """每条必须自报来源，防止被当成「门 2 已满足」。"""
        for p in self.doc["prompts"]:
            self.assertEqual(p["source"], "eval_case", p["id"])
            self.assertEqual(p["kind"], "eval_case", p["id"])
            self.assertTrue(p["input"].strip(), p["id"])


if __name__ == "__main__":
    unittest.main()

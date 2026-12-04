"""D-75（J 批）：prompt 独立成文件的搬家契约。

五条必须钉住的事：
1. 文本逐字未改（sha256 与搬移前一致）——搬丢了句子，这里先红；
2. nodes 是 re-export，不是复制——两份定义就是两份事实，会漂；
3. nodes.py 里不许再留第二份常量定义；
4. prompts.py 仍在 BEHAVIOR_FILES 内——抽文件 ≠ 抽离行为轴；
5. prompt_hash 覆盖的文件必须 ⊆ 行为轴覆盖的文件——这是"不豁免"的机器表达。
"""
import hashlib
import inspect
import unittest

from app import meta
from app.graph import nodes, prompts


class PromptRelocationTest(unittest.TestCase):
    # 搬移前从 nodes.py 用 ast 取出常量值算出的 sha256 前 12 位。
    # 这三个数一旦对不上，说明文本被改过——搬家只许搬位置。
    EXPECT = {
        "SYSTEM_PROMPT": "a9b43d34e51d",
        "UNDERSTAND_PROMPT": "1fd5528f0cc4",
        "KNOWLEDGE_PROMPT": "1c16612b6959",
    }

    def test_text_is_byte_identical_after_move(self):
        for name, sha in self.EXPECT.items():
            val = getattr(prompts, name)
            got = hashlib.sha256(val.encode("utf-8")).hexdigest()[:12]
            self.assertEqual(got, sha, f"{name} 文本被改动了——搬家只许搬位置")

    def test_nodes_reexports_same_object(self):
        self.assertIs(nodes.SYSTEM_PROMPT, prompts.SYSTEM_PROMPT)
        self.assertIs(nodes.UNDERSTAND_PROMPT, prompts.UNDERSTAND_PROMPT)
        self.assertIs(nodes.KNOWLEDGE_PROMPT, prompts.KNOWLEDGE_PROMPT)

    def test_no_prompt_constant_left_in_nodes(self):
        src = inspect.getsource(nodes)
        for name in self.EXPECT:
            self.assertNotIn(f'{name} = """', src,
                             f"nodes.py 里又出现 {name} 定义——两份事实必然漂")

    def test_prompts_file_still_in_behavior_axis(self):
        self.assertIn("app/graph/prompts.py", meta.BEHAVIOR_FILES,
                      "prompt 被抽出行为轴：改 prompt 将不再改 code_hash，这是静默")

    def test_prompt_files_subset_of_behavior_files(self):
        for f in meta.PROMPT_FILES:
            self.assertIn(f, meta.BEHAVIOR_FILES,
                          "prompt_hash 覆盖了不在行为轴里的文件")

    def test_stamp_exposes_prompt_hash(self):
        # stamp() 是 /health 与报告 meta 的共同来源。这一轴只在这里算、不在
        # stamp 里露面，报告层就会悄悄少一根（本轮真发生过：eval 侧漏取）。
        s = meta.stamp()
        self.assertIn("prompt_hash", s, "stamp() 没吐 prompt_hash，报告里也存不下来")
        self.assertRegex(s["prompt_hash"], r"^[0-9a-f]{12}$")
        # 必须是诊断轴，不许是可比较性轴。要核的是 eval 侧那两张真值表——
        # 第一版写成 getattr(meta, "REQUIRED_AXES", ()) 是空断言：meta 里根本没有
        # 这个常量，getattr 拿到默认值 ()，永远通过。断言指向不存在的对象＝没有闸。
        from eval import run_eval, trials
        self.assertNotIn("prompt_hash", run_eval.REQUIRED_AXES,
                         "进了可比性轴：改一次 prompt 就能单独宣布基线不可比")
        self.assertNotIn("prompt_hash", trials.AXES,
                         "进了横比轴：旧报告缺这个字段会被判不可比")


if __name__ == "__main__":
    unittest.main()

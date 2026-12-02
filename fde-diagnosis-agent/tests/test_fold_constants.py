# -*- coding: utf-8 -*-
"""两个折叠常量的约束：注释里写的比例，必须是可执行的。

背景（D-16，2026-12-02）
    `KEEP_RAW_TOOL_RESULTS = 6` 的依据是"12 步里保住前 6 条不同参数的调用"，
    `CTX_VISIBLE_TURNS = 2` 的依据是"当前轮 + 上一轮"。

    两条依据都是**相对**别的数成立的，但原来只是一句注释。
    把 MAX_STEPS 改成 20 时，没人会记得回来重测折叠位置，代码也不会报错——
    保留条数还是 6，比例从 50% 掉到 30%，"实测折中"变成"过早折叠"，
    而所有指标全绿。

    注释不会红，代码会。所以把"1:2"这条关系钉成断言。
"""

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.graph.io import CTX_VISIBLE_TURNS, KEEP_RAW_TOOL_RESULTS, MAX_CTX_TURNS
from app.graph.policy import MAX_STEPS


class FoldConstantsTest(unittest.TestCase):

    def test_keep_is_half_of_max_steps(self):
        self.assertEqual(
            KEEP_RAW_TOOL_RESULTS * 2, MAX_STEPS,
            "KEEP_RAW_TOOL_RESULTS=%d 与 MAX_STEPS=%d 不再是 1:2。"
            "改步数必须重测折叠位置，再同步改这个常量——"
            "只改一边，「12 步保 6 条」的实测依据就静默失效了。"
            % (KEEP_RAW_TOOL_RESULTS, MAX_STEPS),
        )

    def test_keep_never_reaches_max_steps(self):
        # 保留条数 >= 总步数时折叠永不触发，这一整块逻辑变成死代码。
        self.assertLess(KEEP_RAW_TOOL_RESULTS, MAX_STEPS,
                        "保留条数不小于总步数，折叠永不触发")

    def test_ctx_window_has_one_value(self):
        # 兼容别名与主常量必须同步：两处窗口不一致 = 引用整体落空。
        self.assertEqual(CTX_VISIBLE_TURNS, MAX_CTX_TURNS,
                         "兼容别名 MAX_CTX_TURNS 与 CTX_VISIBLE_TURNS 分叉")


if __name__ == "__main__":
    unittest.main()

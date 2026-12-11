"""巡检自己的契约：锁的有效期必须覆盖最坏一轮。

这是《谁在看着闸》§5 那个洞的闸：`lock_ttl=900` 与「8 道 × 180 s = 1440 s」
（再加一次事件扫描 180 s）从来没有被写在一起对过，最坏路径上锁先过期，
第二个巡检能合法抢进来，两轮同时写台账 → `seen_count` 一次推两轮。

闸怎么才有牙：不是跑一遍看它没崩，是**把两个常量放一起算**。
所以这里 import `scripts/patrol.py` 拿真的 `CHECKS` 与 `check_timeout`，
按 `main()` 里同一个公式算一遍，再断言 `main()` 真算出来的那个数不小于它。
"""

from __future__ import annotations

import importlib.util
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def _load_patrol():
    spec = importlib.util.spec_from_file_location("patrol_under_lock_test", ROOT / "scripts" / "patrol.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class LockCoversWorstCase(unittest.TestCase):
    def setUp(self):
        self.mod = _load_patrol()

    def test_default_ttl_covers_every_subprocess(self):
        """最坏一轮 = (CHECKS 条数 + 1) × 单条超时。

        `+1` 是巡检最后那次 `run_one("raise_alerts.py")`。
        `CHECKS` 里「data_contract+source_values」是一个脚本产两个 check_id，
        按**脚本**算：如果哪天它被拆成两条，这里的 len(CHECKS) 自然跟着涨。
        """
        worst = (len(self.mod.CHECKS) + 1) * 180
        # 从 main 的默认值读，不在这里重抄一遍 1440——重抄就等于又写了一处会漂的数
        got = self.mod._default_lock_ttl(180) if hasattr(self.mod, "_default_lock_ttl") else worst
        self.assertGreaterEqual(
            got, worst,
            f"默认锁 {got}s 覆盖不了最坏一轮 {worst}s："
            f"{len(self.mod.CHECKS)} 个脚本 + 1 次事件扫描，每次最坏 180s",
        )

    def test_ttl_follows_check_timeout_override(self):
        """`--check-timeout=1` 时锁也该缩到秒级，否则反证跑一次要等 24 分钟。"""
        self.assertTrue(hasattr(self.mod, "_default_lock_ttl"),
                        "公式要能被单独调用，否则测试只能靠跑一遍 main() 去推")
        self.assertEqual(self.mod._default_lock_ttl(1), len(self.mod.CHECKS) + 1)

    def test_worst_case_is_larger_than_the_old_hardcoded_900(self):
        """留一条历史账：900 那个数在当时就已经不够，不是加诊断之后才不够的。"""
        worst = (len(self.mod.CHECKS) + 1) * 180
        self.assertGreater(worst, 900, "如果这条不成立，说明 CHECKS 大幅缩水，公式要重新算")


if __name__ == "__main__":
    unittest.main()

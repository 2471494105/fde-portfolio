# -*- coding: utf-8 -*-
"""`ds_delete`（删除传导）这一节的接线与反例。

为什么这一节要临时 schema，而不是直接跑 fde_sandbox
----------------------------------------------------
它一进门就 `TRUNCATE stg_devices / stg_device_state / stg_delete_log`，
跑的是本机那个沙箱库 —— 也就是说：**谁跑它，谁就把别人的现场清了**。
所以「这一节能不能红」过去只能靠人手工看屏幕，测试根本不敢碰。
现在入口认 `--dsn=`，夹具开一个临时 schema、跑完连 schema 一起删，
`fde_sandbox` 一行都不动。

六条边界，每条对应一个真会犯的错
--------------------------------
① 干净夹具整轮退 0。没有这条，后面五条红说明不了任何事。
② 阈值被改成 1（`ABSENT_CONFIRM` 失效）→ 第 [2] 步就删。一次分页超时就误删整批。
③ 保护集反查坏掉（工单不造了）→ 有未闭环工单的设备被删。悬空引用。
④ 骤降护栏被摘（`MIN_SNAPSHOT_RATIO=0`）→ 上游返回空表时按规则跑就是全删。
⑤ 指纹列漏一列 → 「内容变了却判没变」，没有症状，只有这条能抓。
⑥ 判定不写审计 → 删了是谁删的、为什么，问不出来。

一条顺带修掉的盲区：`del_table_columns` 原来写死 `table_schema='public'`，
夹具把表建在自己的 schema 里，于是「表内业务列 0 个、未纳入 0 个」——
指纹漏列的判据在夹具里变成装饰。改成 `current_schema()` 之后，
⑤ 才真的能红（默认 search_path 下行为不变）。
"""

import contextlib
import sys
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import check_sync as cs  # noqa: E402
import pgfix  # noqa: E402

DATA = Path(__file__).resolve().parents[1] / "data"


@contextlib.contextmanager
def _fixture(hint="dsdel"):
    """删除传导要的四张表：工单（保护集反查的来源）+ 落地表 + 两张状态表。"""
    with pgfix.make_schema(hint) as fx:
        pgfix.apply_sql(fx, DATA / "schema.sql", DATA / "sandbox" / "staging.sql",
                        DATA / "sandbox" / "delete_sync.sql")
        yield fx


def _run(fx):
    return pgfix.call(cs.del_main, f"--dsn={fx.dsn}")


class DeleteSection(unittest.TestCase):

    def test_clean_fixture_is_green(self):
        """① 先证明这一节能绿：后面五条红才有意义。"""
        with _fixture() as fx:
            code, out = _run(fx)
        self.assertEqual(code, 0, out[-2000:])
        self.assertIn("十二步的不变量全过", out)
        # 三个方向各自发生过：只有一个数字有来源，才谈得上「覆盖了三方向」
        self.assertIn("三个方向：新增 6 条（首轮基线 5 + 后续 1） / 更新 1 条 / 删除 2 条", out)
        # 骤降轮的护栏只在中间态可见，所以单独打一次；这里钉住那个数
        self.assertIn("骤降轮 [7] 当时的活跃台数：4 台", out)
        # 指纹列对得上表结构（夹具里是 8 个业务列，全部纳入了）
        self.assertIn("表内业务列 8 个，未纳入 0 个", out)

    def test_threshold_one_deletes_on_first_absence(self):
        """② 阈值失效：第一次缺席就删。"""
        real = cs.plan_deletes

        def eager(local_ids, snapshot_ids, **kw):
            kw["threshold"] = 1
            return real(local_ids, snapshot_ids, **kw)

        with _fixture() as fx, mock.patch.object(cs, "plan_deletes", eager):
            code, out = _run(fx)
        self.assertEqual(code, 1, out[-2000:])
        self.assertIn("首次缺席就删了", out)

    def test_protection_source_broken_lets_it_delete(self):
        """③ 保护集反查坏掉：有未闭环工单的设备被删（悬空引用）。"""
        with _fixture() as fx, mock.patch.object(cs, "ensure_order_fixtures", lambda conn: None):
            code, out = _run(fx)
        self.assertEqual(code, 1, out[-2000:])
        # 删在 [6a] 还是 [6b] 取决于缺席计数，判据报的是同一句话——所以只钉那句话，
        # 不钉标签（钉了就成了对「第几次缺席才删」的第二个真相来源）。
        self.assertIn("有未闭环工单的设备被删了", out)
        self.assertIn("没进保护集", out)

    def test_snapshot_drop_guard_off_deletes_whole_batch(self):
        """④ 骤降护栏摘掉：上游返回空表时照规则跑就是全删。"""
        real = cs.plan_deletes

        def no_guard(local_ids, snapshot_ids, **kw):
            kw["min_ratio"] = 0.0
            return real(local_ids, snapshot_ids, **kw)

        with _fixture() as fx, mock.patch.object(cs, "plan_deletes", no_guard):
            code, out = _run(fx)
        self.assertEqual(code, 1, out[-2000:])
        self.assertIn("[7] 快照骤降没有整轮拒绝", out)

    def test_missing_fingerprint_column_is_red(self):
        """⑤ 指纹少一列：内容变了却判没变，没有任何症状。"""
        partial = tuple(c for c in cs.CONTENT_COLS if c != "light_model")
        with _fixture() as fx, mock.patch.object(cs, "CONTENT_COLS", partial):
            code, out = _run(fx)
        self.assertEqual(code, 1, out[-2000:])
        self.assertIn("内容指纹没纳入 light_model", out)

    def test_decision_without_audit_row_is_red(self):
        """⑥ 判定不留痕：删了谁、为什么，事后问不出来。"""
        real_apply = cs.apply

        def apply_but_drop_audit(conn, result, snapshot=None):
            real_apply(conn, result, snapshot=snapshot)
            # 只丢一类动作的留痕：真删的那几条没有账，其余还在——比「一条不写」更像真事故
            conn.execute("DELETE FROM stg_delete_log WHERE action = 'soft_delete'")
            conn.commit()

        with _fixture() as fx, mock.patch.object(cs, "apply", apply_but_drop_audit):
            code, out = _run(fx)
        self.assertEqual(code, 1, out[-2000:])
        self.assertIn("有判定没留痕", out)


if __name__ == "__main__":
    unittest.main()

"""字段归属闸的解析器：它自己不能瞎。

`scripts/check_state_fields.py` 判的是真文件，所以它的判据一旦读错，
结果要么永远绿（读不到就 return 空集）、要么误报一片。这里用内联源码
把四种"读法"钉住，不碰真实 state.py——真实文件由闸自己在 CI 里读。

反证：把 `_written_keys` 里跳过 `**unpack` 的那个 `isinstance(k, ast.Constant)`
判断去掉，`test_unpack_is_not_a_key` 立刻红（unpack 的 key 是 None）。
"""

import ast
import unittest
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from scripts.check_state_fields import (  # noqa: E402
    _ann_is_annotated,
    _dict_keys,
    _init_keys,
    _state_fields,
    _written_keys,
)


STATE_SRC = '''
from typing import Annotated, TypedDict

def _add(a, b):
    return list(a or []) + list(b or [])

RESET_EACH_TURN = {
    "steps": 0,
    "blocked": [],
}

class State(TypedDict, total=False):
    steps: int
    messages: Annotated[list, _add]
    device_id: str
    intent: typing.Annotated[str, _add]
'''


class StateFieldsParserTest(unittest.TestCase):

    def test_fields_and_reducer_flag(self):
        fields, err = _state_fields(STATE_SRC)
        self.assertEqual(err, [])
        self.assertEqual(set(fields), {"steps", "messages", "device_id", "intent"})
        self.assertTrue(fields["messages"], "带 Annotated 的字段必须被认成 reducer")
        self.assertTrue(fields["intent"], "typing.Annotated 的写法也要认")
        self.assertFalse(fields["steps"])
        self.assertFalse(fields["device_id"])

    def test_state_class_missing_is_reported_not_silently_empty(self):
        """读不到 class State 必须报错，不能返回空 dict 当"没有字段要查"。

        空集会让"每个字段都有归属"这件事平凡成立——一条永远绿的闸。
        """
        fields, err = _state_fields("x = 1\n")
        self.assertEqual(fields, {})
        self.assertTrue(err, "找不到 State 时必须给出一条问题，否则闸会永远绿")

    def test_reset_table_keys(self):
        keys, err = _dict_keys(STATE_SRC, "RESET_EACH_TURN")
        self.assertEqual(err, [])
        self.assertEqual(keys, {"steps", "blocked"})

    def test_written_keys_counts_dict_literals_and_assignments(self):
        src = '''
def understand(state):
    out = {}
    out["intent"] = state.get("x")
    return {
        "intent_conf": 0.5,
        **fresh_reset_values(),
    }
'''
        path = Path(self._tmp(src))
        try:
            keys, err = _written_keys(path, "understand")
        finally:
            path.unlink()
        self.assertEqual(err, [])
        self.assertEqual(keys, {"intent", "intent_conf"},
                         "dict 字面量键与 x[\"k\"]= 赋值都要算；**unpack 不算")

    def test_unpack_is_not_a_key(self):
        """`**fresh_reset_values()` 的 key 在 AST 里是 None。

        它属于 RESET_EACH_TURN 的账，不属于这个函数的账。算进来会让
        "登记了但没写"那条判据永远不红——因为 unpack 把表里所有键都盖住了。
        """
        src = 'def intake(state):\n    return {**fresh_reset_values(), "device_id": ""}\n'
        path = Path(self._tmp(src))
        try:
            keys, _ = _written_keys(path, "intake")
        finally:
            path.unlink()
        self.assertEqual(keys, {"device_id"})

    def test_missing_function_is_reported(self):
        path = Path(self._tmp("def other(state):\n    return {}\n"))
        try:
            keys, err = _written_keys(path, "understand")
        finally:
            path.unlink()
        self.assertEqual(keys, set())
        self.assertTrue(err, "找不到写入函数必须报错——登记了一个不存在的人")

    def test_init_literal_is_read(self):
        src = '''
def run(user_msg, thread_id=None):
    init = {"user_msg": user_msg}
    return init
'''
        path = Path(self._tmp(src))
        try:
            keys, err = _init_keys(path)
        finally:
            path.unlink()
        self.assertEqual(err, [])
        self.assertEqual(keys, {"user_msg"})

    def test_ann_is_annotated_variants(self):
        ok = ast.parse("x: Annotated[int, f]").body[0].annotation
        ok2 = ast.parse("x: typing.Annotated[int, f]").body[0].annotation
        bad = ast.parse("x: list[int]").body[0].annotation
        self.assertTrue(_ann_is_annotated(ok))
        self.assertTrue(_ann_is_annotated(ok2))
        self.assertFalse(_ann_is_annotated(bad))

    # ---- helpers ------------------------------------------------------
    def _tmp(self, src: str) -> str:
        import tempfile
        fd, p = tempfile.mkstemp(suffix=".py")
        with open(fd, "w", encoding="utf-8") as f:
            f.write(src)
        return p


if __name__ == "__main__":
    unittest.main()

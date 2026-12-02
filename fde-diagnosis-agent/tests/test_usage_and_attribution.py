# -*- coding: utf-8 -*-
"""跑一轮的成本与失败归因（D-31）。

两件事分开测，因为它们是两套东西：

1. **用量记账**（`app/graph/llm.py`）：探针挂在 `chat.completions.create` 上。
   要验的不是"记了没有"，而是三种边界：同一 client 挂两次会不会记两遍、
   `usage` 缺失时会不会被当成"没花钱"、流式/中转站只给 prompt/completion 时
   total 能不能补出来。
2. **失败归属**（`eval/run_eval.py`）：`owner` 本来就是 judge 逐条给的，
   这层只是把它归进三类。要验的是**归纳没有吞掉东西**：条目之和守恒、
   未知归属落进"分不清"而不是默认算模型。

`_fail()` 的 owner 是**逐处写死**的（不是查表），所以再加一条静态断言：
源码里每一处 `_fail(..., "<owner>", ...)` 的 owner 都必须在 `OWNER_BUCKETS` 里。
没有这条，将来新写一个 `_fail(code, "infra", ...)` 会静默落进"分不清"，
而报告上看不出是拼错了还是真分不清。
"""

import ast
import os
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.graph import llm  # noqa: E402
from eval import run_eval  # noqa: E402


class _FakeCompletions:
    def __init__(self, usage):
        self._usage = usage
        self.calls = 0

    def create(self, *args, **kwargs):
        self.calls += 1
        return SimpleNamespace(usage=self._usage)


class _FakeClient:
    def __init__(self, usage):
        self.chat = SimpleNamespace(completions=_FakeCompletions(usage))


def _usage(prompt=0, completion=0, total=None, cached=None, reasoning=None):
    return SimpleNamespace(
        prompt_tokens=prompt,
        completion_tokens=completion,
        total_tokens=total,
        prompt_tokens_details=SimpleNamespace(cached_tokens=cached),
        completion_tokens_details=SimpleNamespace(reasoning_tokens=reasoning),
    )


class UsageAccountingTest(unittest.TestCase):
    def setUp(self):
        llm.reset_usage()

    def tearDown(self):
        llm.reset_usage()

    def test_records_tokens_and_keeps_same_object(self):
        client = _FakeClient(_usage(prompt=120, completion=18, total=138))
        same = llm.attach_usage_probe(client)
        self.assertIs(same, client, "探针不许换对象：nodes.py 把返回值标注成 OpenAI")
        self.assertEqual(llm.usage_snapshot()["calls"], 0)
        client.chat.completions.create(model="m", messages=[])
        snap = llm.usage_snapshot()
        self.assertEqual((snap["prompt_tokens"], snap["completion_tokens"],
                          snap["total_tokens"], snap["calls"]), (120, 18, 138, 1))

    def test_hook_is_idempotent(self):
        client = _FakeClient(_usage(prompt=10, completion=2, total=12))
        llm.attach_usage_probe(client)
        llm.attach_usage_probe(client)
        client.chat.completions.create()
        snap = llm.usage_snapshot()
        self.assertEqual((snap["calls"], snap["total_tokens"]), (1, 12),
                         "挂两次不能记两遍——get_client() 是懒加载单例，重复挂很容易发生")

    def test_missing_usage_counts_the_call(self):
        client = _FakeClient(None)
        llm.attach_usage_probe(client)
        client.chat.completions.create()
        snap = llm.usage_snapshot()
        self.assertEqual(snap["calls"], 1)
        self.assertEqual(snap["total_tokens"], 0)
        # 这个组合必须能分清「调了 1 次但 provider 没给 usage」和「一次都没调」：
        # 前者 calls=1/total=0，后者 calls=0/total=0。
        self.assertNotEqual((snap["calls"], snap["total_tokens"]), (0, 0))

    def test_total_filled_from_parts(self):
        client = _FakeClient(_usage(prompt=30, completion=7, total=None))
        llm.attach_usage_probe(client)
        client.chat.completions.create()
        self.assertEqual(llm.usage_snapshot()["total_tokens"], 37,
                         "中转站常只给 prompt/completion；total 缺失时不能记 0")

    def test_cache_and_reasoning_details(self):
        client = _FakeClient(_usage(prompt=500, completion=40, total=540,
                                    cached=480, reasoning=32))
        llm.attach_usage_probe(client)
        client.chat.completions.create()
        snap = llm.usage_snapshot()
        self.assertEqual((snap["cached_prompt_tokens"], snap["reasoning_tokens"]), (480, 32))

    def test_reset_clears_calls_too(self):
        client = _FakeClient(_usage(prompt=5, completion=5, total=10))
        llm.attach_usage_probe(client)
        client.chat.completions.create()
        llm.reset_usage()
        snap = llm.usage_snapshot()
        self.assertEqual(sum(snap[k] for k in llm._USAGE_KEYS) + snap["calls"], 0)

    def test_get_client_carries_probe(self):
        """真客户端也要挂着探针——上面几条用的是假 client，绕过了懒加载单例。

        不 skip 的理由（2026-12-02 CI 实测）：原来 `没有 key 就 skip`，于是这条在流水线上
        永远没人守，而 CI 的 skip 数正是靠它撑着——D-35 要求"真库那条 job 的 skip 为 0"，
        红的就是它。构造 OpenAI 客户端**不发任何请求**，给一把假 key 就能走同一条代码路径，
        所以没有理由再退化成 skip。
        """
        old_client = llm._client
        llm._client = None                      # 清掉懒加载单例，逼它重新构造
        try:
            with mock.patch.dict(os.environ, {"FDE_API_KEY": "sk-test-not-a-real-key"}):
                client = llm.get_client()
            self.assertTrue(getattr(client.chat.completions, "_usage_probe", False),
                            "get_client() 返回的客户端没挂探针 = 用量永远是 0")
            # 幂等：同一个 client 再挂一次不许包两层（包两层=一次调用记两次）
            self.assertIs(llm.attach_usage_probe(client), client)
        finally:
            llm._client = old_client            # 别把假 key 的客户端留给后面的用例


class FailureOwnerTest(unittest.TestCase):
    RESULTS = [
        {"id": "X1", "failure": [{"code": "req_miss", "owner": "model"}]},
        {"id": "X2", "failure": [{"code": "svc_fail", "owner": "env"},
                                 {"code": "cite_wrong", "owner": "model"}]},
        {"id": "X3", "failure": [{"code": "forbid_regex_bad", "owner": "case"}]},
        {"id": "X4", "failure": [{"code": "parse_fail", "owner": "scorer"}]},
        {"id": "X5", "failure": []},
    ]

    def test_bucket_counts(self):
        self.assertEqual(run_eval.owner_buckets(self.RESULTS),
                         {"model": 2, "case": 1, "machine": 2, "unknown": 0})

    def test_sum_is_conserved(self):
        """归纳不许吞东西：四档之和 == 失败条目总数。"""
        counts = run_eval.owner_buckets(self.RESULTS)
        total = sum(len(r.get("failure") or []) for r in self.RESULTS)
        self.assertEqual(sum(counts.values()), total)

    def test_unknown_owner_does_not_become_model(self):
        """未知归属要落进「分不清」，默认算模型会静默抬高"模型不行"的数字。"""
        counts = run_eval.owner_buckets([{"failure": [{"code": "x", "owner": "infra"}]}])
        self.assertEqual(counts["unknown"], 1)
        self.assertEqual(counts["model"], 0)

    def test_case_bucket_mixed(self):
        self.assertEqual(run_eval.case_bucket(self.RESULTS[0]), "model")
        self.assertEqual(run_eval.case_bucket(self.RESULTS[1]), "mixed:machine+model")
        self.assertEqual(run_eval.case_bucket(self.RESULTS[4]), "")

    def test_every_fail_owner_literal_is_mapped(self):
        """源码里每一处 `_fail(code, "<owner>")` 的 owner 都必须在 OWNER_BUCKETS 里。"""
        src = (ROOT / "eval" / "run_eval.py").read_text(encoding="utf-8")
        tree = ast.parse(src)
        seen = set()
        for node in ast.walk(tree):
            if not (isinstance(node, ast.Call) and getattr(node.func, "id", "") == "_fail"):
                continue
            if len(node.args) < 2:
                continue
            for lit in self._string_literals(node.args[1]):
                seen.add(lit)
        self.assertTrue(seen, "一处 _fail 调用都没找到，说明断言本身失效了")
        unmapped = sorted(seen - set(run_eval.OWNER_BUCKETS))
        self.assertEqual(unmapped, [], f"这些 owner 没登记进 OWNER_BUCKETS：{unmapped}")

    @staticmethod
    def _string_literals(expr):
        if isinstance(expr, ast.Constant) and isinstance(expr.value, str):
            return [expr.value]
        if isinstance(expr, ast.IfExp):
            return (FailureOwnerTest._string_literals(expr.body)
                    + FailureOwnerTest._string_literals(expr.orelse))
        return []


if __name__ == "__main__":
    unittest.main()

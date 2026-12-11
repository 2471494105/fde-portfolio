"""过渡期兼容层：实现已按 DOC-152 拆到 `contract`（形状/常量）与 `judge`（判定）。

本文件只做 re-export，让 `tests/test_autodiag.py` 那 38 条用例的 import 不用改。
**下一批删掉它**，把 import 直接指向 `contract` / `judge`——留着会变成第二个真相源。

历史（原 `model.py` 的文档，保留是因为它记着一次真跑推翻设计的过程）
-------------------------------------------------------------------
第一版写的是四态（ok / error / timeout / blocked），并且断言「穷尽」。
2026-12-11 真跑一轮就推翻了：agent 拿到「判据 defect_fields 报了 5 行」这句话，
把 prompt 当成用户在提问，回了一句 **「还缺一个设备编号」**。

系统没坏（不是 error）、没超时（不是 timeout）、没被护栏拦（不是 blocked），
`final_text` 也非空——按当时的判定会落成 `ok`，中控台上就是一条看起来
跑完了的诊断，内容却是一个反问。这是「分母为 0 的绿灯」同一个错换个方向。

所以加第五态 `insufficient`：跑通了，但没给结论，因为它在等人补输入。
"""

from __future__ import annotations

from app.autodiag.contract import (  # noqa: F401
    HEADLINE_MAX,
    KEY_PREFIX,
    SELF_CHECK_ID,
    TITLE_MAX,
    DiagOutcome,
    DiagResult,
    DiagStatus,
    ExitCode,
)
from app.autodiag.judge import (  # noqa: F401
    assert_not_false_green,
    headline_of,
    looks_like_clarification,
)

__all__ = [
    "HEADLINE_MAX", "KEY_PREFIX", "SELF_CHECK_ID", "TITLE_MAX",
    "DiagOutcome", "DiagResult", "DiagStatus", "ExitCode",
    "assert_not_false_green", "headline_of", "looks_like_clarification",
]

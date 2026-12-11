"""工作流层：把项目里的写动作编成「可撤销」的步骤序列。

放这一层的理由见 `saga.py` 头部：`app/graph/` 的动作文件全在 `meta.py` 的
BEHAVIOR_FILES 里，动一个 `code_hash` 就换代，27 条基线与 k=3 全部作废。
补偿是**新增**的编排能力，落在这里零代价。

边界：本层不做持久化编排、不做重试、不做分布式锁——那些分别是
Temporal/DBOS、工具层、`app/thread_lock.py` 的事。
"""

from app.workflow.saga import (
    Saga,
    SagaConfigurationError,
    SagaOutcome,
    SideEffect,
    StepResult,
)

__all__ = ["Saga", "SagaConfigurationError", "SagaOutcome", "SideEffect", "StepResult"]

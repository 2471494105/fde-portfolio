"""工具包出口：统一导出 schema 与实现映射。"""

from app.tools.inspect import inspect_device
from app.tools.manual import check_doc_conflict, search_manual
from app.tools.schemas import TOOL_SCHEMAS
from app.tools.workorder import work_order

# 4 个工具，按意图分：看设备 / 查手册 / 比文档冲突 / 办工单。
TOOL_IMPLS = {
    "inspect_device": inspect_device,
    "search_manual": search_manual,
    "check_doc_conflict": check_doc_conflict,
    "work_order": work_order,
}

__all__ = ["TOOL_SCHEMAS", "TOOL_IMPLS"]

"""把项目里现有的动作包成可补偿步骤。

当前项目只有一个真正的写动作：建单（`POST /api/work-order`）。所以这一层很短，
重点不在数量，而在把三件事写清楚——

1. **哪些动作需要补偿**：只读的不需要（`SideEffect.NONE`），写动作需要。
2. **补偿到什么程度**：建单的逆操作是「作废」，不是「删除」。删除会让审计断链，
   作废保留一条「建过、又撤了」的记录，这才是能对账的形态。
3. **什么时候必须停手交人**：见 `CreateWorkOrderStep.compensate` 的三个拒绝条件。

已知边界（写在这里，因为它影响怎么讲这个模块）
--------------------------------------------
补偿走的是**直接改库**（`app/tools/db.py` → `UPDATE work_orders`），不是业务接口。
原因是 mock QMS 只暴露了建单与查单两个端点，没有作废接口；而给
`mock_qms/server.py` 加端点会改 BEHAVIOR_FILES、让 `code_hash` 换代、27 条基线与
k=3 全部作废。真实交付时应该加那个端点（那是产品功能，值得换代），这里先用
最小可逆路径把流程跑通，并在轨迹里把「这是直改库」这件事记下来。
"""

from __future__ import annotations

from app.tools.db import connect
from app.tools.workorder import _create_work_order, _query_work_order
from app.workflow.saga import SideEffect, StepResult

# 作废只允许从未闭环的「待处理」出发。
# 依据：data/mapping/status_policy.json 的 client_a.known_open_states = [待处理, 处理中]，
# 而「处理中」意味着现场已经接手——这时撤销会让接手的人白干，且看起来像
# 工单凭空消失。所以只认「待处理」这一个起点，其余一律拒绝并交人。
# 失效条件：状态口径换代（status_policy 升版）时必须回来改这里。
_VOID_SQL = """
UPDATE work_orders
   SET status = '已取消'
 WHERE order_id = %s
   AND status = '待处理'
RETURNING order_id
"""


class LookupWorkOrderStep:
    """只读：查设备的历史工单。不参与补偿，可排在任意位置。"""

    side_effect = SideEffect.NONE

    def __init__(self, name: str = "查历史工单", device_id: str = "", status: str = "",
                 limit: int = 10) -> None:
        self.name = name
        self.device_id = device_id
        self.status = status
        self.limit = limit

    def apply(self) -> StepResult:
        res = _query_work_order(self.device_id, self.status, self.limit)
        if isinstance(res, dict) and res.get("error"):
            return StepResult(ok=False, error=str(res["error"]))
        return StepResult(ok=True, value=res)

    def compensate(self, applied: StepResult) -> tuple[bool, str]:
        return True, ""  # 无副作用可撤


class CreateWorkOrderStep:
    """写：建一张维修工单。补偿 = 把它置为「已取消」。

    幂等由 QMS 侧保证（`idempotency_key` 不含日期 + 未闭环唯一索引），本层不重复做。
    """

    side_effect = SideEffect.COMPENSATABLE

    def __init__(self, name: str, device_id: str, root_cause: str, root_cause_code: str,
                 severity: str, actions: list, evidence_refs: list) -> None:
        self.name = name
        self.device_id = device_id
        self.root_cause = root_cause
        self.root_cause_code = root_cause_code
        self.severity = severity
        self.actions = actions
        self.evidence_refs = evidence_refs

    def apply(self) -> StepResult:
        res = _create_work_order(self.device_id, self.root_cause, self.root_cause_code,
                                 self.severity, self.actions, self.evidence_refs)
        if res.get("error"):
            return StepResult(ok=False, error=str(res["error"]))
        return StepResult(ok=True, value=res)

    def compensate(self, applied: StepResult) -> tuple[bool, str]:
        """作废本步建的那张单。三种情况必须拒绝，不能「尽力而为」。"""
        data = applied.value or {}
        order_id = data.get("order_id")
        if not order_id:
            return False, "补偿缺少 order_id，无法定位要撤的单"

        # ① 复用了旧单：这张单不是本轮建的。撤它等于替别人关单。
        #    这是 Saga 最容易被忽略的坑——幂等命中让「我建的单」变成「本来就有的单」。
        if data.get("deduped"):
            return True, f"skipped: {order_id} 是复用的旧单（deduped），不由本轮撤销"

        # ② 只作废仍是「待处理」的单；③ 影响 0 行 = 已经被人推进或不存在。
        try:
            with connect() as conn, conn.cursor() as cur:
                cur.execute(_VOID_SQL, (order_id,))
                row = cur.fetchone()
        except Exception as exc:
            return False, f"作废 {order_id} 时数据库不可用：{exc}"

        if not row:
            return False, (f"{order_id} 已不是「待处理」（可能已被现场接手），"
                           "不自动撤销，需人工确认")
        return True, ""


class FailStep:
    """哨兵步骤：必失败。只用于演示与测试「失败后是否真的逆序补偿」。"""

    side_effect = SideEffect.NONE

    def __init__(self, name: str = "模拟失败", error: str = "故意失败") -> None:
        self.name = name
        self.error = error

    def apply(self) -> StepResult:
        return StepResult(ok=False, error=self.error)

    def compensate(self, applied: StepResult) -> tuple[bool, str]:
        return True, ""

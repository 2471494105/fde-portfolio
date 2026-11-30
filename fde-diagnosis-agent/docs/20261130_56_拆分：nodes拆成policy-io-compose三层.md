---
doc_id: DOC-99
title: 把 nodes.py 的判定 / 取数 / 拼装拆成三层
date: 2026-11-30
commit: f9b15fc
tags: [重构, 分层, nodes, 指纹, 答辩]
---

# 把 nodes.py 的判定 / 取数 / 拼装拆成三层

DOC-95 第一处边界：`nodes.py` 3,619 行 / 68 个顶格函数，意图识别、取数决策、工具调度、答案整理、拒答、校验共享同一批 helper。改动一个节点的策略，无法单独验证它的行为；`act` 与 `check` 共用的 `_slim_result` / `_same_call_evidence` 一旦语义漂移，两侧同时错，而单测未必抓得住。

修复①② 之后这个数字已经降到 2,291 行 / 44 个函数（校验链搬走），但"三种东西住在一个文件里"没变。这一步按用户拍板的**方案 A**（模块级分层，一次搬完）落地。

## 一、三层怎么切

依赖单向：**nodes → compose → io → policy**。反方向的 import 一律视为设计错误——同层或倒挂会让"能单独测"这件事立刻失效。

| 模块 | 装什么 | 行数 | 覆盖 |
|---|---|---|---|
| `policy.py` | 该不该问（`route_by_rule`）、该不该动写接口（`_has_write_intent` / `_is_write_call`）、停没停（`_classify_stop`）、调用能不能复用（`_call_sig`）、设备归属（`_owned_device_ids`）。纯函数，不取数、不拼文案 | 185 | 96.2% |
| `io.py` | context 窗口与折叠（`_ctx_window` / `_context_messages` / `_fold_old_tool_results`）、pending call 解析、payload 组装（`_payload`）、结果瘦身（`_slim_result`）、同参证据判定（`_same_call_evidence`）、建单 id 回收 | 358 | 94.2% |
| `compose.py` | data block（`_data_block`）、冲突与查无的合并、plan 备注（`_plan_notes`）、`_prose_doc`。这一层是"人话"，也是口径最容易悄悄漂的一层 | 320 | 87.9% |
| `nodes.py` | 只剩 11 个节点 + 4 个路由 | **1,396**（原 2,291，−895，−39%） | 84.0% |

`SYSTEM_PROMPT`、`UNDERSTAND_PROMPT`、`KNOWLEDGE_PROMPT` 留在 `nodes.py`：它们和"节点怎么问模型"是同一件事，搬走只会让读 prompt 的人多跳一次。

## 二、怎么搬的（这一段是这次唯一值得抄的做法）

**没有手改一行逻辑，也没有重写。** 按 AST 逐段把源码原文拷过去：

1. 顶层符号按 `lineno` 排序切段；每段的起点向上吞掉紧邻的注释与空行，但不越过上一个符号——这样 `# 工具调用预算` 那类注释跟着它描述的常量一起走，不会留下孤儿注释。
2. 每个新模块的 import 由"段内引用到的顶层名字 − 本模块拥有的名字"反推，再按层落到 `from app.graph.<下层> import (...)`。脚本里有一条断言：如果某个符号引用了**上层**的名字，直接抛错——分层靠机器守，不靠人记。
3. 搬完做**逐符号 AST 比对**（`ast.dump(..., include_attributes=False)`）：51 个搬走的符号 51/51 与原文件完全一致；留在 `nodes.py` 的 23 个符号也一个字节没变。

这比对不是自我安慰：它证明"覆盖率 74.0% 没掉、648 全绿"是同一个程序跑出来的，而不是"我重写了一遍，恰好也绿了"。

## 三、三个必须一起处理的点

**1. `nodes.py` 要 re-export 那 51 个名字。**
`tests/test_guardrails.py` 直接调 `nodes._call_sig`、`nodes._data_block`、`nodes._unknown_from_evidence` 这类内部函数（约 20 个名字），另外还读 `nodes.STATE_KIND`、`nodes.KEEP_RAW_TOOL_RESULTS`、`nodes.STOP_*` 这些常量。搬一次位置就会让它们全红——**红的是"名字不在这个模块"，不是"行为变了"**，把一次纯搬移误报成回归。所以 `nodes.py` 顶部保留 `from app.graph.<layer> import (...)  # noqa: F401`，与修复① 保留 `_verify_claims` 是同一个做法。

被 `mock.patch.object(nodes, ...)` 替换的五个名字刻意**没有搬**：`get_client`、`inspect_device`、`search_manual`、`check_doc_conflict`、`work_order`。patch 打的是 nodes 命名空间里的名字，搬走会让桩静默失效——测试不会报"没打上桩"，只会给出与预期不同的结果，这种红最难查。

**2. `BEHAVIOR_FILES` 必须补三份。**
`code_hash` 原来只登记 `nodes.py`。搬走之后，`policy.py` 改坏了指纹纹丝不动，报告照样声称"与此前可比"。已把三份加进去，并顺带把工具注册表 `app/tools/__init__.py` 也在上一轮补上——**这是同一个坑的第二次**：文件不在列表里，指纹就当它不存在。

`code_hash`：`efb8ab84587e` → `838ef58d1e96`。

**3. 三条遗留 lint 随函数挪了位置，不是新增。**
`ISC004` ×2（`_data_block` / `_plan_notes` 里的隐式字符串拼接）与 `FURB167` ×1（`re.S`）在原文里就有，跟着函数搬到了 `compose.py` / 留在 `nodes.py`。总数 105 与拆前完全一致——这正好是"纯搬移"的另一个旁证，如果重写，这类计数一定会变。

## 四、验收实数

| 项 | 数 |
|---|---|
| 改动面 | 5 文件，+899 / −924；新增 `policy.py` / `io.py` / `compose.py` |
| 行数 | `nodes.py` 2,291 → 1,396；policy 185 / io 358 / compose 320 |
| 符号搬移 | 51 个，AST 逐一比对 51/51 一致；留在原地的 23 个未变 |
| 全量单测 | **648 passed**，2.828 s |
| 契约测试 | 6 passed，0.174 s（图仍是 13 个 graph 节点 = 11 + start/end） |
| 覆盖率 | **74.0%**（4,388 语句 / 1,141 未覆盖），拆前 4,375；分层后 policy 96.2%、io 94.2%、compose 87.9%、nodes 84.0% |
| `ruff app` | **105 条**（与拆前同） |
| `code_hash` | `efb8ab84587e` → `838ef58d1e96` |

## 五、没做的事

- **26 条基线还没跑。** 纯搬移理论上不改行为，但指纹变了，这份"没改行为"的主张只能靠一次全量来兑现。判据不是"通过率不低于上一份"，而是**逐条结论与 `report_20261129_2204_81d8ebe.json` 一模一样**：同一条用例的 `semantic_ok`、`tool` 轴、`cite` 计数都该对齐。不一样就是搬坏了，回滚只需要 revert 一个 commit。
- **`understand`（212 行）与 `act`（187 行）的函数体本身没拆。** DOC-95 的原话是"节点函数只剩几行编排"，这次只做到模块级分层：三个 200 行上下的节点函数仍是整块。函数级拆分留到答辩后——它需要重排每个函数里的局部状态，diff 不会再是"可逐字节验证"的，收益也不如模块边界直接。
- **`io.py` 里仍然混着两类东西**："解析消息历史"（`_pending_call` / `_last_assistant_content`）和"组装工具入参"（`_payload`）。真要再分，应该是 `context.py` 与 `toolcall.py`，但那是四层了，先不做。
- 覆盖率里 `web/server.py` 仍是 0%，入口层模块不进 discover——冻结项。

## 六、复查命令

```powershell
Set-Location 'E:\fde工程师学习指南\06_GitHub作品仓库\fde-diagnosis-agent'
& .\venv\Scripts\python.exe -X utf8 -m unittest discover -s tests -q        # 648 passed
& .\venv\Scripts\python.exe -X utf8 -m unittest tests.test_graph_contract -v  # 6 passed
& .\venv\Scripts\python.exe -X utf8 -m ruff check app --output-format concise # 105
& .\venv\Scripts\python.exe -X utf8 -c "from app.meta import code_hash; print(code_hash())"  # 838ef58d1e96
```

搬移可复现：脚本一次性生成三个模块并改写 `nodes.py`，逐符号 AST 比对是它的验收口；要重跑先 `git diff` 确认工作区干净。

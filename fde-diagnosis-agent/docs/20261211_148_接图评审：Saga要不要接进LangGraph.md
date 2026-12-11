# DOC-148 接图评审：Saga 要不要接进 LangGraph

2026-12-11。**只评审，不改代码**。结论先给：

> **现在不接。** 不是因为难，是因为运行时收益为零——整条流程只有一个写动作，
> 而且它失败时「回滚」还不如「把错误给模型看一眼」有用。接图真正该做的时机是
> **出现第二个写动作**（派工 / 改状态 / 发通知），项目自己的注释里已经写了这个前提
> （`app/graph/policy.py:208-210`）。

---

## 一、三个已核实的事实

| # | 事实 | 位置 | 为什么它决定结论 |
|---|---|---|---|
| 1 | `act` 是唯一执行工具的地方，一次可以跑多个 `tool_calls`，跑完**无条件**回 `plan` | `app/graph/nodes.py:877`、`app/graph/build.py:106` | 图里没有「失败」这条边，补偿无处挂 |
| 2 | `act` 把工具异常**就地吞掉**，转成 `{"error": ...}` 回给模型 | `app/graph/nodes.py:949-954` | LangGraph 的 `error_handler` 只在节点**抛异常**时触发，吞掉就永不触发 |
| 3 | 唯一的写动作是 `work_order(action=create)`；常量与注释都在 | `app/graph/policy.py:190-194`、`:208-210` | 写动作只有一个，Saga 的「逆序撤多步」没有对象 |

事实 2 是这次评审最要紧的一条，下一节展开。

## 二、LangGraph 到底给了什么（一手核实，不是印象）

本地 `langgraph 1.2.22`，`inspect.signature(StateGraph.add_node)` 实测参数含
`retry_policy` / `timeout` / `error_handler`。

官方文档 `docs.langchain.com/oss/python/langgraph/fault-tolerance` 原文三句：

1. 「An error handler runs after a node fails and all retries are exhausted…
   This is useful for **compensation flows (Saga patterns)**.」
   —— 框架层面承认这件事，不用自己造轮子。
2. 「When the original node fails, its ERROR write is committed to the checkpoint,
   and the handler task is scheduled as a new task in the same step.」
   —— 失败与补偿在同一个超级步内原子提交，进程崩了恢复时重调度的是 handler 不是原节点。
3. 「**Do not generate it inside the same node and rely on the return value**…
   attempt 1: generate key K1 → charge succeeds → process dies before returning;
   attempt 2: state has no key → generate K2 → charge runs again.」
   —— 幂等键必须来自**已经持久化**的状态，不能来自同一次调用的返回值。

第 3 条对我们是有利的对照：本项目的幂等键由 QMS 侧按 `device_id + root_cause_code`
派生（`mock_qms/server.py:108`），**不依赖任何一次调用的返回值**，天然躲开了这个坑。
这一点在面试里可以直接对上官方文档，比自己说「我们做了幂等」有力得多。

## 三、三个接法（都算过账）

| 接法 | 改哪些文件 | 指纹 | 代价 | 判定 |
|---|---|---|---|---|
| **A. `act` 加 `error_handler`** | `nodes.py`（人要抛异常）+ `build.py`（挂 handler）+ 可能要 `state.py`（存补偿痕迹） | 换代 | 27 条重跑 340 s + k=3 三轮 ≈ 17 min + 报告四轴重写 | 可行，但现在没必要 |
| **B. 在图外面包一层 runner** | `app/entry/`（不在指纹内） | **不变** | 小 | **异常驱动这条路跑不通**：异常在 `act` 里就被吞了，外面看不到失败。日志对账是另一条路，见三之二 |
| **C. 只让写工具外抛，读工具照旧吞** | `nodes.py` 一处 try/except + `build.py` 挂 handler | 换代 | 同 A | **这是将来真要接时的正确形状** |

B 被判死，但**只在「异常驱动」这条路上**——异常根本传不出来，外面看不到失败。
日志对账是完全另一条路，见下一节。

## 三之二、第四条路：日志对账（可行，但它解决的是另一个问题）

`act` 吞异常不等于没留痕。它把失败写进了轨迹，而且是**四条不同粒度**：

| 层 | 记录什么 | 位置 |
|---|---|---|
| 单次工具失败 | `event="tool"`，带 `ok=false` / `error` / `args` / `ms` / `result` 全文 | `nodes.py:982-996` |
| 整轮异常 | `run_end` 的 `error` 字段（`with` 入口）；流式入口另有 `stream_error` 事件 | `trace.py:104`、`stream.py:180-182` |
| 进程崩溃 | 有 `run_start` 无 `run_end`——开始与结束各写一条，中间就是断层 | `trace.py:62-64` vs `:86-89` |
| 落盘时机 | 每条事件写完即 `flush()`，崩溃前最后一笔已经在盘上 | `trace.py:74-76` |

`run_start` 还带 `commit` 与 `code_hash`（`trace.py:56-64`），所以事后能回答「这是哪版代码跑的」。
轨迹不可写时降级为「这次没有轨迹」，不拖垮主流程（`trace.py:47-52`）。

于是可以做一个**不改任何行为文件**的对账任务：扫 `runs/*.jsonl` → 挑「有 `run_start` 无
`run_end`」或「`run_end.error` 非空」的文件 → 在其中找 `name=work_order, ok=true` 的事件
→ 这些 `order_id` 就是「单建了、这一轮没跑完」的半截状态 → 交 `app/workflow` 作废。

**它和 Saga 解决的不是同一件事：**

| | Saga（异常驱动） | 日志对账 |
|---|---|---|
| 时机 | 同一次执行内，立刻撤 | 事后扫描，分钟级延迟 |
| 判据 | 异常类型（连接失败才撤） | 轨迹里有没有 `run_end` |
| 误判 | 少——有明确失败信号 | **有**：`run_end.error` 可能是 LLM 超时，业务上该重试而不是撤单 |
| 成本 | 两个行为文件换代 + 重跑基线 | 一个常驻任务 + 误判处理逻辑 |
| 覆盖 | 多写步骤的中间失败 | 单次执行崩溃留下的半截状态 |

结论要修正一句：**「不碰指纹也能有补偿」是成立的**，但它只兜得住进程崩溃这一种；
兜不住「第二步写失败」——后者今天不存在，将来出现时仍要走第三节的方案 C。

**现在也不做对账**：崩溃是极小概率事件，人工去 QMS 点一次取消更省事；等它成为常态
（比如客户要求 SLA、或哪天真的因为崩溃漏了单）再上，那时它有明确的验收标准。

## 四、为什么现在接是负收益

关键在于：**「吞异常」不是缺陷，是刻意的设计。**

读工具失败（手册库里没这个词、设备号查不到）时，把错误原文回给模型，模型会自己
改参数重试——这条路径比「整轮回滚」有用得多。`act` 里的 `try/except` 保护的就是它。

而 Saga 要的是相反的东西：写失败就撤、撤不了就停。两者的触发条件**不同**：

| 失败类型 | 现在怎么做 | Saga 会怎么做 | 谁对 |
|---|---|---|---|
| 读失败（参数写错 / 查无此项） | 错误回模型，模型改参数重试 | 不该触发补偿 | **现在对** |
| 写失败（QMS 500 / 超时） | 错误回模型，模型可能再试一次 | 若已有前序写动作 → 逆序撤 | 取决于有没有前序写 |

今天流程里没有「前序写动作」——`work_order(create)` 是唯一一步。**没有可撤的东西**，
所以接 Saga 等于给一个单步流程配一套多步事务机制。

真正的收益要等到有第二个写动作那天：比如「建单 → 派工 → 通知班组」，
第二步失败时第一步的单必须撤掉。那时 Saga 才开始产生价值。

## 五、将来要接时的具体改法（预演，不执行）

1. **只给写路径开异常**：在 `nodes.py` 的 `try/except` 里加一个判断——`_is_write_call(name, args)`
   为真且异常属于「连接层/5xx」时 `raise`，其余照旧转成 `res={"error":...}`。
   理由是参数错误（`TypeError`）属于可恢复，模型改一改就能过；连接失败才需要撤。
2. **`build.py` 挂 handler**：`g.add_node("act", act, error_handler=compensate_act)`，
   handler 里 `return Command(update={...}, goto="verify")`，把「已建单后又撤了」写进
   state 让 `verify` 如实说明。
3. **复用 `app/workflow/`**：补偿函数不重写，直接 `Saga([...]).run()`——它已经处理了
   逆序、`blocked` 交人、`deduped` 不许撤。这一层是为复用设计的。
4. **`state.py` 加字段要抬 `STATE_VER`**：`state.py:27` 写明「改了 State 的字段集合就 +1」，
   旧 checkpoint 反序列化缺键会让累积字段的 reducer 拿到 `None`（`_add_list` 兜住了，
   但版本号仍要抬，否则分不清哪条会话是哪版 schema 跑的）。

## 六、代价数字（真要做的话）

| 项 | 数字 | 来源 |
|---|---|---|
| 27 条全量 | 340.1 s（12.6 s/条） | `report_20261204_2241_544e74b.json` |
| k=3 三轮 | 3 × 340 s ≈ 17 min 机器时间 | 同上 |
| 报告重写 | meta 四轴 + 结论节 + README 数字 | `check_readme_numbers.py` 会盯 |
| 人工 | 约 1 天（含调试与写文档） | 估算，非实测 |

## 七、结论与触发条件

**现在**：不接，也不做日志对账。`app/workflow/` 保持旁路可用（`scripts/demo_saga.py` 能跑），
面试讲「能力已具备、按触发条件接入」比讲「已经接了」更可信——因为现在接了也是空转。

**触发条件**（出现任意一条就重新评审，一次即可）：

1. 新增第二个写动作（派工 / 改状态 / 通知），且它可能排在 `create` 之后；
2. 客户要求「一张单建错了要能自动撤」，而不是现在这种「人工在 QMS 里点取消」；
3. 要把工作流交付成产品，而不是作品。

**日志对账的触发条件单独一条**（不依赖上面三条）：出现「因为进程崩溃漏了单」的真实实例，
或客户提出可观测性 / SLA 要求。它的判据已经具备（`run_start` 有、`run_end` 无），
缺的只是一个常驻任务和误判处理。

**不因此做的事**：不给「接图」提前写代码、不改 `_is_write_call` 的判定口径、
不动 `BEHAVIOR_FILES`、不重跑基线。

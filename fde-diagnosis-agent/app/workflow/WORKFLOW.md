# app/workflow —— 可撤销的写流程

这个目录只做一件事：把「写动作」编成能在失败时**逆序撤销**的步骤序列。

设计全文见 `docs/20261211_147_工作流补偿层：Saga骨架与三条硬约束.md`。
这里只放速查。

## 三个文件

| 文件 | 职责 | 依赖 |
|---|---|---|
| `saga.py` | 通用引擎：顺序执行 / 逆序补偿 / 失败留痕。不依赖本项目任何模块 | 无 |
| `steps.py` | 把现有动作包成步骤（查工单 = 只读，建单 = 可补偿） | `app.tools.db`、`app.tools.workorder` |
| `__init__.py` | 导出 | — |

## 用之前必须知道的三条

1. **补偿是逆序的，且只撤执行成功的步骤。**
2. **补偿失败不静默**：进 `out.blocked`，整条 `ok=False`。非空就交人。
3. **`IRREVERSIBLE` 步骤只能排最后**，否则构造 `Saga(...)` 时直接抛
   `SagaConfigurationError`——不跑到一半才发现撤不回来。

## 建单什么时候**不许**撤

- QMS 返回 `deduped=True`：这张单是之前就有的，撤它等于替别人关单；
- 工单已不是「待处理」：现场已接手，撤了让人白干；
- `UPDATE` 影响 0 行：同上，且可能被人改过。

三种情况都返回失败并进 `blocked`，不会被当成「撤好了」。

## 跑

```powershell
cd fde-diagnosis-agent
.\venv\Scripts\python.exe -X utf8 -m unittest tests.test_workflow_saga -v   # 16 条
.\venv\Scripts\python.exe -X utf8 scripts\demo_saga.py                     # 真库真服务
```

`demo_saga.py` 需要 mock QMS 在 `127.0.0.1:8010`、PostgreSQL 可用。它会真建一张单
再真作废（留下一条「已取消」的审计痕迹），并在第二段验证幂等命中时不误撤旧单。

## 为什么不接进 `app/graph/`

`app/graph/` 那批文件在 `app/meta.py` 的 `BEHAVIOR_FILES` 里。改任一个，
`code_hash` 换代，27 条基线与 k=3 的 100% 全部作废。补偿是**新增**能力，
落在这里零代价（实测前后都是 `c557f18d43fc`）。接图是以后的事，不是遗漏。

## 已知边界

- 补偿走**直改库**（`UPDATE ... status='已取消'`），因为 mock QMS 没有作废端点。
  真交付应加端点——那是产品功能，值得换代。
- 不做持久化编排（崩溃后靠 ledger 对账，生产形态是 Temporal / DBOS）。
- 不做重试（属工具层）。

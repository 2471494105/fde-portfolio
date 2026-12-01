# 视觉检测设备故障诊断 Agent

![一次真实诊断的轨迹：模型自己决定查什么、查到什么、结论怎么被校验](fde-diagnosis-agent/docs/项目介绍素材/轨迹页.png)

现场工程师说一句「CX-101 夜班误判率飙升，白班还好一点」，Agent 自己决定查哪些数据、判断故障在光源/标定侧还是算法侧，结论里每个带单位的数字都能追到某条工具返回，必要时建一张**待人工确认**的工单草稿。

它不连 PLC、不下发控制指令。模型输出的是建议，执行的边界在系统里。

## 核心数字

2026-12-01 基线（`fde-diagnosis-agent/eval/report_20261201_1841_ca0e855.json`，27 条用例单次全量串行，deepseek-flash；`temperature=0` 写死在 `app/graph/nodes.py`，报告本身不记这个字段）

| 指标 | 结果 |
|---|---|
| 语义正确率 | 27/27 |
| 明确出处率 | 330/336 = 98.2% |
| 可核验率（含算式复算） | 333/336 = 99.1% |
| 未溯源数字 | 3/336 |
| 引文逐字核对 | 16 处命中 / 0 处不符 |
| 设备事实回指 | 57 条设备事实全部指回 facts 行，0 条指不回（回指清单 210 条） |
| 结论要点覆盖 | 27 条平均 96.3%，1 条未满（I3 换了说法没命中同义词组；结论本身判 pass，是判据的粒度问题） |
| 单次全量耗时 | 383.5 s，平均 14.2 s/条 |
| 单元测试 | 846 条全绿，11.1 s |
| 四轴指纹 | code_hash `79fb37d74581` / seed_hash `d64648786219` / grader_hash `48417c4cfd9f` / cases_hash `34696de5e76a` / commit `ca0e855` |

口径说明：**能力类四轴（语义 / 工具命中 / 维度覆盖 / 结论）三轮重复跑，一次没掉**；引用类有波动，实测三条：引用率 0.983 / 0.973 / 0.982、覆盖度 0.983 / 0.982 / 0.991——**引用率报数要按 0.97–0.99 这个区间说，不能只挑最高的那一份**。三轮明细见 `docs/20261201_69_全量三轮：四轴不动，引用有带.md`。

报告文件本身**已经入库**（就在上面那个路径），点开能逐条看到每条用例的判据、命中的证据、失败的归因。判断一份历史报告能不能引用，看四根轴——`code_hash` / `grader_hash` / `cases_hash` / `seed_hash`——是否与现在相同；只对上其中一两根，数字就不能拿来跟现在的比。

## 评测怎么自证

这是仓库最花时间的部分。一条正确率没人会信，所以做了四件事：

1. **判据被故意弄坏过 13 次**，每次测试都会叫（`scripts/check_criteria_mutants.py`）。改坏后仍然全绿的判据说明没人守着，这里会把「跳过」也当失败。
2. **判不了就不冤枉**：每条失败都标归属——算模型的进分母，算机器/用例的剔出去，报告同时给出剔掉了几条，不许把「排除 5 条」读成「全都干净」。
3. **白送检测**：扫「判据要的词是不是题目里本来就有」。27 条用例共 69 个关键词，5 个能直接从题面抄到（7.2%），5 个都是真白送（报出来的没错一个）；没有一条的关键词是 100% 来自题面。它只报不改分——要不要改题是人的决定，报告里记的是 `n_words / n_words_leaked / flagged`。
4. **在脏数据上真把它弄红过**：往库里塞一条脏记录，四种查法一致性判据会 `FAIL`、退出码 1，删掉后回到绿。

判据自身的规则见 `fde-diagnosis-agent/docs/00_文档索引.md`（113 篇，索引由 CI 守着三方一致）。

## 30 秒看懂

1. **这是 Agent，不是 workflow。** 代码里没有任何「某工位误判率高就查光源」这类分支，查什么、往硬件还是算法查，全在模型推理里。程序只做三件模型做不好的事：补信息、执行工具、校验结论。规则只做罕见组合的前置兜底（27 条夹具命中 7 条，7/7 与期望一致，误伤 0）。
2. **结论可核。** 每个带单位的量按 `工具名{参数指纹}#字段路径` 标出处，校验层逐条比对工具返回；能力是分三次迭代出来的——旧逻辑对绝对量根本不校验，审计显示「编造百分比拦截率 0% → 24% → 100%，真实值误报 0/300，标错角标 152/152 全拦」。
3. **边界写在代码里，不是提示词里。** `MAX_STEPS` 默认 12 步工具预算（可用环境变量覆盖）；写操作侧的闸是代码硬校验——参数校验 → 设备必须在台账 → HTTP 200 且响应体业务码为 0 → `order_id` 必须存在，四道任何一道不过就不算建单成功；幂等键基于 6 个 `root_cause_code` 枚举。模拟 QMS 刻意复现了「HTTP 200 但业务码藏在响应体」这个真实集成陷阱。

## 目录

```
fde-diagnosis-agent/
  app/graph/         intake → understand → plan ⇄ act → verify → finalize 的状态图
  app/tools/         4 个意图工具（3 读 1 写：查设备/查手册/查文档冲突/建单）
  app/web/           FastAPI + 静态页，多轮会话靠 thread_id
  eval/              27 条用例（硬件5/算法5/信息不全4/建单2/陷阱3/意图5/多轮3）
  mock_qms/          模拟 QMS，刻意复现集成陷阱
  docs/              工程清单、选型、意图层改造、Checkpointer、溯源校验、护栏设计（113 篇，有索引）
  tests/             324 条护栏单测（不连库、不发 HTTP）+ 全套共 846 条
```

## 10 分钟跑起来

前置：PostgreSQL（18.6 + pgvector 0.8.7）、Ollama（`nomic-embed-text`，只在灌手册和检索时用）、一个 OpenAI 兼容端点。

配置样例见 `fde-diagnosis-agent/.env.example`，复制成 `.env` 再填 key。

```powershell
$env:PGPASSWORD='postgres'
& 'psql.exe' -h localhost -U postgres -d fde_rag -f data\schema.sql
& 'psql.exe' -h localhost -U postgres -d fde_rag -f data\seed\002_data.sql
& venv\Scripts\python.exe data\manual_seed.py

& venv\Scripts\python.exe -m uvicorn mock_qms.server:app --port 8010
& venv\Scripts\python.exe -m uvicorn app.web.server:app --port 8020

& venv\Scripts\python.exe scripts\run_case.py "CX-101 误判率有点高，你看看怎么回事"
& venv\Scripts\python.exe -m unittest tests.test_guardrails    # 324 条，0.25 秒
```

`docs/20261120_项目介绍.pdf` 有 11 页完整拆解：场景、输出、轨迹、架构、工程实现、指标、局限、复现、术语。

## 已知边界

- 数据是造的（`random.Random(42)` 确定性生成；相机与控制器型号真实，告警码按真实格式自编）。
- 27 条样本量小。**k=3 重复跑做过**（详见 DOC-112）：能力四轴三轮不变，但引用类会晃——单条从 1.0 掉到 0.88 都出现过，聚合值 0.973–0.983。三轮不够画曲线，只能算「同一台机器上不飘」的证据。
- 终局终态判定靠关键词，模型换个说法或在否定语境里会误判。
- 未做 docker-compose 一键起环境；checkpoint 清理只有手动脚本。
- 同一 `thread_id` 并发不设防，两人共享会话会互相覆盖 checkpoint。

完整清单在 `fde-diagnosis-agent/README.md` 的「已知限制」一节，共 21 条。

## 关于我

Java 后端 + 西门子 PLC 现场调试出身，现在做工业场景的 AI 交付。这个仓库是给面试官看的证据，不是简历附属品——上面每个数字都能在仓库里自己复核：评测数字在已入库的 `eval/` 报告里，测试条数用 `python -m unittest discover -s tests` 十秒就能跑出来，`temperature=0` 在 `app/graph/nodes.py` 里。

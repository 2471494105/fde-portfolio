# 视觉检测设备故障诊断 Agent

![一次真实诊断的轨迹：模型自己决定查什么、查到什么、结论怎么被校验](fde-diagnosis-agent/docs/项目介绍素材/轨迹页.png)

现场工程师说一句「CX-101 夜班误判率飙升，白班还好一点」，Agent 自己决定查哪些数据、判断故障在光源/标定侧还是算法侧，结论里每个带单位的数字都能追到某条工具返回，必要时建一张**待人工确认**的工单草稿。

它不连 PLC、不下发控制指令。模型输出的是建议，执行的边界在系统里。

## 核心数字

2026-12-03 基线（`fde-diagnosis-agent/eval/report_20261203_2000_7b3daa4.json`，27 条用例单次全量串行，deepseek-flash；`temperature=0` 写死在 `app/graph/nodes.py`，报告本身不记这个字段）

> 这一组数字属于**当前工作区**：D-58 / D-59 落库之后重跑的全量（`code_hash b15dc0d29266` / `grader_hash cc3b88c0a871` / `cases_hash f78528a98564`），报告 meta 记的 commit 是跑那一刻的 HEAD `7b3daa4`。它**不能和同一天的两份**横比：`report_20261203_1945_7b3daa4.json`（27 条里 25 条过、2 条红，`grader dc74855526f1`，只修了 `terminal_claim` 的作用域）与 `report_20261203_1913_0f391e4.json`（26/27，`grader db40b12cbc10`）。差别的来由是 D-59 的两刀：`conclusion_rules.assert_prefix` 换掉 `terminal_claim` 的固定字数窗口，`claims.ref_is_collection` 改成「先递归核值、再定档」——`claims.py` 在 `BEHAVIOR_FILES`、`run_eval.py` 在 `GRADER_FILES`，所以**行为轴与判据轴同时换代**。`verdict_cases` 40 条 expect **0 处漂移**（`fixtures_build.py --check` 先报「0 处不一致」，才 `--write` 重批）。旧基线**留作历史对照、不标作废**——它证明「那一版在 27 条上跑到过什么」，这个事实不会因为代码变了而消失，只是不再属于现在这一版。

| 指标 | 结果 |
|---|---|
| 语义正确率 | 27/27 |
| 明确出处率 | 324/330 = 98.2% |
| 可核验率（含算式复算） | 327/330 = 99.1% |
| 未溯源数字 | 3/330 |
| 引文逐字核对 | 6 处命中 / 0 处不符 |
| 设备事实回指 | 53 条设备事实全部指回 facts 行，0 条指不回（回指清单 224 条） |
| 结论要点覆盖 | 100%（26 条有措辞判据，0 条未满；I3 不设措辞判据，改由结构事实判，见 DOC-113） |
| 单次全量耗时 | 321.1 s，平均 11.9 s/条 |
| 单元测试 | 1249 条全绿，20 s |
| 四轴指纹 | code_hash `b15dc0d29266` / seed_hash `2822fbbb87d9` / grader_hash `cc3b88c0a871` / cases_hash `f78528a98564` / commit `7b3daa4` |

> 上表是**报告那一代**的指纹。2026-12-03 的 D-60 批 1 只改判据侧（引用身份键与选择器唯一性），没产新报告，所以当前代码的四轴已经是 `code_hash 0ad3a6be16a4` / `grader_hash 6deefcc0e8d4` / `cases_hash f78528a98564` / `seed_hash 2822fbbb87d9`，与表内报告**不同代**——表里的 27/27、`cite_rate 0.9818` 只属于那一份报告，不能当批 1 之后的结论。

**引用软失不否决 pass**（本轮报告里是 `cite_locate_off` 1 条 = H1、`cite_shape_off` 0 条）：H1 那一条是把证据里的数字写到了结论上而正文没落出处（`cite_locate_off`），T1 那一条是 `value=5` 指向 `calibration.records` 的 5 条记录、每条 `result` 都是「通过」，判据先递归核值、核中了才记软（`cite_shape_off`）——这一条是本轮真样本重放唯一的翻转，见 `fde-diagnosis-agent/eval/FIXTURES.md` §7.2；`cite_rate` 仍按 0.9818 计入，不因为「软」就把分母摘掉。

**下标是位置，不是身份**（D-60 批 1，判据侧）：399 条带 `ref` 的 claim 里有 145 条（36%）把身份锚在 `[0]`、`[3]` 这种数组下标上，用 `{字段=值}` 选择器的 **0 条**。下标一旦随排序或数据增减变化，"值对"就只剩运气。判据这一侧先把能说的说清：值在兄弟记录里**唯一**命中 → 仍记软失，但 note 直接给出可复制的写法（`groups{key=1号工位}.rate`）；同一值在两条记录里都出现 → 判硬（无法唯一定位）；`{key=...}` 命中多条记录 → 判硬（`ref_dup_key`，不再取第一条了事）。另加 `index_ref` 作趋势线：只统计"引用站住了、身份却按位置写"的条数，不进否决栏。批 1 不重跑模型，证据是 1955 快照 24 条离线重放：0 翻转、`index_ref` 合计 138；明细见 `fde-diagnosis-agent/eval/FIXTURES.md` §7.2 与 `docs/20261203_12_下标是位置、不是身份：引用身份键与唯一性.md`。批 2 会把 prompt/schema 的示例从 `[0]` 改成内容键写法，再跑一次全量比这个数掉不掉。

口径说明：**能力类四轴（语义 / 工具命中 / 维度覆盖 / 结论）三轮重复跑，一次没掉**；引用类会晃（参考 12-01 晚那三轮的实测：引用率 0.983 / 0.973 / 0.982、覆盖度 0.983 / 0.982 / 0.991）——**引用率报数要按 0.97–0.99 这个区间说，不能只挑最高的那一份**。三轮明细见 `docs/20261201_69_全量三轮：四轴不动，引用有带.md`。两次小波动都不是「模型不稳」：A4 是用例没定义「现在」+ 结论里的多值项没被渲染（`docs/20261201_73_A4抖的不是模型：窗口口径从题面到判据.md`），H2 是判据用子串匹配把「不代表成像链路无污染」里的「无污染」当成反试词开销（`docs/20261201_74_判据把人判死：H2误杀的三层归因与两条新闸.md`）。两处都修完后重跑 k=3（22:32–22:45，commit `a380d4b`）：**三轮 27/27、pass^k 100%、无抖动**，A4 窗口三次都是 7 天、H2 三次都是 32 天；窗口口径不一致还剩 H3 / A1 两条只留痕、不判死。这三轮的引用率是 98.1% / 97.5% / 97.6%（分母 364 / 315 / 372，每轮不同），覆盖度 98.6% / 98.4% / 98.9%——**又一次印证「引用率只能按 0.97–0.99 报区间」这条规矩**。但这三轮的 100% 是**那一个提交、那一套判据、那一批用例**的结果，不能当现在的稳定率用。换到 12-02 新基线（`report_20261202_2115_3e730bf.json`）后又跑了一次 k=3（21:30–21:57，commit `7268791`）：27 条里 25 条三轮全过（**92.6%，CI [76.6%, 97.9]**），`A4` 与 `M1` 各掉一次（均判为模型侧：前者把窗口取成 426.9 天、后者引用里 `items` 1/2 条对不上）。不同混合频次实测不一样是正常的，只能说「保守估稳定率就拿 0.93 说」。明细见 `eval/报告状态.md` 的 21:30–21:57 那一节。

报告文件本身**已经入库**（就在上面那个路径），点开能逐条看到每条用例的判据、命中的证据、失败的归因。判断一份历史报告能不能引用，看四根轴——`code_hash` / `grader_hash` / `cases_hash` / `seed_hash`——是否与现在相同；只对上其中一两根，数字就不能拿来跟现在的比。另有一个 `fixture_hash`（判据的考卷补到第几条反例），**不算轴**：它不影响横比，只说明这把尺子被验证到什么程度。`hash_scheme` 从 `lf-v1` 升到 `lf-v2` 就是 2026-12-01 拆轴那次的记录——读数先看它，再比 `grader_hash`。

## 评测怎么自证

这是仓库最花时间的部分。一条正确率没人会信，所以做了四件事：

1. **判据被故意弄坏过 13 次**，每次测试都会叫（`scripts/check_criteria_mutants.py`）。改坏后仍然全绿的判据说明没人守着，这里会把「跳过」也当失败。
2. **判不了就不冤枉**：每条失败都标归属——算模型的进分母，算机器/用例的剔出去，报告同时给出剔掉了几条，不许把「排除 5 条」读成「全都干净」。
3. **白送检测**：扫「判据要的词是不是题目里本来就有」。27 条用例共 67 个关键词，5 个能直接从题面抄到（7.5%），5 个都是真白送（报出来的没错一个）；没有一条的关键词是 100% 来自题面。它只报不改分——要不要改题是人的决定，报告里记的是 `n_words / n_words_leaked / flagged`。
4. **在脏数据上真把它弄红过**：往库里塞一条脏记录，四种查法一致性判据会 `FAIL`、退出码 1，删掉后回到绿。

判据自身的规则见 `fde-diagnosis-agent/docs/00_文档索引.md`（129 篇，索引由 CI 守着三方一致）。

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
  docs/              工程清单、选型、意图层改造、Checkpointer、溯源校验、护栏设计（129 篇，有索引）
  tests/             351 条护栏单测（不连库、不发 HTTP）+ 全套共 1249 条
```

## 先看一眼（只装 Python，不连库、不要 key）

仓库里带了两条真实跑出来的轨迹（`fde-diagnosis-agent/eval/demo/`，deepseek-chat、官方端点、commit `0940604`）。clone 完直接：

```powershell
cd fde-diagnosis-agent
python scripts\replay.py --demo                                        # 现场问题 → 9 次工具取证 → 结论
python scripts\replay.py --file eval\demo\trace_cx101_workorder.jsonl # 建单 → 幂等命中已有工单
```

`replay.py` 是**轨迹阅读器，不是重放器**：只读 JSONL，不连库、不调模型、不要 key，打开时会报出这条轨迹是哪个 commit / code_hash 跑的，和当前工作区不一致就明说不一致。它证明的是"这次跑的事件序列能读出来、结论当时就写进了轨迹"，**不证明模型能重跑出同样结论**——可复现性靠 27 条用例 + 四轴 hash。注意第一条结论里那行 `[无出处]`——那是个派生比值（34/46），没有工具返回能直接对上，**校验层把它标出来，而不是编一个出处**；全量口径下未溯源数字是 3/330。

## 跑起来（从 clone 开始，约 15 分钟）

前置三件：PostgreSQL 18 + pgvector、Python 3.12+、一个 OpenAI 兼容端点的 key（`.env.example` 有全部变量）。Ollama 只在灌手册向量时用（`nomic-embed-text`），不装就只能跑诊断主链、`search_manual` 会报错。

2026-12-02 在干净目录实测了一遍（commit `b46ddfc`，从 GitHub clone，不是从工作区拷）：clone 7.5 s / 534 个文件 9.0 MB；`python -m venv` + `pip install -r requirements.txt` 2.3 min；`import app.graph.build, app.web.server, mock_qms.server, app.meta` 4.1 s（`code_hash=9ed88e3a05e9`）；七道不连库的闸合计 3.3 s，全 exit 0；`python -m unittest discover -s tests` 1032 条 12.2 s 全绿（1 条 skip）。走到"单测全绿"约 3 分钟，不含下面第 1 步的建库和 key——**单测不碰库这件事也是实测的**：把 `PGPORT` 指到死端口再跑一遍，仍是 1032 条 OK / 1 skip。

配置样例见 `fde-diagnosis-agent/.env.example`，复制成 `.env` 再填 key。

```powershell
# 0. clone + 虚拟环境（venv/ 在 .gitignore 里，仓库不带，必须自己建）
git clone https://github.com/2471494105/fde-portfolio.git
cd fde-portfolio\fde-diagnosis-agent
python -m venv venv
& venv\Scripts\python.exe -m pip install -r requirements.txt

# 1. 建库导数据（schema.sql 自带 CREATE EXTENSION vector）
#    psql 不在 PATH 就设 $env:FDE_PSQL=<你本机 psql 的完整路径>
psql -h localhost -U postgres -d postgres -c "CREATE DATABASE fde_rag"   # 已存在会报错，跳过即可
psql -h localhost -U postgres -d fde_rag -f data\schema.sql
psql -h localhost -U postgres -d fde_rag -f data\seed\002_data.sql
& venv\Scripts\python.exe data\manual_seed.py      # 手册向量，要 Ollama；没装就跳过

# 2. 起服务：8010 模拟 QMS + 8020 Web，鉴权按演示配置关掉，起完做健康检查
powershell -ExecutionPolicy Bypass -File scripts\start.ps1 -Open

& venv\Scripts\python.exe scripts\run_case.py "CX-101 误判率有点高，你看看怎么回事"
& venv\Scripts\python.exe -m unittest tests.test_guardrails    # 护栏单测，不连库，秒级
```

`docs/20261120_项目介绍.pdf` 有 11 页完整拆解：场景、输出、轨迹、架构、工程实现、指标、局限、复现、术语。

## 已知边界

- 数据是造的（`random.Random(42)` 确定性生成；相机与控制器型号真实，告警码按真实格式自编）。
- 27 条样本量小。**k=3 重复跑做过**（详见 DOC-112）：能力四轴三轮不变，但引用类会晃——单条从 1.0 掉到 0.88 都出现过，聚合值 0.973–0.983。三轮不够画曲线，只能算「同一台机器上不飘」的证据。
- 终局终态判定靠关键词，模型换个说法或在否定语境里会误判。
- 未做 docker-compose 一键起环境；checkpoint 清理只有手动脚本。
- 同一 `thread_id` 并发不设防，两人共享会话会互相覆盖 checkpoint。
- **数据有时间水位，不是「现在」**：演示数据的时间水位止于 **2026-12-01 23:49:51**（`data/seed/002_data.sql` 里 1041 处时间戳写死，没有滚动生成）。`inspect_device` 默认以「数据最新时间」往前推 7 天，但题面里的「昨天 / 现在」是模型按墙钟理解的——所以越往后跑，A1 这类用例越容易拿到空结果。12-01 那三轮里模型自选了 26 / 26 / 14 天宽窗，并在结论里写明「数据里看不到昨天」，判据放过了；这条路会越走越窄。clone 后重跑，请按这个前提读 A1。**这句话本身会过期**：改动种子后按 `002_data.sql` 里时间戳的最大值重算，别照抄。
- **判据层也有边界**：见 `fde-diagnosis-agent/README.md` 的「判据覆盖边界」一节——覆盖面不均（时间窗 / 反向断言 / 引用阈值各只覆盖 1 条）、阈值离实测值远（抓灾难、抓不到退化）、引用只审结构化 `claims`。这一节比下面那句「终局判定靠关键词」更要紧。

完整清单在 `fde-diagnosis-agent/README.md` 的「已知限制」一节，共 21 条。

## 关于我

Java 后端 + 西门子 PLC 现场调试出身，现在做工业场景的 AI 交付。这个仓库是给面试官看的证据，不是简历附属品——上面每个数字都能在仓库里自己复核：评测数字在已入库的 `eval/` 报告里，测试条数用 `python -m unittest discover -s tests` 十秒就能跑出来，`temperature=0` 在 `app/graph/nodes.py` 里。

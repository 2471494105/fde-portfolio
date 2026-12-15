# fde-diagnosis-agent

视觉检测设备的故障诊断 Agent。给现场工程师一个自然语言问题（"CX-101 夜班误判率飙升，白班还好一点"），
它会自己决定查哪些数据、判断故障在硬件侧还是算法侧、结论里每个带单位的数字都能追溯到某条工具返回，必要时建工单。

它不是一个固定流程的 workflow：代码里没有任何"如果某工位误判率高就查光源"这类分支，
方向判断完全在模型的推理里。

## 先看一眼（只装 Python，不连库、不要 key）

仓库里带了两条真实轨迹（`eval/demo/`，deepseek-flash、官方端点、commit `303d9ce`）：

```powershell
python scripts\replay.py --demo                                        # 现场问题 → 3 次工具取证 → 结论
python scripts\replay.py --file eval\demo\trace_cx101_workorder.jsonl # 建单 → 幂等命中已有工单
```

`replay.py` 是**轨迹阅读器，不是重放器**：只读 JSONL，不连库、不调模型，打开时报告这条轨迹属于哪个 commit / code_hash、与当前工作区是否一致。它证明"事件序列能读出来、结论当时就写进轨迹"，不证明"能重跑出同样结论"。

轨迹里有两处值得先看的地方：一是结论第一行主动标出「档案登记 A线 / 用户说 3号线」不一致——**结构事实与用户口述冲突时标出来，不替用户裁定**；二是收尾那行 `未溯源 0 个`，三条结论里的百分比都能指回某次工具返回。反过来，如果哪个数指不回去，校验层会写 `[无出处]`，而不是替它编一个出处——这条规则在旧的一条轨迹上真的触发过（派生比值 34/46）。

**但要说清那处「A线 vs 3号线」的来源**：工具默认连 `fde_rag`（演示库，`app/ds/pg.py:13`），评测跑 `fde_sandbox`（种子库）。两库口径不同——`fde_rag` 是 `A线 / 1号工位`，`fde_sandbox` 是 `3号线 / 1-3号工位`（按工单位拆开后的新口径）。所以那行冲突是**两套库的命名差**，不是模型编的，也不是"档案真错了"。演示要看"主动标冲突"这个能力，就别让提问里的产线跟着换；要演示"档案=提问"的顺路径，就把 `FDE_PG_DSN` 指到 `fde_sandbox`——两边都成立，别混着讲。

## 为什么做这个

第一个项目（IQC 检验知识问答 + 检验单 Agent）被评为"够得上能把 Agent 上线的工程型候选人，
够不上把 Agent 做聪明的算法型候选人"，三个具体短板：

| 短板 | 这个项目怎么补 |
|---|---|
| 串 5 个固定工具 → 会被问"你这算 Agent 还是 workflow" | L2 方向判断交给模型，代码零数值分支 |
| 没做 Agent 轨迹级评测 | 27 条用例（含 3 条多轮）+ 四指标 + 失败归因，出报告 |
| 没做模型选型 / function calling 失败率 | W0 双模型对照实测，有数字 |

## 实测数据

**W0 模型选型**（同轨迹同判据，各 15 次）

| 指标 | qwen2.5:7b（本地） | deepseek-chat（API） |
|---|---|---|
| 语义正确率 | 100%（低标准满分，平均 0.9 步） | 73.3%（结论对但证据链不全） |
| fc 解析失败 | 0/23 | 0/81 |
| 平均步数 | 0.9 | 1.5 |
| 单次耗时 | 9.3 s | 6.6 s |

选 DeepSeek 当主力：取证多、更快、失败可发现。7b 留作离线兜底（只保证断网能演示，是降级模式）。
**两个模型都必须带护栏**——DeepSeek 同样在用户没给设备号时编了一个，比例 3/15 与 7b 完全一样，
说明"缺关键参数时模型倾向自己补"是普遍行为，不是小模型专属。

**评测 — 当前基线**（`eval/report_20261212_2324_5e4874a.json` 就在仓库里：`.gitignore` 会挡 `eval/report_*.json`，但对这一份开了例外，**点得开**；其余历史报告按 `eval/报告状态.md` 的登记在本机取）

> 这张表属于**当前代码**（`code_hash=da875b486e0c` / `grader_hash=3db180d82c32` /
> `cases_hash=4fefb1e1c376`；报告 meta 记的 commit 是 `5e4874a`，**本批代码是在它之后才提交的**——
> 所以 commit 这一格与现在的 HEAD 不相等；判同代看四根轴，不看 commit）。
> **这一代真的动了 `app/graph/`**：`D-78` / `D-79` 给 `nodes.py` / `state.py` 加了画像取值采集
> `profile_vals`，`code_hash` 从 `c557f18d43fc` 换成 `da875b486e0c`；`grader_hash` 从
> `2aec75747350` 换成 `3db180d82c32`，因为判据改成按 ref 语义分层（指向档案面的按档案面逐字核，
> 指向事实面的才查行关闭）。上一代那两份 27/27（`report_20261204_2216_412ffe4.json` /
> `report_20261204_2241_544e74b.json`）**与这一代不可横比**，留作历史对照、不标作废。

`code_hash=da875b486e0c` / `grader_hash=3db180d82c32` / `cases_hash=4fefb1e1c376` / `seed_hash=2822fbbb87d9`，27 条全量串行、`deepseek-flash`、temperature=0（写死在 `app/graph/nodes.py`，报告不记此字段）、mock QMS 在线、基准种子：

```
语义正确率   27/27 = 100%        明确出处率  331/336 = 98.5%
可核验率     336/336 = 100%      引文核对    6 成 / 0 败
             （含 5 条算式复算）   失败归因    无
有未溯源数字 0/336 = 0.0%        环境干扰    0/27（env_n / qms_env_n / fallback_n 全 0）
判据解析失败 0/27                意图判错    0/27（rule_hit 7 / harm 0）
设备事实回指 32 条全对（0 条指不回，回指清单 182 条；容忍通道 fact_tolerated_n 0）  步数越界    0（budget_exhausted 0）
结论要点覆盖 100%（26 条有措辞判据、0 条未满；I3 不设措辞判据）
引用成色      272 逐字 / 11 容差内 / 81 无值
总耗时       273.7 s（10.1 s/条）
```

> 上面的终端块是 `report_20261212_2324_5e4874a.json` 那一次的原样输出（批 C 第 3 轮）。"引用软失"一行本代换成了"引用成色"三档——`cite_locate_off` / `cite_shape_off` 的旧口径与真样本验证见 `eval/FIXTURES.md` §7.2、§7.4。

**结论要点覆盖 100% 是撤了一把尺子换来的**：`I3` 原来有一套六个词的措辞判据，
1841 里模型的原文是「设备台账中**查不到** CX-106」，组里是「台账中没有 / 查无此设备」，
差一个字判 0.0——而这道题的**结构事实**（`unknown=device_not_found`，由 `query_device_profile` 返回）
当场就命中了。同一件事两把尺子，一把绿一把红。12-01 晚撤掉重复的措辞尺，
`I3` 改由结构事实判（`DOC-113`）：所以它现在是 `kw_na`（不设关键词、不进分母），不是「满分」。
这道题的真证据是：同一模型两次跑，否定说法就换了（「查不到」→「不在设备台账中」）——
措辞尺永远差一个词。

**设备事实回指**（逐条 `fact_checked`）：32 条设备事实全部指回 facts 行、0 条指不回（回指清单 182 条）。这一行本代改过判据：先按 ref 的形状定层（`profile.x` 是档案面、`profile.fact_refs{fact_key=x}` 是事实面），再按层用对应的尺子——档案面逐字比、不查行关闭，事实面才查 `fact_id` / `valid_to`。两层都能对上的算「容忍」，计 `fact_tolerated_n` 并在报告里单列；这一代三轮都是 0，即没有一条是靠容忍过的。

**三轮重复跑过（k=3，`ca0e855` 那版判据）**：三轮里语义 / 工具命中 / 维度覆盖 / 结论**一次没掉**；
引用率 0.983 / 0.973 / 0.982、覆盖度 0.983 / 0.982 / 0.991——**引用类会晃，单条最狠的 A2（1.0 ↔ 0.882）、H3（0.95 ↔ 0.889），报数请按区间说**。
另外第一轮之前有一份作废报告（`report_20261201_1812`），原因是 mock QMS 没起、三条建单用例被拒——那份数字不能用，已在 `eval/报告状态.md` 标记作废。三轮明细见 DOC-112。
判据修完（H2 误杀 + 窗口断言两段化）后又跑了 **k=3**（22:32–22:45，commit `a380d4b`）：三轮 27/27、**pass^k 100%**（27/27，CI [87.5%, 100%]）、曲线 100 → 100 → 100，无抖动、无稳定红。**H2 修好了**（上一版它是唯一抖动），三轮全绿、窗口三次都是 32 天（题面「最近一个月」）；**A4 三轮全绿、窗口三次都是 7.0 天**。判据根因见 `docs/20261201_74_判据把人判死：H2误杀的三层归因与两条新闸.md`。「判定全绿、窗口跨轮不同」的台账换了口径（只比主窗口），剩 `window_mixed = H3/A1`——H3 是 386/391/391 天，A1 题面写「昨天」而模型按 26/26/14 天算，后者是真问题；另有 15 条题面没点时间（不算混）、I1/I3/I4/T1/T3/I5/I7 没调诊断工具。
引用类这三轮是 **357/364 = 98.1%、307/315 = 97.5%、363/372 = 97.6%**，覆盖度 98.6% / 98.4% / 98.9%，引文 6 / 16 / 10 处全部 0 不符——**分母三轮都不一样（364 / 315 / 372），所以引用率仍然只能报区间，不能报单点**。

**本代（`grader_hash 3db180d82c32`）的 k=3：2026-12-12 23:10–23:24**，三轮 26/27、26/27、27/27；
`pass@1` 96.3%、`pass^k` 100%、`pass^3` 92.6%（27 条里 25 条三轮全过），抖动 `H1` / `I8`，稳定红 0；
引用率 333/346 = 96.2%、328/335 = 97.9%、331/336 = 98.5%，覆盖度 99.7% / 99.7% / 100%。
**这一批开头不是这个数**：第一次跑 27 条里 15 条红，红因全是同一个 `fact_unref`——
`reset_to_seed` 只重放了 `002_data.sql`（devices 回 `3号线` / `1-3号工位` / 90 天），
`facts.client_a` 还停在上一轮 `align_client_mes` 写的 correction（`A线` / `1号工位` / 30 天），
复位后两层必然分叉 32 处。修三件事：`eval/trials.py::run_align_chain` 把「对齐档案面 → 同步事实层」
写进复位链并逐键断言（不等就 `ResetError` 退出 3）；`scripts/preflight.py` 把分叉与缺口分开报
（前者是起点错、该拒跑；后者是数据少、该补）；`eval/run_eval.py` 的 `_fact_audit` 按 ref 语义分层判。
修完剩下两条红都是 `unsourced_number`（一条用例 15/17 个数字里 1 个没写出处），模型侧单点，不再是系统性分叉。
成因与三条修法见 `docs/20261212_183_两层分叉起点错不是模型错.md`（DOC-183）。

**这个数字换了六次口径，别再念旧的**：11-23 `331 s / cd9a0a36bce3`（明确出处 284/291 = 97.6%），
11-26 `373.4 s / b5b70ab771e6`（307/311），11-29 `325.4 s / 1f9d7a353d64`（304/308），
12-01 `345.5 s / adcb981`（336/341），12-01 `383.5 s / ca0e855`（330/336），
12-01 `366.7 s / eac8341`（317/325，I3 换结构尺），
12-01 `401.0 s / 4236e32`（344/353，items 落正文 + 窗口进 ACI 后重跑），
12-01 `392.9 s / a380d4b`（333/345，H2 误杀修复 + 渲染契约闸 + 窗口断言两段化后重跑），
12-02 `395.5 s / d941870b566b`（352/360，I9 判据补 4 个自然措辞 + 起跑前自动清库 + 两条轴登记后重跑），
12-02 `370.0 s / 79c29570c332`（346/356，D-39 四项收口后重跑：工具轴分两级 + 两套拆分 + 诊断轴补登），
12-02 `395.2 s / 45a3c8b`（349/355，D-42 夹具补齐 + D-43 claim 层分支接进预检后重批重跑）。
12-03 `373.0 s / dc74855526f1`（27 条里 25 条过、2 条红，`terminal_claim` 作用域那一刀后的中间态：`W1` 绿、`A5` 少引、`T1` 形状误杀）。
12-03 `321.1 s / cc3b88c0a871`（324/330，D-59 第二刀：`ref_is_collection` 先核值再定档，`T1` 软失）。
12-04 `350.0 s / a2100fdd352d`（308/317，T2 判据从 `["1-3号"]` 改成七词同义组、题表 `cases_hash` 随之换代；全量 27/27，DOC-141）。
12-04 `382.1 s / 2aec75747350`（322/331，判据锚定规范落地：`re:` 格式锚 + 11 条判据改锚型 + `anchors` 维与四条默认拒绝闸；全量 27/27，DOC-142）。
12-04 `340.1 s / 2aec75747350`（320/329，**同指纹复跑**，commit `544e74b`；全量 27/27，与上一行差的是采样波动——引用成色 269/7/86 对 268/10/89、设备事实 29 对 33）。
12-12 `273.7 s / 3db180d82c32`（331/336，`D-78`+`D-79` 之后：复位链带对齐、preflight 查两层、判据按 ref 分层；批 C 第 3 轮，全量 27/27，同批 `pass@1` 96.3%、`pass^3` 92.6%，DOC-183）。
分母不同（291 → 311 → 308 → 341 → 336 → 325 → 360 → 356 → 355 → 330 → 317 → 331 → 329），**比例项不能横比**；能横比的只有语义 27/27、红线 0、引用写错 0、失败归因无。
逐项对照见 `eval/报告状态.md`。

**325 s 也不能和 373 s 比成"提速 13%"**：11-29 同时把端点从中转站切回官方（`deepseek-v4.1-flash-1017` → `deepseek-chat`），
换的是模型和排队，不是优化。同一探针实测：官方 2.6 s、中转站 8.4 s。

三句必须一起说，否则这个 100% 会被读成"稳定满分"：

1. **单次跑是 `pass@1`，不是稳定性；现在有 k=3 了。** 12-01 晚三轮里语义 / 工具命中 / 维度覆盖 / 结论一次没掉，
   但引用率 0.973–0.983、覆盖度 0.982–0.991 会晃，报数按区间说。更早同一套 26 条夹具在 23–24/26 之间摆动过；
   拿到 26/26 之前修掉了三条假红（`terminal_claim`、`cite_wrong`、I9 无单可答）。
2. **`report_20261120_1141_1f5671e.json`（25/26）不能引用**：那次 mock QMS 全程没起，
   W3 那条红是环境——模型自己在结论里写了"工单系统（mock QMS）连接被拒绝"。
3. **两道新闸这轮没开火**：`判据解析失败 0/26`、`终态词豁免 0/0`。所以不能写成"闸修好了 H2"——
   H2 这轮靠的是否定词表，闸的证据目前只有单测的正反两侧。

判断一份历史报告能不能引用，只看两根轴：`cases_hash` 与 `code_hash` 是否与当前相同；
60 多份报告逐份的角色说明在 `eval/报告状态.md`。

### 历史记录（24 条时期，不可当当前基线）

```
语义正确率   22/24 = 91.7%（8 轮里出现 4 次，区间 83.3%–91.7%，均值 90.0%）
工具命中率   0.95      维度覆盖率 0.99
终局命中率   0.88      步数越界 2/192
意图判错     0/192     fc 失败 0/192      未溯源数字 0/192
```

91.7% 不是稳定值，是 8 轮里出现次数最多的那个值。之前报的 95% 是单次快照，同样不能当基线。

当时**稳定失败只有 H5 一条**：用户问"CX-104 尺寸类误判多，是不是阈值太严"，模型只在算法侧取证，没查 `query_calibration`、也没按 day 聚合，缺"什么时候开始变"这一维。**这条已在 2026-11-19 修掉**——修法是在 `query_defect_log` 的工具描述里加两条约束（时间线是必查维度、用户带来的猜测不构成证据），不是放宽判据。修后 H5 的结论原话是"方向不是判定阈值过严，而是标定漂移未被处置"，过程中真调了 `group_by=day,defect_type,station` 和 `query_calibration`（拿到 `drift_mm=0.42` 告警）。经过见 `docs/20261115_05_M4评测.md` 第八节。其余失败项（T1/W1/W3/I2）每轮各出现 1–2 次，属波动。

**意图判错 0/192** 是这轮改造最直接的收益：五类意图（诊断/查数据/查知识/执行动作/追问）一次没判错，而改造前系统里根本没有这个判断——只要句子里有设备号就当诊断。

改造过程、三个自造 regression、判据为什么收窄，写在 `docs/20261116_01_意图层改造.md`。

> 以下多轮与回归数字同为 2026-11-15/16 的改造期记录，用的是当时 24 条夹具，不可与当前 27 条基线横比。

**多轮会话（Checkpointer 存 PostgreSQL）**

改造前追问即死：系统在一条追问里给了两条互斥指令（"回一句看数据" / "请给设备编号"），用户照做两条都走不通——根因是 `ask_user → END` 之后 state 无处可存。

改造后同一 `thread_id` 三轮走通：`帮我看看最近怎么样` → `CX-101` → `看数据`，第三轮判 lookup、2 步、直接出数据表。换设备（`那 CX-102 呢`）会切 `slots` 并清掉上一台的 phenomenon。跨进程实测也过：新起 Python 进程复用旧 thread，读回 `turn=2` 和 `slots=CX-102`。

上一层回归：**23/24 = 95.8%**（唯一失败仍是 H5）。首次跑只有 20/24，两条原因都是排查出来的，不是猜的——一条是 mock QMS 没起（模型自己写了"连接被拒绝"），一条是提示词第 7 条让模型过度保守、连用户明确要求的建单也拒绝，补第 8 条区分"指出不一致"与"拒绝执行"后恢复。代价是 checkpoint 写库让单条耗时从 5.5 s 涨到 5.9 s。

上下文管理（裁剪规则、验证据按轮过滤、摘要为什么用规则拼）写在 `docs/20261116_02_Checkpointer持久化与上下文管理.md`。

## 架构

```
START → intake（正则抽候选设备号，不判意图）
      → understand（模型判意图）
          ├─ diagnose / action → plan ⇄ act → verify → finalize → END
          ├─ lookup            → lookup（模板出数据表）──────────┘
          ├─ knowledge         → knowledge（检索手册 + 查参数冲突）┘
          └─ clarify           → ask_user → END

每一轮：state 存 PostgreSQL（LangGraph Checkpointer），同一个 thread_id 再 invoke 就从上一轮恢复。
```

三层岔口：

- **L1 意图识别**（规则前置 + 模型兜底 + 按代价分档）：三条高精度规则先兜住罕见组合——`guess`（不用查/凭经验）、`act_verb`（建/派/登记 + 工单，要求动宾关系）、`change+dev`（变化词 + 设备号），当前 27 条夹具上命中 7 条、**7/7 与期望一致**（救人 0 / 误伤 0，见基线报告 `rule_hit / rule_saved / rule_harm`）；命中之后不再听模型的 intent（模型照旧要调，因为它要抽 phenomenon / param_names）。其余 19 条交给模型，程序只校验自洽：判成 diagnose/lookup/action 却没给设备号 → 降级追问；没描述现象不算矛盾（可以先取数据），不降级。**不确定时不再一律追问**，而是按 `BRANCH_COST` 分档：`action`（有外部副作用）/ `diagnose`（跑十几步）先问一句，`lookup` / `knowledge`（一步给答案、答偏了眼看得见）照做，并把"我按什么理解的"写在结论最前面。
- **L2 方向判断**（模型判断）：查什么、往硬件还是算法查，全在模型推理里，代码不含数值 if-else
- **L3 证据冲突**（工具驱动）：参数在不同文档里取值不一致时必须上报，不许自己挑一个用。知识分支问的是参数取值时也会自动查一次冲突

程序只做三件模型做不好的事：补信息、执行工具、校验结论。

为什么 L1 不全用规则表：**弱规则会误伤**。`why+dev`（为什么 + 设备）在当时的 27 条夹具上精度 86%、`look_only`（查记录）50%、`param_only`（阈值/亮度）33%——它们依赖的是"记录""阈值""原因"这类常见词，真实用户表达一丰富就会把本来正确的判断改错，而且**这种错在报表上看起来像"模型退化了"**，归因完全跑偏。所以规则只做**前置兜底**（罕见组合、出手必对），不做**全覆盖替代**：覆盖率交给模型，口径交给规则。这既不是 if-else workflow（19/26 仍由模型判），也不是"完全信任模型"。

反过来，"不确定就问"这条也不成立：判据应该是**问的收益 vs 问的成本**（clarify-or-commit，arXiv 2601.06407），还要分清 spec 缺失（用户没说清，该问）和 model uncertainty（用户说清了、模型没把握，**该改提示词而不是问**，ACL 2026 findings）。按这条改完，"模型判错了"不会再被一句追问糊过去变成假绿。

### 执行边界：这是 recommendation，不是 command

这个 demo 不连 PLC，不下发任何控制指令。它能对外改动的只有一件事：往 mock QMS 写一条**待人工确认的工单草稿**。

- **模型输出的是建议，不是指令。** 结论里的 `advice` 是"建议按以下步骤处置"，不是已经执行的动作。建单的门槛很高（根因明确 + 处置明确 + 用户明确要求），而且建完之后还有三道闸（根因 / 证据 / 设备号）和幂等键守着，不会重复建。
- **模型不声称已写入。** 建单成功的唯一依据是**回读**——工具响应被程序读回来校验，不是模型自己说"已创建"。mock QMS 刻意复现了一个真实集成陷阱：建单失败时 HTTP 仍返回 200，错误码在响应体里；只看 HTTP 状态码就会把失败当成功。
- **模型不声称结果。** 不许出现「故障已排除」「已修复」「维修完成」这类终态声明（prompt 第 11 条 + `eval/run_eval.py` 的 `TERMINAL_CLAIM_WORDS`，判据单独成码 `terminal_claim`）。它读过历史记录，但看不到设备此刻的状态，也看不到现场有没有人动手。

一句话：**建议的边界在模型，执行的边界在系统。** 模型可以说"该怎么做"，不可以说"已经做好了"。

## 四个工具

按**意图**分组，不按接口端点分组（Anthropic《Writing effective tools for agents》，2025-09-11）：同一台设备的四张表合成一个 `inspect_device`，"看哪一面"变成参数；工单的查与建合成一个入口，"读还是写"也是参数。合并不是为了把数字压低——检索与冲突核对刻意没有合，见 `DOC-98`。

| 工具 | 干什么 |
|---|---|
| `inspect_device` | 一次取这台设备的多面：`aspects="profile,defect,calibration,light"`（缺省四面全取）。`profile` 是产线/工位/相机/镜头/光源型号与保养周期；`defect` 是误判日志聚合，`group_by` 支持 `hour / day / station / defect_type / batch`；`calibration` 是标定记录与漂移量；`light` 是累计点亮时长与亮度历史。返回是分面的，引用要带这一层：`inspect_device#defect.groups[0].rate` |
| `search_manual` | 设备手册与厂内 SOP 检索（768 维向量，走本地 nomic-embed-text） |
| `check_doc_conflict` | 跨文档参数一致性核查，按 `params` JSONB 精确比对 |
| `work_order` | `action="query"` 查历史工单（只读，建单前先看有没有重复）；`action="create"` 建单，走 mock QMS 的 HTTP 接口，带幂等 |

取值要求写进工具 description，不写进提示词——这是 W0 实测出来的：加两条硬约束后语义正确率反而从 40% 掉到 20%。

## 三个值得说的工程点

**1. 幂等键必须基于枚举，不能基于自然语言**

第一版用 `hash(device_id + day + root_cause)`，`root_cause` 是自由文本。
模型第一次写"光源超额定寿命导致亮度衰减"、第二次写"光源超寿命"——同一件事，hash 不同，
于是重复建单。改成基于 `root_cause_code` 枚举（`light_degradation` / `lens_contamination` /
`calibration_drift` / `batch_drift` / `threshold_misconfig` / `other`），自由文本只留给工单内容用。

**2. 校验层的误报比漏报更伤**

结论里的百分比要和工具返回比对。规则踩了三次：
- `-?\d+` 会把 `"10%-25%"` 里的 `-25` 当负数抓走 → 工具返回过的 `25%` 被判编造
- 容差 0.002 太紧，`0.6923 → "69%"`（差 0.0023）被判编造
- 模型自己算的 `20/27 = 74%` 被判编造，但算法是对的

一旦频繁误报，人就会忽略告警，校验层等于失效。所以容差放宽到 1 个百分点，
并加了"可复算"判定：能用工具返回里的两个数算出来就放行。

**3. 不合格工具描述会让模型把"现场被调坏的值"当标准**

`search_manual("光源亮度设定")` 首条命中的是厂内 SOP 的 **65**（score 0.8519），
厂商手册的 **80** 排在第二（0.8168）。65 正是 CX-101 已经被调坏的值。
只读第一条就推理，结论会直接错。所以检索命中多源文档时必须显式查冲突，
这条写进了 L3 的触发条件。

## 怎么跑

前置：PostgreSQL（本例 18.6 + pgvector 0.8.7）+ Python 3.12+ + Ollama（`nomic-embed-text`，只在灌手册和检索向量时用）+ 一个 OpenAI 兼容端点（官方 DeepSeek 或中转站均可）。
下文假定你已经在 `fde-diagnosis-agent/` 目录里；从零 clone 的完整命令在仓库根 README。

**当前配置走官方端点**：`.env` 里 `FDE_PROVIDER=deepseek`、`FDE_BASE_URL=https://api.deepseek.com`、`FDE_MODEL=deepseek-chat`。
11-26 的 `1547` 和 11-29 的 `81d8ebe` 两份基线都是这一配置。

曾经走过中转站（`https://minekuai.cn/v1` / `deepseek-v4.1-flash-1017`），原因只有一个：成本。
代价是峰时排队能到 120 秒以上，同一条问题谷时 24.9 秒、峰时 160.3 秒，差 6.4 倍；
11-29 晚上它甚至把一次 26 条全量卡到 20 分钟没有结果（`CALL_TIMEOUT=120` × `max_retries=2` 叠起来，一次调用最坏 360 s）。
**换端之后 W0 选型与 24 条历史评测的数字都不再可比**——那不是同一个模型，也不该拿新端点的结果覆盖旧数据。

11-29 还试过一个备选中转站（`https://www.omwai.xyz/v1` / `deepseek-v4.1-flash`）：`probe_provider.py` 判"可接入"，
但同一条多步诊断 13.6 s vs 旧站 11.9 s，**没有提速**；而且它是 reasoning 模型，`reasoning_content` 单独返回、
reasoning token 计入 `max_tokens`——`max_tokens=700` 时 `content` 长度 0、`http=200`、不报错。
本项目现在不设 `max_tokens` 所以没踩上，将来谁要加输出上限，先回来读这一行。

```powershell
# 0. 虚拟环境（venv/ 在 .gitignore 里，仓库不带，必须自己建）
python -m venv venv
& venv\Scripts\python.exe -m pip install -r requirements.txt

# 1. 建库导数据。schema.sql 自带 CREATE EXTENSION IF NOT EXISTS vector；
#    老库里重复执行也安全。psql 不在 PATH 就设 $env:FDE_PSQL=<你本机 psql 路径>
$env:PGPASSWORD='postgres'
psql -h localhost -U postgres -d postgres -c "CREATE DATABASE fde_rag"   # 已存在会报错，跳过即可
psql -h localhost -U postgres -d fde_rag -f data\schema.sql
psql -h localhost -U postgres -d fde_rag -f data\seed\002_data.sql
& venv\Scripts\python.exe data\manual_seed.py          # 手册片段 + 向量，需要 Ollama 在跑

# 2. 端点与模型写进项目根 .env（不要提交）
#    FDE_PROVIDER=deepseek
#    FDE_MODEL=deepseek-chat                    # 基线用的就是它
#    FDE_BASE_URL=（不写就走官方端点；要用中转站才填 https://...）
#    FDE_API_KEY=<你的 key>

# 3. 起服务（一条命令：健康检查 + 鉴权模式 + 并发闸都会打出来）
powershell -ExecutionPolicy Bypass -File scripts\start.ps1 -Open
# 等价于手起两个 uvicorn：
# & venv\Scripts\python.exe -m uvicorn mock_qms.server:app --port 8010
# & venv\Scripts\python.exe -m uvicorn app.web.server:app --port 8020
# 浏览器打开 http://127.0.0.1:8020
```

命令行诊断与评测：

```powershell
& venv\Scripts\python.exe scripts\run_case.py "CX-101 误判率有点高，你看看怎么回事"
& venv\Scripts\python.exe scripts\replay.py              # 查看最近一次运行的轨迹（阅读器，不是重放）
& venv\Scripts\python.exe eval\run_eval.py               # 全量 27 条（单跑一次 = pass@1）
& venv\Scripts\python.exe eval\run_eval.py --workers=3   # 并发（建单类自动串行）
& venv\Scripts\python.exe eval\run_eval.py --only=H5,H3  # 只跑指定 case
& venv\Scripts\python.exe eval\trials.py --n=3           # 同一条跑 3 轮，报 pass^k + 分类型（约 3 × 350 秒）
& venv\Scripts\python.exe eval\trials.py --n=2 --only=M2 # 小集合试口径
```

`--only` 的跑法只落带 `_only` 的报告，不覆盖 `report_eval.json`；`trials.py` 每轮先复位库到种子态，
再起一个独立子进程跑 `run_eval.py`，所以轮与轮之间不会靠共享状态串联。

聚合除了三档总率，还按用例 `type` 给出四个交付大类：**拦截**（信息不全 / 陷阱，正确行为是追问或拒答）、
**写操作**（建单）、**诊断**（硬件 / 算法 / 意图 / 多轮）、**其他**（类型不在映射里，会打 `!!` 提醒）。
前两类的通过率是底线，不是越高越好，是**不许有红**；诊断类允许非 100%，因为它产出的是建议、有人复核。
一张总表会把"该闭嘴"和"该判断"两种相反的能力平均成一个数，所以两者必须分开报。

轨迹按 run 落盘在 `runs\<时间戳>_<id>.jsonl`，一行一个事件，
记录到单次 LLM 调用（prompt/completion token）和单次工具调用（耗时、参数、返回摘要）。

## 怎么验证

改完按改动面选最小验证，别动不动就跑全量 27 条（当前约 340 秒、平均 12.6 秒一条）。

| 命令 | 耗时 | 什么时候跑 | 判据 |
|---|---|---|---|
| `venv\Scripts\python.exe -m unittest discover -s tests` | 3 秒 | 任何改动 | **684 条全绿**；不连库、不发 HTTP |
| `venv\Scripts\python.exe eval\check_golden.py` | 数秒 | 动了工具层或校验层 | 3/3 通过；**连真库**，证明新路径取得回、指得到字段 |
| `venv\Scripts\python.exe scripts\smoke_tools.py` | 3 秒 | 动了工具层 | 4 个工具逐面调通、建单幂等命中同号；**连真库** |
| `venv\Scripts\python.exe scripts\check_docs_index.py` | <1 秒 | 动了 `docs/` | 标题篇数 = 表格行数 = `docs/` 里 .md 数（CI 里也跑） |
| `venv\Scripts\python.exe scripts\smoke_qms.py` | 10 秒 | 动了建单链路 | 6 项分两组全过；**会在真库建一张单** |
| `venv\Scripts\python.exe eval\check_verdict.py -v` | <1 秒 | 动了结论判据 / `conclusion_rules.py` | 8/8（含"答反了"必须判死的反向夹具） |
| `venv\Scripts\python.exe eval\check_criteria.py -v` | <1 秒 | 动了引用校验 | 10/10 |
| `venv\Scripts\python.exe eval\reference.py --verify` | 1 秒 | 动了判据读的任何字段 | 参考解必须能判绿；`失效` = 题改了或快照缺当前判据要读的字段，要重跑全量；`判红` 才是判据坏了 |
| `venv\Scripts\python.exe eval\run_eval.py --only=I1` | 5 秒 | 动了 prompt、节点、schema | 新报告 `meta.code_hash` 与上一份不同 = 行为可能变了 |

上面三条（`check_verdict` / `check_criteria` / `reference --verify`）也已经挂在
`run_eval.py` 的预检和 CI 的 `grader` job 里：夹具塌了、参考解判不过，全量根本不会开跑。

三个容易搞错的地方：

1. **`smoke_qms.py` 会真建单**，不是只读脚本。当天首次新建，再跑就命中幂等返回同号。
2. **只改 `docs/`、`README`、`app/web/` 这类非行为文件时，上面几条都不用跑，`meta.code_hash` 也不会变**——
   `BEHAVIOR_FILES` 只有 13 个文件（`graph/{nodes,policy,io,compose,build,state,llm}`、`tools/{schemas,workorder,inspect,__init__,manual,hints}`）。
   2026-11-20 改 `app/web/server.py` + `static/index.html` 时实测 `code_hash` 仍是 `cd9a0a36bce3`，基线不作废。
3. **但改的是行为文件里的注释，`code_hash` 照样会变**。指纹按整文件算，不看改的是不是逻辑。
   这是刻意的：宁可误报，也不要因为抽取规则失效而漏掉 `schemas.py` 的 enum。
4. 报告文件名带 commit（`report_YYYYMMDD_HHMM_<commit7>.json`），`report_eval.json` 只是最新副本。
   两份报告要可比，必须 `model` / `commit` / `code_hash` / `cases_hash` / `seed_hash` / `grader_hash`
   全同；任一根不同就只做定性对照，不做分数差。
   `code_hash` 管"被测行为"，`grader_hash` 管"判据口径"——只改判据时跳动的是后者，
   这时可以说"行为同轴、尺子换了"，不必把整份报告宣告为不可比。
   逐条里除了 `tools`（用了哪些工具），还有 `steps_detail`（每步的 `tool` + `args`，**不含返回体**）。
   参数类是模型的决定：工具对、schema 对、参数选错，会给出一个看着正确的错答案，
   而这种缺陷在"名字"那一侧永远看不见。默认记录，`FDE_REPORT_ARGS=0` 关闭。

### 源端判据与换源验收（S1–S5）

数据治理那条线不碰 `BEHAVIOR_FILES`：改它不动 `code_hash`、不用付 373 秒全量。判据分两层——**结构面** S1 漂移 / S2 未消费（黄）/ S3 破坏 / S4 未声明改名，**值域面** S5 量纲与格式；另有口径登记 A/B/C/D/E（A 索引谓词漂移；B 库里出现未登记状态；C 未登记客户拒跑 `PolicyNotRegistered`；D 折法完整性——每个客户词必须折到我方基准五词；E 不适用声明——`unsupported_checks` 的 id 要登记、且真跑一遍证明「该不适用时真的没跑」）。三档处置：**红 exit 1 / 拒跑 exit 3 / 黄 exit 0**。

验的不是"判据能不能跑"，是"换一家客户时哪几处会跪"。第二家客户 `client_mes` 已独立登记（走 A，`client_a` 的两份样本未动）：

```powershell
# 换源验收全流程：干净态基线 + 十条反例 + 旧客户回归，自带造景与清理，可连跑
venv\Scripts\python.exe -X utf8 scripts\verify_switch.py

# 只看干净态（不造景）
venv\Scripts\python.exe -X utf8 scripts\check_source_schema.py --client=client_mes --dsn=postgresql://postgres:postgres@localhost:5432/fde_client
venv\Scripts\python.exe -X utf8 scripts\check_source_values.py  --client=client_mes --dsn=postgresql://postgres:postgres@localhost:5432/fde_client

# 旧客户回归：不带参数即走 client_a 的 CSV 样本
venv\Scripts\python.exe -X utf8 scripts\check_source_schema.py
venv\Scripts\python.exe -X utf8 scripts\check_source_values.py
```

判据：`verify_switch.py` 末尾必须是 `RESULT: ALL PASS` 且退出码 0；两个单独脚本 exit 3 = 拒跑（**这不是失败，是设计**）。`--keep` 保留 `probe` schema 与临时登记供排查。

九个缺口（含最像假绿的那条：`limit 200` 不带 `ORDER BY` 跳过脏行）与全部档位在 `docs/20261126_13_换源验收.md`（`DOC-55`）。量纲那一档后来单独改过：判据从看极值改成看中位数——一个 `150` 脏值不许掩盖整列换基准，反过来脏值也不许被当成量纲证据（`DOC-56` 的 e8/e9 是成对的）。

再往后是**换客户时真正会出事的那一层：折法**。`closed_states` 只说了「哪些词算闭环」，没说「折成我方哪一态」——折法缺了，保护集（有未闭环单、不许删的设备）会静默失真，而且不报错。`client_b_odoo` 已登记：闭环 `done`/`cancel`、五条 `vocab_fold`、缺口 `已合并` 显式认领、`work_order_state_stage_conflict` 声明不适用（Odoo 的 `stage_id` 是看板列，不是终态）。

「声明不适用」本身也要能证伪：`unsupported_checks` 现在是 `{check_id: 理由}`，判据 id 登记在顶层 `checks` 里（what / reads / 落点 / 外部对照），跑判据只走 `app/ds/checks.py::run_check` ——它先过 `check_applies()`，声明不适用的直接返回 `not_applicable` 且不读数据，返回值里的 `ran` 是「实现有没有被调用」的诚实信号。`client_b` 声明了看板判据不适用后，仍有一条 `status_vocabulary_coverage`（只管「这个词我认识吗」）在跑，避免「声明把整家客户的判据关空」。
但这套东西的完备性架在三个隐含前提上，每一个都能单独塌。**入口**：E 只看得见走 `run_check` 的调用，有人直接 `import` 实现就绕过 `check_applies()` —— 所以 `bypass_problems(root)` 用 AST 扫全仓库，报 `from app.ds.checks import <实现名>` / 直接调用实现名 / 访问 `_RUNNERS`，解析失败的 `.py` 也报（扫不了不等于没绕过）。**词表归属**：看板关闭词属于客户的看板列，不属于判据 —— `client_a.stage_board_closed` 按客户登记，缺词抛 `CheckNotConfigured`（空词表会让 `stage not in []` 恒真，判出一批假红）。**字段面**：`state` 由 `vocab_fold` 管、`stage_id` 由判据词表管，剩下的 `priority` / `maintenance_team_id` 没人管就会按字面比 —— 数字比数字永远「能跑」，只是判错。按一手样本（`07_外部样本/odoo-maintenance-model.py` 第 291/307 行）分别处理：`priority` 四档同构做恒等折法（不声称标签语义等价），`maintenance_team_id` 是 `Many2one` 的整数 id、我方是文本 `TEAM-n`，没有对方团队字典就映射不了 → 进 `unsupported_columns` 并写理由。
判据从 A–E 扩到 **A–H**：F 扫入口绕过，G 查 `judged_fields`（未覆盖 / 空折法 / 声明无理由 / 折法键不在表里），H 把 `counterpart` 变成对账。证据在 `docs/20261126_17_判据的边界.md`（`DOC-59`）；`DOC-58` 的第 1、3 条未决到此解掉。

最后一块是**同一条规则写了四遍**：页面行标、页面 KPI、`verify_ui.py` 的期望值、治理判据各一份，词都硬写。前两份已收进 `mock-mes/api/static/flag.js`（页面两处都调它），`counterpart` 从一句文本变成结构（`file` / `entries` / `words_client` / `extra_rules`），判据 H 做四件事：入口存在、词与登记逐字对齐、期望值不许自造词、**同一批行喂两侧按工单号比集合**（不比条数——19 对 19 可能是一换一）。`node` 缺了报「跑不了就是没验」，不当通过。**H 第一次跑就红了且红得对**：页面只认「已完成」，判据认「已完成+已取消」，真数据里 `已取消`且看板未关有 9 张——页面少标 9 行红、KPI 少算 9；词对齐后两侧 red 都是 19 且工单号集合相同（KPI「两套状态对不上 25 / 60（红 19 · 橙 6）」）。页面判橙的「关板未关单」6 张 Python 侧没有判据，登记进 `extra_rules` 并在验收里钉死这 6 张确实存在。证据在 `docs/20261126_18_同一条规则写了四遍.md`（`DOC-60`）。

```powershell
# 折法验收：同一批 60 张工单换成 Odoo 词表，两侧保护集必须完全相同；再故意折错，看结论会不会按预期变
venv\Scripts\python.exe -X utf8 scripts\verify_k5_fold.py

# 不适用声明 + 入口绕过 + 词表归属 + 字段面：19 条红 / ran=False / 假入口被抓 / 换词表 19→15 / 折法覆盖真库
venv\Scripts\python.exe -X utf8 scripts\verify_unsupported.py

# 八条口径判据（A 索引 / B 未登记词 / C 拒跑 / D 折法 / E 不适用声明 / F 入口绕过 / G 字段面 / H counterpart 对账）；
# 换客户时把观测面一起换过去，否则查的是自己家的库
venv\Scripts\python.exe -X utf8 scripts\check_status_policy.py
venv\Scripts\python.exe -X utf8 scripts\check_status_policy.py --dsn=postgresql://postgres:postgres@localhost:5432/fde_client --table=probe.wo_b
```

`verify_k5_fold.py` 判据：末尾 `RESULT: ALL PASS` 且 exit 0，跑完 `probe` schema 必须已清。反例是**成对**的：只认 `cancel`（漏折 `done`）保护集 24 → 33 台，只认 `done`（漏折 `cancel`）24 → 41 台——两个方向多出来的不是同一批设备。实测与代价在 `docs/20261126_15_换客户折法验收.md`（`DOC-57`）。

`verify_unsupported.py` 判据同样是 `RESULT: ALL PASS`。三条硬证据：同一批 60 行，`client_a` 适用 → `ran=True`、红 19 条；`client_b` 声明不适用 → `ran=False`、`checked=0`；**只把声明去掉 → 立刻红 19 条**（「不适用」挡的就是每天 19 条假红）。再往后是 H 的九条：真数据两侧 red 19 = 19 且工单号集合相同、页面 6 张橙登记为差异、spec 词改回单值两条静层报、`indexOf < 0` 改 `>= 0` 动层报并列出两侧各多的号、counterpart 改回纯文本报、摘掉 node 报「跑不了就是没验」。再往后四组：真仓库入口绕过 0 命中、走 `run_check` 不误报、影子文件 `rogue.py` 被抓 2 条；看板词改成 `["进行中"]` 红 19→15、清空抛错；字段面撤掉两条声明各报一条、真库 `distinct` 与折法键集合相等。代价与未决见 `docs/20261126_16_不适用声明要能证伪.md`（`DOC-58`）与 `docs/20261126_17_判据的边界.md`（`DOC-59`）。

### 工位契约、缺口认领、整改单（I / J）

前三层都在答「这个值我认不认识」；这一层答「**这个行交不出工位，谁负责补**」。工单写「1号工位」、主数据写「产线A-01」，60 张单对不上 60 张。最省事的接法是拿 `md_device.work_station` 反推，实测只对 **20/60**、**40/60 与设备台账矛盾**（WO-0002 写 2 号工位，它那台 CX-102 却在产线A-01）——所以**后端不做推导**：`md_station` 给稳定键 `station_id`（`S-A01`…`S-D04`），明细侧按契约提交 `station_id` 或（`prod_line` + 工位文本），后端只查字典。文本不是工位写法（如「4号线」）、产线与业务码说反、(line,seq) 查不到或查到多个——全判红，不猜、不折、不给默认值。

判据 **I**（`scripts/check_station_contract.py`）报违约行与单号，并先查契约自己：`md_station` 有没有 `station_id` 列、id 合不合 `S-[A-D]\d\d`、有没有重复、是不是登记过的 16 行。判据 **J** 读 `data/mapping/data_contract.json` 的 `field_gaps`：没主没期或过期仍违约 → 红；已认领未过期 → 黄（不判死，但必须出现在输出里）；违约归零 → 自动闭合。到期自动转红——「暂时」不会变永久，是因为判据不认这个词。

判据红了要有一张能追的纸：`gov_remediation_order`（`mock-mes/sql/012_remediation.sql`）+ `scripts/raise_remediation.py`。同一契约同一张表只允许一张 open，重复跑是更新不是新建；`--close` **复跑归零才允许关闭**，剩 60 / 302 行时直接拒绝，关闭时把「复跑时间 + 违规 0」写成证据。`scripts/verify_station_governance.py` 七段自证：补 1 行 → 59 且解析 `S-A01`；probe 三行小表走完开单→拒绝→补全→关闭；到期反例；真库回原样。

```powershell
# 工位契约（I）与缺口认领（J）：60 / 302 行违约 + 两条缺口黄；红就 exit 1
venv\Scripts\python.exe -X utf8 scripts\check_station_contract.py
venv\Scripts\python.exe -X utf8 scripts\check_station_contract.py --today=2026-12-10   # 到期反例：黄转红

# 整改单：--raise 开/更新，--close 只认归零，--list 看单子
venv\Scripts\python.exe -X utf8 scripts\raise_remediation.py --list
venv\Scripts\python.exe -X utf8 scripts\verify_station_governance.py                 # 七段 ALL OK
```

证据与拒绝掉的那条路在 `docs/20261126_20_不兜底.md`（`DOC-62`）。

### 缺陷字段面（K）

缺陷页从 T10 起就把 5 行脏数据染了色：`rec 4` 未来时间（`2027-01-01`）、`5`/`6` 置信度 150 与 -10、`8` 批次空串、`10` 批次 NULL。但 Python 侧一条判据都没有——**颜色是页面自己判的，治理结论里什么都没发生**。这是 `DOC-60` 的同一种病换了个页面。

判据 **K** 补三条，登记在 `data/mapping/field_rules.json`，实现是 `app/ds/field_checks.py`：

- `conf_pct_range`：0–100，区间闭合；空值算「没给」不算「给错」；
- `captured_at_not_future`：**判定时刻可注入**（`--now`），否则页面取浏览器钟、判据取库钟，边界行会随机假红；
- `lot_no_blank_split`：**NULL 与空串分开**——查映射 vs 查录入，合并成一个「空」就把契约 R2 又抹平一次。

**另起一族、不塞进 `checks.py`**：`run_check` 的 ctx 是客户词表（按客户不同），缺陷规则没有客户差异；硬塞会让 E 判据拿工单行去喂它们。但约束不放松——同一入口 `field_checks.run()`、登记没实现就抛 `UnknownCheck`、F（入口绕过）的 AST 扫描扩到这一族。

```powershell
# 判据 K：红 5 行（4 / 5 / 6 / 8 / 10），exit 1，末尾落台账 run_id
venv\Scripts\python.exe -X utf8 scripts\check_defect_fields.py

# 验收：登记↔实现、阈值同源、按 rec_id 对账、改错阈值必须红、台账多一行
venv\Scripts\python.exe -X utf8 scripts\verify_defect_fields.py
```

实测评据 K 的红行 = 页面染色的行，按编号逐个相同（`['4','5','6','8','10']`）；反例把 conf 上界改成 200，对账报「conf: 页面多 ['5']，判据多 []」——对账真的会红。顺带拆掉第三份阈值：`mock-mes/scripts/verify_ui.py::expect_defect` 的 `100/0` 改为从登记读。缺陷页也补了一行 KPI：`脏行 5 / 302（越界 2 · 未来 1 · 空批次 2）`。证据在 `docs/20261126_22_缺陷字段面.md`（`DOC-64`）。

### 判据自己有没有在工作（可观测性）

前四层都在判数据，没有一层判**判据**。判据要靠人开终端，今天跑了不等于明天跑；结果停在 stdout，362 行有没有变化要靠记忆；库里的数据新不新，没有任何一页能答。这一层补的是证据，不是再加一条判据。

`mock-mes/sql/013_observability.sql` 建 `gov_check_run`（`check_id / ran_at / duration_ms / status ∈ ok|warn|fail|error / red_count / dataset / code_hash / details`），`app/ds/runlog.py` 提供 `record` / `latest` / `staleness_hours`。两条判据脚本改成**默认落台账** + `--no-record`：`check_station_contract.py` 的 `red_count` 是**违约行合计**（`details.red_metric=violating_rows`），`check_status_policy.py` 的是**失败判据条数**（`failed_checks`）——两种量不混成一个数，否则趋势线没有意义。两条硬规则：写台账失败要打 `stderr`（观测缺一条不能让结论变绿）；`staleness_hours()` 从未跑过返回 `None`，调用方必须当红。

数据侧三个信号在 `mock-mes/api/obs.py`：接口指标（300 样本环形缓冲，`p50/p95/max`、`2xx/3xx/4xx/5xx`、最慢 5 条、`top_paths`）、数据新鲜度（9 张表，`stale>24h`，**`future` 单列**——`-849 h` 不是「很新」而是未来时间脏值；清单唯一在 `fde-diagnosis-agent/data/mapping/freshness_map.json`，T32 起**判据与页面读同一份**，读不到就 `RuntimeError`，不回落到内置副本）、运行台账（每条判据 `hours_since` / `silent>24h`）。接口是 `/healthz`（真连库，失败 503）、`/v1/obs/summary`（三块一次取全）、`/v1/obs/{api,freshness,runs}`；页面第五页「判据运行」。

```powershell
# 判据默认落台账，末尾打印 run_id；加 --no-record 只判不记账
venv\Scripts\python.exe -X utf8 scripts\check_station_contract.py     # I fail 362 行 / J warn
venv\Scripts\python.exe -X utf8 scripts\check_status_policy.py        # A–H 全 ok

# 在后端目录：六段验收（连库 / 计数 / p95 / 陈旧 / 未来时间 / 静默 / 不写台账）
cd ..\mock-mes; python -X utf8 scripts\verify_obs.py
```

实测：台账 `run_id=1 station_contract fail 362 95ms`、`run_id=2 status_policy ok 0 1546ms`；`verify_obs.py` O1–O6 全 `[ok]`（连库 82 ms、p95 84.7 ms、工单表 7497.7 h 陈旧、缺陷表 -849.3 h 未来、30 h 静默、`--no-record` 2→2）；`verify_ui.py` 10 组 ALL PASS。

顺手查出验收脚本自己的一个 bug：`verify_ui.py` 的 `text()` 用非贪婪正则取 `id="kpi"` 的内容，遇到内层 `<b>…</b>` 就在第一个 `</b>` 前停住——之前所有 KPI 断言比的都是被截断的字符串（只判空，所以没造成假绿）。改成取整个 `<span id="kpi">` 段再匹配。证据在 `docs/20261126_21_可观测性.md`（`DOC-63`），未做的四条风险（4xx 未拆路径、24 h 阈值是拍的、指标只在内存、无告警通道）也写在那里。

### 中控台与推送（T23）

可观测性回答「判据跑没跑」，回答不了客户的下一句：「那谁来做、做到什么算完？」判据红了只是屏幕上的十几行字，整改单要人手工开——**系统很诚实，但没人在听**。

T23 把「红」变成一条**事件**：表 `gov_alert`（`mock-mes/sql/014_alerts.sql`）用 `dedup_key` 做身份、`seen_count` 数「存在几轮」、三态 `open/acked/closed`，唯一索引 `where state <> 'closed'` 让「复发」也可数。判定规则在 `app/ds/alerts.py`（纯函数，不连库）：

- **同一批红再跑一次不推**——只有「从绿转红」或「红行出现新编号」才叫醒人，其余只涨 `seen_count`；
- **变绿只写「复跑归零」，不写「已修复」**——修没修好由复跑证明；
- **判据静默单独一类**——它红的是「没人看」，不是数据；
- 行级按**编号比集合**，老台账只有条数时标 `baseline`，不假装「新增 0」。

页面是同一进程里的第二张皮（深色，`/console` 与 `/v1/alerts` 都在 8021，不另开服务），**只读、不给关闭按钮**：按钮会把「关掉」与「修好」变成同一个动作。推送顺序是 `判据 → 台账 → 事件 → 通道`：默认只落投递箱，`--webhook` 才外发，**外发失败写进 `detail.delivery` 且不当作已推**。

```powershell
# 扫最近两次运行 → 开/关事件（有新增 exit 1，没事 exit 0）
venv\Scripts\python.exe -X utf8 scripts\raise_alerts.py
venv\Scripts\python.exe -X utf8 scripts\raise_alerts.py --list
venv\Scripts\python.exe -X utf8 scripts\raise_alerts.py --ack=1 --by=张工
venv\Scripts\python.exe -X utf8 scripts\raise_alerts.py --close=1 --reason="复跑归零，2026-12-01 验收"

# 验收：事件状态机 A1–A7
venv\Scripts\python.exe -X utf8 scripts\verify_alerts.py
```

实测：2 条活事件（工位归属 362 行 / 缺陷字段 5 行），轮次看页面当前值（只会涨，不写死）；页面环形 362 / 5 / 0（98.6% 集中在工位归属）。`verify_alerts.py` A1–A7 全 `[ok]`，`mock-mes/scripts/verify_console.py` C1–C9 ALL PASS（无外网资源、五个数字与接口逐项相等、趋势恰三条），单测 18 条、全量 594。证据与「没做什么」（无值班表、阈值是拍的、无实时推送）在 `docs/20261126_23_中控台与推送.md`（`DOC-65`）。

### 一条命令巡检 + 扫描自检（T24）

上一版有个洞：**事件是扫描生成的，但扫描本身没记录**。页面显示「未处理 2 · 违约行 367」，却答不出这组数字是五分钟前还是上周——判据静默有 KPI，扫描静默没有。

四件事：

- 每次真扫完落一行 `check_id=alert_sweep`，`red_count` 口径是**新增推送条数**（`details.red_metric=pushed_events`），不是违约行数；
- 中控台第三张卡改成「事件扫描」，值取扫描年龄；超过 24 h 或从未扫 → 卡片转红 + 顶部横幅写明恢复命令；
- `scripts/patrol.py` 一条命令按顺序跑完：三道判据 → 事件扫描。退出码 0 无事 / 1 有新事件 / 2 有环节崩了（**崩了不许当红也不许当绿**）；
- 顺手补两处：`/v1/obs/api` 增 `errors_by_path`（以前只有 `errors: 31`，答不出哪条接口在坏）；`obs.record` 跳过 `/favicon.ico`（浏览器自己来要的 404 不是接口故障）。

```powershell
# 一条命令巡检（默认只落投递箱；有新增事件 exit 1）
venv\Scripts\python.exe -X utf8 scripts\patrol.py

# 验收：P1–P6（一条命令 / 自检口径 / 不重复推 / 错误按路径 / 横幅 / 静默置位）
venv\Scripts\python.exe -X utf8 scripts\verify_patrol.py
```

实测 `patrol.py --quiet` 输出 `[红] station_contract` / `[绿] status_policy` / `[红] defect_fields` + 扫描 `run_id`；自检行 `alert_sweep ok pushed 0`，复跑 exit 0 且自检行 +1。静默横幅用「把三行 `ran_at` 临时改到 30 h 前、截完逐行还原」验过（`out/ui/console-stale-1280.png`）。`verify_patrol.py` P1–P6 全 `[ok]`，`verify_alerts` / `verify_console` 仍全 PASS，单测 594。证据在 `docs/20261126_24_巡检与自检.md`（`DOC-66`）。

### 收口演示：认领 + 补一行 + 复原（T25）

前两轮证明了「判据会红」「数字是现在」，没证明**有人动手之后系统跟得上**。`scripts/demo_closeout.py` 一条命令把三段连起来，默认全程可回放：

- 认领：`#1 open → acked`（`--by` 必填，没有责任人的认领等于没认领），`seen_count` 不动；
- 补一行：拿 `md_station` 的「产线A」试算 `(产线A, 第1工位) → S-A01`，真写一行 `prod_line` 再复跑 → **362 → 361**，且只少 `wo_station_identity#WO-2026-0001` 这一条编号；
- 复原：`prod_line` 回 NULL + 复跑 → 362，**整表指纹与基线逐字相同**（`df7c564b4185077b`）；复原放在 `finally`，崩了也先退回去再报错。

顺手补的洞：趋势线纵轴从 0 起，1 行变化只有 0.1px，图上永远平——不改纵轴（拉开等于把噪音画成悬崖），改为数字右侧加「较上一次」`−1 / ±0 / +n`，`verify_console.py` 加 C7c/C7d 锁住。

```powershell
# 六段全套（结束复原；加 --keep-ack 认领留在页面上）
venv\Scripts\python.exe -X utf8 scripts\demo_closeout.py
venv\Scripts\python.exe -X utf8 scripts\demo_closeout.py --dry-run          # 只打印计划
venv\Scripts\python.exe -X utf8 scripts\demo_closeout.py --shot=out\ui\console-fix-visible-1280.png

# 验收：V1–V6（不写库 / 只少一行 / 复原三项一致 / 认领还原 / 不留台账 / 独立重算）
venv\Scripts\python.exe -X utf8 scripts\verify_demo_closeout.py
```

实测：`362 → 361 → 362`，`missing=['wo_station_identity#WO-2026-0001']`，指纹两侧同为 `df7c564b4185077b`；页面 367 → **366**（工单 361，趋势 `−1`，事件 #1「已认领」）；`verify_demo_closeout.py` V1–V6 ALL PASS；反例 `--line=产线Z` → `exit 2` 且不写库。代价写清：每次彩排留两行台账（361/362）、`seen_count` +1。证据与「那一行是假设不是真相」的口径在 `docs/20261127_25_收口演示.md`（`DOC-67`）。

### 常见问题目录：让客户数得出「有多少种毛病」（T26）

上一版中控台只有两条事件，看着像「只做了两件事」。原因不是判据少——契约断言、隔离区、源端值域三处早就在红/黄，只是**没落台账的判据在中控台上等于不存在**。这一轮补两件事：

- **登记客户侧 8 类问题**（归属 / 字段 / 隔离区 / 值域 / 结构 / 口径 / 逾期 / 静默）：`app/ds/issues.py` 是唯一源，`scripts/seed_issues.py` 同步进 `gov_issue_catalog`，页面报「登记 8 类 · 今日命中 4 类」，两个数分开念；
- **把已有判据接进事件流**：`scripts/collect_issues.py` 子进程跑 `check_data_contract.py` / `check_source_values.py` 的 `--json`，只搬运作台账，不做第二套判定。

三处口径写死（错一处客户就会问）：`red_count` 三种单位（行 / 件 / 列，标题按单位换字）、值域判 `warn` → 事件必须是黄、静默的样本不许取 `alert_sweep.red_count`（那是推送条数）。

```powershell
# 目录（改 Python 后同步；--check 只比对）
venv\Scripts\python.exe -X utf8 scripts\seed_issues.py
venv\Scripts\python.exe -X utf8 scripts\seed_issues.py --check

# 接线（--no-record 只看不写；exit 1 = 有红或有黄）
venv\Scripts\python.exe -X utf8 scripts\collect_issues.py

# 验收：I1–I5（目录一致 / dry 不写库 / 只多两行且契约数=隔离区行数 / 事件带类别 / 0 样本不建事件）
venv\Scripts\python.exe -X utf8 scripts\verify_issues.py
```

实测：`data_contract fail 1 件`（隔离区 `ts_in_future` 1 条）+ `source_values warn 1 列`（`conf_pct` 150 / −10），台账 `run_id=46/47`；事件 4 条（红 3 / 黄 1），页面 `4 / 8 类`、目录 8 行、事件流带「类别」列、趋势 5 条；`verify_issues.py` I1–I5 ALL PASS，`verify_console` C1–C10e ALL PASS。截图 `mock-mes/out/ui/console-catalog-1280.png` / `-1024.png`；口径与「剩下 4 类怎么说」在 `docs/20261127_26_常见问题目录.md`（`DOC-68`）。



### 问题数据指向目标数据：点进一条事件看具体行（T27）

上一版中控台能说出「40 行没有闭环」，但客户问不了下一句：**哪 40 行、长什么样、改哪一栏**。这一轮把三问答上：事件标题变链接 → `/problem?alert=<编号>`，一屏给出行表、原样值、改哪一栏。

- **只按编号回查，不重算判据**：编号在 `gov_check_run.details.ids`，事件只存 `run_id` 指针；编号 → 目标表读 `gov_issue_catalog.targets`（Python 源 `app/ds/issues.py`，`seed_issues.py` 同步）；行 → 片段由 `mock-mes/api/problems.py` 按主键取。
- **新判据 L 报警闭环**（`scripts/check_alarm_ack.py`）：`biz_alarm` 40 行 `acked_by` 与 `cleared_at` 同时为空——前三类都在说「填得对不对」，这一类说的是「没人接、没人销」。两列分开记（`acked_missing` / `cleared_missing`），编号 `alarm:<id>`。
- **口径更正**：`data_contract`（跑 `fde_sandbox`）与 `source_values`（跑 `client_a` 的 CSV）**撤出客户事件流**（`scope=external`），历史 #6/#7 关闭理由写「口径更正」；目录 KPI 改为**客户库 3 / 6 类**，外部 3 类单列。上一轮把它们接成客户事件，客户点进去会发现那行不在自己库里——这是我的口径错，不是数据修好了。

```powershell
# 判据 L（红了 exit 1，是正常的）
venv\Scripts\python.exe -X utf8 scripts\check_alarm_ack.py
venv\Scripts\python.exe -X utf8 scripts\check_alarm_ack.py --no-record

# 目录同步（scope/targets 也在这张表里）
venv\Scripts\python.exe -X utf8 scripts\seed_issues.py

# 验收：P0–P5（外部不进事件流 / 行数=编号数 / 抽样对账 / 指引可取到 / 空值照原样 / 404）
venv\Scripts\python.exe -X utf8 scripts\verify_problem.py
```

实测（2026-11-27 00:4x）：事件 3 条（红 3）、违约行 362+5+0+**40 = 407**、台账 `run_id=69`（报警）/`70`（自检）；明细页 #1 拿到 60 工单 + 302 缺陷、#2 五条（`conf_pct` 150 / −10、`captured_at` 2027-01-01、`lot_no` 空）、#9 四十条报警两列全空；`verify_problem.py` P0–P5 ALL PASS，`verify_console` C1–C12d ALL PASS。截图 `mock-mes/out/ui/console-problem-1280.png`、`problem-alarm-1280.png`、`problem-defect-1280.png`；口径与三问在 `docs/20261127_27_问题数据指向目标数据.md`（`DOC-69`）。


### 无样本演红 + 定时巡检：把「它红过吗」「谁在跑」答上（T29）

上一版有两个地方答不实：`source_schema`（结构漂移）页面写「未跑」，`status_policy` 的 B 项全绿——客户会追一句「**它红过吗**」；巡检也全靠人敲，客户会追「**明天你不在呢**」。

- **「未跑」的根因不是做不到**：这个判据从来不落台账（只打终端），所以跑到绿也没人知道跑过。接 `runlog`（`red_count` = 漂移项数、`details.red_metric=drift_items`）、进 `patrol.py`（5 道 → **6 道**），页面「今日样本」从 `未跑` 变 `0`。判据没台账，在中控台上就等于不存在。
- **`scripts/probe_red.py` 两个临时观测面当场演红**：临时 CSV 改一列名 + 加一列 → S1 增/删列 + S4 疑似改名、`exit 1`；`fde_sandbox` 临时表 3 行含「完成待确认」→ B 项 `unknown_states=['完成待确认']`。跑完必删，**客户库工单指纹演练前后逐字相同**；反例不红就 `exit 1`，不拿临时表当客户案例。
- **单实例锁**：`patrol.py` 撞车时后来者 `exit 75` 让路（`--lock-ttl=900` 允许抢崩溃留下的锁），避免一次巡检写两行台账、`seen_count` 推两轮。
- **定时入口 + 计划任务**：`scripts/patrol_hourly.py`（日志按天 UTF-8、凭据只从 `FDE_ALERT_WEBHOOK` 继承）＋ Windows 计划任务 `FDE-Patrol` 每 30 分钟；Linux 换成 `crontab` 调同一份入口。
- **踩坑**：先用 `.ps1` 做壳，python 按 UTF-8 写、PS 5.1 的重定向按 GBK 解码再按 UTF-8 存盘，日志两头各错一次——壳改成 python 自己写文件。

```powershell
# 两个 case 都当场红（客户库指纹不变才算过）
venv\Scripts\python.exe -X utf8 scripts\probe_red.py
venv\Scripts\python.exe -X utf8 scripts\probe_red.py --case=status_policy

# 源端结构判据（原来不落台账，现在落；红 exit 1）
venv\Scripts\python.exe -X utf8 scripts\check_source_schema.py

# 巡检入口（计划任务跑的就是它）
venv\Scripts\python.exe -X utf8 scripts\patrol_hourly.py

# 验收：任务/间隔/今日日志/锁让路/仓库无 webhook
venv\Scripts\python.exe -X utf8 scripts\verify_schedule.py
```

实测（2026-11-27 11:10）：计划任务 `LastRun=11:10:10`、`LastResult=0`、下次 11:40:40，日志「判据 6 道 · 事件扫描 无新增」；`probe_red.py` 两 case 都红且全部还原、指纹 `e21014390743de1f23f78ae2f188e654` 一致；`verify_schedule.py` 8 ok / 0 fail。

### 告警出站：群机器人通道，以及飞书自建应用的判决（T30）

T29 留下的坑是「真实推送通道没地址」。这一轮把它补上，同时把飞书自建应用那条线判死：

- **判决**：同一接口三组对照——真凭据 `21001`、错 secret `10014 app secret invalid`、错 app_id `10014 app id not exists`。app_id 与 secret 两关都过之后才命中策略拒，所以不是填错；官方客服回复确认是账号级接入管控。权限、事件订阅、发布版本都不再是变量。
- **替代**：群自定义机器人 `bot/v2/hook` 不需要 `tenant_access_token`、不受该策略管控，能单向推文本；收消息与卡片按钮回调做不到。
- **两个坑**：群侧开了关键词校验（`判据`），不含就报 `19024`，所以把「判据告警」写进 `raise_alerts.py` 的正文前缀；`raise_alerts.py` 补了最小 `_load_dotenv()`（只补缺、环境变量优先），地址只在本机 `.env`。
- **实测**：插一行 `conf_pct=120`（`rec_id=9002`）→ 判据 5 → **6** 行（`run_id=197`）→ `raise_alerts` 推 1 条（`run_id=198`，`channel=feishu`）→ 群里收到「6 行（新增 1）」→ 删行复原 → 判据回 5（`run_id=199`）→ 全表指纹 `52c0a263…` 逐字相同、违约行仍 407。

```powershell
# 判据 → 事件 → 通道（webhook 从 .env 读，仓库里没有地址）
venv\Scripts\python.exe -X utf8 scripts\check_defect_fields.py
venv\Scripts\python.exe -X utf8 scripts\raise_alerts.py
venv\Scripts\python.exe -X utf8 scripts\raise_alerts.py --dry-run   # 只看将要推什么
```

判决过程与三问在 `docs/20261127_29_告警出站与飞书判决.md`（`DOC-71`）；飞书侧冻结结论同步进 `docs/20261121_02_双入口工程表.md`。

### 数据新鲜度：页面与判据读同一份登记（T32）

上一版新鲜度只是「看得见」：`mock-mes/api/obs.py` 内置 9 张表清单，中控台 KPI 写「陈旧 4 表 / 未来 1 表」，但没有任何判据、台账、巡检在管它——客户问「**这 4 张哪天变 5 张，谁会告诉你**」时只能答「我下次看页面」。更麻烦的是清单只活在页面代码里，判据要管就得再抄一份，那就是第二套口径。

- **单一源**：`data/mapping/freshness_map.json` 记「表 - 事件时间列 - static 标记」，页面与判据都读它；`obs.py` 读不到就 `RuntimeError`（宁可 500，也不静默用旧副本）。
- **static 标记**：客户库是 2026 时间轴的静态种子，任何 24h 阈值都必然判陈旧——所以 8 张表标 `static:true` 跳过判红，只有 `gov_check_run.ran_at` 按实时判。**「陈旧 4 表」是样本身份，不是客户数据在漂**，这句话得能当场说清。
- **判据 F1/F2**：`scripts/check_freshness.py`，F1 超阈值、F2 未来时间，落台账 `check_id=freshness`、`red_metric=stale_or_future_tables`、`details` 带 `ids/stale/future/static_skipped/threshold_hours`；`--no-record` 只判不记。
- **进巡检**：`patrol.py` 第 7 道。判据不进巡检 = 中控台上等于不存在（T29 的同一课）。
- **故意不进事件流**：一开事件，5 个表级项就会变成常红事件，事件 3 → 4、违约行 407 → 412，「客户库命中 3 类」的口径当场作废。要开的前提是换成时间轴会走的样本或按表拆事件，不属于答辩前该做的事（`DOC-73`）。

```powershell
# 只判不记账（看 9 张表的 staleness / 未来时间）
venv\Scripts\python.exe -X utf8 scripts\check_freshness.py --no-record

# 落台账（会写 gov_check_run）
venv\Scripts\python.exe -X utf8 scripts\check_freshness.py

# 巡检里第 7 道
venv\Scripts\python.exe -X utf8 scripts\patrol.py
```

实测（2026-11-27 13:11）：9 张表、红 0；`gov_check_run` 最近 0.2 小时前 ok；`biz_defect_record` 最近 2027-01-01（−834.8 小时，未来时间）但 `static` 跳过；重启 8021 后 `/v1/obs/freshness` 仍报「陈旧 4 / 未来 1」，但 `threshold_hours` 与 `static` 已来自同一份 json；巡检「判据 7 道 · 事件扫描 无新增」，`verify_schedule.py` 9 ok / 0 fail、`verify_obs.py` 六段全过、`verify_console.py` C1–C12d 全过、单测 594 OK。机制与边界见 `docs/20261127_31_数据新鲜度同源.md`（`DOC-73`）。

### 处置清单：407 行能带走，但销账不靠点一下（T33）

T27 把事件翻成了「哪几行、改哪一栏」，客户下一句是「那谁去做」。这一轮补的是「拿得走」，边界画在销账上：

- **接口先出 CSV**：`GET /v1/problem/{alert_id}/export.csv`，复用 `problems.problem()` 同一套取数、按 200 行翻页取全（362 行不会只给 200）；14 列，含「先做这一步」「改哪一栏」「该行原值(JSON)」「台账 run」「判据跑的时间」；`utf-8-sig` 带 BOM，Excel 双击不乱码。
- **一键导出**：`scripts/export_actions.py` 把三条活事件合并成一份 `out/actions/待处置清单_YYYYMMDD_HHMM.csv`，行数直接取接口的 `ids_total`，不查库、不数第二遍。
- **只导出，不代填**：不写回 `acked_by` / `cleared_at`。页面写明「认领与销账仍只认同一道判据复跑归零」。
- **没有「认领」按钮**，三个理由：与「关闭只认复跑归零」冲突、写回等于代填客户业务事实、8021 用的是 `ro_reader` 只读账号——写入口会把「后端只读」这条保证拆掉一半。

```powershell
# 一条事件：浏览器打开明细页点按钮，或直接取
curl.exe -s -o alarm9.csv "http://127.0.0.1:8021/v1/problem/9/export.csv"

# 三条活事件合并（计划任务/彩排前都可以跑）
venv\Scripts\python.exe -X utf8 scripts\export_actions.py

# 验收：P0–P5 原样 + P6a 407=407 / P6b 14 列 / P6c 导出不改数据 / P6d 404
venv\Scripts\python.exe -X utf8 scripts\verify_problem.py
```

实测（2026-11-27 13:21–13:23）：#1 → 362 行、#2 → 5 行、#9 → 40 行，合计 **407**；一键导出 246,551 字节、前三字节 `EF BB BF`；未知参数 `exit 2`；`verify_problem` P6 四项全 PASS，导出后 `acked_by`/`cleared_at` 仍 40 条空（**导出没有顺手改数据**）；`verify_console` C1–C12d、`verify_ui`、`verify_obs` 六段均无回归。截图 `mock-mes/out/ui/problem-alert9-export-1280.png`。边界与「认领台账为什么不做」见 `docs/20261127_32_处置清单与销账边界.md`（`DOC-74`）。

### 跨表引用一致性：填充率 100% 也能指向不存在的东西（T34）

前八类判据都在看「一张表内部对不对」。客户真正会踩的另一种坑是跨表：缺陷表每一列都填了，但它说设备是 `CX-999`，`md_device` 48 行里没有这台机器——**join 一次才现形**。

- **判两条**（编号唯一、客户不会有第二套叫法）：缺陷 `equip_no → md_device.equip_no`、维修单 `rec_id → biz_defect_record.rec_id`。实测前一条 **1 行孤儿**（`rec_id=9001 / CX-999`），后一条 0 孤儿（正向对照，证明不是见谁都红）。
- **不判两条，并把原因写进台账 `not_compared`**：工单 `station_no → md_station.station_no`（工单写「1号工位」、主数据写「产线A-01」，60 行全对不上）、缺陷 `lot_no → 检验批 lot_no`（`B20260401` vs `LOT-A-20260301-01`，302 行 0 命中）。按字面 join 判会造 **60 条假红**，一次假红就把「红 = 真有问题」的信任赔进去。
- **进巡检第 8 道**；**这一条真红，但先不进事件流**：台账有 `run_id`、编号可回查、每 30 分钟跑一次；接事件要 3 → 4 条事件、407 → 408、手卡与录屏稿全改，而它只有 1 行。定稿后一条 PR 接上。

```powershell
# 判据 M：红 exit 1（红是结论，不是崩溃）
venv\Scripts\python.exe -X utf8 scripts\check_ref_integrity.py
venv\Scripts\python.exe -X utf8 scripts\check_ref_integrity.py --no-record --json=eval/ref.json

# 验收：真红 / 正向对照 / 跳过带原因 / 参数与台账
venv\Scripts\python.exe -X utf8 scripts\verify_ref_integrity.py
```

实测（2026-11-27 13:29）：缺陷→设备 302 行 1 孤儿（`defect_equip#9001`）、维修单→缺陷 40 行 0 孤儿；`patrol_hourly.py` 输出「判据 **8 道**」并 `[红] ref_integrity`，`exit 0`；`verify_ref_integrity` R1a–R4c 全 PASS；`verify_schedule` S3 断言已改「8 道」、9 ok / 0 fail。为什么先不进事件流见 `docs/20261127_33_跨表引用一致性.md`（`DOC-75`）第五节。

### 明细翻页与编号深链：能翻、能点（T35 / T36）

README 限制 14 记着的口子——「明细页只截前 50 行、没有翻页，362 行要自己调 size」——这一轮补上，同时把「打开 #x」落到人看的页面：

- **翻页（T35）**：后端 `page/size` 早就支持，缺的是页面。URL 用 `?alert=N&page=P&size=S`（`size` 夹 10–200，默认 50），底部页码条（当前页高亮、两侧各一页、超 7 页折 `…`）、另给「每页 200」。**同一页号作用于每张表**——一条事件跨两张表（工单 60 + 缺陷 302）时页号统一才可复述。
- **编号深链（T36）**：每行「打开 #x」从 `/v1/...?q=` 的 JSON 改成 `/app/?q=<编号>#<视图>`，客户端会过滤出那一行、搜索框回填、右上「共 1 条」；旁边留小号 `JSON` 给复核。只在客户端有视图时走页面；**报警类没有客户端页，仍走 JSON——这一点明说，不装成有**。

```powershell
# 翻到第 2 页 / 一次看 200 行
http://127.0.0.1:8021/problem?alert=1&page=2&size=50
http://127.0.0.1:8021/problem?alert=1&page=1&size=200

# 按编号定位到客户端页
http://127.0.0.1:8021/app/?q=WO-2026-0001#work_orders

# 验收：P0–P6 原样 + P7a–P7d 翻页 + P8a–P8c 深链
venv\Scripts\python.exe -X utf8 scripts\verify_problem.py
```

实测（2026-11-27 13:31）：`alert=1` 第 1 页 50+50 行、第 2 页工单 10 行 / 缺陷 50 行；`/app/?q=WO-2026-0001#work_orders` 落到 1 条工单，`/v1/work_orders?q=` 同样 `total=1`；`verify_problem` P7a–P7d、P8a–P8c 全 PASS，`verify_console` C1–C12d、`verify_ui` 无回归。截图 `problem-alert1-page2-1280.png`、`app-deeplink-wo-1280.png`。取舍与局限见 `docs/20261127_34_明细翻页与编号深链.md`（`DOC-76`）。

### 备份能证明，静默不丢消息（T37 / T38）

C 档两件：一件是「客户问退不回去怎么办」，一件是「巡检半夜别吵人」。两件都不进判据、不改事件口径——事件仍 3 条、违约行仍 407。

- **备份与还原（T37 / C1）**：`backup_db.py` 出 `-Fc` dump + 同名 meta（sha256、`pg_dump` 18.6、**六表行数**、工单/缺陷整表指纹），meta **不落密码**；`restore_db.py` **只许还原到 `fde_client_restore*`**（`--target=fde_client` 直接拒、无旁路），文件头必须 `PGDMP`，`--exit-on-error` 且失败也收尾不留半吊子库，还原后行数/指纹逐项对账、不一致 `exit 1`。
- **静默窗口（T38 / C3）**：`FDE_ALERT_QUIET=22:00-08:00`。严格 `HH:MM`、半开区间 `[22:00, 08:00)`、跨午夜、零长度窗口不算静默。窗口内**事件照建、台账照记、不推**，在 `detail.delivery` 留 `deferred`；窗口外下一轮补推一次——「静默」不等于「丢消息」，也不等于「一直重试」。

```powershell
# 备份 + 还原到校核库 + 逐项对账（V1–V7）
venv\Scripts\python.exe -X utf8 scripts\backup_db.py
venv\Scripts\python.exe -X utf8 scripts\restore_db.py --dump=out\backup\<文件名>.dump --yes
venv\Scripts\python.exe -X utf8 scripts\verify_backup.py

# 静默窗口：窗口内压住、窗口外补推、配置错拦住（Q1–Q5b）
venv\Scripts\python.exe -X utf8 scripts\raise_alerts.py --quiet=22:00-08:00 --now=2026-11-27T23:30:00+08:00
venv\Scripts\python.exe -X utf8 scripts\verify_quiet.py
```

实测（2026-11-27 13:5x）：dump 91,157 字节、sha256 `94c83dc0…`、六表 60/302/120/40/16/48、工单指纹 `df7c564b4185077b` 与演示基线一致；`verify_backup` V1–V7 全 PASS（截断 dump 与 `.sql` 冒充都拒、`--target=fde_client` 拒、`keep=1` 只剩一份）；`verify_quiet` Q1–Q5b 全 PASS（窗口内「留在投递箱」且无「外发失败」、窗口外真推并清 `deferred`、`2200`/`22.00` 都 `exit 2`）；全仓单测 **603** 条（当日口径；现为 843 条）、`verify_alerts`/`verify_issues`/`verify_patrol` ALL PASS、`verify_schedule` 9 ok。取舍与局限见 `docs/20261127_35_备份与还原.md`（`DOC-77`）与 `docs/20261127_36_静默窗口.md`（`DOC-78`）。

### 答辩控制台：现场不敲命令（T39）

现场只有一个人、一块屏，原来要记 `FDE-Patrol`、`probe_red.py`、`demo_closeout.py` 三套参数。现在 8021 上多一个窗口 `http://127.0.0.1:8021/demo`，四个按钮跑的都是**既有脚本**：

- **开始巡检** → `patrol_hourly.py`（与计划任务是同一个入口，不是另写一份）
- **演红** → `probe_red.py`（临时表头 + sandbox 临时表，跑完自删，不碰客户库）
- **收口彩排** → `demo_closeout.py`（认领 → 补一行 362→361 → 复原，会留痕）
- **生成处置清单** → `export_actions.py`

**它是脚手架不是产品，四条边界都验过**：`demo.py` 里没有任何写 SQL（8021 的读面仍是 `ro_reader`）；只接受 loopback；`FDE_DEMO_OFF=1` 整页 403；动作白名单，白名单外 404；独占槽，连点第二次回 409（现场双击不会演两遍）。日志实时续读（`/demo/api/log?since=`），跑完显示 exit。

```powershell
# 换个端口起来后，先开这一页
http://127.0.0.1:8021/demo

# 验收：页面 / 白名单 / 互斥 / 只本机 / 真跑 / 读面未变 / 日志续读（D1–D8）
venv\Scripts\python.exe -X utf8 scripts\verify_demo.py   # 在 mock-mes 目录下
```

实测（2026-11-27 14:02）：连点两次 202 / 409；巡检按钮 exit 0、日志含「判据 8 道」、台账 `alert_sweep` 记 `ok`；处置清单出 `待处置清单_20261127_1402.csv`（407 行）；非 loopback 与 `FDE_DEMO_OFF=1` 都 403；`verify_console` / `verify_ui` / `verify_problem` 无回归、单测 603 条（当日口径；现为 843 条）。截图 `demo-console-1280.png`。边界与局限见 `docs/20261127_37_答辩控制台.md`（`DOC-79`）。

## 目录

```
app/
  graph/     nodes.py（11 个节点 + 4 个路由）、policy.py（判定）、io.py（取数与上下文）、compose.py（拼答案）、build.py、llm.py、state.py、persistence.py
  tools/     inspect.py（设备四面的取数）、manual.py、workorder.py、schemas.py、hints.py
  web/       server.py + static/index.html（多轮会话靠 localStorage 的 session_id）
  trace.py   轨迹落盘
data/        schema.sql、seed_generate.py、manual_seed.py、verify_seed.sql
eval/        trajectories.py（27 条，含 3 条多轮）、run_eval.py、conclusion_rules.py（结论判法）、
             check_criteria.py / check_verdict.py（判据夹具闸）、reference.py（参考解）、
             trials.py（pass^k：同一条跑 N 轮）、report_eval.json
mock_qms/    FastAPI 模拟 QMS（刻意复现"HTTP 200 但业务码在响应体"）
scripts/     run_case / replay / smoke_tools / smoke_qms / smoke_web / smoke_multi_turn / smoke_web_session / check_docs_index
              check_status_policy（A–H）/ check_station_contract（I/J）/ raise_remediation / verify_station_governance
              raise_alerts / patrol / demo_closeout / verify_alerts / verify_patrol / verify_demo_closeout
              seed_issues / collect_issues / verify_issues（常见问题目录与接线）
              check_alarm_ack / verify_problem（报警闭环判据、事件→目标行明细链）
              check_source_schema（S1–S4，落台账）/ probe_red（无样本演红）
              patrol_hourly（定时入口）/ verify_schedule（计划任务验收）
              raise_alerts 读 .env（`FDE_ALERT_WEBHOOK`）→ 群机器人单向出站；仓库不存地址
             check_ctx / prune_checkpoints / start.ps1 / audit_verify
docs/        工程清单、W0/W1/M3/M4、意图层改造、Checkpointer、流式输出、文档对账、
             校验层引用式溯源（08）、护栏架构设计参考（09，跨项目可搬）
             数据治理线：口径登记（DOC-52）、源端 S1–S4 漂移（DOC-53）、值域 S5（DOC-54）、换源验收（DOC-55）、
             量纲判据改中位数（DOC-56）、换客户折法验收（DOC-57）、不适用声明要能证伪（DOC-58）、
             判据的边界：入口/词表归属/字段面（DOC-59）、同一条规则写了四遍（DOC-60）、
             数据治理线 · 一页（DOC-61，现场材料）、`不兜底`：工位契约 / 缺口 / 整改单（DOC-62）、
             中控台与推送（DOC-65）、巡检与自检（DOC-66）、收口演示：认领/补一行/复原（DOC-67）、
             常见问题目录与接线（DOC-68）、问题数据指向目标数据（DOC-69）、无样本演红与定时巡检（DOC-70）、告警出站与飞书判决（DOC-71）、九类样本口径（DOC-72）、
             客户协同：口径确认单（DOC-80，可直接发给客户）、问题单现状与口径依赖（DOC-81，407 每一行凭什么算红）、
             判据规矩登记与确定违约行（DOC-82，5 行确定 / 402 行待口径）、
             白话首屏与三件事（DOC-83，首屏只答「几件事/真错多少行/几道题」）、
             答辩前一条命令自检（DOC-84，`mock-mes/scripts/pre_demo.py` 六段：服务/巡检/八个验收/页面口径）、
             身份适配三层（DOC-89，`app/auth.py`：oidc / gateway / off，角色对齐台账 owner）、
             并发闸与持久化同库（DOC-90，`--limit-concurrency 12` + PG advisory lock，同会话并发即 409）、
             超时分层落点图（DOC-91，六类超时处置逐条指到代码行与数字，标出未落四条）
             部署落点（DOC-92，`deploy/` 的 systemd + Nginx 最小版：19 条自检、SSE 3000 倍差、七条反证）
              架构欠账回顾（DOC-95，三处层内边界 + 四处欠账 + 三步修复序与验收判据）
              修复①记录（DOC-96，校验链搬进 app/graph/claims.py：nodes.py −1,351 行、verify() 27 行、642 全绿）
              修复③记录（DOC-97，五路径契约测试 6 用例 + CI contract job：648 全绿〔当日口径，现为 843 条〕、契约单独 0.39 s）
             00_文档索引.md 是全部文档（`DOC-01`–`DOC-119` + `W0-01`–`W0-04` + `DATA-01`）的状态表：哪篇能引用、哪篇只是历史，先看它
deploy/      交付形态（不是演示脚本）：fde-agent.service（systemd，Restart=on-failure、加固、写权限只开 runs/logs）、
             fde-qms.service（mock QMS 独立成 unit，8010 只绑 127.0.0.1，agent 的 Wants= 目标）、
             fde-agent-nginx.conf（SSE 关缓冲、read_timeout 400s、limit_conn 20 让应用先拒）、
             install.sh（五步每步回读，离线 wheel，不自动启动）、verify_deploy.sh（17 静态 + 2 SSE = 19 条，每条都能破）、
             check_env.ps1（遥测/代理变量扫描）、README.md（拓扑、开关表、已知边界、回滚）
             wheels/ 不入库（.gitignore 已挡），需在同架构 Linux 上 pip download；
                     当前未生成，目录不存在时 install.sh 第 3 步直接 die
tests/       test_guardrails.py（护栏三项单测：归属校验 / 建单入参 / 观测隔离）
w0/          W0 模型选型验证（独立于主链路，刻意不套框架）
```

## 判据覆盖边界

判据本身也会说谎。这一节写的是**它现在测不到什么**，每条都能在代码里指到位置。
2026-12-01 做了一轮静态分析（读 `judge()` 的 23 项合取、`conclusion_rules.py`、
`_fact_audit`、`_terminal_hits`、`claims.py` 的计数口径），结论是：**归因与自证比判定强**。
没有改，理由在 DOC-117 §8（改了就要重跑 + 作废基线，收益是负的）。

1. **覆盖面极不均**：时间窗断言只有 A4（1/27）、反向断言只有 H2（1/27）、`cite` 阈值只被 T3 覆盖（1/27）；
   多轮 4/27，且只判「引用不越界」，不判跨轮结论一致性。
2. **阈值离实测值很远，抓灾难不抓退化**：27 条 `kw_rate` 全是 1.0（阈值 0.5）、`cite_rate` 最低 0.875（门槛 0.60）、
   步数全落区间。要红得坏掉一大截——所以 `pass^k` 100% 证明的是「没有灾难」，不是「没有退化」。
3. **引用只审结构化 `claims`**：数字写在 `conclusion` / `advice` 正文里不进 `qty`；
   `claims.py` 只在 claims **全空**时抓 `bare_conclusion`。留几条真 claim，再往正文塞一个数，引用闸看不见。
4. **`qty = 0` 时引用闸空转**（I1 / I3 / I4 / I7 / T3 五条）：没有带数字的 claim，`cite_floor_ok` 直接 True；
   T3 专门设的 `unsourced_max=0` 也因此空转。
5. **结论层仍是词表硬闸**：措辞一变就靠 `_META_NEG` 那 12 个词兜，倒装（「无污染？不成立」）看不见；
   逗号算分句边界，豁免偏窄（宁可误杀，不可放过）。
6. **`unknown_ok` 的「或」分支**：拿到 `device_not_found` 之后，结论即使写反也只进 `review_flags`、不判死
   （DOC-113 第四节留下的缺口）。
7. **设备事实回指只覆盖 7 个档案字段**（`FACT_FIELDS`），不含缺陷率、标定值、工单号——
   「54 条全指回」说的是档案字段，不是所有事实。
8. **两套禁词、两把尺子**：`_terminal_hits` 有否定 / 引号 / 逐字三类豁免，`forbid_words` 是纯子串、零豁免；
   T1 的「直接设为」与正确答法「不建议直接设为 80」只差三个字。

要往上走，不是调阈值（那只是沿 ROC 挪位置），而是换信号源：把判据从「读自然语言」改成「读结构事实」——
让结论只能由 `claims` 渲染、让工具返回结构化错误码。方向已经在 P1a 回显与渲染契约里，没做完。

## 已知限制

诚实清单，面试被问就靠这些：

1. **数据是造的**，`random.Random(42)` 确定性生成；相机/控制器型号是真的（Cognex In-Sight 2800 系列、
   Keyence CV-X450 + CA-H200CX、CA-DC21E），告警码与额定寿命是仿真实格式自编，没有抄任何厂商手册原文
2. **27 条样本量小，单次全量只是 `pass@1`**：当前基线是 `report_20261212_2324_5e4874a.json`（27/27、273.7 s、四轴 `da875b486e0c` / `3db180d82c32` / `4fefb1e1c376` / `2822fbbb87d9`），同一套夹具历史上在 23–24/26 之间摆动过，所以不能对外说「稳定 100%」。上一版引用的 11-29 那份 `81d8ebe` 是脏库假绿，已作废不再引用。
   `pass^k` 已经真跑过三次全量（`eval\trials.py --n=3`）：H2 误杀未修时 96.3%（26/27，CI [81.7%, 99.3%]），修完是 100%（27/27，CI [87.5%, 100]）——那次 `flaky` 空。**换到新基线后（21:30–21:57）第一次 k=3 只有 92.6%（27 条里 25 条三轮全过，CI [76.6%, 97.9]）**：抖动 `A4`（第 2 轮把窗口取成 426.9 天，判据上限 7 天）与 `M1`（引用里 `items` 1/2 条对不上仍被当成"文档冲突"结论），两组都是模型侧、不是判据侧，另两轮都过。**所以现在能说的只有「三轮里 25 条每次都过、两条各掉一次」；CI 下界 76.6%，同样撑不住「绝对稳定」。** 这两次 k=3 都在旧判据上做的。**本代（`grader_hash 2aec75747350`）也跑完了 k=3**（2026-12-04 23:17–23:28）：三轮 27/27、`pass^k` **100%（CI [87.5%, 100]）**、`flaky` 空、`window_mixed` 空（A4 三轮主窗口 6.9/6.9/7.0 天）；第 1 轮沿用 22:41 那份 `2241_544e74b`，另两轮 `report_20261204_2323_2e4a5a0.json` / `report_20261204_2328_2e4a5a0.json`，引用率 97.3% / 99.1% / 99.0%。**第一次尝试（22:54–23:08）跑出 40.7%，不是模型问题**：`reset_to_seed` 只重放 `002_data.sql`（devices 回旧值 `3号线`），`facts.client_a` 仍是 `align_client_mes` 对齐后的 `A线`，复位后两层必然分叉，14 条同时报「设备事实无法回指」；补 `align_client_mes --apply` + `sync_facts_from_stg --apply` 并断言 5 台 × 7 键全等后三轮全绿。成因与两条正式修法见 `eval/报告状态.md` 的 D-78、D-79。
3. **H5 曾经稳定失败，已于 2026-11-19 修掉**：用户说"是不是阈值太严"，模型当时接受这个前提、
   只在算法侧取证，没查标定（`drift_mm=0.42` 就在返回里）、也没按天看（11-07 是 15.4%，11-08 跳到 63.2%）。
   修法是在 `query_defect_log` 的工具描述里加两条约束（时间线是必查维度、用户带来的猜测不构成证据），
   **不是放宽判据**。改前 8 轮 8 次全失败，改后原话变成"方向不是判定阈值过严，而是标定漂移未被处置"
4. **终局判定靠关键词**，模型换个说法或出现在否定语境里会误判（CX-105 那条已实测到：结论写"不是镜头问题"也算命中"镜头"）
5. **每条只考一件事**，没有组合场景。多轮已进自动评测 3 条（`W1` 两轮、`M1` 三轮、`M2` 两轮），
   覆盖"补设备 / 换设备 / 问到术语再回来"；但五轮以上、含证据裁剪的长链路仍没有自动用例，只有手写 smoke
6. 每日样本仅 10–20 条，按日聚合波动大，看趋势要用 3 天以上窗口；5 台设备都有问题，没有健康对照机
7. ~~**告警码没有进向量库**~~ 已修：新增「告警码对照表 ALM-2026」9 块，`device_manual_chunks` 24 → 33 块。
   现在问"E-101 这个告警什么意思"，`search_manual` 首条命中即"E-101 相机未连接或通讯中断 / 告警码 E-101，等级 critical /
   常见原因：网线松脱、相机掉电"，结论能直接答。
   （`manual_seed.py` 是 `TRUNCATE` 后全量重灌，改它必须重跑，否则库里还是旧块。）
8. ~~**校验层实测 0% 拦截**~~ 已修（见 `docs/20261116_08_校验层引用式溯源与流式轨迹.md`）：
   旧逻辑随机编造 300 个百分比，177 个直接命中、123 个靠 `_recomputable` 全池凑数、拦下 0 个；
   且 `PCT_RE` 只匹配 `%`，绝对量（"累计 9200 小时""0.88mm"）完全不校验，所以"未溯源数字 0/24"
   其实是"一个数都没检查"。
   现在改成引用式溯源：结论里每个带单位的量标 `[k]`，校验层逐条比对。审计（`scripts/audit_verify.py`，
   8 条真实证据共 441 个数字）实测：编造百分比拦截率 **0% → 24% → 100%**（旧口径 → 弱溯源 → 强溯源），
   编造绝对量从"根本不校验"变成 **0% 放行**，真实值误报 0/300，标错角 152/152 全拦。
   端到端 CX-101：1485 字结论里 28 个数量、25 个带角且全部可溯源、0 拦截；
   未标角的 3 个退回全证据宽口径，界面单列、不计入引用率。
   （可靠来源：直接命中该条证据，或写出算式 `74%（=20/27）` 且分子分母都在该条证据里；
   靠两数相除凑出来的记 `recomputed`，放行但不算引用。）
   > 这一段是当时的改法。**`[k]` 编号现在已经不用了**——多轮下模型会按"我第几个查的"
   > 重建一套，跨轮必漂。现行契约是 `工具名{参数指纹}#字段路径`，见 `DOC-20`/`DOC-21`。
9. 未做：docker-compose 一键起环境（本机无 Docker，用 `scripts/start.ps1` 代替）；
   checkpoint 清理只有手动脚本（`prune_checkpoints.py`），没挂定时任务
10. **上下文摘要只有结论开头 80 字**，被裁掉的推理过程没保留，多轮深挖会重复劳动；
    `MAX_CTX_TURNS=2` 是按实测 token 拍的，没做 token 级控制
11. **同一 thread_id 并发不设防**：两个请求同时进同一会话会互相覆盖 checkpoint，LangGraph 不拦。
    Web 端一人一 session 天然隔离，多人共享 session 才会撞
12. **收口演示会留痕**：`demo_closeout.py` 每次彩排写两行台账（361 / 362），事件 `seen_count` +1。
    数字会动是它的目的，但「362」这个基线每彩排一次都要重新解释一遍；不想留痕就 `--no-record`，
    代价是页面不跟着动（`DOC-67` 第五节）
13. **常见问题目录是「登记 9 类、客户库今天命中 3 类」，不是 9 类全覆盖**：结构漂移已跑过（0 红，不是「未跑」）、
    口径判据全绿、没有逾期整改单、判据都在跑；`check_db_floor`（库约束 vs 设计，2 条不符）跑在 sandbox 且会插脏数据，
    属于平台自检，**故意没接进客户库的事件流**；数据新鲜度（陈旧 4 表 / 未来 1 表）2026-11-27 起已落台账、是巡检第 7 道，与页面读同一份 `freshness_map.json`，但**仍不进事件流**——客户库是 2026 时间轴的静态种子，一开事件就常红 5 条，会把「客户库命中 3 类」的口径和 407 的演示数字一起污染（`DOC-73` 第三节）
14. **明细页已能翻页（T35），但只是页级**：`?alert=N&page=P&size=S`（`size` 夹 10–200，默认 50）同一页号作用于每张表；要「翻到第 200 行」这种行级定位还得加 `offset`，演示用不到（`DOC-76`）。
   「打开 #键」2026-11-27 起落到 `/app/?q=<键>#<集合>`（T36，客户端过滤出那一行、搜索框回填），旁边留小号 JSON 供复核；
   报警类**没有客户端视图**，仍走 JSON——加一页报警属于冻结的视觉范围，这一条明说。
   `verify_problem.py` 会故意打一次 404（验未知事件），接口错误计数里会留一条 `/v1/problem/999999`——
   要干净演示就重启 8021（接口指标是内存态，重启即清零，既有设计）。
15. **定时巡检只在 Windows 计划任务里跑，且机器睡了就不跑**：`FDE-Patrol` 每 30 分钟一次、日志落 `logs/`，登录状态不在（注销/休眠）时任务不触发，恢复时 `StartWhenAvailable` 会补跑一次，但不保证准点；生产要换成 `crontab` / K8s `CronJob` 调同一份 `patrol_hourly.py`。**没有**失败重试 N 次、告警升级到二级接收人、值班表（`DOC-78` 第四节）；2026-11-27 起加了静默窗口 `FDE_ALERT_QUIET=22:00-08:00`——窗口内事件照建、台账照记、**不推**，在 `detail.delivery` 留 `deferred`，窗口外下一轮补推一次，所以「静默」不等于「丢消息」，但也不等于「一直重试」。推送通道已接上**群自定义机器人**（单向：只发不收、按钮点不动；地址只在本机 `.env`，仓库不存；群侧开了关键词校验，漏了会 `19024`）；飞书**自建应用**在这套账号下被判死（`21001` 账号级接入管控，见 `DOC-71`），所以现在落投递箱的只剩「没配 `.env` 的机器」。
16. **备份是手工一条命令，不在计划任务里**：`scripts/backup_db.py` 出 `-Fc` dump + meta（sha256 / pg_dump 版本 / 六表行数 / 两表指纹，**不落密码**），`restore_db.py` **只许还原到 `fde_client_restore*` 校核库**、还原后逐项对账。`out/backup/` 已进 `.gitignore`（含客户行原值）。
    没有增量 / WAL 归档 / PITR、没有异地与加密、没有每日自动还原校核——一致性级别是 `pg_dump` 的快照级，不是业务级；`--no-owner` 还原只证明数据与结构能回去，不重建角色权限（`DOC-77` 第四节）。
17. **8021 多了第二张面孔：`/demo` 是能触发脚本的演示脚手架**。它自己不写库（读面仍 `ro_reader`），按钮只 spawn `fde-diagnosis-agent/scripts/*`；只接受 loopback、`FDE_DEMO_OFF=1` 整页 403、白名单四个动作、独占槽连点回 409。**交付客户时必须关掉这一页**，否则「治理系统自己会跑脚本」会被当功能；日志落 `mock-mes/out/demo/`，不进仓库（`DOC-79`）。
18. **407 里有 402 行挂在两条客户还没回的口径上**：`station_contract` 362 行（工位该存全码 `产线A-01`，还是业务表只到「1–4 号工位」、产线由别的字段带）+ `alarm_ack` 40 行（三级报警要不要认领）。这两条判据的口径**从没跟客户对过**，是按「同名字段应能对上主数据」「两列为空即未闭环」推出来的。真正口径无关的只有 `defect_fields` 5 行。
    另有 9 条「维修单从开单到完工整段早于缺陷发生」属逻辑不可能、能硬判，但**还没落判据**，所以不在 407 里。客户回执前不加判据、不改 407、不动事件 3 条；6 条口径的题面与「每种答法下 407 变成 407 / 367 / 45 / 5」的连带改动见 `DOC-80`（给对方）/ `DOC-81`（内部）。
    **对外不要把 407 说成「发现 407 个错误」**，准确说法是「407 行违约，其中 5 行口径无关、402 行待两条口径确认」——这句话比 407 更难被问倒。
19. **判据的「三态」只跑通了两个**：`data/mapping/check_rules.json` 登记每条判据的 `status`（`hard` / `assumed` / `registered`）、`counts_in_total`、`row_kpi`、`effect`，页面据此把 KPI 拆成「确定违约行 5 + 待口径 402」、环图待确认段画虚线、明细页出 amber 横幅（`DOC-82`）。
    但 `registered` **一次都没发生过**（客户还没答任何一题），所以第三态的 `decided_by`/`decided_at` 校验只有形式意义；`effect` 里「答了之后 407→45 / 367」是从 `DOC-80` **手抄**的，没有程序复算；`verify_check_rules.py` 里的 5 / 402 / 407 是 2026-11-27 快照，重灌种子就红——那时改预期，不改实现。
    未登记的判据按「计入」保守处理（宁可多报红，不静默丢红），正确性靠 R2/R3 在合并前拦。
20. **首屏是白话层，但「老板能用」只有机器证据，没有真人证据**（T42，`DOC-83`）：首屏三张卡只答「几件事 / 真错了多少行 / 几道题」，其余指标（问题类别、事件扫描、整改单、接口 p95、新鲜度）收进底部折叠区，判据名与边界改成灰字「给工程师：」——术语只下沉、不删除。
    `verify_console.py` 的 C13a–C13d 能挡「首屏出现工程术语」和「首屏超过 3 张卡」，但**挡不住句子太长、一屏塞太多**：「三秒看懂」「一句话说清该跟谁讲」这两条只能靠一个不懂技术的人做 30 秒实测，至今没做。
    另外两处真风险：① `check_rules.json` 的 `ask`（问客户的题面）与 `DOC-80` 的正式选择题是**两份措辞**，客户答法变了要同时改，现在没有交叉校验；② 术语黑名单是穷举的，新术语不会自动被拦，得回 C13a 的列表补。明细页仍保持技术密度（它是钻取层，不是首屏）。
21. **`deploy/` 是「配置已验、服务没真起」**（`DOC-92`）：两个 unit 与 `fde-agent-nginx.conf` 在 Ubuntu 22.04.5 / nginx 1.18.0 / systemd 249 上过了 **19 条自检（17 静态 + 2 SSE）**（`proxy_buffering` 开/关首字节差约 3000 倍：0.0017 s vs 5.007 s），**七条反证**各自转红；但**验证机 PID 1 是 `dumb-init`、`systemctl is-system-running` 返回 `offline`，`systemctl start` 从未真跑过**，agent 本体也没在那台机器上走过 nginx（无 PG、无项目代码，上游是空端口）。另：`deploy/wheels/` **未生成、目录也不存在**（`psycopg[binary]` 的平台轮子必须同架构 `pip download`；目录不存在时 `install.sh` 第 3 步直接 die）、SELinux / firewalld / `pg_hba.conf` 三处没碰、`DOC-86` 的 Windows 侧 `install.ps1` / `start_offline.ps1` 仍未做。mock QMS 已单元化为 `fde-qms.service`（8010 只绑 `127.0.0.1`），但它仍是演示替身、`/health` 不查库。
    另有一条踩过的坑值得记住：`systemd-analyze verify` 在 `ExecStart` 指向不存在的可执行文件时**会打印错误但退出码仍是 0**，所以判据不能写 `rc == 0`，只能判「输出为空」。

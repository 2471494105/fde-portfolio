# 评测 harness 契约（HARNESS）

这份文件不是教程，是**断言清单**：评测里每个名词在本仓落在哪、有哪五条不变量、违反时谁叫、以及闸为什么曾经是 51 道、最后收成 6 个入口 27 道。

它只写"必须成立什么"，不写"怎么实现"。实现写在 `eval/run_eval.py`、`eval/trials.py`、`app/meta.py`、`scripts/check_*.py` 里；两者冲突时以本文为准，然后改代码或改本文，不许两边各说一套。

依据（一手材料，不用二手总结）：

- Anthropic《Demystifying evals for AI agents》：task / trial / grader / transcript / outcome / harness / suite 的定义；trial 必须从干净环境起；评产物不评路径；先可疑尺子再疑模型；capability 与 regression 两套；套件要有明确 owner。
  <https://www.anthropic.com/research/demystifying-evals-for-ai-agents>
- Bazel Glossary「Action key」：缓存键由任务元数据算出，"要做的事变了 key 就必须变"；输出按内容寻址（CAS）。
  <https://bazel.build/reference/glossary>

---

## 一、七个名词，本仓落点

| 名词 | 定义（一句话） | 本仓落点 | 现状 |
|---|---|---|---|
| task | 一次带输入与成功判据的测试 | `eval/trajectories.py` 的 27 条用例 | 27 条，既开发集又验收集（饱和，见 §四） |
| trial | 对同一个 task 的一次尝试 | `eval/run_eval.py` 一次跑；`eval/trials.py` 编 n 轮 | 有空缺：轮次身份靠 mtime 猜（I1 违规） |
| grader | 给 trial 打分的逻辑 | `eval/conclusion_rules.py` + `run_eval.py` 的判据段 | 有软硬两级，但档位未逐条声明（I3 部分） |
| transcript | 一次 trial 的完整记录 | 报告里的 `steps` / `tool_calls` | 有，但 reader 侧没强制读（见 §七） |
| outcome | trial 结束时环境里的真实状态 | PG 里的设备事实、工单、告警表；报告里的 `fact_checked` | 有回指（52/52），但只覆盖设备事实一类 |
| harness | 把 task 跑到出分的整套设施 | `eval/` + `mock_qms` + `reset.py` | 主体在，身份与隔离两处不合契约 |
| suite | 一组同目标 task | `--suite=regression`（27 条）/ `capability`（空） | 已拆两套，能力套为空且拒跑 |

**契约的边界**：本文管"评测怎么算数与怎么自证"，不管"诊断答得对不对"。后者是判据与题面的事，在 `docs/20261125_03_待做总表.md` 的 D 条目里。

---

## 二、五条不变量

违反任何一条，报告里的分数都不得当作结论使用。每条给出：断言、机器怎么判、现状、违规的 D 条目。

### I1 身份：trial 与报告的"是什么"不靠位置猜

**断言**

1. 每个 trial 有一个 `trial_key`，由 `(suite, cases_hash, code_hash, seed_hash, grader_hash, rules_hash)` 加 `trial_index` 算出，**不读文件路径、不读 mtime、不读目录顺序**。
2. 报告带 `role ∈ {baseline, trial, only, cap}` 与 `baseline_id`（该轮所属基线报告的 id）；`role` 由写入方给，不由读方推断。
3. `eval/` 根目录是**分区**：只允许 `role=baseline` 的报告；`role=trial` 必须在 `eval/k3/`，`role=only`、`role=cap` 不落在根目录。
4. 消费"当前基线"的地方只有一个入口（`eval/report_index.py`），其他脚本不得 glob。

**机器判**：分区闭包断言（目录内每个 `report_*.json` 都能被 `role` + `baseline_id` 归类，且归类与所在目录一致）；`trial_key` 在报告里可重算。

**现状**：`role` 字段不存在；轮次身份在 `trials.py:_pick_report` 靠 mtime；基线身份靠 README 点名（`check_readme_numbers.declared_baseline`）——这是**读方猜**，不是写入方声明。

**违规条目**：D-21（`devices` 无租户维度、读路径写死 `client_a`）、D-40（报告身份被"最新文件"鲁掉）。已修的 D-4 / D-14 / D-34 是同一类型的早期样本。

### I2 隔离：每次 trial 从干净环境起，且不共享状态

**断言**

1. 每轮开跑前 reset 到种子态，并断言行数与种子一致（现有 `trials.py` 已做）。
2. 不存在跨 trial 的可读残留：git 历史、上一轮报告、`report_eval.json` 副本、日志文件，均不得被 harness 或模型读到。
3. 环境能力（内存、并发、超时）在 trial 之间相等；不等则必须记录，且这些 trial 的失败不得当作独立证据。

**机器判**：跑前后各一次"共享状态指纹"（报告目录、日志目录、git HEAD、连接池上限），有变化即红。

**现状**：第 1 条达标；第 2、3 条没有断言。`trials.py` 甚至用上一轮报告的 mtime 当边界——那本身就是跨 trial 共享状态。

**违规条目**：D-5（`ask_user` 轮在记忆里无痕）、D-6（`RESET_EACH_TURN` 缺进表判据）、D-15（外部写入时"同参同结果"不成立）。

### I3 判决：一条判据一种成色，评产物不评路径

**断言**

1. 每条判据声明三件事：**严格还是近似**、**软还是硬**、**管哪几类原因**。三件事缺一，该判据不得计入通过率。
2. 合取判据不得把不同原因合并成一个布尔（"所有建单都失败"不是"应当豁免"的证据）。
3. 判分对象是产物与 outcome；调用顺序只可作为证据，不可作为判死条件。

**机器判**：判据登记表 + 静态检查（每条判据有无三要素）；正反两例（同一数值在严格档与近似档必须结论不同）。

**现状**：第 3 条大体达标（D-37 把工具轴拆成路径级软项与证据级硬项）；第 1、2 条未达。

**违规条目**：D-9、D-10、D-24、D-25、D-26。

### I4 空值：拿不到东西不得产出"合格"

**断言**

1. 取值分三态：有值 / 无值 / 查不到。三者不得互相替代。
2. 分母为 0、结果为空、`None`、空集、空用例集 → 一律记"未评估"，**不进分子也不进分母**。
3. 报告必须显式写出"未评估"的维度与原因；空跑不得产出通过率。

**机器判**：任一维度 `denominator == 0` 时断言分子为 0 且报告带 `untested` 标记；用例集为空时 harness 退出码非 0。

**现状**：空用例集已拒跑（退出码 2）；报告层"未评估"未强制；`None` 与空串的处理仍散落在各取值点。

**一手依据（2026-12-02 检索，P4 落码前先定口径）**

- Inspect AI 的 `Score.unscored()` 把 `value` 置 `NaN`，并从指标计算里排除；它的 Scoring Policy 按**出错方**把原因分成三类：被测模型（`invalid_response_format` / `refusal` / `no_response`）、判据（`grader_failed`）、评分器（`scoring_failed`）。三类不许压成同一个 0——0 说的是"模型答错"，NaN 说的是"这次没判成"。
- Inspect Evals 的 PaperBench 记过一次反例修正：判据回复解析不出时，此前记 `0.0`，与"复现确实没达到该条"无法区分；改成 ungraded + `grader_failure_mode` 后，该样本才离开分母、计入 `unscored_samples`。这正是本仓 `M2` 与空夹具要防的形状。
- SQuAD 2.0（Rajpurkar et al., ACL 2018）把 abstain 当成**独立的有标签结果**：负例上 abstain 得 1、任何其他回答得 0。它不是"判不了就记 0"，而是"该弃权时弃权"本身可被判对错。
- Selective classification（Geifman & El-Yaniv, NeurIPS 2017）把 coverage 与 selective risk 分开报：risk 只在被覆盖的样本上算，coverage 必须单独出现在报告里。**推论**：`unscored` 不能只从分母消失，还要报"已评估分母 / 未评估条数 / 未评估原因"三件事，否则通过率会因弃权而虚高。

**违规条目**：D-11、D-17。已修的 D-12 / D-13 / D-19 是同一类型样本。

### I5 口径：每个数都有一句"它是什么、何时失效"

**断言**

1. 每个进入报告的指标，其定义、分母、边界写在代码里（常量旁一句，或专门的 `metric` 声明）。
2. 阈值、容差、窗口、并发上限，必须写依据与失效条件；写不出就标 `TODO` 并不计入结论。
3. 报告中固定印口径行（套件、轮次、pass@1 / pass^k 的口径），不得只在正文叙述里出现。

**机器判**：指标登记表存在性检查 + 报告口径行存在性检查；阈值常量的注释由 lint 式扫描判（"有数字无依据"就红）。

**现状**：口径行已有（单轮 = pass@1）；阈值注释部分有（D-16 补过两个常量），未形成统一扫描。

**违规条目**：D-18、D-20、D-23、D-36（部分）。

---

## 三、suite 怎么分（来自 Anthropic 第 7 步）

| 套件 | 通过率应该 | 用途 | 全绿意味着 |
|---|---|---|---|
| regression | 接近 100% | 防回退 | 没变坏（**不意味着变好**） |
| capability | 低，用来爬坡 | 找能力边界 | 有信号；若也全绿 = **饱和，套件没用了** |

现在的 27 条是 regression，且已全绿多轮——按这条规则，它**只能证明"没变坏"**。能力套题库为空（`CAPABILITY = []`），所以"能诊断"这句话目前没有任何评测证据支撑。这一条要写进对外口径，不许含糊。

---

## 四、27 道闸：从 51 道收过来的

先数清楚：`scripts/check_*.py` 共 **32 个入口**，合计 8,567 行（`wc -l` 口径，含 docstring 与空行）。它们不是 32 个缺陷的补丁，而是 8 个域里各自的断言。问题不在断言多，在**入口散**：每个入口自带参数解析、DB 连接、打印格式、退出码，重复的样板占了三到五成。

| 域 | 入口数 | 现有脚本 | 收成一个入口后 |
|---|---|---|---|
| D1 评测内核与轴 | 11 | `axis_boundary`、`axis_completeness`、`dual_rulers`、`criterion_bindings`、`criteria_mutants`、`state_fields`、`graph_topology`、`idempotency`、`ctx`、`summary`、`render_contract` | `check_eval.py`（11 个 section）——**已完成，2026-12-03** |
| D2 结构与字段契约 | 12 | `data_contract`、`db_floor`、`defect_fields`、`ref_integrity`、`seed_coverage`、`source_schema`、`source_values`、`station_contract`、`status_policy`、`freshness`、`facts`、`alarm_ack` | `check_schema.py`（12 个 section）——**已完成，2026-12-03** |
| D3 数据同步 | 4 | `ds_delete`、`ds_incremental`、`ds_matrix`、`ds_parity` | `check_sync.py`（4 个 section）——**已完成，2026-12-03** |
| D4 文档与账本 | 3 | `docs_index`、`doc_refs`、`ledger_status` | `check_docs.py`（3 个 section）——**已完成，2026-12-02** |
| D5 首页数字 | 1 | `readme_numbers` | 保留独立（它绑 README 与报告，职责不可并） |
| D6 仓库卫生 | 1 | `repo_hygiene` | 保留独立（它守的是"仓库能不能交出去"） |

**收口规则（重要，别做成"删断言"）**

1. 只合并入口，**不删断言**。section 之间互不依赖，任一 section 红，入口退出码非 0。
2. 合并后每个 section 保留原来的名字与输出首行，读日志的人不需要重新学。
3. 旧脚本保留为薄壳（`__shell__ = True` + re-export），保证 CI、`prove_gates`、`data_health`、`parity_selftest` 不碎。**薄壳退役按日期，不按感觉**：入库日（该批合并提交进 main 那天）起满 **14 天**为到期日，登记在下面的表里；过期未删算欠账，记进 `docs/20261125_03_待做总表.md`。14 天是**选定的约定，不是测出来的**——依据只有两条：这个项目的全部调用方都在仓库内（`data_health.py` 三处 import、`parity_selftest.py` 一个子进程、15 个测试模块、CI 的 `gates` job、`preflight.py`），没有外部用户；批 A 到批 B 只隔 1 天，说明这里的"批次间隔"以天计。约定可改，但改了要同时改表里的日期，不能只改那句话。到期 ≠ 删，删要过下面的五步清单。
4. 只有"被更强断言完全覆盖、且有变异测试证明"的 section 才允许删。目前没有一条满足，所以**本轮不删任何断言**。

**薄壳到期登记（`RETIRE_AFTER_DAYS = 14`）**

| 薄壳 | 入库 | 到期 | 退役时要改指的引用方 |
|---|---|---|---|
| `check_docs_index.py` | 2026-12-02（`e04d135`） | **2026-12-16** | 无代码引用；`README.md` 命令表 1 处 |
| `check_doc_refs.py` | 2026-12-02（`e04d135`） | **2026-12-16** | `tests/test_doc_refs.py` |
| `check_ledger_status.py` | 2026-12-02（`e04d135`） | **2026-12-16** | `tests/test_ledger_status.py`（`from scripts.check_ledger_status import ...`） |
| `check_ds_delete.py` | 2026-12-03（`6aea316`） | **2026-12-17** | `scripts/data_health.py`、`tests/test_ds_delete_sync.py`、`tests/test_gate_rules.py`；`docs/20261125_04` 与 `docs/20261126_10` 讲 `CONTENT_COLS` / `OPEN_STATUS_EXCLUDE` 的地方 |
| `check_ds_incremental.py` | 2026-12-03（`6aea316`） | **2026-12-17** | `scripts/data_health.py`、`tests/test_ds_incremental.py`、`tests/test_data_health_gates.py` |
| `check_ds_matrix.py` | 2026-12-03（`6aea316`） | **2026-12-17** | `scripts/data_health.py` |
| `check_ds_parity.py` | 2026-12-03（`6aea316`） | **2026-12-17** | 无（2026-12-13 起 `scripts/parity_selftest.py` 改跑 `tests/test_ds_parity_section.py`，不再走这个路径） |
| D2 十二壳：`check_data_contract` / `check_db_floor` / `check_defect_fields` / `check_ref_integrity` / `check_seed_coverage` / `check_source_schema` / `check_source_values` / `check_station_contract` / `check_status_policy` / `check_freshness` / `check_facts` / `check_alarm_ack` | 2026-12-03（批 C） | **2026-12-17** | 库 import：`data_health`（data_contract / facts）、`raise_remediation` 与 `verify_station_governance`（station_contract）、`verify_unsupported`（status_policy）、`check_sync`（data_contract）、`eval/run_eval.py`（`from check_seed_coverage import check`）；子进程：`collect_issues`、`patrol`、`verify_switch`、`verify_defect_fields`、`verify_ref_integrity`、`probe_red`、`demo_closeout`、`verify_k5_fold`；单测：`test_guardrails` 与各判据模块自己的测试 |
| D1 十一壳：`check_axis_boundary` / `check_axis_completeness` / `check_dual_rulers` / `check_criterion_bindings` / `check_criteria_mutants` / `check_state_fields` / `check_graph_topology` / `check_idempotency` / `check_ctx` / `check_summary` / `check_render_contract` | 2026-12-03（批 D） | **2026-12-17** | `ci.yml` **7 个壳 8 步**（`render_contract` 122；`criteria_mutants` 196 `--verify-anchors` + 201 全跑；`graph_topology` 234；`axis_boundary` 243；`state_fields` 254；`axis_completeness` 267；`dual_rulers` 334）；7 个测试模块（`test_axis_boundary` / `test_axis_completeness` / `test_meta_selfproof` / `test_state_fields` / `test_graph_topology` / `test_gate_rules`（`check_ctx`）/ `test_criterion_bindings`（按路径 importlib））；`README.md` 命令表；`audit_gates.py` 头 docstring 的反证举例。**`prove_gates.py` 不在清单里**——批 D 已把 11 条 gate 路径改指新入口，退役时不用再动 |

**退役清单（五步，缺一步不算退役）**

1. 调用方改指新入口：`data_health.py` 三处 `import check_ds_* as ...` 改成 `import check_sync as ...`，并把 `main(["--json=..."])` 改成带 `--only` 的调用（新入口默认跑四节，不改就会一次跑完四节）；`parity_selftest.py` 的 `PARITY` 调用补 `--only ds_parity`。
2. 测试改指新入口（上表列出的模块），断言内容不动——测的仍是同一批纯函数。
3. "怎么跑"类文档改指新入口（`README.md` 命令表、本文 §六）；`docs/` 里的**历史记录不改**，那是当时的复现步骤，改了等于伪造历史。
4. `git rm` 掉薄壳文件。
5. 复跑三件：单测条数不变且全绿、`prove_gates` 19/19、`audit_gates` 仍报 **27**（薄壳本就不计入，删完数不变才说明没删错东西）。

**这条规则现在的弱点，写在这里防止被当保证**：它是人工执行的，没有机器闸。可以往 `repo_hygiene` 里加"到期未删即红"，但那是**时间触发的红**——某天谁都没改代码，CI 自己挂。要不要加、红了还是只打警告，是下一个决定，不要因为"看着该自动"就默认已自动。

**为什么值得做，与代价**

- 收益：入口 32 → 6（途中新加过闸，峰值 51；批 A/B/C/D 之后是 **37 → 27**），样板代码与"这闸到底在管什么"的辨认成本下降；新断言进 section，不再新建脚本。
- 代价：`prove_gates.py` 的 19 条变异行有些会改脚本名或行号，合并时必须同步；合并后必须重跑 19/19，否则等于把"闸会红"这件事弄丢一半。
- **不动任何轴**：`scripts/**` 不在 `code/seed/grader/cases` 任何一根指纹里，所以收口**不需要重跑基线**。这是它值得先做的原因。

**批次**（每批独立可回退）

- 批 A：D4 文档三闸 → `check_docs.py`（纯文本，风险最低）
- 批 B：D3 同步四闸 → `check_sync.py`
- 批 C：D2 结构十二闸 → `check_schema.py`（DB 依赖，跑得慢，收益最大）
- 批 D：D1 评测十一闸 → `check_eval.py`（和 `prove_gates` 耦合最深，放最后）

**批 A 落地记录（2026-12-02）**

- `scripts/check_docs.py` 新建：三节 `docs_index` / `doc_refs` / `ledger_status`，各带 `--only` 单独入口（`prove_gates` 靠它给每节独立控制组）；任一节红入口非 0，任一节「未看守」（读不到 docs / 账本 / git）压成 3。
- 判据**逐字搬移**，未改一字：合并前后三份脚本在真仓库上的输出逐行对比一致（`idx` / `ref` / `led` 均 IDENTICAL）。所有权重断言、软/硬分级、退出码语义都保留。
- 旧三脚本改薄壳（`__shell__ = True`）：单测仍 import `find_refs` / `strip_fences` / `audit` / `read_commits` / `split_entries` / `status_text`，测试面不动；`audit_gates.py` 跳过带该标记的薄壳，入口数不会被薄壳虚增。
- `prove_gates.py` 三条变异（`docs_index` / `doc_refs_out_of_range` / `ledger_self_contradiction`）gate 路径改指 `check_docs.py`，并用 `--only` 指定节；本地复跑 **18/18**，其中账本那条仍是「控制组 3（副本无 .git）→ 变异后 2」。
- CI 的 `docs` job 三步并成一步 `docs gates (index / refs / ledger)`；旧步骤删除，旧脚本仍可单独跑。

**批 B 落地记录（2026-12-03）**

- `scripts/check_sync.py` 新建：四节 `ds_delete` / `ds_incremental` / `ds_matrix` / `ds_parity`，各带 `--only` 单独入口。判据**逐字搬移**，一行未改；改名只动了 6 个跨文件冲突的标识符（`main` / `reset` / `table_columns` / `DSN` / `BASE`），用 `tokenize` 只替换 NAME token，所以注释里的 `mock_qms/reset.py` 这类真实路径没被误改。
- **退出码是这批唯一的新判断**：0 全过 / 1 有节判定失败 / 2 有节没测成。`2` 单列出来是因为「连不上库」与「测出错」是两件事——把前者报成 0 等于替它宣布「没有违反」，报成 1 又会被读成「数据坏了」。有红时取 1（红是最确定的事实），全绿但有节没跑成时取 2。
- **聚合顺序沿用 `data_health.py`**：矩阵 → 删除 → 增量 → 对账。`data_health` 早就把矩阵排在删除之前（两者都动 `stg_devices`），合并时照抄这条相对次序，不引入「相邻两节互相踩」的新变量。
- 旧四脚本改薄壳（`__shell__ = True`），`main` / `policy` / `row_hash` / `step_problems` / `overlap_policy` / `QUARANTINE_PROBE` 等全部 re-export：`data_health.py` 的三处 `import ... as` 与 `main(["--json=..."])` 调用一条没改，`parity_selftest.py` 仍按原路径跑子进程。
- 合并前后在真库上逐行比对：四节输出（35 / 31 / 19 / 13 行）与 HEAD 版**逐行 IDENTICAL**，退出码同为 0。薄壳的 stdout 与旧脚本完全一致（聚合入口才打 `[ds_*]` 节名）。
- **本批唯一新增的判据**在入口本身：`tests/test_check_sync_entry.py` 9 条，用假 section 钉住 0 / 1 / 2 / 未知节四种聚合语义，再用坏 DSN（`connect_timeout=2`）真跑一次「连不上库 → 2」一路。这段不碰库，所以每次 CI 的单测都会跑到。
- `audit_gates.py` 修了一处真错：原来用 `"__shell__ = True" in src` 判薄壳，结果 `check_sync.py` 的说明里提了一句这个标记，整份入口从清点里消失（48 被数成 47）。改成 `is_shell()` 用 ast 判「模块级真有这条赋值」，解析不了才退回子串。
- 代价：仍然 **零重跑**，`scripts/**` 不在任一指纹里，四轴与基线 `report_20261202_2333_45a3c8b.json` 不动。真入口 51 → 48（薄壳 7 个不计）。单测 1102 → 1111，`prove_gates` 仍 **18/18**（D3 四节按既定边界不收进变异表：它们要真库），`parity_selftest` 仍 0→1→0，九道静态闸与 `check_criteria` 19/19、`check_verdict` 44/44、`criteria_mutants` 全杀。
- **没做的事，写在这里免得被读成做了**：四节仍未接进 `ci.yml`（`postgres` job 只建 `fde_rag`，三份脚本的 DSN 硬编码 `fde_sandbox`），所以它们依旧「手动跑」；四节各自的判据要「被弄红一次」仍需带库的变异，属 `audit_gates` 的「需环境，未证」清单。
- 入口数：`scripts/check_*.py` 由 **32 个真入口 → 30 个**（3 个并成 1 个，3 个薄壳不计）。行数不因合并而下降——代码是搬家，不是删除；降的是每个入口的样板与辨认成本。
- **没有重跑基线**：`scripts/**` 不在任何一根指纹里，四轴一格未动；这是批 A 先做的原因，也是它与其他三批的分界。

**批 C 落地记录（2026-12-03）**

- `scripts/check_schema.py` 新建：十二节，顺序 `seed_coverage → data_contract → source_schema → source_values → ref_integrity → defect_fields → station_contract → status_policy → freshness → alarm_ack → db_floor → facts`。先"只判不写"的，最后才是会写库的（`db_floor` 往沙箱插脏行探约束、`facts` 给事实层留版本）。
- **每节保留自己的 argparse**，聚合层只认 `--only <节>` 并把其余参数原样透传。理由不是风格：这十二节被 8 个脚本按不同参数调用（`--dsn` / `--table` / `--client` / `--skip-db` / `--no-record` / `--today=` / `--prefix=` / `--expect=` / `--source=` / `--limit=` / `--now=`），统一成一张参数表等于重写判据。
- 改名只动 6 个跨文件冲突的顶层名（`main` / `CLIENT_DSN` / `CHECK_ID` / `DEFAULT_DSN` / `judge` / `load_rows`）；`ROOT`（十二份完全一致）统一成一份；`db_floor` 的 `main()` 自带 `sys.argv` 读取，**判据不改**，只在外面加一层适配，把聚合参数塞回 `sys.argv`。
- **这十二节不能逐行 IDENTICAL**：它们会写 `gov_check_run`（`run_id`）、打 `duration_ms`、读库内 `now()`、`facts` 会留下自增 id。所以证明方式改成「先测自噪声，再掩码比对」：同一份旧脚本连跑两遍，噪声只有 5 类（时间戳 / `run_id` / `ms` / 自增 `id` 与 `supersedes` / 台账行数与"几小时前"）；把这几类掩掉后，12 节的旧脚本、新壳、聚合入口**三方逐行一致**。**噪声是量出来的，不是声明出来的**——这正是"一次全量的绿是 pass@1"那条在闸上的同类。
- **续表 B 加了一条退出码 `3`**：`source_values` 的 S5 会因"量纲跳变 / 日期格式整体改 / 全部不可解析"**拒跑**（基准变了，判不了）。并进 1 会把"不确定"说成"违反了"，并进 2 会把"我拒判"说成"我没跑成"，所以单列。优先级：红（1）> 没测成（2）> 拒跑（3）。已知不一致照实记：`db_floor` 拒绝在 `fde_rag` 上跑时用的是 2，判据未改，聚合层按 2 报。
- 新增 `tests/test_check_schema_entry.py` 13 条：0 / 1 / 2 / 3 四条码、`None` 记 0、红压过没测成与拒跑、没测成压过拒跑、`--only` 只跑一节且透传、`--only=x` 形式、未知节 2、异常算没测成；另加一条真跑 `--only db_floor --dsn=<fde_rag>` 验拒绝路径（不打库、不插数据，顺手钉住适配层）。
- **顺带修的真错（薄壳化的通用副作用）**：两份文档里 `check_facts.py:63`、`check_data_contract.py:257-260` 这种「文件:行号」指针，在文件被压成 32/34 行的壳之后全部越界，`doc_refs` 当场红。这不是文档错，是**改文件长度会打断所有指向它的行号引用**——合并的代价不只在被合并的文件里，还在引用它的文档里。修法：活指针改指 `check_schema.py` 的真实行号（facts 那条）；已经修掉的旧代码不再给行号，只留文件名与去向（data_contract 的 B11 段）。
- 代价：仍然 **零重跑**（`scripts/**` 不在任一指纹，基线 `report_20261202_2333_45a3c8b.json` 与四轴未动）。行数：`check_schema.py` 3639 + 12 个壳 453 = 4092，原十二份 3345（+747，主要是壳的说明与分发层）。真入口 **48 → 37**（12 壳不计），薄壳 7 → 19。单测 1111 → **1124**，`prove_gates` 仍 **18/18**，`parity_selftest` 0→1→0，九道静态闸全 0，`check_criteria` 19/19、`check_verdict` 44/44、`criteria_mutants` 13/13 全杀。
- **没做的事，写在这里免得被读成做了**：十二节**仍不在 `ci.yml` 里**（CI 只跑 `check_docs.py`；这十二节要 sandbox 与 client 两个库、还分 `postgres` 与 `ro_reader` 两种角色），所以它们仍是"手动跑"；十二节各自的判据仍没有一次"被弄红"的带库变异证据，属 `audit_gates` 的「需环境，未证」清单。
- **2026-12-04 补记（D-76）**：`check_schema` 加了第十三节 `device_station`（同一台设备的缺陷记录不得跨出台账工位），首跑红 5 台 / 608 行，已按 observer 登记（`observer_expect.json` 5 条设备级 id）。**它不是搬移**，所以没有"和老脚本逐节一致"这条证据，也不在 `prove_gates` 的 20 条里——608 行是数据本身的红，不证明它抓得住人造脏数据。同一天 `check_sync.py` 的 `ds_parity` 把对照面从 `data/external/devices.csv` 换成 `fde_client.md_device`（那份 CSV 降为历史样本）：比对列 8 → 5，`line` / `station` 因两套叫法**刻意保留**而显式跳过、理由逐列打印。改后 5 台 / 25 字段 0 处不一致。细节见 `docs/20261204_16_一个用户两处数据：换对照面与工位判据.md`。


**批 D 落地记录（2026-12-03）**

- `scripts/check_eval.py` 新建：十一节，顺序 `axis_boundary → axis_completeness → dual_rulers → state_fields → graph_topology → render_contract → summary → criterion_bindings → criteria_mutants → ctx → idempotency`（免费的在前，要库/要模型/慢的在后）。判据**逐字搬移**，十一份 2319 行 → 聚合文件 2481 行 + 十一壳 325 行。
- **三档，不是一个默认**：默认跑九节（2.8 s），`--full` 让 `criteria_mutants` 全跑（272 s），`--with-model` 加 `ctx` / `idempotency`。理由写进文件头：`ctx` 是两跑协议（首跑必无上一进程的 thread，按「跳过≠通过」必退 1）、`idempotency` 要 8010 + 模型密钥 + 两次全量。**把它们放进默认档，「一键跑全」就默认必红且花钱——红不再有信息量。** 默认档的口径是「每个 push 都愿意跑一遍」。批 C 之所以能默认全跑，是因为那十二节 5 秒且无副作用；这条差别不是口味。
- **本批唯一改到「读法」的地方是 `CODE_MAP`**：`criterion_bindings` 的契约是 `0 对得上 / 2 判据字面量已失效（红）/ 3 连不上库（未看守）`。它的 2 是红，和聚合层的 2（没测成）撞车；直接取 max 会把「判据失效」报成「没跑成」——正是批 C 花力气分开的那件事。所以给聚合层一张表，只登记这一个例外，**脚本出口一个字节没改**：改它的契约要动它自己的文档与调用方。
- **`--only` 撞名用 `--` 解决**：`criteria_mutants` 自带 `--only group`，与聚合层的 `--only <节>` 同名。规则是节自己的同名参数写在 `--` 之后；聚合层见到两个 `--only` 直接退 2 并提示写法——猜一个当分节参数，另一节就静默不跑。
- **三个不吃参数的节**（`summary` / `render_contract` / `ctx`）加适配层，**见到参数就退 2**，不静默吞。批 C 的 `db_floor` 是反过来的（把 argv 塞回 `sys.argv`），因为那节自己有 argparse；这三节没有，吞掉就是「接收后忽略」。
- **证明方式回到 IDENTICAL**：九节是纯函数/纯文件，输出稳定，所以原始副本 / 薄壳 / 聚合入口**三方逐行一致**（1/1/1、4/4/4、7/7/7、39/39/39 行……）。只有两处有意不一致，都记在下面。
- **两处存量红，性质完全不同，都在批 D 之前就红**：
  - `summary` 是**假红（闸自己坏）**：`_plan_notes(state, used)` 的 `used` 早改成 int（`nodes.py:678` 传 `state.get("steps", 0)`），而 `check_summary.py` 还在用老接口——state 里塞 `"steps": 9`（僵尸字段，`_plan_notes` 根本不读）、实参传 `used=[]`，于是 `MAX_STEPS - []` 抛 TypeError。它**从没跑到过断言**。修法一个字（`used=9`），修完输出 20 轮累积到 cap=8、注入 1506 字符、窗口 41 条→5 条，全是真断言。**修完它会变绿，所以同批给它补了第一条反证**（`prove_gates` 新增 `summary_drops_injection`）。
  - `criterion_bindings` 是**真红（判据抓对了）**：库里 CX-104 的四个标定时点比种子**早一天**（库里 `08-29/10-07/11-12/11-24`，种子 `08-30/10-08/11-13/11-25`），四点同时平移 = 种子时间轴改过而库没重放。它红得对。**没修**：重放种子会改 `fde_sandbox`，记成独立待办（D-49 残余）。所以默认整跑的 1 红是它，不是入口坏了。
- **薄壳化会拖慢只读闸，所以重依赖懒导入**：实测 `import app.graph.*` 3.3 s、`import psycopg` 0.5 s（是 `import psycopg` 而不是 `from psycopg.rows` —— 前者 `node.module` 是 None，第一版按 module 判重果然漏了它，`--only axis_boundary` 从 0.28 s 变 0.76 s 才发现）。做法是四节各带一个 `_boot_<节>()`，`global` 灌名后再用。现在 `--only axis_boundary` 0.40 s。
- **`audit_gates` 的「可执行反证」从 11/37 变 6/27，不是证据变少**：11 条 D1 变异现在都打在 `check_eval.py` 这一个文件上，而这个指标按**文件**算。真跑验证过：删掉 `summary_drops_injection` 那一行，6/27 纹丝不动；换成删掉「只有它一条」的 `hygiene_secret_in_tree`，才变 5/27。这条坑已写进 `audit_gates` 头 docstring。
- `prove_gates.py`：11 条 gate 路径改 `check_eval.py` + `--only <节>`；两个变异（清空白名单理由 / 塞不存在的路径）改为改 `check_eval.py` 的源码（正则原样命中，因为代码是逐字搬的）；新增 `summary_drops_injection`。**19/19 全绿，53 s**。
- `audit_gates.py` 头 docstring 的举例换成 `check_repo_hygiene.py` 并在它身上重跑：裸 `sys.exit()` → 「有非零出口 26/27」并点名；整行删掉 → 「第 229 行: expected an indented block」。原来举的 `check_summary.py` 已是薄壳，那句反证跑不出来了。
- 新增 `tests/test_check_eval_entry.py` 25 条：四条码、`None` 记 0、红压过没测成与拒跑、`--only` 透传与等号形式、未知节 2、异常算没测成、重复 `--only` 报 2、`CODE_MAP` 只登记一节且 3 不被映射、默认档不跑两节而 `--with-model` 跑、`criteria_mutants` 默认 `--verify-anchors` 而 `--full` 不注入、`--` 透传节自己的 `--only`、`_no_args` 拒参数。
- 代价：仍然 **零重跑**（`scripts/**` 不在任一指纹，基线 `report_20261202_2333_45a3c8b.json` 与四轴未动）。真入口 **37 → 27**，薄壳 19 → 30；单测 1124 → **1149**。
- **没做的事，写在这里免得被读成做了**：① 十一节仍不在 `ci.yml`（CI 跑的是六个薄壳，走的是同一份判据，但当薄壳 12-17 退役后要改指 `check_eval.py --only <节>`）；② `--full`（272 s）与 `--with-model` 只有单测层的证据，**整跑留给谷时**，本轮没跑；③ `criterion_bindings` 那条真红没修（重放种子要动库）；④ `ctx` 的跨进程恢复仍是两跑协议，单跑必红，这一条没人能替它消掉。

**批 E 落地记录（2026-12-03）**

- 起因不是"再加一道闸"，是批 A–D 的账被翻出来：三个聚合入口（`check_docs` 例外）**一次都没被 CI 整节调用**。CI 里出现的 `check_*.py` 只有 11 个，账面是 27 个真入口。**分母写了 27，分子 11，而报告上只显示绿**——这叫假分母。
- 做法**不碰**三个入口的 CLI（3639 / 2481 / 1733 行，动等于把批 A–D 的账重开）。新建 `scripts/check_gate_coverage.py` 逐节 run `--only` 读退出码，配 `eval/gate_env_matrix.json` 记 30 节的环境归属。
- **六桶而不是二态**：`ok` / `red` / `unrun`（跑了没跑成）/ `refused`（那节自己拒判 3）/ `skipped`（本环境跑不了，附原因）/ `by_design`（协议内不跑）。前三类坏，后三类要显示但不判红。第一版把 `by_design` 也算进"没人看守"，`--only eval.ctx` 退 3 ——**把协议内约定报成事故，和把事故报成绿一样坏**，所以才拆出这个桶。
- **`code_map` 是本批最要紧的一行**：`check_docs` 比聚合入口早一代，**用 `2` 表示红**，而 `check_schema` / `check_eval` / `check_sync` 用 `2` 表示参数错。不翻译，`docs` 三节的每处红都会被读成"没跑成"——审计里最坏的错就是**把真结论读成噪声**。
- **两库同判**：`compare_reports()` 只比 verdict；`skipped` / `by_design` 不参与；一侧缺该节直接算"未登记差异"；真差异必须命中 `eval/env_parity_registered.json` 且未过期。设计意图一句话：**同一套判据在两个环境给出不同结论，本身就是一个待办**，要么修环境、要么修判据、要么承认并在登记表里写清原因与到期日。
- 本机实测（2026-12-03）：**30 节 = 绿 21 / 红 7 / 跑不了 1（`eval.idempotency` 要 8010）/ 按设计不跑 1（`eval.ctx`）**。七红里 `data_contract` / `ref_integrity` / `defect_fields` / `alarm_ack` 是数据脏；**`db_floor` 与 `station_contract` 当时都判成判据语义问题**——前者的「断言必须自己管」被读成设计说明却整节判红（**当天推翻：那是表格结论，红来自两条探针自己没测到东西，见 D-53 / DOC-122**），后者的 362 行违约是 `J_gap_claimed` 认领到期的合法债（到期日 2026-12-03，已按 D-52 裁定不续期）。
- `ci.yml` 追加第 10 个 job `coverage`（postgres service + `psql` 建表播种 + `--emit` + `--summary` + `upload-artifact`）。**CI 上跑不了记 `skipped`，不判红**：CI 只该看到"这台机器缺什么"，红要留给真结论；否则人一定会加 `continue-on-error`。
- `prove_gates` 19 → **20 条**：`gate_coverage` 用 `--only docs.docs_index` + `mut_docs_index_drop_one`，期望 `stdout` 含「有违反」。实跑控制组 0 / 变异后 1 / 红在预期那处。只挑一节是因为副本没有库也没有 `.git`，整入口在副本里会有一堆"跑不了"，控制组先就不绿了——那是副本缺环境，不是闸坏。
- 新增 `tests/test_gate_coverage.py` 11 条（矩阵完整性 3 / 六桶 2 / 同判 5 / 登记表 1）。其中一条钉住 `SECTIONS` 有**两种形状**：`check_schema` / `check_eval` / `check_sync` 是节名字符串列表，`check_docs` 是 `(名字, 函数)` 元组——按"元组解包"写，`docs` 门当场炸。
- 代价：跑一次覆盖面约 30 节串行；此前记作「`check_schema.py` 跑完会重写 `data/sandbox/from_csv/defect_logs.csv` 1000 行、根因未查」，**2026-12-03 已查实并修掉（D-56 / DOC-125）**：写它的是 `check_sync` 的 `ds_matrix` 节（`load_csv` 把源行落到仓库目录再读回装载），不是 `check_schema`；库里的种子按 `today-1` 每天平移，所以导出物天天变。`load_csv` 改落 `TemporaryDirectory` 后链路不变、仓库不再被改，跑完矩阵 `git status` 干净。仍**零重跑**（`scripts/**` 与 `eval/*.json` 不在任一指纹）。
- **第一次在 runner 上真跑（同日，两轮）**：`753383e` 挂建表——`postgres:16` 官方镜像不带 pgvector，而 `data/schema.sql:11` 就是 `CREATE EXTENSION IF NOT EXISTS vector`；换 `pgvector/pgvector:pg16`（`0eeb658`）后建表播种成功，逐节判给出 **绿 15 / 红 1 / 跑不了 13 / 按设计不跑 1**，13 个"跑不了"全是 `pg:fde_client` / `pg:fde_sandbox` 并各带原因。同判第一次真实对照：「一致 16 节 / 已登记 0 / 没人认领 0 / 一侧跑不了 14」。
- **真跑抓出一条判据自己的错（本批最值钱的一条）**：那唯一的红是 `criterion_bindings`，四项齐整差一天。根源不在库——`data/seed_generate.py:37` 的 `_ANCHOR = date.today() - 1` 让 `T()` 把编排每天前移一天，而基线取的就是平移后的源，对账对象却是**某天生成的静态 SQL** 重放出来的库：**今天差一天，明天差两天，这条闸每天会自己红一次**。批 D 当时记成"库没重放"，是误判。修法：基线换成仓里那份 `002_data.sql`（新增 `sql_calibrations()`，读不到退 3），另加 `shape_problems()` 只比**间隔序列 + 漂移量**（平移不敏感，但"改了生成器忘重生成"仍会红）。修后本地 **绿 22 / 红 6**，6 条新单测钉住上面每一条，全量单测 **1167 → 1173**；第三轮真跑（`5ccfac9`，run `47056961839`）**10 个 job 全绿**，coverage **绿 16 / 红 0 / 跑不了 13 / 设计内 1**。仍零重跑。
- **观测员身份账本（D-57 / DOC-126，2026-12-03）**：D-55 把三条红从守门员降成观测员是对的，但强度跟着掉了——原来的 `observe_verdict` 只回答"红了没有"。`alarm_ack` 的红行由种子 `i % 3 == 0` 决定、正好 40 条：换成另外 40 条，个数不变、`observed` 照样亮，没人会发现客户数据换了一批新的未确认告警。现在 `observed` 的条件收紧成**登记过的编号集合必须与本轮实际红的集合完全相等**：多一条未登记 = 红（新工单没人接），少一条 = 红（修好了或观测器不判了），拿不到编号 / 这一节没登记 = `observer-invalid`（红）。登记在 `eval/observer_expect.json`，逐节写 `ids` + `why`/`consumer`/`due`，`consumer: null` 就是"没人接，是待办不是通过"。
- **三节的字段名不是同一个**：`defect_fields` / `alarm_ack` 用 `red_ids`，`ref_integrity` 用的是 `ids`（值 `["defect_equip#9001"]`）。原先"这一节没输出身份"的判断是错的，它输出了、名字不同。给 `ref_integrity` 的 summary 补 `red_ids` 别名、`ids` 保留（`runlog.details` 还在读）；闸这边两个名字都认，不做语义猜测。
- **`observer-invalid` 单列一档**：它是"登记与事实对不上"，不是"判据红了"。混进 `RED` 会把人引去查判据，所以 `render` 给它单独的 `登记异` 标签与首行计数，`main` 的退出码照旧算红。
- 验证：`tests/test_gate_coverage.py` 22 → 35（新增 13 条，含"个数不变成员换掉必红"的反例、坏登记退化成空、旧 `ids` 键可读、登记与矩阵逐节对齐）；三节 `--only` 实测 rc=0 记观察；手工反证塞假编号 `99` → `登记异 1 节` + rc=1；全量 30 节结论不变（绿 24 / 观察 3 / 红 1 / 跑不了 1 / 设计内 1）。单测 1202 → **1215**（#8 同批收口再 +2，**1217**），零指纹零重跑。
- **没做的事**：① **CI 上这套比对一次都没执行**——从本轮 `gate-coverage` artifact 复读，CI 30 节 = 绿 16 / `skipped` 13 / 设计内 1，三条观测员与 `station_contract` 全落 `skipped`（`pg:fde_client`），`coverage` job 有 postgres service 却没建 `fde_client`；"10 job 全绿"不等于 M1 被 CI 守住，要让它守得给 `coverage` 建库（第二批）。② `prove_gates` 没有 M1 条目——同因（副本无库 → `skipped` → 控制组不绿），M1 的红只能由单测（含 `main` 级 rc=1 断言）与本机手测兜着，这是**本轮没证**。③ 身份没写进 `gov_check_run`，覆盖闸读不到历史编号——要动 `runlog` schema，属第二批。④ `ref_integrity` 的 `consumer` 仍 `null`（`issues.py` 的 CATALOG 没这一节），补出口要动 `BEHAVIOR_FILES`，会换代。⑤ **「最近一次对照」只是人手写的一块证据，没人查它有多旧**——`eval/env_parity_registered.json` 的 `_last_compare` 记下日期、HEAD、CI run 与四个计数，这就是残余 #8 的收法（空表本身不是病，病在空表和「从没对照」长得一样）；两条单测把「空表必须带证据」「自报计数必须加得起来」机器化。有意不让 `--parity` 自动改这份被跟踪的 json（会复发 D-56 的「跑一次改一次仓库」），代价是它会变旧而闸不吭声。

---

## 五、改什么会动哪根轴

| 改动落点 | 动谁的指纹 | 要不要重跑 | 说明 |
|---|---|---|---|
| `app/**`（工具、护栏、编排） | `code_hash` | 全量（约 6 分钟） | 行为变了 |
| `eval/conclusion_rules.py`、`run_eval.py`、`trajectories.py`、`trials.py` | `grader_hash` / `cases_hash` | 全量 | 尺子或考卷变了 |
| `data/seed/**`、`data/mapping/**` | `seed_hash` / `rules_hash` | 全量；涉及题面再跑 k=3 | 数据与判据的输入变了 |
| `eval/fixtures/**` | `fixture_hash` | 全量 | 夹具变了 |
| `scripts/check_*.py`、`docs/**`、`README.md` | 不动任何轴 | 不重跑 | 只动"怎么自证" |

最后一行是这套体系现在唯一的"零成本修改区"。任何想省钱又想把结构理顺的改动，都应该尽量落在这一行。

---

## 六、本文件自身怎么被验

- `scripts/check_docs_index.py` 不管 `eval/`，所以本文不进 `docs/00_文档索引.md` 的篇数；只在该索引的"怎么用"表里加一行指针。
- `scripts/check_doc_refs.py` 会核本文里带行号的引用；本文刻意不写行号，只写文件名——文件改名由 `check_axis_completeness` 管，不靠行号。
- 本文里每条"现状"若与代码不符，视为**文档漂移**：先改本文或改代码，不许放着。漂移的已知形态：某条目修完后本文没更新（对照 `docs/20261125_03_待做总表.md` 的状态行）。

---

## 七、局限（写在这里，防止被当成保证）

1. **模型采样不可声明**。`trial_key` 能保证尺子、考卷、种子、夹具一致，**不能保证模型一致**。k=3 的抖动必然留着，只能归因，不能消灭；把抖动当结构问题修，会修错东西。
2. **"评产物不评路径"有上限**。产物写得对、过程明显违规（比如绕过护栏直接写库），只评产物会放过。所以护栏层的硬失败仍按路径判——这是刻意的例外，不是漏网。
3. **owner 是人，不是代码**。Anthropic 的做法是设专职团队拥有 harness；单人项目里 owner 只能是维护者本人，所以"清晰"的程度上限是"契约可读、违规可判"，不是"组织上有人守"。
4. **五条不变量不能全自动判**。I1、I2、I4 可机器判；I3、I5 只能判"声明有没有"，判不了"声明对不对"——那一半靠读 transcript（Anthropic 第 6 步）。不读 transcript 的 green，不算 green。

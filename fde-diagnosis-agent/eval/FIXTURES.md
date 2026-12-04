# 用例与夹具：先看别人怎么做，再定我们的做法

结论先说：对比五家做法之后，**上一轮方案里的「21 个用例 × 正反两半 = 42 条」要废掉**。它不是错在数量，是错在**覆盖对象选错了**——我们数的是"用例有没有夹具"，别人数的是"判据的每个分支有没有样本"。

---

## 一、别人怎么做的

| 来源 | 用例与期望值的关系 | 判据（grader）怎么被验 | 隔离 | 能借的 | 不能借的 |
|---|---|---|---|---|---|
| Inspect AI（UK AISI / Meridian） | 一个 `Sample` 同时带 `input` 与 `target`，样本本身就是真值 | `scorer` 是独立可替换函数；拿不到分时返回 `Score.unscored(reason="grader_failed")`，不是 0 分；每个 scorer 自己声明指标 | 每个 sample 可配 sandbox（Docker / K8s / VM 分级）；预算（token、墙钟、工具调用数）与结果一起记录 | `unscored` 语义（对应我们的 I4）；沙箱分级作为 I2 的参照 | 它没有"判据回归夹具"这个概念——scorer 的正确性靠框架自己的单测，不在跑分链路里 |
| OpenAI evals | 样本 JSONL 里 `problem` 与 `answer` 同一条记录；平台的 evals 用 `data_source` 装 input + `correct_label`，与 `testing_criteria` 分离 | 判定逻辑在 eval class（`Match` 等），与数据分开 | 无强隔离，靠记录与随机种子复现 | **真值与输入同源**，不另存一份期望 | 它不测自己的 matcher，matcher 的回归不在这套体系里 |
| promptfoo | `assert` 就写在 test case 里，同一个对象 | 断言类型本身有测试；`assertions.runAssertion()` 可对**已有输出**单独跑 | 无 | 断言可作为独立一层复算（对应我们的 `check_verdict`）；`assert-set` 阈值 | 它的断言是通用原语，不含中文同义组这种自研规则 |
| SWE-bench | 每个 instance 自带 `FAIL_TO_PASS` / `PASS_TO_PASS` 测试集 | 判据就是仓库自己的测试 | **每个 instance 一个 Docker**，官方 FAQ：离开 Docker 无法保证可复现 | 身份必须含内容——它的缓存按 `run_id + instance_id` 取，官方明说**换了 patch 但 run_id 相同会复用旧结果** | 它有 2294 个 instance 的镜像成本，我们的场景用不起 |
| ApprovalTests / golden master | 不写期望值，先录一份 `received`，人看过再改名 `approved` | 之后的每次都是 `received` 与 `approved` 的 diff | 无 | **人只审批、机器只 diff**；`combination approvals` 自动枚举输入组合，替代手写 | 它是"整段输出快照"，我们是"判据的判断结果"，粒度不同 |

引用：Inspect <https://inspect.aisi.org.uk/custom-scorers.html>、<https://inspect.aisi.org.uk/tasks.html>、AISI 工程手册 <https://engineering-playbook.aisi.org.uk/evaluate.html>；OpenAI evals <https://github.com/openai/evals>（样本结构见 <https://deepwiki.com/openai/evals/6.4-custom-evaluation-implementation>）；promptfoo <https://www.promptfoo.dev/docs/configuration/expected-outputs/>；SWE-bench <https://www.swebench.com/SWE-bench/reference/harness/>、<https://www.swebench.com/SWE-bench/faq/>；ApprovalTests <https://pypi.org/project/approvaltests/18.1.1/>。

---

## 二、五家做法里，哪一条最扎人

我们之前把 `eval/fixtures/` 当成"用例的第二份期望值"，于是"每个用例都要有夹具"成了目标。对照下来，**这个目标是假的**：

1. 别人从不给同一件事存两份期望值（Inspect 的 `target`、OpenAI 的 `correct_label`、promptfoo 的 `assert` 都在样本里）。存两份的那一方一定需要人同步，同步就一定会漏。
2. 判据的正确性，别人是用**判据自己的单测**守的，不是用"每条用例再抄一句期望"。我们的 `verdict_cases.json` / `criteria_cases.json` 本质就是**判据的单测**，不是用例的真值。
3. 既然是单测，覆盖率就该按**判据的分支**算，而不是按"用例 × 2"。我们的判据分支是可枚举的：同义组命中、同义组未命中、反向断言命中、元否定（`soft`）、空关键词（`None`）、量纲 `/100`、多值 `items`、引用冲突、越界引用。

按这个口径重数：现在 17 条夹具覆盖 5 个用例，但**它覆盖了几个分支，才是真问题**——`reversed` 只有 6 条、`soft` 只有 6 条、`kw_rate=None` 只有 1 条（还是脚本里的自检，不在夹具里）。

---

## 三、决定（与上一轮 A–D 的差异）

**D1 期望值同源，不再存第二份**（照 OpenAI / promptfoo）
夹具只留人能判的三样：`final_text`、`source`、`why`。`expect`（`kw_rate` / `kw_hit` / `reversed` / `soft`）由 `judge_conclusion` 现算，与一份人工确认过的快照 diff。人确认"这句话答得对不对"，机器负责"数字别抄错"。

**D2 覆盖按分支算，不按用例 × 2**（照 Inspect 的 scorer 单测思路）
- 分支清单 9 条，每条至少 1 个样本，且正反成对（能判对 + 能判死）；
- 每个有 `final_keywords` 的用例 ≥1 条**正例**——正例的作用是防误杀（H2 那次就是只造反例、没有真实正例才漏的）；
- 反例不按用例铺，按分支铺。这样总数从 42 条降到约 27 + 9 ≈ 36 条，而且每条都有理由，不是凑数。

**D3 用组合生成，人只审批**（照 ApprovalTests 的 `combination approvals`）
同义组成员 × 否定包裹（"未见/排除/无明显"）× 量纲写法（%/小数）× 元否定前缀，笛卡尔积自动产 `received` 候选；人只做批准或拒绝。手写 42 条的活变成"看 4 张组合表"。

**D4 判不了要 `unscored`，不是 0 分**（照 Inspect）
判据拿不到输入（空关键词、空 `claims`、分母 0）→ 记"未评估"，同时不进分子分母；报告里带 `untested` 字段。这条与 `HARNESS.md` 的 I4 是同一件事，这次一并落码。

**D5 期望值带尺子指纹**（SWE-bench 缓存坑的反面）
夹具快照头写 `grader_hash`（判据代码指纹）。尺子变了而快照没重批，闸就红——否则"旧尺子的期望值"会拿来验新尺子，绿得毫无意义。

---

## 四、成本与失效条件

- `eval/fixtures/**` 在 `FIXTURE_FILES` 里，任何补齐都动 `fixture_hash`。按 `app/meta.py` 的分界，夹具轴是**诊断轴、不是可比性轴**：`fixture_hash` 变了，历史报告仍可横比（判法没变），只是读不出"当时夹具到第几条"。**所以不换基线**；但仍要跑一次全量证明尺子没动（约 6 分钟），对外报稳定率再跑 k=3（约 19 分钟）。
- 组合生成的候选仍是**合成句**。真实失败句只有 `replays/` 里那两条（H2 的两句），这两条必须永远保留，并在报告里单独计 `real` 条数——合成占比 100% 的夹具，不能宣称"判据已验证"。
- 失效条件：`conclusion_rules.py` 的分支结构变了（新增一类断言），分支清单要跟着改；否则 D2 的覆盖率闸会变成"旧的 9 条全绿、新的分支没人管"，正是这次要避免的形态。

---

## 五、落地顺序（一批一个 commit，可单独回退）

1. **P1 同源**：`expect` 不再手写，由 `judge_conclusion` 现算，落盘值只作「人批准过的快照」；`check_verdict` 逐条与快照 diff。先跑旧 17 条，必须全绿（证明派生没改变判定）。
2. **P2 覆盖闸**：分支清单 + 每用例正例断言；红的时候打印"缺哪个分支 / 缺哪个用例"。
3. **P3 组合生成**：`eval/fixtures_build.py` 产出 `received`，人审批后并入 `verdict_cases.json`。
4. **P4 `unscored`**：`judge_conclusion` 的空输入路径 + 报告字段。
5. **P5 指纹**：快照头 `grader_hash` + 一条"尺子变了没重批就红"的测试。

P1/P2 不动判据代码，只动夹具与脚本 → 不动 `grader_hash`，但仍动 `fixture_hash`，全量重跑一次即可。P4 要动 `conclusion_rules.py`（`grader_hash` 变），建议与全量重跑合并到同一个窗口。

---

## 六、落地记录（2026-12-02，P1 + P2 + P5 的指纹那半）

**与上一版方案的一处偏离，写在前面**。P1 原写"夹具去掉 `expect`，另存快照"。落地时没拆成两个文件：`expect` 留在同一条记录里，它就是批准值；`fixtures_build.py` 是唯一的写入者。理由是拆成两文件会让「这条夹具的期望值」在磁盘上有两个地址，`check_verdict` 得先按 id 关联再 diff——多出来的这一步本身就是漂移面。文件头加 `expect_source: "derived:judge_conclusion"` 说明这份值不是人抄的。

**做了什么**

| 项 | 落地形态 | 验证 |
|---|---|---|
| P1 同源 | `eval/fixtures_build.py`：`--check` 现算并 diff，`--write` 重写 `expect` 与头；字段恒为 `kw_rate / kw_hit / reversed / soft`（空也写，缺字段与空列表不混用） | 旧 17 条先 `--check`：4 处不一致全是 `soft: []` vs 缺失，改成恒写后一致；`--write` 后 `--check` 0 差异 |
| P1 夹具补齐 | 17 → 40 条：22 条正例（补满 26 个有 `final_keywords` 的用例）+ 1 条 `kw:partial` 样本 | `check_verdict` 44/44 通过 |
| P2 分支覆盖 | `check_verdict.BRANCHES` 6 条：`kw:all` / `kw:partial` / `kw:none` / `rev:hard` / `rev:soft` / `rev:absent`；缺哪条打印分支名与含义 | 负例 A：删掉 I3 夹具 → 报 `分支 kw:none 没有夹具` |
| P2 每用例正例 | 有 `final_keywords` 的用例必须有一条「全落点命中、不触发反向、不带 soft」的样本 | 负例 C：把 `W4-pos` 的 `kw_rate` 改 0.5 → 报 `['W4']` 无正例 |
| P5 指纹 | 夹具头 `grader_hash`，`check_verdict` 与 `meta.grader_hash()` 比；不一致即红 | 负例 B：改成 `deadbeef` → 红并提示重批 |

**为什么只有 6 条分支，而不是方案里的 9 条**。9 条里后 4 条（量纲 `/100`、多值 `items`、引用冲突、越界引用）属 claim 层，样本在 `criteria_cases.json`。那 10 条确实踩到了这些形状（H2 的 `4.76%` vs `0.0476`、H1/A3/T2 的 items 配对、I5 的 `cite_oob`、A1 的错下标），**但它们的 `covers` 是自由文本，没有机器可读的分支标签**。所以这一轮只把 verdict 层做成闸；claim 层「哪些分支没样本」仍然靠人读——不把它写成"已覆盖"。要让 claim 层也进闸，先得给 `criteria_cases.json` 的 `covers` 换成分支枚举，这是 P2 的残余，不是完成态。

**残余与代价**

- `fixture_hash` 已变（`304fc7cfb214` → `d7264127a18c`，17 → 40 条）。跑了一次全量：`eval/report_20261202_2255_f083c3f.json`，四轴与基线 `2115_3e730bf` **逐项相同**，只有夹具轴不同 → 证明夹具换形态没动尺子；结果 26/27（`M2` 一条 `cite_wrong`，模型侧抽样），**不构成新基线**，`2115` 仍是当前基线。
- 合成句仍占 38/40，`real` 只有 2 条，且都来自 H2。这个比例下可以说"判据的形状被验过"，不能说"误杀率可估"。
- 正例的句式是我按判据反推的，天然偏向"判据认得出来的说法"。它证明的是「判据不会杀掉这类正确答法」，不是「判据认得出所有正确答法」——后者只能靠 replays 里继续捞真实句。
- `kw:partial` 只有 1 条（H1 的 2/3）。这一档的风险是「部分命中被当成过」的口径变化，1 条够报警、不够定标。
---

## 七、claim 层：把「值对」和「归对」分开（2026-12-02，D-43）

上一节末尾留了一句：verdict 层已成闸，claim 层的分支标签还是自由文本。这一节补它。起因是 `M2` 那次判红：**结论里的数是对的**（`6.67%` 确实是 `B20261101` 的误判率），但 `ref` 写成了 `batch[9]`，指向 `B20261106` 的 `16.67%`。判据红得对，可当时没有任何机器可读的东西说明「它红在哪一支」。

### 7.1 一手文献怎么说

| 来源 | 核心判据 | 对我们的意思 |
|---|---|---|
| **ALCE**（Gao et al., EMNLP 2023，arXiv 2305.14627） | citation recall：被引段落拼接必须 NLI 蕴含该句，否则该句 recall 记 0；citation precision 专判 "irrelevant citation"——单独不能支撑、且去掉后其余证据仍能支撑 | 「值对但指针指到另一条记录」= 不支撑 = 该句 recall 0。**指针是归属，不是装饰**。这条直接支持把 `path:value-bad`（含下标错一位）单列成红分支，而不是并进"引用有问题" |
| **SAFE / Long-form factuality**（Wei et al., NeurIPS 2024，arXiv 2403.18802） | 把长回答拆成 individual facts 逐条判 supported，precision（支持占比）与 recall（覆盖占比）合成 F1；与人类一致率 72%，分歧样本上胜 76% | 判据要**逐条 claim 判**、再汇总，不能整段给一个分。我们的 `claims_n=23` 逐条验，正是这个粒度；`multi:ok` / `multi:bad` 是它的"一条 claim 里多个 fact"情形 |
| **RAGChecker**（arXiv 2408.08067） | 细粒度诊断指标：claim 级 + 检索级分开量，强调 measure 可靠性与 human judgment 的相关 | 诊断要能指出**哪一层坏了**（检索没给到 / 给了但没用对 / 用了但引错），不能只报"这条没过" |
| **Anthropic《Demystifying evals for AI agents》** | ① 每条任务配参考解，证明可解；② **balanced problem sets**：该发生与不该发生两侧都要有样本，否则模型只朝一侧优化；③ 判据过严是反例（把 `96.12` 判错，因为期望写 `96.124991`）；④ 给模型一条退路（`Unknown`） | ②就是"按分支铺、正反成对"的出处；③提醒别把格式差异判成事实错；④对应我们的 `unscored`（P4，未做） |
| **SWE-bench harness / FAQ** | Docker 隔离；缓存键是 `run_id + instance_id`，官方明说换了 patch 但 run_id 相同会复用旧结果 | 身份必须含内容——已在 P5 的 `grader_hash` 用了；这次沿用同一逻辑：分支标签必须真的落在计数器上，不能只写在 `covers` 里 |

一句话：**claim 层的判据不是"结论对不对"，是"每个数有没有归属、归属对不对、引文是不是原文"**。ALCE 把这三件事拆成 recall / precision / irrelevant，SAFE 把它拆成逐 fact 的 supported，我们照这个拆法把 `_verify_claims` 的分支枚举出来。

### 7.2 落地：17 条分支 + 自证标签 + 覆盖闸

`eval/check_criteria.py` 新增 `BRANCHES` 注册表（分支名 → 中文说明 / 计数器 / 颜色）：

| 分支 | 含义 | 颜色 | 计数器 | 样本数 |
|---|---|---|---|---|
| `path:ok` | 路径成立、有值可核 | 绿 | `path_ok` | 6 |
| `path:value-bad` | 字段取得到，但值不在所指记录、不在同级记录、也不在所指结构内部（真编数） | 红 | `path_bad` | 2 |
| `path:locate-off` | 值在候选的同级记录里，但不在所指那一行 → 软失，单列不否决（D-58） | 软 | `path_bad` | 1 |
| `path:shape-off` | `ref` 指向数组/结构、值确实在结构里 → 判据核不了配对方式，软失不否决；值不在则落回 `path:value-bad`（D-59） | 软 | `shape_off` | 1 |
| `path:miss` | 工具对，字段路径取不到 | 红 | `path_miss` | 1 |
| `ref:format` | `ref` 不是 `工具名#路径` | 红 | `ref_bad` | 1 |
| `ref:ambiguous` | 同工具多组参数各调一次，`ref` 无指纹且值对不上任何一次 | 红 | `ref_ambiguous` | 1 |
| `cite:oob` | 工具存在，但本轮视野里没有它的返回 | 灰 | `cite_oob` | 1 |
| `derived:ok` | 无 `ref`，算式重算对得上 | 绿 | `derived_ok` | 2 |
| `derived:bad` | 给了算式但对不上 | 红 | `derived_bad` | 1 |
| `quote:ok` | 引文逐字出现在 `ref` 指向的原文里 | 绿 | `quote_ok` | 1 |
| `quote:bad` | 引文在原文里找不到 / `ref` 指向的不是文本 | 红 | `quote_bad` | 1 |
| `multi:ok` | `items` 每条「标识+数值」都配到正确记录 | 绿 | `multi_ok` | 6 |
| `multi:bad` | `items` 有记录配错（值在数组里但 key 配错） | 红 | `multi_bad` | 1 |
| `path:index-ref` | `ref` 用 `[n]` 指记录、值核到 → 趋势线，只计数不否决（D-60） | 软 | `index_ref` | 1 |
| `path:dup-key` | `{字段=值}` 命中多条同级记录 → 无法唯一定位，判失败（D-60） | 红 | `ref_dup_key` | 1 |
| `unsourced` | 有数字、没 `ref`、也没算式 | 灰 | `unsourced` | 1 |

两条元检查（不是夹具）：

- **`<branch-tags>`**：每条夹具必须声明 `branches`；名字必须在册；且必须真的落在对应计数器上（绿分支要求该计数器 > 0，红分支还要求 `misquoted` 非空，灰分支只要求计数 > 0）。
- **`<coverage>`**：17 条登记分支每条至少 1 条样本，缺哪条点名哪条。

一次实现上的修正值得记下：最初把「绿分支不许有 `misquoted`」「灰分支不许有 `misquoted`」写在**整条夹具**层面，结果 `A4`（一条对一条错）和 `A1`（`path_bad` + `unsourced` 同时发生）当场红。**颜色只能按分支自己的计数器判，不能按整条夹具判**——一条夹具本来就可以既有一条正确 claim、又有一条错误的。

夹具从 10 条扩到 17 条：旧 10 条补 `branches` 标签，另加 7 条合成样本补此前没走到的分支（`D-miss` / `D-ref-fmt` / `D-oob` / `D-quote-bad` / `D-multi-bad` / `D-ambiguous` / `D-derived-bad`）。合成样本的 `expect` 是**先按"该落哪支"手写、再复算对照**，不是拿复算输出反填——否则就变成"判据输出什么就批准什么"。

闸装到了跑分链路上：`run_eval._fixture_preflight()` 改为调用 `check_criteria.run()`，把元检查计入总数（`17 + 2`），不再用 `len(cases)` 数用例，否则加一条元检查就少 1、测试报"缺一套"，看着像没接线。CI 里 5 条新单测覆盖：全绿、删一条样本被 `<coverage>` 抓、漏标签被 `<branch-tags>` 抓、假标签被抓、claim 退化能穿到 preflight。

**2026-12-03 补笔（D-58）：`13 → 14` 条，多了 `path:locate-off`。** 起因是 `M2` 那一红：值 `6.67%` 确实在 `inspect_device{group_by=batch}` 的返回里，只是 `ref` 写成 `batch[9].rate`（那是 `batch[8]` 的数）。旧口径把它和"值根本不在候选"压成同一个 `path_bad` + `misquoted`，于是「同一句正确的话，写出来就红、删掉就绿」。

- `path:value-bad` 收窄成「真编数」：值不在所指记录、**也不在同一容器的任何同级记录里**。
- 新增 `path:locate-off`，颜色档多一种 **`soft`**，它的见证条件是**反着写的**：计数器 > 0 **且 `misquoted` 必须为空**。软失哪天被改回硬失（`soft=True` 掉了、或 `cite_locate_off` 被加回 `misquoted`），`<branch-tags>` 立刻红——这条闸防的是回退，不是防漏。
- 夹具 17 → 18：`A1` 从「必须保持红」改成软（`misquoted_count` 1 → 0，`path_bad` 仍 1），新增 `A1b`（同结构、值改 42%、任何候选都没有）保持红。**必须成对**——只有两条同时绿，才说明拆分没把编数一起放走（N-17 的另一侧）。

**2026-12-03 二补（D-59）：`14 → 15` 条，多了 `path:shape-off`；`path:value-bad` 再收窄一层。** 起因是 `T1`：claim 是「最近 5 次标定结果均为通过」、`value=5`、`ref` 写 `inspect_device#calibration.records`。旧代码在「ref 是数组/结构」这一步**根本不看值**，一律报「单值 claim 装不下」并硬否决。可那一轮 `calibration.records` 正好 5 条、`result` 全为"通过"，这句话是真的。

- 判据改了顺序：先递归进结构（`_deep_scalars`）找值，再定档。值在 → `shape_off` + `ref_is_collection`（`soft=True`）；不在 → `value_mismatch`（硬）。
- 聚合 claim 单独一条口子：`value` 与数组长度相等（"最近 N 次…"）也算「值在」，但它不比任何一条记录里的字段。
- **不能一律放软**：如果只是「ref 指数组就放过」，那"编一个数指向数组"就逃逸了。所以 `A4`（78 在 `brightness_history` 里）改软、新增 `A4b`（同结构、78 → 90，结构里没有）保持硬，**两条相邻成对**。
- `cite_wrong` 的 `severity` 从「默认 soft」改成**显式 `hard`**：报告写着 soft、结算按硬杀，是标注与判定不同源（T1 的 `fail` 就是靠这一条误杀出来的）。
- 卡片数：`23 条 = 10 真实 + 13 合成`（`A1b` / `A4b` 都是合成对照；`A5-index` / `A6` / `A7` / `A8` 是 D-60 批 1 的内容键四件套）。
- 真样本验证不只靠夹具：用 `nodes.verify`（生产同一条装配路径）对 `eval/replays/20261203_1938` 的 24 条**经过 verify 的**用例重跑一遍 claims 层，旧 22/24 → 新 23/24，**唯一翻转的就是 `T1`（fail → pass，`shape_off=1`、`cite_shape_off_n=1`、`hard_fail=[]`）**。另外 3 条（`I1`/`I4`/`I7`）快照里 `cite_stats` 为空、全量里压根没走 verify（反问类在图上提前结束），跳过不算——强行补跑会造出一条全量不会有的判定。
- **`eval/rejudge.py` 重判不了这一批**：它只重跑 `judge()`，读的是快照里存的 `misquoted` / `cite_fail` / `cite_stats`（当时的 claims 层结果）。改 claims 层时它报"0 翻转"是必然的，别拿它当"改动没生效"或"改动没副作用"的证据。要重判 claims 层就走 `nodes.verify` 重放，上面那段就是这么做的。

**2026-12-04 补笔（D-73）：`18 → 23` 条分支，夹具 `25 → 28`。** 补齐 §7.3 登记的三个缺口（range_bad / cite_cut / 定性三态），D-71 范式：只动判据登记与夹具，`claims.py` 一行未动。

- 新登记 5 条：`range:bad`（红，三触发各一条 claim）、`cite:cut`（灰）、`qual:ok`（绿）/ `qual:bad`（红）/ `qual:unsourced`（灰）。扫描发现 `qual_ok` 已由 H2 真实样本走到（同 D-71 的 range_ok），补标签即可；红/灰两侧合成。
- 新夹具 3 条：`D-range-bad` / `D-qual` / `D-cite-cut`，expect 先手写再复算零差异。探针挖出一条契约细节：**ref 字段整条漏写 ≠ ref:null**——漏写判契约违规红，显式 null 才走 qual_unsourced 灰。
- `rebuild_ev` 支持对象条目 `{"raw", "truncated"}`：生产 evidence 带 truncated 标记（nodes.py 1188-1190），纯字符串装不下，cite_cut 分支此前在夹具里**结构性走不到**。
- `check()` 比对 tuple 补六个计数器（range_ok / range_bad / cite_cut / qual_ok / qual_bad / qual_unsourced）——只登记分支不比对计数器，期望值那一半就是手写自我声明（D-60 批 1 同款修法）。H2 expect 补 `qual_ok: 1`。
- 验证：check_criteria 30/30（23 分支）、单测 1295 全绿、文档四闸绿。`claims.py` 未动 → code_hash 不变，旧 25 条 expect 未改且全过；**未跑全量**，以确定性复算代替（D-71 同范式）。变异体表仍 14 条，新分支无专属变异体（夹具本身是已知错样本，红得出来）；为三个 range 红触发加变异体留作后续。

### 7.3 这套东西盖不住什么

- **未覆盖分支**：`ref:ambiguous` 的真歧义口径（值恰好等于两次返回的同一个数，需指纹才能解）——改判法属行为轴，D-70 冻结中，保留为缺口。`range_bad` / `cite_cut` / 定性三态已于 D-73 补齐（见 §7.2 补笔），不再是缺口。
- **区间判绿 `range_ok` 已覆盖（D-71）**：H1 的「误判率通常上升 10%-25%」是区间文字 claim（`value=10`、`value_max=25`、`ref=query_light_usage#degradation_estimate`），原文两端 10 与 25 都能找到，`nodes.verify` 复算即 `range_ok>0`。此前全量三轮里 `range_ok` 时 2 时 0，只是模型选不选区间写法的波动，不是分支没被验证；登记成 `range:ok` 后由夹具确定性钉住，不再依赖模型当轮心情。`range_bad` 已于 D-73 登记（`D-range-bad`，三触发各一条 claim）。
- **样本分布不代表真实分布**：28 条里 10 条来自真实 replay、18 条是合成。合成句是我按判据反推的，只能证明「这一支判得对」，不能估「这类错在真实输出里占多少」。
- **单样本分支**：`path:miss`、`path:shape-off`、`ref:format`、`ref:ambiguous`、`cite:oob`、`quote:bad`、`multi:bad`、`derived:bad`、`unsourced`、`range:bad`、`cite:cut`、`qual:bad`、`qual:unsourced` 各 1 条。够报警，不够定标。
- **`ref:ambiguous` 的口径偏窄**：现在的判法是"同工具多组参数、`ref` 没指纹、值对不上任何一次"。如果值恰好同时等于两次返回里的同一个数，这条不会红——那是真歧义，需要指纹才能解，但今天没有这种样本。

### 7.4 代价：判据指纹换代

`run_eval.py` 在 `GRADER_FILES` 里，改 `_fixture_preflight` 就动了 `grader_hash`（`8325a1d175bc` → `5dd93a47e574`）。因此 `verdict_cases.json` 的快照必须重批——`fixtures_build.py --check` 先报 "0 处不一致"（证明只动了接线、没动 `judge_conclusion`），再 `--write` 只更新头字段。重批后 `check_verdict` 44/44、`check_criteria` 19/19；单测 1102 条、`prove_gates` 18/18、`check_criteria_mutants` 13/13，CI run `46917522850` 9 job 全绿（`9645c5f`）。

`fixture_hash` 同时变（`d7264127a18c` → `acca825f2b78` → 重批快照后 `095f7c0bcc3a`：`verdict_cases.json` 的头字段也是内容，重批会再动一次）。与上一轮不同，这次 **grader 轴也变了**，所以旧基线 `2115_3e730bf` 在判据指纹上不再同代，需要一次全量重建基线；夹具轴本身仍不是可比性轴（见第四节）。

**2026-12-03 再换（D-59，同一天第二刀）**：`claims.py`（行为轴）+ `run_eval.py` / `check_criteria.py`（判据轴）又同时动。`code_hash 874b7b600ae8 → b15dc0d29266`，`grader_hash db40b12cbc10 → cc3b88c0a871`（中途 `dc74855526f1` 是 `terminal_claim` 作用域那一刀的中间态，`path:shape-off` 进 `BRANCHES` 后落到 `cc3b88c0a871`），`fixture_hash → dacb56082bee`。`verdict_cases` 40 条 expect **0 处漂移**，只重批头字段；`check_criteria` 21/21（19 条夹具 + 2 元检查）、分支 15 条；单测 1235 条全绿。同代全量 `report_20261203_2000_7b3daa4.json` 作新基线（27/27、`cite_rate 0.9818`）；**它与 `1913_0f391e4`（26/27）不同代，两份不可横比**。

**2026-12-03 三换（D-60 批 1，同一天第三刀）**：`claims.py`（行为轴）+ `run_eval.py` / `check_criteria.py`（判据轴）再动，判据侧这一刀**零模型重跑**。`code_hash b15dc0d29266 → 0ad3a6be16a4`，`grader_hash cc3b88c0a871 → 6deefcc0e8d4`，`fixture_hash dacb56082bee → 7e945212ea6d`。`verdict_cases` 40 条 expect **0 处漂移**，只重批头字段；`check_criteria` **25/25**（23 条夹具 + 2 元检查）、分支 **17** 条；单测 **1249** 条全绿。证据是离线重放 `replays/20261203_1955` 的 24 条（跳过 `I1/I4/I7`）：通过率 24/24 → 24/24、**翻转 0 条**，`index_ref` 合计 138。这一代**没有新全量报告**——它的通过率仍是 `report_20261203_2000_7b3daa4`（27/27），但那已是旧 `code_hash`，不能再当作批 1 的结论。

**2026-12-04（D-73，夹具缺口补齐）**：只动 `eval/check_criteria.py`（**不在 `GRADER_FILES`**，探针核对）与 `eval/fixtures/criteria_cases.json`（`FIXTURE_FILES`）→ `code_hash` / `grader_hash` / `cases_hash` 三件不变，`fixture_hash` 变。按第四节口径夹具轴不是可比性轴，**不换基线**；`claims.py` 未动，判法对旧输入逐条不变（旧 25 条 expect 未改且全过），以确定性复算代替全量（D-71 同范式）。`check_criteria` **30/30**（28 条夹具 + 2 元检查）、分支 **23** 条；单测 **1295** 条全绿。
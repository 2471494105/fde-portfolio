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

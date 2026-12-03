# `ref` 缺 key 判死：`ref_absent` 落地

| 项 | 内容 |
|---|---|
| 日期 | 2026-12-03 |
| 编号 | D-50（`D-43` 的补笔：分支表之外还漏了一种失败形态） |
| 涉及 | `app/graph/claims.py`、`app/graph/nodes.py`、`app/graph/state.py`、`eval/run_eval.py`、`eval/metrics_glossary.py`、`eval/fixtures/criteria_cases.json`、`eval/fixtures/verdict_cases.json`、`tests/test_claims.py`、`tests/test_guardrails.py` |
| 一句话 | 17 种失败码里从来没有「整条 claim 漏写 `ref` 字段」；补成第 18 种 `ref_absent`，**判死**，不并进 `unsourced` 的标灰桶。 |

## 一、问题形态：三种字符串压成同一个 `None`

契约一直写着「`ref` 可以为空，但必须显式」——空着要说，不许不说。这句在文本里躺了很久，代码层从没执行过：

```
ref = c.get("ref")
if not ref:
    stats["unsourced"] += 1
    blocked.append(...)       # 标灰放行，不计失败
```

`dict.get` 把三件事压成同一个 `None`：**没有这个 key** / `"ref": null` / `"ref": ""`。后两种是模型在说「这个数没有出处」，第一种是模型没按契约输出。前者是诚实的空白，后者是格式违约——报告上却只有一行 `unsourced`，谁也分不出模型是在老实交代还是在糊弄格式。

这不是「理论上可能」：`_verify_claims` 的入口是模型自由生成的 JSON，漏一个可选字段是最常见的退化。上次 `doc_refs` 抓到的六个引用指针里，有一个正好落在空行上却没人报——同一个形状：**判据只核它核得动的那一半**。

## 二、做法：一处判定，两条通路

| # | 位置 | 改什么 |
|---|---|---|
| 1 | `_new_stats` | 加第 33 个计数 `ref_absent`，并把「为什么不并进 `unsourced`」写在注释里（写 null 是承认没出处，缺 key 是没按契约输出） |
| 2 | `_verify_quote`（引文型） | 在取 `ref` 之前先判 `"ref" not in c` → `_fail("ref_absent", …)` 并 return | 
| 3 | `_verify_claims` 循环头（数值 / 多值 / 区间 / 算式型） | 同一道关，放在**所有分支之前**。只写在派生分支里就只覆盖算式型，漏写的声明会顺着「没 ref」滑进 `unsourced`，闸只关了半扇门 |
| 4 | `_render_claims` | 缺 key 渲染成 `[没写出处]`，写 null 仍是 `[无出处]`：判据层分成两个桶，正文层不许再合并回去 |
| 5 | `nodes.py` 的 ANSWER prompt | 补一条硬规则：每条 claim 必须有 `ref` 字段；没有出处就写 `"ref": null`；整个字段漏掉判引用失败 |
| 6 | `run_eval.py` | 新增读方 `blk_absent` → summary `blocked_absent_n` + 终端一行「漏写出处字段」（键预算的规矩是「先回答谁读它」，没有读方就不许加键） |
| 7 | `metrics_glossary.py` | 术语表补 `blocked_absent_n`（summary 每个键都必须有中文定义，这条由单测守） |

第 5 条是这次改动里**最容易被事后骂**的一条：判死一个契约里原本没写明的格式要求，等于拿判据罚人。所以 prompt 和判据必须同批落——契约说了，代码才判；代码判了，契约必须说。DOC-117 那次误杀的反面就是这个形状（判据严于契约 → 罚了合法表达）。

## 二·五、大厂对照：判死不是我们发明的（2026-12-03 事后补，如实标注）

**先说顺序问题**：本节是**事后补的**。判据落地当天（同日早些时候）没有查任何厂商文档，依据来自用户两个字「判死」加代码阅读；账本「依据」栏最初还补错了一条引用（见本节末）。把这段写进正文而不是藏起来，是因为「拍板可以快，依据不能事后编」这条规矩只有在被违反过一次之后才立得住。

**Anthropic Citations（一手文档，读于 2026-12-03）**：响应里每段 text block 承载一条 claim 加 `/citations` 列表，引用字段是 `cited_text` + `document_index` + `start_char_index` / `end_char_index`（PDF 用页码、custom content 用块号）。文档原话是模型输出的引用为「a standardized format that are then parsed into cited text and document location indices」——**出处是结构字段，由 API 侧解析**。
对本案的含义：厂商根本没给模型「漏写这个 key 还算交差」的自由；解析不出来就是形态不合法。我们的 `c.get("ref")` 做的正相反——把漏写**修补**成写了 null，替模型把非法形态改造成合法形态。这不是判据严，这是判据替模型还债。

**ALCE（Gao et al., EMNLP 2023）**：把引用质量拆成 citation recall 与 citation precision 两个量，回答的是「有没有引」和「引得对不对」（2026-11-16 / 11-19 检索读过，非本轮阅读）。
对本案的含义：一个计数器不许同时装这两件事。我们原来让「漏写字段」与「承认没出处」共用一个 `unsourced`，等于把 recall 侧的缺失算进 precision 侧的账。

**已撤的错引（照实留）**：本条最初引 SAFE（`2403.18802`）并称其「逐 fact 三态把判不了与判错分开」。复核后不成立：SAFE 把长文拆成原子事实、逐条判 supported / not supported，再用 precision / recall 聚合，属**二值判定**，恰是本文要分开的那一侧。论文编号真实、我写的描述是编的——**这种错比整条编造更难被发现，因为编号点得开**。已从账本撤掉，不硬圆。

**未取到的一手**：OpenAI structured outputs 文档当天 403（`matches glob openai.com`），未引。缺就空着，不拿记忆顶。


## 三、判定口径：三态分开，不留例外

| 模型写了什么 | 计数 | 去处 | 报告上怎么看 |
|---|---|---|---|
| `"ref": "tool#path"` 且能核 | `cited_ok` / `path_*` | 绿 | 引用成立 |
| `"ref": null` + 有算式能重算 | `derived_ok` / `derived_bad` | 绿 / 红 | 算出来的数可验 |
| `"ref": null`（承认没出处） | `unsourced` | **灰**（`blocked`） | 「有未溯源数字」 |
| 整个没有 `ref` 这个 key | `ref_absent` | **红**（`cite_fail`） | 「漏写出处字段」 |

**为什么不给例外**（这是本条最贵的选择）：
- 不给「有算式就放过」：例外依赖别的字段，日后必被忘，闸的形状会从「字段在不在」漂成「看情况」；
- 不给「定性 claim 放过」：纯推理型 claim 照样能写 `"ref": null`，它仍然是灰。死在格式上，不是死在「没引用」上；
- 不给「服务失败放过」：那条已有 `svc_fail` 专用码（基础设施故障不能被记成模型违规），不经这条。

代价写在第四节，回退条件写在那里，不藏在心里。

## 四、代价（明写，免得日后当误杀回退）

1. **定性的、纯推理的 claim 漏写字段也会死。** 原来它们是灰（`qual_unsourced`）；现在要么写 `null` 继续灰，要么红。判据从严，理由是不给例外；代价是模型多一次格式学习。
2. **带 `expr` 的算式 claim 漏写也死。** 本来重算对了就能绿，现在缺字段先红。选这条是因为「算得对」不能替代「按契约写」——否则漏字段的写法只在有算式的 claim 上合法，规格变成两条。
3. **新旧报告不可比。** prompt 改了：同一份旧基线（`report_20261202_2333_45a3c8b.json`）与新代码不是同一把尺子。要比就得重跑全量，本轮明确不跑。
4. **`criteria_cases.json` 的一条夹具被改。** `D-derived-bad` 原本靠「没给 ref」的形状测算式分支；判死落地后它自己会先红在 `ref_absent` 上，于是显式补 `"ref": null`——它测的还是 `derived:bad`，不是把新码当成旧证据。

## 五、验证

| 动作 | 结果 |
|---|---|
| 探针（不经单测，直接调 `_verify_claims`） | 缺 key 数值 → `ref_absent` 1 条、`blocked` 空；同句写 null → `unsourced` 1、`blocked` 1、`cite_fail` 空；缺 key 引文 → 只 1 条 `ref_absent`（无重复计）；缺 key 算式 → `ref_absent` 且 `derived_ok` 0；渲染两行分别是 `[没写出处]` / `[无出处]`；`_new_stats()` 33 键 |
| 新单测 7 条 | `test_ref_absent_dies` / `test_ref_null_is_still_grey` / `test_ref_absent_covers_quote_type` / `test_missing_ref_renders_differently_from_null` / `test_missing_ref_key_lands_in_details_as_ref_absent` / `test_ref_null_does_not_count_as_ref_absent` / `test_qualitative_claim_without_ref_key_dies`；另把 `test_bad_items_do_not_break_render` 与两条定性灰用例补成显式 `null`（它们考的不是标记语义，别让新码顺手改掉它们的意思） |
| 全量单测 | `discover -s tests` **1156 条全绿**（14.2 s，带 `FDE_PG_DSN`）；1149 → +7 |
| 夹具指纹 | `eval/fixtures_build.py`（不带 `--write`）先报「0 处不一致、grader_hash 换代」→ `--write` 只动头两行（`5dd93a47e574` → `c3072e0b22ba`、`approved_at` 2026-12-02 → 2026-12-03）。**没有任何一条期望值被反填** |
| 术语表 / 摘要键 | `test_metrics_glossary` 抓出 `blocked_absent_n` 未登记 → 补 cn/how/unit/note 后转绿 |
| 键预算 | `CiteStatsKeyBudgetTest.LIMIT` 32 → 33，注释里答了「谁读它」 |
| 全仓闸 + CI | `check_docs` 三节 0 红（`ledger_status` 认下 D-50 的「已做 + 日期」，没让这条落成只写在提交里的口头账）；`check_readme_numbers` 一致——**这次是它先红的**：根 README 的「1149 条全绿」「341 条护栏单测」与 `ci.yml` 两处 1149 全部对不上，改到 1156 / 344 才转绿；`check_repo_hygiene` 干净（644 个文件）；`check_criteria` 19/19；`check_verdict` 44/44；`audit_gates` 每闸都有非零出口；`prove_gates` 19/19（控制组绿、弄坏后红、红在预期那处）；CI `47049187847` 三个 job 全绿（docs 13 s / contract 32 s / criteria-mutants 2m10s） |

## 六、未验证（写明，别读成做完了）

- **没有一次带模型的实跑样本。** 「模型到底会不会漏写 `ref`」这件事，本轮只有合成探针，没有一条真实轨迹。真实发生率要等下一次全量，本次不跑（用户明确「不能跑全量」）。
- `--full`（272 s）与 `--with-model` 两档照旧没整跑；本条不动评测节，两档状态与 D-49 残余②一致。
- **行号重指只做了一半。** `claims.py` 的活指针按 `difflib` 映射重指 4 处（见第七节），`nodes.py` 因 prompt 段 +4 行导致**所有指向它的行号整体偏 4**，本轮没重指：那批指针里有相当一部分描述的是 `c8c8ce2` 之前的行为，按偏移改数字只能让「错的知识」看起来更精确。要动就单独一批，逐条核内容再指。
- `criteria_cases.json` 的 13 条 `BRANCHES` 表里**没有** `ref:absent` 一行。补它要有 1 条夹具（`D-ref-absent`）与分支计数，属 D-43 残余③同类的欠账，本轮不夹带。

## 七、行号重指（这次改动自身打断的引用）

`claims.py` 1485 → 1516 行（+31），`doc_refs` 只核「落在空行/越界」，不会替你发现语义漂移。逐条按 `difflib` 映射重指：

| 文档 | 旧指针 | 新指针 | 指的东西 |
|---|---|---|---|
| 待做总表 L297 | `claims.py:1342-1345` | `claims.py:1462-1465` | `if not text:` 的兜底文案（旧指针在改写前就已不指向它，顺手修正） |
| 待做总表 L350 | `claims.py:1064` | `claims.py:1182` | 算式不成立 → `unsourced +1`（同上，旧指针已漂） |
| 待做总表 L359 | `claims.py:1071-1072` | `claims.py:1092-1093` | `_fail()` 上方那两句「明细列表不一样 / 两处必须同一次决定」 |
| 待做总表 L368 | `926` / `1151` / `939` / `1171` / `1186` / `972` / `1236` | `947` / `1182` / `960` / `1202` / `1217` / `993` / `1267` | `blocked` 三分支各自的计数点 |

## 八、失效条件（哪天这条会反过来害人）

1. **模型学不会显式 null。** 下一份全量里 `blocked_absent_n` 若长期非 0 且集中在定性 claim，说明 prompt 的规则没被遵守，而代价全是真红——那时该退回「定性 claim 缺 key 仍标灰」，并把这条码限定在带值的 claim 上（回退点在本次提交之前）。
2. **判据严于契约。** 谁改 prompt 删掉这条规则、却留着 `ref_absent`，立刻变成 DOC-117 那类误杀。两处必须同进同退，单测 `test_qualitative_claim_without_ref_key_dies` 的 docstring 就是这句提醒。
3. **`blocked_absent_n` 没人读。** 键预算的规矩要求每个键有读方；读方是 `run_eval` 的 summary 与终端那一行。谁把那一行删了，这个键就该退回 `cite_fail` 明细（无上限）。
4. **`ref_absent` 变多但报告读不出来。** 它同时进 `cite_fail` 与 `ref_absent` 两处；只留一处的改法是错的——`cite_fail` 回答「哪条、为什么」，`ref_absent` 回答「有几条用例踩过」。
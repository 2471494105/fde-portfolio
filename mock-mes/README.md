# mock-mes

> 模拟"客户现场那台质量管理后端"。不是又一个 demo 服务，是给数据治理判据换一个真实的靶子。

**最后核对：2026-12-12** · 依据 `dsn.py`（`ROLES` / `SECRET_FILE`）与 `scripts/bootstrap.ps1`（取口令顺序）的现状。
改动这两处时请顺手改这一节，否则它就会变成「看着权威、其实已经不对」的那种文档。

## 为什么单独一个库

`fde_sandbox` 里我们自己说了算，权限松、能随便改。客户现场不是：只读账号、结构在对方手里、
改字段不通知。这些差异只有换一台库才演得出来。

## 准备环境与从零跑通（按这个顺序）

三件事有硬次序：**先有口令 → 再建角色 → 再灌数据**。`bootstrap.ps1` 取不到口令就直接停，
不拿默认口令顶上——默认口令顶上去的那一刻，「我配好了」和「我在用演示口令」长得一模一样。
（那三个角色的口令原来就写在 `sql/001_roles.sql` 里、也就是写在公开仓的源码里，12-12 起全部外置。）

### ① 起库，确认 5432 通

```powershell
Test-NetConnection 127.0.0.1 -Port 5432     # True 再往下，False 先去看服务
```

### ② 写 `mock-mes/data/raw_secrets/dsn.json`（已 gitignore）

四个键，键名与 `dsn.py` 的 `ROLES` 一一对应；值是一条**带口令的完整连接串**：

| 键 | 账号 | 给谁用 |
|---|---|---|
| `qms` | `qms_app` | 客户业务系统（只 DML） |
| `ro` | `ro_reader` | 开给我们的只读账号 |
| `aud` | `auditor` | 审计员（只看 `aud` schema） |
| `gate` | `gate_caller` | 敲 `gov.read_guarded` 的门口账号 |

形状（口令按 `sql/001_roles.sql` 那三个角色的实际取值填，别抄示例）：

```json
{
  "qms": "postgresql://qms_app:<口令>@localhost:5432/fde_client",
  "ro": "postgresql://ro_reader:<口令>@localhost:5432/fde_client",
  "aud": "postgresql://auditor:<口令>@localhost:5432/fde_client",
  "gate": "postgresql://gate_caller:<口令>@localhost:5432/fde_client"
}
```

**环境变量优先，缺的键才回落到这个文件**：`FDE_CLIENT_QMS_DSN` / `FDE_CLIENT_RO_DSN` /
`FDE_CLIENT_AUD_DSN` / `FDE_CLIENT_GATE_DSN`（完整串），另有 `FDE_PG_SUPER_DSN` /
`FDE_PG_SUPER_PASSWORD` 给 `bootstrap.ps1` 建角色用。

两条失效条件先写在前面，免得下次当 bug 查：换机器没带这个文件、也没设环境变量 →
`password authentication failed`，这是**没配**不是代码坏了；`dsn.py` 的第三条兜底
（不带口令的 `postgresql://<角色>@localhost:5432/fde_client`）只对 localhost 成立。

### ③ 建角色、建库、建 schema

```powershell
powershell -File scripts\bootstrap.ps1        # 001 → 002 → 003，幂等，重复跑不报错
```

### ④ 灌数据（这个顺序不能换）

`bootstrap` → `004/005`（主数据六表 + 种子）→ `006/007`（业务五表 + 种子）→ `008`（治理四表 + 灌登记册）
→ `011`（工位稳定键；存量库是升级，新装是空操作）→ `012`（整改单表）→ `013`（判据运行台账）
→ `014`（中控台事件表）→ `015`（常见问题目录）→ `016`（目录补 scope / targets 两列，必须在 015 之后）
→ `009`（两条空值补丁，必须在 `007` 之后 —— `007` 清空业务表重灌，跑完不补 009，那两条 NULL 行就没了）
→ `010`（审计触发器 + 越权安全阀，放最后）

跑故障注入或变更模拟前先 `pg_dump` 一份；改坏了按这个顺序重灌，40 秒左右。

### ⑤ 验三条取数路

见下一节。至少跑通 `python scripts\query_readonly.py`（应看到 `[ok]` 行数 + 越权被拒），
它同时证明口令配对了、只读账号确实读不了 `gov`。

### ⑥ 起服务、跑演示验收

```powershell
powershell -File api\run.ps1                       # 8021，别用双击 index.html
python -X utf8 scripts\verify_demo.py              # 14 项：能开 / 白名单 / 互斥 / 只本机 / 真跑 / 读面未变
```

`verify_demo.py` 会真调一次巡检再调一次处置清单，要求 8021 在跑、库里有数据。
它断的是「不崩 + 幂等」，不断 `exit==0`：巡检第一次跑到新事件时按设计退 1（`patrol.py` 末行），
紧接着同一份数据再跑一次必须退 0。

## 五个账号的分工

| 角色 | 能做什么 | 演谁 |
|---|---|---|
| `postgres` | DDL + DML | 客户 DBA |
| `qms_app` | 只 DML；`CREATE` 必须被拒；只能写审计、读不了审计 | 客户业务系统 |
| `ro_reader` | 只 `SELECT`，只在 `public`；连接带 `default_transaction_read_only=on` | 开给我们的只读账号 |
| `auditor` | 只看 `aud` schema | 审计员 |
| `gate_caller` | 只被授予 `gov.read_guarded` 的 `EXECUTE` | 敲阀门的门口账号（演「拒绝也留痕」） |

**口令不在代码里**：每个角色一条 DSN，按「环境变量 → `data/raw_secrets/dsn.json`
（已 gitignore）→ 不带口令的兜底」取，见 `dsn.py`。少了就停，不会拿默认口令顶上。

**为什么阀门不给 `ro_reader` 敲**：这条函数在拒绝时要往 `aud.audit_log` 写一条，
而 `ro_reader` 的连接是只读事务——事务只读挡的是事务，`SECURITY DEFINER` 换的是权限、
换不掉这个属性，所以「只读账号」和「拒绝留痕」在同一个事务里不可能同时成立。
拆一个只拿 `EXECUTE` 的账号，两种保证各自保住。详见 `sql/010_audit.sql` 第 6 节。

## 三条取数路（同一份数据，三种信号强度）

```powershell
# ① 只读库直连：信号最强（元数据，空列也看得见），但看不到 gov/aud
python scripts\query_readonly.py

# ② CSV 导出：只有表头没有类型；编码、字段集、列序都可变（客户导出就是这样）
python scripts\export_csv.py                                   # utf-8，9 列
python scripts\export_csv.py --encoding gbk --columns equip_no conf_pct rec_id

# ③ 分页接口：信号最弱（键集合随行、随视图变）
powershell -File api\run.ps1
# 起后访问 http://127.0.0.1:8021/v1/defect_records?page=2&size=10&omit_null=1
```

三条路给出的日期文本不一样，这是设计结果不是 bug：库直连 `2026-11-01 08:00:00+08:00`，
本仓导出的 CSV 同形，客户原始 CSV 是 `2026/11/01 08:00`。

## 改结构的正确姿势：变更单 → 登记册 → 快照

```powershell
python scripts\simulate_change.py --req CR-2026-0001 --action apply    # 改结构 + 补登记册
python scripts\export_registry.py                                     # 重导快照，顺手同步给判据
python scripts\simulate_change.py --req CR-2026-0001 --action revert   # 回滚
```

**三处必须一起动**，少一处判据立刻报红（这不是判据的错）：

| 处 | 谁在改 | 判据看不看得到 |
|---|---|---|
| 库里的列 | `simulate_change.py` 的 DDL | 看得到（信息模式） |
| `gov.field_registry` | `simulate_change.py` 的登记 | 看不到，只是底账 |
| `data/mapping/source_schema/*.json` 快照 | `export_registry.py` | **判据读的就是这一份** |

只改了前两处、没重导快照，`check_source_schema` 照样报 `S1 新增列`——这是本项目最有说服力的一条现象：
**"我们改了、判据还说没改"，根因是副本没换，不是判据失灵。**

## 故障注入（跑判据的靶子）

```powershell
python scripts\inject_faults.py --fault f1 --action apply|revert   # 结构先动、登记落后
python scripts\inject_faults.py --fault f2 --action apply|revert   # 登记先动、结构没动（动的是快照）
python scripts\inject_faults.py --fault f3 --action apply|revert   # 值域收紧、存量违约
python scripts\verify_change_flow.py                              # 15 项检查，自动预清理，可重复跑
```

`f3` 是唯一一种**我们想改也改不进去**的变更：库里早有 `conf_pct=150/-10`，加 `CHECK (0..100)` 会被 PG 当场拒。
先洗数据还是先放宽声明是业务要拿主意的事——判据能做的是把它拦在结构变更这一刻。
## 客户端页面（同一进程里的只读视图：作业五页 + 中控台）

```powershell
.\api\run.ps1            # uvicorn api.app:app --port 8021
# 浏览器打开 http://127.0.0.1:8021/app   （不要双击 index.html，file:// 下拉不到接口）
python -X utf8 scripts\verify_ui.py   # 10 组渲染对账，全 PASS
python -X utf8 scripts\verify_obs.py   # 可观测性六段（连库/指标/新鲜度/静默/不写台账）
python -X utf8 scripts\verify_logs.py  # 运行日志八段（[--base http://127.0.0.1:8021] 可指任意实例）
```

五页和接口是同一个进程：页面上每一个数字，都是 `ro_reader` 从这个库里读出来的，没有第二份假数据。

| 页 | URL | 条数 | 这一页要让你看见什么 |
|---|---|---|---|
| 设备台账 | `/app/#devices` | 48 | 主数据是干净的；`install_dt` 到页面只剩 `2023-01-05`，原始 `2023/01/05` 的写法在库这一层已经丢了 |
| 缺陷记录 | `/app/#defect_records` | 302 | 脏行必须露出来：`conf_pct` 越界（红 2）、`captured_at` 是未来（橙 1）、`lot_no` 空串或 NULL（灰 2，两种"空"分色显示）；KPI `脏行 5 / 302（越界 2 · 未来 1 · 空批次 2）`，与行标同一份 `flag.js` |
| 维修工单 | `/app/#work_orders` | 60 | 两套状态并存，谁也不是权威：红=关单了看板没关（19 张，`已完成` 10 + `已取消` 9），橙=看板关了没关单（6 张），顶部 KPI 直接报 `25 / 60` |
| 数据整改单 | `/app/#remediation_orders` | 2 | 判据红的落点：`RM-20261126-01`（工单 60 行）、`RM-20261126-02`（缺陷 302 行），责任方「产线计划员」、到期 2026-12-03；KPI `未关闭 2 / 2（逾期 0 · 违约 362 行）`。绿=已关闭 / 橙=未关闭 / 红=逾期 |
| 判据运行 | `/app/#check_runs` | 2 | **判据自己有没有在工作**：`gov_check_run` 台账逐次一行（结果 / 红数 / 耗时 / 观测面），KPI 一行报 `运行 4 次 · 最近 1.1 分钟前 · p95 170.6 ms · 4xx/5xx 31（静默判据 0 · 陈旧表 4 · 未来时间 1）`。绿=ok / 黄=warn / 红=fail / 灰=error |
| 数据中控台 | `/console` | 3 条事件 | 深色大屏，**同一进程的第二张皮**：**常见问题目录**（客户库登记 6 类 / 今日命中 3 类，外部自检 3 类单列不计数——其中「结构」自 T29 起**跑过 0 红**，不再是「未跑」，每类带判据、责任方、今日样本、第一步、**明细**链接）、事件流（级别 / 类别 / 状态 / 轮次 / 责任方）、违约行环形（362 / 5 / 0 / 40，合计 407，**只算行类判据**）、各判据红行趋势（**六条 = 只列行类判据**，新接线的判据不会自动多一条线，不伪造「合计」）。第三张卡报「事件扫描 0 分钟前」——**扫描超 24 h 或从未跑，卡片转红并弹横幅说明跑哪条命令恢复**。只读、无关闭按钮；认领与关闭走 `raise_alerts.py --ack/--close` |

| 问题明细 | `/problem?alert=9` | 40 行 | 从事件点进来的**第三张皮**：事件头（红/黄、类别、责任方、轮次、台账 run）+「先做这一步」+ 每张目标表一块（定位列 / 这轮几行 / **改哪一栏** / 行表 / 每行「打开 #键」跳 `/v1/<集合>?q=<键>`）。**只按编号回查、不重算判据**；空值写灰斜体「空」，不补 0 |

翻页与搜索可以直接写进 URL，录屏和复述都靠它：
`/app/?page=2#work_orders`、`/app/?q=CX-14#devices`（命中 9 台）。

**口径说明**：工单页判红/橙**不靠"state→stage_id 映射表"**。库里的种子是状态×阶段交叉出来的，任何一对一映射都会误判一片；能判的只有"事实跟状态对不上"这两个方向。判定只有一份实现：`api/static/flag.js`（`rowFlag` 行标 / `counts` KPI 计数 / `judge` 按工单号列表），行标与 KPI 都调它，词收在 `MES_WORDS`；`scripts/verify_ui.py` 里是同一条规则的独立实现——**两边对不对得上不再是靠人看**：`fde-diagnosis-agent` 的判据 H 会把同一批工单喂给两侧，按工单号比集合（不比条数，条数相等可能是一换一）。

**整改单页的口径**：`state` 只有 `open` / `closed` 两种，**关闭不是点按钮**——`fde-diagnosis-agent` 的 `scripts/raise_remediation.py --close` 会复跑判据，违规归零才写 `closed` + 关闭证据；还剩 60 / 302 行时它直接拒绝。页面按同一套语义着色，数据全来自 `gov_remediation_order`，没有前端自算。

**验收口径**：`scripts/verify_ui.py` 不用截图判对错——截图只能证明"看起来像"。它拿 Edge 无头渲染后的 DOM，把每行底色、标记、页脚区间、页码、上一页/下一页禁用态逐项与 `/v1/*` 的返回体比对，同时收 stderr 里的 CONSOLE 报错。目前 10 组（五页首页 + 末页 + 第 2 页 + 搜索页）全 PASS，控制台 0 报错，侧栏计数 `48 302 60 2 4`。判据运行页的 KPI 断言取整个 `<span id="kpi">` 段再匹配——早先用 `text()` 取 innerHTML 会在内层 `<b>` 的第一个 `</b>` 处截断，读到 `运行 2` 就没了。

**可观测性三个入口**：`GET /healthz`（真连库 `select 1`，失败 503，不是进程活着就算健康）、`GET /v1/obs/summary`（接口指标 + 新鲜度 + 判据台账一次取全，页面首屏只打这一枪）、`GET /v1/obs/{api,freshness,runs}`（各自单独取）。中间件给每个响应加 `X-Resp-Ms`，并跳过 `/v1/obs*` 自身——读指标不能污染指标。`/v1/obs/api` 另给 `errors_by_path`（不只报错误总数，还要答出哪条接口在坏），并跳过浏览器自己来要的 `/favicon.ico`（它的 404 不是接口故障）。`scripts/verify_obs.py` 的 O1–O6 分段证明：连库 / 计数在涨 / 读指标不进样本 / p95 有值 / 工单表被标陈旧（7497.7 h）/ 缺陷表被标**未来时间**（-849.3 h）/ 主数据无时间列不误报 / 30 小时没跑判静默 / `--no-record` 不写台账。口径写在 `docs/20261126_21_可观测性.md`（`DOC-63`）。**另有两个探针**（`DOC-87`）：`GET /ping` 不碰库、只证明进程能响应，给 liveness 用（指给 liveness 的是它，不是 `/healthz`）；`GET /healthz?deep=1` 一次答全三层（就绪 / 数据新鲜度 / 判据静默），`verdict` 与状态码分离——**200 是「能用」，`degraded` 是「有事要说」**，数据脏和判据静默都不摘流量。探针路径不进接口指标样本；探针连接带 `connect_timeout=2`，端口被丢包时也是 503 而不是挂住。

**运行日志两块（`DOC-88`）**：`/console` 底部折叠区，只在第一次展开时读数——上面三张卡答「数据脏不脏」，这块答**「系统自己有没有在干活」**。① **巡检时间线**：`logs/patrol_*.log` 一轮一行，只留三列（开始 / exit / 红·绿），耗时与推送数压进行的 `title`，点行才展开原文（原文随列表一起回来，点时不发请求）；`unparsed`（认不出的行）一律露出来，不悄悄丢——解析失败被吞掉，页面就会显示成「这一轮很干净」。② **诊断耗时**：`runs/*.jsonl` 一次诊断压成一条水平堆叠条（段宽 = 这一步的毫秒，从左到右是执行顺序，失败的工具调用标红），下面一行给账：`模型 45891 · 工具 19036 · 未计 2511 · 共 67438 ms / 11 步 · 最慢 模型 32774 ms`。最新一份 `20261129_180532_bf42`（今天真跑的一轮 H1 诊断，`run_case.py` 产出）：17 事件 / 67438 ms，`plan` 4 次 45891 ms、`tool` 7 次 19036 ms（0 失败）、token 40167；最慢的是第一次 LLM 调用 32.7 s，其次是 `search_manual` 18.5 s。（11-26 那份留作对照：`20261126_154817_29fc` 11 事件 / 12014 ms，`create_work_order` 失败 2129 ms。）**每日统计（最基础的那一档）**：摘要行多一个「今日」——`巡检 9 轮 · 最近 18:10 exit=0 · 今日 1 条 · 4.0 万 token`，鼠标停在上面出近 7 天：`11-29：1 条 · 4.0 万 token · 均 67 s` / `11-26：134 条 · 277.7 万 token · 均 12 s`……数据来自 `/v1/logs/daily`，它只读每份轨迹的**头一行 + 尾 4 KB**（`run_start` 的模型、`run_end` 的 token 与耗时），785 份实测 380–480 ms；分组键取文件名前 8 位而不是 mtime——mtime 会被拷贝和备份改掉，文件名不会。单条轨迹的 token 也回到了那行账上：`… / 11 步 · token 4.0 万 · 最慢 模型 32774 ms`（这是简化时被我误删的，属于回归不是新功能）。**不做成本折算**：单价随模型和渠道天天变，页面写死一个「约 ¥0.42」第二天就会错，报价该由 `stats_tokens.py` 出表时再算。**不做接口窗口**：`/v1/obs/api` 的 p50/p95 与最慢 5 条，上方「给工程师的部分」已经在说——同一件事在两处说两遍就是复杂度，所以日志区里删掉了整块，`/v1/logs/*` 仍不进指标样本（观测面自己的读请求会把自己的 p95 抬起来）。**边界**：`api/run.ps1` 是 `uvicorn --log-level warning`，服务自身访问日志**不落盘**，所以没有「昨天下午那条 500」可查；要查得先做访问日志轮转，本轮没做。只读模块 `api/logs.py`：文件名白名单 + `resolve().relative_to()` 双闸（`/v1/logs/trace/..%2F..%2Fetc` → 404）；785 份轨迹的列表只读首末行，详情才全解析；长字段截断并附 `*_len` 记原长；目录不存在返 `available=false` + `reason`，不返空数组冒充「没有日志」。深链 `/console#logs` 与 `/console?day=20261127#logs`（答辩时把「就是这一天」直接发客户）。验收 `scripts/verify_logs.py` L1–L8 全 `[ok]`（L7 断言锚点按整串 `id="X"` 匹配 + JS 侧 `getElementById("X")` 同时在位，另断言接口窗口**不再**出现；L8 按文件名前缀独立复算每日条数与 token），页面用无头 Edge 读渲染后的 DOM + 目视截图过。**已并入 `scripts/pre_demo.py` 第 4 段**（五项→六项验收，34 s 全绿）——在此之前日志面板整个坏掉，答辩兜底脚本也不会红。11-29 再补进 `verify_auth.py`（页面侧 4 + fde 侧 3 = 七项，两次实测 39 / 40 s 全绿），身份适配层也进了兜底范围；同日又补 `verify_concurrency.py`（`DOC-90` 的并发闸，只连 5432、约 1 s，不往现场插长跑诊断）→ **八项 / 44–46 s** 全绿。

**中控台的口径**：事件不是「每次运行一条」，而是「同一件事只留一条活着」（`dedup_key` + `seen_count`）；同一批红再跑不推、变绿只写「复跑归零」、外发失败写进 `detail.delivery` 且不当作已推。页面只读，不重算判据：未处理事件来自 `/v1/alerts`，违约行与趋势来自 `/v1/obs/runs`，p95/新鲜度来自 `/v1/obs/summary`。趋势线纵轴从 0 起，所以 1 行的变化图上只有约 0.1 px——**不拉伸纵轴**（那会把噪音画成悬崖），改在数字右侧写「较上一次」`−1 / ±0 / +n`。明细链的口径（编号在台账 `gov_check_run.details.ids`、编号→表读 `gov_issue_catalog.targets`、行→片段由 `api/problems.py` 按主键回查，**不重算判据**）与 `scope=external` 的更正（`data_contract` 跑 `fde_sandbox`、`source_values` 跑 `client_a` 的 CSV，撤出客户事件流，历史 #6/#7 以「口径更正」关闭）见 `fde-diagnosis-agent/docs/20261127_27_问题数据指向目标数据.md`（`DOC-69`）；常见问题目录的口径（登记 8 类 ≠ 8 个问题、`red_count` 三种单位、值域黄不写成红、静默样本不取推送数）见 `fde-diagnosis-agent/docs/20261127_26_常见问题目录.md`（`DOC-68`）；页面 `3 / 6 类`（客户库）与事件「类别」列都来自 `gov_issue_catalog` 与事件 `detail`，页面不自己拼名字。验收 `scripts/verify_console.py` C1–C12d 全 PASS（含事件标题都是明细链接、明细页渲染出首步与改哪一栏）（含「无任何外网资源」——断网现场也能开），`scripts/verify_alerts.py` A1–A7 全 `[ok]`（在 `fde-diagnosis-agent` 下跑）。口径写在 `docs/20261126_23_中控台与推送.md`（`DOC-65`），「补一行→367 变 366→复原」的彩排见 `docs/20261127_25_收口演示.md`（`DOC-67`）。

**截图证据**：`out/ui/*.png`（1280 与 1024 两档，设备/缺陷/工单/整改单/判据运行各一套，另有 `console-catalog-1280.png`（3 / 6 类客户库 + 外部 3 类、目录 9 行带明细列、事件流 3 条、趋势 6 条、违约行 407）与 `console-catalog-1024.png`，`console-problem-1280.png`（T27 新版目录 + 事件标题链接）、`problem-alarm-1280.png`（报警 40 行两列全空）、`problem-defect-1280.png`（5 行脏值原样）以及彩排瞬间的 `console-fix-visible-1280.png`：合计 366、工单 361、趋势 `−1`、事件 #1「已认领」）。另有运行日志两张：`console-logs-1280.png`（今日 5 轮 + 诊断耗时两块同屏，整块约 300 px 高）与 `console-logs-1127-1280.png`（11-27 那天 24 轮、表体滚动头不动）。

## 目录

```
sql/001_roles.sql          四个账号（集群级）
sql/002_database.sql       建库 fde_client
sql/003_schema.sql         骨架与授权（public / gov / aud）
sql/004_master.sql         主数据六表
sql/005_master_seed.sql    主数据种子 4线/16工位/48设备
sql/006_biz.sql            业务五表
sql/007_biz_seed.sql       业务种子 60/80/300/40/120
sql/008_gov.sql            治理四表 + 从元数据灌登记册
sql/009_null_anomaly.sql   两条"库里形态的空值"（NULL 与空串不是一回事）
sql/010_audit.sql          审计触发器（update 只记变化的列）+ 越权安全阀 gov.read_guarded()
sql/011_station_id_upgrade.sql  工位稳定键 station_id（存量库升级，幂等；新装由 004/005/006 直接建）
sql/012_remediation.sql    数据整改单 gov_remediation_order（同契约同表只许一张 open）
sql/013_observability.sql 判据运行台账 gov_check_run（判据跑没跑、跑了多久、红多少）
sql/014_alerts.sql         中控台事件表 gov_alert（dedup_key / seen_count / open-acked-closed 三态）
sql/016_issue_catalog_scope.sql  目录补 scope / targets 两列（客户库 vs 外部自检、问题→目标表映射）
sql/015_issue_catalog.sql  常见问题目录 gov_issue_catalog（8 类：客户的说法 / 判据 / 责任方 / 首步 / 口径）
scripts/bootstrap.ps1      一条命令跑完 001~003，幂等
scripts/export_registry.py 登记册 -> 与 source_schema 同构的 JSON
scripts/query_readonly.py  只读取数 + 越权自证
scripts/export_csv.py      可配字段集/列序/编码的 CSV 导出
scripts/verify_audit.py    T7 验收九条断言（用合成探针工单，可反复跑）
scripts/simulate_change.py 按变更单执行/回滚 DDL，只认 approved
scripts/inject_faults.py   三种故障注入（结构先动 / 登记先动 / 值域收紧）
scripts/verify_change_flow.py T8 验收十五项检查，自带预清理
api/app.py                 分页接口（FastAPI，8021）+ 静态挂载 /app
api/static/index.html      客户端五页（单文件 HTML + CSS，无框架）
api/problems.py            事件 → 台账编号 → 目标行（只回查、不重算判据）
api/static/problem.html    问题明细页（深色，只读；事件头 + 指引 + 行表）
api/static/console.html    数据中控台（深色，只读；与作业页同进程、同端口）
api/obs.py                 可观测性：接口指标环形缓冲 + 数据新鲜度 + 判据运行台账
api/logs.py                运行日志两视角 + 每日汇总（只读）：巡检轮次 / 轨迹列表与明细 / 按天条数与 token（白名单 + 目录逃逸双闸）
api/static/flag.js         红/橙判定唯一的一份实现（行标与 KPI 共用；判据 H 拿它对账）
scripts/verify_ui.py       五页渲染对账（DOM vs 接口，10 组检查）
scripts/verify_console.py  中控台渲染对账（C1–C12d：五组数字 + 环形 + 趋势「较上一次」+ 目录行数与命中数 + 事件类别列 + 违约行不混单位 + 无外链）
scripts/verify_obs.py      可观测性六段验收（O1–O6）
scripts/verify_logs.py     运行日志八段验收（L1–L8：轮数/判据条数/轨迹份数/账平/穿越/不污染指标/页面锚点/每日统计复算）
```

**执行顺序**：见上面「准备环境与从零跑通」第 ④ 步——**只写那一处**。这里原来自己写了一份（停在 `012`），
`013`–`016` 加进来之后没跟上，于是「按 README 装」会缺四张表；两份都写就是两份都会过期。
`007` 会清空业务表重灌，跑完必须再跑 `009`，否则那两条 NULL 行没了。

连接串在 `.env`（不入库）。

## 判据侧（在 agent 仓库里）

这个库的价值是"给判据当靶子"，判据本身不在这个目录。`export_registry.py` 导出的快照给 `fde-diagnosis-agent/scripts/check_source_schema.py` 用（S1–S4），`--sync-to` 直接落到 `data/mapping/source_schema/`。

换源验收——把八条判据指到 `fde_client`，看换一家客户时哪几处必须拒跑——跑法与九条反例的档位见 `../fde-diagnosis-agent/docs/20261126_13_换源验收.md`（`DOC-55`）。反例造在 `probe` schema 的同构影子表上，这个库的客户表一行不动。

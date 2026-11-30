# 部署落点：systemd 与 Nginx 最小版（2026-11-29）

> 承接 `DOC-86`（离线部署落地清单）与 `DOC-91`（超时分层落点图）。
> DOC-86 是"要补什么"的清单，这份是"补了什么、验到什么程度、哪一步还是空的"。
> 一句话结论：**配置全部落地并自检通过，`systemd` 那半只验到静态，`agent 本体`没在这台机器上跑过——两条边界都写进 `deploy/README.md` §七。**

## 一、这份文档回答什么

1. 客户内网那台 Linux，服务由谁拉起、由谁反代？（§三）
2. 每个参数为什么是这个值，不这么设会怎样？（§四）
3. 怎么证明配置对，而不是"看起来对"？（§五）
4. 哪些是真验过的，哪些没有？（§七）

## 二、结论先行

| 项 | 结果 |
|---|---|
| `deploy/` 目录 | 已建，7 个文件：两个 unit + `fde-agent-nginx.conf` + `install.sh` + `verify_deploy.sh` + `check_env.ps1`（Windows 侧）+ `README.md` |
| `systemd-analyze verify` | 通过，**但退出码不可信**（§六·坑一） |
| `nginx -t`（真实配置在 `/etc/nginx/conf.d/`） | 通过 |
| 自检脚本 | **19 条，19 过 0 失败**（17 静态 + 2 SSE） |
| SSE `proxy_buffering` 效果 | off 首字节 **0.0017 s** vs on **5.007 s**，差约 3000 倍 |
| `check_env.ps1`（Windows 侧第②层） | 本机实跑 `[ALL PASS]`、`exit 0`：17 个变量 × 进程级 / 用户级 / `.env` 三处全空 |
| mock QMS | 已单元化：`fde-qms.service`（8010，只绑 loopback），`fde-agent` 的 `Wants=` 目标；`server.py` 的 DSN 改为可被 `FDE_QMS_DSN` 覆盖 |
| 三条反证 | S7 / S5 / S2 各转红一次，均按预期 |
| `systemctl start` | **没跑过**——云主机 PID 1 是 `dumb-init`，`is-system-running=offline` |
| agent 真实链路走 nginx | **没跑过**——那台机器没有 PG 与项目代码 |

## 三、拓扑与三个进程

原来只有两个进程：`mock_qms`（8010）与 `app.web.server`（8020），都由 `start.ps1` 用 `Start-Process` 拉起。交付形态多了一层，也多了一个必须管的进程：

| 层 | 组件 | 谁拉起 | 挂了会怎样 |
|---|---|---|---|
| 入口 | nginx | `systemd`（系统自带 unit） | 8080 直接拒连，8020 还活着但外部进不来 |
| 应用 | `fde-agent.service` → uvicorn | `systemd` | `Restart=on-failure` 5 秒后重起 |
| 依赖 | PostgreSQL | 系统服务（**本 unit 不 `Requires`**，见 §四·4） | 服务能起，但每个请求 503 |
| 依赖 | mock QMS 8010 | `systemd`（`fde-qms.service`，agent 的 `Wants=` 目标） | 第三幕建单 500 |

`nginx` 是"可选但推荐"：不装它，8020 直连也能演示；装了它，才叫交付形态。

## 四、为什么是这几个参数

每个都写清楚"不这么设的后果"，因为交付现场最怕的是**参数没写、也不报错**。

### 1. `proxy_buffering off` —— 本目录最重要的一行

nginx 默认 `on`，会把上游输出攒在缓冲里。对一条 15 秒才结束的 SSE，客户端看到的是"卡 15 秒然后刷出一整屏"。**`nginx -t` 全绿，应用日志全正常**，唯一的症状是"流式不见了"。
实测差约 3000 倍（§五），这条不是"最佳实践抄来的"，是量出来的。

### 2. `proxy_read_timeout 400s`

单轮最坏 `120 s × 3 次尝试 = 360 s`（`app/graph/llm.py` 的 `max_retries=2`，DOC-91 §四）。
nginx 默认 60 s，会在应用还在正常跑的时候先断，客户端拿到 504，而应用侧那条请求最终是成功的。
**这个 504 会被误判成"模型挂了"，实际是代理层先走了。**

### 3. `limit_conn 20` > `--limit-concurrency 12` —— 谁先拒

两道闸叠在一起时，**必须让应用层先拒**：

- 应用先拒：503 来自 uvicorn，日志里看得见，能定位到"并发闸"
- 代理先拒：503 来自 nginx，应用日志干干净净，排查时你会以为服务挂了

所以 nginx 设 20（更松），故意留出 8 个"能进来但会被应用拒"的余量。这条也写进了 `verify_deploy.sh` 的 S5——两个数字直接比较，破了就红。

### 4. 不写 `Requires=postgresql.service`

PG 的 unit 名在不同发行版不同（`postgresql.service` vs `postgresql@18-main.service`）。写错的表现是 `Failed to add dependency`，一眼看不出是名字问题。
所以**注释掉并留说明**，而不是猜一个。代价是 PG 挂了不会触发本服务重启，收益是不会因为一个名字把服务起不来。

### 5. `TimeoutStopSec=40` > `--timeout-graceful-shutdown 30`

相等时会偶发"收尾到一半被 SIGKILL"，客户端看到连接被重置。留 10 s 余量。

### 6. `ReadWritePaths` 只有 `runs/` 与 `logs/`

`ProtectSystem=strict` 把整棵树变只读，只开这两处。漏一个的表现是"服务能起，但第一次诊断 500"，日志里是 `Permission denied`——和"代码 bug"长得一模一样，很难查。

### 7. `proxy_next_upstream off`

第三幕会建单，**非幂等**。代理层自作主张重试，等于可能建两张单。幂等最后一道在 `mock_qms` 的 `idempotency_key`，但不该被代理层提前触发。

### 8. mock QMS 独立成 unit，不并进 agent

最省事的做法是把 QMS 当成 agent 的子应用（同进程 `mount`），少一个 unit。**没这么做，因为演示第三幕的说服力来自"Agent 调用了另一个系统"**——自己调自己，"幂等键不含日期""HTTP 200 里藏业务码 4001""去重只跟未关闭单"这些真实集成陷阱全部失去意义，那一幕就变成自导自演。

代价是两个 unit 要连起来：

| 写法 | 位置 | 不写的后果 |
|---|---|---|
| `Wants=fde-qms.service` | `fde-agent.service` 的 `[Unit]` | agent 先起，第一次建单撞连接拒绝 |
| `enable fde-qms` 也写进说明 | `install.sh` 结尾 | 重启机器后只有 agent 自启，第三幕失败 |

不写 `Requires=`：QMS 挂了 agent 仍能查库答题，只是建单一格失败。演示里这比"整站起不来"更好讲，告警链也会把它记成 `env_qms` 而不是模型错。

**两个 unit 的 `Environment=` / `EnvironmentFile=` 顺序故意相反**：agent 要 `Environment` 赢（`FDE_AUTH=gateway` 不许被 `.env` 打开），QMS 要 `EnvironmentFile` 赢（DSN 必须让客户改）。顺序反了不报错，症状是"改了 `.env` 没生效"或"安全默认被文件打开"，所以 S10 直接核对 unit 默认 DSN 与 `server.py` fallback 是同一个串。

## 五、验证：19 条 + 七条反证

环境：Ubuntu 22.04.5 / nginx 1.18.0 / systemd 249 / Python 3.12。

> 这台机的 nginx master 是 `-c /opt/gem/nginx.conf`（平台自带），include 的是 `/opt/gem/*.conf`，**不读 `/etc/nginx/conf.d/`**；8080 被平台自带的 caddy 占着。所以下面 S4 的 `nginx -t` 通过只证明「放进默认配置树后语法正确」，**不是「运行中的 nginx 会加载它」**（§七·8）。

### 5.1 自检结果

```
== 合计：19 过 / 0 失败 ==
[ALL OK]
```

分项：S1 unit 存在 / S2 verify 静默 / S3 读出 `--limit-concurrency=12` / S4 `nginx -t` / S5 `limit_conn 20 > 12` / S6 `TimeoutStopSec 40 > 30` / S7 三条 SSE 指令 / S8 `.env` 权限 600 属主 fde / **S9 QMS unit 四条**（存在、verify 静默、只绑 `127.0.0.1`、端口 8010）/ **S10 三条**（`Wants=fde-qms.service`、`server.py` 读 `FDE_QMS_DSN`、unit 默认 DSN 与源码 fallback 同串）/ D1 `off` 首字节 < 1 s / D2 `on` 首字节 > 3.5 s。

新增的 S9/S10 三条反证（2026-11-29 晚追加，均按预期转红、还原后 19/0）：

| 反证 | 改什么 | 结果 |
|---|---|---|
| D | qms `--host 127.0.0.1` → `0.0.0.0` | S9 红：18 过 / 1 失败 |
| E | 删掉 agent 的 `Wants=fde-qms.service` | S10 红：18 过 / 1 失败 |
| F | `server.py` 退回硬编码 DSN | S10 红：18 过 / 1 失败 |
| G | unit 默认 DSN 改一个字符（`fde_rag`→`fde_rag2`） | S10 红，且把两边值都打出来 |

### 5.2 SSE 的两个数

| 配置 | 首字节 | 收完 |
|---|---|---|
| `proxy_buffering off` | **0.0017 s** | 5.008 s |
| `proxy_buffering on` | **5.007 s** | 5.007 s |

`off` 时首字节几乎立刻到、收完仍是 5 秒——说明是**逐条到达**；`on` 时首字节等于收完时间——说明全部攒在 nginx 里，最后一次性交出。

D2（`on` 必须 > 3.5 s）是**反证**：如果 `on` 也只有 0.0017 s，说明测法有问题而不是配置有效。这条不写，D1 就只是个孤证。

### 5.3 三条反证

| 反证 | 改什么 | 结果 |
|---|---|---|
| A | `proxy_buffering off` → `on` | S7 红：11 过 / 1 失败 |
| B | `limit_conn 20` → `10` | S5 红：11 过 / 1 失败 |
| C | `ExecStart` → `/nope/nonexistent/python` | S2 红（原判据**不红**，见下） |

改完都还原，复跑回到 12 过 0 失败（**当时脚本静态只有 12 条**；现为 17 条，见 §5.1）。

> 这三条是**加 mock QMS 之前**跑的（当时静态 12 条，所以是 11/1）；D–G 是 19 条版本上的反证。数字不同不是矛盾，是脚本长大过。

## 六、两个"闸是假的"教训

### 坑一：`systemd-analyze verify` 退出码永远是 0

反证 C 本来只是走流程，结果发现：

```
$ systemd-analyze verify broken.service
broken.service: Command /nope/nonexistent/python is not executable: No such file or directory
$ echo $?
0
```

**打印错误，返回 0。** 第一版 `verify_deploy.sh` 的 S2 写的是 `[[ $RC -eq 0 ]]`，这条闸在任何情况下都是绿的。

改成"输出为空才算过"（正常 unit 的 verify 是静默的）。

这类错和这个项目 11-28 修过的 `verify_logs` L7 是同一个毛病：**判据用了不可靠的信号**（那次是裸词子串，这次是退出码）。两次都是"反证才发现的"，不是"看代码看出来的"。

### 坑二：注释里的数字会污染 grep

第一版 S3/S6 全局 grep `--limit-concurrency` 与 `--timeout-graceful-shutdown`，而 unit 的注释里也写了这两个参数名（用来说明取值依据）。结果取出两个值、`[ "$STOP" -gt "$GRACE" ]` 直接报 `integer expression expected`。

改成只从 `^ExecStart=` 那一行取。**写注释写清楚了，反而把判据搞坏了**——这是"注释和代码在同一文件"的固有代价，只能靠判据收窄范围，不能靠注释少写。

## 七、没做的（诚实边界）

1. **`systemctl start` 没跑过。** 云主机 PID 1 是 `dumb-init`，`systemctl is-system-running` 返回 `offline`。所以"unit 声明正确"有证据，"systemd 真把服务拉起来过"没有证据。客户机上第一次 `enable --now` 必须有人看着。
2. **agent 没在这台机器上跑过。** 云主机没有 PostgreSQL、没有项目代码。`fde_agent` 上游指向 8020 的空端口，`nginx -t` 只查语法不查连通。SSE 那两条用等价最小配置 + 5 行假上游，验的是 `proxy_buffering` 的效果，不是 agent 的真实流。
3. **wheels 没生成。** `deploy/wheels/` 不入库（体积），需要在同发行版同架构的有网机器上 `pip download`。`psycopg[binary]` 有平台轮子，Windows 上下的包装不到 Linux。
4. **没碰 SELinux / firewalld / `pg_hba.conf`。** 客户机上这三处任一不合，表现都是"服务起了但连不上库"。
5. **mock QMS 已单元化，但仍是演示替身。** `fde-qms.service` 只绑 `127.0.0.1:8010`，不进 nginx；它的 `/health` **不查库**——返回 `{"code":0}` 只证明进程活着，库挂了时建单 500 而 readiness 仍是绿的。这条缺口是刻意的（真实系统的健康检查也常这样），但交付给客户时这一整块 unit 要换成真 QMS 的适配器。
6. **没有 `docker-compose.yml`。** 有 Docker 的环境可以更省事，但最小版先给"没有容器运行时"的客户。
7. **`After=postgresql.service` 是注释状态。** unit 名跨发行版不同（Ubuntu 包 `postgresql.service` / PGDG 多实例 `postgresql@18-main.service`），写错时报 `Failed to add dependency`，看不出是名字问题。装完先 `systemctl list-units --type=service | grep -i postgres` 确认再打开。
8. **`nginx -t` 只证语法，不证"运行中的 nginx 会加载这份配置"——这条是收尾时才发现的。** 验证机的 nginx master 命令行是 `nginx: master process /usr/sbin/nginx -c /opt/gem/nginx.conf`，它的 include 全是 `/opt/gem/nginx-*.conf`，**不读 `/etc/nginx/conf.d/`**；`/opt/gem/nginx.conf`（117042 B）和 `/etc/nginx/nginx.conf`（3800 B）是两个 inode 不同的文件，后者才 include `conf.d/*.conf` 和 `sites-enabled/*`。同时 8080 被平台自带的 caddy（pid 34）占着。
   所以"`nginx -t` 通过"能推出的只有：**放进默认配置树后语法正确、不会因为这份文件让 `nginx -t` 变红**。之前那句"配置已生效"是说过头了。**"reload 后 8080 真的反代到 8020"在这台机器上没有验证过**——要验得先把 8080 让出来、或改成别的端口，再起一个真实 reload 的 nginx。
   SSE 那两条不受影响：它们起的是独立临时实例（`-c $TMP/nginx.conf`，另开端口），验的是 `proxy_buffering` 那几行的效果，与主机 nginx 无关。
   由此还发现 `install.sh` 少一条前置检查：**8080 被占时 `nginx -t` 是绿的、`reload` 会因 `address already in use` 失败，而同机别的站点一起挂**。已补 `8080 空闲` 检查（在装 nginx 之前跑，装完 nginx 自己会占住它）。

## 八、答辩怎么说（30 秒）

> "演示是 `start.ps1` 起两个进程，交付我不这么干——我给了 systemd unit 和 nginx 反代。
> 里面只有三件事是真的必须：**关缓冲**，因为 SSE 过 nginx 默认会被攒住，我在 Ubuntu 上量过，首字节从 0.0017 秒变成 5 秒，而 `nginx -t` 两种配置都是绿的；
> **读超时放到 400 秒**，因为单轮最坏 `120×3=360`，nginx 默认 60 秒会先 504，而应用侧其实成功了；
> **限流让应用先拒**，nginx 设 20、应用设 12，否则应用日志干干净净，排查会指错方向。
> 自检 19 条，其中七条我各破了一次确认会红——包括一条 `systemd-analyze verify` 的退出码永远是 0 的坑。
> 没验的是它真的被 systemd 拉起来过：我那台验证机 PID 1 不是 systemd；而且那台的 nginx 是平台自带的自定义配置，`/etc/nginx/conf.d` 根本没被读，所以 `nginx -t` 我只当语法证据用。"

## 九、处理记录

| 时间 | 动作 | 结果 |
|---|---|---|
| 11-29 22:20 | 探云主机能力 | Ubuntu 22.04 / nginx 1.18 / systemd 249 / PID1=dumb-init / sudo 可用 / 出网 200 / 无 psql |
| 11-29 22:25 | 写 5 个文件 | service / nginx.conf / install.sh / verify_deploy.sh / check_env.ps1 |
| 11-29 22:27 | 装 nginx 配置 + `nginx -t` | 通过（真实文件在 `/etc/nginx/conf.d/`） |
| 11-29 22:27 | 建 fde 用户 + venv + 装 unit + verify | verify 静默通过；反证 C 发现 rc=0 的坑 |
| 11-29 22:29 | 改 S2/S3/S6 判据后复跑 | 14 过 0 失败 |
| 11-29 22:31 | 三条反证 | S7 / S5 / S2 各红一次，均还原 |
| 11-29 22:33 | 清理云主机 | 删 conf / unit / `/opt/fde` / fde 用户，`nginx -t` 仍通过 |
| 11-29 22:45 | `check_env.ps1` 补 UTF-8 BOM 并实跑 | 2716 → 2719 B；`[ALL PASS]`、exit 0。**没 BOM 的话 PowerShell 5.1 会按 ANSI 读中文，提示全乱**——DOC-86 的判据原本就写了这条，第一版漏了 |
| 11-29 22:40 | 写 README + 本文 | — |
| 11-29 23:30 | mock QMS 单元化：新建 `fde-qms.service`、agent 加 `Wants=`、`server.py` 的 DSN 改可被 `FDE_QMS_DSN` 覆盖、install.sh 双 unit、verify 加 S9/S10 | 19 过 0 失败；四条反证 D/E/F/G 各转红一次，均还原复跑 19/0 |
| 11-29 23:30 | 传输踩坑 | base64 落盘后 `server.py` 有一个汉字被替换（`响应体`→`响应佐`），**字节数相同（5457）**，靠 sha16 比对才发现。改回后哈希一致——只用字节数+语法校验会漏 |
| 11-29 23:45 | 收尾发现 nginx 实际加载路径与 8080 归属 | 运行中的 nginx 是 `-c /opt/gem/nginx.conf`，不读 `/etc/nginx/conf.d/`；8080 = caddy(pid 34)。据此收窄本文 §五/§七·8 表述，并给 `install.sh` 补 8080 占用检查 |

文件 SHA256 前 16 位（本机与云主机逐字节比对一致，防止传输时被 `\r\n` 污染）。
**2026-11-30 复核后重算过一遍**——`fde-agent.service` 在 11-29 23:30 加了 `Wants=fde-qms.service`、`install.sh` 补了 8080 前置检查，下面这两个值与 11-29 当时记的不再相同（旧值是 `BF7DCB748C648861` / `22BD987E747B34A6`，已作废）：

```
fde-agent.service      C58F4B98B4E9A249   3291 B
fde-qms.service        9BB131FAC83CFCA5   2360 B
fde-agent-nginx.conf   05135F2D15F709AE   3049 B
install.sh             CE2DA0AB6A8E67F7   9146 B
verify_deploy.sh       4BDFB14CA1166605   8780 B
check_env.ps1          D75D4EA9D6DCE8DD   2719 B
README.md              5FB2AB94635B0083  12545 B
```

## 相关

- `deploy/README.md`（安装、开关、回滚）
- `DOC-86` `20261128_离线部署落地清单.md`（Windows 侧四层清单）
- `DOC-91` `20261129_48_超时分层落点图.md`（`400s` 与 `TimeoutStopSec` 的算术来源）
- `DOC-90`（`--limit-concurrency 12` 的来历）
- `DOC-89`（`FDE_AUTH` 三模式与 fail-closed）

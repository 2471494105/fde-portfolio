# deploy/ —— 交付形态（Linux / systemd + Nginx 最小版）

> 这一层不是演示脚本。本机演示用 `scripts/start.ps1`（Windows、两个 `Start-Process`、前台日志）。
> 这里是"客户 IT 拿过去装到一台内网服务器上"的那一层：谁拉起进程、谁反向代理、谁在断电后自动起来。

## 一、它解决什么

`start.ps1` 停下来的是"我手动起的服务"，客户拿不走。这一层补的是三件事：

| 缺口 | 这里怎么补 |
|---|---|
| 进程没人管：关了终端就没了、崩了不重启 | `fde-agent.service`：`Restart=on-failure`、开机自启、`SIGTERM` 优雅停机 |
| 直接暴露 8020 不安全也不像交付形态 | `fde-agent-nginx.conf`：8080 → 8020，SSE 关缓冲、读超时放宽、单 IP 连接数兜底 |
| 换台机器能不能装起来说不清 | `install.sh`：五步、每步回读、缺 wheel 就报错而不是偷偷联网 |

## 二、拓扑

```
客户浏览器
   │  http://<server>:8080
   ▼
┌──────────────┐   proxy_pass 127.0.0.1:8020
│    nginx     │───────────────────────────┐
│  （可选）     │  proxy_buffering off       │
└──────────────┘  read_timeout 400s        │
                                           ▼
                            ┌──────────────────────────────┐
                            │  uvicorn app.web.server:app  │
                            │  --limit-concurrency 12      │
                            │  (systemd: fde-agent.service)│
                            └───────┬──────────────┬───────┘
                                    │              │ Wants=
                         ┌──────────▼───┐   ┌──────▼────────────────────┐
                         │ PostgreSQL   │   │ mock QMS 127.0.0.1:8010   │
                         │ fde_rag      │◄──┤ (systemd: fde-qms.service)│
                         └──────────────┘   └───────────────────────────┘
                                              建单时写 work_orders
```

两个服务是**一个整体**：`fde-agent` 的 unit 写 `Wants=fde-qms.service`，方向是 agent 等 QMS；反过来不成立。QMS 没有做成 agent 进程里的子应用，因为它必须**看起来是另一个系统**——第三幕的说服力来自"Agent 调了外部工单系统"，自己调自己会让幂等键、`200` 里藏业务码、去重语义这些真实集成陷阱全部失去意义。

## 三、文件

| 文件 | 作用 | 被谁用 |
|---|---|---|
| `fde-agent.service` | systemd unit：用户、工作目录、两个并发参数、加固、写权限收窄 | `install.sh` 拷到 `/etc/systemd/system/` |
| `fde-qms.service` | 第二个 unit：mock QMS（8010，只绑 loopback），agent 的 `Wants=` 目标 | 同上 |
| `fde-agent-nginx.conf` | 反代：SSE 三件套、400 s 读超时、`limit_conn` 20、`proxy_next_upstream off` | `install.sh` 拷到 `/etc/nginx/conf.d/` |
| `install.sh` | 五步安装，每步回读；**不联网、不装系统包、不替你启动** | 客户 IT / 你 |
| `verify_deploy.sh` | 交付自检：17 条静态 + 2 条 SSE 行为 = 19 条，每条都能破 | 装完 / 改完 |
| `check_env.ps1` | 第②层扫描：遥测与代理环境变量"应该没有"，先证成"确实没有"（DOC-86） | Windows 那台演示机 |
| `wheels/` | **不入库，当前目录也不存在**（`.gitignore` 挡着，2026-11-30 复核确认 `deploy/wheels/` 未建）。离线依赖包，在有网的同架构机器上生成（见下）；没生成时 `install.sh` 第 3 步会直接报错退出，不是静默降级 | `install.sh` |

生成 wheels（必须在**和客户机同架构同发行版**的 Linux 上做，`psycopg[binary]` 的平台轮子不通用）：

```bash
python3 -m pip download -r requirements.txt -d deploy/wheels --only-binary=:all:
```

## 四、装法（5 步，每步都有判据）

```bash
# 0. 前置：目标机已有 python>=3.11、postgresql-client、nginx（可选）；.env 已按模板写好
export PGPASSWORD='***'
sudo bash deploy/install.sh
```

| 步 | 做什么 | 判据（不过就停） |
|---|---|---|
| 1 | 查 python/psql/nginx/8020 空闲 | 缺哪个报哪个名字；版本 < 3.11 直接退出 |
| 2 | 建 `fde` 系统用户 + `/opt/fde/...` 骨架，`.env` 600 属主 fde | `.env` 权限与属主当场回读 |
| 3 | 建 venv，`pip install --no-index --find-links wheels` | `import fastapi/uvicorn/psycopg/langgraph` 全过；缺 wheels 直接报错退出 |
| 4 | 灌 `data/schema.sql` + `data/seed/002_data.sql` | 四张表计数必须等于 `5 / 1 / 1000 / 8`，不等就停 |
| 5 | 装两个 unit（agent + QMS）与 nginx 配置，`nginx -t` 后才 reload | `nginx -t` 不过就 die，不 reload |

装完**不自动启动**，打印 `systemctl enable --now` 与验证命令。第一次启动要有人看着。

## 五、五个开关（动之前先看这张表）

| 开关 | 位置 | 生产值 | 本机演示值 | 代价 |
|---|---|---|---|---|
| `FDE_AUTH` | unit 的 `Environment=` | `gateway`（fail-closed，无身份头即 401） | `off` | 改回 gateway 只需改这一行 |
| `--limit-concurrency` | unit 的 `ExecStart` | 12（按核数调） | 12 | 与 nginx `limit_conn` 必须保持"nginx 更松" |
| `TimeoutStopSec` | unit | 40（> graceful 30） | 40 | 相等会偶发收尾被砍 |
| `proxy_read_timeout` | nginx | 400s（> 单次最坏 360s） | — | 小于 360 会在应用正常跑时先 504 |
| `FDE_THREAD_LOCK` | `.env` | on（会话级 409） | on | 关掉只剩进程级 503 |
| `FDE_QMS_DSN` | `fde-qms.service` 的 `Environment=`，允许被 `.env` 覆盖 | 客户实际库地址 | 同左 | 见下 |

**两个 unit 的 `Environment=` / `EnvironmentFile=` 顺序是相反的，这是有意的：**

| unit | 顺序 | 谁赢 | 为什么 |
|---|---|---|---|
| `fde-agent` | `EnvironmentFile` 在前、`Environment` 在后 | `Environment` | `FDE_AUTH=gateway` 是安全默认，不允许被 `.env` 里的 `off` 打开 |
| `fde-qms` | `Environment` 在前、`EnvironmentFile` 在后 | `EnvironmentFile` | DSN 是客户环境的事实，必须允许客户在 `.env` 里改掉默认值 |

顺序写反**不会报错**，表现是"改了 `.env` 没生效"或"安全默认被文件悄悄打开"。所以两处都留了注释，`verify_deploy.sh` 的 S10 还会核对 unit 默认 DSN 与 `server.py` 的 fallback 是同一个串——两处漂了也会静默生效错误那个。

## 六、验证结果（2026-11-29 实跑）

环境：Ubuntu 22.04.5 / nginx 1.18.0 / systemd 249 / Python 3.12。

> **这台验证机的 nginx 不是常规部署**：master 用 `-c /opt/gem/nginx.conf`（平台自带），include 的是 `/opt/gem/*.conf`，**不读 `/etc/nginx/conf.d/`**；8080 被平台自带的 caddy 占着。所以 `nginx -t` 通过只证明「这份文件放进默认配置树后语法正确」，**没有证明运行中的 nginx 会加载它**。细节见 §七·8。

```
== 合计：19 过 / 0 失败 ==
[ALL OK]
```

（12 条针对 agent + nginx，5 条针对 mock QMS：unit 存在、verify 静默、只绑 127.0.0.1、端口 8010、依赖方向与 DSN 一致。）

其中 SSE 那两条是本轮最值钱的数据：

| 配置 | 首字节 | 收完 | 说明 |
|---|---|---|---|
| `proxy_buffering off` | **0.0017 s** | 5.008 s | 逐条到达，流式成立 |
| `proxy_buffering on`（默认） | **5.007 s** | 5.007 s | 攒到最后一次性吐出 |

**差约 3000 倍。** 而这两种配置下 `nginx -t` 都是绿的、应用日志都正常——这就是为什么它必须单独量，不能靠"配置看起来对"。

Windows 侧那半（`check_env.ps1`）本机实跑：17 个变量的进程级、用户级、`.env` 三处全空，`[ALL PASS]`、`exit 0`。这只证明演示机这一层干净，不证明断网能装——后者要 `wheels/`。

三条反证（每条都按预期转红，证明判据不是假闸）：

| 反证 | 改什么 | 结果 |
|---|---|---|
| A | nginx `proxy_buffering off` → `on` | S7 红，11 过 / 1 失败 |
| B | nginx `limit_conn 20` → `10`（小于应用 12） | S5 红，11 过 / 1 失败 |
| C | unit `ExecStart` → `/nope/nonexistent/python` | S2 红（**见下面的坑**） |

**反证 C 暴露的坑，值得单独记**：`systemd-analyze verify` 在 `ExecStart` 不存在时**会打印错误行，但退出码仍然是 0**。如果判据写 `[[ $? -eq 0 ]]`，这条闸永远绿——和这个项目上一次修的"裸词子串断言"是同一类错。现在的判据是"输出为空才算过"。

## 七、已知边界（主动说，不等被问）

1. **systemd 只到静态校验，没真起过。** 用来验证的云主机 PID 1 是 `dumb-init`，`systemctl is-system-running` 返回 `offline`，`systemctl start` 根本跑不起来。所以"两个 unit 声明正确"有证据（`verify` 静默 + 依赖方向与 DSN 一致都能读出），"服务真的被 systemd 拉起过"**没有证据**。真机（客户内网 CentOS/Ubuntu）上必须自己跑一次 `systemctl status fde-qms fde-agent`。
2. **agent 本体没在这台机器上跑过。** 云主机没有 PostgreSQL 与项目代码，`fde_agent` 上游是 8020 的空端口——`nginx -t` 只查语法，不查上游连通。SSE 那两条用的是等价最小配置 + 一个 5 行的假上游，验的是 `proxy_buffering` 这三行的效果，不是 agent 的真实流。
3. **wheels 不是通用的。** `psycopg[binary]` 有平台轮子，Windows 上 `pip download` 的包在 Linux 上装不上。必须在一台同发行版同架构的有网机器上生成。
4. **没碰过的三样**：SELinux 策略、firewalld/ufw 规则、`pg_hba.conf`。客户机上这三处任一不合，表现都是"服务起了但连不上库"，而 unit 日志里只有 `psycopg` 的报错。
5. **Windows 侧的离线包是另一套。** `DOC-86` 的 PowerShell 清单（`check_env.ps1` / `wheels` / `install.ps1`）是给演示机用的；这里只落地了 `check_env.ps1`。两套不要混着讲。
6. **mock QMS 的 `/health` 不查库。** 它返回 `{"code":0}` 只证明进程活着；库挂了时建单 500、但 readiness 仍是绿的。这是演示替身刻意留的（真实系统的健康检查也常这样），生产要换成真 QMS 的适配器，这一整块 unit 会被替换掉。
7. **两个 unit 的 `After=postgresql.service` 都是注释状态。** unit 名跨发行版不同（Ubuntu 包 `postgresql.service` / PGDG 多实例 `postgresql@18-main.service`），写错报 `Failed to add dependency`，看不出是名字问题。装完先 `systemctl list-units --type=service | grep -i postgres` 确认再打开。
8. **`nginx -t` 只证语法，不证"运行中的 nginx 会加载这份配置"。** 验证机的 nginx master 是 `-c /opt/gem/nginx.conf`，include 的是 `/opt/gem/*.conf`；`/etc/nginx/conf.d/` 不在它的加载路径里，8080 也被平台自带的 caddy 占着。所以本条能推出的只有：放进默认配置树后语法正确、不会因为这份文件让 `nginx -t` 变红。**"reload 后 8080 真的反代到 8020"没有在这台机器上验证过。**
   SSE 那两条不受这条影响——它们起的是独立的临时 nginx 实例（`-c $TMP/nginx.conf`），验的是那三行的效果。
   也正因为这个，`install.sh` 里加了 **8080 占用检查**：`nginx -t` 不查端口，8080 被占时 t 是绿的、reload 却 bind 失败，同机别的站点一起挂。

## 八、回滚

```bash
sudo systemctl disable --now fde-agent fde-qms
sudo rm -f /etc/systemd/system/fde-agent.service /etc/systemd/system/fde-qms.service \
           /etc/nginx/conf.d/fde-agent.conf
sudo systemctl daemon-reload && sudo nginx -t && sudo systemctl reload nginx
sudo rm -rf /opt/fde
sudo userdel fde
```

回滚顺序是"先停 agent 再停 QMS"：反过来的话，agent 在 QMS 消失的窗口里建单会失败，日志里留一条 `env_qms`，演示前要额外解释一次。

nginx reload 之前一定先 `nginx -t`：配置写错直接 reload 会让**同一台机器上别的站点一起挂**。

## 相关

- `docs/20261128_离线部署落地清单.md`（DOC-86，Windows 侧四层清单）
- `docs/20261129_49_部署落点：systemd与Nginx最小版.md`（DOC-92，本目录的设计与验证记录）
- `docs/20261129_48_超时分层落点图.md`（DOC-91，`400s` / `TimeoutStopSec` 的来历）

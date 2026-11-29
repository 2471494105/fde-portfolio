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
                                    │              │
                         ┌──────────▼───┐   ┌──────▼─────────┐
                         │ PostgreSQL   │   │ mock QMS :8010 │
                         │ fde_rag      │   │ (另一个进程)    │
                         └──────────────┘   └────────────────┘
```

## 三、文件

| 文件 | 作用 | 被谁用 |
|---|---|---|
| `fde-agent.service` | systemd unit：用户、工作目录、两个并发参数、加固、写权限收窄 | `install.sh` 拷到 `/etc/systemd/system/` |
| `fde-agent-nginx.conf` | 反代：SSE 三件套、400 s 读超时、`limit_conn` 20、`proxy_next_upstream off` | `install.sh` 拷到 `/etc/nginx/conf.d/` |
| `install.sh` | 五步安装，每步回读；**不联网、不装系统包、不替你启动** | 客户 IT / 你 |
| `verify_deploy.sh` | 交付自检：12 条静态 + 2 条 SSE 行为，每条都能破 | 装完 / 改完 |
| `check_env.ps1` | 第②层扫描：遥测与代理环境变量"应该没有"，先证成"确实没有"（DOC-86） | Windows 那台演示机 |
| `wheels/` | **不入库**。离线依赖包，在有网的同架构机器上生成（见下） | `install.sh` |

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
| 5 | 装 unit 与 nginx 配置，`nginx -t` 后才 reload | `nginx -t` 不过就 die，不 reload |

装完**不自动启动**，打印 `systemctl enable --now` 与验证命令。第一次启动要有人看着。

## 五、五个开关（动之前先看这张表）

| 开关 | 位置 | 生产值 | 本机演示值 | 代价 |
|---|---|---|---|---|
| `FDE_AUTH` | unit 的 `Environment=` | `gateway`（fail-closed，无身份头即 401） | `off` | 改回 gateway 只需改这一行 |
| `--limit-concurrency` | unit 的 `ExecStart` | 12（按核数调） | 12 | 与 nginx `limit_conn` 必须保持"nginx 更松" |
| `TimeoutStopSec` | unit | 40（> graceful 30） | 40 | 相等会偶发收尾被砍 |
| `proxy_read_timeout` | nginx | 400s（> 单次最坏 360s） | — | 小于 360 会在应用正常跑时先 504 |
| `FDE_THREAD_LOCK` | `.env` | on（会话级 409） | on | 关掉只剩进程级 503 |

## 六、验证结果（2026-11-29 实跑）

环境：Ubuntu 22.04.5 / nginx 1.18.0 / systemd 249 / Python 3.12。

```
== 合计：14 过 / 0 失败 ==
[ALL OK]
```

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

1. **systemd 只到静态校验，没真起过。** 用来验证的云主机 PID 1 是 `dumb-init`，`systemctl is-system-running` 返回 `offline`，`systemctl start` 根本跑不起来。所以"unit 声明正确"有证据（`verify` + 三条依赖关系都能读出），"服务真的被 systemd 拉起过"**没有证据**。真机（客户内网 CentOS/Ubuntu）上必须自己跑一次 `systemctl status`。
2. **agent 本体没在这台机器上跑过。** 云主机没有 PostgreSQL 与项目代码，`fde_agent` 上游是 8020 的空端口——`nginx -t` 只查语法，不查上游连通。SSE 那两条用的是等价最小配置 + 一个 5 行的假上游，验的是 `proxy_buffering` 这三行的效果，不是 agent 的真实流。
3. **wheels 不是通用的。** `psycopg[binary]` 有平台轮子，Windows 上 `pip download` 的包在 Linux 上装不上。必须在一台同发行版同架构的有网机器上生成。
4. **没碰过的三样**：SELinux 策略、firewalld/ufw 规则、`pg_hba.conf`。客户机上这三处任一不合，表现都是"服务起了但连不上库"，而 unit 日志里只有 `psycopg` 的报错。
5. **Windows 侧的离线包是另一套。** `DOC-86` 的 PowerShell 清单（`check_env.ps1` / `wheels` / `install.ps1`）是给演示机用的；这里只落地了 `check_env.ps1`。两套不要混着讲。

## 八、回滚

```bash
sudo systemctl disable --now fde-agent
sudo rm -f /etc/systemd/system/fde-agent.service /etc/nginx/conf.d/fde-agent.conf
sudo systemctl daemon-reload && sudo nginx -t && sudo systemctl reload nginx
sudo rm -rf /opt/fde
sudo userdel fde
```

nginx reload 之前一定先 `nginx -t`：配置写错直接 reload 会让**同一台机器上别的站点一起挂**。

## 相关

- `docs/20261128_离线部署落地清单.md`（DOC-86，Windows 侧四层清单）
- `docs/20261129_49_部署落点：systemd与Nginx最小版.md`（DOC-92，本目录的设计与验证记录）
- `docs/20261129_48_超时分层落点图.md`（DOC-91，`400s` / `TimeoutStopSec` 的来历）

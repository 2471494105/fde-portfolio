#!/usr/bin/env bash
# FDE 诊断 Agent —— 离线安装（Linux / systemd）
#
# 用法（在仓库根目录或任意位置执行都可以，脚本自己定位仓库）：
#   sudo bash fde-diagnosis-agent/deploy/install.sh
#   sudo bash fde-diagnosis-agent/deploy/install.sh --prefix /srv/fde --user fde --skip-nginx
#   sudo bash fde-diagnosis-agent/deploy/install.sh --db-dsn postgresql://postgres@localhost:5432/fde_rag
#
# 做五件事，每件都自带回读（读不到就退出，不往下猜）：
#   1) 前置检查：python3 / psql / nginx / 端口 —— 缺什么直接报名字
#   2) 建系统用户 + /opt 下的目录骨架
#   3) 建 venv，用 deploy/wheels 离线装依赖（--no-index，绝不在客户机上联网装）
#   4) 灌 schema 与种子
#   5) 装两个 systemd unit（agent + mock QMS）与 nginx 配置，收紧 .env 权限
#
# 不做什么（写清楚，免得以为漏了）：
#   - 不装 Python / PostgreSQL / Nginx。这是"离线包"，目标机应当已有；
#     版本不合就报错退出，让你去换机器，而不是在客户机上联网装半小时
#   - 不启动服务。装完只打印 enable/start 命令 —— 第一次启动要有人看着
#   - 不改防火墙、不碰 SELinux。见 deploy/README.md「已知边界」

set -euo pipefail

PREFIX="/opt/fde"
SVC_USER="fde"
DB_DSN="postgresql://postgres@localhost:5432/fde_rag"
SKIP_DB=0
SKIP_NGINX=0

while [[ $# -gt 0 ]]; do
  case "$1" in
    --prefix)     PREFIX="$2"; shift 2 ;;
    --user)       SVC_USER="$2"; shift 2 ;;
    --db-dsn)     DB_DSN="$2"; shift 2 ;;
    --skip-db)    SKIP_DB=1; shift ;;
    --skip-nginx) SKIP_NGINX=1; shift ;;
    -h|--help)    sed -n '2,30p' "$0"; exit 0 ;;
    *) echo "[X] 未知参数: $1" >&2; exit 2 ;;
  esac
done

APP_DIR="${PREFIX}/fde-diagnosis-agent"
DEPLOY_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_DIR="$(cd "${DEPLOY_DIR}/.." && pwd)"

say()  { printf '\n\033[36m== %s ==\033[0m\n' "$*"; }
ok()   { printf '[ok] %s\n' "$*"; }
warn() { printf '[!] %s\n' "$*"; }
die()  { printf '[X] %s\n' "$*" >&2; exit 1; }

[[ $EUID -eq 0 ]] || die "需要 root：sudo bash $0"

say "0/5 前置检查"

command -v python3 >/dev/null || die "没有 python3。这台机器不在支持范围内（离线包不负责装 Python）"
PY_VER="$(python3 -c 'import sys;print("%d.%d"%sys.version_info[:2])')"
python3 -c 'import sys;sys.exit(0 if sys.version_info>=(3,11) else 1)' \
  || die "python3 版本是 ${PY_VER}，需要 >= 3.11（langgraph 与 psycopg 3 的下限）"
ok "python3 ${PY_VER}"

if [[ $SKIP_DB -eq 0 ]]; then
  command -v psql >/dev/null || die "没有 psql。用 --skip-db 跳过灌库，或先装 postgresql-client"
  PGPASSWORD="${PGPASSWORD:-}" psql "$DB_DSN" -tAc 'select 1' >/dev/null 2>&1 \
    || die "连不上 ${DB_DSN}。先确认库已建、密码已 export PGPASSWORD，或改 --db-dsn"
  ok "PostgreSQL 可达且库已存在"
fi

if [[ $SKIP_NGINX -eq 0 ]]; then
  command -v nginx >/dev/null || die "没有 nginx。用 --skip-nginx 跳过反代，或先装 nginx"
  ok "nginx $(nginx -v 2>&1 | sed 's/^nginx version: //')"
fi

if ss -ltn "( sport = :8020 )" 2>/dev/null | grep -q 8020; then
  die "8020 已被占用。装之前先停掉旧的实例（systemctl stop fde-agent 或 kill）"
fi
ok "8020 空闲"

# 8010 是 mock QMS 的端口。它只绑 loopback，但装的时候也得空出来，
# 否则 unit 起来立刻 EADDRINUSE、Restart=on-failure 会每 5 秒重试一次，
# 日志刷屏而 `systemctl status` 只显示 "activating"
if ss -ltn "( sport = :8010 )" 2>/dev/null | grep -q 8010; then
  die "8010 已被占用（mock QMS 的端口）。先停掉旧实例：systemctl stop fde-qms 或 kill"
fi
ok "8010 空闲"

# 8080 是 nginx 的 listen 端口。这里查的是"装之前"——装完之后 nginx 自己就会占住它。
# 不查的后果：nginx -t 全绿（它只查语法，不查端口），reload 时 bind 失败，
# 而这台机器上别的站点会一起挂。
if [[ $SKIP_NGINX -eq 0 ]]; then
  if ss -ltn "( sport = :8080 )" 2>/dev/null | grep -q 8080; then
    die "8080 已被占用（nginx 要 listen 8080）。先停掉占用者，或用 --skip-nginx 自备反代"
  fi
  ok "8080 空闲"
fi

say "1/5 建用户与目录"

if id "${SVC_USER}" >/dev/null 2>&1; then
  ok "用户 ${SVC_USER} 已存在，复用"
else
  useradd --system --home-dir "${PREFIX}" --shell /usr/sbin/nologin "${SVC_USER}"
  ok "已建系统用户 ${SVC_USER}（nologin）"
fi

mkdir -p "${APP_DIR}"
# 只拷运行时要的东西。venv / .venv / out / .git 一律不带
for d in app data docs deploy eval mock_qms scripts tests; do
  [[ -d "${REPO_DIR}/${d}" ]] && cp -a "${REPO_DIR}/${d}" "${APP_DIR}/"
done
for f in requirements.txt README.md; do
  [[ -f "${REPO_DIR}/${f}" ]] && cp -a "${REPO_DIR}/${f}" "${APP_DIR}/"
done
[[ -f "${REPO_DIR}/.env" ]] || die "仓库根没有 .env。先按 .env 模板写好再装（复制到 ${APP_DIR}/.env）"
install -m 600 -o "${SVC_USER}" -g "${SVC_USER}" "${REPO_DIR}/.env" "${APP_DIR}/.env"
mkdir -p "${APP_DIR}/runs" "${APP_DIR}/logs"
chown -R "${SVC_USER}:${SVC_USER}" "${APP_DIR}"
[[ -f "${APP_DIR}/app/web/server.py" ]] || die "拷贝后找不到 app/web/server.py，目录结构不对"
ok "目录就位：${APP_DIR}（app/ data/ mock_qms/ runs/ logs/）"
ok ".env 权限 600 属主 ${SVC_USER}（对上 unit 里的 EnvironmentFile）"

say "2/5 建 venv"

if [[ -x "${APP_DIR}/venv/bin/python" ]]; then
  ok "venv 已存在，复用"
else
  python3 -m venv "${APP_DIR}/venv"
  ok "venv 已建：$( "${APP_DIR}/venv/bin/python" -V 2>&1 )"
fi

say "3/5 离线装依赖"

WHEELS="${APP_DIR}/deploy/wheels"
if [[ ! -d "${WHEELS}" ]] || [[ -z "$(ls -A "${WHEELS}" 2>/dev/null)" ]]; then
  die "缺离线 wheel：${WHEELS}
    在有网的同版本机器上生成：
      python3 -m pip download -r requirements.txt -d deploy/wheels --only-binary=:all:
    然后整目录拷过来。这里不会替你联网装。"
fi
"${APP_DIR}/venv/bin/python" -m pip install --no-index --find-links "${WHEELS}" -r "${APP_DIR}/requirements.txt" >/dev/null
"${APP_DIR}/venv/bin/python" -c 'import fastapi, uvicorn, psycopg, langgraph; print("imports ok")' \
  || die "依赖装完但 import 失败，看上面的 pip 输出"
ok "离线依赖安装完成（import fastapi/uvicorn/psycopg/langgraph 均通过）"

if [[ $SKIP_DB -eq 0 ]]; then
  say "4/5 灌 schema 与种子"
  PGPASSWORD="${PGPASSWORD:-}" psql "$DB_DSN" -v ON_ERROR_STOP=1 -f "${APP_DIR}/data/schema.sql" >/dev/null
  PGPASSWORD="${PGPASSWORD:-}" psql "$DB_DSN" -v ON_ERROR_STOP=1 -f "${APP_DIR}/data/seed/002_data.sql" >/dev/null
  COUNTS="$(PGPASSWORD="${PGPASSWORD:-}" psql "$DB_DSN" -tAc "select (select count(*) from devices)||' / '||(select count(*) from work_orders)||' / '||(select count(*) from defect_logs)||' / '||(select count(*) from alarms)")"
  [[ "${COUNTS}" == "5 / 1 / 1000 / 8" ]] \
    || die "种子数不对：${COUNTS}（应为 5 / 1 / 1000 / 8）。别继续，先查 data/seed 是否被改过"
  ok "灌入完成：devices / work_orders / defect_logs / alarms = ${COUNTS}"
else
  say "4/5 灌库（已跳过）"
fi

say "5/5 装 systemd 与 nginx"

install -m 644 "${DEPLOY_DIR}/fde-agent.service" /etc/systemd/system/fde-agent.service
install -m 644 "${DEPLOY_DIR}/fde-qms.service"   /etc/systemd/system/fde-qms.service
systemctl daemon-reload
# 按实际前缀替换 unit 里的 /opt/fde（两个 unit 都要改）
if [[ "${PREFIX}" != "/opt/fde" ]]; then
  for u in fde-agent fde-qms; do
    sed -i "s#/opt/fde#${PREFIX}#g" "/etc/systemd/system/${u}.service"
  done
  systemctl daemon-reload
  ok "unit 路径已改写为 ${PREFIX}"
fi
for u in fde-agent fde-qms; do
  [[ -f "/etc/systemd/system/${u}.service" ]] || die "unit 没装上：${u}.service"
done
ok "unit 已装：fde-agent.service（8020）+ fde-qms.service（8010，只绑 loopback）"

if [[ $SKIP_NGINX -eq 0 ]]; then
  install -m 644 "${DEPLOY_DIR}/fde-agent-nginx.conf" /etc/nginx/conf.d/fde-agent.conf
  nginx -t >/dev/null || die "nginx -t 失败，配置没生效，别 reload"
  systemctl reload nginx
  ok "nginx 配置已装并通过 nginx -t（反代 8080 → 127.0.0.1:8020）"
fi

cat <<EOF

$(printf '\033[36m== 装完了，但还没启动 ==\033[0m')

为什么不停在这一步就替你启动：第一次启动要有人看着，且失败信息只有当场看得见。

  systemctl enable --now fde-qms fde-agent
  systemctl status fde-qms fde-agent --no-pager
  curl -s http://127.0.0.1:8010/health      # 期望 {"code":0,...}
  curl -s http://127.0.0.1:8020/ping
  curl -s http://127.0.0.1:8020/api/whoami    # 期望 mode=gateway（fail-closed）

两个服务是一个整体：fde-agent 的 unit 里有 Wants=fde-qms.service，
所以 start fde-agent 会顺带拉起 fde-qms；但 enable 必须两个都写，
否则重启机器后只有 agent 起、QMS 不起，第三幕建单会失败。

本机演示要放行（没有客户 IdP 时）：
  systemctl edit --full fde-agent              # 把 Environment=FDE_AUTH=gateway 改成 off
  systemctl restart fde-agent

交付自检：
  bash ${APP_DIR}/deploy/verify_deploy.sh
EOF

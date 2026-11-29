#!/usr/bin/env bash
# 交付自检：静态 10 组 17 条 + （可选）SSE 行为 2 条 = 19 条
#
#   bash deploy/verify_deploy.sh                    # 只做静态（17 条），秒级
#   sudo bash deploy/verify_deploy.sh --with-sse    # 额外起一个 SSE 上游，量 buffering 的真实差别
#
# 为什么要单独验证 SSE：proxy_buffering 写错不会报错，nginx -t 也全绿，
# 唯一的表现是"流式变成卡 N 秒后一次性刷出来"。这类错只有量首字节时间才看得出来。
#
# 2026-11-29 在 Ubuntu 22.04 / nginx 1.18.0 / systemd 249 上实跑：19 过 0 失败（含 S9/S10）；
# 反证 A（buffering）/ B（limit_conn）/ C（坏 ExecStart）/ D（绑 0.0.0.0）/ E（删 Wants）/ F（退回硬编码 DSN）
# 各破一次，均按预期转红后还原。

set -uo pipefail

UNIT="${UNIT:-/etc/systemd/system/fde-agent.service}"
QMS_UNIT="${QMS_UNIT:-/etc/systemd/system/fde-qms.service}"
NGINX_CONF="${NGINX_CONF:-/etc/nginx/conf.d/fde-agent.conf}"
WITH_SSE=0
[[ "${1:-}" == "--with-sse" ]] && WITH_SSE=1

PASS=0; FAIL=0
chk() { # chk <描述> <0/1>  [说明]
  if [[ "$2" -eq 0 ]]; then printf '[PASS] %s\n' "$1"; PASS=$((PASS+1))
  else printf '[FAIL] %s%s\n' "$1" "${3:+  —— $3}"; FAIL=$((FAIL+1)); fi
}

echo "== S1 unit 存在 =="
[[ -f "$UNIT" ]]; chk "unit 在 $UNIT" $?

echo "== S2 systemd-analyze verify =="
# 判据故意不用退出码：systemd 249 在 ExecStart 指向不存在的文件时
# 会打印 "Command ... is not executable"，但退出码仍然是 0（2026-11-29 在 Ubuntu 22.04
# 上用 /nope/nonexistent/python 反证过）。用 rc 判，这条闸永远绿。
# 所以判"输出为空"——正常 unit 的 verify 是静默的。
OUT="$(systemd-analyze verify "$UNIT" 2>&1)"
if [[ -z "${OUT}" ]]; then
  chk "unit 校验静默通过（ExecStart 可执行、依赖声明无冲突）" 0
else
  chk "unit 校验有输出，视为失败" 1 "$(echo "$OUT" | head -3 | tr '\n' ' ')"
fi
# 注意：这一条只证明"声明是对的"，不证明"服务真的能起来"。
# 容器里 PID 1 不是 systemd 时，systemctl start 根本跑不了，别把它当成"起过"。

echo "== S3 应用层并发上限可读出 =="
# 只从 ExecStart 行取：注释里也出现过 "超出 12 即 503"，全局 grep 会取到注释里的数字
EXEC_LINE="$(grep -E '^ExecStart=' "$UNIT" | head -1)"
LIMIT="$(echo "$EXEC_LINE" | grep -oE '\-\-limit-concurrency[ =]+[0-9]+' | grep -oE '[0-9]+' | head -1)"
[[ -n "${LIMIT}" ]]; chk "unit 里 --limit-concurrency=${LIMIT:-未找到}" $?

echo "== S4 nginx 配置语法 =="
grep -q 'proxy_pass' "$NGINX_CONF"; RC=$?
chk "配置里有 proxy_pass" $RC
nginx -t >/dev/null 2>&1; chk "nginx -t 通过" $?

echo "== S5 谁先拒（nginx 限流必须比应用松）=="
NGLIM="$(grep -oE 'limit_conn[[:space:]]+[a-z_]+[[:space:]]+[0-9]+' "$NGINX_CONF" | grep -oE '[0-9]+$' | head -1)"
if [[ -n "${NGLIM}" && -n "${LIMIT}" ]]; then
  [[ "${NGLIM}" -gt "${LIMIT}" ]]; chk "nginx limit_conn=${NGLIM} > uvicorn ${LIMIT}（先拒的是应用，503 语义留在日志里）" $?
else
  chk "nginx limit_conn 与 uvicorn 上限都能读出" 1 "ng=${NGLIM:-?} app=${LIMIT:-?}"
fi

echo "== S6 停机超时必须大于 graceful =="
GRACE="$(echo "$EXEC_LINE" | grep -oE '\-\-timeout-graceful-shutdown[ =]+[0-9]+' | grep -oE '[0-9]+' | head -1)"
STOP="$(grep -oE '^TimeoutStopSec=[0-9]+' "$UNIT" | grep -oE '[0-9]+' | head -1)"
if [[ -n "${GRACE}" && -n "${STOP}" ]]; then
  [[ "${STOP}" -gt "${GRACE}" ]]; chk "TimeoutStopSec=${STOP}s > graceful ${GRACE}s" $?
else
  chk "TimeoutStopSec 与 graceful 都能读出" 1 "stop=${STOP:-?} grace=${GRACE:-?}"
fi

echo "== S7 SSE 相关指令在真实配置里 =="
grep -qE '^[[:space:]]*proxy_buffering[[:space:]]+off' "$NGINX_CONF"; chk "proxy_buffering off" $?
grep -qE '^[[:space:]]*gzip[[:space:]]+off' "$NGINX_CONF"; chk "gzip off" $?
grep -qE 'proxy_set_header[[:space:]]+Connection[[:space:]]+""' "$NGINX_CONF"; chk 'proxy_set_header Connection ""' $?

echo "== S8 .env 权限 =="
ENVF="$(grep -oE '^EnvironmentFile=[^ ]+' "$UNIT" | cut -d= -f2)"
SVCU="$(grep -oE '^User=[^ ]+' "$UNIT" | cut -d= -f2)"
if [[ -f "${ENVF}" ]]; then
  MODE="$(stat -c '%a' "${ENVF}")"
  OWN="$(stat -c '%U' "${ENVF}")"
  [[ "${MODE}" == "600" ]]; chk ".env 权限 600（现为 ${MODE}）" $?
  [[ "${OWN}" == "${SVCU}" ]]; chk ".env 属主 = ${SVCU}（现为 ${OWN}）" $?
else
  chk "EnvironmentFile 存在：${ENVF}" 1
fi

echo "== S9 mock QMS unit（8010 只绑 loopback）=="
if [[ -f "$QMS_UNIT" ]]; then
  chk "qms unit 在 $QMS_UNIT" 0
  # 同 S2：判输出为空，不判退出码
  QOUT="$(systemd-analyze verify "$QMS_UNIT" 2>&1)"
  [[ -z "${QOUT}" ]]; chk "qms unit 校验静默通过" $? "$(echo "$QOUT" | head -2 | tr '\n' ' ')"
  QEXEC="$(grep -E '^ExecStart=' "$QMS_UNIT" | head -1)"
  echo "$QEXEC" | grep -qE -- '--host[ =]+127\.0\.0\.1'
  chk "qms 只绑 127.0.0.1（内部依赖，不该经 nginx 对外）" $?
  echo "$QEXEC" | grep -qE -- '--port[ =]+8010'; chk "qms 端口 8010" $?
else
  chk "qms unit 存在：$QMS_UNIT" 1
fi

echo "== S10 依赖方向与 DSN 一致性 =="
# 方向：agent 等 QMS（Wants），不是反过来
grep -qE '^Wants=.*fde-qms\.service' "$UNIT"
chk "agent unit 声明 Wants=fde-qms.service（agent 等 QMS）" $?

# 这一条防的是"unit 里配了、代码不读"——环境变量注入最常见的假生效。
# 也防两处默认值漂移：unit 的 Environment= 与 server.py 的 fallback 必须同一个串。
SRC="${REPO_SRC:-$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)}/mock_qms/server.py"
if [[ -f "$SRC" ]]; then
  grep -q 'os\.environ\.get' "$SRC" && grep -q 'FDE_QMS_DSN' "$SRC"
  chk "server.py 读 FDE_QMS_DSN（不是硬编码 DSN）" $?
  SRC_DSN="$(grep -oE 'postgresql://[^"]+' "$SRC" | head -1)"
  UNIT_DSN="$(grep -E '^Environment=FDE_QMS_DSN=' "$QMS_UNIT" 2>/dev/null | head -1 | sed 's/^Environment=FDE_QMS_DSN=//')"
  [[ -n "${SRC_DSN}" && "${SRC_DSN}" == "${UNIT_DSN}" ]]
  chk "unit 默认 DSN 与源码 fallback 一致（${SRC_DSN:-?}）" $? "unit=${UNIT_DSN:-?}"
else
  chk "找得到 mock_qms/server.py：$SRC" 1
fi

if [[ $WITH_SSE -eq 1 ]]; then
  echo "== D1/D2 SSE 行为（等价最小配置，非本文件）=="
  STUB_PORT=18080; OFF_PORT=18081; ON_PORT=18082
  TMP="$(mktemp -d)"; trap 'kill $(cat "$TMP/nginx.pid" 2>/dev/null) 2>/dev/null; kill $STUB_PID 2>/dev/null; rm -rf "$TMP"' EXIT

  python3 - "$STUB_PORT" >"$TMP/stub.log" 2>&1 <<'PY' &
import sys, time
from http.server import BaseHTTPRequestHandler, HTTPServer
class H(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        for i in range(5):
            self.wfile.write(f"data: chunk{i}\n\n".encode()); self.wfile.flush()
            time.sleep(1)
    def log_message(self, *a): pass
HTTPServer(("127.0.0.1", int(sys.argv[1])), H).serve_forever()
PY
  STUB_PID=$!
  sleep 1

  # 只复刻真实配置里与 SSE 有关的三行；其余是起的端口与上游。
  # 断言的是"这三行的效果"，不是"你这台机器的 nginx 版本行为"。
  cat >"$TMP/nginx.conf" <<EOF
worker_processes 1;
error_log $TMP/error.log warn;
pid $TMP/nginx.pid;
events { worker_connections 64; }
http {
  access_log off;
  server {
    listen $OFF_PORT;
    location / {
      proxy_pass http://127.0.0.1:$STUB_PORT;
      proxy_http_version 1.1;
      proxy_set_header Connection "";
      proxy_buffering off;
      gzip off;
    }
  }
  server {
    listen $ON_PORT;
    location / {
      proxy_pass http://127.0.0.1:$STUB_PORT;
      proxy_http_version 1.1;
      proxy_set_header Connection "";
      proxy_buffering on;
      gzip off;
    }
  }
}
EOF
  if nginx -c "$TMP/nginx.conf" -p "$TMP" >/dev/null 2>&1; then
    sleep 1
    read -r OFF_TTF OFF_TOT < <(curl -sN -o /dev/null -w '%{time_starttransfer} %{time_total}' "http://127.0.0.1:$OFF_PORT/")
    read -r ON_TTF  ON_TOT  < <(curl -sN -o /dev/null -w '%{time_starttransfer} %{time_total}' "http://127.0.0.1:$ON_PORT/")
    echo "  buffering off: 首字节 ${OFF_TTF}s / 收完 ${OFF_TOT}s"
    echo "  buffering on : 首字节 ${ON_TTF}s / 收完 ${ON_TOT}s"
    awk -v t="$OFF_TTF" 'BEGIN{exit !(t<1.0)}'; chk "off 时首字节 < 1.0 s（逐条到达）" $?
    awk -v t="$ON_TTF"  'BEGIN{exit !(t>3.5)}'; chk "on  时首字节 > 3.5 s（攒到最后一次性到，反证有效）" $?
  else
    echo "  nginx 起不来，看 $TMP/error.log"; cat "$TMP/error.log" 2>/dev/null | tail -5
    chk "临时 nginx 实例可起" 1
  fi
fi

echo
echo "== 合计：${PASS} 过 / ${FAIL} 失败 =="
[[ $FAIL -eq 0 ]] && echo "[ALL OK]" || echo "[有失败]"
exit $(( FAIL > 0 ))

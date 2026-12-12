-- 001_roles.sql —— 四个账号（集群级，在 postgres 库执行）
-- 口令不写在本文件里（2026-12-12，B-4 后续）：本仓是 public，SQL 里的明文口令
-- 等于把口令提交进历史。改为从 psql 变量传入，由 scripts/bootstrap.ps1 从
-- mock-mes/data/raw_secrets/dsn.json（已 gitignore）读出来再传。
-- 依据（十二要素 III. Config）：配置必须与代码分离；判据是这份代码能不能随时开源。
-- 角色分工是这套系统要演示的第一件事：一台库里同时存在"能写""只能读""只能看审计"三种人。
-- 第四个 gate_caller 不是人，是"敲阀门的门口账号"：只被授予 gov.read_guarded 的
-- EXECUTE，没有业务表权限。为什么要它，见 sql/010_audit.sql 第 6 节（只读事务与
-- "拒绝时留痕"互斥）。
--
-- 用法：psql -v qms_pw=... -v ro_pw=... -v aud_pw=... -v gate_pw=... -f sql/001_roles.sql
-- 缺任何一个变量都直接退出（exit 1），不许拿默认口令顶上去。

\set ON_ERROR_STOP on

\if :{?qms_pw}
\else
  \echo '缺少 qms_pw：用 -v qms_pw=<口令> 传入（脚本见 scripts/bootstrap.ps1）'
  \quit 1
\endif
\if :{?ro_pw}
\else
  \echo '缺少 ro_pw：用 -v ro_pw=<口令> 传入（脚本见 scripts/bootstrap.ps1）'
  \quit 1
\endif
\if :{?aud_pw}
\else
  \echo '缺少 aud_pw：用 -v aud_pw=<口令> 传入（脚本见 scripts/bootstrap.ps1）'
  \quit 1
\endif
\if :{?gate_pw}
\else
  \echo '缺少 gate_pw：用 -v gate_pw=<口令> 传入（脚本见 scripts/bootstrap.ps1）'
  \quit 1
\endif

-- \gexec：把 SELECT 出来的语句当 SQL 执行。用它而不是 DO 块，是因为 psql 的变量
-- 替换在 dollar-quoted 字符串里不生效——`DO $$ ... :'qms_pw' ... $$` 会把字面量
-- `:'qms_pw'` 原样交给服务器，建出来的口令就是那个字符串本身。
SELECT format('CREATE ROLE %I LOGIN PASSWORD %L', 'qms_app', :'qms_pw')
 WHERE NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'qms_app')
\gexec

SELECT format('CREATE ROLE %I LOGIN PASSWORD %L', 'ro_reader', :'ro_pw')
 WHERE NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'ro_reader')
\gexec

SELECT format('CREATE ROLE %I LOGIN PASSWORD %L', 'auditor', :'aud_pw')
 WHERE NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'auditor')
\gexec

SELECT format('CREATE ROLE %I LOGIN PASSWORD %L', 'gate_caller', :'gate_pw')
 WHERE NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'gate_caller')
\gexec

-- 只读那道闸单独加回 ro_reader（2026-12-12 复核）：DOC-85 的第 2 道闸是
-- ALTER ROLE ro_reader SET default_transaction_read_only = on，不是建角语句的一部分，
-- 新机器 bootstrap 完必须补这一句，否则「只读」只剩权限一道闸。
-- 这里不写死：它只对 ro_reader 成立，写进建角脚本会让「谁都能被复制成只读」变得不显眼。
-- 回滚：ALTER ROLE ro_reader RESET default_transaction_read_only;

COMMENT ON ROLE qms_app    IS '客户业务系统账号：只能 DML，不能改结构';
COMMENT ON ROLE ro_reader  IS '开给我们的只读账号：只能 SELECT';
COMMENT ON ROLE auditor    IS '审计员：只看 aud schema，看不见业务明细';
COMMENT ON ROLE gate_caller IS '门口账号：只被授予 gov.read_guarded 的 EXECUTE，用来演示"拒绝也留痕"';

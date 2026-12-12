# -*- coding: utf-8 -*-
"""mock-mes 的连接串：一律从代码外面来。

为什么要有这个文件（2026-12-12，B-4 的后续）：原来四处脚本各自把
`postgresql://<角色>:<口令>@localhost` 写成默认值，而这个仓是 **public**。
十二要素 III. Config 的原话是「Apps sometimes store config as constants in the code.
This is a violation of twelve-factor, which requires **strict separation of config from
code**.」，并给了判据：「A litmus test … is whether the codebase could be made open
source at any moment, without compromising any credentials.」——本仓就是开源的，
所以这不是风格问题。

取值顺序（每个角色各一条）：
  ① 环境变量（`FDE_CLIENT_QMS_DSN` / `FDE_CLIENT_RO_DSN` / `FDE_CLIENT_AUD_DSN` / `FDE_CLIENT_GATE_DSN`）
  ② 本机私密文件 `mock-mes/data/raw_secrets/dsn.json`（已 gitignore，见仓库根 .gitignore）
  ③ 不带口令的兜底 `postgresql://<角色>@localhost:5432/fde_client`——连不上就报错

失效条件（写在这里，免得下次当成 bug 查）：
  ① 换机器没带私密文件、也没设环境变量 → 连接报 `password authentication failed`。
     这是「配置没到位」，照 README「准备环境」一节补 `dsn.json` 即可，不是代码坏了。
     故意不静默降级成别的账号：漏配那天要立刻显形，而不是悄悄用超级用户跑通。
  ② 兜底那一条只对 localhost 成立。要把库开到别的机器之前，必须显式配置 env 或私密文件，
     并把 PostgreSQL 的 `listen_addresses` / `pg_hba.conf` 一起改。
  ③ 本文件只解决「代码里不写口令」，解决不了「旧口令进过公开历史」——那要库侧轮换。
"""
from __future__ import annotations

import json
import os
from pathlib import Path

ROOT = Path(__file__).resolve().parent
SECRET_FILE = ROOT / "data" / "raw_secrets" / "dsn.json"

# 角色 → (环境变量名, 数据库用户名, 私密文件里的键)
# gate 是"敲阀门的门口账号"：只被授予 gov.read_guarded 的 EXECUTE。它不是人，
# 存在的理由见 sql/010_audit.sql 第 6 节（只读事务与"拒绝时留痕"互斥）。
ROLES = {
    "qms": ("FDE_CLIENT_QMS_DSN", "qms_app", "qms"),
    "ro": ("FDE_CLIENT_RO_DSN", "ro_reader", "ro"),
    "aud": ("FDE_CLIENT_AUD_DSN", "auditor", "aud"),
    "gate": ("FDE_CLIENT_GATE_DSN", "gate_caller", "gate"),
}


def _from_secret(role: str) -> str:
    """读私密文件里的那一条；读不到/没写这个键就返回空串（不抛）。"""
    try:
        raw = SECRET_FILE.read_text(encoding="utf-8")
    except OSError:
        return ""
    try:
        data = json.loads(raw)
    except ValueError:
        # 文件存在但写坏了：静默返回空会让人以为是「没配」，所以打一行到 stderr。
        import sys
        print("[warn] %s 不是合法 JSON，按未配置处理" % SECRET_FILE, file=sys.stderr)
        return ""
    if not isinstance(data, dict):
        return ""
    val = data.get(ROLES[role][2])
    return val.strip() if isinstance(val, str) else ""


def dsn(role: str, host: str = "localhost", port: int = 5432,
        db: str = "fde_client") -> str:
    """按 ①env → ②私密文件 → ③无口令兜底 取一条连接串。

    `host`/`port`/`db` 只有兜底那一条会用到；前两种来源是完整 DSN，原样返回
    （它们由配置的人决定连哪里，代码不替它改写）。
    """
    if role not in ROLES:
        raise KeyError("未知角色 %r，只认 %s" % (role, sorted(ROLES)))
    env_name, user, _ = ROLES[role]
    return (os.environ.get(env_name)
            or _from_secret(role)
            or "postgresql://%s@%s:%d/%s" % (user, host, port, db))


def admin_dsn(host: str = "localhost", port: int = 5432,
              db: str = "fde_rag") -> str:
    """超级用户连接串，给「演示脚本自己要能建表/读审计」这种活。

    取值顺序：env `FDE_PG_SUPER_DSN`（完整串）→ env `FDE_PG_SUPER_PASSWORD`
    （只给口令，配默认 host/port/db）→ 私密文件里的 `super` 键（只给口令）
    → 无口令兜底。

    为什么要这一层（2026-12-12）：五个演示脚本原来把
    `postgresql://postgres:postgres@localhost:5432/fde_client` 写成默认值——
    那不只是"默认密码"，是把**超级用户**的口令写进 public 仓。而且它是第三步
    （换掉 postgres 口令）的硬依赖：不先收掉这些默认值，换口令那天这五个脚本
    会一起连不上。
    """
    full = (os.environ.get("FDE_PG_SUPER_DSN")
            or os.environ.get("FDE_CLIENT_GOV_DSN"))
    if full:
        return full
    try:
        raw = SECRET_FILE.read_text(encoding="utf-8")
        data = json.loads(raw)
        pw = data.get("super") if isinstance(data, dict) else None
    except (OSError, ValueError):
        pw = None
    if isinstance(pw, str) and pw.strip():
        return "postgresql://postgres:%s@%s:%d/%s" % (pw.strip(), host, port, db)
    return "postgresql://postgres@%s:%d/%s" % (host, port, db)


def passwords() -> dict:
    """`{角色: 口令}`，给建角脚本（bootstrap）用。

    口令从 DSN 里拆出来：只认 `scheme://user:pw@...` 这种带口令的写法，
    没有口令的条目直接缺席——调用方必须能处理「缺席」，不许猜默认值。
    """
    out = {}
    for role in ROLES:
        d = dsn(role)
        try:
            head, _ = d.split("@", 1)
        except ValueError:
            continue
        if "://" not in head:
            continue
        info = head.split("://", 1)[1]
        if ":" not in info:
            continue
        out[role] = info.split(":", 1)[1]
    return out

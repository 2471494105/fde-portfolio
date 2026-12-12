# -*- coding: utf-8 -*-
"""超级用户（postgres）连接串的唯一来源：一律从代码外面来。

为什么要有这个文件（2026-12-12，C 批的第三步）：
本仓是 **public**，而 48 个脚本把 `postgresql://postgres:<口令>@localhost:5432/<db>`
（口令段就是安装时那个默认值）写成了默认值——那不是「默认密码」，是把超级用户的口令
提交进了公开历史。
依据（Twelve-Factor App, III. Config）：「Apps sometimes store config as constants in
the code. This is a violation of twelve-factor, which requires **strict separation of
config from code**.」+「A litmus test … is whether the codebase could be made open
source at any moment, without compromising any credentials.」

它还是「换口令」这件事的硬前置：只要还有一处写死口令，改口令那天那处就会连不上。

取值顺序（每个库各一条）：
  ① env `FDE_PG_SUPER_DSN`（完整 DSN，连别的机器时用这个）
  ② env `FDE_PG_SUPER_PASSWORD`（只给口令）
  ③ 本机私密文件 `data/raw_secrets/pg_super.txt`（一行：整条 DSN，或只有口令）
  ④ 不带口令的兜底 `postgresql://postgres@<host>:<port>/<db>`——连不上就报错

失效条件（写在这里，免得下次当成 bug 查）：
  ① 换机器没带私密文件、也没设 env → `password authentication failed`。这是「配置没到位」，
     照 README「准备环境」补 `data/raw_secrets/pg_super.txt` 即可，不是代码坏了。
     故意不静默降级成 trust 或别的账号：漏配那天要立刻显形。
  ② 兜底那条只对 localhost / 信任认证成立。要把库开到别的机器之前，必须显式配置 env 或私密文件，
     并把 `listen_addresses` / `pg_hba.conf` 一起改。
  ③ 本文件只解决「代码里不写口令」，解决不了「旧口令进过公开历史」——那要靠库侧轮换。

为什么不做成 `app/ds/conn.py`：这 48 个脚本里有一半不 import `app` 包（它们只算数、只打印），
让它们为了拿一个字符串去 import 一个包，会把依赖面撑大。放在仓库根、零依赖，谁都能引。
"""
from __future__ import annotations

import os
from pathlib import Path

SECRET_FILE = Path(__file__).resolve().parent / "data" / "raw_secrets" / "pg_super.txt"


def _secret() -> str:
    """私密文件里那一行；读不到返回空串（不抛）。"""
    try:
        raw = SECRET_FILE.read_text(encoding="utf-8").strip()
    except OSError:
        return ""
    return raw


def admin(db: str, host: str = "localhost", port: int = 5432) -> str:
    """超级用户连接串。`db` 必填——故意不给默认库名：写错库是这类脚本最常见的错。"""
    full = os.environ.get("FDE_PG_SUPER_DSN")
    if full:
        return full
    secret = _secret()
    if secret.startswith("postgresql://") or secret.startswith("postgres://"):
        return secret
    pw = os.environ.get("FDE_PG_SUPER_PASSWORD") or secret
    if pw:
        return "postgresql://postgres:%s@%s:%d/%s" % (pw, host, port, db)
    return "postgresql://postgres@%s:%d/%s" % (host, port, db)

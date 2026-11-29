"""身份适配层验收：三种模式都要能证伪，不是「有个 get_current_user 就算做完」。

  A1 结构：五个 `/api/*` 路由都挂着鉴权依赖（写了不挂 → 页面上一模一样，必须结构断言）
  A2 gateway：不带身份头 → 401（fail-closed，忘了配等于拒绝而不是放行）
  A3 gateway：有用户没角色 → 403；角色不在白名单 → 403
  A3b 头值只能 ASCII：角色码必须是 planner/quality/duty（踩过 httpx 拒发中文头）
  A3c 缺 pyjwt 时 gateway/off 照常可用，只有 oidc 报 500 并说清装什么
  A4 gateway：产线计划员发起诊断 → 403（只读角色不许写）；看轨迹 → 200
  A5 oidc：合法 token → 200；改一个字节（签名不符）→ 401
  A6 oidc：过期 → 401；aud 不对 → 401；iss 不对 → 401
  A7 oidc：token 合法但角色没权限 → 403（验签过 ≠ 有权限，两件事）
  A8 off：无头 → 200，且 whoami 显示 mode=off（演示配置可见，不是偷偷关掉）
  A9 反证：故意把 route 的依赖摘掉一个，A1 必须变红（用内省模拟，不改源码）

跑法（不需要起 8020，用 TestClient 直接进进程）：
  python -X utf8 scripts\\verify_auth.py
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import jwt  # noqa: E402
from cryptography.hazmat.primitives.asymmetric import rsa  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from app import auth  # noqa: E402
from app.web.server import app  # noqa: E402

API_PATHS = {"/api/whoami", "/api/diagnose", "/api/diagnose/stream",
             "/api/runs", "/api/runs/{run_id}"}

_fail: list[str] = []


def chk(name: str, ok: bool, detail: str = "") -> None:
    print(f"  [{'ok' if ok else '!!'}] {name}" + (f"  {detail}" if detail else ""))
    if not ok:
        _fail.append(name)


def setmode(m: str) -> None:
    os.environ["FDE_AUTH"] = m


def make_key():
    priv = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    jwk = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(priv.public_key()))
    jwk.update({"kid": "test-k1", "alg": "RS256", "use": "sig"})
    return priv, {"keys": [jwk]}


def tok(priv, **claims) -> str:
    base = {"sub": "zhang.san", "role": "质量", "tenant": "cx-101",
            "exp": int(time.time()) + 300}
    base.update(claims)
    if base.get("exp") is None:
        base.pop("exp")
    return jwt.encode(base, priv, algorithm="RS256", headers={"kid": "test-k1"})


def routes_with_auth() -> tuple[set[str], set[str]]:
    """返回（挂了鉴权的路径, 存在的 API 路径）——两份都用来做断言，不只查一份。"""
    guarded, present = set(), set()
    for r in app.router.routes:
        path = getattr(r, "path", "")
        if path not in API_PATHS:
            continue
        present.add(path)
        deps = getattr(getattr(r, "dependant", None), "dependencies", []) or []
        if any(getattr(d.call, "is_auth_dependency", False) for d in deps):
            guarded.add(path)
    return guarded, present


def main() -> int:
    print("[身份适配层验收]")
    client = TestClient(app)

    # ---- A1 结构
    guarded, present = routes_with_auth()
    chk("A1 五个 /api/* 路由都挂了鉴权依赖",
        present == API_PATHS and guarded == API_PATHS,
        f"存在 {len(present)}/{len(API_PATHS)}，挂了 {len(guarded)}；缺口 {sorted(API_PATHS - guarded)}")

    # ---- A9 反证：把一条路由的依赖摘掉，A1 的判据必须能红
    victim = next(r for r in app.router.routes if getattr(r, "path", "") == "/api/runs")
    saved = victim.dependant.dependencies
    victim.dependant.dependencies = [d for d in saved
                                     if not getattr(d.call, "is_auth_dependency", False)]
    try:
        g2, p2 = routes_with_auth()
        chk("A9 反证：摘掉 /api/runs 的依赖后结构断言会红", g2 != API_PATHS,
            f"挂了 {sorted(g2)}")
    finally:
        victim.dependant.dependencies = saved

    # ---- A2 gateway 无身份
    setmode("gateway")
    r = client.get("/api/runs")
    chk("A2 gateway 无身份头 → 401", r.status_code == 401, f"HTTP {r.status_code} {r.text[:60]}")

    # ---- A3 有用户没角色 / 角色不在白名单
    r = client.get("/api/runs", headers={"X-FDE-User": "zhang.san"})
    chk("A3 gateway 有用户没角色 → 403", r.status_code == 403, f"HTTP {r.status_code}")
    r = client.get("/api/runs", headers={"X-FDE-User": "zhang.san", "X-FDE-Role": "buyer"})
    chk("A3 gateway 角色码不在白名单 → 403", r.status_code == 403, f"HTTP {r.status_code}")

    # ---- A3b 头只能 ASCII：中文角色名必须走 code，这条是踩出来的（httpx 直接拒发）
    ascii_only = all(k.isascii() and v for k, v in auth.ROLE_CODES.items())
    chk("A3b 线上的角色码全是 ASCII，且覆盖全部三个角色",
        ascii_only and set(auth.ROLE_CODES.values()) == set(auth.ROLES),
        f"codes={auth.ROLE_CODES}")

    # ---- A3c 缺 pyjwt 时（客户机上没装这一步很常见）gateway/off 不许被拖死，只有 oidc 报 500
    saved_jwt = auth.jwt
    auth.jwt = None
    try:
        r = client.get("/api/whoami", headers={"X-FDE-User": "zhang.san", "X-FDE-Role": "quality"})
        chk("A3c 没装 pyjwt 时 gateway 照常工作", r.status_code == 200, f"HTTP {r.status_code}")
        setmode("off")
        r = client.get("/api/runs")
        chk("A3c 没装 pyjwt 时 off 照常工作", r.status_code == 200, f"HTTP {r.status_code}")
        setmode("oidc")
        r = client.get("/api/runs", headers={"Authorization": "Bearer x"})
        chk("A3c oidc 缺库给 500，且提示装什么",
            r.status_code == 500 and "pyjwt" in r.text,
            f"HTTP {r.status_code} {r.text[:80]}")
        setmode("gateway")
    finally:
        auth.jwt = saved_jwt

    # ---- A4 只读角色不许写、可以看
    r = client.post("/api/diagnose", json={"msg": "x"},
                    headers={"X-FDE-User": "plan.li", "X-FDE-Role": "planner"})
    chk("A4 产线计划员发起诊断 → 403（只读角色不许写）", r.status_code == 403, f"HTTP {r.status_code}")
    r = client.get("/api/runs", headers={"X-FDE-User": "plan.li", "X-FDE-Role": "planner"})
    chk("A4 产线计划员看轨迹 → 200", r.status_code == 200, f"HTTP {r.status_code}")
    r = client.get("/api/whoami", headers={"X-FDE-User": "plan.li", "X-FDE-Role": "planner",
                                           "X-FDE-Tenant": "cx-101"})
    body = r.json() if r.status_code == 200 else {}
    chk("A4 whoami 把 code 映射回中文角色，并回显 tenant/mode",
        r.status_code == 200 and body.get("user") == "plan.li"
        and body.get("role") == "产线计划员" and body.get("tenant") == "cx-101"
        and body.get("mode") == "gateway",
        json.dumps(body, ensure_ascii=False)[:120])

    # ---- A5~A7 oidc：真签名
    priv, jwks = make_key()
    tmp = Path(tempfile.mkdtemp(prefix="fde_jwks_")) / "jwks.json"
    tmp.write_text(json.dumps(jwks), encoding="utf-8")
    os.environ["FDE_JWKS_FILE"] = str(tmp)
    os.environ["FDE_JWT_ISS"] = "https://idp.example.com"
    os.environ["FDE_JWT_AUD"] = "fde-diagnosis"
    auth.reset_cache()
    setmode("oidc")

    good = tok(priv, iss="https://idp.example.com", aud="fde-diagnosis")
    r = client.get("/api/runs", headers={"Authorization": f"Bearer {good}"})
    chk("A5 oidc 合法 token → 200", r.status_code == 200, f"HTTP {r.status_code} {r.text[:60]}")

    bad = good[:-4] + ("AAAA" if not good.endswith("AAAA") else "BBBB")
    r = client.get("/api/runs", headers={"Authorization": f"Bearer {bad}"})
    chk("A5 oidc 改一位签名 → 401", r.status_code == 401, f"HTTP {r.status_code} {r.text[:60]}")

    r = client.get("/api/runs", headers={"Authorization": "Bearer " + tok(
        priv, iss="https://idp.example.com", aud="fde-diagnosis", exp=int(time.time()) - 60)})
    chk("A6 oidc 过期 → 401", r.status_code == 401, f"HTTP {r.status_code} {r.text[:60]}")

    r = client.get("/api/runs", headers={"Authorization": "Bearer " + tok(
        priv, iss="https://idp.example.com", aud="另一个服务")})
    chk("A6 oidc aud 不对 → 401", r.status_code == 401, f"HTTP {r.status_code} {r.text[:60]}")

    r = client.get("/api/runs", headers={"Authorization": "Bearer " + tok(
        priv, iss="https://evil.example.com", aud="fde-diagnosis")})
    chk("A6 oidc iss 不对 → 401", r.status_code == 401, f"HTTP {r.status_code} {r.text[:60]}")

    r = client.post("/api/diagnose", json={"msg": "x"},
                    headers={"Authorization": "Bearer " + tok(
                        priv, iss="https://idp.example.com", aud="fde-diagnosis",
                        role="产线计划员")})
    chk("A7 token 合法但角色没权限 → 403", r.status_code == 403, f"HTTP {r.status_code}")

    r = client.get("/api/whoami", headers={"Authorization": "Bearer " + good})
    body = r.json() if r.status_code == 200 else {}
    chk("A7 whoami 从 claims 取到 sub/role/tenant",
        body.get("source") == "oidc" and body.get("user") == "zhang.san"
        and body.get("role") == "质量" and body.get("tenant") == "cx-101"
        and body.get("mode") == "oidc",
        json.dumps(body, ensure_ascii=False)[:120])

    # ---- A8 off：演示配置必须显式且可见
    setmode("off")
    r = client.get("/api/runs")
    chk("A8 off 模式无头 → 200", r.status_code == 200, f"HTTP {r.status_code}")
    body = client.get("/api/whoami").json()
    chk("A8 whoami 显示 mode=off、source=off（不偷偷关）",
        body.get("mode") == "off" and body.get("source") == "off",
        json.dumps(body, ensure_ascii=False)[:120])

    # 首页在三种模式下都不拦：拦了只会让人看不到 401 的原因
    for m in ("gateway", "oidc", "off"):
        setmode(m)
        code = client.get("/").status_code
        chk(f"A8 首页 / 不拦（{m}）", code == 200, f"HTTP {code}")

    print()
    print("[ALL OK] 身份适配三层全过" if not _fail else f"[FAIL] 没过 {len(_fail)} 项：{_fail}")
    return 0 if not _fail else 1


if __name__ == "__main__":
    raise SystemExit(main())

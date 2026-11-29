"""身份适配层：接口先问「谁在调」，再问「他能不能调这个」。

三种模式，都站在现成的库上，没有一行是自己造的鉴权：

  1. oidc    —— `Authorization: Bearer <JWT>`，按**客户 IdP 的 JWKS** 验签，再校
                iss / aud / exp。验签用 PyJWT 的 `PyJWKClient`（官方推荐用法），
                公钥从客户 IdP 取，我们**不发 token**，只验。
                FDE_JWKS_URL（Nginx/内网可达的 IdP）或 FDE_JWKS_FILE（离线/自测），
                FDE_JWT_ISS / FDE_JWT_AUD / FDE_JWT_ALG（默认 RS256）。
  2. gateway —— 信任客户网关注入的 `X-FDE-User` / `X-FDE-Role`（前提：网关会**剥离**
                客户端伪造的同名头，这一条要在客户现场确认，不是我们假设的）。
                取头用 FastAPI 自带的 `APIKeyHeader`。
  3. off     —— 只给本地演示与单测。必须显式设 `FDE_AUTH=off` 才生效。

默认是 **gateway**，即 fail-closed：没有身份头就 401，角色不在白名单就 403。
默认值选这个而不是 `off`，是为了让「忘了配」表现为拒绝，而不是表现为放行。

角色不另造第四套：直接对齐 `gov_issue_catalog.owner` 那三个值
（产线计划员 / 质量 / 值班），映射关系只写在本文件一处。

明确边界（写在这里，免得被当成安全能力）：
  - 我们做的是**适配层**，不是身份系统。登录、MFA、发 token、吊销都是客户 IdP 的事。
  - tenant 从身份里取、往下传给查询做行级过滤——客户框架管不到这层，这是我们的活。
    现在库里还没有带 tenant 的表，所以这一步只透传、不落地，别在答辩时说成已隔离。
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable

try:
    import jwt  # PyJWT：只有 oidc 模式要用（验签 + JWKS），gateway/off 不需要
except ImportError:  # 没装也不是不能用：演示走 off，联调走 gateway
    jwt = None

from fastapi import Depends, HTTPException, status
from fastapi.security import APIKeyHeader, HTTPBearer

# 与 gov_issue_catalog.owner 对齐；改这里之前先看那张表的 owner 三个值
ROLES: tuple[str, ...] = ("产线计划员", "质量", "值班")

# HTTP 头的值只能是 ASCII（RFC 7230；httpx 直接拒绝非 ASCII，代理也会转义坏掉）。
# 所以线上一律走英文码，进到服务里再映射回中文角色名——**不能把头里的中文当身份**。
ROLE_CODES: dict[str, str] = {"planner": "产线计划员", "quality": "质量", "duty": "值班"}

# 谁能看轨迹 / 谁能发起一轮诊断（诊断里会建工单，属写操作）
READ_ROLES: tuple[str, ...] = ROLES
RUN_ROLES: tuple[str, ...] = ("质量", "值班")

MODES: tuple[str, ...] = ("oidc", "gateway", "off")


def mode() -> str:
    """每次现读，不缓存：测试要在同一个进程里切换三种模式。"""
    return (os.environ.get("FDE_AUTH") or "gateway").strip().lower()


def _env(name: str, default: str = "") -> str:
    return (os.environ.get(name) or default).strip()


@dataclass(frozen=True)
class Identity:
    user: str
    role: str
    tenant: str
    source: str  # oidc / gateway / off

    def as_dict(self) -> dict:
        return {"user": self.user, "role": self.role, "tenant": self.tenant,
                "source": self.source, "mode": mode()}


_bearer = HTTPBearer(auto_error=False, description="客户 IdP 签发的 JWT（oidc 模式）")
_user_h = APIKeyHeader(name="X-FDE-User", auto_error=False,
                       description="客户网关注入的用户标识（gateway 模式）")
_role_h = APIKeyHeader(name="X-FDE-Role", auto_error=False,
                       description="客户网关注入的角色（gateway 模式）")
_tenant_h = APIKeyHeader(name="X-FDE-Tenant", auto_error=False,
                         description="客户网关注入的租户（gateway 模式）")

# ---- JWKS：验签用的公钥集合，按 kid 取；缓存后同一个进程只取一次
_jwks_cache: dict | None = None
_jwk_client = None


def reset_cache() -> None:
    """测试用：换一份 JWKS 文件后清缓存。"""
    global _jwks_cache, _jwk_client
    _jwks_cache = None
    _jwk_client = None


def _load_jwks(token: str) -> object:
    global _jwks_cache, _jwk_client
    _jwt_lib()
    file = _env("FDE_JWKS_FILE")
    url = _env("FDE_JWKS_URL")
    if file:
        if _jwks_cache is None:
            _jwks_cache = json.loads(Path(file).read_text(encoding="utf-8"))
        kid = jwt.get_unverified_header(token).get("kid")
        for k in _jwks_cache.get("keys", []):
            if k.get("kid") == kid:
                return jwt.PyJWK(k)
        raise jwt.InvalidKeyError(f"JWKS 里没有 kid={kid}")
    if url:
        if _jwk_client is None:
            _jwk_client = jwt.PyJWKClient(url, cache_keys=True)
        return _jwk_client.get_signing_key_from_jwt(token)
    raise RuntimeError("oidc 模式需要 FDE_JWKS_URL 或 FDE_JWKS_FILE")


def _jwt_lib():
    """oidc 模式才需要 PyJWT。缺库时报一条能照着做的 500，而不是整个模块 import 就崩
    （gateway / off 的现场不该被一个只给 oidc 用的依赖拖死）。"""
    if jwt is None:
        raise HTTPException(status.HTTP_500_INTERNAL_SERVER_ERROR,
                            "oidc 模式需要 pyjwt[crypto]：pip install 'pyjwt[crypto]'，"
                            "或本机改用 FDE_AUTH=gateway / off")
    return jwt


def _decode(token: str) -> dict:
    alg = _env("FDE_JWT_ALG", "RS256")
    key = _load_jwks(token)
    kwargs: dict = {"algorithms": [alg], "options": {"require": ["exp", "sub"]}}
    iss, aud = _env("FDE_JWT_ISS"), _env("FDE_JWT_AUD")
    if iss:
        kwargs["issuer"] = iss
    if aud:
        kwargs["audience"] = aud
    return jwt.decode(token, key.key, **kwargs)  # exp/签名/iss/aud 都在这一个调用里校


def _claims_role(claims: dict) -> str:
    # 客户 IdP 有的把角色放 role，有的放 roles（数组）。取第一个，别猜优先级之外的语义
    r = claims.get("role") or (claims.get("roles") or [""])[0]
    return _norm_role(str(r or ""))


def _norm_role(raw: str) -> str:
    """把线上传的英文码（planner/quality/duty）换成中文角色名。

    已经是中文（JWT claims 里就是这么放的，JSON 是 UTF-8，没有头的限制）就原样返回；
    其它值原样返回，交给 `require` 去 403，不在这里猜成某个角色。
    """
    s = (raw or "").strip()
    return ROLE_CODES.get(s.lower(), s)


def current_identity(
    bearer=Depends(_bearer),
    user=Depends(_user_h),
    role=Depends(_role_h),
    tenant=Depends(_tenant_h),
) -> Identity:
    m = mode()
    if m == "off":
        return Identity("anonymous", "值班", "", "off")
    if m == "oidc":
        _jwt_lib()  # 缺库时当场 500；不能等到下面 except 子句里去摸 jwt 的属性
        if bearer is None or not bearer.credentials:
            raise HTTPException(status.HTTP_401_UNAUTHORIZED, "缺少 Bearer token",
                                headers={"WWW-Authenticate": "Bearer"})
        try:
            claims = _decode(bearer.credentials)
        except jwt.ExpiredSignatureError:
            raise HTTPException(status.HTTP_401_UNAUTHORIZED, "token 已过期")
        except jwt.InvalidAudienceError:
            raise HTTPException(status.HTTP_401_UNAUTHORIZED, "token 的 aud 不是本服务")
        except jwt.InvalidIssuerError:
            raise HTTPException(status.HTTP_401_UNAUTHORIZED, "token 的 iss 不是约定的 IdP")
        except jwt.PyJWTError as e:  # 签名错、kid 不认、格式错都落这里
            raise HTTPException(status.HTTP_401_UNAUTHORIZED, f"token 验不过：{type(e).__name__}")
        return Identity(str(claims.get("sub") or ""), _claims_role(claims),
                        str(claims.get("tenant") or ""), "oidc")
    # gateway
    u = (user or "").strip()
    if not u:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED,
                            "缺少身份头：应由客户网关注入 X-FDE-User")
    return Identity(u, _norm_role(role or ""), (tenant or "").strip(), "gateway")


def require(*allowed: str):
    """路由上挂 `Depends(require(...))`。返回的是依赖函数，不是装饰器。"""
    allowed_t = tuple(allowed)

    def _dep(ident: Identity = Depends(current_identity)) -> Identity:
        if not ident.role:
            raise HTTPException(status.HTTP_403_FORBIDDEN,
                                "身份里没有角色：网关没注入角色，或 token 没带 role")
        if ident.role not in ROLES:
            raise HTTPException(status.HTTP_403_FORBIDDEN,
                                f"角色「{ident.role}」不在本服务的白名单 {list(ROLES)}")
        if ident.role not in allowed_t:
            raise HTTPException(status.HTTP_403_FORBIDDEN,
                                f"角色「{ident.role}」没有这个操作的权限（需要 {list(allowed_t)}）")
        return ident

    # 打个记号：验收脚本靠它判断「路由上到底挂没挂鉴权」
    # —— 没有这层检查，「写了不挂」这种回归和「挂上了」在页面上一模一样
    _dep.is_auth_dependency = True
    return _dep


def describe() -> dict:
    """启动/自检时用：当前模式 + 它依赖什么配置，一眼看出会不会 401。"""
    m = mode()
    need = {"oidc": ["FDE_JWKS_URL 或 FDE_JWKS_FILE"], "gateway": [], "off": []}[m]
    return {"mode": m, "default_roles": list(ROLES), "run_roles": list(RUN_ROLES),
            "need_config": [n for n in need if not _env(n.split(" ")[0])] if m == "oidc" else []}

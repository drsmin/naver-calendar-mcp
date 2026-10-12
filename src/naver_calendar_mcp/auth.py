"""셀프호스팅용 내장 OAuth 2.1 인가 서버 (단일 사용자).

Claude 커스텀 커넥터처럼 OAuth를 요구하는 MCP 클라이언트를 위해 만든 최소 구현이다.

- 동적 클라이언트 등록(DCR), PKCE(S256)는 MCP SDK의 핸들러가 처리한다.
- 사용자 확인은 '관리자 비밀번호'(NCM_ADMIN_PASSWORD) 한 개로 한다.
- 액세스 토큰은 짧게(기본 1시간), 리프레시 토큰은 길게(기본 180일, 사용할 때마다 연장) 둔다.
  클라이언트가 리프레시 토큰으로 자동 갱신하므로 사용자가 주기적으로 다시 로그인할 필요가 없다.
- 상태는 JSON 파일(NCM_STATE_DIR/oauth.json)에 저장되어 컨테이너를 재시작해도 연결이 유지된다.
  토큰 원문은 저장하지 않고 SHA-256 해시만 저장한다.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import html
import json
import logging
import os
import secrets
import time
from collections import deque
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from mcp.server.auth.provider import (
    AccessToken,
    AuthorizationCode,
    AuthorizationParams,
    AuthorizeError,
    RefreshToken,
    RegistrationError,
    TokenError,
    construct_redirect_uri,
)
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken
from starlette.requests import Request
from starlette.responses import HTMLResponse, RedirectResponse, Response

logger = logging.getLogger(__name__)

PENDING_TTL = 600  # 로그인 화면 유효 시간(초)
CODE_TTL = 300  # 인가 코드 유효 시간(초)
REFRESH_GRACE = 120  # 회전된 이전 리프레시 토큰을 잠시 더 허용(응답 유실 대비)
MAX_FAILURES = 10  # IP별, FAILURE_WINDOW 동안
FAILURE_WINDOW = 900
MAX_PENDING = 50
MAX_CLIENTS = 50
MAX_LOGIN_BODY = 4096
LOGIN_PATH = "/oauth/login"
# 기본은 Claude의 콜백만 허용. NCM_ALLOWED_REDIRECT_PREFIXES로 변경 ('*' = 모두 허용)
DEFAULT_REDIRECT_PREFIXES = ("https://claude.ai/", "https://claude.com/")


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


@dataclass
class _Pending:
    client_id: str
    client_name: str
    params: AuthorizationParams
    created: float


class JsonStateStore:
    """아주 작은 JSON 파일 저장소 (원자적 교체 저장, 0600 권한)."""

    def __init__(self, path: Path | None):
        self.path = path
        self.data: dict[str, dict[str, Any]] = {"clients": {}, "refresh": {}, "access": {}}
        if path and path.exists():
            try:
                loaded = json.loads(path.read_text("utf-8"))
                for key in self.data:
                    self.data[key] = dict(loaded.get(key, {}))
            except Exception:
                logger.exception("OAuth 상태 파일을 읽지 못했습니다: %s (새로 시작합니다)", path)

    def save(self) -> None:
        if not self.path:
            return
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        payload = json.dumps(self.data, ensure_ascii=False, indent=1).encode("utf-8")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            os.write(fd, payload)
            os.fsync(fd)
        finally:
            os.close(fd)
        tmp.replace(self.path)


def _origin_and_path(url: str) -> tuple[str, str, str]:
    parts = urlsplit(url)
    host = (parts.hostname or "").lower()
    port = parts.port or (443 if parts.scheme == "https" else 80)
    return parts.scheme.lower(), f"{host}:{port}", parts.path or "/"


def redirect_allowed(uri: str, allowed: tuple[str, ...]) -> bool:
    """scheme·host·port는 정확히, 경로는 접두사로 비교한다. '*'는 모두 허용."""
    if "*" in allowed:
        return True
    scheme, hostport, path = _origin_and_path(uri)
    for entry in allowed:
        a_scheme, a_hostport, a_path = _origin_and_path(entry)
        if (scheme, hostport) == (a_scheme, a_hostport) and path.startswith(a_path):
            return True
    return False


class SingleUserOAuthProvider:
    """mcp.server.auth.provider.OAuthAuthorizationServerProvider 구현."""

    def __init__(
        self,
        *,
        issuer_url: str,
        resource_url: str,
        admin_password: str,
        state_path: Path | None,
        access_token_ttl: int = 3600,
        refresh_token_ttl_days: int = 180,
        allowed_redirect_prefixes: tuple[str, ...] = DEFAULT_REDIRECT_PREFIXES,
        scope: str = "calendar",
    ):
        if not admin_password or len(admin_password) < 8:
            raise ValueError("NCM_ADMIN_PASSWORD는 8자 이상이어야 합니다.")
        self.issuer_url = issuer_url.rstrip("/")
        self.resource_url = resource_url
        self._password = admin_password
        self.access_token_ttl = access_token_ttl
        self.refresh_ttl = refresh_token_ttl_days * 86400
        self.allowed_redirect_prefixes = allowed_redirect_prefixes
        self.scope = scope
        self.store = JsonStateStore(state_path)
        self._pending: dict[str, _Pending] = {}
        self._codes: dict[str, AuthorizationCode] = {}
        self._failures: dict[str, deque[float]] = {}
        self._lock = asyncio.Lock()
        self._purge()

    # -- 저장소 도우미 -------------------------------------------------------

    def _purge(self) -> None:
        now = time.time()
        for bucket in ("refresh", "access"):
            expired = [k for k, v in self.store.data[bucket].items() if v.get("expires_at") and v["expires_at"] < now]
            for key in expired:
                del self.store.data[bucket][key]
        for key in [k for k, p in self._pending.items() if now - p.created > PENDING_TTL]:
            del self._pending[key]
        for key in [k for k, c in self._codes.items() if c.expires_at < now]:
            del self._codes[key]

    def _save(self) -> None:
        try:
            self.store.save()
        except OSError:
            logger.exception("OAuth 상태 저장 실패 (%s) - 디스크 공간과 권한을 확인하세요", self.store.path)
            raise

    def _revoke_family(self, family: str) -> None:
        for bucket in ("refresh", "access"):
            for key in [k for k, v in self.store.data[bucket].items() if v.get("family") == family]:
                del self.store.data[bucket][key]

    # -- 클라이언트 ----------------------------------------------------------

    async def get_client(self, client_id: str) -> OAuthClientInformationFull | None:
        raw = self.store.data["clients"].get(client_id)
        return OAuthClientInformationFull.model_validate(raw) if raw else None

    def _check_redirects(self, uris: list[Any]) -> str | None:
        for uri in uris:
            if not redirect_allowed(str(uri), self.allowed_redirect_prefixes):
                return str(uri)
        return None

    async def register_client(self, client_info: OAuthClientInformationFull) -> None:
        bad = self._check_redirects(list(client_info.redirect_uris or []))
        if bad:
            raise RegistrationError(
                "invalid_redirect_uri",
                f"허용되지 않은 redirect_uri입니다: {bad} (NCM_ALLOWED_REDIRECT_PREFIXES로 허용 목록을 바꿀 수 있습니다)",
            )
        async with self._lock:
            clients = self.store.data["clients"]
            if len(clients) >= MAX_CLIENTS:
                # 토큰이 하나도 남지 않은 가장 오래된 클라이언트부터 정리
                live = {v["client_id"] for v in self.store.data["refresh"].values()}
                stale = sorted(
                    (c.get("client_id_issued_at") or 0, cid) for cid, c in clients.items() if cid not in live
                )
                if not stale:
                    raise RegistrationError("invalid_client_metadata", "등록된 클라이언트가 너무 많습니다.")
                for _, cid in stale[: len(clients) - MAX_CLIENTS + 1]:
                    del clients[cid]
            clients[client_info.client_id] = client_info.model_dump(mode="json")
            self._save()
        logger.info("OAuth 클라이언트 등록: %s (%s)", client_info.client_name, client_info.client_id)

    # -- 인가 ---------------------------------------------------------------

    async def authorize(self, client: OAuthClientInformationFull, params: AuthorizationParams) -> str:
        self._purge()
        if self._check_redirects([params.redirect_uri]):
            raise AuthorizeError("unauthorized_client", "허용되지 않은 redirect_uri입니다.")
        if params.resource and params.resource.rstrip("/") != self.resource_url.rstrip("/"):
            raise AuthorizeError("invalid_target", f"이 서버의 리소스는 {self.resource_url} 입니다.")
        while len(self._pending) >= MAX_PENDING:  # 가장 오래된 요청을 밀어낸다
            oldest = min(self._pending, key=lambda k: self._pending[k].created)
            del self._pending[oldest]
        txn = secrets.token_urlsafe(24)
        self._pending[txn] = _Pending(
            client_id=client.client_id or "",
            client_name=client.client_name or "MCP client",
            params=params,
            created=time.time(),
        )
        return f"{self.issuer_url}{LOGIN_PATH}?txn={txn}"

    def _locked(self, key: str) -> bool:
        now = time.time()
        for bucket_key in list(self._failures):
            bucket = self._failures[bucket_key]
            while bucket and now - bucket[0] > FAILURE_WINDOW:
                bucket.popleft()
            if not bucket:
                del self._failures[bucket_key]
        return len(self._failures.get(key, ())) >= MAX_FAILURES

    async def login_page(self, request: Request) -> Response:
        txn = request.query_params.get("txn", "")
        pending = self._pending.get(txn)
        if not pending:
            return _page("로그인 요청이 만료되었습니다", "<p>MCP 클라이언트에서 연결을 다시 시도하세요.</p>", 400)
        return _login_form(txn, pending)

    async def login_submit(self, request: Request) -> Response:
        if int(request.headers.get("content-length") or 0) > MAX_LOGIN_BODY:
            return _page("요청이 너무 큽니다", "", 413)
        form = await request.form()
        txn = str(form.get("txn", ""))
        password = str(form.get("password", ""))
        self._purge()
        pending = self._pending.get(txn)
        if not pending:
            return _page("로그인 요청이 만료되었습니다", "<p>MCP 클라이언트에서 연결을 다시 시도하세요.</p>", 400)
        client_key = request.client.host if request.client else "unknown"
        if self._locked(client_key):
            return _page("잠시 후 다시 시도하세요", "<p>로그인 실패가 많아 15분간 잠겼습니다.</p>", 429)
        if not hmac.compare_digest(password.encode(), self._password.encode()):
            self._failures.setdefault(client_key, deque()).append(time.time())
            await asyncio.sleep(1.0)
            logger.warning("OAuth 로그인 실패 (client=%s, ip=%s)", pending.client_name, client_key)
            return _login_form(txn, pending, error="비밀번호가 올바르지 않습니다.", status=401)

        del self._pending[txn]
        params = pending.params
        code = secrets.token_urlsafe(32)
        self._codes[code] = AuthorizationCode(
            code=code,
            scopes=params.scopes or [self.scope],
            expires_at=time.time() + CODE_TTL,
            client_id=pending.client_id,
            code_challenge=params.code_challenge,
            redirect_uri=params.redirect_uri,
            redirect_uri_provided_explicitly=params.redirect_uri_provided_explicitly,
            resource=params.resource or self.resource_url,
            subject="owner",
        )
        logger.info("OAuth 로그인 성공 (client=%s)", pending.client_name)
        target = construct_redirect_uri(str(params.redirect_uri), code=code, state=params.state, iss=self.issuer_url)
        return RedirectResponse(target, status_code=302)

    async def load_authorization_code(
        self, client: OAuthClientInformationFull, authorization_code: str
    ) -> AuthorizationCode | None:
        code = self._codes.get(authorization_code)
        if code is None or code.client_id != client.client_id or code.expires_at < time.time():
            return None
        return code

    # -- 토큰 ---------------------------------------------------------------

    def _issue(self, client_id: str, scopes: list[str], resource: str | None, family: str) -> OAuthToken:
        now = int(time.time())
        access = secrets.token_urlsafe(32)
        refresh = secrets.token_urlsafe(48)
        base = {"client_id": client_id, "scopes": scopes, "resource": resource, "family": family}
        self.store.data["access"][_hash(access)] = {**base, "expires_at": now + self.access_token_ttl}
        self.store.data["refresh"][_hash(refresh)] = {**base, "expires_at": now + self.refresh_ttl}
        return OAuthToken(
            access_token=access,
            expires_in=self.access_token_ttl,
            refresh_token=refresh,
            scope=" ".join(scopes) if scopes else None,
        )

    async def exchange_authorization_code(
        self, client: OAuthClientInformationFull, authorization_code: AuthorizationCode
    ) -> OAuthToken:
        async with self._lock:
            if self._codes.pop(authorization_code.code, None) is None:
                raise TokenError("invalid_grant", "인가 코드가 이미 사용되었거나 만료되었습니다.")
            token = self._issue(
                client.client_id or "",
                authorization_code.scopes,
                authorization_code.resource,
                family=secrets.token_hex(8),
            )
            self._save()
            return token

    async def load_refresh_token(self, client: OAuthClientInformationFull, refresh_token: str) -> RefreshToken | None:
        record = self.store.data["refresh"].get(_hash(refresh_token))
        if not record or record["client_id"] != client.client_id:
            return None
        if record.get("expires_at") and record["expires_at"] < time.time():
            return None
        return RefreshToken(
            token=refresh_token,
            client_id=record["client_id"],
            scopes=record.get("scopes") or [],
            expires_at=record.get("expires_at"),
            resource=record.get("resource"),
            subject="owner",
        )

    async def exchange_refresh_token(
        self, client: OAuthClientInformationFull, refresh_token: RefreshToken, scopes: list[str]
    ) -> OAuthToken:
        async with self._lock:
            key = _hash(refresh_token.token)
            record = self.store.data["refresh"].get(key)
            if not record:
                raise TokenError("invalid_grant", "리프레시 토큰이 유효하지 않습니다.")
            family = record.get("family") or secrets.token_hex(8)
            now = time.time()
            if record.get("rotated_at"):
                if now - record["rotated_at"] > REFRESH_GRACE:
                    # 유예 시간이 지난 재사용 = 탈취 의심 → 같은 계열 토큰 전부 폐기
                    self._revoke_family(family)
                    self._save()
                    logger.warning("회전된 리프레시 토큰 재사용 감지: 토큰 계열을 폐기했습니다 (client=%s)", client.client_id)
                    raise TokenError("invalid_grant", "리프레시 토큰이 이미 사용되었습니다. 다시 연결하세요.")
                # 유예 시간 안의 재시도(응답 유실): 같은 계열의 이전 발급분을 정리하고 새로 발급
                for bucket in ("refresh", "access"):
                    for k in [
                        k
                        for k, v in self.store.data[bucket].items()
                        if v.get("family") == family and v.get("parent") == key
                    ]:
                        del self.store.data[bucket][k]
            else:
                record["rotated_at"] = now
                # 재사용 탐지를 위해 하루 동안 기록을 남긴다 (유예 시간 이후 사용 시 계열 폐기)
                record["expires_at"] = min(record.get("expires_at") or 0, int(now) + 86400)
            self._purge()
            token = self._issue(client.client_id or "", scopes or refresh_token.scopes, refresh_token.resource, family)
            for bucket, raw in (("access", token.access_token), ("refresh", token.refresh_token or "")):
                entry = self.store.data[bucket].get(_hash(raw))
                if entry is not None:
                    entry["parent"] = key
            self._save()
            return token

    async def load_access_token(self, token: str) -> AccessToken | None:
        record = self.store.data["access"].get(_hash(token))
        if not record:
            return None
        if record.get("expires_at") and record["expires_at"] < time.time():
            return None
        return AccessToken(
            token=token,
            client_id=record["client_id"],
            scopes=record.get("scopes") or [],
            expires_at=record.get("expires_at"),
            resource=record.get("resource"),
            subject="owner",
        )

    async def revoke_token(self, token: AccessToken | RefreshToken) -> None:
        async with self._lock:
            key = _hash(token.token)
            record = self.store.data["access"].get(key) or self.store.data["refresh"].get(key)
            if record and record.get("family"):
                self._revoke_family(record["family"])
            else:
                self.store.data["access"].pop(key, None)
                self.store.data["refresh"].pop(key, None)
            self._save()

    async def exchange_identity_assertion(self, client: Any, params: Any) -> OAuthToken:
        raise TokenError("unsupported_grant_type", "지원하지 않는 grant 유형입니다.")


# ---------------------------------------------------------------------------
# 로그인 화면
# ---------------------------------------------------------------------------

_STYLE = """
:root{color-scheme:light dark;--bg:#f6f7f9;--card:#fff;--fg:#1d2026;--muted:#5f6672;--accent:#03c75a;--err:#d93025}
@media (prefers-color-scheme:dark){:root{--bg:#15171b;--card:#1f2228;--fg:#e9ebef;--muted:#9aa1ad}}
*{box-sizing:border-box}body{margin:0;min-height:100vh;display:grid;place-items:center;background:var(--bg);
color:var(--fg);font:16px/1.5 -apple-system,BlinkMacSystemFont,"Apple SD Gothic Neo","Noto Sans KR",sans-serif;padding:16px}
.card{width:100%;max-width:380px;background:var(--card);border-radius:14px;padding:28px;box-shadow:0 4px 24px rgba(0,0,0,.08)}
h1{font-size:20px;margin:0 0 6px}p{color:var(--muted);margin:0 0 16px;font-size:14px}
label{display:block;font-size:13px;margin-bottom:6px;color:var(--muted)}
input[type=password]{width:100%;padding:12px;border-radius:8px;border:1px solid #c9ced6;font-size:16px;background:transparent;color:var(--fg)}
button{width:100%;margin-top:14px;padding:12px;border:0;border-radius:8px;background:var(--accent);color:#fff;font-size:16px;font-weight:600;cursor:pointer}
.err{color:var(--err);font-size:14px;margin:0 0 12px}.meta{font-size:12px;margin-top:14px;word-break:break-all}
"""


def _page(title: str, body: str, status: int = 200) -> HTMLResponse:
    doc = (
        '<!doctype html><html lang="ko"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width,initial-scale=1">'
        f"<title>{html.escape(title)}</title><style>{_STYLE}</style></head>"
        f'<body><main class="card"><h1>{html.escape(title)}</h1>{body}</main></body></html>'
    )
    return HTMLResponse(
        doc,
        status_code=status,
        headers={
            "Cache-Control": "no-store",
            "X-Frame-Options": "DENY",
            "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; frame-ancestors 'none'",
            "Referrer-Policy": "no-referrer",
        },
    )


def _login_form(txn: str, pending: _Pending, *, error: str | None = None, status: int = 200) -> HTMLResponse:
    redirect_uri = str(pending.params.redirect_uri)
    err = f'<p class="err">{html.escape(error)}</p>' if error else ""
    body = (
        f"<p><b>{html.escape(pending.client_name)}</b>이(가) 네이버 캘린더 접근을 요청합니다.</p>"
        f"{err}"
        f'<form method="post" action="{LOGIN_PATH}">'
        f'<input type="hidden" name="txn" value="{html.escape(txn)}">'
        '<label for="pw">관리자 비밀번호 (NCM_ADMIN_PASSWORD)</label>'
        '<input id="pw" type="password" name="password" autocomplete="current-password" required autofocus>'
        "<button type=submit>허용</button></form>"
        f'<p class="meta">승인 후 이동: {html.escape(redirect_uri)}</p>'
    )
    return _page("Naver Calendar MCP 연결", body, status)

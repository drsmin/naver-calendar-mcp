"""Streamable HTTP 앱 조립 (셀프호스팅용)."""

from __future__ import annotations

import logging
import os
from typing import Any
from urllib.parse import urlsplit

from mcp.server.auth.settings import AuthSettings, ClientRegistrationOptions, RevocationOptions
from mcp.server.mcpserver import MCPServer
from mcp.server.transport_security import TransportSecuritySettings
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from . import __version__
from .auth import DEFAULT_REDIRECT_PREFIXES, LOGIN_PATH, SingleUserOAuthProvider
from .config import ConfigError, ServerConfig
from .server import build_server
from .service import CalendarService

logger = logging.getLogger(__name__)

MCP_PATH = "/mcp"
SCOPE = "calendar"


def _transport_security(config: ServerConfig) -> TransportSecuritySettings:
    hosts = ["127.0.0.1:*", "localhost:*", "[::1]:*", "127.0.0.1", "localhost"]
    origins = ["http://127.0.0.1:*", "http://localhost:*", "https://claude.ai", "https://claude.com"]
    if config.public_url:
        parts = urlsplit(config.public_url)
        hosts.append(parts.netloc)
        origins.append(f"{parts.scheme}://{parts.netloc}")
    hosts.extend(config.allowed_hosts)
    return TransportSecuritySettings(enable_dns_rebinding_protection=True, allowed_hosts=hosts, allowed_origins=origins)


def build_http_app(config: ServerConfig, service: CalendarService | None = None) -> tuple[Starlette, MCPServer]:
    server_kwargs: dict[str, Any] = {}
    provider: SingleUserOAuthProvider | None = None

    if config.auth_mode == "oauth":
        if not config.public_url:
            raise ConfigError(
                "OAuth 모드에는 외부에서 접속하는 주소 NCM_PUBLIC_URL이 필요합니다. 예: https://naver-cal.example.com"
            )
        if not config.admin_password:
            raise ConfigError("OAuth 모드에는 로그인 화면에서 입력할 NCM_ADMIN_PASSWORD가 필요합니다.")
        resource_url = config.public_url + MCP_PATH
        prefixes = tuple(
            p.strip() for p in (os.environ.get("NCM_ALLOWED_REDIRECT_PREFIXES") or "").split(",") if p.strip()
        ) or DEFAULT_REDIRECT_PREFIXES
        provider = SingleUserOAuthProvider(
            issuer_url=config.public_url,
            resource_url=resource_url,
            admin_password=config.admin_password,
            state_path=config.state_dir / "oauth.json",
            access_token_ttl=config.access_token_ttl,
            refresh_token_ttl_days=config.refresh_token_ttl_days,
            allowed_redirect_prefixes=prefixes,
            scope=SCOPE,
        )
        server_kwargs["auth_server_provider"] = provider
        server_kwargs["auth"] = AuthSettings(
            issuer_url=config.public_url,
            resource_server_url=resource_url,
            validate_token_resource=True,
            required_scopes=[SCOPE],
            client_registration_options=ClientRegistrationOptions(
                enabled=True, valid_scopes=[SCOPE], default_scopes=[SCOPE]
            ),
            revocation_options=RevocationOptions(enabled=True),
        )
    else:
        logger.warning(
            "NCM_AUTH=none: 인증 없이 실행합니다. 이 주소를 아는 누구나 캘린더에 접근할 수 있으니 "
            "신뢰할 수 있는 내부망에서만 사용하세요."
        )

    server, _ = build_server(config, service, **server_kwargs)

    @server.custom_route("/healthz", methods=["GET"], include_in_schema=False)
    async def healthz(request: Request) -> Response:
        return JSONResponse({"status": "ok", "version": __version__})

    if provider is not None:
        oauth = provider

        @server.custom_route(LOGIN_PATH, methods=["GET"], include_in_schema=False)
        async def login_get(request: Request) -> Response:
            return await oauth.login_page(request)

        @server.custom_route(LOGIN_PATH, methods=["POST"], include_in_schema=False)
        async def login_post(request: Request) -> Response:
            return await oauth.login_submit(request)

    app = server.streamable_http_app(
        streamable_http_path=MCP_PATH,
        stateless_http=True,
        json_response=True,
        transport_security=_transport_security(config),
        host=config.host,
    )
    return app, server

"""환경변수 기반 설정.

모든 설정은 환경변수(또는 .env 파일을 docker compose 등이 주입)로 받는다.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from zoneinfo import ZoneInfo

DEFAULT_CALDAV_URL = "https://caldav.calendar.naver.com"


class ConfigError(ValueError):
    """설정이 잘못되었을 때."""


def _env(name: str, default: str | None = None) -> str | None:
    value = os.environ.get(name)
    if value is None or value.strip() == "":
        return default
    return value.strip()


def _env_bool(name: str, default: bool) -> bool:
    value = _env(name)
    if value is None:
        return default
    return value.lower() in {"1", "true", "yes", "y", "on"}


def _env_int(name: str, default: int) -> int:
    value = _env(name)
    if value is None:
        return default
    try:
        return int(value)
    except ValueError as exc:  # pragma: no cover - 단순 방어 코드
        raise ConfigError(f"{name} 값은 정수여야 합니다: {value!r}") from exc


@dataclass(frozen=True)
class CalDAVConfig:
    username: str
    password: str
    url: str = DEFAULT_CALDAV_URL
    timezone: str = "Asia/Seoul"
    timeout: float = 20.0

    @property
    def tz(self) -> ZoneInfo:
        return ZoneInfo(self.timezone)


@dataclass(frozen=True)
class ServerConfig:
    caldav: CalDAVConfig
    read_only: bool = False
    allow_delete: bool = True

    # HTTP 전송 관련
    host: str = "127.0.0.1"
    port: int = 8000
    public_url: str | None = None
    auth_mode: str = "oauth"  # oauth | none
    admin_password: str | None = None
    state_dir: Path = field(default_factory=lambda: Path("./data"))
    access_token_ttl: int = 3600
    refresh_token_ttl_days: int = 180
    allowed_hosts: tuple[str, ...] = ()


def load_caldav_config() -> CalDAVConfig:
    username = _env("NAVER_CALDAV_USERNAME") or _env("NAVER_ID")
    password = _env("NAVER_CALDAV_PASSWORD") or _env("NAVER_APP_PASSWORD")
    if not username or not password:
        raise ConfigError(
            "NAVER_CALDAV_USERNAME(네이버 ID)과 NAVER_CALDAV_PASSWORD(애플리케이션 비밀번호)를 "
            "환경변수로 설정해야 합니다. README의 '애플리케이션 비밀번호 발급' 항목을 참고하세요."
        )
    timezone = _env("NAVER_CALENDAR_TIMEZONE", "Asia/Seoul") or "Asia/Seoul"
    try:
        ZoneInfo(timezone)
    except Exception as exc:
        raise ConfigError(f"알 수 없는 시간대입니다: {timezone!r}") from exc
    return CalDAVConfig(
        username=username,
        password=password,
        url=(_env("NAVER_CALDAV_URL", DEFAULT_CALDAV_URL) or DEFAULT_CALDAV_URL).rstrip("/"),
        timezone=timezone,
        timeout=float(_env("NAVER_CALDAV_TIMEOUT", "20") or 20),
    )


def load_server_config(
    *,
    host: str | None = None,
    port: int | None = None,
    require_caldav: bool = True,
) -> ServerConfig:
    caldav = load_caldav_config() if require_caldav else CalDAVConfig(username="", password="")
    public_url = _env("NCM_PUBLIC_URL")
    if public_url:
        public_url = public_url.rstrip("/")
        if not public_url.startswith(("https://", "http://")):
            raise ConfigError("NCM_PUBLIC_URL은 http(s)://로 시작해야 합니다.")
    auth_mode = (_env("NCM_AUTH", "oauth") or "oauth").lower()
    if auth_mode not in {"oauth", "none"}:
        raise ConfigError("NCM_AUTH는 'oauth' 또는 'none'이어야 합니다.")
    allowed_hosts = tuple(h.strip() for h in (_env("NCM_ALLOWED_HOSTS", "") or "").split(",") if h.strip())
    return ServerConfig(
        caldav=caldav,
        read_only=_env_bool("NCM_READ_ONLY", False),
        allow_delete=_env_bool("NCM_ALLOW_DELETE", True),
        host=host or _env("NCM_HOST", "127.0.0.1") or "127.0.0.1",
        port=port or _env_int("NCM_PORT", 8000),
        public_url=public_url,
        auth_mode=auth_mode,
        admin_password=_env("NCM_ADMIN_PASSWORD"),
        state_dir=Path(_env("NCM_STATE_DIR", "./data") or "./data"),
        access_token_ttl=_env_int("NCM_ACCESS_TOKEN_TTL", 3600),
        refresh_token_ttl_days=_env_int("NCM_REFRESH_TOKEN_TTL_DAYS", 180),
        allowed_hosts=allowed_hosts,
    )

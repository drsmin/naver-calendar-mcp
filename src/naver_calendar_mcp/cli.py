"""명령행 진입점: `naver-calendar-mcp [--transport stdio|http]`."""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import sys

from . import __version__
from .caldav import CalDAVError
from .config import ConfigError, load_caldav_config, load_server_config


def _check() -> int:
    """자격 증명이 맞는지 캘린더 목록을 한 번 불러와 확인한다."""
    from .service import CalendarService

    async def run() -> int:
        service = CalendarService(load_caldav_config())
        try:
            result = await service.list_calendars()
        finally:
            await service.aclose()
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0

    return asyncio.run(run())


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="naver-calendar-mcp", description="네이버 캘린더 CalDAV MCP 서버")
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    parser.add_argument(
        "--transport",
        choices=["stdio", "http"],
        default="stdio",
        help="stdio: Claude Desktop 등 로컬 실행(기본) / http: Streamable HTTP 서버(셀프호스팅)",
    )
    parser.add_argument("--host", default=None, help="http 모드 바인드 주소 (기본: NCM_HOST 또는 127.0.0.1)")
    parser.add_argument("--port", type=int, default=None, help="http 모드 포트 (기본: NCM_PORT 또는 8000)")
    parser.add_argument("--check", action="store_true", help="자격 증명을 확인하고 캘린더 목록을 출력한 뒤 종료")
    parser.add_argument("--log-level", default="INFO")
    args = parser.parse_args(argv)

    # stdio 모드에서 stdout은 MCP 프로토콜 전용이므로 로그는 stderr로
    logging.basicConfig(
        level=args.log_level.upper(), stream=sys.stderr, format="%(asctime)s %(levelname)s %(name)s: %(message)s"
    )

    try:
        if args.check:
            sys.exit(_check())
        config = load_server_config(host=args.host, port=args.port)
        if args.transport == "stdio":
            from .server import build_server

            server, _ = build_server(config)
            server.run("stdio")
        else:
            import uvicorn

            from .app import build_http_app

            app, _ = build_http_app(config)
            uvicorn.run(
                app,
                host=config.host,
                port=config.port,
                log_level=args.log_level.lower(),
                proxy_headers=True,
                # X-Forwarded-* 헤더를 믿을 프록시 주소 (예: cloudflared 컨테이너 IP). 기본은 로컬만.
                forwarded_allow_ips=os.environ.get("NCM_FORWARDED_ALLOW_IPS", "127.0.0.1"),
            )
    except ConfigError as exc:
        print(f"설정 오류: {exc}", file=sys.stderr)
        sys.exit(2)
    except CalDAVError as exc:
        print(f"CalDAV 오류: {exc}", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()

"""MCP 서버 정의: 도구 등록."""

from __future__ import annotations

import functools
import logging
from collections.abc import Awaitable, Callable
from typing import Annotated, Any, TypeVar

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations
from pydantic import Field

from . import __version__
from .caldav import CalDAVError
from .config import ServerConfig
from .ical import EventInputError
from .service import CalendarService

logger = logging.getLogger(__name__)

T = TypeVar("T")

INSTRUCTIONS = """\
네이버 캘린더(CalDAV) 도구입니다.
- 날짜/시간은 ISO 8601 문자열로 넘깁니다. 시간대가 없으면 서버 설정 시간대(기본 Asia/Seoul)로 해석합니다.
  예) 종일: '2026-10-12', 시간: '2026-10-12T14:30'
- 조회 범위의 end는 포함(inclusive) 기준입니다. '2026-10-12'~'2026-10-12'는 그날 하루 전체입니다.
- 일정 수정·삭제에는 조회 결과의 event_id를 그대로 사용합니다.
- 반복 일정의 수정·삭제는 '전체 반복'에 적용됩니다.
"""

CalendarIds = Annotated[
    list[str] | None,
    Field(description="조회할 calendar_id 목록 (list_calendars 결과). 생략하면 모든 캘린더."),
]


def _tool_errors(fn: Callable[..., Awaitable[T]]) -> Callable[..., Awaitable[T]]:
    """예상된 오류는 메시지를 그대로 LLM에게 전달한다."""

    @functools.wraps(fn)
    async def wrapper(*args: Any, **kwargs: Any) -> T:
        try:
            return await fn(*args, **kwargs)
        except (CalDAVError, EventInputError, ValueError) as exc:
            raise ToolError(str(exc)) from exc

    return wrapper


def register_tools(server: MCPServer, service: CalendarService, config: ServerConfig) -> None:
    read = ToolAnnotations(read_only_hint=True, open_world_hint=True)

    @server.tool(title="캘린더 목록", annotations=read)
    @_tool_errors
    async def list_calendars() -> dict[str, Any]:
        """네이버 캘린더 계정의 캘린더 목록(calendar_id, 이름, 색상, 읽기전용 여부)을 돌려줍니다."""
        return await service.list_calendars()

    @server.tool(title="일정 조회", annotations=read)
    @_tool_errors
    async def list_events(
        start: Annotated[
            str | None, Field(description="조회 시작. 날짜('2026-10-12') 또는 시각. 생략 시 오늘 00:00.")
        ] = None,
        end: Annotated[
            str | None,
            Field(description="조회 끝(날짜면 그날 포함). 생략 시 start로부터 하루."),
        ] = None,
        calendar_ids: CalendarIds = None,
        max_results: Annotated[int, Field(ge=1, le=500, description="최대 반환 개수")] = 100,
        include_details: Annotated[
            bool, Field(description="설명·반복 규칙·알림까지 포함할지 여부")
        ] = False,
    ) -> dict[str, Any]:
        """기간 안의 일정을 시간순으로 돌려줍니다. 반복 일정은 회차별로 펼쳐집니다.

        해석하지 못해 건너뛴 일정이 있으면 skipped_event_ids로 알립니다.
        """
        return await service.list_events(start, end, calendar_ids, max_results, include_details)

    @server.tool(title="일정 검색", annotations=read)
    @_tool_errors
    async def search_events(
        query: Annotated[str, Field(description="제목·설명·장소에서 찾을 텍스트")],
        start: Annotated[str | None, Field(description="검색 시작 (생략 시 90일 전)")] = None,
        end: Annotated[str | None, Field(description="검색 끝 (생략 시 270일 후)")] = None,
        calendar_ids: CalendarIds = None,
        max_results: Annotated[int, Field(ge=1, le=200)] = 50,
    ) -> dict[str, Any]:
        """텍스트로 일정을 검색합니다 (대소문자 무시, 부분 일치).

        해석하지 못해 검색하지 못한 일정이 있으면 skipped_event_ids로 알립니다.
        """
        return await service.search_events(query, start, end, calendar_ids, max_results)

    @server.tool(title="일정 상세", annotations=read)
    @_tool_errors
    async def get_event(
        event_id: Annotated[str, Field(description="조회 결과의 event_id")],
    ) -> dict[str, Any]:
        """일정 하나의 상세 정보(설명, 반복 규칙, 알림 등)를 돌려줍니다."""
        return await service.get_event(event_id)

    if config.read_only:
        return

    @server.tool(
        title="일정 만들기",
        annotations=ToolAnnotations(read_only_hint=False, destructive_hint=False, open_world_hint=True),
    )
    @_tool_errors
    async def create_event(
        summary: Annotated[str, Field(description="일정 제목")],
        start: Annotated[
            str, Field(description="시작. 종일 일정은 '2026-10-12', 시간 일정은 '2026-10-12T14:00'")
        ],
        end: Annotated[
            str | None,
            Field(description="끝. 시간 일정은 종료 시각(생략 시 1시간), 종일 일정은 마지막 날(포함, 생략 시 하루)"),
        ] = None,
        calendar_id: Annotated[
            str | None, Field(description="저장할 calendar_id. 생략하면 첫 번째 쓰기 가능 캘린더")
        ] = None,
        all_day: Annotated[
            bool | None, Field(description="종일 여부. 생략하면 start 형식으로 판단")
        ] = None,
        location: str | None = None,
        description: str | None = None,
        rrule: Annotated[
            str | None,
            Field(description="반복 규칙(RFC 5545 RRULE). 예: 'FREQ=WEEKLY;BYDAY=MO,WE', 'FREQ=YEARLY'"),
        ] = None,
        reminder_minutes: Annotated[
            list[int] | None, Field(description="시작 몇 분 전에 알림할지. 예: [10, 1440]")
        ] = None,
    ) -> dict[str, Any]:
        """네이버 캘린더에 새 일정을 만듭니다."""
        return await service.create_event(
            calendar_id, summary, start, end, all_day, location, description, rrule, reminder_minutes
        )

    @server.tool(
        title="일정 수정",
        annotations=ToolAnnotations(
            read_only_hint=False, destructive_hint=True, idempotent_hint=True, open_world_hint=True
        ),
    )
    @_tool_errors
    async def update_event(
        event_id: Annotated[str, Field(description="수정할 일정의 event_id")],
        summary: str | None = None,
        start: Annotated[str | None, Field(description="새 시작. 시작만 바꾸면 기존 길이를 유지")] = None,
        end: Annotated[
            str | None,
            Field(
                description="새 끝. 종일 일정은 마지막 날(포함). 반복 일정에서 end만 넘기면 시각만 반영되고, "
                "종일 반복 일정은 한 회차의 start와 함께 지정해야 함"
            ),
        ] = None,
        all_day: bool | None = None,
        location: Annotated[str | None, Field(description="빈 문자열이면 삭제")] = None,
        description: Annotated[str | None, Field(description="빈 문자열이면 삭제")] = None,
        rrule: Annotated[str | None, Field(description="빈 문자열이면 반복 해제")] = None,
        reminder_minutes: Annotated[
            list[int] | None, Field(description="알림 목록으로 교체. []이면 알림 모두 삭제")
        ] = None,
    ) -> dict[str, Any]:
        """일정을 수정합니다. 넘긴 필드만 바뀝니다. 반복 일정은 전체 반복에 적용됩니다."""
        return await service.update_event(
            event_id, summary, start, end, all_day, location, description, rrule, reminder_minutes
        )

    if not config.allow_delete:
        return

    @server.tool(
        title="일정 삭제",
        annotations=ToolAnnotations(
            read_only_hint=False, destructive_hint=True, idempotent_hint=True, open_world_hint=True
        ),
    )
    @_tool_errors
    async def delete_event(
        event_id: Annotated[str, Field(description="삭제할 일정의 event_id")],
    ) -> dict[str, Any]:
        """일정을 삭제합니다. 반복 일정은 전체 반복이 삭제됩니다. 되돌릴 수 없으니 사용자 확인 후 호출하세요."""
        return await service.delete_event(event_id)


def build_server(
    config: ServerConfig,
    service: CalendarService | None = None,
    **server_kwargs: Any,
) -> tuple[MCPServer, CalendarService]:
    service = service or CalendarService(config.caldav)
    server = MCPServer(
        name="naver-calendar",
        title="Naver Calendar",
        instructions=INSTRUCTIONS,
        website_url="https://github.com/drsmin/naver-calendar-mcp",
        version=__version__,
        **server_kwargs,
    )
    register_tools(server, service, config)
    return server, service

"""MCP 도구가 호출하는 비즈니스 로직 (CalDAV + iCalendar 조합)."""

from __future__ import annotations

import asyncio
from datetime import datetime, time, timedelta
from typing import Any

from .caldav import CalDAVClient, CalendarInfo, EventResource
from .config import CalDAVConfig
from .ical import (
    EventInputError,
    build_event,
    event_to_dict,
    expand_events,
    master_event,
    parse_calendar,
    parse_when,
    range_bound,
    update_event,
)

MAX_RANGE_DAYS = 400
DEFAULT_MAX_RESULTS = 100


class CalendarService:
    def __init__(self, config: CalDAVConfig, client: CalDAVClient | None = None):
        self.config = config
        self.tz = config.tz
        self.client = client or CalDAVClient(config)

    async def aclose(self) -> None:
        await self.client.aclose()

    # -- 조회 --------------------------------------------------------------

    async def list_calendars(self) -> dict[str, Any]:
        calendars = await self.client.list_calendars(refresh=True)
        return {"timezone": self.config.timezone, "calendars": [c.as_dict() for c in calendars]}

    async def _resolve_calendars(self, calendar_ids: list[str] | None) -> list[CalendarInfo]:
        if not calendar_ids:
            return await self.client.list_calendars()
        return [await self.client.get_calendar(cid) for cid in calendar_ids]

    def _range(self, start: str | None, end: str | None, *, default_days: int) -> tuple[datetime, datetime]:
        today = datetime.combine(datetime.now(self.tz).date(), time.min, tzinfo=self.tz)
        start_dt = range_bound(start, self.tz, default=today)
        end_dt = range_bound(end, self.tz, default=start_dt + timedelta(days=default_days), end=True)
        if end_dt <= start_dt:
            raise EventInputError("조회 종료가 시작보다 빠르거나 같습니다.")
        if end_dt - start_dt > timedelta(days=MAX_RANGE_DAYS):
            raise EventInputError(f"한 번에 조회할 수 있는 기간은 최대 {MAX_RANGE_DAYS}일입니다.")
        return start_dt, end_dt

    async def _collect(
        self, calendars: list[CalendarInfo], start: datetime, end: datetime
    ) -> tuple[list[tuple[CalendarInfo, EventResource, Any]], list[str]]:
        """(일정 회차 목록, 해석하지 못해 건너뛴 event_id 목록)을 돌려준다."""

        async def one(cal: CalendarInfo) -> tuple[list[tuple[CalendarInfo, EventResource, Any]], list[str]]:
            out, skipped = [], []
            for res in await self.client.query_events(cal, start, end):
                try:
                    occurrences = expand_events(parse_calendar(res.data), start, end)
                except ValueError:
                    skipped.append(res.href)
                    continue
                out.extend((cal, res, occurrence) for occurrence in occurrences)
            return out, skipped

        groups = await asyncio.gather(*(one(c) for c in calendars))
        return (
            [item for out, _ in groups for item in out],
            [event_id for _, skipped in groups for event_id in skipped],
        )

    @staticmethod
    def _with_skipped(result: dict[str, Any], skipped: list[str]) -> dict[str, Any]:
        """건너뛴 일정이 있을 때만 응답에 알린다."""
        return {**result, "skipped_event_ids": skipped} if skipped else result

    def _sort_key(self, item: dict[str, Any]) -> tuple[str, str]:
        start = item.get("start") or ""
        if len(start) == 10:  # 종일 일정은 그날 맨 앞
            start = start + "T00:00:00"
        return (start, item.get("summary") or "")

    async def list_events(
        self,
        start: str | None = None,
        end: str | None = None,
        calendar_ids: list[str] | None = None,
        max_results: int = DEFAULT_MAX_RESULTS,
        include_details: bool = False,
    ) -> dict[str, Any]:
        start_dt, end_dt = self._range(start, end, default_days=1)
        calendars = await self._resolve_calendars(calendar_ids)
        collected, skipped = await self._collect(calendars, start_dt, end_dt)
        items = [
            event_to_dict(
                occ,
                tz=self.tz,
                event_id=res.href,
                calendar_id=cal.id,
                calendar_name=cal.name,
                include_details=include_details,
            )
            for cal, res, occ in collected
        ]
        items.sort(key=self._sort_key)
        limit = max(1, min(max_results, 500))
        result = {
            "timezone": self.config.timezone,
            "range": {"start": start_dt.isoformat(), "end": end_dt.isoformat()},
            "count": len(items),
            "truncated": len(items) > limit,
            "events": items[:limit],
        }
        return self._with_skipped(result, skipped)

    async def search_events(
        self,
        query: str,
        start: str | None = None,
        end: str | None = None,
        calendar_ids: list[str] | None = None,
        max_results: int = 50,
    ) -> dict[str, Any]:
        needle = query.strip().lower()
        if not needle:
            raise EventInputError("검색어(query)가 비어 있습니다.")
        if start is None and end is None:
            today = datetime.combine(datetime.now(self.tz).date(), time.min, tzinfo=self.tz)
            start = (today - timedelta(days=90)).isoformat()
            end = (today + timedelta(days=270)).isoformat()
        start_dt, end_dt = self._range(start, end, default_days=365)
        calendars = await self._resolve_calendars(calendar_ids)
        collected, skipped = await self._collect(calendars, start_dt, end_dt)
        items = []
        for cal, res, occ in collected:
            haystack = " ".join(str(occ.get(k, "")) for k in ("SUMMARY", "DESCRIPTION", "LOCATION")).lower()
            if needle in haystack:
                items.append(
                    event_to_dict(occ, tz=self.tz, event_id=res.href, calendar_id=cal.id, calendar_name=cal.name)
                )
        items.sort(key=self._sort_key)
        limit = max(1, min(max_results, 200))
        result = {
            "query": query,
            "range": {"start": start_dt.isoformat(), "end": end_dt.isoformat()},
            "count": len(items),
            "truncated": len(items) > limit,
            "events": items[:limit],
        }
        return self._with_skipped(result, skipped)

    async def get_event(self, event_id: str) -> dict[str, Any]:
        res = await self.client.get_event(event_id)
        cal = parse_calendar(res.data)
        return event_to_dict(
            master_event(cal),
            tz=self.tz,
            event_id=res.href,
            calendar_id=res.calendar.id if res.calendar else None,
            calendar_name=res.calendar.name if res.calendar else None,
        )

    # -- 변경 --------------------------------------------------------------

    def _when(self, value: str | None):
        return parse_when(value, self.tz) if value is not None and value.strip() else None

    async def create_event(
        self,
        calendar_id: str | None,
        summary: str,
        start: str,
        end: str | None = None,
        all_day: bool | None = None,
        location: str | None = None,
        description: str | None = None,
        rrule: str | None = None,
        reminder_minutes: list[int] | None = None,
    ) -> dict[str, Any]:
        if calendar_id:
            calendar = await self.client.get_calendar(calendar_id)
        else:
            writable = [c for c in await self.client.list_calendars() if not c.read_only]
            if not writable:
                raise EventInputError("쓰기 가능한 캘린더가 없습니다.")
            calendar = writable[0]
        if calendar.read_only:
            raise EventInputError(f"'{calendar.name}' 캘린더는 읽기 전용입니다.")
        start_value = self._when(start)
        if start_value is None:
            raise EventInputError("시작(start)이 필요합니다.")
        uid, data = build_event(
            summary=summary,
            start=start_value,
            end=self._when(end),
            tz=self.tz,
            all_day=all_day,
            location=location,
            description=description,
            rrule=rrule,
            reminder_minutes=reminder_minutes,
        )
        res = await self.client.create_event(calendar, uid, data)
        created = event_to_dict(
            master_event(parse_calendar(data)),
            tz=self.tz,
            event_id=res.href,
            calendar_id=calendar.id,
            calendar_name=calendar.name,
        )
        return {"created": True, "event": created}

    async def update_event(
        self,
        event_id: str,
        summary: str | None = None,
        start: str | None = None,
        end: str | None = None,
        all_day: bool | None = None,
        location: str | None = None,
        description: str | None = None,
        rrule: str | None = None,
        reminder_minutes: list[int] | None = None,
    ) -> dict[str, Any]:
        res = await self.client.get_event(event_id)
        if res.calendar and res.calendar.read_only:
            raise EventInputError(f"'{res.calendar.name}' 캘린더는 읽기 전용입니다.")
        cal = parse_calendar(res.data)
        data = update_event(
            cal,
            tz=self.tz,
            summary=summary,
            start=self._when(start),
            end=self._when(end),
            all_day=all_day,
            location=location,
            description=description,
            rrule=rrule,
            reminder_minutes=reminder_minutes,
        )
        saved = await self.client.update_event(res.href, data, res.etag)
        return {
            "updated": True,
            "event": event_to_dict(
                master_event(parse_calendar(data)),
                tz=self.tz,
                event_id=saved.href,
                calendar_id=saved.calendar.id if saved.calendar else None,
                calendar_name=saved.calendar.name if saved.calendar else None,
            ),
        }

    async def delete_event(self, event_id: str) -> dict[str, Any]:
        res = await self.client.get_event(event_id)
        if res.calendar and res.calendar.read_only:
            raise EventInputError(f"'{res.calendar.name}' 캘린더는 읽기 전용입니다.")
        summary = master_event(parse_calendar(res.data)).get("SUMMARY")
        await self.client.delete_event(res.href, res.etag)
        return {"deleted": True, "event_id": res.href, "summary": str(summary) if summary else None}

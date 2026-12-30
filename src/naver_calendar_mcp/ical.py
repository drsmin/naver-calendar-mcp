"""iCalendar(RFC 5545) 변환 도우미.

- 사용자가 넘긴 날짜/시간 문자열 해석
- VEVENT 생성·수정
- 반복 일정 전개(recurring-ical-events)
- MCP 응답용 dict 변환
"""

from __future__ import annotations

import re
import uuid
from collections.abc import Callable
from datetime import date, datetime, time, timedelta, timezone, tzinfo
from typing import Any

import icalendar
import recurring_ical_events

PRODID = "-//naver-calendar-mcp//KO"

_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


class EventInputError(ValueError):
    """도구 입력값이 잘못되었을 때 (LLM에게 그대로 보여줄 메시지)."""


# ---------------------------------------------------------------------------
# 입력 해석
# ---------------------------------------------------------------------------


def parse_when(value: str, tz: tzinfo) -> date | datetime:
    """'2026-10-12' → date, '2026-10-12T09:00'(시간대 없음) → tz 기준 aware datetime."""
    text = value.strip()
    if not text:
        raise EventInputError("날짜/시간 값이 비어 있습니다.")
    if _DATE_RE.match(text):
        try:
            return date.fromisoformat(text)
        except ValueError as exc:
            raise EventInputError(f"날짜 형식이 잘못되었습니다: {value!r}") from exc
    normalized = text.replace(" ", "T", 1)
    if normalized.endswith(("Z", "z")):
        normalized = normalized[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(normalized)
    except ValueError as exc:
        raise EventInputError(
            f"날짜/시간 형식이 잘못되었습니다: {value!r} (예: '2026-10-12' 또는 '2026-10-12T14:30')"
        ) from exc
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=tz)
    return parsed


def range_bound(value: str | None, tz: tzinfo, *, default: datetime, end: bool = False) -> datetime:
    """조회 구간 경계를 aware datetime으로. 날짜만 오면 시작은 00:00, 끝은 다음 날 00:00."""
    if value is None or not value.strip():
        return default
    parsed = parse_when(value, tz)
    if isinstance(parsed, datetime):
        return parsed
    day = parsed + timedelta(days=1) if end else parsed
    return datetime.combine(day, time.min, tzinfo=tz)


def to_utc_stamp(value: datetime) -> str:
    """CalDAV time-range 필터용 UTC 문자열."""
    return value.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


# ---------------------------------------------------------------------------
# 파싱 / 전개
# ---------------------------------------------------------------------------


def parse_calendar(data: str | bytes) -> icalendar.Calendar:
    try:
        return icalendar.Calendar.from_ical(data)
    except Exception as exc:  # 서버가 깨진 데이터를 줄 때
        raise ValueError(f"iCalendar 데이터를 해석하지 못했습니다: {exc}") from exc


def expand_events(cal: icalendar.Calendar, start: datetime, end: datetime) -> list[icalendar.Event]:
    """구간 안에 걸치는 일정(반복 일정은 각 회차)을 돌려준다."""
    try:
        return list(recurring_ical_events.of(cal).between(start, end))
    except Exception as exc:  # DTSTART 누락, 잘못된 RRULE 등 (KeyError·TypeError도 그대로 올라온다)
        raise ValueError(f"일정을 전개하지 못했습니다: {exc}") from exc


def master_event(cal: icalendar.Calendar) -> icalendar.Event:
    """반복 예외(RECURRENCE-ID)가 아닌 원본 VEVENT."""
    events = [c for c in cal.walk("VEVENT")]
    if not events:
        raise ValueError("VEVENT가 없는 리소스입니다.")
    for ev in events:
        if ev.get("RECURRENCE-ID") is None:
            return ev
    return events[0]


def _decoded(component: icalendar.cal.Component, name: str) -> Any:
    if name not in component:
        return None
    try:
        return component.decoded(name)
    except Exception:
        return None


def _text(component: icalendar.cal.Component, name: str) -> str | None:
    value = component.get(name)
    if value is None:
        return None
    text = str(value)
    return text if text else None


def _iso(value: date | datetime | None, tz: tzinfo) -> str | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        if value.tzinfo is None:  # floating time → 설정 시간대로 간주
            value = value.replace(tzinfo=tz)
        return value.astimezone(tz).isoformat()
    return value.isoformat()


def event_to_dict(
    event: icalendar.Event,
    *,
    tz: tzinfo,
    event_id: str | None = None,
    calendar_id: str | None = None,
    calendar_name: str | None = None,
    include_details: bool = True,
) -> dict[str, Any]:
    start = _decoded(event, "DTSTART")
    end = _decoded(event, "DTEND")
    if end is None and start is not None:
        duration = _decoded(event, "DURATION")
        if isinstance(duration, timedelta):
            end = start + duration
        elif not isinstance(start, datetime):
            end = start + timedelta(days=1)
    all_day = start is not None and not isinstance(start, datetime)

    data: dict[str, Any] = {
        "event_id": event_id,
        "calendar_id": calendar_id,
        "calendar_name": calendar_name,
        "uid": _text(event, "UID"),
        "summary": _text(event, "SUMMARY") or "(제목 없음)",
        "start": _iso(start, tz),
        "end": _iso(end, tz),
        "all_day": all_day,
        "location": _text(event, "LOCATION"),
    }
    if all_day and isinstance(end, date) and not isinstance(end, datetime):
        # iCalendar의 종일 DTEND는 '다음 날'(exclusive) → 사람이 읽기 쉬운 마지막 날
        data["last_day"] = (end - timedelta(days=1)).isoformat()
    recurrence_id = _decoded(event, "RECURRENCE-ID")
    if recurrence_id is not None or "RRULE" in event:
        data["recurring"] = True
        data["occurrence"] = _iso(recurrence_id, tz) if recurrence_id is not None else data["start"]
    if include_details:
        data["description"] = _text(event, "DESCRIPTION")
        status = _text(event, "STATUS")
        if status:
            data["status"] = status
        if "RRULE" in event:
            data["rrule"] = event["RRULE"].to_ical().decode()
        alarms = []
        for alarm in event.walk("VALARM"):
            trigger = _decoded(alarm, "TRIGGER")
            if isinstance(trigger, timedelta) and trigger <= timedelta(0):
                alarms.append(int(-trigger.total_seconds() // 60))
        if alarms:
            data["reminder_minutes"] = sorted(set(alarms))
    return {k: v for k, v in data.items() if v is not None}


# ---------------------------------------------------------------------------
# 생성 / 수정
# ---------------------------------------------------------------------------


def _normalize_range(
    start: date | datetime, end: date | datetime | None, all_day: bool | None
) -> tuple[date | datetime, date | datetime]:
    is_all_day = all_day if all_day is not None else not isinstance(start, datetime)
    if is_all_day:
        start_day = start.date() if isinstance(start, datetime) else start
        if end is None:
            end_day = start_day + timedelta(days=1)
        else:
            # 사용자는 '마지막 날'을 포함으로 말하므로 +1일 (exclusive DTEND)
            last = end.date() if isinstance(end, datetime) else end
            end_day = last + timedelta(days=1)
        if end_day <= start_day:
            raise EventInputError("종료일이 시작일보다 빠릅니다.")
        return start_day, end_day
    if not isinstance(start, datetime):
        raise EventInputError("시간 일정(all_day=false)은 시작 시각이 필요합니다. 예: '2026-10-12T14:00'")
    if end is None:
        end_dt = start + timedelta(hours=1)
    elif isinstance(end, datetime):
        end_dt = end
    else:
        raise EventInputError("시간 일정의 종료값은 날짜가 아니라 시각이어야 합니다. 예: '2026-10-12T15:00'")
    if end_dt <= start:
        raise EventInputError("종료 시각이 시작 시각보다 같거나 빠릅니다.")
    return start, end_dt


def _set_reminders(event: icalendar.Event, reminder_minutes: list[int] | None) -> None:
    if reminder_minutes is None:
        return
    event.subcomponents = [c for c in event.subcomponents if c.name != "VALARM"]
    for minutes in reminder_minutes:
        if minutes < 0:
            raise EventInputError("알림 분(reminder_minutes)은 0 이상이어야 합니다.")
        alarm = icalendar.Alarm()
        alarm.add("ACTION", "DISPLAY")
        alarm.add("DESCRIPTION", str(event.get("SUMMARY", "알림")))
        alarm.add("TRIGGER", timedelta(minutes=-minutes))
        event.add_component(alarm)


def _check_rrule(event: icalendar.Event, recur: icalendar.vRecur) -> None:
    """조회할 때처럼 실제로 전개해 보고, 쓸 수 없는 규칙이면 ValueError를 낸다."""
    if not recur.get("FREQ"):
        raise ValueError("FREQ가 없습니다.")
    if any(interval < 1 for interval in recur.get("INTERVAL", [])):
        raise ValueError("INTERVAL은 1 이상이어야 합니다.")  # 0이면 전개가 끝나지 않는다
    # 기존 일정의 다른 속성(EXDATE 등)에 영향받지 않게 시작과 규칙만으로 확인한다
    probe = icalendar.Event()
    probe["DTSTART"] = event["DTSTART"]
    probe.add("RRULE", recur)
    cal = icalendar.Calendar()
    cal.add_component(probe)
    start = event.decoded("DTSTART")
    if not isinstance(start, datetime):
        start = datetime.combine(start, time.min)
    expand_events(cal, start, start + timedelta(seconds=1))


def _set_rrule(event: icalendar.Event, rrule: str | None) -> None:
    if rrule is None:
        return
    if "RRULE" in event:
        del event["RRULE"]
    text = rrule.strip()
    if text.upper().startswith("RRULE:"):
        text = text[6:]
    if not text:
        return  # 빈 문자열 = 반복 해제
    if _decoded(event, "DTSTART") is None:
        raise EventInputError("기존 일정의 시작 시각을 알 수 없어 수정할 수 없습니다.")
    try:
        recur = icalendar.vRecur.from_ical(text)
        _check_rrule(event, recur)
        event.add("RRULE", recur)
    except Exception as exc:
        raise EventInputError(f"반복 규칙(RRULE)을 해석하지 못했습니다: {rrule!r} (예: 'FREQ=WEEKLY;BYDAY=MO')") from exc


def _replace(event: icalendar.Event, name: str, value: Any) -> None:
    if name in event:
        del event[name]
    if value is not None and value != "":
        event.add(name, value)


def _finalize(cal: icalendar.Calendar) -> bytes:
    if hasattr(cal, "add_missing_timezones"):
        try:
            cal.add_missing_timezones()
        except Exception:  # VTIMEZONE 생성 실패 시에도 TZID만으로 대부분 서버가 처리
            pass
    return cal.to_ical()


def build_event(
    *,
    summary: str,
    start: date | datetime,
    end: date | datetime | None,
    tz: tzinfo,
    all_day: bool | None = None,
    location: str | None = None,
    description: str | None = None,
    rrule: str | None = None,
    reminder_minutes: list[int] | None = None,
    uid: str | None = None,
) -> tuple[str, bytes]:
    """새 VCALENDAR(VEVENT 1개)를 만들어 (uid, ics bytes)를 돌려준다."""
    if not summary or not summary.strip():
        raise EventInputError("일정 제목(summary)이 필요합니다.")
    dtstart, dtend = _normalize_range(start, end, all_day)
    uid = uid or f"{uuid.uuid4()}@naver-calendar-mcp"

    cal = icalendar.Calendar()
    cal.add("PRODID", PRODID)
    cal.add("VERSION", "2.0")
    event = icalendar.Event()
    event.add("UID", uid)
    event.add("DTSTAMP", datetime.now(tz=timezone.utc))
    event.add("SUMMARY", summary.strip())
    event.add("DTSTART", dtstart)
    event.add("DTEND", dtend)
    if location:
        event.add("LOCATION", location)
    if description:
        event.add("DESCRIPTION", description)
    _set_rrule(event, rrule)
    _set_reminders(event, reminder_minutes)
    cal.add_component(event)
    return uid, _finalize(cal)


def _local(value: datetime, tz: tzinfo) -> datetime:
    return value.astimezone(tz) if value.tzinfo is not None else value.replace(tzinfo=tz)


def _last_day_of_timed(start: datetime, end: datetime, tz: tzinfo) -> date:
    """시간 일정을 종일로 바꿀 때의 마지막 날 (자정 종료는 그날을 포함하지 않음)."""
    s_local, e_local = _local(start, tz), _local(end, tz)
    last = e_local.date()
    if e_local.time() == time.min and last > s_local.date():
        last -= timedelta(days=1)
    return max(last, s_local.date())


def _recurring_day_tz(start: datetime, tz: tzinfo) -> tzinfo:
    """반복 일정의 날짜를 정할 시간대: 일정 자체의 시간대, UTC나 시간대 없는 일정이면 설정 시간대."""
    return tz if start.tzinfo is None or start.tzname() == "UTC" else start.tzinfo


def _convert_recurrence_refs(
    cal: icalendar.Calendar,
    master: icalendar.Event,
    convert: Callable[[date | datetime], date | datetime],
) -> None:
    """EXDATE와 예외 일정의 RECURRENCE-ID가 바뀐 회차를 계속 가리키도록 convert로 바꾼다."""
    if "EXDATE" in master:
        values = []
        for prop in master.get("EXDATE") if isinstance(master.get("EXDATE"), list) else [master.get("EXDATE")]:
            values.extend(item.dt for item in prop.dts)
        del master["EXDATE"]
        for value in values:
            master.add("EXDATE", convert(value))
    uid = master.get("UID")
    for other in cal.walk("VEVENT"):
        if other is master or other.get("UID") != uid or "RECURRENCE-ID" not in other:
            continue
        rid = other.decoded("RECURRENCE-ID")
        del other["RECURRENCE-ID"]
        other.add("RECURRENCE-ID", convert(rid))


def _shift_recurrence_refs(cal: icalendar.Calendar, master: icalendar.Event, delta: timedelta) -> None:
    """반복 시작 시각을 옮길 때 제외한 날과 옮긴 회차도 같이 옮긴다."""
    if delta:
        _convert_recurrence_refs(cal, master, lambda v: v + delta if isinstance(v, datetime) else v)


def _recurrence_refs_to_dates(cal: icalendar.Calendar, master: icalendar.Event, tz: tzinfo) -> None:
    """시간 → 종일 전환: 회차의 시각을 tz 기준 날짜로 바꾼다."""
    _convert_recurrence_refs(cal, master, lambda v: _local(v, tz).date() if isinstance(v, datetime) else v)


def _recurrence_refs_to_times(cal: icalendar.Calendar, master: icalendar.Event, start: datetime, tz: tzinfo) -> None:
    """종일 → 시간 전환: 회차의 날짜(tz 기준)에 새 시작 시각을 붙인다."""
    # 시작을 UTC 등으로 넘기면 start의 날짜가 tz 기준 날짜와 다를 수 있다
    offset = start.date() - _local(start, tz).date()
    _convert_recurrence_refs(
        cal, master, lambda v: v if isinstance(v, datetime) else datetime.combine(v + offset, start.timetz())
    )


def _recurring_end(start: datetime, old_end: datetime | None, end: datetime, tz: tzinfo) -> datetime:
    """반복 일정의 종료만 바꿀 때: end의 날짜는 무시하고 시각만 첫 회차에 적용한다."""
    one_day = timedelta(days=1)
    if old_end is not None and old_end - start > one_day:
        # 24시간이 넘는 일정: 끝나는 날은 그대로 둔다 (자정 종료는 전날의 끝으로 본다)
        wall = _local(end, tz)
        last = _last_day_of_timed(start, old_end, tz)
        if wall.time() == time.min:
            last += one_day
        return datetime.combine(last, wall.time(), tzinfo=tz)
    # 서머타임이 있어도 회차와 시각이 어긋나지 않게 일정 자체의 시간대로 비교한다
    wall = _local(end, start.tzinfo or tz)
    new_end = datetime.combine(start.date(), wall.time(), tzinfo=wall.tzinfo)
    if new_end < start or (new_end == start and old_end == start + one_day):
        new_end += one_day  # 자정을 넘겨 끝나는 일정
    return new_end


def _reschedule(
    cal: icalendar.Calendar,
    event: icalendar.Event,
    *,
    tz: tzinfo,
    start: date | datetime | None,
    end: date | datetime | None,
    all_day: bool | None,
) -> None:
    old_start = _decoded(event, "DTSTART")
    old_end = _decoded(event, "DTEND")
    if old_start is None:
        raise EventInputError("기존 일정의 시작 시각을 알 수 없어 수정할 수 없습니다.")
    if old_end is None:
        duration = _decoded(event, "DURATION")
        if isinstance(duration, timedelta):
            old_end = old_start + duration
        elif not isinstance(old_start, datetime):
            old_end = old_start + timedelta(days=1)
    old_all_day = not isinstance(old_start, datetime)
    if all_day is not None:
        target_all_day = all_day
    elif start is not None:
        target_all_day = not isinstance(start, datetime)
    else:
        target_all_day = old_all_day
    recurring = "RRULE" in event or "RDATE" in event

    if target_all_day:
        if recurring and start is None and end is not None:
            raise EventInputError(
                "종일 반복 일정은 종료일(end)만으로 길이를 정할 수 없습니다. "
                "한 회차의 시작일(start)과 마지막 날(end)을 함께 지정하세요."
            )
        day_tz = _recurring_day_tz(old_start, tz) if recurring and isinstance(old_start, datetime) else tz
        if start is None:
            new_start: date | datetime = (
                _local(old_start, day_tz).date() if isinstance(old_start, datetime) else old_start
            )
        else:
            new_start = _local(start, tz).date() if isinstance(start, datetime) else start
        requested_start = new_start
        if recurring and start is not None and old_all_day:
            new_start = old_start  # 반복 일정의 날짜(요일) 변경은 rrule로 한다
        if end is not None:
            last_day = _local(end, tz).date() if isinstance(end, datetime) else end
            new_end: date | datetime | None = new_start + (last_day - requested_start)
        elif old_end is None:
            new_end = None
        elif old_all_day:  # 기존 길이 유지 (마지막 날 기준)
            new_end = new_start + (old_end - old_start) - timedelta(days=1)
        elif start is None:  # 시간 → 종일 전환: 원래 걸쳐 있던 날짜를 유지
            new_end = _last_day_of_timed(old_start, old_end, day_tz)
        else:
            new_end = None
        dtstart, dtend = _normalize_range(new_start, new_end, True)
        if recurring and not old_all_day:
            _recurrence_refs_to_dates(cal, event, day_tz)
    else:
        # 시간대 없는(floating) 일정: 설정 시간대로 계산하고, 시작을 바꾸지 않으면 시간대 없이 저장한다
        keep_floating = start is None and isinstance(old_start, datetime) and old_start.tzinfo is None
        if keep_floating:
            old_start = _local(old_start, tz)
            old_end = _local(old_end, tz) if old_end is not None else None
        if start is None:
            if old_all_day:
                raise EventInputError("종일 일정을 시간 일정으로 바꾸려면 시작 시각(start)을 함께 지정하세요.")
            new_start = old_start
        elif not isinstance(start, datetime):
            raise EventInputError("시간 일정의 시작은 시각이어야 합니다. 예: '2026-10-12T14:00'")
        else:
            new_start = start
            if recurring and not old_all_day:
                # 반복 일정: 시리즈의 기준 날짜는 두고 시각만 바꾼다 (날짜·요일 변경은 rrule로)
                anchor = _local(old_start, tz)
                moved = _local(start, tz)
                new_start = anchor.replace(hour=moved.hour, minute=moved.minute, second=moved.second, microsecond=0)
        if end is not None:
            if not isinstance(end, datetime):
                raise EventInputError("시간 일정의 종료는 시각이어야 합니다. 예: '2026-10-12T15:00'")
            new_end = end
            if recurring and not old_all_day:
                if start is not None:
                    new_end = new_start + (end - start)
                else:
                    new_end = _recurring_end(old_start, old_end, end, tz)
        elif old_end is not None and not old_all_day:
            new_end = new_start + (old_end - old_start)  # 기존 길이 유지
        else:
            new_end = None
        dtstart, dtend = _normalize_range(new_start, new_end, False)
        if recurring and isinstance(dtstart, datetime):
            if old_all_day:
                _recurrence_refs_to_times(cal, event, dtstart, tz)
            else:
                _shift_recurrence_refs(cal, event, dtstart - _local(old_start, tz))
        if keep_floating:
            dtstart, dtend = (_local(value, tz).replace(tzinfo=None) for value in (dtstart, dtend))

    for name in ("DTSTART", "DTEND", "DURATION"):
        if name in event:
            del event[name]
    event.add("DTSTART", dtstart)
    event.add("DTEND", dtend)


def update_event(
    cal: icalendar.Calendar,
    *,
    tz: tzinfo,
    summary: str | None = None,
    start: date | datetime | None = None,
    end: date | datetime | None = None,
    all_day: bool | None = None,
    location: str | None = None,
    description: str | None = None,
    rrule: str | None = None,
    reminder_minutes: list[int] | None = None,
) -> bytes:
    """원본(마스터) VEVENT를 수정한다. None인 필드는 그대로 둔다. 빈 문자열은 값 삭제."""
    event = master_event(cal)
    if summary is not None:
        if not summary.strip():
            raise EventInputError("제목을 빈 값으로 바꿀 수 없습니다.")
        _replace(event, "SUMMARY", summary.strip())
    if location is not None:
        _replace(event, "LOCATION", location)
    if description is not None:
        _replace(event, "DESCRIPTION", description)

    if start is not None or end is not None or all_day is not None:
        _reschedule(cal, event, tz=tz, start=start, end=end, all_day=all_day)

    _set_rrule(event, rrule)
    _set_reminders(event, reminder_minutes)

    _replace(event, "DTSTAMP", datetime.now(tz=timezone.utc))
    seq = event.get("SEQUENCE")
    try:
        next_seq = int(seq) + 1 if seq is not None else 1
    except (TypeError, ValueError):
        next_seq = 1
    _replace(event, "SEQUENCE", next_seq)
    _replace(event, "LAST-MODIFIED", datetime.now(tz=timezone.utc))
    return _finalize(cal)

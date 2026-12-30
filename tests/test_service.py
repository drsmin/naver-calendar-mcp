import unittest

import conftest  # noqa: F401
import httpx2 as httpx

from fake_caldav import FakeCalDAV
from naver_calendar_mcp.caldav import AuthenticationError, CalDAVClient, CalDAVError
from naver_calendar_mcp.config import CalDAVConfig
from naver_calendar_mcp.ical import EventInputError
from naver_calendar_mcp.service import CalendarService

URL = "https://caldav.calendar.naver.com"

WEEKLY = """BEGIN:VCALENDAR
VERSION:2.0
PRODID:-//Naver//Calendar//KO
BEGIN:VEVENT
UID:weekly-1
DTSTAMP:20261001T000000Z
DTSTART;TZID=Asia/Seoul:20261005T100000
DTEND;TZID=Asia/Seoul:20261005T110000
RRULE:FREQ=WEEKLY;BYDAY=MO
SUMMARY:주간 회의
LOCATION:본사 3층
END:VEVENT
END:VCALENDAR
"""

ALLDAY = """BEGIN:VCALENDAR
VERSION:2.0
PRODID:-//Naver//Calendar//KO
BEGIN:VEVENT
UID:allday-1
DTSTAMP:20261001T000000Z
DTSTART;VALUE=DATE:20261012
DTEND;VALUE=DATE:20261013
SUMMARY:아이 학교 재량휴업
END:VEVENT
END:VCALENDAR
"""

OLD = """BEGIN:VCALENDAR
VERSION:2.0
PRODID:-//Naver//Calendar//KO
BEGIN:VEVENT
UID:old-1
DTSTAMP:20261001T000000Z
DTSTART:20250101T010000Z
DTEND:20250101T020000Z
SUMMARY:작년 일정
END:VEVENT
END:VCALENDAR
"""


def _broken(*lines: str) -> str:
    return "\n".join(
        [
            "BEGIN:VCALENDAR",
            "VERSION:2.0",
            "PRODID:-//Naver//Calendar//KO",
            "BEGIN:VEVENT",
            "UID:broken-1",
            "DTSTAMP:20261001T000000Z",
            "SUMMARY:깨진 회의",
            *lines,
            "END:VEVENT",
            "END:VCALENDAR",
            "",
        ]
    )


_START = "DTSTART;TZID=Asia/Seoul:20261005T100000"

BROKEN = {
    "잘못된 BYDAY": _broken(_START, "RRULE:FREQ=WEEKLY;UNTIL=20270101;BYDAY=XX"),
    "DTSTART 없음": _broken(),
    "FREQ 없음": _broken(_START, "RRULE:INTERVAL=2"),
    "파싱 오류": "iCalendar가 아닌 데이터",
}


BAD_RRULES = [
    "매주 월요일",
    "INTERVAL=2",
    "FREQ=",
    "FREQ=FOO",
    "FREQ=DAILY,WEEKLY",
    "FREQ=WEEKLY;UNTIL=2026-12-31",
    "FREQ=WEEKLY;BYDAY=XX",
    "FREQ=WEEKLY;FOO=1",
    "FREQ=DAILY;INTERVAL=0",
    "FREQ=DAILY;INTERVAL=-1",
    "RRULE:INTERVAL=2",
]

GOOD_RRULES = [
    "FREQ=WEEKLY;BYDAY=MO,WE",
    "RRULE:FREQ=WEEKLY;BYDAY=MO",
    "FREQ=DAILY;COUNT=10;INTERVAL=2",  # 저장할 때 icalendar가 정렬하는 순서
    "FREQ=WEEKLY;UNTIL=20261231",
    "FREQ=WEEKLY;UNTIL=20261231T145959Z",
    "FREQ=MONTHLY;BYDAY=MO;BYSETPOS=1",
    "FREQ=MONTHLY;BYMONTHDAY=-1",
    "FREQ=YEARLY",
]


class ServiceTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.fake = FakeCalDAV()
        self.personal = self.fake.add_calendar("personal", "내 캘린더")
        self.family = self.fake.add_calendar("family", "가족", color="#FF0000")
        self.fake.add_calendar("tasks", "할 일", components=("VTODO",))
        self.shared = self.fake.add_calendar("holiday", "대한민국 공휴일", read_only=True)
        self.weekly = self.fake.add_event(self.personal, "weekly-1.ics", WEEKLY)
        self.fake.add_event(self.family, "allday-1.ics", ALLDAY)
        self.fake.add_event(self.family, "old-1.ics", OLD)
        config = CalDAVConfig(username="tester", password="app-pass", url=URL)
        self.service = CalendarService(config, CalDAVClient(config, transport=self.fake.transport()))

    async def asyncTearDown(self):
        await self.service.aclose()

    async def test_list_calendars_skips_todo_only(self):
        result = await self.service.list_calendars()
        names = [c["name"] for c in result["calendars"]]
        self.assertEqual(names, ["내 캘린더", "가족", "대한민국 공휴일"])
        holiday = result["calendars"][2]
        self.assertTrue(holiday["read_only"])
        self.assertEqual(result["calendars"][0]["calendar_id"], "/calendar/tester/personal/")

    async def test_list_events_expands_recurring_and_sorts(self):
        result = await self.service.list_events("2026-10-12", "2026-10-12")
        self.assertEqual(result["count"], 2)
        first, second = result["events"]
        self.assertEqual(first["summary"], "아이 학교 재량휴업")
        self.assertTrue(first["all_day"])
        self.assertEqual(second["summary"], "주간 회의")
        self.assertEqual(second["start"], "2026-10-12T10:00:00+09:00")
        self.assertTrue(second["recurring"])
        self.assertEqual(second["event_id"], self.weekly)
        self.assertEqual(second["calendar_name"], "내 캘린더")

    async def test_list_events_range_and_filter(self):
        result = await self.service.list_events(
            "2026-10-01", "2026-10-31", calendar_ids=["/calendar/tester/personal/"]
        )
        self.assertEqual(result["count"], 4)  # 10/5, 12, 19, 26
        result = await self.service.list_events("2026-10-01", "2026-10-31", calendar_ids=["가족"])
        self.assertEqual([e["summary"] for e in result["events"]], ["아이 학교 재량휴업"])

    async def test_server_omitting_calendar_data_uses_multiget(self):
        self.fake.omit_calendar_data = True
        result = await self.service.list_events("2026-10-12", "2026-10-12")
        self.assertEqual(result["count"], 2)

    async def test_search(self):
        result = await self.service.search_events("3층", "2026-10-01", "2026-10-15")
        self.assertEqual(result["count"], 2)
        result = await self.service.search_events("없는말", "2026-10-01", "2026-10-15")
        self.assertEqual(result["count"], 0)

    async def test_list_events_skips_broken_event(self):
        normal = await self.service.list_events("2026-10-12", "2026-10-12")
        self.assertEqual(normal["count"], 2)
        self.assertNotIn("skipped_event_ids", normal)
        for name, data in BROKEN.items():
            with self.subTest(name):
                broken = self.fake.add_event(self.personal, "broken-1.ics", data)
                result = await self.service.list_events("2026-10-12", "2026-10-12")
                self.assertEqual(result, {**normal, "skipped_event_ids": [broken]})

    async def test_search_events_skips_broken_event(self):
        normal = await self.service.search_events("회의", "2026-10-01", "2026-10-15")
        self.assertEqual(normal["count"], 2)
        self.assertNotIn("skipped_event_ids", normal)
        for name, data in BROKEN.items():
            with self.subTest(name):
                broken = self.fake.add_event(self.personal, "broken-1.ics", data)
                result = await self.service.search_events("회의", "2026-10-01", "2026-10-15")
                self.assertEqual(result, {**normal, "skipped_event_ids": [broken]})

    async def test_skipped_events_are_collected_across_calendars(self):
        first = self.fake.add_event(self.personal, "broken-1.ics", BROKEN["DTSTART 없음"])
        second = self.fake.add_event(self.family, "broken-2.ics", BROKEN["파싱 오류"])
        result = await self.service.list_events("2026-10-12", "2026-10-12")
        self.assertEqual(result["count"], 2)
        self.assertEqual(result["skipped_event_ids"], [first, second])

    async def test_auth_and_connection_errors_are_not_skipped(self):
        def unauthorized(request):
            return httpx.Response(401)

        def refused(request):
            raise httpx.ConnectError("연결 거부", request=request)

        for on_report, error in ((unauthorized, AuthenticationError), (refused, CalDAVError)):
            with self.subTest(on_report.__name__):

                def handle(request, on_report=on_report):  # 캘린더 탐색은 성공하고 일정 조회만 실패
                    return on_report(request) if request.method == "REPORT" else self.fake.handle(request)

                config = self.service.config
                service = CalendarService(config, CalDAVClient(config, transport=httpx.MockTransport(handle)))
                with self.assertRaises(error):
                    await service.list_events("2026-10-12", "2026-10-12")
                with self.assertRaises(error):
                    await service.search_events("회의", "2026-10-01", "2026-10-15")
                await service.aclose()

    async def test_create_get_update_delete(self):
        created = await self.service.create_event(
            "/calendar/tester/family/",
            "치과 예약",
            "2026-10-15T15:00",
            reminder_minutes=[60],
            location="역삼동",
        )
        event = created["event"]
        event_id = event["event_id"]
        self.assertTrue(event_id.startswith("/calendar/tester/family/"))
        self.assertEqual(event["end"], "2026-10-15T16:00:00+09:00")

        fetched = await self.service.get_event(event_id)
        self.assertEqual(fetched["summary"], "치과 예약")
        self.assertEqual(fetched["reminder_minutes"], [60])
        self.assertEqual(fetched["calendar_name"], "가족")

        updated = await self.service.update_event(event_id, start="2026-10-16T09:30", location="")
        self.assertEqual(updated["event"]["start"], "2026-10-16T09:30:00+09:00")
        self.assertEqual(updated["event"]["end"], "2026-10-16T10:30:00+09:00")
        self.assertNotIn("location", updated["event"])

        day = await self.service.list_events("2026-10-16", "2026-10-16")
        self.assertEqual([e["summary"] for e in day["events"]], ["치과 예약"])

        deleted = await self.service.delete_event(event_id)
        self.assertEqual(deleted["summary"], "치과 예약")
        day = await self.service.list_events("2026-10-16", "2026-10-16")
        self.assertEqual(day["count"], 0)

    async def test_update_recurring_end_only(self):
        updated = await self.service.update_event(self.weekly, end="2026-12-21T12:00")
        self.assertEqual(updated["event"]["start"], "2026-10-05T10:00:00+09:00")
        self.assertEqual(updated["event"]["end"], "2026-10-05T12:00:00+09:00")
        day = await self.service.list_events("2026-12-21", "2026-12-21")
        self.assertEqual(
            [(e["start"], e["end"]) for e in day["events"]],
            [("2026-12-21T10:00:00+09:00", "2026-12-21T12:00:00+09:00")],
        )

    async def test_update_recurring_to_all_day_keeps_exdate_and_moved_occurrence(self):
        moved = (
            "BEGIN:VEVENT\nUID:weekly-1\nDTSTAMP:20261001T000000Z\n"
            "RECURRENCE-ID;TZID=Asia/Seoul:20261012T100000\nDTSTART;TZID=Asia/Seoul:20261012T140000\n"
            "DTEND;TZID=Asia/Seoul:20261012T150000\nSUMMARY:주간 회의\nEND:VEVENT\nEND:VCALENDAR\n"
        )
        data = WEEKLY.replace("SUMMARY:", "EXDATE;TZID=Asia/Seoul:20261019T100000\nSUMMARY:")
        event_id = self.fake.add_event(self.personal, "weekly-1.ics", data.replace("END:VCALENDAR\n", moved))
        await self.service.update_event(event_id, all_day=True)
        result = await self.service.list_events("2026-10-01", "2026-10-31", calendar_ids=["내 캘린더"])
        self.assertEqual(
            [e["start"] for e in result["events"]], ["2026-10-05", "2026-10-12T14:00:00+09:00", "2026-10-26"]
        )

    async def test_update_recurring_all_day_end_only_leaves_event_unchanged(self):
        created = await self.service.create_event(None, "기념일", "2020-01-01", rrule="FREQ=YEARLY")
        event_id = created["event"]["event_id"]
        before = self.personal.events[event_id]
        with self.assertRaises(EventInputError) as ctx:
            await self.service.update_event(event_id, end="2026-12-25")
        self.assertIn("start", str(ctx.exception))
        self.assertEqual(self.personal.events[event_id], before)

    async def test_unusable_rrule_rejected_before_saving(self):
        before = dict(self.personal.events)
        for rrule in BAD_RRULES:
            for start in ("2026-10-05", "2026-10-05T10:00"):
                with self.subTest("생성", rrule=rrule, start=start):
                    with self.assertRaises(EventInputError) as ctx:
                        await self.service.create_event(None, "반복", start, rrule=rrule)
                    self.assertIn("FREQ=WEEKLY;BYDAY=MO", str(ctx.exception))
            with self.subTest("수정", rrule=rrule):
                with self.assertRaises(EventInputError) as ctx:
                    await self.service.update_event(self.weekly, rrule=rrule)
                self.assertIn("FREQ=WEEKLY;BYDAY=MO", str(ctx.exception))
        self.assertFalse(any(method == "PUT" for method, _ in self.fake.requests))
        self.assertEqual(self.personal.events, before)

    async def test_usable_rrule_saved_and_listed(self):
        for rrule in GOOD_RRULES:
            expected = rrule.removeprefix("RRULE:")
            for start in ("2026-10-05", "2026-10-05T10:00"):
                with self.subTest("생성", rrule=rrule, start=start):
                    created = await self.service.create_event(None, "반복", start, rrule=rrule)
                    event = created["event"]
                    self.assertEqual(event["rrule"], expected)
                    day = await self.service.list_events("2026-10-05", "2026-10-05")
                    self.assertIn(event["event_id"], [e["event_id"] for e in day["events"]])
                    self.assertNotIn("skipped_event_ids", day)
            with self.subTest("수정", rrule=rrule):
                updated = await self.service.update_event(self.weekly, rrule=rrule)
                self.assertEqual(updated["event"]["rrule"], expected)
                day = await self.service.list_events("2026-10-05", "2026-10-05")
                self.assertIn(self.weekly, [e["event_id"] for e in day["events"]])
                self.assertNotIn("skipped_event_ids", day)

    async def test_empty_rrule_clears_recurrence(self):
        updated = await self.service.update_event(self.weekly, rrule="")
        self.assertNotIn("rrule", updated["event"])
        day = await self.service.list_events("2026-10-12", "2026-10-12")
        self.assertNotIn(self.weekly, [e["event_id"] for e in day["events"]])

    async def test_update_rrule_without_dtstart_rejected(self):
        broken = self.fake.add_event(self.personal, "broken-1.ics", BROKEN["DTSTART 없음"])
        with self.assertRaises(EventInputError) as ctx:
            await self.service.update_event(broken, rrule="FREQ=DAILY")
        self.assertIn("시작 시각", str(ctx.exception))
        self.assertFalse(any(method == "PUT" for method, _ in self.fake.requests))

    async def test_create_defaults_to_first_writable_calendar(self):
        created = await self.service.create_event(None, "종일 테스트", "2026-11-01")
        self.assertEqual(created["event"]["calendar_name"], "내 캘린더")
        self.assertTrue(created["event"]["all_day"])

    async def test_read_only_calendar_rejected(self):
        with self.assertRaises(EventInputError):
            await self.service.create_event("대한민국 공휴일", "x", "2026-11-01")

    async def test_conflict_when_changed_elsewhere(self):
        res = await self.service.client.get_event(self.weekly)
        # 다른 기기에서 먼저 수정된 상황
        etag, data = self.personal.events[self.weekly]
        self.personal.events[self.weekly] = ('"changed"', data)
        with self.assertRaises(CalDAVError):
            await self.service.client.update_event(self.weekly, data.encode(), res.etag)

    async def test_bad_credentials_message(self):
        config = CalDAVConfig(username="tester", password="wrong", url=URL)
        service = CalendarService(config, CalDAVClient(config, transport=self.fake.transport()))
        with self.assertRaises(AuthenticationError) as ctx:
            await service.list_calendars()
        self.assertIn("애플리케이션 비밀번호", str(ctx.exception))

    async def test_rejects_foreign_host_event_id(self):
        with self.assertRaises(CalDAVError):
            await self.service.get_event("https://evil.example.com/steal.ics")
        self.assertFalse(any("steal" in path for _, path in self.fake.requests))

    async def test_range_validation(self):
        with self.assertRaises(EventInputError):
            await self.service.list_events("2026-10-12", "2026-10-01")
        with self.assertRaises(EventInputError):
            await self.service.list_events("2026-01-01", "2028-01-01")

    async def test_collection_and_traversal_rejected(self):
        from naver_calendar_mcp.caldav import NotFoundError

        for bad in (
            "/calendar/tester/personal/",
            "/calendar/tester/personal/../holiday/x.ics",
            "/principals/users/tester/x.ics",
        ):
            with self.assertRaises(NotFoundError, msg=bad):
                await self.service.delete_event(bad)
        self.assertFalse(any(m == "DELETE" for m, _ in self.fake.requests))


if __name__ == "__main__":
    unittest.main()

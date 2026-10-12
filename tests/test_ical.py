import unittest
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import conftest  # noqa: F401  (sys.path 설정)

from naver_calendar_mcp import ical

KST = ZoneInfo("Asia/Seoul")


class ParseWhenTests(unittest.TestCase):
    def test_date_only(self):
        self.assertEqual(ical.parse_when("2026-10-12", KST), date(2026, 10, 12))

    def test_naive_datetime_uses_timezone(self):
        value = ical.parse_when("2026-10-12T14:30", KST)
        self.assertEqual(value, datetime(2026, 10, 12, 14, 30, tzinfo=KST))

    def test_space_and_z_suffix(self):
        value = ical.parse_when("2026-10-12 05:00Z", KST)
        self.assertEqual(value.astimezone(KST).hour, 14)

    def test_invalid(self):
        with self.assertRaises(ical.EventInputError):
            ical.parse_when("내일 오후", KST)

    def test_range_bound_end_date_is_inclusive(self):
        default = datetime(2000, 1, 1, tzinfo=KST)
        end = ical.range_bound("2026-10-12", KST, default=default, end=True)
        self.assertEqual(end, datetime(2026, 10, 13, tzinfo=KST))


class BuildEventTests(unittest.TestCase):
    def test_all_day_end_is_inclusive_last_day(self):
        uid, data = ical.build_event(
            summary="휴가", start=date(2026, 10, 12), end=date(2026, 10, 14), tz=KST
        )
        ev = ical.master_event(ical.parse_calendar(data))
        self.assertEqual(ev.decoded("DTSTART"), date(2026, 10, 12))
        self.assertEqual(ev.decoded("DTEND"), date(2026, 10, 15))
        out = ical.event_to_dict(ev, tz=KST)
        self.assertTrue(out["all_day"])
        self.assertEqual(out["last_day"], "2026-10-14")
        self.assertTrue(uid.endswith("@naver-calendar-mcp"))

    def test_timed_default_one_hour_with_reminder_and_rrule(self):
        _, data = ical.build_event(
            summary="주간회의",
            start=datetime(2026, 10, 12, 10, tzinfo=KST),
            end=None,
            tz=KST,
            rrule="RRULE:FREQ=WEEKLY;BYDAY=MO",
            reminder_minutes=[10],
            location="3층",
        )
        cal = ical.parse_calendar(data)
        ev = ical.master_event(cal)
        out = ical.event_to_dict(ev, tz=KST)
        self.assertEqual(out["end"], "2026-10-12T11:00:00+09:00")
        self.assertEqual(out["rrule"], "FREQ=WEEKLY;BYDAY=MO")
        self.assertEqual(out["reminder_minutes"], [10])
        self.assertIn(b"TZID=Asia/Seoul", data)

        start = datetime(2026, 10, 1, tzinfo=KST)
        occurrences = ical.expand_events(cal, start, start + timedelta(days=31))
        self.assertEqual(len(occurrences), 3)  # 10/12, 10/19, 10/26

    def test_end_before_start_rejected(self):
        with self.assertRaises(ical.EventInputError):
            ical.build_event(
                summary="x",
                start=datetime(2026, 10, 12, 10, tzinfo=KST),
                end=datetime(2026, 10, 12, 9, tzinfo=KST),
                tz=KST,
            )

    def test_empty_summary_rejected(self):
        with self.assertRaises(ical.EventInputError):
            ical.build_event(summary=" ", start=date(2026, 10, 12), end=None, tz=KST)


class UpdateEventTests(unittest.TestCase):
    def _timed(self):
        _, data = ical.build_event(
            summary="점심",
            start=datetime(2026, 10, 12, 12, tzinfo=KST),
            end=datetime(2026, 10, 12, 13, 30, tzinfo=KST),
            tz=KST,
            location="강남",
        )
        return ical.parse_calendar(data)

    def test_move_start_keeps_duration(self):
        data = ical.update_event(self._timed(), tz=KST, start=datetime(2026, 10, 13, 18, tzinfo=KST))
        out = ical.event_to_dict(ical.master_event(ical.parse_calendar(data)), tz=KST)
        self.assertEqual(out["start"], "2026-10-13T18:00:00+09:00")
        self.assertEqual(out["end"], "2026-10-13T19:30:00+09:00")

    def test_clear_location_and_bump_sequence(self):
        data = ical.update_event(self._timed(), tz=KST, location="", summary="저녁")
        ev = ical.master_event(ical.parse_calendar(data))
        self.assertNotIn("LOCATION", ev)
        self.assertEqual(str(ev["SUMMARY"]), "저녁")
        self.assertEqual(int(ev["SEQUENCE"]), 1)

    def test_convert_to_all_day(self):
        data = ical.update_event(self._timed(), tz=KST, all_day=True)
        out = ical.event_to_dict(ical.master_event(ical.parse_calendar(data)), tz=KST)
        self.assertTrue(out["all_day"])
        self.assertEqual(out["start"], "2026-10-12")
        self.assertEqual(out["last_day"], "2026-10-12")

    def test_all_day_move_keeps_length(self):
        _, raw = ical.build_event(summary="출장", start=date(2026, 10, 12), end=date(2026, 10, 13), tz=KST)
        data = ical.update_event(ical.parse_calendar(raw), tz=KST, start=date(2026, 10, 20))
        out = ical.event_to_dict(ical.master_event(ical.parse_calendar(data)), tz=KST)
        self.assertEqual((out["start"], out["last_day"]), ("2026-10-20", "2026-10-21"))

    def test_remove_rrule_and_reminders(self):
        _, raw = ical.build_event(
            summary="r",
            start=datetime(2026, 10, 12, 9, tzinfo=KST),
            end=None,
            tz=KST,
            rrule="FREQ=DAILY",
            reminder_minutes=[5],
        )
        data = ical.update_event(ical.parse_calendar(raw), tz=KST, rrule="", reminder_minutes=[])
        ev = ical.master_event(ical.parse_calendar(data))
        self.assertNotIn("RRULE", ev)
        self.assertEqual(list(ev.walk("VALARM")), [])



class RescheduleRegressionTests(unittest.TestCase):
    """리뷰에서 발견된 일정 수정 버그 회귀 테스트."""

    def _out(self, data):
        return ical.event_to_dict(ical.master_event(ical.parse_calendar(data)), tz=KST)

    def test_redundant_all_day_false_keeps_duration(self):
        _, raw = ical.build_event(
            summary="회의",
            start=datetime(2026, 10, 12, 10, tzinfo=KST),
            end=datetime(2026, 10, 12, 11, tzinfo=KST),
            tz=KST,
        )
        data = ical.update_event(
            ical.parse_calendar(raw), tz=KST, start=datetime(2026, 10, 19, 14, tzinfo=KST), all_day=False
        )
        out = self._out(data)
        self.assertEqual((out["start"], out["end"]), ("2026-10-19T14:00:00+09:00", "2026-10-19T15:00:00+09:00"))

    def test_redundant_all_day_true_keeps_length(self):
        _, raw = ical.build_event(summary="여행", start=date(2026, 10, 12), end=date(2026, 10, 14), tz=KST)
        data = ical.update_event(ical.parse_calendar(raw), tz=KST, start=date(2026, 10, 20), all_day=True)
        out = self._out(data)
        self.assertEqual((out["start"], out["last_day"]), ("2026-10-20", "2026-10-22"))

    def test_timed_to_all_day_uses_local_date_and_midnight_end(self):
        raw = (
            "BEGIN:VCALENDAR\r\nVERSION:2.0\r\nPRODID:x\r\nBEGIN:VEVENT\r\nUID:u1\r\n"
            "DTSTAMP:20261001T000000Z\r\nDTSTART:20261012T160000Z\r\nDTEND:20261012T170000Z\r\n"
            "SUMMARY:심야\r\nEND:VEVENT\r\nEND:VCALENDAR\r\n"
        )
        out = self._out(ical.update_event(ical.parse_calendar(raw), tz=KST, all_day=True))
        self.assertEqual((out["start"], out["last_day"]), ("2026-10-13", "2026-10-13"))

        _, raw2 = ical.build_event(
            summary="야근",
            start=datetime(2026, 10, 12, 22, tzinfo=KST),
            end=datetime(2026, 10, 13, 0, tzinfo=KST),
            tz=KST,
        )
        out = self._out(ical.update_event(ical.parse_calendar(raw2), tz=KST, all_day=True))
        self.assertEqual((out["start"], out["last_day"]), ("2026-10-12", "2026-10-12"))

    def test_recurring_time_change_keeps_series_anchor_and_exdates(self):
        raw = (
            "BEGIN:VCALENDAR\r\nVERSION:2.0\r\nPRODID:x\r\nBEGIN:VEVENT\r\nUID:w1\r\n"
            "DTSTAMP:20261001T000000Z\r\nDTSTART;TZID=Asia/Seoul:20260105T090000\r\n"
            "DTEND;TZID=Asia/Seoul:20260105T100000\r\nRRULE:FREQ=WEEKLY;BYDAY=MO\r\n"
            "EXDATE;TZID=Asia/Seoul:20260112T090000\r\nSUMMARY:주간\r\nEND:VEVENT\r\nEND:VCALENDAR\r\n"
        )
        # 목록에서 본 회차(10/19)의 날짜로 '10시로 변경' 요청이 들어온 상황
        data = ical.update_event(ical.parse_calendar(raw), tz=KST, start=datetime(2026, 10, 19, 10, tzinfo=KST))
        cal = ical.parse_calendar(data)
        out = self._out(data)
        self.assertEqual(out["start"], "2026-01-05T10:00:00+09:00")
        self.assertEqual(out["end"], "2026-01-05T11:00:00+09:00")
        jan = ical.expand_events(cal, datetime(2026, 1, 1, tzinfo=KST), datetime(2026, 2, 1, tzinfo=KST))
        days = sorted(e.decoded("DTSTART").day for e in jan)
        self.assertEqual(days, [5, 19, 26])  # 1/12는 계속 제외
        self.assertTrue(all(e.decoded("DTSTART").hour == 10 for e in jan))


if __name__ == "__main__":
    unittest.main()

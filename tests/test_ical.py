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

    def _series(self, start, end, exdate, moved_id, moved_start, moved_end, rrule="FREQ=WEEKLY;BYDAY=MO"):
        """한 회차는 제외하고 한 회차는 따로 옮겨 둔 반복 일정."""
        return ical.parse_calendar(
            "BEGIN:VCALENDAR\r\nVERSION:2.0\r\nPRODID:x\r\n"
            f"BEGIN:VEVENT\r\nUID:w1\r\nDTSTAMP:20260101T000000Z\r\nDTSTART{start}\r\nDTEND{end}\r\n"
            f"RRULE:{rrule}\r\nEXDATE{exdate}\r\nSUMMARY:주간\r\nEND:VEVENT\r\n"
            f"BEGIN:VEVENT\r\nUID:w1\r\nDTSTAMP:20260101T000000Z\r\nRECURRENCE-ID{moved_id}\r\n"
            f"DTSTART{moved_start}\r\nDTEND{moved_end}\r\nSUMMARY:주간(옮김)\r\nEND:VEVENT\r\n"
            "END:VCALENDAR\r\n"
        )

    def _january(self, data):
        start = datetime(2026, 1, 1, tzinfo=KST)
        events = ical.expand_events(ical.parse_calendar(data), start, start + timedelta(days=31))
        return sorted(ical.event_to_dict(e, tz=KST)["start"] for e in events)

    def test_recurring_timed_to_all_day_keeps_exdates_and_moved_occurrence(self):
        seoul = ";TZID=Asia/Seoul:"
        moved = (f"{seoul}20260112T140000", f"{seoul}20260112T150000")
        cases = {
            "현지 시각": self._series(
                f"{seoul}20260105T100000",
                f"{seoul}20260105T110000",
                f"{seoul}20260119T100000",
                f"{seoul}20260112T100000",
                *moved,
            ),
            # 08시는 UTC로 전날 23시
            "제외한 날과 회차만 UTC": self._series(
                f"{seoul}20260105T080000",
                f"{seoul}20260105T090000",
                ":20260118T230000Z",
                ":20260111T230000Z",
                *moved,
            ),
            "모두 UTC": self._series(
                ":20260104T230000Z",
                ":20260105T000000Z",
                ":20260118T230000Z",
                ":20260111T230000Z",
                *moved,
                rrule="FREQ=WEEKLY",
            ),
        }
        for name, cal in cases.items():
            with self.subTest(name):
                data = ical.update_event(cal, tz=KST, all_day=True)
                self.assertEqual(self._january(data), ["2026-01-05", "2026-01-12T14:00:00+09:00", "2026-01-26"])

    def test_recurring_timed_to_all_day_uses_event_timezone(self):
        ny = ";TZID=America/New_York:"
        # 뉴욕 월요일 20시 = 한국 화요일 10시
        cal = self._series(
            f"{ny}20260105T200000",
            f"{ny}20260105T210000",
            f"{ny}20260119T200000",
            ":20260113T010000Z",
            f"{ny}20260112T210000",
            f"{ny}20260112T220000",
        )
        data = ical.update_event(cal, tz=KST, all_day=True)
        self.assertEqual(self._january(data), ["2026-01-05", "2026-01-13T11:00:00+09:00", "2026-01-26"])

    def test_recurring_all_day_to_timed_keeps_exdates_and_moved_occurrence(self):
        day = ";VALUE=DATE:"
        starts = {
            "현지 시각": datetime(2026, 1, 5, 8, tzinfo=KST),
            "UTC": datetime(2026, 1, 4, 23, tzinfo=ZoneInfo("UTC")),
        }
        for name, start in starts.items():
            with self.subTest(name):
                cal = self._series(
                    f"{day}20260105",
                    f"{day}20260106",
                    f"{day}20260119",
                    f"{day}20260112",
                    f"{day}20260113",
                    f"{day}20260114",
                    rrule="FREQ=WEEKLY",
                )
                data = ical.update_event(cal, tz=KST, start=start)
                self.assertEqual(
                    self._january(data), ["2026-01-05T08:00:00+09:00", "2026-01-13", "2026-01-26T08:00:00+09:00"]
                )

    def _recurring(self, start, end, rrule="FREQ=WEEKLY;BYDAY=MO", tz=KST):
        _, raw = ical.build_event(summary="반복", start=start, end=end, tz=tz, rrule=rrule)
        return ical.parse_calendar(raw)

    def test_recurring_end_only_changes_time_of_day(self):
        monday = datetime(2026, 1, 5, tzinfo=KST)
        # (기존 시작 시, 기존 길이(시간), 새 종료, 기대하는 첫 회차 종료)
        cases = [
            (10, 1, datetime(2026, 12, 21, 12, tzinfo=KST), "2026-01-05T12:00:00+09:00"),
            (10, 1, datetime(2026, 12, 21, 3, tzinfo=ZoneInfo("UTC")), "2026-01-05T12:00:00+09:00"),
            (22, 1, datetime(2026, 12, 22, 1, tzinfo=KST), "2026-01-06T01:00:00+09:00"),
            (22, 1, datetime(2026, 12, 22, 0, tzinfo=KST), "2026-01-06T00:00:00+09:00"),
            (22, 3, datetime(2026, 12, 22, 2, tzinfo=KST), "2026-01-06T02:00:00+09:00"),
            (22, 3, datetime(2026, 12, 21, 23, tzinfo=KST), "2026-01-05T23:00:00+09:00"),
            (10, 24, datetime(2026, 12, 22, 10, tzinfo=KST), "2026-01-06T10:00:00+09:00"),
            # 24시간이 넘는 일정은 끝나는 날을 유지
            (22, 36, datetime(2026, 12, 23, 12, tzinfo=KST), "2026-01-07T12:00:00+09:00"),
            (10, 38, datetime(2026, 12, 22, 23, tzinfo=KST), "2026-01-06T23:00:00+09:00"),
            (10, 37, datetime(2026, 12, 23, 0, tzinfo=KST), "2026-01-07T00:00:00+09:00"),
        ]
        for hour, length, end, expected in cases:
            with self.subTest(hour=hour, length=length, end=end):
                start = monday.replace(hour=hour)
                cal = self._recurring(start, start + timedelta(hours=length))
                out = self._out(ical.update_event(cal, tz=KST, end=end))
                self.assertEqual((out["start"], out["end"]), (start.isoformat(), expected))

    def test_recurring_end_only_same_as_start_rejected(self):
        cal = self._recurring(datetime(2026, 1, 5, 10, tzinfo=KST), datetime(2026, 1, 5, 11, tzinfo=KST))
        with self.assertRaises(ical.EventInputError):
            ical.update_event(cal, tz=KST, end=datetime(2026, 12, 21, 10, tzinfo=KST))

    def test_recurring_end_only_uses_event_timezone_across_dst(self):
        ny = ZoneInfo("America/New_York")
        cal = self._recurring(datetime(2026, 1, 5, 10, tzinfo=ny), datetime(2026, 1, 5, 11, tzinfo=ny), tz=ny)
        # 7월 회차(서머타임)의 뉴욕 12시를 한국 시각으로 넘긴 상황
        data = ical.update_event(cal, tz=KST, end=datetime(2026, 7, 7, 1, tzinfo=KST))
        ev = ical.master_event(ical.parse_calendar(data))
        self.assertEqual(ev.decoded("DTEND") - ev.decoded("DTSTART"), timedelta(hours=2))

    def test_recurring_all_day_start_and_end_change_length_only(self):
        cal = self._recurring(date(2020, 1, 1), None, "FREQ=YEARLY")
        out = self._out(ical.update_event(cal, tz=KST, start=date(2026, 12, 24), end=date(2026, 12, 25)))
        self.assertEqual((out["start"], out["last_day"]), ("2020-01-01", "2020-01-02"))

    def test_recurring_all_day_end_before_start_rejected(self):
        cal = self._recurring(date(2020, 1, 1), None, "FREQ=YEARLY")
        with self.assertRaises(ical.EventInputError):
            ical.update_event(cal, tz=KST, start=date(2026, 12, 25), end=date(2026, 12, 24))

    def test_recurring_timed_to_all_day_with_end_only_rejected(self):
        cal = self._recurring(datetime(2026, 1, 5, 10, tzinfo=KST), None)
        with self.assertRaises(ical.EventInputError):
            ical.update_event(cal, tz=KST, end=date(2026, 12, 21), all_day=True)

    def test_single_event_end_only_is_applied_as_is(self):
        _, raw = ical.build_event(summary="출장", start=datetime(2026, 1, 5, 10, tzinfo=KST), end=None, tz=KST)
        data = ical.update_event(ical.parse_calendar(raw), tz=KST, end=datetime(2026, 1, 7, 12, tzinfo=KST))
        self.assertEqual(self._out(data)["end"], "2026-01-07T12:00:00+09:00")

        _, raw = ical.build_event(summary="휴가", start=date(2026, 1, 5), end=None, tz=KST)
        data = ical.update_event(ical.parse_calendar(raw), tz=KST, end=date(2026, 1, 7))
        self.assertEqual(self._out(data)["last_day"], "2026-01-07")

    def _floating(self, end="20260105T110000"):
        """시간대 없는(floating) 반복 일정: 1/19는 제외, 1/12는 1/13 14시로 옮김."""
        return self._series(
            ":20260105T100000",
            f":{end}",
            ":20260119T100000",
            ":20260112T100000",
            ":20260113T140000",
            ":20260113T150000",
        )

    def test_floating_single_event_end_only(self):
        raw = (
            "BEGIN:VCALENDAR\r\nVERSION:2.0\r\nPRODID:x\r\nBEGIN:VEVENT\r\nUID:f1\r\n"
            "DTSTAMP:20260101T000000Z\r\nDTSTART:20260105T100000\r\nDTEND:20260105T110000\r\n"
            "SUMMARY:회의\r\nEND:VEVENT\r\nEND:VCALENDAR\r\n"
        )
        # 한국 12시를 현지 시각과 UTC로 넘긴 상황
        for end in (datetime(2026, 1, 5, 12, tzinfo=KST), datetime(2026, 1, 5, 3, tzinfo=ZoneInfo("UTC"))):
            with self.subTest(end=end):
                data = ical.update_event(ical.parse_calendar(raw), tz=KST, end=end)
                out = self._out(data)
                self.assertEqual((out["start"], out["end"]), ("2026-01-05T10:00:00+09:00", "2026-01-05T12:00:00+09:00"))
                ev = ical.master_event(ical.parse_calendar(data))
                self.assertIsNone(ev.decoded("DTSTART").tzinfo)
                self.assertIsNone(ev.decoded("DTEND").tzinfo)
        with self.assertRaises(ical.EventInputError):
            ical.update_event(ical.parse_calendar(raw), tz=KST, end=datetime(2026, 1, 5, 9, tzinfo=KST))

    def test_floating_recurring_end_only(self):
        cases = [
            ("20260105T110000", datetime(2026, 12, 21, 12, tzinfo=KST), "2026-01-05T12:00:00+09:00"),
            ("20260106T230000", datetime(2026, 12, 22, 22, tzinfo=KST), "2026-01-06T22:00:00+09:00"),
        ]
        for old_end, end, expected in cases:
            with self.subTest(old_end=old_end):
                data = ical.update_event(self._floating(old_end), tz=KST, end=end)
                out = self._out(data)
                self.assertEqual((out["start"], out["end"]), ("2026-01-05T10:00:00+09:00", expected))
                self.assertEqual(
                    self._january(data),
                    ["2026-01-05T10:00:00+09:00", "2026-01-13T14:00:00+09:00", "2026-01-26T10:00:00+09:00"],
                )

    def test_floating_recurring_redundant_all_day_false(self):
        out = self._out(ical.update_event(self._floating(), tz=KST, all_day=False))
        self.assertEqual((out["start"], out["end"]), ("2026-01-05T10:00:00+09:00", "2026-01-05T11:00:00+09:00"))

    def test_floating_recurring_time_change_keeps_exdates_and_moved_occurrence(self):
        data = ical.update_event(self._floating(), tz=KST, start=datetime(2026, 12, 21, 11, tzinfo=KST))
        self.assertEqual(
            self._january(data),
            ["2026-01-05T11:00:00+09:00", "2026-01-13T14:00:00+09:00", "2026-01-26T11:00:00+09:00"],
        )


if __name__ == "__main__":
    unittest.main()

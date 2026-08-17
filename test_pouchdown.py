"""Unit tests for PouchDown's pure logic.

Run:  python -m unittest test_pouchdown -v
"""

from __future__ import annotations

import importlib.util
import json
import sys
import tempfile
import unittest
from datetime import date, datetime, timedelta, timezone
from importlib.machinery import SourceFileLoader
from pathlib import Path

# The app ships as .pyw so double-clicking it opens the GUI with no console.
# Windows registers .pyw as a source suffix but other platforms do not, so
# load it by path rather than relying on `import pouchdown` finding it.
_APP_PATH = Path(__file__).resolve().with_name("pouchdown.pyw")
_spec = importlib.util.spec_from_loader(
    "pouchdown", SourceFileLoader("pouchdown", str(_APP_PATH))
)
pd = importlib.util.module_from_spec(_spec)
sys.modules["pouchdown"] = pd
_spec.loader.exec_module(pd)

TZ = pd.FALLBACK_EASTERN  # deterministic, no tzdata dependency
SCHEDULE = pd.parse_schedule(pd.SEED_SCHEDULE)


def utc(text: str) -> datetime:
    """Build an aware UTC datetime from 'YYYY-MM-DD HH:MM'."""
    return datetime.strptime(text, "%Y-%m-%d %H:%M").replace(tzinfo=timezone.utc)


def entry(ts: str, kind: str = "pouch", entry_id: int = 0) -> pd.Entry:
    return pd.Entry(id=entry_id, ts_utc=utc(ts), kind=kind)


class PhaseLookupTests(unittest.TestCase):
    def test_first_day_of_schedule(self):
        phase = pd.phase_for_date(SCHEDULE, date(2026, 1, 1))
        self.assertIsNotNone(phase)
        self.assertEqual(phase.name, "Phase 1")
        self.assertEqual(phase.cap, 12)
        self.assertEqual(phase.strength, "12mg")

    def test_end_date_is_inclusive_and_next_day_rolls_over(self):
        last = pd.phase_for_date(SCHEDULE, date(2026, 1, 7))
        first_of_next = pd.phase_for_date(SCHEDULE, date(2026, 1, 8))
        self.assertEqual(last.name, "Phase 1")
        self.assertEqual(last.cap, 12)
        self.assertEqual(first_of_next.name, "Phase 2")
        self.assertEqual(first_of_next.cap, 9)

    def test_strength_drop_keeps_its_own_cap(self):
        phase = pd.phase_for_date(SCHEDULE, date(2026, 1, 29))
        self.assertEqual((phase.name, phase.strength, phase.cap), ("Phase 4", "3mg", 7))

    def test_date_before_the_schedule_has_no_phase(self):
        self.assertIsNone(pd.phase_for_date(SCHEDULE, date(2025, 12, 31)))

    def test_quit_phase_is_open_ended_with_zero_cap(self):
        for day in (date(2026, 2, 19), date(2026, 12, 25), date(2030, 1, 1)):
            phase = pd.phase_for_date(SCHEDULE, day)
            self.assertEqual(phase.name, "QUIT", day)
            self.assertEqual(phase.cap, 0)
            self.assertIsNone(phase.strength)

    def test_quit_date_is_derived_from_the_schedule(self):
        self.assertEqual(pd.quit_date(SCHEDULE), date(2026, 2, 19))

    def test_every_seed_day_is_covered_with_no_gaps(self):
        day = date(2026, 1, 1)
        while day <= date(2026, 2, 19):
            self.assertIsNotNone(pd.phase_for_date(SCHEDULE, day), day)
            day += timedelta(days=1)

    def test_seed_caps_only_ever_step_down(self):
        caps = [phase.cap for phase in SCHEDULE]
        self.assertEqual(caps, sorted(caps, reverse=True))
        self.assertEqual(caps[-1], 0)


class DayBucketTests(unittest.TestCase):
    """The classic bug in this app category: pouches booked to the wrong day."""

    def test_late_evening_stays_on_the_same_local_day(self):
        # 2026-08-17 23:59 EDT == 2026-08-18 03:59 UTC
        self.assertEqual(pd.local_day(utc("2026-08-18 03:59"), TZ), date(2026, 8, 17))

    def test_just_after_midnight_starts_the_new_local_day(self):
        # 2026-08-18 00:01 EDT == 2026-08-18 04:01 UTC
        self.assertEqual(pd.local_day(utc("2026-08-18 04:01"), TZ), date(2026, 8, 18))

    def test_midnight_exactly(self):
        self.assertEqual(pd.local_day(utc("2026-08-18 04:00"), TZ), date(2026, 8, 18))

    def test_utc_midnight_is_still_the_previous_local_day(self):
        # A naive UTC-date implementation would book this to the 18th.
        self.assertEqual(pd.local_day(utc("2026-08-18 00:00"), TZ), date(2026, 8, 17))

    def test_spring_forward_night(self):
        # DST starts 2026-03-08. 04:59 UTC == 23:59 EST on the 7th.
        self.assertEqual(pd.local_day(utc("2026-03-08 04:59"), TZ), date(2026, 3, 7))
        self.assertEqual(pd.local_day(utc("2026-03-08 05:00"), TZ), date(2026, 3, 8))
        self.assertEqual(
            utc("2026-03-08 07:00").astimezone(TZ).strftime("%H:%M %Z"), "03:00 EDT"
        )

    def test_fall_back_night(self):
        # DST ends 2026-11-01. 03:59 UTC == 23:59 EDT on Oct 31.
        self.assertEqual(pd.local_day(utc("2026-11-01 03:59"), TZ), date(2026, 10, 31))
        self.assertEqual(pd.local_day(utc("2026-11-01 04:00"), TZ), date(2026, 11, 1))
        # The repeated 1:30 hour: both readings still belong to Nov 1.
        self.assertEqual(pd.local_day(utc("2026-11-01 05:30"), TZ), date(2026, 11, 1))
        self.assertEqual(pd.local_day(utc("2026-11-01 06:30"), TZ), date(2026, 11, 1))
        self.assertEqual(utc("2026-11-01 05:30").astimezone(TZ).strftime("%H:%M %Z"), "01:30 EDT")
        self.assertEqual(utc("2026-11-01 06:30").astimezone(TZ).strftime("%H:%M %Z"), "01:30 EST")

    def test_repeated_hour_round_trips_back_to_the_right_instant(self):
        for moment in ("2026-11-01 05:30", "2026-11-01 06:30"):
            with self.subTest(moment=moment):
                local = utc(moment).astimezone(TZ)
                self.assertEqual(local.astimezone(timezone.utc), utc(moment))

    def test_fallback_zone_matches_zoneinfo_when_tzdata_is_available(self):
        try:
            from zoneinfo import ZoneInfo

            real = ZoneInfo("America/New_York")
        except (ImportError, KeyError, OSError, ValueError):
            self.skipTest("no IANA tz database on this machine")
        moments = [
            "2026-03-08 04:59", "2026-03-08 07:00", "2026-08-18 03:59",
            "2026-08-18 04:01", "2026-11-01 03:59", "2026-11-01 06:30",
            "2027-01-15 12:00",
        ]
        for moment in moments:
            with self.subTest(moment=moment):
                self.assertEqual(
                    pd.local_day(utc(moment), TZ), pd.local_day(utc(moment), real)
                )

    def test_counts_bucket_across_midnight(self):
        entries = [
            entry("2026-08-18 03:30"),  # 23:30 on the 17th
            entry("2026-08-18 03:59"),  # 23:59 on the 17th
            entry("2026-08-18 04:05"),  # 00:05 on the 18th
        ]
        counts = pd.daily_counts(entries, TZ)
        self.assertEqual(counts[date(2026, 8, 17)], 2)
        self.assertEqual(counts[date(2026, 8, 18)], 1)

    def test_slips_count_toward_the_daily_total(self):
        entries = [entry("2026-10-06 16:00", "slip"), entry("2026-10-06 18:00", "slip")]
        self.assertEqual(pd.count_for_day(entries, date(2026, 10, 6), TZ), 2)


class CapColorTests(unittest.TestCase):
    def test_under_cap_is_green(self):
        self.assertEqual(pd.cap_color(0, 12), pd.GREEN)
        self.assertEqual(pd.cap_color(11, 12), pd.GREEN)

    def test_at_cap_is_amber(self):
        self.assertEqual(pd.cap_color(12, 12), pd.AMBER)

    def test_over_cap_is_red(self):
        self.assertEqual(pd.cap_color(13, 12), pd.RED)
        self.assertEqual(pd.cap_color(40, 12), pd.RED)

    def test_zero_cap_quit_day(self):
        # A clean quit day is a win, not a warning.
        self.assertEqual(pd.cap_color(0, 0), pd.GREEN)
        self.assertEqual(pd.cap_color(1, 0), pd.RED)

    def test_no_phase_is_neutral(self):
        self.assertEqual(pd.cap_color(3, None), pd.NEUTRAL)


class CountdownTests(unittest.TestCase):
    def test_days_until_next_phase(self):
        days, nxt = pd.days_until_next_phase(SCHEDULE, date(2026, 1, 1))
        self.assertEqual(days, 7)
        self.assertEqual(nxt.name, "Phase 2")

    def test_day_before_a_change(self):
        days, nxt = pd.days_until_next_phase(SCHEDULE, date(2026, 2, 18))
        self.assertEqual(days, 1)
        self.assertEqual(nxt.name, "QUIT")

    def test_no_next_phase_once_quit(self):
        self.assertIsNone(pd.days_until_next_phase(SCHEDULE, date(2026, 2, 19)))

    def test_days_until_quit_day(self):
        self.assertEqual(pd.days_between(date(2026, 1, 1), date(2026, 2, 19)), 49)
        self.assertEqual(pd.days_between(date(2026, 2, 18), date(2026, 2, 19)), 1)
        self.assertEqual(pd.days_between(date(2026, 2, 19), date(2026, 2, 19)), 0)


class QuitCounterTests(unittest.TestCase):
    QUIT = date(2026, 2, 19)

    def test_days_since_quit(self):
        self.assertEqual(pd.days_since_quit(self.QUIT, self.QUIT), 0)
        self.assertEqual(pd.days_since_quit(date(2026, 3, 1), self.QUIT), 10)

    def test_slip_does_not_reset_days_since_quit(self):
        # The whole point: a slip moves one counter, never the other.
        entries = [entry("2026-02-28 18:00", "slip")]  # 13:00 local on the 28th
        today = date(2026, 3, 6)
        self.assertEqual(pd.days_since_quit(today, self.QUIT), 15)
        self.assertEqual(
            pd.days_since_last_slip(today, self.QUIT, pd.last_slip_day(entries, TZ)), 6
        )

    def test_days_since_last_slip_uses_the_most_recent_slip(self):
        entries = [
            entry("2026-02-21 18:00", "slip"),
            entry("2026-02-26 18:00", "slip"),
        ]
        self.assertEqual(pd.last_slip_day(entries, TZ), date(2026, 2, 26))
        self.assertEqual(
            pd.days_since_last_slip(date(2026, 3, 6), self.QUIT, pd.last_slip_day(entries, TZ)),
            8,
        )

    def test_no_slips_falls_back_to_the_quit_date(self):
        self.assertEqual(
            pd.days_since_last_slip(date(2026, 3, 6), self.QUIT, pd.last_slip_day([], TZ)), 15
        )

    def test_baseline_average_uses_the_week_before_quitting(self):
        entries = []
        # Two pouches a day on each of the seven days before quit day.
        for offset in range(1, 8):
            day = self.QUIT - timedelta(days=offset)
            for hour in (14, 18):
                entries.append(
                    pd.Entry(id=0, ts_utc=datetime(day.year, day.month, day.day, hour, tzinfo=timezone.utc), kind="pouch")
                )
        self.assertAlmostEqual(pd.baseline_daily_average(entries, self.QUIT, tz=TZ), 2.0)

    def test_pouches_avoided_is_projection_minus_slips(self):
        self.assertEqual(pd.pouches_avoided(2.0, 10, 0), 20)
        self.assertEqual(pd.pouches_avoided(2.0, 10, 3), 17)
        self.assertEqual(pd.pouches_avoided(0.0, 10, 0), 0)
        self.assertEqual(pd.pouches_avoided(1.0, 5, 99), 0)  # never negative


class ScheduleLoadingTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)

    def test_missing_file_is_seeded_and_reloads_identically(self):
        path = self.dir / "schedule.json"
        phases, warning = pd.load_schedule(path)
        self.assertTrue(path.exists())
        self.assertIn("Created", warning)
        self.assertEqual(phases, SCHEDULE)
        reloaded, warning2 = pd.load_schedule(path)
        self.assertIsNone(warning2)
        self.assertEqual(reloaded, SCHEDULE)

    def test_broken_json_falls_back_to_seed_with_a_warning(self):
        path = self.dir / "schedule.json"
        path.write_text("{not json", encoding="utf-8")
        phases, warning = pd.load_schedule(path)
        self.assertEqual(phases, SCHEDULE)
        self.assertIn("not valid JSON", warning)

    def test_invalid_schedule_falls_back_to_seed_with_a_warning(self):
        path = self.dir / "schedule.json"
        path.write_text(json.dumps([{"name": "X", "start": "nope", "cap": 3}]), encoding="utf-8")
        phases, warning = pd.load_schedule(path)
        self.assertEqual(phases, SCHEDULE)
        self.assertIn("invalid", warning)

    def test_edited_json_is_the_edit_surface(self):
        path = self.dir / "schedule.json"
        path.write_text(
            json.dumps([{"name": "Custom", "start": "2026-08-17", "end": None,
                         "strength": "6mg", "cap": 4}]),
            encoding="utf-8",
        )
        phases, warning = pd.load_schedule(path)
        self.assertIsNone(warning)
        self.assertEqual(pd.phase_for_date(phases, date(2026, 9, 1)).cap, 4)

    def test_seed_file_is_written_in_the_documented_form(self):
        path = self.dir / "schedule.json"
        pd.load_schedule(path)
        raw = json.loads(path.read_text(encoding="utf-8"))
        self.assertIsInstance(raw, dict)
        self.assertIn("_readme", raw)
        self.assertIn("README", raw["_readme"])
        self.assertEqual(pd.parse_schedule(raw), SCHEDULE)

    def test_document_form_carries_a_readme_note(self):
        # JSON has no comments, so an object wrapper is how the file explains
        # itself. Both forms must parse to the same thing.
        wrapped = {"_readme": "anything at all", "phases": pd.SEED_SCHEDULE}
        self.assertEqual(pd.parse_schedule(wrapped), SCHEDULE)
        self.assertEqual(pd.parse_schedule(pd.SEED_SCHEDULE), SCHEDULE)

    def test_object_without_phases_key_is_rejected(self):
        with self.assertRaises(pd.ScheduleError):
            pd.parse_schedule({"_readme": "no phases here"})

    def test_seed_dates_are_a_generic_example_not_a_real_taper(self):
        # The committed schedule must not ship somebody's actual quit date.
        self.assertEqual(SCHEDULE[0].start, date(2026, 1, 1))
        self.assertEqual(pd.quit_date(SCHEDULE), date(2026, 2, 19))

    def test_overlapping_phases_are_rejected(self):
        with self.assertRaises(pd.ScheduleError):
            pd.parse_schedule([
                {"name": "A", "start": "2026-08-17", "end": "2026-08-23", "strength": "12mg", "cap": 12},
                {"name": "B", "start": "2026-08-20", "end": "2026-08-30", "strength": "12mg", "cap": 9},
            ])

    def test_negative_cap_is_rejected(self):
        with self.assertRaises(pd.ScheduleError):
            pd.parse_schedule([{"name": "A", "start": "2026-08-17", "end": None,
                                "strength": None, "cap": -1}])


class StoreTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.path = Path(self._tmp.name) / "pouchdown.db"
        self.store = pd.Store(self.path)
        self.addCleanup(self._tmp.cleanup)
        self.addCleanup(self.store.close)

    def test_add_and_read_back(self):
        self.store.add("pouch", utc("2026-08-18 03:30"))
        self.store.add("slip", utc("2026-10-06 16:00"))
        entries = self.store.entries()
        self.assertEqual([e.kind for e in entries], ["pouch", "slip"])
        self.assertEqual(pd.local_day(entries[0].ts_utc, TZ), date(2026, 8, 17))

    def test_unknown_kind_is_refused(self):
        with self.assertRaises(ValueError):
            self.store.add("cigarette")

    def test_undo_removes_only_todays_most_recent_entry(self):
        self.store.add("pouch", utc("2026-08-18 03:30"))  # 23:30 on the 17th
        self.store.add("pouch", utc("2026-08-18 04:05"))  # 00:05 on the 18th
        self.store.add("pouch", utc("2026-08-18 15:00"))  # 11:00 on the 18th

        removed = self.store.delete_last_of_day(date(2026, 8, 18), TZ)
        self.assertIsNotNone(removed)
        self.assertEqual(removed.ts_utc, utc("2026-08-18 15:00"))

        counts = pd.daily_counts(self.store.entries(), TZ)
        self.assertEqual(counts[date(2026, 8, 17)], 1)  # yesterday untouched
        self.assertEqual(counts[date(2026, 8, 18)], 1)

    def test_undo_with_nothing_logged_today_is_a_no_op(self):
        self.store.add("pouch", utc("2026-08-18 03:30"))
        self.assertIsNone(self.store.delete_last_of_day(date(2026, 8, 18), TZ))
        self.assertEqual(len(self.store.entries()), 1)

    def test_corrupt_database_is_set_aside_and_recreated(self):
        self.store.close()
        self.path.write_bytes(b"this is not a sqlite file, not even close" * 40)
        store = pd.Store(self.path)
        self.addCleanup(store.close)
        self.assertEqual(store.entries(), [])
        self.assertTrue(any("fresh one" in note for note in store.notes))
        self.assertTrue(list(self.path.parent.glob("pouchdown.db.corrupt-*")))
        store.add("pouch", utc("2026-08-18 15:00"))
        self.assertEqual(len(store.entries()), 1)

    def test_unreadable_timestamps_are_skipped_not_crashed_on(self):
        self.store.add("pouch", utc("2026-08-18 15:00"))
        self.store._conn.execute(
            "INSERT INTO entries (ts_utc, kind) VALUES (?, ?)", ("garbage", "pouch")
        )
        self.store._conn.commit()
        entries = self.store.entries()
        self.assertEqual(len(entries), 1)
        self.assertTrue(any("unreadable" in note for note in self.store.notes))


class ViewStateTests(unittest.TestCase):
    def test_taper_day_view(self):
        entries = [entry("2026-01-01 18:00"), entry("2026-01-01 20:00")]
        now = utc("2026-01-01 22:00").astimezone(TZ)
        view = pd.build_view(entries, SCHEDULE, now.date(), now, TZ)
        self.assertFalse(view.quit_mode)
        self.assertEqual(view.count, 2)
        self.assertEqual(view.cap, 12)
        self.assertEqual(view.color, pd.GREEN)
        self.assertEqual(view.days_to_quit, 49)
        self.assertEqual(view.next_phase[0], 7)
        self.assertEqual(len(view.strip), 7)
        self.assertEqual(view.strip[-1].day, date(2026, 1, 1))
        self.assertEqual(view.strip[0].cap, None)  # before the schedule starts

    def test_over_cap_shows_red_and_still_reports_the_truth(self):
        entries = [entry(f"2026-02-15 1{n}:00") for n in range(4)]  # 4 on a cap-2 day
        now = utc("2026-02-15 22:00").astimezone(TZ)
        view = pd.build_view(entries, SCHEDULE, now.date(), now, TZ)
        self.assertEqual((view.count, view.cap, view.color), (4, 2, pd.RED))

    def test_quit_mode_view(self):
        entries = [entry("2026-02-24 18:00", "slip")]
        now = utc("2026-03-01 18:00").astimezone(TZ)
        view = pd.build_view(entries, SCHEDULE, now.date(), now, TZ)
        self.assertTrue(view.quit_mode)
        self.assertEqual(view.days_quit, 10)
        self.assertEqual(view.days_since_slip, 5)
        self.assertEqual(view.slips_today, 0)
        self.assertIsNotNone(view.avoided)


if __name__ == "__main__":
    unittest.main(verbosity=2)

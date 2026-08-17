"""PouchDown - a nicotine pouch taper tracker.

Single-file Tkinter desktop app. Stdlib only: no pip installs, no server,
no accounts. Double-click to run.

Files kept next to this script:
    schedule.json   the taper schedule (edit this to change caps/phases)
    pouchdown.db    sqlite log of every pouch/slip, timestamps in UTC

Design rules encoded here:
  * The cap for a day comes only from the schedule. No carryover, no
    borrowing, no adjusting for yesterday.
  * Going over the cap never blocks logging. The app records truth.
  * "Today" is recomputed on every interaction, so an app left open
    overnight never books a pouch to yesterday.
  * Timestamps are stored UTC and bucketed into days in local (Eastern)
    time, because caps are human days.
"""

from __future__ import annotations

import json
import sqlite3
import sys
import traceback
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone, tzinfo
from pathlib import Path

APP_NAME = "PouchDown"
BASE_DIR = Path(__file__).resolve().parent
DB_PATH = BASE_DIR / "pouchdown.db"
SCHEDULE_PATH = BASE_DIR / "schedule.json"

SCHEDULE_README = (
    "Example taper. Replace these dates with your own - see README.md. "
    "Caps come only from this file; the first cap-0 phase is your quit day."
)

# A generic example, not anybody's real taper: nine phases stepping the cap
# down 12 -> 9 -> 7 -> 5 -> 3 -> 2 -> 1 while the strength drops 12mg -> 9mg
# -> 3mg, then quit. Written to schedule.json on first run, and used as the
# fallback when that file is missing or unreadable. Edit the JSON, not this.
SEED_SCHEDULE: list[dict] = [
    {"name": "Phase 1", "start": "2026-01-01", "end": "2026-01-07", "strength": "12mg", "cap": 12},
    {"name": "Phase 2", "start": "2026-01-08", "end": "2026-01-14", "strength": "12mg", "cap": 9},
    {"name": "Phase 3", "start": "2026-01-15", "end": "2026-01-21", "strength": "9mg", "cap": 9},
    {"name": "Phase 3b", "start": "2026-01-22", "end": "2026-01-28", "strength": "9mg", "cap": 7},
    {"name": "Phase 4", "start": "2026-01-29", "end": "2026-02-04", "strength": "3mg", "cap": 7},
    {"name": "Phase 4b", "start": "2026-02-05", "end": "2026-02-11", "strength": "3mg", "cap": 5},
    {"name": "Phase 5", "start": "2026-02-12", "end": "2026-02-14", "strength": "3mg", "cap": 3},
    {"name": "Phase 5b", "start": "2026-02-15", "end": "2026-02-16", "strength": "3mg", "cap": 2},
    {"name": "Phase 5c", "start": "2026-02-17", "end": "2026-02-18", "strength": "3mg", "cap": 1},
    {"name": "QUIT", "start": "2026-02-19", "end": None, "strength": None, "cap": 0},
]

SEED_DOCUMENT: dict = {"_readme": SCHEDULE_README, "phases": SEED_SCHEDULE}


# ---------------------------------------------------------------------------
# Time zone
# ---------------------------------------------------------------------------
# Windows ships no IANA tz database, so zoneinfo may not resolve
# "America/New_York" without the tzdata package. Zero-install is a hard
# requirement here, so a hand-rolled US Eastern (post-2007 rules) is the
# fallback and is exercised by the tests either way.

_DST_START = datetime(1, 3, 8, 2)  # second Sunday of March, 02:00 standard
_DST_END = datetime(1, 11, 1, 1)  # first Sunday of November, 02:00 daylight


def _first_sunday_on_or_after(dt: datetime) -> datetime:
    days_to_go = 6 - dt.weekday()  # Monday == 0 ... Sunday == 6
    if days_to_go:
        dt += timedelta(days=days_to_go)
    return dt


class USEastern(tzinfo):
    """US Eastern time using the rules in effect since 2007.

    Handles the two awkward hours the way PEP 495 says to: the skipped
    hour in March and the repeated hour in November are disambiguated by
    the `fold` flag, so a wall time in the repeated hour still reports the
    offset it was actually recorded at.
    """

    _STD = timedelta(hours=-5)
    _DST = timedelta(hours=-4)
    _HOUR = timedelta(hours=1)

    def utcoffset(self, dt: datetime | None) -> timedelta:
        return self._DST if self._in_dst(dt) else self._STD

    def dst(self, dt: datetime | None) -> timedelta:
        return self._HOUR if self._in_dst(dt) else timedelta(0)

    def tzname(self, dt: datetime | None) -> str:
        return "EDT" if self._in_dst(dt) else "EST"

    @staticmethod
    def _boundaries(year: int) -> tuple[datetime, datetime]:
        """Transition wall times: DST start (02:00 EST) and end (01:00 EST)."""
        return (
            _first_sunday_on_or_after(_DST_START.replace(year=year)),
            _first_sunday_on_or_after(_DST_END.replace(year=year)),
        )

    def _in_dst(self, dt: datetime | None) -> bool:
        if dt is None:
            return False
        naive = dt.replace(tzinfo=None)
        start, end = self._boundaries(naive.year)
        if start <= naive < start + self._HOUR:
            return dt.fold == 1  # wall times that never happened
        if end <= naive < end + self._HOUR:
            return dt.fold == 0  # wall times that happened twice
        return start <= naive < end

    def fromutc(self, dt: datetime) -> datetime:
        if dt.tzinfo is not self:
            raise ValueError("fromutc: dt.tzinfo is not self")
        naive_utc = dt.replace(tzinfo=None)
        start, end = self._boundaries(naive_utc.year)
        # 02:00 EST == 07:00 UTC; 02:00 EDT (== 01:00 EST) == 06:00 UTC.
        if start - self._STD <= naive_utc < end - self._STD:
            return (dt + self._DST).replace(fold=0)
        local = dt + self._STD
        _, end_wall = self._boundaries(local.year)
        naive_local = local.replace(tzinfo=None)
        fold = 1 if end_wall <= naive_local < end_wall + self._HOUR else 0
        return local.replace(fold=fold)

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return "USEastern()"


FALLBACK_EASTERN = USEastern()


def _resolve_eastern() -> tzinfo:
    try:
        from zoneinfo import ZoneInfo

        return ZoneInfo("America/New_York")
    except (ImportError, KeyError, OSError, ValueError):
        return FALLBACK_EASTERN


EASTERN: tzinfo = _resolve_eastern()


def local_now(tz: tzinfo = EASTERN) -> datetime:
    """Current instant, expressed in local (Eastern) time."""
    return datetime.now(timezone.utc).astimezone(tz)


def local_today(tz: tzinfo = EASTERN) -> date:
    """Today's calendar date, recomputed fresh on every call."""
    return local_now(tz).date()


def local_day(ts_utc: datetime, tz: tzinfo = EASTERN) -> date:
    """Local calendar day a UTC timestamp belongs to."""
    if ts_utc.tzinfo is None:
        ts_utc = ts_utc.replace(tzinfo=timezone.utc)
    return ts_utc.astimezone(tz).date()


def parse_ts(raw: str) -> datetime:
    """Parse a stored timestamp back into an aware UTC datetime."""
    text = raw.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    parsed = datetime.fromisoformat(text)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


# ---------------------------------------------------------------------------
# Schedule
# ---------------------------------------------------------------------------


class ScheduleError(ValueError):
    """Raised when schedule.json cannot be understood."""


@dataclass(frozen=True)
class Phase:
    name: str
    start: date
    end: date | None
    strength: str | None
    cap: int

    def contains(self, day: date) -> bool:
        return day >= self.start and (self.end is None or day <= self.end)


def parse_schedule(raw: object) -> list[Phase]:
    """Validate raw JSON data into a sorted, non-overlapping phase list.

    Accepts either a bare list of phases or an object with a "phases" key,
    which lets the file carry a "_readme" note next to the data - JSON has
    no comments.
    """
    if isinstance(raw, dict):
        if "phases" not in raw:
            raise ScheduleError('schedule object has no "phases" key')
        raw = raw["phases"]
    if not isinstance(raw, list) or not raw:
        raise ScheduleError("schedule must be a non-empty list of phases")

    phases: list[Phase] = []
    for index, item in enumerate(raw):
        if not isinstance(item, dict):
            raise ScheduleError(f"phase {index} is not an object")
        try:
            name = str(item["name"]).strip()
            start = date.fromisoformat(str(item["start"]))
            raw_end = item.get("end")
            end = None if raw_end in (None, "") else date.fromisoformat(str(raw_end))
            raw_strength = item.get("strength")
            strength = None if raw_strength in (None, "") else str(raw_strength)
            cap = int(item["cap"])
        except KeyError as exc:
            raise ScheduleError(f"phase {index} is missing field {exc}") from exc
        except (TypeError, ValueError) as exc:
            raise ScheduleError(f"phase {index} is invalid: {exc}") from exc

        if not name:
            raise ScheduleError(f"phase {index} has an empty name")
        if cap < 0:
            raise ScheduleError(f"phase {name!r} has a negative cap")
        if end is not None and end < start:
            raise ScheduleError(f"phase {name!r} ends before it starts")
        phases.append(Phase(name=name, start=start, end=end, strength=strength, cap=cap))

    phases.sort(key=lambda phase: phase.start)
    for current, following in zip(phases, phases[1:]):
        if current.end is None or current.end >= following.start:
            raise ScheduleError(f"phase {current.name!r} overlaps {following.name!r}")
    return phases


def load_schedule(path: Path = SCHEDULE_PATH) -> tuple[list[Phase], str | None]:
    """Load the schedule, falling back to the compiled-in seed data.

    Returns (phases, warning). The warning is None when the on-disk file
    was read cleanly.
    """
    seed = parse_schedule(SEED_SCHEDULE)

    if not path.exists():
        try:
            path.write_text(json.dumps(SEED_DOCUMENT, indent=2) + "\n", encoding="utf-8")
        except OSError as exc:
            return seed, f"Could not write {path.name} ({exc}); using built-in schedule."
        return seed, f"Created {path.name} from the built-in schedule."

    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError) as exc:
        return seed, f"Could not read {path.name} ({exc}); using built-in schedule."
    except json.JSONDecodeError as exc:
        return seed, f"{path.name} is not valid JSON ({exc}); using built-in schedule."

    try:
        return parse_schedule(raw), None
    except ScheduleError as exc:
        return seed, f"{path.name} is invalid ({exc}); using built-in schedule."


def phase_for_date(phases: list[Phase], day: date) -> Phase | None:
    """The phase covering a date, or None if the date is outside the schedule."""
    for phase in phases:
        if phase.contains(day):
            return phase
    return None


def quit_date(phases: list[Phase]) -> date | None:
    """Start of the first zero-cap phase, i.e. the quit date."""
    for phase in phases:
        if phase.cap == 0:
            return phase.start
    return None


def days_until_next_phase(phases: list[Phase], day: date) -> tuple[int, Phase] | None:
    """Days until the next phase starts, with that phase. None if on the last."""
    upcoming = [phase for phase in phases if phase.start > day]
    if not upcoming:
        return None
    nxt = min(upcoming, key=lambda phase: phase.start)
    return (nxt.start - day).days, nxt


def days_between(day: date, target: date) -> int:
    """Whole days from day to target (negative once target has passed)."""
    return (target - day).days


# ---------------------------------------------------------------------------
# Counting and colouring
# ---------------------------------------------------------------------------

GREEN = "green"
AMBER = "amber"
RED = "red"
NEUTRAL = "neutral"


def cap_color(count: int, cap: int | None) -> str:
    """Green under the cap, amber at it, red over it.

    A zero cap is quit mode: zero pouches is a good day, not a warning.
    """
    if cap is None:
        return NEUTRAL
    if cap == 0:
        return GREEN if count == 0 else RED
    if count > cap:
        return RED
    if count == cap:
        return AMBER
    return GREEN


@dataclass(frozen=True)
class Entry:
    id: int
    ts_utc: datetime
    kind: str


def daily_counts(entries: list[Entry], tz: tzinfo = EASTERN) -> dict[date, int]:
    """Total pouches (and slips - a slip is a pouch) per local day."""
    counts: dict[date, int] = {}
    for entry in entries:
        day = local_day(entry.ts_utc, tz)
        counts[day] = counts.get(day, 0) + 1
    return counts


def count_for_day(entries: list[Entry], day: date, tz: tzinfo = EASTERN) -> int:
    return daily_counts(entries, tz).get(day, 0)


def last_slip_day(entries: list[Entry], tz: tzinfo = EASTERN) -> date | None:
    days = [local_day(e.ts_utc, tz) for e in entries if e.kind == "slip"]
    return max(days) if days else None


def days_since_quit(today: date, quit_day: date) -> int:
    """Days since the quit date. Day one of quitting reads as 0."""
    return (today - quit_day).days


def days_since_last_slip(today: date, quit_day: date, slip_day: date | None) -> int:
    """Days since the last slip, or since the quit date when there are none.

    A slip never resets days_since_quit - it only shows up here.
    """
    if slip_day is None:
        return days_since_quit(today, quit_day)
    return (today - slip_day).days


def baseline_daily_average(
    entries: list[Entry], quit_day: date, window: int = 7, tz: tzinfo = EASTERN
) -> float:
    """Average pouches per day over the `window` days before quitting."""
    if window <= 0:
        return 0.0
    counts = daily_counts(entries, tz)
    total = 0
    for offset in range(1, window + 1):
        total += counts.get(quit_day - timedelta(days=offset), 0)
    return total / window


def pouches_avoided(baseline: float, days_quit: int, slips_since_quit: int) -> int:
    """Rough estimate: what the trailing average projected, minus real slips."""
    if days_quit < 0:
        return 0
    projected = round(baseline * days_quit)
    return max(0, projected - slips_since_quit)


def slips_since(entries: list[Entry], quit_day: date, tz: tzinfo = EASTERN) -> int:
    return sum(1 for e in entries if local_day(e.ts_utc, tz) >= quit_day)


# ---------------------------------------------------------------------------
# Storage
# ---------------------------------------------------------------------------

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS entries (
    id     INTEGER PRIMARY KEY AUTOINCREMENT,
    ts_utc TEXT NOT NULL,
    kind   TEXT NOT NULL CHECK (kind IN ('pouch', 'slip'))
)
"""


class Store:
    """sqlite log of pouches and slips. Every write commits immediately."""

    def __init__(self, path: Path = DB_PATH):
        self.path = path
        self.notes: list[str] = []
        self._conn = self._open()

    # -- connection -------------------------------------------------------
    def _open(self) -> sqlite3.Connection:
        conn = None
        try:
            conn = sqlite3.connect(self.path)
            self._ensure_schema(conn)
            return conn
        except sqlite3.DatabaseError as exc:
            # Close first: Windows will not rename a file sqlite still holds.
            if conn is not None:
                try:
                    conn.close()
                except sqlite3.Error:
                    pass
            self.notes.append(f"Database unusable ({exc}) - started a fresh one.")
            return self._recreate()

    @staticmethod
    def _ensure_schema(conn: sqlite3.Connection) -> None:
        conn.execute(SCHEMA_SQL)
        # Probe an actual read so a corrupt file fails here, not mid-session.
        conn.execute("SELECT COUNT(id) FROM entries").fetchone()
        conn.commit()

    def _recreate(self) -> sqlite3.Connection:
        if self.path.exists():
            stamp = local_now().strftime("%Y%m%d-%H%M%S")
            backup = self.path.with_name(f"{self.path.name}.corrupt-{stamp}")
            try:
                self.path.rename(backup)
                self.notes.append(f"Old file kept as {backup.name}.")
            except OSError as exc:
                self.notes.append(f"Could not set the old file aside ({exc}); logging to memory only.")
                conn = sqlite3.connect(":memory:")
                self._ensure_schema(conn)
                return conn
        try:
            conn = sqlite3.connect(self.path)
            self._ensure_schema(conn)
            return conn
        except sqlite3.DatabaseError as exc:
            self.notes.append(f"Still could not open the database ({exc}); logging to memory only.")
            conn = sqlite3.connect(":memory:")
            self._ensure_schema(conn)
            return conn

    def close(self) -> None:
        try:
            self._conn.close()
        except sqlite3.Error:
            pass

    # -- reads and writes -------------------------------------------------
    def add(self, kind: str, ts_utc: datetime | None = None) -> int:
        if kind not in ("pouch", "slip"):
            raise ValueError(f"unknown entry kind: {kind!r}")
        stamp = (ts_utc or datetime.now(timezone.utc)).astimezone(timezone.utc)
        cursor = self._conn.execute(
            "INSERT INTO entries (ts_utc, kind) VALUES (?, ?)",
            (stamp.isoformat(), kind),
        )
        self._conn.commit()
        return int(cursor.lastrowid)

    def entries(self) -> list[Entry]:
        rows = self._conn.execute(
            "SELECT id, ts_utc, kind FROM entries ORDER BY ts_utc, id"
        ).fetchall()
        parsed: list[Entry] = []
        skipped = 0
        for row_id, ts_raw, kind in rows:
            try:
                parsed.append(Entry(id=int(row_id), ts_utc=parse_ts(ts_raw), kind=str(kind)))
            except (TypeError, ValueError):
                skipped += 1
        if skipped:
            self.notes.append(f"Skipped {skipped} unreadable row(s).")
        return parsed

    def delete(self, entry_id: int) -> None:
        self._conn.execute("DELETE FROM entries WHERE id = ?", (entry_id,))
        self._conn.commit()

    def delete_last_of_day(self, day: date, tz: tzinfo = EASTERN) -> Entry | None:
        """Delete the most recent entry belonging to `day`. Today only, by design."""
        todays = [e for e in self.entries() if local_day(e.ts_utc, tz) == day]
        if not todays:
            return None
        newest = max(todays, key=lambda e: (e.ts_utc, e.id))
        self.delete(newest.id)
        return newest


# ---------------------------------------------------------------------------
# View model - everything the screen needs, computed fresh
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class DayCell:
    day: date
    count: int
    cap: int | None
    color: str


@dataclass(frozen=True)
class ViewState:
    today: date
    now: datetime
    phase: Phase | None
    cap: int | None
    count: int
    color: str
    quit_mode: bool
    quit_day: date | None
    days_to_quit: int | None
    next_phase: tuple[int, Phase] | None
    strip: list[DayCell]
    days_quit: int | None
    days_since_slip: int | None
    avoided: int | None
    baseline: float | None
    slips_today: int


def build_view(
    entries: list[Entry], phases: list[Phase], today: date, now: datetime, tz: tzinfo = EASTERN
) -> ViewState:
    counts = daily_counts(entries, tz)
    phase = phase_for_date(phases, today)
    cap = phase.cap if phase else None
    count = counts.get(today, 0)
    quit_day = quit_date(phases)
    quit_mode = quit_day is not None and today >= quit_day

    strip = []
    for offset in range(6, -1, -1):
        day = today - timedelta(days=offset)
        day_phase = phase_for_date(phases, day)
        day_cap = day_phase.cap if day_phase else None
        day_count = counts.get(day, 0)
        strip.append(DayCell(day, day_count, day_cap, cap_color(day_count, day_cap)))

    days_quit = slip_gap = avoided = None
    baseline = None
    if quit_mode and quit_day is not None:
        days_quit = days_since_quit(today, quit_day)
        slip_gap = days_since_last_slip(today, quit_day, last_slip_day(entries, tz))
        baseline = baseline_daily_average(entries, quit_day, tz=tz)
        avoided = pouches_avoided(baseline, days_quit, slips_since(entries, quit_day, tz))

    return ViewState(
        today=today,
        now=now,
        phase=phase,
        cap=cap,
        count=count,
        color=cap_color(count, cap),
        quit_mode=quit_mode,
        quit_day=quit_day,
        days_to_quit=None if quit_day is None else days_between(today, quit_day),
        next_phase=days_until_next_phase(phases, today),
        strip=strip,
        days_quit=days_quit,
        days_since_slip=slip_gap,
        avoided=avoided,
        baseline=baseline,
        slips_today=count if quit_mode else 0,
    )


# ---------------------------------------------------------------------------
# GUI
# ---------------------------------------------------------------------------

BG = "#12151a"
PANEL = "#1a1f27"
FG = "#e9ecf1"
MUTED = "#8b95a5"
COLORS = {
    GREEN: "#3ddc84",
    AMBER: "#ffb020",
    RED: "#ff5c5c",
    NEUTRAL: "#8b95a5",
}
REFRESH_MS = 20_000


def _report(message: str) -> None:
    """Write to stderr if there is one. Under pythonw.exe sys.stderr is None."""
    stream = sys.stderr
    if stream is None:
        return
    try:
        stream.write(message + "\n")
        stream.flush()
    except (OSError, ValueError):
        pass  # a dead or closed stream is not worth crashing over


def _fatal(message: str) -> None:
    """Surface a startup failure. With no console, a dialog is the only way."""
    _report(f"{APP_NAME}: {message}")
    if sys.platform != "win32":
        return
    try:
        import ctypes

        ctypes.windll.user32.MessageBoxW(None, message, APP_NAME, 0x10)  # MB_ICONERROR
    except (ImportError, AttributeError, OSError):
        pass


def _enable_dpi_awareness() -> None:
    """Ask Windows to stop bitmap-stretching us, so the big number stays sharp."""
    if sys.platform != "win32":
        return
    try:
        import ctypes

        ctypes.windll.shcore.SetProcessDpiAwareness(1)  # per-monitor aware
    except (ImportError, AttributeError, OSError):
        pass  # pre-8.1 Windows: the app still runs, text is just softer


def _build_gui():  # imported lazily so the logic stays importable headless
    import tkinter as tk
    from tkinter import font as tkfont
    from tkinter import messagebox

    class App(tk.Tk):
        def __init__(self, store: Store, phases: list[Phase], startup_notes: list[str]):
            super().__init__()
            self.store = store
            self.phases = phases
            self._after_id: str | None = None

            self.title(APP_NAME)
            self.configure(bg=BG)
            self.scale = self._apply_dpi_scaling()
            # Clamp to the screen: on a small monitor at high scaling the
            # ideal size would otherwise run off the bottom edge.
            width = min(self.px(640), self.winfo_screenwidth() - self.px(60))
            height = min(self.px(840), self.winfo_screenheight() - self.px(90))
            self.geometry(f"{width}x{height}")
            self.minsize(min(self.px(520), width), min(self.px(660), height))

            self.f_small = tkfont.Font(family="Segoe UI", size=10)
            self.f_body = tkfont.Font(family="Segoe UI", size=12)
            self.f_head = tkfont.Font(family="Segoe UI", size=20, weight="bold")
            self.f_huge = tkfont.Font(family="Segoe UI", size=112, weight="bold")
            self.f_button = tkfont.Font(family="Segoe UI", size=22, weight="bold")
            self.f_sub = tkfont.Font(family="Segoe UI", size=16, weight="bold")

            self._build_widgets()
            for note in startup_notes:
                self.set_status(note)
            if not startup_notes:
                self.set_status("Ready.")
            self.refresh()
            self._schedule_tick()
            self.protocol("WM_DELETE_WINDOW", self.on_close)

        # -- layout -------------------------------------------------------
        def _apply_dpi_scaling(self) -> float:
            """Match Tk's idea of a point to the real screen. Returns 1.0 at 96 DPI."""
            try:
                dpi = float(self.winfo_fpixels("1i"))
            except tk.TclError:
                return 1.0
            if dpi <= 0:
                return 1.0
            self.tk.call("tk", "scaling", dpi / 72.0)
            return dpi / 96.0

        def px(self, value: int) -> int:
            """Scale a pixel measurement for this display."""
            return max(1, int(round(value * self.scale)))

        def _label(self, parent, font, fg=FG, bg=BG, **kwargs):
            return tk.Label(parent, font=font, fg=fg, bg=bg, **kwargs)

        def _build_widgets(self) -> None:
            outer = tk.Frame(self, bg=BG, padx=self.px(24), pady=self.px(18))
            outer.pack(fill="both", expand=True)

            self.date_label = self._label(outer, self.f_body, fg=MUTED, anchor="w")
            self.date_label.pack(fill="x")

            self.phase_label = self._label(outer, self.f_head, anchor="w")
            self.phase_label.pack(fill="x", pady=(self.px(2), 0))

            self.detail_label = self._label(outer, self.f_body, fg=MUTED, anchor="w")
            self.detail_label.pack(fill="x", pady=(self.px(2), self.px(10)))

            self.count_label = self._label(outer, self.f_huge)
            self.count_label.pack(expand=True)  # soaks up spare vertical space

            self.count_caption = self._label(outer, self.f_body, fg=MUTED)
            self.count_caption.pack()

            self.remaining_label = self._label(outer, self.f_sub)
            self.remaining_label.pack(pady=(self.px(10), self.px(16)))

            self.add_button = tk.Button(
                outer,
                text="+1 pouch",
                font=self.f_button,
                command=self.on_add,
                bg="#2f6fed",
                fg="#ffffff",
                activebackground="#4b84f5",
                activeforeground="#ffffff",
                relief="flat",
                bd=0,
                height=2,
                cursor="hand2",
            )
            self.add_button.pack(fill="x")

            self.undo_button = tk.Button(
                outer,
                text="undo last",
                font=self.f_body,
                command=self.on_undo,
                bg=PANEL,
                fg=MUTED,
                activebackground="#242b36",
                activeforeground=FG,
                relief="flat",
                bd=0,
                cursor="hand2",
            )
            self.undo_button.pack(fill="x", pady=(self.px(8), self.px(18)))

            self.countdown_phase = self._label(outer, self.f_body, anchor="w")
            self.countdown_phase.pack(fill="x")
            self.countdown_quit = self._label(outer, self.f_body, anchor="w")
            self.countdown_quit.pack(fill="x", pady=(self.px(2), self.px(16)))

            strip_frame = tk.Frame(outer, bg=BG)
            strip_frame.pack(fill="x")
            self._label(strip_frame, self.f_small, fg=MUTED, text="LAST 7 DAYS", anchor="w").grid(
                row=0, column=0, columnspan=7, sticky="w", pady=(0, self.px(6))
            )
            self.strip_cells = []
            for column in range(7):
                strip_frame.columnconfigure(column, weight=1, uniform="strip")
                cell = tk.Frame(strip_frame, bg=PANEL, padx=self.px(4), pady=self.px(8))
                cell.grid(row=1, column=column, sticky="nsew", padx=self.px(2))
                day_label = self._label(cell, self.f_small, fg=MUTED, bg=PANEL)
                day_label.pack()
                value_label = self._label(cell, self.f_body, bg=PANEL)
                value_label.pack()
                self.strip_cells.append((day_label, value_label))

            self.status_label = tk.Label(
                self,
                font=self.f_small,
                fg=MUTED,
                bg=PANEL,
                anchor="w",
                padx=self.px(10),
                pady=self.px(5),
                text="",
            )
            self.status_label.pack(side="bottom", fill="x")

        # -- state --------------------------------------------------------
        def set_status(self, message: str) -> None:
            stamp = local_now().strftime("%H:%M")
            self.status_label.configure(text=f"{stamp}  {message}")

        def current_view(self) -> ViewState | None:
            try:
                entries = self.store.entries()
            except sqlite3.Error as exc:
                self.set_status(f"Could not read the log: {exc}")
                return None
            now = local_now()
            return build_view(entries, self.phases, now.date(), now)

        def refresh(self) -> None:
            view = self.current_view()
            if view is None:
                return
            self._drain_notes()

            self.date_label.configure(text=view.now.strftime("%A, %B %d, %Y").replace(" 0", " "))

            # The log button never locks: over cap, off schedule, quit mode,
            # database trouble - it always stays pressable. Recording truth
            # beats gatekeeping.
            self.add_button.configure(state="normal")
            self.undo_button.configure(state="normal")

            if view.quit_mode:
                self._render_quit(view)
            else:
                self._render_taper(view)

            for (day_label, value_label), cell in zip(self.strip_cells, view.strip):
                day_label.configure(text=cell.day.strftime("%a"))
                cap_text = "-" if cell.cap is None else str(cell.cap)
                value_label.configure(
                    text=f"{cell.count}/{cap_text}", fg=COLORS[cell.color]
                )

        def _render_taper(self, view: ViewState) -> None:
            phase = view.phase
            self.add_button.configure(text="+1 pouch")
            if phase is None:
                self.phase_label.configure(text="Off schedule", fg=MUTED)
                self.detail_label.configure(text="No phase covers today - edit schedule.json.")
            else:
                self.phase_label.configure(text=phase.name, fg=FG)
                strength = phase.strength or "none"
                self.detail_label.configure(text=f"{strength}  ·  cap {phase.cap} per day")

            self.count_label.configure(text=str(view.count), fg=COLORS[view.color])
            self.count_caption.configure(text="pouches today")

            if view.cap is None:
                self.remaining_label.configure(text="No cap for today", fg=MUTED)
            elif view.count < view.cap:
                left = view.cap - view.count
                self.remaining_label.configure(
                    text=f"{left} left under today's cap", fg=COLORS[GREEN]
                )
            elif view.count == view.cap:
                self.remaining_label.configure(text="At cap - that's the line", fg=COLORS[AMBER])
            else:
                over = view.count - view.cap
                self.remaining_label.configure(text=f"{over} over cap", fg=COLORS[RED])

            if view.next_phase is None:
                self.countdown_phase.configure(text="Last phase on the schedule.", fg=MUTED)
            else:
                days, nxt = view.next_phase
                word = "day" if days == 1 else "days"
                self.countdown_phase.configure(
                    text=f"{days} {word} until {nxt.name} (cap {nxt.cap})", fg=FG
                )

            if view.days_to_quit is None:
                self.countdown_quit.configure(text="", fg=MUTED)
            else:
                word = "day" if view.days_to_quit == 1 else "days"
                self.countdown_quit.configure(
                    text=f"{view.days_to_quit} {word} until quit day "
                    f"({view.quit_day.isoformat()})",
                    fg=MUTED,
                )

        def _render_quit(self, view: ViewState) -> None:
            self.add_button.configure(text="I used one")
            self.phase_label.configure(text="QUIT", fg=COLORS[GREEN])
            self.detail_label.configure(text="No pouches on the schedule. A slip is data, not a reset.")

            self.count_label.configure(text=str(view.days_quit), fg=COLORS[GREEN])
            self.count_caption.configure(text="days since quit date")

            today_color = COLORS[GREEN] if view.slips_today == 0 else COLORS[RED]
            slips_word = "slip" if view.slips_today == 1 else "slips"
            self.remaining_label.configure(
                text=f"{view.slips_today} {slips_word} today", fg=today_color
            )

            gap = view.days_since_slip
            gap_word = "day" if gap == 1 else "days"
            self.countdown_phase.configure(text=f"{gap} {gap_word} since last slip", fg=FG)
            self.countdown_quit.configure(
                text=f"~{view.avoided} pouches avoided (estimate, "
                f"{view.baseline:.1f}/day before quitting)",
                fg=MUTED,
            )

        def _drain_notes(self) -> None:
            while self.store.notes:
                self.set_status(self.store.notes.pop(0))

        # -- actions ------------------------------------------------------
        def on_add(self) -> None:
            view = self.current_view()
            if view is None:
                return
            kind = "slip" if view.quit_mode else "pouch"
            try:
                self.store.add(kind)
            except (sqlite3.Error, ValueError) as exc:
                self.set_status(f"Could not log it: {exc}")
                return
            self.refresh()
            self.set_status("Slip logged - keep going." if kind == "slip" else "Logged.")

        def on_undo(self) -> None:
            today = local_today()
            try:
                removed = self.store.delete_last_of_day(today)
            except sqlite3.Error as exc:
                self.set_status(f"Could not undo: {exc}")
                return
            self.refresh()
            if removed is None:
                self.set_status("Nothing logged today to undo.")
            else:
                when = removed.ts_utc.astimezone(EASTERN).strftime("%H:%M")
                self.set_status(f"Removed the {when} entry.")

        def _schedule_tick(self) -> None:
            # Catches the date rolling over while the window sits open.
            self._after_id = self.after(REFRESH_MS, self._tick)

        def _tick(self) -> None:
            self.refresh()
            self._schedule_tick()

        def on_close(self) -> None:
            if self._after_id is not None:
                self.after_cancel(self._after_id)
            self.store.close()
            self.destroy()

        def report_callback_exception(self, exc, val, tb) -> None:
            # Never print straight to stderr: under pythonw.exe there is none,
            # and crashing in the error handler loses the error.
            _report("".join(traceback.format_exception(exc, val, tb)))
            self.set_status(f"Unexpected error: {val}")
            messagebox.showerror(APP_NAME, f"Something went wrong:\n\n{val}")

    return App


def main() -> int:
    phases, warning = load_schedule()
    notes = [warning] if warning else []
    try:
        store = Store()
    except sqlite3.Error as exc:
        _fatal(f"Cannot open the database:\n\n{exc}")
        return 1
    notes.extend(store.notes)
    store.notes.clear()

    _enable_dpi_awareness()
    try:
        app_class = _build_gui()
    except ImportError as exc:  # tkinter missing from this Python
        _fatal(f"tkinter is unavailable in this Python:\n\n{exc}")
        store.close()
        return 1

    app = app_class(store, phases, notes)
    app.mainloop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

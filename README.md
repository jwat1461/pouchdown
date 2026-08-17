# PouchDown

A single-file desktop tracker for tapering off nicotine pouches against a fixed
phase schedule. Windows, Python 3.12+, stdlib only — Tkinter and sqlite3, no pip
installs, no server, no accounts.

![PouchDown](docs/screenshot.png)

## Run it

```
python pouchdown.py
```

Or double-click `pouchdown.py`. Rename it to `pouchdown.pyw` if you would rather
not have a console window tag along.

## What it does

One screen. Today's phase, strength and cap up top; today's count as the biggest
thing on the display; a full-width **+1 pouch** button underneath it.

- **The button never locks.** Over the cap, off the schedule, database trouble —
  it stays pressable. The app records what happened; it does not gatekeep.
- **Green under the cap, amber at it, red over it.** An over-cap day just shows
  red. That is the whole consequence.
- **undo last** removes the most recent entry from *today* only.
- Countdowns to the next phase change and to quit day, plus a seven-day strip of
  `count/cap` pairs so the shape of the week is visible at a glance.
- **Quit mode** switches on automatically on quit day: days since the quit date,
  days since the last slip, and an estimate of pouches avoided. The button
  becomes *I used one*. Logging a slip never resets the days-quit counter — a
  slip is data, not a reset.

## The schedule

`schedule.json` sits next to the script and is the only place caps come from.
No carryover, no borrowing, no adjusting for yesterday. It is written from the
built-in defaults on first run, and it is the edit surface — there is no
schedule editor in the UI.

```json
[
  { "name": "Phase 1", "start": "2026-08-17", "end": "2026-08-23", "strength": "12mg", "cap": 12 },
  { "name": "QUIT",    "start": "2026-10-05", "end": null,         "strength": null,   "cap": 0  }
]
```

Phases must not overlap. `end: null` means open-ended, and the first phase with
`cap: 0` is treated as quit day. If the file is missing or invalid the app falls
back to the built-in schedule and says so in the status bar.

Editing your own copy? `git update-index --skip-worktree schedule.json` keeps
local changes out of commits.

## Storage

`pouchdown.db`, a sqlite file next to the script, one row per pouch or slip:

```sql
CREATE TABLE entries (
    id     INTEGER PRIMARY KEY AUTOINCREMENT,
    ts_utc TEXT NOT NULL,
    kind   TEXT NOT NULL CHECK (kind IN ('pouch', 'slip'))
);
```

Every write commits immediately. A missing or corrupt database is set aside as
`pouchdown.db.corrupt-<timestamp>` and recreated empty, with a note in the
status bar — it never crashes and never silently discards the old file. The
database is gitignored; it is your data, not the project's.

## Time handling

Timestamps are stored in UTC and bucketed into days in local Eastern time,
because caps are human days and a pouch at 11:58pm belongs to the day you took
it. Windows ships no IANA time zone database, so the app uses `zoneinfo` when
tzdata is present and falls back to a built-in US Eastern implementation that
handles both DST transitions (including the repeated hour in November) when it
is not. "Today" is recomputed on every interaction, so an app left open
overnight never books a pouch to yesterday.

## Tests

```
python -m unittest test_pouchdown -v
```

47 tests over the pure logic: phase lookup, day bucketing across midnight and
both DST transitions, cap colouring, slip and quit counters, schedule
validation, and storage behaviour including corrupt-database recovery. The GUI
is deliberately untested.

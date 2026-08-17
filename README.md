# PouchDown

A single-file desktop tracker for tapering off nicotine pouches against a fixed
phase schedule. Windows, Python 3.12+, stdlib only — Tkinter and sqlite3, no pip
installs, no server, no accounts, no telemetry.

![PouchDown](docs/screenshot.png)

## Why it works this way

Two decisions separate this from every other counter app, and they are the whole
point. Everything else here is plumbing.

**The button never blocks.** Not at the cap, not over it, not on quit day. Going
over turns the number red and nothing else happens. A tracker that punishes
honesty gets abandoned — the moment logging the truth costs you something, you
stop logging, and a tracker you have stopped using tracks nothing. The app is
built to still be running on your worst day, because that is the day the data
matters most. It records; it does not gatekeep.

**A slip is data, not a reset.** After quit day the counter reads *days since
quit date*, and it never goes back to zero. Log a slip and a second counter —
*days since last slip* — is what resets. Nothing else moves. Thirty days with one
bad Tuesday in the middle is thirty days, not day one; the streak-reset model
tells you it was zero, which is both false and the reason people quit quitting
instead of quitting smoking. Your quit has to survive contact with a bad Tuesday.
This one is designed to.

## Run it

```
pythonw pouchdown.pyw
```

Or double-click `pouchdown.pyw` — the `.pyw` extension opens the GUI with no
console window tagging along. Pin a shortcut to the taskbar and the +1 button is
one click away, which is the only interaction speed that survives real use.

## What it does

One screen. Today's phase, strength and cap up top; today's count as the biggest
thing on the display; a full-width **+1 pouch** button underneath it.

- **Green under the cap, amber at it, red over it.** An over-cap day just shows
  red. That is the entire consequence.
- **undo last** removes the most recent entry from *today* only — for mispresses,
  not for editing history.
- Countdowns to the next phase change and to quit day, plus a seven-day strip of
  `count/cap` pairs so the shape of the week is visible at a glance.
- **Quit mode** switches on automatically on quit day: days since the quit date,
  days since the last slip, and an estimate of pouches avoided. The button
  becomes *I used one*.

## The schedule

`schedule.json` sits next to the script and is the only place caps come from. No
carryover, no borrowing, no adjusting for yesterday — yesterday going badly does
not shrink today's allowance, and yesterday going well does not inflate it.

**The dates in the committed file are a generic example.** Replace them with your
own. It is written from the built-in defaults on first run, and it is the edit
surface — there is no schedule editor in the UI, by design.

```json
{
  "_readme": "Example taper. Replace these dates with your own.",
  "phases": [
    { "name": "Phase 1", "start": "2026-01-01", "end": "2026-01-07", "strength": "12mg", "cap": 12 },
    { "name": "QUIT",    "start": "2026-02-19", "end": null,         "strength": null,   "cap": 0  }
  ]
}
```

A bare JSON array of phases works too; the object form just gives the file
somewhere to explain itself, since JSON has no comments. Phases must not
overlap, `end: null` means open-ended, and **the first phase with `cap: 0` is
your quit day** — that is how quit mode knows when to switch on. If the file is
missing or invalid the app falls back to the built-in example and says so in the
status bar rather than guessing.

Keeping your real schedule out of commits:

```
git update-index --skip-worktree schedule.json
```

Note that git then stops backing that file up. It is the one piece of state the
app cannot reconstruct, so keep a copy somewhere.

## Storage

`pouchdown.db`, a sqlite file next to the script, one row per pouch or slip:

```sql
CREATE TABLE entries (
    id     INTEGER PRIMARY KEY AUTOINCREMENT,
    ts_utc TEXT NOT NULL,
    kind   TEXT NOT NULL CHECK (kind IN ('pouch', 'slip'))
);
```

Every write commits immediately — a crash loses nothing. A missing or corrupt
database is set aside as `pouchdown.db.corrupt-<timestamp>` and recreated empty,
with a note in the status bar: it never crashes and never silently discards the
old file. The database is gitignored. It is your data, and it stays on your
machine.

## Time handling

Timestamps are stored in UTC and bucketed into days in local Eastern time,
because caps are human days and a pouch at 11:58pm belongs to the day you took
it. Windows ships no IANA time zone database, so the app uses `zoneinfo` when
tzdata is present and falls back to a built-in US Eastern implementation that
handles both DST transitions — including the repeated hour in November — when it
is not. "Today" is recomputed on every interaction, so an app left open overnight
never books a pouch to yesterday.

Change the `EASTERN` constant if you live somewhere else.

## Tests

```
python -m unittest test_pouchdown -v
```

52 tests over the pure logic: phase lookup, day bucketing across midnight and
both DST transitions, cap colouring, slip and quit counters, schedule
validation, and storage behaviour including corrupt-database recovery. The GUI
is deliberately untested.

## Licence

MIT. Take it, change the schedule, quit your own thing.

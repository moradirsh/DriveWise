# 0010: Issues and the issue page

Status: accepted (2026-12-27)

## Context
The rules (ADR 0005) answer "is anything wrong tonight?" and forget the answer
by the next night. Each BASE# item is overwritten. That left questions the
stats page couldn't answer:
- How long has this been going on?
- Did it clear, or did I just have one good trip?
- Did the repair I logged actually fix it?
- Under what conditions does it happen?

The first real flag made this concrete: cylinder 1 misfired on 4 of 5 trips.
The trip totals said *that* it misfires, not *when*. Cold or warm, idle or
under load: that is what separates a coil or a plug from fuelling or an air leak.

I considered a per-trip drill-down page (the full trace of one drive). It's
the wrong starting point. On a normal day I don't care about any single trip.
When something is flagged, I care about the problem, and trips are its evidence.

## Decision
**1. Issue records, written by the nightly baseline run.**
`baseline.update_issues()` is a pure function. Per metric:
- **Opens** the first night the metric is flagged. SK
  `ISSUE#<metric>#<opened>`, so a problem that comes back later is a new issue.
- **Updates** on every flagged night: latest flags, every flag type seen, and
  `since`.
- **Closes** once the metric has been ok on runs `CLOSE_AFTER_DAYS` (2)
  calendar days apart, i.e. 3 nightly runs. Using calendar days means extra
  manual runs on the same day can't close an issue early.
- Nights with too little data neither extend nor close an issue.

Closed issues are kept: they're the history of what went wrong and what fixed it.

Every flag now carries `since`: the start of the earliest trip behind it.
- `shift`: the first of the last 3 trips.
- `repeat_cylinder`: the first of the last 5 trips with a misfire on that cylinder.
- `trend`: the start of the trend window.
- `unusual_trip` and `out_of_range`: the trip itself.

So an issue says how far back the evidence goes, not just when the rules
noticed. Flag types and thresholds are unchanged, so `RULES_VERSION` stays at 2.

**2. Misfire events, recorded at ingest** (`SUMMARY_VERSION` 5). Each time a
cylinder's counter goes up, the trip records:
- seconds since start;
- coolant temperature, RPM, speed and engine load;
- driving state: idle, steady, accelerating or slowing down.

It's capped at 100 events per trip and stored on the TRIP item. No new S3
output and no raw trace storage.

The counters are read every few seconds, so this is "around the time", not
exact. Misfires counted before a recording started land on its first reading.

**3. The issue page** (`?k=...&v=<car>&i=<metric>`), linked from an Issues list
at the top of the stats page. The list shows open issues plus those closed in
the last 30 days. The page contains:
- **What the rules see:** tonight's sentence and the metric's chart, with the
  issue period shaded and service log lines.
- **Explanation:** the latest report's finding for that metric, if there is one.
- **Conditions:**
  - for misfires, a breakdown of the events (engine temperature, driving state,
    RPM, load, minutes since start), with a sentence only when one bucket holds
    at least 60%;
  - for everything else, the same sensor in its other driving windows (fuel
    trim at idle vs cruise vs highway).
- **Before and after:** for each service log note since the issue started, the
  last 5 trips before vs every trip after. Trips on the note's own day are left
  out, since a note has no time of day.
- **Trips since it started:** a table, with outliers in red.

Every number on the page is computed from stored data; only the explanation
comes from Claude ("rules detect, AI explains"). The page needs no JavaScript.

## Consequences
- No new AWS resources or permissions. The baseline Lambda already had
  `Query` and `BatchWriteItem` on the table; the stats Lambda already had
  `Query`.
- After deploying, `./reprocess.sh <car>` fills in misfire events for old
  trips (raw CSVs are kept, so nothing is lost). The first baseline run opens
  issues for whatever is flagged that night, with `since` going back to the
  evidence.
- Issue pages are generic, so a new kind of problem gets one on day one. A
  problem type gets an extra section only once there's a real case that needs
  it, the way misfires did.
- The fire drill now also checks that the Issues list shows and that the issue
  page loads.

## Update: fix attempts, verification and the Issues page
The issue page answered "what's wrong", but not "did my repair work". Any note
logged while an issue was open could have counted as a fix, but then an oil
change would read as the thing that fixed a misfire.

- **Fix tags.** On the upload link, the note form shows one checkbox per open
  issue ("This is a fix attempt for: Cylinder 1 misfires"). The note's JSON
  keeps the ticked metric names in `fixes`; unknown names are dropped. I
  decide what a fix is, not a keyword match and not the model: I did the work,
  so I know, and an AI guess shouldn't decide an issue's status. An open
  issue's page (upload link only) also has a "Tried something?" box: the same
  note with that issue already ticked, which then returns to the issue page.
  Only that page's CSP allows a form post back to itself (`form-action 'self'`);
  the view link keeps `form-action 'none'`.
- **Verification** (`stats.verification`). The latest fix note for an issue
  starts it. Every trip after the note's day is clean or not:
  - misfires: no misfire on any cylinder;
  - other metrics: inside tonight's normal range (no range yet: "can be
    checked once this metric has a normal range").

  States: verifying (n of 5 clean in a row), verified (5 clean in a row), not
  confirmed (a bad trip after the note; the streak restarts). This is
  deliberately stricter than closing: the misfire rule stops firing at 2 of 5
  trips, so an issue can close while a cylinder still misfires sometimes. When
  the cylinder that misfires most changes after the note, the page says so,
  since after a coil swap that is the diagnosis.
- **Resolved vs cleared.** A closed issue with a fix note dated between its
  evidence start and its close reads "Resolved: resolved after <note>"; with
  none, "Cleared: cleared on its own". "After" is timing, not proof; the
  verification is the evidence.
- **Issues page** (`&p=issues`): open issues with how each fix is going, then
  every closed issue, newest first (nothing ages out). Rows link to the exact
  issue (`&i=<metric>&o=<opened>`), so older issues of the same metric stay
  reachable. The main page keeps one line ("⚠ 1 open issue: ... →") instead of a
  list.
- **Email.** Each finding gets a "Details:" link to its issue page, plus one
  link to the Issues page.

Still no new AWS resources or permissions: verification is computed when the
page is built, from the trips and notes it already reads.

Later (ADR 0011): the checkbox pre-ticks when the note's words match the issue
("coil" for misfires). It's a fixed word list, shown before saving, and a box
I've touched stays as I left it, so the decision is still mine.

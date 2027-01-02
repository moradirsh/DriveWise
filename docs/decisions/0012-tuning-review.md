# 0012: A monthly tuning review: Claude proposes, code backtests, I decide

Status: accepted (2027-01-01)

## Context
The rules (ADR 0005) learn each car's normal range from its own trips, but
the settings around them are fixed in code: each metric's floor (the smallest
change worth flagging) and the misfire rule's "3 of the last 5 trips". I
picked those from 17 drives in November. Since then:
- coolant flagged after one cold drive and cleared by itself;
- charging voltage and coolant turned out to follow the outside temperature
  (about 0.37 V and 2 °C per 10 °C);
- the misfire rule caught cylinder 1 and then stopped firing while the
  cylinder still misfired on 2 of 5 trips.

Whether a setting is too tight or too loose is a question about the history,
and I wasn't going to keep re-reading 50+ trips by hand. But letting a model
change the rules would break the reason they can be trusted: a threshold
learned from a car that's already developing a fault calls that fault normal.

## Decision
**1. Only bounded settings can change.** `baseline.tunable()` lists them:
- each drift metric's floor, between 0.5x and 3x the value written in code;
- the misfire rule's trips needed, 2 to 4 of 5.

Fixed safety limits (coolant ≤ 105 °C, voltage 12.6-15 V, and so on), the
limits-only metrics and the rule shapes can't be tuned at all.
`clean_tuning()` enforces this everywhere a setting is read or written.

**2. Code gathers the facts** (`tuning.facts`). For each tunable metric:
- the current setting and its allowed range;
- the normal range, and whether the floor or the spread sets the threshold;
- the rules replayed trip by trip over the whole history: trips flagged, by
  flag type, and one-trip flags (flagged after one trip, fine after the next,
  most likely noise);
- past issues and how they ended (open, resolved after a fix, cleared on its own);
- correlation with the outside temperature and the change per 10 °C.

Plus driving by month (trips, km, median warm-up, median outside temperature)
and the service log.

**3. Claude proposes** (`tuning.review`). One call with a JSON schema: up to
3 proposals (metric, setting, value, reason with numbers from the facts), up
to 3 insights (patterns the rules don't judge, never a fault), and a short
summary. The prompt says no change is a good answer, and never to loosen a
metric in a way that would hide an issue that was open or needed a fix.
`tuning.validate` drops anything outside the bounds, duplicates and non-changes,
and the page says how many were dropped.

**4. Code backtests each proposal** (`tuning.backtest`). It replays the rules
with the proposed value and compares with today's:
- trips flagged;
- one-trip flags;
- whether every past issue would still have been caught.

If a real issue (open, or closed after a fix) would have been missed, the
proposal carries a warning. The model never computes these numbers.

**5. I decide** on the Tuning page (`&p=tuning`). Each proposal has Accept and
Dismiss buttons (upload link only). Accepting writes the value to
`config/vehicle_id=<id>/tuning.json` after checking the bounds again, and logs
from, to, when and why. The nightly baseline reads that file, so a change
takes effect at the next run. Every tuned setting has a Reset button, and
results computed with a tuned setting carry `tuned` (the chart card says
"Tuned: floor 4"). The view link shows the same page read-only.

**6. When it runs.** On the 1st of each month at 12:00 UTC (an EventBridge
rule invokes the stats Lambda with `{"tuning_review": true}`; a Function URL
request always has `requestContext`, so that path can't be reached from the
internet), and on demand from the page, which counts against the daily cap of
AI calls. No review runs with fewer than 15 trips. The Sunday digest says how
many proposals are waiting and repeats the insights of a review from that week.

## Alternatives considered
- **Let the model set thresholds directly.** Rejected: see Context. The model
  is good at reading a summary of behaviour and suggesting what to try; it
  shouldn't be the thing that decides what counts as a fault.
- **Tune automatically by a fixed rule** (for example raise a floor after 3
  one-trip flags). Predictable, but it can't weigh the rest of the picture: a
  metric with one-trip flags that also had a real issue resolved by a fix
  should not be loosened. The backtest makes the model's suggestion checkable
  instead of trusting either side blindly.
- **Temperature-aware normal ranges.** The review reports the temperature
  effect and can suggest a wider floor, but learning a band per temperature
  needs a summer and a winter of data. Revisit in spring.

## Consequences
- The baseline Lambda can now read `config/*` (GetObject, plus ListBucket on
  that prefix). The stats Lambda can write `config/*` and `advice/*`. The
  report Lambda can read only `advice/vehicle_id=*/tuning/*`. One new
  EventBridge rule (free), created only with the Anthropic API provider.
- Reads of files that may not exist list the exact key first. With ListBucket
  limited to prefixes, a GET on a missing key returns 403, not 404, so the
  error alone can't tell "missing" from "not allowed".
- `RULES_VERSION` stays at 2: the rule shapes are unchanged, and a tuned
  result says so itself.
- Cost: one call a month per car, plus any I run by hand (cents each).
- With only two months of drives, early reviews will mostly say there isn't
  enough evidence. That's the right answer; the review gets useful once the
  history covers a season.
- The evals gained three tuning cases: noisy coolant (should propose a
  coolant change), a short history (should propose at most one), and the
  misfire story (nothing that hides a real issue). The checks are the same
  kind as the others: numbers from the facts, proposals inside the bounds, no
  invented specifics.

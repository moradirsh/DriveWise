# 0011: AI on the stats page, and evals for everything Claude writes

Status: accepted (2027-01-01)

## Context
Claude already wrote the nightly report (ADR 0006). Two gaps showed up once
issues and fix verification existed (ADR 0010):
- An issue page showed the evidence and how a fix went, but not what to do
  next. After my coil swap didn't clear cylinder 1, the useful question was
  "so what does that rule out, and what do I check now?", and the last report
  was written before the swap.
- Questions the page doesn't answer directly ("is cylinder 4 getting worse?",
  "did anything change after the oil change?") meant scrolling charts or
  writing a script.

And I had no way to tell whether a prompt change made the reports better or
worse, other than reading them.

## Decision
**1. Next step on the issue page** (`ai.next_step`). A "Suggest next step"
button on an open issue's page (upload link only). Claude gets the same
evidence the page shows, as JSON (`ai.evidence`): the flags, since when, the
misfire conditions or the normal range, fix attempts and the verification
sentence, the outside-temperature note, and the latest report's explanation.
It writes one diagnostic step, cheapest first, with what each result would
mean. The text is saved to `advice/vehicle_id=<id>/next/<metric>_<opened>.json`
with a fingerprint of the evidence (status, flags, fix attempts,
verification). Both links show the saved text; when the fingerprint no longer
matches, the page says it was written before the latest evidence. It doesn't
regenerate on its own: every call is one I asked for.

**2. Ask your car** (`&p=ask`, `ai.ask`; removed, see the update at the end). A question box (upload link only)
and the last 10 answers. Claude gets six read-only tools over data the page
already loads: the metric list with tonight's status, one metric's per-trip
values (with outside temperature and speed), misfires by cylinder and
condition, issues, the service log, and driving stats. It's a manual tool
loop, capped at 6 rounds, with strict tool schemas (the metric is an enum, so
it can't ask for a sensor that doesn't exist) and at most 120 rows per tool
result. The model never sees raw CSVs, and there is no tool that writes
anything. Answers are saved under `advice/vehicle_id=<id>/ask/`.

**3. Pre-ticking the fix box.** When I type a service note, a checkbox for an
open issue is ticked if the note's words match that issue (`FIX_HINTS`:
"coil" or "plug" for misfires, "thermostat" for coolant, and so on). This is a
keyword list, not the model, and it's only a suggestion: I see the tick before
saving, and a box I've touched is left alone. ADR 0010's rule stands: I decide
what a fix is.

**4. Evals** (`evals/`). Every case runs through the real code path with the
real model (report: `report.handler.explain`; next step and Ask: `ai.py`) and
is graded by deterministic checks, not by another model:
- **Numbers grounded:** every number in the output appears in what the model
  was given (payload, tool results, system prompt), within rounding, or is the
  difference of two of them. Small counts and dates are allowed.
- **No invented specifics:** no bulletin numbers, recalls or part numbers.
- **Calibrated:** no "has failed", "definitely".
- **Reports:** the model wrote every finding (none filled in by the rules),
  out-of-range findings say to get it checked, and a flag on a day hotter or
  colder than the learned range mentions the weather without dismissing the flag.
- **Next step:** refers to the logged fix, says it looks solved once verified,
  plain text, short.
- **Ask:** uses the expected tool, mentions the expected fact, and says plainly
  when the data can't answer (fuel economy, oil pressure).

The cases: 10 rule-result sets, 4 issue states and 6 questions, over a
synthetic car (`evals/data.py`), so no private drive data is needed. The checks
themselves are unit-tested offline on good and bad answers
(`tests/unit/test_eval_checks.py`). `--dry-run` builds every input for free.

**Limits.** Each AI call counts against a per-vehicle daily cap (10,
`ai.DAILY_LIMIT`), stored as a small counter object under `advice/`. Only the
upload link can call the model; the view link (the one in emails) can read
saved answers but never triggers a call.

**Model.** Claude Opus 5.5, the same model as the reports, with the same
server-side refusal fallback and medium effort.

## Alternatives considered
- **Regenerate the next step automatically when the evidence changes.**
  Rejected: that's a model call on a page load, which a view link could
  trigger. The stale label gives the same information for free.
- **Give Ask a SQL-like "query anything" tool.** More flexible, but then the
  model picks fields and filters I haven't checked. Six narrow tools over data
  the page already validates are easier to test and can't leak anything the
  page doesn't show.
- **A model as the eval judge.** Fine for tone, weak for "is this number
  real". The failure I care about most, an explanation adding numbers of its
  own, is checkable with a regex and a set lookup, so I check it that way.

## Consequences
- StatsFn can now read the Anthropic key (`ssm:GetParameter` on that one
  parameter) and write under `advice/` (nothing else new). Its timeout is 120 s
  (from 15) because an Ask with a few lookups takes up to a minute; memory is
  512 MB for the SDK. Page loads don't import the SDK.
- With `-c llm_provider=bedrock` the page's AI features are off (no key, no
  env vars); reports still work.
- Cost (my estimate, billed by Anthropic, not AWS): a next step is one call,
  a few cents; an Ask is 2-4 calls, up to about 20 cents. The cap bounds a
  bad day at 10 calls, about $2. A full eval run is roughly a dollar, run by
  hand when I change a prompt or the model.
- Nothing decides a flag or an issue's status. The rules still own that; the
  new features only explain and suggest.

## Update: Ask removed, replaced by the tuning review
I took "Ask your car" out the same day. It was the most expensive feature per
use and the least useful: the page already answers most questions, and the
ones it doesn't were better served by AI looking at how the rules behave than
by a chat box. Its page, tools, storage, tests and eval cases are gone. In its
place, Claude reviews the rules once a month and proposes setting changes that
I accept or reject (ADR 0012). The next-step card, the fix-box pre-tick and
the evals stay; the evals now cover reports, next steps and tuning reviews.

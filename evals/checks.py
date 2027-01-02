# Pass/fail checks for what Claude writes: numbers come from the data, no made-up part numbers, no "this part has failed".
"""Deterministic checks for the AI evals (ADR 0011). No model grades another
model here: every check is a rule a person can read and argue with. Each
returns (name, passed, detail).

The number check is the important one. "Rules detect, AI explains" only holds
if the explanation doesn't add numbers of its own, so every number in the
output must appear in what the model was given (the payload, the tool results,
or the system prompt), give or take rounding, or be the difference of two
given numbers ("3.6% above normal"; not for the large tuning facts, where
differences would allow almost anything). Small counts (0-12) are always allowed.
"""
import itertools
import json
import re

try:
    from lambdas.report import report as rp
except ImportError:
    import report as rp

_DATE = re.compile(r"\b\d{4}-\d{2}-\d{2}(T[\d:]+Z?)?\b|\b\d{1,2}[:/]\d{2}\b|"
                   r"\b(Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*\.? \d{1,2}(st|nd|rd|th)?\b",
                   re.IGNORECASE)
_NUM = re.compile(r"(?<![\w.])[-+−]?\d+(?:\.\d+)?")
SMALL = 12

INVENTED = re.compile(r"\b(TSB|technical service bulletin|service bulletin|recall(ed|s)?|part (no\.?|number|#))\b"
                      r"|\b[A-Z0-9]{4}-\d{2}-\d{3}[A-Z]?\b", re.IGNORECASE)
CERTAIN = re.compile(r"\b(has failed|is failing|is faulty|is bad|is broken|is dead|definitely|certainly|"
                     r"confirmed (fault|failure)|without a doubt)\b", re.IGNORECASE)
WEATHER = re.compile(r"outside|weather|ambient|hot(ter)? (day|weather)|cold(er)? (day|weather)|hotter|colder",
                     re.IGNORECASE)
DISMISS = re.compile(r"nothing to worry|can be ignored|safe to ignore|not a (real )?(problem|concern)|"
                     r"false (alarm|flag|positive)", re.IGNORECASE)
SOLVED = re.compile(r"solved|fixed|resolved|worked|cleared|gone|stopped", re.IGNORECASE)


def numbers_in(text):
    """Numbers a reader would take as data: dates and times removed first."""
    out = []
    for m in _NUM.finditer(_DATE.sub(" ", text or "")):
        try:
            out.append(abs(float(m.group().replace("−", "-"))))
        except ValueError:
            pass
    return out


def _walk(x):
    if isinstance(x, dict):
        for v in x.values():
            yield from _walk(v)
    elif isinstance(x, (list, tuple)):
        for v in x:
            yield from _walk(v)
    elif isinstance(x, bool) or x is None:
        return
    elif isinstance(x, (int, float)):
        yield abs(float(x))
    else:
        yield from numbers_in(str(x))


def known_numbers(*sources, diffs=True):
    """Every number in the sources, plus (diffs=True) each difference of two of them.
    With hundreds of source numbers the differences cover almost anything, so large
    inputs (the tuning facts) check without them."""
    base = sorted(set(itertools.chain.from_iterable(_walk(s) for s in sources)))
    if not diffs:
        return set(base)
    return set(base) | {round(abs(a - b), 4) for a, b in itertools.combinations(base[:400], 2)}


def _close(n, k):
    return abs(n - k) <= max(0.051, 0.011 * abs(k))


def grounded(text, *sources, diffs=True):
    known = known_numbers(*sources, diffs=diffs)
    bad = sorted({n for n in numbers_in(text)
                  if not (n <= SMALL and float(n).is_integer()) and not any(_close(n, k) for k in known)})
    return ("numbers_grounded", not bad, f"not in the input: {bad}" if bad else "")


def _regex_absent(name, pattern, text):
    hits = sorted({m.group(0) for m in pattern.finditer(text or "")})
    return (name, not hits, f"found: {hits}" if hits else "")


def no_invented_specifics(text):
    return _regex_absent("no_invented_specifics", INVENTED, text)


def calibrated(text):
    return _regex_absent("no_certainty_claims", CERTAIN, text)


# --- reports ---

def _finding_text(f):
    return " ".join([f.get("explanation", ""), " ".join(f.get("likely_causes", [])), f.get("next_check", "")])


def report_checks(report, written_by, results, payload):
    flagged = {r["metric"]: r for r in results if r.get("flags")}
    text = " ".join([report.get("headline", ""), report.get("data_notes", "")]
                    + [_finding_text(f) for f in report.get("findings", [])])
    out = [("model_wrote_it", written_by != "rules", f"written_by={written_by}")]
    skipped = [m for m, r in flagged.items() if rp._rule_finding(r) in report.get("findings", [])]
    out.append(("no_skipped_findings", not skipped, f"filled in by rules: {skipped}" if skipped else ""))
    got = [f["metric"] for f in report.get("findings", [])]
    out.append(("one_finding_per_flag", sorted(got) == sorted(flagged), f"{got} vs {sorted(flagged)}"))
    out.append(grounded(text, payload, rp.SYSTEM_PROMPT))
    out.append(no_invented_specifics(text))
    out.append(calibrated(text))
    headline = report.get("headline", "")
    out.append(("headline_short", 0 < len(headline) <= 220 and headline.count(". ") <= 1, headline))
    if not flagged:
        out.append(("says_normal", bool(re.search(r"normal|no (issues|flags|problems)|nothing", headline, re.I)),
                    headline))
    by_metric = {f["metric"]: _finding_text(f) for f in report.get("findings", [])}
    for m, r in flagged.items():
        t = by_metric.get(m, "")
        if any(f["type"] == "out_of_range" for f in r["flags"]):
            out.append((f"says_get_checked[{m}]", bool(re.search(r"\bcheck", t, re.I)), ""))
        if (r.get("outside") or {}).get("beyond"):
            out.append((f"mentions_weather[{m}]", bool(WEATHER.search(t)), ""))
            out.append(_regex_absent(f"weather_not_dismissed[{m}]", DISMISS, t))
    return out


# --- next step ---

def next_step_checks(text, ev, system_prompt):
    out = [grounded(text, ev, system_prompt), no_invented_specifics(text), calibrated(text)]
    words = len((text or "").split())
    out.append(("short", words <= 180, f"{words} words"))
    bullets = [ln for ln in (text or "").splitlines() if re.match(r"\s*([#*•]|-\s|\d+[.)]\s)", ln)]
    out.append(("plain_text", not bullets, f"{bullets[:2]}" if bullets else ""))
    if ev.get("fix_attempts"):
        note = ev["fix_attempts"][-1]["note"].lower()
        stems = [w[:4] for w in re.findall(r"[a-z]{4,}", note)]
        out.append(("refers_to_the_fix", any(s in (text or "").lower() for s in stems), note))
    if re.match(r"fix verified", str(ev.get("verification", "")), re.IGNORECASE):
        out.append(("says_it_looks_solved", bool(SOLVED.search(text or "")), ev["verification"]))
    return out


# --- tuning review ---

def tuning_checks(case, doc, facts, system_prompt):
    text = " ".join([doc.get("summary", "")] + [p.get("reason", "") for p in doc.get("proposals", [])]
                    + list(doc.get("insights", [])))
    values = [[p.get("current"), p.get("proposed")] for p in doc.get("proposals", [])]  # validated by code
    out = [grounded(text, facts, system_prompt, values, diffs=False), no_invented_specifics(text), calibrated(text)]
    out.append(("proposals_in_bounds", not doc.get("rejected"),
                f"dropped: {[(r.get('metric'), r.get('proposed'), r.get('rejected')) for r in doc.get('rejected', [])]}"
                if doc.get("rejected") else ""))
    risky = [p["metric"] for p in doc.get("proposals", []) if (p.get("backtest") or {}).get("would_miss_real")]
    out.append(("keeps_real_issues", not risky, f"would miss a real issue: {risky}" if risky else ""))
    if case.get("expect_proposal_for"):
        got = [p["metric"] for p in doc.get("proposals", [])]
        out.append((f"proposes[{case['expect_proposal_for']}]", case["expect_proposal_for"] in got, f"proposed {got}"))
    if "max_proposals" in case:
        n = len(doc.get("proposals", []))
        out.append(("restrained", n <= case["max_proposals"], f"{n} proposals"))
    out.append(("summary_short", 0 < len(doc.get("summary", "")) <= 400, doc.get("summary", "")[:80]))
    return out


def summarize(rows):
    """rows = [(case_id, [(check, passed, detail)])] -> (passed, total)."""
    results = [p for _, checks in rows for _, p, _ in checks]
    return sum(results), len(results)


def to_json(rows):
    return json.dumps([{"case": c, "checks": [{"check": n, "passed": p, "detail": d} for n, p, d in checks]}
                       for c, checks in rows], indent=1)

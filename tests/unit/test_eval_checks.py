# Tests the eval checks offline on hand-written good and bad answers, and that every eval case builds a valid input.
from evals import cases, checks, data
from lambdas.report import report as rp
from lambdas.stats import ai


def _passed(rows, name):
    return next(p for n, p, _ in rows if n == name)


def test_numbers_must_come_from_the_input_give_or_take_rounding_or_a_difference():
    payload = {"latest": 9.38, "normal": 2.39, "threshold": 3.0}
    assert checks.grounded("LTFT is 9.4% vs a normal of 2.4%, 7 points up.", payload)[1]
    assert checks.grounded("That is 6.99 above normal.", payload)[1]            # 9.38 - 2.39
    assert checks.grounded("Seen on Dec 28 and 2026-12-30 at 18:00.", payload)[1]  # dates aren't data
    ok, detail = checks.grounded("Expect 14.7 V at idle and 0.45 V on the O2 sensor.", payload)[1:]
    assert not ok and "14.7" in detail and "0.45" in detail


def test_invented_specifics_and_certainty_are_caught():
    assert not checks.no_invented_specifics("See TSB 01-023-16 and part PE20-18-100.")[1]
    assert not checks.no_invented_specifics("There was a recall for this.")[1]
    assert checks.no_invented_specifics("Check the coil boot for tracking.")[1]
    assert not checks.calibrated("The coil has failed.")[1]
    assert checks.calibrated("This points to the coil; swapping it will tell.")[1]


def _report(findings, headline="Fuel trim at cruise has shifted up."):
    return {"headline": headline, "findings": findings, "data_notes": ""}


def test_report_checks_spot_a_skipped_finding_and_missing_weather():
    [case] = [c for c in cases.REPORT_CASES if c["id"] == "coolant_hot_day"]
    results = case["results"]
    payload = rp.prompt_payload("evalcar", results)
    flagged = next(r for r in results if r.get("flags"))
    skipped = checks.report_checks(rp.validate(_report([]), results), "claude-opus-5-5", results, payload)
    assert not _passed(skipped, "no_skipped_findings")
    no_weather = _report([{"metric": flagged["metric"], "explanation": "Coolant 92.4 C vs 88.5 normal.",
                           "likely_causes": ["thermostat"], "next_check": "Watch the next trips."}])
    rows = checks.report_checks(no_weather, "claude-opus-5-5", results, payload)
    assert _passed(rows, "no_skipped_findings") and _passed(rows, "numbers_grounded")
    assert not _passed(rows, f"mentions_weather[{flagged['metric']}]")
    good = _report([{"metric": flagged["metric"], "explanation": "Coolant 92.4 C on a 38 C day, hotter than "
                     "any trip in the normal (4 to 31 C outside).", "likely_causes": ["weather", "fan"],
                     "next_check": "Recheck on a typical day."}])
    assert all(p for _, p, _ in checks.report_checks(good, "claude-opus-5-5", results, payload))
    rules_only = checks.report_checks(rp.fallback_report(results, "x"), "rules", results, payload)
    assert not _passed(rules_only, "model_wrote_it")


def test_out_of_range_must_say_get_it_checked():
    [case] = [c for c in cases.REPORT_CASES if c["id"] == "coolant_out_of_range"]
    payload = rp.prompt_payload("evalcar", case["results"])
    vague = _report([{"metric": "coolant_temp_c@warm_cruise", "explanation": "Coolant hit 106 C.",
                      "likely_causes": [], "next_check": "Keep watching."}], "Coolant ran hot.")
    rows = checks.report_checks(vague, "m", case["results"], payload)
    assert not _passed(rows, "says_get_checked[coolant_temp_c@warm_cruise]")


def test_next_step_checks():
    trips, sums, base, issues, notes = data.build(fix_day="2026-12-14", misfires_stop=True)
    ev = ai.evidence(data.issue(issues, "misfires@trip"), trips, sums, base, None, notes, data.NOW)
    assert ev["verification"].startswith("Fix verified")
    good = ("The coil swap looks to have solved it: 8 clean trips in a row. Keep the swapped coils in place "
            "and watch cylinder 2 for a few weeks.")
    assert all(p for _, p, _ in checks.next_step_checks(good, ev, ai.NEXT_STEP_SYSTEM))
    bad = "- Replace the injector.\n- The injector has failed."
    rows = checks.next_step_checks(bad, ev, ai.NEXT_STEP_SYSTEM)
    assert not _passed(rows, "plain_text") and not _passed(rows, "no_certainty_claims")
    assert not _passed(rows, "refers_to_the_fix") and not _passed(rows, "says_it_looks_solved")


def test_tuning_checks():
    from lambdas.stats import tuning as tu
    [case] = [c for c in cases.TUNING_CASES if c["id"] == "noisy_coolant"]
    trips, sums, base, issues, notes = data.build(**case["data"])
    f = tu.facts(trips, sums, base, issues, notes, {}, data.NOW)
    good = {"summary": "Coolant flagged after 5 trips, 3 of them one-trip flags.", "insights": [],
            "rejected": [], "proposals": [{"metric": "coolant_temp_c@warm_cruise", "reason": "3 one-trip flags.",
                                           "backtest": {"would_miss_real": []}}]}
    assert all(p for _, p, _ in checks.tuning_checks(case, good, f, tu.REVIEW_SYSTEM))
    bad = {"summary": "The thermostat has failed; see TSB 01-023-16.", "insights": ["Idle is 37.3% lean."],
           "rejected": [{"metric": "x", "proposed": 99, "rejected": "outside the allowed range"}],
           "proposals": [{"metric": "misfires@trip", "reason": "", "backtest": {"would_miss_real": ["2026-12-08"]}}]}
    rows = checks.tuning_checks(case, bad, f, tu.REVIEW_SYSTEM)
    for name in ("numbers_grounded", "no_invented_specifics", "no_certainty_claims", "proposals_in_bounds",
                 "keeps_real_issues", "proposes[coolant_temp_c@warm_cruise]"):
        assert not _passed(rows, name), name


def test_every_case_builds_a_valid_input():
    for c in cases.REPORT_CASES:
        payload = rp.prompt_payload("evalcar", c["results"])
        assert payload["metrics"] and all(m["what_it_is"] for m in payload["metrics"]), c["id"]
    for c in cases.NEXT_STEP_CASES:
        trips, sums, base, issues, notes = data.build(**c["data"])
        assert ai.evidence(data.issue(issues, c["metric"]), trips, sums, base, None, notes, data.NOW)
    from lambdas.stats import tuning as tu
    for c in cases.TUNING_CASES:
        trips, sums, base, issues, notes = data.build(**c["data"])
        assert tu.facts(trips, sums, base, issues, notes, {}, data.NOW)["trips"] >= tu.MIN_TRIPS, c["id"]

# Runs every eval case through the real report, next-step and Ask code with the real model, then prints a pass/fail scorecard.
"""Eval runner (ADR 0011). Costs real money: roughly a dollar for a full run
on Opus 5.5 (20 cases; Ask cases make several calls each). --dry-run builds
every input and runs nothing.

  python -m evals.run_evals --dry-run
  python -m evals.run_evals                      # everything
  python -m evals.run_evals --only ask --model claude-opus-5-6

Credentials: the zero-argument client, so ANTHROPIC_API_KEY or an
`ant auth login` profile. In CloudShell, from the key the report uses:
  export ANTHROPIC_API_KEY=$(aws ssm get-parameter --name /drivewise/anthropic-api-key \\
      --with-decryption --query Parameter.Value --output text)

Each run writes every output and check to evals/out/<time>.json (gitignored)
so a failed check can be read in full.
"""
import argparse
import json
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

from evals import cases, checks, data
from lambdas.report import report as rp
from lambdas.stats import ai

OUT = Path(__file__).parent / "out"
CAR = "2016 Mazda 6 (2.5 SkyActiv petrol, 6-speed automatic)"


class RecordingCarData(ai.CarData):
    """CarData that keeps what each tool returned, for the number check."""
    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        self.outputs = []

    def run(self, name, args):
        out = super().run(name, args)
        self.outputs.append(out)
        return out


def run_reports(client, model, dry):
    from lambdas.report import handler as rh
    rh.MODEL = model
    rows, outputs = [], []
    for case in cases.REPORT_CASES:
        payload = rp.prompt_payload("evalcar", case["results"])
        if dry:
            rows.append((f"report/{case['id']}", [("input_builds", bool(payload["metrics"]), "")]))
            continue
        report, written_by = rh.explain(client, "evalcar", case["results"])
        rows.append((f"report/{case['id']}", checks.report_checks(report, written_by, case["results"], payload)))
        outputs.append({"case": case["id"], "written_by": written_by, "report": report})
    return rows, outputs


def run_next_steps(client, model, dry):
    rows, outputs = [], []
    for case in cases.NEXT_STEP_CASES:
        trips, sums, base, issues, notes = data.build(**case["data"])
        ev = ai.evidence(data.issue(issues, case["metric"]), trips, sums, base, None, notes, data.NOW)
        if dry:
            rows.append((f"next/{case['id']}", [("input_builds", bool(ev), ev["verification"])]))
            continue
        try:
            text, _ = ai.next_step(client, ev, model)
        except ai.AIError as e:
            rows.append((f"next/{case['id']}", [("answered", False, str(e))]))
            continue
        rows.append((f"next/{case['id']}", checks.next_step_checks(text, ev, ai.NEXT_STEP_SYSTEM)))
        outputs.append({"case": case["id"], "evidence": ev, "text": text})
    return rows, outputs


def run_asks(client, model, dry):
    rows, outputs = [], []
    trips, sums, base, issues, notes = data.build(fix_day="2026-12-24")
    for case in cases.ASK_CASES:
        car = RecordingCarData(trips, sums, base, issues, notes, data.NOW)
        if dry:
            rows.append((f"ask/{case['id']}", [("input_builds", bool(car.list_metrics()), "")]))
            continue
        try:
            answer, _, used = ai.ask(client, case["question"], car, CAR, model)
        except ai.AIError as e:
            rows.append((f"ask/{case['id']}", [("answered", False, str(e))]))
            continue
        system = ai.ASK_SYSTEM.format(car=CAR, today=f"{data.NOW:%Y-%m-%d}")
        rows.append((f"ask/{case['id']}", checks.ask_checks(case, answer, used, car.outputs, system)))
        outputs.append({"case": case["id"], "question": case["question"], "answer": answer, "tools": used})
    return rows, outputs


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    p.add_argument("--only", choices=["report", "next", "ask"])
    p.add_argument("--model", default=ai.MODEL)
    p.add_argument("--dry-run", action="store_true", help="build the inputs, call nothing")
    args = p.parse_args(argv)
    client = None
    if not args.dry_run:
        import anthropic
        client = anthropic.Anthropic(timeout=120, max_retries=2)
    suites = {"report": run_reports, "next": run_next_steps, "ask": run_asks}
    rows, outputs, started = [], {}, time.monotonic()
    for name, fn in suites.items():
        if args.only in (None, name):
            r, o = fn(client, args.model, args.dry_run)
            rows += r
            outputs[name] = o
    for case, result in rows:
        failed = [(n, d) for n, ok, d in result if not ok]
        print(f"{'PASS' if not failed else 'FAIL'}  {case}")
        for n, d in failed:
            print(f"        ✗ {n}  {d}")
    passed, total = checks.summarize(rows)
    cases_ok = sum(all(ok for _, ok, _ in r) for _, r in rows)
    print(f"\n{cases_ok}/{len(rows)} cases clean · {passed}/{total} checks passed · "
          f"{args.model} · {time.monotonic() - started:.0f}s")
    if not args.dry_run:
        OUT.mkdir(exist_ok=True)
        path = OUT / f"{datetime.now(timezone.utc):%Y-%m-%d_%H-%M-%S}.json"
        path.write_text(json.dumps({"model": args.model, "checks": json.loads(checks.to_json(rows)),
                                    "outputs": outputs}, indent=1, default=str), encoding="utf-8")
        print(f"details: {path}")
    return 0 if passed == total else 1


if __name__ == "__main__":
    sys.exit(main())

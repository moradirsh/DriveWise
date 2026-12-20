# The fire drill offline: the fake drives go through the real parser, summaries and rules, and only the planted fault is flagged.
import importlib.util
import os
from datetime import date, datetime, timezone

from lambdas.baseline import baseline as bl
from lambdas.ingest import trip_summary as ts
from lambdas.ingest.parse_car_scanner import parse_car_scanner_csv

# Loaded by file path: putting infra/ on sys.path would let infra/tests shadow this tests package.
_spec = importlib.util.spec_from_file_location(
    "fire_drill_data", os.path.join(os.path.dirname(__file__), "..", "..", "infra", "fire_drill_data.py"))
_mod = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_mod)
write_drill = _mod.write_drill


def test_drill_trips_only_the_planted_rule(tmp_path):
    paths = write_drill(str(tmp_path), today=date(2026, 12, 20))
    assert len(paths) == 8 and os.path.basename(paths[-1]) == "2026-12-19_08-00-00.csv"
    trips, sums = [], []
    for i, p in enumerate(paths):
        readings = parse_car_scanner_csv(p)["readings"]
        start = datetime.fromtimestamp(min(r["timestamp_ms"] for r in readings) / 1000, tz=timezone.utc)
        trips.append({"trip_id": f"t{i}", "start": start.strftime("%Y-%m-%dT%H:%M:%SZ"),
                      "summary_version": ts.SUMMARY_VERSION})
        for param, s in ts.summarize_trip(readings).items():
            sums.append({"trip_id": f"t{i}", "parameter": param, "windows": s["windows"],
                         "summary_version": ts.SUMMARY_VERSION})
    results = {r["metric"]: r for r in bl.evaluate_vehicle(trips, sums, ts.SUMMARY_VERSION)}

    ltft = results["ltft_b1_pct@warm_cruise"]
    assert ltft["status"] == "flagged"
    assert {f["type"] for f in ltft["flags"]} == {"shift", "unusual_trip"}  # drift, not the fixed limit
    flagged = [m for m, r in results.items() if r["status"] == "flagged"]
    assert flagged == ["ltft_b1_pct@warm_cruise"]
    for m in ("coolant_temp_c@warm_cruise", "ctrl_module_v@all", "battery_soc_pct@all",
              "battery_resistance_mohm@all"):
        assert results[m]["status"] == "ok", m  # enough trips to judge, and judged normal

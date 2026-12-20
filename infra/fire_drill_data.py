# Writes fake Car Scanner drives with a planted fault, for the fire drill (fire_drill.sh).
"""Synthetic drives for the fire drill.

Eight 20-minute warm cruise trips, two days apart, ending yesterday, in the
exact Car Scanner export format (so they go through the real parser).
Everything is steady except long-term fuel trim at cruise: about 2% on the
first five trips, about 9% on the last three. That should trip the "shift"
rule (and "unusual trip") on ltft_b1_pct@warm_cruise and nothing else, while
staying under the fixed +/-10% limit, so the drill exercises drift detection,
not just the limit check.

Usage: python3 fire_drill_data.py <out_dir>   (prints the files it wrote)
"""
import os
import sys
from datetime import date, timedelta

NORMAL_LTFT = (1.56, 2.34, 1.56, 2.34, 1.56)  # sensor steps are 0.78%
FAULT_LTFT = (8.59, 8.59, 9.38)
START_S = 8 * 3600     # 08:00 local; Car Scanner's SECONDS = seconds since local midnight
MINUTES = 20
EVERY_S = 2
DEG_F = "℉"       # how the app writes degrees F


def trip_rows(ltft):
    rows = ["SECONDS;PID;VALUE;UNITS;\n"]
    for i in range(MINUTES * 60 // EVERY_S):
        t = f"{START_S + i * EVERY_S:.1f}"
        mph = 50.0 + 0.2 * (i % 2)  # steady ~80 km/h: counts as warm cruise
        for pid, value, unit in (
            ("Engine coolant temperature", "190", DEG_F),  # ~88 C, warm
            ("Vehicle speed", f"{mph:.1f}", "mph"),
            ("Engine RPM", "1800", "rpm"),
            ("Long term fuel % trim - Bank 1", f"{ltft:.2f}", "%"),
            ("Control module voltage", "14.1", "V"),
            ("Battery Estimated State of Charge", "80", "%"),
            ("Battery Internal Resistance", "0.0075", "Ohm"),
        ):
            rows.append(f"{t};{pid};{value};{unit};\n")
    return rows


def write_drill(out_dir, today=None):
    """Write the eight CSVs; return their paths, oldest first."""
    today = today or date.today()
    values = NORMAL_LTFT + FAULT_LTFT
    paths = []
    for k, ltft in enumerate(values):
        day = today - timedelta(days=1 + 2 * (len(values) - 1 - k))
        path = os.path.join(out_dir, f"{day:%Y-%m-%d}_08-00-00.csv")
        with open(path, "w", encoding="utf-8", newline="") as f:
            f.writelines(trip_rows(ltft))
        paths.append(path)
    return paths


if __name__ == "__main__":
    for p in write_drill(sys.argv[1]):
        print(p)

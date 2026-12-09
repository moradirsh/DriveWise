# Tests the phone stats page with fake DynamoDB/S3/SSM: the secret key gate, the charts, and that nothing unsafe reaches the HTML.
import io
import json
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest

from lambdas.stats import handler as h
from lambdas.stats import stats as st
from tests.unit.test_baseline_handler import FakeTable

KEY = "k" * 40
NOW = datetime(2026, 12, 7, 18, tzinfo=timezone.utc)


class FakeSSM:
    def __init__(self, value=KEY):
        self.value, self.calls = value, 0

    def get_parameter(self, Name, WithDecryption):
        assert WithDecryption
        self.calls += 1
        return {"Parameter": {"Value": self.value}}


class FakeS3:
    def __init__(self, vehicles=("mazda6",), reports=None):
        self.vehicles, self.reports = list(vehicles), reports or {}

    def list_objects_v2(self, Bucket, Prefix, Delimiter=None, ContinuationToken=None):
        if Delimiter:
            return {"CommonPrefixes": [{"Prefix": f"{Prefix}{v}/"} for v in self.vehicles]}
        return {"Contents": [{"Key": k} for k in self.reports if k.startswith(Prefix)]}

    def get_object(self, Bucket, Key):
        return {"Body": io.BytesIO(json.dumps(self.reports[Key]).encode())}


def items(vehicle="mazda6", n=12, ltft=5.0):
    pk, out = f"VEH#{vehicle}", []
    for i in range(n):
        start = (NOW - timedelta(days=2 * (n - i))).strftime("%Y-%m-%dT%H:%M:%SZ")
        tid = f"t{i:02d}"
        out.append({"PK": pk, "SK": f"TRIP#{start}#{tid}", "trip_id": tid, "start": start,
                    "summary_version": 2})
        for param, window, value, unit in [("ltft_b1_pct", "warm_cruise", ltft + (i % 2) * 0.8, "%"),
                                           ("coolant_temp_c", "warm_cruise", 87.0, "degC")]:
            out.append({"PK": pk, "SK": f"SUM#{tid}#{param}", "trip_id": tid, "parameter": param,
                        "unit": unit, "start": start, "summary_version": 2,
                        "windows": {window: {"count": Decimal(100), "median": Decimal(str(value))}},
                        "GSI1PK": f"{pk}#PARAM#{param}", "GSI1SK": start})
    out.append({"PK": pk, "SK": "BASE#ltft_b1_pct#warm_cruise", "param": "ltft_b1_pct",
                "window": "warm_cruise", "status": "ok", "flags": [],
                "baseline": {"median": Decimal("5.4"), "threshold": Decimal("3")}})
    out.append({"PK": pk, "SK": "BASE#coolant_temp_c#warm_cruise", "param": "coolant_temp_c",
                "window": "warm_cruise", "status": "flagged", "flags": [{"type": "shift"}],
                "baseline": {"median": Decimal("87"), "threshold": Decimal("3")}})
    return out


REPORT_KEY = "reports/vehicle_id=mazda6/2026-12-06_digest.json"
REPORT = {"day": "2026-12-06", "kind": "digest", "written_by": "claude-opus-5-5",
          "report": {"headline": "Coolant <b>runs</b> warm", "findings": [
              {"metric": "coolant_temp_c@warm_cruise", "explanation": "<script>x()</script>",
               "next_check": "Check the thermostat"}]}}


@pytest.fixture(autouse=True)
def env(monkeypatch):
    monkeypatch.setenv("STATS_KEY_PARAM", "/drivewise/stats-key")
    monkeypatch.setenv("DATA_BUCKET", "bucket")
    h._key.update(value=None, at=0.0)


def call(k=KEY, ssm=None, s3=None, table=None, **qs):
    event = {"requestContext": {"http": {"method": "GET"}},
             "queryStringParameters": {"k": k, **qs} if k is not None else qs}
    return h.handler(event, table=table or FakeTable(items(), page_size=100),
                     s3=s3 or FakeS3(reports={REPORT_KEY: REPORT}),
                     ssm=ssm or FakeSSM(), now=NOW)


# --- the key gate ---

@pytest.mark.parametrize("k", [None, "", "wrong", KEY[:-1], KEY + "x"])
def test_wrong_or_missing_key_is_a_plain_404(k):
    r = call(k=k)
    assert r["statusCode"] == 404 and r["body"] == "Not found"


def test_unset_or_short_key_in_ssm_never_opens_the_page():
    assert call(k="", ssm=FakeSSM("")) ["statusCode"] == 404
    assert call(k="short", ssm=FakeSSM("short"))["statusCode"] == 404


def test_only_get_is_served():
    event = {"requestContext": {"http": {"method": "POST"}}, "queryStringParameters": {"k": KEY}}
    assert h.handler(event, table=FakeTable([]), s3=FakeS3(), ssm=FakeSSM())["statusCode"] == 404


def test_key_is_read_once_and_cached():
    ssm = FakeSSM()
    call(ssm=ssm)
    call(ssm=ssm)
    assert ssm.calls == 1


def test_unknown_or_odd_vehicle_is_404():
    assert call(v="someone_else")["statusCode"] == 404
    assert call(v="../raw")["statusCode"] == 404


# --- the page ---

def test_page_is_served_with_safe_headers():
    r = call()
    assert r["statusCode"] == 200
    hd = r["headers"]
    assert hd["Referrer-Policy"] == "no-referrer" and hd["Cache-Control"] == "no-store"
    assert "default-src 'none'" in hd["Content-Security-Policy"]
    assert "<script" not in r["body"].replace("&lt;script", "")  # no JS on the page at all


def test_page_shows_charts_status_and_latest_report():
    body = call()["body"]
    assert "DriveWise · mazda6" in body and "12 trips" in body
    assert "Long-term fuel trim, cruise" in body and "<svg" in body
    assert "✓ Normal" in body and "⚠ Flagged: shift" in body
    assert "1 metric(s) flagged" in body
    assert "Normal 5.4 ± 3 %" in body
    assert "Written by claude-opus-5-5" in body


def test_model_text_is_escaped():
    body = call()["body"]
    assert "Coolant &lt;b&gt;runs&lt;/b&gt; warm" in body
    assert "&lt;script&gt;x()&lt;/script&gt;" in body


def test_range_links_keep_the_key_and_filter_trips():
    body = call(r="30")["body"]
    assert f"?k={KEY}&amp;r=90&amp;v=mazda6" in body
    assert 'class="on" href="?k=' in body
    # 12 trips every 2 days: about 14 days of data, all inside 30 days
    assert body.count('<circle class="dot') >= 12
    week = call(r="all")["body"]
    assert week.count('<circle class="dot') == body.count('<circle class="dot')


def test_out_of_band_trip_is_red():
    table = FakeTable(items(ltft=12.0), page_size=100)  # all trips far above the 5.4 +/- 3 band
    assert 'class="dot out"' in call(table=table)["body"]


def test_page_without_report_or_trips_still_renders():
    table = FakeTable([], page_size=100)
    r = call(table=table, s3=FakeS3(reports={}))
    assert r["statusCode"] == 200
    assert "No report yet" in r["body"] and "No data yet" in r["body"]


def test_newest_report_wins():
    older = dict(REPORT, day="2026-11-29")
    s3 = FakeS3(reports={"reports/vehicle_id=mazda6/2026-11-29_digest.json": older,
                         REPORT_KEY: REPORT})
    assert "2026-12-06" in call(s3=s3)["body"]


def test_no_vehicles_yet():
    r = call(s3=FakeS3(vehicles=()))
    assert r["statusCode"] == 200 and "No vehicles" in r["body"]


# --- chart pieces ---

def test_chart_handles_one_point_and_no_points():
    t = NOW
    assert "No trips" in st.svg_chart([], t - timedelta(days=1), t)
    svg = st.svg_chart([(t, 5.0)], t - timedelta(days=1), t, band=(2, 8, 5), unit="%")
    assert svg.count("<circle") == 1 and "<polyline" not in svg


def test_far_away_limit_does_not_flatten_the_chart():
    t = NOW
    pts = [(t - timedelta(days=i), 13.0 + i * 0.35) for i in range(5)]  # 13.0-14.4 V
    svg = st.svg_chart(pts, t - timedelta(days=5), t, limits=(12.6, 15.0))
    assert "limit 12.6" in svg and "limit 15" in svg  # close limits are shown
    svg = st.svg_chart([(t, 87.0)], t - timedelta(days=1), t, limits=(None, 500))
    assert "limit" not in svg


def test_ticks_are_round_and_cover_the_range():
    ticks = st._nice_ticks(3.2, 8.7)
    assert ticks and all(3.2 <= x <= 8.7 for x in ticks)
    assert all(abs(x * 4 - round(x * 4)) < 1e-9 for x in ticks)

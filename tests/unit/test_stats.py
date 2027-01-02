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
    h._keys.clear()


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
    assert "1 metric flagged" in body  # no open issue in this data, so the chip stays
    assert "Normal 5.4 ± 3 %" in body
    assert "Flags come from fixed rules" in body and "Raw rule results" not in body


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


# --- readability: sentences, trend line, overview tiles ---

LTFT = next(m for m in st.bl.MONITORED if m.name == "ltft_b1_pct@warm_cruise")


def _pts(values, every_days=3):
    return [(NOW - timedelta(days=every_days * (len(values) - i)), v) for i, v in enumerate(values)]


def test_sentence_for_a_steady_metric():
    pts = _pts([5.4] * 12)
    band = (2.4, 8.4, 5.4)
    text = st.describe(LTFT, pts, {"status": "ok"}, "%", band, st.trend_line(pts))
    assert text == "Within normal on 12 of 12 trips, holding level."


def test_sentence_for_slow_drift_below_the_flag():
    # 0.15% per trip, 3 days apart = +1.5% a month; 1.65% over 33 days: between floor/2 and floor 3
    pts = _pts([5.0 + 0.15 * i for i in range(12)])
    text = st.describe(LTFT, pts, {"status": "ok"}, "%", (2, 8, 5), st.trend_line(pts))
    assert "edging up about +1.5 % a month (too small to flag)" in text


def test_sentence_for_a_flag_uses_the_numbers():
    base = {"status": "flagged", "flags": [{"type": "shift", "delta": Decimal("3.6")},
                                           {"type": "trend", "change_per_30d": Decimal("1.2")}]}
    text = st.describe(LTFT, _pts([9.0] * 5), base, "%", None, None)
    assert text == "Recent trips moved +3.6 % from normal. Drifting +1.2 % a month."


def test_sentence_while_learning_and_for_context():
    assert "Still learning" in st.describe(LTFT, _pts([5.0] * 3), {"status": "insufficient_data"},
                                           "%", None, None)
    ctx = st.CONTEXT[-1]
    assert st.describe(ctx, _pts([4.0, 18.0]), None, "°C", None, None) == \
        "Ranged 4 to 18 °C over 2 trips."


def test_trend_line_needs_enough_trips_and_weeks():
    assert st.trend_line(_pts([5.0] * 9)) is None                 # too few trips
    assert st.trend_line(_pts([5.0] * 12, every_days=1)) is None  # only 11 days
    slope, _ = st.trend_line(_pts([5.0 + 0.1 * i for i in range(12)]))
    assert abs(slope - 0.1 / 3) < 1e-9                            # 0.1 per trip, trips 3 days apart


def test_page_has_trend_line_and_tiles_linking_to_charts():
    body = call(table=FakeTable(items(n=20), page_size=100), r="all")["body"]  # 38 days of trips
    assert 'class="trend"' in body
    assert body.count('class="tile"') == len(st.bl.MONITORED) + 1  # + the misfire tile
    assert 'href="#m-ltft-b1-pct-warm-cruise"' in body and 'id="m-ltft-b1-pct-warm-cruise"' in body
    assert "Within normal on" in body


# --- upload link (ADR 0009) ---

import base64
import hashlib
import re

UKEY = "u" * 40


class ParameterNotFound(Exception):
    pass


class KeysSSM:
    def __init__(self, keys):
        self.keys = keys

    def get_parameter(self, Name, WithDecryption):
        if Name not in self.keys:
            raise ParameterNotFound(Name)
        return {"Parameter": {"Value": self.keys[Name]}}


BOTH = {"/drivewise/stats-key": KEY, "/drivewise/upload-key": UKEY}


class UploadS3(FakeS3):
    def __init__(self):
        super().__init__(reports={})
        self.presign = None

    def generate_presigned_post(self, Bucket, Key, Conditions, ExpiresIn):
        self.presign = {"Bucket": Bucket, "Key": Key, "Conditions": Conditions, "ExpiresIn": ExpiresIn}
        return {"url": "https://bucket.s3.us-west-2.amazonaws.com/",
                "fields": {"key": Key, "policy": "cG9saWN5", "x-amz-signature": "sig"}}


@pytest.fixture
def upload_env(monkeypatch):
    monkeypatch.setenv("UPLOAD_KEY_PARAM", "/drivewise/upload-key")


def ucall(u=None, k=None, keys=BOTH, s3=None, table=None):
    qs = {key: val for key, val in (("u", u), ("k", k)) if val is not None}
    event = {"requestContext": {"http": {"method": "GET"}}, "queryStringParameters": qs}
    return h.handler(event, table=table or FakeTable(items(), page_size=100), s3=s3 or UploadS3(),
                     ssm=KeysSSM(keys), now=NOW)


def test_upload_key_shows_the_upload_card(upload_env):
    s3 = UploadS3()
    r = ucall(u=UKEY, s3=s3)
    assert r["statusCode"] == 200
    body = r["body"]
    assert "Upload drives" in body and 'action="https://bucket.s3.us-west-2.amazonaws.com/"' in body
    assert f"<script>{st.UPLOAD_JS}</script>" in body
    assert "&quot;policy&quot;" in body and "&quot;key&quot;" not in body  # key is set per file
    assert f"?u={UKEY}&amp;r=" in body and f"k={KEY}" not in body           # links keep the upload key


def test_upload_page_csp_allows_only_that_script_and_bucket(upload_env):
    csp = ucall(u=UKEY)["headers"]["Content-Security-Policy"]
    digest = base64.b64encode(hashlib.sha256(st.UPLOAD_JS.encode()).digest()).decode()
    assert f"script-src 'sha256-{digest}'" in csp
    assert "connect-src https://bucket.s3.us-west-2.amazonaws.com;" in csp
    assert "form-action 'self' https://bucket.s3.us-west-2.amazonaws.com;" in csp  # self: service log form
    assert "default-src 'none'" in csp and "unsafe-eval" not in csp


def test_signed_upload_is_scoped_capped_and_short_lived(upload_env):
    s3 = UploadS3()
    ucall(u=UKEY, s3=s3)
    p = s3.presign
    assert p["Key"] == "raw/vehicle_id=mazda6/${filename}"
    assert ["starts-with", "$key", "raw/vehicle_id=mazda6/"] in p["Conditions"]
    assert ["content-length-range", 1, h.UPLOAD_MAX_BYTES] in p["Conditions"]
    assert p["ExpiresIn"] <= 15 * 60


def test_view_link_has_no_upload_and_no_script(upload_env):
    s3 = UploadS3()
    r = ucall(k=KEY, s3=s3)
    assert r["statusCode"] == 200 and s3.presign is None
    assert "Upload drives" not in r["body"] and "<script" not in r["body"]
    csp = r["headers"]["Content-Security-Policy"]
    assert "script-src" not in csp and "form-action 'none'" in csp


def test_keys_are_not_interchangeable(upload_env):
    assert ucall(u=KEY)["statusCode"] == 404   # view key can't upload
    assert ucall(k=UKEY)["statusCode"] == 404  # upload key isn't a view key either


def test_missing_upload_key_breaks_only_uploads(upload_env):
    keys = {"/drivewise/stats-key": KEY}
    assert ucall(u="", keys=keys)["statusCode"] == 404
    assert ucall(u=UKEY, keys=keys)["statusCode"] == 404
    assert ucall(k=KEY, keys=keys)["statusCode"] == 200


def test_upload_filename_rule_matches_upload_drives_sh():
    js = re.search(r"file\.name\.match\(/(.+)/i\)", st.UPLOAD_JS).group(1)
    rule = re.compile(js, re.IGNORECASE)
    for name in ["2026-11-07_14-53-58.csv", "2026-11-07 14-53-58.csv", "2026-11-07_14-53-58.CSV"]:
        assert rule.match(name), name
    for name in ["drive.csv", "2026-11-07_14-53-58 2.csv", "2026-11-07_14-53-58.csv.txt", "x2026-11-07_14-53-58.csv"]:
        assert not rule.match(name), name


# --- driving section ---

def _with_driving(n=4):
    its = items(n=n)
    for i, it in enumerate(t for t in its if t["SK"].startswith("TRIP#")):
        it["driving"] = {"distance_km": Decimal("80"), "duration_s": Decimal(str(600 if i == 0 else 3600)),
                         "top_speed_kph": Decimal(str(120 + i * 10)), "hard_brakes": 1,
                         "time_s": {"stopped": Decimal("360"), "city": Decimal("1800"),
                                    "road": Decimal("720"), "highway": Decimal("720")}}
    return its


def test_driving_board_totals_top_speed_and_split():
    body = call(table=FakeTable(_with_driving(), page_size=100), r="all")["body"]
    for text in ["Trips</span><span class=\"tval\">4<", "320 km", "Top speed</span><span class=\"tval\">150 km/h",
                 "Short trips</span><span class=\"tval\">1<", "Hard braking*</span><span class=\"tval\">4<"]:
        assert text in body, text
    assert "Stopped <b>10%</b>" in body and "Under 60 km/h <b>50%</b>" in body
    assert "Distance per trip" in body and "Top speed per trip" in body


def test_driving_board_without_stats_explains_why():
    assert "No driving stats yet" in call()["body"]  # trips ingested before SUMMARY_VERSION 3


def test_sections_use_the_column_grid():
    body = call()["body"]
    assert body.count('<div class="cols">') == 5  # engine, transmission, electrical, driving, context


def test_transmission_card_from_derived_ratio():
    its = items()
    for t in [i for i in its if i["SK"].startswith("TRIP#")]:
        its.append({"PK": t["PK"], "SK": f"SUM#{t['trip_id']}#rpm_per_kph", "trip_id": t["trip_id"],
                    "parameter": "rpm_per_kph", "unit": "rpm/kph", "start": t["start"], "summary_version": 2,
                    "windows": {"warm_highway": {"count": Decimal(200), "median": Decimal("17.24")}},
                    "GSI1PK": f"{t['PK']}#PARAM#rpm_per_kph", "GSI1SK": t["start"]})
    body = call(table=FakeTable(its, page_size=100))["body"]
    assert "Top-gear RPM per km/h, highway" in body and "Latest 17.24 rpm per km/h" in body


def test_info_opens_as_a_popover_not_an_expanding_section():
    body = call()["body"]
    # only the report and the Context section collapse; info stays a popover
    assert body.count("<details") == body.count('<details class="card report">') + body.count('<details class="section"')
    assert 'popovertarget="pop-m-ltft-b1-pct-warm-cruise"' in body
    assert 'id="pop-m-ltft-b1-pct-warm-cruise" popover>' in body
    assert body.count(" popover>") == body.count('class="more"')  # one panel per button
    assert "<script" not in body  # native popover: still no JavaScript on the view page


def _with_misfires(per_trip):
    """per_trip = [(emission, [c1..c4], catalyst)], one per trip, oldest first."""
    its = items(n=len(per_trip))
    for t, (em, cyl, cat) in zip([i for i in its if i["SK"].startswith("TRIP#")], per_trip):
        t["misfires"] = {"emission": Decimal(em), "emission_cyl": [Decimal(c) for c in cyl],
                         "catalyst": Decimal(cat), "catalyst_cyl": [Decimal(0)] * 4}
    return its


def test_misfire_card_names_the_cylinder():
    body = call(table=FakeTable(_with_misfires([(0, [0, 0, 0, 0], 0), (4, [4, 0, 0, 0], 5)]),
                                page_size=100), r="all")["body"]
    assert "Misfires per trip" in body
    assert "4 misfires over 2 trips (1 with any), all on cylinder 1." in body
    assert "By cylinder: 1: 4 · 2: 0 · 3: 0 · 4: 0 · Catalyst-damaging: 5" in body


def test_misfire_card_mixed_cylinders_and_none():
    body = call(table=FakeTable(_with_misfires([(3, [0, 0, 0, 3], 3), (4, [4, 0, 0, 0], 5)]),
                                page_size=100), r="all")["body"]
    assert "7 misfires over 2 trips (2 with any), most on cylinder 1 (4 of 7)." in body
    body = call(table=FakeTable(_with_misfires([(0, [0, 0, 0, 0], 0)] * 3), page_size=100), r="all")["body"]
    assert "No misfires in 3 trips." in body
    assert "No misfire readings yet" in call()["body"]  # trips logged without the misfire sensors


def test_lockup_card_uses_the_mean_not_the_median():
    its = items()
    for t in [i for i in its if i["SK"].startswith("TRIP#")]:
        its.append({"PK": t["PK"], "SK": f"SUM#{t['trip_id']}#lockup_pct", "trip_id": t["trip_id"],
                    "parameter": "lockup_pct", "unit": "%", "start": t["start"], "summary_version": 2,
                    "windows": {"warm_cruise": {"count": Decimal(200), "median": Decimal(100),
                                                "mean": Decimal("97.5")}},
                    "GSI1PK": f"{t['PK']}#PARAM#lockup_pct", "GSI1SK": t["start"]})
    body = call(table=FakeTable(its, page_size=100))["body"]
    assert "Torque converter locked, cruise" in body and "Latest 97.5 %" in body
    assert "Transmission fluid temp, cruise" in body  # card shown even before data arrives


def test_tick_labels_keep_the_decimals_their_step_needs():
    t = datetime(2026, 12, 1, tzinfo=timezone.utc)
    svg = st.svg_chart([(t, 100.0), (t + timedelta(days=1), 100.0)], t, t + timedelta(days=2))
    labels = [s.split("<")[0] for s in svg.split('text-anchor="end">')[1:]]
    assert len(set(labels)) == len(labels), labels  # e.g. 99.5 / 100.0 / 100.5, not 100 / 100


def test_trend_text_uses_the_metric_decimals():
    import dataclasses
    m = dataclasses.replace(st.TRANSMISSION[0], floor=0)  # rpm_per_kph (2 decimals), no floor
    pts = [(datetime(2026, 10, 1, tzinfo=timezone.utc) + timedelta(days=3 * i), 17.2 - 0.004 * i) for i in range(20)]
    text = st.describe(m, pts, None, "rpm per km/h", None, st.trend_line(pts))
    assert "-0.0 " not in text and "-0.04 rpm per km/h a month" in text


def test_quality_card_lists_recordings_worth_a_look():
    its = items(n=3)
    trips = [i for i in its if i["SK"].startswith("TRIP#")]
    good = {"missing": [], "speed_interval_s": Decimal("1.8"), "longest_gap_s": Decimal("4"),
            "pauses": 0, "slow": False}
    trips[0]["quality"] = dict(good)
    trips[1]["quality"] = {**good, "pauses": 1, "longest_gap_s": Decimal("1680")}
    trips[2]["quality"] = {**good, "missing": ["battery_soc_pct"], "slow": True, "speed_interval_s": Decimal("5.2")}
    body = call(table=FakeTable(its, page_size=100), r="all")["body"]
    assert "1 of 3 recordings look complete." in body
    assert "lost battery charge; slow logging (5.2 s between readings)" in body
    assert "paused 28.0 min" in body
    assert body.index("lost battery charge") < body.index("paused 28.0 min")  # newest first


def test_quality_card_only_flags_sensors_the_previous_trip_had():
    its = items(n=3)
    trips = [i for i in its if i["SK"].startswith("TRIP#")]
    base = {"speed_interval_s": Decimal("1.8"), "pauses": 0, "slow": False}
    trips[0]["quality"] = {**base, "missing": ["atf_temp_c"]}  # before the sensor was ever logged
    trips[1]["quality"] = {**base, "missing": []}
    trips[2]["quality"] = {**base, "missing": []}
    assert "All 3 recordings look complete." in call(table=FakeTable(its, page_size=100), r="all")["body"]


def test_quality_card_all_clean_and_before_reprocess():
    its = items(n=2)
    for t in [i for i in its if i["SK"].startswith("TRIP#")]:
        t["quality"] = {"missing": [], "speed_interval_s": Decimal("1.8"), "pauses": 0, "slow": False}
    assert "All 2 recordings look complete." in call(table=FakeTable(its, page_size=100), r="all")["body"]
    assert "No quality data yet" in call()["body"]


# --- service log ---

class NotesS3(UploadS3):
    """UploadS3 that also stores objects (notes) in memory."""
    def __init__(self):
        super().__init__()
        self.objects = {}

    def list_objects_v2(self, Bucket, Prefix, Delimiter=None, ContinuationToken=None):
        if Prefix.startswith("notes/"):
            return {"Contents": [{"Key": k} for k in sorted(self.objects) if k.startswith(Prefix)]}
        return super().list_objects_v2(Bucket, Prefix, Delimiter, ContinuationToken)

    def get_object(self, Bucket, Key):
        if Key in self.objects:
            return {"Body": io.BytesIO(self.objects[Key])}
        return super().get_object(Bucket, Key)

    def put_object(self, Bucket, Key, Body, ContentType):
        self.objects[Key] = Body.encode()

    def delete_object(self, Bucket, Key):
        self.objects.pop(Key, None)


def post(s3, body, u=UKEY, b64=False):
    import base64 as b
    event = {"requestContext": {"http": {"method": "POST"}},
             "queryStringParameters": {"u": u, "v": "mazda6"} if u else {"k": KEY, "v": "mazda6"},
             "body": b.b64encode(body.encode()).decode() if b64 else body, "isBase64Encoded": b64}
    return h.handler(event, table=FakeTable(items(), page_size=100), s3=s3, ssm=KeysSSM(BOTH), now=NOW)


def test_add_a_note_and_see_it_on_both_links(upload_env):
    s3 = NotesS3()
    r = post(s3, "action=add&date=2026-12-01&note=New+spark+plugs+%3Cb%3E", b64=True)
    assert r["statusCode"] == 303 and r["headers"]["Location"].endswith("n=added#service")
    [key] = s3.objects
    assert key.startswith("notes/vehicle_id=mazda6/2026-12-01_") and key.endswith(".json")
    page = ucall(u=UKEY, s3=s3)["body"]
    assert "Dec 01 2026: New spark plugs &lt;b&gt;" in page  # escaped
    assert 'class="mark"' in page and "<title>Dec 01: New spark plugs &lt;b&gt;</title>" in page
    assert 'name="action" value="delete"' in page and 'name="action" value="add"' in page
    view = ucall(k=KEY, s3=s3)["body"]
    assert "New spark plugs" in view and 'name="action"' not in view  # view link: read-only


def test_delete_a_note(upload_env):
    s3 = NotesS3()
    post(s3, "action=add&date=2026-12-01&note=Oil+change")
    note_id = next(iter(s3.objects)).rsplit("/", 1)[1].removesuffix(".json")
    r = post(s3, f"action=delete&id={note_id}")
    assert r["headers"]["Location"].endswith("n=deleted#service") and not s3.objects


@pytest.mark.parametrize("body", [
    "action=add&date=2026-12-09&note=future",          # NOW is Dec 7: more than a day ahead
    "action=add&date=nope&note=x", "action=add&date=2026-12-01&note=+++",
    "action=add&date=2026-12-01&note=" + "x" * 121,
    "action=delete&id=../../raw/vehicle_id=mazda6/x",   # can't reach outside notes/
    "action=wipe", "x" * 3000])
def test_bad_notes_are_refused(upload_env, body):
    s3 = NotesS3()
    r = post(s3, body)
    assert r["headers"]["Location"].endswith("n=bad#service") and not s3.objects


def test_only_the_upload_key_can_post(upload_env):
    s3 = NotesS3()
    assert post(s3, "action=add&date=2026-12-01&note=x", u=None)["statusCode"] == 404  # view key
    assert post(s3, "action=add&date=2026-12-01&note=x", u="wrong" * 10)["statusCode"] == 404
    assert not s3.objects


def test_note_numbers_follow_date_order():
    notes = [{"id": "2026-12-05_bbbbbbbb", "date": "2026-12-05", "text": "B"},
             {"id": "2026-11-20_aaaaaaaa", "date": "2026-11-20", "text": "A"}]
    assert [(n, t) for _, n, t in st.note_marks(notes)] == [(1, "A"), (2, "B")]
    assert st.clean_note("2026-12-01", "  New\tplugs\x00  ", NOW.date()) == (datetime(2026, 12, 1).date(), "New plugs")


def test_flagged_misfires_say_which_cylinder():
    its = _with_misfires([(4, [4, 0, 0, 0], 5), (1, [1, 0, 0, 0], 1), (2, [2, 0, 0, 0], 2)])
    its.append({"PK": "VEH#mazda6", "SK": "BASE#misfires#trip", "param": "misfires", "window": "trip",
                "status": "flagged", "flags": [{"type": "repeat_cylinder", "cylinder": Decimal(1),
                                                "value": Decimal(3), "trips_checked": Decimal(3)}]})
    body = call(table=FakeTable(its, page_size=100), r="all")["body"]
    assert "⚠ Flagged: repeat cylinder" in body
    assert "Cylinder 1 misfired on 3 of the last 3 trips. 7 misfires over 3 trips" in body


# --- issues ---

def _issue(metric="coolant_temp_c@warm_cruise", status="open", since="2026-11-29T18:00:00Z",
           opened="2026-12-01T11:00:00Z", closed=None, flags=None):
    param, window = metric.split("@")
    i = {"PK": "VEH#mazda6", "SK": f"ISSUE#{metric}#{opened}", "metric": metric, "param": param,
         "window": window, "status": status, "since": since, "opened": opened,
         "last_flagged": opened, "flag_types": ["shift"],
         "flags": flags if flags is not None else [{"type": "shift", "delta": Decimal("4"), "since": since}]}
    if closed:
        i["closed"] = closed
    return i


def test_main_page_has_one_line_linking_to_the_issues_page():
    its = items() + [_issue(), _issue("ltft_b1_pct@warm_cruise", "closed", closed="2026-12-03T11:00:00Z")]
    body = call(table=FakeTable(its, page_size=100))["body"]
    assert 'id="issues"' in body and "⚠ 1 open issue: Coolant temperature, cruise →" in body
    assert f"k={KEY}" in body and "p=issues" in body
    closed_only = call(table=FakeTable(items() + [_issue(status="closed", closed="2026-12-03T11:00:00Z")],
                                       page_size=100))["body"]
    assert "No open issues · history →" in closed_only


def test_no_issues_no_strip():
    assert 'id="issues"' not in call()["body"]


def test_issues_page_lists_open_then_full_history():
    its = items() + [_issue(),
                     _issue("ltft_b1_pct@warm_cruise", "closed", closed="2026-12-03T11:00:00Z"),
                     _issue("ctrl_module_v@all", "closed", since="2026-08-30T18:00:00Z",
                            opened="2026-09-01T11:00:00Z", closed="2026-09-05T11:00:00Z")]
    resp = call(table=FakeTable(its, page_size=100), p="issues")
    body = resp["body"]
    assert resp["statusCode"] == 200 and "<script" not in body and "<h1>Issues</h1>" in body
    assert "1 open · 2 closed" in body
    assert body.index("Coolant temperature, cruise</a>") < body.index("Long-term fuel trim, cruise</a>") \
        < body.index("Charging voltage</a>")  # open first, then history newest first (old ones kept)
    assert "cleared on its own (no fix logged)" in body
    assert "o=2026-09-01T11%3A00%3A00Z" in body  # each row links to that exact issue
    assert call(p="nope")["statusCode"] == 404


def test_older_issue_of_the_same_metric_can_be_opened():
    its = items() + [_issue(status="closed", since="2026-09-01T18:00:00Z", opened="2026-09-02T11:00:00Z",
                            closed="2026-09-06T11:00:00Z"), _issue()]
    body = call(table=FakeTable(its, page_size=100), i="coolant_temp_c@warm_cruise",
                o="2026-09-02T11:00:00Z")["body"]
    assert "Sep 01 to Sep 06" in body
    assert call(table=FakeTable(its, page_size=100), i="coolant_temp_c@warm_cruise",
                o="2026-01-01T00:00:00Z")["statusCode"] == 404


# --- fix attempts ---

def _trip(day, counts):
    return {"start": f"2026-12-{day:02d}T18:00:00Z", "summary_version": 5,
            "misfires": {"emission_cyl": [Decimal(c) for c in counts]}}


def _note(day, text="Swapped coils 1 and 2", fixes=("misfires@trip",)):
    return {"id": f"2026-12-{day:02d}_abcdef12", "date": f"2026-12-{day:02d}", "text": text, "fixes": list(fixes)}


MISFIRE_ISSUE = {"metric": "misfires@trip", "status": "open", "since": "2026-12-01T18:00:00Z",
                 "opened": "2026-12-02T11:00:00Z",
                 "flags": [{"type": "repeat_cylinder", "cylinder": 1}]}


def _verify(trips, notes, issue=MISFIRE_ISSUE):
    return st.verification(issue, notes, st.misfire_checks(trips))


def test_untagged_notes_are_not_fixes():
    trips = [_trip(d, [1, 0, 0, 0]) for d in (1, 2, 3)]
    assert _verify(trips, [_note(2, "Oil change", fixes=())]) is None
    assert _verify(trips, [_note(2, fixes=("coolant_temp_c@warm_cruise",))]) is None  # tagged for another issue


def test_fix_is_verified_after_five_clean_trips_in_a_row():
    before = [_trip(d, [2, 0, 0, 0]) for d in (1, 2, 3)]
    note = [_note(4)]
    assert _verify(before, note)["state"] == "verifying"
    assert "No trips since yet" in st.verification_text(MISFIRE_ISSUE, _verify(before, note))
    same_day = before + [_trip(4, [3, 0, 0, 0])]  # the note's own day is left out
    v = _verify(same_day + [_trip(d, [0, 0, 0, 0]) for d in (5, 6, 7)], note)
    assert (v["state"], v["streak"], v["trips"]) == ("verifying", 3, 3)
    assert "3 of 5 clean trips in a row" in st.verification_text(MISFIRE_ISSUE, v)
    v = _verify(same_day + [_trip(d, [0, 0, 0, 0]) for d in (5, 6, 7, 8, 9)], note)
    assert v["state"] == "verified"
    assert st.verification_text(MISFIRE_ISSUE, v).startswith("Fix verified: 5 clean trips in a row since "
                                                             "Swapped coils 1 and 2 (Dec 04)")


def test_a_misfire_after_the_fix_is_not_confirmed_and_resets_the_streak():
    trips = ([_trip(d, [2, 0, 0, 0]) for d in (1, 2, 3)] + [_trip(5, [0, 0, 0, 0]), _trip(6, [1, 0, 0, 0])]
             + [_trip(d, [0, 0, 0, 0]) for d in (7, 8)])
    v = _verify(trips, [_note(4)])
    assert (v["state"], v["streak"]) == ("not_confirmed", 2)
    assert "then a misfire on Dec 06; 2 clean trips since." in st.verification_text(MISFIRE_ISSUE, v)


def test_misfire_moving_cylinder_after_a_swap_is_called_out():
    trips = [_trip(d, [2, 0, 0, 0]) for d in (1, 2, 3)] + [_trip(d, [0, 3, 0, 0]) for d in (5, 6, 7)]
    v = _verify(trips, [_note(4)])
    assert v["state"] == "not_confirmed" and v["moved"] == (1, 2, 3, 3)
    assert "cylinder 2 misfired on 3 of 3 trips, where cylinder 1 did before" in st.verification_text(MISFIRE_ISSUE, v)


def test_band_checks_verify_other_metrics():
    pts = [(datetime(2026, 12, d, 18, tzinfo=timezone.utc), v) for d, v in ((5, 9.0), (6, 5.0), (7, 5.5))]
    issue = dict(MISFIRE_ISSUE, metric="ltft_b1_pct@warm_cruise")
    v = st.verification(issue, [_note(4, "Replaced PCV valve", fixes=(issue["metric"],))],
                        st.band_checks(pts, (4.0, 7.0)))
    assert (v["state"], v["streak"], v["last_bad"].day) == ("not_confirmed", 2, 5)
    assert "outside the normal range on Dec 05" in st.verification_text(issue, v)
    no_range = st.verification(issue, [_note(4, fixes=(issue["metric"],))], st.band_checks(pts, None))
    assert no_range["state"] == "no_range"


def test_closed_issue_says_what_it_was_resolved_after():
    closed = dict(MISFIRE_ISSUE, status="closed", closed="2026-12-12T11:00:00Z")
    _, when = st._issue_status(closed, [_note(4), _note(9, "Oil change", fixes=())])
    assert when == "Dec 01 to Dec 12 · resolved after: Swapped coils 1 and 2 (Dec 04)"
    chip, when = st._issue_status(closed, [_note(4, "Oil change", fixes=())])
    assert "Cleared" in chip and "cleared on its own" in when
    late = [_note(20)]  # logged after it closed: not what it was resolved after
    assert "cleared on its own" in st._issue_status(closed, late)[1]


def test_issue_page_shows_how_the_fix_is_going():
    trips = [_trip(d, [2, 0, 0, 0]) for d in (1, 2, 3)] + [_trip(d, [0, 0, 0, 0]) for d in (5, 6)]
    page = st.build_issue_page("mazda6", MISFIRE_ISSUE, trips, [], [], None, NOW, [_note(4)], "?back")
    assert 'class="verify verifying"' in page and "2 of 5 clean trips in a row" in page


def test_note_can_be_tagged_as_a_fix_for_an_open_issue(upload_env):
    s3 = NotesS3()
    r = post(s3, "action=add&date=2026-12-01&note=Swapped+coils&fixes=misfires%40trip&fixes=bogus")
    assert r["headers"]["Location"].endswith("n=added#service")
    [body] = s3.objects.values()
    assert json.loads(body)["fixes"] == ["misfires@trip"]  # unknown names dropped
    table = FakeTable(items() + [_issue("misfires@trip", flags=[{"type": "repeat_cylinder", "cylinder": 1}])],
                      page_size=100)
    page = ucall(u=UKEY, s3=s3, table=table)["body"]
    assert 'name="fixes" value="misfires@trip"' in page and "fix attempt for: <b>Cylinder 1 misfires</b>" in page
    assert "fix for: Cylinder 1 misfires" in page
    view = ucall(k=KEY, s3=s3, table=table)["body"]
    assert 'name="fixes"' not in view  # view link: no form


def test_issue_page_gathers_the_evidence():
    notes_s3 = FakeS3(reports={REPORT_KEY: REPORT})
    resp = call(table=FakeTable(items() + [_issue()], page_size=100), s3=notes_s3,
                i="coolant_temp_c@warm_cruise")
    body = resp["body"]
    assert resp["statusCode"] == 200 and "<script" not in body
    assert "<h1>Coolant temperature, cruise</h1>" in body and "Open" in body
    assert "evidence since Nov 29" in body and "Flagged: shift." in body  # tonight's BASE result wins
    assert 'class="issuespan"' in body
    assert "Trips since it started" in body
    assert "Check the thermostat" in body and "&lt;script&gt;" in body  # report text, escaped
    assert "Nothing in the service log since this started" in body
    assert f"k={KEY}" in body  # back link keeps the key


def test_issue_page_unknown_metric_or_no_issue_is_404():
    assert call(i="nope@x")["statusCode"] == 404
    assert call(i="ltft_b1_pct@warm_cruise")["statusCode"] == 404  # monitored, but no issue


def test_misfire_issue_page_shows_conditions_and_before_after():
    its = _with_misfires([(0, [0, 0, 0, 0], 0), (2, [2, 0, 0, 0], 0), (1, [1, 0, 0, 0], 0),
                          (3, [3, 0, 0, 0], 0), (0, [0, 0, 0, 0], 0)])
    trips = sorted((i for i in its if i["SK"].startswith("TRIP#")), key=lambda t: t["start"])
    trips[1]["misfires"]["events"] = [
        {"t_s": 30, "cyl": 1, "n": 2, "coolant_c": Decimal(40), "rpm": Decimal(800), "speed_kph": 0,
         "load_pct": Decimal(20), "state": "idle"}]
    trips[3]["misfires"]["events"] = [
        {"t_s": 1200, "cyl": 1, "n": 1, "coolant_c": Decimal(90), "rpm": Decimal(1500), "speed_kph": 50,
         "load_pct": Decimal(25), "state": "steady"}]
    flags = [{"type": "repeat_cylinder", "cylinder": 1, "value": 3, "trips_checked": 5, "misfires": 6}]
    issue = _issue("misfires@trip", since=trips[1]["start"], flags=flags)
    note_day = (st._parse(trips[2]["start"]) + timedelta(days=1)).strftime("%Y-%m-%d")
    notes = [{"id": f"{note_day}_abcdef12", "date": note_day, "text": "Swapped coils 1 and 2"}]
    page = st.build_issue_page("mazda6", issue, trips, [], [], None, NOW, notes, "?back")
    assert "<h1>Cylinder 1 misfires</h1>" in page
    assert "Of 3 cylinder 1 misfires: 2 with the engine cold, 2 at idle," in page and "3 at light load" in page
    assert "Swapped coils 1 and 2" in page
    assert "Last 3 trips before: cylinder 1 misfired on 2 of 3." in page
    assert "After (2 trips): cylinder 1 misfired on 1 of 2; misfires by cylinder 1: 3 · 2: 0" in page


def test_misfire_breakdown_needs_a_clear_majority_to_say_it():
    ev = [{"t_s": 10, "cyl": 1, "n": 1, "coolant_c": 40, "rpm": 800, "load_pct": 20, "state": "idle"},
          {"t_s": 2000, "cyl": 1, "n": 1, "coolant_c": 90, "rpm": 2500, "load_pct": 70, "state": "accelerating"}]
    table, total, said = st.misfire_breakdown(ev)
    assert total == 2 and said == []  # 50/50 everywhere: nothing claimed
    assert dict(table["Engine"]) == {"cold (under 80 °C)": 1, "warm": 1}
    _, _, said = st.misfire_breakdown(ev + [dict(ev[0], t_s=20)])
    assert "2 with the engine cold" in said and "2 at idle" in said


def _issue_get(qs, table, s3):
    event = {"requestContext": {"http": {"method": "GET"}}, "queryStringParameters": qs}
    return h.handler(event, table=table, s3=s3, ssm=KeysSSM(BOTH), now=NOW)


def test_issue_page_tried_something_box_on_the_upload_link_only(upload_env):
    s3 = NotesS3()
    misfire = _issue("misfires@trip", flags=[{"type": "repeat_cylinder", "cylinder": 1}])
    table = FakeTable(items() + [misfire], page_size=100)
    up = _issue_get({"u": UKEY, "v": "mazda6", "i": "misfires@trip"}, table, s3)
    assert 'id="tried"' in up["body"] and 'name="fixes" value="misfires@trip"' in up["body"]
    assert "form-action 'self'" in up["headers"]["Content-Security-Policy"]
    view = _issue_get({"k": KEY, "v": "mazda6", "i": "misfires@trip"}, table, s3)
    assert 'id="tried"' not in view["body"] and "form-action 'none'" in view["headers"]["Content-Security-Policy"]
    closed = FakeTable(items() + [dict(misfire, status="closed", closed="2026-12-05T11:00:00Z")], page_size=100)
    assert 'id="tried"' not in _issue_get({"u": UKEY, "v": "mazda6", "i": "misfires@trip"}, closed, s3)["body"]


def test_tried_something_saves_a_fix_and_returns_to_the_issue(upload_env):
    s3 = NotesS3()
    r = post(s3, "action=add&date=2026-12-06&note=Swapped+coils&fixes=misfires%40trip&issue=misfires%40trip")
    assert r["statusCode"] == 303 and "i=misfires%40trip" in r["headers"]["Location"]
    assert r["headers"]["Location"].endswith("n=added#tried")
    [body] = s3.objects.values()
    assert json.loads(body)["fixes"] == ["misfires@trip"]
    odd = post(s3, "action=add&date=2026-12-06&note=x&issue=https%3A%2F%2Fevil")  # unknown: back to the log
    assert odd["headers"]["Location"].endswith("#service") and "evil" not in odd["headers"]["Location"]


def test_issue_evidence_shows_outside_temperature_and_speed():
    its = items() + [_issue()]
    trips = [i for i in its if i["SK"].startswith("TRIP#")]
    for t in trips:
        t["driving"] = {"avg_moving_kph": Decimal("63.4")}
    sums = [i for i in its if "GSI1PK" in i]
    sums.append({"trip_id": trips[-1]["trip_id"], "parameter": "ambient_temp_c", "unit": "degC",
                 "start": trips[-1]["start"], "summary_version": trips[-1].get("summary_version", 1),
                 "windows": {"all": {"count": Decimal(100), "median": Decimal("-3")}}})
    page = st.build_issue_page("mazda6", _issue(), trips, sums, [], None, NOW)
    assert "<th>Outside</th><th>km/h</th>" in page
    assert "<td>-3 °C</td><td>63</td>" in page


def test_driving_section_shows_warm_up_and_cold_use():
    its = items()
    trips = [i for i in its if i["SK"].startswith("TRIP#")]
    for n, t in enumerate(trips):
        t["driving"] = {"distance_km": Decimal(10), "duration_s": Decimal(1200), "top_speed_kph": Decimal(90)}
        t["warmup"] = {"start_c": Decimal(10), "warm_min": Decimal(5 + n % 3), "cold_min": Decimal(3),
                       "cold_hard_min": Decimal("0.5")}
    body = call(table=FakeTable(its, page_size=100), r="all")["body"]
    assert "Warm-up time (cold starts)" in body and "Hard use while cold" in body
    assert "Median warm-up" in body and "6.0 min" in body and "Hard use cold" in body


def test_report_is_collapsed_with_the_headline_showing():
    body = call(s3=FakeS3(reports={REPORT_KEY: REPORT}))["body"]
    assert '<details class="card report"><summary>' in body and "<details open" not in body
    summary = body[body.index('<details class="card report">'):body.index("</summary>")]
    assert "Coolant &lt;b&gt;runs&lt;/b&gt; warm" in summary and "1 finding" in summary
    assert "<b>Coolant temperature, cruise</b>:" in body  # readable name, not coolant_temp_c@warm_cruise


def test_misfire_tile_names_the_flagged_cylinders():
    its = _with_misfires([(4, [4, 0, 0, 1], 0), (1, [1, 0, 0, 1], 0), (2, [2, 0, 0, 1], 0)])
    its.append({"PK": "VEH#mazda6", "SK": "BASE#misfires#trip", "param": "misfires", "window": "trip",
                "status": "flagged", "flags": [
                    {"type": "repeat_cylinder", "cylinder": Decimal(1), "value": Decimal(3), "trips_checked": Decimal(3)},
                    {"type": "repeat_cylinder", "cylinder": Decimal(4), "value": Decimal(3), "trips_checked": Decimal(3)}]})
    body = call(table=FakeTable(its, page_size=100), r="all")["body"]
    tile = body[body.index('<span class="tname">Misfires</span>'):][:200]
    assert "⚠" in tile and "cyl 1/4 · 3 of 3" in tile


def test_one_warning_when_an_issue_is_open_and_sections_are_reachable():
    body = call(table=FakeTable(items() + [_issue()], page_size=100))["body"]
    assert "metric flagged" not in body and "⚠ 1 open issue" in body  # not said twice
    for sec in ("engine", "transmission", "electrical", "driving", "context"):
        assert f'href="#sec-{sec}"' in body and f'id="sec-{sec}"' in body
    assert '<details class="section" id="sec-context">' in body and "<details class=\"section\" id=\"sec-context\" open" not in body


def test_gears_card_and_upshift_chart():
    its = items()
    for t in (i for i in its if i["SK"].startswith("TRIP#")):
        t["gears"] = {"time_s": {"1": Decimal(100), "2": Decimal(100), "6": Decimal(200)},
                      "upshift_rpm": {"1-2": Decimal(1300), "5-6": Decimal(1800)}, "upshifts": Decimal(40),
                      "upshift_rpm_median": Decimal(1500)}
    body = call(table=FakeTable(its, page_size=100), r="all")["body"]
    assert 'id="gears"' in body and "Upshift RPM per trip" in body
    assert "1st-2nd <b>50%</b>" in body and "6th <b>50%</b>" in body
    assert "1→2" in body and "1,300" in body


def test_flagged_card_mentions_a_beyond_range_outside_temperature():
    its = items()
    base = next(i for i in its if i["SK"] == "BASE#coolant_temp_c#warm_cruise")
    base["outside"] = {"latest_c": Decimal(38), "learned_c": [Decimal(13), Decimal(33)], "beyond": "hotter"}
    body = call(table=FakeTable(its, page_size=100))["body"]
    assert "Outside 38 °C on the latest trip, hotter than any trip in the normal range (13 to 33 °C)" in body


def test_rolling_median_follows_a_step_and_ignores_one_off_trips():
    t = [NOW + timedelta(days=i) for i in range(10)]
    step = st.rolling_median(list(zip(t, [2, 2, 2, 2, 2, 9, 9, 9, 9, 9])))
    assert [v for _, v in step] == [2, 2, 2, 2, 2, 9, 9, 9, 9, 9]  # a real step shows where it happens
    spike = st.rolling_median(list(zip(t, [2, 2, 2, 2, 8, 2, 2, 2, 2, 2])))
    assert all(v == 2 for _, v in spike)  # one odd trip doesn't bend the line (its dot still shows)
    line = [v for _, v in st.smoothed(list(zip(t, [2, 2, 2, 2, 2, 9, 9, 9, 9, 9])))]
    assert line[:4] == [2, 2, 2, 2] and line[-4:] == [9, 9, 9, 9] and line == sorted(line)
    flicker = [v for _, v in st.smoothed(list(zip(t, [87, 89] * 5)))]
    assert max(flicker[2:-2]) - min(flicker[2:-2]) < 1  # a 2-degree flicker shrinks to under a third


def test_charts_draw_the_smoothed_line_over_faded_dots_but_counts_stay_raw():
    pts = [(NOW + timedelta(days=i), float(v)) for i, v in enumerate([2, 3, 2, 3, 2, 3, 2])]
    svg = st.svg_chart(pts, pts[0][0], pts[-1][0], band=(0, 10, 5))
    assert svg.count('class="line smooth"') == 1 and svg.count('class="dot faint"') == 6
    assert svg.count('class="dot"') == 1  # the latest trip stays solid
    raw = st.svg_chart(pts, pts[0][0], pts[-1][0], smooth=False)
    assert "smooth" not in raw and "faint" not in raw and 'class="line"' in raw
    few = st.svg_chart(pts[:3], pts[0][0], pts[2][0])
    assert "smooth" not in few  # too few trips to smooth: plain line

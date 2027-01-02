# Tests the tuning review (ADR 0012): bounded settings in the rules, the replay and backtest, the fake-Claude review, the Tuning page routes, the monthly run and the digest line.
import json
from datetime import timedelta

import pytest

from evals import data
from lambdas.baseline import baseline as bl
from lambdas.baseline import handler as bh
from lambdas.report import report as rp
from lambdas.stats import handler as h
from lambdas.stats import stats as st
from lambdas.stats import tuning as tu
from tests.unit.test_ai import AIS3, FakeClient, resp, text
from tests.unit.test_baseline_handler import FakeS3 as BaselineS3
from tests.unit.test_baseline_handler import FakeTable, trip_items
from tests.unit.test_stats import BOTH, KEY, UKEY, KeysSSM

COOLANT = "coolant_temp_c@warm_cruise"


# --- settings in the rules ---

def test_only_bounded_settings_survive():
    assert bl.tunable()[COOLANT]["floor"] == (3.0, 1.5, 9.0)
    assert "lockup_pct@warm_cruise" not in bl.tunable()  # limits-only: nothing to tune
    clean = bl.clean_tuning({COOLANT: {"floor": 4, "high": 200}, "ltft_b1_pct@warm_idle": {"floor": 50},
                             "misfires@trip": {"min_trips": 2.5}, "nope@all": {"floor": 1}})
    assert clean == {COOLANT: {"floor": 4.0}}
    assert bl.clean_tuning({"misfires@trip": {"min_trips": 4}}) == {"misfires@trip": {"min_trips": 4}}


def test_a_tuned_floor_changes_the_result_and_is_marked():
    trips, sums, *_ = data.build(coolant_spikes=True)
    version = 7
    plain = {r["metric"]: r for r in bl.evaluate_vehicle(trips, sums, version)}
    tuned = {r["metric"]: r for r in bl.evaluate_vehicle(trips, sums, version, tuning={COOLANT: {"floor": 9}})}
    assert float(tuned[COOLANT]["baseline"]["threshold"]) == 9.0 > float(plain[COOLANT]["baseline"]["threshold"])
    assert tuned[COOLANT]["tuned"] == {"floor": 9.0} and "tuned" not in plain[COOLANT]
    assert bl.evaluate_vehicle(trips, sums, version, tuning={COOLANT: {"floor": 99}})[3].get("tuned") is None


def test_baseline_reads_the_settings_file():
    key = "config/vehicle_id=a/tuning.json"
    s3 = BaselineS3(["a"], {key: {"settings": {"ltft_b1_pct@warm_cruise": {"floor": 4.5}}}})
    assert bh.load_tuning(s3, "bucket", "a") == {"ltft_b1_pct@warm_cruise": {"floor": 4.5}}
    assert bh.load_tuning(BaselineS3(["a"]), "bucket", "a") == {}
    t = FakeTable(trip_items("a", 8))
    out = bh.handler({}, s3=s3, table=t, events=type("E", (), {"put_events": lambda self, Entries: {}})())
    assert out["vehicles"][0]["tuned"] == ["ltft_b1_pct@warm_cruise"]
    assert t.items[("VEH#a", "BASE#ltft_b1_pct#warm_cruise")]["tuned"] == {"floor": 4.5}


# --- replay, validation, backtest ---

def test_replay_counts_one_trip_flags():
    rep = [("d1", []), ("d2", ["unusual_trip"]), ("d3", []), ("d4", ["shift"]), ("d5", ["shift"]), ("d6", [])]
    s = tu.replay_summary(rep)
    assert s["trips_flagged"] == 3 and s["one_trip_flags"] == 1 and s["one_trip_flag_dates"] == ["d2"]


def test_validate_keeps_only_real_bounded_changes():
    raw = {"proposals": [
        {"metric": COOLANT, "setting": "floor", "proposed": 4.5, "reason": "ok"},
        {"metric": COOLANT, "setting": "floor", "proposed": 5, "reason": "dup"},
        {"metric": "ltft_b1_pct@warm_idle", "setting": "floor", "proposed": 20, "reason": "too big"},
        {"metric": "misfires@trip", "setting": "floor", "proposed": 2, "reason": "wrong setting"},
        {"metric": "ctrl_module_v@all", "setting": "floor", "proposed": 0.3, "reason": "same as now"},
    ]}
    kept, rejected = tu.validate(raw, {})
    assert [(p["metric"], p["current"], p["proposed"]) for p in kept] == [(COOLANT, 3.0, 4.5)]
    assert [r["rejected"] for r in rejected] == ["duplicate", "outside the allowed range",
                                                 "not a setting that can be tuned", "no change"]


def test_backtest_warns_before_hiding_a_real_issue():
    trips, sums, base, issues, notes = data.build(fix_day="2026-12-24")
    quiet = tu.backtest(trips, sums, issues, notes, {}, "misfires@trip", "min_trips", 4, data.NOW)
    assert quiet["proposed"]["trips_flagged"] < quiet["current"]["trips_flagged"]
    n_trips, n_sums, *_ = data.build(coolant_spikes=True)
    noisy = tu.backtest(n_trips, n_sums, issues, notes, {}, COOLANT, "floor", 6.0, data.NOW)
    assert noisy["current"]["one_trip_flags"] == 3 and noisy["proposed"]["one_trip_flags"] == 0
    fake_open = [dict(issues[1], metric="ltft_b1_pct@warm_cruise")]
    hide = tu.backtest(trips, sums, fake_open, notes, {}, "ltft_b1_pct@warm_cruise", "floor", 9.0, data.NOW)
    assert hide["would_miss_real"] and "Warning" in tu.backtest_text(hide)


REVIEW_JSON = {"summary": "Coolant flagged after 5 trips; 3 were one-trip flags.",
               "proposals": [{"metric": COOLANT, "setting": "floor", "proposed": 6, "reason": "3 one-trip flags."},
                             {"metric": COOLANT, "setting": "floor", "proposed": 50, "reason": "way out"}],
               "insights": ["Warm-up went from 5.0 to 7.3 minutes as it got colder."]}


def review_client(doc=REVIEW_JSON):
    return FakeClient(resp(text(json.dumps(doc))))


def test_review_runs_validates_and_backtests():
    trips, sums, base, issues, notes = data.build(coolant_spikes=True)
    client = review_client()
    doc = tu.run(client, trips, sums, base, issues, notes, {}, data.NOW)
    [p] = doc["proposals"]
    assert p["proposed"] == 6.0 and p["status"] == "pending" and "one-trip flags 3 → 0" in p["backtest_text"]
    assert doc["rejected"][0]["rejected"] == "outside the allowed range"
    call = client.calls[0]
    assert call["output_config"]["format"]["type"] == "json_schema" and call["fallbacks"] == "default"
    sent = json.loads(call["messages"][0]["content"].split("\n\n", 1)[1])
    assert {m["metric"] for m in sent["metrics"]} == set(bl.tunable())


# --- the Tuning page and its actions ---

@pytest.fixture(autouse=True)
def env(monkeypatch):
    for k, v in {"STATS_KEY_PARAM": "/drivewise/stats-key", "UPLOAD_KEY_PARAM": "/drivewise/upload-key",
                 "ANTHROPIC_KEY_PARAM": "/drivewise/anthropic-api-key", "DATA_BUCKET": "bucket",
                 "RAW_BUCKET": "bucket"}.items():
        monkeypatch.setenv(k, v)
    h._keys.clear()


def story_table(**kw):
    trips, sums, base, issues, notes = data.build(**kw)
    items = trips + sums + base + issues
    for i in items:
        i["PK"] = "VEH#mazda6"
    return FakeTable(items, page_size=1000)


def story_s3():
    s3 = AIS3()
    s3.vehicles = ["mazda6"]
    return s3


def call(s3, table, method="GET", body=None, u=UKEY, client=None, **qs):
    auth = {"u": u} if u else {"k": KEY}
    event = {"requestContext": {"http": {"method": method}},
             "queryStringParameters": {**auth, "v": "mazda6", **qs}, **({"body": body} if body else {})}
    return h.handler(event, table=table, s3=s3, ssm=KeysSSM(BOTH), now=data.NOW, ai_client=client)


def test_review_accept_and_reset_from_the_page():
    s3, table = story_s3(), story_table(coolant_spikes=True)
    empty = call(s3, table, p="tuning")["body"]
    assert "No review yet" in empty and "Run review now" in empty and "every rule uses its default" in empty
    r = call(s3, table, "POST", "action=review", client=review_client())
    assert r["headers"]["Location"].endswith("p=tuning&n=reviewed")
    review = json.loads(s3.objects["advice/vehicle_id=mazda6/tuning/latest.json"])
    pid = review["proposals"][0]["id"]
    page = call(s3, table, p="tuning", n="reviewed")["body"]
    assert "Review finished." in page and "Warm-up went from 5.0 to 7.3" in page and "Accept" in page
    assert "1 more dropped" in page
    view = call(s3, table, u=None, p="tuning")["body"]
    assert "3 one-trip flags." in view and "Accept" not in view and "Run review now" not in view
    r = call(s3, table, "POST", f"action=tune_accept&pid={pid}")
    assert r["headers"]["Location"].endswith("n=tune_accepted")
    config = json.loads(s3.objects["config/vehicle_id=mazda6/tuning.json"])
    assert config["settings"] == {COOLANT: {"floor": 6.0}}
    assert config["log"][0]["from"] == 3.0 and config["log"][0]["to"] == 6.0
    assert call(s3, table, "POST", f"action=tune_accept&pid={pid}")["headers"]["Location"].endswith("n=tune_bad")
    page = call(s3, table, p="tuning")["body"]
    assert "<b>6 °C</b> (tuned)" in page and "Accepted" in page and "Reset" in page
    r = call(s3, table, "POST", f"action=tune_reset&metric=coolant_temp_c%40warm_cruise&setting=floor")
    assert r["headers"]["Location"].endswith("n=tune_reset")
    config = json.loads(s3.objects["config/vehicle_id=mazda6/tuning.json"])
    assert config["settings"] == {} and config["log"][-1]["why"] == "reset to the default"


def test_a_tampered_proposal_is_refused():
    s3, table = story_s3(), story_table(coolant_spikes=True)
    call(s3, table, "POST", "action=review", client=review_client())
    key = "advice/vehicle_id=mazda6/tuning/latest.json"
    review = json.loads(s3.objects[key])
    review["proposals"][0]["proposed"] = 100  # outside the bounds
    s3.objects[key] = json.dumps(review).encode()
    r = call(s3, table, "POST", f"action=tune_accept&pid={review['proposals'][0]['id']}")
    assert r["headers"]["Location"].endswith("n=tune_bad")
    assert "config/vehicle_id=mazda6/tuning.json" not in s3.objects


def test_dismiss_and_too_few_trips():
    s3, table = story_s3(), story_table(coolant_spikes=True)
    call(s3, table, "POST", "action=review", client=review_client())
    pid = json.loads(s3.objects["advice/vehicle_id=mazda6/tuning/latest.json"])["proposals"][0]["id"]
    assert call(s3, table, "POST", f"action=tune_dismiss&pid={pid}")["headers"]["Location"].endswith("n=tune_dismissed")
    client = FakeClient()
    r = call(story_s3(), story_table(n_trips=10), "POST", "action=review", client=client)
    assert r["headers"]["Location"].endswith("n=review_early") and client.calls == []


def test_view_link_cannot_change_anything():
    s3, table = story_s3(), story_table()
    event = {"requestContext": {"http": {"method": "POST"}}, "queryStringParameters": {"k": KEY, "v": "mazda6"},
             "body": "action=review"}
    assert h.handler(event, table=table, s3=s3, ssm=KeysSSM(BOTH), now=data.NOW)["statusCode"] == 404


def test_monthly_run_reviews_every_vehicle_and_the_url_cannot_trigger_it():
    s3, table = story_s3(), story_table(coolant_spikes=True)
    out = h.handler({"tuning_review": True}, table=table, s3=s3, now=data.NOW, ai_client=review_client())
    assert out == {"tuning_review": {"mazda6": "reviewed"}}
    assert "advice/vehicle_id=mazda6/count-2027-01-01.json" not in s3.objects  # not against the daily cap
    sneaky = {"requestContext": {"http": {"method": "GET"}}, "queryStringParameters": {}, "tuning_review": True}
    assert h.handler(sneaky, table=table, s3=story_s3(), ssm=KeysSSM(BOTH), now=data.NOW)["statusCode"] == 404


def test_main_page_links_tuning_and_cards_say_when_tuned():
    its = data.build()
    base = [dict(b, tuned={"floor": 4.5}) if b["param"] == "coolant_temp_c" else b for b in its[2]]
    page = st.build_page("mazda6", its[0], its[1], base, None, data.NOW, "90", lambda **kw: "?" + "&".join(
        f"{k}={v}" for k, v in kw.items()), (), None, its[4], None, its[3])
    assert "p=tuning" in page and "Tuned: floor 4.5" in page


# --- the Sunday digest ---

def test_digest_mentions_waiting_proposals_and_this_weeks_insights():
    review = {"created_at": "2026-12-30T12:00:00Z", "insights": ["Warm-up is longer in the cold."],
              "proposals": [{"status": "pending"}, {"status": "accepted"}]}
    t = rp.tuning_summary(review, data.NOW)
    assert t == {"pending": 1, "insights": ["Warm-up is longer in the cold."]}
    old = rp.tuning_summary(dict(review, created_at="2026-11-01T12:00:00Z"), data.NOW)
    assert old == {"pending": 1, "insights": []}
    assert rp.tuning_summary({**review, "proposals": []}, data.NOW + timedelta(days=30)) is None
    week = {"trips": 3, "km": 40, "last_drive": "2026-12-31T08:00:00Z", "days_since_last": 1,
            "open": [], "closed": [], "tuning": t}
    _, body = rp.render_email("mazda6", {"headline": "h", "findings": [], "data_notes": ""}, "all_good",
                              "digest", "2027-01-03", "https://x/?k=1&v=mazda6", week)
    assert "Warm-up is longer in the cold." in body and "1 proposed rule setting change waiting" in body
    assert "https://x/?k=1&v=mazda6&p=tuning" in body

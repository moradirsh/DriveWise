# Tests the report step with a fake Claude: when it reports, how serious it says things are, and that Claude can't add or drop findings.
import json
from datetime import datetime, timezone
from types import SimpleNamespace

import anthropic
import httpx2
import pytest

from lambdas.report import handler as h
from lambdas.report import report as rp

MONDAY = datetime(2026, 11, 30, 11, tzinfo=timezone.utc)
SUNDAY = datetime(2026, 11, 29, 11, tzinfo=timezone.utc)


def result(metric, flags=(), status=None):
    return {"PK": "VEH#car", "SK": f"BASE#{metric.replace('@', '#')}", "metric": metric,
            "status": status or ("flagged" if flags else "ok"), "n_trips": 20,
            "why": "Long-term fuel trim ...", "latest": {"value": 9.4},
            "baseline": {"median": 5.5, "threshold": 3.0}, "recent_median": 9.0,
            "flags": [{"type": t, "value": 9.0, "baseline": 5.5} for t in flags]}


OK = [result("ltft_b1_pct@warm_cruise"), result("coolant_temp_c@warm_cruise")]
SHIFT = [result("ltft_b1_pct@warm_cruise", ["shift"]), result("coolant_temp_c@warm_cruise")]


# --- pure rules ---

def test_severity_comes_from_flag_types():
    assert rp.severity(OK) == "all_good"
    assert rp.severity(SHIFT) == "keep_an_eye"
    assert rp.severity([result("a", ["unusual_trip"]), result("b", ["out_of_range"])]) == "get_it_checked"


def test_reports_new_flags_only_once():
    sig = rp.flag_signature(SHIFT)
    assert rp.should_report(SHIFT, [], digest=False)
    assert not rp.should_report(SHIFT, sig, digest=False)      # same flag next night
    assert not rp.should_report(OK, sig, digest=False)         # flag cleared: no email
    assert rp.should_report(OK, sig, digest=True)              # but the digest still goes


def test_validate_drops_invented_findings_and_fills_missing_ones():
    two = [result("ltft_b1_pct@warm_cruise", ["shift"]), result("battery_soc_pct@all", ["trend"])]
    claude_said = {"headline": "h", "data_notes": "", "findings": [
        {"metric": "ltft_b1_pct@warm_cruise", "explanation": "e", "likely_causes": [], "next_check": "n"},
        {"metric": "ltft_b1_pct@warm_cruise", "explanation": "dup", "likely_causes": [], "next_check": "n"},
        {"metric": "coolant_temp_c@warm_cruise", "explanation": "not flagged!", "likely_causes": [], "next_check": "n"},
    ]}
    v = rp.validate(claude_said, two)
    assert [f["metric"] for f in v["findings"]] == ["ltft_b1_pct@warm_cruise", "battery_soc_pct@all"]
    assert v["findings"][0]["explanation"] == "e"
    assert "trend" in v["findings"][1]["explanation"]  # rule-based stand-in


def test_prompt_contains_only_rule_results():
    p = rp.prompt_payload("car", SHIFT)
    assert p["flagged_metrics"] == ["ltft_b1_pct@warm_cruise"]
    assert {"PK", "SK"}.isdisjoint(p["metrics"][0])
    json.dumps(p)  # serializable


# --- handler with fakes ---

class FakeTable:
    def __init__(self, base_items, state=None):
        self.items = {(i["PK"], i["SK"]): i for i in base_items}
        if state is not None:
            self.items[("VEH#car", "REPORT#state")] = {"PK": "VEH#car", "SK": "REPORT#state",
                                                     "signature": state}

    def query(self, KeyConditionExpression, ExpressionAttributeValues):
        v = ExpressionAttributeValues
        return {"Items": [i for k, i in sorted(self.items.items())
                          if k[0] == v[":pk"] and k[1].startswith(v[":p"])]}

    def get_item(self, Key):
        item = self.items.get((Key["PK"], Key["SK"]))
        return {"Item": item} if item else {}

    def put_item(self, Item):
        self.items[(Item["PK"], Item["SK"])] = Item


class Recorder:
    def __init__(self):
        self.calls = []

    def put_object(self, **kw):
        self.calls.append(kw)

    def publish(self, **kw):
        self.calls.append(kw)


class FakeClaude:
    def __init__(self, text=None, stop="end_turn", error=None):
        self.text, self.stop, self.error, self.requests = text, stop, error, []
        self.beta = SimpleNamespace(messages=SimpleNamespace(create=self._create))

    def _create(self, **kw):
        self.requests.append(kw)
        if self.error:
            raise self.error
        return SimpleNamespace(stop_reason=self.stop, model="claude-opus-5-5",
                               content=[SimpleNamespace(type="thinking", thinking=""),
                                        SimpleNamespace(type="text", text=self.text or "")])


GOOD = json.dumps({"headline": "Fuel trim crept up.", "data_notes": "", "findings": [
    {"metric": "ltft_b1_pct@warm_cruise", "explanation": "LTFT is +9% vs a normal +5.5%.",
     "likely_causes": ["small vacuum leak", "dirty MAF sensor"], "next_check": "Check intake hoses."}]})


@pytest.fixture(autouse=True)
def env(monkeypatch):
    monkeypatch.setenv("REPORT_BUCKET", "bucket")
    monkeypatch.setenv("REPORT_TOPIC_ARN", "arn:aws:sns:us-west-2:1:reports")


def run(items, state=None, claude=None, now=MONDAY, event=None):
    t, s3, sns = FakeTable(items, state), Recorder(), Recorder()
    out = h.handler(event or {"detail": {"vehicle": "car"}}, table=t, s3=s3, sns=sns,
                    claude=claude or FakeClaude(GOOD), now=now)
    return out, t, s3.calls, sns.calls


def test_new_flag_sends_claude_report():
    claude = FakeClaude(GOOD)
    out, t, s3, sns = run(SHIFT, state=[], claude=claude)
    assert out["status"] == "sent" and out["level"] == "keep_an_eye"
    assert out["written_by"] == "claude-opus-5-5"
    req = claude.requests[0]
    assert req["model"] == "claude-opus-5-5"
    assert req["output_config"]["format"]["schema"] == rp.REPORT_SCHEMA
    assert "keep an eye on" in sns[0]["Subject"] and "intake hoses" in sns[0]["Message"]
    assert s3[0]["Key"] == "reports/vehicle_id=car/2026-11-30_alert.json"
    assert t.items[("VEH#car", "REPORT#state")]["signature"] == ["ltft_b1_pct@warm_cruise:shift"]


def test_same_flag_next_night_is_skipped_but_state_kept():
    claude = FakeClaude(GOOD)
    out, t, s3, sns = run(SHIFT, state=rp.flag_signature(SHIFT), claude=claude)
    assert out["status"] == "skipped" and not s3 and not sns and not claude.requests


def test_all_ok_digest_does_not_call_claude():
    claude = FakeClaude(GOOD)
    out, _, _, sns = run(OK, claude=claude, now=SUNDAY)
    assert out["status"] == "sent" and out["level"] == "all_good" and out["written_by"] == "rules"
    assert not claude.requests and "all normal" in sns[0]["Subject"]


def test_refusal_still_sends_rule_based_report():
    out, _, _, sns = run(SHIFT, state=[], claude=FakeClaude(stop="refusal"))
    assert out["status"] == "sent" and out["written_by"] == "rules"
    assert "shift" in sns[0]["Message"] and "unavailable" in sns[0]["Message"]


def test_bedrock_error_still_sends_rule_based_report():
    req = httpx2.Request("POST", "https://api.anthropic.com/v1/messages")
    err = anthropic.PermissionDeniedError("denied", response=httpx2.Response(403, request=req), body=None)
    out, _, _, sns = run(SHIFT, state=[], claude=FakeClaude(error=err))
    assert out["written_by"] == "rules" and "403" in sns[0]["Message"]


def test_garbage_output_still_sends_rule_based_report():
    out, _, _, _ = run(SHIFT, state=[], claude=FakeClaude("not json"))
    assert out["status"] == "sent" and out["written_by"] == "rules"


def test_manual_invoke_with_force():
    out, _, _, sns = run(SHIFT, state=rp.flag_signature(SHIFT),
                         event={"vehicle_id": "car", "digest": False, "force": True})
    assert out["status"] == "sent" and sns


def test_no_baseline_yet():
    out, *_ = run([])
    assert out["status"] == "no_baseline"


def test_use_claude_calls_model_even_without_flags():
    claude = FakeClaude(json.dumps({"headline": "All normal.", "data_notes": "", "findings": []}))
    out, _, _, sns = run(OK, claude=claude,
                         event={"vehicle_id": "car", "force": True, "use_claude": True})
    assert claude.requests and out["written_by"] == "claude-opus-5-5"
    assert sns[0]["Message"].startswith("All normal.")


def test_anthropic_provider_asks_for_server_side_fallback():
    claude = FakeClaude(GOOD)
    run(SHIFT, state=[], claude=claude)
    req = claude.requests[0]
    assert req["fallbacks"] == "default"
    assert req["betas"] == ["server-side-fallback-2026-07-01"]


def test_bedrock_provider_sends_no_server_side_fallback(monkeypatch):
    monkeypatch.setattr(h, "PROVIDER", "bedrock")
    claude = FakeClaude(GOOD)
    run(SHIFT, state=[], claude=claude)
    assert "fallbacks" not in claude.requests[0] and "betas" not in claude.requests[0]


class FakeSSM:
    def __init__(self):
        self.calls = []

    def get_parameter(self, Name, WithDecryption):
        self.calls.append((Name, WithDecryption))
        return {"Parameter": {"Value": "sk-test"}}


def test_api_key_comes_from_ssm_once_and_decrypted(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_KEY_PARAM", "/drivewise/anthropic-api-key")
    monkeypatch.setattr(h, "_api_key", None)
    ssm = FakeSSM()
    c1 = h.make_claude(ssm=ssm)
    h.make_claude(ssm=ssm)
    assert ssm.calls == [("/drivewise/anthropic-api-key", True)]  # cached after first read
    assert isinstance(c1, anthropic.Anthropic) and c1.api_key == "sk-test"


# --- link to the stats page (ADR 0008) ---

class FakeStatsSSM:
    def __init__(self, fail=False):
        self.fail, self.calls = fail, 0

    def get_parameter(self, Name, WithDecryption):
        self.calls += 1
        if self.fail:
            raise RuntimeError("ParameterNotFound")
        assert Name == "/drivewise/stats-key" and WithDecryption
        return {"Parameter": {"Value": "abc123"}}


def _send_with(monkeypatch, ssm):
    monkeypatch.setenv("STATS_URL", "https://x.lambda-url.us-west-2.on.aws/")
    monkeypatch.setenv("STATS_KEY_PARAM", "/drivewise/stats-key")
    t, s3, sns = FakeTable(SHIFT, []), Recorder(), Recorder()
    out = h.handler({"detail": {"vehicle": "car"}}, table=t, s3=s3, sns=sns,
                    claude=FakeClaude(GOOD), now=MONDAY, ssm=ssm)
    return out, sns.calls


def _email_body(sns_calls):
    return str(sns_calls)


def test_email_links_to_the_stats_page(monkeypatch):
    out, sns = _send_with(monkeypatch, FakeStatsSSM())
    assert out["status"] == "sent"
    body = _email_body(sns)
    assert "https://x.lambda-url.us-west-2.on.aws/?k=abc123&v=car" in body
    # each finding links straight to its issue page, and there's a link to all issues
    assert "Details: https://x.lambda-url.us-west-2.on.aws/?k=abc123&v=car&i=ltft_b1_pct%40warm_cruise" in body
    assert "All issues and fixes: https://x.lambda-url.us-west-2.on.aws/?k=abc123&v=car&p=issues" in body


def test_email_still_goes_out_when_the_link_fails(monkeypatch):
    out, sns = _send_with(monkeypatch, FakeStatsSSM(fail=True))
    assert out["status"] == "sent" and sns
    assert "lambda-url" not in _email_body(sns)


def test_no_link_when_stats_page_not_configured():
    out, _, _, sns = run(SHIFT, state=[])  # STATS_URL unset
    assert out["status"] == "sent"
    assert "Charts for every metric" not in str(sns) and "Details:" not in str(sns)


def test_repeat_cylinder_is_keep_an_eye_and_explained_to_the_model():
    from lambdas.report import report as rpt
    r = [{"metric": "misfires@trip", "status": "flagged", "n_trips": 7,
          "flags": [{"type": "repeat_cylinder", "cylinder": 1, "value": 4, "trips_checked": 5, "misfires": 12}]}]
    assert rpt.severity(r) == "keep_an_eye"
    flag = rpt.prompt_payload("car", r)["metrics"][0]["flags"][0]
    assert flag["cylinder"] == 1 and "same cylinder" in flag["meaning"]


def test_prompt_is_written_for_a_mechanically_literate_owner():
    from lambdas.report import report as rpt
    p = rpt.SYSTEM_PROMPT
    assert "not a mechanic" not in p and "mechanically literate" in p
    assert "Do not invent specifics" in p  # technical tone must not invite made-up bulletins/part numbers
    assert "headline is one plain sentence" in p


def test_fallback_findings_read_as_sentences():
    from lambdas.report import report as rpt
    results = [
        {"metric": "ltft_b1_pct@warm_cruise", "flags": [
            {"type": "shift", "value": 8.6, "baseline": 1.56, "delta": 7.04, "threshold": 3.0}]},
        {"metric": "atf_temp_c@warm_cruise", "flags": [{"type": "out_of_range", "value": 107.0, "limits": [None, 105]}]},
        {"metric": "misfires@trip", "flags": [
            {"type": "repeat_cylinder", "cylinder": 1, "value": 4, "trips_checked": 5, "misfires": 9}]},
        {"metric": "x@all", "flags": [{"type": "shift"}]},  # numbers missing: generic text, no crash
    ]
    text = [f["explanation"] for f in rpt.fallback_report(results, "test")["findings"]]
    assert text[0] == "Median of the last 3 trips 8.6 vs normal 1.56 (+7.04, threshold ±3)."
    assert text[1] == "Latest trip 107, outside the limit (≤ 105)."
    assert text[2] == "Cylinder 1 misfired on 4 of the last 5 trips (9 misfires)."
    assert text[3].startswith("shift: 2 or more of the last 3 trips")


def test_outside_temperature_reaches_the_model_and_the_rule_text():
    from lambdas.report import report as rpt
    r = result("coolant_temp_c@warm_cruise", ["unusual_trip"])
    r["outside"] = {"latest_c": 38, "learned_c": [13, 33], "beyond": "hotter"}
    m = rpt.prompt_payload("car", [r])["metrics"][0]
    assert m["outside_temp"] == {"latest_trip_c": 38, "normal_learned_between_c": [13, 33],
                                 "latest_beyond_learned": "hotter"}
    assert "outside_temp" in rpt.SYSTEM_PROMPT and "do not dismiss it" in rpt.SYSTEM_PROMPT
    text = rpt.fallback_report([r], "test")["findings"][0]["explanation"]
    assert "Outside 38 °C on the latest trip, hotter than any trip in the normal range (13 to 33 °C)" in text
    assert "outside_temp" not in rpt.prompt_payload("car", [result("ltft_b1_pct@warm_cruise", ["shift"])])["metrics"][0]


def _trip(day, km=20.0):
    return {"PK": "VEH#car", "SK": f"TRIP#2026-11-{day:02d}T18:00:00Z#t{day}", "start": f"2026-11-{day:02d}T18:00:00Z",
            "driving": {"distance_km": km}}


def _iss(metric, status, since, closed=None, flags=()):
    i = {"PK": "VEH#car", "SK": f"ISSUE#{metric}#{since}", "metric": metric, "status": status,
         "opened": since, "since": since, "flags": list(flags)}
    if closed:
        i["closed"] = closed
    return i


def test_digest_summarises_the_week():
    items = OK + [_trip(24), _trip(26, 30.4), _trip(28, 12.0),
                  _iss("misfires@trip", "open", "2026-11-20T11:00:00Z", flags=[{"cylinder": 1}]),
                  _iss("ltft_b1_pct@warm_idle", "closed", "2026-11-10T11:00:00Z", "2026-11-27T11:00:00Z"),
                  _iss("ctrl_module_v@all", "closed", "2026-10-01T11:00:00Z", "2026-10-05T11:00:00Z")]
    out, _, s3, sns = run(items, now=SUNDAY)  # Sunday Nov 29: the 24th, 26th and 28th are in the last 7 days
    body = str(sns)
    assert out["status"] == "sent" and "This week: 3 trips, 62 km." in body
    assert "Open issues: Cylinder 1 misfires (since Nov 20)" in body
    assert "Closed this week: Long-term fuel trim, idle" in body and "Charging voltage" not in body
    assert "No drives uploaded" not in body
    assert json.loads(s3[0]["Body"])["week"]["trips"] == 3


def test_digest_warns_when_no_drives_came_in():
    out, _, _, sns = run(OK + [_trip(20)], now=SUNDAY)
    assert "No drives uploaded since Nov 20 (8 days), so nothing is being checked." in str(sns)


def test_alerts_have_no_week_block_and_name_metrics_readably():
    out, _, _, sns = run(SHIFT, state=[])  # Monday alert
    body = str(sns)
    assert "This week:" not in body and "- Long-term fuel trim, cruise" in body

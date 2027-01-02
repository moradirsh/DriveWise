"""AI on the stats page (ADR 0011): next step, Ask your car, and their handler routes.
Every model call goes to a fake client; nothing here touches the network."""
import io
import json
from decimal import Decimal
from types import SimpleNamespace

import anthropic
import httpx2 as httpx
import pytest

from lambdas.stats import ai
from lambdas.stats import handler as h
from lambdas.stats import stats as st
from tests.unit.test_baseline_handler import FakeTable
from tests.unit.test_stats import (BOTH, KEY, NOW, UKEY, KeysSSM, NotesS3, _issue, _note, items)


@pytest.fixture(autouse=True)
def env(monkeypatch):
    monkeypatch.setenv("STATS_KEY_PARAM", "/drivewise/stats-key")
    monkeypatch.setenv("DATA_BUCKET", "bucket")
    h._keys.clear()


# --- a fake Anthropic client ---

def text(t):
    return SimpleNamespace(type="text", text=t)


def tool(name, args, id_="tu_1"):
    return SimpleNamespace(type="tool_use", name=name, input=args, id=id_)


def resp(*content, stop="end_turn"):
    return SimpleNamespace(stop_reason=stop, content=list(content), model="claude-opus-5-5")


class FakeClient:
    def __init__(self, *responses, error=None):
        self.responses, self.error, self.calls = list(responses), error, []
        self.beta = SimpleNamespace(messages=SimpleNamespace(create=self.create))

    def create(self, **kw):
        self.calls.append({**kw, "messages": list(kw["messages"])})  # snapshot: ask() keeps appending
        if self.error:
            raise self.error
        return self.responses.pop(0)


MISFIRE = _issue("misfires@trip", flags=[{"type": "repeat_cylinder", "cylinder": 1}])


def misfire_trips():
    its = items()
    for n, t in enumerate(i for i in its if i["SK"].startswith("TRIP#")):
        t["misfires"] = {"emission_cyl": [Decimal(n % 3), Decimal(0), Decimal(0), Decimal(n % 2)],
                         "events": [{"t_s": 180, "cyl": 1, "n": 2, "coolant_c": 85, "state": "idle",
                                     "rpm": 750, "speed_kph": 0, "load_pct": 20, "gear": 0}]}
    return its


def split(its):
    trips = [i for i in its if i["SK"].startswith("TRIP#")]
    sums = [i for i in its if "GSI1PK" in i]
    base = [i for i in its if i["SK"].startswith("BASE#")]
    return trips, sums, base


# --- next step ---

def test_next_step_sends_the_evidence_and_returns_the_text():
    trips, sums, base = split(misfire_trips())
    ev = ai.evidence(MISFIRE, trips, sums, base, None, [], NOW)
    assert ev["issue"] == st.issue_title(MISFIRE) and ev["misfires"]["cylinder"] == 1
    assert ev["verification"] == "no fix attempt logged yet"
    client = FakeClient(resp(text("Swap coils 1 and 2, then drive 5 trips.")))
    out, model = ai.next_step(client, ev)
    assert out.startswith("Swap coils") and model == "claude-opus-5-5"
    call = client.calls[0]
    assert call["fallbacks"] == "default" and call["output_config"] == {"effort": "medium"}
    assert "Cylinder 1" in call["messages"][0]["content"] or '"cylinder": 1' in call["messages"][0]["content"]


def test_next_step_that_stops_early_is_an_error():
    ev = ai.evidence(_issue(), *split(items()), None, [], NOW)
    with pytest.raises(ai.AIError):
        ai.next_step(FakeClient(resp(text("half"), stop="max_tokens")), ev)


def test_api_errors_become_a_short_message():
    ev = ai.evidence(_issue(), *split(items()), None, [], NOW)
    err = anthropic.APIConnectionError(request=httpx.Request("POST", "https://api.anthropic.com"))
    with pytest.raises(ai.AIError, match="reached"):
        ai.next_step(FakeClient(error=err), ev)


def test_fingerprint_changes_with_a_fix_attempt_or_new_flags():
    trips, sums, base = split(misfire_trips())
    before = ai.fingerprint(ai.evidence(MISFIRE, trips, sums, base, None, [], NOW))
    same = ai.fingerprint(ai.evidence(MISFIRE, trips, sums, base, None, [], NOW))
    fixed = ai.fingerprint(ai.evidence(MISFIRE, trips, sums, base, None, [_note(3)], NOW))
    reflagged = ai.fingerprint(ai.evidence(dict(MISFIRE, flag_types=["repeat_cylinder", "rate"]),
                                           trips, sums, base, None, [], NOW))
    assert before == same and len({before, fixed, reflagged}) == 3


# --- Ask your car ---

def car(its=None, issues=(), notes=()):
    trips, sums, base = split(its or items())
    return ai.CarData(trips, sums, base, list(issues), list(notes), NOW)


def test_ask_runs_the_tools_and_sends_all_results_back():
    client = FakeClient(
        resp(text("Looking."), tool("get_metric_trips", {"metric": "ltft_b1_pct@warm_cruise", "days": 10}, "a"),
             tool("get_service_log", {}, "b"), stop="tool_use"),
        resp(text("Fuel trim has been steady around 5%.")))
    answer, model, used = ai.ask(client, "Is fuel trim steady?", car(notes=[_note(3, "Oil change", ())]))
    assert answer.startswith("Fuel trim") and used == ["get_metric_trips", "get_service_log"]
    second = client.calls[1]["messages"]
    assert second[1]["role"] == "assistant" and second[1]["content"][1].name == "get_metric_trips"
    results = second[2]["content"]  # both results in one user message, matched by id
    assert [r["tool_use_id"] for r in results] == ["a", "b"] and not any(r.get("is_error") for r in results)
    rows = json.loads(results[0]["content"])
    assert rows["trips"] and all(r["start"] >= "2026-11-27" for r in rows["trips"])  # last 10 days only
    assert json.loads(results[1]["content"])[0]["note"] == "Oil change"
    assert "2016 Mazda 6" not in client.calls[0]["system"]  # car name comes from the caller
    assert all(t["strict"] and t["input_schema"]["additionalProperties"] is False for t in ai.ASK_TOOLS)


def test_a_failing_tool_is_reported_to_the_model_not_raised():
    client = FakeClient(resp(tool("get_nothing", {}), stop="tool_use"), resp(text("Can't tell from the data.")))
    answer, _, _ = ai.ask(client, "?", car())
    result = client.calls[1]["messages"][2]["content"][0]
    assert result["is_error"] is True and "unknown tool" in result["content"]
    assert answer == "Can't tell from the data."


def test_ask_gives_up_after_too_many_rounds_or_a_refusal():
    loop = FakeClient(*[resp(tool("get_issues", {}), stop="tool_use")] * ai.MAX_ASK_TURNS)
    with pytest.raises(ai.AIError, match="too many"):
        ai.ask(loop, "?", car())
    with pytest.raises(ai.AIError, match="refusal"):
        ai.ask(FakeClient(resp(tool("get_issues", {}), stop="refusal")), "?", car())


def test_car_data_lookups():
    data = car(misfire_trips(), issues=[MISFIRE], notes=[_note(3)])
    names = {m["metric"] for m in data.list_metrics()}
    assert "misfires@trip" in names and "coolant_temp_c@warm_cruise" in names
    flagged = next(m for m in data.list_metrics() if m["metric"] == "coolant_temp_c@warm_cruise")
    assert flagged["status"] == "flagged" and flagged["normal"] == {"median": 87.0, "plus_minus": 3.0}
    mis = data.run("get_misfires", {"days": 400})
    assert mis["trips_total"] > 0 and mis["cylinder_1_conditions"]["misfires"] > 0
    [issue] = data.run("get_issues", {})
    assert issue["fix_attempts"] == [{"date": "2026-12-03", "note": "Swapped coils 1 and 2"}]
    assert data.run("get_driving", {"days": 400})["trips_total"] == 12
    with pytest.raises(KeyError):
        data.run("get_metric_trips", {"days": 5})


# --- handler routes ---

class NoSuchKey(Exception):
    pass


class AIS3(NotesS3):
    """NotesS3 that also lists advice/ and answers a missing key like S3 does."""
    def list_objects_v2(self, Bucket, Prefix, Delimiter=None, ContinuationToken=None):
        if Prefix.startswith("advice/"):
            return {"Contents": [{"Key": k} for k in sorted(self.objects) if k.startswith(Prefix)]}
        return super().list_objects_v2(Bucket, Prefix, Delimiter, ContinuationToken)

    def get_object(self, Bucket, Key):
        if Key.startswith("advice/") and Key not in self.objects:
            raise NoSuchKey(Key)
        return super().get_object(Bucket, Key)


@pytest.fixture
def ai_env(monkeypatch):
    monkeypatch.setenv("UPLOAD_KEY_PARAM", "/drivewise/upload-key")
    monkeypatch.setenv("ANTHROPIC_KEY_PARAM", "/drivewise/anthropic-api-key")


def get(s3, table=None, u=UKEY, **qs):
    auth = {"u": u} if u else {"k": KEY}
    event = {"requestContext": {"http": {"method": "GET"}}, "queryStringParameters": {**auth, "v": "mazda6", **qs}}
    return h.handler(event, table=table or FakeTable(items(), page_size=100), s3=s3, ssm=KeysSSM(BOTH), now=NOW)


def post(s3, body, client, table=None):
    event = {"requestContext": {"http": {"method": "POST"}},
             "queryStringParameters": {"u": UKEY, "v": "mazda6"}, "body": body}
    return h.handler(event, table=table or FakeTable(items(), page_size=100), s3=s3, ssm=KeysSSM(BOTH),
                     now=NOW, ai_client=client)


def test_ask_page_needs_ai_on_and_only_the_upload_link_can_ask(ai_env, monkeypatch):
    s3 = AIS3()
    up = get(s3, p="ask")
    assert up["statusCode"] == 200 and "<textarea" in up["body"] and "form-action 'self'" in \
        up["headers"]["Content-Security-Policy"]
    assert "p=ask" in get(s3)["body"]  # linked from the upload page's jump bar
    view = get(s3, u=None, p="ask")
    assert view["statusCode"] == 200 and "<textarea" not in view["body"]
    assert "p=ask" not in get(s3, u=None)["body"]
    monkeypatch.delenv("ANTHROPIC_KEY_PARAM")
    assert get(s3, p="ask")["statusCode"] == 404


def test_asking_stores_the_answer_and_shows_it_escaped(ai_env):
    s3 = AIS3()
    client = FakeClient(resp(tool("get_issues", {}), stop="tool_use"), resp(text("No <b>open</b> issues.")))
    r = post(s3, "action=ask&question=Anything+wrong%3F", client)
    assert r["statusCode"] == 303 and r["headers"]["Location"].endswith("p=ask&n=asked#latest")
    [saved] = [json.loads(v) for k, v in s3.objects.items() if "/ask/" in k]
    assert saved["question"] == "Anything wrong?" and saved["tools"] == ["get_issues"]
    page = get(s3, p="ask", n="asked")["body"]
    assert "Anything wrong?" in page and "No &lt;b&gt;open&lt;/b&gt; issues." in page
    assert "looked up: issues" in page and 'id=latest' in page


def test_empty_question_or_used_up_day_makes_no_model_call(ai_env):
    s3, client = AIS3(), FakeClient()
    assert post(s3, "action=ask&question=+", client)["headers"]["Location"].endswith("n=ask_bad")
    s3.objects["advice/vehicle_id=mazda6/count-2026-12-07.json"] = json.dumps({"n": ai.DAILY_LIMIT}).encode()
    assert post(s3, "action=ask&question=hi", client)["headers"]["Location"].endswith("n=ai_limit")
    assert client.calls == []


def test_next_step_is_saved_shown_and_marked_old_when_the_evidence_changes(ai_env):
    s3 = AIS3()
    table = FakeTable(misfire_trips() + [MISFIRE], page_size=100)
    page = get(s3, table, i="misfires@trip")["body"]
    assert "Suggest next step" in page and "No suggestion yet." in page
    assert "Suggest next step" not in get(s3, table, u=None, i="misfires@trip")["body"]  # view link
    r = post(s3, "action=advise&issue=misfires%40trip", FakeClient(resp(text("Swap coils 1 and 2."))), table)
    assert r["headers"]["Location"].endswith("n=advised#next") and "i=misfires%40trip" in r["headers"]["Location"]
    page = get(s3, table, i="misfires@trip")["body"]
    assert "Swap coils 1 and 2." in page and "Update suggestion" in page and "latest evidence" not in page
    view = get(s3, table, u=None, i="misfires@trip")["body"]
    assert "Swap coils 1 and 2." in view and "Update suggestion" not in view  # shown, not refreshable
    s3.objects["notes/vehicle_id=mazda6/2026-12-06_abcdef12.json"] = json.dumps(
        {"date": "2026-12-06", "text": "Swapped coils", "fixes": ["misfires@trip"]}).encode()
    assert "Written before the latest evidence" in get(s3, table, i="misfires@trip")["body"]


def test_advice_for_a_closed_issue_or_a_model_failure_saves_nothing(ai_env):
    s3 = AIS3()
    closed = FakeTable(items() + [_issue(status="closed", closed="2026-12-05T11:00:00Z")], page_size=100)
    r = post(s3, "action=advise&issue=coolant_temp_c%40warm_cruise", FakeClient(), closed)
    assert r["headers"]["Location"].endswith("n=ai_error#next")
    err = anthropic.APIConnectionError(request=httpx.Request("POST", "https://api.anthropic.com"))
    table = FakeTable(items() + [_issue()], page_size=100)
    r = post(s3, "action=advise&issue=coolant_temp_c%40warm_cruise", FakeClient(error=err), table)
    assert r["headers"]["Location"].endswith("n=ai_error#next")
    assert not [k for k in s3.objects if "/next/" in k]


def test_without_the_model_key_the_ai_actions_do_nothing(monkeypatch):
    monkeypatch.setenv("UPLOAD_KEY_PARAM", "/drivewise/upload-key")
    s3, client = AIS3(), FakeClient()
    r = post(s3, "action=ask&question=hi", client)
    assert r["headers"]["Location"].endswith("n=bad#service") and client.calls == []
    table = FakeTable(items() + [_issue()], page_size=100)
    assert "Suggest next step" not in get(s3, table, i="coolant_temp_c@warm_cruise")["body"]


# --- pre-ticking the fix box ---

def test_fix_boxes_carry_hint_words_for_their_issue(ai_env):
    assert "coil" in st.fix_hint("misfires@trip").split("|")
    assert "thermostat" in st.fix_hint("coolant_temp_c@warm_cruise").split("|")
    assert st.fix_hint("unknown@all") == ""
    table = FakeTable(items() + [_issue("misfires@trip", flags=[{"type": "repeat_cylinder", "cylinder": 1}])],
                      page_size=100)
    page = get(AIS3(), table)["body"]
    assert 'value="misfires@trip" data-hint="coil|plug' in page
    assert "DOMContentLoaded" in st.UPLOAD_JS and "dataset.touched" in st.UPLOAD_JS

"""AI on the stats page (ADR 0011): the next step and its handler routes.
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


# --- handler routes ---

class AccessDenied(Exception):
    pass


class AIS3(NotesS3):
    """NotesS3 that also lists advice/ and config/. A GET on a missing key there fails
    with AccessDenied, as it does for a role whose ListBucket is limited to prefixes."""
    def list_objects_v2(self, Bucket, Prefix, Delimiter=None, ContinuationToken=None):
        if Prefix.startswith(("advice/", "config/")):
            return {"Contents": [{"Key": k} for k in sorted(self.objects) if k.startswith(Prefix)]}
        return super().list_objects_v2(Bucket, Prefix, Delimiter, ContinuationToken)

    def get_object(self, Bucket, Key):
        if Key.startswith(("advice/", "config/")) and Key not in self.objects:
            raise AccessDenied(Key)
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


def test_used_up_day_makes_no_model_call(ai_env):
    s3, client = AIS3(), FakeClient()
    s3.objects["advice/vehicle_id=mazda6/count-2026-12-07.json"] = json.dumps({"n": ai.DAILY_LIMIT}).encode()
    table = FakeTable(items() + [_issue()], page_size=100)
    r = post(s3, "action=advise&issue=coolant_temp_c%40warm_cruise", client, table)
    assert r["headers"]["Location"].endswith("n=ai_limit#next") and client.calls == []


def test_without_the_model_key_the_ai_actions_do_nothing(monkeypatch):
    monkeypatch.setenv("UPLOAD_KEY_PARAM", "/drivewise/upload-key")
    s3, client = AIS3(), FakeClient()
    r = post(s3, "action=advise&issue=coolant_temp_c%40warm_cruise", client)
    assert r["headers"]["Location"].endswith("n=bad#tried") and client.calls == []  # treated as a bad note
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

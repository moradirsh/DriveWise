# The stats page Lambda: behind a Function URL, checks the secret key, reads the car's data and returns the HTML page (with an upload button for the upload key).
"""Stats page Lambda (ADR 0008), served by a Lambda Function URL.

  GET <function url>/?k=<view key>[&v=<vehicle>][&r=30|90|365|all]
  GET <function url>/?k=<view key>&v=<vehicle>&p=issues    every issue: open, then history
  GET <function url>/?k=<view key>&v=<vehicle>&i=<metric>[&o=<opened>]   one issue's
                                             evidence page (the newest, or the one opened at o)
  GET <function url>/?u=<upload key>[...]   same page + "Upload drives" (ADR 0009)
                                             and the service log's add/delete forms
  POST <function url>/?u=<upload key>&v=<vehicle>   add or delete a service log note
                                             (optionally tagged as a fix attempt for open
                                             issues), then 303 back to the page (or to the
                                             issue page, for its "Tried something?" box)
  GET  ...&p=ask                             "Ask your car": recent answers (+ the box, upload key)
  POST ... action=advise&issue=<metric>      Claude writes the issue's next step (ADR 0011)
  POST ... action=ask&question=<text>        Claude answers from the stored data (ADR 0011)

The URL itself is public, so the page is protected by long random keys kept
in SSM Parameter Store (SecureStrings, created by infra/stats_url.sh):
  STATS_KEY_PARAM   view only. This is the link in the report emails.
  UPLOAD_KEY_PARAM  view + upload. The home-screen bookmark; never emailed.
A wrong or missing key gets a plain 404 before any DynamoDB or S3 read, so
guessing costs one tiny Lambda call and reveals nothing. Keys are never logged.

Reads: TRIP items, GSI1 summaries, BASE# results and ISSUE# records (DynamoDB), the newest
report JSON under reports/vehicle_id=<id>/ (S3).
Service log: the only thing the Lambda writes itself. One small JSON per
note under notes/vehicle_id=<id>/ (the role can write nowhere else in S3).
AI (ADR 0011, upload key only): the next-step suggestions and answers are stored
under advice/vehicle_id=<id>/, with a per-day counter that caps the calls
(ai.DAILY_LIMIT). The Anthropic key is read from SSM (ANTHROPIC_KEY_PARAM) only
when a call is made; without that env var the AI buttons don't appear.
Upload: the Lambda writes no CSVs itself. With the upload key it signs a
short-lived S3 POST policy, and the phone sends each CSV straight to S3 under
raw/vehicle_id=<id>/, where the normal ingest path picks it up.
"""
import hashlib
import base64
import hmac
import json
import os
import re
import time
import uuid
from datetime import datetime, timezone
from urllib.parse import parse_qs, urlencode, urlsplit

try:
    import stats as st
    import ai
except ImportError:  # running from repo root (tests)
    from lambdas.stats import stats as st
    from lambdas.stats import ai

VEHICLE_PREFIX = "raw/vehicle_id="
REPORT_PREFIX = "reports/vehicle_id="
NOTES_PREFIX = "notes/vehicle_id="
ADVICE_PREFIX = "advice/vehicle_id="
ASK_KEEP = 10              # answers shown on the Ask page
CAR = os.environ.get("CAR_NAME", "2016 Mazda 6 (2.5 SkyActiv petrol, 6-speed automatic)")
MAX_NOTES = 500            # per vehicle; stops a runaway loop filling the bucket
MAX_FORM_BYTES = 2048
VEHICLE_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
MIN_KEY_LEN = 32
KEY_CACHE_S = 300          # a rotated key takes effect within 5 minutes
UPLOAD_TTL_S = 15 * 60     # the signed upload policy expires after 15 minutes
UPLOAD_MAX_BYTES = 200 * 1024 * 1024  # a 2-hour drive is tens of MB

_keys = {}  # param name -> (value or None, fetched at)

BASE_CSP = ("default-src 'none'; style-src 'unsafe-inline'; img-src data:; "
            "base-uri 'none'; frame-ancestors 'none'")


def headers(csp_extra="form-action 'none'"):
    return {
        "Content-Type": "text/html; charset=utf-8",
        "Cache-Control": "no-store",
        "Referrer-Policy": "no-referrer",  # the key is in the URL; never leak it to another site
        "X-Robots-Tag": "noindex, nofollow",
        "X-Content-Type-Options": "nosniff",
        "Content-Security-Policy": f"{BASE_CSP}; {csp_extra}",
    }


def _secret(env_name, ssm=None):
    """Value of the SSM parameter named by env var env_name, cached; None if
    the env var or the parameter doesn't exist (e.g. upload key not created)."""
    name = os.environ.get(env_name)
    if not name:
        return None
    value, at = _keys.get(name, (None, 0.0))
    if name not in _keys or time.monotonic() - at > KEY_CACHE_S:
        if ssm is None:
            import boto3
            ssm = boto3.client("ssm")
        try:
            value = ssm.get_parameter(Name=name, WithDecryption=True)["Parameter"]["Value"]
        except Exception as e:  # ParameterNotFound: that link type just doesn't work yet
            if "ParameterNotFound" not in f"{type(e).__name__} {e}":
                raise
            value = None
        _keys[name] = (value, time.monotonic())
    return value


def _matches(given, key):
    # An unset or short key must never let an empty value through.
    return bool(key) and len(key) >= MIN_KEY_LEN and bool(given) and \
        hmac.compare_digest(given.encode(), key.encode())


def _response(status, body, hdrs=None):
    return {"statusCode": status, "headers": hdrs or headers(), "body": body}


NOT_FOUND = {"statusCode": 404, "headers": {"Content-Type": "text/plain", "Cache-Control": "no-store"},
             "body": "Not found"}


def _query_all(table, **kw):
    items = []
    while True:
        page = table.query(**kw)
        items += page.get("Items", [])
        if "LastEvaluatedKey" not in page:
            return items
        kw["ExclusiveStartKey"] = page["LastEvaluatedKey"]


def _list_prefixes(s3, bucket, prefix):
    out, token = [], None
    while True:
        kw = {"Bucket": bucket, "Prefix": prefix, "Delimiter": "/"}
        if token:
            kw["ContinuationToken"] = token
        page = s3.list_objects_v2(**kw)
        out += [p["Prefix"][len(prefix):].rstrip("/") for p in page.get("CommonPrefixes", [])]
        token = page.get("NextContinuationToken")
        if not token:
            return sorted(out)


def latest_report(s3, bucket, vehicle_id):
    """Report keys start with the day (YYYY-MM-DD_alert|digest.json), so the
    last key in sort order is the newest."""
    prefix, newest, token = f"{REPORT_PREFIX}{vehicle_id}/", None, None
    while True:
        kw = {"Bucket": bucket, "Prefix": prefix}
        if token:
            kw["ContinuationToken"] = token
        page = s3.list_objects_v2(**kw)
        for obj in page.get("Contents", []):
            if newest is None or obj["Key"] > newest:
                newest = obj["Key"]
        token = page.get("NextContinuationToken")
        if not token:
            break
    if newest is None:
        return None
    return json.loads(s3.get_object(Bucket=bucket, Key=newest)["Body"].read())


def _note_keys(s3, bucket, vehicle_id):
    prefix, keys, token = f"{NOTES_PREFIX}{vehicle_id}/", [], None
    while True:
        kw = {"Bucket": bucket, "Prefix": prefix}
        if token:
            kw["ContinuationToken"] = token
        page = s3.list_objects_v2(**kw)
        keys += [o["Key"] for o in page.get("Contents", [])]
        token = page.get("NextContinuationToken")
        if not token:
            return keys


def load_notes(s3, bucket, vehicle_id):
    """[{"id", "date", "text", "fixes"}]. A note that can't be read or parsed is skipped.
    fixes = the issue metrics it was tagged as a fix attempt for (often empty)."""
    notes = []
    for key in _note_keys(s3, bucket, vehicle_id):
        note_id = key.rsplit("/", 1)[-1].removesuffix(".json")
        if not st.NOTE_ID_RE.match(note_id):
            continue
        try:
            body = json.loads(s3.get_object(Bucket=bucket, Key=key)["Body"].read())
            fixes = body.get("fixes") if isinstance(body.get("fixes"), list) else []
            notes.append({"id": note_id, "date": str(body["date"]), "text": str(body["text"]),
                          "fixes": st.clean_fixes(str(f) for f in fixes)})
        except Exception:
            continue
    return notes


def save_note(s3, bucket, vehicle_id, form, today):
    """Add or delete one note from a posted form. Returns "added", "deleted" or "bad"."""
    action = (form.get("action") or [""])[0]
    if action == "delete":
        note_id = (form.get("id") or [""])[0]
        if not st.NOTE_ID_RE.match(note_id):
            return "bad"
        s3.delete_object(Bucket=bucket, Key=f"{NOTES_PREFIX}{vehicle_id}/{note_id}.json")
        return "deleted"
    if action != "add":
        return "bad"
    note = st.clean_note((form.get("date") or [""])[0], (form.get("note") or [""])[0], today)
    if note is None or len(_note_keys(s3, bucket, vehicle_id)) >= MAX_NOTES:
        return "bad"
    when, text = note
    fixes = st.clean_fixes(form.get("fixes"))
    note_id = f"{when:%Y-%m-%d}_{uuid.uuid4().hex[:8]}"
    s3.put_object(Bucket=bucket, Key=f"{NOTES_PREFIX}{vehicle_id}/{note_id}.json",
                  ContentType="application/json",
                  Body=json.dumps({"date": f"{when:%Y-%m-%d}", "text": text, "fixes": fixes,
                                   "added_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")}))
    return "added"


def _form(event):
    body = event.get("body") or ""
    if event.get("isBase64Encoded"):
        try:
            body = base64.b64decode(body).decode("utf-8")
        except (ValueError, UnicodeDecodeError):
            return None
    if len(body.encode()) > MAX_FORM_BYTES:
        return None
    return parse_qs(body, keep_blank_values=True)


def load(vehicle_id, table, s3, bucket):
    pk = f"VEH#{vehicle_id}"
    trips = _query_all(table, KeyConditionExpression="PK = :pk AND begins_with(SK, :p)",
                       ExpressionAttributeValues={":pk": pk, ":p": "TRIP#"})
    base = _query_all(table, KeyConditionExpression="PK = :pk AND begins_with(SK, :p)",
                      ExpressionAttributeValues={":pk": pk, ":p": "BASE#"})
    summaries = []
    for param in st.CHART_PARAMS:
        summaries += _query_all(table, IndexName="GSI1",
                                KeyConditionExpression="GSI1PK = :g",
                                ExpressionAttributeValues={":g": f"{pk}#PARAM#{param}"})
    issues = _query_all(table, KeyConditionExpression="PK = :pk AND begins_with(SK, :p)",
                        ExpressionAttributeValues={":pk": pk, ":p": "ISSUE#"})
    return trips, summaries, base, issues, latest_report(s3, bucket, vehicle_id)


def ai_enabled():
    return bool(os.environ.get("ANTHROPIC_KEY_PARAM"))


_ai_client = None


def _client(ssm=None):
    """Anthropic client, built on the first AI call (most page loads never need it)."""
    global _ai_client
    if _ai_client is None:
        key = _secret("ANTHROPIC_KEY_PARAM", ssm)
        if not key:
            raise ai.AIError("no API key in SSM")
        import anthropic
        _ai_client = anthropic.Anthropic(api_key=key, timeout=100, max_retries=2)
    return _ai_client


def _get_json(s3, bucket, key):
    """The object's JSON, or None if it doesn't exist. Other errors propagate."""
    try:
        return json.loads(s3.get_object(Bucket=bucket, Key=key)["Body"].read())
    except Exception as e:
        if "NoSuchKey" in f"{type(e).__name__} {e}":
            return None
        raise


def _put_json(s3, bucket, key, body):
    s3.put_object(Bucket=bucket, Key=key, ContentType="application/json",
                  Body=json.dumps(body, default=str))


def take_quota(s3, bucket, vehicle_id, today):
    """Count one AI call against today's cap. False once ai.DAILY_LIMIT is reached.
    One owner, so read-then-write is fine; the worst race costs one extra call."""
    key = f"{ADVICE_PREFIX}{vehicle_id}/count-{today:%Y-%m-%d}.json"
    used = int((_get_json(s3, bucket, key) or {}).get("n", 0))
    if used >= ai.DAILY_LIMIT:
        return False
    _put_json(s3, bucket, key, {"n": used + 1})
    return True


def advice_key(vehicle_id, issue):
    name = re.sub(r"[^A-Za-z0-9_.@-]", "-", f'{issue["metric"]}_{issue["opened"]}')
    return f"{ADVICE_PREFIX}{vehicle_id}/next/{name}.json"


def load_asks(s3, bucket, vehicle_id):
    """The newest ASK_KEEP answers, newest first (keys start with the time)."""
    prefix, keys, token = f"{ADVICE_PREFIX}{vehicle_id}/ask/", [], None
    while True:
        kw = {"Bucket": bucket, "Prefix": prefix}
        if token:
            kw["ContinuationToken"] = token
        page = s3.list_objects_v2(**kw)
        keys += [o["Key"] for o in page.get("Contents", [])]
        token = page.get("NextContinuationToken")
        if not token:
            break
    out = []
    for key in sorted(keys, reverse=True)[:ASK_KEEP]:
        body = _get_json(s3, bucket, key)
        if isinstance(body, dict):
            out.append(body)
    return out


def run_ai(action, form, vehicle_id, table, s3, bucket, now, client=None, ssm=None):
    """One "advise" or "ask" POST. Returns the message code for the redirect."""
    today = now.date()
    if action == "ask":
        question = " ".join("".join(c for c in (form.get("question") or [""])[0]
                                    if c.isprintable() or c.isspace()).split())
        if not question or len(question) > st.ASK_MAX_CHARS:
            return "ask_bad"
    if not take_quota(s3, bucket, vehicle_id, today):
        return "ai_limit"
    trips, summaries, base, issues, report = load(vehicle_id, table, s3, bucket)
    notes = load_notes(s3, bucket, vehicle_id)
    model = os.environ.get("MODEL_ID", ai.MODEL)
    stamp = now.strftime("%Y-%m-%dT%H:%M:%SZ")
    try:
        if action == "advise":
            issue = st.pick_issue(issues, (form.get("issue") or [""])[0])
            if issue is None or issue.get("status") != "open":
                return "ai_error"
            ev = ai.evidence(issue, trips, summaries, base, report, notes, now)
            text, used_model = ai.next_step(client or _client(ssm), ev, model)
            _put_json(s3, bucket, advice_key(vehicle_id, issue),
                      {"fingerprint": ai.fingerprint(ev), "text": text, "model": used_model, "created_at": stamp})
            return "advised"
        data = ai.CarData(trips, summaries, base, issues, notes, now)
        answer, used_model, tools = ai.ask(client or _client(ssm), question, data, CAR, model)
        _put_json(s3, bucket, f"{ADVICE_PREFIX}{vehicle_id}/ask/{now:%Y-%m-%dT%H-%M-%S}_{uuid.uuid4().hex[:6]}.json",
                  {"question": question, "answer": answer, "tools": tools, "model": used_model,
                   "created_at": stamp})
        return "asked"
    except ai.AIError as e:
        print(json.dumps({"ai": action, "error": str(e)}))
        return "ai_error"


def upload_form(s3, bucket, vehicle_id):
    """Signed S3 POST that only allows keys under raw/vehicle_id=<id>/, up to
    UPLOAD_MAX_BYTES, for UPLOAD_TTL_S. The page's script sets each file's key
    (date folder from the file name), so ingest sees the usual layout."""
    prefix = f"{VEHICLE_PREFIX}{vehicle_id}/"
    post = s3.generate_presigned_post(
        Bucket=bucket, Key=prefix + "${filename}",
        Conditions=[["starts-with", "$key", prefix],
                    ["content-length-range", 1, UPLOAD_MAX_BYTES]],
        ExpiresIn=UPLOAD_TTL_S,
    )
    fields = {k: v for k, v in post["fields"].items() if k != "key"}
    return {"url": post["url"], "fields": fields, "prefix": prefix}


def _s3_client():
    import boto3
    from botocore.config import Config
    # Regional, virtual-hosted endpoint: a browser POST to the global endpoint
    # can be redirected, and a redirect breaks the CORS request.
    return boto3.client("s3", region_name=os.environ.get("AWS_REGION", "us-west-2"),
                        config=Config(signature_version="s3v4", s3={"addressing_style": "virtual"}))


def handler(event, context=None, table=None, s3=None, ssm=None, now=None, ai_client=None):
    method = (event.get("requestContext") or {}).get("http", {}).get("method", "GET")
    qs = event.get("queryStringParameters") or {}
    if method not in ("GET", "POST"):
        return NOT_FOUND
    if method == "POST" and not qs.get("u"):
        return NOT_FOUND  # only the upload key may change anything
    if qs.get("u"):
        can_upload = _matches(qs["u"], _secret("UPLOAD_KEY_PARAM", ssm))
        ok, auth = can_upload, {"u": qs["u"]}
    else:
        can_upload = False
        ok, auth = _matches(qs.get("k", ""), _secret("STATS_KEY_PARAM", ssm)), {"k": qs.get("k", "")}
    if not ok:
        return NOT_FOUND

    if table is None or s3 is None:
        import boto3
        table = table or boto3.resource("dynamodb").Table(os.environ["TABLE_NAME"])
        s3 = s3 or _s3_client()
    bucket = os.environ["DATA_BUCKET"]

    vehicles = _list_prefixes(s3, bucket, VEHICLE_PREFIX)
    vehicle_id = qs.get("v") or (vehicles[0] if vehicles else None)
    if vehicle_id is None:
        return _response(200, "<!DOCTYPE html><p>No vehicles uploaded yet.</p>")
    if not VEHICLE_RE.match(vehicle_id) or vehicle_id not in vehicles:
        return NOT_FOUND

    range_key = qs.get("r", st.DEFAULT_RANGE)

    def link(**params):
        return "?" + urlencode({**auth, **params})

    if method == "POST":
        form = _form(event)
        action = ((form or {}).get("action") or [""])[0]
        if action in ("advise", "ask") and ai_enabled():
            result = run_ai(action, form, vehicle_id, table, s3, bucket, now or datetime.now(timezone.utc),
                            ai_client, ssm)
            print(json.dumps({"ai": action, "result": result, "vehicle": vehicle_id}))
            metric = (form.get("issue") or [""])[0]
            location = (link(v=vehicle_id, i=metric, n=result) + "#next" if action == "advise" and metric in st.METRICS
                        else link(v=vehicle_id, p="ask", n=result) + ("#latest" if result == "asked" else ""))
            return {"statusCode": 303, "body": "",
                    "headers": {"Location": location, "Cache-Control": "no-store",
                                "Referrer-Policy": "no-referrer"}}
        today = (now or datetime.now(timezone.utc)).date()
        result = "bad" if form is None else save_note(s3, bucket, vehicle_id, form, today)
        print(json.dumps({"service_note": result, "vehicle": vehicle_id}))
        # Back to where the note was added: an issue page's "I tried something" box, or the service log.
        back_to = ((form or {}).get("issue") or [""])[0]
        location = (link(v=vehicle_id, i=back_to, n=result) + "#tried" if back_to in st.METRICS
                    else link(v=vehicle_id, n=result) + "#service")
        # 303: the browser reloads the page with GET, so a refresh can't re-post.
        return {"statusCode": 303, "body": "",
                "headers": {"Location": location, "Cache-Control": "no-store",
                            "Referrer-Policy": "no-referrer"}}

    issue_metric, page_name = qs.get("i"), qs.get("p")
    if issue_metric is not None and issue_metric not in st.METRICS:
        return NOT_FOUND
    if page_name not in (None, "issues", "ask"):
        return NOT_FOUND
    if page_name == "ask":
        if not ai_enabled():
            return NOT_FOUND
        page = st.build_ask_page(vehicle_id, load_asks(s3, bucket, vehicle_id), now or datetime.now(timezone.utc),
                                 link(v=vehicle_id), action=link(v=vehicle_id) if can_upload else None,
                                 message=qs.get("n") if can_upload else None)
        return _response(200, page, headers("form-action 'self'") if can_upload else None)

    started = time.monotonic()
    trips, summaries, base, issues, report = load(vehicle_id, table, s3, bucket)
    notes = load_notes(s3, bucket, vehicle_id)
    if issue_metric is not None:
        issue = st.pick_issue(issues, issue_metric, qs.get("o"))
        if issue is None:
            return NOT_FOUND
        when = now or datetime.now(timezone.utc)
        advice = _get_json(s3, bucket, advice_key(vehicle_id, issue)) if ai_enabled() else None
        advice_fp = ai.fingerprint(ai.evidence(issue, trips, summaries, base, report, notes, when)) if advice else None
        page = st.build_issue_page(vehicle_id, issue, trips, summaries, base, report,
                                   when, notes, link(r=range_key, v=vehicle_id),
                                   action=link(v=vehicle_id) if can_upload else None,
                                   message=qs.get("n") if can_upload else None,
                                   advice=advice, advice_fp=advice_fp,
                                   can_advise=can_upload and ai_enabled())
        print(json.dumps({"stats_page": vehicle_id, "issue": issue_metric,
                          "ms": int((time.monotonic() - started) * 1000)}))
        return _response(200, page, headers("form-action 'self'") if can_upload else None)
    if page_name == "issues":
        page = st.build_issues_page(vehicle_id, issues, trips, summaries, base,
                                    now or datetime.now(timezone.utc), notes,
                                    lambda i: link(r=range_key, v=vehicle_id, i=i["metric"], o=i["opened"]),
                                    link(r=range_key, v=vehicle_id))
        print(json.dumps({"stats_page": vehicle_id, "issues": len(issues),
                          "ms": int((time.monotonic() - started) * 1000)}))
        return _response(200, page)
    upload = upload_form(s3, bucket, vehicle_id) if can_upload else None
    page = st.build_page(vehicle_id, trips, summaries, base, report,
                         now or datetime.now(timezone.utc), range_key, link, vehicles, upload,
                         notes, qs.get("n") if can_upload else None, issues)
    hdrs = headers()
    if upload:
        origin = "{0.scheme}://{0.netloc}".format(urlsplit(upload["url"]))
        script_hash = base64.b64encode(hashlib.sha256(st.UPLOAD_JS.encode()).digest()).decode()
        hdrs = headers(f"form-action 'self' {origin}; connect-src {origin}; script-src 'sha256-{script_hash}'")
    print(json.dumps({"stats_page": vehicle_id, "range": range_key, "trips": len(trips),
                      "upload": bool(upload), "ms": int((time.monotonic() - started) * 1000)}))
    return _response(200, page, hdrs)

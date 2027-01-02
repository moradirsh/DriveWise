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
  POST ... action=advise&issue=<metric>      Claude writes the issue's next step (ADR 0011)
  GET  ...&p=tuning                          rules settings, the latest tuning review, change log
  POST ... action=review                     run the tuning review now (ADR 0012)
  POST ... action=tune_accept|tune_dismiss&pid=<id>, action=tune_reset&metric=..&setting=..
  Event {"tuning_review": true}              the monthly schedule: review every vehicle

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
AI (upload key only): next-step suggestions (ADR 0011) and tuning reviews (ADR 0012)
are stored under advice/vehicle_id=<id>/, with a per-day counter that caps the
on-demand calls (ai.DAILY_LIMIT). The Anthropic key is read from SSM
(ANTHROPIC_KEY_PARAM) only when a call is made; without that env var the AI
buttons don't appear. Accepted tuning settings go to config/vehicle_id=<id>/tuning.json,
which the nightly baseline reads; the page can only write values inside
baseline.tunable() bounds.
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
    import tuning as tu
except ImportError:  # running from repo root (tests)
    from lambdas.stats import stats as st
    from lambdas.stats import ai
    from lambdas.stats import tuning as tu

VEHICLE_PREFIX = "raw/vehicle_id="
REPORT_PREFIX = "reports/vehicle_id="
NOTES_PREFIX = "notes/vehicle_id="
ADVICE_PREFIX = "advice/vehicle_id="
CONFIG_PREFIX = "config/vehicle_id="
TUNING_LOG_KEEP = 50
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
    """The object's JSON, or None if it doesn't exist. Lists the exact key first: the
    role's ListBucket is limited to prefixes, and then a GET on a missing key is a 403
    (AccessDenied), not a 404, so "missing" can't be told from the GET error."""
    page = s3.list_objects_v2(Bucket=bucket, Prefix=key)
    if not any(o["Key"] == key for o in page.get("Contents", [])):
        return None
    return json.loads(s3.get_object(Bucket=bucket, Key=key)["Body"].read())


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


def review_key(vehicle_id):
    return f"{ADVICE_PREFIX}{vehicle_id}/tuning/latest.json"


def config_key(vehicle_id):
    return f"{CONFIG_PREFIX}{vehicle_id}/tuning.json"


def load_config(s3, bucket, vehicle_id):
    """{"settings": {metric: {setting: value}}, "log": [...]}; settings cleaned to the bounds."""
    body = _get_json(s3, bucket, config_key(vehicle_id)) or {}
    log = body.get("log") if isinstance(body.get("log"), list) else []
    return {"settings": st.bl.clean_tuning(body.get("settings")), "log": log}


def advise(form, vehicle_id, table, s3, bucket, now, client=None, ssm=None):
    """The "Suggest next step" POST. Returns the message code for the redirect."""
    if not take_quota(s3, bucket, vehicle_id, now.date()):
        return "ai_limit"
    trips, summaries, base, issues, report = load(vehicle_id, table, s3, bucket)
    issue = st.pick_issue(issues, (form.get("issue") or [""])[0])
    if issue is None or issue.get("status") != "open":
        return "ai_error"
    notes = load_notes(s3, bucket, vehicle_id)
    try:
        ev = ai.evidence(issue, trips, summaries, base, report, notes, now)
        text, used_model = ai.next_step(client or _client(ssm), ev, os.environ.get("MODEL_ID", ai.MODEL))
    except ai.AIError as e:
        print(json.dumps({"ai": "advise", "error": str(e)}))
        return "ai_error"
    _put_json(s3, bucket, advice_key(vehicle_id, issue),
              {"fingerprint": ai.fingerprint(ev), "text": text, "model": used_model,
               "created_at": now.strftime("%Y-%m-%dT%H:%M:%SZ")})
    return "advised"


def run_review(vehicle_id, table, s3, bucket, now, client=None, ssm=None):
    """One tuning review, stored as the vehicle's latest. Returns a message code."""
    trips, summaries, base, issues, _ = load(vehicle_id, table, s3, bucket)
    version = max((int(t.get("summary_version", 1)) for t in trips), default=1)
    if sum(1 for t in trips if int(t.get("summary_version", 1)) == version) < tu.MIN_TRIPS:
        return "review_early"
    notes = load_notes(s3, bucket, vehicle_id)
    try:
        doc = tu.run(client or _client(ssm), trips, summaries, base, issues, notes,
                     load_config(s3, bucket, vehicle_id)["settings"], now, os.environ.get("MODEL_ID", ai.MODEL))
    except ai.AIError as e:
        print(json.dumps({"ai": "review", "error": str(e)}))
        return "ai_error"
    _put_json(s3, bucket, review_key(vehicle_id), doc)
    print(json.dumps({"ai": "review", "vehicle": vehicle_id, "proposals": len(doc["proposals"]),
                      "rejected": len(doc["rejected"])}))
    return "reviewed"


def decide(form, vehicle_id, s3, bucket, now):
    """Accept or dismiss a proposal, or reset a setting to its default. Every value
    is checked against the bounds again here; the page can't write anything else."""
    action = (form.get("action") or [""])[0]
    config = load_config(s3, bucket, vehicle_id)
    settings, stamp = config["settings"], now.strftime("%Y-%m-%dT%H:%M:%SZ")
    if action == "tune_reset":
        metric, setting = (form.get("metric") or [""])[0], (form.get("setting") or [""])[0]
        if setting not in settings.get(metric, {}):
            return "tune_bad"
        old = settings[metric].pop(setting)
        settings = {m: s for m, s in settings.items() if s}
        default = st.bl.tunable()[metric][setting][0]
        config["log"].append({"at": stamp, "metric": metric, "setting": setting, "from": old, "to": default,
                              "why": "reset to the default"})
        _put_json(s3, bucket, config_key(vehicle_id), {"settings": settings, "log": config["log"][-TUNING_LOG_KEEP:]})
        return "tune_reset"
    review = _get_json(s3, bucket, review_key(vehicle_id)) or {}
    pid = (form.get("pid") or [""])[0]
    p = next((p for p in review.get("proposals", []) if p.get("id") == pid and p.get("status") == "pending"), None)
    if p is None:
        return "tune_bad"
    if action == "tune_dismiss":
        p["status"] = "dismissed"
        _put_json(s3, bucket, review_key(vehicle_id), review)
        return "tune_dismissed"
    value = st.bl.clean_setting(p.get("metric"), p.get("setting"), p.get("proposed"))
    if action != "tune_accept" or value is None:
        return "tune_bad"
    current = settings.get(p["metric"], {}).get(p["setting"], st.bl.tunable()[p["metric"]][p["setting"]][0])
    settings.setdefault(p["metric"], {})[p["setting"]] = value
    config["log"].append({"at": stamp, "metric": p["metric"], "setting": p["setting"], "from": current, "to": value,
                          "why": f"accepted from the review of {str(review.get('created_at', ''))[:10]}"})
    _put_json(s3, bucket, config_key(vehicle_id), {"settings": settings, "log": config["log"][-TUNING_LOG_KEEP:]})
    p["status"] = "accepted"
    _put_json(s3, bucket, review_key(vehicle_id), review)
    return "tune_accepted"


def scheduled_reviews(table, s3, bucket, now, client=None, ssm=None):
    """The monthly EventBridge run: one review per vehicle. Not counted against the daily cap."""
    if not ai_enabled():
        return {"tuning_review": "skipped: AI is off"}
    out = {}
    for v in _list_prefixes(s3, bucket, VEHICLE_PREFIX):
        out[v] = run_review(v, table, s3, bucket, now, client, ssm)
    print(json.dumps({"tuning_review": out}))
    return {"tuning_review": out}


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
    if "requestContext" not in event and event.get("tuning_review") is True:
        # The monthly schedule. A Function URL request always has requestContext,
        # so this path can't be reached from the internet.
        if table is None or s3 is None:
            import boto3
            table = table or boto3.resource("dynamodb").Table(os.environ["TABLE_NAME"])
            s3 = s3 or _s3_client()
        return scheduled_reviews(table, s3, os.environ["DATA_BUCKET"], now or datetime.now(timezone.utc),
                                 ai_client, ssm)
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

    def redirect(location):
        # 303: the browser reloads the page with GET, so a refresh can't re-post.
        return {"statusCode": 303, "body": "",
                "headers": {"Location": location, "Cache-Control": "no-store", "Referrer-Policy": "no-referrer"}}

    if method == "POST":
        form = _form(event)
        action = ((form or {}).get("action") or [""])[0]
        when = now or datetime.now(timezone.utc)
        if action == "advise" and ai_enabled():
            result = advise(form, vehicle_id, table, s3, bucket, when, ai_client, ssm)
            print(json.dumps({"ai": action, "result": result, "vehicle": vehicle_id}))
            metric = (form.get("issue") or [""])[0]
            return redirect(link(v=vehicle_id, i=metric, n=result) + "#next" if metric in st.METRICS
                            else link(v=vehicle_id, p="tuning", n=result))
        if action == "review" and ai_enabled():
            result = ("ai_limit" if not take_quota(s3, bucket, vehicle_id, when.date())
                      else run_review(vehicle_id, table, s3, bucket, when, ai_client, ssm))
            return redirect(link(v=vehicle_id, p="tuning", n=result))
        if action in ("tune_accept", "tune_dismiss", "tune_reset"):
            result = decide(form, vehicle_id, s3, bucket, when)
            print(json.dumps({"tuning": action, "result": result, "vehicle": vehicle_id}))
            return redirect(link(v=vehicle_id, p="tuning", n=result))
        today = (now or datetime.now(timezone.utc)).date()
        result = "bad" if form is None else save_note(s3, bucket, vehicle_id, form, today)
        print(json.dumps({"service_note": result, "vehicle": vehicle_id}))
        # Back to where the note was added: an issue page's "I tried something" box, or the service log.
        back_to = ((form or {}).get("issue") or [""])[0]
        return redirect(link(v=vehicle_id, i=back_to, n=result) + "#tried" if back_to in st.METRICS
                        else link(v=vehicle_id, n=result) + "#service")

    issue_metric, page_name = qs.get("i"), qs.get("p")
    if issue_metric is not None and issue_metric not in st.METRICS:
        return NOT_FOUND
    if page_name not in (None, "issues", "tuning"):
        return NOT_FOUND
    if page_name == "tuning":
        page = st.build_tuning_page(vehicle_id, _get_json(s3, bucket, review_key(vehicle_id)),
                                    load_config(s3, bucket, vehicle_id), now or datetime.now(timezone.utc),
                                    link(v=vehicle_id), action=link(v=vehicle_id) if can_upload else None,
                                    message=qs.get("n") if can_upload else None,
                                    can_review=can_upload and ai_enabled())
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

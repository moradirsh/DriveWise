# The stats page Lambda: behind a Function URL, checks the secret key, reads the car's data and returns the HTML page (with an upload button for the upload key).
"""Stats page Lambda (ADR 0008), served by a Lambda Function URL.

  GET <function url>/?k=<view key>[&v=<vehicle>][&r=30|90|365|all]
  GET <function url>/?u=<upload key>[...]   same page + "Upload drives" (ADR 0009)

The URL itself is public, so the page is protected by long random keys kept
in SSM Parameter Store (SecureStrings, created by infra/stats_url.sh):
  STATS_KEY_PARAM   view only. This is the link in the report emails.
  UPLOAD_KEY_PARAM  view + upload. The home-screen bookmark; never emailed.
A wrong or missing key gets a plain 404 before any DynamoDB or S3 read, so
guessing costs one tiny Lambda call and reveals nothing. Keys are never logged.

Reads: TRIP items, GSI1 summaries and BASE# results (DynamoDB), the newest
report JSON under reports/vehicle_id=<id>/ (S3).
Upload: the Lambda writes nothing itself. With the upload key it signs a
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
from datetime import datetime, timezone
from urllib.parse import urlencode, urlsplit

try:
    import stats as st
except ImportError:  # running from repo root (tests)
    from lambdas.stats import stats as st

VEHICLE_PREFIX = "raw/vehicle_id="
REPORT_PREFIX = "reports/vehicle_id="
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
    return trips, summaries, base, latest_report(s3, bucket, vehicle_id)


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


def handler(event, context=None, table=None, s3=None, ssm=None, now=None):
    method = (event.get("requestContext") or {}).get("http", {}).get("method", "GET")
    qs = event.get("queryStringParameters") or {}
    if method != "GET":
        return NOT_FOUND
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

    started = time.monotonic()
    trips, summaries, base, report = load(vehicle_id, table, s3, bucket)
    upload = upload_form(s3, bucket, vehicle_id) if can_upload else None
    page = st.build_page(vehicle_id, trips, summaries, base, report,
                         now or datetime.now(timezone.utc), range_key, link, vehicles, upload)
    hdrs = headers()
    if upload:
        origin = "{0.scheme}://{0.netloc}".format(urlsplit(upload["url"]))
        script_hash = base64.b64encode(hashlib.sha256(st.UPLOAD_JS.encode()).digest()).decode()
        hdrs = headers(f"form-action {origin}; connect-src {origin}; script-src 'sha256-{script_hash}'")
    print(json.dumps({"stats_page": vehicle_id, "range": range_key, "trips": len(trips),
                      "upload": bool(upload), "ms": int((time.monotonic() - started) * 1000)}))
    return _response(200, page, hdrs)

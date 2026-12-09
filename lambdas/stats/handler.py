# The stats page Lambda: behind a Function URL, checks the secret key, reads the car's data and returns the HTML page.
"""Stats page Lambda (ADR 0008), served by a Lambda Function URL.

  GET <function url>/?k=<key>[&v=<vehicle>][&r=30|90|365|all]

The URL itself is public, so the page is protected by a long random key kept
in SSM Parameter Store (SecureString, STATS_KEY_PARAM), created by hand like
the Anthropic key. A wrong or missing key gets a plain 404 before any
DynamoDB or S3 read, so guessing costs one tiny Lambda call and reveals
nothing. The key is never logged.

Reads (all Query/Get, nothing is written):
  - TRIP items and GSI1 summaries for the charted parameters (DynamoDB)
  - BASE# results from the nightly baseline (DynamoDB)
  - the newest report JSON under reports/vehicle_id=<id>/ (S3)
"""
import hmac
import json
import os
import re
import time
from datetime import datetime, timezone
from urllib.parse import urlencode

try:
    import stats as st
except ImportError:  # running from repo root (tests)
    from lambdas.stats import stats as st

VEHICLE_PREFIX = "raw/vehicle_id="
REPORT_PREFIX = "reports/vehicle_id="
VEHICLE_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
MIN_KEY_LEN = 32
KEY_CACHE_S = 300  # a rotated key takes effect within 5 minutes

_key = {"value": None, "at": 0.0}

HEADERS = {
    "Content-Type": "text/html; charset=utf-8",
    "Cache-Control": "no-store",
    "Referrer-Policy": "no-referrer",  # the key is in the URL; never leak it to another site
    "X-Robots-Tag": "noindex, nofollow",
    "X-Content-Type-Options": "nosniff",
    "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; img-src data:; "
                               "base-uri 'none'; form-action 'none'; frame-ancestors 'none'",
}


def _access_key(ssm=None):
    if _key["value"] is None or time.monotonic() - _key["at"] > KEY_CACHE_S:
        if ssm is None:
            import boto3
            ssm = boto3.client("ssm")
        _key["value"] = ssm.get_parameter(Name=os.environ["STATS_KEY_PARAM"],
                                          WithDecryption=True)["Parameter"]["Value"]
        _key["at"] = time.monotonic()
    return _key["value"]


def _response(status, body, headers=HEADERS):
    return {"statusCode": status, "headers": headers, "body": body}


NOT_FOUND = _response(404, "Not found", {"Content-Type": "text/plain", "Cache-Control": "no-store"})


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


def handler(event, context=None, table=None, s3=None, ssm=None, now=None):
    method = (event.get("requestContext") or {}).get("http", {}).get("method", "GET")
    qs = event.get("queryStringParameters") or {}
    key = _access_key(ssm)
    given = qs.get("k", "")
    # An unset or short key must never let an empty k through.
    if method != "GET" or not key or len(key) < MIN_KEY_LEN or \
            not hmac.compare_digest(given.encode(), key.encode()):
        return NOT_FOUND

    if table is None or s3 is None:
        import boto3
        table = table or boto3.resource("dynamodb").Table(os.environ["TABLE_NAME"])
        s3 = s3 or boto3.client("s3")
    bucket = os.environ["DATA_BUCKET"]

    vehicles = _list_prefixes(s3, bucket, VEHICLE_PREFIX)
    vehicle_id = qs.get("v") or (vehicles[0] if vehicles else None)
    if vehicle_id is None:
        return _response(200, "<!DOCTYPE html><p>No vehicles uploaded yet.</p>")
    if not VEHICLE_RE.match(vehicle_id) or vehicle_id not in vehicles:
        return NOT_FOUND

    range_key = qs.get("r", st.DEFAULT_RANGE)

    def link(**params):
        return "?" + urlencode({"k": given, **params})

    started = time.monotonic()
    trips, summaries, base, report = load(vehicle_id, table, s3, bucket)
    page = st.build_page(vehicle_id, trips, summaries, base, report,
                         now or datetime.now(timezone.utc), range_key, link, vehicles)
    print(json.dumps({"stats_page": vehicle_id, "range": range_key, "trips": len(trips),
                      "ms": int((time.monotonic() - started) * 1000)}))
    return _response(200, page)

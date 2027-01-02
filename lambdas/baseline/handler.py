# The nightly Lambda: for each car, loads its trips from DynamoDB, runs the baseline rules, and saves one result per metric.
"""Baseline Lambda. Runs on a schedule (EventBridge) or by hand.

Event (optional): {"vehicle_ids": ["mazda6"]}. Without it, every vehicle that
has a folder under raw/ in S3 is processed (vehicle_id=<id>/ prefixes), so
no table scan is needed.

Per vehicle:
  1. Query the TRIP items (PK = VEH#<id>, SK begins_with TRIP#).
  2. Use the newest summary_version among them. Trips still at an older
     version (for example, during a reprocess) are left out until they are
     re-summarized, so a baseline never mixes two summary definitions.
  3. Query GSI1 once per monitored parameter for its SUM items (ADR 0003, pattern 3).
  4. Read the owner's accepted tuning settings (config/vehicle_id=<id>/tuning.json,
     ADR 0012), run baseline.evaluate_vehicle() with them and write one item per metric:
     PK = VEH#<id>, SK = BASE#<param>#<window>. Each run overwrites the last.
  5. Open, update or close issues (baseline.update_issues) and write each
     changed one: SK = ISSUE#<metric>#<opened>. Closed issues are kept, so
     the stats page can show what was fixed and when.
  6. Send a "BaselineCompleted" event to EventBridge; the report Lambda
     listens for it and decides whether a report is worth sending (ADR 0006).
"""
import json
import os
from collections import Counter
from datetime import datetime, timezone
from decimal import Decimal

try:
    import baseline as bl
except ImportError:  # running from repo root (tests)
    from lambdas.baseline import baseline as bl

VEHICLE_PREFIX = "raw/vehicle_id="
CONFIG_PREFIX = "config/vehicle_id="


def to_ddb(x):
    if isinstance(x, float):
        return Decimal(str(round(x, 6)))
    if isinstance(x, dict):
        return {k: to_ddb(v) for k, v in x.items()}
    if isinstance(x, list):
        return [to_ddb(v) for v in x]
    return x


def _query_all(table, **kw):
    items = []
    while True:
        page = table.query(**kw)
        items += page.get("Items", [])
        if "LastEvaluatedKey" not in page:
            return items
        kw["ExclusiveStartKey"] = page["LastEvaluatedKey"]


def list_vehicles(s3, bucket):
    vehicles, token = [], None
    while True:
        kw = {"Bucket": bucket, "Prefix": VEHICLE_PREFIX, "Delimiter": "/"}
        if token:
            kw["ContinuationToken"] = token
        page = s3.list_objects_v2(**kw)
        for p in page.get("CommonPrefixes", []):
            vehicles.append(p["Prefix"][len(VEHICLE_PREFIX):].rstrip("/"))
        token = page.get("NextContinuationToken")
        if not token:
            return vehicles


def load_tuning(s3, bucket, vehicle_id):
    """The accepted settings ({metric: {setting: value}}), {} if none. Lists the exact
    key first: with ListBucket limited to a prefix, a GET on a missing key is a 403."""
    key = f"{CONFIG_PREFIX}{vehicle_id}/tuning.json"
    page = s3.list_objects_v2(Bucket=bucket, Prefix=key)
    if not any(o["Key"] == key for o in page.get("Contents", [])):
        return {}
    body = json.loads(s3.get_object(Bucket=bucket, Key=key)["Body"].read())
    return bl.clean_tuning(body.get("settings"))


def run_vehicle(vehicle_id, table, now=None, tuning=None):
    pk = f"VEH#{vehicle_id}"
    trips = _query_all(table, KeyConditionExpression="PK = :pk AND begins_with(SK, :p)",
                       ExpressionAttributeValues={":pk": pk, ":p": "TRIP#"})
    if not trips:
        return {"vehicle": vehicle_id, "trips": 0, "status": "no_trips"}

    versions = Counter(int(t.get("summary_version", 1)) for t in trips)
    version = max(versions)

    summaries = []
    for param in sorted({m.param for m in bl.MONITORED} | {bl.AMBIENT.param}):  # + outside temp for context
        summaries += _query_all(table, IndexName="GSI1",
                                KeyConditionExpression="GSI1PK = :g",
                                ExpressionAttributeValues={":g": f"{pk}#PARAM#{param}"})

    results = bl.add_outside_context(bl.evaluate_vehicle(trips, summaries, version, tuning=tuning),
                                     trips, summaries, version)
    why = {m.name: m.why for m in bl.MONITORED} | {bl.MISFIRE_METRIC: bl.MISFIRE_WHY}
    computed_at = (now or datetime.now(timezone.utc)).strftime("%Y-%m-%dT%H:%M:%SZ")
    with table.batch_writer(overwrite_by_pkeys=["PK", "SK"]) as bw:
        for r in results:
            bw.put_item(Item=to_ddb({
                "PK": pk, "SK": f"BASE#{r['param']}#{r['window']}",
                **r, "why": why.get(r["metric"], ""),
                "summary_version": version, "rules_version": bl.RULES_VERSION,
                "computed_at": computed_at,
            }))

    issues = _query_all(table, KeyConditionExpression="PK = :pk AND begins_with(SK, :p)",
                        ExpressionAttributeValues={":pk": pk, ":p": "ISSUE#"})
    open_issues = {i["metric"]: i for i in sorted(issues, key=lambda i: i["opened"])
                   if i.get("status") == "open"}
    changed = bl.update_issues(results, open_issues, computed_at)
    with table.batch_writer(overwrite_by_pkeys=["PK", "SK"]) as bw:
        for i in changed:
            item = {k: v for k, v in i.items() if k not in ("PK", "SK") and v is not None}
            bw.put_item(Item=to_ddb({"PK": pk, "SK": f"ISSUE#{i['metric']}#{i['opened']}", **item}))

    return {
        "vehicle": vehicle_id, "trips": len(trips), "summary_version": version,
        "trips_skipped_old_version": sum(n for v, n in versions.items() if v != version),
        "status": dict(Counter(r["status"] for r in results)),
        "tuned": sorted(r["metric"] for r in results if r.get("tuned")),
        "flagged": [{"metric": r["metric"], "flags": [f["type"] for f in r["flags"]]}
                    for r in results if r["flags"]],
        "issues_open": sorted(i["metric"] for i in changed if i["status"] == "open"),
        "issues_closed": sorted(i["metric"] for i in changed if i["status"] == "closed"),
    }


EVENT_SOURCE = "drivewise.baseline"


def _announce(events, summaries):
    """One BaselineCompleted event per vehicle that has trips."""
    entries = [{"Source": EVENT_SOURCE, "DetailType": "BaselineCompleted",
                "Detail": json.dumps(s)} for s in summaries if s.get("trips")]
    for i in range(0, len(entries), 10):  # PutEvents takes at most 10 entries
        resp = events.put_events(Entries=entries[i:i + 10])
        if resp.get("FailedEntryCount"):
            raise RuntimeError(f"EventBridge rejected entries: {resp['Entries']}")


def handler(event, context=None, s3=None, table=None, events=None):
    if s3 is None or table is None or events is None:
        import boto3
        s3 = s3 or boto3.client("s3")
        table = table or boto3.resource("dynamodb").Table(os.environ["TABLE_NAME"])
        events = events or boto3.client("events")

    bucket = os.environ["RAW_BUCKET"]
    vehicles = (event or {}).get("vehicle_ids") or list_vehicles(s3, bucket)
    out = []
    for v in vehicles:
        summary = run_vehicle(v, table, tuning=load_tuning(s3, bucket, v))
        print(json.dumps(summary))  # one log line per vehicle; flagged ones are easy to grep
        out.append(summary)
    _announce(events, out)
    return {"vehicles": out}

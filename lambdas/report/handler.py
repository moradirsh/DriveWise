# The report Lambda: after each nightly baseline run, decides if a report is worth sending, has Claude explain the flags, saves it to S3 and emails it.
"""Report Lambda (ADR 0006).

Triggered by the baseline's "BaselineCompleted" EventBridge event (one per
vehicle), or by hand: {"vehicle_id": "mazda6", "digest": true}. Add
"force": true to send even when nothing changed, and "use_claude": true to
call Claude even when nothing is flagged (to test the model path).

  1. Load the vehicle's BASE# results (what the rules decided).
  2. Report if new flags appeared since the previous run, or if it is the
     weekly digest day (Sunday UTC). Otherwise stop: no "all ok" spam. The
     digest also sums up the week from TRIP#/ISSUE# items (report.week_summary)
     and warns first when no drive has come in for NO_UPLOAD_DAYS.
  3. Severity comes from the flag types (report.severity), not from Claude.
  4. If anything is flagged, Claude Opus 5.5 writes the explanation as JSON
     in a fixed schema; report.validate() drops anything about unflagged
     metrics. If Claude fails or refuses, the email still goes out with the
     raw rule results (report.fallback_report).
  5. Save the report to S3 (reports/vehicle_id=<id>/...), email it via SNS,
     then record this run's flags in REPORT#state for the next comparison.
     The email ends with a link to the stats page (ADR 0008) when STATS_URL
     is set; if the link can't be built, the email goes out without it.

Provider (LLM_PROVIDER, set by the stack; ADR 0006):
  anthropic  Anthropic API. The key is read from SSM Parameter Store
             (SecureString, ANTHROPIC_KEY_PARAM) on first use; refusals are
             retried server-side on a fallback model ("fallbacks": "default").
  bedrock    Amazon Bedrock via a US cross-region inference profile; IAM role
             auth, refusals retried client-side (middleware). Blocked on this
             AWS account for now, kept so switching back is one deploy.
"""
import json
import os
from datetime import datetime, timezone
from urllib.parse import urlencode

import anthropic

try:
    import report as rp
except ImportError:  # running from repo root (tests)
    from lambdas.report import report as rp

PROVIDER = os.environ.get("LLM_PROVIDER", "anthropic")
DEFAULT_MODELS = {"anthropic": "claude-opus-5-5", "bedrock": "us.anthropic.claude-opus-5-5"}
MODEL = os.environ.get("MODEL_ID", DEFAULT_MODELS[PROVIDER])
# Bedrock only: if Opus 5.5 declines, the SDK middleware retries on this model.
BEDROCK_FALLBACK_MODEL = os.environ.get("FALLBACK_MODEL_ID", "us.anthropic.claude-opus-4-8")
DIGEST_WEEKDAY = 6  # Sunday

_api_key = None  # cached across warm invocations: one SSM read per cold start


def _anthropic_key(ssm=None):
    global _api_key
    if _api_key is None:
        if ssm is None:
            import boto3
            ssm = boto3.client("ssm")
        _api_key = ssm.get_parameter(Name=os.environ["ANTHROPIC_KEY_PARAM"],
                                     WithDecryption=True)["Parameter"]["Value"]
    return _api_key


def make_claude(ssm=None):
    if PROVIDER == "bedrock":
        return anthropic.AnthropicBedrock(
            aws_region=os.environ.get("BEDROCK_REGION", "us-west-2"),
            timeout=120, max_retries=2,
            middleware=[anthropic.BetaRefusalFallbackMiddleware([{"model": BEDROCK_FALLBACK_MODEL}])],
        )
    return anthropic.Anthropic(api_key=_anthropic_key(ssm), timeout=120, max_retries=2)


def provider_extras():
    """Request fields that differ by provider. The Anthropic API re-runs a
    declined request on a suitable fallback model inside the same call;
    Bedrock has no server-side fallbacks (the middleware handles it there)."""
    if PROVIDER == "bedrock":
        return {}
    return {"betas": ["server-side-fallback-2026-07-01"], "fallbacks": "default"}


def explain(claude, vehicle_id, results):
    """Returns (report, written_by). Never raises for model problems."""
    payload = rp.prompt_payload(vehicle_id, results)
    try:
        resp = claude.beta.messages.create(
            model=MODEL,
            max_tokens=16000,
            system=rp.SYSTEM_PROMPT,
            messages=[{"role": "user", "content": rp.user_message(payload)}],
            output_config={"effort": "medium",
                           "format": {"type": "json_schema", "schema": rp.REPORT_SCHEMA}},
            **provider_extras(),
        )
    except anthropic.APIStatusError as e:
        print(json.dumps({"claude_error": f"HTTP {e.status_code}: {e.message}"}))
        return rp.fallback_report(results, f"model error {e.status_code}"), "rules"
    except anthropic.APIConnectionError as e:
        print(json.dumps({"claude_error": f"connection: {e}"}))
        return rp.fallback_report(results, "model unreachable"), "rules"

    if resp.stop_reason != "end_turn":  # refusal (after fallback) or max_tokens
        print(json.dumps({"claude_stop": resp.stop_reason}))
        return rp.fallback_report(results, f"stopped: {resp.stop_reason}"), "rules"
    try:
        text = next(b.text for b in resp.content if b.type == "text")
        return rp.validate(json.loads(text), results), getattr(resp, "model", MODEL)
    except (StopIteration, json.JSONDecodeError) as e:
        print(json.dumps({"claude_bad_output": str(e)}))
        return rp.fallback_report(results, "unreadable model output"), "rules"


def stats_link(vehicle_id, ssm=None):
    """Private link to the stats page, or None. Read fresh each time (one
    report a night at most), so a rotated key is picked up right away. Never
    raises: a missing link must not stop the report."""
    url, param = os.environ.get("STATS_URL"), os.environ.get("STATS_KEY_PARAM")
    if not url or not param:
        return None
    try:
        if ssm is None:
            import boto3
            ssm = boto3.client("ssm")
        key = ssm.get_parameter(Name=param, WithDecryption=True)["Parameter"]["Value"]
    except Exception as e:  # e.g. ParameterNotFound before stats_url.sh has run
        print(json.dumps({"stats_link_error": type(e).__name__}))
        return None
    return f"{url}?{urlencode({'k': key, 'v': vehicle_id})}"


def latest_tuning_review(s3, vehicle_id):
    """The latest tuning review (ADR 0012), or None. Never raises: a missing or
    unreadable review must not stop the digest."""
    bucket, key = os.environ.get("REPORT_BUCKET"), f"advice/vehicle_id={vehicle_id}/tuning/latest.json"
    try:
        page = s3.list_objects_v2(Bucket=bucket, Prefix=key)
        if not any(o["Key"] == key for o in page.get("Contents", [])):
            return None
        return json.loads(s3.get_object(Bucket=bucket, Key=key)["Body"].read())
    except Exception as e:
        print(json.dumps({"tuning_review_error": type(e).__name__}))
        return None


def _query_all(table, pk, prefix):
    items, kw = [], {"KeyConditionExpression": "PK = :pk AND begins_with(SK, :p)",
                     "ExpressionAttributeValues": {":pk": pk, ":p": prefix}}
    while True:
        page = table.query(**kw)
        items += page.get("Items", [])
        if "LastEvaluatedKey" not in page:
            return items
        kw["ExclusiveStartKey"] = page["LastEvaluatedKey"]


def _event_time(event, now):
    if now:
        return now
    if event.get("time"):
        return datetime.fromisoformat(event["time"].replace("Z", "+00:00"))
    return datetime.now(timezone.utc)


def handler(event, context=None, table=None, s3=None, sns=None, claude=None, now=None, ssm=None):
    if table is None or s3 is None or sns is None:
        import boto3
        table = table or boto3.resource("dynamodb").Table(os.environ["TABLE_NAME"])
        s3 = s3 or boto3.client("s3")
        sns = sns or boto3.client("sns")

    detail = event.get("detail") or event
    vehicle_id = detail.get("vehicle") or detail["vehicle_id"]
    when = _event_time(event, now)
    digest = bool(event["digest"]) if "digest" in event else when.weekday() == DIGEST_WEEKDAY
    pk = f"VEH#{vehicle_id}"

    results = table.query(KeyConditionExpression="PK = :pk AND begins_with(SK, :p)",
                          ExpressionAttributeValues={":pk": pk, ":p": "BASE#"}).get("Items", [])
    if not results:
        return {"vehicle": vehicle_id, "status": "no_baseline"}

    state = table.get_item(Key={"PK": pk, "SK": "REPORT#state"}).get("Item") or {}
    signature = rp.flag_signature(results)
    out = {"vehicle": vehicle_id, "signature": signature, "digest": digest}

    if event.get("force") or rp.should_report(results, state.get("signature"), digest):
        level = rp.severity(results)
        if signature or event.get("use_claude"):
            report, written_by = explain(claude or make_claude(), vehicle_id, results)
        else:  # nothing flagged: no need to pay for a model call
            report, written_by = rp.validate({}, results), "rules"
            report["data_notes"] = ", ".join(r["metric"] for r in results
                                             if r.get("status") == "insufficient_data")
            if report["data_notes"]:
                report["data_notes"] = "Not enough trips yet for: " + report["data_notes"]

        day = when.strftime("%Y-%m-%d")
        kind = "digest" if digest else "alert"
        week = None
        if digest:  # the weekly digest also summarises the week (and warns if no drives came in)
            week = rp.week_summary(_query_all(table, pk, "TRIP#"), _query_all(table, pk, "ISSUE#"), when)
            week["tuning"] = rp.tuning_summary(latest_tuning_review(s3, vehicle_id), when)
        subject, body = rp.render_email(vehicle_id, report, level, kind, day,
                                        stats_link(vehicle_id, ssm), week)
        key = f"reports/vehicle_id={vehicle_id}/{day}_{kind}.json"
        s3.put_object(Bucket=os.environ["REPORT_BUCKET"], Key=key, ContentType="application/json",
                      Body=json.dumps({"vehicle": vehicle_id, "day": day, "kind": kind,
                                       "level": level, "written_by": written_by,
                                       "signature": signature, "report": report,
                                       **({"week": week} if week else {})}, indent=1, default=str))
        sns.publish(TopicArn=os.environ["REPORT_TOPIC_ARN"], Subject=subject, Message=body)
        out.update({"status": "sent", "level": level, "written_by": written_by, "s3_key": key})
    else:
        out["status"] = "skipped"

    # Remember tonight's flags so a persisting flag isn't re-sent every night.
    table.put_item(Item={"PK": pk, "SK": "REPORT#state", "signature": signature,
                         "updated_at": when.strftime("%Y-%m-%dT%H:%M:%SZ")})
    print(json.dumps(out))
    return out

# The report Lambda: after each nightly baseline run, decides if a report is worth sending, has Claude explain the flags, saves it to S3 and emails it.
"""Report Lambda (ADR 0006).

Triggered by the baseline's "BaselineCompleted" EventBridge event (one per
vehicle), or by hand: {"vehicle_id": "mazda6", "digest": true}. Add
"force": true to send even when nothing changed, and "use_claude": true to
call Claude even when nothing is flagged (to test the Bedrock path).

  1. Load the vehicle's BASE# results (what the rules decided).
  2. Report if new flags appeared since the previous run, or if it is the
     weekly digest day (Sunday UTC). Otherwise stop: no "all ok" spam.
  3. Severity comes from the flag types (report.severity), not from Claude.
  4. If anything is flagged, Claude (Opus 5.5 on Bedrock, via the US
     cross-region inference profile on bedrock-runtime) writes the
     explanation as JSON in a fixed schema; report.validate() drops anything
     about unflagged metrics. If Claude fails or refuses, the email still goes
     out with the raw rule results (report.fallback_report).
  5. Save the report to S3 (reports/vehicle_id=<id>/...), email it via SNS,
     then record this run's flags in REPORT#state for the next comparison.
"""
import json
import os
from datetime import datetime, timezone

import anthropic

try:
    import report as rp
except ImportError:  # running from repo root (tests)
    from lambdas.report import report as rp

# US cross-region inference profiles: requests stay in US regions. The
# bedrock-mantle endpoint (AnthropicBedrockMantle) returned 404 for every
# Claude model on this account, so this uses bedrock-runtime (ADR 0006).
MODEL = os.environ.get("MODEL_ID", "us.anthropic.claude-opus-5-5")
# If Opus 5.5 declines (safety classifier), the SDK retries on this model.
FALLBACK_MODEL = os.environ.get("FALLBACK_MODEL_ID", "us.anthropic.claude-opus-4-8")
DIGEST_WEEKDAY = 6  # Sunday


def make_claude():
    return anthropic.AnthropicBedrock(
        aws_region=os.environ.get("BEDROCK_REGION", "us-west-2"),
        timeout=120, max_retries=2,
        middleware=[anthropic.BetaRefusalFallbackMiddleware([{"model": FALLBACK_MODEL}])],
    )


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


def _event_time(event, now):
    if now:
        return now
    if event.get("time"):
        return datetime.fromisoformat(event["time"].replace("Z", "+00:00"))
    return datetime.now(timezone.utc)


def handler(event, context=None, table=None, s3=None, sns=None, claude=None, now=None):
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
        subject, body = rp.render_email(vehicle_id, report, level, kind, day)
        key = f"reports/vehicle_id={vehicle_id}/{day}_{kind}.json"
        s3.put_object(Bucket=os.environ["REPORT_BUCKET"], Key=key, ContentType="application/json",
                      Body=json.dumps({"vehicle": vehicle_id, "day": day, "kind": kind,
                                       "level": level, "written_by": written_by,
                                       "signature": signature, "report": report}, indent=1))
        sns.publish(TopicArn=os.environ["REPORT_TOPIC_ARN"], Subject=subject, Message=body)
        out.update({"status": "sent", "level": level, "written_by": written_by, "s3_key": key})
    else:
        out["status"] = "skipped"

    # Remember tonight's flags so a persisting flag isn't re-sent every night.
    table.put_item(Item={"PK": pk, "SK": "REPORT#state", "signature": signature,
                         "updated_at": when.strftime("%Y-%m-%dT%H:%M:%SZ")})
    print(json.dumps(out))
    return out

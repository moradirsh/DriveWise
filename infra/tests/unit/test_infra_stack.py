# Checks the AWS setup before deploying: buckets stay private, permissions stay tight, and nothing quietly costs money while idle.
"""Assertions on the synthesized CloudFormation template (no AWS calls).

Run from infra/: python -m pytest -q
Bundling is skipped here (aws:cdk:bundling-stacks = []), so tests don't pip install.
"""
import json

import aws_cdk as cdk
import pytest
from aws_cdk.assertions import Match, Template

from infra.infra_stack import InfraStack


@pytest.fixture(scope="module")
def template():
    app = cdk.App(context={"aws:cdk:bundling-stacks": []})
    stack = InfraStack(app, "TestStack", env=cdk.Environment(account="123456789012", region="us-west-2"))
    return Template.from_stack(stack)


def test_bucket_blocks_public_access_and_is_encrypted(template):
    template.has_resource_properties("AWS::S3::Bucket", {
        "PublicAccessBlockConfiguration": {
            "BlockPublicAcls": True, "BlockPublicPolicy": True,
            "IgnorePublicAcls": True, "RestrictPublicBuckets": True,
        },
        "BucketEncryption": {"ServerSideEncryptionConfiguration": [
            {"ServerSideEncryptionByDefault": {"SSEAlgorithm": "AES256"}}]},
    })


def test_bucket_denies_non_tls_requests(template):
    template.has_resource_properties("AWS::S3::BucketPolicy", {
        "PolicyDocument": {"Statement": Match.array_with([Match.object_like({
            "Effect": "Deny",
            "Condition": {"Bool": {"aws:SecureTransport": "false"}},
        })])},
    })


def test_raw_bucket_survives_stack_deletion(template):
    template.has_resource("AWS::S3::Bucket", {"DeletionPolicy": "Retain", "UpdateReplacePolicy": "Retain"})


def test_raw_prefix_moves_to_infrequent_access(template):
    template.has_resource_properties("AWS::S3::Bucket", {
        "LifecycleConfiguration": {"Rules": Match.array_with([Match.object_like({
            "Prefix": "raw/", "Status": "Enabled",
            "Transitions": [{"StorageClass": "STANDARD_IA", "TransitionInDays": 30}],
        })])},
    })


def test_table_matches_adr_0003(template):
    template.has_resource_properties("AWS::DynamoDB::Table", {
        "BillingMode": "PAY_PER_REQUEST",
        "KeySchema": [{"AttributeName": "PK", "KeyType": "HASH"},
                      {"AttributeName": "SK", "KeyType": "RANGE"}],
        "GlobalSecondaryIndexes": [{
            "IndexName": "GSI1",
            "KeySchema": [{"AttributeName": "GSI1PK", "KeyType": "HASH"},
                          {"AttributeName": "GSI1SK", "KeyType": "RANGE"}],
            "Projection": {"ProjectionType": "ALL"},
        }],
    })


def test_no_hourly_billed_resources(template):
    # Cost rule: nothing that charges per hour while idle.
    for rtype in ["AWS::EC2::NatGateway", "AWS::ElastiCache::CacheCluster",
                  "AWS::RDS::DBInstance", "AWS::EC2::Instance"]:
        template.resource_count_is(rtype, 0)


def test_ingest_lambda_config(template):
    template.has_resource_properties("AWS::Lambda::Function", {
        "Handler": "handler.handler",
        "Runtime": "python3.13",
        "Architectures": ["arm64"],
        "MemorySize": 512,
        "Timeout": 60,
        "Environment": {"Variables": {"TABLE_NAME": Match.any_value()}},
    })


def test_logs_expire(template):
    template.has_resource_properties("AWS::Logs::LogGroup", {"RetentionInDays": 14})


def test_s3_sends_only_raw_csv_to_the_queue(template):
    config = list(template.find_resources("Custom::S3BucketNotifications").values())[0]
    nc = config["Properties"]["NotificationConfiguration"]
    # S3 no longer invokes the Lambda directly; everything goes through SQS.
    assert "LambdaFunctionConfigurations" not in nc
    [qc] = nc["QueueConfigurations"]
    assert qc["Events"] == ["s3:ObjectCreated:*"]
    rules = qc["Filter"]["Key"]["FilterRules"]
    assert {(r["Name"], r["Value"]) for r in rules} == {("prefix", "raw/"), ("suffix", ".csv")}


def _fn(template, prefix):
    [fn] = [f for name, f in template.find_resources("AWS::Lambda::Function").items()
            if name.startswith(prefix)]
    return fn


def _queues(template):
    queues = template.find_resources("AWS::SQS::Queue")
    main = [q for q in queues.values() if "RedrivePolicy" in q["Properties"]]
    dlq = [q for q in queues.values() if "RedrivePolicy" not in q["Properties"]]
    assert len(main) == 1 and len(dlq) == 1, list(queues)
    return main[0]["Properties"], dlq[0]["Properties"]


def test_failed_messages_go_to_dlq_after_3_tries(template):
    main, _ = _queues(template)
    assert main["RedrivePolicy"]["maxReceiveCount"] == 3
    assert "deadLetterTargetArn" in main["RedrivePolicy"]


def test_visibility_timeout_is_6x_lambda_timeout(template):
    main, _ = _queues(template)
    fn = _fn(template, "IngestFn")
    assert main["VisibilityTimeout"] >= 6 * fn["Properties"]["Timeout"]


def test_dlq_keeps_messages_14_days(template):
    _, dlq = _queues(template)
    assert dlq["MessageRetentionPeriod"] == 14 * 24 * 3600


def test_lambda_reads_queue_with_partial_batch_failures(template):
    template.has_resource_properties("AWS::Lambda::EventSourceMapping", {
        "BatchSize": 5,
        "FunctionResponseTypes": ["ReportBatchItemFailures"],
    })


def test_alarm_when_dlq_not_empty(template):
    template.has_resource_properties("AWS::CloudWatch::Alarm", {
        "MetricName": "ApproximateNumberOfMessagesVisible",
        "Namespace": "AWS/SQS",
        "Threshold": 1,
        "ComparisonOperator": "GreaterThanOrEqualToThreshold",
        "TreatMissingData": "notBreaching",
    })


def test_no_email_subscriptions_unless_email_given(template):
    template.resource_count_is("AWS::SNS::Subscription", 0)
    template.resource_count_is("AWS::SNS::Topic", 1)  # ReportsTopic only


def test_alert_email_wires_alarm_to_sns():
    app = cdk.App(context={"aws:cdk:bundling-stacks": [], "alert_email": "a@example.com"})
    t = Template.from_stack(InfraStack(app, "EmailStack",
                            env=cdk.Environment(account="123456789012", region="us-west-2")))
    t.has_resource_properties("AWS::SNS::Subscription", {"Protocol": "email", "Endpoint": "a@example.com"})
    alarms = t.find_resources("AWS::CloudWatch::Alarm").values()
    assert len(alarms) == 3 and all(a["Properties"].get("AlarmActions") for a in alarms)
    # the same address also gets the health reports
    assert len(t.find_resources("AWS::SNS::Subscription")) == 2


def _policy_statements(template, prefix):
    policies = template.find_resources("AWS::IAM::Policy")
    found = [p for name, p in policies.items() if name.startswith(prefix)]
    assert len(found) == 1, list(policies)
    return found[0]["Properties"]["PolicyDocument"]["Statement"]


def _ingest_policy_statements(template):
    return _policy_statements(template, "IngestFn")


def _actions(st):
    return st["Action"] if isinstance(st["Action"], list) else [st["Action"]]


def test_ingest_dynamodb_access_is_least_privilege(template):
    ddb_actions = set()
    for st in _ingest_policy_statements(template):
        actions = st["Action"] if isinstance(st["Action"], list) else [st["Action"]]
        assert "*" not in actions and "dynamodb:*" not in actions
        ddb_actions |= {a for a in actions if a.startswith("dynamodb:")}
    assert ddb_actions == {"dynamodb:GetItem", "dynamodb:PutItem", "dynamodb:BatchWriteItem"}


def test_ingest_cannot_write_to_s3(template):
    for st in _ingest_policy_statements(template):
        actions = st["Action"] if isinstance(st["Action"], list) else [st["Action"]]
        assert not any(a.startswith("s3:Put") or a.startswith("s3:Delete") for a in actions)


def test_ingest_s3_read_is_scoped_to_raw_prefix(template):
    s3_statements = [st for st in _ingest_policy_statements(template)
                     if any(a.startswith("s3:") for a in
                            (st["Action"] if isinstance(st["Action"], list) else [st["Action"]]))]
    assert s3_statements
    flat = str([st["Resource"] for st in s3_statements])
    assert "/raw/*" in flat


# --- Step 4: baseline Lambda ---

def test_baseline_lambda_config(template):
    p = _fn(template, "BaselineFn")["Properties"]
    assert p["Handler"] == "handler.handler" and p["Runtime"] == "python3.13"
    assert p["Architectures"] == ["arm64"] and p["Timeout"] == 120
    assert set(p["Environment"]["Variables"]) == {"TABLE_NAME", "RAW_BUCKET"}


def test_baseline_runs_nightly(template):
    template.has_resource_properties("AWS::Events::Rule", {
        "ScheduleExpression": "cron(0 11 * * ? *)",
        "State": "ENABLED",
        "Targets": [Match.object_like({"RetryPolicy": {"MaximumRetryAttempts": 2}})],
    })


def test_baseline_dynamodb_access_is_query_and_write_only(template):
    sts = _policy_statements(template, "BaselineFn")
    ddb = [st for st in sts if any(a.startswith("dynamodb:") for a in _actions(st))]
    assert {a for st in ddb for a in _actions(st)} == {"dynamodb:Query", "dynamodb:BatchWriteItem"}
    # GSI1 must be covered too, or the summary query is denied
    assert "/index/*" in str([st["Resource"] for st in ddb])


def test_baseline_can_only_list_raw_folders_not_read_files(template):
    s3_sts = [st for st in _policy_statements(template, "BaselineFn")
              if any(a.startswith("s3:") for a in _actions(st))]
    assert [_actions(st) for st in s3_sts] == [["s3:ListBucket"], ["s3:GetObject"]]
    assert s3_sts[0]["Condition"] == {"StringLike": {"s3:prefix": ["raw/*", "config/*"]}}
    # reads only the accepted tuning settings (ADR 0012), never the CSVs
    assert "/config/*" in str(s3_sts[1]["Resource"]) and "/raw/" not in str(s3_sts[1]["Resource"])


def test_alarm_when_baseline_fails(template):
    template.has_resource_properties("AWS::CloudWatch::Alarm", {
        "MetricName": "Errors", "Namespace": "AWS/Lambda", "Threshold": 1,
        "TreatMissingData": "notBreaching",
    })


# --- Step 5: report Lambda ---

def _stack(**context):
    app = cdk.App(context={"aws:cdk:bundling-stacks": [], **context})
    return Template.from_stack(InfraStack(app, "CtxStack",
                               env=cdk.Environment(account="123456789012", region="us-west-2")))


def test_report_lambda_defaults_to_anthropic_api(template):
    p = _fn(template, "ReportFn")["Properties"]
    assert p["Runtime"] == "python3.13" and p["Architectures"] == ["arm64"]
    env = p["Environment"]["Variables"]
    assert env["LLM_PROVIDER"] == "anthropic" and env["MODEL_ID"] == "claude-opus-5-5"
    assert env["ANTHROPIC_KEY_PARAM"] == "/drivewise/anthropic-api-key"
    assert {"TABLE_NAME", "REPORT_BUCKET", "REPORT_TOPIC_ARN"} <= set(env)
    assert "sk-" not in json.dumps(template.to_json())  # no key in the template


def test_report_lambda_can_switch_to_bedrock():
    t = _stack(llm_provider="bedrock")
    env = _fn(t, "ReportFn")["Properties"]["Environment"]["Variables"]
    assert env["LLM_PROVIDER"] == "bedrock" and env["MODEL_ID"] == "us.anthropic.claude-opus-5-5"
    assert env["FALLBACK_MODEL_ID"] == "us.anthropic.claude-opus-4-8"


def test_unknown_provider_is_rejected():
    with pytest.raises(Exception, match="llm_provider"):
        _stack(llm_provider="openai")


def test_report_runs_on_baseline_event(template):
    template.has_resource_properties("AWS::Events::Rule", {
        "EventPattern": {"source": ["drivewise.baseline"], "detail-type": ["BaselineCompleted"]},
        "Targets": [Match.object_like({"RetryPolicy": {"MaximumRetryAttempts": 2}})],
    })


def test_baseline_may_only_put_events_on_default_bus(template):
    sts = [st for st in _policy_statements(template, "BaselineFn") if "events:PutEvents" in _actions(st)]
    assert len(sts) == 1 and "event-bus/default" in str(sts[0]["Resource"])


def _report_common_checks(sts):
    actions = {a for st in sts for a in _actions(st)}
    ddb = {a for a in actions if a.startswith("dynamodb:")}
    assert ddb == {"dynamodb:Query", "dynamodb:GetItem", "dynamodb:PutItem"}
    s3_sts = [st for st in sts if any(a.startswith("s3:") for a in _actions(st))]
    writes = [st for st in s3_sts if any(a.startswith(("s3:Put", "s3:Delete")) for a in _actions(st))]
    assert writes and all("/reports/*" in str(st["Resource"]) for st in writes)
    # reads: only the latest tuning review, for the digest (ADR 0012)
    reads = [st for st in s3_sts if st not in writes]
    assert all("advice/vehicle_id=*/tuning/*" in str(st.get("Resource", "")) + str(st.get("Condition", ""))
               for st in reads)
    assert not any(a.startswith("s3:Delete") for a in actions)
    assert "sns:Publish" in actions
    return actions


def test_report_permissions_anthropic(template):
    sts = _policy_statements(template, "ReportFn")
    actions = _report_common_checks(sts)
    assert not any(a.startswith("bedrock") for a in actions)
    ssm = [st for st in sts if "ssm:GetParameter" in _actions(st)]
    assert all(_actions(st) == ["ssm:GetParameter"] for st in ssm)
    resources = sorted(str(st["Resource"]) for st in ssm)
    assert len(resources) == 2  # the API key + the stats page key (for the email link)
    assert "parameter/drivewise/anthropic-api-key" in resources[0]
    assert "parameter/drivewise/stats-key" in resources[1]
    assert not any("*" in r.split("parameter/")[-1] for r in resources)


def test_report_permissions_bedrock():
    sts = _policy_statements(_stack(llm_provider="bedrock"), "ReportFn")
    actions = _report_common_checks(sts)
    ssm = [str(st["Resource"]) for st in sts if any(a.startswith("ssm:") for a in _actions(st))]
    assert len(ssm) == 1 and "parameter/drivewise/stats-key" in ssm[0]  # no API key on Bedrock
    bedrock = [st for st in sts if any(a.startswith("bedrock") for a in _actions(st))]
    assert [_actions(st) for st in bedrock] == [["bedrock:InvokeModel"]]
    res = str(bedrock[0]["Resource"])
    for needed in ["inference-profile/us.anthropic.claude-opus-5-5",
                   "foundation-model/anthropic.claude-opus-5-5*",
                   "inference-profile/us.anthropic.claude-opus-4-8"]:
        assert needed in res


def test_report_email_can_differ_from_alert_email():
    app = cdk.App(context={"aws:cdk:bundling-stacks": [], "report_email": "r@example.com"})
    t = Template.from_stack(InfraStack(app, "ReportStack",
                            env=cdk.Environment(account="123456789012", region="us-west-2")))
    t.has_resource_properties("AWS::SNS::Subscription", {"Protocol": "email", "Endpoint": "r@example.com"})
    t.resource_count_is("AWS::SNS::Subscription", 1)


def test_alarm_when_report_fails(template):
    alarms = template.find_resources("AWS::CloudWatch::Alarm")
    assert any("ReportErrors" in name for name in alarms)


# --- Step 6: dashboard ---

def _dashboard_body(template):
    [d] = template.find_resources("AWS::CloudWatch::Dashboard").values()
    return json.dumps(d["Properties"]["DashboardBody"])


def test_one_dashboard_named_drivewise(template):
    template.resource_count_is("AWS::CloudWatch::Dashboard", 1)
    template.has_resource_properties("AWS::CloudWatch::Dashboard", {"DashboardName": "DriveWise"})


def test_dashboard_covers_every_stage(template):
    body = _dashboard_body(template)
    for ref in ["IngestFn", "BaselineFn", "ReportFn", "IngestQueue", "IngestDLQ", "Table",
                "IngestLogs", "BaselineLogs", "ReportLogs", "written_by",
                "IngestDLQNotEmpty", "BaselineErrors", "ReportErrors"]:
        assert ref in body, ref


def test_dashboard_adds_no_paid_custom_metrics(template):
    # cost rule: metric filters / custom namespaces bill $0.30 per metric per month
    template.resource_count_is("AWS::Logs::MetricFilter", 0)
    assert "AWS/" in _dashboard_body(template)
    for alarm in template.find_resources("AWS::CloudWatch::Alarm").values():
        assert alarm["Properties"]["Namespace"].startswith("AWS/")


def test_dashboard_rows_fit_the_24_column_grid(template):
    import re
    body = _dashboard_body(template)
    xs = [int(x) for x in re.findall(r'\\"x\\":(\d+)', body)]
    ws = [int(w) for w in re.findall(r'\\"width\\":(\d+)', body)]
    assert xs and len(xs) == len(ws)
    assert all(x + w <= 24 for x, w in zip(xs, ws))


# --- Stats page (ADR 0008) ---

def test_stats_lambda_config(template):
    p = _fn(template, "StatsFn")["Properties"]
    assert p["Runtime"] == "python3.13" and p["Architectures"] == ["arm64"]
    assert p["Timeout"] <= 120  # an "Ask" runs a few model calls (ADR 0011)
    env = p["Environment"]["Variables"]
    assert env["STATS_KEY_PARAM"] == "/drivewise/stats-key"
    assert env["UPLOAD_KEY_PARAM"] == "/drivewise/upload-key"
    assert env["ANTHROPIC_KEY_PARAM"] == "/drivewise/anthropic-api-key"
    assert env["MODEL_ID"] == "claude-opus-5-5"
    assert set(env) == {"TABLE_NAME", "DATA_BUCKET", "STATS_KEY_PARAM", "UPLOAD_KEY_PARAM",
                        "ANTHROPIC_KEY_PARAM", "MODEL_ID"}


def test_monthly_tuning_review_invokes_the_stats_lambda_with_a_fixed_event(template):
    rules = [r for r in template.find_resources("AWS::Events::Rule").values()
             if r["Properties"].get("ScheduleExpression") == "cron(0 12 1 * ? *)"]
    assert len(rules) == 1
    [target] = rules[0]["Properties"]["Targets"]
    assert json.loads(target["Input"]) == {"tuning_review": True}


def test_stats_ai_is_off_with_bedrock():
    # The page's AI features use the Anthropic API only; with Bedrock they are off.
    t = _stack(llm_provider="bedrock")
    env = _fn(t, "StatsFn")["Properties"]["Environment"]["Variables"]
    assert "ANTHROPIC_KEY_PARAM" not in env and "MODEL_ID" not in env
    assert "anthropic-api-key" not in str(_policy_statements(t, "StatsFn"))
    assert "cron(0 12 1 * ? *)" not in json.dumps(t.to_json())  # no monthly review without the key


def test_stats_has_one_function_url_without_iam_auth(template):
    # the key in the URL is the auth (checked in code before any read)
    template.resource_count_is("AWS::Lambda::Url", 1)
    template.has_resource_properties("AWS::Lambda::Url", {"AuthType": "NONE"})


def test_stats_permissions_are_read_only_and_scoped(template):
    sts = _policy_statements(template, "StatsFn")
    actions = {a for st in sts for a in _actions(st)}
    assert {a for a in actions if a.startswith("dynamodb:")} == {"dynamodb:Query"}
    assert not any(a.startswith(("dynamodb:Put", "dynamodb:Batch",
                                 "dynamodb:Delete", "dynamodb:Update", "sns:", "bedrock"))
                   for a in actions)
    put = [st for st in sts if any(a.startswith(("s3:Put", "s3:Delete")) for a in _actions(st))]
    assert sorted(map(_actions, put)) == [["s3:PutObject"], ["s3:PutObject"], ["s3:PutObject", "s3:DeleteObject"]]
    sign = next(st for st in put if "/raw/*" in str(st["Resource"]))  # to sign uploads (ADR 0009)
    assert _actions(sign) == ["s3:PutObject"] and "reports" not in str(sign["Resource"])
    advice = next(st for st in put if "/advice/*" in str(st["Resource"]))  # AI + tuning (ADR 0011, 0012)
    assert _actions(advice) == ["s3:PutObject"] and "/config/*" in str(advice["Resource"])
    assert "/raw/" not in str(advice["Resource"]) and "notes" not in str(advice["Resource"])
    notes = next(st for st in put if "s3:DeleteObject" in _actions(st))  # service log: notes/ only
    assert "/notes/*" in str(notes["Resource"])
    assert "/raw/" not in str(notes["Resource"]) and "reports" not in str(notes["Resource"])
    get = [st for st in sts if "s3:GetObject" in _actions(st)]
    assert len(get) == 1 and "/reports/*" in str(get[0]["Resource"]) and "/notes/*" in str(get[0]["Resource"])
    assert "/advice/*" in str(get[0]["Resource"])
    assert "/raw/" not in str(get[0]["Resource"])  # never the raw CSVs
    lst = [st for st in sts if "s3:ListBucket" in _actions(st)]
    assert lst[0]["Condition"] == {"StringLike": {"s3:prefix": ["raw/*", "reports/*", "notes/*", "advice/*",
                                                                "config/*"]}}
    ssm = [st for st in sts if "ssm:GetParameter" in _actions(st)]
    assert len(ssm) == 1
    assert "parameter/drivewise/stats-key" in str(ssm[0]["Resource"])
    assert "parameter/drivewise/upload-key" in str(ssm[0]["Resource"])
    # The model key, for the upload link's AI features (ADR 0011); no other parameter.
    assert "parameter/drivewise/anthropic-api-key" in str(ssm[0]["Resource"])
    assert len(ssm[0]["Resource"]) == 3


def test_stats_url_is_an_output(template):
    assert "StatsFunctionUrl" in template.to_json()["Outputs"]


def test_bucket_cors_allows_only_posts_from_lambda_urls(template):
    template.has_resource_properties("AWS::S3::Bucket", {"CorsConfiguration": {"CorsRules": [
        Match.object_like({"AllowedMethods": ["POST"],
                           "AllowedOrigins": ["https://*.lambda-url.us-west-2.on.aws"]})]}})


def test_report_cannot_read_the_upload_key(template):
    assert "upload-key" not in str(_policy_statements(template, "ReportFn"))

# Defines everything DriveWise runs on in AWS: where uploads land, where trip results are stored, and the Lambda that connects them.
"""DriveWise: S3 raw bucket -> SQS -> ingest Lambda -> DynamoDB; nightly baseline Lambda.

Phase 1: bucket, table, ingest Lambda. Phase 2 (step 3): SQS queue + DLQ in front
of the Lambda so files that keep failing are kept and alarmed on, not lost.
Step 4: a baseline Lambda runs nightly and writes BASE# results (ADR 0005).
Step 5: the baseline announces itself on EventBridge; a report Lambda has
Claude (Bedrock) explain new flags and emails them via SNS (ADR 0006).
Step 6: one CloudWatch dashboard (ADR 0007), built only from free AWS
metrics and log queries, so it adds no custom-metric cost.
Stats page: a Lambda Function URL serving phone-friendly charts of the car's
data, protected by a secret key in SSM (ADR 0008).
See docs/decisions/0001 (S3 + DynamoDB), 0003 (key design), 0004 (queue + DLQ).
Everything here is pay-per-use; nothing bills by the hour while idle.

Optional: `cdk deploy -c alert_email=you@example.com` emails failure alarms and
health reports (confirm each subscription email AWS sends); `-c report_email=...`
sends reports to a different address. Kept out of the repo on purpose.
"""
import hashlib
import shutil
import subprocess
import sys
from pathlib import Path

import jsii
from aws_cdk import (
    AssetHashType,
    BundlingOptions,
    CfnOutput,
    DockerImage,
    Duration,
    ILocalBundling,
    RemovalPolicy,
    Stack,
    aws_cloudwatch as cloudwatch,
    aws_cloudwatch_actions as cw_actions,
    aws_dynamodb as dynamodb,
    aws_events as events,
    aws_events_targets as targets,
    aws_iam as iam,
    aws_lambda as lambda_,
    aws_lambda_event_sources as event_sources,
    aws_logs as logs,
    aws_s3 as s3,
    aws_s3_notifications as s3n,
    aws_sns as sns,
    aws_sns_subscriptions as subs,
    aws_sqs as sqs,
)
from constructs import Construct

REPO_ROOT = Path(__file__).resolve().parents[2]
INGEST_SRC = REPO_ROOT / "lambdas" / "ingest"
BASELINE_SRC = REPO_ROOT / "lambdas" / "baseline"
REPORT_SRC = REPO_ROOT / "lambdas" / "report"
STATS_SRC = REPO_ROOT / "lambdas" / "stats"
# Secret part of the stats page URL. Created by hand (infra/stats_url.sh), like the API key.
STATS_KEY_PARAM = "/drivewise/stats-key"
# View + upload link (ADR 0009). Separate key, so the emailed link can't upload.
UPLOAD_KEY_PARAM = "/drivewise/upload-key"
REPORT_PREFIX = "reports/"
# US cross-region inference profiles (bedrock-runtime). Fallback is used only
# when Opus 5.5 declines a request (ADR 0006).
# Which LLM provider the report Lambda uses: `-c llm_provider=bedrock` to switch.
# Default is the Anthropic API, because Bedrock model access was denied on this
# account (ADR 0006). The key lives in SSM, never in the repo or the template.
ANTHROPIC_MODEL = "claude-opus-5-5"
ANTHROPIC_KEY_PARAM = "/drivewise/anthropic-api-key"
BEDROCK_MODEL = "anthropic.claude-opus-5-5"
BEDROCK_FALLBACK = "anthropic.claude-opus-4-8"
PROFILE_PREFIX = "us."

LAMBDA_PYTHON = "3.13"
RAW_PREFIX = "raw/"
NOTES_PREFIX = "notes/"  # service log notes from the stats page
ADVICE_PREFIX = "advice/"  # AI next steps, tuning reviews and the daily counter (ADR 0011, 0012)
CONFIG_PREFIX = "config/"  # the owner's accepted tuning settings, read nightly by the baseline (ADR 0012)
MAX_RECEIVES = 3  # deliveries before a message goes to the DLQ


@jsii.implements(ILocalBundling)
class _LocalPipBundler:
    """Bundle a Python Lambda without Docker (CloudShell has no Docker).

    Copies the source .py files and pip-installs requirements.txt as
    Linux/arm64 wheels for the Lambda's Python version, so the result matches
    the runtime even when built on Windows or a different Python.
    """

    def __init__(self, src: Path, extra_files=()):
        self.src = src
        self.extra_files = list(extra_files)

    def try_bundle(self, output_dir: str, *_options, **_kw) -> bool:
        # jsii passes the BundlingOptions struct positionally; we don't need it.
        out = Path(output_dir)
        for f in [*self.src.glob("*.py"), *self.extra_files]:
            shutil.copy2(f, out / f.name)
        req = self.src / "requirements.txt"
        if req.exists():
            subprocess.run(
                [sys.executable, "-m", "pip", "install", "--quiet",
                 "-r", str(req), "-t", str(out),
                 "--platform", "manylinux2014_aarch64",
                 "--python-version", LAMBDA_PYTHON,
                 "--implementation", "cp",
                 "--only-binary=:all:"],
                check=True,
            )
        return True


def _python_code(src: Path, extra_files=()) -> lambda_.Code:
    """extra_files: modules shared from another Lambda folder (copied in).
    Their content goes into the asset hash, so editing one redeploys this
    Lambda too (the default hash only looks at src)."""
    # exclude only matters for the default (source) hash; with a custom hash
    # CDK ignores it and warns, and the bundler only copies *.py anyway.
    hash_kw = {"exclude": ["__pycache__", "*.pyc"]}
    if extra_files:
        h = hashlib.sha256()
        for f in sorted([*src.glob("*.py"), src / "requirements.txt", *extra_files]):
            if f.exists():
                h.update(f.name.encode() + f.read_bytes())
        hash_kw = {"asset_hash_type": AssetHashType.CUSTOM, "asset_hash": h.hexdigest()}
    return lambda_.Code.from_asset(
        str(src),
        bundling=BundlingOptions(
            image=DockerImage.from_registry("unused-local-bundling-only"),
            local=_LocalPipBundler(src, extra_files),
        ),
        **hash_kw,
    )


class InfraStack(Stack):

    def __init__(self, scope: Construct, construct_id: str, **kwargs) -> None:
        super().__init__(scope, construct_id, **kwargs)

        # Raw uploads. The source of truth: DynamoDB can be rebuilt from it,
        # so it survives `cdk destroy` (RETAIN).
        raw_bucket = s3.Bucket(
            self, "RawBucket",
            block_public_access=s3.BlockPublicAccess.BLOCK_ALL,
            encryption=s3.BucketEncryption.S3_MANAGED,
            enforce_ssl=True,
            removal_policy=RemovalPolicy.RETAIN,
            lifecycle_rules=[
                s3.LifecycleRule(
                    id="raw-to-infrequent-access",
                    prefix=RAW_PREFIX,
                    transitions=[s3.Transition(
                        storage_class=s3.StorageClass.INFREQUENT_ACCESS,
                        transition_after=Duration.days(30),
                    )],
                ),
                s3.LifecycleRule(
                    id="abort-incomplete-uploads",
                    abort_incomplete_multipart_upload_after=Duration.days(7),
                ),
            ],
        )

        # Single table, ADR 0003. Derived data (replayable from S3), so it is
        # destroyed with the stack and has no point-in-time recovery.
        table = dynamodb.Table(
            self, "Table",
            partition_key=dynamodb.Attribute(name="PK", type=dynamodb.AttributeType.STRING),
            sort_key=dynamodb.Attribute(name="SK", type=dynamodb.AttributeType.STRING),
            billing_mode=dynamodb.BillingMode.PAY_PER_REQUEST,
            removal_policy=RemovalPolicy.DESTROY,
        )
        table.add_global_secondary_index(
            index_name="GSI1",
            partition_key=dynamodb.Attribute(name="GSI1PK", type=dynamodb.AttributeType.STRING),
            sort_key=dynamodb.Attribute(name="GSI1SK", type=dynamodb.AttributeType.STRING),
            projection_type=dynamodb.ProjectionType.ALL,
        )

        # Explicit log group: the Lambda default keeps logs forever.
        ingest_logs = logs.LogGroup(
            self, "IngestLogs",
            retention=logs.RetentionDays.TWO_WEEKS,
            removal_policy=RemovalPolicy.DESTROY,
        )

        ingest_fn = lambda_.Function(
            self, "IngestFn",
            runtime=lambda_.Runtime.PYTHON_3_13,
            architecture=lambda_.Architecture.ARM_64,  # cheaper per GB-second
            handler="handler.handler",
            code=_python_code(INGEST_SRC),
            memory_size=512,
            timeout=Duration.seconds(60),
            environment={"TABLE_NAME": table.table_name},
            log_group=ingest_logs,
        )

        # Least privilege: read only raw/ objects; only the three DynamoDB
        # calls handler.py makes (no Scan, Delete, Query, or table admin).
        raw_bucket.grant_read(ingest_fn, f"{RAW_PREFIX}*")
        table.grant(ingest_fn, "dynamodb:GetItem", "dynamodb:PutItem", "dynamodb:BatchWriteItem")

        # --- Step 3: queue + dead-letter queue between S3 and the Lambda ---
        # A message that fails MAX_RECEIVES times moves to the DLQ and stays
        # there 14 days for inspection and replay (ADR 0004).
        dlq = sqs.Queue(
            self, "IngestDLQ",
            retention_period=Duration.days(14),
            enforce_ssl=True,
        )
        queue = sqs.Queue(
            self, "IngestQueue",
            # AWS guidance: at least 6x the function timeout, so a message
            # isn't redelivered while a slow invocation is still working on it.
            visibility_timeout=Duration.seconds(6 * 60),
            retention_period=Duration.days(4),
            enforce_ssl=True,
            dead_letter_queue=sqs.DeadLetterQueue(queue=dlq, max_receive_count=MAX_RECEIVES),
        )

        raw_bucket.add_event_notification(
            s3.EventType.OBJECT_CREATED,
            s3n.SqsDestination(queue),
            s3.NotificationKeyFilter(prefix=RAW_PREFIX, suffix=".csv"),
        )
        ingest_fn.add_event_source(event_sources.SqsEventSource(
            queue,
            batch_size=5,
            # Handler returns batchItemFailures, so one bad file doesn't make
            # the good files in the same batch retry.
            report_batch_item_failures=True,
        ))

        # Alarm as soon as anything lands in the DLQ.
        dlq_alarm = cloudwatch.Alarm(
            self, "IngestDLQNotEmpty",
            alarm_description="A raw CSV failed ingest 3 times and is in the DLQ",
            metric=dlq.metric_approximate_number_of_messages_visible(
                period=Duration.minutes(5), statistic="Maximum"),
            threshold=1,
            comparison_operator=cloudwatch.ComparisonOperator.GREATER_THAN_OR_EQUAL_TO_THRESHOLD,
            evaluation_periods=1,
            treat_missing_data=cloudwatch.TreatMissingData.NOT_BREACHING,
        )
        # --- Step 4: nightly baseline Lambda (ADR 0005) ---
        baseline_logs = logs.LogGroup(
            self, "BaselineLogs",
            retention=logs.RetentionDays.TWO_WEEKS,
            removal_policy=RemovalPolicy.DESTROY,
        )
        baseline_fn = lambda_.Function(
            self, "BaselineFn",
            runtime=lambda_.Runtime.PYTHON_3_13,
            architecture=lambda_.Architecture.ARM_64,
            handler="handler.handler",
            code=_python_code(BASELINE_SRC),
            memory_size=256,
            timeout=Duration.seconds(120),
            environment={"TABLE_NAME": table.table_name, "RAW_BUCKET": raw_bucket.bucket_name},
            log_group=baseline_logs,
        )
        # Reads trips (Query on the table) and summaries (Query on GSI1),
        # writes BASE# items. No GetItem, Scan or Delete needed.
        table.grant(baseline_fn, "dynamodb:Query", "dynamodb:BatchWriteItem")
        # Only lists the vehicle_id=<id>/ folder names under raw/ (can't read the CSVs),
        # and reads the accepted tuning settings under config/ (ADR 0012).
        baseline_fn.add_to_role_policy(iam.PolicyStatement(
            actions=["s3:ListBucket"],
            resources=[raw_bucket.bucket_arn],
            conditions={"StringLike": {"s3:prefix": [f"{RAW_PREFIX}*", f"{CONFIG_PREFIX}*"]}},
        ))
        baseline_fn.add_to_role_policy(iam.PolicyStatement(
            actions=["s3:GetObject"],
            resources=[raw_bucket.arn_for_objects(f"{CONFIG_PREFIX}*")],
        ))
        # 11:00 UTC = 3-4 am Pacific, after the day's drives are in. EventBridge
        # schedules are free; it retries a failed run twice on its own.
        events.Rule(
            self, "BaselineNightly",
            schedule=events.Schedule.cron(minute="0", hour="11"),
            targets=[targets.LambdaFunction(baseline_fn, retry_attempts=2)],
        )
        baseline_alarm = cloudwatch.Alarm(
            self, "BaselineErrors",
            alarm_description="The nightly baseline Lambda failed",
            metric=baseline_fn.metric_errors(period=Duration.hours(1), statistic="Sum"),
            threshold=1,
            comparison_operator=cloudwatch.ComparisonOperator.GREATER_THAN_OR_EQUAL_TO_THRESHOLD,
            evaluation_periods=1,
            treat_missing_data=cloudwatch.TreatMissingData.NOT_BREACHING,
        )

        # --- Step 5: report Lambda (ADR 0006) ---
        # Health reports get their own topic, separate from "something broke" alarms.
        reports_topic = sns.Topic(self, "ReportsTopic")
        report_logs = logs.LogGroup(
            self, "ReportLogs",
            retention=logs.RetentionDays.TWO_WEEKS,
            removal_policy=RemovalPolicy.DESTROY,
        )
        provider = self.node.try_get_context("llm_provider") or "anthropic"
        if provider not in ("anthropic", "bedrock"):
            raise ValueError(f"llm_provider must be 'anthropic' or 'bedrock', got {provider!r}")
        if provider == "bedrock":
            provider_env = {"MODEL_ID": PROFILE_PREFIX + BEDROCK_MODEL,
                            "FALLBACK_MODEL_ID": PROFILE_PREFIX + BEDROCK_FALLBACK,
                            "BEDROCK_REGION": self.region}
        else:
            provider_env = {"MODEL_ID": ANTHROPIC_MODEL,
                            "ANTHROPIC_KEY_PARAM": ANTHROPIC_KEY_PARAM}
        report_fn = lambda_.Function(
            self, "ReportFn",
            runtime=lambda_.Runtime.PYTHON_3_13,
            architecture=lambda_.Architecture.ARM_64,
            handler="handler.handler",
            code=_python_code(REPORT_SRC),
            memory_size=512,
            timeout=Duration.seconds(300),  # a model call can take a minute; SDK retries twice
            environment={
                "TABLE_NAME": table.table_name,
                "REPORT_BUCKET": raw_bucket.bucket_name,
                "REPORT_TOPIC_ARN": reports_topic.topic_arn,
                "LLM_PROVIDER": provider,
                **provider_env,
            },
            log_group=report_logs,
        )
        # Reads BASE# results (Query), reads/writes its REPORT#state item.
        table.grant(report_fn, "dynamodb:Query", "dynamodb:GetItem", "dynamodb:PutItem")
        raw_bucket.grant_put(report_fn, f"{REPORT_PREFIX}*")  # can write reports/, can't touch raw/
        reports_topic.grant_publish(report_fn)
        # Only the active provider's permission is granted.
        if provider == "bedrock":
            # Invoking a cross-region inference profile needs InvokeModel on the
            # profile itself AND on the underlying foundation model in every
            # region it may route to (hence the "*" region). Only these two models.
            models = [BEDROCK_MODEL, BEDROCK_FALLBACK]
            report_fn.add_to_role_policy(iam.PolicyStatement(
                actions=["bedrock:InvokeModel"],
                resources=[f"arn:aws:bedrock:{self.region}:{self.account}:inference-profile/{PROFILE_PREFIX}{m}"
                           for m in models]
                          + [f"arn:aws:bedrock:*::foundation-model/{m}*" for m in models],
            ))
        else:
            # Read exactly one parameter: the Anthropic API key. It is a
            # SecureString under the AWS-managed aws/ssm KMS key, whose key
            # policy already lets SSM decrypt for authorized callers in this
            # account, so no kms:Decrypt grant is needed. The parameter is
            # created by hand (infra/README.md), so the key never appears in
            # the repo or the CloudFormation template.
            report_fn.add_to_role_policy(iam.PolicyStatement(
                actions=["ssm:GetParameter"],
                resources=[f"arn:aws:ssm:{self.region}:{self.account}:parameter{ANTHROPIC_KEY_PARAM}"],
            ))

        # Baseline -> EventBridge (default bus) -> report.
        baseline_fn.add_to_role_policy(iam.PolicyStatement(
            actions=["events:PutEvents"],
            resources=[f"arn:aws:events:{self.region}:{self.account}:event-bus/default"],
        ))
        events.Rule(
            self, "ReportOnBaseline",
            event_pattern=events.EventPattern(source=["drivewise.baseline"],
                                              detail_type=["BaselineCompleted"]),
            targets=[targets.LambdaFunction(report_fn, retry_attempts=2)],
        )
        report_alarm = cloudwatch.Alarm(
            self, "ReportErrors",
            alarm_description="The report Lambda failed (no report was sent)",
            metric=report_fn.metric_errors(period=Duration.hours(1), statistic="Sum"),
            threshold=1,
            comparison_operator=cloudwatch.ComparisonOperator.GREATER_THAN_OR_EQUAL_TO_THRESHOLD,
            evaluation_periods=1,
            treat_missing_data=cloudwatch.TreatMissingData.NOT_BREACHING,
        )

        alert_email = self.node.try_get_context("alert_email")
        if alert_email:
            topic = sns.Topic(self, "AlertsTopic")
            topic.add_subscription(subs.EmailSubscription(alert_email))
            for alarm in (dlq_alarm, baseline_alarm, report_alarm):
                alarm.add_alarm_action(cw_actions.SnsAction(topic))
        report_email = self.node.try_get_context("report_email") or alert_email
        if report_email:
            reports_topic.add_subscription(subs.EmailSubscription(report_email))

        # --- Stats page (ADR 0008): charts on the phone, one bookmark ---
        stats_logs = logs.LogGroup(
            self, "StatsLogs",
            retention=logs.RetentionDays.TWO_WEEKS,
            removal_policy=RemovalPolicy.DESTROY,
        )
        stats_fn = lambda_.Function(
            self, "StatsFn",
            runtime=lambda_.Runtime.PYTHON_3_13,
            architecture=lambda_.Architecture.ARM_64,
            handler="handler.handler",
            # baseline.py is copied in, so the charts use the exact trip values the rules judge.
            code=_python_code(STATS_SRC, extra_files=[BASELINE_SRC / "baseline.py"]),
            memory_size=512,
            # A page load takes about a second; an "Ask" with a few lookups can take a minute.
            timeout=Duration.seconds(120),
            environment={"TABLE_NAME": table.table_name, "DATA_BUCKET": raw_bucket.bucket_name,
                         "STATS_KEY_PARAM": STATS_KEY_PARAM, "UPLOAD_KEY_PARAM": UPLOAD_KEY_PARAM,
                         **({"MODEL_ID": ANTHROPIC_MODEL, "ANTHROPIC_KEY_PARAM": ANTHROPIC_KEY_PARAM}
                            if provider == "anthropic" else {})},
            log_group=stats_logs,
        )
        # Read-only on data: Query trips/summaries/BASE# (table + GSI1), list
        # vehicle folders, reports and notes, read report and note JSON. It
        # cannot read the raw CSVs.
        table.grant(stats_fn, "dynamodb:Query")
        stats_fn.add_to_role_policy(iam.PolicyStatement(
            actions=["s3:ListBucket"],
            resources=[raw_bucket.bucket_arn],
            conditions={"StringLike": {"s3:prefix": [f"{RAW_PREFIX}*", f"{REPORT_PREFIX}*",
                                                     f"{NOTES_PREFIX}*", f"{ADVICE_PREFIX}*",
                                                     f"{CONFIG_PREFIX}*"]}},
        ))
        stats_fn.add_to_role_policy(iam.PolicyStatement(
            actions=["s3:GetObject"],
            resources=[raw_bucket.arn_for_objects(f"{REPORT_PREFIX}*"),
                       raw_bucket.arn_for_objects(f"{NOTES_PREFIX}*"),
                       raw_bucket.arn_for_objects(f"{ADVICE_PREFIX}*"),
                       raw_bucket.arn_for_objects(f"{CONFIG_PREFIX}*")],
        ))
        # Service log: the only thing the page writes itself. Small JSON notes
        # under notes/, nowhere else (S3 events only fire for raw/*.csv, so a
        # note never triggers ingest).
        stats_fn.add_to_role_policy(iam.PolicyStatement(
            actions=["s3:PutObject", "s3:DeleteObject"],
            resources=[raw_bucket.arn_for_objects(f"{NOTES_PREFIX}*")],
        ))
        # AI on the page (ADR 0011, 0012): stores next steps, tuning reviews and a
        # per-day call counter under advice/, and the settings the owner accepts
        # under config/ (the code only writes values inside baseline.tunable() bounds).
        stats_fn.add_to_role_policy(iam.PolicyStatement(
            actions=["s3:PutObject"],
            resources=[raw_bucket.arn_for_objects(f"{ADVICE_PREFIX}*"),
                       raw_bucket.arn_for_objects(f"{CONFIG_PREFIX}*")],
        ))
        if provider == "anthropic":
            # Monthly tuning review (ADR 0012): 12:00 UTC on the 1st, after that
            # night's baseline. One model call per vehicle; free schedule.
            events.Rule(
                self, "TuningMonthly",
                schedule=events.Schedule.cron(minute="0", hour="12", day="1"),
                targets=[targets.LambdaFunction(
                    stats_fn, event=events.RuleTargetInput.from_object({"tuning_review": True}),
                    retry_attempts=0)],
            )
        stats_fn.add_to_role_policy(iam.PolicyStatement(
            actions=["ssm:GetParameter"],
            resources=[f"arn:aws:ssm:{self.region}:{self.account}:parameter{p}"
                       for p in (STATS_KEY_PARAM, UPLOAD_KEY_PARAM)
                       + ((ANTHROPIC_KEY_PARAM,) if provider == "anthropic" else ())],
        ))
        # Uploads (ADR 0009): the Lambda never writes, but a presigned POST is
        # only as strong as its signer, so the role needs PutObject on raw/.
        # Each signed policy narrows that to raw/vehicle_id=<id>/, a size cap
        # and 15 minutes. It still can't read or delete the CSVs.
        stats_fn.add_to_role_policy(iam.PolicyStatement(
            actions=["s3:PutObject"],
            resources=[raw_bucket.arn_for_objects(f"{RAW_PREFIX}*")],
        ))
        # The phone posts files to S3 from the Function URL's page, so S3 must
        # allow that origin (CORS). The exact URL can't be used here: it
        # depends on the function, which depends on this bucket (a cycle). Any
        # Lambda URL origin in this region is allowed instead. CORS only lets a
        # browser read the response; every upload still needs a valid signature.
        raw_bucket.add_cors_rule(
            allowed_methods=[s3.HttpMethods.POST],
            allowed_origins=[f"https://*.lambda-url.{self.region}.on.aws"],
            allowed_headers=["*"],
            max_age=3600,
        )
        # Public HTTPS endpoint, free (billed as normal Lambda calls). Auth is
        # the key in the URL, checked before any read; see ADR 0008 for why
        # this and not IAM/Cognito.
        stats_url = stats_fn.add_function_url(auth_type=lambda_.FunctionUrlAuthType.NONE)

        # Report emails end with a link to the page, so it's one tap from the inbox.
        report_fn.add_environment("STATS_URL", stats_url.url)
        report_fn.add_environment("STATS_KEY_PARAM", STATS_KEY_PARAM)
        # The Sunday digest mentions the latest tuning review (ADR 0012): read-only, that file only.
        report_fn.add_to_role_policy(iam.PolicyStatement(
            actions=["s3:ListBucket"],
            resources=[raw_bucket.bucket_arn],
            conditions={"StringLike": {"s3:prefix": [f"{ADVICE_PREFIX}vehicle_id=*/tuning/*"]}},
        ))
        report_fn.add_to_role_policy(iam.PolicyStatement(
            actions=["s3:GetObject"],
            resources=[raw_bucket.arn_for_objects(f"{ADVICE_PREFIX}vehicle_id=*/tuning/*")],
        ))
        report_fn.add_to_role_policy(iam.PolicyStatement(
            actions=["ssm:GetParameter"],
            resources=[f"arn:aws:ssm:{self.region}:{self.account}:parameter{STATS_KEY_PARAM}"],
        ))

        # --- Step 6: dashboard (ADR 0007) ---
        # Only metrics AWS publishes anyway + Logs Insights queries over the
        # JSON lines the Lambdas already print. No custom metrics or metric
        # filters (each would cost $0.30/month). Car health lives in the
        # reports; this dashboard is about whether the pipeline works.
        day = Duration.days(1)
        hour = Duration.hours(1)

        def fn_graph(title, fn):
            return cloudwatch.GraphWidget(
                title=title, width=8, height=6,
                left=[fn.metric_invocations(period=hour, statistic="Sum", label="invocations"),
                      fn.metric_errors(period=hour, statistic="Sum", label="errors")],
                right=[fn.metric_duration(period=hour, statistic="Maximum", label="max duration (ms)")],
            )

        dashboard = cloudwatch.Dashboard(
            self, "Dashboard",
            dashboard_name="DriveWise",
            default_interval=Duration.days(7),
        )
        dashboard.add_widgets(
            cloudwatch.TextWidget(
                width=24, height=2,
                markdown=("# DriveWise pipeline\n"
                          "Upload -> S3 -> SQS -> ingest -> DynamoDB; nightly baseline (11:00 UTC) -> "
                          "report (Claude) -> email. Red alarm = something needs a look. "
                          "Design: docs/decisions/0001-0007."),
            ),
        )
        dashboard.add_widgets(
            cloudwatch.AlarmStatusWidget(
                title="Alarms", width=8, height=4,
                alarms=[dlq_alarm, baseline_alarm, report_alarm],
            ),
            cloudwatch.SingleValueWidget(
                title="Ingest queue now", width=16, height=4,
                metrics=[
                    queue.metric_approximate_number_of_messages_visible(
                        period=Duration.minutes(5), statistic="Maximum", label="waiting"),
                    queue.metric_approximate_age_of_oldest_message(
                        period=Duration.minutes(5), statistic="Maximum", label="oldest (s)"),
                    dlq.metric_approximate_number_of_messages_visible(
                        period=Duration.minutes(5), statistic="Maximum", label="in DLQ"),
                ],
            ),
        )
        dashboard.add_widgets(
            fn_graph("Ingest Lambda", ingest_fn),
            fn_graph("Baseline Lambda (nightly)", baseline_fn),
            fn_graph("Report Lambda", report_fn),
        )
        dashboard.add_widgets(
            cloudwatch.LogQueryWidget(
                title="Ingest results (files)", width=8, height=6,
                log_group_names=[ingest_logs.log_group_name],
                view=cloudwatch.LogQueryVisualizationType.TABLE,
                query_lines=[
                    "filter ispresent(status)",
                    "stats count(*) as files by status",
                    "sort files desc",
                ],
            ),
            cloudwatch.LogQueryWidget(
                title="Latest baseline runs", width=8, height=6,
                log_group_names=[baseline_logs.log_group_name],
                view=cloudwatch.LogQueryVisualizationType.TABLE,
                query_lines=[
                    "filter ispresent(vehicle) and ispresent(trips)",
                    "fields @timestamp, vehicle, trips, status.ok as ok, status.flagged as flagged,"
                    " status.insufficient_data as learning",
                    "sort @timestamp desc",
                    "limit 10",
                ],
            ),
            cloudwatch.LogQueryWidget(
                title="Reports (who wrote them)", width=8, height=6,
                log_group_names=[report_logs.log_group_name],
                view=cloudwatch.LogQueryVisualizationType.TABLE,
                query_lines=[
                    "filter ispresent(vehicle) and ispresent(digest)",
                    "fields @timestamp, vehicle, status, level, written_by",
                    "sort @timestamp desc",
                    "limit 10",
                ],
            ),
        )
        dashboard.add_widgets(
            cloudwatch.LogQueryWidget(
                title="Errors and model fallbacks (all Lambdas)", width=16, height=6,
                log_group_names=[ingest_logs.log_group_name, baseline_logs.log_group_name,
                                 report_logs.log_group_name, stats_logs.log_group_name],
                view=cloudwatch.LogQueryVisualizationType.TABLE,
                query_lines=[
                    "filter @message like /\"status\": \"failed\"|claude_error|claude_stop"
                    "|claude_bad_output|ERROR|Task timed out/",
                    "fields @timestamp, @log, @message",
                    "sort @timestamp desc",
                    "limit 20",
                ],
            ),
            cloudwatch.GraphWidget(
                title="DynamoDB capacity used (per day)", width=8, height=6,
                left=[table.metric_consumed_read_capacity_units(period=day, statistic="Sum", label="reads"),
                      table.metric_consumed_write_capacity_units(period=day, statistic="Sum", label="writes")],
            ),
        )

        CfnOutput(self, "RawBucketName", value=raw_bucket.bucket_name)
        CfnOutput(self, "TableName", value=table.table_name)
        CfnOutput(self, "IngestFunctionName", value=ingest_fn.function_name)
        CfnOutput(self, "IngestLogGroupName", value=ingest_logs.log_group_name)
        CfnOutput(self, "IngestQueueUrl", value=queue.queue_url)
        CfnOutput(self, "IngestDLQUrl", value=dlq.queue_url)
        CfnOutput(self, "BaselineFunctionName", value=baseline_fn.function_name)
        CfnOutput(self, "BaselineLogGroupName", value=baseline_logs.log_group_name)
        CfnOutput(self, "ReportFunctionName", value=report_fn.function_name)
        CfnOutput(self, "ReportLogGroupName", value=report_logs.log_group_name)
        CfnOutput(self, "StatsFunctionUrl", value=stats_url.url)  # add ?k=<key>: infra/stats_url.sh
        CfnOutput(self, "DashboardUrl",
                  value=f"https://{self.region}.console.aws.amazon.com/cloudwatch/home"
                        f"?region={self.region}#dashboards/dashboard/{dashboard.dashboard_name}")

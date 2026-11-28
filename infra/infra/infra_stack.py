# Defines everything DriveWise runs on in AWS: where uploads land, where trip results are stored, and the Lambda that connects them.
"""DriveWise: S3 raw bucket -> SQS -> ingest Lambda -> DynamoDB.

Phase 1: bucket, table, ingest Lambda. Phase 2 (step 3): SQS queue + DLQ in front
of the Lambda so files that keep failing are kept and alarmed on, not lost.
See docs/decisions/0001 (S3 + DynamoDB), 0003 (key design), 0004 (queue + DLQ).
Everything here is pay-per-use; nothing bills by the hour while idle.

Optional: `cdk deploy -c alert_email=you@example.com` emails DLQ alarms
(confirm the subscription email AWS sends). Kept out of the repo on purpose.
"""
import shutil
import subprocess
import sys
from pathlib import Path

import jsii
from aws_cdk import (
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

LAMBDA_PYTHON = "3.13"
RAW_PREFIX = "raw/"
MAX_RECEIVES = 3  # deliveries before a message goes to the DLQ


@jsii.implements(ILocalBundling)
class _LocalPipBundler:
    """Bundle a Python Lambda without Docker (CloudShell has no Docker).

    Copies the source .py files and pip-installs requirements.txt as
    Linux/arm64 wheels for the Lambda's Python version, so the result matches
    the runtime even when built on Windows or a different Python.
    """

    def __init__(self, src: Path):
        self.src = src

    def try_bundle(self, output_dir: str, *_options, **_kw) -> bool:
        # jsii passes the BundlingOptions struct positionally; we don't need it.
        out = Path(output_dir)
        for f in self.src.glob("*.py"):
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
            code=lambda_.Code.from_asset(
                str(INGEST_SRC),
                exclude=["__pycache__", "*.pyc"],
                bundling=BundlingOptions(
                    image=DockerImage.from_registry("unused-local-bundling-only"),
                    local=_LocalPipBundler(INGEST_SRC),
                ),
            ),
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
        alert_email = self.node.try_get_context("alert_email")
        if alert_email:
            topic = sns.Topic(self, "AlertsTopic")
            topic.add_subscription(subs.EmailSubscription(alert_email))
            dlq_alarm.add_alarm_action(cw_actions.SnsAction(topic))

        CfnOutput(self, "RawBucketName", value=raw_bucket.bucket_name)
        CfnOutput(self, "TableName", value=table.table_name)
        CfnOutput(self, "IngestFunctionName", value=ingest_fn.function_name)
        CfnOutput(self, "IngestLogGroupName", value=ingest_logs.log_group_name)
        CfnOutput(self, "IngestQueueUrl", value=queue.queue_url)
        CfnOutput(self, "IngestDLQUrl", value=dlq.queue_url)

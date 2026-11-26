#!/usr/bin/env python3
# Starting point for CDK: creates the DriveWise stack in us-west-2 and tags everything so it's easy to find in the AWS console.
import os
import aws_cdk as cdk
from infra.infra_stack import InfraStack

app = cdk.App()
InfraStack(app, "DriveWiseStack",
    env=cdk.Environment(account=os.getenv("CDK_DEFAULT_ACCOUNT"),
                        region="us-west-2"))
cdk.Tags.of(app).add("project", "drivewise")
app.synth()

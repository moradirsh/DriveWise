# 0006: Health reports written by Claude (Anthropic API, Bedrock optional)

Status: accepted (Anthropic API path verified end to end on 2026-12-07; not yet run on a real flag)

## Context
The baseline rules (ADR 0005) produce structured flags such as
`ltft_b1_pct@warm_cruise: shift, +3.9 vs normal`. The owner is not a
mechanic, so the flags need to be turned into a short explanation with
likely causes and a sensible first check. Requirements:
- Rules detect, AI explains. The model must not add, remove or re-rate
  findings.
- No "all ok" email every night, or the emails stop being read.
- A model outage or refusal must never hide a real flag.
- Costs stay near zero, and the report is triggered by the pipeline, not
  run by hand.

## Decision
`lambdas/report/` (`report.py` holds the pure logic, `handler.py` the
Lambda), wired as:

```
BaselineFn (nightly) --PutEvents "BaselineCompleted"--> EventBridge rule --> ReportFn
ReportFn --> Claude Opus 5.5 (Bedrock, bedrock-runtime, US cross-region inference profile)
         --> S3 reports/vehicle_id=<id>/<day>_<alert|digest>.json
         --> SNS ReportsTopic (email)
```

1. **When.** A report goes out when a flag appears that wasn't there on the
   previous run, and every Sunday as a digest. The previous run's flags are
   stored in `REPORT#state`. A flag that persists night after night is
   reported once. If it clears and later comes back, it is reported again.
   The Sunday digest also sums up the week from stored data (trips, km, open
   issues, issues closed that week) and, if no drive has come in for 5 days,
   says so first: uploads are manual, and silence would otherwise look like
   "all normal".
2. **Severity is decided by code, not by the model.** `out_of_range` means
   "get it checked", `shift` or `trend` means "keep an eye on", and
   `unusual_trip` is "info". It goes in the subject line.
3. **What Claude sees.** Only the rule results: each metric's description,
   normal value, threshold, recent values and flags. It never sees raw
   readings or S3 keys. When nothing is flagged, Claude is not called; the
   digest says "all normal" for free. Coolant and charging voltage results
   also carry the outside temperature of the latest trip and the range the
   normal was learned in (baseline.add_outside_context), so the explanation
   can say when the weather may be part of it. The flag still stands.
4. **Constrained output.** The answer must be JSON matching a schema:
   headline, a list of findings (metric, explanation, likely causes, next
   check), and data notes. `validate()` then keeps only findings for
   metrics that were actually flagged, at most one each, and fills in a
   rule-based finding for any flagged metric Claude skipped.
5. **Failure handling.** If Opus 5.5 declines, the SDK's
   `BetaRefusalFallbackMiddleware` retries on Opus 4.8
   (`us.anthropic.claude-opus-4-8`). Bedrock has no server-side
   `fallbacks`. If that also fails (an API error, a refusal,
   output that isn't JSON), the email still goes out with the raw rule
   results, and `written_by: "rules"` is recorded. The Lambda only errors
   (raising `ReportErrors`) if S3, SNS or DynamoDB fail.
6. **Model and endpoint.** Claude Opus 5.5 through the US cross-region
   inference profile `us.anthropic.claude-opus-5-5`, called with
   `AnthropicBedrock(aws_region="us-west-2")` (bedrock-runtime), with
   `effort: medium`. Authentication is the Lambda role (SigV4), so there is
   no API key to store.

   Anthropic recommends the newer `bedrock-mantle` endpoint
   (`AnthropicBedrockMantle`), and that was the first choice. On this
   account it returned 404 for every Claude model, including the openly
   available Opus 4.8. Meanwhile `aws bedrock list-inference-profiles` lists
   `us.` and `global.` profiles for Opus 5.5, so the code uses
   bedrock-runtime. The `us.` profile keeps requests in US regions. The
   `global.` profile would be slightly cheaper, but it can route anywhere.

## Why
- **Bedrock rather than the Anthropic API directly:** IAM roles instead of
  a secret, AWS billing, and everything stays in one account. That fits a
  cloud portfolio project.
- **EventBridge between baseline and report rather than a direct invoke:**
  the baseline doesn't need to know a report exists, and another consumer
  (for example a dashboard updater) can subscribe later without changing
  it. It also gives retries for free.
- **Structured output plus validation:** the schema makes the output
  machine-checkable, so "Claude only explains the given flags" is enforced
  by code, not just requested in the prompt.
- **Opus rather than a smaller model:** reports are rare (new flags plus
  one digest a week), so the quality difference costs cents a month. Each
  report is about 3K tokens in and 1K out.

## Tradeoffs and open questions
- **IAM.** The role gets `bedrock:InvokeModel` on just the two inference
  profiles (Opus 5.5 and Opus 4.8) and their foundation models. The
  foundation-model ARNs use region `*`, because a cross-region profile
  can route to any US region. Nothing else in Bedrock is allowed.
- **Revisit bedrock-mantle** if it becomes available on the account. It is
  the endpoint Anthropic recommends, and only the client class and IAM
  action would change.
- **Not verified on a real flag yet.** The real car has no flags.
  `infra/run_report.sh <id> --claude` forces a Claude call to check access
  end to end.
- **The schema uses `description` fields.** If Bedrock rejects any part of
  the schema, the fallback email still goes out. The logs say why. The
  first live test (`run_report.sh --claude`) went to the fallback with
  "model does not exist" on bedrock-mantle, and that failure is what led
  to the endpoint switch.
- **Duplicate email.** If SNS succeeds but the `REPORT#state` write fails,
  the EventBridge retry sends the email a second time. That's acceptable.
- The emails are plain text. HTML and a read API come later, if at all.

## Update (2026-12-07): Anthropic API as the default provider
AWS support declined to enable Anthropic models on Bedrock for this account,
without giving a reason. The account is about 7 months old, and every Claude
model returned 403 "not available for this account". The report step now
supports two providers, chosen at deploy time:

| | `anthropic` (default) | `bedrock` (`-c llm_provider=bedrock`) |
|---|---|---|
| Client | `anthropic.Anthropic` | `anthropic.AnthropicBedrock` |
| Model | `claude-opus-5-5` | `us.anthropic.claude-opus-5-5` |
| Auth | API key from SSM SecureString `/drivewise/anthropic-api-key` | Lambda IAM role (SigV4) |
| IAM | `ssm:GetParameter` on that one parameter | `bedrock:InvokeModel` on two profiles and models |
| Refusals | retried server-side (`fallbacks: "default"`) | retried client-side (middleware, Opus 4.8) |
| Billing | Anthropic account (prepaid credits) | AWS bill |

- **Only the active provider's permission is granted.** A stack test checks
  both variants.
- **Storing the key.** I create it by hand once
  (`aws ssm put-parameter --type SecureString`, see infra/README.md), so it is
  never in the repo, the CDK code or the CloudFormation template. SSM
  Parameter Store standard parameters are free, unlike Secrets Manager
  ($0.40 per secret per month). Rotation is manual, which is fine for one
  personal key. The Lambda reads it once per cold start.
- **Decryption.** It uses the AWS-managed `aws/ssm` key, whose key policy lets
  SSM decrypt for authorized principals in the account, so no `kms:Decrypt`
  grant is needed.
- **No NAT gateway.** The Lambdas are not in a VPC, so they reach
  api.anthropic.com directly.
- **Tradeoffs.** There is now a secret to manage, the model is billed outside
  AWS, and the trip summaries leave the AWS account to go to Anthropic. They
  are only my own car's sensor statistics, so that is acceptable. The prompt,
  schema, validation and fallback behaviour are identical for both providers.
- **Verified.** `run_report.sh mazda6 --claude` returned
  `written_by: "claude-opus-5-5"`, and the digest email arrived.

## Update (2026-12-20): written for an informed owner
The prompt used to describe the owner as "not a mechanic", so findings
explained basics I already know. It now has two layers: a plain one-sentence
headline for a glance, and technical findings (LTFT, MAF, coil-on-plug, TCC
lock-up, no definitions) with a diagnostic sequence in `next_check`: what to
check, how, and what each result means, cheapest first, marked DIY or shop.
A more technical tone makes confident-sounding inventions more tempting, so
the prompt explicitly forbids made-up service bulletins, part numbers and
"known issues". The no-model fallback now writes readable sentences ("Cylinder
1 misfired on 4 of the last 5 trips (9 misfires).") instead of rule names.

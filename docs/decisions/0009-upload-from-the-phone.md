# 0009: Upload drives from the phone

Status: accepted, deployed and used from my iPhone (2026-12-08)

## Context
Uploading a drive took three steps: get the CSV off the phone, put it into
CloudShell, then run `upload_drives.sh`. That's enough friction to skip it, and
every skipped drive is data the baselines never see. Car Scanner exports a
"vertical" CSV into a folder in the iPhone Files app, named
`YYYY-MM-DD_HH-MM-SS.csv`. Requirements:
- A few taps from the home screen, with several files at once.
- Large files are fine. A two-hour drive is tens of MB, and Lambda requests are
  capped at 6 MB.
- Nothing in ingest changes. It already handles retries, duplicates and bad
  files (ADR 0002, 0004).
- A leaked link must not be able to do more than add CSVs for this car.

## Decision
An **Upload drives** card on the stats page (ADR 0008), shown only when the
page is opened with a separate **upload key**:

```
home-screen bookmark ?u=<upload key> --> StatsFn --> page + signed S3 POST policy
phone (fetch, one POST per file) ---------------------------> S3 raw/vehicle_id=<id>/date=.../<file>.csv
S3 event --> SQS --> IngestFn   (unchanged)
```

1. **Two keys, two links.** `/drivewise/stats-key` (`?k=`) only views, and it's
   the link in the report emails. `/drivewise/upload-key` (`?u=`) views and
   uploads, and it's the home-screen bookmark. It is never emailed, and the
   report Lambda can't read it. Neither key works in place of the other.
   `infra/stats_url.sh` creates both and prints both links.
2. **Files go straight to S3.** With the upload key, the Lambda signs a
   presigned POST policy: keys must start with `raw/vehicle_id=<id>/`, size is
   1 byte to 200 MB, and it expires in 15 minutes. The Lambda never touches the
   file, so Lambda's 6 MB limit doesn't apply.
3. **Same key layout as `upload_drives.sh`.** A small script on the page reads
   the date from each file name and posts to
   `raw/vehicle_id=<id>/date=YYYY-MM-DD/YYYY-MM-DD_HH-MM-SS.csv`. Files with
   other names are skipped before upload and listed as skipped. Ingest sees
   exactly what the CLI script produces.
4. **The one script on the page is pinned by hash.** The page is still static
   HTML and SVG. The upload script is a constant, and the upload page's CSP
   allows only that script (`script-src 'sha256-...'`), plus `connect-src` and
   `form-action` to the bucket's regional endpoint. The view-only page has no
   script at all.
5. **S3 CORS** allows `POST` from `https://*.lambda-url.us-west-2.on.aws`.

## Why
- **Presigned POST rather than uploading through the Lambda:** no size limit, no
  double transfer, and the bucket enforces the scope. A presigned PUT would
  need one URL per file name. A POST policy covers any name under one prefix.
- **Building the key in the browser rather than an `inbox/` prefix plus a
  mover:** no new Lambda, no ingest change, and the same layout as the CLI.
  The tradeoff is that the S3 policy can only enforce the prefix, not the full
  name. See below.
- **A separate upload key:** the view link travels by email, so the link that
  can write data shouldn't. Rotating one doesn't break the other.
- **A wildcard CORS origin:** the exact Function URL can't be referenced on the
  bucket, because the function already depends on the bucket and that would be
  a CloudFormation cycle. CORS doesn't grant access; it only lets the browser
  read S3's response. Every upload still needs the signed policy, which only
  the upload page gets.

## Tradeoffs and open questions
- **The policy enforces the prefix, not the file name.** Someone holding the
  upload key could put a badly named `.csv` under `raw/vehicle_id=<id>/`.
  Ingest rejects it, it ends up in the DLQ, and the alarm emails me. That's
  noisy but harmless, and it's the signal to rotate:
  `./stats_url.sh --rotate-upload`.
- **The stats Lambda now has `s3:PutObject` on `raw/*`.** It needs it because a
  presigned policy only carries its signer's permissions. Each signed policy
  is narrower than the role, and the Lambda itself still never writes.
- **Re-uploads are harmless.** The same file name gets the same key, the same
  content gets the same trip ID, and ingest answers "duplicate" (ADR 0004).
- **The page doesn't confirm ingest.** It confirms S3 accepted each file. The
  trip shows up on the charts about a minute later, and failures go to the DLQ
  alarm as before. An "ingested ✓" check would need polling, so it's not
  worth it yet.
- **iOS shortcut.** A Share-sheet shortcut straight from Car Scanner would
  remove even more taps. Revisit if the page still feels like too much.

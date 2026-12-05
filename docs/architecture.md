# Architecture

This page describes what the module creates and why. Solid lines in the diagram are always created,
dashed lines are optional or conditional on variable values.

![Architecture](assets/architecture.svg)

## Resource inventory

| Resource | File | Count | Purpose |
|----------|------|-------|---------|
| `aws_lambda_function.this` | `lambda.tf` | 1 | The function itself. Source code lives in S3. |
| `aws_lambda_function_event_invoke_config.this` | `lambda.tf` | 1 | Disables async retries by default. |
| `module.lambda_bucket` | `lambda_s3.tf` | 1 | S3 bucket for deployment packages (via `infrahouse/s3-bucket`). |
| `aws_s3_object.lambda_package` | `lambda_s3.tf` | 1 | Uploaded zip. Key includes a content hash so uploads are immutable. |
| `aws_iam_role.lambda` | `lambda_iam.tf` | 1 | Execution role, `name_prefix`-ed: `role_name_prefix` if set, else the function name cut to fit 38 chars. |
| `aws_iam_role_policy.lambda_logging` | `lambda_iam.tf` | 1 | Create log streams in and write events to the function's log group only; deny `logs:CreateLogGroup` on it. |
| `aws_iam_role_policy.lambda_vpc_access` | `lambda_iam.tf` | 0 or 1 | ENI lifecycle in specified subnets only, when `lambda_subnet_ids` is set. |
| `aws_iam_role_policy_attachment.additional` | `lambda_iam.tf` | N | One per ARN in `additional_iam_policy_arns`. |
| `aws_iam_role_policy_attachment.lambda_insights` | `lambda_iam.tf` | 0 or 1 | Attaches `CloudWatchLambdaInsightsExecutionRolePolicy` when memory alarm is enabled. |
| `aws_cloudwatch_log_group.lambda` | `cloudwatch.tf` | 1 | `/aws/lambda/${function_name}` with configurable retention. |
| `time_sleep.log_group_destroy_delay` | `cloudwatch.tf` | 1 | Destroy-time wait between the function and its log group (`log_group_destroy_delay_seconds`). |
| `aws_sns_topic.alarms` | `sns.tf` | 1 | Fan-out point for all alarms. |
| `aws_sns_topic_subscription.alarm_emails` | `sns.tf` | N | One per email in `alarm_emails`. |
| `aws_cloudwatch_metric_alarm.errors_immediate` | `alarms.tf` | 0 or 1 | Fires on any error when `alert_strategy = "immediate"`. |
| `aws_cloudwatch_metric_alarm.errors_threshold` | `alarms.tf` | 0 or 1 | Fires when `errors/invocations * 100 > threshold` (threshold strategy). |
| `aws_cloudwatch_metric_alarm.throttles` | `alarms.tf` | 0 or 1 | Fires on any throttle. |
| `aws_cloudwatch_metric_alarm.duration` | `alarms.tf` | 0 or 1 | Created only when `duration_threshold_percent` is set. |
| `aws_cloudwatch_metric_alarm.memory` | `alarms.tf` | 0 or 1 | Created only when `memory_utilization_threshold_percent` is set (requires Lambda Insights). |

## Packaging pipeline

Lambda source goes through a dedicated build pipeline before being uploaded to S3. Each function gets its
own build directory inside the **caller's** root module (`${path.root}/.build/${function_name}/`), never
inside this module.

### Hashing

`package_hash` (in `locals.tf`) is the MD5 of:

- `source_files_hash` — MD5 of all files matching `source_code_files` (default: `["main.py"]`)
- `filemd5(requirements_file)` — hash of the pinned deps
- `var.architecture` — `x86_64` or `arm64`
- `var.python_version` — `python3.11`, `python3.12`, …
- `var.function_name`
- `module_version` — bumped manually in `locals.tf` during releases

Any change to these triggers a repackage. Critically, the hash does **not** include files in `.build/`,
so wiping `.terraform` and rebuilding doesn't cause a spurious re-upload.

### Build

`scripts/package.sh` runs via `null_resource.lambda_package` and installs `requirements.txt` with these flags:

```bash
python3.12 -m pip install \
  --only-binary=:all: \
  --platform manylinux_2_28_${ARCH} \
  --platform manylinux_2_17_${ARCH} \
  --platform manylinux2014_${ARCH} \
  --implementation cp \
  --python-version 3.12 \
  --target ./.build/${function_name}/ \
  -r requirements.txt
```

pip evaluates environment markers (`typing-extensions; python_version < "3.13"`) against the Python it runs
under; `--python-version` only selects wheels and checks `Requires-Python`. So the script runs pip under the
function's Python: `python3` when that is the right version, otherwise `python3.12` (for `python3.12`) from
`PATH`. When the host has neither, it uses uv, which evaluates markers for the version and platform it is given:

```bash
uv pip install \
  --no-python-downloads --python cpython \
  --only-binary :all: \
  --python-platform ${ARCH}-manylinux_2_28 \
  --python-version 3.12 \
  --target ./.build/${function_name}/ \
  -r requirements.txt
```

`${ARCH}-manylinux_2_28` accepts `manylinux_2_28` and every older floor, the same ladder pip gets. With none of
the three, the build fails rather than ship a package with dependencies missing (issue #43).

The `--only-binary=:all:` flag forces pip to reject source distributions so you can't accidentally
ship a package that only builds on your Mac. The target platform matches the Lambda runtime, not
the host.

The platform tags form a ladder, newest glibc floor first. An explicit `--platform` makes pip match
*only* that tag's compatibility set — it does **not** fall back to lower manylinux floors — so all the
acceptable floors must be listed. pip then picks the first matching wheel per package: packages that
ship `manylinux_2_28` (e.g. `pyarrow>=21`) get it, while packages that ship only `manylinux_2_17` /
`manylinux2014` (e.g. `cffi`) still resolve. Since manylinux is a glibc *floor* and glibc is
backward-compatible, every wheel here runs on the Amazon Linux 2023 runtime (glibc 2.34).

### Upload

The zip is uploaded to `${bucket}/${function_name}/${package_hash}.zip`. The `local-exec` provisioner
on `aws_s3_object.lambda_package` runs `wait_for_s3_object.sh` to poll `s3api head-object` until the
object is visible — this avoids race conditions where Lambda creation races ahead of S3 eventual
consistency.

## Alert flow

```
Lambda metric → CloudWatch alarm → SNS topic → {email subs, external topics}
```

`local.all_alarm_topic_arns` (in `sns.tf`) combines the module-created topic with user-supplied
`alarm_topic_arns`, and **every** alarm action writes to that combined list. So if you pass in a
PagerDuty topic ARN, all four alarms will fan out to both the email subs and PagerDuty.

Whether an error alarm can fire depends on how often the function runs and how long each run takes. `errors_immediate`
sizes its window from `timeout`; `errors_threshold` needs `error_rate_period` sized to the invocation pattern. See
[Monitoring](monitoring.md) for how the alarms are evaluated.

## Log group lifecycle

The module owns `/aws/lambda/${function_name}`: Terraform creates it with the configured retention and KMS key before
the function, so Lambda never has to create it. The execution role's inline policy accordingly allows only
`logs:CreateLogStream` and `logs:PutLogEvents` on that group, and explicitly denies `logs:CreateLogGroup` on it (both
the group's ARN and `ARN:*`). An explicit deny wins over any Allow, so it also overrides other policies on the role:
`CloudWatchLambdaInsightsExecutionRolePolicy`, attached when `memory_utilization_threshold_percent` is set, allows
`logs:CreateLogGroup` on `*`, and so does `AWSLambdaBasicExecutionRole` if you pass it in
`additional_iam_policy_arns`. Lambda Insights' own group, `/aws/lambda-insights`, isn't affected.

Creation order, from the dependencies:

```
aws_cloudwatch_log_group.lambda ────┐
aws_iam_role_policy.lambda_logging ─┴→ time_sleep.log_group_destroy_delay → aws_lambda_function.this
```

Destroy runs the other way: the function, then the wait, then the log group and the logging policy. The wait is
`log_group_destroy_delay_seconds` (default 10). During it the group still exists and the role may still write to it.
Only `destroy_duration` is set on the `time_sleep`, so apply never waits.

Why both ([#26](https://github.com/infrahouse/terraform-aws-lambda-monitored/issues/26)): Lambda can write a
function's last log lines a few seconds after `DeleteFunction` returns. Before this, Terraform deleted the group about
a second after the function. A late write then found no group, and with `logs:CreateLogGroup` on the role it created
one: no retention, unknown to Terraform, and the next apply failed with `ResourceAlreadyExistsException`. With the
deny such a write fails instead; the wait lets it land in the module's group while it still exists.

Notes:

- `time_sleep` comes from the `hashicorp/time` provider (`~> 0.9`). The provider reads the duration from state, so the
  wait also happens when the module block is removed from the configuration. A destroy-time `local-exec` would not
  run then.
- Changing `log_group_destroy_delay_seconds` updates the `time_sleep` in place, without waiting.
- Changing `function_name` replaces the function and the log group but not the `time_sleep`, so that replacement
  doesn't wait.

## IAM role naming

The execution role is created with `name_prefix`, so its length is bounded:

- AWS limits IAM role names to 64 characters
- `name_prefix` appends a 26-character unique suffix
- So the prefix must fit in `64 - 26 = 38` characters

Where the prefix comes from depends on `role_name_prefix`:

- **Unset (`null`, the default).** The module derives it from the function name:
  `name_prefix = "${substr(var.function_name, 0, min(length(var.function_name), 37))}-"`, i.e. the first 37
  characters and a trailing `-`. This expression is unchanged from before `role_name_prefix` existed, so upgrading
  doesn't replace existing roles. Function names longer than 37 characters still work — the role is created under
  a truncated prefix — but **the full function name is preserved in tags**.
- **Set.** The value is used verbatim as `name_prefix`; the module adds no separator. Validation accepts 1–38
  characters from the IAM role name set (`[\w+=,.@-]`) and fails at plan otherwise. Use it when something has to
  match the role by name pattern, for example an `ArnLike` condition on `aws:PrincipalArn` in a resource-based
  policy.

`name_prefix` can't change in place, so setting, changing or removing `role_name_prefix` replaces the role.
Downstream callers should always use the `lambda_role_arn` / `lambda_role_name` outputs rather than trying to
reconstruct the role name from `function_name` or `role_name_prefix`.

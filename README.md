# terraform-aws-lambda-monitored

[![Need Help?](https://img.shields.io/badge/Need%20Help%3F-Contact%20Us-0066CC)](https://infrahouse.com/contact)
[![Docs](https://img.shields.io/badge/docs-github.io-blue)](https://infrahouse.github.io/terraform-aws-lambda-monitored/)
[![Registry](https://img.shields.io/badge/Terraform-Registry-purple?logo=terraform)](https://registry.terraform.io/modules/infrahouse/lambda-monitored/aws/latest)
[![Release](https://img.shields.io/github/release/infrahouse/terraform-aws-lambda-monitored.svg)](https://github.com/infrahouse/terraform-aws-lambda-monitored/releases/latest)
[![AWS Lambda](https://img.shields.io/badge/AWS-Lambda-orange?logo=awslambda)](https://aws.amazon.com/lambda/)
[![Security](https://img.shields.io/github/actions/workflow/status/infrahouse/terraform-aws-lambda-monitored/vuln-scanner-pr.yml?label=Security)](https://github.com/infrahouse/terraform-aws-lambda-monitored/actions/workflows/vuln-scanner-pr.yml)
[![License](https://img.shields.io/badge/License-Apache_2.0-blue.svg)](LICENSE)

AWS Lambda function module with built-in monitoring and alerting capabilities.

This module creates a Lambda function with CloudWatch Logs, configurable error monitoring, and SNS-based alerting.
Designed to meet ISO27001 compliance requirements for error rate monitoring.

![Architecture](docs/assets/architecture.svg)

## Why This Module?

Most Lambda Terraform modules ship a function and stop there, leaving you to bolt on logging, alarms, and an
incident channel yourself. This module treats Lambda as a **production workload from day one** and wires up
the full monitoring stack so you can pass a compliance audit without follow-up work:

- **Monitoring is not optional.** Every function comes with CloudWatch Logs (encrypted, with retention), plus
  alarms for errors, throttles, and execution duration — the baseline Vanta and ISO27001 auditors look for.
- **Two alert strategies, one flag.** Pick `immediate` (fire on any error) for low-traffic or critical paths,
  or `threshold` (error-rate metric math) for high-volume functions that expect occasional failures.
- **Alerts go somewhere useful.** SNS topic with email subscriptions is created for you; you can also fan out
  to existing PagerDuty or Slack topics via `alarm_topic_arns`.
- **Reproducible packaging.** Dependencies are installed against a manylinux platform ladder
  (`manylinux_2_28` → `manylinux_2_17`/`manylinux2014`, newest glibc floor first), so pip picks the best
  Lambda-compatible wheel per package and your local machine's architecture and Python version don't leak
  into the deployment artifact.
- **Smart change detection.** The packager hashes your source files plus `requirements.txt` — not the entire
  `.build/` directory — so re-creating `.terraform` doesn't trigger spurious re-uploads.
- **Tight IAM by default.** Execution role uses `name_prefix`, logging policy is scoped to the function's log
  group and denies re-creating it, and VPC access (when enabled) grants ENI permissions only to the subnets you
  specified.
- **Real integration tests.** The test suite applies and destroys real AWS infrastructure across the full
  matrix of supported AWS providers, architectures, and Python versions — no mocks.

If all you need is "give me a Lambda resource" this module is overkill. If you need a Lambda you can hand to
a compliance auditor, this is the shortest path.

## Features

- Multi-architecture support (x86_64, arm64) with automatic platform-specific dependency packaging
- Multi-Python version support (3.9, 3.10, 3.11, 3.12, 3.13)
- Intelligent dependency packaging with manylinux wheels for target architecture
- CloudWatch Logs with configurable retention and encryption
- Flexible IAM permissions (attach custom policies)
- S3-based deployment with secure bucket management
- Error monitoring and alerting with SNS email notifications
- Configurable alert strategies (immediate or threshold-based)
- Throttle monitoring and alerts
- Optional memory utilization alarm backed by Lambda Insights (opt-in)
- Automatic change detection (re-packages only when code or dependencies change)

## Documentation

Full documentation is published to GitHub Pages:
<https://infrahouse.github.io/terraform-aws-lambda-monitored/>

- [Getting Started](https://infrahouse.github.io/terraform-aws-lambda-monitored/getting-started/) — prerequisites and first deployment
- [Architecture](https://infrahouse.github.io/terraform-aws-lambda-monitored/architecture/) — how the module is put together
- [Configuration](https://infrahouse.github.io/terraform-aws-lambda-monitored/configuration/) — every variable explained
- [Monitoring](https://infrahouse.github.io/terraform-aws-lambda-monitored/monitoring/) — how the alarms evaluate, and settings for scheduled or long-running functions
- [Examples](https://infrahouse.github.io/terraform-aws-lambda-monitored/examples/) — common usage patterns
- [Troubleshooting](https://infrahouse.github.io/terraform-aws-lambda-monitored/troubleshooting/) — common issues and fixes

## Prerequisites

The module packages and uploads the function with scripts that run on the host that runs `terraform apply`
(a laptop, a CI runner). That host needs:

- **bash** and **zip**, to build the package.
- **The AWS CLI** and **jq**, to wait until the uploaded package is visible in S3.
  - Ubuntu/Debian: `sudo apt-get install zip jq awscli`
  - macOS: `brew install jq awscli`
  - Amazon Linux: `sudo yum install zip jq awscli`
- **When the function has a `requirements.txt`**, CPython of the function's version with pip: CPython 3.12 for
  `python3.12`. The packaging script runs pip under `python3` when that is it, else under `python3.12` (the version
  of `python_version`) on `PATH`. It has to be a standard CPython, the build the Lambda runtime runs: PyPy and
  free-threaded builds (`python3.13t`) don't count. Ways to get one:
  - `uv python install 3.12`, with [uv](https://docs.astral.sh/uv/) 0.8 or newer: it puts `python3.12` in
    `~/.local/bin`.
  - `actions/setup-python` with `python-version: "3.12"`, on GitHub Actions.
  - `brew install python@3.12`.

  pip decides which dependencies to install by evaluating environment markers, such as
  `typing-extensions; python_version < "3.13"` or `implementation_name == "cpython"`, against the Python it runs
  under, so it has to run under the Python the function runs on. Packaged by pip on Python 3.13, a `python3.12`
  function would miss `typing-extensions` and fail at import
  ([#43](https://github.com/infrahouse/terraform-aws-lambda-monitored/issues/43)).

  A function without `requirements.txt` needs no Python.

When a tool is missing, `terraform apply` fails in the provisioner that needs it, before the function is updated.
When the host has no CPython of `python_version` with pip, the packaging step fails with a message that lists the
`python3` and `python3.12` it found and what to install. It doesn't build a package with dependencies missing.

## Usage

```hcl
module "lambda" {
  source  = "registry.infrahouse.com/infrahouse/lambda-monitored/aws"
  version = "2.2.2"

  function_name     = "my-lambda-function"
  lambda_source_dir = "${path.module}/lambda"

  # Optional: Python version and architecture
  python_version = "python3.12"
  architecture   = "arm64"

  # Optional: Lambda configuration
  timeout     = 60
  memory_size = 256
  description = "My Lambda function"

  # Optional: Environment variables
  environment_variables = {
    ENV = "production"
  }

  # Optional: Additional IAM permissions
  additional_iam_policy_arns = [
    aws_iam_policy.lambda_custom_permissions.arn
  ]

  # Required: Email addresses for alarm notifications
  alarm_emails = ["team@example.com", "oncall@example.com"]

  # Optional: Alert strategy
  alert_strategy = "immediate"  # or "threshold"

  # Optional: For threshold strategy
  error_rate_threshold           = 5.0  # 5% error rate
  error_rate_period              = 60   # raise to span the gap between runs of a scheduled function
  error_rate_evaluation_periods  = 2
  error_rate_datapoints_to_alarm = 2

  # Optional: Memory utilization alarm (enables Lambda Insights when set).
  # Leave unset (null) to skip Lambda Insights and avoid the extra cost.
  memory_utilization_threshold_percent = 80

  # Optional: CloudWatch Logs retention
  cloudwatch_log_retention_days = 365

  tags = {
    Environment = "production"
    Project     = "my-project"
  }
}

# Example: Custom IAM policy
resource "aws_iam_policy" "lambda_custom_permissions" {
  name = "my-lambda-permissions"

  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Effect = "Allow"
        Action = [
          "s3:GetObject",
          "s3:PutObject"
        ]
        Resource = "arn:aws:s3:::my-bucket/*"
      }
    ]
  })
}
```

## Dependencies and Packaging

The module uses an intelligent packaging system that automatically handles Python dependencies:

**With Dependencies:**
```hcl
module "lambda" {
  source  = "registry.infrahouse.com/infrahouse/lambda-monitored/aws"
  version = "2.2.2"

  function_name      = "my-function"
  lambda_source_dir  = "${path.module}/lambda"
  requirements_file  = "${path.module}/lambda/requirements.txt"  # Optional
  architecture       = "arm64"  # Dependencies installed for ARM64
  python_version     = "python3.12"
  alarm_emails       = ["team@example.com"]
}
```

**How it works:**
1. The module installs platform-specific manylinux wheels, trying the ladder `manylinux_2_28_${ARCH}` →
   `manylinux_2_17_${ARCH}` → `manylinux2014_${ARCH}` (newest glibc floor first) and letting pip pick the best
   match per package — so packages that only ship the older `manylinux_2_17`/`manylinux2014` wheels still resolve
2. Dependencies are installed with `--only-binary=:all:` to ensure AWS Lambda compatibility
3. Only re-packages when source code, dependencies, architecture, or Python version changes
4. Automatically cleans up Python cache files (`__pycache__`, `.pyc`)

**Tracking Source Code Changes:**

The module tracks changes to your source code to determine when to rebuild. By default, it only tracks `main.py` to avoid hashing installed dependencies. You can customize this with the `source_code_files` variable:

```hcl
# Default - tracks only main.py
module "lambda" {
  source            = "registry.infrahouse.com/infrahouse/lambda-monitored/aws"
  lambda_source_dir = "${path.module}/lambda"
  # source_code_files defaults to ["main.py"]
  ...
}

# Track multiple specific files
module "lambda" {
  source            = "registry.infrahouse.com/infrahouse/lambda-monitored/aws"
  lambda_source_dir = "${path.module}/lambda"
  source_code_files = ["main.py", "utils.py", "config.py"]
  ...
}

# Track all root-level .py files (useful if you have multiple source files)
module "lambda" {
  source            = "registry.infrahouse.com/infrahouse/lambda-monitored/aws"
  lambda_source_dir = "${path.module}/lambda"
  source_code_files = ["*.py"]
  ...
}
```

**Important:** Dependencies are tracked separately via `requirements_file` hash. Only list your actual source code files in `source_code_files`, not installed packages. This prevents unnecessary rebuilds when `.terraform` is recreated.

**Requirements:**
- Python 3 must be installed locally (used by packaging script)
- The `pip` module must be available
- For cross-architecture builds, ensure pip can download the correct platform wheels

## VPC Configuration

Lambda functions can be attached to a VPC to access resources in private subnets (databases, internal APIs, etc.).

**With VPC Configuration:**
```hcl
module "lambda" {
  source  = "registry.infrahouse.com/infrahouse/lambda-monitored/aws"
  version = "2.2.2"

  function_name     = "my-vpc-function"
  lambda_source_dir = "${path.module}/lambda"
  alarm_emails      = ["team@example.com"]

  # VPC configuration
  lambda_subnet_ids         = ["subnet-abc123", "subnet-def456"]
  lambda_security_group_ids = [aws_security_group.lambda.id]
}
```

**Important VPC Considerations:**

1. **NAT Gateway Required**: Subnets must have a NAT gateway or NAT instance for internet access (AWS API calls, external dependencies, etc.)

2. **Security Groups**: Configure security group rules to allow:
   - Outbound traffic to required services (databases, APIs, etc.)
   - Inbound traffic if Lambda needs to receive requests from within VPC

3. **IAM Permissions**: The module automatically adds required EC2 network interface permissions:
   - `ec2:CreateNetworkInterface`
   - `ec2:DescribeNetworkInterfaces`
   - `ec2:DeleteNetworkInterface`
   - `ec2:AssignPrivateIpAddresses`
   - `ec2:UnassignPrivateIpAddresses`

4. **Cold Start**: VPC-attached Lambda functions have longer cold start times (~1-3 seconds additional) due to ENI creation

5. **ENI Limits**: Each Lambda function in a VPC creates elastic network interfaces (ENIs). Monitor your ENI limits in the AWS account

**When to Use VPC:**
- ✅ Access RDS databases in private subnets
- ✅ Connect to internal APIs or services
- ✅ Use AWS PrivateLink endpoints
- ✅ Access resources that require private IP addresses

**When NOT to Use VPC:**
- ❌ Public API calls only (no VPC needed, better performance)
- ❌ Pure compute functions with no external connections
- ❌ Functions requiring minimal cold start latency

## Memory Monitoring (Optional)

Memory utilization alerting is **opt-in**. It is disabled by default because it requires enabling
[AWS Lambda Insights](https://docs.aws.amazon.com/AmazonCloudWatch/latest/monitoring/Lambda-Insights.html),
which ships an extension layer with the function and publishes CloudWatch metrics at an additional cost.

**Enable it by setting `memory_utilization_threshold_percent`:**

```hcl
module "lambda" {
  source  = "registry.infrahouse.com/infrahouse/lambda-monitored/aws"
  version = "2.2.2"

  function_name     = "my-lambda-function"
  lambda_source_dir = "${path.module}/lambda"
  alarm_emails      = ["team@example.com"]

  # Alarm when memory usage exceeds 80% of memory_size for a single invocation.
  memory_utilization_threshold_percent = 80
}
```

**What happens when it's enabled:**

1. The module attaches the AWS-managed Lambda Insights extension layer to the function. The layer
   ARN is region- and architecture-specific; the module picks the correct one automatically from
   `var.architecture`. Override with `lambda_insights_layer_arn` if you need to pin a different
   version.
2. The `CloudWatchLambdaInsightsExecutionRolePolicy` managed policy is attached to the Lambda
   execution role so the extension can publish metrics.
3. A CloudWatch alarm (`<function_name>-memory`) is created on the
   `LambdaInsights / memory_utilization` metric (`Maximum` statistic, 1-minute period). Alarms fan
   out to the same SNS topics as the other alarms in this module.

**What happens when it's disabled (default):**

- No Lambda Insights layer is attached.
- No managed policy is attached.
- No memory alarm is created.
- No additional CloudWatch/Insights charges from this module.

**Threshold semantics:** `memory_utilization_threshold_percent` is a percentage of the function's
allocated `memory_size`. For example, setting it to `80` on a function with `memory_size = 256`
triggers the alarm when any invocation uses more than ~205 MB.

## Notes

### IAM Role Naming

The execution role is created with `name_prefix`: Terraform appends a 26-character unique suffix, and AWS limits
role names to 64 characters, so the prefix can be at most 38 characters.

- **`role_name_prefix` unset (default):** the prefix is `function_name` plus `-`. If your `function_name` exceeds
  37 characters, it is truncated to its first 37 to fit the limit. The full function name is always preserved in the
  IAM role's `function_name` tag for identification purposes.
- **`role_name_prefix` set:** the value is used verbatim as the prefix. The module adds nothing to it, so end it with
  a separator such as `-` if you want one. It must be 1–38 characters from the IAM role name set: letters, digits
  and `+=,.@_-`. Use it when a policy selects principals by role name pattern, for example `ArnLike` on
  `aws:PrincipalArn`:

  ```hcl
  module "scaler" {
    source  = "registry.infrahouse.com/infrahouse/lambda-monitored/aws"
    version = "2.2.2"

    function_name    = "scaler"
    role_name_prefix = "actions-runner-lambda-pool1-scaler-"
    # ...
  }
  # A resource policy can then match arn:aws:iam::<account>:role/actions-runner-lambda-*
  ```

Setting, changing or removing `role_name_prefix` on an existing deployment replaces the execution role, because IAM
role names can't be changed in place.

**Best Practice:** Reference the IAM role using the module outputs (`lambda_role_arn` or `lambda_role_name`) rather than constructing the role name manually.

### Log Group on Destroy

The module creates the log group `/aws/lambda/<function_name>` itself, before the function. The execution role may
create log streams in that group and write events to it, and its logging policy explicitly denies
`logs:CreateLogGroup` on the group. An explicit deny wins over any Allow elsewhere on the role, such as the one on `*`
in `CloudWatchLambdaInsightsExecutionRolePolicy` (attached when the memory alarm is on) or in
`AWSLambdaBasicExecutionRole` passed through `additional_iam_policy_arns`. On `terraform destroy`, Terraform deletes
the function, waits `log_group_destroy_delay_seconds` (10 by default), then deletes the log group and the role's
logging policy.

Both guard against the same race ([#26](https://github.com/infrahouse/terraform-aws-lambda-monitored/issues/26)):
Lambda can write a function's last log lines a few seconds after the function is deleted. If the group is already
gone and the role may create it, the group comes back outside Terraform with no retention, and the next
`terraform apply` fails with `ResourceAlreadyExistsException`.

The wait is a `time_sleep` resource, so the module also needs the `hashicorp/time` provider; `terraform init`
installs it. Apply never waits, and the wait still happens when you remove the module block instead of running
`terraform destroy`. Set `log_group_destroy_delay_seconds = 0` to turn it off.

The deny covers only this group's name. A policy in `additional_iam_policy_arns` that allows `logs:CreateLogGroup`
still works for other log groups.

Upgrading an existing deployment updates the inline logging policy in place and adds
`time_sleep.log_group_destroy_delay`. Nothing is replaced.

### Email Subscription Confirmation

When you specify `alarm_emails`, AWS will send a confirmation email to each address.
Recipients **must click the confirmation link** to receive alerts. The Terraform apply
will complete successfully, but **notifications won't be sent until subscriptions are confirmed**.

**Important:** If you destroy and recreate the module, new confirmation emails will be sent
even to previously confirmed addresses.

### S3 Bucket Security

The module uses the InfraHouse S3 bucket module which automatically configures:
- Server-side encryption
- Versioning
- Public access blocking
- Secure bucket policies

## Development and Testing

This module includes a comprehensive test suite using pytest. The Makefile provides convenient targets for running tests.

### Running Tests

The module provides several test targets:

```bash
# Run all tests: the Terraform floor test first (needs no AWS), then the integration tests, as CI does
make test

# Run specific test suites
make test-simple          # Test simple Lambda deployment
make test-deps            # Test Lambda with dependencies
make test-monitoring      # Test error monitoring (keeps resources)
make test-sns             # Test SNS integration
make test-target-python   # Test packaging for the function's Python under another python3 (issue #43)

# Run architecture-specific tests
make test-x86             # Test x86_64 architecture only
make test-arm             # Test arm64 architecture only

# Validate the module with the oldest Terraform that required_version allows (needs no AWS)
make test-terraform-floor
```

Every test target fails when pytest fails: the output is still tee'd to `pytest-<timestamp>-output.log`, and the
target exits with pytest's status, not tee's. `make test` stops at the first suite that fails and skips the rest.

The tests that deploy the module put CPython 3.12 and 3.13 with pip first on `PATH`, as the build host needs (see
[Prerequisites](#prerequisites)). They make them with [uv](https://docs.astral.sh/uv/), which `make bootstrap`
installs and which downloads CPython when the host doesn't have it.

### Filtering Tests

You can filter tests using the `TEST_SELECTOR` variable:

```bash
# Run specific test
make test-simple TEST_SELECTOR="test_lambda_deployment"

# Run tests for specific provider version
make test-simple TEST_SELECTOR="provider-6.x"

# Run tests for specific Python version
make test-deps TEST_SELECTOR="py3.13"

# Combine filters (AND logic)
make test-simple TEST_SELECTOR="provider-6.x and py3.12"
```

A selector that matches none of a suite's tests fails that suite: pytest exits with 5, "no tests collected", and the
target fails with it. `make test` passes the same `TEST_SELECTOR` to every suite, so it fails at the first suite the
selector matches nothing in. Run a narrow selection through the suite's own target, e.g.
`make test-simple TEST_SELECTOR="test_lambda_deployment"`, not `make test TEST_SELECTOR="test_lambda_deployment"`.

### Customizing Test Configuration

Override test configuration variables:

```bash
# Use different AWS region
make test-simple TEST_REGION="us-east-1"

# Use different IAM role
make test-simple TEST_ROLE="arn:aws:iam::123456789:role/my-test-role"

# Keep resources after test (for inspection/debugging)
make test-simple KEEP_AFTER=1

# Don't keep resources (destroy after test)
make test-monitoring KEEP_AFTER=

# Combine multiple overrides
make test-simple \
  TEST_SELECTOR="test_lambda_deployment" \
  TEST_REGION="eu-west-1" \
  TEST_ROLE="arn:aws:iam::123456789:role/my-role" \
  KEEP_AFTER=1
```

### Default Test Configuration

The following defaults are used when variables are not specified:

- `TEST_REGION`: `us-west-2`
- `TEST_ROLE`: `arn:aws:iam::303467602807:role/lambda-monitored-tester`
- `TEST_SELECTOR`: `test_` (runs all tests)
- `KEEP_AFTER`: empty (destroys resources after test)

**Note:** The `test-monitoring` target keeps resources by default for alarm observation.

### Other Make Targets

```bash
make bootstrap            # Install development dependencies
make lint                 # Check code style
make format              # Format Terraform and Python files
make clean               # Clean temporary files and test data
```

## Examples

Working examples live under [`examples/`](examples):

- [`examples/immediate-alerts`](examples/immediate-alerts) — fire an SNS alarm on the first error
- [`examples/threshold-alerts`](examples/threshold-alerts) — rate-based error alarm for high-traffic functions
- [`examples/custom-permissions`](examples/custom-permissions) — attach custom IAM policies for S3/DynamoDB access

## Contributing

Contributions are welcome. Please read [CONTRIBUTING.md](CONTRIBUTING.md) for the workflow and
[SECURITY.md](SECURITY.md) for how to report vulnerabilities.

## License

Apache 2.0 — see [LICENSE](LICENSE).

---

<!-- BEGIN_TF_DOCS -->

## Requirements

| Name | Version |
|------|---------|
| <a name="requirement_terraform"></a> [terraform](#requirement\_terraform) | >= 1.9, < 2.0 |
| <a name="requirement_aws"></a> [aws](#requirement\_aws) | >= 5.31, < 7.0 |
| <a name="requirement_null"></a> [null](#requirement\_null) | ~> 3.0 |
| <a name="requirement_time"></a> [time](#requirement\_time) | ~> 0.9 |

## Providers

| Name | Version |
|------|---------|
| <a name="provider_aws"></a> [aws](#provider\_aws) | >= 5.31, < 7.0 |
| <a name="provider_null"></a> [null](#provider\_null) | ~> 3.0 |
| <a name="provider_time"></a> [time](#provider\_time) | ~> 0.9 |

## Modules

| Name | Source | Version |
|------|--------|---------|
| <a name="module_lambda_bucket"></a> [lambda\_bucket](#module\_lambda\_bucket) | registry.infrahouse.com/infrahouse/s3-bucket/aws | 0.6.0 |

## Resources

| Name | Type |
|------|------|
| [aws_cloudwatch_log_group.lambda](https://registry.terraform.io/providers/hashicorp/aws/latest/docs/resources/cloudwatch_log_group) | resource |
| [aws_cloudwatch_metric_alarm.duration](https://registry.terraform.io/providers/hashicorp/aws/latest/docs/resources/cloudwatch_metric_alarm) | resource |
| [aws_cloudwatch_metric_alarm.errors_immediate](https://registry.terraform.io/providers/hashicorp/aws/latest/docs/resources/cloudwatch_metric_alarm) | resource |
| [aws_cloudwatch_metric_alarm.errors_threshold](https://registry.terraform.io/providers/hashicorp/aws/latest/docs/resources/cloudwatch_metric_alarm) | resource |
| [aws_cloudwatch_metric_alarm.memory](https://registry.terraform.io/providers/hashicorp/aws/latest/docs/resources/cloudwatch_metric_alarm) | resource |
| [aws_cloudwatch_metric_alarm.throttles](https://registry.terraform.io/providers/hashicorp/aws/latest/docs/resources/cloudwatch_metric_alarm) | resource |
| [aws_iam_role.lambda](https://registry.terraform.io/providers/hashicorp/aws/latest/docs/resources/iam_role) | resource |
| [aws_iam_role_policy.lambda_logging](https://registry.terraform.io/providers/hashicorp/aws/latest/docs/resources/iam_role_policy) | resource |
| [aws_iam_role_policy.lambda_vpc_access](https://registry.terraform.io/providers/hashicorp/aws/latest/docs/resources/iam_role_policy) | resource |
| [aws_iam_role_policy_attachment.additional](https://registry.terraform.io/providers/hashicorp/aws/latest/docs/resources/iam_role_policy_attachment) | resource |
| [aws_iam_role_policy_attachment.lambda_insights](https://registry.terraform.io/providers/hashicorp/aws/latest/docs/resources/iam_role_policy_attachment) | resource |
| [aws_lambda_function.this](https://registry.terraform.io/providers/hashicorp/aws/latest/docs/resources/lambda_function) | resource |
| [aws_lambda_function_event_invoke_config.this](https://registry.terraform.io/providers/hashicorp/aws/latest/docs/resources/lambda_function_event_invoke_config) | resource |
| [aws_s3_object.lambda_package](https://registry.terraform.io/providers/hashicorp/aws/latest/docs/resources/s3_object) | resource |
| [aws_sns_topic.alarms](https://registry.terraform.io/providers/hashicorp/aws/latest/docs/resources/sns_topic) | resource |
| [aws_sns_topic_subscription.alarm_emails](https://registry.terraform.io/providers/hashicorp/aws/latest/docs/resources/sns_topic_subscription) | resource |
| [null_resource.lambda_package](https://registry.terraform.io/providers/hashicorp/null/latest/docs/resources/resource) | resource |
| [time_sleep.log_group_destroy_delay](https://registry.terraform.io/providers/hashicorp/time/latest/docs/resources/sleep) | resource |
| [aws_caller_identity.current](https://registry.terraform.io/providers/hashicorp/aws/latest/docs/data-sources/caller_identity) | data source |
| [aws_iam_policy_document.lambda_assume_role](https://registry.terraform.io/providers/hashicorp/aws/latest/docs/data-sources/iam_policy_document) | data source |
| [aws_iam_policy_document.lambda_logging](https://registry.terraform.io/providers/hashicorp/aws/latest/docs/data-sources/iam_policy_document) | data source |
| [aws_iam_policy_document.lambda_vpc_access](https://registry.terraform.io/providers/hashicorp/aws/latest/docs/data-sources/iam_policy_document) | data source |
| [aws_region.current](https://registry.terraform.io/providers/hashicorp/aws/latest/docs/data-sources/region) | data source |

## Inputs

| Name | Description | Type | Default | Required |
|------|-------------|------|---------|:--------:|
| <a name="input_additional_iam_policy_arns"></a> [additional\_iam\_policy\_arns](#input\_additional\_iam\_policy\_arns) | List of IAM policy ARNs to attach to the Lambda execution role | `list(string)` | `[]` | no |
| <a name="input_alarm_emails"></a> [alarm\_emails](#input\_alarm\_emails) | List of email addresses to receive alarm notifications. AWS will send confirmation emails that must be accepted. At least one email is required. | `list(string)` | n/a | yes |
| <a name="input_alarm_topic_arns"></a> [alarm\_topic\_arns](#input\_alarm\_topic\_arns) | List of existing SNS topic ARNs to send alarms to (for advanced integrations like PagerDuty, Slack, etc.) | `list(string)` | `[]` | no |
| <a name="input_alert_strategy"></a> [alert\_strategy](#input\_alert\_strategy) | Alert strategy: 'immediate' (alert on any error) or 'threshold' (alert when error rate exceeds threshold) | `string` | `"immediate"` | no |
| <a name="input_architecture"></a> [architecture](#input\_architecture) | Instruction set architecture for the Lambda function. Valid values: x86\_64 or arm64 | `string` | `"x86_64"` | no |
| <a name="input_cloudwatch_log_retention_days"></a> [cloudwatch\_log\_retention\_days](#input\_cloudwatch\_log\_retention\_days) | Number of days to retain CloudWatch logs | `number` | `365` | no |
| <a name="input_description"></a> [description](#input\_description) | Description of the Lambda function | `string` | `null` | no |
| <a name="input_duration_threshold_percent"></a> [duration\_threshold\_percent](#input\_duration\_threshold\_percent) | Percentage of function timeout that triggers duration alarm (1-100). If not specified, duration alarm is disabled. For example, 80 means alarm when execution duration exceeds 80% of the configured timeout. | `number` | `null` | no |
| <a name="input_enable_error_alarms"></a> [enable\_error\_alarms](#input\_enable\_error\_alarms) | Enable CloudWatch alarms for Lambda errors | `bool` | `true` | no |
| <a name="input_enable_throttle_alarms"></a> [enable\_throttle\_alarms](#input\_enable\_throttle\_alarms) | Enable CloudWatch alarms for Lambda throttling | `bool` | `true` | no |
| <a name="input_environment_variables"></a> [environment\_variables](#input\_environment\_variables) | Map of environment variables for the Lambda function | `map(string)` | `{}` | no |
| <a name="input_error_rate_datapoints_to_alarm"></a> [error\_rate\_datapoints\_to\_alarm](#input\_error\_rate\_datapoints\_to\_alarm) | Number of datapoints that must breach threshold to trigger alarm | `number` | `2` | no |
| <a name="input_error_rate_evaluation_periods"></a> [error\_rate\_evaluation\_periods](#input\_error\_rate\_evaluation\_periods) | Number of evaluation periods for error rate alarm | `number` | `2` | no |
| <a name="input_error_rate_period"></a> [error\_rate\_period](#input\_error\_rate\_period) | Length in seconds of one evaluation period for the 'threshold' error-rate alarm.<br/>Must be 60 or a multiple of 60.<br/><br/>Size it to the function's invocation pattern: at least the longest gap between invocations, and at least<br/>var.timeout. Lambda publishes a datapoint only for a minute in which an invocation started, and stamps it<br/>with that minute even though it arrives when the invocation ends. A period shorter than the gap between<br/>runs, or shorter than the timeout, leaves the alarm with too few datapoints to ever reach<br/>error\_rate\_datapoints\_to\_alarm, and it stays OK while the function fails.<br/><br/>See https://infrahouse.github.io/terraform-aws-lambda-monitored/monitoring/ | `number` | `60` | no |
| <a name="input_error_rate_threshold"></a> [error\_rate\_threshold](#input\_error\_rate\_threshold) | Error rate percentage threshold for 'threshold' alert strategy (0-100) | `number` | `5` | no |
| <a name="input_function_name"></a> [function\_name](#input\_function\_name) | Name of the Lambda function | `string` | n/a | yes |
| <a name="input_handler"></a> [handler](#input\_handler) | Lambda function handler (format: file.function\_name) | `string` | `"main.lambda_handler"` | no |
| <a name="input_kms_key_id"></a> [kms\_key\_id](#input\_kms\_key\_id) | ARN of the KMS key for encrypting CloudWatch Logs and SNS topic.<br/>If not specified, AWS-managed encryption keys are used.<br/>The key must allow the CloudWatch Logs and SNS services to use it. | `string` | `null` | no |
| <a name="input_lambda_insights_layer_arn"></a> [lambda\_insights\_layer\_arn](#input\_lambda\_insights\_layer\_arn) | Full ARN of the Lambda Insights extension layer version to attach when the memory alarm<br/>is enabled. Only used when memory\_utilization\_threshold\_percent is set. If null, the<br/>module uses a sensible default matching var.architecture. Override this to pin a specific<br/>version or use a different region<br/>(see https://docs.aws.amazon.com/AmazonCloudWatch/latest/monitoring/Lambda-Insights-extension-versions.html ). | `string` | `null` | no |
| <a name="input_lambda_security_group_ids"></a> [lambda\_security\_group\_ids](#input\_lambda\_security\_group\_ids) | List of security group IDs for Lambda VPC configuration. Required if lambda\_subnet\_ids is specified. | `list(string)` | `null` | no |
| <a name="input_lambda_source_dir"></a> [lambda\_source\_dir](#input\_lambda\_source\_dir) | Path to the directory containing Lambda function source code | `string` | n/a | yes |
| <a name="input_lambda_subnet_ids"></a> [lambda\_subnet\_ids](#input\_lambda\_subnet\_ids) | List of subnet IDs for Lambda VPC configuration. The subnets must have NAT gateway for internet access. If not specified, Lambda will not be attached to a VPC. | `list(string)` | `null` | no |
| <a name="input_log_group_destroy_delay_seconds"></a> [log\_group\_destroy\_delay\_seconds](#input\_log\_group\_destroy\_delay\_seconds) | Seconds that terraform destroy waits between deleting the Lambda function and deleting its<br/>CloudWatch log group. Lambda can still write the function's last log lines a few seconds after<br/>the function is deleted; the wait lets them land before the group goes, so they can't leave<br/>an orphan log group behind (issue #26). Apply never waits. 0 turns the wait off. | `number` | `10` | no |
| <a name="input_memory_size"></a> [memory\_size](#input\_memory\_size) | Lambda function memory size in MB | `number` | `128` | no |
| <a name="input_memory_utilization_threshold_percent"></a> [memory\_utilization\_threshold\_percent](#input\_memory\_utilization\_threshold\_percent) | Percentage of allocated memory that triggers the memory utilization alarm (1-100).<br/>If null (default), the memory alarm is disabled and Lambda Insights is NOT enabled.<br/>When set, the module attaches the AWS-managed Lambda Insights extension layer to the<br/>function, grants the CloudWatchLambdaInsightsExecutionRolePolicy managed policy to the<br/>execution role, and creates a CloudWatch alarm on the LambdaInsights memory\_utilization<br/>metric. Enabling this incurs Lambda Insights charges. | `number` | `null` | no |
| <a name="input_python_version"></a> [python\_version](#input\_python\_version) | Python runtime version. Must be an Amazon Linux 2023 runtime (python3.12 or<br/>python3.13): this module installs manylinux\_2\_28 wheels (glibc 2.28), which<br/>only AL2023 runtimes can load. Earlier runtimes (Amazon Linux 2, python <=<br/>3.11) are not supported. See<br/>https://docs.aws.amazon.com/lambda/latest/dg/lambda-runtimes.html | `string` | `"python3.12"` | no |
| <a name="input_requirements_file"></a> [requirements\_file](#input\_requirements\_file) | Path to requirements.txt file for Python dependencies.<br/>Dependencies will be installed with platform-specific wheels for the target architecture.<br/>If not specified, the module will automatically look for requirements.txt in var.lambda\_source\_dir.<br/>Set to null to explicitly skip dependency installation. | `string` | `null` | no |
| <a name="input_role_name_prefix"></a> [role\_name\_prefix](#input\_role\_name\_prefix) | Prefix for the name of the Lambda execution role, used verbatim as the role's name\_prefix.<br/>Terraform appends a 26-character unique suffix and the module adds nothing, so end the prefix<br/>with a separator such as "-" if you want one. 1 to 38 characters from the IAM role name set:<br/>letters, digits and +=,.@\_-. Set it when a policy has to match the role by name, for example<br/>ArnLike on aws:PrincipalArn. If null (default), the prefix is the first 37 characters of<br/>function\_name plus "-". Changing it on an existing deployment replaces the role. | `string` | `null` | no |
| <a name="input_sns_topic_name"></a> [sns\_topic\_name](#input\_sns\_topic\_name) | Name for the SNS topic. If not provided, defaults to '<function\_name>-alarms' | `string` | `null` | no |
| <a name="input_source_code_files"></a> [source\_code\_files](#input\_source\_code\_files) | List of source code file patterns to track for changes (relative to lambda\_source\_dir).<br/>Only these files will trigger repackaging. Installed dependencies are tracked separately via requirements\_file.<br/>Use glob patterns like "*.py" for root-level files or specific files like "main.py", "utils.py".<br/>Default tracks only main.py to avoid hashing installed dependencies. | `list(string)` | <pre>[<br/>  "main.py"<br/>]</pre> | no |
| <a name="input_tags"></a> [tags](#input\_tags) | Map of tags to assign to resources | `map(string)` | `{}` | no |
| <a name="input_timeout"></a> [timeout](#input\_timeout) | Lambda function timeout in seconds | `number` | `60` | no |

## Outputs

| Name | Description |
|------|-------------|
| <a name="output_cloudwatch_log_group_arn"></a> [cloudwatch\_log\_group\_arn](#output\_cloudwatch\_log\_group\_arn) | ARN of the CloudWatch Log Group |
| <a name="output_cloudwatch_log_group_name"></a> [cloudwatch\_log\_group\_name](#output\_cloudwatch\_log\_group\_name) | Name of the CloudWatch Log Group |
| <a name="output_duration_alarm_arn"></a> [duration\_alarm\_arn](#output\_duration\_alarm\_arn) | ARN of the duration CloudWatch alarm (if enabled) |
| <a name="output_error_alarm_arn"></a> [error\_alarm\_arn](#output\_error\_alarm\_arn) | ARN of the error CloudWatch alarm (if enabled) |
| <a name="output_kms_key_id"></a> [kms\_key\_id](#output\_kms\_key\_id) | ARN of the KMS key used for encrypting CloudWatch Logs and SNS topic (null if using AWS-managed encryption) |
| <a name="output_lambda_function_arn"></a> [lambda\_function\_arn](#output\_lambda\_function\_arn) | ARN of the Lambda function |
| <a name="output_lambda_function_invoke_arn"></a> [lambda\_function\_invoke\_arn](#output\_lambda\_function\_invoke\_arn) | Invoke ARN of the Lambda function (for use with API Gateway, etc.) |
| <a name="output_lambda_function_name"></a> [lambda\_function\_name](#output\_lambda\_function\_name) | Name of the Lambda function |
| <a name="output_lambda_function_qualified_arn"></a> [lambda\_function\_qualified\_arn](#output\_lambda\_function\_qualified\_arn) | Qualified ARN of the Lambda function (includes version) |
| <a name="output_lambda_insights_layer_arn"></a> [lambda\_insights\_layer\_arn](#output\_lambda\_insights\_layer\_arn) | ARN of the Lambda Insights extension layer attached to the function (null if memory alarm is disabled) |
| <a name="output_lambda_role_arn"></a> [lambda\_role\_arn](#output\_lambda\_role\_arn) | ARN of the IAM role used by the Lambda function |
| <a name="output_lambda_role_name"></a> [lambda\_role\_name](#output\_lambda\_role\_name) | Name of the IAM role used by the Lambda function |
| <a name="output_memory_alarm_arn"></a> [memory\_alarm\_arn](#output\_memory\_alarm\_arn) | ARN of the memory utilization CloudWatch alarm (if enabled via memory\_utilization\_threshold\_percent) |
| <a name="output_pending_email_confirmations"></a> [pending\_email\_confirmations](#output\_pending\_email\_confirmations) | List of email addresses pending SNS subscription confirmation |
| <a name="output_requirements_file_used"></a> [requirements\_file\_used](#output\_requirements\_file\_used) | Path to the requirements.txt file used for packaging (or 'none' if no dependencies) |
| <a name="output_s3_bucket_arn"></a> [s3\_bucket\_arn](#output\_s3\_bucket\_arn) | ARN of the S3 bucket storing Lambda packages |
| <a name="output_s3_bucket_name"></a> [s3\_bucket\_name](#output\_s3\_bucket\_name) | Name of the S3 bucket storing Lambda packages |
| <a name="output_sns_topic_arn"></a> [sns\_topic\_arn](#output\_sns\_topic\_arn) | ARN of the SNS topic for alarm notifications |
| <a name="output_sns_topic_name"></a> [sns\_topic\_name](#output\_sns\_topic\_name) | Name of the SNS topic for alarm notifications |
| <a name="output_throttle_alarm_arn"></a> [throttle\_alarm\_arn](#output\_throttle\_alarm\_arn) | ARN of the throttle CloudWatch alarm (if enabled) |
| <a name="output_vpc_config_security_group_ids"></a> [vpc\_config\_security\_group\_ids](#output\_vpc\_config\_security\_group\_ids) | List of security group IDs for Lambda VPC configuration (if configured) |
| <a name="output_vpc_config_subnet_ids"></a> [vpc\_config\_subnet\_ids](#output\_vpc\_config\_subnet\_ids) | List of subnet IDs for Lambda VPC configuration (if configured) |
<!-- END_TF_DOCS -->

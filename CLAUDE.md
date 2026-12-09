# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## First Steps

**Your first tool call in this repository MUST be reading .claude/CODING_STANDARD.md.
Do not read any other files, search, or take any actions until you have read it.**
This contains InfraHouse's comprehensive coding standards for Terraform, Python, and general formatting rules.

## Repository Purpose

Terraform module (`infrahouse/lambda-monitored/aws`) that provisions an AWS Lambda function plus its monitoring
stack: CloudWatch log group, SNS topic with email subscriptions, and CloudWatch alarms for errors, throttles, and
duration. Designed to meet ISO27001 error-rate monitoring requirements.

## Common Commands

All day-to-day tasks go through the Makefile (`make help` lists targets):

- `make bootstrap` — install Python deps from `tests/requirements.txt` (pip/setuptools pinned)
- `make lint` — `yamllint .github/workflows` + `terraform fmt -check -recursive`
- `make format` — `terraform fmt -recursive` + `black tests/`
- `make test` — runs `test-terraform-floor` first (no AWS, about a minute, so a broken floor fails fast), then the
  full integration suite (`test-simple`, `test-deps`, `test-target-python`, `test-monitoring`, `test-memory`,
  `test-sns`, `test-vpc`, `test-log-group`); `TEST_SUITES` in the `Makefile` is the list
- `make test-<suite>` — run one suite (e.g. `make test-simple`); suites map to `Test*` classes in `tests/test_module.py`
  (`TestErrorMonitoring` lives in `tests/test_error_monitoring.py`, `TestLogGroup` in `tests/test_log_group.py`,
  `TestTargetPython` in `tests/test_target_python.py`)
- `make test-target-python` — issue #43: builds a `python3.12` package of PyGithub 2.11.0 under a newer `python3`,
  steering what `package.sh` finds with wrapper scripts first on `PATH` (`HostTools`). Most of it runs
  `scripts/package.sh` directly, from PyPI or from wheels the tests make (`Wheelhouse`), with no AWS; two tests
  deploy and invoke. Needs a Python >= 3.13 (the pytest interpreter or one on `PATH`) and `uv` on `PATH`
  (`tests/requirements.txt`), which makes the virtualenvs the tests use: CPython 3.12 and 3.13, free-threaded
  3.13 and PyPy 3.12, downloading them when the host doesn't have them
- `make test-terraform-floor` — `TestTerraformFloor` in `tests/test_terraform_floor.py`: downloads the Terraform
  release named by the `>=` bound of `required_version` in `terraform.tf` and runs `terraform init -backend=false` +
  `terraform validate` on a copy of the module (issue #36). Needs no AWS; `make test` runs it before the integration
  suites. When raising the floor, change only `terraform.tf`: the test reads it from there.
- `make release-{patch,minor,major}` — bumps version via `.bumpversion.cfg`, edits `CHANGELOG.md`, commits, tags;
  requires being on `main`

CI is infrahouse/workflows' shared module CI, which `.github/workflows/terraform-CI.yml` calls with no inputs:
`make bootstrap`, `make lint`, then `make test`, on Python 3.13 and Terraform `latest`, as the
`lambda-monitored-tester` role. Anything else CI must run belongs in one of those targets, not in the workflow.

### Running a single test

Tests are filtered via `TEST_SELECTOR`, which is combined with the suite's class filter using `and`:

```bash
make test-simple TEST_SELECTOR="test_lambda_deployment"
make test-deps TEST_SELECTOR="provider-6.x and py3.13"
make test-simple TEST_REGION=eu-west-1 KEEP_AFTER=1
```

Defaults: `TEST_REGION=us-west-2`, `TEST_ROLE=arn:aws:iam::303467602807:role/lambda-monitored-tester`. `KEEP_AFTER=1`
preserves provisioned AWS resources after the test run (useful for alarm/SNS debugging). Test output is tee'd to
`pytest-<timestamp>-output.log`.

The targets exit with pytest's status, not tee's (issue #40): the Makefile sets `SHELL := /bin/bash` and `run_pytest`
starts with `set -o pipefail` (not `.SHELLFLAGS`, which macOS's GNU make 3.81 ignores). `make test` stops at the first
failing suite. A `TEST_SELECTOR` that matches nothing in a suite fails it too (pytest exit 5, no special case), so
`make test TEST_SELECTOR=...` fails at the first suite the selector doesn't match: run narrow selections through the
suite target, e.g. `make test-simple TEST_SELECTOR=...`.

**Tests are real integration tests** — they assume STS `AssumeRole` on the test role and will apply/destroy real AWS
infrastructure in the target account.

## Architecture

### Terraform module layout

The root module is flat (not split into submodules). Files are grouped by concern rather than resource type:

- `lambda.tf` — `aws_lambda_function` + `aws_lambda_function_event_invoke_config` (retries disabled by default)
- `lambda_code.tf` — packaging pipeline: computes `package_hash` from source files + requirements + arch + python
  version + module version, then invokes `scripts/package.sh` via `null_resource.lambda_package`. The hash flows into
  `source_code_hash` so Lambda updates only when inputs actually change.
- `lambda_s3.tf` — uses `registry.infrahouse.com/infrahouse/s3-bucket/aws` submodule for the deployment bucket;
  filename embeds `package_hash`.
- `lambda_iam.tf` — execution role (assume-role policy, logging policy, VPC ENI policy when `lambda_subnet_ids` is
  set, user-supplied `additional_iam_policy_arns`). **The logging policy grants only `CreateLogStream` and
  `PutLogEvents`, and explicitly denies `logs:CreateLogGroup` on the module's group**: the module creates the group,
  and with that permission a log write after destroy re-created it outside Terraform (issue #26). The deny is what
  stops it when the memory alarm attaches `CloudWatchLambdaInsightsExecutionRolePolicy` (Allow on `*`).
  **IAM role uses `name_prefix`** (`local.role_name_prefix`): `var.role_name_prefix` verbatim when set (validated as
  1–38 chars of `[\w+=,.@-]`, null-safe without `||` or `length()` because Terraform 1.9 doesn't short-circuit `||`);
  otherwise `function_name` truncated to 37 chars plus `-` to stay under AWS's 38-char limit, full name preserved in
  tags. Keep that null branch byte-for-byte: `name_prefix` forces replacement, so changing it replaces every existing
  caller's role (issue #37). Downstream callers must use `lambda_role_arn`/`lambda_role_name` outputs rather than
  reconstructing the name.
- `alarms.tf` — four CloudWatch alarms: `errors_immediate` (fires on any error) **or** `errors_threshold` (error-rate
  metric-math, `(errors / invocations) * 100`) depending on `alert_strategy`; always-on `throttles`; optional
  `duration` (only when `duration_threshold_percent` is set, computed against `var.timeout`).
  **`errors_immediate` evaluates `ceil(var.timeout / 60) + 5` periods with `datapoints_to_alarm = 1`**: Lambda
  stamps `Errors` at invocation start but publishes it at invocation end, so a shorter window misses late errors
  (issue #33).
- `sns.tf` / `cloudwatch.tf` — SNS topic + email subscriptions; log group with retention, plus
  `time_sleep.log_group_destroy_delay` (`hashicorp/time`, `destroy_duration` only). It depends on the log group and
  the logging policy, and the function depends on it, so destroy runs function → wait
  (`log_group_destroy_delay_seconds`, default 10) → log group and logging policy, and apply never waits (issue #26).
  Alarms fan out to `local.all_alarm_topic_arns` which merges the created topic with user-supplied
  `alarm_topic_arns` for PagerDuty/Slack integrations.
- `locals.tf` — owns `module_version` (must be bumped manually via bumpversion; also referenced in `lambda_code.tf`
  so module upgrades trigger a repackage), requirements-file auto-detection, and `source_files_hash`.
- `variables.tf` / `outputs.tf` / `terraform.tf` — inputs, outputs, provider constraints.

### Packaging pipeline — non-obvious details

- Builds happen in `${path.root}/.build/${var.function_name}` (inside the *consumer's* root module, not this module).
  `make clean` removes it.
- `source_code_files` defaults to `["main.py"]` — **only these patterns are hashed for change detection**. Installed
  dependencies are explicitly excluded to prevent spurious rebuilds after `.terraform` is recreated. Dependencies are
  tracked separately via `filemd5(requirements_file)`.
- `scripts/package.sh` installs with `--only-binary=:all:` against a manylinux platform ladder, most-specific
  first (`manylinux_2_28_{arch}` → `manylinux_2_17_{arch}` → `manylinux2014_{arch}`), so pip picks the best
  Lambda-compatible wheel per package — packages shipping only `manylinux_2_17`/`manylinux2014` (e.g. `cffi`,
  issue #31) still resolve while `manylinux_2_28`-only packages (e.g. `pyarrow>=21`, issue #29) get their newer
  wheel. An explicit `--platform` matches only that tag's set (no auto-fallback to lower floors), which is why
  the whole ladder is passed.
- **pip runs under the function's Python** (issue #43): pip evaluates environment markers
  (`typing-extensions; python_version < "3.13"`, `implementation_name`, `python_full_version`) against the
  interpreter it runs under, whatever `--python-version` says. `package.sh` uses `python3 -m pip` when `python3` is
  a standard (GIL-enabled) CPython of the target version (the pre-#43 command, unchanged), else
  `python${PY_VER} -m pip` from `PATH` when that one is, else fails with what it found. PyPy and free-threaded
  builds are rejected. There is no uv fallback: uv's `--python-platform` also accepts plain `linux_<arch>` wheels
  and `--python-version 3.12` means 3.12.0 for patch markers. It probes each interpreter by running it, not with
  `command -v`, which is what lets tests hide one with a failing wrapper. Host needs: `bash`, `zip`, `jq`, the AWS
  CLI, and (only with requirements) that CPython with pip.
- `package_hash` is md5 of: source-files hash + requirements hash + architecture + python version + function name +
  `module_version`. Changing any of these causes a repackage and a new S3 object key.

### Test harness

- `tests/conftest.py::create_terraform_config` generates a throwaway root module in a temp directory per test,
  templated with the desired `aws_provider_version`, `python_version`, `architecture`, and `alert_strategy`. It
  deletes `.terraform.lock.hcl` between runs so the AWS provider version can vary.
- `tests/fixtures/` contains the Lambda source dirs (e.g. `simple_lambda`, plus fixtures exercising
  requirements/VPC/monitoring).
- The suite uses `pytest_infrahouse.terraform_apply` as a context manager — the `destroy_after` flag is driven by
  `KEEP_AFTER`. `TestErrorMonitoring` intentionally defaults to keeping resources so alarms can fire and be observed.
- Parametrization covers AWS provider 5.x/6.x × arch × python version; filter with
  `TEST_SELECTOR="provider-6.x and py3.12"`.
- `test_module_dir` pulls in the session fixture `build_host_pythons`, which puts CPython 3.12 and 3.13 with pip
  (`LAMBDA_RUNTIMES`) first on `PATH` as `python3.12`/`python3.13`: `package.sh` needs the function's Python
  (issue #43), and `python3` on `PATH` may be another (CI's is 3.13). uv makes them (`virtualenvs`, downloading
  CPython when the host has none), so every suite that applies the module needs `uv` on `PATH` (`make bootstrap`).

### Release flow

Version lives in three places that must stay in sync: `.bumpversion.cfg`, `locals.tf` (`module_version`), and
`README.md` usage examples. `make release-*` handles `.bumpversion.cfg` and `CHANGELOG.md`; bumpversion's config
updates the rest. Releases must be cut from `main`.

### Pre-commit hook

`make install-hooks` (run transitively by `make help`) symlinks `hooks/pre-commit` into `.git/hooks/`. The README
block between `<!-- BEGIN_TF_DOCS -->` and `<!-- END_TF_DOCS -->` is auto-generated via `terraform-docs` (config in
`.terraform-docs.yml`) — do not hand-edit that section.

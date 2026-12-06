"""
Shared pytest configuration for terraform-aws-lambda-monitored tests.

Provides the Terraform root-module generator used by every test, the
parametrized fixtures (AWS provider version, architecture, Python version,
alert strategy), and boto3 clients built on the pytest-infrahouse session.
"""

import json
import logging
import os
import shlex
import shutil
import subprocess
from pathlib import Path
from textwrap import dedent
from typing import Dict, Tuple

import pytest
from infrahouse_core.logging import setup_logging

LOG = logging.getLogger(__name__)

setup_logging(LOG, debug=True, debug_botocore=False)

# Lambda runtimes the module supports (variables.tf). For a function with requirements.txt,
# scripts/package.sh needs a standard CPython of the function's version with pip (issue #43).
LAMBDA_RUNTIMES = ["python3.12", "python3.13"]


class Virtualenvs:
    """
    Virtualenvs made with uv, which downloads the Python one needs when the host doesn't have it.

    :param str uv: Path to uv
    :param Path directory: Directory for the virtualenvs
    """

    def __init__(self, uv: str, directory: Path):
        self._uv = uv
        self._directory = directory
        self._interpreters: Dict[Tuple[str, bool], Path] = {}

    # --- Public methods ---

    def get(self, python: str, with_pip: bool = True) -> Path:
        """
        The interpreter of a virtualenv, made the first time it is asked for.

        :param str python: uv's Python request: ``cpython@3.12``, ``cpython3.13t`` (free-threaded), ``pypy@3.12``
        :param bool with_pip: Whether the virtualenv has pip
        :return: Path to the virtualenv's interpreter
        :rtype: Path
        """
        key = (python, with_pip)
        if key not in self._interpreters:
            name = f"{python.replace('@', '')}-{'with' if with_pip else 'without'}-pip"
            directory = self._directory / name
            command = [self._uv, "venv", "--python", python, str(directory)]
            if with_pip:
                command.insert(2, "--seed")
            subprocess.run(command, check=True)
            self._interpreters[key] = directory / "bin" / "python"
        return self._interpreters[key]


# Pytest hooks
# More details on
# https://pytest-with-eric.com/hooks/pytest-hooks/#Test-Running-runtest-Hooks
def pytest_runtest_logstart(nodeid: str) -> None:
    """Log when a test starts."""
    LOG.info("TEST STARTED: %s", nodeid)


def pytest_runtest_logfinish(nodeid: str) -> None:
    """Log when a test finishes."""
    LOG.info("TEST ENDED: %s", nodeid)


def create_terraform_config(
    module_dir: Path,
    lambda_source_dir: Path,
    function_name: str,
    alarm_email: str,
    aws_provider_version: str,
    python_version: str = "python3.12",
    architecture: str = "x86_64",
    alert_strategy: str = "immediate",
    aws_region: str = "us-west-2",
    role_arn: str = None,
    subnet_ids: list = None,
    security_group_ids: list = None,
    memory_utilization_threshold_percent: int = None,
    timeout: int = None,
    error_rate_period: int = None,
    role_name_prefix: str = None,
    log_group_destroy_delay_seconds: float = None,
):
    """
    Create Terraform configuration files for testing the module.

    Generates a complete Terraform configuration that instantiates the
    lambda-monitored module with specified parameters.

    :param Path module_dir: Directory to create Terraform files in
    :param Path lambda_source_dir: Path to Lambda source code
    :param str function_name: Name for the Lambda function
    :param str alarm_email: Email address for alarm notifications
    :param str aws_provider_version: AWS provider version constraint
    :param str python_version: Python runtime version
    :param str architecture: Lambda architecture (x86_64 or arm64)
    :param str alert_strategy: Alert strategy (immediate or threshold)
    :param str aws_region: AWS region for deployment
    :param str role_arn: IAM role ARN to assume for testing (optional)
    :param list subnet_ids: List of subnet IDs for VPC configuration (optional)
    :param list security_group_ids: List of security group IDs for VPC configuration (optional)
    :param int memory_utilization_threshold_percent: Memory utilization alarm threshold (optional;
        when set, enables Lambda Insights and the memory alarm)
    :param int timeout: Lambda function timeout in seconds (optional; module default when unset)
    :param int error_rate_period: Error-rate alarm period in seconds (optional; module default when unset)
    :param str role_name_prefix: IAM role name prefix passed to the module verbatim (optional; when None
        the argument is omitted, so the module sees its default of null)
    :param float log_group_destroy_delay_seconds: Destroy-time wait before the log group is deleted (optional;
        when None the argument is omitted, so the module uses its default)
    """
    LOG.info("Creating Terraform root module in %s", module_dir)

    # Clean up lock file to allow different provider versions between test runs
    lock_file = module_dir / ".terraform.lock.hcl"
    try:
        lock_file.unlink()
        LOG.info(
            "Removed existing .terraform.lock.hcl to allow provider version change"
        )
    except FileNotFoundError:
        pass

    # Create terraform.tf
    terraform_tf = dedent(f"""
        terraform {{
          required_version = "~> 1.0"

          required_providers {{
            aws = {{
              source  = "hashicorp/aws"
              version = "{aws_provider_version}"
            }}
          }}
        }}
        """)
    (module_dir / "terraform.tf").write_text(terraform_tf)

    # Create variables.tf with optional VPC variables
    vpc_variables = ""
    if subnet_ids and security_group_ids is None:
        vpc_variables = dedent("""
            variable "subnet_ids" {
              description = "List of subnet IDs for Lambda VPC configuration"
              type        = list(string)
            }

            variable "function_name" {
              description = "Lambda function name"
              type        = string
            }
            """)

    variables_tf = dedent(f"""
        variable "region" {{
          description = "AWS region"
          type        = string
        }}

        variable "role_arn" {{
          description = "IAM role ARN to assume"
          type        = string
          default     = null
        }}

        {vpc_variables}
        """)
    (module_dir / "variables.tf").write_text(variables_tf)

    # Create provider.tf
    provider_tf = dedent("""
        provider "aws" {
          region = var.region
          dynamic "assume_role" {
            for_each = var.role_arn != null ? [1] : []
            content {
              role_arn = var.role_arn
            }
          }
          default_tags {
            tags = {
              "created_by" : "infrahouse/terraform-aws-lambda-monitored"
            }
          }
        }
        """)
    (module_dir / "provider.tf").write_text(provider_tf)

    # Create main.tf with optional VPC configuration
    # Create security group resource if VPC is configured
    sg_resource = ""
    vpc_config = ""
    if subnet_ids and security_group_ids is None:
        # Create security group in Terraform when VPC is configured
        sg_resource = dedent("""
            # Get VPC ID from subnet
            data "aws_subnet" "selected" {
              id = var.subnet_ids[0]
            }

            # Security group for Lambda
            resource "aws_security_group" "lambda" {
              name_prefix = "${var.function_name}-"
              description = "Security group for ${var.function_name} Lambda function"
              vpc_id      = data.aws_subnet.selected.vpc_id

              egress {
                from_port   = 0
                to_port     = 0
                protocol    = "-1"
                cidr_blocks = ["0.0.0.0/0"]
              }

              tags = {
                Name       = "${var.function_name}-sg"
                created_by = "terraform-aws-lambda-monitored-test"
              }
            }
            """)
        vpc_config = """
          # VPC Configuration
          lambda_subnet_ids         = var.subnet_ids
          lambda_security_group_ids = [aws_security_group.lambda.id]
        """
    elif subnet_ids and security_group_ids:
        vpc_config = f"""
          # VPC Configuration
          lambda_subnet_ids         = {json.dumps(subnet_ids)}
          lambda_security_group_ids = {json.dumps(security_group_ids)}
        """

    # Convert path to forward slashes for Terraform (Windows compatibility)
    lambda_source_dir_normalized = str(lambda_source_dir).replace("\\", "/")

    memory_config = ""
    if memory_utilization_threshold_percent is not None:
        memory_config = f"memory_utilization_threshold_percent = {memory_utilization_threshold_percent}"

    timeout_config = ""
    if timeout is not None:
        timeout_config = f"timeout           = {timeout}"

    error_rate_period_config = ""
    if error_rate_period is not None:
        error_rate_period_config = f"error_rate_period = {error_rate_period}"

    role_name_prefix_config = ""
    if role_name_prefix is not None:
        # json.dumps yields a quoted, escaped string that is also a valid HCL string literal.
        role_name_prefix_config = f"role_name_prefix = {json.dumps(role_name_prefix)}"

    log_group_destroy_delay_config = (
        ""
        if log_group_destroy_delay_seconds is None
        else f"log_group_destroy_delay_seconds = {log_group_destroy_delay_seconds}"
    )

    main_tf = dedent(f"""
        {sg_resource}
        module "lambda_monitored" {{
          source = "./.."  # Points to the root module

          function_name     = "{function_name}"
          lambda_source_dir = "{lambda_source_dir_normalized}"
          python_version    = "{python_version}"
          architecture      = "{architecture}"
          alert_strategy    = "{alert_strategy}"
          {timeout_config}
          {role_name_prefix_config}
          {log_group_destroy_delay_config}

          alarm_emails = ["{alarm_email}"]

          # Threshold-specific settings
          error_rate_threshold            = 5.0
          error_rate_evaluation_periods   = 2
          error_rate_datapoints_to_alarm  = 2
          {error_rate_period_config}
          {memory_config}
          {vpc_config}
          tags = {{
            environment = "development"
          }}
        }}
        """)
    (module_dir / "main.tf").write_text(main_tf)

    # Create outputs.tf
    outputs_tf = dedent("""
        output "lambda_function_arn" {
          value = module.lambda_monitored.lambda_function_arn
        }

        output "lambda_function_name" {
          value = module.lambda_monitored.lambda_function_name
        }

        output "lambda_role_arn" {
          value = module.lambda_monitored.lambda_role_arn
        }

        output "lambda_role_name" {
          value = module.lambda_monitored.lambda_role_name
        }

        output "cloudwatch_log_group_name" {
          value = module.lambda_monitored.cloudwatch_log_group_name
        }

        output "cloudwatch_log_group_arn" {
          value = module.lambda_monitored.cloudwatch_log_group_arn
        }

        output "sns_topic_arn" {
          value = module.lambda_monitored.sns_topic_arn
        }

        output "error_alarm_arn" {
          value = module.lambda_monitored.error_alarm_arn
        }

        output "s3_bucket_name" {
          value = module.lambda_monitored.s3_bucket_name
        }

        output "requirements_file_used" {
          value = module.lambda_monitored.requirements_file_used
        }

        output "vpc_config_subnet_ids" {
          value = module.lambda_monitored.vpc_config_subnet_ids
        }

        output "vpc_config_security_group_ids" {
          value = module.lambda_monitored.vpc_config_security_group_ids
        }

        output "memory_alarm_arn" {
          value = module.lambda_monitored.memory_alarm_arn
        }

        output "lambda_insights_layer_arn" {
          value = module.lambda_monitored.lambda_insights_layer_arn
        }
        """)
    (module_dir / "outputs.tf").write_text(outputs_tf)

    # Create terraform.tfvars
    tfvars_content = f'region = "{aws_region}"\n'
    if role_arn:
        tfvars_content += f'role_arn = "{role_arn}"\n'
    if subnet_ids and security_group_ids is None:
        tfvars_content += f"subnet_ids = {json.dumps(subnet_ids)}\n"
        tfvars_content += f'function_name = "{function_name}"\n'
    (module_dir / "terraform.tfvars").write_text(tfvars_content)


# Parameterization for different test configurations
# Fixtures set name= so their functions don't share names with
# create_terraform_config() arguments (pylint redefined-outer-name).
@pytest.fixture(name="aws_provider_version", params=["~> 6.0"], ids=["provider-6.x"])
def fixture_aws_provider_version(request):
    """
    AWS provider version to test.

    :param request: Pytest request object
    :return: AWS provider version constraint
    :rtype: str
    """
    return request.param


@pytest.fixture(name="architecture", params=["x86_64", "arm64"], ids=["x86", "arm64"])
def fixture_architecture(request):
    """
    Lambda function architecture to test.

    :param request: Pytest request object
    :return: Architecture type (x86_64 or arm64)
    :rtype: str
    """
    return request.param


@pytest.fixture(
    name="python_version",
    params=["python3.12", "python3.13"],
    ids=["py3.12", "py3.13"],
)
def fixture_python_version(request):
    """
    Python runtime version to test.

    :param request: Pytest request object
    :return: Python version string
    :rtype: str
    """
    return request.param


@pytest.fixture(
    name="alert_strategy",
    params=["immediate", "threshold"],
    ids=["immediate", "threshold"],
)
def fixture_alert_strategy(request):
    """
    CloudWatch alarm alert strategy to test.

    :param request: Pytest request object
    :return: Alert strategy (immediate or threshold)
    :rtype: str
    """
    return request.param


@pytest.fixture(name="virtualenvs", scope="session")
def fixture_virtualenvs(tmp_path_factory):
    """
    Virtualenvs made with the uv on PATH; ``make bootstrap`` installs it from tests/requirements.txt.

    :param tmp_path_factory: Pytest's session temporary directory factory
    :return: Virtualenvs, made when a test first asks for one
    :rtype: Virtualenvs
    :raise FileNotFoundError: If uv isn't on PATH
    """
    uv = shutil.which("uv")
    if uv is None:
        raise FileNotFoundError(
            "uv isn't on PATH: run make bootstrap, which installs it from tests/requirements.txt"
        )
    return Virtualenvs(uv, tmp_path_factory.mktemp("venvs"))


@pytest.fixture(name="build_host_pythons", scope="session")
def fixture_build_host_pythons(virtualenvs, tmp_path_factory):
    """
    Put CPython of every runtime in ``LAMBDA_RUNTIMES``, with pip, first on PATH as python3.12 and python3.13.

    terraform runs scripts/package.sh with the environment pytest runs it with, and package.sh installs
    requirements.txt with pip under a standard CPython of the function's version (issue #43). The CI
    runner's python3 is another version, so the tests provide those interpreters as the build host must.

    :param Virtualenvs virtualenvs: Virtualenvs the tests make
    :param tmp_path_factory: Pytest's session temporary directory factory
    :return: The directory put on PATH
    :rtype: Path
    """
    bin_dir = tmp_path_factory.mktemp("build-host-bin")
    for runtime in LAMBDA_RUNTIMES:
        interpreter = virtualenvs.get(f"cpython@{runtime[len('python'):]}")
        # A wrapper, not a symlink: a link outside the virtualenv runs the base interpreter, maybe without pip.
        wrapper = bin_dir / runtime
        wrapper.write_text(f'#!/bin/sh\nexec {shlex.quote(str(interpreter))} "$@"\n')
        wrapper.chmod(0o755)
    LOG.info("Build host Pythons for %s: %s", ", ".join(LAMBDA_RUNTIMES), bin_dir)
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("PATH", os.pathsep.join([str(bin_dir), os.environ["PATH"]]))
        yield bin_dir


@pytest.fixture
def test_module_dir(build_host_pythons):  # pylint: disable=unused-argument
    """
    Create Terraform module directory for testing.

    Uses a consistent directory location to preserve Terraform state across
    test runs. This allows --keep-after to work properly by maintaining state
    between debugging sessions. Every test that applies the module uses it, so it
    also puts the build host's Pythons on PATH (``build_host_pythons``).

    :param Path build_host_pythons: Directory with python3.12 and python3.13 on PATH
    :return: Path to test module directory
    :rtype: Path
    """
    # Use consistent directory in project root for state persistence
    module_dir = Path(__file__).parent.parent / "test_data"
    module_dir.mkdir(exist_ok=True)
    return module_dir


@pytest.fixture
def fixtures_dir():
    """
    Get path to test fixtures directory.

    :return: Path to fixtures directory containing Lambda code
    :rtype: Path
    """
    return Path(__file__).parent / "fixtures"


@pytest.fixture
def lambda_client(boto3_session, aws_region):
    """
    Create boto3 Lambda client from pytest-infrahouse boto3_session.

    :param boto3_session: Boto3 session from pytest-infrahouse
    :param str aws_region: AWS region for the client
    :return: Boto3 Lambda client
    """
    return boto3_session.client("lambda", region_name=aws_region)


@pytest.fixture
def cloudwatch_client(boto3_session, aws_region):
    """
    Create boto3 CloudWatch client from pytest-infrahouse boto3_session.

    :param boto3_session: Boto3 session from pytest-infrahouse
    :param str aws_region: AWS region for the client
    :return: Boto3 CloudWatch client
    """
    return boto3_session.client("cloudwatch", region_name=aws_region)


@pytest.fixture
def logs_client(boto3_session, aws_region):
    """
    Create boto3 CloudWatch Logs client from pytest-infrahouse boto3_session.

    :param boto3_session: Boto3 session from pytest-infrahouse
    :param str aws_region: AWS region for the client
    :return: Boto3 CloudWatch Logs client
    """
    return boto3_session.client("logs", region_name=aws_region)


@pytest.fixture
def sns_client(boto3_session, aws_region):
    """
    Create boto3 SNS client from pytest-infrahouse boto3_session.

    :param boto3_session: Boto3 session from pytest-infrahouse
    :param str aws_region: AWS region for the client
    :return: Boto3 SNS client
    """
    return boto3_session.client("sns", region_name=aws_region)

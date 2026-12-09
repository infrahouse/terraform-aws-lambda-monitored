.DEFAULT_GOAL := help

# run_pytest pipes pytest into tee, and a pipeline's exit status is that of its last command, tee's.
# It sets pipefail so a failing pytest run fails the target (issue #40), which needs bash: /bin/sh is
# dash on Ubuntu. Not via .SHELLFLAGS: GNU make reads it from 3.82 on, and macOS ships 3.81.
SHELL := /bin/bash

define PRINT_HELP_PYSCRIPT
import re, sys

for line in sys.stdin:
	match = re.match(r'^([a-zA-Z_-]+):.*?## (.*)$$', line)
	if match:
		target, help = match.groups()
		print("%-40s %s" % (target, help))
endef
export PRINT_HELP_PYSCRIPT

TEST_REGION ?= "us-west-2"
TEST_ROLE ?= "arn:aws:iam::303467602807:role/lambda-monitored-tester"
TEST_SELECTOR ?= "test_"
KEEP_AFTER ?=

# Function to run pytest with common parameters
# Args: $(1) = test filter pattern, $(2) = test path, $(3) = force keep-after flag
# The target fails with pytest's exit status, 5 included: a TEST_SELECTOR that matches nothing fails.
define run_pytest
	set -o pipefail; pytest -xvvs \
		--aws-region=${TEST_REGION} \
		--test-role-arn=${TEST_ROLE} \
		$(if $(or $(KEEP_AFTER),$(3)),--keep-after,) \
		-k "$(1) and $(TEST_SELECTOR)" \
		$(2) 2>&1 | tee pytest-`date +%Y%m%d-%H%M%S`-output.log
endef

help: install-hooks
	@python -c "$$PRINT_HELP_PYSCRIPT" < Makefile

.PHONY: install-hooks
install-hooks:  ## Install repo hooks
	@echo "Checking and installing hooks"
	@test -d .git/hooks || (echo "Looks like you are not in a Git repo" ; exit 1)
	@test -L .git/hooks/pre-commit || ln -fs ../../hooks/pre-commit .git/hooks/pre-commit
	@chmod +x .git/hooks/pre-commit

# What `make test` runs, in order. The Terraform floor test goes first: it needs no AWS and takes about a minute, so a
# broken floor fails before the integration tests start (issue #36). CI runs `make lint`, then `make test`.
TEST_SUITES := test-terraform-floor test-simple test-deps test-target-python test-monitoring test-memory test-sns \
	test-vpc test-log-group

.PHONY: test
test: $(TEST_SUITES)  ## Run the floor test, then all integration tests (TEST_SELECTOR filters, KEEP_AFTER=1 keeps)
	@echo "All tests are done"

.PHONY: test-simple
test-simple:  ## Run simple Lambda tests (use TEST_SELECTOR to filter)
	$(call run_pytest,TestSimpleLambda,tests/test_module.py)

.PHONY: test-deps
test-deps:  ## Run dependency packaging tests (use TEST_SELECTOR to filter)
	$(call run_pytest,TestLambdaWithDependencies,tests/test_module.py)

.PHONY: test-target-python
test-target-python:  ## Run packaging tests for the target Python, issue #43 (use TEST_SELECTOR to filter)
	$(call run_pytest,TestTargetPython,tests/test_target_python.py)

.PHONY: test-manylinux
test-manylinux:  ## Run manylinux_2_28 wheel packaging tests (issue #29)
	$(call run_pytest,TestManylinux228,tests/test_module.py)

.PHONY: test-manylinux217
test-manylinux217:  ## Run manylinux_2_17-only wheel packaging tests (issue #31)
	$(call run_pytest,TestManylinux217,tests/test_module.py)

.PHONY: test-monitoring
test-monitoring:  ## Run error monitoring tests (use TEST_SELECTOR to filter)
	$(call run_pytest,TestErrorMonitoring,tests/test_error_monitoring.py)

.PHONY: test-memory
test-memory:  ## Run memory utilization monitoring tests (use TEST_SELECTOR to filter)
	$(call run_pytest,TestMemoryMonitoring,tests/test_module.py)

.PHONY: test-sns
test-sns:  ## Run SNS integration tests (use TEST_SELECTOR to filter)
	$(call run_pytest,TestSNSIntegration,tests/test_module.py)

.PHONY: test-vpc
test-vpc:  ## Run VPC integration tests (use TEST_SELECTOR to filter)
	$(call run_pytest,TestVPCIntegration,tests/test_module.py)

.PHONY: test-log-group
test-log-group:  ## Run log group lifecycle tests, issue #26 (use TEST_SELECTOR to filter)
	$(call run_pytest,TestLogGroup,tests/test_log_group.py)

.PHONY: test-terraform-floor
test-terraform-floor:  ## Validate the module with the oldest Terraform required_version allows, issue #36 (no AWS)
	$(call run_pytest,TestTerraformFloor,tests/test_terraform_floor.py)

.PHONY: test-x86
test-x86:  ## Run tests for x86_64 architecture only (use TEST_SELECTOR to filter)
	$(call run_pytest,x86,tests/)

.PHONY: test-arm
test-arm:  ## Run tests for arm64 architecture only (use TEST_SELECTOR to filter)
	$(call run_pytest,arm64,tests/)

.PHONY: lint
lint:  ## Check code style
	yamllint .github/workflows
	terraform fmt -check -recursive

.PHONY: bootstrap
bootstrap:  ## Bootstrap the development environment
	pip install -U "pip ~= 26.0"
	pip install -U "setuptools ~= 82.0"
	pip install -r tests/requirements.txt

.PHONY: clean
clean:  ## Clean the repo from cruft
	rm -rf .pytest_cache
	rm -rf test_data
	find . -name '.terraform' -exec rm -fr {} +
	find . -type d -name "__pycache__" -exec rm -rf {} + 2>/dev/null || true
	find . -type f -name "*.pyc" -delete
	rm -rf .build
	rm -f pytest-*.log

.PHONY: fmt
fmt: format

.PHONY: format
format:  ## Format terraform and Python files
	@echo "Formatting terraform files"
	terraform fmt -recursive
	@echo "Formatting Python files"
	black tests/

# Internal function to handle version release
# Args: $(1) = major|minor|patch
define do_release
	@BRANCH=$$(git rev-parse --abbrev-ref HEAD); \
	if [ "$$BRANCH" != "main" ]; then \
		echo "Error: You must be on the 'main' branch to release."; \
		echo "Current branch: $$BRANCH"; \
		exit 1; \
	fi; \
	CURRENT=$$(grep ^current_version .bumpversion.cfg | head -1 | cut -d= -f2 | tr -d ' '); \
	echo "Current version: $$CURRENT"; \
	MAJOR=$$(echo $$CURRENT | cut -d. -f1); \
	MINOR=$$(echo $$CURRENT | cut -d. -f2); \
	PATCH=$$(echo $$CURRENT | cut -d. -f3); \
	if [ "$(1)" = "major" ]; then \
		NEW_VERSION=$$((MAJOR + 1)).0.0; \
	elif [ "$(1)" = "minor" ]; then \
		NEW_VERSION=$$MAJOR.$$((MINOR + 1)).0; \
	elif [ "$(1)" = "patch" ]; then \
		NEW_VERSION=$$MAJOR.$$MINOR.$$((PATCH + 1)); \
	fi; \
	echo "New version will be: $$NEW_VERSION"; \
	printf "Continue? (y/n) "; \
	read -r REPLY; \
	case "$$REPLY" in \
		[Yy]|[Yy][Ee][Ss]) \
			DATE=$$(date +%Y-%m-%d); \
			sed -i '' "s/## \[Unreleased\]/## [$$NEW_VERSION] - $$DATE/" CHANGELOG.md; \
			sed -i '' "8i\\\n## [Unreleased]" CHANGELOG.md; \
			git add CHANGELOG.md; \
			git commit -a -m "Record release $$NEW_VERSION in CHANGELOG.md"; \
			bumpversion --new-version $$NEW_VERSION patch; \
			echo ""; \
			echo "✓ Released version $$NEW_VERSION"; \
			echo ""; \
			echo "Next steps:"; \
			echo "  git push && git push --tags"; \
			;; \
		*) \
			echo "Release cancelled"; \
			;; \
	esac
endef

.PHONY: release-patch
release-patch:  ## Release a new patch version (e.g., 0.3.1 -> 0.3.2)
	$(call do_release,patch)

.PHONY: release-minor
release-minor:  ## Release a new minor version (e.g., 0.3.1 -> 0.4.0)
	$(call do_release,minor)

.PHONY: release-major
release-major:  ## Release a new major version (e.g., 0.3.1 -> 1.0.0)
	$(call do_release,major)

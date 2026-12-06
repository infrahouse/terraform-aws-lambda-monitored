#!/usr/bin/env bash
#
# Package Lambda function with dependencies for specified architecture
#
# Usage: package.sh <source_dir> <requirements_file> <build_dir> <zip_output> <architecture> <python_version>
#
# Arguments:
#   source_dir        - Directory containing Lambda function source code
#   requirements_file - Path to requirements.txt (optional, use "none" to skip)
#   build_dir         - Build directory path for prepared package
#   zip_output        - Output path for the zip file
#   architecture      - Target architecture: x86_64 or arm64
#   python_version    - Python version (e.g., python3.12)
#
# Dependencies are resolved for python_version, not for the Python that runs this script (issue #43).
# pip evaluates environment markers, such as 'typing-extensions; python_version < "3.13"' or
# 'implementation_name == "cpython"', against the interpreter it runs under; --python-version and
# --implementation select wheels and don't change that. So pip runs under the Python the Lambda runtime
# has: a standard (GIL-enabled) CPython of the target version. The script uses, in order:
#   1. python3 -m pip, when python3 is that Python: the same command as before #43;
#   2. python<version> -m pip, when that interpreter on PATH is.
# When the host has neither, the build fails: a package with dependencies missing deploys fine
# and then fails at import on every invocation.
#

set -euo pipefail

# Parse arguments
SOURCE_DIR="${1:?Source directory required}"
REQUIREMENTS_FILE="${2:-none}"
BUILD_DIR="${3:?Build directory required}"
ZIP_OUTPUT="${4:?Zip output path required}"
ARCHITECTURE="${5:-x86_64}"
PYTHON_VERSION="${6:-python3.12}"

# Extract Python version number (e.g., python3.12 -> 3.12)
PY_VER="${PYTHON_VERSION#python}"

# Print "<major.minor> <implementation>" for an interpreter: "3.12 cpython", "3.13 cpython-freethreaded",
# "3.12 pypy", ..., or nothing when it doesn't run.
python_build() {
    "$1" -c 'import sys, sysconfig
free_threaded = "-freethreaded" if sysconfig.get_config_var("Py_GIL_DISABLED") else ""
print("%d.%d %s%s" % (sys.version_info[0], sys.version_info[1], sys.implementation.name, free_threaded))' \
        2>/dev/null || true
}

# Succeed when the interpreter has pip.
has_pip() {
    "$1" -m pip --version >/dev/null 2>&1
}

# Succeed when the interpreter runs, is a standard (GIL-enabled) CPython ${PY_VER}, and has pip.
is_target_python_with_pip() {
    local python="$1"

    [[ "$(python_build "${python}")" == "${PY_VER} cpython" ]] && has_pip "${python}"
}

# Print what the interpreter is, for the error message: "CPython 3.14 with pip", "PyPy 3.12 with pip",
# "free-threaded CPython 3.13 without pip", "not found", ...
describe_python() {
    local python="$1"
    local build
    local kind

    build="$(python_build "${python}")"
    if [[ -z "${build}" ]]; then
        echo "not found"
        return
    fi
    case "${build#* }" in
        cpython) kind="CPython" ;;
        cpython-freethreaded) kind="free-threaded CPython" ;;
        pypy) kind="PyPy" ;;
        *) kind="${build#* }" ;;
    esac
    if has_pip "${python}"; then
        echo "${kind} ${build%% *} with pip"
    else
        echo "${kind} ${build%% *} without pip"
    fi
}

# Set PIP_PYTHON to the interpreter to run pip under, or fail with what the host needs.
select_pip_python() {
    local candidate

    for candidate in python3 "python${PY_VER}"; do
        if is_target_python_with_pip "${candidate}"; then
            PIP_PYTHON="${candidate}"
            return
        fi
    done

    cat >&2 <<EOF
ERROR: Cannot install the dependencies for the ${PYTHON_VERSION} runtime on this host.

pip decides which dependencies to install by evaluating environment markers, such as
'typing-extensions; python_version < "3.13"', against the Python it runs under. So this script runs
pip under the Python the runtime has: a standard (GIL-enabled) CPython ${PY_VER} with pip, as python3
or python${PY_VER} on PATH. Found:
  - python3: $(describe_python python3)
  - python${PY_VER}: $(describe_python "python${PY_VER}")

Install CPython ${PY_VER} with pip on the host that runs terraform apply, so that
'python${PY_VER} -m pip --version' works. For example:
  - uv python install ${PY_VER}, with uv 0.8 or newer: it puts python${PY_VER} in ~/.local/bin
  - actions/setup-python with python-version '${PY_VER}'
  - brew install python@${PY_VER}
EOF
    exit 1
}

# Normalize architecture and map to manylinux platform tags
case "${ARCHITECTURE}" in
    auto)
        ARCH="$(uname -m)"
        ;;
    arm64|aarch64)
        ARCH="aarch64"
        ;;
    x86_64|amd64)
        ARCH="x86_64"
        ;;
    *)
        echo "Error: Unsupported architecture: ${ARCHITECTURE}" >&2
        exit 1
        ;;
esac

# Map architecture to the manylinux platform ladder, most-specific first.
#
# An explicit --platform makes pip match ONLY that tag's compatibility set; it
# does NOT fall back to lower manylinux floors. So we must pass the whole ladder
# and let pip pick the first matching wheel PER PACKAGE: packages that ship
# manylinux_2_28 (e.g. pyarrow>=21, issue #29) get it, while packages that ship
# only manylinux_2_17 / manylinux2014 (e.g. cffi, issue #31) still resolve.
#
# manylinux is a glibc FLOOR and glibc is backward-compatible, so every wheel
# here (glibc >= 2.17) runs on the Amazon Linux 2023 runtime (glibc 2.34).
# manylinux2014_* is the legacy alias for manylinux_2_17_*; listing both is
# harmless and explicit.
case "${ARCH}" in
    aarch64)
        PLATFORMS=(manylinux_2_28_aarch64 manylinux_2_17_aarch64 manylinux2014_aarch64)
        ;;
    x86_64)
        PLATFORMS=(manylinux_2_28_x86_64 manylinux_2_17_x86_64 manylinux2014_x86_64)
        ;;
    *)
        echo "Error: Could not map architecture to manylinux platform: ${ARCH}" >&2
        exit 1
        ;;
esac

echo "Preparing Lambda package:"
echo "  Source: ${SOURCE_DIR}"
echo "  Requirements: ${REQUIREMENTS_FILE}"
echo "  Build: ${BUILD_DIR}"
echo "  Zip: ${ZIP_OUTPUT}"
echo "  Architecture: ${ARCH} (${PLATFORMS[*]})"
echo "  Python: ${PYTHON_VERSION} (${PY_VER})"

# Choose the Python to run pip under before touching the build directory, so a host that can't build fails first.
if [[ "${REQUIREMENTS_FILE}" != "none" ]] && [[ -f "${REQUIREMENTS_FILE}" ]]; then
    select_pip_python
fi

# Get absolute paths for comparison (before creating build dir)
SOURCE_ABS=$(cd "${SOURCE_DIR}" && pwd)

# Create build directory if it doesn't exist
mkdir -p "${BUILD_DIR}"

# Normalize BUILD_DIR to absolute path
BUILD_ABS=$(cd "${BUILD_DIR}" && pwd)

# Only clean and copy if source and build are different directories
if [ "${SOURCE_ABS}" = "${BUILD_ABS}" ]; then
    echo "Source and build directories are the same, building in place..."
else
    # Clean build directory
    echo "Cleaning existing build directory..."
    rm -rf "${BUILD_DIR:?}"/*

    # Copy source files to build directory
    echo "Copying source files..."
    cp -r "${SOURCE_DIR}"/* "${BUILD_DIR}/"
fi

# Install dependencies if requirements file exists and is not "none"
if [[ "${REQUIREMENTS_FILE}" != "none" ]] && [[ -f "${REQUIREMENTS_FILE}" ]]; then
    echo "Installing dependencies from ${REQUIREMENTS_FILE}..."

    # Expand the platform ladder into repeated --platform flags. pip picks the
    # first matching wheel per package, so listing 2_28 before 2_17 prefers the
    # newer floor where available and falls back where it isn't.
    platform_args=()
    for p in "${PLATFORMS[@]}"; do
        platform_args+=(--platform "$p")
    done

    # Install dependencies with platform-specific wheels
    echo "Installing with ${PIP_PYTHON} -m pip (CPython ${PY_VER})"
    "${PIP_PYTHON}" -m pip install \
        --only-binary=:all: \
        "${platform_args[@]}" \
        --implementation cp \
        --python-version "${PY_VER}" \
        --target "${BUILD_DIR}" \
        --upgrade \
        -r "${REQUIREMENTS_FILE}"

    echo "Dependencies installed successfully"
else
    echo "No requirements file specified or file not found, skipping dependency installation"
fi

# Clean up Python cache files
echo "Cleaning up Python cache files..."
find "${BUILD_DIR}" -type d -name "__pycache__" -exec rm -rf {} + 2>/dev/null || true
find "${BUILD_DIR}" -type f -name "*.pyc" -delete 2>/dev/null || true
find "${BUILD_DIR}" -type f -name "*.pyo" -delete 2>/dev/null || true

# Create zip file
echo "Creating zip file..."
ZIP_DIR=$(dirname "${ZIP_OUTPUT}")
mkdir -p "${ZIP_DIR}"

# Convert ZIP_OUTPUT to absolute path before cd'ing into build directory
ZIP_OUTPUT_ABS=$(cd "${ZIP_DIR}" && pwd)/$(basename "${ZIP_OUTPUT}")

# Create zip from build directory
(cd "${BUILD_DIR}" && zip -q -r "${ZIP_OUTPUT_ABS}" .)

echo "✓ Package created successfully: ${ZIP_OUTPUT_ABS}"

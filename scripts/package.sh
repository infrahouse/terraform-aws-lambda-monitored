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
# pip evaluates environment markers, such as 'typing-extensions; python_version < "3.13"', against the
# interpreter it runs under; --python-version doesn't change that. So the script installs with, in order:
#   1. python3 -m pip, when python3 is the target version: the same command as before #43;
#   2. python<version> -m pip, when that interpreter is on PATH;
#   3. uv pip install, which evaluates markers for the target version and platform it is given.
# When the host has none of them, the build fails: a package with dependencies missing deploys fine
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

# The oldest uv that installs with --target outside a virtualenv is a 0.5 release; 0.6.0 is the oldest tested.
UV_MIN_VERSION="0.6"

# Print the major.minor version of a Python interpreter, or nothing when it doesn't run.
python_minor_version() {
    "$1" -c 'import sys; print("%d.%d" % sys.version_info[:2])' 2>/dev/null || true
}

# Succeed when the interpreter has pip.
has_pip() {
    "$1" -m pip --version >/dev/null 2>&1
}

# Succeed when the interpreter runs, is Python ${PY_VER}, and has pip.
is_target_python_with_pip() {
    local python="$1"

    [[ "$(python_minor_version "${python}")" == "${PY_VER}" ]] && has_pip "${python}"
}

# Print what the interpreter is, for the error message: "Python 3.14 with pip", "not found", ...
describe_python() {
    local python="$1"
    local version

    version="$(python_minor_version "${python}")"
    if [[ -z "${version}" ]]; then
        echo "not found"
    elif has_pip "${python}"; then
        echo "Python ${version} with pip"
    else
        echo "Python ${version} without pip"
    fi
}

# Print the version of uv on PATH, or nothing when it doesn't run.
uv_version() {
    { uv --version 2>/dev/null || true; } | awk 'NR == 1 { print $2 }'
}

# Succeed when the uv version is at least UV_MIN_VERSION.
is_usable_uv_version() {
    local version="$1"
    local min_major="${UV_MIN_VERSION%%.*}"
    local min_minor="${UV_MIN_VERSION#*.}"

    [[ "${version}" =~ ^([0-9]+)\.([0-9]+) ]] || return 1
    (( BASH_REMATCH[1] > min_major || (BASH_REMATCH[1] == min_major && BASH_REMATCH[2] >= min_minor) ))
}

# Set INSTALLER to "pip" (with PIP_PYTHON) or "uv", or fail with what the host needs.
select_installer() {
    local candidate
    local found_uv

    for candidate in python3 "python${PY_VER}"; do
        if is_target_python_with_pip "${candidate}"; then
            INSTALLER="pip"
            PIP_PYTHON="${candidate}"
            return
        fi
    done

    found_uv="$(uv_version)"
    if is_usable_uv_version "${found_uv}"; then
        INSTALLER="uv"
        return
    fi

    cat >&2 <<EOF
ERROR: Cannot install the dependencies for the ${PYTHON_VERSION} runtime on this host.

pip decides which dependencies to install by evaluating environment markers, such as
'typing-extensions; python_version < "3.13"', against the Python it runs under. A package built by
pip under another Python version can miss dependencies that ${PYTHON_VERSION} needs, so this script
installs with pip under Python ${PY_VER}, or with uv, which evaluates markers for the target. Found:
  - python3: $(describe_python python3)
  - python${PY_VER}: $(describe_python "python${PY_VER}")
  - uv: ${found_uv:-not found} (needs ${UV_MIN_VERSION} or newer)

Install one of these on the host that runs terraform apply:
  - uv ${UV_MIN_VERSION} or newer: pip install uv, or https://docs.astral.sh/uv/getting-started/installation/
  - Python ${PY_VER} with pip, so that 'python${PY_VER} -m pip --version' works, for example
    actions/setup-python with python-version '${PY_VER}', or brew install python@${PY_VER}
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
#
# UV_PLATFORM is the same ladder for uv: its <arch>-manylinux_2_28 platform
# accepts manylinux_2_28 and every older manylinux floor.
case "${ARCH}" in
    aarch64)
        PLATFORMS=(manylinux_2_28_aarch64 manylinux_2_17_aarch64 manylinux2014_aarch64)
        UV_PLATFORM="aarch64-manylinux_2_28"
        ;;
    x86_64)
        PLATFORMS=(manylinux_2_28_x86_64 manylinux_2_17_x86_64 manylinux2014_x86_64)
        UV_PLATFORM="x86_64-manylinux_2_28"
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

# Choose the installer before touching the build directory, so a host that can't build fails first.
if [[ "${REQUIREMENTS_FILE}" != "none" ]] && [[ -f "${REQUIREMENTS_FILE}" ]]; then
    select_installer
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

    if [[ "${INSTALLER}" == "pip" ]]; then
        # Expand the platform ladder into repeated --platform flags. pip picks the
        # first matching wheel per package, so listing 2_28 before 2_17 prefers the
        # newer floor where available and falls back where it isn't.
        platform_args=()
        for p in "${PLATFORMS[@]}"; do
            platform_args+=(--platform "$p")
        done

        # Install dependencies with platform-specific wheels
        echo "Installing with ${PIP_PYTHON} -m pip (Python ${PY_VER})"
        "${PIP_PYTHON}" -m pip install \
            --only-binary=:all: \
            "${platform_args[@]}" \
            --implementation cp \
            --python-version "${PY_VER}" \
            --target "${BUILD_DIR}" \
            --upgrade \
            -r "${REQUIREMENTS_FILE}"
    else
        # uv evaluates markers for --python-version and --python-platform instead of the interpreter it
        # runs with. --python cpython has it use a CPython interpreter, as --implementation cp does for pip.
        # --no-python-downloads: uv needs an interpreter, and terraform apply mustn't download one.
        echo "Installing with uv pip install (Python ${PY_VER}, ${UV_PLATFORM})"
        uv pip install \
            --no-python-downloads \
            --python cpython \
            --only-binary :all: \
            --python-platform "${UV_PLATFORM}" \
            --python-version "${PY_VER}" \
            --target "${BUILD_DIR}" \
            --upgrade \
            -r "${REQUIREMENTS_FILE}"
    fi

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

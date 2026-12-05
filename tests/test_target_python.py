"""
Tests for issue #43: dependencies are installed for the function's Python, not the builder's.

pip evaluates environment markers against the Python it runs under, and ``--python-version`` doesn't
change that. PyGithub 2.11.0 requires ``typing-extensions>=4.5.0; python_version < "3.13"``, so pip
on Python 3.13 or newer left typing-extensions out of a python3.12 package, and the function failed
at import with ``No module named 'typing_extensions'``.

Each test puts a directory of wrapper scripts first on ``PATH`` to choose what ``scripts/package.sh``
finds: ``python3`` is Python 3.12 or a newer Python, and ``python3.12`` and ``uv`` are either real or
hidden. The ``TestTargetPython`` script tests run ``package.sh`` directly: they need PyPI but no AWS.
The deploy test builds through ``terraform apply`` and invokes the function on the python3.12 runtime.
"""

import json
import os
import shlex
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import pytest
from pytest_infrahouse import terraform_apply

from tests.conftest import LOG, create_terraform_config

REPO_ROOT = Path(__file__).resolve().parent.parent
PACKAGE_SCRIPT = REPO_ROOT / "scripts" / "package.sh"

# The runtime the tests package for. PyGithub's marker includes typing-extensions on it.
TARGET_RUNTIME = "python3.12"
TARGET_VERSION = (3, 12)

# How long one package.sh run may take: it downloads wheels from PyPI.
PACKAGE_TIMEOUT_SECONDS = 600

# A build each tool can make, by the tools on PATH: python3, python3.12 and uv. Each value is
# "target" (Python 3.12 with pip), "newer" (a Python newer than 3.12), "real" (uv) or None (hidden).
ROUTES = {
    "python3": {"python3": "target", "python3.12": None, "uv": None},
    "python3.12": {"python3": "newer", "python3.12": "target", "uv": None},
    "uv": {"python3": "newer", "python3.12": None, "uv": "real"},
}

# The line package.sh prints for each route.
ROUTE_LOG_LINES = {
    "python3": "Installing with python3 -m pip (Python 3.12)",
    "python3.12": "Installing with python3.12 -m pip (Python 3.12)",
    "uv": "Installing with uv pip install (Python 3.12, ",
}


class Interpreter:
    """
    A Python interpreter on this host.

    :param str executable: Path to the interpreter
    """

    def __init__(self, executable: str):
        self._executable = executable

    # --- Public properties ---

    @property
    def executable(self) -> str:
        """Path to the interpreter."""
        return self._executable

    @property
    def version(self) -> Tuple[int, int]:
        """
        The interpreter's major and minor version.

        :raise subprocess.CalledProcessError: If the interpreter doesn't run
        """
        output = subprocess.run(
            [
                self._executable,
                "-c",
                "import sys; print('%d.%d' % sys.version_info[:2])",
            ],
            capture_output=True,
            text=True,
            check=True,
        ).stdout
        major, minor = output.strip().split(".")
        return int(major), int(minor)

    # --- Public methods ---

    @classmethod
    def newer_than(cls, version: Tuple[int, int]) -> "Interpreter":
        """
        Find a Python newer than ``version``: the one running pytest, or one on PATH.

        :param tuple version: Major and minor version the interpreter must be newer than
        :return: The first newer interpreter found
        :rtype: Interpreter
        :raise LookupError: If the host has no newer Python
        """
        names = ["python3", "python3.15", "python3.14", "python3.13"]
        candidates = [sys.executable] + [shutil.which(name) for name in names]
        for candidate in candidates:
            if candidate is None:
                continue
            try:
                if cls(candidate).version > version:
                    return cls(candidate)
            except subprocess.CalledProcessError:
                # A pyenv shim of a version that isn't selected fails to run: not a candidate.
                LOG.info("%s doesn't run, skipping it", candidate)
        raise LookupError(
            f"Issue #43 is reproduced by building for Python {version[0]}.{version[1]} under a newer Python, "
            f"and this host has none: tried {sys.executable} and {', '.join(names)} on PATH."
        )

    @classmethod
    def virtualenv(cls, uv: str, directory: Path, with_pip: bool) -> "Interpreter":
        """
        Create a Python 3.12 virtualenv with uv, which downloads CPython 3.12 if the host has none.

        :param str uv: Path to uv
        :param Path directory: Directory for the virtualenv; must not exist
        :param bool with_pip: Whether to install pip into it
        :return: The virtualenv's interpreter
        :rtype: Interpreter
        """
        command = [uv, "venv", "--python", "3.12", str(directory)]
        if with_pip:
            command.insert(2, "--seed")
        subprocess.run(command, check=True)
        return cls(str(directory / "bin" / "python"))


class HostTools:
    """
    A directory of wrapper scripts to put first on PATH, so package.sh finds the tools a test chooses.

    :param Path directory: Directory for the wrappers; created if missing
    """

    def __init__(self, directory: Path):
        self._directory = directory
        self._directory.mkdir(parents=True, exist_ok=True)

    # --- Public properties ---

    @property
    def path(self) -> str:
        """The wrapper directory, followed by the PATH pytest runs with."""
        return os.pathsep.join([str(self._directory), os.environ["PATH"]])

    # --- Public methods ---

    def hide(self, name: str) -> None:
        """
        Shadow ``name`` with a command that fails as a missing one does, with exit status 127.

        :param str name: Command to hide
        """
        self.script(name, f'echo "{name}: hidden by the test" >&2\nexit 127')

    def provide(self, name: str, executable: str) -> None:
        """
        Make ``name`` run ``executable``.

        :param str name: Command package.sh runs
        :param str executable: Program that runs instead
        """
        self.script(name, f'exec {shlex.quote(executable)} "$@"')

    def provide_route(
        self, route: Dict[str, Optional[str]], executables: Dict[str, str]
    ) -> None:
        """
        Provide or hide python3, python3.12 and uv as a ``ROUTES`` entry says.

        :param dict route: A ``ROUTES`` entry
        :param dict executables: Executable for "target", "newer" and "real" in ``ROUTES``
        """
        for name, kind in route.items():
            if kind is None:
                self.hide(name)
            else:
                self.provide(name, executables[kind])

    def script(self, name: str, body: str) -> None:
        """
        Make ``name`` a shell script.

        :param str name: Command package.sh runs
        :param str body: Script body, after the ``#!/bin/sh`` line
        """
        wrapper = self._directory / name
        wrapper.write_text(f"#!/bin/sh\n{body}\n")
        wrapper.chmod(0o755)


class PackageBuild:
    """
    One run of ``scripts/package.sh``, with the arguments the module's ``null_resource`` passes.

    :param Path work_dir: Directory for the build directory and the zip
    :param Path source_dir: Lambda source directory
    :param Path requirements_file: Requirements file to install
    """

    def __init__(self, work_dir: Path, source_dir: Path, requirements_file: Path):
        self._build_dir = work_dir / "build"
        self._zip_path = work_dir / "package.zip"
        self._source_dir = source_dir
        self._requirements_file = requirements_file

    # --- Public properties ---

    @property
    def names(self) -> List[str]:
        """Names of the files in the zip."""
        with zipfile.ZipFile(self._zip_path) as archive:
            return archive.namelist()

    @property
    def wheels(self) -> Dict[str, List[str]]:
        """Wheel tags of every distribution in the zip, by ``*.dist-info`` directory (name and version)."""
        wheels = {}
        with zipfile.ZipFile(self._zip_path) as archive:
            for name in archive.namelist():
                if name.endswith(".dist-info/WHEEL"):
                    lines = archive.read(name).decode().splitlines()
                    wheels[name.split("/")[0]] = sorted(
                        line.split(":", 1)[1].strip()
                        for line in lines
                        if line.startswith("Tag:")
                    )
        return wheels

    @property
    def zip_path(self) -> Path:
        """Where package.sh writes the zip."""
        return self._zip_path

    # --- Public methods ---

    def run(
        self, path: str, architecture: str = "x86_64"
    ) -> subprocess.CompletedProcess:
        """
        Run package.sh for the python3.12 runtime.

        :param str path: PATH package.sh runs with
        :param str architecture: Lambda architecture, x86_64 or arm64
        :return: The finished process, with its output captured as text
        :rtype: subprocess.CompletedProcess
        """
        result = subprocess.run(
            [
                str(PACKAGE_SCRIPT),
                str(self._source_dir),
                str(self._requirements_file),
                str(self._build_dir),
                str(self._zip_path),
                architecture,
                TARGET_RUNTIME,
            ],
            env={**os.environ, "PATH": path},
            capture_output=True,
            text=True,
            check=False,
            timeout=PACKAGE_TIMEOUT_SECONDS,
        )
        LOG.info("package.sh exited with %d", result.returncode)
        LOG.debug("package.sh stdout:\n%s", result.stdout)
        LOG.debug("package.sh stderr:\n%s", result.stderr)
        return result


@pytest.fixture(name="newer_python", scope="session")
def fixture_newer_python() -> Interpreter:
    """
    A Python newer than the target, to build with as the CI runner in issue #43 did.

    :return: Interpreter newer than Python 3.12
    :rtype: Interpreter
    """
    interpreter = Interpreter.newer_than(TARGET_VERSION)
    LOG.info(
        "Building under Python %d.%d: %s",
        *interpreter.version,
        interpreter.executable,
    )
    return interpreter


@pytest.fixture(name="uv", scope="session")
def fixture_uv() -> str:
    """
    The uv on PATH; ``make bootstrap`` installs it from tests/requirements.txt.

    :return: Path to uv
    :rtype: str
    :raise FileNotFoundError: If uv isn't on PATH
    """
    executable = shutil.which("uv")
    if executable is None:
        raise FileNotFoundError(
            "uv isn't on PATH: run make bootstrap, which installs it from tests/requirements.txt"
        )
    return executable


@pytest.fixture(name="target_python", scope="session")
def fixture_target_python(uv: str, tmp_path_factory: pytest.TempPathFactory) -> str:
    """
    A Python 3.12 with pip.

    :param str uv: Path to uv
    :param tmp_path_factory: Pytest's session temporary directory factory
    :return: Path to the interpreter
    :rtype: str
    """
    directory = tmp_path_factory.mktemp("venvs") / "python3.12-with-pip"
    return Interpreter.virtualenv(uv, directory, with_pip=True).executable


@pytest.fixture(name="target_python_without_pip", scope="session")
def fixture_target_python_without_pip(
    uv: str, tmp_path_factory: pytest.TempPathFactory
) -> str:
    """
    A Python 3.12 without pip.

    :param str uv: Path to uv
    :param tmp_path_factory: Pytest's session temporary directory factory
    :return: Path to the interpreter
    :rtype: str
    """
    directory = tmp_path_factory.mktemp("venvs") / "python3.12-without-pip"
    return Interpreter.virtualenv(uv, directory, with_pip=False).executable


@pytest.fixture(name="route_executables")
def fixture_route_executables(
    newer_python: Interpreter, target_python: str, uv: str
) -> Dict[str, str]:
    """
    The executables ``ROUTES`` refers to.

    :param Interpreter newer_python: Python newer than the target
    :param str target_python: Python 3.12 with pip
    :param str uv: Path to uv
    :return: Executable for "target", "newer" and "real"
    :rtype: dict
    """
    return {"target": target_python, "newer": newer_python.executable, "real": uv}


class TestTargetPython:
    """Dependencies are installed for python_version, whichever Python runs terraform apply (issue #43)."""

    @pytest.mark.parametrize("route", list(ROUTES), ids=list(ROUTES))
    def test_package_has_target_dependencies(
        self,
        route: str,
        route_executables: Dict[str, str],
        fixtures_dir: Path,
        tmp_path: Path,
    ) -> None:
        """
        Test that the python3.12 package has typing-extensions, whichever tool builds it.

        - python3: python3 is Python 3.12, as on a host that built correct packages before the fix;
          package.sh runs the same pip command as before.
        - python3.12: python3 is newer, and python3.12 with pip is on PATH.
        - uv: python3 is newer, there is no python3.12, and uv resolves for Python 3.12.

        :param str route: Key of ``ROUTES``
        :param dict route_executables: Executables for the route's tools
        :param Path fixtures_dir: Path to Lambda fixtures
        :param Path tmp_path: Per-test temporary directory
        """
        tools = HostTools(tmp_path / "bin")
        tools.provide_route(ROUTES[route], route_executables)
        source_dir = fixtures_dir / "lambda_with_marker_deps"
        build = PackageBuild(tmp_path, source_dir, source_dir / "requirements.txt")

        result = build.run(tools.path)

        assert result.returncode == 0, result.stdout + result.stderr
        assert "github/__init__.py" in build.names
        assert (
            "typing_extensions.py" in build.names
        ), "no typing-extensions in the package"
        assert ROUTE_LOG_LINES[route] in result.stdout, result.stdout

    @pytest.mark.parametrize(
        "python312, uv_version",
        [(None, None), ("without-pip", None), (None, "0.5.0")],
        ids=["nothing", "python3.12-without-pip", "uv-0.5"],
    )
    def test_package_fails_without_target_installer(
        self,
        python312: Optional[str],
        uv_version: Optional[str],
        newer_python: Interpreter,
        target_python_without_pip: str,
        fixtures_dir: Path,
        tmp_path: Path,
    ) -> None:
        """
        Test that a host with only a newer python3 fails the build, with what it needs, and writes no zip.

        :param str python312: None to hide python3.12, "without-pip" for a Python 3.12 without pip
        :param str uv_version: None to hide uv, or the version a fake uv reports
        :param Interpreter newer_python: Python newer than the target
        :param str target_python_without_pip: Python 3.12 without pip
        :param Path fixtures_dir: Path to Lambda fixtures
        :param Path tmp_path: Per-test temporary directory
        """
        tools = HostTools(tmp_path / "bin")
        tools.provide("python3", newer_python.executable)
        if python312 is None:
            tools.hide("python3.12")
        else:
            tools.provide("python3.12", target_python_without_pip)
        if uv_version is None:
            tools.hide("uv")
        else:
            tools.script("uv", f'echo "uv {uv_version} (fake)"')
        source_dir = fixtures_dir / "lambda_with_marker_deps"
        build = PackageBuild(tmp_path, source_dir, source_dir / "requirements.txt")

        result = build.run(tools.path)

        assert result.returncode != 0, result.stdout
        assert (
            "Cannot install the dependencies for the python3.12 runtime"
            in result.stderr
        ), result.stderr
        major, minor = newer_python.version
        newer_version = f"{major}.{minor}"
        assert f"  - python3: Python {newer_version} with pip" in result.stderr
        expected_python312 = (
            "not found" if python312 is None else "Python 3.12 without pip"
        )
        assert f"  - python3.12: {expected_python312}" in result.stderr
        assert (
            f"  - uv: {uv_version or 'not found'} (needs 0.6 or newer)" in result.stderr
        )
        assert not build.zip_path.exists()

    @pytest.mark.parametrize("architecture", ["x86_64", "arm64"], ids=["x86", "arm64"])
    def test_uv_selects_the_wheels_pip_selects(
        self,
        architecture: str,
        route_executables: Dict[str, str],
        fixtures_dir: Path,
        tmp_path: Path,
    ) -> None:
        """
        Test that uv installs the distributions pip installs, from wheels with the same tags.

        The requirements need both ends of the manylinux ladder: cffi 2.0.0 ships manylinux_2_17
        wheels only (issue #31), pyarrow 21 and newer manylinux_2_28 only (issue #29), and
        PyGithub's dependencies mix them.

        :param str architecture: Lambda architecture
        :param dict route_executables: Executables for the routes' tools
        :param Path fixtures_dir: Path to Lambda fixtures
        :param Path tmp_path: Per-test temporary directory
        """
        requirements = tmp_path / "requirements.txt"
        requirements.write_text("cffi==2.0.0\npyarrow>=21.0.0\nPyGithub==2.11.0\n")
        builds = {}
        results = {}
        for route in ("python3", "uv"):
            tools = HostTools(tmp_path / route / "bin")
            tools.provide_route(ROUTES[route], route_executables)
            builds[route] = PackageBuild(
                tmp_path / route, fixtures_dir / "simple_lambda", requirements
            )
            results[route] = builds[route].run(tools.path, architecture)
            assert results[route].returncode == 0, (
                results[route].stdout + results[route].stderr
            )

        assert builds["uv"].wheels == builds["python3"].wheels
        for route, result in results.items():
            assert ROUTE_LOG_LINES[route] in result.stdout, result.stdout

    @pytest.mark.parametrize(
        "route, architecture",
        [("python3.12", "x86_64"), ("uv", "x86_64"), ("uv", "arm64")],
        ids=["python3.12-x86", "uv-x86", "uv-arm64"],
    )
    def test_function_imports_on_target_runtime(
        self,
        route: str,
        architecture: str,
        route_executables: Dict[str, str],
        test_module_dir: Path,
        fixtures_dir: Path,
        aws_region: str,
        lambda_client: Any,
        keep_after: bool,
        test_role_arn: str,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        """
        Test that a python3.12 function packaged under a newer python3 imports PyGithub and runs.

        This is issue #43 end to end. Before the fix, package.sh ran pip under python3, whatever the
        target, so the package had no typing-extensions and every invocation failed at init with
        ``Runtime.ImportModuleError: No module named 'typing_extensions'``.

        :param str route: Key of ``ROUTES``; python3 is newer than Python 3.12 in both
        :param str architecture: Lambda architecture
        :param dict route_executables: Executables for the route's tools
        :param Path test_module_dir: Temporary test module directory
        :param Path fixtures_dir: Path to Lambda fixtures
        :param str aws_region: AWS region to deploy to
        :param lambda_client: Boto3 Lambda client fixture
        :param bool keep_after: Whether to keep resources after test
        :param str test_role_arn: IAM role ARN for testing
        :param monkeypatch: Pytest monkeypatch fixture, to set PATH for terraform
        :param Path tmp_path: Per-test temporary directory
        """
        tools = HostTools(tmp_path / "bin")
        tools.provide_route(ROUTES[route], route_executables)
        # terraform runs package.sh with the environment pytest_infrahouse runs terraform with: ours.
        monkeypatch.setenv("PATH", tools.path)
        function_name = (
            f"test-marker-deps-{route.replace('.', '')}-{architecture.replace('_', '')}"
        )

        create_terraform_config(
            test_module_dir,
            fixtures_dir / "lambda_with_marker_deps",
            function_name,
            "devnull@infrahouse.com",
            "~> 6.0",
            python_version=TARGET_RUNTIME,
            architecture=architecture,
            aws_region=aws_region,
            role_arn=test_role_arn,
        )

        with terraform_apply(
            str(test_module_dir),
            destroy_after=not keep_after,
            json_output=True,
        ) as tf_output:
            response = lambda_client.invoke(
                FunctionName=tf_output["lambda_function_name"]["value"],
                InvocationType="RequestResponse",
                Payload=json.dumps({}),
            )
            payload = json.loads(response["Payload"].read())
            assert response["StatusCode"] == 200
            assert "FunctionError" not in response, payload
            assert payload["statusCode"] == 200, payload

            body = json.loads(payload["body"])
            assert body["success"] is True
            assert body["pygithub_version"] == "2.11.0"
            assert body["typing_extensions_version"], body
            LOG.info(
                "SUCCESS: %s package built with %s imports PyGithub %s with typing-extensions %s",
                TARGET_RUNTIME,
                route,
                body["pygithub_version"],
                body["typing_extensions_version"],
            )

"""
Tests for issue #43: dependencies are installed for the function's Python, not the builder's.

pip evaluates environment markers against the Python it runs under, and ``--python-version`` doesn't
change that. PyGithub 2.11.0 requires ``typing-extensions>=4.5.0; python_version < "3.13"``, so pip
on Python 3.13 or newer left typing-extensions out of a python3.12 package, and the function failed
at import with ``No module named 'typing_extensions'``. package.sh now runs pip under a standard
(GIL-enabled) CPython of the target version, found as ``python3`` or ``python<version>``, or fails.

Each test puts a directory of wrapper scripts first on ``PATH`` to choose what ``scripts/package.sh``
finds: ``python3`` and ``python<version>`` are interpreters the test chooses, or hidden. uv makes the
interpreters, as virtualenvs. The script tests run ``package.sh`` directly and need no AWS; the PyGithub
ones need PyPI, the others install wheels the test makes. The deploy test builds through
``terraform apply`` and invokes the function on the python3.12 runtime.
"""

import base64
import hashlib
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

# The runtime most tests package for. PyGithub's marker includes typing-extensions on it.
TARGET_RUNTIME = "python3.12"
TARGET_VERSION = (3, 12)

# How long one package.sh run may take: it downloads wheels from PyPI.
PACKAGE_TIMEOUT_SECONDS = 600

# Interpreters the tests make, by the name the tests use: uv's Python request and whether it has pip.
VIRTUALENVS = {
    "cpython3.12": ("cpython@3.12", True),
    "cpython3.12-without-pip": ("cpython@3.12", False),
    "cpython3.13": ("cpython@3.13", True),
    "cpython3.13t": ("cpython3.13t", True),
    "pypy3.12": ("pypy@3.12", True),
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
    def full_version(self) -> str:
        """
        The interpreter's version, as the ``python_full_version`` marker sees it.

        :raise subprocess.CalledProcessError: If the interpreter doesn't run
        """
        return self._run("import platform; print(platform.python_version())")

    @property
    def version(self) -> Tuple[int, int]:
        """
        The interpreter's major and minor version.

        :raise subprocess.CalledProcessError: If the interpreter doesn't run
        """
        major, minor = self._run(
            "import sys; print('%d.%d' % sys.version_info[:2])"
        ).split(".")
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

    # --- Private methods ---

    def _run(self, code: str) -> str:
        """
        Run Python code with the interpreter.

        :param str code: Code to run
        :return: What the code printed, stripped
        :rtype: str
        :raise subprocess.CalledProcessError: If the interpreter doesn't run
        """
        return subprocess.run(
            [self._executable, "-c", code],
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()


class Virtualenvs:
    """
    Virtualenvs made with uv, which downloads the Python one needs when the host doesn't have it.

    :param str uv: Path to uv
    :param Path directory: Directory for the virtualenvs
    """

    def __init__(self, uv: str, directory: Path):
        self._uv = uv
        self._directory = directory
        self._interpreters: Dict[str, Interpreter] = {}

    # --- Public methods ---

    def get(self, name: str) -> Interpreter:
        """
        The interpreter of a ``VIRTUALENVS`` entry, making its virtualenv the first time.

        :param str name: Key of ``VIRTUALENVS``
        :return: The virtualenv's interpreter
        :rtype: Interpreter
        """
        if name not in self._interpreters:
            request, with_pip = VIRTUALENVS[name]
            directory = self._directory / name
            command = [self._uv, "venv", "--python", request, str(directory)]
            if with_pip:
                command.insert(2, "--seed")
            subprocess.run(command, check=True)
            self._interpreters[name] = Interpreter(str(directory / "bin" / "python"))
        return self._interpreters[name]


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
        self._script(name, f'echo "{name}: hidden by the test" >&2\nexit 127')

    def provide(self, name: str, executable: Optional[str]) -> None:
        """
        Make ``name`` run ``executable``, or hide it when ``executable`` is None.

        :param str name: Command package.sh runs
        :param str executable: Program that runs instead, or None
        """
        if executable is None:
            self.hide(name)
        else:
            self._script(name, f'exec {shlex.quote(executable)} "$@"')

    # --- Private methods ---

    def _script(self, name: str, body: str) -> None:
        """
        Make ``name`` a shell script.

        :param str name: Command package.sh runs
        :param str body: Script body, after the ``#!/bin/sh`` line
        """
        wrapper = self._directory / name
        wrapper.write_text(f"#!/bin/sh\n{body}\n")
        wrapper.chmod(0o755)


class Wheelhouse:
    """
    A directory of wheels the test makes, for pip to install from instead of PyPI.

    :param Path directory: Directory for the wheels; created if missing
    """

    def __init__(self, directory: Path):
        self._directory = directory
        self._directory.mkdir(parents=True, exist_ok=True)

    # --- Public methods ---

    def add(self, name: str, tag: str, version: str = "1.0") -> None:
        """
        Make a wheel of a one-module distribution.

        :param str name: Distribution and module name: lowercase letters, digits and underscores
        :param str tag: Wheel tag; the platform part may be a compressed set, such as
            ``cp312-cp312-manylinux_2_17_x86_64.manylinux2014_x86_64``
        :param str version: Distribution version
        """
        python_tag, abi_tag, platform_tags = tag.split("-")
        dist_info = f"{name}-{version}.dist-info"
        wheel_metadata = [
            "Wheel-Version: 1.0",
            "Generator: tests/test_target_python.py",
            f"Root-Is-Purelib: {'true' if platform_tags == 'any' else 'false'}",
        ] + [f"Tag: {python_tag}-{abi_tag}-{p}" for p in platform_tags.split(".")]
        files = {
            f"{name}/__init__.py": f"WHEEL_TAG = {tag!r}\n",
            f"{dist_info}/METADATA": f"Metadata-Version: 2.1\nName: {name}\nVersion: {version}\n",
            f"{dist_info}/WHEEL": "\n".join(wheel_metadata) + "\n",
        }
        record = []
        for path, content in files.items():
            digest = hashlib.sha256(content.encode()).digest()
            encoded = base64.urlsafe_b64encode(digest).rstrip(b"=").decode()
            record.append(f"{path},sha256={encoded},{len(content.encode())}")
        record.append(f"{dist_info}/RECORD,,")
        files[f"{dist_info}/RECORD"] = "\n".join(record) + "\n"

        with zipfile.ZipFile(
            self._directory / f"{name}-{version}-{tag}.whl", "w"
        ) as wheel:
            for path, content in files.items():
                wheel.writestr(path, content)

    def requirements(self, path: Path, requirements: List[str]) -> Path:
        """
        Write a requirements file that installs from this wheelhouse only.

        :param Path path: Requirements file to write
        :param list requirements: Requirement lines
        :return: ``path``
        :rtype: Path
        """
        lines = ["--no-index", f"--find-links {self._directory}"] + requirements
        path.write_text("\n".join(lines) + "\n")
        return path


class PackageBuild:
    """
    One run of ``scripts/package.sh``, with the arguments the module's ``null_resource`` passes.

    :param Path work_dir: Directory for the build directory and the zip
    :param Path source_dir: Lambda source directory
    :param Path requirements_file: Requirements file to install
    :param str runtime: Lambda runtime to package for
    """

    def __init__(
        self,
        work_dir: Path,
        source_dir: Path,
        requirements_file: Path,
        runtime: str = TARGET_RUNTIME,
    ):
        self._build_dir = work_dir / "build"
        self._zip_path = work_dir / "package.zip"
        self._source_dir = source_dir
        self._requirements_file = requirements_file
        self._runtime = runtime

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
        Run package.sh.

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
                self._runtime,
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


@pytest.fixture(name="virtualenvs", scope="session")
def fixture_virtualenvs(tmp_path_factory: pytest.TempPathFactory) -> Virtualenvs:
    """
    The interpreters in ``VIRTUALENVS``, made with the uv on PATH; ``make bootstrap`` installs it.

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


@pytest.fixture(name="interpreters")
def fixture_interpreters(
    newer_python: Interpreter, virtualenvs: Virtualenvs
) -> Dict[str, Any]:
    """
    Interpreters by the names tests use: "newer", or a key of ``VIRTUALENVS``.

    :param Interpreter newer_python: Python newer than the target
    :param Virtualenvs virtualenvs: Virtualenvs the tests make
    :return: A mapping that makes a virtualenv when a test first looks it up
    :rtype: dict
    """

    class _Interpreters(dict):
        def __missing__(self, name: str) -> Interpreter:
            return virtualenvs.get(name)

    return _Interpreters(newer=newer_python)


def host_tools(
    directory: Path,
    interpreters: Dict[str, Any],
    runtime: str,
    python3: Optional[str],
    target_python: Optional[str],
) -> HostTools:
    """
    Wrapper scripts for ``python3`` and ``python<version>`` of ``runtime``.

    :param Path directory: Directory for the wrappers
    :param dict interpreters: The ``interpreters`` fixture
    :param str runtime: Lambda runtime, such as python3.12
    :param str python3: Name of the interpreter ``python3`` runs, or None to hide it
    :param str target_python: Name of the interpreter ``python<version>`` runs, or None to hide it
    :return: The wrappers
    :rtype: HostTools
    """
    tools = HostTools(directory)
    for command, name in (("python3", python3), (runtime, target_python)):
        tools.provide(command, None if name is None else interpreters[name].executable)
    return tools


class TestTargetPython:
    """Dependencies are installed for python_version, whichever Python runs terraform apply (issue #43)."""

    @pytest.mark.parametrize(
        "python3, python312, pip_python",
        [("cpython3.12", None, "python3"), ("newer", "cpython3.12", "python3.12")],
        ids=["python3", "python3.12"],
    )
    def test_package_has_target_dependencies(
        self,
        python3: str,
        python312: Optional[str],
        pip_python: str,
        interpreters: Dict[str, Any],
        fixtures_dir: Path,
        tmp_path: Path,
    ) -> None:
        """
        Test that the python3.12 package has typing-extensions, whichever interpreter runs pip.

        - python3: python3 is CPython 3.12, as on a host that built correct packages before the fix;
          package.sh runs the same pip command as before.
        - python3.12: python3 is newer, and python3.12 is CPython 3.12 with pip.

        :param str python3: Interpreter python3 runs
        :param str python312: Interpreter python3.12 runs, or None to hide it
        :param str pip_python: The command package.sh must run pip under
        :param dict interpreters: Interpreters by name
        :param Path fixtures_dir: Path to Lambda fixtures
        :param Path tmp_path: Per-test temporary directory
        """
        tools = host_tools(
            tmp_path / "bin", interpreters, TARGET_RUNTIME, python3, python312
        )
        source_dir = fixtures_dir / "lambda_with_marker_deps"
        build = PackageBuild(tmp_path, source_dir, source_dir / "requirements.txt")

        result = build.run(tools.path)

        assert result.returncode == 0, result.stdout + result.stderr
        assert "github/__init__.py" in build.names
        assert (
            "typing_extensions.py" in build.names
        ), "no typing-extensions in the package"
        assert (
            f"Installing with {pip_python} -m pip (CPython 3.12)" in result.stdout
        ), result.stdout

    @pytest.mark.parametrize(
        "runtime, python3, target_python, pip_python",
        [
            ("python3.12", "newer", "cpython3.12", "python3.12"),
            ("python3.13", "cpython3.12", "cpython3.13", "python3.13"),
            ("python3.12", "cpython3.12", None, "python3"),
        ],
        ids=["3.12-under-newer", "3.13-under-3.12", "3.12-under-3.12"],
    )
    def test_markers_follow_target_python(
        self,
        runtime: str,
        python3: str,
        target_python: Optional[str],
        pip_python: str,
        interpreters: Dict[str, Any],
        fixtures_dir: Path,
        tmp_path: Path,
    ) -> None:
        """
        Test that version markers, down to the patch version, are evaluated for the target Python.

        Each requirement's marker compares the version with the target interpreter's, by minor
        version (``python_version``) and by patch version (``python_full_version``): the package has
        the requirements whose marker matches and none of the others. The python3 the build runs
        with is newer than the target, older than the target, or the target itself.

        :param str runtime: Lambda runtime to package for
        :param str python3: Interpreter python3 runs
        :param str target_python: Interpreter python<version> runs, or None to hide it
        :param str pip_python: The command package.sh must run pip under
        :param dict interpreters: Interpreters by name
        :param Path fixtures_dir: Path to Lambda fixtures
        :param Path tmp_path: Per-test temporary directory
        """
        tools = host_tools(
            tmp_path / "bin", interpreters, runtime, python3, target_python
        )
        target = interpreters[target_python or python3]
        minor_version = "%d.%d" % target.version
        assert f"python{minor_version}" == runtime
        full_version = target.full_version
        wheelhouse = Wheelhouse(tmp_path / "wheelhouse")
        names = [
            "for_target_minor",
            "for_other_minor",
            "for_target_patch",
            "for_other_patch",
        ]
        for name in names:
            wheelhouse.add(name, "py3-none-any")
        requirements = wheelhouse.requirements(
            tmp_path / "requirements.txt",
            [
                f'for_target_minor; python_version == "{minor_version}"',
                f'for_other_minor; python_version != "{minor_version}"',
                f'for_target_patch; python_full_version == "{full_version}"',
                f'for_other_patch; python_full_version != "{full_version}"',
            ],
        )
        build = PackageBuild(
            tmp_path, fixtures_dir / "simple_lambda", requirements, runtime
        )

        result = build.run(tools.path)

        assert result.returncode == 0, result.stdout + result.stderr
        packaged = {name for name in names if f"{name}/__init__.py" in build.names}
        assert packaged == {
            "for_target_minor",
            "for_target_patch",
        }, f"target is Python {full_version}"
        assert (
            f"Installing with {pip_python} -m pip (CPython {minor_version})"
            in result.stdout
        ), result.stdout

    @pytest.mark.parametrize("architecture", ["x86_64", "arm64"], ids=["x86", "arm64"])
    @pytest.mark.parametrize(
        "platforms, expected",
        [
            (["manylinux_2_28_{arch}"], "manylinux_2_28_{arch}"),
            (
                ["manylinux_2_17_{arch}.manylinux2014_{arch}"],
                "manylinux_2_17_{arch}.manylinux2014_{arch}",
            ),
            (
                ["manylinux_2_28_{arch}", "manylinux_2_17_{arch}.manylinux2014_{arch}"],
                "manylinux_2_28_{arch}",
            ),
            (
                ["manylinux_2_27_{arch}", "manylinux_2_17_{arch}.manylinux2014_{arch}"],
                "manylinux_2_17_{arch}.manylinux2014_{arch}",
            ),
            (["linux_{arch}"], None),
            (["manylinux_2_31_{arch}"], None),
        ],
        ids=["2_28", "2_17", "2_28-over-2_17", "2_17-over-2_27", "linux", "2_31"],
    )
    @pytest.mark.parametrize(
        "python3, python312",
        [("cpython3.12", None), ("newer", "cpython3.12")],
        ids=["python3", "python3.12"],
    )
    def test_wheel_ladder(
        self,
        python3: str,
        python312: Optional[str],
        platforms: List[str],
        expected: Optional[str],
        architecture: str,
        interpreters: Dict[str, Any],
        fixtures_dir: Path,
        tmp_path: Path,
    ) -> None:
        """
        Test that package.sh installs only wheels on the manylinux ladder, preferring 2_28 to 2_17.

        The ladder is manylinux_2_28, then manylinux_2_17 (manylinux2014): wheels for the Lambda
        runtime's glibc whose tags package.sh names. A plain ``linux_<arch>`` wheel promises no glibc
        compatibility, and a ``manylinux_2_31`` one needs a newer glibc than the ladder's floors, so a
        release with only those fails the build. A ``manylinux_2_27`` wheel isn't on the ladder either:
        with a 2_17 one beside it, the 2_17 one is installed. pip runs under python3 or python3.12:
        the ladder is the same.

        :param str python3: Interpreter python3 runs
        :param str python312: Interpreter python3.12 runs, or None to hide it
        :param list platforms: Platform tags of the wheels the release has, ``{arch}`` for the architecture
        :param str expected: Platform tag of the wheel to install, or None for a failed build
        :param str architecture: Lambda architecture
        :param dict interpreters: Interpreters by name
        :param Path fixtures_dir: Path to Lambda fixtures
        :param Path tmp_path: Per-test temporary directory
        """
        arch = "aarch64" if architecture == "arm64" else architecture
        tools = host_tools(
            tmp_path / "bin", interpreters, TARGET_RUNTIME, python3, python312
        )
        wheelhouse = Wheelhouse(tmp_path / "wheelhouse")
        for platform_tags in platforms:
            wheelhouse.add("native", f"cp312-cp312-{platform_tags.format(arch=arch)}")
        requirements = wheelhouse.requirements(
            tmp_path / "requirements.txt", ["native==1.0"]
        )
        build = PackageBuild(tmp_path, fixtures_dir / "simple_lambda", requirements)

        result = build.run(tools.path, architecture)

        if expected is None:
            assert result.returncode != 0, result.stdout
            assert not build.zip_path.exists()
        else:
            assert result.returncode == 0, result.stdout + result.stderr
            expected_tags = sorted(
                f"cp312-cp312-{p}" for p in expected.format(arch=arch).split(".")
            )
            assert build.wheels == {"native-1.0.dist-info": expected_tags}

    @pytest.mark.parametrize(
        "runtime, python3, target_python, expected_python3, expected_target_python",
        [
            ("python3.12", "newer", None, None, "not found"),
            (
                "python3.12",
                "newer",
                "cpython3.12-without-pip",
                None,
                "CPython 3.12 without pip",
            ),
            ("python3.12", "newer", "pypy3.12", None, "PyPy 3.12 with pip"),
            (
                "python3.13",
                "cpython3.12",
                "cpython3.13t",
                "CPython 3.12 with pip",
                "free-threaded CPython 3.13 with pip",
            ),
            (
                "python3.13",
                "cpython3.13t",
                None,
                "free-threaded CPython 3.13 with pip",
                "not found",
            ),
        ],
        ids=[
            "python3.12-missing",
            "python3.12-without-pip",
            "python3.12-is-pypy",
            "python3.13-is-free-threaded",
            "python3-is-free-threaded",
        ],
    )
    def test_package_fails_without_target_python(
        self,
        runtime: str,
        python3: str,
        target_python: Optional[str],
        expected_python3: Optional[str],
        expected_target_python: str,
        interpreters: Dict[str, Any],
        newer_python: Interpreter,
        fixtures_dir: Path,
        tmp_path: Path,
    ) -> None:
        """
        Test that a host without a standard CPython of the target version, with pip, fails the build.

        The build fails before pip runs, with what the host has and what it needs, and writes no zip.
        The requirements are pure-Python wheels that every one of these hosts can install, so only
        that check fails the build. Without it, each host builds a package that may not be the
        runtime's: uv, on PATH in every case, resolves for Python 3.12.0; PyPy evaluates
        ``implementation_name == "cpython"`` as false; and free-threaded CPython selects ``cp313t``
        wheels.

        :param str runtime: Lambda runtime to package for
        :param str python3: Interpreter python3 runs
        :param str target_python: Interpreter python<version> runs, or None to hide it
        :param str expected_python3: How the error describes python3; None for the newer Python
        :param str expected_target_python: How the error describes python<version>
        :param dict interpreters: Interpreters by name
        :param Interpreter newer_python: Python newer than the target
        :param Path fixtures_dir: Path to Lambda fixtures
        :param Path tmp_path: Per-test temporary directory
        """
        tools = host_tools(
            tmp_path / "bin", interpreters, runtime, python3, target_python
        )
        assert shutil.which("uv", path=tools.path), "uv isn't on PATH"
        wheelhouse = Wheelhouse(tmp_path / "wheelhouse")
        wheelhouse.add("for_cpython", "py3-none-any")
        wheelhouse.add("for_any", "py3-none-any")
        requirements = wheelhouse.requirements(
            tmp_path / "requirements.txt",
            ['for_cpython; implementation_name == "cpython"', "for_any"],
        )
        build = PackageBuild(
            tmp_path, fixtures_dir / "simple_lambda", requirements, runtime
        )

        result = build.run(tools.path)

        assert result.returncode != 0, result.stdout
        assert (
            f"Cannot install the dependencies for the {runtime} runtime"
            in result.stderr
        ), result.stderr
        if expected_python3 is None:
            expected_python3 = "CPython %d.%d with pip" % newer_python.version
        assert f"  - python3: {expected_python3}\n" in result.stderr, result.stderr
        assert (
            f"  - {runtime}: {expected_target_python}\n" in result.stderr
        ), result.stderr
        assert f"  - uv python install {runtime[len('python'):]}, " in result.stderr
        assert not build.zip_path.exists()

    @pytest.mark.parametrize("architecture", ["x86_64", "arm64"], ids=["x86", "arm64"])
    def test_function_imports_on_target_runtime(
        self,
        architecture: str,
        interpreters: Dict[str, Any],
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
        ``Runtime.ImportModuleError: No module named 'typing_extensions'``. python3 is newer than
        Python 3.12, and python3.12 is CPython 3.12 with pip.

        :param str architecture: Lambda architecture
        :param dict interpreters: Interpreters by name
        :param Path test_module_dir: Temporary test module directory
        :param Path fixtures_dir: Path to Lambda fixtures
        :param str aws_region: AWS region to deploy to
        :param lambda_client: Boto3 Lambda client fixture
        :param bool keep_after: Whether to keep resources after test
        :param str test_role_arn: IAM role ARN for testing
        :param monkeypatch: Pytest monkeypatch fixture, to set PATH for terraform
        :param Path tmp_path: Per-test temporary directory
        """
        tools = host_tools(
            tmp_path / "bin", interpreters, TARGET_RUNTIME, "newer", "cpython3.12"
        )
        # terraform runs package.sh with the environment pytest_infrahouse runs terraform with: ours.
        monkeypatch.setenv("PATH", tools.path)
        function_name = f"test-marker-deps-python312-{architecture.replace('_', '')}"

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
                "SUCCESS: %s package built under Python %d.%d on %s imports PyGithub %s with typing-extensions %s",
                TARGET_RUNTIME,
                *interpreters["newer"].version,
                architecture,
                body["pygithub_version"],
                body["typing_extensions_version"],
            )

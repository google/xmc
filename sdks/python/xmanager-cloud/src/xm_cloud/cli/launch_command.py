# Copyright 2026 Google LLC
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#      http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.
"""`xmc launch` subcommand (ported from https://github.com/google-deepmind/xmanager/blob/main/xmanager/cli/cli.py)."""

from __future__ import annotations

import contextlib
import importlib
import importlib.util
import os
import stat
import subprocess
import sys
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass
from types import ModuleType
from typing import Any, TextIO

from xm_cloud.cli import arg_parsing, terminal_text

_DEFAULT_BAZEL_COMMAND = "bazel"
_HELP_FLAGS = frozenset({"-h", "--help"})
_BAZEL_CMD_FLAGS = frozenset({"--xm_bazel_command", "--xm-bazel-command"})
_USAGE = (
    "usage: xmc launch [--xm_bazel_command COMMAND] <script_or_bazel_target> [args ...]\n"
    "\n"
    "Launches an XManager experiment from a Python script or Bazel binary target.\n"
    "\n"
    "options:\n"
    "  -h, --help                  show this help message and exit\n"
    "  --xm_bazel_command COMMAND  Bazel executable for // or : targets (default: bazel)\n"
    "\n"
    "examples:\n"
    "  xmc launch launch.py -- --lr=0.01\n"
    "  xmc launch //path/to:launcher -c opt -- --lr=0.01\n"
)


@dataclass(frozen=True)
class _ParsedLaunchArgs:
    """Parsed arguments for `xmc launch`."""

    target: str
    tail_argv: tuple[str, ...]
    bazel_command: str = _DEFAULT_BAZEL_COMMAND


def _consume_bazel_command_flag(
    argv: Sequence[str], idx: int, err: TextIO
) -> tuple[str, int] | int | None:
    """Parses `--xm_bazel_command` / `--xm-bazel-command` at `argv[idx]` if present."""
    token = argv[idx]
    for flag in _BAZEL_CMD_FLAGS:
        if token == flag:
            if idx + 1 >= len(argv) or not argv[idx + 1].strip():
                terminal_text.write(err, f"xmc launch: error: {flag} requires a value\n{_USAGE}")
                return 2
            return argv[idx + 1], idx + 2
        prefix = f"{flag}="
        if token.startswith(prefix):
            value = token[len(prefix) :]
            if not value.strip():
                terminal_text.write(err, f"xmc launch: error: {flag} requires a value\n{_USAGE}")
                return 2
            return value, idx + 1
    return None


def _extract_tail_bazel_command(
    tail_argv: Sequence[str], default_cmd: str, err: TextIO
) -> tuple[str, tuple[str, ...]] | int:
    """Extracts `--xm_bazel_command` from `tail_argv` before `--`, matching upstream."""
    bazel_cmd, idx = default_cmd, 0
    kept: list[str] = []
    while idx < len(tail_argv):
        if tail_argv[idx] == "--":
            kept.extend(tail_argv[idx:])
            break
        parsed = _consume_bazel_command_flag(tail_argv, idx, err)
        if isinstance(parsed, int):
            return parsed
        if parsed is not None:
            bazel_cmd, idx = parsed
            continue
        kept.append(tail_argv[idx])
        idx += 1
    return bazel_cmd, tuple(kept)


def _parse_launch_argv(argv: Sequence[str], out: TextIO, err: TextIO) -> _ParsedLaunchArgs | int:
    """Parses `xmc launch` options before `--`, leaving `<target>` and script args intact."""
    bazel_command, idx, saw_separator = _DEFAULT_BAZEL_COMMAND, 0, False
    while idx < len(argv):
        token = argv[idx]
        if token in _HELP_FLAGS:
            terminal_text.write(out, _USAGE)
            return 0
        if token == "--":
            saw_separator = True
            idx += 1
            break
        parsed_bazel = _consume_bazel_command_flag(argv, idx, err)
        if isinstance(parsed_bazel, int):
            return parsed_bazel
        if parsed_bazel is not None:
            bazel_command, idx = parsed_bazel
            continue
        if token.startswith("-"):
            terminal_text.write(err, f"xmc launch: error: unrecognized option {token!r}\n{_USAGE}")
            return 2
        break

    if idx >= len(argv):
        terminal_text.write(
            err, f"xmc launch: error: please specify a launch script or Bazel target\n{_USAGE}"
        )
        return 2

    target, rest = argv[idx], argv[idx + 1 :]
    tail_argv: tuple[str, ...] = tuple(rest)
    if not saw_separator:
        extracted = _extract_tail_bazel_command(rest, bazel_command, err)
        if isinstance(extracted, int):
            return extracted
        bazel_command, tail_argv = extracted
    return _ParsedLaunchArgs(target=target, tail_argv=tail_argv, bazel_command=bazel_command)


def _split_bazel_args(
    parsed: _ParsedLaunchArgs, err: TextIO
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """Splits `parsed.tail_argv` into `(bazel_flags, script_args)` on `--`."""
    tail_argv = parsed.tail_argv
    if "--" in tail_argv:
        sep = tail_argv.index("--")
        return tail_argv[:sep], tail_argv[sep + 1 :]
    if tail_argv:
        terminal_text.write(
            err,
            f'xmc launch: warning: no "--" separator found; passing {list(tail_argv)} '
            f"as Bazel flags. To pass flags to {parsed.target}, use: "
            f"xmc launch {parsed.target} -- {' '.join(tail_argv)}\n",
        )
        err.flush()
    return tail_argv, ()


def _launch_bazel_target(
    parsed: _ParsedLaunchArgs,
    err: TextIO,
    subprocess_run: Callable[..., subprocess.CompletedProcess[Any]],
) -> int:
    """Builds and runs a Bazel binary target via `bazel run`."""
    bazel_flags, script_args = _split_bazel_args(parsed, err)
    cmd = [
        parsed.bazel_command,
        "run",
        *bazel_flags,
        parsed.target,
        "--",
        f"--xm_launch_script={parsed.target}",
        *script_args,
    ]
    try:
        return int(subprocess_run(cmd, check=False).returncode)
    except FileNotFoundError as exc:
        terminal_text.write(
            err,
            f"xmc launch: error: Bazel executable {parsed.bazel_command!r} is not installed "
            f"or not on PATH (install Bazel or pass --xm_bazel_command): {exc}\n",
        )
        return 127
    except (OSError, ValueError) as exc:
        terminal_text.write(
            err, f"xmc launch: error: failed to run {parsed.bazel_command!r}: {exc}\n"
        )
        return 1


def _validate_script_path(launch_script: str, err: TextIO) -> str | None:
    """Validates `launch_script` is a readable regular file and returns its absolute path."""
    try:
        st = os.stat(launch_script)
    except FileNotFoundError:
        terminal_text.write(err, f"xmc launch: error: file not found: {launch_script}\n")
        return None
    except (OSError, ValueError) as exc:
        terminal_text.write(
            err, f"xmc launch: error: cannot access launch script {launch_script!r}: {exc}\n"
        )
        return None
    reason: str | None = None
    if stat.S_ISDIR(st.st_mode):
        reason = "launch script is a directory"
    elif not stat.S_ISREG(st.st_mode):
        reason = "launch script is not a regular file"
    elif not os.access(launch_script, os.R_OK):
        reason = "launch script is not readable"
    if reason is not None:
        terminal_text.write(err, f"xmc launch: error: {reason}: {launch_script}\n")
        return None
    return os.path.abspath(launch_script)


@contextlib.contextmanager
def _script_import_context(script_dir: str) -> Iterator[None]:
    """Keeps `script_dir` on `sys.path` during script loading and `main()` execution."""
    sys.path.insert(0, script_dir)
    try:
        yield
    finally:
        if sys.path and sys.path[0] == script_dir:
            sys.path.pop(0)
        elif script_dir in sys.path:
            sys.path.remove(script_dir)


def _unique_module_name(abs_path: str) -> str:
    """Returns a module name for `abs_path` that does not collide with `sys.modules`."""
    stem, _ = os.path.splitext(os.path.basename(abs_path))
    base = stem or "_xmc_launch_script"
    if base not in sys.modules:
        return base
    suffix = 0
    while (candidate := f"_xmc_launch_{base}_{suffix}") in sys.modules:
        suffix += 1
    return candidate


@contextlib.contextmanager
def _loaded_script_module(abs_path: str) -> Iterator[ModuleType]:
    """Loads `abs_path`, registers it in `sys.modules`, and cleans up on exit."""
    module_name = _unique_module_name(abs_path)
    spec = importlib.util.spec_from_file_location(module_name, abs_path)
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot load Python module from {abs_path!r}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    try:
        spec.loader.exec_module(module)
        yield module
    finally:
        if sys.modules.get(module_name) is module:
            del sys.modules[module_name]


def _load_absl_runner() -> tuple[Callable[..., Any], Any]:
    """Lazily imports `(absl.app.run, absl.flags)`."""
    return importlib.import_module("absl.app").run, importlib.import_module("absl.flags")


def _ensure_launch_script_flag(absl_flags: Any) -> None:
    """Registers `--xm_launch_script` if the script did not already define it."""
    if "xm_launch_script" not in absl_flags.FLAGS:
        absl_flags.DEFINE_string(
            "xm_launch_script",
            None,
            "Path or Bazel target of the launch script invoked by `xmc launch`.",
        )


def _build_script_argv(launch_script: str, tail_argv: tuple[str, ...]) -> list[str]:
    """Strips a single leading `--` and prepends `--xm_launch_script=<launch_script>`."""
    script_args = tail_argv[1:] if tail_argv and tail_argv[0] == "--" else tail_argv
    return [launch_script, f"--xm_launch_script={launch_script}", *script_args]


def _launch_python_script(
    parsed: _ParsedLaunchArgs,
    err: TextIO,
    absl_loader: Callable[[], tuple[Callable[..., Any], Any]],
) -> int:
    """Loads and executes a Python launch script via `absl.app.run`."""
    abs_path = _validate_script_path(parsed.target, err)
    if abs_path is None:
        return 1
    try:
        app_run, absl_flags = absl_loader()
    except ModuleNotFoundError:
        terminal_text.write(
            err,
            "xmc launch: error: absl-py is required to run Python launch scripts "
            "(install with `pip install absl-py`)\n",
        )
        return 1
    with _script_import_context(os.path.dirname(abs_path)):
        try:
            with _loaded_script_module(abs_path) as module:
                entry = getattr(module, "main", None)
                if not callable(entry):
                    terminal_text.write(
                        err,
                        f"xmc launch: error: launch script {parsed.target!r} "
                        "defines no callable `main`\n",
                    )
                    return 1
                _ensure_launch_script_flag(absl_flags)
                try:
                    app_run(entry, argv=_build_script_argv(parsed.target, parsed.tail_argv))
                except SystemExit as exc:
                    return arg_parsing.exit_code(exc, err)
                return 0
        except ImportError as exc:
            if f"cannot load Python module from {abs_path!r}" in str(exc):
                terminal_text.write(err, f"xmc launch: error: {exc}\n")
                return 1
            raise


def run_launch(
    argv: Sequence[str],
    out: TextIO | None = None,
    err: TextIO | None = None,
    *,
    subprocess_run: Callable[..., subprocess.CompletedProcess[Any]] = subprocess.run,
    absl_loader: Callable[[], tuple[Callable[..., Any], Any]] = _load_absl_runner,
) -> int:
    """Launches an experiment from a Python script or Bazel binary target.

    Args:
        argv: Arguments after `launch`.
        out: Standard output stream. Defaults to `sys.stdout`.
        err: Standard error stream. Defaults to `sys.stderr`.
        subprocess_run: Subprocess runner callable (injectable for tests).
        absl_loader: Callable returning `(absl.app.run, absl.flags)`.

    Returns:
        0 on success, 2 on usage error, Bazel/script exit code, or 1/127 on error.

    Raises:
        OSError: If writing `out`/`err` fails or the launched script raises `OSError`.
        Exception: Any uncaught exception from the launched Python script propagates.
    """
    out = sys.stdout if out is None else out
    err = sys.stderr if err is None else err
    parsed = _parse_launch_argv(argv, out, err)
    if isinstance(parsed, int):
        return parsed
    if parsed.target.startswith(("//", ":")):
        return _launch_bazel_target(parsed, err, subprocess_run)
    return _launch_python_script(parsed, err, absl_loader)

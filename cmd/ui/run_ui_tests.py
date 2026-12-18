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
"""Bazel test runner for Angular UI unit tests."""

import os
import shlex
import subprocess
import sys
from types import ModuleType

pwd: ModuleType | None
try:
    import pwd as _pwd

    pwd = _pwd
except ImportError:
    pwd = None

# Installs UI dependencies and Playwright Chromium matching .github/actions/run-ui-tests.
SETUP_UI_COMMAND = "npm ci --prefer-offline --no-audit && npx playwright install chromium"


def default_playwright_browsers_path(user_home: str, platform: str | None = None) -> str:
    """Returns Playwright's default host browser cache directory for user_home.

    Args:
        user_home: Real host home directory resolved from passwd or environment.
        platform: Target `sys.platform` value; defaults to runtime `sys.platform`.

    Returns:
        Absolute path to Playwright's default browser cache directory.
    """
    resolved_platform = sys.platform if platform is None else platform
    if resolved_platform == "darwin":
        return os.path.join(user_home, "Library", "Caches", "ms-playwright")
    if resolved_platform == "win32":
        local_app_data = os.environ.get("LOCALAPPDATA")
        if local_app_data:
            return os.path.join(local_app_data, "ms-playwright")
        return os.path.join(user_home, "AppData", "Local", "ms-playwright")
    return os.path.join(user_home, ".cache", "ms-playwright")


def missing_dependencies_error(ui_dir: str) -> str | None:
    """Returns why `npx ng test` cannot run in ui_dir, or None if the Angular CLI is installed.

    Without this check, a checkout that never ran `npm ci` (e.g. a fresh git worktree) fails
    with an opaque npx error instead of the command that fixes it.

    Args:
        ui_dir: Physical path to the `cmd/ui` directory.

    Returns:
        An actionable error message string when Angular CLI is missing, or None if installed.
    """
    if os.path.exists(os.path.join(ui_dir, "node_modules", ".bin", "ng")):
        return None
    return (
        f"The UI dependencies are not installed: {ui_dir}/node_modules/.bin/ng is missing. "
        f"Run `cd {ui_dir} && {SETUP_UI_COMMAND}`, then re-run the UI tests."
    )


def _resolve_user_home() -> str | None:
    """Returns the real host user's absolute home directory, or None if unavailable."""
    if pwd is not None and hasattr(os, "getuid"):
        try:
            pw_dir = pwd.getpwuid(os.getuid()).pw_dir
        except (KeyError, OSError):
            pw_dir = ""
        if pw_dir and os.path.isabs(pw_dir):
            return pw_dir
    expanded = os.path.expanduser("~")
    return expanded if os.path.isabs(expanded) else None


def _build_test_env(user_home: str | None) -> dict[str, str]:
    """Builds subprocess env with ~/.local/bin on PATH and host Playwright cache."""
    env = dict(os.environ)
    if not user_home or not os.path.isabs(user_home):
        return env
    local_bin = os.path.join(user_home, ".local", "bin")
    current_path = env.get("PATH", "")
    if local_bin not in current_path.split(os.pathsep):
        env["PATH"] = f"{local_bin}{os.pathsep}{current_path}" if current_path else local_bin
    if not env.get("PLAYWRIGHT_BROWSERS_PATH"):
        env["PLAYWRIGHT_BROWSERS_PATH"] = default_playwright_browsers_path(user_home)
    return env


def main() -> None:
    """Runs Angular UI unit tests in physical directory."""
    real_ui_dir = os.path.dirname(os.path.realpath(__file__))
    if error := missing_dependencies_error(real_ui_dir):
        print(error, file=sys.stderr)
        sys.exit(1)

    user_home = _resolve_user_home()
    env = _build_test_env(user_home)

    nvm_sh = os.path.join(user_home, ".nvm", "nvm.sh") if user_home else None
    if nvm_sh and os.path.exists(nvm_sh):
        cmd_args = ["bash", "-c", f"source {shlex.quote(nvm_sh)} && npx ng test --watch=false"]
    else:
        cmd_args = ["npx", "ng", "test", "--watch=false"]

    print(f"Executing Angular tests in physical workspace: {real_ui_dir}")
    try:
        res = subprocess.run(cmd_args, cwd=real_ui_dir, env=env, check=False)
    except OSError as exc:
        print(f"Failed to execute {cmd_args[0]!r}: {exc}", file=sys.stderr)
        sys.exit(1)
    sys.exit(res.returncode)


if __name__ == "__main__":
    main()

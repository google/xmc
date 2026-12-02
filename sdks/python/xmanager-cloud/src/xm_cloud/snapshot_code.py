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
"""Utilities for pushing experiment code snapshots to git."""

from __future__ import annotations

import dataclasses
import logging
import os
import stat
import sys
import urllib.parse

import git
import psutil

_LOGGER = logging.getLogger(__name__)
_SHELL_NAMES = frozenset({"bash", "fish", "zsh"})
_MAX_LAUNCH_SCRIPT_BYTES = 1 << 20


@dataclasses.dataclass(frozen=True)
class RepoStateSnapshot:
    """Snapshot metadata for a pushed git repository state."""

    commit_hash: str | None = None
    commit_url: str | None = None
    repo_root: str | None = None


@dataclasses.dataclass(frozen=True)
class LaunchScriptSnapshot:
    """Snapshot metadata and source text of an experiment launch script."""

    launch_script_path: str | None = None
    launch_script_url: str | None = None
    launch_script_content: str | None = None


def _strip_url_credentials(url: str) -> str | None:
    """Removes embedded userinfo from HTTP(S) URLs so secrets are not leaked."""
    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme not in {"http", "https"} or (
        parsed.username is None and parsed.password is None
    ):
        return url
    try:
        port = parsed.port
    except ValueError:
        return None
    host = parsed.hostname or ""
    if ":" in host:
        host = f"[{host}]"
    netloc = f"{host}:{port}" if port is not None else host
    return urllib.parse.urlunsplit(
        (parsed.scheme, netloc, parsed.path, parsed.query, parsed.fragment)
    )


def _get_origin_url(repo: git.Repo) -> str | None:
    """Returns the sanitized origin URL of the repository."""
    try:
        git_url = repo.remotes.origin.url
    except (AttributeError, IndexError):
        return None
    if git_url.startswith("git@"):
        git_url = "https://" + git_url.removeprefix("git@").replace(":", "/", 1)
    return _strip_url_credentials(git_url)


def _get_commit_url(repo: git.Repo, commit_hash: str) -> str | None:
    """Returns a web URL to view the commit, if one can be constructed."""
    git_url = _get_origin_url(repo)
    if not git_url or not git_url.startswith("https://"):
        return None
    parsed = urllib.parse.urlsplit(git_url)
    hostname = (parsed.hostname or "").lower()
    if not hostname:
        return None
    repo_path = parsed.path.rstrip("/").removesuffix(".git")
    repo_url = urllib.parse.urlunsplit(("https", parsed.netloc, repo_path, "", ""))
    if "gitlab" in hostname:
        return f"{repo_url}/-/commit/{commit_hash}"
    return f"{repo_url}/commit/{commit_hash}"


def _repo_root(repo: git.Repo) -> str | None:
    """Returns the repository working directory as a string, or None for bare repos."""
    working_dir = repo.working_dir
    return os.fspath(working_dir) if working_dir is not None else None


def _open_repo_at_head(
    experiment_id: int, repo_path: str | None
) -> tuple[git.Repo, git.Commit] | None:
    """Opens the git repository and resolves its HEAD commit."""
    try:
        repo = git.Repo(repo_path or os.getcwd(), search_parent_directories=True)
    except (git.InvalidGitRepositoryError, git.NoSuchPathError):
        _LOGGER.warning(
            "Failed to push repo state for experiment %d: not a git repository.", experiment_id
        )
        return None
    try:
        return repo, repo.head.commit
    except ValueError:
        _LOGGER.warning(
            "Failed to push repo state for experiment %d: repository has no commits.", experiment_id
        )
        return None


def _stash_head(repo: git.Repo) -> str | None:
    """Returns the current `refs/stash` object ID, or None if no stash exists."""
    try:
        result = str(repo.git.rev_parse("--verify", "-q", "refs/stash")).strip()
    except git.GitCommandError:
        return None
    return result or None


def _stash_working_tree(repo: git.Repo) -> bool:
    """Stashes tracked and untracked changes and reports whether a stash was created."""
    stash_before = _stash_head(repo)
    repo.git.stash("push", "--include-untracked", "-m", "xm-snapshot-temp")
    stash_after = _stash_head(repo)
    return stash_after is not None and stash_after != stash_before


def _commit_stashed_snapshot(repo: git.Repo, experiment_id: int) -> str:
    """Re-applies the temporary stash, stages all files, and creates a snapshot commit."""
    repo.git.stash("apply", "--index")
    repo.git.add(A=True)
    repo.index.commit(
        f"XM Launch: working state snapshot for experiment {experiment_id}",
        skip_hooks=True,
    )
    return str(repo.head.commit.hexsha)


def _restore_repo_state(
    repo: git.Repo,
    original_head: git.Commit,
    original_branch: git.Head | None,
    experiment_id: int,
) -> None:
    """Restores HEAD, branch attachment, and stashed local changes."""
    repo.head.reset(original_head, index=True, working_tree=True)
    if original_branch is not None and repo.head.is_detached:
        repo.head.reference = original_branch
    try:
        repo.git.stash("pop", "--index")
    except git.GitCommandError:
        _LOGGER.error(
            "Failed to restore local changes after snapshotting for"
            " experiment %d. Your changes are saved in the git stash."
            " Run `git stash pop` to recover them.",
            experiment_id,
        )


def _print_snapshot_instructions(
    experiment_id: int,
    commit_hash: str,
    commit_url: str | None,
    git_url: str | None,
) -> None:
    """Prints snapshot URL and git clone/checkout instructions to stdout."""
    if commit_url:
        print(f"Pushed repo state for experiment {experiment_id} to {commit_url}")
    if git_url is not None:
        print(
            "To clone the repo at this commit, run `git clone"
            f" --revision={commit_hash} --depth=1 {git_url}`."
        )
        print(
            "To check out the repo at this commit, run `git fetch origin"
            f" {commit_hash} && git checkout {commit_hash}`"
        )
    else:
        _LOGGER.warning("Could not determine origin url to print clone instructions.")


def push_repo_state(experiment_id: int, repo_path: str | None = None) -> RepoStateSnapshot:
    """Pushes a traceable commit of the repo state to git remote.

    The local repository is restored to its original state, exactly as it was
    before the call to this function, including the distinction between staged
    and unstaged changes.

    Args:
        experiment_id: The ID of the experiment.
        repo_path: The path to the repository. If not specified, the current
            working directory is used.

    Returns:
        A RepoStateSnapshot with the commit hash and URL of the pushed snapshot.
    """
    opened = _open_repo_at_head(experiment_id, repo_path)
    if opened is None:
        return RepoStateSnapshot()
    repo, original_head = opened
    original_branch = None if repo.head.is_detached else repo.active_branch
    commit_hash = str(original_head.hexsha)
    repo_root = _repo_root(repo)
    ref = f"refs/xm-snapshots/launch-{experiment_id}"
    saved_stash = False
    try:
        if repo.is_dirty(untracked_files=True):
            try:
                saved_stash = _stash_working_tree(repo)
                if saved_stash:
                    commit_hash = _commit_stashed_snapshot(repo, experiment_id)
            except git.GitCommandError:
                _LOGGER.warning(
                    "Failed to create snapshot commit for experiment %d.",
                    experiment_id,
                    exc_info=True,
                )
                return RepoStateSnapshot(commit_hash=commit_hash, repo_root=repo_root)
        try:
            repo.git.push("origin", f"{commit_hash}:{ref}", "-f", "--no-verify")
        except git.GitCommandError:
            _LOGGER.warning(
                "Failed to push repo state for experiment %d: git push failed.",
                experiment_id,
                exc_info=True,
            )
            return RepoStateSnapshot(commit_hash=commit_hash, repo_root=repo_root)
        commit_url = _get_commit_url(repo, commit_hash)
        _print_snapshot_instructions(experiment_id, commit_hash, commit_url, _get_origin_url(repo))
    finally:
        if saved_stash:
            _restore_repo_state(repo, original_head, original_branch, experiment_id)
    return RepoStateSnapshot(commit_hash=commit_hash, commit_url=commit_url, repo_root=repo_root)


def _is_interactive_shell(process: psutil.Process) -> bool:
    """Returns whether the process is the shell where the user entered a command."""
    if process.name() not in _SHELL_NAMES:
        return False
    cmdline = process.cmdline()
    if not cmdline:
        return False
    if len(cmdline) == 1:
        return True
    return all(arg.startswith("-") for arg in cmdline[1:])


def find_user_command() -> list[str]:
    """Finds the root launch args of the process that invoked XMC launch.

    Launch scripts are often invoked through an additional bootstrap script.
    To facilitate reproducing of the experiment we try to capture the command
    invoked by the user from terminal.

    Returns:
        List of launch args used to trigger xmanager.
    """
    try:
        sid = os.getsid(os.getpid())
    except OSError:
        sid = None
    try:
        process = psutil.Process(os.getpid())
        parent = process.parent()
        while parent is not None:
            # Pick the child of the UI shell process, or fall back to session leader.
            # The shell process is normally session leader, unless shells are nested.
            if _is_interactive_shell(parent) or (sid is not None and parent.pid == sid):
                return list(process.cmdline())
            process, parent = parent, parent.parent()
    except psutil.Error:
        _LOGGER.debug(
            "Failed to inspect parent processes; falling back to sys.argv.", exc_info=True
        )
    return list(sys.argv)


def _get_file_url(commit_url: str, launch_script_path: str, repo_root: str) -> str:
    """Returns a URL pointing to the specific file in the commit."""
    if not launch_script_path:
        return ""
    try:
        relative_path = os.path.relpath(
            os.path.realpath(launch_script_path), os.path.realpath(repo_root)
        )
    except ValueError:
        return launch_script_path
    if relative_path == os.pardir or relative_path.startswith(f"{os.pardir}{os.sep}"):
        return launch_script_path
    posix_rel = relative_path.replace(os.sep, "/")
    encoded_rel = urllib.parse.quote(posix_rel, safe="/")
    return f"{commit_url.rstrip('/')}/{encoded_rel}"


def _resolve_launch_script_path() -> str:
    """Resolves the launch script path from `sys.argv` or `__main__.__file__`."""
    # We can get the launch script if it's provided explicitly, or when it's run
    # using a Python interpreter (i.e. `xmanager launch <launch_script.py>`).
    launch_script_path = sys.argv[2] if len(sys.argv) > 2 else ""
    if launch_script_path.endswith(".py"):
        return launch_script_path
    # Fallback when launched via `bazel run` / `python -m`.
    main_file_path = getattr(sys.modules.get("__main__"), "__file__", None)
    if (
        isinstance(main_file_path, str)
        and main_file_path.endswith(".py")
        and os.path.isfile(main_file_path)
        and os.access(main_file_path, os.R_OK)
    ):
        return main_file_path
    _LOGGER.info("Could not locate launch script.")
    return launch_script_path


def _read_launch_script(launch_script_path: str) -> str | None:
    """Reads up to `_MAX_LAUNCH_SCRIPT_BYTES` from a regular launch script file."""
    if not launch_script_path:
        return None
    flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(launch_script_path, flags)
    except OSError:
        _LOGGER.info("Could not read launch script.")
        return None
    try:
        with os.fdopen(fd, "rb") as script_file:
            if not stat.S_ISREG(os.fstat(script_file.fileno()).st_mode):
                _LOGGER.warning("Skipping non-regular launch script path: %s", launch_script_path)
                return None
            data = script_file.read(_MAX_LAUNCH_SCRIPT_BYTES + 1)
    except OSError:
        _LOGGER.info("Could not read launch script.")
        return None
    if len(data) > _MAX_LAUNCH_SCRIPT_BYTES:
        _LOGGER.warning(
            "Launch script exceeds %d bytes; skipping content snapshot.", _MAX_LAUNCH_SCRIPT_BYTES
        )
        return None
    return data.decode("utf-8", errors="replace")


def snapshot_launch_script(repo_state: RepoStateSnapshot) -> LaunchScriptSnapshot:
    """Finds the launch script path and snapshots its current contents.

    Args:
        repo_state: Repository snapshot metadata used to construct the file URL.

    Returns:
        A LaunchScriptSnapshot containing path, URL, and file contents.
    """
    launch_script_path = _resolve_launch_script_path()
    launch_script_content = _read_launch_script(launch_script_path)
    if repo_state.commit_url is not None and repo_state.repo_root is not None:
        launch_script_url = _get_file_url(
            repo_state.commit_url, launch_script_path, repo_state.repo_root
        )
    else:
        # If we couldn't push the repo state, just use the launch script path as
        # the URL. This will not actually link to anything, but allows us to display
        # the launch script as an artifact.
        launch_script_url = launch_script_path
    return LaunchScriptSnapshot(
        launch_script_path=launch_script_path,
        launch_script_url=launch_script_url,
        launch_script_content=launch_script_content,
    )

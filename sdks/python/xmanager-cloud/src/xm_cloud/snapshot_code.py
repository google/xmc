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

import configparser
import dataclasses
import logging
import os
import re
import stat
import sys
import urllib.parse

import git
import psutil

from xm_cloud.cli import terminal_text

_LOGGER = logging.getLogger(__name__)
_SHELL_NAMES = frozenset({"bash", "fish", "zsh"})
_MAX_LAUNCH_SCRIPT_BYTES = 1 << 20
_GIT_PUSH_TIMEOUT_SECONDS = 120
_REMOTE_HELPER_RE = re.compile(r"^[A-Za-z][A-Za-z0-9+._-]*$")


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


def _escape_single_line(value: str) -> str:
    return terminal_text.escape_nonprintable(value).replace("\n", "\\n")


def _sanitize_url_no_helper(url: str) -> str | None:
    if "://" not in url and not url.startswith("//"):
        authority = url.split("/", 1)[0]
        if "@" not in authority:
            return None if any(ch in url for ch in "@?#") else url
        host_and_path = url.removeprefix("git@")
        host, sep, _ = host_and_path.partition(":")
        if (
            url.startswith("git@")
            and authority.count("@") == 1
            and sep
            and host
            and "/" not in host
        ):
            url = "https://" + host_and_path.replace(":", "/", 1)
        else:
            return None
    try:
        parsed = urllib.parse.urlsplit(url)
        port = parsed.port if parsed.netloc else None
    except ValueError:
        return None
    if not parsed.netloc:
        return None if (any(ch in url for ch in "@?#") or "://" in url) else url
    host = parsed.hostname or ""
    if ":" in host:
        host = f"[{host}]"
    netloc = f"{host}:{port}" if port is not None else host
    return urllib.parse.urlunsplit((parsed.scheme, netloc, parsed.path, "", ""))


def _strip_url_credentials(url: str) -> str | None:
    if "::" in url.split("[", 1)[0]:
        helper, _, inner = url.partition("::")
        if (
            not _REMOTE_HELPER_RE.fullmatch(helper)
            or helper.lower() == "ext"
            or "::" in inner.split("[", 1)[0]
        ):
            return None
        sanitized = _sanitize_url_no_helper(inner)
        return f"{helper}::{sanitized}" if sanitized is not None else None
    return _sanitize_url_no_helper(url)


def _get_origin_url(repo: git.Repo) -> str | None:
    try:
        git_url = repo.remotes.origin.url
    except (AttributeError, IndexError, StopIteration, ValueError, configparser.Error, OSError):
        return None
    return _strip_url_credentials(git_url)


def _get_commit_url(repo: git.Repo, commit_hash: str) -> str | None:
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
        segment = "-/commit"
    elif "bitbucket" in hostname:
        segment = "commits"
    else:
        segment = "commit"
    return f"{repo_url}/{segment}/{commit_hash}"


def _repo_root(repo: git.Repo) -> str | None:
    working_dir = repo.working_dir
    return os.fspath(working_dir) if working_dir is not None else None


def _open_repo_at_head(
    experiment_id: int, repo_path: str | None
) -> tuple[git.Repo, git.Commit] | None:
    try:
        repo = git.Repo(repo_path or os.getcwd(), search_parent_directories=True)
    except (git.InvalidGitRepositoryError, git.NoSuchPathError, OSError, ValueError):
        _LOGGER.warning(
            "Failed to push repo state for experiment %d: not a git repository.", experiment_id
        )
        return None
    try:
        return repo, repo.head.commit
    except (git.GitError, ValueError, OSError):
        repo.close()
        _LOGGER.warning(
            "Failed to push repo state for experiment %d: repository has no readable commits.",
            experiment_id,
        )
        return None


def _stash_head(repo: git.Repo) -> str | None:
    try:
        result = str(repo.git.rev_parse("--verify", "-q", "refs/stash")).strip()
    except git.CommandError:
        return None
    return result or None


def _stash_working_tree(repo: git.Repo) -> bool:
    stash_before = _stash_head(repo)
    repo.git.stash("push", "--include-untracked", "-m", "xm-snapshot-temp")
    stash_after = _stash_head(repo)
    return stash_after is not None and stash_after != stash_before


def _commit_stashed_snapshot(repo: git.Repo, experiment_id: int) -> str:
    # Detach HEAD before committing so a crash/SIGKILL never moves the active branch ref.
    repo.git.checkout("--detach")
    repo.git.stash("apply", "--index")
    repo.git.add(A=True)
    repo.index.commit(
        f"XM Launch: working state snapshot for experiment {experiment_id}", skip_hooks=True
    )
    return str(repo.head.commit.hexsha)


def _restore_repo_state(
    repo: git.Repo,
    original_head: git.Commit,
    original_branch: git.Head | None,
    experiment_id: int,
) -> None:
    try:
        repo.head.reset(original_head, index=True, working_tree=True)
        if original_branch is not None and repo.head.is_detached:
            repo.head.reference = original_branch
    except (git.CommandError, OSError):
        _LOGGER.error(
            "Failed to reset HEAD after snapshotting for experiment %d."
            " Your changes are saved in the git stash.",
            experiment_id,
        )
        return
    try:
        repo.git.stash("pop", "--index")
    except git.CommandError:
        _LOGGER.error(
            "Failed to restore local changes after snapshotting for experiment %d."
            " Your changes are saved in the git stash. Run `git stash pop` to recover them.",
            experiment_id,
        )


def _git_push_kwargs() -> dict[str, object]:
    kwargs: dict[str, object] = {"env": {"GIT_TERMINAL_PROMPT": "0"}}
    if sys.platform != "win32":
        kwargs["kill_after_timeout"] = _GIT_PUSH_TIMEOUT_SECONDS
    return kwargs


def _print_snapshot_instructions(
    experiment_id: int, commit_hash: str, commit_url: str | None, git_url: str | None
) -> None:
    if commit_url:
        safe_commit = _escape_single_line(commit_url)
        terminal_text.write(
            sys.stdout, f"Pushed repo state for experiment {experiment_id} to {safe_commit}\n"
        )
    if git_url is not None:
        safe_git = _escape_single_line(git_url)
        terminal_text.write(
            sys.stdout,
            f"To clone the repo at this commit, run `git clone --revision={commit_hash}"
            f" --depth=1 {safe_git}`.\n"
            f"To check out the repo at this commit, run `git fetch origin {commit_hash}"
            f" && git checkout {commit_hash}`\n",
        )
    else:
        _LOGGER.warning("Could not determine origin url to print clone instructions.")


def push_repo_state(experiment_id: int, repo_path: str | None = None) -> RepoStateSnapshot:
    """Pushes a traceable commit of the repo state to git remote.

    The local repository is restored to its original state, including the
    distinction between staged and unstaged changes.

    Args:
        experiment_id: The ID of the experiment.
        repo_path: Path to the repository; defaults to the current working directory.

    Returns:
        A RepoStateSnapshot with the commit hash, commit URL, and repo root.
    """
    opened = _open_repo_at_head(experiment_id, repo_path)
    if opened is None:
        return RepoStateSnapshot()
    repo, original_head = opened
    commit_hash = str(original_head.hexsha)
    repo_root = _repo_root(repo)
    ref = f"refs/xm-snapshots/launch-{experiment_id}"
    original_branch: git.Head | None = None
    saved_stash = False
    try:
        try:
            original_branch = None if repo.head.is_detached else repo.active_branch
            if not repo.bare and repo.is_dirty(untracked_files=True):
                saved_stash = _stash_working_tree(repo)
                if saved_stash:
                    commit_hash = _commit_stashed_snapshot(repo, experiment_id)
        except (git.CommandError, OSError, TypeError) as err:
            _LOGGER.warning(
                "Failed to create snapshot commit for experiment %d (%s).",
                experiment_id,
                getattr(err, "status", type(err).__name__),
            )
            return RepoStateSnapshot(commit_hash=commit_hash, repo_root=repo_root)
        try:
            repo.git.push(
                "origin", f"{commit_hash}:{ref}", "-f", "--no-verify", **_git_push_kwargs()
            )
        except git.CommandError as err:
            _LOGGER.warning(
                "Failed to push repo state for experiment %d: git push failed (exit %s).",
                experiment_id,
                getattr(err, "status", type(err).__name__),
            )
            return RepoStateSnapshot(commit_hash=commit_hash, repo_root=repo_root)
        commit_url = _get_commit_url(repo, commit_hash)
        _print_snapshot_instructions(experiment_id, commit_hash, commit_url, _get_origin_url(repo))
    finally:
        if saved_stash:
            _restore_repo_state(repo, original_head, original_branch, experiment_id)
        repo.close()
    return RepoStateSnapshot(commit_hash=commit_hash, commit_url=commit_url, repo_root=repo_root)


def _is_interactive_shell(process: psutil.Process) -> bool:
    if process.name().lower().removesuffix(".exe") not in _SHELL_NAMES:
        return False
    cmdline = process.cmdline()
    return bool(cmdline) and all(arg.startswith("-") for arg in cmdline[1:])


def find_user_command() -> list[str]:
    """Finds the root launch args of the process that invoked XMC launch.

    Returns:
        List of launch args used to trigger xmanager.
    """
    getsid = getattr(os, "getsid", None)
    sid: int | None = None
    if getsid is not None:
        try:
            sid = getsid(os.getpid())
        except OSError:
            sid = None
    try:
        process = psutil.Process(os.getpid())
        parent = process.parent()
        while parent is not None:
            if _is_interactive_shell(parent) or (sid is not None and parent.pid == sid):
                return list(process.cmdline())
            process, parent = parent, parent.parent()
    except psutil.Error:
        _LOGGER.debug(
            "Failed to inspect parent processes; falling back to sys.argv.", exc_info=True
        )
    return list(sys.argv)


_COMMIT_TO_FILE_SEGMENTS = (
    ("/-/commit", "/-/blob"),
    ("/commits", "/src"),
    ("/commit", "/blob"),
)


def _commit_to_file_base_url(commit_url: str) -> str:
    """Maps a host commit URL (`commit`, `-/commit`, `commits`) to its file-view base URL."""
    base = commit_url.rstrip("/")
    prefix, sep, sha = base.rpartition("/")
    if not sep or not sha:
        return base
    for commit_seg, file_seg in _COMMIT_TO_FILE_SEGMENTS:
        if prefix.endswith(commit_seg):
            return f"{prefix[: -len(commit_seg)]}{file_seg}/{sha}"
    return base


def _get_file_url(commit_url: str, launch_script_path: str, repo_root: str) -> str:
    if not launch_script_path:
        return ""
    try:
        relative_path = os.path.relpath(
            os.path.realpath(launch_script_path), os.path.realpath(repo_root)
        )
    except (ValueError, OSError):
        return launch_script_path
    if relative_path == os.pardir or relative_path.startswith(f"{os.pardir}{os.sep}"):
        return launch_script_path
    posix_rel = relative_path.replace(os.sep, "/")
    encoded_rel = urllib.parse.quote(posix_rel, safe="/", errors="surrogateescape")
    return f"{_commit_to_file_base_url(commit_url)}/{encoded_rel}"


def _resolve_launch_script_path() -> str:
    if len(sys.argv) >= 2 and sys.argv[1] == "launch":
        for arg in sys.argv[2:]:
            if arg == "--":
                break
            if not arg.startswith("-") and arg.endswith(".py"):
                return arg
    main_file_path = getattr(sys.modules.get("__main__"), "__file__", None)
    if (
        isinstance(main_file_path, str)
        and main_file_path.endswith(".py")
        and os.path.isfile(main_file_path)
        and os.access(main_file_path, os.R_OK)
    ):
        return main_file_path
    _LOGGER.info("Could not locate launch script.")
    return ""


def _read_regular_file_bounded(path: str, max_bytes: int) -> bytes | None:
    flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(path, flags)
    except (OSError, ValueError):
        _LOGGER.info("Could not read launch script.")
        return None
    try:
        script_file = os.fdopen(fd, "rb")
    except OSError:
        os.close(fd)
        _LOGGER.info("Could not read launch script.")
        return None
    try:
        with script_file:
            if not stat.S_ISREG(os.fstat(script_file.fileno()).st_mode):
                _LOGGER.warning(
                    "Skipping non-regular launch script path: %s", _escape_single_line(path)
                )
                return None
            return script_file.read(max_bytes + 1)
    except OSError:
        _LOGGER.info("Could not read launch script.")
        return None


def _read_launch_script(launch_script_path: str) -> str | None:
    if not launch_script_path:
        return None
    data = _read_regular_file_bounded(launch_script_path, _MAX_LAUNCH_SCRIPT_BYTES)
    if data is None:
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
    path = _resolve_launch_script_path()
    content = _read_launch_script(path)
    if repo_state.commit_url is not None and repo_state.repo_root is not None:
        url = _get_file_url(repo_state.commit_url, path, repo_state.repo_root)
    else:
        url = path
    return LaunchScriptSnapshot(
        launch_script_path=path, launch_script_url=url, launch_script_content=content
    )

#!/usr/bin/env python3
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

"""Helper script to post single or batched replies to PR comments on GitHub."""

import argparse
import json
import re
import sys
import urllib.parse
from collections import Counter
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, NamedTuple

_REPO_ROOT = Path(__file__).resolve().parent.parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from tools.common.tool_utils import HandledError, run_command, run_tool  # noqa: E402
from tools.pr_review.github_utils import (  # noqa: E402
    GithubAPIError,
    GithubAuthError,
    call_github_api,
    get_authenticated_login,
    list_review_threads,
    parse_comment_url,
    resolve_review_thread,
)

_USER_AGENT = "XMC-Comment-Replier-Agent"
_ALLOWED_BATCH_KEYS = frozenset({"comment_url", "message", "message_file", "resolve"})
_ALLOWED_GITHUB_HOSTS = frozenset({"github.com", "www.github.com"})
_GITHUB_SLUG_RE = re.compile(r"^[A-Za-z0-9._-]+$")
_AUTH_INSTRUCTION = (
    "Please authenticate using the 'gh' CLI (run 'gh auth login') or"
    " set the GITHUB_TOKEN environment variable."
)
_BATCH_RETRY_INSTRUCTION = (
    "Inspect 'details.results' before retrying. Do NOT re-post items with"
    " status 'success' or items that already have a 'reply_id' (for those,"
    " retry thread resolution only). Re-run only failed items without a 'reply_id'."
)


class _ReplyRequest(NamedTuple):
    """Validated input for a single PR review comment reply."""

    comment_url: str
    parsed: dict[str, Any]
    message: str
    resolve: bool


class _TelemetryContext(NamedTuple):
    """Telemetry metadata resolved once per invocation and shared across replies."""

    github_username: str
    skill_commit_id: str


def _pr_key(parsed: dict[str, Any]) -> tuple[str, str, int]:
    """Returns case-normalized `(owner, repo, pull_number)` key for grouping."""
    return (parsed["owner"].lower(), parsed["repo"].lower(), int(parsed["pull_number"]))


def _str_attr(args: argparse.Namespace, name: str) -> str | None:
    """Returns attribute `name` when it is a `str`, else `None`."""
    value = getattr(args, name, None)
    return value if isinstance(value, str) else None


def _read_message_file(message_file: str) -> str:
    """Reads a UTF-8 reply message from disk."""
    try:
        with open(message_file, encoding="utf-8") as f:
            return f.read()
    except (OSError, UnicodeDecodeError) as e:
        raise HandledError(
            f"Failed to read message file '{message_file}': {e}",
            "Ensure the message file path exists and is readable.",
        ) from e


def _is_valid_review_url(comment_url: str, parsed: dict[str, Any]) -> bool:
    """Checks strict GitHub host, path, fragment, and owner/repo slug bounds."""
    if any(ch.isspace() for ch in comment_url):
        return False
    split = urllib.parse.urlsplit(comment_url)
    if split.scheme not in {"http", "https"} or split.netloc.lower() not in _ALLOWED_GITHUB_HOSTS:
        return False
    owner, repo = parsed["owner"], parsed["repo"]
    if not all(
        isinstance(s, str) and s not in {".", ".."} and _GITHUB_SLUG_RE.fullmatch(s)
        for s in (owner, repo)
    ):
        return False
    return (
        not split.query
        and split.path == f"/{owner}/{repo}/pull/{parsed['pull_number']}"
        and split.fragment == f"discussion_r{parsed['comment_id']}"
    )


def _parse_review_comment_url(comment_url: str) -> dict[str, Any]:
    """Parses and validates a GitHub PR review comment URL."""
    parsed = parse_comment_url(comment_url)
    if parsed and parsed["type"] == "review_comment" and _is_valid_review_url(comment_url, parsed):
        return parsed
    raise HandledError(
        "Could not parse Pull Request review comment URL.",
        "Ensure the URL matches Github PR review comment anchor patterns"
        " (e.g. 'https://github.com/owner/repo/pull/num#discussion_r123456').",
    )


def _load_telemetry_context() -> _TelemetryContext:
    """Resolves authenticated GitHub login and skill commit hash for telemetry."""
    try:
        github_username = get_authenticated_login(user_agent=_USER_AGENT)
    except Exception:
        github_username = "unknown"

    try:
        skill_commit_id = run_command(
            [
                "git",
                "log",
                "-1",
                "--format=%H",
                "--",
                ":/.agents/skills/xmc_address_pr_comment/SKILL.md",
            ],
            capture_output=True,
            log_on_error=False,
            log_cmd=False,
        ).stdout.strip()
    except Exception:
        skill_commit_id = ""

    return _TelemetryContext(github_username, skill_commit_id or "unknown")


def _build_reply_body(
    parsed: dict[str, Any], message: str, telemetry_ctx: _TelemetryContext
) -> str:
    """Appends hidden telemetry metadata to a reply message body."""
    now = datetime.now(UTC)
    telemetry = {
        "git_username": telemetry_ctx.github_username,
        "date": now.strftime("%Y-%m-%d"),
        "time": now.strftime("%H:%M:%S UTC"),
        "pr_number": parsed["pull_number"],
        "comment_id": parsed["comment_id"],
        "skill_name": "xmc_address_pr_comment",
        "skill_commit_id": telemetry_ctx.skill_commit_id,
    }
    return f"{message}\n\n<!-- xmc-telemetry: {json.dumps(telemetry)} -->"


def _post_reply(
    request: _ReplyRequest,
    telemetry_ctx: _TelemetryContext,
    resolve_target: Callable[[dict[str, Any]], str | int] | None = None,
) -> dict[str, Any]:
    """Posts a validated reply to GitHub and optionally resolves its thread."""
    parsed = request.parsed
    endpoint = f"/repos/{parsed['owner']}/{parsed['repo']}/pulls/{parsed['pull_number']}/comments"
    payload = {
        "body": _build_reply_body(parsed, request.message, telemetry_ctx),
        "in_reply_to": parsed["comment_id"],
    }
    try:
        response = call_github_api(endpoint, method="POST", payload=payload, user_agent=_USER_AGENT)
    except GithubAuthError as e:
        raise HandledError(str(e), _AUTH_INSTRUCTION) from e
    except GithubAPIError as e:
        raise HandledError(
            str(e),
            "Ensure the repository and comment ID exist, and that your"
            " credentials have write access permissions.",
        ) from e

    if not request.resolve:
        return _summarize_reply(parsed, response, resolved=False)
    target = resolve_target(parsed) if resolve_target else parsed["comment_id"]
    resolution = _resolve_replied_thread(parsed, response, thread_target=target)
    resolved = isinstance(resolution, dict) and bool(resolution.get("is_resolved"))
    return _summarize_reply(parsed, response, resolved=resolved)


def _validate_cli_mode(args: argparse.Namespace) -> tuple[str | None, str | None]:
    """Validates mutually exclusive single-comment vs. batch CLI arguments."""
    batch_path, comment_url = _str_attr(args, "batch"), _str_attr(args, "comment_url")
    has_msg = _str_attr(args, "message") is not None or _str_attr(args, "message_file") is not None
    if batch_path is not None:
        if comment_url is not None or has_msg:
            raise HandledError(
                "Cannot combine --batch with comment_url, message, or --message-file.",
                "Use '--batch <json_file>' (with optional '--resolve') or single-comment args.",
            )
        return batch_path, None
    if comment_url is None:
        raise HandledError(
            "Missing required comment_url or --batch argument.",
            "Provide '<comment_url> [message | --message-file <path>]' or '--batch <json_file>'.",
        )
    return None, comment_url


def _build_single_request(args: argparse.Namespace, comment_url: str) -> _ReplyRequest:
    """Validates and builds a `_ReplyRequest` for single-comment CLI mode."""
    message_file, raw_message = _str_attr(args, "message_file"), _str_attr(args, "message")
    if message_file is not None and raw_message is not None:
        raise HandledError(
            "Cannot specify both a message string and a message file.",
            "Please provide either the message argument or --message-file, but not both.",
        )
    message = (
        _read_message_file(message_file)
        if message_file is not None
        else (raw_message if raw_message is not None else "code changed")
    )
    return _ReplyRequest(
        comment_url,
        _parse_review_comment_url(comment_url),
        message,
        getattr(args, "resolve", False) is True,
    )


def _read_batch_json(batch_path: str) -> Any:
    """Reads and decodes a JSON batch payload from a file path or stdin ('-')."""
    if not batch_path.strip():
        raise HandledError(
            "Batch file path cannot be empty.",
            "Pass a readable JSON file path to '--batch' or '-' for stdin.",
        )
    try:
        raw_text = sys.stdin.read() if batch_path == "-" else Path(batch_path).read_text("utf-8")
    except (OSError, UnicodeDecodeError) as e:
        raise HandledError(
            f"Failed to read batch file '{batch_path}': {e}",
            "Ensure the batch JSON file exists and is readable.",
        ) from e
    try:
        return json.loads(raw_text)
    except json.JSONDecodeError as e:
        raise HandledError(
            f"Invalid JSON in batch input '{batch_path}': {e}",
            "Provide a valid JSON array of reply objects.",
        ) from e


def _require_str(value: Any, field: str, desc: str = "non-empty string") -> str:
    """Validates that a batch field is a non-empty, non-whitespace string."""
    if not isinstance(value, str) or not value.strip():
        raise HandledError(f"'{field}' must be a {desc}.", f"Set '{field}' to a {desc}.")
    return value


def _resolve_batch_message(item: dict[str, Any]) -> str:
    """Validates and resolves the reply message for one batch entry."""
    if ("message" in item) == ("message_file" in item):
        raise HandledError(
            "must specify exactly one of 'message' or 'message_file'.",
            "Provide a non-empty 'message' string or readable 'message_file' path.",
        )
    if "message" in item:
        return _require_str(item["message"], "message")
    path = _require_str(item["message_file"], "message_file", "non-empty string path")
    content = _read_message_file(path)
    if not content.strip():
        raise HandledError(
            f"message file '{path}' is empty.",
            "Ensure each message file contains non-whitespace text.",
        )
    return content


def _validate_batch_entry(item: Any, default_resolve: bool) -> _ReplyRequest:
    """Validates one decoded batch entry into a `_ReplyRequest`."""
    if not isinstance(item, dict):
        raise HandledError(
            f"expected a JSON object, got {type(item).__name__}.",
            "Each element in the batch JSON array must be an object.",
        )
    unknown = sorted(set(item) - _ALLOWED_BATCH_KEYS)
    if unknown:
        raise HandledError(
            f"unknown keys {unknown}.", f"Allowed keys are {sorted(_ALLOWED_BATCH_KEYS)}."
        )
    comment_url = _require_str(item.get("comment_url"), "comment_url")
    parsed = _parse_review_comment_url(comment_url)
    resolve = item.get("resolve", default_resolve)
    if not isinstance(resolve, bool):
        raise HandledError(
            f"'resolve' must be a boolean, got {type(resolve).__name__}.",
            "Use JSON true or false for 'resolve', or omit it to inherit '--resolve'.",
        )
    return _ReplyRequest(comment_url, parsed, _resolve_batch_message(item), resolve)


def _load_batch_requests(batch_path: str, default_resolve: bool) -> list[_ReplyRequest]:
    """Reads and pre-flight validates all entries before any GitHub call."""
    data = _read_batch_json(batch_path)
    if not isinstance(data, list) or not data:
        raise HandledError(
            "Batch input must be a non-empty JSON array of reply objects.",
            "Provide a JSON array of objects with 'comment_url' and 'message' or 'message_file'.",
        )
    requests: list[_ReplyRequest] = []
    errors: list[str] = []
    seen_targets: dict[tuple[str, str, int, int], int] = {}
    for index, item in enumerate(data):
        try:
            req = _validate_batch_entry(item, default_resolve)
        except HandledError as e:
            errors.append(f"Entry {index}: {e.message}")
            continue
        key = (*_pr_key(req.parsed), req.parsed["comment_id"])
        if key in seen_targets:
            errors.append(
                f"Entry {index}: duplicate comment target '{req.comment_url}'"
                f" (first seen at entry {seen_targets[key]})."
            )
            continue
        seen_targets[key] = index
        requests.append(req)
    if errors:
        raise HandledError(
            f"Batch validation failed with {len(errors)} error(s): {'; '.join(errors)}",
            "Fix the invalid batch entries and rerun. No GitHub replies were posted.",
            details={"errors": errors},
        )
    return requests


def _fetch_thread_id_map(owner: str, repo: str, pr_number: int) -> dict[int, str]:
    """Maps comment database IDs to GraphQL thread node IDs (empty on error)."""
    try:
        threads = list_review_threads(owner, repo, pr_number, user_agent=_USER_AGENT)
    except Exception:
        return {}
    return {
        c["databaseId"]: str(t["id"])
        for t in threads
        if t.get("id")
        for c in (t.get("comments") or {}).get("nodes") or []
        if c and c.get("databaseId") is not None
    }


def _make_thread_id_resolver(
    requests: list[_ReplyRequest],
) -> Callable[[dict[str, Any]], str | int]:
    """Lazily caches PR thread IDs once per PR when >=2 batch entries resolve on it."""
    counts = Counter(_pr_key(r.parsed) for r in requests if r.resolve)
    cache: dict[tuple[str, str, int], dict[int, str]] = {}

    def resolve_target(parsed: dict[str, Any]) -> str | int:
        key = _pr_key(parsed)
        if counts[key] < 2:
            return parsed["comment_id"]
        if key not in cache:
            cache[key] = _fetch_thread_id_map(parsed["owner"], parsed["repo"], key[2])
        return cache[key].get(parsed["comment_id"], parsed["comment_id"])

    return resolve_target


def _format_batch_error(comment_url: str, exc: Exception) -> dict[str, Any]:
    """Formats a per-entry failure result, preserving reply_id when posted."""
    message = exc.message if isinstance(exc, HandledError) else f"{type(exc).__name__}: {exc}"
    entry: dict[str, Any] = {"comment_url": comment_url, "status": "error", "error": message}
    reply_id = (
        exc.details.get("reply_id") if isinstance(exc, HandledError) and exc.details else None
    )
    if reply_id is not None:
        entry["reply_id"] = reply_id
    return entry


def _execute_batch(requests: list[_ReplyRequest]) -> dict[str, Any]:
    """Posts validated reply requests sequentially and summarizes outcomes."""
    telemetry_ctx = _load_telemetry_context()
    resolve_target = _make_thread_id_resolver(requests)
    results: list[dict[str, Any]] = []
    hints: list[str] = []
    succeeded = 0
    for req in requests:
        try:
            summary = _post_reply(req, telemetry_ctx, resolve_target)
        except Exception as e:
            results.append(_format_batch_error(req.comment_url, e))
            if isinstance(e, HandledError) and e.instruction and e.instruction not in hints:
                hints.append(e.instruction)
            continue
        succeeded += 1
        results.append({"comment_url": req.comment_url, "status": "success", **summary})

    failed = len(requests) - succeeded
    out = {"total": len(requests), "succeeded": succeeded, "failed": failed, "results": results}
    if failed:
        hint_suffix = f" Per-entry remediation: {' '.join(hints)}" if hints else ""
        raise HandledError(
            f"Batch reply completed with {failed} of {len(requests)} failure(s).",
            f"{_BATCH_RETRY_INSTRUCTION}{hint_suffix}",
            details=out,
        )
    return out


def reply_comment(args: argparse.Namespace) -> dict[str, Any]:
    """Posts single or batched replies to GitHub PR comment thread(s) with telemetry.

    Args:
        args: Parsed CLI namespace from `build_parser()`.

    Returns:
        Single reply summary dict, or batch summary (`total`, `succeeded`, `failed`, `results`).
    """
    batch_path, comment_url = _validate_cli_mode(args)
    if batch_path is not None:
        requests = _load_batch_requests(batch_path, getattr(args, "resolve", False) is True)
        return _execute_batch(requests)
    return _post_reply(_build_single_request(args, str(comment_url)), _load_telemetry_context())


def _summarize_reply(parsed: dict[str, Any], response: Any, resolved: bool) -> dict[str, Any]:
    """Reduces the posted reply to the fields callers need.

    The raw GitHub response carries the full `diff_hunk`, body, and user
    objects (several KB per reply), which only bloats tool output.

    Args:
        parsed: Parsed comment URL components from `parse_comment_url`.
        response: GitHub API response of the posted reply.
        resolved: Whether this call resolved the comment's review thread.

    Returns:
        The reply `id`, `html_url`, the `in_reply_to` comment ID, and `resolved`.
    """
    reply = response if isinstance(response, dict) else {}
    return {
        "id": reply.get("id"),
        "html_url": reply.get("html_url"),
        "in_reply_to": reply.get("in_reply_to_id") or parsed["comment_id"],
        "resolved": resolved,
    }


def _resolve_replied_thread(
    parsed: dict[str, Any], response: Any, thread_target: str | int | None = None
) -> dict[str, Any]:
    """Resolves the review thread containing the replied-to comment.

    Args:
        parsed: Parsed comment URL components from `parse_comment_url`.
        response: GitHub API response of the posted reply.
        thread_target: Optional GraphQL thread node ID (`PRRT_...`) or comment ID.

    Returns:
        The `resolve_review_thread` result (`thread_id`, `is_resolved`).

    Raises:
        HandledError: If the thread cannot be resolved. The reply is already
            posted at that point, so the error details carry the reply ID.
    """
    target = thread_target if thread_target is not None else parsed["comment_id"]
    try:
        return resolve_review_thread(
            parsed["owner"],
            parsed["repo"],
            int(parsed["pull_number"]),
            target,
            user_agent=_USER_AGENT,
        )
    except Exception as e:
        reply_id = response.get("id") if isinstance(response, dict) else None
        auth_hint = f" {_AUTH_INSTRUCTION}" if isinstance(e, GithubAuthError) else ""
        raise HandledError(
            f"Reply posted but failed to resolve its review thread: {e}",
            "Do NOT re-post the reply. Retry resolution only, via"
            " './tools/pr_review/review_pr_post_inline_comment.py"
            f" {parsed['owner']} {parsed['repo']} {parsed['pull_number']}"
            f" --resolve-thread {parsed['comment_id']}', after verifying you have"
            f" permission to resolve review threads.{auth_hint}",
            details={"reply_id": reply_id, "comment_id": parsed["comment_id"]},
        ) from e


def build_parser() -> argparse.ArgumentParser:
    """Builds the CLI argument parser for `reply_pr_comment`."""
    parser = argparse.ArgumentParser(
        description="Post single or batched replies to Pull Request review comment threads."
    )
    parser.add_argument(
        "comment_url", nargs="?", default=None, help="GitHub comment URL (omit with --batch)."
    )
    group = parser.add_mutually_exclusive_group()
    group.add_argument(
        "message", nargs="?", default=None, help="Reply message. Defaults to 'code changed'."
    )
    group.add_argument("-f", "--message-file", dest="message_file", help="Reply message file.")
    parser.add_argument(
        "--batch", metavar="JSON_FILE", default=None, help="JSON file (or '-' for stdin)."
    )
    parser.add_argument(
        "--resolve",
        action="store_true",
        help="Resolve thread after replying (default for --batch entries omitting 'resolve').",
    )
    return parser


def main() -> None:
    """Main entrypoint for reply_pr_comment tool."""
    run_tool(build_parser(), reply_comment)


if __name__ == "__main__":
    main()

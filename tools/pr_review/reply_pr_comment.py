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
import sys
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

_REPO_ROOT = Path(__file__).resolve().parent.parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from tools.common.tool_utils import HandledError, run_command, run_tool  # noqa: E402
from tools.pr_review.github_utils import (  # noqa: E402
    GithubAPIError,
    GithubAuthError,
    call_github_api,
    get_authenticated_login,
    parse_comment_url,
    resolve_review_thread,
)

_USER_AGENT = "XMC-Comment-Replier-Agent"
_ALLOWED_BATCH_KEYS = frozenset({"comment_url", "message", "message_file", "resolve"})


@dataclass(frozen=True)
class _ReplyRequest:
    """Validated input for a single PR review comment reply."""

    comment_url: str
    parsed: dict[str, Any]
    message: str
    resolve: bool


@dataclass(frozen=True)
class _TelemetryContext:
    """Telemetry metadata resolved once per invocation and shared across replies."""

    github_username: str
    skill_commit_id: str


def _is_mock(value: Any) -> bool:
    """Returns True when value is a unittest.mock stub attribute."""
    return type(value).__name__.startswith(("MagicMock", "Mock"))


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


def _parse_review_comment_url(comment_url: str) -> dict[str, Any]:
    """Parses and validates a GitHub PR review comment URL."""
    parsed = parse_comment_url(comment_url)
    if not parsed or parsed["type"] != "review_comment":
        raise HandledError(
            "Could not parse Pull Request review comment URL.",
            "Ensure the URL matches Github PR review comment anchor patterns"
            " (e.g. 'https://github.com/owner/repo/pull/num#discussion_r123456').",
        )
    return parsed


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

    return _TelemetryContext(
        github_username=github_username,
        skill_commit_id=skill_commit_id or "unknown",
    )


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


def _post_reply(request: _ReplyRequest, telemetry_ctx: _TelemetryContext) -> dict[str, Any]:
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
        raise HandledError(
            str(e),
            "Please authenticate using the 'gh' CLI (run 'gh auth login') or"
            " set the GITHUB_TOKEN environment variable.",
        ) from e
    except GithubAPIError as e:
        raise HandledError(
            str(e),
            "Ensure the repository and comment ID exist, and that your"
            " credentials have write access permissions.",
        ) from e

    if not request.resolve:
        return _summarize_reply(parsed, response, resolved=False)
    resolution = _resolve_replied_thread(parsed, response)
    return _summarize_reply(parsed, response, resolved=bool(resolution.get("is_resolved")))


def _validate_cli_mode(args: argparse.Namespace) -> tuple[str | None, str | None]:
    """Validates mutually exclusive single-comment vs. batch CLI arguments."""
    raw_batch = getattr(args, "batch", None)
    raw_url = getattr(args, "comment_url", None)
    raw_message = getattr(args, "message", None)
    raw_message_file = getattr(args, "message_file", None)

    batch_path = raw_batch if isinstance(raw_batch, str) else None
    comment_url = raw_url if isinstance(raw_url, str) else None
    has_raw_message = raw_message is not None and not _is_mock(raw_message)
    has_message_file = isinstance(raw_message_file, str)

    if batch_path is not None:
        if comment_url is not None or has_raw_message or has_message_file:
            raise HandledError(
                "Cannot combine --batch with comment_url, message, or --message-file.",
                "Use either '--batch <json_file>' (with optional '--resolve') or"
                " '<comment_url> [message | --message-file <path>]', not both.",
            )
        return batch_path, None

    if comment_url is None:
        raise HandledError(
            "Missing required comment_url or --batch argument.",
            "Provide '<comment_url> [message | --message-file <path>]' for a single"
            " reply, or '--batch <json_file>' (use '-' for stdin) for multiple replies.",
        )
    return None, comment_url


def _build_single_request(args: argparse.Namespace, comment_url: str) -> _ReplyRequest:
    """Validates and builds a `_ReplyRequest` for single-comment CLI mode."""
    message_file = getattr(args, "message_file", None)
    raw_message = getattr(args, "message", None)
    has_message_file = isinstance(message_file, str) and bool(message_file)
    has_raw_message = raw_message is not None and not _is_mock(raw_message)

    if has_message_file and has_raw_message:
        raise HandledError(
            "Cannot specify both a message string and a message file.",
            "Please provide either the message argument or the --message-file option, but not both.",
        )

    if has_message_file:
        message = _read_message_file(str(message_file))
    elif has_raw_message:
        message = str(raw_message)
    else:
        message = "code changed"

    return _ReplyRequest(
        comment_url=comment_url,
        parsed=_parse_review_comment_url(comment_url),
        message=message,
        resolve=getattr(args, "resolve", False) is True,
    )


def _read_batch_json(batch_path: str) -> Any:
    """Reads and decodes a JSON batch payload from a file path or stdin ('-')."""
    if not batch_path.strip():
        raise HandledError(
            "Batch file path cannot be empty.",
            "Pass a readable JSON file path to '--batch' or '-' to read from stdin.",
        )
    try:
        if batch_path == "-":
            raw_text = sys.stdin.read()
        else:
            with open(batch_path, encoding="utf-8") as f:
                raw_text = f.read()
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


def _resolve_batch_message(item: dict[str, Any], index: int) -> str:
    """Validates and resolves the reply message for one batch entry."""
    has_message = "message" in item
    has_message_file = "message_file" in item
    if has_message == has_message_file:
        raise HandledError(
            f"Entry {index}: must specify exactly one of 'message' or 'message_file'.",
            "Provide either a non-empty 'message' string or a readable 'message_file' path.",
        )

    if has_message:
        raw_message = item["message"]
        if not isinstance(raw_message, str) or not raw_message.strip():
            raise HandledError(
                f"Entry {index}: 'message' must be a non-empty string.",
                "Set 'message' to a non-empty string.",
            )
        return raw_message

    message_file = item["message_file"]
    if not isinstance(message_file, str) or not message_file.strip():
        raise HandledError(
            f"Entry {index}: 'message_file' must be a non-empty string path.",
            "Set 'message_file' to a readable file path.",
        )
    try:
        content = _read_message_file(message_file)
    except HandledError as e:
        raise HandledError(f"Entry {index}: {e.message}", e.instruction) from e
    if not content.strip():
        raise HandledError(
            f"Entry {index}: message file '{message_file}' is empty.",
            "Ensure each referenced message file contains non-whitespace text.",
        )
    return content


def _resolve_batch_flag(item: dict[str, Any], index: int, default_resolve: bool) -> bool:
    """Validates the optional boolean 'resolve' field for one batch entry."""
    if "resolve" not in item:
        return default_resolve
    raw_resolve = item["resolve"]
    if not isinstance(raw_resolve, bool):
        raise HandledError(
            f"Entry {index}: 'resolve' must be a boolean, got {type(raw_resolve).__name__}.",
            "Use JSON true or false for 'resolve', or omit it to inherit '--resolve'.",
        )
    return raw_resolve


def _validate_batch_entry(item: Any, index: int, default_resolve: bool) -> _ReplyRequest:
    """Validates one decoded batch entry into a `_ReplyRequest`."""
    if not isinstance(item, dict):
        raise HandledError(
            f"Entry {index}: expected a JSON object, got {type(item).__name__}.",
            "Each element in the batch JSON array must be an object.",
        )

    unknown_keys = sorted(set(item) - _ALLOWED_BATCH_KEYS)
    if unknown_keys:
        raise HandledError(
            f"Entry {index}: unknown keys {unknown_keys}.",
            f"Allowed keys are {sorted(_ALLOWED_BATCH_KEYS)}.",
        )

    comment_url = item.get("comment_url")
    if not isinstance(comment_url, str) or not comment_url.strip():
        raise HandledError(
            f"Entry {index}: 'comment_url' must be a non-empty string.",
            "Provide a valid GitHub PR review comment URL for each entry.",
        )
    try:
        parsed = _parse_review_comment_url(comment_url)
    except HandledError as e:
        raise HandledError(f"Entry {index}: {e.message}", e.instruction) from e

    return _ReplyRequest(
        comment_url=comment_url,
        parsed=parsed,
        message=_resolve_batch_message(item, index),
        resolve=_resolve_batch_flag(item, index, default_resolve),
    )


def _load_batch_requests(batch_path: str, default_resolve: bool) -> list[_ReplyRequest]:
    """Reads and pre-flight validates all entries before any GitHub call."""
    data = _read_batch_json(batch_path)
    if not isinstance(data, list) or not data:
        raise HandledError(
            "Batch input must be a non-empty JSON array of reply objects.",
            "Provide a JSON array with at least one object containing 'comment_url'"
            " and either 'message' or 'message_file'.",
        )

    requests: list[_ReplyRequest] = []
    errors: list[str] = []
    for index, item in enumerate(data):
        try:
            requests.append(_validate_batch_entry(item, index, default_resolve))
        except HandledError as e:
            errors.append(e.message)

    if errors:
        raise HandledError(
            f"Batch validation failed with {len(errors)} error(s): {'; '.join(errors)}",
            "Fix the invalid batch entries and rerun. No GitHub replies were posted.",
            details={"errors": errors},
        )
    return requests


def _format_batch_error(comment_url: str, exc: HandledError) -> dict[str, Any]:
    """Formats a per-entry failure result, preserving reply_id when posted."""
    entry: dict[str, Any] = {
        "comment_url": comment_url,
        "status": "error",
        "error": exc.message,
    }
    reply_id = exc.details.get("reply_id") if exc.details else None
    if reply_id is not None:
        entry["reply_id"] = reply_id
    return entry


def _execute_batch(requests: list[_ReplyRequest]) -> dict[str, Any]:
    """Posts validated reply requests sequentially and summarizes outcomes."""
    telemetry_ctx = _load_telemetry_context()
    results: list[dict[str, Any]] = []
    succeeded = 0
    failed = 0

    for request in requests:
        try:
            reply_summary = _post_reply(request, telemetry_ctx)
        except HandledError as e:
            failed += 1
            results.append(_format_batch_error(request.comment_url, e))
            continue

        succeeded += 1
        results.append({"comment_url": request.comment_url, "status": "success", **reply_summary})

    summary: dict[str, Any] = {
        "total": len(requests),
        "succeeded": succeeded,
        "failed": failed,
        "results": results,
    }
    if failed:
        raise HandledError(
            f"Batch reply completed with {failed} of {len(requests)} failure(s).",
            "Inspect 'details.results' before retrying. Do NOT re-post items with"
            " status 'success' or items that already have a 'reply_id' (for those,"
            " retry thread resolution only). Re-run only failed items without a 'reply_id'.",
            details=summary,
        )
    return summary


def reply_comment(args: argparse.Namespace) -> dict[str, Any]:
    """Posts single or batched replies to GitHub PR comment thread(s) with telemetry.

    Args:
        args: Parsed CLI namespace from `build_parser()`.

    Returns:
        Single reply summary dict, or batch summary dict (`total`, `succeeded`,
        `failed`, `results`).
    """
    batch_path, comment_url = _validate_cli_mode(args)
    if batch_path is not None:
        default_resolve = getattr(args, "resolve", False) is True
        requests = _load_batch_requests(batch_path, default_resolve)
        return _execute_batch(requests)

    request = _build_single_request(args, str(comment_url))
    return _post_reply(request, _load_telemetry_context())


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


def _resolve_replied_thread(parsed: dict[str, Any], response: Any) -> dict[str, Any]:
    """Resolves the review thread containing the replied-to comment.

    Args:
        parsed: Parsed comment URL components from `parse_comment_url`.
        response: GitHub API response of the posted reply.

    Returns:
        The `resolve_review_thread` result (`thread_id`, `is_resolved`).

    Raises:
        HandledError: If the thread cannot be resolved. The reply is already
            posted at that point, so the error details carry the reply ID.
    """
    try:
        return resolve_review_thread(
            parsed["owner"],
            parsed["repo"],
            int(parsed["pull_number"]),
            parsed["comment_id"],
            user_agent=_USER_AGENT,
        )
    except (GithubAuthError, GithubAPIError) as e:
        reply_id = response.get("id") if isinstance(response, dict) else None
        raise HandledError(
            f"Reply posted but failed to resolve its review thread: {e}",
            "Do NOT re-post the reply. Retry resolution only, via"
            " './tools/pr_review/review_pr_post_inline_comment.py"
            f" {parsed['owner']} {parsed['repo']} {parsed['pull_number']}"
            f" --resolve-thread {parsed['comment_id']}', after verifying you have"
            " permission to resolve review threads.",
            details={"reply_id": reply_id, "comment_id": parsed["comment_id"]},
        ) from e


def build_parser() -> argparse.ArgumentParser:
    """Builds the CLI argument parser for `reply_pr_comment`."""
    parser = argparse.ArgumentParser(
        description="Post single or batched replies to Pull Request review comment threads."
    )
    parser.add_argument(
        "comment_url",
        nargs="?",
        default=None,
        help="The URL of the GitHub comment to reply to (omit when using --batch).",
    )

    group = parser.add_mutually_exclusive_group()
    group.add_argument(
        "message",
        nargs="?",
        default=None,
        help="The message to post as a reply. Defaults to 'code changed'.",
    )
    group.add_argument(
        "-f",
        "--message-file",
        dest="message_file",
        help="Path to a file containing the reply message.",
    )
    parser.add_argument(
        "--batch",
        metavar="JSON_FILE",
        default=None,
        help="Path to a JSON file (or '-' for stdin) with an array of reply objects.",
    )
    parser.add_argument(
        "--resolve",
        action="store_true",
        help="After posting the reply, resolve the comment's review thread"
        " (in --batch mode, acts as the default for entries omitting 'resolve').",
    )
    return parser


def main() -> None:
    """Main entrypoint for reply_pr_comment tool."""
    run_tool(build_parser(), reply_comment)


if __name__ == "__main__":
    main()

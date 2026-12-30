#!/usr/bin/env python3
# Copyright 2026 Google LLC
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.
"""Computes base-vs-head LCOV line-coverage deltas for pull requests.

Emits a structured JSON payload consumed by `xmc-pr-reviewer` to detect when a
PR causes previously covered production lines to become uncovered (including
when a PR deletes or weakens tests without touching production code).

Pure percentage dilution from adding new production lines (which are already
gated by `diff-cover`) is recorded with `dilution_only: true` and does NOT set
`status: "DECREASED"`.
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

SCHEMA_VERSION = 1
MAX_REGRESSED_LINES_PER_FILE = 50
MAX_FILES_IN_REPORT = 100

# Matches `.bazelrc` `--instrumentation_filter` root packages.
INSTRUMENTED_BACKEND_ROOTS: frozenset[str] = frozenset(
    {"api", "cmd", "deploy", "examples", "internal", "pkg", "sdks", "tools"}
)

_BACKEND_TEST_RE = re.compile(
    r"(?:_test\.go$|_test\.py$|(?:^|/)test_[^/]+\.py$)",
    re.IGNORECASE,
)
_UI_TEST_RE = re.compile(
    r"^cmd/ui/.+(?:_test|\.(?:test|spec))\.[cm]?[jt]sx?$",
    re.IGNORECASE,
)
_UI_SCREENSHOT_TEST_RE = re.compile(
    r"^cmd/ui/screenshot_tests/|\.screenshot\.spec\.ts$",
    re.IGNORECASE,
)
_ANY_TEST_RE = re.compile(
    r"(?:_test\.go$|_test\.py$|(?:^|/)test_[^/]+\.py$|"
    r"(?:_test|\.(?:test|spec))\.[cm]?[jt]sx?$|^(?:test)/|"
    r"^cmd/ui/screenshot_tests/)",
    re.IGNORECASE,
)
_HUNK_U0_RE = re.compile(
    r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@",
)


def normalize_rel_path(path: str) -> str:
    """Normalizes a repository-relative path using forward slashes."""
    norm = (path or "").strip()
    if len(norm) >= 2 and norm.startswith('"') and norm.endswith('"'):
        norm = norm[1:-1].strip()
    norm = norm.replace("\\", "/")
    while norm.startswith(("./", "/")):
        norm = norm[2:] if norm.startswith("./") else norm[1:]
    return norm


def is_instrumented_backend_path(path: str) -> bool:
    """Returns True if `path` is a `.go`/`.py` file inside `.bazelrc`'s instrumented roots."""
    norm = normalize_rel_path(path)
    if not norm.endswith((".go", ".py")):
        return False
    root = norm.split("/", 1)[0]
    return root in INSTRUMENTED_BACKEND_ROOTS


def is_scope_test_file(path: str, scope: str) -> bool:
    """Returns True if `path` is a unit test file belonging to `scope` (`backend` or `ui`)."""
    norm = normalize_rel_path(path)
    if scope == "backend":
        return bool(_BACKEND_TEST_RE.search(norm)) and norm.endswith((".go", ".py"))
    if scope == "ui":
        if _UI_SCREENSHOT_TEST_RE.search(norm):
            return False
        return bool(_UI_TEST_RE.search(norm))
    raise ValueError(f"Unsupported scope: {scope!r}")


def is_any_test_file(path: str) -> bool:
    """Returns True if `path` is a test file (excluded from production coverage accounting)."""
    return bool(_ANY_TEST_RE.search(normalize_rel_path(path)))


def run_git(args: Sequence[str], *, cwd: Path) -> subprocess.CompletedProcess[str]:
    """Runs git with hooks disabled and raw unquoted paths."""
    return subprocess.run(
        ["git", "-c", "core.hooksPath=/dev/null", "-c", "core.quotePath=false", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        check=False,
    )


def _dir_has_build_file(cur: str, ref: str, *, repo_root: Path) -> bool:
    for build_name in ("BUILD.bazel", "BUILD"):
        candidate = f"{cur}/{build_name}"
        if ref == "WORKTREE":
            if (repo_root / candidate).is_file():
                return True
        elif run_git(["cat-file", "-e", f"{ref}:{candidate}"], cwd=repo_root).returncode == 0:
            return True
    return False


def _find_bazel_package_in_tree(
    rel_path: str,
    ref: str,
    *,
    repo_root: Path,
    dir_cache: dict[tuple[str, str], str | None] | None = None,
) -> str | None:
    """Finds the enclosing Bazel package (`//dir:all`) in `repo_root` or at git `ref`."""
    norm = normalize_rel_path(rel_path)
    cur = norm.rsplit("/", 1)[0] if "/" in norm else ""
    visited: list[tuple[str, str]] = []
    found: str | None = None
    while cur:
        key = (cur, ref)
        if dir_cache is not None and key in dir_cache:
            found = dir_cache[key]
            break
        if cur.split("/", 1)[0] not in INSTRUMENTED_BACKEND_ROOTS:
            break
        visited.append(key)
        if _dir_has_build_file(cur, ref, repo_root=repo_root):
            found = f"//{cur}:all"
            break
        cur = cur.rsplit("/", 1)[0] if "/" in cur else ""
    if dir_cache is not None:
        for key in visited:
            dir_cache[key] = found
    return found


def _process_trigger_diff_line(
    raw_line: str,
    *,
    scope: str,
    modified_tests: list[str],
    deleted_tests: list[str],
    added_tests: list[str],
    non_instrumented_tests: list[str],
    backend_code_paths: list[tuple[str, bool]],
) -> None:
    parts = raw_line.split("\t")
    status = parts[0].strip()
    if status.startswith(("R", "C")) and len(parts) >= 3:
        old_path = normalize_rel_path(parts[1])
        new_path = normalize_rel_path(parts[2])
        if is_instrumented_backend_path(old_path):
            backend_code_paths.append((old_path, True))
        if is_instrumented_backend_path(new_path):
            backend_code_paths.append((new_path, False))
        if is_scope_test_file(old_path, scope) or is_scope_test_file(new_path, scope):
            _record_test_change(
                new_path,
                status,
                scope=scope,
                modified_tests=modified_tests,
                deleted_tests=deleted_tests,
                added_tests=added_tests,
                non_instrumented_tests=non_instrumented_tests,
                old_path=old_path,
            )
        return

    if len(parts) < 2:
        return
    path = normalize_rel_path(parts[1])
    if is_instrumented_backend_path(path):
        backend_code_paths.append((path, status == "D"))
    if is_scope_test_file(path, scope):
        _record_test_change(
            path,
            status,
            scope=scope,
            modified_tests=modified_tests,
            deleted_tests=deleted_tests,
            added_tests=added_tests,
            non_instrumented_tests=non_instrumented_tests,
        )
    elif scope == "ui" and _UI_SCREENSHOT_TEST_RE.search(path) and status in ("M", "D", "T"):
        non_instrumented_tests.append(path)


def _resolve_affected_packages(
    backend_code_paths: Sequence[tuple[str, bool]],
    *,
    base_ref: str,
    repo_root: Path,
) -> list[str]:
    pkg_set: set[str] = set()
    dir_cache: dict[tuple[str, str], str | None] = {}
    for path, from_base in backend_code_paths:
        ref = base_ref if from_base else "WORKTREE"
        pkg = _find_bazel_package_in_tree(path, ref, repo_root=repo_root, dir_cache=dir_cache)
        if pkg is None and not from_base:
            pkg = _find_bazel_package_in_tree(
                path, base_ref, repo_root=repo_root, dir_cache=dir_cache
            )
        if pkg is not None:
            pkg_set.add(pkg)
    return sorted(pkg_set)


def _trigger_reason(
    *,
    should_run: bool,
    non_instrumented_tests: Sequence[str],
    added_tests: Sequence[str],
) -> str:
    if should_run:
        return "modified_or_deleted_test_files"
    if non_instrumented_tests:
        return "non_instrumented_test_files_only"
    if added_tests:
        return "added_test_files_only"
    return "no_test_modifications"


def detect_trigger(
    *,
    base_ref: str,
    head_ref: str,
    scope: str,
    repo_root: Path,
) -> dict[str, Any]:
    """Determines whether base-vs-head coverage delta must run for `scope`."""
    res = run_git(
        ["diff", "--name-status", "-M", "--diff-filter=ACMRDT", f"{base_ref}...{head_ref}"],
        cwd=repo_root,
    )
    if res.returncode != 0:
        raise RuntimeError(f"git diff --name-status failed: {res.stderr.strip()}")

    modified_tests: list[str] = []
    deleted_tests: list[str] = []
    added_tests: list[str] = []
    non_instrumented_tests: list[str] = []
    backend_code_paths: list[tuple[str, bool]] = []

    for raw_line in res.stdout.splitlines():
        if raw_line.strip():
            _process_trigger_diff_line(
                raw_line,
                scope=scope,
                modified_tests=modified_tests,
                deleted_tests=deleted_tests,
                added_tests=added_tests,
                non_instrumented_tests=non_instrumented_tests,
                backend_code_paths=backend_code_paths,
            )

    affected_packages = (
        _resolve_affected_packages(backend_code_paths, base_ref=base_ref, repo_root=repo_root)
        if scope == "backend"
        else []
    )
    should_run = bool(modified_tests or deleted_tests)
    if scope == "backend" and not affected_packages:
        should_run = False

    return {
        "schema_version": SCHEMA_VERSION,
        "scope": scope,
        "should_run": should_run,
        "reason": _trigger_reason(
            should_run=should_run,
            non_instrumented_tests=non_instrumented_tests,
            added_tests=added_tests,
        ),
        "modified_test_files": sorted(set(modified_tests)),
        "deleted_test_files": sorted(set(deleted_tests)),
        "added_test_files": sorted(set(added_tests)),
        "non_instrumented_test_files": sorted(set(non_instrumented_tests)),
        "affected_packages": affected_packages,
    }


def _record_test_change(
    path: str,
    status: str,
    *,
    scope: str,
    modified_tests: list[str],
    deleted_tests: list[str],
    added_tests: list[str],
    non_instrumented_tests: list[str],
    old_path: str | None = None,
) -> None:
    if (
        scope == "backend"
        and not is_instrumented_backend_path(path)
        and (old_path is None or not is_instrumented_backend_path(old_path))
    ):
        if status != "A" and not status.startswith("C"):
            non_instrumented_tests.append(path)
        return
    if status.startswith("R"):
        if old_path and is_scope_test_file(old_path, scope):
            deleted_tests.append(old_path)
        if is_scope_test_file(path, scope):
            added_tests.append(path)
        return
    if not is_scope_test_file(path, scope):
        return
    if status == "A" or status.startswith("C"):
        added_tests.append(path)
    elif status == "D":
        deleted_tests.append(path)
    else:
        modified_tests.append(path)


def normalize_lcov_path(raw_sf: str, src_roots: Sequence[str], *, repo_root: Path) -> str:
    """Maps an LCOV `SF:` entry to a repository-relative path when possible."""
    sf = normalize_rel_path(raw_sf)
    if not sf:
        return ""
    repo_str = normalize_rel_path(str(repo_root.resolve()))
    if sf.startswith(f"{repo_str}/"):
        sf = sf[len(repo_str) + 1 :]
    if (repo_root / sf).exists():
        return sf
    for root in src_roots:
        norm_root = normalize_rel_path(root).rstrip("/")
        if not norm_root or norm_root == ".":
            continue
        if sf.startswith(f"{norm_root}/"):
            return sf
        candidate = f"{norm_root}/{sf}"
        if (repo_root / candidate).exists():
            return candidate
    for root in src_roots:
        norm_root = normalize_rel_path(root).rstrip("/")
        if (
            norm_root
            and norm_root != "."
            and not sf.startswith(f"{norm_root}/")
            and sf.startswith(("app/", "src/"))
        ):
            return f"{norm_root}/{sf}"
    return sf


def parse_lcov(
    lcov_text: str,
    *,
    src_roots: Sequence[str] = (".",),
    repo_root: Path | None = None,
) -> dict[str, dict[int, int]]:
    """Parses LCOV `SF`/`DA` records into `{repo_rel_path: {line_no: hit_count}}`."""
    root = repo_root or Path.cwd()
    coverage: dict[str, dict[int, int]] = {}
    current_file = ""

    for raw_line in lcov_text.splitlines():
        line = raw_line.strip()
        if line.startswith("SF:"):
            current_file = normalize_lcov_path(line[3:], src_roots, repo_root=root)
            if current_file:
                coverage.setdefault(current_file, {})
            continue
        if line == "end_of_record":
            current_file = ""
            continue
        if not current_file or not line.startswith("DA:"):
            continue
        parts = line[3:].split(",")
        if len(parts) < 2:
            continue
        try:
            line_no = int(parts[0])
            hits = int(parts[1])
        except ValueError:
            continue
        if line_no <= 0:
            continue
        prev = coverage[current_file].get(line_no, 0)
        coverage[current_file][line_no] = prev + max(0, hits)

    return coverage


def parse_u0_hunks(diff_text: str) -> list[tuple[int, int, int, int]]:
    """Parses `git diff -U0` hunk headers into `(old_start, old_count, new_start, new_count)`."""
    hunks: list[tuple[int, int, int, int]] = []
    for line in diff_text.splitlines():
        match = _HUNK_U0_RE.match(line)
        if not match:
            continue
        old_start = int(match.group(1))
        old_count = int(match.group(2)) if match.group(2) is not None else 1
        new_start = int(match.group(3))
        new_count = int(match.group(4)) if match.group(4) is not None else 1
        hunks.append((old_start, old_count, new_start, new_count))
    return hunks


def map_unchanged_line(base_line: int, hunks: Sequence[tuple[int, int, int, int]]) -> int | None:
    """Maps a 1-based `base_line` to its head line, or `None` if modified/deleted by a hunk."""
    offset = 0
    for old_start, old_count, _new_start, new_count in hunks:
        if old_count == 0:
            # Pure insertion immediately after line `old_start`.
            if base_line <= old_start:
                return base_line + offset
            offset += new_count
            continue
        old_end = old_start + old_count - 1
        if base_line < old_start:
            return base_line + offset
        if old_start <= base_line <= old_end:
            return None
        offset += new_count - old_count
    return base_line + offset


def _collect_git_diff_maps(
    base_ref: str,
    head_ref: str,
    *,
    repo_root: Path,
) -> tuple[dict[str, str], set[str], set[str]]:
    """Returns `(renames_old_to_new, deleted_old_paths, modified_old_paths)`."""
    res = run_git(
        ["diff", "--name-status", "-M", f"{base_ref}...{head_ref}"],
        cwd=repo_root,
    )
    if res.returncode != 0:
        raise RuntimeError(f"git diff --name-status failed: {res.stderr.strip()}")
    renames: dict[str, str] = {}
    deleted: set[str] = set()
    modified: set[str] = set()
    for raw_line in res.stdout.splitlines():
        parts = raw_line.split("\t")
        if len(parts) < 2:
            continue
        status = parts[0].strip()
        old_path = normalize_rel_path(parts[1])
        if status.startswith("R") and len(parts) >= 3:
            new_path = normalize_rel_path(parts[2])
            renames[old_path] = new_path
            modified.add(old_path)
        elif status == "D":
            deleted.add(old_path)
        elif status in ("M", "T"):
            modified.add(old_path)
    return renames, deleted, modified


def _pct(hit: int, found: int) -> float:
    if found <= 0:
        return 100.0
    return round((hit / found) * 100.0, 2)


def _find_regressed_lines(
    base_lines: dict[int, int],
    head_lines: dict[int, int],
    *,
    head_present: bool,
    prod_changed: bool,
    hunks: Sequence[tuple[int, int, int, int]],
) -> list[int]:
    regressed: list[int] = []
    for b_line, b_hits in sorted(base_lines.items()):
        if b_hits <= 0:
            continue
        h_line = map_unchanged_line(b_line, hunks) if prod_changed else b_line
        if h_line is None:
            continue
        if not head_present or (h_line in head_lines and head_lines[h_line] <= 0):
            regressed.append(h_line)
    return regressed


def _compare_single_file(
    *,
    head_path: str,
    base_lines: dict[int, int],
    head_cov: dict[str, dict[int, int]],
    prod_changed: bool,
    hunks: Sequence[tuple[int, int, int, int]],
) -> tuple[int, int, int, int, int, dict[str, Any] | None]:
    # Process non-deleted files missing from `head_cov` as 0% covered so deleted
    # tests in multi-test packages or sole-importer UI `.ts` files are flagged.
    # Callers (e.g. `run-backend-tests`) must ensure `head_cov` covers all
    # affected packages before invoking comparison.
    head_present = head_path in head_cov
    head_lines = head_cov.get(head_path, {})
    regressed_all = _find_regressed_lines(
        base_lines,
        head_lines,
        head_present=head_present,
        prod_changed=prod_changed,
        hunks=hunks,
    )
    b_lf = len(base_lines)
    b_lh = sum(1 for v in base_lines.values() if v > 0)
    h_lf = len(head_lines) if head_present else b_lf
    h_lh = sum(1 for v in head_lines.values() if v > 0) if head_present else 0
    b_pct = _pct(b_lh, b_lf)
    h_pct = _pct(h_lh, h_lf)
    d_pp = round(h_pct - b_pct, 2)
    entry: dict[str, Any] | None = None
    if regressed_all or d_pp != 0.0:
        entry = {
            "path": head_path,
            "prod_changed": prod_changed,
            "base_lines_found": b_lf,
            "base_lines_hit": b_lh,
            "head_lines_found": h_lf,
            "head_lines_hit": h_lh,
            "base_pct": b_pct,
            "head_pct": h_pct,
            "delta_pp": d_pp,
            "regressed_lines_count": len(regressed_all),
            "regressed_lines": regressed_all[:MAX_REGRESSED_LINES_PER_FILE],
        }
    return b_lf, b_lh, h_lf, h_lh, len(regressed_all), entry


def compare_coverage(
    *,
    scope: str,
    base_cov: dict[str, dict[int, int]],
    head_cov: dict[str, dict[int, int]],
    base_sha: str,
    head_sha: str,
    renames: dict[str, str] | None = None,
    deleted_paths: set[str] | None = None,
    modified_paths: set[str] | None = None,
    hunks_by_base_path: dict[str, list[tuple[int, int, int, int]]] | None = None,
    deleted_test_targets: Sequence[str] = (),
    trigger_reason: str = "modified_or_deleted_test_files",
) -> dict[str, Any]:
    """Compares parsed base vs. head LCOV maps using regression-only decrease semantics."""
    renames_map = renames or {}
    deleted_set = deleted_paths or set()
    modified_set = modified_paths or set()
    hunks_map = hunks_by_base_path or {}
    deleted_targets = sorted({t.strip() for t in deleted_test_targets if t.strip()})
    total_base_lf = total_base_lh = total_head_lf = total_head_lh = total_regressed = 0
    file_entries: list[dict[str, Any]] = []

    for base_path in sorted(base_cov):
        head_path = renames_map.get(base_path, base_path)
        base_lines = base_cov[base_path]
        if (
            not base_lines
            or base_path in deleted_set
            or is_any_test_file(base_path)
            or is_any_test_file(head_path)
        ):
            continue
        prod_changed = base_path in modified_set
        b_lf, b_lh, h_lf, h_lh, reg_cnt, entry = _compare_single_file(
            head_path=head_path,
            base_lines=base_lines,
            head_cov=head_cov,
            prod_changed=prod_changed,
            hunks=hunks_map.get(base_path, []) if prod_changed else [],
        )
        total_base_lf += b_lf
        total_base_lh += b_lh
        total_head_lf += h_lf
        total_head_lh += h_lh
        total_regressed += reg_cnt
        if entry is not None:
            file_entries.append(entry)

    file_entries.sort(
        key=lambda e: (-int(e["regressed_lines_count"]), float(e["delta_pp"]), str(e["path"]))
    )

    base_pct = _pct(total_base_lh, total_base_lf)
    head_pct = _pct(total_head_lh, total_head_lf)
    delta_pp = round(head_pct - base_pct, 2)
    dilution_only = bool(total_regressed == 0 and not deleted_targets and delta_pp < 0.0)

    if total_regressed > 0 or deleted_targets:
        status = "DECREASED"
    elif total_head_lh > total_base_lh and delta_pp > 0.0:
        status = "INCREASED"
    else:
        status = "UNCHANGED"

    return {
        "schema_version": SCHEMA_VERSION,
        "scope": scope,
        "base_sha": base_sha,
        "head_sha": head_sha,
        "status": status,
        "trigger_reason": trigger_reason,
        "dilution_only": dilution_only,
        "summary": {
            "base_lines_found": total_base_lf,
            "base_lines_hit": total_base_lh,
            "head_lines_found": total_head_lf,
            "head_lines_hit": total_head_lh,
            "base_pct": base_pct,
            "head_pct": head_pct,
            "delta_pp": delta_pp,
            "regressed_existing_lines_count": total_regressed,
        },
        "files": file_entries[:MAX_FILES_IN_REPORT],
        "deleted_test_targets": deleted_targets,
    }


def build_status_payload(
    *,
    scope: str,
    status: str,
    base_sha: str,
    head_sha: str,
    trigger_reason: str,
    detail: str = "",
) -> dict[str, Any]:
    """Builds a minimal schema-compatible payload for skipped/non-instrumented/error cases."""
    payload: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "scope": scope,
        "base_sha": base_sha,
        "head_sha": head_sha,
        "status": status,
        "trigger_reason": trigger_reason,
        "dilution_only": False,
        "summary": {
            "base_lines_found": 0,
            "base_lines_hit": 0,
            "head_lines_found": 0,
            "head_lines_hit": 0,
            "base_pct": 0.0,
            "head_pct": 0.0,
            "delta_pp": 0.0,
            "regressed_existing_lines_count": 0,
        },
        "files": [],
        "deleted_test_targets": [],
    }
    if detail:
        payload["detail"] = detail
    return payload


def render_markdown_summary(payload: dict[str, Any]) -> str:
    """Renders a concise GitHub Actions job summary for a coverage-delta payload."""
    scope = payload["scope"]
    status = payload["status"]
    summary = payload["summary"]
    lines = [
        f"### Coverage Delta (`{scope}`): `{status}`",
        "",
        f"- **Base → Head**: `{payload['base_sha'][:10]}` → `{payload['head_sha'][:10]}`",
        (
            f"- **Lines Covered**: `{summary['base_lines_hit']}/{summary['base_lines_found']}` "
            f"(`{summary['base_pct']:.2f}%`) → "
            f"`{summary['head_lines_hit']}/{summary['head_lines_found']}` "
            f"(`{summary['head_pct']:.2f}%`, `{summary['delta_pp']:+.2f} pp`)"
        ),
        f"- **Regressed Existing Covered Lines**: `{summary['regressed_existing_lines_count']}`",
    ]
    if payload.get("dilution_only"):
        lines.append("- **Note**: Percentage delta is dilution-only from newly added lines.")
    if payload.get("detail"):
        lines.append(f"- **Detail**: {payload['detail']}")
    if payload.get("deleted_test_targets"):
        joined = ", ".join(f"`{t}`" for t in payload["deleted_test_targets"])
        lines.append(f"- **Packages Without Remaining Test Targets**: {joined}")

    regressed_files = [f for f in payload.get("files", []) if f.get("regressed_lines_count", 0) > 0]
    if regressed_files:
        lines.extend(
            [
                "",
                "| File | Base % | Head % | Delta | Regressed Lines |",
                "| :--- | ---: | ---: | ---: | :--- |",
            ]
        )
        for entry in regressed_files[:20]:
            sample = ", ".join(str(n) for n in entry["regressed_lines"][:10])
            extra = (
                f" (+{entry['regressed_lines_count'] - 10} more)"
                if entry["regressed_lines_count"] > 10
                else ""
            )
            lines.append(
                f"| `{entry['path']}` | {entry['base_pct']:.2f}% | {entry['head_pct']:.2f}% "
                f"| {entry['delta_pp']:+.2f} pp | `{sample}{extra}` |"
            )
    return "\n".join(lines) + "\n"


def _write_github_output(
    github_output: Path,
    values: dict[str, str],
) -> None:
    github_output.parent.mkdir(parents=True, exist_ok=True)
    with github_output.open("a", encoding="utf-8") as fh:
        for key, val in values.items():
            fh.write(f"{key}={val}\n")


def _write_outputs(payload: dict[str, Any], output: Path | None, summary_out: Path | None) -> None:
    rendered = json.dumps(payload, indent=2) + "\n"
    if output is not None:
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text(rendered, encoding="utf-8")
    if summary_out is not None:
        summary_out.parent.mkdir(parents=True, exist_ok=True)
        with summary_out.open("a", encoding="utf-8") as fh:
            fh.write(render_markdown_summary(payload))
    print(rendered, end="")


def _parse_args(argv: Sequence[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Compute base-vs-head LCOV coverage deltas.")
    parser.add_argument("--scope", choices=("backend", "ui"), required=True)
    parser.add_argument("--repo-root", type=Path, default=Path.cwd())
    parser.add_argument("--base-ref", default="origin/main")
    parser.add_argument("--head-ref", default="HEAD")
    parser.add_argument("--base-sha", default="")
    parser.add_argument("--head-sha", default="")
    parser.add_argument("--check-trigger", action="store_true")
    parser.add_argument("--github-output", type=Path, default=None)
    parser.add_argument("--packages-out", type=Path, default=None)
    parser.add_argument("--base-lcov", type=Path, default=None)
    parser.add_argument("--head-lcov", type=Path, default=None)
    parser.add_argument("--src-root", action="append", default=[])
    parser.add_argument("--deleted-test-target", action="append", default=[])
    parser.add_argument("--trigger-reason", default="modified_or_deleted_test_files")
    parser.add_argument("--status-override", default="")
    parser.add_argument("--detail", default="")
    parser.add_argument("--output", type=Path, default=None)
    parser.add_argument("--summary-out", type=Path, default=None)
    return parser.parse_args(argv)


def _read_lcov_arg(path: Path | None, flag: str) -> str | None:
    if path is None:
        return ""
    if not path.is_file():
        sys.stderr.write(f"Error: {flag} file not found: {path}\n")
        return None
    return path.read_text(encoding="utf-8")


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint."""
    args = _parse_args(argv)
    repo_root = args.repo_root.resolve()

    if args.check_trigger:
        result = detect_trigger(
            base_ref=args.base_ref,
            head_ref=args.head_ref,
            scope=args.scope,
            repo_root=repo_root,
        )
        if args.packages_out is not None:
            args.packages_out.parent.mkdir(parents=True, exist_ok=True)
            args.packages_out.write_text(
                "\n".join(result["affected_packages"])
                + ("\n" if result["affected_packages"] else ""),
                encoding="utf-8",
            )
        if args.github_output is not None:
            _write_github_output(
                args.github_output,
                {
                    "should_run": "true" if result["should_run"] else "false",
                    "reason": str(result["reason"]),
                    "non_instrumented": "true"
                    if result["non_instrumented_test_files"]
                    else "false",
                },
            )
        _write_outputs(result, args.output, None)
        return 0

    if args.status_override:
        payload = build_status_payload(
            scope=args.scope,
            status=args.status_override,
            base_sha=args.base_sha or args.base_ref,
            head_sha=args.head_sha or args.head_ref,
            trigger_reason=args.trigger_reason,
            detail=args.detail,
        )
        _write_outputs(payload, args.output, args.summary_out)
        return 0

    src_roots = tuple(args.src_root) if args.src_root else (".",)
    base_text = _read_lcov_arg(args.base_lcov, "--base-lcov")
    head_text = _read_lcov_arg(args.head_lcov, "--head-lcov")
    if base_text is None or head_text is None:
        return 1
    base_cov = parse_lcov(base_text, src_roots=src_roots, repo_root=repo_root)
    head_cov = parse_lcov(head_text, src_roots=src_roots, repo_root=repo_root)

    renames, deleted_paths, modified_paths = _collect_git_diff_maps(
        args.base_ref, args.head_ref, repo_root=repo_root
    )
    hunks_by_base: dict[str, list[tuple[int, int, int, int]]] = {}
    for base_path in sorted(modified_paths):
        if base_path not in base_cov or is_any_test_file(base_path):
            continue
        head_path = renames.get(base_path, base_path)
        diff_res = run_git(
            ["diff", "-M", "-U0", f"{args.base_ref}...{args.head_ref}", "--", base_path, head_path],
            cwd=repo_root,
        )
        if diff_res.returncode != 0:
            raise RuntimeError(
                f"git diff failed for {base_path} -> {head_path}: {diff_res.stderr.strip()}"
            )
        hunks_by_base[base_path] = parse_u0_hunks(diff_res.stdout)
    payload = compare_coverage(
        scope=args.scope,
        base_cov=base_cov,
        head_cov=head_cov,
        base_sha=args.base_sha or args.base_ref,
        head_sha=args.head_sha or args.head_ref,
        renames=renames,
        deleted_paths=deleted_paths,
        modified_paths=modified_paths,
        hunks_by_base_path=hunks_by_base,
        deleted_test_targets=args.deleted_test_target,
        trigger_reason=args.trigger_reason,
    )
    _write_outputs(payload, args.output, args.summary_out)
    return 0


if __name__ == "__main__":
    sys.exit(main())

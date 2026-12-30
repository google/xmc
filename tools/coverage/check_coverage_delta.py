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

Emits a structured JSON payload detecting when previously covered production
lines become uncovered. Git-diff line mapping, `--status-override`/Markdown
summaries, and `--check-trigger` detection are layered in follow-up stacked PRs.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from collections.abc import Iterable, Sequence
from pathlib import Path
from typing import Any

SCHEMA_VERSION = 1
MAX_REGRESSED_LINES_PER_FILE = 50
MAX_FILES_IN_REPORT = 100

_ANY_TEST_RE = re.compile(
    r"(?:_test\.go$|_test\.py$|(?:^|/)test_[^/]+\.py$|"
    r"(?:_test|\.(?:test|spec))\.[cm]?[jt]sx?$|^(?:test)/|"
    r"^cmd/ui/screenshot_tests/)",
    re.IGNORECASE,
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


def is_any_test_file(path: str) -> bool:
    """Returns True if `path` is a test file (excluded from production coverage accounting)."""
    return bool(_ANY_TEST_RE.search(normalize_rel_path(path)))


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
            line_no, hits = int(parts[0]), int(parts[1])
        except ValueError:
            continue
        if line_no <= 0:
            continue
        coverage[current_file][line_no] = coverage[current_file].get(line_no, 0) + max(0, hits)

    return coverage


def _pct(hit: int, found: int) -> float:
    return 100.0 if found <= 0 else round((hit / found) * 100.0, 2)


def _file_belongs_to_deleted_target(path: str, deleted_packages: Iterable[str]) -> bool:
    return any(pkg and path.startswith(f"{pkg}/") for pkg in deleted_packages)


def _packages_from_targets(targets: Iterable[str]) -> list[str]:
    prefixes: list[str] = []
    for raw in targets:
        t = raw.strip().removeprefix("//")
        pkg = t.split(":", 1)[0].rstrip("/")
        if pkg and pkg not in prefixes:
            prefixes.append(pkg)
    return prefixes


def _find_regressed_lines(
    base_lines: dict[int, int],
    head_lines: dict[int, int],
    *,
    head_present: bool,
    in_deleted_pkg: bool,
) -> list[int]:
    regressed: list[int] = []
    for line_no, b_hits in sorted(base_lines.items()):
        if b_hits <= 0:
            continue
        if (not head_present and in_deleted_pkg) or (
            line_no in head_lines and head_lines[line_no] <= 0
        ):
            regressed.append(line_no)
    return regressed


def _compare_single_file(
    *,
    head_path: str,
    base_lines: dict[int, int],
    head_cov: dict[str, dict[int, int]],
    deleted_pkg_prefixes: Sequence[str],
) -> tuple[int, int, int, int, int, dict[str, Any] | None] | None:
    in_deleted_pkg = _file_belongs_to_deleted_target(head_path, deleted_pkg_prefixes)
    head_present = head_path in head_cov
    if not head_present and not in_deleted_pkg:
        return None
    head_lines = head_cov.get(head_path, {})
    regressed_all = _find_regressed_lines(
        base_lines, head_lines, head_present=head_present, in_deleted_pkg=in_deleted_pkg
    )
    b_lf = len(base_lines)
    b_lh = sum(1 for v in base_lines.values() if v > 0)
    h_lf = len(head_lines) if head_present else b_lf
    h_lh = sum(1 for v in head_lines.values() if v > 0) if head_present else 0
    b_pct, h_pct = _pct(b_lh, b_lf), _pct(h_lh, h_lf)
    d_pp = round(h_pct - b_pct, 2)
    entry: dict[str, Any] | None = None
    if regressed_all or d_pp != 0.0:
        entry = {
            "path": head_path,
            "prod_changed": False,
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
    deleted_test_targets: Sequence[str] = (),
    trigger_reason: str = "modified_or_deleted_test_files",
) -> dict[str, Any]:
    """Compares parsed base vs. head LCOV maps using regression-only decrease semantics."""
    deleted_targets = sorted({t.strip() for t in deleted_test_targets if t.strip()})
    deleted_pkg_prefixes = _packages_from_targets(deleted_targets)
    total_base_lf = total_base_lh = total_head_lf = total_head_lh = total_regressed = 0
    file_entries: list[dict[str, Any]] = []

    for base_path in sorted(base_cov):
        base_lines = base_cov[base_path]
        if not base_lines or is_any_test_file(base_path):
            continue
        compared = _compare_single_file(
            head_path=base_path,
            base_lines=base_lines,
            head_cov=head_cov,
            deleted_pkg_prefixes=deleted_pkg_prefixes,
        )
        if compared is None:
            continue
        b_lf, b_lh, h_lf, h_lh, reg_cnt, entry = compared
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


def _write_outputs(payload: dict[str, Any], output: Path | None) -> None:
    rendered = json.dumps(payload, indent=2) + "\n"
    if output is not None:
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text(rendered, encoding="utf-8")
    print(rendered, end="")


def _parse_args(argv: Sequence[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Compute base-vs-head LCOV coverage deltas.")
    parser.add_argument("--scope", choices=("backend", "ui"), required=True)
    parser.add_argument("--repo-root", type=Path, default=Path.cwd())
    parser.add_argument("--base-sha", default="")
    parser.add_argument("--head-sha", default="")
    parser.add_argument("--base-lcov", type=Path, default=None)
    parser.add_argument("--head-lcov", type=Path, default=None)
    parser.add_argument("--src-root", action="append", default=[])
    parser.add_argument("--deleted-test-target", action="append", default=[])
    parser.add_argument("--trigger-reason", default="modified_or_deleted_test_files")
    parser.add_argument("--output", type=Path, default=None)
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
    src_roots = tuple(args.src_root) if args.src_root else (".",)
    base_text = _read_lcov_arg(args.base_lcov, "--base-lcov")
    head_text = _read_lcov_arg(args.head_lcov, "--head-lcov")
    if base_text is None or head_text is None:
        return 1
    payload = compare_coverage(
        scope=args.scope,
        base_cov=parse_lcov(base_text, src_roots=src_roots, repo_root=repo_root),
        head_cov=parse_lcov(head_text, src_roots=src_roots, repo_root=repo_root),
        base_sha=args.base_sha or "base",
        head_sha=args.head_sha or "head",
        deleted_test_targets=args.deleted_test_target,
        trigger_reason=args.trigger_reason,
    )
    _write_outputs(payload, args.output)
    return 0


if __name__ == "__main__":
    sys.exit(main())

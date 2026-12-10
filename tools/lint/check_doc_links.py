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

"""Lint verifying relative links, `#anchor` fragments, and OSS URL hygiene in Markdown docs.

Scans tracked `*.md` files outside `.agents/` (which `check_agent_doc_paths.py`
checks separately) and fails when:
- A relative Markdown link target does not exist in the git index or escapes the repo.
- A `#anchor` fragment on a repository `.md` target (including same-file `#anchor`
  links, excluding links with `?query` strings) does not match any GFM heading slug
  or explicit HTML `<a name="...">` / `id="..."` anchor.
- A non-code Markdown line contains a `file://` URI, `corp.google.com` host, or
  `http(s)://go/...` / `//go/...` corporate shortlink.
"""

from __future__ import annotations

import argparse
import dataclasses
import html
import posixpath
import re
import sys
import unicodedata
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any
from urllib.parse import unquote

_REPO_ROOT = Path(__file__).resolve().parents[2]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from tools.common.tool_utils import HandledError, run_tool  # noqa: E402
from tools.lint.check_agent_doc_paths import (  # noqa: E402
    INLINE_CODE_RE,
    iter_unfenced_lines,
    list_tracked_files,
    tracked_paths,
)

_LINK_TAIL_RE = re.compile(r'^\s*(?:(?:"[^"]*"|\'[^\']*\')\s*)?\)')
_REF_DEF_RE = re.compile(r"^\s{0,3}\[[^\]]+\]:\s*(<[^>]+>|[^\s]+)")
_SCHEME_RE = re.compile(r"^[a-z][a-z0-9+.-]+:", re.IGNORECASE)
_FORBIDDEN_URL_RE = re.compile(
    r"file://[^\s)>'\"]+|[A-Za-z0-9.-]*corp\.google\.com\b|(?:https?://|(?<![A-Za-z0-9:/])//)go/[A-Za-z0-9_./-]+",
    re.IGNORECASE,
)
_HEADING_RE = re.compile(r"^\s{0,3}(#{1,6})(?:[ \t]+(.*?))?[ \t]*$")
_TRAILING_HASHES_RE = re.compile(r"[ \t]+#+$")
_MD_IMAGE_RE = re.compile(r"!\[[^\]]*\]\([^)]*\)")
_MD_INLINE_LINK_RE = re.compile(r"\[([^\]]*)\]\([^)]*\)")
_MD_REF_LINK_RE = re.compile(r"!?\[([^\]]+)\]\[[^\]]*\]")
_MD_EMPHASIS_UNDERSCORE_RE = re.compile(r"(?<!\w)_([^_]+?)_(?!\w)")
_HTML_TAG_RE = re.compile(r"<[^>]+>")
_HTML_ANCHOR_RE = re.compile(
    r"""<[^>]*\s(?:id|name)\s*=\s*(?:"([^"]+)"|'([^']+)'|([^\s"'=<>`]+))""",
    re.IGNORECASE,
)


@dataclasses.dataclass(frozen=True)
class DocViolation:
    """A broken relative link or forbidden internal URL in a Markdown document."""

    doc: str
    line: int
    kind: str
    target: str


def is_checked_doc(path: str) -> bool:
    """Return whether a tracked path is a Markdown doc covered by this linter."""
    return path.endswith(".md") and not path.startswith(".agents/")


def iter_prose_lines(text: str) -> Iterator[tuple[int, str]]:
    """Yield (1-based line number, line without inline code) outside fenced blocks."""
    for lineno, line in iter_unfenced_lines(text):
        yield lineno, INLINE_CODE_RE.sub("", line)


def _parse_link_destination(prose: str, start: int) -> str | None:
    """Parse an inline Markdown link destination immediately following `](`."""
    i = start
    while i < len(prose) and prose[i] in " \t":
        i += 1
    if i < len(prose) and prose[i] == "<":
        end = prose.find(">", i + 1)
        if end == -1 or not _LINK_TAIL_RE.match(prose[end + 1 :]):
            return None
        return prose[i + 1 : end]
    depth = 0
    j = i
    while j < len(prose):
        ch = prose[j]
        if ch in " \t":
            break
        if ch == "(":
            depth += 1
        elif ch == ")":
            if depth == 0:
                return prose[i:j] if j > i else None
            depth -= 1
        j += 1
    if j > i and depth == 0 and _LINK_TAIL_RE.match(prose[j:]):
        return prose[i:j]
    return None


def extract_link_targets(prose: str) -> list[str]:
    """Extract inline link, linked-image, and reference-definition targets from a line."""
    targets: list[str] = []
    pos = 0
    while (idx := prose.find("](", pos)) != -1:
        dest = _parse_link_destination(prose, idx + 2)
        if dest is not None:
            targets.append(dest)
        pos = idx + 2
    ref_match = _REF_DEF_RE.match(prose)
    if ref_match:
        targets.append(ref_match.group(1))
    return targets


def _strip_html_outside_code(heading: str) -> str:
    """Strip HTML tags and unescape entities outside inline code spans."""
    parts: list[str] = []
    pos = 0
    for match in INLINE_CODE_RE.finditer(heading):
        segment = html.unescape(_HTML_TAG_RE.sub("", heading[pos : match.start()]))
        parts.append(_MD_EMPHASIS_UNDERSCORE_RE.sub(r"\1", segment))
        parts.append(match.group(0))
        pos = match.end()
    tail = html.unescape(_HTML_TAG_RE.sub("", heading[pos:]))
    parts.append(_MD_EMPHASIS_UNDERSCORE_RE.sub(r"\1", tail))
    return "".join(parts)


def _strip_heading_markdown(heading: str) -> str:
    """Strip inline Markdown link/code/HTML wrappers while keeping visible text."""
    text = _strip_html_outside_code(heading)
    text = _MD_IMAGE_RE.sub("", text)
    text = _MD_INLINE_LINK_RE.sub(r"\1", text)
    text = _MD_REF_LINK_RE.sub(r"\1", text)
    return INLINE_CODE_RE.sub(lambda match: match.group(2), text)


def slugify_gfm_heading(heading: str) -> str:
    """Compute a GitHub-flavored Markdown anchor slug for a heading line."""
    normalized = unicodedata.normalize("NFC", _strip_heading_markdown(heading.strip())).lower()
    out: list[str] = []
    for ch in normalized:
        if ch == " ":
            out.append("-")
        elif ch in ("-", "_") or (
            ch != "\ufe0f" and unicodedata.category(ch)[0] in ("L", "N", "M")
        ):
            out.append(ch)
    return "".join(out)


def extract_markdown_anchors(text: str) -> frozenset[str]:
    """Extract GFM heading slugs and explicit HTML anchors outside fenced blocks."""
    anchors: set[str] = set()
    counts: dict[str, int] = {}
    for _, line in iter_unfenced_lines(text):
        for match in _HTML_ANCHOR_RE.finditer(INLINE_CODE_RE.sub("", line)):
            anchor = match.group(1) or match.group(2) or match.group(3)
            if anchor:
                anchors.add(anchor)
        heading_match = _HEADING_RE.match(line)
        if not heading_match or not heading_match.group(2):
            continue
        raw_heading = _TRAILING_HASHES_RE.sub("", heading_match.group(2).strip())
        base_slug = slugify_gfm_heading(raw_heading)
        if not base_slug:
            continue
        idx = counts.get(base_slug, 0)
        slug = base_slug if idx == 0 else f"{base_slug}-{idx}"
        while slug in anchors:
            idx += 1
            slug = f"{base_slug}-{idx}"
        counts[base_slug] = idx + 1
        anchors.add(slug)
    return frozenset(anchors)


@dataclasses.dataclass(frozen=True)
class _ParsedTarget:
    """Classified and split Markdown link target."""

    kind: str
    path_part: str = ""
    fragment: str | None = None
    is_same_doc: bool = False
    has_query: bool = False


def _parse_target(raw_target: str) -> _ParsedTarget:
    """Strip angle brackets, classify target scheme, and split path/query/fragment."""
    stripped = raw_target.strip("<>")
    if not stripped:
        return _ParsedTarget(kind="empty")
    if stripped.lower().startswith("file://"):
        return _ParsedTarget(kind="forbidden_url", path_part=stripped.rstrip(".,;:"))
    if stripped.startswith("//") or _SCHEME_RE.match(stripped):
        return _ParsedTarget(kind="external")
    base, has_hash, raw_frag = stripped.partition("#")
    fragment = (unquote(raw_frag) or None) if has_hash else None
    if not base:
        return _ParsedTarget(kind="repo", fragment=fragment, is_same_doc=True)
    raw_path, has_query, _ = base.partition("?")
    return _ParsedTarget(
        kind="repo",
        path_part=unquote(raw_path),
        fragment=fragment,
        has_query=bool(has_query),
    )


def extract_link_fragment(raw_target: str) -> str | None:
    """Return the URL-decoded `#fragment` for a non-external link without query, or None."""
    parsed = _parse_target(raw_target)
    if parsed.kind != "repo" or parsed.has_query:
        return None
    return parsed.fragment


def _resolve_parsed_target(doc: str, parsed: _ParsedTarget) -> tuple[str, str | None]:
    """Resolve a pre-classified Markdown link target relative to doc."""
    if parsed.kind in ("empty", "external") or parsed.is_same_doc:
        return "", None
    if parsed.kind == "forbidden_url":
        return parsed.path_part, "forbidden_url"
    if not parsed.path_part:
        return "", None
    if parsed.path_part.startswith("/"):
        joined = posixpath.normpath(parsed.path_part.lstrip("/"))
    else:
        doc_dir = posixpath.dirname(doc)
        joined = posixpath.normpath(
            posixpath.join(doc_dir, parsed.path_part) if doc_dir else parsed.path_part
        )
    if joined == ".." or joined.startswith("../"):
        return joined, "escapes_repo"
    return ("" if joined == "." else joined), None


def resolve_repo_target(doc: str, raw_target: str) -> tuple[str, str | None]:
    """Resolve a Markdown link target relative to doc.

    Returns:
        Tuple of (resolved_repo_path, error_kind) where error_kind is None if
        the link is external, anchor-only, or resolves cleanly within the repo.
    """
    return _resolve_parsed_target(doc, _parse_target(raw_target))


def _check_target_fragment(
    doc: str,
    lineno: int,
    parsed: _ParsedTarget,
    resolved: str,
    existing: frozenset[str],
    anchor_lookup: Callable[[str], frozenset[str]],
) -> DocViolation | None:
    """Validate `#fragment` on a repository Markdown link target."""
    if parsed.has_query or parsed.fragment is None:
        return None
    target_doc = doc if parsed.is_same_doc else resolved
    if not target_doc or not target_doc.endswith(".md") or target_doc not in existing:
        return None
    if parsed.fragment in anchor_lookup(target_doc):
        return None
    violation_target = (
        f"#{parsed.fragment}" if parsed.is_same_doc else f"{target_doc}#{parsed.fragment}"
    )
    return DocViolation(doc=doc, line=lineno, kind="missing_anchor", target=violation_target)


def find_line_violations(
    doc: str,
    lineno: int,
    prose: str,
    existing: frozenset[str],
    anchor_lookup: Callable[[str], frozenset[str]] | None = None,
) -> list[DocViolation]:
    """Collect broken-link, missing-anchor, and forbidden-URL violations from one line."""
    violations: list[DocViolation] = []
    for raw_target in extract_link_targets(prose):
        parsed = _parse_target(raw_target)
        resolved, err_kind = _resolve_parsed_target(doc, parsed)
        if err_kind is not None:
            violations.append(DocViolation(doc=doc, line=lineno, kind=err_kind, target=resolved))
        elif resolved and resolved not in existing:
            violations.append(
                DocViolation(doc=doc, line=lineno, kind="missing_target", target=resolved)
            )
        elif anchor_lookup is not None:
            anchor_violation = _check_target_fragment(
                doc, lineno, parsed, resolved, existing, anchor_lookup
            )
            if anchor_violation is not None:
                violations.append(anchor_violation)
    for url_match in _FORBIDDEN_URL_RE.finditer(prose):
        url = url_match.group(0).rstrip(".,;:")
        if not any(v.target == url and v.line == lineno for v in violations):
            violations.append(DocViolation(doc=doc, line=lineno, kind="forbidden_url", target=url))
    return violations


def scan_docs(repo_root: Path, docs: list[str], existing: frozenset[str]) -> list[DocViolation]:
    """Scan all tracked Markdown docs outside `.agents/` for link and URL issues."""
    violations: list[DocViolation] = []
    cache: dict[str, frozenset[str]] = {}

    def anchor_lookup(target_doc: str) -> frozenset[str]:
        if target_doc not in cache:
            target_path = repo_root / target_doc
            if target_path.is_file():
                text = target_path.read_text(encoding="utf-8", errors="replace")
                cache[target_doc] = extract_markdown_anchors(text)
            else:
                cache[target_doc] = frozenset()
        return cache[target_doc]

    for doc in docs:
        doc_path = repo_root / doc
        if not doc_path.is_file():
            continue
        text = doc_path.read_text(encoding="utf-8", errors="replace")
        cache[doc] = extract_markdown_anchors(text)
        for lineno, prose in iter_prose_lines(text):
            violations.extend(find_line_violations(doc, lineno, prose, existing, anchor_lookup))
    return violations


def check_doc_links(args: argparse.Namespace) -> dict[str, Any]:
    """Validate relative links and public URL hygiene in repository Markdown docs."""
    repo_root = Path(args.repo_root).resolve()
    files = list_tracked_files(repo_root)
    docs = sorted(f for f in files if is_checked_doc(f))
    violations = scan_docs(repo_root, docs, tracked_paths(files))
    if violations:
        raise HandledError(
            f"Found {len(violations)} broken Markdown link(s), missing anchor(s), or internal URL(s).",
            "Fix broken relative Markdown links against tracked files/directories, update or add "
            "matching heading/HTML anchors for `#anchor` fragments, and remove local file:// or "
            "corporate URLs.",
            details={"violations": [dataclasses.asdict(v) for v in violations]},
        )
    return {"docs_scanned": len(docs), "violations": 0}


def main() -> None:
    """CLI entrypoint."""
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--repo-root", default=str(_REPO_ROOT), help="Repository root.")
    run_tool(parser, check_doc_links)


if __name__ == "__main__":
    main()

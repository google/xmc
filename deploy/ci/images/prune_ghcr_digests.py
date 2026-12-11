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

"""Prunes stale untagged GHCR versions while protecting OCI child and attestation manifests."""

from __future__ import annotations

import argparse
import base64
import json
import os
import re
import subprocess
import sys
from collections import deque
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib import error, parse, request

import render_bake_vars

_Run = Callable[..., subprocess.CompletedProcess[str]]
_Open = Callable[..., Any]
_RUN: _Run = subprocess.run
_DEFAULT_VERSIONS = Path(__file__).resolve().parent / "versions.json"
_CMD_TIMEOUT, _HTTP_TIMEOUT = 60, 30
_DIGEST_RE = re.compile(r"^sha256:[0-9a-f]{64}\Z")
_OCI, _DKR = "application/vnd.oci.image", "application/vnd.docker.distribution.manifest"
_OCI_IDX = f"{_OCI}.index.v1+json"
_ACCEPT = f"{_OCI_IDX}, {_DKR}.list.v2+json, {_OCI}.manifest.v1+json, {_DKR}.v2+json"
_NOT_FOUND = object()


def _pkg_url(org: str, pkg: str, suffix: str = "") -> str:
    return f"/orgs/{org}/packages/container/{parse.quote(pkg, safe='')}/versions{suffix}"


def _tags(ver: Mapping[str, Any]) -> Sequence[Any] | None:
    """Returns container tags list when present, or ``None`` if metadata is missing/null."""
    meta = ver.get("metadata")
    cont = meta.get("container") if isinstance(meta, Mapping) else None
    tags = cont.get("tags") if isinstance(cont, Mapping) else None
    return tags if isinstance(tags, Sequence) and not isinstance(tags, str) else None


def _run_gh_api(cmd: list[str], label: str, runner: _Run = _RUN) -> str | None:
    try:
        proc = runner(cmd, capture_output=True, text=True, check=False, timeout=_CMD_TIMEOUT)
    except subprocess.SubprocessError as exc:
        raise RuntimeError(f"gh api {label} failed: {exc}") from exc
    if proc.returncode == 0:
        return proc.stdout or ""
    stderr = (proc.stderr or "").strip()
    if "HTTP 404" in stderr or "404 Not Found" in stderr:
        return None
    raise RuntimeError(f"gh api {label} failed: {stderr}")


def parse_pinned_digests(manifest: Mapping[str, Any]) -> set[str]:
    """Extracts pinned image digests from ``versions.json['images']``."""
    images = manifest.get("images")
    if images is None:
        return set()
    if not isinstance(images, Mapping):
        raise ValueError("Manifest 'images' field must be a JSON object.")
    pinned: set[str] = set()
    for name, entry in images.items():
        if not isinstance(entry, Mapping):
            raise ValueError(f"Manifest images['{name}'] must be a JSON object.")
        if (digest := entry.get("digest")) is not None:
            if not isinstance(digest, str) or not _DIGEST_RE.match(digest):
                raise ValueError(f"Manifest images['{name}'].digest must match sha256:<64 hex>.")
            pinned.add(digest)
    return pinned


def list_package_versions(org: str, pkg: str, runner: _Run = _RUN) -> list[dict[str, Any]] | None:
    """Lists all GHCR package versions across all pages via ``gh api --slurp``, or ``None`` on 404."""
    ep = _pkg_url(org, pkg)
    stdout = _run_gh_api(["gh", "api", "--paginate", "--slurp", ep], f"list {pkg}", runner)
    if stdout is None:
        return None
    pages = json.loads(stdout or "[]")
    if not isinstance(pages, list):
        raise ValueError(f"Unexpected gh api --slurp payload for {pkg}.")
    return [x for p in pages for x in (p if isinstance(p, list) else [p]) if isinstance(x, dict)]


def fetch_ghcr_bearer_token(repo: str, gh_token: str, opener: _Open = request.urlopen) -> str:
    """Exchanges ``gh_token`` for a GHCR Registry v2 pull Bearer token."""
    scope = parse.quote(f"repository:{repo}:pull", safe=":/")
    req = request.Request(f"https://ghcr.io/token?scope={scope}")
    if gh_token:
        creds = base64.b64encode(f"x-access-token:{gh_token}".encode()).decode("ascii")
        req.add_header("Authorization", f"Basic {creds}")
    with opener(req, timeout=_HTTP_TIMEOUT) as resp:
        token = json.loads(resp.read().decode("utf-8")).get("token")
    if not isinstance(token, str) or not token:
        raise RuntimeError(f"GHCR token endpoint returned no token for {repo}.")
    return token


def _get_json(url: str, tok: str, accept: str, ok404: bool, opener: _Open) -> Any:
    req = request.Request(url, headers={"Authorization": f"Bearer {tok}", "Accept": accept})
    try:
        with opener(req, timeout=_HTTP_TIMEOUT) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except error.HTTPError as exc:
        if ok404 and exc.code == 404:
            return _NOT_FOUND
        raise RuntimeError(f"Registry request failed ({exc.code}) for {url}") from exc
    return data if isinstance(data, dict) else None


def resolve_referenced_digests(
    repo: str, root_digests: set[str], bearer_token: str, opener: _Open = request.urlopen
) -> set[str]:
    """Resolves transitive OCI child manifests and referrers for ``root_digests``."""
    protected, queue = set(root_digests), deque(sorted(root_digests))
    base, referrers_ok = f"https://ghcr.io/v2/{repo}", True
    while queue:
        d = queue.popleft()
        doc = _get_json(f"{base}/manifests/{d}", bearer_token, _ACCEPT, False, opener)
        refs = (
            _get_json(f"{base}/referrers/{d}", bearer_token, _OCI_IDX, True, opener)
            if referrers_ok
            else None
        )
        if refs is _NOT_FOUND:
            referrers_ok, refs = False, None
        for src in (doc, refs):
            for entry in (src.get("manifests") or ()) if isinstance(src, Mapping) else ():
                child = entry.get("digest") if isinstance(entry, Mapping) else None
                if isinstance(child, str) and child not in protected:
                    protected.add(child)
                    queue.append(child)
    return protected


def select_stale_versions(
    versions: Sequence[Mapping[str, Any]],
    *,
    cutoff: datetime,
    pinned_digests: set[str],
    referenced_resolver: Callable[[set[str]], set[str]],
    keep_newest: int = 5,
) -> list[dict[str, Any]]:
    """Returns known-untagged versions older than ``cutoff`` that are not pinned or referenced."""
    ordered = sorted(versions, key=lambda v: str(v.get("created_at", "")), reverse=True)
    # Fail closed: unknown/null metadata (`tags is None`) is treated as protected, never untagged.
    roots = set(pinned_digests) | {
        v["name"]
        for i, v in enumerate(ordered)
        if isinstance(v.get("name"), str)
        and (i < keep_newest or (tags := _tags(v)) is None or bool(tags))
    }
    cands = [
        dict(v)
        for v in ordered[keep_newest:]
        if (tags := _tags(v)) is not None
        and not tags
        and isinstance(v.get("name"), str)
        and v["name"] not in roots
        and v.get("created_at")
        and datetime.fromisoformat(str(v["created_at"])) < cutoff
    ]
    if not cands:
        return []
    resolvable = roots & {v["name"] for v in ordered if isinstance(v.get("name"), str)}
    protected = roots | (referenced_resolver(resolvable) if resolvable else set())
    return [v for v in cands if v["name"] not in protected]


def delete_package_version(org: str, pkg: str, ver_id: int | str, runner: _Run = _RUN) -> bool:
    """Deletes one GHCR package version via ``gh api``; returns False if already absent (404)."""
    ep = _pkg_url(org, pkg, f"/{ver_id}")
    return (
        _run_gh_api(["gh", "api", "-X", "DELETE", ep], f"delete {pkg} {ver_id}", runner) is not None
    )


def _prune_package(args: argparse.Namespace, pkg: str, pinned: set[str], cutoff: datetime) -> None:
    pkg_name = f"{args.repo}/{pkg}"
    versions = list_package_versions(args.org, pkg_name)
    if versions is None:
        print(
            f"::warning::GHCR package {pkg_name} not found (HTTP 404);"
            " verify the package exists and grants this repository Actions access."
        )
        return
    if not versions:
        print(f"Summary for {pkg_name}: versions=0 stale=0 deleted=0 absent=0")
        return
    repo = f"{args.org}/{pkg_name}"

    def _resolve(digests: set[str]) -> set[str]:
        tok = fetch_ghcr_bearer_token(repo, os.environ.get("GH_TOKEN", ""))
        return resolve_referenced_digests(repo, digests, tok)

    stale = select_stale_versions(
        versions,
        cutoff=cutoff,
        pinned_digests=pinned,
        referenced_resolver=_resolve,
        keep_newest=args.keep_newest,
    )
    deleted = absent = 0
    for ver in stale:
        ver_label = f"{ver['id']} ({ver.get('name')}) of {pkg_name}"
        if args.dry_run:
            print(f"[dry-run] Would prune stale version {ver_label}")
        elif delete_package_version(args.org, pkg_name, ver["id"]):
            deleted += 1
            print(f"Deleted stale version {ver_label}")
        else:
            absent += 1
            print(f"Skipped already-absent version {ver_label} (HTTP 404)")
    print(
        f"Summary for {pkg_name}: versions={len(versions)} stale={len(stale)}"
        f" deleted={deleted} absent={absent} dry_run={args.dry_run}"
    )


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint that prunes stale untagged GHCR digests safely."""
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--org", default="google", help="GitHub org owning the GHCR packages.")
    p.add_argument("--repo", default="xmc", help="Repository prefix under the org.")
    p.add_argument(
        "--retention-days",
        type=int,
        default=30,
        help="Minimum age in days before an unreferenced untagged version is eligible for pruning.",
    )
    p.add_argument(
        "--keep-newest",
        type=int,
        default=5,
        help="Newest raw package versions to always keep (~5 per multi-manifest build, not images).",
    )
    p.add_argument(
        "--versions", type=Path, default=_DEFAULT_VERSIONS, help="Path to versions.json."
    )
    p.add_argument("--dry-run", action="store_true", help="Log stale versions without deleting.")
    p.add_argument("packages", nargs="+", help="Package suffixes under <repo>/ (e.g. ci-base).")
    args = p.parse_args(argv)
    try:
        if args.retention_days < 0 or args.keep_newest < 0:
            raise ValueError("--retention-days and --keep-newest must be non-negative.")
        pinned = parse_pinned_digests(render_bake_vars.load_manifest(args.versions))
        cutoff = datetime.now(UTC) - timedelta(days=args.retention_days)
        for pkg in args.packages:
            _prune_package(args, pkg, pinned, cutoff)
    except (OSError, RuntimeError, ValueError, KeyError, json.JSONDecodeError) as exc:
        print(f"GHCR PRUNE ERROR: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

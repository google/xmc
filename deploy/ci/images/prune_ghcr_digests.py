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
import functools
import json
import os
import subprocess
import sys
from collections import deque
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib import error, parse, request

import render_bake_vars

_Runner = Callable[..., subprocess.CompletedProcess[str]]
_Opener = Callable[[request.Request], Any]
_DEFAULT_VERSIONS = Path(__file__).resolve().parent / "versions.json"
_OCI = "application/vnd.oci.image"
_DOCKER = "application/vnd.docker.distribution.manifest"
_MANIFEST_ACCEPT = (
    f"{_OCI}.index.v1+json, {_DOCKER}.list.v2+json, {_OCI}.manifest.v1+json, {_DOCKER}.v2+json"
)
_REFERRERS_ACCEPT = f"{_OCI}.index.v1+json"


def _pkg_endpoint(org: str, package_name: str, suffix: str = "") -> str:
    return f"/orgs/{org}/packages/container/{parse.quote(package_name, safe='')}/versions{suffix}"


def _run_gh_api(cmd: list[str], label: str, runner: _Runner = subprocess.run) -> str | None:
    proc = runner(cmd, capture_output=True, text=True, check=False)
    if proc.returncode == 0:
        return proc.stdout or ""
    stderr = (proc.stderr or "").strip()
    if "HTTP 404" in stderr or "404 Not Found" in stderr:
        return None
    raise RuntimeError(f"gh api {label} failed: {stderr}")


def parse_pinned_digests(manifest: Mapping[str, Any]) -> set[str]:
    """Extracts pinned image digests from ``versions.json['images']``."""
    images = manifest.get("images") or {}
    if not isinstance(images, Mapping):
        raise ValueError("Manifest 'images' field must be a JSON object.")
    pinned: set[str] = set()
    for name, entry in images.items():
        if not isinstance(entry, Mapping):
            raise ValueError(f"Manifest images['{name}'] must be a JSON object.")
        digest = entry.get("digest")
        if digest is not None:
            if not isinstance(digest, str) or not digest.startswith("sha256:"):
                raise ValueError(f"Manifest images['{name}'].digest must be a 'sha256:...' string.")
            pinned.add(digest)
    return pinned


def list_package_versions(
    org: str, package_name: str, runner: _Runner = subprocess.run
) -> list[dict[str, Any]]:
    """Lists all GHCR package versions across all pages via ``gh api --slurp``."""
    ep = _pkg_endpoint(org, package_name)
    stdout = _run_gh_api(["gh", "api", "--paginate", "--slurp", ep], f"list {package_name}", runner)
    if stdout is None:
        return []
    pages = json.loads(stdout or "[]")
    if not isinstance(pages, list):
        raise ValueError(f"Unexpected gh api --slurp payload for {package_name}.")
    return [
        x for pg in pages for x in (pg if isinstance(pg, list) else [pg]) if isinstance(x, dict)
    ]


def fetch_ghcr_bearer_token(
    repository: str, gh_token: str, opener: _Opener = request.urlopen
) -> str:
    """Exchanges ``gh_token`` for a GHCR Registry v2 pull Bearer token."""
    scope = parse.quote(f"repository:{repository}:pull", safe=":/")
    req = request.Request(f"https://ghcr.io/token?scope={scope}")
    if gh_token:
        creds = base64.b64encode(f"x-access-token:{gh_token}".encode()).decode("ascii")
        req.add_header("Authorization", f"Basic {creds}")
    with opener(req) as resp:
        token = json.loads(resp.read().decode("utf-8")).get("token")
    if not isinstance(token, str) or not token:
        raise RuntimeError(f"GHCR token endpoint returned no token for {repository}.")
    return token


def _get_json(
    url: str, token: str, accept: str, allow_404: bool, opener: _Opener
) -> dict[str, Any] | None:
    req = request.Request(url, headers={"Authorization": f"Bearer {token}", "Accept": accept})
    try:
        with opener(req) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except error.HTTPError as exc:
        if allow_404 and exc.code == 404:
            return None
        raise RuntimeError(f"Registry request failed ({exc.code}) for {url}") from exc
    return data if isinstance(data, dict) else None


def resolve_referenced_digests(
    repository: str, root_digests: set[str], bearer_token: str, opener: _Opener = request.urlopen
) -> set[str]:
    """Resolves transitive OCI child manifests and referrers for ``root_digests``."""
    protected, queue = set(root_digests), deque(sorted(root_digests))
    base = f"https://ghcr.io/v2/{repository}"
    while queue:
        d = queue.popleft()
        doc = _get_json(f"{base}/manifests/{d}", bearer_token, _MANIFEST_ACCEPT, False, opener)
        refs = _get_json(f"{base}/referrers/{d}", bearer_token, _REFERRERS_ACCEPT, True, opener)
        for source in (doc, refs):
            for entry in source.get("manifests", ()) if source else ():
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
    """Returns untagged versions older than ``cutoff`` that are not pinned or OCI-referenced."""
    ordered = sorted(versions, key=lambda v: str(v.get("created_at", "")), reverse=True)
    roots = set(pinned_digests) | {
        ver["name"]
        for idx, ver in enumerate(ordered)
        if isinstance(ver.get("name"), str)
        and (idx < keep_newest or bool(ver.get("metadata", {}).get("container", {}).get("tags")))
    }
    resolvable = roots & {v["name"] for v in ordered if isinstance(v.get("name"), str)}
    protected = roots | (referenced_resolver(resolvable) if resolvable else set())
    return [
        dict(ver)
        for ver in ordered[keep_newest:]
        if not ver.get("metadata", {}).get("container", {}).get("tags")
        and isinstance(ver.get("name"), str)
        and ver["name"] not in protected
        and ver.get("created_at")
        and datetime.fromisoformat(str(ver["created_at"]).replace("Z", "+00:00")) < cutoff
    ]


def delete_package_version(
    org: str, package_name: str, version_id: int | str, runner: _Runner = subprocess.run
) -> None:
    """Deletes one GHCR package version via ``gh api``, tolerating only HTTP 404."""
    cmd = ["gh", "api", "-X", "DELETE", _pkg_endpoint(org, package_name, f"/{version_id}")]
    _run_gh_api(cmd, f"delete {package_name} version {version_id}", runner)


def _prune_package(
    args: argparse.Namespace, pkg: str, pinned: set[str], cutoff: datetime, gh_token: str
) -> None:
    pkg_name = f"{args.repo}/{pkg}"
    versions = list_package_versions(args.org, pkg_name)
    if not versions:
        return
    repo_path = f"{args.org}/{pkg_name}"
    bearer = fetch_ghcr_bearer_token(repo_path, gh_token)
    resolve = functools.partial(resolve_referenced_digests, repo_path, bearer_token=bearer)
    for ver in select_stale_versions(
        versions,
        cutoff=cutoff,
        pinned_digests=pinned,
        referenced_resolver=resolve,
        keep_newest=args.keep_newest,
    ):
        print(f"Pruning stale version {ver['id']} ({ver.get('name')}) of {pkg_name}")
        if not args.dry_run:
            delete_package_version(args.org, pkg_name, ver["id"])


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint that prunes stale untagged GHCR digests safely."""
    p = argparse.ArgumentParser(description=__doc__)
    for flag, default in (("--org", "google"), ("--repo", "xmc")):
        p.add_argument(flag, default=default)
    for flag, int_default in (("--retention-days", 30), ("--keep-newest", 5)):
        p.add_argument(flag, type=int, default=int_default)
    p.add_argument("--versions", type=Path, default=_DEFAULT_VERSIONS)
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("packages", nargs="+")
    args = p.parse_args(argv)
    try:
        pinned = parse_pinned_digests(render_bake_vars.load_manifest(args.versions))
        cutoff = datetime.now(UTC) - timedelta(days=args.retention_days)
        for pkg in args.packages:
            _prune_package(args, pkg, pinned, cutoff, os.environ.get("GH_TOKEN", ""))
    except (OSError, RuntimeError, ValueError, KeyError, json.JSONDecodeError) as exc:
        print(f"GHCR PRUNE ERROR: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

# XMC GHCR CI Runner Images

This directory defines the layered `linux/amd64` Docker images published to GitHub Packages (`ghcr.io/google/xmc/ci-*`) for accelerating XMC GitHub Actions workflows on GitHub-hosted `ubuntu-latest` runners.

## Image Topology

- [`Dockerfile.base`](Dockerfile.base) (`ci-base`): Pinned `ubuntu:24.04` digest, core CLI utilities, standalone Python 3.13 (`/opt/python`), and Node.js 22 (`/opt/node`).
- [`Dockerfile.lint`](Dockerfile.lint) (`ci-lint`): Extends `ci-base` with Go, Ruff, Mypy, Go-compiled `golangci-lint`, `actionlint`, `buildifier`, `addlicense`, `shellcheck`, Terraform, TFLint (+ pre-cached Google plugin), Helm v3, and Trivy.
- [`Dockerfile.playwright`](Dockerfile.playwright) (`ci-playwright`): Extends `ci-base` with native Ubuntu 24.04 Chromium system libraries, Playwright Chromium at `/ms-playwright`, Karma `CHROME_BIN` symlink, and pre-installed Python `playwright`, `requests`, and `absl-py`.
- [`Dockerfile.cloud`](Dockerfile.cloud) (`ci-cloud`): Extends `ci-base` with Google Cloud CLI (`gke-gcloud-auth-plugin`), static Docker CLI client, and `/opt/xmc-tools/bin/` (`gcluster`, `terraform`, `kubectl`, `helm`, `kind`, `bazelisk`/`bazel`).
- [`Dockerfile.e2e`](Dockerfile.e2e) (`ci-e2e`): Combines `ci-playwright` with `ci-cloud` tools plus `build-essential`, `openssl`, and `patch` for headless KinD + Playwright E2E runs.

## Single Source of Truth

All base image digests, pinned CI/SDK tool versions, and SHA-256 checksums live in [`versions.json`](versions.json). [`render_bake_vars.py`](render_bake_vars.py) feeds those values into [`docker-bake.hcl`](docker-bake.hcl) with no duplicated version pins, except the fallback `ARG BASE_IMAGE` default in [`Dockerfile.base`](Dockerfile.base) (retained for standalone `docker build` and static `trivy config` scanning, and parity-checked by `render_bake_vars_test.py`). Supporting OS `apt` packages and helper Python runtime libraries (`requests`, `absl-py`) resolve from Ubuntu/PyPI.

Once images are published, `versions.json["images"]` records pinned image references using the schema `{"ci-base": {"digest": "sha256:..."}, ...}` (read by [`prune_ghcr_digests.py`](prune_ghcr_digests.py) to protect pinned digests and their OCI child/attestation manifests from retention pruning).

## Local Build & Verification

Build and smoke-test any target locally (`--shm-size=2g` is required for headless Chromium in `ci-playwright` and `ci-e2e`):

```bash
python3 deploy/ci/images/render_bake_vars.py --output /tmp/bake-vars.json
docker buildx bake -f deploy/ci/images/docker-bake.hcl -f /tmp/bake-vars.json --load ci-lint
docker run --rm --shm-size=2g \
  -v "${PWD}/deploy/ci/images:/smoke:ro" \
  ghcr.io/google/xmc/ci-lint:local \
  python3 /smoke/verify_image.py --role lint --versions /smoke/versions.json
```

## Publishing Pipeline

[`.github/workflows/ci-images.yml`](../../../.github/workflows/ci-images.yml) builds, smoke-tests, and Trivy-scans images on PRs (`push: false`). On `main` pushes, weekly Sunday 03:00 UTC uncached security rebuilds, and `workflow_dispatch` on `main`, it publishes digest-pinned, provenance/SBOM-attested images to `ghcr.io/google/xmc/ci-*`, parses pushed digests from Buildx's `--metadata-file` via [`collect_digests.py`](collect_digests.py), attests OCI provenance via `actions/attest-build-provenance`, and runs [`prune_ghcr_digests.py`](prune_ghcr_digests.py) to delete stale (>30d) unreferenced untagged versions.

### Published Tags & Retention Policy

- **Published tags (`main` runs, resolved via [`plan_build.py`](plan_build.py))**: each published build pushes three tags per target — `sha-<12>` (commit SHA prefix), `<YYYYMMDD>-<run_number>` (UTC build date + run number), and floating `main`. Local-only verification runs tag `pr-<number>` on pull requests and `dev-<12>` on non-`main` `workflow_dispatch` runs.
- **Retention pruning ([`prune_ghcr_digests.py`](prune_ghcr_digests.py))**: runs with `--retention-days 30 --keep-newest 5`, where `--keep-newest` protects the newest 5 *raw GHCR package versions* (~5 manifests per multi-manifest/attested build, not 5 logical images). Tagged versions, digests pinned in `versions.json["images"]`, their transitive OCI child/referrer manifests, and versions with missing/null container metadata are never pruned. When a repository's `/referrers` endpoint returns HTTP 404, subsequent `/referrers` probes are skipped for that run.
- **Tag-expiration follow-up**: because `sha-<12>` and `<YYYYMMDD>-<run_number>` tags are currently permanent, tagged indexes remain BFS roots across runs until a future tag-expiration policy (expiring old `sha-*`/date tags while preserving `main` and `versions.json`-pinned digests) lands in #1882.

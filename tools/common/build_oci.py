# Copyright 2025 Google LLC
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

"""Tool for building OCI container image tarballs from compiled binaries."""

import argparse
import hashlib
import json
import logging
import os
import struct
import sys
import tarfile
import tempfile
from collections.abc import Sequence
from pathlib import Path

_LOGGER = logging.getLogger(__name__)

_REPO_ROOT = Path(__file__).resolve().parent.parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from tools.common.tool_utils import HandledError, run_tool  # noqa: E402

# Permission modes for files in the container layer.
# 0o755 represents owner read/write/execute, group/others read/execute.
EXEC_PERMISSION = 0o755
# 0o644 represents owner read/write, group/others read-only.
FILE_PERMISSION = 0o644

_CONTAINER_CA_BUNDLE_PATH = "etc/ssl/certs/ca-certificates.crt"
_DEFAULT_CA_BUNDLE_PATHS: tuple[str, ...] = (
    "/etc/ssl/certs/ca-certificates.crt",
    "/etc/pki/tls/certs/ca-bundle.crt",
    "/etc/ssl/ca-bundle.pem",
    "/etc/ssl/cert.pem",
)


def get_sha256(filepath: str) -> str:
    """Computes the SHA256 checksum of a file in binary mode."""
    with open(filepath, "rb") as f:
        try:
            if hasattr(hashlib, "file_digest"):
                return hashlib.file_digest(f, "sha256").hexdigest()
        except (TypeError, ValueError):
            pass
        h = hashlib.sha256()
        while chunk := f.read(65536):
            h.update(chunk)
        return h.hexdigest()


_ELF_MACHINE_ARCH = {
    62: "amd64",  # EM_X86_64
    183: "arm64",  # EM_AARCH64
    3: "386",  # EM_386
    40: "arm",  # EM_ARM
}


def detect_elf_architecture(binary_path: str) -> str | None:
    """Detects architecture of an ELF binary. Returns 'amd64', 'arm64', or None."""
    try:
        with open(binary_path, "rb") as f:
            header = f.read(64)
            if len(header) < 52 or header[0:4] != b"\x7fELF":
                return None
            ei_data = header[5]
            if ei_data not in (1, 2):
                return None
            endian = "<H" if ei_data == 1 else ">H"
            (e_machine,) = struct.unpack(endian, header[18:20])
            return _ELF_MACHINE_ARCH.get(e_machine)
    except Exception as e:
        _LOGGER.debug("Failed to detect ELF architecture for %s: %s", binary_path, e)
    return None


def _resolve_valid_regular_file(path: str) -> str | None:
    """Dereferences path and returns it if it points to a non-empty regular file."""
    try:
        real_path = os.path.realpath(path)
        if os.path.isfile(real_path) and os.path.getsize(real_path) > 0:
            return real_path
    except OSError:
        return None
    return None


def resolve_ca_bundle_path(
    ca_bundle: str | None = None,
    search_paths: Sequence[str] | None = None,
) -> str:
    """Resolves and validates a dereferenced, non-empty root CA bundle file path.

    Args:
        ca_bundle: Optional explicit path to a root CA bundle file. When omitted,
            searches ``search_paths`` (or default host CA paths) for the first
            valid non-empty regular file.
        search_paths: Optional ordered host paths to probe when ``ca_bundle`` is
            not given. Defaults to ``_DEFAULT_CA_BUNDLE_PATHS``.

    Returns:
        Absolute, symlink-dereferenced path to a non-empty regular CA bundle file.

    Raises:
        HandledError: If the explicit CA bundle is missing, empty, or invalid, or
            if none of ``search_paths`` resolves to a valid non-empty regular file.
    """
    if ca_bundle is not None:
        real_path = _resolve_valid_regular_file(ca_bundle)
        if real_path is None:
            raise HandledError(
                f"Root CA bundle path is missing, empty, or not a regular file: {ca_bundle}",
                "Provide a valid, non-empty PEM CA bundle file via --ca-bundle.",
            )
        return real_path

    candidates = _DEFAULT_CA_BUNDLE_PATHS if search_paths is None else search_paths
    for candidate in candidates:
        real_path = _resolve_valid_regular_file(candidate)
        if real_path is not None:
            return real_path

    searched = ", ".join(candidates)
    raise HandledError(
        f"No valid non-empty root CA bundle found in host paths: [{searched}]",
        "Install system CA certificates (e.g. the ca-certificates package) on the build host.",
    )


def extract_migration_version(migration_files: list[str] | None) -> int:
    """Extracts the highest numeric migration version from SQL file paths."""
    if not migration_files:
        return 0
    return max(
        (
            int(prefix)
            for path in migration_files
            if (prefix := Path(path).name.partition("_")[0]).isdigit()
        ),
        default=0,
    )


def _resolve_version_arg(explicit_version: int | None, migration_files: list[str] | None) -> int:
    """Resolves a positive integer schema version from an explicit value or file list."""
    if explicit_version is not None:
        return max(explicit_version, 0)
    if migration_files:
        return extract_migration_version(migration_files)
    return 0


def build_schema_labels(args: argparse.Namespace) -> dict[str, str]:
    """Builds OCI image schema version labels from CLI arguments."""
    labels: dict[str, str] = {}
    ess_ver = _resolve_version_arg(
        getattr(args, "ess_schema_version", None),
        getattr(args, "ess_migrations", None),
    )
    if ess_ver > 0:
        labels["xmc.google.com/ess-schema-version"] = str(ess_ver)

    xid_ver = _resolve_version_arg(
        getattr(args, "xid_schema_version", None),
        getattr(args, "xid_migrations", None),
    )
    if xid_ver > 0:
        labels["xmc.google.com/xid-schema-version"] = str(xid_ver)

    return labels


def _add_root_file_to_tar(tar: tarfile.TarFile, src_path: str, arcname: str, mode: int) -> None:
    real_src_path = os.path.realpath(src_path)
    info = tar.gettarinfo(real_src_path, arcname=arcname)
    info.uid = 0
    info.gid = 0
    info.uname = "root"
    info.gname = "root"
    info.mode = mode
    with open(real_src_path, "rb") as f:
        tar.addfile(info, f)


def _create_layer_tarball(
    layer_tar_path: str, real_binary_path: str, binary_name: str, real_ca_path: str
) -> None:
    try:
        with tarfile.open(layer_tar_path, "w") as tar:
            _add_root_file_to_tar(tar, real_binary_path, f"app/{binary_name}", EXEC_PERMISSION)
            _add_root_file_to_tar(tar, real_ca_path, _CONTAINER_CA_BUNDLE_PATH, FILE_PERMISSION)
    except Exception as e:
        raise HandledError(
            f"Failed to create layer tarball: {e}",
            "Check directory write permissions and ensure the binary and CA bundle"
            " paths are valid files.",
        ) from e


def _write_json_file(path: str, payload: object, label: str) -> None:
    try:
        with open(path, "w") as f:
            json.dump(payload, f)
    except Exception as e:
        raise HandledError(
            f"Failed to write {label} JSON: {e}",
            "Check disk space and write permissions in the current working directory.",
        ) from e


def build_oci(args: argparse.Namespace) -> dict[str, object]:
    """Packages a binary into an OCI container image tarball."""
    binary_path = args.binary_path
    binary_name = args.binary_name
    image_tag = args.image_tag
    output_tar = args.output_tar

    if not os.path.exists(binary_path):
        raise HandledError(
            f"Binary path not found: {binary_path}",
            "Ensure that the binary is built and exists at the specified path before"
            " running build_oci.py.",
        )

    real_binary_path = os.path.realpath(binary_path)
    arch = detect_elf_architecture(real_binary_path)
    if not arch:
        raise HandledError(
            f"The binary at {binary_path} is not a valid Linux ELF file, or its"
            " architecture is unsupported.",
            "When building container images, please ensure the binary is"
            " cross-compiled for Linux (e.g. using"
            " --platforms=@io_bazel_rules_go//go/toolchain:linux_amd64).",
        )

    real_ca_path = resolve_ca_bundle_path(args.ca_bundle)

    with tempfile.TemporaryDirectory() as tmpdir:
        layer_tar_path = os.path.join(tmpdir, "layer.tar")
        _create_layer_tarball(layer_tar_path, real_binary_path, binary_name, real_ca_path)
        layer_sha = get_sha256(layer_tar_path)
        labels = build_schema_labels(args)
        container_config: dict[str, object] = {
            "Entrypoint": [f"/app/{binary_name}"],
            "Env": ["PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"],
        }
        if labels:
            container_config["Labels"] = labels

        config = {
            "config": container_config,
            "created": "1970-01-01T00:00:00Z",
            "architecture": arch,
            "os": "linux",
            "rootfs": {"type": "layers", "diff_ids": [f"sha256:{layer_sha}"]},
        }
        config_json_path = os.path.join(tmpdir, "config.json")
        _write_json_file(config_json_path, config, "config")
        config_sha = get_sha256(config_json_path)
        final_config_path = os.path.join(tmpdir, f"{config_sha}.json")
        os.rename(config_json_path, final_config_path)

        manifest = [
            {
                "Config": f"{config_sha}.json",
                "RepoTags": [image_tag],
                "Layers": ["layer.tar"],
            }
        ]
        manifest_json_path = os.path.join(tmpdir, "manifest.json")
        _write_json_file(manifest_json_path, manifest, "manifest")

        try:
            with tarfile.open(output_tar, "w") as tar:
                tar.add(layer_tar_path, arcname="layer.tar")
                tar.add(final_config_path, arcname=f"{config_sha}.json")
                tar.add(manifest_json_path, arcname="manifest.json")
        except Exception as e:
            raise HandledError(
                f"Failed to compile final OCI tarball: {e}",
                "Check permissions and ensure the target directory for output_tar"
                " exists and is writeable.",
            ) from e

    return {
        "output_tar": output_tar,
        "image_tag": image_tag,
        "layer_sha256": layer_sha,
        "config_sha256": config_sha,
        "labels": labels,
    }


def main() -> None:
    """Main entrypoint parsing CLI arguments and executing OCI build."""
    parser = argparse.ArgumentParser(
        description=(
            "Build a loadable OCI container image tarball containing a binary and"
            " root CA certificates."
        )
    )
    parser.add_argument("binary_path", help="Path to the binary file to package.")
    parser.add_argument(
        "binary_name",
        help="Name of the binary inside the container (placed under /app/).",
    )
    parser.add_argument("image_tag", help="OCI image tag to apply (e.g. 'my-image:latest').")
    parser.add_argument("output_tar", help="Path where the output OCI tarball should be saved.")
    parser.add_argument(
        "--ca-bundle",
        default=None,
        help=(
            "Optional path to a root CA certificate bundle to package at"
            " /etc/ssl/certs/ca-certificates.crt (defaults to auto-discovering the"
            " host system CA bundle)."
        ),
    )
    parser.add_argument("--ess-migrations", nargs="*", default=None)
    parser.add_argument("--xid-migrations", nargs="*", default=None)
    parser.add_argument("--ess-schema-version", type=int, default=None)
    parser.add_argument("--xid-schema-version", type=int, default=None)
    run_tool(parser, build_oci)


if __name__ == "__main__":
    main()

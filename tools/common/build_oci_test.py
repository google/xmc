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

"""Unit tests for build_oci tool."""

import argparse
import io
import json
import os
import tarfile
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from tools.common.build_oci import (
    EXEC_PERMISSION,
    FILE_PERMISSION,
    _build_parser,
    build_oci,
    build_schema_labels,
    detect_elf_architecture,
    main,
    resolve_ca_bundle_path,
)
from tools.common.tool_utils import HandledError

_EM_X86_64 = 62
_EM_AARCH64 = 183
_CA_CERT_ARCNAME = "etc/ssl/certs/ca-certificates.crt"
_SAMPLE_CA_PEM = (
    b"-----BEGIN CERTIFICATE-----\n"
    b"MIIBIjANBgkqhkiG9w0BAQEFAAOCAQ8AMIIBCgKCAQEAtestrootcabundle\n"
    b"-----END CERTIFICATE-----\n"
)


class TestBuildOci(unittest.TestCase):
    """Test cases for build_oci functions."""

    def setUp(self):
        super().setUp()
        self._tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmpdir.cleanup)
        self.root = Path(self._tmpdir.name)

    def _write_elf_binary(self, name: str, machine: int, payload: bytes = b"binary-body") -> Path:
        header = bytearray(64)
        header[0:4] = b"\x7fELF"
        header[5] = 1  # Little endian
        header[18] = machine
        path = self.root / name
        path.write_bytes(bytes(header) + payload)
        return path

    def _write_file(self, rel_path: str, content: bytes) -> Path:
        path = self.root / rel_path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
        return path

    def _make_args(
        self,
        binary_path: Path | str,
        output_tar: Path | str | None = None,
        binary_name: str = "test-service",
        image_tag: str = "test-service:latest",
        ca_bundle: str | None = None,
        ess_schema_version: int | None = None,
        xid_schema_version: int | None = None,
    ) -> argparse.Namespace:
        target_tar = output_tar if output_tar is not None else self.root / "out.tar"
        argv = [str(binary_path), binary_name, image_tag, str(target_tar)]
        if ca_bundle is not None:
            argv.extend(["--ca-bundle", ca_bundle])
        if ess_schema_version is not None:
            argv.extend(["--ess-schema-version", str(ess_schema_version)])
        if xid_schema_version is not None:
            argv.extend(["--xid-schema-version", str(xid_schema_version)])
        return _build_parser().parse_args(argv)

    def _read_oci_tarball(
        self, output_tar: Path
    ) -> tuple[
        list[dict[str, object]], dict[str, object], dict[str, tuple[tarfile.TarInfo, bytes]]
    ]:
        with tarfile.open(output_tar, "r") as outer:
            manifest_file = outer.extractfile("manifest.json")
            self.assertIsNotNone(manifest_file)
            assert manifest_file is not None
            manifest = json.loads(manifest_file.read().decode("utf-8"))

            config_name = manifest[0]["Config"]
            config_file = outer.extractfile(config_name)
            self.assertIsNotNone(config_file)
            assert config_file is not None
            config = json.loads(config_file.read().decode("utf-8"))

            layer_file = outer.extractfile("layer.tar")
            self.assertIsNotNone(layer_file)
            assert layer_file is not None
            layer_bytes = layer_file.read()

        layer_entries: dict[str, tuple[tarfile.TarInfo, bytes]] = {}
        with tarfile.open(fileobj=io.BytesIO(layer_bytes), mode="r") as layer:
            for member in layer.getmembers():
                extracted = layer.extractfile(member)
                data = extracted.read() if extracted is not None else b""
                layer_entries[member.name] = (member, data)

        return manifest, config, layer_entries

    def _assert_regular_root_file(
        self,
        entries: dict[str, tuple[tarfile.TarInfo, bytes]],
        arcname: str,
        expected_mode: int,
        expected_bytes: bytes,
    ) -> None:
        self.assertIn(arcname, entries)
        member, content = entries[arcname]
        self.assertTrue(member.isreg(), f"{arcname} must be archived as a regular file")
        self.assertFalse(member.issym(), f"{arcname} must not be archived as a symlink")
        self.assertEqual(member.linkname, "")
        self.assertEqual(member.mode, expected_mode)
        self.assertEqual(member.uid, 0)
        self.assertEqual(member.gid, 0)
        self.assertEqual(member.uname, "root")
        self.assertEqual(member.gname, "root")
        self.assertEqual(content, expected_bytes)

    def test_detect_elf_architecture_amd64(self):
        """Test detect_elf_architecture returns amd64 for x86_64 ELF binary."""
        binary = self._write_elf_binary("amd64_bin", _EM_X86_64)
        self.assertEqual(detect_elf_architecture(str(binary)), "amd64")

    def test_detect_elf_architecture_arm64(self):
        """Test detect_elf_architecture returns arm64 for aarch64 ELF binary."""
        binary = self._write_elf_binary("arm64_bin", _EM_AARCH64)
        self.assertEqual(detect_elf_architecture(str(binary)), "arm64")

    def test_detect_elf_architecture_non_elf(self):
        """Test detect_elf_architecture returns None for non-ELF binary."""
        non_elf = self._write_file("not_elf", b"NOT_AN_ELF_FILE_FOR_SURE")
        self.assertIsNone(detect_elf_architecture(str(non_elf)))

    def test_build_oci_binary_not_found(self):
        """Test build_oci raises HandledError when binary path does not exist."""
        args = self._make_args(self.root / "missing_binary")

        with self.assertRaises(HandledError) as ctx:
            build_oci(args)

        self.assertIn("Binary path not found", ctx.exception.message)
        self.assertIn("Ensure that the binary is built", ctx.exception.instruction)

    def test_build_oci_failure_non_elf(self):
        """Test build_oci failure when binary is not a valid ELF file."""
        non_elf = self._write_file("not_elf", b"NOT_AN_ELF_FILE")
        args = self._make_args(non_elf)

        with self.assertRaises(HandledError) as ctx:
            build_oci(args)

        self.assertIn("is not a valid Linux ELF file", ctx.exception.message)
        self.assertIn("ensure the binary is cross-compiled", ctx.exception.instruction)

    def test_build_oci_success_amd64_regular_ca_bundle(self):
        """Test successful amd64 build packages binary and regular CA bundle."""
        binary = self._write_elf_binary("svc_amd64", _EM_X86_64)
        ca_bundle = self._write_file("host/ca-certificates.crt", _SAMPLE_CA_PEM)
        output_tar = self.root / "amd64.tar"
        args = self._make_args(binary, output_tar=output_tar)

        with patch("tools.common.build_oci._DEFAULT_CA_BUNDLE_PATHS", (str(ca_bundle),)):
            res = build_oci(args)

        self.assertEqual(res["output_tar"], str(output_tar))
        self.assertEqual(res["image_tag"], "test-service:latest")

        manifest, config, layer_entries = self._read_oci_tarball(output_tar)
        self.assertEqual(manifest[0]["Config"], f"{res['config_sha256']}.json")
        self.assertEqual(manifest[0]["RepoTags"], ["test-service:latest"])
        self.assertEqual(manifest[0]["Layers"], ["layer.tar"])
        self.assertEqual(config["architecture"], "amd64")
        self.assertEqual(config["os"], "linux")
        self.assertEqual(
            config["config"],
            {
                "Entrypoint": ["/app/test-service"],
                "Env": ["PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"],
            },
        )
        self.assertEqual(
            config["rootfs"],
            {"type": "layers", "diff_ids": [f"sha256:{res['layer_sha256']}"]},
        )

        self._assert_regular_root_file(
            layer_entries, "app/test-service", EXEC_PERMISSION, binary.read_bytes()
        )
        self._assert_regular_root_file(
            layer_entries, _CA_CERT_ARCNAME, FILE_PERMISSION, _SAMPLE_CA_PEM
        )

    def test_build_oci_success_arm64(self):
        """Test successful arm64 build records arm64 architecture and packages CA bundle."""
        binary = self._write_elf_binary("svc_arm64", _EM_AARCH64)
        ca_bundle = self._write_file("host/ca-certificates.crt", _SAMPLE_CA_PEM)
        output_tar = self.root / "arm64.tar"
        args = self._make_args(binary, output_tar=output_tar)

        with patch("tools.common.build_oci._DEFAULT_CA_BUNDLE_PATHS", (str(ca_bundle),)):
            build_oci(args)

        _, config, layer_entries = self._read_oci_tarball(output_tar)
        self.assertEqual(config["architecture"], "arm64")
        self._assert_regular_root_file(
            layer_entries, _CA_CERT_ARCNAME, FILE_PERMISSION, _SAMPLE_CA_PEM
        )

    def test_build_oci_dereferences_symlinked_ca_bundle(self):
        """Test symlinked host CA bundle is dereferenced into a regular file in layer.tar."""
        binary = self._write_elf_binary("svc", _EM_X86_64)
        self._write_file("pki/real-ca-bundle.pem", _SAMPLE_CA_PEM)
        intermediate_link = self.root / "pki" / "intermediate.pem"
        os.symlink("real-ca-bundle.pem", intermediate_link)
        top_link = self.root / "ca-bundle.crt"
        os.symlink(intermediate_link, top_link)

        output_tar = self.root / "symlink_ca.tar"
        args = self._make_args(binary, output_tar=output_tar)

        with patch("tools.common.build_oci._DEFAULT_CA_BUNDLE_PATHS", (str(top_link),)):
            build_oci(args)

        _, _, layer_entries = self._read_oci_tarball(output_tar)
        self._assert_regular_root_file(
            layer_entries, _CA_CERT_ARCNAME, FILE_PERMISSION, _SAMPLE_CA_PEM
        )

    def test_build_oci_autodiscovery_skips_invalid_candidates(self):
        """Test auto-discovery skips missing, empty, directory, and dangling symlink paths."""
        binary = self._write_elf_binary("svc", _EM_X86_64)
        missing = self.root / "does-not-exist.crt"
        empty = self._write_file("empty.crt", b"")
        directory = self.root / "cert_dir"
        directory.mkdir()
        dangling = self.root / "dangling.crt"
        os.symlink(self.root / "nonexistent-target.pem", dangling)

        real_ca = self._write_file("fallback/real.pem", _SAMPLE_CA_PEM)
        valid_link = self.root / "fallback-link.pem"
        os.symlink(real_ca, valid_link)

        output_tar = self.root / "fallback.tar"
        args = self._make_args(binary, output_tar=output_tar)
        candidates = (
            str(missing),
            str(empty),
            str(directory),
            str(dangling),
            str(valid_link),
        )

        with patch("tools.common.build_oci._DEFAULT_CA_BUNDLE_PATHS", candidates):
            build_oci(args)

        _, _, layer_entries = self._read_oci_tarball(output_tar)
        self._assert_regular_root_file(
            layer_entries, _CA_CERT_ARCNAME, FILE_PERMISSION, _SAMPLE_CA_PEM
        )

    def test_build_oci_fails_when_no_ca_bundle_found(self):
        """Test build_oci raises HandledError when no host CA bundle exists."""
        binary = self._write_elf_binary("svc", _EM_X86_64)
        missing_a = str(self.root / "missing_a.crt")
        missing_b = str(self.root / "missing_b.crt")
        args = self._make_args(binary)

        with (
            patch("tools.common.build_oci._DEFAULT_CA_BUNDLE_PATHS", (missing_a, missing_b)),
            self.assertRaises(HandledError) as ctx,
        ):
            build_oci(args)

        self.assertIn("No valid non-empty root CA bundle found", ctx.exception.message)
        self.assertIn(missing_a, ctx.exception.message)
        self.assertIn("ca-certificates", ctx.exception.instruction)
        self.assertNotIn("--ca-bundle", ctx.exception.instruction)

    def test_build_oci_fails_when_only_empty_or_dangling_ca_bundles_exist(self):
        """Test build_oci raises HandledError when candidates are empty or dangling symlinks."""
        binary = self._write_elf_binary("svc", _EM_X86_64)
        empty = self._write_file("empty.crt", b"")
        dangling = self.root / "dangling.crt"
        os.symlink(self.root / "gone.pem", dangling)
        args = self._make_args(binary)

        with (
            patch("tools.common.build_oci._DEFAULT_CA_BUNDLE_PATHS", (str(empty), str(dangling))),
            self.assertRaises(HandledError) as ctx,
        ):
            build_oci(args)

        self.assertIn("No valid non-empty root CA bundle found", ctx.exception.message)

    def test_build_oci_explicit_ca_bundle_regular_and_symlink(self):
        """Test explicit --ca-bundle packages both regular and symlinked bundles."""
        binary = self._write_elf_binary("svc", _EM_X86_64)
        custom_pem = b"-----BEGIN CERTIFICATE-----\nCUSTOM-CA\n-----END CERTIFICATE-----\n"
        regular_ca = self._write_file("custom/ca.pem", custom_pem)
        symlink_ca = self.root / "custom-link.pem"
        os.symlink(regular_ca, symlink_ca)

        for label, ca_path in (("regular", regular_ca), ("symlink", symlink_ca)):
            with self.subTest(ca_kind=label):
                output_tar = self.root / f"explicit_{label}.tar"
                args = self._make_args(binary, output_tar=output_tar, ca_bundle=str(ca_path))
                with patch("tools.common.build_oci._DEFAULT_CA_BUNDLE_PATHS", ()):
                    build_oci(args)

                _, _, layer_entries = self._read_oci_tarball(output_tar)
                self._assert_regular_root_file(
                    layer_entries, _CA_CERT_ARCNAME, FILE_PERMISSION, custom_pem
                )

    def test_build_oci_explicit_ca_bundle_invalid_fails_without_fallback(self):
        """Test invalid explicit --ca-bundle fails instead of falling back to host paths."""
        binary = self._write_elf_binary("svc", _EM_X86_64)
        valid_host_ca = self._write_file("host/valid.crt", _SAMPLE_CA_PEM)
        empty = self._write_file("empty.pem", b"")
        directory = self.root / "ca_dir"
        directory.mkdir()
        dangling = self.root / "dangling.pem"
        os.symlink(self.root / "missing-target.pem", dangling)

        invalid_cases = (
            ("missing", str(self.root / "does-not-exist.pem")),
            ("empty", str(empty)),
            ("directory", str(directory)),
            ("dangling_symlink", str(dangling)),
        )
        for label, bad_path in invalid_cases:
            with self.subTest(case=label):
                args = self._make_args(binary, ca_bundle=bad_path)
                with (
                    patch("tools.common.build_oci._DEFAULT_CA_BUNDLE_PATHS", (str(valid_host_ca),)),
                    self.assertRaises(HandledError) as ctx,
                ):
                    build_oci(args)

                self.assertIn(
                    "Root CA bundle path is missing, empty, or not a regular file",
                    ctx.exception.message,
                )
                self.assertIn("--ca-bundle", ctx.exception.instruction)

    def test_resolve_ca_bundle_path_handles_os_error(self):
        """Test resolve_ca_bundle_path treats OSError during stat/size check as invalid."""
        ca_file = self._write_file("unreadable.crt", _SAMPLE_CA_PEM)

        with (
            patch("os.path.getsize", side_effect=OSError("permission denied")),
            self.assertRaises(HandledError),
        ):
            resolve_ca_bundle_path(search_paths=(str(ca_file),))

    def test_main_parses_ca_bundle_flag(self):
        """Test main CLI parser wires optional --ca-bundle into build_oci."""
        captured: dict[str, object] = {}

        def fake_run_tool(parser, handler):
            parsed = parser.parse_args(
                ["bin_path", "svc", "svc:latest", "out.tar", "--ca-bundle", "/tmp/custom.pem"]
            )
            captured["args"] = parsed
            captured["handler"] = handler

        with patch("tools.common.build_oci.run_tool", side_effect=fake_run_tool):
            main()

        self.assertIs(captured["handler"], build_oci)
        parsed_args = captured["args"]
        assert isinstance(parsed_args, argparse.Namespace)
        self.assertEqual(parsed_args.ca_bundle, "/tmp/custom.pem")

    def test_parser_rejects_non_positive_schema_versions(self):
        """Test CLI parser rejects non-positive or non-numeric schema versions."""
        parser = _build_parser()
        for flag in ("--ess-schema-version", "--xid-schema-version"):
            for bad_val in ("0", "-1", "abc"):
                with self.subTest(flag=flag, value=bad_val), self.assertRaises(SystemExit):
                    parser.parse_args(["bin", "svc", "svc:latest", "out.tar", flag, bad_val])

    def test_build_schema_labels_validation_and_omission(self):
        """Test build_schema_labels validates positive versions and omits unset labels."""
        default_args = self._make_args("bin")
        self.assertEqual(build_schema_labels(default_args), {})

        both_args = self._make_args("bin", ess_schema_version=7, xid_schema_version=2)
        self.assertEqual(
            build_schema_labels(both_args),
            {
                "xmc.google.com/ess-schema-version": "7",
                "xmc.google.com/xid-schema-version": "2",
            },
        )

        for bad_val in (0, -2, False):
            with self.subTest(bad_val=bad_val):
                bad_ns = argparse.Namespace(
                    binary_path="bin",
                    binary_name="svc",
                    image_tag="svc:latest",
                    output_tar="out.tar",
                    ca_bundle=None,
                    ess_schema_version=bad_val,
                    xid_schema_version=None,
                )
                with self.assertRaises(HandledError) as ctx:
                    build_schema_labels(bad_ns)
                self.assertIn("--ess-schema-version", ctx.exception.message)

    def test_build_oci_embeds_schema_version_labels(self):
        """Test build_oci stamps schema version labels into OCI config.json when provided."""
        binary = self._write_elf_binary("ess_svc", _EM_X86_64)
        ca_bundle = self._write_file("host/ca-certificates.crt", _SAMPLE_CA_PEM)
        output_tar = self.root / "labeled.tar"
        args = self._make_args(
            binary,
            output_tar=output_tar,
            binary_name="experiment_state_server",
            image_tag="experiment_state_server_image:latest",
            ess_schema_version=6,
            xid_schema_version=2,
        )

        with patch("tools.common.build_oci._DEFAULT_CA_BUNDLE_PATHS", (str(ca_bundle),)):
            res = build_oci(args)

        expected_labels = {
            "xmc.google.com/ess-schema-version": "6",
            "xmc.google.com/xid-schema-version": "2",
        }
        self.assertEqual(res["labels"], expected_labels)
        _, config, _ = self._read_oci_tarball(output_tar)
        container_cfg = config["config"]
        assert isinstance(container_cfg, dict)
        self.assertEqual(container_cfg["Labels"], expected_labels)


if __name__ == "__main__":
    unittest.main()

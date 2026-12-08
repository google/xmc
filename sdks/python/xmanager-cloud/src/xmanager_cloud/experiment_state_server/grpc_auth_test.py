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

"""Unit tests for xmanager_cloud.experiment_state_server.grpc_auth."""

from __future__ import annotations

import contextlib
import os
import unittest
from collections import namedtuple
from typing import Any
from unittest import mock

import grpc

from xmanager_cloud.experiment_state_server import grpc_auth

_ClientCallDetails = namedtuple("_ClientCallDetails", ("method", "timeout", "metadata"))


class EndpointAndSanitizationTest(unittest.TestCase):
    """Tests for endpoint resolution, scheme parsing, and target log sanitization."""

    def test_get_xmanager_endpoint_prefers_env(self) -> None:
        self.assertEqual(
            grpc_auth.get_xmanager_endpoint({"XMANAGER_ENDPOINT": " grpc.my-xmc.dev:443 "}),
            "grpc.my-xmc.dev:443",
        )

    def test_get_xmanager_endpoint_raises_when_unset_or_blank(self) -> None:
        for env in ({}, {"XMANAGER_ENDPOINT": "   "}):
            with self.subTest(env=env):
                with self.assertRaisesRegex(RuntimeError, "XMANAGER_ENDPOINT is not set"):
                    grpc_auth.get_xmanager_endpoint(env)

    def test_parse_grpc_endpoint_handles_case_and_single_scheme(self) -> None:
        self.assertEqual(
            grpc_auth._parse_grpc_endpoint("HTTP://localhost:8080"), (True, "localhost:8080")
        )
        self.assertEqual(
            grpc_auth._parse_grpc_endpoint("HTTPS://grpc.example.com:443"),
            (False, "grpc.example.com:443"),
        )
        self.assertEqual(
            grpc_auth._parse_grpc_endpoint("http://https://nested.example.com"),
            (True, "https://nested.example.com"),
        )

    def test_sanitize_target_strips_control_chars_and_redacts_sensitive_targets(self) -> None:
        cases = [
            ("grpc.example.com:443", "grpc.example.com:443"),
            ("dns:///grpc.example.com:443", "dns:///grpc.example.com:443"),
            ("dns://8.8.8.8/grpc.example.com:443", "dns://8.8.8.8/grpc.example.com:443"),
            ("grpc.example.com:443\r\nFAKE LOG", "grpc.example.com:443FAKE LOG"),
            ("user:secret@grpc.example.com:443/path?tok=1#frag", "<redacted-target>"),
            ("user:p?ss@127.0.0.1:1", "<redacted-target>"),
            ("user:p@ss?w@rd@grpc.example.com:443", "<redacted-target>"),
            ("user:s3cr?t/foo@127.0.0.1:1", "<redacted-target>"),
            ("user:sec/ret@grpc.example.com:443", "<redacted-target>"),
            ("https://grpc.example.com:443?api_key=foo@LEAKED", "<redacted-target>"),
            ("grpc.example.com:443#frag@SECRET", "<redacted-target>"),
            ("user:s3cr://et@grpc.example.com:443", "<redacted-target>"),
            ("dns:///user:s3cr://et@grpc.example.com:443", "<redacted-target>"),
            ("grpc.example.com:443?api_key=secret", "<redacted-target>"),
            ("grpc.example.com:443#secret", "<redacted-target>"),
            ("dns:///https://nested.example.com", "<redacted-target>"),
            ("bad_scheme://grpc.example.com:443", "<redacted-target>"),
        ]
        for raw, expected in cases:
            with self.subTest(raw=raw):
                self.assertEqual(grpc_auth._sanitize_target_for_log(raw), expected)


class AuthMetadataAndAuditInterceptorTest(unittest.TestCase):
    """Tests for AuthMetadataPlugin and AuditMetadataInterceptor."""

    def test_auth_metadata_plugin_attaches_bearer_token(self) -> None:
        cb = mock.MagicMock()
        grpc_auth.AuthMetadataPlugin(lambda: "abc")(mock.MagicMock(), cb)
        cb.assert_called_once_with([("authorization", "Bearer abc")], None)

    def test_auth_metadata_plugin_rejects_invalid_and_non_string_tokens(self) -> None:
        bad_tokens: tuple[object, ...] = (
            "",
            "   ",
            "tok bad",
            "tok\x00bad",
            "tok\r\nbad",
            "tok-\u03c0",
            None,
        )
        for bad_tok in bad_tokens:
            with self.subTest(bad_tok=bad_tok):
                cb = mock.MagicMock()

                def _provider(value: object = bad_tok) -> Any:
                    return value

                grpc_auth.AuthMetadataPlugin(_provider)(mock.MagicMock(), cb)
                self.assertIsNone(cb.call_args.args[0])
                self.assertIsInstance(cb.call_args.args[1], ValueError)

    def test_auth_metadata_plugin_propagates_provider_error(self) -> None:
        err = RuntimeError("boom")
        cb = mock.MagicMock()

        def failing_provider() -> str:
            raise err

        grpc_auth.AuthMetadataPlugin(failing_provider)(mock.MagicMock(), cb)
        cb.assert_called_once_with(None, err)

    def test_auth_metadata_plugin_does_not_double_invoke_callback_on_callback_error(self) -> None:
        cb = mock.MagicMock(side_effect=RuntimeError("cb failed"))
        with self.assertRaisesRegex(RuntimeError, "cb failed"):
            grpc_auth.AuthMetadataPlugin(lambda: "abc")(mock.MagicMock(), cb)
        cb.assert_called_once_with([("authorization", "Bearer abc")], None)

    def test_audit_interceptor_appends_email_preserving_existing_and_none_metadata(self) -> None:
        details_existing = _ClientCallDetails(method="/svc/M", timeout=None, metadata=[("k", "v")])
        continuation_existing = mock.MagicMock(return_value="resp")
        res = grpc_auth.AuditMetadataInterceptor("u@example.com").intercept_unary_unary(
            continuation_existing, details_existing, "req"
        )
        self.assertEqual(res, "resp")
        self.assertEqual(
            continuation_existing.call_args.args[0].metadata,
            [("k", "v"), ("x-goog-user-email", "u@example.com")],
        )

        details_none = _ClientCallDetails(method="/svc/M", timeout=None, metadata=None)
        continuation_none = mock.MagicMock(return_value="resp")
        grpc_auth.AuditMetadataInterceptor("u@example.com").intercept_unary_unary(
            continuation_none, details_none, "req"
        )
        self.assertEqual(
            continuation_none.call_args.args[0].metadata, [("x-goog-user-email", "u@example.com")]
        )

    def test_audit_interceptor_omits_empty_email(self) -> None:
        details = _ClientCallDetails(method="/svc/M", timeout=None, metadata=[("k", "v")])
        continuation = mock.MagicMock(return_value="resp")
        grpc_auth.AuditMetadataInterceptor("").intercept_unary_unary(continuation, details, "req")
        self.assertEqual(continuation.call_args.args[0].metadata, [("k", "v")])

    def test_audit_interceptor_rejects_invalid_email(self) -> None:
        for bad_email in ("bad\r\nemail", "bad\x00email", "user-\u03c0"):
            with self.subTest(bad_email=bad_email):
                with self.assertRaisesRegex(ValueError, "invalid header characters"):
                    grpc_auth.AuditMetadataInterceptor(bad_email)


class SecureChannelBuilderAndCreateGrpcChannelTest(unittest.TestCase):
    """Tests for _build_secure_channel, _connect_channel, and create_grpc_channel."""

    @contextlib.contextmanager
    def _patch_grpc_stack(self, ready_side_effect: Any = None) -> Any:
        mocks: dict[str, mock.MagicMock] = {
            "ssl_creds": mock.MagicMock(),
            "call_creds": mock.MagicMock(),
            "comp_creds": mock.MagicMock(),
            "raw_ch": mock.MagicMock(),
            "intercepted": mock.MagicMock(),
            "ready": mock.MagicMock(),
        }
        if ready_side_effect is not None:
            mocks["ready"].result.side_effect = ready_side_effect
        with (
            mock.patch.object(grpc, "ssl_channel_credentials", return_value=mocks["ssl_creds"]),
            mock.patch.object(
                grpc, "metadata_call_credentials", return_value=mocks["call_creds"]
            ) as meta_creds,
            mock.patch.object(
                grpc, "composite_channel_credentials", return_value=mocks["comp_creds"]
            ) as composite,
            mock.patch.object(grpc, "secure_channel", return_value=mocks["raw_ch"]) as sec_ch,
            mock.patch.object(
                grpc, "intercept_channel", return_value=mocks["intercepted"]
            ) as intercept,
            mock.patch.object(grpc, "channel_ready_future", return_value=mocks["ready"]) as ready_f,
        ):
            mocks.update(
                meta_creds=meta_creds,
                composite=composite,
                sec_ch=sec_ch,
                intercept=intercept,
                ready_fn=ready_f,
            )
            yield mocks

    def test_build_secure_channel_wires_tls_call_creds_and_audit_interceptor(self) -> None:
        with self._patch_grpc_stack() as m:
            ch = grpc_auth._build_secure_channel(
                "grpc.example.com:443", lambda: "tok", "u@example.com"
            )
        self.assertIs(ch, m["intercepted"])
        m["composite"].assert_called_once_with(m["ssl_creds"], m["call_creds"])
        m["sec_ch"].assert_called_once_with("grpc.example.com:443", m["comp_creds"])
        self.assertIs(m["intercept"].call_args.args[0], m["raw_ch"])

        plugin = m["meta_creds"].call_args.args[0]
        self.assertIsInstance(plugin, grpc_auth.AuthMetadataPlugin)
        cb = mock.MagicMock()
        plugin(mock.MagicMock(), cb)
        cb.assert_called_once_with([("authorization", "Bearer tok")], None)

        interceptor = m["intercept"].call_args.args[1]
        self.assertIsInstance(interceptor, grpc_auth.AuditMetadataInterceptor)
        continuation = mock.MagicMock(return_value="ok")
        interceptor.intercept_unary_unary(
            continuation, _ClientCallDetails("/svc/M", None, None), "req"
        )
        self.assertEqual(
            continuation.call_args.args[0].metadata, [("x-goog-user-email", "u@example.com")]
        )

    def test_build_secure_channel_does_not_open_channel_on_invalid_email(self) -> None:
        with mock.patch.object(grpc, "secure_channel") as sec_ch:
            with self.assertRaisesRegex(ValueError, "invalid header characters"):
                grpc_auth._build_secure_channel(
                    "grpc.example.com:443", lambda: "tok", "bad\r\nemail"
                )
        sec_ch.assert_not_called()

    def test_build_secure_channel_closes_channel_if_intercept_fails(self) -> None:
        with self._patch_grpc_stack() as m:
            m["intercept"].side_effect = RuntimeError("boom")
            with self.assertRaisesRegex(RuntimeError, "boom"):
                grpc_auth._build_secure_channel("grpc.example.com:443", lambda: "tok", "")
        m["raw_ch"].close.assert_called_once()

    def test_connect_channel_closes_on_keyboard_interrupt(self) -> None:
        channel = mock.MagicMock()
        ready = mock.MagicMock()
        ready.result.side_effect = KeyboardInterrupt()
        with mock.patch.object(grpc, "channel_ready_future", return_value=ready):
            with self.assertRaises(KeyboardInterrupt):
                grpc_auth._connect_channel(channel)
        channel.close.assert_called_once()

    def test_creates_secure_channel_with_explicit_token_and_email(self) -> None:
        with self._patch_grpc_stack() as m:
            channel = grpc_auth.create_grpc_channel(
                "https://grpc.example.com:443",
                env={"XMC_AUTH_TOKEN": "tok-123", "XMC_USER_EMAIL": "u@example.com"},
            )
        self.assertIs(channel, m["intercepted"])
        self.assertEqual(m["sec_ch"].call_args.args[0], "grpc.example.com:443")
        m["ready_fn"].assert_called_once_with(m["intercepted"])
        m["ready"].result.assert_called_once_with(grpc_auth._CHANNEL_READY_TIMEOUT_SEC)

        cb = mock.MagicMock()
        m["meta_creds"].call_args.args[0](mock.MagicMock(), cb)
        cb.assert_called_once_with([("authorization", "Bearer tok-123")], None)

        continuation = mock.MagicMock()
        m["intercept"].call_args.args[1].intercept_unary_unary(
            continuation, _ClientCallDetails("/svc/M", None, None), "req"
        )
        self.assertEqual(
            continuation.call_args.args[0].metadata, [("x-goog-user-email", "u@example.com")]
        )

    def test_create_grpc_channel_reads_os_environ_when_env_is_none(self) -> None:
        with (
            mock.patch.dict(os.environ, {"XMC_AUTH_TOKEN": "env-tok"}, clear=True),
            self._patch_grpc_stack() as m,
        ):
            channel = grpc_auth.create_grpc_channel("grpc.example.com:443")
        self.assertIs(channel, m["intercepted"])
        cb = mock.MagicMock()
        m["meta_creds"].call_args.args[0](mock.MagicMock(), cb)
        cb.assert_called_once_with([("authorization", "Bearer env-tok")], None)

    def test_ignores_invalid_xmc_user_email_with_warning(self) -> None:
        with (
            self._patch_grpc_stack() as m,
            self.assertLogs(grpc_auth._LOGGER, level="WARNING") as logs,
        ):
            grpc_auth.create_grpc_channel(
                "grpc.example.com:443",
                env={"XMC_AUTH_TOKEN": "tok-123", "XMC_USER_EMAIL": "evil\r\nheader: x"},
            )
        continuation = mock.MagicMock()
        m["intercept"].call_args.args[1].intercept_unary_unary(
            continuation, _ClientCallDetails("/svc/M", None, None), "req"
        )
        self.assertEqual(continuation.call_args.args[0].metadata, [])
        self.assertIn("XMC_USER_EMAIL", "\n".join(logs.output))

    def test_rejects_missing_xmc_auth_token(self) -> None:
        with self.assertRaisesRegex(RuntimeError, "XMC_AUTH_TOKEN is required"):
            grpc_auth.create_grpc_channel("grpc.example.com:443", env={})

    def test_rejects_invalid_xmc_auth_token(self) -> None:
        for bad_token in ("tok\r\ninjected", "tok bad", "tok\x00bad", "tok-\u03c0"):
            with self.subTest(bad_token=bad_token):
                with self.assertRaisesRegex(ValueError, "invalid header characters"):
                    grpc_auth.create_grpc_channel(
                        "grpc.example.com:443", env={"XMC_AUTH_TOKEN": bad_token}
                    )

    def test_rejects_empty_or_scheme_only_endpoint(self) -> None:
        for bad_endpoint in ("", "   ", "http://", "https://", "HTTP://   "):
            with self.subTest(endpoint=bad_endpoint):
                with self.assertRaisesRegex(ValueError, "target cannot be empty"):
                    grpc_auth.create_grpc_channel(bad_endpoint, env={"XMC_AUTH_TOKEN": "tok"})

    def test_rejects_http_endpoint(self) -> None:
        with self.assertRaisesRegex(ValueError, "http://"):
            grpc_auth.create_grpc_channel("http://localhost:8080", env={"XMC_AUTH_TOKEN": "tok"})

    def test_rejects_invalid_target_characters_without_echoing_target(self) -> None:
        for bad_target in (
            "user:secret@grpc.example.com\ud800",
            "https://   grpc.example.com:443",
            "user:secret@grpc.example.com\x00:443",
        ):
            with self.subTest(bad_target=repr(bad_target)):
                with self.assertRaisesRegex(ValueError, "invalid characters") as ctx:
                    grpc_auth.create_grpc_channel(bad_target, env={"XMC_AUTH_TOKEN": "tok"})
                self.assertNotIn("secret", str(ctx.exception))

    def test_closes_failed_secure_channel_and_sanitizes_target_in_error(self) -> None:
        timeout_err = grpc.FutureTimeoutError()
        with self._patch_grpc_stack(ready_side_effect=timeout_err) as m:
            with self.assertRaisesRegex(
                RuntimeError,
                r"Failed to establish secure gRPC connection to <redacted-target>",
            ) as ctx:
                grpc_auth.create_grpc_channel(
                    "user:topsecret@grpc.example.com:443?api_key=leak",
                    env={"XMC_AUTH_TOKEN": "tok-123", "XMC_USER_EMAIL": "u@example.com"},
                )
        m["ready_fn"].assert_called_once_with(m["intercepted"])
        m["ready"].result.assert_called_once_with(grpc_auth._CHANNEL_READY_TIMEOUT_SEC)
        self.assertNotIn("topsecret", str(ctx.exception))
        self.assertNotIn("leak", str(ctx.exception))
        self.assertIs(ctx.exception.__cause__, timeout_err)
        m["intercepted"].close.assert_called_once()


if __name__ == "__main__":
    unittest.main()

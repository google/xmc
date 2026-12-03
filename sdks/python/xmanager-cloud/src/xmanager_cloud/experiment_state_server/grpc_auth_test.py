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

import unittest
from collections import namedtuple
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

    def test_get_xmanager_endpoint_falls_back_to_default(self) -> None:
        self.assertEqual(
            grpc_auth.get_xmanager_endpoint({}),
            grpc_auth._DEFAULT_XMANAGER_ENDPOINT,
        )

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

    def test_sanitize_target_strips_userinfo_query_fragment_and_control_chars(self) -> None:
        self.assertEqual(
            grpc_auth._sanitize_target_for_log("user:secret@grpc.example.com:443/path?tok=1#frag"),
            "grpc.example.com:443/path",
        )
        self.assertEqual(
            grpc_auth._sanitize_target_for_log("dns:///user:pass@grpc.example.com:443?x=1"),
            "dns:///grpc.example.com:443",
        )
        self.assertEqual(
            grpc_auth._sanitize_target_for_log("dns://8.8.8.8/user:pass@grpc.example.com:443"),
            "dns://8.8.8.8/grpc.example.com:443",
        )
        self.assertEqual(
            grpc_auth._sanitize_target_for_log("xds:///user:pass@grpc.example.com:443"),
            "xds:///grpc.example.com:443",
        )
        self.assertEqual(
            grpc_auth._sanitize_target_for_log("grpc.example.com:443\r\nFAKE LOG"),
            "grpc.example.com:443FAKE LOG",
        )


class AuthMetadataAndAuditInterceptorTest(unittest.TestCase):
    """Tests for AuthMetadataPlugin and AuditMetadataInterceptor."""

    def test_auth_metadata_plugin_attaches_bearer_token(self) -> None:
        cb = mock.MagicMock()
        grpc_auth.AuthMetadataPlugin(lambda: "abc")(mock.MagicMock(), cb)
        cb.assert_called_once_with([("authorization", "Bearer abc")], None)

    def test_auth_metadata_plugin_rejects_empty_and_control_char_tokens(self) -> None:
        for bad_tok in ("", "   ", "tok\r\nbad", "tok-\u03c0"):
            with self.subTest(bad_tok=bad_tok):
                cb = mock.MagicMock()

                def _provider(value: str = bad_tok) -> str:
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

    def test_audit_interceptor_omits_empty_and_rejects_invalid_email(self) -> None:
        details = _ClientCallDetails(method="/svc/M", timeout=None, metadata=[("k", "v")])
        continuation = mock.MagicMock(return_value="resp")
        grpc_auth.AuditMetadataInterceptor("").intercept_unary_unary(continuation, details, "req")
        self.assertEqual(continuation.call_args.args[0].metadata, [("k", "v")])

        with self.assertRaises(ValueError):
            grpc_auth.AuditMetadataInterceptor("bad\r\nemail")


class SecureChannelBuilderAndCreateGrpcChannelTest(unittest.TestCase):
    """Tests for _build_secure_channel and create_grpc_channel."""

    def test_build_secure_channel_wires_tls_call_creds_and_audit_interceptor(self) -> None:
        ssl_creds = mock.MagicMock()
        call_creds = mock.MagicMock()
        comp_creds = mock.MagicMock()
        raw_ch = mock.MagicMock()
        intercepted = mock.MagicMock()
        with (
            mock.patch.object(grpc, "ssl_channel_credentials", return_value=ssl_creds),
            mock.patch.object(
                grpc, "metadata_call_credentials", return_value=call_creds
            ) as meta_creds,
            mock.patch.object(
                grpc, "composite_channel_credentials", return_value=comp_creds
            ) as composite,
            mock.patch.object(grpc, "secure_channel", return_value=raw_ch) as sec_ch,
            mock.patch.object(grpc, "intercept_channel", return_value=intercepted) as intercept,
        ):
            ch = grpc_auth._build_secure_channel(
                "grpc.example.com:443", lambda: "tok", "u@example.com"
            )
        self.assertIs(ch, intercepted)
        self.assertIsInstance(meta_creds.call_args.args[0], grpc_auth.AuthMetadataPlugin)
        composite.assert_called_once_with(ssl_creds, call_creds)
        sec_ch.assert_called_once_with("grpc.example.com:443", comp_creds)
        self.assertIs(intercept.call_args.args[0], raw_ch)
        self.assertIsInstance(intercept.call_args.args[1], grpc_auth.AuditMetadataInterceptor)

    def test_creates_secure_channel_with_explicit_token_and_email(self) -> None:
        raw_channel = mock.MagicMock()
        ready = mock.MagicMock()
        with (
            mock.patch.object(
                grpc_auth, "_build_secure_channel", return_value=raw_channel
            ) as build,
            mock.patch.object(grpc, "channel_ready_future", return_value=ready),
        ):
            channel = grpc_auth.create_grpc_channel(
                "https://grpc.example.com:443",
                env={"XMC_AUTH_TOKEN": "tok-123", "XMC_USER_EMAIL": "u@example.com"},
            )
        self.assertIs(channel, raw_channel)
        self.assertEqual(build.call_args.args[0], "grpc.example.com:443")
        self.assertEqual(build.call_args.args[1](), "tok-123")
        self.assertEqual(build.call_args.args[2], "u@example.com")

    def test_ignores_invalid_xmc_user_email_with_warning(self) -> None:
        raw_channel = mock.MagicMock()
        with (
            mock.patch.object(
                grpc_auth, "_build_secure_channel", return_value=raw_channel
            ) as build,
            mock.patch.object(grpc, "channel_ready_future", return_value=mock.MagicMock()),
            self.assertLogs(grpc_auth._LOGGER, level="WARNING") as logs,
        ):
            grpc_auth.create_grpc_channel(
                "grpc.example.com:443",
                env={"XMC_AUTH_TOKEN": "tok-123", "XMC_USER_EMAIL": "evil\r\nheader: x"},
            )
        self.assertEqual(build.call_args.args[2], "")
        self.assertIn("XMC_USER_EMAIL", "\n".join(logs.output))

    def test_rejects_missing_or_invalid_xmc_auth_token(self) -> None:
        with self.assertRaisesRegex(RuntimeError, "XMC_AUTH_TOKEN is required"):
            grpc_auth.create_grpc_channel("grpc.example.com:443", env={})
        with self.assertRaises(ValueError):
            grpc_auth.create_grpc_channel(
                "grpc.example.com:443", env={"XMC_AUTH_TOKEN": "tok\r\ninjected"}
            )

    def test_rejects_empty_scheme_only_or_http_endpoint(self) -> None:
        for bad_endpoint in ("", "   ", "http://", "https://", "HTTP://   "):
            with self.subTest(endpoint=bad_endpoint):
                with self.assertRaisesRegex(ValueError, "target cannot be empty"):
                    grpc_auth.create_grpc_channel(bad_endpoint, env={"XMC_AUTH_TOKEN": "tok"})
        with self.assertRaisesRegex(ValueError, "http://"):
            grpc_auth.create_grpc_channel("http://localhost:8080", env={"XMC_AUTH_TOKEN": "tok"})

    def test_closes_failed_secure_channel_and_sanitizes_target_in_error(self) -> None:
        raw_channel = mock.MagicMock()
        ready = mock.MagicMock()
        timeout_err = grpc.FutureTimeoutError()
        ready.result.side_effect = timeout_err
        with (
            mock.patch.object(grpc_auth, "_build_secure_channel", return_value=raw_channel),
            mock.patch.object(grpc, "channel_ready_future", return_value=ready),
        ):
            with self.assertRaisesRegex(
                RuntimeError,
                r"Failed to establish secure gRPC connection to grpc\.example\.com:443",
            ) as ctx:
                grpc_auth.create_grpc_channel(
                    "user:topsecret@grpc.example.com:443?api_key=leak",
                    env={"XMC_AUTH_TOKEN": "tok-123", "XMC_USER_EMAIL": "u@example.com"},
                )
        self.assertNotIn("topsecret", str(ctx.exception))
        self.assertNotIn("leak", str(ctx.exception))
        self.assertIs(ctx.exception.__cause__, timeout_err)
        raw_channel.close.assert_called_once()


if __name__ == "__main__":
    unittest.main()

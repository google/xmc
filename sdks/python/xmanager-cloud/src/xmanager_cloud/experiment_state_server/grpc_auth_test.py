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

import base64
import datetime
import json
import os
import pathlib
import tempfile
import unittest
from collections import namedtuple
from unittest import mock

import google.auth
import grpc
from google.auth.transport import requests as auth_requests
from google.oauth2 import id_token

from xmanager_cloud.experiment_state_server import grpc_auth

_ClientCallDetails = namedtuple("_ClientCallDetails", ("method", "timeout", "metadata"))


def _make_jwt(payload: dict[str, object] | str) -> str:
    """Encodes an unsigned JWT with the given JSON payload or raw body string."""
    header = base64.urlsafe_b64encode(b'{"alg":"none","typ":"JWT"}').rstrip(b"=").decode("ascii")
    raw = payload.encode("utf-8") if isinstance(payload, str) else json.dumps(payload).encode()
    body = base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")
    return f"{header}.{body}."


def _write_creds(
    path: pathlib.Path,
    deployments: dict[str, object],
    mode: int = 0o600,
) -> None:
    """Writes a version-1 CLI credentials file with the requested file mode."""
    path.write_text(
        json.dumps({"version": 1, "deployments": deployments}, allow_nan=True),
        encoding="utf-8",
    )
    os.chmod(path, mode)


def _make_http_response(
    status_code: int = 200,
    payload: object = None,
    *,
    raw_chunks: list[bytes] | None = None,
    text: str = "",
) -> mock.MagicMock:
    """Creates a streaming-compatible mock HTTP response."""
    response = mock.MagicMock(status_code=status_code, text=text)
    if raw_chunks is not None:
        chunks = raw_chunks
    elif payload is not None:
        chunks = [json.dumps(payload).encode("utf-8")]
    else:
        chunks = [text.encode("utf-8")]
    response.iter_content.return_value = iter(chunks)
    if status_code >= 400:
        response.raise_for_status.side_effect = RuntimeError(f"HTTP {status_code}")
    return response


class EndpointAndOriginTest(unittest.TestCase):
    """Tests for endpoint, scheme parsing, sanitization, and origin resolution."""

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

    def test_resolve_xmc_origin_strips_grpc_and_grpc_api_prefixes(self) -> None:
        self.assertEqual(
            grpc_auth.resolve_xmc_origin("dns:///grpc.example.com:443", {}),
            "https://example.com",
        )
        self.assertEqual(
            grpc_auth.resolve_xmc_origin("grpc.api.example.com", {}),
            "https://example.com",
        )

    def test_resolve_xmc_origin_never_maps_default_endpoint_to_other_api_url(self) -> None:
        env = {"XMC_API_URL": "https://xmc.example.com:443"}
        self.assertEqual(
            grpc_auth.resolve_xmc_origin(grpc_auth._DEFAULT_XMANAGER_ENDPOINT, env),
            "https://alpha.xmanageriso.dev",
        )
        self.assertEqual(
            grpc_auth.resolve_xmc_origin("localhost:8080", env),
            "https://xmc.example.com",
        )

    def test_resolve_xmc_origin_returns_none_for_empty_or_invalid_target(self) -> None:
        self.assertIsNone(grpc_auth.resolve_xmc_origin("", {"XMC_API_URL": "https://a.example"}))
        self.assertIsNone(grpc_auth.resolve_xmc_origin("   ", {"XMC_API_URL": "https://a.example"}))
        self.assertIsNone(grpc_auth.resolve_xmc_origin("not-a-valid-host/with/path", {}))


class CachedCliTokenTest(unittest.TestCase):
    """Tests for loading cached CLI bearer tokens."""

    def _future_epoch(self, delta_sec: float = 600.0) -> float:
        return datetime.datetime.now(datetime.UTC).timestamp() + delta_sec

    def test_loads_valid_unexpired_token(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cred_path = pathlib.Path(tmp) / "credentials.json"
            _write_creds(
                cred_path,
                {
                    "https://xmc.example.com": {
                        "access_token": "  tok-123  ",
                        "expires_at": self._future_epoch(600.0),
                    }
                },
            )
            env = {
                "XMC_CREDENTIALS_FILE": str(cred_path),
                "XMANAGER_ENDPOINT": "grpc.xmc.example.com:443",
            }
            self.assertEqual(grpc_auth.load_cached_cli_token(env=env), "tok-123")
            self.assertIsNone(grpc_auth.load_cached_cli_token(endpoint="", env=env))

    def test_ignores_expired_token_and_logs_xmc_login_hint(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cred_path = pathlib.Path(tmp) / "credentials.json"
            _write_creds(
                cred_path,
                {
                    "https://xmc.example.com": {
                        "access_token": "tok-old",
                        "expires_at": self._future_epoch(10.0),
                    }
                },
            )
            env = {"XMC_CREDENTIALS_FILE": str(cred_path)}
            with self.assertLogs(grpc_auth._LOGGER, level="WARNING") as logs:
                token = grpc_auth.load_cached_cli_token("grpc.xmc.example.com", env=env)
            self.assertIsNone(token)
            self.assertIn("xmc login", "\n".join(logs.output))

    def test_ignores_unsafe_credentials_file_mode_gracefully(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cred_path = pathlib.Path(tmp) / "credentials.json"
            _write_creds(
                cred_path,
                {
                    "https://xmc.example.com": {
                        "access_token": "tok-123",
                        "expires_at": self._future_epoch(600.0),
                    }
                },
                mode=0o644,
            )
            env = {"XMC_CREDENTIALS_FILE": str(cred_path)}
            with self.assertLogs(grpc_auth._LOGGER, level="WARNING"):
                self.assertIsNone(grpc_auth.load_cached_cli_token("grpc.xmc.example.com", env=env))

    def test_ignores_non_finite_overflow_boolean_and_invalid_token_entries(self) -> None:
        future = self._future_epoch(600.0)
        with tempfile.TemporaryDirectory() as tmp:
            cred_path = pathlib.Path(tmp) / "credentials.json"
            _write_creds(
                cred_path,
                {
                    "https://bool.example.com": {"access_token": "tok", "expires_at": True},
                    "https://str.example.com": {"access_token": "tok", "expires_at": "bad"},
                    "https://nan.example.com": {"access_token": "tok", "expires_at": float("nan")},
                    "https://inf.example.com": {"access_token": "tok", "expires_at": float("inf")},
                    "https://huge.example.com": {"access_token": "tok", "expires_at": 10**400},
                    "https://empty.example.com": {"access_token": "   ", "expires_at": future},
                    "https://crlf.example.com": {"access_token": "a\r\nb", "expires_at": future},
                    "https://nonascii.example.com": {
                        "access_token": "tok-\u03c0",
                        "expires_at": future,
                    },
                },
            )
            env = {"XMC_CREDENTIALS_FILE": str(cred_path)}
            for host in (
                "bool",
                "str",
                "nan",
                "inf",
                "huge",
                "empty",
                "crlf",
                "nonascii",
                "missing",
            ):
                with self.subTest(host=host):
                    self.assertIsNone(
                        grpc_auth.load_cached_cli_token(f"grpc.{host}.example.com", env=env)
                    )


class ExtractEmailAndUserEmailTest(unittest.TestCase):
    """Tests for JWT claim extraction and get_current_user_email."""

    def test_extract_email_from_jwt_claim_precedence(self) -> None:
        self.assertEqual(
            grpc_auth.extract_email_from_jwt(_make_jwt({"email": "a@b.com", "sub": "u1"})),
            "a@b.com",
        )
        self.assertEqual(
            grpc_auth.extract_email_from_jwt(
                _make_jwt({"preferred_username": "alice", "sub": "u1"})
            ),
            "alice",
        )
        self.assertEqual(grpc_auth.extract_email_from_jwt(_make_jwt({"sub": "u1"})), "u1")

    def test_extract_email_from_jwt_rejects_malformed_control_chars_and_deep_nesting(self) -> None:
        self.assertIsNone(grpc_auth.extract_email_from_jwt("not-a-jwt"))
        self.assertIsNone(grpc_auth.extract_email_from_jwt(_make_jwt({"email": ""})))
        self.assertIsNone(
            grpc_auth.extract_email_from_jwt(_make_jwt({"email": "evil\r\nheader: x"}))
        )
        self.assertIsNone(grpc_auth.extract_email_from_jwt(_make_jwt({"email": "user-\u00e9"})))
        deep_json = "[" * 2000 + "]" * 2000
        self.assertIsNone(grpc_auth.extract_email_from_jwt(_make_jwt(deep_json)))

    def test_get_current_user_email_prefers_env_var(self) -> None:
        self.assertEqual(
            grpc_auth.get_current_user_email({"XMC_USER_EMAIL": "env@example.com"}),
            "env@example.com",
        )

    def test_get_current_user_email_uses_auth_token_jwt(self) -> None:
        tok = _make_jwt({"email": "jwt@example.com"})
        self.assertEqual(
            grpc_auth.get_current_user_email({"XMC_AUTH_TOKEN": tok}), "jwt@example.com"
        )

    def test_get_current_user_email_warns_on_undecodable_auth_token_and_falls_back(self) -> None:
        creds = mock.MagicMock(valid=True, service_account_email="sa@proj.iam.gserviceaccount.com")
        with (
            mock.patch.object(google.auth, "default", return_value=(creds, "proj")),
            self.assertLogs(grpc_auth._LOGGER, level="WARNING") as logs,
        ):
            email = grpc_auth.get_current_user_email({"XMC_AUTH_TOKEN": "opaque-non-jwt"})
        self.assertEqual(email, "sa@proj.iam.gserviceaccount.com")
        self.assertIn("XMC_AUTH_TOKEN", "\n".join(logs.output))

    def test_get_current_user_email_uses_cached_cli_token_jwt(self) -> None:
        tok = _make_jwt({"email": "cli@example.com"})
        with mock.patch.object(grpc_auth, "load_cached_cli_token", return_value=tok):
            self.assertEqual(grpc_auth.get_current_user_email({}), "cli@example.com")

    def test_get_current_user_email_uses_adc_service_account_email(self) -> None:
        creds = mock.MagicMock(valid=False, service_account_email="sa@proj.iam.gserviceaccount.com")
        with (
            mock.patch.object(grpc_auth, "load_cached_cli_token", return_value=None),
            mock.patch.object(google.auth, "default", return_value=(creds, "proj")),
        ):
            self.assertEqual(
                grpc_auth.get_current_user_email({}), "sa@proj.iam.gserviceaccount.com"
            )
        creds.refresh.assert_called_once()

    def test_get_current_user_email_uses_adc_id_token(self) -> None:
        creds = mock.MagicMock(valid=True, spec=["valid", "id_token"])
        creds.id_token = "raw-id-token"
        with (
            mock.patch.object(grpc_auth, "load_cached_cli_token", return_value=None),
            mock.patch.object(google.auth, "default", return_value=(creds, "proj")),
            mock.patch.object(
                id_token, "verify_oauth2_token", return_value={"email": "idtok@example.com"}
            ),
        ):
            self.assertEqual(grpc_auth.get_current_user_email({}), "idtok@example.com")

    def test_get_current_user_email_falls_back_to_userinfo_with_hardened_http(self) -> None:
        creds = mock.MagicMock(valid=True, spec=["valid", "id_token"])
        creds.id_token = "bad-id-token"
        response = _make_http_response(200, {"email": "userinfo@example.com"})
        session = mock.MagicMock()
        session.__enter__.return_value = session
        session.get.return_value = response

        with (
            mock.patch.object(grpc_auth, "load_cached_cli_token", return_value=None),
            mock.patch.object(google.auth, "default", return_value=(creds, "proj")),
            mock.patch.object(
                id_token,
                "verify_oauth2_token",
                side_effect=ValueError("Wrong number of segments in token: b'secret-raw-id-token'"),
            ),
            mock.patch.object(auth_requests, "AuthorizedSession", return_value=session),
            self.assertLogs(grpc_auth._LOGGER, level="DEBUG") as logs,
        ):
            self.assertEqual(grpc_auth.get_current_user_email({}), "userinfo@example.com")
        combined_logs = "\n".join(logs.output)
        self.assertIn("ValueError", combined_logs)
        self.assertNotIn("secret-raw-id-token", combined_logs)
        session.get.assert_called_once_with(
            grpc_auth._USERINFO_URL,
            timeout=grpc_auth._HTTP_TIMEOUT_SEC,
            allow_redirects=False,
            stream=True,
        )
        response.close.assert_called_once()

    def test_get_current_user_email_does_not_leak_userinfo_body_on_http_error(self) -> None:
        creds = mock.MagicMock(valid=True, spec=["valid"])
        response = _make_http_response(401, text="secret-upstream-token-dump")
        session = mock.MagicMock()
        session.__enter__.return_value = session
        session.get.return_value = response

        with (
            mock.patch.object(grpc_auth, "load_cached_cli_token", return_value=None),
            mock.patch.object(google.auth, "default", return_value=(creds, "proj")),
            mock.patch.object(auth_requests, "AuthorizedSession", return_value=session),
        ):
            with self.assertRaisesRegex(RuntimeError, "Failed to get current user email") as ctx:
                grpc_auth.get_current_user_email({})
        self.assertIsInstance(ctx.exception.__cause__, RuntimeError)
        self.assertNotIn("secret-upstream-token-dump", str(ctx.exception.__cause__))
        self.assertIn("401", str(ctx.exception.__cause__))
        response.close.assert_called_once()

    def test_get_current_user_email_ignores_invalid_xmc_user_email_and_warns(self) -> None:
        creds = mock.MagicMock(valid=True, service_account_email="sa@proj.iam.gserviceaccount.com")
        with (
            mock.patch.object(grpc_auth, "load_cached_cli_token", return_value=None),
            mock.patch.object(google.auth, "default", return_value=(creds, "proj")),
            self.assertLogs(grpc_auth._LOGGER, level="WARNING") as logs,
        ):
            email = grpc_auth.get_current_user_email({"XMC_USER_EMAIL": "evil\r\nheader: x"})
        self.assertEqual(email, "sa@proj.iam.gserviceaccount.com")
        self.assertIn("XMC_USER_EMAIL", "\n".join(logs.output))

    def test_get_current_user_email_ignores_invalid_adc_service_account_email(self) -> None:
        creds = mock.MagicMock(
            valid=True,
            spec=["valid", "service_account_email"],
            service_account_email="bad\r\nsa@proj.iam.gserviceaccount.com",
        )
        response = _make_http_response(200, {"email": "fallback@example.com"})
        session = mock.MagicMock()
        session.__enter__.return_value = session
        session.get.return_value = response
        with (
            mock.patch.object(grpc_auth, "load_cached_cli_token", return_value=None),
            mock.patch.object(google.auth, "default", return_value=(creds, "proj")),
            mock.patch.object(auth_requests, "AuthorizedSession", return_value=session),
        ):
            self.assertEqual(grpc_auth.get_current_user_email({}), "fallback@example.com")

    def test_get_current_user_email_rejects_empty_oversized_or_non_dict_userinfo_response(
        self,
    ) -> None:
        creds = mock.MagicMock(valid=True, spec=["valid"])
        cases = [
            ("empty_email", _make_http_response(200, {"email": "   "}), "Email not found"),
            ("crlf_email", _make_http_response(200, {"email": "bad\r\nemail"}), "Email not found"),
            (
                "oversized",
                _make_http_response(
                    200, raw_chunks=[b"x" * (grpc_auth._MAX_HTTP_RESPONSE_BYTES + 1)]
                ),
                "exceeded maximum allowed size",
            ),
            (
                "non_dict_json",
                _make_http_response(200, ["not", "a", "dict"]),
                "Expected a JSON object",
            ),
            ("redirect", _make_http_response(302, {}), "HTTP 302"),
        ]
        for label, resp, expected_cause in cases:
            with self.subTest(case=label):
                session = mock.MagicMock()
                session.__enter__.return_value = session
                session.get.return_value = resp
                with (
                    mock.patch.object(grpc_auth, "load_cached_cli_token", return_value=None),
                    mock.patch.object(google.auth, "default", return_value=(creds, "proj")),
                    mock.patch.object(auth_requests, "AuthorizedSession", return_value=session),
                ):
                    with self.assertRaisesRegex(
                        RuntimeError, "Failed to get current user email"
                    ) as ctx:
                        grpc_auth.get_current_user_email({})
                self.assertIn(expected_cause, str(ctx.exception.__cause__))
                resp.close.assert_called_once()


class IamTokenAndInterceptorsTest(unittest.TestCase):
    """Tests for IamIdTokenProvider and gRPC auth/audit interceptors."""

    def test_iam_id_token_provider_caches_refreshes_and_validates_request(self) -> None:
        responses = [
            _make_http_response(200, {"token": "tok-1"}),
            _make_http_response(200, {"token": "tok-2"}),
        ]
        session = mock.MagicMock()
        session.__enter__.return_value = session
        session.post.side_effect = responses

        sa = "sa@proj.iam.gserviceaccount.com"
        provider = grpc_auth.IamIdTokenProvider(sa, "aud-123")
        with (
            mock.patch.object(google.auth, "default", return_value=(mock.MagicMock(), "proj")),
            mock.patch.object(auth_requests, "AuthorizedSession", return_value=session),
            mock.patch.object(grpc_auth.time, "monotonic", side_effect=[100.0, 200.0, 3500.0]),
        ):
            self.assertEqual(provider(), "tok-1")
            self.assertEqual(provider(), "tok-1")
            self.assertEqual(provider(), "tok-2")

        expected_url = (
            "https://iamcredentials.googleapis.com/v1/projects/-/"
            f"serviceAccounts/{sa}:generateIdToken"
        )
        self.assertEqual(session.post.call_count, 2)
        session.post.assert_called_with(
            expected_url,
            json={"audience": "aud-123", "includeEmail": True},
            timeout=grpc_auth._HTTP_TIMEOUT_SEC,
            allow_redirects=False,
            stream=True,
        )

    def test_iam_id_token_provider_rejects_url_injection_and_invalid_inputs(self) -> None:
        for bad_sa in (
            "victim@proj.iam.gserviceaccount.com:generateAccessToken#",
            "../other/sa@proj.iam.gserviceaccount.com",
            "sa@proj.iam.gserviceaccount.com?alt=json",
            "not-an-email",
            "",
        ):
            with self.subTest(bad_sa=bad_sa):
                with self.assertRaises(ValueError):
                    grpc_auth.IamIdTokenProvider(bad_sa, "aud-123")

        with self.assertRaises(ValueError):
            grpc_auth.IamIdTokenProvider("sa@proj.iam.gserviceaccount.com", "bad\r\naud")

    def test_iam_id_token_provider_wraps_fetch_failures_and_preserves_cause(self) -> None:
        provider = grpc_auth.IamIdTokenProvider("sa@proj.iam.gserviceaccount.com", "aud-123")
        root = OSError("no adc")
        with mock.patch.object(google.auth, "default", side_effect=root):
            with self.assertRaisesRegex(RuntimeError, "Failed to get identity token") as ctx:
                provider()
        self.assertIs(ctx.exception.__cause__, root)

    def test_iam_id_token_provider_rejects_empty_non_200_and_oversized_responses(self) -> None:
        cases = [
            ("empty_token", _make_http_response(200, {"token": ""}), "invalid or empty token"),
            ("int_token", _make_http_response(200, {"token": 123}), "invalid or empty token"),
            ("crlf_token", _make_http_response(200, {"token": "bad\r\ntok"}), "invalid or empty"),
            ("status_201", _make_http_response(201, {"token": "tok"}), "HTTP 201"),
            ("status_302", _make_http_response(302, {}), "HTTP 302"),
            ("status_403", _make_http_response(403, {}), "HTTP 403"),
            ("non_dict", _make_http_response(200, ["list"]), "Expected a JSON object"),
            (
                "oversized",
                _make_http_response(
                    200, raw_chunks=[b"a" * (grpc_auth._MAX_HTTP_RESPONSE_BYTES + 1)]
                ),
                "exceeded maximum allowed size",
            ),
        ]
        for label, resp, expected_cause in cases:
            with self.subTest(case=label):
                provider = grpc_auth.IamIdTokenProvider(
                    "sa@proj.iam.gserviceaccount.com", "aud-123"
                )
                session = mock.MagicMock()
                session.__enter__.return_value = session
                session.post.return_value = resp
                with (
                    mock.patch.object(
                        google.auth, "default", return_value=(mock.MagicMock(), "proj")
                    ),
                    mock.patch.object(auth_requests, "AuthorizedSession", return_value=session),
                ):
                    with self.assertRaisesRegex(
                        RuntimeError, "Failed to get identity token"
                    ) as ctx:
                        provider()
                self.assertIn(expected_cause, str(ctx.exception.__cause__))
                resp.close.assert_called_once()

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

    def test_bearer_interceptor_static_token_preserves_existing_metadata(self) -> None:
        details = _ClientCallDetails(method="/svc/M", timeout=None, metadata=[("k", "v")])
        continuation = mock.MagicMock(return_value="resp")
        grpc_auth.BearerAuthInterceptor("static-tok", "u@example.com").intercept_unary_unary(
            continuation, details, "req"
        )
        self.assertEqual(
            continuation.call_args.args[0].metadata,
            [
                ("k", "v"),
                ("authorization", "Bearer static-tok"),
                ("x-goog-user-email", "u@example.com"),
            ],
        )

    def test_bearer_interceptor_supports_callable_and_none_metadata(self) -> None:
        details = _ClientCallDetails(method="/svc/M", timeout=None, metadata=None)
        continuation = mock.MagicMock(return_value="resp")
        grpc_auth.BearerAuthInterceptor(lambda: "dyn-tok", "u@example.com").intercept_unary_unary(
            continuation, details, "req"
        )
        self.assertEqual(
            continuation.call_args.args[0].metadata,
            [("authorization", "Bearer dyn-tok"), ("x-goog-user-email", "u@example.com")],
        )

    def test_bearer_interceptor_omits_empty_and_rejects_invalid_headers(self) -> None:
        details = _ClientCallDetails(method="/svc/M", timeout=None, metadata=[("k", "v")])
        continuation = mock.MagicMock(return_value="resp")
        grpc_auth.BearerAuthInterceptor("", "").intercept_unary_unary(continuation, details, "req")
        self.assertEqual(continuation.call_args.args[0].metadata, [("k", "v")])

        with self.assertRaises(ValueError):
            grpc_auth.BearerAuthInterceptor("bad\r\ntok", "")
        with self.assertRaises(ValueError):
            grpc_auth.BearerAuthInterceptor("ok", "bad\r\nemail")
        neg_continuation = mock.MagicMock(return_value="resp")
        with self.assertRaises(ValueError):
            grpc_auth.BearerAuthInterceptor(lambda: "bad\r\ntok", "").intercept_unary_unary(
                neg_continuation, details, "req"
            )
        neg_continuation.assert_not_called()


class ChannelBuildersAndCreateGrpcChannelTest(unittest.TestCase):
    """Tests for _build_*_channel and create_grpc_channel."""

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

    def test_build_insecure_channel_wires_bearer_interceptor(self) -> None:
        raw_ch = mock.MagicMock()
        intercepted = mock.MagicMock()
        with (
            mock.patch.object(grpc, "insecure_channel", return_value=raw_ch) as insec_ch,
            mock.patch.object(grpc, "intercept_channel", return_value=intercepted) as intercept,
        ):
            ch = grpc_auth._build_insecure_channel("localhost:8080", lambda: "tok", "u@example.com")
        self.assertIs(ch, intercepted)
        insec_ch.assert_called_once_with("localhost:8080")
        self.assertIs(intercept.call_args.args[0], raw_ch)
        self.assertIsInstance(intercept.call_args.args[1], grpc_auth.BearerAuthInterceptor)

    def test_creates_secure_channel_with_auth_token(self) -> None:
        tok = _make_jwt({"email": "u@example.com"})
        raw_channel = mock.MagicMock()
        ready = mock.MagicMock()
        with (
            mock.patch.object(
                grpc_auth, "_build_secure_channel", return_value=raw_channel
            ) as build,
            mock.patch.object(grpc, "channel_ready_future", return_value=ready),
        ):
            channel = grpc_auth.create_grpc_channel(
                "https://grpc.example.com:443", env={"XMC_AUTH_TOKEN": tok}
            )
        self.assertIs(channel, raw_channel)
        self.assertEqual(build.call_args.args[0], "grpc.example.com:443")
        self.assertEqual(build.call_args.args[1](), tok)
        self.assertEqual(build.call_args.args[2], "u@example.com")

    def test_rejects_control_chars_in_xmc_auth_token(self) -> None:
        with self.assertRaises(ValueError):
            grpc_auth.create_grpc_channel(
                "grpc.example.com:443", env={"XMC_AUTH_TOKEN": "tok\r\ninjected"}
            )

    def test_preserves_https_scheme_for_cached_cli_token_lookup(self) -> None:
        tok = _make_jwt({"email": "cli@example.com"})
        future = datetime.datetime.now(datetime.UTC).timestamp() + 600.0
        with tempfile.TemporaryDirectory() as tmp:
            cred_path = pathlib.Path(tmp) / "credentials.json"
            _write_creds(
                cred_path,
                {"https://custom.example.com": {"access_token": tok, "expires_at": future}},
            )
            raw_channel = mock.MagicMock()
            with (
                mock.patch.object(
                    grpc_auth, "_build_secure_channel", return_value=raw_channel
                ) as build,
                mock.patch.object(grpc, "channel_ready_future", return_value=mock.MagicMock()),
            ):
                grpc_auth.create_grpc_channel(
                    "https://custom.example.com",
                    env={"XMC_CREDENTIALS_FILE": str(cred_path)},
                )
        self.assertEqual(build.call_args.args[0], "custom.example.com")
        self.assertEqual(build.call_args.args[1](), tok)
        self.assertEqual(build.call_args.args[2], "cli@example.com")

    def test_http_non_loopback_does_not_leak_cached_https_cli_token(self) -> None:
        tok = _make_jwt({"email": "cli@example.com"})
        future = datetime.datetime.now(datetime.UTC).timestamp() + 600.0
        with tempfile.TemporaryDirectory() as tmp:
            cred_path = pathlib.Path(tmp) / "credentials.json"
            _write_creds(
                cred_path,
                {"https://example.com": {"access_token": tok, "expires_at": future}},
            )
            raw_channel = mock.MagicMock()
            with (
                mock.patch.object(
                    grpc_auth, "_build_insecure_channel", return_value=raw_channel
                ) as build,
                mock.patch.object(grpc, "channel_ready_future", return_value=mock.MagicMock()),
            ):
                grpc_auth.create_grpc_channel(
                    "http://grpc.example.com:8080",
                    env={
                        "XMC_CREDENTIALS_FILE": str(cred_path),
                        "XMC_USER_EMAIL": "dev@example.com",
                    },
                )
        self.assertEqual(build.call_args.args[0], "grpc.example.com:8080")
        self.assertEqual(build.call_args.args[1](), "")

    def test_http_loopback_uses_cached_loopback_cli_token(self) -> None:
        tok = _make_jwt({"email": "local@example.com"})
        future = datetime.datetime.now(datetime.UTC).timestamp() + 600.0
        with tempfile.TemporaryDirectory() as tmp:
            cred_path = pathlib.Path(tmp) / "credentials.json"
            _write_creds(
                cred_path,
                {"http://localhost:8080": {"access_token": tok, "expires_at": future}},
            )
            raw_channel = mock.MagicMock()
            with (
                mock.patch.object(
                    grpc_auth, "_build_insecure_channel", return_value=raw_channel
                ) as build,
                mock.patch.object(grpc, "channel_ready_future", return_value=mock.MagicMock()),
            ):
                grpc_auth.create_grpc_channel(
                    "http://localhost:8080",
                    env={"XMC_CREDENTIALS_FILE": str(cred_path)},
                )
        self.assertEqual(build.call_args.args[0], "localhost:8080")
        self.assertEqual(build.call_args.args[1](), tok)

    def test_closes_failed_secure_channel_and_sanitizes_target_in_error(self) -> None:
        tok = _make_jwt({"email": "u@example.com"})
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
                    env={"XMC_AUTH_TOKEN": tok},
                )
        self.assertNotIn("topsecret", str(ctx.exception))
        self.assertNotIn("leak", str(ctx.exception))
        self.assertIs(ctx.exception.__cause__, timeout_err)
        raw_channel.close.assert_called_once()

    def test_insecure_fallback_drops_non_loopback_cached_token_and_closes_on_failure(self) -> None:
        tok = _make_jwt({"email": "cli@example.com"})
        future = datetime.datetime.now(datetime.UTC).timestamp() + 600.0
        with tempfile.TemporaryDirectory() as tmp:
            cred_path = pathlib.Path(tmp) / "credentials.json"
            _write_creds(
                cred_path,
                {"https://example.com": {"access_token": tok, "expires_at": future}},
            )
            secure_ch = mock.MagicMock()
            insecure_ch = mock.MagicMock()
            fail_future = mock.MagicMock()
            fail_future.result.side_effect = grpc.FutureTimeoutError()
            ok_future = mock.MagicMock()

            with (
                mock.patch.object(
                    grpc_auth,
                    "get_current_user_email",
                    side_effect=RuntimeError("no adc"),
                ),
                mock.patch.object(grpc_auth, "_build_secure_channel", return_value=secure_ch),
                mock.patch.object(
                    grpc_auth, "_build_insecure_channel", return_value=insecure_ch
                ) as build_insec,
                mock.patch.object(
                    grpc, "channel_ready_future", side_effect=[fail_future, ok_future]
                ),
                self.assertLogs(grpc_auth._LOGGER, level="WARNING") as logs,
            ):
                ch = grpc_auth.create_grpc_channel(
                    "grpc.example.com:443",
                    env={"XMC_CREDENTIALS_FILE": str(cred_path), "XMC_INSECURE_GRPC": "true"},
                )
        self.assertIs(ch, insecure_ch)
        secure_ch.close.assert_called_once()
        self.assertEqual(build_insec.call_args.args[1](), "")
        self.assertEqual(build_insec.call_args.args[2], "")
        self.assertIn("FutureTimeoutError", "\n".join(logs.output))

    def test_insecure_fallback_warning_redacts_target_and_exception_text(self) -> None:
        tok = _make_jwt({"email": "u@example.com"})
        secure_ch = mock.MagicMock()
        insecure_ch = mock.MagicMock()
        fail_future = mock.MagicMock()
        fail_future.result.side_effect = RuntimeError("secret-handshake-blob")
        ok_future = mock.MagicMock()
        with (
            mock.patch.object(grpc_auth, "_build_secure_channel", return_value=secure_ch),
            mock.patch.object(grpc_auth, "_build_insecure_channel", return_value=insecure_ch),
            mock.patch.object(grpc, "channel_ready_future", side_effect=[fail_future, ok_future]),
            self.assertLogs(grpc_auth._LOGGER, level="WARNING") as logs,
        ):
            grpc_auth.create_grpc_channel(
                "user:pass@grpc.example.com:443?api_key=leak",
                env={"XMC_AUTH_TOKEN": tok, "XMC_INSECURE_GRPC": "true"},
            )
        warn_logs = "\n".join(logs.output)
        self.assertIn("grpc.example.com:443", warn_logs)
        self.assertIn("RuntimeError", warn_logs)
        self.assertNotIn("pass@", warn_logs)
        self.assertNotIn("leak", warn_logs)
        self.assertNotIn("secret-handshake-blob", warn_logs)

    def test_closes_failed_insecure_channel_on_timeout(self) -> None:
        insecure_ch = mock.MagicMock()
        fail_future = mock.MagicMock()
        fail_future.result.side_effect = grpc.FutureTimeoutError()
        with (
            mock.patch.object(grpc_auth, "_build_insecure_channel", return_value=insecure_ch),
            mock.patch.object(grpc, "channel_ready_future", return_value=fail_future),
            mock.patch.object(grpc_auth, "load_cached_cli_token", return_value=None),
        ):
            with self.assertRaises(grpc.FutureTimeoutError):
                grpc_auth.create_grpc_channel(
                    "http://localhost:8080", env={"XMC_USER_EMAIL": "dev@example.com"}
                )
        insecure_ch.close.assert_called_once()

    def test_explicit_endpoint_does_not_leak_ambient_xmanager_endpoint_cli_email(self) -> None:
        other_tok = _make_jwt({"email": "other-deployment@example.com"})
        future = datetime.datetime.now(datetime.UTC).timestamp() + 600.0
        creds = mock.MagicMock(
            valid=True, service_account_email="adc-sa@proj.iam.gserviceaccount.com"
        )
        with tempfile.TemporaryDirectory() as tmp:
            cred_path = pathlib.Path(tmp) / "credentials.json"
            _write_creds(
                cred_path,
                {"https://other.example.com": {"access_token": other_tok, "expires_at": future}},
            )
            env = {
                "XMC_CREDENTIALS_FILE": str(cred_path),
                "XMANAGER_ENDPOINT": "grpc.other.example.com:443",
                "IAP_CLIENT_ID": "client-123",
                "XMC_CLIENT_SA": "sa@proj.iam.gserviceaccount.com",
            }
            with (
                mock.patch.object(google.auth, "default", return_value=(creds, "proj")),
                mock.patch.object(
                    grpc_auth, "_build_secure_channel", return_value=mock.MagicMock()
                ) as build,
                mock.patch.object(grpc, "channel_ready_future", return_value=mock.MagicMock()),
            ):
                grpc_auth.create_grpc_channel("grpc.target.example.com:443", env=env)
        self.assertEqual(build.call_args.args[2], "adc-sa@proj.iam.gserviceaccount.com")

    def test_uses_iap_provider_with_configured_sa_and_audience(self) -> None:
        raw_channel = mock.MagicMock()
        env = {
            "XMC_USER_EMAIL": "u@example.com",
            "IAP_CLIENT_ID": "client-123",
            "XMC_CLIENT_SA": "sa@proj.iam.gserviceaccount.com",
        }
        with (
            mock.patch.object(grpc_auth, "load_cached_cli_token", return_value=None),
            mock.patch.object(
                grpc_auth, "_build_secure_channel", return_value=raw_channel
            ) as build,
            mock.patch.object(grpc, "channel_ready_future", return_value=mock.MagicMock()),
        ):
            grpc_auth.create_grpc_channel("grpc.example.com:443", env=env)
        provider = build.call_args.args[1]
        self.assertIsInstance(provider, grpc_auth.IamIdTokenProvider)
        self.assertEqual(provider._client_sa, "sa@proj.iam.gserviceaccount.com")
        self.assertEqual(provider._audience, "client-123")

    def test_rejects_empty_or_scheme_only_endpoint(self) -> None:
        for bad_endpoint in ("", "   ", "http://", "https://", "HTTP://   "):
            with self.subTest(endpoint=bad_endpoint):
                with self.assertRaisesRegex(ValueError, "target cannot be empty"):
                    grpc_auth.create_grpc_channel(bad_endpoint, env={})

    def test_insecure_flag_without_http_falls_back_when_adc_and_iap_missing(self) -> None:
        insecure_ch = mock.MagicMock()
        with (
            mock.patch.object(grpc_auth, "load_cached_cli_token", return_value=None),
            mock.patch.object(
                grpc_auth,
                "get_current_user_email",
                side_effect=RuntimeError("no adc credentials"),
            ),
            mock.patch.object(
                grpc_auth, "_build_insecure_channel", return_value=insecure_ch
            ) as build_insec,
            mock.patch.object(grpc, "channel_ready_future", return_value=mock.MagicMock()),
            self.assertLogs(grpc_auth._LOGGER, level="WARNING") as logs,
        ):
            ch = grpc_auth.create_grpc_channel("localhost:8080", env={"XMC_INSECURE_GRPC": "true"})
        self.assertIs(ch, insecure_ch)
        self.assertEqual(build_insec.call_args.args[0], "localhost:8080")
        self.assertEqual(build_insec.call_args.args[1](), "")
        self.assertEqual(build_insec.call_args.args[2], "")
        self.assertIn("RuntimeError", "\n".join(logs.output))

    def test_insecure_channel_defaults_empty_email_when_identity_resolution_fails(self) -> None:
        insecure_ch = mock.MagicMock()
        with (
            mock.patch.object(grpc_auth, "load_cached_cli_token", return_value=None),
            mock.patch.object(
                grpc_auth,
                "get_current_user_email",
                side_effect=RuntimeError("no adc credentials"),
            ),
            mock.patch.object(
                grpc_auth, "_build_insecure_channel", return_value=insecure_ch
            ) as build_insec,
            mock.patch.object(grpc, "channel_ready_future", return_value=mock.MagicMock()),
            self.assertLogs(grpc_auth._LOGGER, level="WARNING") as logs,
        ):
            ch = grpc_auth.create_grpc_channel("http://localhost:8080", env={})
        self.assertIs(ch, insecure_ch)
        self.assertEqual(build_insec.call_args.args[2], "")
        self.assertIn("RuntimeError", "\n".join(logs.output))
        self.assertNotIn("no adc credentials", "\n".join(logs.output))

    def test_secure_channel_propagates_identity_resolution_failure(self) -> None:
        with (
            mock.patch.object(grpc_auth, "load_cached_cli_token", return_value=None),
            mock.patch.object(
                grpc_auth,
                "get_current_user_email",
                side_effect=RuntimeError("no adc credentials"),
            ),
        ):
            with self.assertRaisesRegex(RuntimeError, "no adc credentials"):
                grpc_auth.create_grpc_channel("grpc.example.com:443", env={})

    def test_prompts_for_missing_iap_client_id_and_client_sa(self) -> None:
        fake_tty = mock.MagicMock()
        fake_tty.isatty.return_value = True
        with (
            mock.patch.object(grpc_auth.sys, "stdin", fake_tty),
            mock.patch(
                "builtins.input", side_effect=["aud-prompt", "sa@proj.iam.gserviceaccount.com"]
            ),
            self.assertLogs(grpc_auth._LOGGER, level="WARNING"),
        ):
            provider = grpc_auth._resolve_token_provider(None, False, {})
        self.assertIsInstance(provider, grpc_auth.IamIdTokenProvider)
        assert isinstance(provider, grpc_auth.IamIdTokenProvider)
        self.assertEqual(provider._audience, "aud-prompt")
        self.assertEqual(provider._client_sa, "sa@proj.iam.gserviceaccount.com")

    def test_prompt_raises_runtime_error_when_stdin_is_not_a_tty(self) -> None:
        fake_non_tty = mock.MagicMock()
        fake_non_tty.isatty.return_value = False
        with (
            mock.patch.object(grpc_auth.sys, "stdin", fake_non_tty),
            mock.patch("builtins.input") as mock_input,
            self.assertLogs(grpc_auth._LOGGER, level="WARNING"),
        ):
            with self.assertRaisesRegex(RuntimeError, "stdin is not a TTY"):
                grpc_auth._resolve_token_provider(None, False, {})
        mock_input.assert_not_called()

    def test_prompt_raises_runtime_error_on_eof_or_empty_input(self) -> None:
        fake_tty = mock.MagicMock()
        fake_tty.isatty.return_value = True
        with (
            mock.patch.object(grpc_auth.sys, "stdin", fake_tty),
            mock.patch("builtins.input", side_effect=EOFError()),
            self.assertLogs(grpc_auth._LOGGER, level="WARNING"),
        ):
            with self.assertRaisesRegex(RuntimeError, "IAP_CLIENT_ID is required"):
                grpc_auth._resolve_token_provider(None, False, {})

        with (
            mock.patch.object(grpc_auth.sys, "stdin", fake_tty),
            mock.patch("builtins.input", return_value="   "),
            self.assertLogs(grpc_auth._LOGGER, level="WARNING"),
        ):
            with self.assertRaisesRegex(RuntimeError, "IAP_CLIENT_ID cannot be empty"):
                grpc_auth._resolve_token_provider(None, False, {})


if __name__ == "__main__":
    unittest.main()

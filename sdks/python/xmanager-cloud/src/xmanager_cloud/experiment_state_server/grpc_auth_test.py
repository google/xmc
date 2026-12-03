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
import contextlib
import datetime
import json
import os
import pathlib
import tempfile
import unittest
from collections import namedtuple
from typing import Any
from unittest import mock

import google.auth
import grpc
from google.auth import exceptions as google_auth_exceptions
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
    return response


def _make_session(response: mock.MagicMock) -> mock.MagicMock:
    """Creates a context-manager `AuthorizedSession` double returning `response`."""
    session = mock.MagicMock()
    session.__enter__.return_value = session
    session.get.return_value = response
    return session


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

    def test_resolve_xmc_origin_strips_grpc_and_grpc_api_prefixes(self) -> None:
        self.assertEqual(
            grpc_auth.resolve_xmc_origin("dns:///grpc.example.com:443", {}),
            "https://example.com",
        )
        self.assertEqual(
            grpc_auth.resolve_xmc_origin("grpc.api.example.com", {}),
            "https://example.com",
        )

    def test_resolve_xmc_origin_uses_api_url_only_for_localhost(self) -> None:
        env = {"XMC_API_URL": "https://xmc.example.com:443"}
        self.assertEqual(
            grpc_auth.resolve_xmc_origin("grpc.other.example.com:443", env),
            "https://other.example.com",
        )
        self.assertEqual(
            grpc_auth.resolve_xmc_origin("localhost:8080", env),
            "https://xmc.example.com",
        )

    def test_resolve_xmc_origin_returns_none_for_empty_or_invalid_target(self) -> None:
        self.assertIsNone(grpc_auth.resolve_xmc_origin("", {"XMC_API_URL": "https://a.example"}))
        self.assertIsNone(grpc_auth.resolve_xmc_origin("   ", {"XMC_API_URL": "https://a.example"}))
        with self.assertLogs(grpc_auth._LOGGER, level="WARNING") as logs:
            self.assertIsNone(grpc_auth.resolve_xmc_origin("not-a-valid-host/with/path", {}))
        self.assertIn("AuthError", "\n".join(logs.output))
        self.assertNotIn("not-a-valid-host", "\n".join(logs.output))

    def test_resolve_xmc_origin_overrides_ambient_xmanager_endpoint(self) -> None:
        env = {"XMANAGER_ENDPOINT": "grpc.other.example.com:443"}
        self.assertEqual(
            grpc_auth.resolve_xmc_origin("grpc.target.example.com:443", env),
            "https://target.example.com",
        )
        self.assertEqual(env, {"XMANAGER_ENDPOINT": "grpc.other.example.com:443"})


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
            with self.assertNoLogs(grpc_auth._LOGGER, level="WARNING"):
                self.assertIsNone(
                    grpc_auth.load_cached_cli_token(env={"XMC_CREDENTIALS_FILE": str(cred_path)})
                )

    def test_resolves_deployment_from_api_url_when_endpoint_is_none(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cred_path = pathlib.Path(tmp) / "credentials.json"
            _write_creds(
                cred_path,
                {
                    "https://xmc.example.com": {
                        "access_token": "tok-api-url",
                        "expires_at": self._future_epoch(600.0),
                    }
                },
            )
            env = {
                "XMC_CREDENTIALS_FILE": str(cred_path),
                "XMC_API_URL": "https://xmc.example.com",
            }
            self.assertEqual(grpc_auth.load_cached_cli_token(env=env), "tok-api-url")

    def test_explicit_endpoint_selects_its_own_deployment_token(self) -> None:
        future = self._future_epoch(600.0)
        with tempfile.TemporaryDirectory() as tmp:
            cred_path = pathlib.Path(tmp) / "credentials.json"
            _write_creds(
                cred_path,
                {
                    "https://other.example.com": {
                        "access_token": "OTHER-TOK",
                        "expires_at": future,
                    },
                    "https://target.example.com": {
                        "access_token": "TARGET-TOK",
                        "expires_at": future,
                    },
                },
            )
            env = {
                "XMC_CREDENTIALS_FILE": str(cred_path),
                "XMANAGER_ENDPOINT": "grpc.other.example.com:443",
            }
            self.assertEqual(grpc_auth.load_cached_cli_token(env=env), "OTHER-TOK")
            self.assertEqual(
                grpc_auth.load_cached_cli_token("grpc.target.example.com:443", env=env),
                "TARGET-TOK",
            )

    def test_applies_xmc_login_expiry_skew_and_max_lifetime(self) -> None:
        cases = [
            (20.0, None, True),
            (grpc_auth._CLI_TOKEN_EXPIRY_SKEW_SEC + 15.0, "tok", False),
            (float(grpc_auth._CLI_TOKEN_MAX_LIFETIME_SEC) - 60.0, "tok", False),
            (float(grpc_auth._CLI_TOKEN_MAX_LIFETIME_SEC) + 3600.0, None, False),
        ]
        for delta, expected, warns in cases:
            with self.subTest(delta=delta), tempfile.TemporaryDirectory() as tmp:
                cred_path = pathlib.Path(tmp) / "credentials.json"
                _write_creds(
                    cred_path,
                    {
                        "https://xmc.example.com": {
                            "access_token": "tok",
                            "expires_at": self._future_epoch(delta),
                        }
                    },
                )
                env = {"XMC_CREDENTIALS_FILE": str(cred_path)}
                logs_ctx = (
                    self.assertLogs(grpc_auth._LOGGER, level="WARNING")
                    if warns
                    else self.assertNoLogs(grpc_auth._LOGGER, level="WARNING")
                )
                with logs_ctx:
                    token = grpc_auth.load_cached_cli_token("grpc.xmc.example.com", env=env)
                self.assertEqual(token, expected)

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
                    "https://ok.example.com": {"access_token": "tok-ok", "expires_at": future},
                    "https://bool.example.com": {"access_token": "tok", "expires_at": True},
                    "https://str.example.com": {"access_token": "tok", "expires_at": "bad"},
                    "https://nan.example.com": {"access_token": "tok", "expires_at": float("nan")},
                    "https://inf.example.com": {"access_token": "tok", "expires_at": float("inf")},
                    "https://big.example.com": {"access_token": "tok", "expires_at": 1e308},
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
            self.assertEqual(
                grpc_auth.load_cached_cli_token("grpc.ok.example.com", env=env), "tok-ok"
            )
            for host in (
                "bool",
                "str",
                "nan",
                "inf",
                "big",
                "huge",
                "empty",
                "crlf",
                "nonascii",
                "missing",
            ):
                with self.subTest(host=host):
                    # Corrupt entries are rejected by their guard, not reported as expired.
                    with self.assertNoLogs(grpc_auth._LOGGER, level="WARNING"):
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
        future = datetime.datetime.now(datetime.UTC).timestamp() + 600.0
        with tempfile.TemporaryDirectory() as tmp:
            cred_path = pathlib.Path(tmp) / "credentials.json"
            _write_creds(
                cred_path,
                {"https://xmc.example.com": {"access_token": tok, "expires_at": future}},
            )
            env = {
                "XMC_CREDENTIALS_FILE": str(cred_path),
                "XMANAGER_ENDPOINT": "grpc.xmc.example.com:443",
            }
            self.assertEqual(grpc_auth.get_current_user_email(env), "cli@example.com")

    def test_get_current_user_email_uses_adc_service_account_email(self) -> None:
        creds = mock.MagicMock(valid=False, service_account_email="sa@proj.iam.gserviceaccount.com")
        with mock.patch.object(google.auth, "default", return_value=(creds, "proj")):
            self.assertEqual(
                grpc_auth.get_current_user_email({}), "sa@proj.iam.gserviceaccount.com"
            )
        creds.refresh.assert_called_once()

    def test_get_current_user_email_uses_adc_id_token(self) -> None:
        creds = mock.MagicMock(valid=True, spec=["valid", "id_token"])
        creds.id_token = "raw-id-token"
        with (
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
                    mock.patch.object(google.auth, "default", return_value=(creds, "proj")),
                    mock.patch.object(auth_requests, "AuthorizedSession", return_value=session),
                ):
                    with self.assertRaisesRegex(
                        RuntimeError, "Failed to get current user email"
                    ) as ctx:
                        grpc_auth.get_current_user_email({})
                self.assertIn(expected_cause, str(ctx.exception.__cause__))
                resp.close.assert_called_once()

    def test_get_current_user_email_accepts_userinfo_body_at_exact_size_limit(self) -> None:
        creds = mock.MagicMock(valid=True, spec=["valid"])
        prefix = b'{"email": "edge@example.com", "pad": "'
        suffix = b'"}'
        pad = b"x" * (grpc_auth._MAX_HTTP_RESPONSE_BYTES - len(prefix) - len(suffix))
        body = prefix + pad + suffix
        self.assertEqual(len(body), grpc_auth._MAX_HTTP_RESPONSE_BYTES)
        response = _make_http_response(200, raw_chunks=[body[:1000], b"", body[1000:]])
        session = _make_session(response)
        with (
            mock.patch.object(google.auth, "default", return_value=(creds, "proj")),
            mock.patch.object(auth_requests, "AuthorizedSession", return_value=session),
        ):
            self.assertEqual(grpc_auth.get_current_user_email({}), "edge@example.com")
        session.__exit__.assert_called_once()
        response.close.assert_called_once()

    def test_get_current_user_email_falls_back_to_userinfo_on_unusable_id_token(self) -> None:
        cases = [
            ("missing_email", {"sub": "u1"}, None),
            ("crlf_email", {"email": "bad\r\nemail"}, None),
            ("cert_fetch_error", None, google_auth_exceptions.TransportError("certs down")),
        ]
        for label, claims, error in cases:
            with self.subTest(case=label):
                creds = mock.MagicMock(valid=True, spec=["valid", "id_token"])
                creds.id_token = "raw-id-token"
                session = _make_session(_make_http_response(200, {"email": "ui@example.com"}))
                with (
                    mock.patch.object(google.auth, "default", return_value=(creds, "proj")),
                    mock.patch.object(
                        id_token, "verify_oauth2_token", return_value=claims, side_effect=error
                    ),
                    mock.patch.object(auth_requests, "AuthorizedSession", return_value=session),
                ):
                    self.assertEqual(grpc_auth.get_current_user_email({}), "ui@example.com")
                session.get.assert_called_once()

    def test_adc_lookup_bounds_google_auth_timeouts_and_closes_its_session(self) -> None:
        transport = mock.MagicMock()
        creds = mock.MagicMock(valid=False, service_account_email="sa@proj.iam.gserviceaccount.com")
        creds.refresh.side_effect = lambda request: request(
            "https://oauth2.googleapis.com/token", method="POST", timeout=120
        )
        with (
            mock.patch.object(google.auth, "default", return_value=(creds, "proj")),
            mock.patch.object(auth_requests, "Request", return_value=transport),
        ):
            self.assertEqual(
                grpc_auth.get_current_user_email({}), "sa@proj.iam.gserviceaccount.com"
            )
        transport.assert_called_once_with(
            "https://oauth2.googleapis.com/token",
            method="POST",
            timeout=grpc_auth._HTTP_TIMEOUT_SEC,
        )
        transport.session.close.assert_called_once()

    def test_identities_longer_than_the_cap_are_rejected(self) -> None:
        long_sub = "u" * (grpc_auth._MAX_IDENTITY_LEN + 1)
        self.assertIsNone(grpc_auth.extract_email_from_jwt(_make_jwt({"sub": long_sub})))
        at_cap = "u" * grpc_auth._MAX_IDENTITY_LEN
        self.assertEqual(grpc_auth.extract_email_from_jwt(_make_jwt({"sub": at_cap})), at_cap)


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
        tok = _make_jwt({"email": "env@example.com"})
        with (
            mock.patch.dict(os.environ, {"XMC_AUTH_TOKEN": tok}, clear=True),
            self._patch_grpc_stack() as m,
        ):
            channel = grpc_auth.create_grpc_channel("grpc.example.com:443")
        self.assertIs(channel, m["intercepted"])
        cb = mock.MagicMock()
        m["meta_creds"].call_args.args[0](mock.MagicMock(), cb)
        cb.assert_called_once_with([("authorization", f"Bearer {tok}")], None)

    def test_ignores_invalid_xmc_user_email_with_warning(self) -> None:
        tok = _make_jwt({"email": "jwt@example.com"})
        with (
            self._patch_grpc_stack() as m,
            self.assertLogs(grpc_auth._LOGGER, level="WARNING") as logs,
        ):
            grpc_auth.create_grpc_channel(
                "grpc.example.com:443",
                env={"XMC_AUTH_TOKEN": tok, "XMC_USER_EMAIL": "evil\r\nheader: x"},
            )
        continuation = mock.MagicMock()
        m["intercept"].call_args.args[1].intercept_unary_unary(
            continuation, _ClientCallDetails("/svc/M", None, None), "req"
        )
        self.assertEqual(
            continuation.call_args.args[0].metadata, [("x-goog-user-email", "jwt@example.com")]
        )
        self.assertIn("XMC_USER_EMAIL", "\n".join(logs.output))

    def test_preserves_https_scheme_for_cached_cli_token_lookup(self) -> None:
        tok = _make_jwt({"email": "cli@example.com"})
        future = datetime.datetime.now(datetime.UTC).timestamp() + 600.0
        with tempfile.TemporaryDirectory() as tmp:
            cred_path = pathlib.Path(tmp) / "credentials.json"
            _write_creds(
                cred_path,
                {"https://custom.example.com": {"access_token": tok, "expires_at": future}},
            )
            with self._patch_grpc_stack() as m:
                grpc_auth.create_grpc_channel(
                    "https://custom.example.com",
                    env={"XMC_CREDENTIALS_FILE": str(cred_path)},
                )
        self.assertEqual(m["sec_ch"].call_args.args[0], "custom.example.com")
        cb = mock.MagicMock()
        m["meta_creds"].call_args.args[0](mock.MagicMock(), cb)
        cb.assert_called_once_with([("authorization", f"Bearer {tok}")], None)
        continuation = mock.MagicMock()
        m["intercept"].call_args.args[1].intercept_unary_unary(
            continuation, _ClientCallDetails("/svc/M", None, None), "req"
        )
        self.assertEqual(
            continuation.call_args.args[0].metadata, [("x-goog-user-email", "cli@example.com")]
        )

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
                "XMC_AUTH_TOKEN": "opaque-tok",
            }
            with (
                mock.patch.object(google.auth, "default", return_value=(creds, "proj")),
                self._patch_grpc_stack() as m,
            ):
                grpc_auth.create_grpc_channel("grpc.target.example.com:443", env=env)
        continuation = mock.MagicMock()
        m["intercept"].call_args.args[1].intercept_unary_unary(
            continuation, _ClientCallDetails("/svc/M", None, None), "req"
        )
        self.assertEqual(
            continuation.call_args.args[0].metadata,
            [("x-goog-user-email", "adc-sa@proj.iam.gserviceaccount.com")],
        )

    def _bearer_and_email(self, m: dict[str, mock.MagicMock]) -> tuple[Any, Any]:
        """Invokes the wired auth plugin and audit interceptor of a patched channel."""
        cb = mock.MagicMock()
        m["meta_creds"].call_args.args[0](mock.MagicMock(), cb)
        continuation = mock.MagicMock()
        m["intercept"].call_args.args[1].intercept_unary_unary(
            continuation, _ClientCallDetails("/svc/M", None, None), "req"
        )
        return cb.call_args.args[0], continuation.call_args.args[0].metadata

    def test_explicit_endpoint_sends_its_own_cached_token_not_ambient_deployment(self) -> None:
        future = datetime.datetime.now(datetime.UTC).timestamp() + 600.0
        target_tok = _make_jwt({"email": "target@example.com"})
        with tempfile.TemporaryDirectory() as tmp:
            cred_path = pathlib.Path(tmp) / "credentials.json"
            _write_creds(
                cred_path,
                {
                    "https://other.example.com": {
                        "access_token": _make_jwt({"email": "other@example.com"}),
                        "expires_at": future,
                    },
                    "https://target.example.com": {
                        "access_token": target_tok,
                        "expires_at": future,
                    },
                },
            )
            env = {
                "XMC_CREDENTIALS_FILE": str(cred_path),
                "XMANAGER_ENDPOINT": "grpc.other.example.com:443",
            }
            with self._patch_grpc_stack() as m:
                grpc_auth.create_grpc_channel("grpc.target.example.com:443", env=env)
        bearer, metadata = self._bearer_and_email(m)
        self.assertEqual(bearer, [("authorization", f"Bearer {target_tok}")])
        self.assertEqual(metadata, [("x-goog-user-email", "target@example.com")])

    def test_opaque_cached_cli_token_resolves_email_via_adc_once(self) -> None:
        future = datetime.datetime.now(datetime.UTC).timestamp() + 600.0
        creds = mock.MagicMock(valid=True, service_account_email="adc@proj.iam.gserviceaccount.com")
        with tempfile.TemporaryDirectory() as tmp:
            cred_path = pathlib.Path(tmp) / "credentials.json"
            _write_creds(
                cred_path,
                {"https://xmc.example.com": {"access_token": "opaque-cli", "expires_at": future}},
            )
            env = {"XMC_CREDENTIALS_FILE": str(cred_path), "XMC_USER_EMAIL": "bad\r\nemail"}
            with (
                mock.patch.object(google.auth, "default", return_value=(creds, "proj")),
                mock.patch.object(
                    grpc_auth.cli_credentials,
                    "load_credentials",
                    wraps=grpc_auth.cli_credentials.load_credentials,
                ) as load_creds,
                self._patch_grpc_stack() as m,
                self.assertLogs(grpc_auth._LOGGER, level="WARNING") as logs,
            ):
                grpc_auth.create_grpc_channel("grpc.xmc.example.com:443", env=env)
        bearer, metadata = self._bearer_and_email(m)
        self.assertEqual(bearer, [("authorization", "Bearer opaque-cli")])
        self.assertEqual(metadata, [("x-goog-user-email", "adc@proj.iam.gserviceaccount.com")])
        load_creds.assert_called_once()
        self.assertEqual(sum("XMC_USER_EMAIL" in line for line in logs.output), 1)

    def test_secure_channel_propagates_identity_resolution_failure(self) -> None:
        with mock.patch.object(google.auth, "default", side_effect=OSError("no adc")):
            with self.assertRaisesRegex(RuntimeError, "Failed to get current user email"):
                grpc_auth.create_grpc_channel(
                    "grpc.example.com:443", env={"XMC_AUTH_TOKEN": "opaque-tok"}
                )

    def test_rejects_missing_auth_token_and_cli_credentials(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            missing_creds = pathlib.Path(tmp) / "missing.json"
            with self.assertRaisesRegex(RuntimeError, "No authentication token available"):
                grpc_auth.create_grpc_channel(
                    "grpc.example.com:443",
                    env={"XMC_CREDENTIALS_FILE": str(missing_creds)},
                )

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

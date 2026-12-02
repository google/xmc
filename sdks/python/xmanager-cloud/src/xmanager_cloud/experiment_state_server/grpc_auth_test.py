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


def _make_jwt(payload: dict[str, object]) -> str:
    """Encodes an unsigned JWT with the given JSON payload for unit tests."""
    header = base64.urlsafe_b64encode(b'{"alg":"none","typ":"JWT"}').rstrip(b"=").decode("ascii")
    body = (
        base64.urlsafe_b64encode(json.dumps(payload).encode("utf-8")).rstrip(b"=").decode("ascii")
    )
    return f"{header}.{body}."


def _write_creds(path: pathlib.Path, deployments: dict[str, object], mode: int = 0o600) -> None:
    """Writes a version-1 CLI credentials file with the requested file mode."""
    path.write_text(json.dumps({"version": 1, "deployments": deployments}), encoding="utf-8")
    os.chmod(path, mode)


class EndpointAndOriginTest(unittest.TestCase):
    """Tests for endpoint and deployment origin resolution."""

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

    def test_resolve_xmc_origin_strips_grpc_and_grpc_api_prefixes(self) -> None:
        self.assertEqual(
            grpc_auth.resolve_xmc_origin("dns:///grpc.example.com:443", {}),
            "https://example.com",
        )
        self.assertEqual(
            grpc_auth.resolve_xmc_origin("grpc.api.example.com", {}),
            "https://example.com",
        )

    def test_resolve_xmc_origin_falls_back_to_api_url_for_default_or_loopback(self) -> None:
        env = {"XMC_API_URL": "https://xmc.example.com:443"}
        self.assertEqual(
            grpc_auth.resolve_xmc_origin(grpc_auth._DEFAULT_XMANAGER_ENDPOINT, env),
            "https://xmc.example.com",
        )
        self.assertEqual(
            grpc_auth.resolve_xmc_origin("localhost:8080", env),
            "https://xmc.example.com",
        )

    def test_resolve_xmc_origin_returns_none_for_invalid_or_unconfigured_target(self) -> None:
        self.assertIsNone(grpc_auth.resolve_xmc_origin(grpc_auth._DEFAULT_XMANAGER_ENDPOINT, {}))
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

    def test_ignores_non_finite_or_boolean_expiry_and_missing_entry(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cred_path = pathlib.Path(tmp) / "credentials.json"
            _write_creds(
                cred_path,
                {
                    "https://bool.example.com": {"access_token": "tok", "expires_at": True},
                    "https://nan.example.com": {"access_token": "tok", "expires_at": "bad"},
                    "https://empty.example.com": {
                        "access_token": "   ",
                        "expires_at": self._future_epoch(600.0),
                    },
                },
            )
            env = {"XMC_CREDENTIALS_FILE": str(cred_path)}
            self.assertIsNone(grpc_auth.load_cached_cli_token("grpc.bool.example.com", env=env))
            self.assertIsNone(grpc_auth.load_cached_cli_token("grpc.nan.example.com", env=env))
            self.assertIsNone(grpc_auth.load_cached_cli_token("grpc.empty.example.com", env=env))
            self.assertIsNone(grpc_auth.load_cached_cli_token("grpc.other.example.com", env=env))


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
        self.assertIsNone(grpc_auth.extract_email_from_jwt("not-a-jwt"))
        self.assertIsNone(grpc_auth.extract_email_from_jwt(_make_jwt({"email": ""})))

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

    def test_get_current_user_email_falls_back_to_userinfo_when_id_token_invalid(self) -> None:
        creds = mock.MagicMock(valid=True, spec=["valid", "id_token"])
        creds.id_token = "bad-id-token"
        response = mock.MagicMock(status_code=200)
        response.json.return_value = {"email": "userinfo@example.com"}
        session = mock.MagicMock()
        session.__enter__.return_value = session
        session.get.return_value = response

        with (
            mock.patch.object(grpc_auth, "load_cached_cli_token", return_value=None),
            mock.patch.object(google.auth, "default", return_value=(creds, "proj")),
            mock.patch.object(id_token, "verify_oauth2_token", side_effect=ValueError("expired")),
            mock.patch.object(auth_requests, "AuthorizedSession", return_value=session),
        ):
            self.assertEqual(grpc_auth.get_current_user_email({}), "userinfo@example.com")

    def test_get_current_user_email_raises_runtime_error_when_userinfo_fails(self) -> None:
        creds = mock.MagicMock(valid=True, spec=["valid"])
        response = mock.MagicMock(status_code=401, text="Unauthorized")
        session = mock.MagicMock()
        session.__enter__.return_value = session
        session.get.return_value = response

        with (
            mock.patch.object(grpc_auth, "load_cached_cli_token", return_value=None),
            mock.patch.object(google.auth, "default", return_value=(creds, "proj")),
            mock.patch.object(auth_requests, "AuthorizedSession", return_value=session),
        ):
            with self.assertRaisesRegex(RuntimeError, "Failed to get current user email"):
                grpc_auth.get_current_user_email({})


class IamTokenAndInterceptorsTest(unittest.TestCase):
    """Tests for IamIdTokenProvider and gRPC auth/audit interceptors."""

    def test_iam_id_token_provider_caches_and_refreshes_on_ttl(self) -> None:
        response = mock.MagicMock()
        response.json.side_effect = [{"token": "tok-1"}, {"token": "tok-2"}]
        session = mock.MagicMock()
        session.__enter__.return_value = session
        session.post.return_value = response

        provider = grpc_auth.IamIdTokenProvider("sa@proj.iam.gserviceaccount.com", "aud-123")
        with (
            mock.patch.object(google.auth, "default", return_value=(mock.MagicMock(), "proj")),
            mock.patch.object(auth_requests, "AuthorizedSession", return_value=session),
            mock.patch.object(grpc_auth.time, "monotonic", side_effect=[100.0, 200.0, 3500.0]),
        ):
            self.assertEqual(provider(), "tok-1")
            self.assertEqual(provider(), "tok-1")
            self.assertEqual(provider(), "tok-2")
        self.assertEqual(session.post.call_count, 2)

    def test_iam_id_token_provider_wraps_fetch_failures(self) -> None:
        provider = grpc_auth.IamIdTokenProvider("sa@proj.iam.gserviceaccount.com", "aud-123")
        with mock.patch.object(google.auth, "default", side_effect=OSError("no adc")):
            with self.assertRaisesRegex(RuntimeError, "Failed to get identity token"):
                provider()

    def test_auth_metadata_plugin_attaches_bearer_or_propagates_error(self) -> None:
        cb = mock.MagicMock()
        grpc_auth.AuthMetadataPlugin(lambda: "abc")(mock.MagicMock(), cb)
        cb.assert_called_once_with([("authorization", "Bearer abc")], None)

        err = RuntimeError("boom")
        cb_err = mock.MagicMock()

        def failing_provider() -> str:
            raise err

        grpc_auth.AuthMetadataPlugin(failing_provider)(mock.MagicMock(), cb_err)
        cb_err.assert_called_once_with(None, err)

    def test_audit_and_bearer_interceptors_append_metadata(self) -> None:
        details = _ClientCallDetails(method="/svc/Method", timeout=None, metadata=[("k", "v")])
        continuation = mock.MagicMock(return_value="resp")

        res = grpc_auth.AuditMetadataInterceptor("u@example.com").intercept_unary_unary(
            continuation, details, "req"
        )
        self.assertEqual(res, "resp")
        passed_details = continuation.call_args.args[0]
        self.assertEqual(
            passed_details.metadata, [("k", "v"), ("x-goog-user-email", "u@example.com")]
        )

        continuation.reset_mock()
        grpc_auth.BearerAuthInterceptor("tok-9", "u@example.com").intercept_unary_unary(
            continuation, details, "req"
        )
        passed_bearer = continuation.call_args.args[0]
        self.assertEqual(
            passed_bearer.metadata,
            [("k", "v"), ("authorization", "Bearer tok-9"), ("x-goog-user-email", "u@example.com")],
        )


class CreateGrpcChannelTest(unittest.TestCase):
    """Tests for create_grpc_channel secure, http, and fallback paths."""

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
        build.assert_called_once()
        self.assertEqual(build.call_args.args[0], "grpc.example.com:443")
        self.assertEqual(build.call_args.args[1](), tok)
        self.assertEqual(build.call_args.args[2], "u@example.com")

    def test_creates_insecure_channel_for_http_endpoint(self) -> None:
        raw_channel = mock.MagicMock()
        ready = mock.MagicMock()
        with (
            mock.patch.object(
                grpc_auth, "_build_insecure_channel", return_value=raw_channel
            ) as build,
            mock.patch.object(grpc, "channel_ready_future", return_value=ready),
        ):
            channel = grpc_auth.create_grpc_channel(
                "http://localhost:8080", env={"XMC_USER_EMAIL": "dev@example.com"}
            )
        self.assertIs(channel, raw_channel)
        self.assertEqual(build.call_args.args[0], "localhost:8080")
        self.assertEqual(build.call_args.args[1](), "")

    def test_closes_failed_secure_channel_and_raises_without_insecure_flag(self) -> None:
        tok = _make_jwt({"email": "u@example.com"})
        raw_channel = mock.MagicMock()
        ready = mock.MagicMock()
        ready.result.side_effect = grpc.FutureTimeoutError()
        with (
            mock.patch.object(grpc_auth, "_build_secure_channel", return_value=raw_channel),
            mock.patch.object(grpc, "channel_ready_future", return_value=ready),
        ):
            with self.assertRaisesRegex(RuntimeError, "Failed to establish secure gRPC connection"):
                grpc_auth.create_grpc_channel("grpc.example.com:443", env={"XMC_AUTH_TOKEN": tok})
        raw_channel.close.assert_called_once()

    def test_falls_back_to_insecure_channel_when_configured(self) -> None:
        tok = _make_jwt({"email": "u@example.com"})
        secure_ch = mock.MagicMock()
        insecure_ch = mock.MagicMock()
        fail_future = mock.MagicMock()
        fail_future.result.side_effect = grpc.FutureTimeoutError()
        ok_future = mock.MagicMock()

        with (
            mock.patch.object(grpc_auth, "_build_secure_channel", return_value=secure_ch),
            mock.patch.object(grpc_auth, "_build_insecure_channel", return_value=insecure_ch),
            mock.patch.object(grpc, "channel_ready_future", side_effect=[fail_future, ok_future]),
        ):
            channel = grpc_auth.create_grpc_channel(
                "localhost:8080",
                env={"XMC_AUTH_TOKEN": tok, "XMC_INSECURE_GRPC": "true"},
            )
        self.assertIs(channel, insecure_ch)
        secure_ch.close.assert_called_once()

    def test_uses_iap_provider_when_no_auth_token(self) -> None:
        raw_channel = mock.MagicMock()
        ready = mock.MagicMock()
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
            mock.patch.object(grpc, "channel_ready_future", return_value=ready),
        ):
            grpc_auth.create_grpc_channel("grpc.example.com:443", env=env)
        self.assertIsInstance(build.call_args.args[1], grpc_auth.IamIdTokenProvider)


if __name__ == "__main__":
    unittest.main()

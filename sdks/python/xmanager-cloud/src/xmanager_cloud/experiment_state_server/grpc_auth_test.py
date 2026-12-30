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

# pylint: disable=too-many-lines  # 1-to-1 test suite for oversized grpc_auth.py; TODO: split alongside grpc_auth.py

"""Unit tests for xmanager_cloud.experiment_state_server.grpc_auth."""

from __future__ import annotations

import base64
import concurrent.futures
import contextlib
import datetime
import io
import json
import os
import pathlib
import tempfile
import threading
import types
import unittest
import uuid
from collections import namedtuple
from collections.abc import Iterable, Iterator
from typing import Any
from unittest import mock

import google.auth
import grpc
import requests
from google.auth import exceptions as google_auth_exceptions
from google.auth.transport import requests as auth_requests
from google.oauth2 import id_token
from xm_cloud.cli import login_command

from xmanager_cloud.experiment_state_server import grpc_auth

_ClientCallDetails = namedtuple("_ClientCallDetails", ("method", "timeout", "metadata"))
# A credentials file under a directory that does not exist, so `load_credentials`
# returns {} without a warning and never reads the real HOME.
_NO_CLI_PATH = pathlib.Path(tempfile.gettempdir()) / f"xmc-absent-{uuid.uuid4().hex}" / "c.json"
_NO_CLI_CREDS = {"XMC_CREDENTIALS_FILE": str(_NO_CLI_PATH)}


def _future_epoch(delta_sec: int = 600) -> int:
    return int(datetime.datetime.now(datetime.UTC).timestamp()) + delta_sec


def _make_jwt(payload: dict[str, object] | str) -> str:
    """Encodes an unsigned JWT with the given JSON payload or raw body string."""
    header = base64.urlsafe_b64encode(b'{"alg":"none","typ":"JWT"}').rstrip(b"=").decode("ascii")
    raw = payload.encode("utf-8") if isinstance(payload, str) else json.dumps(payload).encode()
    body = base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")
    return f"{header}.{body}."


def _email_jwt(email: str) -> str:
    """Encodes an unsigned JWT carrying only an `email` claim."""
    return _make_jwt({"email": email})


@contextlib.contextmanager
def _temp_creds_file(
    entries: dict[str, Any], *, mode: int = 0o600, filename: str = "credentials.json"
) -> Iterator[pathlib.Path]:
    """Yields a temporary version-1 CLI credentials file from `{origin: token | (token, exp)}`."""
    default_exp = _future_epoch()
    deployments = {
        origin: {
            "access_token": val[0] if isinstance(val, tuple) else val,
            "expires_at": val[1] if isinstance(val, tuple) else default_exp,
        }
        for origin, val in entries.items()
    }
    with tempfile.TemporaryDirectory() as tmp:
        path = pathlib.Path(tmp) / filename
        data = json.dumps({"version": 1, "deployments": deployments}, allow_nan=True)
        path.write_text(data, encoding="utf-8")
        os.chmod(path, mode)
        yield path


def _make_http_response(
    status_code: int = 200,
    payload: object = None,
    *,
    raw_chunks: Iterable[bytes] | None = None,
    text: str = "",
) -> mock.MagicMock:
    """Creates a streaming-compatible mock HTTP response."""
    response = mock.MagicMock(status_code=status_code, text=text)
    body = [json.dumps(payload).encode() if payload is not None else text.encode()]
    response.iter_content.return_value = iter(body if raw_chunks is None else raw_chunks)
    return response


def _make_session(response: mock.MagicMock) -> mock.MagicMock:
    """Creates a context-manager `AuthorizedSession` double returning `response`."""
    session = mock.MagicMock()
    session.__enter__.return_value = session
    session.get.return_value = response
    return session


def _spy_load_credentials() -> Any:
    """Patches `cli_credentials.load_credentials` with a pass-through spy."""
    fn = grpc_auth.cli_credentials.load_credentials
    return mock.patch.object(grpc_auth.cli_credentials, "load_credentials", wraps=fn)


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
        resolve = grpc_auth.resolve_xmc_origin
        self.assertEqual(resolve("dns:///grpc.example.com:443", {}), "https://example.com")
        self.assertEqual(resolve("grpc.api.example.com", {}), "https://example.com")

    def test_resolve_xmc_origin_uses_api_url_only_for_scheme_less_loopback(self) -> None:
        resolve, env = grpc_auth.resolve_xmc_origin, {"XMC_API_URL": "https://xmc.example.com:443"}
        self.assertEqual(resolve("grpc.other.example.com:443", env), "https://other.example.com")
        for target in ("localhost:8080", "dns:///localhost:1", "DNS://8.8.8.8/[::1]:1"):
            self.assertEqual(resolve(target, env), "https://xmc.example.com")
        for s, port in (("http", 8080), ("https", 8443)):
            for host in ("localhost", "127.0.0.1", "[::1]"):
                self.assertEqual(resolve(f"{s}://{host}:{port}", env), f"{s}://{host}:{port}")
        with self.assertLogs(grpc_auth._LOGGER, level="WARNING"):
            self.assertIsNone(resolve("ess.example.com:443", env))
        self.assertEqual(resolve("dns://8.8.8.8/grpc.dep.x.com", env), "https://dep.x.com")

    def test_resolve_xmc_origin_returns_none_for_empty_or_invalid_target(self) -> None:
        resolve = grpc_auth.resolve_xmc_origin
        self.assertIsNone(resolve("", {"XMC_API_URL": "https://a.example"}))
        self.assertIsNone(resolve("   ", {"XMC_API_URL": "https://a.example"}))
        with self.assertLogs(grpc_auth._LOGGER, level="WARNING") as logs:
            self.assertIsNone(resolve("http://secret-host.example", {}))
        self.assertIn("AuthError", "\n".join(logs.output))
        self.assertNotIn("secret-host", "\n".join(logs.output))

    def test_resolve_xmc_origin_overrides_ambient_xmanager_endpoint(self) -> None:
        env = {"XMANAGER_ENDPOINT": "grpc.other.example.com:443"}
        got = grpc_auth.resolve_xmc_origin("grpc.target.example.com:443", env)
        self.assertEqual(got, "https://target.example.com")
        self.assertEqual(env, {"XMANAGER_ENDPOINT": "grpc.other.example.com:443"})

    def test_resolve_xmc_origin_defaults_to_os_environ(self) -> None:
        with mock.patch.dict(os.environ, {"XMC_API_URL": "https://env.example.com"}, clear=True):
            got = grpc_auth.resolve_xmc_origin("localhost:8080")
        self.assertEqual(got, "https://env.example.com")


class CachedCliTokenTest(unittest.TestCase):
    """Tests for loading cached CLI bearer tokens."""

    def test_loads_token_by_endpoint_or_api_url_and_none_without_deployment(self) -> None:
        load = grpc_auth.load_cached_cli_token
        with _temp_creds_file({"https://xmc.example": "  tok-123  "}) as cred_path:
            base = {"XMC_CREDENTIALS_FILE": str(cred_path)}
            env = {**base, "XMANAGER_ENDPOINT": "grpc.xmc.example:443"}
            self.assertEqual(load(env=env), "tok-123")
            self.assertIsNone(load(endpoint="", env=env))
            self.assertEqual(load(env={**base, "XMC_API_URL": "https://xmc.example"}), "tok-123")
            with mock.patch.dict(os.environ, env, clear=True):
                self.assertEqual(load(), "tok-123")
            bad = [("XMC_API_URL", "not a url"), ("XMANAGER_ENDPOINT", "localhost:1")]
            bad += [("XMANAGER_UI_URL", "not a url"), ("XMC_DOMAIN", "bad domain")]
            for key, val in bad:
                with self.subTest(key=key), self.assertLogs(grpc_auth._LOGGER, "WARNING"):
                    self.assertIsNone(load(env={**base, key: val}))
            with self.assertNoLogs(grpc_auth._LOGGER, level="WARNING"):
                self.assertIsNone(load(env=base))

    def test_validity_window_matches_xmc_login_live_expiry(self) -> None:
        fixed_now = datetime.datetime(2026, 1, 1, tzinfo=datetime.UTC)
        now, max_sec = fixed_now.timestamp(), login_command._MAX_EXPIRES_IN_SECONDS
        frozen_dt = mock.MagicMock(wraps=datetime, UTC=datetime.UTC)
        frozen_dt.datetime.now.return_value = fixed_now
        ni = int(now)
        bad: list[Any] = [now + max_sec + 0.001, ni + max_sec + 1, 1e308, 10**400, True]
        bad.extend((float("inf"), float("-inf"), float("nan")))
        cases = (
            *((v, False, True) for v in (now + 30.0, ni + 30)),
            *((v, True, False) for v in (now + 30.001, ni + 31, now + max_sec, ni + max_sec)),
            *((v, False, False) for v in bad),
        )
        with (
            mock.patch.object(grpc_auth, "datetime", frozen_dt),
            mock.patch.object(login_command, "datetime", frozen_dt),
        ):
            log = grpc_auth._LOGGER
            for exp, valid, warns in cases:
                with self.subTest(expires_at=exp, kind=type(exp).__name__):
                    with (self.assertLogs if warns else self.assertNoLogs)(log, "WARNING"):
                        ours = grpc_auth._extract_valid_token(
                            {"access_token": "tok", "expires_at": exp}, "https://xmc.example.com"
                        )
                    self.assertEqual(ours is not None, valid)
                    self.assertEqual(login_command._live_expiry(exp) is not None, valid)

    def test_ignores_expired_token_and_logs_xmc_login_hint(self) -> None:
        with _temp_creds_file({"https://xmc.example": ("tok-old", _future_epoch(10))}) as p:
            env = {"XMC_CREDENTIALS_FILE": str(p)}
            with self.assertLogs(grpc_auth._LOGGER, level="WARNING") as logs:
                self.assertIsNone(grpc_auth.load_cached_cli_token("grpc.xmc.example", env=env))
            self.assertIn("xmc login", "\n".join(logs.output))

    @unittest.skipUnless(os.name == "posix", "POSIX permissions and filenames only")
    def test_ignores_unsafe_credentials_file_mode_and_strips_control_chars_from_log(self) -> None:
        entries = {"https://xmc.example.com": "tok-123"}
        with _temp_creds_file(entries, mode=0o644, filename="cred\nFAKE\x1b[31m.json") as p:
            env = {"XMC_CREDENTIALS_FILE": str(p)}
            with self.assertLogs(grpc_auth._LOGGER, level="WARNING") as logs:
                self.assertIsNone(grpc_auth.load_cached_cli_token("grpc.xmc.example.com", env=env))
            message = logs.records[0].getMessage()
            self.assertIn("credFAKE[31m.json", message)
            self.assertFalse(any(ch in message for ch in "\n\x1b"))

    def test_ignores_non_finite_overflow_boolean_and_invalid_token_entries(self) -> None:
        future, load = _future_epoch(), grpc_auth.load_cached_cli_token
        bad_exp = (True, "bad", float("nan"), float("inf"), float("-inf"), 1e308, 10**400)
        bad_tok = ("   ", 123, None, "a\r\nb", "tok-\u03c0")
        corrupt: dict[str, Any] = {f"exp{i}": ("tok", e) for i, e in enumerate(bad_exp)}
        corrupt.update({f"tok{i}": (t, future) for i, t in enumerate(bad_tok)})
        entries: dict[str, Any] = {f"https://{h}.example.com": v for h, v in corrupt.items()}
        entries["https://ok.example.com"] = ("tok-ok", future)
        with _temp_creds_file(entries) as cred_path:
            env = {"XMC_CREDENTIALS_FILE": str(cred_path)}
            self.assertEqual(load("grpc.ok.example.com", env=env), "tok-ok")
            for host in [*corrupt, "missing"]:
                with self.subTest(host=host), self.assertNoLogs(grpc_auth._LOGGER, "WARNING"):
                    self.assertIsNone(load(f"grpc.{host}.example.com", env=env))


class ExtractEmailAndUserEmailTest(unittest.TestCase):
    """Tests for JWT claim extraction and get_current_user_email."""

    @contextlib.contextmanager
    def _patch_adc(
        self, creds: mock.MagicMock, *, session: mock.MagicMock | None = None
    ) -> Iterator[tuple[mock.MagicMock, mock.MagicMock, mock.MagicMock]]:
        req_session = mock.MagicMock()
        with (
            mock.patch.object(google.auth, "default", return_value=(creds, "proj")) as default,
            mock.patch.object(requests, "Session", return_value=req_session),
            mock.patch.object(auth_requests, "AuthorizedSession", return_value=session) as authed,
        ):
            yield default, req_session, authed

    def test_extract_email_from_jwt_claim_precedence(self) -> None:
        long_email = "a" * (grpc_auth._MAX_IDENTITY_LEN + 1)
        cases: tuple[tuple[dict[str, Any], str], ...] = (
            ({"email": "a@b.com", "preferred_username": "alice", "sub": "u1"}, "a@b.com"),
            ({"email": "bad\r\nemail", "preferred_username": "alice", "sub": "u1"}, "alice"),
            ({"email": 123, "preferred_username": ["alice"], "sub": "u1"}, "u1"),
            ({"email": long_email, "sub": "u1"}, "u1"),
        )
        for payload, expected in cases:
            with self.subTest(expected=expected, payload=payload):
                self.assertEqual(grpc_auth.extract_email_from_jwt(_make_jwt(payload)), expected)

    def test_extract_email_from_jwt_rejects_malformed_control_chars_and_deep_nesting(self) -> None:
        deep_json = '{"a":' * 100_000 + "1" + "}" * 100_000
        for tok in (
            "not-a-jwt",
            _email_jwt(""),
            _email_jwt("evil\r\nheader: x"),
            _email_jwt("user-\u00e9"),
            _make_jwt("[]"),
            _make_jwt("null"),
            _make_jwt({"email": 123, "preferred_username": ["x"], "sub": {"k": "v"}}),
            _make_jwt(deep_json),
        ):
            with self.subTest(tok=tok[:24]):
                self.assertIsNone(grpc_auth.extract_email_from_jwt(tok))

    def test_get_current_user_email_prefers_env_var(self) -> None:
        get_email, jwt = grpc_auth.get_current_user_email, _email_jwt("jwt@x.com")
        with _temp_creds_file({"https://xmc.example": _email_jwt("cli@x.com")}) as p:
            base = {"XMC_CREDENTIALS_FILE": str(p), "XMANAGER_ENDPOINT": "grpc.xmc.example"}
            ok = {**base, "XMC_USER_EMAIL": "env@x.com"}
            for extra in ({}, {"XMC_AUTH_TOKEN": jwt}, {"XMC_AUTH_TOKEN": "opaque"}):
                with self.subTest(extra=extra), _spy_load_credentials() as load_creds:
                    with self.assertNoLogs(grpc_auth._LOGGER, "WARNING"):
                        self.assertEqual(get_email({**ok, **extra}), "env@x.com")
                    load_creds.assert_not_called()
            bad = {**base, "XMC_USER_EMAIL": "evil\r\nx"}
            for extra, want in (({}, "cli@x.com"), ({"XMC_AUTH_TOKEN": jwt}, "jwt@x.com")):
                with self.subTest(want=want), self.assertLogs(grpc_auth._LOGGER, "WARNING") as logs:
                    self.assertEqual(get_email({**bad, **extra}), want)
                    self.assertIn("XMC_USER_EMAIL", logs.output[0])

    def test_ignores_corrupt_or_invalid_path_credentials_and_falls_back_to_adc(self) -> None:
        creds = mock.MagicMock(valid=True, service_account_email="sa@proj.iam")
        log, cli, ep = grpc_auth._LOGGER, grpc_auth.cli_credentials, "grpc.xmc.example"
        nop = contextlib.nullcontext
        with tempfile.TemporaryDirectory() as tmp:
            bad = pathlib.Path(tmp) / "bad.json"
            bad.write_text("{not-json", encoding="utf-8")
            os.chmod(bad, 0o600)
            bad_env, raw_err = {"XMC_CREDENTIALS_FILE": str(bad)}, "bad\nFAKE\x1b[31m"
            auth_p = mock.patch.object(cli, "load_credentials", side_effect=cli.AuthError(raw_err))
            val_p = mock.patch.object(cli, "credentials_path", side_effect=ValueError(raw_err))
            cases: list[tuple[str, dict[str, str], Any, str]] = [
                ("corrupt", bad_env, nop(), "Corrupt credentials file"),
                ("auth_err", bad_env, auth_p, "badFAKE[31m"),
                ("val_err", bad_env, val_p, "badFAKE[31m"),
            ]
            if os.name == "posix":
                cases += [
                    ("tilde_nul", {"XMC_CREDENTIALS_FILE": "~root\x00/c.json"}, nop(), "null"),
                    ("tilde_surrogate", {"XDG_CONFIG_HOME": "~\ud800/cfg"}, nop(), "surrogate"),
                ]
            for label, cfg, ctx, expected in cases:
                env = {**cfg, "XMANAGER_ENDPOINT": ep}
                with self.subTest(case=label), ctx:
                    with self.assertLogs(log, "WARNING") as logs:
                        self.assertIsNone(grpc_auth.load_cached_cli_token(env=env))
                    msg = logs.records[0].getMessage()
                    self.assertIn(expected, msg)
                    self.assertTrue(all(ch.isprintable() for ch in msg))
                    with self._patch_adc(creds) as (d, r, _), self.assertLogs(log, "WARNING") as m:
                        self.assertEqual(grpc_auth.get_current_user_email(env), "sa@proj.iam")
                    self.assertIn(expected, m.records[0].getMessage())
                    r.close.assert_called_once()
                    self._assert_adc_request(d)

    def test_get_current_user_email_defaults_to_os_environ(self) -> None:
        with mock.patch.dict(os.environ, {"XMC_USER_EMAIL": "os@example.com"}, clear=True):
            self.assertEqual(grpc_auth.get_current_user_email(), "os@example.com")

    def test_get_current_user_email_warns_on_undecodable_auth_token_and_falls_back(self) -> None:
        creds = mock.MagicMock(valid=True, service_account_email="sa@proj.iam")
        with self._patch_adc(creds), self.assertLogs(grpc_auth._LOGGER, "WARNING") as logs:
            got = grpc_auth.get_current_user_email({"XMC_AUTH_TOKEN": "bad"})
        self.assertEqual(got, "sa@proj.iam")
        self.assertIn("XMC_AUTH_TOKEN", "\n".join(logs.output))

    def _assert_adc_request(self, default: mock.MagicMock) -> grpc_auth._BoundedTimeoutRequest:
        req = default.call_args.kwargs["request"]
        self.assertIsInstance(req, grpc_auth._BoundedTimeoutRequest)
        default.assert_called_once_with(scopes=list(grpc_auth._USERINFO_SCOPES), request=req)
        return req

    def test_get_current_user_email_uses_adc_service_account_email(self) -> None:
        creds = mock.MagicMock(valid=False, service_account_email="sa@proj.iam", id_token="raw-id")
        claims = {"email": "id@example.com"}
        with (
            self._patch_adc(creds) as (default, req_session, authed),
            mock.patch.object(id_token, "verify_oauth2_token", return_value=claims) as verify,
        ):
            self.assertEqual(grpc_auth.get_current_user_email({}), "sa@proj.iam")
        creds.refresh.assert_called_once_with(self._assert_adc_request(default))
        verify.assert_not_called()
        authed.assert_not_called()
        req_session.close.assert_called_once()

    def test_get_current_user_email_falls_back_to_userinfo_with_hardened_http(self) -> None:
        creds = mock.MagicMock(valid=True, spec=["valid", "id_token"], id_token="bad-id-token")
        session = _make_session(response := _make_http_response(200, {"email": "ui@example.com"}))
        err = ValueError("Wrong number of segments in token: b'secret-raw-id-token'")
        with (
            self._patch_adc(creds, session=session) as (default, req_session, authed),
            mock.patch.object(id_token, "verify_oauth2_token", side_effect=err),
            self.assertLogs(grpc_auth._LOGGER, level="DEBUG") as logs,
        ):
            self.assertEqual(grpc_auth.get_current_user_email({}), "ui@example.com")
        authed.assert_called_once_with(creds, auth_request=self._assert_adc_request(default))
        req_session.close.assert_called_once()
        self.assertIn("ValueError", combined_logs := "\n".join(logs.output))
        self.assertNotIn("secret-raw-id-token", combined_logs)
        url, t = grpc_auth._USERINFO_URL, grpc_auth._HTTP_TIMEOUT_SEC
        session.get.assert_called_once_with(url, timeout=t, allow_redirects=False, stream=True)
        session.__exit__.assert_called_once()
        response.close.assert_called_once()

    def test_get_current_user_email_ignores_invalid_adc_service_account_email(self) -> None:
        creds = mock.MagicMock(
            valid=True, spec=["valid", "service_account_email"], service_account_email="bad\r\nsa@x"
        )
        session = _make_session(_make_http_response(200, {"email": "fallback@example.com"}))
        with self._patch_adc(creds, session=session) as (default, req_session, _):
            self.assertEqual(grpc_auth.get_current_user_email({}), "fallback@example.com")
        req_session.request.assert_not_called()
        req_session.close.assert_called_once()
        self._assert_adc_request(default)

    def test_get_current_user_email_rejects_bad_or_oversized_userinfo_response(self) -> None:
        creds = mock.MagicMock(valid=True, spec=["valid"])
        read_past_limit = False

        def _oversized_chunks() -> Iterator[bytes]:
            nonlocal read_past_limit
            yield from (b"x" * 8192 for _ in range(grpc_auth._MAX_HTTP_RESPONSE_BYTES // 8192))
            yield b"y"
            read_past_limit = True
            yield b"should-not-be-read"

        cases = [
            ("empty_email", _make_http_response(200, {"email": "   "}), "Email not found"),
            ("crlf_email", _make_http_response(200, {"email": "bad\r\nemail"}), "Email not found"),
            ("non_str_email", _make_http_response(200, {"email": 123}), "Email not found"),
            ("oversized", _make_http_response(200, raw_chunks=_oversized_chunks()), "exceeded max"),
            ("non_dict", _make_http_response(200, ["not", "a", "dict"]), "Expected a JSON object"),
            ("redirect", _make_http_response(302, {}), "HTTP 302"),
            ("http_401", _make_http_response(401, text="secret-upstream-dump"), "HTTP 401"),
        ]
        for label, resp, expected_cause in cases:
            with self.subTest(case=label):
                session = _make_session(resp)
                with self._patch_adc(creds, session=session) as (default, req_session, _):
                    with self.assertRaisesRegex(RuntimeError, "Failed to get current user") as ctx:
                        grpc_auth.get_current_user_email({})
                self.assertIn(expected_cause, str(ctx.exception.__cause__))
                self.assertNotIn("secret", str(ctx.exception.__cause__))
                session.__exit__.assert_called_once()
                req_session.request.assert_not_called()
                req_session.close.assert_called_once()
                self._assert_adc_request(default)
                resp.close.assert_called_once()
                if label == "oversized":
                    self.assertFalse(read_past_limit)
                    resp.iter_content.assert_called_once_with(chunk_size=8192)

    def test_get_current_user_email_closes_request_session_on_adc_refresh_failure(self) -> None:
        creds = mock.MagicMock(valid=False, spec=["valid", "refresh"])
        creds.refresh.side_effect = google_auth_exceptions.RefreshError("refresh failed")
        with self._patch_adc(creds) as (default, req_session, _):
            with self.assertRaisesRegex(RuntimeError, "Failed to get current user email") as ctx:
                grpc_auth.get_current_user_email({})
        self.assertIsInstance(ctx.exception.__cause__, google_auth_exceptions.RefreshError)
        req_session.close.assert_called_once()
        self._assert_adc_request(default)

    def test_get_current_user_email_accepts_userinfo_body_at_exact_size_limit(self) -> None:
        creds = mock.MagicMock(valid=True, spec=["valid"])
        prefix, cap = b'{"email": "edge@example.com", "pad": "', grpc_auth._MAX_HTTP_RESPONSE_BYTES
        body = prefix + b"x" * (cap - len(prefix) - 2) + b'"}'
        self.assertEqual(len(body), cap)
        chunks = [body[:1000], b"", body[1000:]]
        session = _make_session(response := _make_http_response(200, raw_chunks=chunks))
        with self._patch_adc(creds, session=session) as (default, req_session, _):
            self.assertEqual(grpc_auth.get_current_user_email({}), "edge@example.com")
        response.iter_content.assert_called_once_with(chunk_size=8192)
        req_session.request.assert_not_called()
        req_session.close.assert_called_once()
        self._assert_adc_request(default)
        session.__exit__.assert_called_once()
        response.close.assert_called_once()

    def test_get_current_user_email_falls_back_to_userinfo_on_unusable_id_token(self) -> None:
        cases: tuple[tuple[str, Any, Any], ...] = (
            ("missing_email", {"sub": "u1"}, None),
            ("crlf_email", {"email": "bad\r\nemail"}, None),
            ("non_str_email", {"email": 123}, None),
            ("missing_iss", None, KeyError("iss")),
            ("bad_certs", None, TypeError("bad certs")),
            ("deep_json", None, RecursionError("deep")),
            ("pyjwt_missing", None, ImportError("pyjwt")),
            ("non_signing_key", None, AttributeError("no verify")),
            ("cert_fetch_error", None, google_auth_exceptions.TransportError("certs down")),
        )
        for label, claims, error in cases:
            with self.subTest(case=label):
                creds = mock.MagicMock(valid=True, spec=["valid", "id_token"], id_token="raw-id")
                session = _make_session(_make_http_response(200, {"email": "ui@example.com"}))
                p = mock.patch.object(
                    id_token, "verify_oauth2_token", return_value=claims, side_effect=error
                )
                with self._patch_adc(creds, session=session), p:
                    self.assertEqual(grpc_auth.get_current_user_email({}), "ui@example.com")
                session.get.assert_called_once()

    def test_bounded_timeout_request_caps_google_auth_timeouts(self) -> None:
        url, body, hdrs = "https://oauth2.example/token", b"grant=x", {"x-k": "1"}
        bad: list[Any] = [120, 10, 10.0, 15.0, 10**400, -(10**400), 0, -5, -0.5, None, True]
        bad.extend((float("nan"), float("inf"), float("-inf")))

        def _post(t: Any) -> Any:
            return lambda r: r(url, "POST", body, hdrs, t, allow_redirects=True)

        pairs = ((3, 3.0), (2.5, 2.5), *((v, 10.0) for v in bad))
        calls: list[tuple[Any, Any, str, Any, Any, float]] = [
            ("omitted", lambda r: r(url), "GET", None, None, 10.0),
            ("kw=2", lambda r: r(url, timeout=2), "GET", None, None, 2.0),
            *((g, _post(g), "POST", body, hdrs, s) for g, s in pairs),
        ]
        for label, invoke, method, data, req_hdrs, sent in calls:
            with self.subTest(case=label):
                raw = mock.MagicMock(status_code=200, headers={"x-r": "1"}, content=b"ok")
                session = mock.MagicMock(**{"request.return_value": raw})
                request = grpc_auth._BoundedTimeoutRequest(session=session)
                self.assertIsInstance(request, auth_requests.Request)
                resp = invoke(request)
                self.assertEqual((resp.status, resp.headers, resp.data), (200, {"x-r": "1"}, b"ok"))
                kw = {"data": data, "headers": req_hdrs, "timeout": sent, "allow_redirects": False}
                session.request.assert_called_once_with(method, url, **kw)

    def test_adc_lookup_uses_bounded_request_for_refresh_and_id_token_and_closes_it(self) -> None:
        creds = mock.MagicMock(valid=False, spec=["valid", "refresh", "id_token"], id_token="raw")
        claims = {"email": "id@example.com"}
        with (
            self._patch_adc(creds) as (default, req_session, authed),
            mock.patch.object(id_token, "verify_oauth2_token", return_value=claims) as verify,
        ):
            self.assertEqual(grpc_auth.get_current_user_email({}), "id@example.com")
        req = self._assert_adc_request(default)
        creds.refresh.assert_called_once_with(req)
        verify.assert_called_once_with("raw", req)
        authed.assert_not_called()
        req_session.close.assert_called_once()

    def test_get_current_user_email_explicit_endpoint_and_bad_or_opaque_token(self) -> None:
        get_email, sa = grpc_auth.get_current_user_email, "adc@proj.iam"
        creds = mock.MagicMock(valid=True, service_account_email=sa)
        entries = {f"https://{h}.x.com": _email_jwt(f"{h}@x.com") for h in ("other", "target")}
        with _temp_creds_file(entries) as cred_path:
            env = {"XMC_CREDENTIALS_FILE": str(cred_path), "XMANAGER_ENDPOINT": "grpc.other.x.com"}
            self.assertEqual(get_email(env), "other@x.com")
            self.assertEqual(get_email(env, endpoint="grpc.target.x.com"), "target@x.com")
            bad_tok = _email_jwt("bad@example.com") + "AAAA AAAA"
            self.assertEqual(grpc_auth.extract_email_from_jwt(bad_tok), "bad@example.com")
            for tok, expected_msg in (("opaque", "No identity claim"), (bad_tok, "invalid header")):
                with self.subTest(tok=tok), self._patch_adc(creds):
                    with self.assertLogs(grpc_auth._LOGGER, "WARNING") as logs:
                        self.assertEqual(get_email({**env, "XMC_AUTH_TOKEN": tok}), sa)
                    self.assertEqual(len(logs.output), 1)
                    self.assertIn(expected_msg, logs.output[0])

    def test_identities_longer_than_the_cap_are_rejected(self) -> None:
        cap = grpc_auth._MAX_IDENTITY_LEN
        long_sub, at_cap = "u" * (cap + 1), "u" * cap
        self.assertIsNone(grpc_auth.extract_email_from_jwt(_make_jwt({"sub": long_sub})))
        self.assertEqual(grpc_auth.extract_email_from_jwt(_make_jwt({"sub": at_cap})), at_cap)
        env = {"XMC_USER_EMAIL": long_sub, "XMC_AUTH_TOKEN": _email_jwt("ok@example.com")}
        with self.assertLogs(grpc_auth._LOGGER, level="WARNING") as logs:
            self.assertEqual(grpc_auth.get_current_user_email(env), "ok@example.com")
        self.assertIn("XMC_USER_EMAIL", logs.output[0])
        with self.assertRaisesRegex(ValueError, "too long"):
            grpc_auth.AuditMetadataInterceptor(long_sub)
        cont, details = mock.MagicMock(return_value="ok"), _ClientCallDetails("/svc/M", None, None)
        grpc_auth.AuditMetadataInterceptor(at_cap).intercept_unary_unary(cont, details, "req")
        self.assertEqual(cont.call_args.args[0].metadata, [("x-goog-user-email", at_cap)])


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
        res = grpc_auth.AuditMetadataInterceptor(" u@example.com ").intercept_unary_unary(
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


class IamIdTokenProviderAndBearerInterceptorTest(unittest.TestCase):
    """Tests for IamIdTokenProvider and BearerAuthInterceptor."""

    _SA = "sa@proj.iam.gserviceaccount.com"
    _ERR = "Failed to get identity token"

    @contextlib.contextmanager
    def _patch_iam(self, resp: Any, creds: Any = None, err: Any = None, stage: str = "ok") -> Any:
        creds = creds or mock.MagicMock(valid=True)
        req_s, sess = mock.MagicMock(), _make_session(resp)
        sess.post.return_value = resp
        kw: dict[str, Any] = {"side_effect": err} if err else {"return_value": (creds, "p")}
        p1 = mock.patch.object(requests, "Session", return_value=req_s)
        p2 = mock.patch.object(auth_requests, "AuthorizedSession", return_value=sess)
        with mock.patch.object(google.auth, "default", **kw) as default, p1, p2 as authed:
            try:
                yield sess
            finally:
                req = default.call_args.kwargs["request"]
                self.assertIsInstance(req, grpc_auth._BoundedTimeoutRequest)
                self.assertIsInstance(req, auth_requests.Request)
                self.assertIs(req.session, req_s)
                default.assert_called_once_with(scopes=list(grpc_auth._IAM_SCOPES), request=req)
                if not creds.valid and err is None:
                    creds.refresh.assert_called_once_with(req)
                has_auth = stage in ("ok", "post")
                if has_auth:
                    authed.assert_called_once_with(creds, auth_request=req)
                ex, cl = sess.__exit__.call_count, req_s.close.call_count
                self.assertEqual((ex, cl), (int(has_auth), 1))
                if stage == "ok":
                    resp.close.assert_called_once()

    def _fetch(self, provider: Any, resp: Any, creds: Any = None) -> Any:
        """Calls `provider()` with ADC, `requests.Session`, and `AuthorizedSession` mocked."""
        with self._patch_iam(resp, creds) as sess:
            provider()
        return sess

    def test_iam_provider_posts_bounded_request_and_caches_until_ttl(self) -> None:
        provider = grpc_auth.IamIdTokenProvider(f" {self._SA} ", " aud-123 ")
        creds = mock.MagicMock(valid=False)
        no_adc = mock.patch.object(google.auth, "default", side_effect=AssertionError("no ADC"))
        ticks = [100.0, 3399.0, 3400.0, 3401.0, 3402.0]
        with mock.patch.object(grpc_auth.time, "monotonic", side_effect=ticks):
            sess = self._fetch(provider, _make_http_response(200, {"token": " tok-1 "}), creds)
            with no_adc:
                self.assertEqual(provider(), "tok-1")
            with self.assertRaisesRegex(RuntimeError, self._ERR):
                self._fetch(provider, _make_http_response(500, {}))
            self._fetch(provider, _make_http_response(200, {"token": "tok-2"}))
            with no_adc:
                self.assertEqual(provider(), "tok-2")
        url = f"https://iamcredentials.googleapis.com/v1/projects/-/serviceAccounts/{self._SA}:generateIdToken"
        body = {"audience": "aud-123", "includeEmail": True}
        sess.post.assert_called_once_with(
            url, json=body, timeout=grpc_auth._HTTP_TIMEOUT_SEC, allow_redirects=False, stream=True
        )

    def test_iam_provider_percent_encodes_the_service_account_in_the_url(self) -> None:
        provider = grpc_auth.IamIdTokenProvider("a%b@proj.iam.gserviceaccount.com", "aud")
        sess = self._fetch(provider, _make_http_response(200, {"token": "t"}))
        self.assertIn("/serviceAccounts/a%25b@proj.", sess.post.call_args.args[0])

    def test_iam_provider_fetches_once_for_concurrent_callers(self) -> None:
        provider = grpc_auth.IamIdTokenProvider(self._SA, "aud")
        resp = _make_http_response(200, {"token": "tok"})
        started, entered, release = (threading.Event() for _ in range(3))

        def slow_post(*_: Any, **__: Any) -> mock.MagicMock:
            started.set()
            if not release.wait(5):
                raise TimeoutError("release not signaled")
            return resp

        def call_second() -> str:
            entered.set()
            return provider()

        with self._patch_iam(resp) as sess, concurrent.futures.ThreadPoolExecutor(2) as pool:
            sess.post.side_effect = slow_post
            try:
                first = pool.submit(provider)
                self.assertTrue(started.wait(5))
                second = pool.submit(call_second)
                self.assertTrue(entered.wait(5))
                with self.assertRaises(concurrent.futures.TimeoutError):
                    second.result(0.05)
            finally:
                release.set()
            self.assertEqual((first.result(5), second.result(5)), ("tok", "tok"))
        sess.post.assert_called_once()

    def test_iam_provider_rejects_url_injection_and_invalid_audience(self) -> None:
        sa, iam = self._SA, grpc_auth.IamIdTokenProvider
        bad: list[Any] = [f"{sa}:generateAccessToken#", f"../other/{sa}", "sa@p..com"]
        bad.extend([f"{sa}?alt=json", "a" * 251 + "@p.com", "not-an-email", "", None])
        for bad_sa in bad:
            with self.subTest(bad_sa=bad_sa), self.assertRaises(ValueError):
                iam(bad_sa, "aud-123")
        longest_sa = "a" * 250 + "@p.com"  # 256 characters, the maximum accepted.
        sess = self._fetch(iam(longest_sa, "aud"), _make_http_response(200, {"token": "t"}))
        self.assertIn(f"/{longest_sa}:generateIdToken", sess.post.call_args.args[0])
        for bad_aud in ("", "  ", "bad\r\naud", "a" * (grpc_auth._MAX_IDENTITY_LEN + 1)):
            with self.subTest(bad_aud=bad_aud), self.assertRaises(ValueError):
                iam(sa, bad_aud)

    def test_iam_provider_wraps_adc_refresh_and_post_failures(self) -> None:
        provider = grpc_auth.IamIdTokenProvider(self._SA, "aud-123")
        cases: tuple[tuple[str, Exception], ...] = (
            ("default", google_auth_exceptions.DefaultCredentialsError("no adc")),
            ("refresh", google_auth_exceptions.TransportError("refresh failed")),
            ("post", requests.ConnectionError("iam unreachable")),
        )
        for stage, err in cases:
            creds = mock.MagicMock(valid=(stage != "refresh"))
            creds.refresh.side_effect = err if stage == "refresh" else None
            def_err = err if stage == "default" else None
            p = self._patch_iam(mock.MagicMock(), creds, def_err, stage)
            with self.subTest(stage=stage):
                with p as sess, self.assertRaisesRegex(RuntimeError, self._ERR) as ctx:
                    sess.post.side_effect = err if stage == "post" else None
                    provider()
                self.assertEqual((ctx.exception.__cause__, provider._cached_token), (err, None))

    def test_iam_provider_wraps_failures_without_caching_them(self) -> None:
        read_past_limit = False

        def _oversized_chunks() -> Any:
            nonlocal read_past_limit
            yield from (b"a" * 8192 for _ in range(grpc_auth._MAX_HTTP_RESPONSE_BYTES // 8192))
            yield b"b"
            read_past_limit = True
            yield b"should-not-be-read"

        mk, provider = _make_http_response, grpc_auth.IamIdTokenProvider(self._SA, "aud-123")
        big = mk(200, raw_chunks=_oversized_chunks())
        cases = (
            ("empty", mk(200, {"token": ""}), "invalid or empty token"),
            ("int", mk(200, {"token": 123}), "invalid or empty token"),
            ("crlf", mk(200, {"token": "bad\r\ntok"}), "invalid or empty"),
            ("201", mk(201, {"token": "tok"}), "HTTP 201"),
            ("302", mk(302, {}), "HTTP 302"),
            ("non_dict", mk(200, ["list"]), "Expected a JSON object"),
            ("oversized", big, "exceeded maximum allowed size"),
        )
        for label, resp, expected_cause in cases:
            with self.subTest(case=label):
                with self.assertRaisesRegex(RuntimeError, self._ERR) as ctx:
                    self._fetch(provider, resp)
                self.assertIn(expected_cause, str(ctx.exception.__cause__))
                self.assertIsNone(provider._cached_token)
                if label == "oversized":
                    self.assertFalse(read_past_limit)
                    big.iter_content.assert_called_once_with(chunk_size=8192)

    def test_bearer_interceptor_adds_static_or_provided_token_and_email(self) -> None:
        au, em = "authorization", "x-goog-user-email"
        cases: tuple[tuple[Any, str, list[tuple[str, str]]], ...] = (
            (" tok ", "u@x.com", [(au, "Bearer tok"), (em, "u@x.com")]),
            (lambda: " dyn ", "", [(au, "Bearer dyn")]),
            ("", "", []),
            (lambda: "", " u@x.com ", [(em, "u@x.com")]),
        )
        for token, email, expected in cases:
            with self.subTest(token=token, email=email):
                cont = mock.MagicMock(return_value="resp")
                call = _ClientCallDetails("/M", None, [("k", "v")])
                fn = grpc_auth.BearerAuthInterceptor(token, email).intercept_unary_unary
                got = (fn(cont, call, "r"), cont.call_args.args[0].metadata)
                self.assertEqual(got, ("resp", [("k", "v"), *expected]))

    def test_bearer_interceptor_rejects_unsafe_tokens_and_emails(self) -> None:
        cls, call = grpc_auth.BearerAuthInterceptor, _ClientCallDetails("/svc/M", None, None)
        for token, email in (("a\r\nb", ""), ("tok", "bad\r\nemail"), ("tok", "u" * 2000)):
            with self.subTest(token=token, email=email[:10]), self.assertRaises(ValueError):
                cls(token, email)
        bad_types: tuple[Any, ...] = (None, 123)
        for bad_token in bad_types:
            with self.subTest(bad_token=bad_token), self.assertRaises(TypeError):
                cls(bad_token)
        bad_returns: tuple[Any, ...] = ("a b", 123, None)
        for provided in bad_returns:
            with self.subTest(provided=provided):
                cont = mock.MagicMock()
                with self.assertRaises(ValueError):
                    cls(mock.Mock(return_value=provided)).intercept_unary_unary(cont, call, "req")
                cont.assert_not_called()
        err, cont = RuntimeError("iam down"), mock.MagicMock()
        with self.assertRaises(RuntimeError) as ctx:
            cls(mock.Mock(side_effect=err)).intercept_unary_unary(cont, call, "req")
        self.assertEqual((ctx.exception, cont.call_count), (err, 0))


class SecureChannelBuilderAndCreateGrpcChannelTest(unittest.TestCase):
    """Tests for _build_secure_channel, _connect_channel, and create_grpc_channel."""

    @contextlib.contextmanager
    def _patch_grpc_stack(self, ready_side_effect: Any = None) -> Any:
        mocks: dict[str, mock.MagicMock] = {
            "ssl_creds": mock.MagicMock(),
            "call_creds": mock.MagicMock(),
            "comp_creds": mock.MagicMock(),
            "raw_ch": mock.MagicMock(),
            "insec_raw": mock.MagicMock(),
            "intercepted": mock.MagicMock(),
            "insec_intercepted": mock.MagicMock(),
            "ready": mock.MagicMock(),
        }
        if ready_side_effect is not None:
            mocks["ready"].result.side_effect = ready_side_effect

        def intercept_channel(channel: Any, *_: Any) -> mock.MagicMock:
            insecure = channel is mocks["insec_raw"]
            return mocks["insec_intercepted" if insecure else "intercepted"]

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
                grpc, "insecure_channel", return_value=mocks["insec_raw"]
            ) as insec_ch,
            mock.patch.object(
                grpc, "intercept_channel", side_effect=intercept_channel
            ) as intercept,
            mock.patch.object(grpc, "channel_ready_future", return_value=mocks["ready"]) as ready_f,
        ):
            mocks.update(
                meta_creds=meta_creds,
                composite=composite,
                sec_ch=sec_ch,
                insec_ch=insec_ch,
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
            m["intercept"].side_effect = KeyboardInterrupt()
            with self.assertRaises(KeyboardInterrupt):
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

    def _assert_channel_auth(self, m: dict[str, mock.MagicMock], token: str, email: str) -> None:
        """Asserts the patched channel wires `token` and `email` into RPC metadata."""
        cb = mock.MagicMock()
        m["meta_creds"].call_args.args[0](mock.MagicMock(), cb)
        continuation = mock.MagicMock()
        m["intercept"].call_args.args[1].intercept_unary_unary(
            continuation, _ClientCallDetails("/svc/M", None, None), "req"
        )
        cb.assert_called_once_with([("authorization", f"Bearer {token}")], None)
        continuation.assert_called_once()
        self.assertEqual(continuation.call_args.args[0].metadata, [("x-goog-user-email", email)])

    def test_create_grpc_channel_reads_os_environ_when_env_is_none(self) -> None:
        tok = _email_jwt("env@example.com")
        with (
            mock.patch.dict(os.environ, {"XMC_AUTH_TOKEN": tok}, clear=True),
            self._patch_grpc_stack() as m,
        ):
            channel = grpc_auth.create_grpc_channel("grpc.example.com:443")
        self.assertIs(channel, m["intercepted"])
        self._assert_channel_auth(m, tok, "env@example.com")

    def test_xmc_user_email_precedence_and_invalid_fallback(self) -> None:
        tok, cli_tok = _email_jwt("jwt@example.com"), _email_jwt("cli@example.com")
        log = grpc_auth._LOGGER
        with _temp_creds_file({"https://example.com": cli_tok}) as cred_path:
            base = {"XMC_CREDENTIALS_FILE": str(cred_path)}
            for extra, exp_tok, loads in (({"XMC_AUTH_TOKEN": tok}, tok, 0), ({}, cli_tok, 1)):
                with self.subTest(loads=loads), self._patch_grpc_stack() as m:
                    with _spy_load_credentials() as load_creds, self.assertNoLogs(log, "WARNING"):
                        env = {**base, "XMC_USER_EMAIL": "u@x.com", **extra}
                        grpc_auth.create_grpc_channel("grpc.example.com:443", env=env)
                    self.assertEqual(load_creds.call_count, loads)
                    self._assert_channel_auth(m, exp_tok, "u@x.com")
        with self._patch_grpc_stack() as m, self.assertLogs(log, "WARNING") as logs:
            env = {"XMC_AUTH_TOKEN": tok, "XMC_USER_EMAIL": "evil\r\nx"}
            grpc_auth.create_grpc_channel("grpc.example.com:443", env=env)
        self._assert_channel_auth(m, tok, "jwt@example.com")
        self.assertIn("XMC_USER_EMAIL", "\n".join(logs.output))

    def test_preserves_https_scheme_for_cached_cli_token_lookup(self) -> None:
        tok, ch = _email_jwt("cli@example.com"), grpc_auth.create_grpc_channel
        creds_ctx = _temp_creds_file({"https://custom.example": tok})
        with creds_ctx as p, self._patch_grpc_stack() as m:
            ch("https://custom.example", env={"XMC_CREDENTIALS_FILE": str(p)})
        self.assertEqual(m["sec_ch"].call_args.args[0], "custom.example")
        self._assert_channel_auth(m, tok, "cli@example.com")

    def test_explicit_endpoint_uses_own_cached_token_over_ambient_env(self) -> None:
        entries = {f"https://{h}.x": _email_jwt(f"{h}@x") for h in ("other", "api", "target")}
        with _temp_creds_file(entries) as p, self._patch_grpc_stack() as m:
            env = {"XMC_CREDENTIALS_FILE": str(p), "XMC_API_URL": "https://api.x"}
            env["XMANAGER_ENDPOINT"] = "grpc.other.x:443"
            grpc_auth.create_grpc_channel("grpc.target.x:443", env=env)
        self._assert_channel_auth(m, entries["https://target.x"], "target@x")

    def test_scheme_less_loopback_uses_api_url_deployment_token(self) -> None:
        api_tok = _email_jwt("api@example.com")
        with _temp_creds_file({"https://api.example.com": api_tok}) as cred_path:
            env = {"XMC_CREDENTIALS_FILE": str(cred_path), "XMC_API_URL": "https://api.example.com"}
            for loopback in ("localhost:50051", "127.0.0.1:1", "[::1]:1"):
                with self.subTest(loopback=loopback), self._patch_grpc_stack() as m:
                    grpc_auth.create_grpc_channel(loopback, env=env)
                    self._assert_channel_auth(m, api_tok, "api@example.com")

    def test_https_loopback_keys_own_origin_not_api_url_deployment(self) -> None:
        local_tok = _email_jwt("local@example.com")
        entries = {"https://api.x": _email_jwt("a@x"), "https://localhost:8443": local_tok}
        with _temp_creds_file(entries) as cred_path:
            env = {"XMC_CREDENTIALS_FILE": str(cred_path), "XMC_API_URL": "https://api.x"}
            for uncached in ("https://127.0.0.1:8443", "https://[::1]:8443"):
                rx = self.assertRaisesRegex(RuntimeError, "IAP_CLIENT_ID is required")
                st = mock.Mock(isatty=lambda: False)
                with self.subTest(endpoint=uncached), self._adc():
                    with self._stdio(st, inp=None), self._warn() as logs, rx:
                        grpc_auth.create_grpc_channel(uncached, env=env)
                    self.assertIn("IAP_CLIENT_ID not set", logs.output[0])
            with self._patch_grpc_stack() as m:
                grpc_auth.create_grpc_channel("https://localhost:8443", env=env)
            self._assert_channel_auth(m, local_tok, "local@example.com")

    def test_opaque_token_resolves_email_via_adc_reading_creds_once(self) -> None:
        creds = mock.MagicMock(valid=True, service_account_email="adc@proj.iam")
        entries = {"https://xmc.x.com": "opaque-cli", "https://other.x.com": _email_jwt("o@x.com")}
        cases: tuple[tuple[str, dict[str, str], int, str], ...] = (
            ("grpc.xmc.x.com:443", {}, 1, "opaque-cli"),
            ("grpc.other.x.com:443", {"XMC_AUTH_TOKEN": "opaque-tok"}, 0, "opaque-tok"),
        )
        with _temp_creds_file(entries) as cred_path:
            base = {"XMC_CREDENTIALS_FILE": str(cred_path), "XMC_USER_EMAIL": "bad\r\nemail"}
            for endpoint, extra, load_count, tok in cases:
                with (
                    self.subTest(endpoint=endpoint),
                    mock.patch.object(google.auth, "default", return_value=(creds, "proj")),
                    mock.patch.object(requests, "Session"),
                    _spy_load_credentials() as load_creds,
                    self._patch_grpc_stack() as m,
                    self.assertLogs(grpc_auth._LOGGER, "WARNING") as logs,
                ):
                    grpc_auth.create_grpc_channel(endpoint, env={**base, **extra})
                    self._assert_channel_auth(m, tok, "adc@proj.iam")
                    self.assertEqual(load_creds.call_count, load_count)
                    self.assertEqual(sum("XMC_USER_EMAIL" in line for line in logs.output), 1)

    def test_secure_channel_propagates_identity_resolution_failure(self) -> None:
        req_session = mock.MagicMock()
        with (
            mock.patch.object(google.auth, "default", side_effect=OSError("no adc")) as default,
            mock.patch.object(requests, "Session", return_value=req_session),
            self.assertLogs(grpc_auth._LOGGER, level="WARNING") as logs,
            self.assertRaisesRegex(RuntimeError, "Failed to get current user email"),
        ):
            grpc_auth.create_grpc_channel("grpc.example.com:443", env={"XMC_AUTH_TOKEN": "opaque"})
        req_session.close.assert_called_once()
        default.assert_called_once()
        self.assertEqual(len(logs.output), 1)
        self.assertIn("No identity claim in the bearer token", logs.output[0])

    _EP = "grpc.example.com:443"
    _SA = "sa@p.iam.gserviceaccount.com"
    _ADC_EMAIL = "adc@proj.iam.gserviceaccount.com"
    _EM, _AU = "x-goog-user-email", "authorization"
    _BASE_ENV = types.MappingProxyType(
        {**_NO_CLI_CREDS, "XMC_AUTH_TOKEN": "t", "XMC_USER_EMAIL": "u@x.com"}
    )
    _FB_ENV = types.MappingProxyType({**_BASE_ENV, "XMC_INSECURE_GRPC": "1"})

    def _ch(self, ep: str, env: Any) -> Any:
        return grpc_auth.create_grpc_channel(ep, env=env)

    def _adc(self, err: Exception | None = None) -> Any:
        if err is not None:
            return mock.patch.object(google.auth, "default", side_effect=err)
        creds = mock.MagicMock(valid=True, service_account_email=self._ADC_EMAIL)
        return mock.patch.object(google.auth, "default", return_value=(creds, "proj"))

    def _warn(self) -> Any:
        return self.assertLogs(grpc_auth._LOGGER, "WARNING")

    def _plugin_auth(self, m: dict[str, mock.MagicMock]) -> list[tuple[str, str]]:
        cb = mock.MagicMock()
        m["meta_creds"].call_args.args[0](mock.MagicMock(), cb)
        self.assertIsNone(cb.call_args.args[1])
        return cb.call_args.args[0]

    def _closes(self, m: dict[str, mock.MagicMock]) -> tuple[int, int]:
        return (m["intercepted"].close.call_count, m["insec_intercepted"].close.call_count)

    def _assert_wired_iam_auth(self, m: dict[str, Any], sa: str, aud: str, email: str = "") -> None:
        resp, req_s = _make_http_response(200, {"token": "iam-tok"}), mock.MagicMock()
        sess = _make_session(resp)
        sess.post.return_value = resp
        p1 = mock.patch.object(requests, "Session", return_value=req_s)
        p2 = mock.patch.object(auth_requests, "AuthorizedSession", return_value=sess)
        with self._adc() as d, p1, p2:
            self.assertEqual(self._plugin_auth(m), [(self._AU, "Bearer iam-tok")])
        self.assertIsInstance(d.call_args.kwargs["request"], grpc_auth._BoundedTimeoutRequest)
        tls = self._interceptor_metadata(m["intercept"].call_args_list[0].args[1])
        self.assertEqual((resp.close.call_count, req_s.close.call_count), (1, 1))
        self.assertEqual(tls, [(self._EM, email or self._ADC_EMAIL)])
        want = {"audience": aud, "includeEmail": True}
        self.assertEqual(sess.post.call_args.kwargs["json"], want)
        self.assertTrue(sess.post.call_args.args[0].endswith(f"/{sa}:generateIdToken"))

    def test_without_token_uses_iap_impersonation_provider(self) -> None:
        env = {**_NO_CLI_CREDS, "IAP_CLIENT_ID": "aud-1", "XMC_CLIENT_SA": self._SA}
        with self._adc(), self._patch_grpc_stack() as m:
            self._ch(self._EP, env)
        self._assert_wired_iam_auth(m, self._SA, "aud-1")
        m["insec_ch"].assert_not_called()

    @contextlib.contextmanager
    def _stdio(self, stdin: Any, out: Any = ..., err: Any = ..., inp: Any = ...) -> Any:
        with contextlib.ExitStack() as s:
            for attr, val in (("stdin", stdin), ("stdout", out), ("stderr", err)):
                if val is not ...:
                    s.enter_context(mock.patch.object(grpc_auth.sys, attr, val))
            if inp is not ...:
                yield s.enter_context(mock.patch("builtins.input", side_effect=inp))
            else:
                yield None

    class _FakeIO(io.StringIO):
        def __init__(self, text: str = "", flush_err: Exception | None = None) -> None:
            super().__init__(text)
            self._flush_err = flush_err

        def isatty(self) -> bool:
            return True

        def flush(self) -> None:
            if self._flush_err is not None:
                raise self._flush_err

    def test_without_token_prompts_for_iap_settings_only_on_a_tty(self) -> None:
        req, no_tty = "set the IAP_CLIENT_ID environment variable", "cannot be prompted for here"
        errs = [mock.Mock(isatty=mock.Mock(side_effect=e)) for e in (ValueError(), OSError())]
        bad_in: list[Any] = [mock.Mock(isatty=lambda: False), None, object(), *errs]
        tty_in = mock.Mock(isatty=lambda: True)
        cases: list[tuple[Any, bool, Any, str]] = [
            *((s, False, None, no_tty) for s in bad_in),
            (tty_in, True, EOFError(), req),
            (tty_in, True, OSError("EIO"), req),
            (tty_in, True, UnicodeDecodeError("utf-8", b"\xff", 0, 1, "bad"), req),
            (tty_in, True, ValueError("closed"), req),
            (tty_in, True, ["  "], "IAP_CLIENT_ID cannot be empty"),
        ]
        for st, tty, entered, err in cases:
            rx = self.assertRaisesRegex(RuntimeError, err)
            with self.subTest(tty=tty, entered=entered), self._adc(), self._patch_grpc_stack():
                with self._stdio(st, inp=entered) as prompt, self._warn() as logs, rx as ctx:
                    self._ch(self._EP, _NO_CLI_CREDS)
                self.assertEqual((prompt.called, len(logs.output)), (tty, 1))
                self.assertIn("IAP_CLIENT_ID not set", logs.output[0])
                if isinstance(entered, Exception):
                    self.assertIs(ctx.exception.__cause__, entered)
        events, answers = [], iter(["aud-2", self._SA])

        def read_prompt(_: str) -> str:
            events.append("in")
            return next(answers)

        out = mock.Mock(flush=lambda: events.append("out"))
        err_s = mock.Mock(flush=lambda: events.append("err"))
        with self._adc(), self._patch_grpc_stack() as m:
            with self._stdio(tty_in, out, err_s, read_prompt), self._warn() as logs:
                self._ch(self._EP, _NO_CLI_CREDS)
            self._assert_wired_iam_auth(m, self._SA, "aud-2")
        self.assertEqual((events, len(logs.output)), (["out", "err", "in"] * 2, 2))

    def test_prompt_handles_degraded_flush_and_missing_stdio_against_real_input(self) -> None:
        wo = types.SimpleNamespace(write=lambda s: len(s))
        ok_cases: tuple[tuple[str, Any, Any], ...] = (
            ("oserror", self._FakeIO(flush_err=BrokenPipeError()), io.StringIO()),
            ("valueerror", io.StringIO(), self._FakeIO(flush_err=ValueError("closed"))),
            ("attrerror", wo, wo),
        )
        for label, s_out, s_err in ok_cases:
            tty = self._FakeIO(f"aud-3\n{self._SA}\n")
            with self.subTest(ok=label), self._adc(), self._patch_grpc_stack() as m:
                with self._stdio(tty, s_out, s_err), self._warn() as logs:
                    self._ch(self._EP, _NO_CLI_CREDS)
                self.assertEqual(len(logs.output), 2)
                self._assert_wired_iam_auth(m, self._SA, "aud-3")
        closed_out = io.StringIO()
        closed_out.close()
        bad: tuple[tuple[str, Any, Any, type[Exception]], ...] = (
            ("stdout_none", None, io.StringIO(), RuntimeError),
            ("stderr_none", io.StringIO(), None, RuntimeError),
            ("stdout_nowrite", object(), io.StringIO(), AttributeError),
            ("stdout_closed", closed_out, io.StringIO(), ValueError),
        )
        for label, s_out, s_err, cause_type in bad:
            rx = self.assertRaisesRegex(RuntimeError, "set the IAP_CLIENT_ID")
            tty = self._FakeIO("a\n")
            with self.subTest(fail=label), self._adc():
                with self._stdio(tty, s_out, s_err), self._warn() as logs, rx as ctx:
                    self._ch(self._EP, _NO_CLI_CREDS)
                self.assertIsInstance(ctx.exception.__cause__, cause_type)
                self.assertIn("IAP_CLIENT_ID not set", logs.output[0])

    def test_without_token_never_prompts_for_xmc_client_sa_off_tty_or_on_fallback(self) -> None:
        env = {**_NO_CLI_CREDS, "IAP_CLIENT_ID": "aud-1", "XMC_CLIENT_SA": "  "}  # whitespace=unset
        for tty, extra in ((False, {}), (True, {"XMC_INSECURE_GRPC": "1"})):
            err_rx = self.assertRaisesRegex(RuntimeError, "XMC_CLIENT_SA is required")
            rx: Any = contextlib.nullcontext() if extra else err_rx
            st = mock.Mock(isatty=lambda t=tty: t)
            with self.subTest(tty=tty, extra=extra), self._adc(), self._patch_grpc_stack() as m:
                with self._stdio(st, inp=None) as prompt, self._warn() as logs, rx:
                    ch = self._ch(self._EP, {**env, **extra})
                self.assertEqual((prompt.call_count, m["insec_ch"].called), (0, bool(extra)))
                self.assertIn("XMC_CLIENT_SA not set", logs.output[0])
                if extra:
                    self.assertIn("falling back", logs.output[-1])
                    want = (m["insec_intercepted"], [(self._EM, self._ADC_EMAIL)])
                    self.assertEqual((ch, self._insecure_auth(m)), want)

    def test_invalid_iap_settings_raise_value_error_without_insecure_fallback(self) -> None:
        env = {**_NO_CLI_CREDS, "IAP_CLIENT_ID": "aud-1", "XMC_CLIENT_SA": f"{self._SA}:x#"}
        with self._adc(), self._patch_grpc_stack() as m:
            with self.assertRaisesRegex(ValueError, "Invalid service account email"):
                self._ch(self._EP, {**env, "XMANAGER_INSECURE_GRPC": "true"})
        m["insec_ch"].assert_not_called()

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

    def _interceptor_metadata(self, interceptor: Any) -> list[tuple[str, str]]:
        cont = mock.MagicMock()
        interceptor.intercept_unary_unary(cont, _ClientCallDetails("/svc/M", None, None), "req")
        return cont.call_args.args[0].metadata

    def _insecure_auth(self, m: dict[str, mock.MagicMock]) -> list[tuple[str, str]]:
        interceptor = m["intercept"].call_args.args[1]
        self.assertIsInstance(interceptor, grpc_auth.BearerAuthInterceptor)
        return self._interceptor_metadata(interceptor)

    def test_http_endpoint_sends_explicit_token_over_plaintext_only(self) -> None:
        env = {**_NO_CLI_CREDS, "XMC_AUTH_TOKEN": "tok-1", "XMC_USER_EMAIL": "u@example.com"}
        with self._patch_grpc_stack() as m:
            channel = self._ch("HTTP://grpc.example.com:8080", env)
        m["insec_ch"].assert_called_once_with("grpc.example.com:8080")
        want = (
            m["insec_intercepted"],
            0,
            [(self._AU, "Bearer tok-1"), (self._EM, "u@example.com")],
        )
        self.assertEqual((channel, m["sec_ch"].call_count, self._insecure_auth(m)), want)

    def test_plaintext_channels_never_send_iap_impersonation_tokens(self) -> None:
        env = {**_NO_CLI_CREDS, "IAP_CLIENT_ID": "aud-1", "XMC_CLIENT_SA": self._SA}
        env["XMC_USER_EMAIL"] = "u@x.com"
        no_adc = self._adc(AssertionError("no ADC"))
        no_iam = mock.patch.object(auth_requests, "AuthorizedSession", side_effect=AssertionError())
        with no_adc, no_iam, self._patch_grpc_stack() as m:
            self._ch(f"http://{self._EP}", env)
            self.assertEqual(self._insecure_auth(m), [(self._EM, "u@x.com")])
        to = [grpc.FutureTimeoutError(), None]
        with no_adc, no_iam, self._patch_grpc_stack(to) as m, self._warn() as logs:
            self._ch(self._EP, {**env, "XMC_INSECURE_GRPC": "1"})
            self.assertEqual(self._insecure_auth(m), [(self._EM, "u@x.com")])
        self.assertEqual((len(logs.output), "falling back" in logs.output[0]), (1, True))
        self._assert_wired_iam_auth(m, self._SA, "aud-1", email="u@x.com")

    def test_http_endpoint_email_comes_from_env_jwt_adc_or_nothing(self) -> None:
        jwt, au, em = _make_jwt({"email": "jwt@x.com"}), self._AU, self._EM
        b = (au, f"Bearer {jwt}")
        cases: tuple[tuple[dict[str, str], list[tuple[str, str]]], ...] = (
            ({"XMC_AUTH_TOKEN": jwt, "XMC_USER_EMAIL": "e@x.com"}, [b, (em, "e@x.com")]),
            ({"XMC_AUTH_TOKEN": jwt}, [b, (em, "jwt@x.com")]),
            ({}, [(em, self._ADC_EMAIL)]),
        )
        for extra, expected in cases:
            with self.subTest(expected=expected[-1]), self._adc(), self._patch_grpc_stack() as m:
                self._ch(f"http://{self._EP}", {**_NO_CLI_CREDS, **extra})
                self.assertEqual(self._insecure_auth(m), expected)
        with self._adc(OSError("no adc")), self._patch_grpc_stack() as m, self._warn() as logs:
            self._ch(f"http://{self._EP}", _NO_CLI_CREDS)
        self.assertEqual(self._insecure_auth(m), [])
        self.assertIn("No audit email for the insecure channel (RuntimeError)", logs.output[-1])

    def test_plaintext_targets_reject_userinfo_query_and_fragment_without_echoing(self) -> None:
        msg, ep = "userinfo, a query, or a fragment", self._EP
        for raw in (f"u:SECRET@{ep}", f"{ep}?k=SECRET", f"{ep}#SECRET"):
            with self.subTest(target=raw), self._patch_grpc_stack() as m:
                with self.assertRaisesRegex(ValueError, msg) as ctx:
                    self._ch(f"http://{raw}", {"XMC_AUTH_TOKEN": "tok"})
                has_sec = "SECRET" in str(ctx.exception)
                self.assertEqual((has_sec, m["insec_ch"].call_count), (False, 0))
        with self._patch_grpc_stack(grpc.FutureTimeoutError()) as m, self._warn() as logs:
            with self.assertRaisesRegex(ValueError, msg) as ctx:
                self._ch(f"u:SECRET@{ep}", self._FB_ENV)
        sec = "SECRET" in (str(ctx.exception) + "\n".join(logs.output))
        red = "<redacted-target>" in logs.output[-1]
        self.assertEqual((sec, red, m["insec_ch"].call_count), (False, True, 0))

    def test_http_endpoint_rejects_invalid_explicit_token(self) -> None:
        with self.assertRaisesRegex(ValueError, "XMC_AUTH_TOKEN"):
            self._ch(f"http://{self._EP}", {"XMC_AUTH_TOKEN": "bad\r\ntok"})

    @contextlib.contextmanager
    def _cached_env(self, p: str = "PROD", loc: str = "LOCAL", em: str | None = "u@x.com") -> Any:
        entries = {"https://prod.example.com": p, "http://localhost:8080": loc}
        with _temp_creds_file(entries) as path:
            env = {"XMC_CREDENTIALS_FILE": str(path), "XMC_API_URL": "https://prod.example.com"}
            yield {**env, "XMC_USER_EMAIL": em} if em is not None else env

    def test_http_endpoint_sends_only_its_own_loopback_cached_token(self) -> None:
        for ep, auth in (
            ("http://localhost:8080", [(self._AU, "Bearer LOCAL")]),
            ("http://localhost:9090", []),
            ("http://grpc.prod.example.com", []),
        ):
            with self.subTest(endpoint=ep), self._cached_env() as env:
                with self._patch_grpc_stack() as m, self.assertNoLogs(grpc_auth._LOGGER, "WARNING"):
                    self._ch(ep, env)
                self.assertEqual(self._insecure_auth(m), [*auth, (self._EM, "u@x.com")])
        ejwt = _make_jwt({"email": "explicit@x.com"})
        with self.subTest("explicit token wins"), self._cached_env(em=None) as env:
            with self._patch_grpc_stack() as m, self.assertNoLogs(grpc_auth._LOGGER, "WARNING"):
                self._ch("http://localhost:8080", {**env, "XMC_AUTH_TOKEN": ejwt})
            want = [(self._AU, f"Bearer {ejwt}"), (self._EM, "explicit@x.com")]
            self.assertEqual(self._insecure_auth(m), want)

    def test_insecure_fallback_never_sends_the_ambient_https_token_in_plaintext(self) -> None:
        to = [grpc.FutureTimeoutError("secret-detail"), None]
        for flag, target in (
            ("XMANAGER_INSECURE_GRPC", "localhost:50051"),
            ("XMC_INSECURE_GRPC", "dns://8.8.8.8/localhost:50051"),
        ):
            with self.subTest(flag=flag), self._cached_env() as env:
                with self._patch_grpc_stack(to) as m, self._warn() as logs:
                    self._ch(target, {**env, flag: " Yes "})
                self.assertEqual(self._plugin_auth(m), [(self._AU, "Bearer PROD")])
                m["insec_ch"].assert_called_once_with(target)
                self.assertEqual(self._insecure_auth(m), [(self._EM, "u@x.com")])
                self.assertEqual(self._closes(m), (1, 0))
                msg = logs.output[-1]
                self.assertTrue("localhost:50051" in msg and "FutureTimeoutError" in msg)
                self.assertNotIn("secret-detail", msg)

    def test_insecure_fallback_pairs_each_token_with_its_own_email(self) -> None:
        pj, lj = _make_jwt({"email": "prod@x.com"}), _make_jwt({"email": "local@x.com"})
        to = [grpc.FutureTimeoutError(), None]
        for target, want in (
            ("localhost:8080", [(self._AU, f"Bearer {lj}"), (self._EM, "local@x.com")]),
            ("localhost:50051", [(self._EM, self._ADC_EMAIL)]),
        ):
            with self.subTest(target=target), self._cached_env(pj, lj, None) as env:
                with self._adc(), self._patch_grpc_stack(to) as m, self._warn() as logs:
                    self._ch(target, {**env, "XMC_INSECURE_GRPC": "1"})
                self.assertEqual((len(logs.output), "falling back" in logs.output[0]), (1, True))
                self.assertEqual(self._plugin_auth(m), [(self._AU, f"Bearer {pj}")])
                tls = self._interceptor_metadata(m["intercept"].call_args_list[0].args[1])
                self.assertEqual((tls, self._insecure_auth(m)), ([(self._EM, "prod@x.com")], want))

    def test_insecure_fallback_requires_a_truthy_flag_and_no_explicit_https(self) -> None:
        cases = [(self._EP, v) for v in ("0", "false", "", "no")]
        cases += [("https://localhost:50051", "1"), ("  https://localhost:50051  ", "1")]
        cases.append((f"HTTPS://{self._EP}", "true"))
        to = grpc.FutureTimeoutError()
        for ep, val in cases:
            with self.subTest(ep=ep, val=val), self._patch_grpc_stack(to) as m:
                with self.assertRaisesRegex(RuntimeError, "secure gRPC connection"):
                    self._ch(ep, {**self._BASE_ENV, "XMC_INSECURE_GRPC": val})
                m["insec_ch"].assert_not_called()
        err_rx = self.assertRaisesRegex(RuntimeError, "Failed to get current user email")
        env = {**_NO_CLI_CREDS, "XMC_INSECURE_GRPC": "1"}
        with self._adc(OSError("no adc")), self._patch_grpc_stack() as m, err_rx:
            self._ch("https://localhost:50051", env)
        m["insec_ch"].assert_not_called()

    def test_non_timeout_connect_failure_wraps_or_falls_back(self) -> None:
        err, rx = OSError("tls"), f"secure gRPC connection to {self._EP}"
        with self._patch_grpc_stack() as m:
            m["sec_ch"].side_effect = err
            with self.assertRaisesRegex(RuntimeError, rx) as ctx:
                self._ch(self._EP, self._BASE_ENV)
            self.assertEqual((ctx.exception.__cause__, m["insec_ch"].call_count), (err, 0))
        with self._patch_grpc_stack() as m, self._warn() as logs:
            m["sec_ch"].side_effect = err
            ch = self._ch(self._EP, self._FB_ENV)
        got = (ch, len(logs.output), "(OSError); falling back" in logs.output[0])
        self.assertEqual(got, (m["insec_intercepted"], 1, True))

    def test_insecure_fallback_on_missing_adc_sends_no_email(self) -> None:
        env, err = {**_NO_CLI_CREDS, "XMANAGER_INSECURE_GRPC": "1"}, OSError("no adc")
        with self._adc(err) as adc, self._patch_grpc_stack() as m, self._warn() as logs:
            self._ch(self._EP, env)
        got = (m["sec_ch"].call_count, self._insecure_auth(m), adc.call_count)
        self.assertEqual(got, (0, [], 2))
        self.assertIn("(OSError); falling back", logs.output[0])
        self.assertIn("No audit email for the insecure channel", logs.output[-1])

    def test_insecure_fallback_on_missing_iap_never_prompts_and_sends_adc_email(self) -> None:
        st, env = mock.Mock(isatty=lambda: True), {**_NO_CLI_CREDS, "XMC_INSECURE_GRPC": "true"}
        with self._adc() as adc, self._stdio(st, inp=None) as prompt:
            with self._patch_grpc_stack() as m, self._warn() as logs:
                self._ch(self._EP, env)
        got = (prompt.call_count, adc.call_count, m["sec_ch"].call_count, self._insecure_auth(m))
        self.assertEqual(got, (0, 1, 0, [(self._EM, self._ADC_EMAIL)]))
        self.assertIn("IAP_CLIENT_ID not set", logs.output[0])
        self.assertIn("falling back", logs.output[-1])

    def test_channel_closes_on_keyboard_interrupt_without_insecure_fallback(self) -> None:
        with self._patch_grpc_stack() as m:
            m["intercept"].side_effect = KeyboardInterrupt()
            with self.assertRaises(KeyboardInterrupt):
                self._ch("http://localhost:1", self._BASE_ENV)
        m["insec_raw"].close.assert_called_once()
        with self._patch_grpc_stack() as m:
            m["intercept"].side_effect = KeyboardInterrupt()
            with self.assertRaises(KeyboardInterrupt):
                self._ch(self._EP, self._FB_ENV)
        m["raw_ch"].close.assert_called_once()
        m["insec_ch"].assert_not_called()
        with self._patch_grpc_stack(KeyboardInterrupt()) as m:
            with self.assertRaises(KeyboardInterrupt):
                self._ch(self._EP, self._FB_ENV)
        m["intercepted"].close.assert_called_once()
        m["insec_ch"].assert_not_called()

    def test_http_endpoint_timeout_closes_channel_and_propagates(self) -> None:
        to, env = grpc.FutureTimeoutError(), {**_NO_CLI_CREDS, "XMC_USER_EMAIL": "u@x.com"}
        with self._patch_grpc_stack(to) as m, self.assertRaises(grpc.FutureTimeoutError):
            self._ch("http://localhost:1", env)
        m["insec_intercepted"].close.assert_called_once()

    def test_insecure_fallback_timeout_closes_both_channels_and_propagates(self) -> None:
        to = [grpc.FutureTimeoutError()] * 2
        with self._patch_grpc_stack(to) as m, self._warn() as logs:
            with self.assertRaises(grpc.FutureTimeoutError):
                self._ch(self._EP, self._FB_ENV)
        self.assertEqual((len(logs.output), "FutureTimeoutError" in logs.output[0]), (1, True))
        self.assertEqual(self._closes(m), (1, 1))
        m["insec_ch"].assert_called_once_with(self._EP)

    def test_insecure_fallback_reuses_the_tls_email_for_the_same_explicit_token(self) -> None:
        env = {**_NO_CLI_CREDS, "XMC_AUTH_TOKEN": "opaque-tok", "XMC_INSECURE_GRPC": "1"}
        to = [grpc.FutureTimeoutError(), None]
        with self._adc() as adc, self._patch_grpc_stack(to) as m, self._warn() as logs:
            self._ch(self._EP, env)
        self.assertIn("falling back", logs.output[-1])
        want = (1, [(self._AU, "Bearer opaque-tok"), (self._EM, self._ADC_EMAIL)])
        self.assertEqual((adc.call_count, self._insecure_auth(m)), want)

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

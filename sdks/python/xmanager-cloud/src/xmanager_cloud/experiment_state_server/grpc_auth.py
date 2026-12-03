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

"""Authentication, identity resolution, and secure TLS gRPC channel setup for XMC."""

from __future__ import annotations

import contextlib
import datetime
import json
import logging
import math
import os
import re
from collections.abc import Callable, Mapping
from typing import Any

import google.auth
import grpc
from google.auth import jwt as google_jwt
from google.auth.transport import requests as auth_requests
from google.oauth2 import id_token
from xm_cloud.cli import credentials as cli_credentials

_LOGGER = logging.getLogger(__name__)

_CHANNEL_READY_TIMEOUT_SEC = 5.0
_HTTP_TIMEOUT_SEC = 10.0
_MAX_HTTP_RESPONSE_BYTES = 64 * 1024
_CLI_TOKEN_EXPIRY_BUFFER_SEC = 60.0
_URI_SCHEME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*$")
_USERINFO_SCOPES = (
    "openid",
    "https://www.googleapis.com/auth/userinfo.email",
)
_USERINFO_URL = "https://openidconnect.googleapis.com/v1/userinfo"


def _is_valid_header_value(value: str) -> bool:
    """Returns True if `value` is non-empty printable ASCII without control chars."""
    return bool(value) and value.isascii() and all(32 <= ord(ch) < 127 for ch in value)


def _is_valid_token(value: str) -> bool:
    """Returns True if `value` is a non-empty printable ASCII token without whitespace."""
    return bool(value) and value.isascii() and all(33 <= ord(ch) < 127 for ch in value)


def _parse_grpc_endpoint(endpoint: str) -> tuple[bool, str]:
    """Splits an optional `http://` or `https://` scheme from a gRPC endpoint."""
    stripped = endpoint.strip()
    lower = stripped.lower()
    if lower.startswith("http://"):
        return True, stripped[7:]
    if lower.startswith("https://"):
        return False, stripped[8:]
    return False, stripped


def _sanitize_target_for_log(target: str) -> str:
    """Strips control chars and redacts targets containing userinfo, query, or fragment."""
    cleaned = "".join(ch for ch in target if 32 <= ord(ch) < 127)
    if any(ch in cleaned for ch in ("@", "?", "#")):
        return "<redacted-target>"
    scheme, sep, rest = cleaned.partition("://")
    if sep and (not _URI_SCHEME_RE.fullmatch(scheme) or "://" in rest):
        return "<redacted-target>"
    return cleaned


def _read_bounded_json(response: Any) -> dict[str, Any]:
    """Reads a UTF-8 JSON object from `response` enforcing `_MAX_HTTP_RESPONSE_BYTES`."""
    buf = bytearray()
    for chunk in response.iter_content(chunk_size=8192):
        if not chunk:
            continue
        buf.extend(chunk)
        if len(buf) > _MAX_HTTP_RESPONSE_BYTES:
            raise RuntimeError("HTTP response body exceeded maximum allowed size.")
    payload = json.loads(buf.decode("utf-8"))
    if not isinstance(payload, dict):
        raise RuntimeError("Expected a JSON object in HTTP response.")
    return payload


def get_xmanager_endpoint(env: Mapping[str, str] | None = None) -> str:
    """Returns `XMANAGER_ENDPOINT` from `env` (or `os.environ`); raises `RuntimeError` if unset or blank."""
    source = os.environ if env is None else env
    if endpoint := source.get("XMANAGER_ENDPOINT", "").strip():
        return endpoint
    raise RuntimeError(
        "XMANAGER_ENDPOINT is not set. Set XMANAGER_ENDPOINT to your "
        "Experiment State Server gRPC target."
    )


def resolve_xmc_origin(endpoint: str, env: Mapping[str, str] | None = None) -> str | None:
    """Resolves the normalized XMC deployment origin URL for `endpoint`.

    Delegates normalization to `xm_cloud.cli.credentials.resolve_server` so
    cache keys match `xmc login` and `xdash.auth`.

    Args:
        endpoint: gRPC endpoint target string.
        env: Environment mapping for fallback variables (defaults to `os.environ`).

    Returns:
        Normalized `scheme://host[:port]` origin string, or None if unavailable
        or invalid.
    """
    stripped = endpoint.strip()
    if not stripped:
        return None
    lookup_env = dict(os.environ if env is None else env)
    lookup_env["XMANAGER_ENDPOINT"] = stripped
    try:
        return cli_credentials.resolve_server(lookup_env)
    except cli_credentials.AuthError:
        return None


def _extract_valid_token(entry: Mapping[str, Any], origin: str) -> str | None:
    """Extracts a non-expired access token from a cached deployment entry."""
    token = entry.get("access_token")
    expires_at = entry.get("expires_at")
    if not isinstance(token, str) or not _is_valid_token(token.strip()):
        return None
    if isinstance(expires_at, bool) or not isinstance(expires_at, (int, float)):
        return None
    try:
        expires_float = float(expires_at)
    except OverflowError:
        return None
    if not math.isfinite(expires_float):
        return None
    now_epoch = datetime.datetime.now(datetime.UTC).timestamp()
    if expires_float <= now_epoch + _CLI_TOKEN_EXPIRY_BUFFER_SEC:
        _LOGGER.warning("Ignoring expired XMC CLI token for %s. Run `xmc login`.", origin)
        return None
    return token.strip()


def load_cached_cli_token(
    endpoint: str | None = None,
    env: Mapping[str, str] | None = None,
) -> str | None:
    """Returns a valid cached CLI bearer token for `endpoint`, if available.

    Args:
        endpoint: Optional gRPC endpoint override.
        env: Environment mapping to inspect (defaults to `os.environ`).

    Returns:
        Cached bearer token string if present and unexpired, else None.
    """
    source = os.environ if env is None else env
    target_endpoint = source.get("XMANAGER_ENDPOINT", "").strip() if endpoint is None else endpoint
    origin = resolve_xmc_origin(target_endpoint, source)
    if not origin:
        return None
    try:
        cred_path = cli_credentials.credentials_path(source)
        deployments = cli_credentials.load_credentials(cred_path)
    except cli_credentials.AuthError as exc:
        _LOGGER.warning("Ignoring XMC CLI credentials: %s", exc)
        return None

    entry = deployments.get(origin)
    if not isinstance(entry, dict):
        return None
    return _extract_valid_token(entry, origin)


def extract_email_from_jwt(token: str) -> str | None:
    """Extracts a user identity claim from an unverified JWT.

    Args:
        token: Raw JWT string.

    Returns:
        First non-empty printable ASCII string value among `email`,
        `preferred_username`, or `sub`, or None if the token cannot be decoded.
    """
    try:
        payload = google_jwt.decode(token, verify=False)
    except (ValueError, KeyError, TypeError, RecursionError):
        return None
    if not isinstance(payload, dict):
        return None
    for claim in ("email", "preferred_username", "sub"):
        val = payload.get(claim)
        if isinstance(val, str) and _is_valid_header_value(val.strip()):
            return val.strip()
    return None


def _email_from_env_or_cli(
    env: Mapping[str, str],
    endpoint: str | None = None,
) -> str | None:
    """Resolves user email from environment variables or cached CLI JWT."""
    if raw_email := env.get("XMC_USER_EMAIL", "").strip():
        if _is_valid_header_value(raw_email):
            return raw_email
        _LOGGER.warning("Ignoring XMC_USER_EMAIL containing invalid header characters.")
    if auth_token := env.get("XMC_AUTH_TOKEN", "").strip():
        if extracted := extract_email_from_jwt(auth_token):
            return extracted
        _LOGGER.warning("XMC_AUTH_TOKEN is set but no identity claim could be extracted from it.")
        return None
    if cached_token := load_cached_cli_token(endpoint=endpoint, env=env):
        return extract_email_from_jwt(cached_token)
    return None


def _fetch_userinfo_email(creds: Any) -> str:
    """Fetches the authenticated user's email from Google's OIDC userinfo API."""
    with auth_requests.AuthorizedSession(creds) as authed_session:
        response = authed_session.get(
            _USERINFO_URL,
            timeout=_HTTP_TIMEOUT_SEC,
            allow_redirects=False,
            stream=True,
        )
        with contextlib.closing(response):
            if response.status_code != 200:
                raise RuntimeError(f"Failed to retrieve userinfo: HTTP {response.status_code}")
            userinfo_email = _read_bounded_json(response).get("email")
    if not isinstance(userinfo_email, str) or not _is_valid_header_value(userinfo_email.strip()):
        raise RuntimeError("Email not found in userinfo response.")
    _LOGGER.info("Using userinfo endpoint email.")
    return userinfo_email.strip()


def get_current_user_email(
    env: Mapping[str, str] | None = None,
    endpoint: str | None = None,
) -> str:
    """Retrieves the email of the current authenticated user.

    Checks `XMC_USER_EMAIL`, `XMC_AUTH_TOKEN`, cached `xmc login` credentials,
    Application Default Credentials service account email, ADC ID token claims,
    and finally the OpenID Connect userinfo endpoint.

    Args:
        env: Optional environment mapping (defaults to `os.environ`).
        endpoint: Optional gRPC endpoint override used for cached CLI token lookup.

    Returns:
        The email address or subject identifier of the current user.

    Raises:
        RuntimeError: If the user email cannot be retrieved.
    """
    source = os.environ if env is None else env
    if email := _email_from_env_or_cli(source, endpoint=endpoint):
        return email

    try:
        creds, _ = google.auth.default(scopes=list(_USERINFO_SCOPES))
        request = auth_requests.Request()
        if not creds.valid:
            creds.refresh(request)
        sa_email = getattr(creds, "service_account_email", None)
        if isinstance(sa_email, str) and _is_valid_header_value(sa_email.strip()):
            _LOGGER.info("Using service account email.")
            return sa_email.strip()
        if raw_id_token := getattr(creds, "id_token", None):
            try:
                claims = id_token.verify_oauth2_token(raw_id_token, request)
            except ValueError as exc:
                _LOGGER.debug(
                    "ADC id_token verification failed (%s); falling back to userinfo.",
                    type(exc).__name__,
                )
            else:
                claim_email = claims.get("email")
                if isinstance(claim_email, str) and _is_valid_header_value(claim_email.strip()):
                    _LOGGER.info("Using ID token email.")
                    return claim_email.strip()
        return _fetch_userinfo_email(creds)
    except Exception as exc:
        raise RuntimeError("Failed to get current user email") from exc


# grpcio ships no type stubs in the repository mypy environment.
class AuthMetadataPlugin(grpc.AuthMetadataPlugin):  # type: ignore[misc]
    """gRPC AuthMetadataPlugin attaching fresh bearer tokens to RPC calls."""

    def __init__(self, token_provider: Callable[[], str]) -> None:
        """Initializes the plugin with zero-arg `token_provider`."""
        super().__init__()
        self._token_provider = token_provider

    def __call__(
        self,
        context: grpc.AuthMetadataContext,
        callback: grpc.AuthMetadataPluginCallback,
    ) -> None:
        """Calls `callback` with `[('authorization', 'Bearer <token>')]` or any error."""
        del context
        try:
            token = self._token_provider()
            cleaned = token.strip() if isinstance(token, str) else ""
            if not _is_valid_token(cleaned):
                raise ValueError("Bearer token is empty or contains invalid header characters.")
        except Exception as exc:
            callback(None, exc)
        else:
            callback([("authorization", f"Bearer {cleaned}")], None)


class AuditMetadataInterceptor(grpc.UnaryUnaryClientInterceptor):  # type: ignore[misc]
    """gRPC client interceptor attaching `x-goog-user-email` audit metadata."""

    def __init__(self, user_email: str) -> None:
        """Initializes with optional `user_email`; raises `ValueError` on invalid header chars."""
        cleaned = user_email.strip()
        if cleaned and not _is_valid_header_value(cleaned):
            raise ValueError("user_email contains invalid header characters.")
        self._user_email = cleaned

    def intercept_unary_unary(
        self,
        continuation: Callable[[Any, Any], Any],
        client_call_details: Any,
        request: Any,
    ) -> Any:
        """Appends `x-goog-user-email` (when non-empty) and returns `continuation(...)`."""
        metadata = list(client_call_details.metadata or [])
        if self._user_email:
            metadata.append(("x-goog-user-email", self._user_email))
        return continuation(client_call_details._replace(metadata=metadata), request)


def _build_secure_channel(
    endpoint: str,
    token_provider: Callable[[], str],
    user_email: str,
) -> grpc.Channel:
    """Builds a TLS gRPC channel with bearer auth and audit interceptors."""
    interceptor = AuditMetadataInterceptor(user_email)
    channel_creds = grpc.ssl_channel_credentials()
    call_creds = grpc.metadata_call_credentials(AuthMetadataPlugin(token_provider))
    composite_creds = grpc.composite_channel_credentials(channel_creds, call_creds)
    channel = grpc.secure_channel(endpoint, composite_creds)
    try:
        return grpc.intercept_channel(channel, interceptor)
    except BaseException:
        channel.close()
        raise


def _connect_channel(channel: grpc.Channel) -> grpc.Channel:
    """Waits for `channel` to become ready, closing it on failure or interrupt."""
    try:
        grpc.channel_ready_future(channel).result(_CHANNEL_READY_TIMEOUT_SEC)
    except BaseException:
        channel.close()
        raise
    return channel


def _resolve_channel_identity(endpoint: str, source: Mapping[str, str]) -> tuple[str, str]:
    """Resolves bearer token (explicit or cached CLI) and audit email."""
    explicit_token = source.get("XMC_AUTH_TOKEN", "").strip()
    if explicit_token and not _is_valid_token(explicit_token):
        raise ValueError("XMC_AUTH_TOKEN contains invalid header characters.")
    auth_token = explicit_token or load_cached_cli_token(endpoint, source)
    if not auth_token:
        raise RuntimeError(
            "No authentication token available; set XMC_AUTH_TOKEN or run `xmc login`."
        )
    raw_email = source.get("XMC_USER_EMAIL", "").strip()
    if raw_email and not _is_valid_header_value(raw_email):
        _LOGGER.warning("Ignoring XMC_USER_EMAIL containing invalid header characters.")
        raw_email = ""
    resolved_email = raw_email or (extract_email_from_jwt(auth_token) or "")
    if resolved_email:
        return auth_token, resolved_email
    return auth_token, get_current_user_email(source, endpoint=endpoint)


def create_grpc_channel(
    endpoint: str,
    env: Mapping[str, str] | None = None,
) -> grpc.Channel:
    """Creates and verifies a ready TLS gRPC channel to the Experiment State Server.

    Args:
        endpoint: Target endpoint (optionally prefixed with `https://`).
        env: Optional environment mapping (defaults to `os.environ`).

    Returns:
        A ready, intercepted `grpc.Channel`.

    Raises:
        RuntimeError: If no authentication token or user email can be resolved,
            or the secure TLS connection fails to become ready.
        ValueError: If `endpoint` is empty, uses an unsupported `http://`
            scheme, contains invalid target characters, or `XMC_AUTH_TOKEN`
            contains invalid header characters.
    """
    source = os.environ if env is None else env
    use_http, target = _parse_grpc_endpoint(endpoint)
    if not target:
        raise ValueError("gRPC endpoint target cannot be empty.")
    if use_http:
        raise ValueError("Insecure http:// gRPC endpoints are not supported yet.")
    if not _is_valid_token(target):
        raise ValueError("gRPC endpoint target contains invalid characters.")
    auth_token, user_email = _resolve_channel_identity(endpoint, source)
    try:
        return _connect_channel(_build_secure_channel(target, lambda: auth_token, user_email))
    except Exception as exc:
        safe_target = _sanitize_target_for_log(target)
        raise RuntimeError(f"Failed to establish secure gRPC connection to {safe_target}") from exc

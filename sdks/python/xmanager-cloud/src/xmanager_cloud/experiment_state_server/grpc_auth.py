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
from google.auth import exceptions as google_auth_exceptions, jwt as google_jwt
from google.auth.transport import requests as auth_requests
from google.oauth2 import id_token
from xm_cloud.cli import credentials as cli_credentials

_LOGGER = logging.getLogger(__name__)

_CHANNEL_READY_TIMEOUT_SEC = 5.0
_HTTP_TIMEOUT_SEC = 10.0
_MAX_HTTP_RESPONSE_BYTES = 64 * 1024
# Same validity window as `xm_cloud.cli.login_command._live_expiry`, so a token
# `xmc login --status` reports as live is the token this client sends.
_CLI_TOKEN_EXPIRY_SKEW_SEC = 30.0
_CLI_TOKEN_MAX_LIFETIME_SEC = 365 * 24 * 60 * 60
# Upper bound on an identity sent as `x-goog-user-email` metadata.
_MAX_IDENTITY_LEN = 1024
_DEPLOYMENT_ENV_VARS = ("XMANAGER_ENDPOINT", "XMC_API_URL", "XMANAGER_UI_URL", "XMC_DOMAIN")
_URI_SCHEME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*$")
_USERINFO_SCOPES = (
    "openid",
    "https://www.googleapis.com/auth/userinfo.email",
)
_USERINFO_URL = "https://openidconnect.googleapis.com/v1/userinfo"
_JWT_ERRORS = (ValueError, KeyError, TypeError, RecursionError)


def _is_valid_header_value(value: str) -> bool:
    """Returns True if `value` is non-empty printable ASCII without control chars."""
    return bool(value) and value.isascii() and all(32 <= ord(ch) < 127 for ch in value)


def _is_valid_token(value: str) -> bool:
    """Returns True if `value` is a non-empty printable ASCII token without whitespace."""
    return bool(value) and value.isascii() and all(33 <= ord(ch) < 127 for ch in value)


def _clean_identity(value: Any) -> str | None:
    """Returns stripped `value` if it is a header-safe identity of bounded length."""
    if not isinstance(value, str):
        return None
    cleaned = value.strip()
    if len(cleaned) > _MAX_IDENTITY_LEN or not _is_valid_header_value(cleaned):
        return None
    return cleaned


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


def _resolve_server(lookup_env: Mapping[str, str]) -> str | None:
    """Returns `cli_credentials.resolve_server(lookup_env)`, or None if it fails.

    Warns when a configured value cannot be mapped, but not when nothing is
    configured (ADC-only callers have no cached token to look up).
    """
    try:
        return cli_credentials.resolve_server(lookup_env)
    except cli_credentials.AuthError as exc:
        if any(lookup_env.get(name, "").strip() for name in _DEPLOYMENT_ENV_VARS):
            # The message may echo the configured endpoint, so log only the type.
            _LOGGER.warning(
                "Cannot map the configured XMC deployment to an `xmc login` token (%s); use a "
                "`grpc.` host or `https://` URL, set XMC_API_URL for a loopback target, or "
                "set XMC_AUTH_TOKEN.",
                type(exc).__name__,
            )
        return None


def resolve_xmc_origin(endpoint: str, env: Mapping[str, str] | None = None) -> str | None:
    """Resolves the normalized XMC deployment origin URL for `endpoint`.

    Delegates normalization to `xm_cloud.cli.credentials.resolve_server` with
    `endpoint` in place of any ambient `XMANAGER_ENDPOINT`, so cache keys match
    `xmc login`. As in `xmc login`, a scheme-less loopback target (`localhost`,
    `127.0.0.1`, `::1`, e.g. a port-forward, also behind `dns:///` or
    `dns://<authority>/`) has no deployment of its own and
    resolves to `XMC_API_URL`, `XMANAGER_UI_URL`, or `XMC_DOMAIN` from `env`;
    an `https://` loopback URL keys its own origin.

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
    return _resolve_server(lookup_env)


def _extract_valid_token(entry: Mapping[str, Any], origin: str) -> str | None:
    """Extracts a live access token from a cached deployment entry.

    Applies the `xmc login` validity window: `expires_at` must be an int or
    float (not a bool) later than now plus `_CLI_TOKEN_EXPIRY_SKEW_SEC` and at
    most `_CLI_TOKEN_MAX_LIFETIME_SEC` from now.
    """
    token = entry.get("access_token")
    expires_at = entry.get("expires_at")
    if not isinstance(token, str) or not _is_valid_token(token.strip()):
        return None
    if isinstance(expires_at, bool) or not isinstance(expires_at, (int, float)):
        return None
    now_epoch = datetime.datetime.now(datetime.UTC).timestamp()
    # NaN, +/-inf, and oversized values such as `1e308` or `10**400` are corrupt.
    if (
        isinstance(expires_at, float) and not math.isfinite(expires_at)
    ) or expires_at > now_epoch + _CLI_TOKEN_MAX_LIFETIME_SEC:
        return None
    if expires_at <= now_epoch + _CLI_TOKEN_EXPIRY_SKEW_SEC:
        _LOGGER.warning("Ignoring expired XMC CLI token for %s. Run `xmc login`.", origin)
        return None
    return token.strip()


def load_cached_cli_token(
    endpoint: str | None = None,
    env: Mapping[str, str] | None = None,
) -> str | None:
    """Returns a valid cached CLI bearer token for `endpoint`, if available.

    Args:
        endpoint: Optional gRPC endpoint override. When None, the deployment is
            resolved from `env` exactly as `xmc login` does.
        env: Environment mapping to inspect (defaults to `os.environ`).

    Returns:
        Cached bearer token string if present and unexpired, else None.
    """
    source = os.environ if env is None else env
    origin = _resolve_server(source) if endpoint is None else resolve_xmc_origin(endpoint, source)
    if not origin:
        return None
    try:
        cred_path = cli_credentials.credentials_path(source)
        deployments = cli_credentials.load_credentials(cred_path)
    except cli_credentials.AuthError as exc:
        # AuthError text can echo XMC_CREDENTIALS_FILE; drop control chars from logs.
        safe_msg = "".join(ch for ch in str(exc) if ch.isprintable())
        _LOGGER.warning("Ignoring XMC CLI credentials: %s", safe_msg)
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
        First header-safe string value (at most `_MAX_IDENTITY_LEN` characters)
        among `email`, `preferred_username`, or `sub`, or None if the token
        cannot be decoded, its payload is not an object, or no claim qualifies.
    """
    try:
        payload = google_jwt.decode(token, verify=False)
    except _JWT_ERRORS:
        return None
    if not isinstance(payload, dict):
        return None
    for claim in ("email", "preferred_username", "sub"):
        if identity := _clean_identity(payload.get(claim)):
            return identity
    return None


def _env_user_email(env: Mapping[str, str]) -> str | None:
    """Returns a valid `XMC_USER_EMAIL`, warning once if it is set but invalid."""
    raw_email = env.get("XMC_USER_EMAIL", "").strip()
    if not raw_email:
        return None
    if cleaned := _clean_identity(raw_email):
        return cleaned
    _LOGGER.warning("Ignoring XMC_USER_EMAIL containing invalid header characters.")
    return None


def _email_from_token(token: str | None) -> str | None:
    """Returns the bearer token's JWT identity; warns once if the token yields none."""
    if not token:
        return None
    if not _is_valid_token(token):
        _LOGGER.warning("Ignoring a bearer token with invalid header characters for the email.")
        return None
    if email := extract_email_from_jwt(token):
        return email
    _LOGGER.warning(
        "No identity claim in the bearer token (XMC_AUTH_TOKEN or cached `xmc login` "
        "token); resolving the audit email from Application Default Credentials."
    )
    return None


def _email_from_env_or_cli(
    env: Mapping[str, str],
    endpoint: str | None = None,
) -> str | None:
    """Resolves user email from `XMC_USER_EMAIL` or the bearer token's JWT claims.

    The bearer token is `XMC_AUTH_TOKEN` if set (even if it is not header-safe,
    in which case it yields no identity), else the cached `xmc login` token for
    `endpoint`, matching the token `create_grpc_channel` sends.
    """
    if env_email := _env_user_email(env):
        return env_email
    token = env.get("XMC_AUTH_TOKEN", "").strip() or load_cached_cli_token(endpoint, env)
    return _email_from_token(token)


def _fetch_userinfo_email(creds: Any, request: Any) -> str:
    """Fetches the authenticated user's email from Google's OIDC userinfo API."""
    with auth_requests.AuthorizedSession(creds, auth_request=request) as authed_session:
        response = authed_session.get(
            _USERINFO_URL,
            timeout=_HTTP_TIMEOUT_SEC,
            allow_redirects=False,
            stream=True,
        )
        with contextlib.closing(response):
            if response.status_code != 200:
                raise RuntimeError(f"Failed to retrieve userinfo: HTTP {response.status_code}")
            userinfo_email = _clean_identity(_read_bounded_json(response).get("email"))
    if not userinfo_email:
        raise RuntimeError("Email not found in userinfo response.")
    _LOGGER.info("Using userinfo endpoint email.")
    return userinfo_email


def _bounded_timeout(timeout: Any) -> float:
    """Returns positive `timeout` capped at `_HTTP_TIMEOUT_SEC`, else `_HTTP_TIMEOUT_SEC`."""
    if isinstance(timeout, bool) or not isinstance(timeout, (int, float)):
        return _HTTP_TIMEOUT_SEC
    if (isinstance(timeout, float) and not math.isfinite(timeout)) or timeout <= 0:
        return _HTTP_TIMEOUT_SEC
    if timeout >= _HTTP_TIMEOUT_SEC:
        return _HTTP_TIMEOUT_SEC
    return float(timeout)


# google-auth may be absent from the mypy environment (making the base `Any`).
class _BoundedTimeoutRequest(auth_requests.Request):  # type: ignore[misc, unused-ignore]
    """google-auth transport with a `_HTTP_TIMEOUT_SEC` per-request timeout and no redirects.

    The timeout bounds each connect and socket read, not the whole request.
    Subclassing keeps the `Request` type and `.session` that google-auth needs
    (e.g. for metadata-server mTLS), unlike a wrapper function.
    """

    def __call__(
        self,
        url: str,
        method: str = "GET",
        body: Any = None,
        headers: Any = None,
        timeout: Any = None,
        **kwargs: Any,
    ) -> Any:
        """Sends the request via `Request.__call__` with a bounded timeout and no redirects."""
        kwargs["allow_redirects"] = False
        return super().__call__(url, method, body, headers, _bounded_timeout(timeout), **kwargs)


def _email_from_id_token(raw_id_token: str, request: Any) -> str | None:
    """Returns the `email` claim of a verified ADC ID token, or None."""
    try:
        claims = id_token.verify_oauth2_token(raw_id_token, request)
    except (*_JWT_ERRORS, google_auth_exceptions.GoogleAuthError) as exc:
        _LOGGER.debug(
            "ADC id_token verification failed (%s); falling back to userinfo.",
            type(exc).__name__,
        )
        return None
    if claim_email := _clean_identity(claims.get("email")):
        _LOGGER.info("Using ID token email.")
    return claim_email


def _email_from_adc() -> str:
    """Resolves the ADC identity: service account, ID token claim, then userinfo.

    Raises:
        RuntimeError: If no email can be resolved from ADC.
    """
    try:
        request = _BoundedTimeoutRequest()
        with contextlib.closing(request.session):
            creds, _ = google.auth.default(scopes=list(_USERINFO_SCOPES), request=request)
            if not creds.valid:
                creds.refresh(request)
            if sa_email := _clean_identity(getattr(creds, "service_account_email", None)):
                _LOGGER.info("Using service account email.")
                return sa_email
            raw_id_token = getattr(creds, "id_token", None)
            if raw_id_token and (claim_email := _email_from_id_token(raw_id_token, request)):
                return claim_email
            return _fetch_userinfo_email(creds, request)
    except Exception as exc:
        raise RuntimeError("Failed to get current user email") from exc


def get_current_user_email(
    env: Mapping[str, str] | None = None,
    endpoint: str | None = None,
) -> str:
    """Retrieves the email of the current authenticated user.

    Uses `XMC_USER_EMAIL`, else the JWT claims of the bearer token (`XMC_AUTH_TOKEN`
    if set, otherwise the cached `xmc login` token; a non-header-safe
    `XMC_AUTH_TOKEN` is ignored with a warning), else the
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
    return _email_from_adc()


# grpcio ships no type stubs in the repository mypy environment.
class AuthMetadataPlugin(grpc.AuthMetadataPlugin):  # type: ignore[misc]
    """gRPC AuthMetadataPlugin attaching the provider's bearer token to every RPC."""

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
        """Initializes the interceptor with an optional audit email.

        Args:
            user_email: Email or subject to attach as `x-goog-user-email`; empty omits it.

        Raises:
            ValueError: If `user_email` is not header-safe or exceeds `_MAX_IDENTITY_LEN`.
        """
        cleaned = user_email.strip()
        if cleaned and not _clean_identity(cleaned):
            raise ValueError("user_email contains invalid header characters or is too long.")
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
    """Resolves bearer token (explicit or cached CLI) and audit email.

    The email comes from `XMC_USER_EMAIL`, then the bearer token's JWT claims,
    then ADC (`_email_from_adc`), so the credentials file is read at most once.
    """
    explicit_token = source.get("XMC_AUTH_TOKEN", "").strip()
    if explicit_token and not _is_valid_token(explicit_token):
        raise ValueError("XMC_AUTH_TOKEN contains invalid header characters.")
    auth_token = explicit_token or load_cached_cli_token(endpoint, source)
    if not auth_token:
        raise RuntimeError(
            "No authentication token available; set XMC_AUTH_TOKEN or run `xmc login`."
        )
    if resolved_email := _env_user_email(source) or _email_from_token(auth_token):
        return auth_token, resolved_email
    return auth_token, _email_from_adc()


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

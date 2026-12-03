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

"""Authentication, identity resolution, and gRPC channel setup for XMC."""

from __future__ import annotations

import contextlib
import datetime
import json
import logging
import math
import os
import re
import sys
import threading
import time
import urllib.parse
from collections.abc import Callable, Mapping
from typing import Any

import google.auth
import grpc
from google.auth import jwt as google_jwt
from google.auth.transport import requests as auth_requests
from google.oauth2 import id_token
from xm_cloud.cli import credentials as cli_credentials

_LOGGER = logging.getLogger(__name__)

_DEFAULT_XMANAGER_ENDPOINT = "dns:///grpc.api.alpha.xmanageriso.dev"
_CHANNEL_READY_TIMEOUT_SEC = 5.0
_HTTP_TIMEOUT_SEC = 10.0
_MAX_HTTP_RESPONSE_BYTES = 64 * 1024
# Google Cloud IAM OIDC tokens have a strict 3600s lifetime; refresh at 3300s
# (55m) to leave a 5-minute buffer against clock skew and in-flight RPCs.
_TOKEN_TTL_SEC = 3300.0
_CLI_TOKEN_EXPIRY_BUFFER_SEC = 60.0
_TRUTHY_VALUES = frozenset({"true", "1", "yes"})
_SERVICE_ACCOUNT_RE = re.compile(r"^[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+$")
_USERINFO_SCOPES = (
    "openid",
    "https://www.googleapis.com/auth/userinfo.email",
)
_USERINFO_URL = "https://openidconnect.googleapis.com/v1/userinfo"
_IAM_ID_TOKEN_URL = (
    "https://iamcredentials.googleapis.com/v1/projects/-/"
    "serviceAccounts/{client_sa}:generateIdToken"
)


def _is_valid_header_value(value: str) -> bool:
    """Returns True if `value` is non-empty printable ASCII without control chars."""
    return bool(value) and value.isascii() and all(32 <= ord(ch) < 127 for ch in value)


def _is_valid_token(value: str) -> bool:
    """Returns True if `value` is a non-empty printable ASCII token without whitespace."""
    return bool(value) and value.isascii() and all(33 <= ord(ch) < 127 for ch in value)


def _validate_service_account_email(client_sa: str) -> str:
    """Validates and normalizes a GCP service account email for URL interpolation."""
    cleaned = client_sa.strip()
    if (
        not cleaned
        or len(cleaned) > 256
        or ".." in cleaned
        or not _SERVICE_ACCOUNT_RE.fullmatch(cleaned)
    ):
        raise ValueError("Invalid service account email for IAM token impersonation.")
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


def _strip_userinfo(segment: str) -> str:
    """Removes a leading `userinfo@` prefix from a host/authority segment."""
    return segment.rsplit("@", 1)[1] if "@" in segment else segment


def _sanitize_target_for_log(target: str) -> str:
    """Strips userinfo, query, fragment, and control chars for safe logging."""
    cleaned = "".join(ch for ch in target.split("#", 1)[0].split("?", 1)[0] if 32 <= ord(ch) < 127)
    if "://" not in cleaned:
        authority, sep, path = cleaned.partition("/")
        return f"{_strip_userinfo(authority)}{sep}{path}"
    scheme, rest = cleaned.split("://", 1)
    authority, sep, path = rest.partition("/")
    authority = _strip_userinfo(authority)
    if sep:
        head, tail_sep, tail = path.partition("/")
        path = f"{_strip_userinfo(head)}{tail_sep}{tail}"
    return f"{scheme}://{authority}{sep}{path}"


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
    """Returns the configured Experiment State Server gRPC endpoint.

    Args:
        env: Environment mapping to inspect (defaults to `os.environ`).

    Returns:
        `XMANAGER_ENDPOINT` if non-empty, otherwise the default XMC endpoint.
    """
    source = os.environ if env is None else env
    if endpoint := source.get("XMANAGER_ENDPOINT", "").strip():
        return endpoint
    return _DEFAULT_XMANAGER_ENDPOINT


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
    target_endpoint = get_xmanager_endpoint(source) if endpoint is None else endpoint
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


class IamIdTokenProvider:
    """Thread-safe provider that fetches and caches Google Cloud IAM OIDC tokens."""

    def __init__(self, client_sa: str, audience: str) -> None:
        """Initializes the IAM ID token provider.

        Args:
            client_sa: Service account email to impersonate via IAM Credentials.
            audience: Target IAP OAuth client ID audience.

        Raises:
            ValueError: If `client_sa` is not a valid service account email or
                `audience` is empty or contains invalid characters.
        """
        self._client_sa = _validate_service_account_email(client_sa)
        cleaned_audience = audience.strip()
        if not _is_valid_header_value(cleaned_audience):
            raise ValueError("Invalid audience for IAM ID token provider.")
        self._audience = cleaned_audience
        self._cached_token: str | None = None
        self._expiry_time = 0.0
        self._lock = threading.Lock()

    def _fetch_token(self) -> str:
        """Fetches a fresh OIDC identity token from Google Cloud IAM."""
        try:
            credentials, _ = google.auth.default()
            encoded_sa = urllib.parse.quote(self._client_sa, safe="@.-_")
            url = _IAM_ID_TOKEN_URL.format(client_sa=encoded_sa)
            body = {"audience": self._audience, "includeEmail": True}
            with auth_requests.AuthorizedSession(credentials) as authed_session:
                response = authed_session.post(
                    url,
                    json=body,
                    timeout=_HTTP_TIMEOUT_SEC,
                    allow_redirects=False,
                    stream=True,
                )
                with contextlib.closing(response):
                    if response.status_code != 200:
                        raise RuntimeError(
                            f"Failed to get IAM ID token: HTTP {response.status_code}"
                        )
                    token = _read_bounded_json(response).get("token")
            if not isinstance(token, str) or not _is_valid_token(token.strip()):
                raise ValueError("IAM generateIdToken returned an invalid or empty token.")
            return token.strip()
        except Exception as exc:
            raise RuntimeError("Failed to get identity token via google-auth") from exc

    def __call__(self) -> str:
        """Returns a valid ID token, refreshing if missing or nearing expiry.

        Returns:
            OIDC identity token string.

        Raises:
            RuntimeError: If fetching a fresh token fails.
        """
        with self._lock:
            now = time.monotonic()
            if self._cached_token is None or now >= self._expiry_time:
                self._cached_token = self._fetch_token()
                self._expiry_time = now + _TOKEN_TTL_SEC
            return self._cached_token


# grpcio ships no type stubs in the repository mypy environment.
class AuthMetadataPlugin(grpc.AuthMetadataPlugin):  # type: ignore[misc]
    """gRPC AuthMetadataPlugin attaching fresh bearer tokens to RPC calls."""

    def __init__(self, token_provider: Callable[[], str]) -> None:
        """Initializes the plugin with a callable returning a bearer token.

        Args:
            token_provider: Zero-argument callable returning the bearer token.
        """
        super().__init__()
        self._token_provider = token_provider

    def __call__(
        self,
        context: grpc.AuthMetadataContext,
        callback: grpc.AuthMetadataPluginCallback,
    ) -> None:
        """Invokes `callback` with the authorization header or any raised error.

        Args:
            context: gRPC call metadata context.
            callback: gRPC callback receiving `(metadata, error)`.
        """
        del context
        try:
            token = self._token_provider()
            cleaned = token.strip() if isinstance(token, str) else ""
            if not _is_valid_token(cleaned):
                raise ValueError("Bearer token is empty or contains invalid header characters.")
            callback([("authorization", f"Bearer {cleaned}")], None)
        except Exception as exc:
            callback(None, exc)


class AuditMetadataInterceptor(grpc.UnaryUnaryClientInterceptor):  # type: ignore[misc]
    """gRPC client interceptor attaching `x-goog-user-email` audit metadata."""

    def __init__(self, user_email: str) -> None:
        """Initializes the interceptor with the user's audit email.

        Args:
            user_email: Email or subject identifier to attach if non-empty.

        Raises:
            ValueError: If `user_email` is non-empty and contains invalid header characters.
        """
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
        """Appends `x-goog-user-email` metadata and invokes `continuation`.

        Args:
            continuation: Next interceptor or RPC invoker.
            client_call_details: Outgoing call details.
            request: Outgoing protobuf request.

        Returns:
            The response future or value returned by `continuation`.
        """
        metadata = list(client_call_details.metadata or [])
        if self._user_email:
            metadata.append(("x-goog-user-email", self._user_email))
        return continuation(client_call_details._replace(metadata=metadata), request)


class BearerAuthInterceptor(grpc.UnaryUnaryClientInterceptor):  # type: ignore[misc]
    """gRPC client interceptor injecting bearer token and user email metadata."""

    def __init__(self, token: str | Callable[[], str], user_email: str = "") -> None:
        """Initializes the interceptor with a token or token provider.

        Args:
            token: Static bearer token string or zero-argument provider callable.
            user_email: Optional audit email to attach as `x-goog-user-email`.

        Raises:
            ValueError: If a static `token` or `user_email` contains invalid header characters.
        """
        cleaned_email = user_email.strip()
        if cleaned_email and not _is_valid_header_value(cleaned_email):
            raise ValueError("user_email contains invalid header characters.")
        if isinstance(token, str):
            cleaned_tok = token.strip()
            if cleaned_tok and not _is_valid_token(cleaned_tok):
                raise ValueError("Bearer token contains invalid header characters.")
            self._token_provider: Callable[[], str] = lambda: cleaned_tok
        else:
            self._token_provider = token
        self._user_email = cleaned_email

    def intercept_unary_unary(
        self,
        continuation: Callable[[Any, Any], Any],
        client_call_details: Any,
        request: Any,
    ) -> Any:
        """Appends authorization and audit metadata and invokes `continuation`.

        Args:
            continuation: Next interceptor or RPC invoker.
            client_call_details: Outgoing call details.
            request: Outgoing protobuf request.

        Returns:
            The response future or value returned by `continuation`.

        Raises:
            ValueError: If a dynamic token provider returns invalid header characters.
        """
        metadata = list(client_call_details.metadata or [])
        raw_token = self._token_provider()
        if raw_token:
            cleaned_tok = raw_token.strip()
            if not _is_valid_token(cleaned_tok):
                raise ValueError("Bearer token contains invalid header characters.")
            metadata.append(("authorization", f"Bearer {cleaned_tok}"))
        if self._user_email:
            metadata.append(("x-goog-user-email", self._user_email))
        return continuation(client_call_details._replace(metadata=metadata), request)


def _build_secure_channel(
    endpoint: str,
    token_provider: Callable[[], str],
    user_email: str,
) -> grpc.Channel:
    """Builds a TLS gRPC channel with bearer auth and audit interceptors."""
    channel_creds = grpc.ssl_channel_credentials()
    call_creds = grpc.metadata_call_credentials(AuthMetadataPlugin(token_provider))
    composite_creds = grpc.composite_channel_credentials(channel_creds, call_creds)
    channel = grpc.secure_channel(endpoint, composite_creds)
    return grpc.intercept_channel(channel, AuditMetadataInterceptor(user_email))


def _build_insecure_channel(
    endpoint: str,
    token_provider: Callable[[], str],
    user_email: str,
) -> grpc.Channel:
    """Builds an insecure gRPC channel with bearer auth and audit interceptors."""
    channel = grpc.insecure_channel(endpoint)
    return grpc.intercept_channel(
        channel, BearerAuthInterceptor(token=token_provider, user_email=user_email)
    )


def _prompt_required_value(env: Mapping[str, str], var_name: str, warning_msg: str) -> str:
    """Returns `var_name` from `env`, or prompts interactively if missing."""
    if value := env.get(var_name, "").strip():
        return value
    _LOGGER.warning("%s", warning_msg)
    if not (sys.stdin and sys.stdin.isatty()):
        raise RuntimeError(
            f"{var_name} is required; stdin is not a TTY. Set the {var_name} environment variable."
        )
    sys.stdout.flush()
    sys.stderr.flush()
    try:
        entered = input(f"Enter {var_name}: ").strip()
    except EOFError as exc:
        raise RuntimeError(
            f"{var_name} is required; set the {var_name} environment variable."
        ) from exc
    if not entered:
        raise RuntimeError(f"{var_name} cannot be empty.")
    return entered


def _resolve_token_provider(
    auth_token: str | None,
    use_http: bool,
    env: Mapping[str, str],
) -> Callable[[], str]:
    """Resolves the bearer token provider for a gRPC channel."""
    if auth_token:
        return lambda: auth_token
    if use_http:
        return lambda: ""

    iap_client_id = _prompt_required_value(
        env,
        "IAP_CLIENT_ID",
        "IAP_CLIENT_ID not set. It should be the OAuth client ID used by IAP for your backend.",
    )
    client_sa = _prompt_required_value(
        env,
        "XMC_CLIENT_SA",
        "XMC_CLIENT_SA not set. It should be the email of the service account to impersonate "
        "(e.g., xmc-client-username@my-project-id.iam.gserviceaccount.com).",
    )
    return IamIdTokenProvider(client_sa=client_sa, audience=iap_client_id)


def _connect_channel(channel: grpc.Channel) -> grpc.Channel:
    """Waits for `channel` to become ready, closing it on failure."""
    try:
        grpc.channel_ready_future(channel).result(_CHANNEL_READY_TIMEOUT_SEC)
    except Exception:
        channel.close()
        raise
    return channel


def _resolve_channel_identity(
    endpoint: str,
    source: Mapping[str, str],
    *,
    allow_missing_email: bool = False,
) -> tuple[str, str | None, str]:
    """Resolves explicit token, effective bearer token, and audit email."""
    explicit_token = source.get("XMC_AUTH_TOKEN", "").strip()
    if explicit_token and not _is_valid_token(explicit_token):
        raise ValueError("XMC_AUTH_TOKEN contains invalid header characters.")
    auth_token = explicit_token or load_cached_cli_token(endpoint, source)
    raw_email = source.get("XMC_USER_EMAIL", "").strip()
    resolved_email = (raw_email if _is_valid_header_value(raw_email) else "") or (
        (auth_token and extract_email_from_jwt(auth_token)) or ""
    )
    if resolved_email:
        return explicit_token, auth_token, resolved_email
    try:
        user_email = get_current_user_email(source, endpoint=endpoint)
    except RuntimeError as exc:
        if not allow_missing_email:
            raise
        _LOGGER.warning(
            "Failed to resolve user email for insecure channel (%s); defaulting to empty.",
            type(exc).__name__,
        )
        user_email = ""
    return explicit_token, auth_token, user_email


def _connect_insecure_channel(
    endpoint: str,
    target: str,
    source: Mapping[str, str],
) -> grpc.Channel:
    """Builds and connects an insecure gRPC channel with safe token/email resolution."""
    explicit_token, auth_token, user_email = _resolve_channel_identity(
        endpoint, source, allow_missing_email=True
    )
    token = explicit_token or auth_token
    token_provider = _resolve_token_provider(token, True, source)
    return _connect_channel(_build_insecure_channel(target, token_provider, user_email))


def create_grpc_channel(
    endpoint: str,
    env: Mapping[str, str] | None = None,
) -> grpc.Channel:
    """Creates and verifies a ready gRPC channel to the Experiment State Server.

    Args:
        endpoint: Target endpoint (optionally prefixed with `http://` or `https://`).
        env: Optional environment mapping (defaults to `os.environ`).

    Returns:
        A ready, intercepted `grpc.Channel`.

    Raises:
        RuntimeError: If a secure TLS connection fails and insecure fallback is
            not enabled via `http://`, `XMANAGER_INSECURE_GRPC`, or
            `XMC_INSECURE_GRPC`, or if required auth configuration/identity
            cannot be resolved.
        ValueError: If `endpoint` has an empty target or `XMC_AUTH_TOKEN`,
            `IAP_CLIENT_ID`, or `XMC_CLIENT_SA` contains invalid characters.
        grpc.FutureTimeoutError: If an insecure `http://` or fallback channel
            times out waiting to become ready.
    """
    source = os.environ if env is None else env
    use_http, target = _parse_grpc_endpoint(endpoint)
    if not target:
        raise ValueError("gRPC endpoint target cannot be empty.")
    insecure_allowed = (
        use_http
        or source.get("XMANAGER_INSECURE_GRPC", "").strip().lower() in _TRUTHY_VALUES
        or source.get("XMC_INSECURE_GRPC", "").strip().lower() in _TRUTHY_VALUES
    )
    if use_http:
        return _connect_insecure_channel(endpoint, target, source)
    try:
        _, auth_token, user_email = _resolve_channel_identity(
            endpoint, source, allow_missing_email=False
        )
        token_provider = _resolve_token_provider(auth_token, False, source)
        return _connect_channel(_build_secure_channel(target, token_provider, user_email))
    except ValueError:
        raise
    except Exception as exc:
        safe_target = _sanitize_target_for_log(target)
        if not insecure_allowed:
            if isinstance(exc, RuntimeError):
                raise
            raise RuntimeError(
                f"Failed to establish secure gRPC connection to {safe_target}"
            ) from exc
        _LOGGER.warning(
            "Secure gRPC connection to %s failed (%s). Falling back to insecure channel "
            "as requested by configuration.",
            safe_target,
            type(exc).__name__,
        )
        return _connect_insecure_channel(f"http://{target}", target, source)

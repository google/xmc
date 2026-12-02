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

import datetime
import logging
import math
import os
import threading
import time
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
# Google Cloud IAM OIDC tokens have a strict 3600s lifetime; refresh at 3300s
# (55m) to leave a 5-minute buffer against clock skew and in-flight RPCs.
_TOKEN_TTL_SEC = 3300.0
_CLI_TOKEN_EXPIRY_BUFFER_SEC = 60.0
_TRUTHY_VALUES = frozenset({"true", "1", "yes"})
_USERINFO_SCOPES = (
    "openid",
    "https://www.googleapis.com/auth/userinfo.email",
)
_USERINFO_URL = "https://openidconnect.googleapis.com/v1/userinfo"
_IAM_ID_TOKEN_URL = (
    "https://iamcredentials.googleapis.com/v1/projects/-/"
    "serviceAccounts/{client_sa}:generateIdToken"
)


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
    lookup_env = dict(os.environ if env is None else env)
    stripped = endpoint.strip()
    if stripped and stripped != _DEFAULT_XMANAGER_ENDPOINT:
        lookup_env["XMANAGER_ENDPOINT"] = stripped
    else:
        lookup_env.pop("XMANAGER_ENDPOINT", None)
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
    origin = resolve_xmc_origin(endpoint or get_xmanager_endpoint(source), source)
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
    if not isinstance(token, str) or not token.strip():
        return None
    if (
        isinstance(expires_at, bool)
        or not isinstance(expires_at, (int, float))
        or not math.isfinite(expires_at)
    ):
        return None
    now_epoch = datetime.datetime.now(datetime.UTC).timestamp()
    if expires_at <= now_epoch + _CLI_TOKEN_EXPIRY_BUFFER_SEC:
        _LOGGER.warning("Ignoring expired XMC CLI token for %s. Run `xmc login`.", origin)
        return None
    return token.strip()


def extract_email_from_jwt(token: str) -> str | None:
    """Extracts a user identity claim from an unverified JWT.

    Args:
        token: Raw JWT string.

    Returns:
        First non-empty string value among `email`, `preferred_username`, or
        `sub`, or None if the token cannot be decoded.
    """
    try:
        payload = google_jwt.decode(token, verify=False)
    except (ValueError, KeyError, TypeError):
        return None
    if not isinstance(payload, dict):
        return None
    for claim in ("email", "preferred_username", "sub"):
        val = payload.get(claim)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return None


def _email_from_env_or_cli(env: Mapping[str, str]) -> str | None:
    """Resolves user email from environment variables or cached CLI JWT."""
    if user_email := env.get("XMC_USER_EMAIL", "").strip():
        return user_email
    if auth_token := env.get("XMC_AUTH_TOKEN", "").strip():
        if extracted := extract_email_from_jwt(auth_token):
            return extracted
        _LOGGER.warning("XMC_AUTH_TOKEN is set but no identity claim could be extracted from it.")
        return None
    if cached_token := load_cached_cli_token(env=env):
        return extract_email_from_jwt(cached_token)
    return None


def _fetch_userinfo_email(creds: Any) -> str:
    """Fetches the authenticated user's email from Google's OIDC userinfo API."""
    with auth_requests.AuthorizedSession(creds) as authed_session:
        response = authed_session.get(_USERINFO_URL)
        if response.status_code != 200:
            raise RuntimeError(
                f"Failed to retrieve userinfo: {response.status_code} {response.text}"
            )
        userinfo_email = response.json().get("email")
        if not isinstance(userinfo_email, str) or not userinfo_email.strip():
            raise RuntimeError("Email not found in userinfo response.")
        _LOGGER.info("Using userinfo endpoint email.")
        return userinfo_email.strip()


def get_current_user_email(env: Mapping[str, str] | None = None) -> str:
    """Retrieves the email of the current authenticated user.

    Checks `XMC_USER_EMAIL`, `XMC_AUTH_TOKEN`, cached `xmc login` credentials,
    Application Default Credentials service account email, ADC ID token claims,
    and finally the OpenID Connect userinfo endpoint.

    Args:
        env: Optional environment mapping (defaults to `os.environ`).

    Returns:
        The email address or subject identifier of the current user.

    Raises:
        RuntimeError: If the user email cannot be retrieved.
    """
    source = os.environ if env is None else env
    if email := _email_from_env_or_cli(source):
        return email

    try:
        creds, _ = google.auth.default(scopes=list(_USERINFO_SCOPES))
        request = auth_requests.Request()
        if not creds.valid:
            creds.refresh(request)
        if sa_email := getattr(creds, "service_account_email", None):
            _LOGGER.info("Using service account email.")
            return str(sa_email)
        if raw_id_token := getattr(creds, "id_token", None):
            try:
                claims = id_token.verify_oauth2_token(raw_id_token, request)
            except ValueError as exc:
                _LOGGER.debug("ADC id_token verification failed; falling back to userinfo: %s", exc)
            else:
                if claim_email := claims.get("email"):
                    _LOGGER.info("Using ID token email.")
                    return str(claim_email)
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
        """
        self._client_sa = client_sa
        self._audience = audience
        self._cached_token: str | None = None
        self._expiry_time = 0.0
        self._lock = threading.Lock()

    def _fetch_token(self) -> str:
        """Fetches a fresh OIDC identity token from Google Cloud IAM."""
        try:
            credentials, _ = google.auth.default()
            url = _IAM_ID_TOKEN_URL.format(client_sa=self._client_sa)
            body = {"audience": self._audience, "includeEmail": True}
            with auth_requests.AuthorizedSession(credentials) as authed_session:
                response = authed_session.post(url, json=body)
                response.raise_for_status()
                token = response.json()["token"]
            if not isinstance(token, str) or not token.strip():
                raise ValueError("IAM generateIdToken returned an empty token.")
            return token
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
            callback([("authorization", f"Bearer {token}")], None)
        except Exception as exc:
            callback(None, exc)


class AuditMetadataInterceptor(grpc.UnaryUnaryClientInterceptor):  # type: ignore[misc]
    """gRPC client interceptor attaching `x-goog-user-email` audit metadata."""

    def __init__(self, user_email: str) -> None:
        """Initializes the interceptor with the user's audit email.

        Args:
            user_email: Email or subject identifier to attach if non-empty.
        """
        self._user_email = user_email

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
        """
        self._token_provider: Callable[[], str] = token if callable(token) else (lambda: token)
        self._user_email = user_email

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
        """
        metadata = list(client_call_details.metadata or [])
        if token := self._token_provider():
            metadata.append(("authorization", f"Bearer {token}"))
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

    iap_client_id = env.get("IAP_CLIENT_ID", "").strip()
    if not iap_client_id:
        _LOGGER.warning(
            "IAP_CLIENT_ID not set. It should be the OAuth client ID used by IAP for your backend."
        )
        iap_client_id = input("Enter IAP_CLIENT_ID: ").strip()

    client_sa = env.get("XMC_CLIENT_SA", "").strip()
    if not client_sa:
        _LOGGER.warning(
            "XMC_CLIENT_SA not set. It should be the email of the service account to impersonate "
            "(e.g., xmc-client-username@my-project-id.iam.gserviceaccount.com)."
        )
        client_sa = input("Enter XMC_CLIENT_SA: ").strip()

    return IamIdTokenProvider(client_sa=client_sa, audience=iap_client_id)


def _connect_channel(channel: grpc.Channel) -> grpc.Channel:
    """Waits for `channel` to become ready, closing it on failure."""
    try:
        grpc.channel_ready_future(channel).result(_CHANNEL_READY_TIMEOUT_SEC)
    except Exception:
        channel.close()
        raise
    return channel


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
            `XMC_INSECURE_GRPC`.
    """
    source = os.environ if env is None else env
    use_http = endpoint.startswith("http://")
    target = endpoint.removeprefix("http://").removeprefix("https://")
    insecure_allowed = (
        use_http
        or source.get("XMANAGER_INSECURE_GRPC", "").strip().lower() in _TRUTHY_VALUES
        or source.get("XMC_INSECURE_GRPC", "").strip().lower() in _TRUTHY_VALUES
    )
    auth_token = source.get("XMC_AUTH_TOKEN", "").strip() or load_cached_cli_token(target, source)
    user_email = (
        source.get("XMC_USER_EMAIL", "").strip()
        or (auth_token and extract_email_from_jwt(auth_token))
        or get_current_user_email(source)
    )
    token_provider = _resolve_token_provider(auth_token, use_http, source)

    if use_http:
        return _connect_channel(_build_insecure_channel(target, token_provider, user_email))
    try:
        return _connect_channel(_build_secure_channel(target, token_provider, user_email))
    except Exception as exc:
        if not insecure_allowed:
            raise RuntimeError(f"Failed to establish secure gRPC connection to {target}") from exc
        _LOGGER.warning(
            "Secure gRPC connection to %s failed (%s). Falling back to insecure channel "
            "as requested by configuration.",
            target,
            exc,
        )
        return _connect_channel(_build_insecure_channel(target, token_provider, user_email))

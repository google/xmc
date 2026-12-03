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

"""Authentication and secure TLS gRPC channel setup for XMC."""

from __future__ import annotations

import logging
import os
from collections.abc import Callable, Mapping
from typing import Any

import grpc

_LOGGER = logging.getLogger(__name__)

_DEFAULT_XMANAGER_ENDPOINT = "dns:///grpc.api.alpha.xmanageriso.dev"
_CHANNEL_READY_TIMEOUT_SEC = 5.0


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


def get_xmanager_endpoint(env: Mapping[str, str] | None = None) -> str:
    """Returns `XMANAGER_ENDPOINT` if non-empty, else the default XMC endpoint."""
    source = os.environ if env is None else env
    if endpoint := source.get("XMANAGER_ENDPOINT", "").strip():
        return endpoint
    return _DEFAULT_XMANAGER_ENDPOINT


# grpcio ships no type stubs in the repository mypy environment.
class AuthMetadataPlugin(grpc.AuthMetadataPlugin):  # type: ignore[misc]
    """gRPC AuthMetadataPlugin attaching fresh bearer tokens to RPC calls."""

    def __init__(self, token_provider: Callable[[], str]) -> None:
        """Initializes the plugin with a zero-arg bearer token provider."""
        super().__init__()
        self._token_provider = token_provider

    def __call__(
        self,
        context: grpc.AuthMetadataContext,
        callback: grpc.AuthMetadataPluginCallback,
    ) -> None:
        """Invokes `callback` with the authorization header or any raised error."""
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
        """Initializes the interceptor, rejecting invalid header characters."""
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
        """Appends `x-goog-user-email` metadata and invokes `continuation`."""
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
    channel_creds = grpc.ssl_channel_credentials()
    call_creds = grpc.metadata_call_credentials(AuthMetadataPlugin(token_provider))
    composite_creds = grpc.composite_channel_credentials(channel_creds, call_creds)
    channel = grpc.secure_channel(endpoint, composite_creds)
    return grpc.intercept_channel(channel, AuditMetadataInterceptor(user_email))


def _connect_channel(channel: grpc.Channel) -> grpc.Channel:
    """Waits for `channel` to become ready, closing it on failure."""
    try:
        grpc.channel_ready_future(channel).result(_CHANNEL_READY_TIMEOUT_SEC)
    except Exception:
        channel.close()
        raise
    return channel


def _resolve_explicit_credentials(source: Mapping[str, str]) -> tuple[str, str]:
    """Resolves explicit `XMC_AUTH_TOKEN` and optional `XMC_USER_EMAIL` from `source`."""
    explicit_token = source.get("XMC_AUTH_TOKEN", "").strip()
    if not explicit_token:
        raise RuntimeError("XMC_AUTH_TOKEN is required to establish a secure gRPC channel.")
    if not _is_valid_token(explicit_token):
        raise ValueError("XMC_AUTH_TOKEN contains invalid header characters.")
    raw_email = source.get("XMC_USER_EMAIL", "").strip()
    if raw_email and not _is_valid_header_value(raw_email):
        _LOGGER.warning("Ignoring XMC_USER_EMAIL containing invalid header characters.")
        raw_email = ""
    return explicit_token, raw_email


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
        RuntimeError: If `XMC_AUTH_TOKEN` is missing or the secure TLS
            connection fails to become ready.
        ValueError: If `endpoint` is empty, uses an unsupported `http://`
            scheme, or `XMC_AUTH_TOKEN` contains invalid header characters.
    """
    source = os.environ if env is None else env
    use_http, target = _parse_grpc_endpoint(endpoint)
    if not target:
        raise ValueError("gRPC endpoint target cannot be empty.")
    if use_http:
        raise ValueError("Insecure http:// gRPC endpoints are not supported yet.")
    explicit_token, user_email = _resolve_explicit_credentials(source)
    try:
        return _connect_channel(_build_secure_channel(target, lambda: explicit_token, user_email))
    except ValueError:
        raise
    except Exception as exc:
        if isinstance(exc, RuntimeError):
            raise
        safe_target = _sanitize_target_for_log(target)
        raise RuntimeError(f"Failed to establish secure gRPC connection to {safe_target}") from exc

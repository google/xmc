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

"""Artifact create/read/delete helpers and protobuf wrapper for XManager on Cloud."""

from __future__ import annotations

import os
from collections.abc import Iterable, Mapping
from types import MappingProxyType
from typing import Any
from urllib import parse as urllib_parse

from google.api import field_behavior_pb2
from google.protobuf import message
from xmanager_cloud.experiment_state_server import experiment_state_api
from xmanager_cloud.experiment_state_server.proto import (
    api_pb2 as experiment_state_service_pb2,
    artifact_pb2,
    url_pb2,
)
from xmanager_cloud.xid_service.proto import messages_pb2 as xid_messages_pb2

_PRIMITIVE_PAYLOAD_FIELDS: MappingProxyType[str, str] = MappingProxyType(
    {"TextArtifact": "text", "UrlArtifact": "url", "CodeSourceArtifact": "code_block"}
)
_REQUIRED_PAYLOAD_FIELDS: MappingProxyType[str, tuple[str, str]] = MappingProxyType(
    {
        "text": ("text", "text is required for text artifact"),
        "code_source": ("code_block", "code_block is required for code source artifact"),
        "url": ("url", "url is required for url artifact"),
    }
)
_LIFECYCLE_PHASE_PREFIX = "LIFECYCLE_PHASE_"
_ARTIFACT_SUFFIX = "_artifact"
_MAX_INT32 = (1 << 31) - 1
_MAX_INT64 = (1 << 63) - 1
_MAX_INT64_DIGITS = len(str(_MAX_INT64))

_PAYLOAD_ONEOF_FIELDS: MappingProxyType[str, Any] = MappingProxyType(
    {
        field.name: field
        for field in artifact_pb2.ArtifactPayload.DESCRIPTOR.oneofs_by_name["type"].fields
    }
)
_PAYLOAD_KEYS: frozenset[str] = frozenset(_PAYLOAD_ONEOF_FIELDS.keys())
_LIFECYCLE_PHASE_BY_NAME: MappingProxyType[str, int] = MappingProxyType(
    dict(artifact_pb2.Artifact.LifecyclePhase.items())
)
_LIFECYCLE_PHASE_VALUES: frozenset[int] = frozenset(artifact_pb2.Artifact.LifecyclePhase.values())
_DATA_TYPE_VALUES: frozenset[int] = frozenset(artifact_pb2.Artifact.DataType.values())


def _build_payload_writable_fields() -> MappingProxyType[str, MappingProxyType[str, bool]]:
    """Maps each payload key to `{writable_field_name: is_repeated}` (excluding `OUTPUT_ONLY`)."""
    result: dict[str, MappingProxyType[str, bool]] = {}
    for payload_key, field_desc in _PAYLOAD_ONEOF_FIELDS.items():
        empty_msg = getattr(artifact_pb2, field_desc.message_type.name)()
        result[payload_key] = MappingProxyType(
            {
                field.name: not isinstance(getattr(empty_msg, field.name), str)
                for field in field_desc.message_type.fields
                if field.type == field.TYPE_STRING
                and field_behavior_pb2.OUTPUT_ONLY
                not in field.GetOptions().Extensions[field_behavior_pb2.field_behavior]
            }
        )
    return MappingProxyType(result)


_PAYLOAD_WRITABLE_FIELDS = _build_payload_writable_fields()


def _get_xmanager_ui_url() -> str:
    """Returns the validated `XMANAGER_UI_URL` without trailing slashes, or `""` if unset.

    Raises:
        ValueError: If `XMANAGER_UI_URL` has whitespace, non-printable chars,
            credentials, query, fragment, disallowed scheme, missing host,
            malformed URL (backslash, extra `://`, empty port), or port outside
            `1..65535`.
    """
    raw = os.environ.get("XMANAGER_UI_URL", "").strip()
    if not raw:
        return ""
    if any(ch.isspace() or not ch.isprintable() for ch in raw):
        raise ValueError(
            "Invalid XMANAGER_UI_URL: whitespace or non-printable characters are not allowed."
        )
    if any(ch in raw for ch in "@?#"):
        raise ValueError(
            "Invalid XMANAGER_UI_URL: credentials, a query, or a fragment are not allowed."
        )
    try:
        parsed = urllib_parse.urlsplit(raw)
        port = parsed.port
    except ValueError:
        raise ValueError("Invalid XMANAGER_UI_URL: malformed URL or invalid port.") from None
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise ValueError("Invalid XMANAGER_UI_URL: must be an http:// or https:// URL.")
    if "\\" in raw or raw.count("://") != 1 or parsed.netloc.endswith(":"):
        raise ValueError("Invalid XMANAGER_UI_URL: malformed URL or invalid port.")
    if port is not None and port < 1:
        raise ValueError("Invalid XMANAGER_UI_URL: port must be between 1 and 65535.")
    return raw.rstrip("/")


def _default_artifact_url(parent_resource_name: str) -> str:
    """Builds the default UI URL pointing at the parent experiment or work unit."""
    ui_url = _get_xmanager_ui_url()
    return f"{ui_url}/{parent_resource_name}"


class Artifact:
    """Wrapper around an `artifact_pb2.Artifact` protobuf message."""

    def __init__(self, proto: artifact_pb2.Artifact) -> None:
        """Initializes the wrapper with an `Artifact` protobuf message.

        Args:
            proto: Compiled `artifact_pb2.Artifact` protobuf message.
        """
        self._proto = proto

    @property
    def name(self) -> str:
        """Returns the resource name of the artifact."""
        return self._proto.name

    @property
    def id(self) -> int:
        """Returns the positive int64 artifact ID parsed from the resource name.

        Accepts canonical (`artifacts/{aid}`) and legacy parent-qualified
        (`experiments/{xid}/.../artifacts/{aid}`) resource names.

        Raises:
            ValueError: If the artifact name is empty, is not a valid relative
                resource name ending in an `artifacts/{aid}` collection segment,
                or has a non-canonical or out-of-range artifact ID.
        """
        resource_name = self._proto.name
        if not resource_name:
            raise ValueError("Artifact name is empty.")
        if any(ch.isspace() or not ch.isprintable() for ch in resource_name) or any(
            ch in resource_name for ch in "\\@?#"
        ):
            raise ValueError("Invalid artifact resource name.")
        parts = resource_name.split("/")
        if (
            len(parts) < 2
            or parts[-2] != "artifacts"
            or not all(parts)
            or any(part in (".", "..") for part in parts)
        ):
            raise ValueError("Invalid artifact resource name.")
        raw_id = parts[-1]
        if (
            not (raw_id.isascii() and raw_id.isdigit())
            or raw_id.startswith("0")
            or len(raw_id) > _MAX_INT64_DIGITS
        ):
            raise ValueError("Invalid artifact resource name.")
        artifact_id = int(raw_id)
        if artifact_id > _MAX_INT64:
            raise ValueError("Invalid artifact resource name.")
        return artifact_id

    @property
    def type(self) -> str:
        """Returns the name of the active payload oneof field, or `"unspecified"` if unset."""
        return self._proto.payload.WhichOneof("type") or "unspecified"

    @property
    def lifecycle_phase(self) -> str:
        """Returns the proto enum name of the artifact's lifecycle phase.

        Raises:
            ValueError: If the underlying proto holds an unrecognized
                `LifecyclePhase` enum integer.
        """
        return artifact_pb2.Artifact.LifecyclePhase.Name(self._proto.lifecycle_phase)

    def __repr__(self) -> str:
        """Returns a human-readable summary of the artifact."""
        try:
            artifact_id: int | None = self.id
        except ValueError:
            artifact_id = None
        try:
            phase: str = self.lifecycle_phase
        except ValueError:
            phase = str(self._proto.lifecycle_phase)
        return (
            f"Artifact(id={artifact_id}, name={self.name!r}, type={self.type}, "
            f"lifecycle_phase={phase})"
        )

    @property
    def payload_value(self) -> Any | None:
        """Returns the active payload sub-message, or None if unspecified."""
        active_type = self._proto.payload.WhichOneof("type")
        if active_type is not None:
            return getattr(self._proto.payload, active_type)
        return None

    def __getattr__(self, name: str) -> Any:
        """Provides dynamic attribute access to active and inactive payload fields.

        Args:
            name: Attribute name (e.g. `text`, `text_artifact`, `url`).

        Returns:
            The active payload sub-message when `name` matches the active type
            (with or without the `_artifact` suffix), or `None` when `name`
            refers to another valid payload type.

        Raises:
            AttributeError: If `name` does not match any payload oneof field.
        """
        payload_type = name if name in _PAYLOAD_KEYS else name.removesuffix(_ARTIFACT_SUFFIX)
        if payload_type not in _PAYLOAD_KEYS:
            raise AttributeError(f"'{self.__class__.__name__}' object has no attribute '{name}'")
        proto = object.__getattribute__(self, "_proto")
        active_type = proto.payload.WhichOneof("type")
        return getattr(proto.payload, active_type) if active_type == payload_type else None


def _validate_resource_name(value: Any, field_name: str) -> str:
    """Validates a required relative AIP resource name without unsafe characters."""
    if not isinstance(value, str):
        raise TypeError(f"{field_name} must be a str, got {type(value).__name__}")
    if not value or any(ch.isspace() or not ch.isprintable() for ch in value):
        raise ValueError(f"{field_name} must be a non-empty printable string without whitespace.")
    parts = value.split("/")
    if (
        any(ch in value for ch in "\\@?#")
        or not all(parts)
        or any(part in (".", "..") for part in parts)
    ):
        raise ValueError(f"{field_name} must be a valid relative resource name.")
    return value


def _validate_utf8_str(value: Any, field_name: str) -> str:
    """Validates a required UTF-8 encodable string."""
    if not isinstance(value, str):
        raise TypeError(f"{field_name} must be a str, got {type(value).__name__}")
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        raise ValueError(f"{field_name} must be valid UTF-8.") from None
    return value


def _validate_optional_str(value: Any, field_name: str) -> str:
    """Validates an optional string argument, mapping `None` to `""`."""
    if value is None:
        return ""
    if not isinstance(value, str):
        raise TypeError(f"{field_name} must be a str or None, got {type(value).__name__}")
    return _validate_utf8_str(value, field_name)


def _validate_str_sequence(value: Any, field_name: str) -> list[str]:
    """Validates an iterable of UTF-8 strings (rejecting bare strings, buffers, and mappings)."""
    if isinstance(value, (str, bytes, bytearray, memoryview, Mapping)) or not isinstance(
        value, Iterable
    ):
        raise TypeError(f"{field_name} must be an iterable of strings, got {type(value).__name__}")
    return [_validate_utf8_str(item, f"{field_name} item") for item in value]


def _validate_optional_str_sequence(value: Any, field_name: str) -> list[str] | None:
    """Validates an optional iterable of UTF-8 strings."""
    return None if value is None else _validate_str_sequence(value, field_name)


def _validate_optional_acls(value: Any) -> xid_messages_pb2.XidAcls | None:
    """Validates an optional `XidAcls` protobuf message."""
    if value is None:
        return None
    if not isinstance(value, xid_messages_pb2.XidAcls):
        raise TypeError(f"acls must be an XidAcls proto or None, got {type(value).__name__}")
    return value


def _validate_payload_string_field(field_name: str, is_repeated: bool, value: Any) -> Any:
    """Validates a scalar or repeated writable payload string field value."""
    return (
        _validate_str_sequence(value, field_name)
        if is_repeated
        else _validate_utf8_str(value, field_name)
    )


def _validate_payload_dict_args(
    payload_key: str, raw_args: dict[Any, Any], writable_fields: Mapping[str, bool]
) -> dict[str, Any]:
    """Validates payload dict keys and values against writable schema fields."""
    validated: dict[str, Any] = {}
    for key, value in raw_args.items():
        if not isinstance(key, str):
            raise TypeError(f"{payload_key} payload keys must be strings, got {type(key).__name__}")
        if key not in writable_fields:
            raise ValueError(f"Unsupported field for {payload_key} payload.")
        validated[key] = _validate_payload_string_field(key, writable_fields[key], value)
    return validated


def _extract_initial_payload_args(
    payload_key: str,
    proto_class: type[message.Message],
    value: Any,
    writable_fields: Mapping[str, bool],
) -> dict[str, Any]:
    """Validates and converts a payload argument (dict or string value) into proto args."""
    if isinstance(value, dict):
        return _validate_payload_dict_args(payload_key, value, writable_fields)
    field_name = _PRIMITIVE_PAYLOAD_FIELDS.get(proto_class.__name__)
    if field_name is None:
        raise ValueError(f"{payload_key} payload must be a dictionary, got {type(value).__name__}")
    return {field_name: _validate_utf8_str(value, payload_key)}


def _build_payload_proto(
    payload_key: str, field_desc: Any, title: str, kwargs: dict[str, Any]
) -> message.Message:
    """Builds the strongly-typed payload protobuf message for `payload_key`."""
    proto_class = getattr(artifact_pb2, field_desc.message_type.name)
    writable_fields = _PAYLOAD_WRITABLE_FIELDS[payload_key]
    args = _extract_initial_payload_args(
        payload_key, proto_class, kwargs.pop(payload_key), writable_fields
    )
    if payload_key == "code_source" and "url" in kwargs:
        passed_url = _validate_utf8_str(kwargs.pop("url"), "url")
        if not args.get("code_url"):
            args["code_url"] = passed_url
    for field_name, is_repeated in writable_fields.items():
        if field_name in kwargs:
            args[field_name] = _validate_payload_string_field(
                field_name, is_repeated, kwargs.pop(field_name)
            )
        if field_name == "title" and "title" not in args and title:
            args["title"] = title
    required = _REQUIRED_PAYLOAD_FIELDS.get(payload_key)
    if required is not None and not args.get(required[0]):
        raise ValueError(required[1])
    return proto_class(**args)


def _extract_metadata(
    payload_key: str, payload_proto: message.Message, field_desc: Any, default_url: str
) -> dict[str, str]:
    """Extracts top-level URL metadata (`url`, `display_name`, `icon`) from `payload_proto`."""
    metadata = {"url": default_url, "display_name": "", "icon": ""}
    for field in field_desc.message_type.fields:
        if field.name == "url" or field.name.endswith("_url"):
            url_val = getattr(payload_proto, field.name, "")
            if url_val:
                metadata["url"] = url_val
                break
    if payload_key in ("url", "managed_xprof"):
        metadata["display_name"] = getattr(payload_proto, "display_name", "")
    if payload_key == "url":
        metadata["icon"] = getattr(payload_proto, "icon", "")
    return metadata


def _count_present_payload_keys(payload_keys: frozenset[str], kwargs: dict[str, Any]) -> set[str]:
    """Returns the effective set of payload keys present in `kwargs`."""
    present_keys = set(payload_keys.intersection(kwargs.keys()))
    if "code_source" in present_keys and "url" in kwargs:
        return present_keys - {"url"}
    return present_keys


def _process_artifact_payload(
    title: str, kwargs: dict[str, Any], default_url: str
) -> tuple[artifact_pb2.ArtifactPayload, dict[str, str]]:
    """Validates and builds the strongly-typed artifact payload and URL metadata."""
    present_keys = _count_present_payload_keys(_PAYLOAD_KEYS, kwargs)
    if len(present_keys) > 1:
        raise ValueError(
            f"Only one artifact payload type can be specified. Found: {sorted(present_keys)}"
        )
    if not present_keys:
        raise ValueError(
            f"Could not determine artifact payload type. Must provide one of: {sorted(_PAYLOAD_KEYS)}."
        )
    payload_key = next(iter(present_keys))
    field_desc = _PAYLOAD_ONEOF_FIELDS[payload_key]
    payload_proto = _build_payload_proto(payload_key, field_desc, title, kwargs)
    payload_kwargs: dict[str, Any] = {payload_key: payload_proto}
    payload = artifact_pb2.ArtifactPayload(**payload_kwargs)
    return payload, _extract_metadata(payload_key, payload_proto, field_desc, default_url)


def _map_lifecycle_phase(
    lifecycle_phase: str | int | None,
) -> artifact_pb2.Artifact.LifecyclePhase:
    """Maps a lifecycle phase string, integer, or `None` to the proto enum value."""
    if lifecycle_phase is None:
        return artifact_pb2.Artifact.LifecyclePhase.INPUT
    if isinstance(lifecycle_phase, bool) or not isinstance(lifecycle_phase, (str, int)):
        raise TypeError(f"Invalid lifecycle_phase type: {type(lifecycle_phase).__name__}")
    if isinstance(lifecycle_phase, str):
        # Exact Python dict lookup avoids upb C-string NUL truncation in Enum.Value().
        if lifecycle_phase in _LIFECYCLE_PHASE_BY_NAME:
            return _LIFECYCLE_PHASE_BY_NAME[lifecycle_phase]
        if lifecycle_phase.startswith(_LIFECYCLE_PHASE_PREFIX):
            short_name = lifecycle_phase.removeprefix(_LIFECYCLE_PHASE_PREFIX)
            if (
                not short_name.startswith(_LIFECYCLE_PHASE_PREFIX)
                and short_name in _LIFECYCLE_PHASE_BY_NAME
            ):
                return _LIFECYCLE_PHASE_BY_NAME[short_name]
        raise ValueError("Invalid lifecycle_phase.")
    if lifecycle_phase not in _LIFECYCLE_PHASE_VALUES:
        raise ValueError("Invalid lifecycle_phase.")
    return lifecycle_phase


def _validate_data_type(data_type: Any) -> int:
    """Validates a deprecated `Artifact.DataType` enum value."""
    if isinstance(data_type, bool) or not isinstance(data_type, int):
        raise TypeError(f"Invalid data_type type: {type(data_type).__name__}")
    if data_type not in _DATA_TYPE_VALUES:
        raise ValueError("Invalid data_type.")
    return data_type


def _validate_page_size(page_size: Any) -> int:
    """Validates `page_size` is a non-negative 32-bit integer (and not a `bool`)."""
    if isinstance(page_size, bool) or not isinstance(page_size, int):
        raise TypeError(f"Invalid page_size type: {type(page_size).__name__}")
    if page_size < 0 or page_size > _MAX_INT32:
        raise ValueError(f"Invalid page_size: must be between 0 and {_MAX_INT32}")
    return page_size


def _build_legacy_url_proto(metadata: dict[str, str]) -> url_pb2.Url:
    """Constructs the top-level `url_pb2.Url` proto from metadata."""
    return url_pb2.Url(
        url=metadata["url"], display_name=metadata["display_name"], icon=metadata["icon"]
    )


def create_artifact(
    stub: experiment_state_api.ExperimentStateGRpcApi,
    parent_resource_name: str,
    *,
    timeout: float | None = None,
    **kwargs: Any,
) -> Artifact:
    """Creates an artifact for the given parent resource (experiment or work unit).

    Args:
        stub: The Experiment State Server gRPC API client.
        parent_resource_name: Parent resource name (`experiments/{xid}` or
            `experiments/{xid}/workUnits/{wid}`).
        timeout: Optional gRPC deadline in seconds forwarded to the stub.
        **kwargs: Artifact metadata (`lifecycle_phase`, defaulting to `"INPUT"`
            when omitted or `None`; `mime_type`; `acls` as `XidAcls | None`;
            `tags`; `notes`; `data_type`), optional `title` (applied only to
            payload types that define a `title` field: `text`, `code_source`,
            and `chart`; ignored for `url` and `managed_xprof`), and exactly
            one typed payload argument (`text`, `url`, `code_source`,
            `managed_xprof`, or `chart`) plus optional writable sub-fields of
            that payload (such as `display_name`, `icon`, `description`,
            `code_url`, or sibling `url` for `code_source`). `OUTPUT_ONLY`
            payload fields are rejected.

    Returns:
        An `Artifact` wrapper around the created protobuf message.

    Raises:
        TypeError: If `parent_resource_name`, `mime_type`, `acls`, `notes`,
            `title`, `tags`, `lifecycle_phase`, `data_type`, a payload dict
            key, or a payload field has an invalid type, or if unexpected
            keyword arguments are provided.
        ValueError: If `parent_resource_name` is empty, contains whitespace,
            non-printable characters, URL delimiters (`\\`, `@`, `?`, `#`), or
            invalid path segments, if string arguments are not valid UTF-8, if
            payload arguments are missing, ambiguous, unsupported/`OUTPUT_ONLY`,
            or invalid, if `lifecycle_phase` or `data_type` is an unrecognized
            enum value, or if `XMANAGER_UI_URL` is malformed.
        grpc.RpcError: If the underlying Experiment State Server RPC fails.
    """
    validated_parent = _validate_resource_name(parent_resource_name, "parent_resource_name")
    lifecycle_phase = kwargs.pop("lifecycle_phase", "INPUT")
    mime_type = _validate_optional_str(kwargs.pop("mime_type", None), "mime_type")
    acls = _validate_optional_acls(kwargs.pop("acls", None))
    tags = _validate_optional_str_sequence(kwargs.pop("tags", None), "tags")
    notes = _validate_optional_str(kwargs.pop("notes", None), "notes")
    data_type = kwargs.pop("data_type", None)
    title = _validate_optional_str(kwargs.pop("title", None), "title")

    default_url = _default_artifact_url(validated_parent)
    payload, metadata = _process_artifact_payload(title, kwargs, default_url)

    if kwargs:
        raise TypeError(
            f"create_artifact() got unexpected keyword arguments: {sorted(kwargs.keys())}"
        )

    artifact_proto = artifact_pb2.Artifact(
        url=_build_legacy_url_proto(metadata),
        lifecycle_phase=_map_lifecycle_phase(lifecycle_phase),
        mime_type=mime_type,
        acls=acls,
        tags=tags,
        notes=notes,
        payload=payload,
    )
    if data_type is not None:
        artifact_proto.data_type = _validate_data_type(data_type)

    request = experiment_state_service_pb2.CreateArtifactRequest(
        parent=validated_parent,
        artifact=artifact_proto,
    )
    return Artifact(stub.create_artifact(request, timeout=timeout))


def list_artifacts(
    stub: experiment_state_api.ExperimentStateGRpcApi,
    parent_resource_name: str,
    *,
    filter_query: str | None = None,
    strongly_consistent: bool = False,
    page_size: int = 100,
    page_token: str | None = None,
    timeout: float | None = None,
) -> tuple[list[artifact_pb2.Artifact], str]:
    """Lists artifacts for the given parent resource (experiment or work unit).

    Args:
        stub: The Experiment State Server gRPC API client.
        parent_resource_name: Parent resource name (`experiments/{xid}` or
            `experiments/{xid}/workUnits/{wid}`).
        filter_query: Optional AIP-160 filter expression.
        strongly_consistent: If True, uses strongly consistent `list_artifacts`;
            otherwise uses eventually consistent `search_artifacts` (<15s
            staleness, lower latency and database load).
        page_size: Maximum number of artifacts to return per page.
        page_token: Optional pagination token from a previous call.
        timeout: Optional gRPC deadline in seconds forwarded to the stub.

    Returns:
        A tuple `(artifacts, next_page_token)` where `artifacts` is a list of
        `artifact_pb2.Artifact` messages and `next_page_token` is the token for
        the next page (empty string when there are no further pages).

    Raises:
        TypeError: If `parent_resource_name`, `filter_query`, `page_token`, or
            `page_size` has an invalid type.
        ValueError: If `parent_resource_name` is empty, contains whitespace,
            non-printable characters, URL delimiters (`\\`, `@`, `?`, `#`), or
            invalid path segments, if `filter_query` or `page_token` is not
            valid UTF-8, or if `page_size` is negative or exceeds the int32
            maximum.
        grpc.RpcError: If the underlying Experiment State Server RPC fails.
    """
    validated_parent = _validate_resource_name(parent_resource_name, "parent_resource_name")
    validated_filter = _validate_optional_str(filter_query, "filter_query")
    validated_token = _validate_optional_str(page_token, "page_token")
    validated_page_size = _validate_page_size(page_size)
    request = experiment_state_service_pb2.ListArtifactsRequest(
        parent=validated_parent,
        filter=validated_filter,
        page_token=validated_token,
        page_size=validated_page_size,
    )
    response = (
        stub.list_artifacts(request, timeout=timeout)
        if strongly_consistent
        else stub.search_artifacts(request, timeout=timeout)
    )
    return list(response.artifacts), response.next_page_token


def delete_artifact(
    stub: experiment_state_api.ExperimentStateGRpcApi,
    artifact_name: str,
    *,
    timeout: float | None = None,
) -> None:
    """Deletes an artifact.

    Args:
        stub: The Experiment State Server gRPC API client.
        artifact_name: Resource name of the artifact (`artifacts/{aid}`).
        timeout: Optional gRPC deadline in seconds forwarded to the stub.

    Raises:
        TypeError: If `artifact_name` is not a `str`.
        ValueError: If `artifact_name` is empty, contains whitespace,
            non-printable characters, URL delimiters (`\\`, `@`, `?`, `#`), or
            invalid path segments.
        grpc.RpcError: If the underlying Experiment State Server RPC fails.
    """
    validated_name = _validate_resource_name(artifact_name, "artifact_name")
    stub.delete_artifact(
        experiment_state_service_pb2.DeleteArtifactRequest(name=validated_name),
        timeout=timeout,
    )

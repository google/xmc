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

# pylint: disable=too-many-lines  # mixes Artifact model wrapper, legacy metadata/payload translation, field validation and gRPC CRUD APIs; TODO: review SRP/DRY and split by responsibility

"""Artifact CRUD helpers and protobuf wrapper for XManager on Cloud."""

from __future__ import annotations

import os
from collections.abc import Iterable, Mapping
from types import MappingProxyType
from typing import Any
from urllib import parse as urllib_parse

from google.api import field_behavior_pb2
from google.protobuf import field_mask_pb2, message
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
_LEGACY_ADDITIONAL_INFO_KEYS: frozenset[str] = frozenset({"title", "text", "code_block"})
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


def get_xmanager_ui_url() -> str:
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
    ui_url = get_xmanager_ui_url()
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

    @property
    def additional_info(self) -> artifact_pb2.Artifact.AdditionalInfo | None:
        """Returns the deprecated `additional_info` field if present."""
        if self._proto.HasField("additional_info"):
            return self._proto.additional_info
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


def _extract_url_str(value: Any, field_name: str = "url") -> str:
    """Extracts a validated UTF-8 URL string from a `url_pb2.Url` proto or `str`."""
    if isinstance(value, url_pb2.Url):
        return value.url
    if not isinstance(value, str):
        raise TypeError(f"{field_name} must be a str or Url proto, got {type(value).__name__}")
    return _validate_utf8_str(value, field_name)


def _parse_legacy_additional_info(additional_info_input: Any) -> tuple[str, str, str]:
    """Validates and unpacks legacy `additional_info` into `(title, text, code_block)`."""
    if isinstance(additional_info_input, artifact_pb2.Artifact.AdditionalInfo):
        content_type = additional_info_input.WhichOneof("content")
        return (
            additional_info_input.title,
            additional_info_input.text if content_type == "text" else "",
            additional_info_input.code_block if content_type == "code_block" else "",
        )
    if not isinstance(additional_info_input, dict):
        raise TypeError(
            "additional_info must be a dict or Artifact.AdditionalInfo, "
            f"got {type(additional_info_input).__name__}"
        )
    validated: dict[str, str] = {}
    for key, value in additional_info_input.items():
        if not isinstance(key, str):
            raise TypeError(f"additional_info keys must be strings, got {type(key).__name__}")
        if key not in _LEGACY_ADDITIONAL_INFO_KEYS:
            raise ValueError("Unsupported field for legacy additional_info.")
        validated[key] = _validate_utf8_str(value, f"additional_info.{key}")
    return (validated.get("title", ""), validated.get("text", ""), validated.get("code_block", ""))


def _convert_legacy_additional_info(
    title: str,
    parsed_ai: tuple[str, str, str],
    kwargs: dict[str, Any],
    legacy_url: str | None,
) -> str:
    """Converts parsed legacy `additional_info` into strongly-typed payload kwargs in place."""
    ai_title, ai_text, ai_code_block = parsed_ai
    resolved_title = title or ai_title
    if ai_text and ai_code_block:
        raise ValueError("legacy additional_info cannot specify both text and code_block")
    if ai_text:
        kwargs["text"] = ai_text
        return resolved_title
    if ai_code_block:
        kwargs["code_source"] = ai_code_block
        if legacy_url is not None:
            kwargs["url"] = legacy_url
        return resolved_title
    raise ValueError("legacy additional_info must contain text or code_block")


def _pop_legacy_additional_info(kwargs: dict[str, Any]) -> tuple[str, str, str] | None:
    """Pops and parses optional legacy `additional_info` from `kwargs`."""
    additional_info_input = kwargs.pop("additional_info", None)
    if additional_info_input is None:
        return None
    return _parse_legacy_additional_info(additional_info_input)


def _extract_initial_payload_args(
    payload_key: str,
    proto_class: type[message.Message],
    value: Any,
    writable_fields: Mapping[str, bool],
) -> dict[str, Any]:
    """Validates and converts a payload argument (dict, `Url`, or string) into proto args."""
    if isinstance(value, dict):
        return _validate_payload_dict_args(payload_key, value, writable_fields)
    field_name = _PRIMITIVE_PAYLOAD_FIELDS.get(proto_class.__name__)
    if field_name is None:
        raise ValueError(f"{payload_key} payload must be a dictionary, got {type(value).__name__}")
    if field_name == "url":
        if isinstance(value, url_pb2.Url):
            args: dict[str, Any] = {"url": value.url}
            if value.display_name:
                args["display_name"] = value.display_name
            if value.icon:
                args["icon"] = value.icon
            return args
        return {field_name: _extract_url_str(value, payload_key)}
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
        passed_url = _extract_url_str(kwargs.pop("url"), "url")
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


def _extract_legacy_additional_info(
    payload_proto: message.Message,
) -> artifact_pb2.Artifact.AdditionalInfo | None:
    """Extracts deprecated `AdditionalInfo` from `payload_proto` for backward compatibility."""
    resolved_title = getattr(payload_proto, "title", "")
    text_val = getattr(payload_proto, "text", "")
    if text_val:
        return artifact_pb2.Artifact.AdditionalInfo(text=text_val, title=resolved_title)
    code_block_val = getattr(payload_proto, "code_block", "")
    if code_block_val:
        return artifact_pb2.Artifact.AdditionalInfo(code_block=code_block_val, title=resolved_title)
    return None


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


def _resolve_payload_key(
    title: str,
    kwargs: dict[str, Any],
    parsed_additional_info: tuple[str, str, str] | None,
) -> tuple[str, str]:
    """Resolves the single payload key and effective title, converting legacy `additional_info`."""
    legacy_url: str | None = None
    if parsed_additional_info is not None and parsed_additional_info[2] and "url" in kwargs:
        legacy_url = _extract_url_str(kwargs.pop("url"), "url")
    present_keys = _count_present_payload_keys(_PAYLOAD_KEYS, kwargs)
    if len(present_keys) > 1:
        raise ValueError(
            f"Only one artifact payload type can be specified. Found: {sorted(present_keys)}"
        )
    if parsed_additional_info is not None and present_keys:
        raise ValueError(
            "Cannot specify both legacy 'additional_info' and new payload "
            f"arguments ({sorted(present_keys)})."
        )
    if parsed_additional_info is not None:
        title = _convert_legacy_additional_info(title, parsed_additional_info, kwargs, legacy_url)
        present_keys = _count_present_payload_keys(_PAYLOAD_KEYS, kwargs)
    if not present_keys:
        raise ValueError(
            "Could not determine artifact payload type. "
            f"Must provide one of: {sorted(_PAYLOAD_KEYS)} "
            "or a legacy 'additional_info' containing text/code_block."
        )
    return next(iter(present_keys)), title


def _process_artifact_payload(
    title: str,
    kwargs: dict[str, Any],
    default_url: str,
    parsed_additional_info: tuple[str, str, str] | None = None,
) -> tuple[
    artifact_pb2.ArtifactPayload,
    artifact_pb2.Artifact.AdditionalInfo | None,
    url_pb2.Url | None,
]:
    """Validates and builds the artifact payload, legacy `AdditionalInfo`, and top-level `Url`."""
    payload_key, resolved_title = _resolve_payload_key(title, kwargs, parsed_additional_info)
    raw_url = kwargs.get("url") if payload_key == "url" else None
    priority = raw_url.priority if isinstance(raw_url, url_pb2.Url) else 0
    field_desc = _PAYLOAD_ONEOF_FIELDS[payload_key]
    payload_proto = _build_payload_proto(payload_key, field_desc, resolved_title, kwargs)
    payload_kwargs: dict[str, Any] = {payload_key: payload_proto}
    payload = artifact_pb2.ArtifactPayload(**payload_kwargs)
    additional_info = _extract_legacy_additional_info(payload_proto)
    metadata = _extract_metadata(payload_key, payload_proto, field_desc, default_url)
    legacy_url = _build_legacy_url_proto(metadata, priority=priority) if metadata["url"] else None
    return payload, additional_info, legacy_url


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


def _build_legacy_url_proto(metadata: dict[str, str], priority: int = 0) -> url_pb2.Url:
    """Constructs the top-level `url_pb2.Url` proto from metadata."""
    return url_pb2.Url(
        url=metadata["url"],
        display_name=metadata["display_name"],
        icon=metadata["icon"],
        priority=priority,
    )


def _extract_create_metadata(kwargs: dict[str, Any]) -> dict[str, Any]:
    """Pops and validates artifact metadata fields for `create_artifact`."""
    fields: dict[str, Any] = {
        "lifecycle_phase": _map_lifecycle_phase(kwargs.pop("lifecycle_phase", "INPUT")),
        "mime_type": _validate_optional_str(kwargs.pop("mime_type", None), "mime_type"),
        "acls": _validate_optional_acls(kwargs.pop("acls", None)),
        "tags": _validate_optional_str_sequence(kwargs.pop("tags", None), "tags"),
        "notes": _validate_optional_str(kwargs.pop("notes", None), "notes"),
    }
    data_type = kwargs.pop("data_type", None)
    if data_type is not None:
        fields["data_type"] = _validate_data_type(data_type)
    return fields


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
            one typed payload argument (`text`, `url` as `str`, `dict`, or
            `url_pb2.Url`, `code_source`, `managed_xprof`, `chart`, or legacy
            `additional_info` as `dict | Artifact.AdditionalInfo | None`, where
            `None` is ignored and passing it alone raises `ValueError`) plus
            optional writable sub-fields of that payload (such as
            `display_name`, `icon`, `description`, `code_url`, or sibling `url`
            for `code_source`). Standalone `url=url_pb2.Url(...)` preserves
            `url`, `display_name`, `icon`, and `priority` on `Artifact.url`
            (with `display_name`/`icon` overridable via kwargs), whereas sibling
            `url=url_pb2.Url(...)` for `code_source` or legacy `code_block` uses
            only `.url` as `code_url` (dropping `display_name`, `icon`, and
            `priority`). `OUTPUT_ONLY` payload fields are rejected.

    Returns:
        An `Artifact` wrapper around the created protobuf message.

    Raises:
        TypeError: If `parent_resource_name`, `mime_type`, `acls`, `notes`,
            `title`, `tags`, `lifecycle_phase`, `data_type`, `additional_info`,
            a payload dict key, or a payload field has an invalid type, or if
            unexpected keyword arguments are provided.
        ValueError: If `parent_resource_name` is empty, contains whitespace,
            non-printable characters, URL delimiters (`\\`, `@`, `?`, `#`), or
            invalid path segments, if string arguments are not valid UTF-8, if
            payload or legacy `additional_info` arguments are missing,
            ambiguous, unsupported/`OUTPUT_ONLY`, or invalid, if
            `lifecycle_phase` or `data_type` is an unrecognized enum value, or
            if `XMANAGER_UI_URL` is malformed.
        grpc.RpcError: If the underlying Experiment State Server RPC fails.
    """
    validated_parent = _validate_resource_name(parent_resource_name, "parent_resource_name")
    metadata_fields = _extract_create_metadata(kwargs)
    title = _validate_optional_str(kwargs.pop("title", None), "title")
    parsed_ai = _pop_legacy_additional_info(kwargs)
    default_url = _default_artifact_url(validated_parent)
    payload, additional_info, legacy_url = _process_artifact_payload(
        title, kwargs, default_url, parsed_ai
    )
    if kwargs:
        raise TypeError(
            f"create_artifact() got unexpected keyword arguments: {sorted(kwargs.keys())}"
        )
    artifact_proto = artifact_pb2.Artifact(
        url=legacy_url,
        payload=payload,
        additional_info=additional_info,
        **metadata_fields,
    )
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


def _collect_metadata_update_fields(kwargs: dict[str, Any]) -> tuple[dict[str, Any], list[str]]:
    """Extracts and validates mutable metadata fields into update args and mask paths."""
    update_kwargs: dict[str, Any] = {}
    paths: list[str] = []
    validators: tuple[tuple[str, Any], ...] = (
        ("lifecycle_phase", _map_lifecycle_phase),
        ("data_type", _validate_data_type),
        ("mime_type", lambda v: _validate_utf8_str(v, "mime_type")),
        ("acls", _validate_optional_acls),
        ("tags", lambda v: _validate_str_sequence(v, "tags")),
        ("notes", lambda v: _validate_utf8_str(v, "notes")),
    )
    for field_name, validate in validators:
        value = kwargs.pop(field_name, None)
        if value is not None:
            update_kwargs[field_name] = validate(value)
            paths.append(field_name)
    return update_kwargs, paths


def _extract_legacy_url_for_update(
    kwargs: dict[str, Any], has_legacy_code_block: bool
) -> url_pb2.Url | None:
    """Extracts a standalone legacy `url_pb2.Url` when it is not a `code_source` sibling."""
    url_val = kwargs.get("url")
    if not isinstance(url_val, url_pb2.Url):
        return None
    if "code_source" in kwargs or has_legacy_code_block:
        return None
    if not url_val.url:
        raise ValueError("url is required for url artifact")
    return kwargs.pop("url")


def _default_update_url(artifact_resource_name: str) -> str:
    """Computes the fallback UI URL for an update when a parent prefix is present."""
    if "/artifacts/" not in artifact_resource_name:
        return ""
    parent_resource_name = artifact_resource_name.split("/artifacts/", maxsplit=1)[0]
    return _default_artifact_url(parent_resource_name)


def _apply_payload_update(
    validated_name: str,
    kwargs: dict[str, Any],
    parsed_ai: tuple[str, str, str] | None,
    update_kwargs: dict[str, Any],
    paths: list[str],
) -> None:
    """Applies typed payload or legacy `additional_info` updates into `update_kwargs` and `paths`."""
    if not _PAYLOAD_KEYS.intersection(kwargs.keys()) and parsed_ai is None:
        return
    title = _validate_optional_str(kwargs.pop("title", None), "title")
    default_url = _default_update_url(validated_name)
    payload, additional_info, legacy_url = _process_artifact_payload(
        title, kwargs, default_url, parsed_ai
    )
    update_kwargs["payload"] = payload
    paths.append("payload")
    if legacy_url is not None:
        update_kwargs["url"] = legacy_url
        paths.append("url")
    if additional_info is not None:
        update_kwargs["additional_info"] = additional_info
        paths.append("additional_info")


def update_artifact(
    stub: experiment_state_api.ExperimentStateGRpcApi,
    artifact_resource_name: str,
    *,
    timeout: float | None = None,
    **kwargs: Any,
) -> Artifact:
    """Updates an artifact in the Experiment State Service database.

    Args:
        stub: The Experiment State Server gRPC API client.
        artifact_resource_name: Canonical `artifacts/{aid}` name (current ESS
            `UpdateArtifact` rejects parent-qualified names; legacy
            `experiments/{xid}/.../artifacts/{aid}` names are forwarded
            unchanged and resolve a fallback UI URL on payload updates for
            older/compatible servers).
        timeout: Optional gRPC deadline in seconds forwarded to the stub.
        **kwargs: Metadata (`lifecycle_phase`, `mime_type`, `acls` as
            `XidAcls | None`, `tags`, `notes`, `data_type`), `url`, typed
            payload (`text`, `url`, `code_source`, `managed_xprof`, `chart`)
            with writable sub-fields, legacy `additional_info` (`dict |
            Artifact.AdditionalInfo | None`), and `title` (requires a payload
            or `additional_info`; applied to `text`/`code_source`/`chart`,
            ignored for `url` (`str`/`dict`) and `managed_xprof`, rejected with
            standalone `url_pb2.Url`). `None` metadata fields (including
            `lifecycle_phase=None`) and `additional_info=None` are omitted from
            `update_mask`; falsy values (`""`, `[]`, `0`) are included (current
            ESS `MergeArtifacts` rejects wire-empty `tags=[]`). Top-level
            `Artifact.priority` is only settable via standalone
            `url=url_pb2.Url(priority=...)`. Standalone `url=url_pb2.Url(...)`
            updates only `artifact.url` (preserving `priority`, leaving
            `payload` untouched, rejecting empty `.url` and sibling
            `display_name`/`icon`/`title`; pairs with non-`code_source`
            payloads); `url=str|dict` replaces `payload.url` and `artifact.url`;
            sibling `url=url_pb2.Url(...)` on `code_source`/legacy `code_block`
            uses only `.url` as `code_url` (dropping `display_name`/`icon`/
            `priority`). `OUTPUT_ONLY` payload fields are rejected.

    Returns:
        An `Artifact` wrapper around the updated protobuf message.

    Raises:
        TypeError: If `artifact_resource_name`, any metadata field, payload
            argument, or `additional_info` has an invalid type, or if
            unexpected keyword arguments (including orphan `title` or
            `display_name`/`icon`/`title` with standalone `url_pb2.Url`) are
            provided.
        ValueError: If `artifact_resource_name` is empty, contains whitespace,
            non-printable characters, URL delimiters (`\\`, `@`, `?`, `#`), or
            invalid path segments, if no updatable fields are specified, if
            string arguments are not valid UTF-8, if standalone `url_pb2.Url`
            has an empty `url`, if payload, `additional_info`,
            `lifecycle_phase`, or `data_type` values are invalid, or if
            `XMANAGER_UI_URL` is malformed when resolving a legacy
            parent-qualified artifact's default URL.
        grpc.RpcError: If the underlying Experiment State Server RPC fails.
    """
    validated_name = _validate_resource_name(artifact_resource_name, "artifact_resource_name")
    update_kwargs, paths = _collect_metadata_update_fields(kwargs)
    parsed_ai = _pop_legacy_additional_info(kwargs)
    url_legacy = _extract_legacy_url_for_update(kwargs, bool(parsed_ai and parsed_ai[2]))
    _apply_payload_update(validated_name, kwargs, parsed_ai, update_kwargs, paths)
    if kwargs:
        raise TypeError(
            f"update_artifact() got unexpected keyword arguments: {sorted(kwargs.keys())}"
        )
    if url_legacy is not None:
        update_kwargs["url"] = url_legacy
        if "url" not in paths:
            paths.append("url")
    if not paths:
        raise ValueError("At least one field must be specified for update.")
    request = experiment_state_service_pb2.UpdateArtifactRequest(
        artifact=artifact_pb2.Artifact(name=validated_name, **update_kwargs),
        update_mask=field_mask_pb2.FieldMask(paths=paths),
    )
    return Artifact(stub.update_artifact(request, timeout=timeout))

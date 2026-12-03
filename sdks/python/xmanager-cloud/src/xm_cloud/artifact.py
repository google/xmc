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

"""Artifact management logic for XManager on Cloud."""

from __future__ import annotations

import os
from collections.abc import Sequence
from types import MappingProxyType
from typing import Any
from urllib import parse as urllib_parse

from google.protobuf import field_mask_pb2, message
from xmanager_cloud.experiment_state_server import experiment_state_api
from xmanager_cloud.experiment_state_server.proto import (
    api_pb2 as experiment_state_service_pb2,
    artifact_pb2,
    url_pb2,
)

_PRIMITIVE_PAYLOAD_FIELDS: dict[str, str] = {
    "TextArtifact": "text",
    "UrlArtifact": "url",
    "CodeSourceArtifact": "code_block",
}

_REQUIRED_PAYLOAD_FIELDS: dict[str, tuple[str, str]] = {
    "text": ("text", "text is required for text artifact"),
    "code_source": ("code_block", "code_block is required for code source artifact"),
    "url": ("url", "url is required for url artifact"),
}

_LIFECYCLE_PHASE_PREFIX = "LIFECYCLE_PHASE_"
_ARTIFACT_SUFFIX = "_artifact"
_MAX_INT32 = (1 << 31) - 1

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


def _get_xmanager_ui_url() -> str:
    """Returns the validated XManager UI base URL, or an empty string if unset.

    Returns:
        Normalized base URL without a trailing slash, or `""` when
        `XMANAGER_UI_URL` is unset or empty.

    Raises:
        ValueError: If `XMANAGER_UI_URL` contains unsafe characters, a
            disallowed scheme, credentials, a query string, or a fragment.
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
        """Returns the integer artifact ID parsed from the resource name.

        Raises:
            ValueError: If the artifact name is empty or its trailing segment
                is not an integer.
        """
        if not self._proto.name:
            raise ValueError("Artifact name is empty.")
        return int(self._proto.name.split("/")[-1])

    @property
    def type(self) -> str:
        """Returns the name of the active field in the payload oneof."""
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
        active_type = self._proto.payload.WhichOneof("type")

        if active_type is not None and active_type == name:
            return getattr(self._proto.payload, active_type)

        if name.endswith(_ARTIFACT_SUFFIX):
            payload_type = name[: -len(_ARTIFACT_SUFFIX)]
            if payload_type in _PAYLOAD_KEYS:
                if active_type == payload_type:
                    return getattr(self._proto.payload, active_type)
                return None

        if name in _PAYLOAD_KEYS:
            return None

        raise AttributeError(f"'{self.__class__.__name__}' object has no attribute '{name}'")


def _extract_url_str(value: Any) -> str:
    """Extracts a URL string from a `url_pb2.Url`-like object or plain value."""
    return value.url if hasattr(value, "url") else value


def _has_legacy_code_block(additional_info_input: Any) -> bool:
    """Returns whether `additional_info_input` specifies a non-empty `code_block`."""
    if isinstance(additional_info_input, dict):
        return bool(additional_info_input.get("code_block"))
    if isinstance(additional_info_input, artifact_pb2.Artifact.AdditionalInfo):
        return additional_info_input.WhichOneof("content") == "code_block"
    raise TypeError(
        "additional_info must be a dict or Artifact.AdditionalInfo, "
        f"got {type(additional_info_input).__name__}"
    )


def _convert_legacy_additional_info(
    title: str,
    additional_info_input: dict[str, Any] | artifact_pb2.Artifact.AdditionalInfo,
    kwargs: dict[str, Any],
    legacy_url: Any | None,
) -> str:
    """Converts legacy `additional_info` into strongly-typed payload kwargs in place."""
    if isinstance(additional_info_input, dict):
        additional_info_title = additional_info_input.get("title", "")
        additional_info_text = additional_info_input.get("text", "")
        additional_info_code_block = additional_info_input.get("code_block", "")
    elif isinstance(additional_info_input, artifact_pb2.Artifact.AdditionalInfo):
        additional_info_title = additional_info_input.title
        content_type = additional_info_input.WhichOneof("content")
        additional_info_text = additional_info_input.text if content_type == "text" else ""
        additional_info_code_block = (
            additional_info_input.code_block if content_type == "code_block" else ""
        )
    else:
        raise TypeError(
            "additional_info must be a dict or Artifact.AdditionalInfo, "
            f"got {type(additional_info_input).__name__}"
        )

    resolved_title = title or additional_info_title
    if additional_info_text and additional_info_code_block:
        raise ValueError("legacy additional_info cannot specify both text and code_block")
    if additional_info_text:
        kwargs["text"] = additional_info_text
        return resolved_title
    if additional_info_code_block:
        kwargs["code_source"] = additional_info_code_block
        if legacy_url:
            kwargs["url"] = legacy_url
        return resolved_title
    raise ValueError("legacy additional_info must contain text or code_block")


def _extract_initial_payload_args(
    payload_key: str, proto_class: type[message.Message], value: Any
) -> dict[str, Any]:
    """Converts a payload argument (dict or primitive value) into proto constructor args."""
    if isinstance(value, dict):
        return dict(value)
    field_name = _PRIMITIVE_PAYLOAD_FIELDS.get(proto_class.__name__)
    if field_name is None:
        raise ValueError(f"{payload_key} payload must be a dictionary, got {type(value)}")
    if field_name == "url":
        if isinstance(value, url_pb2.Url):
            args: dict[str, Any] = {"url": value.url}
            if value.display_name:
                args["display_name"] = value.display_name
            if value.icon:
                args["icon"] = value.icon
            return args
        return {field_name: _extract_url_str(value)}
    return {field_name: value}


def _build_payload_proto(
    payload_key: str,
    field_desc: Any,
    title: str,
    kwargs: dict[str, Any],
) -> message.Message:
    """Builds the strongly-typed payload protobuf message for `payload_key`."""
    proto_class = getattr(artifact_pb2, field_desc.message_type.name)
    args = _extract_initial_payload_args(payload_key, proto_class, kwargs.pop(payload_key))

    # Sibling `url` maps to `code_url` for code_source artifacts.
    if payload_key == "code_source" and "url" in kwargs:
        passed_url = _extract_url_str(kwargs.pop("url"))
        if not args.get("code_url"):
            args["code_url"] = passed_url

    for field in field_desc.message_type.fields:
        if field.name in kwargs:
            args[field.name] = kwargs.pop(field.name)
        if field.name == "title" and "title" not in args and title:
            args["title"] = title

    required = _REQUIRED_PAYLOAD_FIELDS.get(payload_key)
    if required is not None:
        required_field, error_message = required
        if not args.get(required_field):
            raise ValueError(error_message)

    return proto_class(**args)


def _extract_legacy_additional_info(
    payload_proto: message.Message, title: str
) -> artifact_pb2.Artifact.AdditionalInfo | None:
    """Extracts deprecated `AdditionalInfo` from `payload_proto` for backward compatibility."""
    resolved_title = getattr(payload_proto, "title", "") or title
    additional_info_args: dict[str, str] = {"title": resolved_title} if resolved_title else {}

    text_val = getattr(payload_proto, "text", "")
    if text_val:
        return artifact_pb2.Artifact.AdditionalInfo(text=text_val, **additional_info_args)
    code_block_val = getattr(payload_proto, "code_block", "")
    if code_block_val:
        return artifact_pb2.Artifact.AdditionalInfo(
            code_block=code_block_val, **additional_info_args
        )
    return None


def _extract_metadata(
    payload_key: str,
    payload_proto: message.Message,
    field_desc: Any,
    default_url: str,
) -> dict[str, str]:
    """Extracts legacy URL metadata (`url`, `display_name`, `icon`) from `payload_proto`."""
    metadata: dict[str, str] = {
        "url": default_url,
        "display_name": "",
        "icon": "",
    }
    for field in field_desc.message_type.fields:
        if field.name == "url" or field.name.endswith("_url"):
            url_val = getattr(payload_proto, field.name, "")
            if url_val:
                metadata["url"] = url_val
                break

    if payload_key in ("url", "managed_xprof"):
        display_name = getattr(payload_proto, "display_name", "")
        if display_name:
            metadata["display_name"] = display_name
    if payload_key == "url":
        icon = getattr(payload_proto, "icon", "")
        if icon:
            metadata["icon"] = icon

    return metadata


def _count_present_payload_keys(payload_keys: frozenset[str], kwargs: dict[str, Any]) -> set[str]:
    """Returns the effective set of payload keys present in `kwargs`."""
    present_keys = set(payload_keys.intersection(kwargs.keys()))
    if "code_source" in present_keys and "url" in kwargs:
        return present_keys - {"url"}
    return present_keys


def _process_artifact_payload(
    title: str,
    kwargs: dict[str, Any],
    default_url: str,
    additional_info_input: dict[str, Any] | artifact_pb2.Artifact.AdditionalInfo | None = None,
) -> tuple[
    artifact_pb2.ArtifactPayload,
    artifact_pb2.Artifact.AdditionalInfo | None,
    dict[str, str],
]:
    """Validates and builds the artifact payload, legacy `AdditionalInfo`, and URL metadata."""
    legacy_url: Any | None = None
    if (
        additional_info_input is not None
        and _has_legacy_code_block(additional_info_input)
        and "url" in kwargs
    ):
        legacy_url = kwargs.pop("url")

    present_keys = _count_present_payload_keys(_PAYLOAD_KEYS, kwargs)

    if len(present_keys) > 1:
        raise ValueError(
            f"Only one artifact payload type can be specified. Found: {sorted(present_keys)}"
        )
    if additional_info_input is not None and present_keys:
        raise ValueError(
            "Cannot specify both legacy 'additional_info' and new payload "
            f"arguments ({sorted(present_keys)})."
        )

    if additional_info_input is not None:
        title = _convert_legacy_additional_info(title, additional_info_input, kwargs, legacy_url)
        present_keys = _count_present_payload_keys(_PAYLOAD_KEYS, kwargs)

    if not present_keys:
        raise ValueError(
            "Could not determine artifact payload type. "
            f"Must provide one of: {sorted(_PAYLOAD_KEYS)} "
            "or a legacy 'additional_info' containing text/code_block."
        )

    payload_key = next(iter(present_keys))
    field_desc = _PAYLOAD_ONEOF_FIELDS[payload_key]
    payload_proto = _build_payload_proto(payload_key, field_desc, title, kwargs)
    payload_kwargs: dict[str, Any] = {payload_key: payload_proto}
    payload = artifact_pb2.ArtifactPayload(**payload_kwargs)

    additional_info = _extract_legacy_additional_info(payload_proto, title)
    fallback_url = _extract_url_str(legacy_url) if legacy_url is not None else default_url
    metadata = _extract_metadata(payload_key, payload_proto, field_desc, fallback_url)
    return payload, additional_info, metadata


def _map_lifecycle_phase(
    lifecycle_phase: str | int | None,
) -> artifact_pb2.Artifact.LifecyclePhase:
    """Maps a lifecycle phase string, integer, or `None` to the proto enum value."""
    if lifecycle_phase is None:
        return artifact_pb2.Artifact.LifecyclePhase.INPUT
    if isinstance(lifecycle_phase, bool):
        raise TypeError(f"Invalid lifecycle_phase type: {type(lifecycle_phase)}")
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
        raise ValueError(f"Invalid lifecycle_phase: {lifecycle_phase!r}")
    if isinstance(lifecycle_phase, int):
        if lifecycle_phase not in _LIFECYCLE_PHASE_VALUES:
            raise ValueError(f"Invalid lifecycle_phase: {lifecycle_phase!r}")
        return lifecycle_phase
    raise TypeError(f"Invalid lifecycle_phase type: {type(lifecycle_phase)}")


def _validate_data_type(data_type: Any) -> int:
    """Validates a deprecated `Artifact.DataType` enum value."""
    if isinstance(data_type, bool) or not isinstance(data_type, int):
        raise TypeError(f"Invalid data_type type: {type(data_type)}")
    if data_type not in _DATA_TYPE_VALUES:
        raise ValueError(f"Invalid data_type: {data_type!r}")
    return data_type


def _validate_page_size(page_size: Any) -> int:
    """Validates `page_size` is a non-negative 32-bit integer (and not a `bool`)."""
    if isinstance(page_size, bool) or not isinstance(page_size, int):
        raise TypeError(f"Invalid page_size type: {type(page_size)}")
    if page_size < 0 or page_size > _MAX_INT32:
        raise ValueError(f"Invalid page_size: {page_size!r} (must be between 0 and {_MAX_INT32})")
    return page_size


def _build_legacy_url_proto(metadata: dict[str, str]) -> url_pb2.Url:
    """Constructs the deprecated top-level `url_pb2.Url` proto from metadata."""
    url_proto = url_pb2.Url(url=metadata["url"])
    if metadata["display_name"]:
        url_proto.display_name = metadata["display_name"]
    if metadata["icon"]:
        url_proto.icon = metadata["icon"]
    return url_proto


def create_artifact(
    stub: experiment_state_api.ExperimentStateGRpcApi,
    parent_resource_name: str,
    **kwargs: Any,
) -> Artifact:
    """Creates an artifact for the given parent resource (experiment or work unit).

    Args:
        stub: The Experiment State Server gRPC API client.
        parent_resource_name: Parent resource name (`experiments/{xid}` or
            `experiments/{xid}/workUnits/{wid}`).
        **kwargs: Artifact metadata (`lifecycle_phase`, `mime_type`, `acls`,
            `tags`, `notes`, `data_type`, `title`) and exactly one payload
            argument (such as `text`, `url`, `code_source`, `managed_xprof`,
            `chart`, or legacy `additional_info`).

    Returns:
        An `Artifact` wrapper around the created protobuf message.

    Raises:
        TypeError: If unexpected keyword arguments or an invalid
            `lifecycle_phase`, `data_type`, or `additional_info` type is
            provided.
        ValueError: If payload arguments are missing, ambiguous, or invalid, if
            `lifecycle_phase` or `data_type` is an unrecognized enum value, or
            if `XMANAGER_UI_URL` is malformed.
    """
    lifecycle_phase = kwargs.pop("lifecycle_phase", "INPUT")
    mime_type = kwargs.pop("mime_type", None)
    acls = kwargs.pop("acls", None)
    tags = kwargs.pop("tags", None)
    notes = kwargs.pop("notes", None)
    data_type = kwargs.pop("data_type", None)
    title = kwargs.pop("title", "")
    additional_info_input = kwargs.pop("additional_info", None)

    default_url = _default_artifact_url(parent_resource_name)
    payload, additional_info, metadata = _process_artifact_payload(
        title, kwargs, default_url, additional_info_input
    )

    if kwargs:
        raise TypeError(
            f"create_artifact() got unexpected keyword arguments: {sorted(kwargs.keys())}"
        )

    artifact_proto = artifact_pb2.Artifact(
        url=_build_legacy_url_proto(metadata),
        lifecycle_phase=_map_lifecycle_phase(lifecycle_phase),
        mime_type=mime_type or "",
        acls=acls,
        tags=tags,
        notes=notes or "",
        payload=payload,
    )
    if data_type is not None:
        artifact_proto.data_type = _validate_data_type(data_type)
    if additional_info is not None:
        artifact_proto.additional_info.CopyFrom(additional_info)

    request = experiment_state_service_pb2.CreateArtifactRequest(
        parent=parent_resource_name,
        artifact=artifact_proto,
    )
    return Artifact(stub.create_artifact(request))


def list_artifacts(
    stub: experiment_state_api.ExperimentStateGRpcApi,
    parent_resource_name: str,
    *,
    filter_query: str | None = None,
    strongly_consistent: bool = False,
    page_size: int = 100,
    page_token: str | None = None,
) -> tuple[Sequence[artifact_pb2.Artifact], str | None]:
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

    Returns:
        A tuple `(artifacts, next_page_token)` where `artifacts` is a list of
        `artifact_pb2.Artifact` messages and `next_page_token` is the token for
        the next page.

    Raises:
        TypeError: If `page_size` is a `bool` or not an `int`.
        ValueError: If `page_size` is negative or exceeds the int32 maximum.
    """
    validated_page_size = _validate_page_size(page_size)
    request = experiment_state_service_pb2.ListArtifactsRequest(
        parent=parent_resource_name,
        filter=filter_query or "",
        page_token=page_token or "",
        page_size=validated_page_size,
    )
    response = (
        stub.list_artifacts(request) if strongly_consistent else stub.search_artifacts(request)
    )
    return list(response.artifacts), response.next_page_token


def delete_artifact(
    stub: experiment_state_api.ExperimentStateGRpcApi,
    artifact_name: str,
) -> None:
    """Deletes an artifact.

    Args:
        stub: The Experiment State Server gRPC API client.
        artifact_name: Resource name of the artifact (`artifacts/{aid}`).
    """
    stub.delete_artifact(experiment_state_service_pb2.DeleteArtifactRequest(name=artifact_name))


def _collect_common_update_fields(
    kwargs: dict[str, Any],
) -> tuple[dict[str, Any], list[str]]:
    """Extracts mutable common artifact fields from `kwargs` into update args and mask paths."""
    update_kwargs: dict[str, Any] = {}
    paths: list[str] = []

    lifecycle_phase = kwargs.pop("lifecycle_phase", None)
    if lifecycle_phase is not None:
        update_kwargs["lifecycle_phase"] = _map_lifecycle_phase(lifecycle_phase)
        paths.append("lifecycle_phase")

    data_type = kwargs.pop("data_type", None)
    if data_type is not None:
        update_kwargs["data_type"] = _validate_data_type(data_type)
        paths.append("data_type")

    for field_name in ("mime_type", "acls", "tags", "notes"):
        value = kwargs.pop(field_name, None)
        if value is not None:
            update_kwargs[field_name] = value
            paths.append(field_name)

    return update_kwargs, paths


def _extract_legacy_url_for_update(
    kwargs: dict[str, Any],
    additional_info_input: Any | None,
) -> url_pb2.Url | None:
    """Extracts a standalone legacy `url_pb2.Url` when it is not a `code_source` sibling."""
    url_val = kwargs.get("url")
    if not isinstance(url_val, url_pb2.Url):
        return None
    has_code_source = "code_source" in kwargs or (
        additional_info_input is not None and _has_legacy_code_block(additional_info_input)
    )
    if has_code_source:
        return None
    return kwargs.pop("url")


def _default_update_url(artifact_resource_name: str) -> str:
    """Computes the fallback UI URL for an update when a parent prefix is present."""
    if "/artifacts" not in artifact_resource_name:
        return ""
    parent_resource_name = artifact_resource_name.split("/artifacts")[0]
    return _default_artifact_url(parent_resource_name)


def update_artifact(
    stub: experiment_state_api.ExperimentStateGRpcApi,
    artifact_resource_name: str,
    **kwargs: Any,
) -> Artifact:
    """Updates an artifact in the Experiment State Service database.

    Args:
        stub: The Experiment State Server gRPC API client.
        artifact_resource_name: Resource name of the artifact to update
            (`artifacts/{aid}`, or legacy `experiments/{xid}/artifacts/{aid}`).
        **kwargs: Mutable fields to update (`lifecycle_phase`, `mime_type`,
            `acls`, `tags`, `notes`, `data_type`, `url`, `title`,
            `additional_info`, or a payload key).

    Returns:
        An `Artifact` wrapper around the updated protobuf message.

    Raises:
        TypeError: If unexpected keyword arguments (including `title` without a
            payload or `additional_info`) or an invalid `lifecycle_phase`,
            `data_type`, or `additional_info` type is provided.
        ValueError: If no updatable fields are specified, if payload,
            `lifecycle_phase`, or `data_type` values are invalid, or if
            `XMANAGER_UI_URL` is malformed.
    """
    update_kwargs, paths = _collect_common_update_fields(kwargs)
    additional_info_input = kwargs.pop("additional_info", None)
    url_legacy = _extract_legacy_url_for_update(kwargs, additional_info_input)

    has_payload_args = bool(_PAYLOAD_KEYS.intersection(kwargs.keys()))

    if has_payload_args or additional_info_input is not None:
        title = kwargs.pop("title", "")
        default_url = _default_update_url(artifact_resource_name)
        payload, additional_info, metadata = _process_artifact_payload(
            title, kwargs, default_url, additional_info_input
        )
        update_kwargs["payload"] = payload
        paths.append("payload")
        if metadata["url"]:
            update_kwargs["url"] = _build_legacy_url_proto(metadata)
            paths.append("url")
        if additional_info is not None:
            update_kwargs["additional_info"] = additional_info
            paths.append("additional_info")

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
        artifact=artifact_pb2.Artifact(name=artifact_resource_name, **update_kwargs),
        update_mask=field_mask_pb2.FieldMask(paths=paths),
    )
    return Artifact(stub.update_artifact(request))

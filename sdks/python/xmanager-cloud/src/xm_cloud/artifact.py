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

"""Artifact read/delete helpers and protobuf wrapper for XManager on Cloud."""

from __future__ import annotations

from typing import Any

from xmanager_cloud.experiment_state_server import experiment_state_api
from xmanager_cloud.experiment_state_server.proto import (
    api_pb2 as experiment_state_service_pb2,
    artifact_pb2,
)

_ARTIFACT_SUFFIX = "_artifact"
_MAX_INT32 = (1 << 31) - 1
_MAX_INT64 = (1 << 63) - 1
_MAX_INT64_DIGITS = len(str(_MAX_INT64))

_PAYLOAD_KEYS: frozenset[str] = frozenset(
    field.name for field in artifact_pb2.ArtifactPayload.DESCRIPTOR.oneofs_by_name["type"].fields
)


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
            ValueError: If the artifact name is empty, contains whitespace or
                non-printable characters, does not end in an `artifacts/{aid}`
                collection segment, or has a non-canonical or out-of-range
                artifact ID.
        """
        resource_name = self._proto.name
        if not resource_name:
            raise ValueError("Artifact name is empty.")
        if any(ch.isspace() or not ch.isprintable() for ch in resource_name):
            raise ValueError("Invalid artifact resource name.")
        parts = resource_name.split("/")
        if len(parts) < 2 or parts[-2] != "artifacts" or not all(parts):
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
    """Validates a required non-empty printable resource name string without whitespace."""
    if not isinstance(value, str):
        raise TypeError(f"{field_name} must be a str, got {type(value).__name__}")
    if not value or any(ch.isspace() or not ch.isprintable() for ch in value):
        raise ValueError(f"{field_name} must be a non-empty printable string without whitespace.")
    return value


def _validate_optional_str(value: Any, field_name: str) -> str:
    """Validates an optional string argument, mapping `None` to `""`."""
    if value is None:
        return ""
    if not isinstance(value, str):
        raise TypeError(f"{field_name} must be a str or None, got {type(value).__name__}")
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        raise ValueError(f"{field_name} must be valid UTF-8.") from None
    return value


def _validate_page_size(page_size: Any) -> int:
    """Validates `page_size` is a non-negative 32-bit integer (and not a `bool`)."""
    if isinstance(page_size, bool) or not isinstance(page_size, int):
        raise TypeError(f"Invalid page_size type: {type(page_size).__name__}")
    if page_size < 0 or page_size > _MAX_INT32:
        raise ValueError(f"Invalid page_size: must be between 0 and {_MAX_INT32}")
    return page_size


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
        ValueError: If `parent_resource_name` is empty, contains whitespace, or
            is non-printable, if `filter_query` or `page_token` is not valid
            UTF-8, or if `page_size` is negative or exceeds the int32 maximum.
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
        ValueError: If `artifact_name` is empty, contains whitespace, or is
            non-printable.
        grpc.RpcError: If the underlying Experiment State Server RPC fails.
    """
    validated_name = _validate_resource_name(artifact_name, "artifact_name")
    stub.delete_artifact(
        experiment_state_service_pb2.DeleteArtifactRequest(name=validated_name),
        timeout=timeout,
    )

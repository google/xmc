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

from collections.abc import Sequence
from typing import Any

from xmanager_cloud.experiment_state_server import experiment_state_api
from xmanager_cloud.experiment_state_server.proto import (
    api_pb2 as experiment_state_service_pb2,
    artifact_pb2,
)

_ARTIFACT_SUFFIX = "_artifact"
_MAX_INT32 = (1 << 31) - 1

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


def _validate_page_size(page_size: Any) -> int:
    """Validates `page_size` is a non-negative 32-bit integer (and not a `bool`)."""
    if isinstance(page_size, bool) or not isinstance(page_size, int):
        raise TypeError(f"Invalid page_size type: {type(page_size)}")
    if page_size < 0 or page_size > _MAX_INT32:
        raise ValueError(f"Invalid page_size: {page_size!r} (must be between 0 and {_MAX_INT32})")
    return page_size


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
        the next page (empty string when there are no further pages).

    Raises:
        TypeError: If `page_size` is a `bool` or not an `int`.
        ValueError: If `page_size` is negative or exceeds the int32 maximum.
        grpc.RpcError: If the underlying Experiment State Server RPC fails.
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

    Raises:
        grpc.RpcError: If the underlying Experiment State Server RPC fails.
    """
    stub.delete_artifact(experiment_state_service_pb2.DeleteArtifactRequest(name=artifact_name))

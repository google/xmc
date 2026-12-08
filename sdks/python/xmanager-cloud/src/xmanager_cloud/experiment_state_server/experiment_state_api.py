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

"""Python gRPC wrapper for the Experiment State Server API."""

from __future__ import annotations

import threading
from typing import Any

import grpc
from google.longrunning import operations_pb2

from xmanager_cloud.experiment_state_server import grpc_auth
from xmanager_cloud.experiment_state_server.proto import (
    api_pb2 as experiment_state_service_pb2,
    api_pb2_grpc as experiment_state_service_pb2_grpc,
    artifact_pb2,
    experiment_pb2,
    work_unit_pb2,
)

# Re-exported auth and interceptor primitives for callers importing from
# `xmanager_cloud.experiment_state_server.experiment_state_api`.
AuditMetadataInterceptor = grpc_auth.AuditMetadataInterceptor
AuthMetadataPlugin = grpc_auth.AuthMetadataPlugin
BearerAuthInterceptor = grpc_auth.BearerAuthInterceptor
IamIdTokenProvider = grpc_auth.IamIdTokenProvider
get_current_user_email = grpc_auth.get_current_user_email


def _create_experiment_state_server_stub(
    endpoint: str,
) -> tuple[Any, grpc.Channel]:
    """Creates a ready gRPC stub and channel for the Experiment State Server."""
    channel = grpc_auth.create_grpc_channel(endpoint)
    try:
        return experiment_state_service_pb2_grpc.ExperimentStateServiceStub(channel), channel
    except BaseException:
        channel.close()
        raise


class ExperimentStateGRpcApi:
    """Convenience wrapper for the Experiment State Server gRPC API.

    Proto service definition: `api/protos/experiment/api.proto`. Each RPC
    method takes its typed protobuf `request` message and returns the server's
    typed protobuf response message (raising `grpc.RpcError` on RPC failure).
    """

    def __init__(self, endpoint: str | None = None) -> None:
        """Connects to the Experiment State Server gRPC endpoint.

        Args:
            endpoint: Optional gRPC target override; defaults to
                `grpc_auth.get_xmanager_endpoint()`.

        Raises:
            RuntimeError: If connecting to the Experiment State Server or
                resolving authentication fails.
            ValueError: If the endpoint target or authentication configuration
                is invalid.
            grpc.FutureTimeoutError: If an `http://` or insecure-fallback
                channel is not ready in time.
        """
        target = grpc_auth.get_xmanager_endpoint() if endpoint is None else endpoint
        self._stub, self._channel = _create_experiment_state_server_stub(target)
        self._closed = False

    @property
    def closed(self) -> bool:
        """Whether the underlying gRPC channel has been closed."""
        return self._closed

    def close(self) -> None:
        """Closes the underlying gRPC channel."""
        self._closed = True
        self._channel.close()

    def __enter__(self) -> ExperimentStateGRpcApi:
        """Enters the context manager and returns this client instance."""
        return self

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        """Exits the context manager and closes the underlying gRPC channel."""
        del exc_type, exc_val, exc_tb
        self.close()

    def create_experiment(
        self, request: experiment_state_service_pb2.CreateExperimentRequest
    ) -> experiment_pb2.Experiment:
        """Creates a new experiment."""
        return self._stub.CreateExperiment(request)

    def create_work_unit(
        self, request: experiment_state_service_pb2.CreateWorkUnitRequest
    ) -> operations_pb2.Operation:
        """Creates a work unit and returns its long-running operation."""
        return self._stub.CreateWorkUnit(request)

    def get_work_unit(
        self, request: experiment_state_service_pb2.GetWorkUnitRequest
    ) -> work_unit_pb2.WorkUnit:
        """Fetches a work unit by resource name."""
        return self._stub.GetWorkUnit(request)

    def update_experiment_launch_state(
        self, request: experiment_state_service_pb2.UpdateExperimentLaunchStateRequest
    ) -> experiment_pb2.Experiment:
        """Updates an experiment's launch state."""
        return self._stub.UpdateExperimentLaunchState(request)

    def create_artifact(
        self, request: experiment_state_service_pb2.CreateArtifactRequest
    ) -> artifact_pb2.Artifact:
        """Creates an artifact record."""
        return self._stub.CreateArtifact(request)

    def list_artifacts(
        self, request: experiment_state_service_pb2.ListArtifactsRequest
    ) -> experiment_state_service_pb2.ListArtifactsResponse:
        """Lists artifacts matching the request."""
        return self._stub.ListArtifacts(request)


_API_SINGLETON: ExperimentStateGRpcApi | None = None
_API_SINGLETON_LOCK = threading.Lock()


def get_experiment_state_api() -> ExperimentStateGRpcApi:
    """Returns a process-cached Experiment State Server gRPC client.

    Callers should avoid calling `close()` on the shared singleton instance; if
    it has been closed, subsequent calls transparently recreate a fresh client.
    A cached `xmc login` token is captured when the client connects, so after it
    expires, re-run `xmc login` and restart the process.

    Returns:
        Singleton `ExperimentStateGRpcApi` instance for the current process.

    Raises:
        RuntimeError: If connecting to the Experiment State Server or
            resolving authentication fails.
        ValueError: If the endpoint target or authentication configuration
            is invalid.
        grpc.FutureTimeoutError: If an `http://` or insecure-fallback channel
            is not ready in time.
    """
    global _API_SINGLETON
    with _API_SINGLETON_LOCK:
        if _API_SINGLETON is None or _API_SINGLETON.closed:
            _API_SINGLETON = ExperimentStateGRpcApi()
        return _API_SINGLETON

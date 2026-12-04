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
from google.protobuf import empty_pb2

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
    method takes its typed protobuf `request` message and an optional
    keyword-only `timeout` deadline in seconds, and returns the server's typed
    protobuf response message. Every RPC method raises `grpc.RpcError` when the
    RPC fails or exceeds `timeout`.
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
        self,
        request: experiment_state_service_pb2.CreateExperimentRequest,
        *,
        timeout: float | None = None,
    ) -> experiment_pb2.Experiment:
        """Creates a new experiment.

        Args:
            request: CreateExperimentRequest protobuf message.
            timeout: Optional RPC deadline in seconds; None waits without one.

        Returns:
            Created Experiment protobuf message.
        """
        return self._stub.CreateExperiment(request, timeout=timeout)

    def create_work_unit(
        self,
        request: experiment_state_service_pb2.CreateWorkUnitRequest,
        *,
        timeout: float | None = None,
    ) -> operations_pb2.Operation:
        """Creates a work unit and returns its long-running operation.

        Args:
            request: CreateWorkUnitRequest protobuf message.
            timeout: Optional RPC deadline in seconds; None waits without one.

        Returns:
            Long-running Operation protobuf message.
        """
        return self._stub.CreateWorkUnit(request, timeout=timeout)

    def get_experiment(
        self,
        request: experiment_state_service_pb2.GetExperimentRequest,
        *,
        timeout: float | None = None,
    ) -> experiment_pb2.Experiment:
        """Fetches an experiment by resource name.

        Args:
            request: GetExperimentRequest protobuf message.
            timeout: Optional RPC deadline in seconds; None waits without one.

        Returns:
            Experiment protobuf message.
        """
        return self._stub.GetExperiment(request, timeout=timeout)

    def list_experiments(
        self,
        request: experiment_state_service_pb2.ListExperimentsRequest,
        *,
        timeout: float | None = None,
    ) -> experiment_state_service_pb2.ListExperimentsResponse:
        """Lists experiments matching the request.

        Args:
            request: ListExperimentsRequest protobuf message.
            timeout: Optional RPC deadline in seconds; None waits without one.

        Returns:
            ListExperimentsResponse protobuf message.
        """
        return self._stub.ListExperiments(request, timeout=timeout)

    def search_experiments(
        self,
        request: experiment_state_service_pb2.ListExperimentsRequest,
        *,
        timeout: float | None = None,
    ) -> experiment_state_service_pb2.ListExperimentsResponse:
        """Searches experiments matching the request.

        Unlike `list_experiments`, results are eventually consistent and at
        most 15 seconds stale, as `api/protos/experiment/api.proto` documents.

        Args:
            request: ListExperimentsRequest protobuf message.
            timeout: Optional RPC deadline in seconds; None waits without one.

        Returns:
            ListExperimentsResponse protobuf message.
        """
        return self._stub.SearchExperiments(request, timeout=timeout)

    def get_work_unit(
        self,
        request: experiment_state_service_pb2.GetWorkUnitRequest,
        *,
        timeout: float | None = None,
    ) -> work_unit_pb2.WorkUnit:
        """Fetches a work unit by resource name.

        Args:
            request: GetWorkUnitRequest protobuf message.
            timeout: Optional RPC deadline in seconds; None waits without one.

        Returns:
            WorkUnit protobuf message.
        """
        return self._stub.GetWorkUnit(request, timeout=timeout)

    def list_work_units(
        self,
        request: experiment_state_service_pb2.ListWorkUnitsRequest,
        *,
        timeout: float | None = None,
    ) -> experiment_state_service_pb2.ListWorkUnitsResponse:
        """Lists work units for an experiment.

        Args:
            request: ListWorkUnitsRequest protobuf message.
            timeout: Optional RPC deadline in seconds; None waits without one.

        Returns:
            ListWorkUnitsResponse protobuf message.
        """
        return self._stub.ListWorkUnits(request, timeout=timeout)

    def search_work_units(
        self,
        request: experiment_state_service_pb2.ListWorkUnitsRequest,
        *,
        timeout: float | None = None,
    ) -> experiment_state_service_pb2.ListWorkUnitsResponse:
        """Searches work units matching the request.

        Unlike `list_work_units`, results are eventually consistent and at
        most 15 seconds stale, as `api/protos/experiment/api.proto` documents.

        Args:
            request: ListWorkUnitsRequest protobuf message.
            timeout: Optional RPC deadline in seconds; None waits without one.

        Returns:
            ListWorkUnitsResponse protobuf message.
        """
        return self._stub.SearchWorkUnits(request, timeout=timeout)

    def update_experiment_launch_state(
        self,
        request: experiment_state_service_pb2.UpdateExperimentLaunchStateRequest,
        *,
        timeout: float | None = None,
    ) -> experiment_pb2.Experiment:
        """Updates an experiment's launch state.

        Args:
            request: UpdateExperimentLaunchStateRequest protobuf message.
            timeout: Optional RPC deadline in seconds; None waits without one.

        Returns:
            Updated Experiment protobuf message.
        """
        return self._stub.UpdateExperimentLaunchState(request, timeout=timeout)

    def update_experiment(
        self,
        request: experiment_state_service_pb2.UpdateExperimentRequest,
        *,
        timeout: float | None = None,
    ) -> experiment_pb2.Experiment:
        """Updates mutable fields on an experiment.

        Args:
            request: UpdateExperimentRequest protobuf message.
            timeout: Optional RPC deadline in seconds; None waits without one.

        Returns:
            Updated Experiment protobuf message.
        """
        return self._stub.UpdateExperiment(request, timeout=timeout)

    def update_work_unit(
        self,
        request: experiment_state_service_pb2.UpdateWorkUnitRequest,
        *,
        timeout: float | None = None,
    ) -> work_unit_pb2.WorkUnit:
        """Updates mutable fields on a work unit.

        Args:
            request: UpdateWorkUnitRequest protobuf message.
            timeout: Optional RPC deadline in seconds; None waits without one.

        Returns:
            Updated WorkUnit protobuf message.
        """
        return self._stub.UpdateWorkUnit(request, timeout=timeout)

    def create_artifact(
        self,
        request: experiment_state_service_pb2.CreateArtifactRequest,
        *,
        timeout: float | None = None,
    ) -> artifact_pb2.Artifact:
        """Creates an artifact record.

        Args:
            request: CreateArtifactRequest protobuf message.
            timeout: Optional RPC deadline in seconds; None waits without one.

        Returns:
            Created Artifact protobuf message.
        """
        return self._stub.CreateArtifact(request, timeout=timeout)

    def list_artifacts(
        self,
        request: experiment_state_service_pb2.ListArtifactsRequest,
        *,
        timeout: float | None = None,
    ) -> experiment_state_service_pb2.ListArtifactsResponse:
        """Lists artifacts matching the request.

        Args:
            request: ListArtifactsRequest protobuf message.
            timeout: Optional RPC deadline in seconds; None waits without one.

        Returns:
            ListArtifactsResponse protobuf message.
        """
        return self._stub.ListArtifacts(request, timeout=timeout)

    def search_artifacts(
        self,
        request: experiment_state_service_pb2.ListArtifactsRequest,
        *,
        timeout: float | None = None,
    ) -> experiment_state_service_pb2.ListArtifactsResponse:
        """Searches artifacts matching the request.

        Unlike `list_artifacts`, results are eventually consistent and at
        most 15 seconds stale, as `api/protos/experiment/api.proto` documents.

        Args:
            request: ListArtifactsRequest protobuf message.
            timeout: Optional RPC deadline in seconds; None waits without one.

        Returns:
            ListArtifactsResponse protobuf message.
        """
        return self._stub.SearchArtifacts(request, timeout=timeout)

    def delete_artifact(
        self,
        request: experiment_state_service_pb2.DeleteArtifactRequest,
        *,
        timeout: float | None = None,
    ) -> empty_pb2.Empty:
        """Deletes an artifact record.

        Args:
            request: DeleteArtifactRequest protobuf message.
            timeout: Optional RPC deadline in seconds; None waits without one.

        Returns:
            Empty protobuf message.
        """
        return self._stub.DeleteArtifact(request, timeout=timeout)

    def update_artifact(
        self,
        request: experiment_state_service_pb2.UpdateArtifactRequest,
        *,
        timeout: float | None = None,
    ) -> artifact_pb2.Artifact:
        """Updates mutable fields on an artifact.

        Args:
            request: UpdateArtifactRequest protobuf message.
            timeout: Optional RPC deadline in seconds; None waits without one.

        Returns:
            Updated Artifact protobuf message.
        """
        return self._stub.UpdateArtifact(request, timeout=timeout)

    def list_status_messages(
        self,
        request: experiment_state_service_pb2.ListStatusMessagesRequest,
        *,
        timeout: float | None = None,
    ) -> experiment_state_service_pb2.ListStatusMessagesResponse:
        """Lists status messages matching the request.

        Args:
            request: ListStatusMessagesRequest protobuf message.
            timeout: Optional RPC deadline in seconds; None waits without one.

        Returns:
            ListStatusMessagesResponse protobuf message.
        """
        return self._stub.ListStatusMessages(request, timeout=timeout)

    def search_status_messages(
        self,
        request: experiment_state_service_pb2.ListStatusMessagesRequest,
        *,
        timeout: float | None = None,
    ) -> experiment_state_service_pb2.ListStatusMessagesResponse:
        """Searches status messages matching the request.

        Unlike `list_status_messages`, results are eventually consistent and at
        most 15 seconds stale, as `api/protos/experiment/api.proto` documents.

        Args:
            request: ListStatusMessagesRequest protobuf message.
            timeout: Optional RPC deadline in seconds; None waits without one.

        Returns:
            ListStatusMessagesResponse protobuf message.
        """
        return self._stub.SearchStatusMessages(request, timeout=timeout)

    def batch_restart_work_units(
        self,
        request: experiment_state_service_pb2.BatchRestartWorkUnitsRequest,
        *,
        timeout: float | None = None,
    ) -> operations_pb2.Operation:
        """Restarts a batch of work units and returns the long-running operation.

        Args:
            request: BatchRestartWorkUnitsRequest protobuf message.
            timeout: Optional RPC deadline in seconds; None waits without one.

        Returns:
            Long-running Operation protobuf message.
        """
        return self._stub.BatchRestartWorkUnits(request, timeout=timeout)

    def batch_stop_work_units(
        self,
        request: experiment_state_service_pb2.BatchStopWorkUnitsRequest,
        *,
        timeout: float | None = None,
    ) -> operations_pb2.Operation:
        """Stops a batch of work units and returns the long-running operation.

        Args:
            request: BatchStopWorkUnitsRequest protobuf message.
            timeout: Optional RPC deadline in seconds; None waits without one.

        Returns:
            Long-running Operation protobuf message.
        """
        return self._stub.BatchStopWorkUnits(request, timeout=timeout)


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

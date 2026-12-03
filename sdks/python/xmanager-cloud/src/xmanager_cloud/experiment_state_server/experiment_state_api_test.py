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

"""Unit tests for xmanager_cloud.experiment_state_server.experiment_state_api."""

from __future__ import annotations

import os
import unittest
from typing import Any
from unittest import mock

from google.longrunning import operations_pb2
from google.protobuf import empty_pb2

from xmanager_cloud.experiment_state_server import experiment_state_api, grpc_auth
from xmanager_cloud.experiment_state_server.proto import (
    api_pb2 as experiment_state_service_pb2,
    api_pb2_grpc as experiment_state_service_pb2_grpc,
    artifact_pb2,
    experiment_pb2,
    work_unit_pb2,
)


class _FakeGrpcChannel:
    """Minimal gRPC channel fake that binds a real ExperimentStateServiceStub."""

    def __init__(self) -> None:
        self.handlers: dict[str, mock.MagicMock] = {}
        self.closed = False

    def unary_unary(
        self,
        method: str,
        request_serializer: Any = None,
        response_deserializer: Any = None,
        _registered_method: bool = False,
    ) -> Any:
        del _registered_method
        rpc_name = method.rsplit("/", 1)[-1]
        handler = mock.MagicMock(name=rpc_name)
        self.handlers[rpc_name] = handler

        def _invoke(request: Any) -> Any:
            if request_serializer is not None:
                raw_req = request_serializer(request)
                if not isinstance(raw_req, bytes):
                    raise TypeError(f"{rpc_name}: request_serializer did not return bytes")
            response = handler(request)
            if response_deserializer is not None:
                roundtrip = response_deserializer(response.SerializeToString())
                if type(roundtrip) is not type(response):
                    raise TypeError(
                        f"{rpc_name}: expected {type(roundtrip).__name__}, "
                        f"got {type(response).__name__}"
                    )
            return response

        return _invoke

    def close(self) -> None:
        self.closed = True


class ExperimentStateGRpcApiTest(unittest.TestCase):
    """Tests that ExperimentStateGRpcApi delegates every RPC against the real stub."""

    def setUp(self) -> None:
        super().setUp()
        self._fake_channel = _FakeGrpcChannel()
        self._real_stub = experiment_state_service_pb2_grpc.ExperimentStateServiceStub(
            self._fake_channel
        )
        self._create_stub_mock = self.enterContext(
            mock.patch.object(
                experiment_state_api,
                "_create_experiment_state_server_stub",
                return_value=(self._real_stub, self._fake_channel),
            )
        )
        self._api = experiment_state_api.ExperimentStateGRpcApi(endpoint="grpc.example.com:443")

    def test_delegates_ported_experiment_state_rpcs_with_real_protos(self) -> None:
        cases = [
            (
                "create_experiment",
                "CreateExperiment",
                experiment_state_service_pb2.CreateExperimentRequest(),
                experiment_pb2.Experiment(),
            ),
            (
                "create_work_unit",
                "CreateWorkUnit",
                experiment_state_service_pb2.CreateWorkUnitRequest(),
                operations_pb2.Operation(),
            ),
            (
                "get_experiment",
                "GetExperiment",
                experiment_state_service_pb2.GetExperimentRequest(),
                experiment_pb2.Experiment(),
            ),
            (
                "list_experiments",
                "ListExperiments",
                experiment_state_service_pb2.ListExperimentsRequest(),
                experiment_state_service_pb2.ListExperimentsResponse(),
            ),
            (
                "search_experiments",
                "SearchExperiments",
                experiment_state_service_pb2.ListExperimentsRequest(),
                experiment_state_service_pb2.ListExperimentsResponse(),
            ),
            (
                "get_work_unit",
                "GetWorkUnit",
                experiment_state_service_pb2.GetWorkUnitRequest(),
                work_unit_pb2.WorkUnit(),
            ),
            (
                "list_work_units",
                "ListWorkUnits",
                experiment_state_service_pb2.ListWorkUnitsRequest(),
                experiment_state_service_pb2.ListWorkUnitsResponse(),
            ),
            (
                "search_work_units",
                "SearchWorkUnits",
                experiment_state_service_pb2.ListWorkUnitsRequest(),
                experiment_state_service_pb2.ListWorkUnitsResponse(),
            ),
            (
                "update_experiment_launch_state",
                "UpdateExperimentLaunchState",
                experiment_state_service_pb2.UpdateExperimentLaunchStateRequest(),
                experiment_pb2.Experiment(),
            ),
            (
                "update_experiment",
                "UpdateExperiment",
                experiment_state_service_pb2.UpdateExperimentRequest(),
                experiment_pb2.Experiment(),
            ),
            (
                "update_work_unit",
                "UpdateWorkUnit",
                experiment_state_service_pb2.UpdateWorkUnitRequest(),
                work_unit_pb2.WorkUnit(),
            ),
            (
                "create_artifact",
                "CreateArtifact",
                experiment_state_service_pb2.CreateArtifactRequest(),
                artifact_pb2.Artifact(),
            ),
            (
                "list_artifacts",
                "ListArtifacts",
                experiment_state_service_pb2.ListArtifactsRequest(),
                experiment_state_service_pb2.ListArtifactsResponse(),
            ),
            (
                "search_artifacts",
                "SearchArtifacts",
                experiment_state_service_pb2.ListArtifactsRequest(),
                experiment_state_service_pb2.ListArtifactsResponse(),
            ),
            (
                "delete_artifact",
                "DeleteArtifact",
                experiment_state_service_pb2.DeleteArtifactRequest(),
                empty_pb2.Empty(),
            ),
            (
                "update_artifact",
                "UpdateArtifact",
                experiment_state_service_pb2.UpdateArtifactRequest(),
                artifact_pb2.Artifact(),
            ),
            (
                "list_status_messages",
                "ListStatusMessages",
                experiment_state_service_pb2.ListStatusMessagesRequest(),
                experiment_state_service_pb2.ListStatusMessagesResponse(),
            ),
            (
                "search_status_messages",
                "SearchStatusMessages",
                experiment_state_service_pb2.ListStatusMessagesRequest(),
                experiment_state_service_pb2.ListStatusMessagesResponse(),
            ),
            (
                "batch_restart_work_units",
                "BatchRestartWorkUnits",
                experiment_state_service_pb2.BatchRestartWorkUnitsRequest(),
                operations_pb2.Operation(),
            ),
            (
                "batch_stop_work_units",
                "BatchStopWorkUnits",
                experiment_state_service_pb2.BatchStopWorkUnitsRequest(),
                operations_pb2.Operation(),
            ),
        ]
        for method_name, rpc_name, request, expected_response in cases:
            with self.subTest(method=method_name):
                handler = self._fake_channel.handlers[rpc_name]
                handler.return_value = expected_response
                actual = getattr(self._api, method_name)(request)
                self.assertIs(actual, expected_response)
                handler.assert_called_once_with(request)

    def test_close_closes_underlying_channel(self) -> None:
        self._api.close()
        self.assertTrue(self._fake_channel.closed)

    def test_context_manager_closes_channel_on_exit(self) -> None:
        with experiment_state_api.ExperimentStateGRpcApi(endpoint="grpc.example.com:443") as client:
            self.assertIsInstance(client, experiment_state_api.ExperimentStateGRpcApi)
            self.assertFalse(self._fake_channel.closed)
        self.assertTrue(self._fake_channel.closed)

    def test_init_without_endpoint_resolves_xmanager_endpoint_from_env(self) -> None:
        self._create_stub_mock.reset_mock()
        with mock.patch.dict(
            os.environ, {"XMANAGER_ENDPOINT": "grpc.env.example.com:443"}, clear=True
        ):
            experiment_state_api.ExperimentStateGRpcApi()
        self._create_stub_mock.assert_called_once_with("grpc.env.example.com:443")

    def test_get_experiment_state_api_caches_and_recreates_after_close(self) -> None:
        self.enterContext(mock.patch.object(experiment_state_api, "_API_SINGLETON", None))
        with mock.patch.dict(
            os.environ, {"XMANAGER_ENDPOINT": "grpc.cached.example.com"}, clear=True
        ):
            first = experiment_state_api.get_experiment_state_api()
            second = experiment_state_api.get_experiment_state_api()
            self.assertIs(first, second)
            first.close()
            recreated = experiment_state_api.get_experiment_state_api()
            self.assertIsNot(recreated, first)

    def test_reexports_auth_primitives_from_grpc_auth(self) -> None:
        self.assertIs(experiment_state_api.get_current_user_email, grpc_auth.get_current_user_email)
        self.assertIs(experiment_state_api.IamIdTokenProvider, grpc_auth.IamIdTokenProvider)
        self.assertIs(experiment_state_api.AuthMetadataPlugin, grpc_auth.AuthMetadataPlugin)
        self.assertIs(
            experiment_state_api.AuditMetadataInterceptor, grpc_auth.AuditMetadataInterceptor
        )
        self.assertIs(experiment_state_api.BearerAuthInterceptor, grpc_auth.BearerAuthInterceptor)


class CreateStubTest(unittest.TestCase):
    """Tests for _create_experiment_state_server_stub channel wiring."""

    def test_builds_stub_from_grpc_auth_channel(self) -> None:
        fake_channel = _FakeGrpcChannel()
        with mock.patch.object(
            grpc_auth, "create_grpc_channel", return_value=fake_channel
        ) as create_ch:
            stub, channel = experiment_state_api._create_experiment_state_server_stub(
                "grpc.example.com:443"
            )
        create_ch.assert_called_once_with("grpc.example.com:443")
        self.assertIsInstance(stub, experiment_state_service_pb2_grpc.ExperimentStateServiceStub)
        self.assertIs(channel, fake_channel)


if __name__ == "__main__":
    unittest.main()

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

import grpc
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


def _rpc_name(method_name: str) -> str:
    """Returns the service RPC name for a snake_case wrapper method name."""
    return "".join(part.title() for part in method_name.split("_"))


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
        service_name, rpc_name = method.rsplit("/", 2)[-2:]
        service = experiment_state_service_pb2.DESCRIPTOR.services_by_name[
            service_name.rsplit(".", 1)[-1]
        ]
        input_type = service.methods_by_name[rpc_name].input_type.full_name
        handler = mock.MagicMock(name=rpc_name)
        self.handlers[rpc_name] = handler

        def _invoke(request: Any, **kwargs: Any) -> Any:
            if request.DESCRIPTOR.full_name != input_type:
                raise TypeError(f"{rpc_name}: expected {input_type} request")
            if request_serializer is not None:
                raw_req = request_serializer(request)
                if not isinstance(raw_req, bytes):
                    raise TypeError(f"{rpc_name}: request_serializer did not return bytes")
            response = handler(request, **kwargs)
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
    """Tests that ExperimentStateGRpcApi delegates its RPCs against the real stub."""

    def setUp(self) -> None:
        super().setUp()
        self._channels: list[_FakeGrpcChannel] = []

        def _make_channel(endpoint: str) -> _FakeGrpcChannel:
            del endpoint
            ch = _FakeGrpcChannel()
            self._channels.append(ch)
            return ch

        self._create_channel_mock = self.enterContext(
            mock.patch.object(grpc_auth, "create_grpc_channel", side_effect=_make_channel)
        )
        self._api = experiment_state_api.ExperimentStateGRpcApi(endpoint="grpc.example.com:443")
        self._fake_channel = self._channels[-1]

    def _core_rpc_cases(self) -> list[tuple[str, str, Any, Any]]:
        api = experiment_state_service_pb2
        return [
            (
                "create_experiment",
                "CreateExperiment",
                api.CreateExperimentRequest(),
                experiment_pb2.Experiment(),
            ),
            (
                "create_work_unit",
                "CreateWorkUnit",
                api.CreateWorkUnitRequest(),
                operations_pb2.Operation(),
            ),
            ("get_work_unit", "GetWorkUnit", api.GetWorkUnitRequest(), work_unit_pb2.WorkUnit()),
            (
                "update_experiment_launch_state",
                "UpdateExperimentLaunchState",
                api.UpdateExperimentLaunchStateRequest(),
                experiment_pb2.Experiment(),
            ),
            (
                "create_artifact",
                "CreateArtifact",
                api.CreateArtifactRequest(),
                artifact_pb2.Artifact(),
            ),
            (
                "list_artifacts",
                "ListArtifacts",
                api.ListArtifactsRequest(),
                api.ListArtifactsResponse(),
            ),
        ]

    def _remaining_rpc_cases(self) -> list[tuple[str, Any, Any]]:
        api = experiment_state_service_pb2
        return [
            ("get_experiment", api.GetExperimentRequest(name="e"), experiment_pb2.Experiment()),
            ("list_experiments", api.ListExperimentsRequest(), api.ListExperimentsResponse()),
            ("search_experiments", api.ListExperimentsRequest(), api.ListExperimentsResponse()),
            ("list_work_units", api.ListWorkUnitsRequest(), api.ListWorkUnitsResponse()),
            ("search_work_units", api.ListWorkUnitsRequest(), api.ListWorkUnitsResponse()),
            ("update_experiment", api.UpdateExperimentRequest(), experiment_pb2.Experiment()),
            ("update_work_unit", api.UpdateWorkUnitRequest(), work_unit_pb2.WorkUnit()),
            ("search_artifacts", api.ListArtifactsRequest(), api.ListArtifactsResponse()),
            ("delete_artifact", api.DeleteArtifactRequest(), empty_pb2.Empty()),
            ("update_artifact", api.UpdateArtifactRequest(), artifact_pb2.Artifact()),
            (
                "list_status_messages",
                api.ListStatusMessagesRequest(),
                api.ListStatusMessagesResponse(),
            ),
            (
                "search_status_messages",
                api.ListStatusMessagesRequest(),
                api.ListStatusMessagesResponse(),
            ),
            (
                "batch_restart_work_units",
                api.BatchRestartWorkUnitsRequest(),
                operations_pb2.Operation(),
            ),
            ("batch_stop_work_units", api.BatchStopWorkUnitsRequest(), operations_pb2.Operation()),
        ]

    def _all_rpc_cases(self) -> list[tuple[str, Any, Any]]:
        core = [(method, req, resp) for method, _, req, resp in self._core_rpc_cases()]
        return core + self._remaining_rpc_cases()

    def _assert_delegates(self, cases: list[tuple[str, Any, Any]]) -> None:
        """Asserts each wrapper forwards its request with default `timeout=None` and returns the response."""
        for method_name, request, expected_response in cases:
            with self.subTest(method=method_name):
                handler = self._fake_channel.handlers[_rpc_name(method_name)]
                handler.return_value = expected_response
                self.assertIs(getattr(self._api, method_name)(request), expected_response)
                handler.assert_called_once()
                self.assertIs(handler.call_args.args[0], request)
                self.assertEqual(handler.call_args.kwargs, {"timeout": None})

    def test_delegates_core_experiment_state_rpcs_with_real_protos(self) -> None:
        cases = self._core_rpc_cases()
        for method_name, rpc_name, _, _ in cases:
            with self.subTest(method=method_name):
                self.assertEqual(_rpc_name(method_name), rpc_name)
        self._assert_delegates([(method, req, resp) for method, _, req, resp in cases])

    def test_delegates_remaining_experiment_state_rpcs_with_real_protos(self) -> None:
        self._assert_delegates(self._remaining_rpc_cases())

    def test_wrappers_forward_keyword_only_timeout_and_reject_positional_timeout(self) -> None:
        for method_name, request, expected_response in self._all_rpc_cases():
            handler = self._fake_channel.handlers[_rpc_name(method_name)]
            wrapper = getattr(self._api, method_name)
            for timeout in (7.5, 0.0):
                with self.subTest(method=method_name, timeout=timeout):
                    handler.reset_mock(return_value=True, side_effect=True)
                    handler.return_value = expected_response
                    self.assertIs(wrapper(request, timeout=timeout), expected_response)
                    handler.assert_called_once()
                    self.assertIs(handler.call_args.args[0], request)
                    self.assertEqual(handler.call_args.kwargs, {"timeout": timeout})
            with self.subTest(method=method_name, positional_timeout=True):
                handler.reset_mock(return_value=True, side_effect=True)
                with self.assertRaises(TypeError):
                    wrapper(request, 7.5)
                handler.assert_not_called()

    def test_wrappers_propagate_rpc_errors_unchanged(self) -> None:
        for method_name, request, _ in self._all_rpc_cases():
            with self.subTest(method=method_name):
                handler = self._fake_channel.handlers[_rpc_name(method_name)]
                handler.reset_mock(return_value=True, side_effect=True)
                rpc_error = grpc.RpcError()
                handler.side_effect = rpc_error
                with self.assertRaises(grpc.RpcError) as ctx:
                    getattr(self._api, method_name)(request)
                self.assertIs(ctx.exception, rpc_error)
                handler.assert_called_once()
                self.assertIs(handler.call_args.args[0], request)
                self.assertEqual(handler.call_args.kwargs, {"timeout": None})

    def test_fake_channel_pins_each_rpc_request_type(self) -> None:
        # The wrappers and the generated stub accept any message; this guard
        # only keeps the delegation tables honest about request types.
        with self.assertRaisesRegex(TypeError, "DeleteArtifactRequest"):
            self._api.delete_artifact(experiment_state_service_pb2.GetArtifactRequest(name="a"))

    def test_wraps_every_experiment_state_service_rpc_except_known_gaps(self) -> None:
        wrapped = {
            _rpc_name(name)
            for name in vars(experiment_state_api.ExperimentStateGRpcApi)
            if not name.startswith("_") and name not in ("close", "closed")
        }
        # The client deliberately leaves these RPCs unwrapped for now; pinning
        # them makes adding a wrapper or a new service RPC an explicit change.
        unwrapped = {
            "BatchCreateWorkUnits",
            "CompleteStudyFinalization",
            "GetArtifact",
            "GetCurrentWorkUnitExecution",
            "GetExperimentStatus",
            "ListWorkUnitExecutions",
            "RestartWorkUnit",
            "StopWorkUnit",
        }
        self.assertEqual(wrapped | unwrapped, set(self._fake_channel.handlers))
        self.assertFalse(wrapped & unwrapped)

    def test_close_closes_underlying_channel(self) -> None:
        self.assertFalse(self._api.closed)
        self._api.close()
        self.assertTrue(self._api.closed)
        self.assertTrue(self._fake_channel.closed)

    def test_context_manager_closes_channel_on_exit(self) -> None:
        with experiment_state_api.ExperimentStateGRpcApi(endpoint="grpc.example.com:443") as client:
            ch = self._channels[-1]
            self.assertIsInstance(client, experiment_state_api.ExperimentStateGRpcApi)
            self.assertFalse(client.closed)
            self.assertFalse(ch.closed)
        self.assertTrue(client.closed)
        self.assertTrue(ch.closed)

    def test_init_without_endpoint_resolves_xmanager_endpoint_from_env(self) -> None:
        self._create_channel_mock.reset_mock()
        with mock.patch.dict(
            os.environ, {"XMANAGER_ENDPOINT": "grpc.env.example.com:443"}, clear=True
        ):
            experiment_state_api.ExperimentStateGRpcApi()
        self._create_channel_mock.assert_called_once_with("grpc.env.example.com:443")

    def test_get_experiment_state_api_caches_and_recreates_after_close(self) -> None:
        self.enterContext(mock.patch.object(experiment_state_api, "_API_SINGLETON", None))
        self._create_channel_mock.reset_mock()
        with mock.patch.dict(
            os.environ, {"XMANAGER_ENDPOINT": "grpc.cached.example.com"}, clear=True
        ):
            first = experiment_state_api.get_experiment_state_api()
            first_ch = self._channels[-1]
            second = experiment_state_api.get_experiment_state_api()
            self.assertIs(first, second)
            first.close()
            self.assertTrue(first.closed)
            self.assertTrue(first_ch.closed)
            recreated = experiment_state_api.get_experiment_state_api()
            recreated_ch = self._channels[-1]
            self.assertIsNot(recreated, first)
            self.assertIsNot(recreated_ch, first_ch)
            self.assertFalse(recreated.closed)
            self.assertFalse(recreated_ch.closed)
        self.assertEqual(
            self._create_channel_mock.call_args_list,
            [mock.call("grpc.cached.example.com"), mock.call("grpc.cached.example.com")],
        )

    def test_reexports_auth_primitives_from_grpc_auth(self) -> None:
        self.assertIs(experiment_state_api.get_current_user_email, grpc_auth.get_current_user_email)
        self.assertIs(experiment_state_api.AuthMetadataPlugin, grpc_auth.AuthMetadataPlugin)
        self.assertIs(
            experiment_state_api.AuditMetadataInterceptor, grpc_auth.AuditMetadataInterceptor
        )
        self.assertIs(experiment_state_api.BearerAuthInterceptor, grpc_auth.BearerAuthInterceptor)
        self.assertIs(experiment_state_api.IamIdTokenProvider, grpc_auth.IamIdTokenProvider)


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

    def test_closes_channel_if_stub_construction_fails(self) -> None:
        fake_channel = _FakeGrpcChannel()
        with (
            mock.patch.object(grpc_auth, "create_grpc_channel", return_value=fake_channel),
            mock.patch.object(
                experiment_state_service_pb2_grpc,
                "ExperimentStateServiceStub",
                side_effect=RuntimeError("stub failed"),
            ),
        ):
            with self.assertRaisesRegex(RuntimeError, "stub failed"):
                experiment_state_api._create_experiment_state_server_stub("grpc.example.com:443")
        self.assertTrue(fake_channel.closed)


if __name__ == "__main__":
    unittest.main()

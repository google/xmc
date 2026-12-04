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

"""Unit tests for xm_cloud.artifact against compiled protobuf messages."""

import unittest
from typing import Any
from unittest import mock

import grpc
from google.protobuf import empty_pb2
from xmanager_cloud.experiment_state_server import experiment_state_api
from xmanager_cloud.experiment_state_server.proto import (
    api_pb2 as experiment_state_service_pb2,
    artifact_pb2,
)

from xm_cloud import artifact


class ArtifactWrapperTest(unittest.TestCase):
    def test_name_and_id_from_legacy_parent_qualified_name(self) -> None:
        art = artifact.Artifact(artifact_pb2.Artifact(name="experiments/123/artifacts/456"))

        self.assertEqual(art.name, "experiments/123/artifacts/456")
        self.assertEqual(art.id, 456)

    def test_id_parses_canonical_artifact_name(self) -> None:
        art = artifact.Artifact(artifact_pb2.Artifact(name="artifacts/789"))

        self.assertEqual(art.id, 789)

    def test_id_raises_on_empty_name(self) -> None:
        art = artifact.Artifact(artifact_pb2.Artifact())

        with self.assertRaisesRegex(ValueError, "Artifact name is empty"):
            _ = art.id

    def test_id_raises_on_non_integer_segment(self) -> None:
        art = artifact.Artifact(artifact_pb2.Artifact(name="artifacts/not-an-int"))

        with self.assertRaises(ValueError):
            _ = art.id

    def test_type_lifecycle_phase_and_payload_value(self) -> None:
        proto = artifact_pb2.Artifact(
            name="artifacts/456",
            lifecycle_phase=artifact_pb2.Artifact.LifecyclePhase.OUTPUT,
            payload=artifact_pb2.ArtifactPayload(
                text=artifact_pb2.TextArtifact(title="Summary", text="hello")
            ),
        )

        art = artifact.Artifact(proto)

        self.assertEqual(art.type, "text")
        self.assertEqual(art.lifecycle_phase, "OUTPUT")
        assert art.payload_value is not None
        self.assertEqual(art.payload_value.text, "hello")

    def test_lifecycle_phase_raises_on_unknown_proto3_enum_int(self) -> None:
        unknown_phase: Any = 999
        art = artifact.Artifact(
            artifact_pb2.Artifact(name="artifacts/1", lifecycle_phase=unknown_phase)
        )

        with self.assertRaises(ValueError):
            _ = art.lifecycle_phase

    def test_repr_formats_valid_artifact(self) -> None:
        proto = artifact_pb2.Artifact(
            name="artifacts/456",
            lifecycle_phase=artifact_pb2.Artifact.LifecyclePhase.OUTPUT,
            payload=artifact_pb2.ArtifactPayload(
                text=artifact_pb2.TextArtifact(title="Summary", text="hello")
            ),
        )

        art = artifact.Artifact(proto)

        self.assertEqual(
            repr(art),
            "Artifact(id=456, name='artifacts/456', type=text, lifecycle_phase=OUTPUT)",
        )

    def test_repr_tolerates_empty_name(self) -> None:
        art = artifact.Artifact(artifact_pb2.Artifact())

        self.assertEqual(
            repr(art),
            "Artifact(id=None, name='', type=unspecified, "
            "lifecycle_phase=LIFECYCLE_PHASE_UNSPECIFIED)",
        )

    def test_repr_tolerates_malformed_name(self) -> None:
        art = artifact.Artifact(artifact_pb2.Artifact(name="artifacts/not-an-int"))

        self.assertEqual(
            repr(art),
            "Artifact(id=None, name='artifacts/not-an-int', type=unspecified, "
            "lifecycle_phase=LIFECYCLE_PHASE_UNSPECIFIED)",
        )

    def test_repr_tolerates_unknown_proto3_lifecycle_phase(self) -> None:
        unknown_phase: Any = 999
        proto = artifact_pb2.Artifact(name="artifacts/1", lifecycle_phase=unknown_phase)
        art = artifact.Artifact(proto)

        self.assertEqual(
            repr(art),
            "Artifact(id=1, name='artifacts/1', type=unspecified, lifecycle_phase=999)",
        )

    def test_unspecified_payload_returns_unspecified_type_and_none_value(self) -> None:
        art = artifact.Artifact(artifact_pb2.Artifact(name="artifacts/1"))

        self.assertEqual(art.type, "unspecified")
        self.assertIsNone(art.payload_value)
        for key in artifact._PAYLOAD_KEYS:
            with self.subTest(payload_key=key):
                self.assertIsNone(getattr(art, key))
                self.assertIsNone(getattr(art, f"{key}_artifact"))

    def test_dynamic_getattr_returns_active_and_none_for_inactive_payloads(self) -> None:
        proto = artifact_pb2.Artifact(
            name="artifacts/1",
            payload=artifact_pb2.ArtifactPayload(
                text=artifact_pb2.TextArtifact(title="T", text="body")
            ),
        )

        art = artifact.Artifact(proto)

        self.assertEqual(art.text.text, "body")
        self.assertEqual(art.text_artifact.text, "body")
        self.assertIsNone(art.url)
        self.assertIsNone(art.url_artifact)
        self.assertIsNone(art.code_source)
        self.assertIsNone(art.code_source_artifact)
        self.assertIsNone(art.managed_xprof)
        self.assertIsNone(art.managed_xprof_artifact)
        self.assertIsNone(art.chart)
        self.assertIsNone(art.chart_artifact)

    def test_dynamic_getattr_raises_for_unknown_and_sentinel_attributes(self) -> None:
        art = artifact.Artifact(artifact_pb2.Artifact(name="artifacts/1"))

        for attr in (
            "nonexistent",
            "bogus_artifact",
            "unspecified",
            "unspecified_artifact",
            "__custom_dunder__",
        ):
            with self.subTest(attr=attr):
                with self.assertRaisesRegex(AttributeError, f"no attribute '{attr}'"):
                    getattr(art, attr)


class ValidationHelpersTest(unittest.TestCase):
    def test_validate_page_size_accepts_zero_and_max_int32_boundaries(self) -> None:
        max_int32 = (1 << 31) - 1
        self.assertEqual(artifact._validate_page_size(0), 0)
        self.assertEqual(artifact._validate_page_size(100), 100)
        self.assertEqual(artifact._validate_page_size(max_int32), max_int32)

    def test_validate_page_size_rejects_bool_non_int_negative_and_overflow(self) -> None:
        for bad_type in (True, False, "10", 1.5, None):
            with self.subTest(bad_type=bad_type):
                with self.assertRaisesRegex(TypeError, "Invalid page_size type"):
                    artifact._validate_page_size(bad_type)
        for bad_val in (-1, 1 << 31):
            with self.subTest(bad_val=bad_val):
                with self.assertRaisesRegex(ValueError, "Invalid page_size"):
                    artifact._validate_page_size(bad_val)


class ListArtifactsTest(unittest.TestCase):
    def setUp(self) -> None:
        super().setUp()
        self.stub = mock.create_autospec(experiment_state_api.ExperimentStateGRpcApi, instance=True)

    def test_eventually_consistent_uses_search_artifacts(self) -> None:
        returned = artifact_pb2.Artifact(name="artifacts/1")
        self.stub.search_artifacts.return_value = (
            experiment_state_service_pb2.ListArtifactsResponse(
                artifacts=[returned], next_page_token="tok-2"
            )
        )

        artifacts, next_token = artifact.list_artifacts(
            self.stub, "experiments/123", filter_query='tags:"eval"', page_size=50
        )

        self.assertEqual(list(artifacts), [returned])
        self.assertEqual(next_token, "tok-2")
        self.stub.list_artifacts.assert_not_called()
        self.stub.search_artifacts.assert_called_once()
        request = self.stub.search_artifacts.call_args.args[0]
        self.assertEqual(request.parent, "experiments/123")
        self.assertEqual(request.filter, 'tags:"eval"')
        self.assertEqual(request.page_size, 50)
        self.assertEqual(request.page_token, "")

    def test_strongly_consistent_uses_list_artifacts(self) -> None:
        self.stub.list_artifacts.return_value = experiment_state_service_pb2.ListArtifactsResponse(
            artifacts=[], next_page_token=""
        )

        artifacts, next_token = artifact.list_artifacts(
            self.stub,
            "experiments/123/workUnits/1",
            strongly_consistent=True,
            page_token="tok-1",
        )

        self.assertEqual(list(artifacts), [])
        self.assertEqual(next_token, "")
        self.stub.search_artifacts.assert_not_called()
        self.stub.list_artifacts.assert_called_once()
        request = self.stub.list_artifacts.call_args.args[0]
        self.assertEqual(request.parent, "experiments/123/workUnits/1")
        self.assertEqual(request.filter, "")
        self.assertEqual(request.page_size, 100)
        self.assertEqual(request.page_token, "tok-1")

    def test_invalid_page_size_raises_before_rpc(self) -> None:
        for strongly_consistent in (False, True):
            with self.subTest(strongly_consistent=strongly_consistent):
                with self.assertRaisesRegex(TypeError, "Invalid page_size type"):
                    artifact.list_artifacts(
                        self.stub,
                        "experiments/123",
                        strongly_consistent=strongly_consistent,
                        page_size=True,
                    )
                with self.assertRaisesRegex(ValueError, "Invalid page_size"):
                    artifact.list_artifacts(
                        self.stub,
                        "experiments/123",
                        strongly_consistent=strongly_consistent,
                        page_size=-5,
                    )
        self.stub.search_artifacts.assert_not_called()
        self.stub.list_artifacts.assert_not_called()

    def test_propagates_rpc_errors_unchanged(self) -> None:
        for strongly_consistent, rpc_name in (
            (False, "search_artifacts"),
            (True, "list_artifacts"),
        ):
            with self.subTest(strongly_consistent=strongly_consistent):
                err = grpc.RpcError()
                getattr(self.stub, rpc_name).side_effect = err
                with self.assertRaises(grpc.RpcError) as ctx:
                    artifact.list_artifacts(
                        self.stub, "experiments/123", strongly_consistent=strongly_consistent
                    )
                self.assertIs(ctx.exception, err)


class DeleteArtifactTest(unittest.TestCase):
    def test_delete_artifact_calls_rpc(self) -> None:
        stub = mock.create_autospec(experiment_state_api.ExperimentStateGRpcApi, instance=True)
        stub.delete_artifact.return_value = empty_pb2.Empty()

        artifact.delete_artifact(stub, "artifacts/456")

        stub.delete_artifact.assert_called_once_with(
            experiment_state_service_pb2.DeleteArtifactRequest(name="artifacts/456")
        )

    def test_delete_artifact_propagates_rpc_error_unchanged(self) -> None:
        stub = mock.create_autospec(experiment_state_api.ExperimentStateGRpcApi, instance=True)
        err = grpc.RpcError()
        stub.delete_artifact.side_effect = err

        with self.assertRaises(grpc.RpcError) as ctx:
            artifact.delete_artifact(stub, "artifacts/456")
        self.assertIs(ctx.exception, err)


if __name__ == "__main__":
    unittest.main()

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

# pylint: disable=too-many-lines  # 1-to-1 test suite for oversized artifact.py; TODO: split alongside artifact.py

"""Unit tests for xm_cloud.artifact against compiled protobuf messages."""

import copy
import os
import pickle
import traceback
import types
import unittest
import warnings
from typing import Any
from unittest import mock

import grpc
from google.protobuf import empty_pb2, field_mask_pb2
from xmanager_cloud.experiment_state_server import experiment_state_api
from xmanager_cloud.experiment_state_server.proto import (
    api_pb2 as experiment_state_service_pb2,
    artifact_pb2,
    url_pb2,
)
from xmanager_cloud.xid_service.proto import messages_pb2 as xid_messages_pb2

from xm_cloud import artifact

_INVALID_RELATIVE_RESOURCE_NAMES: tuple[str, ...] = (
    "/evil.com",
    "experiments/123/",
    "experiments//123",
    "../admin",
    "./experiments/123",
    "experiments/../admin",
    "experiments/123/.",
    "\\evil.com",
    "experiments/123?tok=SECRET",
    "experiments/123#SECRET",
    "user@host/123",
)


class ArtifactWrapperTest(unittest.TestCase):
    def test_name_and_id_from_legacy_parent_qualified_name(self) -> None:
        art = artifact.Artifact(artifact_pb2.Artifact(name="experiments/123/artifacts/456"))

        self.assertEqual(art.name, "experiments/123/artifacts/456")
        self.assertEqual(art.id, 456)

    def test_id_parses_canonical_artifact_name_and_max_int64(self) -> None:
        max_int64 = (1 << 63) - 1
        for name, expected in (("artifacts/789", 789), (f"artifacts/{max_int64}", max_int64)):
            with self.subTest(name=name):
                art = artifact.Artifact(artifact_pb2.Artifact(name=name))
                self.assertEqual(art.id, expected)

    def test_id_raises_on_empty_name(self) -> None:
        art = artifact.Artifact(artifact_pb2.Artifact())

        with self.assertRaisesRegex(ValueError, "Artifact name is empty"):
            _ = art.id

    def test_id_rejects_wrong_collections_non_canonical_ints_and_never_echoes_secrets(self) -> None:
        bad_names = (
            "experiments/123",
            "experiments/123/workUnits/99",
            "456",
            "/artifacts/456",
            "experiments//artifacts/456",
            "artifacts/456/",
            "artifacts/not-an-int",
            "artifacts/0",
            "artifacts/01",
            "artifacts/-42",
            "artifacts/+42",
            "artifacts/4_5_6",
            "artifacts/ 456\r\n",
            "experiments/1 2/artifacts/456",
            "experiments/123 /artifacts/456",
            "experiments/1\x00/artifacts/456",
            "artifacts/\u0661\u0662\u0663",
            "artifacts/\uff11\uff12\uff13",
            f"artifacts/{1 << 63}",
            "artifacts/" + "9" * 5000,
            "artifacts/1?token=SUPERSECRET\x1b[31m",
            "../artifacts/456",
            "./artifacts/456",
            "experiments/../artifacts/456",
            "user@host/artifacts/456",
            "a\\b/artifacts/456",
            "a?tok=SUPERSECRET/artifacts/456",
            "a#frag/artifacts/456",
        )
        for bad_name in bad_names:
            with self.subTest(name=bad_name[:40]):
                art = artifact.Artifact(artifact_pb2.Artifact(name=bad_name))
                with self.assertRaisesRegex(
                    ValueError, r"^Invalid artifact resource name\.$"
                ) as ctx:
                    _ = art.id
                self.assertNotIn("SUPERSECRET", str(ctx.exception))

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
        self.assertIsNotNone(art.payload_value)
        if art.payload_value is not None:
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

    def test_additional_info_property_present_and_absent(self) -> None:
        with_info = artifact.Artifact(
            artifact_pb2.Artifact(
                name="artifacts/1",
                additional_info=artifact_pb2.Artifact.AdditionalInfo(title="Legacy", text="body"),
            )
        )
        without_info = artifact.Artifact(artifact_pb2.Artifact(name="artifacts/2"))

        self.assertEqual(
            with_info.additional_info,
            artifact_pb2.Artifact.AdditionalInfo(title="Legacy", text="body"),
        )
        self.assertIsNone(without_info.additional_info)

    def test_dynamic_getattr_raises_for_unknown_and_sentinel_attributes(self) -> None:
        art = artifact.Artifact(artifact_pb2.Artifact(name="artifacts/1"))

        for attr in (
            "nonexistent",
            "bogus_artifact",
            "text_artifact_artifact",
            "_artifact",
            "unspecified",
            "unspecified_artifact",
            "__custom_dunder__",
        ):
            with self.subTest(attr=attr):
                with self.assertRaisesRegex(AttributeError, f"no attribute '{attr}'"):
                    getattr(art, attr)

    def test_copy_deepcopy_pickle_and_uninitialized_instance_avoid_recursion(self) -> None:
        proto = artifact_pb2.Artifact(
            name="artifacts/42",
            lifecycle_phase=artifact_pb2.Artifact.LifecyclePhase.OUTPUT,
            payload=artifact_pb2.ArtifactPayload(
                text=artifact_pb2.TextArtifact(title="Summary", text="hello")
            ),
        )
        art = artifact.Artifact(proto)

        for label, clone in (
            ("copy", copy.copy(art)),
            ("deepcopy", copy.deepcopy(art)),
            ("pickle", pickle.loads(pickle.dumps(art))),
        ):
            with self.subTest(protocol=label):
                self.assertEqual(clone.id, 42)
                self.assertEqual(clone.name, "artifacts/42")
                self.assertEqual(clone.type, "text")
                self.assertEqual(clone.text.text, "hello")
                self.assertEqual(clone.lifecycle_phase, "OUTPUT")

        uninit = artifact.Artifact.__new__(artifact.Artifact)
        for attr in ("__setstate__", "nonexistent", "text"):
            with self.subTest(uninitialized_attr=attr):
                with self.assertRaises(AttributeError):
                    getattr(uninit, attr)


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

        self.assertIsInstance(artifacts, list)
        self.assertEqual(artifacts, [returned])
        self.assertEqual(next_token, "tok-2")
        self.stub.list_artifacts.assert_not_called()
        self.stub.search_artifacts.assert_called_once_with(
            experiment_state_service_pb2.ListArtifactsRequest(
                parent="experiments/123",
                filter='tags:"eval"',
                page_token="",
                page_size=50,
            ),
            timeout=None,
        )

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

        self.assertIsInstance(artifacts, list)
        self.assertEqual(artifacts, [])
        self.assertEqual(next_token, "")
        self.stub.search_artifacts.assert_not_called()
        self.stub.list_artifacts.assert_called_once_with(
            experiment_state_service_pb2.ListArtifactsRequest(
                parent="experiments/123/workUnits/1",
                filter="",
                page_token="tok-1",
                page_size=100,
            ),
            timeout=None,
        )

    def test_accepts_page_size_zero_and_max_int32_boundaries(self) -> None:
        max_int32 = (1 << 31) - 1
        for page_size in (0, max_int32):
            with self.subTest(page_size=page_size):
                self.stub.reset_mock(return_value=True, side_effect=True)
                self.stub.search_artifacts.return_value = (
                    experiment_state_service_pb2.ListArtifactsResponse(
                        artifacts=[], next_page_token=""
                    )
                )
                artifacts, next_token = artifact.list_artifacts(
                    self.stub, "experiments/123", page_size=page_size
                )
                self.assertIsInstance(artifacts, list)
                self.assertEqual(artifacts, [])
                self.assertEqual(next_token, "")
                self.stub.list_artifacts.assert_not_called()
                self.stub.search_artifacts.assert_called_once_with(
                    experiment_state_service_pb2.ListArtifactsRequest(
                        parent="experiments/123",
                        filter="",
                        page_token="",
                        page_size=page_size,
                    ),
                    timeout=None,
                )

    def test_forwards_explicit_and_zero_timeout_and_enforces_keyword_only_args(self) -> None:
        returned = artifact_pb2.Artifact(name="artifacts/9")
        for strongly_consistent, rpc_name, other_name in (
            (False, "search_artifacts", "list_artifacts"),
            (True, "list_artifacts", "search_artifacts"),
        ):
            for timeout in (7.5, 0.0):
                with self.subTest(strongly_consistent=strongly_consistent, timeout=timeout):
                    self.stub.reset_mock(return_value=True, side_effect=True)
                    getattr(
                        self.stub, rpc_name
                    ).return_value = experiment_state_service_pb2.ListArtifactsResponse(
                        artifacts=[returned], next_page_token="tok-next"
                    )
                    artifacts, next_token = artifact.list_artifacts(
                        self.stub,
                        "experiments/123",
                        strongly_consistent=strongly_consistent,
                        timeout=timeout,
                    )
                    self.assertIsInstance(artifacts, list)
                    self.assertEqual(artifacts, [returned])
                    self.assertEqual(next_token, "tok-next")
                    getattr(self.stub, other_name).assert_not_called()
                    getattr(self.stub, rpc_name).assert_called_once_with(
                        experiment_state_service_pb2.ListArtifactsRequest(
                            parent="experiments/123",
                            filter="",
                            page_token="",
                            page_size=100,
                        ),
                        timeout=timeout,
                    )
        with self.subTest(positional_optional_arg=True):
            self.stub.reset_mock(return_value=True, side_effect=True)
            list_fn: Any = artifact.list_artifacts
            with self.assertRaises(TypeError):
                list_fn(self.stub, "experiments/123", 'tags:"eval"')
            self.stub.search_artifacts.assert_not_called()
            self.stub.list_artifacts.assert_not_called()

    def test_invalid_page_size_raises_before_rpc(self) -> None:
        bad_types: tuple[Any, ...] = (True, False, "10", 1.5, None)
        bad_values: tuple[int, ...] = (-1, 1 << 31, 10**5000, -(10**5000))
        for strongly_consistent in (False, True):
            for bad_type in bad_types:
                with self.subTest(strongly_consistent=strongly_consistent, bad_type=bad_type):
                    self.stub.reset_mock(return_value=True, side_effect=True)
                    with self.assertRaisesRegex(TypeError, "Invalid page_size type"):
                        artifact.list_artifacts(
                            self.stub,
                            "experiments/123",
                            strongly_consistent=strongly_consistent,
                            page_size=bad_type,
                        )
                    self.stub.search_artifacts.assert_not_called()
                    self.stub.list_artifacts.assert_not_called()
            for bad_val in bad_values:
                with self.subTest(
                    strongly_consistent=strongly_consistent,
                    bad_val_bits=bad_val.bit_length(),
                ):
                    self.stub.reset_mock(return_value=True, side_effect=True)
                    with self.assertRaisesRegex(ValueError, "Invalid page_size: must be between 0"):
                        artifact.list_artifacts(
                            self.stub,
                            "experiments/123",
                            strongly_consistent=strongly_consistent,
                            page_size=bad_val,
                        )
                    self.stub.search_artifacts.assert_not_called()
                    self.stub.list_artifacts.assert_not_called()

    def test_invalid_parent_filter_or_page_token_raises_before_rpc(self) -> None:
        bad_parent_types: tuple[Any, ...] = (None, 123, b"experiments/1", b"\xff")
        for bad_parent in bad_parent_types:
            with self.subTest(bad_parent_type=type(bad_parent).__name__):
                self.stub.reset_mock(return_value=True, side_effect=True)
                with self.assertRaisesRegex(TypeError, "parent_resource_name must be a str"):
                    artifact.list_artifacts(self.stub, bad_parent)
                self.stub.search_artifacts.assert_not_called()
                self.stub.list_artifacts.assert_not_called()

        bad_parent_values = (
            "",
            "   ",
            "experiments/1 2",
            "experiments/123 ",
            "experiments/1\x00",
            "experiments/1\r\n",
            "experiments/\ud800",
        )
        for bad_parent in bad_parent_values:
            with self.subTest(bad_parent=repr(bad_parent)):
                self.stub.reset_mock(return_value=True, side_effect=True)
                with self.assertRaisesRegex(
                    ValueError,
                    r"parent_resource_name must be a non-empty printable string without whitespace\.",
                ):
                    artifact.list_artifacts(self.stub, bad_parent)
                self.stub.search_artifacts.assert_not_called()
                self.stub.list_artifacts.assert_not_called()

        for bad_parent in _INVALID_RELATIVE_RESOURCE_NAMES:
            with self.subTest(bad_relative_parent=bad_parent):
                self.stub.reset_mock(return_value=True, side_effect=True)
                with self.assertRaisesRegex(
                    ValueError, r"parent_resource_name must be a valid relative resource name\."
                ) as ctx:
                    artifact.list_artifacts(self.stub, bad_parent)
                self.assertNotIn("SECRET", str(ctx.exception))
                self.stub.search_artifacts.assert_not_called()
                self.stub.list_artifacts.assert_not_called()

        list_fn: Any = artifact.list_artifacts
        bad_optional_vals: tuple[Any, ...] = (0, False, [], b"tok", b"\xff")
        for field_name in ("filter_query", "page_token"):
            for bad_val in bad_optional_vals:
                with self.subTest(field=field_name, bad_val=repr(bad_val)):
                    self.stub.reset_mock(return_value=True, side_effect=True)
                    with self.assertRaisesRegex(TypeError, f"{field_name} must be a str or None"):
                        list_fn(self.stub, "experiments/123", **{field_name: bad_val})
                    self.stub.search_artifacts.assert_not_called()
                    self.stub.list_artifacts.assert_not_called()
            with self.subTest(field=field_name, bad_val="surrogate"):
                self.stub.reset_mock(return_value=True, side_effect=True)
                with self.assertRaisesRegex(ValueError, f"{field_name} must be valid UTF-8"):
                    list_fn(self.stub, "experiments/123", **{field_name: "\ud800"})
                self.stub.search_artifacts.assert_not_called()
                self.stub.list_artifacts.assert_not_called()

    def test_propagates_rpc_errors_unchanged(self) -> None:
        expected_req = experiment_state_service_pb2.ListArtifactsRequest(
            parent="experiments/123", filter="", page_token="", page_size=100
        )
        for strongly_consistent, rpc_name, other_name in (
            (False, "search_artifacts", "list_artifacts"),
            (True, "list_artifacts", "search_artifacts"),
        ):
            with self.subTest(strongly_consistent=strongly_consistent):
                self.stub.reset_mock(return_value=True, side_effect=True)
                err = grpc.RpcError()
                getattr(self.stub, rpc_name).side_effect = err
                with self.assertRaises(grpc.RpcError) as ctx:
                    artifact.list_artifacts(
                        self.stub, "experiments/123", strongly_consistent=strongly_consistent
                    )
                self.assertIs(ctx.exception, err)
                getattr(self.stub, rpc_name).assert_called_once_with(expected_req, timeout=None)
                getattr(self.stub, other_name).assert_not_called()


class DeleteArtifactTest(unittest.TestCase):
    def setUp(self) -> None:
        super().setUp()
        self.stub = mock.create_autospec(experiment_state_api.ExperimentStateGRpcApi, instance=True)

    def test_delete_artifact_calls_rpc_and_returns_none(self) -> None:
        self.stub.delete_artifact.return_value = empty_pb2.Empty()
        delete_fn: Any = artifact.delete_artifact

        result = delete_fn(self.stub, "artifacts/456")

        self.assertIsNone(result)
        self.stub.delete_artifact.assert_called_once_with(
            experiment_state_service_pb2.DeleteArtifactRequest(name="artifacts/456"),
            timeout=None,
        )

    def test_delete_artifact_forwards_keyword_only_timeout_and_rejects_positional(self) -> None:
        delete_fn: Any = artifact.delete_artifact
        for timeout in (7.5, 0.0):
            with self.subTest(timeout=timeout):
                self.stub.reset_mock(return_value=True, side_effect=True)
                self.stub.delete_artifact.return_value = empty_pb2.Empty()
                result = delete_fn(self.stub, "artifacts/456", timeout=timeout)
                self.assertIsNone(result)
                self.stub.delete_artifact.assert_called_once_with(
                    experiment_state_service_pb2.DeleteArtifactRequest(name="artifacts/456"),
                    timeout=timeout,
                )
        with self.subTest(positional_timeout=True):
            self.stub.reset_mock(return_value=True, side_effect=True)
            with self.assertRaises(TypeError):
                delete_fn(self.stub, "artifacts/456", 7.5)
            self.stub.delete_artifact.assert_not_called()

    def test_delete_artifact_rejects_invalid_name_before_rpc(self) -> None:
        bad_names: tuple[Any, ...] = (None, 456, b"artifacts/456", b"\xff")
        for bad_name in bad_names:
            with self.subTest(bad_type=type(bad_name).__name__):
                self.stub.reset_mock(return_value=True, side_effect=True)
                with self.assertRaisesRegex(TypeError, "artifact_name must be a str"):
                    artifact.delete_artifact(self.stub, bad_name)
                self.stub.delete_artifact.assert_not_called()
        for bad_name in (
            "",
            "   ",
            "artifacts/1 2",
            "artifacts/456 ",
            "artifacts/1\x00",
            "artifacts/1\r\n",
            "artifacts/\ud800",
        ):
            with self.subTest(bad_val=repr(bad_name)):
                self.stub.reset_mock(return_value=True, side_effect=True)
                with self.assertRaisesRegex(
                    ValueError,
                    r"artifact_name must be a non-empty printable string without whitespace\.",
                ):
                    artifact.delete_artifact(self.stub, bad_name)
                self.stub.delete_artifact.assert_not_called()

        for bad_name in _INVALID_RELATIVE_RESOURCE_NAMES:
            with self.subTest(bad_relative_name=bad_name):
                self.stub.reset_mock(return_value=True, side_effect=True)
                with self.assertRaisesRegex(
                    ValueError, r"artifact_name must be a valid relative resource name\."
                ) as ctx:
                    artifact.delete_artifact(self.stub, bad_name)
                self.assertNotIn("SECRET", str(ctx.exception))
                self.stub.delete_artifact.assert_not_called()

    def test_delete_artifact_propagates_rpc_error_unchanged(self) -> None:
        err = grpc.RpcError()
        self.stub.delete_artifact.side_effect = err

        with self.assertRaises(grpc.RpcError) as ctx:
            artifact.delete_artifact(self.stub, "artifacts/456")
        self.assertIs(ctx.exception, err)
        self.stub.delete_artifact.assert_called_once_with(
            experiment_state_service_pb2.DeleteArtifactRequest(name="artifacts/456"),
            timeout=None,
        )


class CreateArtifactTest(unittest.TestCase):
    def setUp(self) -> None:
        super().setUp()
        self.stub = mock.create_autospec(experiment_state_api.ExperimentStateGRpcApi, instance=True)
        self.enterContext(mock.patch.dict(os.environ, {}, clear=True))

    def _stub_created(self, proto: artifact_pb2.Artifact) -> None:
        self.stub.reset_mock(return_value=True, side_effect=True)
        self.stub.create_artifact.return_value = proto

    def _assert_create_error(
        self,
        exc_type: type[Exception],
        regex: str,
        call_kwargs: dict[str, Any],
        *,
        parent: Any = "experiments/123",
        forbidden_secret: str = "",
    ) -> None:
        self.stub.reset_mock(return_value=True, side_effect=True)
        with self.assertRaisesRegex(exc_type, regex) as ctx:
            artifact.create_artifact(self.stub, parent, **call_kwargs)
        if forbidden_secret:
            formatted = "".join(
                traceback.format_exception(type(ctx.exception), ctx.exception, None)
            )
            self.assertNotIn(forbidden_secret, formatted)
        self.stub.create_artifact.assert_not_called()

    def _expected_text_request(
        self,
        *,
        text: str = "hi",
        title: str = "",
        url: str = "/experiments/123",
        lifecycle_phase: int = artifact_pb2.Artifact.LifecyclePhase.INPUT,
    ) -> experiment_state_service_pb2.CreateArtifactRequest:
        return experiment_state_service_pb2.CreateArtifactRequest(
            parent="experiments/123",
            artifact=artifact_pb2.Artifact(
                url=url_pb2.Url(url=url),
                lifecycle_phase=lifecycle_phase,
                additional_info=artifact_pb2.Artifact.AdditionalInfo(text=text, title=title),
                payload=artifact_pb2.ArtifactPayload(
                    text=artifact_pb2.TextArtifact(text=text, title=title)
                ),
            ),
        )

    def test_create_text_artifact_with_full_metadata_and_ui_url(self) -> None:
        returned = artifact_pb2.Artifact(
            name="artifacts/456",
            lifecycle_phase=artifact_pb2.Artifact.LifecyclePhase.INPUT,
            payload=artifact_pb2.ArtifactPayload(
                text=artifact_pb2.TextArtifact(text="returned", title="My Title")
            ),
        )
        self._stub_created(returned)
        acls = xid_messages_pb2.XidAcls(
            readers=[xid_messages_pb2.XidAcls.Role(user="user@example.com")]
        )
        with mock.patch.dict(
            os.environ, {"XMANAGER_UI_URL": "  https://xmc.example.com:65535/  "}, clear=True
        ):
            art = artifact.create_artifact(
                self.stub,
                "experiments/123",
                text="hello",
                title="My Title",
                mime_type="text/plain",
                tags=(t for t in ("tag1", "tag2")),
                notes="note1",
                data_type=artifact_pb2.Artifact.DataType.TEXT,
                acls=acls,
            )

        self.assertEqual((art.id, art.name, art.text.text), (456, "artifacts/456", "returned"))
        expected = experiment_state_service_pb2.CreateArtifactRequest(
            parent="experiments/123",
            artifact=artifact_pb2.Artifact(
                url=url_pb2.Url(url="https://xmc.example.com:65535/experiments/123"),
                lifecycle_phase=artifact_pb2.Artifact.LifecyclePhase.INPUT,
                mime_type="text/plain",
                acls=acls,
                tags=["tag1", "tag2"],
                notes="note1",
                data_type=artifact_pb2.Artifact.DataType.TEXT,
                additional_info=artifact_pb2.Artifact.AdditionalInfo(
                    text="hello", title="My Title"
                ),
                payload=artifact_pb2.ArtifactPayload(
                    text=artifact_pb2.TextArtifact(text="hello", title="My Title")
                ),
            ),
        )
        self.stub.create_artifact.assert_called_once_with(expected, timeout=None)

    def test_create_normalizes_xmanager_ui_url_for_default_artifact_url(self) -> None:
        cases: tuple[tuple[dict[str, str], str], ...] = (
            ({}, "/experiments/123"),
            ({"XMANAGER_UI_URL": "   "}, "/experiments/123"),
            (
                {"XMANAGER_UI_URL": "https://xmc.example.com"},
                "https://xmc.example.com/experiments/123",
            ),
            ({"XMANAGER_UI_URL": "http://localhost:1///"}, "http://localhost:1/experiments/123"),
            ({"XMANAGER_UI_URL": "https://[::1]:8080/"}, "https://[::1]:8080/experiments/123"),
        )
        for env, expected_url in cases:
            with self.subTest(env=env):
                self._stub_created(artifact_pb2.Artifact(name="artifacts/1"))
                with mock.patch.dict(os.environ, env, clear=True):
                    art = artifact.create_artifact(self.stub, "experiments/123", text="body")
                self.assertEqual(art.id, 1)
                self.stub.create_artifact.assert_called_once_with(
                    self._expected_text_request(text="body", url=expected_url), timeout=None
                )

    def test_create_text_dict_preserves_dict_title_without_mutating_caller_dict(self) -> None:
        cases = (
            ({"text": "body", "title": "Dict Title"}, "Outer Title", "Dict Title"),
            ({"text": "body", "title": ""}, "Outer Title", ""),
            ({"text": "body"}, "Outer Title", "Outer Title"),
        )
        for payload_dict, outer_title, expected_title in cases:
            with self.subTest(expected_title=expected_title):
                snapshot = dict(payload_dict)
                self._stub_created(artifact_pb2.Artifact(name="artifacts/2"))
                art = artifact.create_artifact(
                    self.stub, "experiments/123", text=payload_dict, title=outer_title
                )
                self.assertEqual(art.id, 2)
                self.assertEqual(payload_dict, snapshot)
                self.stub.create_artifact.assert_called_once_with(
                    self._expected_text_request(text="body", title=expected_title), timeout=None
                )

    def test_create_typed_payload_variants(self) -> None:
        pb = artifact_pb2
        ap, ua, cs = pb.ArtifactPayload, pb.UrlArtifact, pb.CodeSourceArtifact
        mx, ch, url, ai = (
            pb.ManagedXprofArtifact,
            pb.ChartArtifact,
            url_pb2.Url,
            pb.Artifact.AdditionalInfo,
        )
        default_url = url(url="/experiments/123")
        cases: list[
            tuple[
                str,
                dict[str, Any],
                artifact_pb2.ArtifactPayload,
                url_pb2.Url,
                artifact_pb2.Artifact.AdditionalInfo | None,
            ]
        ] = [
            (
                "url_with_metadata_and_ignored_title",
                {
                    "url": "https://d.co",
                    "display_name": "D",
                    "icon": "i",
                    "title": "X",
                    "tags": [],
                    "data_type": 0,
                    "additional_info": None,
                },
                ap(url=ua(url="https://d.co", display_name="D", icon="i")),
                url(url="https://d.co", display_name="D", icon="i"),
                None,
            ),
            (
                "url_dict_minimal",
                {"url": {"url": "https://m.co"}},
                ap(url=ua(url="https://m.co")),
                url(url="https://m.co"),
                None,
            ),
            (
                "url_dict_kwarg_override",
                {"url": {"url": "https://x.co", "icon": "old"}, "icon": "new"},
                ap(url=ua(url="https://x.co", icon="new")),
                url(url="https://x.co", icon="new"),
                None,
            ),
            (
                "url_proto_with_metadata",
                {"url": url(url="https://dash.co", display_name="Dash", icon="link", priority=5)},
                ap(url=ua(url="https://dash.co", display_name="Dash", icon="link")),
                url(url="https://dash.co", display_name="Dash", icon="link", priority=5),
                None,
            ),
            (
                "url_proto_minimal",
                {"url": url(url="https://min.co")},
                ap(url=ua(url="https://min.co")),
                url(url="https://min.co"),
                None,
            ),
            (
                "url_proto_kwarg_override",
                {
                    "url": url(url="https://x.co", display_name="Old", icon="i", priority=3),
                    "display_name": "New",
                },
                ap(url=ua(url="https://x.co", display_name="New", icon="i")),
                url(url="https://x.co", display_name="New", icon="i", priority=3),
                None,
            ),
            (
                "url_clear_icon",
                {"url": {"url": "https://x.co", "icon": "old"}, "icon": ""},
                ap(url=ua(url="https://x.co")),
                url(url="https://x.co"),
                None,
            ),
            (
                "code_empty_url",
                {"code_source": "x=1", "url": ""},
                ap(code_source=cs(code_block="x=1")),
                default_url,
                ai(code_block="x=1"),
            ),
            (
                "chart_clear_metrics",
                {"chart": {"metric_names": ["a"]}, "metric_names": []},
                ap(chart=ch()),
                default_url,
                None,
            ),
            (
                "code_source_with_sibling_url",
                {"code_source": "print(1)", "url": "https://c.co", "title": "Code"},
                ap(code_source=cs(title="Code", code_block="print(1)", code_url="https://c.co")),
                url(url="https://c.co"),
                ai(title="Code", code_block="print(1)"),
            ),
            (
                "code_source_with_sibling_url_proto",
                {
                    "code_source": "print(1)",
                    "url": url(url="https://c.co", display_name="D", icon="i", priority=5),
                    "title": "Code",
                },
                ap(code_source=cs(title="Code", code_block="print(1)", code_url="https://c.co")),
                url(url="https://c.co"),
                ai(title="Code", code_block="print(1)"),
            ),
            (
                "code_source_empty_code_url_falls_back_to_sibling_url",
                {"code_source": {"code_block": "x=1", "code_url": ""}, "url": "https://s.co"},
                ap(code_source=cs(code_block="x=1", code_url="https://s.co")),
                url(url="https://s.co"),
                ai(code_block="x=1"),
            ),
            (
                "code_source_without_url_uses_default",
                {"code_source": "x=1", "title": "Code"},
                ap(code_source=cs(title="Code", code_block="x=1")),
                default_url,
                ai(title="Code", code_block="x=1"),
            ),
            (
                "code_source_dict_preserves_explicit_code_url",
                {
                    "code_source": {"code_block": "x=1", "code_url": "https://e.co"},
                    "url": "https://s.co",
                    "title": "Code",
                },
                ap(code_source=cs(title="Code", code_block="x=1", code_url="https://e.co")),
                url(url="https://e.co"),
                ai(title="Code", code_block="x=1"),
            ),
            (
                "managed_xprof_dict_and_ignored_title",
                {"managed_xprof": {"display_name": "run-bs8", "run_group": "gemma"}, "title": "X"},
                ap(managed_xprof=mx(display_name="run-bs8", run_group="gemma")),
                url(url="/experiments/123", display_name="run-bs8"),
                None,
            ),
            (
                "managed_xprof_empty_display_name",
                {"managed_xprof": {"run_group": "gemma"}},
                ap(managed_xprof=mx(run_group="gemma")),
                default_url,
                None,
            ),
            (
                "chart_dict_with_tuple_metrics",
                {"chart": {"metric_names": ("train/loss", "eval/loss")}, "title": "Loss"},
                ap(chart=ch(title="Loss", metric_names=["train/loss", "eval/loss"])),
                default_url,
                None,
            ),
            (
                "chart_top_level_metric_names",
                {"chart": {}, "metric_names": ("train/loss",), "title": "Top"},
                ap(chart=ch(title="Top", metric_names=["train/loss"])),
                default_url,
                None,
            ),
            (
                "chart_dict_with_empty_metrics",
                {"chart": {"metric_names": []}},
                ap(chart=ch()),
                default_url,
                None,
            ),
        ]
        for label, call_kwargs, expected_payload, expected_url, expected_ai in cases:
            with self.subTest(case=label):
                self._stub_created(pb.Artifact(name="artifacts/42", payload=expected_payload))
                art = artifact.create_artifact(self.stub, "experiments/123", **call_kwargs)
                self.assertEqual((art.id, art.type), (42, expected_payload.WhichOneof("type")))
                expected_art = pb.Artifact(
                    url=expected_url,
                    lifecycle_phase=pb.Artifact.LifecyclePhase.INPUT,
                    payload=expected_payload,
                )
                if expected_ai is not None:
                    expected_art.additional_info.CopyFrom(expected_ai)
                expected_req = experiment_state_service_pb2.CreateArtifactRequest(
                    parent="experiments/123", artifact=expected_art
                )
                self.stub.create_artifact.assert_called_once_with(expected_req, timeout=None)

    def test_create_maps_valid_lifecycle_phase_values(self) -> None:
        lp = artifact_pb2.Artifact.LifecyclePhase
        valid_cases: tuple[tuple[Any, int, str], ...] = (
            (None, lp.INPUT, "INPUT"),
            ("INPUT", lp.INPUT, "INPUT"),
            ("LIFECYCLE_PHASE_EXECUTION", lp.EXECUTION, "EXECUTION"),
            ("LIFECYCLE_PHASE_OUTPUT", lp.OUTPUT, "OUTPUT"),
            (
                "LIFECYCLE_PHASE_UNSPECIFIED",
                lp.LIFECYCLE_PHASE_UNSPECIFIED,
                "LIFECYCLE_PHASE_UNSPECIFIED",
            ),
            (0, lp.LIFECYCLE_PHASE_UNSPECIFIED, "LIFECYCLE_PHASE_UNSPECIFIED"),
            (2, lp.EXECUTION, "EXECUTION"),
        )
        for phase_in, phase_out, expected_name in valid_cases:
            with self.subTest(valid_phase=phase_in):
                self._stub_created(
                    artifact_pb2.Artifact(name="artifacts/1", lifecycle_phase=phase_out)
                )
                art = artifact.create_artifact(
                    self.stub, "experiments/123", text="hi", lifecycle_phase=phase_in
                )
                self.assertEqual((art.id, art.lifecycle_phase), (1, expected_name))
                self.stub.create_artifact.assert_called_once_with(
                    self._expected_text_request(lifecycle_phase=phase_out), timeout=None
                )

    def test_create_rejects_invalid_lifecycle_phase_before_rpc(self) -> None:
        for bad_phase in (True, False, 1.5, b"INPUT"):
            with self.subTest(bad_type=repr(bad_phase)):
                self._assert_create_error(
                    TypeError,
                    "Invalid lifecycle_phase type",
                    {"text": "hi", "lifecycle_phase": bad_phase},
                )
        bad_vals: tuple[Any, ...] = (
            "",
            "UNKNOWN",
            "LIFECYCLE_PHASE_UNKNOWN",
            "INPUT\x00EVIL",
            "LIFECYCLE_PHASE_LIFECYCLE_PHASE_UNSPECIFIED",
            -1,
            999,
            10**5000,
        )
        for bad_phase in bad_vals:
            with self.subTest(bad_val=str(type(bad_phase).__name__)):
                self._assert_create_error(
                    ValueError,
                    r"^Invalid lifecycle_phase\.$",
                    {"text": "hi", "lifecycle_phase": bad_phase},
                )

    def test_create_rejects_invalid_ui_url_without_echoing_secrets_before_rpc(self) -> None:
        scheme_msg = "must be an http:// or https:// URL"
        delim_msg = "credentials, a query, or a fragment"
        malformed_msg = "malformed URL or invalid port"
        ws_msg = "whitespace or non-printable"
        bad_urls: tuple[tuple[str, str, str], ...] = (
            ("ftp://xmc.example.com/secret-tok", scheme_msg, "secret-tok"),
            ("javascript:alert(1)", scheme_msg, ""),
            ("https://:8080", scheme_msg, ""),
            ("https://user:secret-tok@xmc.example.com", delim_msg, "secret-tok"),
            ("https://xmc.example.com?token=secret-tok", delim_msg, "secret-tok"),
            ("https://xmc.example.com#secret-tok", delim_msg, "secret-tok"),
            ("https://xmc.example.com?", delim_msg, ""),
            ("https://xmc.example.com#", delim_msg, ""),
            ("https://evil.com\\good.com", malformed_msg, "evil.com"),
            ("https://xmc.example.com/a://b", malformed_msg, ""),
            ("https://xmc.example.com:", malformed_msg, ""),
            ("https://[::1]:", malformed_msg, ""),
            ("https://[secret-host]", malformed_msg, "secret-host"),
            ("https://xmc.example.com:65536", malformed_msg, ""),
            ("https://xmc.example.com:secret-port", malformed_msg, "secret-port"),
            ("https://xmc.example.com:0", "port must be between 1 and 65535", ""),
            ("https://xmc.example.com /path", ws_msg, ""),
            ("https://xmc.example.com\r\nX-Injected: 1", ws_msg, ""),
            ("https://xmc.example.com/\x1bevil", ws_msg, ""),
            ("https://xmc.example.com/\udcff", ws_msg, ""),
        )
        for bad_url, msg, secret in bad_urls:
            with self.subTest(bad_url=repr(bad_url)):
                with mock.patch.dict(os.environ, {"XMANAGER_UI_URL": bad_url}, clear=True):
                    self._assert_create_error(
                        ValueError, msg, {"text": "hi"}, forbidden_secret=secret
                    )
        with self.subTest(url_artifact_validates_ambient_ui_url=True):
            with mock.patch.dict(
                os.environ, {"XMANAGER_UI_URL": "ftp://bad.example.com"}, clear=True
            ):
                self._assert_create_error(
                    ValueError, scheme_msg, {"url": "https://dash.example.com"}
                )

    def test_create_rejects_invalid_payloads_and_output_only_fields_before_rpc(self) -> None:
        utf8 = "must be valid UTF-8"
        val_cases: tuple[tuple[str, dict[str, Any], str], ...] = (
            ("empty_text", {"text": ""}, "text is required"),
            ("empty_url", {"url": ""}, "url is required"),
            ("empty_code", {"code_source": ""}, "code_block is required"),
            ("chart_not_dict", {"chart": "bad"}, "chart payload must be a dictionary"),
            ("multi_payload", {"text": "a", "url": "https://x"}, "Only one artifact payload"),
            ("missing", {"title": "Only"}, "Could not determine artifact payload type"),
            (
                "none_ai_only",
                {"additional_info": None},
                "Could not determine artifact payload type",
            ),
            ("empty_url_proto", {"url": url_pb2.Url(url="")}, "url is required"),
            (
                "output_xprof",
                {"managed_xprof": {"run_group": "g", "xprof": {"xprof_url": "\ud800"}}},
                "Unsupported field for managed_xprof",
            ),
            ("surrogate_text", {"text": "\ud800"}, f"text {utf8}"),
            (
                "surrogate_metric",
                {"chart": {"metric_names": ["\ud800"]}},
                f"metric_names item {utf8}",
            ),
            ("surrogate_url", {"code_source": "x=1", "url": "\ud800"}, f"url {utf8}"),
            (
                "surrogate_unused_url",
                {"code_source": {"code_block": "x=1", "code_url": "https://ok"}, "url": "\ud800"},
                f"url {utf8}",
            ),
        )
        for label, call_kwargs, regex in val_cases:
            with self.subTest(val_err=label):
                self._assert_create_error(ValueError, regex, call_kwargs)
        with self.subTest(unknown_key=True):
            self._assert_create_error(
                ValueError,
                "Unsupported field for text",
                {"text": {"text": "hi", "SECRET_KEY": "v"}},
                forbidden_secret="SECRET_KEY",
            )
        for bad_field, bad_val in (
            ("status", 10**5000),
            ("status", True),
            ("chart", {"title": "\ud800"}),
            ("error_message", "e"),
        ):
            with self.subTest(output_only_chart=bad_field, val_type=type(bad_val).__name__):
                self._assert_create_error(
                    ValueError,
                    "Unsupported field for chart payload",
                    {"chart": {"metric_names": ["loss"], bad_field: bad_val}},
                )

        unexp_cases: tuple[dict[str, Any], ...] = (
            {"text": "hi", "invalid_arg": "v"},
            {"chart": {"metric_names": ["loss"]}, "status": 1},
            {"managed_xprof": {"run_group": "g"}, "xprof": {}},
        )
        for call_kwargs in unexp_cases:
            with self.subTest(unexpected=sorted(call_kwargs)):
                self._assert_create_error(TypeError, "unexpected keyword arguments", call_kwargs)

        m_err = "metric_names must be an iterable of strings"
        spoof_url = types.SimpleNamespace(url="https://s", display_name="D", icon="i", priority=5)
        type_cases: list[tuple[str, dict[str, Any], str]] = [
            ("non_str_key", {"text": {123: "v"}}, "text payload keys must be strings"),
            ("spoof_url", {"url": spoof_url}, "url must be a str or Url proto"),
            (
                "spoof_sibling_url",
                {"code_source": "x=1", "url": spoof_url},
                "url must be a str or Url proto",
            ),
            ("bytes_text", {"text": b"hi"}, "text must be a str"),
            ("int_url", {"url": 123}, "url must be a str"),
            (
                "bad_ov",
                {"url": {"url": "https://x", "icon": 123}, "icon": "i"},
                "icon must be a str",
            ),
            (
                "bad_u",
                {"code_source": {"code_block": "x", "code_url": "https://ok"}, "url": 123},
                "url must be a str",
            ),
            *(
                (f"dn_{v!r}", {"url": "https://x", "display_name": v}, "display_name must be a str")
                for v in (b"X", None, 0, False)
            ),
            *(
                (f"surl_{v!r}", {"code_source": "x=1", "url": v}, "url must be a str")
                for v in (b"https://x", 0, False, None, b"")
            ),
            *(
                (
                    f"c_{v!r}",
                    {"code_source": {"code_block": "x", "code_url": v}, "url": "https://s"},
                    "code_url must be a str",
                )
                for v in (0, False, None, b"")
            ),
            *((f"tm_{v!r}", {"chart": {}, "metric_names": v}, m_err) for v in ("loss", None, "")),
            *(
                (f"m_{type(v).__name__}", {"chart": {"metric_names": v}}, m_err)
                for v in ("loss", bytearray(), memoryview(b""), {"loss": 1})
            ),
        ]
        for label, call_kwargs, regex in type_cases:
            with self.subTest(type_err=label):
                self._assert_create_error(TypeError, regex, call_kwargs)

    def test_create_rejects_invalid_metadata_types_and_utf8_before_rpc(self) -> None:
        meta_err = self._assert_create_error
        for bad_dt in (-1, 9999, 10**5000):
            with self.subTest(bad_data_type_bits=bad_dt.bit_length()):
                meta_err(ValueError, r"^Invalid data_type\.$", {"text": "hi", "data_type": bad_dt})
        for bad_dt_type in (True, False, "", "TEXT"):
            with self.subTest(bad_data_type_type=repr(bad_dt_type)):
                meta_err(
                    TypeError, "Invalid data_type type", {"text": "hi", "data_type": bad_dt_type}
                )
        for bad_acls in (False, 123, {"readers": [{"user": b"u@example.com"}]}):
            with self.subTest(bad_acls=type(bad_acls).__name__):
                meta_err(
                    TypeError,
                    "acls must be an XidAcls proto or None",
                    {"text": "hi", "acls": bad_acls},
                )
        for field in ("notes", "mime_type", "title"):
            with self.subTest(surrogate_field=field):
                meta_err(
                    ValueError, f"{field} must be valid UTF-8", {"text": "hi", field: "\ud800"}
                )
            for bad_val in (0, False, b""):
                with self.subTest(field=field, bad_val=repr(bad_val)):
                    meta_err(
                        TypeError, f"{field} must be a str or None", {"text": "hi", field: bad_val}
                    )
        bad_tags_vals: tuple[Any, ...] = (
            "abc",
            "",
            b"",
            bytearray(),
            bytearray(b"a"),
            memoryview(b""),
            {"a": 1},
            0,
            False,
        )
        for bad_tags in bad_tags_vals:
            with self.subTest(bad_tags=repr(bad_tags)):
                meta_err(
                    TypeError,
                    "tags must be an iterable of strings",
                    {"text": "hi", "tags": bad_tags},
                )
        for exc_type, regex, bad_tags in (
            (TypeError, "tags item must be a str", [123]),
            (ValueError, "tags item must be valid UTF-8", ["\ud800"]),
        ):
            with self.subTest(bad_tag_item=repr(bad_tags)):
                meta_err(exc_type, regex, {"text": "hi", "tags": bad_tags})

    def test_create_rejects_invalid_parent_before_rpc(self) -> None:
        err = self._assert_create_error
        bad_types: tuple[Any, ...] = (None, 123, b"experiments/1")
        for bad_type in bad_types:
            with self.subTest(bad_type=type(bad_type).__name__):
                err(
                    TypeError, "parent_resource_name must be a str", {"text": "hi"}, parent=bad_type
                )
        ws_msg = r"parent_resource_name must be a non-empty printable string without whitespace\."
        for bad_parent in ("", "   ", "experiments/1 2", "experiments/1\x00", "experiments/\ud800"):
            with self.subTest(bad_val=repr(bad_parent)):
                err(ValueError, ws_msg, {"text": "hi"}, parent=bad_parent)
        rel_msg = r"parent_resource_name must be a valid relative resource name\."
        for bad_parent in _INVALID_RELATIVE_RESOURCE_NAMES:
            with self.subTest(bad_relative_parent=bad_parent):
                err(
                    ValueError,
                    rel_msg,
                    {"text": "hi"},
                    parent=bad_parent,
                    forbidden_secret="SECRET",
                )

    def test_create_forwards_keyword_only_timeout_and_rejects_positional(self) -> None:
        expected_req = self._expected_text_request()
        for timeout in (7.5, 0.0):
            with self.subTest(timeout=timeout):
                self._stub_created(artifact_pb2.Artifact(name="artifacts/7"))
                art = artifact.create_artifact(
                    self.stub, "experiments/123", text="hi", timeout=timeout
                )
                self.assertEqual(art.id, 7)
                self.stub.create_artifact.assert_called_once_with(expected_req, timeout=timeout)
        with self.subTest(positional_timeout=True):
            self.stub.reset_mock(return_value=True, side_effect=True)
            create_fn: Any = artifact.create_artifact
            with self.assertRaises(TypeError):
                create_fn(self.stub, "experiments/123", 7.5, text="hi")
            self.stub.create_artifact.assert_not_called()

    def test_create_propagates_rpc_error_unchanged(self) -> None:
        err = grpc.RpcError()
        self.stub.create_artifact.side_effect = err
        with self.assertRaises(grpc.RpcError) as ctx:
            artifact.create_artifact(self.stub, "experiments/123", text="hi")
        self.assertIs(ctx.exception, err)
        self.stub.create_artifact.assert_called_once_with(
            self._expected_text_request(), timeout=None
        )

    def test_create_converts_legacy_additional_info_dict_and_proto(self) -> None:
        pb, url = artifact_pb2, url_pb2.Url
        ai, ap = pb.Artifact.AdditionalInfo, pb.ArtifactPayload
        cs, txt, d_url = pb.CodeSourceArtifact, pb.TextArtifact, url(url="/experiments/123")
        cases: list[tuple[str, dict[str, Any], Any, url_pb2.Url, Any]] = [
            (
                "dict_text_outer_title",
                {"additional_info": {"title": "Dict", "text": "t"}, "title": "Out"},
                ap(text=txt(title="Out", text="t")),
                d_url,
                ai(title="Out", text="t"),
            ),
            (
                "dict_text_dict_title",
                {"additional_info": {"title": "FromDict", "text": "b"}},
                ap(text=txt(title="FromDict", text="b")),
                d_url,
                ai(title="FromDict", text="b"),
            ),
            (
                "proto_text",
                {"additional_info": ai(title="PT", text="pb")},
                ap(text=txt(title="PT", text="pb")),
                d_url,
                ai(title="PT", text="pb"),
            ),
            (
                "proto_code_url_str",
                {
                    "additional_info": ai(title="P", code_block="c"),
                    "title": "O",
                    "url": "https://s.co",
                },
                ap(code_source=cs(title="O", code_block="c", code_url="https://s.co")),
                url(url="https://s.co"),
                ai(title="O", code_block="c"),
            ),
            (
                "proto_code_url_proto",
                {
                    "additional_info": ai(title="P", code_block="c"),
                    "url": url(url="https://p.co", display_name="D", icon="i", priority=4),
                },
                ap(code_source=cs(title="P", code_block="c", code_url="https://p.co")),
                url(url="https://p.co"),
                ai(title="P", code_block="c"),
            ),
            (
                "proto_code_no_url",
                {"additional_info": ai(title="P", code_block="c")},
                ap(code_source=cs(title="P", code_block="c")),
                d_url,
                ai(title="P", code_block="c"),
            ),
            (
                "dict_code_empty_url",
                {"additional_info": {"code_block": "c"}, "url": ""},
                ap(code_source=cs(code_block="c")),
                d_url,
                ai(code_block="c"),
            ),
        ]
        for label, call_kwargs, expected_payload, expected_url, expected_ai in cases:
            with self.subTest(case=label):
                ai_in = call_kwargs.get("additional_info")
                ai_snapshot = copy.deepcopy(ai_in) if isinstance(ai_in, dict) else None
                self._stub_created(pb.Artifact(name="artifacts/11", payload=expected_payload))
                art = artifact.create_artifact(self.stub, "experiments/123", **call_kwargs)
                self.assertEqual((art.id, art.type), (11, expected_payload.WhichOneof("type")))
                if ai_snapshot is not None:
                    self.assertEqual(ai_in, ai_snapshot)
                expected_req = experiment_state_service_pb2.CreateArtifactRequest(
                    parent="experiments/123",
                    artifact=pb.Artifact(
                        url=expected_url,
                        lifecycle_phase=pb.Artifact.LifecyclePhase.INPUT,
                        additional_info=expected_ai,
                        payload=expected_payload,
                    ),
                )
                self.stub.create_artifact.assert_called_once_with(expected_req, timeout=None)

    def test_create_rejects_invalid_legacy_additional_info_before_rpc(self) -> None:
        ai, err = artifact_pb2.Artifact.AdditionalInfo, self._assert_create_error
        need, both = "must contain text or code_block", "Cannot specify both legacy"
        p, u8, sr = "additional_info.", "must be valid UTF-8", "must be a str"
        val_cases: tuple[tuple[str, dict[str, Any], str], ...] = (
            ("both", {"additional_info": {"text": "a", "code_block": "b"}}, "cannot specify both"),
            ("empty_dict", {"additional_info": {"title": "E"}}, need),
            ("empty_proto", {"additional_info": ai(title="E")}, need),
            ("empty_code_proto", {"additional_info": ai(code_block="")}, need),
            ("mix_with_text", {"additional_info": {"text": "x"}, "text": "y"}, both),
            (
                "empty_code_url",
                {"additional_info": {"text": "h", "code_block": ""}, "url": "u"},
                both,
            ),
            ("empty_proto_url", {"additional_info": ai(code_block=""), "url": "https://s"}, both),
            ("sur_title", {"additional_info": {"title": "\ud800", "text": "x"}}, f"{p}title {u8}"),
            ("sur_text", {"additional_info": {"text": "\ud800"}}, f"{p}text {u8}"),
            ("sur_code", {"additional_info": {"code_block": "\ud800"}}, f"{p}code_block {u8}"),
            ("sur_url", {"additional_info": {"code_block": "x=1"}, "url": "\ud800"}, f"url {u8}"),
        )
        for label, call_kwargs, regex in val_cases:
            with self.subTest(val_err=label):
                err(ValueError, regex, call_kwargs)
        with self.subTest(unknown_key=True):
            err(
                ValueError,
                "Unsupported field for legacy additional_info",
                {"additional_info": {"text": "x", "SECRET_KEY": "v"}},
                forbidden_secret="SECRET_KEY",
            )
        spoof_ai = types.SimpleNamespace(WhichOneof=lambda _: "text", title="", text="x")
        bad_containers: tuple[Any, ...] = ("invalid", 123, False, [], spoof_ai)
        for bad_c in bad_containers:
            with self.subTest(bad_container=type(bad_c).__name__):
                err(
                    TypeError,
                    "additional_info must be a dict or Artifact.AdditionalInfo",
                    {"additional_info": bad_c},
                )
        for label, call_kwargs, regex in (
            ("non_str_key", {"additional_info": {123: "v"}}, f"{p[:-1]} keys must be strings"),
            ("bad_title", {"additional_info": {"title": 0, "text": "x"}}, f"{p}title {sr}"),
            ("bad_text", {"additional_info": {"text": False}}, f"{p}text {sr}"),
            ("truthy_text", {"additional_info": {"text": 123}}, f"{p}text {sr}"),
            ("bad_code", {"additional_info": {"code_block": b""}}, f"{p}code_block {sr}"),
            ("none_text", {"additional_info": {"text": None}}, f"{p}text {sr}"),
        ):
            with self.subTest(bad_dict_val=label):
                err(TypeError, regex, call_kwargs)
        for bad_url in (0, False, None, b"", types.SimpleNamespace(url="https://x")):
            with self.subTest(bad_sibling_url=type(bad_url).__name__):
                err(
                    TypeError,
                    "url must be a str or Url proto",
                    {"additional_info": {"code_block": "x=1"}, "url": bad_url},
                )

    def test_create_emits_no_deprecation_warnings(self) -> None:
        self._stub_created(artifact_pb2.Artifact(name="artifacts/9"))
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always", DeprecationWarning)
            writable = artifact._build_payload_writable_fields()
            art = artifact.create_artifact(
                self.stub, "experiments/123", chart={"metric_names": ["loss"]}, title="Loss"
            )
        self.assertEqual(writable, artifact._PAYLOAD_WRITABLE_FIELDS)
        self.assertEqual(art.id, 9)
        self.assertEqual([w for w in caught if issubclass(w.category, DeprecationWarning)], [])


_NULLABLE_UPDATE_FIELDS: tuple[str, ...] = (
    "lifecycle_phase",
    "data_type",
    "mime_type",
    "acls",
    "tags",
    "additional_info",
)


class UpdateArtifactTest(unittest.TestCase):
    def setUp(self) -> None:
        super().setUp()
        self.stub = mock.create_autospec(experiment_state_api.ExperimentStateGRpcApi, instance=True)
        self.enterContext(mock.patch.dict(os.environ, {}, clear=True))

    def _stub_updated(self, proto: artifact_pb2.Artifact) -> None:
        self.stub.reset_mock(return_value=True, side_effect=True)
        self.stub.update_artifact.return_value = proto

    def _assert_update_error(
        self,
        exc_type: type[Exception],
        regex: str,
        call_kwargs: dict[str, Any],
        *,
        name: Any = "artifacts/456",
        forbidden_secret: str = "",
    ) -> None:
        self.stub.reset_mock(return_value=True, side_effect=True)
        with self.assertRaisesRegex(exc_type, regex) as ctx:
            artifact.update_artifact(self.stub, name, **call_kwargs)
        if forbidden_secret:
            formatted = "".join(
                traceback.format_exception(type(ctx.exception), ctx.exception, None)
            )
            self.assertNotIn(forbidden_secret, formatted)
        self.stub.update_artifact.assert_not_called()

    def _assert_update_req(
        self, art: artifact_pb2.Artifact, paths: list[str], *, timeout: float | None = None
    ) -> None:
        expected = experiment_state_service_pb2.UpdateArtifactRequest(
            artifact=art, update_mask=field_mask_pb2.FieldMask(paths=paths)
        )
        self.stub.update_artifact.assert_called_once_with(expected, timeout=timeout)

    def test_update_metadata_fields_and_falsy_clear_values(self) -> None:
        pb, nm = artifact_pb2, "artifacts/456"
        acls = xid_messages_pb2.XidAcls(readers=[xid_messages_pb2.XidAcls.Role(user="u@ex.com")])
        self._stub_updated(pb.Artifact(name=nm, notes="new"))
        art = artifact.update_artifact(
            self.stub,
            nm,
            notes="new",
            mime_type="text/plain",
            lifecycle_phase="OUTPUT",
            data_type=pb.Artifact.DataType.TEXT,
            tags=("u",),
            acls=acls,
        )
        self.assertEqual((art.id, art.name, art.type), (456, nm, "unspecified"))
        self._assert_update_req(
            pb.Artifact(
                name=nm,
                lifecycle_phase=pb.Artifact.LifecyclePhase.OUTPUT,
                data_type=pb.Artifact.DataType.TEXT,
                mime_type="text/plain",
                acls=acls,
                tags=["u"],
                notes="new",
            ),
            ["lifecycle_phase", "data_type", "mime_type", "acls", "tags", "notes"],
        )
        with self.subTest(falsy_clear_values_included_and_none_omitted=True):
            self._stub_updated(pb.Artifact(name=nm))
            art2 = artifact.update_artifact(
                self.stub,
                nm,
                lifecycle_phase=0,
                data_type=0,
                mime_type="",
                tags=[],
                notes="",
                acls=None,
            )
            self.assertEqual(art2.id, 456)
            self._assert_update_req(
                pb.Artifact(
                    name=nm, lifecycle_phase=0, data_type=0, mime_type="", tags=[], notes=""
                ),
                ["lifecycle_phase", "data_type", "mime_type", "tags", "notes"],
            )
        with self.subTest(none_metadata_fields_omitted=True):
            self._stub_updated(pb.Artifact(name=nm, notes="n"))
            art3 = artifact.update_artifact(
                self.stub, nm, notes="n", **dict.fromkeys(_NULLABLE_UPDATE_FIELDS)
            )
            self.assertEqual(art3.id, 456)
            self._assert_update_req(pb.Artifact(name=nm, notes="n"), ["notes"])

    def test_update_text_payload_on_canonical_name_preserves_existing_url(self) -> None:
        pb = artifact_pb2
        tp = pb.ArtifactPayload(text=pb.TextArtifact(text="new", title="Up"))
        ai = pb.Artifact.AdditionalInfo(text="new", title="Up")
        for res_name in ("artifacts/456", "experiments/123/artifacts_other/456"):
            with self.subTest(name=res_name):
                self._stub_updated(pb.Artifact(name="artifacts/456", payload=tp))
                with mock.patch.dict(os.environ, {"XMANAGER_UI_URL": "ftp://ignored"}, clear=True):
                    art = artifact.update_artifact(self.stub, res_name, text="new", title="Up")
                self.assertEqual((art.id, art.type), (456, "text"))
                self._assert_update_req(
                    pb.Artifact(name=res_name, payload=tp, additional_info=ai),
                    ["payload", "additional_info"],
                )

    def test_update_text_payload_on_legacy_parent_name_updates_url(self) -> None:
        pb, leg = artifact_pb2, "experiments/123/artifacts/456"
        tp = pb.ArtifactPayload(text=pb.TextArtifact(text="new", title="Up"))
        ai = pb.Artifact.AdditionalInfo(text="new", title="Up")
        for env, expected_url in (
            ({"XMANAGER_UI_URL": "https://xmc.co/"}, "https://xmc.co/experiments/123"),
            ({}, "/experiments/123"),
        ):
            with self.subTest(env=env):
                self._stub_updated(pb.Artifact(name=leg))
                with mock.patch.dict(os.environ, env, clear=True):
                    art = artifact.update_artifact(self.stub, leg, text="new", title="Up")
                self.assertEqual(art.id, 456)
                self._assert_update_req(
                    pb.Artifact(
                        name=leg, url=url_pb2.Url(url=expected_url), payload=tp, additional_info=ai
                    ),
                    ["payload", "url", "additional_info"],
                )
        with self.subTest(malformed_ui_url_raises_on_payload=True):
            with mock.patch.dict(os.environ, {"XMANAGER_UI_URL": "ftp://bad.co"}, clear=True):
                self._assert_update_error(
                    ValueError, "must be an http:// or https:// URL", {"text": "new"}, name=leg
                )
        u_ok = url_pb2.Url(url="https://ok")
        for label, call_kwargs, expected_art, expected_paths in (
            ("notes_only", {"notes": "n"}, pb.Artifact(name=leg, notes="n"), ["notes"]),
            ("standalone_url_proto", {"url": u_ok}, pb.Artifact(name=leg, url=u_ok), ["url"]),
        ):
            with self.subTest(non_payload_ignores_bad_ui_url=label):
                self._stub_updated(expected_art)
                with mock.patch.dict(os.environ, {"XMANAGER_UI_URL": "ftp://ignored"}, clear=True):
                    art = artifact.update_artifact(self.stub, leg, **call_kwargs)
                self.assertEqual(art.id, 456)
                self._assert_update_req(expected_art, expected_paths)

    def test_update_code_source_and_legacy_additional_info_with_url_proto(self) -> None:
        pb, u, nm = artifact_pb2, url_pb2.Url, "artifacts/456"
        ai, cs, ap, art_cls = (
            pb.Artifact.AdditionalInfo,
            pb.CodeSourceArtifact,
            pb.ArtifactPayload,
            pb.Artifact,
        )
        p_all = ["payload", "url", "additional_info"]

        def cs_art(title: str, block: str, c_url: str = "https://c.co") -> artifact_pb2.Artifact:
            kw: dict[str, Any] = {"url": u(url=c_url)} if c_url else {}
            return art_cls(
                name=nm,
                payload=ap(code_source=cs(title=title, code_block=block, code_url=c_url)),
                additional_info=ai(title=title, code_block=block),
                **kw,
            )

        u_drop = u(url="https://c.co", display_name="D", icon="i", priority=4)
        p_ai = ["payload", "additional_info"]

        def run(
            label: str, kw: dict[str, Any], exp: artifact_pb2.Artifact, paths: list[str]
        ) -> None:
            with self.subTest(case=label):
                snaps = {k: copy.deepcopy(v) for k, v in kw.items() if isinstance(v, dict)}
                self._stub_updated(exp)
                art = artifact.update_artifact(self.stub, nm, **kw)
                self.assertEqual(art.id, 456)
                for k, snap in snaps.items():
                    self.assertEqual(kw[k], snap)
                self._assert_update_req(exp, paths)

        run(
            "cs_url",
            {"code_source": "p(1)", "title": "C", "url": u_drop},
            cs_art("C", "p(1)"),
            p_all,
        )
        run(
            "cs_dict",
            {"code_source": {}, "code_block": "p(1)", "url": u_drop},
            cs_art("", "p(1)"),
            p_all,
        )
        run(
            "ai_code_proto",
            {"additional_info": ai(title="L", code_block="p(2)"), "url": u(url="https://c.co")},
            cs_art("L", "p(2)"),
            p_all,
        )
        run(
            "ai_code_dict",
            {"additional_info": {"title": "DC", "code_block": "p(3)"}, "url": u_drop},
            cs_art("DC", "p(3)"),
            p_all,
        )
        run("cs_empty_url", {"code_source": "p(1)", "url": u(url="")}, cs_art("", "p(1)", ""), p_ai)
        run(
            "ai_text_dict_with_url",
            {"additional_info": {"text": "body"}, "url": u(url="https://ov.co")},
            art_cls(
                name=nm,
                url=u(url="https://ov.co"),
                payload=ap(text=pb.TextArtifact(text="body")),
                additional_info=ai(text="body"),
            ),
            ["payload", "additional_info", "url"],
        )

    def test_update_url_and_payload_only_variants(self) -> None:
        pb, u, nm, leg = artifact_pb2, url_pb2.Url, "artifacts/456", "experiments/123/artifacts/456"
        ap, ua, mx, ch = (
            pb.ArtifactPayload,
            pb.UrlArtifact,
            pb.ManagedXprofArtifact,
            pb.ChartArtifact,
        )
        a_cls, pu = pb.Artifact, ["payload", "url"]

        def check(
            label: str, kw: dict[str, Any], exp: artifact_pb2.Artifact, paths: list[str]
        ) -> None:
            with self.subTest(case=label):
                self._stub_updated(exp)
                art = artifact.update_artifact(self.stub, exp.name, **kw)
                self.assertEqual(
                    (art.id, art.type), (456, exp.payload.WhichOneof("type") or "unspecified")
                )
                self._assert_update_req(exp, paths)

        leg_u = u(url="http://legacy", display_name="Legacy", icon="Icon", priority=5)
        ov_u = u(url="http://override", display_name="Override")
        xprof = {"display_name": "run-bs8", "run_group": "gemma"}
        xp_p = ap(managed_xprof=mx(**xprof))
        u_dict = {"url": "https://n", "display_name": "N", "icon": "i"}
        txt_p = ap(text=pb.TextArtifact(text="b", title="T"))
        txt_ai = pb.Artifact.AdditionalInfo(text="b", title="T")
        check("legacy_url_alone", {"url": leg_u}, a_cls(name=nm, url=leg_u), ["url"])
        check(
            "legacy_url_with_payload",
            {"text": "b", "title": "T", "url": ov_u},
            a_cls(name=leg, url=ov_u, payload=txt_p, additional_info=txt_ai),
            ["payload", "url", "additional_info"],
        )
        check(
            "string_url",
            {"url": "http://new"},
            a_cls(name=nm, url=u(url="http://new"), payload=ap(url=ua(url="http://new"))),
            pu,
        )
        check(
            "url_dict_meta_ignores_title",
            {"url": u_dict, "title": "X"},
            a_cls(name=nm, url=u(**u_dict), payload=ap(url=ua(**u_dict))),
            pu,
        )
        check(
            "xprof_legacy_dn",
            {"managed_xprof": xprof, "title": "X"},
            a_cls(name=leg, url=u(url="/experiments/123", display_name="run-bs8"), payload=xp_p),
            pu,
        )
        check(
            "canonical_chart",
            {"chart": {"metric_names": ["loss"]}},
            a_cls(name=nm, payload=ap(chart=ch(metric_names=["loss"]))),
            ["payload"],
        )
        check(
            "canonical_xprof", {"managed_xprof": xprof}, a_cls(name=nm, payload=xp_p), ["payload"]
        )

    def test_update_rejects_invalid_inputs_and_orphan_title_before_rpc(self) -> None:
        err, u = self._assert_update_error, url_pb2.Url
        spoof_url = types.SimpleNamespace(url="https://s", display_name="D", icon="i", priority=5)
        spoof_ai = types.SimpleNamespace(WhichOneof=lambda _: "text", title="", text="x")
        all_none = {"notes": None, **dict.fromkeys(_NULLABLE_UPDATE_FIELDS)}
        u_err, unexp, t_err = (
            "url must be a str or Url proto",
            "unexpected keyword",
            "tags must be an iterable",
        )
        acls_err, ai_err = "acls must be an XidAcls proto or None", "additional_info must be a dict"
        val_cases: tuple[tuple[str, dict[str, Any], str], ...] = (
            ("no_args", {}, "At least one field must be specified"),
            ("all_none", all_none, "At least one field"),
            ("empty_url_proto", {"url": u(url="")}, "url is required"),
            ("empty_url_proto_dn", {"url": u(display_name="D")}, "url is required"),
            ("empty_cs_url", {"code_source": "", "url": u(url="")}, "code_block is required"),
            ("sur_notes", {"notes": "\ud800"}, "notes must be valid UTF-8"),
            ("sur_mime", {"mime_type": "\ud800"}, "mime_type must be valid UTF-8"),
            ("sur_title", {"text": "hi", "title": "\ud800"}, "title must be valid UTF-8"),
            ("sur_tag", {"tags": ["\ud800"]}, "tags item must be valid UTF-8"),
            ("sur_url", {"url": "\ud800"}, "url must be valid UTF-8"),
            ("bad_phase_huge", {"lifecycle_phase": 10**5000}, r"^Invalid lifecycle_phase\.$"),
            ("bad_dt_huge", {"data_type": 10**5000}, r"^Invalid data_type\.$"),
            ("out_only", {"chart": {"metric_names": ["l"], "status": True}}, "Unsupported field"),
            ("str_url_and_text", {"text": "hi", "url": "https://x"}, "Only one artifact payload"),
            ("spoof_url_text", {"text": "hi", "url": spoof_url}, "Only one artifact payload"),
        )
        for label, call_kwargs, regex in val_cases:
            with self.subTest(val_err=label):
                err(ValueError, regex, call_kwargs)
        with self.subTest(empty_url_proto_with_text_legacy_name=True):
            err(
                ValueError,
                "url is required",
                {"text": "hi", "url": u(url="")},
                name="experiments/123/artifacts/456",
            )
        with self.subTest(bad_ai_key=True):
            err(
                ValueError,
                "Unsupported field",
                {"additional_info": {"text": "x", "SECRET": "v"}},
                forbidden_secret="SECRET",
            )

        type_cases: tuple[tuple[str, dict[str, Any], str], ...] = (
            ("unexpected_arg", {"notes": "n", "invalid_arg": "v"}, unexp),
            ("orphan_title", {"notes": "n", "title": "Orphan"}, rf"{unexp}.*title"),
            ("orphan_title_none", {"notes": "n", "title": None}, rf"{unexp}.*title"),
            ("legacy_url_extra", {"url": u(url="https://x"), "display_name": "D"}, unexp),
            ("legacy_url_title", {"url": u(url="https://x"), "title": "T"}, rf"{unexp}.*title"),
            ("spoof_url", {"url": spoof_url}, u_err),
            ("spoof_code_url", {"code_source": "x=1", "url": spoof_url}, u_err),
            ("none_code_url", {"code_source": "x=1", "url": None}, u_err),
            ("false_code_url", {"code_source": "x=1", "url": False}, u_err),
            ("none_cs_url", {"code_source": None, "url": u(url="")}, "code_source must be a str"),
            ("none_dn", {"url": "https://x", "display_name": None}, "display_name must be a str"),
            ("spoof_ai_url", {"additional_info": {"code_block": "x"}, "url": spoof_url}, u_err),
            ("none_ai_url", {"additional_info": {"code_block": "x"}, "url": None}, u_err),
            ("int_url", {"url": 123}, u_err),
            ("none_url", {"url": None}, u_err),
            ("spoof_ai", {"additional_info": spoof_ai}, ai_err),
            ("falsy_notes", {"notes": 0}, "notes must be a str"),
            ("falsy_mime", {"mime_type": False}, "mime_type must be a str"),
            ("falsy_title", {"text": "hi", "title": 0}, "title must be a str or None"),
            ("bad_acls", {"acls": False}, acls_err),
            ("dict_acls", {"acls": {"readers": []}}, acls_err),
            ("bad_phase_bool", {"lifecycle_phase": False}, "Invalid lifecycle_phase type"),
            ("bad_dt_bool", {"data_type": False}, "Invalid data_type type"),
            ("bad_dt_empty", {"data_type": ""}, "Invalid data_type type"),
            ("bad_ai_type", {"additional_info": "bad"}, ai_err),
            ("bad_tags_str", {"tags": ""}, t_err),
            ("bad_tags_ba", {"tags": bytearray()}, t_err),
            ("bad_tags_dict", {"tags": {"a": 1}}, t_err),
            ("bad_tags_item", {"tags": [123]}, "tags item must be a str"),
        )
        for label, call_kwargs, regex in type_cases:
            with self.subTest(type_err=label):
                err(TypeError, regex, call_kwargs)

        for bad_t in (None, 123, b"artifacts/1"):
            with self.subTest(bad_name_type=type(bad_t).__name__):
                err(TypeError, "artifact_resource_name must be a str", {"notes": "n"}, name=bad_t)
        ws_re = "non-empty printable string without whitespace"
        for bad_n in ("", "artifacts/1 2", "artifacts/1\x00"):
            with self.subTest(bad_name_ws=repr(bad_n)):
                err(ValueError, ws_re, {"notes": "n"}, name=bad_n)
        for bad_n in _INVALID_RELATIVE_RESOURCE_NAMES:
            with self.subTest(bad_name_rel=bad_n):
                err(
                    ValueError,
                    "valid relative resource name",
                    {"notes": "n"},
                    name=bad_n,
                    forbidden_secret="SECRET",
                )

    def test_update_forwards_keyword_only_timeout_and_rejects_positional(self) -> None:
        expected_art = artifact_pb2.Artifact(name="artifacts/456", notes="n")
        for timeout in (7.5, 0.0):
            with self.subTest(timeout=timeout):
                self._stub_updated(expected_art)
                art = artifact.update_artifact(
                    self.stub, "artifacts/456", notes="n", timeout=timeout
                )
                self.assertEqual(art.id, 456)
                self._assert_update_req(expected_art, ["notes"], timeout=timeout)
        with self.subTest(positional_timeout=True):
            self.stub.reset_mock(return_value=True, side_effect=True)
            update_fn: Any = artifact.update_artifact
            with self.assertRaises(TypeError):
                update_fn(self.stub, "artifacts/456", 7.5, notes="n")
            self.stub.update_artifact.assert_not_called()

    def test_update_propagates_rpc_error_unchanged(self) -> None:
        err = grpc.RpcError()
        self.stub.update_artifact.side_effect = err
        with self.assertRaises(grpc.RpcError) as ctx:
            artifact.update_artifact(self.stub, "artifacts/456", notes="n")
        self.assertIs(ctx.exception, err)
        self._assert_update_req(artifact_pb2.Artifact(name="artifacts/456", notes="n"), ["notes"])


if __name__ == "__main__":
    unittest.main()

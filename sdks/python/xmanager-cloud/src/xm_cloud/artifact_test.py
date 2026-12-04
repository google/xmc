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

import copy
import os
import pickle
import unittest
from typing import Any
from unittest import mock

import grpc
from google.protobuf import empty_pb2
from xmanager_cloud.experiment_state_server import experiment_state_api
from xmanager_cloud.experiment_state_server.proto import (
    api_pb2 as experiment_state_service_pb2,
    artifact_pb2,
    url_pb2,
)
from xmanager_cloud.xid_service.proto import messages_pb2 as xid_messages_pb2

from xm_cloud import artifact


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
                tags=["tag1"],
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
                tags=["tag1"],
                notes="note1",
                data_type=artifact_pb2.Artifact.DataType.TEXT,
                payload=artifact_pb2.ArtifactPayload(
                    text=artifact_pb2.TextArtifact(text="hello", title="My Title")
                ),
            ),
        )
        self.stub.create_artifact.assert_called_once_with(expected, timeout=None)

    def test_create_text_dict_preserves_dict_title_and_blank_ui_url(self) -> None:
        for env in ({}, {"XMANAGER_UI_URL": "   "}, {"XMANAGER_UI_URL": "http://localhost:8080/"}):
            with self.subTest(env=env):
                self._stub_created(artifact_pb2.Artifact(name="artifacts/1"))
                with mock.patch.dict(os.environ, env, clear=True):
                    art = artifact.create_artifact(
                        self.stub,
                        "experiments/123",
                        text={"text": "body", "title": "Dict Title"},
                        title="Outer Title",
                    )
                self.assertEqual(art.id, 1)
                prefix = env.get("XMANAGER_UI_URL", "").strip().rstrip("/")
                expected = experiment_state_service_pb2.CreateArtifactRequest(
                    parent="experiments/123",
                    artifact=artifact_pb2.Artifact(
                        url=url_pb2.Url(url=f"{prefix}/experiments/123"),
                        lifecycle_phase=artifact_pb2.Artifact.LifecyclePhase.INPUT,
                        payload=artifact_pb2.ArtifactPayload(
                            text=artifact_pb2.TextArtifact(text="body", title="Dict Title")
                        ),
                    ),
                )
                self.stub.create_artifact.assert_called_once_with(expected, timeout=None)

    def test_create_url_code_source_managed_xprof_and_chart_payloads(self) -> None:
        cases: list[tuple[str, dict[str, Any], artifact_pb2.ArtifactPayload, url_pb2.Url]] = [
            (
                "url_with_metadata",
                {"url": "https://dash.example.com", "display_name": "Dash", "icon": "link"},
                artifact_pb2.ArtifactPayload(
                    url=artifact_pb2.UrlArtifact(
                        url="https://dash.example.com", display_name="Dash", icon="link"
                    )
                ),
                url_pb2.Url(url="https://dash.example.com", display_name="Dash", icon="link"),
            ),
            (
                "url_dict_minimal",
                {"url": {"url": "https://minimal.example.com"}},
                artifact_pb2.ArtifactPayload(
                    url=artifact_pb2.UrlArtifact(url="https://minimal.example.com")
                ),
                url_pb2.Url(url="https://minimal.example.com"),
            ),
            (
                "code_source_with_sibling_url",
                {"code_source": "print(1)", "url": "https://code.example.com", "title": "Code"},
                artifact_pb2.ArtifactPayload(
                    code_source=artifact_pb2.CodeSourceArtifact(
                        title="Code", code_block="print(1)", code_url="https://code.example.com"
                    )
                ),
                url_pb2.Url(url="https://code.example.com"),
            ),
            (
                "code_source_without_url_uses_default",
                {"code_source": "x = 1", "title": "Code"},
                artifact_pb2.ArtifactPayload(
                    code_source=artifact_pb2.CodeSourceArtifact(title="Code", code_block="x = 1")
                ),
                url_pb2.Url(url="/experiments/123"),
            ),
            (
                "code_source_dict_preserves_explicit_code_url",
                {
                    "code_source": {"code_block": "x = 1", "code_url": "https://explicit"},
                    "url": "https://sibling",
                    "title": "Code",
                },
                artifact_pb2.ArtifactPayload(
                    code_source=artifact_pb2.CodeSourceArtifact(
                        title="Code", code_block="x = 1", code_url="https://explicit"
                    )
                ),
                url_pb2.Url(url="https://explicit"),
            ),
            (
                "managed_xprof_dict",
                {"managed_xprof": {"display_name": "run-bs8", "run_group": "gemma"}},
                artifact_pb2.ArtifactPayload(
                    managed_xprof=artifact_pb2.ManagedXprofArtifact(
                        display_name="run-bs8", run_group="gemma"
                    )
                ),
                url_pb2.Url(url="/experiments/123", display_name="run-bs8"),
            ),
            (
                "managed_xprof_empty_display_name",
                {"managed_xprof": {"run_group": "gemma"}},
                artifact_pb2.ArtifactPayload(
                    managed_xprof=artifact_pb2.ManagedXprofArtifact(run_group="gemma")
                ),
                url_pb2.Url(url="/experiments/123"),
            ),
            (
                "chart_dict",
                {"chart": {"metric_names": ["train/loss", "eval/loss"]}, "title": "Loss"},
                artifact_pb2.ArtifactPayload(
                    chart=artifact_pb2.ChartArtifact(
                        title="Loss", metric_names=["train/loss", "eval/loss"]
                    )
                ),
                url_pb2.Url(url="/experiments/123"),
            ),
        ]
        for label, call_kwargs, expected_payload, expected_url in cases:
            with self.subTest(case=label):
                self._stub_created(
                    artifact_pb2.Artifact(name="artifacts/42", payload=expected_payload)
                )
                art = artifact.create_artifact(self.stub, "experiments/123", **call_kwargs)
                self.assertEqual(art.id, 42)
                self.assertEqual(art.type, expected_payload.WhichOneof("type"))
                expected_req = experiment_state_service_pb2.CreateArtifactRequest(
                    parent="experiments/123",
                    artifact=artifact_pb2.Artifact(
                        url=expected_url,
                        lifecycle_phase=artifact_pb2.Artifact.LifecyclePhase.INPUT,
                        payload=expected_payload,
                    ),
                )
                self.stub.create_artifact.assert_called_once_with(expected_req, timeout=None)

    def test_lifecycle_phase_mappings_and_validation(self) -> None:
        lp = artifact_pb2.Artifact.LifecyclePhase
        valid_cases: tuple[tuple[Any, int], ...] = (
            (None, lp.INPUT),
            ("INPUT", lp.INPUT),
            ("LIFECYCLE_PHASE_EXECUTION", lp.EXECUTION),
            ("LIFECYCLE_PHASE_OUTPUT", lp.OUTPUT),
            ("LIFECYCLE_PHASE_UNSPECIFIED", lp.LIFECYCLE_PHASE_UNSPECIFIED),
            (2, lp.EXECUTION),
        )
        for phase_in, phase_out in valid_cases:
            with self.subTest(valid_phase=phase_in):
                self._stub_created(artifact_pb2.Artifact(name="artifacts/1"))
                artifact.create_artifact(
                    self.stub, "experiments/123", text="hi", lifecycle_phase=phase_in
                )
                expected = experiment_state_service_pb2.CreateArtifactRequest(
                    parent="experiments/123",
                    artifact=artifact_pb2.Artifact(
                        url=url_pb2.Url(url="/experiments/123"),
                        lifecycle_phase=phase_out,
                        payload=artifact_pb2.ArtifactPayload(
                            text=artifact_pb2.TextArtifact(text="hi")
                        ),
                    ),
                )
                self.stub.create_artifact.assert_called_once_with(expected, timeout=None)

        bad_types: tuple[Any, ...] = (True, False, 1.5, b"INPUT")
        for bad_phase in bad_types:
            with self.subTest(bad_type=repr(bad_phase)):
                self.stub.reset_mock(return_value=True, side_effect=True)
                with self.assertRaisesRegex(TypeError, "Invalid lifecycle_phase type"):
                    artifact.create_artifact(
                        self.stub, "experiments/123", text="hi", lifecycle_phase=bad_phase
                    )
                self.stub.create_artifact.assert_not_called()

        bad_vals: tuple[Any, ...] = (
            "UNKNOWN",
            "LIFECYCLE_PHASE_UNKNOWN",
            "INPUT\x00EVIL",
            "LIFECYCLE_PHASE_LIFECYCLE_PHASE_UNSPECIFIED",
            999,
            10**5000,
        )
        for bad_phase in bad_vals:
            with self.subTest(bad_val=str(type(bad_phase).__name__)):
                self.stub.reset_mock(return_value=True, side_effect=True)
                with self.assertRaisesRegex(ValueError, r"^Invalid lifecycle_phase\.$"):
                    artifact.create_artifact(
                        self.stub, "experiments/123", text="hi", lifecycle_phase=bad_phase
                    )
                self.stub.create_artifact.assert_not_called()

    def test_invalid_ui_url_raises_without_echoing_secrets_before_rpc(self) -> None:
        bad_urls: tuple[tuple[str, str, str], ...] = (
            ("javascript:alert(1)", "must be an http:// or https:// URL", ""),
            ("https://:8080", "must be an http:// or https:// URL", ""),
            (
                "https://user:secret-tok@xmc.example.com",
                "credentials, a query, or a fragment",
                "secret-tok",
            ),
            (
                "https://xmc.example.com?token=secret-tok",
                "credentials, a query, or a fragment",
                "secret-tok",
            ),
            (
                "https://xmc.example.com#secret-tok",
                "credentials, a query, or a fragment",
                "secret-tok",
            ),
            ("https://xmc.example.com?", "credentials, a query, or a fragment", ""),
            ("https://xmc.example.com#", "credentials, a query, or a fragment", ""),
            ("https://[secret-host]", "malformed URL or invalid port", "secret-host"),
            ("https://xmc.example.com:99999", "malformed URL or invalid port", ""),
            ("https://xmc.example.com:notaport", "malformed URL or invalid port", ""),
            ("https://xmc.example.com:0", "port must be between 1 and 65535", ""),
            ("https://xmc.example.com /path", "whitespace or non-printable", ""),
            ("https://xmc.example.com\r\nX-Injected: 1", "whitespace or non-printable", ""),
            ("https://xmc.example.com/\x1bevil", "whitespace or non-printable", ""),
            ("https://xmc.example.com/\udcff", "whitespace or non-printable", ""),
        )
        for bad_url, msg, secret in bad_urls:
            with self.subTest(bad_url=repr(bad_url)):
                self.stub.reset_mock(return_value=True, side_effect=True)
                with mock.patch.dict(os.environ, {"XMANAGER_UI_URL": bad_url}, clear=True):
                    with self.assertRaisesRegex(ValueError, msg) as ctx:
                        artifact.create_artifact(self.stub, "experiments/123", text="hi")
                if secret:
                    self.assertNotIn(secret, str(ctx.exception))
                self.stub.create_artifact.assert_not_called()

    def test_invalid_payloads_metadata_and_args_raise_before_rpc(self) -> None:
        value_err_cases: list[tuple[str, dict[str, Any], str]] = [
            ("empty_text", {"text": ""}, "text is required"),
            ("empty_url", {"url": ""}, "url is required"),
            ("empty_code", {"code_source": ""}, "code_block is required"),
            ("chart_not_dict", {"chart": "not-a-dict"}, "chart payload must be a dictionary"),
            ("multiple_payloads", {"text": "a", "url": "https://x"}, "Only one artifact payload"),
            ("missing_payload", {"title": "Only"}, "Could not determine artifact payload type"),
            ("bad_data_type", {"text": "hi", "data_type": 9999}, r"^Invalid data_type\.$"),
            ("huge_data_type", {"text": "hi", "data_type": 10**5000}, r"^Invalid data_type\.$"),
            ("surrogate_text", {"text": "\ud800"}, "text must be valid UTF-8"),
            ("surrogate_notes", {"text": "hi", "notes": "\ud800"}, "notes must be valid UTF-8"),
            ("surrogate_tag", {"text": "hi", "tags": ["\ud800"]}, "tags item must be valid UTF-8"),
            (
                "surrogate_chart_metric",
                {"chart": {"metric_names": ["\ud800"]}},
                "metric_names item must be valid UTF-8",
            ),
            (
                "surrogate_sibling_url",
                {"code_source": "x = 1", "url": "\ud800"},
                "url must be valid UTF-8",
            ),
        ]
        for label, call_kwargs, regex in value_err_cases:
            with self.subTest(value_err=label):
                self.stub.reset_mock(return_value=True, side_effect=True)
                with self.assertRaisesRegex(ValueError, regex):
                    artifact.create_artifact(self.stub, "experiments/123", **call_kwargs)
                self.stub.create_artifact.assert_not_called()

        type_err_cases: list[tuple[str, dict[str, Any], str]] = [
            (
                "unexpected_kwarg",
                {"text": "hi", "invalid_arg": "v"},
                "unexpected keyword arguments",
            ),
            (
                "deferred_additional_info",
                {"text": "hi", "additional_info": {"text": "x"}},
                "unexpected keyword arguments",
            ),
            ("bool_data_type", {"text": "hi", "data_type": True}, "Invalid data_type type"),
            ("str_data_type", {"text": "hi", "data_type": "TEXT"}, "Invalid data_type type"),
            ("bytes_text", {"text": b"hi"}, "text must be a str"),
            ("int_url", {"url": 123}, "url must be a str"),
            (
                "bytes_display_name",
                {"url": "https://x", "display_name": b"X"},
                "display_name must be a str",
            ),
            ("falsy_notes", {"text": "hi", "notes": 0}, "notes must be a str or None"),
            (
                "falsy_mime_type",
                {"text": "hi", "mime_type": False},
                "mime_type must be a str or None",
            ),
            ("int_title", {"text": "hi", "title": 42}, "title must be a str or None"),
            ("str_tags", {"text": "hi", "tags": "abc"}, "tags must be an iterable of strings"),
            ("bytes_tags", {"text": "hi", "tags": b"abc"}, "tags must be an iterable of strings"),
            ("int_tags", {"text": "hi", "tags": 123}, "tags must be an iterable of strings"),
            ("int_tag_item", {"text": "hi", "tags": [123]}, "tags item must be a str"),
            (
                "str_chart_metrics",
                {"chart": {"metric_names": "train/loss"}},
                "metric_names must be an iterable of strings",
            ),
            (
                "bytes_sibling_url",
                {"code_source": "x = 1", "url": b"https://x"},
                "url must be a str",
            ),
        ]
        for label, call_kwargs, regex in type_err_cases:
            with self.subTest(type_err=label):
                self.stub.reset_mock(return_value=True, side_effect=True)
                with self.assertRaisesRegex(TypeError, regex):
                    artifact.create_artifact(self.stub, "experiments/123", **call_kwargs)
                self.stub.create_artifact.assert_not_called()

    def test_invalid_parent_raises_before_rpc(self) -> None:
        bad_types: tuple[Any, ...] = (None, 123, b"experiments/1")
        for bad_parent in bad_types:
            with self.subTest(bad_type=type(bad_parent).__name__):
                self.stub.reset_mock(return_value=True, side_effect=True)
                with self.assertRaisesRegex(TypeError, "parent_resource_name must be a str"):
                    artifact.create_artifact(self.stub, bad_parent, text="hi")
                self.stub.create_artifact.assert_not_called()
        for bad_parent in ("", "   ", "experiments/1 2", "experiments/1\x00", "experiments/\ud800"):
            with self.subTest(bad_val=repr(bad_parent)):
                self.stub.reset_mock(return_value=True, side_effect=True)
                with self.assertRaisesRegex(
                    ValueError,
                    r"parent_resource_name must be a non-empty printable string without whitespace\.",
                ):
                    artifact.create_artifact(self.stub, bad_parent, text="hi")
                self.stub.create_artifact.assert_not_called()

    def test_forwards_keyword_only_timeout_and_propagates_rpc_error(self) -> None:
        expected_req = experiment_state_service_pb2.CreateArtifactRequest(
            parent="experiments/123",
            artifact=artifact_pb2.Artifact(
                url=url_pb2.Url(url="/experiments/123"),
                lifecycle_phase=artifact_pb2.Artifact.LifecyclePhase.INPUT,
                payload=artifact_pb2.ArtifactPayload(text=artifact_pb2.TextArtifact(text="hi")),
            ),
        )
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

        with self.subTest(rpc_error=True):
            self.stub.reset_mock(return_value=True, side_effect=True)
            err = grpc.RpcError()
            self.stub.create_artifact.side_effect = err
            with self.assertRaises(grpc.RpcError) as ctx:
                artifact.create_artifact(self.stub, "experiments/123", text="hi")
            self.assertIs(ctx.exception, err)
            self.stub.create_artifact.assert_called_once_with(expected_req, timeout=None)


if __name__ == "__main__":
    unittest.main()

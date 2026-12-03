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

import os
import unittest
from typing import Any
from unittest import mock

from google.protobuf import empty_pb2
from xmanager_cloud.experiment_state_server import experiment_state_api
from xmanager_cloud.experiment_state_server.proto import (
    api_pb2 as experiment_state_service_pb2,
    artifact_pb2,
    url_pb2,
)
from xmanager_cloud.xid_service.proto import messages_pb2 as xid_messages_pb2

from xm_cloud import artifact


class UiUrlValidationTest(unittest.TestCase):
    def test_unset_or_blank_returns_empty_string(self) -> None:
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertEqual(artifact._get_xmanager_ui_url(), "")
        with mock.patch.dict(os.environ, {"XMANAGER_UI_URL": "   "}, clear=True):
            self.assertEqual(artifact._get_xmanager_ui_url(), "")

    def test_valid_https_url_strips_whitespace_and_trailing_slash(self) -> None:
        with mock.patch.dict(
            os.environ, {"XMANAGER_UI_URL": "  https://xmc.example.com/  "}, clear=True
        ):
            self.assertEqual(artifact._get_xmanager_ui_url(), "https://xmc.example.com")

    def test_rejects_disallowed_scheme(self) -> None:
        with mock.patch.dict(os.environ, {"XMANAGER_UI_URL": "javascript:alert(1)"}, clear=True):
            with self.assertRaisesRegex(ValueError, "must be an http:// or https:// URL"):
                artifact._get_xmanager_ui_url()

    def test_rejects_userinfo_query_and_fragment_without_echoing_secret(self) -> None:
        for bad_url in (
            "https://user:secret-tok@xmc.example.com",
            "https://xmc.example.com?token=secret-tok",
            "https://xmc.example.com#secret-tok",
            "https://xmc.example.com?",
            "https://xmc.example.com#",
        ):
            with mock.patch.dict(os.environ, {"XMANAGER_UI_URL": bad_url}, clear=True):
                with self.assertRaisesRegex(
                    ValueError, "credentials, a query, or a fragment"
                ) as ctx:
                    artifact._get_xmanager_ui_url()
                self.assertNotIn("secret-tok", str(ctx.exception))

    def test_rejects_malformed_url_hostless_url_and_invalid_ports_without_echoing(self) -> None:
        for bad_url in (
            "https://[secret-host]",
            "https://xmc.example.com:99999",
            "https://xmc.example.com:notaport",
        ):
            with mock.patch.dict(os.environ, {"XMANAGER_UI_URL": bad_url}, clear=True):
                with self.assertRaisesRegex(ValueError, "malformed URL or invalid port") as ctx:
                    artifact._get_xmanager_ui_url()
                self.assertNotIn("secret-host", str(ctx.exception))
        with mock.patch.dict(
            os.environ, {"XMANAGER_UI_URL": "https://xmc.example.com:0"}, clear=True
        ):
            with self.assertRaisesRegex(ValueError, "port must be between 1 and 65535"):
                artifact._get_xmanager_ui_url()
        with mock.patch.dict(os.environ, {"XMANAGER_UI_URL": "https://:8080"}, clear=True):
            with self.assertRaisesRegex(ValueError, "must be an http:// or https:// URL"):
                artifact._get_xmanager_ui_url()

    def test_rejects_crlf_and_non_printable_characters(self) -> None:
        for bad_url in (
            "https://xmc.example.com\r\nX-Injected: 1",
            "https://xmc.example.com/\x1bevil",
        ):
            with mock.patch.dict(os.environ, {"XMANAGER_UI_URL": bad_url}, clear=True):
                with self.assertRaisesRegex(ValueError, "whitespace or non-printable"):
                    artifact._get_xmanager_ui_url()

    def test_rejects_lone_surrogate_as_non_printable(self) -> None:
        with mock.patch.dict(
            os.environ, {"XMANAGER_UI_URL": "https://xmc.example.com/\udcff"}, clear=True
        ):
            with self.assertRaisesRegex(ValueError, "whitespace or non-printable"):
                artifact._get_xmanager_ui_url()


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

    def test_unspecified_payload_and_absent_additional_info(self) -> None:
        art = artifact.Artifact(artifact_pb2.Artifact(name="artifacts/1"))

        self.assertEqual(art.type, "unspecified")
        self.assertIsNone(art.payload_value)
        self.assertIsNone(art.additional_info)

    def test_additional_info_returns_proto_when_set(self) -> None:
        proto = artifact_pb2.Artifact(
            name="artifacts/1",
            additional_info=artifact_pb2.Artifact.AdditionalInfo(title="Legacy", text="body"),
        )

        art = artifact.Artifact(proto)

        self.assertIsNotNone(art.additional_info)
        assert art.additional_info is not None
        self.assertEqual(art.additional_info.title, "Legacy")
        self.assertEqual(art.additional_info.text, "body")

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
        self.assertIsNone(art.chart)

    def test_dynamic_getattr_raises_for_unknown_and_sentinel_attributes(self) -> None:
        art = artifact.Artifact(artifact_pb2.Artifact(name="artifacts/1"))

        for attr in ("nonexistent", "bogus_artifact", "unspecified", "unspecified_artifact"):
            with self.assertRaisesRegex(AttributeError, f"no attribute '{attr}'"):
                getattr(art, attr)


class MapLifecyclePhaseTest(unittest.TestCase):
    def test_none_defaults_to_input(self) -> None:
        self.assertEqual(
            artifact._map_lifecycle_phase(None),
            artifact_pb2.Artifact.LifecyclePhase.INPUT,
        )

    def test_short_and_prefixed_string_names(self) -> None:
        self.assertEqual(
            artifact._map_lifecycle_phase("INPUT"),
            artifact_pb2.Artifact.LifecyclePhase.INPUT,
        )
        self.assertEqual(
            artifact._map_lifecycle_phase("LIFECYCLE_PHASE_EXECUTION"),
            artifact_pb2.Artifact.LifecyclePhase.EXECUTION,
        )
        self.assertEqual(
            artifact._map_lifecycle_phase("LIFECYCLE_PHASE_OUTPUT"),
            artifact_pb2.Artifact.LifecyclePhase.OUTPUT,
        )
        self.assertEqual(
            artifact._map_lifecycle_phase("LIFECYCLE_PHASE_UNSPECIFIED"),
            artifact_pb2.Artifact.LifecyclePhase.LIFECYCLE_PHASE_UNSPECIFIED,
        )

    def test_valid_integer_enum_values(self) -> None:
        self.assertEqual(
            artifact._map_lifecycle_phase(2),
            artifact_pb2.Artifact.LifecyclePhase.EXECUTION,
        )

    def test_invalid_string_raises_value_error(self) -> None:
        for bad_phase in (
            "UNKNOWN",
            "LIFECYCLE_PHASE_UNKNOWN",
            "INPUT\x00EVIL",
            "LIFECYCLE_PHASE_LIFECYCLE_PHASE_UNSPECIFIED",
        ):
            with self.assertRaisesRegex(ValueError, "Invalid lifecycle_phase"):
                artifact._map_lifecycle_phase(bad_phase)

    def test_out_of_range_int_raises_value_error(self) -> None:
        with self.assertRaisesRegex(ValueError, "Invalid lifecycle_phase"):
            artifact._map_lifecycle_phase(999)

    def test_bool_raises_type_error(self) -> None:
        for flag in (True, False):
            with self.assertRaisesRegex(TypeError, "Invalid lifecycle_phase type"):
                artifact._map_lifecycle_phase(flag)

    def test_non_int_non_str_raises_type_error(self) -> None:
        invalid_phase: Any = 1.5
        with self.assertRaisesRegex(TypeError, "Invalid lifecycle_phase type"):
            artifact._map_lifecycle_phase(invalid_phase)


class ValidationHelpersTest(unittest.TestCase):
    def test_validate_data_type_rejects_bool_non_int_and_unknown_enum(self) -> None:
        with self.assertRaisesRegex(TypeError, "Invalid data_type type"):
            artifact._validate_data_type(True)
        with self.assertRaisesRegex(TypeError, "Invalid data_type type"):
            artifact._validate_data_type("TEXT")
        with self.assertRaisesRegex(ValueError, "Invalid data_type"):
            artifact._validate_data_type(9999)

    def test_validate_page_size_rejects_bool_negative_and_overflow(self) -> None:
        with self.assertRaisesRegex(TypeError, "Invalid page_size type"):
            artifact._validate_page_size(True)
        with self.assertRaisesRegex(ValueError, "Invalid page_size"):
            artifact._validate_page_size(-1)
        with self.assertRaisesRegex(ValueError, "Invalid page_size"):
            artifact._validate_page_size(1 << 31)


class ProcessArtifactPayloadTest(unittest.TestCase):
    def test_text_string_payload(self) -> None:
        kwargs = {"text": "some text"}

        payload, additional_info, metadata = artifact._process_artifact_payload(
            title="My Text Artifact",
            kwargs=kwargs,
            default_url="http://default",
        )

        self.assertEqual(payload.text.text, "some text")
        self.assertEqual(payload.text.title, "My Text Artifact")
        self.assertIsNotNone(additional_info)
        assert additional_info is not None
        self.assertEqual(additional_info.text, "some text")
        self.assertEqual(additional_info.title, "My Text Artifact")
        self.assertEqual(metadata["url"], "http://default")
        self.assertEqual(kwargs, {})

    def test_text_empty_raises_value_error(self) -> None:
        with self.assertRaisesRegex(ValueError, "text is required"):
            artifact._process_artifact_payload(
                title="Empty", kwargs={"text": ""}, default_url="http://default"
            )

    def test_url_string_and_metadata_fields(self) -> None:
        kwargs = {"url": "http://foo", "display_name": "Foo", "icon": "link"}

        payload, additional_info, metadata = artifact._process_artifact_payload(
            title="Ignored",
            kwargs=kwargs,
            default_url="http://default",
        )

        self.assertEqual(payload.url.url, "http://foo")
        self.assertEqual(payload.url.display_name, "Foo")
        self.assertEqual(payload.url.icon, "link")
        self.assertIsNone(additional_info)
        self.assertEqual(metadata, {"url": "http://foo", "display_name": "Foo", "icon": "link"})
        self.assertEqual(kwargs, {})

    def test_url_proto_object_preserves_display_name_and_icon(self) -> None:
        kwargs = {"url": url_pb2.Url(url="http://proto-url", display_name="Proto", icon="star")}

        payload, additional_info, metadata = artifact._process_artifact_payload(
            title="",
            kwargs=kwargs,
            default_url="http://default",
        )

        self.assertEqual(payload.url.url, "http://proto-url")
        self.assertEqual(payload.url.display_name, "Proto")
        self.assertEqual(payload.url.icon, "star")
        self.assertIsNone(additional_info)
        self.assertEqual(
            metadata, {"url": "http://proto-url", "display_name": "Proto", "icon": "star"}
        )

    def test_url_empty_raises_value_error(self) -> None:
        with self.assertRaisesRegex(ValueError, "url is required"):
            artifact._process_artifact_payload(
                title="", kwargs={"url": ""}, default_url="http://default"
            )

    def test_code_source_with_sibling_url(self) -> None:
        kwargs = {"code_source": 'print("hello")', "url": "http://code_url"}

        payload, additional_info, metadata = artifact._process_artifact_payload(
            title="My Code Artifact",
            kwargs=kwargs,
            default_url="http://default",
        )

        self.assertEqual(payload.code_source.code_block, 'print("hello")')
        self.assertEqual(payload.code_source.code_url, "http://code_url")
        self.assertEqual(payload.code_source.title, "My Code Artifact")
        self.assertIsNotNone(additional_info)
        assert additional_info is not None
        self.assertEqual(additional_info.code_block, 'print("hello")')
        self.assertEqual(additional_info.title, "My Code Artifact")
        self.assertEqual(metadata["url"], "http://code_url")
        self.assertEqual(kwargs, {})

    def test_code_source_without_url_falls_back_to_default_url(self) -> None:
        payload, additional_info, metadata = artifact._process_artifact_payload(
            title="Code", kwargs={"code_source": "x = 1"}, default_url="http://default"
        )

        self.assertEqual(payload.code_source.code_block, "x = 1")
        self.assertEqual(payload.code_source.code_url, "")
        self.assertIsNotNone(additional_info)
        self.assertEqual(metadata["url"], "http://default")

    def test_code_source_dict_preserves_explicit_code_url(self) -> None:
        kwargs = {
            "code_source": {"code_block": "x = 1", "code_url": "http://explicit"},
            "url": url_pb2.Url(url="http://sibling"),
        }

        payload, _, metadata = artifact._process_artifact_payload(
            title="Code", kwargs=kwargs, default_url="http://default"
        )

        self.assertEqual(payload.code_source.code_url, "http://explicit")
        self.assertEqual(metadata["url"], "http://explicit")

    def test_code_source_empty_raises_value_error(self) -> None:
        with self.assertRaisesRegex(ValueError, "code_block is required"):
            artifact._process_artifact_payload(
                title="Empty", kwargs={"code_source": ""}, default_url="http://default"
            )

    def test_managed_xprof_dict_payload(self) -> None:
        kwargs = {
            "managed_xprof": {
                "display_name": "finetune-gemma-bs8",
                "run_group": "finetune-gemma",
            }
        }

        payload, additional_info, metadata = artifact._process_artifact_payload(
            title="", kwargs=kwargs, default_url="http://default"
        )

        self.assertEqual(payload.managed_xprof.display_name, "finetune-gemma-bs8")
        self.assertEqual(payload.managed_xprof.run_group, "finetune-gemma")
        self.assertIsNone(additional_info)
        self.assertEqual(metadata["display_name"], "finetune-gemma-bs8")
        self.assertEqual(metadata["url"], "http://default")

    def test_chart_dict_payload(self) -> None:
        kwargs = {"chart": {"metric_names": ["train/loss", "eval/loss"]}}

        payload, additional_info, metadata = artifact._process_artifact_payload(
            title="Loss Curves", kwargs=kwargs, default_url="http://default"
        )

        self.assertEqual(list(payload.chart.metric_names), ["train/loss", "eval/loss"])
        self.assertEqual(payload.chart.title, "Loss Curves")
        self.assertIsNone(additional_info)
        self.assertEqual(metadata["url"], "http://default")

    def test_dict_only_payload_rejects_non_dict(self) -> None:
        with self.assertRaisesRegex(ValueError, "chart payload must be a dictionary"):
            artifact._process_artifact_payload(
                title="", kwargs={"chart": "not-a-dict"}, default_url="http://default"
            )

    def test_multiple_payload_types_raises_value_error(self) -> None:
        with self.assertRaisesRegex(ValueError, "Only one artifact payload type"):
            artifact._process_artifact_payload(
                title="Error",
                kwargs={"text": "some text", "url": "http://foo"},
                default_url="http://default",
            )

    def test_payload_and_additional_info_together_raises_value_error(self) -> None:
        legacy_proto = artifact_pb2.Artifact.AdditionalInfo(
            title="Legacy Proto", text="legacy text"
        )

        with self.assertRaisesRegex(ValueError, "Cannot specify both legacy"):
            artifact._process_artifact_payload(
                title="Error",
                kwargs={"text": "new text"},
                default_url="http://default",
                additional_info_input=legacy_proto,
            )

    def test_empty_additional_info_dict_and_payload_together_raises_value_error(self) -> None:
        with self.assertRaisesRegex(ValueError, "Cannot specify both legacy"):
            artifact._process_artifact_payload(
                title="Error",
                kwargs={"text": "new text"},
                default_url="http://default",
                additional_info_input={},
            )

    def test_missing_payload_raises_value_error(self) -> None:
        with self.assertRaisesRegex(ValueError, "Could not determine artifact payload type"):
            artifact._process_artifact_payload(title="", kwargs={}, default_url="http://default")

    def test_legacy_additional_info_dict_text(self) -> None:
        payload, additional_info, _ = artifact._process_artifact_payload(
            title="Legacy Text",
            kwargs={},
            default_url="http://default",
            additional_info_input={"title": "Legacy Dict", "text": "legacy text"},
        )

        self.assertEqual(payload.text.text, "legacy text")
        self.assertEqual(payload.text.title, "Legacy Text")
        self.assertIsNotNone(additional_info)
        assert additional_info is not None
        self.assertEqual(additional_info.text, "legacy text")
        self.assertEqual(additional_info.title, "Legacy Text")

    def test_legacy_additional_info_dict_falls_back_to_dict_title(self) -> None:
        payload, additional_info, _ = artifact._process_artifact_payload(
            title="",
            kwargs={},
            default_url="http://default",
            additional_info_input={"title": "From Dict", "text": "body"},
        )

        self.assertEqual(payload.text.title, "From Dict")
        self.assertIsNotNone(additional_info)
        assert additional_info is not None
        self.assertEqual(additional_info.title, "From Dict")

    def test_legacy_additional_info_proto_code_with_sibling_url(self) -> None:
        legacy_proto = artifact_pb2.Artifact.AdditionalInfo(
            title="Legacy Proto", code_block="my code"
        )

        payload, additional_info, metadata = artifact._process_artifact_payload(
            title="Legacy Title",
            kwargs={"url": "http://sibling_url"},
            default_url="http://default",
            additional_info_input=legacy_proto,
        )

        self.assertEqual(payload.code_source.code_block, "my code")
        self.assertEqual(payload.code_source.code_url, "http://sibling_url")
        self.assertIsNotNone(additional_info)
        assert additional_info is not None
        self.assertEqual(additional_info.code_block, "my code")
        self.assertEqual(additional_info.title, "Legacy Title")
        self.assertEqual(metadata["url"], "http://sibling_url")

    def test_legacy_additional_info_proto_code_without_sibling_url(self) -> None:
        legacy_proto = artifact_pb2.Artifact.AdditionalInfo(
            title="Legacy Proto", code_block="my code"
        )

        payload, additional_info, metadata = artifact._process_artifact_payload(
            title="",
            kwargs={},
            default_url="http://default",
            additional_info_input=legacy_proto,
        )

        self.assertEqual(payload.code_source.code_block, "my code")
        self.assertEqual(payload.code_source.code_url, "")
        self.assertIsNotNone(additional_info)
        self.assertEqual(metadata["url"], "http://default")

    def test_legacy_additional_info_proto_text(self) -> None:
        legacy_proto = artifact_pb2.Artifact.AdditionalInfo(title="Proto Title", text="proto body")

        payload, additional_info, _ = artifact._process_artifact_payload(
            title="",
            kwargs={},
            default_url="http://default",
            additional_info_input=legacy_proto,
        )

        self.assertEqual(payload.text.text, "proto body")
        self.assertEqual(payload.text.title, "Proto Title")
        self.assertIsNotNone(additional_info)
        assert additional_info is not None
        self.assertEqual(additional_info.text, "proto body")

    def test_legacy_additional_info_without_content_raises_value_error(self) -> None:
        with self.assertRaisesRegex(ValueError, "must contain text or code_block"):
            artifact._process_artifact_payload(
                title="",
                kwargs={},
                default_url="http://default",
                additional_info_input={"title": "Empty"},
            )

    def test_legacy_additional_info_dict_with_both_text_and_code_block_raises(self) -> None:
        with self.assertRaisesRegex(ValueError, "cannot specify both text and code_block"):
            artifact._process_artifact_payload(
                title="",
                kwargs={},
                default_url="http://default",
                additional_info_input={"text": "hello", "code_block": "print(1)"},
            )

    def test_legacy_additional_info_empty_code_block_does_not_steal_sibling_url(self) -> None:
        with self.assertRaisesRegex(ValueError, "Cannot specify both legacy"):
            artifact._process_artifact_payload(
                title="",
                kwargs={"url": "http://sibling"},
                default_url="http://default",
                additional_info_input={"text": "hello", "code_block": ""},
            )

    def test_legacy_additional_info_invalid_type_raises_type_error(self) -> None:
        invalid_info: Any = "invalid"
        with self.assertRaisesRegex(TypeError, "additional_info must be a dict"):
            artifact._process_artifact_payload(
                title="",
                kwargs={},
                default_url="http://default",
                additional_info_input=invalid_info,
            )
        with self.assertRaisesRegex(TypeError, "additional_info must be a dict"):
            artifact._convert_legacy_additional_info("", invalid_info, {}, None)


class CreateArtifactTest(unittest.TestCase):
    def setUp(self) -> None:
        super().setUp()
        self.stub = mock.create_autospec(experiment_state_api.ExperimentStateGRpcApi, instance=True)
        env_patcher = mock.patch.dict(os.environ, {}, clear=True)
        env_patcher.start()
        self.addCleanup(env_patcher.stop)

    def test_unexpected_args_raises_type_error(self) -> None:
        with self.assertRaisesRegex(TypeError, "unexpected keyword arguments"):
            artifact.create_artifact(
                stub=self.stub,
                parent_resource_name="experiments/123",
                text="some text",
                invalid_arg="value",
            )

    def test_create_url_artifact_with_minimal_defaults(self) -> None:
        self.stub.create_artifact.return_value = artifact_pb2.Artifact(
            name="artifacts/42",
            lifecycle_phase=artifact_pb2.Artifact.LifecyclePhase.INPUT,
            payload=artifact_pb2.ArtifactPayload(
                url=artifact_pb2.UrlArtifact(url="https://dash.example.com", display_name="Dash")
            ),
        )

        art = artifact.create_artifact(
            stub=self.stub,
            parent_resource_name="experiments/123",
            url=url_pb2.Url(url="https://dash.example.com", display_name="Dash", icon="link"),
        )

        self.assertEqual(art.id, 42)
        self.assertEqual(art.type, "url")
        request = self.stub.create_artifact.call_args.args[0]
        self.assertEqual(request.parent, "experiments/123")
        self.assertEqual(request.artifact.url.url, "https://dash.example.com")
        self.assertEqual(request.artifact.url.display_name, "Dash")
        self.assertEqual(request.artifact.url.icon, "link")
        self.assertEqual(request.artifact.payload.url.display_name, "Dash")
        self.assertEqual(request.artifact.payload.url.icon, "link")
        self.assertEqual(request.artifact.notes, "")
        self.assertEqual(request.artifact.mime_type, "")
        self.assertEqual(
            request.artifact.data_type, artifact_pb2.Artifact.DataType.DATA_TYPE_UNSPECIFIED
        )
        self.assertFalse(request.artifact.HasField("additional_info"))

    def test_create_artifact_forwards_metadata_and_normalizes_ui_url(self) -> None:
        self.stub.create_artifact.return_value = artifact_pb2.Artifact(
            name="artifacts/456",
            lifecycle_phase=artifact_pb2.Artifact.LifecyclePhase.INPUT,
            payload=artifact_pb2.ArtifactPayload(
                text=artifact_pb2.TextArtifact(text="my text return value", title="My Title")
            ),
        )

        with mock.patch.dict(
            os.environ, {"XMANAGER_UI_URL": "https://xmc.example.com/"}, clear=True
        ):
            art = artifact.create_artifact(
                stub=self.stub,
                parent_resource_name="experiments/123",
                text="hello",
                title="My Title",
                mime_type="text/plain",
                tags=["tag1"],
                notes="note1",
                data_type=artifact_pb2.Artifact.DataType.TEXT,
                acls=xid_messages_pb2.XidAcls(
                    readers=[xid_messages_pb2.XidAcls.Role(user="user@example.com")]
                ),
            )

        self.assertEqual(art.id, 456)
        self.assertEqual(art.name, "artifacts/456")
        self.assertEqual(art.text.text, "my text return value")

        request = self.stub.create_artifact.call_args.args[0]
        self.assertIsInstance(request, experiment_state_service_pb2.CreateArtifactRequest)
        self.assertEqual(request.artifact.url.url, "https://xmc.example.com/experiments/123")
        self.assertEqual(request.artifact.payload.text.text, "hello")
        self.assertEqual(request.artifact.payload.text.title, "My Title")
        self.assertEqual(request.artifact.additional_info.text, "hello")
        self.assertEqual(request.artifact.mime_type, "text/plain")
        self.assertEqual(list(request.artifact.tags), ["tag1"])
        self.assertEqual(request.artifact.notes, "note1")
        self.assertEqual(request.artifact.data_type, artifact_pb2.Artifact.DataType.TEXT)
        self.assertEqual(
            [role.user for role in request.artifact.acls.readers], ["user@example.com"]
        )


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
        request = self.stub.list_artifacts.call_args.args[0]
        self.assertEqual(request.parent, "experiments/123/workUnits/1")
        self.assertEqual(request.filter, "")
        self.assertEqual(request.page_size, 100)
        self.assertEqual(request.page_token, "tok-1")

    def test_invalid_page_size_raises_before_rpc(self) -> None:
        with self.assertRaisesRegex(TypeError, "Invalid page_size type"):
            artifact.list_artifacts(self.stub, "experiments/123", page_size=True)
        with self.assertRaisesRegex(ValueError, "Invalid page_size"):
            artifact.list_artifacts(self.stub, "experiments/123", page_size=-5)
        self.stub.search_artifacts.assert_not_called()


class DeleteArtifactTest(unittest.TestCase):
    def test_delete_artifact_calls_rpc(self) -> None:
        stub = mock.create_autospec(experiment_state_api.ExperimentStateGRpcApi, instance=True)
        stub.delete_artifact.return_value = empty_pb2.Empty()

        artifact.delete_artifact(stub, "artifacts/456")

        stub.delete_artifact.assert_called_once_with(
            experiment_state_service_pb2.DeleteArtifactRequest(name="artifacts/456")
        )


class UpdateArtifactTest(unittest.TestCase):
    def setUp(self) -> None:
        super().setUp()
        self.stub = mock.create_autospec(experiment_state_api.ExperimentStateGRpcApi, instance=True)
        env_patcher = mock.patch.dict(os.environ, {}, clear=True)
        env_patcher.start()
        self.addCleanup(env_patcher.stop)

    def test_no_args_raises_value_error(self) -> None:
        with self.assertRaisesRegex(ValueError, "At least one field must be specified"):
            artifact.update_artifact(stub=self.stub, artifact_resource_name="artifacts/456")

    def test_unexpected_args_raises_type_error(self) -> None:
        with self.assertRaisesRegex(TypeError, "unexpected keyword arguments"):
            artifact.update_artifact(
                stub=self.stub,
                artifact_resource_name="artifacts/456",
                notes="new note",
                invalid_arg="value",
            )

    def test_title_without_payload_raises_type_error(self) -> None:
        with self.assertRaisesRegex(TypeError, "unexpected keyword arguments.*title"):
            artifact.update_artifact(
                stub=self.stub,
                artifact_resource_name="artifacts/456",
                notes="new note",
                title="Orphan Title",
            )

    def test_update_common_fields(self) -> None:
        self.stub.update_artifact.return_value = artifact_pb2.Artifact(
            name="artifacts/456", notes="new note"
        )

        art = artifact.update_artifact(
            stub=self.stub,
            artifact_resource_name="artifacts/456",
            notes="new note",
            lifecycle_phase="OUTPUT",
            data_type=artifact_pb2.Artifact.DataType.TEXT,
            tags=["updated"],
        )

        self.assertEqual(art.id, 456)
        self.assertEqual(art.name, "artifacts/456")
        self.assertEqual(art.type, "unspecified")

        request = self.stub.update_artifact.call_args.args[0]
        self.assertEqual(request.artifact.name, "artifacts/456")
        self.assertEqual(request.artifact.notes, "new note")
        self.assertEqual(
            request.artifact.lifecycle_phase,
            artifact_pb2.Artifact.LifecyclePhase.OUTPUT,
        )
        self.assertEqual(request.artifact.data_type, artifact_pb2.Artifact.DataType.TEXT)
        self.assertEqual(list(request.artifact.tags), ["updated"])
        self.assertEqual(
            set(request.update_mask.paths), {"notes", "lifecycle_phase", "data_type", "tags"}
        )

    def test_update_text_payload_on_canonical_name_preserves_existing_url(self) -> None:
        self.stub.update_artifact.return_value = artifact_pb2.Artifact(
            name="artifacts/456",
            payload=artifact_pb2.ArtifactPayload(
                text=artifact_pb2.TextArtifact(text="new text", title="Updated Title")
            ),
        )

        art = artifact.update_artifact(
            stub=self.stub,
            artifact_resource_name="artifacts/456",
            text="new text",
            title="Updated Title",
        )

        self.assertEqual(art.id, 456)
        self.assertEqual(art.type, "text")
        request = self.stub.update_artifact.call_args.args[0]
        self.assertEqual(request.artifact.payload.text.text, "new text")
        self.assertEqual(request.artifact.payload.text.title, "Updated Title")
        self.assertEqual(request.artifact.additional_info.text, "new text")
        self.assertEqual(request.artifact.additional_info.title, "Updated Title")
        self.assertEqual(set(request.update_mask.paths), {"payload", "additional_info"})

    def test_update_text_payload_on_legacy_parent_name_updates_url(self) -> None:
        self.stub.update_artifact.return_value = artifact_pb2.Artifact(
            name="experiments/123/artifacts/456",
            payload=artifact_pb2.ArtifactPayload(
                text=artifact_pb2.TextArtifact(text="new text", title="Updated Title")
            ),
        )

        with mock.patch.dict(
            os.environ, {"XMANAGER_UI_URL": "https://xmc.example.com/"}, clear=True
        ):
            artifact.update_artifact(
                stub=self.stub,
                artifact_resource_name="experiments/123/artifacts/456",
                text="new text",
                title="Updated Title",
            )

        request = self.stub.update_artifact.call_args.args[0]
        self.assertEqual(request.artifact.url.url, "https://xmc.example.com/experiments/123")
        self.assertEqual(request.artifact.additional_info.text, "new text")
        self.assertEqual(request.artifact.additional_info.title, "Updated Title")
        self.assertEqual(set(request.update_mask.paths), {"payload", "url", "additional_info"})

    def test_update_code_source_with_url_proto_sets_code_url(self) -> None:
        self.stub.update_artifact.return_value = artifact_pb2.Artifact(
            name="artifacts/456",
            payload=artifact_pb2.ArtifactPayload(
                code_source=artifact_pb2.CodeSourceArtifact(
                    title="Code", code_block="print(1)", code_url="https://code.example.com"
                )
            ),
        )

        artifact.update_artifact(
            stub=self.stub,
            artifact_resource_name="artifacts/456",
            code_source="print(1)",
            title="Code",
            url=url_pb2.Url(url="https://code.example.com"),
        )

        request = self.stub.update_artifact.call_args.args[0]
        self.assertEqual(request.artifact.payload.code_source.code_url, "https://code.example.com")
        self.assertEqual(request.artifact.url.url, "https://code.example.com")
        self.assertEqual(set(request.update_mask.paths), {"payload", "url", "additional_info"})

    def test_update_legacy_additional_info_code_block_with_url_proto_sets_code_url(self) -> None:
        self.stub.update_artifact.return_value = artifact_pb2.Artifact(
            name="artifacts/456",
            payload=artifact_pb2.ArtifactPayload(
                code_source=artifact_pb2.CodeSourceArtifact(
                    title="Legacy Code", code_block="print(2)", code_url="https://code.example.com"
                )
            ),
        )

        artifact.update_artifact(
            stub=self.stub,
            artifact_resource_name="artifacts/456",
            additional_info=artifact_pb2.Artifact.AdditionalInfo(
                title="Legacy Code", code_block="print(2)"
            ),
            url=url_pb2.Url(url="https://code.example.com"),
        )

        request = self.stub.update_artifact.call_args.args[0]
        self.assertEqual(request.artifact.payload.code_source.code_block, "print(2)")
        self.assertEqual(request.artifact.payload.code_source.code_url, "https://code.example.com")
        self.assertEqual(request.artifact.url.url, "https://code.example.com")
        self.assertEqual(request.artifact.additional_info.code_block, "print(2)")
        self.assertEqual(set(request.update_mask.paths), {"payload", "url", "additional_info"})

    def test_update_legacy_url_proto_alone(self) -> None:
        legacy_url = url_pb2.Url(url="http://legacy", display_name="Legacy", icon="Icon")
        self.stub.update_artifact.return_value = artifact_pb2.Artifact(
            name="artifacts/456", url=legacy_url
        )

        art = artifact.update_artifact(
            stub=self.stub,
            artifact_resource_name="artifacts/456",
            url=legacy_url,
        )

        self.assertEqual(art.id, 456)
        self.assertEqual(art.type, "unspecified")
        request = self.stub.update_artifact.call_args.args[0]
        self.assertEqual(request.artifact.url.url, "http://legacy")
        self.assertEqual(request.artifact.url.display_name, "Legacy")
        self.assertEqual(request.artifact.url.icon, "Icon")
        self.assertEqual(list(request.update_mask.paths), ["url"])

    def test_update_legacy_url_with_payload_does_not_duplicate_url_mask(self) -> None:
        legacy_url = url_pb2.Url(url="http://override", display_name="Override")
        self.stub.update_artifact.return_value = artifact_pb2.Artifact(
            name="experiments/123/artifacts/456",
            url=legacy_url,
            payload=artifact_pb2.ArtifactPayload(
                text=artifact_pb2.TextArtifact(text="body", title="Title")
            ),
        )

        artifact.update_artifact(
            stub=self.stub,
            artifact_resource_name="experiments/123/artifacts/456",
            text="body",
            title="Title",
            url=legacy_url,
        )

        request = self.stub.update_artifact.call_args.args[0]
        self.assertEqual(request.artifact.url.url, "http://override")
        self.assertEqual(list(request.update_mask.paths).count("url"), 1)

    def test_update_string_url_updates_url_payload(self) -> None:
        self.stub.update_artifact.return_value = artifact_pb2.Artifact(
            name="artifacts/456",
            payload=artifact_pb2.ArtifactPayload(url=artifact_pb2.UrlArtifact(url="http://new")),
        )

        art = artifact.update_artifact(
            stub=self.stub,
            artifact_resource_name="artifacts/456",
            url="http://new",
        )

        self.assertEqual(art.type, "url")
        request = self.stub.update_artifact.call_args.args[0]
        self.assertEqual(request.artifact.payload.url.url, "http://new")
        self.assertEqual(request.artifact.url.url, "http://new")
        self.assertEqual(set(request.update_mask.paths), {"payload", "url"})


if __name__ == "__main__":
    unittest.main()

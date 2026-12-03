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

"""Unit tests for xm_cloud.dashboard against real compiled protobuf messages."""

from __future__ import annotations

import os
import types
import unittest
from unittest import mock

import grpc
from xmanager_cloud.dashboard_service.proto import (
    dashboard_service_pb2 as api_pb2,
    messages_pb2 as dashboard_pb2,
)

from xm_cloud import dashboard


class DashboardTest(unittest.TestCase):
    def setUp(self) -> None:
        super().setUp()
        self.mock_stub = mock.MagicMock()
        patcher = mock.patch.object(
            dashboard,
            "get_dashboard_service_stub",
            return_value=self.mock_stub,
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_create_plot_defaults_and_kwargs(self) -> None:
        plot = dashboard.create_plot(
            title="Test Plot",
            type=dashboard_pb2.PlotType.SCATTER,
            data=dashboard_pb2.DataSpec(metrics=["loss"]),
        )
        self.assertIsInstance(plot, dashboard.Plot)
        self.assertEqual(plot.title, "Test Plot")
        self.assertEqual(plot.plot_id, "test_plot")
        self.assertIsInstance(plot.to_proto(), dashboard_pb2.PlotSpec)
        self.assertEqual(plot.to_proto().type, dashboard_pb2.PlotType.SCATTER)
        self.assertEqual(list(plot.to_proto().data.metrics), ["loss"])

    def test_create_plot_explicit_plot_id(self) -> None:
        plot = dashboard.create_plot(title="Test Plot", plot_id="custom-id")
        self.assertEqual(plot.plot_id, "custom-id")

    def test_create_chart(self) -> None:
        plot = dashboard.create_plot(title="Metric Plot")
        raw_plot = dashboard_pb2.PlotSpec(title="Raw Plot", plot_id="raw_plot")
        chart = dashboard.create_chart(
            title="Accuracy Chart",
            experiment_id=123,
            plots=[plot, raw_plot],
            description="Validation accuracy",
            wid=2,
        )
        self.assertIsInstance(chart, dashboard.Chart)
        self.assertEqual(chart.title, "Accuracy Chart")
        self.assertEqual(chart.experiment_id, 123)
        self.assertEqual(chart.experiment_name, "experiments/123")
        self.assertEqual(len(chart.plots), 2)
        self.assertEqual(chart.plots[0].title, "Metric Plot")
        self.assertEqual(chart.plots[1].title, "Raw Plot")
        self.assertEqual(chart.to_proto().description, "Validation accuracy")
        self.assertEqual(chart.to_proto().wid, 2)

    def test_create_chart_empty_plots_raises(self) -> None:
        with self.assertRaisesRegex(ValueError, "at least one Plot"):
            dashboard.create_chart(title="Empty Chart", experiment_id=123, plots=[])

    def test_create_dashboard(self) -> None:
        plot = dashboard.create_plot(title="Loss Plot")
        chart = dashboard.create_chart(title="Loss Chart", experiment_id=123, plots=[plot])
        created_proto = dashboard_pb2.Dashboard(
            name="dashboards/456",
            title="Main Dashboard",
            chart_ids=["chart-uuid-1"],
        )
        self.mock_stub.CreateDashboard.return_value = created_proto

        dash = dashboard.create_dashboard(
            title="Main Dashboard",
            charts=[chart],
            description="Training metrics",
        )
        self.assertIsInstance(dash, dashboard.Dashboard)
        self.assertEqual(dash.name, "dashboards/456")
        self.assertEqual(dash.id, "456")
        self.assertEqual(dash.title, "Main Dashboard")
        self.assertEqual(list(dash.chart_ids), ["chart-uuid-1"])
        self.assertEqual(len(dash.charts), 1)
        self.assertEqual(dash.charts[0].experiment_id, 123)
        self.assertEqual(dash.to_proto(), created_proto)

        call = self.mock_stub.CreateDashboard.call_args
        request = call.args[0]
        self.assertIsInstance(request, api_pb2.CreateDashboardRequest)
        self.assertEqual(request.dashboard.title, "Main Dashboard")
        self.assertEqual(request.dashboard.description, "Training metrics")
        self.assertEqual(len(request.charts), 1)
        self.assertEqual(request.charts[0].xid, 123)
        self.assertEqual(call.kwargs, {"timeout": dashboard._DEFAULT_RPC_TIMEOUT_SECONDS})

    def test_create_dashboard_accepts_raw_chart_proto(self) -> None:
        raw_chart = dashboard_pb2.Chart(title="Raw Chart", xid=77)
        self.mock_stub.CreateDashboard.return_value = dashboard_pb2.Dashboard(
            name="dashboards/1", title="Dash"
        )
        dash = dashboard.create_dashboard(title="Dash", charts=[raw_chart])
        self.assertEqual(len(dash.charts), 1)
        self.assertIsInstance(dash.charts[0], dashboard.Chart)
        self.assertEqual(dash.charts[0].experiment_id, 77)

    def test_create_dashboard_empty_charts_raises(self) -> None:
        with self.assertRaisesRegex(ValueError, "at least one Chart"):
            dashboard.create_dashboard(title="Empty Dash", charts=[])
        self.mock_stub.CreateDashboard.assert_not_called()

    def test_dashboard_defaults_to_cached_stub(self) -> None:
        dash = dashboard.Dashboard(dashboard_pb2.Dashboard(name="dashboards/1", title="Dash"))
        self.assertIs(dash._stub, self.mock_stub)

    def test_dashboard_empty_name_yields_empty_id(self) -> None:
        dash = dashboard.Dashboard(dashboard_pb2.Dashboard(title="Unnamed"), stub=self.mock_stub)
        self.assertEqual(dash.name, "")
        self.assertEqual(dash.id, "")

    def test_dashboard_exposes_no_delete_methods(self) -> None:
        dash = dashboard.Dashboard(
            dashboard_pb2.Dashboard(name="dashboards/1"), stub=self.mock_stub
        )
        self.assertFalse(hasattr(dash, "delete"))
        self.assertFalse(hasattr(dash, "delete_dashboard"))

    def test_get_dashboard(self) -> None:
        fetched = dashboard_pb2.Dashboard(
            name="dashboards/99",
            title="Fetched Dashboard",
            chart_ids=["cid-1", "cid-2"],
        )
        self.mock_stub.GetDashboard.return_value = fetched

        dash = dashboard.get_dashboard("dashboards/99")
        self.assertEqual(dash.name, "dashboards/99")
        self.assertEqual(dash.id, "99")
        self.assertEqual(dash.title, "Fetched Dashboard")
        self.assertEqual(list(dash.chart_ids), ["cid-1", "cid-2"])
        self.assertEqual(list(dash.charts), [])

        call = self.mock_stub.GetDashboard.call_args
        self.assertIsInstance(call.args[0], api_pb2.GetDashboardRequest)
        self.assertEqual(call.args[0].name, "dashboards/99")
        self.assertEqual(call.kwargs, {"timeout": dashboard._DEFAULT_RPC_TIMEOUT_SECONDS})

    def test_list_dashboards_single_page_default_filter(self) -> None:
        self.mock_stub.ListDashboards.return_value = api_pb2.ListDashboardsResponse(
            dashboards=[dashboard_pb2.Dashboard(name="dashboards/1", title="One")],
            next_page_token="",
        )

        result = dashboard.list_dashboards()
        self.assertEqual([d.id for d in result], ["1"])
        self.mock_stub.ListDashboards.assert_called_once()
        call = self.mock_stub.ListDashboards.call_args
        self.assertEqual(call.args[0].filter, "")
        self.assertEqual(call.args[0].page_token, "")
        self.assertEqual(call.kwargs, {"timeout": dashboard._DEFAULT_RPC_TIMEOUT_SECONDS})

    def test_list_dashboards_multi_page_preserves_filter(self) -> None:
        page1 = api_pb2.ListDashboardsResponse(
            dashboards=[dashboard_pb2.Dashboard(name="dashboards/1", title="One")],
            next_page_token="tok-2",
        )
        page2 = api_pb2.ListDashboardsResponse(
            dashboards=[dashboard_pb2.Dashboard(name="dashboards/2", title="Two")],
            next_page_token="",
        )
        self.mock_stub.ListDashboards.side_effect = [page1, page2]

        result = dashboard.list_dashboards(filter_query='title="One"')
        self.assertEqual([d.id for d in result], ["1", "2"])
        self.assertEqual(self.mock_stub.ListDashboards.call_count, 2)
        first_call, second_call = self.mock_stub.ListDashboards.call_args_list
        self.assertEqual(first_call.args[0].filter, 'title="One"')
        self.assertEqual(first_call.args[0].page_token, "")
        self.assertEqual(second_call.args[0].filter, 'title="One"')
        self.assertEqual(second_call.args[0].page_token, "tok-2")
        self.assertEqual(second_call.kwargs, {"timeout": dashboard._DEFAULT_RPC_TIMEOUT_SECONDS})

    def test_list_dashboards_repeated_page_token_raises(self) -> None:
        page = api_pb2.ListDashboardsResponse(
            dashboards=[dashboard_pb2.Dashboard(name="dashboards/1", title="One")],
            next_page_token="stuck-token",
        )
        self.mock_stub.ListDashboards.side_effect = [page, page]

        with self.assertRaisesRegex(RuntimeError, "repeated page_token"):
            dashboard.list_dashboards()
        self.assertEqual(self.mock_stub.ListDashboards.call_count, 2)

    def test_list_dashboards_exceeding_max_pages_raises(self) -> None:
        counter = 0

        def next_page(_request, timeout=None):
            nonlocal counter
            del timeout
            counter += 1
            return api_pb2.ListDashboardsResponse(
                dashboards=[dashboard_pb2.Dashboard(name=f"dashboards/{counter}")],
                next_page_token=f"tok-{counter}",
            )

        self.mock_stub.ListDashboards.side_effect = next_page
        with mock.patch.object(dashboard, "_MAX_LIST_PAGES", 3):
            with self.assertRaisesRegex(RuntimeError, "exceeded maximum page limit"):
                dashboard.list_dashboards()
        self.assertEqual(self.mock_stub.ListDashboards.call_count, 3)

    def test_dashboard_update_scalar_fields(self) -> None:
        plot = dashboard.create_plot(title="Plot 1")
        chart = dashboard.create_chart(title="Chart 1", experiment_id=123, plots=[plot])
        proto = dashboard_pb2.Dashboard(name="dashboards/789", title="Old Title")
        dash = dashboard.Dashboard(proto, charts=[chart], stub=self.mock_stub)
        updated = dashboard_pb2.Dashboard(
            name="dashboards/789", title="New Title", description="Updated"
        )
        self.mock_stub.UpdateDashboard.return_value = updated

        dash.update(title="New Title", description="Updated")
        self.mock_stub.UpdateDashboard.assert_called_once()
        call = self.mock_stub.UpdateDashboard.call_args
        request = call.args[0]
        self.assertIsInstance(request, api_pb2.UpdateDashboardRequest)
        self.assertEqual(request.dashboard.title, "New Title")
        self.assertEqual(request.dashboard.description, "Updated")
        self.assertEqual(list(request.update_mask.paths), ["title", "description"])
        self.assertEqual(call.kwargs, {"timeout": dashboard._DEFAULT_RPC_TIMEOUT_SECONDS})
        self.assertEqual(dash.title, "New Title")
        self.assertEqual(len(dash.charts), 1)

    def test_dashboard_update_repeated_chart_ids(self) -> None:
        plot = dashboard.create_plot(title="Plot 1")
        chart = dashboard.create_chart(title="Chart 1", experiment_id=123, plots=[plot])
        proto = dashboard_pb2.Dashboard(
            name="dashboards/789", title="Old Title", chart_ids=["cid-old"]
        )
        dash = dashboard.Dashboard(proto, charts=[chart], stub=self.mock_stub)
        self.mock_stub.UpdateDashboard.return_value = dashboard_pb2.Dashboard(
            name="dashboards/789", title="Old Title", chart_ids=["cid-1", "cid-2"]
        )

        dash.update(chart_ids=["cid-1", "cid-2"])
        request = self.mock_stub.UpdateDashboard.call_args.args[0]
        self.assertEqual(list(request.update_mask.paths), ["chart_ids"])
        self.assertEqual(list(request.dashboard.chart_ids), ["cid-1", "cid-2"])
        self.assertEqual(list(dash.chart_ids), ["cid-1", "cid-2"])
        self.assertEqual(list(dash.charts), [])

    def test_dashboard_update_sets_message_field(self) -> None:
        proto = dashboard_pb2.Dashboard(name="dashboards/789", title="Title")
        dash = dashboard.Dashboard(proto, stub=self.mock_stub)
        layout = dashboard_pb2.LayoutSpec(type=dashboard_pb2.LayoutSpec.LayoutType.GRID, columns=2)
        self.mock_stub.UpdateDashboard.side_effect = lambda req, timeout=None: req.dashboard

        dash.update(chart_layout=layout)
        request = self.mock_stub.UpdateDashboard.call_args.args[0]
        self.assertEqual(list(request.update_mask.paths), ["chart_layout"])
        self.assertEqual(
            request.dashboard.chart_layout.type, dashboard_pb2.LayoutSpec.LayoutType.GRID
        )
        self.assertEqual(dash.to_proto().chart_layout.columns, 2)

    def test_dashboard_update_clears_message_field_on_none(self) -> None:
        proto = dashboard_pb2.Dashboard(
            name="dashboards/789",
            title="Title",
            chart_layout=dashboard_pb2.LayoutSpec(
                type=dashboard_pb2.LayoutSpec.LayoutType.GRID, columns=2
            ),
        )
        dash = dashboard.Dashboard(proto, stub=self.mock_stub)
        self.mock_stub.UpdateDashboard.side_effect = lambda req, timeout=None: req.dashboard

        dash.update(chart_layout=None)
        request = self.mock_stub.UpdateDashboard.call_args.args[0]
        self.assertEqual(list(request.update_mask.paths), ["chart_layout"])
        self.assertFalse(dash.to_proto().HasField("chart_layout"))

    def test_dashboard_update_clears_scalar_and_repeated_fields_on_none(self) -> None:
        plot = dashboard.create_plot(title="Plot 1")
        chart = dashboard.create_chart(title="Chart 1", experiment_id=123, plots=[plot])
        proto = dashboard_pb2.Dashboard(
            name="dashboards/789",
            title="Title",
            description="To clear",
            chart_ids=["cid-1"],
        )
        dash = dashboard.Dashboard(proto, charts=[chart], stub=self.mock_stub)
        self.mock_stub.UpdateDashboard.side_effect = lambda req, timeout=None: req.dashboard

        dash.update(description=None, chart_ids=None)
        request = self.mock_stub.UpdateDashboard.call_args.args[0]
        self.assertEqual(list(request.update_mask.paths), ["description", "chart_ids"])
        self.assertEqual(dash.to_proto().description, "")
        self.assertEqual(list(dash.chart_ids), [])
        self.assertEqual(list(dash.charts), [])

    def test_dashboard_update_empty_kwargs_raises(self) -> None:
        dash = dashboard.Dashboard(dashboard_pb2.Dashboard(title="Keep"), stub=self.mock_stub)
        with self.assertRaisesRegex(ValueError, "At least one field"):
            dash.update()
        self.assertEqual(dash.title, "Keep")
        self.mock_stub.UpdateDashboard.assert_not_called()

    def test_dashboard_update_unknown_field_raises_without_mutating(self) -> None:
        proto = dashboard_pb2.Dashboard(name="dashboards/1", title="Original")
        dash = dashboard.Dashboard(proto, stub=self.mock_stub)
        with self.assertRaisesRegex(ValueError, "Unknown field 'invalid_field'"):
            dash.update(title="Changed", invalid_field="foo")
        self.assertEqual(dash.title, "Original")
        self.mock_stub.UpdateDashboard.assert_not_called()

    def test_dashboard_update_reserved_charts_field_raises(self) -> None:
        proto = dashboard_pb2.Dashboard(name="dashboards/1", title="Original")
        dash = dashboard.Dashboard(proto, stub=self.mock_stub)
        with self.assertRaisesRegex(ValueError, "Unknown field 'charts'"):
            dash.update(charts=[])
        self.assertEqual(dash.title, "Original")
        self.mock_stub.UpdateDashboard.assert_not_called()

    def test_dashboard_update_repeated_field_invalid_type_raises(self) -> None:
        proto = dashboard_pb2.Dashboard(
            name="dashboards/1", title="Original", chart_ids=["cid-keep"]
        )
        dash = dashboard.Dashboard(proto, stub=self.mock_stub)
        for bad_value in (123, "not-a-list", b"bytes", {"cid": "val"}):
            with self.subTest(bad_value=bad_value):
                with self.assertRaisesRegex(TypeError, "Field 'chart_ids' is repeated"):
                    dash.update(chart_ids=bad_value)
        self.assertEqual(list(dash.chart_ids), ["cid-keep"])
        self.mock_stub.UpdateDashboard.assert_not_called()

    def test_dashboard_update_incompatible_proto_types_preserve_state(self) -> None:
        proto = dashboard_pb2.Dashboard(name="dashboards/1", title="Original")
        dash = dashboard.Dashboard(proto, stub=self.mock_stub)
        for kwargs in (
            {"title": 123},
            {"chart_layout": dashboard_pb2.Chart(title="Wrong Message")},
        ):
            with self.subTest(kwargs=kwargs):
                with self.assertRaises(TypeError):
                    dash.update(**kwargs)
        self.assertEqual(dash.title, "Original")
        self.assertFalse(dash.to_proto().HasField("chart_layout"))
        self.mock_stub.UpdateDashboard.assert_not_called()

    def test_dashboard_update_rpc_failure_preserves_local_state_and_charts(self) -> None:
        plot = dashboard.create_plot(title="Plot 1")
        chart = dashboard.create_chart(title="Chart 1", experiment_id=123, plots=[plot])
        proto = dashboard_pb2.Dashboard(name="dashboards/1", title="Original", chart_ids=["cid-1"])
        dash = dashboard.Dashboard(proto, charts=[chart], stub=self.mock_stub)
        self.mock_stub.UpdateDashboard.side_effect = RuntimeError("rpc failed")
        with self.assertRaisesRegex(RuntimeError, "rpc failed"):
            dash.update(title="Changed", chart_ids=["cid-2"])
        self.assertEqual(dash.title, "Original")
        self.assertEqual(list(dash.chart_ids), ["cid-1"])
        self.assertEqual(len(dash.charts), 1)

    def test_is_repeated_field_supports_protobuf5_and_protobuf6_descriptors(self) -> None:
        proto6_repeated = types.SimpleNamespace(is_repeated=True)
        proto6_scalar = types.SimpleNamespace(is_repeated=False)
        proto5_repeated = types.SimpleNamespace(label=3, LABEL_REPEATED=3)
        proto5_scalar = types.SimpleNamespace(label=1, LABEL_REPEATED=3)

        self.assertTrue(dashboard._is_repeated_field(proto6_repeated))
        self.assertFalse(dashboard._is_repeated_field(proto6_scalar))
        self.assertTrue(dashboard._is_repeated_field(proto5_repeated))
        self.assertFalse(dashboard._is_repeated_field(proto5_scalar))


class GetDashboardServiceStubTest(unittest.TestCase):
    def setUp(self) -> None:
        super().setUp()
        dashboard.get_dashboard_service_stub.cache_clear()
        self.insecure_patch = mock.patch.object(grpc, "insecure_channel", autospec=True)
        self.secure_patch = mock.patch.object(grpc, "secure_channel", autospec=True)
        self.creds_patch = mock.patch.object(grpc, "ssl_channel_credentials", autospec=True)
        self.mock_insecure = self.insecure_patch.start()
        self.mock_secure = self.secure_patch.start()
        self.mock_creds = self.creds_patch.start()
        self.addCleanup(self.insecure_patch.stop)
        self.addCleanup(self.secure_patch.stop)
        self.addCleanup(self.creds_patch.stop)
        self.addCleanup(dashboard.get_dashboard_service_stub.cache_clear)

    def test_unset_endpoint_defaults_to_localhost_and_caches_stub(self) -> None:
        with mock.patch.dict(os.environ, {}, clear=True):
            stub1 = dashboard.get_dashboard_service_stub()
            stub2 = dashboard.get_dashboard_service_stub()
            self.assertIs(stub1, stub2)
            self.mock_insecure.assert_called_once_with("localhost:8080")
            self.mock_secure.assert_not_called()

    def test_blank_endpoint_defaults_to_localhost(self) -> None:
        with mock.patch.dict(os.environ, {"XMANAGER_DASHBOARD_ENDPOINT": " \t "}, clear=True):
            stub = dashboard.get_dashboard_service_stub()
            self.assertIsNotNone(stub)
            self.mock_insecure.assert_called_once_with("localhost:8080")
            self.mock_secure.assert_not_called()

    def test_leading_and_trailing_spaces_are_trimmed(self) -> None:
        with mock.patch.dict(
            os.environ, {"XMANAGER_DASHBOARD_ENDPOINT": "  localhost:8080\t"}, clear=True
        ):
            stub = dashboard.get_dashboard_service_stub()
            self.assertIsNotNone(stub)
            self.mock_insecure.assert_called_once_with("localhost:8080")
            self.mock_secure.assert_not_called()

    def test_endpoint_change_returns_distinct_cached_stub(self) -> None:
        with mock.patch.dict(
            os.environ, {"XMANAGER_DASHBOARD_ENDPOINT": "localhost:8080"}, clear=True
        ):
            local_stub = dashboard.get_dashboard_service_stub()
            self.mock_insecure.assert_called_once_with("localhost:8080")

        with mock.patch.dict(
            os.environ, {"XMANAGER_DASHBOARD_ENDPOINT": "remote.example.com:443"}, clear=True
        ):
            remote_stub = dashboard.get_dashboard_service_stub()
            self.mock_secure.assert_called_once_with(
                "remote.example.com:443", self.mock_creds.return_value
            )
        self.assertIsNot(local_stub, remote_stub)

    def test_local_endpoints_use_insecure_channel(self) -> None:
        for endpoint in (
            "localhost:8080",
            "LOCALHOST:8080",
            "localhost",
            "127.0.0.1:8080",
            "0.0.0.0:8080",
            "[::1]:8080",
            "[::1]",
            "[::]:8080",
            "::1",
            "::",
            "dns:///localhost:8080",
            "dns:///[::1]:8080",
        ):
            with self.subTest(endpoint=endpoint):
                dashboard.get_dashboard_service_stub.cache_clear()
                self.mock_insecure.reset_mock()
                self.mock_secure.reset_mock()
                with mock.patch.dict(os.environ, {"XMANAGER_DASHBOARD_ENDPOINT": endpoint}):
                    stub = dashboard.get_dashboard_service_stub()
                    self.mock_insecure.assert_called_once_with(endpoint)
                    self.mock_secure.assert_not_called()
                    self.assertIsNotNone(stub)

    def test_remote_and_non_local_targets_use_secure_channel(self) -> None:
        for endpoint in (
            "dns:///remote.example.com:443",
            "remote.example.com:443",
            "2001:db8::1",
            "localhost.evil.com:443",
            "127.0.0.1.evil.com:443",
            "[::1]evil.com:443",
            "[::1",
            "dns://evil.com/localhost:8080",
            "dns://8.8.8.8/127.0.0.1:8080",
            "https://evil.com/localhost:8080",
            "http://evil.com/localhost",
            "xds:///localhost:8080",
            "dns:///localhost:8080/evil",
            "localhost:8080/evil",
            "[::1]:8080/evil",
            "localhost:notaport",
            "localhost:0",
            "localhost:999999",
            "ipv4:127.0.0.1:8080",
        ):
            with self.subTest(endpoint=endpoint):
                dashboard.get_dashboard_service_stub.cache_clear()
                self.mock_insecure.reset_mock()
                self.mock_secure.reset_mock()
                self.mock_creds.reset_mock()
                with mock.patch.dict(os.environ, {"XMANAGER_DASHBOARD_ENDPOINT": endpoint}):
                    stub = dashboard.get_dashboard_service_stub()
                    self.mock_creds.assert_called_once()
                    self.mock_secure.assert_called_once_with(endpoint, self.mock_creds.return_value)
                    self.mock_insecure.assert_not_called()
                    self.assertIsNotNone(stub)

    def test_unsafe_endpoint_characters_raise_without_echoing_raw_value(self) -> None:
        cases = (
            ("localhost:secret@evil.com", "credentials, a query, or a fragment"),
            ("dns:///localhost:secret@evil.com", "credentials, a query, or a fragment"),
            ("localhost:8080?token=secret", "credentials, a query, or a fragment"),
            ("localhost:8080#secret", "credentials, a query, or a fragment"),
            ("localhost:8080\nsecret", "whitespace or non-printable"),
            ("localhost:\x00secret", "whitespace or non-printable"),
            ("localhost:8080\udcffsecret", "whitespace or non-printable"),
            ("localhost:8080 secret", "whitespace or non-printable"),
        )
        for endpoint, expected_pattern in cases:
            with self.subTest(endpoint=endpoint):
                dashboard.get_dashboard_service_stub.cache_clear()
                with mock.patch.object(os, "environ", {"XMANAGER_DASHBOARD_ENDPOINT": endpoint}):
                    with self.assertRaisesRegex(ValueError, expected_pattern) as ctx:
                        dashboard.get_dashboard_service_stub()
                self.assertNotIn("secret", str(ctx.exception))
                self.mock_insecure.assert_not_called()
                self.mock_secure.assert_not_called()


if __name__ == "__main__":
    unittest.main()

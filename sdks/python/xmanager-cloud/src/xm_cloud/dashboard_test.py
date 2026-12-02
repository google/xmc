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
        with self.assertRaises(ValueError):
            dashboard.create_chart(
                title="Empty Chart",
                experiment_id=123,
                plots=[],
            )

    def test_create_dashboard(self) -> None:
        plot = dashboard.create_plot(title="Loss Plot")
        chart = dashboard.create_chart(
            title="Loss Chart",
            experiment_id=123,
            plots=[plot],
        )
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

        request = self.mock_stub.CreateDashboard.call_args.args[0]
        self.assertIsInstance(request, api_pb2.CreateDashboardRequest)
        self.assertEqual(request.dashboard.title, "Main Dashboard")
        self.assertEqual(request.dashboard.description, "Training metrics")
        self.assertEqual(len(request.charts), 1)
        self.assertEqual(request.charts[0].xid, 123)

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
        with self.assertRaises(ValueError):
            dashboard.create_dashboard(title="Empty Dash", charts=[])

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

        request = self.mock_stub.GetDashboard.call_args.args[0]
        self.assertIsInstance(request, api_pb2.GetDashboardRequest)
        self.assertEqual(request.name, "dashboards/99")

    def test_list_dashboards_single_and_multi_page(self) -> None:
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
        first_req = self.mock_stub.ListDashboards.call_args_list[0].args[0]
        second_req = self.mock_stub.ListDashboards.call_args_list[1].args[0]
        self.assertEqual(first_req.filter, 'title="One"')
        self.assertEqual(first_req.page_token, "")
        self.assertEqual(second_req.page_token, "tok-2")

    def test_list_dashboards_repeated_page_token_raises(self) -> None:
        page = api_pb2.ListDashboardsResponse(
            dashboards=[dashboard_pb2.Dashboard(name="dashboards/1", title="One")],
            next_page_token="stuck-token",
        )
        self.mock_stub.ListDashboards.side_effect = [page, page]

        with self.assertRaises(RuntimeError):
            dashboard.list_dashboards()

    def test_dashboard_update_scalar_and_no_delete(self) -> None:
        proto = dashboard_pb2.Dashboard(name="dashboards/789", title="Old Title")
        dash = dashboard.Dashboard(proto, stub=self.mock_stub)

        self.assertFalse(hasattr(dash, "delete"))
        self.assertFalse(hasattr(dash, "delete_dashboard"))

        updated = dashboard_pb2.Dashboard(
            name="dashboards/789", title="New Title", description="Updated"
        )
        self.mock_stub.UpdateDashboard.return_value = updated

        dash.update(title="New Title", description="Updated")
        self.mock_stub.UpdateDashboard.assert_called_once()
        request = self.mock_stub.UpdateDashboard.call_args.args[0]
        self.assertIsInstance(request, api_pb2.UpdateDashboardRequest)
        self.assertEqual(request.dashboard.title, "New Title")
        self.assertEqual(request.dashboard.description, "Updated")
        self.assertEqual(list(request.update_mask.paths), ["title", "description"])
        self.assertEqual(dash.title, "New Title")

    def test_dashboard_update_repeated_chart_ids(self) -> None:
        plot = dashboard.create_plot(title="Plot 1")
        chart = dashboard.create_chart(title="Chart 1", experiment_id=123, plots=[plot])
        proto = dashboard_pb2.Dashboard(
            name="dashboards/789",
            title="Old Title",
            chart_ids=["cid-old"],
        )
        dash = dashboard.Dashboard(proto, charts=[chart], stub=self.mock_stub)

        returned = dashboard_pb2.Dashboard(
            name="dashboards/789",
            title="Old Title",
            chart_ids=["cid-1", "cid-2"],
        )
        self.mock_stub.UpdateDashboard.return_value = returned

        dash.update(chart_ids=["cid-1", "cid-2"])
        request = self.mock_stub.UpdateDashboard.call_args.args[0]
        self.assertEqual(list(request.update_mask.paths), ["chart_ids"])
        self.assertEqual(list(request.dashboard.chart_ids), ["cid-1", "cid-2"])
        self.assertEqual(list(dash.chart_ids), ["cid-1", "cid-2"])
        # Updating chart_ids invalidates the cached inline charts from creation.
        self.assertEqual(list(dash.charts), [])

    def test_dashboard_update_message_field_and_clear(self) -> None:
        proto = dashboard_pb2.Dashboard(name="dashboards/789", title="Title")
        dash = dashboard.Dashboard(proto, stub=self.mock_stub)

        layout = dashboard_pb2.LayoutSpec(
            type=dashboard_pb2.LayoutSpec.LayoutType.GRID,
            columns=2,
        )
        self.mock_stub.UpdateDashboard.side_effect = lambda req: req.dashboard

        dash.update(chart_layout=layout)
        self.assertEqual(dash.to_proto().chart_layout.columns, 2)

        dash.update(chart_layout=None)
        self.assertFalse(dash.to_proto().HasField("chart_layout"))

    def test_dashboard_update_empty_kwargs_raises(self) -> None:
        dash = dashboard.Dashboard(dashboard_pb2.Dashboard(), stub=self.mock_stub)
        with self.assertRaises(ValueError):
            dash.update()

    def test_dashboard_update_unknown_field_raises_without_mutating(self) -> None:
        proto = dashboard_pb2.Dashboard(name="dashboards/1", title="Original")
        dash = dashboard.Dashboard(proto, stub=self.mock_stub)
        with self.assertRaises(ValueError):
            dash.update(title="Changed", invalid_field="foo")
        self.assertEqual(dash.title, "Original")
        self.mock_stub.UpdateDashboard.assert_not_called()

    def test_dashboard_update_reserved_charts_field_raises(self) -> None:
        proto = dashboard_pb2.Dashboard(name="dashboards/1", title="Original")
        dash = dashboard.Dashboard(proto, stub=self.mock_stub)
        with self.assertRaises(ValueError):
            dash.update(charts=[])

    def test_dashboard_update_repeated_field_invalid_type_raises(self) -> None:
        proto = dashboard_pb2.Dashboard(name="dashboards/1", title="Original")
        dash = dashboard.Dashboard(proto, stub=self.mock_stub)
        for bad_value in (123, "not-a-list", b"bytes"):
            with self.assertRaises(TypeError):
                dash.update(chart_ids=bad_value)
        self.mock_stub.UpdateDashboard.assert_not_called()

    def test_dashboard_update_rpc_failure_preserves_local_state(self) -> None:
        proto = dashboard_pb2.Dashboard(name="dashboards/1", title="Original")
        dash = dashboard.Dashboard(proto, stub=self.mock_stub)
        self.mock_stub.UpdateDashboard.side_effect = RuntimeError("rpc failed")
        with self.assertRaises(RuntimeError):
            dash.update(title="Changed")
        self.assertEqual(dash.title, "Original")


class GetDashboardServiceStubTest(unittest.TestCase):
    def setUp(self) -> None:
        super().setUp()
        dashboard.get_dashboard_service_stub.cache_clear()

    def tearDown(self) -> None:
        super().tearDown()
        dashboard.get_dashboard_service_stub.cache_clear()

    @mock.patch.object(grpc, "insecure_channel", autospec=True)
    def test_local_endpoints_use_insecure_channel(self, mock_insecure_channel) -> None:
        for endpoint in (
            "localhost:8080",
            "LOCALHOST:8080",
            "localhost",
            "127.0.0.1:8080",
            "[::1]:8080",
            "[::]:8080",
            "dns:///localhost:8080",
        ):
            dashboard.get_dashboard_service_stub.cache_clear()
            mock_insecure_channel.reset_mock()
            with mock.patch.dict(os.environ, {"XMANAGER_DASHBOARD_ENDPOINT": endpoint}):
                stub = dashboard.get_dashboard_service_stub()
                mock_insecure_channel.assert_called_once_with(endpoint)
                self.assertIsNotNone(stub)

    @mock.patch.object(grpc, "insecure_channel", autospec=True)
    def test_blank_endpoint_defaults_to_localhost(self, mock_insecure_channel) -> None:
        with mock.patch.dict(os.environ, {"XMANAGER_DASHBOARD_ENDPOINT": "   "}):
            stub = dashboard.get_dashboard_service_stub()
            mock_insecure_channel.assert_called_once_with("localhost:8080")
            self.assertIsNotNone(stub)

    @mock.patch.object(grpc, "secure_channel", autospec=True)
    @mock.patch.object(grpc, "ssl_channel_credentials", autospec=True)
    def test_remote_and_spoofed_local_prefixes_use_secure_channel(
        self, mock_ssl_creds, mock_secure_channel
    ) -> None:
        for endpoint in (
            "dns:///remote.example.com:443",
            "remote.example.com:443",
            "localhost.evil.com:443",
            "127.0.0.1.evil.com:443",
            "[::1]evil.com:443",
            "dns:///localhost/evil.com:443",
        ):
            dashboard.get_dashboard_service_stub.cache_clear()
            mock_ssl_creds.reset_mock()
            mock_secure_channel.reset_mock()
            with mock.patch.dict(os.environ, {"XMANAGER_DASHBOARD_ENDPOINT": endpoint}):
                stub = dashboard.get_dashboard_service_stub()
                mock_ssl_creds.assert_called_once()
                mock_secure_channel.assert_called_once_with(endpoint, mock_ssl_creds.return_value)
                self.assertIsNotNone(stub)


if __name__ == "__main__":
    unittest.main()

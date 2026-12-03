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

"""Dashboard, Chart, and Plot wrappers for XManager on Cloud."""

from __future__ import annotations

import functools
import ipaddress
import os
import urllib.parse
from collections.abc import Iterable, Mapping, Sequence
from typing import Any

import grpc
from google.protobuf import field_mask_pb2
from xmanager_cloud.dashboard_service.proto import (
    dashboard_service_pb2 as api_pb2,
    dashboard_service_pb2_grpc as api_pb2_grpc,
    messages_pb2 as dashboard_pb2,
)

_DEFAULT_DASHBOARD_ENDPOINT = "localhost:8080"
_DEFAULT_RPC_TIMEOUT_SECONDS = 30.0
_MAX_LIST_PAGES = 1000
_LOCAL_HOSTS = frozenset({"localhost", "127.0.0.1", "::1", "::", "0.0.0.0"})


def _validate_endpoint(raw: str) -> str:
    """Validates an endpoint read from ``XMANAGER_DASHBOARD_ENDPOINT``."""
    cleaned = raw.strip(" \t")
    if not cleaned:
        return _DEFAULT_DASHBOARD_ENDPOINT
    if any(ch.isspace() or not ch.isprintable() for ch in cleaned):
        raise ValueError(
            "Invalid XMANAGER_DASHBOARD_ENDPOINT: whitespace or non-printable"
            " characters are not allowed."
        )
    if any(ch in cleaned for ch in "@?#"):
        raise ValueError(
            "Invalid XMANAGER_DASHBOARD_ENDPOINT: credentials, a query, or a"
            " fragment are not allowed."
        )
    return cleaned


def _is_ipv6_address(text: str) -> bool:
    """Reports whether ``text`` is an unbracketed IPv6 literal."""
    try:
        return isinstance(ipaddress.ip_address(text), ipaddress.IPv6Address)
    except ValueError:
        return False


def _extract_local_host(endpoint: str) -> str | None:
    """Extracts a validated host from bare or ``dns:///`` targets; fails closed."""
    target = endpoint.lower()
    if target.startswith("dns:///"):
        target = target.removeprefix("dns:///")
    elif "://" in target:
        return None
    if target.count(":") > 1 and not target.startswith("["):
        return target if _is_ipv6_address(target) else None
    try:
        parts = urllib.parse.urlsplit(f"//{target}")
        port = parts.port
    except ValueError:
        return None
    has_extra = parts.path or parts.query or parts.fragment or parts.username or parts.password
    if has_extra or not parts.hostname or (port is not None and port < 1):
        return None
    return parts.hostname


def _is_local_endpoint(endpoint: str) -> bool:
    """Reports whether a validated gRPC target addresses a local/loopback host."""
    return _extract_local_host(endpoint) in _LOCAL_HOSTS


@functools.lru_cache
def _get_cached_stub(endpoint: str) -> api_pb2_grpc.DashboardServiceStub:
    """Returns a cached DashboardServiceStub keyed by validated endpoint."""
    if _is_local_endpoint(endpoint):
        channel = grpc.insecure_channel(endpoint)
    else:
        channel = grpc.secure_channel(endpoint, grpc.ssl_channel_credentials())
    return api_pb2_grpc.DashboardServiceStub(channel)


class _DashboardServiceStubGetter:
    """Callable accessor for the endpoint-keyed cached DashboardService stub."""

    def __call__(self) -> api_pb2_grpc.DashboardServiceStub:
        """Returns a cached gRPC stub for DashboardService.

        Uses an insecure channel for validated local/loopback endpoints and a TLS
        channel for remote or non-local endpoints. Cached per validated endpoint
        so updating ``XMANAGER_DASHBOARD_ENDPOINT`` takes effect immediately.

        Returns:
            A cached ``DashboardServiceStub`` bound to ``XMANAGER_DASHBOARD_ENDPOINT``
            (defaulting to ``localhost:8080``).

        Raises:
            ValueError: If ``XMANAGER_DASHBOARD_ENDPOINT`` contains whitespace,
                non-printable characters, credentials, a query, or a fragment.
        """
        raw_endpoint = os.environ.get("XMANAGER_DASHBOARD_ENDPOINT", "")
        endpoint = _validate_endpoint(raw_endpoint)
        return _get_cached_stub(endpoint)

    def cache_clear(self) -> None:
        """Clears the cached ``DashboardServiceStub`` instances."""
        _get_cached_stub.cache_clear()


get_dashboard_service_stub = _DashboardServiceStubGetter()


class Plot:
    """A plot visualization inside a chart."""

    def __init__(self, plot_proto: dashboard_pb2.PlotSpec) -> None:
        """Initializes a Plot wrapper from a ``PlotSpec`` protobuf message."""
        self._plot_proto = plot_proto

    @property
    def title(self) -> str:
        """The display title of the plot."""
        return str(self._plot_proto.title)

    @property
    def plot_id(self) -> str:
        """The unique identifier of the plot within its chart."""
        return str(self._plot_proto.plot_id)

    def to_proto(self) -> dashboard_pb2.PlotSpec:
        """Returns the underlying ``PlotSpec`` protobuf message."""
        return self._plot_proto


class Chart:
    """A chart inside a dashboard, referencing an experiment and containing Plots."""

    def __init__(self, chart_proto: dashboard_pb2.Chart) -> None:
        """Initializes a Chart wrapper from a ``Chart`` protobuf message."""
        self._chart_proto = chart_proto

    @property
    def title(self) -> str:
        """The display title of the chart."""
        return str(self._chart_proto.title)

    @property
    def experiment_id(self) -> int:
        """The XID of the experiment referenced by this chart."""
        return int(self._chart_proto.xid)

    @property
    def experiment_name(self) -> str:
        """The full resource name of the experiment referenced by this chart."""
        return f"experiments/{self.experiment_id}"

    @property
    def plots(self) -> Sequence[Plot]:
        """The sequence of plots contained in this chart."""
        return tuple(Plot(plot_proto) for plot_proto in self._chart_proto.plots)

    def to_proto(self) -> dashboard_pb2.Chart:
        """Returns the underlying ``Chart`` protobuf message."""
        return self._chart_proto


def _is_repeated_field(field_desc: Any) -> bool:
    """Checks whether a protobuf FieldDescriptor is repeated across protobuf 5/6."""
    if hasattr(field_desc, "is_repeated"):
        return bool(field_desc.is_repeated)
    return bool(field_desc.label == field_desc.LABEL_REPEATED)


def _apply_dashboard_field(proto: dashboard_pb2.Dashboard, key: str, value: Any) -> None:
    """Validates and applies a single field update onto a Dashboard proto copy."""
    field_desc = proto.DESCRIPTOR.fields_by_name.get(key)
    if field_desc is None:
        raise ValueError(f"Unknown field {key!r} for Dashboard.")

    if value is None:
        proto.ClearField(key)
        return

    if _is_repeated_field(field_desc):
        if not isinstance(value, Iterable) or isinstance(value, (str, bytes, Mapping)):
            raise TypeError(
                f"Field {key!r} is repeated and expects a non-string, non-mapping"
                f" iterable, got {type(value).__name__}."
            )
        repeated_field = getattr(proto, key)
        del repeated_field[:]
        repeated_field.extend(value)
        return

    if field_desc.type == field_desc.TYPE_MESSAGE:
        getattr(proto, key).CopyFrom(value)
        return

    setattr(proto, key, value)


class Dashboard:
    """A standalone dashboard resource containing one or more Charts."""

    def __init__(
        self,
        dashboard_proto: dashboard_pb2.Dashboard,
        charts: Sequence[Chart] | None = None,
        stub: api_pb2_grpc.DashboardServiceStub | None = None,
    ) -> None:
        """Initializes a Dashboard wrapper.

        Args:
            dashboard_proto: Underlying ``Dashboard`` protobuf message.
            charts: Optional sequence of ``Chart`` wrappers created inline with
                this dashboard. The ``Dashboard`` protobuf stores ``chart_ids``
                rather than embedded ``Chart`` messages.
            stub: Optional gRPC stub override; defaults to
                ``get_dashboard_service_stub()``.
        """
        self._dashboard_proto = dashboard_proto
        self._charts: tuple[Chart, ...] = tuple(charts) if charts is not None else ()
        self._stub = stub if stub is not None else get_dashboard_service_stub()

    @property
    def name(self) -> str:
        """The standalone resource name of the dashboard (e.g. ``dashboards/123``)."""
        return str(self._dashboard_proto.name)

    @property
    def id(self) -> str:
        """The unique ID of the dashboard."""
        return self.name.rsplit("/", 1)[-1] if self.name else ""

    @property
    def title(self) -> str:
        """The display title of the dashboard."""
        return str(self._dashboard_proto.title)

    @property
    def chart_ids(self) -> Sequence[str]:
        """The sequence of chart UUIDs associated with this dashboard."""
        return tuple(self._dashboard_proto.chart_ids)

    @property
    def charts(self) -> Sequence[Chart]:
        """The inline charts supplied at creation time, if any."""
        return self._charts

    def to_proto(self) -> dashboard_pb2.Dashboard:
        """Returns the underlying ``Dashboard`` protobuf message."""
        return self._dashboard_proto

    def update(self, **kwargs: Any) -> None:
        """Updates fields on the dashboard and saves via gRPC.

        An AIP-134 ``FieldMask`` is automatically populated in
        ``UpdateDashboardRequest`` containing the keys passed in ``kwargs``.
        Mutations are staged on a copy so local state stays unchanged if
        validation or the RPC fails.

        Args:
            **kwargs: Fields on the ``Dashboard`` protobuf message to update.

        Raises:
            ValueError: If ``kwargs`` is empty or contains an unknown field.
            TypeError: If a repeated field is passed a non-iterable, string,
                bytes, or mapping value, or if a value has an incompatible
                protobuf type.
        """
        if not kwargs:
            raise ValueError("At least one field must be provided to update.")

        updated_proto = dashboard_pb2.Dashboard()
        updated_proto.CopyFrom(self._dashboard_proto)
        for key, value in kwargs.items():
            _apply_dashboard_field(updated_proto, key, value)

        request = api_pb2.UpdateDashboardRequest(
            dashboard=updated_proto,
            update_mask=field_mask_pb2.FieldMask(paths=list(kwargs)),
        )
        self._dashboard_proto = self._stub.UpdateDashboard(
            request, timeout=_DEFAULT_RPC_TIMEOUT_SECONDS
        )
        if "chart_ids" in kwargs:
            self._charts = ()


def create_plot(title: str, plot_id: str | None = None, **kwargs: Any) -> Plot:
    """Creates a new Plot wrapper.

    Args:
        title: Display title for the plot.
        plot_id: Optional unique identifier for the plot within a chart. If not
            provided, defaults to a slug derived from ``title``.
        **kwargs: Additional fields passed directly to ``PlotSpec``.

    Returns:
        The created ``Plot`` wrapper instance.
    """
    resolved_plot_id = plot_id or title.lower().replace(" ", "_")
    proto = dashboard_pb2.PlotSpec(title=title, plot_id=resolved_plot_id, **kwargs)
    return Plot(proto)


def create_chart(
    title: str,
    experiment_id: int,
    plots: Sequence[Plot | dashboard_pb2.PlotSpec],
    **kwargs: Any,
) -> Chart:
    """Creates a new Chart wrapper referencing an experiment.

    Args:
        title: Display title for the chart.
        experiment_id: XID of the experiment referenced by this chart.
        plots: Non-empty sequence of plots to include in the chart.
        **kwargs: Additional fields passed directly to ``Chart``
            (such as ``description``, ``wid``, or ``plot_layout``).

    Returns:
        The created ``Chart`` wrapper instance.

    Raises:
        ValueError: If ``plots`` is empty.
    """
    if not plots:
        raise ValueError("A Chart must contain at least one Plot.")
    plot_protos = [p.to_proto() if isinstance(p, Plot) else p for p in plots]
    proto = dashboard_pb2.Chart(
        title=title,
        xid=experiment_id,
        plots=plot_protos,
        **kwargs,
    )
    return Chart(proto)


def create_dashboard(
    title: str,
    charts: Sequence[Chart | dashboard_pb2.Chart],
    **kwargs: Any,
) -> Dashboard:
    """Creates a new standalone dashboard resource.

    Args:
        title: Display title for the dashboard.
        charts: One or more charts to create atomically with the dashboard.
        **kwargs: Additional fields passed directly to ``Dashboard``
            (such as ``description`` or ``chart_layout``).

    Returns:
        The created ``Dashboard`` wrapper instance.

    Raises:
        ValueError: If ``charts`` is empty.
    """
    if not charts:
        raise ValueError("A dashboard must contain at least one Chart.")

    chart_protos = [c.to_proto() if isinstance(c, Chart) else c for c in charts]
    proto = dashboard_pb2.Dashboard(title=title, **kwargs)
    request = api_pb2.CreateDashboardRequest(dashboard=proto, charts=chart_protos)

    stub = get_dashboard_service_stub()
    created_proto = stub.CreateDashboard(request, timeout=_DEFAULT_RPC_TIMEOUT_SECONDS)
    chart_wrappers = [c if isinstance(c, Chart) else Chart(c) for c in charts]
    return Dashboard(created_proto, charts=chart_wrappers, stub=stub)


def get_dashboard(name: str) -> Dashboard:
    """Retrieves an existing dashboard by its resource name (e.g. ``dashboards/123``).

    Args:
        name: The standalone resource name of the dashboard.

    Returns:
        The retrieved ``Dashboard`` wrapper instance.
    """
    stub = get_dashboard_service_stub()
    request = api_pb2.GetDashboardRequest(name=name)
    return Dashboard(
        stub.GetDashboard(request, timeout=_DEFAULT_RPC_TIMEOUT_SECONDS),
        stub=stub,
    )


def list_dashboards(*, filter_query: str | None = None) -> Sequence[Dashboard]:
    """Lists dashboards, optionally filtered by an AIP-132 filter query.

    Follows ``next_page_token`` across pages up to ``_MAX_LIST_PAGES``.

    Args:
        filter_query: Optional AIP-132 filter query string.

    Returns:
        A sequence of matching ``Dashboard`` wrapper instances.

    Raises:
        RuntimeError: If the server repeats a pagination token or exceeds the
            maximum page limit.
    """
    stub = get_dashboard_service_stub()
    dashboards: list[Dashboard] = []
    page_token = ""
    seen_tokens: set[str] = set()
    for _ in range(_MAX_LIST_PAGES):
        request = api_pb2.ListDashboardsRequest(
            filter=filter_query or "",
            page_token=page_token,
        )
        response = stub.ListDashboards(request, timeout=_DEFAULT_RPC_TIMEOUT_SECONDS)
        dashboards.extend(Dashboard(proto, stub=stub) for proto in response.dashboards)
        next_token = response.next_page_token
        if not next_token:
            return dashboards
        if next_token in seen_tokens:
            raise RuntimeError("DashboardService.ListDashboards returned a repeated page_token.")
        seen_tokens.add(next_token)
        page_token = next_token
    raise RuntimeError(
        f"DashboardService.ListDashboards exceeded maximum page limit ({_MAX_LIST_PAGES})."
    )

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

"""XManager launch API implementation for XManager on Cloud."""

from __future__ import annotations

import importlib
from types import MappingProxyType
from typing import TYPE_CHECKING, Any

from xm_cloud._study import Study, param, study

if TYPE_CHECKING:
    from xmanager_cloud.experiment_state_server.proto import (
        priority_pb2,
        structured_message_pb2,
        url_pb2,
        work_unit_pb2,
    )
    from xmanager_cloud.xid_service.proto import messages_pb2 as xid_messages_pb2

    from xm_cloud import artifact, dashboard, executor, experiment

    XManagerCloudExperiment = experiment.XManagerCloudExperiment
    XManagerCloudWorkUnit = experiment.XManagerCloudWorkUnit
    WorkUnitSettings = experiment.WorkUnitSettings
    KubernetesJobExecutor = executor.KubernetesJobExecutor
    KubernetesJobExecutorSpec = executor.KubernetesJobExecutorSpec
    create_experiment = experiment.create_experiment
    get_experiment = experiment.get_experiment
    get_work_unit = experiment.get_work_unit
    list_experiments = experiment.list_experiments
    get_current_experiment = experiment.get_current_experiment
    get_current_work_unit = experiment.get_current_work_unit
    Artifact = artifact.Artifact
    delete_artifact = artifact.delete_artifact
    update_artifact = artifact.update_artifact
    Dashboard = dashboard.Dashboard
    Chart = dashboard.Chart
    Plot = dashboard.Plot
    create_dashboard = dashboard.create_dashboard
    create_chart = dashboard.create_chart
    create_plot = dashboard.create_plot
    get_dashboard = dashboard.get_dashboard
    list_dashboards = dashboard.list_dashboards
    Priority = priority_pb2.Priority
    Url = url_pb2.Url
    Acls = xid_messages_pb2.XidAcls
    SchedulingConstraints = work_unit_pb2.SchedulingConstraints
    StructuredMessage = structured_message_pb2.StructuredMessage

# Resolved lazily via PEP 562 __getattr__ so importing `xm_cloud` or the `xmc`
# CLI does not eagerly pull in `xmanager`, `grpcio`, or compiled protos.
_LAZY_EXPORTS: MappingProxyType[str, tuple[str, str]] = MappingProxyType(
    {
        "XManagerCloudExperiment": ("xm_cloud.experiment", "XManagerCloudExperiment"),
        "XManagerCloudWorkUnit": ("xm_cloud.experiment", "XManagerCloudWorkUnit"),
        "WorkUnitSettings": ("xm_cloud.experiment", "WorkUnitSettings"),
        "KubernetesJobExecutor": ("xm_cloud.executor", "KubernetesJobExecutor"),
        "KubernetesJobExecutorSpec": ("xm_cloud.executor", "KubernetesJobExecutorSpec"),
        "create_experiment": ("xm_cloud.experiment", "create_experiment"),
        "get_experiment": ("xm_cloud.experiment", "get_experiment"),
        "get_work_unit": ("xm_cloud.experiment", "get_work_unit"),
        "list_experiments": ("xm_cloud.experiment", "list_experiments"),
        "get_current_experiment": ("xm_cloud.experiment", "get_current_experiment"),
        "get_current_work_unit": ("xm_cloud.experiment", "get_current_work_unit"),
        "Artifact": ("xm_cloud.artifact", "Artifact"),
        "delete_artifact": ("xm_cloud.artifact", "delete_artifact"),
        "update_artifact": ("xm_cloud.artifact", "update_artifact"),
        "Dashboard": ("xm_cloud.dashboard", "Dashboard"),
        "Chart": ("xm_cloud.dashboard", "Chart"),
        "Plot": ("xm_cloud.dashboard", "Plot"),
        "create_dashboard": ("xm_cloud.dashboard", "create_dashboard"),
        "create_chart": ("xm_cloud.dashboard", "create_chart"),
        "create_plot": ("xm_cloud.dashboard", "create_plot"),
        "get_dashboard": ("xm_cloud.dashboard", "get_dashboard"),
        "list_dashboards": ("xm_cloud.dashboard", "list_dashboards"),
        "Priority": (
            "xmanager_cloud.experiment_state_server.proto.priority_pb2",
            "Priority",
        ),
        "Url": ("xmanager_cloud.experiment_state_server.proto.url_pb2", "Url"),
        "Acls": ("xmanager_cloud.xid_service.proto.messages_pb2", "XidAcls"),
        "SchedulingConstraints": (
            "xmanager_cloud.experiment_state_server.proto.work_unit_pb2",
            "SchedulingConstraints",
        ),
        "StructuredMessage": (
            "xmanager_cloud.experiment_state_server.proto.structured_message_pb2",
            "StructuredMessage",
        ),
    }
)

__all__ = [
    "Acls",
    "Artifact",
    "Chart",
    "Dashboard",
    "KubernetesJobExecutor",
    "KubernetesJobExecutorSpec",
    "Plot",
    "Priority",
    "SchedulingConstraints",
    "StructuredMessage",
    "Study",
    "Url",
    "WorkUnitSettings",
    "XManagerCloudExperiment",
    "XManagerCloudWorkUnit",
    "create_chart",
    "create_dashboard",
    "create_experiment",
    "create_plot",
    "delete_artifact",
    "get_current_experiment",
    "get_current_work_unit",
    "get_dashboard",
    "get_experiment",
    "get_work_unit",
    "list_dashboards",
    "list_experiments",
    "param",
    "study",
    "update_artifact",
]


def __getattr__(name: str) -> Any:
    """Lazily resolves public `xm_cloud` re-exports on first attribute access.

    Args:
        name: Requested attribute name on the `xm_cloud` package.

    Returns:
        The resolved class, function, or protobuf symbol.

    Raises:
        AttributeError: If `name` is not a public export of `xm_cloud`.
    """
    target = _LAZY_EXPORTS.get(name)
    if target is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    module_name, attr_name = target
    value = getattr(importlib.import_module(module_name), attr_name)
    globals()[name] = value
    return value


def __dir__() -> list[str]:
    """Returns sorted attribute names including lazy public exports."""
    return sorted(set(globals()) | set(__all__))

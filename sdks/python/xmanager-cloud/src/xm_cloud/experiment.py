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

# pylint: disable=too-many-lines  # mixes experiment/work-unit models, study parameter coercion, scheduling constraints and gRPC CRUD/pagination; TODO: review SRP/DRY and split by responsibility

"""Implementation of an experiment running on the XManager on Cloud backend."""

from __future__ import annotations

import asyncio
import dataclasses
import datetime
import enum
import functools
import itertools
import logging
import math
import os
import re
import sys
import threading
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from concurrent import futures
from types import MappingProxyType, TracebackType
from typing import Any, cast, overload

import attr
import termcolor
from google.longrunning import operations_pb2
from google.protobuf import field_mask_pb2, json_format
from xmanager import xm
from xmanager.xm import (
    async_packager,
    id_predictor as xm_id_predictor,
    job_blocks as xm_job_blocks,
    job_operators as xm_job_operators,
    utils as xm_utils,
)
from xmanager.xm_local import executables
from xmanager_cloud.experiment_state_server import experiment_state_api
from xmanager_cloud.experiment_state_server.proto import (
    api_pb2 as experiment_state_service_pb2,
    artifact_pb2,
    experiment_pb2,
    priority_pb2,
    resources_pb2,
    status_message_pb2,
    status_pb2,
    structured_message_pb2,
    study_pb2,
    url_pb2,
    work_unit_pb2,
)
from xmanager_cloud.xid_service.proto import messages_pb2 as xid_messages_pb2

from xm_cloud import (
    _study as xm_cloud_study,
    artifact,
    dashboard,
    executor as xm_cloud_executor,
    snapshot_code,
)
from xm_cloud.cli import terminal_text
from xm_cloud.packaging import router as packaging_router

_logger = logging.getLogger(__name__)

_WELCOME_MESSAGE = """
Welcome to XManager on Cloud!"""

_DEFAULT_QUEUE_NAME = "cpu-queue"
_DEFAULT_RPC_TIMEOUT_SECONDS = 30.0
_MAX_LIST_PAGES = 1000
_MAX_INT32 = (1 << 31) - 1
_MAX_INT64 = (1 << 63) - 1
_DNS_LABEL_MAX_LEN = 63
_NON_DNS_LABEL_RE = re.compile(r"[^a-z0-9]+")
_QUEUE_NAME_RE = re.compile(r"[a-z0-9](?:[a-z0-9.-]{0,251}[a-z0-9])?", re.ASCII)
_EXPERIMENT_NAME_RE = re.compile(r"experiments/([1-9][0-9]{0,18})", re.ASCII)
_WORK_UNIT_NAME_RE = re.compile(
    r"experiments/([1-9][0-9]{0,18})/workUnits/([1-9][0-9]{0,18})",
    re.ASCII,
)
_WORK_UNIT_OP_NAME_RE = re.compile(
    r"(experiments/([1-9][0-9]{0,18})/workUnits/([1-9][0-9]{0,18}))/operations/[!-.\x30-\x7e]+",
    re.ASCII,
)

_TPU_TYPE_TO_GKE_ACCELERATOR = {
    xm.ResourceType.TPU_V4: "tpu-v4-podslice",
    xm.ResourceType.TPU_V5E: "tpu-v5-lite-podslice",
    xm.ResourceType.TPU_V5P: "tpu-v5p-slice",
    xm.ResourceType.TPU_V6E: "tpu-v6e-slice",
    xm.ResourceType.TPU_V7X: "tpu7x-standard-4t",
}


def _validate_positive_id(value: int, field_name: str) -> int:
    """Validates a positive int64 experiment or work-unit ID."""
    if isinstance(value, bool) or not isinstance(value, int) or not (1 <= value <= _MAX_INT64):
        raise ValueError(f"Invalid {field_name}: must be an integer between 1 and {_MAX_INT64}.")
    return value


def _parse_experiment_id(experiment_name: str) -> int:
    """Parses a positive int64 XID from a canonical `experiments/{XID}` name."""
    match = _EXPERIMENT_NAME_RE.fullmatch(experiment_name)
    if match is None:
        raise ValueError("Invalid experiment resource name: expected 'experiments/<positive-int>'.")
    return _validate_positive_id(int(match.group(1)), "experiment_id")


def _validate_page_size(page_size: Any) -> int:
    """Validates `page_size` is a non-negative 32-bit integer (and not a `bool`)."""
    if isinstance(page_size, bool) or not isinstance(page_size, int):
        raise TypeError(f"Invalid page_size type: {type(page_size).__name__}")
    if page_size < 0 or page_size > _MAX_INT32:
        raise ValueError(f"Invalid page_size: must be between 0 and {_MAX_INT32}.")
    return page_size


def _validate_optional_utf8_str(value: Any, field_name: str) -> str:
    """Validates an optional UTF-8 string argument, mapping `None` to `""`."""
    if value is None:
        return ""
    if not isinstance(value, str):
        raise TypeError(f"{field_name} must be a str or None, got {type(value).__name__}.")
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        raise ValueError(f"{field_name} must be valid UTF-8.") from None
    return value


def _parse_work_unit_id(work_unit_name: str) -> int:
    """Parses a positive int64 WID from `experiments/{XID}/workUnits/{WID}`."""
    match = _WORK_UNIT_NAME_RE.fullmatch(work_unit_name)
    if match is None:
        raise ValueError(
            "Invalid work unit resource name: expected "
            "'experiments/<positive-int>/workUnits/<positive-int>'."
        )
    _validate_positive_id(int(match.group(1)), "experiment_id")
    return _validate_positive_id(int(match.group(2)), "work_unit_id")


def _tpu_type_to_gke_accelerator(
    resource_type: xm.ResourceType,
    topology: xm.Topology,
) -> str:
    """Converts an XM TPU resource type and topology to a GKE accelerator type.

    Args:
        resource_type: The XManager TPU resource type.
        topology: The XManager TPU topology.

    Returns:
        The GKE accelerator type.

    Raises:
        ValueError: If the TPU type is not supported for GKE.
    """
    accelerator = _TPU_TYPE_TO_GKE_ACCELERATOR.get(resource_type)
    if accelerator is not None:
        return accelerator
    if resource_type == xm.ResourceType.TPU_V3:
        if topology.chip_count <= 8:
            return "tpu-v3-device"
        return "tpu-v3-slice"
    raise ValueError(f"Unsupported TPU type for GKE: {resource_type!r}")


def _get_kueue_queue_name() -> str:
    """Returns the validated Kueue queue name from `XMANAGER_CPU_QUEUE_NAME` or default."""
    raw = os.environ.get("XMANAGER_CPU_QUEUE_NAME")
    if raw is None:
        return _DEFAULT_QUEUE_NAME
    stripped = raw.strip()
    if not stripped:
        return _DEFAULT_QUEUE_NAME
    if not _QUEUE_NAME_RE.fullmatch(stripped):
        raise ValueError(
            "Invalid XMANAGER_CPU_QUEUE_NAME: must be a lowercase ASCII DNS label/subdomain "
            "without whitespace or control characters."
        )
    return stripped


def _default_scheduling_constraints() -> work_unit_pb2.SchedulingConstraints:
    return work_unit_pb2.SchedulingConstraints(queue_name=_get_kueue_queue_name())


@attr.s(auto_attribs=True)
class WorkUnitSettings(xm.WorkUnitRole):
    """Various settings and attributes for a work unit.

    Attributes:
        work_unit_type: The type of work unit (standard or auxiliary).
        scheduling_constraints: The scheduling constraints of the work unit (e.g.
            Kueue queue name).
        priority: The priority of the work unit, if different from the experiment
            priority.
        tags: The tags of the work unit.
        notes: The notes of the work unit.
        urls: The URLs that should be displayed for the work unit in the UI.
    """

    scheduling_constraints: work_unit_pb2.SchedulingConstraints = attr.Factory(
        _default_scheduling_constraints
    )
    work_unit_type: work_unit_pb2.WorkUnit.WorkUnitType = (
        work_unit_pb2.WorkUnit.WorkUnitType.STANDARD
    )
    priority: priority_pb2.Priority | None = None
    tags: Sequence[str] | None = None
    notes: str | None = None
    urls: Sequence[url_pb2.Url] | None = None


Artifact = artifact.Artifact


class StudyResultStatus(enum.StrEnum):
    """Status of a hyperparameter optimization study's persisted result."""

    PENDING = "PENDING"
    BEST_TRIAL_FOUND = "BEST_TRIAL_FOUND"
    NO_ELIGIBLE_TRIAL = "NO_ELIGIBLE_TRIAL"
    NOT_RECORDED = "NOT_RECORDED"


@dataclasses.dataclass(frozen=True)
class BestTrial:
    """Winning trial of a finalized hyperparameter optimization study.

    Attributes:
        work_unit_id: Positive integer work unit ID (WID) of the winning trial.
        trial_id: Optimization engine trial ID persisted on the winning trial.
        objective_value: Measured final objective value of the winning trial.
        step: Step at which `objective_value` was recorded.
        parameters: Read-only mapping of trial hyperparameter values, typed
            according to the study's `StudyConfig.parameters`.
    """

    work_unit_id: int
    trial_id: str
    objective_value: float
    step: int
    parameters: Mapping[str, Any]


@dataclasses.dataclass(frozen=True)
class StudyResult:
    """Persisted final result of a hyperparameter optimization study.

    Attributes:
        status: Current or final outcome of the study result.
        best_trial: Winning trial details when `status` is
            `StudyResultStatus.BEST_TRIAL_FOUND`; otherwise `None`.
    """

    status: StudyResultStatus
    best_trial: BestTrial | None = None


def _is_finite_integral(value: Any) -> bool:
    """Returns whether `value` is a non-bool finite number with an integer value."""
    return (
        not isinstance(value, bool)
        and isinstance(value, (int, float))
        and math.isfinite(value)
        and float(value).is_integer()
    )


def _is_integral_discrete_spec(spec: study_pb2.ParameterSpec) -> bool:
    """Returns whether every feasible value of a discrete parameter is integral."""
    values = spec.discrete_value_spec.values
    return bool(values) and all(_is_finite_integral(v) for v in values)


def _coerce_study_parameter(value: Any, spec: study_pb2.ParameterSpec | None) -> Any:
    """Restores the Python scalar type of a `Struct`-decoded study parameter."""
    if spec is None or isinstance(value, bool):
        return value
    kind = spec.WhichOneof("parameter_value_spec")
    if kind == "integer_value_spec":
        return int(value) if _is_finite_integral(value) else value
    if kind == "discrete_value_spec":
        if _is_integral_discrete_spec(spec) and _is_finite_integral(value):
            return int(value)
        return float(value) if isinstance(value, (int, float)) else value
    if kind == "double_value_spec":
        return float(value) if isinstance(value, (int, float)) else value
    return value


def _extract_study_parameters(
    work_unit_proto: work_unit_pb2.WorkUnit,
    study_config: study_pb2.StudyConfig,
) -> Mapping[str, Any]:
    """Extracts typed, immutable trial parameters from a winning WorkUnit."""
    if not work_unit_proto.HasField("parameters"):
        return MappingProxyType({})
    raw_params = json_format.MessageToDict(work_unit_proto.parameters)
    specs_by_id = {spec.parameter_id: spec for spec in study_config.parameters}
    typed_params = {
        key: _coerce_study_parameter(val, specs_by_id.get(key)) for key, val in raw_params.items()
    }
    return MappingProxyType(typed_params)


def _parse_best_trial_work_unit_id(
    work_unit_name: str,
    expected_experiment_id: int,
) -> int:
    """Validates and parses the work unit ID of a study's winning trial."""
    match = _WORK_UNIT_NAME_RE.fullmatch(work_unit_name)
    if match is None:
        raise ValueError(
            "Invalid best_trial.work_unit resource name: expected "
            "'experiments/<positive-int>/workUnits/<positive-int>'."
        )
    wu_experiment_id = _validate_positive_id(int(match.group(1)), "experiment_id")
    if wu_experiment_id != expected_experiment_id:
        raise ValueError(
            f"best_trial.work_unit {work_unit_name!r} does not belong to "
            f"experiments/{expected_experiment_id}."
        )
    return _validate_positive_id(int(match.group(2)), "work_unit_id")


@dataclasses.dataclass(frozen=True)
class _PendingExperimentRequest:
    """Deferred metadata for creating an experiment on demand."""

    experiment_title: str | None = None
    acls: xid_messages_pb2.XidAcls | None = None
    priority: priority_pb2.Priority | None = None
    urls: list[url_pb2.Url] | None = None
    tags: list[str] | None = None
    notes: str | None = None


async def _noop_coro() -> None:
    """Resolved coroutine returned by `experiment.add(Study)`."""
    return


def _has_study_type(
    experiment_proto: experiment_pb2.Experiment | None,
) -> bool:
    """Returns whether `experiment_proto` has `experiment_type == STUDY`."""
    return (
        experiment_proto is not None
        and experiment_proto.experiment_type == experiment_pb2.Experiment.STUDY
    )


class XManagerCloudExperiment(xm.Experiment):
    """An experiment running on the XManager on Cloud backend."""

    _async_packager = async_packager.AsyncPackager(packaging_router.package)

    def __init__(
        self,
        experiment_state_stub: experiment_state_api.ExperimentStateGRpcApi,
        experiment_proto: experiment_pb2.Experiment | None = None,
        id_predictor: xm_id_predictor.Predictor | None = None,
        *,
        _pending_request: _PendingExperimentRequest | None = None,
    ) -> None:
        """Initializes an experiment handle from a server proto or pending request.

        Args:
            experiment_state_stub: Experiment State Server gRPC client.
            experiment_proto: Already-materialized Experiment protobuf message.
            id_predictor: Optional local work-unit ID predictor.
            _pending_request: Deferred CreateExperiment metadata when lazy.

        Raises:
            ValueError: If neither or both of `experiment_proto` and
                `_pending_request` are provided.
        """
        super().__init__()
        if (experiment_proto is None) == (_pending_request is None):
            raise ValueError("Exactly one of experiment_proto or _pending_request must be set.")
        self._experiment_state_stub = experiment_state_stub
        self._experiment_proto = experiment_proto
        self._pending_request = _pending_request
        self._id_predictor = id_predictor
        self._creation_lock = threading.RLock()
        self._is_study = _has_study_type(experiment_proto)

    def _get_experiment_proto(self) -> experiment_pb2.Experiment:
        """Returns the server-backed experiment proto, creating it if pending."""
        return self._ensure_experiment_created()

    def _build_work_unit_from_proto(
        self,
        work_unit_proto: work_unit_pb2.WorkUnit,
    ) -> XManagerCloudWorkUnit:
        """Constructs an `XManagerCloudWorkUnit` bound to this experiment."""
        return XManagerCloudWorkUnit(
            experiment=self,
            create_task=self._create_task,
            experiment_state_stub=self._experiment_state_stub,
            work_unit_id_predictor=self._id_predictor,
            settings=_get_settings_from_work_unit_proto(work_unit_proto),
            identity=None,
            args=None,
            work_unit_proto=work_unit_proto,
        )

    def _ensure_experiment_created(
        self,
        *,
        study_config: xm_cloud_study.Study | None = None,
        for_work_unit: bool = False,
    ) -> experiment_pb2.Experiment:
        """Materializes the experiment on the server if it has not been created."""
        with self._creation_lock:
            if self._is_study and (study_config is not None or for_work_unit):
                raise RuntimeError(
                    "A study experiment creates its trial work units on the server;"
                    " additional experiment.add() calls are not supported."
                )
            if self._experiment_proto is not None:
                if study_config is not None:
                    raise RuntimeError(
                        "Cannot add a study after the experiment has already been created"
                        " on the server."
                    )
                return self._experiment_proto
            assert self._pending_request is not None
            request = _generate_create_experiment_request(
                experiment_title=self._pending_request.experiment_title,
                acls=self._pending_request.acls,
                priority=self._pending_request.priority,
                urls=self._pending_request.urls,
                tags=self._pending_request.tags,
                notes=self._pending_request.notes,
                study_config=study_config,
            )
            experiment_proto = self._experiment_state_stub.create_experiment(
                request=request,
                timeout=_DEFAULT_RPC_TIMEOUT_SECONDS,
            )
            self._experiment_proto = experiment_proto
            self._pending_request = None
            self._is_study = study_config is not None
            if study_config is not None:
                _log_status_warning(experiment_proto)

        try:
            self._push_repo_state()
        except Exception:
            _logger.warning(
                "Failed to push repo state for experiment %d.",
                self.id,
                exc_info=True,
            )
        return experiment_proto

    @property
    def id(self) -> int:
        """The unique ID of the experiment (a.k.a. XID)."""
        return _parse_experiment_id(self._get_experiment_proto().name)

    @property
    def resource_name(self) -> str:
        """The resource name of the experiment (i.e. experiments/{XID})."""
        return cast(str, self._get_experiment_proto().name)

    @property
    def title(self) -> str:
        """The title of the experiment."""
        return cast(str, self._get_experiment_proto().title)

    @property
    def author(self) -> str:
        """The username/IAM principal identifier of the person who created the experiment."""
        return cast(str, self._get_experiment_proto().creator)

    @property
    def creation_time(self) -> datetime.datetime:
        """The time when the experiment was created."""
        return cast(datetime.datetime, self._get_experiment_proto().create_time.ToDatetime())

    @property
    def priority(self) -> priority_pb2.Priority:
        """The priority of the experiment."""
        return self._get_experiment_proto().priority

    @property
    def status(self) -> status_pb2.ExperimentStatus:
        """The current status of the experiment."""
        return self._get_experiment_proto().status

    @property
    def study_result(self) -> StudyResult | None:
        """The persisted result of a STUDY experiment, re-read from ESS.

        Re-reads the experiment from the Experiment State Server on every access
        and, when a winning trial is recorded, fetches the winning work unit to
        populate its immutable hyperparameters.

        Returns:
            `None` for non-`STUDY` (`STANDARD`) experiments. For `STUDY`
            experiments, a `StudyResult` whose `status` is one of:
            - `StudyResultStatus.PENDING`: active, launching, or awaiting study
              finalization.
            - `StudyResultStatus.BEST_TRIAL_FOUND`: finalized with `best_trial`
              populated.
            - `StudyResultStatus.NO_ELIGIBLE_TRIAL`: finalized with no eligible
              completed trial.
            - `StudyResultStatus.NOT_RECORDED`: finalized without a persisted
              result (e.g., finished before result persistence existed or a
              failed study).

        Raises:
            ValueError: If the server returns a malformed `StudyResult`.
        """
        experiment_proto = self._experiment_state_stub.get_experiment(
            experiment_state_service_pb2.GetExperimentRequest(name=self.resource_name),
            timeout=_DEFAULT_RPC_TIMEOUT_SECONDS,
        )
        self._experiment_proto = experiment_proto
        if not _has_study_type(experiment_proto):
            return None
        status = experiment_proto.status
        if (
            status.active_state == status_pb2.ExperimentStatus.ACTIVE
            or status.launch_state == status_pb2.ExperimentStatus.LAUNCHING
            or status.study_finalization_pending
        ):
            return StudyResult(status=StudyResultStatus.PENDING)
        if not experiment_proto.HasField("study_result"):
            return StudyResult(status=StudyResultStatus.NOT_RECORDED)
        return self._resolve_study_result(experiment_proto)

    def _resolve_study_result(
        self,
        experiment_proto: experiment_pb2.Experiment,
    ) -> StudyResult:
        """Converts a persisted `Experiment.study_result` proto into `StudyResult`."""
        result_proto = experiment_proto.study_result
        outcome = result_proto.outcome
        if outcome == study_pb2.StudyResult.NO_ELIGIBLE_TRIAL:
            return StudyResult(status=StudyResultStatus.NO_ELIGIBLE_TRIAL)
        if outcome == study_pb2.StudyResult.OUTCOME_UNSPECIFIED:
            return StudyResult(status=StudyResultStatus.NOT_RECORDED)
        if outcome != study_pb2.StudyResult.BEST_TRIAL_FOUND:
            raise ValueError(f"Unsupported StudyResult outcome: {outcome}.")
        if not result_proto.HasField("best_trial"):
            raise ValueError("StudyResult with BEST_TRIAL_FOUND is missing best_trial.")
        best = result_proto.best_trial
        exp_id = _parse_experiment_id(experiment_proto.name)
        work_unit_id = _parse_best_trial_work_unit_id(best.work_unit, exp_id)
        work_unit_proto = self._experiment_state_stub.get_work_unit(
            experiment_state_service_pb2.GetWorkUnitRequest(name=best.work_unit),
            timeout=_DEFAULT_RPC_TIMEOUT_SECONDS,
        )
        return StudyResult(
            status=StudyResultStatus.BEST_TRIAL_FOUND,
            best_trial=BestTrial(
                work_unit_id=work_unit_id,
                trial_id=str(best.trial_id),
                objective_value=float(best.objective_value),
                step=int(best.step),
                parameters=_extract_study_parameters(
                    work_unit_proto, experiment_proto.study_config
                ),
            ),
        )

    @property
    def work_units(self) -> Mapping[int, xm.ExperimentUnit]:
        """The first page of work units created via self.add().

        To fetch all work units, use `list_all_work_units()`.
        """
        work_units, _ = self._list_work_units(
            filter_query=None,
            strongly_consistent=False,
            page_token=None,
        )
        return {work_unit.work_unit_id: work_unit for work_unit in work_units}

    def list_all_work_units(self) -> Mapping[int, xm.ExperimentUnit]:
        """Fetches all work units for the experiment by paginating through results.

        Warning: This can be slow for experiments with a very large number of
        work units.

        Returns:
            A mapping from work unit ID to WorkUnit.

        Raises:
            RuntimeError: If the server repeats a pagination token or exceeds
                the maximum page limit.
        """
        all_work_units: list[xm.WorkUnit] = []
        next_page_token: str | None = None
        seen_tokens: set[str] = set()
        for _ in range(_MAX_LIST_PAGES):
            work_units, next_page_token = self._list_work_units(
                filter_query=None,
                strongly_consistent=False,
                page_token=next_page_token,
            )
            all_work_units.extend(work_units)
            if not next_page_token:
                return {work_unit.work_unit_id: work_unit for work_unit in all_work_units}
            if next_page_token in seen_tokens:
                raise RuntimeError("ListWorkUnits returned a repeated next_page_token.")
            seen_tokens.add(next_page_token)
        raise RuntimeError(f"ListWorkUnits exceeded maximum page limit ({_MAX_LIST_PAGES}).")

    def get_work_unit_count(self) -> int:
        """Returns the total number of work units across all pages of the experiment.

        Returns:
            Total count of work units belonging to this experiment.

        Raises:
            RuntimeError: If pagination returns a repeated token or exceeds the
                maximum page limit.
        """
        return len(self.list_all_work_units())

    @overload
    def add(
        self,
        job: xm_cloud_study.Study,
    ) -> asyncio.Future[None]: ...

    @overload
    def add(
        self,
        job: xm.JobType,
        args: Mapping[str, Any] | None = None,
        *,
        settings: WorkUnitSettings | None = None,
        identity: str = "",
    ) -> asyncio.Future[XManagerCloudWorkUnit]: ...

    def add(
        self,
        job: xm.JobType | xm_cloud_study.Study,
        args: Mapping[str, Any] | None = None,
        *,
        settings: WorkUnitSettings | None = None,
        identity: str = "",
    ) -> asyncio.Future[XManagerCloudWorkUnit] | asyncio.Future[None]:
        """Adds a job or a hyperparameter optimization study to the experiment.

        When `job` is an `xm_cloud.Study` (from `xm_cloud.study(...)`), this
        materializes the experiment as a `STUDY` synchronously on the server and
        returns a resolved future of `None`.

        When `job` is an `xm.Job` or `xm.JobGroup`, a new work unit is launched
        asynchronously on the experiment's event loop.

        Args:
            job: A Job, JobGroup, or `xm_cloud.Study` to add.
            args: Keyword arguments to be passed to the job. See `xm.Experiment.add`.
                Not supported when adding a `Study`.
            settings: The settings of the work unit (e.g. scheduling constraints,
                priority, tags, notes and URLs). Defaults to `WorkUnitSettings()`. Not
                supported when adding a `Study`.
            identity: Optional unique work unit identifier within the experiment. Not
                supported when adding a `Study`.

        Returns:
            An asyncio future, bound to the experiment's event loop, that resolves to
            the work unit once launched (or `None` when adding a `Study`).

        Raises:
            RuntimeError: If called outside the experiment context, if a study is
                added after the experiment was already created, or if `add()` is called
                again on a study experiment.
            ValueError: If unsupported work-unit or study arguments are supplied.
            TypeError: If `job` is not a supported job or `Study` type.
        """
        if self._is_study:
            raise RuntimeError(
                "A study experiment creates its trial work units on the server;"
                " additional experiment.add() calls are not supported."
            )
        if isinstance(job, xm_cloud_study.Study):
            return self._add_study(job, args=args, settings=settings, identity=identity)
        self._check_event_loop_running()
        self._validate_work_unit_add_args(job, settings)
        self._ensure_experiment_created(for_work_unit=True)
        future = super().add(
            job,
            args=args,
            role=settings if settings is not None else WorkUnitSettings(),
            identity=identity,
        )
        # `_create_experiment_unit` always creates an `XManagerCloudWorkUnit`.
        return cast(asyncio.Future[XManagerCloudWorkUnit], future)

    def _validate_work_unit_add_args(
        self,
        job: Any,
        settings: WorkUnitSettings | None,
    ) -> None:
        """Validates work-unit arguments before materializing on the server."""
        if isinstance(job, xm.AuxiliaryUnitJob):
            raise ValueError("AuxiliaryUnitJob is not supported by XManagerCloudExperiment.")
        if settings is not None and not isinstance(settings, WorkUnitSettings):
            raise ValueError(
                'Only WorkUnitSettings values for "settings" are supported, got'
                f" {type(settings).__name__}."
            )
        if not isinstance(
            job, (xm.Job, xm.JobGroup, xm.JobConfig)
        ) and not xm_job_blocks.is_job_generator(job):
            raise TypeError(
                f"Unsupported job type {type(job).__qualname__!r}; pass an xm.Job,"
                " xm.JobGroup, job generator, or xm_cloud.study(...) when adding a"
                " study definition."
            )

    def _add_study(
        self,
        study_config: xm_cloud_study.Study,
        *,
        args: Mapping[str, Any] | None,
        settings: WorkUnitSettings | None,
        identity: str,
    ) -> asyncio.Future[None]:
        """Validates study add arguments, creates the STUDY experiment, and returns."""
        if self._is_study:
            raise RuntimeError(
                "A study experiment creates its trial work units on the server;"
                " additional experiment.add() calls are not supported."
            )
        if args is not None or settings is not None or identity:
            raise ValueError(
                "experiment.add() does not accept args, settings, or identity when adding a Study."
            )
        self._check_event_loop_running()
        self._ensure_experiment_created(study_config=study_config)
        return asyncio.wrap_future(self._create_task(_noop_coro()), loop=self._event_loop)

    def _check_event_loop_running(self) -> None:
        """Raises RuntimeError if the experiment context has not been entered."""
        loop = getattr(self, "_event_loop", None)
        if loop is None or not loop.is_running():
            raise RuntimeError(
                "Event loop is not running. Have you entered Experiment context"
                " manager (e.g. with xm_cloud.create_experiment() as experiment:)?"
            )

    @overload
    def add_and_wait(
        self,
        job: xm_cloud_study.Study,
        *,
        timeout: float | None = None,
    ) -> None: ...

    @overload
    def add_and_wait(
        self,
        job: xm.JobType,
        args: Mapping[str, Any] | None = None,
        *,
        settings: WorkUnitSettings | None = None,
        identity: str = "",
        timeout: float | None = None,
    ) -> XManagerCloudWorkUnit: ...

    def add_and_wait(
        self,
        job: xm.JobType | xm_cloud_study.Study,
        args: Mapping[str, Any] | None = None,
        *,
        settings: WorkUnitSettings | None = None,
        identity: str = "",
        timeout: float | None = None,
    ) -> XManagerCloudWorkUnit | None:
        """Adds a job or study to the experiment and blocks until it is launched.

        Args:
            job: A Job, JobGroup, or `xm_cloud.Study` to add.
            args: Keyword arguments to be passed to the job. See `add()`.
            settings: The settings of the work unit. See `add()`.
            identity: Optional unique work unit identifier. See `add()`.
            timeout: Maximum number of seconds to wait for the launch. Waits
                indefinitely if None.

        Returns:
            The launched work unit, or `None` when adding a `Study`.

        Raises:
            RuntimeError: If called outside of the experiment context, or from the
                thread running the experiment's event loop.
            TimeoutError: If the work unit is not launched within `timeout` seconds.
            ValueError: If unsupported work-unit or study arguments are supplied.
            TypeError: If `job` is not a supported job or `Study` type.
        """
        self._check_can_block_on_event_loop()
        if isinstance(job, xm_cloud_study.Study):
            launch_future: asyncio.Future[Any] = self._add_study(
                job, args=args, settings=settings, identity=identity
            )
        else:
            launch_future = self.add(job, args, settings=settings, identity=identity)

        async def _await_launch() -> XManagerCloudWorkUnit | None:
            return cast(XManagerCloudWorkUnit | None, await launch_future)

        # Do not cancel on timeout: cancelling would propagate through
        # `asyncio.wrap_future` and cancel the launch itself.
        return asyncio.run_coroutine_threadsafe(_await_launch(), self._event_loop).result(
            timeout=timeout
        )

    def _check_can_block_on_event_loop(self) -> None:
        """Raises if the current thread cannot block on the experiment event loop."""
        loop = getattr(self, "_event_loop", None)
        if loop is None or not loop.is_running():
            raise RuntimeError("`add_and_wait()` must be called inside a `with experiment:` block.")
        try:
            running_loop = asyncio.get_running_loop()
        except RuntimeError:  # No event loop running in the current thread.
            return
        if running_loop is loop:
            raise RuntimeError(
                "`add_and_wait()` cannot be called from a coroutine running on the"
                " experiment event loop, as it would block the loop. Use"
                " `await experiment.add(...)` in async code instead."
            )

    def _list_work_units(
        self,
        *,
        filter_query: str | None = None,
        strongly_consistent: bool = False,
        page_size: int = 100,
        page_token: str | None = None,
    ) -> tuple[Sequence[xm.WorkUnit], str | None]:
        """Lists work units for the experiment."""
        validated_filter = _validate_optional_utf8_str(filter_query, "filter_query")
        validated_token = _validate_optional_utf8_str(page_token, "page_token")
        validated_page_size = _validate_page_size(page_size)
        request = experiment_state_service_pb2.ListWorkUnitsRequest(
            parent=self.resource_name,
            filter=validated_filter,
            page_token=validated_token,
            page_size=validated_page_size,
        )
        if strongly_consistent:
            response = self._experiment_state_stub.list_work_units(
                request, timeout=_DEFAULT_RPC_TIMEOUT_SECONDS
            )
        else:
            response = self._experiment_state_stub.search_work_units(
                request, timeout=_DEFAULT_RPC_TIMEOUT_SECONDS
            )

        work_units = [
            self._build_work_unit_from_proto(work_unit_proto)
            for work_unit_proto in response.work_units
        ]
        return work_units, response.next_page_token

    def _update_experiment(
        self,
        *,
        title: str | None = None,
        priority: priority_pb2.Priority | None = None,
        urls: Sequence[url_pb2.Url] | None = None,
        tags: Sequence[str] | None = None,
        notes: str | None = None,
        acls: xid_messages_pb2.XidAcls | None = None,
    ) -> None:
        """Updates the experiment in the Experiment State Server database."""
        kwargs: dict[str, Any] = {
            name: value
            for name, value in (
                ("title", title),
                ("priority", priority),
                ("urls", urls),
                ("tags", tags),
                ("notes", notes),
                ("acls", acls),
            )
            if value is not None
        }
        paths = list(kwargs.keys())
        updated_proto = self._experiment_state_stub.update_experiment(
            experiment_state_service_pb2.UpdateExperimentRequest(
                experiment=experiment_pb2.Experiment(
                    name=f"experiments/{self.id}",
                    **kwargs,
                ),
                update_mask=field_mask_pb2.FieldMask(paths=paths),
            ),
            timeout=_DEFAULT_RPC_TIMEOUT_SECONDS,
        )
        self._experiment_proto = updated_proto

    def set_title(self, title: str) -> None:
        """Sets the title of the experiment.

        Args:
            title: New experiment title.
        """
        self._update_experiment(title=title)

    def set_priority(self, priority: priority_pb2.Priority) -> None:
        """Sets the priority of the experiment.

        Args:
            priority: New experiment priority.
        """
        self._update_experiment(priority=priority)

    def set_notes(self, notes: str) -> None:
        """Sets the notes of the experiment.

        Args:
            notes: New experiment notes text.
        """
        self._update_experiment(notes=notes)

    def set_acls(self, acls: xid_messages_pb2.XidAcls) -> None:
        """Sets the ACLs of the experiment.

        Args:
            acls: New access control list protobuf message.
        """
        self._update_experiment(acls=acls)

    # Methods for updating the tags of the experiment.

    def set_tags(self, tags: Sequence[str]) -> None:
        """Sets the tags of the experiment, overwriting any existing tags.

        Args:
            tags: The tags to set for the experiment.
        """
        self._update_experiment(tags=tags)

    def add_tags(self, tags: Sequence[str]) -> None:
        """Adds tags to the experiment, appending to existing tags.

        Args:
            tags: The tags to add to the list of existing tags for the experiment.
        """
        existing_tags: Iterable[str] = self._get_experiment_proto().tags
        self._update_experiment(tags=list(itertools.chain(existing_tags, tags)))

    def remove_tags(self, tags_to_remove: Sequence[str]) -> None:
        """Removes specified tags from the experiment, if present.

        Args:
            tags_to_remove: Tag strings to remove from the experiment.
        """
        existing_tags = self._get_experiment_proto().tags
        self._update_experiment(
            tags=[tag for tag in existing_tags if tag not in tags_to_remove],
        )

    # Methods for updating the URLs of the experiment.

    def set_urls(self, urls: Sequence[url_pb2.Url]) -> None:
        """Sets the URLs to be displayed for the experiment, overwriting existing URLs.

        Args:
            urls: The URLs to set for the experiment.
        """
        self._update_experiment(urls=urls)

    def add_urls(self, urls: Sequence[url_pb2.Url]) -> None:
        """Adds URLs to the experiment, appending to existing URLs.

        Args:
            urls: The URLs to add to the list of URLs for the experiment.
        """
        existing_urls = self._get_experiment_proto().urls
        self._update_experiment(urls=list(itertools.chain(existing_urls, urls)))

    def remove_urls(self, urls_to_remove: Sequence[url_pb2.Url]) -> None:
        """Removes URLs from the experiment, if present.

        Args:
            urls_to_remove: URL messages to remove from the experiment.
        """
        existing_urls = self._get_experiment_proto().urls
        self._update_experiment(
            urls=[url for url in existing_urls if url not in urls_to_remove],
        )

    # Methods related to artifacts.

    def create_artifact(self, **kwargs: Any) -> Artifact:
        """Creates an artifact for the experiment.

        Args:
            **kwargs: Keyword arguments defining the artifact.

        Returns:
            The created Artifact wrapper.
        """
        kwargs.setdefault("timeout", _DEFAULT_RPC_TIMEOUT_SECONDS)
        return _create_artifact(
            stub=self._experiment_state_stub,
            parent_resource_name=self.resource_name,
            **kwargs,
        )

    def list_artifacts(
        self,
        *,
        filter_query: str | None = None,
        strongly_consistent: bool = False,
        page_size: int = 100,
        page_token: str | None = None,
        timeout: float | None = _DEFAULT_RPC_TIMEOUT_SECONDS,
    ) -> tuple[Sequence[artifact_pb2.Artifact], str | None]:
        """Lists artifacts for the experiment.

        Args:
            filter_query: The filter query to use for the list operation.
            strongly_consistent: Whether to use strongly consistent reads.
            page_size: The page size to use for the list operation.
            page_token: The page token to use for the list operation.
            timeout: Optional gRPC deadline in seconds.

        Returns:
            A tuple (artifacts, next_page_token).
        """
        return _list_artifacts(
            stub=self._experiment_state_stub,
            parent_resource_name=self.resource_name,
            filter_query=filter_query,
            strongly_consistent=strongly_consistent,
            page_size=page_size,
            page_token=page_token,
            timeout=timeout,
        )

    # Methods related to dashboards.

    def create_dashboard(
        self,
        title: str,
        charts: Sequence[dashboard.Chart | Any] | None = None,
        *,
        work_unit_id: int | None = None,
        **kwargs: Any,
    ) -> dashboard.Dashboard:
        """Creates a standalone dashboard referencing this experiment.

        If charts is not specified, a default chart referencing this experiment
        and work unit (defaulting to `wid=1`) with a default plot is created.

        Args:
            title: Display title of the dashboard.
            charts: Optional sequence of charts. Each chart references an experiment.
            work_unit_id: Optional work unit ID for the default chart when `charts`
                is omitted (defaults to `1`).
            **kwargs: Additional dashboard properties.

        Returns:
            The created Dashboard wrapper instance.

        Raises:
            ValueError: If `work_unit_id` is provided and is not a positive int64.
        """
        if not charts:
            default_wid = (
                _validate_positive_id(work_unit_id, "work_unit_id")
                if work_unit_id is not None
                else 1
            )
            default_plot = dashboard.create_plot(title=f"Experiment {self.id} Main Metric")
            default_chart = dashboard.create_chart(
                title=f"Experiment {self.id} Chart",
                experiment_id=self.id,
                plots=[default_plot],
                wid=default_wid,
            )
            charts = [default_chart]
        return dashboard.create_dashboard(
            title=title,
            charts=charts,
            **kwargs,
        )

    def list_dashboards(
        self,
        *,
        filter_query: str | None = None,
    ) -> Sequence[dashboard.Dashboard]:
        """Lists standalone dashboards from the Dashboard Service.

        Args:
            filter_query: Optional AIP-132 filter query over Dashboard fields.

        Returns:
            A sequence of matching `Dashboard` wrapper instances.
        """
        return dashboard.list_dashboards(filter_query=filter_query)

    # Other utility methods.

    def _create_experiment_unit(
        self,
        args: Mapping[str, Any] | None,
        role: xm.core.ExperimentUnitRole,
        identity: str,
    ) -> Awaitable[xm.ExperimentUnit]:
        """Creates a new WorkUnit instance for the experiment."""
        if not isinstance(role, WorkUnitSettings):
            raise ValueError(
                f'Only WorkUnitSettings values for "role" are supported, got {type(role).__name__}.'
            )
        settings = role
        work_unit = XManagerCloudWorkUnit(
            experiment=self,
            create_task=self._create_task,
            work_unit_id_predictor=self._id_predictor,
            experiment_state_stub=self._experiment_state_stub,
            identity=identity,
            args=args,
            settings=settings,
        )

        async def _get_work_unit() -> xm.ExperimentUnit:
            return work_unit

        # Need to return an Awaitable here to match the signature of the base class,
        # but we are not actually doing work unit creation asynchronously.
        return _get_work_unit()

    def _get_experiment_unit(
        self,
        experiment_id: int,
        identity: str,
        role: xm.core.ExperimentUnitRole,
        args: Mapping[str, Any] | None = None,
    ) -> Awaitable[xm.ExperimentUnit]:
        del experiment_id, identity, role, args
        raise NotImplementedError

    def _should_reload_experiment_unit(self, role: xm.core.ExperimentUnitRole) -> bool:
        del role
        return False

    def _push_repo_state(self) -> None:
        """Pushes a snapshot of experiment code to the current git repo, if any."""
        result = snapshot_code.push_repo_state(self.id)
        user_command = snapshot_code.find_user_command()
        if result.commit_url is not None:
            command_str = " ".join(user_command).strip()
            extra_kwargs: dict[str, Any] = {}
            if command_str:
                extra_kwargs["additional_info"] = artifact_pb2.Artifact.AdditionalInfo(
                    title="User launch command",
                    code_block=command_str,
                )
            self.create_artifact(
                url=url_pb2.Url(
                    url=result.commit_url,
                    display_name="Source code snapshot",
                    icon="code",
                ),
                data_type=artifact_pb2.Artifact.DataType.CODE_SOURCE,
                lifecycle_phase=artifact_pb2.Artifact.LifecyclePhase.INPUT,
                **extra_kwargs,
            )
        launch_script_snapshot = snapshot_code.snapshot_launch_script(result)
        if launch_script_snapshot.launch_script_content:
            self.create_artifact(
                url=url_pb2.Url(
                    url=launch_script_snapshot.launch_script_url,
                    display_name="Launch script",
                    icon="code",
                ),
                data_type=artifact_pb2.Artifact.DataType.CODE_SOURCE,
                lifecycle_phase=artifact_pb2.Artifact.LifecyclePhase.INPUT,
                additional_info=artifact_pb2.Artifact.AdditionalInfo(
                    title=launch_script_snapshot.launch_script_path,
                    code_block=launch_script_snapshot.launch_script_content,
                ),
            )

    def list_status_messages(
        self,
        *,
        filter_query: str | None = None,
        strongly_consistent: bool = False,
        page_size: int = 100,
        page_token: str | None = None,
    ) -> tuple[Sequence[status_message_pb2.StatusMessage], str | None]:
        """Lists status messages for the experiment.

        Args:
            filter_query: The filter query to use for the list operation.
            strongly_consistent: Whether to use strongly consistent reads.
            page_size: The page size to use for the list operation.
            page_token: The page token to use for the list operation.

        Returns:
            A tuple (messages, next_page_token).
        """
        return _list_status_messages(
            stub=self._experiment_state_stub,
            parent_resource_name=self.resource_name,
            filter_query=filter_query,
            strongly_consistent=strongly_consistent,
            page_size=page_size,
            page_token=page_token,
        )

    def _print_experiment_link(self) -> None:
        safe_title = terminal_text.escape_nonprintable(self.title)
        terminal_text.write(sys.stdout, f"\nLaunched experiment {self.id} {safe_title!r}.\n")
        try:
            ui_url = artifact.get_xmanager_ui_url()
        except ValueError:
            _logger.warning("Skipping XManager UI link: invalid XMANAGER_UI_URL.")
            return
        if ui_url:
            safe_resource = terminal_text.escape_nonprintable(self.resource_name)
            terminal_text.write(sys.stdout, f"\nXManager UI: {ui_url}/{safe_resource}\n")

    def _update_experiment_launch_state(
        self,
        successful_launch: bool,
    ) -> None:
        if successful_launch:
            launch_state = status_pb2.ExperimentStatus.LaunchState.COMPLETED
        else:
            launch_state = status_pb2.ExperimentStatus.LaunchState.FAILED
        self._experiment_state_stub.update_experiment_launch_state(
            experiment_state_service_pb2.UpdateExperimentLaunchStateRequest(
                name=self.resource_name,
                launch_state=launch_state,
            ),
            timeout=_DEFAULT_RPC_TIMEOUT_SECONDS,
        )

    def _validate_added_roles(self) -> None:
        """Suppresses the empty work-unit warning on study or unmaterialized runs."""
        if self._is_study or self._experiment_proto is None:
            return
        super()._validate_added_roles()

    def _finalize_experiment_launch(self, exc_type: Any) -> None:
        """Materializes or updates launch state when exiting an experiment block."""
        created_on_exit = False
        try:
            with self._creation_lock:
                needs_create = self._experiment_proto is None
            if needs_create:
                if exc_type is not None:
                    return
                self._ensure_experiment_created()
                created_on_exit = True
            if created_on_exit:
                self._validate_added_roles()
            self._print_experiment_link()
            if self._is_study:
                if exc_type is not None:
                    self._update_experiment_launch_state(False)
                return
            self._update_experiment_launch_state(exc_type is None)
        except Exception:
            if exc_type is None:
                raise
            _logger.error(
                "Failed to finalize experiment launch after an active exception.",
                exc_info=True,
            )

    def _stop_event_loop_thread(self) -> None:
        """Stops the background event loop thread if `_wait_for_tasks` aborted."""
        thread = getattr(self, "_event_loop_thread", None)
        if thread is not None and thread.is_alive():
            self._event_loop.call_soon_threadsafe(self._event_loop.stop)
            thread.join()

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        launch_exc_type = exc_type
        try:
            super().__exit__(exc_type, exc_value, traceback)
        except BaseException as exc:
            if launch_exc_type is None:
                launch_exc_type = type(exc)
            raise
        finally:
            try:
                self._finalize_experiment_launch(launch_exc_type)
            finally:
                self._stop_event_loop_thread()

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        launch_exc_type = exc_type
        try:
            await super().__aexit__(exc_type, exc_value, traceback)
        except BaseException as exc:
            if launch_exc_type is None:
                launch_exc_type = type(exc)
            raise
        finally:
            await asyncio.to_thread(self._finalize_experiment_launch, launch_exc_type)


def _generate_create_experiment_request(
    experiment_title: str | None,
    # TODO: Remove/update default value (e.g. to just the author).
    acls: xid_messages_pb2.XidAcls | None = None,
    priority: priority_pb2.Priority | None = None,
    urls: list[url_pb2.Url] | None = None,
    tags: list[str] | None = None,
    notes: str | None = None,
    *,
    study_config: xm_cloud_study.Study | None = None,
) -> experiment_state_service_pb2.CreateExperimentRequest:
    """Generates a CreateExperimentRequest for the Experiment State Server."""
    study_fields: dict[str, Any] = {}
    if study_config is not None:
        study_fields = {
            "experiment_type": experiment_pb2.Experiment.STUDY,
            "study_config": study_config.to_proto(),
        }
    return experiment_state_service_pb2.CreateExperimentRequest(
        experiment=experiment_pb2.Experiment(
            title=experiment_title,
            acls=acls,
            priority=priority,
            urls=urls,
            tags=tags,
            notes=notes,
            **study_fields,
        )
    )


def _log_status_warning(experiment_proto: experiment_pb2.Experiment) -> None:
    """Logs the WARNING status message of an experiment, e.g. a clamped budget."""
    message = experiment_proto.status.structured_status_message
    if message.severity != structured_message_pb2.StructuredMessage.WARNING:
        return
    safe_name = terminal_text.escape_nonprintable(str(experiment_proto.name)).replace("\n", "\\n")
    safe_text = terminal_text.escape_nonprintable(str(message.user_facing_text)).replace(
        "\n", "\\n"
    )
    _logger.warning(
        "Experiment %s was created with a warning: %s",
        safe_name,
        safe_text,
    )


@functools.lru_cache(maxsize=1)
def _print_welcome_message() -> None:
    """Prints welcome message once per session."""
    print(termcolor.colored(_WELCOME_MESSAGE, color="green", attrs=["bold"]))


def create_experiment(
    experiment_title: str | None = None,
    acls: xid_messages_pb2.XidAcls | None = None,
    priority: priority_pb2.Priority | None = None,
    urls: list[url_pb2.Url] | None = None,
    tags: list[str] | None = None,
    notes: str | None = None,
) -> XManagerCloudExperiment:
    """Creates a new XManager on Cloud experiment.

    The server-side `CreateExperiment` RPC is deferred until the experiment is
    first materialized (e.g. when the first work unit or study is added via
    `experiment.add(...)`, when a server-assigned property such as `experiment.id`
    is read, or when an empty `with` block exits cleanly).

    Args:
        experiment_title: The title of the experiment.
        acls: The access control lists of the experiment.
        priority: The priority of the experiment.
        urls: The URLs to display for the experiment in the UI.
        tags: The tags of the experiment.
        notes: The notes of the experiment.

    Returns:
        The experiment handle.
    """
    _print_welcome_message()
    stub = experiment_state_api.get_experiment_state_api()
    return XManagerCloudExperiment(
        stub,
        id_predictor=xm_id_predictor.Predictor(1),
        _pending_request=_PendingExperimentRequest(
            experiment_title=experiment_title,
            acls=acls,
            priority=priority,
            urls=list(urls) if urls is not None else None,
            tags=list(tags) if tags is not None else None,
            notes=notes,
        ),
    )


def _parse_work_unit_name_from_operation(
    operation: operations_pb2.Operation,
) -> str:
    """Parses the canonical work unit name from an LRO operation name."""
    match = _WORK_UNIT_OP_NAME_RE.fullmatch(operation.name)
    if match is None:
        raise ValueError(
            "Invalid work unit operation name: expected "
            "'experiments/<id>/workUnits/<id>/operations/<op_id>'."
        )
    _validate_positive_id(int(match.group(2)), "experiment_id")
    _validate_positive_id(int(match.group(3)), "work_unit_id")
    return match.group(1)


def _validate_positive_quantity(value: Any, name: str, max_value: int) -> int:
    """Validates a finite positive numeric resource quantity within bounds."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"Invalid {name} quantity: must be a finite positive number.")
    if isinstance(value, float) and not math.isfinite(value):
        raise ValueError(f"Invalid {name} quantity: must be between 1 and {max_value}.")
    if value < 1 or value > max_value:
        raise ValueError(f"Invalid {name} quantity: must be between 1 and {max_value}.")
    return int(value)


def _convert_requirements_to_resource_set(
    executor: xm_cloud_executor.KubernetesJobExecutor,
) -> resources_pb2.ResourceSet:
    """Validates and converts KubernetesJobExecutor requirements to ResourceSet."""
    requirements = executor.requirements.task_requirements
    error_message = (
        f"Exactly one of (CPU and Memory), GPU, or TPU must be specified, got {requirements}"
    )
    if not requirements or len(requirements) > 2:
        raise ValueError(error_message)
    if len(requirements) == 2:
        if xm.ResourceType.CPU in requirements and xm.ResourceType.MEMORY in requirements:
            cpu_raw = requirements[xm.ResourceType.CPU]
            if isinstance(cpu_raw, bool) or not isinstance(cpu_raw, (int, float)):
                raise ValueError("Invalid CPU quantity: must be a finite positive number.")
            if (isinstance(cpu_raw, float) and not math.isfinite(cpu_raw)) or cpu_raw <= 0:
                raise ValueError("Invalid CPU quantity: must be positive and finite.")
            cpu_millicores = _validate_positive_quantity(
                cpu_raw * 1000, "CPU millicores", _MAX_INT32
            )
            memory_bytes = _validate_positive_quantity(
                requirements[xm.ResourceType.MEMORY], "memory_bytes", _MAX_INT64
            )
            return resources_pb2.ResourceSet(
                cpu_resources=resources_pb2.CpuResources(
                    cpu_millicores=cpu_millicores,
                    memory_bytes=memory_bytes,
                ),
            )
        raise ValueError(error_message)
    ((resource_type, count),) = requirements.items()
    if resource_type in xm.resources.GpuType:
        return resources_pb2.ResourceSet(
            gpu_resources=resources_pb2.GpuResources(
                type=str(resource_type),
                count=_validate_positive_quantity(count, "GPU count", _MAX_INT32),
            ),
        )
    if resource_type in xm.resources.TpuType:
        topology = executor.requirements.topology
        if topology is None:
            raise ValueError(f"TPU resource {resource_type!r} requires a topology")
        return resources_pb2.ResourceSet(
            tpu_resources=resources_pb2.TpuResources(
                type=_tpu_type_to_gke_accelerator(resource_type, topology),
                topology=topology.name,
            ),
        )
    raise ValueError(error_message)


def _extract_extra_proto_fields(
    source: Any,
    descriptor: Any,
    excluded_fields: frozenset[str],
) -> dict[str, Any]:
    """Copies non-None attributes matching proto fields outside `excluded_fields`."""
    kwargs: dict[str, Any] = {}
    for field in descriptor.fields:
        if field.name in excluded_fields:
            continue
        val = getattr(source, field.name, None)
        if val is not None:
            kwargs[field.name] = val
    return kwargs


_EXPLICIT_EXECUTABLE_FIELDS = frozenset({"name", "resources", "docker_image", "args", "env_vars"})
_EXPLICIT_JOB_FIELDS = frozenset(
    {
        "name",
        "spec",
        "dependency_order",
        "replicas",
        "annotations",
        "retry_limit",
        "active_deadline_seconds",
    }
)


def _convert_xm_job_to_ess_job(
    job: xm.Job,
    args: Any,
) -> work_unit_pb2.KubernetesJob:
    """Converts an XM Job to an ESS KubernetesJob."""
    if not isinstance(job.executor, xm_cloud_executor.KubernetesJobExecutor):
        raise ValueError(
            f"Only KubernetesJobExecutor is supported, got {type(job.executor).__name__}"
        )
    executor = job.executor
    resources = _convert_requirements_to_resource_set(executor)

    if not isinstance(job.executable, executables.GoogleContainerRegistryImage):
        raise ValueError(
            "Only GoogleContainerRegistryImage executables are supported, got"
            f" {type(job.executable).__name__}. This should not be the case,"
            " please check that you are using XMC packaging."
        )

    dependency_order = None
    if executor.dependency:
        dependency_order = work_unit_pb2.KubernetesJob.DependencyOrder(
            job_name=executor.dependency.job_name,
            job_dependency_state=work_unit_pb2.KubernetesJob.DependencyOrder.JobDependencyState.Value(
                executor.dependency.state.value
            ),
        )

    executable_proto_kwargs = _extract_extra_proto_fields(
        job.executable, work_unit_pb2.ExecutableSpec.DESCRIPTOR, _EXPLICIT_EXECUTABLE_FIELDS
    )
    resolved_args = (
        list(args)
        if isinstance(args, list) and all(isinstance(item, str) for item in args)
        else list(xm.SequentialArgs.from_collection(args).to_list(xm_utils.ARGV_ESCAPER))
    )
    extra_args_list = list(executable_proto_kwargs.pop("args_list", ()))
    merged_env_vars = {
        **{str(k): str(v) for k, v in (job.executable.env_vars or {}).items()},
        **{str(k): str(v) for k, v in job.env_vars.items()},
    }
    spec = work_unit_pb2.ExecutableSpec(
        resources=resources,
        docker_image=job.executable.image_path,
        args_list=[*extra_args_list, *resolved_args],
        env_vars=merged_env_vars,
        **executable_proto_kwargs,
    )

    job_proto_kwargs = _extract_extra_proto_fields(
        executor, work_unit_pb2.KubernetesJob.DESCRIPTOR, _EXPLICIT_JOB_FIELDS
    )
    return work_unit_pb2.KubernetesJob(
        name=job.name,
        spec=spec,
        annotations=executor.annotations,
        replicas=executor.requirements.replicas,
        retry_limit=executor.replica_retry_limit,
        active_deadline_seconds=executor.active_deadline_seconds,
        dependency_order=dependency_order,
        **job_proto_kwargs,
    )


def _collect_args_for_job(job: xm.Job, args_view: Mapping[str, Any]) -> list[str]:
    """Collects ordered CLI arguments for `job` from its executable, job, and group args."""
    exec_args = (
        job.executable.args
        if isinstance(job.executable, executables.GoogleContainerRegistryImage)
        else None
    )
    merged = xm.merge_args(exec_args, job.args)
    raw_override = args_view.get(job.name)
    if raw_override is not None:
        if (
            isinstance(raw_override, Mapping)
            and set(raw_override.keys()) <= {"args", "env_vars"}
            and ("args" in raw_override or "env_vars" in raw_override)
        ):
            override_args = raw_override.get("args")
        else:
            override_args = raw_override
        if override_args is not None:
            merged = xm.merge_args(merged, override_args)
    return list(merged.to_list(xm_utils.ARGV_ESCAPER))


def _convert_job_group_to_ess_job_set(
    job_group: xm.JobGroup,
    args_view: Mapping[str, Any],
) -> list[work_unit_pb2.KubernetesJob]:
    """Converts a JobGroup to a list of ESS KubernetesJobs."""
    return [
        _convert_xm_job_to_ess_job(job, _collect_args_for_job(job, args_view))
        for job in xm_job_operators.flatten_jobs(job_group)
    ]


def _build_job_set_executable(
    job_group: xm.JobGroup,
    args_view: Mapping[str, Any],
    scheduling_constraints: work_unit_pb2.SchedulingConstraints,
) -> work_unit_pb2.Executable:
    """Builds an ESS `Executable` from an `xm.JobGroup` and scheduling constraints."""
    return work_unit_pb2.Executable(
        scheduling_constraints=scheduling_constraints,
        jobset=work_unit_pb2.JobSetExecutable(
            jobs=_convert_job_group_to_ess_job_set(job_group, args_view)
        ),
    )


def _validate_trial_template_settings(
    settings: WorkUnitSettings | None,
) -> WorkUnitSettings:
    """Validates `WorkUnitSettings` for a study `TrialTemplate` without translation loss."""
    if settings is not None and not isinstance(settings, WorkUnitSettings):
        raise ValueError(
            'Only WorkUnitSettings values for "settings" are supported, got'
            f" {type(settings).__name__}."
        )
    resolved = settings if settings is not None else WorkUnitSettings()
    if resolved.work_unit_type != work_unit_pb2.WorkUnit.WorkUnitType.STANDARD:
        raise ValueError("Study trial templates only support STANDARD work_unit_type.")
    if resolved.tags or resolved.notes or resolved.urls:
        raise ValueError(
            "Study trial templates only support scheduling_constraints and priority in"
            " WorkUnitSettings; tags, notes, and urls are not supported."
        )
    return resolved


def _normalize_dns_job_name(raw_name: str) -> str:
    """Normalizes a generated job name into an RFC 1123 DNS label (max 63 chars)."""
    candidate = _NON_DNS_LABEL_RE.sub("-", raw_name.lower()).strip("-")
    candidate = candidate[:_DNS_LABEL_MAX_LEN].rstrip("-")
    if not candidate:
        raise ValueError(
            f"Cannot derive a valid RFC 1123 DNS label job name from {raw_name!r};"
            " set xm.Job(..., name=...) explicitly."
        )
    return candidate


def _populate_trial_job_names(job_type: Any, prefix: tuple[str, ...] = ()) -> None:
    """Populates empty `xm.Job.name` fields with RFC 1123 DNS-label names."""
    if isinstance(job_type, xm.Job):
        if not job_type.name:
            raw = "-".join(prefix) if prefix else getattr(job_type.executable, "name", "")
            job_type.name = _normalize_dns_job_name(str(raw))
        return
    if isinstance(job_type, xm.JobGroup):
        for key, child in job_type.jobs.items():
            _populate_trial_job_names(child, (*prefix, key))


def _normalize_trial_job_group(job: Any) -> xm.JobGroup:
    """Validates and normalizes an `xm.Job` or `xm.JobGroup` without mutating inputs."""
    if isinstance(job, xm.AuxiliaryUnitJob):
        raise ValueError("AuxiliaryUnitJob is not supported by XManagerCloudExperiment.")
    if not isinstance(job, (xm.Job, xm.JobGroup)):
        raise TypeError(
            f"Unsupported trial template job type {type(job).__qualname__!r};"
            " pass an xm.Job or xm.JobGroup."
        )
    copied = xm_job_operators.shallow_copy_job_type(job)
    _populate_trial_job_names(copied)
    if isinstance(copied, xm.Job):
        return xm.JobGroup(**{copied.name: copied})
    return copied


def build_trial_template(
    job: xm.Job | xm.JobGroup,
    *,
    settings: WorkUnitSettings | None = None,
) -> study_pb2.TrialTemplate:
    """Builds a `cloud.xmanager.v1.TrialTemplate` from an `xm.Job` or `xm.JobGroup`.

    Args:
        job: Single `xm.Job` or multi-job `xm.JobGroup` defining each trial.
        settings: Optional `WorkUnitSettings` supplying `scheduling_constraints`
            and optional trial `priority`.

    Returns:
        The populated `study_pb2.TrialTemplate` protobuf message.

    Raises:
        TypeError: If `job` (or any leaf in a `JobGroup`) is not an `xm.Job`
            or `xm.JobGroup`.
        ValueError: If `job` is an `AuxiliaryUnitJob`, uses an unsupported
            executor/executable, or `settings` has an invalid type or sets
            unsupported work-unit metadata (`work_unit_type`, `tags`, `notes`,
            `urls`).
    """
    resolved_settings = _validate_trial_template_settings(settings)
    job_group = _normalize_trial_job_group(job)
    template_kwargs: dict[str, Any] = {
        "executable": _build_job_set_executable(
            job_group,
            {},
            resolved_settings.scheduling_constraints,
        ),
    }
    if resolved_settings.priority is not None:
        template_kwargs["priority"] = resolved_settings.priority
    return study_pb2.TrialTemplate(**template_kwargs)


class XManagerCloudWorkUnit(xm.WorkUnit):
    """A work unit running on the XManager on Cloud backend.

    Note: `add_tags`, `remove_tags`, `add_urls` and `remove_urls` are client-side
    read-modify-write operations based on the last known state of the work unit,
    so they may race with concurrent edits from other clients.
    """

    def __init__(
        self,
        experiment: XManagerCloudExperiment,
        create_task: Callable[[Awaitable[Any]], futures.Future[Any]],
        experiment_state_stub: experiment_state_api.ExperimentStateGRpcApi,
        settings: WorkUnitSettings,
        work_unit_id_predictor: xm_id_predictor.Predictor | None = None,
        identity: str | None = None,
        args: Mapping[str, Any] | None = None,
        work_unit_proto: work_unit_pb2.WorkUnit | None = None,
    ) -> None:
        """Initializes a work unit handle for an XManager on Cloud experiment.

        Args:
            experiment: Owning experiment instance.
            create_task: Experiment background-loop task scheduler.
            experiment_state_stub: Experiment State Server gRPC client.
            settings: Work unit scheduling and metadata settings.
            work_unit_id_predictor: Optional local ID predictor for pre-launch IDs.
            identity: Optional unique work unit identity string.
            args: Optional job arguments mapping.
            work_unit_proto: Optional existing WorkUnit protobuf message.
        """
        super().__init__(
            experiment=experiment,
            create_task=create_task,
            args=args,
            role=settings,
        )
        self._experiment = experiment
        self._experiment_state_stub = experiment_state_stub
        self._work_unit_id_predictor = work_unit_id_predictor
        self._identity = identity
        self._args = args
        self._settings = settings
        self._work_unit_proto = work_unit_proto

        if work_unit_proto and work_unit_proto.name:
            self._resource_name: str | None = work_unit_proto.name
            self._work_unit_id: int | None = _parse_work_unit_id(work_unit_proto.name)
        elif self._work_unit_id_predictor is not None:
            self._work_unit_id = self._work_unit_id_predictor.reserve_id()
            self._resource_name = (
                f"experiments/{self._experiment.id}/workUnits/{self._work_unit_id}"
            )
        # If we do not have a work unit ID predictor, an ID will be generated when
        # the work unit is created in the backend.
        else:
            self._work_unit_id = None
            self._resource_name = None

    @property
    def work_unit_id(self) -> int:
        """The unique ID of the work unit.

        Raises:
            RuntimeError: If the work unit ID is not yet known.
        """
        if self._work_unit_id is not None:
            return self._work_unit_id
        raise RuntimeError(
            "The work unit ID is not known. This might be because the work unit "
            "was not loaded correctly from the backend proto."
        )

    @property
    def experiment_unit_name(self) -> str:
        """The resource name of the work unit (i.e. experiments/{XID}/workUnits/{WID}).

        Raises:
            RuntimeError: If the work unit has not been created in the XM backend yet.
        """
        if self._resource_name is None:
            raise RuntimeError(
                "The work unit has not been created in the XM backend yet, so the"
                " resource name is not yet known."
            )
        return self._resource_name

    @property
    def work_unit_proto(self) -> work_unit_pb2.WorkUnit | None:
        """The proto of the work unit."""
        return self._work_unit_proto

    def _update_work_unit(
        self,
        *,
        priority: priority_pb2.Priority | None = None,
        urls: Sequence[url_pb2.Url] | None = None,
        tags: Sequence[str] | None = None,
        notes: str | None = None,
    ) -> None:
        """Updates the work unit."""
        kwargs: dict[str, Any] = {
            name: value
            for name, value in (
                ("priority", priority),
                ("urls", urls),
                ("tags", tags),
                ("notes", notes),
            )
            if value is not None
        }
        paths = list(kwargs.keys())
        updated_proto = self._experiment_state_stub.update_work_unit(
            experiment_state_service_pb2.UpdateWorkUnitRequest(
                work_unit=work_unit_pb2.WorkUnit(
                    name=self.experiment_unit_name,
                    **kwargs,
                ),
                update_mask=field_mask_pb2.FieldMask(paths=paths),
            ),
            timeout=_DEFAULT_RPC_TIMEOUT_SECONDS,
        )
        self._work_unit_proto = updated_proto

    def set_priority(
        self,
        priority: priority_pb2.Priority,
    ) -> None:
        """Sets the priority of the work unit.

        Args:
            priority: New work unit priority.
        """
        self._update_work_unit(priority=priority)

    def set_notes(self, notes: str) -> None:
        """Sets the notes of the work unit.

        Args:
            notes: New work unit notes text.
        """
        self._update_work_unit(notes=notes)

    def _current_tags(self) -> list[str]:
        """Returns the latest known tags of the work unit.

        Prefers the proto returned by the backend on the last update, falling back
        to the settings the work unit was created with.
        """
        if self._work_unit_proto is not None:
            return list(self._work_unit_proto.tags)
        return list(self._settings.tags or [])

    def _current_urls(self) -> list[url_pb2.Url]:
        """Returns the latest known URLs of the work unit.

        Prefers the proto returned by the backend on the last update, falling back
        to the settings the work unit was created with.
        """
        if self._work_unit_proto is not None:
            return list(self._work_unit_proto.urls)
        return list(self._settings.urls or [])

    # Methods for updating tags.

    def set_tags(self, tags: Sequence[str]) -> None:
        """Sets the tags of the work unit, overwriting any existing tags.

        Args:
            tags: The tags to set for the work unit.
        """
        self._update_work_unit(tags=tags)

    def add_tags(self, tags: Sequence[str]) -> None:
        """Adds tags to the work unit, appending to existing tags.

        Args:
            tags: The tags to add to the list of tags for the work unit.
        """
        existing_tags = self._current_tags()
        self._update_work_unit(tags=list(itertools.chain(existing_tags, tags)))

    def remove_tags(self, tags_to_remove: Sequence[str]) -> None:
        """Removes specified tags from the work unit, if present.

        Args:
            tags_to_remove: Tag strings to remove from the work unit.
        """
        existing_tags = self._current_tags()
        self._update_work_unit(
            tags=[tag for tag in existing_tags if tag not in tags_to_remove],
        )

    # Methods for updating URLs.

    def set_urls(self, urls: Sequence[url_pb2.Url]) -> None:
        """Sets the URLs to be displayed for the work unit, overwriting existing URLs.

        Args:
            urls: The URLs to set for the work unit.
        """
        self._update_work_unit(urls=urls)

    def add_urls(self, urls: Sequence[url_pb2.Url]) -> None:
        """Adds URLs to the work unit, appending to existing URLs.

        Args:
            urls: The URLs to add to the list of URLs for the work unit.
        """
        existing_urls = self._current_urls()
        self._update_work_unit(urls=list(itertools.chain(existing_urls, urls)))

    def remove_urls(self, urls_to_remove: Sequence[url_pb2.Url]) -> None:
        """Removes URLs from the work unit, if present.

        Args:
            urls_to_remove: URL messages to remove from the work unit.
        """
        existing_urls = self._current_urls()
        self._update_work_unit(
            urls=[url for url in existing_urls if url not in urls_to_remove],
        )

    # Methods related to artifacts.

    def create_artifact(self, **kwargs: Any) -> Artifact:
        """Creates an artifact for the work unit.

        Args:
            **kwargs: Keyword arguments defining the artifact. Similar to
                Experiment.create_artifact.

        Returns:
            The created Artifact wrapper.
        """
        kwargs.setdefault("timeout", _DEFAULT_RPC_TIMEOUT_SECONDS)
        return _create_artifact(
            stub=self._experiment_state_stub,
            parent_resource_name=self.experiment_unit_name,
            **kwargs,
        )

    def list_artifacts(
        self,
        *,
        filter_query: str | None = None,
        strongly_consistent: bool = False,
        page_size: int = 100,
        page_token: str | None = None,
        timeout: float | None = _DEFAULT_RPC_TIMEOUT_SECONDS,
    ) -> tuple[Sequence[artifact_pb2.Artifact], str | None]:
        """Lists artifacts for the work unit.

        Args:
            filter_query: The filter query to use for the list operation.
            strongly_consistent: Whether to use strongly consistent reads.
            page_size: The page size to use for the list operation.
            page_token: The page token to use for the list operation.
            timeout: Optional gRPC deadline in seconds.

        Returns:
            A tuple (artifacts, next_page_token).
        """
        return _list_artifacts(
            stub=self._experiment_state_stub,
            parent_resource_name=self.experiment_unit_name,
            filter_query=filter_query,
            strongly_consistent=strongly_consistent,
            page_size=page_size,
            page_token=page_token,
            timeout=timeout,
        )

    # Other utility methods.

    async def _launch_job_group(
        self,
        job_group: xm.JobGroup,
        args_view: Mapping[str, Any],
        identity: str,
    ) -> None:
        """Launches a job group for the work unit."""
        del identity
        # Create a work unit in the XManager backend.
        # TODO: call WaitOperation once implemented and get the full
        # work unit or handle errors.
        request = experiment_state_service_pb2.CreateWorkUnitRequest(
            parent=self._experiment.resource_name,
            work_unit_id=self._work_unit_id,
            work_unit=work_unit_pb2.WorkUnit(
                executable=_build_job_set_executable(
                    job_group,
                    args_view,
                    self._settings.scheduling_constraints,
                ),
                priority=self._settings.priority
                if self._settings.priority is not None
                else self._experiment.priority,
                work_unit_type=self._settings.work_unit_type,
                tags=self._settings.tags,
                notes=self._settings.notes,
                urls=self._settings.urls,
            ),
        )
        self._work_unit_operation = await asyncio.to_thread(
            self._experiment_state_stub.create_work_unit,
            request,
            timeout=_DEFAULT_RPC_TIMEOUT_SECONDS,
        )
        self._resource_name = _parse_work_unit_name_from_operation(self._work_unit_operation)
        self._work_unit_id = _parse_work_unit_id(self._resource_name)

    def list_status_messages(
        self,
        *,
        filter_query: str | None = None,
        strongly_consistent: bool = False,
        page_size: int = 100,
        page_token: str | None = None,
    ) -> tuple[Sequence[status_message_pb2.StatusMessage], str | None]:
        """Lists status messages for the work unit.

        Args:
            filter_query: The filter query to use for the list operation.
            strongly_consistent: Whether to use strongly consistent reads.
            page_size: The page size to use for the list operation.
            page_token: The page token to use for the list operation.

        Returns:
            A tuple (messages, next_page_token).
        """
        return _list_status_messages(
            stub=self._experiment_state_stub,
            parent_resource_name=self.experiment_unit_name,
            filter_query=filter_query,
            strongly_consistent=strongly_consistent,
            page_size=page_size,
            page_token=page_token,
        )


def _get_settings_from_work_unit_proto(
    work_unit_proto: work_unit_pb2.WorkUnit,
) -> WorkUnitSettings:
    """Returns the settings for the work unit."""
    return WorkUnitSettings(
        work_unit_type=work_unit_proto.work_unit_type,
        scheduling_constraints=work_unit_proto.executable.scheduling_constraints,
        priority=work_unit_proto.priority,
        tags=work_unit_proto.tags,
        notes=work_unit_proto.notes,
        urls=work_unit_proto.urls,
    )


def _convert_ess_proto_to_xm_cloud_experiment(
    stub: experiment_state_api.ExperimentStateGRpcApi,
    experiment_proto: experiment_pb2.Experiment,
) -> XManagerCloudExperiment:
    """Returns the experiment for the given proto."""
    return XManagerCloudExperiment(
        experiment_state_stub=stub,
        experiment_proto=experiment_proto,
    )


def _convert_ess_proto_to_xm_cloud_work_unit(
    stub: experiment_state_api.ExperimentStateGRpcApi,
    experiment_proto: experiment_pb2.Experiment,
    work_unit_proto: work_unit_pb2.WorkUnit,
) -> XManagerCloudWorkUnit:
    """Returns the work unit for the given protos."""
    experiment = _convert_ess_proto_to_xm_cloud_experiment(stub, experiment_proto)
    return experiment._build_work_unit_from_proto(work_unit_proto)  # noqa: SLF001


def get_experiment(
    experiment_id: int,
) -> XManagerCloudExperiment:
    """Returns the experiment with the given ID.

    Args:
        experiment_id: Positive integer experiment ID (XID).

    Returns:
        The matching `XManagerCloudExperiment`.

    Raises:
        ValueError: If `experiment_id` is not a positive int64.
    """
    validated_id = _validate_positive_id(experiment_id, "experiment_id")
    stub = experiment_state_api.get_experiment_state_api()
    return _convert_ess_proto_to_xm_cloud_experiment(
        stub,
        stub.get_experiment(
            experiment_state_service_pb2.GetExperimentRequest(name=f"experiments/{validated_id}"),
            timeout=_DEFAULT_RPC_TIMEOUT_SECONDS,
        ),
    )


def get_work_unit(experiment_id: int, work_unit_id: int) -> XManagerCloudWorkUnit:
    """Returns the work unit with the given ID.

    Args:
        experiment_id: Positive integer experiment ID (XID).
        work_unit_id: Positive integer work unit ID (WID).

    Returns:
        The matching `XManagerCloudWorkUnit`.

    Raises:
        ValueError: If `experiment_id` or `work_unit_id` is not a positive int64.
    """
    validated_xid = _validate_positive_id(experiment_id, "experiment_id")
    validated_wid = _validate_positive_id(work_unit_id, "work_unit_id")
    stub = experiment_state_api.get_experiment_state_api()
    experiment_proto = stub.get_experiment(
        experiment_state_service_pb2.GetExperimentRequest(name=f"experiments/{validated_xid}"),
        timeout=_DEFAULT_RPC_TIMEOUT_SECONDS,
    )
    work_unit_proto = stub.get_work_unit(
        experiment_state_service_pb2.GetWorkUnitRequest(
            name=f"experiments/{validated_xid}/workUnits/{validated_wid}"
        ),
        timeout=_DEFAULT_RPC_TIMEOUT_SECONDS,
    )
    return _convert_ess_proto_to_xm_cloud_work_unit(stub, experiment_proto, work_unit_proto)


def get_current_experiment() -> XManagerCloudExperiment:
    """Returns the current experiment.

    Usually it is the one which the current binary belongs to. But if called
    within `with Experiment` block (e.g. in a launch script) or from a
    JobGenerator, returns the experiment which is being launched.

    Returns:
        The current experiment, if it is an xm_cloud.XManagerCloudExperiment.

    Raises:
        RuntimeError: If no current experiment found or it is not an
            xm_cloud.XManagerCloudExperiment.
    """
    current_experiment = xm.core._current_experiment.get(None)  # noqa: SLF001
    if current_experiment:
        if not isinstance(current_experiment, XManagerCloudExperiment):
            raise RuntimeError("Current experiment is not an XManagerCloudExperiment.")
        # Retrieve the up to date experiment proto from the backend.
        return get_experiment(current_experiment.id)
    raise RuntimeError("No current experiment found.")


def get_current_work_unit() -> XManagerCloudWorkUnit:
    """Returns the current work unit, if it is an xm_cloud.XManagerCloudWorkUnit.

    Returns:
        The current `XManagerCloudWorkUnit`.

    Raises:
        RuntimeError: If no current work unit is active or it is not an
            `XManagerCloudWorkUnit`.
    """
    current_work_unit = xm.core._current_experiment_unit.get(None)  # noqa: SLF001
    if current_work_unit:
        if not isinstance(current_work_unit, XManagerCloudWorkUnit):
            raise RuntimeError("Current work unit is not an XManagerCloudWorkUnit.")
        # Retrieve the up to date work unit proto from the backend.
        return get_work_unit(current_work_unit.experiment.id, current_work_unit.work_unit_id)
    raise RuntimeError("No current work unit found.")


def list_experiments(
    stub: experiment_state_api.ExperimentStateGRpcApi,
    *,
    filter_query: str | None = None,
    strongly_consistent: bool = False,
    page_size: int = 100,
    page_token: str | None = None,
) -> tuple[Sequence[XManagerCloudExperiment], str | None]:
    """Lists experiments.

    Args:
        stub: The experiment state stub.
        filter_query: The filter query to use for the list operation.
        strongly_consistent: Whether to use strongly consistent reads.
        page_size: The page size to use for the list operation.
        page_token: The page token to use for the list operation.

    Returns:
        A tuple (experiments, next_page_token).
    """
    validated_filter = _validate_optional_utf8_str(filter_query, "filter_query")
    validated_token = _validate_optional_utf8_str(page_token, "page_token")
    validated_page_size = _validate_page_size(page_size)
    request = experiment_state_service_pb2.ListExperimentsRequest(
        filter=validated_filter,
        page_token=validated_token,
        page_size=validated_page_size,
    )
    if strongly_consistent:
        response = stub.list_experiments(request, timeout=_DEFAULT_RPC_TIMEOUT_SECONDS)
    else:
        response = stub.search_experiments(request, timeout=_DEFAULT_RPC_TIMEOUT_SECONDS)

    experiments = [
        _convert_ess_proto_to_xm_cloud_experiment(stub, experiment)
        for experiment in response.experiments
    ]
    return experiments, response.next_page_token


def _list_status_messages(
    stub: experiment_state_api.ExperimentStateGRpcApi,
    parent_resource_name: str,
    *,
    filter_query: str | None = None,
    strongly_consistent: bool = False,
    page_size: int = 100,
    page_token: str | None = None,
) -> tuple[Sequence[status_message_pb2.StatusMessage], str | None]:
    """Lists status messages for the given parent resource.

    Args:
        stub: The experiment state stub.
        parent_resource_name: The resource name of the parent (either an Experiment
            or a WorkUnit). Format is "experiments/{XID}" or
            "experiments/{XID}/workUnits/{WID}".
        filter_query: The filter query to use for the list operation.
        strongly_consistent: Whether to use strongly consistent reads.
        page_size: The page size to use for the list operation.
        page_token: The page token to use for the list operation.

    Returns:
        A tuple (messages, next_page_token).
    """
    validated_filter = _validate_optional_utf8_str(filter_query, "filter_query")
    validated_token = _validate_optional_utf8_str(page_token, "page_token")
    validated_page_size = _validate_page_size(page_size)
    request = experiment_state_service_pb2.ListStatusMessagesRequest(
        parent=parent_resource_name,
        filter=validated_filter,
        page_token=validated_token,
        page_size=validated_page_size,
    )
    if strongly_consistent:
        response = stub.list_status_messages(request, timeout=_DEFAULT_RPC_TIMEOUT_SECONDS)
    else:
        response = stub.search_status_messages(request, timeout=_DEFAULT_RPC_TIMEOUT_SECONDS)
    return list(response.status_messages), response.next_page_token


_create_artifact = artifact.create_artifact
_list_artifacts = artifact.list_artifacts
delete_artifact = artifact.delete_artifact
update_artifact = artifact.update_artifact

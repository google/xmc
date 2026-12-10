# Copyright 2026 Google LLC
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Test fakes of the OSS Vizier (PyVizier) study definition classes.

The fakes mirror the attribute names, types, and enum member names of
``vizier.pyvizier`` that ``_study`` reads, so the adapter can be tested without
installing ``google-vizier``. Named ``*_test.py`` so ``build_staging`` excludes
it from the published wheel.
"""

from __future__ import annotations

import dataclasses
import enum
from typing import Any


class ParameterType(enum.Enum):
    DOUBLE = "DOUBLE"
    INTEGER = "INTEGER"
    CATEGORICAL = "CATEGORICAL"
    DISCRETE = "DISCRETE"
    CUSTOM = "CUSTOM"


class ScaleType(enum.Enum):
    LINEAR = "LINEAR"
    LOG = "LOG"
    REVERSE_LOG = "REVERSE_LOG"
    UNIFORM_DISCRETE = "UNIFORM_DISCRETE"


class ExternalType(enum.Enum):
    INTERNAL = "INTERNAL"
    BOOLEAN = "BOOLEAN"
    INTEGER = "INTEGER"
    FLOAT = "FLOAT"


class ObjectiveMetricGoal(enum.IntEnum):
    MAXIMIZE = 1
    MINIMIZE = 2


class MetricType(enum.Enum):
    OBJECTIVE = "OBJECTIVE"
    SAFETY = "SAFETY"


class ObservationNoise(enum.Enum):
    OBSERVATION_NOISE_UNSPECIFIED = 0
    LOW = 1
    HIGH = 2


class InternalAlgorithm(enum.IntEnum):
    DEFAULT = 0
    GRID_SEARCH = 2
    RANDOM_SEARCH = 3
    QUASI_RANDOM_SEARCH = 28


class InternalObservationNoise(enum.IntEnum):
    UNSET = 0
    AUTOMATIC = 1
    LOW = 2
    HIGH = 3


class MeasurementSelectionType(enum.IntEnum):
    UNSET_MEASUREMENT = 0
    LAST_MEASUREMENT = 1
    BEST_MEASUREMENT = 2
    AVERAGE_MEASUREMENT = 3


@dataclasses.dataclass
class ParameterConfig:
    name: Any
    type: ParameterType
    bounds: tuple[Any, Any] | None = None
    feasible_values: Any = dataclasses.field(default_factory=list)
    scale_type: ScaleType | None = None
    child_parameter_configs: list[ParameterConfig] = dataclasses.field(default_factory=list)
    external_type: ExternalType = ExternalType.INTERNAL
    default_value: float | int | str | None = None
    fidelity_config: Any = None


@dataclasses.dataclass
class MetricInformation:
    name: str
    goal: ObjectiveMetricGoal
    safety_threshold: float | None = None

    @property
    def type(self) -> MetricType:
        return MetricType.SAFETY if self.safety_threshold is not None else MetricType.OBJECTIVE


@dataclasses.dataclass
class SearchSpace:
    parameters: list[ParameterConfig] = dataclasses.field(default_factory=list)


@dataclasses.dataclass
class ProblemStatement:
    search_space: SearchSpace = dataclasses.field(default_factory=SearchSpace)
    metric_information: list[Any] = dataclasses.field(default_factory=list)


ProblemStatement.__module__ = "vizier._src.pyvizier.shared.base_study_config"


@dataclasses.dataclass
class _FakeProto:
    byte_size: int = 0

    def ByteSize(self) -> int:
        return self.byte_size


@dataclasses.dataclass
class OssAutomatedStoppingConfig:
    @classmethod
    def default_stopping_spec(cls) -> OssAutomatedStoppingConfig:
        return cls()

    def to_proto(self) -> _FakeProto:
        return _FakeProto(0)


@dataclasses.dataclass
class InternalAutomatedStoppingConfig:
    name: str = ""

    def to_proto(self) -> _FakeProto:
        return _FakeProto(4 if self.name else 0)


@dataclasses.dataclass
class StudyStoppingConfig:
    max_num_trials: int | None = None
    max_num_trials_without_progress: int | None = None
    should_stop_asap: bool | None = None

    def to_proto(self) -> _FakeProto:
        configured = any(
            v is not None
            for v in (
                self.max_num_trials,
                self.max_num_trials_without_progress,
                self.should_stop_asap,
            )
        )
        return _FakeProto(4 if configured else 0)


@dataclasses.dataclass
class MeasurementSelectionConfig:
    selection_metric: MetricInformation | None = None

    def to_proto(self) -> _FakeProto:
        return _FakeProto(4 if self.selection_metric is not None else 0)


@dataclasses.dataclass
class TransferLearningConfig:
    auto_generate_priors: bool = True
    prior_study_guids: list[int] | None = None
    auto_generation_options: Any = None

    def to_proto(self) -> _FakeProto:
        return _FakeProto(2)


@dataclasses.dataclass
class StudyConfig(ProblemStatement):
    """Fake of OSS ``vizier.service.pyvizier.StudyConfig``."""

    algorithm: Any = "ALGORITHM_UNSPECIFIED"
    pythia_endpoint: str | None = None
    observation_noise: Any = ObservationNoise.OBSERVATION_NOISE_UNSPECIFIED
    automated_stopping_config: Any = None
    study_stopping_config: Any = None
    measurement_selection_type: Any = None
    measurement_selection_config: Any = None
    transfer_learning_config: Any = None


@dataclasses.dataclass
class InternalStudyConfig(ProblemStatement):
    """Fake of internal Google ``StudyConfig``."""

    algorithm: Any = InternalAlgorithm.DEFAULT
    observation_noise: Any = int(InternalObservationNoise.AUTOMATIC)
    measurement_selection_type: Any = int(MeasurementSelectionType.LAST_MEASUREMENT)
    measurement_selection_config: Any = dataclasses.field(
        default_factory=MeasurementSelectionConfig
    )
    study_stopping_config: Any = dataclasses.field(default_factory=StudyStoppingConfig)
    automated_stopping_config: Any = dataclasses.field(
        default_factory=InternalAutomatedStoppingConfig
    )
    transfer_learning_config: Any = dataclasses.field(default_factory=TransferLearningConfig)

    def __post_init__(self) -> None:
        if isinstance(self.observation_noise, int) and not isinstance(self.observation_noise, bool):
            self.observation_noise = int(self.observation_noise)
        if isinstance(self.measurement_selection_type, int) and not isinstance(
            self.measurement_selection_type, bool
        ):
            self.measurement_selection_type = int(self.measurement_selection_type)


def double(name: str, low: Any, high: Any, scale: ScaleType | None = None) -> ParameterConfig:
    return ParameterConfig(name, ParameterType.DOUBLE, (low, high), [], scale)


def integer(name: Any, low: Any, high: Any, scale: ScaleType | None = None) -> ParameterConfig:
    return ParameterConfig(name, ParameterType.INTEGER, (low, high), [], scale)


def discrete(
    name: str,
    values: list[float],
    scale: ScaleType | None = None,
    external_type: ExternalType = ExternalType.INTERNAL,
) -> ParameterConfig:
    sorted_vals = sorted(values)
    return ParameterConfig(
        name,
        ParameterType.DISCRETE,
        (sorted_vals[0], sorted_vals[-1]),
        sorted_vals,
        scale,
        external_type=external_type,
    )


def categorical(name: str, values: list[str]) -> ParameterConfig:
    return ParameterConfig(name, ParameterType.CATEGORICAL, None, sorted(values))


def objective(
    name: str, goal: ObjectiveMetricGoal = ObjectiveMetricGoal.MAXIMIZE
) -> MetricInformation:
    return MetricInformation(name, goal)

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

"""Hyperparameter optimization study wrapper for XManager on Cloud."""

from __future__ import annotations

import dataclasses
import enum
from typing import Any

_XMC_STUDY_CONFIG_NAME = "cloud.xmanager.v1.StudyConfig"
_INT32_MAX = 2**31 - 1


@dataclasses.dataclass(frozen=True)
class Study:
    """An XManager on Cloud hyperparameter optimization study definition."""

    _proto: Any

    def to_proto(self) -> Any:
        """Returns the ``cloud.xmanager.v1.StudyConfig`` proto of this study."""
        return self._proto


def _name(value: Any) -> Any:
    return value if isinstance(value, type) else getattr(value, "name", value)


def _positive_int32(name: str, val: Any) -> int:
    is_int = not isinstance(val, bool) and isinstance(val, int)
    if not is_int or not 0 < val <= _INT32_MAX:
        raise ValueError(f"{name} must be a positive int32, got {val!r}.")
    return val


def _algorithm_str(val: Any) -> str:
    raw = _name(val)
    if not isinstance(raw, str) or not raw.strip() or raw.strip() == "ALGORITHM_UNSPECIFIED":
        raise ValueError(f"algorithm must be a non-empty string, got {val!r}.")
    return raw


def _check_parameter_id(pid: Any) -> str:
    """Rejects non-strings and vizier_abc's 'args.*' / 'env_vars.*' prefixes."""
    if not isinstance(pid, str):
        raise ValueError(f"parameter_id must be a string, got {pid!r}.")
    if pid.startswith("args."):
        bare = pid.removeprefix("args.")
        hint = f"bare parameter name {bare!r}" if bare else "a bare parameter name"
        raise ValueError(
            f"Invalid parameter_id {pid!r}: pass {hint}; XManager on Cloud injects"
            " parameters without vizier_abc's 'args.' prefix."
        )
    if pid.startswith("env_vars."):
        raise ValueError(
            f"Invalid parameter_id {pid!r}: 'env_vars.*' prefixes are not"
            " supported; use a bare parameter name."
        )
    return pid


def _reject_conflicting_overrides(
    proto: Any,
    budget: int | None,
    parallel: int | None,
    algo: str | enum.Enum | None,
) -> None:
    """Validates keyword overrides and raises if any disagrees with ``proto``."""
    checks = (
        ("max_trial_budget", budget, _positive_int32, "max_trial_budget"),
        ("num_parallel_work_units", parallel, _positive_int32, "max_parallel_trials"),
        ("algorithm", algo, lambda _, v: _algorithm_str(v), "algorithm"),
    )
    for name, val, parse, field in checks:
        if val is not None and parse(name, val) != getattr(proto, field):
            raise ValueError(f"{name}={val!r} conflicts with {getattr(proto, field)!r}.")


def study(
    study_config: Any,
    *,
    max_trial_budget: int | None = None,
    num_parallel_work_units: int | None = None,
    algorithm: str | enum.Enum | None = None,
) -> Study:
    """Builds an ``xm_cloud.Study`` from an existing ``Study`` or XMC proto.

    Args:
        study_config: A ``cloud.xmanager.v1.StudyConfig`` proto or an
            ``xm_cloud.Study``.
        max_trial_budget: Optional maximum number of trials; must match the
            proto when provided.
        num_parallel_work_units: Optional maximum concurrent trial work units;
            must match the proto when provided.
        algorithm: Optional search algorithm name or enum; must match the proto
            when provided.

    Returns:
        The ``xm_cloud.Study`` wrapper.

    Raises:
        ValueError: If ``study_config`` has a disallowed parameter prefix or the
            keyword arguments are invalid or conflict with ``study_config``.
        TypeError: If ``study_config`` has an unsupported type.
    """
    if isinstance(study_config, Study):
        _reject_conflicting_overrides(
            study_config.to_proto(),
            max_trial_budget,
            num_parallel_work_units,
            algorithm,
        )
        return study_config
    desc = None if isinstance(study_config, type) else getattr(study_config, "DESCRIPTOR", None)
    if getattr(desc, "full_name", None) == _XMC_STUDY_CONFIG_NAME:
        _reject_conflicting_overrides(
            study_config, max_trial_budget, num_parallel_work_units, algorithm
        )
        for param in study_config.parameters:
            _check_parameter_id(param.parameter_id)
        return Study(study_config)
    raise TypeError(
        f"Unsupported study definition type {type(study_config).__qualname__!r};"
        " pass a cloud.xmanager.v1.StudyConfig proto or an xm_cloud.Study."
    )

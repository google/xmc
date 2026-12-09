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

"""Hyperparameter optimization study wrapper and PyVizier translation."""

from __future__ import annotations

import dataclasses
import enum
import math
from typing import Any

_XMC_STUDY_CONFIG_NAME = "cloud.xmanager.v1.StudyConfig"
_INT32_MAX = 2**31 - 1
_INT64_MIN = -(2**63)
_INT64_MAX = 2**63 - 1
_SCALES = {None: 0, "LINEAR": 1, "LOG": 2, "REVERSE_LOG": 3}
_GOALS = {"MAXIMIZE": 1, "MINIMIZE": 2}
_NOISE_OK = ("OBSERVATION_NOISE_UNSPECIFIED", "UNSET", "AUTOMATIC")
_NOISE_INTS = {2: "LOW", 3: "HIGH", 4: "AUTOMATIC_LOW", 5: "AUTOMATIC_HIGH"}
_SELECT_OK = (
    "MEASUREMENT_SELECTION_TYPE_UNSPECIFIED",
    "UNSET_MEASUREMENT",
    "LAST_MEASUREMENT",
)
_SELECT_INTS = {2: "BEST_MEASUREMENT", 3: "AVERAGE_MEASUREMENT"}


def _load_study_pb2() -> Any:
    """Lazily imports the compiled ``study_pb2`` module."""
    from xmanager_cloud.experiment_state_server.proto import study_pb2

    return study_pb2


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


def _finite_float(name: str, val: Any) -> float:
    if not isinstance(val, bool) and isinstance(val, (int, float)):
        try:
            out = float(val)
        except OverflowError:
            out = math.inf
        if math.isfinite(out):
            return out
    raise ValueError(f"{name} must be a finite number, got {val!r}.")


def _check_parameter_features(cfg: Any) -> str:
    name = _check_parameter_id(cfg.name)
    if getattr(cfg, "child_parameter_configs", None):
        raise ValueError(
            f"Parameter {name!r} has child parameters; only flat search spaces are supported."
        )
    for feat in ("default_value", "fidelity_config"):
        if getattr(cfg, feat, None) is not None:
            raise ValueError(f"Parameter {name!r} sets unsupported {feat}.")
    return name


def _to_parameter_proto(cfg: Any, study_pb2: Any) -> Any:
    """Converts a flat PyVizier ``ParameterConfig`` to ``study_pb2.ParameterSpec``."""
    name = _check_parameter_features(cfg)
    kind, scale_name = _name(cfg.type), _name(cfg.scale_type)
    if kind == "CATEGORICAL":
        if scale_name is not None:
            raise ValueError(f"Categorical {name!r} must not set scale_type.")
        raw_vals = cfg.feasible_values
        if isinstance(raw_vals, (str, bytes)):
            raise ValueError(f"Categorical {name!r} values must be strings.")
        vals = list(raw_vals)
        if not all(isinstance(v, str) for v in vals):
            raise ValueError(f"Categorical {name!r} values must be strings.")
        spec = study_pb2.CategoricalValueSpec(values=vals)
        return study_pb2.ParameterSpec(parameter_id=name, categorical_value_spec=spec)
    if scale_name not in _SCALES:
        raise ValueError(f"Parameter {name!r} uses unsupported scale {scale_name}.")
    scale = _SCALES[scale_name]
    if kind == "DOUBLE":
        lo, hi = cfg.bounds
        spec = study_pb2.DoubleValueSpec(
            min_value=_finite_float(name, lo), max_value=_finite_float(name, hi)
        )
        return study_pb2.ParameterSpec(parameter_id=name, double_value_spec=spec, scale_type=scale)
    if kind == "INTEGER":
        lo, hi = cfg.bounds
        for bound in (lo, hi):
            if (
                isinstance(bound, bool)
                or not isinstance(bound, int)
                or not _INT64_MIN <= bound <= _INT64_MAX
            ):
                raise ValueError(f"{name} bounds must be int64 integers, got {bound!r}.")
        spec = study_pb2.IntegerValueSpec(min_value=lo, max_value=hi)
        return study_pb2.ParameterSpec(parameter_id=name, integer_value_spec=spec, scale_type=scale)
    if kind == "DISCRETE":
        if isinstance(cfg.feasible_values, (str, bytes)):
            raise ValueError(f"{name} feasible_values must be a sequence.")
        spec = study_pb2.DiscreteValueSpec(
            values=[_finite_float(name, v) for v in cfg.feasible_values]
        )
        return study_pb2.ParameterSpec(
            parameter_id=name, discrete_value_spec=spec, scale_type=scale
        )
    raise ValueError(f"Parameter {name!r} has unsupported type {kind}.")


def _to_metric_proto(metrics: Any, study_pb2: Any) -> Any:
    items = list(metrics)
    if len(items) != 1:
        raise ValueError(f"Studies require exactly one metric, got {len(items)}.")
    metric, goal = items[0], _name(items[0].goal)
    if not isinstance(metric.name, str):
        raise ValueError(f"metric_id must be a string, got {metric.name!r}.")
    if _name(metric.type) != "OBJECTIVE":
        raise ValueError(f"Metric {metric.name!r} is a safety metric; need OBJECTIVE.")
    if goal not in _GOALS:
        raise ValueError(f"Metric {metric.name!r} has unknown goal {goal}.")
    return study_pb2.MetricSpec(metric_id=metric.name, goal=_GOALS[goal])


def _proto_bytes(cfg: Any) -> int | None:
    proto = cfg.to_proto() if callable(getattr(cfg, "to_proto", None)) else None
    size = getattr(proto, "ByteSize", None)
    return int(size()) if callable(size) else None


def _is_configured(cfg: Any) -> bool:
    if not cfg:
        return False
    size = _proto_bytes(cfg)
    if size is not None:
        return size > 0
    vals = [
        getattr(cfg, k) for k in dir(cfg) if not k.startswith("_") and not callable(getattr(cfg, k))
    ]
    return not vals or any(v is not None for v in vals)


def _check_enum(val: Any, field: str, ok: tuple[str, ...], ints: dict[int, str]) -> None:
    if val is None or _name(val) in ok:
        return
    if not isinstance(val, bool) and isinstance(val, int):
        if val in (0, 1):
            return
        val = ints.get(val, val)
    else:
        val = _name(val)
    raise ValueError(f"Unsupported {field} {val}.")


def _is_configured_automated_stopping(cfg: Any) -> bool:
    if cfg is None:
        return False
    name = getattr(cfg, "name", None)
    if name is not None and not name:
        return bool(_proto_bytes(cfg))
    return True


def _is_configured_transfer_learning(cfg: Any) -> bool:
    if cfg is None:
        return False
    if hasattr(cfg, "prior_study_guids") or hasattr(cfg, "auto_generation_options"):
        return (
            getattr(cfg, "prior_study_guids", None) is not None
            or getattr(cfg, "auto_generation_options", None) is not None
        )
    return _is_configured(cfg)


def _reject_unsupported_study_features(src: Any) -> None:
    """Rejects PyVizier study settings that XManager on Cloud cannot represent."""
    if _is_configured(getattr(src, "study_stopping_config", None)):
        raise ValueError("Unsupported study_stopping_config; pass max_trial_budget= instead.")
    if _is_configured_automated_stopping(getattr(src, "automated_stopping_config", None)):
        raise ValueError("Unsupported automated_stopping_config.")
    if getattr(src, "pythia_endpoint", None) is not None:
        raise ValueError("Unsupported pythia_endpoint.")
    if _is_configured(getattr(src, "measurement_selection_config", None)):
        raise ValueError("Unsupported measurement_selection_config.")
    if _is_configured_transfer_learning(getattr(src, "transfer_learning_config", None)):
        raise ValueError("Unsupported transfer_learning_config.")
    _check_enum(
        getattr(src, "observation_noise", None),
        "observation_noise",
        _NOISE_OK,
        _NOISE_INTS,
    )
    _check_enum(
        getattr(src, "measurement_selection_type", None),
        "measurement_selection_type",
        _SELECT_OK,
        _SELECT_INTS,
    )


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


def _resolve_pyvizier_algorithm(src: Any, algo: str | enum.Enum | None) -> str:
    if algo is not None:
        return _algorithm_str(algo)
    raw_algo = _name(getattr(src, "algorithm", None))
    is_unset_int = isinstance(raw_algo, int) and not isinstance(raw_algo, bool) and raw_algo == 0
    is_unset_str = isinstance(raw_algo, str) and (
        not raw_algo.strip() or raw_algo.strip() == "ALGORITHM_UNSPECIFIED"
    )
    if raw_algo is None or is_unset_int or is_unset_str:
        raise ValueError("Set algorithm on study config or pass algorithm=.")
    return _algorithm_str(raw_algo)


def _from_pyvizier(
    src: Any,
    budget: int | None,
    parallel: int | None,
    algo: str | enum.Enum | None,
) -> Study:
    """Translates a duck-typed PyVizier study definition into a ``Study``."""
    _reject_unsupported_study_features(src)
    valid_budget = None if budget is None else _positive_int32("max_trial_budget", budget)
    valid_parallel = 1 if parallel is None else _positive_int32("num_parallel_work_units", parallel)
    resolved_algo = _resolve_pyvizier_algorithm(src, algo)
    if valid_budget is None:
        raise ValueError("Pass max_trial_budget, the maximum number of trials.")
    study_pb2 = _load_study_pb2()
    return Study(
        study_pb2.StudyConfig(
            parameters=[_to_parameter_proto(p, study_pb2) for p in src.search_space.parameters],
            metrics=[_to_metric_proto(src.metric_information, study_pb2)],
            max_trial_budget=valid_budget,
            max_parallel_trials=valid_parallel,
            algorithm=resolved_algo,
        )
    )


def study(
    study_config: Any,
    *,
    max_trial_budget: int | None = None,
    num_parallel_work_units: int | None = None,
    algorithm: str | enum.Enum | None = None,
) -> Study:
    """Builds an ``xm_cloud.Study`` from PyVizier, an XMC proto, or a ``Study``.

    Args:
        study_config: A PyVizier ``ProblemStatement`` or ``StudyConfig``, a
            ``cloud.xmanager.v1.StudyConfig`` proto, or an ``xm_cloud.Study``.
        max_trial_budget: Maximum number of trials (required for PyVizier
            inputs; must match on an existing ``Study`` or proto).
        num_parallel_work_units: Maximum concurrent trial work units (defaults
            to 1 for PyVizier inputs; must match on an existing ``Study`` or
            proto).
        algorithm: Search algorithm name or enum; overrides
            ``study_config.algorithm`` on PyVizier inputs and must match on an
            existing ``Study`` or proto.

    Returns:
        The ``xm_cloud.Study`` wrapper.

    Raises:
        ValueError: If ``study_config`` uses an unsupported PyVizier feature or
            disallowed parameter prefix, or the keyword arguments are missing,
            invalid, or conflict with ``study_config``.
        TypeError: If ``study_config`` has an unsupported type.
        ImportError: If ``study_config`` is a PyVizier object and the compiled
            ``xmanager_cloud.experiment_state_server.proto.study_pb2`` module
            is unavailable.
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
    if (
        not isinstance(study_config, type)
        and desc is None
        and hasattr(study_config, "search_space")
        and hasattr(study_config, "metric_information")
    ):
        return _from_pyvizier(study_config, max_trial_budget, num_parallel_work_units, algorithm)
    raise TypeError(
        f"Unsupported study definition type {type(study_config).__qualname__!r};"
        " pass a PyVizier ProblemStatement or StudyConfig, a"
        " cloud.xmanager.v1.StudyConfig proto, or an xm_cloud.Study."
    )

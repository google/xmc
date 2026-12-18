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

"""Unit tests for xm_cloud._study wrapper and PyVizier translation."""

from __future__ import annotations

import dataclasses
import enum
import importlib
import importlib.util
import sys
import types
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

import xm_cloud
from xm_cloud import _study


def _load_pyvizier_fakes() -> Any:
    """Loads sibling `_pyvizier_fakes_test.py` even under `python -I`."""
    fakes_path = Path(__file__).with_name("_pyvizier_fakes_test.py")
    spec = importlib.util.spec_from_file_location("_xm_cloud_pyvizier_fakes_test", fakes_path)
    if spec is None or spec.loader is None:
        raise ImportError(f"Could not load {fakes_path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


vz = _load_pyvizier_fakes()

_INT64_MIN = -(2**63)
_INT64_MAX = 2**63 - 1
_ACCURACY = vz.objective("accuracy")


class _FakeMessage(types.SimpleNamespace):
    """Records proto message fields; compares equal only to the same type."""

    def __eq__(self, other: Any) -> bool:
        return type(self) is type(other) and super().__eq__(other)

    def __ne__(self, other: Any) -> bool:
        return not self == other


_FAKE_PB2 = types.SimpleNamespace(
    **{
        name: type(name, (_FakeMessage,), {})
        for name in (
            "StudyConfig",
            "TrialTemplate",
            "ParameterSpec",
            "MetricSpec",
            "DoubleValueSpec",
            "IntegerValueSpec",
            "CategoricalValueSpec",
            "DiscreteValueSpec",
        )
    }
)
_FAKE_JOB = types.SimpleNamespace(name="trainer")
_FAKE_TRIAL_TEMPLATE = _FAKE_PB2.TrialTemplate(executable="fake_executable", priority=0)


class _FakeXmcProto(types.SimpleNamespace):
    """Fake of a ``cloud.xmanager.v1.StudyConfig`` proto message."""

    DESCRIPTOR = types.SimpleNamespace(full_name="cloud.xmanager.v1.StudyConfig")


def _problem(*parameters: Any, metrics: Any = (_ACCURACY,)) -> Any:
    return vz.ProblemStatement(vz.SearchSpace(list(parameters)), list(metrics))


def _xmc_proto(*param_ids: Any, **overrides: Any) -> _FakeXmcProto:
    fields: dict[str, Any] = {
        "parameters": [types.SimpleNamespace(parameter_id=pid) for pid in (param_ids or ("lr",))],
        "metrics": [types.SimpleNamespace(metric_id="accuracy", goal=1)],
        "algorithm": "RANDOM_SEARCH",
        "max_trial_budget": 10,
        "max_parallel_trials": 2,
    }
    fields.update(overrides)
    return _FakeXmcProto(**fields)


class StudyCoreTest(unittest.TestCase):
    """Tests for Study passthrough, validation, and public exports."""

    def test_xmc_proto_passthrough_accepts_valid_overrides_and_int32_max(self) -> None:
        class _Algorithm(enum.Enum):
            RANDOM_SEARCH = "RANDOM_SEARCH"

        int32_max = 2**31 - 1
        raw_proto = _xmc_proto(
            "learning_rate",
            "model.lr",
            "args",
            "args_lr",
            "env_vars",
            max_trial_budget=int32_max,
            max_parallel_trials=int32_max,
        )
        wrapped = xm_cloud.study(
            raw_proto,
            max_trial_budget=int32_max,
            num_parallel_work_units=int32_max,
            algorithm=_Algorithm.RANDOM_SEARCH,
        )
        self.assertIs(wrapped.to_proto(), raw_proto)

    def test_existing_study_passthrough_returns_same_instance(self) -> None:
        wrapped = xm_cloud.study(_xmc_proto())
        self.assertIs(
            xm_cloud.study(
                wrapped,
                max_trial_budget=10,
                num_parallel_work_units=2,
                algorithm="RANDOM_SEARCH",
            ),
            wrapped,
        )

    def test_study_instance_is_frozen(self) -> None:
        wrapped = xm_cloud.study(_xmc_proto())
        mutable_study: Any = wrapped
        with self.assertRaises(dataclasses.FrozenInstanceError):
            mutable_study._proto = None

    def test_rejects_prefixed_or_non_string_parameter_ids(self) -> None:
        cases: tuple[tuple[Any, str], ...] = (
            ("args.lr", "bare parameter name 'lr'"),
            ("args.model.lr", "bare parameter name 'model.lr'"),
            ("args.", "pass a bare parameter name"),
            ("env_vars.FOO", "'env_vars.\\*' prefixes"),
            (7, "parameter_id must be a string"),
        )
        for name, error in cases:
            with self.subTest(name=name):
                with self.assertRaisesRegex(ValueError, error):
                    xm_cloud.study(_xmc_proto(name))

    def test_rejects_conflicting_or_mistyped_overrides_on_study_and_proto(self) -> None:
        named_algo_class = type("_NamedAlgo", (), {"name": "RANDOM_SEARCH"})
        cases: tuple[tuple[str, dict[str, Any], str], ...] = (
            ("budget_conflict", {"max_trial_budget": 11}, "conflicts"),
            ("parallel_conflict", {"num_parallel_work_units": 1}, "conflicts"),
            ("algorithm_conflict", {"algorithm": "GRID_SEARCH"}, "conflicts"),
            ("zero_budget", {"max_trial_budget": 0}, "positive int32"),
            ("negative_budget", {"max_trial_budget": -1}, "positive int32"),
            ("int32_overflow", {"max_trial_budget": 2**31}, "positive int32"),
            ("bool_parallel", {"num_parallel_work_units": True}, "positive int32"),
            ("float_budget", {"max_trial_budget": 10.0}, "positive int32"),
            ("empty_algorithm", {"algorithm": ""}, "non-empty string"),
            ("whitespace_algorithm", {"algorithm": "   "}, "non-empty string"),
            ("unspecified_algorithm", {"algorithm": "ALGORITHM_UNSPECIFIED"}, "non-empty string"),
            (
                "padded_unspecified_algorithm",
                {"algorithm": " ALGORITHM_UNSPECIFIED "},
                "non-empty string",
            ),
            ("int_algorithm", {"algorithm": 3}, "non-empty string"),
            ("type_algorithm", {"algorithm": named_algo_class}, "non-empty string"),
        )
        for label, kwargs, error in cases:
            with self.subTest(label=label):
                proto = _xmc_proto(max_parallel_trials=1 if "bool" in label else 2)
                wrapped = xm_cloud.study(proto)
                with self.assertRaisesRegex(ValueError, error):
                    xm_cloud.study(proto, **kwargs)
                with self.assertRaisesRegex(ValueError, error):
                    xm_cloud.study(wrapped, **kwargs)

    def test_rejects_unsupported_input_types(self) -> None:
        bad_inputs: tuple[Any, ...] = (
            {"lr": 0.1},
            "study",
            None,
            3,
            _FakeXmcProto,
            vz.ProblemStatement,
            types.SimpleNamespace(
                DESCRIPTOR=types.SimpleNamespace(full_name="other.StudySpec"),
                search_space="s",
                metric_information=[],
            ),
        )
        for bad_input in bad_inputs:
            with self.subTest(bad_input=bad_input):
                with self.assertRaisesRegex(TypeError, "Unsupported study definition type"):
                    xm_cloud.study(bad_input, max_trial_budget=5)
                with mock.patch.object(
                    _study, "_build_trial_template", return_value=_FAKE_TRIAL_TEMPLATE
                ):
                    with self.assertRaisesRegex(TypeError, "Unsupported study definition type"):
                        xm_cloud.study(_FAKE_JOB, bad_input, max_trial_budget=5)

    def test_requires_study_config_and_job_for_pyvizier_or_settings(self) -> None:
        with self.assertRaisesRegex(TypeError, "missing required argument: 'study_config'"):
            xm_cloud.study()  # type: ignore[call-overload]
        with self.assertRaisesRegex(TypeError, "require a trial workload"):
            xm_cloud.study(_problem(vz.integer("p", 0, 1)), max_trial_budget=5)
        with self.assertRaisesRegex(ValueError, "settings requires passing an xm.Job"):
            xm_cloud.study(_xmc_proto(), settings=object())  # type: ignore[call-overload]
        raw_proto = _xmc_proto()
        self.assertIs(xm_cloud.study(study_config=raw_proto).to_proto(), raw_proto)

    def test_attaches_trial_template_to_proto_or_study_without_mutating_input(self) -> None:
        class _CopyableProto(_FakeXmcProto):
            def __init__(self, **kwargs: Any) -> None:
                super().__init__(**kwargs)
                holder = types.SimpleNamespace(value=None)
                holder.CopyFrom = lambda other: setattr(holder, "value", other)
                self.trial_template: Any = holder

            def HasField(self, name: str) -> bool:
                return name == "trial_template" and self.trial_template.value is not None

            def CopyFrom(self, other: _CopyableProto) -> None:
                for key, val in vars(other).items():
                    if key != "trial_template":
                        setattr(self, key, val)
                self.trial_template.value = other.trial_template.value

        with mock.patch.object(
            _study, "_build_trial_template", return_value=_FAKE_TRIAL_TEMPLATE
        ) as mock_build:
            raw_proto = _xmc_proto()
            attached = xm_cloud.study(_FAKE_JOB, raw_proto, settings="custom_settings")
            self.assertIsNot(attached.to_proto(), raw_proto)
            self.assertFalse(hasattr(raw_proto, "trial_template"))
            self.assertEqual(attached.to_proto().trial_template, _FAKE_TRIAL_TEMPLATE)
            mock_build.assert_called_once_with(_FAKE_JOB, "custom_settings")

            wrapped_without_template = xm_cloud.study(raw_proto)
            attached_from_study = xm_cloud.study(_FAKE_JOB, wrapped_without_template)
            self.assertEqual(attached_from_study.to_proto().trial_template, _FAKE_TRIAL_TEMPLATE)
            self.assertFalse(hasattr(raw_proto, "trial_template"))

            copyable = _CopyableProto(
                parameters=[types.SimpleNamespace(parameter_id="lr")],
                metrics=[types.SimpleNamespace(metric_id="accuracy", goal=1)],
                algorithm="RANDOM_SEARCH",
                max_trial_budget=10,
                max_parallel_trials=2,
            )
            attached_copyable = xm_cloud.study(_FAKE_JOB, copyable)
            self.assertFalse(copyable.HasField("trial_template"))
            self.assertTrue(attached_copyable.to_proto().HasField("trial_template"))
            self.assertEqual(
                attached_copyable.to_proto().trial_template.value, _FAKE_TRIAL_TEMPLATE
            )

            with self.assertRaisesRegex(ValueError, "already sets trial_template"):
                xm_cloud.study(_FAKE_JOB, attached.to_proto())
            with self.assertRaisesRegex(ValueError, "already sets trial_template"):
                xm_cloud.study(_FAKE_JOB, attached)
            with self.assertRaisesRegex(ValueError, "already sets trial_template"):
                xm_cloud.study(_FAKE_JOB, attached_copyable.to_proto())

    def test_param_formats_placeholder_and_rejects_invalid_ids(self) -> None:
        for valid_id in ("lr", "model.lr", "layer_1-width", "args", "args_lr", "env_vars"):
            with self.subTest(valid_id=valid_id):
                self.assertEqual(xm_cloud.param(valid_id), f"${{trial.{valid_id}}}")
        bad_ids: tuple[tuple[Any, str], ...] = (
            ("", "non-empty string"),
            ("   ", "non-empty string"),
            ("lr value", "whitespace"),
            ("lr\n", "whitespace"),
            ("lr}", "'\\{'"),
            ("{lr", "'\\{'"),
            ("$lr", "'\\{'"),
            ("args.lr", "bare parameter name 'lr'"),
            ("env_vars.FOO", "'env_vars.\\*' prefixes"),
            (None, "parameter_id must be a string"),
            (7, "parameter_id must be a string"),
            (True, "parameter_id must be a string"),
        )
        for bad_id, error in bad_ids:
            with self.subTest(bad_id=bad_id):
                with self.assertRaisesRegex(ValueError, error):
                    xm_cloud.param(bad_id)

    def test_private_module_import_and_minimal_public_exports(self) -> None:
        importlib.import_module("xm_cloud._study")
        self.assertIs(xm_cloud.Study, _study.Study)
        self.assertIs(xm_cloud.param, _study.param)
        self.assertIs(xm_cloud.study, _study.study)
        for unexported in ("StudyConfig", "DoubleParameter", "Algorithm", "Goal"):
            self.assertFalse(hasattr(xm_cloud, unexported))

    def test_build_trial_template_loads_experiment_lazily_or_raises_import_error(self) -> None:
        fake_experiment = types.ModuleType("xm_cloud.experiment")
        fake_experiment.build_trial_template = mock.Mock(return_value=_FAKE_TRIAL_TEMPLATE)  # type: ignore[attr-defined]
        with mock.patch.dict(sys.modules, {"xm_cloud.experiment": fake_experiment}):
            with mock.patch.object(xm_cloud, "experiment", fake_experiment, create=True):
                result = _study._build_trial_template(_FAKE_JOB, "my_settings")
        self.assertIs(result, _FAKE_TRIAL_TEMPLATE)
        fake_experiment.build_trial_template.assert_called_once_with(
            _FAKE_JOB, settings="my_settings"
        )
        with mock.patch.dict(sys.modules, {"xm_cloud.experiment": None}):
            with mock.patch.dict(xm_cloud.__dict__, {}, clear=False):
                xm_cloud.__dict__.pop("experiment", None)
                with self.assertRaises(ImportError):
                    _study._build_trial_template(_FAKE_JOB, None)

    def test_load_study_pb2_loads_module_or_raises_import_error(self) -> None:
        sentinel = types.SimpleNamespace(name="study_pb2")
        fake_modules = {
            "xmanager_cloud": types.ModuleType("xmanager_cloud"),
            "xmanager_cloud.experiment_state_server": types.ModuleType(
                "xmanager_cloud.experiment_state_server"
            ),
            "xmanager_cloud.experiment_state_server.proto": types.ModuleType(
                "xmanager_cloud.experiment_state_server.proto"
            ),
            "xmanager_cloud.experiment_state_server.proto.study_pb2": sentinel,
        }
        with mock.patch.dict(sys.modules, fake_modules):
            self.assertIs(_study._load_study_pb2(), sentinel)
        with mock.patch.dict(
            sys.modules,
            {
                "xmanager_cloud.experiment_state_server.proto": None,
                "xmanager_cloud.experiment_state_server.proto.study_pb2": None,
            },
        ):
            with self.assertRaises(ImportError):
                _study._load_study_pb2()


class StudyPyVizierTest(unittest.TestCase):
    """Tests for duck-typed PyVizier ProblemStatement and StudyConfig translation."""

    def setUp(self) -> None:
        super().setUp()
        self.enterContext(mock.patch.object(_study, "_load_study_pb2", return_value=_FAKE_PB2))
        self.build_trial_template = self.enterContext(
            mock.patch.object(_study, "_build_trial_template", return_value=_FAKE_TRIAL_TEMPLATE)
        )

    def test_converts_all_parameter_types_and_scales(self) -> None:
        pb2 = _FAKE_PB2
        for scale, expected_scale in (
            (None, 0),
            (vz.ScaleType.LINEAR, 1),
            (vz.ScaleType.LOG, 2),
            (vz.ScaleType.REVERSE_LOG, 3),
        ):
            with self.subTest(scale=scale):
                problem = _problem(
                    vz.double("model.lr", 1e-5, 1e-1, scale),
                    vz.integer("layers", _INT64_MIN, _INT64_MAX, scale),
                    vz.discrete(
                        "batch", [64, 16, 32], scale, external_type=vz.ExternalType.INTEGER
                    ),
                    vz.categorical("opt", ["sgd", "adam"]),
                )
                proto = xm_cloud.study(
                    _FAKE_JOB,
                    problem,
                    max_trial_budget=50,
                    num_parallel_work_units=4,
                    algorithm="RANDOM_SEARCH",
                    settings="fake_settings",
                ).to_proto()
                self.build_trial_template.assert_called_with(_FAKE_JOB, "fake_settings")
                self.assertEqual(
                    proto,
                    pb2.StudyConfig(
                        parameters=[
                            pb2.ParameterSpec(
                                parameter_id="model.lr",
                                double_value_spec=pb2.DoubleValueSpec(
                                    min_value=1e-5, max_value=1e-1
                                ),
                                scale_type=expected_scale,
                            ),
                            pb2.ParameterSpec(
                                parameter_id="layers",
                                integer_value_spec=pb2.IntegerValueSpec(
                                    min_value=_INT64_MIN, max_value=_INT64_MAX
                                ),
                                scale_type=expected_scale,
                            ),
                            pb2.ParameterSpec(
                                parameter_id="batch",
                                discrete_value_spec=pb2.DiscreteValueSpec(
                                    values=[16.0, 32.0, 64.0]
                                ),
                                scale_type=expected_scale,
                            ),
                            pb2.ParameterSpec(
                                parameter_id="opt",
                                categorical_value_spec=pb2.CategoricalValueSpec(
                                    values=["adam", "sgd"]
                                ),
                            ),
                        ],
                        metrics=[pb2.MetricSpec(metric_id="accuracy", goal=1)],
                        max_trial_budget=50,
                        max_parallel_trials=4,
                        algorithm="RANDOM_SEARCH",
                        trial_template=_FAKE_TRIAL_TEMPLATE,
                    ),
                )
                self.assertIsInstance(proto.parameters[2].discrete_value_spec.values[0], float)

    def test_fake_messages_compare_by_type(self) -> None:
        self.assertNotEqual(
            _FAKE_PB2.DoubleValueSpec(min_value=1, max_value=2),
            _FAKE_PB2.IntegerValueSpec(min_value=1, max_value=2),
        )

    def test_converts_objective_goal_and_defaults_parallelism_to_one(self) -> None:
        for goal, expected_goal in (
            (vz.ObjectiveMetricGoal.MAXIMIZE, 1),
            (vz.ObjectiveMetricGoal.MINIMIZE, 2),
        ):
            with self.subTest(goal=goal):
                problem = _problem(vz.integer("p", 0, 1), metrics=[vz.objective("loss", goal)])
                proto = xm_cloud.study(
                    job=_FAKE_JOB,
                    study_config=problem,
                    max_trial_budget=5,
                    algorithm="GRID_SEARCH",
                ).to_proto()
                self.assertEqual(
                    proto.metrics,
                    [_FAKE_PB2.MetricSpec(metric_id="loss", goal=expected_goal)],
                )
                self.assertEqual(proto.max_parallel_trials, 1)

    def test_passes_arbitrary_algorithm_strings_and_enums_with_override(self) -> None:
        class _Algorithm(enum.Enum):
            GRID_SEARCH = "GRID_SEARCH"
            RANDOM_SEARCH = "RANDOM_SEARCH"

        for algorithm in (
            "RANDOM_SEARCH",
            "QUASI_RANDOM_SEARCH",
            "GRID_SEARCH",
            "GAUSSIAN_PROCESS_BANDIT",
            "CUSTOM_ALGO",
        ):
            with self.subTest(algorithm=algorithm):
                cfg = vz.StudyConfig(
                    vz.SearchSpace([vz.integer("p", 0, 1)]),
                    [_ACCURACY],
                    algorithm=algorithm,
                )
                self.assertEqual(
                    xm_cloud.study(_FAKE_JOB, cfg, max_trial_budget=5).to_proto().algorithm,
                    algorithm,
                )

        enum_cfg = vz.StudyConfig(
            vz.SearchSpace([vz.integer("p", 0, 1)]),
            [_ACCURACY],
            algorithm=_Algorithm.GRID_SEARCH,
        )
        self.assertEqual(
            xm_cloud.study(_FAKE_JOB, enum_cfg, max_trial_budget=5).to_proto().algorithm,
            "GRID_SEARCH",
        )
        self.assertEqual(
            xm_cloud.study(
                _FAKE_JOB, enum_cfg, max_trial_budget=5, algorithm=_Algorithm.RANDOM_SEARCH
            )
            .to_proto()
            .algorithm,
            "RANDOM_SEARCH",
        )
        self.assertEqual(
            xm_cloud.study(
                _FAKE_JOB, enum_cfg, max_trial_budget=5, algorithm="GAUSSIAN_PROCESS_BANDIT"
            )
            .to_proto()
            .algorithm,
            "GAUSSIAN_PROCESS_BANDIT",
        )

    def test_accepts_internal_study_config_defaults_and_duck_typed_shape(self) -> None:
        internal_cfg = vz.InternalStudyConfig(vz.SearchSpace([vz.integer("p", 0, 1)]), [_ACCURACY])
        self.assertEqual(
            xm_cloud.study(_FAKE_JOB, internal_cfg, max_trial_budget=15).to_proto().algorithm,
            "DEFAULT",
        )
        self.assertEqual(
            xm_cloud.study(_FAKE_JOB, internal_cfg, max_trial_budget=15, algorithm="RANDOM_SEARCH")
            .to_proto()
            .algorithm,
            "RANDOM_SEARCH",
        )
        duck = types.SimpleNamespace(
            search_space=vz.SearchSpace([vz.integer("p", 0, 1)]),
            metric_information=[_ACCURACY],
            algorithm="RANDOM_SEARCH",
        )
        self.assertEqual(
            xm_cloud.study(_FAKE_JOB, duck, max_trial_budget=3).to_proto().max_trial_budget, 3
        )

    def test_requires_algorithm_and_budget_on_pyvizier_inputs(self) -> None:
        for unset_algo in (None, "ALGORITHM_UNSPECIFIED", " ALGORITHM_UNSPECIFIED ", "", "   ", 0):
            with self.subTest(unset_algo=unset_algo):
                cfg = vz.StudyConfig(
                    vz.SearchSpace([vz.integer("p", 0, 1)]),
                    [_ACCURACY],
                    algorithm=unset_algo,
                )
                with self.assertRaisesRegex(ValueError, "pass algorithm="):
                    xm_cloud.study(_FAKE_JOB, cfg, max_trial_budget=5)

        bad_algos: tuple[Any, ...] = ("", "   ", "ALGORITHM_UNSPECIFIED", 3, True)
        for bad_algo in bad_algos:
            with self.subTest(bad_algo=bad_algo):
                with self.assertRaisesRegex(ValueError, "algorithm"):
                    xm_cloud.study(
                        _FAKE_JOB,
                        _problem(vz.integer("p", 0, 1)),
                        max_trial_budget=5,
                        algorithm=bad_algo,
                    )

        with self.assertRaisesRegex(ValueError, "Pass max_trial_budget"):
            xm_cloud.study(_FAKE_JOB, _problem(vz.integer("p", 0, 1)), algorithm="RANDOM_SEARCH")

    def test_rejects_invalid_execution_limits_and_parameter_ids(self) -> None:
        for kwarg in ("max_trial_budget", "num_parallel_work_units"):
            for bad_value in (0, -1, True, False, 1.5, 2**31, "5"):
                with self.subTest(kwarg=kwarg, bad_value=bad_value):
                    kwargs: dict[str, Any] = {
                        "max_trial_budget": 5,
                        "algorithm": "RANDOM_SEARCH",
                        kwarg: bad_value,
                    }
                    with self.assertRaisesRegex(ValueError, f"{kwarg} must be a positive int32"):
                        xm_cloud.study(_FAKE_JOB, _problem(vz.integer("p", 0, 1)), **kwargs)

        for param_id in ("learning_rate", "model.lr", "args", "args_lr", "env_vars"):
            with self.subTest(param_id=param_id):
                proto = xm_cloud.study(
                    _FAKE_JOB,
                    _problem(vz.integer(param_id, 0, 1)),
                    max_trial_budget=5,
                    algorithm="RANDOM_SEARCH",
                ).to_proto()
                self.assertEqual(proto.parameters[0].parameter_id, param_id)

        for name, error in (
            ("args.lr", "bare parameter name 'lr'"),
            ("env_vars.FOO", "'env_vars.\\*' prefixes"),
            (7, "parameter_id must be a string"),
        ):
            with self.subTest(bad_param_id=name):
                with self.assertRaisesRegex(ValueError, error):
                    xm_cloud.study(
                        _FAKE_JOB,
                        _problem(vz.integer(name, 0, 1)),
                        max_trial_budget=5,
                        algorithm="RANDOM_SEARCH",
                    )

    def test_rejects_invalid_python_value_types(self) -> None:
        cases: tuple[tuple[str, Any, str], ...] = (
            ("double_bool", vz.double("p", False, 1.0), "finite number"),
            ("double_nan", vz.double("p", float("nan"), 1.0), "finite number"),
            ("double_inf", vz.double("p", 0.0, float("inf")), "finite number"),
            ("double_neg_inf", vz.double("p", float("-inf"), 1.0), "finite number"),
            ("double_overflow", vz.double("p", 0, 10**400), "finite number"),
            ("double_str", vz.double("p", "0", 1.0), "finite number"),
            ("int_bool", vz.integer("p", 0, True), "int64 integer"),
            ("int_float", vz.integer("p", 0.5, 2), "int64 integer"),
            ("int_underflow", vz.integer("p", _INT64_MIN - 1, 0), "int64 integer"),
            ("int_overflow", vz.integer("p", 0, _INT64_MAX + 1), "int64 integer"),
            (
                "discrete_bool",
                vz.ParameterConfig("p", vz.ParameterType.DISCRETE, feasible_values=[True]),
                "finite number",
            ),
            (
                "discrete_overflow",
                vz.ParameterConfig("p", vz.ParameterType.DISCRETE, feasible_values=[10**400]),
                "finite number",
            ),
            (
                "discrete_bare_str",
                vz.ParameterConfig("p", vz.ParameterType.DISCRETE, feasible_values="12"),
                "sequence",
            ),
            (
                "discrete_bare_bytes",
                vz.ParameterConfig("p", vz.ParameterType.DISCRETE, feasible_values=b"12"),
                "sequence",
            ),
            (
                "categorical_non_str",
                vz.ParameterConfig("p", vz.ParameterType.CATEGORICAL, feasible_values=[1]),
                "strings",
            ),
            (
                "categorical_bare_str",
                vz.ParameterConfig("p", vz.ParameterType.CATEGORICAL, feasible_values="ab"),
                "strings",
            ),
            (
                "categorical_bare_bytes",
                vz.ParameterConfig("p", vz.ParameterType.CATEGORICAL, feasible_values=b"ab"),
                "strings",
            ),
        )
        for label, param_cfg, error in cases:
            with self.subTest(label=label):
                with self.assertRaisesRegex(ValueError, error):
                    xm_cloud.study(
                        _FAKE_JOB,
                        _problem(param_cfg),
                        max_trial_budget=5,
                        algorithm="RANDOM_SEARCH",
                    )

    def test_rejects_unmapped_parameter_features_and_metrics(self) -> None:
        parent = vz.categorical("model", ["cnn"])
        parent.child_parameter_configs = [vz.integer("filters", 1, 8)]
        scaled_cat = vz.categorical("opt", ["a"])
        scaled_cat.scale_type = vz.ScaleType.LINEAR
        default_lr = vz.double("lr", 0.1, 1.0)
        default_lr.default_value = 0.5
        fidelity_lr = vz.double("lr", 0.1, 1.0)
        fidelity_lr.fidelity_config = object()

        for label, param_cfg, error in (
            ("child_params", parent, "flat search spaces"),
            ("custom_type", vz.ParameterConfig("blob", vz.ParameterType.CUSTOM), "CUSTOM"),
            (
                "uniform_discrete",
                vz.discrete("p", [1.0, 2.0], vz.ScaleType.UNIFORM_DISCRETE),
                "UNIFORM_DISCRETE",
            ),
            ("scaled_categorical", scaled_cat, "must not set scale_type"),
            ("default_value", default_lr, "default_value"),
            ("fidelity_config", fidelity_lr, "fidelity_config"),
        ):
            with self.subTest(label=label):
                with self.assertRaisesRegex(ValueError, error):
                    xm_cloud.study(
                        _FAKE_JOB,
                        _problem(param_cfg),
                        max_trial_budget=5,
                        algorithm="RANDOM_SEARCH",
                    )

        metric_cases: tuple[tuple[str, list[Any], str], ...] = (
            ("zero_metrics", [], "exactly one metric"),
            ("two_metrics", [vz.objective("a"), vz.objective("b")], "exactly one metric"),
            (
                "safety_metric",
                [
                    vz.MetricInformation(
                        "mem", vz.ObjectiveMetricGoal.MINIMIZE, safety_threshold=1.0
                    )
                ],
                "safety metric",
            ),
            (
                "unknown_goal",
                [types.SimpleNamespace(name="m", type="OBJECTIVE", goal="TARGET")],
                "unknown goal",
            ),
            (
                "non_str_metric_id",
                [types.SimpleNamespace(name=123, type="OBJECTIVE", goal="MAXIMIZE")],
                "metric_id must be a string",
            ),
        )
        for label, metrics, error in metric_cases:
            with self.subTest(label=label):
                with self.assertRaisesRegex(ValueError, error):
                    xm_cloud.study(
                        _FAKE_JOB,
                        _problem(vz.integer("p", 0, 1), metrics=metrics),
                        max_trial_budget=5,
                        algorithm="RANDOM_SEARCH",
                    )

    def test_rejects_unmapped_study_features_and_accepts_unconfigured_defaults(self) -> None:
        cases: tuple[tuple[str, dict[str, Any], str], ...] = (
            (
                "oss_automated_stopping",
                {
                    "automated_stopping_config": vz.OssAutomatedStoppingConfig.default_stopping_spec()
                },
                "automated_stopping_config",
            ),
            (
                "internal_automated_stopping",
                {
                    "automated_stopping_config": vz.InternalAutomatedStoppingConfig(
                        name="median_automated_stopping_config"
                    )
                },
                "automated_stopping_config",
            ),
            (
                "empty_name_non_empty_proto_stopping",
                {
                    "automated_stopping_config": types.SimpleNamespace(
                        name="", to_proto=lambda: types.SimpleNamespace(ByteSize=lambda: 4)
                    )
                },
                "automated_stopping_config",
            ),
            (
                "study_stopping_trials",
                {"study_stopping_config": vz.StudyStoppingConfig(max_num_trials=50)},
                r"study_stopping_config.*max_trial_budget=",
            ),
            (
                "study_stopping_sentinel",
                {"study_stopping_config": object()},
                r"study_stopping_config.*max_trial_budget=",
            ),
            (
                "study_stopping_non_proto_attr",
                {"study_stopping_config": types.SimpleNamespace(max_num_trials=5, extra=None)},
                r"study_stopping_config.*max_trial_budget=",
            ),
            ("pythia_endpoint", {"pythia_endpoint": "localhost:1234"}, "pythia_endpoint"),
            (
                "oss_noise_low",
                {"observation_noise": vz.ObservationNoise.LOW},
                "observation_noise LOW",
            ),
            ("internal_noise_high_int", {"observation_noise": 3}, "observation_noise HIGH"),
            ("noise_unknown_int", {"observation_noise": 99}, "observation_noise 99"),
            ("noise_bool", {"observation_noise": True}, "observation_noise True"),
            (
                "best_measurement",
                {"measurement_selection_type": vz.MeasurementSelectionType.BEST_MEASUREMENT},
                "measurement_selection_type BEST_MEASUREMENT",
            ),
            (
                "average_measurement_int",
                {"measurement_selection_type": 3},
                "measurement_selection_type AVERAGE_MEASUREMENT",
            ),
            (
                "measurement_selection_bool",
                {"measurement_selection_type": True},
                "measurement_selection_type True",
            ),
            (
                "measurement_selection_config",
                {
                    "measurement_selection_config": vz.MeasurementSelectionConfig(
                        selection_metric=_ACCURACY
                    )
                },
                "measurement_selection_config",
            ),
            (
                "transfer_learning_priors",
                {"transfer_learning_config": vz.TransferLearningConfig(prior_study_guids=[123])},
                "transfer_learning_config",
            ),
            (
                "transfer_learning_auto_gen",
                {
                    "transfer_learning_config": vz.TransferLearningConfig(
                        auto_generation_options=object()
                    )
                },
                "transfer_learning_config",
            ),
            (
                "transfer_learning_sentinel",
                {"transfer_learning_config": object()},
                "transfer_learning_config",
            ),
        )
        for label, fields, error in cases:
            with self.subTest(label=label):
                cfg = vz.StudyConfig(
                    vz.SearchSpace([vz.integer("p", 0, 1)]),
                    [_ACCURACY],
                    algorithm="RANDOM_SEARCH",
                    **fields,
                )
                with self.assertRaisesRegex(ValueError, error):
                    xm_cloud.study(_FAKE_JOB, cfg, max_trial_budget=5)

        unconfigured_cfg = vz.StudyConfig(
            vz.SearchSpace([vz.integer("p", 0, 1)]),
            [_ACCURACY],
            algorithm="RANDOM_SEARCH",
            study_stopping_config=types.SimpleNamespace(max_num_trials=None),
            measurement_selection_config=vz.MeasurementSelectionConfig(),
            transfer_learning_config=vz.TransferLearningConfig(auto_generate_priors=False),
            observation_noise=0,
            measurement_selection_type=vz.MeasurementSelectionType.LAST_MEASUREMENT,
        )
        self.assertEqual(
            xm_cloud.study(_FAKE_JOB, unconfigured_cfg, max_trial_budget=5)
            .to_proto()
            .max_trial_budget,
            5,
        )

    def test_categorical_accepts_one_shot_iterator(self) -> None:
        param_cfg = vz.ParameterConfig(
            "opt", vz.ParameterType.CATEGORICAL, feasible_values=(v for v in ("adam", "sgd"))
        )
        proto = xm_cloud.study(
            _FAKE_JOB, _problem(param_cfg), max_trial_budget=5, algorithm="RANDOM_SEARCH"
        ).to_proto()
        self.assertEqual(proto.parameters[0].categorical_value_spec.values, ["adam", "sgd"])

    def test_duck_typed_parameter_without_optional_feature_attrs(self) -> None:
        param_cfg = types.SimpleNamespace(
            name="lr", type="DOUBLE", scale_type=None, bounds=(0.01, 0.1)
        )
        proto = xm_cloud.study(
            _FAKE_JOB, _problem(param_cfg), max_trial_budget=5, algorithm="RANDOM_SEARCH"
        ).to_proto()
        self.assertEqual(proto.parameters[0].parameter_id, "lr")
        self.assertEqual(proto.parameters[0].double_value_spec.min_value, 0.01)
        self.assertEqual(proto.parameters[0].double_value_spec.max_value, 0.1)

    def test_rejects_int_enum_observation_noise_by_name(self) -> None:
        class _ProtoObservationNoise(enum.IntEnum):
            OBSERVATION_NOISE_UNSPECIFIED = 0
            LOW = 1
            HIGH = 2

        for member, expected in (
            (_ProtoObservationNoise.LOW, "observation_noise LOW"),
            (_ProtoObservationNoise.HIGH, "observation_noise HIGH"),
        ):
            with self.subTest(member=member):
                cfg = vz.StudyConfig(
                    vz.SearchSpace([vz.integer("p", 0, 1)]),
                    [_ACCURACY],
                    algorithm="RANDOM_SEARCH",
                    observation_noise=member,
                )
                with self.assertRaisesRegex(ValueError, expected):
                    xm_cloud.study(_FAKE_JOB, cfg, max_trial_budget=5)


class StudyRealProtoTest(unittest.TestCase):
    """Exercises real compiled study_pb2 when running against an installed wheel."""

    def test_real_study_pb2_round_trip_when_installed(self) -> None:
        try:
            study_pb2 = _study._load_study_pb2()
            from xmanager import xm
            from xmanager.xm_local import executables
        except ImportError:
            self.skipTest("compiled study_pb2 and xmanager are not installed in Bazel")
        job = xm.Job(
            executable=executables.GoogleContainerRegistryImage(
                name="trainer",
                image_path="gcr.io/project/trainer:v1",
            ),
            executor=xm_cloud.KubernetesJobExecutor(xm.JobRequirements(cpu=1, ram=xm.GiB)),
            args={"lr": xm_cloud.param("lr"), "opt": xm_cloud.param("opt")},
        )
        problem = _problem(
            vz.double("lr", 1e-4, 1e-1, vz.ScaleType.LOG),
            vz.categorical("opt", ["adam", "sgd"]),
        )
        wrapped = xm_cloud.study(
            job,
            problem,
            max_trial_budget=10,
            num_parallel_work_units=2,
            algorithm="RANDOM_SEARCH",
            settings=xm_cloud.WorkUnitSettings(priority=xm_cloud.Priority.HIGH),
        )
        proto = wrapped.to_proto()
        self.assertIsInstance(proto, study_pb2.StudyConfig)
        self.assertTrue(proto.HasField("trial_template"))
        self.assertEqual(proto.trial_template.priority, xm_cloud.Priority.HIGH)
        self.assertEqual(
            list(proto.trial_template.executable.jobset.jobs[0].spec.args_list),
            ["--lr=${trial.lr}", "--opt=${trial.opt}"],
        )
        self.assertEqual(xm_cloud.study(proto).to_proto(), proto)
        with self.assertRaisesRegex(ValueError, "already sets trial_template"):
            xm_cloud.study(job, proto)


if __name__ == "__main__":
    unittest.main()

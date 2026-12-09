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

"""Unit tests for xm_cloud._study core wrapper and proto passthrough."""

from __future__ import annotations

import dataclasses
import enum
import importlib
import types
import unittest
from typing import Any

import xm_cloud
from xm_cloud import _study


class _FakeXmcProto(types.SimpleNamespace):
    """Fake of a ``cloud.xmanager.v1.StudyConfig`` proto message."""

    DESCRIPTOR = types.SimpleNamespace(full_name="cloud.xmanager.v1.StudyConfig")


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

    def test_private_module_import_and_minimal_public_exports(self) -> None:
        importlib.import_module("xm_cloud._study")
        self.assertIs(xm_cloud.Study, _study.Study)
        self.assertIs(xm_cloud.study, _study.study)
        for unexported in ("StudyConfig", "DoubleParameter", "Algorithm", "Goal"):
            self.assertFalse(hasattr(xm_cloud, unexported))


if __name__ == "__main__":
    unittest.main()

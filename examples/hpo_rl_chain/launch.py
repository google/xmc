#!/usr/bin/env python3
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

"""Launches a hyperparameter study whose trials run a three-job RL-style chain.

Each trial is one JobSet work unit with three jobs:

1. `sft` prints a message and exits.
2. `trainer` starts once `sft` completes and receives `lr` and `max_len`.
3. `rollout` starts once `sft` completes and receives `max_len` and `temperature`.

The trial template places the parameters with `${trial.<parameter_id>}` placeholders in
`args_list`. The study controller creates the trial work units with the template as is, and the
actuator substitutes each trial's values when it builds the JobSet, so `max_len` reaches both
`trainer` and `rollout` under different flag names.
"""

from __future__ import annotations

import os
from collections.abc import Sequence

from absl import app, flags
from xmanager_cloud.experiment_state_server import experiment_state_api
from xmanager_cloud.experiment_state_server.proto import (
    api_pb2,
    experiment_pb2,
    resources_pb2,
    study_pb2,
    work_unit_pb2,
)

FLAGS = flags.FLAGS
flags.DEFINE_string("experiment_title", "HPO RL chain example", "Title of the study in XMC.")
flags.DEFINE_string(
    "queue",
    os.environ.get("QUEUE_NAME", "cpu-queue"),
    "Kueue queue that every trial job is scheduled on.",
)
flags.DEFINE_string("image", "python:3.12-slim", "Public container image of the trial jobs.")
flags.DEFINE_integer("max_trial_budget", 4, "Total number of trials of the study.")
flags.DEFINE_integer("max_parallel_trials", 2, "Number of trials that run at the same time.")

# The trainer and rollout jobs print the arguments they received, so the substituted trial values
# show up in the job logs.
_PRINT_ARGV = "import sys; print('received', ' '.join(sys.argv[1:]))"


def build_study_config(
    image: str, queue: str, max_trial_budget: int, max_parallel_trials: int
) -> study_pb2.StudyConfig:
    """Returns the study config: search space, objective, limits, and trial template."""
    return study_pb2.StudyConfig(
        parameters=[
            study_pb2.ParameterSpec(
                parameter_id="lr",
                double_value_spec=study_pb2.DoubleValueSpec(min_value=1e-5, max_value=1e-3),
                scale_type=study_pb2.ParameterSpec.ScaleType.LOG,
            ),
            study_pb2.ParameterSpec(
                parameter_id="max_len",
                discrete_value_spec=study_pb2.DiscreteValueSpec(values=[512, 1024, 2048]),
            ),
            study_pb2.ParameterSpec(
                parameter_id="temperature",
                double_value_spec=study_pb2.DoubleValueSpec(min_value=0.5, max_value=1.2),
            ),
        ],
        metrics=[
            study_pb2.MetricSpec(metric_id="reward", goal=study_pb2.MetricSpec.GoalType.MAXIMIZE)
        ],
        algorithm="RANDOM_SEARCH",
        max_trial_budget=max_trial_budget,
        max_parallel_trials=max_parallel_trials,
        trial_template=build_trial_template(image, queue),
    )


def build_trial_template(image: str, queue: str) -> work_unit_pb2.Executable:
    """Returns the JobSet that every trial runs: `sft`, then `trainer` and `rollout`."""
    after_sft = work_unit_pb2.KubernetesJob.DependencyOrder(
        job_name="sft",
        job_dependency_state=work_unit_pb2.KubernetesJob.DependencyOrder.JobDependencyState.COMPLETED,
    )
    return work_unit_pb2.Executable(
        scheduling_constraints=work_unit_pb2.SchedulingConstraints(queue_name=queue),
        jobset=work_unit_pb2.JobSetExecutable(
            jobs=[
                _job("sft", image, ["python3", "-c", "print('sft done')"], []),
                _job(
                    "trainer",
                    image,
                    ["python3", "-c", _PRINT_ARGV],
                    ["--learning_rate=${trial.lr}", "--max_response_length=${trial.max_len}"],
                    after_sft,
                ),
                _job(
                    "rollout",
                    image,
                    ["python3", "-c", _PRINT_ARGV],
                    ["--max_model_len=${trial.max_len}", "--temperature=${trial.temperature}"],
                    after_sft,
                ),
            ]
        ),
    )


def _job(
    name: str,
    image: str,
    command: list[str],
    args_list: list[str],
    dependency: work_unit_pb2.KubernetesJob.DependencyOrder | None = None,
) -> work_unit_pb2.KubernetesJob:
    """Returns a single-replica CPU job that runs command with args_list and exits 0."""
    return work_unit_pb2.KubernetesJob(
        name=name,
        replicas=1,
        dependency_order=dependency,
        spec=work_unit_pb2.ExecutableSpec(
            docker_image=image,
            command=command,
            args_list=args_list,
            resources=resources_pb2.ResourceSet(
                cpu_resources=resources_pb2.CpuResources(
                    cpu_millicores=250,
                    memory_bytes=256 * 1024 * 1024,
                )
            ),
        ),
    )


def main(argv: Sequence[str]) -> None:
    """Creates the study; the study controller then launches and completes its trials."""
    if len(argv) > 1:
        raise app.UsageError("Too many command-line arguments.")
    study_config = build_study_config(
        FLAGS.image, FLAGS.queue, FLAGS.max_trial_budget, FLAGS.max_parallel_trials
    )
    request = api_pb2.CreateExperimentRequest(
        experiment=experiment_pb2.Experiment(
            title=FLAGS.experiment_title,
            experiment_type=experiment_pb2.Experiment.ExperimentType.STUDY,
            study_config=study_config,
        )
    )
    # No `acls`: XMC makes you (the creator) the owner. See docs/authentication.md.
    experiment = experiment_state_api.get_experiment_state_api().create_experiment(request)
    print(f"Created study {experiment.name}.")
    print(
        f"The study controller launches {FLAGS.max_trial_budget} trials, "
        f"{FLAGS.max_parallel_trials} at a time, and completes the study when they end."
    )


if __name__ == "__main__":
    app.run(main)

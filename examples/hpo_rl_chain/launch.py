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

Each trial is one JobSet work unit with three jobs that run the steps of
[chain_steps.py](chain_steps.py) on a public Python image:

1. `sft` writes a per-trial checkpoint to Cloud Storage.
2. `trainer` starts once `sft` completes, reads the checkpoint, computes a reward from `lr`,
   `max_len` and `temperature`, and reports it as the `reward` metric to the XMC ingestion gateway.
3. `rollout` starts once `sft` completes and reads the checkpoint with `max_len` and
   `temperature`.

The trial template places the parameters with `${trial.<parameter_id>}` placeholders in
`args_list`. The study controller creates the trial work units with the template as is, and the
actuator substitutes each trial's values when it builds the JobSet, so `max_len` reaches both
`trainer` and `rollout` under different flag names. When a trial ends, the study controller reads
its `reward` from ClickHouse and reports it to Vizier as the trial's final measurement.
"""

from __future__ import annotations

import os
import pathlib
from collections.abc import Sequence

import chain_steps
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
flags.DEFINE_string(
    "checkpoint_bucket",
    os.environ.get("CHECKPOINT_BUCKET", ""),
    "Cloud Storage bucket for the per-trial checkpoints. The trial pods' Kubernetes service "
    "account must be able to read and write it through Workload Identity.",
)
flags.DEFINE_string(
    "gateway_url",
    os.environ.get(
        "XMC_GATEWAY_URL",
        "http://ingestion-gateway-service.xmc.svc.cluster.local:8080/api/v1/metrics",
    ),
    "XMC ingestion gateway endpoint that the trainer reports its reward to.",
)

# The trial steps, passed to `python3 -c` so that a public image without this repository runs them.
_CHAIN_STEPS_SOURCE = (pathlib.Path(__file__).parent / "chain_steps.py").read_text(encoding="utf-8")


def build_study_config(
    image: str,
    queue: str,
    max_trial_budget: int,
    max_parallel_trials: int,
    checkpoint_bucket: str,
    gateway_url: str,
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
        trial_template=build_trial_template(image, queue, checkpoint_bucket, gateway_url),
    )


def build_trial_template(
    image: str, queue: str, checkpoint_bucket: str, gateway_url: str
) -> work_unit_pb2.Executable:
    """Returns the JobSet that every trial runs: `sft`, then `trainer` and `rollout`."""
    after_sft = work_unit_pb2.KubernetesJob.DependencyOrder(
        job_name="sft",
        job_dependency_state=work_unit_pb2.KubernetesJob.DependencyOrder.JobDependencyState.COMPLETED,
    )
    bucket_env = [work_unit_pb2.EnvVar(name="CHECKPOINT_BUCKET", value=checkpoint_bucket)]
    gateway_env = [work_unit_pb2.EnvVar(name="XMC_GATEWAY_URL", value=gateway_url)]
    return work_unit_pb2.Executable(
        scheduling_constraints=work_unit_pb2.SchedulingConstraints(queue_name=queue),
        jobset=work_unit_pb2.JobSetExecutable(
            jobs=[
                _job("sft", image, ["--max_len=${trial.max_len}"], bucket_env),
                _job(
                    "trainer",
                    image,
                    [
                        "--learning_rate=${trial.lr}",
                        "--max_response_length=${trial.max_len}",
                        "--temperature=${trial.temperature}",
                    ],
                    bucket_env + gateway_env,
                    after_sft,
                ),
                _job(
                    "rollout",
                    image,
                    ["--max_model_len=${trial.max_len}", "--temperature=${trial.temperature}"],
                    bucket_env,
                    after_sft,
                ),
            ]
        ),
    )


def _job(
    name: str,
    image: str,
    args_list: list[str],
    env: list[work_unit_pb2.EnvVar],
    dependency: work_unit_pb2.KubernetesJob.DependencyOrder | None = None,
) -> work_unit_pb2.KubernetesJob:
    """Returns a single-replica CPU job that runs the chain step named name with args_list."""
    return work_unit_pb2.KubernetesJob(
        name=name,
        replicas=1,
        dependency_order=dependency,
        spec=work_unit_pb2.ExecutableSpec(
            docker_image=image,
            command=["python3", "-u", "-c", _CHAIN_STEPS_SOURCE, name],
            args_list=args_list,
            env=env,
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
    if not FLAGS.checkpoint_bucket:
        raise app.UsageError("--checkpoint_bucket (or CHECKPOINT_BUCKET) is required.")
    try:
        chain_steps.check_bucket(FLAGS.checkpoint_bucket)
        chain_steps.check_http_url(FLAGS.gateway_url)
    except chain_steps.ChainStepError as err:
        raise app.UsageError(str(err)) from err
    study_config = build_study_config(
        FLAGS.image,
        FLAGS.queue,
        FLAGS.max_trial_budget,
        FLAGS.max_parallel_trials,
        FLAGS.checkpoint_bucket,
        FLAGS.gateway_url,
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

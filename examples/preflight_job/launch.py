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
"""Direct-mode XMC launcher for the pre-flight JAX training workload."""

from __future__ import annotations

import argparse
import logging
import os
import pathlib
from collections.abc import Sequence

import dotenv
import xm_cloud
from xm_cloud import snapshot_code
from xmanager_cloud.experiment_state_server.proto import (
    api_pb2 as ess_api_pb2,
    priority_pb2,
    resources_pb2,
    work_unit_pb2,
)

DEFAULT_IMAGE = (
    "us-docker.pkg.dev/cloud-tpu-v2-images/cloud-pathways/colocated_python_sidecar:jax-0.12.1"
)
BASE_TAGS: tuple[str, ...] = ("preflight-example",)
PRODUCTION_TAG = "production"
_WORKLOAD_PATH = pathlib.Path(__file__).resolve().parent / "workload" / "train.py"


def _noop_push_repo_state(*_args: object, **_kwargs: object) -> snapshot_code.RepoStateSnapshot:
    """Skips git snapshot pushes during standalone example launches."""
    return snapshot_code.RepoStateSnapshot()


def _add_workload_arguments(parser: argparse.ArgumentParser) -> None:
    """Registers CLI flags forwarded to workload/train.py."""
    parser.add_argument("--steps", type=int, default=5, help="Training steps to run.")
    parser.add_argument("--shard-batch", action="store_true", help="Shard batch across devices.")
    parser.add_argument("--expect-platform", default="", help="Expected JAX default backend.")
    parser.add_argument("--simulate-failure", action="store_true", help="Fail inside workload.")
    parser.add_argument("--simulate-hang-seconds", type=float, default=0.0, help="Hang duration.")


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    """Parses and validates launcher CLI flags."""
    parser = argparse.ArgumentParser(description="Launch the pre-flight JAX example on XMC.")
    parser.add_argument("--experiment-title", default="Pre-flight Check Example")
    parser.add_argument("--queue", default=os.environ.get("QUEUE_NAME", "cpu-queue"))
    parser.add_argument("--image", default=os.environ.get("IMAGE_PATH", DEFAULT_IMAGE))
    parser.add_argument("--no-inline-workload", action="store_true", help="Run /app/train.py.")
    parser.add_argument("--service-account", default="", help="Optional Kubernetes ServiceAccount.")
    parser.add_argument("--tpu-type", default="", help="TPU resource type (e.g. tpu-v6e-slice).")
    parser.add_argument("--tpu-topology", default="", help="TPU slice topology (e.g. 2x2).")
    parser.add_argument("--tpu-slices", type=int, default=1, help="Number of TPU slices.")
    _add_workload_arguments(parser)
    args = parser.parse_args(argv)
    if bool(args.tpu_type) != bool(args.tpu_topology):
        parser.error("--tpu-type and --tpu-topology must be specified together.")
    if args.tpu_slices < 1 or args.steps < 1 or args.simulate_hang_seconds < 0:
        parser.error("--tpu-slices >= 1, --steps >= 1, and --simulate-hang-seconds >= 0 required.")
    return args


def build_workload_command(no_inline_workload: bool) -> list[str]:
    """Returns container command for inline or image-baked workload execution."""
    if no_inline_workload:
        return ["python3", "-u", "/app/train.py"]
    if not _WORKLOAD_PATH.is_file():
        raise FileNotFoundError(f"{_WORKLOAD_PATH} not found; use --no-inline-workload.")
    return ["python3", "-u", "-c", _WORKLOAD_PATH.read_text(encoding="utf-8")]


def build_workload_args(args: argparse.Namespace) -> list[str]:
    """Builds CLI arguments forwarded to workload/train.py."""
    workload_args = [f"--steps={args.steps}"]
    if args.shard_batch:
        workload_args.append("--shard-batch")
    if args.expect_platform:
        workload_args.append(f"--expect-platform={args.expect_platform}")
    if args.simulate_failure:
        workload_args.append("--simulate-failure")
    if args.simulate_hang_seconds > 0:
        workload_args.append(f"--simulate-hang-seconds={args.simulate_hang_seconds}")
    return workload_args


def _build_resources(args: argparse.Namespace) -> resources_pb2.ResourceSet:
    """Builds TPU or CPU resource requests for the trainer container."""
    if args.tpu_type:
        tpu = resources_pb2.TpuResources(type=args.tpu_type, topology=args.tpu_topology)
        return resources_pb2.ResourceSet(tpu_resources=tpu)
    cpu = resources_pb2.CpuResources(cpu_millicores=1000, memory_bytes=4 * 1024 * 1024 * 1024)
    return resources_pb2.ResourceSet(cpu_resources=cpu)


def build_base_work_unit(args: argparse.Namespace) -> work_unit_pb2.WorkUnit:
    """Builds the shared WorkUnit template without environment-specific tags."""
    spec = work_unit_pb2.ExecutableSpec(
        name="trainer",
        docker_image=args.image,
        command=build_workload_command(args.no_inline_workload),
        args_list=build_workload_args(args),
        resources=_build_resources(args),
    )
    job = work_unit_pb2.KubernetesJob(
        name="trainer",
        replicas=args.tpu_slices if args.tpu_type else 1,
        service_account=args.service_account,
        spec=spec,
    )
    return work_unit_pb2.WorkUnit(
        work_unit_type=work_unit_pb2.WorkUnit.WorkUnitType.STANDARD,
        priority=priority_pb2.Priority.NORMAL,
        notes="Pre-flight check JAX training workload.",
        tags=list(BASE_TAGS),
        executable=work_unit_pb2.Executable(
            scheduling_constraints=work_unit_pb2.SchedulingConstraints(queue_name=args.queue),
            jobset=work_unit_pb2.JobSetExecutable(jobs=[job]),
        ),
    )


def build_production_work_unit(args: argparse.Namespace) -> work_unit_pb2.WorkUnit:
    """Builds the production WorkUnit by tagging a copy of the shared template."""
    work_unit = build_base_work_unit(args)
    work_unit.tags.append(PRODUCTION_TAG)
    return work_unit


def main(argv: Sequence[str] | None = None) -> None:
    """Creates an XMC experiment and submits the production WorkUnit."""
    logging.getLogger("dotenv.main").setLevel(logging.ERROR)
    dotenv.load_dotenv()
    snapshot_code.push_repo_state = _noop_push_repo_state
    args = parse_args(argv)
    work_unit = build_production_work_unit(args)
    with xm_cloud.create_experiment(experiment_title=args.experiment_title) as experiment:
        # Direct WorkUnit submission via ESS stub; matches examples/*_job/launch.py.
        stub = experiment._experiment_state_stub  # pylint: disable=protected-access
        parent = experiment.resource_name
        req = ess_api_pb2.CreateWorkUnitRequest(parent=parent, work_unit=work_unit)
        created_wu = stub.create_work_unit(req)
        print(f"Created Experiment: {parent}\nCreated Work Unit : {created_wu.name}")
        if domain := os.environ.get("XMC_DOMAIN", "").strip():
            print(f"Dashboard URL     : https://{domain}/experiments/{parent.split('/')[-1]}")


if __name__ == "__main__":
    main()

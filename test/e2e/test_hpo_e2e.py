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

"""Opt-in HPO KinD E2E Suite covering walking-skeleton (S1.1-S1.3) and measured Bayesian (M2)."""

from __future__ import annotations

import argparse
import json
import logging
import os
import subprocess
import sys
from collections.abc import Callable, Mapping, Sequence
from typing import Any

from test.e2e.examples.example_runner import resolve_grpc_endpoint
from test.e2e.lib.config import (
    DEFAULT_ADMIN_USER,
    DEFAULT_STUDY_CONTROLLER_USER,
    HPO_PREVIEW_PROFILE,
)
from test.e2e.lib.dev_token import fetch_dex_oidc_token
from test.e2e.lib.hpo_bayesian import run_bayesian_measured_scenario
from test.e2e.lib.hpo_deployer import CLICKHOUSE_SERVICE_HOST, PROFILE_RELEASE_NAME, XMC_NAMESPACE
from test.e2e.lib.hpo_s1_3 import run_s1_3_scenarios, stop_study_launch, submit_study_config
from test.e2e.lib.jobset_verifier import DEFAULT_KUBE_CONTEXT, E2E_IMAGE
from test.e2e.lib.polling import TransientProbeError, poll_until

logger = logging.getLogger("xmc_hpo_e2e")

SCENARIO_WALKING_SKELETON, SCENARIO_BAYESIAN, SCENARIO_ALL = "walking-skeleton", "bayesian", "all"
VALID_SCENARIOS = (SCENARIO_WALKING_SKELETON, SCENARIO_BAYESIAN, SCENARIO_ALL)

REQUESTED_TRIAL_BUDGET = 5000
CLAMPED_TRIAL_BUDGET = 1000
WARNING_SEVERITY = 30  # StructuredMessage.Severity.WARNING
CLAMP_WARNING_SUBSTRING = (
    f"max_trial_budget {REQUESTED_TRIAL_BUDGET} exceeds the hpo component limit; "
    f"clamped to {CLAMPED_TRIAL_BUDGET}"
)
EXPERIMENTAL_WARNING_PREFIX = "uses experimental components:"
VIZIER_OWNER_PARENT = "owners/xmc"
VIZIER_STUDY_PROBE_SCRIPT = (
    "import json, sys, grpc\n"
    "from vizier._src.service import vizier_service_pb2, vizier_service_pb2_grpc\n"
    'stub = vizier_service_pb2_grpc.VizierServiceStub(grpc.insecure_channel("127.0.0.1:7077"))\n'
    "resp = stub.ListStudies(vizier_service_pb2.ListStudiesRequest(parent=sys.argv[1]), timeout=10)\n"
    'print(json.dumps([{"name": s.name, "display_name": s.display_name} for s in resp.studies]))\n'
)


def build_hpo_sdk_env(
    grpc_endpoint: str, auth_token: str, base_env: Mapping[str, str] | None = None
) -> dict[str, str]:
    """Builds environment variables required for local ``xm_cloud`` SDK calls."""
    env = dict(os.environ if base_env is None else base_env)
    env["XMANAGER_ENDPOINT"], env["XMANAGER_INSECURE_GRPC"] = grpc_endpoint, "true"
    env["XMC_AUTH_TOKEN"], env["XMC_USER_EMAIL"] = auth_token, DEFAULT_ADMIN_USER
    env["XMC_DOMAIN"] = env.get("XMC_DOMAIN", "localhost:8080")
    return env


def component_condition_status(component_obj: Mapping[str, Any], condition_type: str) -> str | None:
    """Extracts the status string of ``condition_type`` from a Component CR JSON dict."""
    for cond in component_obj.get("status", {}).get("conditions") or []:
        if isinstance(cond, Mapping) and cond.get("type") == condition_type:
            return None if cond.get("status") is None else str(cond["status"])
    return None


def unacknowledged_experimental_component_yaml(name: str = "hpo-cel-dryrun-check") -> str:
    """Returns an enabled EXPERIMENTAL Component manifest missing acknowledgeExperimental."""
    return (
        f"apiVersion: xmc.dev/v1alpha1\nkind: Component\n"
        f"metadata: {{name: {name}, namespace: {XMC_NAMESPACE}}}\n"
        f"spec: {{enabled: true, stability: EXPERIMENTAL, "
        f"componentType: COMPONENT_TYPE_CUSTOM_1P_COMPONENT, "
        f"componentClass: hpo, deletionProtection: false}}\n"
    )


def parse_vizier_studies_json(raw_stdout: str) -> list[dict[str, str]]:
    """Parses JSON study summaries emitted by ``VIZIER_STUDY_PROBE_SCRIPT``."""
    parsed = json.loads(raw_stdout.strip())
    if not isinstance(parsed, list):
        raise ValueError(f"Expected JSON list of Vizier studies, got {type(parsed).__name__}")
    return [
        {"name": str(i.get("name", "")), "display_name": str(i.get("display_name", ""))}
        for i in parsed
        if isinstance(i, Mapping)
    ]


def count_study_reconcile_ticks(log_text: str, xid: int | str) -> int:
    """Counts study-controller reconcile log entries for ``study-<xid>``."""
    tag = f"study-{xid}"
    return sum(
        "Registered active study in Vizier" in ln and tag in ln for ln in log_text.splitlines()
    )


def extract_allowed_emails_from_deployment(deployment_obj: Mapping[str, Any]) -> list[str]:
    """Extracts parsed ``ALLOWED_EMAILS`` entries from an ESS Deployment JSON dict."""
    pod_spec = deployment_obj.get("spec", {}).get("template", {}).get("spec", {})
    for container in pod_spec.get("containers") or []:
        for entry in container.get("env") or []:
            if entry.get("name") == "ALLOWED_EMAILS":
                return [e.strip() for e in str(entry.get("value", "")).split(",") if e.strip()]
    return []


def assert_study_persisted(
    experiment: Any, expected_image: str = E2E_IMAGE, expected_placeholder: str = "${trial.lr}"
) -> None:
    """Asserts S1.1 persistence, trial_template, budget clamp, pins, and experimental warning."""
    cfg = experiment.study_config
    jobs = list(cfg.trial_template.executable.jobset.jobs) if cfg.HasField("trial_template") else []
    msg = experiment.status.structured_status_message
    text = msg.user_facing_text
    checks = (
        (experiment.experiment_type == 2, f"Expected STUDY (2), got {experiment.experiment_type}"),
        (cfg.max_trial_budget == CLAMPED_TRIAL_BUDGET, f"Got budget {cfg.max_trial_budget}"),
        (bool(jobs) and jobs[0].spec.docker_image == expected_image, f"Bad trial jobs: {jobs!r}"),
        (
            bool(jobs) and any(expected_placeholder in a for a in jobs[0].spec.args_list),
            f"Missing {expected_placeholder!r} in trial args_list",
        ),
        (msg.severity == WARNING_SEVERITY, f"Got severity {msg.severity}"),
        (CLAMP_WARNING_SUBSTRING in text, f"Missing budget clamp warning: {text!r}"),
        (
            EXPERIMENTAL_WARNING_PREFIX in text and "hpo" in text and "vizier" in text,
            f"Missing experimental pin warning (hpo, vizier): {text!r}",
        ),
    )
    for ok, err in checks:
        if not ok:
            raise AssertionError(err)


def _kubectl(
    ctx: str, *args: str, input_text: str | None = None, check: bool = True, timeout: float = 30.0
) -> subprocess.CompletedProcess[str]:
    cmd = ["kubectl", "--context", ctx, "-n", XMC_NAMESPACE, *args]
    return subprocess.run(
        cmd, input=input_text, capture_output=True, text=True, timeout=timeout, check=check
    )


def wait_for_component(
    ctx: str,
    name: str,
    *,
    conditions: Mapping[str, str] | None = None,
    state: str | None = None,
    timeout_seconds: float = 180.0,
) -> dict[str, Any]:
    """Polls a Component CR until requested conditions and/or ``status.state`` match."""

    def _probe() -> dict[str, Any] | None:
        obj: dict[str, Any] = dict(
            json.loads(_kubectl(ctx, "get", "component.xmc.dev", name, "-o", "json").stdout)
        )
        if state is not None and obj.get("status", {}).get("state") != state:
            return None
        if conditions and any(
            component_condition_status(obj, k) != v for k, v in conditions.items()
        ):
            return None
        return obj

    return poll_until(_probe, f"Component/{name}", timeout_seconds, 2.0)


def assert_cel_rejects_unacknowledged_experimental(ctx: str) -> None:
    """Verifies CRD CEL rejects an enabled EXPERIMENTAL Component without acknowledgement."""
    yaml_body = unacknowledged_experimental_component_yaml()
    proc = _kubectl(ctx, "apply", "--dry-run=server", "-f", "-", input_text=yaml_body, check=False)
    if proc.returncode == 0 or "acknowledgeExperimental" not in (proc.stdout + proc.stderr):
        raise AssertionError(f"Expected CRD CEL acknowledgeExperimental rejection: {proc.stderr!r}")


def _assert_grpc_error(call: Callable[[], Any], expected_code: Any, label: str) -> None:
    """Asserts ``call()`` raises a ``grpc.RpcError`` with ``expected_code``."""
    import grpc

    try:
        call()
    except grpc.RpcError as exc:
        if exc.code() != expected_code:
            raise AssertionError(f"Expected {expected_code} for {label}, got {exc.code()}") from exc
        return
    raise AssertionError(f"Expected {expected_code} for {label}, but call succeeded")


def _submit_study_via_sdk(title: str, max_trial_budget: int) -> int:
    """Submits a STUDY experiment via ``xm_cloud.study`` + ``xm_cloud.param`` and returns XID."""
    import xm_cloud
    from xmanager import xm
    from xmanager_cloud.experiment_state_server.proto import study_pb2

    lr_spec = study_pb2.ParameterSpec(
        parameter_id="lr",
        double_value_spec=study_pb2.DoubleValueSpec(min_value=1e-4, max_value=1e-1),
        scale_type=study_pb2.ParameterSpec.LOG,
    )
    study_proto = study_pb2.StudyConfig(
        parameters=[lr_spec],
        metrics=[study_pb2.MetricSpec(metric_id="loss", goal=study_pb2.MetricSpec.MINIMIZE)],
        max_trial_budget=max_trial_budget,
        max_parallel_trials=1,
        algorithm="RANDOM_SEARCH",
    )
    cmd = f"echo lr={xm_cloud.param('lr')}; sleep 30"
    return submit_study_config(
        title,
        study_proto,
        lambda exe, ex: xm.Job(executable=exe, executor=ex, args=["sh", "-c", cmd]),
    )


def assert_controller_identity_boundaries(ctx: str, grpc_endpoint: str, xid: int) -> None:
    """Verifies controller omission from allowedEmails and user RPC rejections on STUDY."""
    import grpc
    from google.protobuf import struct_pb2
    from xmanager_cloud.experiment_state_server import experiment_state_api, grpc_auth
    from xmanager_cloud.experiment_state_server.proto import (
        api_pb2,
        api_pb2_grpc,
        status_pb2,
        work_unit_pb2,
    )

    deploy_json = json.loads(
        _kubectl(ctx, "get", "deployment/experiment-state-server-deployment", "-o", "json").stdout
    )
    allowed = extract_allowed_emails_from_deployment(deploy_json)
    if DEFAULT_STUDY_CONTROLLER_USER in allowed:
        raise AssertionError(f"{DEFAULT_STUDY_CONTROLLER_USER!r} must be omitted from {allowed!r}")

    parent = f"experiments/{xid}"
    with experiment_state_api.ExperimentStateGRpcApi(endpoint=grpc_endpoint) as ess:
        # Request validation runs before the STUDY check, so send an otherwise valid work unit.
        study = ess.get_experiment(api_pb2.GetExperimentRequest(name=parent), timeout=15.0)
        req = api_pb2.CreateWorkUnitRequest(
            parent=parent,
            work_unit=work_unit_pb2.WorkUnit(
                work_unit_type=work_unit_pb2.WorkUnit.STANDARD,
                executable=study.study_config.trial_template.executable,
            ),
        )
        _assert_grpc_error(
            lambda: ess.create_work_unit(req, timeout=15.0),
            grpc.StatusCode.FAILED_PRECONDITION,
            "CreateWorkUnit(STUDY)",
        )
        complete_req = api_pb2.UpdateExperimentLaunchStateRequest(
            name=parent, launch_state=status_pb2.ExperimentStatus.COMPLETED
        )
        _assert_grpc_error(
            lambda: ess.update_experiment_launch_state(complete_req, timeout=15.0),
            grpc.StatusCode.FAILED_PRECONDITION,
            "UpdateExperimentLaunchState(STUDY, COMPLETED)",
        )

    raw_channel = grpc_auth.create_grpc_channel(grpc_endpoint)
    try:
        stub = api_pb2_grpc.ExperimentStateServiceStub(raw_channel)
        params = struct_pb2.Struct()
        params.update({"lr": 0.01})
        wu = work_unit_pb2.WorkUnit(trial_id="unauthorized-trial-1", parameters=params)
        batch = api_pb2.BatchCreateWorkUnitsRequest(
            parent=parent, requests=[api_pb2.CreateWorkUnitRequest(parent=parent, work_unit=wu)]
        )
        _assert_grpc_error(
            lambda: stub.BatchCreateWorkUnits(batch, timeout=15.0),
            grpc.StatusCode.PERMISSION_DENIED,
            "BatchCreateWorkUnits(STUDY)",
        )
    finally:
        raw_channel.close()


def read_vizier_studies(ctx: str) -> list[dict[str, str]]:
    """Reads studies from the Vizier fixture via ``kubectl exec`` without host google-vizier."""
    args = ("exec", "deploy/vizier", "-i", "--", "python", "-", VIZIER_OWNER_PARENT)
    proc = _kubectl(ctx, *args, input_text=VIZIER_STUDY_PROBE_SCRIPT)
    return parse_vizier_studies_json(proc.stdout)


def verify_s1_2_vizier_and_restart_idempotency(ctx: str, xid: int) -> None:
    """Verifies S1.2: Vizier study creation, ~10 s reconcile ticks, and restart idempotency."""
    name = f"study-{xid}"

    def _find() -> list[dict[str, str]] | None:
        return [s for s in read_vizier_studies(ctx) if s["display_name"] == name] or None

    def _ticks(n: int, *extra: str) -> int | None:
        logs = _kubectl(ctx, "logs", "deploy/xmc-study-controller", *extra).stdout
        count = count_study_reconcile_ticks(logs, xid)
        return count if count >= n else None

    if len(poll_until(_find, f"Vizier {name}", 90.0, 2.0)) != 1:
        raise AssertionError(f"Expected 1 Vizier study for {name}")
    poll_until(lambda: _ticks(2), ">=2 periodic reconcile ticks", 60.0, 2.0)
    _kubectl(ctx, "rollout", "restart", "deployment/xmc-study-controller")
    _kubectl(
        ctx, "rollout", "status", "deployment/xmc-study-controller", "--timeout=180s", timeout=190.0
    )
    poll_until(lambda: _ticks(1, "--tail=200"), "reconcile tick after restart", 60.0, 2.0)
    post = [s for s in read_vizier_studies(ctx) if s["display_name"] == name]
    if len(post) != 1:
        raise AssertionError(f"Expected 1 Vizier study after restart, found {post}")


def _assert_precondition(title: str, label: str) -> None:
    import grpc

    _assert_grpc_error(
        lambda: _submit_study_via_sdk(title, 5), grpc.StatusCode.FAILED_PRECONDITION, label
    )


def verify_s1_1_negative_gates(ctx: str, workspace_root: str) -> None:
    """Verifies FailedPrecondition for unready dependency, disabled hpo, and stable-2026a."""
    disable_patch = '{"spec":{"enabled":false,"deletionProtection":false}}'
    try:
        _kubectl(ctx, "scale", "deployment/vizier", "--replicas=0")
        wait_for_component(ctx, "vizier", conditions={"Ready": "False"}, timeout_seconds=90.0)
        _assert_precondition("hpo-neg-unready-dep", "unready dependency")

        for comp, timeout in (("hpo", 120.0), ("vizier", 90.0)):
            _kubectl(ctx, "patch", "component.xmc.dev", comp, "--type=merge", "-p", disable_patch)
            wait_for_component(ctx, comp, state="COMPONENT_STATE_DISABLED", timeout_seconds=timeout)
            if comp == "hpo":
                _assert_precondition("hpo-neg-disabled-hpo", "disabled hpo")

        chart = os.path.join(workspace_root, "deploy", "profiles", "stable-2026a")
        args = (
            f"helm upgrade {PROFILE_RELEASE_NAME} {chart} --kube-context {ctx} -n {XMC_NAMESPACE}"
        )
        args += f" --set components.clickhouse.enabled=true --set components.clickhouse.parameters.host={CLICKHOUSE_SERVICE_HOST}"
        subprocess.run(args.split(), check=True, timeout=120.0)

        def _hpo_deleted() -> bool | None:
            proc = _kubectl(ctx, "get", "component.xmc.dev", "hpo", check=False)
            if proc.returncode != 0 and "NotFound" in proc.stderr:
                return True
            if proc.returncode != 0:
                raise TransientProbeError(proc.stderr)
            return None

        poll_until(_hpo_deleted, "Component/hpo deletion on stable-2026a", 90.0, 2.0)
        _assert_precondition("hpo-neg-missing-hpo-2026a", "missing hpo on stable-2026a")
    finally:
        _kubectl(ctx, "scale", "deployment/vizier", "--replicas=1", check=False)


def parse_scenario(argv: Sequence[str] | None = None) -> str:
    """Parses ``--scenario`` (defaulting to ``$XMC_HPO_E2E_SCENARIO`` or ``walking-skeleton``)."""
    default = os.environ.get("XMC_HPO_E2E_SCENARIO", SCENARIO_WALKING_SKELETON)
    parser = argparse.ArgumentParser(description="Opt-in HPO KinD E2E Suite")
    parser.add_argument("--scenario", choices=VALID_SCENARIOS, default=default)
    return str(parser.parse_args(argv).scenario)


def run_hpo_e2e(scenario: str = SCENARIO_WALKING_SKELETON) -> None:
    """Executes the selected HPO KinD E2E scenario (``walking-skeleton``, ``bayesian``, or ``all``)."""
    from xmanager_cloud.experiment_state_server import experiment_state_api
    from xmanager_cloud.experiment_state_server.proto import api_pb2

    if scenario not in VALID_SCENARIOS:
        raise ValueError(f"Unsupported HPO E2E scenario {scenario!r}; expected {VALID_SCENARIOS}")

    ctx = os.environ.get("KUBE_CONTEXT", DEFAULT_KUBE_CONTEXT)
    workspace_root = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
    logger.info("=== Verifying HPO Component readiness on %s ===", HPO_PREVIEW_PROFILE)
    for comp, conds in (
        ("clickhouse", {"Ready": "True"}),
        ("vizier", {"Ready": "True"}),
        ("hpo", {"Ready": "True", "DependenciesReady": "True"}),
    ):
        wait_for_component(ctx, comp, conditions=conds)

    run_walking = scenario in (SCENARIO_WALKING_SKELETON, SCENARIO_ALL)
    run_bayesian = scenario in (SCENARIO_BAYESIAN, SCENARIO_ALL)
    if run_walking:
        assert_cel_rejects_unacknowledged_experimental(ctx)

    with resolve_grpc_endpoint() as ep:
        tok = os.environ.get("XMC_AUTH_TOKEN") or fetch_dex_oidc_token(email=DEFAULT_ADMIN_USER)
        os.environ.update(build_hpo_sdk_env(ep, tok))
        if run_walking:
            xid = _submit_study_via_sdk("hpo-walking-skeleton-s1", REQUESTED_TRIAL_BUDGET)
            with experiment_state_api.ExperimentStateGRpcApi(endpoint=ep) as ess:
                exp = ess.get_experiment(
                    api_pb2.GetExperimentRequest(name=f"experiments/{xid}"), timeout=15.0
                )
            assert_study_persisted(exp)
            assert_controller_identity_boundaries(ctx, ep, xid)
            verify_s1_2_vizier_and_restart_idempotency(ctx, xid)
            stop_study_launch(ep, xid)
            run_s1_3_scenarios(ctx, ep)
        if run_bayesian:
            run_bayesian_measured_scenario(ctx, ep)
        if run_walking:
            verify_s1_1_negative_gates(ctx, workspace_root)


def main(argv: Sequence[str] | None = None) -> int:
    """Entrypoint for the HPO KinD E2E test suite."""
    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
    run_hpo_e2e(scenario=(scenario := parse_scenario(argv)))
    logger.info("HPO KinD E2E suite (%s) passed.", scenario)
    return 0


if __name__ == "__main__":
    sys.exit(main())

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

"""S1.3 walking-skeleton KinD E2E validators and scenario runners for HPO studies."""

from __future__ import annotations

import contextlib
import json
import logging
import math
import re
import subprocess
import tempfile
import time
from collections.abc import Callable, Iterable, Mapping, Sequence
from decimal import Decimal
from typing import Any

from test.e2e.lib.hpo_deployer import (
    CLICKHOUSE_PASSWORD,
    CLICKHOUSE_SERVICE_HOST,
    XMC_NAMESPACE,
)
from test.e2e.lib.jobset_verifier import DEFAULT_QUEUE_NAME, E2E_IMAGE
from test.e2e.lib.polling import poll_until

logger = logging.getLogger("xmc_hpo_e2e")

ACTIVE_STATE_ACTIVE, ACTIVE_STATE_INACTIVE = 1, 2
LAUNCH_STATE_LAUNCHING, LAUNCH_STATE_COMPLETED, LAUNCH_STATE_FAILED = 1, 2, 3
# Mirrors TERMINAL_STATES in work_unit_state.py (STOPPED=8, COMPLETED=10, FAILED=11).
WU_STATE_COMPLETED = 10
TERMINAL_WU_STATES = frozenset({8, WU_STATE_COMPLETED, 11})
FEASIBLE_VIZIER_TRIAL_STATES = frozenset({"SUCCEEDED", "COMPLETED"})
TERMINAL_VIZIER_TRIAL_STATES = frozenset({"SUCCEEDED", "COMPLETED", "INFEASIBLE"})
VIZIER_OWNER_PARENT = "owners/xmc"
STUDY_RECONCILE_DELAYED_ZSET = "delayed:xmc-study-reconcile-stream:zset"
JOBSET_RESOURCE = "jobsets.jobset.x-k8s.io"
POST_FINALIZATION_OBSERVE_SECONDS = 25.0
PRESERVED_NON_TRIAL_TOKEN = "${KEEP_ME}"
# Non-zero so that a reported objective cannot be mistaken for a default 0.0 measurement.
TRIAL_LOSS = 0.25

VIZIER_TRIALS_PROBE_SCRIPT = (
    "import json, sys, grpc\n"
    "from vizier._src.service import study_pb2, vizier_service_pb2, vizier_service_pb2_grpc\n"
    'stub = vizier_service_pb2_grpc.VizierServiceStub(grpc.insecure_channel("127.0.0.1:7077"))\n'
    "trials, token = [], ''\n"
    "while True:\n"
    "    req = vizier_service_pb2.ListTrialsRequest(parent=sys.argv[1], page_token=token)\n"
    "    resp = stub.ListTrials(req, timeout=10)\n"
    "    for t in resp.trials:\n"
    "        has_fm = t.HasField('final_measurement')\n"
    "        m = {x.metric_id: x.value for x in t.final_measurement.metrics} if has_fm else {}\n"
    "        step = int(t.final_measurement.step_count) if has_fm else 0\n"
    "        ns = sorted({kv.ns for kv in t.metadata if kv.ns})\n"
    "        trials.append({'id': t.id or t.name.rsplit('/', 1)[-1], "
    "'state': study_pb2.Trial.State.Name(t.state), "
    "'infeasible_reason': t.infeasible_reason, 'step_count': step, "
    "'metrics': m, 'metadata_namespaces': ns})\n"
    "    if not resp.next_page_token:\n"
    "        break\n"
    "    token = resp.next_page_token\n"
    "print(json.dumps(trials))\n"
)


def log_loss_command() -> str:
    """Returns a shell command that writes ``TRIAL_LOSS`` for the running work unit to ClickHouse.

    The busybox trial image has no ``xmc`` SDK, so the row goes straight to the ClickHouse HTTP
    endpoint, keyed by the actuator-injected ``XMC_*`` IDs. Run it last: ``wget`` exits non-zero on
    an HTTP error, which fails the work unit instead of leaving its trial without an objective.
    """
    insert = (
        "INSERT INTO xmc_metrics (xid, work_unit_id, execution_id, job_name, replica_id, "
        "metric_name, metric_value, step, timestamp) VALUES ($XMC_XID, $XMC_WORK_UNIT_ID, "
        f"$XMC_EXECUTION_ID, 'worker', '0', 'loss', {TRIAL_LOSS}, 1, now64(6))"
    )
    return (
        'wget -q -T 15 -O - --header "X-ClickHouse-User: default" '
        f'--header "X-ClickHouse-Key: {CLICKHOUSE_PASSWORD}" '
        f'--post-data "{insert}" http://{CLICKHOUSE_SERVICE_HOST}:8123/'
    )


def format_trial_param_value(value: Any) -> str:
    """Formats a trial parameter value identically to Actuator's trial_params.go rules."""
    if isinstance(value, bool) or value is None:
        raise ValueError(f"Unsupported trial parameter value: {value!r}")
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        if math.isnan(value) or math.isinf(value):
            raise ValueError(f"Non-finite trial parameter value: {value!r}")
        if value == 0.0:
            return "0"
        if math.trunc(value) == value and abs(value) < float(1 << 53):
            return str(int(value))
        s = str(value)
        if abs(value) < 1e6 or "e" in s:
            return s
        d = Decimal(s).normalize()
        exp = d.adjusted()
        return f"{d.scaleb(-exp).normalize()}e{exp:+03d}"
    return str(value)


def extract_work_unit_params(work_unit: Any) -> dict[str, str]:
    """Extracts formatted ``parameter_id -> value`` strings from a WorkUnit proto or mapping."""
    raw = getattr(work_unit, "parameters", None)
    if raw is None:
        return {}
    if isinstance(raw, Mapping):
        return {str(k): format_trial_param_value(v) for k, v in raw.items()}
    fields = getattr(raw, "fields", None)
    if fields is None:
        return {}
    out: dict[str, str] = {}
    for key, val in fields.items():
        kind = val.WhichOneof("kind")
        if kind == "number_value":
            out[str(key)] = format_trial_param_value(val.number_value)
        elif kind == "string_value":
            out[str(key)] = str(val.string_value)
        else:
            raise ValueError(f"Unsupported Struct value kind {kind!r} for {key!r}")
    return out


def work_unit_id_from_name(name: str) -> str:
    """Extracts the work unit ID segment from ``experiments/<xid>/workUnits/<wid>``."""
    parts = name.split("/")
    if len(parts) != 4 or parts[0] != "experiments" or parts[2] != "workUnits" or not all(parts):
        raise ValueError(f"Invalid work unit resource name: {name!r}")
    return parts[3]


def count_active_work_units(work_units: Sequence[Any]) -> int:
    """Counts non-terminal WorkUnits across a study's trial list."""
    return sum(
        wu.current_work_unit_execution.status.state not in TERMINAL_WU_STATES for wu in work_units
    )


def assert_trial_concurrency_bound(work_units: Sequence[Any], max_parallel: int) -> None:
    """Asserts that active (non-terminal) trial WorkUnits never exceed ``max_parallel``."""
    active = count_active_work_units(work_units)
    if active > max_parallel:
        raise AssertionError(f"Active trial count {active} exceeded max_parallel={max_parallel}")


def assert_distinct_trials_and_jobsets(
    work_units: Sequence[Any], jobsets: Sequence[Mapping[str, Any]], expected_count: int
) -> None:
    """Asserts ``expected_count`` distinct trial_ids, work_unit_ids, and JobSet names."""
    tids = {str(wu.trial_id) for wu in work_units if getattr(wu, "trial_id", "")}
    wids = {work_unit_id_from_name(str(wu.name)) for wu in work_units}
    jnames = {
        str(js.get("metadata", {}).get("name", ""))
        for js in jobsets
        if js.get("metadata", {}).get("name")
    }
    for ok, err in (
        (
            len(work_units) == expected_count,
            f"Expected {expected_count} WUs, got {len(work_units)}",
        ),
        (len(tids) == expected_count, f"Expected {expected_count} trial_ids, got {tids}"),
        (len(wids) == expected_count, f"Expected {expected_count} work_unit_ids, got {wids}"),
        (len(jnames) == expected_count, f"Expected {expected_count} JobSets, got {jnames}"),
    ):
        if not ok:
            raise AssertionError(err)


def is_study_finalized(experiment: Any) -> bool:
    """Returns True when a STUDY is COMPLETED, INACTIVE, and study_finalization_pending is False."""
    st = experiment.status
    return (
        st.launch_state == LAUNCH_STATE_COMPLETED
        and st.active_state == ACTIVE_STATE_INACTIVE
        and not bool(st.study_finalization_pending)
    )


def assert_study_finalized(experiment: Any) -> None:
    """Asserts a STUDY reached LaunchState=COMPLETED, ActiveState=INACTIVE, pending=False."""
    if not is_study_finalized(experiment):
        st = experiment.status
        raise AssertionError(
            f"Study not finalized: launch={st.launch_state}, active={st.active_state}, "
            f"pending={st.study_finalization_pending}"
        )


def is_study_inactive_pending_finalization(experiment: Any) -> bool:
    """Returns True when a STUDY is COMPLETED + INACTIVE with study_finalization_pending True."""
    st = experiment.status
    return (
        st.launch_state == LAUNCH_STATE_COMPLETED
        and st.active_state == ACTIVE_STATE_INACTIVE
        and bool(st.study_finalization_pending)
    )


def parse_vizier_trials_json(raw_stdout: str) -> list[dict[str, Any]]:
    """Parses JSON trial summaries emitted by ``VIZIER_TRIALS_PROBE_SCRIPT``."""
    parsed = json.loads(raw_stdout.strip())
    if not isinstance(parsed, list):
        raise ValueError(f"Expected JSON list of Vizier trials, got {type(parsed).__name__}")
    return [
        {
            "id": str(i.get("id", "")),
            "state": str(i.get("state", "")),
            "infeasible_reason": str(i.get("infeasible_reason", "")),
            "step_count": int(i.get("step_count", 0)),
            "metrics": dict(i["metrics"]) if isinstance(i.get("metrics"), Mapping) else {},
            "metadata_namespaces": [str(ns) for ns in (i.get("metadata_namespaces") or [])],
        }
        for i in parsed
        if isinstance(i, Mapping)
    ]


def assert_all_work_units_completed(work_units: Sequence[Any]) -> None:
    """Asserts every WorkUnit in ``work_units`` reached ``WorkUnitStatus.COMPLETED`` (10)."""
    non_completed = [
        (getattr(wu, "name", "<unknown>"), wu.current_work_unit_execution.status.state)
        for wu in work_units
        if wu.current_work_unit_execution.status.state != WU_STATE_COMPLETED
    ]
    if non_completed:
        raise AssertionError(f"Expected all WorkUnits COMPLETED (10), got {non_completed!r}")


def assert_vizier_trials_reported(
    trials: Sequence[Mapping[str, Any]],
    expected_count: int,
    metric_id: str,
    *,
    allow_infeasible: bool = False,
    expected_value: float | None = None,
) -> None:
    """Asserts all ``expected_count`` Vizier trials are terminal and report ``metric_id``.

    When ``expected_value`` is set, every feasible trial must report exactly that value.
    """
    ids = {str(t.get("id", "")) for t in trials if t.get("id")}
    if len(trials) != expected_count or len(ids) != expected_count:
        raise AssertionError(f"Expected {expected_count} distinct Vizier trials, got {trials!r}")
    allowed_states = (
        TERMINAL_VIZIER_TRIAL_STATES if allow_infeasible else FEASIBLE_VIZIER_TRIAL_STATES
    )
    for trial in trials:
        state = str(trial.get("state", ""))
        if state not in allowed_states:
            raise AssertionError(f"Trial {trial.get('id')!r} unexpected state={state!r}")
        if state != "INFEASIBLE":
            metrics = trial.get("metrics")
            if not isinstance(metrics, Mapping) or metric_id not in metrics:
                raise AssertionError(f"Trial {trial.get('id')!r} missing metric {metric_id!r}")
            if expected_value is not None and metrics[metric_id] != expected_value:
                raise AssertionError(
                    f"Trial {trial.get('id')!r} reported {metric_id}={metrics[metric_id]!r}, "
                    f"expected {expected_value!r}"
                )


def _pod_specs(jobset: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    return [
        rj.get("template", {}).get("spec", {}).get("template", {}).get("spec", {})
        for rj in (jobset.get("spec", {}).get("replicatedJobs") or [])
        if isinstance(rj, Mapping)
    ]


def assert_no_implicit_param_env(
    containers: Sequence[Mapping[str, Any]], param_ids: Iterable[str]
) -> None:
    """Asserts no trial parameter IDs are implicitly injected as container ``env`` names."""
    forbidden = set(param_ids)
    for c in containers:
        names = {str(e.get("name", "")) for e in (c.get("env") or []) if isinstance(e, Mapping)}
        if leaked := forbidden & names:
            raise AssertionError(f"Container {c.get('name')!r} leaked env: {sorted(leaked)}")


def assert_jobset_placeholder_injection(
    jobset: Mapping[str, Any], params: Mapping[str, str], preserved_token: str
) -> None:
    """Asserts ``${trial.<id>}`` substitution, preserved non-trial tokens, and no env injection."""
    if not params:
        raise ValueError("Expected non-empty trial parameters for JobSet injection assertion")
    specs = _pod_specs(jobset)
    if not specs:
        raise AssertionError(f"JobSet has no replicatedJobs pod specs: {jobset!r}")
    containers = [
        c for ps in specs for k in ("containers", "initContainers") for c in (ps.get(k) or [])
    ]
    args = [str(a) for c in containers for a in (c.get("args") or [])]
    assert_no_implicit_param_env(containers, params.keys())
    if any("${trial." in a for a in args):
        raise AssertionError(f"Unresolved trial placeholder remained in args: {args!r}")
    if not any(preserved_token in a for a in args):
        raise AssertionError(f"Non-trial token {preserved_token!r} not preserved in {args!r}")
    for key, val in params.items():
        if not any(val in a for a in args):
            raise AssertionError(f"Substituted value {val!r} for {key!r} missing from {args!r}")
        if f"--{key}={val}" in args:
            raise AssertionError(f"Unexpected appended flag --{key}={val} in placeholder mode")


def assert_jobset_append_injection(jobset: Mapping[str, Any], params: Mapping[str, str]) -> None:
    """Asserts sorted ``--<id>=<val>`` appended to primary container args only, no env injection."""
    if not params:
        raise ValueError("Expected non-empty trial parameters for JobSet injection assertion")
    specs = _pod_specs(jobset)
    if len(specs) != 1:
        raise AssertionError(f"Expected 1 replicatedJob in append mode, got {len(specs)}")
    containers = list(specs[0].get("containers") or [])
    inits = list(specs[0].get("initContainers") or [])
    if not containers:
        raise AssertionError("Append-mode JobSet missing primary container")
    assert_no_implicit_param_env([*containers, *inits], params.keys())

    want = [f"--{k}={params[k]}" for k in sorted(params)]
    primary_args = [str(a) for a in (containers[0].get("args") or [])]
    if primary_args[-len(want) :] != want:
        raise AssertionError(f"Primary args {primary_args!r} do not end with {want!r}")
    for sec in [*containers[1:], *inits]:
        sec_args = [str(a) for a in (sec.get("args") or [])]
        if any(flag in sec_args for flag in want):
            raise AssertionError(f"Secondary container {sec.get('name')!r} received {sec_args!r}")


def count_study_reconcile_activity(log_text: str, xid: int | str) -> int:
    """Counts study-controller reconcile log entries (active or finalizing) for ``study-<xid>``."""
    pattern = re.compile(rf"\bstudy-{re.escape(str(xid))}\b")
    markers = ("Registered active study in Vizier", "Finalizing inactive study in Vizier")
    return sum(
        bool(pattern.search(ln)) and any(m in ln for m in markers) for ln in log_text.splitlines()
    )


def _kubectl(
    ctx: str,
    *args: str,
    namespace: str = XMC_NAMESPACE,
    input_text: str | None = None,
    check: bool = True,
    timeout: float = 30.0,
) -> subprocess.CompletedProcess[str]:
    cmd = ["kubectl", "--context", ctx, "-n", namespace, *args]
    return subprocess.run(
        cmd, input=input_text, capture_output=True, text=True, timeout=timeout, check=check
    )


def stop_study_launch(grpc_endpoint: str, xid: int) -> None:
    """Transitions a STUDY's LaunchState to FAILED as the regular user to stop further dispatch."""
    from xmanager_cloud.experiment_state_server import experiment_state_api
    from xmanager_cloud.experiment_state_server.proto import api_pb2, status_pb2

    req = api_pb2.UpdateExperimentLaunchStateRequest(
        name=f"experiments/{xid}", launch_state=status_pb2.ExperimentStatus.FAILED
    )
    with experiment_state_api.ExperimentStateGRpcApi(endpoint=grpc_endpoint) as ess:
        ess.update_experiment_launch_state(req, timeout=15.0)


def read_vizier_trials(ctx: str, xid: int) -> list[dict[str, Any]]:
    """Reads all trials for ``study-<xid>`` from Vizier via ``kubectl exec``."""
    study = f"{VIZIER_OWNER_PARENT}/studies/study-{xid}"
    args = ("exec", "deploy/vizier", "-i", "--", "python", "-", study)
    return parse_vizier_trials_json(
        _kubectl(ctx, *args, input_text=VIZIER_TRIALS_PROBE_SCRIPT).stdout
    )


def list_study_jobsets(
    ctx: str, xid: int, namespace: str = DEFAULT_QUEUE_NAME
) -> list[dict[str, Any]]:
    """Lists all Kubernetes JobSets created for study ``xid``."""
    sel = f"xmc.google.com/experiment-id={xid}"
    out = _kubectl(ctx, "get", JOBSET_RESOURCE, "-l", sel, "-o", "json", namespace=namespace).stdout
    return list(json.loads(out).get("items") or [])


def assert_no_pending_redis_tick(ctx: str, xid: int) -> None:
    """Asserts Redis has no pending delayed reconcile tick for ``xid``."""
    args = (
        "exec",
        "deploy/redis",
        "--",
        "redis-cli",
        "ZSCORE",
        STUDY_RECONCILE_DELAYED_ZSET,
        str(xid),
    )
    if out := _kubectl(ctx, *args).stdout.strip():
        raise AssertionError(f"Expected no pending Redis tick for {xid}, got {out!r}")


def _get_exp(ess: Any, xid: int) -> Any:
    from xmanager_cloud.experiment_state_server.proto import api_pb2

    return ess.get_experiment(api_pb2.GetExperimentRequest(name=f"experiments/{xid}"), timeout=15.0)


def _list_all_work_units(ess: Any, xid: int) -> list[Any]:
    from xmanager_cloud.experiment_state_server.proto import api_pb2

    wus: list[Any] = []
    token = ""
    while True:
        req = api_pb2.ListWorkUnitsRequest(
            parent=f"experiments/{xid}", page_size=100, page_token=token
        )
        resp = ess.list_work_units(req, timeout=15.0)
        wus.extend(resp.work_units)
        if not resp.next_page_token:
            return wus
        token = resp.next_page_token


def _wait_finalized(
    ess: Any, xid: int, max_parallel: int, timeout: float = 240.0
) -> tuple[Any, list[Any]]:
    def _probe() -> tuple[Any, list[Any]] | None:
        exp, wus = _get_exp(ess, xid), _list_all_work_units(ess, xid)
        assert_trial_concurrency_bound(wus, max_parallel)
        return (exp, wus) if is_study_finalized(exp) else None

    return poll_until(_probe, f"study {xid} finalization", timeout, 2.0)


kubectl, wait_finalized = _kubectl, _wait_finalized


def _assert_outside_git_repo() -> None:
    """Raises if git finds a repo from the working directory, through a parent or ``GIT_DIR``."""
    proc = subprocess.run(
        ["git", "rev-parse", "--git-dir"], capture_output=True, text=True, timeout=30, check=False
    )
    if proc.returncode == 0:
        raise RuntimeError(
            f"Refusing to submit: the SDK would push a snapshot of {proc.stdout.strip()} to its "
            "origin. Unset GIT_DIR and point TMPDIR outside any git checkout."
        )


def submit_study_config(
    title: str,
    cfg: Any,
    build_job: Callable[[Any, Any], Any],
    *,
    image_path: str = E2E_IMAGE,
    executable_name: str = "busybox",
    replicas: int = 1,
) -> int:
    """Submits a STUDY experiment without side effects outside the cluster and returns its XID.

    Two SDK launch steps are avoided. ``experiment.package()`` re-pushes the public trial image to
    the caller's GCP project, where KinD nodes cannot pull it, so the executable is built directly.
    Creating an experiment inside a git checkout force-pushes a source snapshot to ``origin``, so
    the submission runs from an empty directory.

    Raises:
        RuntimeError: If the empty directory still resolves to a git repo.
    """
    import xm_cloud
    from xmanager import xm
    from xmanager.xm_local import executables

    exe = executables.GoogleContainerRegistryImage(name=executable_name, image_path=image_path)
    req_kw: dict[str, Any] = {"cpu": 0.1, "ram": 64 * xm.MiB} | (
        {"replicas": replicas} if replicas != 1 else {}
    )
    ex = xm_cloud.KubernetesJobExecutor(requirements=xm.JobRequirements(**req_kw))
    settings = xm_cloud.WorkUnitSettings(
        scheduling_constraints=xm_cloud.SchedulingConstraints(queue_name=DEFAULT_QUEUE_NAME)
    )
    study = xm_cloud.study(job=build_job(exe, ex), study_config=cfg, settings=settings)
    with tempfile.TemporaryDirectory() as non_repo_dir, contextlib.chdir(non_repo_dir):
        _assert_outside_git_repo()
        with xm_cloud.create_experiment(experiment_title=title) as experiment:
            experiment.add_and_wait(study)
            return int(experiment.id)


def _submit_study(
    title: str,
    params: Sequence[Any],
    budget: int,
    parallel: int,
    build_job: Callable[[Any, Any], Any],
) -> int:
    from xmanager_cloud.experiment_state_server.proto import study_pb2

    cfg = study_pb2.StudyConfig(
        parameters=list(params),
        metrics=[study_pb2.MetricSpec(metric_id="loss", goal=study_pb2.MetricSpec.MINIMIZE)],
        max_trial_budget=budget,
        max_parallel_trials=parallel,
        algorithm="RANDOM_SEARCH",
    )
    return submit_study_config(title, cfg, build_job)


def verify_s1_3_budget_parallel_and_placeholders(ctx: str, grpc_endpoint: str) -> None:
    """Verifies S1.3 main budget-5/parallel-2 study, placeholder routing, and quiet completion."""
    import xm_cloud
    from xmanager import xm
    from xmanager_cloud.experiment_state_server import experiment_state_api
    from xmanager_cloud.experiment_state_server.proto import study_pb2 as sp

    logger.info("=== [S1.3a] Budget-5 / parallel-2 study & placeholder injection ===")
    params = [
        sp.ParameterSpec(
            parameter_id="lr",
            double_value_spec=sp.DoubleValueSpec(min_value=1e-4, max_value=1e-1),
            scale_type=sp.ParameterSpec.LOG,
        ),
        sp.ParameterSpec(
            parameter_id="bs", discrete_value_spec=sp.DiscreteValueSpec(values=[16.0, 32.0])
        ),
    ]
    cmd = (
        f"echo lr={xm_cloud.param('lr')} bs={xm_cloud.param('bs')} "
        f"keep={PRESERVED_NON_TRIAL_TOKEN}; sleep 2; {log_loss_command()}"
    )
    ev = f"echo eval={xm_cloud.param('bs')}; sleep 1"
    xid = _submit_study(
        "hpo-s1-3-budget5-parallel2",
        params,
        5,
        2,
        lambda exe, ex: xm.JobGroup(
            worker=xm.Job(executable=exe, executor=ex, args=["sh", "-c", cmd]),
            eval=xm.Job(executable=exe, executor=ex, args=["sh", "-c", ev]),
        ),
    )
    with experiment_state_api.ExperimentStateGRpcApi(endpoint=grpc_endpoint) as ess:
        exp, wus = _wait_finalized(ess, xid, max_parallel=2)
        assert_study_finalized(exp)
        assert_all_work_units_completed(wus)
        jobsets = list_study_jobsets(ctx, xid)
        assert_distinct_trials_and_jobsets(wus, jobsets, 5)
        p_map = {work_unit_id_from_name(wu.name): extract_work_unit_params(wu) for wu in wus}
        for js in jobsets:
            wid = str(
                js.get("metadata", {}).get("labels", {}).get("xmc.google.com/work-unit-id", "")
            )
            assert_jobset_placeholder_injection(js, p_map[wid], PRESERVED_NON_TRIAL_TOKEN)
        trials = read_vizier_trials(ctx, xid)
        assert_vizier_trials_reported(trials, 5, "loss", expected_value=TRIAL_LOSS)

        log_args = ("logs", "deploy/xmc-study-controller")
        before = count_study_reconcile_activity(_kubectl(ctx, *log_args).stdout, xid)
        time.sleep(POST_FINALIZATION_OBSERVE_SECONDS)
        assert_distinct_trials_and_jobsets(
            _list_all_work_units(ess, xid), list_study_jobsets(ctx, xid), 5
        )
        if len(read_vizier_trials(ctx, xid)) != 5:
            raise AssertionError(f"Expected 5 Vizier trials after quiet window for study {xid}")
        after = count_study_reconcile_activity(_kubectl(ctx, *log_args).stdout, xid)
        if after > before:
            raise AssertionError(f"Study {xid} kept ticking: before={before}, after={after}")
        assert_no_pending_redis_tick(ctx, xid)


def verify_s1_3_append_mode(ctx: str, grpc_endpoint: str) -> None:
    """Verifies single-job sorted ``--<id>=<val>`` primary append mode and no env injection."""
    from xmanager import xm
    from xmanager_cloud.experiment_state_server import experiment_state_api
    from xmanager_cloud.experiment_state_server.proto import study_pb2 as sp

    logger.info("=== [S1.3b] Single-job primary append mode & lexicographical ordering ===")
    params = [
        sp.ParameterSpec(
            parameter_id="zebra",
            categorical_value_spec=sp.CategoricalValueSpec(values=["sgd", "adam"]),
        ),
        sp.ParameterSpec(
            parameter_id="alpha", discrete_value_spec=sp.DiscreteValueSpec(values=[16.0, 32.0])
        ),
    ]
    cmd = f'echo "$@"; {log_loss_command()}'
    xid = _submit_study(
        "hpo-s1-3-append-mode",
        params,
        1,
        1,
        lambda exe, ex: xm.Job(executable=exe, executor=ex, args=["sh", "-c", cmd, "--"]),
    )
    with experiment_state_api.ExperimentStateGRpcApi(endpoint=grpc_endpoint) as ess:
        exp, wus = _wait_finalized(ess, xid, max_parallel=1, timeout=180.0)
        assert_study_finalized(exp)
        assert_all_work_units_completed(wus)
        jobsets = list_study_jobsets(ctx, xid)
        assert_distinct_trials_and_jobsets(wus, jobsets, 1)
        assert_jobset_append_injection(jobsets[0], extract_work_unit_params(wus[0]))
        trials = read_vizier_trials(ctx, xid)
        assert_vizier_trials_reported(trials, 1, "loss", expected_value=TRIAL_LOSS)


def verify_s1_3_last_child_race(ctx: str, grpc_endpoint: str) -> None:
    """Verifies durable ``study_finalization_pending`` recovery across controller downtime."""
    import xm_cloud
    from xmanager import xm
    from xmanager_cloud.experiment_state_server import experiment_state_api
    from xmanager_cloud.experiment_state_server.proto import study_pb2 as sp

    logger.info("=== [S1.3c] Last-child race durable finalization recovery ===")
    params = [
        sp.ParameterSpec(
            parameter_id="lr", double_value_spec=sp.DoubleValueSpec(min_value=1e-3, max_value=1e-2)
        )
    ]
    cmd = f"echo lr={xm_cloud.param('lr')}; sleep 8; {log_loss_command()}"
    xid = _submit_study(
        "hpo-s1-3-last-child-race",
        params,
        1,
        1,
        lambda exe, ex: xm.Job(executable=exe, executor=ex, args=["sh", "-c", cmd]),
    )
    with experiment_state_api.ExperimentStateGRpcApi(endpoint=grpc_endpoint) as ess:

        def _launched_active() -> bool | None:
            exp = _get_exp(ess, xid)
            st = exp.status
            if st.launch_state == LAUNCH_STATE_COMPLETED and st.active_state == ACTIVE_STATE_ACTIVE:
                return True
            if is_study_finalized(exp):
                raise AssertionError(f"Study {xid} finalized before controller scale-down window")
            return None

        poll_until(_launched_active, f"study {xid} launch completed", 90.0, 1.0)
        try:
            _kubectl(ctx, "scale", "deployment/xmc-study-controller", "--replicas=0")
            pod_args = ("get", "pods", "-l", "app=xmc-study-controller", "-o", "name")
            poll_until(
                lambda: None if _kubectl(ctx, *pod_args).stdout.strip() else True,
                "scale 0",
                60.0,
                1.0,
            )
            poll_until(
                lambda: (
                    True if is_study_inactive_pending_finalization(_get_exp(ess, xid)) else None
                ),
                f"study {xid} INACTIVE with pending finalization",
                120.0,
                2.0,
            )
        finally:
            _kubectl(ctx, "scale", "deployment/xmc-study-controller", "--replicas=1")
            _kubectl(
                ctx,
                "rollout",
                "status",
                "deployment/xmc-study-controller",
                "--timeout=180s",
                timeout=190.0,
            )

        exp, wus = _wait_finalized(ess, xid, max_parallel=1, timeout=120.0)
        assert_study_finalized(exp)
        assert_all_work_units_completed(wus)
        assert_distinct_trials_and_jobsets(wus, list_study_jobsets(ctx, xid), 1)
        trials = read_vizier_trials(ctx, xid)
        assert_vizier_trials_reported(trials, 1, "loss", expected_value=TRIAL_LOSS)
        assert_no_pending_redis_tick(ctx, xid)


def run_s1_3_scenarios(ctx: str, grpc_endpoint: str) -> None:
    """Runs all S1.3 walking-skeleton scenarios against the active KinD cluster."""
    verify_s1_3_budget_parallel_and_placeholders(ctx, grpc_endpoint)
    verify_s1_3_append_mode(ctx, grpc_endpoint)
    verify_s1_3_last_child_race(ctx, grpc_endpoint)

# HPO RL Chain Example (Prototype)

This example launches a hyperparameter optimization **study** whose trials each run a three-job chain modeled on an RL post-training pipeline. It shows three things end to end:

- One trial parameter reaches several jobs under different flag names through `${trial.<parameter_id>}` placeholders.
- The jobs of a trial hand data to each other: `sft` writes a checkpoint that `trainer` and `rollout` read.
- The trainer reports a `reward` metric, and the study controller feeds it back to Vizier as the trial's objective.

> [!WARNING]
> This is a prototype. The `reward` is a deterministic function of the parameters, not a real training run. PostgreSQL and Spanner both work; on Spanner, `StudyConfig.trial_template` is stored as unknown fields until the proto bundle is updated, but it round-trips through `GetExperiment`.

## What the Study Runs

| Parameter | Type | Search space |
| :--- | :--- | :--- |
| `lr` | `DOUBLE`, log scale | 1e-5 to 1e-3 |
| `max_len` | `DISCRETE` | 512, 1024, 2048 |
| `temperature` | `DOUBLE` | 0.5 to 1.2 |

The study uses `RANDOM_SEARCH` with `max_trial_budget=4` and `max_parallel_trials=2`, and maximizes `reward`. Every trial is one JobSet work unit whose jobs run the steps of [chain_steps.py](chain_steps.py) with the standard library of a public Python image. The launcher passes the file's source to `python3 -c`, so no image needs to be built.

1. `sft` gets `--max_len=${trial.max_len}` and writes `gs://<bucket>/hpo-rl-chain/<xid>/<work unit>/<execution>/checkpoint.json`: the trial identity and flags with a SHA-256 of them.
2. `trainer` starts after `sft` completes and gets `--learning_rate=${trial.lr} --max_response_length=${trial.max_len} --temperature=${trial.temperature}`. It reads and verifies the checkpoint, computes `reward = 1 - (log10(lr) + 4)^2 / 4 - (temperature - 0.8)^2 + max_len / 4096`, and posts it at steps 1 to 3 (the last step holds the final value) to the XMC ingestion gateway.
3. `rollout` starts after `sft` completes and gets `--max_model_len=${trial.max_len} --temperature=${trial.temperature}`. It reads and verifies the checkpoint.

`trainer` and `rollout` log the checkpoint content and hash and fail (exit `1`) when the checkpoint is missing, corrupt, or belongs to another trial. The checkpoint path comes from the `XMC_EXPERIMENT_ID`, `XMC_WORK_UNIT_ID` and `XMC_EXECUTION_ID` variables that XMC injects, so every trial execution gets its own object.

## How a Trial Flows

1. [launch.py](launch.py) creates a `STUDY` experiment whose `study_config.trial_template` holds the JobSet above. ESS rejects the study if a placeholder names an unknown parameter, if a parameter is never referenced, or if a placeholder appears outside `args_list`.
2. The study controller asks Vizier for trials and batch-creates one work unit per trial with the template and the trial's `parameters`.
3. The actuator substitutes the values when it builds the trial's JobSet. Integral values render without a fractional part, for example `--max_model_len=1024`. The stored work unit keeps the template.
4. When a trial work unit completes, the controller reads its latest `reward` from ClickHouse and sends it to Vizier as the final measurement. It waits up to 2 minutes for the metric to be ingested; a trial without one, or whose work unit failed, is completed as infeasible with the reason.
5. When all 4 trials have an outcome, the controller marks the Vizier study and the XMC study completed.

## Prerequisites

1. An XMC deployment with the `hpo`, `vizier`, `clickhouse` and `ingestion-gateway` components active, running an `xmc-cmp-hpo` release that includes the study controller's ClickHouse read access (see the [`hpo` component](../../deploy/profiles/stable-2026b/components/hpo/README.md)).
2. A Cloud Storage bucket for the checkpoints that the trial pods can read and write. The pods run as the queue namespace's `default` Kubernetes service account, so grant the Workload Identity principal of that account access to the bucket, for example for the `cpu-queue` namespace:

   ```bash
   gcloud storage buckets add-iam-policy-binding gs://<bucket> \
     --role=roles/storage.objectUser \
     --member="principal://iam.googleapis.com/projects/<project-number>/locations/global/workloadIdentityPools/<project-id>.svc.id.goog/subject/ns/cpu-queue/sa/default"
   ```

   The node pools must run the GKE metadata server (Workload Identity), and the pods need egress to `storage.googleapis.com`.
3. A virtual environment with the compiled XMC protos:

   ```bash
   python3 ../../deploy/cli/install_xmanager.py --venv .venv --requirements requirements.txt
   source .venv/bin/activate
   ```

4. Authentication: with `.venv` activated, run `xmanager login`. See [Authentication and Experiment Access](../../docs/authentication.md).

> [!NOTE]
> The ingestion gateway's `NetworkPolicy` admits only pods labelled `xmc.google.com/metrics-client=true` in its own namespace. On clusters that enforce network policies, trial pods in a queue namespace cannot reach it, as for the other metrics examples.

## Running the Example

```bash
python3 launch.py --queue=<your-queue> --checkpoint_bucket=<bucket>
```

Flags:

- `--checkpoint_bucket` (default `$CHECKPOINT_BUCKET`, required): bucket for the per-trial checkpoints.
- `--gateway_url` (default `$XMC_GATEWAY_URL` or `http://ingestion-gateway-service.xmc.svc.cluster.local:8080/api/v1/metrics`): ingestion gateway endpoint the trainer reports to.
- `--experiment_title` (default `HPO RL chain example`): title of the study in XMC.
- `--queue` (default `$QUEUE_NAME` or `cpu-queue`): Kueue queue for every trial job.
- `--image` (default `python:3.12-slim`): public image of the trial jobs.
- `--max_trial_budget` (default `4`) and `--max_parallel_trials` (default `2`).

Open the study in the XMC UI: 2 trial work units start, then 2 more as the first ones finish. The logs show the handoff and the reward, for example `sft wrote gs://<bucket>/hpo-rl-chain/6010/1/1/checkpoint.json sha256=…`, `rollout read … sha256=…`, and `trainer … reported reward=1.183421`. The Vizier trials hold the same `reward` as their final measurement.

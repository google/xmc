# HPO RL Chain Example (Prototype)

This example launches a hyperparameter optimization **study** whose trials each run a three-job chain modeled on an RL post-training pipeline. It shows how one trial parameter reaches several jobs under different flag names through `${trial.<parameter_id>}` placeholders.

> [!WARNING]
> This is a prototype. The trial loop reports a placeholder objective value of `0` for every completed trial, so the search does not learn from results yet. PostgreSQL and Spanner both work; on Spanner, `StudyConfig.trial_template` is stored as unknown fields until the proto bundle is updated, but it round-trips through `GetExperiment`.

## What the Study Runs

| Parameter | Type | Search space |
| :--- | :--- | :--- |
| `lr` | `DOUBLE`, log scale | 1e-5 to 1e-3 |
| `max_len` | `DISCRETE` | 512, 1024, 2048 |
| `temperature` | `DOUBLE` | 0.5 to 1.2 |

The study uses `RANDOM_SEARCH` with `max_trial_budget=4` and `max_parallel_trials=2`. Every trial is one JobSet work unit:

1. `sft` prints `sft done` and exits.
2. `trainer` starts after `sft` completes and gets `--learning_rate=${trial.lr} --max_response_length=${trial.max_len}`.
3. `rollout` starts after `sft` completes and gets `--max_model_len=${trial.max_len} --temperature=${trial.temperature}`.

`trainer` and `rollout` print the arguments they received. All jobs exit `0`, so the default success policy completes the trial. The jobs share no volume.

## How the Placeholders Are Resolved

1. [launch.py](launch.py) creates a `STUDY` experiment whose `study_config.trial_template` holds the JobSet above. ESS rejects the study if a placeholder names an unknown parameter, if a parameter is never referenced, or if a placeholder appears outside `args_list`.
2. The study controller asks Vizier for trials and batch-creates one work unit per trial with the template and the trial's `parameters`.
3. The actuator substitutes the values when it builds the trial's JobSet. Integral values render without a fractional part, for example `--max_model_len=1024`. The stored work unit keeps the template.
4. When a trial work unit ends, the controller completes the Vizier trial. When all 4 trials have ended, it completes the study.

## Prerequisites

1. An XMC deployment with the `hpo`, `vizier` and `clickhouse` components active.
2. A virtual environment with the compiled XMC protos:

   ```bash
   python3 ../../deploy/cli/install_xmanager.py --venv .venv --requirements requirements.txt
   source .venv/bin/activate
   ```

3. Authentication: with `.venv` activated, run `xmanager login`. See [Authentication and Experiment Access](../../docs/authentication.md).

## Running the Example

```bash
python3 launch.py --queue=<your-queue>
```

Flags:

- `--experiment_title` (default `HPO RL chain example`): title of the study in XMC.
- `--queue` (default `$QUEUE_NAME` or `cpu-queue`): Kueue queue for every trial job.
- `--image` (default `python:3.12-slim`): public image of the trial jobs.
- `--max_trial_budget` (default `4`) and `--max_parallel_trials` (default `2`).

Open the study in the XMC UI: 2 trial work units start, then 2 more as the first ones finish. The `trainer` and `rollout` logs show the substituted values, for example `received --max_model_len=1024 --temperature=0.83`.

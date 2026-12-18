# `xmanager-cloud`: XManager on Cloud Python Package

> [!NOTE]
> `xmanager-cloud` ships the full `xm_cloud` experiment launcher (`xm_cloud.create_experiment`,
> `xm_cloud.KubernetesJobExecutor`, `experiment.add(xm_cloud.study(...))`), the `xmanager_cloud`
> gRPC client & protos, the bundled `xdash` SDK, and the `xmc` CLI, depending on
> `xmanager>=0.9.0rc1`. Legacy `from xmanager import xm_cloud` imports continue to work via the
> compatibility shim in `xmanager>=0.9.0rc1` (with a `DeprecationWarning`).

## Contents

| Top-level module | Source | Contents |
| :--- | :--- | :--- |
| `xmanager_cloud` | [`src/xmanager_cloud/`](src/xmanager_cloud/) plus protos compiled at build time | `experiment_state_server.experiment_state_api` gRPC client & auth, plus `experiment_state_server.proto`, `xid_service.proto`, and `dashboard_service.proto` generated `*_pb2` / `*_pb2_grpc` modules |
| `xm_cloud` | [`src/xm_cloud/`](src/xm_cloud/) | Full `xm_cloud` experiment & work-unit launcher (`create_experiment`, `KubernetesJobExecutor`, `WorkUnitSettings`, `xm_cloud.packaging.router`), `xm_cloud.artifact` CRUD helpers, dashboard wrappers (`xm_cloud.dashboard`: `Plot`, `Chart`, `Dashboard`), code/launch-script snapshotting (`xm_cloud.snapshot_code`), HPO study wrapper & PyVizier translator (`xm_cloud.study` / `xm_cloud.Study` / `xm_cloud.param`, optional `xmanager-cloud[vizier]` extra), and the `xmc` console script ([Command-line interface](#command-line-interface)) |
| `xdash` | [`sdks/python/xdash/`](../xdash/), copied at build time | Dashboard SDK and the `xdash` console script ([README](../xdash/README.md)) |

The generated modules keep the import paths that `install_xmanager.py` and the examples use
today, for example `xmanager_cloud.experiment_state_server.proto.api_pb2`.

## Launching a hyperparameter optimization study

Install the optional `[vizier]` extra (`pip install "xmanager-cloud[vizier]"`) to define search
spaces with OSS PyVizier (`vizier.pyvizier`), then pass an `xm.Job` or `xm.JobGroup` together with
the study definition to `xm_cloud.study(...)`:

```python
from vizier import pyvizier as vz
from xmanager import xm
import xm_cloud

problem = vz.ProblemStatement()
problem.search_space.root.add_float_param("learning_rate", 1e-4, 1e-1, scale_type=vz.ScaleType.LOG)
problem.search_space.root.add_categorical_param("optimizer", ["adam", "sgd"])
problem.metric_information.append(
    vz.MetricInformation(name="accuracy", goal=vz.ObjectiveMetricGoal.MAXIMIZE)
)

with xm_cloud.create_experiment(experiment_title="resnet-hpo") as experiment:
    [executable] = experiment.package(
        [
            xm.container(
                image_path="gcr.io/my-project/trainer:latest",
                executor_spec=xm_cloud.KubernetesJobExecutor.Spec(),
            )
        ]
    )
    job = xm.Job(
        executable=executable,
        executor=xm_cloud.KubernetesJobExecutor(
            requirements=xm.JobRequirements(cpu=4, ram=16 * xm.GiB),
        ),
        args={"epochs": 20},
    )
    experiment.add(
        xm_cloud.study(
            job,
            problem,
            max_trial_budget=32,
            num_parallel_work_units=4,
            algorithm="RANDOM_SEARCH",
            settings=xm_cloud.WorkUnitSettings(priority=xm_cloud.Priority.HIGH),
        )
    )
```

In a single-job template with no `${trial.<parameter_id>}` placeholders, each trial receives its
sampled parameters automatically as appended `--<parameter_id>=<value>` flags. For custom argument
wiring or multi-job `xm.JobGroup` templates (where explicit routing is required), reference every
declared parameter with `xm_cloud.param("<parameter_id>")` (which formats
`"${trial.<parameter_id>}"`):

```python
trial_group = xm.JobGroup(
    trainer=xm.Job(
        executable=trainer_executable,
        executor=trainer_executor,
        args={
            "learning_rate": xm_cloud.param("learning_rate"),
            "optimizer": xm_cloud.param("optimizer"),
        },
    ),
    evaluator=xm.Job(
        executable=eval_executable,
        executor=eval_executor,
        args={"optimizer": xm_cloud.param("optimizer")},
    ),
)
experiment.add(
    xm_cloud.study(
        trial_group,
        problem,
        max_trial_budget=32,
        num_parallel_work_units=4,
        algorithm="RANDOM_SEARCH",
    )
)
```

See [STUDY Experiments](../../../cmd/experiment_state_server/README.md#study-experiments) for the
full Experiment State Server validation rules on `StudyConfig` and `TrialTemplate`.

## Command-line interface

The `xmc` console script works without `xmanager` (`login` and `logout` use only the standard library; `launch` lazily loads `absl.app` for Python scripts and invokes `bazel run` for Bazel targets; `list`, `stop`, and `restart` lazily load the bundled `experiment_state_server` gRPC client):

| Command | Purpose |
| :--- | :--- |
| `xmc launch [--xm_bazel_command CMD] <script_or_target> [args ...]` | Launches an experiment from a Python launch script (`absl.app.run`) or a Bazel binary target (`bazel run`) |
| `xmc login [--no-browser] [--timeout SECONDS] [--status \| --print-token]` | Signs in to an XMC deployment (XMC `>= 0.16.0`) with a browser-based PKCE flow and caches the token |
| `xmc logout [--all]` | Removes the cached token for the current deployment, or for every deployment with `--all` |
| `xmc list [--strongly-consistent] [--filter-query EXPR] [--page-size N] [--timeout SECONDS]` | Lists experiments from the configured XMC deployment |
| `xmc stop <experiment_id> [--timeout SECONDS]` | Stops all work units of an XMC experiment via `BatchStopWorkUnits` |
| `xmc restart <experiment_id> [--timeout SECONDS]` | Restarts all work units of an XMC experiment via `BatchRestartWorkUnits` |

`list`, `stop`, and `restart` connect to `XMANAGER_ENDPOINT` and authenticate with `XMC_AUTH_TOKEN`, a cached `xmc login` token for that deployment, or IAP (`IAP_CLIENT_ID` + `XMC_CLIENT_SA`; see [Authentication & Experiment Access](../../../docs/authentication.md)).

`login` and `logout` find the deployment from `XMANAGER_ENDPOINT`, `XMC_API_URL`, `XMANAGER_UI_URL`, or
`XMC_DOMAIN`, and use the credentials file `$XMC_CREDENTIALS_FILE` or
`$XDG_CONFIG_HOME/xmc/credentials.json` (default `~/.config/xmc/credentials.json`), the same
file that `xmanager login` writes. Tokens are keyed by deployment origin, normalized the way
`xdash` and the examples look them up (for example, `grpc.api.<domain>` and `https://<domain>:443`
both map to `https://<domain>`). `xmanager login` in `xmanager` 0.8.x skips some of these
normalizations, so for such inputs a token cached by one CLI may not be found by the other.
Run `xmc <command> --help` for details, and see
[CLI Login](../../../docs/design/gateway.md#3-cli-login-browser-loopback) for how the XMC backend
issues CLI tokens.

## Building

```bash
python3 -m pip install build
python3 -m build --outdir sdks/python/xmanager-cloud/dist sdks/python/xmanager-cloud
```

The build compiles
[`api/protos/{experiment,xid,dashboard}`](../../../api/protos/) with `grpcio-tools==1.70.0` and
`protobuf==5.29.6`, pinned in `[build-system] requires`. Generated code refuses to load on a
protobuf runtime older than the `protoc` that produced it, so building at the floor keeps the
package usable on every runtime in the supported `protobuf>=5.29.6,<7.0.0` range.

The sdist is self-contained: [`setup.py`](setup.py) copies the `.proto` files and the `xdash`
sources into a `_staged/` directory, so it builds outside this repository. Build it from source
explicitly with:

```bash
pip install --no-binary xmanager-cloud sdks/python/xmanager-cloud/dist/xmanager_cloud-*.tar.gz
```

`grpcio-tools==1.70.0` publishes no Python 3.14 wheel, so building from the sdist on Python 3.14
compiles `grpcio-tools` from source. The wheel is pure Python and installs on every supported
version.

## Compatibility with legacy `xmanager`

`xmanager` releases before `0.9.0rc1` (notably `0.8.5.post1`) can bundle their own
`xmanager_cloud` protos and `xdash`.
Loading both copies registers the `cloud.xmanager.v1` descriptors twice and crashes the process,
so importing `xmanager_cloud` with such a release installed raises an `ImportError` (provided
`xmanager-cloud` was installed last; a legacy `xmanager` installed afterwards overwrites the
check). Both
distributions own the same files, so upgrading `xmanager` deletes them; reinstall
`xmanager-cloud` afterwards:

```bash
pip install -U "xmanager>=0.9.0rc1"
pip install --force-reinstall --no-deps xmanager-cloud
```

Installing `xmanager-cloud` pulls `xmanager>=0.9.0rc1` automatically (PEP 440 opts `xmanager` into pre-release resolution without global `--pre`).

## Testing

- `bazel test //sdks/python/xmanager-cloud/...` covers the build staging, smoke-check
  tooling, `xm_cloud._study`, and `xm_cloud.cli` unit tests.
- [`xmanager-cloud-package.yml`](../../../.github/workflows/xmanager-cloud-package.yml) builds the
  wheel and sdist, installs each into clean virtualenvs on Python 3.11–3.14 against the
  protobuf floor (`5.29.6`) and the latest `<7` release (resolving `xmanager>=0.9.0rc1`), then runs
  [`install_smoke_check.py`](install_smoke_check.py), `xmc --help`, and the `xmanager_cloud`,
  `xm_cloud`, `xm_cloud.packaging`, and `xm_cloud.cli` unit tests against the installed package. The
  sdist is not installed on Python 3.14 (see [Building](#building)).

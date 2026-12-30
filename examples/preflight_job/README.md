# Pre-flight Check Example

This example provides a sample JAX training workload (`workload/train.py`) and a minimal direct-mode XMC launcher (`launch.py`) as the foundation for pre-flight validation before submitting jobs to a production Kueue queue.

## Overview

- **`workload/train.py`**: A single JAX training program that runs unchanged on dedicated TPUs or CPU, supporting step capping (`XMC_PREFLIGHT_MAX_STEPS`), 1D data-parallel batch sharding (`--shard-batch`), platform verification (`--expect-platform`), graceful `SIGTERM` exit (`143`), and failure/hang simulation flags.
- **`launch.py`**: Direct-mode XMC launcher that creates an experiment and submits a production `WorkUnit`. By default it runs `workload/train.py` inline so CPU runs work without building a custom container image; pass `--no-inline-workload` to execute `/app/train.py` from a built image.

## Prerequisites & Setup

Create a virtual environment, install launcher dependencies and local XMC protos, and authenticate (see [Authentication and Experiment Access](../../docs/authentication.md)):

```bash
python3 ../../deploy/cli/install_xmanager.py --venv .venv --requirements requirements.txt
source .venv/bin/activate
xmanager login
```

Set `XMC_DOMAIN` (or `XMANAGER_ENDPOINT`) and `QUEUE_NAME` in your shell or `.env` as needed.

## Direct Launch Usage

### CPU Run (Inline Workload, Default Public Image)

```bash
python3 launch.py \
  --queue=cpu-queue \
  --steps=5 \
  --expect-platform=cpu
```

### Direct TPU Run (Custom Workload Image)

```bash
python3 launch.py \
  --queue=tpu-queue \
  --image="us-docker.pkg.dev/<project>/<repo>/preflight-jax:0.12.1" \
  --no-inline-workload \
  --tpu-type=tpu-v6e-slice \
  --tpu-topology=2x2 \
  --tpu-slices=1 \
  --shard-batch \
  --expect-platform=tpu
```

Pass `--service-account=<ksa-name>` when pods need a specific Kubernetes Service Account.

## Building the Workload Container Image

The default public image (`us-docker.pkg.dev/cloud-tpu-v2-images/cloud-pathways/colocated_python_sidecar:jax-0.12.1`) bundles JAX 0.12.1 on Python 3.12 for CPU runs, but does not include `libtpu`. For direct TPU runs, build and push the image from `workload/Dockerfile`:

```bash
docker build -t "us-docker.pkg.dev/<project>/<repo>/preflight-jax:0.12.1" workload/
docker push "us-docker.pkg.dev/<project>/<repo>/preflight-jax:0.12.1"
```

- `workload/Dockerfile` uses `python:3.12-slim` (`jax==0.12.1` requires Python >= 3.12) and installs `jax[tpu]==0.12.1` so `libtpu` is available on TPU hosts instead of falling back silently to CPU (`--expect-platform=tpu` enforces this).
- When running against a shared Pathways service (see [Pathways JobSet example](../pathways_job/README.md)), keep the pinned `jax[tpu]` version in `workload/requirements.txt` matched to the target Pathways service image tag.

## Running Unit Tests

From `examples/preflight_job/`:

```bash
python3 -m unittest discover -s . -p '*_test.py' -v
```

From the repository root:

```bash
python3 -m unittest discover -s examples/preflight_job -p '*_test.py' -v
bazel test //examples/preflight_job/workload:train_test
```

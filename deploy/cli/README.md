# XManager CLI

## Introduction

[XManager CLI](https://github.com/google-deepmind/xmanager) is a Python library for interacting with XManager on Cloud (`xm_cloud`) and other XManager execution backends.

The `xmanager-cloud` package (`sdks/python/xmanager-cloud`) provides the `xm_cloud` launcher, `xmc` CLI, `xdash`, and compiled gRPC proto bindings (`xmanager_cloud.experiment_state_server.proto.*`, `xmanager_cloud.xid_service.proto.*`, and `xmanager_cloud.dashboard_service.proto.*`), alongside `xmanager>=0.9.0rc1` from PyPI.

---

## Installation

### Recommended: Automated Local SDK Setup (`install_xmanager.py`)

Use [`install_xmanager.py`](install_xmanager.py) to set up a virtual environment, install optional `requirements.txt` files, install `xmanager>=0.9.0rc1` from PyPI and the local `sdks/python/xmanager-cloud` package (compiling fresh local `.proto` definitions from [`api/protos`](../../api/protos)), and install local `sdks/python/xdash` and `sdks/python/xmc` in editable mode, then verify SDK provenance and imports.

It automates:
1. Creating a Python virtual environment (default: `./venv`).
2. Upgrading `pip`, installing any `-r` / `--requirements` files, and installing `xmanager>=0.9.0rc1`, local `sdks/python/xmanager-cloud` (which compiles fresh protos from `api/protos` via `setup.py`), and XMC client runtime dependencies.
3. Purging the staged `site-packages/xdash` copy and installing local repository SDKs `sdks/python/xdash` and `sdks/python/xmc` in editable mode (`pip install --no-deps -e`).
4. Verifying SDK provenance (`xdash` and `xmc` resolve from `sdks/python/<sdk>`).
5. Verifying that `xmanager`, `xm_cloud`, `xmanager.xm_cloud`, `xdash`, `xdash.auth`, and the compiled XMC gRPC proto modules import cleanly.

#### Prerequisites
- **Python 3** (with `venv` and `pip`)

#### Basic Usage

From the root of your local clone of the `xmc` repository:
```bash
python3 deploy/cli/install_xmanager.py
```

#### Options

```bash
python3 deploy/cli/install_xmanager.py [options]

Options:
  --venv <path>                  Target directory for the Python virtual environment
                                 (default: ./venv, or VENV_DIR environment variable)
  --xmanager-version <spec>      Optional xmanager version (e.g. 0.9.0rc1), specifier
                                 (e.g. '>=0.9.0rc1'), or full PEP 508 requirement
                                 (e.g. 'xmanager @ git+https://github.com/google-deepmind/xmanager@main')
                                 (default: XMANAGER_VERSION env var, or xmanager>=0.9.0rc1)
  -r, --requirements <path>      Optional requirements file to install before applying
                                 xmanager and runtime dependency pins (repeatable)
  -h, --help                     Show usage information
```

#### Example: Pinning a Specific Version or Requirements File
```bash
python3 deploy/cli/install_xmanager.py --venv ./my_env --xmanager-version 0.9.0rc1 --requirements requirements.txt
```

### Direct `pip` Installation (Without Local Proto Overlay)

If you do not need unreleased local `.proto` changes from `api/protos`, you can also install `xmanager` directly from PyPI:

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install --upgrade pip
pip install "xmanager>=0.8.5.post1,<0.9.0"
```

### Verification
You can verify the installation is working correctly by checking imports:
```bash
python3 -c "import xmanager.xm_cloud; import xmanager_cloud.experiment_state_server.experiment_state_api; import xdash; import xdash.auth; print('Verified!')"
```

#### Troubleshooting: `<sdk> resolved to ..., expected under sdks/python/<sdk>`
Another installed distribution ships a top-level package with the same name as a local SDK, and Python loads that copy instead of the repository checkout. Find the owner with `pip show -f xmanager | grep <sdk>/`, then re-run `install_xmanager.py`. If the error persists, the shadowing copy is not handled by the script's cleanup step; remove it from `site-packages` manually and report the offending distribution.

---

## Authentication

Interactive users should authenticate as themselves with `xmanager login` ([google/xmc#1309](https://github.com/google/xmc/issues/1309), requires XMC `>= 0.16.0`). This replaces the shared `XMC_CLIENT_SA` service account:

```bash
xmanager login   # Reads XMANAGER_ENDPOINT, XMC_API_URL, XMANAGER_UI_URL, or XMC_DOMAIN from the environment.
```

`xmanager login` caches your token in `$XMC_CREDENTIALS_FILE` or `$XDG_CONFIG_HOME/xmc/credentials.json` (default `~/.config/xmc/credentials.json`), and the XManager CLI loads it automatically as a Bearer token and reads your email from it. Over SSH or on a headless machine, `xmanager login` falls back to a copy-and-paste flow on its own (or pass `--no-browser`). Tokens last 12 hours by default. Run `xmanager login --status` to check yours and `xmanager logout` to remove the cached token.

For CI service accounts (`XMC_CLIENT_SA`) and for sharing experiments through ACLs, see [Authentication and Experiment Access](../../docs/authentication.md).

---

## Launching Experiments

The directory includes a toy experiment launcher `launch.py` to test and interact with XManager on Cloud (XMC).

### 1. Configure the Environment Variables
Before running the launcher, create a `.env` file in the root of the `xmc` repository by copying the example template:

```bash
cp ../../.env.example ../../.env
```

Open the newly created `../../.env` file and customize it with your specific details (such as your `PROJECT_ID`, `IAP_CLIENT_ID`, and domain endpoints).

### 2. Run the Launcher
With the Python virtual environment active, the `.env` file configured, and signed in via `xmanager login` (see [Authentication](#authentication)), execute the `launch.py` script:

```bash
python3 launch.py
```

`launch.py` automatically uses `python-dotenv` to locate the `.env` file in parent directories, load the variables, and start the experiment without needing manual prompt input.

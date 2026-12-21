---
name: XMC Cleanup Environment
description: Guides the agent through tearing down an XMC environment deployed via Cluster Toolkit (gcluster) safely.
---

# Cleanup XMC Environment Workflow

This skill guides you through destroying an XManager on Cloud (XMC) environment that was deployed using the Cluster Toolkit v2, verifying that all cloud resources are cleaned up to avoid leakages/costs.

> [!IMPORTANT]
> All execution steps in this skill MUST strictly adhere to the policy rules defined in [Skills & Automation Guidelines](../../rules/skills_and_automation.md) and [Core Engineering Standards](../../rules/core_engineering.md).

> [!WARNING]
> **DESTRUCTIVE WORKFLOW**: This cleanup workflow is intended for developer environments. It will **permanently delete** all deployed cloud resources, including GKE clusters, VPC networks, and **all Cloud Spanner databases and backups**. Data recovery is not possible.

## 1. Prerequisites & Context Check

Before starting the teardown, verify you are operating on the correct environment:

1.  **Context Check & Spanner Warning**: 
    *   **Always explicitly confirm** with the user before starting. Use the `ask_question` tool to ask the user to confirm: *"Are you sure you want to clean up the environment '<environment_name>'? **This will permanently delete the GKE cluster and the Cloud Spanner instance, including all databases and all backups.**"*
2.  **Formulate & Present a Cleanup Plan**:
    *   Check for the deployment directory in the current working directory under `./ctk-out/` (e.g., `./ctk-out/my-dev`).
        > [!IMPORTANT]
        > **Strict Path Lock Policy**: You must **only** look for the `ctk-out/` folder in the immediate working directory. Refer to [Skills & Automation Guidelines](../../rules/skills_and_automation.md#5-helper-tool-execution-policy--safety-constraints) for directory scope restrictions.
    *   If no `./ctk-out/` directory exists in your immediate directory, note that no active cloud environment was deployed from this folder and stop execution.
    *   Present a clear plan to the user listing exactly what will be deleted:
        *   **Cloud Spanner**: The instance `xmc-<environment>`, all databases, and **all active backups** (backups must be deleted first to allow instance teardown).
        *   **GKE Gateway & Cluster**: The `Gateway` resource `xmc-gateway` (deleted and finalized before cluster teardown so GKE removes the GCP Load Balancer stack natively), the GKE cluster, and all running applications.
        *   **VPC Network & Certificates**: VPC network, subnetworks, routers, Certificate Manager maps (`xmc-cert-map-<environment>`), and static IPs (`xmc-gateway-static-ip-<environment>`).
        *   **Local Config / Deployment Directory** (e.g., `ctk-out/<deployment_name>` and Kubeconfig contexts)
    *   Ask for explicit user approval on this plan using the `ask_question` tool before executing any destructive commands.
3.  **Verify Cluster Connection** (if cloud cleanup is needed): Run `kubectl get nodes` to ensure you are targeting the correct active cluster.
4.  **Identify GCP Project** (if cloud cleanup is needed): Open the compiled configuration file at `ctk-out/<deployment_name>/primary/terraform.tfvars` to identify the target `project_id`.
5.  **Check Deletion Protection** (if cloud cleanup is needed):
    *   Check if `deletion_protection = true` is configured in `ctk-out/<deployment_name>/primary/terraform.tfvars` (or any other `*.tfvars` file in the deployment directory).
    *   If `deletion_protection` is set to `true`:
        *   **Stop execution and warn the user**: *"Deletion protection is enabled in this deployment's Terraform state. The standard destroy command will fail. You must either set `deletion_protection: false` in your configuration, run gcluster compile/deploy to apply the change, or manually clean up the protected resources after standard destroy fails."*
        *   Ask the user how they wish to proceed. Do not run the destroy command while `deletion_protection` is `true` without explicit user confirmation.

---

## 2. Teardown Steps

Follow these steps in sequence to perform a clean teardown.

### Step 1: Delete Spanner Backups (Mandatory)

Cloud Spanner instances cannot be deleted if they contain active backups. You must delete them before running the destroy command to prevent Terraform failures.

1.  Identify the Spanner instance name (usually `xmc-<environment>`).
2.  List backups:
    ```bash
    gcloud spanner backups list --instance=xmc-<environment> --project=<project_id>
    ```
3.  Delete each backup found:
    ```bash
    gcloud spanner backups delete <backup_id> --instance=xmc-<environment> --project=<project_id> --quiet
    ```

### Step 2: Delete GKE Gateway & Wait for Load Balancer Finalizer (Mandatory Before `gcluster destroy`)

`gcluster destroy` runs `helm uninstall` in `xmc_app`, which does not wait for `networking.gke.io/gateway-finalizer` to finish tearing down GCP Load Balancer resources before `compute` deletes the GKE cluster (and `--auto-approve` continues into `compute` even if `xmc_app` fails). While the GKE cluster is still reachable, explicitly delete `gateway/xmc-gateway` and wait for finalizer completion so the GKE Gateway controller natively cleans up the entire LB stack (forwarding rules, target HTTP/HTTPS proxies, URL maps, backend services, health checks, zonal NEGs, and firewall rules):

```bash
NAMESPACE="xmc"
kubectl delete gateway xmc-gateway -n "${NAMESPACE}" --ignore-not-found --wait=true --timeout=5m
```

*(Note: If the GKE cluster was already deleted or is unreachable, skip this step and use the dead-cluster `cleanup-gateway` recovery path in [Section 3](#3-mitigations-for-teardown-failures) before retrying `primary` teardown.)*

### Step 3: Run Standard Destroy

Run the standard Cluster Toolkit destroy command:

```bash
DEPLOYMENT_NAME="<deployment_name>"
./cluster-toolkit/gcluster destroy "ctk-out/${DEPLOYMENT_NAME}" --auto-approve
```

Wait until the command completes. If it succeeds, proceed to **Step 4 (Delete Cloud DNS Records)**. If it fails (for example, if `xmc_app` times out, node pools hang in `STOPPING`, or `primary` fails with `resourceInUseByAnotherResource` after an abrupt cluster teardown), follow [Section 3](#3-mitigations-for-teardown-failures).

### Step 4: Delete Cloud DNS Records (Mandatory for Automated Setup)

The automated deployment script (`deploy_dev_env.py`) creates Cloud DNS A records using `gcloud dns` CLI transactions. These are not managed by Terraform. To prevent resource leakage, you must delete them manually after destroying the cluster.

1.  **Identify DNS Configuration**:
    *   Identify the GCP project ID hosting the DNS zone and the Cloud DNS managed zone name.
    *   If they are not found in the deployment context or config, **you MUST stop and ask the user** to provide:
        *   **DNS Project ID** (the GCP project hosting the DNS zone).
        *   **DNS Managed Zone Name** (the name of the Cloud DNS managed zone).
2.  **Inspect active records** to find the exact ones to delete:
    ```bash
    gcloud dns record-sets list --zone=<dns_zone_name> --project=<dns_project_id>
    ```
    *(Note: If no DNS records matching the environment are found in the list, skip the delete commands below and inform the user that the DNS records were not found.)*
3.  **Delete the records** found that are related to the environment we are cleaning up:
    ```bash
    gcloud dns record-sets delete <environment>.<domain_name>. --type=A --zone=<dns_zone_name> --project=<dns_project_id> --quiet
    gcloud dns record-sets delete api.<environment>.<domain_name>. --type=A --zone=<dns_zone_name> --project=<dns_project_id> --quiet
    gcloud dns record-sets delete grpc.<environment>.<domain_name>. --type=A --zone=<dns_zone_name> --project=<dns_project_id> --quiet
    ```

### Step 5: Local Configurations & Files Cleanup

1.  **Kubeconfig Contexts**: The local kubeconfig will still have the context entry for the deleted cluster. Clean it up:
    ```bash
    # Find the context name (which typically matches the cluster name)
    kubectl config get-contexts -o name | grep "xmc-.*<environment>"
    
    # Delete the context and cluster entry
    kubectl config delete-context <context_name>
    kubectl config delete-cluster <context_name>
    ```
2.  **Delete Deployment Folder**: Delete the local generated folder:
    ```bash
    rm -rf ctk-out/<deployment_name>
    ```

---

## 3. Mitigations for Teardown Failures

If `gcluster destroy` gets stuck or fails, use the following workarounds depending on the failure reason:

### Scenario A: Helm Timeout / Connection issues in `xmc_app`
If the destroy gets stuck on the `xmc_app` group (often due to Helm release deletion timeouts):
1.  If the GKE cluster API server is still reachable, ensure [Step 2](#step-2-delete-gke-gateway--wait-for-load-balancer-finalizer-mandatory-before-gcluster-destroy) (`kubectl delete gateway xmc-gateway ... --wait=true`) has completed first so skipping `xmc_app` does not orphan the GCP Load Balancer stack when `compute` deletes the cluster.
2.  Retry destroy skipping `xmc_app`:
    ```bash
    DEPLOYMENT_NAME="<deployment_name>"
    ./cluster-toolkit/gcluster destroy "ctk-out/${DEPLOYMENT_NAME}" --auto-approve --skip xmc_app
    ```
    *(If the cluster was already unreachable and `primary` subsequently fails with `resourceInUseByAnotherResource`, follow [Scenario C](#scenario-c-dead-cluster-gateway-load-balancer-recovery-resourceinusebyanotherresource-in-primary).)*

### Scenario B: GKE Node Pool stuck in `STOPPING` state
If the destroy fails because GKE node pools are stuck deleting (which prevents subnetwork deletion):
1.  **Force delete the GKE cluster** manually:
    ```bash
    gcloud container clusters delete xmc-<deployment_name>-<environment> --location=<location> --project=<project_id> --quiet
    ```
2.  **Run dead-cluster Gateway Load Balancer recovery** (preview with `--dry-run` first, then execute) to remove any orphaned GCP Load Balancer resources before retrying `primary` destroy:
    ```bash
    DEPLOYMENT_CONFIG="<deployment_config_path>" # e.g., deploy/ctk_v2/xmanager-cloud-deployment.yaml
    python3 tools/dev_env/dev_env.py cleanup-gateway -c "${DEPLOYMENT_CONFIG}" --dry-run
    python3 tools/dev_env/dev_env.py cleanup-gateway -c "${DEPLOYMENT_CONFIG}"
    ```
3.  **Retry destroy** skipping both `xmc_app` and `kubernetes_prereqs` (since the cluster is already gone):
    ```bash
    DEPLOYMENT_NAME="<deployment_name>"
    ./cluster-toolkit/gcluster destroy "ctk-out/${DEPLOYMENT_NAME}" --auto-approve --skip xmc_app,kubernetes_prereqs
    ```

### Scenario C: Dead-Cluster Gateway Load Balancer Recovery (`resourceInUseByAnotherResource` in `primary`)
When a GKE cluster was deleted before `gateway/xmc-gateway` finalized, orphaned GKE Gateway resources remain in GCP and block `primary` teardown (`gkegw1-*` global forwarding rules holding `xmc-gateway-static-ip-<environment>`, target HTTPS proxies holding `xmc-cert-map-<environment>`, URL maps, backend services, health checks, zonal `k8s1-*` / `gkegw1-*` NEGs, and `gkegw1-l7-*` firewall rules blocking `xmc-<deployment_name>-net` / subnetwork deletion).

> [!IMPORTANT]
> `cleanup-gateway` is strictly a **dead-cluster recovery** tool. Its live-cluster guard refuses to run while the target GKE cluster still exists in the project.

1.  **Inspect and delete the orphaned Gateway Load Balancer chain** (`--dry-run` preflight first, then full reference-walked cleanup):
    ```bash
    DEPLOYMENT_CONFIG="<deployment_config_path>" # e.g., deploy/ctk_v2/xmanager-cloud-deployment.yaml
    python3 tools/dev_env/dev_env.py cleanup-gateway -c "${DEPLOYMENT_CONFIG}" --dry-run
    python3 tools/dev_env/dev_env.py cleanup-gateway -c "${DEPLOYMENT_CONFIG}"
    ```
2.  **Retry destroy** skipping `xmc_app` and `kubernetes_prereqs` (since the cluster is already deleted):
    ```bash
    DEPLOYMENT_NAME="<deployment_name>"
    ./cluster-toolkit/gcluster destroy "ctk-out/${DEPLOYMENT_NAME}" --auto-approve --skip xmc_app,kubernetes_prereqs
    ```

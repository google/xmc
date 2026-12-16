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

"""Helm template tests for the shared db-config ConfigMap and workload wiring."""

import re
import unittest

from chart_test_lib import (
    CA_KEY_REQUIRED_ERROR,
    CA_SSL_MODE_ERROR,
    PGSSLROOTCERT_LINE,
    POSTGRES_CA_MOUNT_RE,
    POSTGRES_CA_VALUES,
    POSTGRES_REQUIRED_VALUES,
    REJECTED_CA_SSL_MODES,
    render_chart,
    render_template,
    require_helm,
)

DB_CONFIG_TEMPLATE = "templates/db-config.yaml"
POSTGRES_SECRET_TEMPLATE = "templates/postgres-secret.yaml"
HEALTH_DEPLOYMENT = "templates/health-service/deployment.yaml"

SERVICE_CONFIGMAPS: tuple[tuple[str, str], ...] = (
    ("templates/actuator/configmap.yaml", "actuator-config"),
    ("templates/dashboard-service/configmap.yaml", "dashboard-config"),
    ("templates/ess/configmap.yaml", "ess-config"),
    ("templates/health-service/configmap.yaml", "health-config"),
    ("templates/reconciler/configmap.yaml", "reconciler-config"),
    ("templates/xid/configmap.yaml", "xid-config"),
)

WORKLOAD_DEPLOYMENTS: tuple[str, ...] = (
    "templates/actuator/deployment.yaml",
    "templates/dashboard-service/deployment.yaml",
    "templates/ess/deployment.yaml",
    "templates/health-service/deployment.yaml",
    "templates/log-monitor/deployment.yaml",
    "templates/reconciler/deployment.yaml",
    "templates/rod/deployment.yaml",
    "templates/xid/deployment.yaml",
)

CHECKSUM_DEPLOYMENTS: tuple[str, ...] = (
    "templates/actuator/deployment.yaml",
    "templates/dashboard-service/deployment.yaml",
    "templates/ess/deployment.yaml",
    "templates/health-service/deployment.yaml",
    "templates/log-monitor/deployment.yaml",
    "templates/reconciler/deployment.yaml",
    "templates/rod/deployment.yaml",
    "templates/xid/deployment.yaml",
)

ENABLE_OPTIONAL_DEPLOYMENTS: dict[str, str] = {
    "dashboardServiceDeployment.enabled": "true",
    "logMonitorDeployment.enabled": "true",
    "rodDeployment.enabled": "true",
}
DB_CONFIG_ENVFROM_RE = re.compile(r"(?m)^\s*- configMapRef:\s*\n\s*name: db-config$")


def _annotation_checksum(manifest: str, annotation_key: str) -> str:
    """Returns a pod template checksum annotation value from a rendered Deployment."""
    match = re.search(rf"^\s*{re.escape(annotation_key)}: (\S+)$", manifest, re.MULTILINE)
    if match is None:
        raise AssertionError(f"{annotation_key} not found in the rendered manifest")
    return match.group(1)


def db_config_checksum(manifest: str) -> str:
    """Returns the checksum/db-config pod annotation of a rendered Deployment."""
    return _annotation_checksum(manifest, "checksum/db-config")


def postgres_secret_checksum(manifest: str) -> str:
    """Returns the checksum/postgres-secret pod annotation of a rendered Deployment."""
    return _annotation_checksum(manifest, "checksum/postgres-secret")


class DbConfigChartTest(unittest.TestCase):
    """Verifies db-config rendering for each backend and its wiring into the workloads."""

    @classmethod
    def setUpClass(cls) -> None:
        require_helm()

    def test_default_values_render_spanner_settings(self) -> None:
        """Without per-service database overrides, Spanner derives the environment database names."""
        manifest = render_template(
            DB_CONFIG_TEMPLATE,
            {
                "projectId": "my-project",
                "environment": "dev",
                "experimentStateServer.spannerDatabaseName": "",
            },
        )

        self.assertIn("kind: ConfigMap", manifest)
        self.assertIn("name: db-config", manifest)
        self.assertIn('DB_BACKEND: "spanner"', manifest)
        self.assertIn(
            'SPANNER_ESS_DATABASE: "projects/my-project/instances/xmc-dev/databases/experiment-db-dev"',
            manifest,
        )
        self.assertIn(
            'SPANNER_XID_DATABASE: "projects/my-project/instances/xmc-dev/databases/xids-db-dev"',
            manifest,
        )
        self.assertIn('SPANNER_QUOTA_PROJECT_ID: "my-project"', manifest)
        self.assertNotIn("POSTGRES_", manifest)

    def test_spanner_settings_follow_per_service_values(self) -> None:
        """The Spanner keys follow experimentStateServer and xidService spannerDatabaseName."""
        values = {
            "projectId": "my-project",
            "experimentStateServer.spannerDatabaseName": "projects/p/instances/i/databases/ess-v1",
            "xidService.spannerDatabaseName": "projects/p/instances/i/databases/xid-v1",
        }
        manifest = render_template(DB_CONFIG_TEMPLATE, values)

        self.assertIn('SPANNER_ESS_DATABASE: "projects/p/instances/i/databases/ess-v1"', manifest)
        self.assertIn('SPANNER_XID_DATABASE: "projects/p/instances/i/databases/xid-v1"', manifest)
        self.assertIn('SPANNER_QUOTA_PROJECT_ID: "my-project"', manifest)

    def test_postgres_backend_renders_only_postgres_settings(self) -> None:
        """database.backend: postgres renders the PostgreSQL keys instead of the Spanner keys."""
        values = {
            **POSTGRES_REQUIRED_VALUES,
            "database.postgres.port": "5433",
            "database.postgres.sslMode": "require",
        }
        manifest = render_template(DB_CONFIG_TEMPLATE, values)

        self.assertIn('DB_BACKEND: "postgres"', manifest)
        self.assertIn('POSTGRES_HOST: "pg.internal"', manifest)
        self.assertIn('POSTGRES_PORT: "5433"', manifest)
        self.assertIn('POSTGRES_USER: "xmc_user"', manifest)
        self.assertIn('POSTGRES_ESS_DATABASE: "ess_db"', manifest)
        self.assertIn('POSTGRES_XID_DATABASE: "xid_db"', manifest)
        self.assertIn('POSTGRES_SSLMODE: "require"', manifest)
        self.assertNotIn("SPANNER_", manifest)

    def test_postgres_backend_defaults_to_port_5432_and_verify_full(self) -> None:
        """Only the port and sslMode have defaults, and sslMode does not default to plaintext."""
        manifest = render_template(DB_CONFIG_TEMPLATE, POSTGRES_REQUIRED_VALUES)

        self.assertIn('POSTGRES_PORT: "5432"', manifest)
        self.assertIn('POSTGRES_SSLMODE: "verify-full"', manifest)

    def test_postgres_backend_without_connection_settings_fails_rendering(self) -> None:
        """database.backend: postgres fails the render unless host, user and databases are set."""
        for key in ("host", "user", "essDatabase", "xidDatabase"):
            with self.subTest(key=key):
                values = dict(POSTGRES_REQUIRED_VALUES)
                del values[f"database.postgres.{key}"]
                with self.assertRaises(RuntimeError) as raised:
                    render_template(DB_CONFIG_TEMPLATE, values)

                self.assertIn(f"database.postgres.{key} is required", str(raised.exception))

    def test_postgres_backend_without_opt_in_fails_rendering(self) -> None:
        """database.backend: postgres needs database.experimentalPostgres: true."""
        values = dict(POSTGRES_REQUIRED_VALUES)
        del values["database.experimentalPostgres"]
        with self.assertRaises(RuntimeError) as raised:
            render_template(DB_CONFIG_TEMPLATE, values)

        self.assertIn("set database.experimentalPostgres=true", str(raised.exception))

    def test_unknown_backend_fails_rendering(self) -> None:
        """An unsupported database.backend fails the render instead of defaulting to Spanner."""
        with self.assertRaises(RuntimeError) as raised:
            render_template(DB_CONFIG_TEMPLATE, {"database.backend": "mysql"})

        self.assertIn('database.backend must be "spanner" or "postgres"', str(raised.exception))

    def test_workloads_load_db_config(self) -> None:
        """Each workload that uses a database loads db-config as environment variables."""
        for template in WORKLOAD_DEPLOYMENTS:
            with self.subTest(template=template):
                manifest = render_template(template, ENABLE_OPTIONAL_DEPLOYMENTS)
                self.assertRegex(manifest, r"(?m)^\s*- configMapRef:\s*\n\s*name: db-config$")

    def test_workloads_restart_when_db_config_changes(self) -> None:
        """Each workload carries the db-config checksum, so a db-config change restarts it."""
        changed_values = {
            **ENABLE_OPTIONAL_DEPLOYMENTS,
            "xidService.spannerDatabaseName": "projects/p/instances/i/databases/xid-v2",
        }
        for template in CHECKSUM_DEPLOYMENTS:
            with self.subTest(template=template):
                default = db_config_checksum(render_template(template, ENABLE_OPTIONAL_DEPLOYMENTS))
                changed = db_config_checksum(render_template(template, changed_values))
                self.assertNotEqual(default, changed)

    def test_service_configmaps_exclude_legacy_db_keys(self) -> None:
        """Per-service ConfigMaps exclude Spanner DB keys; rod-data-provider-config is absent."""
        base_values = {
            **ENABLE_OPTIONAL_DEPLOYMENTS,
            "projectId": "my-project",
            "environment": "dev",
            "gcpServiceAccount": "sa@my-project.iam.gserviceaccount.com",
        }
        scenarios = {
            "default": {
                **base_values,
                "experimentStateServer.spannerDatabaseName": "",
                "xidService.spannerDatabaseName": "",
            },
            "overridden": {
                **base_values,
                "experimentStateServer.spannerDatabaseName": "projects/p/instances/i/databases/ess",
                "xidService.spannerDatabaseName": "projects/p/instances/i/databases/xid",
            },
        }
        for scenario, values in scenarios.items():
            for template, configmap_name in SERVICE_CONFIGMAPS:
                with self.subTest(scenario=scenario, configmap=configmap_name):
                    manifest = render_template(template, values)
                    self.assertIn(f"name: {configmap_name}", manifest)
                    self.assertNotIn("spanner_database_name", manifest)

        actuator_cm = render_template("templates/actuator/configmap.yaml", base_values)
        self.assertNotIn("quota_project_id", actuator_cm)
        self.assertIn(
            'ess_quota_project_id: "my-project"',
            render_template("templates/ess/configmap.yaml", base_values),
        )
        self.assertIn(
            'xid_quota_project_id: "my-project"',
            render_template("templates/xid/configmap.yaml", base_values),
        )
        self.assertIn(
            'quota_project_id: "my-project"',
            render_template("templates/reconciler/configmap.yaml", base_values),
        )
        self.assertNotIn("rod-data-provider-config", render_chart(base_values))
        self.assertNotIn(
            "rod-data-provider-config",
            render_template("templates/rod/deployment.yaml", base_values),
        )

    def test_health_service_mounts_db_config(self) -> None:
        """health-service mounts db-config under /config/db so the admin UI can list it."""
        manifest = render_template(HEALTH_DEPLOYMENT, {})

        self.assertIn(
            "- name: db-config-volume\n          configMap:\n            name: db-config", manifest
        )
        self.assertIn("- name: db-config-volume\n            mountPath: /config/db", manifest)

    def test_log_monitor_deployment_enabled_by_default(self) -> None:
        """log-monitor deployment and health-config render enabled/URL across all three states."""
        lm_manifest = render_template("templates/log-monitor/deployment.yaml", {})
        self.assertIn("name: log-monitor-deployment", lm_manifest)
        self.assertNotIn("-spanner_database_name", lm_manifest)
        self.assertNotIn("-quota_project_id", lm_manifest)

        for values in ({}, {"logMonitorDeployment.enabled": "true"}):
            with self.subTest(values=values):
                health_cm = render_template("templates/health-service/configmap.yaml", values)
                self.assertIn('health_log_monitor_enabled: "true"', health_cm)
                self.assertIn(
                    'health_log_monitor_url: "http://log-monitor-service:8080"', health_cm
                )
                self.assertNotIn("health_log_monitor_resource_name", health_cm)

        health_cm_disabled = render_template(
            "templates/health-service/configmap.yaml",
            {"logMonitorDeployment.enabled": "false"},
        )
        self.assertIn('health_log_monitor_enabled: "false"', health_cm_disabled)
        self.assertNotIn("health_log_monitor_resource_name", health_cm_disabled)
        self.assertNotIn("health_log_monitor_url", health_cm_disabled)

        enabled_checksum = _annotation_checksum(
            render_template(HEALTH_DEPLOYMENT, {}), "checksum/config"
        )
        disabled_checksum = _annotation_checksum(
            render_template(HEALTH_DEPLOYMENT, {"logMonitorDeployment.enabled": "false"}),
            "checksum/config",
        )
        self.assertNotEqual(enabled_checksum, disabled_checksum)

    def test_ess_dashboard_service_addr_follows_dashboard_deployment(self) -> None:
        """ess-config leaves ess_dashboard_service_addr empty unless dashboard-service is enabled."""
        for values in (
            {},
            {"dashboardServiceDeployment": "null"},
            {"dashboardServiceDeployment.enabled": "false"},
        ):
            with self.subTest(values=values):
                self.assertIn(
                    'ess_dashboard_service_addr: ""',
                    render_template("templates/ess/configmap.yaml", values),
                )
        self.assertIn(
            'ess_dashboard_service_addr: "dashboard-service.xmc.svc.cluster.local:50051"',
            render_template(
                "templates/ess/configmap.yaml", {"dashboardServiceDeployment.enabled": "true"}
            ),
        )

    def test_workloads_source_postgres_password_from_secret(self) -> None:
        """Every workload receives POSTGRES_PASSWORD from postgres-secret when database.backend is postgres."""
        values = {
            **ENABLE_OPTIONAL_DEPLOYMENTS,
            **POSTGRES_REQUIRED_VALUES,
            "database.postgres.password": "s3cret",
        }
        for template in WORKLOAD_DEPLOYMENTS:
            with self.subTest(template=template):
                manifest = render_template(template, values)
                self.assertNotIn("s3cret", manifest)
                self.assertIn(
                    "- name: POSTGRES_PASSWORD\n"
                    "          valueFrom:\n"
                    "            secretKeyRef:\n"
                    '              name: "postgres-secret"\n'
                    '              key: "postgres-password"',
                    manifest,
                )

    def test_workloads_omit_postgres_password_when_spanner_backend(self) -> None:
        """Spanner deployments do not inject POSTGRES_PASSWORD."""
        for template in WORKLOAD_DEPLOYMENTS:
            with self.subTest(template=template):
                manifest = render_template(template, ENABLE_OPTIONAL_DEPLOYMENTS)
                self.assertNotIn("POSTGRES_PASSWORD", manifest)

    def test_postgres_secret_carries_configured_password(self) -> None:
        """postgres-secret renders with the configured password when database.backend is postgres."""
        manifest = render_template(
            POSTGRES_SECRET_TEMPLATE,
            {
                **POSTGRES_REQUIRED_VALUES,
                "database.postgres.password": "s3cret",
            },
        )
        self.assertIn("name: postgres-secret", manifest)
        self.assertIn('postgres-password: "s3cret"', manifest)

    def test_postgres_secret_is_not_rendered_when_spanner_backend(self) -> None:
        """postgres-secret is omitted when backend is Spanner."""
        manifest = render_template(
            POSTGRES_SECRET_TEMPLATE, {"database.postgres.password": "s3cret"}
        )
        self.assertNotIn("kind: Secret", manifest)
        self.assertNotIn("s3cret", manifest)

    def test_existing_secret_omits_postgres_secret_and_wires_workloads(self) -> None:
        """existingSecret skips postgres-secret.yaml and wires custom Secret name/key into workloads."""
        default_key_values = {
            **ENABLE_OPTIONAL_DEPLOYMENTS,
            **POSTGRES_REQUIRED_VALUES,
            "database.postgres.existingSecret": "byo-pg-secret",
        }
        secret_manifest = render_template(POSTGRES_SECRET_TEMPLATE, default_key_values)
        self.assertNotIn("kind: Secret", secret_manifest)
        self.assertNotIn("name: postgres-secret", render_chart(default_key_values))
        self.assertIn(
            '              name: "byo-pg-secret"\n              key: "postgres-password"',
            render_template(WORKLOAD_DEPLOYMENTS[0], default_key_values),
        )

        custom_key_values = {
            **default_key_values,
            "database.postgres.existingSecretPasswordKey": "db_pass",
        }
        for template in WORKLOAD_DEPLOYMENTS:
            with self.subTest(template=template):
                manifest = render_template(template, custom_key_values)
                self.assertIn(
                    "- name: POSTGRES_PASSWORD\n"
                    "          valueFrom:\n"
                    "            secretKeyRef:\n"
                    '              name: "byo-pg-secret"\n'
                    '              key: "db_pass"',
                    manifest,
                )

    def test_existing_secret_and_password_are_mutually_exclusive(self) -> None:
        """Setting both existingSecret and password fails for postgres but is ignored for spanner."""
        for password in ("s3cret", "   "):
            with self.subTest(password=password):
                values = {
                    **POSTGRES_REQUIRED_VALUES,
                    "database.postgres.existingSecret": "byo-pg-secret",
                    "database.postgres.password": password,
                }
                for template in (POSTGRES_SECRET_TEMPLATE, WORKLOAD_DEPLOYMENTS[0]):
                    with self.assertRaises(RuntimeError) as raised:
                        render_template(template, values)
                    self.assertIn("mutually exclusive", str(raised.exception))

        spanner_manifest = render_template(
            POSTGRES_SECRET_TEMPLATE,
            {
                "database.postgres.existingSecret": "byo-pg-secret",
                "database.postgres.password": "s3cret",
            },
        )
        self.assertNotIn("kind: Secret", spanner_manifest)

    def test_existing_secret_rejects_empty_password_key(self) -> None:
        """existingSecret fails rendering when existingSecretPasswordKey is empty or null."""
        for bad_key in ("", "   ", "null"):
            with self.subTest(existingSecretPasswordKey=bad_key):
                values = {
                    **POSTGRES_REQUIRED_VALUES,
                    "database.postgres.existingSecret": "byo-pg-secret",
                    "database.postgres.existingSecretPasswordKey": bad_key,
                }
                with self.assertRaises(RuntimeError) as raised:
                    render_template(POSTGRES_SECRET_TEMPLATE, values)
                self.assertIn("existingSecretPasswordKey must be non-empty", str(raised.exception))

    def test_workloads_restart_when_postgres_password_changes(self) -> None:
        """Rotating database.postgres.password updates checksum/postgres-secret on all 8 Deployments."""
        first_values = {
            **ENABLE_OPTIONAL_DEPLOYMENTS,
            **POSTGRES_REQUIRED_VALUES,
            "database.postgres.password": "pw-initial",
        }
        rotated_values = {
            **first_values,
            "database.postgres.password": "pw-rotated",
        }
        for template in CHECKSUM_DEPLOYMENTS:
            with self.subTest(template=template):
                first_manifest = render_template(template, first_values)
                rotated_manifest = render_template(template, rotated_values)
                self.assertNotIn("pw-initial", first_manifest)
                self.assertNotIn("pw-rotated", rotated_manifest)
                self.assertNotEqual(
                    postgres_secret_checksum(first_manifest),
                    postgres_secret_checksum(rotated_manifest),
                )

    def test_workloads_omit_postgres_secret_checksum_for_spanner_and_existing_secret(self) -> None:
        """checksum/postgres-secret is omitted on Spanner and existingSecret deployments."""
        scenarios = (
            ("spanner", ENABLE_OPTIONAL_DEPLOYMENTS),
            (
                "postgres-existing-secret",
                {
                    **ENABLE_OPTIONAL_DEPLOYMENTS,
                    **POSTGRES_REQUIRED_VALUES,
                    "database.postgres.existingSecret": "byo-pg-secret",
                },
            ),
        )
        for label, values in scenarios:
            for template in CHECKSUM_DEPLOYMENTS:
                with self.subTest(scenario=label, template=template):
                    manifest = render_template(template, values)
                    self.assertNotIn("checksum/postgres-secret", manifest)

    def test_postgres_max_conns_omitted_when_zero_or_unset(self) -> None:
        """POSTGRES_MAX_CONNS is omitted from db-config when maxConns is unset, 0, empty, or null."""
        for extra in (
            {},
            {"database.postgres.maxConns": "0"},
            {"database.postgres.maxConns": " 0 "},
            {"database.postgres.maxConns": ""},
            {"database.postgres.maxConns": "null"},
        ):
            with self.subTest(extra=extra):
                manifest = render_template(
                    DB_CONFIG_TEMPLATE, {**POSTGRES_REQUIRED_VALUES, **extra}
                )
                self.assertNotIn("POSTGRES_MAX_CONNS", manifest)

    def test_postgres_max_conns_renders_positive_integer(self) -> None:
        """Positive database.postgres.maxConns renders POSTGRES_MAX_CONNS without scientific notation."""
        for raw, expected in (("12", "12"), (" 15 ", "15"), ("2147483647", "2147483647")):
            with self.subTest(maxConns=raw):
                manifest = render_template(
                    DB_CONFIG_TEMPLATE,
                    {**POSTGRES_REQUIRED_VALUES, "database.postgres.maxConns": raw},
                )
                self.assertIn(f'POSTGRES_MAX_CONNS: "{expected}"', manifest)

    def test_postgres_max_conns_rejects_invalid_values(self) -> None:
        """Negative, fractional, non-numeric, boolean, and > int32 maxConns values fail rendering."""
        for bad in ("-1", "-100", "10.5", " 10.5 ", "abc", "true", "2147483648", " 999999999999 "):
            with self.subTest(maxConns=bad):
                with self.assertRaises(RuntimeError) as raised:
                    render_template(
                        DB_CONFIG_TEMPLATE,
                        {**POSTGRES_REQUIRED_VALUES, "database.postgres.maxConns": bad},
                    )
                self.assertIn("database.postgres.maxConns must be", str(raised.exception))

    def test_postgres_ca_cert_omitted_by_default_and_for_spanner(self) -> None:
        """PGSSLROOTCERT and postgres-ca mounts are omitted when unset or on Spanner."""
        scenarios = (
            ("postgres-default", {**ENABLE_OPTIONAL_DEPLOYMENTS, **POSTGRES_REQUIRED_VALUES}),
            (
                "postgres-whitespace",
                {
                    **ENABLE_OPTIONAL_DEPLOYMENTS,
                    **POSTGRES_REQUIRED_VALUES,
                    "database.postgres.caCertConfigMap": "   ",
                },
            ),
            (
                "spanner-ignores-ca-cert",
                {
                    **ENABLE_OPTIONAL_DEPLOYMENTS,
                    "database.postgres.caCertConfigMap": "postgres-ca",
                    "database.postgres.sslMode": "disable",
                },
            ),
        )
        for label, values in scenarios:
            with self.subTest(scenario=label, template=DB_CONFIG_TEMPLATE):
                db_cfg = render_template(DB_CONFIG_TEMPLATE, values)
                self.assertNotIn("PGSSLROOTCERT", db_cfg)
            for template in WORKLOAD_DEPLOYMENTS:
                with self.subTest(scenario=label, template=template):
                    manifest = render_template(template, values)
                    self.assertNotIn("postgres-ca", manifest)
                    self.assertNotIn("/etc/postgres-ca", manifest)

    def test_postgres_ca_cert_wired_into_db_config_and_all_workloads(self) -> None:
        """caCertConfigMap wires PGSSLROOTCERT, mounts, and checksum rollouts on all 8 workloads."""
        cases = (
            (
                "default-key",
                {"database.postgres.caCertConfigMap": "postgres-ca"},
                "postgres-ca",
                "ca.crt",
            ),
            (
                "custom-key-trimmed",
                {
                    "database.postgres.caCertConfigMap": " custom-ca ",
                    "database.postgres.caCertKey": " server-ca.pem ",
                },
                "custom-ca",
                "server-ca.pem",
            ),
        )
        baseline_values = {**ENABLE_OPTIONAL_DEPLOYMENTS, **POSTGRES_REQUIRED_VALUES}
        baselines = {
            template: db_config_checksum(render_template(template, baseline_values))
            for template in WORKLOAD_DEPLOYMENTS
        }
        for label, extra, expected_cm, expected_key in cases:
            values = {**baseline_values, **extra}
            with self.subTest(case=label, template=DB_CONFIG_TEMPLATE):
                db_cfg = render_template(DB_CONFIG_TEMPLATE, values)
                self.assertIn(PGSSLROOTCERT_LINE, db_cfg)

            for template in WORKLOAD_DEPLOYMENTS:
                with self.subTest(case=label, template=template):
                    manifest = render_template(template, values)
                    self.assertRegex(manifest, POSTGRES_CA_MOUNT_RE)
                    self.assertRegex(
                        manifest,
                        re.compile(
                            rf"name: postgres-ca\n\s+configMap:\n\s+name: \"{re.escape(expected_cm)}\"\n"
                            rf"\s+items:\n\s+- key: \"{re.escape(expected_key)}\"\n\s+path: ca\.crt",
                        ),
                    )
                    self.assertNotEqual(baselines[template], db_config_checksum(manifest))

    def test_reconciler_combines_remote_k8s_and_postgres_ca_mounts(self) -> None:
        """Reconciler renders remote-k8s, gac, and postgres-ca under single volumeMounts/volumes keys."""
        cases = (
            (
                "remote-k8s-and-ca",
                {**POSTGRES_CA_VALUES, "remoteK8s.enabled": "true"},
                ("remote-k8s-config-volume", "/etc/remote-k8s"),
            ),
            (
                "gac-remote-k8s-and-ca",
                {
                    **POSTGRES_CA_VALUES,
                    "remoteK8s.enabled": "true",
                    "googleApplicationCredentials": "/etc/gcp-secrets/key.json",
                },
                ("gcp-secrets-fallback", "remote-k8s-config-volume", "/etc/remote-k8s"),
            ),
        )
        for label, values, expected_tokens in cases:
            with self.subTest(case=label):
                manifest = render_template("templates/reconciler/deployment.yaml", values)
                self.assertEqual(manifest.count("volumeMounts:"), 1)
                self.assertEqual(manifest.count("volumes:"), 1)
                self.assertRegex(manifest, POSTGRES_CA_MOUNT_RE)
                for token in expected_tokens:
                    self.assertIn(token, manifest)

    def test_every_db_config_consumer_mounts_postgres_ca_bundle(self) -> None:
        """Chart-wide guard: every rendered pod loading db-config also mounts the postgres-ca bundle."""
        rendered = render_chart({**ENABLE_OPTIONAL_DEPLOYMENTS, **POSTGRES_CA_VALUES})
        consumers = [
            doc for doc in rendered.split("\n---\n") if DB_CONFIG_ENVFROM_RE.search(doc) is not None
        ]
        # 8 DB-backed Deployments plus the PostgreSQL schema migrations Job.
        self.assertGreaterEqual(len(consumers), len(WORKLOAD_DEPLOYMENTS) + 1)
        for doc in consumers:
            name_match = re.search(r"(?m)^  name:\s*(.+)$", doc)
            doc_name = name_match.group(1).strip() if name_match else "unknown"
            with self.subTest(resource=doc_name):
                self.assertRegex(doc, POSTGRES_CA_MOUNT_RE)

    def test_postgres_ssl_mode_normalized_in_db_config(self) -> None:
        """POSTGRES_SSLMODE is trimmed and lowercased, defaulting empty/whitespace to verify-full."""
        cases = (
            ("empty", "", "verify-full"),
            ("whitespace", "   ", "verify-full"),
            ("uppercase-verify-full", "VERIFY-FULL", "verify-full"),
            ("mixed-verify-ca", " Verify-CA ", "verify-ca"),
            ("uppercase-require", " REQUIRE ", "require"),
        )
        for label, raw_mode, expected in cases:
            with self.subTest(case=label):
                manifest = render_template(
                    DB_CONFIG_TEMPLATE,
                    {**POSTGRES_REQUIRED_VALUES, "database.postgres.sslMode": raw_mode},
                )
                self.assertIn(f'POSTGRES_SSLMODE: "{expected}"', manifest)

    def test_postgres_ca_cert_allows_verify_ca_and_normalized_verify_modes(self) -> None:
        """caCertConfigMap succeeds when sslMode normalizes to verify-full or verify-ca."""
        for raw_mode, expected in (
            ("verify-ca", "verify-ca"),
            (" VERIFY-CA ", "verify-ca"),
            ("VERIFY-FULL", "verify-full"),
            ("   ", "verify-full"),
        ):
            with self.subTest(sslMode=raw_mode):
                db_cfg = render_template(
                    DB_CONFIG_TEMPLATE,
                    {**POSTGRES_CA_VALUES, "database.postgres.sslMode": raw_mode},
                )
                self.assertIn(f'POSTGRES_SSLMODE: "{expected}"', db_cfg)
                self.assertIn(PGSSLROOTCERT_LINE, db_cfg)

    def test_postgres_ca_cert_rejects_empty_key_and_non_verify_ssl_modes(self) -> None:
        """Setting caCertConfigMap rejects empty caCertKey or sslMode outside verify-full/verify-ca."""
        for bad_key in ("", "   ", "null"):
            values = {**POSTGRES_CA_VALUES, "database.postgres.caCertKey": bad_key}
            for template in (DB_CONFIG_TEMPLATE, WORKLOAD_DEPLOYMENTS[0]):
                with self.subTest(caCertKey=bad_key, template=template):
                    with self.assertRaises(RuntimeError) as raised:
                        render_template(template, values)
                    self.assertIn(CA_KEY_REQUIRED_ERROR, str(raised.exception))

        for rejected_mode in REJECTED_CA_SSL_MODES:
            values = {**POSTGRES_CA_VALUES, "database.postgres.sslMode": rejected_mode}
            for template in (DB_CONFIG_TEMPLATE, WORKLOAD_DEPLOYMENTS[0]):
                with self.subTest(sslMode=rejected_mode, template=template):
                    with self.assertRaises(RuntimeError) as raised:
                        render_template(template, values)
                    self.assertIn(CA_SSL_MODE_ERROR, str(raised.exception))


if __name__ == "__main__":
    unittest.main()

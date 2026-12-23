# Copyright 2025 Google LLC
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#      http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.
{{/*
Expand the name of the chart.
*/}}
{{- define "xmanager-cloud.name" -}}
{{- default .Chart.Name .Values.nameOverride | trunc 63 | trimSuffix "-" }}
{{- end }}

{{/*
Create a default fully qualified app name.
We truncate at 63 chars because some Kubernetes name fields are limited to this (by DNS naming spec).
If release name contains chart name it will be used as a full name.
*/}}
{{- define "xmanager-cloud.fullname" -}}
{{- if .Values.fullnameOverride }}
{{- .Values.fullnameOverride | trunc 63 | trimSuffix "-" }}
{{- else }}
{{- $name := default .Chart.Name .Values.nameOverride }}
{{- if contains $name .Release.Name }}
{{- .Release.Name | trunc 63 | trimSuffix "-" }}
{{- else }}
{{- printf "%s-%s" .Release.Name $name | trunc 63 | trimSuffix "-" }}
{{- end }}
{{- end }}
{{- end }}

{{/*
Create chart name and version as used by the chart label.
*/}}
{{- define "xmanager-cloud.chart" -}}
{{- printf "%s-%s" .Chart.Name .Chart.Version | replace "+" "_" | trunc 63 | trimSuffix "-" }}
{{- end }}

{{/*
Common labels
*/}}
{{- define "xmanager-cloud.labels" -}}
helm.sh/chart: {{ include "xmanager-cloud.chart" . }}
{{ include "xmanager-cloud.selectorLabels" . }}
{{- if .Chart.AppVersion }}
app.kubernetes.io/version: {{ .Chart.AppVersion | quote }}
{{- end }}
app.kubernetes.io/managed-by: {{ .Release.Service }}
{{- end }}

{{/*
Selector labels
*/}}
{{- define "xmanager-cloud.selectorLabels" -}}
app.kubernetes.io/name: {{ include "xmanager-cloud.name" . }}
app.kubernetes.io/instance: {{ .Release.Name }}
{{- end }}

{{/*
Create the name of the service account to use
*/}}
{{- define "xmanager-cloud.serviceAccountName" -}}
{{- if .Values.serviceAccount.create }}
{{- default (include "xmanager-cloud.fullname" .) .Values.serviceAccount.name }}
{{- else }}
{{- default "default" .Values.serviceAccount.name }}
{{- end }}
{{- end }}

{{/*
Get the UI hostname.
*/}}
{{- define "xmanager-cloud.uiHostname" -}}
{{- if .Values.xmcUrl -}}
{{- .Values.xmcUrl -}}
{{- else -}}
{{- .Values.gateway.uiHostname -}}
{{- end -}}
{{- end -}}

{{/*
Get the API hostname.
*/}}
{{- define "xmanager-cloud.apiHostname" -}}
{{- if .Values.xmcUrl -}}
{{- printf "api.%s" .Values.xmcUrl -}}
{{- else -}}
{{- .Values.gateway.apiHostname -}}
{{- end -}}
{{- end -}}

{{/*
Get the gRPC hostname.
*/}}
{{- define "xmanager-cloud.grpcHostname" -}}
{{- if .Values.xmcUrl -}}
{{- printf "grpc.%s" .Values.xmcUrl -}}
{{- else -}}
{{- .Values.gateway.grpcHostname -}}
{{- end -}}
{{- end -}}

{{/*
Get the UI API URL.
*/}}
{{- define "xmanager-cloud.uiApiUrl" -}}
{{- if .Values.xmcUrl -}}
{{- printf "https://%s/v1" .Values.xmcUrl -}}
{{- else -}}
{{- .Values.ui.apiUrl -}}
{{- end -}}
{{- end -}}

{{/*
Reports whether an auth flag value enables its setting, mirroring the backend's boolean env parsing
(true, 1 or yes, case-insensitive, surrounding whitespace ignored). Renders "true" when enabled and
nothing otherwise, so string overrides such as "false" or "no" are not mistaken for enabled flags.
*/}}
{{- define "xmanager-cloud.authFlagEnabled" -}}
{{- if has (lower (trim (toString .))) (list "true" "1" "yes") -}}true{{- end -}}
{{- end -}}

{{/*
Common OAuth environment variables for XMC services.
DISABLE_AUTHENTICATION turns off authorization checks (for example CMS authorization and admin
checks), and mock authentication accepts any caller, so the chart refuses to render either
outside development environments. Both checks parse the flags the way the backend reads the
DISABLE_AUTHENTICATION and MOCK_AUTH environment variables. Both flags additionally require
binaries built with gotags = ["mockauth"]; published images refuse to start when either is true.
*/}}
{{- define "xmanager-cloud.oauthEnv" -}}
{{- if and (include "xmanager-cloud.authFlagEnabled" .Values.auth.disableAuthentication) (not .Values.isDevEnvironment) -}}
{{- fail "auth.disableAuthentication=true is only allowed when isDevEnvironment=true" -}}
{{- end -}}
{{- if and (include "xmanager-cloud.authFlagEnabled" .Values.auth.mockAuth) (not .Values.isDevEnvironment) -}}
{{- fail "auth.mockAuth is only allowed when isDevEnvironment is true" -}}
{{- end -}}
- name: SESSION_TTL
  value: {{ .Values.auth.sessionTtl | quote }}
- name: CLI_SESSION_TTL
  value: {{ .Values.auth.cliSessionTtl | quote }}
- name: MOCK_AUTH
  value: {{ .Values.auth.mockAuth | quote }}
- name: ALLOWED_ORIGINS
  value: {{ .Values.auth.allowedOrigins | quote }}
- name: ALLOWED_DOMAINS
  value: {{ .Values.auth.allowedDomains | quote }}
- name: ALLOWED_EMAILS
  value: {{ .Values.auth.allowedEmails | quote }}
- name: DISABLE_AUTHENTICATION
  value: {{ .Values.auth.disableAuthentication | default "false" | quote }}
- name: TRUST_X_FORWARDED_PROTO
  value: {{ .Values.auth.trustXForwardedProto | quote }}
- name: CLIENT_ID
  value: {{ .Values.auth.iap.clientId | quote }}
- name: IAP_EXPECTED_ISSUER
  value: {{ .Values.auth.iap.iapIssuer | quote }}
- name: GCP_PROJECT_ID
  value: {{ .Values.projectId | quote }}
- name: AUTHORIZED_IAM_ROLE
  value: {{ .Values.auth.authorizedIamRole | quote }}
- name: ADMIN_IAM_ROLE
  value: {{ .Values.auth.adminIamRole | default "roles/owner" | quote }}
- name: JWT_SECRET_FILE
  value: "/etc/gcp-secrets/jwt-secret"
- name: CLIENT_SECRET_FILE
  value: "/etc/gcp-secrets/client-secret"
- name: REDIRECT_URL
  value: {{ .Values.auth.redirectUrl | default (printf "https://%s/api/callback" (include "xmanager-cloud.apiHostname" .)) | quote }}
- name: FRONTEND_URL
  value: {{ .Values.auth.frontendUrl | default (printf "https://%s" (include "xmanager-cloud.uiHostname" .)) | quote }}
{{ if .Values.auth.authUrl }}
- name: AUTH_URL
  value: {{ .Values.auth.authUrl | quote }}
{{ end }}
{{ if .Values.auth.tokenUrl }}
- name: TOKEN_URL
  value: {{ .Values.auth.tokenUrl | quote }}
{{ end }}
{{ if .Values.auth.apiUrl }}
- name: API_URL
  value: {{ .Values.auth.apiUrl | quote }}
{{ end }}
{{ if hasKey .Values.auth "secureCookie" }}
- name: SECURE_COOKIE
  value: {{ .Values.auth.secureCookie | quote }}
{{ end }}
{{ if .Values.isDevEnvironment }}
{{ if .Values.auth.username }}
- name: OIDC_USERNAME
  value: {{ .Values.auth.username | quote }}
{{ end }}
{{ if .Values.auth.password }}
- name: OIDC_PASSWORD
  value: {{ .Values.auth.password | quote }}
{{ end }}
{{ if .Values.auth.issuerUrl }}
- name: OIDC_ISSUER_URL
  value: {{ .Values.auth.issuerUrl | quote }}
{{ end }}
{{ end }}
{{ if or .Values.auth.googleApplicationCredentials .Values.googleApplicationCredentials }}
- name: GOOGLE_APPLICATION_CREDENTIALS
  value: {{ default .Values.googleApplicationCredentials .Values.auth.googleApplicationCredentials | quote }}
{{ end }}
{{- end -}}

{{/*
Returns "true" when dashboardServiceDeployment.enabled is truthy, safely handling nil/scalar overrides.
*/}}
{{- define "xmanager-cloud.dashboardServiceEnabled" -}}
{{- $dash := ternary .Values.dashboardServiceDeployment (dict) (kindIs "map" .Values.dashboardServiceDeployment) -}}
{{- include "xmanager-cloud.authFlagEnabled" $dash.enabled -}}
{{- end -}}

{{/*
Trimmed metrics.clickhouse.existingSecret string (empty when unset, null, whitespace, or when
metrics / metrics.clickhouse is null or non-map). Fails if metrics.clickhouse.existingSecret is a
non-string, non-null YAML value (e.g. false, 0, {}, []).
*/}}
{{- define "xmanager-cloud.clickhouseExistingSecret" -}}
{{- $metrics := ternary .Values.metrics (dict) (kindIs "map" .Values.metrics) -}}
{{- $clickhouse := ternary $metrics.clickhouse (dict) (kindIs "map" $metrics.clickhouse) -}}
{{- if and (hasKey $clickhouse "existingSecret") (not (kindIs "invalid" $clickhouse.existingSecret)) -}}
{{- if not (kindIs "string" $clickhouse.existingSecret) -}}
{{- fail (printf "metrics.clickhouse.existingSecret must be a string, got %T (%v)" $clickhouse.existingSecret $clickhouse.existingSecret) -}}
{{- end -}}
{{- trim $clickhouse.existingSecret -}}
{{- end -}}
{{- end -}}

{{/*
Kubernetes Secret name holding the ClickHouse password when ClickHouse CSI mode is inactive:
metrics.clickhouse.existingSecret when non-empty, otherwise metrics.clickhouse.secretName
(defaulting to "clickhouse-secret").
*/}}
{{- define "xmanager-cloud.clickhouseSecretName" -}}
{{- $existing := include "xmanager-cloud.clickhouseExistingSecret" . -}}
{{- if ne $existing "" -}}
{{- $existing -}}
{{- else -}}
{{- $metrics := ternary .Values.metrics (dict) (kindIs "map" .Values.metrics) -}}
{{- $clickhouse := ternary $metrics.clickhouse (dict) (kindIs "map" $metrics.clickhouse) -}}
{{- (($clickhouse.secretName | default "") | toString | trim) | default "clickhouse-secret" -}}
{{- end -}}
{{- end -}}

{{/*
Validates ClickHouse secret configuration when ClickHouse CSI mode is inactive:
- Rejects setting both metrics.clickhouse.existingSecret and a non-empty metrics.clickhouse.password
  (checked without trimming or Sprig default, so whitespace-only or "0" passwords also fail).
*/}}
{{- define "xmanager-cloud.validateClickhouseSecret" -}}
{{- if ne (include "xmanager-cloud.clickhouseUsesCsi" .) "true" -}}
{{- $existing := include "xmanager-cloud.clickhouseExistingSecret" . -}}
{{- if ne $existing "" -}}
{{- $metrics := ternary .Values.metrics (dict) (kindIs "map" .Values.metrics) -}}
{{- $clickhouse := ternary $metrics.clickhouse (dict) (kindIs "map" $metrics.clickhouse) -}}
{{- $password := "" -}}
{{- if and (hasKey $clickhouse "password") (not (kindIs "invalid" $clickhouse.password)) -}}
{{- $password = toString $clickhouse.password -}}
{{- end -}}
{{- if ne $password "" -}}
{{- fail "metrics.clickhouse.existingSecret and metrics.clickhouse.password are mutually exclusive; unset one of them" -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- end -}}

{{/*
Trimmed GCP Secret Manager secret name for ClickHouse when CSI is configured, or empty string.
*/}}
{{- define "xmanager-cloud.clickhouseCsiSecretName" -}}
{{- $secrets := ternary .Values.secrets (dict) (kindIs "map" .Values.secrets) -}}
{{- $csi := ternary $secrets.csi (dict) (kindIs "map" $secrets.csi) -}}
{{- ($csi.clickhousePasswordSecretName | default "") | toString | trim -}}
{{- end -}}

{{/*
Returns "true" when ClickHouse credentials come from Secret Manager CSI (both secrets.csi.enabled
and a non-empty secrets.csi.clickhousePasswordSecretName are set), and "false" otherwise.
*/}}
{{- define "xmanager-cloud.clickhouseUsesCsi" -}}
{{- $secrets := ternary .Values.secrets (dict) (kindIs "map" .Values.secrets) -}}
{{- $csi := ternary $secrets.csi (dict) (kindIs "map" $secrets.csi) -}}
{{- if and (eq (include "xmanager-cloud.authFlagEnabled" $csi.enabled) "true") (ne (include "xmanager-cloud.clickhouseCsiSecretName" .) "") -}}
true
{{- else -}}
false
{{- end -}}
{{- end -}}

{{/*
ClickHouse CSI password file environment variable for dashboard-service.
ClickHouse endpoints, database, user, and Kubernetes Secret name (when ClickHouse CSI mode is
inactive) are resolved dynamically from Component/clickhouse by pkg/clickhouse/componentconfig.
*/}}
{{- define "xmanager-cloud.clickhouseCsiEnv" -}}
{{- if eq (include "xmanager-cloud.clickhouseUsesCsi" .) "true" }}
- name: CLICKHOUSE_PASSWORD_FILE
  value: "/etc/gcp-secrets/clickhouse-password"
{{- end }}
{{- end -}}

{{/*
database.backend, or "spanner" when unset.
*/}}
{{- define "xmanager-cloud.dbBackend" -}}
{{- (default (dict) .Values.database).backend | default "spanner" -}}
{{- end -}}

{{/*
ESS Spanner database: experimentStateServer.spannerDatabaseName, or the default path for
projectId and environment.
*/}}
{{- define "xmanager-cloud.essSpannerDatabase" -}}
{{- (default (dict) .Values.experimentStateServer).spannerDatabaseName | default (printf "projects/%s/instances/xmc-%s/databases/experiment-db-%s" .Values.projectId .Values.environment .Values.environment) -}}
{{- end -}}

{{/*
XID Spanner database: xidService.spannerDatabaseName, or the default path for projectId and
environment.
*/}}
{{- define "xmanager-cloud.xidSpannerDatabase" -}}
{{- (default (dict) .Values.xidService).spannerDatabaseName | default (printf "projects/%s/instances/xmc-%s/databases/xids-db-%s" .Values.projectId .Values.environment .Values.environment) -}}
{{- end -}}

{{/*
Trimmed database.postgres.existingSecret value (empty string when unset or whitespace).
*/}}
{{- define "xmanager-cloud.postgresExistingSecret" -}}
{{- $pg := default (dict) (default (dict) .Values.database).postgres -}}
{{- if and (hasKey $pg "existingSecret") (not (kindIs "invalid" $pg.existingSecret)) -}}
{{- toString $pg.existingSecret | trim -}}
{{- end -}}
{{- end -}}

{{/*
Kubernetes Secret name holding the PostgreSQL password: database.postgres.existingSecret when
non-empty, otherwise the chart-managed "postgres-secret".
*/}}
{{- define "xmanager-cloud.postgresSecretName" -}}
{{- include "xmanager-cloud.postgresExistingSecret" . | default "postgres-secret" -}}
{{- end -}}

{{/*
Key within the PostgreSQL password Secret: "postgres-password" for the chart-managed Secret, or
the trimmed database.postgres.existingSecretPasswordKey when existingSecret is set.
*/}}
{{- define "xmanager-cloud.postgresSecretPasswordKey" -}}
{{- if eq (include "xmanager-cloud.postgresExistingSecret" .) "" -}}
postgres-password
{{- else -}}
{{- $pg := default (dict) (default (dict) .Values.database).postgres -}}
{{- if and (hasKey $pg "existingSecretPasswordKey") (not (kindIs "invalid" $pg.existingSecretPasswordKey)) -}}
{{- toString $pg.existingSecretPasswordKey | trim -}}
{{- end -}}
{{- end -}}
{{- end -}}

{{/*
Validates PostgreSQL secret configuration when database.backend is "postgres":
- Rejects setting both database.postgres.existingSecret and a non-empty database.postgres.password.
- Rejects an empty database.postgres.existingSecretPasswordKey when existingSecret is set.
*/}}
{{- define "xmanager-cloud.validatePostgresSecret" -}}
{{- if eq (include "xmanager-cloud.dbBackend" .) "postgres" -}}
{{- $existing := include "xmanager-cloud.postgresExistingSecret" . -}}
{{- if ne $existing "" -}}
{{- $pg := default (dict) (default (dict) .Values.database).postgres -}}
{{- $password := "" -}}
{{- if and (hasKey $pg "password") (not (kindIs "invalid" $pg.password)) -}}
{{- $password = toString $pg.password -}}
{{- end -}}
{{- if ne $password "" -}}
{{- fail "database.postgres.existingSecret and database.postgres.password are mutually exclusive; unset one of them" -}}
{{- end -}}
{{- if eq (include "xmanager-cloud.postgresSecretPasswordKey" .) "" -}}
{{- fail "database.postgres.existingSecretPasswordKey must be non-empty when database.postgres.existingSecret is set" -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- end -}}

{{/*
Validates database.postgres.maxConns and returns its decimal string when > 0, or "" when unset/0.
Accepts exact whole integers in [0, 2147483647] (int32 max) as numbers or numeric strings.
*/}}
{{- define "xmanager-cloud.postgresMaxConns" -}}
{{- $pg := default (dict) (default (dict) .Values.database).postgres -}}
{{- if and (hasKey $pg "maxConns") (not (kindIs "invalid" $pg.maxConns)) -}}
{{- $raw := $pg.maxConns -}}
{{- if kindIs "string" $raw -}}
{{- $s := trim $raw -}}
{{- if ne $s "" -}}
{{- if not (regexMatch "^[0-9]+$" $s) -}}
{{- fail (printf "database.postgres.maxConns must be a non-negative integer (0..2147483647), got %q" $raw) -}}
{{- end -}}
{{- $digits := regexReplaceAll "^0+" $s "" -}}
{{- if ne $digits "" -}}
{{- if gt (len $digits) 10 -}}
{{- fail (printf "database.postgres.maxConns must be a non-negative integer (0..2147483647), got %q" $raw) -}}
{{- end -}}
{{- $n := int64 $digits -}}
{{- if gt $n 2147483647 -}}
{{- fail (printf "database.postgres.maxConns must be a non-negative integer (0..2147483647), got %q" $raw) -}}
{{- end -}}
{{- printf "%d" $n -}}
{{- end -}}
{{- end -}}
{{- else if or (kindIs "int" $raw) (kindIs "int64" $raw) (kindIs "uint64" $raw) (kindIs "float64" $raw) -}}
{{- $f := float64 $raw -}}
{{- $n := int64 $raw -}}
{{- if or (ne $f (float64 $n)) (lt $n 0) (gt $n 2147483647) -}}
{{- fail (printf "database.postgres.maxConns must be a non-negative integer (0..2147483647), got %v" $raw) -}}
{{- end -}}
{{- if gt $n 0 -}}
{{- printf "%d" $n -}}
{{- end -}}
{{- else -}}
{{- fail (printf "database.postgres.maxConns must be a non-negative integer (0..2147483647), got %v" $raw) -}}
{{- end -}}
{{- end -}}
{{- end -}}

{{/*
PostgreSQL password environment variable for XMC services when database.backend is "postgres".
Consumed by internal/storage/dbconfig.Load from database.postgres.existingSecret when set, or
from the chart-managed postgres-secret Secret rendered by templates/postgres-secret.yaml.
*/}}
{{- define "xmanager-cloud.postgresEnv" -}}
{{- if eq (include "xmanager-cloud.dbBackend" .) "postgres" -}}
{{- include "xmanager-cloud.validatePostgresSecret" . -}}
- name: POSTGRES_PASSWORD
  valueFrom:
    secretKeyRef:
      name: {{ include "xmanager-cloud.postgresSecretName" . | quote }}
      key: {{ include "xmanager-cloud.postgresSecretPasswordKey" . | quote }}
{{- end -}}
{{- end -}}

{{/*
Pod template checksum annotation for the chart-managed PostgreSQL password Secret.
Emitted only when database.backend is "postgres" and database.postgres.existingSecret is empty, so
Spanner and externally managed Secret deployments do not carry an unused annotation.
*/}}
{{- define "xmanager-cloud.postgresSecretChecksumAnnotation" -}}
{{- if and (eq (include "xmanager-cloud.dbBackend" .) "postgres") (eq (include "xmanager-cloud.postgresExistingSecret" .) "") -}}
checksum/postgres-secret: {{ include (print $.Template.BasePath "/postgres-secret.yaml") . | sha256sum }}
{{- end -}}
{{- end -}}

{{/*
Common GCP Secrets Volume definition.
*/}}
{{- define "xmanager-cloud.gcpSecretsVolume" -}}
{{- if (default (dict) (default (dict) .Values.secrets).csi).enabled }}
- name: gcp-secrets-volume
  csi:
    driver: secrets-store-gke.csi.k8s.io
    readOnly: true
    volumeAttributes:
      secretProviderClass: "gcp-secrets-provider"
{{- else }}
- name: gcp-secrets-volume
  projected:
    sources:
    - secret:
        name: backend-oauth-secrets
    {{- $auth := default (dict) .Values.auth }}
    {{- $gac := default .Values.googleApplicationCredentials $auth.googleApplicationCredentials }}
    {{- if $gac }}
    - secret:
        name: gcp-sa-key
        items:
        - key: key.json
          path: key.json
    {{- end }}
{{- end }}
{{- end -}}

{{/*
Reports whether the PostgreSQL schema migration Job should be rendered (database.backend is
"postgres" and database.postgres.runMigrations is true or unset).
*/}}
{{- define "xmanager-cloud.postgresRunMigrations" -}}
{{- $pg := default (dict) (default (dict) .Values.database).postgres -}}
{{- $raw := true -}}
{{- if and (hasKey $pg "runMigrations") (not (kindIs "invalid" $pg.runMigrations)) -}}
{{- $raw = $pg.runMigrations -}}
{{- end -}}
{{- if and (eq (include "xmanager-cloud.dbBackend" .) "postgres") (include "xmanager-cloud.authFlagEnabled" $raw) -}}true{{- end -}}
{{- end -}}

{{/*
Trimmed database.postgres.caCertConfigMap value (empty string when unset or whitespace).
*/}}
{{- define "xmanager-cloud.postgresCaCertConfigMap" -}}
{{- $pg := default (dict) (default (dict) .Values.database).postgres -}}
{{- if and (hasKey $pg "caCertConfigMap") (not (kindIs "invalid" $pg.caCertConfigMap)) -}}
{{- toString $pg.caCertConfigMap | trim -}}
{{- end -}}
{{- end -}}

{{/*
Trimmed database.postgres.caCertKey value (empty string when unset or whitespace).
*/}}
{{- define "xmanager-cloud.postgresCaCertKey" -}}
{{- $pg := default (dict) (default (dict) .Values.database).postgres -}}
{{- if and (hasKey $pg "caCertKey") (not (kindIs "invalid" $pg.caCertKey)) -}}
{{- toString $pg.caCertKey | trim -}}
{{- end -}}
{{- end -}}

{{/*
Reports whether a custom PostgreSQL CA certificate ConfigMap is enabled (database.backend is
"postgres" and database.postgres.caCertConfigMap is non-empty).
*/}}
{{- define "xmanager-cloud.postgresCaCertEnabled" -}}
{{- if and (eq (include "xmanager-cloud.dbBackend" .) "postgres") (ne (include "xmanager-cloud.postgresCaCertConfigMap" .) "") -}}true{{- end -}}
{{- end -}}

{{/*
Normalized database.postgres.sslMode (trimmed and lowercased), defaulting to "verify-full" when
unset, null, or whitespace so Helm validation matches the case-sensitive pgx/v5 and lib/pq drivers.
*/}}
{{- define "xmanager-cloud.postgresSslMode" -}}
{{- $pg := default (dict) (default (dict) .Values.database).postgres -}}
{{- $sslMode := "verify-full" -}}
{{- if and (hasKey $pg "sslMode") (not (kindIs "invalid" $pg.sslMode)) -}}
{{- $trimmed := toString $pg.sslMode | trim -}}
{{- if ne $trimmed "" -}}
{{- $sslMode = lower $trimmed -}}
{{- end -}}
{{- end -}}
{{- $sslMode -}}
{{- end -}}

{{/*
Validates PostgreSQL custom CA certificate configuration when enabled:
- Rejects an empty database.postgres.caCertKey.
- Requires database.postgres.sslMode to be "verify-full" or "verify-ca" because pgx/v5 and lib/pq
  handle PGSSLROOTCERT inconsistently under disable, allow, prefer, and require.
*/}}
{{- define "xmanager-cloud.validatePostgresCaCert" -}}
{{- if include "xmanager-cloud.postgresCaCertEnabled" . -}}
{{- if eq (include "xmanager-cloud.postgresCaCertKey" .) "" -}}
{{- fail "database.postgres.caCertKey must be non-empty when database.postgres.caCertConfigMap is set" -}}
{{- end -}}
{{- $sslMode := include "xmanager-cloud.postgresSslMode" . -}}
{{- if not (has $sslMode (list "verify-full" "verify-ca")) -}}
{{- fail (printf `database.postgres.caCertConfigMap requires database.postgres.sslMode to be "verify-full" or "verify-ca" (got %q); set sslMode accordingly or unset caCertConfigMap` $sslMode) -}}
{{- end -}}
{{- end -}}
{{- end -}}

{{/*
ConfigMap volume projecting database.postgres.caCertKey to ca.crt when a custom PostgreSQL CA
bundle is configured.
*/}}
{{- define "xmanager-cloud.postgresCaVolume" -}}
{{- if include "xmanager-cloud.postgresCaCertEnabled" . -}}
{{- include "xmanager-cloud.validatePostgresCaCert" . -}}
- name: postgres-ca
  configMap:
    name: {{ include "xmanager-cloud.postgresCaCertConfigMap" . | quote }}
    items:
    - key: {{ include "xmanager-cloud.postgresCaCertKey" . | quote }}
      path: ca.crt
{{- end -}}
{{- end -}}

{{/*
Read-only volumeMount exposing the projected custom PostgreSQL CA bundle at /etc/postgres-ca.
*/}}
{{- define "xmanager-cloud.postgresCaVolumeMount" -}}
{{- if include "xmanager-cloud.postgresCaCertEnabled" . -}}
- name: postgres-ca
  mountPath: /etc/postgres-ca
  readOnly: true
{{- end -}}
{{- end -}}

{{/*
Returns "true" when VerticalPodAutoscaler resources should be rendered (vpa.enabled is true or
unset/null/non-map), and "false" when explicitly disabled.
*/}}
{{- define "xmanager-cloud.vpaEnabled" -}}
{{- $vpa := ternary .Values.vpa (dict) (kindIs "map" .Values.vpa) -}}
{{- $raw := true -}}
{{- if and (hasKey $vpa "enabled") (not (kindIs "invalid" $vpa.enabled)) -}}
{{- $raw = $vpa.enabled -}}
{{- end -}}
{{- if eq (include "xmanager-cloud.authFlagEnabled" $raw) "true" -}}true{{- else -}}false{{- end -}}
{{- end -}}

{{/*
Returns "true" when gateway.enabled is true or unset/null/non-map, and "false" when explicitly
disabled. Safely handles nil or scalar overrides of gateway.
*/}}
{{- define "xmanager-cloud.gatewayEnabled" -}}
{{- $gw := ternary .Values.gateway (dict) (kindIs "map" .Values.gateway) -}}
{{- $raw := true -}}
{{- if and (hasKey $gw "enabled") (not (kindIs "invalid" $gw.enabled)) -}}
{{- $raw = $gw.enabled -}}
{{- end -}}
{{- if eq (include "xmanager-cloud.authFlagEnabled" $raw) "true" -}}true{{- else -}}false{{- end -}}
{{- end -}}

{{/*
Returns "true" when GKE-specific Gateway resources (such as HealthCheckPolicy) should be rendered
(gateway.gke.enabled is true or unset/null/non-map), and "false" when explicitly disabled.
*/}}
{{- define "xmanager-cloud.gatewayGkeEnabled" -}}
{{- $gw := ternary .Values.gateway (dict) (kindIs "map" .Values.gateway) -}}
{{- $gke := ternary $gw.gke (dict) (kindIs "map" $gw.gke) -}}
{{- $raw := true -}}
{{- if and (hasKey $gke "enabled") (not (kindIs "invalid" $gke.enabled)) -}}
{{- $raw = $gke.enabled -}}
{{- end -}}
{{- if eq (include "xmanager-cloud.authFlagEnabled" $raw) "true" -}}true{{- else -}}false{{- end -}}
{{- end -}}

{{/*
Trimmed certs.type value (empty string when certs or certs.type is unset, null, or non-map).
*/}}
{{- define "xmanager-cloud.certsType" -}}
{{- $certs := ternary .Values.certs (dict) (kindIs "map" .Values.certs) -}}
{{- if and (hasKey $certs "type") (not (kindIs "invalid" $certs.type)) -}}
{{- toString $certs.type | trim -}}
{{- end -}}
{{- end -}}

{{/*
Trimmed certs.validator.existingSecret value (empty string when unset, null, whitespace, or non-map).
*/}}
{{- define "xmanager-cloud.validatorExistingSecret" -}}
{{- $certs := ternary .Values.certs (dict) (kindIs "map" .Values.certs) -}}
{{- $validator := ternary $certs.validator (dict) (and (hasKey $certs "validator") (kindIs "map" $certs.validator)) -}}
{{- if and (hasKey $validator "existingSecret") (not (kindIs "invalid" $validator.existingSecret)) -}}
{{- toString $validator.existingSecret | trim -}}
{{- end -}}
{{- end -}}

{{/*
Kubernetes Secret name holding the ESS/actuator task signing and verification key pair:
certs.validator.existingSecret when non-empty, otherwise the chart-managed "validation-secret".
*/}}
{{- define "xmanager-cloud.validatorSecretName" -}}
{{- include "xmanager-cloud.validatorExistingSecret" . | default "validation-secret" -}}
{{- end -}}

{{/*
Trimmed gateway.certMap value (empty string when gateway or gateway.certMap is unset, null,
whitespace-only, or non-map).
*/}}
{{- define "xmanager-cloud.gatewayCertMap" -}}
{{- $gw := ternary .Values.gateway (dict) (kindIs "map" .Values.gateway) -}}
{{- if and (hasKey $gw "certMap") (not (kindIs "invalid" $gw.certMap)) -}}
{{- toString $gw.certMap | trim -}}
{{- end -}}
{{- end -}}

{{/*
Trimmed gateway.sslCertificateName value, defaulting to "xmc-grpc-tls" when unset, null,
whitespace-only, or when gateway is not a map.
*/}}
{{- define "xmanager-cloud.gatewaySslCertificateName" -}}
{{- $gw := ternary .Values.gateway (dict) (kindIs "map" .Values.gateway) -}}
{{- $name := "" -}}
{{- if and (hasKey $gw "sslCertificateName") (not (kindIs "invalid" $gw.sslCertificateName)) -}}
{{- $name = toString $gw.sslCertificateName | trim -}}
{{- end -}}
{{- default "xmc-grpc-tls" $name -}}
{{- end -}}

{{/*
Reports whether Gateway-managed TLS certificate templates are active: gateway.enabled is true and
gateway.certMap is empty. Nil-safe and avoids `default true` so explicit false stays false.
*/}}
{{- define "xmanager-cloud.gatewayCertsEnabled" -}}
{{- if and (eq (include "xmanager-cloud.gatewayEnabled" .) "true") (eq (include "xmanager-cloud.gatewayCertMap" .) "") -}}true{{- end -}}
{{- end -}}

{{/*
Validates certs.type when Gateway-managed TLS certificates are active (gateway.enabled is true and
gateway.certMap is empty). Fails closed unless certs.type is one of "gts", "letsencrypt",
"self-signed", or "existing". Scoped to gatewayCertsEnabled so clearing certs.type when the Gateway
is disabled or using Certificate Manager (gateway.certMap) is permitted.
*/}}
{{- define "xmanager-cloud.validateCertsConfig" -}}
{{- if include "xmanager-cloud.gatewayCertsEnabled" . -}}
{{- $certsType := include "xmanager-cloud.certsType" . -}}
{{- if not (has $certsType (list "gts" "letsencrypt" "self-signed" "existing")) -}}
{{- fail (printf `invalid certs.type %q: must be one of "gts", "letsencrypt", "self-signed", or "existing" when gateway.enabled is true and gateway.certMap is empty` $certsType) -}}
{{- end -}}
{{- end -}}
{{- end -}}

{{/*
Cluster metadata ConfigMap entries (XMC_PROJECT_ID, XMC_CLUSTER_NAME, XMC_CLUSTER_LOCATION) for
actuator and reconciler.
- When isDevEnvironment is true, emits all three entries with dev fallbacks.
- When isDevEnvironment is false, emits XMC_CLUSTER_NAME and XMC_CLUSTER_LOCATION whenever set
  (trimmed), and emits XMC_PROJECT_ID only when projectId is a non-placeholder value and both
  clusterName and clusterLocation are set (keeping GKE / CTK v2 ConfigMaps unchanged where CTK v2
  passes a real projectId without clusterName/clusterLocation, so GCE metadata auto-detection is
  never shadowed by either the default placeholder or CTK v2's projectId).
*/}}
{{- define "xmanager-cloud.clusterMetadataConfigData" -}}
{{- $clusterName := "" -}}
{{- if and (hasKey .Values "clusterName") (not (kindIs "invalid" .Values.clusterName)) -}}
{{- $clusterName = toString .Values.clusterName | trim -}}
{{- end -}}
{{- $clusterLocation := "" -}}
{{- if and (hasKey .Values "clusterLocation") (not (kindIs "invalid" .Values.clusterLocation)) -}}
{{- $clusterLocation = toString .Values.clusterLocation | trim -}}
{{- end -}}
{{- $projectId := "" -}}
{{- if and (hasKey .Values "projectId") (not (kindIs "invalid" .Values.projectId)) -}}
{{- $projectId = toString .Values.projectId | trim -}}
{{- end -}}
{{- if .Values.isDevEnvironment -}}
XMC_PROJECT_ID: {{ $projectId | quote }}
XMC_CLUSTER_NAME: {{ $clusterName | default (printf "xmc-%s" (.Values.environment | default "")) | quote }}
XMC_CLUSTER_LOCATION: {{ $clusterLocation | default "local" | quote }}
{{- else -}}
{{- $lines := list -}}
{{- if and (ne $projectId "") (ne $projectId "YOUR_GCP_PROJECT_ID") (ne $clusterName "") (ne $clusterLocation "") -}}
{{- $lines = append $lines (printf "XMC_PROJECT_ID: %s" ($projectId | quote)) -}}
{{- end -}}
{{- if ne $clusterName "" -}}
{{- $lines = append $lines (printf "XMC_CLUSTER_NAME: %s" ($clusterName | quote)) -}}
{{- end -}}
{{- if ne $clusterLocation "" -}}
{{- $lines = append $lines (printf "XMC_CLUSTER_LOCATION: %s" ($clusterLocation | quote)) -}}
{{- end -}}
{{- join "\n" $lines -}}
{{- end -}}
{{- end -}}

{{/*
Returns trimmed string value of key .k in map .m, or "" when unset, null, or whitespace.
*/}}
{{- define "xmanager-cloud.redisField" -}}
{{- $v := get .m .k -}}
{{- if and (hasKey .m .k) (not (kindIs "invalid" $v)) -}}{{- toString $v | trim -}}{{- end -}}
{{- end -}}

{{/*
Trimmed redis.existingSecret (empty when unset, null, whitespace, or non-map).
*/}}
{{- define "xmanager-cloud.redisExistingSecret" -}}
{{- $redis := ternary .Values.redis (dict) (kindIs "map" .Values.redis) -}}
{{- include "xmanager-cloud.redisField" (dict "m" $redis "k" "existingSecret") -}}
{{- end -}}

{{/*
Reports whether Redis TLS is enabled ("true") or disabled (""). Fails closed on non-boolean values.
*/}}
{{- define "xmanager-cloud.redisTlsEnabled" -}}
{{- $redis := ternary .Values.redis (dict) (kindIs "map" .Values.redis) -}}
{{- $tls := ternary $redis.tls (dict) (kindIs "map" $redis.tls) -}}
{{- if and (hasKey $tls "enabled") (not (kindIs "invalid" $tls.enabled)) -}}
{{- $raw := $tls.enabled -}}
{{- if kindIs "bool" $raw -}}{{- if $raw -}}true{{- end -}}
{{- else if kindIs "string" $raw -}}
{{- $s := lower (trim $raw) -}}
{{- if eq $s "true" -}}true{{- else if not (or (eq $s "false") (eq $s "")) -}}{{- fail (printf "invalid redis.tls.enabled value %q: must be true or false" $raw) -}}{{- end -}}
{{- else -}}{{- fail (printf "invalid redis.tls.enabled value %v: must be true or false" $raw) -}}{{- end -}}
{{- end -}}
{{- end -}}

{{/*
Validates Redis address, Secret, and TLS configuration fail-closed.
*/}}
{{- define "xmanager-cloud.validateRedisConfig" -}}
{{- $addr := "" -}}
{{- if and (hasKey .Values "redisAddr") (not (kindIs "invalid" .Values.redisAddr)) -}}{{- $addr = toString .Values.redisAddr -}}{{- end -}}
{{- if or (contains "://" $addr) (contains "@" $addr) (contains "/" $addr) -}}
{{- fail "invalid redisAddr: must be host:port without a URL scheme, path, or embedded credentials; configure TLS via redis.tls.enabled and credentials via redisPassword or redis.existingSecret" -}}
{{- end -}}
{{- if and (hasKey .Values "redis") (not (kindIs "invalid" .Values.redis)) (not (kindIs "map" .Values.redis)) -}}
{{- fail "invalid redis value: must be a map" -}}
{{- end -}}
{{- $redis := ternary .Values.redis (dict) (kindIs "map" .Values.redis) -}}
{{- if and (hasKey $redis "tls") (not (kindIs "invalid" $redis.tls)) (not (kindIs "map" $redis.tls)) -}}
{{- fail "invalid redis.tls value: must be a map (use redis.tls.enabled: true to enable TLS)" -}}
{{- end -}}
{{- $tls := ternary $redis.tls (dict) (kindIs "map" $redis.tls) -}}
{{- $tlsEnabled := include "xmanager-cloud.redisTlsEnabled" . -}}
{{- $existing := include "xmanager-cloud.redisField" (dict "m" $redis "k" "existingSecret") -}}
{{- $pwKey := include "xmanager-cloud.redisField" (dict "m" $redis "k" "existingSecretPasswordKey") -}}
{{- $userKey := include "xmanager-cloud.redisField" (dict "m" $redis "k" "existingSecretUsernameKey") -}}
{{- $username := include "xmanager-cloud.redisField" (dict "m" $redis "k" "username") -}}
{{- if ne $existing "" -}}
{{- $pw := "" -}}
{{- if and (hasKey .Values "redisPassword") (not (kindIs "invalid" .Values.redisPassword)) -}}{{- $pw = toString .Values.redisPassword -}}{{- end -}}
{{- if and (ne $pw "") (ne $pw "YOUR_REDIS_PASSWORD") -}}{{- fail "redis.existingSecret and redisPassword are mutually exclusive; unset redisPassword or leave it at its default placeholder" -}}{{- end -}}
{{- if eq $pwKey "" -}}{{- fail "redis.existingSecretPasswordKey must be non-empty when redis.existingSecret is set" -}}{{- end -}}
{{- end -}}
{{- if ne $userKey "" -}}
{{- if eq $existing "" -}}{{- fail "redis.existingSecretUsernameKey requires redis.existingSecret to be set" -}}{{- end -}}
{{- if ne $username "" -}}{{- fail "redis.existingSecretUsernameKey and redis.username are mutually exclusive; unset one of them" -}}{{- end -}}
{{- end -}}
{{- $caCm := include "xmanager-cloud.redisField" (dict "m" $tls "k" "caCertConfigMap") -}}
{{- $caKey := include "xmanager-cloud.redisField" (dict "m" $tls "k" "caCertKey") -}}
{{- $sni := include "xmanager-cloud.redisField" (dict "m" $tls "k" "serverName") -}}
{{- if ne $tlsEnabled "true" -}}
{{- if ne $caCm "" -}}{{- fail "redis.tls.caCertConfigMap requires redis.tls.enabled to be true" -}}{{- end -}}
{{- if ne $sni "" -}}{{- fail "redis.tls.serverName requires redis.tls.enabled to be true" -}}{{- end -}}
{{- else if and (ne $caCm "") (eq $caKey "") -}}{{- fail "redis.tls.caCertKey must be non-empty when redis.tls.caCertConfigMap is set" -}}{{- end -}}
{{- end -}}

{{/*
Redis credential and TLS environment variables for core umbrella workloads (ess, actuator,
health-service). Consumed by internal/task_queue_redis/redisclient.LoadOptions.
*/}}
{{- define "xmanager-cloud.redisEnv" -}}
{{- include "xmanager-cloud.validateRedisConfig" . -}}
{{- $redis := ternary .Values.redis (dict) (kindIs "map" .Values.redis) -}}
{{- $tls := ternary $redis.tls (dict) (kindIs "map" $redis.tls) -}}
{{- $existing := include "xmanager-cloud.redisField" (dict "m" $redis "k" "existingSecret") -}}
{{- $secretName := default "redis-secret" $existing -}}
{{- $pwKey := ternary "redis-password" (include "xmanager-cloud.redisField" (dict "m" $redis "k" "existingSecretPasswordKey")) (eq $existing "") -}}
{{- $userKey := include "xmanager-cloud.redisField" (dict "m" $redis "k" "existingSecretUsernameKey") -}}
{{- $username := include "xmanager-cloud.redisField" (dict "m" $redis "k" "username") -}}
- name: REDIS_PASSWORD
  valueFrom:
    secretKeyRef:
      name: {{ $secretName | quote }}
      key: {{ $pwKey | quote }}
{{- if ne $userKey "" }}
- name: REDIS_USERNAME
  valueFrom:
    secretKeyRef:
      name: {{ $secretName | quote }}
      key: {{ $userKey | quote }}
{{- else if ne $username "" }}
- name: REDIS_USERNAME
  value: {{ $username | quote }}
{{- end -}}
{{- if eq (include "xmanager-cloud.redisTlsEnabled" .) "true" }}
- name: REDIS_TLS_ENABLED
  value: "true"
{{- if ne (include "xmanager-cloud.redisField" (dict "m" $tls "k" "caCertConfigMap")) "" }}
- name: REDIS_TLS_CA_CERT_FILE
  value: "/etc/redis-ca/ca.crt"
{{- end -}}
{{- with (include "xmanager-cloud.redisField" (dict "m" $tls "k" "serverName")) }}
- name: REDIS_TLS_SERVER_NAME
  value: {{ . | quote }}
{{- end -}}
{{- end -}}
{{- end -}}

{{/*
Pod template checksum annotation for the chart-managed Redis password Secret (omitted when
redis.existingSecret is set).
*/}}
{{- define "xmanager-cloud.redisSecretChecksumAnnotation" -}}
{{- if eq (include "xmanager-cloud.redisExistingSecret" .) "" -}}
checksum/redis-secret: {{ include (print $.Template.BasePath "/ess/redis.yaml") . | sha256sum }}
{{- end -}}
{{- end -}}

{{/*
ConfigMap volume projecting redis.tls.caCertKey to ca.crt when Redis TLS with a custom CA bundle
is configured.
*/}}
{{- define "xmanager-cloud.redisCaVolume" -}}
{{- $redis := ternary .Values.redis (dict) (kindIs "map" .Values.redis) -}}
{{- $tls := ternary $redis.tls (dict) (kindIs "map" $redis.tls) -}}
{{- $caCm := include "xmanager-cloud.redisField" (dict "m" $tls "k" "caCertConfigMap") -}}
{{- if and (eq (include "xmanager-cloud.redisTlsEnabled" .) "true") (ne $caCm "") -}}
{{- include "xmanager-cloud.validateRedisConfig" . -}}
- name: redis-ca
  configMap:
    name: {{ $caCm | quote }}
    items:
    - key: {{ include "xmanager-cloud.redisField" (dict "m" $tls "k" "caCertKey") | quote }}
      path: ca.crt
{{- end -}}
{{- end -}}

{{/*
Read-only volumeMount exposing the projected custom Redis CA bundle at /etc/redis-ca.
*/}}
{{- define "xmanager-cloud.redisCaVolumeMount" -}}
{{- $redis := ternary .Values.redis (dict) (kindIs "map" .Values.redis) -}}
{{- $tls := ternary $redis.tls (dict) (kindIs "map" $redis.tls) -}}
{{- if and (eq (include "xmanager-cloud.redisTlsEnabled" .) "true") (ne (include "xmanager-cloud.redisField" (dict "m" $tls "k" "caCertConfigMap")) "") -}}
- name: redis-ca
  mountPath: /etc/redis-ca
  readOnly: true
{{- end -}}
{{- end -}}

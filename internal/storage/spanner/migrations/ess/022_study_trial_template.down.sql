-- Copyright 2026 Google LLC
--
-- Licensed under the Apache License, Version 2.0 (the "License");
-- you may not use this file except in compliance with the License.
-- You may obtain a copy of the License at
--
--      http://www.apache.org/licenses/LICENSE-2.0
--
-- Unless required by applicable law or agreed to in writing, software
-- distributed under the License is distributed on an "AS IS" BASIS,
-- WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
-- See the License for the specific language governing permissions and
-- limitations under the License.

-- Remove TrialTemplate from the SQL-exposed proto bundle (matching 005_urlartifact.down.sql and
-- 006_chartartifact.down.sql). Cloud Spanner only blocks ALTER PROTO BUNDLE DELETE when a SQL
-- schema object (table column, generated column, index, or view) directly uses the deleted type;
-- transitive protobuf field types on bundled messages (such as JobSetExecutable on Executable) stay
-- resolved through Spanner's internal FileDescriptorSet.
--
-- As in 021_experiment_level_charts.down.sql, the backward-compatible StudyConfig descriptor is
-- left as-is because down migrations execute with the embedded ess_messages.pb of the post-022
-- binary (where StudyConfig still declares field 7, so ALTER PROTO BUNDLE UPDATE cannot remove that
-- field). If field 7 must also be stripped from StudyConfig after rolling back binaries, run
-- `ALTER PROTO BUNDLE UPDATE (cloud.xmanager.v1.StudyConfig)` using a pre-022 migrator binary.
ALTER PROTO BUNDLE DELETE (
  cloud.xmanager.v1.TrialTemplate
);

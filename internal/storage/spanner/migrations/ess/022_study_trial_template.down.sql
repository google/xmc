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

-- Removes TrialTemplate from the bundle. Verified on live Cloud Spanner: the DELETE succeeds while
-- StudyConfig stays bundled (its previously registered descriptor is retained), so no pre-rollback
-- descriptor update is needed. Roll back service binaries first as usual.
ALTER PROTO BUNDLE DELETE (cloud.xmanager.v1.TrialTemplate);

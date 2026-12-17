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

-- Remove TrialTemplate from the SQL proto bundle (as in 005/006). Like 021, StudyConfig's
-- backward-compatible descriptor is left as-is because down runs with post-022 ess_messages.pb
-- (to strip field 7 after rolling back binaries, run UPDATE (StudyConfig) with a pre-022 binary).
ALTER PROTO BUNDLE DELETE (
  cloud.xmanager.v1.TrialTemplate
);

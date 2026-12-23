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

-- Enforces per-experiment trial_id uniqueness for STUDY work units while allowing NULL TrialId
-- values on STANDARD work units. Leads with BitReversedXid to match WorkUnits' primary key
-- (BitReversedXid, WorkUnitId) and allow interleaving in Experiments.
CREATE UNIQUE NULL_FILTERED INDEX WorkUnitsByExperimentAndTrialId ON WorkUnits (BitReversedXid, TrialId), INTERLEAVE IN Experiments;

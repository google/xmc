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

-- Restores the pre-022 definitions, which leave 9=DESCHEDULING out of both columns.
DROP INDEX WorkUnitsByQueueAndPosition;

ALTER TABLE WorkUnits DROP COLUMN IsPendingOrRunningJob, DROP COLUMN SortPhase;

ALTER TABLE WorkUnits
  ADD COLUMN IsPendingOrRunningJob BOOLEAN GENERATED ALWAYS AS (CASE WHEN ExecutionState IN (1, 2, 3, 4) THEN TRUE ELSE NULL END) STORED,
  ADD COLUMN SortPhase BIGINT GENERATED ALWAYS AS (CASE WHEN ExecutionState IN (1, 3, 4) THEN 1 WHEN ExecutionState IN (2) THEN 0 ELSE -1 END) STORED;

CREATE INDEX WorkUnitsByQueueAndPosition ON WorkUnits (QueueName, SortPhase DESC, PositionInQueue ASC, CreateTime ASC, WorkUnitId ASC, Xid ASC)
  INCLUDE (IsPendingOrRunningJob) WHERE IsPendingOrRunningJob IS NOT NULL;

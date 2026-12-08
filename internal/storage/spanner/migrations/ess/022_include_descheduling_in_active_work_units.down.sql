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

-- Restore the pre-022 definitions, which leave DESCHEDULING out of the ROD active-job columns.
DROP INDEX WorkUnitsByQueueAndPosition;

ALTER TABLE WorkUnits DROP COLUMN IsPendingOrRunningJob;
ALTER TABLE WorkUnits DROP COLUMN SortPhase;

ALTER TABLE WorkUnits ADD COLUMN IsPendingOrRunningJob BOOL AS (
  IF(ExecutionState IN ('SCHEDULING', 'STARTING', 'RUNNING', 'INITIALIZING'), TRUE, NULL)
) STORED;

ALTER TABLE WorkUnits ADD COLUMN SortPhase INT64 AS (
  CASE
    WHEN ExecutionState IN ('RUNNING', 'STARTING', 'INITIALIZING') THEN 1
    WHEN ExecutionState IN ('SCHEDULING') THEN 0
    ELSE -1
  END
) STORED;

CREATE INDEX WorkUnitsByQueueAndPosition
ON WorkUnits (
  QueueName,
  SortPhase DESC,
  PositionInQueue ASC,
  CreateTime ASC,
  WorkUnitId ASC,
  Xid ASC
) STORING (
  IsPendingOrRunningJob
) WHERE IsPendingOrRunningJob IS NOT NULL;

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

-- ExperimentStatus has been bundled since 001; refresh its bundled descriptor so that it includes
-- study_finalization_pending.
ALTER PROTO BUNDLE UPDATE (cloud.xmanager.v1.ExperimentStatus);

-- ExperimentStatus.study_finalization_pending. NULL (rows written before this column existed) reads
-- and filters as FALSE. The column has no DEFAULT because the Spanner emulator re-applies DEFAULT
-- values to columns omitted from Update mutations on tables with a generated primary key, which
-- would reset the flag on every metadata/resources update.
ALTER TABLE Experiments ADD COLUMN StudyFinalizationPending BOOL;

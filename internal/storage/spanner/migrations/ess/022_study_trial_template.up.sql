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

-- Trial workload template embedded in StudyConfig.trial_template.
ALTER PROTO BUNDLE INSERT (
  cloud.xmanager.v1.TrialTemplate
);

-- StudyConfig has been bundled since 019; refresh its bundled descriptor so that it includes
-- trial_template (Executable and Priority are already bundled).
ALTER PROTO BUNDLE UPDATE (cloud.xmanager.v1.StudyConfig);

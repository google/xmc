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

CREATE TABLE ArtifactCharts (
  Xid BIGINT NOT NULL,
  WorkUnitId BIGINT,
  ArtifactId BIGINT NOT NULL,
  ArtifactChartId TEXT NOT NULL,
  ChartId TEXT NOT NULL,
  CreatedAt TIMESTAMPTZ NOT NULL,
  PRIMARY KEY (Xid, ArtifactId, ArtifactChartId),
  FOREIGN KEY (Xid, ArtifactId) REFERENCES Artifacts (Xid, ArtifactId) ON DELETE CASCADE,
  CONSTRAINT FK_ArtifactChart_ChartId FOREIGN KEY (ChartId) REFERENCES Charts (ChartId)
);

CREATE INDEX ArtifactChartsByChartId ON ArtifactCharts (ChartId);

// Copyright 2026 Google LLC
//
// Licensed under the Apache License, Version 2.0 (the "License");
// you may not use this file except in compliance with the License.
// You may obtain a copy of the License at
//
//	http://www.apache.org/licenses/LICENSE-2.0
//
// Unless required by applicable law or agreed to in writing, software
// distributed under the License is distributed on an "AS IS" BASIS,
// WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
// See the License for the specific language governing permissions and
// limitations under the License.

package metricsquery

import (
	"context"
	"errors"
	"fmt"
)

// ErrUnsupportedBackend is returned by queries that a metrics store does not implement.
var ErrUnsupportedBackend = errors.New("query not supported by this metrics backend")

// clickHouseLatestObjectiveSQL reads the objective of one work unit execution: the newest value of
// each job and replica at the highest step of the execution, summed with the number of
// contributing replicas so the caller can average them. Placeholders: table, table.
const clickHouseLatestObjectiveSQL = `
	SELECT sum(value) AS total, count() AS replicas
	FROM (
		SELECT argMax(metric_value, timestamp) AS value
		FROM %s
		WHERE xid = ? AND work_unit_id = ? AND execution_id = ? AND metric_name = ?
			AND step = (
				SELECT max(step)
				FROM %s
				WHERE xid = ? AND work_unit_id = ? AND execution_id = ? AND metric_name = ?
			)
		GROUP BY job_name, replica_id
	);
`

// QueryLatestObjective returns the objective value that execution executionID of work unit
// workUnitID of experiment xid reported for metric: its latest step, averaged across the jobs and
// replicas that reported it. Scoping to one execution keeps a restarted work unit from returning
// the value of an earlier execution. It reports false when the execution never reported the
// metric. Only ClickHouse is supported; BigQuery returns ErrUnsupportedBackend.
func (q *Querier) QueryLatestObjective(ctx context.Context, xid, workUnitID, executionID int64, metric string) (float64, bool, error) {
	if q.backend.dialect() != dialectClickHouse {
		return 0, false, ErrUnsupportedBackend
	}
	query := fmt.Sprintf(clickHouseLatestObjectiveSQL, q.table, q.table)
	args := []any{xid, workUnitID, executionID, metric, xid, workUnitID, executionID, metric}
	totals, err := queryAll(ctx, q.backend, "latest objective", query, args, scanObjectiveTotal)
	if err != nil {
		return 0, false, err
	}
	if len(totals) == 0 || totals[0].replicas == 0 {
		return 0, false, nil
	}
	return totals[0].total / float64(totals[0].replicas), true, nil
}

// objectiveTotal is the sum of the latest objective values and the number of replicas reporting.
type objectiveTotal struct {
	total    float64
	replicas uint64
}

func scanObjectiveTotal(r rows) (objectiveTotal, error) {
	var t objectiveTotal
	err := r.Scan(&t.total, &t.replicas)
	return t, err
}

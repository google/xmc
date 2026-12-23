// Copyright 2026 Google LLC
//
// Licensed under the Apache License, Version 2.0 (the "License");
// you may not use this file except in compliance with the License.
// You may obtain a copy of the License at
//
//      http://www.apache.org/licenses/LICENSE-2.0
//
// Unless required by applicable law or agreed to in writing, software
// distributed under the License is distributed on an "AS IS" BASIS,
// WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
// See the License for the specific language governing permissions and
// limitations under the License.

import type {
  GetSchedulingStatusResponse,
  HealthStatusResponse,
  ListConfigEntriesResponse,
  UserInfoResponse,
} from 'app/protos/health_service';
import type {
  BatchGetQueueSecondaryDataResponse,
  ClusterQueueSecondaryMetrics,
  DashboardJob,
  GetRunningAndPendingJobsResponse,
  GetSubmitQueueResponse,
  ListClusterQueuesResponse,
} from 'app/protos/rod';
import type { UserResponse } from 'app/service/auth.service';
import {
  type ChartData,
  type Dashboard,
  type ListChartsResponse,
  type ListDashboardsResponse,
  MetricPolarity,
  type PlotData,
  PlotType,
} from 'app/service/dashboard_models';
import {
  createMockComparisonCharts,
  createMockComparisonDashboard,
  createMockDashboardList,
  createMockPlots,
} from 'app/testing/mock_dashboards';

export const MOCK_USER: UserResponse = {
  email: 'admin@google.com',
  name: 'Test User',
  pictureUrl: '',
  sessionExpiresAt: 9999999999,
  allowedDomains: ['google.com'],
};

export const MOCK_USER_INFO: UserInfoResponse = {
  userEmail: 'admin@google.com',
  privileges: ['PRIVILEGE_ACCESS_ADMIN_PANEL'],
};

export const MOCK_HEALTH_STATUS: HealthStatusResponse = {
  healthState: 'HEALTH_STATE_UNHEALTHY',
  systemInfo: {
    appVersion: '1.5.1',
    buildVersion: 'v1.5.1-build.42',
    essDbSchemaVersion: '3',
    xidDbSchemaVersion: '1',
    observabilityUrl: 'https://monitoring.xmc.internal',
    isSchedulingPaused: false,
  },
  components: [
    {
      name: 'actuator-deployment',
      type: 'COMPONENT_TYPE_CORE_SERVICE',
      healthState: 'HEALTH_STATE_HEALTHY',
    },
    {
      name: 'experiment-state-server-deployment',
      type: 'COMPONENT_TYPE_CORE_SERVICE',
      healthState: 'HEALTH_STATE_UNHEALTHY',
      errorMessage:
        'Error: Connection timeout to Spanner experiment-db after 5000ms. Retrying in 30s.',
    },
    {
      name: 'xid-service-deployment',
      type: 'COMPONENT_TYPE_CORE_SERVICE',
      healthState: 'HEALTH_STATE_HEALTHY',
    },
    {
      name: 'Cloud Spanner (experiment-db)',
      type: 'COMPONENT_TYPE_EXTERNAL_DEPENDENCY',
      healthState: 'HEALTH_STATE_HEALTHY',
    },
    {
      name: 'Cloud Tasks',
      type: 'COMPONENT_TYPE_EXTERNAL_DEPENDENCY',
      healthState: 'HEALTH_STATE_HEALTHY',
    },
    {
      name: 'Internal Git Provider',
      type: 'COMPONENT_TYPE_CUSTOM_COMPONENT',
      healthState: 'HEALTH_STATE_HEALTHY',
      stability: 'STABLE',
    },
    {
      name: 'Metrics Collector',
      type: 'COMPONENT_TYPE_CUSTOM_COMPONENT',
      healthState: 'HEALTH_STATE_HEALTHY',
      stability: 'PREVIEW',
    },
    {
      name: 'Custom GPU Profiler',
      type: 'COMPONENT_TYPE_CUSTOM_COMPONENT',
      healthState: 'HEALTH_STATE_HEALTHY',
      stability: 'EXPERIMENTAL',
    },
  ],
  healthCheckTime: { seconds: 1717804800, nanos: 0 },
};

export const MOCK_HEALTHY_STATUS: HealthStatusResponse = {
  ...MOCK_HEALTH_STATUS,
  healthState: 'HEALTH_STATE_HEALTHY',
  components: (MOCK_HEALTH_STATUS.components ?? []).map(({ errorMessage: _unused, ...comp }) => ({
    ...comp,
    healthState: 'HEALTH_STATE_HEALTHY',
  })),
  healthCheckTime: { seconds: 1717805100, nanos: 0 },
};

export const MOCK_CONFIGS: ListConfigEntriesResponse = {
  configGroups: [
    {
      displayName: 'Main Configuration',
      configs: [
        { key: 'spannerUrl', value: 'spanner.googleapis.com/projects/xmanager-prod' },
        { key: 'maxConcurrentWorkloads', value: '500' },
      ],
    },
  ],
};

export const MOCK_MULTI_GROUP_CONFIGS: ListConfigEntriesResponse = {
  configGroups: [
    ...(MOCK_CONFIGS.configGroups ?? []),
    {
      displayName: 'Scheduler & Queue Limits',
      configs: [
        { key: 'defaultClusterQueue', value: 'gpu-cluster-queue' },
        { key: 'maxPendingWorkUnitsPerQueue', value: '200' },
      ],
    },
  ],
};

export const MOCK_CLUSTER_QUEUES: ListClusterQueuesResponse = {
  queues: [
    {
      queueName: 'gpu-cluster-queue',
      queueCapacity: [{ resourceType: 'nvidia.com/gpu', totalCapacity: 64, freeCapacity: 56 }],
    },
    {
      queueName: 'cpu-cluster-queue',
      queueCapacity: [{ resourceType: 'cpu', totalCapacity: 512, freeCapacity: 448 }],
    },
  ],
};

const MOCK_JOBS: DashboardJob[] = [
  {
    xid: 10293841,
    workUnitId: 1,
    experimentTitle: 'llama-finetune-sweep',
    status: 'RUNNING',
    runningDurationSeconds: 51720,
    priority: 100,
    requestedResources: [{ resourceType: 'nvidia.com/gpu', count: 8 }],
    user: 'jdoe@google.com',
  },
  {
    xid: 10293842,
    workUnitId: 2,
    status: 'PENDING',
    priority: 50,
    requestedResources: [{ resourceType: 'nvidia.com/gpu', count: 4 }],
    user: 'jdoe@google.com',
  },
];

const MOCK_PREDICTABILITY_DATA: Record<string, ClusterQueueSecondaryMetrics> = {
  'gpu-cluster-queue': {
    queuePredictability: [
      {
        velocityRange: 'RANGE_PRESET_LAST_HOUR',
        jobVelocity: 12.5,
        resourceVelocity: { resourceType: 'nvidia.com/gpu', velocity: 100 },
        pendingJobs: 3,
        pendingResourceRequests: { resourceType: 'nvidia.com/gpu', count: 24 },
      },
      {
        velocityRange: 'RANGE_PRESET_LAST_DAY',
        jobVelocity: 8.4,
        resourceVelocity: { resourceType: 'nvidia.com/gpu', velocity: 67.2 },
        pendingJobs: 3,
        pendingResourceRequests: { resourceType: 'nvidia.com/gpu', count: 24 },
      },
      {
        velocityRange: 'RANGE_PRESET_LAST_WEEK',
        jobVelocity: 6.1,
        resourceVelocity: { resourceType: 'nvidia.com/gpu', velocity: 48.8 },
        pendingJobs: 3,
        pendingResourceRequests: { resourceType: 'nvidia.com/gpu', count: 24 },
      },
    ],
  },
  'cpu-cluster-queue': {
    queuePredictability: [
      {
        velocityRange: 'RANGE_PRESET_LAST_HOUR',
        jobVelocity: 5.0,
        resourceVelocity: { resourceType: 'cpu', velocity: 40 },
        pendingJobs: 2,
        pendingResourceRequests: { resourceType: 'cpu', count: 16 },
      },
      {
        velocityRange: 'RANGE_PRESET_LAST_DAY',
        jobVelocity: 4.2,
        resourceVelocity: { resourceType: 'cpu', velocity: 33.6 },
        pendingJobs: 2,
        pendingResourceRequests: { resourceType: 'cpu', count: 16 },
      },
      {
        velocityRange: 'RANGE_PRESET_LAST_WEEK',
        jobVelocity: 3.5,
        resourceVelocity: { resourceType: 'cpu', velocity: 28 },
        pendingJobs: 2,
        pendingResourceRequests: { resourceType: 'cpu', count: 16 },
      },
    ],
  },
};

export const MOCK_SCHEDULING_STATUS: GetSchedulingStatusResponse = {
  isSchedulingPaused: false,
};

export const MOCK_QUEUE_JOBS_RESPONSE: GetRunningAndPendingJobsResponse = {
  jobs: MOCK_JOBS,
  totalQueueSize: MOCK_JOBS.length,
  userAllocations: [
    {
      user: 'jdoe@google.com',
      resourceType: 'nvidia.com/gpu',
      runningUnits: 8,
      pendingUnits: 4,
    },
  ],
};

export const MOCK_SUBMIT_QUEUE_RESPONSE: GetSubmitQueueResponse = {
  submitQueue: 'gpu-local-queue',
};

export const MOCK_SECONDARY_DATA_RESPONSE: BatchGetQueueSecondaryDataResponse = {
  queuePredictability: MOCK_PREDICTABILITY_DATA,
};

export const MOCK_DASHBOARDS_LIST: ListDashboardsResponse = {
  dashboards: createMockDashboardList(),
};

export const MOCK_COMPARISON_DASHBOARD: Dashboard = createMockComparisonDashboard();

export const MOCK_COMPARISON_CHARTS_RESPONSE: ListChartsResponse = {
  charts: createMockComparisonCharts(),
};

interface ComparisonRunMetrics {
  readonly chartId: string;
  readonly xid: number;
  readonly label: string;
  readonly isBaseline: boolean;
  readonly lossCurve: readonly number[];
  readonly accCurve: readonly number[];
  readonly baselineLoss?: number;
  readonly baselineAcc?: number;
}

function buildPlotDataFromSpec(plotId: string, metrics: ComparisonRunMetrics): PlotData {
  const steps = [0, 250, 500, 750, 1000];
  const latestLoss = metrics.lossCurve[metrics.lossCurve.length - 1];
  const latestAcc = metrics.accCurve[metrics.accCurve.length - 1];

  if (plotId === 'val_loss_kpi') {
    return {
      plotId,
      type: PlotType.SUMMARY_BOX,
      summaryData: {
        metricName: 'val/loss',
        latestValue: latestLoss,
        baselineValue: metrics.baselineLoss,
        deltaVsBaseline:
          metrics.baselineLoss !== undefined ? latestLoss - metrics.baselineLoss : undefined,
        polarity: MetricPolarity.LOWER_IS_BETTER,
      },
    };
  }
  if (plotId === 'train_acc_kpi') {
    return {
      plotId,
      type: PlotType.SUMMARY_BOX,
      summaryData: {
        metricName: 'train/accuracy',
        latestValue: latestAcc,
        baselineValue: metrics.baselineAcc,
        deltaVsBaseline:
          metrics.baselineAcc !== undefined ? latestAcc - metrics.baselineAcc : undefined,
        polarity: MetricPolarity.HIGHER_IS_BETTER,
      },
    };
  }
  const isLossCurve = plotId === 'loss_vs_steps';
  const values = isLossCurve ? metrics.lossCurve : metrics.accCurve;
  return {
    plotId,
    type: PlotType.SCATTER,
    scatterSeries: {
      metricName: isLossCurve ? 'val/loss' : 'train/accuracy',
      xid: metrics.xid,
      seriesLabel: metrics.label,
      isBaseline: metrics.isBaseline,
      points: steps.map((step, idx) => ({ step, avgValue: values[idx] })),
    },
  };
}

function createComparisonChartData(metrics: ComparisonRunMetrics): ChartData {
  return {
    name: `experiments/${metrics.xid}/charts/${metrics.chartId}`,
    xid: metrics.xid,
    wid: 1,
    plotsData: createMockPlots().map((plot) => buildPlotDataFromSpec(plot.plotId ?? '', metrics)),
  };
}

export const MOCK_BASELINE_CHART_DATA: ChartData = createComparisonChartData({
  chartId: 'baseline',
  xid: 234911122,
  label: 'VCC Baseline',
  isBaseline: true,
  lossCurve: [1.42, 0.96, 0.68, 0.51, 0.42],
  accCurve: [0.52, 0.69, 0.79, 0.85, 0.884],
});

export const MOCK_TUNED_V1_CHART_DATA: ChartData = createComparisonChartData({
  chartId: 'tuned_v1',
  xid: 234911123,
  label: 'VCC tuned_v1',
  isBaseline: false,
  lossCurve: [1.38, 0.84, 0.56, 0.41, 0.34],
  accCurve: [0.54, 0.74, 0.84, 0.895, 0.921],
  baselineLoss: 0.42,
  baselineAcc: 0.884,
});

export const MOCK_TUNED_V2_CHART_DATA: ChartData = createComparisonChartData({
  chartId: 'tuned_v2',
  xid: 234911124,
  label: 'VCC tuned_v2',
  isBaseline: false,
  lossCurve: [1.35, 0.78, 0.49, 0.35, 0.29],
  accCurve: [0.55, 0.77, 0.875, 0.924, 0.946],
  baselineLoss: 0.42,
  baselineAcc: 0.884,
});

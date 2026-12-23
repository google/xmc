// Copyright 2026 Google LLC
//
// Licensed under the Apache License, Version 2.0 (the "License");
// you may not use this file except in compliance with the License.
// You may obtain a copy of the License at
//
//     http://www.apache.org/licenses/LICENSE-2.0
//
// Unless required by applicable law or agreed to in writing, software
// distributed under the License is distributed on an "AS IS" BASIS,
// WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
// See the License for the specific language governing permissions and
// limitations under the License.

import { DatePipe } from '@angular/common';
import {
  ChangeDetectionStrategy,
  Component,
  computed,
  effect,
  ElementRef,
  inject,
  input,
  OnDestroy,
  signal,
  untracked,
  viewChild,
} from '@angular/core';
import { toObservable, toSignal } from '@angular/core/rxjs-interop';
import { MatIconModule } from '@angular/material/icon';
import { MatTableModule } from '@angular/material/table';
import { RouterLink } from '@angular/router';
import * as echarts from 'echarts';
import { BehaviorSubject, catchError, combineLatest, of, switchMap, tap } from 'rxjs';

import { buildParallelCoordinatesOption } from 'app/common/components/dashboard/parallel_coordinates_options_builder';
import { ErrorBannerComponent } from 'app/common/components/error_banner/error_banner';
import { LoadingBar } from 'app/common/components/loading_bar/loading_bar';
import { StatusChip, StatusOption } from 'app/common/components/status_chip/status_chip';
import {
  ParallelAxis,
  ParallelCoordinatesData,
  PlotType,
  RunTrajectory,
  TrajectoryWorkUnitState,
} from 'app/service/dashboard_models';
import { buildStudyChartName } from 'app/service/dashboard_normalizer';
import { DashboardService } from 'app/service/dashboard_service';
import { FeatureFlagService } from 'app/service/feature_flag_service';

import { WorkUnitsTable } from '../work_units_table/work_units_table';

const TRAJECTORY_STATUS_MAP: Readonly<Record<TrajectoryWorkUnitState, StatusOption>> = {
  WORK_UNIT_STATE_UNSPECIFIED: StatusOption.UNKNOWN,
  INITIALIZING: StatusOption.INITIALIZING,
  SCHEDULING: StatusOption.SCHEDULING,
  STARTING: StatusOption.STARTING,
  RUNNING: StatusOption.RUNNING,
  PARTIALLY_FAILED: StatusOption.FAILED,
  STOPPING: StatusOption.STOPPING,
  RESTARTING: StatusOption.RESTARTING,
  STOPPED: StatusOption.STOPPED,
  DESCHEDULING: StatusOption.DESCHEDULING,
  COMPLETED: StatusOption.COMPLETED,
  FAILED: StatusOption.FAILED,
  SCHEDULING_PAUSED: StatusOption.SCHEDULING_PAUSED,
};

/** Study-level parallel coordinates chart and single-RPC trajectories table. */
@Component({
  selector: 'xmc-parallel-coordinates-dashboard',
  standalone: true,
  templateUrl: './parallel_coordinates_dashboard.ng.html',
  styles: [
    `
      :host {
        display: block;
      }
      .dashboard-disabled-notice {
        display: flex;
        align-items: center;
        gap: 8px;
        padding: 10px 16px;
        margin-bottom: 12px;
        border-radius: 8px;
        background: #f1f3f4;
        color: #3c4043;
        font-size: 13px;
      }
      .fallback-container,
      .study-dashboard-container {
        display: flex;
        flex-direction: column;
        gap: 12px;
      }
      .parallel-chart-canvas {
        width: 100%;
        height: 360px;
      }
      .trajectories-table {
        width: 100%;
      }
      .work-unit-link {
        color: #1a73e8;
        text-decoration: none;
        font-weight: 500;
      }
      .objective-value {
        font-family: 'Roboto Mono', monospace;
      }
      .absent-value {
        color: #9aa0a6;
      }
      .no-trajectories-cell {
        padding: 16px;
        text-align: center;
        color: #5f6368;
      }
    `,
  ],
  changeDetection: ChangeDetectionStrategy.OnPush,
  imports: [
    DatePipe,
    ErrorBannerComponent,
    LoadingBar,
    MatIconModule,
    MatTableModule,
    RouterLink,
    StatusChip,
    WorkUnitsTable,
  ],
})
export class ParallelCoordinatesDashboard implements OnDestroy {
  readonly xid = input.required<string>();
  readonly chartCanvas = viewChild<ElementRef<HTMLDivElement>>('chartCanvas');

  private readonly dashboardService = inject(DashboardService);
  private readonly featureFlagService = inject(FeatureFlagService);
  private readonly refreshTrigger$ = new BehaviorSubject<void>(undefined);
  private chartInstance?: echarts.ECharts;
  private resizeObserver?: ResizeObserver;
  private resizeAnimationId: number | null = null;
  private lastWidth = 0;

  protected readonly isDashboardEnabled = this.featureFlagService.isPerformanceDashboardEnabled;
  protected readonly isLoading = signal<boolean>(false);
  protected readonly fallbackNotice = signal<string | null>(null);

  private readonly chartData = toSignal(
    combineLatest([toObservable(this.xid), this.refreshTrigger$]).pipe(
      switchMap(([xid]) => this.fetchStudyChartData(xid)),
    ),
  );

  protected readonly parallelData = computed<ParallelCoordinatesData | undefined>(() => {
    const plots = this.chartData()?.plotsData ?? [];
    const plot =
      plots.find((p) => p.type === PlotType.PARALLEL_COORDINATES || p.parallelCoordinatesData) ??
      plots[0];
    return plot?.parallelCoordinatesData ?? plot?.content?.parallelCoordinatesData;
  });

  protected readonly axes = computed<readonly ParallelAxis[]>(
    () => this.parallelData()?.axes ?? [],
  );
  protected readonly displayedColumns = computed<readonly string[]>(() => [
    'wid',
    'state',
    ...this.axes().map((a) => `param_${a.parameterId}`),
    ...(this.parallelData()?.objective ? ['objective'] : []),
    'created',
    'completed',
  ]);

  constructor() {
    effect(() => {
      const canvasEl = this.chartCanvas()?.nativeElement;
      const data = this.parallelData();
      if (canvasEl && data) {
        untracked(() => this.ensureAndRenderChart(canvasEl, data));
        return;
      }
      this.cleanupChart();
    });
  }

  ngOnDestroy(): void {
    this.cleanupChart();
  }

  refresh(): void {
    if (this.isDashboardEnabled) this.refreshTrigger$.next();
  }

  protected getStatusOption(state: TrajectoryWorkUnitState): StatusOption {
    return TRAJECTORY_STATUS_MAP[state] ?? StatusOption.UNKNOWN;
  }

  protected formatParamValue(trajectory: RunTrajectory, axis: ParallelAxis): string | null {
    if (axis.categoricalValues !== undefined) {
      if (!Object.prototype.hasOwnProperty.call(trajectory.categoricalValues, axis.parameterId))
        return null;
      const val = trajectory.categoricalValues[axis.parameterId];
      return val === '' ? '""' : val;
    }
    return Object.prototype.hasOwnProperty.call(trajectory.numericValues, axis.parameterId)
      ? String(trajectory.numericValues[axis.parameterId])
      : null;
  }

  private fetchStudyChartData(xid: string) {
    if (!this.isDashboardEnabled || !xid) {
      this.isLoading.set(false);
      return of(undefined);
    }
    this.isLoading.set(true);
    this.fallbackNotice.set(null);
    return this.dashboardService.getChartData({ name: buildStudyChartName(xid) }).pipe(
      tap(() => this.isLoading.set(false)),
      catchError((err: { status?: number; message?: string }) => {
        this.isLoading.set(false);
        this.fallbackNotice.set(
          err?.status === 404
            ? 'Study parallel coordinates chart is still being provisioned or is unavailable. Showing work units table.'
            : err?.message ||
                'Failed to load study parallel coordinates chart. Showing work units table.',
        );
        return of(undefined);
      }),
    );
  }

  private ensureAndRenderChart(canvasEl: HTMLDivElement, data: ParallelCoordinatesData): void {
    if (this.chartInstance && this.chartInstance.getDom() !== canvasEl) {
      this.cleanupChart();
    }
    if (!this.chartInstance) {
      this.chartInstance = echarts.init(canvasEl);
      if (typeof ResizeObserver !== 'undefined') {
        this.resizeObserver = new ResizeObserver((entries) => {
          const width = Math.round(entries[0]?.contentRect.width ?? 0);
          if (width <= 0 || width === this.lastWidth) return;
          this.lastWidth = width;
          if (this.resizeAnimationId !== null) cancelAnimationFrame(this.resizeAnimationId);
          this.resizeAnimationId = requestAnimationFrame(() => this.chartInstance?.resize());
        });
        this.resizeObserver.observe(canvasEl);
      }
    }
    this.chartInstance.setOption(buildParallelCoordinatesOption(data), true);
  }

  private cleanupChart(): void {
    if (this.resizeAnimationId !== null) cancelAnimationFrame(this.resizeAnimationId);
    this.resizeAnimationId = null;
    this.resizeObserver?.disconnect();
    this.resizeObserver = undefined;
    this.chartInstance?.dispose();
    this.chartInstance = undefined;
    this.lastWidth = 0;
  }
}

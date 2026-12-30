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
import { MatButtonModule } from '@angular/material/button';
import { MatIconModule } from '@angular/material/icon';
import { MatTableModule } from '@angular/material/table';
import { RouterLink } from '@angular/router';
import * as echarts from 'echarts';
import { BehaviorSubject, catchError, combineLatest, of, switchMap, tap } from 'rxjs';

import { formatParameterValue } from 'app/common/components/dashboard/parallel_coordinates_interaction';
import { buildParallelCoordinatesOption } from 'app/common/components/dashboard/parallel_coordinates_options_builder';
import { ErrorBannerComponent } from 'app/common/components/error_banner/error_banner';
import { LoadingBar } from 'app/common/components/loading_bar/loading_bar';
import { PageSizeSelector } from 'app/common/components/page_size_selector/page_size_selector';
import { StatusChip } from 'app/common/components/status_chip/status_chip';
import { mapWorkUnitStateToStatusOption } from 'app/common/components/status_chip/work_unit_status_chip';
import { ChartData, ParallelCoordinatesData, PlotType } from 'app/service/dashboard_models';
import { buildStudyChartName } from 'app/service/dashboard_normalizer';
import { DashboardService } from 'app/service/dashboard_service';
import { FeatureFlagService } from 'app/service/feature_flag_service';

import { WorkUnitsTable } from '../work_units_table/work_units_table';
import { formatBrushSummary, StudyTrajectoryState } from './trajectory_filter_sort';

/** Study-level parallel coordinates chart and single-RPC trajectories table. */
@Component({
  selector: 'xmc-parallel-coordinates-dashboard',
  standalone: true,
  templateUrl: './parallel_coordinates_dashboard.ng.html',
  styleUrl: './parallel_coordinates_dashboard.scss',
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
      .bar-row {
        display: flex;
        flex-wrap: wrap;
        align-items: center;
        gap: 8px;
      }
      .paginator {
        justify-content: flex-end;
      }
      .pill {
        padding: 2px 10px;
        border-radius: 16px;
        background: #e8f0fe;
      }
      .inline-btn {
        border: none;
        background: transparent;
        cursor: pointer;
      }
    `,
  ],
  changeDetection: ChangeDetectionStrategy.OnPush,
  imports: [
    DatePipe,
    ErrorBannerComponent,
    LoadingBar,
    MatButtonModule,
    MatIconModule,
    MatTableModule,
    PageSizeSelector,
    RouterLink,
    StatusChip,
    WorkUnitsTable,
  ],
})
export class ParallelCoordinatesDashboard implements OnDestroy {
  readonly xid = input.required<string>();
  readonly chartCanvas = viewChild<ElementRef<HTMLDivElement>>('chartCanvas');
  private readonly fallbackWorkUnitsTable = viewChild(WorkUnitsTable);

  private readonly dashboardService = inject(DashboardService);
  private readonly featureFlagService = inject(FeatureFlagService);
  private readonly refreshTrigger$ = new BehaviorSubject<void>(undefined);
  private chartInstance?: echarts.ECharts;
  private resizeObserver?: ResizeObserver;
  private resizeAnimationId: number | null = null;
  private lastWidth = 0;
  private lastData?: ParallelCoordinatesData;
  private lastXid: string | null = null;

  protected readonly isDashboardEnabled = this.featureFlagService.isPerformanceDashboardEnabled;
  protected readonly isLoading = signal<boolean>(false);
  protected readonly fallbackNotice = signal<string | null>(null);
  protected readonly formatBrushLabel = formatBrushSummary;
  protected readonly formatParamValue = formatParameterValue;
  protected readonly sortDisplay = {
    asc: { icon: 'arrow_upward', aria: 'ascending' },
    desc: { icon: 'arrow_downward', aria: 'descending' },
  } as const;

  private readonly chartData = toSignal(
    combineLatest([toObservable(this.xid), this.refreshTrigger$]).pipe(
      switchMap(([xid]) => this.fetchStudyChartData(xid)),
    ),
  );

  protected readonly parallelData = computed(() => extractParallelData(this.chartData()));
  readonly studyParallelData = this.parallelData;
  readonly studyDataLoading = this.isLoading.asReadonly();
  readonly studyDataUnavailableReason = computed(() =>
    !this.isDashboardEnabled ? 'Performance dashboards are disabled.' : this.fallbackNotice(),
  );
  protected readonly view = new StudyTrajectoryState(this.parallelData);

  protected readonly axes = computed(() => this.parallelData()?.axes ?? []);
  protected readonly displayedColumns = computed(() => [
    'pin',
    'wid',
    'state',
    ...this.axes().map((a) => `param_${a.parameterId}`),
    ...(this.parallelData()?.objective ? ['objective'] : []),
    'created',
    'completed',
  ]);

  constructor() {
    effect(() => {
      const [xid, d] = [this.xid(), this.parallelData()];
      untracked(() => {
        if (this.lastXid !== null && this.lastXid !== xid) this.view.reset(this.chartInstance);
        else this.view.reconcileSelection(xid, d);
        this.lastXid = xid;
      });
    });
    effect(() => {
      const [el, d] = [this.chartCanvas()?.nativeElement, this.parallelData()];
      const state = this.view.renderState(this.xid());
      if (el && d) untracked(() => this.ensureAndRenderChart(el, d, state));
      else this.cleanupChart();
    });
  }

  ngOnDestroy(): void {
    this.cleanupChart();
  }

  refresh(): void {
    this.fallbackWorkUnitsTable()?.refresh();
    if (this.isDashboardEnabled) this.refreshTrigger$.next();
  }

  protected clearBrush = (dim?: number): void => this.view.clear(this.chartInstance, dim);
  protected readonly getStatusOption = mapWorkUnitStateToStatusOption;

  private fetchStudyChartData(xid: string) {
    if (!this.isDashboardEnabled || !xid) {
      this.isLoading.set(false);
      return of(undefined);
    }
    this.isLoading.set(true);
    return this.dashboardService.getChartData({ name: buildStudyChartName(xid) }).pipe(
      tap((data) => {
        this.isLoading.set(false);
        this.fallbackNotice.set(
          extractParallelData(data)
            ? null
            : 'Parallel coordinates data is unavailable for this study. Showing work units table.',
        );
      }),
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

  private ensureAndRenderChart(
    canvasEl: HTMLDivElement,
    data: ParallelCoordinatesData,
    renderState: Parameters<typeof buildParallelCoordinatesOption>[2],
  ): void {
    if (this.chartInstance && this.chartInstance.getDom() !== canvasEl) {
      this.cleanupChart();
    }
    if (!this.chartInstance) {
      this.chartInstance = echarts.init(canvasEl);
      this.view.bindChartEvents(this.chartInstance, () => this.xid());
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
    const opt = buildParallelCoordinatesOption(data, undefined, renderState);
    if (this.lastData === data) {
      this.chartInstance.setOption({ series: opt.series }, { replaceMerge: ['series'] });
      return;
    }
    this.lastData = data;
    this.chartInstance.setOption(opt, true);
    this.view.syncToChart(this.chartInstance);
  }

  private cleanupChart(): void {
    if (this.resizeAnimationId !== null) cancelAnimationFrame(this.resizeAnimationId);
    this.resizeObserver?.disconnect();
    this.chartInstance?.dispose();
    this.resizeAnimationId = null;
    this.resizeObserver = this.chartInstance = this.lastData = undefined;
    this.lastWidth = 0;
  }
}

function extractParallelData(data?: ChartData): ParallelCoordinatesData | undefined {
  const plots = data?.plotsData ?? [];
  const plot =
    plots.find((p) => p.type === PlotType.PARALLEL_COORDINATES || p.parallelCoordinatesData) ??
    plots[0];
  return plot?.parallelCoordinatesData ?? plot?.content?.parallelCoordinatesData;
}

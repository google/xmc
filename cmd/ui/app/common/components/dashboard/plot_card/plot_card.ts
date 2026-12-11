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

import { CommonModule } from '@angular/common';
import {
  ChangeDetectionStrategy,
  Component,
  computed,
  effect,
  ElementRef,
  input,
  OnDestroy,
  output,
  viewChild,
} from '@angular/core';
import { MatButtonModule } from '@angular/material/button';
import { MatCardModule } from '@angular/material/card';
import { MatIconModule } from '@angular/material/icon';
import { MatMenuModule } from '@angular/material/menu';
import { MatTooltipModule } from '@angular/material/tooltip';
import * as echarts from 'echarts';

import { PlotData, PlotSpec, PlotType, SummaryBoxValue } from 'app/service/dashboard_models';

import { buildEChartsOption } from '../echarts_options_builder';
import { DEFAULT_XMC_THEME_CONFIG, XmcChartThemeConfig } from '../echarts_theme';
import { SummaryBoxComponent } from '../summary_box/summary_box';

/**
 * Plot card rendering either an ECharts canvas plot (Scatter/Bar) or a KPI Summary box.
 */
@Component({
  selector: 'xmc-plot-card',
  standalone: true,
  templateUrl: './plot_card.ng.html',
  styleUrl: './plot_card.scss',
  changeDetection: ChangeDetectionStrategy.OnPush,
  imports: [
    CommonModule,
    MatCardModule,
    MatButtonModule,
    MatIconModule,
    MatMenuModule,
    MatTooltipModule,
    SummaryBoxComponent,
  ],
})
export class PlotCardComponent implements OnDestroy {
  readonly plotSpec = input.required<PlotSpec>();
  readonly plotData = input<PlotData>();
  readonly themeConfig = input<XmcChartThemeConfig>(DEFAULT_XMC_THEME_CONFIG);

  readonly exportImage = output<string>();

  readonly chartCanvas = viewChild<ElementRef<HTMLDivElement>>('chartCanvas');

  private chartInstance?: echarts.ECharts;
  private resizeObserver?: ResizeObserver;
  private resizeAnimationId: number | null = null;
  private lastWidth = 0;

  protected readonly isSummaryBox = computed(() => {
    const type = this.plotSpec().type;
    const pd = this.plotData();
    return (
      type === PlotType.SUMMARY_BOX ||
      type === 1 ||
      pd?.type === PlotType.SUMMARY_BOX ||
      pd?.type === 1 ||
      pd?.type === 'SUMMARY_BOX'
    );
  });

  /** One summary per metric; a multi-metric SUMMARY_BOX plot shows a box for each. */
  protected readonly summaryValues = computed<SummaryBoxValue[]>(() => {
    const pd = this.plotData();
    if (pd?.summaryList?.length) return pd.summaryList;
    const single = pd?.summaryData || pd?.content?.summaryData;
    return single ? [single] : [];
  });

  /** The plot title, qualified by metric name when the plot shows more than one summary. */
  protected summaryTitle(summary: SummaryBoxValue): string | undefined {
    if (this.summaryValues().length < 2 || !summary.metricName) return this.plotTitle();
    return `${this.plotTitle()} · ${summary.metricName}`;
  }

  protected readonly plotTitle = computed(() => {
    return this.plotSpec().title || this.plotSpec().plotId;
  });

  protected readonly infoTooltip = computed(() => {
    const spec = this.plotSpec();
    const metrics = spec.data?.metrics?.join(', ') || '';
    return metrics ? `Metrics: ${metrics}` : 'Metrics visualization';
  });

  constructor() {
    effect(() => {
      const canvasEl = this.chartCanvas()?.nativeElement;
      if (canvasEl && !this.isSummaryBox()) {
        if (!this.chartInstance) {
          this.initChart(canvasEl);
        }
      } else {
        this.cleanupChart();
      }
    });

    effect(() => {
      // Reactively track signal changes
      this.plotSpec();
      this.plotData();
      this.themeConfig();
      if (!this.isSummaryBox() && this.chartInstance) {
        this.renderChart();
      }
    });
  }

  ngOnDestroy(): void {
    this.cleanupChart();
  }

  /**
   * Initializes the ECharts instance on the canvas container element.
   */
  private initChart(canvasEl: HTMLDivElement): void {
    if (this.chartInstance) {
      return;
    }
    this.cleanupChart();
    this.chartInstance = echarts.init(canvasEl);
    this.renderChart();

    if (typeof ResizeObserver !== 'undefined') {
      this.resizeObserver = new ResizeObserver((entries) => {
        const entry = entries[0];
        if (!entry) return;
        const currentWidth = Math.round(entry.contentRect.width);
        if (currentWidth <= 0 || currentWidth === this.lastWidth) return;

        this.lastWidth = currentWidth;
        if (this.resizeAnimationId !== null) {
          cancelAnimationFrame(this.resizeAnimationId);
        }
        this.resizeAnimationId = requestAnimationFrame(() => {
          this.chartInstance?.resize();
        });
      });
      this.resizeObserver.observe(canvasEl);
    }
  }

  /**
   * Updates chart options using the options builder.
   */
  protected renderChart(): void {
    if (!this.chartInstance) return;
    const option = buildEChartsOption(this.plotSpec(), this.plotData(), this.themeConfig());
    this.chartInstance.setOption(option, true);
  }

  protected onExportPng(): void {
    if (!this.chartInstance) return;
    const dataUrl = this.chartInstance.getDataURL({ type: 'png', pixelRatio: 2 });
    this.exportImage.emit(dataUrl);
  }

  private cleanupChart(): void {
    if (this.resizeAnimationId !== null) {
      cancelAnimationFrame(this.resizeAnimationId);
      this.resizeAnimationId = null;
    }
    this.resizeObserver?.disconnect();
    this.resizeObserver = undefined;
    this.chartInstance?.dispose();
    this.chartInstance = undefined;
  }
}

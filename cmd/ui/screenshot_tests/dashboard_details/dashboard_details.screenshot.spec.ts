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

import { expect, type Page, test } from '@playwright/test';

import { setupMockRoutes, setupScreenshotEnvironment, waitForScreenshotFonts } from '../test_utils';

const DASHBOARDS_PAGE_SELECTOR = 'xmc-dashboards-page';
const DASHBOARD_TITLE_SELECTOR = '[data-testid="dashboard-detail-title"]';
const CHART_CARD_SELECTOR = 'xmc-chart-card';
const PLOT_CARD_SELECTOR = 'xmc-plot-card';
const SUMMARY_BOX_SELECTOR = 'xmc-summary-box';
const PLOT_CANVAS_ELEMENT_SELECTOR = '[data-testid="plot-canvas"] canvas';
const EXPECTED_CHART_COUNT = 3;
const EXPECTED_SUMMARY_BOX_COUNT = 6;
const EXPECTED_SCATTER_CANVAS_COUNT = 6;

async function waitForEChartsCanvasesSettled(page: Page) {
  await page.waitForFunction(
    ({ selector, expectedCount }) => {
      const canvases = Array.from(document.querySelectorAll<HTMLCanvasElement>(selector));
      if (
        canvases.length < expectedCount ||
        canvases.some((canvas) => canvas.width === 0 || canvas.height === 0)
      ) {
        return false;
      }
      const snapshot = canvases.map((canvas) => canvas.toDataURL()).join('|');
      const win = window as Window & { __lastEChartsSnapshot?: string };
      const isStable = win.__lastEChartsSnapshot === snapshot;
      win.__lastEChartsSnapshot = snapshot;
      return isStable;
    },
    { selector: PLOT_CANVAS_ELEMENT_SELECTOR, expectedCount: EXPECTED_SCATTER_CANVAS_COUNT },
    { polling: 350 },
  );
}

test.describe('Dashboard Details Page - Screenshot Tests', () => {
  test.beforeEach(async ({ page }) => {
    await page.setViewportSize({ width: 1800, height: 1180 });
    await setupMockRoutes(page);

    const dashboardResponsePromise = page.waitForResponse(
      (resp) =>
        /\/dashboards\/vcc_comparison(?:\?.*)?$/.test(resp.url()) &&
        resp.request().resourceType() !== 'document' &&
        resp.status() === 200,
    );
    const chartsResponsePromise = page.waitForResponse(
      (resp) =>
        /\/dashboards\/vcc_comparison\/charts(?:\?.*)?$/.test(resp.url()) &&
        resp.request().resourceType() !== 'document' &&
        resp.status() === 200,
    );
    const baselineDataPromise = page.waitForResponse(
      (resp) => /\/charts\/baseline:getData(?:\?.*)?$/.test(resp.url()) && resp.status() === 200,
    );
    const tunedV1DataPromise = page.waitForResponse(
      (resp) => /\/charts\/tuned_v1:getData(?:\?.*)?$/.test(resp.url()) && resp.status() === 200,
    );
    const tunedV2DataPromise = page.waitForResponse(
      (resp) => /\/charts\/tuned_v2:getData(?:\?.*)?$/.test(resp.url()) && resp.status() === 200,
    );

    await page.goto('/dashboards/vcc_comparison');
    await page.waitForSelector(DASHBOARDS_PAGE_SELECTOR);
    await Promise.all([
      dashboardResponsePromise,
      chartsResponsePromise,
      baselineDataPromise,
      tunedV1DataPromise,
      tunedV2DataPromise,
    ]);

    await setupScreenshotEnvironment(page);
    await page.addStyleTag({
      content: `
        xmc-dashboards-page {
          display: flex !important;
          flex-direction: column !important;
          box-sizing: border-box !important;
          height: 1120px !important;
          min-height: 1120px !important;
          overflow: hidden !important;
        }
      `,
    });

    await page.locator(SUMMARY_BOX_SELECTOR).first().waitFor({ state: 'visible' });
    await page.locator(PLOT_CANVAS_ELEMENT_SELECTOR).first().waitFor({ state: 'visible' });
    await waitForScreenshotFonts(page);
    await waitForEChartsCanvasesSettled(page);
  });

  test('should match baseline screenshot for Dashboard Details with KPI summary boxes and scatter plots', async ({
    page,
  }) => {
    const dashboardPage = page.locator(DASHBOARDS_PAGE_SELECTOR);
    await expect(dashboardPage).toBeVisible();
    await expect(dashboardPage.locator(DASHBOARD_TITLE_SELECTOR)).toHaveText(
      'VCC baseline tune comparison',
    );
    await expect(dashboardPage.locator(CHART_CARD_SELECTOR)).toHaveCount(EXPECTED_CHART_COUNT);
    await expect(dashboardPage.locator(SUMMARY_BOX_SELECTOR)).toHaveCount(
      EXPECTED_SUMMARY_BOX_COUNT,
    );
    await expect(dashboardPage.locator(PLOT_CARD_SELECTOR)).toHaveCount(
      EXPECTED_SUMMARY_BOX_COUNT + EXPECTED_SCATTER_CANVAS_COUNT,
    );

    await waitForScreenshotFonts(page);
    await expect(dashboardPage).toHaveScreenshot('dashboard-details-page.png');
  });
});

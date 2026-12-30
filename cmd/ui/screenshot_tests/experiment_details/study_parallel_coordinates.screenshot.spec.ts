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

import { expect, type Locator, type Page, type Route, test } from '@playwright/test';

import { setupMockRoutes, setupScreenshotEnvironment } from '../test_utils';

const STUDY_XID = '5001';
const BIG_WID = '9007199254740993';
const CHART_NAME = `experiments/${STUDY_XID}/charts/study-${STUDY_XID}-parallel-coordinates`;
const EXP_PAGE = 'xmc-experiment-page';
const DASHBOARD = 'xmc-parallel-coordinates-dashboard';
const CANVAS = '[data-testid="parallel-coordinates-canvas"]';
const ROWS = '[data-testid="trajectory-row"]';
const STUDY_EXP_RE = /\/experiments\/5001(?:\?.*)?$/;
const STUDY_CHART_RE =
  /\/experiments\/5001\/charts\/study-5001-parallel-coordinates:getData(?:\?.*)?$/;
const STUDY_ARTIFACTS_RE = /\/experiments\/5001\/artifacts:search(?:\?.*)?$/;
const SHOT_OPTS = { maxDiffPixelRatio: 0.05 } as const;

function buildTrajectories() {
  const bands: Array<[number, number, number, number, number, string, number, number]> = [
    [10, 0.07, 0.02, 29, 3, 'sgd', 0.62, 0.02],
    [3, 0.42, 0.03, 76, 4, 'adam', 0.93, 0.02],
    [7, 0.72, 0.04, 38, 4, 'rmsprop', 0.81, 0.015],
    [4, 0.41, 0.02, 14, 3, 'sgd', 0.52, 0.01],
  ];
  const rows: Array<Record<string, unknown>> = [];
  const push = (w: string, d: number, b: number, opt: string, acc: number, i: number) =>
    rows.push({
      wid: w,
      trialId: `trial-${w}`,
      state: i >= 23 ? 'RUNNING' : 'COMPLETED',
      createTime: `2026-06-01T10:${String(i).padStart(2, '0')}:00Z`,
      completeTime: i >= 23 ? '' : `2026-06-01T11:${String(i).padStart(2, '0')}:00Z`,
      numericValues: { dropout: d, batch_size: b },
      categoricalValues: { optimizer: opt },
      objectiveValue: acc,
    });
  for (const [cnt, d0, dd, b0, db, opt, a0, da] of bands) {
    for (let k = 0; k < cnt; k++)
      push(String(rows.length + 1), d0 + k * dd, b0 + k * db, opt, a0 + k * da, rows.length + 1);
  }
  push(BIG_WID, 0.46, 18, 'sgd', 0.98, 25);
  return rows;
}

const MOCK_STUDY_EXPERIMENT = {
  name: `experiments/${STUDY_XID}`,
  title: 'Vision Transformer Hyperparameter Study',
  creator: 'researcher@example.com',
  priority: 'HIGH',
  experimentType: 'STUDY',
  createTime: '2026-06-01T10:00:00Z',
  tags: ['hpo', 'vit', 'study'],
  notes: 'Bayesian optimization over dropout, batch size, and optimizer.',
  status: {
    activeState: 'ACTIVE',
    launchState: 'COMPLETED',
    childStateCounts: [
      { state: 'COMPLETED', count: 23 },
      { state: 'RUNNING', count: 2 },
    ],
  },
  studyConfig: {
    algorithm: 'DEFAULT',
    maxTrialBudget: 25,
    maxParallelTrials: 4,
    metrics: [{ metricId: 'accuracy', goal: 'MAXIMIZE' }],
  },
};

const MOCK_STUDY_CHART_DATA = {
  name: CHART_NAME,
  xid: STUDY_XID,
  plotsData: [
    {
      plotId: 'parallel_coordinates',
      type: 'PARALLEL_COORDINATES',
      parallelCoordinatesData: {
        axes: [
          {
            parameterId: 'dropout',
            doubleRange: { minValue: 0, maxValue: 1 },
            scaleType: 'LINEAR',
          },
          {
            parameterId: 'batch_size',
            doubleRange: { minValue: 0, maxValue: 100 },
            scaleType: 'LINEAR',
          },
          { parameterId: 'optimizer', categoricalValues: { values: ['sgd', 'adam', 'rmsprop'] } },
        ],
        objective: { metricId: 'accuracy', goal: 'MAXIMIZE', minValue: 0.52, maxValue: 0.98 },
        trajectories: buildTrajectories(),
      },
    },
  ],
};

const MOCK_STUDY_ARTIFACTS = {
  artifacts: [
    {
      name: 'artifacts/500101',
      parent: `experiments/${STUDY_XID}`,
      lifecyclePhase: 'OUTPUT',
      tags: ['study', 'parallel-coordinates'],
      payload: {
        chart: {
          title: 'Parallel Coordinates',
          metricNames: ['accuracy'],
          status: 'SUCCESS',
          chart: {
            name: CHART_NAME,
            xid: 5001,
            plots: [{ plotId: 'pc', type: 'PARALLEL_COORDINATES' }],
          },
        },
      },
    },
  ],
};

const fulfillJson = (route: Route, body: unknown) =>
  route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify(body) });

async function setupStudyRoutes(page: Page, onChartFetch?: () => void) {
  await setupMockRoutes(page);
  await page.route(STUDY_EXP_RE, (r) =>
    r.request().resourceType() === 'document'
      ? r.fallback()
      : fulfillJson(r, MOCK_STUDY_EXPERIMENT),
  );
  await page.route(STUDY_ARTIFACTS_RE, (r) => fulfillJson(r, MOCK_STUDY_ARTIFACTS));
  await page.route(STUDY_CHART_RE, (r) => {
    onChartFetch?.();
    return fulfillJson(r, MOCK_STUDY_CHART_DATA);
  });
}

async function openStudyPage(
  page: Page,
  viewport = { width: 1440, height: 2100 },
  onChartFetch?: () => void,
) {
  await setupStudyRoutes(page, onChartFetch);
  await page.setViewportSize(viewport);
  const chartDone = page.waitForResponse((r) => STUDY_CHART_RE.test(r.url()) && r.status() === 200);
  await page.goto(`/experiments/${STUDY_XID}`);
  await chartDone;
  await page.locator(CANVAS).locator('canvas').first().waitFor({ state: 'visible' });
  await page.locator(ROWS).first().waitFor({ state: 'visible' });
  await setupScreenshotEnvironment(page);
  await page.addStyleTag({
    content: `.sidenav-container, .sidenav-container .mat-drawer-content, .sidenav-container .mat-sidenav-content { height: auto !important; overflow: visible !important; }`,
  });
  await page.evaluate(
    () => new Promise<void>((r) => requestAnimationFrame(() => requestAnimationFrame(() => r()))),
  );
  await page.waitForTimeout(350);
}

async function dragAxisBrush(
  page: Page,
  canvas: Locator,
  idx: number,
  count: number,
  f0: number,
  f1: number,
) {
  const box = (await canvas.boundingBox())!;
  const x = box.x + 48 + (idx / (count - 1)) * (box.width - 144);
  await page.mouse.move(x, box.y + 84 + f0 * (box.height - 116));
  await page.mouse.down();
  await page.mouse.move(x, box.y + 84 + f1 * (box.height - 116), { steps: 10 });
  await page.mouse.up();
}

const visibleWids = (page: Page) =>
  page.locator(ROWS).evaluateAll((els) => els.map((el) => el.getAttribute('data-wid') ?? ''));

test.describe('Study Parallel Coordinates Dashboard', () => {
  test('renders STUDY chart, multi-axis brush, sort, hover/pin, and clear-brush workflows', async ({
    page,
  }) => {
    await openStudyPage(page);
    const expPage = page.locator(EXP_PAGE);
    const trialCount = page.locator('[data-testid="trial-count-badge"]');
    const brushChips = page.locator('[data-testid="active-brush-chip"]');
    const sortBtn = page.locator('[data-testid="objective-sort-btn"]');
    await expect(page.locator('[data-testid="study-type-badge"]')).toHaveText('STUDY (HPO)');
    await expect(trialCount).toHaveText('Showing 25 of 25 trials');
    await expect(page.locator(ROWS)).toHaveCount(10);
    await expect(page.locator('[data-testid="page-range-label"]')).toHaveText('1–10 of 25');
    expect((await visibleWids(page)).slice(0, 4)).toEqual([BIG_WID, '13', '12', '11']);
    await expect(expPage).toHaveScreenshot('study-parallel-coordinates-default.png', SHOT_OPTS);

    const canvas = page.locator(CANVAS);
    await dragAxisBrush(page, canvas, 0, 4, 0.35, 0.65);
    await dragAxisBrush(page, canvas, 1, 4, 0.1, 0.35);
    await expect(brushChips).toHaveCount(2);
    await expect(trialCount).toHaveText('Showing 3 of 25 trials');
    expect(await visibleWids(page)).toEqual(['13', '12', '11']);
    await expect(expPage).toHaveScreenshot('study-parallel-coordinates-brushed.png', SHOT_OPTS);

    await sortBtn.click();
    await expect(page.locator('th.mat-column-objective')).toHaveAttribute('aria-sort', 'ascending');
    expect(await visibleWids(page)).toEqual(['11', '12', '13']);

    const row12 = page.locator(`${ROWS}[data-wid="12"]`);
    await row12.hover();
    await expect(row12).toHaveClass(/trajectory-row-hovered/);
    await row12.click();
    await expect(row12).toHaveClass(/trajectory-row-pinned/);
    await expect(row12).toHaveAttribute('aria-selected', 'true');
    await expect(expPage).toHaveScreenshot('study-parallel-coordinates-pinned.png', SHOT_OPTS);

    await page.locator('[data-testid="clear-all-brushes-btn"]').click();
    await expect(brushChips).toHaveCount(0);
    await expect(trialCount).toHaveText('Showing 25 of 25 trials');
    await sortBtn.click();
    await expect(row12).toHaveClass(/trajectory-row-pinned/);
  });

  test('supports pagination, refresh, keyboard pin, WID link, and Artifacts tab navigation', async ({
    page,
  }) => {
    let fetches = 0;
    await openStudyPage(page, undefined, () => fetches++);

    const pageRange = page.locator('[data-testid="page-range-label"]');
    await expect(pageRange).toHaveText('1–10 of 25');
    await page.locator('[data-testid="next-page-btn"]').click();
    await expect(pageRange).toHaveText('11–20 of 25');
    await page.locator('[data-testid="last-page-btn"]').click();
    await expect(page.locator(ROWS)).toHaveCount(5);
    await page.locator('[data-testid="first-page-btn"]').click();
    await page.locator(`${DASHBOARD} xmc-page-size-selector mat-select`).click();
    await expect(page.getByRole('option')).toHaveText(['5', '10', '25', '50']);
    await page.getByRole('option', { name: '25', exact: true }).click();
    await expect(page.locator(ROWS)).toHaveCount(25);

    const row11 = page.locator(`${ROWS}[data-wid="11"]`);
    await row11.focus();
    await expect(row11).toHaveClass(/trajectory-row-hovered/);
    await page.keyboard.press('Enter');
    await expect(row11).toHaveAttribute('aria-selected', 'true');
    await page.keyboard.press('Space');
    await expect(row11).toHaveAttribute('aria-selected', 'false');

    const row12 = page.locator(`${ROWS}[data-wid="12"]`);
    await row12.click();
    const refetchDone = page.waitForResponse(
      (r) => STUDY_CHART_RE.test(r.url()) && r.status() === 200,
    );
    await page.locator('[data-testid="refresh-chart-btn"]').click();
    await refetchDone;
    expect(fetches).toBeGreaterThanOrEqual(2);
    await expect(page.locator(`${ROWS}[data-wid="${BIG_WID}"]`)).toBeVisible();
    await expect(row12).toHaveClass(/trajectory-row-pinned/);

    await page.getByRole('tab', { name: 'Artifacts' }).click();
    await expect(page.locator('[data-testid="chart-artifact-status"]')).toContainText('Ready');
    await page.locator('[data-testid="view-in-work-units-link"]').click();
    await expect(page.getByRole('tab', { name: 'Work Units' })).toHaveAttribute(
      'aria-selected',
      'true',
    );
    await expect(row12).toHaveClass(/trajectory-row-pinned/);

    await page.locator(`${ROWS}[data-wid="12"] .work-unit-link`).click();
    await expect(page).toHaveURL(`/experiments/${STUDY_XID}/workUnits/12`);
  });

  test('renders narrow-viewport layout with wrapping toolbar and scrollable table', async ({
    page,
  }) => {
    await openStudyPage(page, { width: 900, height: 2200 });
    const bar = await page
      .locator(`${DASHBOARD} .bar-row`)
      .first()
      .evaluate((el) => ({ sw: el.scrollWidth, cw: el.clientWidth }));
    expect(bar.sw).toBeLessThanOrEqual(bar.cw + 1);
    const tbl = await page.locator('[data-testid="trajectories-table-scroll"]').evaluate((el) => ({
      sw: el.scrollWidth,
      cw: el.clientWidth,
      ox: getComputedStyle(el).overflowX,
    }));
    expect(tbl.ox).toBe('auto');
    expect(tbl.sw).toBeGreaterThan(tbl.cw);
    await expect(page.locator(EXP_PAGE)).toHaveScreenshot(
      'study-parallel-coordinates-narrow.png',
      SHOT_OPTS,
    );
  });

  test('keeps STANDARD on WorkUnitsTable and falls back when performance dashboard is disabled', async ({
    page,
  }) => {
    await setupMockRoutes(page);
    await page.setViewportSize({ width: 1440, height: 1000 });
    await page.goto('/experiments/10293841');
    await page
      .locator('xmc-work-units-table table tr.mat-mdc-row')
      .first()
      .waitFor({ state: 'visible' });
    await expect(page.locator(DASHBOARD)).toHaveCount(0);

    let fetches = 0;
    await setupStudyRoutes(page, () => fetches++);
    await page.route(/\/config\.js/, (r) =>
      r.fulfill({
        status: 200,
        contentType: 'application/javascript',
        body: `window.XMC_API_URL = ""; window.XMC_FEATURE_FLAGS = { performanceDashboardEnabled: false };`,
      }),
    );
    await page.goto(`/experiments/${STUDY_XID}`);
    await expect(page.locator('[data-testid="study-dashboard-disabled-notice"]')).toBeVisible();
    await expect(page.locator('xmc-work-units-table')).toBeVisible();
    expect(fetches).toBe(0);
  });
});

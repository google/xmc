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

import { provideHttpClient } from '@angular/common/http';
import { provideHttpClientTesting } from '@angular/common/http/testing';
import { NoopAnimationsModule } from '@angular/platform-browser/animations';
import { provideRouter, Router } from '@angular/router';
import { of, throwError } from 'rxjs';

import { Chart, Dashboard } from 'app/service/dashboard_models';
import { DashboardService } from 'app/service/dashboard_service';
import { SnackbarService } from 'app/service/snackbar_service';
import { createMockDashboardList } from 'app/testing/mock_dashboards';
import { bootstrap, cleanState, flush, get, getEl, getEls, setupModule } from 'app/testing/test';

import { DashboardsListPage } from './dashboards_list_page';

const DASHBOARD_ROW_SELECTOR = '.dashboard-row';
const DASHBOARD_TITLE_CELL_SELECTOR = '.title-cell';
const DASHBOARD_TITLE_CELL_CONTENT_SELECTOR = '.title-cell .title-cell-content';
const DASHBOARD_TITLE_TEXT_SELECTOR = '.dashboard-title-text';

/** Baseline dialog result: one chart to create alongside the dashboard. */
function createDialogResult(charts: Chart[] = [{ title: 'Baseline', xid: 4321, wid: 1 }]) {
  return { dashboard: { title: 'New Evaluation' }, charts };
}

describe('DashboardsListPage', () => {
  const state = cleanState(() => {
    const dashboardServiceSpy = {
      listDashboards: vi.fn().mockName('DashboardService.listDashboards'),
      createDashboard: vi.fn().mockName('DashboardService.createDashboard'),
    };
    const snackbarServiceSpy = {
      open: vi.fn().mockName('SnackbarService.open'),
    };
    dashboardServiceSpy.listDashboards.mockReturnValue(
      of({ dashboards: createMockDashboardList() }),
    );

    setupModule({
      imports: [DashboardsListPage, NoopAnimationsModule],
      providers: [
        provideHttpClient(),
        provideHttpClientTesting(),
        provideRouter([]),
        { provide: DashboardService, useValue: dashboardServiceSpy },
        { provide: SnackbarService, useValue: snackbarServiceSpy },
      ],
    });

    return { dashboardServiceSpy, snackbarServiceSpy };
  }, beforeEach);

  it('should create the component', () => {
    const component = bootstrap(DashboardsListPage);
    expect(component).toBeTruthy();
  });

  it('should load and display dashboards on init', () => {
    const component = bootstrap(DashboardsListPage);
    expect(state.dashboardServiceSpy.listDashboards).toHaveBeenCalled();
    expect(component.dashboards().length).toBe(2);
    expect(component.filteredDashboards().length).toBe(2);
  });

  it('should request an explicit page size when loading dashboards', () => {
    bootstrap(DashboardsListPage);
    expect(state.dashboardServiceSpy.listDashboards).toHaveBeenCalledWith({ pageSize: 100 });
  });

  it('should filter dashboards by search query', () => {
    const component = bootstrap(DashboardsListPage);
    component.searchQuery.set('vcc');
    expect(component.filteredDashboards().length).toBe(1);
    expect(component.filteredDashboards()[0].title).toBe('VCC baseline tune comparison');

    component.searchQuery.set('nonexistent');
    expect(component.filteredDashboards().length).toBe(0);

    component.searchQuery.set('');
    expect(component.filteredDashboards().length).toBe(2);
  });

  it('should render accessible aria-labels on the filter input and clear button', async () => {
    const component = bootstrap(DashboardsListPage);
    const filterInput = getEl('.search-field input');
    expect(filterInput?.getAttribute('aria-label')).toBe(
      'Filter dashboards by name or description',
    );

    component.searchQuery.set('vcc');
    await flush();
    const clearButton = getEl('.search-field button');
    expect(clearButton?.getAttribute('aria-label')).toBe('Clear search query');
  });

  it('should extract dashboard ID correctly', () => {
    const component = bootstrap(DashboardsListPage);
    expect(component.getDashboardId('dashboards/test_id')).toBe('test_id');
  });

  it('should render table rows in the DOM', () => {
    bootstrap(DashboardsListPage);
    const rows = getEls(DASHBOARD_ROW_SELECTOR);
    expect(rows.length).toBe(2);

    const firstTitle = getEl(DASHBOARD_TITLE_TEXT_SELECTOR);
    expect(firstTitle?.textContent?.trim()).toBe('VCC baseline tune comparison');
  });

  it('should keep title table cell as table-cell display and wrap content in flex container for row border alignment', () => {
    bootstrap(DashboardsListPage);
    const titleCell = getEl(DASHBOARD_TITLE_CELL_SELECTOR);
    const titleCellContent = getEl(DASHBOARD_TITLE_CELL_CONTENT_SELECTOR);

    expect(titleCell).toBeTruthy();
    expect(titleCellContent).toBeTruthy();
    expect(window.getComputedStyle(titleCell!).display).toBe('table-cell');
    expect(window.getComputedStyle(titleCellContent!).display).toBe('flex');
  });

  it('should send the dialog charts alongside the dashboard in a single create call', () => {
    const component = bootstrap(DashboardsListPage);
    const router = get(Router);
    vi.spyOn(router, 'navigate').mockReturnValue(undefined);
    const createdDashboard: Dashboard = {
      name: 'dashboards/new_evaluation',
      title: 'New Evaluation',
      chartIds: ['chart-uuid-1', 'chart-uuid-2'],
    };
    state.dashboardServiceSpy.createDashboard.mockReturnValue(of(createdDashboard));

    component.createDashboard(
      createDialogResult([
        { title: 'Baseline', xid: 4321, wid: 1 },
        { title: 'Tuned', xid: 8765, wid: 2 },
      ]),
    );

    expect(state.dashboardServiceSpy.createDashboard).toHaveBeenCalledTimes(1);
    expect(state.dashboardServiceSpy.createDashboard).toHaveBeenCalledWith({
      dashboard: { title: 'New Evaluation' },
      charts: [
        { title: 'Baseline', xid: 4321, wid: 1 },
        { title: 'Tuned', xid: 8765, wid: 2 },
      ],
    });
    expect(router.navigate).toHaveBeenCalledWith(['/dashboards', 'new_evaluation']);
    expect(state.dashboardServiceSpy.listDashboards).toHaveBeenCalledTimes(1);
  });

  it('should create a dashboard with no charts when the dialog returned none', () => {
    const component = bootstrap(DashboardsListPage);
    state.dashboardServiceSpy.createDashboard.mockReturnValue(
      of({ name: 'dashboards/empty', title: 'New Evaluation' }),
    );

    component.createDashboard(createDialogResult([]));

    expect(state.dashboardServiceSpy.createDashboard).toHaveBeenCalledWith({
      dashboard: { title: 'New Evaluation' },
      charts: [],
    });
  });

  it('should reload dashboards when createDashboard returns dashboard without id', () => {
    const component = bootstrap(DashboardsListPage);
    const router = get(Router);
    vi.spyOn(router, 'navigate').mockReturnValue(undefined);
    state.dashboardServiceSpy.createDashboard.mockReturnValue(
      of({ name: '', title: 'New Evaluation' }),
    );

    component.createDashboard(createDialogResult());

    expect(router.navigate).not.toHaveBeenCalled();
    expect(state.dashboardServiceSpy.listDashboards).toHaveBeenCalledTimes(2);
  });

  it('should reload dashboards when createDashboard fails', () => {
    const component = bootstrap(DashboardsListPage);
    const router = get(Router);
    vi.spyOn(router, 'navigate').mockReturnValue(undefined);
    state.dashboardServiceSpy.createDashboard.mockReturnValue(
      throwError(() => new Error('Creation failed')),
    );

    component.createDashboard(createDialogResult());

    expect(router.navigate).not.toHaveBeenCalled();
    expect(state.snackbarServiceSpy.open).toHaveBeenCalledWith('Failed to create dashboard');
    expect(state.dashboardServiceSpy.listDashboards).toHaveBeenCalledTimes(2);
    expect(component.isLoading()).toBe(false);
  });

  it('should show error snackbar when listDashboards fails', () => {
    state.dashboardServiceSpy.listDashboards.mockReturnValue(
      throwError(() => new Error('Server error')),
    );
    const component = bootstrap(DashboardsListPage);

    expect(component.isLoading()).toBe(false);
    expect(state.snackbarServiceSpy.open).toHaveBeenCalledWith('Failed to load dashboards');
  });
});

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

import { getHarness } from '@angular/cdk/testing/catalyst/async';
import { TestBed } from '@angular/core/testing';
import { convertToParamMap, Router } from '@angular/router';
import { of, Subject, throwError } from 'rxjs';

import { Experiment } from 'app/protos/experiment_state_server';
import {
  MOCK_EXPERIMENT,
  setupExperimentPageTestState,
} from 'app/testing/experiment_page_test_fixture';
import { bootstrap } from 'app/testing/test';

import { ExperimentPage } from './experiment_page';
import { ExperimentPageHarness } from './testing/experiment_page_harness';

describe('Route change isolation and shared experiment stream', () => {
  const state = setupExperimentPageTestState();

  const EXP_123: Experiment = {
    ...MOCK_EXPERIMENT,
    name: 'experiments/123',
    title: 'Experiment 123',
    urls: [{ displayName: 'Logs 123', url: 'https://example.com/123' }],
  };
  const EXP_456: Experiment = {
    ...MOCK_EXPERIMENT,
    name: 'experiments/456',
    title: 'Experiment 456',
    urls: [{ displayName: 'Logs 456', url: 'https://example.com/456' }],
  };

  it('clears old metadata and URLs immediately on route change while new response is pending', async () => {
    const delayed456$ = new Subject<Experiment>();
    state.experimentService.getExperiment
      .mockReturnValueOnce(of(EXP_123))
      .mockReturnValueOnce(delayed456$);

    bootstrap(ExperimentPage);
    const harness = await getHarness(ExperimentPageHarness);

    expect(await harness.getTitleText()).toBe('Experiment 123');
    expect(await harness.getUrlLinkHrefs()).toEqual(['https://example.com/123']);

    state.paramMap.next(convertToParamMap({ xid: '456' }));

    expect(await harness.hasTitle()).toBe(false);
    expect(await harness.hasUrlsWidget()).toBe(false);
    expect(await harness.isLoading()).toBe(true);
    expect(await harness.isRefreshing()).toBe(false);

    delayed456$.next(EXP_456);
    delayed456$.complete();

    expect(await harness.getTitleText()).toBe('Experiment 456');
    expect(await harness.getUrlLinkHrefs()).toEqual(['https://example.com/456']);
    expect(await harness.hasLoadingBar()).toBe(false);
  });

  it('keeps old metadata hidden when new XID fetch fails and recovers on refresh', async () => {
    state.experimentService.getExperiment
      .mockReturnValueOnce(of(EXP_123))
      .mockReturnValueOnce(throwError(() => new Error('not found')))
      .mockReturnValueOnce(of(EXP_456));

    const comp = bootstrap(ExperimentPage);
    const harness = await getHarness(ExperimentPageHarness);
    expect(await harness.getTitleText()).toBe('Experiment 123');

    state.paramMap.next(convertToParamMap({ xid: '456' }));

    expect(state.snackbarService.open).toHaveBeenCalledWith(
      'Failed to fetch experiment: not found',
    );
    expect(await harness.hasTitle()).toBe(false);
    expect(await harness.hasUrlsWidget()).toBe(false);
    expect(await harness.hasLoadingBar()).toBe(false);

    comp.refresh();

    expect(await harness.getTitleText()).toBe('Experiment 456');
    expect(await harness.getUrlLinkHrefs()).toEqual(['https://example.com/456']);
  });

  it('keeps loading bar visible when an in-flight fetch is superseded by route change or refresh', async () => {
    const firstRequest$ = new Subject<Experiment>();
    const secondRequest$ = new Subject<Experiment>();
    const thirdRequest$ = new Subject<Experiment>();
    state.experimentService.getExperiment
      .mockReturnValueOnce(firstRequest$)
      .mockReturnValueOnce(secondRequest$)
      .mockReturnValueOnce(thirdRequest$);

    const comp = bootstrap(ExperimentPage);
    const harness = await getHarness(ExperimentPageHarness);
    expect(await harness.isLoading()).toBe(true);

    state.paramMap.next(convertToParamMap({ xid: '456' }));
    expect(await harness.isLoading()).toBe(true);

    comp.refresh();
    expect(await harness.isLoading()).toBe(true);

    thirdRequest$.next(EXP_456);
    thirdRequest$.complete();

    expect(await harness.hasLoadingBar()).toBe(false);
    expect(await harness.getTitleText()).toBe('Experiment 456');
  });

  it('makes exactly one getExperiment request per initial load, refresh, and route change', async () => {
    state.experimentService.getExperiment.mockReturnValue(of(EXP_123));
    const comp = bootstrap(ExperimentPage);
    await getHarness(ExperimentPageHarness);

    expect(state.experimentService.getExperiment).toHaveBeenCalledTimes(1);
    expect(state.experimentService.getExperiment).toHaveBeenLastCalledWith('123');

    comp.refresh();
    await getHarness(ExperimentPageHarness);
    expect(state.experimentService.getExperiment).toHaveBeenCalledTimes(2);

    state.experimentService.getExperiment.mockReturnValue(of(EXP_456));
    state.paramMap.next(convertToParamMap({ xid: '456' }));
    await getHarness(ExperimentPageHarness);
    expect(state.experimentService.getExperiment).toHaveBeenCalledTimes(3);
    expect(state.experimentService.getExperiment).toHaveBeenLastCalledWith('456');
  });

  it('syncs tabs bidirectionally with ?tab= query parameter', async () => {
    bootstrap(ExperimentPage);
    const navSpy = vi.spyOn(TestBed.inject(Router), 'navigate').mockResolvedValue(true);
    const harness = await getHarness(ExperimentPageHarness);
    await harness.selectTab('Work Units');
    expect(navSpy).not.toHaveBeenCalled();
    state.queryParamMap.next(convertToParamMap({ tab: 'artifacts' }));
    expect(await harness.getSelectedTabLabel()).toBe('Artifacts');
    state.queryParamMap.next(convertToParamMap({ tab: 'work-units' }));
    expect(await harness.getSelectedTabLabel()).toBe('Work Units');
    await harness.selectTab('Artifacts');
    expect(navSpy).toHaveBeenCalledWith(
      [],
      expect.objectContaining({ queryParams: { tab: 'artifacts' }, replaceUrl: true }),
    );
  });
});

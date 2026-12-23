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

import type { SeriesOption, TitleComponentOption } from 'echarts';

import { getEmptyChartOption, VIRIDIS_COLOR_STOPS } from './echarts_theme';

describe('echarts_theme', () => {
  it('exports the 5-stop Viridis color ramp', () => {
    expect(VIRIDIS_COLOR_STOPS).toEqual(['#440154', '#3b528b', '#21918c', '#5ec962', '#fde725']);
  });

  it('builds empty chart options with default and custom messages', () => {
    const defaultOpt = getEmptyChartOption();
    expect((defaultOpt.title as TitleComponentOption)?.text).toBe('No metric data available');
    expect((defaultOpt.series as SeriesOption[])?.length).toBe(0);

    const customOpt = getEmptyChartOption('No study parameters available');
    expect((customOpt.title as TitleComponentOption)?.text).toBe('No study parameters available');
    expect((customOpt.series as SeriesOption[])?.length).toBe(0);
  });
});

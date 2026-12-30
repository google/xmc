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

import { cleanState, get, setupModule } from 'app/testing/test';

import { NOW_PROVIDER } from './constants';

describe('NOW_PROVIDER', () => {
  describe('default factory', () => {
    const state = cleanState(() => {
      setupModule({});
      return { now: get(NOW_PROVIDER) as () => number };
    }, beforeEach);

    it('delegates dynamically to Date.now()', () => {
      const spy = vi
        .spyOn(Date, 'now')
        .mockReturnValueOnce(1700000000123)
        .mockReturnValueOnce(1700000005000);

      expect(state.now()).toBe(1700000000123);
      expect(state.now()).toBe(1700000005000);
      expect(spy).toHaveBeenCalledTimes(2);
    });
  });

  describe('DI override', () => {
    const fixedNow = 1700000000999;
    const state = cleanState(() => {
      setupModule({
        providers: [{ provide: NOW_PROVIDER, useValue: () => fixedNow }],
      });
      return { now: get(NOW_PROVIDER) as () => number };
    }, beforeEach);

    it('returns the overridden timestamp in unit tests', () => {
      expect(state.now()).toBe(fixedNow);
    });
  });
});

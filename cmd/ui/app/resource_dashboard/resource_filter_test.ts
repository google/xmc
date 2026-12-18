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

import { expandResourceTypesWithParents, matchesResourceFilter } from './resource_filter';

describe('matchesResourceFilter', () => {
  it('should return false for empty inputs', () => {
    expect(matchesResourceFilter('', 'nvidia.com/gpu')).toBe(false);
    expect(matchesResourceFilter('nvidia.com/gpu', '')).toBe(false);
    expect(matchesResourceFilter('', '')).toBe(false);
  });

  it('should match exact identical strings', () => {
    expect(matchesResourceFilter('cpu', 'cpu')).toBe(true);
    expect(matchesResourceFilter('CPU', 'cpu')).toBe(true);
    expect(matchesResourceFilter('memory', 'memory')).toBe(true);
    expect(matchesResourceFilter('nvidia.com/gpu', 'nvidia.com/gpu')).toBe(true);
    expect(
      matchesResourceFilter(
        'nvidia.com/gpu: nvidia-tesla-a100',
        'nvidia.com/gpu: nvidia-tesla-a100',
      ),
    ).toBe(true);
  });

  it('should match specific compound resources when generic filter is selected', () => {
    expect(matchesResourceFilter('nvidia.com/gpu: nvidia-tesla-a100', 'nvidia.com/gpu')).toBe(true);
    expect(matchesResourceFilter('nvidia.com/gpu: nvidia-tesla-a100', 'nvidia.com/gpu:')).toBe(
      true,
    );
    expect(matchesResourceFilter('nvidia.com/gpu/sub-resource', 'nvidia.com/gpu/')).toBe(true);
    expect(matchesResourceFilter('nvidia.com/gpu: nvidia-l4', 'nvidia.com/gpu')).toBe(true);
    expect(matchesResourceFilter('nvidia.com/gpu: nvidia-tesla-a100', 'gpu')).toBe(true);
    expect(matchesResourceFilter('google.com/tpu: tpu-v5p', 'google.com/tpu')).toBe(true);
    expect(matchesResourceFilter('google.com/tpu: tpu-v5p', 'tpu')).toBe(true);
  });

  it('should NOT match generic queue when specific model filter is selected', () => {
    expect(matchesResourceFilter('nvidia.com/gpu', 'nvidia.com/gpu: nvidia-tesla-a100')).toBe(
      false,
    );
    expect(matchesResourceFilter('nvidia.com/gpu', 'nvidia.com/gpu: nvidia-l4')).toBe(false);
    expect(matchesResourceFilter('google.com/tpu', 'google.com/tpu: tpu-v5p')).toBe(false);
  });

  it('should NOT match different specific accelerators', () => {
    expect(
      matchesResourceFilter('nvidia.com/gpu: nvidia-l4', 'nvidia.com/gpu: nvidia-tesla-a100'),
    ).toBe(false);
    expect(
      matchesResourceFilter('nvidia.com/gpu: nvidia-tesla-a100', 'nvidia.com/gpu: nvidia-l4'),
    ).toBe(false);
  });

  it('should match when substring search term is used without domain prefix', () => {
    expect(matchesResourceFilter('nvidia.com/gpu: nvidia-tesla-a100', 'a100')).toBe(true);
    expect(matchesResourceFilter('nvidia.com/gpu: nvidia-tesla-a100', 'tesla')).toBe(true);
    expect(matchesResourceFilter('nvidia.com/gpu: nvidia-l4', 'l4')).toBe(true);
  });
});

describe('expandResourceTypesWithParents', () => {
  it('should add the generic parent and sort it before its models', () => {
    expect(
      expandResourceTypesWithParents([
        'nvidia.com/gpu: nvidia-tesla-a100',
        'nvidia.com/gpu: nvidia-l4',
      ]),
    ).toEqual(['nvidia.com/gpu', 'nvidia.com/gpu: nvidia-l4', 'nvidia.com/gpu: nvidia-tesla-a100']);
  });

  it('should not duplicate a parent that is already reported', () => {
    expect(
      expandResourceTypesWithParents(['nvidia.com/gpu', 'nvidia.com/gpu: nvidia-tesla-a100']),
    ).toEqual(['nvidia.com/gpu', 'nvidia.com/gpu: nvidia-tesla-a100']);
  });

  it('should leave non-compound types unchanged and sort all options', () => {
    expect(expandResourceTypesWithParents(['memory', 'google.com/tpu: tpu-v5p', 'cpu'])).toEqual([
      'cpu',
      'google.com/tpu',
      'google.com/tpu: tpu-v5p',
      'memory',
    ]);
  });
});

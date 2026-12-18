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

import { buildHeadroomDisplay, formatAcceleratorDisplay } from './availability_formatting';

describe('availability_formatting', () => {
  describe('formatAcceleratorDisplay', () => {
    it('formats compound GPU resource types into friendly title, subtitle, and card header', () => {
      expect(formatAcceleratorDisplay('nvidia.com/gpu: nvidia-tesla-h100')).toEqual({
        title: 'GPU H100',
        subtitle: 'nvidia.com/gpu: nvidia-tesla-h100',
        cardHeader: 'ALL GPU H100 (nvidia-tesla-h100)',
        unitPlural: 'GPUs',
      });
      expect(formatAcceleratorDisplay('nvidia.com/gpu: nvidia-a100-80gb')).toEqual({
        title: 'GPU A100 80GB',
        subtitle: 'nvidia.com/gpu: nvidia-a100-80gb',
        cardHeader: 'ALL GPU A100 80GB (nvidia-a100-80gb)',
        unitPlural: 'GPUs',
      });
    });

    it('avoids double GPU/TPU prefixes for prefixed model names', () => {
      expect(formatAcceleratorDisplay('gpu-h100').title).toBe('GPU H100');
      expect(formatAcceleratorDisplay('tpu-v5p').title).toBe('TPU v5p');
      expect(formatAcceleratorDisplay('google.com/tpu: tpu7x').title).toBe('TPU 7X');
      expect(formatAcceleratorDisplay('nvidia.com/gpu')).toEqual({
        title: 'GPU',
        subtitle: 'nvidia.com/gpu',
        cardHeader: 'ALL GPU (nvidia.com/gpu)',
        unitPlural: 'GPUs',
      });
    });

    it('formats generic non-GPU/TPU custom accelerators without unit suffix', () => {
      expect(formatAcceleratorDisplay('custom-accel')).toEqual({
        title: 'CUSTOM ACCEL',
        subtitle: 'custom-accel',
        cardHeader: 'ALL CUSTOM ACCEL (custom-accel)',
        unitPlural: '',
      });
    });
  });

  describe('buildHeadroomDisplay', () => {
    it('marks squeezed queues with amber warning and no plus sign even when headroom is 0', () => {
      const partialSqueeze = buildHeadroomDisplay(
        { freeCapacity: 18, freeCapacityWithBorrowing: 10 },
        18,
        10,
        'GPUs',
      );
      expect(partialSqueeze.headroomLabel).toBe('10 GPUs');
      expect(partialSqueeze.headroomClass).toBe('headroom-squeezed');
      expect(partialSqueeze.headroomIcon).toBe('warning');
      expect(partialSqueeze.headroomTooltip).toContain('Shared cohort pool depleted');

      const fullSqueeze = buildHeadroomDisplay(
        { freeCapacity: 8, freeCapacityWithBorrowing: 0 },
        8,
        0,
        'GPUs',
      );
      expect(fullSqueeze.headroomLabel).toBe('0');
      expect(fullSqueeze.headroomClass).toBe('headroom-squeezed');
      expect(fullSqueeze.headroomIcon).toBe('warning');
    });

    it('distinguishes borrowing-only, borrowing with free quota, balanced, and saturated rows', () => {
      const borrowingOnly = buildHeadroomDisplay(
        { freeCapacity: 0, freeCapacityWithBorrowing: 8 },
        0,
        8,
        'GPUs',
      );
      expect(borrowingOnly.headroomLabel).toBe('+8 GPUs');
      expect(borrowingOnly.headroomClass).toBe('headroom-borrowing-only');
      expect(borrowingOnly.headroomIcon).toBe('bolt');

      const borrowingWithFree = buildHeadroomDisplay(
        { freeCapacity: 32, freeCapacityWithBorrowing: 48 },
        32,
        48,
        'GPUs',
      );
      expect(borrowingWithFree.headroomLabel).toBe('+48 GPUs');
      expect(borrowingWithFree.headroomClass).toBe('headroom-positive');
      expect(borrowingWithFree.headroomIcon).toBe('bolt');

      const balanced = buildHeadroomDisplay(
        { freeCapacity: 10, freeCapacityWithBorrowing: 10 },
        10,
        10,
        'TPUs',
      );
      expect(balanced.headroomLabel).toBe('+10 TPUs');
      expect(balanced.headroomClass).toBe('headroom-positive');
      expect(balanced.headroomIcon).toBe('');

      const empty = buildHeadroomDisplay(
        { freeCapacity: 0, freeCapacityWithBorrowing: 0 },
        0,
        0,
        'GPUs',
      );
      expect(empty.headroomLabel).toBe('0');
      expect(empty.headroomClass).toBe('headroom-empty');
      expect(empty.headroomIcon).toBe('');
    });
  });
});

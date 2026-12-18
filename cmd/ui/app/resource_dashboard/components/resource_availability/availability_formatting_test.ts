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

import {
  aggregateAcceleratorCards,
  buildHeadroomDisplay,
  formatAcceleratorDisplay,
} from './availability_formatting';

describe('availability_formatting', () => {
  describe('formatAcceleratorDisplay', () => {
    it('formats compound GPU and TPU resource types into natural vendor/model titles', () => {
      expect(formatAcceleratorDisplay('nvidia.com/gpu: nvidia-tesla-h100')).toEqual({
        title: 'NVIDIA Tesla H100',
        subtitle: 'nvidia.com/gpu: nvidia-tesla-h100',
        rawModel: 'nvidia-tesla-h100',
        unitPlural: 'GPUs',
      });
      expect(formatAcceleratorDisplay('nvidia.com/gpu: nvidia-a100-80gb')).toEqual({
        title: 'NVIDIA A100 80GB',
        subtitle: 'nvidia.com/gpu: nvidia-a100-80gb',
        rawModel: 'nvidia-a100-80gb',
        unitPlural: 'GPUs',
      });
      expect(formatAcceleratorDisplay('nvidia.com/gpu: nvidia-l4').title).toBe('NVIDIA L4');
      expect(formatAcceleratorDisplay('nvidia.com/gpu: nvidia-v100').title).toBe('NVIDIA V100');
      expect(formatAcceleratorDisplay('google.com/tpu: tpu-v5p').title).toBe('TPU v5p');
      expect(formatAcceleratorDisplay('google.com/tpu: tpu7x').title).toBe('TPU 7X');
    });

    it('derives vendor/kind fallback for unprefixed suffixes and bare Kubernetes keys', () => {
      expect(formatAcceleratorDisplay('nvidia.com/gpu: h100-80gb').title).toBe('NVIDIA H100 80GB');
      expect(formatAcceleratorDisplay('amd.com/gpu: mi300x').title).toBe('AMD MI300X');
      expect(formatAcceleratorDisplay('google.com/tpu: v5p-8').title).toBe('TPU v5p 8');
      expect(formatAcceleratorDisplay('gpu: h100').title).toBe('GPU H100');
      expect(formatAcceleratorDisplay('gpu-h100').title).toBe('GPU H100');
      expect(formatAcceleratorDisplay('nvidia.com/gpu')).toEqual({
        title: 'NVIDIA GPU',
        subtitle: 'nvidia.com/gpu',
        rawModel: 'nvidia.com/gpu',
        unitPlural: 'GPUs',
      });
      expect(formatAcceleratorDisplay('google.com/tpu').title).toBe('TPU');
    });

    it('formats generic non-GPU/TPU custom accelerators without unit suffix', () => {
      expect(formatAcceleratorDisplay('custom-accel')).toEqual({
        title: 'Custom Accel',
        subtitle: 'custom-accel',
        rawModel: 'custom-accel',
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

    it('renders total headroom without leading plus across borrowing, balanced, and saturated rows', () => {
      const borrowingOnly = buildHeadroomDisplay(
        { freeCapacity: 0, freeCapacityWithBorrowing: 8 },
        0,
        8,
        'GPUs',
      );
      expect(borrowingOnly.headroomLabel).toBe('8 GPUs');
      expect(borrowingOnly.headroomClass).toBe('headroom-borrowing-only');
      expect(borrowingOnly.headroomIcon).toBe('bolt');

      const borrowingWithFree = buildHeadroomDisplay(
        { freeCapacity: 32, freeCapacityWithBorrowing: 48 },
        32,
        48,
        'GPUs',
      );
      expect(borrowingWithFree.headroomLabel).toBe('48 GPUs');
      expect(borrowingWithFree.headroomClass).toBe('headroom-positive');
      expect(borrowingWithFree.headroomIcon).toBe('bolt');

      const balanced = buildHeadroomDisplay(
        { freeCapacity: 10, freeCapacityWithBorrowing: 10 },
        10,
        10,
        'TPUs',
      );
      expect(balanced.headroomLabel).toBe('10 TPUs');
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

  describe('aggregateAcceleratorCards', () => {
    it('disambiguates colliding display titles with rawModel and marks squeezed cards', () => {
      const cards = aggregateAcceleratorCards([
        {
          resourceType: 'google.com/tpu: tpu-v5p',
          displayTitle: 'TPU v5p',
          allocated: 14,
          freeCapacity: 18,
          totalCapacity: 32,
          headroomClass: 'headroom-squeezed',
        },
        {
          resourceType: 'nvidia.com/gpu: nvidia-h100',
          displayTitle: 'NVIDIA H100',
          allocated: 8,
          freeCapacity: 8,
          totalCapacity: 16,
          headroomClass: 'headroom-positive',
        },
        {
          resourceType: 'nvidia.com/gpu: h100',
          displayTitle: 'NVIDIA H100',
          allocated: 4,
          freeCapacity: 4,
          totalCapacity: 8,
          headroomClass: 'headroom-positive',
        },
      ]);
      expect(cards.map((c) => c.cardHeader)).toEqual([
        'TPU v5p',
        'NVIDIA H100 (nvidia-h100)',
        'NVIDIA H100 (h100)',
      ]);
      expect(cards[0].freeCapacity).toBe(18);
      expect(cards[0].hasSqueezedQueue).toBeTrue();
      expect(cards[0].freeTooltip).toContain('cohort demand limits immediate headroom');
      expect(cards[1].hasSqueezedQueue).toBeFalse();
    });
  });
});

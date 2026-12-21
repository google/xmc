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

import { formatAcceleratorDisplay } from './availability_formatting';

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

    it('derives vendor/kind structurally from Kubernetes resource domains and bare keys', () => {
      expect(formatAcceleratorDisplay('nvidia.com/gpu: h100-80gb').title).toBe('NVIDIA H100 80GB');
      expect(formatAcceleratorDisplay('gpu.nvidia.com/gpu: h100').title).toBe('NVIDIA H100');
      expect(formatAcceleratorDisplay('amd.com/gpu: mi300x').title).toBe('AMD MI300X');
      expect(formatAcceleratorDisplay('intel.com/gpu: max-1550').title).toBe('INTEL MAX 1550');
      expect(formatAcceleratorDisplay('habana.ai/gaudi: gaudi2').title).toBe('HABANA GAUDI2');
      expect(formatAcceleratorDisplay('habana.ai/gaudi').title).toBe('HABANA Gaudi');
      expect(formatAcceleratorDisplay('google.com/tpu: v5p-8').title).toBe('TPU v5p 8');
      expect(formatAcceleratorDisplay('gpu: h100').title).toBe('GPU H100');
      expect(formatAcceleratorDisplay('gpu-h100').title).toBe('GPU H100');
      expect(formatAcceleratorDisplay('nvidia-h100').title).toBe('Nvidia H100');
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
});

# Copyright 2026 Google LLC
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#      http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""XManager on Cloud (XMC) client package (`xm_cloud.artifact`, `xm_cloud.dashboard`, `xm_cloud.executor`, `xm_cloud.packaging`, `xm_cloud.snapshot_code`, `xm_cloud.study`, and the `xmc` CLI)."""

from xm_cloud._study import Study, study

__all__ = ["Study", "study"]

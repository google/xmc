# Copyright 2026 Google LLC
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Single source of the xmanager-cloud distribution version.

pyproject.toml reads it as the distribution version, xmanager_cloud re-exports
it as xmanager_cloud.__version__, and `.github/workflows/release-pypi.yml`
stamps it from the canonical SemVer release tag via
`tools/release/pypi_release.py stamp-version`.
"""

__version__ = "1.0.0.dev0"

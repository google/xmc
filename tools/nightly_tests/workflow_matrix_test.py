#!/usr/bin/env python3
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

"""Unit tests for tools.nightly_tests.workflow_matrix."""

import os
import pathlib
import tempfile
import textwrap
import unittest

from tools.nightly_tests import workflow_matrix as wm

_WORKFLOW_SAMPLE = textwrap.dedent(
    """\
    jobs:
      a:
        strategy:
          matrix:
            example:
              - id: 'ok_job'
                name: "OK Job"
                example_path: examples/ok_job  # inline comment
                entrypoint: 'launch.py'
                expected_work_units: 3
                expected_duration_sec: '60'
            id: 'not_an_item_key'
        steps:
          - name: 'Step sharing matrix key'
            with:
              example_path: 'ignored/outside/matrix'
      b:
        strategy:
          matrix:
            id: 'stray'
            entrypoint: 'stray.py'
            example:
              - id: "ui_only"
                entrypoint: 'unterminated
    """
)


class WorkflowMatrixTest(unittest.TestCase):
    """Tests for workflow YAML matrix parsing, path resolution, and filter validation."""

    def test_parse_matrix_items_scopes_to_list_items_and_unquotes(self) -> None:
        expected_first = {
            "id": "ok_job",
            "name": "OK Job",
            "example_path": "examples/ok_job",
            "entrypoint": "launch.py",
            "expected_work_units": "3",
            "expected_duration_sec": "60",
        }
        self.assertEqual(
            wm.parse_matrix_items(_WORKFLOW_SAMPLE),
            [expected_first, {"id": "ui_only", "entrypoint": "unterminated"}],
        )

    def test_parse_matrix_items_ignores_scalar_matrix_dimensions(self) -> None:
        workflow = textwrap.dedent(
            """\
            jobs:
              import-smoke:
                strategy:
                  matrix:
                    xmanager_version:
                      - '0.8.5.post1'
                      - '0.8.4'
              e2e:
                strategy:
                  matrix:
                    xmanager_version:
                      - '0.8.5.post1'
                      - '0.8.4'
                    example:
                      - id: 'simple_job'
                        name: 'Simple Job'
            """
        )
        self.assertEqual(
            wm.parse_matrix_items(workflow),
            [{"id": "simple_job", "name": "Simple Job"}],
        )

    def test_parse_matrix_items_ignores_include_and_exclude_blocks(self) -> None:
        workflow = textwrap.dedent(
            """\
            jobs:
              e2e:
                strategy:
                  matrix:
                    xmanager_version:
                      - '0.8.5.post1'
                      - '0.8.4'
                    exclude:
                      - xmanager_version: '0.8.4'
                        example:
                          id: 'admin_panel_ui'
                          name: 'Admin Panel'
                      - example: {id: 'flow_excluded'}
                    include:
                      - xmanager_version: '0.8.5.post1'
                        example:
                          id: 'simple_job'
                        extra_flag: 'true'
                    example:
                      - id: 'simple_job'
                        name: 'Simple Job'
                      - id: 'admin_panel_ui'
                        name: 'Admin Panel'
              compact:
                strategy:
                  matrix:
                    exclude:
                    - xmanager_version: '0.8.4'
                      example:
                        id: 'compact_excluded'
                    include:
                    - xmanager_version: '0.8.5.post1'
                      example:
                        id: 'compact_included'
                    example:
                    - id: 'compact_job'
                      name: 'Compact Job'
            """
        )
        self.assertEqual(
            wm.parse_matrix_items(workflow),
            [
                {"id": "simple_job", "name": "Simple Job"},
                {"id": "admin_panel_ui", "name": "Admin Panel"},
                {"id": "compact_job", "name": "Compact Job"},
            ],
        )

    def test_resolve_workflow_path_handles_repo_dir_cwd_and_default(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_str:
            tmp_dir = pathlib.Path(tmp_str)
            self.assertEqual(wm.resolve_workflow_path(tmp_dir), tmp_dir / wm.WORKFLOW_REL)
            self.addCleanup(os.chdir, pathlib.Path.cwd())
            os.chdir(tmp_dir)
            self.assertEqual(wm.resolve_workflow_path(), wm.DEFAULT_WORKFLOW)
            local_wf = tmp_dir / wm.WORKFLOW_REL
            local_wf.parent.mkdir(parents=True)
            local_wf.write_text("jobs: {}\n", encoding="utf-8")
            self.assertEqual(wm.resolve_workflow_path(), wm.WORKFLOW_REL)

    def test_validate_examples_filter_accepts_valid_ids_and_rejects_malformed(self) -> None:
        items = wm.parse_matrix_items(_WORKFLOW_SAMPLE)
        self.assertEqual(wm.validate_examples_filter("", items), frozenset())
        self.assertEqual(
            wm.validate_examples_filter("OK_JOB,ui_only", items), frozenset({"ok_job", "ui_only"})
        )
        for invalid in (
            "bad",
            "ok_job, ui_only",
            "ok_job,",
            ",ok_job",
            "ok_job,,ui_only",
            ",",
            " ",
        ):
            with self.subTest(invalid=invalid), self.assertRaisesRegex(ValueError, "ok_job"):
                wm.validate_examples_filter(invalid, items)
        with self.assertRaisesRegex(ValueError, "no matrix.example.id"):
            wm.validate_examples_filter("ok_job", [])


if __name__ == "__main__":
    unittest.main()

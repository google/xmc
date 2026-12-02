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

"""Table-driven unit tests for tools.versioning.semver."""

import unittest

from tools.versioning.semver import parse_semver


class ParseSemverTest(unittest.TestCase):
    """Tests for parse_semver covering all caller input shapes and edge cases."""

    def test_strict_semver_valid_and_fallback(self) -> None:
        cases: list[tuple[object, tuple[int, int, int]]] = [
            ("0.5.0", (0, 5, 0)),
            ("v1.2.3", (1, 2, 3)),
            ("1.2.3-rc1", (1, 2, 3)),
            ("v3.14.2+g0a1b2c", (3, 14, 2)),
            ("  v1.2.3  ", (1, 2, 3)),
            ("  2.4.6\n", (2, 4, 6)),
            ("refs/tags/v1.2.3", (1, 2, 3)),
            ("origin/tags/v2.4.6", (2, 4, 6)),
            ("refs/tags/0.5.0", (0, 5, 0)),
            ("1.12.2", (1, 12, 2)),
            ("1.12.2-dev", (1, 12, 2)),
            ("validation-1.0.0", (0, 0, 0)),
            ("value-1.0.0", (0, 0, 0)),
            ("v3.14", (0, 0, 0)),
            ("3", (0, 0, 0)),
            ("invalid", (0, 0, 0)),
            ("", (0, 0, 0)),
            ("   ", (0, 0, 0)),
            (None, (0, 0, 0)),
            (123, (0, 0, 0)),
        ]
        for raw, expected in cases:
            with self.subTest(raw=raw):
                self.assertEqual(parse_semver(raw), expected)  # type: ignore[arg-type]

    def test_partial_semver_zero_pads_and_strips_suffixes(self) -> None:
        cases: list[tuple[str, tuple[int, int, int]]] = [
            ("v3.14.2+g0a1b2c", (3, 14, 2)),
            ("v3.14", (3, 14, 0)),
            ("3", (3, 0, 0)),
            ("v3.14-rc1", (3, 14, 0)),
            ("v3.14+build2", (3, 14, 0)),
            ("1.12.2", (1, 12, 2)),
            ("1.12.2-dev", (1, 12, 2)),
            ("refs/tags/v3.14", (3, 14, 0)),
            ("  v3.14  ", (3, 14, 0)),
        ]
        for raw, expected in cases:
            with self.subTest(raw=raw):
                self.assertEqual(
                    parse_semver(raw, allow_partial=True, default=None),
                    expected,
                )

    def test_default_none_raises_value_error_on_invalid_inputs(self) -> None:
        invalid_inputs: list[tuple[object, bool]] = [
            ("invalid", False),
            ("invalid", True),
            ("", False),
            ("", True),
            ("   ", True),
            ("validation-1.0.0", False),
            ("validation-1.0.0", True),
            ("v3.14", False),
            (None, True),
            (123, True),
        ]
        for raw, allow_partial in invalid_inputs:
            with self.subTest(raw=raw, allow_partial=allow_partial):
                with self.assertRaises(ValueError):
                    parse_semver(
                        raw,  # type: ignore[arg-type]
                        allow_partial=allow_partial,
                        default=None,
                    )

    def test_custom_default_tuple(self) -> None:
        self.assertEqual(parse_semver("invalid", default=(1, 0, 0)), (1, 0, 0))


if __name__ == "__main__":
    unittest.main()

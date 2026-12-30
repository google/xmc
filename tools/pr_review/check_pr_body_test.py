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

"""Unit tests for tools.pr_review.check_pr_body."""

from __future__ import annotations

import argparse
import io
import json
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from tools.common.tool_utils import HandledError
from tools.pr_review import check_pr_body as cli

_VALID_ASSUMPTION = "- Cache is warm — CI seeds it nightly — first run is slower"


def _body(assumptions: str = _VALID_ASSUMPTION, *, omit: str = "", tag: bool = True) -> str:
    """Builds a template-conformant PR body, optionally omitting one section."""
    sections = {
        "Summary": "Adds a thing.",
        "Motivation & Context": "Because.",
        "Key Changes": "- Change one\n  - nested detail",
        "Assumptions": assumptions,
        "Verification & Testing": "```bash\n## not a heading\nbazel test //...\n```",
        "Related Issues / Bugs": "N/A",
    }
    parts = [f"## {name}\n{text}\n" for name, text in sections.items() if name != omit]
    trailer = "TAG=agy\nCONV=abc\n" if tag else "CONV=abc\n"
    return "\n".join(parts) + "\n" + trailer


def _violations(text: str) -> list[dict]:
    """Returns the violations raised for text, or [] when it passes."""
    try:
        cli.check_body(text)
    except HandledError as e:
        assert e.details is not None
        return list(e.details["violations"])
    return []


class AssumptionViolationTest(unittest.TestCase):
    """Bullet-format predicate across positive and negative boundary sets."""

    def test_classifies_bullets(self) -> None:
        cases = {
            "valid": ("a — b — c", None),
            "four_parts": ("a — b — c — d", None),
            "none_exact": (cli.NONE_BULLET, None),
            "code_span_dash_plus_two": ("`x — y` holds — why — impact", None),
            "none_without_period": ("None — requirements were fully specified", "1 ' — '"),
            "one_separator": ("a — b", "1 ' — '"),
            "no_separator": ("Plain prose assumption.", "0 ' — '"),
            "dash_only_in_code_span": ("`a — b — c` only", "0 ' — '"),
            "double_backtick_span": ("``a — b`` — why", "1 ' — '"),
            "hyphen_not_em_dash": ("a - b - c", "0 ' — '"),
            "no_spaces_around_dash": ("a—b—c", "0 ' — '"),
            "empty_middle": ("a —  — c", "empty part"),
            "empty_last": ("a — b — ", "empty part"),
            "all_placeholders": (
                "<Assumption made during development> — <why it was assumed> — <impact if wrong>",
                "template placeholders",
            ),
            "code_span_angle_brackets": ("`<a>` — `<b>` — `<c>`", None),
        }
        for name, (text, expected) in cases.items():
            with self.subTest(name=name):
                reason = cli.assumption_violation(text)
                if expected is None:
                    self.assertIsNone(reason)
                else:
                    self.assertIn(expected, reason or "")

    def test_hostile_text_is_scanned_in_bounded_time(self) -> None:
        size = 65_536  # GitHub's limit for a PR description.
        for text in ("`" * size + "a", "` " * (size // 2), "``a`" * (size // 4)):
            with self.subTest(text[:8]):
                start = time.monotonic()
                cli.assumption_violation(text)
                self.assertLess(time.monotonic() - start, 5.0)


class CheckBodyTest(unittest.TestCase):
    """End-to-end body validation."""

    def test_valid_body_passes(self) -> None:
        result = cli.check_body(_body())
        self.assertEqual(result["sections"], list(cli.REQUIRED_SECTIONS))
        self.assertEqual(result["assumption_count"], 1)

    def test_each_missing_section_is_reported(self) -> None:
        expected_required = [f"## {name}" for name in cli.REQUIRED_SECTIONS]
        for name in cli.REQUIRED_SECTIONS:
            with self.subTest(section=name):
                with self.assertRaises(HandledError) as ctx:
                    cli.check_body(_body(omit=name))
                assert ctx.exception.details is not None
                self.assertIn(
                    {"line": None, "text": f"## {name}", "reason": "missing required section"},
                    ctx.exception.details["violations"],
                )
                self.assertEqual(ctx.exception.details["required_sections"], expected_required)
                self.assertIn("details.required_sections", ctx.exception.instruction)
                self.assertIn("--print-template", ctx.exception.instruction)

    def test_missing_multiple_sections_includes_full_required_list(self) -> None:
        draft = f"## Summary\nAdds a thing.\n\n## Assumptions\n{_VALID_ASSUMPTION}\n\nTAG=agy\n"
        with self.assertRaises(HandledError) as ctx:
            cli.check_body(draft)
        assert ctx.exception.details is not None
        self.assertEqual(
            [v["text"] for v in ctx.exception.details["violations"]],
            [
                "## Motivation & Context",
                "## Key Changes",
                "## Verification & Testing",
                "## Related Issues / Bugs",
            ],
        )
        self.assertEqual(
            ctx.exception.details["required_sections"],
            [f"## {name}" for name in cli.REQUIRED_SECTIONS],
        )

    def test_missing_tag_line_is_reported(self) -> None:
        with self.assertRaises(HandledError) as ctx:
            cli.check_body(_body(tag=False))
        assert ctx.exception.details is not None
        self.assertEqual(
            ctx.exception.details["violations"],
            [{"line": None, "text": "TAG=agy", "reason": "missing TAG=agy line"}],
        )
        self.assertNotIn("required_sections", ctx.exception.details)
        self.assertNotIn("details.required_sections", ctx.exception.instruction)

    def test_assumption_only_violation_omits_required_sections(self) -> None:
        with self.assertRaises(HandledError) as ctx:
            cli.check_body(_body("- incomplete — missing impact"))
        assert ctx.exception.details is not None
        self.assertNotIn("required_sections", ctx.exception.details)
        self.assertNotIn("details.required_sections", ctx.exception.instruction)

    def test_none_forms(self) -> None:
        for name, assumptions in {
            "bullet": f"- {cli.NONE_BULLET}",
            "paragraph": cli.NONE_BULLET,
        }.items():
            with self.subTest(form=name):
                self.assertEqual(cli.check_body(_body(assumptions))["assumption_count"], 0)

    def test_malformed_bullets_report_line_and_text(self) -> None:
        text = _body("Intro paragraph.\n- a — b\n* x — y — z\n+ prose only")
        self.assertEqual(
            [(v["line"], v["text"]) for v in _violations(text)],
            [(13, "a — b"), (15, "prose only")],
        )

    def test_nested_bullets_and_wrapped_lines(self) -> None:
        assumptions = (
            "- Wrapped assumption —\n  why it holds — impact\n"
            "  - nested bullet without separators\n"
            "    continuation of nested bullet\n"
            "- second — why — impact"
        )
        result = cli.check_body(_body(assumptions))
        self.assertEqual(result["assumption_count"], 2)

    def test_fenced_code_in_assumptions_is_ignored(self) -> None:
        assumptions = f"{_VALID_ASSUMPTION}\n~~~~text\n- not a bullet\n~~~\n## nor a heading\n~~~~"
        self.assertEqual(cli.check_body(_body(assumptions))["assumption_count"], 1)

    def test_crlf_line_endings(self) -> None:
        text = _body("- a — b — c\n- bad").replace("\n", "\r\n")
        self.assertEqual([v["text"] for v in _violations(text)], ["bad"])

    def test_empty_assumptions_section(self) -> None:
        self.assertEqual(
            _violations(_body("")),
            [{"line": None, "text": "## Assumptions", "reason": "section has no bullets"}],
        )

    def test_tag_line_and_h1_end_sections(self) -> None:
        text = _body() + "\n- trailer bullet after TAG\n# Title\n- after h1"
        self.assertEqual(_violations(text), [])

    def test_closing_hashes_and_spaces_are_not_part_of_the_title(self) -> None:
        text = _body().replace("## Summary\n", "## Summary ## \t\n")
        self.assertEqual(_violations(text), [])

    def test_level_three_heading_stays_in_section(self) -> None:
        text = _body(f"### Details\n{_VALID_ASSUMPTION}\n- bad")
        self.assertEqual([v["text"] for v in _violations(text)], ["bad"])

    def test_none_line_without_blank_line_does_not_extend_previous_bullet(self) -> None:
        text = _body(f"- incomplete — missing impact\n{cli.NONE_BULLET}")
        self.assertEqual([v["text"] for v in _violations(text)], ["incomplete — missing impact"])


class RenderTemplateTest(unittest.TestCase):
    """Canonical PR body template rendering and validation against .github template."""

    _TEMPLATE_PLACEHOLDER = (
        "- <Assumption made during development> — <why it was assumed> — <impact if wrong>"
    )

    def test_template_matches_required_sections_and_trailers(self) -> None:
        template = cli.render_template()
        parsed = cli.parse_body(template)
        self.assertEqual(
            [name for name in parsed.sections if name in cli.REQUIRED_SECTIONS],
            list(cli.REQUIRED_SECTIONS),
        )
        self.assertIn(self._TEMPLATE_PLACEHOLDER, template)
        self.assertIn(cli.NONE_BULLET, template)
        self.assertIn("\nTAG=agy\n", template)
        self.assertIn("\nCONV=<conversation_id>\n", template)

    def test_unedited_template_fails_only_on_placeholder_assumption(self) -> None:
        with self.assertRaises(HandledError) as ctx:
            cli.check_body(cli.render_template())
        assert ctx.exception.details is not None
        self.assertNotIn("required_sections", ctx.exception.details)
        self.assertEqual(len(ctx.exception.details["violations"]), 1)
        self.assertIn("template placeholders", ctx.exception.details["violations"][0]["reason"])

    def test_template_passes_validation_when_filled_in(self) -> None:
        filled = cli.render_template().replace(self._TEMPLATE_PLACEHOLDER, f"- {cli.NONE_BULLET}")
        filled = filled.replace("CONV=<conversation_id>", "CONV=conv-123")
        result = cli.check_body(filled)
        self.assertEqual(
            [name for name in result["sections"] if name in cli.REQUIRED_SECTIONS],
            list(cli.REQUIRED_SECTIONS),
        )
        self.assertEqual(result["assumption_count"], 0)

    def test_unreadable_template_raises_handled_error(self) -> None:
        with self.assertRaisesRegex(HandledError, "Cannot read PR body template"):
            cli.render_template(Path("/nonexistent/PULL_REQUEST_TEMPLATE.md"))


class CliTest(unittest.TestCase):
    """CLI input handling, JSON output and exit codes."""

    def _run_raw(self, *argv: str, stdin: str = "") -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with (
            mock.patch.dict("os.environ", {"XMC_BYPASS_VENV": "1"}),
            mock.patch("sys.argv", ["check_pr_body.py", *argv]),
            mock.patch("sys.stdin", io.StringIO(stdin)),
            mock.patch("sys.stdout", out),
            mock.patch("sys.stderr", err),
            self.assertRaises(SystemExit) as exit_ctx,
        ):
            cli.main()
        return int(exit_ctx.exception.code or 0), out.getvalue(), err.getvalue()

    def _run(self, *argv: str, stdin: str = "") -> tuple[int, dict]:
        code, out, err = self._run_raw(*argv, stdin=stdin)
        used, unused = (err, out) if code else (out, err)
        self.assertEqual(unused, "")
        return code, json.loads(used)

    def test_body_file_success(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "pr_body.md"
            path.write_text(_body(), encoding="utf-8")
            code, payload = self._run("--body-file", str(path))
        self.assertEqual(code, 0)
        self.assertEqual(payload["status"], "success")
        self.assertEqual(payload["result"]["assumption_count"], 1)

    def test_stdin_violations_exit_one_with_instruction(self) -> None:
        code, payload = self._run("--body-file", "-", stdin=_body("- a — b"))
        self.assertEqual(code, 1)
        self.assertEqual(payload["error_type"], "handled")
        self.assertIn("<impact if", payload["instruction"])
        self.assertEqual(payload["details"]["violations"][0]["line"], 12)
        self.assertNotIn("required_sections", payload["details"])

    def test_stdin_missing_section_reports_required_sections(self) -> None:
        code, payload = self._run("--body-file", "-", stdin=_body(omit="Summary"))
        self.assertEqual(code, 1)
        self.assertEqual(payload["error_type"], "handled")
        self.assertEqual(
            payload["details"]["required_sections"],
            [f"## {name}" for name in cli.REQUIRED_SECTIONS],
        )
        self.assertIn("details.required_sections", payload["instruction"])
        self.assertIn("--print-template", payload["instruction"])

    def test_print_template_outputs_template_and_exits_zero(self) -> None:
        code, stdout, stderr = self._run_raw("--print-template")
        self.assertEqual(code, 0)
        self.assertEqual(stderr, "")
        self.assertEqual(stdout, cli.render_template())

        unedited_code, unedited_payload = self._run("--body-file", "-", stdin=stdout)
        self.assertEqual(unedited_code, 1)
        self.assertNotIn("required_sections", unedited_payload["details"])
        self.assertEqual(len(unedited_payload["details"]["violations"]), 1)
        self.assertIn(
            "template placeholders", unedited_payload["details"]["violations"][0]["reason"]
        )

        filled = stdout.replace(
            "- <Assumption made during development> — <why it was assumed> — <impact if wrong>",
            _VALID_ASSUMPTION,
        )
        validate_code, payload = self._run("--body-file", "-", stdin=filled)
        self.assertEqual(validate_code, 0)
        self.assertEqual(payload["status"], "success")
        self.assertEqual(payload["result"]["assumption_count"], 1)

    def test_print_template_unreadable_exits_one_with_handled_json(self) -> None:
        with mock.patch.object(cli, "PR_TEMPLATE_PATH", Path("/nonexistent/template.md")):
            code, payload = self._run("--print-template")
        self.assertEqual(code, 1)
        self.assertEqual(payload["error_type"], "handled")
        self.assertIn("Cannot read PR body template", payload["message"])

    def test_mutually_exclusive_and_missing_args_exit_two(self) -> None:
        for name, argv in {
            "missing_both": (),
            "both_provided": ("--print-template", "--body-file", "-"),
        }.items():
            with self.subTest(case=name):
                code, stdout, stderr = self._run_raw(*argv)
                self.assertEqual(code, 2)
                self.assertEqual(stdout, "")
                self.assertTrue(stderr)

    def test_missing_file_is_handled_error(self) -> None:
        with self.assertRaises(HandledError) as ctx:
            cli.check_pr_body(argparse.Namespace(body_file="/nonexistent/pr_body.md"))
        self.assertIn("Cannot read PR body file", ctx.exception.message)
        self.assertIn("--body-file", ctx.exception.instruction)

    def test_oversized_input_is_a_handled_error(self) -> None:
        largest = "é" * cli.MAX_BODY_CHARS
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "pr_body.md"
            for body_file in (str(path), "-"):
                for text, too_large in ((largest, False), (largest + "x", True)):
                    path.write_text(text, encoding="utf-8")
                    with (
                        self.subTest(body_file=body_file, too_large=too_large),
                        mock.patch("sys.stdin", io.StringIO(text)),
                    ):
                        if too_large:
                            with self.assertRaisesRegex(HandledError, "exceeds"):
                                cli.read_body(body_file)
                        else:
                            self.assertEqual(len(cli.read_body(body_file)), len(text))

    def test_undecodable_or_invalid_inputs_are_handled_errors(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "pr_body.md"
            path.write_bytes(b"\xff\xfe")
            for body_file in (str(path), "nul\0byte.md"):
                with self.subTest(body_file), self.assertRaisesRegex(HandledError, "Cannot read"):
                    cli.read_body(body_file)
        undecodable = io.TextIOWrapper(io.BytesIO(b"\xff"), encoding="utf-8")
        for stdin, reason in ((undecodable, "Cannot read"), (None, "stdin is closed")):
            with (
                self.subTest(reason),
                mock.patch("sys.stdin", stdin),
                self.assertRaisesRegex(HandledError, reason),
            ):
                cli.read_body("-")


if __name__ == "__main__":
    unittest.main()

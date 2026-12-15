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

"""Tests for check_doc_links."""

from __future__ import annotations

import argparse
import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stderr
from pathlib import Path
from unittest import mock

_REPO_ROOT = Path(__file__).resolve().parents[2]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from tools.common.tool_utils import HandledError  # noqa: E402
from tools.lint import check_doc_links as cli  # noqa: E402
from tools.lint.check_agent_doc_paths import tracked_paths  # noqa: E402

_EXISTING = tracked_paths(
    [
        "README.md",
        "docs/developer.md",
        "docs/my file.md",
        "docs/foo(1).md",
        "deploy/ctk_v2/README.md",
    ]
)


class ResolveRepoTargetTest(unittest.TestCase):
    def test_ignores_external_and_anchor_links(self) -> None:
        self.assertEqual(cli.resolve_repo_target("docs/a.md", "https://example.com"), ("", None))
        self.assertEqual(cli.resolve_repo_target("docs/a.md", "HTTPS://example.com"), ("", None))
        self.assertEqual(cli.resolve_repo_target("docs/a.md", "http://example.com"), ("", None))
        self.assertEqual(cli.resolve_repo_target("docs/a.md", "mailto:x@example.com"), ("", None))
        self.assertEqual(cli.resolve_repo_target("docs/a.md", "MAILTO:x@example.com"), ("", None))
        self.assertEqual(cli.resolve_repo_target("docs/a.md", "gs://bucket/path"), ("", None))
        self.assertEqual(cli.resolve_repo_target("docs/a.md", "//example.com/path"), ("", None))
        self.assertEqual(cli.resolve_repo_target("docs/a.md", "#section"), ("", None))

    def test_resolves_relative_links_with_fragments(self) -> None:
        self.assertEqual(
            cli.resolve_repo_target("docs/design/topologies.md", "../../deploy/ctk_v2/README.md#s"),
            ("deploy/ctk_v2/README.md", None),
        )
        self.assertEqual(
            cli.resolve_repo_target("docs/a.md", "../README.md?plain=1"),
            ("README.md", None),
        )
        self.assertEqual(
            cli.resolve_repo_target("docs/a.md", "/docs/developer.md"),
            ("docs/developer.md", None),
        )
        self.assertEqual(
            cli.resolve_repo_target("docs/a.md", "my%20file.md"),
            ("docs/my file.md", None),
        )
        self.assertEqual(
            cli.resolve_repo_target("docs/a.md", "my%20file.md?plain=1#section"),
            ("docs/my file.md", None),
        )

    def test_flags_repo_escape_and_file_uri(self) -> None:
        self.assertEqual(
            cli.resolve_repo_target("docs/a.md", "../../outside.md"),
            ("../outside.md", "escapes_repo"),
        )
        self.assertEqual(
            cli.resolve_repo_target("docs/a.md", "/../../outside.md"),
            ("../../outside.md", "escapes_repo"),
        )
        self.assertEqual(
            cli.resolve_repo_target("docs/a.md", "%2e%2e/%2e%2e/outside.md"),
            ("../outside.md", "escapes_repo"),
        )
        self.assertEqual(
            cli.resolve_repo_target("docs/a.md", "file:///tmp/x.md"),
            ("file:///tmp/x.md", "forbidden_url"),
        )
        self.assertEqual(
            cli.resolve_repo_target("docs/a.md", "FILE:///tmp/x.md"),
            ("FILE:///tmp/x.md", "forbidden_url"),
        )


class FindLineViolationsTest(unittest.TestCase):
    def test_allows_existing_targets_and_code_examples(self) -> None:
        text = (
            "See [Dev Guide](developer.md#setup), [Ümlaut](/docs/developer.md), and `file:///tmp/example`.\n"
            "````md\n"
            "```md\n"
            "[missing](nonexistent.md) http://go/example\n"
            "```\n"
            "````\n"
            "~~~~bash\n"
            "[tilde-nested](nonexistent.md)\n"
            "~~~~\n"
        )
        found = []
        for lineno, prose in cli.iter_prose_lines(text):
            found.extend(cli.find_line_violations("docs/a.md", lineno, prose, _EXISTING))
        self.assertEqual(found, [])

    def test_handles_empty_malformed_unclosed_fence_and_multibyte(self) -> None:
        self.assertEqual(list(cli.iter_prose_lines("")), [])
        malformed = "[unclosed(target.md) and 日本語 [broken](missing-日本語.md)\n"
        malformed_found = []
        for lineno, prose in cli.iter_prose_lines(malformed):
            malformed_found.extend(cli.find_line_violations("docs/a.md", lineno, prose, _EXISTING))
        self.assertEqual(
            [(v.kind, v.target) for v in malformed_found],
            [("missing_target", "docs/missing-日本語.md")],
        )
        unclosed_fence = "```\n[ignored](nope.md)\n"
        self.assertEqual(list(cli.iter_prose_lines(unclosed_fence)), [])

    def test_handles_nested_links_parens_spaces_refs_and_fence_edges(self) -> None:
        valid = (
            "[![alt](developer.md)](/docs/foo(1).md) "
            "[space](<my file.md> 'title') "
            "[ext](//example.com/a) "
            "[gcs](gs://my-bucket/obj)\n"
            "[ref]: /docs/developer.md\n"
        )
        valid_found = []
        for lineno, prose in cli.iter_prose_lines(valid):
            valid_found.extend(cli.find_line_violations("docs/a.md", lineno, prose, _EXISTING))
        self.assertEqual(valid_found, [])

        tricky = (
            "Use ```file:///tmp/x``` and [broken1](m1.md)\n"
            "Use ``unclosed [broken2](m2.md) and `ok`\n"
            "Use ``foo``` and [broken3](m3.md) and `bar`\n"
            "[![alt](missing_img.png)](missing_outer.md)\n"
            "[trailing](file:///tmp/x.md.)\n"
            "[badref]: ../missing_ref.md\n"
        )
        tricky_found = []
        for lineno, prose in cli.iter_prose_lines(tricky):
            tricky_found.extend(cli.find_line_violations("docs/a.md", lineno, prose, _EXISTING))
        self.assertEqual(
            [(v.line, v.kind, v.target) for v in tricky_found],
            [
                (1, "missing_target", "docs/m1.md"),
                (2, "missing_target", "docs/m2.md"),
                (3, "missing_target", "docs/m3.md"),
                (4, "missing_target", "docs/missing_img.png"),
                (4, "missing_target", "docs/missing_outer.md"),
                (5, "forbidden_url", "file:///tmp/x.md"),
                (6, "missing_target", "missing_ref.md"),
            ],
        )

    def test_flags_missing_relative_links_and_internal_urls(self) -> None:
        text = (
            "Old [link](missing.md) and [corp](https://moma.corp.google.com/foo) "
            "plus http://go/internal-doc, [proto](//go/proto-doc), "
            "https://example.com/a//go/safe, and file:///etc/passwd.\n"
        )
        found = []
        for lineno, prose in cli.iter_prose_lines(text):
            found.extend(cli.find_line_violations("docs/a.md", lineno, prose, _EXISTING))
        self.assertEqual(
            [(v.kind, v.target) for v in found],
            [
                ("missing_target", "docs/missing.md"),
                ("forbidden_url", "moma.corp.google.com"),
                ("forbidden_url", "http://go/internal-doc"),
                ("forbidden_url", "//go/proto-doc"),
                ("forbidden_url", "file:///etc/passwd"),
            ],
        )

    def test_ignores_agents_docs(self) -> None:
        self.assertFalse(cli.is_checked_doc(".agents/rules/markdown.md"))
        self.assertTrue(cli.is_checked_doc("docs/developer.md"))
        self.assertTrue(cli.is_checked_doc("README.md"))


class ExtractMarkdownAnchorsTest(unittest.TestCase):
    def test_slugify_gfm_heading_table(self) -> None:
        cases = [
            ("`--flag=<value>`", "--flagvalue"),
            ("`Map<K, V>` usage", "mapk-v-usage"),
            ("Foo <sup>1</sup>", "foo-1"),
            ("`foo_bar`: Step 1! (v2.0)", "foo_bar-step-1-v20"),
            ("📦 Installation", "-installation"),
            ("Ümlaut & 日本語 Guide", "ümlaut--日本語-guide"),
            ("[Link `code`](other.md)", "link-code"),
            ("_important_ note and `snake_case`", "important-note-and-snake_case"),
            ("![logo](x.png) XMC", "-xmc"),
            ("हिन्दी", "हिन्दी"),
            ("A &amp; B", "a--b"),
        ]
        for heading, expected in cases:
            with self.subTest(heading=heading):
                self.assertEqual(cli.slugify_gfm_heading(heading), expected)

    def test_extract_link_fragment_table(self) -> None:
        cases = [
            ("https://example.com#sec", None),
            ("//example.com/a#sec", None),
            ("mailto:x@example.com#sec", None),
            ("file:///tmp/x.md#sec", None),
            ("foo.md#", None),
            ("foo.md", None),
            ("guide.md?plain=1#L10", None),
            ("#section", "section"),
            ("<target.md#%C3%BCmlaut-section>", "ümlaut-section"),
        ]
        for raw_target, expected in cases:
            with self.subTest(raw_target=raw_target):
                self.assertEqual(cli.extract_link_fragment(raw_target), expected)

    def test_empty_file_has_no_anchors(self) -> None:
        self.assertEqual(cli.extract_markdown_anchors(""), frozenset())

    def test_headings_with_backticks_punctuation_emoji_and_multibyte(self) -> None:
        text = (
            "# `foo_bar`: Step 1! (v2.0)\n"
            "## 📦 Installation\n"
            "### Ümlaut & 日本語 Guide ##\n"
            "#### [Link Text](other.md) and `code`\n"
        )
        self.assertEqual(
            cli.extract_markdown_anchors(text),
            frozenset(
                {
                    "foo_bar-step-1-v20",
                    "-installation",
                    "ümlaut--日本語-guide",
                    "link-text-and-code",
                }
            ),
        )

    def test_duplicate_headings_receive_numeric_suffixes(self) -> None:
        text = "## Setup\n## Setup\n## Setup\n### Other\n"
        self.assertEqual(
            cli.extract_markdown_anchors(text),
            frozenset({"setup", "setup-1", "setup-2", "other"}),
        )

    def test_ignores_headings_inside_long_and_nested_code_fences(self) -> None:
        text = (
            "# Real Heading\n"
            "````md\n"
            "```markdown\n"
            "# Nested Backtick Heading\n"
            "```\n"
            "# Outer Long Fence Heading\n"
            "````\n"
            "~~~~md\n"
            "~~~md\n"
            "# Nested Tilde Heading\n"
            "~~~\n"
            '<a name="ignored-in-fence"></a>\n'
            "~~~~\n"
            "## After Fences\n"
        )
        self.assertEqual(
            cli.extract_markdown_anchors(text),
            frozenset({"real-heading", "after-fences"}),
        )

    def test_extracts_explicit_html_anchors(self) -> None:
        text = (
            '<a name="legacy-anchor"></a>\n'
            '<div id="custom-id">Body</div>\n'
            "<span id='single-quoted'></span>\n"
            '<div data-id="ignored-data-id" client-name="ignored-client-name"></div>\n'
            '<a href="index.html?id=123&name=abc">Link</a>\n'
            'Inline `<a name="ignored-inline"></a>` text.\n'
        )
        self.assertEqual(
            cli.extract_markdown_anchors(text),
            frozenset({"legacy-anchor", "custom-id", "single-quoted"}),
        )


class AnchorValidationTest(unittest.TestCase):
    def test_find_line_violations_with_anchor_lookup(self) -> None:
        anchors = {
            "docs/a.md": frozenset({"intro"}),
            "docs/developer.md": frozenset({"setup"}),
        }
        line = (
            "See [ok-same](#intro), [ok-cross](developer.md#setup), "
            "[query](developer.md?plain=1#L10), "
            "[bad-same](#missing), and [bad-cross](developer.md#nope)."
        )
        found = cli.find_line_violations(
            "docs/a.md",
            4,
            line,
            _EXISTING | {"docs/a.md"},
            lambda doc: anchors.get(doc, frozenset()),
        )
        self.assertEqual(
            [(v.line, v.kind, v.target) for v in found],
            [
                (4, "missing_anchor", "#missing"),
                (4, "missing_anchor", "docs/developer.md#nope"),
            ],
        )

    def test_validates_same_file_cross_file_encoded_and_non_md_fragments(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "docs").mkdir()
            (root / "script.py").write_text("# python\n", encoding="utf-8")
            (root / "docs/target.md").write_text(
                '# Overview\n## Ümlaut Section\n<a name="html-anchor"></a>\n',
                encoding="utf-8",
            )
            (root / "docs/guide.md").write_text(
                "# Guide\n"
                "Valid [same-file](#guide), [cross](target.md#overview), "
                "[encoded](target.md#%C3%BCmlaut-section), "
                "[html](target.md#html-anchor), "
                "[non-md](../script.py#L10), "
                "and [ext](https://example.com#missing).\n"
                "Broken [same](#nope) and [cross-bad](target.md#missing-section).\n",
                encoding="utf-8",
            )
            with mock.patch.object(
                cli,
                "list_tracked_files",
                return_value=["script.py", "docs/target.md", "docs/guide.md"],
            ):
                with self.assertRaises(HandledError) as ctx:
                    cli.check_doc_links(argparse.Namespace(repo_root=tmp))
            assert ctx.exception.details is not None
            self.assertEqual(
                ctx.exception.details["violations"],
                [
                    {
                        "doc": "docs/guide.md",
                        "line": 3,
                        "kind": "missing_anchor",
                        "target": "#nope",
                    },
                    {
                        "doc": "docs/guide.md",
                        "line": 3,
                        "kind": "missing_anchor",
                        "target": "docs/target.md#missing-section",
                    },
                ],
            )


class CheckDocLinksCliTest(unittest.TestCase):
    def test_scan_passes_and_fails_cleanly(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "docs").mkdir()
            (root / "README.md").write_text("# Root\n", encoding="utf-8")
            (root / "docs/ok.md").write_text("See [Root](../README.md).\n", encoding="utf-8")
            (root / "docs/bad.md").write_text("See [Missing](nope.md).\n", encoding="utf-8")

            with mock.patch.object(
                cli, "list_tracked_files", return_value=["README.md", "docs/ok.md"]
            ):
                res = cli.check_doc_links(argparse.Namespace(repo_root=tmp))
            self.assertEqual(res, {"docs_scanned": 2, "violations": 0})

            with mock.patch.object(
                cli, "list_tracked_files", return_value=["README.md", "docs/bad.md"]
            ):
                with self.assertRaises(HandledError) as ctx:
                    cli.check_doc_links(argparse.Namespace(repo_root=tmp))
            assert ctx.exception.details is not None
            self.assertEqual(
                ctx.exception.details["violations"],
                [
                    {
                        "doc": "docs/bad.md",
                        "line": 1,
                        "kind": "missing_target",
                        "target": "docs/nope.md",
                    }
                ],
            )

            # Working-tree deletion not yet staged is skipped gracefully; repo escape fails.
            (root / "docs/esc.md").write_text("See [Out](../../out.md).\n", encoding="utf-8")
            with mock.patch.object(
                cli,
                "list_tracked_files",
                return_value=["README.md", "docs/deleted.md", "docs/esc.md"],
            ):
                with self.assertRaises(HandledError) as esc_ctx:
                    cli.check_doc_links(argparse.Namespace(repo_root=tmp))
            assert esc_ctx.exception.details is not None
            self.assertEqual(esc_ctx.exception.details["violations"][0]["kind"], "escapes_repo")

    def test_main_outputs_json_and_exits_one_on_violation(self) -> None:
        buf = io.StringIO()
        err = HandledError("bad link", "fix it", details={"violations": []})
        with (
            mock.patch.object(sys, "argv", ["check_doc_links.py", "--repo-root", "/tmp"]),
            mock.patch.object(cli, "check_doc_links", side_effect=err),
            redirect_stderr(buf),
            self.assertRaises(SystemExit) as exit_ctx,
        ):
            cli.main()
        self.assertEqual(exit_ctx.exception.code, 1)
        self.assertEqual(json.loads(buf.getvalue())["status"], "error")


if __name__ == "__main__":
    unittest.main()

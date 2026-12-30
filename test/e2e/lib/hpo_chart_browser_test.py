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

"""Hermetic unit tests for ``test.e2e.lib.hpo_chart_browser``."""

from __future__ import annotations

import contextlib
import math
import sys
import tempfile
import types
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

from test.e2e.lib import hpo_chart_browser as browser_mod

_SEEDED_ROWS = (
    ("10", 0.01, 4.0, 32.0, "sgd", 0.4),
    ("2", 0.005, 2.0, 32.0, "adam", 0.4),
    ("9007199254740993", 0.001, 0.0, 16.0, "adam", 0.0),
    ("4", 0.003, 4.0, 64.0, "sgd", None),
    ("5", 0.05, 8.0, 64.0, "adam", 0.8),
    ("6", 0.02, 6.0, 16.0, "sgd", 0.9),
)


def _six_trial_payload(xid: str = "5001") -> dict[str, Any]:
    trajs = [
        {
            "wid": w,
            "numericValues": {"lr": lr, "layers": ly, "batch_size": bs},
            "categoricalValues": {"optimizer": opt},
            **({} if obj is None else {"objectiveValue": obj}),
        }
        for w, lr, ly, bs, opt, obj in _SEEDED_ROWS
    ]
    pc = {
        "axes": [
            {
                "parameterId": "lr",
                "doubleRange": {"minValue": 1e-4, "maxValue": 1e-1},
                "scaleType": "LOG",
            },
            {
                "parameterId": "layers",
                "integerRange": {"minValue": "0", "maxValue": "8"},
                "scaleType": "LINEAR",
            },
            {
                "parameterId": "batch_size",
                "discreteValues": {"values": [16.0, 32.0, 64.0]},
                "scaleType": "LINEAR",
            },
            {"parameterId": "optimizer", "categoricalValues": {"values": ["adam", "sgd"]}},
        ],
        "objective": {"metricId": "loss", "goal": "MINIMIZE", "minValue": 0.0, "maxValue": 0.9},
        "trajectories": trajs,
    }
    chart = f"experiments/{xid}/charts/study-{xid}-parallel-coordinates"
    return {
        "name": chart,
        "xid": xid,
        "plotsData": [{"type": "PARALLEL_COORDINATES", "parallelCoordinatesData": pc}],
    }


class TestFormattingAndParsing(unittest.TestCase):
    """Tests ``:getData`` parsing and UI-parity formatting for numbers, WIDs, and missing cells."""

    def test_format_js_number_matches_ecmascript_rules(self):
        cases = (
            (0, "0"),
            (0.0, "0"),
            (-0.0, "0"),
            (4.0, "4"),
            (32.0, "32"),
            (0.001, "0.001"),
            (1e-5, "0.00001"),
            (1e-7, "1e-7"),
            (2.5e-7, "2.5e-7"),
            (1e21, "1e+21"),
            (-0.25, "-0.25"),
            (9007199254740993, "9007199254740993"),
        )
        for val, want in cases:
            with self.subTest(val=val):
                self.assertEqual(browser_mod.format_js_number(val), want)
        for bad in (True, float("nan"), float("inf"), float("-inf")):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                browser_mod.format_js_number(bad)

    def test_parse_chart_data_preserves_string_wids_zero_and_missing(self):
        parsed = browser_mod.parse_chart_data_response(_six_trial_payload("5001"), 5001)
        self.assertEqual((parsed.xid, parsed.total_axis_count), ("5001", 5))
        self.assertEqual(
            [a.parameter_id for a in parsed.axes], ["lr", "layers", "batch_size", "optimizer"]
        )
        self.assertTrue(parsed.axes[0].uses_log_scale)
        by_wid = {row.wid: row for row in parsed.rows}
        zero = by_wid["9007199254740993"]
        self.assertEqual((zero.objective_value, zero.formatted_objective), (0.0, "0"))
        self.assertEqual(
            zero.formatted_params,
            {"lr": "0.001", "layers": "0", "batch_size": "16", "optimizer": "adam"},
        )
        self.assertEqual(
            (by_wid["4"].objective_value, by_wid["4"].formatted_objective), (None, "—")
        )

    def test_parse_snake_case_absent_params_empty_categorical_and_errors(self):
        pc = {
            "axes": [
                {"parameter_id": "alpha", "scale_type": 1},
                {"parameter_id": "opt", "categorical_values": {"values": ["", "adam"]}},
            ],
            "objective": {"metric_id": "loss", "goal": 2},
            "trajectories": [
                {
                    "wid": "",
                    "numeric_values": {},
                    "categorical_values": {"opt": ""},
                    "objective_value": 0,
                },
                {"wid": 7, "numeric_values": {"alpha": 0.5}, "categorical_values": {}},
            ],
        }
        parsed = browser_mod.parse_chart_data_response(
            {"xid": 42, "plots_data": [{"type": 5, "content": {"parallel_coordinates_data": pc}}]},
            "42",
        )
        self.assertEqual((parsed.rows[0].wid, parsed.rows[0].formatted_objective), ("0", "0"))
        self.assertEqual(parsed.rows[0].formatted_params, {"alpha": "—", "opt": '""'})
        self.assertEqual((parsed.rows[1].wid, parsed.rows[1].formatted_objective), ("7", "—"))
        self.assertEqual(parsed.rows[1].formatted_params, {"alpha": "0.5", "opt": "—"})
        with self.assertRaises(ValueError):
            browser_mod.parse_chart_data_response(_six_trial_payload("5001"), study_xid="9999")
        with self.assertRaises(ValueError):
            browser_mod.parse_chart_data_response({"xid": "5001", "plotsData": []})
        self.assertEqual(
            browser_mod.normalize_wid_set([1, "9007199254740993"]),
            frozenset({"1", "9007199254740993"}),
        )
        self.assertEqual(browser_mod.normalize_wid_set({"a": 10, "b": "2"}), frozenset({"10", "2"}))
        with self.assertRaises(ValueError):
            browser_mod.normalize_wid_set([True])


class TestMinimizeSorting(unittest.TestCase):
    """Tests MINIMIZE asc/desc sorting, missing-objective-last, and ascending WID tie-breaking."""

    def test_sort_direction_wid_comparison_and_minimize_ordering(self):
        self.assertEqual(browser_mod.default_sort_direction("MINIMIZE"), "asc")
        self.assertEqual(browser_mod.default_sort_direction("MAXIMIZE"), "desc")
        self.assertEqual(browser_mod.default_sort_direction(None), "desc")
        self.assertEqual(browser_mod.compare_wid_asc("9007199254740992", "9007199254740993"), -1)
        self.assertEqual(browser_mod.compare_wid_asc("10", "2"), 1)
        self.assertEqual(browser_mod.compare_wid_asc("01", "1"), -1)
        self.assertEqual(browser_mod.compare_wid_asc("1", "01"), 1)
        self.assertEqual(browser_mod.compare_wid_asc("wu-a", "wu-b"), -1)
        self.assertEqual(browser_mod.compare_wid_asc("5", "5"), 0)

        data = browser_mod.parse_chart_data_response(_six_trial_payload())
        asc = [r.wid for r in browser_mod.sort_rows_by_objective(data.rows, "asc")]
        desc = [r.wid for r in browser_mod.sort_rows_by_objective(data.rows, "desc")]
        self.assertEqual(asc, ["9007199254740993", "2", "10", "5", "6", "4"])
        self.assertEqual(desc, ["6", "5", "2", "10", "9007199254740993", "4"])


class TestTwoAxisBrushing(unittest.TestCase):
    """Tests axis geometry, log-scale lr conversion, filtering, and pixel-insensitive selection."""

    def test_axis_scale_conversions_and_error_guards(self):
        log_ax = browser_mod.ParallelAxisSpec("lr", "LOG", min_value=1e-4, max_value=1e-1)
        self.assertAlmostEqual(browser_mod.axis_fraction_for_value(log_ax, 1e-1), 0.0, places=6)
        self.assertAlmostEqual(browser_mod.axis_fraction_for_value(log_ax, 1e-4), 1.0, places=6)
        self.assertAlmostEqual(
            browser_mod.axis_fraction_for_value(log_ax, 1e-2), 1.0 / 3.0, places=6
        )
        lo, hi = browser_mod.axis_range_for_fractions(log_ax, 1.0 / 3.0, 2.0 / 3.0)
        self.assertAlmostEqual(lo, 1e-3, places=6)
        self.assertAlmostEqual(hi, 1e-2, places=6)

        const_ax = browser_mod.ParallelAxisSpec("c", "LINEAR", min_value=4.0, max_value=4.0)
        self.assertAlmostEqual(browser_mod.axis_fraction_for_value(const_ax, 4.0), 0.5, places=6)
        self.assertEqual(browser_mod.pad_bounds(float("nan"), 1.0), (0.0, 1.0))
        self.assertEqual(browser_mod.pad_bounds(0.0, 0.0), (-1.0, 1.0))

        cat_ax = browser_mod.ParallelAxisSpec(
            "opt", "SCALE_TYPE_UNSPECIFIED", categorical_values=("a",)
        )
        for fn, args in (
            (browser_mod.axis_fraction_for_value, (cat_ax, 1.0)),
            (browser_mod.axis_range_for_fractions, (cat_ax, 0.2, 0.8)),
            (browser_mod.axis_fraction_for_value, (log_ax, 0.0)),
        ):
            with self.assertRaises(ValueError):
                fn(*args)
        self.assertEqual(browser_mod.format_objective_cell(float("nan")), "—")
        self.assertTrue(math.isfinite(browser_mod.axis_fraction_for_value(log_ax, 0.01)))

    def test_select_two_axis_brush_plan_and_filter_invariance(self):
        data = browser_mod.parse_chart_data_response(_six_trial_payload())
        self.assertEqual(browser_mod.filter_rows_by_brushes(data, ()), data.rows)
        cat_obj = (
            browser_mod.AxisBrushSelection(3, "optimizer", 0.0, 0.5, categories=("adam",)),
            browser_mod.AxisBrushSelection(4, "loss", 0.5, 1.0, min_value=0.0, max_value=0.5),
        )
        self.assertEqual(
            {r.wid for r in browser_mod.filter_rows_by_brushes(data, cat_obj)},
            {"9007199254740993", "2"},
        )

        plan = browser_mod.select_two_axis_brush_plan(data)
        first, second = plan.brushes
        self.assertEqual(first.parameter_id, "lr")
        self.assertNotEqual(first.axis_index, second.axis_index)
        self.assertTrue(0 < len(plan.expected_rows) < len(data.rows))
        self.assertGreater(plan.min_clearance, browser_mod.DEFAULT_PERTURBATION)
        self.assertLess(
            len(plan.expected_rows), len(browser_mod.filter_rows_by_brushes(data, (first,)))
        )
        self.assertLess(
            len(plan.expected_rows), len(browser_mod.filter_rows_by_brushes(data, (second,)))
        )

        want = {r.wid for r in plan.expected_rows}
        ax_a, ax_b = data.axes[first.axis_index], data.axes[second.axis_index]
        for da in (-0.02, 0.0, 0.02):
            for db in (-0.02, 0.0, 0.02):
                pair = (
                    browser_mod._perturbed_brush(ax_a, first, da),
                    browser_mod._perturbed_brush(ax_b, second, db),
                )
                self.assertEqual(
                    {r.wid for r in browser_mod.filter_rows_by_brushes(data, pair)}, want
                )

        single = _six_trial_payload()
        single["plotsData"][0]["parallelCoordinatesData"]["trajectories"] = [
            single["plotsData"][0]["parallelCoordinatesData"]["trajectories"][0]
        ]
        with self.assertRaises(ValueError):
            browser_mod.select_two_axis_brush_plan(browser_mod.parse_chart_data_response(single))

    def test_compute_axis_drag_points_matches_echarts_parallel_margins(self):
        box = {"x": 100.0, "y": 200.0, "width": 1000.0, "height": 360.0}
        x0, y0, y1 = browser_mod.compute_axis_drag_points(box, 0, 5, True, 0.25, 0.75)
        self.assertAlmostEqual(x0, 148.0)
        self.assertAlmostEqual(y0, 200.0 + 84.0 + 0.25 * 244.0)
        self.assertAlmostEqual(y1, 200.0 + 84.0 + 0.75 * 244.0)
        self.assertAlmostEqual(
            browser_mod.compute_axis_drag_points(box, 4, 5, True, 0.0, 1.0)[0], 1004.0
        )
        self.assertAlmostEqual(
            browser_mod.compute_axis_drag_points(box, 1, 2, False, 0.0, 1.0)[0], 1052.0
        )


class _FakeExpectation:
    def __init__(self, target: Any, calls: list[tuple[str, Any, tuple[Any, ...]]]) -> None:
        self._target, self._calls = target, calls

    def __getattr__(self, name: str) -> Any:
        return lambda *args, **kwargs: self._calls.append((name, self._target, (*args, kwargs)))


class _FakeLocator:
    def __init__(self, selector: str, page: _FakePage) -> None:
        self.selector, self._page = selector, page

    first = property(lambda self: _FakeLocator(f"{self.selector} >> first", self._page))

    def nth(self, idx: int) -> _FakeLocator:
        return _FakeLocator(f"{self.selector} >> nth={idx}", self._page)

    def locator(self, sub: str, **kw: Any) -> _FakeLocator:
        return _FakeLocator(f"{self.selector} >> {sub} {kw}", self._page)

    def click(self) -> None:
        self._page.clicks.append(self.selector)
        if browser_mod.OBJECTIVE_SORT_SELECTOR in self.selector:
            self._page.sort_asc = not self._page.sort_asc

    def hover(self) -> None:
        self._page.hovers.append(self.selector)

    def bounding_box(self) -> dict[str, float] | None:
        return self._page.canvas_box

    def evaluate_all(self, _expr: str) -> list[str]:
        return list(self._page.current_visible_wids())


class _FakeMouse:
    def __init__(self, page: _FakePage) -> None:
        self._page = page

    def move(self, _x: float, _y: float, **_kw: Any) -> None:
        pass

    def down(self) -> None:
        pass

    def up(self) -> None:
        self._page.brush_drag_count += 1


class _FakePage:
    def __init__(self, payload: dict[str, Any], study_xid: str) -> None:
        self.payload, self.study_xid = payload, study_xid
        self.url = f"http://localhost:8080/experiments/{study_xid}"
        self.canvas_box: dict[str, float] | None = {
            "x": 0.0,
            "y": 0.0,
            "width": 1200.0,
            "height": 360.0,
        }
        self.mouse = _FakeMouse(self)
        self.clicks: list[str] = []
        self.hovers: list[str] = []
        self.gotos: list[str] = []
        self.predicates: list[Any] = []
        self.route_called, self.sort_asc, self.brush_drag_count = False, True, 0
        self._data = browser_mod.parse_chart_data_response(payload, study_xid=study_xid)
        self._plan = browser_mod.select_two_axis_brush_plan(self._data)

    def current_visible_wids(self) -> list[str]:
        rows = self._plan.expected_rows if self.brush_drag_count >= 2 else self._data.rows
        direction: browser_mod.SortDirection = "asc" if self.sort_asc else "desc"
        return [r.wid for r in browser_mod.sort_rows_by_objective(rows, direction)]

    def route(self, *_args: Any, **_kw: Any) -> None:
        self.route_called = True
        raise AssertionError("page.route must never be called")

    def goto(self, url: str, **_kw: Any) -> None:
        self.url = url
        self.gotos.append(url)

    def locator(self, selector: str, **kw: Any) -> _FakeLocator:
        return _FakeLocator(f"{selector} {kw}".strip(), self)

    def get_by_role(self, role: str, **kw: Any) -> _FakeLocator:
        return _FakeLocator(f"role={role}[name={kw.get('name')}]", self)

    @contextlib.contextmanager
    def expect_response(self, predicate: Any, **_kw: Any):
        self.predicates.append(predicate)
        url = f"http://localhost:8080/v1/experiments/{self.study_xid}/charts/study-{self.study_xid}-parallel-coordinates:getData"
        resp = mock.MagicMock(url=url, status=200)
        resp.json.return_value = self.payload
        if not predicate(resp):
            raise AssertionError("Predicate rejected valid :getData response")
        yield mock.MagicMock(value=resp)

    def screenshot(self, *, path: str, **_kw: Any) -> None:
        Path(path).write_bytes(b"fake-png")


@contextlib.contextmanager
def _patched_playwright(fake_page: _FakePage, calls: list[tuple[str, Any, tuple[Any, ...]]]):
    fake_ctx = mock.MagicMock()
    fake_ctx.__enter__.return_value = fake_ctx
    fake_ctx.new_page.return_value = fake_page
    fake_browser = mock.MagicMock()
    fake_browser.new_context.return_value = fake_ctx
    fake_pw = mock.MagicMock()
    fake_pw.__enter__.return_value = fake_pw
    fake_pw.chromium.launch.return_value = fake_browser
    fake_sync = types.ModuleType("playwright.sync_api")
    fake_sync.sync_playwright = lambda: fake_pw  # type: ignore[attr-defined]
    fake_sync.expect = lambda target: _FakeExpectation(target, calls)  # type: ignore[attr-defined]
    fake_pkg = types.ModuleType("playwright")
    fake_pkg.sync_api = fake_sync  # type: ignore[attr-defined]
    with (
        mock.patch.dict(sys.modules, {"playwright": fake_pkg, "playwright.sync_api": fake_sync}),
        mock.patch.object(browser_mod.DexAuthenticator, "authenticate") as mock_auth,
    ):
        yield fake_browser, mock_auth


class TestBrowserVerificationFlow(unittest.TestCase):
    """Tests ``verify_hpo_chart_dashboard`` orchestration, selectors, and failure screenshots."""

    def test_verify_hpo_chart_dashboard_runs_all_nine_checks_with_zero_mocked_routes(self):
        fake_page = _FakePage(_six_trial_payload("5001"), "5001")
        calls: list[tuple[str, Any, tuple[Any, ...]]] = []
        seeded = {"a": 10, "b": 2, "c": 9007199254740993, "d": 4, "e": 5, "f": 6}
        with (
            tempfile.TemporaryDirectory() as tmp,
            _patched_playwright(fake_page, calls) as (browser, auth),
        ):
            result = browser_mod.verify_hpo_chart_dashboard(
                "5001", seeded, "777", "88", "http://localhost:8080", Path(tmp)
            )
        self.assertEqual(result.xid, "5001")
        self.assertFalse(fake_page.route_called)
        auth.assert_called_once()
        browser.close.assert_called_once()
        self.assertEqual(len(fake_page.predicates), 2)
        pred = fake_page.predicates[0]
        bad_url = (
            "http://localhost:8080/v1/experiments/999/charts/study-999-parallel-coordinates:getData"
        )
        ok_url = "http://localhost:8080/v1/experiments/5001/charts/study-5001-parallel-coordinates:getData"
        self.assertFalse(pred(mock.MagicMock(url=bad_url, status=200)))
        self.assertFalse(pred(mock.MagicMock(url=ok_url, status=500)))
        texts = [args[0] for kind, _, args in calls if kind == "to_have_text"]
        for want in ("Showing 6 of 6 trials", "1–5 of 6", "6–6 of 6", "0", "—"):
            self.assertIn(want, texts)
        self.assertEqual(fake_page.brush_drag_count, 2)
        self.assertIn("http://localhost:8080/experiments/777", fake_page.gotos)

    def test_verify_hpo_chart_dashboard_captures_failure_screenshot_on_error(self):
        ok_box = {"x": 0.0, "y": 0.0, "width": 1200.0, "height": 360.0}
        empty_box = {"x": 0.0, "y": 0.0, "width": 0.0, "height": 0.0}
        for name, wids, box in (
            ("wid_mismatch", ["1", "2"], ok_box),
            ("empty_canvas", ["10", "2", "9007199254740993", "4", "5", "6"], empty_box),
        ):
            with self.subTest(case=name), tempfile.TemporaryDirectory() as tmp:
                fake_page = _FakePage(_six_trial_payload("5001"), "5001")
                fake_page.canvas_box = box
                with (
                    _patched_playwright(fake_page, []) as (browser, _),
                    self.assertRaises(AssertionError),
                ):
                    browser_mod.verify_hpo_chart_dashboard(
                        "5001", wids, "777", "88", screenshots_dir=Path(tmp)
                    )
                self.assertTrue((Path(tmp) / "failure_hpo_chart_study_5001.png").exists())
                browser.close.assert_called_once()

    def test_guard_assertions_on_pagination_order_and_canvas_box(self):
        payload = _six_trial_payload()
        fake_page = _FakePage(payload, "5001")
        sess = browser_mod._HpoDashboardSession(
            fake_page,
            lambda t: _FakeExpectation(t, []),
            "5001",
            frozenset(),
            "777",
            "88",
            "http://localhost:8080",
        )
        with self.assertRaises(AssertionError):
            sess._verify_pagination(5)
        wrong = browser_mod.sort_rows_by_objective(
            browser_mod.parse_chart_data_response(payload).rows, "desc"
        )
        with self.assertRaises(AssertionError):
            sess._assert_visible_wids(wrong, "sort check")
        fake_page.canvas_box = None
        with self.assertRaises(AssertionError):
            sess._drag_brush(
                browser_mod.AxisBrushSelection(0, "lr", 0.2, 0.6, 0.001, 0.01), 5, True
            )


if __name__ == "__main__":
    unittest.main()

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

"""Playwright browser verifier and data derivation for the HPO parallel-coordinates chart."""

from __future__ import annotations

import dataclasses
import functools
import logging
import math
import re
from collections.abc import Callable, Mapping, Sequence
from decimal import Decimal
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from test.e2e.lib.config import (
    DEFAULT_ADMIN_PASSWORD,
    DEFAULT_ADMIN_USER,
    DEFAULT_BASE_URL,
    DEFAULT_DEX_URL,
)
from test.e2e.lib.dex_authenticator import DexAuthenticator
from test.e2e.lib.ui_diagnostics import get_screenshots_dir, save_screenshot

if TYPE_CHECKING:
    from playwright.sync_api import Locator, Page

logger = logging.getLogger(__name__)
SortDirection = Literal["asc", "desc"]

ABSENT_DISPLAY = "—"
DEFAULT_TIMEOUT_MS, NAVIGATION_TIMEOUT_MS, RESPONSE_TIMEOUT_MS = 15_000, 30_000, 30_000
VIEWPORT = {"width": 1440, "height": 1200}

DASHBOARD_SELECTOR = "xmc-parallel-coordinates-dashboard"
CANVAS_SELECTOR = '[data-testid="parallel-coordinates-canvas"]'
ROW_SELECTOR = '[data-testid="trajectory-row"]'
TRIAL_COUNT_SELECTOR = '[data-testid="trial-count-badge"]'
BRUSH_CHIP_SELECTOR = '[data-testid="active-brush-chip"]'
CLEAR_ALL_BRUSHES_SELECTOR = '[data-testid="clear-all-brushes-btn"]'
OBJECTIVE_SORT_SELECTOR = '[data-testid="objective-sort-btn"]'
PAGE_RANGE_SELECTOR = '[data-testid="page-range-label"]'
NEXT_PAGE_SELECTOR = '[data-testid="next-page-btn"]'
REFRESH_CHART_SELECTOR = '[data-testid="refresh-chart-btn"]'
VIEW_IN_WORK_UNITS_SELECTOR = '[data-testid="view-in-work-units-link"]'
WORK_UNITS_TABLE_SELECTOR = "xmc-work-units-table"

# Mirrors buildChartConfig in parallel_coordinates_options_builder.ts.
PARALLEL_MARGIN_LEFT, PARALLEL_MARGIN_TOP, PARALLEL_MARGIN_BOTTOM = 48.0, 84.0, 32.0
PARALLEL_MARGIN_RIGHT_OBJ, PARALLEL_MARGIN_RIGHT_NO_OBJ = 96.0, 48.0
BRUSH_DRAG_STEPS = 10
DEFAULT_PERTURBATION = 0.02

_SCALE_TYPES = ("SCALE_TYPE_UNSPECIFIED", "LINEAR", "LOG", "REVERSE_LOG")
_GOAL_TYPES = ("GOAL_TYPE_UNSPECIFIED", "MAXIMIZE", "MINIMIZE")
_INT_WID_RE = re.compile(r"^-?\d+$")
_MAT_COL_RE = re.compile(r"[^a-zA-Z0-9_-]")
_HOVERED_RE = re.compile(r"\btrajectory-row-hovered\b")
_PINNED_RE = re.compile(r"\btrajectory-row-pinned\b")


@dataclasses.dataclass(frozen=True)
class ParallelAxisSpec:
    """Normalized parallel-coordinates parameter axis metadata."""

    parameter_id: str
    scale_type: str
    min_value: float | None = None
    max_value: float | None = None
    categorical_values: tuple[str, ...] | None = None

    @property
    def is_categorical(self) -> bool:
        """Reports whether this axis encodes categorical string values."""
        return self.categorical_values is not None

    @property
    def uses_log_scale(self) -> bool:
        """Reports whether this axis renders on a base-10 logarithmic scale."""
        lo, hi = self.min_value, self.max_value
        return (
            not self.is_categorical
            and self.scale_type == "LOG"
            and lo is not None
            and hi is not None
            and 0 < lo < hi
        )


@dataclasses.dataclass(frozen=True)
class ExpectedTableRow:
    """Expected trajectories table row derived from a live ``:getData`` payload."""

    wid: str
    numeric_values: Mapping[str, float]
    categorical_values: Mapping[str, str]
    formatted_params: Mapping[str, str]
    objective_value: float | None
    formatted_objective: str


@dataclasses.dataclass(frozen=True)
class ParallelCoordinatesChartData:
    """Parsed live ``:getData`` payload for a study parallel-coordinates chart."""

    xid: str
    axes: tuple[ParallelAxisSpec, ...]
    objective_metric: str | None
    objective_goal: str | None
    rows: tuple[ExpectedTableRow, ...]

    @property
    def has_objective(self) -> bool:
        """Reports whether an objective axis is present."""
        return self.objective_metric is not None

    @property
    def total_axis_count(self) -> int:
        """Returns the number of ECharts parallel axes including the objective axis."""
        return len(self.axes) + (1 if self.has_objective else 0)


@dataclasses.dataclass(frozen=True)
class AxisBrushSelection:
    """Brush selection along a single ECharts parallel axis."""

    axis_index: int
    parameter_id: str
    start_fraction: float
    end_fraction: float
    min_value: float | None = None
    max_value: float | None = None
    categories: tuple[str, ...] | None = None


@dataclasses.dataclass(frozen=True)
class TwoAxisBrushPlan:
    """Pixel-stable two-axis brush selection and its expected matching rows."""

    brushes: tuple[AxisBrushSelection, AxisBrushSelection]
    expected_rows: tuple[ExpectedTableRow, ...]
    min_clearance: float


def _pick(mapping: Mapping[str, Any], camel: str, snake: str) -> Any:
    return mapping[camel] if camel in mapping else mapping.get(snake)


def _decode_enum(raw: Any, by_tag: tuple[str, ...]) -> str:
    if isinstance(raw, int) and not isinstance(raw, bool):
        return by_tag[raw] if 0 <= raw < len(by_tag) else by_tag[0]
    return raw if isinstance(raw, str) and raw in by_tag else by_tag[0]


def _to_int64_str(value: Any) -> str:
    if value is None or value == "":
        return "0"
    if isinstance(value, bool):
        raise ValueError(f"Expected int64 string or int, got bool: {value!r}")
    return str(value)


def _finite_float(val: Any) -> float | None:
    if val is None or isinstance(val, bool):
        return None
    num = float(val)
    return num if math.isfinite(num) else None


def format_js_number(value: int | float) -> str:
    """Formats a finite number identically to JavaScript ``String(value)``."""
    if isinstance(value, bool) or not math.isfinite(float(value)):
        raise ValueError(f"Expected finite number, got {value!r}")
    if value == 0:
        return "0"
    if isinstance(value, int):
        return str(value)
    if 1e-6 <= abs(value) < 1e21:
        if value.is_integer():
            return str(int(value))
        text = format(Decimal(str(value)).normalize(), "f")
        return text.rstrip("0").rstrip(".") if "." in text else text
    mantissa, _, exp_str = str(Decimal(str(value)).normalize()).partition("E")
    mantissa = mantissa.rstrip("0").rstrip(".") if "." in mantissa else mantissa
    exp_val = int(exp_str)
    return f"{mantissa}e{'+' if exp_val >= 0 else ''}{exp_val}"


def format_objective_cell(value: float | None) -> str:
    """Formats an objective cell: ``0`` -> ``"0"``, missing/non-finite -> ``"—"``."""
    return ABSENT_DISPLAY if value is None or not math.isfinite(value) else format_js_number(value)


def format_param_cell(
    axis: ParallelAxisSpec, num_vals: Mapping[str, float], cat_vals: Mapping[str, str]
) -> str:
    """Formats a single parameter cell matching ``formatParameterValue`` in the UI."""
    pid = axis.parameter_id
    if axis.is_categorical:
        if pid not in cat_vals:
            return ABSENT_DISPLAY
        return '""' if cat_vals[pid] == "" else cat_vals[pid]
    return ABSENT_DISPLAY if pid not in num_vals else format_js_number(num_vals[pid])


def mat_column_class(column_name: str) -> str:
    """Returns the Angular Material CSS class name for ``matColumnDef``."""
    return f"mat-column-{_MAT_COL_RE.sub('-', column_name)}"


def _parse_axis(raw: Mapping[str, Any]) -> ParallelAxisSpec:
    pid = str(_pick(raw, "parameterId", "parameter_id") or "")
    scale = _decode_enum(_pick(raw, "scaleType", "scale_type"), _SCALE_TYPES)
    cat = _pick(raw, "categoricalValues", "categorical_values")
    if isinstance(cat, Mapping):
        vals = tuple(str(v) for v in (cat.get("values") or ()))
        return ParallelAxisSpec(pid, scale, categorical_values=vals)
    for camel, snake in (("doubleRange", "double_range"), ("integerRange", "integer_range")):
        rng = _pick(raw, camel, snake)
        if isinstance(rng, Mapping):
            lo = float(_pick(rng, "minValue", "min_value") or 0.0)
            hi = float(_pick(rng, "maxValue", "max_value") or 0.0)
            return ParallelAxisSpec(pid, scale, min_value=lo, max_value=hi)
    disc = _pick(raw, "discreteValues", "discrete_values")
    if isinstance(disc, Mapping) and (nums := [float(v) for v in (disc.get("values") or ())]):
        return ParallelAxisSpec(pid, scale, min_value=min(nums), max_value=max(nums))
    return ParallelAxisSpec(pid, scale, min_value=0.0, max_value=1.0)


def _parse_row(raw: Mapping[str, Any], axes: Sequence[ParallelAxisSpec]) -> ExpectedTableRow:
    raw_num = _pick(raw, "numericValues", "numeric_values") or {}
    num = {str(k): n for k, v in raw_num.items() if (n := _finite_float(v)) is not None}
    raw_cat = _pick(raw, "categoricalValues", "categorical_values") or {}
    cat = {str(k): str(v) for k, v in raw_cat.items() if v is not None}
    obj = _finite_float(_pick(raw, "objectiveValue", "objective_value"))
    fmt = {ax.parameter_id: format_param_cell(ax, num, cat) for ax in axes}
    return ExpectedTableRow(
        _to_int64_str(raw.get("wid")), num, cat, fmt, obj, format_objective_cell(obj)
    )


def parse_chart_data_response(
    payload: Mapping[str, Any], study_xid: int | str | None = None
) -> ParallelCoordinatesChartData:
    """Parses a live ``:getData`` JSON response into expected chart metadata and table rows."""
    got_xid = _to_int64_str(payload.get("xid"))
    if study_xid is not None and got_xid != str(study_xid):
        raise ValueError(f"Expected ChartData xid={str(study_xid)!r}, got {got_xid!r}")
    pc: Mapping[str, Any] | None = None
    for plot in _pick(payload, "plotsData", "plots_data") or ():
        if not isinstance(plot, Mapping):
            continue
        cand = _pick(plot, "parallelCoordinatesData", "parallel_coordinates_data")
        if cand is None and isinstance(plot.get("content"), Mapping):
            cand = _pick(plot["content"], "parallelCoordinatesData", "parallel_coordinates_data")
        if isinstance(cand, Mapping) and (plot.get("type") in ("PARALLEL_COORDINATES", 5) or cand):
            pc = cand
            break
    if pc is None:
        raise ValueError(f"Missing PARALLEL_COORDINATES plot in :getData response: {payload!r}")
    axes = tuple(_parse_axis(a) for a in (pc.get("axes") or ()) if isinstance(a, Mapping))
    rows = tuple(
        _parse_row(t, axes) for t in (pc.get("trajectories") or ()) if isinstance(t, Mapping)
    )
    raw_obj = pc.get("objective")
    metric = (
        str(_pick(raw_obj, "metricId", "metric_id") or "") if isinstance(raw_obj, Mapping) else None
    )
    goal = _decode_enum(raw_obj.get("goal"), _GOAL_TYPES) if isinstance(raw_obj, Mapping) else None
    return ParallelCoordinatesChartData(got_xid, axes, metric, goal, rows)


def default_sort_direction(goal: str | None) -> SortDirection:
    """Returns the default objective sort direction (``"asc"`` for ``MINIMIZE``, else ``"desc"``)."""
    return "asc" if goal == "MINIMIZE" else "desc"


def compare_wid_asc(a: str, b: str) -> int:
    """Compares two WID strings numerically when both are integers, else lexicographically."""
    if a == b:
        return 0
    if _INT_WID_RE.fullmatch(a) and _INT_WID_RE.fullmatch(b):
        a_int, b_int = int(a), int(b)
        if a_int != b_int:
            return -1 if a_int < b_int else 1
    return -1 if a < b else 1


def sort_rows_by_objective(
    rows: Sequence[ExpectedTableRow], direction: SortDirection
) -> tuple[ExpectedTableRow, ...]:
    """Sorts rows by objective value with missing objectives last and ties broken by asc WID."""
    sign = 1 if direction == "asc" else -1

    def _cmp(a: ExpectedTableRow, b: ExpectedTableRow) -> int:
        a_val, b_val = _finite_float(a.objective_value), _finite_float(b.objective_value)
        if (a_val is None) != (b_val is None):
            return -1 if a_val is not None else 1
        if a_val is not None and b_val is not None and (diff := (a_val - b_val) * sign) != 0:
            return -1 if diff < 0 else 1
        return compare_wid_asc(a.wid, b.wid)

    return tuple(sorted(rows, key=functools.cmp_to_key(_cmp)))


def pad_bounds(min_val: float, max_val: float) -> tuple[float, float]:
    """Pads degenerate equal bounds identically to ``padBounds`` in the UI options builder."""
    if not (math.isfinite(min_val) and math.isfinite(max_val)):
        return 0.0, 1.0
    lo, hi = min(min_val, max_val), max(min_val, max_val)
    if lo != hi:
        return lo, hi
    pad = abs(lo) * 0.1 or 1.0
    return lo - pad, hi + pad


def axis_fraction_for_value(axis: ParallelAxisSpec, value: float) -> float:
    """Returns the top-down ECharts axis fraction ``f`` (0=top/max, 1=bottom/min) for ``value``."""
    if axis.is_categorical or axis.min_value is None or axis.max_value is None:
        raise ValueError(f"Axis {axis.parameter_id!r} is not numeric")
    if axis.uses_log_scale:
        if value <= 0:
            raise ValueError(f"Log axis {axis.parameter_id!r} requires positive value, got {value}")
        log_min, log_max = math.log10(axis.min_value), math.log10(axis.max_value)
        return 1.0 - (math.log10(value) - log_min) / (log_max - log_min)
    lo, hi = pad_bounds(axis.min_value, axis.max_value)
    return 1.0 - (value - lo) / (hi - lo)


def axis_range_for_fractions(
    axis: ParallelAxisSpec, start_fraction: float, end_fraction: float
) -> tuple[float, float]:
    """Converts top-down ECharts drag fractions ``[f0, f1]`` into axis data range ``(lo, hi)``."""
    if axis.is_categorical or axis.min_value is None or axis.max_value is None:
        raise ValueError(f"Axis {axis.parameter_id!r} is not numeric")
    u_lo, u_hi = 1.0 - max(start_fraction, end_fraction), 1.0 - min(start_fraction, end_fraction)
    if axis.uses_log_scale:
        log_min, log_max = math.log10(axis.min_value), math.log10(axis.max_value)
        span = log_max - log_min
        return 10.0 ** (log_min + u_lo * span), 10.0 ** (log_min + u_hi * span)
    lo, hi = pad_bounds(axis.min_value, axis.max_value)
    return lo + u_lo * (hi - lo), lo + u_hi * (hi - lo)


def _matches_brush(
    row: ExpectedTableRow, brush: AxisBrushSelection, data: ParallelCoordinatesChartData
) -> bool:
    lo, hi = brush.min_value, brush.max_value
    if brush.axis_index == len(data.axes):
        obj = row.objective_value
        return obj is not None and lo is not None and hi is not None and lo <= obj <= hi
    axis = data.axes[brush.axis_index]
    if brush.categories is not None:
        return row.categorical_values.get(axis.parameter_id) in brush.categories
    if axis.parameter_id not in row.numeric_values or lo is None or hi is None:
        return False
    return lo <= row.numeric_values[axis.parameter_id] <= hi


def filter_rows_by_brushes(
    chart_data: ParallelCoordinatesChartData, brushes: Sequence[AxisBrushSelection]
) -> tuple[ExpectedTableRow, ...]:
    """Filters ``chart_data.rows`` against all active axis brush selections."""
    if not brushes:
        return chart_data.rows
    return tuple(
        r for r in chart_data.rows if all(_matches_brush(r, b, chart_data) for b in brushes)
    )


def _candidate_axis_selections(
    axis_index: int, axis: ParallelAxisSpec, rows: Sequence[ExpectedTableRow], eps: float
) -> list[tuple[AxisBrushSelection, float]]:
    pid = axis.parameter_id
    vals = [r.numeric_values[pid] for r in rows if pid in r.numeric_values]
    pos = sorted({axis_fraction_for_value(axis, v) for v in vals})
    if len(pos) < 2:
        return []
    cuts = [pos[0] / 2.0] if pos[0] > 0.0 else []
    cuts.extend((pos[i] + pos[i + 1]) / 2.0 for i in range(len(pos) - 1))
    if pos[-1] < 1.0:
        cuts.append((pos[-1] + 1.0) / 2.0)
    out: list[tuple[AxisBrushSelection, float]] = []
    for i, f0 in enumerate(cuts):
        for f1 in cuts[i + 1 :]:
            clr = min(min(abs(p - f0), abs(p - f1)) for p in pos)
            if clr <= eps or not any(f0 < p < f1 for p in pos):
                continue
            lo, hi = axis_range_for_fractions(axis, f0, f1)
            out.append((AxisBrushSelection(axis_index, pid, f0, f1, lo, hi), clr))
    return out


def _perturbed_brush(
    axis: ParallelAxisSpec, brush: AxisBrushSelection, d: float
) -> AxisBrushSelection:
    f0 = min(1.0, max(0.0, brush.start_fraction + d))
    f1 = min(1.0, max(0.0, brush.end_fraction - d))
    lo, hi = axis_range_for_fractions(axis, f0, f1)
    return AxisBrushSelection(brush.axis_index, brush.parameter_id, f0, f1, lo, hi)


def _perturbation_stable(
    data: ParallelCoordinatesChartData,
    sel_a: AxisBrushSelection,
    sel_b: AxisBrushSelection,
    want: set[str],
    eps: float,
) -> bool:
    ax_a, ax_b = data.axes[sel_a.axis_index], data.axes[sel_b.axis_index]
    for da in (-eps, eps):
        for db in (-eps, eps):
            pair = (_perturbed_brush(ax_a, sel_a, da), _perturbed_brush(ax_b, sel_b, db))
            if {r.wid for r in filter_rows_by_brushes(data, pair)} != want:
                return False
    return True


def _score_axis_pair(
    data: ParallelCoordinatesChartData,
    i_a: int,
    i_b: int,
    cands: Mapping[int, Sequence[tuple[AxisBrushSelection, float]]],
    preferred_first: str,
    eps: float,
) -> tuple[tuple[Any, ...], TwoAxisBrushPlan] | None:
    total = len(data.rows)
    pref_hit = data.axes[i_a].parameter_id == preferred_first
    log_hit = data.axes[i_a].uses_log_scale
    best: tuple[tuple[Any, ...], TwoAxisBrushPlan] | None = None
    for sel_a, clr_a in cands[i_a]:
        only_a = len(filter_rows_by_brushes(data, (sel_a,)))
        for sel_b, clr_b in cands[i_b]:
            matched = filter_rows_by_brushes(data, (sel_a, sel_b))
            if not (0 < len(matched) < total):
                continue
            if not _perturbation_stable(data, sel_a, sel_b, {r.wid for r in matched}, eps):
                continue
            only_b, clr = len(filter_rows_by_brushes(data, (sel_b,))), min(clr_a, clr_b)
            narrower = len(matched) < only_a and len(matched) < only_b
            both_cut = only_a < total and only_b < total
            score = (pref_hit, log_hit, narrower, both_cut, round(clr, 6), len(matched), -i_a, -i_b)
            if best is None or score > best[0]:
                best = (score, TwoAxisBrushPlan((sel_a, sel_b), matched, clr))
    return best


def select_two_axis_brush_plan(
    chart_data: ParallelCoordinatesChartData,
    *,
    preferred_first_axis: str = "lr",
    perturbation: float = DEFAULT_PERTURBATION,
) -> TwoAxisBrushPlan:
    """Selects two pixel-insensitive axis brushes producing a non-empty strict trial subset."""
    cands = {
        idx: _candidate_axis_selections(idx, ax, chart_data.rows, perturbation)
        for idx, ax in enumerate(chart_data.axes)
        if not ax.is_categorical
    }
    indices = [idx for idx, items in cands.items() if items]
    best: tuple[tuple[Any, ...], TwoAxisBrushPlan] | None = None
    for pos_i, idx_a in enumerate(indices):
        for idx_b in indices[pos_i + 1 :]:
            ax_a, ax_b = chart_data.axes[idx_a], chart_data.axes[idx_b]
            swap = ax_b.parameter_id == preferred_first_axis or (
                ax_b.uses_log_scale and ax_a.parameter_id != preferred_first_axis
            )
            i_a, i_b = (idx_b, idx_a) if swap else (idx_a, idx_b)
            cand = _score_axis_pair(chart_data, i_a, i_b, cands, preferred_first_axis, perturbation)
            if cand is not None and (best is None or cand[0] > best[0]):
                best = cand
    if best is None:
        raise ValueError("Unable to find pixel-stable two-axis brush plan yielding strict subset")
    return best[1]


def compute_axis_drag_points(
    canvas_box: Mapping[str, float],
    axis_index: int,
    total_axis_count: int,
    has_objective: bool,
    start_fraction: float,
    end_fraction: float,
) -> tuple[float, float, float]:
    """Computes ``(x, y_start, y_end)`` screen coordinates for dragging an ECharts parallel axis."""
    margin_r = PARALLEL_MARGIN_RIGHT_OBJ if has_objective else PARALLEL_MARGIN_RIGHT_NO_OBJ
    x_ratio = axis_index / (total_axis_count - 1) if total_axis_count > 1 else 0.0
    usable_w = canvas_box["width"] - PARALLEL_MARGIN_LEFT - margin_r
    usable_h = canvas_box["height"] - PARALLEL_MARGIN_TOP - PARALLEL_MARGIN_BOTTOM
    x = canvas_box["x"] + PARALLEL_MARGIN_LEFT + x_ratio * usable_w
    y0 = canvas_box["y"] + PARALLEL_MARGIN_TOP + start_fraction * usable_h
    y1 = canvas_box["y"] + PARALLEL_MARGIN_TOP + end_fraction * usable_h
    return x, y0, y1


def normalize_wid_set(wids: Sequence[int | str] | Mapping[str, int | str]) -> frozenset[str]:
    """Normalizes a sequence or trial-to-WID mapping into a set of string WIDs."""
    items = wids.values() if isinstance(wids, Mapping) else wids
    return frozenset(_to_int64_str(w) for w in items)


class _HpoDashboardSession:
    """Executes the 9 live browser verification checks against an authenticated Playwright page."""

    def __init__(
        self,
        page: Page | Any,
        expect_fn: Callable[..., Any],
        study_xid: str,
        seeded_wids: frozenset[str],
        standard_xid: str,
        standard_wid: str,
        base_url: str,
    ) -> None:
        self.page, self.expect = page, expect_fn
        self.study_xid, self.seeded_wids = study_xid, seeded_wids
        self.standard_xid, self.standard_wid = standard_xid, standard_wid
        self.base_url = base_url.rstrip("/")
        self.study_url = f"{self.base_url}/experiments/{study_xid}"
        esc = re.escape(study_xid)
        self.chart_re = re.compile(
            rf"/experiments/{esc}/charts/study-{esc}-parallel-coordinates:getData(?:\?.*)?$"
        )
        self.dashboard: Locator | Any = page.locator(DASHBOARD_SELECTOR)

    def _vis(self, loc: Locator | Any) -> None:
        self.expect(loc).to_be_visible(timeout=DEFAULT_TIMEOUT_MS)

    def _text(self, loc: Locator | Any, val: str) -> None:
        self.expect(loc).to_have_text(val, timeout=DEFAULT_TIMEOUT_MS)

    def _attr(self, loc: Locator | Any, name: str, val: str) -> None:
        self.expect(loc).to_have_attribute(name, val, timeout=DEFAULT_TIMEOUT_MS)

    def _count(self, loc: Locator | Any, count: int) -> None:
        self.expect(loc).to_have_count(count, timeout=DEFAULT_TIMEOUT_MS)

    def _cls(self, loc: Locator | Any, pat: re.Pattern[str]) -> None:
        self.expect(loc).to_have_class(pat, timeout=DEFAULT_TIMEOUT_MS)

    def _is_chart_ok(self, resp: Any) -> bool:
        return bool(self.chart_re.search(resp.url)) and resp.status == 200

    def _assert_visible_wids(self, rows: Sequence[ExpectedTableRow], context: str) -> None:
        want = [r.wid for r in rows]
        expr = "els => els.map(el => el.getAttribute('data-wid') ?? '')"
        got = list(self.dashboard.locator(ROW_SELECTOR).evaluate_all(expr))
        if got != want:
            raise AssertionError(f"{context}: expected visible WIDs {want!r}, got {got!r}")

    def _verify_parity(self) -> ParallelCoordinatesChartData:
        logger.info("[1/9] Verifying live :getData parity, ECharts canvas, and table rows...")
        with self.page.expect_response(self._is_chart_ok, timeout=RESPONSE_TIMEOUT_MS) as info:
            self.page.goto(
                self.study_url, wait_until="domcontentloaded", timeout=NAVIGATION_TIMEOUT_MS
            )
        data = parse_chart_data_response(info.value.json(), study_xid=self.study_xid)
        got_wids = frozenset(r.wid for r in data.rows)
        if got_wids != self.seeded_wids:
            raise AssertionError(
                f"Live :getData WIDs {sorted(got_wids)} != {sorted(self.seeded_wids)}"
            )

        canvas = self.dashboard.locator(CANVAS_SELECTOR)
        self._vis(canvas.locator("canvas").first)
        box = canvas.bounding_box()
        if not box or box["width"] <= 0 or box["height"] <= 0:
            raise AssertionError(f"Parallel-coordinates canvas has empty bounding box: {box!r}")

        total = len(data.rows)
        self._text(
            self.dashboard.locator(TRIAL_COUNT_SELECTOR), f"Showing {total} of {total} trials"
        )
        visible = sort_rows_by_objective(data.rows, default_sort_direction(data.objective_goal))[
            :10
        ]
        self._count(self.dashboard.locator(ROW_SELECTOR), len(visible))
        for idx, exp in enumerate(visible):
            row = self.dashboard.locator(ROW_SELECTOR).nth(idx)
            self._attr(row, "data-wid", exp.wid)
            self._text(row.locator(".work-unit-link"), exp.wid)
            for ax in data.axes:
                cls = mat_column_class(f"param_{ax.parameter_id}")
                self._text(row.locator(f"td.{cls}"), exp.formatted_params[ax.parameter_id])
            if data.has_objective:
                self._text(row.locator("td.mat-column-objective"), exp.formatted_objective)
        return data

    def _verify_sorting(self, data: ParallelCoordinatesChartData) -> None:
        logger.info("[3/9] Verifying MINIMIZE asc/desc sort, missing-last, and WID ties...")
        hdr = self.dashboard.locator("th.mat-column-objective")
        btn = self.dashboard.locator(OBJECTIVE_SORT_SELECTOR)
        asc = sort_rows_by_objective(data.rows, "asc")[:10]
        desc = sort_rows_by_objective(data.rows, "desc")[:10]
        self._attr(hdr, "aria-sort", "ascending")
        self._assert_visible_wids(asc, "default MINIMIZE ascending sort")
        btn.click()
        self._attr(hdr, "aria-sort", "descending")
        self._assert_visible_wids(desc, "toggled descending sort")
        btn.click()
        self._attr(hdr, "aria-sort", "ascending")
        self._assert_visible_wids(asc, "restored ascending sort")

    def _drag_brush(self, brush: AxisBrushSelection, total_axes: int, has_obj: bool) -> None:
        box = self.dashboard.locator(CANVAS_SELECTOR).bounding_box()
        if not box:
            raise AssertionError(
                "Cannot drag brush: parallel-coordinates canvas has no bounding box"
            )
        x, y0, y1 = compute_axis_drag_points(
            box, brush.axis_index, total_axes, has_obj, brush.start_fraction, brush.end_fraction
        )
        self.page.mouse.move(x, y0)
        self.page.mouse.down()
        self.page.mouse.move(x, y1, steps=BRUSH_DRAG_STEPS)
        self.page.mouse.up()

    def _verify_brushing(self, data: ParallelCoordinatesChartData) -> tuple[ExpectedTableRow, ...]:
        logger.info("[2/9] Verifying two-axis brushing (including log-scale lr)...")
        plan, chips = select_two_axis_brush_plan(data), self.dashboard.locator(BRUSH_CHIP_SELECTOR)
        for step, brush in enumerate(plan.brushes, start=1):
            self._drag_brush(brush, data.total_axis_count, data.has_objective)
            self._count(chips, step)
        expected = sort_rows_by_objective(plan.expected_rows, "asc")
        badge = f"Showing {len(expected)} of {len(data.rows)} trials"
        self._text(self.dashboard.locator(TRIAL_COUNT_SELECTOR), badge)
        self._count(self.dashboard.locator(ROW_SELECTOR), len(expected))
        self._assert_visible_wids(expected, "two-axis brushed rows")
        return expected

    def _verify_hover_pin_clear(self, target_wid: str, total: int) -> None:
        logger.info("[4/9] Verifying row hover, pin, and clear-all-brushes persistence...")
        row = self.dashboard.locator(f'{ROW_SELECTOR}[data-wid="{target_wid}"]')
        row.hover()
        self._cls(row, _HOVERED_RE)
        row.click()
        self._cls(row, _PINNED_RE)
        self._attr(row, "aria-selected", "true")
        self.dashboard.locator(CLEAR_ALL_BRUSHES_SELECTOR).click()
        self._count(self.dashboard.locator(BRUSH_CHIP_SELECTOR), 0)
        self._text(
            self.dashboard.locator(TRIAL_COUNT_SELECTOR), f"Showing {total} of {total} trials"
        )
        self._count(self.dashboard.locator(ROW_SELECTOR), min(total, 10))
        self._cls(row, _PINNED_RE)
        self._attr(row, "aria-selected", "true")

    def _select_page_size(self, size: int) -> None:
        self.dashboard.locator("xmc-page-size-selector mat-select").click()
        self.page.get_by_role("option", name=str(size), exact=True).click()

    def _verify_pagination(self, total: int) -> None:
        logger.info("[5/9] Verifying trajectories pagination with page size 5...")
        if total <= 5:
            raise AssertionError(f"Pagination check requires > 5 trials, got {total}")
        rng = self.dashboard.locator(PAGE_RANGE_SELECTOR)
        self._select_page_size(5)
        self._text(rng, f"1–5 of {total}")
        self._count(self.dashboard.locator(ROW_SELECTOR), 5)
        self.dashboard.locator(NEXT_PAGE_SELECTOR).click()
        second_end = min(10, total)
        self._text(rng, f"6–{second_end} of {total}")
        self._count(self.dashboard.locator(ROW_SELECTOR), second_end - 5)
        self._select_page_size(10)
        self._count(self.dashboard.locator(ROW_SELECTOR), min(total, 10))

    def _verify_refresh(self, pinned_wid: str) -> None:
        logger.info(
            "[6/9] Verifying refresh refetches :getData and preserves pin %s...", pinned_wid
        )
        with self.page.expect_response(self._is_chart_ok, timeout=RESPONSE_TIMEOUT_MS):
            self.dashboard.locator(REFRESH_CHART_SELECTOR).click()
        row = self.dashboard.locator(f'{ROW_SELECTOR}[data-wid="{pinned_wid}"]')
        self._cls(row, _PINNED_RE)
        self._attr(row, "aria-selected", "true")

    def _verify_work_unit_link(self, target_wid: str) -> None:
        logger.info("[7/9] Verifying WID link navigation to work unit %s...", target_wid)
        self.dashboard.locator(f'{ROW_SELECTOR}[data-wid="{target_wid}"] .work-unit-link').click()
        wu_re = re.compile(
            rf"/experiments/{re.escape(self.study_xid)}/workUnits/{re.escape(target_wid)}(?:\?.*)?$"
        )
        self.expect(self.page).to_have_url(wu_re, timeout=NAVIGATION_TIMEOUT_MS)
        self._text(self.page.locator("xmc-work-unit-header h1"), f"Work Unit {target_wid}")
        self._vis(self.page.locator("xmc-work-unit-details"))

    def _verify_artifacts_tab(self) -> None:
        logger.info("[8/9] Verifying Artifacts tab 'View in Work Units' navigation...")
        self.page.goto(self.study_url, wait_until="domcontentloaded", timeout=NAVIGATION_TIMEOUT_MS)
        tab = self.page.get_by_role("tab", name="Artifacts")
        self._vis(tab)
        tab.click()
        link = self.page.locator(f"xmc-artifacts-list {VIEW_IN_WORK_UNITS_SELECTOR}").first
        self._vis(link)
        self.expect(link).to_contain_text("View in Work Units", timeout=DEFAULT_TIMEOUT_MS)
        link.click()
        self._attr(self.page.get_by_role("tab", name="Work Units"), "aria-selected", "true")
        self._vis(self.dashboard.locator(f"{CANVAS_SELECTOR} canvas").first)

    def _verify_standard_regression(self) -> None:
        logger.info("[9/9] Verifying STANDARD experiment %s regression...", self.standard_xid)
        url = f"{self.base_url}/experiments/{self.standard_xid}"
        self.page.goto(url, wait_until="domcontentloaded", timeout=NAVIGATION_TIMEOUT_MS)
        wu_table = self.page.locator(WORK_UNITS_TABLE_SELECTOR)
        self._vis(wu_table)
        wid_re = re.compile(rf"^\s*{re.escape(self.standard_wid)}\s*$")
        self._vis(wu_table.locator("a.work-unit-id", has_text=wid_re))
        self._count(self.page.locator(DASHBOARD_SELECTOR), 0)

    def run(self) -> ParallelCoordinatesChartData:
        """Executes all 9 verification checks in sequence."""
        data = self._verify_parity()
        self._verify_sorting(data)
        filtered = self._verify_brushing(data)
        pinned_wid = filtered[0].wid
        self._verify_hover_pin_clear(pinned_wid, len(data.rows))
        self._verify_pagination(len(data.rows))
        self._verify_refresh(pinned_wid)
        self._verify_work_unit_link(pinned_wid)
        self._verify_artifacts_tab()
        self._verify_standard_regression()
        return data


def verify_hpo_chart_dashboard(
    study_xid: int | str,
    seeded_trial_wids: Sequence[int | str] | Mapping[str, int | str],
    standard_xid: int | str,
    standard_wid: int | str,
    base_url: str = DEFAULT_BASE_URL,
    screenshots_dir: Path | None = None,
    *,
    dex_url: str = DEFAULT_DEX_URL,
    user_email: str = DEFAULT_ADMIN_USER,
    user_password: str = DEFAULT_ADMIN_PASSWORD,
) -> ParallelCoordinatesChartData:
    """Verifies the live HPO Study parallel-coordinates dashboard end-to-end via Playwright."""
    from playwright.sync_api import expect, sync_playwright

    shots = screenshots_dir if screenshots_dir is not None else get_screenshots_dir()
    auth = DexAuthenticator(base_url=base_url, dex_url=dex_url)
    xid_str, wids = _to_int64_str(study_xid), normalize_wid_set(seeded_trial_wids)
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True)
        try:
            with browser.new_context(viewport=VIEWPORT) as ctx:
                page = ctx.new_page()
                try:
                    auth.authenticate(page, user_email, user_password, shots)
                    return _HpoDashboardSession(
                        page,
                        expect,
                        xid_str,
                        wids,
                        _to_int64_str(standard_xid),
                        _to_int64_str(standard_wid),
                        base_url,
                    ).run()
                except Exception:
                    save_screenshot(page, shots, f"failure_hpo_chart_study_{xid_str}")
                    logger.exception(
                        "HPO chart verification failed for study %s at %s",
                        xid_str,
                        getattr(page, "url", ""),
                    )
                    raise
        finally:
            browser.close()

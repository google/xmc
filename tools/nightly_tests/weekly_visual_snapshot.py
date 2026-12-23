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

"""Weekly Visual UI Audit screenshot capturer and static gallery builder."""

from __future__ import annotations

import contextlib
import dataclasses
import datetime
import json
import os
import re
from collections.abc import Mapping, Sequence
from typing import Any

from absl import flags

from tools.nightly_tests.verification import (
    endpoint_resolution,
    ess_session,
    ui_css_selectors as sel,
    ui_entities_validator,
    verifier_cli,
)

FLAGS = flags.FLAGS

flags.DEFINE_string("output_dir", "/tmp/visual-gallery", "Output directory for gallery")
flags.DEFINE_string("commit_sha", None, "Git commit SHA for manifest metadata")


@dataclasses.dataclass(frozen=True)
class GoldenRoute:
    """Specification for a canonical XMC UI page route to capture and inspect."""

    id: str
    title: str
    route: str
    tab: str | None = None


GOLDEN_ROUTES: tuple[GoldenRoute, ...] = (
    GoldenRoute(
        id="01_experiments_list",
        title="Experiments List Table",
        route="/experiments",
    ),
    GoldenRoute(
        id="03_experiment_workunits",
        title="Experiment Work Units Tab",
        route="/experiments/{xid}",
        tab="Work Units",
    ),
    GoldenRoute(
        id="03b_experiment_artifacts",
        title="Experiment Artifacts Tab",
        route="/experiments/{xid}",
        tab="Artifacts",
    ),
    GoldenRoute(
        id="03c_experiment_status_history",
        title="Experiment Status History Tab",
        route="/experiments/{xid}",
        tab="Status History",
    ),
    GoldenRoute(
        id="05_workunit_details",
        title="WorkUnit Details & Status",
        route="/experiments/{xid}/workUnits/{wid}",
    ),
    GoldenRoute(
        id="05b_workunit_artifacts",
        title="WorkUnit Artifacts Tab",
        route="/experiments/{xid}/workUnits/{wid}",
        tab="Artifacts",
    ),
    GoldenRoute(
        id="05c_workunit_status_history",
        title="WorkUnit Status History Tab",
        route="/experiments/{xid}/workUnits/{wid}",
        tab="Status History",
    ),
    GoldenRoute(
        id="06_resource_dashboard",
        title="Resource Observability Dashboard (ROD)",
        route="/resources",
    ),
    GoldenRoute(
        id="07_dashboards_list",
        title="Dashboards List",
        route="/dashboards",
    ),
    GoldenRoute(
        id="08_dashboard_detail",
        title="Dashboard Detail & Plots",
        route="/dashboards/{dashboard_id}",
    ),
    GoldenRoute(
        id="09_admin_panel",
        title="Admin Panel",
        route="/admin",
    ),
)

# ui-contract: experiments_table.ng.html marks expandable status sub-rows with .detail-row.
_EXPERIMENTS_ROW_SEL = "tbody tr:not(.detail-row)"
# ui-contract: work_units_status_bar.ng.html renders .no-work-units when an experiment has 0 work units.
_NO_WORK_UNITS_BADGE_SEL = ".no-work-units"
_WORKUNIT_LINK_SEL = 'xmc-work-units-table a[href*="/workUnits/"]'


def load_gallery_template() -> str:
    """Loads and returns the static HTML gallery template."""
    path = os.path.join(os.path.dirname(__file__), "gallery_template", "index.html")
    with open(path, encoding="utf-8") as f:
        return f.read()


def discover_xid_from_page(page: Any) -> str:
    """Discovers the first experiment XID with work units from the /experiments page DOM."""
    try:
        rows = page.locator(_EXPERIMENTS_ROW_SEL)
        row_count = rows.count()
        for i in range(row_count):
            row = rows.nth(i)
            if row.locator(_NO_WORK_UNITS_BADGE_SEL).count() > 0:
                continue
            links = row.locator('a[href*="/experiments/"]')
            for j in range(links.count()):
                href = str(links.nth(j).get_attribute("href") or "")
                if match := re.search(r"/experiments/(\d+)", href):
                    return match.group(1)
            if match := re.search(r"\b(\d+)\b", str(row.inner_text() or "")):
                return match.group(1)
        if row_count > 0:
            return ""
        links = page.locator('a[href*="/experiments/"]')
        for i in range(links.count()):
            href = str(links.nth(i).get_attribute("href") or "")
            if match := re.search(r"/experiments/(\d+)", href):
                return match.group(1)
    except Exception:
        return ""
    return ""


def discover_wid_from_page(page: Any) -> str:
    """Discovers the first work unit ID from the rendered Work Units table DOM."""
    try:
        links = page.locator(_WORKUNIT_LINK_SEL)
        if links.count() == 0:
            links = page.locator('a[href*="/workUnits/"]')
        for i in range(links.count()):
            href = str(links.nth(i).get_attribute("href") or "")
            if match := re.search(r"/workUnits/([^/?#]+)", href):
                return match.group(1)
    except Exception:
        return ""
    return ""


def discover_dashboard_id_from_page(page: Any) -> str:
    """Discovers the first dashboard ID from the rendered /dashboards list DOM."""
    with contextlib.suppress(Exception):
        page.wait_for_selector(
            f"{sel.DASHBOARD_LINK_SEL}, {sel.DASHBOARD_EMPTY_STATE_SEL}",
            state="attached",
            timeout=5000,
        )
    try:
        links = page.locator(sel.DASHBOARD_LINK_SEL)
        if links.count() == 0:
            links = page.locator('a[href*="/dashboards/"]')
        for i in range(links.count()):
            href = str(links.nth(i).get_attribute("href") or "")
            if match := re.search(r"/dashboards/([^/?#]+)", href):
                return match.group(1)
    except Exception:
        return ""
    return ""


def capture_single_route(
    session: ui_entities_validator.XMCUIBrowserSession,
    route_spec: GoldenRoute,
    xid: str | int,
    output_dir: str,
    timeout_ms: int = 60000,
    wid: str | int = "",
    dashboard_id: str = "",
) -> dict[str, Any]:
    """Navigates to a single canonical route and saves a full-page screenshot."""
    resolved_route = route_spec.route.format(xid=xid, wid=wid, dashboard_id=dashboard_id)
    clean_base_url = str(session.ui_base_url or "").strip().rstrip("/")
    clean_route = resolved_route if resolved_route.startswith("/") else f"/{resolved_route}"
    session.ui_base_url = clean_base_url
    session.page.goto(
        f"{clean_base_url}{clean_route}", wait_until="networkidle", timeout=timeout_ms
    )
    session.settle_and_wait_fonts()
    if route_spec.tab:
        session.switch_tab(route_spec.tab, timeout_ms=timeout_ms)
    filename = f"{route_spec.id}.png"
    screenshot_path = os.path.join(output_dir, "screenshots", filename)
    os.makedirs(os.path.dirname(screenshot_path), exist_ok=True)
    session.page.screenshot(path=screenshot_path, full_page=True)
    return {
        "id": route_spec.id,
        "title": route_spec.title,
        "route": clean_route,
        "filename": filename,
    }


def capture_all_routes(
    session: ui_entities_validator.XMCUIBrowserSession,
    output_dir: str = "/tmp/visual-gallery",
    xid: str | int = "",
    routes: Sequence[GoldenRoute] = GOLDEN_ROUTES,
) -> list[dict[str, Any]]:
    """Captures all configured canonical routes and returns their manifest records."""
    os.makedirs(os.path.join(output_dir, "screenshots"), exist_ok=True)
    resolved_xid = verifier_cli.parse_xid(str(xid) if xid is not None else "", required=False)
    resolved_wid = ""
    resolved_dashboard_id = ""
    captures: list[dict[str, Any]] = []
    for route in routes:
        if (
            ("{xid}" in route.route and not resolved_xid)
            or ("{wid}" in route.route and not resolved_wid)
            or ("{dashboard_id}" in route.route and not resolved_dashboard_id)
        ):
            continue
        captures.append(
            capture_single_route(
                session,
                route,
                resolved_xid,
                output_dir,
                wid=resolved_wid,
                dashboard_id=resolved_dashboard_id,
            )
        )
        session.assert_no_runtime_errors(f"weekly_visual_snapshot_{route.id}")
        if route.route == "/experiments" and not resolved_xid:
            resolved_xid = discover_xid_from_page(session.page)
        elif "{xid}" in route.route and "{wid}" not in route.route and not resolved_wid:
            resolved_wid = discover_wid_from_page(session.page)
        elif route.route == "/dashboards" and not resolved_dashboard_id:
            resolved_dashboard_id = discover_dashboard_id_from_page(session.page)
    if not captures:
        session.assert_no_runtime_errors("weekly_visual_snapshot")
    return captures


def build_manifest(
    ui_base_url: str,
    xid: str | int,
    commit_sha: str,
    captures: Sequence[Mapping[str, Any]],
    generated_at: str | None = None,
) -> dict[str, Any]:
    """Constructs the structured manifest dictionary for the static visual gallery."""
    ts = generated_at or datetime.datetime.now(datetime.UTC).isoformat()
    clean_ui_url = str(ui_base_url or "").strip().rstrip("/")
    return {
        "generated_at": ts,
        "commit_sha": commit_sha or "unknown",
        "ui_base_url": clean_ui_url,
        "xid": str(xid),
        "captures": [dict(c) for c in captures],
    }


def write_gallery_artifacts(output_dir: str, manifest: Mapping[str, Any]) -> tuple[str, str]:
    """Writes manifest.json and self-contained index.html to output_dir."""
    os.makedirs(output_dir, exist_ok=True)
    manifest_path = os.path.join(output_dir, "manifest.json")
    index_path = os.path.join(output_dir, "index.html")
    manifest_json = json.dumps(dict(manifest), indent=2)
    with open(manifest_path, "w", encoding="utf-8") as f_man:
        f_man.write(manifest_json + "\n")
    safe_embedded_json = manifest_json.replace("</", "\\u003c/")
    html_content = load_gallery_template().replace("__MANIFEST_JSON__", safe_embedded_json)
    with open(index_path, "w", encoding="utf-8") as f_html:
        f_html.write(html_content)
    return manifest_path, index_path


def run_visual_snapshot(
    ui_base_url: str,
    xid: str | int = "",
    output_dir: str = "/tmp/visual-gallery",
    commit_sha: str | None = None,
    auth_token: str | None = None,
    headless: bool = True,
) -> dict[str, Any]:
    """Executes the end-to-end weekly visual UI screenshot capture and gallery build."""
    os.environ.setdefault("XMC_USER_EMAIL", "test@example.com")
    clean_ui_url = str(ui_base_url or "").strip().rstrip("/")
    resolved_sha = commit_sha or os.environ.get("GITHUB_SHA", "local")
    clean_xid = verifier_cli.parse_xid(str(xid) if xid is not None else "", required=False)
    with ui_entities_validator.XMCUIBrowserSession(
        ui_base_url=clean_ui_url,
        auth_token=auth_token,
        headless=headless,
        screenshots_dir=os.path.join(output_dir, "screenshots"),
    ) as session:
        captures = capture_all_routes(session, output_dir=output_dir, xid=clean_xid)
    resolved_xid = clean_xid or next(
        (
            m.group(1)
            for cap in captures
            if (m := re.search(r"/experiments/(\d+)", str(cap.get("route", ""))))
        ),
        "",
    )
    manifest = build_manifest(clean_ui_url, resolved_xid, resolved_sha, captures)
    write_gallery_artifacts(output_dir, manifest)
    return manifest


def main(argv: Sequence[str]) -> None:
    """CLI entrypoint for weekly_visual_snapshot."""
    verifier_cli.validate_argv(argv)
    raw_ui_url = (
        verifier_cli.get_flag(FLAGS, "ui_base_url") or endpoint_resolution.resolve_ui_base_url()
    )
    clean_ui_url = str(raw_ui_url or "").strip().rstrip("/")
    with ess_session.handle_verification_errors():
        run_visual_snapshot(
            ui_base_url=clean_ui_url,
            xid=verifier_cli.parse_xid(verifier_cli.get_flag(FLAGS, "xid"), required=False),
            output_dir=verifier_cli.get_flag(FLAGS, "output_dir", "/tmp/visual-gallery"),
            commit_sha=verifier_cli.get_flag(FLAGS, "commit_sha"),
            auth_token=verifier_cli.get_flag(FLAGS, "auth_token"),
            headless=verifier_cli.get_flag(FLAGS, "headless", True),
        )


if __name__ == "__main__":
    verifier_cli.run_main(main)

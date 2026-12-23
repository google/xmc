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

"""UI Traversal Verifier for Demonstration Workloads in XMC Nightly."""

from __future__ import annotations

from collections.abc import Sequence
from typing import TypeAlias

from tools.nightly_tests.verification import (
    ess_session,
    ui_css_selectors as sel,
    ui_entities_validator,
    verification_report,
    verifier_cli,
)

FLAGS = verifier_cli.FLAGS
Session: TypeAlias = ui_entities_validator.XMCUIBrowserSession
UIError: TypeAlias = ui_entities_validator.UIVerificationError

EXPECTED_WORK_UNITS: int = 3
EXPECTED_WORK_UNIT_NAMES: tuple[str, ...] = ("1", "2", "3")


def _verify_experiment_secondary_tabs(
    session: Session, xid: str | int, timeout_ms: int = 15000
) -> None:
    """Verifies the experiment's Artifacts and Status History tabs render."""
    session.switch_tab("Artifacts", timeout_ms=timeout_ms)
    session.page.wait_for_selector(sel.ARTIFACTS_LIST_SEL, timeout=timeout_ms)
    session.take_screenshot(f"ui_step3b_artifacts_xid_{xid}.png")

    session.switch_tab("Status History", timeout_ms=timeout_ms)
    session.page.wait_for_selector(sel.STATUS_MESSAGES_LIST_SEL, timeout=timeout_ms)
    session.take_screenshot(f"ui_step3c_status_history_xid_{xid}.png")


def _verify_work_unit_detail_tabs(
    session: Session, xid: str | int, timeout_ms: int = 15000
) -> None:
    """Navigates into the first WorkUnit and verifies its Jobs, Artifacts, and Status History tabs."""
    norm_xid = ui_entities_validator.parse_numeric_xid(xid)
    session.switch_tab("Work Units", timeout_ms=timeout_ms)
    wu_link = session.page.locator(sel.WORK_UNIT_LINK_SEL).first
    wu_link.wait_for(state="visible", timeout=timeout_ms)
    wu_link.click()
    session.page.wait_for_selector(sel.WORK_UNIT_PAGE_ROOT_SEL, timeout=30000)
    session.settle_and_wait_fonts()
    if f"/experiments/{norm_xid}/workUnits/" not in session.page.url:
        raise UIError(f"Expected WorkUnit detail URL for XID {norm_xid}, got '{session.page.url}'.")

    session.switch_tab("Jobs", timeout_ms=timeout_ms)
    session.page.wait_for_selector(sel.WORK_UNIT_JOBS_TABLE_SEL, timeout=timeout_ms)
    session.switch_tab("Artifacts", timeout_ms=timeout_ms)
    session.page.wait_for_selector(sel.ARTIFACTS_LIST_SEL, timeout=timeout_ms)
    session.switch_tab("Status History", timeout_ms=timeout_ms)
    session.page.wait_for_selector(sel.STATUS_MESSAGES_LIST_SEL, timeout=timeout_ms)
    session.take_screenshot(f"ui_step4_work_unit_detail_xid_{xid}.png")


def verify_simple_job_ui_with_session(
    session: Session,
    xid: str | int,
    expected_work_units: int = EXPECTED_WORK_UNITS,
) -> None:
    """Executes UI traversal assertions for the simple demo workload using an active session."""
    expected_names = tuple(str(i) for i in range(1, expected_work_units + 1))
    session.navigate_to_experiment(xid)
    header = session.assert_experiment_header(expected_title_pattern="Demo Workload")
    session.take_screenshot(f"ui_step2_header_xid_{xid}.png")
    session.assert_work_units_tab(
        min_units=expected_work_units,
        expected_names=expected_names,
    )
    session.take_screenshot(f"ui_step3_work_units_xid_{xid}.png")
    _verify_experiment_secondary_tabs(session, xid)
    _verify_work_unit_detail_tabs(session, xid)
    session.assert_no_runtime_errors("simple_job")
    verification_report.print_success_summary(
        "SIMPLE DEMO WORKLOAD UI TRAVERSAL PASSED SUCCESSFULLY!",
        [
            ("Experiment XID", str(xid)),
            ("UI Base URL", session.ui_base_url),
            ("Header Title", header),
            ("Verified WorkUnits", f"{expected_work_units}"),
            ("Diagnostic Screenshots", session.screenshots_dir),
        ],
    )


def verify_simple_job_ui(
    xid: str | int,
    ui_base_url: str,
    auth_token: str | None = None,
    headless: bool = True,
    screenshots_dir: str | None = None,
    expected_work_units: int = EXPECTED_WORK_UNITS,
) -> None:
    """Executes UI traversal assertions for the simple demo workload experiment.

    Args:
        xid: Experiment XID to verify.
        ui_base_url: Base URL of the XMC Web UI.
        auth_token: Optional Bearer or IAP OIDC token.
        headless: Whether to run Chromium in headless mode.
        screenshots_dir: Directory where diagnostic screenshots are saved.
        expected_work_units: Number of expected WorkUnits in the UI tab.
    """
    with ui_entities_validator.XMCUIBrowserSession(
        ui_base_url=ui_base_url,
        auth_token=auth_token,
        headless=headless,
        screenshots_dir=screenshots_dir,
    ) as session:
        verify_simple_job_ui_with_session(session, xid, expected_work_units=expected_work_units)


def main(argv: Sequence[str]) -> None:
    """CLI entrypoint."""
    verifier_cli.validate_argv(argv)
    with ess_session.handle_verification_errors():
        expected_work_units = verifier_cli.resolve_expected_work_units(EXPECTED_WORK_UNITS)
        with Session.from_flags(FLAGS) as session:
            verify_simple_job_ui_with_session(
                session,
                xid=verifier_cli.parse_xid(verifier_cli.get_flag(FLAGS, "xid")),
                expected_work_units=expected_work_units,
            )


if __name__ == "__main__":
    verifier_cli.run_main(main)

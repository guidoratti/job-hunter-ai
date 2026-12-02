"""External ATS & Gupy application automator powered by the Adaptive Application State Machine."""

from __future__ import annotations

from typing import Any

from app.appliers.dom_utils import wait_for_dom_quiescence
from app.appliers.state_machine import ApplicationStateMachine
from app.browser_manager import browser_manager


async def apply_external_job(
    job: dict[str, Any],
    target_url: str | None = None,
    auto_submit: bool = False,
    existing_page: Any = None,
) -> str:
    """
    Automate application on Gupy or any external ATS (InHire, Typeform, Quickin, Greenhouse, Lever, Workday, etc.)
    using the Adaptive State Machine (Observe -> Decide -> Act -> Verify) with Watchdog & Self-Healing.
    Returns final status: 'applied' | 'skipped' | 'needs_action' | 'abort'.
    """
    job_id = job["id"]
    url = target_url or job.get("external_apply_url") or job.get("url")

    if existing_page is not None and not existing_page.is_closed():
        page = existing_page
        browser_manager.set_active_page(page)
        try:
            await page.bring_to_front()
        except Exception:
            pass
        await browser_manager.log(f"Continuing external application on live tab: {page.url}", job_id=job_id)
        await wait_for_dom_quiescence(page, quiet_ms=450, max_ms=3000)
    else:
        page = await browser_manager.get_active_page()
        await browser_manager.log(f"Opening external application page: {url}", job_id=job_id)
        await page.goto(url, wait_until="domcontentloaded", timeout=45000)
        await wait_for_dom_quiescence(page, quiet_ms=450, max_ms=3000)

    machine = ApplicationStateMachine(
        auto_submit=auto_submit,
        container_selector=None,
        max_attempts_per_state=3,
        max_transitions=25,
        allow_auto_sso=True,
    )
    return await machine.run(page, job)

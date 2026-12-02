"""LinkedIn Easy Apply + External Redirect application automator."""

from __future__ import annotations

import asyncio
from typing import Any

from app import database as db
from app.appliers.action_resolver import click_resolved_action, resolve_next_action
from app.appliers.dom_utils import dismiss_overlays, wait_for_dom_quiescence
from app.appliers.external_applier import apply_external_job
from app.appliers.form_filler import detect_login_or_roadblock
from app.appliers.state_machine import ApplicationStateMachine
from app.browser_manager import browser_manager

EASY_APPLY_MODAL_CSS = (
    "div.jobs-easy-apply-modal, "
    "div[data-test-modal-id='easy-apply-modal'], "
    "div.artdeco-modal[role='dialog'], "
    "div[role='dialog']"
)
EASY_APPLY_MODAL_VISIBLE = (
    "div.jobs-easy-apply-modal:visible, "
    "div[data-test-modal-id='easy-apply-modal']:visible, "
    "div.artdeco-modal[role='dialog']:visible, "
    "div[role='dialog']:visible"
)


async def _wait_for_external_redirect(ext_page, timeout_s: float = 6.0) -> str:
    """Wait briefly for linkedin.com/redir/... interstitial redirects to settle on the target ATS."""
    try:
        await ext_page.wait_for_load_state("domcontentloaded", timeout=20000)
    except Exception:
        pass
    deadline = asyncio.get_running_loop().time() + timeout_s
    while asyncio.get_running_loop().time() < deadline:
        if ext_page.is_closed():
            break
        cur = (ext_page.url or "").lower()
        if cur and not cur.startswith("about:") and "linkedin.com/redir" not in cur:
            break
        await asyncio.sleep(0.35)
    return ext_page.url if not ext_page.is_closed() else ""


async def _try_click_linkedin_external_interstitial(page, job_id: int | None = None) -> bool:
    """Click LinkedIn's 'Continue to external site' / 'Continuar' safety modal if shown after clicking Apply."""
    modal = page.locator("div.artdeco-modal[role='dialog']:visible, div[role='dialog']:visible").first
    if await modal.count() == 0:
        return False
    for txt in (
        "Continuar para o site externo",
        "Continuar",
        "Continue to external site",
        "Continue",
    ):
        btn = modal.locator(f"button:has-text('{txt}'):visible, a:has-text('{txt}'):visible").first
        if await btn.count() > 0:
            try:
                await btn.click(timeout=3000)
                await browser_manager.log(f"➡️ Confirmed LinkedIn external redirect dialog ('{txt}').", job_id=job_id)
                return True
            except Exception:
                continue
    return False


async def _has_easy_apply_form_modal(page) -> bool:
    """Return True if a visible LinkedIn dialog containing Easy Apply form controls is open."""
    try:
        modal = page.locator(EASY_APPLY_MODAL_VISIBLE).first
        if await modal.count() == 0:
            return False
        txt = (await modal.inner_text(timeout=1500)).lower()
        if any(k in txt for k in ("continue to external", "continuar para o site externo")):
            return False
        inputs = await modal.locator("input, select, textarea, button[aria-label*='Next' i], button[aria-label*='Avançar' i], button[aria-label*='Submit' i], button[aria-label*='Enviar' i]").count()
        return inputs > 0
    except Exception:
        return False


async def apply_linkedin_job(job: dict[str, Any], auto_submit: bool = False) -> str:
    """
    Apply to a LinkedIn job.
    - If Easy Apply: automates the multi-step modal via ApplicationStateMachine.
    - If External Apply: follows the external link / tab and hands off to `apply_external_job`.
    """
    job_id = job["id"]
    title_label = f"{job['title']} @ {job['company']}"
    page = await browser_manager.get_active_page()
    browser_manager.set_active_page(page)

    await browser_manager.log(f"Opening LinkedIn job: {title_label}", job_id=job_id)
    await page.goto(job["url"], wait_until="domcontentloaded", timeout=45000)
    await wait_for_dom_quiescence(page, quiet_ms=450, max_ms=3000)

    # Login check
    roadblock = await detect_login_or_roadblock(page)
    if roadblock:
        decision = await browser_manager.request_human_action(
            reason="LinkedIn requires login. Sign in via the browser window (or click Auto-fill Saved Login), then click Resume.",
            url=page.url,
            job_id=job_id,
            job_title=title_label,
        )
        if decision == "skip":
            await db.update_job(job_id, status="skipped", status_note="Skipped at LinkedIn login.")
            return "skipped"
        if decision == "abort":
            return "abort"
        await page.goto(job["url"], wait_until="domcontentloaded", timeout=45000)
        await wait_for_dom_quiescence(page, quiet_ms=450, max_ms=3000)

    await dismiss_overlays(page)

    # Wait briefly for LinkedIn's top card & apply button to render
    try:
        await page.wait_for_selector(
            "button[data-live-test-job-apply-button], [data-view-name='job-apply-button'], "
            "button.jobs-apply-button, #jobs-apply-button-id, a.jobs-apply-button, "
            "a[data-tracking-control-name*='apply'], main button[aria-label*='Apply' i], "
            "main button[aria-label*='Candidat' i], main a[aria-label*='Apply' i], "
            "main a[aria-label*='Candidat' i], button.apply-button",
            timeout=8000,
        )
    except Exception:
        pass

    # Check if already applied or closed
    try:
        page_body_low = (await page.locator("main, body").first.inner_text(timeout=3000)).lower()[:3500]
    except Exception:
        page_body_low = ""
    if any(k in page_body_low for k in ("no longer accepting applications", "não aceita mais candidaturas", "non accetta più candidature")):
        await db.update_job(job_id, status="skipped", status_note="Job is no longer accepting applications.")
        await browser_manager.log(f"Job closed: {title_label}.", level="warning", job_id=job_id)
        return "skipped"

    apply_selectors = [
        "button[data-live-test-job-apply-button]:visible",
        "[data-view-name='job-apply-button']:visible",
        "button.jobs-apply-button:visible",
        "button#jobs-apply-button-id:visible",
        "a.jobs-apply-button:visible",
        "a[data-tracking-control-name*='apply']:visible",
        "main button[aria-label*='Easy Apply' i]:visible",
        "main button[aria-label*='Candidatura simplificada' i]:visible",
        "main button[aria-label*='Candidatura semplice' i]:visible",
        "main button[aria-label*='Candidatar' i]:visible",
        "main a[aria-label*='Candidatar' i]:visible",
        "main button[aria-label*='Inscrever' i]:visible",
        "main a[aria-label*='Inscrever' i]:visible",
        "main button[aria-label*='Apply' i]:visible",
        "main a[aria-label*='Apply' i]:visible",
        "button.apply-button:visible",
        "a.apply-button:visible",
        "main button:has-text('Easy Apply'):visible",
        "main button:has-text('Candidatura simplificada'):visible",
        "main button:has-text('Candidatura semplice'):visible",
        "main button:has-text('Candidatar-se'):visible",
        "main a:has-text('Candidatar-se'):visible",
        "main button:has-text('Inscrever-se'):visible",
        "main a:has-text('Inscrever-se'):visible",
        "main button:has-text('Apply'):visible",
        "main a:has-text('Apply'):visible",
        "main [role='button']:has-text('Candidatar-se'):visible",
        "main [role='button']:has-text('Apply'):visible",
    ]

    apply_btn = None
    for sel in apply_selectors:
        loc = page.locator(sel).first
        try:
            if await loc.count() == 0:
                continue
            if not await loc.is_visible():
                continue
            if await loc.is_disabled(timeout=1500):
                continue
            txt_chk = ((await loc.inner_text(timeout=1500)) + " " + (await loc.get_attribute("aria-label") or "")).lower()
            if any(skip_k in txt_chk for skip_k in ("applied", "candidatura enviada", "saved", "salva")):
                continue
            apply_btn = loc
            break
        except Exception:
            continue

    # Fallback: use the unified 3-Tier ActionResolver for landing Apply CTAs
    resolved_landing = None
    if apply_btn is None:
        resolved_landing = await resolve_next_action(
            [page],
            allowed_intents=("landing_apply",),
            in_form_mode=False,
            allow_llm_fallback=False,
        )

    if apply_btn is None and resolved_landing is None:
        decision = await browser_manager.request_human_action(
            reason="Could not automatically locate the LinkedIn Apply button on this page (you may need to sign in or click Apply manually). Click Apply in the browser, then click Resume (or Skip if closed).",
            url=page.url,
            job_id=job_id,
            job_title=title_label,
        )
        if decision == "skip":
            await db.update_job(job_id, status="skipped", status_note="Skipped: Apply button not found.")
            return "skipped"
        if decision == "abort":
            return "abort"
        if "linkedin.com" not in page.url.lower():
            await db.update_job(job_id, external_apply_url=page.url)
            return await apply_external_job(job, target_url=page.url, auto_submit=auto_submit, existing_page=page)
        if not await _has_easy_apply_form_modal(page):
            await db.update_job(job_id, status="applied", status_note="Completed with user assistance.")
            return "applied"
        is_easy = True
    else:
        if apply_btn is not None:
            raw_txt = (await apply_btn.inner_text(timeout=2000)).strip()
            raw_aria = (await apply_btn.get_attribute("aria-label") or "").strip()
            raw_href = (await apply_btn.get_attribute("href") or "").strip()
            btn_text = f"{raw_txt} {raw_aria}".lower()
            await browser_manager.log(
                f"🔍 Found LinkedIn Apply CTA: '{raw_txt or raw_aria}'"
                + (f" (href={raw_href[:55]})" if raw_href else ""),
                job_id=job_id,
            )
        else:
            btn_text = (resolved_landing.label or "").lower()
            await browser_manager.log(
                f"🔍 Found LinkedIn Apply CTA via ActionResolver: '{resolved_landing.label}'",
                job_id=job_id,
            )
        is_easy = any(k in btn_text for k in ("easy apply", "candidatura simplificada", "candidatura semplice"))

    if not is_easy and (apply_btn is not None or resolved_landing is not None):
        await browser_manager.log(f"External apply detected on LinkedIn for {title_label}. Clicking Apply...", job_id=job_id)
        ctx = page.context
        before_pages = list(ctx.pages)

        if apply_btn is not None:
            href = await apply_btn.get_attribute("href")
            if href and href.startswith("http") and "linkedin.com" not in href.lower():
                await db.update_job(job_id, external_apply_url=href)
                return await apply_external_job(job, target_url=href, auto_submit=auto_submit)
            try:
                await apply_btn.scroll_into_view_if_needed(timeout=3000)
                await apply_btn.click(timeout=5000)
            except Exception:
                await apply_btn.evaluate("el => el.click()")
        else:
            await click_resolved_action(resolved_landing, attempt=1)

        # Reactive 6-second wait: watch for new tab, same-tab redirect, LinkedIn safety modal, or Easy Apply modal
        ext_page = None
        switched_to_easy = False
        deadline = asyncio.get_running_loop().time() + 6.5
        while asyncio.get_running_loop().time() < deadline:
            await asyncio.sleep(0.4)
            new_pages = [p for p in ctx.pages if p not in before_pages and not p.is_closed()]
            if new_pages:
                ext_page = new_pages[-1]
                break
            if "linkedin.com" not in (page.url or "").lower():
                break
            if await _try_click_linkedin_external_interstitial(page, job_id=job_id):
                deadline = asyncio.get_running_loop().time() + 5.0
                continue
            if await _has_easy_apply_form_modal(page):
                switched_to_easy = True
                break

        if switched_to_easy:
            is_easy = True
        elif ext_page is not None:
            ext_url = await _wait_for_external_redirect(ext_page, timeout_s=6.0)
            if ext_url:
                await db.update_job(job_id, external_apply_url=ext_url)
            return await apply_external_job(
                job,
                target_url=ext_url or ext_page.url,
                auto_submit=auto_submit,
                existing_page=ext_page,
            )
        elif "linkedin.com" not in (page.url or "").lower():
            ext_url = page.url
            await db.update_job(job_id, external_apply_url=ext_url)
            return await apply_external_job(job, target_url=ext_url, auto_submit=auto_submit, existing_page=page)
        else:
            decision = await browser_manager.request_human_action(
                reason="Clicked External Apply on LinkedIn, but the external site did not open automatically. Click Apply / Continue in the browser window, then click Resume.",
                url=page.url,
                job_id=job_id,
                job_title=title_label,
            )
            if decision == "skip":
                await db.update_job(job_id, status="skipped", status_note="Skipped external redirect.")
                return "skipped"
            if decision == "abort":
                return "abort"
            new_pages = [p for p in ctx.pages if p not in before_pages and not p.is_closed()]
            if new_pages:
                ext_page = new_pages[-1]
                ext_url = await _wait_for_external_redirect(ext_page, timeout_s=4.0)
                await db.update_job(job_id, external_apply_url=ext_url)
                return await apply_external_job(job, target_url=ext_url, auto_submit=auto_submit, existing_page=ext_page)
            if "linkedin.com" not in (page.url or "").lower():
                await db.update_job(job_id, external_apply_url=page.url)
                return await apply_external_job(job, target_url=page.url, auto_submit=auto_submit, existing_page=page)
            if await _has_easy_apply_form_modal(page):
                is_easy = True
            else:
                await db.update_job(job_id, status="applied", status_note="Applied via LinkedIn external link.")
                return "applied"

    # --- LinkedIn Easy Apply Modal Flow ---
    await browser_manager.log(f"Starting LinkedIn Easy Apply for {title_label} ({job['language'].upper()})...", job_id=job_id)
    if not await _has_easy_apply_form_modal(page):
        if apply_btn is not None:
            try:
                await apply_btn.scroll_into_view_if_needed()
                await apply_btn.click(timeout=8000)
            except Exception:
                await apply_btn.evaluate("el => el.click()")
            await wait_for_dom_quiescence(page, quiet_ms=400, max_ms=2500)
        elif resolved_landing is not None:
            await click_resolved_action(resolved_landing, attempt=1)
            await wait_for_dom_quiescence(page, quiet_ms=400, max_ms=2500)

        try:
            await page.wait_for_selector(EASY_APPLY_MODAL_VISIBLE, timeout=8000)
        except Exception:
            if apply_btn is not None:
                try:
                    await apply_btn.evaluate("el => el.click()")
                    await page.wait_for_selector(EASY_APPLY_MODAL_VISIBLE, timeout=6000)
                except Exception:
                    pass

    if await page.locator(EASY_APPLY_MODAL_VISIBLE).count() == 0:
        decision = await browser_manager.request_human_action(
            reason="Clicked Easy Apply, but the application modal did not open automatically. Please click 'Candidatura simplificada / Easy Apply' in the browser, then click Resume.",
            url=page.url,
            job_id=job_id,
            job_title=title_label,
        )
        if decision == "skip":
            await db.update_job(job_id, status="skipped", status_note="Skipped: Easy Apply modal did not open.")
            return "skipped"
        if decision == "abort":
            return "abort"

    await browser_manager.log(f"📋 LinkedIn Easy Apply modal opened for {title_label}. Handing off to Adaptive State Machine...", job_id=job_id)
    await wait_for_dom_quiescence(page, quiet_ms=350, max_ms=2000)

    machine = ApplicationStateMachine(
        auto_submit=auto_submit,
        container_selector=EASY_APPLY_MODAL_CSS,
        max_attempts_per_state=3,
        max_transitions=18,
        allow_auto_sso=False,
    )
    result = await machine.run(page, job)

    if result == "applied":
        dismiss = page.locator("button[aria-label*='Dismiss' i]:visible, button[aria-label*='Fechar' i]:visible").first
        if await dismiss.count() > 0:
            try:
                await dismiss.click(timeout=2000)
            except Exception:
                pass
    return result

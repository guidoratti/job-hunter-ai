"""Adaptive Application State Machine (Observe -> Decide -> Act -> Verify) with Watchdog & Self-Healing."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from datetime import datetime
import hashlib
import json
from pathlib import Path
import shutil
from typing import Any

from app import database as db
from app.appliers.action_resolver import (
    ResolvedAction,
    click_resolved_action,
    resolve_next_action,
)
from app.appliers.dom_utils import (
    DEEP_DOM_JS_PRELUDE,
    dismiss_overlays,
    extract_accessibility_candidates,
    extract_validation_errors,
    get_active_form_targets,
    wait_for_dom_quiescence,
)
from app.appliers.form_filler import (
    check_application_success,
    detect_login_or_roadblock,
    fill_visible_form_fields,
    try_click_agreement_choices,
    upload_matching_resume,
)
from app.browser_manager import browser_manager
from app.config import DATA_DIR

DIAGNOSTICS_DIR = DATA_DIR / "diagnostics"
MAX_DIAGNOSTIC_RUNS = 20


@dataclass
class PageSnapshot:
    url: str
    stage: str  # CONFIRMED | CAPTCHA | AUTH_WALL | LANDING | FORM_STEP | REVIEW_SUBMIT | UNKNOWN
    fingerprint: str
    progress_indicator: str
    headings: list[str]
    field_count: int
    unfilled_count: int
    has_file_input: bool
    validation_errors: list[dict[str, str]]
    visible_ctas: list[str]
    roadblock_reason: str | None = None
    active_frame_url: str = ""
    summary_text: str = ""


@dataclass
class TransitionResult:
    changed: bool
    reason: str
    after_snapshot: PageSnapshot | None = None
    new_page: Any = None


@dataclass
class StateWatchdog:
    max_attempts_per_state: int = 3
    max_transitions: int = 25
    attempts_by_fp: dict[str, int] = field(default_factory=dict)
    total_transitions: int = 0

    def record_attempt(self, fingerprint: str) -> int:
        cnt = self.attempts_by_fp.get(fingerprint, 0) + 1
        self.attempts_by_fp[fingerprint] = cnt
        return cnt

    def reset_state(self, fingerprint: str) -> None:
        self.attempts_by_fp.pop(fingerprint, None)

    def record_transition(self) -> int:
        self.total_transitions += 1
        return self.total_transitions

    def is_exhausted(self, fingerprint: str) -> bool:
        return self.attempts_by_fp.get(fingerprint, 0) > self.max_attempts_per_state

    def budget_exceeded(self) -> bool:
        return self.total_transitions >= self.max_transitions


def _prune_old_diagnostics(max_keep: int = MAX_DIAGNOSTIC_RUNS) -> None:
    """Keep only the most recent `max_keep` diagnostic folders under data/diagnostics/."""
    try:
        if not DIAGNOSTICS_DIR.exists():
            return
        dirs = sorted(
            (p for p in DIAGNOSTICS_DIR.iterdir() if p.is_dir()),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )
        for old_dir in dirs[max_keep:]:
            shutil.rmtree(old_dir, ignore_errors=True)
    except Exception:
        pass


async def _extract_target_observation(target, root_selector: str | None = None) -> dict[str, Any]:
    """Collect structural state signals (headings, fields, progress, CTAs) across Light + Shadow DOM."""
    js_obs = (
        "({ rootSelector }) => {"
        + DEEP_DOM_JS_PRELUDE
        + r"""
      const root = _findVisibleRoot(rootSelector);
      const headings = [];
      for (const h of _deepQueryAll(root, 'h1, h2, h3, legend, [class*="step-title" i], [data-qa*="question" i]')) {
        if (!_isVisibleEl(h)) continue;
        const t = (h.innerText || '').replace(/\s+/g, ' ').trim();
        if (t && t.length >= 2 && t.length <= 160 && !headings.includes(t)) {
          headings.push(t);
          if (headings.length >= 8) break;
        }
      }

      let progress = '';
      const progEl = _deepQueryAll(root, '[role="progressbar"], progress, [class*="progress" i], [class*="step-indicator" i]')[0];
      if (progEl) {
        progress = progEl.getAttribute('aria-valuenow')
          || progEl.getAttribute('value')
          || (progEl.innerText || '').replace(/\s+/g, ' ').trim().slice(0, 60)
          || '';
      }
      if (!progress) {
        const bodyTxt = (document.body?.innerText || '').slice(0, 1500);
        const m = bodyTxt.match(/(?:step|etapa|passo)\s+\d+\s*(?:of|de|\/)\s*\d+/i);
        if (m) progress = m[0];
      }

      const fieldSigs = [];
      let unfilled = 0;
      let hasFile = false;
      for (const el of _deepQueryAll(root, 'input, textarea, select, [role="combobox"], [role="radiogroup"]')) {
        const tag = el.tagName.toLowerCase();
        const type = (el.type || tag).toLowerCase();
        if (type === 'file') { hasFile = true; continue; }
        if (el.disabled || ['hidden', 'submit', 'button', 'image', 'reset', 'search'].includes(type)) continue;
        if (!_isVisibleEl(el) && type !== 'radio') continue;
        const lbl = (el.getAttribute('aria-label') || el.name || el.id || el.getAttribute('placeholder') || type).slice(0, 45);
        fieldSigs.push(`${tag}:${type}:${lbl}`);
        if (tag === 'select') {
          if (!el.value) unfilled++;
        } else if (type === 'checkbox' || type === 'radio') {
          if (!el.checked && el.getAttribute('aria-checked') !== 'true') unfilled++;
        } else if (el.getAttribute('role') === 'combobox') {
          const v = (el.value || el.innerText || '').trim();
          if (!v || /^(select|selecione|escolha|--)/i.test(v)) unfilled++;
        } else {
          const v = (el.value || '').trim();
          if (!v || (/^\+?\d{1,3}$/.test(v) && type === 'tel')) unfilled++;
        }
      }

      const ctas = [];
      for (const btn of _deepQueryAll(root, 'button, a, [role="button"], input[type="submit"], input[type="button"]')) {
        if (!_isVisibleEl(btn)) continue;
        const txt = (btn.innerText || btn.value || btn.getAttribute('aria-label') || '').replace(/\s+/g, ' ').trim();
        if (txt && txt.length <= 45) {
          const dis = Boolean(btn.disabled) || (btn.getAttribute('aria-disabled') || '').toLowerCase() === 'true';
          ctas.push(`${txt}${dis ? '[disabled]' : ''}`);
          if (ctas.length >= 15) break;
        }
      }

      const bodySnippet = (root.innerText || document.body?.innerText || '').replace(/\s+/g, ' ').trim().slice(0, 1200);
      return {
        headings,
        progress,
        field_sigs: fieldSigs.slice(0, 40),
        field_count: fieldSigs.length,
        unfilled_count: unfilled,
        has_file: hasFile,
        ctas,
        body_snippet: bodySnippet,
      };
    }
    """
    )
    try:
        return await target.evaluate(js_obs, {"rootSelector": root_selector}) or {}
    except Exception:
        return {}


class ApplicationStateMachine:
    """
    Platform-agnostic adaptive application state machine (Observe -> Decide -> Act -> Verify)
    with a 3-attempt escalating Watchdog and sanitized diagnostic capture.
    """

    def __init__(
        self,
        *,
        auto_submit: bool = False,
        container_selector: str | None = None,
        max_attempts_per_state: int = 3,
        max_transitions: int = 25,
        allow_auto_sso: bool = True,
    ) -> None:
        self.auto_submit = bool(auto_submit)
        self.container_selector = container_selector
        self.allow_auto_sso = allow_auto_sso
        self.watchdog = StateWatchdog(
            max_attempts_per_state=max_attempts_per_state,
            max_transitions=max_transitions,
        )
        self.cv_uploaded = False
        self.total_filled = 0
        self._sso_attempted = False

    def _ordered_targets(self, page) -> list[Any]:
        if self.container_selector:
            return [page]
        targets = get_active_form_targets(page)
        return list(reversed(targets))  # child iframes first, then main page

    async def observe(self, page, *, wait_settle: bool = True, job_id: int | None = None) -> PageSnapshot:
        """Phase 1 (OBSERVE): Wait for DOM quiescence and capture a normalized PageSnapshot."""
        if wait_settle:
            await wait_for_dom_quiescence(page, quiet_ms=350, max_ms=2400)

        # Check confirmation first (across main page + active frames)
        if await check_application_success(page, job_id=job_id):
            fp = hashlib.sha1(f"CONFIRMED|{page.url}".encode("utf-8", errors="ignore")).hexdigest()[:12]
            return PageSnapshot(
                url=page.url,
                stage="CONFIRMED",
                fingerprint=fp,
                progress_indicator="100%",
                headings=[],
                field_count=0,
                unfilled_count=0,
                has_file_input=False,
                validation_errors=[],
                visible_ctas=[],
            )

        # Check login wall or CAPTCHA (only when not scoped inside an already-open modal)
        roadblock = None if self.container_selector else await detect_login_or_roadblock(page)
        if roadblock:
            stage = "CAPTCHA" if "captcha" in roadblock.lower() else "AUTH_WALL"
            fp = hashlib.sha1(f"{stage}|{page.url}".encode("utf-8", errors="ignore")).hexdigest()[:12]
            return PageSnapshot(
                url=page.url,
                stage=stage,
                fingerprint=fp,
                progress_indicator="",
                headings=[],
                field_count=0,
                unfilled_count=0,
                has_file_input=False,
                validation_errors=[],
                visible_ctas=[],
                roadblock_reason=roadblock,
            )

        targets = self._ordered_targets(page)
        all_headings: list[str] = []
        all_field_sigs: list[str] = []
        all_ctas: list[str] = []
        all_errors: list[dict[str, str]] = []
        total_fields = 0
        total_unfilled = 0
        has_file = False
        progress = ""
        active_frame_url = page.url
        best_target_fields = -1
        summary_parts: list[str] = []

        for tgt in targets:
            obs = await _extract_target_observation(tgt, root_selector=self.container_selector)
            if not obs:
                continue
            errs = await extract_validation_errors(tgt, root_selector=self.container_selector)
            all_errors.extend(errs)
            fc = int(obs.get("field_count") or 0)
            total_fields += fc
            total_unfilled += int(obs.get("unfilled_count") or 0)
            if obs.get("has_file"):
                has_file = True
            if fc > best_target_fields:
                best_target_fields = fc
                active_frame_url = getattr(tgt, "url", page.url) or page.url
            if obs.get("progress") and not progress:
                progress = str(obs["progress"])
            all_headings.extend(obs.get("headings") or [])
            all_field_sigs.extend(obs.get("field_sigs") or [])
            all_ctas.extend(obs.get("ctas") or [])
            if obs.get("body_snippet"):
                summary_parts.append(str(obs["body_snippet"])[:600])

        # Classify stage
        if total_fields > 0 or has_file:
            stage = "FORM_STEP"
        elif any(
            any(k in c.lower() for k in ("candidatar", "apply", "inscrever"))
            for c in all_ctas
        ):
            stage = "LANDING"
        else:
            stage = "UNKNOWN"

        fp_payload = "|".join(
            [
                page.url.split("#")[0],
                active_frame_url.split("#")[0],
                progress,
                ";".join(sorted(set(all_field_sigs))[:25]),
                ";".join(all_headings[:4]),
                ";".join(all_ctas[:8]),
            ]
        )
        fp = hashlib.sha1(fp_payload.encode("utf-8", errors="ignore")).hexdigest()[:12]

        return PageSnapshot(
            url=page.url,
            stage=stage,
            fingerprint=fp,
            progress_indicator=progress,
            headings=all_headings[:8],
            field_count=total_fields,
            unfilled_count=total_unfilled,
            has_file_input=has_file,
            validation_errors=all_errors,
            visible_ctas=all_ctas[:15],
            active_frame_url=active_frame_url,
            summary_text=f"URL: {page.url}\nHeadings: {all_headings[:5]}\n" + "\n".join(summary_parts[:2]),
        )

    async def verify_transition(
        self,
        page,
        before: PageSnapshot,
        before_pages: list[Any],
        *,
        job_id: int | None = None,
        timeout_ms: int = 3800,
    ) -> TransitionResult:
        """
        Phase 4 (VERIFY): Confirm real post-click state progression via:
        1. New tab opened or URL changed
        2. Confirmation screen detected
        3. Modal closed (when scoped to a container_selector)
        4. Progress indicator or structural DOM fingerprint mutated
        """
        deadline = asyncio.get_running_loop().time() + (timeout_ms / 1000.0)
        ctx = page.context

        while asyncio.get_running_loop().time() < deadline:
            await asyncio.sleep(0.35)

            # 1. Check new tab
            try:
                new_pages = [p for p in ctx.pages if p not in before_pages and not p.is_closed()]
                if new_pages:
                    np = new_pages[-1]
                    try:
                        await np.wait_for_load_state("domcontentloaded", timeout=15000)
                    except Exception:
                        pass
                    after = await self.observe(np, wait_settle=True, job_id=job_id)
                    return TransitionResult(changed=True, reason="new_tab_opened", after_snapshot=after, new_page=np)
            except Exception:
                pass

            # 2. Check modal closed (for scoped flows like LinkedIn Easy Apply)
            if self.container_selector:
                try:
                    if await page.locator(self.container_selector).count() == 0:
                        return TransitionResult(changed=True, reason="modal_closed")
                except Exception:
                    pass

            # 3. Check URL change
            if page.url != before.url:
                after = await self.observe(page, wait_settle=True, job_id=job_id)
                return TransitionResult(changed=True, reason="url_changed", after_snapshot=after)

            # 4. Observe current DOM for confirmation, progress change, or fingerprint change
            after = await self.observe(page, wait_settle=False, job_id=job_id)
            if after.stage == "CONFIRMED":
                return TransitionResult(changed=True, reason="confirmed", after_snapshot=after)
            if after.progress_indicator and after.progress_indicator != before.progress_indicator:
                return TransitionResult(changed=True, reason="progress_changed", after_snapshot=after)
            if after.fingerprint != before.fingerprint:
                return TransitionResult(changed=True, reason="dom_mutated", after_snapshot=after)

            # Fast-fail if new validation errors immediately surfaced on the same screen
            if len(after.validation_errors) > len(before.validation_errors):
                return TransitionResult(changed=False, reason="validation_error_surfaced", after_snapshot=after)

        final_after = await self.observe(page, wait_settle=False, job_id=job_id)
        if final_after.fingerprint != before.fingerprint or final_after.stage == "CONFIRMED":
            return TransitionResult(changed=True, reason="dom_mutated_late", after_snapshot=final_after)
        return TransitionResult(changed=False, reason="no_dom_change", after_snapshot=final_after)

    async def capture_diagnostics(
        self,
        page,
        job_id: int | None,
        snapshot: PageSnapshot,
        reason: str,
    ) -> Path | None:
        """
        Save a local diagnostic bundle (screenshot.png + redacted state.json) under
        gitignored `data/diagnostics/` and auto-prune to the latest 20 runs.
        """
        try:
            DIAGNOSTICS_DIR.mkdir(parents=True, exist_ok=True)
            ts = datetime.now().strftime("%Y%m%d_%H%M%S")
            run_dir = DIAGNOSTICS_DIR / f"job_{job_id or 'manual'}_{ts}"
            run_dir.mkdir(parents=True, exist_ok=True)

            try:
                await page.screenshot(path=str(run_dir / "screenshot.png"), full_page=False, timeout=5000)
            except Exception:
                pass

            ax_preview: list[dict[str, Any]] = []
            for tgt in self._ordered_targets(page)[:2]:
                ax_preview.extend(await extract_accessibility_candidates(tgt, root_selector=self.container_selector, limit=25))

            state_payload = {
                "timestamp": ts,
                "job_id": job_id,
                "reason": reason,
                "url": snapshot.url,
                "stage": snapshot.stage,
                "fingerprint": snapshot.fingerprint,
                "progress_indicator": snapshot.progress_indicator,
                "headings": snapshot.headings,
                "field_count": snapshot.field_count,
                "unfilled_count": snapshot.unfilled_count,
                "validation_errors": snapshot.validation_errors,
                "visible_ctas": snapshot.visible_ctas,
                "interactive_elements": ax_preview[:30],
            }
            (run_dir / "state.json").write_text(
                json.dumps(state_payload, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            _prune_old_diagnostics(MAX_DIAGNOSTIC_RUNS)
            return run_dir
        except Exception:
            return None

    async def run(
        self,
        page,
        job: dict[str, Any],
    ) -> str:
        """
        Execute the full adaptive Observe -> Decide -> Act -> Verify loop.
        Returns: 'applied' | 'skipped' | 'needs_action' | 'abort'.
        """
        job_id = job.get("id")
        title_label = f"{job.get('title', 'Job')} @ {job.get('company', '')}".strip(" @")

        await browser_manager.log(
            f"🤖 Adaptive State Machine started on {page.url[:65]}...",
            job_id=job_id,
        )

        while not self.watchdog.budget_exceeded():
            # --- 1. OBSERVE ---
            snapshot = await self.observe(page, wait_settle=True, job_id=job_id)

            # Scoped modal closed cleanly?
            if self.container_selector:
                if await page.locator(self.container_selector).count() == 0:
                    if await check_application_success(page, job_id=job_id):
                        await db.update_job(job_id, status="applied", status_note="Applied (confirmed).")
                        return "applied"
                    break

            # --- 2. DECIDE: Terminal & Roadblock States ---
            if snapshot.stage == "CONFIRMED":
                await db.update_job(job_id, status="applied", status_note="Applied (confirmed).")
                await browser_manager.log(f"✅ Marked as APPLIED: {title_label}", level="success", job_id=job_id)
                return "applied"

            if snapshot.stage == "CAPTCHA":
                decision = await browser_manager.request_human_action(
                    reason=snapshot.roadblock_reason or "CAPTCHA verification detected. Please complete it in the browser and click Resume.",
                    url=page.url,
                    job_id=job_id,
                    job_title=title_label,
                )
                if decision == "skip":
                    await db.update_job(job_id, status="skipped", status_note="Skipped at CAPTCHA.")
                    return "skipped"
                if decision == "abort":
                    return "abort"
                continue

            if snapshot.stage == "AUTH_WALL":
                if self.allow_auto_sso and not self._sso_attempted:
                    self._sso_attempted = True
                    page, sso_ok = await browser_manager.try_auto_sso_login(
                        page, preferred_order=("linkedin", "google"), job_id=job_id
                    )
                    if sso_ok:
                        continue
                decision = await browser_manager.request_human_action(
                    reason=snapshot.roadblock_reason or "Login required. Sign in via the browser window, then click Resume.",
                    url=page.url,
                    job_id=job_id,
                    job_title=title_label,
                )
                if decision == "skip":
                    await db.update_job(job_id, status="skipped", status_note="Skipped at login wall.")
                    return "skipped"
                if decision == "abort":
                    return "abort"
                continue

            attempt = self.watchdog.record_attempt(snapshot.fingerprint)

            # --- WATCHDOG: Attempt > 3 -> Capture Diagnostics & Safe Human Pause ---
            if attempt > self.watchdog.max_attempts_per_state:
                err_summary = "; ".join(e.get("message", "") for e in snapshot.validation_errors[:3])
                diag_dir = await self.capture_diagnostics(
                    page,
                    job_id,
                    snapshot,
                    reason=f"Stuck after {self.watchdog.max_attempts_per_state} attempts. Errors: {err_summary or 'none'}",
                )
                diag_note = f" (diagnostics saved to {diag_dir.name})" if diag_dir else ""
                reason_msg = (
                    f"Paused safely after {self.watchdog.max_attempts_per_state} attempts on the same step"
                    + (f" — validation error: {err_summary}" if err_summary else "")
                    + f". Please review/complete this step in the browser and click Resume{diag_note}."
                )
                decision = await browser_manager.request_human_action(
                    reason=reason_msg,
                    url=page.url,
                    job_id=job_id,
                    job_title=title_label,
                )
                if decision == "skip":
                    await db.update_job(job_id, status="skipped", status_note="Skipped after watchdog pause.")
                    return "skipped"
                if decision == "abort":
                    return "abort"
                self.watchdog.reset_state(snapshot.fingerprint)
                continue

            # --- 3. ACT: Fill Fields / Upload CV / Self-Heal ---
            if attempt >= 2:
                await dismiss_overlays(page)

            targets = self._ordered_targets(page)
            scoped_container = page.locator(self.container_selector).first if self.container_selector else None

            # Upload matching CV if a file input / dropzone is present
            if not self.cv_uploaded:
                cv_ok = await upload_matching_resume(page, job, container=scoped_container)
                if cv_ok:
                    self.cv_uploaded = True

            # Fill agreement cards and form fields (on Attempt 2+, pass validation errors for targeted self-healing)
            missing_fields: list[str] = []
            step_filled = 0
            step_agreed = False
            refill_errored = attempt >= 2 and bool(snapshot.validation_errors)

            if scoped_container is not None:
                f_cnt, m_fields = await fill_visible_form_fields(
                    page,
                    job,
                    container=scoped_container,
                    validation_errors=snapshot.validation_errors if refill_errored else None,
                    refill_errored=refill_errored,
                )
                step_filled += f_cnt
                missing_fields.extend(m_fields)
            else:
                for tgt in targets:
                    if await try_click_agreement_choices(tgt, job_id=job_id):
                        step_agreed = True
                    f_cnt, m_fields = await fill_visible_form_fields(
                        tgt,
                        job,
                        validation_errors=snapshot.validation_errors if refill_errored else None,
                        refill_errored=refill_errored,
                    )
                    step_filled += f_cnt
                    for mf in m_fields:
                        if mf not in missing_fields:
                            missing_fields.append(mf)

            self.total_filled += step_filled
            if step_filled > 0 or step_agreed:
                await wait_for_dom_quiescence(page, quiet_ms=300, max_ms=1500)

            # If required sensitive fields (unsaved CPF/DOB/etc.) need human input, pause cleanly
            if missing_fields:
                decision = await browser_manager.request_human_action(
                    reason=f"Please complete these required fields in the browser: {', '.join(missing_fields[:6])}. Then click Resume.",
                    url=page.url,
                    job_id=job_id,
                    job_title=title_label,
                )
                if decision == "skip":
                    await db.update_job(job_id, status="skipped", status_note="Skipped: missing required fields.")
                    return "skipped"
                if decision == "abort":
                    return "abort"
                self.watchdog.reset_state(snapshot.fingerprint)
                continue

            # --- Resolve Forward Action (3-Tier Cascade; Tier-3 LLM enabled on Attempt >= 2 or ambiguous) ---
            allowed_intents = (
                ("landing_apply", "advance")
                if snapshot.stage == "LANDING"
                else ("advance", "submit", "landing_apply")
                if snapshot.stage == "UNKNOWN"
                else ("advance", "submit")
            )
            action: ResolvedAction | None = await resolve_next_action(
                targets,
                allowed_intents=allowed_intents,
                root_selector=self.container_selector,
                in_form_mode=(snapshot.stage == "FORM_STEP"),
                allow_llm_fallback=(attempt >= 2),
                page_summary=snapshot.summary_text,
                validation_errors=snapshot.validation_errors,
            )

            if action is None:
                # On Attempt 1 with zero form fields & no CTA, try dismissing overlays and retry once before pausing
                if attempt == 1:
                    await dismiss_overlays(page)
                    continue
                if attempt == 2:
                    # Attempt 3 will escalate with Tier-3 LLM Accessibility Tree
                    continue
                # Exhausted -> next iteration triggers Watchdog > 3 diagnostic pause
                continue

            # Safety Gate: Final Submit approval
            allow_final_submit = self.auto_submit and not bool(job.get("_letter_requires_approval"))
            if action.intent == "submit" and not allow_final_submit:
                letter_note = (
                    " (Cover Letter generated — please review & approve it before submitting!)"
                    if job.get("_letter_requires_approval")
                    else ""
                )
                decision = await browser_manager.request_human_action(
                    reason=(
                        f"Application ready to submit! Filled {self.total_filled} field(s)"
                        f"{' + uploaded CV' if self.cv_uploaded else ''}{letter_note}. "
                        f"Review in the browser, click '{action.label}', then click Resume."
                    ),
                    url=page.url,
                    job_id=job_id,
                    job_title=title_label,
                )
                if decision == "skip":
                    await db.update_job(job_id, status="skipped", status_note="Skipped during final review.")
                    return "skipped"
                if decision == "abort":
                    return "abort"
                await wait_for_dom_quiescence(page, quiet_ms=350, max_ms=2000)
                await check_application_success(page, job_id=job_id)
                await db.update_job(job_id, status="applied", status_note="Applied (user reviewed).")
                await browser_manager.log(f"✅ Marked as APPLIED: {title_label}", level="success", job_id=job_id)
                return "applied"

            # Execute click with escalated strategy
            before_pages = list(page.context.pages)
            clicked = await click_resolved_action(action, attempt=attempt)
            if clicked:
                await browser_manager.log(
                    f"➡️ [Tier {action.tier} | Try {attempt}] Clicked '{action.label}' ({action.intent})",
                    job_id=job_id,
                )
            else:
                await browser_manager.log(
                    f"⚠️ Click failed on '{action.label}' (Try {attempt}); escalating...",
                    level="warning",
                    job_id=job_id,
                )
                continue

            # --- 4. VERIFY TRANSITION ---
            transition = await self.verify_transition(page, snapshot, before_pages, job_id=job_id)
            if transition.new_page is not None:
                page = transition.new_page
                browser_manager.set_active_page(page)

            if transition.changed:
                self.watchdog.record_transition()
                if action.intent == "submit":
                    # Confirm submission actually succeeded before marking applied
                    if (
                        transition.reason in ("confirmed", "modal_closed")
                        or await check_application_success(page, job_id=job_id)
                    ):
                        await db.update_job(job_id, status="applied", status_note="Applied (verified).")
                        await browser_manager.log(f"✅ Marked as APPLIED: {title_label}", level="success", job_id=job_id)
                        return "applied"
                continue

            # No transition occurred -> log surfaced errors and let Watchdog escalate
            surfaced = (transition.after_snapshot.validation_errors if transition.after_snapshot else []) or []
            if surfaced:
                err_txt = "; ".join(e.get("message", "") for e in surfaced[:3])
                await browser_manager.log(
                    f"⚠️ Step did not advance after clicking '{action.label}' — validation error(s): {err_txt}",
                    level="warning",
                    job_id=job_id,
                )
            else:
                await browser_manager.log(
                    f"⚠️ No DOM transition detected after clicking '{action.label}' (Try {attempt}/{self.watchdog.max_attempts_per_state}).",
                    level="warning",
                    job_id=job_id,
                )

        # Final confirmation check if loop exited via transition budget
        if await check_application_success(page, job_id=job_id):
            await db.update_job(job_id, status="applied", status_note="Applied (confirmed).")
            return "applied"

        decision = await browser_manager.request_human_action(
            reason=(
                f"Filled {self.total_filled} field(s){' + uploaded CV' if self.cv_uploaded else ''}, "
                "but could not confirm final submission automatically. Please verify/submit in the browser, then click Resume."
            ),
            url=page.url,
            job_id=job_id,
            job_title=title_label,
        )
        if decision == "skip":
            await db.update_job(job_id, status="skipped", status_note="Skipped at final check.")
            return "skipped"
        if decision == "abort":
            return "abort"
        await db.update_job(job_id, status="applied", status_note="Applied (user completed).")
        await browser_manager.log(f"✅ Marked as APPLIED: {title_label}", level="success", job_id=job_id)
        return "applied"

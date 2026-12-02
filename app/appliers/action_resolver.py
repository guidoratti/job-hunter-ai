"""3-Tier Priority Button Resolver (ARIA/Semantic -> Normalized Score -> LLM AX Tree) + Escalated Click."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from app.ai_engine import ai_engine
from app.appliers.dom_utils import (
    DEEP_DOM_JS_PRELUDE,
    extract_accessibility_candidates,
    normalize_text,
)


@dataclass
class ResolvedAction:
    intent: str  # "landing_apply" | "advance" | "submit" | "llm_selected"
    label: str
    nav_id: str
    target_frame: Any
    tier: int  # 1, 2, or 3
    score: int
    disabled: bool = False


# Normalized (diacritic-free, lowercase) synonym sets
LANDING_APPLY_SYNONYMS: tuple[str, ...] = (
    "candidatar-se para a vaga",
    "candidatar-se agora",
    "candidatar-se no site da empresa",
    "candidatar-se",
    "quero me candidatar",
    "inscrever-se",
    "apply for this position",
    "apply for this job",
    "apply on company site",
    "apply on employer site",
    "apply now",
    "1-click apply",
    "easy apply",
    "candidati ora",
    "candidati",
    "apply",
)

ADVANCE_SYNONYMS: tuple[str, ...] = (
    "continuar inscricao",
    "continuar candidatura",
    "continue to next step",
    "review your application",
    "salvar e continuar",
    "save and continue",
    "save & continue",
    "proxima etapa",
    "proximo passo",
    "proximo",
    "avancar",
    "revisar",
    "review",
    "continuar",
    "continue",
    "next",
    "avanti",
    "rivedi",
    "iniciar",
    "comecar",
    "start",
    "begin",
    "ok",
)

SUBMIT_SYNONYMS: tuple[str, ...] = (
    "enviar candidatura",
    "finalizar candidatura",
    "finalizar inscricao",
    "concluir candidatura",
    "concluir inscricao",
    "submit application",
    "send application",
    "invia candidatura",
    "concluir",
    "enviar",
    "submit",
)

# Negative / secondary buttons that must NEVER be mistaken for forward progression
NEGATIVE_EXCLUSIONS: tuple[str, ...] = (
    "voltar",
    "anterior",
    "back",
    "previous",
    "cancelar",
    "cancel",
    "fechar",
    "close",
    "pular",
    "skip",
    "sair",
    "logout",
    "sign out",
    "descartar",
    "discard",
    "rejeitar",
    "reject",
    "recusar",
    "decline",
    "cookie",
    "privacidade",
    "privacy",
    "politica",
    "termos",
    "ajuda",
    "help",
    "suporte",
    "support",
)

# SSO / social buttons that contain "continuar" / "continue" / "apply" and must NEVER be clicked by ActionResolver
SSO_EXCLUSIONS: tuple[str, ...] = (
    "com linkedin",
    "with linkedin",
    "com o linkedin",
    "via linkedin",
    "com google",
    "with google",
    "com facebook",
    "with facebook",
    "com apple",
    "with apple",
    "com github",
    "with github",
    "com microsoft",
    "with microsoft",
    "com email",
    "with email",
    "linkedin",
)


def _is_excluded_label(norm_lbl: str, *, in_form_mode: bool = True) -> bool:
    if not norm_lbl or len(norm_lbl) > 55:
        return True
    for neg in NEGATIVE_EXCLUSIONS:
        if norm_lbl == neg or f" {neg} " in f" {norm_lbl} ":
            return True
    for sso in SSO_EXCLUSIONS:
        if sso in norm_lbl:
            return True
    return False


def _score_candidate(
    cand: dict[str, Any],
    allowed_intents: tuple[str, ...],
    *,
    in_form_mode: bool = True,
) -> tuple[str | None, int, int]:
    """
    Score a single interactive candidate element.
    Returns (intent, tier, score) or (None, 0, 0).
    """
    norm_text = normalize_text(cand.get("text"))
    norm_aria = normalize_text(cand.get("aria_label"))
    norm_testid = normalize_text(cand.get("data_testid"))
    btn_type = (cand.get("type") or "").lower()
    in_form = bool(cand.get("in_form"))
    in_footer = bool(cand.get("in_footer"))
    primary_hint = bool(cand.get("primary_hint"))

    primary_label = norm_text or norm_aria
    if _is_excluded_label(primary_label, in_form_mode=in_form_mode):
        return None, 0, 0

    def _match_set(synonyms: tuple[str, ...], label: str) -> int:
        if not label:
            return 0
        for syn in synonyms:
            if syn == "ok":
                if label == "ok":
                    return 48
                continue
            if label == syn:
                return 60
            if syn in label and len(label) <= len(syn) + 22:
                return 34
        return 0

    intent_map = (
        ("advance", ADVANCE_SYNONYMS),
        ("submit", SUBMIT_SYNONYMS),
        ("landing_apply", LANDING_APPLY_SYNONYMS),
    )

    best_intent: str | None = None
    best_tier = 2
    best_score = 0

    for intent, syns in intent_map:
        if intent not in allowed_intents:
            continue
        t_score = _match_set(syns, norm_text)
        a_score = _match_set(syns, norm_aria)
        id_score = 0
        if intent == "advance" and any(k in norm_testid for k in ("next", "continue", "advance", "forward", "step-next")):
            id_score = 55
        elif intent == "submit" and any(k in norm_testid for k in ("submit", "finish", "complete", "apply-submit")):
            id_score = 55
        elif intent == "landing_apply" and any(k in norm_testid for k in ("apply", "candidatar")):
            id_score = 50

        base = max(t_score, a_score, id_score)
        # Tier 1 boost: explicit semantic type="submit" inside a form or strong ARIA/testid match
        tier = 2
        if base > 0 and (id_score >= 50 or a_score >= 55 or (btn_type == "submit" and in_form)):
            tier = 1
            base += 20
        elif base == 0 and btn_type == "submit" and in_form and intent == "submit":
            # Explicit form submit button whose label wasn't in our synonym list -> treat as safe 'submit'
            tier = 1
            base = 42

        if base == 0:
            continue

        score = base
        if in_form:
            score += 18
        if in_footer:
            score += 10
        if primary_hint:
            score += 8
        # Prefer explicit advance over generic submit when both are present on multi-step wizards
        if intent == "advance":
            score += 5

        if score > best_score:
            best_score = score
            best_intent = intent
            best_tier = tier

    return best_intent, best_tier, best_score


async def _collect_clickable_candidates(target, root_selector: str | None = None) -> list[dict[str, Any]]:
    """Collect visible interactive CTA candidates across Light DOM + open Shadow DOM."""
    js_collect = (
        "({ rootSelector }) => {"
        + DEEP_DOM_JS_PRELUDE
        + r"""
      const root = _findVisibleRoot(rootSelector);
      // Clear stale nav IDs from hidden previous steps so .first never hits an unmounted/hidden step
      for (const stale of _deepQueryAll(document, '[data-jh-nav-id]')) {
        try { stale.removeAttribute('data-jh-nav-id'); } catch (e) {}
      }
      const selector = 'button, a, [role="button"], input[type="submit"], input[type="button"], div[tabindex]';
      const nodes = _deepQueryAll(root, selector);
      const out = [];
      let idx = 0;

      for (const el of nodes) {
        if (!_isVisibleEl(el)) continue;
        const style = window.getComputedStyle(el);
        if (style.pointerEvents === 'none') continue;

        // Never pick social links or links navigating back to LinkedIn/social sites from an external ATS
        const href = (el.getAttribute('href') || '').toLowerCase();
        const onLinkedIn = (window.location.hostname || '').toLowerCase().includes('linkedin.com');
        if (href && (
          /(facebook\.com|instagram\.com|twitter\.com|x\.com|youtube\.com|tiktok\.com)/i.test(href)
          || (!onLinkedIn && /linkedin\.com/i.test(href))
        )) {
          continue;
        }
        // Skip header/nav/footer social or navigation links outside forms
        if (el.tagName === 'A' && _closestAcrossShadow(el, 'footer, nav, header') && !_closestAcrossShadow(el, 'form, [role="dialog"]')) {
          continue;
        }

        const text = (el.innerText || el.value || '').replace(/\s+/g, ' ').trim();
        const ariaLabel = (el.getAttribute('aria-label') || '').trim();
        const dataTestid = (el.getAttribute('data-testid') || el.getAttribute('data-automation-id') || el.getAttribute('data-qa') || '').trim();
        if (!text && !ariaLabel && !dataTestid) continue;
        if (text.length > 70) continue;

        const disabled = Boolean(el.disabled)
          || (el.getAttribute('aria-disabled') || '').toLowerCase() === 'true'
          || el.hasAttribute('disabled');

        const inForm = Boolean(_closestAcrossShadow(el, 'form, [role="dialog"], .jobs-easy-apply-modal'));
        const inFooter = Boolean(_closestAcrossShadow(el, 'footer, [class*="footer" i], [class*="actions" i], [class*="controls" i]'));
        const cls = (typeof el.className === 'string' ? el.className : '').toLowerCase();
        const primaryHint = /primary|submit|cta|continue|next|artdeco-button--primary/.test(cls) || (el.getAttribute('type') || '').toLowerCase() === 'submit';

        const navId = `jh_cta_${idx++}`;
        try { el.setAttribute('data-jh-nav-id', navId); } catch (e) {}

        out.push({
          nav_id: navId,
          text,
          aria_label: ariaLabel,
          data_testid: dataTestid,
          type: (el.getAttribute('type') || '').toLowerCase(),
          disabled,
          in_form: inForm,
          in_footer: inFooter,
          primary_hint: primaryHint,
        });
      }
      return out;
    }
    """
    )
    try:
        return await target.evaluate(js_collect, {"rootSelector": root_selector}) or []
    except Exception:
        return []


async def resolve_next_action(
    targets: list[Any],
    *,
    allowed_intents: tuple[str, ...] = ("advance", "submit"),
    root_selector: str | None = None,
    in_form_mode: bool = True,
    allow_llm_fallback: bool = False,
    page_summary: str = "",
    validation_errors: list[dict[str, str]] | None = None,
) -> ResolvedAction | None:
    """
    Resolve the best forward CTA across `targets` using the 3-Tier Cascade:
    - Tier 1: Semantic / ARIA / Form-scoped submit controls
    - Tier 2: Normalized synonym + visual/container scoring
    - Tier 3: LLM over compact Accessibility Tree (only when ambiguous or explicitly requested)
    """
    scored: list[ResolvedAction] = []

    for target in targets:
        cands = await _collect_clickable_candidates(target, root_selector=root_selector)
        for c in cands:
            if c.get("disabled"):
                continue
            intent, tier, score = _score_candidate(c, allowed_intents, in_form_mode=in_form_mode)
            if intent is not None and score > 0:
                scored.append(
                    ResolvedAction(
                        intent=intent,
                        label=c.get("text") or c.get("aria_label") or intent,
                        nav_id=c["nav_id"],
                        target_frame=target,
                        tier=tier,
                        score=score,
                        disabled=False,
                    )
                )

    if scored:
        scored.sort(key=lambda a: (a.score, -a.tier), reverse=True)
        top = scored[0]
        # Check for clear winner vs tie ambiguity
        is_ambiguous = (
            len(scored) >= 2
            and scored[1].score >= top.score - 4
            and scored[1].intent != top.intent
        )
        if not is_ambiguous or not allow_llm_fallback:
            return top

    # Tier 3: LLM fallback over compact Accessibility Tree (only when allowed & ambiguous/none)
    if allow_llm_fallback and await ai_engine.has_any_provider():
        for target in targets:
            ax_nodes = await extract_accessibility_candidates(target, root_selector=root_selector, limit=35)
            enabled_nodes = [n for n in ax_nodes if not n.get("disabled")]
            if not enabled_nodes:
                continue
            choice = await ai_engine.resolve_navigation_action(
                page_summary=page_summary,
                interactive_nodes=enabled_nodes,
                allowed_intents=list(allowed_intents),
                validation_errors=validation_errors or [],
            )
            nav_id = (choice.get("nav_id") or "").strip()
            intent = (choice.get("intent") or "advance").strip().lower()
            if nav_id and intent in ("landing_apply", "advance", "submit"):
                matched = next((n for n in enabled_nodes if n["nav_id"] == nav_id), None)
                if matched:
                    return ResolvedAction(
                        intent=intent,
                        label=matched.get("name") or intent,
                        nav_id=nav_id,
                        target_frame=target,
                        tier=3,
                        score=50,
                        disabled=False,
                    )

    return scored[0] if scored else None


async def click_resolved_action(action: ResolvedAction, attempt: int = 1) -> bool:
    """
    Execute a click on a ResolvedAction using an escalating strategy per Watchdog attempt:
    - Attempt 1: scroll_into_view + standard Playwright .click()
    - Attempt 2+: scrollIntoView + synthetic PointerEvent/MouseEvent + native el.click()
    Supports elements inside open Shadow DOM cleanly via deep lookup.
    """
    target = action.target_frame
    nav_id = action.nav_id

    if attempt <= 1:
        loc = target.locator(f"[data-jh-nav-id='{nav_id}']:visible").first
        try:
            if await loc.count() > 0:
                await loc.scroll_into_view_if_needed(timeout=3000)
                await loc.click(timeout=4000)
                return True
        except Exception:
            pass

    # Escalated click (also handles elements nested inside open Shadow Roots)
    js_click = (
        "(navId) => {"
        + DEEP_DOM_JS_PRELUDE
        + r"""
      const matches = _deepQueryAll(document, `[data-jh-nav-id="${navId}"]`);
      const el = matches.find(m => _isVisibleEl(m)) || matches[0];
      if (!el) return false;
      try { el.scrollIntoView({ block: 'center', inline: 'center' }); } catch (e) {}
      try { el.focus(); } catch (e) {}
      const opts = { bubbles: true, cancelable: true, composed: true, view: window };
      try { el.dispatchEvent(new PointerEvent('pointerdown', opts)); } catch (e) {}
      try { el.dispatchEvent(new MouseEvent('mousedown', opts)); } catch (e) {}
      try { el.dispatchEvent(new PointerEvent('pointerup', opts)); } catch (e) {}
      try { el.dispatchEvent(new MouseEvent('mouseup', opts)); } catch (e) {}
      try { el.click(); return true; } catch (e) {}
      try { el.dispatchEvent(new MouseEvent('click', opts)); return true; } catch (e) {}
      return false;
    }
    """
    )
    try:
        return bool(await target.evaluate(js_click, nav_id))
    except Exception:
        return False

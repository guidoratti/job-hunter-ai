"""Shared DOM inspection, open Shadow DOM traversal, quiescence waits, and error extraction."""

from __future__ import annotations

import asyncio
import re
import unicodedata
from typing import Any


def normalize_text(text: str | None) -> str:
    """Strip diacritics (NFKD), lowercase, collapse whitespace, and trim decorative arrows."""
    if not text:
        return ""
    decomposed = unicodedata.normalize("NFKD", str(text))
    stripped = "".join(ch for ch in decomposed if not unicodedata.combining(ch))
    collapsed = re.sub(r"\s+", " ", stripped).strip().lower()
    return collapsed.strip(" >›»→↵•·|-:")


# Shared JS helpers injected into evaluate() calls to pierce open Shadow DOM cleanly.
DEEP_DOM_JS_PRELUDE = r"""
const _normText = (s) => {
  if (!s) return '';
  return String(s)
    .normalize('NFKD')
    .replace(/[\u0300-\u036f]/g, '')
    .replace(/\s+/g, ' ')
    .trim()
    .toLowerCase();
};

const _isVisibleEl = (el) => {
  if (!el || el.nodeType !== 1) return false;
  const style = window.getComputedStyle(el);
  if (!style) return false;
  if (style.display === 'none' || style.visibility === 'hidden') return false;
  if (parseFloat(style.opacity || '1') === 0) return false;
  const rect = el.getBoundingClientRect();
  return rect.width > 0 && rect.height > 0;
};

const _deepQueryAll = (root, selector, out = [], seen = new Set()) => {
  if (!root || seen.has(root)) return out;
  seen.add(root);
  try {
    if (root.querySelectorAll) {
      const matched = root.querySelectorAll(selector);
      for (const el of matched) {
        if (!seen.has(el)) {
          seen.add(el);
          out.push(el);
        }
      }
      const all = root.querySelectorAll('*');
      for (const el of all) {
        if (el.shadowRoot) {
          _deepQueryAll(el.shadowRoot, selector, out, seen);
        }
      }
    }
  } catch (e) {}
  return out;
};

const _findLabelInRoots = (rootDoc, id) => {
  if (!id) return null;
  try {
    const direct = rootDoc.querySelector(`label[for="${CSS.escape(id)}"]`);
    if (direct) return direct;
  } catch (e) {}
  return null;
};

const _findVisibleRoot = (rootSelector) => {
  if (!rootSelector) return document;
  // Strip Playwright-only :visible pseudo-selector so standard querySelectorAll never throws
  const cleanSel = String(rootSelector).replace(/:visible\b/gi, '').trim();
  if (!cleanSel) return document;
  try {
    const matches = Array.from(document.querySelectorAll(cleanSel));
    const vis = matches.find(el => _isVisibleEl(el));
    return vis || matches[0] || document;
  } catch (e) {
    return document;
  }
};

const _closestAcrossShadow = (el, selector) => {
  let cur = el;
  while (cur) {
    if (cur.nodeType === 1 && cur.matches && cur.matches(selector)) return cur;
    if (cur.parentElement) {
      cur = cur.parentElement;
    } else if (cur.getRootNode && cur.getRootNode().host) {
      cur = cur.getRootNode().host;
    } else {
      break;
    }
  }
  return null;
};
"""


def get_active_form_targets(page) -> list[Any]:
    """Return [page] plus any non-CAPTCHA/non-ad child frames so embedded wizards are inspected."""
    targets: list[Any] = [page]
    skip_domains = (
        "recaptcha",
        "hcaptcha",
        "turnstile",
        "doubleclick",
        "googletagmanager",
        "googlesyndication",
        "facebook.com/tr",
        "connect.facebook",
        "hotjar",
        "intercom",
        "clarity.ms",
    )
    try:
        for fr in page.frames:
            if fr == page.main_frame:
                continue
            if fr.is_detached():
                continue
            f_url = (fr.url or "").lower()
            if not f_url or f_url.startswith("about:blank") or f_url.startswith("javascript:"):
                continue
            if any(k in f_url for k in skip_domains):
                continue
            targets.append(fr)
    except Exception:
        pass
    return targets


async def wait_for_dom_quiescence(
    target,
    quiet_ms: int = 380,
    max_ms: int = 2600,
) -> None:
    """
    Wait until DOM mutations on `target` settle for `quiet_ms`, bounded by `max_ms`.
    Replaces blind asyncio.sleep() calls with reactive, SPA-friendly settling.
    """
    js_wait = """
    ({ quietMs, maxMs }) => new Promise((resolve) => {
      if (!document || !document.documentElement) {
        setTimeout(resolve, Math.min(quietMs, maxMs));
        return;
      }
      let settled = false;
      let quietTimer = null;
      const done = () => {
        if (settled) return;
        settled = true;
        if (quietTimer) clearTimeout(quietTimer);
        if (maxTimer) clearTimeout(maxTimer);
        try { obs.disconnect(); } catch (e) {}
        resolve();
      };
      const resetQuiet = () => {
        if (quietTimer) clearTimeout(quietTimer);
        quietTimer = setTimeout(done, quietMs);
      };
      const obs = new MutationObserver(() => resetQuiet());
      try {
        obs.observe(document.documentElement, {
          childList: true,
          subtree: true,
          attributes: true,
          attributeFilter: ['disabled', 'aria-disabled', 'aria-invalid', 'class', 'style', 'hidden'],
        });
      } catch (e) {}
      const maxTimer = setTimeout(done, maxMs);
      resetQuiet();
    })
    """
    try:
        await asyncio.wait_for(
            target.evaluate(js_wait, {"quietMs": quiet_ms, "maxMs": max_ms}),
            timeout=(max_ms / 1000.0) + 1.5,
        )
    except Exception:
        await asyncio.sleep(min(0.4, quiet_ms / 1000.0))


async def extract_validation_errors(target, root_selector: str | None = None) -> list[dict[str, str]]:
    """
    Collect active validation error messages across Light DOM + open Shadow DOM:
    - [role="alert"], [aria-live="assertive"], inline error containers
    - [aria-invalid="true"] fields + linked aria-errormessage / aria-describedby
    - Native HTML5 :invalid controls with validationMessage
    Returns list of {"field_id": str, "label": str, "message": str}.
    """
    js_errors = (
        "({ rootSelector }) => {"
        + DEEP_DOM_JS_PRELUDE
        + r"""
      const root = _findVisibleRoot(rootSelector);
      const errors = [];
      const seenMsg = new Set();

      const addErr = (fieldId, label, msg) => {
        const clean = (msg || '').replace(/\s+/g, ' ').trim();
        if (!clean || clean.length < 2 || clean.length > 260) return;
        const key = `${fieldId}|${clean.toLowerCase()}`;
        if (seenMsg.has(key)) return;
        seenMsg.add(key);
        errors.push({ field_id: fieldId || '', label: (label || '').trim(), message: clean });
      };

      // 1. Native invalid inputs or aria-invalid="true"
      const controls = _deepQueryAll(root, 'input, textarea, select, [role="combobox"], [role="radiogroup"]');
      for (const el of controls) {
        if (!_isVisibleEl(el) && el.type !== 'radio') continue;
        const fid = el.getAttribute('data-jh-id') || el.getAttribute('data-jh-radio-group') || el.id || el.name || '';
        const lbl = el.getAttribute('aria-label') || el.getAttribute('placeholder') || el.name || '';
        const ariaInvalid = (el.getAttribute('aria-invalid') || '').toLowerCase() === 'true';

        if (ariaInvalid) {
          let errText = '';
          const errId = el.getAttribute('aria-errormessage') || el.getAttribute('aria-describedby') || '';
          if (errId) {
            for (const tok of errId.split(/\s+/)) {
              if (!tok) continue;
              const node = (el.getRootNode && el.getRootNode().getElementById)
                ? (el.getRootNode().getElementById(tok) || document.getElementById(tok))
                : document.getElementById(tok);
              if (node && _isVisibleEl(node)) {
                errText += ' ' + (node.innerText || node.textContent || '');
              }
            }
          }
          addErr(fid, lbl, errText.trim() || 'Invalid or required field');
        }

        try {
          if (el.validity && !el.validity.valid && el.validationMessage) {
            addErr(fid, lbl, el.validationMessage);
          }
        } catch (e) {}
      }

      // 2. Explicit alert / inline error containers
      const errNodes = _deepQueryAll(
        root,
        '[role="alert"], [aria-live="assertive"], .artdeco-inline-feedback--error, .invalid-feedback, .error-message, .field-error, [data-testid*="error" i], [class*="error-msg" i], [class*="error-text" i], [class*="helper-error" i]'
      );
      for (const node of errNodes) {
        if (!_isVisibleEl(node)) continue;
        const txt = (node.innerText || node.textContent || '').trim();
        if (!txt || txt.length > 260) continue;
        // Ignore generic non-error status banners
        const low = _normText(txt);
        if (/^(loading|carregando|sucesso|success|salvo|saved)/.test(low)) continue;
        // Try to associate with a nearby input
        let nearFid = '';
        let nearLbl = '';
        const grp = _closestAcrossShadow(node, 'fieldset, .form-group, .field, .fb-dash-form-element, [class*="field" i], [class*="input" i]');
        if (grp) {
          const inp = grp.querySelector('input, textarea, select, [role="combobox"]');
          if (inp) {
            nearFid = inp.getAttribute('data-jh-id') || inp.id || inp.name || '';
            nearLbl = inp.getAttribute('aria-label') || inp.getAttribute('placeholder') || inp.name || '';
          }
        }
        addErr(nearFid, nearLbl, txt);
      }

      return errors;
    }
    """
    )
    try:
        return await target.evaluate(js_errors, {"rootSelector": root_selector}) or []
    except Exception:
        return []


async def dismiss_overlays(page) -> bool:
    """Dismiss common cookie banners or non-blocking consent overlays that can intercept clicks."""
    patterns = (
        "aceitar cookies",
        "aceitar todos os cookies",
        "aceitar todos",
        "accept all cookies",
        "accept cookies",
        "accept all",
        "allow all",
        "entendi",
        "got it",
    )
    for pat in patterns:
        try:
            btn = page.locator(f"button:has-text('{pat}'):visible, [role='button']:has-text('{pat}'):visible").first
            if await btn.count() > 0 and await btn.is_visible():
                txt = normalize_text(await btn.inner_text())
                if len(txt) <= 35:
                    await btn.click(timeout=1800)
                    await asyncio.sleep(0.25)
                    return True
        except Exception:
            continue
    return False


async def extract_accessibility_candidates(target, root_selector: str | None = None, limit: int = 40) -> list[dict[str, Any]]:
    """
    Build a compact Accessibility-Tree-like list of visible interactive elements
    (buttons, links, tabs, checkboxes, comboboxes) tagged with `data-jh-nav-id`
    so the Tier-3 LLM fallback can disambiguate tricky screens cheaply.
    """
    js_ax = (
        "({ rootSelector, limit }) => {"
        + DEEP_DOM_JS_PRELUDE
        + r"""
      const root = _findVisibleRoot(rootSelector);
      for (const stale of _deepQueryAll(document, '[data-jh-nav-id]')) {
        try { stale.removeAttribute('data-jh-nav-id'); } catch (e) {}
      }
      const selector = 'button, a[href], [role="button"], [role="tab"], [role="combobox"], [role="checkbox"], [role="radio"], input[type="submit"], input[type="button"], div[tabindex], span[tabindex]';
      const nodes = _deepQueryAll(root, selector);
      const out = [];
      let navIdx = 0;

      for (const el of nodes) {
        if (out.length >= limit) break;
        if (!_isVisibleEl(el)) continue;
        const style = window.getComputedStyle(el);
        if (style.pointerEvents === 'none') continue;

        const role = (el.getAttribute('role') || el.tagName.toLowerCase()).toLowerCase();
        const rawText = (el.innerText || el.value || el.getAttribute('aria-label') || el.getAttribute('title') || '').replace(/\s+/g, ' ').trim();
        if (!rawText || rawText.length > 90) continue;

        const disabled = Boolean(el.disabled) || (el.getAttribute('aria-disabled') || '').toLowerCase() === 'true';
        const inForm = Boolean(_closestAcrossShadow(el, 'form, [role="dialog"], [role="main"], main'));
        const navId = `jh_nav_${navIdx++}`;
        try { el.setAttribute('data-jh-nav-id', navId); } catch (e) {}

        out.push({
          nav_id: navId,
          role,
          name: rawText,
          disabled,
          in_form: inForm,
          type: (el.getAttribute('type') || '').toLowerCase(),
          aria_label: (el.getAttribute('aria-label') || '').trim(),
          data_testid: (el.getAttribute('data-testid') || el.getAttribute('data-automation-id') || '').trim(),
        });
      }
      return out;
    }
    """
    )
    try:
        return await target.evaluate(js_ax, {"rootSelector": root_selector, "limit": limit}) or []
    except Exception:
        return []

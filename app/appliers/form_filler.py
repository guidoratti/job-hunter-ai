"""Shared Playwright DOM form inspector, CV uploader, and Gemini-powered field filler."""

from __future__ import annotations

import asyncio
from pathlib import Path
import re
from typing import Any

from app import database as db
from app.ai_engine import ai_engine
from app.appliers.dom_utils import DEEP_DOM_JS_PRELUDE, get_active_form_targets
from app.appliers.input_dispatcher import (
    dispatch_brazilian_doc,
    dispatch_combobox_option,
    dispatch_radio_or_checkbox,
    dispatch_select_option,
    dispatch_text_value,
)
from app.browser_manager import browser_manager


def format_phone_for_job(raw_phone: str, job: dict[str, Any]) -> str:
    """
    Format candidate phone number cleanly without special characters.
    For Brazilian jobs: strip +55/0055 and all non-digits -> XXYYYYYZZZZ (e.g. 11999990000).
    For international jobs: keep leading '+' if present + digits only.
    """
    phone = (raw_phone or "").strip()
    if not phone:
        return ""
    loc_low = (job.get("location") or "").lower()
    lang_low = (job.get("language") or "").lower()
    is_br = (
        lang_low == "pt"
        or (not job.get("is_international"))
        or any(k in loc_low for k in ("brazil", "brasil", "são paulo", "sao paulo", "- sp", ", sp", "br"))
    )
    if is_br:
        cleaned = re.sub(r"^\s*(?:\+55|0055)[\s\-]*", "", phone)
        digits = re.sub(r"\D", "", cleaned)
        if len(digits) in (12, 13) and digits.startswith("55"):
            digits = digits[2:]
        return digits
    has_plus = phone.startswith("+")
    digits = re.sub(r"\D", "", phone)
    return f"+{digits}" if has_plus and digits else digits


def _parse_currency_numbers(text: str) -> list[float]:
    """Extract numeric currency values from PT/EN strings like 'Entre R$ 9.501,00 e R$ 11.000' or '$8k - $10k'."""
    if not text:
        return []
    nums: list[float] = []
    # Match formatted numbers with optional k/K suffix
    pattern = re.compile(r"(\d{1,3}(?:[.,]\d{3})+(?:[.,]\d{1,2})?|\d+(?:[.,]\d+)?)(\s*[kK]\b)?")
    for m in pattern.finditer(text):
        raw = m.group(1)
        has_k = bool(m.group(2))
        try:
            if has_k:
                val = float(raw.replace(",", ".")) * 1000.0
            elif "." in raw and "," in raw:
                if raw.rfind(",") > raw.rfind("."):
                    # Brazilian/EU format: 1.501,00
                    val = float(raw.replace(".", "").replace(",", "."))
                else:
                    # US format: 1,501.00
                    val = float(raw.replace(",", ""))
            elif "." in raw:
                parts = raw.split(".")
                if len(parts[-1]) == 3 and all(len(p) == 3 for p in parts[1:]):
                    # Thousands separator: 2.500 or 11.000
                    val = float("".join(parts))
                else:
                    val = float(raw)
            elif "," in raw:
                parts = raw.split(",")
                if len(parts[-1]) == 3 and all(len(p) == 3 for p in parts[1:]):
                    # US thousands separator: 2,500
                    val = float("".join(parts))
                else:
                    # Decimal comma: 1500,00
                    val = float(raw.replace(",", "."))
            else:
                val = float(raw)
            nums.append(val)
        except ValueError:
            continue
    return nums


def compute_target_salary(profile: dict[str, Any], job: dict[str, Any] | None = None) -> float | None:
    """
    Compute the salary expectation to enter on a form:
    - If the job has an estimated average salary, use that average, normalized to the candidate's
      salary period, and floored at the candidate's personalized minimum (salary_min) when the
      position's average is lower than the candidate's floor.
    - Otherwise fall back to the midpoint of salary_min / salary_max (or salary_expectation).
    """
    try:
        smin = float(profile.get("salary_min") or 0)
    except (TypeError, ValueError):
        smin = 0.0
    try:
        smax = float(profile.get("salary_max") or 0)
    except (TypeError, ValueError):
        smax = 0.0

    user_period = (profile.get("salary_period") or "monthly").lower()
    if job:
        try:
            job_avg = float(job.get("estimated_salary_avg") or 0)
        except (TypeError, ValueError):
            job_avg = 0.0
        if job_avg > 0:
            job_period = (job.get("estimated_salary_period") or "monthly").lower()
            if user_period == "monthly" and job_period in ("yearly", "annual"):
                job_avg /= 12.0
            elif user_period in ("yearly", "annual") and job_period == "monthly":
                job_avg *= 12.0
            if smin > 0 and job_avg < smin:
                return smin
            return job_avg

    if smin > 0 and smax > 0:
        return (smin + smax) / 2.0
    if smin > 0:
        return smin
    if smax > 0:
        return smax

    exp_text = str(profile.get("salary_expectation") or "")
    nums = [n for n in _parse_currency_numbers(exp_text) if n >= 500]
    if len(nums) >= 2:
        return (min(nums) + max(nums)) / 2.0
    if len(nums) == 1:
        return nums[0]
    return None


def _parse_salary_option_range(opt_text: str) -> tuple[float, float] | None:
    """Parse a salary range option into (low, high) bounds."""
    nums = _parse_currency_numbers(opt_text)
    if not nums:
        return None
    low_txt = opt_text.lower()
    if len(nums) >= 2:
        return (min(nums[0], nums[1]), max(nums[0], nums[1]))
    val = nums[0]
    if any(k in low_txt for k in ("até", "ate ", "up to", "menos de", "below", "under", "fino a", "<")):
        return (0.0, val)
    if any(k in low_txt for k in ("acima", "mais de", "above", "over", "more than", "oltre", "+", ">")):
        return (val, float("inf"))
    return (val, val)


def looks_like_salary_options(options: list[str]) -> bool:
    """Detect whether a list of radio/select options represents salary brackets."""
    if len(options) < 2:
        return False
    currency_hits = 0
    for opt in options:
        low = opt.lower()
        has_currency = any(sym in opt for sym in ("R$", "$", "€", "£")) or any(
            k in low for k in ("brl", "usd", "eur", "reais", "mil")
        )
        nums = _parse_currency_numbers(opt)
        if has_currency and nums:
            currency_hits += 1
        elif len(nums) >= 2 and max(nums) >= 1000:
            currency_hits += 1
    return currency_hits >= 2


def select_salary_option(
    options: list[str],
    profile: dict[str, Any],
    question_label: str = "",
    job: dict[str, Any] | None = None,
) -> str | None:
    """Choose the option whose salary bracket contains (or is closest to) the target salary."""
    target = compute_target_salary(profile, job=job)
    if target is None or target <= 0 or not options:
        return None

    parsed: list[tuple[str, float, float]] = []
    for opt in options:
        rng = _parse_salary_option_range(opt)
        if rng is not None:
            parsed.append((opt, rng[0], rng[1]))
    if not parsed:
        return None

    # Auto-adjust monthly vs annual if the scale clearly differs (e.g. profile monthly 10k vs annual 120k options)
    finite_vals = [v for _, lo, hi in parsed for v in (lo, hi) if v > 0 and v != float("inf")]
    period = (profile.get("salary_period") or "monthly").lower()
    q_low = (question_label or "").lower()
    if finite_vals:
        median_opt = sorted(finite_vals)[len(finite_vals) // 2]
        if period == "monthly" and (any(k in q_low for k in ("annual", "anual", "per year", "ao ano")) or (target < 35000 and median_opt > 50000)):
            target *= 12.0
        elif period in ("yearly", "annual") and (any(k in q_low for k in ("mensal", "monthly", "por mês", "por mes", "clt")) or (target > 50000 and median_opt < 35000)):
            target /= 12.0

    # 1. Prefer exact bracket match (low <= target <= high)
    for opt, lo, hi in parsed:
        if lo <= target <= hi:
            return opt

    # 2. Otherwise pick the closest bracket
    def _dist(lo: float, hi: float) -> float:
        if target < lo:
            return lo - target
        if target > hi:
            return target - hi
        return 0.0

    best_opt = min(parsed, key=lambda item: _dist(item[1], item[2]))[0]
    return best_opt


async def detect_login_or_roadblock(page) -> str | None:
    """Detect common login walls, account creation prompts, or human verification checks."""
    url_low = page.url.lower()
    if any(k in url_low for k in ("/login", "/signin", "/sign-in", "/auth", "/register", "/signup", "login.gupy.io")):
        return "This site requires you to sign in or create an account. Use the browser window (or click 'Auto-fill Saved Login'), then click Resume."

    # Check for visible password input + login/register context
    pwd_count = await page.locator("input[type='password']:visible").count()
    if pwd_count > 0:
        return "A login or account-creation form was detected. Please sign in or create your account in the browser window, then click Resume."

    # Check for CAPTCHA / human verification iframes (never bypass; always let user solve)
    captcha_selectors = (
        "iframe[src*='recaptcha']",
        "iframe[src*='hcaptcha']",
        "iframe[src*='turnstile']",
        "iframe[title*='captcha' i]",
    )
    for sel in captcha_selectors:
        if await page.locator(sel).count() > 0:
            return "A human verification (CAPTCHA) check is shown. Please complete it in the browser window, then click Resume."

    return None


async def _detect_page_language(page, job: dict[str, Any]) -> str:
    """Prefer job['language'], but verify against obvious Portuguese/English cues on the live ATS form."""
    base_lang = (job.get("language") or "pt").lower()
    try:
        snippet = await page.evaluate("() => (document.body?.innerText || '').slice(0, 2500).toLowerCase()")
        pt_hits = sum(
            1
            for k in (
                "anexar currículo",
                "currículo",
                "nome completo",
                "celular com ddd",
                "pretensão salarial",
                "continuar inscrição",
                "candidatar-se",
                "português",
            )
            if k in snippet
        )
        en_hits = sum(
            1
            for k in (
                "upload resume",
                "attach resume",
                "full name",
                "salary expectation",
                "submit application",
                "work authorization",
            )
            if k in snippet
        )
        if pt_hits >= 2 and pt_hits > en_hits:
            return "pt"
        if en_hits >= 2 and en_hits > pt_hits:
            return "en"
    except Exception:
        pass
    return base_lang


# get_active_form_targets is imported from app.appliers.dom_utils for backwards compatibility.


async def upload_matching_resume(page, job: dict[str, Any], container=None) -> bool:
    """Upload the candidate's resume matching the job/page language (pt/en/it) into any file input or dropzone."""
    target_lang = await _detect_page_language(page, job)
    resume = await db.get_resume_for_language(target_lang)
    if not resume:
        return False
    resume_path = Path(resume["stored_path"])
    if not resume_path.exists():
        return False

    scopes = [container] if container is not None else get_active_form_targets(page)

    # 1. Direct <input type="file"> (works even when visually hidden inside custom buttons like '+ Anexar currículo')
    for scope in scopes:
        try:
            file_inputs = scope.locator("input[type='file']")
            count = await file_inputs.count()
            for i in range(count):
                inp = file_inputs.nth(i)
                try:
                    accept = (await inp.get_attribute("accept") or "").lower()
                    if "image" in accept and "pdf" not in accept and "doc" not in accept:
                        continue
                    await inp.set_input_files(str(resume_path))
                    await asyncio.sleep(0.8)
                    await browser_manager.log(
                        f"📎 Uploaded resume '{resume['filename']}' ({resume['language'].upper()})",
                        job_id=job.get("id"),
                    )
                    return True
                except Exception:
                    continue
        except Exception:
            continue

    # 2. Fallback for React/Vue dropzones that trigger a file chooser on click (e.g., InHire '+ Anexar currículo', Quickin)
    upload_btn_texts = (
        "anexar currículo",
        "anexar curriculo",
        "escolher arquivo",
        "selecionar arquivo",
        "enviar currículo",
        "enviar curriculo",
        "carregar currículo",
        "carregar curriculo",
        "upload resume",
        "upload cv",
        "choose file",
        "attach resume",
        "carica cv",
    )
    for scope in scopes:
        for txt in upload_btn_texts:
            try:
                btn = scope.locator(
                    f"button:has-text('{txt}'), label:has-text('{txt}'), [role='button']:has-text('{txt}'), "
                    f"a:has-text('{txt}'), div:has-text('{txt}'), span:has-text('{txt}')"
                ).last
                if await btn.count() == 0:
                    continue
                if not await btn.is_visible():
                    continue
                await btn.scroll_into_view_if_needed(timeout=3000)
                async with page.expect_file_chooser(timeout=4000) as fc_info:
                    try:
                        await btn.click(timeout=3000)
                    except Exception:
                        await btn.evaluate("n => n.click()")
                fc = await fc_info.value
                await fc.set_files(str(resume_path))
                await asyncio.sleep(0.8)
                await browser_manager.log(
                    f"📎 Uploaded resume via file chooser: '{resume['filename']}' ({resume['language'].upper()})",
                    job_id=job.get("id"),
                )
                return True
            except Exception:
                continue
    return False


async def fill_visible_form_fields(
    page,
    job: dict[str, Any],
    container=None,
    *,
    validation_errors: list[dict[str, str]] | None = None,
    refill_errored: bool = False,
) -> tuple[int, list[str]]:
    """
    Inspect visible empty (or validation-errored) form fields inside `container` (or whole `page`),
    piercing open Shadow DOM and detecting custom ARIA comboboxes/radiogroups.
    Uses framework-safe event dispatching (focus -> input -> change -> blur).
    Returns (filled_count, list_of_field_labels_needing_human_input).
    """
    scope = container if container is not None else page
    errored_ids = [e.get("field_id", "") for e in (validation_errors or []) if e.get("field_id")]
    errored_labels = [e.get("label", "").lower() for e in (validation_errors or []) if e.get("label")]

    # Extract form fields via JS across Light DOM + open Shadow DOM
    js_extract = (
        "({ root, refillErrored, erroredIds, erroredLabels }) => {"
        + DEEP_DOM_JS_PRELUDE
        + r"""
      const container = root || document;
      for (const stale of _deepQueryAll(container, '[data-jh-id], [data-jh-radio-group]')) {
        if (!_isVisibleEl(stale)) {
          try {
            stale.removeAttribute('data-jh-id');
            stale.removeAttribute('data-jh-radio-group');
            stale.removeAttribute('data-jh-radio-opt');
          } catch (e) {}
        }
      }
      const fields = [];
      const seen = new Set();
      const errIdSet = new Set(erroredIds || []);
      const errLblSet = new Set(erroredLabels || []);

      function isFieldErrored(el, lbl) {
        if (!refillErrored) return false;
        const fid = el.getAttribute('data-jh-id') || el.id || el.name || '';
        if (fid && errIdSet.has(fid)) return true;
        if ((el.getAttribute('aria-invalid') || '').toLowerCase() === 'true') return true;
        try { if (el.validity && !el.validity.valid) return true; } catch (e) {}
        const low = (lbl || '').toLowerCase();
        if (low && errLblSet.has(low)) return true;
        return false;
      }

      function getLabel(el) {
        const isGeneric = (t) => !t || /^(digite sua resposta|type your answer|escreva aqui|sua resposta|your answer|resposta|answer|dd\/mm\/aaaa|mm\/dd\/yyyy|000\.000\.000-00|\+55|selecione|select)$/i.test(t.trim());
        const rootNode = (el.getRootNode && el.getRootNode()) || document;
        if (el.id) {
          const lbl = _findLabelInRoots(rootNode, el.id) || _findLabelInRoots(document, el.id);
          if (lbl && !isGeneric(lbl.innerText)) return lbl.innerText.trim();
        }
        const parentLabel = _closestAcrossShadow(el, 'label');
        if (parentLabel && !isGeneric(parentLabel.innerText)) return parentLabel.innerText.trim();
        const labelledBy = (el.getAttribute('aria-labelledby') || '').trim();
        if (labelledBy) {
          const parts = labelledBy.split(/\s+/).map(id => {
            const n = (rootNode.getElementById && rootNode.getElementById(id)) || document.getElementById(id);
            return n ? (n.innerText || n.textContent || '').trim() : '';
          }).filter(Boolean);
          if (parts.length && !isGeneric(parts.join(' '))) return parts.join(' ');
        }
        const directAria = (el.getAttribute('aria-label') || '').trim();
        if (directAria && !isGeneric(directAria)) return directAria;
        const group = _closestAcrossShadow(el, 'fieldset, .fb-dash-form-element, .form-group, .field, .v-input, .el-form-item');
        if (group) {
          const legend = group.querySelector('legend, label, .fb-dash-form-element__label, span[aria-hidden="true"]');
          if (legend && !isGeneric(legend.innerText)) return legend.innerText.trim();
        }
        let p = el.parentElement;
        for (let depth = 0; depth < 6 && p && p !== document.body; depth++) {
          const lbl = p.querySelector(':scope > label, :scope > div > label, :scope > span > label');
          if (lbl && !isGeneric(lbl.innerText)) return lbl.innerText.trim();
          const headings = p.querySelectorAll('legend, h1, h2, h3, h4, p, [class*="question" i], [class*="title" i], [data-qa*="question" i]');
          for (const h of headings) {
            if (h.contains(el)) continue;
            const txt = (h.innerText || '').trim();
            if (txt && txt.length >= 2 && txt.length <= 260 && !isGeneric(txt)) {
              return txt;
            }
          }
          const prev = p.previousElementSibling;
          if (prev && !prev.contains(el)) {
            const ptxt = (prev.innerText || '').trim();
            if (ptxt && ptxt.length >= 2 && ptxt.length <= 260 && !isGeneric(ptxt)) {
              return ptxt;
            }
          }
          p = p.parentElement;
        }
        const fallback = el.getAttribute('placeholder') || el.name || '';
        return fallback.trim();
      }

      function getRadioOptionLabel(el) {
        const rootNode = (el.getRootNode && el.getRootNode()) || document;
        if (el.id) {
          const lbl = _findLabelInRoots(rootNode, el.id) || _findLabelInRoots(document, el.id);
          if (lbl && lbl.innerText.trim()) return lbl.innerText.trim();
        }
        const parentLabel = _closestAcrossShadow(el, 'label');
        if (parentLabel && parentLabel.innerText.trim()) return parentLabel.innerText.trim();
        if (el.parentElement && el.parentElement.innerText && el.parentElement.innerText.trim().length < 140) {
          return el.parentElement.innerText.trim();
        }
        return (el.getAttribute('aria-label') || el.value || '').trim();
      }

      function getRadioGroupLabel(radios, fallback) {
        const first = radios[0];
        const optionSet = new Set(radios.map(r => getRadioOptionLabel(r).toLowerCase()));
        let node = _closestAcrossShadow(first, 'fieldset, [role="radiogroup"], .fb-dash-form-element, .form-group') || first.parentElement;
        for (let depth = 0; depth < 5 && node && node !== document.body; depth++) {
          const candidates = node.querySelectorAll('legend, h1, h2, h3, h4, p, [class*="question" i], [class*="title" i], [class*="label" i]');
          for (const c of candidates) {
            if (c.querySelector('input[type="radio"]')) continue;
            const txt = (c.innerText || '').trim();
            if (txt && txt.length >= 4 && txt.length <= 260 && !optionSet.has(txt.toLowerCase())) {
              return txt;
            }
          }
          let prev = node.previousElementSibling;
          if (prev) {
            const txt = (prev.innerText || '').trim();
            if (txt && txt.length >= 4 && txt.length <= 260 && !optionSet.has(txt.toLowerCase())) {
              return txt;
            }
          }
          node = node.parentElement;
        }
        return fallback;
      }

      const elements = _deepQueryAll(container, 'input, textarea, select');
      let idx = 0;
      for (const el of elements) {
        const type = (el.type || el.tagName).toLowerCase();
        if (el.disabled) continue;
        if (['hidden', 'submit', 'button', 'file', 'password', 'image', 'reset', 'search'].includes(type)) continue;

        const isVis = _isVisibleEl(el);
        if (!isVis && type !== 'radio') continue;

        // Skip inputs that are part of an ARIA combobox (handled below as 'combobox')
        if ((el.getAttribute('role') || '').toLowerCase() === 'combobox') continue;

        const key = el.name || el.id || `auto_field_${idx}`;
        if (type === 'radio') {
          if (seen.has(key)) continue;
          const rootNode = (el.getRootNode && el.getRootNode()) || container;
          const radios = el.name
            ? Array.from(rootNode.querySelectorAll(`input[type="radio"][name="${CSS.escape(el.name)}"]`))
            : [el];
          const anyVisible = radios.some(r => {
            if (_isVisibleEl(r)) return true;
            const lbl = (r.id && _findLabelInRoots(rootNode, r.id)) || _closestAcrossShadow(r, 'label') || r.parentElement;
            return _isVisibleEl(lbl);
          });
          if (!anyVisible) continue;
          seen.add(key);
          const alreadyChecked = radios.some(r => r.checked);
          if (alreadyChecked) continue;
          const fid = `jh_${idx}`;
          const options = [];
          radios.forEach((r, rIdx) => {
            r.setAttribute('data-jh-radio-group', fid);
            r.setAttribute('data-jh-radio-opt', String(rIdx));
            options.push(getRadioOptionLabel(r) || r.value || `Option ${rIdx + 1}`);
          });
          const label = getRadioGroupLabel(radios, el.name || '');
          el.setAttribute('data-jh-id', fid);
          fields.push({ id: fid, radio_name: el.name, label, type: 'radio', options, required: el.required || true });
          idx++;
          continue;
        }

        if (el.tagName === 'SELECT') {
          const currentVal = el.value;
          const options = Array.from(el.options).map(o => o.text.trim()).filter(t => t && !/^(select|selecione|escolha|seleziona|--)/i.test(t));
          const lblTxt = getLabel(el);
          const selText = el.options[el.selectedIndex]?.text?.trim() || '';
          const alreadyChosen = currentVal && !/^(select|selecione|escolha|seleziona|--|)$/i.test(selText);
          if (alreadyChosen && !isFieldErrored(el, lblTxt)) continue;
          el.setAttribute('data-jh-id', `jh_${idx}`);
          fields.push({ id: `jh_${idx}`, label: lblTxt, type: 'select', options, required: el.required });
          idx++;
          continue;
        }

        if (type === 'checkbox') {
          if (el.checked) continue;
          el.setAttribute('data-jh-id', `jh_${idx}`);
          fields.push({ id: `jh_${idx}`, label: getLabel(el), type: 'checkbox', options: [], required: el.required });
          idx++;
          continue;
        }

        // Text / email / tel / number / date / textarea
        const curVal = (el.value || '').trim();
        const labelTxt = getLabel(el);
        const lowLabel = labelTxt.toLowerCase();
        const isPhoneField = (
          type === 'tel' ||
          /phone|telefone|celular|whatsapp|ddd|telefono/i.test(lowLabel + ' ' + (el.name || '') + ' ' + (typeof el.className === 'string' ? el.className : ''))
        );
        const isPrefixOnlyPhone = isPhoneField && /^\+?\d{1,3}$/.test(curVal);
        const errored = isFieldErrored(el, labelTxt);
        if (curVal.length > 0 && !isPrefixOnlyPhone && !errored) continue;
        el.setAttribute('data-jh-id', `jh_${idx}`);
        fields.push({
          id: `jh_${idx}`,
          label: labelTxt,
          type: el.tagName === 'TEXTAREA' ? 'textarea' : (type === 'number' ? 'number' : (type === 'date' ? 'date' : 'text')),
          input_type: type,
          existing_prefix: isPrefixOnlyPhone ? curVal : '',
          is_phone: isPhoneField,
          errored,
          options: [],
          required: el.required || el.getAttribute('aria-required') === 'true' || labelTxt.includes('*'),
        });
        idx++;
      }

      // Support custom ARIA radiogroups (React/MUI/Gupy without native <input type="radio">)
      const ariaGroups = _deepQueryAll(container, '[role="radiogroup"]');
      for (const grp of ariaGroups) {
        if (grp.querySelector('input[type="radio"]')) continue;
        const items = Array.from(grp.querySelectorAll('[role="radio"]'));
        if (!items.length) continue;
        if (items.some(it => it.getAttribute('aria-checked') === 'true')) continue;
        const fid = `jh_${idx}`;
        const options = [];
        items.forEach((it, rIdx) => {
          it.setAttribute('data-jh-radio-group', fid);
          it.setAttribute('data-jh-radio-opt', String(rIdx));
          options.push((it.innerText || it.getAttribute('aria-label') || '').trim() || `Option ${rIdx + 1}`);
        });
        const label = grp.getAttribute('aria-label') || getRadioGroupLabel(items, '');
        fields.push({ id: fid, radio_name: '', label, type: 'radio', options, is_aria_radio: true, required: true });
        idx++;
      }

      // Support custom JS/React/MUI/Workday comboboxes & dropdowns ([role="combobox"], [aria-haspopup="listbox"])
      const combos = _deepQueryAll(container, '[role="combobox"], [aria-haspopup="listbox"]');
      for (const cb of combos) {
        if (cb.disabled || !_isVisibleEl(cb)) continue;
        if (cb.tagName === 'SELECT') continue;
        const lblTxt = getLabel(cb);
        const curText = (cb.value || cb.innerText || '').trim();
        const isPlaceholder = !curText || /^(select|selecione|escolha|seleziona|choose|--|nenhum)/i.test(curText);
        if (!isPlaceholder && !isFieldErrored(cb, lblTxt)) continue;
        const fid = `jh_${idx}`;
        cb.setAttribute('data-jh-id', fid);
        // Grab inline options if listbox is already mounted via aria-controls
        const options = [];
        const listId = cb.getAttribute('aria-controls') || cb.getAttribute('aria-owns') || '';
        if (listId) {
          const lb = ((cb.getRootNode && cb.getRootNode().getElementById) && cb.getRootNode().getElementById(listId)) || document.getElementById(listId);
          if (lb) {
            for (const o of lb.querySelectorAll('[role="option"], li')) {
              const ot = (o.innerText || o.textContent || '').trim();
              if (ot) options.push(ot);
            }
          }
        }
        fields.push({
          id: fid,
          label: lblTxt,
          type: 'combobox',
          options: options.slice(0, 40),
          required: cb.required || cb.getAttribute('aria-required') === 'true' || lblTxt.includes('*'),
        });
        idx++;
      }

      return fields;
    }
    """
    )

    try:
        if container is not None:
            handle = await container.element_handle()
            extracted = await page.evaluate(
                js_extract,
                {
                    "root": handle,
                    "refillErrored": refill_errored,
                    "erroredIds": errored_ids,
                    "erroredLabels": errored_labels,
                },
            )
        else:
            extracted = await page.evaluate(
                js_extract,
                {
                    "root": None,
                    "refillErrored": refill_errored,
                    "erroredIds": errored_ids,
                    "erroredLabels": errored_labels,
                },
            )
    except Exception:
        return 0, []

    if not extracted:
        return 0, []

    # Pre-fill standard profile fields, referral source ("LinkedIn"), BR national phone,
    # and on-demand Cover Letter / T-Letter ONLY when the form actually asks for one.
    profile = await db.get_profile()
    formatted_phone = format_phone_for_job(profile.get("phone", ""), job)
    remaining_for_ai: list[dict[str, Any]] = []
    direct_answers: dict[str, Any] = {}

    heard_about_keywords = (
        "where did you hear",
        "how did you hear",
        "heard about",
        "referral source",
        "source of application",
        "onde soube",
        "como ficou sabendo",
        "como soube",
        "onde encontrou",
        "onde viu",
        "como nos conheceu",
        "come hai saputo",
        "come ci hai conosciuto",
    )
    cover_letter_keywords = (
        "cover letter",
        "carta de apresentação",
        "carta de apresentacao",
        "lettera di presentazione",
        "motivation letter",
        "apresente-se",
        "why do you want",
    )
    salary_keywords = (
        "pretensão",
        "pretensao",
        "remuneração",
        "remuneracao",
        "salário",
        "salario",
        "faixa salarial",
        "salary",
        "compensation",
        "pay expectation",
        "expected pay",
        "retribuzione",
        "ral",
    )
    target_salary = compute_target_salary(profile, job=job)
    dob_raw = (profile.get("date_of_birth") or "").strip()
    cpf_digits = re.sub(r"\D", "", profile.get("cpf") or "")
    rg_clean = re.sub(r"[^0-9A-Za-z]", "", profile.get("rg") or "")
    cnpj_raw = (profile.get("cnpj") or "").strip()
    addr_street = (profile.get("address_street") or "").strip()
    addr_number = (profile.get("address_number") or "").strip()
    gender_val = (profile.get("gender") or "").strip()
    ethnicity_val = (profile.get("ethnicity") or "").strip()
    accessibility_val = (profile.get("accessibility") or "").strip()
    veteran_val = (profile.get("veteran_status") or "").strip()
    public_office_val = (profile.get("public_office") or "").strip()

    def _match_option(opts_list: list[str], candidates: tuple[str, ...]) -> str | None:
        for cand in candidates:
            c_low = cand.lower()
            for o in opts_list:
                if c_low in o.lower():
                    return o
        return None

    def _format_dob_for_field(raw_dob: str, ftype: str) -> str:
        if not raw_dob:
            return ""
        if ftype == "date":
            # Convert DD/MM/YYYY -> YYYY-MM-DD for native <input type="date">
            m = re.match(r"^(\d{2})[/\-](\d{2})[/\-](\d{4})$", raw_dob)
            if m:
                return f"{m.group(3)}-{m.group(2)}-{m.group(1)}"
        return raw_dob

    for f in extracted:
        lbl = (f.get("label") or "").lower()
        ftype = f.get("type")
        opts = f.get("options") or []

        # Rule: Match salary range options (radio/select) or text/number inputs to position avg (floored at user's min)
        is_salary_q = any(k in lbl for k in salary_keywords) or (ftype in ("radio", "select") and looks_like_salary_options(opts))
        if is_salary_q and target_salary is not None:
            if ftype in ("radio", "select") and opts:
                best_salary_opt = select_salary_option(opts, profile, f.get("label") or "", job=job)
                if best_salary_opt:
                    direct_answers[f["id"]] = best_salary_opt
                    await browser_manager.log(
                        f"💰 Matched target salary ({target_salary:,.0f}) → selected '{best_salary_opt}'",
                        job_id=job.get("id"),
                    )
                    continue
            elif ftype in ("text", "number"):
                direct_answers[f["id"]] = str(int(round(target_salary)))
                await browser_manager.log(
                    f"💰 Filled target salary expectation: {int(round(target_salary))}",
                    job_id=job.get("id"),
                )
                continue

        # Rule: Always signal "LinkedIn" when asked where candidate heard about the position
        if any(k in lbl for k in heard_about_keywords):
            if ftype in ("select", "radio") and opts:
                li_opt = next((o for o in opts if "linkedin" in o.lower()), None)
                if li_opt:
                    direct_answers[f["id"]] = li_opt
                    continue
            elif ftype in ("text", "textarea"):
                direct_answers[f["id"]] = "LinkedIn"
                continue

        # Rule: Auto-check standard privacy/terms/consent checkboxes
        if ftype == "checkbox" and any(
            k in lbl for k in ("concordo", "aceito", "de acordo", "política de privacidade", "politica de privacidade", "termos", "lgpd", "privacy", "terms", "agree", "consent")
        ):
            direct_answers[f["id"]] = True
            continue

        # Rules: Diversity / EEO / Accessibility / Veteran / Public Office (select, radio, or text)
        if gender_val and any(k in lbl for k in ("gender", "gênero", "genero", "sexo", "identidade de gênero", "identidade de genero")):
            g_low = gender_val.lower()
            if ftype in ("select", "radio") and opts:
                cands = (
                    ("masculino", "homem", "male", "man")
                    if g_low == "male"
                    else ("feminino", "mulher", "female", "woman")
                    if g_low == "female"
                    else ("outro", "other", "não binário", "non-binary")
                )
                matched = _match_option(opts, cands)
                if matched:
                    direct_answers[f["id"]] = matched
                    continue
            elif ftype in ("text", "textarea"):
                direct_answers[f["id"]] = gender_val
                continue

        if ethnicity_val and any(k in lbl for k in ("ethnicity", "race", "raça", "raca", "cor/raça", "cor ou raça", "etnia")):
            if ftype in ("select", "radio") and opts:
                tokens = tuple(t.strip() for t in re.split(r"[/,;]+", ethnicity_val) if t.strip())
                matched = _match_option(opts, tokens)
                if matched:
                    direct_answers[f["id"]] = matched
                    continue
            elif ftype in ("text", "textarea"):
                direct_answers[f["id"]] = ethnicity_val
                continue

        if accessibility_val and any(k in lbl for k in ("pcd", "deficiência", "deficiencia", "disability", "accessibility", "acessibilidade", "handicap")):
            a_low = accessibility_val.lower()
            is_none = any(k in a_low for k in ("none", "no disability", "nenhum", "não", "nao"))
            if ftype in ("select", "radio") and opts:
                cands = (
                    ("não", "nao", "no", "nenhum", "none", "i do not have", "sem deficiência")
                    if is_none
                    else tuple(t.strip() for t in re.split(r"[/,;]+", accessibility_val) if t.strip()) + ("sim", "yes")
                )
                matched = _match_option(opts, cands)
                if matched:
                    direct_answers[f["id"]] = matched
                    continue
            elif ftype in ("text", "textarea"):
                direct_answers[f["id"]] = "Não" if is_none and (job.get("language") == "pt") else accessibility_val
                continue

        if veteran_val and any(k in lbl for k in ("veteran", "veterano", "military", "serviço militar", "servico militar", "forças armadas")):
            v_low = veteran_val.lower()
            is_vet = "veteran" in v_low and "never" not in v_low and "not" not in v_low
            if ftype in ("select", "radio") and opts:
                cands = (
                    ("i am a", "yes", "sim", "veteran", "veterano")
                    if is_vet
                    else ("not a protected veteran", "not a veteran", "never served", "no", "não", "nao")
                )
                matched = _match_option(opts, cands)
                if matched:
                    direct_answers[f["id"]] = matched
                    continue
            elif ftype in ("text", "textarea"):
                direct_answers[f["id"]] = veteran_val
                continue

        if public_office_val and any(k in lbl for k in ("public office", "cargo público", "cargo publico", "agente público", "agente publico", "government official", "politically exposed", "pessoa politicamente exposta")):
            is_yes = public_office_val.lower() in ("yes", "sim")
            if ftype in ("select", "radio") and opts:
                cands = ("sim", "yes") if is_yes else ("não", "nao", "no")
                matched = _match_option(opts, cands)
                if matched:
                    direct_answers[f["id"]] = matched
                    continue
            elif ftype in ("text", "textarea"):
                direct_answers[f["id"]] = ("Sim" if is_yes else "Não") if (job.get("language") == "pt") else public_office_val
                continue

        if ftype in ("text", "textarea", "number", "date"):
            if f.get("is_phone") or any(k in lbl for k in ("phone", "telefone", "celular", "whatsapp", "ddd", "telefono")):
                if formatted_phone:
                    direct_answers[f["id"]] = formatted_phone
                    continue
            if any(k in lbl for k in ("data de nascimento", "nascimento", "birth date", "date of birth", "birthday", "dob", "data di nascita")):
                if dob_raw:
                    direct_answers[f["id"]] = _format_dob_for_field(dob_raw, ftype)
                    continue
            if "cnpj" in lbl:
                direct_answers[f["id"]] = cnpj_raw if cnpj_raw else "N/A"
                continue
            if re.search(r"\bcpf\b", lbl):
                if cpf_digits:
                    f["doc_kind"] = "cpf"
                    direct_answers[f["id"]] = cpf_digits
                    continue
            if re.search(r"\brg\b", lbl) or any(k in lbl for k in ("registro geral", "documento de identidade")):
                if rg_clean:
                    f["doc_kind"] = "rg"
                    direct_answers[f["id"]] = rg_clean
                    continue
            if any(k in lbl for k in ("first name", "primeiro nome", "nome proprio")) and "last" not in lbl:
                direct_answers[f["id"]] = (profile.get("full_name") or "").split()[0] if profile.get("full_name") else ""
                continue
            if any(k in lbl for k in ("last name", "sobrenome", "cognome")):
                parts = (profile.get("full_name") or "").split()
                direct_answers[f["id"]] = " ".join(parts[1:]) if len(parts) > 1 else ""
                continue
            if any(k in lbl for k in ("full name", "nome completo", "nome e cognome")):
                direct_answers[f["id"]] = profile.get("full_name", "")
                continue
            if "email" in lbl or "e-mail" in lbl:
                direct_answers[f["id"]] = profile.get("email", "")
                continue
            if "linkedin" in lbl:
                direct_answers[f["id"]] = profile.get("linkedin_url", "")
                continue
            if addr_number and any(k in lbl for k in ("número", "numero", "house number", "street number", "address number", "nº")) and not any(k in lbl for k in ("telefone", "celular", "phone", "whatsapp", "cpf", "cnpj", "rg")):
                direct_answers[f["id"]] = addr_number
                continue
            if addr_street and any(k in lbl for k in ("street", "logradouro", "rua", "endereço", "endereco", "address")) and not any(k in lbl for k in ("email", "e-mail", "linkedin", "url", "web", "number", "número", "numero")):
                direct_answers[f["id"]] = addr_street
                continue
            if any(k in lbl for k in ("cidade", "city", "localidade")) and profile.get("city"):
                direct_answers[f["id"]] = profile.get("city", "")
                continue
            if any(k in lbl for k in ("estado", "state", "uf")) and "civil" not in lbl and profile.get("state"):
                direct_answers[f["id"]] = profile.get("state", "")
                continue
            if any(k in lbl for k in ("país", "pais", "country")) and profile.get("country"):
                direct_answers[f["id"]] = profile.get("country", "")
                continue
            if ftype == "textarea" and any(k in lbl for k in cover_letter_keywords):
                letter = job.get("generated_cover_letter") or job.get("generated_t_letter")
                if not letter:
                    try:
                        await browser_manager.log(
                            f"✍️ Application form demanded a Cover Letter — Writer Agent drafting first-person letter (≤850 chars, {(job.get('language') or 'pt').upper()})...",
                            job_id=job.get("id"),
                        )
                        c_text = await ai_engine.generate_single_letter(job, letter_type="cover_letter", regenerate=False)
                        if job.get("id"):
                            await db.update_job(job["id"], generated_cover_letter=c_text)
                        job["generated_cover_letter"] = c_text
                        letter = c_text
                    except Exception as exc:
                        await browser_manager.log(f"On-demand letter generation failed: {exc}", level="warning", job_id=job.get("id"))
                if letter:
                    direct_answers[f["id"]] = letter
                    # Mark that a letter was inserted so the applier ALWAYS pauses for user approval before submit
                    job["_letter_requires_approval"] = True
                    continue
        if ftype == "combobox":
            if any(k in lbl for k in heard_about_keywords):
                direct_answers[f["id"]] = "LinkedIn"
                continue
            if any(k in lbl for k in ("país", "pais", "country")) and profile.get("country"):
                direct_answers[f["id"]] = profile.get("country", "")
                continue
            if any(k in lbl for k in ("estado", "state", "uf")) and "civil" not in lbl and profile.get("state"):
                direct_answers[f["id"]] = profile.get("state", "")
                continue
            if any(k in lbl for k in ("cidade", "city", "localidade")) and profile.get("city"):
                direct_answers[f["id"]] = profile.get("city", "")
                continue
            if gender_val and any(k in lbl for k in ("gender", "gênero", "genero", "sexo")):
                direct_answers[f["id"]] = gender_val
                continue
            if accessibility_val and any(k in lbl for k in ("pcd", "deficiência", "deficiencia", "disability", "accessibility")):
                direct_answers[f["id"]] = accessibility_val
                continue

        remaining_for_ai.append(f)

    needs_human_ids: set[str] = set()
    ai_answers: dict[str, Any] = {}
    if remaining_for_ai:
        ai_result = await ai_engine.answer_form_questions(
            job,
            remaining_for_ai,
            validation_errors=validation_errors,
        )
        ai_answers = ai_result.get("answers", {})
        needs_human_ids = set(ai_result.get("needs_human", []))

    all_answers = {**direct_answers, **ai_answers}
    field_by_id = {f["id"]: f for f in extracted}

    # For unavailable non-sensitive text fields (e.g. CNPJ, portfolio, referral name), fill "N/A" instead of stalling
    sensitive_missing_keywords = ("cpf", "rg", "passaporte", "passport", "data de nascimento", "birth date", "date of birth")
    for fid in list(needs_human_ids):
        meta = field_by_id.get(fid)
        if not meta:
            continue
        if meta.get("type") in ("text", "textarea"):
            mlbl = (meta.get("label") or "").lower()
            if not any(sk in mlbl for sk in sensitive_missing_keywords):
                all_answers[fid] = "N/A"
                needs_human_ids.discard(fid)

    filled_count = 0
    for fid, val in all_answers.items():
        if val is None or val == "":
            continue
        meta = field_by_id.get(fid)
        if not meta:
            continue
        ftype = meta["type"]
        try:
            if ftype in ("radio", "checkbox"):
                if await dispatch_radio_or_checkbox(scope, page, meta, val):
                    filled_count += 1
            elif ftype == "select":
                sel = scope.locator(f"[data-jh-id='{fid}']").first
                if await dispatch_select_option(sel, str(val)):
                    filled_count += 1
            elif ftype == "combobox":
                cb = scope.locator(f"[data-jh-id='{fid}']").first
                if await dispatch_combobox_option(scope, cb, str(val)):
                    filled_count += 1
            else:
                el = scope.locator(f"[data-jh-id='{fid}']").first
                val_str = str(val)
                doc_kind = meta.get("doc_kind")
                existing_prefix = (meta.get("existing_prefix") or "").strip()
                if doc_kind in ("cpf", "rg"):
                    await dispatch_brazilian_doc(el, val_str, doc_kind)
                else:
                    await dispatch_text_value(el, val_str, existing_prefix=existing_prefix)
                filled_count += 1
        except Exception:
            if meta.get("required"):
                needs_human_ids.add(fid)

    return filled_count, [field_by_id[fid]["label"] or fid for fid in needs_human_ids if fid in field_by_id]


async def _fill_brazilian_doc_field(el, raw_val: str, doc_kind: str) -> None:
    """Backwards-compatible wrapper around input_dispatcher.dispatch_brazilian_doc."""
    await dispatch_brazilian_doc(el, raw_val, doc_kind)


async def try_click_agreement_choices(target, job_id: int | None = None) -> bool:
    """
    Click single-choice agreement/consent option cards in Typeform/InHire/Gupy wizards
    (e.g. 'Combinado, estou de acordo.', 'Concordo', 'I agree').
    Returns True if a choice was clicked.
    """
    agreement_patterns = (
        "combinado, estou de acordo",
        "estou de acordo",
        "sim, estou de acordo",
        "li e concordo",
        "concordo com os termos",
        "concordo",
        "aceito",
        "ciente",
        "i agree",
        "agree",
        "i accept",
    )
    for pat in agreement_patterns:
        try:
            loc = target.locator(
                f"button:has-text('{pat}'), [role='radio']:has-text('{pat}'), "
                f"[role='option']:has-text('{pat}'), [role='button']:has-text('{pat}'), "
                f"label:has-text('{pat}'), li:has-text('{pat}'), div[tabindex]:has-text('{pat}')"
            )
            cnt = await loc.count()
            for idx in range(min(cnt, 5)):
                el = loc.nth(idx)
                try:
                    if not await el.is_visible():
                        continue
                    txt = (await el.inner_text()).strip()
                    if not txt or len(txt) > 90:
                        continue
                    # Skip if already selected/checked
                    aria_checked = (await el.get_attribute("aria-checked") or "").lower()
                    aria_pressed = (await el.get_attribute("aria-pressed") or "").lower()
                    aria_selected = (await el.get_attribute("aria-selected") or "").lower()
                    data_selected = (await el.get_attribute("data-selected") or "").lower()
                    if "true" in (aria_checked, aria_pressed, aria_selected, data_selected):
                        return False
                    await el.scroll_into_view_if_needed(timeout=2000)
                    await el.click(timeout=3000)
                    await asyncio.sleep(0.5)
                    await browser_manager.log(f"✅ Selected agreement option: '{txt}'", job_id=job_id)
                    return True
                except Exception:
                    continue
        except Exception:
            continue
    return False


async def try_click_wizard_button(
    target,
    allow_submit: bool = False,
    job_id: int | None = None,
) -> str:
    """
    Locate and click the next step button in a multi-step ATS/questionnaire wizard.
    Returns:
      - 'advanced' if an intermediate button (Continuar inscrição, Iniciar, OK, Próximo, Avançar, Next...) was clicked
      - 'submitted' if a final submit button (Enviar, Finalizar candidatura, Submit...) was clicked
      - 'needs_submit_approval' if a final submit button is visible and enabled, but allow_submit=False
      - 'none' if no clickable wizard button was found
    """
    advance_patterns = (
        "continuar inscrição",
        "continuar inscricao",
        "continuar candidatura",
        "iniciar",
        "começar",
        "comecar",
        "start",
        "begin",
        "salvar e continuar",
        "próxima etapa",
        "proxima etapa",
        "próximo",
        "proximo",
        "avançar",
        "avancar",
        "continuar",
        "next",
        "continue",
        "ok",
    )
    submit_patterns = (
        "enviar candidatura",
        "finalizar candidatura",
        "finalizar inscrição",
        "finalizar inscricao",
        "concluir candidatura",
        "concluir inscrição",
        "concluir",
        "submit application",
        "send application",
        "invia candidatura",
        "enviar",
        "submit",
    )

    async def _find_clickable(patterns: tuple[str, ...]):
        for pat in patterns:
            try:
                loc = target.locator(f"button:has-text('{pat}'), [role='button']:has-text('{pat}'), input[type='submit']")
                cnt = await loc.count()
                for idx in range(min(cnt, 8)):
                    el = loc.nth(idx)
                    try:
                        if not await el.is_visible():
                            continue
                        if await el.is_disabled():
                            continue
                        aria_dis = (await el.get_attribute("aria-disabled") or "").lower()
                        if aria_dis == "true":
                            continue
                        txt = (await el.inner_text()).strip() or (await el.get_attribute("value") or "").strip()
                        low = re.sub(r"\s+", " ", txt).strip(" >›→↵").lower()
                        if not low or len(low) > 45:
                            continue
                        # Exact/clean match for short tokens like 'ok' so we don't click 'Cookies' or 'Book'
                        if pat == "ok":
                            if low not in ("ok", "ok >", "ok ›"):
                                continue
                        elif pat not in low:
                            continue
                        return el, txt
                    except Exception:
                        continue
            except Exception:
                continue
        return None, ""

    btn, txt = await _find_clickable(advance_patterns)
    if btn is not None:
        await btn.scroll_into_view_if_needed(timeout=3000)
        try:
            await btn.click(timeout=4000)
        except Exception:
            await btn.evaluate("n => n.click()")
        await browser_manager.log(f"➡️ Clicked '{txt}'", job_id=job_id)
        return "advanced"

    s_btn, s_txt = await _find_clickable(submit_patterns)
    if s_btn is not None:
        if not allow_submit:
            return "needs_submit_approval"
        await s_btn.scroll_into_view_if_needed(timeout=3000)
        try:
            await s_btn.click(timeout=4000)
        except Exception:
            await s_btn.evaluate("n => n.click()")
        await browser_manager.log(f"🚀 Clicked final submit button: '{s_txt}'", level="success", job_id=job_id)
        return "submitted"

    return "none"


async def check_application_success(page, job_id: int | None = None) -> bool:
    """Detect common PT/EN/IT application confirmation screens and click 'Fechar'/'Close' if present."""
    success_phrases = (
        "inscrição feita com sucesso",
        "inscricao feita com sucesso",
        "candidatura enviada",
        "candidatura realizada",
        "candidatura concluída",
        "candidatura concluida",
        "recebemos sua candidatura",
        "obrigado por se candidatar",
        "obrigada por se candidatar",
        "você se inscreveu na vaga",
        "application submitted",
        "application received",
        "thank you for applying",
        "thanks for applying",
        "you've applied",
        "candidatura inviata",
    )
    js_deep_text = (
        "() => {"
        + DEEP_DOM_JS_PRELUDE
        + r"""
      let txt = (document.body?.innerText || '');
      const hosts = _deepQueryAll(document, '*');
      for (const el of hosts) {
        if (el.shadowRoot) {
          for (const child of el.shadowRoot.querySelectorAll('h1, h2, h3, h4, p, div, section, span')) {
            if (_isVisibleEl(child)) {
              const ct = (child.innerText || child.textContent || '').trim();
              if (ct) txt += '\n' + ct;
            }
          }
        }
      }
      return txt.slice(0, 8000).toLowerCase();
    }
    """
    )
    for target in get_active_form_targets(page):
        try:
            body_low = (await target.evaluate(js_deep_text)) or ""
            if any(p in body_low for p in success_phrases):
                await browser_manager.log("🎉 Confirmation screen detected — application succeeded!", level="success", job_id=job_id)
                for close_txt in ("fechar", "close", "concluir"):
                    try:
                        cbtn = target.locator(f"button:has-text('{close_txt}')").first
                        if await cbtn.count() > 0 and await cbtn.is_visible():
                            await cbtn.click(timeout=2500)
                            await asyncio.sleep(0.5)
                            break
                    except Exception:
                        continue
                return True
        except Exception:
            continue
    return False

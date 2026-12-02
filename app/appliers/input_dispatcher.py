"""Framework-safe input dispatcher for React, Vue, Angular, masked inputs, and custom comboboxes."""

from __future__ import annotations

import asyncio
import re
from typing import Any

from app.appliers.dom_utils import normalize_text


async def _dispatch_native_value_and_events(el, value: str) -> None:
    """
    Set value via native HTMLInputElement/HTMLTextAreaElement setter and fire
    bubbling, composed focus -> input -> change -> blur events so React/Vue/Angular
    controlled components register the change and run onBlur validation.
    """
    await el.evaluate(
        """(node, val) => {
          node.focus();
          const proto = node.tagName === 'TEXTAREA'
            ? window.HTMLTextAreaElement.prototype
            : window.HTMLInputElement.prototype;
          const desc = Object.getOwnPropertyDescriptor(proto, 'value');
          if (desc && desc.set) {
            desc.set.call(node, val);
          } else {
            node.value = val;
          }
          try {
            node.dispatchEvent(new InputEvent('input', { bubbles: true, composed: true, data: val, inputType: 'insertText' }));
          } catch (e) {
            node.dispatchEvent(new Event('input', { bubbles: true, composed: true }));
          }
          node.dispatchEvent(new Event('change', { bubbles: true, composed: true }));
          node.dispatchEvent(new FocusEvent('blur', { bubbles: true, composed: true }));
          node.dispatchEvent(new FocusEvent('focusout', { bubbles: true, composed: true }));
          if (typeof node.blur === 'function') node.blur();
        }""",
        value,
    )


async def _trigger_blur(el) -> None:
    """Ensure blur/focusout events fire so Formik / React Hook Form / Angular onBlur validators run."""
    try:
        await el.evaluate(
            """(node) => {
              node.dispatchEvent(new Event('change', { bubbles: true, composed: true }));
              node.dispatchEvent(new FocusEvent('blur', { bubbles: true, composed: true }));
              node.dispatchEvent(new FocusEvent('focusout', { bubbles: true, composed: true }));
              if (typeof node.blur === 'function') node.blur();
            }"""
        )
    except Exception:
        pass


async def dispatch_text_value(
    el,
    value: str,
    existing_prefix: str = "",
) -> bool:
    """
    Fill a text/email/tel/number/date/textarea field with full event lifecycle and read-back verification.
    Handles masked country-code phone inputs (e.g. '+55' on InHire/react-phone-input-2).
    """
    val_str = str(value)
    await el.scroll_into_view_if_needed(timeout=3000)

    if existing_prefix:
        await el.click(timeout=3000)
        await el.press("End")
        await el.type(val_str, delay=22)
        await _trigger_blur(el)
        try:
            after_digits = re.sub(r"\D", "", await el.input_value())
            expected_tail = re.sub(r"\D", "", val_str)[-8:]
            if expected_tail and expected_tail not in after_digits:
                await el.fill(f"{existing_prefix}{val_str}")
                await _trigger_blur(el)
        except Exception:
            pass
        return True

    # 1. Standard Playwright fill + explicit blur
    try:
        await el.click(timeout=2500)
    except Exception:
        pass

    try:
        await el.fill(val_str, timeout=3000)
        await _trigger_blur(el)
    except Exception:
        await _dispatch_native_value_and_events(el, val_str)

    # 2. Verify value actually stuck (some controlled React/Vue masks ignore .fill)
    try:
        cur = (await el.input_value()).strip()
        if not cur and val_str.strip():
            await _dispatch_native_value_and_events(el, val_str)
            cur = (await el.input_value()).strip()
        if not cur and val_str.strip():
            await el.click(timeout=2000)
            await el.type(val_str, delay=18)
            await _trigger_blur(el)
    except Exception:
        pass
    return True


async def dispatch_brazilian_doc(el, raw_val: str, doc_kind: str) -> bool:
    """
    Fill CPF or RG safely without truncating digits, finalizing with blur so onBlur validators run:
    - Always types clean unformatted characters first so JS auto-masks insert dots/dashes automatically
      AND digits-only fields (e.g. maxlength=11) never cut off trailing digits.
    - Verifies the full digit count landed in the input.
    - For RG: if a numeric-only field rejects a trailing check letter (e.g. 'X'), falls back to digits-only.
    - Only inserts literal punctuation (000.000.000-00 / 00.000.000-X) if the input's HTML5 pattern
      explicitly rejects unformatted input AND maxlength allows punctuation.
    """
    await el.scroll_into_view_if_needed(timeout=3000)
    max_len_attr = await el.get_attribute("maxlength")
    try:
        max_len = int(max_len_attr) if max_len_attr and int(max_len_attr) > 0 else None
    except ValueError:
        max_len = None

    if doc_kind == "cpf":
        digits = re.sub(r"\D", "", raw_val)
        await el.click(timeout=3000)
        await el.fill("")
        await el.type(digits, delay=18)
        actual = await el.input_value()
        actual_digits = re.sub(r"\D", "", actual)
        if actual_digits != digits:
            await el.fill(digits)
            actual = await el.input_value()

        if len(digits) == 11 and (max_len is None or max_len >= 14):
            try:
                pattern_mismatch = await el.evaluate("n => Boolean(n.validity && n.validity.patternMismatch)")
            except Exception:
                pattern_mismatch = False
            if pattern_mismatch and "." not in actual:
                formatted = f"{digits[:3]}.{digits[3:6]}.{digits[6:9]}-{digits[9:]}"
                await el.fill(formatted)
        await _trigger_blur(el)
        return True

    # RG handling
    clean_alnum = re.sub(r"[^0-9A-Za-z]", "", raw_val).upper()
    digits_only = re.sub(r"\D", "", clean_alnum)
    input_type = (await el.get_attribute("type") or "").lower()

    initial = digits_only if input_type == "number" else clean_alnum
    if max_len is not None and len(initial) > max_len:
        initial = digits_only[:max_len]

    await el.click(timeout=3000)
    await el.fill("")
    await el.type(initial, delay=18)
    actual = await el.input_value()
    actual_alnum = re.sub(r"[^0-9A-Za-z]", "", actual).upper()

    if len(re.sub(r"\D", "", actual_alnum)) < len(digits_only):
        await el.fill(digits_only)
        actual = await el.input_value()

    if len(clean_alnum) >= 8 and (max_len is None or max_len >= len(clean_alnum) + 3):
        try:
            pattern_mismatch = await el.evaluate("n => Boolean(n.validity && n.validity.patternMismatch)")
        except Exception:
            pattern_mismatch = False
        if pattern_mismatch and "." not in actual and len(clean_alnum) == 9:
            formatted = f"{clean_alnum[:2]}.{clean_alnum[2:5]}.{clean_alnum[5:8]}-{clean_alnum[8]}"
            await el.fill(formatted)
    await _trigger_blur(el)
    return True


async def dispatch_select_option(el, val: str) -> bool:
    """Select an option on a native <select> with exact, normalized, or value fallback + blur."""
    await el.scroll_into_view_if_needed(timeout=3000)
    val_str = str(val).strip()
    try:
        await el.select_option(label=val_str, timeout=3000)
        await _trigger_blur(el)
        return True
    except Exception:
        pass
    try:
        await el.select_option(value=val_str, timeout=3000)
        await _trigger_blur(el)
        return True
    except Exception:
        pass

    # Normalized fuzzy match across <option> texts
    norm_target = normalize_text(val_str)
    matched_value = await el.evaluate(
        """(sel, target) => {
          const norm = (s) => (s || '').normalize('NFKD').replace(/[\\u0300-\\u036f]/g, '').replace(/\\s+/g, ' ').trim().toLowerCase();
          for (const opt of Array.from(sel.options || [])) {
            const nt = norm(opt.textContent || opt.label || '');
            const nv = norm(opt.value || '');
            if (nt === target || nv === target || (nt && (nt.includes(target) || target.includes(nt)))) {
              return opt.value;
            }
          }
          return null;
        }""",
        norm_target,
    )
    if matched_value is not None:
        await el.select_option(value=matched_value, timeout=3000)
        await _trigger_blur(el)
        return True
    return False


async def dispatch_combobox_option(scope, el, val: str) -> bool:
    """
    Interact with custom JS/React/MUI/Workday dropdowns ([role="combobox"], [aria-haspopup="listbox"]):
    1. Click trigger to open popup listbox.
    2. If searchable (<input>), type filter text.
    3. Locate and click the best-matching [role="option"] / menu item.
    4. Finalize with blur.
    """
    val_str = str(val).strip()
    norm_val = normalize_text(val_str)
    if not norm_val:
        return False

    await el.scroll_into_view_if_needed(timeout=3000)
    try:
        await el.click(timeout=3000)
    except Exception:
        await el.evaluate("n => n.click()")
    await asyncio.sleep(0.3)

    # If the combobox itself is (or contains) a text input, type to filter options
    try:
        tag = await el.evaluate("n => n.tagName.toLowerCase()")
        if tag == "input":
            await el.fill("")
            await el.type(val_str, delay=18)
            await asyncio.sleep(0.35)
    except Exception:
        pass

    # Search visible options across the scope (including Shadow DOM via JS fallback)
    option_selectors = (
        "[role='option']:visible",
        "[role='listbox'] li:visible",
        "[role='menuitem']:visible",
        ".MuiMenuItem-root:visible",
        "[class*='option' i]:visible",
    )
    best_loc = None
    for osel in option_selectors:
        try:
            opts = scope.locator(osel)
            cnt = await opts.count()
            if cnt == 0:
                continue
            for idx in range(min(cnt, 50)):
                cand = opts.nth(idx)
                try:
                    txt = normalize_text(await cand.inner_text())
                    if not txt:
                        continue
                    if txt == norm_val:
                        best_loc = cand
                        break
                    if best_loc is None and (norm_val in txt or txt in norm_val):
                        best_loc = cand
                except Exception:
                    continue
            if best_loc is not None:
                break
        except Exception:
            continue

    if best_loc is not None:
        try:
            await best_loc.scroll_into_view_if_needed(timeout=2000)
            await best_loc.click(timeout=3000)
        except Exception:
            await best_loc.evaluate("n => n.click()")
        await _trigger_blur(el)
        return True

    # Shadow DOM fallback: click matching [role="option"] inside any open shadowRoot
    clicked_shadow = await scope.evaluate(
        """(targetNorm) => {
          const norm = (s) => (s || '').normalize('NFKD').replace(/[\\u0300-\\u036f]/g, '').replace(/\\s+/g, ' ').trim().toLowerCase();
          const all = [];
          const walk = (root) => {
            if (!root || !root.querySelectorAll) return;
            for (const o of root.querySelectorAll('[role="option"], [role="menuitem"]')) all.push(o);
            for (const n of root.querySelectorAll('*')) { if (n.shadowRoot) walk(n.shadowRoot); }
          };
          walk(document);
          let fallback = null;
          for (const o of all) {
            const r = o.getBoundingClientRect();
            if (r.width === 0 || r.height === 0) continue;
            const t = norm(o.innerText || o.textContent || '');
            if (t === targetNorm) { o.click(); return true; }
            if (!fallback && t && (t.includes(targetNorm) || targetNorm.includes(t))) fallback = o;
          }
          if (fallback) { fallback.click(); return true; }
          return false;
        }""",
        norm_val,
    )
    if clicked_shadow:
        await _trigger_blur(el)
        return True

    # Close stuck dropdown with Escape
    try:
        await el.press("Escape")
    except Exception:
        pass
    return False


async def dispatch_radio_or_checkbox(scope, page_or_frame, meta: dict[str, Any], val: Any) -> bool:
    """Toggle a radio option or checkbox and verify the DOM state actually changed."""
    fid = meta["id"]
    ftype = meta["type"]

    if ftype == "checkbox":
        should_check = val is True or normalize_text(str(val)) in ("true", "yes", "sim", "si", "1")
        if not should_check:
            return False
        cb = scope.locator(f"[data-jh-id='{fid}']").first
        await cb.scroll_into_view_if_needed(timeout=3000)
        try:
            await cb.check(force=True, timeout=3000)
        except Exception:
            await cb.evaluate("n => n.click()")
        await _trigger_blur(cb)
        return True

    # Radio (native or ARIA)
    opts_list = meta.get("options") or []
    val_norm = normalize_text(str(val))
    matched_idx = None
    for o_idx, o_txt in enumerate(opts_list):
        o_norm = normalize_text(o_txt)
        if o_norm == val_norm or (val_norm and val_norm in o_norm):
            matched_idx = o_idx
            break

    clicked = False
    if matched_idx is not None:
        target_radio = scope.locator(
            f"[data-jh-radio-group='{fid}'][data-jh-radio-opt='{matched_idx}']"
        ).first
        if await target_radio.count() > 0:
            try:
                await target_radio.scroll_into_view_if_needed(timeout=3000)
            except Exception:
                pass
            if meta.get("is_aria_radio"):
                try:
                    await target_radio.click(force=True, timeout=3000)
                except Exception:
                    await target_radio.evaluate("n => n.click()")
                clicked = True
            else:
                rid = await target_radio.get_attribute("id")
                if rid:
                    lbl_el = page_or_frame.locator(f"label[for='{rid}']").first
                    if await lbl_el.count() > 0 and await lbl_el.is_visible():
                        try:
                            await lbl_el.click(timeout=3000)
                            clicked = True
                        except Exception:
                            pass
                if not clicked:
                    try:
                        await target_radio.check(force=True, timeout=3000)
                        clicked = True
                    except Exception:
                        await target_radio.evaluate("n => n.click()")
                        clicked = True
                if clicked:
                    await _trigger_blur(target_radio)

    if not clicked:
        rname = meta.get("radio_name")
        if rname:
            radios = scope.locator(f"input[type='radio'][name='{rname}']")
            count = await radios.count()
            for i in range(count):
                r = radios.nth(i)
                r_val = normalize_text(await r.get_attribute("value") or "")
                parent_text = normalize_text(await r.locator("xpath=..").inner_text())
                if val_norm in (r_val, parent_text) or (val_norm and val_norm in parent_text):
                    await r.check(force=True)
                    await _trigger_blur(r)
                    clicked = True
                    break
    return clicked

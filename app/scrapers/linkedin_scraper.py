"""LinkedIn Jobs scraper using the persistent interactive Chromium browser."""

from __future__ import annotations

import asyncio
import re
from typing import Any
from urllib.parse import urlencode

from app import database as db
from app.ai_engine import ai_engine
from app.browser_manager import browser_manager


async def search_linkedin_jobs(
    keywords: list[str],
    locations: list[str],
    work_modes: list[str] | None = None,
    easy_apply_only: bool = False,
    max_per_query: int = 12,
) -> list[int]:
    """
    Search LinkedIn Jobs for each (keyword, location) pair, extract full JDs,
    score them with Gemini AI, and save to SQLite. Returns list of saved job IDs.
    """
    page = await browser_manager.get_active_page()
    saved_ids: list[int] = []

    # Map work modes to LinkedIn f_WT codes: 1=On-site, 2=Remote, 3=Hybrid (empty = no restriction)
    wt_map = {"onsite": "1", "remote": "2", "hybrid": "3"}
    wt_codes = [wt_map[m] for m in (work_modes or []) if m in wt_map]

    for kw in keywords:
        if browser_manager.search_limit_reached():
            break
        for loc in locations:
            if browser_manager.search_limit_reached():
                break
            await browser_manager.update_search_progress(
                current_platform="LinkedIn",
                current_query=f"'{kw or 'All'}' ({loc or 'Any location'})",
            )
            params: dict[str, str] = {"sortBy": "R"}
            if kw:
                params["keywords"] = kw
            if loc:
                params["location"] = loc
                loc_low = loc.lower()
                is_local_br = any(k in loc_low for k in ("brazil", "brasil", "são paulo", "sao paulo"))
                if not is_local_br and loc_low not in ("remote", "remoto"):
                    params["f_WT"] = "2"
                elif wt_codes:
                    params["f_WT"] = ",".join(wt_codes)
            elif wt_codes:
                params["f_WT"] = ",".join(wt_codes)

            if easy_apply_only:
                params["f_AL"] = "true"

            search_url = f"https://www.linkedin.com/jobs/search/?{urlencode(params)}"
            await browser_manager.log(f"LinkedIn search: '{kw}' in '{loc}'...")
            await page.goto(search_url, wait_until="domcontentloaded", timeout=45000)
            await asyncio.sleep(2.5)

            # Check if login / authwall / challenge is blocking access
            if any(token in page.url.lower() for token in ("/login", "/authwall", "/checkpoint", "/uas/")):
                decision = await browser_manager.request_human_action(
                    reason="LinkedIn requires you to sign in (or complete security verification) in the browser window.",
                    url=page.url,
                    job_title=f"LinkedIn Search: {kw}",
                )
                if decision in ("skip", "abort"):
                    return saved_ids
                await page.goto(search_url, wait_until="domcontentloaded", timeout=45000)
                await asyncio.sleep(2.5)

            # Wait briefly for job cards to render (handles both logged-in & public LinkedIn layouts)
            try:
                await page.wait_for_selector(
                    "li[data-occludable-job-id], div[data-job-id], ul.jobs-search__results-list li, a[href*='/jobs/view/']",
                    timeout=8000,
                )
            except Exception:
                pass

            # Collect job cards from the left rail (supports authenticated + guest layouts)
            card_selectors = [
                "li.scaffold-layout__list-item[data-occludable-job-id]",
                "div.job-card-container[data-job-id]",
                "li[data-occludable-job-id]",
                "div.base-card[data-entity-urn]",
                "ul.jobs-search__results-list li",
                "a[href*='/jobs/view/']",
            ]
            cards = None
            for sel in card_selectors:
                loc_cards = page.locator(sel)
                if await loc_cards.count() > 0:
                    cards = loc_cards
                    break

            if cards is None:
                await browser_manager.log(f"No LinkedIn job cards found for '{kw}' in '{loc}' (URL: {page.url[:65]}).", level="warning")
                continue

            total = min(await cards.count(), max_per_query)
            await browser_manager.log(f"Found {total} LinkedIn listings for '{kw}' ({loc}). Analyzing...")

            for idx in range(total):
                if browser_manager.search_limit_reached():
                    await browser_manager.log("Reached search cap. Stopping search.")
                    return saved_ids
                try:
                    card = cards.nth(idx)
                    await card.scroll_into_view_if_needed()
                    card_text = (await card.inner_text()).strip()
                    await card.click(timeout=5000)
                    await asyncio.sleep(1.5)

                    # Extract job ID from attributes, URN, link href, or page URL
                    ext_id = (
                        await card.get_attribute("data-occludable-job-id")
                        or await card.get_attribute("data-job-id")
                        or ""
                    )
                    if not ext_id:
                        urn = await card.get_attribute("data-entity-urn") or ""
                        m_urn = re.search(r"(\d+)$", urn)
                        if m_urn:
                            ext_id = m_urn.group(1)
                    if not ext_id:
                        href = await card.get_attribute("href") or ""
                        if not href:
                            link_el = card.locator("a[href*='/jobs/view/']").first
                            if await link_el.count() > 0:
                                href = await link_el.get_attribute("href") or ""
                        m_href = re.search(r"/jobs/view/(?:[^/?]+-)?(\d+)", href)
                        if m_href:
                            ext_id = m_href.group(1)
                    if not ext_id:
                        m = re.search(r"currentJobId=(\d+)", page.url)
                        if m:
                            ext_id = m.group(1)
                    if not ext_id:
                        continue

                    job_url = f"https://www.linkedin.com/jobs/view/{ext_id}/"

                    # Extract title, company, location, description from detail pane (with card fallback)
                    title = ""
                    for t_sel in (
                        ".job-details-jobs-unified-top-card__job-title h1",
                        ".job-details-jobs-unified-top-card__job-title",
                        "h1.t-24",
                        "h2.top-card-layout__title",
                    ):
                        el = page.locator(t_sel).first
                        if await el.count() > 0:
                            title = (await el.inner_text()).strip()
                            if title:
                                break
                    if not title and card_text:
                        title = card_text.splitlines()[0].strip()

                    company = ""
                    bad_company_tokens = ("promoted", "promovida", "easy apply", "candidatura simplificada", "actively recruiting", "recrutando ativamente")

                    def _clean_company(val: str) -> str:
                        c = re.sub(r"\s+", " ", (val or "")).strip(" ·|-•\t\n")
                        if not c or len(c) > 90:
                            return ""
                        low = c.lower()
                        if title and low == title.lower():
                            return ""
                        if any(low.startswith(b) or low == b for b in bad_company_tokens):
                            return ""
                        return c

                    # 1. Detail pane selectors (classic + 2025/2026 LinkedIn DOM)
                    for c_sel in (
                        ".job-details-jobs-unified-top-card__company-name a",
                        ".job-details-jobs-unified-top-card__company-name",
                        ".jobs-unified-top-card__company-name a",
                        ".jobs-unified-top-card__company-name",
                        "a.topcard__org-name-link",
                        ".jobs-details__main-content a[href*='/company/']",
                        "[class*='job-details'] a[href*='/company/']",
                        "main a[href*='/company/']",
                    ):
                        loc_c = page.locator(c_sel)
                        cnt_c = min(await loc_c.count(), 4)
                        for ci in range(cnt_c):
                            try:
                                cand = _clean_company(await loc_c.nth(ci).inner_text())
                                if cand:
                                    company = cand
                                    break
                            except Exception:
                                continue
                        if company:
                            break

                    # 2. Card / parent list-item fallback (handles when `card` is an <a> inside an <li>)
                    if not company:
                        try:
                            card_comp = await card.evaluate(
                                """(el) => {
                                    const box = el.closest('li, .job-card-container, [data-occludable-job-id], [data-job-id]') || el.parentElement || el;
                                    const sels = [
                                      '.artdeco-entity-lockup__subtitle',
                                      '.job-card-container__primary-description',
                                      '.job-card-container__company-name',
                                      '[class*="company-name"]',
                                      'a[href*="/company/"]',
                                    ];
                                    for (const s of sels) {
                                      const n = box.querySelector(s);
                                      if (n && n.innerText && n.innerText.trim()) return n.innerText.trim();
                                    }
                                    const lines = (box.innerText || '').split('\\n').map(x => x.trim()).filter(Boolean);
                                    return lines.length > 1 ? lines[1] : '';
                                }"""
                            )
                            company = _clean_company(card_comp)
                        except Exception:
                            pass

                    # 3. Document title fallback ("Job Title | Company | LinkedIn")
                    if not company:
                        try:
                            doc_title = (await page.title()) or ""
                            parts = [p.strip() for p in doc_title.split("|") if p.strip()]
                            if len(parts) >= 3 and "linkedin" in parts[-1].lower():
                                company = _clean_company(parts[-2])
                            elif " hiring " in doc_title.lower():
                                company = _clean_company(doc_title.split(" hiring ", 1)[0])
                        except Exception:
                            pass

                    if not company and len(card_text.splitlines()) > 1:
                        company = _clean_company(card_text.splitlines()[1])

                    job_loc = loc
                    for l_sel in (
                        ".job-details-jobs-unified-top-card__primary-description-container",
                        ".job-details-jobs-unified-top-card__tertiary-description-container",
                        "span.topcard__flavor--bullet",
                    ):
                        el = page.locator(l_sel).first
                        if await el.count() > 0:
                            raw_loc = (await el.inner_text()).strip()
                            if raw_loc:
                                job_loc = raw_loc.split("·")[0].strip()
                                break

                    description = ""
                    for d_sel in ("#job-details", ".jobs-description__content", ".jobs-box__html-content", ".show-more-less-html__markup"):
                        el = page.locator(d_sel).first
                        if await el.count() > 0:
                            description = (await el.inner_text()).strip()
                            if description:
                                break
                    if not description:
                        description = card_text

                    # Detect Easy Apply vs External Apply
                    apply_type = "external"
                    easy_btn = page.locator("button.jobs-apply-button").first
                    if await easy_btn.count() > 0:
                        btn_text = (await easy_btn.inner_text()).lower()
                        if any(k in btn_text for k in ("easy apply", "candidatura simplificada", "candidatura semplice")):
                            apply_type = "easy_apply"

                    if not title:
                        continue

                    raw_job: dict[str, Any] = {
                        "source": "linkedin",
                        "external_id": ext_id,
                        "title": title,
                        "company": company,
                        "location": job_loc,
                        "apply_type": apply_type,
                        "url": job_url,
                        "description": description,
                    }

                    analysis = await ai_engine.analyze_job(raw_job)
                    raw_job.update(analysis)
                    job_id = await db.upsert_job(raw_job)
                    saved_ids.append(job_id)
                    await browser_manager.update_search_progress(increment=1)
                    display_label = f"{title} / {company} (LinkedIn)" if company else f"{title} (LinkedIn)"
                    await browser_manager.log(f"Indexed: {display_label} — Match {raw_job['match_score']}%", job_id=job_id)
                    await browser_manager.emit("job_added", {"job_id": job_id, "title": title, "company": company, "score": raw_job["match_score"]})
                except Exception as exc:
                    await browser_manager.log(f"Skipped LinkedIn card #{idx + 1}: {exc}", level="warning")

    await browser_manager.log(f"LinkedIn search finished. Indexed {len(saved_ids)} jobs.")
    return saved_ids

"""Offline Playwright regression tests for the Adaptive Application State Machine."""

from __future__ import annotations

import asyncio
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest

from app.appliers.action_resolver import _score_candidate
from app.appliers.dom_utils import normalize_text
from app.appliers.state_machine import ApplicationStateMachine, DIAGNOSTICS_DIR

FIXTURES_DIR = Path(__file__).resolve().parent / "fixtures"

SYNTHETIC_PROFILE = {
    "full_name": "Alex Rivera",
    "email": "alex.rivera@example.com",
    "phone": "+55 11 99999-0000",
    "linkedin_url": "https://www.linkedin.com/in/alex-rivera-example",
    "city": "Sao Paulo",
    "state": "SP",
    "country": "Brazil",
    "cpf": "12345678901",
    "rg": "12345678X",
    "salary_min": 12000,
    "salary_max": 18000,
    "salary_period": "monthly",
}

SYNTHETIC_JOB = {
    "id": 999,
    "title": "Senior Product Manager",
    "company": "Example Corp",
    "location": "Sao Paulo, Brazil",
    "language": "pt",
    "is_international": False,
}


def test_normalize_and_button_scoring():
    assert normalize_text("  Continuar Inscrição › ") == "continuar inscricao"

    # Negative and SSO buttons must be excluded in form mode
    for bad_label in ("Voltar", "Cancelar", "Continuar com LinkedIn", "Continue with Google", "Fechar"):
        intent, _, score = _score_candidate(
            {"text": bad_label, "in_form": True},
            ("advance", "submit"),
            in_form_mode=True,
        )
        assert intent is None and score == 0, f"Expected '{bad_label}' to be excluded"

    # Forward buttons should score cleanly
    intent, tier, score = _score_candidate(
        {"text": "Continuar inscrição", "type": "submit", "in_form": True},
        ("advance", "submit"),
        in_form_mode=True,
    )
    assert intent == "advance"
    assert tier == 1
    assert score >= 80

    s_intent, _, s_score = _score_candidate(
        {"text": "Enviar candidatura", "type": "button", "in_form": True},
        ("advance", "submit"),
        in_form_mode=True,
    )
    assert s_intent == "submit"
    assert s_score >= 60


async def _run_fixture(
    fixture_name: str,
    *,
    auto_submit: bool = True,
    ai_answer_fn=None,
    human_decision: str = "skip",
):
    from playwright.async_api import async_playwright

    fixture_url = (FIXTURES_DIR / fixture_name).as_uri()
    human_calls: list[dict] = []

    async def _fake_human_action(**kwargs):
        human_calls.append(kwargs)
        return human_decision

    async def _default_ai_answers(job, fields, validation_errors=None):
        return {"answers": {}, "needs_human": [], "reason": ""}

    async with async_playwright() as pw:
        browser = await pw.chromium.launch(headless=True)
        context = await browser.new_context(viewport={"width": 1280, "height": 800})
        page = await context.new_page()
        await page.goto(fixture_url, wait_until="domcontentloaded")

        with (
            patch("app.database.get_profile", new=AsyncMock(return_value=SYNTHETIC_PROFILE)),
            patch("app.database.get_resume_for_language", new=AsyncMock(return_value=None)),
            patch("app.database.update_job", new=AsyncMock(return_value=None)),
            patch("app.browser_manager.browser_manager.log", new=AsyncMock(return_value=None)),
            patch(
                "app.browser_manager.browser_manager.request_human_action",
                new=AsyncMock(side_effect=_fake_human_action),
            ),
            patch("app.ai_engine.ai_engine.has_any_provider", new=AsyncMock(return_value=False)),
            patch(
                "app.ai_engine.ai_engine.answer_form_questions",
                new=AsyncMock(side_effect=ai_answer_fn or _default_ai_answers),
            ),
        ):
            sm = ApplicationStateMachine(
                auto_submit=auto_submit,
                max_attempts_per_state=3,
                max_transitions=12,
                allow_auto_sso=False,
            )
            result = await sm.run(page, dict(SYNTHETIC_JOB))
            extra = {
                "clicks": await page.evaluate("() => window.__clickCount || 0"),
                "human_calls": human_calls,
                "transitions": sm.watchdog.total_transitions,
            }

        await browser.close()
        return result, extra


def test_inhire_multistep_flow():
    result, extra = asyncio.run(_run_fixture("inhire_multistep.html", auto_submit=True))
    assert result == "applied", f"Unexpected result={result}, extra={extra}"
    assert extra["human_calls"] == []
    assert extra["transitions"] >= 3


def test_react_onblur_gated_form():
    result, extra = asyncio.run(_run_fixture("react_blur_validation.html", auto_submit=True))
    assert result == "applied", f"Unexpected result={result}, extra={extra}"
    assert extra["human_calls"] == []


def test_shadow_dom_workday_combobox():
    result, extra = asyncio.run(_run_fixture("shadow_dom_workday.html", auto_submit=True))
    assert result == "applied", f"Unexpected result={result}, extra={extra}"
    assert extra["human_calls"] == []


def test_silent_validation_error_self_healing():
    seen_errors: list = []

    async def _healing_ai(job, fields, validation_errors=None):
        if validation_errors:
            seen_errors.extend(validation_errors)
            return {"answers": {f["id"]: "10" for f in fields}, "needs_human": [], "reason": ""}
        return {"answers": {}, "needs_human": [], "reason": ""}

    result, extra = asyncio.run(
        _run_fixture("silent_validation_self_heal.html", auto_submit=True, ai_answer_fn=_healing_ai)
    )
    assert result == "applied"
    assert len(seen_errors) >= 1
    assert any("números" in (e.get("message") or "").lower() for e in seen_errors)
    assert extra["human_calls"] == []


def test_watchdog_stops_infinite_loop_after_3_attempts():
    result, extra = asyncio.run(
        _run_fixture("watchdog_stuck_screen.html", auto_submit=True, human_decision="skip")
    )
    assert result == "skipped"
    assert extra["clicks"] == 3
    assert len(extra["human_calls"]) == 1
    assert "3 attempts" in extra["human_calls"][0]["reason"]
    assert DIAGNOSTICS_DIR.exists()

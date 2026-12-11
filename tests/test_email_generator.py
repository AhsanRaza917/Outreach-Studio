from __future__ import annotations

import pytest

from app.config import Settings
from app.models import AuditCategory, AuditResult, DiscoveredBusiness
from app.outreach.generator import EmailGenerator
from app.playbooks import PlaybookRegistry


@pytest.mark.asyncio
@pytest.mark.parametrize("niche", ["dentists", "restaurants", "contractors", "salons", "clinics", "law_firms", "real_estate", "auto_repair", "yoga studios"])
async def test_generated_email_mentions_software_developer_niche_needs_and_help(niche: str) -> None:
    settings = Settings(
        LLM_PROVIDER="template",
        MY_PROFILE_URL="https://ahsanraza.dev",
        MY_RESUME_URL="https://ahsanraza.dev/resume",
        MY_BOOKING_URL="https://cal.com/ahsan-raza",
    )
    registry = PlaybookRegistry()
    playbook = registry.resolve(niche)
    generator = EmailGenerator(settings)
    biz = DiscoveredBusiness(
        place_id="test-1",
        name="Apex Local Studio",
        niche=niche,
        city="Kolkata",
        country="India",
        website="https://apexstudio.test",
    )
    audit = AuditResult(
        category=AuditCategory.NEEDS_SEO_AI_UPGRADE,
        notes=["Missing Schema.org JSON-LD structured data"],
        summary="Missing Schema.org JSON-LD structured data",
    )

    email = await generator.generate(biz, audit, playbook)

    assert "software developer" in email.body.lower()
    assert "grow" in email.body.lower()
    assert "how i can help:" in email.body.lower()
    assert "-" in email.body
    assert len(email.body.split()) < 150
    assert email.word_count < 150
    assert "Ahsan Raza" in email.body
    assert "software developer" in email.followup_body.lower()

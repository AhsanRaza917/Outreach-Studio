from __future__ import annotations

import httpx
import pytest

from app.audit.email_extractor import EmailExtractor
from app.audit.website_auditor import WebsiteAuditor
from app.config import Settings
from app.db import Database
from app.models import CampaignStatus, DiscoveredBusiness
from app.scanners import ScannerRouter
from app.scanners.mock import MockScanner
from app.worker import CampaignOrchestrator


def _html_client_factory(pages: dict[str, str]):
    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url in pages:
            return httpx.Response(200, text=pages[url], request=request)
        return httpx.Response(404, text="", request=request)

    transport = httpx.MockTransport(handler)
    return lambda: httpx.AsyncClient(transport=transport, follow_redirects=True)


@pytest.mark.asyncio
async def test_suppression_list_and_pause_resume_lifecycle(tmp_path) -> None:
    db = Database(tmp_path / "pause_resume.db")
    settings = Settings(
        DATABASE_PATH=str(tmp_path / "pause_resume.db"),
        SCANNER_PROVIDER="mock",
        LLM_PROVIDER="template",
        DRY_RUN=True,
        AUTO_SEND=True,
        MOCK_OUTBOX_DIR=str(tmp_path / "outbox"),
        DAILY_SEND_CAP=40,
        HOURLY_SEND_CAP=10,
        MIN_SEND_DELAY_SECONDS=0.0,
        MAX_SEND_DELAY_SECONDS=0.0,
        PER_DOMAIN_DELAY_SECONDS=0.0,
    )

    # Pre-add suppression for b2's domain
    db.add_suppression(domain="blocked-dental.test", reason="opted_out")

    records = [
        DiscoveredBusiness(place_id="r1", name="Alpha Dental", niche="dentists", city="Pune", country="India", website="https://alpha-dental.test/"),
        DiscoveredBusiness(place_id="r2", name="Blocked Dental", niche="dentists", city="Pune", country="India", website="https://blocked-dental.test/"),
        DiscoveredBusiness(place_id="r3", name="Gamma Dental", niche="dentists", city="Pune", country="India", website="https://gamma-dental.test/"),
    ]
    pages = {
        "https://alpha-dental.test/": "<html><head><meta name='viewport' content='width=device-width'><title>Alpha Dental</title></head><body><a href='mailto:info@alpha-dental.test'>Email</a></body></html>",
        "https://blocked-dental.test/": "<html><head><meta name='viewport' content='width=device-width'><title>Blocked</title></head><body><a href='mailto:hi@blocked-dental.test'>Email</a></body></html>",
        "https://gamma-dental.test/": "<html><head><meta name='viewport' content='width=device-width'><title>Gamma Dental</title></head><body><a href='mailto:care@gamma-dental.test'>Email</a></body></html>",
    }

    factory = _html_client_factory(pages)
    orch = CampaignOrchestrator(
        db=db,
        settings=settings,
        scanner=ScannerRouter(settings, mock_scanner=MockScanner(custom_records=records)),
        auditor=WebsiteAuditor(client_factory=factory),
        email_extractor=EmailExtractor(
            per_domain_delay_seconds=0.0,
            require_mx_validation=True,
            client_factory=factory,
            mx_checker=lambda _d: True,
        ),
        skip_send_delays=True,
    )

    camp = db.create_campaign("Pune Dentists", "India", ["Pune"], ["dentists"], auto_send=True, dry_run=True)

    # Step 1: Scan page 1 (returns r1, r2; cursor page_token='2', status='in_progress')
    assert await orch.step_scan_one_page(camp["id"]) is True
    cursors = db.list_scan_cursors(camp["id"])
    assert cursors[0]["status"] == "in_progress"
    assert cursors[0]["page_token"] == "2"

    # Audit r1 & r2, send r1 (r2 is suppressed!)
    assert await orch.step_audit_one_business(camp["id"]) is True
    assert await orch.step_audit_one_business(camp["id"]) is True
    sent, _ = await orch.step_send_one_email(camp["id"])
    assert sent is True

    # Pause campaign cleanly
    db.set_campaign_status(camp["id"], CampaignStatus.PAUSED, "Test pause")
    assert await orch.step_scan_one_page(camp["id"]) is False
    assert await orch.step_send_one_email(camp["id"]) == (False, False)

    # Verify r1 contacted, r2 suppressed/skipped
    r1 = db.list_businesses(camp["id"], outreach_status="contacted")
    assert len(r1) == 1
    assert r1[0]["email"] == "info@alpha-dental.test"
    first_contacted_at = r1[0]["contacted_at"]

    r2 = db.list_businesses(camp["id"], outreach_status="skipped")
    assert len(r2) == 1
    assert r2[0]["skip_reason"] == "do_not_contact"

    # Resume campaign and finish remaining page + uncontacted queue
    db.set_campaign_status(camp["id"], CampaignStatus.RUNNING, "Test resume")
    summary = await orch.run_campaign_once(camp["id"])
    assert summary["campaign"]["status"] == "completed"

    # Verify r1 was NOT re-emailed, r3 WAS emailed once, total send_log == 2
    send_logs = db.list_send_log(camp["id"])
    assert len(send_logs) == 2
    assert {s["recipient_email"] for s in send_logs} == {"info@alpha-dental.test", "care@gamma-dental.test"}
    assert db.get_business(r1[0]["id"])["contacted_at"] == first_contacted_at


@pytest.mark.asyncio
async def test_hourly_send_cap_preserves_ready_state(tmp_path) -> None:
    db = Database(tmp_path / "caps.db")
    settings = Settings(
        DATABASE_PATH=str(tmp_path / "caps.db"),
        SCANNER_PROVIDER="mock",
        LLM_PROVIDER="template",
        DRY_RUN=True,
        AUTO_SEND=True,
        MOCK_OUTBOX_DIR=str(tmp_path / "outbox"),
        HOURLY_SEND_CAP=1,
        DAILY_SEND_CAP=10,
        MIN_SEND_DELAY_SECONDS=0.0,
        MAX_SEND_DELAY_SECONDS=0.0,
    )
    records = [
        DiscoveredBusiness(place_id="c1", name="One", niche="restaurants", city="Delhi", country="India", website="https://one.test/"),
        DiscoveredBusiness(place_id="c2", name="Two", niche="restaurants", city="Delhi", country="India", website="https://two.test/"),
    ]
    pages = {
        "https://one.test/": "<html><head><title>One</title></head><body><a href='mailto:a@one.test'>a</a></body></html>",
        "https://two.test/": "<html><head><title>Two</title></head><body><a href='mailto:b@two.test'>b</a></body></html>",
    }
    factory = _html_client_factory(pages)
    orch = CampaignOrchestrator(
        db=db,
        settings=settings,
        scanner=ScannerRouter(settings, mock_scanner=MockScanner(custom_records=records)),
        auditor=WebsiteAuditor(client_factory=factory),
        email_extractor=EmailExtractor(per_domain_delay_seconds=0.0, client_factory=factory, mx_checker=lambda _d: True),
        skip_send_delays=True,
    )
    camp = db.create_campaign("Cap Test", "India", ["Delhi"], ["restaurants"], auto_send=True, dry_run=True)
    res = await orch.run_campaign_once(camp["id"])
    assert res["rate_limited"] is True
    assert res["stats"]["contacted"] == 1
    assert res["stats"]["ready"] == 1

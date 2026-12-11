from __future__ import annotations

import httpx
import pytest
from fastapi.testclient import TestClient

from app.api import create_app
from app.audit.email_extractor import EmailExtractor
from app.audit.website_auditor import WebsiteAuditor
from app.config import Settings
from app.db import Database
from app.models import DiscoveredBusiness
from app.outreach.mailer import LocalMockSMTPServer
from app.scanners import ScannerRouter
from app.scanners.mock import MockScanner
from app.worker import CampaignOrchestrator


@pytest.mark.asyncio
async def test_e2e_mock_smtp_persona_and_approval_queue(tmp_path) -> None:
    mock_smtp = LocalMockSMTPServer(host="127.0.0.1", port=0, outbox_dir=tmp_path / "smtp_outbox")
    port = await mock_smtp.start()

    try:
        db = Database(tmp_path / "e2e.db")
        settings = Settings(
            DATABASE_PATH=str(tmp_path / "e2e.db"),
            SCANNER_PROVIDER="mock",
            LLM_PROVIDER="template",
            MAIL_PROVIDER="mock_smtp",
            MOCK_SMTP_HOST="127.0.0.1",
            MOCK_SMTP_PORT=port,
            MOCK_OUTBOX_DIR=str(tmp_path / "smtp_outbox"),
            MY_PROFILE_URL="https://ahsanraza.dev",
            MY_RESUME_URL=None,
            MY_BOOKING_URL=None,
            MY_MAILING_ADDRESS="Park Street, Kolkata, India",
            AUTO_SEND=False,
            DRY_RUN=True,
            MIN_SEND_DELAY_SECONDS=0.0,
            MAX_SEND_DELAY_SECONDS=0.0,
        )

        records = [
            DiscoveredBusiness(
                place_id="e1",
                name="Spice Route Bistro",
                niche="restaurants",
                city="Kolkata",
                country="India",
                website="https://spiceroute.test/",
            ),
            DiscoveredBusiness(
                place_id="e2",
                name="No Email Diner",
                niche="restaurants",
                city="Kolkata",
                country="India",
                website=None,
            ),
        ]
        pages = {
            "https://spiceroute.test/": (
                "<html><head><meta name='viewport' content='width=device-width'>"
                "<title>Spice Route Bistro</title></head>"
                "<body><a href='/contact'>Contact</a>"
                "<a href='mailto:hello@spiceroute.test'>hello@spiceroute.test</a></body></html>"
            )
        }

        def factory():
            def handler(request: httpx.Request) -> httpx.Response:
                u = str(request.url)
                if u in pages:
                    return httpx.Response(200, text=pages[u], request=request)
                return httpx.Response(404, text="", request=request)

            return httpx.AsyncClient(transport=httpx.MockTransport(handler), follow_redirects=True)

        orch = CampaignOrchestrator(
            db=db,
            settings=settings,
            scanner=ScannerRouter(settings, mock_scanner=MockScanner(custom_records=records)),
            auditor=WebsiteAuditor(client_factory=factory),
            email_extractor=EmailExtractor(per_domain_delay_seconds=0.0, client_factory=factory, mx_checker=lambda _d: True),
            skip_send_delays=True,
        )

        # Create campaign in approval mode (AUTO_SEND=false)
        camp = db.create_campaign("Kolkata Dining", "India", ["Kolkata"], ["restaurants"], auto_send=False, dry_run=True)
        await orch.run_campaign_once(camp["id"])

        # Nothing sent yet because AUTO_SEND=false and not approved
        assert len(mock_smtp.received_messages) == 0
        stats = db.get_campaign_stats(camp["id"])
        assert stats.awaiting_approval == 1
        assert stats.no_email_found == 1

        # Approve via FastAPI endpoint and run again
        app = create_app(settings=settings, db=db, start_worker=False)
        with TestClient(app) as client:
            resp = client.post(f"/api/campaigns/{camp['id']}/approve-all")
            assert resp.status_code == 200
            assert resp.json()["approved_count"] == 1

            # Verify CSV export works
            csv_resp = client.get(f"/api/campaigns/{camp['id']}/export")
            assert csv_resp.status_code == 200
            assert "Spice Route Bistro" in csv_resp.text

        # Re-open campaign to running if completed and send approved item
        from app.models import CampaignStatus
        db.set_campaign_status(camp["id"], CampaignStatus.RUNNING)
        await orch.run_campaign_once(camp["id"])

        assert len(mock_smtp.received_messages) == 1
        raw_email = mock_smtp.received_messages[0]["raw"]
        assert "Ahsan Raza" in raw_email
        assert "6290344071" in raw_email
        assert "raza.ahsan91748@gmail.com" in raw_email
        assert "https://ahsanraza.dev" in raw_email
        assert "Resume" not in raw_email  # MY_RESUME_URL was unset
        assert "unsubscribe" in raw_email.lower()
        assert "Park Street, Kolkata, India" in raw_email

        # Check body word count < 150
        biz = db.list_businesses(camp["id"], outreach_status="contacted")[0]
        assert len(biz["draft_body"].split()) < 150
    finally:
        await mock_smtp.stop()

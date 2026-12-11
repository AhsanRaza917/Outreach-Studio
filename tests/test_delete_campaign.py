from __future__ import annotations

from fastapi.testclient import TestClient

from app.api import create_app
from app.config import Settings
from app.db import Database
from app.models import (
    AuditCategory,
    AuditResult,
    CampaignStatus,
    DiscoveredBusiness,
    EmailExtractionResult,
    EmailStatus,
    GeneratedEmail,
)


def _make_client(tmp_path) -> tuple[Database, TestClient]:
    db = Database(tmp_path / "delete_test.db")
    settings = Settings(
        DATABASE_PATH=str(tmp_path / "delete_test.db"),
        SCANNER_PROVIDER="mock",
        LLM_PROVIDER="template",
        DRY_RUN=True,
        AUTO_SEND=False,
    )
    app = create_app(settings=settings, db=db, start_worker=False)
    return db, TestClient(app)


def _seed_campaign_with_records(db: Database, name: str, place_id: str, domain: str) -> str:
    camp = db.create_campaign(name, "India", ["Kolkata"], ["dentists"], auto_send=True, dry_run=True)
    biz_id, _ = db.upsert_discovered_business(
        camp["id"],
        DiscoveredBusiness(
            place_id=place_id,
            name=f"{name} Biz",
            niche="dentists",
            city="Kolkata",
            country="India",
            website=f"https://{domain}",
        ),
    )
    audit = AuditResult(category=AuditCategory.NEEDS_SEO_AI_UPGRADE, notes=["Missing schema"], summary="Missing schema")
    email_res = EmailExtractionResult(email=f"hello@{domain}", email_status=EmailStatus.FOUND)
    draft = GeneratedEmail(
        subject="Idea",
        body="Body",
        followup_subject="Re: Idea",
        followup_body="Followup",
        generator_used="template",
        word_count=2,
    )
    db.save_audit_and_email(biz_id, audit, email_res, draft, auto_approve=True)
    db.claim_next_business_for_send(camp["id"], require_approval=False)
    db.complete_initial_send_success(biz_id, "dry_run", f"<msg-{place_id}>", f"<thr-{place_id}>", True)
    return camp["id"]


def test_delete_campaign_allows_paused_and_completed_only(tmp_path) -> None:
    db, client = _make_client(tmp_path)
    with client:
        paused_id = _seed_campaign_with_records(db, "Paused Camp", "p1", "paused.test")
        completed_id = _seed_campaign_with_records(db, "Completed Camp", "p2", "completed.test")
        running_id = _seed_campaign_with_records(db, "Running Camp", "p3", "running.test")
        db.add_suppression(email="keep@suppressed.test", reason="manual")

        # Running campaign cannot be deleted
        resp_running = client.delete(f"/api/campaigns/{running_id}")
        assert resp_running.status_code == 409
        assert db.get_campaign(running_id) is not None

        # Pause and delete paused campaign
        db.set_campaign_status(paused_id, CampaignStatus.PAUSED)
        resp_paused = client.delete(f"/api/campaigns/{paused_id}")
        assert resp_paused.status_code == 200
        assert resp_paused.json() == {"deleted": True, "id": paused_id}
        assert db.get_campaign(paused_id) is None
        assert db.list_scan_cursors(paused_id) == []
        assert db.list_businesses(paused_id) == []
        assert db.list_send_log(paused_id) == []
        assert db.list_events(paused_id) == []

        # Complete and delete completed campaign
        db.set_campaign_status(completed_id, CampaignStatus.COMPLETED)
        resp_completed = client.delete(f"/api/campaigns/{completed_id}")
        assert resp_completed.status_code == 200
        assert resp_completed.json() == {"deleted": True, "id": completed_id}
        assert db.get_campaign(completed_id) is None

        # Non-existent campaign returns 404
        resp_missing = client.delete(f"/api/campaigns/{completed_id}")
        assert resp_missing.status_code == 404

        # Unrelated running campaign and suppression list remain intact
        assert db.get_campaign(running_id) is not None
        assert len(db.list_businesses(running_id)) == 1
        assert len(db.list_suppressions()) == 1


def test_dashboard_includes_delete_campaign_button_and_confirmation_modal(tmp_path) -> None:
    _, client = _make_client(tmp_path)
    with client:
        resp = client.get("/")
        assert resp.status_code == 200
        html = resp.text
        assert 'id="btnDeleteCampaign"' in html
        assert 'id="deleteCampaignModal"' in html
        assert "deleteSelected()" in html
        assert "confirmDeleteCampaign()" in html

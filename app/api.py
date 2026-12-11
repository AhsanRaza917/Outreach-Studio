from __future__ import annotations

import csv
import io
import logging
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, StreamingResponse
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel

from app.config import Settings, get_settings
from app.db import Database
from app.models import CampaignCreate, CampaignStatus
from app.outreach.mailer import LocalMockSMTPServer
from app.playbooks import PlaybookRegistry
from app.scanners.base import expand_cities
from app.worker import BackgroundWorker

logger = logging.getLogger(__name__)

TEMPLATES_DIR = Path(__file__).resolve().parent / "web" / "templates"


class ApproveDraftBody(BaseModel):
    subject: str | None = None
    body: str | None = None


class SuppressionCreate(BaseModel):
    email: str | None = None
    domain: str | None = None
    reason: str = "manual"


def create_app(
    settings: Settings | None = None,
    db: Database | None = None,
    start_worker: bool = True,
) -> FastAPI:
    cfg = settings or get_settings()
    database = db or Database(cfg.database_path)
    playbooks = PlaybookRegistry(cfg.niches_file)
    worker = BackgroundWorker(db=database, settings=cfg)
    templates = Jinja2Templates(directory=str(TEMPLATES_DIR))

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        mock_smtp: LocalMockSMTPServer | None = None
        if start_worker:
            if cfg.mail_provider == "mock_smtp" and cfg.mock_smtp_host in ("127.0.0.1", "localhost"):
                try:
                    mock_smtp = LocalMockSMTPServer(
                        host=cfg.mock_smtp_host,
                        port=cfg.mock_smtp_port,
                        outbox_dir=cfg.mock_outbox_dir,
                    )
                    await mock_smtp.start()
                    logger.info("Embedded LocalMockSMTPServer listening on %s:%s", cfg.mock_smtp_host, mock_smtp.port)
                except OSError as exc:
                    logger.info("LocalMockSMTPServer port %s already bound (%s); using existing listener.", cfg.mock_smtp_port, exc)
                    mock_smtp = None
            worker.start()
        try:
            yield
        finally:
            if start_worker:
                await worker.stop()
            if mock_smtp is not None:
                await mock_smtp.stop()

    app = FastAPI(title="Outreach Studio", version="1.0.0", lifespan=lifespan)
    app.state.db = database
    app.state.settings = cfg
    app.state.playbooks = playbooks
    app.state.worker = worker

    @app.get("/", response_class=HTMLResponse)
    async def dashboard(request: Request) -> HTMLResponse:
        return templates.TemplateResponse(
            request=request,
            name="dashboard.html",
            context={"sender_name": cfg.sender_name},
        )

    @app.get("/api/config")
    async def get_config_status() -> dict[str, Any]:
        counts = database.get_send_counts()
        return {
            "sender_name": cfg.sender_name,
            "sender_email": cfg.sender_email,
            "sender_phone": cfg.sender_phone,
            "my_profile_url_set": bool(cfg.my_profile_url),
            "my_resume_url_set": bool(cfg.my_resume_url),
            "my_booking_url_set": bool(cfg.my_booking_url),
            "my_mailing_address": cfg.my_mailing_address,
            "scanner_provider": cfg.scanner_provider,
            "google_places_configured": bool(cfg.google_places_api_key),
            "geoapify_configured": bool(cfg.geoapify_api_key),
            "llm_provider": cfg.llm_provider,
            "llm_configured": bool(cfg.gemini_api_key or cfg.openai_api_key),
            "mail_provider": cfg.mail_provider,
            "auto_send_default": cfg.auto_send,
            "dry_run_default": cfg.dry_run,
            "daily_send_cap": cfg.daily_send_cap,
            "hourly_send_cap": cfg.hourly_send_cap,
            "send_counts": counts,
            "available_niches": playbooks.list_keys(),
        }

    @app.get("/api/campaigns")
    async def list_campaigns() -> list[dict[str, Any]]:
        camps = database.list_campaigns()
        return [
            {**c, "stats": database.get_campaign_stats(c["id"]).model_dump()}
            for c in camps
        ]

    @app.post("/api/campaigns")
    async def create_campaign(payload: CampaignCreate) -> dict[str, Any]:
        cities = expand_cities(payload.country, payload.cities, payload.nationwide_grid)
        niches = [n.strip() for n in payload.niches if n.strip()]
        if not niches:
            raise HTTPException(status_code=400, detail="At least one niche is required.")
        camp = database.create_campaign(
            name=payload.name,
            country=payload.country,
            cities=cities,
            niches=niches,
            auto_send=cfg.auto_send if payload.auto_send is None else payload.auto_send,
            dry_run=cfg.dry_run if payload.dry_run is None else payload.dry_run,
            status=CampaignStatus.RUNNING,
        )
        return {**camp, "stats": database.get_campaign_stats(camp["id"]).model_dump()}

    @app.get("/api/campaigns/{campaign_id}")
    async def get_campaign(campaign_id: str) -> dict[str, Any]:
        camp = database.get_campaign(campaign_id)
        if not camp:
            raise HTTPException(status_code=404, detail="Campaign not found")
        return {
            **camp,
            "stats": database.get_campaign_stats(campaign_id).model_dump(),
            "cursors": database.list_scan_cursors(campaign_id),
        }

    @app.post("/api/campaigns/{campaign_id}/pause")
    async def pause_campaign(campaign_id: str) -> dict[str, Any]:
        camp = database.get_campaign(campaign_id)
        if not camp:
            raise HTTPException(status_code=404, detail="Campaign not found")
        updated = database.set_campaign_status(campaign_id, CampaignStatus.PAUSED, "Paused via Web Dashboard")
        return {**updated, "stats": database.get_campaign_stats(campaign_id).model_dump()}  # type: ignore[arg-type]

    @app.post("/api/campaigns/{campaign_id}/resume")
    async def resume_campaign(campaign_id: str) -> dict[str, Any]:
        camp = database.get_campaign(campaign_id)
        if not camp:
            raise HTTPException(status_code=404, detail="Campaign not found")
        updated = database.set_campaign_status(campaign_id, CampaignStatus.RUNNING, "Resumed via Web Dashboard")
        return {**updated, "stats": database.get_campaign_stats(campaign_id).model_dump()}  # type: ignore[arg-type]

    @app.delete("/api/campaigns/{campaign_id}")
    async def delete_campaign(campaign_id: str) -> dict[str, Any]:
        try:
            deleted = database.delete_campaign(campaign_id)
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        if not deleted:
            raise HTTPException(status_code=404, detail="Campaign not found")
        return {"deleted": True, "id": campaign_id}

    @app.post("/api/campaigns/{campaign_id}/approve-all")
    async def approve_all_drafts(campaign_id: str) -> dict[str, Any]:
        camp = database.get_campaign(campaign_id)
        if not camp:
            raise HTTPException(status_code=404, detail="Campaign not found")
        count = database.approve_all_ready(campaign_id)
        return {"approved_count": count}

    @app.get("/api/campaigns/{campaign_id}/businesses")
    async def list_campaign_businesses(
        campaign_id: str,
        outreach_status: str | None = Query(default=None),
        audit_category: str | None = Query(default=None),
        email_status: str | None = Query(default=None),
        limit: int = Query(default=200, ge=1, le=1000),
    ) -> list[dict[str, Any]]:
        return database.list_businesses(
            campaign_id=campaign_id,
            outreach_status=outreach_status or None,
            audit_category=audit_category or None,
            email_status=email_status or None,
            limit=limit,
        )

    @app.get("/api/campaigns/{campaign_id}/export")
    async def export_campaign_csv(campaign_id: str) -> StreamingResponse:
        camp = database.get_campaign(campaign_id)
        if not camp:
            raise HTTPException(status_code=404, detail="Campaign not found")
        rows = database.list_businesses(campaign_id=campaign_id, limit=10000)
        buf = io.StringIO()
        writer = csv.writer(buf)
        writer.writerow([
            "id", "name", "niche", "city", "country", "phone", "website",
            "audit_category", "audit_summary", "email", "email_status",
            "outreach_status", "approved", "skip_reason", "draft_subject",
            "contacted_at", "followup_sent_at", "last_error",
        ])
        for r in rows:
            writer.writerow([
                r["id"], r["name"], r["niche"], r["city"], r["country"],
                r["phone"], r["website"], r["audit_category"], r["audit_summary"],
                r["email"], r["email_status"], r["outreach_status"], r["approved"],
                r["skip_reason"], r["draft_subject"], r["contacted_at"],
                r["followup_sent_at"], r["last_error"],
            ])
        buf.seek(0)
        return StreamingResponse(
            iter([buf.getvalue()]),
            media_type="text/csv",
            headers={"Content-Disposition": f'attachment; filename="campaign_{campaign_id}.csv"'},
        )

    @app.post("/api/businesses/{business_id}/approve")
    async def approve_business(business_id: str, payload: ApproveDraftBody | None = None) -> dict[str, Any]:
        updated = database.approve_business(
            business_id,
            subject=payload.subject if payload else None,
            body=payload.body if payload else None,
        )
        if not updated:
            raise HTTPException(status_code=404, detail="Business not found")
        return updated

    @app.post("/api/businesses/{business_id}/skip")
    async def skip_business(business_id: str) -> dict[str, Any]:
        updated = database.skip_business(business_id, reason="skipped_via_dashboard")
        if not updated:
            raise HTTPException(status_code=404, detail="Business not found")
        return updated

    @app.post("/api/businesses/{business_id}/replied")
    async def mark_business_replied(business_id: str) -> dict[str, Any]:
        updated = database.mark_replied(business_id)
        if not updated:
            raise HTTPException(status_code=404, detail="Business not found")
        return updated

    @app.get("/api/suppressions")
    async def list_suppressions() -> list[dict[str, Any]]:
        return database.list_suppressions()

    @app.post("/api/suppressions")
    async def add_suppression(payload: SuppressionCreate) -> dict[str, Any]:
        try:
            return database.add_suppression(email=payload.email, domain=payload.domain, reason=payload.reason)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.delete("/api/suppressions/{suppression_id}")
    async def delete_suppression(suppression_id: int) -> dict[str, bool]:
        ok = database.remove_suppression(suppression_id)
        if not ok:
            raise HTTPException(status_code=404, detail="Suppression entry not found")
        return {"deleted": True}

    @app.get("/api/send-log")
    async def list_send_log(campaign_id: str | None = Query(default=None), limit: int = Query(default=100)) -> list[dict[str, Any]]:
        return database.list_send_log(campaign_id=campaign_id, limit=limit)

    @app.get("/api/events")
    async def list_events(campaign_id: str | None = Query(default=None), limit: int = Query(default=100)) -> list[dict[str, Any]]:
        return database.list_events(campaign_id=campaign_id, limit=limit)

    return app


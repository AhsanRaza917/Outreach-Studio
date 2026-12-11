from __future__ import annotations

import asyncio
import csv
import json
from pathlib import Path

import click
import uvicorn

from app.config import Settings, get_settings
from app.db import Database
from app.models import CampaignStatus
from app.outreach.mailer import LocalMockSMTPServer, MailDeliveryError, Mailer
from app.scanners.base import expand_cities
from app.worker import CampaignOrchestrator


def _get_db() -> Database:
    settings = get_settings()
    return Database(settings.database_path)


def _execute_campaign_foreground(
    db: Database,
    settings: Settings,
    campaign_id: str,
    dry_run: bool,
    max_steps: int | None = None,
    no_delays: bool = False,
) -> dict:
    db.recover_stale_sending()

    async def _run() -> dict:
        mock_server: LocalMockSMTPServer | None = None
        run_settings = settings
        if settings.mail_provider == "mock_smtp":
            mock_server = LocalMockSMTPServer(
                host=settings.mock_smtp_host,
                port=0,
                outbox_dir=settings.mock_outbox_dir,
            )
            port = await mock_server.start()
            run_settings = settings.model_copy(update={"mock_smtp_port": port})
        try:
            orch = CampaignOrchestrator(
                db=db,
                settings=run_settings,
                skip_send_delays=no_delays or dry_run,
            )
            return await orch.run_campaign_once(campaign_id, max_steps=max_steps)
        finally:
            if mock_server is not None:
                await mock_server.stop()

    return asyncio.run(_run())


@click.group()
def cli() -> None:
    """Outreach Studio CLI — Business discovery, SEO/AI auditing, and tailored email outreach."""


@cli.command()
@click.option("--host", default=None, help="Bind host (defaults to APP_HOST from .env)")
@click.option("--port", default=None, type=int, help="Bind port (defaults to APP_PORT from .env)")
def serve(host: str | None, port: int | None) -> None:
    """Start the local Web Dashboard and background outreach worker."""
    settings = get_settings()
    uvicorn.run(
        "app.api:create_app",
        factory=True,
        host=host or settings.app_host,
        port=port or settings.app_port,
        reload=False,
    )


@cli.command()
@click.option("--campaign-id", default=None, help="Existing campaign ID to run instead of creating a new one.")
@click.option("--name", default="Outreach Campaign", help="Campaign name (when creating new).")
@click.option("--country", default="India", help="Target country.")
@click.option("--cities", default="", help="Comma-separated list of cities.")
@click.option("--niches", default="dentists,restaurants", help="Comma-separated target niches.")
@click.option("--nationwide", is_flag=True, help="Expand to nationwide city grid.")
@click.option("--auto-send/--approval-queue", default=None, help="Override AUTO_SEND mode.")
@click.option("--dry-run/--live", default=None, help="Override DRY_RUN mode.")
@click.option("--scanner", type=click.Choice(["auto", "google_places", "geoapify", "overpass", "mock"]), default=None)
@click.option("--max-steps", default=None, type=int, help="Stop after N pipeline steps (optional).")
@click.option("--no-delays", is_flag=True, help="Skip inter-email randomized delays (useful for dry-run tests).")
def start(
    campaign_id: str | None,
    name: str,
    country: str,
    cities: str,
    niches: str,
    nationwide: bool,
    auto_send: bool | None,
    dry_run: bool | None,
    scanner: str | None,
    max_steps: int | None,
    no_delays: bool,
) -> None:
    """Create and run a campaign (or run an existing campaign) in the foreground."""
    settings = get_settings()
    if scanner:
        settings = settings.model_copy(update={"scanner_provider": scanner})
    db = Database(settings.database_path)
    db.recover_stale_sending()

    if campaign_id:
        camp = db.get_campaign(campaign_id)
        if not camp:
            raise click.ClickException(f"Campaign '{campaign_id}' not found.")
        if camp["status"] == CampaignStatus.PAUSED.value:
            camp = db.set_campaign_status(campaign_id, CampaignStatus.RUNNING, "Started via CLI")
    else:
        city_list = [c.strip() for c in cities.split(",") if c.strip()]
        niche_list = [n.strip() for n in niches.split(",") if n.strip()]
        expanded = expand_cities(country, city_list, nationwide_grid=nationwide)
        camp = db.create_campaign(
            name=name,
            country=country,
            cities=expanded,
            niches=niche_list,
            auto_send=settings.auto_send if auto_send is None else auto_send,
            dry_run=settings.dry_run if dry_run is None else dry_run,
            status=CampaignStatus.RUNNING,
        )

    assert camp is not None
    click.echo(f"Running campaign {camp['id']} ({camp['name']}) | dry_run={camp['dry_run']} | auto_send={camp['auto_send']}")
    result = _execute_campaign_foreground(
        db=db,
        settings=settings,
        campaign_id=camp["id"],
        dry_run=bool(camp["dry_run"]),
        max_steps=max_steps,
        no_delays=no_delays,
    )
    click.echo(json.dumps(result["stats"], indent=2))


@cli.command()
@click.argument("campaign_id")
def pause(campaign_id: str) -> None:
    """Pause a running campaign cleanly (preserves cursors and uncontacted queue)."""
    db = _get_db()
    camp = db.get_campaign(campaign_id)
    if not camp:
        raise click.ClickException(f"Campaign '{campaign_id}' not found.")
    db.set_campaign_status(campaign_id, CampaignStatus.PAUSED, "Paused via CLI")
    click.echo(f"Campaign {campaign_id} paused.")


@cli.command()
@click.argument("campaign_id")
@click.option("--run-now", is_flag=True, help="Immediately run resumed campaign in foreground.")
@click.option("--no-delays", is_flag=True, help="Skip inter-email delays when --run-now is used.")
def resume(campaign_id: str, run_now: bool, no_delays: bool) -> None:
    """Resume a paused campaign from its exact scan cursors and uncontacted queue."""
    settings = get_settings()
    db = Database(settings.database_path)
    camp = db.get_campaign(campaign_id)
    if not camp:
        raise click.ClickException(f"Campaign '{campaign_id}' not found.")
    db.set_campaign_status(campaign_id, CampaignStatus.RUNNING, "Resumed via CLI")
    click.echo(f"Campaign {campaign_id} resumed.")
    if run_now:
        result = _execute_campaign_foreground(
            db=db,
            settings=settings,
            campaign_id=campaign_id,
            dry_run=bool(camp["dry_run"]),
            no_delays=no_delays,
        )
        click.echo(json.dumps(result["stats"], indent=2))


@cli.command()
@click.option("--verify-smtp", is_flag=True, help="Test live SMTP login without sending an email.")
def check(verify_smtp: bool) -> None:
    """Inspect active .env configuration and optionally verify SMTP login."""
    settings = get_settings()
    summary = {
        "sender_name": settings.sender_name,
        "sender_email": settings.sender_email,
        "mail_provider": settings.mail_provider,
        "smtp_host": settings.smtp_host,
        "smtp_port": settings.smtp_port,
        "smtp_username_set": bool(settings.smtp_username),
        "smtp_password_set": bool(settings.smtp_password),
        "resend_api_key_set": bool(settings.resend_api_key),
        "scanner_provider": settings.scanner_provider,
        "google_places_configured": bool(settings.google_places_api_key),
        "geoapify_configured": bool(settings.geoapify_api_key),
        "llm_provider": settings.llm_provider,
        "llm_configured": bool(settings.gemini_api_key or settings.openai_api_key),
        "dry_run": settings.dry_run,
        "auto_send": settings.auto_send,
        "daily_send_cap": settings.daily_send_cap,
        "hourly_send_cap": settings.hourly_send_cap,
    }
    click.echo(json.dumps(summary, indent=2))
    if verify_smtp:
        mailer = Mailer(settings)
        try:
            asyncio.run(mailer.verify_smtp_connection())
            click.echo("SMTP verification succeeded.")
        except MailDeliveryError as exc:
            raise click.ClickException(str(exc)) from exc


@cli.command()
@click.argument("campaign_id", required=False)
def status(campaign_id: str | None) -> None:
    """Show status for all campaigns or a specific campaign."""
    db = _get_db()
    if not campaign_id:
        camps = db.list_campaigns()
        if not camps:
            click.echo("No campaigns found.")
            return
        for c in camps:
            s = db.get_campaign_stats(c["id"])
            click.echo(
                f"{c['id']} | {c['name']} | {c['status']} | scanned={s.scanned} eligible={s.eligible} "
                f"contacted={s.contacted} remaining={s.remaining} failed={s.failed} cursors={s.cursors_completed}/{s.cursors_total}"
            )
        return

    camp = db.get_campaign(campaign_id)
    if not camp:
        raise click.ClickException(f"Campaign '{campaign_id}' not found.")
    stats = db.get_campaign_stats(campaign_id)
    cursors = db.list_scan_cursors(campaign_id)
    click.echo(json.dumps({"campaign": camp, "stats": stats.model_dump(), "cursors": cursors}, indent=2))


@cli.command()
@click.argument("campaign_id")
@click.option("--business-id", default=None, help="Approve a single business ID.")
@click.option("--all", "approve_all", is_flag=True, help="Approve all pending ready drafts.")
def approve(campaign_id: str, business_id: str | None, approve_all: bool) -> None:
    """Approve queued email drafts when AUTO_SEND=false."""
    db = _get_db()
    if approve_all:
        cnt = db.approve_all_ready(campaign_id)
        click.echo(f"Approved {cnt} draft(s) in campaign {campaign_id}.")
    elif business_id:
        res = db.approve_business(business_id)
        if not res:
            raise click.ClickException(f"Business '{business_id}' not found.")
        click.echo(f"Approved business {business_id} ({res['name']}).")
    else:
        raise click.ClickException("Specify --business-id or --all.")


@cli.group()
def suppress() -> None:
    """Manage the permanent do_not_contact suppression list."""


@suppress.command("add")
@click.option("--email", default=None, help="Email address to suppress.")
@click.option("--domain", default=None, help="Domain to suppress.")
@click.option("--reason", default="manual_cli", help="Reason for suppression.")
def suppress_add(email: str | None, domain: str | None, reason: str) -> None:
    db = _get_db()
    res = db.add_suppression(email=email, domain=domain, reason=reason)
    click.echo(json.dumps(res, indent=2))


@suppress.command("list")
def suppress_list() -> None:
    db = _get_db()
    click.echo(json.dumps(db.list_suppressions(), indent=2))


@cli.command()
@click.argument("campaign_id")
@click.option("--out", "output_path", required=True, help="Output file path (.csv or .json).")
def export(campaign_id: str, output_path: str) -> None:
    """Export all businesses and outreach statuses for a campaign."""
    db = _get_db()
    camp = db.get_campaign(campaign_id)
    if not camp:
        raise click.ClickException(f"Campaign '{campaign_id}' not found.")
    rows = db.list_businesses(campaign_id=campaign_id, limit=50000)
    out = Path(output_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    if out.suffix.lower() == ".json":
        out.write_text(json.dumps(rows, indent=2), encoding="utf-8")
    else:
        with out.open("w", newline="", encoding="utf-8") as f:
            writer = csv.writer(f)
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
    click.echo(f"Exported {len(rows)} record(s) to {out}")


if __name__ == "__main__":
    cli()

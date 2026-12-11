from __future__ import annotations

import asyncio
import logging
from typing import Any

from app.audit.email_extractor import EmailExtractor
from app.audit.website_auditor import WebsiteAuditor
from app.config import Settings
from app.db import Database
from app.models import (
    AuditCategory,
    CampaignStatus,
    DiscoveredBusiness,
    EmailStatus,
    OutreachStatus,
    ScanCursorStatus,
)
from app.outreach.generator import EmailGenerator
from app.outreach.guardrails import GuardrailChecker, RateLimitError
from app.outreach.mailer import MailDeliveryError, Mailer
from app.playbooks import PlaybookRegistry
from app.scanners import ScannerRouter

logger = logging.getLogger(__name__)


class CampaignOrchestrator:
    """Executes discovery, auditing, drafting, and guarded sending step-by-step with clean pause/resume."""

    def __init__(
        self,
        db: Database,
        settings: Settings,
        playbooks: PlaybookRegistry | None = None,
        scanner: ScannerRouter | None = None,
        auditor: WebsiteAuditor | None = None,
        email_extractor: EmailExtractor | None = None,
        generator: EmailGenerator | None = None,
        mailer: Mailer | None = None,
        guardrails: GuardrailChecker | None = None,
        skip_send_delays: bool = False,
    ) -> None:
        self.db = db
        self.settings = settings
        self.playbooks = playbooks or PlaybookRegistry(settings.niches_file)
        self.scanner = scanner or ScannerRouter(settings)
        self.auditor = auditor or WebsiteAuditor(
            timeout_seconds=settings.audit_timeout_seconds,
            slow_load_threshold_ms=settings.slow_load_threshold_ms,
            user_agent=settings.user_agent,
        )
        self.email_extractor = email_extractor or EmailExtractor(
            timeout_seconds=settings.audit_timeout_seconds,
            per_domain_delay_seconds=settings.per_domain_delay_seconds,
            respect_robots_txt=settings.respect_robots_txt,
            require_mx_validation=settings.require_mx_validation,
            user_agent=settings.user_agent,
        )
        self.generator = generator or EmailGenerator(settings)
        self.mailer = mailer or Mailer(settings)
        self.guardrails = guardrails or GuardrailChecker(db, settings)
        self.skip_send_delays = skip_send_delays

    def _is_running(self, campaign_id: str) -> bool:
        camp = self.db.get_campaign(campaign_id)
        return bool(camp and camp["status"] == CampaignStatus.RUNNING.value)

    async def step_scan_one_page(self, campaign_id: str) -> bool:
        """Scan one cursor page. Returns True if work was performed."""
        camp = self.db.get_campaign(campaign_id)
        if not camp or camp["status"] != CampaignStatus.RUNNING.value:
            return False

        cursor = self.db.get_next_scan_cursor(campaign_id)
        if not cursor:
            return False

        niche = cursor["niche"]
        city = cursor["city"]
        playbook = self.playbooks.resolve(niche)
        preferred_adapter = None if cursor["adapter"] == "auto" else cursor["adapter"]

        try:
            page = await self.scanner.scan_page(
                city=city,
                country=camp["country"],
                niche=niche,
                playbook=playbook,
                page_token=cursor["page_token"],
                grid_index=int(cursor["grid_index"]),
                preferred_adapter=preferred_adapter,
                max_results=min(40, self.settings.scan_max_results_per_query),
            )
        except Exception as exc:
            err_msg = str(exc).strip() or type(exc).__name__
            logger.exception("Scan failed for campaign=%s city=%s niche=%s: %s", campaign_id, city, niche, err_msg)
            self.db.record_event(
                campaign_id=campaign_id,
                event_type="scan_error",
                detail=f"Scan failed for {city}/{niche}: {err_msg}",
            )
            return False

        added = 0
        for biz in page.businesses:
            _, inserted = self.db.upsert_discovered_business(campaign_id, biz)
            if inserted:
                added += 1

        next_status = ScanCursorStatus.COMPLETED if page.exhausted else ScanCursorStatus.IN_PROGRESS
        self.db.update_scan_cursor(
            cursor_id=int(cursor["id"]),
            status=next_status,
            page_token=page.next_page_token,
            grid_index=page.next_grid_index,
            adapter=page.adapter_used,
            added_results=added,
        )
        return True

    async def step_audit_one_business(self, campaign_id: str) -> bool:
        """Audit and detect email + generate draft for one discovered business."""
        camp = self.db.get_campaign(campaign_id)
        if not camp or camp["status"] != CampaignStatus.RUNNING.value:
            return False

        biz = self.db.get_next_unaudited_business(campaign_id)
        if not biz:
            return False

        try:
            audit_res, homepage_html = await self.auditor.audit(biz["website"])
            email_res = await self.email_extractor.extract_from_website(
                biz["website"],
                homepage_html=homepage_html,
                final_url=audit_res.final_url,
            )

            draft = None
            if (
                email_res.email_status == EmailStatus.FOUND
                and email_res.email
                and audit_res.category != AuditCategory.WELL_OPTIMIZED
            ):
                playbook = self.playbooks.resolve(biz["niche"])
                disc_biz = DiscoveredBusiness(
                    place_id=biz["place_id"],
                    name=biz["name"],
                    niche=biz["niche"],
                    city=biz["city"],
                    country=biz["country"],
                    address=biz["address"],
                    phone=biz["phone"],
                    website=biz["website"],
                    google_maps_url=biz["google_maps_url"],
                    source=biz["source"],
                )
                draft = await self.generator.generate(disc_biz, audit_res, playbook)

            self.db.save_audit_and_email(
                business_id=biz["id"],
                audit=audit_res,
                email_res=email_res,
                draft=draft,
                auto_approve=bool(camp["auto_send"]),
            )
        except Exception as exc:
            logger.exception("Audit failed for business=%s (%s): %s", biz["id"], biz["name"], exc)
            self.db.mark_audit_error(biz["id"], str(exc))
        return True

    async def step_send_one_email(
        self,
        campaign_id: str,
        stop_event: asyncio.Event | None = None,
    ) -> tuple[bool, bool]:
        """Claim and send one initial email (or due follow-up).

        Returns (sent_or_processed, rate_limited).
        """
        camp = self.db.get_campaign(campaign_id)
        if not camp or camp["status"] != CampaignStatus.RUNNING.value:
            return False, False

        require_approval = not bool(camp["auto_send"])
        claimed = self.db.claim_next_business_for_send(campaign_id, require_approval=require_approval)
        is_followup = False

        if not claimed and self.settings.follow_up_enabled:
            claimed = self.db.claim_next_followup_for_send(campaign_id, self.settings.follow_up_days)
            is_followup = bool(claimed)

        if not claimed:
            return False, False

        recipient = str(claimed["email"])
        try:
            self.guardrails.check_can_send(recipient)
        except RateLimitError as exc:
            if exc.limit_type == "suppressed":
                self.db.complete_send_failure(claimed["id"], str(exc), revert_to_ready=False)
                return True, False
            # Rate cap reached before sending: safely revert to ready/contacted
            if is_followup:
                # Revert follow-up claim back to contacted
                with self.db.transaction(immediate=True) as conn:
                    conn.execute(
                        "UPDATE businesses SET outreach_status = 'contacted', last_error = ? WHERE id = ?",
                        (str(exc), claimed["id"]),
                    )
            else:
                self.db.complete_send_failure(claimed["id"], str(exc), revert_to_ready=True)
            return False, True

        subject = claimed["followup_subject"] if is_followup else claimed["draft_subject"]
        body = claimed["followup_body"] if is_followup else claimed["draft_body"]

        try:
            receipt = await self.mailer.send(
                to_email=recipient,
                subject=str(subject),
                body=str(body),
                dry_run_override=bool(camp["dry_run"]),
                thread_id=claimed["thread_id"] if is_followup else None,
            )
        except MailDeliveryError as exc:
            self.db.complete_send_failure(
                claimed["id"],
                str(exc),
                revert_to_ready=False,
                mark_bounced=exc.is_bounce,
            )
            return True, False
        except Exception as exc:
            self.db.complete_send_failure(claimed["id"], str(exc), revert_to_ready=False)
            return True, False

        if is_followup:
            self.db.complete_followup_send_success(
                business_id=claimed["id"],
                provider=receipt.provider,
                provider_message_id=receipt.message_id,
                thread_id=receipt.thread_id,
                dry_run=receipt.dry_run,
            )
        else:
            self.db.complete_initial_send_success(
                business_id=claimed["id"],
                provider=receipt.provider,
                provider_message_id=receipt.message_id,
                thread_id=receipt.thread_id,
                dry_run=receipt.dry_run,
            )

        if not self.skip_send_delays:
            await self.guardrails.wait_between_sends(stop_event)

        return True, False

    async def run_campaign_once(
        self,
        campaign_id: str,
        stop_event: asyncio.Event | None = None,
        max_steps: int | None = None,
    ) -> dict[str, Any]:
        """Run a campaign forward cleanly until paused, rate-limited, or completed/idle."""
        steps = 0
        rate_limited = False

        while True:
            if stop_event and stop_event.is_set():
                break
            if not self._is_running(campaign_id):
                break
            if max_steps is not None and steps >= max_steps:
                break

            did_work = False

            # Priority 1: audit newly discovered businesses so queue stays fresh
            if await self.step_audit_one_business(campaign_id):
                did_work = True
                steps += 1
                if not self._is_running(campaign_id) or (stop_event and stop_event.is_set()):
                    break

            # Priority 2: send one ready/approved email (or due follow-up)
            if max_steps is None or steps < max_steps:
                sent, limited = await self.step_send_one_email(campaign_id, stop_event=stop_event)
                if limited:
                    rate_limited = True
                    break
                if sent:
                    did_work = True
                    steps += 1
                    if not self._is_running(campaign_id) or (stop_event and stop_event.is_set()):
                        break

            # Priority 3: scan one cursor page if we still have pending cursors
            if (max_steps is None or steps < max_steps) and self._is_running(campaign_id):
                if await self.step_scan_one_page(campaign_id):
                    did_work = True
                    steps += 1

            if not did_work:
                # Check if campaign is truly finished
                stats = self.db.get_campaign_stats(campaign_id)
                camp = self.db.get_campaign(campaign_id)
                if (
                    camp
                    and camp["status"] == CampaignStatus.RUNNING.value
                    and stats.cursors_completed >= stats.cursors_total
                    and stats.remaining == 0
                ):
                    self.db.set_campaign_status(
                        campaign_id,
                        CampaignStatus.COMPLETED,
                        detail="All location/niche cursors scanned and outreach queue processed.",
                    )
                break

        return {
            "campaign": self.db.get_campaign(campaign_id),
            "stats": self.db.get_campaign_stats(campaign_id).model_dump(),
            "steps_executed": steps,
            "rate_limited": rate_limited,
        }


class BackgroundWorker:
    """Async background loop used by the FastAPI server to process all running campaigns."""

    def __init__(self, db: Database, settings: Settings) -> None:
        self.db = db
        self.settings = settings
        self.orchestrator = CampaignOrchestrator(db=db, settings=settings)
        self._stop_event = asyncio.Event()
        self._task: asyncio.Task[None] | None = None
        self._scan_backoff_until: dict[str, float] = {}
        self._scan_failures: dict[str, int] = {}

    def start(self) -> None:
        recovered = self.db.recover_stale_sending()
        if recovered:
            logger.warning("Recovered %d stale 'sending' business(es) from prior crash.", recovered)
        if self._task is None or self._task.done():
            self._stop_event.clear()
            self._task = asyncio.create_task(self._loop(), name="outreach-worker")

    async def stop(self) -> None:
        self._stop_event.set()
        if self._task is not None:
            try:
                await asyncio.wait_for(self._task, timeout=10.0)
            except asyncio.TimeoutError:
                self._task.cancel()
            self._task = None

    async def _loop(self) -> None:
        while not self._stop_event.is_set():
            did_any = False
            try:
                campaigns = self.db.list_campaigns()
                for camp in campaigns:
                    if self._stop_event.is_set():
                        break
                    if camp["status"] != CampaignStatus.RUNNING.value:
                        continue
                    cid = camp["id"]
                    if await self.orchestrator.step_audit_one_business(cid):
                        did_any = True
                    sent, limited = await self.orchestrator.step_send_one_email(cid, stop_event=self._stop_event)
                    if sent:
                        did_any = True
                    if not limited:
                        import time as _time
                        now_mono = _time.monotonic()
                        if now_mono >= self._scan_backoff_until.get(cid, 0.0):
                            has_pending = self.db.get_next_scan_cursor(cid) is not None
                            if has_pending:
                                if await self.orchestrator.step_scan_one_page(cid):
                                    did_any = True
                                    self._scan_failures[cid] = 0
                                    self._scan_backoff_until[cid] = 0.0
                                else:
                                    fails = self._scan_failures.get(cid, 0) + 1
                                    self._scan_failures[cid] = fails
                                    wait_s = min(120.0, 5.0 * (2 ** (fails - 1)))
                                    self._scan_backoff_until[cid] = now_mono + wait_s

                    # Mark completed when done
                    stats = self.db.get_campaign_stats(cid)
                    latest = self.db.get_campaign(cid)
                    if (
                        latest
                        and latest["status"] == CampaignStatus.RUNNING.value
                        and stats.cursors_completed >= stats.cursors_total
                        and stats.remaining == 0
                    ):
                        self.db.set_campaign_status(
                            cid,
                            CampaignStatus.COMPLETED,
                            detail="All cursors scanned and outreach queue processed.",
                        )
            except Exception as exc:
                logger.exception("Background worker error: %s", exc)

            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=0.5 if did_any else 2.5)
            except asyncio.TimeoutError:
                pass

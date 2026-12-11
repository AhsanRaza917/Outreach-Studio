from __future__ import annotations

import json
import re
import sqlite3
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator
from urllib.parse import urlparse

from app.models import (
    AuditCategory,
    AuditResult,
    CampaignStats,
    CampaignStatus,
    DiscoveredBusiness,
    EmailExtractionResult,
    EmailStatus,
    GeneratedEmail,
    OutreachStatus,
    ScanCursorStatus,
)

SOCIAL_ONLY_DOMAINS = {
    "facebook.com",
    "m.facebook.com",
    "fb.com",
    "instagram.com",
    "linktr.ee",
    "linktree.com",
    "tiktok.com",
    "youtube.com",
    "youtu.be",
    "twitter.com",
    "x.com",
    "linkedin.com",
    "wa.me",
    "whatsapp.com",
    "yelp.com",
    "zomato.com",
    "swiggy.com",
    "ubereats.com",
    "doordash.com",
    "justdial.com",
    "sulekha.com",
    "sites.google.com",
    "business.site",
}


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def normalize_domain(url_or_domain: str | None) -> str | None:
    if not url_or_domain:
        return None
    raw = url_or_domain.strip().lower()
    if not raw:
        return None
    if "@" in raw and "://" not in raw:
        raw = raw.split("@", 1)[1]
    if "://" not in raw:
        raw = f"https://{raw}"
    try:
        parsed = urlparse(raw)
        host = (parsed.hostname or "").lower().strip(".")
    except Exception:
        return None
    if host.startswith("www."):
        host = host[4:]
    return host or None


def is_social_domain(domain: str | None) -> bool:
    if not domain:
        return False
    d = domain.lower().strip(".")
    if d.startswith("www."):
        d = d[4:]
    return any(d == sd or d.endswith(f".{sd}") for sd in SOCIAL_ONLY_DOMAINS)


def _slug(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", value.lower()).strip()


def make_dedup_key(
    name: str,
    city: str,
    website: str | None = None,
    place_id: str | None = None,
) -> str:
    domain = normalize_domain(website)
    if domain and not is_social_domain(domain):
        return f"domain:{domain}"
    norm_name = _slug(name)
    norm_city = _slug(city)
    if norm_name and norm_city:
        return f"namecity:{norm_name}|{norm_city}"
    if place_id:
        return f"place:{place_id.strip()}"
    return f"name:{norm_name or uuid.uuid4().hex}"


class Database:
    def __init__(self, db_path: str | Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.init_schema()

    def connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(
            str(self.db_path),
            timeout=30.0,
            isolation_level=None,  # explicit transaction control
            check_same_thread=False,
        )
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        conn.execute("PRAGMA foreign_keys=ON;")
        conn.execute("PRAGMA busy_timeout=10000;")
        return conn

    @contextmanager
    def transaction(self, immediate: bool = False) -> Iterator[sqlite3.Connection]:
        conn = self.connect()
        try:
            conn.execute("BEGIN IMMEDIATE;" if immediate else "BEGIN;")
            yield conn
            if conn.in_transaction:
                conn.execute("COMMIT;")
        except Exception:
            try:
                if conn.in_transaction:
                    conn.execute("ROLLBACK;")
            except sqlite3.Error:
                pass
            raise
        finally:
            conn.close()

    def init_schema(self) -> None:
        conn = self.connect()
        try:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS campaigns (
                    id TEXT PRIMARY KEY,
                    name TEXT NOT NULL,
                    country TEXT NOT NULL,
                    cities_json TEXT NOT NULL,
                    niches_json TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'running',
                    auto_send INTEGER NOT NULL DEFAULT 0,
                    dry_run INTEGER NOT NULL DEFAULT 1,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS scan_cursors (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    campaign_id TEXT NOT NULL REFERENCES campaigns(id) ON DELETE CASCADE,
                    city TEXT NOT NULL,
                    niche TEXT NOT NULL,
                    adapter TEXT NOT NULL DEFAULT 'auto',
                    page_token TEXT,
                    grid_index INTEGER NOT NULL DEFAULT 0,
                    status TEXT NOT NULL DEFAULT 'pending',
                    results_count INTEGER NOT NULL DEFAULT 0,
                    updated_at TEXT NOT NULL,
                    UNIQUE(campaign_id, city, niche)
                );

                CREATE TABLE IF NOT EXISTS businesses (
                    id TEXT PRIMARY KEY,
                    campaign_id TEXT NOT NULL REFERENCES campaigns(id) ON DELETE CASCADE,
                    place_id TEXT,
                    dedup_key TEXT NOT NULL,
                    domain TEXT,
                    name TEXT NOT NULL,
                    niche TEXT NOT NULL,
                    city TEXT NOT NULL,
                    country TEXT NOT NULL,
                    address TEXT,
                    phone TEXT,
                    website TEXT,
                    google_maps_url TEXT,
                    source TEXT NOT NULL DEFAULT 'unknown',
                    rating REAL,
                    user_rating_count INTEGER,
                    scan_status TEXT NOT NULL DEFAULT 'discovered',
                    audit_category TEXT,
                    audit_notes_json TEXT NOT NULL DEFAULT '[]',
                    audit_summary TEXT,
                    audit_signals_json TEXT NOT NULL DEFAULT '{}',
                    email TEXT,
                    email_domain TEXT,
                    email_status TEXT NOT NULL DEFAULT 'pending',
                    outreach_status TEXT NOT NULL DEFAULT 'discovered',
                    approved INTEGER NOT NULL DEFAULT 0,
                    skip_reason TEXT,
                    draft_subject TEXT,
                    draft_body TEXT,
                    followup_subject TEXT,
                    followup_body TEXT,
                    generator_used TEXT,
                    contacted_at TEXT,
                    followup_sent_at TEXT,
                    thread_id TEXT,
                    last_error TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE UNIQUE INDEX IF NOT EXISTS idx_businesses_place_id
                    ON businesses(place_id)
                    WHERE place_id IS NOT NULL;

                CREATE UNIQUE INDEX IF NOT EXISTS idx_businesses_dedup_key
                    ON businesses(dedup_key);

                CREATE INDEX IF NOT EXISTS idx_businesses_campaign_status
                    ON businesses(campaign_id, outreach_status, scan_status);

                CREATE INDEX IF NOT EXISTS idx_businesses_email
                    ON businesses(email);

                CREATE TABLE IF NOT EXISTS do_not_contact (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    email TEXT,
                    domain TEXT,
                    reason TEXT NOT NULL DEFAULT 'manual',
                    created_at TEXT NOT NULL
                );

                CREATE UNIQUE INDEX IF NOT EXISTS idx_dnc_email
                    ON do_not_contact(email)
                    WHERE email IS NOT NULL;

                CREATE UNIQUE INDEX IF NOT EXISTS idx_dnc_domain
                    ON do_not_contact(domain)
                    WHERE domain IS NOT NULL;

                CREATE TABLE IF NOT EXISTS send_log (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    business_id TEXT NOT NULL REFERENCES businesses(id) ON DELETE CASCADE,
                    campaign_id TEXT NOT NULL REFERENCES campaigns(id) ON DELETE CASCADE,
                    recipient_email TEXT NOT NULL,
                    recipient_domain TEXT,
                    message_type TEXT NOT NULL DEFAULT 'initial',
                    provider TEXT NOT NULL,
                    provider_message_id TEXT,
                    thread_id TEXT,
                    dry_run INTEGER NOT NULL DEFAULT 1,
                    sent_at TEXT NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_send_log_sent_at
                    ON send_log(sent_at);

                CREATE INDEX IF NOT EXISTS idx_send_log_recipient
                    ON send_log(recipient_email, message_type);

                CREATE TABLE IF NOT EXISTS outreach_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    business_id TEXT REFERENCES businesses(id) ON DELETE CASCADE,
                    campaign_id TEXT REFERENCES campaigns(id) ON DELETE CASCADE,
                    event_type TEXT NOT NULL,
                    detail TEXT,
                    created_at TEXT NOT NULL
                );
                """
            )
        finally:
            conn.close()

    # ------------------------------------------------------------------
    # Campaign & Cursor operations
    # ------------------------------------------------------------------
    def create_campaign(
        self,
        name: str,
        country: str,
        cities: list[str],
        niches: list[str],
        auto_send: bool,
        dry_run: bool,
        status: CampaignStatus = CampaignStatus.RUNNING,
    ) -> dict[str, Any]:
        campaign_id = uuid.uuid4().hex[:12]
        now = utc_now_iso()
        clean_cities = [c.strip() for c in cities if c and c.strip()]
        clean_niches = [n.strip().lower() for n in niches if n and n.strip()]
        with self.transaction(immediate=True) as conn:
            conn.execute(
                """
                INSERT INTO campaigns (id, name, country, cities_json, niches_json, status, auto_send, dry_run, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    campaign_id,
                    name.strip(),
                    country.strip(),
                    json.dumps(clean_cities),
                    json.dumps(clean_niches),
                    status.value,
                    1 if auto_send else 0,
                    1 if dry_run else 0,
                    now,
                    now,
                ),
            )
            for city in clean_cities:
                for niche in clean_niches:
                    conn.execute(
                        """
                        INSERT INTO scan_cursors (campaign_id, city, niche, status, updated_at)
                        VALUES (?, ?, ?, ?, ?)
                        """,
                        (campaign_id, city, niche, ScanCursorStatus.PENDING.value, now),
                    )
            conn.execute(
                """
                INSERT INTO outreach_events (campaign_id, event_type, detail, created_at)
                VALUES (?, 'campaign_created', ?, ?)
                """,
                (campaign_id, f"Campaign '{name}' created ({len(clean_cities)} cities x {len(clean_niches)} niches)", now),
            )
        return self.get_campaign(campaign_id)  # type: ignore[return-value]

    def get_campaign(self, campaign_id: str) -> dict[str, Any] | None:
        conn = self.connect()
        try:
            row = conn.execute("SELECT * FROM campaigns WHERE id = ?", (campaign_id,)).fetchone()
            return self._row_to_campaign(row) if row else None
        finally:
            conn.close()

    def list_campaigns(self) -> list[dict[str, Any]]:
        conn = self.connect()
        try:
            rows = conn.execute("SELECT * FROM campaigns ORDER BY created_at DESC").fetchall()
            return [self._row_to_campaign(r) for r in rows]
        finally:
            conn.close()

    def set_campaign_status(self, campaign_id: str, status: CampaignStatus, detail: str | None = None) -> dict[str, Any] | None:
        now = utc_now_iso()
        with self.transaction(immediate=True) as conn:
            conn.execute(
                "UPDATE campaigns SET status = ?, updated_at = ? WHERE id = ?",
                (status.value, now, campaign_id),
            )
            conn.execute(
                "INSERT INTO outreach_events (campaign_id, event_type, detail, created_at) VALUES (?, ?, ?, ?)",
                (campaign_id, f"campaign_{status.value}", detail or f"Campaign transitioned to {status.value}", now),
            )
        return self.get_campaign(campaign_id)

    def delete_campaign(self, campaign_id: str) -> bool:
        """Delete a paused or completed campaign and cascade its dependent rows."""
        with self.transaction(immediate=True) as conn:
            row = conn.execute(
                "SELECT status FROM campaigns WHERE id = ?",
                (campaign_id,),
            ).fetchone()
            if not row:
                return False
            if row["status"] not in (CampaignStatus.PAUSED.value, CampaignStatus.COMPLETED.value):
                raise ValueError("Only paused or completed campaigns can be deleted.")
            cur = conn.execute("DELETE FROM campaigns WHERE id = ?", (campaign_id,))
            return cur.rowcount > 0

    def get_next_scan_cursor(self, campaign_id: str) -> dict[str, Any] | None:
        conn = self.connect()
        try:
            row = conn.execute(
                """
                SELECT * FROM scan_cursors
                WHERE campaign_id = ? AND status IN ('in_progress', 'pending')
                ORDER BY CASE status WHEN 'in_progress' THEN 0 ELSE 1 END, id ASC
                LIMIT 1
                """,
                (campaign_id,),
            ).fetchone()
            return dict(row) if row else None
        finally:
            conn.close()

    def list_scan_cursors(self, campaign_id: str) -> list[dict[str, Any]]:
        conn = self.connect()
        try:
            rows = conn.execute(
                "SELECT * FROM scan_cursors WHERE campaign_id = ? ORDER BY id ASC",
                (campaign_id,),
            ).fetchall()
            return [dict(r) for r in rows]
        finally:
            conn.close()

    def update_scan_cursor(
        self,
        cursor_id: int,
        status: ScanCursorStatus,
        page_token: str | None,
        grid_index: int,
        adapter: str,
        added_results: int = 0,
    ) -> None:
        now = utc_now_iso()
        with self.transaction(immediate=True) as conn:
            conn.execute(
                """
                UPDATE scan_cursors
                SET status = ?, page_token = ?, grid_index = ?, adapter = ?,
                    results_count = results_count + ?, updated_at = ?
                WHERE id = ?
                """,
                (status.value, page_token, grid_index, adapter, added_results, now, cursor_id),
            )

    # ------------------------------------------------------------------
    # Business Discovery & Deduplication
    # ------------------------------------------------------------------
    def upsert_discovered_business(
        self,
        campaign_id: str,
        biz: DiscoveredBusiness,
    ) -> tuple[str, bool]:
        """Insert a business if not already known (by place_id or dedup_key).

        Returns (business_id, inserted_new).
        """
        domain = normalize_domain(biz.website)
        dedup_key = make_dedup_key(biz.name, biz.city, biz.website, biz.place_id)
        now = utc_now_iso()
        new_id = uuid.uuid4().hex[:12]

        with self.transaction(immediate=True) as conn:
            if biz.place_id:
                existing = conn.execute(
                    "SELECT id FROM businesses WHERE place_id = ?",
                    (biz.place_id,),
                ).fetchone()
                if existing:
                    return str(existing["id"]), False

            existing = conn.execute(
                "SELECT id FROM businesses WHERE dedup_key = ?",
                (dedup_key,),
            ).fetchone()
            if existing:
                return str(existing["id"]), False

            conn.execute(
                """
                INSERT INTO businesses (
                    id, campaign_id, place_id, dedup_key, domain, name, niche, city, country,
                    address, phone, website, google_maps_url, source, rating, user_rating_count,
                    scan_status, email_status, outreach_status, created_at, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'discovered', 'pending', 'discovered', ?, ?)
                """,
                (
                    new_id,
                    campaign_id,
                    biz.place_id,
                    dedup_key,
                    domain,
                    biz.name.strip(),
                    biz.niche.strip().lower(),
                    biz.city.strip(),
                    biz.country.strip(),
                    biz.address,
                    biz.phone,
                    biz.website,
                    biz.google_maps_url,
                    biz.source,
                    biz.rating,
                    biz.user_rating_count,
                    now,
                    now,
                ),
            )
            conn.execute(
                """
                INSERT INTO outreach_events (business_id, campaign_id, event_type, detail, created_at)
                VALUES (?, ?, 'discovered', ?, ?)
                """,
                (new_id, campaign_id, f"Discovered via {biz.source} ({dedup_key})", now),
            )
            return new_id, True

    def get_business(self, business_id: str) -> dict[str, Any] | None:
        conn = self.connect()
        try:
            row = conn.execute("SELECT * FROM businesses WHERE id = ?", (business_id,)).fetchone()
            return self._row_to_business(row) if row else None
        finally:
            conn.close()

    def list_businesses(
        self,
        campaign_id: str | None = None,
        outreach_status: str | None = None,
        email_status: str | None = None,
        audit_category: str | None = None,
        limit: int = 200,
        offset: int = 0,
    ) -> list[dict[str, Any]]:
        clauses = ["1=1"]
        params: list[Any] = []
        if campaign_id:
            clauses.append("campaign_id = ?")
            params.append(campaign_id)
        if outreach_status:
            clauses.append("outreach_status = ?")
            params.append(outreach_status)
        if email_status:
            clauses.append("email_status = ?")
            params.append(email_status)
        if audit_category:
            clauses.append("audit_category = ?")
            params.append(audit_category)
        params.extend([limit, offset])

        sql = f"""
            SELECT * FROM businesses
            WHERE {' AND '.join(clauses)}
            ORDER BY created_at ASC, id ASC
            LIMIT ? OFFSET ?
        """
        conn = self.connect()
        try:
            rows = conn.execute(sql, params).fetchall()
            return [self._row_to_business(r) for r in rows]
        finally:
            conn.close()

    def get_next_unaudited_business(self, campaign_id: str) -> dict[str, Any] | None:
        conn = self.connect()
        try:
            row = conn.execute(
                """
                SELECT * FROM businesses
                WHERE campaign_id = ? AND scan_status = 'discovered'
                ORDER BY created_at ASC, rowid ASC
                LIMIT 1
                """,
                (campaign_id,),
            ).fetchone()
            return self._row_to_business(row) if row else None
        finally:
            conn.close()

    def save_audit_and_email(
        self,
        business_id: str,
        audit: AuditResult,
        email_res: EmailExtractionResult,
        draft: GeneratedEmail | None = None,
        auto_approve: bool = False,
    ) -> dict[str, Any]:
        now = utc_now_iso()
        email_val = email_res.email.lower().strip() if email_res.email else None
        email_domain = normalize_domain(email_val) if email_val else None

        with self.transaction(immediate=True) as conn:
            row = conn.execute("SELECT campaign_id, outreach_status FROM businesses WHERE id = ?", (business_id,)).fetchone()
            if not row:
                raise KeyError(f"Business {business_id} not found")
            campaign_id = str(row["campaign_id"])

            # Never overwrite already-contacted or terminal records
            if row["outreach_status"] in {
                OutreachStatus.CONTACTED.value,
                OutreachStatus.FOLLOW_UP_SENT.value,
                OutreachStatus.REPLIED.value,
                OutreachStatus.UNSUBSCRIBED.value,
            }:
                return self._row_to_business(
                    conn.execute("SELECT * FROM businesses WHERE id = ?", (business_id,)).fetchone()
                )

            suppressed = False
            if email_val and self._is_suppressed_conn(conn, email_val, email_domain):
                suppressed = True

            already_sent = False
            if email_val and self._was_email_sent_conn(conn, email_val):
                already_sent = True

            skip_reason: str | None = None
            outreach_status = OutreachStatus.READY.value
            email_status = email_res.email_status.value

            if suppressed:
                email_status = EmailStatus.SUPPRESSED.value
                outreach_status = OutreachStatus.SKIPPED.value
                skip_reason = "do_not_contact"
            elif already_sent:
                outreach_status = OutreachStatus.SKIPPED.value
                skip_reason = "duplicate_email_already_contacted"
            elif email_res.email_status != EmailStatus.FOUND or not email_val:
                outreach_status = OutreachStatus.SKIPPED.value
                skip_reason = email_res.email_status.value
            elif audit.category == AuditCategory.WELL_OPTIMIZED:
                outreach_status = OutreachStatus.SKIPPED.value
                skip_reason = "well_optimized"
            elif draft is None:
                outreach_status = OutreachStatus.DISCOVERED.value

            conn.execute(
                """
                UPDATE businesses
                SET scan_status = 'audited',
                    audit_category = ?,
                    audit_notes_json = ?,
                    audit_summary = ?,
                    audit_signals_json = ?,
                    email = ?,
                    email_domain = ?,
                    email_status = ?,
                    outreach_status = ?,
                    approved = ?,
                    skip_reason = ?,
                    draft_subject = ?,
                    draft_body = ?,
                    followup_subject = ?,
                    followup_body = ?,
                    generator_used = ?,
                    updated_at = ?
                WHERE id = ?
                """,
                (
                    audit.category.value,
                    json.dumps(audit.notes),
                    audit.summary,
                    json.dumps(audit.signals),
                    email_val,
                    email_domain,
                    email_status,
                    outreach_status,
                    1 if (auto_approve and outreach_status == OutreachStatus.READY.value) else 0,
                    skip_reason,
                    draft.subject if draft else None,
                    draft.body if draft else None,
                    draft.followup_subject if draft else None,
                    draft.followup_body if draft else None,
                    draft.generator_used if draft else None,
                    now,
                    business_id,
                ),
            )
            conn.execute(
                """
                INSERT INTO outreach_events (business_id, campaign_id, event_type, detail, created_at)
                VALUES (?, ?, 'audited', ?, ?)
                """,
                (
                    business_id,
                    campaign_id,
                    f"audit={audit.category.value}, email_status={email_status}, outreach={outreach_status}",
                    now,
                ),
            )
            updated = conn.execute("SELECT * FROM businesses WHERE id = ?", (business_id,)).fetchone()
            return self._row_to_business(updated)

    def approve_business(self, business_id: str, subject: str | None = None, body: str | None = None) -> dict[str, Any] | None:
        now = utc_now_iso()
        with self.transaction(immediate=True) as conn:
            row = conn.execute("SELECT * FROM businesses WHERE id = ?", (business_id,)).fetchone()
            if not row:
                return None
            if row["outreach_status"] != OutreachStatus.READY.value:
                return self._row_to_business(row)
            new_subj = subject if subject is not None else row["draft_subject"]
            new_body = body if body is not None else row["draft_body"]
            conn.execute(
                """
                UPDATE businesses
                SET approved = 1, draft_subject = ?, draft_body = ?, updated_at = ?
                WHERE id = ?
                """,
                (new_subj, new_body, now, business_id),
            )
            conn.execute(
                "INSERT INTO outreach_events (business_id, campaign_id, event_type, detail, created_at) VALUES (?, ?, 'approved', 'Draft approved for sending', ?)",
                (business_id, row["campaign_id"], now),
            )
            updated = conn.execute("SELECT * FROM businesses WHERE id = ?", (business_id,)).fetchone()
            return self._row_to_business(updated)

    def approve_all_ready(self, campaign_id: str) -> int:
        now = utc_now_iso()
        with self.transaction(immediate=True) as conn:
            cur = conn.execute(
                """
                UPDATE businesses
                SET approved = 1, updated_at = ?
                WHERE campaign_id = ? AND outreach_status = 'ready' AND approved = 0
                """,
                (now, campaign_id),
            )
            return cur.rowcount

    def skip_business(self, business_id: str, reason: str = "manual_skip") -> dict[str, Any] | None:
        now = utc_now_iso()
        with self.transaction(immediate=True) as conn:
            row = conn.execute("SELECT * FROM businesses WHERE id = ?", (business_id,)).fetchone()
            if not row:
                return None
            if row["outreach_status"] in {OutreachStatus.CONTACTED.value, OutreachStatus.FOLLOW_UP_SENT.value}:
                return self._row_to_business(row)
            conn.execute(
                """
                UPDATE businesses
                SET outreach_status = 'skipped', skip_reason = ?, updated_at = ?
                WHERE id = ?
                """,
                (reason, now, business_id),
            )
            conn.execute(
                "INSERT INTO outreach_events (business_id, campaign_id, event_type, detail, created_at) VALUES (?, ?, 'skipped', ?, ?)",
                (business_id, row["campaign_id"], reason, now),
            )
            updated = conn.execute("SELECT * FROM businesses WHERE id = ?", (business_id,)).fetchone()
            return self._row_to_business(updated)

    def mark_replied(self, business_id: str) -> dict[str, Any] | None:
        now = utc_now_iso()
        with self.transaction(immediate=True) as conn:
            row = conn.execute("SELECT * FROM businesses WHERE id = ?", (business_id,)).fetchone()
            if not row:
                return None
            conn.execute(
                "UPDATE businesses SET outreach_status = 'replied', updated_at = ? WHERE id = ?",
                (now, business_id),
            )
            conn.execute(
                "INSERT INTO outreach_events (business_id, campaign_id, event_type, detail, created_at) VALUES (?, ?, 'replied', 'Marked as replied', ?)",
                (business_id, row["campaign_id"], now),
            )
            updated = conn.execute("SELECT * FROM businesses WHERE id = ?", (business_id,)).fetchone()
            return self._row_to_business(updated)

    # ------------------------------------------------------------------
    # Transactional Send State Machine (Zero Duplicate Guarantee)
    # ------------------------------------------------------------------
    def claim_next_business_for_send(
        self,
        campaign_id: str,
        require_approval: bool,
    ) -> dict[str, Any] | None:
        """Atomically claim the next ready business (`ready -> sending`)."""
        now = utc_now_iso()
        approval_clause = "AND approved = 1" if require_approval else ""
        with self.transaction(immediate=True) as conn:
            camp = conn.execute("SELECT status FROM campaigns WHERE id = ?", (campaign_id,)).fetchone()
            if not camp or camp["status"] != CampaignStatus.RUNNING.value:
                return None

            rows = conn.execute(
                f"""
                SELECT * FROM businesses
                WHERE campaign_id = ?
                  AND outreach_status = 'ready'
                  AND email IS NOT NULL
                  AND email_status = 'found'
                  AND draft_subject IS NOT NULL
                  AND draft_body IS NOT NULL
                  {approval_clause}
                ORDER BY created_at ASC, rowid ASC
                LIMIT 20
                """,
                (campaign_id,),
            ).fetchall()

            for row in rows:
                email_val = str(row["email"]).lower().strip()
                email_dom = row["email_domain"] or normalize_domain(email_val)

                if self._is_suppressed_conn(conn, email_val, email_dom):
                    conn.execute(
                        """
                        UPDATE businesses
                        SET outreach_status = 'skipped', email_status = 'suppressed', skip_reason = 'do_not_contact', updated_at = ?
                        WHERE id = ?
                        """,
                        (now, row["id"]),
                    )
                    conn.execute(
                        "INSERT INTO outreach_events (business_id, campaign_id, event_type, detail, created_at) VALUES (?, ?, 'suppressed', ?, ?)",
                        (row["id"], campaign_id, f"Blocked by do_not_contact ({email_val})", now),
                    )
                    continue

                if self._was_email_sent_conn(conn, email_val):
                    conn.execute(
                        """
                        UPDATE businesses
                        SET outreach_status = 'skipped', skip_reason = 'duplicate_email_already_contacted', updated_at = ?
                        WHERE id = ?
                        """,
                        (now, row["id"]),
                    )
                    conn.execute(
                        "INSERT INTO outreach_events (business_id, campaign_id, event_type, detail, created_at) VALUES (?, ?, 'duplicate_blocked', ?, ?)",
                        (row["id"], campaign_id, f"Already emailed {email_val} previously", now),
                    )
                    continue

                # Atomic claim: ready -> sending
                cur = conn.execute(
                    """
                    UPDATE businesses
                    SET outreach_status = 'sending', updated_at = ?
                    WHERE id = ? AND outreach_status = 'ready'
                    """,
                    (now, row["id"]),
                )
                if cur.rowcount == 1:
                    conn.execute(
                        "INSERT INTO outreach_events (business_id, campaign_id, event_type, detail, created_at) VALUES (?, ?, 'sending', 'Claimed for initial outreach send', ?)",
                        (row["id"], campaign_id, now),
                    )
                    claimed = conn.execute("SELECT * FROM businesses WHERE id = ?", (row["id"],)).fetchone()
                    return self._row_to_business(claimed)
            return None

    def complete_initial_send_success(
        self,
        business_id: str,
        provider: str,
        provider_message_id: str | None,
        thread_id: str | None,
        dry_run: bool,
    ) -> dict[str, Any]:
        now = utc_now_iso()
        with self.transaction(immediate=True) as conn:
            row = conn.execute("SELECT * FROM businesses WHERE id = ?", (business_id,)).fetchone()
            if not row:
                raise KeyError(f"Business {business_id} not found")
            conn.execute(
                """
                UPDATE businesses
                SET outreach_status = 'contacted',
                    contacted_at = ?,
                    thread_id = ?,
                    last_error = NULL,
                    updated_at = ?
                WHERE id = ?
                """,
                (now, thread_id, now, business_id),
            )
            conn.execute(
                """
                INSERT INTO send_log (
                    business_id, campaign_id, recipient_email, recipient_domain,
                    message_type, provider, provider_message_id, thread_id, dry_run, sent_at
                )
                VALUES (?, ?, ?, ?, 'initial', ?, ?, ?, ?, ?)
                """,
                (
                    business_id,
                    row["campaign_id"],
                    row["email"],
                    row["email_domain"],
                    provider,
                    provider_message_id,
                    thread_id,
                    1 if dry_run else 0,
                    now,
                ),
            )
            conn.execute(
                "INSERT INTO outreach_events (business_id, campaign_id, event_type, detail, created_at) VALUES (?, ?, 'contacted', ?, ?)",
                (business_id, row["campaign_id"], f"Sent via {provider} (dry_run={dry_run}, msg_id={provider_message_id})", now),
            )
            updated = conn.execute("SELECT * FROM businesses WHERE id = ?", (business_id,)).fetchone()
            return self._row_to_business(updated)

    def complete_send_failure(
        self,
        business_id: str,
        error_msg: str,
        revert_to_ready: bool = False,
        mark_bounced: bool = False,
    ) -> None:
        now = utc_now_iso()
        with self.transaction(immediate=True) as conn:
            row = conn.execute("SELECT campaign_id FROM businesses WHERE id = ?", (business_id,)).fetchone()
            if not row:
                return
            if mark_bounced:
                new_status = OutreachStatus.BOUNCED.value
                skip_reason = "bounced"
            elif revert_to_ready:
                new_status = OutreachStatus.READY.value
                skip_reason = None
            else:
                new_status = OutreachStatus.SKIPPED.value
                skip_reason = "send_failed"

            conn.execute(
                """
                UPDATE businesses
                SET outreach_status = ?, skip_reason = ?, last_error = ?, updated_at = ?
                WHERE id = ?
                """,
                (new_status, skip_reason, error_msg[:500], now, business_id),
            )
            conn.execute(
                "INSERT INTO outreach_events (business_id, campaign_id, event_type, detail, created_at) VALUES (?, ?, 'send_error', ?, ?)",
                (business_id, row["campaign_id"], error_msg[:500], now),
            )

    def claim_next_followup_for_send(self, campaign_id: str, follow_up_days: int) -> dict[str, Any] | None:
        now_dt = datetime.now(timezone.utc).replace(microsecond=0)
        cutoff_iso = (now_dt - timedelta(days=follow_up_days)).isoformat()
        now = now_dt.isoformat()

        with self.transaction(immediate=True) as conn:
            camp = conn.execute("SELECT status FROM campaigns WHERE id = ?", (campaign_id,)).fetchone()
            if not camp or camp["status"] != CampaignStatus.RUNNING.value:
                return None

            rows = conn.execute(
                """
                SELECT * FROM businesses
                WHERE campaign_id = ?
                  AND outreach_status = 'contacted'
                  AND followup_sent_at IS NULL
                  AND contacted_at IS NOT NULL
                  AND contacted_at <= ?
                  AND followup_subject IS NOT NULL
                  AND followup_body IS NOT NULL
                  AND email IS NOT NULL
                ORDER BY contacted_at ASC, rowid ASC
                LIMIT 10
                """,
                (campaign_id, cutoff_iso),
            ).fetchall()

            for row in rows:
                email_val = str(row["email"]).lower().strip()
                email_dom = row["email_domain"] or normalize_domain(email_val)
                if self._is_suppressed_conn(conn, email_val, email_dom):
                    conn.execute(
                        "UPDATE businesses SET outreach_status = 'unsubscribed', updated_at = ? WHERE id = ?",
                        (now, row["id"]),
                    )
                    continue

                cur = conn.execute(
                    """
                    UPDATE businesses
                    SET outreach_status = 'sending', updated_at = ?
                    WHERE id = ? AND outreach_status = 'contacted' AND followup_sent_at IS NULL
                    """,
                    (now, row["id"]),
                )
                if cur.rowcount == 1:
                    conn.execute(
                        "INSERT INTO outreach_events (business_id, campaign_id, event_type, detail, created_at) VALUES (?, ?, 'followup_sending', 'Claimed for follow-up send', ?)",
                        (row["id"], campaign_id, now),
                    )
                    claimed = conn.execute("SELECT * FROM businesses WHERE id = ?", (row["id"],)).fetchone()
                    return self._row_to_business(claimed)
            return None

    def complete_followup_send_success(
        self,
        business_id: str,
        provider: str,
        provider_message_id: str | None,
        thread_id: str | None,
        dry_run: bool,
    ) -> dict[str, Any]:
        now = utc_now_iso()
        with self.transaction(immediate=True) as conn:
            row = conn.execute("SELECT * FROM businesses WHERE id = ?", (business_id,)).fetchone()
            if not row:
                raise KeyError(f"Business {business_id} not found")
            conn.execute(
                """
                UPDATE businesses
                SET outreach_status = 'follow_up_sent',
                    followup_sent_at = ?,
                    thread_id = COALESCE(thread_id, ?),
                    last_error = NULL,
                    updated_at = ?
                WHERE id = ?
                """,
                (now, thread_id, now, business_id),
            )
            conn.execute(
                """
                INSERT INTO send_log (
                    business_id, campaign_id, recipient_email, recipient_domain,
                    message_type, provider, provider_message_id, thread_id, dry_run, sent_at
                )
                VALUES (?, ?, ?, ?, 'followup', ?, ?, ?, ?, ?)
                """,
                (
                    business_id,
                    row["campaign_id"],
                    row["email"],
                    row["email_domain"],
                    provider,
                    provider_message_id,
                    thread_id or row["thread_id"],
                    1 if dry_run else 0,
                    now,
                ),
            )
            conn.execute(
                "INSERT INTO outreach_events (business_id, campaign_id, event_type, detail, created_at) VALUES (?, ?, 'follow_up_sent', ?, ?)",
                (business_id, row["campaign_id"], f"Follow-up sent via {provider}", now),
            )
            updated = conn.execute("SELECT * FROM businesses WHERE id = ?", (business_id,)).fetchone()
            return self._row_to_business(updated)

    def mark_audit_error(self, business_id: str, error_msg: str) -> None:
        now = utc_now_iso()
        with self.transaction(immediate=True) as conn:
            row = conn.execute("SELECT campaign_id FROM businesses WHERE id = ?", (business_id,)).fetchone()
            if not row:
                return
            conn.execute(
                """
                UPDATE businesses
                SET scan_status = 'audited',
                    outreach_status = 'skipped',
                    skip_reason = 'audit_error',
                    last_error = ?,
                    updated_at = ?
                WHERE id = ?
                """,
                (error_msg[:500], now, business_id),
            )
            conn.execute(
                "INSERT INTO outreach_events (business_id, campaign_id, event_type, detail, created_at) VALUES (?, ?, 'audit_error', ?, ?)",
                (business_id, row["campaign_id"], error_msg[:500], now),
            )

    def record_event(
        self,
        campaign_id: str,
        event_type: str,
        detail: str,
        business_id: str | None = None,
    ) -> None:
        now = utc_now_iso()
        with self.transaction(immediate=True) as conn:
            conn.execute(
                "INSERT INTO outreach_events (business_id, campaign_id, event_type, detail, created_at) VALUES (?, ?, ?, ?, ?)",
                (business_id, campaign_id, event_type, detail[:500], now),
            )

    def recover_stale_sending(self) -> int:
        """Recover rows stuck in 'sending' after an unclean crash without blind re-sending."""
        now = utc_now_iso()
        with self.transaction(immediate=True) as conn:
            stale = conn.execute("SELECT id, campaign_id FROM businesses WHERE outreach_status = 'sending'").fetchall()
            for row in stale:
                conn.execute(
                    """
                    UPDATE businesses
                    SET outreach_status = 'skipped', skip_reason = 'interrupted_during_send',
                        last_error = 'Recovered from unclean shutdown during send; skipped to prevent duplicate email.',
                        updated_at = ?
                    WHERE id = ? AND outreach_status = 'sending'
                    """,
                    (now, row["id"]),
                )
                conn.execute(
                    "INSERT INTO outreach_events (business_id, campaign_id, event_type, detail, created_at) VALUES (?, ?, 'crash_recovery', 'Stale sending row moved to skipped to guarantee zero duplicates', ?)",
                    (row["id"], row["campaign_id"], now),
                )
            return len(stale)

    # ------------------------------------------------------------------
    # Suppression List (do_not_contact) & Send Caps
    # ------------------------------------------------------------------
    def add_suppression(
        self,
        email: str | None = None,
        domain: str | None = None,
        reason: str = "manual",
    ) -> dict[str, Any]:
        clean_email = email.strip().lower() if email and email.strip() else None
        clean_domain = normalize_domain(domain) if domain and domain.strip() else None
        if not clean_email and not clean_domain:
            raise ValueError("Must provide either email or domain to suppress")
        now = utc_now_iso()
        with self.transaction(immediate=True) as conn:
            if clean_email:
                conn.execute(
                    """
                    INSERT INTO do_not_contact (email, domain, reason, created_at)
                    VALUES (?, NULL, ?, ?)
                    ON CONFLICT(email) WHERE email IS NOT NULL DO UPDATE SET reason = excluded.reason
                    """,
                    (clean_email, reason, now),
                )
                conn.execute(
                    """
                    UPDATE businesses
                    SET outreach_status = CASE
                            WHEN outreach_status IN ('contacted', 'follow_up_sent') THEN 'unsubscribed'
                            ELSE 'skipped'
                        END,
                        email_status = 'suppressed',
                        skip_reason = 'do_not_contact',
                        updated_at = ?
                    WHERE lower(email) = ?
                    """,
                    (now, clean_email),
                )
            if clean_domain:
                conn.execute(
                    """
                    INSERT INTO do_not_contact (email, domain, reason, created_at)
                    VALUES (NULL, ?, ?, ?)
                    ON CONFLICT(domain) WHERE domain IS NOT NULL DO UPDATE SET reason = excluded.reason
                    """,
                    (clean_domain, reason, now),
                )
                conn.execute(
                    """
                    UPDATE businesses
                    SET outreach_status = CASE
                            WHEN outreach_status IN ('contacted', 'follow_up_sent') THEN 'unsubscribed'
                            ELSE 'skipped'
                        END,
                        email_status = 'suppressed',
                        skip_reason = 'do_not_contact',
                        updated_at = ?
                    WHERE lower(email_domain) = ? OR lower(domain) = ?
                    """,
                    (now, clean_domain, clean_domain),
                )
        return {"email": clean_email, "domain": clean_domain, "reason": reason, "created_at": now}

    def remove_suppression(self, suppression_id: int) -> bool:
        with self.transaction(immediate=True) as conn:
            cur = conn.execute("DELETE FROM do_not_contact WHERE id = ?", (suppression_id,))
            return cur.rowcount > 0

    def list_suppressions(self) -> list[dict[str, Any]]:
        conn = self.connect()
        try:
            rows = conn.execute("SELECT * FROM do_not_contact ORDER BY created_at DESC, id DESC").fetchall()
            return [dict(r) for r in rows]
        finally:
            conn.close()

    def is_suppressed(self, email: str | None = None, domain: str | None = None) -> bool:
        conn = self.connect()
        try:
            return self._is_suppressed_conn(conn, email, domain)
        finally:
            conn.close()

    def _is_suppressed_conn(self, conn: sqlite3.Connection, email: str | None, domain: str | None) -> bool:
        if email:
            row = conn.execute("SELECT 1 FROM do_not_contact WHERE email = ?", (email.strip().lower(),)).fetchone()
            if row:
                return True
            derived_domain = normalize_domain(email)
            if derived_domain:
                row2 = conn.execute("SELECT 1 FROM do_not_contact WHERE domain = ?", (derived_domain,)).fetchone()
                if row2:
                    return True
        if domain:
            clean_dom = normalize_domain(domain)
            if clean_dom:
                row3 = conn.execute("SELECT 1 FROM do_not_contact WHERE domain = ?", (clean_dom,)).fetchone()
                if row3:
                    return True
        return False

    def _was_email_sent_conn(self, conn: sqlite3.Connection, email: str) -> bool:
        row = conn.execute(
            "SELECT 1 FROM send_log WHERE lower(recipient_email) = ? AND message_type = 'initial' LIMIT 1",
            (email.strip().lower(),),
        ).fetchone()
        return row is not None

    def get_send_counts(self) -> dict[str, int]:
        now = datetime.now(timezone.utc)
        hour_ago = (now - timedelta(hours=1)).replace(microsecond=0).isoformat()
        day_ago = (now - timedelta(hours=24)).replace(microsecond=0).isoformat()
        conn = self.connect()
        try:
            hourly = conn.execute(
                "SELECT COUNT(*) AS c FROM send_log WHERE sent_at >= ?",
                (hour_ago,),
            ).fetchone()["c"]
            daily = conn.execute(
                "SELECT COUNT(*) AS c FROM send_log WHERE sent_at >= ?",
                (day_ago,),
            ).fetchone()["c"]
            total = conn.execute("SELECT COUNT(*) AS c FROM send_log").fetchone()["c"]
            return {"hourly": int(hourly), "daily": int(daily), "total": int(total)}
        finally:
            conn.close()

    # ------------------------------------------------------------------
    # Stats, Events, Export
    # ------------------------------------------------------------------
    def get_campaign_stats(self, campaign_id: str) -> CampaignStats:
        conn = self.connect()
        try:
            rows = conn.execute(
                "SELECT outreach_status, email_status, approved, last_error, COUNT(*) AS cnt FROM businesses WHERE campaign_id = ? GROUP BY outreach_status, email_status, approved, last_error",
                (campaign_id,),
            ).fetchall()
            stats = CampaignStats()
            for r in rows:
                c = int(r["cnt"])
                stats.scanned += c
                os_val = r["outreach_status"]
                es_val = r["email_status"]
                if es_val == EmailStatus.NO_EMAIL_FOUND.value:
                    stats.no_email_found += c
                if es_val == EmailStatus.FOUND.value and os_val not in {OutreachStatus.SKIPPED.value}:
                    stats.eligible += c
                if os_val == OutreachStatus.READY.value:
                    stats.ready += c
                    if not r["approved"]:
                        stats.awaiting_approval += c
                    stats.remaining += c
                elif os_val == OutreachStatus.DISCOVERED.value:
                    stats.remaining += c
                elif os_val == OutreachStatus.SENDING.value:
                    stats.sending += c
                elif os_val == OutreachStatus.CONTACTED.value:
                    stats.contacted += c
                elif os_val == OutreachStatus.FOLLOW_UP_SENT.value:
                    stats.follow_up_sent += c
                elif os_val == OutreachStatus.REPLIED.value:
                    stats.replied += c
                elif os_val == OutreachStatus.BOUNCED.value:
                    stats.bounced += c
                    stats.failed += c
                elif os_val == OutreachStatus.UNSUBSCRIBED.value:
                    stats.unsubscribed += c
                elif os_val == OutreachStatus.SKIPPED.value:
                    stats.skipped += c
                    if r["last_error"]:
                        stats.failed += c

            cur_row = conn.execute(
                """
                SELECT COUNT(*) AS total,
                       SUM(CASE WHEN status = 'completed' THEN 1 ELSE 0 END) AS done
                FROM scan_cursors WHERE campaign_id = ?
                """,
                (campaign_id,),
            ).fetchone()
            stats.cursors_total = int(cur_row["total"] or 0)
            stats.cursors_completed = int(cur_row["done"] or 0)
            return stats
        finally:
            conn.close()

    def list_events(self, campaign_id: str | None = None, limit: int = 100) -> list[dict[str, Any]]:
        conn = self.connect()
        try:
            if campaign_id:
                rows = conn.execute(
                    "SELECT * FROM outreach_events WHERE campaign_id = ? ORDER BY id DESC LIMIT ?",
                    (campaign_id, limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM outreach_events ORDER BY id DESC LIMIT ?",
                    (limit,),
                ).fetchall()
            return [dict(r) for r in rows]
        finally:
            conn.close()

    def list_send_log(self, campaign_id: str | None = None, limit: int = 100) -> list[dict[str, Any]]:
        conn = self.connect()
        try:
            if campaign_id:
                rows = conn.execute(
                    "SELECT * FROM send_log WHERE campaign_id = ? ORDER BY id DESC LIMIT ?",
                    (campaign_id, limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM send_log ORDER BY id DESC LIMIT ?",
                    (limit,),
                ).fetchall()
            return [dict(r) for r in rows]
        finally:
            conn.close()

    def _row_to_campaign(self, row: sqlite3.Row) -> dict[str, Any]:
        d = dict(row)
        d["cities"] = json.loads(d.pop("cities_json", "[]"))
        d["niches"] = json.loads(d.pop("niches_json", "[]"))
        d["auto_send"] = bool(d["auto_send"])
        d["dry_run"] = bool(d["dry_run"])
        return d

    def _row_to_business(self, row: sqlite3.Row) -> dict[str, Any]:
        d = dict(row)
        d["audit_notes"] = json.loads(d.pop("audit_notes_json", "[]"))
        d["audit_signals"] = json.loads(d.pop("audit_signals_json", "{}"))
        d["approved"] = bool(d["approved"])
        return d

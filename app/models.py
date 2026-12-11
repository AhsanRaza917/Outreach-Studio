from __future__ import annotations

from enum import Enum
from typing import Any

from pydantic import BaseModel, Field


class CampaignStatus(str, Enum):
    RUNNING = "running"
    PAUSED = "paused"
    COMPLETED = "completed"


class ScanCursorStatus(str, Enum):
    PENDING = "pending"
    IN_PROGRESS = "in_progress"
    COMPLETED = "completed"


class AuditCategory(str, Enum):
    NO_WEBSITE = "no_website"
    SOCIAL_ONLY = "social_only"
    NEEDS_WEBSITE_UPGRADE = "needs_website_upgrade"
    NEEDS_SEO_AI_UPGRADE = "needs_seo_ai_upgrade"
    WELL_OPTIMIZED = "well_optimized"


class EmailStatus(str, Enum):
    PENDING = "pending"
    FOUND = "found"
    NO_EMAIL_FOUND = "no_email_found"
    INVALID_SYNTAX = "invalid_syntax"
    NO_MX = "no_mx"
    SUPPRESSED = "suppressed"


class OutreachStatus(str, Enum):
    DISCOVERED = "discovered"
    READY = "ready"
    SENDING = "sending"
    CONTACTED = "contacted"
    FOLLOW_UP_SENT = "follow_up_sent"
    REPLIED = "replied"
    BOUNCED = "bounced"
    UNSUBSCRIBED = "unsubscribed"
    SKIPPED = "skipped"


class DiscoveredBusiness(BaseModel):
    place_id: str | None = None
    name: str
    niche: str
    city: str
    country: str
    address: str | None = None
    phone: str | None = None
    website: str | None = None
    google_maps_url: str | None = None
    source: str = "unknown"
    raw_types: list[str] = Field(default_factory=list)
    rating: float | None = None
    user_rating_count: int | None = None


class ScanPageResult(BaseModel):
    businesses: list[DiscoveredBusiness] = Field(default_factory=list)
    next_page_token: str | None = None
    next_grid_index: int = 0
    exhausted: bool = True
    adapter_used: str = "unknown"


class AuditResult(BaseModel):
    category: AuditCategory
    notes: list[str] = Field(default_factory=list)
    summary: str = ""
    signals: dict[str, Any] = Field(default_factory=dict)
    checked_url: str | None = None
    final_url: str | None = None
    load_time_ms: int | None = None
    http_status: int | None = None


class EmailExtractionResult(BaseModel):
    email: str | None = None
    all_candidates: list[str] = Field(default_factory=list)
    email_status: EmailStatus = EmailStatus.NO_EMAIL_FOUND
    source_page: str | None = None
    validation_note: str | None = None


class GeneratedEmail(BaseModel):
    subject: str
    body: str
    followup_subject: str
    followup_body: str
    generator_used: str = "template"
    word_count: int = 0


class CampaignCreate(BaseModel):
    name: str
    country: str
    cities: list[str] = Field(default_factory=list)
    niches: list[str] = Field(default_factory=list)
    nationwide_grid: bool = False
    auto_send: bool | None = None
    dry_run: bool | None = None


class CampaignStats(BaseModel):
    scanned: int = 0
    eligible: int = 0
    ready: int = 0
    awaiting_approval: int = 0
    sending: int = 0
    contacted: int = 0
    follow_up_sent: int = 0
    replied: int = 0
    bounced: int = 0
    unsubscribed: int = 0
    skipped: int = 0
    no_email_found: int = 0
    failed: int = 0
    remaining: int = 0
    cursors_total: int = 0
    cursors_completed: int = 0

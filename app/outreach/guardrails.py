from __future__ import annotations

import asyncio
import random

from app.config import Settings
from app.db import Database, normalize_domain


class RateLimitError(RuntimeError):
    def __init__(self, message: str, limit_type: str) -> None:
        super().__init__(message)
        self.limit_type = limit_type


class GuardrailChecker:
    """Enforces suppression list, hourly/daily caps, and randomized human-paced delays."""

    def __init__(self, db: Database, settings: Settings) -> None:
        self.db = db
        self.settings = settings

    def check_can_send(self, recipient_email: str) -> None:
        clean_email = recipient_email.strip().lower()
        domain = normalize_domain(clean_email)
        if self.db.is_suppressed(email=clean_email, domain=domain):
            raise RateLimitError(f"Recipient {clean_email} is on do_not_contact list", "suppressed")

        counts = self.db.get_send_counts()
        if counts["hourly"] >= self.settings.hourly_send_cap:
            raise RateLimitError(
                f"Hourly send cap reached ({counts['hourly']}/{self.settings.hourly_send_cap})",
                "hourly_cap",
            )
        if counts["daily"] >= self.settings.daily_send_cap:
            raise RateLimitError(
                f"Daily send cap reached ({counts['daily']}/{self.settings.daily_send_cap})",
                "daily_cap",
            )

    async def wait_between_sends(self, stop_event: asyncio.Event | None = None) -> None:
        low = max(0.0, self.settings.min_send_delay_seconds)
        high = max(low, self.settings.max_send_delay_seconds)
        if high <= 0:
            return
        delay = random.uniform(low, high)
        if stop_event is None:
            await asyncio.sleep(delay)
            return
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=delay)
        except asyncio.TimeoutError:
            pass

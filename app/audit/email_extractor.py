from __future__ import annotations

import asyncio
import json
import re
import time
from typing import Any, Awaitable, Callable
from urllib.parse import unquote, urljoin, urlparse
from urllib.robotparser import RobotFileParser

import dns.exception
import dns.resolver
import httpx
from bs4 import BeautifulSoup

from app.db import is_social_domain, normalize_domain
from app.models import EmailExtractionResult, EmailStatus

EMAIL_SYNTAX_RE = re.compile(
    r"^[a-zA-Z0-9.!#$%&'*+/=?^_`{|}~-]+@[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?(?:\.[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?)+$"
)
TEXT_EMAIL_RE = re.compile(
    r"\b([a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,24})\b"
)

IGNORED_EMAIL_DOMAINS = {
    "example.com",
    "example.org",
    "example.net",
    "test.com",
    "domain.com",
    "yourdomain.com",
    "yoursite.com",
    "email.com",
    "sentry.io",
    "wixpress.com",
    "wix.com",
    "squarespace.com",
    "wordpress.org",
    "w3.org",
    "schema.org",
    "googleapis.com",
    "googleusercontent.com",
    "gstatic.com",
    "facebook.com",
    "instagram.com",
}

IGNORED_IMAGE_EXTENSIONS = (".png", ".jpg", ".jpeg", ".gif", ".svg", ".webp", ".ico", ".css", ".js", ".woff", ".woff2")
PREFERRED_PREFIXES = ("info@", "contact@", "hello@", "appointments@", "booking@", "bookings@", "office@", "desk@", "support@", "admin@", "team@")
NOREPLY_PREFIXES = ("noreply@", "no-reply@", "donotreply@", "do-not-reply@", "mailer-daemon@", "postmaster@")


def is_valid_email_syntax(email: str | None) -> bool:
    if not email:
        return False
    candidate = email.strip()
    if len(candidate) > 254 or ".." in candidate:
        return False
    if any(candidate.lower().endswith(ext) for ext in IGNORED_IMAGE_EXTENSIONS):
        return False
    if not EMAIL_SYNTAX_RE.match(candidate):
        return False
    local, domain = candidate.rsplit("@", 1)
    if len(local) > 64 or "." not in domain:
        return False
    tld = domain.rsplit(".", 1)[1]
    if len(tld) < 2 or not tld.isalpha():
        return False
    if domain.lower() in IGNORED_EMAIL_DOMAINS:
        return False
    if candidate.lower().startswith(NOREPLY_PREFIXES):
        return False
    return True


def default_mx_check(domain: str) -> bool:
    resolver = dns.resolver.Resolver(configure=True)
    resolver.lifetime = 3.0
    try:
        answers = resolver.resolve(domain, "MX")
        for rdata in answers:
            exchange = str(getattr(rdata, "exchange", "")).strip(".")
            if exchange:
                return True
        return False
    except (dns.resolver.NXDOMAIN, dns.resolver.NoAnswer, dns.resolver.NoNameservers, dns.exception.Timeout):
        return False
    except Exception:
        return False


def _extract_emails_from_html(html: str) -> list[str]:
    found: list[str] = []
    seen: set[str] = set()

    def _add(raw: str) -> None:
        cleaned = unquote(raw).split("?", 1)[0].strip().strip(".,;:<>()[]\"'")
        low = cleaned.lower()
        if low not in seen and is_valid_email_syntax(cleaned):
            seen.add(low)
            found.append(low)

    soup = BeautifulSoup(html, "lxml")

    # 1. mailto: links
    for a in soup.find_all("a", href=True):
        href = str(a.get("href") or "").strip()
        if href.lower().startswith("mailto:"):
            _add(href[7:])

    # 2. Schema.org JSON-LD email fields
    for script in soup.find_all("script", attrs={"type": lambda v: isinstance(v, str) and "ld+json" in v.lower()}):
        raw_json = (script.string or script.get_text() or "").strip()
        if not raw_json:
            continue
        try:
            data = json.loads(raw_json)
            _walk_json_for_emails(data, _add)
        except Exception:
            for match in TEXT_EMAIL_RE.findall(raw_json):
                _add(match)

    # 3. Visible page text
    text = soup.get_text(" ", strip=True)
    for match in TEXT_EMAIL_RE.findall(text):
        _add(match)

    return found


def _walk_json_for_emails(obj: Any, add_fn: Callable[[str], None]) -> None:
    if isinstance(obj, dict):
        for k, v in obj.items():
            if str(k).lower() == "email" and isinstance(v, str):
                add_fn(v)
            else:
                _walk_json_for_emails(v, add_fn)
    elif isinstance(obj, list):
        for item in obj:
            _walk_json_for_emails(item, add_fn)


def _rank_candidates(candidates: list[str], site_domain: str | None) -> list[str]:
    def score(email: str) -> tuple[int, int, str]:
        dom = email.rsplit("@", 1)[1].lower()
        same_domain = 0 if (site_domain and (dom == site_domain or dom.endswith(f".{site_domain}"))) else 1
        preferred = 0 if email.startswith(PREFERRED_PREFIXES) else 1
        return (same_domain, preferred, email)

    return sorted(set(candidates), key=score)


class EmailExtractor:
    """Respectfully crawls homepage + /contact + /about (honoring robots.txt & delays) and validates MX."""

    def __init__(
        self,
        timeout_seconds: float = 12.0,
        per_domain_delay_seconds: float = 1.5,
        respect_robots_txt: bool = True,
        require_mx_validation: bool = True,
        user_agent: str = "OutreachStudioAuditor/1.0",
        client_factory: Any = None,
        mx_checker: Callable[[str], bool | Awaitable[bool]] | None = None,
    ) -> None:
        self.timeout_seconds = timeout_seconds
        self.per_domain_delay_seconds = per_domain_delay_seconds
        self.respect_robots_txt = respect_robots_txt
        self.require_mx_validation = require_mx_validation
        self.user_agent = user_agent
        self._client_factory = client_factory
        self._mx_checker = mx_checker
        self._domain_last_request: dict[str, float] = {}
        self._domain_locks: dict[str, asyncio.Lock] = {}

    def _make_client(self) -> httpx.AsyncClient:
        if self._client_factory is not None:
            return self._client_factory()
        return httpx.AsyncClient(
            timeout=self.timeout_seconds,
            follow_redirects=True,
            headers={"User-Agent": self.user_agent},
        )

    async def _throttle_domain(self, host: str) -> None:
        if self.per_domain_delay_seconds <= 0:
            return
        lock = self._domain_locks.setdefault(host, asyncio.Lock())
        async with lock:
            last = self._domain_last_request.get(host)
            now = time.monotonic()
            if last is not None:
                wait = self.per_domain_delay_seconds - (now - last)
                if wait > 0:
                    await asyncio.sleep(wait)
            self._domain_last_request[host] = time.monotonic()

    async def _load_robots(self, client: httpx.AsyncClient, base_origin: str) -> RobotFileParser | None:
        if not self.respect_robots_txt:
            return None
        robots_url = urljoin(base_origin, "robots.txt")
        host = urlparse(base_origin).netloc.lower()
        await self._throttle_domain(host)
        try:
            resp = await client.get(robots_url)
            if resp.status_code != 200 or not resp.text:
                return None
            rp = RobotFileParser()
            rp.parse(resp.text.splitlines())
            return rp
        except Exception:
            return None

    async def _check_mx(self, domain: str) -> bool:
        if not self.require_mx_validation:
            return True
        if self._mx_checker is not None:
            res = self._mx_checker(domain)
            if asyncio.iscoroutine(res) or isinstance(res, Awaitable):
                return bool(await res)  # type: ignore[arg-type]
            return bool(res)
        return await asyncio.to_thread(default_mx_check, domain)

    async def extract_from_website(
        self,
        website: str | None,
        homepage_html: str | None = None,
        final_url: str | None = None,
    ) -> EmailExtractionResult:
        if not website or not website.strip():
            return EmailExtractionResult(email_status=EmailStatus.NO_EMAIL_FOUND)

        site_domain = normalize_domain(final_url or website)
        if not site_domain or is_social_domain(site_domain):
            return EmailExtractionResult(email_status=EmailStatus.NO_EMAIL_FOUND)

        base_url = final_url or (website if website.startswith(("http://", "https://")) else f"https://{website}")
        parsed = urlparse(base_url)
        base_origin = f"{parsed.scheme}://{parsed.netloc}/"

        candidates: list[str] = []
        source_pages: dict[str, str] = {}

        if homepage_html:
            for e in _extract_emails_from_html(homepage_html):
                candidates.append(e)
                source_pages.setdefault(e, base_url)

        # Discover contact/about links from homepage + fallback standard paths
        candidate_paths = [
            urljoin(base_origin, "/contact"),
            urljoin(base_origin, "/contact-us"),
            urljoin(base_origin, "/about"),
            urljoin(base_origin, "/about-us"),
        ]
        if homepage_html:
            soup = BeautifulSoup(homepage_html, "lxml")
            discovered_links: list[str] = []
            for a in soup.find_all("a", href=True):
                href = str(a.get("href") or "").strip()
                text = a.get_text(" ", strip=True).lower()
                low_href = href.lower()
                if any(k in low_href or k in text for k in ("contact", "about", "book", "appointment")):
                    abs_url = urljoin(base_url, href)
                    if normalize_domain(abs_url) == site_domain and abs_url not in discovered_links:
                        discovered_links.append(abs_url)
            # Prioritize links actually present on homepage, then common paths
            ordered = discovered_links + [p for p in candidate_paths if p not in discovered_links]
        else:
            ordered = [base_url] + candidate_paths

        # Respect robots.txt and fetch up to 3 pages
        if not candidates or homepage_html is None:
            async with self._make_client() as client:
                rp = await self._load_robots(client, base_origin)
                fetched_count = 0
                for page_url in ordered:
                    if fetched_count >= 3:
                        break
                    if rp is not None and not rp.can_fetch(self.user_agent, page_url):
                        continue
                    host = urlparse(page_url).netloc.lower()
                    await self._throttle_domain(host)
                    try:
                        resp = await client.get(page_url)
                    except Exception:
                        continue
                    fetched_count += 1
                    if resp.status_code >= 400 or not resp.text:
                        continue
                    for e in _extract_emails_from_html(resp.text):
                        candidates.append(e)
                        source_pages.setdefault(e, str(resp.url))
                    if candidates and homepage_html is not None:
                        break

        if not candidates:
            return EmailExtractionResult(
                email_status=EmailStatus.NO_EMAIL_FOUND,
                validation_note="No public email found on homepage, /contact, or /about.",
            )

        ranked = _rank_candidates(candidates, site_domain)
        had_valid_syntax = False
        for email in ranked:
            if not is_valid_email_syntax(email):
                continue
            had_valid_syntax = True
            dom = email.rsplit("@", 1)[1]
            if await self._check_mx(dom):
                return EmailExtractionResult(
                    email=email,
                    all_candidates=ranked,
                    email_status=EmailStatus.FOUND,
                    source_page=source_pages.get(email),
                    validation_note="Syntax and MX validated." if self.require_mx_validation else "Syntax validated.",
                )

        return EmailExtractionResult(
            email=None,
            all_candidates=ranked,
            email_status=EmailStatus.NO_MX if had_valid_syntax else EmailStatus.INVALID_SYNTAX,
            validation_note="Candidate emails found, but failed MX validation." if had_valid_syntax else "Invalid email syntax.",
        )

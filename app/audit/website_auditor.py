from __future__ import annotations

import asyncio
import json
import time
from typing import Any
from urllib.parse import urljoin, urlparse

import httpx
from bs4 import BeautifulSoup

from app.db import is_social_domain, normalize_domain
from app.models import AuditCategory, AuditResult

GENERIC_TITLES = {"home", "homepage", "welcome", "index", "untitled", "untitled document", "website"}
CONVERSION_KEYWORDS = (
    "contact",
    "book",
    "appointment",
    "schedule",
    "quote",
    "estimate",
    "reserve",
    "reservation",
    "call us",
    "get in touch",
    "inquire",
    "enquiry",
    "order",
    "consult",
)


def _ensure_url(website: str) -> str:
    raw = website.strip()
    if not raw.startswith(("http://", "https://")):
        return f"https://{raw}"
    return raw


class WebsiteAuditor:
    """Inspects a business website for mobile readiness, HTTPS, conversion paths, SEO, and AI-search signals."""

    def __init__(
        self,
        timeout_seconds: float = 12.0,
        slow_load_threshold_ms: int = 3500,
        user_agent: str = "OutreachStudioAuditor/1.0",
        client_factory: Any = None,
    ) -> None:
        self.timeout_seconds = timeout_seconds
        self.slow_load_threshold_ms = slow_load_threshold_ms
        self.user_agent = user_agent
        self._client_factory = client_factory

    def _make_client(self) -> httpx.AsyncClient:
        if self._client_factory is not None:
            return self._client_factory()
        return httpx.AsyncClient(
            timeout=self.timeout_seconds,
            follow_redirects=True,
            headers={"User-Agent": self.user_agent},
        )

    async def audit(self, website: str | None) -> tuple[AuditResult, str | None]:
        """Run a real, verified audit. Returns (AuditResult, homepage_html)."""
        if not website or not website.strip():
            return (
                AuditResult(
                    category=AuditCategory.NO_WEBSITE,
                    notes=["No website URL is listed on the business profile."],
                    summary="No website listed on business profile.",
                    signals={"has_website": False},
                ),
                None,
            )

        domain = normalize_domain(website)
        if is_social_domain(domain):
            return (
                AuditResult(
                    category=AuditCategory.SOCIAL_ONLY,
                    notes=[f"Business profile links only to a third-party/social page ({domain})."],
                    summary=f"Uses only social/directory URL ({domain}) instead of an owned business website.",
                    signals={"has_website": False, "social_only": True, "social_domain": domain},
                    checked_url=website,
                ),
                None,
            )

        target_url = _ensure_url(website)
        website_issues: list[str] = []
        seo_ai_issues: list[str] = []
        signals: dict[str, Any] = {"has_website": True}

        async with self._make_client() as client:
            start = time.perf_counter()
            resp: httpx.Response | None = None
            fetch_error: str | None = None
            try:
                resp = await client.get(target_url)
            except Exception as exc:
                # If https failed on an http-supplied domain, try http fallback to observe clearly
                if target_url.startswith("https://") and website.strip().startswith("http://"):
                    try:
                        resp = await client.get(website.strip())
                    except Exception as exc2:
                        fetch_error = str(exc2)
                else:
                    fetch_error = str(exc)
            load_ms = int((time.perf_counter() - start) * 1000)
            signals["load_time_ms"] = load_ms

            if resp is None:
                website_issues.append(f"Website could not be reached cleanly ({fetch_error or 'connection error'}).")
                signals["reachable"] = False
                return (
                    AuditResult(
                        category=AuditCategory.NEEDS_WEBSITE_UPGRADE,
                        notes=website_issues,
                        summary="; ".join(website_issues),
                        signals=signals,
                        checked_url=target_url,
                        load_time_ms=load_ms,
                    ),
                    None,
                )

            final_url = str(resp.url)
            status_code = resp.status_code
            signals["reachable"] = True
            signals["http_status"] = status_code
            signals["final_url"] = final_url

            final_parsed = urlparse(final_url)
            is_https = final_parsed.scheme.lower() == "https"
            signals["https"] = is_https
            if not is_https:
                website_issues.append("Website is not served over HTTPS.")

            if status_code >= 400:
                website_issues.append(f"Homepage returned HTTP {status_code}.")
                return (
                    AuditResult(
                        category=AuditCategory.NEEDS_WEBSITE_UPGRADE,
                        notes=website_issues,
                        summary="; ".join(website_issues),
                        signals=signals,
                        checked_url=target_url,
                        final_url=final_url,
                        load_time_ms=load_ms,
                        http_status=status_code,
                    ),
                    None,
                )

            if load_ms > self.slow_load_threshold_ms:
                website_issues.append(f"Homepage loaded slowly ({load_ms} ms).")

            html = resp.text or ""
            soup = BeautifulSoup(html, "lxml")

            # Mobile viewport check
            viewport_tag = soup.find("meta", attrs={"name": lambda v: isinstance(v, str) and v.lower() == "viewport"})
            viewport_content = (viewport_tag.get("content") or "") if viewport_tag else ""
            has_viewport = bool(viewport_tag and "width=" in viewport_content.lower())
            signals["has_viewport"] = has_viewport
            if not has_viewport:
                website_issues.append("Missing mobile <meta name=\"viewport\"> tag for smartphone responsiveness.")

            # Conversion path check
            has_form = soup.find("form") is not None
            has_tel_or_mailto = any(
                (a.get("href") or "").strip().lower().startswith(("tel:", "mailto:"))
                for a in soup.find_all("a", href=True)
            )
            has_cta_link = False
            for el in soup.find_all(["a", "button"]):
                text = " ".join(el.get_text(" ", strip=True).lower().split())
                href = (el.get("href") or "").lower()
                if any(kw in text or kw in href for kw in CONVERSION_KEYWORDS):
                    has_cta_link = True
                    break
            has_conversion = has_form or has_tel_or_mailto or has_cta_link
            signals["has_conversion_path"] = has_conversion
            if not has_conversion:
                website_issues.append("No clear visitor conversion path (booking link, quote form, or click-to-call/contact CTA) detected on homepage.")

            # SEO & AI-Readiness checks
            title_tag = soup.find("title")
            title_text = " ".join(title_tag.get_text(" ", strip=True).split()) if title_tag else ""
            signals["title"] = title_text
            title_ok = bool(title_text) and len(title_text) >= 15 and title_text.lower() not in GENERIC_TITLES
            signals["title_ok"] = title_ok
            if not title_text:
                seo_ai_issues.append("Missing HTML <title> tag.")
            elif not title_ok:
                seo_ai_issues.append(f"HTML <title> is weak or generic ('{title_text[:60]}').")

            desc_tag = soup.find("meta", attrs={"name": lambda v: isinstance(v, str) and v.lower() == "description"})
            desc_text = " ".join((desc_tag.get("content") or "").split()) if desc_tag else ""
            desc_ok = len(desc_text) >= 30
            signals["meta_description_ok"] = desc_ok
            if not desc_text:
                seo_ai_issues.append("Missing <meta name=\"description\"> tag for search snippets.")
            elif not desc_ok:
                seo_ai_issues.append("Meta description is very short (< 30 characters).")

            h1_tags = [h.get_text(" ", strip=True) for h in soup.find_all("h1") if h.get_text(" ", strip=True)]
            has_h1 = len(h1_tags) > 0
            signals["has_h1"] = has_h1
            if not has_h1:
                seo_ai_issues.append("Missing primary <h1> heading on homepage.")

            # JSON-LD / Schema.org check (critical for AI search engines)
            has_json_ld = False
            for script in soup.find_all("script", attrs={"type": lambda v: isinstance(v, str) and "ld+json" in v.lower()}):
                raw_json = (script.string or script.get_text() or "").strip()
                if not raw_json:
                    continue
                try:
                    parsed_ld = json.loads(raw_json)
                    if parsed_ld:
                        has_json_ld = True
                        break
                except Exception:
                    if "schema.org" in raw_json.lower():
                        has_json_ld = True
                        break
            if not has_json_ld:
                # Also accept Schema.org microdata
                micro = soup.find(attrs={"itemtype": lambda v: isinstance(v, str) and "schema.org" in v.lower()})
                if micro:
                    has_json_ld = True
            signals["has_json_ld"] = has_json_ld
            if not has_json_ld:
                seo_ai_issues.append("Missing Schema.org JSON-LD structured data used by Google and AI assistants (ChatGPT, Gemini, Perplexity).")

            # OpenGraph check
            og_title = soup.find("meta", attrs={"property": lambda v: isinstance(v, str) and v.lower() == "og:title"})
            og_desc = soup.find("meta", attrs={"property": lambda v: isinstance(v, str) and v.lower() == "og:description"})
            has_og = bool(og_title and og_title.get("content")) and bool(og_desc and og_desc.get("content"))
            signals["has_open_graph"] = has_og
            if not has_og:
                seo_ai_issues.append("Missing OpenGraph metadata (og:title / og:description).")

            # Concurrent check of /robots.txt and /sitemap.xml
            base_origin = f"{final_parsed.scheme}://{final_parsed.netloc}/"
            robots_ok, sitemap_ok = await asyncio.gather(
                self._check_text_resource(client, urljoin(base_origin, "robots.txt")),
                self._check_sitemap(client, urljoin(base_origin, "sitemap.xml")),
            )
            signals["has_robots_txt"] = robots_ok
            signals["has_sitemap_xml"] = sitemap_ok
            if not robots_ok:
                seo_ai_issues.append("Missing or unreachable /robots.txt.")
            if not sitemap_ok:
                seo_ai_issues.append("Missing or unreachable /sitemap.xml for search & AI indexing.")

        all_notes = website_issues + seo_ai_issues
        if website_issues:
            category = AuditCategory.NEEDS_WEBSITE_UPGRADE
        elif seo_ai_issues:
            category = AuditCategory.NEEDS_SEO_AI_UPGRADE
        else:
            category = AuditCategory.WELL_OPTIMIZED
            all_notes = ["Website passes HTTPS, mobile viewport, conversion path, SEO metadata, and Schema.org structured data checks."]

        return (
            AuditResult(
                category=category,
                notes=all_notes,
                summary=" ".join(all_notes[:3]),
                signals=signals,
                checked_url=target_url,
                final_url=final_url,
                load_time_ms=load_ms,
                http_status=status_code,
            ),
            html,
        )

    async def _check_text_resource(self, client: httpx.AsyncClient, url: str) -> bool:
        try:
            r = await client.get(url)
            return r.status_code == 200 and bool((r.text or "").strip())
        except Exception:
            return False

    async def _check_sitemap(self, client: httpx.AsyncClient, url: str) -> bool:
        try:
            r = await client.get(url)
            if r.status_code != 200:
                return False
            body = (r.text or "").lower()
            return "<urlset" in body or "<sitemapindex" in body or "<?xml" in body
        except Exception:
            return False

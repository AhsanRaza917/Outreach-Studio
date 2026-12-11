from __future__ import annotations

import httpx
import pytest

from app.audit.website_auditor import WebsiteAuditor
from app.models import AuditCategory


def _mock_client_factory(routes: dict[str, tuple[int, str]]):
    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url in routes:
            status, body = routes[url]
            return httpx.Response(status_code=status, text=body, request=request)
        return httpx.Response(status_code=404, text="Not found", request=request)

    transport = httpx.MockTransport(handler)
    return lambda: httpx.AsyncClient(transport=transport, follow_redirects=True)


@pytest.mark.asyncio
async def test_audit_no_website_and_social_only() -> None:
    auditor = WebsiteAuditor()
    res_none, html_none = await auditor.audit(None)
    assert res_none.category == AuditCategory.NO_WEBSITE
    assert html_none is None

    res_social, html_social = await auditor.audit("https://www.instagram.com/mycafe")
    assert res_social.category == AuditCategory.SOCIAL_ONLY
    assert html_social is None


@pytest.mark.asyncio
async def test_audit_needs_website_upgrade_missing_viewport_and_http() -> None:
    routes = {
        "http://oldbiz.test/": (
            200,
            "<html><head><title>Old Biz Dental Clinic</title></head><body><h1>Welcome</h1></body></html>",
        ),
        "http://oldbiz.test": (
            200,
            "<html><head><title>Old Biz Dental Clinic</title></head><body><h1>Welcome</h1></body></html>",
        ),
    }
    auditor = WebsiteAuditor(client_factory=_mock_client_factory(routes))
    res, _ = await auditor.audit("http://oldbiz.test/")
    assert res.category == AuditCategory.NEEDS_WEBSITE_UPGRADE
    assert res.signals["https"] is False
    assert res.signals["has_viewport"] is False
    assert res.signals["has_conversion_path"] is False


@pytest.mark.asyncio
async def test_audit_needs_seo_ai_upgrade() -> None:
    routes = {
        "https://modern.test/": (
            200,
            """
            <html>
              <head>
                <meta name="viewport" content="width=device-width, initial-scale=1.0" />
                <title>Home</title>
              </head>
              <body>
                <a href="tel:+15551234">Call Us to Book</a>
              </body>
            </html>
            """,
        ),
    }
    auditor = WebsiteAuditor(client_factory=_mock_client_factory(routes))
    res, _ = await auditor.audit("https://modern.test/")
    assert res.category == AuditCategory.NEEDS_SEO_AI_UPGRADE
    assert res.signals["https"] is True
    assert res.signals["has_viewport"] is True
    assert res.signals["has_conversion_path"] is True
    assert res.signals["has_json_ld"] is False
    assert res.signals["meta_description_ok"] is False
    assert res.signals["has_sitemap_xml"] is False
    assert any("JSON-LD" in n for n in res.notes)


@pytest.mark.asyncio
async def test_audit_well_optimized_records_no_fabricated_flaws() -> None:
    routes = {
        "https://perfect.test/": (
            200,
            """
            <html>
              <head>
                <meta name="viewport" content="width=device-width, initial-scale=1.0" />
                <title>Perfect Dental Studio — Cosmetic & Family Dentistry</title>
                <meta name="description" content="Trusted family and cosmetic dental clinic offering gentle care and same-day appointments." />
                <meta property="og:title" content="Perfect Dental Studio" />
                <meta property="og:description" content="Family & cosmetic dental clinic." />
                <script type="application/ld+json">
                  {"@context": "https://schema.org", "@type": "Dentist", "name": "Perfect Dental Studio"}
                </script>
              </head>
              <body>
                <h1>Perfect Dental Studio</h1>
                <a href="/book">Book Appointment</a>
              </body>
            </html>
            """,
        ),
        "https://perfect.test/robots.txt": (200, "User-agent: *\nAllow: /\n"),
        "https://perfect.test/sitemap.xml": (200, '<?xml version="1.0"?><urlset></urlset>'),
    }
    auditor = WebsiteAuditor(client_factory=_mock_client_factory(routes))
    res, _ = await auditor.audit("https://perfect.test/")
    assert res.category == AuditCategory.WELL_OPTIMIZED
    assert res.signals["has_json_ld"] is True
    assert res.signals["has_sitemap_xml"] is True
    assert res.signals["has_robots_txt"] is True

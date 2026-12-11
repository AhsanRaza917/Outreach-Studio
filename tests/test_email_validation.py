from __future__ import annotations

import httpx
import pytest

from app.audit.email_extractor import EmailExtractor, is_valid_email_syntax
from app.models import EmailStatus


def _mock_client_factory(routes: dict[str, tuple[int, str]]):
    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url in routes:
            status, body = routes[url]
            return httpx.Response(status_code=status, text=body, request=request)
        return httpx.Response(status_code=404, text="", request=request)

    transport = httpx.MockTransport(handler)
    return lambda: httpx.AsyncClient(transport=transport, follow_redirects=True)


def test_email_syntax_filtering() -> None:
    assert is_valid_email_syntax("contact@acmedental.com") is True
    assert is_valid_email_syntax("dr.smith+booking@clinic.co.uk") is True
    assert is_valid_email_syntax("icon@2x.png") is False
    assert is_valid_email_syntax("noreply@acmedental.com") is False
    assert is_valid_email_syntax("user@example.com") is False
    assert is_valid_email_syntax("not-an-email") is False


@pytest.mark.asyncio
async def test_email_extraction_robots_and_mx() -> None:
    routes = {
        "https://clinic.test/robots.txt": (200, "User-agent: *\nDisallow: /private-contact\nAllow: /about\n"),
        "https://clinic.test/private-contact": (200, "<a href='mailto:secret@clinic.test'>Secret</a>"),
        "https://clinic.test/about": (200, "<p>Reach us at <a href='mailto:appointments@clinic.test'>appointments@clinic.test</a></p>"),
    }
    homepage = """
    <html><body>
      <a href="/private-contact">Private</a>
      <a href="/about">About Us</a>
    </body></html>
    """
    extractor = EmailExtractor(
        per_domain_delay_seconds=0.0,
        respect_robots_txt=True,
        require_mx_validation=True,
        client_factory=_mock_client_factory(routes),
        mx_checker=lambda domain: domain == "clinic.test",
    )
    res = await extractor.extract_from_website("https://clinic.test/", homepage_html=homepage, final_url="https://clinic.test/")
    assert res.email_status == EmailStatus.FOUND
    assert res.email == "appointments@clinic.test"
    assert "secret@clinic.test" not in res.all_candidates

    # Test MX failure -> NO_MX
    extractor_no_mx = EmailExtractor(
        per_domain_delay_seconds=0.0,
        require_mx_validation=True,
        client_factory=_mock_client_factory(routes),
        mx_checker=lambda _domain: False,
    )
    res_nomx = await extractor_no_mx.extract_from_website("https://clinic.test/", homepage_html=homepage, final_url="https://clinic.test/")
    assert res_nomx.email_status == EmailStatus.NO_MX
    assert res_nomx.email is None

    # Test no email anywhere -> NO_EMAIL_FOUND
    extractor_empty = EmailExtractor(
        per_domain_delay_seconds=0.0,
        client_factory=_mock_client_factory({}),
        mx_checker=lambda _domain: True,
    )
    res_empty = await extractor_empty.extract_from_website("https://empty.test/", homepage_html="<html><body>No emails here</body></html>", final_url="https://empty.test/")
    assert res_empty.email_status == EmailStatus.NO_EMAIL_FOUND

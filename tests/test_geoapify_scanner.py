from __future__ import annotations

import httpx
import pytest

from app.config import Settings
from app.playbooks import PlaybookRegistry
from app.scanners import ScannerRouter
from app.scanners.geoapify import GeoapifyScanner


@pytest.mark.asyncio
async def test_geoapify_scanner_pagination_and_fields() -> None:
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        calls.append(url)
        if "geocode/search" in url:
            return httpx.Response(
                200,
                json={
                    "type": "FeatureCollection",
                    "features": [
                        {
                            "bbox": [88.24, 22.43, 88.46, 22.63],
                            "geometry": {"coordinates": [88.36, 22.57]},
                        }
                    ],
                },
                request=request,
            )
        if "v2/places" in url:
            if "offset=0" in url:
                return httpx.Response(
                    200,
                    json={
                        "type": "FeatureCollection",
                        "features": [
                            {
                                "properties": {
                                    "place_id": "gp-1",
                                    "name": "Smile Studio Kolkata",
                                    "formatted": "Park Street, Kolkata, India",
                                    "categories": ["healthcare.dentist"],
                                    "website": "https://smilestudio.example.in",
                                    "contact": {"phone": "+91-33-2222-1111"},
                                    "datasource": {"raw": {"osm_type": "node", "osm_id": 1001}},
                                }
                            },
                            {
                                "properties": {
                                    "place_id": "gp-2",
                                    "name": "City Dental Care",
                                    "formatted": "Salt Lake, Kolkata, India",
                                    "categories": ["healthcare.dentist"],
                                    "contact": {"phone": 9876543210},
                                }
                            },
                        ],
                    },
                    request=request,
                )
            return httpx.Response(
                200,
                json={
                    "type": "FeatureCollection",
                    "features": [
                        {
                            "properties": {
                                "place_id": "gp-3",
                                "name": "Ballygunge Dental",
                                "formatted": "Ballygunge, Kolkata",
                                "categories": ["healthcare.dentist"],
                            }
                        }
                    ],
                },
                request=request,
            )
        return httpx.Response(404, text="Not found", request=request)

    transport = httpx.MockTransport(handler)
    scanner = GeoapifyScanner(
        api_key="test-key",
        client_factory=lambda: httpx.AsyncClient(transport=transport),
    )
    playbook = PlaybookRegistry().resolve("dentists")

    page1 = await scanner.scan_page("Kolkata", "India", "dentists", playbook, page_token=None, max_results=2)
    assert page1.adapter_used == "geoapify"
    assert page1.exhausted is False
    assert page1.next_page_token == "2"
    assert len(page1.businesses) == 2
    assert page1.businesses[0].place_id == "osm:node:1001"
    assert page1.businesses[0].website == "https://smilestudio.example.in"
    assert page1.businesses[0].phone == "+91-33-2222-1111"
    assert page1.businesses[1].place_id == "geoapify:gp-2"
    assert page1.businesses[1].phone == "9876543210"

    page2 = await scanner.scan_page(
        "Kolkata", "India", "dentists", playbook, page_token=page1.next_page_token, max_results=2
    )
    assert page2.exhausted is True
    assert page2.next_page_token is None
    assert len(page2.businesses) == 1
    assert page2.businesses[0].name == "Ballygunge Dental"


def test_scanner_router_prefers_geoapify_when_configured() -> None:
    settings = Settings(SCANNER_PROVIDER="auto", GOOGLE_PLACES_API_KEY=None, GEOAPIFY_API_KEY="geo-123")
    router = ScannerRouter(settings)
    assert router._choose_primary().name == "geoapify"

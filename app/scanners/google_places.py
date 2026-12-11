from __future__ import annotations

import logging
from typing import Any

import httpx

from app.models import DiscoveredBusiness, ScanPageResult
from app.playbooks import NichePlaybook
from app.scanners.base import BusinessScanner

logger = logging.getLogger(__name__)

PLACES_TEXT_SEARCH_URL = "https://places.googleapis.com/v1/places:searchText"
PLACES_FIELD_MASK = ",".join(
    [
        "nextPageToken",
        "places.id",
        "places.displayName",
        "places.formattedAddress",
        "places.nationalPhoneNumber",
        "places.internationalPhoneNumber",
        "places.websiteUri",
        "places.googleMapsUri",
        "places.types",
        "places.businessStatus",
        "places.rating",
        "places.userRatingCount",
    ]
)


class GooglePlacesScannerError(RuntimeError):
    pass


class GooglePlacesScanner(BusinessScanner):
    name = "google_places"

    def __init__(self, api_key: str, timeout: float = 15.0) -> None:
        self.api_key = api_key
        self.timeout = timeout

    async def scan_page(
        self,
        city: str,
        country: str,
        niche: str,
        playbook: NichePlaybook,
        page_token: str | None = None,
        grid_index: int = 0,
        max_results: int = 20,
    ) -> ScanPageResult:
        queries = playbook.search_queries or [niche]
        if grid_index >= len(queries):
            return ScanPageResult(
                businesses=[],
                next_page_token=None,
                next_grid_index=grid_index,
                exhausted=True,
                adapter_used=self.name,
            )

        query_term = queries[grid_index]
        location_label = f"{city}, {country}" if city.lower() != country.lower() else country
        payload: dict[str, Any] = {
            "textQuery": f"{query_term} in {location_label}",
            "pageSize": min(max(1, max_results), 20),
        }
        if page_token:
            payload["pageToken"] = page_token

        headers = {
            "Content-Type": "application/json",
            "X-Goog-Api-Key": self.api_key,
            "X-Goog-FieldMask": PLACES_FIELD_MASK,
        }

        async with httpx.AsyncClient(timeout=self.timeout) as client:
            resp = await client.post(PLACES_TEXT_SEARCH_URL, json=payload, headers=headers)
            if resp.status_code >= 400:
                raise GooglePlacesScannerError(
                    f"Google Places API error {resp.status_code}: {resp.text[:300]}"
                )
            data = resp.json()

        places = data.get("places", []) or []
        businesses: list[DiscoveredBusiness] = []
        for p in places:
            if p.get("businessStatus") == "CLOSED_PERMANENTLY":
                continue
            display_name = (p.get("displayName") or {}).get("text") or ""
            if not display_name.strip():
                continue
            businesses.append(
                DiscoveredBusiness(
                    place_id=p.get("id"),
                    name=display_name.strip(),
                    niche=niche,
                    city=city,
                    country=country,
                    address=p.get("formattedAddress"),
                    phone=p.get("internationalPhoneNumber") or p.get("nationalPhoneNumber"),
                    website=p.get("websiteUri"),
                    google_maps_url=p.get("googleMapsUri"),
                    source=self.name,
                    raw_types=list(p.get("types") or []),
                    rating=p.get("rating"),
                    user_rating_count=p.get("userRatingCount"),
                )
            )

        next_token = data.get("nextPageToken")
        if next_token:
            return ScanPageResult(
                businesses=businesses,
                next_page_token=next_token,
                next_grid_index=grid_index,
                exhausted=False,
                adapter_used=self.name,
            )

        next_grid = grid_index + 1
        exhausted = next_grid >= len(queries)
        return ScanPageResult(
            businesses=businesses,
            next_page_token=None,
            next_grid_index=next_grid,
            exhausted=exhausted,
            adapter_used=self.name,
        )

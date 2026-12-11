from __future__ import annotations

import logging
from typing import Any

import httpx

from app.models import DiscoveredBusiness, ScanPageResult
from app.playbooks import NichePlaybook
from app.scanners.base import BusinessScanner

logger = logging.getLogger(__name__)

GEOAPIFY_PLACES_URL = "https://api.geoapify.com/v2/places"
GEOAPIFY_GEOCODE_URL = "https://api.geoapify.com/v1/geocode/search"

DEFAULT_NICHE_CATEGORIES: dict[str, list[str]] = {
    "dentists": ["healthcare.dentist"],
    "restaurants": ["catering.restaurant", "catering.cafe"],
    "contractors": ["office.company"],
    "salons": ["service.beauty"],
    "clinics": ["healthcare.clinic_or_praxis", "healthcare.hospital"],
    "law_firms": ["office.lawyer"],
    "real_estate": ["office.estate_agent"],
    "auto_repair": ["service.vehicle"],
}

EXCLUDED_AUTO_CATEGORIES = {
    "service.vehicle.fuel",
    "service.vehicle.charging_station",
    "service.vehicle.parking",
}


class GeoapifyScannerError(RuntimeError):
    pass


class GeoapifyScanner(BusinessScanner):
    """Discovers local businesses via Geoapify Places API v2 (free tier, no card required)."""

    name = "geoapify"

    def __init__(
        self,
        api_key: str,
        timeout: float = 20.0,
        max_per_cursor: int = 200,
        client_factory: Any = None,
    ) -> None:
        self.api_key = api_key
        self.timeout = timeout
        self.max_per_cursor = max_per_cursor
        self._client_factory = client_factory
        self._bbox_cache: dict[str, tuple[float, float, float, float]] = {}

    def _make_client(self) -> httpx.AsyncClient:
        if self._client_factory is not None:
            return self._client_factory()
        return httpx.AsyncClient(timeout=self.timeout)

    async def _resolve_bbox(
        self,
        client: httpx.AsyncClient,
        city: str,
        country: str,
    ) -> tuple[float, float, float, float] | None:
        cache_key = f"{city.lower()}|{country.lower()}"
        if cache_key in self._bbox_cache:
            return self._bbox_cache[cache_key]

        q = f"{city}, {country}" if city.lower() != country.lower() else country
        resp = await client.get(
            GEOAPIFY_GEOCODE_URL,
            params={"text": q, "limit": 1, "apiKey": self.api_key},
        )
        if resp.status_code >= 400:
            raise GeoapifyScannerError(f"Geoapify Geocode error {resp.status_code}: {resp.text[:250]}")

        features = resp.json().get("features") or []
        if not features:
            return None

        feat = features[0]
        raw_bbox = feat.get("bbox")
        if raw_bbox and len(raw_bbox) == 4:
            # GeoJSON bbox: [minLon (west), minLat (south), maxLon (east), maxLat (north)]
            west, south, east, north = (
                float(raw_bbox[0]),
                float(raw_bbox[1]),
                float(raw_bbox[2]),
                float(raw_bbox[3]),
            )
            if (north - south) > 1.0 or (east - west) > 1.0:
                coords = (feat.get("geometry") or {}).get("coordinates") or []
                if len(coords) >= 2:
                    c_lon, c_lat = float(coords[0]), float(coords[1])
                else:
                    c_lon, c_lat = (west + east) / 2.0, (south + north) / 2.0
                south, north = c_lat - 0.18, c_lat + 0.18
                west, east = c_lon - 0.18, c_lon + 0.18
            bbox = (south, west, north, east)
        else:
            coords = (feat.get("geometry") or {}).get("coordinates") or []
            if len(coords) < 2:
                return None
            c_lon, c_lat = float(coords[0]), float(coords[1])
            bbox = (c_lat - 0.15, c_lon - 0.15, c_lat + 0.15, c_lon + 0.15)

        self._bbox_cache[cache_key] = bbox
        return bbox

    def _resolve_categories(self, niche: str, playbook: NichePlaybook) -> tuple[list[str], bool]:
        if playbook.geoapify_categories:
            return playbook.geoapify_categories, False
        if playbook.key in DEFAULT_NICHE_CATEGORIES:
            return DEFAULT_NICHE_CATEGORIES[playbook.key], False
        return ["commercial", "catering", "healthcare", "service", "office"], True

    async def scan_page(
        self,
        city: str,
        country: str,
        niche: str,
        playbook: NichePlaybook,
        page_token: str | None = None,
        grid_index: int = 0,
        max_results: int = 40,
    ) -> ScanPageResult:
        offset = int(page_token) if page_token else 0
        if offset >= self.max_per_cursor:
            return ScanPageResult(
                businesses=[],
                next_page_token=None,
                next_grid_index=grid_index + 1,
                exhausted=True,
                adapter_used=self.name,
            )

        page_size = max(1, min(max_results, 50))
        categories, is_generic_fallback = self._resolve_categories(niche, playbook)

        async with self._make_client() as client:
            bbox = await self._resolve_bbox(client, city, country)
            if not bbox:
                logger.warning("Geoapify could not resolve bounding box for %s, %s", city, country)
                return ScanPageResult(
                    businesses=[],
                    next_page_token=None,
                    next_grid_index=1,
                    exhausted=True,
                    adapter_used=self.name,
                )

            south, west, north, east = bbox
            resp = await client.get(
                GEOAPIFY_PLACES_URL,
                params={
                    "categories": ",".join(categories),
                    "filter": f"rect:{west:.6f},{south:.6f},{east:.6f},{north:.6f}",
                    "limit": page_size,
                    "offset": offset,
                    "apiKey": self.api_key,
                },
            )
            if resp.status_code >= 400:
                raise GeoapifyScannerError(f"Geoapify Places error {resp.status_code}: {resp.text[:250]}")
            data: dict[str, Any] = resp.json()

        features = data.get("features") or []
        businesses: list[DiscoveredBusiness] = []
        niche_words = [w for w in niche.lower().replace("_", " ").split() if len(w) > 2]

        for feat in features:
            props = feat.get("properties") or {}
            name = (props.get("name") or "").strip()
            if not name:
                continue

            feat_cats = [str(c) for c in (props.get("categories") or [])]
            if playbook.key == "auto_repair" and any(c in EXCLUDED_AUTO_CATEGORIES for c in feat_cats):
                if "service.vehicle.repair" not in feat_cats:
                    continue

            if is_generic_fallback and niche_words:
                haystack = f"{name.lower()} {' '.join(feat_cats).lower()}"
                if not any(w in haystack for w in niche_words):
                    continue

            raw_tags = ((props.get("datasource") or {}).get("raw") or {})
            raw_website = props.get("website") or raw_tags.get("website") or raw_tags.get("contact:website") or raw_tags.get("url")
            website = str(raw_website).strip() if raw_website is not None and str(raw_website).strip() else None
            contact = props.get("contact") or {}
            raw_phone = contact.get("phone") or raw_tags.get("phone") or raw_tags.get("contact:phone")
            phone = str(raw_phone).strip() if raw_phone is not None and str(raw_phone).strip() else None
            raw_addr = props.get("formatted")
            address = str(raw_addr).strip() if raw_addr is not None and str(raw_addr).strip() else None

            place_id_val = props.get("place_id")
            osm_type = raw_tags.get("osm_type")
            osm_id = raw_tags.get("osm_id")
            if osm_type and osm_id:
                place_id = f"osm:{osm_type}:{osm_id}"
                osm_url = f"https://www.openstreetmap.org/{osm_type}/{osm_id}"
            elif place_id_val:
                place_id = f"geoapify:{place_id_val}"
                osm_url = None
            else:
                place_id = None
                osm_url = None

            businesses.append(
                DiscoveredBusiness(
                    place_id=place_id,
                    name=name,
                    niche=niche,
                    city=city,
                    country=country,
                    address=address,
                    phone=phone,
                    website=website,
                    google_maps_url=osm_url,
                    source=self.name,
                    raw_types=feat_cats,
                )
            )

        next_offset = offset + len(features)
        exhausted = len(features) < page_size or next_offset >= self.max_per_cursor
        return ScanPageResult(
            businesses=businesses,
            next_page_token=None if exhausted else str(next_offset),
            next_grid_index=grid_index + (1 if exhausted else 0),
            exhausted=exhausted,
            adapter_used=self.name,
        )

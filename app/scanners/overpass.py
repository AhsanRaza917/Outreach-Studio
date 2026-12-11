from __future__ import annotations

import asyncio
import logging
import time
from typing import Any

import httpx

from app.models import DiscoveredBusiness, ScanPageResult
from app.playbooks import NichePlaybook
from app.scanners.base import BusinessScanner

logger = logging.getLogger(__name__)


def _split_bbox_quadrants(bbox: tuple[float, float, float, float]) -> list[tuple[float, float, float, float]]:
    south, west, north, east = bbox
    mid_lat = (south + north) / 2.0
    mid_lon = (west + east) / 2.0
    return [
        (south, west, mid_lat, mid_lon),
        (south, mid_lon, mid_lat, east),
        (mid_lat, west, north, mid_lon),
        (mid_lat, mid_lon, north, east),
    ]


class OverpassScanner(BusinessScanner):
    """Free OpenStreetMap Overpass API fallback scanner with 4-quadrant city tiling."""

    name = "overpass"

    def __init__(
        self,
        overpass_url: str = "https://overpass-api.de/api/interpreter",
        nominatim_url: str = "https://nominatim.openstreetmap.org/search",
        user_agent: str = "OutreachStudio/1.0",
        timeout: float = 25.0,
    ) -> None:
        self.overpass_url = overpass_url
        self.nominatim_url = nominatim_url
        self.user_agent = user_agent
        self.timeout = timeout
        self._bbox_cache: dict[str, tuple[float, float, float, float]] = {}
        self._overpass_cooldown_until: float = 0.0
        self._last_nominatim_call: float = 0.0

    async def _throttle_nominatim(self) -> None:
        elapsed = time.monotonic() - self._last_nominatim_call
        if elapsed < 1.1:
            await asyncio.sleep(1.1 - elapsed)
        self._last_nominatim_call = time.monotonic()

    async def _resolve_bbox(self, client: httpx.AsyncClient, city: str, country: str) -> tuple[float, float, float, float] | None:
        cache_key = f"{city.lower()}|{country.lower()}"
        if cache_key in self._bbox_cache:
            return self._bbox_cache[cache_key]

        await self._throttle_nominatim()
        q = f"{city}, {country}" if city.lower() != country.lower() else country
        resp = await client.get(
            self.nominatim_url,
            params={"q": q, "format": "jsonv2", "limit": 1},
            headers={"User-Agent": self.user_agent},
        )
        if resp.status_code >= 400:
            return None
        items = resp.json()
        if not items:
            return None
        bb = items[0].get("boundingbox")
        if not bb or len(bb) != 4:
            return None
        # Nominatim returns [south, north, west, east]
        south, north, west, east = float(bb[0]), float(bb[1]), float(bb[2]), float(bb[3])
        # Clamp oversized bboxes (e.g. entire country) to a reasonable metro box around center
        if (north - south) > 1.0 or (east - west) > 1.0:
            c_lat = float(items[0].get("lat", (south + north) / 2.0))
            c_lon = float(items[0].get("lon", (west + east) / 2.0))
            south, north = c_lat - 0.18, c_lat + 0.18
            west, east = c_lon - 0.18, c_lon + 0.18

        bbox = (south, west, north, east)
        self._bbox_cache[cache_key] = bbox
        return bbox

    def _build_overpass_query(
        self,
        bbox: tuple[float, float, float, float],
        niche: str,
        playbook: NichePlaybook,
        max_results: int,
    ) -> str:
        south, west, north, east = bbox
        bb_str = f"{south:.6f},{west:.6f},{north:.6f},{east:.6f}"
        selectors: list[str] = []
        if playbook.osm_tags:
            for tag in playbook.osm_tags:
                k = tag.get("key")
                v = tag.get("value")
                if k and v:
                    selectors.append(f'nwr["{k}"="{v}"]["name"]({bb_str});')
        else:
            safe_term = niche.replace('"', "").strip()
            selectors.append(f'nwr["name"~"{safe_term}",i]({bb_str});')
            selectors.append(f'nwr["amenity"~"{safe_term}",i]({bb_str});')
            selectors.append(f'nwr["shop"~"{safe_term}",i]({bb_str});')

        body = "\n  ".join(selectors)
        return f"""[out:json][timeout:20];
(
  {body}
);
out center {max(10, min(max_results, 100))};"""

    async def _scan_via_nominatim_poi(
        self,
        client: httpx.AsyncClient,
        bbox: tuple[float, float, float, float],
        city: str,
        country: str,
        niche: str,
        playbook: NichePlaybook,
        grid_index: int,
        max_results: int,
    ) -> ScanPageResult:
        """Fallback free OSM POI discovery using Nominatim bounded search with extratags."""
        queries = playbook.search_queries or [niche]
        if grid_index >= len(queries):
            return ScanPageResult(
                businesses=[],
                next_page_token=None,
                next_grid_index=grid_index,
                exhausted=True,
                adapter_used="nominatim",
            )

        south, west, north, east = bbox
        viewbox = f"{west:.6f},{north:.6f},{east:.6f},{south:.6f}"
        term = queries[grid_index]
        await self._throttle_nominatim()
        resp = await client.get(
            self.nominatim_url,
            params={
                "q": term,
                "format": "jsonv2",
                "extratags": 1,
                "addressdetails": 1,
                "viewbox": viewbox,
                "bounded": 1,
                "limit": max(1, min(max_results, 40)),
            },
            headers={"User-Agent": self.user_agent},
        )
        if resp.status_code >= 400:
            raise RuntimeError(f"Nominatim POI search error {resp.status_code}: {resp.text[:200]}")

        items = resp.json() or []
        businesses: list[DiscoveredBusiness] = []
        for item in items:
            osm_type = item.get("osm_type") or "node"
            osm_id = item.get("osm_id")
            extratags = item.get("extratags") or {}
            addr = item.get("address") or {}
            name = (
                item.get("name")
                or addr.get(item.get("type") or "")
                or (item.get("display_name") or "").split(",")[0]
            ).strip()
            if not name or item.get("category") == "boundary":
                continue
            website = extratags.get("contact:website") or extratags.get("website") or extratags.get("url")
            phone = extratags.get("contact:phone") or extratags.get("phone")
            place_id = f"osm:{osm_type}:{osm_id}" if osm_id else None
            osm_url = f"https://www.openstreetmap.org/{osm_type}/{osm_id}" if osm_id else None
            businesses.append(
                DiscoveredBusiness(
                    place_id=place_id,
                    name=name,
                    niche=niche,
                    city=city,
                    country=country,
                    address=item.get("display_name"),
                    phone=phone,
                    website=website,
                    google_maps_url=osm_url,
                    source="nominatim",
                )
            )

        next_grid = grid_index + 1
        return ScanPageResult(
            businesses=businesses,
            next_page_token=None,
            next_grid_index=next_grid,
            exhausted=next_grid >= len(queries),
            adapter_used="nominatim",
        )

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
        if page_token == "nominatim" or time.monotonic() < self._overpass_cooldown_until:
            async with httpx.AsyncClient(timeout=self.timeout) as client:
                bbox = await self._resolve_bbox(client, city, country)
                if not bbox:
                    return ScanPageResult(
                        businesses=[],
                        next_page_token=None,
                        next_grid_index=grid_index + 1,
                        exhausted=True,
                        adapter_used="nominatim",
                    )
                res = await self._scan_via_nominatim_poi(
                    client, bbox, city, country, niche, playbook, grid_index, max_results
                )
                if not res.exhausted:
                    res.next_page_token = "nominatim"
                return res

        if grid_index >= 4:
            return ScanPageResult(
                businesses=[],
                next_page_token=None,
                next_grid_index=grid_index,
                exhausted=True,
                adapter_used=self.name,
            )

        async with httpx.AsyncClient(timeout=self.timeout) as client:
            bbox = await self._resolve_bbox(client, city, country)
            if not bbox:
                logger.warning("Nominatim could not resolve bounding box for %s, %s", city, country)
                return ScanPageResult(
                    businesses=[],
                    next_page_token=None,
                    next_grid_index=4,
                    exhausted=True,
                    adapter_used=self.name,
                )

            quadrants = _split_bbox_quadrants(bbox)
            sub_bbox = quadrants[grid_index]
            query = self._build_overpass_query(sub_bbox, niche, playbook, max_results)
            try:
                resp = await client.post(
                    self.overpass_url,
                    data={"data": query},
                    headers={"User-Agent": self.user_agent},
                )
                if resp.status_code >= 400:
                    raise RuntimeError(f"Overpass API error {resp.status_code}: {resp.text[:200]}")
                data: dict[str, Any] = resp.json()
                if "remark" in data and not data.get("elements") and "timeout" in str(data.get("remark")).lower():
                    raise RuntimeError(f"Overpass timeout remark: {data.get('remark')}")
                if "error" in data:
                    raise RuntimeError(f"Overpass error: {str(data.get('error'))[:200]}")
            except Exception as exc:
                logger.warning("Overpass unavailable (%s); cooling down 5m and using Nominatim POI search.", exc)
                self._overpass_cooldown_until = time.monotonic() + 300.0
                res = await self._scan_via_nominatim_poi(
                    client, bbox, city, country, niche, playbook, 0, max_results
                )
                if not res.exhausted:
                    res.next_page_token = "nominatim"
                return res

        elements = data.get("elements", []) or []
        businesses: list[DiscoveredBusiness] = []
        for el in elements:
            tags = el.get("tags") or {}
            name = (tags.get("name") or "").strip()
            if not name:
                continue
            el_type = el.get("type", "node")
            el_id = el.get("id")
            place_id = f"osm:{el_type}:{el_id}" if el_id else None
            website = tags.get("contact:website") or tags.get("website") or tags.get("url")
            phone = tags.get("contact:phone") or tags.get("phone")
            addr_parts = [
                tags.get("addr:housenumber"),
                tags.get("addr:street"),
                tags.get("addr:suburb") or tags.get("addr:city") or city,
                tags.get("addr:postcode"),
            ]
            address = ", ".join([p for p in addr_parts if p]) or None
            osm_url = f"https://www.openstreetmap.org/{el_type}/{el_id}" if el_id else None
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
                )
            )

        next_grid = grid_index + 1
        return ScanPageResult(
            businesses=businesses,
            next_page_token=None,
            next_grid_index=next_grid,
            exhausted=next_grid >= 4,
            adapter_used=self.name,
        )

from __future__ import annotations

import logging

from app.config import Settings
from app.models import ScanPageResult
from app.playbooks import NichePlaybook
from app.scanners.base import BusinessScanner
from app.scanners.geoapify import GeoapifyScanner, GeoapifyScannerError
from app.scanners.google_places import GooglePlacesScanner, GooglePlacesScannerError
from app.scanners.mock import MockScanner
from app.scanners.overpass import OverpassScanner

logger = logging.getLogger(__name__)


class ScannerRouter:
    """Selects Google Places (New) -> Geoapify -> Overpass/Nominatim fallback."""

    def __init__(
        self,
        settings: Settings,
        mock_scanner: MockScanner | None = None,
    ) -> None:
        self.settings = settings
        self.google_scanner = (
            GooglePlacesScanner(api_key=settings.google_places_api_key)
            if settings.google_places_api_key
            else None
        )
        self.geoapify_scanner = (
            GeoapifyScanner(api_key=settings.geoapify_api_key)
            if settings.geoapify_api_key
            else None
        )
        self.overpass_scanner = OverpassScanner(
            overpass_url=settings.osm_overpass_url,
            nominatim_url=settings.osm_nominatim_url,
            user_agent=settings.osm_user_agent,
        )
        self.mock_scanner = mock_scanner or MockScanner()

    def _choose_primary(self, preferred_adapter: str | None = None) -> BusinessScanner:
        mode = self.settings.scanner_provider
        if mode == "mock":
            return self.mock_scanner
        if mode == "overpass":
            return self.overpass_scanner
        if mode == "geoapify":
            if not self.geoapify_scanner:
                raise GeoapifyScannerError("GEOAPIFY_API_KEY is required when SCANNER_PROVIDER=geoapify")
            return self.geoapify_scanner
        if mode == "google_places":
            if not self.google_scanner:
                raise GooglePlacesScannerError("GOOGLE_PLACES_API_KEY is required when SCANNER_PROVIDER=google_places")
            return self.google_scanner

        # mode == "auto"
        if preferred_adapter == "overpass":
            return self.overpass_scanner
        if preferred_adapter == "nominatim":
            return self.overpass_scanner
        if preferred_adapter == "geoapify" and self.geoapify_scanner:
            return self.geoapify_scanner
        if self.google_scanner:
            return self.google_scanner
        if self.geoapify_scanner:
            return self.geoapify_scanner
        return self.overpass_scanner

    async def scan_page(
        self,
        city: str,
        country: str,
        niche: str,
        playbook: NichePlaybook,
        page_token: str | None = None,
        grid_index: int = 0,
        preferred_adapter: str | None = None,
        max_results: int = 20,
    ) -> ScanPageResult:
        primary = self._choose_primary(preferred_adapter=preferred_adapter)
        try:
            return await primary.scan_page(
                city=city,
                country=country,
                niche=niche,
                playbook=playbook,
                page_token=page_token,
                grid_index=grid_index,
                max_results=max_results,
            )
        except Exception as exc:
            if self.settings.scanner_provider == "auto" and primary is self.google_scanner:
                fallback = self.geoapify_scanner or self.overpass_scanner
                logger.warning(
                    "Google Places failed (%s); falling back to %s for %s / %s",
                    exc,
                    fallback.name,
                    city,
                    niche,
                )
                return await fallback.scan_page(
                    city=city,
                    country=country,
                    niche=niche,
                    playbook=playbook,
                    page_token=None,
                    grid_index=0,
                    max_results=max_results,
                )
            if self.settings.scanner_provider == "auto" and primary is self.geoapify_scanner:
                logger.warning(
                    "Geoapify failed (%s); falling back to OpenStreetMap Overpass/Nominatim for %s / %s",
                    exc,
                    city,
                    niche,
                )
                return await self.overpass_scanner.scan_page(
                    city=city,
                    country=country,
                    niche=niche,
                    playbook=playbook,
                    page_token=None,
                    grid_index=0,
                    max_results=max_results,
                )
            raise

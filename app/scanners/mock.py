from __future__ import annotations

from app.models import DiscoveredBusiness, ScanPageResult
from app.playbooks import NichePlaybook
from app.scanners.base import BusinessScanner


class MockScanner(BusinessScanner):
    """Deterministic multi-page mock scanner for offline dry-run verification & tests."""

    name = "mock"

    def __init__(self, custom_records: list[DiscoveredBusiness] | None = None) -> None:
        self.custom_records = custom_records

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
        if self.custom_records is not None:
            matching = [
                r
                for r in self.custom_records
                if r.city.lower() == city.lower() and r.niche.lower() == niche.lower()
            ]
            page_size = max(1, min(max_results, 2))
            offset = int(page_token) if page_token else 0
            chunk = matching[offset : offset + page_size]
            next_offset = offset + len(chunk)
            exhausted = next_offset >= len(matching)
            return ScanPageResult(
                businesses=chunk,
                next_page_token=None if exhausted else str(next_offset),
                next_grid_index=1 if exhausted else 0,
                exhausted=exhausted,
                adapter_used=self.name,
            )

        # Built-in 2-page deterministic fixtures per (city, niche) for safe dry-run demo
        city_slug = city.lower().replace(" ", "")
        niche_slug = niche.lower().replace(" ", "")
        page_idx = int(page_token) if page_token else 0

        pages: list[list[DiscoveredBusiness]] = [
            [
                DiscoveredBusiness(
                    place_id=f"mock-{city_slug}-{niche_slug}-1",
                    name=f"{city.title()} Prime {playbook.display_name.split('&')[0].strip()} Care",
                    niche=niche,
                    city=city,
                    country=country,
                    address=f"101 Main St, {city}",
                    phone="+1-555-0101",
                    website=None,  # triggers no_website
                    source=self.name,
                ),
                DiscoveredBusiness(
                    place_id=f"mock-{city_slug}-{niche_slug}-2",
                    name=f"Urban {niche.title()} Studio {city.title()}",
                    niche=niche,
                    city=city,
                    country=country,
                    address=f"220 Market Ave, {city}",
                    phone="+1-555-0102",
                    website=f"https://instagram.com/urban{niche_slug}{city_slug}",  # triggers social_only
                    source=self.name,
                ),
            ],
            [
                DiscoveredBusiness(
                    place_id=f"mock-{city_slug}-{niche_slug}-3",
                    name=f"Heritage {niche.title()} Group",
                    niche=niche,
                    city=city,
                    country=country,
                    address=f"450 Oak Blvd, {city}",
                    phone="+1-555-0103",
                    website=f"https://heritage-{niche_slug}-{city_slug}.example.org",
                    source=self.name,
                ),
            ],
        ]

        if page_idx >= len(pages):
            return ScanPageResult(
                businesses=[],
                next_page_token=None,
                next_grid_index=1,
                exhausted=True,
                adapter_used=self.name,
            )

        exhausted = (page_idx + 1) >= len(pages)
        return ScanPageResult(
            businesses=pages[page_idx],
            next_page_token=None if exhausted else str(page_idx + 1),
            next_grid_index=1 if exhausted else 0,
            exhausted=exhausted,
            adapter_used=self.name,
        )

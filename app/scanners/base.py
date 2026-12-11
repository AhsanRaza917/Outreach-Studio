from __future__ import annotations

from abc import ABC, abstractmethod

from app.models import ScanPageResult
from app.playbooks import NichePlaybook

NATIONWIDE_CITY_GRIDS: dict[str, list[str]] = {
    "india": [
        "Mumbai",
        "Delhi",
        "Bengaluru",
        "Hyderabad",
        "Ahmedabad",
        "Chennai",
        "Kolkata",
        "Pune",
        "Jaipur",
        "Surat",
    ],
    "united states": [
        "New York",
        "Los Angeles",
        "Chicago",
        "Houston",
        "Phoenix",
        "Philadelphia",
        "San Antonio",
        "San Diego",
        "Dallas",
        "Austin",
    ],
    "usa": [
        "New York",
        "Los Angeles",
        "Chicago",
        "Houston",
        "Phoenix",
        "Philadelphia",
        "San Antonio",
        "San Diego",
        "Dallas",
        "Austin",
    ],
    "united kingdom": [
        "London",
        "Birmingham",
        "Manchester",
        "Glasgow",
        "Leeds",
        "Liverpool",
        "Bristol",
        "Sheffield",
    ],
    "uk": [
        "London",
        "Birmingham",
        "Manchester",
        "Glasgow",
        "Leeds",
        "Liverpool",
        "Bristol",
        "Sheffield",
    ],
    "canada": [
        "Toronto",
        "Montreal",
        "Vancouver",
        "Calgary",
        "Edmonton",
        "Ottawa",
    ],
    "australia": [
        "Sydney",
        "Melbourne",
        "Brisbane",
        "Perth",
        "Adelaide",
    ],
    "uae": ["Dubai", "Abu Dhabi", "Sharjah"],
    "united arab emirates": ["Dubai", "Abu Dhabi", "Sharjah"],
}


def expand_cities(country: str, cities: list[str], nationwide_grid: bool = False) -> list[str]:
    cleaned = [c.strip() for c in cities if c and c.strip()]
    if cleaned and not nationwide_grid:
        return cleaned
    key = country.strip().lower()
    grid = NATIONWIDE_CITY_GRIDS.get(key)
    if grid:
        if cleaned:
            seen = {c.lower() for c in cleaned}
            return cleaned + [g for g in grid if g.lower() not in seen]
        return list(grid)
    if cleaned:
        return cleaned
    return [country.strip()]


class BusinessScanner(ABC):
    name: str = "base"

    @abstractmethod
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
        """Fetch one resumable page of businesses for (city, country, niche)."""

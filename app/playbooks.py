from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml


@dataclass(frozen=True)
class NichePlaybook:
    key: str
    display_name: str
    search_queries: list[str] = field(default_factory=list)
    osm_tags: list[dict[str, str]] = field(default_factory=list)
    geoapify_categories: list[str] = field(default_factory=list)
    pain_points: list[str] = field(default_factory=list)
    website_features: list[str] = field(default_factory=list)
    seo_ai_angles: list[str] = field(default_factory=list)
    traffic_goals: list[str] = field(default_factory=list)
    subject_angles: list[str] = field(default_factory=list)


_SYNONYMS: dict[str, str] = {
    "dentist": "dentists",
    "dental": "dentists",
    "dental clinic": "dentists",
    "restaurant": "restaurants",
    "cafe": "restaurants",
    "cafes": "restaurants",
    "contractor": "contractors",
    "home services": "contractors",
    "plumber": "contractors",
    "plumbers": "contractors",
    "electrician": "contractors",
    "hvac": "contractors",
    "salon": "salons",
    "spa": "salons",
    "barbershop": "salons",
    "clinic": "clinics",
    "healthcare": "clinics",
    "doctor": "clinics",
    "medical": "clinics",
    "law firm": "law_firms",
    "law": "law_firms",
    "lawyer": "law_firms",
    "attorney": "law_firms",
    "real estate": "real_estate",
    "realtor": "real_estate",
    "auto repair": "auto_repair",
    "mechanic": "auto_repair",
}


class PlaybookRegistry:
    def __init__(self, yaml_path: Path | None = None) -> None:
        self.yaml_path = yaml_path or Path(__file__).resolve().parent.parent / "niches.yaml"
        self._playbooks: dict[str, NichePlaybook] = {}
        self.reload()

    def reload(self) -> None:
        if not self.yaml_path.exists():
            self._playbooks = {
                "default": NichePlaybook(
                    key="default",
                    display_name="Local Businesses",
                    search_queries=["{niche}"],
                    pain_points=["Customers searching online expect a fast, clear mobile website."],
                    website_features=["Mobile-friendly site, Google Business Profile, contact flow"],
                    seo_ai_angles=["Local SEO and Schema.org JSON-LD for Google & AI assistants"],
                    traffic_goals=["More qualified local organic traffic"],
                    subject_angles=["Quick idea for {business_name}'s online visibility"],
                )
            }
            return

        data: dict[str, Any] = yaml.safe_load(self.yaml_path.read_text(encoding="utf-8")) or {}
        raw_niches = data.get("niches", {})
        parsed: dict[str, NichePlaybook] = {}
        for key, item in raw_niches.items():
            norm_key = str(key).strip().lower()
            parsed[norm_key] = NichePlaybook(
                key=norm_key,
                display_name=item.get("display_name", norm_key.replace("_", " ").title()),
                search_queries=list(item.get("search_queries", [])),
                osm_tags=list(item.get("osm_tags", [])),
                geoapify_categories=list(item.get("geoapify_categories", [])),
                pain_points=list(item.get("pain_points", [])),
                website_features=list(item.get("website_features", [])),
                seo_ai_angles=list(item.get("seo_ai_angles", [])),
                traffic_goals=list(item.get("traffic_goals", [])),
                subject_angles=list(item.get("subject_angles", [])),
            )
        self._playbooks = parsed

    def list_keys(self) -> list[str]:
        return [k for k in self._playbooks.keys() if k != "default"]

    def resolve(self, niche: str) -> NichePlaybook:
        norm = niche.strip().lower().replace("-", "_").replace(" ", "_")
        if norm in self._playbooks:
            return self._playbooks[norm]
        spaced = niche.strip().lower()
        if spaced in _SYNONYMS and _SYNONYMS[spaced] in self._playbooks:
            return self._playbooks[_SYNONYMS[spaced]]
        default_pb = self._playbooks.get("default")
        if default_pb is None:
            return NichePlaybook(
                key=norm,
                display_name=niche.strip().title(),
                search_queries=[niche.strip()],
            )
        queries = [q.replace("{niche}", niche.strip()) for q in default_pb.search_queries] or [niche.strip()]
        return NichePlaybook(
            key=norm,
            display_name=niche.strip().title(),
            search_queries=queries,
            osm_tags=default_pb.osm_tags,
            pain_points=default_pb.pain_points,
            website_features=default_pb.website_features,
            seo_ai_angles=default_pb.seo_ai_angles,
            traffic_goals=default_pb.traffic_goals,
            subject_angles=default_pb.subject_angles,
        )

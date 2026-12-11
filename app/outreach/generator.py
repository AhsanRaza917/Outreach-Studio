from __future__ import annotations

import json
import logging
import re
from typing import Any

import httpx

from app.config import Settings
from app.models import AuditCategory, AuditResult, DiscoveredBusiness, GeneratedEmail
from app.playbooks import NichePlaybook

logger = logging.getLogger(__name__)


def _count_words(text: str) -> int:
    return len(re.findall(r"\b\w+\b", text))


def _format_signature(settings: Settings) -> str:
    lines = [
        f"Warm regards,",
        f"{settings.sender_name}",
        f"Phone: {settings.sender_phone} | Email: {settings.sender_email}",
    ]
    if settings.my_profile_url:
        lines.append(f"Portfolio: {settings.my_profile_url}")
    if settings.my_resume_url:
        lines.append(f"Credentials / Resume: {settings.my_resume_url}")
    if settings.my_booking_url:
        lines.append(f"Book a quick chat: {settings.my_booking_url}")
    return "\n".join(lines)


def _format_cta(settings: Settings) -> str:
    if settings.my_booking_url:
        return (
            f"If you're open to it, feel free to reply to this email, call me at {settings.sender_phone}, "
            f"or pick a time here: {settings.my_booking_url}."
        )
    return (
        f"If you're open to a quick 10-minute chat, just reply here or call me at {settings.sender_phone}."
    )


def _extract_json_block(text: str) -> dict[str, Any] | None:
    raw = text.strip()
    if raw.startswith("```"):
        raw = re.sub(r"^```(?:json)?\s*", "", raw)
        raw = re.sub(r"\s*```$", "", raw)
    try:
        data = json.loads(raw)
        if isinstance(data, dict):
            return data
    except Exception:
        pass
    match = re.search(r"\{.*\}", raw, re.DOTALL)
    if match:
        try:
            data = json.loads(match.group(0))
            if isinstance(data, dict):
                return data
        except Exception:
            return None
    return None


class EmailGenerator:
    """Generates warm, <150-word, niche-tailored emails in Ahsan Raza's voice."""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings

    async def generate(
        self,
        business: DiscoveredBusiness | dict[str, Any],
        audit: AuditResult,
        playbook: NichePlaybook,
    ) -> GeneratedEmail:
        biz_name = business["name"] if isinstance(business, dict) else business.name
        city = business["city"] if isinstance(business, dict) else business.city
        niche = business["niche"] if isinstance(business, dict) else business.niche

        provider = self.settings.llm_provider
        if provider == "gemini" and self.settings.gemini_api_key:
            try:
                return await self._generate_gemini(biz_name, city, niche, audit, playbook)
            except Exception as exc:
                logger.warning("Gemini generation failed (%s); falling back to template.", exc)
        elif provider == "openai" and self.settings.openai_api_key:
            try:
                return await self._generate_openai(biz_name, city, niche, audit, playbook)
            except Exception as exc:
                logger.warning("OpenAI-compatible generation failed (%s); falling back to template.", exc)

        return self._generate_template(biz_name, city, niche, audit, playbook)

    def _build_prompt(
        self,
        biz_name: str,
        city: str,
        niche: str,
        audit: AuditResult,
        playbook: NichePlaybook,
    ) -> tuple[str, str]:
        optional_links: list[str] = []
        if self.settings.my_profile_url:
            optional_links.append(f"- Portfolio / Profile URL: {self.settings.my_profile_url}")
        if self.settings.my_resume_url:
            optional_links.append(f"- Resume / Credentials URL: {self.settings.my_resume_url}")
        if self.settings.my_booking_url:
            optional_links.append(f"- Booking Link: {self.settings.my_booking_url}")

        links_block = "\n".join(optional_links) if optional_links else "- None provided (do NOT invent any portfolio/resume/booking URL; default CTA is replying to email or calling 6290344071)."

        system_instruction = (
            f"You are {self.settings.sender_name}, a software developer writing a first-person cold outreach email as yourself.\n"
            f"Contact: Phone {self.settings.sender_phone}, Email/Reply-To {self.settings.sender_email}.\n"
            "Tone: Warm, friendly, conversational, respectful, helpful, and concise. Never pushy, never robotic, "
            "and NEVER make unrealistic guarantees (no '#1 ranking guaranteed', no '10x overnight').\n"
            "STRICT RULES:\n"
            "1. Keep the initial email body (including greeting and sign-off) strictly UNDER 150 words.\n"
            "2. Explicitly introduce yourself as a software developer who can help their business grow.\n"
            "3. Reference ONLY the verified audit observations provided below—never invent or assume unverified website flaws.\n"
            "4. Briefly list their key niche needs (from the Niche Playbook Context) and clearly list how you can help them: "
            "(a) custom mobile-friendly website & Google Business Profile setup/upgrade, "
            "(b) SEO & AI Search Optimization (Google Search, Maps, and AI assistants like ChatGPT, Gemini, Perplexity), and "
            "(c) targeted organic & local traffic tailored to their niche.\n"
            "5. Only include Portfolio/Resume/Booking URLs if explicitly listed in Optional Links below.\n"
            "6. Also produce a polite, brief 1-step follow-up email (under 90 words) for a few days later.\n"
            "Return ONLY valid JSON with keys: subject, body, followup_subject, followup_body."
        )

        notes_text = "\n".join(f"- {n}" for n in audit.notes) or "- Checked public presence."
        prompt = (
            f"Target Business:\n"
            f"- Name: {biz_name}\n"
            f"- City: {city}\n"
            f"- Niche: {playbook.display_name} ({niche})\n"
            f"- Audit Classification: {audit.category.value}\n"
            f"- Verified Observations:\n{notes_text}\n\n"
            f"Niche Playbook Context:\n"
            f"- Pain points: {'; '.join(playbook.pain_points[:2])}\n"
            f"- Website features: {'; '.join(playbook.website_features[:2])}\n"
            f"- SEO & AI angle: {'; '.join(playbook.seo_ai_angles[:1])}\n"
            f"- Traffic goal: {'; '.join(playbook.traffic_goals[:1])}\n\n"
            f"Optional Links:\n{links_block}\n"
        )
        return system_instruction, prompt

    async def _generate_gemini(
        self,
        biz_name: str,
        city: str,
        niche: str,
        audit: AuditResult,
        playbook: NichePlaybook,
    ) -> GeneratedEmail:
        import asyncio
        from google import genai

        system_instruction, prompt = self._build_prompt(biz_name, city, niche, audit, playbook)

        def _call() -> str:
            client = genai.Client(api_key=self.settings.gemini_api_key)
            interaction = client.interactions.create(
                model=self.settings.gemini_model,
                input=prompt,
                system_instruction=system_instruction,
                store=False,
            )
            return interaction.output_text or ""

        raw = await asyncio.to_thread(_call)
        parsed = _extract_json_block(raw)
        if not parsed or not parsed.get("subject") or not parsed.get("body"):
            raise ValueError("Gemini output did not contain valid JSON email fields")
        return self._finalize_email(parsed, biz_name, city, audit, playbook, generator_used=f"gemini:{self.settings.gemini_model}")

    async def _generate_openai(
        self,
        biz_name: str,
        city: str,
        niche: str,
        audit: AuditResult,
        playbook: NichePlaybook,
    ) -> GeneratedEmail:
        system_instruction, prompt = self._build_prompt(biz_name, city, niche, audit, playbook)
        url = f"{self.settings.openai_base_url.rstrip('/')}/chat/completions"
        headers = {
            "Authorization": f"Bearer {self.settings.openai_api_key}",
            "Content-Type": "application/json",
        }
        payload = {
            "model": self.settings.openai_model,
            "response_format": {"type": "json_object"},
            "temperature": 0.6,
            "messages": [
                {"role": "system", "content": system_instruction},
                {"role": "user", "content": prompt},
            ],
        }
        async with httpx.AsyncClient(timeout=25.0) as client:
            resp = await client.post(url, json=payload, headers=headers)
            resp.raise_for_status()
            data = resp.json()
        content = data["choices"][0]["message"]["content"]
        parsed = _extract_json_block(content)
        if not parsed or not parsed.get("subject") or not parsed.get("body"):
            raise ValueError("OpenAI output did not contain valid JSON email fields")
        return self._finalize_email(parsed, biz_name, city, audit, playbook, generator_used=f"openai:{self.settings.openai_model}")

    def _finalize_email(
        self,
        parsed: dict[str, Any],
        biz_name: str,
        city: str,
        audit: AuditResult,
        playbook: NichePlaybook,
        generator_used: str,
    ) -> GeneratedEmail:
        subject = str(parsed["subject"]).strip()
        body = str(parsed["body"]).strip()
        followup_subject = str(parsed.get("followup_subject") or f"Re: {subject}").strip()
        followup_body = str(
            parsed.get("followup_body")
            or self._default_followup_body(biz_name, city)
        ).strip()

        # Ensure configured optional links & persona phone are present and word count < 150
        if self.settings.sender_name not in body:
            body = f"{body}\n\n{_format_signature(self.settings)}"
        if _count_words(body) >= 150 or len(body.split()) >= 150:
            # Trim cleanly by falling back to structured concise template if LLM ran too verbose
            return self._generate_template(biz_name, city, playbook.key, audit, playbook)

        return GeneratedEmail(
            subject=subject,
            body=body,
            followup_subject=followup_subject,
            followup_body=followup_body,
            generator_used=generator_used,
            word_count=_count_words(body),
        )

    def _default_followup_body(self, biz_name: str, city: str) -> str:
        cta = _format_cta(self.settings)
        return (
            f"Hi {biz_name} team,\n\n"
            f"Just floating this back up in case my earlier note got buried. "
            f"As a software developer, I'd love to share a couple of practical ideas to help {biz_name} grow with a better website, Google Maps/SEO, and AI search visibility in {city}.\n\n"
            f"{cta}\n\n"
            f"{_format_signature(self.settings)}"
        )

    def _generate_template(
        self,
        biz_name: str,
        city: str,
        niche: str,
        audit: AuditResult,
        playbook: NichePlaybook,
    ) -> GeneratedEmail:
        subj_tpl = (playbook.subject_angles[0] if playbook.subject_angles else "Quick website & local visibility idea for {business_name}")
        subject = subj_tpl.format(business_name=biz_name, city=city, niche=niche)

        if audit.category == AuditCategory.NO_WEBSITE:
            finding_line = f"I noticed {biz_name} doesn't have a dedicated website listed on your profile yet."
        elif audit.category == AuditCategory.SOCIAL_ONLY:
            finding_line = f"I saw {biz_name} currently links to a social profile rather than your own website."
        elif audit.category == AuditCategory.NEEDS_WEBSITE_UPGRADE:
            top_note = audit.notes[0].rstrip(".") if audit.notes else "there are a few mobile and technical gaps on your site"
            finding_line = f"While checking {biz_name}'s site, I noticed {top_note[0].lower() + top_note[1:]}."
        else:
            top_note = audit.notes[0].rstrip(".") if audit.notes else "your site is missing key Schema.org structured data and metadata"
            finding_line = f"While reviewing {biz_name}'s website, I noticed {top_note[0].lower() + top_note[1:]}."

        niche_label = playbook.display_name.lower()
        need_1 = (
            playbook.website_features[0].strip().rstrip(".")
            if playbook.website_features
            else "A fast, mobile-friendly website with a clear booking or contact flow"
        )
        need_2 = (
            playbook.traffic_goals[0].strip().rstrip(".")
            if playbook.traffic_goals
            else f"Stronger local visibility in {city} across Google Search, Maps, and AI assistants"
        )

        body = (
            f"Hi {biz_name} team,\n\n"
            f"I'm {self.settings.sender_name}, a software developer who helps {niche_label} in {city} grow online. {finding_line}\n\n"
            f"What {niche_label} need to grow:\n"
            f"- {need_1[0].upper() + need_1[1:]}\n"
            f"- {need_2[0].upper() + need_2[1:]}\n\n"
            f"How I can help:\n"
            f"- Build or upgrade a mobile-friendly website & Google Business Profile\n"
            f"- Set up SEO and AI search optimization (Google, Maps, ChatGPT, Gemini, Perplexity) for steady local leads\n\n"
            f"{_format_cta(self.settings)}\n\n"
            f"{_format_signature(self.settings)}"
        )

        # Guarantee strictly < 150 words even if business/niche strings or signature links are long
        if _count_words(body) >= 150 or len(body.split()) >= 150:
            short_need_1 = " ".join(need_1.split()[:10]).rstrip(",;:")
            short_need_2 = " ".join(need_2.split()[:10]).rstrip(",;:")
            body = (
                f"Hi {biz_name} team,\n\n"
                f"I'm {self.settings.sender_name}, a software developer who helps {niche_label} in {city} grow. {finding_line}\n\n"
                f"Your niche needs:\n"
                f"- {short_need_1[0].upper() + short_need_1[1:]}\n"
                f"- {short_need_2[0].upper() + short_need_2[1:]}\n\n"
                f"How I can help:\n"
                f"- Mobile-friendly website & Google Business Profile\n"
                f"- SEO & AI search optimization (Google, Maps, ChatGPT, Gemini, Perplexity)\n\n"
                f"{_format_cta(self.settings)}\n\n"
                f"{_format_signature(self.settings)}"
            )

        return GeneratedEmail(
            subject=subject,
            body=body,
            followup_subject=f"Re: {subject}",
            followup_body=self._default_followup_body(biz_name, city),
            generator_used="template",
            word_count=_count_words(body),
        )

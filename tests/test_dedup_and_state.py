from __future__ import annotations

from app.db import Database
from app.models import (
    AuditCategory,
    AuditResult,
    DiscoveredBusiness,
    EmailExtractionResult,
    EmailStatus,
    GeneratedEmail,
    OutreachStatus,
)


def _sample_draft(name: str = "Smile Care") -> GeneratedEmail:
    return GeneratedEmail(
        subject=f"Quick idea for {name}",
        body=f"Hi {name} team, I'm Ahsan Raza (6290344071).",
        followup_subject=f"Re: Quick idea for {name}",
        followup_body="Just following up.",
        generator_used="template",
        word_count=9,
    )


def test_deduplication_across_rescans_and_campaigns(tmp_path) -> None:
    db = Database(tmp_path / "test.db")
    c1 = db.create_campaign("Camp 1", "India", ["Mumbai"], ["dentists"], auto_send=True, dry_run=True)
    c2 = db.create_campaign("Camp 2", "India", ["Mumbai"], ["dentists"], auto_send=True, dry_run=True)

    b1 = DiscoveredBusiness(
        place_id="place-abc",
        name="Bright Smile Dental",
        niche="dentists",
        city="Mumbai",
        country="India",
        website="https://www.brightsmile.in/home",
        source="google_places",
    )
    id1, ins1 = db.upsert_discovered_business(c1["id"], b1)
    assert ins1 is True

    # Exact rescan by place_id
    id2, ins2 = db.upsert_discovered_business(c1["id"], b1)
    assert ins2 is False
    assert id2 == id1

    # Different place_id, same normalized domain in another campaign
    b1_variant = DiscoveredBusiness(
        place_id="place-xyz",
        name="Bright Smile Clinic",
        niche="dentists",
        city="Mumbai",
        country="India",
        website="http://brightsmile.in",
        source="overpass",
    )
    id3, ins3 = db.upsert_discovered_business(c2["id"], b1_variant)
    assert ins3 is False
    assert id3 == id1

    # Same name + city without website deduplicates
    b2 = DiscoveredBusiness(
        place_id=None,
        name="Corner Bakery!",
        niche="restaurants",
        city="Mumbai",
        country="India",
        website=None,
        source="overpass",
    )
    b2_dup = DiscoveredBusiness(
        place_id=None,
        name="Corner   Bakery",
        niche="restaurants",
        city="mumbai",
        country="India",
        website="https://instagram.com/cornerbakery",
        source="overpass",
    )
    bid1, bins1 = db.upsert_discovered_business(c1["id"], b2)
    bid2, bins2 = db.upsert_discovered_business(c2["id"], b2_dup)
    assert bins1 is True
    assert bins2 is False
    assert bid2 == bid1


def test_transactional_send_prevents_double_email_and_crash_recovery(tmp_path) -> None:
    db = Database(tmp_path / "test.db")
    camp = db.create_campaign("Tx Test", "India", ["Kolkata"], ["clinics"], auto_send=True, dry_run=True)

    b1_id, _ = db.upsert_discovered_business(
        camp["id"],
        DiscoveredBusiness(place_id="p1", name="Clinic One", niche="clinics", city="Kolkata", country="India", website="https://one.example"),
    )
    b2_id, _ = db.upsert_discovered_business(
        camp["id"],
        DiscoveredBusiness(place_id="p2", name="Clinic Two", niche="clinics", city="Kolkata", country="India", website="https://two.example"),
    )

    audit = AuditResult(category=AuditCategory.NEEDS_SEO_AI_UPGRADE, notes=["Missing JSON-LD"], summary="Missing JSON-LD")
    # Both branches publish the exact same contact email
    email_res = EmailExtractionResult(email="hello@sharedclinic.example", email_status=EmailStatus.FOUND)

    db.save_audit_and_email(b1_id, audit, email_res, _sample_draft("Clinic One"), auto_approve=True)
    db.save_audit_and_email(b2_id, audit, email_res, _sample_draft("Clinic Two"), auto_approve=True)

    claimed = db.claim_next_business_for_send(camp["id"], require_approval=False)
    assert claimed is not None
    assert claimed["id"] == b1_id
    assert claimed["outreach_status"] == OutreachStatus.SENDING.value

    # Complete send for b1
    done = db.complete_initial_send_success(b1_id, "dry_run", "<msg-1>", "<thread-1>", True)
    assert done["outreach_status"] == OutreachStatus.CONTACTED.value

    # Attempting to claim b2 (which shares hello@sharedclinic.example) must skip it, never double-email!
    claimed2 = db.claim_next_business_for_send(camp["id"], require_approval=False)
    assert claimed2 is None
    b2_row = db.get_business(b2_id)
    assert b2_row is not None
    assert b2_row["outreach_status"] == OutreachStatus.SKIPPED.value
    assert b2_row["skip_reason"] == "duplicate_email_already_contacted"

    # Simulate crash while a row is stuck in 'sending'
    b3_id, _ = db.upsert_discovered_business(
        camp["id"],
        DiscoveredBusiness(place_id="p3", name="Clinic Three", niche="clinics", city="Kolkata", country="India", website="https://three.example"),
    )
    db.save_audit_and_email(
        b3_id,
        audit,
        EmailExtractionResult(email="contact@three.example", email_status=EmailStatus.FOUND),
        _sample_draft("Clinic Three"),
        auto_approve=True,
    )
    claimed3 = db.claim_next_business_for_send(camp["id"], require_approval=False)
    assert claimed3 is not None and claimed3["outreach_status"] == "sending"

    recovered = db.recover_stale_sending()
    assert recovered == 1
    b3_row = db.get_business(b3_id)
    assert b3_row is not None
    assert b3_row["outreach_status"] == OutreachStatus.SKIPPED.value
    assert b3_row["skip_reason"] == "interrupted_during_send"

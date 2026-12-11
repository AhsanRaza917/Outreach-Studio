# Outreach Studio — Automated Business Discovery & Niche Email Outreach

Production-ready FastAPI + SQLite (WAL) + Background Worker + Web Dashboard + CLI application built for **Ahsan Raza** (`raza.ahsan91748@gmail.com`, `6290344071`) to discover local businesses, audit their website/SEO/AI-search readiness, detect public contact emails, and send warm, niche-tailored outreach emails with zero duplicate contacts and full pause/resume persistence.

---

## 1. Quick Setup

### Install dependencies
```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
```

### Configure `.env`
Copy `.env.example` to `.env`:
```powershell
Copy-Item .env.example .env
```

Edit `.env` with your credentials:
- **Portfolio / Resume / Booking URLs** (leave empty until ready—only included in emails when non-empty):
  ```env
  MY_PROFILE_URL="https://your-portfolio.example.com"
  MY_RESUME_URL="https://your-resume-link.example.com"
  MY_BOOKING_URL="https://cal.com/ahsan-raza"
  MY_MAILING_ADDRESS="Your Street / City, West Bengal, India"
  ```
- **Scanner API** (Google Places New API primary, OpenStreetMap Overpass automatic free fallback):
  ```env
  SCANNER_PROVIDER="auto"
  GOOGLE_PLACES_API_KEY="your-google-places-api-key"
  ```
- **LLM Personalization** (`gemini` using `google-genai` or `openai`-compatible, with built-in deterministic fallback if unset):
  ```env
  LLM_PROVIDER="gemini"
  GEMINI_API_KEY="your-gemini-api-key"
  GEMINI_MODEL="gemini-4-hydrogen"
  ```
- **Email Delivery** (Gmail App Password SMTP or Resend API):
  - For Gmail (`raza.ahsan91748@gmail.com`), create a Google Account App Password and set:
    ```env
    MAIL_PROVIDER="smtp"
    SMTP_HOST="smtp.gmail.com"
    SMTP_PORT=587
    SMTP_USERNAME="raza.ahsan91748@gmail.com"
    SMTP_PASSWORD="your-16-char-app-password"
    SMTP_USE_TLS=true
    ```
  - Or use Resend:
    ```env
    MAIL_PROVIDER="resend"
    RESEND_API_KEY="re_..."
    ```
- **Safety Modes**:
  - `DRY_RUN=true`: Never sends real external emails; writes rendered messages to `./data/mock_outbox` (or uses local `mock_smtp`).
  - `AUTO_SEND=false`: Holds personalized drafts in the **Approval Queue** for review before sending. Set `AUTO_SEND=true` for continuous autonomous sending.

---

## 2. Running the Web Dashboard

Start the FastAPI dashboard and background worker:
```powershell
.\.venv\Scripts\python.exe -m app.cli serve
```
Open `http://127.0.0.1:8000` in your browser to:
- Launch campaigns by country, cities (or Nationwide City Grid), and niches (`niches.yaml`)
- Monitor live progress (`Scanned`, `Eligible`, `Contacted`, `Remaining`, `Failed`, `Cursors Done`)
- **Pause** and **Resume** campaigns cleanly at any time without losing scan cursors or double-emailing
- Review, edit, and approve drafts in the **Approval Queue** (when `AUTO_SEND=false`)
- Manage the `do_not_contact` suppression list and export CSVs

---

## 3. CLI Commands

```powershell
# Start a safe dry-run campaign using the mock scanner
.\.venv\Scripts\python.exe -m app.cli start --name "Mumbai Dentists Test" --country "India" --cities "Mumbai,Pune" --niches "dentists,clinics" --scanner mock --auto-send --dry-run --no-delays

# Check status across all campaigns or a single campaign
.\.venv\Scripts\python.exe -m app.cli status
.\.venv\Scripts\python.exe -m app.cli status <CAMPAIGN_ID>

# Pause a running campaign (preserves exact scan cursors & uncontacted queue)
.\.venv\Scripts\python.exe -m app.cli pause <CAMPAIGN_ID>

# Resume a paused campaign
.\.venv\Scripts\python.exe -m app.cli resume <CAMPAIGN_ID> --run-now

# Approve drafts when AUTO_SEND=false
.\.venv\Scripts\python.exe -m app.cli approve <CAMPAIGN_ID> --all

# Manage Do-Not-Contact suppression list
.\.venv\Scripts\python.exe -m app.cli suppress add --email "owner@example.com" --reason "opted_out"
.\.venv\Scripts\python.exe -m app.cli suppress list

# Export campaign results
.\.venv\Scripts\python.exe -m app.cli export <CAMPAIGN_ID> --out ./data/export.csv
```

---

## 4. Architecture & Zero-Duplicate Guarantees

- **SQLite WAL Mode** (`app/db.py`): Unique constraints on `place_id` and normalized `dedup_key` (`domain` or `name|city`) prevent duplicate business ingestion across rescans or overlapping campaigns.
- **Transactional Send Locking**: Before every send, a `BEGIN IMMEDIATE` transaction checks `do_not_contact` and `send_log`, then commits `ready -> sending`. After delivery, it commits `sending -> contacted` and writes `send_log`. Crash recovery never blindly re-sends `sending` rows.
- **Verified-Only Auditing** (`app/audit/website_auditor.py`): Classifies into `no_website`, `social_only`, `needs_website_upgrade`, `needs_seo_ai_upgrade`, or `well_optimized` based strictly on observed HTTP, TLS, viewport, load speed, conversion CTA, `<title>`, `<meta description>`, `<h1>`, OpenGraph, `Schema.org` JSON-LD, `/robots.txt`, and `/sitemap.xml` checks.
- **Respectful Email Detection** (`app/audit/email_extractor.py`): Honors `robots.txt` and per-domain crawl delays, extracts `mailto:`, JSON-LD, and visible emails across homepage/contact/about pages, validates syntax and DNS MX records, and marks missing addresses as `no_email_found`.

---

## 5. Running Tests

```powershell
.\.venv\Scripts\python.exe -m pytest -v
```

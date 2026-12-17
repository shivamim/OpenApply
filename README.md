# OpenApply

A private, self-hosted career workspace that discovers jobs, ranks opportunities, builds application drafts and manages a review or authorized submission queue. OpenApply uses Groq-hosted open-weight models for optional AI assistance; it is not a universal job-board bot.

## Quick start

**Requirements:** Python 3.12+, internet access to your configured job sources, optional Groq account. No Node build, Clerk setup or external database is required for this release.

```bash
git clone https://github.com/shivamim/OpenApply.git
cd OpenApply
python -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
python -m uvicorn app.main:app --app-dir apps/api --env-file .env --host 127.0.0.1 --port 8000
```

On Windows use `.venv\Scripts\activate` and `copy .env.example .env`.

Open **http://localhost:8000** and create an account. Configure the job sources you have permission to use in `.env`, set a Groq key if desired, then restart after changing environment variables.

Alternatively, copy the sample env and run `docker compose up --build`. The Docker volume stores the SQLite database. The default Compose port binds to localhost.

## Workflow

1. Sign up and sign in. Accounts have separate resumes, preferences, applications and activity.
2. Upload a text-based PDF, DOCX or TXT resume (up to 5 MB). The parser extracts recognized skills; with Groq consent and a configured key, additional explicitly stated skills can be extracted.
3. Review name, phone, skills and optional screening answers. Confirm that the contact details, email and resume are yours.
4. Set roles, locations, experience level, minimum score and optional scheduled discovery. Choose a mode.
5. Run discovery or let the background worker search. See ranked matches, descriptions and source links. Location restrictions and seniority are part of the heuristic.
6. Save roles or let Review Queue prepare strong matches. Generate a personalized draft, review the cover letter and gaps, and copy the text.
7. For a supported employer with explicit authorization, confirm submission or opt into automatic submission for that board. For every other employer, open its hosted application page and update your tracker manually.
8. View the activity log. Remove your stored resume and drafts or delete your account in Career Profile.

## Integrations

| Source | Discovery | Submission |
| --- | --- | --- |
| Greenhouse | Configured public company-board API | Hosted form only |
| Lever | Configured public Postings API | Authorized employer-side Postings API, or hosted form |
| Ashby | Configured public job-board API | Hosted form only |
| Remotive | Optional public feed (enable after reviewing terms) | Hosted link |
| Adzuna | Optional official country search API credentials | Hosted link |

Company board adapters need board slugs; they do not automatically enumerate every employer. Example board names in the env file are starting points and may become unavailable. For India, optional Adzuna credentials and country `in` provide broader coverage. LinkedIn, Indeed, Naukri, and Workday scraping or unattended submission are **not implemented**. Job feed availability, provider terms and posting freshness can change. Source errors are surfaced in activity; no dummy jobs are returned.

### Authorized application integration

Only an employer administrator with permission to use Lever's Postings API can provide an application API key. In `AUTHORIZED_LEVER_BOARDS` set a JSON object mapping each **authorized** Lever board to its key. Add that board to `LEVER_BOARDS` for discovery. The employer must confirm that basic name/email/phone/resume fields are sufficient and the applicant flow does not require additional custom questions, legal consent, or compliance-policy fields. If authorization or form requirements are unclear, leave the integration disabled and use the hosted form.

Example structure (placeholder, never a real secret):

```env
LEVER_BOARDS=your-employer-board
AUTHORIZED_LEVER_BOARDS={"your-employer-board":"YOUR_AUTHORIZED_KEY"}
```

Autopilot requires a confirmed candidate profile, selected authorized employer boards, explicit user opt-in, minimum match, compatible role/location/seniority, and a rolling 24-hour cap. The service refreshes a posting and rechecks policy before submission. It submits the candidate's original resume and confirmed basic contact details; generated application text and screening memories are **not** auto-submitted. No CAPTCHA bypass, arbitrary browser control, job-board password storage, or invented answers.

A successful submission requires a positive Lever application ID. Timeout or missing receipt changes the item to **Needs review**; the service never retries an ambiguous submission automatically. A manually updated tracker status is not a provider receipt. Employer-side submitted applications must be managed with the employer.

## Groq

Set `GROQ_API_KEY` in your private server environment. The default model is `openai/gpt-oss-20b`, configurable via `GROQ_MODEL` (for example, `openai/gpt-oss-120b`). The key is never sent to browser clients. Without a key, deterministic matching, upload and tracking still work. AI drafts require user consent and a configured key. Model output is parsed and validated but may be wrong; always review it. Job descriptions and resumes are untrusted data, never tools or submission instructions.

## Automation and architecture

Single FastAPI ASGI service:
- `apps/api/app/main.py`: auth, REST endpoints, uploads, same-origin web server
- `db.py`: SQLite schema, account/session/application persistence
- `sources.py`: five independent source adapters, bounded requests, normalization and deduplication
- `intelligence.py`: deterministic fit assessment, resume parsing, Groq structured draft validation
- `engine.py`: schedule claims, review queue, consent gates, authorized submission, receipts, activity
- `apps/web/static/`: responsive web client; no frontend build step
- `apps/api/tests/`: local integration tests with mocked external services

A single scheduler runs while the process is alive. Discovery intervals range from 6 to 48 hours. Manual scans have a two-minute per-account cooldown. Only opted-in users are scheduled; failures are recorded and sources retain bounded timeouts. A run saves at most five newly qualified applications, limited by user settings. No live Groq or employer tests occur in CI.

**Score:** an explainable heuristic, not an ATS compatibility guarantee or calibrated chance of hire. It combines recognized skill coverage (60%), role alignment (25%), and location alignment (15%), with conservative seniority/location requirements for automation.

## Deployment and privacy

Use one Uvicorn worker for the self-hosted release. Set `ENVIRONMENT=production`, an exact HTTPS `PUBLIC_ORIGIN`, reverse proxy TLS, a persistent private DB volume and backups. Production session cookies are secure, HTTP-only and strict same-site. Passwords are salted scrypt hashes, sensitive mutations require CSRF tokens, and private SQL queries are scoped by account. Configure authenticated reverse proxy access or a private deployment until a formal security review is complete.

This is a **self-hosted release candidate**, not a hardened public SaaS. Account email ownership verification, password reset/recovery, OAuth, production-grade abuse protection, distributed worker/storage, independent malware scanning for uploads, privacy-policy/legal review and monitored cloud deployment remain prerequisites for general public registration. Use OS/disk encryption; the SQLite database contains resume bytes/text and private information. Account deletion removes local records; backups, provider processing and existing employer submissions are governed by their own retention. Groq may process resume text only when opted in. Review applicable provider privacy terms before use.

## Tests

```bash
PYTHONPATH=apps/api python -m unittest discover -s apps/api/tests -v
node --check apps/web/static/app.js
python -m compileall -q apps/api
```

PowerShell: `$env:PYTHONPATH="apps/api"` before running unittest.

GitHub Actions runs the same checks and a Docker image build. API documentation is at `/api/docs` in development. Live credentials must be configured privately and tested independently.

## Official integration documentation

- Groq: https://console.groq.com/docs/structured-outputs
- Lever public Postings API: https://github.com/lever/postings-api
- Greenhouse Job Board API: https://developers.greenhouse.io/job-board.html
- Ashby public job posting API: https://developers.ashbyhq.com/docs/public-job-posting-api
- Adzuna API: https://developer.adzuna.com/
- Remotive public API: https://remotive.com/remote-jobs/api

MIT License.

# OpenApply

A private, self-hosted agentic career workspace that discovers opportunities, evaluates evidence, prepares application packets, manages exceptions and executes authorized submissions. OpenApply uses Groq-hosted open-weight models for optional AI assistance, with deterministic action policy and a durable SQLite queue.

## OpenApply 3.0 — release candidate

The Today workspace is designed for daily use, not constant monitoring:
- Guided readiness checklist, prioritized agent exceptions, follow-up planner, and recent scan health.
- Import any permitted public HTTPS listing by pasting its details. No job-page scraping. Private imports and public source aliases deduplicate by conservative canonical posting link.
- Review and filter the application pipeline. Applied items default to a seven-day follow-up reminder; set or clear a date and record contact. These are in-app reminders only; OpenApply never sends follow-up email itself.
- Separate pending, failed, partial and completed discovery runs. Live source outages, unavailable AI and stale evidence are visible, not reported as successful work.
- All model usage (including manual drafts and AI resume skill extraction) uses the same rolling daily call limit.
- Change password and revoke previous sessions; export your private profile, original resume, application CSV and JSON data without password hashes, session tokens, intake tokens or employer credentials.
- Optional invite-only or closed registration, bounded request bodies, database-aware health checks, non-root Docker service, and an operator backup utility.

**Upgrade from v1/v2:** back up the database first. Schema changes are additive. Existing agent tasks and application receipts remain. Legacy automatic submission without the agent workflow is deliberately converted to review mode; to enable automatic submission again, enable agents, configure authorized compatible employer boards, verify your profile and explicitly choose Auto. Resume changes invalidate prior generated evidence and requeue eligible tasks rather than losing tracker history.

**Preflight versus external attempts:** a definitive preflight failure before any application POST returns the application to Ready, reports that nothing was sent, and allows another review. An ambiguous timeout or interrupted external attempt still requires verification with the employer and is never retried automatically.

## Agentic workflow

```mermaid
flowchart LR
    A[Scheduled discovery or private job alert] --> B[Role, skill and location policy]
    B --> C[Evidence evaluator]
    C --> D[Application packet specialist]
    D --> E[Independent action policy]
    E -->|Allowed employer integration| F[Receipt-checked submission]
    E -->|Hosted form| G[Ready for review]
    E -->|Unknown eligibility or answer| H[Exception inbox]
    F --> I[Application tracker]
    G --> I
    H --> I
    J[Recruiter response intake] --> I
```

Open **Agent mission control** after configuring your profile and preferences. Enable agents, optionally consent to Groq processing, and choose Review Queue first. The scheduler searches configured sources, queues qualifying opportunities and the background worker advances each persisted specialist stage. No open browser is needed for discovery and preparation while the server is running.

- **Evidence evaluator:** compares exact excerpts from the job description and resume, surfaces required/preferred criteria, missing evidence, and uncertain eligibility. Exact quotes are validated, but do not establish semantic entailment.
- **Application packet specialist:** assembles a ZIP containing the original resume, an extractive DOCX highlighting relevant source text, evidence and screening review, optional AI cover letter, recruiter draft and interview practice questions. Generated narratives require review; they are never auto-submitted.
- **Screening memory:** reuses applicant-provided answers in the review packet, not in employer submissions. Unknown or ambiguous answers remain exceptions.
- **Action policy:** independent controls govern authorized submission, with posting and profile snapshots, form restrictions and receipt checks. AI cannot call external actions itself.
- **Mission control:** inspect each task's stages, evidence and reason; pause the queue, cancel waiting tasks or reevaluate stale packets. A request already sent to an employer cannot be recalled.
- **Reliability:** persistent claims with expiring leases, limited retries, local fallback, per-account rolling 24-hour preparation and shared AI-call budgets, and rejection of stale packets. Restarts recover pending work.
- **Private intake:** receive normalized job alert records and recruiter response signals from a workflow you authorize. Confirm status signals before changing the tracker.
- **Form assistant:** optional Chromium extension fills basic verified contact fields on recognized hosted job forms with one explicit click. It never submits forms.

**Migration:** existing v1 installations retain their accounts, applications and settings; agent mode is opt-in. Back up your SQLite database before upgrading. Legacy Discovery/Review remains available when agents are disabled; automatic submission now requires the specialist agent workflow.

**Reality check:** near-total preparation automation is the goal, not a measured guarantee. Automated submission is only available on explicitly authorized compatible employer integrations. Hosted forms, resume attachment, custom questions, legal consent, CAPTCHA, and final submission can still require your action. OpenApply does not scrape restricted job platforms or store their passwords.

### Set up agent budgets and preferences

1. Upload a resume; verify your contact details and review extracted skills.
2. Add target roles and locations. Set minimum fit, experience, discovery frequency and preparation budget.
3. For AI evaluation and writing, configure `GROQ_API_KEY` and enable AI consent in preferences. Two model calls are typically needed per full packet; remaining work uses local matching when the daily budget is exhausted. Manual drafts and optional AI resume extraction consume the same budget.
4. Enable agents in Mission Control. Review queued packets or missing information. Use **Auto** only with documented employer authorization; the default workflow is review-first.
5. To reduce repetitive form typing, copy the verified contact packet from Mission Control and use the extension below.

### Private job alert and recruiter response intake

If you already receive alerts from LinkedIn, Naukri, Indeed or a permitted feed, create a private integration token under Mission Control. Configure your own n8n, email or other authorized workflow to normalize alert content and POST it to your instance. No Gmail/Outlook account connection is built in; the workflow is configured separately. Use direct HTTPS posting URLs and never send inbox credentials or full email content. Tokens are hashed at rest; rotating the key revokes the previous one. For remote workflows, use an HTTPS deployment and a securely stored token.

```bash
curl -X POST http://localhost:8000/api/intake/jobs \
  -H "Authorization: Bearer $OPENAPPLY_INTAKE_TOKEN" \
  -H 'Content-Type: application/json' \
  -d '{"jobs":[{"channel":"LinkedIn alert","title":"Junior Data Analyst","company":"Example employer","location":"India","remote":false,"description":"Python, SQL and Excel skills","url":"https://www.linkedin.com/jobs/view/123456789"}]}'
```

Use `channel` values `LinkedIn alert`, `Naukri alert`, `Indeed alert` or `Authorized feed`. The intake validates and deduplicates records per account; it never fetches the pasted URL. Eligible records can enter the same agent queue.

```bash
curl -X POST http://localhost:8000/api/intake/signal \
  -H "Authorization: Bearer $OPENAPPLY_INTAKE_TOKEN" \
  -H 'Content-Type: application/json' \
  -d '{"event_id":"unique-message-id","application_id":42,"kind":"interview","summary":"Recruiter invited applicant to interview."}'
```

The application ID must belong to the authenticated account. Signal kinds: `recruiter_response`, `interview`, `offer`, `rejected`. Repeated message IDs are ignored. Signals must be confirmed in Mission Control; they do not send replies or book interviews.

### Install the optional form assistant

1. In Chrome or Edge, open the extensions manager and enable Developer mode.
2. Select **Load unpacked** and choose the repository's `apps/browser-helper` directory.
3. Open a permitted application form on a recognized Lever, Greenhouse or Ashby hosted page. Copy your contact packet from Mission Control, open the extension, paste and click **Fill empty contact fields**.
4. Verify all details, especially split first/last names, manually attach your resume and handle all remaining questions and submission.

The extension uses only temporary active-tab and scripting permissions. It does not persist the packet, access other tabs, request network resources, change nonempty fields, or click submit. Custom/embedded forms may not be recognized; use manual entry in that case.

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

Autopilot requires enabled specialist agents, a confirmed candidate profile, selected authorized employer boards, explicit user opt-in, evidence validation, minimum match, compatible role/location/seniority, and a rolling 24-hour cap. The service refreshes a posting and rechecks policy before submission. It submits the candidate's original resume and confirmed basic contact details; generated application text and screening memories are **not** auto-submitted. No CAPTCHA bypass, arbitrary browser control, job-board password storage, or invented answers.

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
- `agent.py`: durable staged workflow, leases, policy, retries and budgets
- `agent_ai.py`: model-assisted evidence evaluation and draft generation
- `packet.py`: private, local ZIP and extractive DOCX generation
- `apps/web/static/`: responsive web client; no frontend build step
- `apps/browser-helper/`: optional local Chromium extension
- `apps/api/tests/`: local integration tests with mocked external services

Two background loops (discovery and agent processing) run while the process is alive. Discovery intervals range from 6 to 48 hours. Manual scans have a two-minute per-account cooldown. Only opted-in users are scheduled; failures are recorded and sources retain bounded timeouts. Legacy review mode saves at most five newly qualified applications; the agent queue uses the configured rolling preparation limit. CI uses isolated fixtures and never sends a live application or calls Groq. A separate Chromium browser smoke test exercises signup, resume upload, profile verification, local agent processing, private import, packet review, follow-up tracking and mobile navigation.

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


## Production deployment checklist

This is a self-hosted release candidate, not a managed high-availability SaaS service. It uses a single application process and private SQLite volume. Before exposing it outside localhost:

1. Back up any existing database. Use a persistent private volume and ensure its directory is writable by the service account.
2. Copy `.env.example` to `.env` and configure only providers you are permitted to use. Keep keys outside source control. Set `ENVIRONMENT=production` and `PUBLIC_ORIGIN=https://your-domain.example` exactly to your external HTTPS origin (no trailing slash). Terminate TLS at a trusted reverse proxy; do not expose the app port publicly if using the sample localhost binding.
3. Set `REGISTRATION_MODE=invite` and a strong random `REGISTRATION_INVITE` of 20+ characters for initial onboarding, or `closed` after creating your account. The development default is open registration; production defaults to closed if unspecified. Rotate the invite after sharing. Email ownership is self-attested, not externally verified; do not expose unrestricted sign-up without appropriate operational controls.
4. Run `docker compose up -d --build`. Confirm the container health and that a new account can complete onboarding. Keep the application worker running; deployment sleep/scale-to-zero suspends discovery.
5. Configure a Groq key, grant candidate consent, test a single private import and review the packet. Verify source authorization and freshness. No live employer submission is part of the automated tests.
6. Review the release checks before enabling automatic submission. Use the hosted form for any employer integration that has not been independently authorized and validated.

### Operator backup (includes private data)

From a local Python installation, use SQLite's online backup API instead of copying an active WAL database:

```bash
python scripts/backup.py data/openapply.sqlite3 backups/openapply-backup.sqlite3
```

For the default Compose volume:

```bash
docker compose exec openapply python scripts/backup.py /app/data/openapply.sqlite3 /app/data/openapply-backup.sqlite3
docker compose cp openapply:/app/data/openapply-backup.sqlite3 ./openapply-backup.sqlite3
```

The script checks SQLite integrity and refuses to overwrite an existing backup. Backups contain personal data and password hashes. Encrypt and access-control them, retain only as long as needed, and remove temporary copies after verifying the protected backup. Restore only while the service is stopped, replace the database and remove obsolete WAL/SHM files before restarting with the original file ownership and permissions. The downloadable account export is not a complete DB restore.

### Forgotten password (self-hosted operator recovery)

There is no hosted email password-reset service. An authorized operator with direct access to the database can reset a user's password from an interactive local terminal:

```bash
python scripts/reset_password.py data/openapply.sqlite3 applicant@example.com
# Docker: docker compose exec openapply python scripts/reset_password.py /app/data/openapply.sqlite3 applicant@example.com
```

The script prompts without echo, revokes sessions and the intake token, and pauses automation. The user must sign in and opt back in. Never run it on a database you do not administer.

### Release checks

```bash
PYTHONPATH=apps/api python -m unittest discover -s apps/api/tests -v
node --check apps/web/static/app.js
node --test apps/browser-helper/popup.test.js apps/web/tests/render.test.js
python -m compileall -q apps/api
docker build -t openapply:test .
# Optional: browser acceptance test (uses a temporary database and no live providers)
pip install "playwright>=1.50,<2"
python -m playwright install chromium
python tests/browser_smoke.py
```

The test suite cannot guarantee universal compatibility, zero bugs, or real employer submission success. Live credentials and platform permissions must be verified by the operator. Report reproducible problems via GitHub Issues without sharing credentials, resumes, tokens or private application records.

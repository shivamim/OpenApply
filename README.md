# OpenApply

**Your career, on autopilot — with you in control.**

OpenApply is an open-source AI career workspace using Next.js, FastAPI, and Groq-hosted open-weight models.

## Included in this MVP

- Responsive landing page and dashboard
- Clerk sign-in/sign-up integration
- Resume PDF/DOCX parsing and AI skills extraction
- Job discovery from Remotive and Himalayas public feeds
- Heuristic matching, filters and saved jobs
- Groq-generated cover letters and candidate summaries
- Application status tracking
- API isolation by verified user identity
- Docker API configuration and GitHub Actions CI

**This is an initial MVP, not a finished production SaaS.** External auto-submission is **not** implemented. Application links lead to the original employer posting; human submission is required. Do not use restricted scraping or CAPTCHA bypass.

## Run locally

Backend:

```bash
cd apps/api
python -m venv .venv
source .venv/bin/activate  # Windows: .venv\\Scripts\\activate
pip install -r requirements.txt
cp .env.example .env   # Windows: copy .env.example .env
python -m uvicorn app.main:app --reload --env-file .env --port 8000
```

Frontend (separate terminal):

```bash
cd apps/web
cp .env.example .env.local  # Windows: copy .env.example .env.local
npm install
npm run dev
```

Open http://localhost:3000 and http://localhost:8000/docs.

## Production configuration

The sample env files enable `AUTH_MODE=dev` and `NEXT_PUBLIC_DEV_AUTH=true`, which are **local-only**. Do not expose these settings on the internet.

1. Configure Clerk with `NEXT_PUBLIC_CLERK_PUBLISHABLE_KEY` and `CLERK_SECRET_KEY` on the frontend.
2. Set `NEXT_PUBLIC_DEV_AUTH=false`.
3. Set the backend `AUTH_MODE=clerk`, `CLERK_ISSUER` and optionally `CLERK_AUDIENCE`. Verify the issuer and JWKS against the JWT your Clerk instance issues.
4. Set backend `ENVIRONMENT=production`, PostgreSQL `DATABASE_URL`, and exact `CORS_ORIGINS`.
5. Set `GROQ_API_KEY` privately on the API only. Default `GROQ_MODEL=openai/gpt-oss-20b`.
6. Add account deletion, retention controls, rate limiting, hardened upload scanning, and monitoring before production use. Verify the auth integration end-to-end.

## API endpoints

`GET /health`, `GET /me`, `PUT /me`, `POST /me/resume`, `POST /jobs/discover?query=...`, `GET /jobs`, `POST /jobs/{job_id}/application-draft`, `POST /applications/{job_id}`, `GET /applications`, `PATCH /applications/{id}`, `GET /stats`.

## Limitations

- Job sources may change formats, limit API access, or require attribution. Respect their terms.
- The score is a heuristic rank, not a probability of being hired.
- Scheduled discovery, resume versioning, PDF export, Gmail responses, and platform-specific apply helpers are future milestones.
- Resume text is stored in the database. Treat it as sensitive personal data.

MIT License.

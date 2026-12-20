# A.T.L.A.S. — Automated Talent Locator & Application System

A daily AI job-hunting agent: pulls jobs posted in the last 24h from Greenhouse, Lever
and Adzuna, scores them against your profile with an LLM, tracks matches in Google Sheets,
and posts a Discord digest every day at noon (Eastern) where you triage each job with buttons.
**Prep Application** pre-fills the form with Playwright and stops before submit.
**It never clicks Submit.**

```
ingest (Greenhouse / Lever / Adzuna, jobs posted since noon yesterday)
   -> dedup (Postgres unique key + 30-day content fingerprint)
   -> prefilter (title / location / hard dealbreaker keywords — free)
   -> LLM score 0-100 (structured JSON) -> keep >= FIT_SCORE_THRESHOLD, no dealbreakers
   -> Google Sheet (status: NEW)
   -> Discord digest at noon (buttons -> PREPPING / SKIPPED / SUBMITTED, synced to DB + Sheet)
```

## Status

| Phase | Scope | State |
|---|---|---|
| 1 | config, DB, ingestion, LLM scorer, Sheets, `main_cron.py` | ✅ done |
| 2 | Discord bot with persistent buttons, noon schedule | ✅ done |
| 3 | Playwright autofill + hard safety stop | ✅ done |

## Local setup

```powershell
py -3.12 -m venv .venv
.venv\Scripts\activate
pip install -r requirements.txt
copy .env.example .env      # then fill in at least GEMINI_API_KEY (or OPENAI_API_KEY + LLM_PROVIDER=openai)
copy config\candidate_profile.example.json config\candidate_profile.json
```

Fill in your real details in `config/candidate_profile.json`. It's gitignored so your contact
info never lands in git; only the `.example.json` is committed. Also edit
`config/target_companies.json` (board tokens are the slug in `boards.greenhouse.io/<token>`
or `jobs.lever.co/<token>`).

## Dry-run testing (Phase 1)

`--dry-run` uses a throwaway in-memory SQLite DB and writes nothing to Sheets or Discord.
Run these in order. Each one needs a little more configured than the last:

```powershell
# 1. Ingestion only — needs NO keys at all. Lists fresh, deduped postings.
python -m src.main_cron --dry-run --skip-scoring

# 2. Widen the window when the 24h feed is thin (weekends):
python -m src.main_cron --dry-run --skip-scoring --lookback-hours 72

# 3. Full pipeline with real LLM scoring, capped to 5 calls, on two boards:
python -m src.main_cron --dry-run --lookback-hours 168 --companies reddit,gitlab --limit 5

# 4. Full dry run across all boards:
python -m src.main_cron --dry-run --lookback-hours 72 --limit 20 -v
```

Matches print as a console digest; every scored job is logged as `MATCH`/`skip` with its score.

### Testing against a real Postgres + Sheet

```powershell
# Local Postgres (Docker):
docker run -d --name atlas-pg -e POSTGRES_USER=atlas -e POSTGRES_PASSWORD=atlas -e POSTGRES_DB=atlas -p 5432:5432 postgres:16

# Dedup persists across runs; Sheets/Discord still skipped:
python -m src.main_cron --dry-run --use-db --limit 5
# Run it again: "Dedup: N postings in, 0 new" proves dedup works.

# Real run (writes to the Sheet):
python -m src.main_cron --limit 5
```

**Google Sheets setup:** create a service account in Google Cloud, enable the *Google Sheets API*
and *Google Drive API*, download its JSON key, and **share your sheet with the service account's
`client_email`** as Editor. Set `GOOGLE_SERVICE_ACCOUNT_JSON` to the raw JSON, its base64, or the key file path.
The `Jobs` tab and header row are created automatically.

## CLI flags

| Flag | Effect |
|---|---|
| `--dry-run` | In-memory DB, no Sheets/Discord writes, console digest |
| `--use-db` | With `--dry-run`, use `DATABASE_URL` instead |
| `--skip-scoring` | Stop after ingest + dedup (no LLM key needed) |
| `--limit N` | Cap LLM calls this run (default `MAX_JOBS_TO_SCORE`) |
| `--companies a,b` | Only these board tokens (disables Adzuna) |
| `--lookback-hours H` | Override the 24h window |
| `--no-adzuna` | Skip Adzuna |
| `--skip-sheets` | Real run (posts to Discord) without Google Sheets |
| `--scheduled` | Production mode: exit unless it's `DAILY_RUN_HOUR` in `TIMEZONE`; window = since that hour yesterday |
| `-v` | Debug logging |

Exit codes: `0` ok (individual board failures are logged, not fatal), `1` config error, `2` all sources failed / crash.

## Reliability notes

- Each board is fetched independently with retries (429/5xx/network, exponential backoff). A 404 board
  is reported as a config problem and skipped.
- LLM calls are throttled (`LLM_REQUEST_INTERVAL_SECONDS`) and retried. After 5 consecutive failures
  (bad key, quota) scoring stops for the run. Unscored jobs stay `PENDING_SCORE` and retry next run (max 3 attempts).
- Sheet writes use `RAW` input (no formula injection) and are idempotent by job UUID. A failed sync is retried next run.

## Autofill

Pressing **Prep Application** opens the Greenhouse or Lever form, attaches your resume, fills in your
contact details, drafts open-ended answers from your resume, and **stops before submit**. You get a
screenshot, the drafts as text, and a list of required questions left for you.

- **It cannot submit.** `src/autofill/guard.py` blocks it three ways: no code clicks buttons, an in-page
  lock blocks submission, and the network layer allows only resume uploads. `tests/` proves it.
- **`PLAYWRIGHT_HEADLESS=false` (on your PC)** leaves the filled window open for you to finish and submit.
  **`true`** closes the browser, so the filled form is lost and you apply using the screenshot and drafts.
- **Attaching the resume uploads it** to the company's ATS as soon as you press Prep, before you submit.
- **Legal, demographic, salary and consent questions are never guessed.** Set `application_answers` in your
  profile to `true`/`false` to have work authorization, sponsorship and over-18 filled in; `null` leaves them.
- **Privacy:** results go to the Discord channel only if `@everyone` can't read it, otherwise by DM. Your
  resume text is sent to the LLM with email, phone and links removed.

```powershell
python -m playwright install chromium                                      # once
python -m src.autofill.playwright_runner greenhouse <board> <job id>       # try one form, no Discord
pip install pytest; python -m pytest tests                                 # safety tests
```

## Deploying on Railway

1. Create a project and add the **Postgres** plugin (it injects `DATABASE_URL`).
2. Create a service from this repo (it builds from the `Dockerfile`) and set the variables from `.env.example`.
   Your profile isn't in git, so set `CANDIDATE_PROFILE_JSON` to its contents as one line:
   `python -c "import json;print(json.dumps(json.load(open('config/candidate_profile.json'))))"`
3. **Cron service (daily scan):** start command `python -m src.main_cron --scheduled` (the Docker default),
   cron schedule **`0 16,17 * * *`**. Railway cron is UTC-only and noon Eastern is 17:00 UTC in winter but
   16:00 UTC in summer, so it fires at both and `--scheduled` skips whichever isn't noon in `TIMEZONE`.
   The run covers jobs posted since noon the day before, and always posts a digest (even "no matches").
4. **Bot service:** a second service on the same image with start command `python -m src.notifier.discord_bot`,
   always on (it handles the buttons). Set `DISCORD_ALLOWED_USER_IDS` to your Discord user ID.
   The resume isn't in git: attach a volume, upload the PDF to it and point `RESUME_PATH` there. Without it,
   autofill still runs but can't attach a resume or draft answers.

## Discord

- The daily scan posts over the REST API; the always-on bot handles button presses. Button IDs carry the
  job's database UUID, so buttons keep working across bot restarts and redeploys.
- Only users in `DISCORD_ALLOWED_USER_IDS` (default: the server owner) can press buttons.
- Every status change goes through `src/status.py`, which enforces valid transitions and mirrors the
  status to the Google Sheet.
- Test locally before Sheets is set up (both processes must share a database):
  ```powershell
  $env:DATABASE_URL="sqlite:///data/dev.db"
  python -m src.notifier.discord_bot            # terminal 1
  python -m src.main_cron --skip-sheets         # terminal 2
  ```

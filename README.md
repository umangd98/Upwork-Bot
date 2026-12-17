# Upwork Job Scraper Bot

A Python bot that monitors Upwork for new job postings matching your filters and sends them to a custom webhook endpoint. Runs on a configurable schedule (default: every 10 minutes), keeps everything in SQLite or Postgres, and is fully Dockerized for easy hosting.

## Features

- **Keyword search** — free-text search with partial Lucene syntax support
- **Skill-based filtering** — OR logic (matches if job has *any* of your listed skills)
- **Client quality filters** — hire rate, total spend, review count, rating
- **Verified payment** — only show clients with verified payment methods
- **Deduplication** — SQLite-backed tracking so you never get the same job twice
- **Webhook notifications** — POST each matching job to your custom endpoint with retry logic
- **Dual auth modes** — browser-based Flask OAuth2 flow *or* CLI paste-the-URL flow
- **Auto token refresh** — access tokens are refreshed and persisted automatically
- **Dockerized** — single `docker compose up` to run

## Portal

The bot's own address is also a web portal, for reading, approving and managing everything:

| Page | What it does |
|---|---|
| Overview | Letters waiting for you, other matches, proposals sent, Connects left, whether the bot is running |
| Jobs | Every job the search found, including the ones your rules turned down and why. Search, sort, paste a job link |
| A job | Description, client history, bids and interviews so far, the letter, answers, bid and boost. Write, save, send or skip |
| Applied | Proposals on your Upwork account, whoever sent them, whether the client opened them, and whether boosting helps |
| Connects | Balance and 30 days of use |
| Memory | What the bot learned from your own letters. Correct it, remove notes, or tell it something new |
| Rules | All filters with a live count of how many recent jobs would match, plus auto-apply and its limits |
| Profile | The metrics Upwork reports about your profile |

**Signing in.** There are three ways: *Sign in with Upwork* (the account must belong to
`UPWORK_AGENCY_ORG_ID`; this also connects the bot), the link in the bot's "started" and
"running" Slack messages (valid for 7 days, keep it private), or `DASHBOARD_PASSWORD` if you set it.

**Keeping your data.** By default jobs, letters, rule changes and the Upwork login live in
`data/`, which App Platform clears on every deploy. Set `DATABASE_URL` to any Postgres
database and all of it stays, including the login. Auto-apply can only be switched on with
one, because otherwise the bot could forget what it already sent.

**Boosting.** A job page shows the top four boosts on that job right now (Upwork's `bidsForJob`,
which needs *Submit Proposal* on the app key) and the place your own boost would get. They are checked
again at the moment of sending: a boost that wouldn't get a slot, or can't be checked, sends nothing.
Upwork's docs don't say whether `boostBidAmount` includes the cost of applying, so after each boosted
proposal the bot compares what Upwork took with what you set and tells you if they differ. The largest
allowed boost is under Rules. Auto-apply never boosts.

**Upwork permissions.** The Connects page needs *Ad Credits and Connects Information - Read-Only
Access* on the app key. What a job costs to apply to isn't in Upwork's API.

## Prerequisites

1. **Upwork API credentials** — Apply at [upwork.com/developer/keys/apply](https://www.upwork.com/developer/keys/apply). You'll receive a `client_id` and `client_secret` after approval (~2 weeks).
2. **Docker & Docker Compose** installed on your host machine.
3. **A webhook endpoint** — any URL that accepts POST requests with JSON bodies.

## Quick Start

### 1. Configure environment

```bash
cp .env.example .env
```

Edit `.env` and fill in your credentials:

```dotenv
UPWORK_CLIENT_ID=your_client_id
UPWORK_CLIENT_SECRET=your_client_secret
UPWORK_REDIRECT_URI=http://localhost:9876/callback
WEBHOOK_URL=https://your-endpoint.example.com/webhook
POLL_INTERVAL_MINUTES=10   # only used if filters.yaml has no poll_minutes
AUTH_SERVER_PORT=9876
```

> Make sure the `UPWORK_REDIRECT_URI` exactly matches the redirect URI in your Upwork app settings.

### 2. Configure filters

Edit `filters.yaml` to set your job search criteria:

```yaml
# Free-text keyword search
keywords: "zapier OR make.com OR n8n"

# Skills (OR logic — matches if job has ANY of these)
skills:
  - python
  - react
  - zapier

# Client quality thresholds
verified_payment_only: true
days_posted: 3
min_hire_rate: 0.7
min_total_spend: 10000
min_reviews: 5
min_rating: 4.2
```

See [Filter Reference](#filter-reference) below for all available options.

### 3. Build and run

```bash
docker compose up --build
```

On first run, open your browser to:

```
http://localhost:9876/login
```

Authorize the app with your Upwork account. After successful auth, the bot automatically starts polling.

### 4. (Alternative) CLI auth mode

If you prefer not to use the browser flow:

```bash
docker compose run --rm upwork-bot python entrypoint.py --cli
```

This prints the authorization URL — visit it, authorize, then paste the full callback URL back into the terminal.

## Project Structure

```
├── entrypoint.py        # Main entry — starts the portal and the scheduler
├── auth_server.py       # Connect to Upwork from a terminal (--cli)
├── config.py            # Loads .env + filters.yaml
├── upwork_client.py     # Upwork SDK wrapper — token load/save/refresh
├── filters.py           # GraphQL query builder, pagination, post-filters
├── notifier.py          # Webhook POST with retry + exponential backoff
├── db.py                # Storage: SQLite, or Postgres with DATABASE_URL
├── dashboard.py         # The web app (portal, sign-in, review links, API)
├── portal.py            # Portal pages; templates/ and static/ hold the HTML and CSS
├── access.py            # Signing in to the portal and connecting to Upwork
├── settings.py          # The rules you can change in the portal
├── account.py           # Copies our proposals and Connects from Upwork
├── boosts.py            # The top boosts on a job, and what your own boosts did
├── memory.py            # Learns from your own letters, for the next ones
├── details.py           # Bids, interviews and questions of one job
├── scheduler.py         # APScheduler 10-min polling loop
├── lookup_skills.py     # Helper to discover Upwork skill slugs
├── filters.yaml         # Your filter configuration
├── .env.example         # Environment variable template
├── requirements.txt     # Python dependencies
├── Dockerfile           # python:3.11-slim image
├── docker-compose.yml   # Volume mounts, port mapping, auto-restart
└── data/                # Persistent data (auto-created)
    ├── tokens.json      # OAuth2 tokens (auto-managed)
    └── jobs.db          # SQLite dedup database
```

## Filter Reference

### API-Side Filters (sent in the GraphQL query)

| Setting | Type | Description | Example |
|---|---|---|---|
| `keywords` | string | Free-text search (Lucene partial syntax) | `"python web scraping"` |
| `skills` | list | Skill slugs — OR logic | `- python` |
| `experience_level` | string | `ENTRY_LEVEL`, `INTERMEDIATE`, `EXPERT`, or blank | `INTERMEDIATE` |
| `job_type` | string | `HOURLY`, `FIXED_PRICE`, or blank | `HOURLY` |
| `budget_min` | int/null | Minimum fixed-price budget ($) | `500` |
| `budget_max` | int/null | Maximum fixed-price budget ($) | `5000` |
| `hourly_rate_min` | int/null | Minimum hourly rate ($/hr) | `25` |
| `hourly_rate_max` | int/null | Maximum hourly rate ($/hr) | `100` |
| `verified_payment_only` | bool | Only verified-payment clients | `true` |
| `days_posted` | int | Jobs from the last N days | `3` |

### Post-Filters (applied in Python after fetching)

| Setting | Type | Description | Example |
|---|---|---|---|
| `min_hire_rate` | float | Min ratio of `hires / jobs_posted` (0.0–1.0) | `0.5` |
| `min_total_spend` | float | Min total $ spent by client on Upwork | `1000` |
| `min_reviews` | int | Min number of client reviews | `5` |
| `min_rating` | float | Min client feedback score (0.0–5.0) | `4.0` |

## Skill Lookup

The `skills` filter uses Upwork's canonical slug names (e.g. `python`, `crm-software`). To find the right slugs:

**Interactive mode:**
```bash
docker compose exec upwork-bot python lookup_skills.py
```

**Batch mode:**
```bash
docker compose exec upwork-bot python lookup_skills.py --batch "Python, React, Zapier, n8n"
```

This outputs YAML-ready skill slugs you can paste directly into `filters.yaml`.

## Webhook Payload

Each matching job is POSTed to your webhook as a JSON object:

```json
{
  "title": "Build a Zapier Integration for CRM",
  "url": "https://www.upwork.com/jobs/~01abc123...",
  "description": "We need an automation expert to...",
  "posted_at": "2026-03-18T10:30:00Z",
  "type": "FIXED_PRICE",
  "experience_level": "INTERMEDIATE",
  "duration": "1 to 3 months",
  "engagement": "30+ hrs/week",
  "budget": 2000,
  "hourly_range": null,
  "currency": "USD",
  "total_applicants": 5,
  "skills": ["Zapier", "Python", "API Integration"],
  "client": {
    "company": "Acme Corp",
    "location": "New York, United States",
    "total_hires": 42,
    "total_posted_jobs": 50,
    "hire_rate": 0.84,
    "total_spent": 125000.00,
    "total_spent_currency": "USD",
    "total_reviews": 38,
    "rating": 4.9,
    "verified": "VERIFIED"
  }
}
```

## Common Operations

| Task | Command |
|---|---|
| Start the bot | `docker compose up --build -d` |
| View logs | `docker compose logs -f` |
| Restart (reload filters) | `docker compose restart` |
| Stop | `docker compose down` |
| Re-authenticate | `docker compose exec upwork-bot python entrypoint.py --cli --auth-only` |
| Look up skill slugs | `docker compose exec upwork-bot python lookup_skills.py` |

## Auto-apply with Slack alerts and approvals

Every poll (default **every 30 minutes**) the bot searches Upwork, scores jobs, drafts a
cover letter with the Anthropic API, and then:

| Job | What happens |
|---|---|
| Fixed budget **under $3,000**, or any hourly job | **Auto-apply** (if `AUTO_APPLY_ENABLED=true` and fewer than 10 proposals went out in the last 24h). Slack gets a "✅ Applied automatically" message with the job description and the letter that was sent. |
| Fixed budget **$3,000 or more** (or no budget shown) | Slack gets "🟡 Needs your approval" with the description, the letter and **Apply now / Edit letter / Skip** buttons. Nothing is sent until you press Apply. |
| Cap reached (10 in a rolling 24h) | Slack gets "⛔ Daily cap reached" and nothing is sent; the Apply button also refuses until the window frees up. |
| Scope doesn't fit the budget tier ($1,200 ≈ 1 week, $2,000 ≈ 2, $3,000 ≈ 2.5–3), tutoring/VA-type jobs | Silently skipped (logged only). |

Thresholds, cap, hourly bid and milestone split live in the `apply:` block of `filters.yaml`.

### Architecture
```
bot (DigitalOcean)  ──event──▶  n8n webhook ──▶ Slack message (description + letter + buttons)
        ▲                                                │ you click Apply / Edit / Skip
        └──────── /api/apply|skip|letter (Bearer) ◀── n8n ◀── Slack interactivity
```
The bot never talks to Slack directly; n8n does.

### Setup
1. **Bot env vars** (DigitalOcean → Settings): `ANTHROPIC_API_KEY`, `N8N_WEBHOOK_URL`,
   `BOT_API_SECRET` (long random string), `UPWORK_AGENCY_ORG_ID`, `UPWORK_FREELANCER_ID`.
   Leave `AUTO_APPLY_ENABLED=false` at first. How often it checks for jobs is
   `poll_minutes` in `filters.yaml`.
2. **n8n**: import `n8n/upwork_slack_workflow.json`, then
   - create a *Header Auth* credential named `Upwork Bot API` (name `Authorization`,
     value `Bearer <BOT_API_SECRET>`) and attach it to the first webhook and every `Bot:` node;
   - attach your existing Slack credential to the three `Slack:` nodes;
   - in every `Bot:` node replace `https://REPLACE_BOT_URL` with your bot's public URL;
   - in `Build Slack message` and `Build updated message` set `CHANNEL`; in `Parse Slack payload`
     set `ALLOWED_USER` to your Slack member ID (only that user can click the buttons);
   - rename the interactivity webhook path to something unguessable and activate the workflow.
3. **Slack app**: enable *Interactivity* and set the Request URL to the n8n *production* URL of
   the `Slack interactivity` webhook. The app token needs `chat:write`.
4. **Check the Upwork API can submit proposals**: run `python check_apply_api.py` on the bot.
   If `createJobProposal` isn't listed, auto-apply can't work through the API (see below).
5. **Roll out safely**: with `AUTO_APPLY_ENABLED=false` every would-be auto-apply shows up in Slack
   as "🧪 Dry run" with an Apply button. When the messages look right, set it to `true`.

### Testing Slack alerts without HTTPS (buttons off)
Slack's buttons need an HTTPS callback, so the workflow ships with `const SHOW_BUTTONS = false;`
(top of the `Build Slack message` and `Build updated message` nodes). Alerts still arrive with the
job description, cover letter and an "Open on Upwork" link; jobs that need approval just alert you.
Set both constants to `true` once n8n is served over HTTPS.

To test the Slack side on its own, set `N8N_WEBHOOK_URL` and `BOT_API_SECRET` in `.env` and run
`python send_test_event.py` (sends a sample of every alert type, marked `[TEST]`).

### Fallback: submit through a Claude Code session (`APPLY_BACKEND=mcp`)
If `check_apply_api.py` shows Upwork's API won't accept proposals, set `APPLY_BACKEND=mcp`.
The bot then never submits itself. Instead:

1. Auto-apply jobs (and jobs you approve in Slack) are marked **queued** and Slack shows "⏳ Queued".
2. A Claude Code session with the Upwork MCP runs the loop in `claude_loop/mcp_apply_loop.md`
   (`/loop 5m Follow the instructions in claude_loop/mcp_apply_loop.md`). It reads `GET /api/queue`,
   claims each job, creates and confirms the proposal through the MCP with the exact parameters the bot
   computed (bid, 50/50 milestones, your edited letter), then reports `POST /api/result/<job_id>`.
3. The bot records the result and Slack updates to "✅ Applied" or "❌ Apply failed" (screening questions
   the job requires are listed so you can answer them on Upwork).

The session refuses to confirm if the preview's bid, milestones or letter differ from the queue, if the
job needs screening answers, or if it would cost more than 40 Connects. Queued and in-flight jobs count
toward the 10-per-24h cap; a failed submission frees its slot. Limits: the loop only runs while that
session is open and idle, expires after 7 days, and a click waits up to one loop interval.

### Bot API (used by n8n)
`POST /api/apply/<job_id>`, `POST /api/skip/<job_id>`, `POST /api/letter/<job_id>` (`{"letter": "..."}`),
`GET /api/application/<job_id>`, `GET /api/status`; MCP fallback adds `GET /api/queue`,
`POST /api/queue/<job_id>/claim`, `POST /api/result/<job_id>`. All need `Authorization: Bearer <BOT_API_SECRET>`
and return 403 if the secret isn't configured. Button calls pass `?notify=0` so n8n updates the
original Slack message instead of posting a second one.

### Heartbeat: knowing the bot is alive
Quiet is normal (only jobs that fit your rules produce alerts), so the bot also reports on itself:
- **🟢 started** once, when the bot is (re)started and logged in. After a deploy this also confirms your login worked.
- **💓 running** every `apply.heartbeat_hours` (default 6; 0 = off): polls, jobs matched / new, outcomes, jobs waiting for you, cap used.
- **🚨 polling is failing** if a poll fails (expired login, Upwork errors); at most one per `apply.error_alert_hours` (default 2).
- `GET /api/status` also shows `heartbeat.last_poll_at`, whether it succeeded, and the counts since the last summary.
The n8n workflow in `n8n/` renders these; re-import it (or paste the two `Build ... message` Code nodes) after updating.

### Watchdog: noticing when the bot itself is down
A bot that can't log in (for example after a platform restart wipes its saved Upwork login) has no
polling loop, so it can't report that it's down. `n8n/bot_watchdog_workflow.json` is a separate n8n
workflow that checks `GET /api/status` every 30 minutes and posts to Slack **only on a change**:
- **🔴 Upwork bot is down**: unreachable, waiting at its login page (HTTP 404), secret mismatch (403),
  no successful poll for 90 min, or started but never polled. Includes a link to `/login`.
- **🔴 still down** reminder every 6 hours; **✅ back and polling** when it recovers.
- **👀 watchdog active** once, on its first healthy check.
Setup: import it, set `BOT_URL` and `CHANNEL` at the top of the `Evaluate` node and the URL of `Check bot`,
attach the "Upwork Bot API" Header Auth credential (the same one the bot-event webhook uses) and your Slack
credential, then activate. Test it with `GET /webhook/bot-watchdog-test?simulate=down` (needs the secret;
posts a labelled [TEST] message and doesn't change its state).

### Duplicate protection and the organization context
Proposals are submitted **inside the agency's organization** (the SDK sends `X-Upwork-API-TenantId`
= `UPWORK_AGENCY_ORG_ID`), so the agency's Connects are spent, not the personal account's. Search and
profile stats are unchanged.

The bot won't apply to the same work twice, in four layers:
1. **Ask Upwork**: each poll asks `vendorProposals` which of the new job ids already have a proposal from
   the agency (catches jobs applied to by hand or through the MCP), and loads the titles of the latest
   proposals. A new job whose title matches a recent proposal is sent to **approval with a warning**
   ("Possible repost"), since a title alone can't prove it is the same client. Both lookups are best effort;
   run `python check_proposals_api.py [job_id]` to verify them.
2. **Repost detection**: the same title from the same client (country, lifetime spend, review count)
   within 14 days of a job already handled is skipped, even under a new job id.
3. **Upwork's own refusal** (`VJ-JA-10` / "already applied") is recorded as *skipped, already applied*,
   not as a failure, and doesn't use the daily cap.
4. The local application table, so a job is never processed twice (note: it is wiped when the
   container's disk is, see "Known limits").

### Approving from Slack
Every alert that needs a decision (approval, dry run, cap reached, failed) starts with a private
**Approve, edit or skip** link. It opens a page on the bot with the letter and the screening answers:
edit them, then press *Approve and send*, *Save only* or *Skip*. Opening the link sends nothing.
- Works without Slack buttons or HTTPS on n8n: the bot's own HTTPS address is used (taken from
  `UPWORK_REDIRECT_URI`), and links are signed with `BOT_API_SECRET`.
- Anyone who can read the Slack channel can approve.
- After a redeploy old links stop working; open jobs are alerted again with new links.

### Letter rules and questions
- Whole letter at most 700 characters, Loom link inside the first 180. If a draft breaks a limit the
  model gets two tries to fix it; if it still does, the job waits for you with a note.
- Tone rules and an example live in `letter_context.md`.
- Upwork's screening questions are read from the job, answered in under 100 words each and submitted
  with the proposal. Questions asked in the post itself are answered below the letter (on top of the 700).
- The model must not guess. Anything it can't answer is left blank, the job needs your approval even
  with auto-apply on, and nothing can be sent until you fill it in.

### Learning from your letters
The bot keeps its own draft next to what was really sent. After copying proposals from Upwork it looks,
at most every 6 hours, for letters it hasn't read yet (the latest 60, also ones you wrote elsewhere) and
turns what is new into short notes: work and results, facts about you, and how you write. Every new letter
is written with them. They live in the database, not in this repository.
- Style is learned from your edits, from letters you wrote without the bot and from what you type on the
  Memory page, never from the bot's own letters. It wins over the voice in `letter_context.md`.
- Each note must quote your text, and its numbers must be in it. If not, or if work or a fact contradicts
  `letter_context.md`, it waits under "Is this right?" and isn't used until you confirm it.
- Notes you confirmed, changed or removed are never changed by the bot.
- Without `DATABASE_URL` the notes are cleared on every deploy and learned again from Upwork.

A letter you ask for ("Write a letter", or pasting a job link) is always written, also for a job the
rules turned down. Doubts about the job are shown as a note above the letter.

### Looms in proposals
Every letter links one pre-recorded Loom, placed in the first 180 characters.
- `looms:` in `filters.yaml` lists the videos: the link (`url`), what it shows and which jobs it
  suits. While drafting, the model picks the closest one and writes the sentence that introduces it;
  if none is a close match, the job gets a note saying which video is missing, and it waits for
  your approval. The bot adds the link itself, so a job post can't change it.
- To add, change or remove a video, edit that list. The startup log shows how many are ready.
- The Loom's title is visible to the client, so keep client names out of it.

### Known limits
- **Unverified Upwork call**: `applier.py` uses the `createJobProposal` mutation that the Upwork MCP
  exposes. It is not confirmed that this app's API key may call it. A refusal is shown in Slack as
  "❌ Apply failed" with Upwork's message and the job link; nothing is lost.
- If Upwork won't tell the bot a job's screening questions, it applies without answers and Upwork may
  refuse; Slack then shows "❌ Apply failed".
- The bot can't look up the client's first name from reviews (the search API doesn't return them);
  the letter uses a name only if the post states it.
- Slack edit boxes hold 3,000 characters; longer letters can't be edited in Slack.
- n8n can't verify Slack's request signature in this workflow; protect it with the unguessable webhook
  path and the `ALLOWED_USER` check.
- **Persistence on App Platform**: `data/` (Upwork token, applications, cap counter) is wiped on every
  deploy or platform restart, after which the bot shows the login page until you sign in again. Keep
  `AUTO_APPLY_ENABLED=false` until the data lives on a persistent volume (e.g. a droplet).
- Run the offline tests with `python -m unittest discover -s tests`.

## Notes

- **Rate limits** — Upwork allows 40,000 API requests/day. At 30-min intervals the bot uses far less than that.
- **Token refresh** — Access tokens expire after 24 hours. The bot auto-refreshes using the refresh token and persists the new token to `data/tokens.json`.
- **Dedup pruning** — The SQLite database auto-prunes entries older than 30 days on each poll cycle.
- **Filters reload** — changes under Rules in the portal win over `filters.yaml`, which is re-read on every poll cycle, so changes take effect within 10 minutes without restarting.

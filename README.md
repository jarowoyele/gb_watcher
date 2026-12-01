# GbileWatch

Social listening and reply drafting for Bro Gbile Akanni's ministry (Peace House).

GbileWatch watches public posts, videos and comments that mention the ministry,
classifies each one with Claude, drafts a short and respectful reply, and puts
that draft in front of a human on a local dashboard. Nothing is published until
a person clicks Approve.

It uses official platform APIs only. There is no scraping, and it posts from one
official account, never from multiple or fake ones.

---

## Read this first

**Claude is currently unreachable. Classification and drafting are broken right now.**

Confirmed by running `python scripts/test_claude_connection.py` on 1 December
2026: every call returns `404 model: claude-sonnet-4-5`. The deployment
reached end-of-life on 30 November and has already been removed from your
Azure resource — this isn't a warning about something upcoming, it has
already happened. Collection and the dashboard still run; nothing new gets
classified or drafted until this is fixed.

**To fix it:**

1. In Azure AI Foundry, deploy a current Claude model under your resource
   (`regtech365-claude-model-resource`) — whatever Anthropic model Foundry
   currently offers there.
2. Update one line in `.env`:
   ```ini
   AZURE_CLAUDE_DEPLOYMENT=<the-new-deployment-name>
   ```
   (and the same variable in your Vercel project's environment settings, if
   you've deployed there — then redeploy.)
3. Confirm it's working again:
   ```bash
   python scripts/test_claude_connection.py
   ```
   It runs three checks — a basic ping, a plain reply, and a structured-output
   call (the actual shape the agent uses for classifying and drafting) — and
   tells you plainly which ones pass.

`python -m gbilewatch doctor` also checks this on every run.

Two smaller things:

- **The API key you sent me is in a chat transcript.** Rotate it in the Azure
  portal when you get a chance. The new value goes in `.env`, which is
  gitignored and never read by any code outside `config.py`.
- **`DASHBOARD_TOKEN` is still the placeholder.** Nobody can sign in to approve
  replies until you change it. Any long random string works.

---

## How it works

```
  every 15 min                                   every 60 s
  ┌──────────┐                                  ┌───────────┐
  │ COLLECT  │ YouTube Data API v3              │ DISPATCH  │
  └────┬─────┘ (X and Facebook ready, off)      └─────┬─────┘
       │                                              │ sends ONE approved
  ┌────▼─────┐  drop duplicates, posts over 48h,      │ reply per platform
  │  FILTER  │  spam, bots, likely minors,            │ per pass, so the
  └────┬─────┘  do-not-engage, already-replied        │ 3-minute spacing
       │                                              │ and 20/day cap
  ┌────▼─────┐  Claude: testimony / question /        │ always hold
  │ CLASSIFY │  sermon share / criticism /            │
  └────┬─────┘  hate / political bait / unrelated     │
       │                                              │
  ┌────▼─────┐  reply only to the first four;         │
  │  DECIDE  │  ignore and log the rest               │
  └────┬─────┘                                        │
       │                                              │
  ┌────▼─────┐  Claude drafts 1–2 sentences, then     │
  │  DRAFT   │  SafetyChecker verifies it. Retries    │
  └────┬─────┘  once if the draft fails.              │
       │                                              │
  ┌────▼───────────────────────────────────────┐      │
  │ REVIEW — you approve, edit or reject       ├──────┘
  │ on the dashboard. Nothing posts without    │
  │ this step while auto-posting is off.       │
  └────────────────────────────────────────────┘
```

Collection and posting are deliberately separate. A poll cycle never publishes
anything; it only produces drafts. That is what makes the rate limits reliable —
the dispatcher simply declines to send and tries again a minute later, so
nothing in the agent ever sleeps while holding a connection open.

---

## Project structure

```
gb agent/
├── README.md
├── requirements.txt
├── vercel.json                Vercel function config (no crons - see below)
├── .env                       your real secrets (gitignored, already created)
├── .env.example                the template to share with others
├── .gitignore / .vercelignore / .gitattributes
│
├── .github/workflows/
│   └── gbilewatch-schedule.yml  drives the poll/dispatch schedule on any plan
│
├── api/                        Vercel serverless entry points
│   ├── _bootstrap.py            shared setup, cron auth, the Postgres guard
│   ├── index.py                 the dashboard (WSGI `app`)
│   └── cron/
│       ├── poll.py               collect -> classify -> draft (never posts)
│       └── dispatch.py           send approved replies (the only one that posts)
│
├── config/                     everything you will actually edit
│   ├── settings.yaml           behaviour: limits, categories, banned claims
│   ├── keywords.yaml           names, misspellings, hashtags, search queries
│   ├── resources.yaml          official links a reply may include (TODOs now)
│   └── targets.yaml            specific posts you hand the agent yourself
│
├── gbilewatch/
│   ├── cli.py                  every command
│   ├── config.py               .env + YAML loading, provider and model choice
│   ├── models.py                Post, Classification, Draft, categories
│   ├── db.py                   schema, dedupe, limits, audit log (SQL only)
│   ├── store.py                 SQLite <-> Postgres dialect adapter
│   ├── matching.py              normalisation, keyword matching, similarity
│   ├── filters.py                the filter stage
│   ├── claude_client.py         Anthropic SDK wrapper (Azure or first-party)
│   ├── classifier.py            Claude classification + its prompt
│   ├── drafter.py               Claude drafting + its prompt
│   ├── safety.py                 mechanical checks on every draft
│   ├── limits.py                 reply limits, circuit breaker, auto-post gate
│   ├── pipeline.py               the workflow, and the dispatcher (time-bounded)
│   ├── scheduler.py              APScheduler wiring, for running locally
│   ├── platforms/
│   │   ├── base.py                the connector interface
│   │   ├── youtube.py             Data API v3, quota accounting, DB-backed OAuth
│   │   ├── x_twitter.py           API v2 recent search + reply
│   │   └── facebook.py            Graph API: own posts, /tagged, watched pages
│   └── review/
│       └── dashboard.py           the approval dashboard
│
├── scripts/
│   └── youtube_auth.py         one-time OAuth, so the agent can post as you
│
├── tests/                      89 tests; run against SQLite by default,
│                                against real Postgres with --pg-url
└── data/                       the local SQLite database lives here (gitignored)
```

---

## Setup

### 1. Install

```bash
cd "C:\Users\LENOVO\OneDrive\Documents\gb agent"
python -m pip install -r requirements.txt
```

### 2. Set the dashboard token

Open `.env` and replace the placeholder:

```ini
DASHBOARD_TOKEN=some-long-random-string-you-pick
```

Anyone with this token can approve replies that post publicly, so treat it like
a password.

### 3. Get a YouTube API key (reading)

1. Go to <https://console.cloud.google.com/>, create a project.
2. **APIs & Services → Library →** enable **YouTube Data API v3**.
3. **APIs & Services → Credentials → Create credentials → API key.**
4. Put it in `.env` as `YOUTUBE_API_KEY=...`.

Also add the ministry's own channel id, which starts with `UC`:

```ini
YOUTUBE_MINISTRY_CHANNEL_ID=UCxxxxxxxxxxxxxxxxxxxxxx
```

The agent uses it to sweep comments on the ministry's own videos, and to make
sure it never replies to itself.

### 4. Authorise posting (writing)

Reading needs only the API key. Posting a comment needs OAuth, so YouTube knows
the reply comes from the ministry's channel.

1. In the same project: **Credentials → Create credentials → OAuth client ID**,
   application type **Desktop app**.
2. Download the JSON, save it to `secrets/client_secret_youtube.json`.
3. On the **OAuth consent screen**, add the ministry's Google account as a test
   user (or publish the app).
4. Run:

```bash
python scripts/youtube_auth.py
```

Sign in **as the ministry channel**, not your personal account. The refresh
token is written to `secrets/token_youtube.json` and reused from then on.

### 5. Check everything

```bash
python -m gbilewatch doctor
```

This prints the provider, makes one tiny live Claude call, checks the YouTube
credentials, shows your quota, and lists anything still missing. Use
`--skip-api` to check config without spending a token.

---

## Running it

Start here. Dry-run is on by default, so you can watch it work with no risk:

```bash
python -m gbilewatch once            # one poll, then exit
python -m gbilewatch queue           # see what it drafted
```

When you are happy, run the agent and the dashboard together:

```bash
python -m gbilewatch run --with-dashboard
```

Then open <http://127.0.0.1:8713>, sign in with your name and the dashboard
token, and work through the queue. Your name is recorded against every reply you
approve.

### Going live

Replies are logged but not sent while dry-run is on. The dashboard shows an
orange banner the whole time it is. When you are ready:

```ini
GBILEWATCH_DRY_RUN=false
```

Restart the agent. I would leave it in dry-run for at least a day first, read
twenty or thirty drafts, and adjust the tone in `config/settings.yaml` before
anything reaches the public.

### Commands

| Command | What it does |
|---|---|
| `doctor` | Check config, credentials and platform access |
| `run` | Start the polling agent |
| `run --with-dashboard` | Agent and dashboard in one process |
| `once [--platform youtube]` | One poll cycle, then exit |
| `dashboard` | Dashboard only (if the agent runs elsewhere) |
| `dispatch` | Send one approved reply per platform, now |
| `queue` | List drafts awaiting review, in the terminal |
| `approve <id> --as "Your Name"` | Approve without the dashboard |
| `reject <id> --as "Your Name"` | Reject without the dashboard |
| `stats` | Replies sent, quota, categories, auto-post gate |
| `log` | The audit log: every action, with approver |
| `resume --platform youtube` | Clear a halted platform after you have checked it |
| `block list` / `block add` | The do-not-engage list |
| `target add "<url>"` | Watch one specific post or video |
| `test-draft "some text"` | Classify and draft one made-up post, storing nothing |

`test-draft` is the quickest way to tune tone. It costs a fraction of a cent and
touches neither the database nor any platform:

```bash
python -m gbilewatch test-draft "Bro Gbile's message on brokenness broke me. Thank you sir."
```

---

## The posts you hand it yourself

You mentioned you have specific posts you want commented on. Add them directly
and the agent watches those alongside its keyword search:

```bash
python -m gbilewatch target add "https://www.youtube.com/watch?v=VIDEO_ID" --note "sermon clip"
python -m gbilewatch target list
python -m gbilewatch target remove youtube:VIDEO_ID
```

Paste an ordinary YouTube, X or Facebook URL and it works out the platform and
id. Comments on a target still go through the full pipeline — filtered,
classified, drafted, and waiting for your approval — and all the same limits
apply. Targeting a post skips only the keyword check, since you choosing it
already establishes that it is relevant.

---

## Reviewing

The dashboard shows, for each draft: the platform and post type, the category
and confidence, who wrote it, when, a link to the original, the full text of
what they said, and the proposed reply in an editable box.

- **Approve** queues it. The dispatcher sends it within about a minute, subject
  to the spacing rule.
- **Edit then approve** is encouraged. Edits are tracked, and a high edit rate
  is what keeps auto-posting locked (see below).
- **Reject** discards it and nothing is sent.

Edited replies are re-checked. You can reword freely, but you cannot introduce a
banned claim or an unapproved link — the same rules apply to a human's wording
as to Claude's.

Drafts not reviewed within 36 hours expire on their own, because by then the
post is stale and a reply would look odd.

---

## Turning on auto-posting

Off by design. Four separate conditions must all hold, and the shipped config
fails the first two:

1. `autopost.enabled: true` in `config/settings.yaml`
2. today is on or after `autopost.not_before`
3. the quality gate passes — by default 60+ human decisions in the last 14 days,
   at least 90% approved and no more than 25% edited
4. the category is in `autopost.categories` and confidence clears
   `autopost.min_confidence`

Check where you stand any time:

```bash
python -m gbilewatch stats
```

After about two weeks of real reviewing, set `enabled: true` and move
`not_before` to today's date. Only thank-yous to testimonies and sermon shares
can ever auto-post.

**Criticism and questions can never auto-post**, whatever the config says. That
is enforced in code (`NEVER_AUTOPOST` in `models.py`), not configuration, so a
later edit to the YAML cannot loosen it by accident. That matches the decision
you made when I asked: criticism always gets a draft, and always waits for a
person.

---

## The limits

From `config/settings.yaml`, all enforced in `limits.py` and checked twice —
once when the draft is made, once immediately before sending:

- 20 replies per platform per rolling 24 hours
- at least 180 seconds between replies on a platform
- never more than one reply per post
- never more than one reply per author per day
- YouTube quota budget of 9,000 of the 10,000 daily units, with 1,500 held back
  so a burst of searches can never leave the agent unable to reply

**Stopping on trouble.** Any 401, 403 or 429 halts that platform immediately and
needs a human: `python -m gbilewatch resume --platform youtube`. Three softer
errors in a row trigger a one-hour cooldown that clears itself. A halted
platform is not polled and sends nothing, and the dashboard shows a red banner
saying why.

**Do not engage.** If someone asks us to stop — matched by the patterns in
`stop_requests`, and separately by the classifier — their account goes on a
permanent list, any queued draft for them is withdrawn, and they are never
replied to again. You can also add someone by hand from the dashboard or with
`gbilewatch block add`.

---

## What the replies may and may not say

Claude is instructed to write warmly, in one or two sentences, responding to what
the person actually said, never preachy, and never as Bro Gbile himself. But
instruction is not enforcement, so every draft is also checked mechanically in
`safety.py` before a human ever sees it. A draft is **discarded** if it:

- claims healing, a miracle, a cure, prophecy or any guaranteed outcome
- asks for money, a seed, a donation, bank details or a DM
- contains any link that is not a `ready: true` entry in `config/resources.yaml`
- runs over two sentences or 400 characters
- writes in Bro Gbile's own first-person voice
- is more than 72% similar to any reply sent in the last 60 days

That last rule is what stops the account looking like a bot. The drafter also
sees the last dozen replies and is told not to reuse their wording, and when a
draft is rejected it gets one retry with the reason fed back.

Softer words — "anointing", "deliverance", "breakthrough", "favour" — are allowed
but flagged on the dashboard so you look closer.

Edit `claims.banned_patterns` in `config/settings.yaml` to add your own.

### Links

`config/resources.yaml` ships with `ready: false` and `TODO-` URLs, which means
**replies currently contain no links at all**. Nothing can post a TODO URL. When
you have the real ones, fill them in and set `ready: true`. Even then a link is
added only when the classifier judges it genuinely answers the question, never
on a reply to criticism, and in at most a third of replies.

---

## Keywords

`config/keywords.yaml`, re-read at the start of every poll cycle — edit it on a
running agent and the next poll picks it up.

Matching is accent, case and punctuation insensitive, and folds Cyrillic
lookalike characters, so `Gbilе Akanni` pasted from elsewhere still matches.

Three tiers:

- **primary / variants** — "Gbile Akanni", "Bro Gbile", "Peace House", plus
  misspellings like "Gbille Akani". Any one of these is enough.
- **hashtags** — `#GbileAkanni`, `#PeaceHouse`, and so on.
- **weak + context** — "Gbile" and "Akanni" alone are ordinary Nigerian names, so
  they only match alongside a context word like "sermon", "Gboko" or
  "discipleship". Without this, "my brother Gbile is coming home" would be pulled
  in on every poll.

Deliberately, keyword matching is broad and the classifier is the precise filter.
A post that matches a keyword but is not about the ministry comes back
`unrelated` and is logged and ignored. I tested this against your actual
keywords: "my brother Gbile is coming home this weekend" is classified
`unrelated` with 0.95 confidence and no reply is drafted.

---

## Adding X and Facebook

Both connectors are complete but disabled, as you asked. Fill in the credentials
in `.env`, then set `enabled: true` under that platform in
`config/settings.yaml`.

**X.** Needs a paid API tier — recent search is not on the free tier. Reading uses
the app-only bearer token; posting uses OAuth 1.0a user context, which is four
values from the developer portal and no refresh loop. Volume caps belong to your
tier; the connector honours the `x-rate-limit-*` headers and halts on 429 rather
than retrying into a ban.

**Facebook.** There is no public-post search and has not been since the Public
Feed API was retired, so "find every Facebook mention" is not possible through
any compliant route. The connector reads what the Page is actually entitled to:
the ministry Page's own posts and their comments, content that tags or mentions
the Page via `/{page-id}/tagged`, and any Pages or Groups you list in
`FACEBOOK_WATCH_PAGE_IDS` / `FACEBOOK_WATCH_GROUP_IDS` that the Page has access
to. The Page token needs `pages_read_engagement`, `pages_manage_engagement` for
writing, and `pages_read_user_content` for `/tagged`.

---

## Known limits

Things worth knowing before you trust it:

**Detecting minors is a heuristic, not a fact.** No platform API exposes a user's
age. The filter catches self-declared ages, school years, "JSS 2", "teenager" and
similar in the post text or display name — and the classifier flags what it
thinks reads like a child. A 15-year-old who writes like an adult will not be
caught by either. Anything flagged is skipped and can never auto-post, but do not
read this as a guarantee.

**Spam and bot detection is heuristic too.** It is tuned to drop obvious promo
accounts and link spam. It will occasionally drop a real person who writes in all
caps with five hashtags. Every drop is logged with its reason, so you can see
what you are missing in `gbilewatch log` and loosen `filters.spam` if it is too
aggressive.

**YouTube search is the expensive part.** Each `search.list` call costs 100 of
your 10,000 daily units; reading comments costs 1 and posting a reply costs 50.
That is why `keywords.yaml` has only three search queries. Adding many more will
exhaust the quota before the day is out. The agent tracks spend in the database
and stops searching before it can starve replies.

**Posts need a timestamp.** Anything the API returns without a publish date is
dropped, because the 48-hour rule cannot be applied to it.

**The dashboard has no TLS.** It binds to `127.0.0.1` by default, which is right
for one machine. If you expose it, put it behind a reverse proxy with HTTPS — the
token travels in a form post.

**Classification is good but not perfect.** On the seven live test cases I ran
through your Azure deployment it was correct on all seven, including the
hate-versus-legitimate-debate distinction. It will still be wrong sometimes,
which is the reason the human review step exists.

---

## Tests

```bash
python -m pytest tests/ -q
```

89 tests, no network and no API key needed — Claude and the platform connectors
are both stubbed. They cover keyword matching, every filter rule, the safety
checks, all four reply limits, the circuit breaker, the auto-post gate, the full
pipeline end to end, the dashboard's approve/reject/edit flows, and the
SQLite/Postgres storage adapter.

Run the same suite against real Postgres (what production actually uses) with:

```bash
python -m pytest tests/ -q --pg-url "postgresql://user:pass@host/db"
```

Each test gets its own schema, dropped afterwards, so nothing collides and
nothing lingers. A local Docker Postgres works fine for this:

```bash
docker run -d -e POSTGRES_PASSWORD=x -p 5432:5432 postgres:16-alpine
python -m pytest tests/ -q --pg-url "postgresql://postgres:x@localhost:5432/postgres"
```

The ones worth knowing about:

- `test_autopost_off_by_default` — the shipped config cannot auto-post
- `test_criticism_never_autoposts_even_if_configured` — the code-level refusal
  holds even when the YAML says otherwise
- `test_approval_then_dispatch_posts_exactly_one_reply` — no double-posting
- `test_stop_request_blocks_the_author_permanently`
- `test_an_edited_reply_is_still_safety_checked` — a human cannot paste in a
  banned claim

---

## Deploying to Vercel

GbileWatch runs on Vercel as three small functions:

- `api/index.py` — the review dashboard (a plain Flask WSGI app)
- `api/cron/poll.py` — collect, filter, classify, draft (never posts)
- `api/cron/dispatch.py` — send approved replies (the only code path that publishes)

### Why this needed real changes, not just a config file

Three things about serverless hosting don't fit the original design, and I
changed the code rather than paper over it:

1. **No long-running process.** `scheduler.py`'s `BlockingScheduler` doesn't
   exist on Vercel. The cron functions call `Pipeline.run_cycle()` and
   `Dispatcher.dispatch_all()` directly instead — the same methods `gbilewatch
   run` uses locally.
2. **Ephemeral filesystem.** SQLite lives on local disk, and Vercel gives each
   invocation a fresh one. The dedupe index, the 20/day counter, the
   do-not-engage list — all of it would reset constantly, which is exactly how
   an agent re-replies to the same post and blows past its limits. `db.py` now
   talks to either SQLite or Postgres through `store.py`'s dialect adapter —
   same SQL, same method names, nothing above that line changed. **Set
   `DATABASE_URL` and the agent will refuse to start on Vercel without it**
   (`api/_bootstrap.py`'s `require_persistent_storage`) rather than quietly
   running with limits that don't hold.
3. **Function timeouts.** A poll cycle that classifies and drafts fifty posts
   can run for a while — each Claude call is a few seconds. `run_cycle()` now
   takes a `time_budget` and stops cleanly before the deadline, leaving
   anything unfinished in the database in state `new`. The next invocation
   drains that backlog first, oldest post first, so bounding the work delays a
   reply but never drops one.

I ran the full test suite against a real Postgres container (not just SQLite)
to check this, including the pipeline, the dispatcher and the dashboard end to
end — 89 tests pass against both backends. `tests/conftest.py --pg-url` runs
the whole suite against any Postgres URL you give it; a local Docker one works
fine (`docker run -e POSTGRES_PASSWORD=x -p 5432:5432 postgres:16-alpine`).

### Setup

**1. A Postgres database.** [Neon](https://neon.tech) and
[Supabase](https://supabase.com) both have a free tier that's plenty for this.
Create a database, copy its connection string.

**2. Deploy:**

```bash
npm i -g vercel      # if you don't have it
vercel link          # connect this folder to a Vercel project
vercel env add DATABASE_URL           production   # paste the Postgres URL
vercel env add CRON_SECRET            production   # a random 32+ char string
vercel env add DASHBOARD_TOKEN        production
vercel env add AZURE_CLAUDE_API_KEY   production   # or ANTHROPIC_API_KEY
vercel env add AZURE_CLAUDE_ENDPOINT  production
vercel env add AZURE_CLAUDE_DEPLOYMENT production
vercel env add YOUTUBE_API_KEY        production
vercel env add YOUTUBE_MINISTRY_CHANNEL_ID production
vercel --prod
```

Add every other variable from `.env.example` the same way (`FACEBOOK_*`,
`X_*`, if you turn those platforms on). `CRON_SECRET` is what the two cron
endpoints check before doing anything — without it they refuse every request.

**3. The YouTube OAuth token.** Run `scripts/youtube_auth.py` locally (it needs
a browser to sign in as the ministry channel), then push the result into the
same Postgres database the deployment uses:

```bash
DATABASE_URL="<your Postgres URL>" python -m gbilewatch youtube-token push
```

The deployed agent reads the token from the database and refreshes it there
when it expires — it never needs to write to Vercel's filesystem.

**4. The schedule.** This is the one genuinely plan-sensitive part.

> **Vercel's Hobby plan restricts Cron Jobs to once per day** — an entry like
> `*/15 * * * *` in `vercel.json` fails the deployment outright, not just at
> runtime. (Confirmed against Vercel's current docs while building this; it
> was not in my training data.) I don't know which plan you're on, so
> `vercel.json` ships with **no `crons` key at all** — it can't break your
> deployment either way.

Two ways to drive the schedule, pick one:

- **Any plan — GitHub Actions (shipped, default).**
  `.github/workflows/gbilewatch-schedule.yml` calls the two endpoints every 15
  and 5 minutes using a plain authenticated HTTP request — Vercel's cron
  restriction doesn't apply because Vercel isn't the one triggering it. Add
  two repository secrets and it works immediately:

  ```
  Settings → Secrets and variables → Actions → New repository secret
    GBILEWATCH_BASE_URL   = https://<your-project>.vercel.app
    CRON_SECRET            = the same value you set in Vercel
  ```

- **Pro plan or above — Vercel's native Cron Jobs.** Disable the GitHub
  Actions workflow (or just delete the file) and add this to `vercel.json`:

  ```json
  "crons": [
    { "path": "/api/cron/poll", "schedule": "*/15 * * * *" },
    { "path": "/api/cron/dispatch", "schedule": "*/3 * * * *" }
  ]
  ```

  Vercel sends `Authorization: Bearer <CRON_SECRET>` automatically when that
  project env var is set — no extra code needed on top of what's already in
  `api/cron/`.

Either way, the pacing the brief actually depends on — the 3-minute gap
between replies, the 20/day cap — is enforced fresh inside the function on
every call, checked against Postgres, not by the schedule's cadence. A trigger
arriving early, late, or twice (GitHub Actions and Vercel Cron both say this
can happen) simply finds nothing to do and returns.

### After deploying

```bash
curl -X POST https://<your-project>.vercel.app/api/cron/poll \
  -H "Authorization: Bearer <CRON_SECRET>"
```

should return JSON with `"ok": true`. Then open
`https://<your-project>.vercel.app/` and sign in with the dashboard token to
see the dashboard live.

### What did not change

The `python -m gbilewatch run` path on your own machine still works exactly as
before, against the same SQLite file as always — `store.py` only takes the
Postgres branch when it's handed a Postgres URL. You can develop locally
against SQLite and deploy to Postgres with zero code changes, just the env var.

---

## Playing by the rules

- Official APIs only. No scraping, no browser automation, no reading anything
  the API will not hand over.
- One account per platform, the ministry's real one, identified as such. The
  signature `- Peace House team` is appended to every reply; change it in
  `config/settings.yaml` under `identity.signature`.
- Replies are never the same text twice, never bulk, and capped well below any
  platform's limits.
- Every action is logged with its post URL, reply text, timestamp and approver,
  so there is always an answer to "why did the ministry account say that".
- The agent stops rather than pushing through a warning or an error.

The thing this project cannot give you is a guarantee about how a platform reads
automated replying. YouTube can act against an account for comment spam, and the
judgement is theirs, not yours or mine. The limits here are set conservatively
for that reason, and the human approval step is the best protection you have —
which is why I would keep it in place well beyond two weeks.

# PingMe — System Architecture

Dec 12, 2026 · @Shlok · Updated Dec 15, 2026 to match `docs/plans/2026-12-15-001-feat-pingme-v1-plan.md` and the v1 implementation

## System Overview

PingMe is an AI-powered academic agent that scrapes a student's Moodle LMS, receives relevant UPEI email through an Outlook redirect rule, stores the data locally with a full change history, and delivers intelligent briefings on a schedule. The system is built for one user (you) and runs on a local machine or Raspberry Pi.

UPEI requires Microsoft MFA on every fresh login session. PingMe therefore never logs in unattended: it reuses a saved Moodle browser session and asks you for a one-tap MFA approval when it expires. Outlook is never scraped — a filtered Outlook rule redirects mail from your professors and allowlisted senders to a dedicated PingMe Gmail inbox, keeping the original sender.

The architecture follows five layers, each with a single responsibility:

1. **Data Sources** — Moodle LMS (pages plus the no-login calendar `.ics` feed) and the PingMe Gmail inbox (fed by the UPEI Outlook redirect rule)
2. **Ingestion** — A Playwright engine scraping Moodle inside a saved session (using Moodle's own page data requests where possible, rendered pages otherwise), an ICS reader, and a Gmail reader. A session manager detects Moodle session expiry and triggers the human re-login flow.
3. **Storage** — SQLite with a change history: every new, modified, or removed item is recorded with its previous and new values
4. **Intelligence** — LLM-powered layer that writes briefings, extracts grade weights for your confirmation, ranks tasks by urgency and grade impact, detects deadline clusters, and answers chat questions by calling structured query tools
5. **Delivery** — Email (SMTP via Gmail) in v1; a React PWA with push notifications in v2

The pipeline from scrape to finished briefing runs in under two minutes. Scraping takes roughly 40–60 seconds across both sources, and LLM summarization adds a few seconds per call.

## Component Diagram

```mermaid
flowchart TB
  M[Moodle pages - saved session] --> E[Playwright engine]
  ICS[Moodle calendar .ics - no login] --> IR[ICS reader]
  OL[UPEI Outlook] -->|filtered redirect rule| G[PingMe Gmail inbox]
  G --> GR[Gmail reader]
  E --> SM{Session valid?}
  SM -->|no| RL[Notify user + visible-browser MFA re-login]
  RL --> E
  SM -->|yes| P[Moodle parser]
  P --> CD[Change detector]
  IR --> CD
  GR --> CD
  P --> SL[Sender list for the Outlook rule]
  CD --> DB[(SQLite: items + change history)]
  DB --> SUM[Brief builder + LLM]
  DB --> CHAT[CLI chat agent + query tools]
  DB --> GW[Grade weight extractor + user confirmation]
  GW --> DB
  SUM --> MAIL[Email delivery]
```

Moodle is scraped by the Playwright engine inside a saved session; the `.ics` feed and the Gmail inbox are read without any UPEI login. The change detector compares each scrape with the database and writes every change to the history. Briefs, chat, and grade-weight ranking all read from that store.

## Data Flow

The pipeline runs in three phases: **ingest**, **process**, and **deliver**, plus three human-in-the-loop flows: **re-login**, **sender-list setup**, and **grade-weight setup**.

### Phase 1 — Ingest (on a configurable interval)

1. APScheduler fires the ingestion job.
2. The ICS reader downloads the Moodle calendar feed. This step needs no login and always runs.
3. The Gmail reader fetches new mail from the PingMe Gmail inbox: original sender, subject, received time, and body. This needs no UPEI login and always runs.
4. The session manager loads the saved Moodle browser state and checks it is still logged in. If it is not, Moodle is marked **expired**, the user is notified, and the Moodle scrape is skipped (see Re-login flow).
5. The Moodle parser reads enrolled courses, assignments (name, due date, submission status), announcements, calendar events, and each course's teachers. It uses Moodle's own page data requests where they exist and parses the rendered HTML otherwise.

### Phase 2 — Process

6. Each scraped item is compared with the database by `(source, item_id)`.
7. The change detector labels every item **new**, **modified**, **removed**, or **unchanged**, and writes one history row per changed field with the old and new value.
8. Noise-only differences (relative timestamps, cosmetic page differences) are stored but not recorded as changes.
9. Emails are tagged with a course when the sender is one of that course's teachers, or with the allowlist label otherwise.

### Phase 3 — Deliver

10. At 7:00 AM daily and Sunday 7:00 PM (`America/Halifax`), the brief builder gathers items in the brief's window and all changes since **that brief type's** last delivery.
11. It ranks items by grade weight and time to deadline, adds crunch warnings and stale-source notes, and asks the LLM for the written summary.
12. **v1**: The briefing is rendered as an HTML email and sent via SMTP through a dedicated Gmail account.
13. **v2**: The briefing is pushed to the React PWA and shown on the week-at-a-glance dashboard.

A brief is always sent on schedule, even when every ingestion run since the last brief failed.

### Re-login flow (when the Moodle session expires)

1. A scrape finds the Moodle session invalid and marks Moodle expired.
2. PingMe emails the user once: "Moodle session expired — run `python -m pingme relogin`."
3. The user runs the command; a visible (non-headless) browser opens at the Moodle login page.
4. The user signs in and approves the MFA prompt.
5. PingMe saves the new browser state and marks Moodle valid. The next scrape resumes normally.

Until then, Moodle keeps its last-known data, the `.ics` feed keeps due dates current, and every brief says "Moodle stale since 2:00 AM".

### Sender-list setup (each semester)

1. At semester start, the user runs `python -m pingme senders`.
2. PingMe prints the teacher email addresses it found in Moodle plus the allowlist.
3. The user pastes them into the UPEI Outlook rule: **From** any of these addresses → **Redirect to** the PingMe Gmail.
4. Whenever a scrape finds a Moodle teacher address that was not in the last printed list (for example a new TA), PingMe warns the user to add it to the rule.

Senders missing from the rule never reach PingMe; this flow keeps that gap small.

### Grade-weight setup (once per semester)

1. The user runs the import command at semester start.
2. Playwright downloads each course outline (PDF or DOCX); the text is extracted.
3. The LLM proposes a grade breakdown and a weight for each Moodle assignment (e.g. "Assignments (4) — 20%" becomes 5% each for A1–A4).
4. The CLI shows the proposal; the user confirms or corrects it.
5. Only confirmed weights are used for ranking. Courses without confirmed weights are ranked by urgency alone.

## Component Details

### Playwright Scraping Engine

A Playwright instance scrapes Moodle. It never automates the login form or MFA. The saved browser state (cookies and local storage) is created by the re-login command.

The **Moodle parser** (`pingme/sources/moodle_parser.py`) calls Moodle's own AJAX service from inside the logged-in page (`core_course_get_enrolled_courses_by_timeline_classification` for courses, `core_calendar_get_action_events_by_timesort` for upcoming deadlines and their event ids) and parses server-rendered pages with CSS selectors kept in `selectors.yaml` (BeautifulSoup): the assignment index (`mod/assign/index.php`) for every assignment's due date and submission status, the Announcements forum, and the participants page for teachers. A refused AJAX call falls back to page parsing; a selector that matches nothing raises an error naming its key. It returns `ScrapedItem` objects, the teacher list per course, and a `complete` flag that is true only when every course parsed.

Only items that a complete scrape re-reads from a full listing (assignments from the index page, announcements) can be marked removed. Quizzes and other action-event-only items drop out of Moodle's upcoming list once done, so their absence is not treated as removal.

### Gmail Reader

Reads new messages from the PingMe Gmail inbox over IMAP with the same app password used for sending, behind a `MailSource` interface so an OAuth reader can replace it in one module. The mailbox is opened read-only and read incrementally: the cursor (`UIDVALIDITY:last UID`) is stored in `source_status.cursor` and advances only after the batch is stored. Because the Outlook rule uses **Redirect**, the From field is the original sender. Each message becomes a `ScrapedItem` with `item_type = 'email'` and the `Message-ID` as `item_id`, so a message is never stored twice. Mail sent by the PingMe address itself is skipped.

### Session Manager

Tracks one state per source: `valid`, `expired`, or `failing`. Only Moodle can become `expired` (a load that lands on a Microsoft or Moodle login page); any source becomes `failing` after three consecutive non-auth errors and returns to `valid` on the next success. It records the last successful run per source, sends the expiry notification once per expiry (retrying next cycle if sending failed), and provides the `relogin` command that opens a visible browser and saves the new state. While expired, Moodle is not scraped, unless the session file is newer than the expiry (a session copied in from another machine).

### Sender List

Builds the address list for the Outlook redirect rule from `course_teachers` plus `sender_allowlist`, prints it on request, remembers the last printed version, and warns when Moodle shows a teacher address not in that version.

### ICS Reader

Downloads the Moodle calendar export URL every scrape cycle. It needs no session, so due dates and deadline moves stay current even when every login has expired. Each event stores its Moodle event id as `link_key`; briefs and chat merge a `.ics` row with the Moodle row sharing that key (or, failing that, the same course and title), preferring Moodle's fields unless Moodle is stale. Error messages never include the feed URL, which embeds a private token.

The setup wizard fills in this URL itself (`pingme/sources/calendar_export.py`): with the saved session it opens `calendar/export.php`, picks *All* events and *Recent and upcoming*, presses **Get calendar URL**, and reads the `export_execute.php` address from the reply. Only an address on the configured Moodle host with a user id and token is accepted, and it goes straight into the keychain. Pasting the address is the fallback.

### Change Detector

Compares every `ScrapedItem` with the stored row keyed on `source + item_id`:

- **new** — no row exists; the item is inserted and a history row records its creation.
- **modified** — a meaningful field (`due_date`, `title`, `status`) differs; the row is updated and one history row per changed field stores the old and new value.
- **removed** — an assignment or event previously seen is missing from a complete Moodle scrape; the row is marked removed. Emails are never marked removed.
- **unchanged** — nothing meaningful changed.

Changes are never "cleared". Each brief type remembers when it last delivered and reads the history since then, so the daily and weekly briefs never interfere with each other.

### Brief Builder (LLM Summarizer)

Builds a `Briefing` from the store, not from a queue:

- **Daily** — due today and tomorrow; changes since the last daily; relevant overnight emails summarized and tagged by course; crunch warnings; stale-source notes.
- **Weekly** — everything due in the next 7 days ranked by urgency and grade weight; calendar events for the week; changes since the last weekly; crunch warnings.

Deadline changes render as "A3 moved from Fri to Wed" (with dates when more than 6 days apart). A change seen by both Moodle and the `.ics` feed appears once. **Crunch warnings** slide a 48-hour window across the next 10 days and flag windows with 3 or more open items, or at least two items totalling 15% or more of confirmed weight; overlapping windows merge into one warning. All thresholds are configurable. The first ingestion of a source is not reported as a flood of "new" items.

The brief is assembled deterministically. The LLM writes only the summary paragraph and one-line email summaries, returned as JSON matching a schema (`output_config.format`); if the call fails or times out, the brief still sends with "AI summary unavailable". Without a Claude key the brief has no summary paragraph at all. `assemble_brief` builds everything except the summary; the desktop Today and This week screens show it live and ask for the summary separately, reusing it until the facts given to Claude change. Only redirected emails (teachers and allowlisted senders) exist in the store, so only those can reach the LLM.

### Chat Agent

A CLI chat where the LLM answers by calling structured query tools over SQLite, then cites the items it used:

- `assignments(range, start, end, course, include_done, include_events)` — named ranges (`today`, `this_week`, `next_month`, ...) in local time, weeks Monday to Sunday
- `emails(days_back, sender, course)`
- `changes(days_back, course)`
- `workload(range, group_by)` — counts and confirmed weight per week or day, plus the heaviest period
- `search(query)` — SQLite FTS5 full-text search; every word is quoted before matching

Each tool returns compact rows with item ids; answers cite them as `[#12]`. The loop is capped at 5 tool rounds. `chat --redact` keeps email bodies out of tool results. Target latency: under 5 seconds per answer (Claude Haiku 5.5 at low effort).

### Grade Weight Extractor

Once per semester (`python -m pingme grades import`), finds outline files on each course page (names containing outline, syllabus, or course information; the user picks when there are several), extracts text (pypdf for PDFs, python-docx for Word files), and asks the LLM for the components `{name, weight, type, count}` plus which component each Moodle assignment belongs to. Per-assignment shares are computed in code, so "Assignments (4) — 20%" always gives 5% each. Components must sum to between 95% and 105%; otherwise the user must edit before saving. Nothing is used for ranking until the user confirms it, and re-importing replaces that course's rows for the semester.

### Delivery Module

**v1 — Email (SMTP/Gmail)**: The PingMe Gmail account sends briefings via `smtplib` with an app password, rendered with Jinja2. Two scheduled sends: daily at 7:00 AM and weekly on Sunday at 7:00 PM, both `America/Halifax`. The same channel sends session-expiry and new-teacher notifications. Briefings go to `BRIEFING_RECIPIENT`, so they do not land in the inbox the Gmail reader ingests.

**v2 — PWA + Push**: A React frontend served by FastAPI, installable on a phone, with Web Push replacing email, a week-at-a-glance dashboard, and a chat interface.

## Database Schema

SQLite stores everything in a single `.db` file.

### `scraped_items`

Current state of every assignment, announcement, email, and calendar event.

| Column | Type | Notes |
| --- | --- | --- |
| `id` | INTEGER PRIMARY KEY | Auto-increment |
| `source` | TEXT NOT NULL | `moodle`, `moodle_ics`, or `gmail` |
| `item_type` | TEXT NOT NULL | `assignment`, `announcement`, `email`, `calendar_event` |
| `item_id` | TEXT NOT NULL | Source-specific unique ID (`assign:<cmid>`, `.ics` UID, email `Message-ID`) |
| `link_key` | TEXT | Moodle event id, shared by a `moodle` row and its `moodle_ics` twin |
| `course` | TEXT | Course name; set for emails when the sender is a course teacher |
| `title` | TEXT NOT NULL | Assignment name, email subject, event title |
| `body` | TEXT | Full body or preview |
| `sender` | TEXT | Original email sender address (emails only) |
| `due_date` | TEXT | ISO 8601 datetime with timezone |
| `status` | TEXT | `pending`, `submitted`, `graded` (NULL for emails) |
| `metadata` | TEXT | JSON blob for source-specific extras (not compared for changes) |
| `first_seen_at` | TEXT NOT NULL | When this item was first scraped |
| `last_seen_at` | TEXT NOT NULL | When this item last appeared in a scrape |
| `removed_at` | TEXT | Set when the item disappears from a complete scrape |

Unique constraint on `(source, item_id)`.

### `item_changes`

The change history. One row per changed field.

| Column | Type | Notes |
| --- | --- | --- |
| `id` | INTEGER PRIMARY KEY | Auto-increment |
| `item_id` | INTEGER NOT NULL | References `scraped_items.id` |
| `change_type` | TEXT NOT NULL | `new`, `modified`, `removed` |
| `field` | TEXT | `due_date`, `title`, or `status` (NULL for new/removed) |
| `old_value` | TEXT | Previous value |
| `new_value` | TEXT | New value |
| `detected_at` | TEXT NOT NULL | When the scrape detected the change |

### `course_teachers`

Teachers per course, scraped from Moodle. Used to build the Outlook rule's sender list and tag emails by course.

| Column | Type | Notes |
| --- | --- | --- |
| `course` | TEXT NOT NULL | Course name |
| `name` | TEXT NOT NULL | Teacher's display name |
| `email` | TEXT | Teacher's email address, when shown |
| `in_rule_list` | INTEGER | 1 if included in the last printed sender list |
| `first_seen_at` | TEXT NOT NULL | When the teacher first appeared |
| `warned_at` | TEXT | When the new-teacher notification was sent |

Unique on `(course, name)`.

### `sender_allowlist`

Extra relevant senders maintained by the user (co-op office, registrar, clubs).

| Column | Type | Notes |
| --- | --- | --- |
| `pattern` | TEXT NOT NULL | Email address or domain |
| `label` | TEXT | e.g. `co-op office` |

### `grade_weights`

One row per graded component, per course.

| Column | Type | Notes |
| --- | --- | --- |
| `id` | INTEGER PRIMARY KEY | Auto-increment |
| `course` | TEXT NOT NULL | Course name |
| `component` | TEXT NOT NULL | e.g. `Assignments`, `Midterm Exam` |
| `weight` | REAL NOT NULL | Decimal (0.20 for 20%) |
| `type` | TEXT | `exam`, `assignment`, `quiz`, `project`, `participation` |
| `semester` | TEXT NOT NULL | e.g. `2026-fall` |
| `confirmed_at` | TEXT | NULL until the user confirms |

### `assignment_weights`

Maps each Moodle assignment to its share of a component.

| Column | Type | Notes |
| --- | --- | --- |
| `item_id` | INTEGER NOT NULL | References `scraped_items.id` |
| `grade_weight_id` | INTEGER NOT NULL | References `grade_weights.id` |
| `weight` | REAL NOT NULL | This assignment's share (e.g. 0.05) |
| `confirmed_at` | TEXT | NULL until the user confirms |

### `briefings`

Generated briefings. The latest delivered row per type marks where that type's "changes since" window starts.

| Column | Type | Notes |
| --- | --- | --- |
| `id` | INTEGER PRIMARY KEY | Auto-increment |
| `type` | TEXT NOT NULL | `daily` or `weekly` |
| `content_json` | TEXT NOT NULL | The structured briefing |
| `content_html` | TEXT NOT NULL | Rendered HTML email |
| `changes_since` | TEXT NOT NULL | Start of the change window this brief covered |
| `generated_at` | TEXT NOT NULL | When the briefing was built |
| `delivered_at` | TEXT | When it was sent (NULL if pending) |

### `source_status`

Session state per source.

| Column | Type | Notes |
| --- | --- | --- |
| `source` | TEXT PRIMARY KEY | `moodle`, `moodle_ics`, or `gmail` |
| `state` | TEXT NOT NULL | `valid`, `expired`, `failing` |
| `last_success_at` | TEXT | Last successful scrape |
| `expired_at` | TEXT | When the session was found expired |
| `notified_at` | TEXT | When the user was emailed about it |
| `last_attempt_at` | TEXT | Last ingestion attempt |
| `consecutive_failures` | INTEGER | Non-auth errors in a row; 3 marks the source `failing` |
| `last_error` | TEXT | Last user-readable error (never contains secrets) |
| `cursor` | TEXT | Gmail position, `UIDVALIDITY:last UID` |

### `scrape_log`

Tracks each scrape run for debugging and monitoring.

| Column | Type | Notes |
| --- | --- | --- |
| `id` | INTEGER PRIMARY KEY | Auto-increment |
| `started_at` | TEXT NOT NULL | When the scrape began |
| `finished_at` | TEXT | When it completed (NULL if crashed) |
| `source` | TEXT NOT NULL | `moodle`, `moodle_ics`, or `gmail` |
| `items_found` | INTEGER | Total items scraped |
| `items_new` | INTEGER | Items new |
| `items_modified` | INTEGER | Items modified |
| `items_removed` | INTEGER | Items removed |
| `error` | TEXT | Error message if the scrape failed |

A `scraped_items_fts` FTS5 index over `title`, `body`, and `course` backs the chat agent's `search` tool.

## Scheduling & Orchestration

PingMe uses **APScheduler 3.x** in the same Python process as the scraping engine. Jobs are defined in code with no persistent job store; each uses `coalesce`, `max_instances=1`, and a 3-hour misfire grace, so a brief missed while the machine slept still sends once. All times use the `America/Halifax` timezone, so daylight time is handled automatically.

### Scheduled jobs

| Job | Schedule | What it does |
| --- | --- | --- |
| ICS refresh | Every scrape interval | Downloads the Moodle calendar feed (no login) |
| Moodle scrape | Every scrape interval (default 3 h, configurable) | Scrapes courses, assignments, announcements, teachers |
| Gmail fetch | Every scrape interval | Reads new redirected mail from the PingMe Gmail |
| Daily briefing | 7:00 AM | Builds and delivers the morning brief |
| Weekly briefing | Sunday 7:00 PM | Builds and delivers the weekly brief |

There is no automatic re-authentication job. Moodle session validity is checked at the start of every scrape.

### Orchestration flow

Each scrape job:

1. APScheduler triggers the job.
2. The session manager checks the saved session. If expired, it updates `source_status`, sends the notification once, and stops.
3. The parser returns a list of `ScrapedItem` objects.
4. The change detector updates `scraped_items` and writes `item_changes`.
5. The job logs its results to `scrape_log` and updates `last_success_at`.

Each briefing job:

1. APScheduler triggers the job.
2. The brief builder reads items in the window and `item_changes` since the last delivered brief of the same type.
3. It adds ranking, crunch warnings, and stale-source notes from `source_status`.
4. If the last ingestion is older than 1 hour, a bounded ingestion (5-minute budget) runs first.
5. The LLM writes the summary; the delivery module sends the email, retrying 3 times about 5 minutes apart.
6. The briefing is saved; `delivered_at` is set only when sending succeeded.

### Error handling

- **Expired session** — the user is notified immediately (once per expiry) and the source is marked stale in every brief until re-login.
- **Other scrape failures** (timeout, page structure change) — logged to `scrape_log` and retried next cycle. After three consecutive failures the source is marked `failing` and the user is warned.
- **Briefs** are never blocked by scrape failures. They use whatever data is in SQLite and name each stale source with its last successful scrape time.

## Project Structure

```
pyproject.toml               # Package metadata and dependencies (pip install -e .)
.env.example                 # Secret names; .env is read only in dev mode (PINGME_DEV=1)
config.example.yaml          # Settings sections, as used by settings.json
pingme/
├── __main__.py              # python -m pingme
├── cli.py                   # Thin command line over service.py
├── service.py               # PingMeService: every operation, for the CLI and the desktop app
├── ui/                      # Desktop window: FastAPI on 127.0.0.1 + pywebview, Jinja + htmx
│   ├── server.py            # Routes, per-launch token, Status and Settings screens
│   ├── wizard.py            # First-run setup wizard (shown until setup finishes)
│   ├── tasks.py             # Background runner for slow wizard steps, polled by htmx
│   ├── screens.py           # Today, This week, Chat, item view (brief_builder + chat agent)
│   ├── answers.py           # Chat answers to safe HTML, verified [#id] citations as links
│   ├── forms.py             # Settings fields and form parsing
│   ├── launcher.py          # Free-port uvicorn thread and the native window
│   ├── templates/           # Server-rendered pages and htmx partials
│   └── static/              # style.css, vendored htmx.min.js (0BSD)
├── config.py                # Settings: settings.json, keychain, dev-mode .env/config.yaml
├── paths.py                 # Per-user data folder (platformdirs), --data-dir, dev mode
├── keychain.py              # Secrets in the OS keychain (keyring)
├── migration.py             # One-time import of .env, config.yaml, data/
├── clock.py                 # UTC storage, America/Halifax display, injectable clock
├── logging_setup.py         # Logs with every secret masked
├── ingest.py                # One ingestion cycle, sources isolated
├── sender_list.py           # Outlook rule sender list, email tagging, new-teacher warnings
├── storage/
│   ├── schema.py            # Tables, FTS5 index, PRAGMA user_version migrations
│   ├── database.py          # Connections and shared queries
│   ├── models.py            # ScrapedItem, ItemChange, Briefing, ... dataclasses
│   └── change_detector.py   # New / modified / removed + history
├── sources/
│   ├── errors.py            # SourceError, AuthError, SessionExpiredError, ParseError
│   ├── ics_reader.py        # Moodle calendar feed
│   ├── gmail_reader.py      # Redirected mail over IMAP
│   ├── browser.py           # Playwright with the saved session; interactive re-login
│   ├── session.py           # Source status lifecycle and Moodle session manager
│   ├── moodle_parser.py     # AJAX calls + page parsing
│   ├── calendar_export.py   # Calendar feed address from the signed-in export page
│   ├── outline_fetcher.py   # Outline discovery, download, PDF/DOCX text
│   └── selectors.yaml       # CSS selectors for Moodle pages
├── intelligence/
│   ├── llm.py               # Claude API wrapper (JSON-schema output, chat turns)
│   ├── ranking.py           # Source merging, ranking, crunch detection
│   ├── brief_builder.py     # Daily and weekly briefs
│   ├── grade_weights.py     # Extraction, per-assignment shares, confirmation
│   ├── tools.py             # Structured query tools for chat
│   ├── chat_agent.py        # Tool-calling chat loop
│   └── prompts/             # daily_brief.md, weekly_brief.md, grade_extract.md, chat_system.md
├── delivery/
│   ├── email_sender.py      # SMTP/Gmail send with retries
│   └── templates/           # daily.html, weekly.html, session_expired.html, new_teacher.html
└── scheduler/
    └── jobs.py              # APScheduler job definitions
tests/                       # pytest suite; never contacts UPEI, Gmail, or Claude
data/                        # dev mode only (git-ignored): pingme.db, browser_state/, outlines/, pingme.log
```

Outside dev mode the same files live in `platformdirs.user_data_dir("PingMe")`
(`%LOCALAPPDATA%\PingMe` on Windows), next to `settings.json`:

```
<data folder>/
├── settings.json            # Non-secret settings and the two email addresses
├── pingme.db
├── browser_state/moodle.json
├── outlines/
├── captures/
└── pingme.log
```

## Security & Credentials

PingMe handles a university session, redirected email content, a Gmail app password, and an LLM API key. None of these are ever committed to version control.

### Credential storage

The three credentials (`MOODLE_ICS_URL`, `GMAIL_APP_PASSWORD`, `LLM_API_KEY`) live in the OS keychain via `keyring`, under service `PingMe`. The two addresses live in `settings.json` in the data folder. Environment variables override both, and in dev mode (`PINGME_DEV=1`) a git-ignored `.env` is read as well. The first run outside dev mode copies an existing `.env`, `config.yaml`, and `data/` into the keychain and data folder once and reports what moved. University passwords are **not** stored: you type them yourself during Moodle re-login, and PingMe keeps only the resulting browser session.

| Variable | Purpose |
| --- | --- |
| `MOODLE_ICS_URL` | Moodle calendar export URL (contains a private token) |
| `GMAIL_ADDRESS` | PingMe Gmail: receives redirected UPEI mail and sends briefings |
| `GMAIL_APP_PASSWORD` | Gmail app password (reading and sending) |
| `LLM_API_KEY` | Claude API key |
| `BRIEFING_RECIPIENT` | Address that receives briefings and expiry notices |

### Browser session security

The saved session in `browser_state/` (in the data folder) grants access to Moodle without MFA until it expires. The PingMe Gmail holds copies of redirected university mail; protect it with 2-step verification. The directory is git-ignored, and the machine running PingMe must be physically secure or access-controlled.

### What goes to the LLM

The Outlook rule redirects only mail from course teachers and allowlisted senders, so no other UPEI mail leaves the university or reaches the LLM. Credentials and session data are never logged, included in error messages, or sent anywhere except their own site.

### Deployment considerations

Single-user: anyone with access to the machine has access to the data. For v2, the API is protected by a bearer token in `.env` and served over HTTPS. Multi-user (v3) is undecided; per-student self-hosting keeps each student's sessions on their own machine, while a central server would hold every student's university sessions and mail.

Redirecting university mail to an external Gmail is technically allowed at UPEI (tested); whether UPEI IT policy permits it is unverified.

## Deployment

### v1 — Local machine or Raspberry Pi

1. Clone the repo and install: `pip install -e .` and `playwright install chromium`.
2. Create the PingMe Gmail (with 2-step verification and an app password) and store the settings with `python -m pingme settings set NAME`.
3. Run `python -m pingme relogin` once to create the saved Moodle session.
4. Run `python -m pingme senders` and create the UPEI Outlook rule: From any listed address → Redirect to the PingMe Gmail.
5. Run `python -m pingme run` to start the scheduler, or install it as a systemd service (see the README).

**Re-login on a headless host.** A Raspberry Pi or VM has no screen for the visible-browser re-login. Run `python -m pingme relogin --output moodle.json` on a laptop and copy the file to the Pi's `data/browser_state/moodle.json`. PingMe notices the newer file and resumes Moodle at the next cycle.

### v2 — VPS deployment

1. Deploy to a small VPS.
2. Serve FastAPI over HTTPS behind Caddy or Nginx.
3. Run FastAPI and the React build as a systemd service.
4. Generate a VAPID key pair for push notifications and store it in `.env`.

Note: a VPS holds a live Moodle session in the cloud; the headless re-login question above applies here too.

### Alternative: free-tier cloud

Playwright needs a full browser runtime, which rules out serverless platforms. A free-tier VM (Oracle Cloud ARM, low-tier Railway) works; storage stays well under 1 GB.

## API Contracts

Internal interfaces between components. In v1 these are Python function calls; in v2 the delivery-facing ones become FastAPI endpoints.

### Scraper → Storage

```python
@dataclass
class ScrapedItem:
    source: str            # 'moodle', 'moodle_ics', or 'gmail'
    item_type: str         # 'assignment', 'announcement', 'email', 'calendar_event'
    item_id: str           # source-specific unique identifier
    title: str             # assignment name, email subject, event title
    course: str | None     # course name; None for emails until tagged
    body: str | None       # full text or preview
    sender: str | None     # original email sender address (emails only)
    due_date: str | None   # ISO 8601 datetime with timezone
    status: str | None     # 'pending', 'submitted', 'graded' (None for emails)
    metadata: dict         # source-specific extras (not compared for changes)
    link_key: str | None   # Moodle event id shared by moodle and moodle_ics rows
```

### Storage → Intelligence

```python
@dataclass
class ItemChange:
    item_id: int
    change_type: str       # 'new', 'modified', 'removed'
    field: str | None      # 'due_date', 'title', 'status'
    old_value: str | None
    new_value: str | None
    detected_at: str       # ISO 8601

@dataclass
class ChangeReport:
    source: str
    total_scraped: int
    changes: list[ItemChange]
```

### Intelligence → Delivery

```python
@dataclass
class Briefing:
    type: str                     # 'daily' or 'weekly'
    generated_at: str             # ISO 8601
    changes_since: str            # start of this brief's change window
    urgent: list[BriefingItem]    # due within 24 hours
    upcoming: list[BriefingItem]  # due in the brief window, ranked
    changes: list[BriefingItem]   # e.g. "A3 moved from Fri to Wed"
    crunch_warnings: list[str]    # clustered heavy days ahead
    announcements: list[BriefingItem]
    email_highlights: list[BriefingItem]  # relevant senders, tagged by course
    events: list[BriefingItem]    # calendar events (weekly)
    stale_sources: list[str]      # e.g. "Moodle stale since 2:00 AM"
    warnings: list[str]           # new teacher addresses, first-run notes
    summary: str                  # one-paragraph overview, or "AI summary unavailable."
    summary_available: bool
```

### v2 REST endpoints

| Method | Path | Description |
| --- | --- | --- |
| `GET` | `/api/briefing/latest` | Most recent briefing as JSON |
| `GET` | `/api/briefing/history` | Last 30 briefings |
| `GET` | `/api/items?source=moodle&type=assignment` | Query stored items with filters |
| `GET` | `/api/changes?since=...` | Change history |
| `POST` | `/api/query` | Send a question to the chat agent |
| `POST` | `/api/scrape/trigger` | Manually trigger a scrape run |
| `GET` | `/api/health` | Source session states and last-run timestamps |

All endpoints require a `Bearer` token stored in `.env`.

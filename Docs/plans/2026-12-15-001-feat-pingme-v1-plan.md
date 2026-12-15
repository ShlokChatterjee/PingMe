---
title: PingMe v1 - Plan
type: feat
date: 2026-12-15
topic: pingme-v1
artifact_contract: ce-unified-plan/v1
artifact_readiness: implementation-ready
product_contract_source: ce-brainstorm
execution: code
---

# PingMe v1 - Plan

## Goal Capsule

- **Objective:** A single-user background agent that reads the student's UPEI Moodle and relevant UPEI email, tracks what changed, and delivers a daily and a weekly email brief plus a CLI chat, so no deadline or professor announcement is missed.
- **Authority hierarchy:** Product Contract > Planning Contract > Implementation Units > `Docs/Architecture.md`. `Docs/PRD.md` is superseded wherever it conflicts (see "Changes from the PRD"). If implementation diverges from `Docs/Architecture.md`, update that document in the same unit.
- **Execution profile:** Greenfield Python 3.11+ package. Units run in dependency order (see Sequencing). The repo is not yet a git repository; U1 initializes it.
- **Stop conditions:** Stop and ask the user if Moodle blocks session reuse entirely, if Gmail rejects the app password for IMAP, or if a requirement cannot be met without changing product scope.
- **Tail ownership:** The user performs the live steps the test suite cannot: creating the PingMe Gmail, the Outlook redirect rule, the first `relogin`, capturing sanitized Moodle fixtures, and the 30-day run.
- **Open blockers:** None.
- **Product Contract preservation:** Unchanged, except Outstanding Questions: planning-owned questions are resolved into Key Technical Decisions and removed from that list.

---

## Product Contract

### Summary

PingMe v1 runs in the background on a schedule. It scrapes Moodle with Playwright inside a saved browser session and asks the user for a one-tap MFA re-login when that session dies; the Moodle calendar `.ics` feed is a no-login safety net. Relevant UPEI email arrives through an Outlook redirect rule into a dedicated PingMe Gmail inbox, so Outlook is never scraped. A change history lets briefs say "moved from X to Y". A 7 AM daily brief and a Sunday 7 PM weekly brief are ranked by grade weight, warn about deadline clusters, and cover professor emails plus a user-kept sender allowlist.

### Problem Frame

Coursework lives in Moodle; professors also send class and exam announcements directly through Outlook. Nothing connects the two, and Moodle's own notifications do not say when a deadline moved. The student checks both by hand several times a day and still risks working off stale dates.

UPEI constrains the solution: no Moodle REST API for students, Graph API and IMAP blocked, and Microsoft MFA on every fresh login session. Any design that assumes unattended login fails within days. UPEI does allow an Outlook rule to redirect mail to an external address with the original sender preserved (tested by the user).

### Key Decisions

- **Outlook mail arrives by redirect rule, not scraping.** A filtered Outlook rule redirects mail from course teachers and allowlisted senders to the PingMe Gmail, keeping the original sender. This removes the most fragile source and its MFA re-logins.
- **Filtered rule over redirect-all.** Less university mail leaves UPEI. Cost: senders missing from the rule never reach PingMe, so the rule needs a per-semester update (supported by R5).
- **Web scraping for Moodle, not the mobile API.** Keeps Moodle on the same Playwright approach the user prefers. Cost: browser sessions expire sooner than app tokens.
- **Human-in-the-loop re-login instead of unattended operation.** MFA on every session makes zero-touch impossible. PingMe detects Moodle session expiry, notifies the user, and opens a visible browser for one MFA approval.
- **Moodle `.ics` feed as a no-login safety net.** Due dates and deadline moves stay current even when the Moodle session has expired.
- **Change history, not a change flag.** The headline feature is "deadline moved from Friday to Wednesday", which requires keeping the previous value. Daily and weekly briefs each track changes since their own last delivery.
- **Course teachers from Moodle define the relevant senders.** This maps emails to courses automatically, generates the Outlook rule's sender list, and limits what is sent to the LLM.
- **User confirms grade weights once per semester.** Outline-to-assignment matching is error-prone ("Assignments (4) 20%" vs "A3: Linked Lists"); ten minutes of confirmation prevents silent mis-ranking.
- **Chat is a tool-calling agent over structured queries, not keyword RAG.** Example questions ("heaviest week this month") are aggregations that keyword search cannot answer.
- **Weekly brief Sunday 7 PM, not 11:59 PM.** User story 1 is "plan my time on Sunday night"; the user plans on Sunday evening.

```mermaid
flowchart TB
  M[Moodle pages - saved session] --> I[Ingestion]
  ICS[Moodle calendar .ics - no login] --> I
  OL[UPEI Outlook] -->|filtered redirect rule| G[PingMe Gmail inbox]
  G --> I
  M --> T[Course teachers + sender allowlist]
  T -->|sender list to paste each semester| OL
  I --> H[Item store + change history]
  H --> D[Daily brief 7 AM]
  H --> W[Weekly brief Sun 7 PM]
  H --> C[CLI chat]
  S{Moodle session expired?} -->|yes| R[Notify user + visible-browser MFA re-login]
  R --> I
```

### Actors

- A1. Student (sole user): reads briefs, approves Moodle MFA re-logins, confirms grade weights, maintains the sender allowlist and the Outlook rule, asks chat questions.
- A2. Moodle (UPEI): source of courses, assignments, submission status, announcements, calendar, teachers, course outlines.
- A3. UPEI Outlook: redirects relevant mail to the PingMe Gmail through a user-configured rule.
- A4. PingMe Gmail: receives redirected mail and sends briefs and notifications.
- A5. LLM provider: writes brief summaries, extracts grade weights, answers chat via tool calls.

### Key Flows

- F1. Scheduled ingestion
  - **Trigger:** Scrape interval elapses.
  - **Steps:** Read `.ics` feed; read new mail from the PingMe Gmail; if the Moodle session is valid, scrape Moodle; record new, modified, and removed items with previous values; log the run.
  - **Outcome:** Store reflects latest known state; Moodle keeps last-known data while its session is expired.
  - **Covered by:** R1-R4, R10-R13
- F2. Moodle session expiry and re-login
  - **Trigger:** A Moodle scrape finds its session invalid.
  - **Steps:** PingMe marks Moodle stale and emails the user; user runs the re-login command; a visible browser opens; user approves MFA; session is saved; next scrape resumes.
  - **Outcome:** One approval restores Moodle.
  - **Covered by:** R7-R9
- F3. Semester sender setup
  - **Trigger:** Semester start, or Moodle's teacher list changes.
  - **Steps:** PingMe prints the teacher addresses from Moodle plus the allowlist; user updates the Outlook redirect rule.
  - **Covered by:** R5-R6
- F4. Brief delivery
  - **Trigger:** 7:00 AM daily or Sunday 7:00 PM, `America/Halifax`.
  - **Steps:** Gather items in the brief's window plus changes since that brief type's last delivery; rank; add crunch warnings and stale-source notes; LLM writes summary; email it.
  - **Outcome:** Brief arrives on time regardless of ingestion health.
  - **Covered by:** R14-R20
- F5. Semester grade-weight setup
  - **Trigger:** User starts the import at semester start.
  - **Steps:** PingMe downloads course outlines, LLM proposes a breakdown and assignment mapping, user confirms or corrects in the CLI.
  - **Outcome:** Confirmed weights drive ranking.
  - **Covered by:** R21-R22
- F6. Chat question
  - **Trigger:** User asks a question in the CLI.
  - **Steps:** LLM calls structured queries (date range, course, sender, text), then answers citing the items used.
  - **Covered by:** R23-R24

### Requirements

**Ingestion**

- R1. Scrape Moodle on a schedule through a saved browser session: enrolled courses, assignments with due date and submission status, announcements, calendar events, and course teachers.
- R2. Read the Moodle calendar `.ics` feed every ingestion cycle as a no-login source of due dates.
- R3. Read redirected UPEI mail from the PingMe Gmail inbox: original sender, subject, received time, and body.
- R4. Emails from course teachers are tagged with that course; emails from allowlisted senders keep their allowlist label.

**Sender list**

- R5. PingMe produces the list of teacher addresses found in Moodle plus allowlisted senders, ready to paste into the Outlook redirect rule.
- R6. PingMe warns the user when Moodle's teacher list contains an address that is not in the last list it produced.

**Sessions and resilience**

- R7. PingMe never attempts to complete MFA unattended; it detects an expired Moodle session and stops scraping Moodle.
- R8. On expiry, PingMe notifies the user by email and offers a single command that opens a visible browser for re-login, then saves the new session.
- R9. A source that is expired or failing keeps its last-known data, and every brief names stale sources with their last successful ingestion time.

**Change history**

- R10. Every change to a tracked item's due date, title, or status is recorded with its previous value, new value, and detection time.
- R11. Assignments or events that disappear from Moodle are recorded as removed.
- R12. Changes that carry no meaning to the student (relative timestamps, cosmetic page differences) do not appear as changes in briefs.
- R13. Daily and weekly briefs each report changes since their own previous delivery, independently of each other.

**Briefs**

- R14. Daily brief at 7:00 AM `America/Halifax`: items due today and tomorrow, changes since the last daily brief, relevant overnight emails summarized and tagged by course, crunch warnings, stale-source notes.
- R15. Weekly brief Sunday 7:00 PM `America/Halifax`: everything due in the next 7 days ranked by urgency and grade weight, calendar events for the week, changes since the last weekly brief, crunch warnings.
- R16. Briefs are delivered by email from the PingMe Gmail account.
- R17. A brief is sent on schedule even when every ingestion run since the previous brief failed.
- R18. Deadline changes render as "from X to Y".

**Prioritization**

- R19. Items are ranked by grade weight and time to deadline; items without a known weight still appear, ranked by urgency.
- R20. Crunch warnings look roughly 10 days ahead and flag days where heavy items cluster.
- R21. Once per semester, the LLM extracts each course's grade breakdown from its outline and proposes a weight per Moodle assignment.
- R22. Proposed weights are used only after the user confirms or corrects them.

**Chat**

- R23. A CLI chat answers questions about courses, assignments, emails, and schedule by calling structured queries over stored data, and cites the items it used.
- R24. Chat answers return within 5 seconds.

**Privacy and security**

- R25. All redirected emails come only from teachers and allowlisted senders; scraped and received data stays on the user's machine apart from LLM calls.
- R26. Credentials, app passwords, and saved browser sessions are never committed, logged, or included in error messages.

### Acceptance Examples

- AE1. **Covers R10, R13, R18.** **Given** A3 was due Friday 11:59 PM, **when** the professor moves it to Wednesday on Tuesday, **then** Wednesday's daily brief says "A3 moved from Fri to Wed" and Sunday's weekly brief reports the same change.
- AE2. **Covers R7-R9, R17.** **Given** the Moodle session expired at 2 AM, **when** the 7 AM brief runs, **then** it sends with email and `.ics` data, notes "Moodle stale since 2:00 AM", and the user has a re-login email.
- AE3. **Covers R2, R9.** **Given** the Moodle session is expired, **when** a professor moves a deadline, **then** the `.ics` feed still surfaces the move in the next brief.
- AE4. **Covers R11.** **Given** an assignment is deleted from Moodle, **then** the next brief lists it as removed.
- AE5. **Covers R4.** **Given** Dr. Smith teaches MATH 2920, **when** Dr. Smith's email is redirected to the PingMe Gmail, **then** the brief shows it under MATH 2920.
- AE6. **Covers R6.** **Given** a new TA is added to a Moodle course, **then** PingMe warns the user to add the TA's address to the Outlook rule.
- AE7. **Covers R19, R22.** **Given** grade weights for a course are unconfirmed, **then** its items are ranked by urgency only.

### Success Criteria

- 30 consecutive days of on-time briefs with at most N Moodle re-logins, N set after measuring real session lifetime.
- Every Moodle deadline posted at least 48 hours before it is due appears in a brief at least 48 hours ahead.
- Deadline changes appear in the first brief after the ingestion cycle that detects them.
- At least 90% correct answers on a hand-written set of current-semester questions.
- Live demo on the user's own data in an interview (accepted privacy risk).

### Scope Boundaries

**Deferred to v2**

- Email triage (needs-reply / deadline-change / informational / noise).
- Unanswered-email detection (story 4); the redirect rule carries no sent mail or read state.
- Deadline extraction from email bodies (story 8); the allowlist covers it only partially in v1.
- React PWA, push notifications, web chat, VPS deployment.
- Seeded demo dataset.

**Deferred to v3**

- Multi-user support. Hosting model is open: per-student self-hosting keeps credentials local; a central server would hold other students' UPEI sessions and mail.
- Grade/GPA impact estimates, task-manager and calendar sync.

**Not in v1**

- Outlook Web scraping.
- Moodle mobile API.
- Discord or other delivery channels.

#### Deferred to Follow-Up Work

- Gmail OAuth reader, if Google retires app passwords for IMAP (KTD-4 keeps the swap local).
- Brief-history browsing beyond the stored `briefings` rows.

### Changes from the PRD

- Outlook Web scraping (FR-3, FR-4) is replaced by a filtered Outlook redirect rule into the PingMe Gmail; the Tech Stack "Email Integration" row becomes "Gmail inbox fed by an Outlook redirect rule".
- FR-9 email categorization moves to v2; v1 summarizes relevant-sender emails by course.
- Weekly brief moves from Sunday 11:59 PM AST to Sunday 7:00 PM `America/Halifax`.
- "AST" becomes `America/Halifax` (PEI observes daylight time).
- Scrape interval conflict (4 h in PRD, 3 h and 2-4 h in the original Architecture) is resolved as 3 h, configurable (KTD-9).
- RAG over keyword search becomes a tool-calling chat agent.
- Success metrics "no manual intervention" and "zero missed deadlines" are replaced by the Success Criteria above.
- The single `change_flag` cleared after every brief (`Docs/database.py` `clear_change_flags`) cannot satisfy R10 or R13; U2 and U3 replace it.

### Dependencies / Assumptions

- Microsoft MFA is required on every fresh session for UPEI login (confirmed by user).
- An Outlook rule can redirect UPEI mail to an external Gmail with the original sender preserved (tested by user).
- Moodle calendar export URL is available to the user (confirmed by user).
- Saved Moodle sessions last long enough (days, not hours) for occasional re-login to be acceptable; unmeasured.
- Redirecting university mail and automated Moodle access are acceptable under UPEI IT policy; unverified.

### Outstanding Questions

**Deferred to Implementation**

- Which Moodle internal (AJAX) calls UPEI's Moodle permits for a browser session; U7 falls back to page parsing for any that are refused.
- Whether teacher email addresses are visible on UPEI Moodle; when hidden, U8 lists those teachers for the user to add by hand.

### Sources

- `Docs/PRD.md` - original requirements, user stories, UPEI access constraints.
- `Docs/Architecture.md` - updated five-layer design, schema, scheduler table.
- `Docs/database.py` - outdated draft (removed in U2); its connection handling and FTS5 sync triggers are worth reusing.
- `Docs/models.py` - outdated draft of `ScrapedItem` and `Briefing` (removed in U2).

---

## Planning Contract

### Key Technical Decisions

- KTD-1. **Single Python package `pingme` with a `python -m pingme` CLI.** One process runs the scheduler; the same CLI exposes `relogin`, `senders`, `allowlist`, `grades import`, `ingest --once`, `brief --dry-run`, and `chat`. Keeps v1 deployable on a Pi with one systemd unit.
- KTD-2. **Stdlib `sqlite3` with `PRAGMA user_version` migrations, no ORM.** One user, small data; the draft `Docs/database.py` already shows the connection and FTS5 trigger pattern. All timestamps stored as UTC ISO 8601; conversion to `America/Halifax` happens only for display and scheduling.
- KTD-3. **Playwright sync API with a per-source storage-state file; Moodle data read through Moodle's own AJAX calls inside the page, with `selectors.yaml` page parsing as fallback.** The browser session already carries the session key those calls need, and JSON is sturdier than markup. Parsing functions take raw JSON/HTML so they test against fixtures without a browser.
- KTD-4. **Gmail read over IMAP (`imaplib`) with the same app password used for SMTP, behind a `MailSource` interface.** No OAuth consent screen to build. Google prefers OAuth and may retire app passwords; the interface confines a later OAuth reader to one module.
- KTD-5. **Re-login on headless hosts: run `relogin` on a machine with a screen and copy the storage-state file.** `relogin` accepts an output path; the README documents copying it to the Pi. No VNC setup.
- KTD-6. **Briefs are assembled deterministically; the LLM writes only the summary paragraph and one-line email summaries.** If the Claude call fails or times out, the brief sends with a plain list and "AI summary unavailable". This makes R17 independent of the LLM.
- KTD-7. **Removal is recorded only from a complete Moodle scrape.** A scrape is complete when every enrolled course parsed without error. Items missing from the `.ics` feed or Gmail are never marked removed; the `.ics` export only covers a time window.
- KTD-8. **`.ics` items are stored separately and linked to Moodle items by Moodle event ID.** Brief building merges linked pairs, prefers Moodle data when fresh, and de-duplicates a change seen by both sources (same link, field, and new value).
- KTD-9. **Defaults in config:** ingestion every 3 h; crunch = 3 or more items, or 15% or more combined confirmed weight, due within any 48 h window in the next 10 days; brief retries 3 times over about 10 minutes. All overridable in `config.yaml`.
- KTD-10. **APScheduler 3.x (pinned below 4.0), jobs defined in code, no persistent job store.** 4.0 is still pre-release. Jobs use `coalesce`, `max_instances=1`, and a 3 h misfire grace so a brief missed while the machine slept still sends once.
- KTD-11. **Brief jobs run a bounded fresh ingestion first.** If the last ingestion is older than 1 h, the brief job ingests with a 5-minute budget, then builds from whatever is stored.
- KTD-12. **Claude models configurable; defaults `claude-haiku-5-5` for briefs and chat, `claude-sonnet-5-5` for grade extraction.** Chat must answer in 5 s (R24); grade extraction runs a few times a semester and benefits from the stronger model. Structured outputs use tool schemas.
- KTD-13. **Chat tools return compact rows with item IDs; a `--redact` flag strips email bodies from tool results.** Resolves the demo-privacy question at low cost.
- KTD-14. **Tests never touch live services.** Fixtures cover Moodle JSON/HTML (sanitized captures), a sample `.ics`, sample `.eml` messages, and a fake LLM client; an injectable clock makes window and DST tests deterministic.

### High-Level Technical Design

**Module topology**

```mermaid
flowchart TB
  CLI[pingme CLI] --> SCH[scheduler.jobs]
  CLI --> SES[sources.session - relogin]
  CLI --> SND[sender_list]
  CLI --> GW[intelligence.grade_weights]
  CLI --> CHAT[intelligence.chat_agent]
  SCH --> ING[ingest - ingestion cycle]
  SCH --> BB[intelligence.brief_builder]
  ING --> ICS[sources.ics_reader]
  ING --> GM[sources.gmail_reader]
  ING --> SES
  ING --> MP[sources.moodle_parser]
  ING --> CD[storage.change_detector]
  ING --> SND
  CD --> DB[(storage.database)]
  BB --> RK[intelligence.ranking]
  BB --> LLM[intelligence.llm]
  BB --> DEL[delivery.email_sender]
  CHAT --> TOOLS[intelligence.tools] --> DB
  GW --> LLM
  RK --> DB
```

**Ingestion cycle**

```mermaid
sequenceDiagram
  participant J as Scheduler
  participant I as Ingest
  participant X as ICS reader
  participant G as Gmail reader
  participant S as Session manager
  participant M as Moodle parser
  participant C as Change detector
  J->>I: run cycle
  I->>X: fetch feed
  X-->>C: items (never removals)
  I->>G: fetch since cursor
  G-->>C: emails tagged by sender
  I->>S: Moodle session valid?
  alt valid
    I->>M: scrape all courses
    M-->>C: items + teachers + complete flag
    I->>I: new-teacher check
  else expired
    S->>S: mark expired, notify once
  end
  C->>C: write items + change history
  I->>I: log run, update source status
```

**Source status lifecycle**

```mermaid
stateDiagram-v2
  [*] --> valid: relogin saves session
  valid --> expired: login page detected (Moodle only)
  valid --> failing: 3 consecutive non-auth errors
  failing --> valid: successful run
  expired --> valid: relogin succeeds
  failing --> expired: login page detected
```

**Change classification for one item**

```mermaid
flowchart TB
  A[Scraped item] --> B{Row exists?}
  B -->|no| N[Insert + record new]
  B -->|yes| R{Previously removed?}
  R -->|yes| N2[Clear removed + record new]
  R -->|no| D{due_date, title or status differ after normalization?}
  D -->|yes| M[Update + one change row per field]
  D -->|no| U[Refresh last_seen, body, metadata only]
  Z[Stored Moodle item missing from scrape] --> Q{Scrape complete and source is Moodle?}
  Q -->|yes| RM[Mark removed + record removed]
  Q -->|no| K[Keep as is]
```

### Output Structure

```
pyproject.toml
.gitignore
.env.example
config.example.yaml
README.md
pingme/
  __init__.py
  __main__.py
  cli.py
  config.py
  clock.py
  logging_setup.py
  ingest.py
  sender_list.py
  storage/
    __init__.py
    schema.py
    database.py
    models.py
    change_detector.py
  sources/
    __init__.py
    errors.py
    ics_reader.py
    gmail_reader.py
    browser.py
    session.py
    moodle_parser.py
    outline_fetcher.py
    selectors.yaml
  intelligence/
    __init__.py
    llm.py
    ranking.py
    brief_builder.py
    grade_weights.py
    tools.py
    chat_agent.py
    prompts/
      daily_brief.md
      weekly_brief.md
      grade_extract.md
      chat_system.md
  delivery/
    __init__.py
    email_sender.py
    templates/
      daily.html
      weekly.html
      session_expired.html
      new_teacher.html
  scheduler/
    __init__.py
    jobs.py
tests/
  conftest.py
  fixtures/
    moodle/
    emails/
    moodle_calendar.ics
  eval/
    questions.yaml
  ...one test module per source module
data/            (git-ignored: pingme.db, browser_state/, outlines/)
```

### Sequencing

```mermaid
flowchart TB
  U1 --> U2 --> U3
  U2 --> U4
  U2 --> U5
  U2 --> U6 --> U7 --> U8
  U7 --> U9
  U2 --> U10
  U3 --> U11
  U8 --> U11
  U10 --> U11 --> U12
  U3 --> U13
  U4 --> U13
  U5 --> U13
  U8 --> U13
  U12 --> U13
  U2 --> U14
  U10 --> U14
  U13 --> U15
  U14 --> U15
```

U4, U5, U6, U10, and U14 can proceed in parallel once U2 lands.

### System-Wide Impact

- **Data lifecycle:** The database is the single source of truth; nothing is deleted except on user request. Removed items keep their history.
- **Secrets:** `.env` holds the Gmail app password, Claude API key, and `.ics` URL (which embeds a private token). University passwords are never stored. The storage-state file is a live credential and is git-ignored.
- **LLM boundary:** Only redirected emails exist in the store, so only teacher and allowlisted mail can reach Claude.
- **Operational:** One long-running process; failures surface through `scrape_log`, `source_status`, notification emails, and stale notes in briefs.

### Risks & Dependencies

| Risk | Mitigation |
| --- | --- |
| Moodle markup or AJAX availability differs at UPEI | U7 captures real fixtures first; parsing isolated in pure functions and `selectors.yaml`; missing selector raises a named error that marks the source failing |
| Google retires Gmail app passwords for IMAP | `MailSource` interface (KTD-4); follow-up OAuth reader |
| Saved Moodle session lasts hours, not days | Measure during the first week; if too short, revisit the mobile-API option with the user |
| UPEI IT policy forbids redirect or automation | User checks policy before relying on it; flagged in README |
| Headless Chromium too heavy for the Pi | Scrapes are short and every 3 h; laptop deployment remains supported |
| Teacher emails hidden on Moodle | Teachers without email are listed for manual entry (U8) |

### Sources & Research

- APScheduler 4.0 remains pre-release; 3.x is the maintained line (apscheduler.readthedocs.io migration and version-history pages). Shaped KTD-10.
- Gmail app passwords still work for IMAP with 2-Step Verification, while Google steers clients toward OAuth (support.google.com/a/answer/10547014 and third-party setup guides). Shaped KTD-4.
- `Docs/database.py` FTS5 external-content table and sync triggers: reuse in U2.

---

## Implementation Units

| U-ID | Title | Key files | Depends on |
| --- | --- | --- | --- |
| U1 | Project scaffold and configuration | `pyproject.toml`, `pingme/config.py`, `pingme/clock.py` | none |
| U2 | Storage layer | `pingme/storage/schema.py`, `database.py`, `models.py` | U1 |
| U3 | Change detector | `pingme/storage/change_detector.py` | U2 |
| U4 | ICS reader | `pingme/sources/ics_reader.py` | U2 |
| U5 | Gmail reader | `pingme/sources/gmail_reader.py` | U2 |
| U6 | Browser, session manager, relogin | `pingme/sources/browser.py`, `session.py` | U2 |
| U7 | Moodle parser | `pingme/sources/moodle_parser.py`, `selectors.yaml` | U6 |
| U8 | Sender list and new-teacher warnings | `pingme/sender_list.py` | U7 |
| U9 | Grade-weight import and confirmation | `pingme/intelligence/grade_weights.py`, `pingme/sources/outline_fetcher.py` | U6, U7 |
| U10 | Ranking and crunch detection | `pingme/intelligence/ranking.py` | U2 |
| U11 | Brief builder and LLM wrapper | `pingme/intelligence/brief_builder.py`, `llm.py` | U3, U8, U10 |
| U12 | Email delivery | `pingme/delivery/email_sender.py`, templates | U11 |
| U13 | Ingestion cycle and scheduler | `pingme/ingest.py`, `pingme/scheduler/jobs.py` | U3, U4, U5, U8, U12 |
| U14 | Chat agent and query tools | `pingme/intelligence/chat_agent.py`, `tools.py` | U2, U10 |
| U15 | README and setup guide | `README.md`, `Docs/Architecture.md` | U13, U14 |

### U1. Project scaffold and configuration

**Goal:** A runnable, testable package skeleton with typed configuration, an injectable clock, and secret-redacting logs.

**Requirements:** R26; supports all.

**Dependencies:** none

**Files:** `pyproject.toml`, `.gitignore`, `.env.example`, `config.example.yaml`, `pingme/__init__.py`, `pingme/__main__.py`, `pingme/cli.py`, `pingme/config.py`, `pingme/clock.py`, `pingme/logging_setup.py`, `tests/conftest.py`, `tests/test_config.py`

**Approach:**
- Initialize git; `.gitignore` covers `.env`, `data/`, `config.yaml`.
- `config.py` loads `.env` secrets plus optional `config.yaml` settings into one frozen settings object; KTD-9 and KTD-12 defaults live here.
- `clock.py` provides `now()` in UTC and local conversion to `America/Halifax`; tests inject a fixed clock.
- `logging_setup.py` adds a filter that masks every configured secret value.
- `cli.py` defines the subcommand skeleton; later units fill in handlers.
- Dependencies: `playwright`, `httpx`, `icalendar`, `anthropic`, `jinja2`, `apscheduler>=3.10,<4`, `python-dotenv`, `pyyaml`, `pypdf`, `python-docx`; dev: `pytest`, `ruff`.

**Test scenarios:**
- Missing `GMAIL_APP_PASSWORD` raises a config error naming the variable, not its value.
- With no `config.yaml`, settings equal the KTD-9 defaults and timezone is `America/Halifax`.
- A `config.yaml` override of the ingestion interval takes effect.
- A log record containing the API key renders with the key masked.
- Fixed clock at 2026-03-08 06:30 UTC converts to the correct Halifax local time across the DST switch.

**Verification:** `python -m pingme --help` lists the subcommands; the test suite and lint pass.

### U2. Storage layer

**Goal:** The SQLite schema from `Docs/Architecture.md` with migrations and query helpers, replacing the outdated drafts.

**Requirements:** R9, R10, R11, R13, R23 (search support)

**Dependencies:** U1

**Files:** `pingme/storage/__init__.py`, `pingme/storage/schema.py`, `pingme/storage/database.py`, `pingme/storage/models.py`, `tests/storage/test_database.py`; delete `Docs/models.py`, `Docs/database.py`, `Docs/__init__.py`

**Approach:**
- Tables: `scraped_items`, `item_changes`, `course_teachers`, `sender_allowlist`, `grade_weights`, `assignment_weights`, `briefings`, `source_status` (add a `cursor` column for the Gmail UID position), `scrape_log`, plus the `scraped_items_fts` FTS5 table and triggers.
- `PRAGMA user_version` gates migrations; `initialise()` is idempotent.
- `models.py` holds `ScrapedItem`, `ItemChange`, `ChangeReport`, `Teacher`, `GradeWeight`, `Briefing`, `BriefingItem` as in `Docs/Architecture.md` API Contracts.
- Helpers needed later: last delivered briefing per type, changes since a timestamp, items due in a window, source status read/write, FTS search with query escaping.

**Patterns to follow:** `Docs/database.py` connection context manager, WAL mode, FTS5 sync triggers.

**Test scenarios:**
- Running `initialise()` twice leaves one schema and `user_version` unchanged.
- Inserting a duplicate `(source, item_id)` violates the unique constraint.
- FTS search for `what's due "A3"?` returns matches without a syntax error.
- Last delivered briefing per type ignores undelivered rows and other types.
- `source_status` round-trips state, timestamps, and cursor.

**Verification:** A fresh database contains every table and trigger; drafts in `Docs/` are gone.

### U3. Change detector

**Goal:** Turn each ingestion batch into item updates plus a change history, with removal and noise rules.

**Requirements:** R10, R11, R12, R13; F1

**Dependencies:** U2

**Files:** `pingme/storage/change_detector.py`, `tests/storage/test_change_detector.py`

**Approach:**
- Input: items, source, and a completeness flag. Output: `ChangeReport`.
- Normalize before comparing: trim and collapse whitespace in titles; parse `due_date` to UTC; ignore `body` and `metadata` for change rows but store their latest values.
- One change row per differing field among `due_date`, `title`, `status`.
- Removal per KTD-7; a removed item that reappears is cleared and recorded as new.
- Each batch runs in one transaction.

**Test scenarios:**
- Covers AE1. Stored due Friday 23:59, scraped due Wednesday 23:59 records one `due_date` change with both values.
- Covers AE4. Complete Moodle scrape missing a stored assignment marks it removed with a removed change row.
- An incomplete Moodle scrape missing an assignment changes nothing.
- An `.ics` batch missing a stored event changes nothing.
- A title differing only by whitespace records no change.
- `2026-12-18T23:59:00-04:00` vs `2026-12-19T03:59:00Z` records no change.
- A body-only edit updates the row without a change row.
- A previously removed item reappearing records `new` and clears the removal.

**Verification:** Every change type appears in the history with correct old and new values.

### U4. ICS reader

**Goal:** Fetch and parse the Moodle calendar feed into items with link keys.

**Requirements:** R2; AE3

**Dependencies:** U2

**Files:** `pingme/sources/errors.py`, `pingme/sources/ics_reader.py`, `tests/sources/test_ics_reader.py`, `tests/fixtures/moodle_calendar.ics`

**Approach:**
- `httpx` GET of the configured URL with a timeout; `icalendar` parses events.
- Each event becomes an item: source `moodle_ics`, `item_id` from the event UID, course from categories, due date in UTC, Moodle event ID stored as the link key (KTD-8).
- Failures raise a `SourceError` with a user-readable reason.

**Test scenarios:**
- The fixture yields the expected count with titles, courses, and UTC due dates.
- An all-day event converts to a date at local midnight.
- A revoked token (HTTP 403) raises a `SourceError` that says to regenerate the calendar URL.
- A malformed body raises a `SourceError`.
- The error message never contains the URL's token.

**Verification:** Parsing the fixture produces items the change detector accepts.

### U5. Gmail reader

**Goal:** Read redirected mail from the PingMe Gmail incrementally and tag it by sender.

**Requirements:** R3, R4, R25; AE5

**Dependencies:** U2

**Files:** `pingme/sources/gmail_reader.py`, `tests/sources/test_gmail_reader.py`, `tests/fixtures/emails/`

**Approach:**
- `MailSource` interface; IMAP implementation per KTD-4, mailbox opened read-only.
- Fetch messages with UID above the stored cursor; advance the cursor only after the batch is stored.
- Parse with the stdlib `email` package: original sender from `From`, subject decoded, plain-text body preferred, HTML converted to text otherwise.
- Skip messages sent by the PingMe address itself.
- Items store the sender only; course tagging happens at brief time in U11 using U8's sender matching.

**Test scenarios:**
- A redirected fixture keeps the professor as sender.
- An HTML-only message yields readable text.
- A non-ASCII encoded subject decodes correctly.
- A second fetch with an advanced cursor returns no repeats.
- Login rejection raises a `SourceError` saying the app password was rejected, without the password.
- A message from the PingMe address is skipped.

**Verification:** Fixture messages become email items with sender, subject, received time, and body.

### U6. Browser, session manager, relogin

**Goal:** Reuse a saved Moodle session, detect expiry, notify once, and restore it with a headed re-login.

**Requirements:** R7, R8, R9, R26; F2; AE2

**Dependencies:** U2

**Files:** `pingme/sources/browser.py`, `pingme/sources/session.py`, `pingme/cli.py`, `tests/sources/test_session.py`

**Approach:**
- `browser.py` opens headless Chromium with the storage-state file; `relogin` opens a headed browser at the Moodle login page.
- Validity check: load the dashboard; the session is expired if the final URL is a Microsoft or Moodle login page.
- Session manager owns the status lifecycle shown in the state diagram and records `notified_at` so one expiry sends one notification.
- `relogin` waits up to 5 minutes for the dashboard URL, saves the storage state to the configured or given path (KTD-5), and sets status `valid`. It never fills credentials.
- The notification is sent through a callable injected by U13, so this unit does not depend on delivery.

**Test scenarios (fake browser):**
- Valid session to login-page redirect sets `expired` and triggers one notification.
- A second expired detection sends no further notification.
- Successful relogin sets `valid` and clears expiry fields.
- Relogin timeout leaves `expired` and reports it.
- Three consecutive network errors set `failing`; a success returns to `valid`.

**Verification:** Run `python -m pingme relogin` against real Moodle once (tail ownership); the state file appears in `data/browser_state/`.

### U7. Moodle parser

**Goal:** Extract courses, assignments with submission status, announcements, events, and teachers from a valid session.

**Requirements:** R1, R11 (completeness flag); F1

**Dependencies:** U6

**Files:** `pingme/sources/moodle_parser.py`, `pingme/sources/selectors.yaml`, `tests/sources/test_moodle_parser.py`, `tests/fixtures/moodle/`

**Approach:**
- Navigation layer: reads the session key from the loaded page and calls Moodle AJAX for enrolled courses and upcoming action events (KTD-3); visits assignment, news-forum, and participants pages per course.
- Parsing layer: pure functions over JSON or HTML; selectors loaded from `selectors.yaml`.
- Returns items, teachers per course, and `complete=True` only when every course parsed.
- A refused AJAX call falls back to the equivalent page parse.

**Execution note:** Capture sanitized fixtures from real UPEI Moodle pages and responses before writing parsers.

**Test scenarios:**
- Enrolled-courses JSON yields course names and IDs.
- Action-events JSON yields assignments with UTC due dates, course, and Moodle event ID as link key.
- Assignment page HTML yields `submitted` and `pending` correctly.
- News-forum HTML yields announcements with title, author, and posted time.
- Participants HTML yields teachers with and without email.
- One course's page error yields `complete=False` while other courses still return items.
- A missing selector raises a parse error naming the selector key.

**Verification:** A live `ingest --once` (U13) lists current-semester assignments matching Moodle.

### U8. Sender list and new-teacher warnings

**Goal:** Produce the Outlook rule's sender list, tag emails by course, and warn about new teacher addresses.

**Requirements:** R4, R5, R6; F3; AE5, AE6

**Dependencies:** U7

**Files:** `pingme/sender_list.py`, `pingme/cli.py`, `tests/test_sender_list.py`

**Approach:**
- `senders` prints de-duplicated teacher emails plus allowlist entries, then lists teachers without an email for manual entry, and marks printed teachers `in_rule_list`.
- `allowlist add|remove|list` manages entries (address or domain plus label).
- `tag_email(sender)` returns a course for teacher matches or the allowlist label.
- After each Moodle scrape, teachers with an email not in the rule list create a pending warning: one notification, plus a line in every brief until `senders` is rerun.

**Test scenarios:**
- Covers AE5. A sender matching the MATH 2920 teacher tags the email MATH 2920.
- Covers AE6. A new TA email in the participants data creates one warning and one notification.
- After `senders` runs, the warning clears.
- A teacher teaching two courses appears once in the list.
- A domain allowlist entry matches any sender at that domain.
- A teacher without email appears in the manual-entry section.

**Verification:** `python -m pingme senders` prints a pasteable list.

### U9. Grade-weight import and confirmation

**Goal:** Extract each course's grade breakdown from its outline, propose per-assignment weights, and store them only after confirmation.

**Requirements:** R21, R22; F5; AE7

**Dependencies:** U6, U7

**Files:** `pingme/sources/outline_fetcher.py`, `pingme/intelligence/grade_weights.py`, `pingme/intelligence/prompts/grade_extract.md`, `pingme/cli.py`, `tests/intelligence/test_grade_weights.py`

**Approach:**
- Candidate outlines: course files whose name matches outline, syllabus, or course information; ask the user when there are several or none.
- Text extraction with `pypdf` and `python-docx`.
- The LLM returns components and a proposed mapping to Moodle assignments via a tool schema (KTD-12).
- Weights must sum to between 95% and 105%; otherwise show the problem and let the user edit.
- The CLI shows a table; the user confirms, edits, or skips each course. Only confirmed rows get `confirmed_at`.
- Re-importing a course replaces its rows for that semester.

**Test scenarios:**
- Covers AE7. A course with unconfirmed weights contributes no weights to ranking.
- "Assignments (4) — 20%" with four Moodle assignments maps to 5% each.
- A breakdown summing to 70% is flagged and not saved without edit.
- Malformed LLM output retries once, then fails with no rows saved.
- Two candidate files prompt the user to choose.
- Re-import replaces the previous rows.

**Verification:** After import, ranking reads confirmed weights for that course.

### U10. Ranking and crunch detection

**Goal:** Order items by urgency and weight, merge duplicate sources, and find deadline clusters.

**Requirements:** R19, R20; AE7

**Dependencies:** U2

**Files:** `pingme/intelligence/ranking.py`, `tests/intelligence/test_ranking.py`

**Approach:**
- Pure functions over item lists plus confirmed weights.
- Merge `.ics` and Moodle items sharing a link key, preferring Moodle fields unless Moodle is stale (KTD-8).
- Exclude submitted and graded assignments.
- Score combines time to due and confirmed weight; unweighted items use time to due only; ties break by due date.
- Crunch: slide a 48 h window across the next 10 days; flag windows meeting the KTD-9 thresholds; merge overlapping windows into one warning.

**Test scenarios:**
- A 20%-weighted item due in 3 days ranks above an unweighted item due in 3 days.
- Without weights, order follows due date.
- Three items within 40 hours produce one crunch warning.
- Two items totalling 18% within 48 h produce a crunch warning.
- Two light items within 48 h produce none.
- Overlapping qualifying windows merge into one warning.
- A linked `.ics` and Moodle pair appears once.
- A submitted assignment is excluded.

**Verification:** Ranking output is deterministic for a given clock and dataset.

### U11. Brief builder and LLM wrapper

**Goal:** Assemble daily and weekly briefs from the store, with the LLM writing only summaries and a working fallback.

**Requirements:** R9, R13, R14, R15, R17, R18, R25; F4; AE1, AE2, AE3, AE5

**Dependencies:** U3, U8, U10

**Files:** `pingme/intelligence/llm.py`, `pingme/intelligence/brief_builder.py`, `pingme/intelligence/prompts/daily_brief.md`, `pingme/intelligence/prompts/weekly_brief.md`, `tests/intelligence/test_brief_builder.py`

**Approach:**
- `llm.py` wraps the Anthropic client: configured models, timeout, one retry, tool-schema structured output; tests use a fake.
- Windows in local time: daily = today and tomorrow; weekly = next 7 days from Sunday evening.
- Change window: since the last delivered brief of the same type; first run uses 24 h (daily) or 7 days (weekly).
- De-duplicate changes per KTD-8; format deadline changes as "moved from Fri to Wed" (with dates when more than 6 days apart).
- Stale notes from `source_status`; pending new-teacher warnings from U8.
- Emails since the last daily brief, tagged by course or label.
- Fallback per KTD-6.

**Test scenarios:**
- Covers AE1. A due-date change appears in the next daily and, independently, in the next weekly brief.
- Covers AE2. Moodle expired at 02:00 produces "Moodle stale since 2:00 AM" in the 07:00 brief.
- Covers AE3. A due-date change detected only through `.ics` appears in the brief.
- Covers AE5. An email from the MATH 2920 teacher appears under MATH 2920.
- The daily window on the DST-change day includes items due at 23:30 local.
- A change seen by both Moodle and `.ics` appears once.
- LLM timeout yields a complete brief with "AI summary unavailable".
- An empty store yields a brief stating nothing is due.

**Verification:** `python -m pingme brief daily --dry-run` (U13) prints a complete brief.

### U12. Email delivery

**Goal:** Render and send briefs and notifications through the PingMe Gmail.

**Requirements:** R8, R16, R17

**Dependencies:** U11

**Files:** `pingme/delivery/email_sender.py`, `pingme/delivery/templates/daily.html`, `pingme/delivery/templates/weekly.html`, `pingme/delivery/templates/session_expired.html`, `pingme/delivery/templates/new_teacher.html`, `tests/delivery/test_email_sender.py`

**Approach:**
- Jinja2 with autoescaping renders HTML plus a plain-text alternative.
- SMTP over SSL to Gmail with the app password; recipient `BRIEFING_RECIPIENT`.
- Briefs retry per KTD-9; `delivered_at` is set only on success.
- The expiry notification includes the exact `relogin` command.

**Test scenarios:**
- A rendered daily brief contains the urgent items, changes, crunch warnings, and stale notes.
- An email subject containing `<script>` renders escaped.
- The message has both HTML and plain-text parts.
- Two SMTP failures then success marks delivered once.
- Three failures leave `delivered_at` empty and log the error without the password.

**Verification:** A test send reaches the recipient inbox (tail ownership).

### U13. Ingestion cycle and scheduler

**Goal:** Wire sources, change detection, warnings, briefs, and delivery into scheduled jobs and CLI commands.

**Requirements:** R7, R9, R14, R15, R17; F1, F2, F4; AE2

**Dependencies:** U3, U4, U5, U8, U12

**Files:** `pingme/ingest.py`, `pingme/scheduler/jobs.py`, `pingme/cli.py`, `tests/test_ingest.py`, `tests/scheduler/test_jobs.py`

**Approach:**
- One ingestion cycle runs ICS, Gmail, then Moodle; each source is isolated, so a failure logs to `scrape_log`, updates `source_status`, and never stops the others.
- Moodle runs only when the session is valid; teacher checks run after Moodle.
- APScheduler per KTD-10: interval ingestion starting at launch, daily 07:00 and Sunday 19:00 in `America/Halifax`.
- Brief jobs follow KTD-11, then build, send, and save.
- CLI: `run`, `ingest --once`, `brief daily|weekly [--dry-run]`.

**Test scenarios:**
- Covers AE2. Expired Moodle still ingests ICS and Gmail, and the brief sends.
- A Gmail error does not prevent Moodle ingestion.
- Every source failing still produces and sends the scheduled brief.
- A brief job with ingestion older than 1 h runs a bounded ingestion first.
- Scheduler configuration fires daily at 07:00 and Sunday at 19:00 local.
- `--dry-run` prints the brief and leaves `delivered_at` empty.

**Verification:** `python -m pingme run` ingests on start and sends the next scheduled brief.

### U14. Chat agent and query tools

**Goal:** A CLI chat that answers by calling structured query tools and cites the items used.

**Requirements:** R23, R24; F6

**Dependencies:** U2, U10

**Files:** `pingme/intelligence/tools.py`, `pingme/intelligence/chat_agent.py`, `pingme/intelligence/prompts/chat_system.md`, `pingme/cli.py`, `tests/intelligence/test_tools.py`, `tests/intelligence/test_chat_agent.py`, `tests/eval/questions.yaml`

**Approach:**
- Tools: `assignments`, `emails`, `changes`, `workload`, `search`, each returning compact rows with item IDs, local-time dates, and course.
- Tool-use loop capped at 5 rounds; the system prompt states today's local date.
- `--redact` per KTD-13.
- `questions.yaml` holds hand-written questions with expected answers for the 90% success check, run manually against live data.

**Test scenarios:**
- `workload` over a month returns the week with the highest combined count and weight.
- `assignments` for "this week" uses local Monday-to-Sunday boundaries.
- `search` with quotes and punctuation returns results without error.
- `--redact` removes email bodies from tool output.
- With a fake LLM, the loop calls `assignments` and returns an answer citing the returned items.
- The loop stops after 5 tool rounds with a clear message.

**Verification:** `python -m pingme chat` answers "What's due this week?" from live data within 5 seconds.

### U15. README and setup guide

**Goal:** A portfolio-ready README covering setup, operation, and the architecture.

**Requirements:** Success Criteria (live demo, clear repository); R8 (re-login guidance)

**Dependencies:** U13, U14

**Files:** `README.md`, `Docs/Architecture.md`

**Approach:**
- README sections: what PingMe does, architecture diagram, setup (PingMe Gmail with 2-Step Verification and app password, `.ics` URL, first `relogin`, Outlook redirect rule using "Redirect to", `senders`, `grades import`), running as a systemd service, re-login on a Pi (KTD-5), privacy and the UPEI policy note.
- Update `Docs/Architecture.md` wherever implementation diverged.

**Test expectation:** none -- documentation only.

**Verification:** A reader can follow the README from clone to first brief.

---

## Verification Contract

| Gate | Command or action | Applies to |
| --- | --- | --- |
| Unit and integration tests | `pytest` | Every unit |
| Lint | `ruff check .` | Every unit |
| Format | `ruff format --check .` | Every unit |
| CLI smoke | `python -m pingme --help` | U1, U13 |
| Live re-login | `python -m pingme relogin` against UPEI Moodle | U6 (user) |
| Live ingestion | `python -m pingme ingest --once` shows per-source counts | U7, U13 (user) |
| Brief preview | `python -m pingme brief daily --dry-run` | U11, U13 |
| Live send | `python -m pingme brief daily` reaches the inbox | U12 (user) |
| Chat eval | Run `tests/eval/questions.yaml` questions through `chat`; at least 90% correct | U14 (user) |

The automated suite never contacts UPEI, Gmail, or Claude (KTD-14).

---

## Definition of Done

**Global**

- All units complete; `pytest`, `ruff check .`, and `ruff format --check .` pass.
- Every acceptance example AE1-AE7 has a passing test.
- No secret appears in the repository, logs, or error messages; `.env`, `config.yaml`, and `data/` are git-ignored.
- `Docs/models.py`, `Docs/database.py`, and `Docs/__init__.py` are removed; `Docs/Architecture.md` matches the implementation.
- Abandoned-attempt and experimental code is removed from the diff.
- The live smoke steps in the Verification Contract have been run once by the user.

**Per unit**

- U1: CLI help lists all subcommands; config errors name missing variables.
- U2: Fresh database has all tables, triggers, and FTS search.
- U3: Change history records new, modified, and removed per KTD-7.
- U4-U5: Fixtures parse into items; source errors are readable and secret-free.
- U6: Expiry notifies once; relogin restores `valid`.
- U7: Live ingestion lists current assignments; partial scrapes report incomplete.
- U8: `senders` prints a pasteable list; new teachers warn once.
- U9: Only confirmed weights affect ranking.
- U10: Ranking and crunch output deterministic and tested.
- U11: Briefs build with and without the LLM.
- U12: Delivery retries and marks delivered only on success.
- U13: Scheduled briefs send even when every source fails.
- U14: Chat answers with citations; `--redact` hides bodies.
- U15: README covers setup through first brief.

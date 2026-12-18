# PingMe Desktop: plan for a one-click app per student

Dec 17, 2026

## Goal

Any UPEI student can download PingMe, double-click it, finish a short setup wizard,
and get the 7:00 AM daily brief and Sunday weekly brief without touching a terminal,
Python, `.env`, or `config.yaml`. Everything still runs and stays on the student's
own computer. The CLI keeps working for development.

## What changes and what stays

Stays: ingestion, Moodle parser, change history, ranking, briefs, chat, scheduler
logic, and the rule that PingMe never stores a UPEI password.

Changes:

| Today (single user, developer) | Desktop app (any student) |
| --- | --- |
| `.env` and `config.yaml` in the repo folder | Settings saved by the app in the per-user data folder |
| Secrets in `.env` in plain text | Secrets in the OS keychain (Windows Credential Manager / macOS Keychain) via `keyring` |
| `data/` relative to the working directory | `platformdirs.user_data_dir("PingMe")` |
| `playwright install chromium` | Use the installed Edge or Chrome (`channel="msedge"` / `"chrome"`), download Chromium only as a fallback |
| `python -m pingme run` in a terminal | Tray app that starts at login and runs the scheduler in the background |
| `relogin` command when the session expires | Desktop notification + red tray icon; one click opens the sign-in window |
| Paste the calendar URL by hand | Wizard generates it from the signed-in session (fallback: paste) |
| CLI chat | Chat screen in the app window (CLI chat still works) |

## Architecture

- **Service layer** (`pingme/service.py`): one `PingMeService` object that owns
  settings, database, scheduler, and exposes the operations the CLI commands do today
  (ingest, brief, relogin, grades import/confirm, senders, allowlist, chat, status).
  CLI and UI both call it; no business logic in either front end.
- **Local UI**: FastAPI app bound to `127.0.0.1` on a random port with a per-launch
  token, shown in a native window with `pywebview`. Plain HTML + a little JS (htmx or
  vanilla) for v1 of the desktop app; this is also the base for the PRD's v2 web UI.
- **Background**: `BackgroundScheduler` (not blocking) inside the app process. Tray
  icon with `pystray`: Open PingMe, Send today's brief now, Sign in to Moodle, Pause,
  Quit. Status colour: green ok, amber stale data, red sign-in needed.
- **Start at login**: Windows registry Run key (HKCU) / macOS LaunchAgent, toggle in
  Settings, on by default.
- **Packaging**: PyInstaller one-folder build, Inno Setup installer for Windows,
  `.app` + `.dmg` for macOS later. GitHub Actions builds on a version tag and attaches
  the installers to a GitHub Release. The app checks Releases for updates and shows
  a banner (no auto-install in this phase).

## Setup wizard

1. **Welcome and privacy**: what PingMe reads, that it runs only on this computer,
   that it never stores the UPEI password, and the UPEI policy note.
2. **Sign in to Moodle**: opens the browser window; the student completes Microsoft
   MFA; the wizard shows the courses it found as confirmation.
3. **Calendar feed**: generated automatically from the session via
   `calendar/export.php` (all events, recent and upcoming); paste field as fallback.
4. **Where to send briefs**: recipient address, plus how to send (see open decision 1).
   "Send a test email" button.
5. **Schedule**: daily time (default 07:00), weekly day/time (default Sun 19:00),
   timezone (default from the OS).
6. **Optional extras**, each skippable and available later in Settings:
   - Claude API key for written summaries and chat (open decision 2).
   - Grade weights from course outlines (existing `grades import` flow, as a screen).
   - Professor email via the PingMe Gmail + Outlook redirect rule (existing flow,
     with the sender list shown and a copy button).
7. **Done**: runs a first ingestion with progress, shows the first daily brief preview.

## Main window (after setup)

- **Today**: the same content as the daily brief, live.
- **This week**: the weekly brief view, ranked.
- **Chat**: existing chat agent, citations rendered as links to items.
- **Status**: last run per source, session state, next brief time, recent errors,
  "Open log folder".
- **Settings**: everything from the wizard, editable; export and delete all data.

## Known limits to state plainly in the app

- The computer must be on. If it is asleep at 7:00, the brief sends when it wakes
  (existing 3 h misfire grace); after that window, it is skipped and noted.
- Unsigned builds trigger Windows SmartScreen and macOS Gatekeeper warnings until
  the app is code-signed.
- The Moodle session expires periodically; the student has to approve MFA again.

## Open decisions

1. **How briefs are sent.** Options:
   a. Student's own Gmail with an app password (works today, but app passwords need
      2-Step Verification and are a setup hurdle).
   b. A small relay you host (e.g. Resend) that only sends the finished brief; easiest
      for students, but brief contents pass through your server.
   c. Desktop notification + in-app brief only, email optional.
   Recommended for the beta: **a + c** (notification always, email if configured).
2. **Claude API key.** Students will not have one. Recommended for the beta: optional;
   without it, briefs send without the written summary and chat is disabled with a
   clear note. Decide later whether to offer a hosted proxy.
3. **macOS in the first release?** Recommended: Windows first, macOS after the beta.

## Phases

1. Per-user data folder, keychain secrets, settings file, migration from `.env`.
2. System browser for Playwright, Chromium fallback.
3. Service layer; CLI refactored onto it.
4. Local UI shell (FastAPI + pywebview), Status and Settings screens.
5. Setup wizard, including automatic calendar URL.
6. Today, This week, and Chat screens.
7. Tray, background scheduler, start at login, notifications.
8. Packaging, installer, release workflow, update check.
9. Beta with 3-5 UPEI students; feedback form; fix list.

Each phase is one branch and one PR, with tests, `ruff check`, and `ruff format`
passing, following the existing commit style.

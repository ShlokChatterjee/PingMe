# PingMe

PingMe is a single-user background agent for a UPEI student. It watches Moodle and
the email your professors send, remembers what changed, and emails you two briefs:

- **Daily brief, 7:00 AM**: what is due today and tomorrow, deadlines that moved
  ("A3 moved from Fri to Wed"), new announcements, overnight professor emails
  summarized by course, crunch warnings, and a note when any data is stale.
- **Weekly brief, Sunday 7:00 PM**: everything due in the next 7 days, ranked by
  urgency and grade weight, plus calendar events and the week's changes.

There is also a command-line chat: "What's due this week?", "Which week this month
is the heaviest?", "What did my MATH 2920 professor say about the midterm?"

All times are `America/Halifax`, so daylight time is handled.

## How it works

```mermaid
flowchart TB
  M[Moodle pages - saved browser session] --> I[Ingestion every 3 h]
  ICS[Moodle calendar .ics - no login] --> I
  OL[UPEI Outlook] -->|filtered redirect rule| G[PingMe Gmail inbox]
  G --> I
  I --> H[(SQLite: items + change history)]
  H --> D[Daily brief 7 AM]
  H --> W[Weekly brief Sun 7 PM]
  H --> C[CLI chat]
  S{Moodle session expired?} -->|yes| R[Email you + one-tap MFA re-login]
```

UPEI requires Microsoft MFA on every fresh login, has no student Moodle API, and
blocks Outlook IMAP and Graph. So PingMe:

- **Never logs in by itself.** It reuses a saved Moodle browser session and, when
  that expires, emails you a single command that opens a browser for you to approve
  MFA. Meanwhile the Moodle calendar feed keeps due dates current.
- **Never touches Outlook.** An Outlook rule redirects mail from your teachers and
  a short allowlist to a dedicated PingMe Gmail. PingMe reads that inbox.
- **Keeps a change history,** not just the latest state, so it can say what moved.
- **Ranks by grade weight** you confirm once per semester from your course outlines.
- **Uses Claude only for writing.** Briefs are assembled from the database; Claude
  writes the summary paragraph and one-line email summaries. If Claude is
  unreachable, the brief still goes out.

More detail: [Docs/Architecture.md](Docs/Architecture.md). Requirements and
decisions: [docs/plans/2026-12-15-001-feat-pingme-v1-plan.md](docs/plans/2026-12-15-001-feat-pingme-v1-plan.md).

## Install (students)

1. Download **PingMe-Setup-x.y.z.exe** from the latest
   [GitHub Release](https://github.com/ShlokChatterjee/PingMe/releases/latest)
   (Windows 10 or 11).
2. Run it. It installs for your Windows account only, so it doesn't ask for an
   administrator password.
3. **Windows SmartScreen warning.** PingMe isn't code-signed yet, so Windows may show
   "Windows protected your PC". Click **More info**, check that the app is
   `PingMe-Setup-x.y.z.exe` (publisher: Unknown publisher), then **Run anyway**. If
   your browser warns that the download is uncommon, choose **Keep**. Only do this
   for a file you downloaded from the Releases page above.
4. PingMe opens the setup wizard: sign in to Moodle (approve the MFA prompt), check
   the calendar feed it finds for you, choose where briefs go, and set the schedule.

After setup, PingMe lives in the tray and starts when you sign in to Windows (you can
turn that off in Settings). When a new version is out, a banner in the window links
to its download page; run the new installer over the old one and your data stays.
To remove PingMe, use Settings, Delete all data first if you want your data gone,
then uninstall it from Windows Settings, Apps. Uninstalling keeps your data in
`%LOCALAPPDATA%\PingMe` in case you reinstall.

Beta testers: see [Docs/beta-testers.md](Docs/beta-testers.md) for what to expect
and how to report problems (Settings, Send feedback opens a prefilled GitHub issue
with personal data removed; issues are public).

Your computer has to be on (or wake up) for briefs to go out: a brief missed while it
slept is sent within 3 hours of waking, and skipped after that.

## Desktop window

```bash
python -m pingme app              # PingMe in a window
python -m pingme app --no-window  # serve it and print a one-time address instead
python -m pingme app --hidden     # start in the tray only (what start at login runs)
```

The app keeps running in the tray when you close the window; only **Quit** in the
tray menu ends it. The tray icon is green when everything is up to date, amber when
data is stale or a source keeps failing, and red when Moodle needs a sign-in. Its
menu has Open PingMe, Send today's brief now, Sign in to Moodle, Pause (no checks or
scheduled briefs until you untick it) and Quit. Only one copy runs per data folder:
launching it again shows the open window, and `pingme run` refuses to start next to
it, so no brief goes out twice.

PingMe starts at login, hidden in the tray (a `HKCU\...\Run` value on Windows, a
LaunchAgent on macOS). It is on by default; turn it off under Settings, Desktop. It
is never registered in dev mode or with `--data-dir`.

Desktop notifications appear when a brief is ready (every brief, whether or not
email is set up; click to open it), when the Moodle sign-in expires (click to sign
in again), and when a new teacher appears (click to see the Outlook address list).
Without email, briefs reach you only as notifications and in the window.

The first time, the window opens the setup wizard; it reappears until you finish
it. After that it has:

- **Today**: the daily brief as of now (due today and tomorrow, changes, emails),
  rebuilt every time you look.
- **This week**: the weekly brief, with deadlines ranked by urgency and grade weight.
- **Chat**: ask questions in plain English; cited items like `#42` open beside the
  answer.
- **Status** and **Settings** (below).

Click any item to see its details; "Open in Moodle" opens its page in your browser.
Without a Claude API key, Today and This week have no summary paragraph (and neither
do the emailed briefs), and Chat explains how to turn it on.

Status shows each source's last run and errors, the Moodle sign-in state, and the
next brief times. Settings shows every setting (secrets are never shown). Settings can export
your data to a zip in Downloads (without secrets or the Moodle sign-in) or delete
everything PingMe stored. The page is served only on `127.0.0.1` with a secret that
changes every launch.

## Chat

```bash
python -m pingme chat
python -m pingme chat --redact    # email bodies are never sent to Claude
```

Answers cite the items they used, like `[#42]`.

## Running as a service (Linux or Raspberry Pi)

`/etc/systemd/system/pingme.service`:

```ini
[Unit]
Description=PingMe academic agent
After=network-online.target
Wants=network-online.target

[Service]
User=pi
WorkingDirectory=/home/pi/PingMe
# A headless Pi usually has no keychain: keep secrets in .env and data in ./data.
Environment=PINGME_DEV=1
ExecStart=/home/pi/PingMe/.venv/bin/python -m pingme run
Restart=on-failure
RestartSec=60

[Install]
WantedBy=multi-user.target
```

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now pingme
journalctl -u pingme -f
```

### Re-login on a headless Pi

The Pi has no screen for the login window. When PingMe emails you that the Moodle
session expired, run this on your laptop (with the repository installed):

```bash
python -m pingme relogin --output moodle.json
scp moodle.json pi@raspberrypi.local:PingMe/data/browser_state/moodle.json
```

PingMe sees the newer session file and resumes Moodle at the next cycle. Until then,
briefs keep going with the calendar feed and email, and say Moodle is stale.

## Configuration

The calendar URL, Gmail app password, and Claude key live in the OS keychain (service
`PingMe`). The two email addresses and everything else live in `settings.json` in the
data folder, using the same sections as `config.example.yaml`: ingestion interval,
brief times, crunch thresholds (default: 3 or more items, or 15% or more of your grade,
due within 48 hours in the next 10 days), retry counts, models, and file paths
(relative paths are inside the data folder). The five variables in `.env.example`
can also be set as environment variables, which take priority.

### Coming from `.env` and `config.yaml`

The first time a command runs outside dev mode in a folder holding `.env`,
`config.yaml`, or `data/`, PingMe copies them in once: secrets to the keychain,
addresses and settings to `settings.json`, and the files in `data/` to the data
folder. It prints what moved; the originals are left for you to delete (`.env` holds
secrets in plain text). `python -m pingme migrate --from PATH` imports from another
folder.

### Dev mode

`PINGME_DEV=1` keeps the repository layout: `./data`, and `.env` and `config.yaml`
read from the working directory (on top of the keychain and `settings.json`).
`--env-file` and `--config` read a specific file in either mode. Tests never touch
the real keychain or data folder.

## Privacy and UPEI policy

- Only mail from your teachers and allowlisted senders leaves UPEI, and only that
  mail can reach Claude. Everything else stays on your machine.
- Your UPEI password is never stored. PingMe keeps only the browser session you
  create, in a git-ignored file. Protect the machine running PingMe and the PingMe
  Gmail (2-Step Verification).
- Logs and error messages mask the Gmail app password, the Claude key, and the
  calendar URL.
- **Check UPEI's IT acceptable-use policy before relying on PingMe.** Redirecting
  university mail to an external account and automated Moodle access are technically
  possible, but whether policy allows them has not been verified.

## Development

### Developer setup (from source)

You need Python 3.11+, a computer with a screen for the Moodle login, and about
twenty minutes.

Students should use the installer (see [Install (students)](#install-students));
this is for working on PingMe itself. The easiest way is the setup wizard: install
(step 1), then run `python -m pingme app`. On first run the window walks you
through signing in to Moodle, connecting the calendar feed (generated for you),
where briefs go with a test email, the schedule, optional extras, and a first check
with a preview of your daily brief. The steps below do the same from the command
line.

#### 1. Install

```bash
git clone https://github.com/ShlokChatterjee/PingMe.git
cd PingMe
python -m venv .venv
source .venv/bin/activate        # Windows: .venv\Scripts\activate
pip install -e ".[dev]"
playwright install chromium
```

PingMe keeps its database, Moodle session, outlines, log, and `settings.json` in your
user data folder (`%LOCALAPPDATA%\PingMe` on Windows, `~/Library/Application
Support/PingMe` on macOS, `~/.local/share/PingMe` on Linux). Secrets go to the OS
keychain (Windows Credential Manager, macOS Keychain). `python -m pingme settings show`
prints the folder and what is set, never a secret. `--data-dir PATH` uses another
folder.

Each value below is stored with `python -m pingme settings set NAME`, which prompts
for it (secrets without echoing) and saves it in the right place.

#### 2. Create the PingMe Gmail

1. Create a new Gmail account just for PingMe (it will hold copies of your course
   mail, so do not reuse a personal one).
2. Turn on **2-Step Verification** (Google Account > Security).
3. Create an **app password** (Google Account > Security > App passwords).
4. In Gmail settings, make sure **IMAP access** is on.
5. Store `GMAIL_ADDRESS`, `GMAIL_APP_PASSWORD`, and `BRIEFING_RECIPIENT` (the inbox
   where you want briefs, such as your personal email; not the PingMe Gmail):
   `python -m pingme settings set GMAIL_APP_PASSWORD`, and so on.

#### 3. Moodle calendar feed

The setup wizard gets this address for you from your Moodle sign-in. By hand, in Moodle: **Calendar > Export calendar**, choose *All events* and a range of
*Recent and next 60 days*, then **Get calendar URL**. Store it with
`python -m pingme settings set MOODLE_ICS_URL`. It contains a private token, so treat it like a password; if it
leaks, regenerate it in the same place.

#### 4. Claude API key

Create an API key in the [Claude Console](https://platform.claude.com) and store it
with `python -m pingme settings set LLM_API_KEY`. Briefs use Claude Haiku 5.5 and
grade extraction uses Claude Sonnet 5.5; both are configurable in `settings.json`. Without a key, briefs still send,
without the written summary.

#### 5. First Moodle login

```bash
python -m pingme relogin
```

A browser window opens at Moodle. Log in, approve the MFA prompt, and the window
closes by itself once your dashboard loads. The session is saved to
`data/browser_state/moodle.json`, a live credential that is git-ignored.

PingMe opens UPEI's Moodle at `https://moodle31.upei.ca`. If UPEI moves it, set
`moodle.base_url` in `config.yaml`; when a login times out, `relogin` prints the
address the browser reached.

#### 6. First ingestion

```bash
python -m pingme ingest --once
```

You should see a line per source, for example
`moodle: 23 items, 23 new, 0 modified, 0 removed`.

#### 7. Grade weights and teacher emails (once per semester)

```bash
python -m pingme grades import
```

For each course, PingMe finds the outline on the course page and reads it. It
proposes a grade breakdown with a weight for each Moodle assignment; confirm, edit,
or skip each course. Only confirmed weights affect ranking; unconfirmed courses are
ranked by due date. Use `--file outline.pdf --course "CS 2910"` for an outline you
downloaded yourself, and `grades show` to review.

The same pass records the instructors and TAs the outline names, with their email
addresses. UPEI Moodle shows students few teachers and no addresses, so outlines
are where the sender list gets them. An address is kept only if it is written in
the outline.

#### 8. The Outlook redirect rule

```bash
python -m pingme allowlist add registrar@upei.ca --label registrar   # optional extras
python -m pingme allowlist add coop.upei.ca --label "co-op office"   # a whole domain
python -m pingme senders
```

`senders` prints your teachers' addresses plus the allowlist. In Outlook on the web:
**Settings > Mail > Rules > Add new rule**:

- Condition: **From**, paste the addresses.
- Action: **Redirect to** your PingMe Gmail. Use *Redirect*, not *Forward*: a
  redirect keeps the professor as the sender, which is how PingMe tags mail by course.

Teachers with no known address are listed separately; add them with
`allowlist add <address> --label "<course>"`. When a new teacher or address appears
(in Moodle or a re-imported outline), PingMe emails you and notes it in every brief
until you run `senders` again.

#### 9. Preview, then run

```bash
python -m pingme brief daily --dry-run   # print the brief without sending
python -m pingme brief daily             # send one now
python -m pingme run                     # start the scheduler
```

`run` ingests immediately, then every 3 hours, and sends the briefs on schedule.
Before each brief, if the last ingestion is more than an hour old, it runs a fresh
one (with a 5-minute limit).

### Tests and lint

```bash
pytest                  # never contacts UPEI, Gmail, Claude, or GitHub
ruff check .
ruff format --check .
```

### Building the installer

```bash
pip install -e ".[build]"
pyinstaller packaging/pingme.spec --noconfirm   # dist/PingMe/PingMe.exe, one folder
dist/PingMe/PingMe.exe selfcheck                # bundled files, wizard, keychain, browser driver
iscc /DAppVersion=0.1.0 packaging/pingme.iss    # dist/installer/PingMe-Setup-0.1.0.exe (Inno Setup 6)
```

`selfcheck` also works from source (`python -m pingme selfcheck`) and is a quick way
to see what is missing on a student's machine. To release, bump `__version__` in
`pingme/__init__.py`, merge, then push a matching tag (`git tag v0.2.0 && git push
origin v0.2.0`). The Release workflow builds and tests the installer (install,
self-check, uninstall) and attaches it to a new GitHub Release. Pull requests that
touch `packaging/` run the same build without releasing. The app checks the latest
Release once a day and shows a banner when a newer one is out; it never installs
anything itself (turn the check off under Settings, App updates).

The Moodle fixtures in `tests/fixtures/moodle/` follow standard Moodle 4.x markup,
not captures of UPEI's Moodle. Before trusting live scraping, replace them with
sanitized captures and adjust `pingme/sources/selectors.yaml` until the parser tests
pass (see `tests/fixtures/moodle/README.md`).

Chat quality is checked by hand against `tests/eval/questions.yaml` (target: 90%
correct on live data).

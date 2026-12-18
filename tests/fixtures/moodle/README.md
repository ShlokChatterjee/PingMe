# Moodle fixtures

These files follow standard Moodle 4.x markup and AJAX response shapes. They are
**not** captures of UPEI's Moodle. Before relying on live scraping, replace them
with sanitized captures from UPEI (names, emails, and IDs changed) and adjust
`pingme/sources/selectors.yaml` until `tests/sources/test_moodle_parser.py` passes.

Capture with PingMe itself, using the saved session:

```bash
python -m pingme relogin     # once, if the session has expired
python -m pingme capture     # writes data/captures/<time>/ (git-ignored)
```

`capture` runs the real scraper, saves every page and AJAX reply it reads, and
replaces names, email addresses, profile ids, and the session key. Its
`capture_report.txt` shows what parsed for each course. Read every file before
copying it here: names written inside free text (an announcement title, a course
description) are not caught automatically.

## Calendar export

- `calendar_export_form_standard.html`, `calendar_export_url_standard.html`:
  standard Moodle markup for Calendar > Export calendar, before and after
  **Get calendar URL**.
- `calendar_export_form_upei.html`, `calendar_export_url_upei.html`: real UPEI
  captures (December 2026) of the same two pages, trimmed to `#region-main`.
  `capture` also scrubs the calendar `authtoken`, user ids in addresses and form
  fields, and user picture context ids. The token in the address reads
  `AUTHTOKEN`.

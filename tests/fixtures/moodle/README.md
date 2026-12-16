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

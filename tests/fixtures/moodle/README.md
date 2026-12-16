# Moodle fixtures

These files follow standard Moodle 4.x markup and AJAX response shapes. They are
**not** captures of UPEI's Moodle. Before relying on live scraping, replace them
with sanitized captures from UPEI (names, emails, and IDs changed) and adjust
`pingme/sources/selectors.yaml` until `tests/sources/test_moodle_parser.py` passes.

Capture with a logged-in browser: save the page HTML (Ctrl+S, "HTML only") for
the dashboard, a course page, `mod/assign/index.php?id=…`, the Announcements
forum, and `user/index.php?id=…`; copy AJAX responses from the browser's
network tab (`lib/ajax/service.php`).

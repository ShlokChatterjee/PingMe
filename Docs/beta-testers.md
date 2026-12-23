# PingMe beta: guide for testers

Thanks for trying PingMe. It watches your UPEI Moodle courses (and, if you want, the
email your teachers send) and gives you a short brief every morning and a plan for
the week on Sunday evening. This beta is a small group of 3–5 UPEI students, and the
point is to find out what breaks, what confuses people, and what's actually useful.

It takes about 15 minutes to set up. You need a Windows 10 or 11 computer that's on
most mornings.

## Before you start

- **UPEI policy.** UPEI hasn't confirmed whether automated Moodle access and
  forwarding university email to another account are allowed. The app says this in
  its first screen too. Only take part if you're comfortable with that.
- **Your data stays on your computer.** PingMe never sees or stores your UPEI
  password. You sign in to Moodle yourself; PingMe keeps only the signed-in session,
  in `%LOCALAPPDATA%\PingMe`. Passwords and keys go in Windows Credential Manager.
- **What leaves your computer:** the briefs PingMe emails to you (if you set up
  email), the course emails and summaries sent to Claude (only if you add a Claude
  API key), and a once-a-day check of GitHub for a new version number. Nothing is
  sent to the PingMe developers unless you send feedback yourself.

## 1. Install

1. Download **PingMe-Setup-x.y.z.exe** from the
   [latest release](https://github.com/ShlokChatterjee/PingMe/releases/latest).
2. Run it. It installs for your Windows account only, so it won't ask for an
   administrator password.
3. **"Windows protected your PC".** PingMe isn't code-signed yet, so SmartScreen
   warns about it. Click **More info**, check the file is `PingMe-Setup-x.y.z.exe`,
   then **Run anyway**. If your browser says the download is uncommon, choose
   **Keep**. Only do this for the file from the release page above.
4. Leave **Launch PingMe** ticked at the end.

## 2. First-run setup

The setup wizard opens by itself. You can go back to any step, and if you close the
window halfway, it picks up where you left off next time.

1. **Welcome.** What PingMe reads and the privacy notes above.
2. **Moodle.** A browser window opens at UPEI Moodle. Sign in as usual and approve
   the Microsoft MFA prompt. The window closes once your dashboard loads, and PingMe
   lists the courses it found. Check they're yours and complete.
3. **Calendar.** Click **Get my calendar address** and PingMe finds Moodle's private
   calendar feed for you. This keeps due dates current even when your Moodle sign-in
   expires. (Paste it yourself only if that fails.)
4. **Email (optional for the beta).** Emailed briefs need a separate Gmail account
   for PingMe and a Gmail app password, which needs 2-Step Verification. If that's
   too much hassle, skip it: every brief also shows as a desktop notification and in
   the app's **Today** and **This week** screens. Telling us whether you'd bother
   with this step is useful feedback.
5. **Schedule.** Daily brief at 7:00 AM and weekly brief Sunday at 7:00 PM by
   default; change them if you like.
6. **Extras (optional).** A Claude API key adds a written summary to each brief and
   turns on Chat. Grade weights and professor email need more setup, so try them
   only if you're keen.
7. **First check.** PingMe reads Moodle and your calendar for the first time (a
   minute or two) and shows a preview of your daily brief.

## 3. What to expect

- **PingMe lives in the tray** (the round "P" icon near the clock; it may be under
  the **^** arrow). Closing the window doesn't quit it; use **Quit** in the tray
  menu. It starts when you sign in to Windows, which you can turn off in Settings.
- **Tray colour:** green means up to date, amber means data is out of date or a
  source keeps failing, red means Moodle needs you to sign in again.
- **It checks every 3 hours** while the computer is on. Your briefs arrive at the
  scheduled times; if the computer was asleep, the brief goes out when it wakes
  (within 3 hours), and is skipped after that.
- **Moodle sign-ins expire** every so often (days to weeks). You'll get a
  notification and a red icon; click the notification, or choose **Sign in to
  Moodle** in the tray, and approve MFA again. Due dates from the calendar feed
  keep working in the meantime.
- **Notifications** appear when a brief is ready, when Moodle needs a sign-in, and
  when PingMe finds a new teacher.
- **New versions:** a blue banner in the window links to the download page. Run the
  new installer over the old one; your setup stays.

### Known rough edges

- Some messages still mention commands like `python -m pingme relogin`; use the tray
  menu instead.
- PingMe may run its first check while you're still in the setup wizard. Errors on
  the Status screen during setup are expected.
- Teachers' email addresses are often missing from Moodle, so professor email may
  only cover some of your courses.
- It's Windows only for now.

## 4. Reporting problems and ideas

Please report anything that's broken, confusing, late or wrong, and what you liked.
Small things count.

1. In PingMe, open **Settings** and scroll to **Send feedback**.
2. Open **What will be included** to see exactly what gets sent: the PingMe version,
   Windows version, which setup steps are done, and the most recent warnings and
   errors from PingMe's log. Email addresses, links, names, course codes, quoted
   text and your folders are replaced with placeholders such as `<email>` or
   `<course>`.
3. Click **Send feedback**. A feedback form opens on GitHub in your browser, already
   filled in. You need a free GitHub account to submit it.
4. Describe what happened, read the whole form, delete anything you'd rather not
   share, and submit.

**GitHub issues are public.** Never paste course content, emails, grades, or
names, and don't attach screenshots that show them.

If you can't use GitHub, or the problem is too personal to post, message the
developer directly instead. If PingMe itself won't start, open
`%LOCALAPPDATA%\PingMe\pingme.log` in Notepad, check it for anything personal, and
send the last 30 lines or so.

### Leaving the beta

1. In **Settings, Your data**, choose **Delete all data**. This removes everything
   PingMe stored, including the saved Moodle sign-in and the keys in Credential
   Manager.
2. Uninstall PingMe from **Windows Settings, Apps**.
3. If you made a PingMe Gmail or an Outlook redirect rule, delete those too.

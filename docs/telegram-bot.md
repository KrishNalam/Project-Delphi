# The Telegram bot (optional)

`bot.py` is another way to start the same two parts: each digest lands on your phone, and you tap **Apply**.
It uses the same search, form filler, database and lock as `jobs.py`.

## Setup

```
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
.venv/bin/playwright install --with-deps chromium chrome   # Chrome needs sudo; apt upgrade keeps it patched
cp .env.example .env && cp profile.example.yaml profile.yaml   # fill both in
```

1. Message [@BotFather](https://t.me/BotFather), `/newbot`, put the token in `.env`.
2. `.venv/bin/python bot.py`, send `/start` to your bot, put the chat id it replies with in `.env`, stop it (Ctrl-C).
3. `.venv/bin/python bot.py --check` lists anything still missing (keys, profile fields, resume, browser).
4. Send `/digest` to try it.

## Keep it running

```
./deploy.sh                       # checks the setup, then installs and starts the service from this folder
journalctl --user -u delphi -f    # logs
```

`deploy.sh` installs the bot as `delphi.service`. If that name already runs your daily `jobs.py find`, don't run it: it would
replace it.

It starts on boot, restarts within a minute if it crashes, and keeps running after you log out. Re-run
`./deploy.sh` after pulling changes.

Nothing needs to stay open, but the machine has to be on. `DIGEST_HOUR=8,17` sends two a day. If it was asleep
at a digest hour, that digest goes out within an hour of waking up.

## Commands

| | |
|---|---|
| `/digest` | search now |
| `/country canada\|usa\|both` | where to look |
| `/count 5-10` | jobs per digest |
| `/pause`, `/resume` | stop / restart the scheduled digests |
| `/apply <link> [<link> …]` | apply to any postings, e.g. ones you found yourself or want to redo (in turn) |
| `/auto 8`, `/auto off` | apply to digest picks scoring 8/10+ without a tap (sites the bot can fill only) |
| `/status` | what it's doing now, queue, settings, counts |
| `/prep` | answer the common form questions (start date, relocation, pay, …) once, up front |
| `/answers`, `/answers 3 <text>`, `/forget 3` | see, change or delete the answers it reuses on forms |
| `/block <company or word>`, `/unblock` | never show (or auto-apply to) a company, or titles with a word, e.g. `/block phd`. Digest jobs have a 🚫 Company button too |
| `/applied` | latest rows of `applied.csv` |
| `/cost` | Claude spend: last 30 days, average per digest and per application |
| `/week` | this week's applications, and the ones it couldn't finish with their links (also sent Sunday evenings) |

## Phone view

Set `VNC_PASSWORD` in `.env` (max 8 characters) after `sudo apt install xvfb x11vnc novnc`. The bot's
browser then runs on a virtual screen, and the "Submit this?" and "stuck" messages carry a link that opens
it in your phone's browser, where you can scroll, fix a field or finish the form. The link works on your home
Wi-Fi. For anywhere else, install [Tailscale](https://tailscale.com) on the computer and phone and set
`PHONE_VIEW_HOST` to the computer's Tailscale name.

## Hands-off mode

`/auto 8` makes each digest apply to its picks scoring 8/10 or more by itself, one at a time. With
`CONFIRM_BEFORE_SUBMIT=1` you still get each filled form to approve; set it to `0` in `.env` to have them
submitted without asking. Run `/prep` first so the common questions are already answered. Questions it can't
answer from your profile or `answers.json` still come to you; after `ANSWER_TIMEOUT_HOURS` (default 6) without
a reply it hands that one to you and moves on, so answer a few early on and it needs you less and less.

It's built to be left alone: a failed search (network, API) is retried every hour, applications cut off by a
restart come back with an Apply-again button (or "it may have gone through" if it was mid-Submit), a frozen
page is stopped by a watchdog, a source that suddenly returns nothing gets a warning, and `/week` lists anything
that still needs you.

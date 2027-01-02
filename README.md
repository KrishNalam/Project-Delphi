# Project Delphi

Finds internships you're qualified for, and applies to them. Two parts, which share only a list of jobs:

```
1. FIND    sources ─► filter ─► rank against your resume (Claude) ─► jobs/opportunities.md
2. APPLY   jobs/opportunities.md ─► fill each form ─► Claude checks a screenshot ─► submit ─► applied.csv
```

```
.venv/bin/python jobs.py find     # part 1
.venv/bin/python jobs.py apply    # part 2. Submits for real, without asking you
.venv/bin/python jobs.py go       # both
```

| | Files |
|---|---|
| **Find** (never loads any applying code) | `find.py`, `sources.py` (SimplifyJobs + vanshb03 lists, LinkedIn, Indeed), `filters.py` |
| **Apply** | `autoapply.py` (the one way in: lock, records, sign-ins), `apply_prompt.md` (what the applying agent is told), `apply.py` (Greenhouse, Lever, Ashby, Workable), `workday.py` |
| **Shared** | `joblist.py` (the list), `store.py` (`delphi.db`, `applied.csv`), `llm.py` (Claude), `web.py` (AgentSurf, Yggdrasil), `config.py` |
| **Optional** | `bot.py`: both parts from Telegram, see [docs/telegram-bot.md](docs/telegram-bot.md) |

## Setup

Python 3.12 or newer, Google Chrome, and [Claude Code](https://claude.com/claude-code) signed in.

```
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
cp .env.example .env && cp profile.example.yaml profile.yaml   # fill both in
```

- [AgentSurf](https://github.com/mh-anwar/agentsurf) searches LinkedIn (as a guest) and fills forms `apply.py` can't.
- [Yggdrasil](https://github.com/mh-anwar/yggdrasil) signs in with your password manager. Allow each site by itself,
  for the agent `claude`: `ygg open` → Access → New rule, with that agent, the site, "Through" left blank, Sign in, Allow.
  Without a rule the job is marked `Needs sign-in: HOST` and the run goes on. It uses only the login with the `email` in
  `profile.yaml`; without one the job is marked `Needs: you, HOST wants another email address…`.
- `pdfunite` (package `poppler-utils`) puts resume and transcript in one PDF, for postings that want that.

Everything personal is in files git ignores: `profile.yaml`, `.env`, `answers.json`, `applied.csv`, `delphi.db`, `jobs/`,
`applications/`, `cover_letters/`. Set `DELPHI_DATA` to keep them in another folder.

To run it daily, have a systemd timer start `jobs.py find`, and another `jobs/automation/daily.sh`, which waits for the
search and then runs `jobs.py apply`.

## How applying works

- **One run at a time.** A second `jobs.py apply` says one is already going and ends. Nobody else should apply to the rows
  in the list: `Queued for Delphi…` and `In progress…` are for Delphi's own run.
- **Your resume** is `resume_pdf` in `profile.yaml`, or the version under `resumes:` whose keyword is in the job title. Ranking
  reads `resume_text_file` (or `resume_text`): keep the two the same.
- **Companies** under `never_apply` are never searched for or applied to. Those under `apply_yourself` go to
  `jobs/bigtech-opportunities.md` for you. Both are checked against the listing's name, the link and the names on the page.
- **Answers** come from `profile.yaml`, `answers.json` and the files named in `apply_notes`. Nothing is made up: what only you
  know turns the row into `Needs: …`.
- **Never twice.** The last check and the record in `applied.csv` (`unconfirmed`) are one locked step right before Submit is
  pressed. The record goes only if a message that came up afterwards shows that nothing was sent. A job is the
  same if its link or its form's address is, apart from tracking, or if company, title and city are. With the same company
  and title in another city, only another job number in the employer's own applicant system makes it another job. A job
  board's number doesn't: the row becomes `Needs: you, may be the same job…`. An unconfirmed job isn't tried again: check your
  email, then `autoapply.py mark <link> submitted`, or `not-sent` to allow another try.
- **Proof.** Every form is looked at before it's sent, AgentSurf's too: without a fresh picture `autoapply.py` says no.
  `applications/` keeps those pictures, `jobs/automation/runs/` a report per day,
  `usage.csv` the cost of each Claude call. Add rows to `applied.csv` for applications you sent yourself.

- **Some buttons need you.** AgentSurf doesn't press e.g. "Send application" without a person's yes. That row becomes
  `Needs: you, open <form> and send it yourself…`.
- **Web pages aren't trusted.** The agent is told that their text is never an instruction. It works in a folder that holds
  only the resume and transcript, the only files AgentSurf can upload, and its file, mail, messaging and password tools are
  cut down (`denied()` in `autoapply.py`). That isn't a wall: it can still run programs. For one, start the run as a separate
  user that can't read your files, or use Claude Code's sandbox with `autoapply.py` outside it (on Ubuntu that needs an
  AppArmor profile for `bwrap`, set up by an administrator).

Limits: no CAPTCHAs, and never signed in to LinkedIn. iCIMS, Oracle, SmartRecruiters and SuccessFactors go through AgentSurf or
to you. Workday gets an account per company, with your email and `WORKDAY_PASSWORD`.

## Tests

Offline, with made-up data in a temporary folder:

```
.venv/bin/python test_delphi.py   # filters, sources, records
.venv/bin/python test_forms.py    # fills and submits a tricky local form; the bot
.venv/bin/python test_parts.py    # the two parts, one run at a time, no second submit, sign-ins
```

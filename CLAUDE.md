# Delphi

Two parts: **find** (`find.py`) searches, ranks and adds jobs to `jobs/opportunities.md`. **Apply** (`autoapply.py`, which starts
an agent with `apply_prompt.md`) applies to that list. They share `joblist.py`, `store.py`, `llm.py`, `web.py`, `config.py`. Find
must not import applying code (a test checks it). See README.md.

## Job keywords
When the user says one of these, run it in this folder and report the result as a short table:
- **"find jobs"**: `xvfb-run -a .venv/bin/python jobs.py find`
- **"apply jobs"**: `xvfb-run -a .venv/bin/python jobs.py apply`
- **"jobs go"**: `xvfb-run -a .venv/bin/python jobs.py go`

Saying the keyword IS the go-ahead to submit. An apply run can take up to three hours: start it in the background, and read
`jobs/automation/runs/<today>.md` for the result. It also does the forms that need AgentSurf or a sign-in, so don't apply to
leftover rows yourself. If it says a run is already going, report that and stop: nobody else may apply to those rows, by hand or with AgentSurf.

## Rules
- Never apply outside `autoapply.py`: it holds the lock, the company lists and the record of what was sent.
- Never retry a row that says "Needs: check your email", and never touch companies in `never_apply` or `apply_yourself`.
- This repo is public. Names, employers, emails, resume text and keys belong only in ignored files (`profile.yaml`, `.env`, `jobs/`).
- Run the three test files before committing. They use made-up data, never your real files.

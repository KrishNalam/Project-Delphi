"""Part 2, applying: the one way in, for `jobs.py apply`, the 08:00 run (jobs/automation/daily.sh) and the bot.

run() takes the one apply lock and starts an agent with apply_prompt.md. It works through jobs/opportunities.md and
calls this file for each step, so that the rules below hold whatever it does:

    autoapply.py fill <job link> [--with-transcript]   fill the form, show it, submit it once approved. With the option,
                                                       the resume upload gets resume and transcript in one PDF
    autoapply.py signin <page link> <job link>         sign in with Yggdrasil in the user's browser
    autoapply.py mark <job link> submitting <form page link> <picture> [<picture> ...]
                                                       right before pressing Submit in AgentSurf, with pictures of the
                                                       filled form; says no if it mustn't be sent
    autoapply.py mark <job link> submitted             it went through: logged, and off the list
    autoapply.py mark <job link> not-sent [<picture>]  the site showed that nothing was sent (a run needs the picture)
    autoapply.py mark <job link> not-pressed <form page link> <picture>
                                                       AgentSurf wants a person's yes for the last button: for the user
    autoapply.py mark <job link> "Needs: ..."          set the row's Status

Never applied to: anything in applied.csv, a submit that was never confirmed, and the companies under never_apply and
apply_yourself in profile.yaml. That is checked again, and put on record, in one locked step right before each Submit.
"""
import asyncio
import contextlib
import fcntl
import json
import logging
import os
import re
import secrets
import shutil
import subprocess
import sys
import time
from datetime import date, datetime
from pathlib import Path

import apply
import joblist
import llm
import sources
import workday
from config import CODE, FROM_DOTENV, PROFILE, ROOT, env
from store import (MAYBE, already_applied, job_by_url, link_key, log_application, not_sent, refusal, save_job, set_status,
                   similar, submitting, unconfirmed)
from web import OTHER_ADDRESS, company_names, describe, direct_url, fetch, final_url, sign_in

log = logging.getLogger("apply")
LOCK = ROOT / "jobs/automation/lock"
# The agent's working folder, emptied at each start. AgentSurf uploads from and saves pictures to this folder only, so it
# holds nothing but the resume and transcript.
SCRATCH = ROOT / "jobs/automation/scratch"
RUN_LIMIT = 3 * 3600  # the whole run
FORM_LIMIT = 3600  # one form: a frozen page can hang the browser forever
ANSWER_LIMIT = 20 * 60  # one question, or the look at the form before Submit
CHECK_EMAIL = "Needs: check your email, Submit was pressed but never confirmed (see applied.csv)"


@contextlib.contextmanager
def apply_lock():
    """The lock file if nothing else is applying now, else None."""
    LOCK.parent.mkdir(parents=True, exist_ok=True)
    with open(LOCK, "a") as f:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield None
            return
        try:
            yield f
        finally:
            fcntl.flock(f, fcntl.LOCK_UN)


def run():
    """Apply to everything on the list. Returns the exit code: 0 also when another run is already at it."""
    with apply_lock() as lock:
        if not lock:
            print(f"An apply run is ALREADY GOING ({LOCK.read_text().strip() or 'just started'}), so this start did nothing.\n"
                  f"It applies to every row of {joblist.OUT} itself, also the ones that need AgentSurf or a sign-in.\n"
                  "Nobody else should apply to those rows, now or afterwards: one job could get two applications.\n"
                  f"Its results: {LOCK.parent}/runs/{date.today()}.md and {ROOT}/applied.csv.")
            return 0
        lock.truncate(0)
        lock.write(f"since {datetime.now():%Y-%m-%d %H:%M}")
        lock.flush()
        joblist.requeue(started=True)
        fill_scratch()
        prompt = (CODE / "apply_prompt.md").read_text()
        never = [*(PROFILE.get("never_apply") or []), *(PROFILE.get("apply_yourself") or [])]
        for name, value in {"CODE": CODE, "ROOT": ROOT, "PYTHON": sys.executable, "NEVER": ", ".join(never) or "(none)",
                            "NOTES": PROFILE.get("apply_notes") or "(none)"}.items():
            prompt = prompt.replace("{{" + name + "}}", str(value))
        # On the subscription and without our keys.
        agent_env = {k: v for k, v in os.environ.items() if k not in FROM_DOTENV and k != "ANTHROPIC_API_KEY"}
        agent_env.pop("AGENTSURF_FILES", None)
        agent_env["DELPHI_APPLY_RUN"] = "1"
        # The agent holds the lock too: if only this process is killed, no second run starts beside it.
        agent = subprocess.Popen(["claude", "-p", prompt, "--dangerously-skip-permissions", "--model", llm.MODEL,
                                  "--settings", json.dumps({"permissions": {"deny": denied()}})],
                                 cwd=SCRATCH, env=agent_env, stdin=subprocess.DEVNULL, pass_fds=[lock.fileno()])
        try:
            return agent.wait(timeout=RUN_LIMIT)
        except subprocess.TimeoutExpired:
            print(f"Stopped after {RUN_LIMIT / 3600:g} hours.")
            return 124
        finally:
            if agent.poll() is None:
                agent.terminate()
                try:
                    agent.wait(timeout=20)
                except subprocess.TimeoutExpired:
                    agent.kill()
                    agent.wait()
            joblist.requeue(started=False)


def denied():
    """What the agent can't do although it runs unattended: these rules hold with --dangerously-skip-permissions too. It
    reads web pages, so it gets no secrets, no way to send mail, and no password tools besides `signin` here. This
    covers its file tools and plain commands like cat; a program it writes itself could still read a file."""
    secret = [f"/{ROOT}/.env*", f"/{CODE}/.env*", "~/.ssh/**", "~/.gnupg/**", "~/.aws/**", "~/.netrc", "~/.claude.json",
              "~/.claude/.credentials.json", "~/.config/yggdrasil/**", "~/.local/share/delphi-rollback/**",
              "~/.local/state/yggdrasil/**", "~/.config/gh/**", "//**/*.kdbx"]
    fixed = [f"/{CODE}/*.py", f"/{CODE}/apply_prompt.md", f"/{ROOT}/profile.yaml", f"/{ROOT}/applied.csv"]  # mark writes it
    # Nothing that reaches other people, sessions or agents, on whatever server it is. Reading mail stays, for the codes.
    outward = [f"mcp__*__{verb}*" for verb in (
        "send", "reply", "forward", "create", "delete", "trash", "untrash", "update", "label", "unlabel", "apply", "mark",
        "unmark", "download", "post", "publish", "share", "comment", "invite", "schedule", "add", "upload", "write", "edit",
        "list_events")]
    servers = [f"mcp__{name}__*" for name in ("yggdrasil", "claude-code-remote", "t3-code", "claude_ai_Claude_Docs")]
    tools = ["Agent", "Workflow", "SendMessage", "SendToProject", "SendToProjectContext", "SendUserFile", "SendUserMessage",
             "PushNotification", "ListAgents", "RemoteTrigger", "CronCreate", "CronDelete", "CronList", "ScheduleWakeup",
             "TeamCreate", "Artifact", "ArtifactComments", "ArtifactData", "SavePlugin", "Skill", "EnterWorktree",
             "Bash(claude *)", "Bash(gh *)", "Bash(mail *)", "Bash(sendmail *)"]
    return [*(f"Read({p})" for p in secret), *(f"Edit({p})" for p in fixed), *outward, *servers, *tools]


def both_in_one():
    """<resume>_and_Transcript.pdf in the scratch folder, for postings that want both in one file."""
    resume, transcript = (Path(PROFILE.get(k) or "").expanduser() for k in ("resume_pdf", "transcript_pdf"))
    if not (resume.is_file() and transcript.is_file()):
        raise RuntimeError("profile.yaml needs resume_pdf and transcript_pdf for that")
    SCRATCH.mkdir(parents=True, exist_ok=True)
    path = SCRATCH / f"{resume.stem}_and_Transcript.pdf"
    subprocess.run(["pdfunite", resume, transcript, path], check=True, capture_output=True, timeout=60)
    return path


def fill_scratch():
    """Empty the agent's folder and put in the only files it may upload."""
    SCRATCH.mkdir(parents=True, exist_ok=True)
    for old in SCRATCH.iterdir():
        if old.is_file():
            old.unlink()
    for pdf in [PROFILE.get("resume_pdf"), PROFILE.get("transcript_pdf"), *(r["pdf"] for r in PROFILE.get("resumes") or [])]:
        if pdf and (path := Path(pdf).expanduser()).is_file():
            shutil.copy(path, SCRATCH / path.name)
    try:
        both_in_one()
    except Exception as e:  # without it only the few postings that want one file have to wait for the user
        log.warning("resume and transcript in one PDF: %s", e)


def job_for(url):
    """The job behind a link: the saved one, else its row in the list, else one named from the posting's page."""
    listed = next((job for job, _ in joblist.rows() if link_key(job["url"]) == link_key(url)), None)
    saved = job_by_url(url)
    return {**saved, "url": listed["url"]} if saved and listed else saved or listed or job_from_url(url)


def finish(job, url, result, reason=""):
    """Record how an application ended: applied.csv, the database and the row in the list. Returns the new Status."""
    if result in ("submitted", "manual"):
        log_application(job, result)
        set_status(job["id"], result)
        joblist.set_status(url, None)
        return None
    status = CHECK_EMAIL if result == "unconfirmed" else f"Needs: {reason[:200]}"
    set_status(job["id"], result)
    joblist.set_status(url, status)
    return status


def keep_copy(job, png, suffix=".png"):
    """applications/<date>-<company>-<title>.png: the filled form as it was about to be sent, so you can see what
    you said on it when they call."""
    slug = re.sub(r"[^a-z0-9]+", "-", f"{job['company']} {job['title']}".lower()).strip("-")[:80]
    with contextlib.suppress(OSError):  # a copy for you; never worth failing the application over
        (ROOT / "applications").mkdir(exist_ok=True)
        # The id keeps two same-titled postings (one per city) from overwriting each other.
        (ROOT / "applications" / f"{date.today()}-{slug}-{job['id'][:6]}{suffix}").write_bytes(png)


async def _reply(path):
    """What the agent wrote to `path`. Gives up after ANSWER_LIMIT, or when the run that started us is over, so an
    unwatched form can't hang."""
    for _ in range(ANSWER_LIMIT):
        if env("DELPHI_APPLY_RUN"):
            with apply_lock() as free:
                if free:
                    raise apply.Unanswered("the apply run ended before this form was done")
        if path.exists():
            text = path.read_text()
            path.unlink()
            return text
        await asyncio.sleep(1)
    raise apply.Unanswered(f"nobody answered {path.name} within {ANSWER_LIMIT // 60} minutes")


def work_folder(job):
    """One folder per job, by its id: an answer can't end up at another form of the same company."""
    slug = re.sub(r"[^a-z0-9]+", "-", job["company"].lower()).strip("-")[:30]
    path = LOCK.parent / "runs" / str(date.today()) / f"{slug}-{job['id']}"
    path.mkdir(parents=True, exist_ok=True)
    return path


async def fill(url, with_transcript=False):
    """Fill one posting's form. The agent answers through files in the WORK folder:
    QUESTIONS -> answers.json (a JSON list, null = only the user knows), CONFIRM confirm.png -> decision ("submit" and
    the code shown with it, or "cancel").
    """
    os.environ["HEADLESS"] = "1"  # nobody is watching: no window, no phone view
    os.environ.pop("VNC_PASSWORD", None)
    job = job_for(url)
    save_job(job)
    work = work_folder(job)
    with open(work / "lock", "w") as busy:
        try:
            fcntl.flock(busy, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print("REFUSED this job's form is already being filled", flush=True)
            return
        await _fill(job, url, work, with_transcript)


async def _fill(job, url, work, with_transcript):
    for left_over in ("answers.json", "decision"):  # from an earlier try
        (work / left_over).unlink(missing_ok=True)
    form = job
    why = refusal(job, sure=True)
    if not why:
        form = {**job, "url": await find_form(job["url"])}
        for page in {job["url"], form["url"]}:  # who these pages say they are, in case the listing had it wrong
            form["seen_as"] = form.get("seen_as", []) + company_names(*await asyncio.to_thread(fetch, page))
        why = refusal(form)  # another posting may have led to this same form
    if why:
        refused(form, url, why)
        return
    print("JOB", form["company"], "|", form["title"], "|", form["url"], flush=True)
    print("WORK", work, flush=True)
    for row in similar(form):
        print("SIMILAR already applied on", row["date"], "|", row["company"], "|", row["title"], "|", row["url"],
              *(["| form", row["form"]] if row.get("form") else []), flush=True)
    joblist.set_status(url, joblist.TRYING)
    if with_transcript:
        form["resume"] = both_in_one()
    reason = ""

    async def ask(questions):
        (work / "questions.json").write_text(json.dumps(questions, indent=1))
        print("QUESTIONS", json.dumps(questions), flush=True)
        answers = json.loads(await _reply(work / "answers.json"))
        (work / "questions.json").unlink(missing_ok=True)
        if not isinstance(answers, list) or len(answers) != len(questions):
            raise apply.Unanswered(f"answers.json must be a list of {len(questions)}")
        if unknown := [q for q, a in zip(questions, answers) if a is None]:
            raise apply.Unanswered("your answer to: " + "; ".join(unknown))
        return [str(a) for a in answers]

    def show():
        print("FILLS", json.dumps(form.get("fills", [])), flush=True)
        if letter := form.pop("cover_letter", None):
            print("COVER_LETTER", letter, flush=True)

    async def confirm(png):
        code = secrets.token_hex(3)  # an approval counts only for the form and the picture it was given for
        (work / "decision").unlink(missing_ok=True)
        (work / "confirm.png").write_bytes(png)
        show()
        print("CONFIRM", work / "confirm.png", "approve with: submit", code, flush=True)
        if (await _reply(work / "decision")).split() != ["submit", code]:
            return False
        keep_copy(form, png)
        return True

    async def stuck(why, png):
        nonlocal reason
        reason = why
        (work / "stuck.png").write_bytes(png)
        show()
        return False

    site = workday if workday.handles(form["url"]) else apply
    try:
        result = await asyncio.wait_for(site.apply(form, ask, confirm, stuck), timeout=FORM_LIMIT)
    except Exception as e:  # before the form opened (missing resume, page didn't load), or it hung
        log.exception("applying to %s", form["url"])
        result = "unconfirmed" if unconfirmed(form) else "handoff"
        reason = f"filler error ({str(e)[:150] or 'the form took over an hour'})"
    if result == "refused":  # found out right before Submit
        refused(form, url, form["refused"])
        return
    if result == "cancelled":
        set_status(job["id"], "failed")
        joblist.set_status(url, joblist.LATER)
        print("STATUS cancelled: nothing was sent. Mark the row with what's wrong.", flush=True)
        return
    if result == "unsupported":  # the row keeps saying that this run is on it
        set_status(job["id"], result)
        print(f"STATUS unsupported: do this one in AgentSurf. Name its pictures {job['id']}-1.png, -2.png, ...", flush=True)
        return
    status = finish(form, url, result, reason)
    print("STATUS", result, *(["LOGGED"] if status is None else ["|", status]), flush=True)


def refused(job, url, why):
    joblist.set_status(url, CHECK_EMAIL if unconfirmed(job) else f"Needs: you, {why}" if why.startswith(MAYBE) else
                       f"Skipped: {why}")
    print("REFUSED", why, flush=True)


def signin(page, url):
    """Sign in on `page` with ygg, or mark the job "Needs sign-in: HOST" and carry on. Without a login for the address
    applications use, it's the user's: "Needs: you, HOST wants another email address"."""
    host, problem = sign_in(page)
    if not problem:
        print(f"SIGNED IN to {host}. Go on in AgentSurf with engine('mine').")
        return 0
    status = f"Needs: you, {host} {problem}" if problem == OTHER_ADDRESS else f"Needs sign-in: {host}"
    joblist.set_status(url, status)
    print(f"NOT SIGNED IN to {host}: {problem}\nThe row now says '{status}'. Go on with the next job.")
    return 1


PICTURE_AGE = 15 * 60
IMAGE = re.compile(rb"\x89PNG\r\n|\xff\xd8\xff|RIFF....WEBP", re.S)


def pictures(job, names):
    """The named pictures of this job's page, or why they don't count. They have to be new, and this job's own."""
    found = []
    for name in names:
        path = SCRATCH / name
        if Path(name).name != name or not name.startswith(job["id"]) or not path.is_file():
            return [], f"no picture {name}: in AgentSurf, shot('{job['id']}-1.png', full=1) saves one"
        if not IMAGE.match(path.read_bytes()[:16]) or time.time() - path.stat().st_mtime > PICTURE_AGE:
            return [], f"{name} isn't a picture from the last {PICTURE_AGE // 60} minutes"
        found.append(path)
    return found, "" if found else f"it needs a picture: shot('{job['id']}-1.png', full=1), then look at it"


def keep_pictures(job, paths, kind=""):
    """Move them to applications/, so that none can be used twice."""
    for path in paths:
        keep_copy(job, path.read_bytes(), f"{kind}-{path.stem.removeprefix(job['id']).strip('-') or 1}{path.suffix}")
        path.unlink()


def mark(url, status, *more):
    job = job_for(url)
    save_job(job)
    pressed = SCRATCH / f".{job['id']}"  # Submit was pressed in this run
    if status == "submitting":
        page, names = (more[0], more[1:]) if more else ("", ())
        if not re.match(r"(https?|file)://", page):
            print("NO, don't submit: give the address of the form's page, then the pictures of the filled form")
            return 1
        paths, problem = pictures(job, names)
        if problem:
            print("NO, don't submit:", problem)
            return 1
        seen_as = [*company_names(*fetch(job["url"])), *company_names(*fetch(page))]
        if why := submitting({**job, "seen_as": seen_as}, form_url=page):
            refused(job, url, why)
            print("NO, don't submit:", why)
            return 1
        pressed.touch()
        keep_pictures(job, paths)
        print("OK, submit it now, once. Then mark it submitted, or not-sent if the page shows that nothing was sent.")
    elif status == "submitted":
        if (row := already_applied(job, sure=True)) and not unconfirmed(job):
            print(f"Already in applied.csv ({row['date']}, {row['status']}).")
            return 0
        finish(job, url, "submitted")
        print("LOGGED")
    elif status in ("not-sent", "not-pressed"):
        page = more[0] if status == "not-pressed" and more else ""
        more = more[1:] if page else more
        if status == "not-pressed" and not re.match(r"(https?|file)://", page):
            print("NO: give the address of the form's page, then a picture of the form that's still there")
            return 1
        if unconfirmed(job):
            if env("DELPHI_APPLY_RUN"):  # only the user can settle an earlier run's
                paths, problem = pictures(job, more)
                if problem or not pressed.exists():
                    print("NO, it stays unconfirmed:", problem or "Submit wasn't pressed in this run, so only the user can tell")
                    return 1
                keep_pictures(job, paths, "-not-sent")
            not_sent(job)
            joblist.set_status(url, joblist.LATER)
        if page:  # AgentSurf wants a person's yes for some buttons
            joblist.set_status(url, f"Needs: you, open {page} and send it yourself: the form's last button needs a person's yes")
        pressed.unlink(missing_ok=True)
        print("OK, nothing on record as sent. Set the row's Status if you don't try again now.")
    elif not joblist.set_status(url, CHECK_EMAIL if unconfirmed(job) else status):
        print("That link has no row in", joblist.OUT)
        return 1
    return 0


def fillable(url):
    """Can we fill this posting's form itself? (Workday needs WORKDAY_PASSWORD for the account it makes.)"""
    return bool(apply.SUPPORTED.search(url) or (workday.handles(url) and env("WORKDAY_PASSWORD")))


async def find_form(url):
    """The URL whose form we can fill: short links followed, ?gh_jid= pages and pages embedding a form resolved."""
    url = direct_url(await asyncio.to_thread(final_url, url))
    if not fillable(url):
        try:
            url = await apply.embedded_form(url) or url
        except Exception:  # the link itself is still worth handing you
            log.exception("looking for a form on %s", url)
    return url


def job_from_url(url):
    """A job for any link: the saved one if find saw it, else one named from the posting's page."""
    stub = sources._job("link", "", "", [], url)
    if job := job_by_url(url):
        return job
    # a ?gh_jid= careers page is named by its Greenhouse form; without a page the link alone still names it, roughly
    stub["company"], stub["title"] = (part.strip() for part in describe(*fetch(direct_url(url))))
    save_job(stub)
    return stub


def main(args):
    logging.basicConfig(level=logging.INFO)
    command, rest = (args[0], args[1:]) if args else ("", [])
    if command == "fill" and (len(rest) == 1 or rest[1:] == ["--with-transcript"]):
        form = fill(rest[0], with_transcript=len(rest) == 2)
        if env("DELPHI_APPLY_RUN"):  # started by run(), which has the lock
            return asyncio.run(form)
        with apply_lock() as lock:
            if not lock:
                form.close()
                sys.exit("An apply run is already going: nobody else should apply now.")
            return asyncio.run(form)
    if command == "signin" and len(rest) == 2:
        return signin(*rest)
    if command == "mark" and len(rest) >= 2:
        return mark(*rest)
    sys.exit(__doc__)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

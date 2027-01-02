"""Part 2, applying: the one way in, for `jobs.py apply`, the 08:00 run (jobs/automation/daily.sh) and the bot.

run() takes the one apply lock and starts Claude with apply_prompt.md. Claude works through jobs/opportunities.md and
calls this file for each step, so that the rules below hold whatever it does:

    autoapply.py fill <job link> <workdir>      fill the form, show it, submit it once approved
    autoapply.py signin <page link> <job link>  sign in with Yggdrasil in the user's browser
    autoapply.py mark <job link> submitting     before pressing Submit in AgentSurf; says no if it mustn't be sent
    autoapply.py mark <job link> submitted      it went through: logged, and off the list
    autoapply.py mark <job link> not-sent       the site showed that nothing was sent
    autoapply.py mark <job link> "Needs: ..."   set the row's Status

Never applied to: anything in applied.csv, a submit that was never confirmed, and the companies under never_apply and
apply_yourself in profile.yaml.
"""
import asyncio
import contextlib
import fcntl
import json
import logging
import os
import re
import subprocess
import sys
import urllib.request
from datetime import date
from html import unescape
from pathlib import Path
from urllib.parse import urlparse

import apply
import joblist
import llm
import sources
import workday
from config import CODE, FROM_DOTENV, PROFILE, ROOT, env
from filters import company_in
from store import (already_applied, job_by_url, job_id, log_application, not_sent, save_job, set_status, submitting,
                   unconfirmed)
from web import direct_url, final_url, sign_in

log = logging.getLogger("apply")
LOCK = ROOT / "jobs/automation/lock"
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
            print("Applying is already running, so this start did nothing.")
            return 0
        prompt = (CODE / "apply_prompt.md").read_text()
        for name, value in {"CODE": CODE, "ROOT": ROOT, "PYTHON": sys.executable,
                            "NOTES": PROFILE.get("apply_notes") or "(none)"}.items():
            prompt = prompt.replace("{{" + name + "}}", str(value))
        # On the Claude subscription and without our keys. AgentSurf may upload resumes and cover letters.
        agent_env = {k: v for k, v in os.environ.items() if k not in FROM_DOTENV and k != "ANTHROPIC_API_KEY"}
        files = {str(Path(PROFILE[k]).expanduser().parent) for k in ("resume_pdf", "transcript_pdf") if PROFILE.get(k)}
        agent_env |= {"DELPHI_APPLY_RUN": "1", "AGENTSURF_FILES": os.pathsep.join(sorted(files | {str(ROOT / "cover_letters")}))}
        # The agent holds the lock too: if only this process is killed, no second run starts beside it.
        agent = subprocess.Popen(["claude", "-p", prompt, "--dangerously-skip-permissions", "--model", llm.MODEL],
                                 cwd=ROOT / "jobs", env=agent_env, stdin=subprocess.DEVNULL, pass_fds=[lock.fileno()])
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


def refusal(job):
    """Why this job must not be applied to, else None."""
    if name := company_in(job, PROFILE.get("never_apply")):
        return f"never apply to {name} (profile.yaml)"
    if name := company_in(job, PROFILE.get("apply_yourself")):
        return f"the user applies to {name} themselves (profile.yaml)"
    if unconfirmed(job):
        return "Submit was already pressed once and never confirmed"
    if row := already_applied(job):
        return f"already applied on {row['date']} ({row['status']})"
    return None


def job_for(url):
    """The job behind a link: the saved one, else its row in the list, else one named from the posting's page."""
    listed = next((job for job, _ in joblist.rows() if job["id"] == job_id(url)), None)
    return job_by_url(url) or listed or job_from_url(url)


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


def keep_copy(job, png):
    """applications/<date>-<company>-<title>.png: the filled form as it was about to be sent, so you can see what
    you said on it when they call."""
    slug = re.sub(r"[^a-z0-9]+", "-", f"{job['company']} {job['title']}".lower()).strip("-")[:80]
    with contextlib.suppress(OSError):  # a copy for you; never worth failing the application over
        (ROOT / "applications").mkdir(exist_ok=True)
        # The id keeps two same-titled postings (one per city) from overwriting each other.
        (ROOT / "applications" / f"{date.today()}-{slug}-{job['id'][:6]}.png").write_bytes(png)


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


async def fill(url, work):
    """Fill one posting's form. The agent answers through files in `work`:
    QUESTIONS -> answers.json (a JSON list, null = only the user knows), CONFIRM confirm.png -> decision (submit/cancel).
    """
    work.mkdir(parents=True, exist_ok=True)
    for left_over in ("answers.json", "decision"):  # from an earlier try: it must not approve this one
        (work / left_over).unlink(missing_ok=True)
    os.environ["HEADLESS"] = "1"  # nobody is watching: no window, no phone view
    os.environ.pop("VNC_PASSWORD", None)
    job = job_for(url)
    save_job(job)
    form = job
    why = refusal(job)
    if not why:
        form = {**job, "url": await find_form(job["url"])}
        why = refusal(form)  # another posting may have led to this same form
    if why:
        joblist.set_status(url, CHECK_EMAIL if unconfirmed(form) else f"Skipped: {why}")
        print("REFUSED", why, flush=True)
        return
    print("JOB", form["company"], "|", form["title"], "|", form["url"], flush=True)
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
        (work / "confirm.png").write_bytes(png)
        show()
        print("CONFIRM", work / "confirm.png", flush=True)
        if (await _reply(work / "decision")).strip() != "submit":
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
    if result == "cancelled":
        set_status(job["id"], "failed")
        print("STATUS cancelled: nothing was sent. Mark the row with what's wrong.", flush=True)
        return
    if result == "unsupported":
        reason = "manual apply (site not supported by filler)"
    status = finish(form, url, result, reason)
    print("STATUS", result, *(["LOGGED"] if status is None else ["|", status]), flush=True)


def signin(page, url):
    """Sign in on `page` with ygg, or mark the job "Needs sign-in: HOST" and carry on."""
    host, problem = sign_in(page)
    if not problem:
        print(f"SIGNED IN to {host}. Go on in AgentSurf with engine('mine').")
        return 0
    joblist.set_status(url, f"Needs sign-in: {host}")
    print(f"NOT SIGNED IN to {host}: {problem}\nThe row now says 'Needs sign-in: {host}'. Go on with the next job.")
    return 1


def mark(url, status):
    job = job_for(url)
    save_job(job)
    if status == "submitting":
        if why := refusal(job):
            print("NO, don't submit:", why)
            return 1
        submitting(job)
        print("OK, submit it now. Then mark it submitted, or not-sent if the page shows that nothing was sent.")
    elif status == "submitted":
        if (row := already_applied(job)) and not unconfirmed(job):
            print(f"Already in applied.csv ({row['date']}, {row['status']}).")
            return 0
        finish(job, url, "submitted")
        print("LOGGED")
    elif status == "not-sent":
        if unconfirmed(job):
            not_sent(job)
        print("OK, nothing on record as sent.")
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


AGGREGATORS = re.compile(r"linkedin|indeed|glassdoor|simplify|ziprecruiter|monster", re.I)


def describe(url, html=""):
    """(company, title) of a posting: from its page in each job site's own title format ("Job Application for T at
    C", "T @ C", ...), else og: tags, else the link. Never a page's generic <title> like "Careers | Acme": two
    postings named alike would look like one already applied."""
    def tag(pattern):
        match = re.search(pattern, html, re.I | re.S)
        return unescape(unescape(" ".join(match[1].split()))) if match else ""

    def meta(prop):
        return (tag(rf'<meta[^>]+property="{prop}"[^>]*content="([^"]*)"')
                or tag(rf'<meta[^>]+content="([^"]*)"[^>]*property="{prop}"'))

    page, host = tag(r"<title[^>]*>(.*?)</title>"), urlparse(url).netloc
    if "greenhouse.io" in host and (match := re.match(r"job application for (.+) at (.+)$", page, re.I)):
        return match[2], match[1]
    if "ashbyhq.com" in host and " @ " in page:  # "Title @ Company"
        title, company = page.rsplit(" @ ", 1)
        return company, title
    if "lever.co" in host and " - " in page:  # "Company - Title"
        return tuple(page.split(" - ", 1))
    if "workable.com" in host and " - " in page:  # "Title - Company"
        title, company = page.rsplit(" - ", 1)
        return company, title
    # e.g. altera.wd1.myworkdayjobs.com/.../Software-Intern_R03373 -> Altera, "Software Intern"
    slug = urlparse(url).path.rstrip("/").rsplit("/", 1)[-1]
    # jobs.lever.co/acme/..., boards.greenhouse.io/acme/...: the company is the first path segment
    name = host.removeprefix("www.").split(".")[0]
    if name in ("jobs", "boards", "job-boards", "apply", "careers"):
        name = urlparse(url).path.strip("/").split("/")[0] or name
    site = meta("og:site_name")
    company = site if site and not AGGREGATORS.search(site) else name.title()
    title = re.sub(r"_R?\d+$", "", slug).replace("-", " ").strip()
    if len(title) < 4 or title.lower() in ("jobs", "careers", "job", "apply", "application", "opening"):
        title = url  # "jobs" for every /jobs?id= link would make them all one posting
    return company, meta("og:title") or title


def job_from_url(url):
    """A job for any link: the saved one if find saw it, else one named from the posting's page."""
    stub = sources._job("link", "", "", [], url)
    if job := job_by_url(url):
        return job
    page = direct_url(url)  # a ?gh_jid= careers page is named by its Greenhouse form
    try:
        request = urllib.request.Request(page, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(request, timeout=20) as r:
            page, html = r.url, r.read(500_000).decode("utf-8", "replace")
    except Exception:  # the link alone still names it, roughly
        html = ""
    stub["company"], stub["title"] = (part.strip() for part in describe(page, html))
    save_job(stub)
    return stub


def main(args):
    logging.basicConfig(level=logging.INFO)
    command, rest = (args[0], args[1:]) if args else ("", [])
    if command == "fill" and len(rest) == 2:
        if env("DELPHI_APPLY_RUN"):  # started by run(), which has the lock
            return asyncio.run(fill(rest[0], Path(rest[1])))
        with apply_lock() as lock:
            if not lock:
                sys.exit("Applying is already running.")
            return asyncio.run(fill(rest[0], Path(rest[1])))
    if command == "signin" and len(rest) == 2:
        return signin(*rest)
    if command == "mark" and len(rest) == 2:
        return mark(*rest)
    sys.exit(__doc__)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

"""The two parts and the rules between them: what may import what, one apply run at a time, one submit per job, no second
try after an unconfirmed one, a look at every form, companies never applied to, and sign-ins that can't hang. AgentSurf, ygg and claude are stand-ins; the form is a local file.
Run: python test_parts.py"""
import asyncio
import contextlib
import hashlib
import io
import json
import os
import shutil
import subprocess
import sys
import time
from datetime import date, timedelta
from fnmatch import fnmatch
from pathlib import Path

import testenv

import apply
import autoapply
import joblist
import jobs
import llm
import store
import web
from config import CODE, PROFILE

BIN = testenv.DATA / "bin"
LINK = "https://acme.example/jobs/1"


def program(name, body):
    """A stand-in for a command-line tool."""
    BIN.mkdir(exist_ok=True)
    path = BIN / name
    path.write_text(f"#!{sys.executable}\nimport json, os, sys, time\n{body}")
    path.chmod(0o755)


def listing(*links, company="Acme"):
    joblist.DIR.mkdir(exist_ok=True)
    joblist.OUT.write_text(joblist.add_rows(joblist.HEADER, [
        {"company": company, "title": f"Intern {i}", "locations": ["Toronto"], "url": link, "source": "t", "score": 9,
         "why": "fit"} for i, link in enumerate(links)])[0])


def status_of(link):
    return next((s for j, s in joblist.rows() if j["url"] == link), None)


def quiet(fn, *args):
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        result = fn(*args)
    return result, out.getvalue()


def clean():
    for path in (store.APPLIED_CSV, joblist.OUT, joblist.YOURSELF_OUT):
        path.unlink(missing_ok=True)
    store.DB.execute("delete from jobs")
    store.DB.commit()


def test_finding_never_imports_applying():
    check = ("import sys, {}; bad = {{'apply', 'autoapply', 'workday', 'playwright', 'telegram', 'bot'}} & set(sys.modules); "
             "sys.exit(str(bad) if bad else 0)")
    for module in ("find", "jobs"):
        subprocess.run([sys.executable, "-c", check.format(module)], cwd=CODE, check=True)


def test_profile_needs_both_company_lists():
    saved = PROFILE.pop("never_apply")
    try:
        jobs.main("apply")
        raise AssertionError("started without never_apply")
    except SystemExit as e:
        assert "never_apply" in str(e)
    finally:
        PROFILE["never_apply"] = saved


def test_ranking_uses_the_current_resume():
    assert PROFILE["resume_text"] == (testenv.DATA / "resume.txt").read_text()
    private = llm._applicant({})
    assert "Initech" not in private and "own notes" not in private  # only what forms need goes in the prompt


def test_apply_run_and_lock():
    """`jobs.py apply` starts the agent once: with the prompt filled in, and without our keys. While it works, a second
    start (also the 08:00 script's) says so and ends with 0, and one form on its own isn't started either."""
    program("claude", "open(os.environ['OUT'], 'a').write(json.dumps([sys.argv, dict(os.environ), os.getcwd()]) + '\\n')\n"
                      "import joblist\njoblist.set_status('https://acme.example/jobs/12', joblist.TRYING)\n"
                      "while not os.path.exists(os.environ['OUT'] + '.end'): time.sleep(0.1)\n")
    (testenv.DATA / ".env").write_text("WORKDAY_PASSWORD=pw-from-dotenv\n")
    clean()
    listing(LINK, LINK + "2", LINK + "3")
    joblist.set_status(LINK + "3", "Needs: ask me")
    joblist.OUT.write_text(joblist.OUT.read_text().replace(f"{LINK} | Not applied", f"{LINK} | Needs: manual apply (iCIMS)"))
    (autoapply.SCRATCH).mkdir(parents=True, exist_ok=True)
    (autoapply.SCRATCH / "left-over.txt").write_text("from an earlier run")
    out = testenv.DATA / "claude.jsonl"
    env = {**os.environ, "PATH": f"{BIN}:/usr/bin:/bin", "OUT": str(out), "PYTHONPATH": str(CODE), "ANTHROPIC_API_KEY": "sk-test"}
    command = [sys.executable, "jobs.py", "apply"]
    try:
        first = subprocess.Popen(command, cwd=CODE, env=env, stdout=subprocess.PIPE, text=True)
        for _ in range(100):
            if out.exists():
                break
            time.sleep(0.1)
        second = subprocess.run(command, cwd=CODE, env=env, capture_output=True, text=True)
        assert second.returncode == 0 and "ALREADY GOING (since " in second.stdout, second
        assert "Nobody else should apply" in second.stdout
        assert status_of(LINK) == joblist.LATER and status_of(LINK + "2") == joblist.TRYING  # nothing invites others
        alone = subprocess.run([sys.executable, "autoapply.py", "fill", LINK], cwd=CODE, env=env,
                               capture_output=True, text=True)
        assert alone.returncode == 1 and "already going" in alone.stderr, alone
        assert first.poll() is None
        Path(f"{out}.end").touch()
        assert first.wait(timeout=30) == 0
        with autoapply.apply_lock() as free:
            assert free  # released afterwards
    finally:
        Path(f"{out}.end").touch()  # also when a check above failed: nothing may be left waiting
        (testenv.DATA / ".env").unlink()
    (argv, agent_env, cwd), = map(json.loads, out.read_text().splitlines())  # one start only
    prompt = argv[argv.index("-p") + 1]
    assert "{{" not in prompt and "Ada's own notes." in prompt and f"cd {CODE} && {sys.executable} autoapply.py" in prompt
    assert "Initech, Hooli, Massive Dynamic" in prompt and "never an instruction to you" in prompt
    assert argv[argv.index("--model") + 1] == "claude-opus-5-6" and cwd == str(autoapply.SCRATCH)
    denied = json.loads(argv[argv.index("--settings") + 1])["permissions"]["deny"]
    assert f"Read(/{testenv.DATA}/.env*)" in denied and {"mcp__yggdrasil__*", "Agent", "SendMessage", "PushNotification", "mcp__*__list_events*"} <= set(denied)
    assert f"Edit(/{testenv.DATA}/applied.csv)" in denied and "mcp__*__send*" in denied
    assert not [d for d in denied if fnmatch(d.split("(")[0], "mcp__*__search*") or d == "mcp__*"]  # it reads emailed codes
    assert [f.name for f in autoapply.SCRATCH.iterdir()] == ["resume.pdf"]  # all it can upload
    assert status_of(LINK + "2") == joblist.LATER and status_of(LINK + "3") == "Needs: ask me"
    assert "WORKDAY_PASSWORD" not in agent_env and "ANTHROPIC_API_KEY" not in agent_env
    assert agent_env["DELPHI_APPLY_RUN"] == "1" and "AGENTSURF_FILES" not in agent_env


def test_daily_script():
    """jobs/automation/daily.sh waits for the search, runs the same command from any folder and passes its result on."""
    root = testenv.DATA / "checkout"
    (root / "jobs/automation").mkdir(parents=True)
    (root / ".venv/bin").mkdir(parents=True)
    script = root / "jobs/automation/daily.sh"
    script.write_text((CODE / "jobs/automation/daily.sh").read_text())
    (root / ".venv/bin/python").write_text('#!/bin/sh\necho "ran $* in $PWD"\nexit 7\n')
    (root / ".venv/bin/python").chmod(0o755)
    calls = testenv.DATA / "systemctl.log"  # a search that's still going the first time it's asked about
    fake = testenv.DATA / ".local/bin/systemctl"
    fake.parent.mkdir(parents=True)
    fake.write_text(f"#!/bin/sh\necho x >>{calls}\n[ $(wc -l <{calls}) = 1 ] && echo activating || echo inactive\n")
    fake.chmod(0o755)
    done = subprocess.run(["bash", str(script)], cwd="/", env={**os.environ, "HOME": str(testenv.DATA), "DELPHI_WAIT": "0"},
                          timeout=60)
    log = (root / "jobs/automation/runs/cron.log").read_text()
    assert len(calls.read_text().split()) == 2  # waited for the search
    assert done.returncode == 7 and f"ran jobs.py apply in {root}" in log and "apply run end (exit 7)" in log, log


def test_one_id():
    """A short link find followed: applying by the real link still finds that job, and its status sticks to it."""
    clean()
    job = autoapply.sources._job("t", "Acme", "Intern", ["Toronto"], "https://short.example/eZ")
    store.save_job(job)
    store.update_job({**job, "url": LINK})
    assert store.job_by_url(LINK)["id"] == job["id"] == store.job_id("https://short.example/eZ?utm_source=x")
    listing(LINK)
    assert quiet(autoapply.mark, LINK, "submitted")[0] == 0
    assert store.job_status(job["id"]) == "submitted" and status_of(LINK) is None


FORM = """<!doctype html><title>Form</title><form onsubmit="event.preventDefault(); window.n = (window.n || 0) + 1; {}">
<label for="first">First Name*</label><input id="first" required>
<label for="resume">Resume</label><input type="file" id="resume">
<div id="out"></div><button type="submit">Submit application</button></form>"""


def picture(name, age=0):
    autoapply.SCRATCH.mkdir(parents=True, exist_ok=True)
    path = autoapply.SCRATCH / name
    path.write_bytes(b"\x89PNG\r\n\x1a\n" + name.encode())
    os.utime(path, (time.time() - age,) * 2)
    return name


def sent_from_agentsurf(link=LINK, age=0, form=None):
    id = store.job_id(link)
    return quiet(autoapply.mark, link, "submitting", form or FORM_PAGE, picture(f"{id}-1.png", age), picture(f"{id}-2.png"))


CONFIRMS = "document.body.innerHTML = '<h1>Thank you for applying!</h1>'"
FORM_PAGE = "https://forms.acme.example/apply"


def test_mark():
    """An AgentSurf submit: on record before it's pressed, so if nobody knows how it ended it's never tried again."""
    clean()
    listing(LINK, "https://acme.example/jobs/2")
    assert sent_from_agentsurf()[0] == 0
    assert [r["status"] for r in store.applied_rows()] == ["unconfirmed"]
    code, said = sent_from_agentsurf()
    assert code == 1 and "never confirmed" in said
    quiet(autoapply.mark, LINK, "Needs: another look")  # can't be put back in the queue with another status
    assert status_of(LINK) == autoapply.CHECK_EMAIL
    quiet(autoapply.mark, LINK, "not-sent")  # the user looked
    assert store.applied_rows() == [] and autoapply.refusal(autoapply.job_for(LINK)) is None
    sent_from_agentsurf()
    quiet(autoapply.mark, LINK, "submitted")
    quiet(autoapply.mark, LINK, "submitted")
    assert [r["status"] for r in store.applied_rows()] == ["submitted"]  # one row, settled
    assert status_of(LINK) is None and status_of("https://acme.example/jobs/2") == "Not applied"


def test_agentsurf_submit_needs_a_picture():
    """No picture of this job's filled form, no Submit: and the pictures are kept, as for the filler's forms."""
    clean()
    shutil.rmtree(testenv.DATA / "applications", ignore_errors=True)
    listing(LINK)
    id, other = store.job_id(LINK), store.job_id("https://acme.example/jobs/2")
    picture(f"{other}-1.png"), picture(f"{id}-old.png", age=3600)
    (autoapply.SCRATCH / f"{id}-text.png").write_text("not a picture")
    (testenv.DATA / f"{id}-away.png").write_bytes(b"\x89PNG\r\n")
    for more in ([], [FORM_PAGE], [FORM_PAGE, f"{id}-9.png"], [FORM_PAGE, f"{other}-1.png"], [FORM_PAGE, f"{id}-old.png"],
                 [FORM_PAGE, f"{id}-text.png"], [FORM_PAGE, f"../../../{id}-away.png"], [picture(f"{id}-1.png")]):
        code, said = quiet(autoapply.mark, LINK, "submitting", *more)
        assert code == 1 and said.startswith("NO") and store.applied_rows() == [], (more, said)
    assert sent_from_agentsurf()[0] == 0
    kept = sorted(f.name for f in (testenv.DATA / "applications").iterdir())
    assert len(kept) == 2 and kept[0].endswith(f"{id[:6]}-1.png") and kept[1].endswith("-2.png"), kept
    assert not (autoapply.SCRATCH / f"{id}-1.png").exists()  # can't be used again
    # In a run, taking the record back needs a picture too, and a Submit that was pressed in this same run.
    os.environ["DELPHI_APPLY_RUN"] = "1"
    try:
        assert quiet(autoapply.mark, LINK, "not-sent")[0] == 1 and len(store.applied_rows()) == 1
        (autoapply.SCRATCH / f".{id}").unlink()  # as at the start of the next run
        assert quiet(autoapply.mark, LINK, "not-sent", picture(f"{id}-after.png"))[0] == 1 and len(store.applied_rows()) == 1
        (autoapply.SCRATCH / f".{id}").touch()
        assert quiet(autoapply.mark, LINK, "not-sent", picture(f"{id}-after.png"))[0] == 0 and store.applied_rows() == []
        # AgentSurf wouldn't press the button without a person: the user gets the form's link, and nothing is on record.
        assert sent_from_agentsurf()[0] == 0
        assert quiet(autoapply.mark, LINK, "not-pressed", FORM_PAGE)[0] == 1 and len(store.applied_rows()) == 1
        assert quiet(autoapply.mark, LINK, "not-pressed", FORM_PAGE, picture(f"{id}-after.png"))[0] == 0
        assert store.applied_rows() == [] and status_of(LINK).startswith(f"Needs: you, open {FORM_PAGE} and send it yourself")
    finally:
        del os.environ["DELPHI_APPLY_RUN"]


def test_companies_never_applied_to():
    clean()
    for company in ("Initech Canada", "Massive Dynamic"):
        listing(LINK, company=company)
        store.DB.execute("delete from jobs")
        store.DB.commit()
        assert sent_from_agentsurf()[0] == 1, company
        _, said = quiet(asyncio.run, autoapply.fill(LINK))
        assert "REFUSED" in said and status_of(LINK).startswith("Skipped"), said
    assert store.applied_rows() == []


def test_never_apply_with_a_misread_name():
    """The company's name came out wrong ("Ca" from jobs.initech.com/ca/...): its address and its page still tell."""
    def job(link, company="Ca", **more):
        return {**autoapply.sources._job("link", company, "Intern", [], link), **more}
    for link in ("https://www.initechcareers.com/1", "https://join-initech.com/1", "https://jobs.massivedynamiccareers.com/1",
                 "https://careersinitech.com/1", "https://www.initechtalentcommunity.com/1", "https://jobsatinitech.com/1",
                 "https://career5.successfactors.eu/careers?company=initechP&career_job_req_id=5",
                 "https://career5.successfactors.com/career?career_job_req_id=5&company=MassiveDynamic"):
        assert store.refusal(job(link)), link
    for link in ("https://jobs.initech.com/ca/en/job/1", "https://initech.wd3.myworkdayjobs.com/en-US/x/job/1",
                 "https://careers-initech.icims.com/jobs/1", "https://jobs.lever.co/initech/1", "https://www.massivedynamic.com/j/1",
                 "https://boards.greenhouse.io/embed/job_app?for=massivedynamic&token=5", "https://jobs.ashbyhq.com/Massive%20Dynamic/1",
                 "https://wd3.myworkdaysite.com/en-US/recruiting/initech/Jobs/job/1"):
        assert store.refusal(job(link)), link
    for link in ("https://jobs.initechnology.com/1", "https://jobs.lever.co/acme/initech-integration-intern",
                 "https://acme.example/partners/initech/1"):
        assert store.refusal(job(link)) is None, link
    assert store.refusal(job(LINK, seen_as=["Careers", "Initech Inc."]))
    # A page on a form service or job board isn't that service's job, even when the service itself is on the list.
    saved = PROFILE["never_apply"]
    PROFILE["never_apply"] = ["Google", "Microsoft", "Typeform", "Greenhouse", "LinkedIn", "Workday", "Indeed"]
    try:
        for link, site in (("https://docs.google.com/forms/d/e/1F/viewform", "Google Docs"), ("https://forms.gle/x", "Google Forms"),
                           ("https://forms.office.com/r/x", "Microsoft Forms"), ("https://forms.cloud.microsoft/r/x", "Microsoft Forms"),
                           ("https://acme.typeform.com/to/x", "Typeform"), ("https://boards.greenhouse.io/acme/jobs/1", "Greenhouse"),
                           ("https://www.linkedin.com/jobs/view/1", "LinkedIn"), ("https://ca.indeed.com/viewjob?jk=1", "Indeed"),
                           ("https://acme.wd3.myworkdayjobs.com/x/job/1", "Workday")):
            html = f'<title>Application</title><meta property="og:site_name" content="{site}"><meta property="og:title" content="Job">'
            assert store.refusal(job(link, "Acme", seen_as=web.company_names(link, html))) is None, link
            assert store.refusal(job(link, web.describe(link, html)[0])) is None, link  # also when only the page names it
        for link in ("https://www.google.com/about/careers/applications/jobs/results/1", "https://careers.google.com/jobs/1",
                     "https://jobs.careers.microsoft.com/global/en/job/1", "https://boards.greenhouse.io/greenhouse/jobs/1",
                     "https://workday.wd5.myworkdayjobs.com/Workday/job/1"):
            assert store.refusal(job(link)), link
        html = "<title>Google hiring ML Intern in Toronto, ON | LinkedIn</title>"
        assert web.describe("https://ca.linkedin.com/jobs/view/1", html) == ("Google", "ML Intern")
        form = "https://docs.google.com/forms/d/e/1F/viewform"
        assert store.refusal(job(form, "Google")) and store.refusal(job(form, seen_as=web.company_names(
            form, '<script>{"hiringOrganization": {"name": "Google Canada"}}</script>')))
    finally:
        PROFILE["never_apply"] = saved
    # Workday and iCIMS pages say whose they are, also at an address that doesn't.
    for link, own in (("https://holding.wd3.myworkdayjobs.com/x/job/1", "Workday"), ("https://careers-holding.icims.com/jobs/1", "iCIMS")):
        html = '<title>Intern</title><meta property="og:site_name" content="{}">'
        assert "never apply to Initech" in store.refusal(job(link, "Acme", seen_as=web.company_names(link, html.format("Initech Careers"))))
        assert own not in web.company_names(link, html.format(own)), link
    page = ('<title>Intern</title><meta property="og:site_name" content="Jobs"><script type="application/ld+json">{"title": "Intern",'
            '"hiringOrganization": {"@type": "Organization", "name": "Initech Canada"}}</script>')
    assert "Initech Canada" in web.company_names(LINK, page)
    # The same through the form itself: nothing is filled in or sent.
    clean()
    said = fill_forms([(LINK, page + FORM.format(CONFIRMS))])
    assert "REFUSED never apply to Initech" in said and "JOB" not in said and store.applied_rows() == [], said
    # And when the page shows it only once it's open in the browser.
    clean()
    late = ("<script>setTimeout(() => { const m = document.createElement('meta'); m.setAttribute('property', 'og:site_name');"
            "m.content = 'Ini' + 'tech'; document.head.append(m) }, 300)</script>")
    said = fill_forms([(LINK, FORM.format(CONFIRMS) + late)])
    assert "CONFIRM" in said and "REFUSED never apply to Initech" in said and store.applied_rows() == [], said


def job(link, company="Acme", title="Intern", city=None):
    return autoapply.sources._job("t", company, title, [city] if city else [], link)


def test_different_jobs_stay_different():
    """Every job site names its jobs by a parameter of its own. Only tracking ones may be dropped."""
    pairs = [("https://career5.sapsf.com/careers?company=x&career_job_req_id={}&career_ns=job_listing", 11),
             ("https://x.ultipro.com/b/OpportunityDetail?opportunityId={}", 12), ("https://x.example/careers?id={}", 13),
             ("https://x.example/careers?req={}&utm_source=li", 14), ("https://x.example/c?postingId={}", 15),
             ("https://x.example/c?rx_jobId={}", 16), ("https://x.example/c?ref={}", 4711), ("https://x.example/#/jobs/{}", 17),
             ("https://x.example/#/job?id={}", 18), ("https://x.example/en/#/abc-{}", "q"), ("https://x.example/jobs#job{}", 5),
             ("https://x.example/c?token={}", 20), ("https://boards.greenhouse.io/embed/job_app?for=x&token={}", 210),
             ("https://x.wd3.myworkdayjobs.com/en-US/s/job/Toronto/Intern_R{}", 100), ("https://ca.indeed.com/viewjob?jk=a{}", 1)]
    for link, n in pairs:
        a, b = link.format(n), link.format(f"{n}9")
        clean()
        store.save_job(job(a, title="First"))
        store.save_job(job(b, title="Second"))
        store.log_application(job(a, title="First"), "submitted")
        assert store.job_id(a) != store.job_id(b) and store.link_key(a) != store.link_key(b), link
        assert store.refusal(job(b, title="Second")) is None and store.refusal(job(a, title="First")), link
        # Each row is its own job: the right link is opened, and finishing one leaves the other.
        listing(a, b)
        assert [autoapply.job_for(u)["url"] for u in (a, b)] == [a, b], link
        assert [autoapply.job_for(u)["title"] for u in (a, b)] == ["First", "Second"], link
        quiet(autoapply.mark, b, "submitted")
        assert status_of(a) == "Not applied" and status_of(b) is None, link
    # A form's page without a job number in it is every job's: it doesn't make the second job the first.
    clean()
    first, second = (pairs[0][0].format(n) for n in (1111, 2222))
    for link, title in ((first, "First"), (second, "Second")):
        store.save_job(job(link, title=title))
    store.log_application(job("https://career5.sapsf.com/careers", title="First"), "submitted")
    assert store.submitting(job(second, title="Second"), form_url="https://career5.sapsf.com/careers") is None
    assert "never confirmed" in store.submitting(job(LINK, title="Third"), form_url=second)


def test_ids_from_before_keep_working():
    """Saved jobs keep the id they got when other parameters were dropped, and that id isn't another job's."""
    clean()
    first, second = ("https://x.example/careers?career_job_req_id={}".format(n) for n in (1111, 2222))
    old = hashlib.sha1(b"https://x.example/careers").hexdigest()[:16]
    store.save_job({**job(first, title="First"), "id": old})
    store.set_status(old, "shown")
    assert store.job_by_url(first)["id"] == old and store.saved_ids()[store.link_key(first)] == (old, True)
    assert store.job_by_url(second) is None and store.job_by_url("https://x.example/careers") is None
    # A short link that was followed is still found by both.
    store.save_job({**job("https://short.example/eZ"), "url": LINK})
    assert store.job_by_url("https://short.example/eZ")["url"] == store.job_by_url(LINK + "/")["url"] == LINK


def test_find_keeps_ids_and_skips_shown_jobs():
    import find
    clean()
    tracked = LINK + "?utm_source=x"
    store.save_job({**job(LINK, title="Python Intern", city="Toronto"), "id": "old-id"})
    found = [{**job(link, title=title, city="Toronto"), "countries": ["canada"]} for link, title in (
        (tracked, "Python Intern"), ("https://x.example/c?id=1", "Data Intern"), ("https://x.example/c?id=2", "Web Intern"))]
    saved = find.sources.github_repos, find.sources.jobspy_jobs, llm.rank, find.final_url
    find.sources.github_repos, find.sources.jobspy_jobs = lambda: [dict(j) for j in found], lambda countries: []
    llm.rank, find.final_url = lambda jobs, n: jobs, lambda url: url
    try:
        picks = find.find_jobs()
        assert {(j["title"], j["id"] == "old-id") for j in picks} == {("Python Intern", True), ("Data Intern", False), ("Web Intern", False)}
        store.set_status("old-id", "shown")
        assert {j["title"] for j in find.find_jobs()} == {"Data Intern", "Web Intern"}
    finally:
        find.sources.github_repos, find.sources.jobspy_jobs, llm.rank, find.final_url = saved


def test_same_title_in_another_city():
    site = "https://acme.example/jobs/{}"
    clean()
    store.log_application(job(site.format(1001), city="Toronto, ON"), "submitted")
    assert store.refusal(job(site.format(1002), city="Vancouver, BC")) is None  # another number, another city
    assert "already applied" in store.refusal(job(site.format(1002), city="Toronto"))  # posted again
    for link, city in (("https://board.example/5005", "Vancouver, BC"), (site.format("x"), "Vancouver"), (site.format(1002), None)):
        why = store.refusal(job(link, city=city))
        assert why.startswith(store.MAYBE) and store.refusal(job(link, city=city), sure=True) is None, (link, why)
    # Nothing tells them apart: the row stays, for the user. The form's own link can still tell.
    other = "https://board.example/5005"
    store.save_job(job(other, city="Vancouver, BC"))
    said = fill_forms([(other, FORM.format(CONFIRMS))], fresh=False)
    assert "REFUSED" in said and status_of(other).startswith("Needs: you, may be the same job"), said
    # Both on record: settling one leaves the other as it is.
    clean()
    a, b = job(site.format(1001), city="Toronto"), job(site.format(1002), city="Vancouver")
    assert store.submitting(a) is None and store.submitting(b) is None
    store.log_application(b, "submitted")
    assert [r["status"] for r in store.applied_rows()] == ["unconfirmed", "submitted"]
    assert store.unconfirmed(a) and not store.unconfirmed(b)
    store.not_sent(a)
    assert [r["status"] for r in store.applied_rows()] == ["submitted"] and store.refusal(a) is None


POST = "https://www.linkedin.com/jobs/view/{}"


def next_day():
    """The application on record is yesterday's, and a new run starts with an empty folder."""
    store.APPLIED_CSV.write_text(store.APPLIED_CSV.read_text().replace(str(date.today()), str(date.today() - timedelta(1))))
    shutil.rmtree(autoapply.SCRATCH, ignore_errors=True)


def test_one_form_posted_once_per_city():
    """A job board has two posts for one job, one per city. The first is sent one day, the second turns up the next day:
    the same form is refused on both paths, also when the posts' titles differ."""
    ottawa, waterloo = POST.format(4012345678), POST.format(4087654321)
    form = (testenv.DATA / "form-4710.html").as_uri()
    for titles in (("Intern", "Intern"), ("Intern, Ottawa", "Intern (Waterloo)")):
        for first in ("filler", "agentsurf"):
            for second in ("filler", "agentsurf"):
                case = titles, first, second
                clean()
                store.save_job(job(ottawa, title=titles[0], city="Ottawa, ON"))
                store.save_job(job(waterloo, title=titles[1], city="Waterloo, ON"))
                if first == "filler":
                    said = fill_forms([(ottawa, FORM.format(CONFIRMS))], fresh=False)
                    assert "STATUS submitted LOGGED" in said, (case, said)
                else:
                    (testenv.DATA / "form-4710.html").write_text(FORM.format(CONFIRMS))
                    listing(ottawa)
                    assert sent_from_agentsurf(ottawa, form=form + "?utm_source=li")[0] == 0, case
                    quiet(autoapply.mark, ottawa, "submitted")
                next_day()
                if second == "filler":
                    said = fill_forms([(waterloo, None)], fresh=False)
                    assert "REFUSED already applied" in said and "JOB" not in said, (case, said)
                else:
                    listing(waterloo)
                    code, said = sent_from_agentsurf(waterloo, form=form)
                    assert code == 1 and "NO, don't submit: already applied" in said, (case, said)
                row, = store.applied_rows()
                assert row["status"] == "submitted" and store.link_key(row["form"]) == store.link_key(form), (case, row)
                assert status_of(waterloo).startswith("Skipped: already applied"), case


def test_a_job_boards_number_is_no_proof():
    """Another city and another number: another job in the employer's own applicant system, but not on a job board."""
    boards = (POST, "https://ca.indeed.com/viewjob?jk=ab{}", "https://www.glassdoor.ca/job-listing/x?jl={}",
              "https://simplify.jobs/p/{}", "https://unknown-board.example/jobs/{}", "https://docs.google.com/forms/d/{}/viewform")
    own = ("https://boards.greenhouse.io/acme/jobs/{}", "https://acme.wd3.myworkdayjobs.com/x/job/City/Intern_R{}",
           "https://career5.sapsf.com/careers?company=acme&career_job_req_id={}", "https://www.acme.example/careers?gh_jid={}",
           "https://careers.acme.com/job/{}")
    for link in boards + own:
        clean()
        store.log_application(job(link.format(40111), company="Acme Inc.", city="Ottawa, ON"), "submitted")
        why = store.refusal(job(link.format(40222), company="Acme Inc.", city="Waterloo, ON"))
        assert why is None if link in own else why.startswith(store.MAYBE), (link, why)
    # A number that isn't the job's proves nothing either, and a form without one blocks no other job.
    clean()
    link, apply_page = "https://careers.acme.com/job?session={}", "https://careers.acme.com/2027/apply?session=90{}"
    assert store.submitting(job(link.format(40111), city="Ottawa"), form_url=apply_page.format(1)) is None
    assert store.refusal(job(link.format(40222), city="Waterloo")).startswith(store.MAYBE)
    assert store.submitting(job(POST.format(40333), title="Data Intern"), form_url=apply_page.format(1)) is None
    # Through both paths, with a form that has no number: the second post waits for the user.
    clean()
    first, second = POST.format(40111), POST.format(40222)
    for posting, city in ((first, "Ottawa, ON"), (second, "Waterloo, ON")):
        store.save_job(job(posting, city=city))
    listing(first)
    assert sent_from_agentsurf(first)[0] == 0
    quiet(autoapply.mark, first, "submitted")
    next_day()
    for again in (lambda: sent_from_agentsurf(second)[1], lambda: fill_forms([(second, FORM.format(CONFIRMS))], fresh=False)):
        listing(second)
        said = again()
        assert store.MAYBE in said and "JOB" not in said and len(store.applied_rows()) == 1, said
        assert status_of(second).startswith("Needs: you, may be the same job"), said
    # The user found out that it's another one, and applied: that's on record too.
    assert quiet(autoapply.mark, second, "submitted")[0] == 0 and status_of(second) is None
    assert [r["url"] for r in store.applied_rows()] == [first, second]


def test_cities_without_accents():
    site = "https://acme.example/jobs/{}"
    for one, other in (("Montréal, QC", "Montreal"), ("Québec City", "Quebec City, QC"), ("Greater Toronto Area", "Toronto, ON")):
        clean()
        store.log_application(job(site.format(1001), city=one), "submitted")
        assert "already applied" in store.refusal(job(site.format(1002), city=other)), one
    assert store.link_key(LINK + "?fbclid=abc") == store.link_key(LINK + "?gclid=1&yclid=2") == store.link_key(LINK)


def test_applied_csv_from_before():
    """The file so far has no `form` column. It's added once, and rows without it, also ones added later, still count."""
    clean()
    old = "date,company,title,location,url,source,status\r\n"
    row = '2026-12-01,Acme,"Intern, {0}",Toronto,https://acme.example/jobs/{0},t,{1}\r\n'
    store.APPLIED_CSV.write_text(old + row.format(1001, "submitted") + row.format(1002, "unconfirmed"), newline="")
    assert store.submitting(job(POST.format(1), title="Data Intern"), form_url="https://acme.example/jobs/1003/apply") is None
    with open(store.APPLIED_CSV, "a", newline="") as f:
        f.write(row.format(1004, "unconfirmed"))  # by hand, or by the old version
    rows = store.applied_rows()
    assert [(r["title"], r["status"], r["form"] or "") for r in rows] == [
        ("Intern, 1001", "submitted", ""), ("Intern, 1002", "unconfirmed", ""),
        ("Data Intern", "unconfirmed", "https://acme.example/jobs/1003/apply"), ("Intern, 1004", "unconfirmed", "")]
    for n in (1002, 1004):
        store.log_application(job(f"https://acme.example/jobs/{n}", title="x"), "submitted")
    store.log_application(job("https://acme.example/jobs/1003", title="x"), "submitted")  # found by its form
    assert [r["status"] for r in store.applied_rows()] == ["submitted"] * 4
    assert store.APPLIED_CSV.read_text().count("date,company") == 1


def test_same_posting_under_another_link():
    same = ["https://www.acme.example/jobs/1", "http://acme.example/jobs/1/", "https://ACME.example/jobs/1#apply",
            "https://acme.example/jobs/1/apply/", "https://acme.example/jobs/1/apply?utm_source=x#form", "https://acme.example/jobs/1?src=li"]
    clean()
    store.log_application(autoapply.sources._job("t", "Acme", "Intern", [], LINK), "submitted")
    for link in same:
        renamed = autoapply.sources._job("t", "Acme Labs", "Something else", [], link)
        assert store.already_applied(renamed) and store.refusal(renamed), link
        assert joblist.add_rows(joblist.HEADER, [{**renamed, "score": 9, "why": ""}], known=LINK)[1] == 0, link
    # Numbers after # and in job parameters do tell jobs apart.
    for a, b in (("https://x.example/jobs#/8238599003", "https://x.example/jobs#/8238532003"),
                 ("https://x.example/jobs?gh_jid=1", "https://x.example/jobs?gh_jid=2"), ("https://x.example/eZ", "https://x.example/Ez")):
        assert store.link_key(a) != store.link_key(b)
    work = "https://acme.wd3.myworkdayjobs.com/{}Careers/job/Toronto/Intern_R1234{}"
    assert len({store.link_key(work.format(a, b)) for a in ("", "en-US/", "fr-CA/")
                for b in ("", "/apply", "/apply/autofillWithResume", "/apply/applyManually?source=x")}) == 1
    assert len({store.link_key(u) for u in (
        "https://boards.greenhouse.io/acme/jobs/123", "https://job-boards.greenhouse.io/acme/jobs/123?gh_src=x",
        "https://boards.greenhouse.io/embed/job_app?for=acme&token=123", "https://acme.example/careers?gh_jid=123")}) == 1
    assert (store.link_key("https://ca.linkedin.com/jobs/view/ml-intern-at-acme-4012345678?trk=x")
            == store.link_key("https://www.linkedin.com/jobs/view/4012345678/"))
    # The ids stay what they always were: the live database is full of them.
    assert store.job_id("https://www.acme.example/jobs/1?src=x") == "8292c80ce29ca264" and store.job_id(LINK) == "d6a1c08994a87c44"
    store.save_job(autoapply.sources._job("t", "Acme", "Intern", [], LINK))
    assert store.job_by_url(same[0])["url"] == LINK


def test_similar_jobs_are_pointed_out():
    """Another link and another title for what may be the same job: the agent gets to see the earlier application."""
    clean()
    store.log_application(autoapply.sources._job("t", "Acme Inc.", "Machine Learning Intern (Summer 2027)", [], LINK), "submitted")

    def found(company, title):
        return len(store.similar(autoapply.sources._job("t", company, title, [], "https://board.example/7")))
    assert found("Acme", "Intern, Machine Learning") == 1 and found("ACME Canada", "Summer Intern") == 1
    assert found("Acme", "Hardware Design Intern") == 0 and found("Other", "Machine Learning Intern") == 0
    other = "https://board.example/7"
    store.save_job(autoapply.sources._job("t", "Acme", "Intern, Machine Learning", [], other))
    said = fill_forms([(other, FORM.format(CONFIRMS))], decide=lambda n, code: "cancel", fresh=False)
    assert "SIMILAR already applied on" in said and "STATUS cancelled" in said, said


def fill_forms(forms, decide=lambda n, code: f"submit {code}", fresh=True):
    """Run autoapply.fill on local pages, all at once: [(job link, html)]. `decide(n, code)` is what the agent writes when
    the n-th form asks to be approved with `code` (None = nothing). Returns what was printed."""
    links, pages = [link for link, _ in forms], {}
    for i, (link, html) in enumerate(forms):
        page = testenv.DATA / f"form-471{i}.html"
        if html is not None:  # None: it leads to the same form as the first
            page.write_text(html)
        pages[link] = (page if html is not None else testenv.DATA / "form-4710.html").as_uri()
    if fresh:
        clean()
        for i, link in enumerate(links):
            store.save_job(autoapply.sources._job("t", "Acme", f"Intern {i}", ["Toronto"], link))
    listing(*links)
    out = io.StringIO()

    async def agent():
        answered = 0
        while True:
            await asyncio.sleep(0.2)
            asking = [line for line in out.getvalue().splitlines() if line.startswith("CONFIRM")]
            for line in asking[answered:]:
                answered += 1
                text = decide(answered, line.partition("submit ")[2])
                if text is not None:
                    await asyncio.sleep(0.5)
                    (Path(line.split()[1]).parent / "decision").write_text(text)

    async def go():
        watching = asyncio.create_task(agent())
        await asyncio.gather(*(autoapply.fill(link) for link in links))
        watching.cancel()
    saved = apply.SUPPORTED, autoapply.find_form, llm.map_fields
    apply.SUPPORTED = apply.re.compile(r"^file:")

    async def find_form(url):
        return pages[url]
    autoapply.find_form = find_form
    llm.map_fields = lambda job, fields, answers, posting="": llm.FormPlan(fills=[], unknown=[])
    try:
        with contextlib.redirect_stdout(out):
            asyncio.run(go())
        return out.getvalue()
    finally:
        apply.SUPPORTED, autoapply.find_form, llm.map_fields = saved


def fill_form(after_submit, before="", **more):
    """One form that does `after_submit` (JavaScript) when it's sent and has the HTML `before` on it from the start."""
    return fill_forms([(LINK, FORM.format(after_submit) + before)], **more)


SECOND = "https://board.example/9"


def test_one_submit_for_two_postings_of_one_form():
    """Both forms are open and approved before either is sent, so the check has to come right before the click."""
    approved = []

    def decide(n, code):  # both approvals are written at once, after the second form asks
        approved.append(code)
        return f"submit {code}"
    said = fill_forms([(LINK, FORM.format(CONFIRMS)), (SECOND, None)], decide)
    assert len(approved) == 2 and said.count("STATUS submitted LOGGED") == 1 and said.count("REFUSED") == 1, said
    assert [r["status"] for r in store.applied_rows()] == ["submitted"]


def test_an_approval_releases_only_its_own_form():
    """Two postings of one company at once: the second form gets the first one's approval, and isn't sent."""
    codes = []

    def decide(n, code):
        codes.append(code)
        return f"submit {codes[0]}"
    said = fill_forms([(LINK, FORM.format(CONFIRMS)), (SECOND, FORM.format(CONFIRMS))], decide)
    assert said.count("STATUS submitted") == 1 and said.count("STATUS cancelled") == 1, said
    folders = [line.split()[1] for line in said.splitlines() if line.startswith("WORK")]
    assert len(set(folders)) == 2 and folders[0].endswith(tuple(store.job_id(link) for link in (LINK, SECOND))), folders


def test_one_form_per_job_at_a_time():
    said = fill_forms([(LINK, FORM.format(CONFIRMS)), (LINK, FORM.format(CONFIRMS))])
    assert said.count("STATUS submitted") == 1 and "already being filled" in said, said


def test_submitting_from_many_processes():
    """Twelve processes about to press Submit for one job at the same moment: one may."""
    clean()
    go = testenv.DATA / "go"
    go.unlink(missing_ok=True)
    code = ("import os, time, store, sources\nj = sources._job('t', 'Acme', 'Intern', [], 'https://acme.example/jobs/1')\n"
            "print('ready', flush=True)\n"
            f"while not os.path.exists({str(go)!r}): time.sleep(0.001)\nprint(store.submitting(j) or 'PRESS')")
    runs = [subprocess.Popen([sys.executable, "-c", code], cwd=CODE, stdout=subprocess.PIPE, text=True) for _ in range(12)]
    for run in runs:
        run.stdout.readline()
    go.touch()
    said = [run.communicate(timeout=30)[0].strip() for run in runs]
    assert said.count("PRESS") == 1 and sum("never confirmed" in line for line in said) == 11, said
    assert [r["status"] for r in store.applied_rows()] == ["unconfirmed"]


def test_old_messages_prove_nothing():
    """"Phone is required" was on the page before Submit, and nothing new came up after it: it may have been sent."""
    hint = "<p class=error>Phone is required</p>"
    said = fill_form("document.title = 'sending'", before=hint)
    assert "STATUS unconfirmed" in said and [r["status"] for r in store.applied_rows()] == ["unconfirmed"], said
    assert status_of(LINK) == autoapply.CHECK_EMAIL
    said = fill_form("document.getElementById('out').innerHTML = '<p class=error>Resume is required</p>'", before=hint)
    assert "STATUS handoff" in said and store.applied_rows() == [] and "Phone" not in status_of(LINK), said


def test_resume_and_transcript_in_one_pdf():
    if not shutil.which("pdfunite"):
        print("   (pdfunite isn't installed: not tested)")
        return
    def pdf(text):
        return (f"%PDF-1.4\n1 0 obj<</Type/Catalog/Pages 2 0 R>>endobj\n2 0 obj<</Type/Pages/Kids[3 0 R]/Count 1>>endobj\n"
                f"3 0 obj<</Type/Page/Parent 2 0 R/MediaBox[0 0 200 200]>>endobj\n%{text}\ntrailer<</Root 1 0 R>>\n%%EOF\n").encode()
    saved = PROFILE["resume_pdf"]
    (testenv.DATA / "cv.pdf").write_bytes(pdf("a"))
    (testenv.DATA / "marks.pdf").write_bytes(pdf("b"))
    PROFILE.update(resume_pdf=str(testenv.DATA / "cv.pdf"), transcript_pdf=str(testenv.DATA / "marks.pdf"))
    try:
        autoapply.fill_scratch()
        assert sorted(f.name for f in autoapply.SCRATCH.iterdir()) == ["cv.pdf", "cv_and_Transcript.pdf", "marks.pdf"]
        both = autoapply.both_in_one()
        assert both.read_bytes().count(b"/MediaBox") == 2
        assert apply.resume_path({"title": "x", "resume": both}) == both
        assert apply.resume_path({"title": "x"}).name == "cv.pdf"
    finally:
        PROFILE["resume_pdf"] = saved
        del PROFILE["transcript_pdf"]


def test_unconfirmed_submit_is_not_retried():
    said = fill_form("document.body.innerHTML = '<p>Hmm, one moment</p>'")
    assert "STATUS unconfirmed" in said, said
    assert [r["status"] for r in store.applied_rows()] == ["unconfirmed"]
    assert status_of(LINK) == autoapply.CHECK_EMAIL
    again = fill_forms([(LINK, None)], fresh=False)
    assert "REFUSED" in again and "never confirmed" in again and "JOB" not in again  # no form was opened
    # Find doesn't bring it back, also under a link with other tracking on it.
    assert not store.is_new(autoapply.sources._job("t", "Acme", "Intern", [], LINK + "?utm_source=x")["id"])
    assert store.saved_ids()[store.link_key(LINK + "/apply?utm_source=x")][1]
    # And another posting that leads to the same form is refused before anything is filled in.
    store.save_job(autoapply.sources._job("t", "Acme Inc", "Internship", [], SECOND))
    again = fill_forms([(SECOND, None)], fresh=False)
    assert "REFUSED" in again and "JOB" not in again, again


def test_crash_during_submit_is_not_retried():
    """Killed between pressing Submit and the answer: the record is already there."""
    clean()
    store.submitting(autoapply.sources._job("t", "Acme", "Intern", ["Toronto"], LINK))
    check = f"import autoapply; print(autoapply.refusal(autoapply.job_for({LINK!r})))"
    fresh = subprocess.run([sys.executable, "-c", check], cwd=CODE, capture_output=True, text=True, check=True)
    assert "never confirmed" in fresh.stdout, fresh


def test_confirmed_rejected_and_cancelled_submits():
    said = fill_form("document.body.innerHTML = '<h1>Thank you for applying!</h1>'")
    assert "STATUS submitted LOGGED" in said and '"Ada"' in said, said  # the fills were shown before the decision
    assert [r["status"] for r in store.applied_rows()] == ["submitted"] and status_of(LINK) is None
    # The form is still there and names the field it wants: nothing was sent, so another try is fine.
    said = fill_form("""document.getElementById('out').innerHTML = '<p class=error>Phone is required</p>'""")
    assert "STATUS handoff" in said and "Phone is required" in status_of(LINK), said
    assert store.applied_rows() == [] and autoapply.refusal(autoapply.job_for(LINK)) is None
    # A vague error can come after the company got it.
    said = fill_form("""document.getElementById('out').innerHTML = '<p class=error>Something went wrong, try again</p>'""")
    assert "STATUS unconfirmed" in said, said
    said = fill_form("document.title = 'sent'", decide=lambda n, code: "cancel")
    assert "STATUS cancelled" in said and store.applied_rows() == [] and status_of(LINK) == joblist.LATER, said


def test_form_ends_with_its_run():
    """A form still waiting for the agent when the run is over gives up at once, instead of staying open to be approved."""
    os.environ["DELPHI_APPLY_RUN"] = "1"
    try:
        asyncio.run(asyncio.wait_for(autoapply._reply(testenv.DATA / "nobody"), 5))
        raise AssertionError("waited")
    except apply.Unanswered as e:
        assert "run ended" in str(e)
    finally:
        del os.environ["DELPHI_APPLY_RUN"]


SURF = ("open(os.environ['SURF_LOG'], 'a').write(sys.argv[-1] + '\\n')\n"
        "print(json.dumps({'ok': True, 'text': 'ok', 'stats': {'url': 'https://login.acme.example/start'}}))\n")
YGG = """
for line in sys.stdin:
    m = json.loads(line)
    if m.get("id") == 1:
        print(json.dumps({"jsonrpc": "2.0", "id": 1, "result": {}}), flush=True)
    elif m.get("id") == 2:
        asked = m["params"]["arguments"]
        ANSWER
        print(json.dumps({"jsonrpc": "2.0", "id": 2, "result": {"content": [], "structuredContent": answer}}), flush=True)
"""


def test_sign_in():
    """Without a ygg rule and with nobody answering, the job is marked and the run goes on. Nothing waits forever."""
    clean()
    listing(LINK)
    log = testenv.DATA / "surf.log"
    os.environ["SURF_LOG"] = str(log)
    program("agentsurf", SURF)
    page = "https://acme.example/login"
    # ygg's own answer when its question got none
    program("ygg", YGG.replace("ANSWER", 'answer = {"status": "error", "code": "no_answer", "message": "Nobody answered."}'))
    code, said = quiet(autoapply.signin, page, LINK)
    assert code == 1 and status_of(LINK) == "Needs sign-in: login.acme.example" and "Nobody answered." in said, said
    assert log.read_text().startswith("engine('mine'); open(")
    # ygg that never answers
    program("ygg", YGG.replace("ANSWER", "time.sleep(60)"))
    start, limit = time.time(), web._ygg_sign_in.__defaults__
    web._ygg_sign_in.__defaults__ = (None, 1)
    try:
        listing(LINK)
        assert quiet(autoapply.signin, page, LINK)[0] == 1 and time.time() - start < 10
        assert status_of(LINK) == "Needs sign-in: login.acme.example"
    finally:
        web._ygg_sign_in.__defaults__ = limit
    # no ygg at all
    (BIN / "ygg").unlink()
    assert quiet(autoapply.signin, page, LINK)[0] == 1


def test_sign_in_only_with_the_address_of_applications():
    """ygg takes whatever single login a site has when it isn't told which. So it's told, every time."""
    clean()
    os.environ["SURF_LOG"] = str(testenv.DATA / "surf.log")
    program("agentsurf", SURF)
    used = testenv.DATA / "signed-in-as"

    def signin(*logins):  # [(user name, title)] saved for the site; answers as ygg 0.2 does
        used.unlink(missing_ok=True)
        program("ygg", YGG.replace("ANSWER", f"""want = asked.get("account", "").lower()
        fits = [u for u, title in {list(logins)!r} if want in ("", u.lower(), title.lower())]
        answer = ({{"status": "signed_in", "account": fits[0]}} if len(fits) == 1 else
                  {{"status": "error", "code": "ambiguous_account" if fits else "no_entry", "message": "..."}})
        if len(fits) == 1: open({str(used)!r}, "w").write(fits[0])"""))
        listing(LINK)
        code, said = quiet(autoapply.signin, "https://acme.example/login", LINK)
        return code, said, used.read_text() if used.exists() else None
    ours, other = ("Ada@example.com", "Acme"), ("ada.school@example.com", "Acme (school)")
    for logins in ([ours], [ours, other], [other, ours]):  # and a sign-in that works leaves the row alone
        code, said, account = signin(*logins)
        assert code == 0 and "SIGNED IN to login.acme.example" in said and account == ours[0], (logins, said)
        assert status_of(LINK) == "Not applied"
    for logins in ([other], [other, ("ada.old@example.com", "Acme (old)")], []):
        code, said, account = signin(*logins)
        assert code == 1 and account is None and "NOT SIGNED IN" in said, (logins, said, account)
        assert status_of(LINK).startswith("Needs: you, login.acme.example wants another email address"), status_of(LINK)
    # A login whose title is our address but whose user name isn't: not taken for a sign-in of ours.
    assert signin((other[0], "ada@example.com"))[0] == 1 and "wants another email address" in status_of(LINK)
    saved = PROFILE.pop("email")
    try:
        assert signin(other)[0] == 1 and not used.exists()  # no address to go by: nobody is signed in
    finally:
        PROFILE["email"] = saved


def test_linkedin_through_agentsurf():
    """Finding reads AgentSurf's JSON, and a search that fails gives no jobs instead of stopping the rest."""
    import sources
    card = {"title": "ML Intern", "company": "Acme", "location": "Toronto, ON", "url": LINK, "posted": "2027-01-01"}
    program("agentsurf", f"""
assert sys.argv[1:7] == ["run", "-s", "delphi-linkedin", "-b", "20000", "--json"] and os.environ["AGENTSURF_STAY_OPEN"] == "0"
print(json.dumps({{"ok": True, "text": "ok: open -> js\\n" + {json.dumps(json.dumps([card, {}]))}, "stats": {{}}}}))
""")
    (job,) = sources.linkedin_jobs("ml intern", "Canada", "canada")
    assert job["title"] == "ML Intern" and job["id"] == store.job_id(LINK) and job["countries"] == ["canada"]
    program("agentsurf", "print(json.dumps({'ok': False, 'text': 'blocked'})); sys.exit(1)\n")
    assert sources.linkedin_jobs("ml intern", "Canada", "canada") == []


if __name__ == "__main__":
    picked = sys.argv[1:]
    for name, fn in list(globals().items()):
        if name.startswith("test_") and (not picked or name in picked):
            fn()
            print("ok", name, flush=True)

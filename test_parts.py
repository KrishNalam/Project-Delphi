"""The two parts and the rules between them: what may import what, one apply run at a time, no second try after an
unconfirmed submit, and sign-ins that can't hang. AgentSurf, ygg and claude are stand-ins; the form is a local file.
Run: python test_parts.py"""
import asyncio
import contextlib
import io
import json
import os
import subprocess
import sys
import time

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
                      "time.sleep(4)\n")
    (testenv.DATA / ".env").write_text("WORKDAY_PASSWORD=pw-from-dotenv\n")
    out = testenv.DATA / "claude.jsonl"
    env = {**os.environ, "PATH": f"{BIN}:/usr/bin:/bin", "OUT": str(out), "ANTHROPIC_API_KEY": "sk-test"}
    command = [sys.executable, "jobs.py", "apply"]
    try:
        first = subprocess.Popen(command, cwd=CODE, env=env, stdout=subprocess.PIPE, text=True)
        for _ in range(100):
            if out.exists():
                break
            time.sleep(0.1)
        started = time.time()
        second = subprocess.run(command, cwd=CODE, env=env, capture_output=True, text=True)
        assert second.returncode == 0 and "already running" in second.stdout, second
        alone = subprocess.run([sys.executable, "autoapply.py", "fill", LINK, str(testenv.DATA / "w")], cwd=CODE, env=env,
                               capture_output=True, text=True)
        assert alone.returncode == 1 and "already running" in alone.stderr, alone
        assert first.poll() is None, f"the first run ended too soon to test this ({time.time() - started:.1f} s)"
        assert first.wait(timeout=30) == 0
        with autoapply.apply_lock() as free:
            assert free  # released afterwards
    finally:
        (testenv.DATA / ".env").unlink()
    (argv, agent_env, cwd), = map(json.loads, out.read_text().splitlines())  # one start only
    prompt = argv[argv.index("-p") + 1]
    assert "{{" not in prompt and "Ada's own notes." in prompt and f"cd {CODE} && {sys.executable} autoapply.py" in prompt
    assert argv[argv.index("--model") + 1] == "claude-opus-5-6" and cwd == str(joblist.DIR)
    assert "WORKDAY_PASSWORD" not in agent_env and "ANTHROPIC_API_KEY" not in agent_env
    assert agent_env["DELPHI_APPLY_RUN"] == "1" and str(testenv.DATA / "cover_letters") in agent_env["AGENTSURF_FILES"]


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


def test_mark():
    """An AgentSurf submit: on record before it's pressed, so if nobody knows how it ended it's never tried again."""
    clean()
    listing(LINK, "https://acme.example/jobs/2")
    assert quiet(autoapply.mark, LINK, "submitting")[0] == 0
    assert [r["status"] for r in store.applied_rows()] == ["unconfirmed"]
    code, said = quiet(autoapply.mark, LINK, "submitting")
    assert code == 1 and "never confirmed" in said
    quiet(autoapply.mark, LINK, "Needs: another look")  # can't be put back in the queue with another status
    assert status_of(LINK) == autoapply.CHECK_EMAIL
    quiet(autoapply.mark, LINK, "not-sent")  # the user looked, or the page said so
    assert store.applied_rows() == [] and autoapply.refusal(autoapply.job_for(LINK)) is None
    quiet(autoapply.mark, LINK, "submitting")
    quiet(autoapply.mark, LINK, "submitted")
    quiet(autoapply.mark, LINK, "submitted")
    assert [r["status"] for r in store.applied_rows()] == ["submitted"]  # one row, settled
    assert status_of(LINK) is None and status_of("https://acme.example/jobs/2") == "Not applied"


def test_companies_never_applied_to():
    clean()
    for company in ("Initech Canada", "Massive Dynamic"):
        listing(LINK, company=company)
        store.DB.execute("delete from jobs")
        assert quiet(autoapply.mark, LINK, "submitting")[0] == 1, company
        _, said = quiet(asyncio.run, autoapply.fill(LINK, testenv.DATA / "never"))
        assert "REFUSED" in said and status_of(LINK).startswith("Skipped"), said
    assert store.applied_rows() == []


FORM = """<!doctype html><title>Form</title><form onsubmit="event.preventDefault(); window.n = (window.n || 0) + 1; {}">
<label for="first">First Name*</label><input id="first" required>
<label for="resume">Resume</label><input type="file" id="resume">
<div id="out"></div><button type="submit">Submit application</button></form>"""


def fill_form(after_submit, decision="submit"):
    """Run autoapply.fill on a local form that does `after_submit` (JavaScript) when it's sent."""
    clean()
    page, work = testenv.DATA / "form.html", testenv.DATA / "work"
    page.write_text(FORM.format(after_submit))
    link = page.as_uri()
    store.save_job({**autoapply.sources._job("t", "Acme", "Intern", ["Toronto"], LINK), "url": LINK})
    listing(LINK)
    work.mkdir(exist_ok=True)
    (work / "decision").write_text("submit")  # left over from another try: must not count

    async def go():
        async def agent():
            while not (work / "confirm.png").exists():
                await asyncio.sleep(0.1)
            await asyncio.sleep(1.5)
            assert store.applied_rows() == []  # nothing is on record, or sent, before the decision
            (work / "decision").write_text(decision)
        await asyncio.gather(autoapply.fill(LINK, work), agent())
    (work / "confirm.png").unlink(missing_ok=True)
    saved = apply.SUPPORTED, autoapply.find_form, llm.map_fields
    apply.SUPPORTED = apply.re.compile(r"^file:")

    async def find_form(url):
        return link
    autoapply.find_form = find_form
    llm.map_fields = lambda job, fields, answers, posting="": llm.FormPlan(fills=[], unknown=[])
    try:
        return quiet(asyncio.run, go())[1]
    finally:
        apply.SUPPORTED, autoapply.find_form, llm.map_fields = saved


def test_unconfirmed_submit_is_not_retried():
    said = fill_form("document.body.innerHTML = '<p>Hmm, one moment</p>'")
    assert "STATUS unconfirmed" in said, said
    assert [r["status"] for r in store.applied_rows()] == ["unconfirmed"]
    assert status_of(LINK) == autoapply.CHECK_EMAIL
    _, again = quiet(asyncio.run, autoapply.fill(LINK, testenv.DATA / "work"))
    assert "REFUSED" in again and "never confirmed" in again and "JOB" not in again  # no form was opened
    # Find doesn't bring it back, also under a link with other tracking on it.
    assert not store.is_new(autoapply.sources._job("t", "Acme", "Intern", [], LINK + "?utm_source=x")["id"])
    # And another posting that leads to the same form is refused before anything is filled in.
    other = {**autoapply.sources._job("t", "Acme Inc", "Internship", [], "https://board.example/9")}
    store.save_job(other)
    form, saved = (testenv.DATA / "form.html").as_uri(), autoapply.find_form

    async def find_form(url):
        return form
    autoapply.find_form = find_form
    try:
        _, again = quiet(asyncio.run, autoapply.fill(other["url"], testenv.DATA / "work"))
    finally:
        autoapply.find_form = saved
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
    said = fill_form("document.title = 'sent'", decision="cancel")
    assert "STATUS cancelled" in said and store.applied_rows() == [] and status_of(LINK) == "Not applied", said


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
    # Several accounts: the one applications are made with. And a sign-in that works leaves the row alone.
    program("ygg", YGG.replace("ANSWER", '''answer = ({"status": "signed_in"} if asked.get("account") == "ada@example.com" else
                  {"status": "error", "code": "ambiguous_account", "message": "Several accounts."})'''))
    listing(LINK)
    code, said = quiet(autoapply.signin, page, LINK)
    assert code == 0 and "SIGNED IN to login.acme.example" in said and status_of(LINK) == "Not applied", said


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

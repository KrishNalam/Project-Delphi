"""Local state: SQLite for jobs we've seen and settings, applied.csv for the application log."""
import contextlib
import csv
import fcntl
import hashlib
import json
import os
import re
import shutil
import sqlite3
import threading
import unicodedata
from datetime import date
from urllib.parse import unquote_plus, urlparse

from config import PROFILE, ROOT
from filters import GENERIC, SERVICES, SYSTEMS, block_term, company_in

def open_db(path):
    db = sqlite3.connect(path, timeout=30, check_same_thread=False)
    db.create_function("link_key", 1, lambda url: link_key(url))
    db.executescript("""
    create table if not exists jobs (id text primary key, data text, status text default 'new',
                                     seen_at text default current_timestamp);
    create table if not exists settings (key text primary key, value text);
    """)
    if "updated_at" not in [row[1] for row in db.execute("pragma table_info(jobs)")]:  # databases from before /week
        db.execute("alter table jobs add column updated_at text")
        db.commit()
    return db


DB = open_db(ROOT / "delphi.db")
LOCK = threading.RLock()  # the digest runs in a worker thread while Telegram handlers use the same connection
_locked = False


@contextlib.contextmanager
def records():
    """Hold this to check the records and change them in one step: one thread of one process at a time. Every form is
    filled by its own process, so without it two could both see "not applied yet"."""
    global _locked
    with LOCK:
        if _locked:  # already ours, further up
            yield
            return
        with open(ROOT / "applied.csv.lock", "a") as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            _locked = True
            try:
                yield
            finally:
                _locked = False  # closing the file lets go of it
# auto_min: digest picks scoring at least this get applied to without a tap (None = off).
DEFAULTS = {"countries": ["canada", "usa"], "count": 8, "paused": False, "last_digest": "", "workday_accounts": [],
            "auto_min": None, "source_counts": {},
            "blocked": [], "last_weekly": ""}


def _run(sql, args=()):
    with LOCK:
        rows = DB.execute(sql, args).fetchall()
        DB.commit()
        return rows


def get_setting(key):
    rows = _run("select value from settings where key = ?", (key,))
    return json.loads(rows[0][0]) if rows else DEFAULTS[key]


def set_setting(key, value):
    _run("insert or replace into settings values (?, ?)", (key, json.dumps(value)))


def is_new(job_id):
    """Not shown to you yet (unknown jobs count as new)."""
    rows = _run("select status from jobs where id = ?", (job_id,))
    return not rows or rows[0][0] == "new"


def save_job(job):
    _run("insert or ignore into jobs (id, data) values (?, ?)", (job["id"], json.dumps(job)))


def update_job(job):
    """Overwrite a saved job's data, e.g. with the posting's real URL once a short link is followed."""
    _run("update jobs set data = ? where id = ?", (json.dumps(job), job["id"]))


def get_job(job_id):
    rows = _run("select data from jobs where id = ?", (job_id,))
    return json.loads(rows[0][0]) if rows else None


# Of several saved jobs with one link, the one that says most: applied to, then shown, then only seen.
WEIGHT = "(status in ('submitting', 'unconfirmed', 'submitted', 'manual')) * 2 + (status != 'new')"


def job_by_url(url):
    """The saved job for a link, or None. Its id is the hash of the link it was first found under, so a short link
    that find followed, or the same link written differently, is looked up by where it leads."""
    key = link_key(url)
    job = get_job(job_id(url))
    # Not when it got that id from a longer link whose job number was dropped then: that's another job.
    if job and (link_key(job["url"]) == key or _old_id(job["url"]) != job["id"]):
        return job
    rows = _run("select data from jobs where link_key(json_extract(data, '$.url')) = ? order by " + WEIGHT + " desc limit 1", (key,))
    return json.loads(rows[0][0]) if rows else None


def saved_ids():
    """{link_key: (id, was it shown or applied to before)} of every saved job."""
    found = {}
    for id, data, status in _run("select id, data, status from jobs order by " + WEIGHT):
        found[link_key(json.loads(data)["url"])] = id, status != "new"
    return found


def set_status(job_id, status):
    _run("update jobs set status = ?, updated_at = current_timestamp where id = ?", (status, job_id))


def jobs_with_status(statuses, days):
    """Jobs whose status became one of `statuses` in the last `days` days, newest first."""
    marks = ", ".join("?" * len(statuses))
    rows = _run(f"select data from jobs where status in ({marks}) and updated_at >= datetime('now', ?) "
                "order by updated_at desc", (*statuses, f"-{days} days"))
    return [json.loads(data) for (data,) in rows]


def job_status(job_id):
    rows = _run("select status from jobs where id = ?", (job_id,))
    return rows[0][0] if rows else None


def status_counts():
    """{'shown': 12, 'submitted': 3, ...} over every job ever seen."""
    return dict(_run("select status, count(*) from jobs group by status"))


# applied.csv is the source of truth for "did I already apply?". Add rows by hand for
# applications you sent outside the bot and those jobs get skipped too.
APPLIED_CSV = ROOT / "applied.csv"
CSV_FIELDS = ["date", "company", "title", "location", "url", "source", "status", "form"]  # form: the page Submit was pressed on
# unconfirmed: Submit was pressed and nothing said whether it went through. Counts as applied, so it's never tried again
# by itself: check your email, then run autoapply.py mark <link> submitted, or not-sent to allow another try.
DONE = {"submitted", "manual", "unconfirmed"}


# Query parameters that say where a visitor came from or how the page looks. Everything else may name the job: every job
# site has its own (gh_jid, career_job_req_id, opportunityId, id, ...), so what isn't listed here is kept.
TRACKING = re.compile(r"^(utm\w*|mc_[ce]id|(fb|[fgy])clid|gbraid|wbraid|msclkid|_hs\w+|_ga|gh_src|src|source|referrer|trk\w*"
                      r"|trackingid|lever-(source|origin|via)\S*|indeed-apply-token|cmpid|jbsrc|intlink|iisn?"
                      r"|lang|language|locale|previouslocale|mobile|needsredirect|embed|in_iframe|icims|tz|tzname)(=|$)"
                      r"|^ref(id)?=(?!.*\d{3})", re.I)  # ?ref=linkedin, but ?ref=4711 may be the job
# What ids were made from before: only these parameters were kept.
OLD_JOB_PARAMS = re.compile(r"^(gh_jid|token|jobid|job_id|jid|jk|reqid|requisitionid)=", re.I)


def canonical(url):
    """One posting, many links: drop tracking parameters, a trailing /apply or /application, and a #fragment, unless it's
    a page of its own (#/jobs/12) or has a number in it. Still a working link."""
    base, _, fragment = url.partition("#")
    base, _, query = base.partition("?")
    keep = sorted(p for p in query.split("&") if p and not TRACKING.match(p))
    if fragment.startswith(":~:") or not re.search(r"^!?/.|\d", fragment):
        fragment = ""
    if not fragment:
        base = re.sub(r"/(apply|application)$", "", base.rstrip("/"))
    return base + ("?" + "&".join(keep) if keep else "") + ("#" + fragment.rstrip("/") if fragment else "")


# Here the path alone names the job (/acme/<id>, /job/Toronto/Intern_R12), so no parameter does.
PATH_ONLY = re.compile(r"(^|\.)(lever\.co|ashbyhq\.com|workable\.com|smartrecruiters\.com|myworkday(jobs|site)\.com)$")


def link_key(url):
    """What two links to one posting have in common. Only for comparing: it isn't a working link. On top of canonical()
    it knows http/https, www., the case of the host, and the different addresses some job sites have for one posting."""
    rest = re.sub(r"^https?://(www\.)?", "", canonical((url or "").strip()), flags=re.I)
    address, mark, query = rest.partition("?")
    host, slash, path = address.partition("/")
    host = host.lower()
    params = {k.lower(): v for k, _, v in (p.partition("=") for p in query.split("#")[0].split("&"))} if mark else {}
    if (n := params.get("gh_jid", "")).isdigit() or host.endswith("greenhouse.io") and (
            n := params.get("token", "") or (re.search(r"/jobs/(\d+)", path) or [0, ""])[1]).isdigit():
        return f"greenhouse.io/{n}"  # one number over all its boards, its embeds and the companies' own pages
    if host.endswith("linkedin.com") and (match := re.match(r"jobs/view/(?:[^/]*-)?(\d+)$", path)):
        return f"linkedin.com/{match[1]}"
    if host.endswith("indeed.com") and params.get("jk"):
        return f"indeed.com/{params['jk']}"
    if re.search(r"(^|\.)myworkday(jobs|site)\.com$", host):  # /en-US/..., .../apply/autofillWithResume
        path = re.sub(r"/apply(/\w+)?$", "", re.sub(r"^[a-z]{2}-[a-z]{2}/", "", path, flags=re.I))
    if PATH_ONLY.search(host) and re.search(r"\d", path):
        return f"{host}/{path}"
    query = "&".join(sorted(re.sub(r"^[^=&]+", lambda m: m[0].lower(), unquote_plus(p)) for p in query.split("&"))) if mark else ""
    return host + slash + path + mark + query


def job_id(url):
    """The id a posting gets when it's first seen. Use saved_ids() or job_by_url() to find the one it already has: a job
    saved earlier, or under another link, keeps its id."""
    return _hash(canonical(url))


def _hash(text):
    return hashlib.sha1(text.encode()).hexdigest()[:16]


def _old_id(url):
    """The id this link had before the parameters that canonical() keeps were kept."""
    base, _, query = url.partition("?")
    keep = sorted(p for p in query.split("&") if OLD_JOB_PARAMS.match(p))
    return _hash(re.sub(r"/(apply|application)$", "", base.rstrip("/")) + ("?" + "&".join(keep) if keep else ""))


def _key(company, title):
    return re.sub(r"[^a-z0-9]", "", f"{company}{title}".lower())


def applied_rows(path=None):
    path = path or APPLIED_CSV
    if not path.exists():
        return []
    with open(path, newline="") as f:
        return list(csv.DictReader(f))


# Places that don't say which city.
VAGUE_PLACE = re.compile(r"^$|unknown|remote|hybrid|location|various|multiple|^(canada|us|usa|united states|ontario|north america)$", re.I)


def _cities(job):
    """Its cities, compared without accents: Montréal is Montreal, and the Greater Toronto Area is Toronto."""
    places = job.get("locations") or (job.get("location") or "").split(";")
    plain = ("".join(c for c in unicodedata.normalize("NFKD", p.split(",")[0]) if not unicodedata.combining(c)).strip()
             for p in places)
    return {re.sub(r"^greater | (metropolitan )?area$", "", city.lower()) for city in plain if not VAGUE_PLACE.search(city)}


# A job's number or code: a UUID, three digits or more that aren't a year, or letters and digits mixed (1A2B3C4D5E).
JOB_NUMBER = re.compile(r"[0-9a-f]{8}-[0-9a-f-]{27}|(?=[a-z\d]*\d[a-z]+\d)[a-z\d]{8,}|(?<!\d)(?!20[2-4]\d(?!\d))\d{3,}", re.I)
JOB_PARAM = re.compile(r"job|req|post|position|vacanc|opening|opportunit|^(token|jid|jk|p?id|ref|refid)$", re.I)


def _numbers(url):
    """The job numbers in a link: in its path, and in the parameters that can name a job (not a session or a company)."""
    path, _, query = link_key(url).partition("/")[2].partition("?")
    named = [v for k, _, v in (p.partition("=") for p in query.split("&")) if JOB_PARAM.search(k)]
    return {n.lower() for part in (path, *named) for n in JOB_NUMBER.findall(part)}


def _employers_own(job):
    """Is its link in the employer's own applicant system, or on the employer's own site? Job boards number their posts,
    often one per city for a single job, so there another number doesn't mean another job."""
    url = "https://" + link_key(job["url"])
    name = " ".join(w for w in block_term(job["company"]).split() if w not in LEGAL)
    host = urlparse(url).hostname or ""
    return bool(SYSTEMS.search(host) or not SERVICES.search(host) and company_in({"company": "", "url": url}, [name]))


def _other_job(job, row):
    """Same company and title, but surely not the same job: in other cities, and with different numbers in one applicant
    system of the employer's."""
    here, there = _cities(job), _cities(row)
    mine, theirs = _numbers(job["url"]), _numbers(row["url"])
    return bool(here and there and not here & there and mine - theirs and theirs - mine and _employers_own(job)
                and link_key(job["url"]).split("/")[0] == link_key(row["url"]).split("/")[0])


def _links(job):
    """What its link and its form's address compare as. A form's address without a job number of its own, like /apply, is
    every job's there and says nothing."""
    form = job.get("form") or ""
    return {link_key(u) for u in (job["url"], form if _numbers(form) else "") if u.strip()}


def same_job(job, rows):
    """(row, sure) for the row that is this job, else (None, False). Sure: the same link or form, or the same company and
    title in the same city. Not sure: the same company and title, and nothing that tells the two apart. A row with no URL
    stands for every posting from that company."""
    key, links, company = _key(job["company"], job["title"]), _links(job), _key(job["company"], "")
    for row in rows:
        if links & _links(row) or (
                not row["url"].strip() and _key(row["company"], "") == company):
            return row, True
    titled = [r for r in rows if _key(r["company"], r["title"]) == key and not _other_job(job, r)]
    for row in titled:
        if _cities(job) & _cities(row):
            return row, True
    return (titled[0], False) if titled else (None, False)


def already_applied(job, path=None, sure=False):
    """The applied.csv row for this job, else None. With `sure`, not one that may be another job of the same name."""
    row, certain = same_job(job, [r for r in applied_rows(path) if r["status"] in DONE])
    return row if certain or not sure else None


LEGAL = {"inc", "corp", "corporation", "ltd", "limited", "llc", "co", "company", "group", "the", "technologies", "technology"}


def similar(job, path=None):
    """Rows of applied.csv that may be this same job under another link and name: the same company, and at least half
    of the title's telling words ("intern" and "summer" aren't) in common, or none to tell them apart by."""
    def telling(title):
        return set(block_term(title).split()) - GENERIC

    company, title = set(block_term(job["company"]).split()) - LEGAL, telling(job["title"])
    found = []
    for row in applied_rows(path):
        theirs, other = set(block_term(row["company"]).split()) - LEGAL, telling(row["title"])
        if row["status"] in DONE and company and theirs and (company <= theirs or theirs <= company) and (
                not title or not other or 2 * len(title & other) >= min(len(title), len(other))):
            found.append(row)
    return found


def refusal(job, sure=False):
    """Why this job must not be applied to, else None. With `sure`, without what may be another job of the same name: the
    form's own link can still tell them apart."""
    if name := company_in(job, PROFILE.get("never_apply")):
        return f"never apply to {name} (profile.yaml)"
    if name := company_in(job, PROFILE.get("apply_yourself")):
        return f"the user applies to {name} themselves (profile.yaml)"
    if unconfirmed(job):
        return "Submit was already pressed once and never confirmed"
    if row := already_applied(job, sure=True):
        return f"already applied on {row['date']} ({row['status']})"
    if not sure and (row := already_applied(job)):
        return f"{MAYBE} on {row['date']}: same company and title, and nothing tells them apart"
    return None


MAYBE = "may be the same job as the one applied to"  # for the user to decide


def _drop_unconfirmed(job, path, status=None):
    """Give this job's unconfirmed row another status, or remove it (None). False if there's no such row.
    Every other line of the file stays as it is."""
    if not path.exists():
        return False
    with open(path, newline="") as f:
        rows = list(csv.reader(f))
    names = rows[0] if rows else []
    if not {"url", "status", "company", "title"} <= set(names):
        return False
    waiting = [(i, dict(zip(names, row + [""] * len(names)))) for i, row in enumerate(rows) if i and len(row) <= len(names)]
    waiting = [(i, row) for i, row in waiting if row["status"] == "unconfirmed"]
    found, sure = same_job(job, [row for _, row in waiting])
    if not sure:
        return False
    i = next(i for i, row in waiting if row is found)
    if status:
        rows[i][names.index("status")] = status
    else:
        del rows[i]
    _rewrite(path, rows)
    return True


def _rewrite(path, rows):
    new = path.with_name(path.name + ".new")
    with open(new, "w", newline="") as f:
        csv.writer(f).writerows(rows)
    if path.exists():
        shutil.copymode(path, new)
    os.replace(new, path)


def log_application(job, status, path=None):
    """Add the job's row, or settle the unconfirmed one it already has."""
    path = path or APPLIED_CSV
    with records():
        if status != "unconfirmed" and _drop_unconfirmed(job, path, status):
            return
        rows = []
        if path.exists():
            with open(path, newline="") as f:
                rows = list(csv.reader(f))
        names = rows[0] if rows else []
        if missing := [n for n in CSV_FIELDS if n not in names]:  # a new file, or one from before `form`
            names = names + missing
            _rewrite(path, [names, *(row + [""] * (len(names) - len(row)) for row in rows[1:])])
        with open(path, "a", newline="") as f:
            csv.DictWriter(f, names).writerow({"date": date.today().isoformat(), "company": job["company"], "title": job["title"],
                             "location": "; ".join(job.get("locations") or []), "url": job["url"],
                             "source": job.get("source", ""), "status": status, "form": job.get("form", "")})


# What filling a form adds to a job. It belongs to the form, not in the database.
FORM_ONLY = ("cover_letter", "posting", "fills", "seen_as", "resume", "refused", "form")


def submitting(job, form_url=None):
    """Call right before Submit is pressed, and press it only if this returns None: else it returns why not. The check
    and the record are one locked step, so of two forms for one job only one is ever sent. From here on nobody can tell
    whether it went through, so it's on record as unconfirmed until log_application() says it did or not_sent() says it
    didn't, even if we crash in between. `form_url`: the address of the page with the form. It goes on record too, so the
    same form is refused later, whatever link leads there."""
    job = {**job, "form": form_url or ""}
    with records():
        if why := refusal(job):
            return why
        if name := form_url and company_in({**job, "url": form_url}, [*(PROFILE.get("never_apply") or []),
                                                                      *(PROFILE.get("apply_yourself") or [])]):
            return f"never apply to {name} (profile.yaml)"
        save_job({k: v for k, v in job.items() if k not in FORM_ONLY})
        set_status(job["id"], "submitting")
        log_application(job, "unconfirmed")
        return None


def not_sent(job):
    """The site itself showed that nothing was sent (a rejected field, a CAPTCHA, a code to enter first)."""
    with records():
        _drop_unconfirmed(job, APPLIED_CSV)
        set_status(job["id"], "failed")


def unconfirmed(job):
    """Was Submit pressed for this job without us ever learning whether it went through?"""
    if row := already_applied(job, sure=True):
        return row["status"] == "unconfirmed"
    return job_status(job["id"]) in ("submitting", "unconfirmed")

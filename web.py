"""The web helpers finding and applying share: links, AgentSurf (the agents' browser) and Yggdrasil (`ygg`, signs in
from the user's password manager without showing the password).

Nothing here waits for a person for longer than its timeout.
"""
import json
import logging
import os
import re
import subprocess
import threading
import urllib.request
from html import unescape
from urllib.parse import urlparse

from config import PROFILE, env
from filters import SERVICES, block_term

log = logging.getLogger(__name__)
AGENTSURF = env("AGENTSURF_BIN", os.path.expanduser("~/.agentsurf/bin/agentsurf"))
YGG = env("YGG_BIN", os.path.expanduser("~/.local/bin/ygg"))
YGG_AGENT = "claude"  # the name the user's ygg rules are written for
# ygg keeps a question open for 2 minutes, then signs in for up to 2 more, or 90 s longer with a code from a phone.
SIGN_IN_TIMEOUT = 340
GH_JID = re.compile(r"[?&]gh_jid=(\d+)")


def direct_url(url):
    """Career pages that embed Greenhouse name the job with ?gh_jid=123; Greenhouse redirects its embed link for that
    id to the form itself (careers.withwaymo.com/jobs?gh_jid=8306841 -> job-boards.greenhouse.io/embed/...)."""
    if match := GH_JID.search(url):
        return f"https://boards.greenhouse.io/embed/job_app?token={match[1]}"
    return url


def final_url(url):
    """Where a short link (go.vansh.nyc/eZ -> jobs.ashbyhq.com/...) lands, so the right filler picks it up."""
    try:
        request = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(request, timeout=20) as r:
            return r.url
    except Exception:  # some sites refuse scripts; the link itself is the best we have
        return url


def fetch(url):
    """(where it landed, its HTML), or (url, "") when the site refuses."""
    try:
        request = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(request, timeout=20) as r:
            return r.url, r.read(500_000).decode("utf-8", "replace")
    except Exception:
        return url, ""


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
    if "linkedin.com" in host and (match := re.match(r"(.+?) hiring (.+?) in .+\| LinkedIn$", page)):
        return match[1], match[2]
    # e.g. altera.wd1.myworkdayjobs.com/.../Software-Intern_R03373 -> Altera, "Software Intern"
    slug = urlparse(url).path.rstrip("/").rsplit("/", 1)[-1]
    # jobs.lever.co/acme/..., boards.greenhouse.io/acme/...: the company is the first path segment
    name = host.removeprefix("www.").split(".")[0]
    if name in ("jobs", "boards", "job-boards", "apply", "careers"):
        name = urlparse(url).path.strip("/").split("/")[0] or name
    site = "" if SERVICES.search(host) else meta("og:site_name")  # there it's the service's name
    company = site if site and not AGGREGATORS.search(site) else name.title()
    if (service := SERVICES.search(host)) and block_term(company).replace(" ", "") in service[0]:
        company = "Unknown company"  # a form or job board that doesn't say whose it is
    title = re.sub(r"_R?\d+$", "", slug).replace("-", " ").strip()
    if len(title) < 4 or title.lower() in ("jobs", "careers", "job", "apply", "application", "opening"):
        title = url  # "jobs" for every /jobs?id= link would make them all one posting
    return company, meta("og:title") or title


def company_names(url, html):
    """Every name a posting's or form's own page gives its company: title, og:site_name, and the job data for search
    engines. A company read from a link or a listing can be wrong, so the never-apply list is checked against these.
    On a form service or job board the page's own name is that service's ("Google Docs"), so there only the job's data
    and a title that names the company count. Workday and iCIMS pages can carry the company's name there."""
    site = re.findall(r'<meta[^>]+property="og:site_name"[^>]*content="([^"]*)"', html, re.I)
    names = [describe(url, html)[0]] if html else []
    if SERVICES.search(host := urlparse(url).hostname or ""):
        names = [n for n in names if n not in site and block_term(n).replace(" ", "") not in host.replace("-", "")]
        if re.search(r"(^|\.)(myworkday(jobs|site)|icims)\.com$", host):
            names += [n for n in site if not re.match(r"(workday|icims)\b", n.strip(), re.I)]
    else:
        names += site
    for data in re.findall(r'"hiringOrganization"\s*:\s*(\{.{0,1000}|"[^"]*")', html, re.S):
        names += re.findall(r'"name"\s*:\s*"([^"]+)"', data)[:1] if data.startswith("{") else [data.strip('"')]
    return sorted({unescape(unescape(n)).strip() for n in names} - {""})


def surf(program, session, budget=2000, timeout=180, keep_open=False):
    """Run an AgentSurf program and return its result: {"ok", "text", "stats"}. Raises if it fails or takes too long.
    keep_open leaves the page open for 10 minutes (ygg needs the tab); otherwise nothing stays running."""
    out = subprocess.run([AGENTSURF, "run", "-s", session, "-b", str(budget), "--json", program],
                         capture_output=True, text=True, timeout=timeout,
                         env=os.environ | ({} if keep_open else {"AGENTSURF_STAY_OPEN": "0"}))
    result = json.loads(out.stdout)
    if not result.get("ok"):
        raise RuntimeError(f"agentsurf: {result.get('text', '')[:300]}")
    return result


def _ygg_sign_in(url, account=None, timeout=SIGN_IN_TIMEOUT):
    """ygg's sign_in on the open tab that shows `url`, over its MCP server (it has no command for this). Returns its
    answer, e.g. {"status": "signed_in"} or {"status": "error", "code": "no_entry", "message": ...}."""
    call = {"url": url, **({"account": account} if account else {})}
    messages = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
            "protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "delphi", "version": "1"}}},
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "sign_in", "arguments": call}}]
    try:
        ygg = subprocess.Popen([YGG, "mcp", "--agent", YGG_AGENT], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                               stderr=subprocess.DEVNULL, text=True)
    except OSError as e:
        return {"status": "error", "code": "no_ygg", "message": str(e)}
    timer = threading.Timer(timeout, ygg.kill)  # closes its output, which ends the loop below
    timer.start()
    try:
        for message in messages:
            ygg.stdin.write(json.dumps(message) + "\n")
        ygg.stdin.flush()  # left open: ygg cancels everything when its input ends
        for line in ygg.stdout:
            answer = json.loads(line)
            if answer.get("id") == 2 and "method" not in answer:
                result = answer.get("result") or {}
                return (result.get("structuredContent") or json.loads(result["content"][0]["text"]) if result else
                        {"status": "error", "code": "refused", "message": str(answer.get("error"))[:300]})
        return {"status": "error", "code": "timeout", "message": f"ygg gave no answer within {timeout} s"}
    except (OSError, ValueError, KeyError, IndexError) as e:
        return {"status": "error", "code": "no_answer", "message": str(e)[:300]}
    finally:
        timer.cancel()
        ygg.kill()
        ygg.wait()


# What sign_in says when the password manager has no login there for the address applications use.
OTHER_ADDRESS = "wants another email address (no saved login for the one in profile.yaml)"


def sign_in(url, session="delphi-signin"):
    """Open `url` (a sign-in page) in the user's always-on browser and have ygg sign in there. Returns (host, problem):
    problem is "" when signed in. Without a ygg rule for the site, and nobody answering ygg's question, the problem
    says so after about 2 minutes. Afterwards that browser is signed in: use engine('mine') in AgentSurf.
    Only ever with the address applications use: left to itself, ygg takes the one login a site has, whosever it is."""
    host, address = urlparse(url).hostname or url, PROFILE.get("email")
    if not address:
        return host, "profile.yaml has no email"
    try:
        page = surf(f"engine('mine'); open({json.dumps(url)})", session, timeout=90, keep_open=True)
    except Exception as e:
        return host, f"couldn't open the page: {str(e)[:200]}"
    url = page.get("stats", {}).get("url") or url  # where it landed: the sign-in can be on another host
    host = urlparse(url).hostname or host
    answer = _ygg_sign_in(url, account=address)
    used = answer.get("account") or address  # ygg also takes a login by its title
    if answer.get("code") == "no_entry" or used.lower() != address.lower():
        return host, OTHER_ADDRESS
    if answer.get("status") == "signed_in":
        return host, ""
    return host, (answer.get("message") or answer.get("reason") or answer.get("status") or "no answer")[:200]

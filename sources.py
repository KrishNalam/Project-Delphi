"""Job sources. Each returns a list of jobs in the shape _job() builds."""
import hashlib
import json
import logging
import os
import re
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime

from config import PROFILE, env
from store import canonical

log = logging.getLogger(__name__)

LIST_OWNERS = ["SimplifyJobs", "vanshb03"]  # each starts a Summer<year>-Internships repo every August
MAX_AGE_DAYS = 7

PROVINCES = "ON|QC|BC|AB|MB|SK|NS|NB|NL|PE|YT|NT|NU"
STATES = ("AL|AK|AZ|AR|CA|CO|CT|DE|DC|FL|GA|HI|ID|IL|IN|IA|KS|KY|LA|ME|MD|MA|MI|MN|MS|MO|MT|NE|NV|NH|NJ|NM|NY|"
          "NC|ND|OH|OK|OR|PA|RI|SC|SD|TN|TX|UT|VT|VA|WA|WV|WI|WY")
STATE_NAMES = {
    "alabama", "alaska", "arizona", "arkansas", "california", "colorado", "connecticut", "delaware", "florida",
    "georgia", "hawaii", "idaho", "illinois", "indiana", "iowa", "kansas", "kentucky", "louisiana", "maine",
    "maryland", "massachusetts", "michigan", "minnesota", "mississippi", "missouri", "montana", "nebraska",
    "nevada", "new hampshire", "new jersey", "new mexico", "new york", "north carolina", "north dakota", "ohio",
    "oklahoma", "oregon", "pennsylvania", "rhode island", "south carolina", "south dakota", "tennessee", "texas",
    "utah", "vermont", "virginia", "washington", "west virginia", "wisconsin", "wyoming",
}
US_CITIES = {"nyc", "sf", "south sf", "la"}  # SimplifyJobs writes these without a state
SEARCH_COUNTRY = {"canada": ("Canada", "Canada"), "usa": ("United States", "USA")}  # (location, Indeed country)


def country_of(location):
    """'canada', 'usa', 'other', or None when it can't tell (e.g. bare 'Remote')."""
    location = re.sub(r"^remote in ", "", location, flags=re.I)  # "Remote in UK" names a country, bare "Remote" doesn't
    low = location.lower()
    if "canada" in low or re.search(rf",\s*({PROVINCES})\b", location):
        return "canada"
    if (re.search(r"\b(usa|united states)\b|\bu\.s\.", low) or re.search(rf",\s*({STATES})\b", location)
            or low in STATE_NAMES or low in US_CITIES or re.search(r"\bUS\b", location)):
        return "usa"
    return None if "remote" in low else "other"


def _job(source, company, title, locations, url, posted=None, sponsorship="Other", description="", countries=None,
         degrees=(), terms=()):
    """degrees / terms: what the listing says it's open to ("PhD", "Summer 2027"); empty when it doesn't say."""
    return {
        "id": hashlib.sha1(canonical(url).encode()).hexdigest()[:16],
        "source": source, "company": company, "title": title, "locations": locations or ["Unknown"],
        "url": url, "posted": posted or time.time(), "sponsorship": sponsorship, "description": description,
        "countries": countries or list({country_of(loc) for loc in locations}) or [None],
        "degrees": list(degrees), "terms": [t for t in terms if t and t != "N/A"],
    }


def _get_json(url, headers=None):
    with urllib.request.urlopen(urllib.request.Request(url, headers=headers or {}), timeout=60) as r:
        return json.load(r)


def repos(today=None):
    """This year's and next year's lists, so the bot moves on to Summer2028 by itself when those repos appear."""
    year = (today or datetime.now()).year
    return [f"{owner}/Summer{y}-Internships" for owner in LIST_OWNERS for y in (year, year + 1)]


def github_repos():
    """Community internship lists (SimplifyJobs listings.json format)."""
    cutoff = time.time() - MAX_AGE_DAYS * 86400
    jobs = []
    for repo in repos():
        try:
            listings = _get_json(f"https://raw.githubusercontent.com/{repo}/dev/.github/scripts/listings.json")
        except urllib.error.HTTPError as e:
            if e.code != 404:  # 404: that year's list doesn't exist (yet, or any more)
                log.warning("%s: %s", repo, e)
            continue
        except Exception as e:  # one dead source shouldn't kill the digest
            log.warning("%s: %s", repo, e)
            continue
        for x in listings:
            if x.get("active") and x.get("is_visible", True) and x.get("date_posted", 0) >= cutoff:
                jobs.append(_job(repo.split("/")[0], x["company_name"], x["title"], x.get("locations", []),
                                 x["url"], x["date_posted"], x.get("sponsorship", "Other"),
                                 degrees=x.get("degrees") or [],
                                 terms=x.get("terms") or ([x["season"]] if x.get("season") else [])))
    # Last year's repo can mirror this year's listings: one job per posting.
    return list({(job["source"], job["id"]): job for job in jobs}.values())


AGENTSURF = os.path.expanduser("~/.agentsurf/bin/agentsurf")
# LinkedIn's public job search page, read in agentsurf's real browser: jobspy's guest API gets 429 every day.
LINKEDIN_CARDS_JS = (
    'JSON.stringify([...document.querySelectorAll("ul.jobs-search__results-list li")].map(li=>({'
    'title:li.querySelector("h3")?.innerText.trim(),company:li.querySelector("h4")?.innerText.trim(),'
    'location:li.querySelector(".job-search-card__location")?.innerText.trim(),'
    'url:li.querySelector("a.base-card__full-link")?.href?.split("?")[0],'
    'posted:li.querySelector("time")?.getAttribute("datetime")})))')


def linkedin_jobs(term, location, country, hours=72):
    """One LinkedIn search (public listings, no sign-in) through agentsurf. Returns [] if it fails."""
    url = ("https://www.linkedin.com/jobs/search?" +
           urllib.parse.urlencode({"keywords": term, "location": location, "f_TPR": f"r{hours * 3600}"}))
    program = f"open({json.dumps(url)}); js({json.dumps(LINKEDIN_CARDS_JS)})"
    try:
        out = subprocess.run([AGENTSURF, "run", "-s", "delphi-linkedin", "-b", "20000", "--json", program],
                             capture_output=True, text=True, timeout=180)
        text = json.loads(out.stdout)["text"]
        cards = json.loads(text[text.index("["):])
    except Exception as e:
        log.warning("linkedin (agentsurf) %s / %s: %s", country, term, e)
        return []
    jobs = []
    for c in cards:
        if not (c.get("url") and c.get("title") and c.get("company")):
            continue
        posted = time.mktime(time.strptime(c["posted"], "%Y-%m-%d")) if c.get("posted") else None
        jobs.append(_job("linkedin", c["company"], c["title"], [c["location"]] if c.get("location") else [],
                         c["url"], posted, countries=[country]))
    return jobs


def jobspy_jobs(countries):
    """Indeed via python-jobspy, LinkedIn via agentsurf (linkedin_jobs). Guest listings only."""
    from jobspy import scrape_jobs  # pulls in pandas, so only import when used

    jobs = []
    for country in countries:
        location, indeed_country = SEARCH_COUNTRY[country]
        for term in PROFILE.get("search_terms", ["software engineering intern"]):
            try:
                df = scrape_jobs(site_name=["indeed"], search_term=term, location=location,
                                 country_indeed=indeed_country, results_wanted=25, hours_old=72)
            except Exception as e:
                log.warning("jobspy indeed %s / %s: %s", country, term, e)
                df = None
            for r in ([] if df is None else df.fillna("").to_dict("records")):
                # Prefer the company's own posting so we apply there, not through the board.
                url = r.get("job_url_direct") or r["job_url"]
                posted = r.get("date_posted")
                posted = time.mktime(posted.timetuple()) if hasattr(posted, "timetuple") else None
                jobs.append(_job(r["site"], r["company"], r["title"], [r["location"]] if r["location"] else [], url,
                                 posted, description=str(r.get("description", "")), countries=[country]))
            jobs += linkedin_jobs(term, location, country)
    return jobs

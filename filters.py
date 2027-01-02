"""Rule-based filtering. Cheap and predictable, runs before any LLM call."""
import re
from urllib.parse import parse_qs, unquote, urlparse

INTERN = re.compile(r"\bintern(ship)?s?\b|\bco-?op\b|\bstudent\b|\bplacement\b", re.I)
# Simplify's own sponsorship tags, plus phrases in free-text descriptions (LinkedIn/Indeed).
BAD_SPONSORSHIP = {"Does Not Offer Sponsorship", "U.S. Citizenship is Required"}
NO_SPONSOR = re.compile(
    r"no (visa )?sponsorship"
    r"|(not|unable to|cannot|won't|will not) (be able to )?(provide|offer|support) (visa |immigration )?sponsorship"
    r"|without (the need for )?(current or future )?(visa )?sponsorship"
    r"|u\.?s\.? citizenship (is )?required|must be (a )?u\.?s\.? citizens?|security clearance",
    re.I,
)


DEGREES = [("phd", r"ph\.?d|doctor"), ("mba", r"mba"), ("master", r"master|m\.?sc|m\.?eng|m\.?a\b|m\.?s\b"),
           ("bachelor", r"bachelor|undergrad|b\.?sc|b\.?eng|b\.?a\b|b\.?s\b|bcomm?|bmath"),
           ("associate", r"associate")]


def degree_kind(text):
    """'Bachelor's', 'BSc', 'undergrad' -> 'bachelor'; 'Ph.D' -> 'phd'. Unknown wording stays as typed."""
    low = text.lower()
    return next((kind for kind, pattern in DEGREES if re.search(rf"\b({pattern})", low)), low.strip())


def keep(job, countries, needs_us_sponsorship=True, degree=None, terms=()):
    """Internship-ish title, in an enabled country, and (for the US) not ruling out sponsorship. With `degree`
    ("Bachelor's") or `terms` (["Summer 2027"]) from the profile, listings that say they're for other degrees
    (PhD-only) or other terms are dropped; ones that don't say are kept."""
    if not INTERN.search(job["title"]):
        return False
    if degree and job.get("degrees") and degree_kind(degree) not in {degree_kind(d) for d in job["degrees"]}:
        return False
    listed = [part.strip() for t in job.get("terms", []) for part in re.split(r"[/,]", t.lower())]  # "Spring/Summer"
    # "Summer" (vanshb03's season) and "Summer 2027" (Simplify's term) match either way round.
    if terms and listed and not any(a in b or b in a for a in (t.lower() for t in terms) for b in listed):
        return False
    ca_ok = "canada" in countries
    us_ok = "usa" in countries and not (needs_us_sponsorship and (
        job["sponsorship"] in BAD_SPONSORSHIP or NO_SPONSOR.search(job["description"])))
    places = set(job["countries"])
    # ["Remote", "United States"] is remote in the US: a place we can't tell only counts when no country is named.
    unknown = None in places and not places & {"canada", "usa"}
    return ("canada" in places and ca_ok) or ("usa" in places and us_ok) or (unknown and (ca_ok or us_ok))

def blocked(job, terms):
    """The /block term that rules this job out: whole words of the company name ("amazon" covers Amazon Web
    Services) or of the title ("phd"). Else None."""
    company, title = (f" {block_term(job[k])} " for k in ("company", "title"))
    return next((t for t in terms if f" {t} " in company or f" {t} " in title), None)


# Applicant systems: an employer's own job numbers are in the address.
SYSTEMS = re.compile(r"(^|\.)(greenhouse\.io|lever\.co|ashbyhq\.com|workable\.com|smartrecruiters\.com|myworkday(jobs|site)\.com|icims\.com"
                      r"|jobvite\.com|recruitee\.com|teamtailor\.com|rippling\.com|dayforcehcm\.com|successfactors\.(com|eu)|sapsf\.\w+"
                      r"|ns2cloud\.com|oraclecloud\.com|taleo\.net|ultipro\.(com|ca)|adp\.com|paylocity\.com|paycomonline\.net"
                      r"|bamboohr\.com|breezy\.hr|applytojob\.com|pinpointhq\.com|personio\.(de|com)|eightfold\.ai|avature\.net"
                      r"|phenompeople\.com|hirebridge\.com|njoyn\.com|gem\.com)$", re.I)
# Those, form services and job boards. A page there belongs to the company that uses it: the service's own name,
# in the address or on the page, says nothing about whose job it is. (Google's own jobs are on google.com and careers.google.com.)
SERVICES = re.compile(r"(^|\.)((docs|forms|sites|drive)\.google\.com|forms\.gle|forms\.(office|microsoft)\.com|forms\.cloud\.microsoft"
                      r"|(typeform|jotform|airtable|surveymonkey|formstack|cognitoforms|wufoo|zohopublic|zohorecruit|tally)\.(com|so)"
                      r"|(linkedin|indeed|glassdoor|ziprecruiter|monster|joinhandshake|wellfound|builtin|otta|dice|talent|jobright"
                      r"|welcometothejungle|eluta|jobbank)\.(com|ca|gc\.ca|ai)|simplify\.jobs|lnkd\.in)$|" + SYSTEMS.pattern, re.I)
# ... and of those, the ones with the company in the path (jobs.lever.co/acme/...).
IN_PATH = re.compile(r"(greenhouse\.io|lever\.co|ashbyhq\.com|workable\.com|smartrecruiters\.com|myworkdaysite\.com|jobvite\.com"
                     r"|recruitee\.com|rippling\.com|dayforcehcm\.com|eightfold\.ai|gem\.com)$", re.I)
# What companies put around their name in an address: acmecareers.com, join-acme.com, company=acmeP (SuccessFactors).
AROUND = (r"(?:join|workat|workfor|careers?(?:at)?|jobs?(?:at)?|lifeat|my|the)?",
          r"(?:careers?|jobs?|hiring|recruit(?:ing|ment)?|talent|community|students?|campus|internships?|group|inc|corp|ltd|canada|usa?|global)*")


def company_in(job, names):
    """The name in `names` this job belongs to, else None: whole words of its company ("acme" covers Acme Robotics), of
    the names its page gave itself (job["seen_as"]), or of its link's address, since a company read from a link can be
    wrong."""
    url = urlparse(job.get("url") or "")
    host, query = (url.hostname or "").lower(), {k.lower(): v for k, v in parse_qs(url.query).items()}
    service = SERVICES.search(host)
    address = (host[:service.start()] if service else host).split(".")
    if IN_PATH.search(host):
        # /acme/..., or /en-US/recruiting/acme/...: the first part that's a name
        address += [p for p in unquote(url.path).split("/")
                    if p and not re.fullmatch(r"[a-z]{2}(-[a-z]{2})?|recruiting|embed|api", p, re.I)][:1]
    if service:  # Greenhouse embeds: ?for=acme. SuccessFactors: ?company=acmeP
        address += query.get("for", []) + [re.sub(r"(?<=\w\w)(prod|[PT]\d?)$", "", c) for c in query.get("company", [])]
        address += query.get("company", [])
    words = [f" {block_term(t)} " for t in (job["company"], *(job.get("seen_as") or ()), *address)]
    joined = [block_term(part).replace(" ", "") for part in address]
    for n in names or ():
        if (name := block_term(n)) and (any(f" {name} " in text for text in words) or any(
                re.fullmatch(AROUND[0] + re.escape(name.replace(" ", "")) + AROUND[1], part) for part in joined)):
            return n
    return None


def block_term(text):
    """How /block stores what you typed: lowercase words, punctuation as spaces ("Ph.D" -> "ph d")."""
    return re.sub(r"[^a-z0-9]+", " ", text.lower()).strip()


# Words every internship title shares; they say nothing about fit.
GENERIC = {"intern", "interns", "internship", "co", "op", "coop", "student", "summer", "fall", "winter", "spring",
           "and", "the", "of", "for", "to", "in", "with", "a", "an", "at", "on", "engineer", "engineering", "program",
           "team", "new", "grad", "i", "ii", "iii", "us", "usa", "canada", "remote", "month", "months", "term"}


def words(text):
    return set(re.findall(r"[a-z][a-z0-9+#]*", text.lower())) - GENERIC


def relevance(job, resume_words):
    """Free pre-rank before Claude: how many title words appear in the resume."""
    # ponytail: title-only keyword overlap; descriptions are missing for most listings and full of filler.
    # Swap for embeddings if good jobs keep getting cut before ranking.
    return len(words(job["title"]) & resume_words)

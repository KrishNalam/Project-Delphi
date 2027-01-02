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


# Sites that host many companies' forms: the company is in the path there (jobs.lever.co/acme/...).
SHARED_HOSTS = re.compile(r"(greenhouse\.io|lever\.co|ashbyhq\.com|workable\.com|smartrecruiters\.com|myworkdaysite\.com"
                          r"|jobvite\.com|recruitee\.com|teamtailor\.com|rippling\.com|dayforcehcm\.com)$")
FORM_HOSTS = re.compile(r"^(docs|forms|sites)\.google\.com$")  # anyone's form, not Google's


def company_in(job, names):
    """The name in `names` this job belongs to, else None: whole words of its company ("acme" covers Acme Robotics), of
    the names its page gave itself (job["seen_as"]), or of its link's address (jobs.acme.com, jobs.lever.co/acme), since
    a company read from a link can be wrong."""
    url = urlparse(job.get("url") or "")
    host = (url.hostname or "").lower()
    address = [] if FORM_HOSTS.search(host) else host.split(".")
    if SHARED_HOSTS.search(host):
        # /acme/..., or /en-US/recruiting/acme/...: the first part that's a name. Greenhouse embeds: ?for=acme
        parts = [p for p in unquote(url.path).split("/") if p and not re.fullmatch(r"[a-z]{2}(-[a-z]{2})?|recruiting", p, re.I)]
        address += parts[:1] + parse_qs(url.query).get("for", [])
    texts = [f" {block_term(t)} " for t in (job["company"], *(job.get("seen_as") or ()), *address)]
    return next((n for n in names or () if (name := block_term(n)) and any(
        f" {name} " in text or text.replace(" ", "") == name.replace(" ", "") for text in texts)), None)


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

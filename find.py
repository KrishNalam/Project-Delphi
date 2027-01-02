"""Part 1, finding: search the sources, filter, rank and add the picks to jobs/opportunities.md.

Run it with `jobs.py find`. It never imports the applying code (autoapply.py, apply.py, workday.py).
"""
import joblist
import llm
import sources
from config import PROFILE
from filters import blocked, company_in, keep, relevance, words
from store import _key, already_applied, get_setting, link_key, save_job, saved_ids, set_setting, update_job
from web import direct_url, final_url

source_warnings = []  # set by find_jobs, shown with its result


def check_sources(found):
    """Jobs per source this run; a source that had jobs last time and none now gets a warning (a list moved, a site
    started blocking us), since nothing else would show it."""
    counts = {}
    for job in found:
        counts[job["source"]] = counts.get(job["source"], 0) + 1
    before = get_setting("source_counts")
    set_setting("source_counts", counts)
    return [f"⚠️ {source} returned no jobs this time (it had {n} last time)."
            for source, n in before.items() if n and not counts.get(source)]


def find_jobs():
    countries = get_setting("countries")
    found = sources.github_repos() + sources.jobspy_jobs(countries)
    source_warnings[:] = check_sources(found)
    fresh, blocks, saved = {}, get_setting("blocked"), saved_ids()
    for job in found:
        # Only jobs already shown are skipped, so unpicked or filtered-out ones get another look later.
        job["id"], shown = saved.get(link_key(job["url"]), (job["id"], False))
        if shown:
            continue
        save_job(job)
        if (keep(job, countries, PROFILE.get("needs_us_sponsorship", True), PROFILE.get("degree_level"),
                 PROFILE.get("terms") or ()) and not blocked(job, blocks) and not company_in(job, PROFILE.get("never_apply"))
                and not already_applied(job, sure=True)):  # unsure ones get listed; applying asks you about them
            fresh[job["id"]] = job
    # Only 60 keyword matches (newest first on ties) go to the model, to keep ranking cheap. Same role posted
    # twice counts once, keeping the company's own link over LinkedIn's (which the bot can't apply through).
    # Half the spots go to Canadian postings, since US ones need sponsorship.
    resume_words = words(PROFILE.get("resume_text", ""))
    ranked, roles = [], set()
    for job in sorted(fresh.values(), reverse=True,
                      key=lambda j: (relevance(j, resume_words), "linkedin.com/" not in j["url"], j["posted"])):
        role = _key(job["company"], job["title"])  # "Intern, Android" and "Intern - Android" are one role
        if role not in roles:
            roles.add(role)
            ranked.append(job)
    canadian = [j for j in ranked if "canada" in j["countries"]][:30]
    shortlist = canadian + [j for j in ranked if j not in canadian][:60 - len(canadian)]
    picks, urls = [], set()
    for job in llm.rank(shortlist, get_setting("count")):
        # Follow short links now, so the digest can say whether the bot can fill the form and dedupe by real URL.
        job["url"] = direct_url(final_url(job["url"]))
        update_job({k: v for k, v in job.items() if k not in ("score", "why")})
        # The real link can also show a company the listing named otherwise.
        if (link_key(job["url"]) not in urls and not saved.get(link_key(job["url"]), (0, False))[1]
                and not already_applied(job, sure=True)
                and not company_in(job, PROFILE.get("never_apply"))):
            urls.add(link_key(job["url"]))
            picks.append(job)
    return picks


def run():
    """Search and add the picks to the lists in jobs/."""
    n, m = joblist.add(find_jobs())
    print(f"added {n} to {joblist.OUT}, {m} to {joblist.YOURSELF_OUT}", *source_warnings, sep="\n")

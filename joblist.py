"""The lists in jobs/, which is how a job passes from finding (adds rows) to applying (works through them).

opportunities.md holds the jobs to apply to. Companies under `apply_yourself` in profile.yaml go to
bigtech-opportunities.md instead: you apply to those. A link that's in any list, or in dismissed.txt (jobs that turned
out closed, ineligible or off your path), is never added again.
"""
import re
from datetime import date

from config import PROFILE, ROOT
from filters import company_in
from store import canonical, job_id

DIR = ROOT / "jobs"
OUT = DIR / "opportunities.md"
YOURSELF_OUT = DIR / "bigtech-opportunities.md"
LISTS = [OUT, YOURSELF_OUT, DIR / "us-opportunities.md"]
DISMISSED = DIR / "dismissed.txt"  # one link per line; '#' starts a comment
TABLE = "| Opportunity | Source | Deadline | Link | Status |\n|---|---|---|---|---|\n"
HEADER = "# Opportunities, not yet applied\n\nApplied ones leave this list and are in applied.csv.\n\n" + TABLE
YOURSELF_HEADER = "# Opportunities you apply to yourself\n\nNever submitted automatically.\n\n" + TABLE
LINK = re.compile(r"https?://[^\s|)>]+")
NEW = "Not applied"


def known_links():
    """Text of every list plus the dismissed links: a job whose link appears here is skipped."""
    texts = [p.read_text() for p in LISTS if p.exists()]
    if DISMISSED.exists():
        texts.append("\n".join(line.split("#")[0].strip() for line in DISMISSED.read_text().splitlines()))
    return "\n".join(texts)


def add_rows(text, jobs, known=""):
    """Insert rows at the end of the first table, skipping links already in this file or in `known`."""
    def clean(text):
        return " ".join(text.replace("|", "/").split())
    rows = [f"| {clean(j['company'])} — {clean(j['title'])} ({clean('; '.join(j['locations']))}) | Delphi "
            f"({j['source']}, {j['score']}/10: {clean(j['why'])}), {date.today()} | — | {j['url']} | {NEW} |"
            for j in jobs if j["url"] not in text and j["url"] not in known]
    lines = text.splitlines()
    first = next(i for i, line in enumerate(lines) if line.startswith("|"))
    end = next((i for i in range(first, len(lines)) if not lines[i].startswith("|")), len(lines))
    return "\n".join(lines[:end] + rows + lines[end:]) + "\n", len(rows)


def add(jobs):
    """Put find's picks in the lists. Returns how many went in each: (to apply to, for you)."""
    DIR.mkdir(exist_ok=True)
    known, counts = known_links(), []
    yours = [j for j in jobs if company_in(j, PROFILE.get("apply_yourself"))]
    for path, header, picks in ((OUT, HEADER, [j for j in jobs if j not in yours]),
                                (YOURSELF_OUT, YOURSELF_HEADER, yours)):
        text, n = add_rows(path.read_text() if path.exists() else header, picks, known)
        path.write_text(text)
        counts.append(n)
    return tuple(counts)


def _cells(line):
    return [c.strip() for c in line.strip().strip("|").split(" | ")] if line.startswith("|") else []


def rows():
    """(job, status) for every row of opportunities.md that has a link."""
    for line in OUT.read_text().splitlines() if OUT.exists() else []:
        cells = _cells(line)
        if len(cells) >= 5 and (link := LINK.search(cells[-2])):
            company, _, rest = cells[0].partition(" — ")
            title, _, loc = rest.rpartition(" (")
            yield {"id": job_id(link[0]), "url": link[0], "company": company, "title": title or rest or company,
                   "locations": [loc.rstrip(")")] if title and loc else [], "source": "delphi-md"}, cells[-1]


def set_status(url, status):
    """Write a row's Status, or take the row out (None). Returns whether the link was in the list."""
    if not OUT.exists():
        return False
    lines, found = OUT.read_text().splitlines(), False
    for i, line in enumerate(lines):
        cells = _cells(line)
        link = LINK.search(cells[-2]) if len(cells) >= 5 else None
        if link and canonical(link[0]) == canonical(url):
            found = True
            clean = " ".join((status or "").replace("|", "/").split())
            lines[i] = line[:line.rstrip().rstrip("|").rstrip().rfind(" | ")] + f" | {clean} |" if status else None
    if found:
        OUT.write_text("\n".join(line for line in lines if line is not None) + "\n")
    return found

"""Every Claude call lives here, and each call's tokens and cost are logged to usage.csv.

DELPHI_MODEL writes what employers see (form answers). DELPHI_FAST_MODEL does the cheap bulk
work: ranking the daily list.
"""
import csv
import json
import os
import subprocess
from datetime import datetime, timedelta
from functools import cache

import anthropic
from pydantic import BaseModel

from config import PROFILE, ROOT, env

MODEL = env("DELPHI_MODEL", "claude-opus-5-6")
FAST_MODEL = env("DELPHI_FAST_MODEL", "claude-haiku-5-5")
# $ per million tokens: (input, output, cache read). Cache writes cost 1.25x input.
# From https://platform.claude.com/docs/en/about-claude/pricing on 2027-01-02.
PRICES = {
    "claude-opus-5-6": (4.00, 20.00, 0.20),
    "claude-opus-5-5": (4.00, 20.00, 0.20),
    "claude-sonnet-5-6": (2.00, 10.00, 0.10),
    "claude-sonnet-5-5": (2.00, 10.00, 0.10),
    "claude-haiku-5-5": (0.10, 0.50, 0.01),
}
# "cli" runs the signed-in `claude` command (Claude subscription, no API key); "api" uses ANTHROPIC_API_KEY.
BACKEND = env("DELPHI_BACKEND", "api")
USAGE_CSV = ROOT / "usage.csv"
USAGE_FIELDS = ["time", "kind", "model", "input", "cache_write", "cache_read", "output", "cost"]


@cache
def _client():
    return anthropic.Anthropic()


def cost_of(model, input, cache_write, cache_read, output):
    price_in, price_out, price_read = PRICES[model]
    return (input * price_in + cache_write * price_in * 1.25 + cache_read * price_read + output * price_out) / 1e6


def _log(kind, model, usage, path=USAGE_CSV):
    tokens = {"input": usage.input_tokens, "cache_write": usage.cache_creation_input_tokens or 0,
              "cache_read": usage.cache_read_input_tokens or 0, "output": usage.output_tokens}
    new = not path.exists()
    with open(path, "a", newline="") as f:
        writer = csv.DictWriter(f, USAGE_FIELDS)
        if new:
            writer.writeheader()
        writer.writerow({"time": datetime.now().isoformat(timespec="seconds"), "kind": kind, "model": model,
                         **tokens, "cost": round(cost_of(model, **tokens), 6)})


def _ask(kind, prompt, schema, model=MODEL, effort=None, cached=""):
    """`cached` is a stable prompt prefix (profile, resume, rules) that later calls read from cache at ~5-10%."""
    content = [{"type": "text", "text": prompt}]
    if cached:
        content.insert(0, {"type": "text", "text": cached, "cache_control": {"type": "ephemeral"}})
    if BACKEND == "cli":
        return _ask_cli(kind, (cached + "\n\n" if cached else "") + prompt, schema, model)
    kwargs = {"output_config": {"effort": effort}} if effort else {}
    if not model.startswith("claude-haiku"):  # Haiku has no server-side fallback
        # If a safety classifier declines, the API retries on Anthropic's recommended fallback model.
        kwargs |= {"extra_headers": {"anthropic-beta": "server-side-fallback-2026-07-01"},
                   "extra_body": {"fallbacks": "default"}}
    r = _client().messages.parse(model=model, max_tokens=16000, output_format=schema,
                                 messages=[{"role": "user", "content": content}], **kwargs)
    _log(kind, model, r.usage)  # priced at the requested model even if a fallback served it
    if r.stop_reason == "refusal" or r.parsed_output is None:
        raise RuntimeError(f"Claude returned no usable output (stop_reason={r.stop_reason})")
    return r.parsed_output


def _ask_cli(kind, prompt, schema, model):
    """Same as _ask, through the Claude Code CLI on the user's subscription. Logged at $0 (covered by the plan)."""
    cmd = ["claude", "-p", "--model", model, "--output-format", "json", "--tools", "",
           "--json-schema", json.dumps(schema.model_json_schema())]
    out = subprocess.run(cmd, input=prompt, capture_output=True, text=True, timeout=900, cwd="/tmp",
                         env={k: v for k, v in os.environ.items() if k != "ANTHROPIC_API_KEY"})
    try:
        r = json.loads(out.stdout)
    except json.JSONDecodeError:
        raise RuntimeError(f"claude CLI failed: {out.stderr.strip()[-500:] or out.stdout[-500:]}")
    if r.get("is_error") or r.get("structured_output") is None:
        raise RuntimeError(f"Claude returned no usable output: {str(r.get('result'))[:300]}")
    u = r.get("usage", {})
    tokens = {"input": u.get("input_tokens", 0), "cache_write": u.get("cache_creation_input_tokens", 0),
              "cache_read": u.get("cache_read_input_tokens", 0), "output": u.get("output_tokens", 0)}
    new = not USAGE_CSV.exists()
    with open(USAGE_CSV, "a", newline="") as f:
        w = csv.DictWriter(f, USAGE_FIELDS)
        if new:
            w.writeheader()
        w.writerow({"time": datetime.now().isoformat(timespec="seconds"), "kind": kind, "model": model + " (cli)",
                    **tokens, "cost": 0})
    return schema.model_validate(r["structured_output"])


def spend_since(days, path=None):
    """Dollars spent on Claude in the last `days` days."""
    path = path or USAGE_CSV
    since = (datetime.now() - timedelta(days=days)).isoformat()
    rows = list(csv.DictReader(open(path, newline=""))) if path.exists() else []
    return sum(float(r["cost"]) for r in rows if r["time"] >= since)


def usage_summary(path=USAGE_CSV):
    """Average and total spend per kind of call, for /cost."""
    rows = list(csv.DictReader(open(path, newline=""))) if path.exists() else []
    if not rows:
        return "No Claude calls logged yet."
    month_ago = (datetime.now() - timedelta(days=30)).isoformat()
    lines = [f"Last 30 days: ${sum(float(r['cost']) for r in rows if r['time'] >= month_ago):.2f}  "
             f"(all time ${sum(float(r['cost']) for r in rows):.2f}, {len(rows)} calls)"]
    for kind, name in [("rank", "Daily digest"), ("map_fields", "Per form page"), ("cover_letter", "Cover letter")]:
        costs = [float(r["cost"]) for r in rows if r["kind"] == kind]
        if costs:
            lines.append(f"{name}: avg ${sum(costs) / len(costs):.4f} over {len(costs)}")
    return "\n".join(lines)


class Pick(BaseModel):
    index: int
    score: int
    why: str


class Ranking(BaseModel):
    picks: list[Pick]


def rank(jobs, n):
    """The n jobs this candidate is best qualified for, best first, each with a score and a one-line reason."""
    if not jobs:
        return []
    listing = "\n".join(f"[{i}] {j['title']} @ {j['company']} ({'; '.join(j['locations'])}) {j['description'][:200]}"
                        for i, j in enumerate(jobs))
    picks = _ask(
        "rank",
        f"Candidate resume:\n{PROFILE.get('resume_text', '')}\n\n"
        f"Work authorization: {PROFILE.get('work_auth', 'unknown')}. Rank down roles the candidate "
        "likely can't take because of it.\n\n"
        f"Below are internship postings. Pick the {n} this candidate is most qualified for and most likely to get "
        f"an interview at. Score each 0-10 and give a one-line reason (max 15 words). Best first.\n\n{listing}",
        Ranking, model=FAST_MODEL, effort="low").picks
    seen = set()  # Claude sometimes lists a job twice
    picks = [p for p in picks if 0 <= p.index < len(jobs) and not (p.index in seen or seen.add(p.index))]
    return [dict(jobs[p.index], score=p.score, why=p.why) for p in picks][:n]


class Fill(BaseModel):
    index: int
    value: str


class FormPlan(BaseModel):
    fills: list[Fill]
    unknown: list[int]


def _applicant(answers):
    """The prompt prefix every form-filling call shares (so it's cached once for all of them): profile, resume, rules
    and saved answers. Job, posting and fields change and go after it."""
    profile = {k: v for k, v in PROFILE.items() if k not in (
        "resume_text", "resume_text_file", "search_terms", "experience", "skills", "apply_notes", "never_apply",
        "apply_yourself")}
    return (
        "You are filling out internship applications for this applicant.\n\n"
        f"Applicant profile: {json.dumps(profile, default=str)}\n\n"
        f"Resume:\n{PROFILE.get('resume_text', '')}\n\n"
        "Rules:\n"
        "- Only use facts from the profile, resume or earlier answers. Never invent facts.\n"
        "- Questions that restate a profile fact (graduation date, school, degree, work authorization) are "
        "answerable: reformat the fact to fit the field (e.g. April 2028 -> 04/2028 or 2028-04-30).\n"
        "- Dates in text boxes: follow the field's placeholder format; with none, use MM/DD/YYYY.\n"
        "- For fields with options, value must be exactly one of the options "
        "(checkbox groups: comma-separate several).\n"
        "- Self-identification questions with no profile answer: pick the decline/prefer-not-to-say option.\n"
        "- Short free-text questions like 'why this company': 2-3 honest sentences grounded in the resume, and in "
        "the job posting when one is given (name what the team actually does; no generic praise).\n"
        "- GPA: fill it only when the field is required; leave optional GPA fields out.\n"
        "- Skip file fields. Skip optional fields you can't answer.\n"
        "- Put the index of every required field you can't answer from these facts in `unknown`.\n\n"
        # Saved answers change only when you answer something new, so they're cached too (they're most of the input).
        f"Answers the applicant gave to earlier application questions: {json.dumps(answers)}"
    )


def map_fields(job, fields, answers, posting=""):
    """What to put in each form field. Required fields we can't answer truthfully come back in `unknown`.
    `posting` is the job ad's text, passed when there are free-text questions to ground the answers in."""
    keep = ("index", "type", "label", "options", "required", "placeholder")
    return _ask(
        "map_fields",
        f"Job: {job['title']} at {job['company']}"
        + (f", located in {'; '.join(job['locations'])}" if job.get("locations") else "") + ".\n\n"
        + (f"Job posting:\n{posting[:6000]}\n\n" if posting else "")
        + f"Form fields: {json.dumps([{k: f[k] for k in keep if k == 'index' or f.get(k)} for f in fields])}",
        FormPlan, cached=_applicant(answers))


class CoverLetter(BaseModel):
    paragraphs: list[str]


def cover_letter(job, posting, answers):
    """A short cover letter for this job, as paragraphs (no greeting or sign-off: the PDF adds those)."""
    return _ask(
        "cover_letter",
        f"Write a cover letter for {job['title']} at {job['company']}.\n\n"
        + (f"Job posting:\n{posting[:6000]}\n\n" if posting else "")
        + "3 short paragraphs, 200-300 words in all, plain and specific: why this role and team (from the posting), "
          "the 2-3 most relevant things the applicant has done (from the resume, with real numbers where the resume "
          "has them), and availability (term, start date) from the profile. Only facts from the profile, resume and "
          "answers; no invented skills, no flattery, no clichés like 'I am writing to express my interest'. "
          "No greeting, no sign-off, no placeholders.",
        CoverLetter, cached=_applicant(answers)).paragraphs

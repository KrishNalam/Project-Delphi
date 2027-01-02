"""Fill out (and submit) an application in a real browser with Playwright. Started through autoapply.py.

Greenhouse, Lever, Ashby and Workable forms are handled here; Workday in workday.py, which reuses
fill_form(). Anything else (iCIMS, Oracle, ...) is handed back to you as a link.
Debug: python apply.py <job url>  prints the form fields the bot sees.
"""
import asyncio
import contextlib
import json
import logging
import os
import re
import sys
from datetime import date
from html import escape
from pathlib import Path

from playwright.async_api import async_playwright

import llm
from config import PROFILE, ROOT, env
from store import canonical, not_sent, submitting, unconfirmed
from web import company_names, direct_url

log = logging.getLogger(__name__)
ANSWERS = ROOT / "answers.json"  # label -> your answer, reused on every later form
DISPLAY = ":99"  # virtual screen for the phone view (see bot.start_phone_view)
# Job postings are untrusted pages. Playwright's own Chromium lags Chrome's security fixes (1.64.1 ships
# 156.0.8078.4, before Chrome's late-October 2026 critical fixes) and Playwright starts it with the sandbox off.
# So every browser is Google Chrome (apt keeps it patched) with the sandbox on. BROWSER_CHANNEL=chromium plus
# ALLOW_UNSANDBOXED_BROWSER=1 brings back the old setup, if you accept the risk.
BROWSER_CHANNEL = env("BROWSER_CHANNEL", "chrome")
UNSANDBOXED = env("ALLOW_UNSANDBOXED_BROWSER") == "1"


def browser_options(**options):
    """Keyword arguments for every chromium.launch(): the patched browser, sandboxed."""
    return {"channel": None if BROWSER_CHANNEL == "chromium" else BROWSER_CHANNEL,
            "chromium_sandbox": not UNSANDBOXED, **options}


SUPPORTED = re.compile(r"greenhouse\.io|lever\.co|ashbyhq\.com|apply\.workable\.com")
# Single tick boxes: agreements get ticked, promotions stay off, the site's own on/off settings are left alone.
CONSENT = re.compile(r"understand|agree|acknowledge|consent|accept|certify|confirm|attest|terms|privacy|allow|"
                     r"permission|authori[sz]", re.I)
PROMOTIONAL = re.compile(r"promot|marketing|newsletter|subscribe|sign (me )?up|mailing list|job (alerts?|postings?)|"
                         r"talent (community|network)", re.I)
SETTING = re.compile(r"currently work here|preferred name", re.I)
COOKIES_DECLINE = re.compile(r"^(decline|reject|refuse)( all)?( (optional|non-essential))?( cookies)?$", re.I)
COOKIES_ACCEPT = re.compile(r"^(accept|allow)( all)?( cookies)?$", re.I)
SUCCESS = re.compile(r"thank(s| you) for (applying|your application|your interest)|application (has been )?"
                     r"(received|submitted)|successfully submitted", re.I)

# Tags every visible form control with data-delphi=<index> and describes it for the LLM.
EXTRACT_JS = r"""
() => {
  // Long questions keep their start and end: the end holds the actual ask and the required '*'.
  const clean = s => {
    s = (s || '').replace(/\s+/g, ' ').trim();
    return s.length > 400 ? s.slice(0, 300) + ' … ' + s.slice(-90) : s;
  };
  const byId = id => id && document.getElementById(id)?.innerText;
  // Question text: the closest wrapper with text besides the field's own options.
  const near = (el, count, skip) => {
    for (let node = el.parentElement; node && node !== document.body; node = node.parentElement) {
      if (node.querySelectorAll('input, select, textarea').length > count + 3) break;  // climbed past the question
      let text = node.innerText || '';
      for (const s of [...skip, ...[...node.querySelectorAll('option')].map(o => o.text)]) {
        const at = s ? text.lastIndexOf(s) : -1;  // options follow the question, which can start with the same words
        if (at >= 0) text = text.slice(0, at) + text.slice(at + s.length);
      }
      if (clean(text)) return clean(text);
    }
    return '';
  };
  // Ashby marks a required question only with a CSS '*' on its title, so look for one in the question's own wrapper.
  const starred = n => /required/i.test(n.getAttribute('class') || '')
    || getComputedStyle(n, '::after').content.includes('*') || getComputedStyle(n, '::before').content.includes('*');
  const marked = (el, count) => {
    for (let node = el.parentElement, i = 0; node && node !== document.body && i < 6; node = node.parentElement, i++) {
      if (node.querySelectorAll('input, select, textarea').length > count + 1) return false;  // into the next question
      if ([...node.querySelectorAll('label, legend')].some(starred)) return true;
    }
    return false;
  };
  const out = [], groups = new Set();
  for (const el of document.querySelectorAll('input, select, textarea, button[aria-haspopup="listbox"]')) {
    const auto = el.getAttribute('data-automation-id') || '';  // Workday's stable field ids
    if (auto === 'beecatcher') continue;  // Workday's honeypot: filling it flags you as a bot
    if (auto === 'utilityMenuButton') continue;  // Workday's header Settings/account menus
    const type = el.tagName === 'BUTTON' ? 'listbox'  // Workday-style dropdown button
      : el.getAttribute('role') === 'combobox' || auto === 'searchBox' || el.dataset.uxiWidgetType === 'selectinput'
        ? 'combobox'
      : auto.startsWith('dateSection') ? 'datepart'
      : (el.type || el.tagName).toLowerCase();
    if (['hidden', 'submit', 'button', 'search', 'image', 'reset'].includes(type)) continue;
    if (type !== 'file' && !el.offsetParent) continue;  // invisible (file inputs are usually styled away)
    if (el.closest('[role=listbox]')) continue;  // a choice in an open dropdown or search popup, not a question
    const shim = el.getAttribute('aria-hidden') === 'true' || el.tabIndex < 0;  // e.g. react-select's required-input
    // Workday's Day and Year boxes are tabindex -1 too, but real.
    if (shim && !['file', 'radio', 'checkbox', 'datepart'].includes(type)) continue;
    let members = [el], options = [], boxed = false;
    if (type === 'radio' || type === 'checkbox') {
      // One question = a shared name, or a <fieldset> holding only these boxes (Ashby names each box after itself).
      const set = el.closest('fieldset');
      boxed = !!set && [...set.querySelectorAll('input, select, textarea')].every(m => m.type === type);
      if (groups.has(el)) continue;
      if (boxed) members = [...set.querySelectorAll(`input[type=${type}]`)];
      else if (el.name) members = [...document.querySelectorAll(`input[type=${type}][name="${CSS.escape(el.name)}"]`)];
      members.forEach(m => groups.add(m));
      options = members.map(m => clean(m.labels?.[0]?.innerText || m.value));
    }
    if (el.tagName === 'SELECT') options = [...el.options].map(o => clean(o.text)).filter(Boolean);
    const own = el.labels?.[0]?.innerText || el.getAttribute('aria-label') || byId(el.getAttribute('aria-labelledby'));
    // Workday dropdown buttons name themselves "Select One Required": the question is in the wrapper instead.
    const grouped = members.length > 1 || boxed || el.tagName === 'SELECT' || type === 'file' || type === 'listbox';
    // react-select (Greenhouse, Ashby) empties its <input> after a pick and shows the choice beside it, where it
    // mustn't be mistaken for the question.
    const picked = type === 'combobox' &&
      el.closest('[class*=control]')?.querySelector('[class*=single-value], [class*=singleValue], [class*=multi-value]');
    const skip = type === 'listbox' ? [el.innerText] : picked ? [picked.innerText] : options;
    // name falls back to the id: Greenhouse's two uploads are both labelled "Attach" but have ids resume / cover_letter.
    const f = {index: out.length, type, name: el.name || el.id || '', options, workday: !!auto,
               label: clean((grouped ? '' : own) || near(el, members.length, skip) || own || el.placeholder),
               placeholder: el.placeholder || '',  // the format a date box wants, e.g. "MM/DD/YYYY"
               required: el.required || el.getAttribute('aria-required') === 'true' || marked(el, members.length)};
    // Already has a value (Workday prefills from the resume and from saved drafts): leave it alone.
    const chips = el.parentElement.querySelector('[data-automation-id=promptAriaInstruction]');
    f.filled = type === 'listbox' ? !/^select one/i.test(clean(el.innerText))
      : chips ? !/^0 /.test(chips.innerText)
      : picked ? true
      : type === 'radio' || type === 'checkbox' ? members.some(m => m.checked)
      : type !== 'file' && !!el.value?.trim();
    if (type === 'datepart') {  // each box is labelled just "Month": take the question from the date's form field
      const field = el.closest('[data-automation-id^=formField]')?.querySelector('legend, label');
      f.label = clean(field?.innerText || f.label) + ` (${auto.replace('dateSection', '').replace('-input', '')})`;
    }
    if (f.label.endsWith('*')) f.required = true;
    el.setAttribute('data-delphi', f.index);
    members.forEach(m => m.setAttribute('data-delphi-option', f.index));
    out.push(f);
  }
  // Ashby-style Yes/No toggles: plain <button>s with no input behind them.
  for (const yes of document.querySelectorAll('button')) {
    const box = yes.parentElement, buttons = [...box.querySelectorAll(':scope > button')];
    if (yes !== buttons[0] || buttons.map(b => clean(b.innerText)).join('/') !== 'Yes/No') continue;
    const label = near(box, 0, ['Yes', 'No']);
    box.setAttribute('data-delphi', out.length);
    // required: Ashby only marks it in CSS, so assume it
    out.push({index: out.length, type: 'yesno', name: '', options: ['Yes', 'No'], label, required: true,
              filled: false, workday: false, placeholder: ''});
  }
  return out;
}
"""


def apply_url(url):
    """The page that actually has the form."""
    base = url.split("?")[0].rstrip("/")
    if "lever.co" in base and not base.endswith("/apply"):
        return base + "/apply"
    if "ashbyhq.com" in base and not base.endswith("/application"):
        return base + "/application"
    if "apply.workable.com" in base and not base.endswith("/apply"):
        return base + "/apply"
    return url


# A link to one posting's form (not a whole job board) on a site we can fill, Workday included.
FORM_LINK = re.compile(r"greenhouse\.io/(\S*/jobs/\d+|embed/job_app\?\S*token=\d+)|jobs\.lever\.co/[^/]+/[0-9a-f-]{36}"
                       r"|jobs\.ashbyhq\.com/[^/]+/[0-9a-f-]{36}|apply\.workable\.com/[^/]+/j/\w+"
                       r"|\.myworkday(jobs|site)\.com/\S+/job/")


async def embedded_form(url):
    """For a company page we can't fill: the one supported form it embeds or links to, else None."""
    async with async_playwright() as p:
        browser = await p.chromium.launch(**browser_options())
        page = await browser.new_page()
        try:
            await settle(page, url)
            # The form itself (an iframe), or a link that says Apply. Not any job link: a "featured jobs" list
            # with one entry would send the application to the wrong posting.
            links = await page.evaluate("""() => [...document.querySelectorAll('iframe[src]')].map(e => e.src)
              .concat([...document.querySelectorAll('a[href]')].filter(a => /apply/i.test(a.innerText))
                .map(a => a.href))""")
        except Exception as e:
            log.warning("looking for a form on %s: %s", url, e)
            return None
    forms = {direct_url(link).split("#")[0] for link in links if FORM_LINK.search(direct_url(link))}
    return forms.pop() if len(forms) == 1 else None  # several = a list of jobs, not this one


class Unanswered(Exception):
    """A question only the user can answer. Its text is what the job is then marked with."""


def load_answers():
    return json.loads(ANSWERS.read_text()) if ANSWERS.exists() else {}


def save_answers(changes, drop=()):
    """Merge into answers.json as it is now, not as it was when the form opened (/forget may have run since)."""
    answers = load_answers()
    answers.update(changes)
    for label in drop:
        answers.pop(label, None)
    ANSWERS.write_text(json.dumps(answers, indent=1))
    return answers


def resume_path(job=None):
    """The resume for this job: the first `resumes:` variant with one of its keywords in the job title, else
    resume_pdf."""
    title = f" {re.sub(r'[^a-z0-9+#]+', ' ', job['title'].lower())} " if job else ""
    if job and job.get("resume"):  # this form's own file: resume and transcript in one PDF
        return Path(job["resume"])
    chosen = next((v["pdf"] for v in PROFILE.get("resumes") or []
                   if any(f" {re.sub(r'[^a-z0-9+#]+', ' ', k.lower()).strip()} " in title
                          for k in v.get("keywords", []))), None)
    resume = Path(chosen or PROFILE.get("resume_pdf") or "").expanduser()
    if not resume.is_file():
        raise RuntimeError(f"{'a resumes: pdf' if chosen else 'resume_pdf'} in profile.yaml doesn't exist: {resume}")
    return resume


async def open_page(p, url):
    if env("VNC_PASSWORD"):  # draw on the display bot.py shares to your phone
        browser = await p.chromium.launch(**browser_options(
            headless=False, env={**os.environ, "DISPLAY": DISPLAY},
            args=["--window-position=0,0", "--window-size=1280,900"]))
    else:
        browser = await p.chromium.launch(**browser_options(headless=env("HEADLESS", "1") == "1"))
    page = await browser.new_page()
    page.set_default_timeout(10000)  # a widget that won't take a click fails fast instead of hanging 30s
    await settle(page, url)
    return page


async def settle(page, url=None):
    """Go to `url` (if given) and wait for the page to finish loading. Career sites full of trackers never go
    network-idle, so that wait is capped: the page is usable by then."""
    if url:
        await page.goto(url, wait_until="load", timeout=60000)
    with contextlib.suppress(Exception):
        await page.wait_for_load_state("networkidle", timeout=15000)
    # A cookie banner can sit over the Submit button (Workable's does): decline it, or accept if that's the only way.
    for name in (COOKIES_DECLINE, COOKIES_ACCEPT):
        button = page.get_by_role("button", name=name).filter(visible=True)
        with contextlib.suppress(Exception):
            if await button.count():
                await button.first.click(timeout=3000)
                return


async def _wait_count(locator, done, page):
    for _ in range(30):
        if done(await locator.count()):
            return
        await page.wait_for_timeout(100)


async def _open_dropdown(page, el):
    """Click a Workday dropdown button and return its popup's options. Closed popups stay in the page hidden,
    and some lists (skill chips) are always visible, so the popup is the visible listbox that just appeared."""
    popups = page.get_by_role("listbox").filter(visible=True)
    before = await popups.count()
    await el.click()
    await _wait_count(popups, lambda n: n > before, page)
    return popups.last.get_by_role("option"), before


# Pages keep closed menus (e.g. the phone-number country picker) in the DOM, so only visible choices count.
# Workday also marks the chips of a prompt's current choice (e.g. "Canada (+1)" under Phone Code) as promptOption;
# those sit in a selectinputlist and are not choices of the dropdown being opened.
OPTIONS = ("[role=option]:not([data-uxi-widget-type=selectinputlist] *), "
           "[data-automation-id=promptOption]:not([data-uxi-widget-type=selectinputlist] *)")
MAX_OPTIONS = 60  # longer lists (countries, schools) are search boxes: the value gets typed and matched instead


async def _menu(page, el):
    """The visible choices of the combobox `el`: its own popup when it names one (aria-controls), else any on the page."""
    ids = ((await el.get_attribute("aria-controls")) or (await el.get_attribute("aria-owns")) or "").split()
    if ids:
        own = page.locator(", ".join(f'[id="{i}"] :is({OPTIONS})' for i in ids)).filter(visible=True)
        if await own.count():
            return own
    return page.locator(OPTIONS).filter(visible=True)


async def read_fields(page):
    """Every fillable field on the page. Dropdowns get opened once to read their options: Workday's buttons, and
    other sites' empty comboboxes (react-select shows its choices only when opened)."""
    fields = await page.evaluate(EXTRACT_JS)
    for f in fields:
        if f["type"] == "combobox" and not f["workday"] and not f["filled"]:
            el = page.locator(f'[data-delphi="{f["index"]}"]')
            try:
                # Blur first: a widget that opens on focus stays shut when clicked while already focused.
                await page.evaluate("document.activeElement?.blur()")
                await el.click(timeout=3000)
                await page.locator(OPTIONS).filter(visible=True).first.wait_for(timeout=1500)
                options = await _menu(page, el)
                texts = [o.strip() for o in await options.all_inner_texts() if o.strip()]
                if len(texts) <= MAX_OPTIONS:
                    f["options"] = texts
            except Exception:  # nothing until you type (a location search): Claude's value gets typed in
                pass
            await page.keyboard.press("Escape")
        if f["type"] == "listbox":
            try:
                options, _ = await _open_dropdown(page, page.locator(f'[data-delphi="{f["index"]}"]'))
                await options.first.wait_for(timeout=3000)
                await _wait_count(options, lambda n: n > 1, page)  # "Select One" shows before the real choices
                f["options"] = [o.strip() for o in await options.all_inner_texts() if o.strip()]
            except Exception as e:
                log.warning("options for %r: %s", f["label"], e)
            await page.keyboard.press("Escape")
    return fields


async def fields_of(url):
    async with async_playwright() as p:
        return await read_fields(await open_page(p, apply_url(url)))


async def _fill(page, field, value):
    el = page.locator(f'[data-delphi="{field["index"]}"]')
    kind = field["type"]
    with contextlib.suppress(Exception):  # mid-screen, so sticky headers/footers (Workday's Save bar) don't cover it
        await el.evaluate("e => e.scrollIntoView({block: 'center'})", timeout=2000)
    if kind.startswith("select"):
        await el.select_option(label=value)
    elif kind == "combobox":
        # Search dropdowns load options as you type: click the first one containing the value. If none shows,
        # press Enter: that picks the top match on most sites, and runs the search on Workday's prompts.
        # An exact match wins, so "No" doesn't pick "Not applicable".
        await el.click()
        await el.fill(value)
        if not field.get("workday"):  # Workday's prompts only search on Enter
            with contextlib.suppress(Exception):
                await page.locator(OPTIONS).filter(visible=True).first.wait_for(timeout=4000)
        options = await _menu(page, el)
        exact = options.filter(has_text=re.compile(rf"^\s*{re.escape(value.strip())}\s*$", re.I))
        option = options.filter(has_text=re.compile(re.escape(value.strip()[:30]), re.I))
        try:
            await (exact if await exact.count() else option).first.click(timeout=4000)
            if field.get("workday") or "myworkday" in page.url:
                await _pick_sublist(page, el, field)
        except Exception:
            # Enter picks the top suggestion of a search box (a city). Not when the choices were known up front and
            # none matched (it'd pick an arbitrary one), nor with no list open (it'd submit the whole form).
            if field["options"] or not (field.get("workday") or await options.count()):
                raise
            await el.press("Enter")
            with contextlib.suppress(Exception):
                await option.first.click(timeout=3000)
    elif kind == "listbox":
        for attempt in range(2):  # a pick sometimes doesn't take; check the button shows it, else try once more
            options, before = await _open_dropdown(page, el)
            try:
                await options.first.wait_for(timeout=4000)
            except Exception:  # the click didn't open it (focus was still in the previous widget)
                await page.keyboard.press("Escape")
                if attempt:
                    raise
                continue
            exact = options.filter(has_text=re.compile(f"^{re.escape(value.strip())}$", re.I))
            # A short reply like "Bachelor" still finds "Bachelor's Degree".
            option = (exact if await exact.count() else options.filter(has_text=value.strip())).first
            picked = (await option.inner_text()).strip()
            await option.click()
            # Wait for it to close, else the next dropdown's pick can land in this closing popup.
            await _wait_count(page.get_by_role("listbox").filter(visible=True), lambda n: n <= before, page)
            if (await el.inner_text()).strip() == picked:
                break
    elif kind == "datepart":  # Workday's split MM / DD / YYYY boxes only take keystrokes (a "YYYY" overlay eats clicks)
        await el.press_sequentially(value)
    elif kind == "yesno":
        await el.get_by_role("button", name=value.strip(), exact=True).click()
    elif kind in ("radio", "checkbox"):
        group = page.locator(f'[data-delphi-option="{field["index"]}"]')
        wanted = {v.strip().lower() for v in value.split(",")}
        single_yes = len(field["options"]) == 1 and value.strip().lower() in ("yes", "true")
        for i, option in enumerate(field["options"]):
            if option.lower() in wanted or single_yes:
                try:
                    await group.nth(i).check(force=True)
                except Exception:  # Workday's styled-away checkboxes only respond to a real DOM click
                    await group.nth(i).evaluate("e => e.checked || e.click()")
    elif await el.get_attribute("data-qa") == "location-input":
        # Lever's location box empties itself on blur unless a suggestion was picked: type the city, then pick the
        # suggestion sharing the most words with the answer ("Toronto, ON, Canada" -> "Toronto, ON, CAN").
        await el.fill("")
        await el.press_sequentially(value.split(",")[0].strip(), delay=30)
        hits = page.locator(".dropdown-location").filter(visible=True)
        await hits.first.wait_for(timeout=5000)
        wanted = set(_norm(value).split())
        texts = await hits.all_inner_texts()
        best = max(range(len(texts)), key=lambda i: len(wanted & set(_norm(texts[i]).split())))
        await hits.nth(best).click()
    else:
        await el.fill(value)
        # Number-only boxes (salary, years) silently drop "$25/hour": keep just the number then.
        digits = re.search(r"\d[\d,.]*", value)
        if digits and not (await el.input_value()).strip():
            await el.fill(digits[0].replace(",", "").rstrip("."))


async def _pick_sublist(page, el, field):
    """Workday prompts can be two-level ("Social Network / Job Board" > "LinkedIn"): picking a category opens its
    own list and selects nothing. Pick the saved answer there (field["hint"]), else the first entry."""
    await page.wait_for_timeout(1500)
    chips = el.locator("xpath=..").locator("[data-automation-id=promptAriaInstruction]")
    if await chips.count() and not re.match(r"^\s*0 ", await chips.first.inner_text()) \
            and "selected" in (await chips.first.inner_text()):
        return  # something is selected: one-level prompt
    sub = page.locator(OPTIONS).filter(visible=True)
    if not await sub.count():
        return
    hint = (field.get("hint") or "").strip()
    pick = sub.filter(has_text=re.compile(rf"^\s*{re.escape(hint)}\s*$", re.I)) if hint else sub
    await (pick if hint and await pick.count() else sub).first.click(timeout=4000)


def _norm(label):
    return re.sub(r"[^a-z0-9]+", " ", label.lower()).strip()


def known_values(fields, answers):
    """{index: value} we can fill without Claude: obvious profile fields and exact repeats of saved answers."""
    p = PROFILE
    profile_fields = [
        (r"^(legal )?first name", p.get("first_name")), (r"^(legal )?last name", p.get("last_name")),
        (r"^(full |legal )?name$", f"{p.get('first_name', '')} {p.get('last_name', '')}".strip()),
        (r"^e ?mail( address)?$", p.get("email")), (r"^(phone|mobile)( number)?$", p.get("phone")),
        (r"^linkedin( profile| url)?$", p.get("linkedin")), (r"^github( profile| url)?$", p.get("github")),
        (r"^(portfolio|website|personal website)( url)?$", p.get("website")),
        (r"^(current )?(location|address|city)( city)?$", p.get("city")),
    ]
    saved = {_norm(label): str(answer) for label, answer in answers.items()}
    values = {}
    for f in fields:
        label = _norm(f["label"])
        if f["type"] in ("text", "email", "tel", "url"):
            value = next((v for pattern, v in profile_fields if v and re.search(pattern, label)), None)
            if value:
                values[f["index"]] = str(value)
                continue
        answer = saved.get(label) if label else None  # unlabelled fields share no question
        if answer and (not f["options"] or answer.lower() in (o.lower() for o in f["options"])):
            values[f["index"]] = answer
        elif answer:  # e.g. "LinkedIn" under Workday's "Social Network / Job Board": used to pick in the sub-list
            f["hint"] = answer
    return values


def _lone_box(field):
    return field["type"] == "checkbox" and len(field["options"]) == 1


def _box_choice(field):
    """'tick', 'leave', or None when it's unclear (Claude, then you, decide)."""
    text = f"{field['label']} {field['options'][0]}"
    if SETTING.search(text) or (PROMOTIONAL.search(text) and not field["required"]):
        return "leave"
    return "tick" if CONSENT.search(text) else None


def _question(field):
    options = f" [{' / '.join(field['options'])}]" if field["options"] else ""
    label = field["label"] or field.get("placeholder") or field.get("name") or f"(unlabelled {field['type']} field)"
    return label + options


async def _fill_fields(page, job, ask, fields, todo, answers):
    """Fill `todo` (a subset of `fields`): known values first, then Claude, then you for what's left."""
    values = known_values(todo, answers)
    rest = [f for f in todo if f["index"] not in values and f["type"] != "file"]
    unknown = []
    if rest:  # only what we couldn't fill ourselves goes to Claude
        # Essay questions ("Why us?") get the job ad too, so the answer can be about this team, not generic.
        posting = await posting_text(page, job) if any(f["type"] == "textarea" for f in rest) else ""
        plan = await asyncio.to_thread(llm.map_fields, job, rest, answers, posting)
        asked = {f["index"] for f in rest}
        values |= {f.index: f.value for f in plan.fills if f.index in asked}
        unknown = [i for i in plan.unknown if i in asked and i not in values]
        # A required field (or an unclear tick box) Claude neither answered nor flagged still needs an answer: ask.
        unknown += [i for i in asked if (fields[i]["required"] or _lone_box(fields[i]))
                    and i not in values and i not in unknown]
    if unknown:
        new = {}
        for i, reply in zip(unknown, await ask([_question(fields[i]) for i in unknown]), strict=True):
            values[i] = reply
            if fields[i]["label"]:  # saved for next time under its question; an unlabelled one has none
                new[fields[i]["label"]] = reply
        answers.update(save_answers(new))
    # What was filled in, for whoever checks the form before Submit: long answers are cut off in the screenshot.
    job.setdefault("fills", []).extend({"q": fields[i]["label"], "a": value} for i, value in values.items())
    for i, value in values.items():
        try:
            await _fill(page, fields[i], value)
        except Exception as e:  # one stubborn widget shouldn't sink the form; the screenshot shows it
            log.warning("fill %r: %s", fields[i]["label"], e)


async def fill_form(page, job, ask, resume=None):
    """Fill every field on the current page. Returns the fields found (empty if the page has none).

    `resume` goes in the page's resume upload, if any.
    """
    answers = load_answers()
    fields = await read_fields(page)
    if not fields:  # single-page apps (Ashby) can draw the form a few seconds after the page says it has loaded
        with contextlib.suppress(Exception):
            await page.locator("input:visible, select:visible, textarea:visible").first.wait_for(timeout=20000)
            await page.wait_for_timeout(1000)  # the rest of the form renders with it
        fields = await read_fields(page)
    # Uploads first: Lever, Ashby and Workable read the resume and fill fields from it, which would otherwise
    # overwrite answers after the screenshot you approved.
    if await _upload_files(page, job, fields, resume, answers):
        await settle(page)
        with contextlib.suppress(Exception):  # Lever's "Analyzing resume..."
            await page.get_by_text(re.compile(r"^\s*(analyzing|parsing)( your)? (resume|cv)", re.I)).first.wait_for(
                state="hidden", timeout=20000)
        fields = await read_fields(page)
    first, seen = fields, set()
    workday = bool(re.search(r"\.myworkday(jobs|site)\.com/", page.url))
    for attempt in range(3):  # an answer can reveal a follow-up question (e.g. a referrer's name), so look again
        # Workday's prefilled values come from your resume and saved drafts, so they stay. Elsewhere a value there on
        # arrival is the site's guess (Workable puts the server's geo-IP city in Address), so it gets overwritten;
        # on later looks, filled means we filled it.
        todo = [f for f in fields if (f["label"], f["type"]) not in seen
                and not (f["filled"] and (workday or attempt))]
        if not todo:
            break
        seen |= {(f["label"], f["type"]) for f in todo}
        # A lone tick box. "I currently work here" repeats once per job without saying which, so a guess could tick
        # every job as current: leave those as the site set them. Anything unclear goes to Claude, then you.
        for f in [f for f in todo if _lone_box(f) and _box_choice(f)]:
            todo.remove(f)
            if _box_choice(f) == "tick":
                try:
                    await _fill(page, f, "yes")
                except Exception as e:
                    log.warning("tick %r: %s", f["label"], e)
            elif (f["filled"] and not f["required"] and PROMOTIONAL.search(text := f"{f['label']} {f['options'][0]}")
                  and not CONSENT.search(text)):  # "agree to the privacy policy and join our talent community" stays
                with contextlib.suppress(Exception):  # a marketing opt-in the site ticked for you
                    await page.locator(f'[data-delphi-option="{f["index"]}"]').first.uncheck(force=True)
        await _fill_fields(page, job, ask, fields, todo, answers)
        fields = await read_fields(page)
    return first


def _file_kind(field):
    """What an upload wants, from its label and name (Greenhouse labels both "Attach" but names them resume / cover_letter)."""
    text = f"{field['label']} {field['name']}"
    # Resume before cover: "Resume or cover letter" is the one upload, and the resume is what it must get.
    for kind, pattern in [("autofill", r"autofill"), ("resume", r"resume|\bcv\b|curriculum"), ("cover", r"cover"),
                          ("transcript", r"transcript|grade report|grades|academic record")]:
        if re.search(pattern, text, re.I):
            return kind
    return "other"


async def _upload_files(page, job, fields, resume, answers):
    """Resume into the upload labelled for it (else the required unlabelled one, else the first unlabelled one).
    Never into "Autofill from resume" (Ashby would overwrite the answers). A cover letter is written for the job when
    the upload is required (COVER_LETTER=always: whenever there's one, never: not at all), and transcript_pdf from
    profile.yaml goes in a transcript upload."""
    files = [f for f in fields if f["type"] == "file" and _file_kind(f) != "autofill"]
    targets = sorted((f for f in files if _file_kind(f) in ("resume", "other")),
                     key=lambda f: (_file_kind(f) != "resume", not f["required"]))
    uploads = {targets[0]["index"]: resume} if resume and targets else {}
    cover = env("COVER_LETTER", "required")
    for f in files:
        kind = _file_kind(f)
        if kind == "cover" and cover != "never" and (f["required"] or cover == "always"):
            try:
                uploads[f["index"]] = job["cover_letter"] = await cover_letter_pdf(page, job, answers)
            except Exception as e:  # the screenshot shows the empty upload; you can attach one yourself
                log.warning("cover letter for %s: %s", job["company"], e)
        elif kind == "transcript" and PROFILE.get("transcript_pdf"):
            transcript = Path(PROFILE["transcript_pdf"]).expanduser()
            if transcript.is_file():
                uploads[f["index"]] = transcript
    for index, path in uploads.items():
        await page.locator(f'[data-delphi="{index}"]').set_input_files(path)
    return bool(uploads)


async def posting_text(page, job):
    """The job ad's text, for cover letters and essay answers. Read once per application and kept on the job."""
    if job.get("posting") is None:
        text = job.get("description") or ""
        if len(text) < 500:
            ad_url = canonical(job["url"])  # Lever/Ashby/Workable forms are a page off the ad: /apply, /application
            if page.url.split("?")[0].rstrip("/") == ad_url.split("?")[0]:  # Greenhouse: the ad is above the form
                text = await page.inner_text("body")
            else:
                ad = await page.context.browser.new_page()
                try:
                    await settle(ad, ad_url)
                    text = await ad.inner_text("body")
                except Exception as e:
                    log.warning("reading the posting %s: %s", ad_url, e)
                finally:
                    await ad.close()
        job["posting"] = re.sub(r"\n\s*\n+", "\n", text).strip()[:6000]
    return job["posting"]


COVER_HTML = """<!doctype html><html><head><meta charset="utf-8"><style>
  body {{ font: 11pt/1.45 Georgia, serif; color: #111; margin: 0 }}
  h1 {{ font-size: 16pt; margin: 0 0 2pt }} .contact {{ color: #444; font-size: 9.5pt; margin-bottom: 18pt }}
  p {{ margin: 0 0 10pt }}
</style></head><body><h1>{name}</h1><div class="contact">{contact}</div>
<p>{today}</p><p>Dear {company} hiring team,</p>{body}<p>Sincerely,<br>{name}</p></body></html>"""


async def cover_letter_pdf(page, job, answers):
    """Write this job's cover letter with Claude and print it to cover_letters/<company>-<title>.pdf."""
    paragraphs = await asyncio.to_thread(llm.cover_letter, job, await posting_text(page, job), answers)
    p = PROFILE
    name = f"{p.get('first_name', '')} {p.get('last_name', '')}".strip()
    contact = " · ".join(str(v) for v in (p.get("email"), p.get("phone"), p.get("city"), p.get("linkedin")) if v)
    html = COVER_HTML.format(name=escape(name), contact=escape(contact), company=escape(job["company"]),
                             today=date.today().strftime("%B %-d, %Y"),
                             body="".join(f"<p>{escape(par)}</p>" for par in paragraphs))
    slug = re.sub(r"[^a-z0-9]+", "-", f"{job['company']} {job['title']}".lower()).strip("-")[:80] or "cover-letter"
    path = ROOT / "cover_letters" / f"{slug}.pdf"
    path.parent.mkdir(exist_ok=True)
    # A separate headless browser: printing to PDF doesn't work in the visible one the phone view uses.
    printer = await page.context.browser.browser_type.launch(**browser_options())
    try:
        doc = await printer.new_page()
        await doc.set_content(html)
        await doc.pdf(path=str(path), format="Letter", margin={"top": "0.9in", "bottom": "0.9in",
                                                                "left": "1in", "right": "1in"})
    finally:
        await printer.close()
    return path


SUBMIT = re.compile(r"^\s*submit( my| your)?( application)?\s*$", re.I)
# Greenhouse emails a code after Submit on some boards ("Enter the 8-character code sent to ...").
CODE = re.compile(r"(security|verification|confirmation) code|code (was )?sent|enter the code", re.I)


async def _submit(page):
    """Click the visible Submit button (by its name first: a page can have other submit buttons, e.g. search)."""
    named = page.get_by_role("button", name=SUBMIT).filter(visible=True)
    button = named if await named.count() else page.locator(
        "button[type=submit], input[type=submit], button:has-text('Submit')").filter(visible=True)
    await button.first.click()
    await page.wait_for_timeout(6000)


# The form's own "fix this field" messages. Anything vaguer ("something went wrong") may have reached the company.
REJECTED = re.compile(r"required|invalid|not valid|missing|blank|too (long|short|large)|"
                      r"(please|must) (enter|fill|select|choose|complete|provide|answer|upload|attach|be)", re.I)
VAGUE = re.compile(r"went wrong|try again|server|network|already", re.I)


async def _complaints(page):
    """(is a CAPTCHA challenge open, the error messages on the page)."""
    captcha = page.locator('iframe[src*="recaptcha/api2/bframe"], iframe[src*="hcaptcha.com"][src*="challenge"], '
                           'iframe[title*="challenge" i]').filter(visible=True)
    errors = page.locator('[role=alert], [aria-live=assertive], [class*="error" i]:not(:has(*)), '
                          '[class*="invalid" i]:not(:has(*))').filter(visible=True)
    texts = []
    for text in await errors.all_inner_texts():
        text = " ".join(text.split())
        if 2 < len(text) < 200 and text not in texts:
            texts.append(text)
    return bool(await captcha.count()), texts


async def before_submit(page):
    """What the page shows right before Submit is pressed: only what comes up after that says anything about it."""
    captcha, errors = await _complaints(page)
    return {"captcha": captcha, "errors": errors, "labels": {f["label"] for f in await page.evaluate(EXTRACT_JS)}}


async def why_not_submitted(page, before):
    """After a Submit that didn't confirm: (why, whether the page shows that nothing was sent). Only a CAPTCHA
    challenge that came up after it, or the form still there with new messages about its fields, means it wasn't.
    When in doubt it may have been sent."""
    captcha, errors = await _complaints(page)
    if captcha and not before["captcha"]:
        return "a CAPTCHA came up after Submit, so it needs you", True
    if texts := [t for t in errors if t not in before["errors"]]:
        form = await page.get_by_role("button", name=SUBMIT).filter(visible=True).count()
        refused = bool(form) and any(map(REJECTED.search, texts)) and not any(map(VAGUE.search, texts))
        return "the form wasn't accepted: " + "; ".join(texts[:4]), refused
    return "I clicked Submit but couldn't confirm it went through (often a CAPTCHA or a rejected field)", False


async def _verify_email(page, job, ask, before):
    """If the site emailed a code to confirm the application, ask for it, type it in and submit again.
    The code goes in one box, or one character per box. Returns what the page showed before that second Submit, or
    None if no code was asked for. `before` is before_submit(): only boxes that appeared since count (else a rejected
    form could be submitted twice)."""
    boxes = [f for f in await read_fields(page)
             if f["type"] in ("text", "tel", "number") and f["label"] not in before["labels"]
             and CODE.search(f"{f['label']} {f['placeholder']}")]
    if not boxes:
        return None
    not_sent(job)  # the site holds it until the code is in
    host = re.sub(r"^www\.", "", re.sub(r"^https?://([^/]+).*", r"\1", page.url))
    (code,) = await ask([f"{host} emailed a verification code to {PROFILE.get('email', 'your email')}. "
                         "Reply with the code."])
    code = re.sub(r"\s+", "", code)
    if len(boxes) > 1 and len(code) != len(boxes):
        raise RuntimeError(f"the code has {len(code)} characters but the page has {len(boxes)} boxes for it")
    parts = [code] if len(boxes) == 1 else list(code)
    for box, part in zip(boxes, parts):
        await page.locator(f'[data-delphi="{box["index"]}"]').fill(part)
    before = await before_submit(page)
    await press_submit(page, job, _submit)
    return before


class Refused(Exception):
    """This job must not be sent (any more). Nothing was pressed."""


async def press_submit(page, job, press):
    """The one place where Submit is pressed: checked and put on record in one step right before it."""
    job["seen_as"] = sorted({*(job.get("seen_as") or ()), *company_names(page.url, await page.content())})
    if why := submitting(job, form_url=page.url):
        raise Refused(why)
    await press(page)


async def apply(job, ask, confirm, stuck):
    """Fill and submit. Returns 'submitted', 'cancelled', 'unsupported', 'manual' (you finished it), 'handoff'
    (not sent), 'refused' (must not be sent, see job["refused"]) or 'unconfirmed' (Submit was pressed, but the site
    never said it went through).

    Async callbacks into the caller: ask(questions) -> answers, confirm(png) -> bool, and
    stuck(reason, png) -> bool when it can't be finished here (True = you finished it yourself).
    """
    if not SUPPORTED.search(job["url"]):
        return "unsupported"
    resume = resume_path(job)
    async with async_playwright() as p:
        page = await open_page(p, apply_url(job["url"]))
        try:
            if not await fill_form(page, job, ask, resume):
                raise RuntimeError("found no form fields on the page")
            if not await confirm(await page.screenshot(full_page=True)):
                return "cancelled"
            before = await before_submit(page)
            await press_submit(page, job, _submit)
            if SUCCESS.search(await page.inner_text("body")):
                return "submitted"
            if second := await _verify_email(page, job, ask, before):
                before = second
                if SUCCESS.search(await page.inner_text("body")):
                    return "submitted"
            reason, nothing_sent = await why_not_submitted(page, before)
            reason = reason[0].upper() + reason[1:]
            if nothing_sent:
                not_sent(job)
        except Refused as e:
            job["refused"] = str(e)
            return "refused"
        except Unanswered as e:
            reason = str(e)
        except asyncio.TimeoutError:  # a question or the Submit check went unanswered for hours (asyncio's, not Playwright's)
            reason = f"No answer from you for {env('ANSWER_TIMEOUT_HOURS', '6')} hours, so I stopped here"
        except Exception as e:
            log.exception("applying to %s", job["url"])
            reason = f"Something broke while filling the form: {str(e)[:300]}"
        if await stuck(reason, await page.screenshot(full_page=True)):
            return "manual"
        return "unconfirmed" if unconfirmed(job) else "handoff"


if __name__ == "__main__":
    print(json.dumps(asyncio.run(fields_of(sys.argv[1])), indent=1))

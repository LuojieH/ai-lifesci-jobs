#!/usr/bin/env python3
"""Scrape AI / ML job openings at life-science and medical-imaging companies in the US.

Pulls from public ATS JSON endpoints (Greenhouse, Lever, Ashby, Workday), keeps
AI/ML-flavored titles located in the US, and writes docs/jobs.json for the site.
Standard library only, so it runs anywhere (including GitHub Actions) with no installs.
"""
import argparse
import html
import json
import os
import re
import sys
import threading
import time
import concurrent.futures as cf
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
COMPANIES = ROOT / "scraper" / "companies.json"
OUT = ROOT / "docs" / "jobs.json"
# Workday job details (location, date, required experience) keyed by posting URL, so each posting is
# fetched once instead of every day. Kept outside scraper/ so the bot's commit doesn't look like a code change.
WD_CACHE = ROOT / "data" / "workday_cache.json"
UA = "Mozilla/5.0 (ai-lifesci-jobs scraper; +https://github.com)"
CARRY_DAYS = 14  # when a company can't be reached, keep its jobs that were last seen within this many days

WORKDAY_QUERIES = ["machine learning", "artificial intelligence", "deep learning",
                   "computer vision", "data scientist", "computational biology", "postdoctoral", "postdoc",
                   "imaging", "image analysis", "computational pathology"]
WORKDAY_MAX_PAGES = 25  # 20 results per page per query
WORKDAY_DRY_PAGES = 3   # Workday search is fuzzy and relevance-ranked: stop after this many pages with no AI titles

# --- Title filters -----------------------------------------------------------
AI_TITLE = re.compile(
    r"\b(machine[- ]learning|deep[- ]learning|artificial intelligence|computer vision|"
    r"data scien\w*|computational|bioinformatic\w*|cheminformatic\w*|NLP|natural language|"
    r"LLMs?|generative|foundation models?|neural|perception|reinforcement learning|"
    r"applied scientist|research engineer|algorithms?|image analysis|"
    r"imaging scien\w*|digital pathology|statistical genetic\w*|"
    r"ML ?Ops|data engineer\w*|multimodal|representation learning|in[- ]silico|protein design|agentic)\b", re.I)
AI_TITLE_CS = re.compile(r"\b(AI|ML|GenAI|AI/ML|ML/AI)\b")  # case-sensitive acronyms
# Imaging roles often skip the AI buzzwords ("Image Processing Scientist", "MRI Reconstruction Engineer",
# "Microscopy Image Analysis"), so an imaging word plus a computational word also counts. Technologist,
# service and sales roles have neither computational word, so they stay out.
IMAGING_WORD = re.compile(r"(\bimag(e|es|ing)\b|microscop|tomograph|ultrasound|radiomic|whole[- ]slide|"
                          r"\bMRI\b|\bCT\b|x-ray|\bPET\b)", re.I)
IMAGING_COMPUTE = re.compile(r"(scien|algorithm|processing|reconstruction|analy[st]|quantitative|computational|"
                             r"modeling|modelling|segmentation|research engineer|software engineer)", re.I)
EXCLUDE_TITLE = re.compile(
    r"\b(recruit\w*|sales|account executive|account manager|marketing|counsel|paralegal|"
    r"talent pool|executive assistant|business partner|account director|business development|"
    r"customer success|solutions consultant)\b", re.I)
DOMAIN_TITLE = re.compile(
    r"(bio|health|medic|clinic|drug|genom|protein|patholog|imaging|life scien|chem|"
    r"molecul|\bcell|pharma|BioNeMo|Clara|MONAI|radiolog|surgical)", re.I)
IMAGING_TITLE = re.compile(
    r"(imag|vision|patholog|radiolog|microscop|ultrasound|\bMRI\b|\bCT\b|x-ray|"
    r"segmentation|visual|spatial|endoscop|optical|photonic)", re.I)
# Big tech / AI labs: every title can say "Cell"ular, "Bio"metrics or camera "Imaging", so require a real
# health or life-science word instead (companies.json: "title_must_match_domain": "strict").
HEALTH_BIO_TITLE = re.compile(
    r"(health|medic|clinic|drug|genom|protein|biolog|bioinformat|biomedic|biotech|life scien|patholog|"
    r"radiolog|pharma|patient|hospital|molecul|chemistry|neuro|BioNeMo|Clara|MONAI)", re.I)
NOT_HEALTH_TITLE = re.compile(r"health (and|&) safety|\bEHS\b|(service|system|site|network|fleet|account|platform|fabric|hardware) health|"
                              r"health (gating|checks?|monitoring)", re.I)
# AI-native companies ("ai_company": true): research/technical roles count even without an AI keyword.
# With a strict health title (AI labs) any engineering role counts; otherwise (clinical-AI startups) skip
# generic SWE/IT/infra roles.
TECH_TITLE = re.compile(
    r"\b(scientist|research\w*|technical staff|product staff|forward deployed|deployment|applied|data scien\w*)\b", re.I)
TECH_TITLE_BROAD = re.compile(r"\b(engineer\w*|developer|architect)\b", re.I)
POSTDOC_TITLE = re.compile(r"post-?doc", re.I)
# Postdoc titles are often just "Postdoctoral Fellow, X Lab", so for those we judge AI-ness by the description.
AI_DESC = re.compile(r"machine learning|deep learning|artificial intelligence|computer vision|neural net\w*|"
                     r"foundation models?|generative models?|language models?|transformers?\b|"
                     r"representation learning", re.I)
AI_DESC_MIN_HITS = 3
INTERN_TITLE = re.compile(r"\b(intern|internship|co-?op|student|summer|graduate program|placement)\b", re.I)

# --- US location detection ---------------------------------------------------
STATES = {
    "AL": "Alabama", "AK": "Alaska", "AZ": "Arizona", "AR": "Arkansas", "CA": "California",
    "CO": "Colorado", "CT": "Connecticut", "DE": "Delaware", "FL": "Florida", "GA": "Georgia",
    "HI": "Hawaii", "ID": "Idaho", "IL": "Illinois", "IN": "Indiana", "IA": "Iowa", "KS": "Kansas",
    "KY": "Kentucky", "LA": "Louisiana", "ME": "Maine", "MD": "Maryland", "MA": "Massachusetts",
    "MI": "Michigan", "MN": "Minnesota", "MS": "Mississippi", "MO": "Missouri", "MT": "Montana",
    "NE": "Nebraska", "NV": "Nevada", "NH": "New Hampshire", "NJ": "New Jersey", "NM": "New Mexico",
    "NY": "New York", "NC": "North Carolina", "ND": "North Dakota", "OH": "Ohio", "OK": "Oklahoma",
    "OR": "Oregon", "PA": "Pennsylvania", "RI": "Rhode Island", "SC": "South Carolina",
    "SD": "South Dakota", "TN": "Tennessee", "TX": "Texas", "UT": "Utah", "VT": "Vermont",
    "VA": "Virginia", "WA": "Washington", "WV": "West Virginia", "WI": "Wisconsin", "WY": "Wyoming",
    "DC": "District of Columbia",
}
US_CITIES = [
    "San Francisco", "South San Francisco", "Bay Area", "Boston", "New York", "NYC", "Seattle",
    "Salt Lake City", "San Diego", "Redwood City", "Palo Alto", "Menlo Park", "Mountain View",
    "Berkeley", "Emeryville", "Brisbane", "Fremont", "Austin", "Chicago", "Philadelphia",
    "Princeton", "Baltimore", "Bethesda", "Durham", "Raleigh", "Research Triangle", "Denver",
    "Boulder", "Los Angeles", "Pittsburgh", "Houston", "Indianapolis", "Tarrytown", "Rahway",
    "Thousand Oaks", "Foster City", "Waltham", "Watertown", "Somerville", "Lexington",
    "Pleasanton", "Hayward", "Alameda", "Oakland", "Santa Clara", "San Jose", "Sunnyvale",
    "Bothell", "Madison", "Minneapolis", "Atlanta", "Nashville", "St. Louis", "Ann Arbor",
    "Marlborough", "Andover", "Milwaukee", "Waukesha", "Groton", "Pearl River", "Collegeville",
    "Titusville", "Spring House", "Raritan", "New Brunswick", "Summit", "Lawrenceville",
    "Gaithersburg", "Rockville", "Ridgefield", "Danbury", "Kenilworth", "Tucson", "Phoenix",
    "Irvine", "Carlsbad", "Miami", "Dallas", "Fort Worth", "Kalamazoo", "Cambridge, MA",
    "Cambridge, Massachusetts", "Kendall Square", "Rensselaer", "Morristown", "Basking Ridge",
    "Bridgewater", "Parsippany", "Sleepy Hollow", "Libertyville", "Oceanside", "Vacaville",
]
US_EXPLICIT = re.compile(r"(United States|\bUSA\b|\bU\.S\.A?\.?|\bUS\b|\bAmericas?\b|North America)", re.I)
US_STATE_ABBR = re.compile(r"[,\-–]\s*(" + "|".join(STATES) + r")\b")
US_STATE_NAME = re.compile(r"\b(" + "|".join(re.escape(s) for s in STATES.values()) + r")\b", re.I)
US_CITY = re.compile(r"\b(" + "|".join(re.escape(c) for c in US_CITIES) + r")\b", re.I)
# Workday codes like "Hyderabad - TS - IN" would otherwise read as Indiana.
NON_US = re.compile(
    r"\b(India|Hyderabad|Bangalore|Bengaluru|Mumbai|Pune|Chennai|China|Shanghai|Beijing|Ireland|Dublin|"
    r"Canada|Toronto|Montreal|Vancouver|United Kingdom|England|London|Germany|Switzerland|Basel|Zug|"
    r"France|Paris|Spain|Madrid|Barcelona|Belgium|Netherlands|Japan|Tokyo|Singapore|Israel|Australia|"
    r"Brazil|Mexico|Poland|Italy|Sweden|Denmark|Iceland)\b|-\s*IN\s*$", re.I)
AMBIGUOUS = re.compile(r"^\s*(remote|hybrid|cambridge|anywhere|flexible|multiple locations|\d+ locations)?\s*$", re.I)


def looks_us(loc: str) -> bool:
    if not loc:
        return False
    # "New South Wales", "Washington" etc. could trip — the explicit/city/state checks are a heuristic.
    return bool(US_EXPLICIT.search(loc) or US_CITY.search(loc) or US_STATE_NAME.search(loc)
                or US_STATE_ABBR.search(loc))


def is_us(locations, countries, us_default):
    """countries: structured country values (preferred when present)."""
    countries = [c for c in countries if c]
    if any(c.strip().upper() in ("US", "USA", "UNITED STATES", "UNITED STATES OF AMERICA") for c in countries):
        return True
    if countries and len(locations) <= 1:  # one location and its country isn't US
        return False
    parts = [p for l in locations for p in re.split(r";|\||\bor\b| / ", l)]  # "Boston, MA; London, UK"
    if any(looks_us(p) and not NON_US.search(p) for p in parts):
        return True
    if countries:  # structured data says non-US
        return False
    return us_default and all(AMBIGUOUS.match(l or "") for l in locations)


# --- HTTP --------------------------------------------------------------------
# Workday rate-limits per client IP across all of its tenants, and once tripped keeps answering 429 for a
# while. Parallel bursts across companies tripped it on every run, so all Workday traffic goes through one
# gate at a gentle pace that pauses whenever Workday pushes back. That is too slow to cover every Workday
# company daily, so they are scraped stalest-first until the run's time is up; the rest keep their recent
# jobs and go first next run. Other sites get their own light per-host gate.
RUN_DEADLINE = time.monotonic() + float(os.environ.get("SCRAPE_MINUTES", "40")) * 60
COMPANY_MINUTES = 12  # so one stubborn company can't hold the Workday queue for the whole run
STATE = ROOT / "data" / "scrape_state.json"  # when each Workday company was last fully scraped
# Every requisition the site has listed: first seen, first/last posting date. Lets a repost of the same requisition
# keep its original first-seen date and get a "Reposted" tag instead of looking brand new.
REQ_HISTORY = ROOT / "data" / "req_history.json"
REPOST_DAYS = 3  # posting date moved forward by at least this much = reposted
_local = threading.local()


class Deadline(BaseException):
    """Out of time. A BaseException so the adapters' broad `except Exception` can't swallow it and report
    0 jobs as success; scrape_company catches it and marks the company as failed."""


class Gate:
    def __init__(self, gap, max_gap=8.0):
        self.base = self.gap = gap
        self.max_gap = max_gap
        self.next = 0.0
        self.lock = threading.Lock()

    def wait(self):
        with self.lock:
            now = time.monotonic()
            at = max(now, self.next)
            self.next = at + self.gap
        time.sleep(at - now)

    def throttled(self, pause=0):
        with self.lock:
            self.gap = min(self.max_gap, self.gap * 1.5)
            self.next = max(self.next, time.monotonic() + pause)

    def ok(self):
        with self.lock:
            self.gap = max(self.base, self.gap * 0.97)


WORKDAY_GATE = Gate(2.0, max_gap=10.0)
_gates, _gates_lock = {}, threading.Lock()


def gate_for(url):
    host = urllib.parse.urlsplit(url).hostname or ""
    if host.endswith("myworkdayjobs.com"):
        return WORKDAY_GATE
    with _gates_lock:
        return _gates.setdefault(host, Gate(0.1))


def _check_deadline():
    if time.monotonic() > min(RUN_DEADLINE, getattr(_local, "deadline", RUN_DEADLINE)):
        raise Deadline("time budget used up")


def _open(req, timeout, tries=4):
    """urlopen with polite pacing and retries. On 429/503, honor Retry-After or back off 5s, 10s, 20s."""
    gate = gate_for(req.full_url)
    for attempt in range(tries):
        _check_deadline()
        gate.wait()
        wait = 2 * 2 ** attempt
        try:
            r = urllib.request.urlopen(req, timeout=timeout)
            gate.ok()
            _local.requests = getattr(_local, "requests", 0) + 1
            return r
        except urllib.error.HTTPError as e:
            if e.code not in (429, 500, 502, 503, 504) or attempt == tries - 1:
                raise
            if e.code in (429, 503):
                ra = e.headers.get("Retry-After", "")
                wait = min(60, int(ra)) if ra.isdigit() else 30
                gate.throttled(pause=wait)  # everyone on this gate waits, not just this request
                wait = 0
        except (urllib.error.URLError, TimeoutError, ConnectionError):
            if attempt == tries - 1:
                raise
        time.sleep(wait)


def fetch(url, body=None, timeout=30):
    req = urllib.request.Request(
        url, data=json.dumps(body).encode() if body is not None else None,
        headers={"User-Agent": UA, "Accept": "application/json", "Content-Type": "application/json"})
    with _open(req, timeout) as r:
        return json.load(r)


def fetch_html(url, headers=None, timeout=30):
    # Career sites built for browsers reject the scraper UA, so present as a desktop browser.
    req = urllib.request.Request(url, headers={
        "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) "
                      "Chrome/120.0 Safari/537.36", **(headers or {})})
    with _open(req, timeout) as r:
        return r.read().decode("utf-8", "ignore")


def workday_posted(text):
    """Listing-page dates: 'Posted Today' / 'Posted Yesterday' / 'Posted 3 Days Ago' / 'Posted 30+ Days Ago'."""
    m = re.search(r"(Today|Yesterday|(\d+)\+? Days? Ago)", text or "")
    if not m:
        return None
    days = 0 if m.group(1) == "Today" else 1 if m.group(1) == "Yesterday" else int(m.group(2))
    return datetime.fromtimestamp(time.time() - days * 86400, tz=timezone.utc).strftime("%Y-%m-%d")


def iso(dt):
    if dt is None:
        return None
    if isinstance(dt, (int, float)):  # epoch ms
        return datetime.fromtimestamp(dt / 1000, tz=timezone.utc).strftime("%Y-%m-%d")
    return str(dt)[:10]


def html_text(s):
    """Greenhouse double-escapes its HTML; unescape twice, then drop tags."""
    if not s:
        return ""
    s = html.unescape(html.unescape(s))
    s = re.sub(r"<(br|/p|/li|/div|/h\d)[^>]*>", "\n", s, flags=re.I)
    return html.unescape(re.sub(r"<[^>]+>", " ", s))


# --- Required experience -------------------------------------------------------
_NUMS = {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8,
         "nine": 9, "ten": 10, "eleven": 11, "twelve": 12, "fifteen": 15}
_NUM = r"(\d{1,2}|" + "|".join(_NUMS) + r")"
# "3+ years of industry experience", "5-7 years' experience", "two or more years working ..."
EXP_A = re.compile(_NUM + r"\s*(?:\+|plus)?\s*(?:(?:-|–|to)\s*" + _NUM + r"\s*\+?\s*)?(?:or more\s+)?"
                   r"(?:\(\d+\)\s*)?years?['’]?\s*(?=(?P<tail>[^.;\n]{0,90}))", re.I)
# "experience: minimum of 3 years", "at least 2 years of ..."
EXP_B = re.compile(r"(?:at least|minimum(?: of)?|min\.?)\s+" + _NUM + r"\s*\+?\s*years?\s*(?=(?P<tail>[^.;\n]{0,90}))", re.I)
EXP_WORDS = re.compile(r"experience|industry|industrial|working|work\b|post-?doc|relevant|hands-on|professional|"
                       r"building|developing|leading|managing|designing|programming", re.I)
EXP_NOISE = re.compile(r"\b(old|of age|ago|history|in business|track record of the company|warranty|tenure)\b", re.I)
# "12+ years building X, including at least 3 years leading Y": the "including" part is a sub-requirement.
EXP_NOISE_BEFORE = re.compile(r"(over the (past|last)|for over|more than \w+ decades|founded|since|within|next|up to|every|per|"
                              r"including(\s+(at least|a minimum of|min\.?))?)\s*$", re.I)


def _num(x):
    return _NUMS.get(x.lower()) if not x.isdigit() else int(x)


def experience(desc):
    """Smallest stated years-of-experience requirement (degree tracks like 'PhD + 0-2 yrs or
    BS + 6 yrs' resolve to the most lenient path). Returns (years | None, matched phrase)."""
    if not desc:
        return None, ""
    best = None
    for rx in (EXP_A, EXP_B):
        for m in rx.finditer(desc):
            tail = m.group("tail")
            before = desc[max(0, m.start() - 40):m.start()]
            if EXP_NOISE.search(tail[:25]) or EXP_NOISE_BEFORE.search(before):
                continue
            # the experience word must be close: in the tail, or just before ("Experience: 3+ years")
            if not (EXP_WORDS.search(tail[:60]) or re.search(r"experience[^.;\n]{0,30}$", before, re.I)):
                continue
            n = _num(m.group(1))
            if n is None or n > 25:
                continue
            if best is None or n < best[0]:
                start = max(0, m.start() - 30)
                snippet = " ".join(desc[start:m.end() + min(len(tail), 70)].split())
                best = (n, ("…" if start else "") + snippet[:160])
    return best if best else (None, "")


# --- ATS adapters: each yields dicts with title, locations, countries, url, posted ---
def greenhouse(c):
    data = fetch(f"https://boards-api.greenhouse.io/v1/boards/{c['slug']}/jobs?content=true")
    for j in data.get("jobs", []):
        locs = [j.get("location", {}).get("name", "")]
        for m in j.get("metadata") or []:
            if "location" in (m.get("name") or "").lower() and isinstance(m.get("value"), list):
                locs += [str(v) for v in m["value"]]
        yield dict(id=f"gh-{j['id']}", title=j["title"], locations=locs, countries=[],
                   url=j["absolute_url"], posted=iso(j.get("first_published") or j.get("updated_at")),
                   desc=html_text(j.get("content")))


def lever(c):
    for j in fetch(f"https://api.lever.co/v0/postings/{c['slug']}?mode=json"):
        cat = j.get("categories", {})
        locs = cat.get("allLocations") or [cat.get("location", "")]
        yield dict(id=f"lv-{j['id']}", title=j["text"], locations=locs, countries=[j.get("country")],
                   url=j["hostedUrl"], posted=iso(j.get("createdAt")),
                   desc="\n".join([j.get("descriptionPlain") or ""]
                                  + [l.get("text", "") + "\n" + html_text(l.get("content")) for l in j.get("lists") or []]
                                  + [j.get("additionalPlain") or ""]))


def ashby(c):
    data = fetch(f"https://api.ashbyhq.com/posting-api/job-board/{c['slug']}")
    for j in data.get("jobs", []):
        if j.get("isListed") is False:
            continue
        locs = [j.get("location", "")]
        countries = [((j.get("address") or {}).get("postalAddress") or {}).get("addressCountry")]
        for s in j.get("secondaryLocations") or []:
            locs.append(s.get("location", ""))
            countries.append(((s.get("address") or {}).get("postalAddress") or {}).get("addressCountry"))
        yield dict(id=f"ab-{j['id']}", title=j["title"], locations=locs, countries=countries,
                   url=j["jobUrl"], posted=iso(j.get("publishedAt")), desc=j.get("descriptionPlain") or "")


WD_DETAILS = {}  # loaded from WD_CACHE in main()


def _reason(e):
    return f"HTTP {e.code}" if isinstance(e, urllib.error.HTTPError) else str(e) if isinstance(e, TimeoutError) else type(e).__name__


def _why(why):
    return ", ".join(f"{k} x{v}" for k, v in sorted(why.items(), key=lambda kv: -kv[1]))


def workday(c):
    tenant, dc, site = c["slug"].split("/")
    base = f"https://{tenant}.{dc}.myworkdayjobs.com"
    api = f"{base}/wday/cxs/{tenant}/{site}"
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    seen, ok, failed, why = {}, 0, 0, {}
    for q in c.get("queries", WORKDAY_QUERIES):
        dry = 0
        for page in range(WORKDAY_MAX_PAGES):
            try:
                d = fetch(f"{api}/jobs", {"appliedFacets": {}, "limit": 20, "offset": page * 20, "searchText": q})
                ok += 1
            except Exception as e:
                failed += 1
                why[_reason(e)] = why.get(_reason(e), 0) + 1
                break
            posts = d.get("jobPostings") or []
            hits = 0
            for p in posts:
                if "externalPath" in p:
                    seen.setdefault(p["externalPath"], p)
                    hits += keep_title(p.get("title", ""), c)
            dry = 0 if hits else dry + 1
            if len(posts) < 20 or dry >= WORKDAY_DRY_PAGES:
                break
    if not ok:
        raise RuntimeError(f"all {failed} Workday searches failed ({_why(why)})")
    # Only fetch details for titles that pass the filter (details give country + exact date), and only once
    # per posting: later runs reuse the cached details.
    for path, p in seen.items():
        if not keep_title(p.get("title", ""), c):
            continue
        key = f"{tenant}/{site}{path}"
        info = WD_DETAILS.get(key)
        if info is None:
            try:
                raw = fetch(api + path)["jobPostingInfo"]
            except Exception as e:
                failed += 1
                why[_reason(e)] = why.get(_reason(e), 0) + 1
                # Keep the job with listing-page data rather than silently dropping it.
                req = (p.get("bulletFields") or [path])[0]
                yield dict(id=f"wd-{tenant}-{req}", title=p["title"], locations=[p.get("locationsText", "")],
                           countries=[], url=f"{base}/{site}{path}", posted=workday_posted(p.get("postedOn")), desc="")
                continue
            desc = html_text(raw.get("jobDescription"))
            info = dict(
                id=f"wd-{tenant}-{raw.get('jobReqId') or path}", title=raw.get("title", p["title"]),
                locations=[raw.get("location", "")] + list(raw.get("additionalLocations") or []),
                countries=[(raw.get("country") or {}).get("descriptor")],  # primary only; is_us also checks loc text
                url=raw.get("externalUrl") or f"{base}/{site}{path}", posted=raw.get("startDate"),
                exp=list(experience(desc)), ai_hits=len(AI_DESC.findall(desc)) + len(AI_TITLE_CS.findall(desc)))
            WD_DETAILS[key] = info
        info["seen"] = today
        yield dict(info, desc="")
    if failed:
        c["_partial"] = f"partial: {failed} of {ok + failed} Workday requests failed ({_why(why)})"


SITE_PAGES = 5  # result pages per query for the HTML career-site adapters below


def _phenom_ddo(page):
    """Phenom career sites embed their data as `phApp.ddo = {...}` in the page."""
    i = page.find("phApp.ddo")
    return json.JSONDecoder().raw_decode(page[page.index("{", i):])[0] if i >= 0 else {}


def phenom(c):
    """slug: site root including locale, e.g. https://careers.ucb.com/global/en"""
    base = c["slug"].rstrip("/")
    seen = {}
    # The server-rendered page ignores ?keywords= on some sites, so walk the whole board (10 per page).
    for page in range(c.get("max_pages", 80)):
        try:
            res = _phenom_ddo(fetch_html(f"{base}/search-results?from={page * 10}&s=1")).get("eagerLoadRefineSearch", {})
        except Exception:
            break
        for j in res.get("data", {}).get("jobs", []):
            seen.setdefault(j["jobId"], j)
        if (page + 1) * 10 >= res.get("totalHits", 0):
            break
    for jid, j in seen.items():
        if not keep_title(j.get("title", ""), c):
            continue
        try:
            detail = _phenom_ddo(fetch_html(f"{base}/job/{jid}")).get("jobDetail", {}).get("data", {}).get("job", {})
        except Exception:
            detail = {}
        yield dict(id=f"ph-{jid}", title=j["title"], locations=j.get("multi_location") or [j.get("location", "")],
                   countries=[j.get("country")], url=f"{base}/job/{jid}", posted=iso(j.get("postedDate")),
                   desc=html_text(detail.get("description")) or j.get("descriptionTeaser", ""))


def _job_posting_ld(page):
    for m in re.finditer(r'<script[^>]*application/ld\+json[^>]*>(.*?)</script>', page, re.S):
        try:
            d = json.loads(m.group(1))
        except ValueError:
            continue
        for x in d if isinstance(d, list) else [d]:
            if isinstance(x, dict) and x.get("@type") == "JobPosting":
                return x
    return {}


def radancy(c):
    """Radancy (TalentBrew) sites, e.g. jobs.takeda.com. slug: site root."""
    base = c["slug"].rstrip("/")
    seen = {}
    for q in c.get("queries", WORKDAY_QUERIES):
        params = urllib.parse.urlencode({
            "ActiveFacetID": 0, "CurrentPage": 1, "RecordsPerPage": 100, "Keywords": q, "Location": "",
            "SearchResultsModuleName": "Search Results", "SearchFiltersModuleName": "Search Filters",
            "SortCriteria": 0, "SortDirection": 0, "SearchType": 5})
        try:
            res = json.loads(fetch_html(f"{base}/search-jobs/results?{params}",
                                        {"Accept": "application/json", "X-Requested-With": "XMLHttpRequest"}))["results"]
        except Exception:
            continue
        for m in re.finditer(r'<a href="(/job/[^"]+)"[^>]*>\s*<h2 class="title">([^<]+)</h2>(.*?)</a>', res, re.S):
            loc = re.search(r'<span class="location">([^<]+)', m.group(3))
            seen.setdefault(m.group(1), (html.unescape(m.group(2)).strip(), loc.group(1).strip() if loc else ""))
    for path, (title, loc) in seen.items():
        if not keep_title(title, c):
            continue
        try:
            ld = _job_posting_ld(fetch_html(base + path))
        except Exception:
            ld = {}
        places = ld.get("jobLocation") or []
        addrs = [(p.get("address") or {}) for p in (places if isinstance(places, list) else [places])]
        locs = [loc] + [", ".join(filter(None, [a.get("addressLocality"), a.get("addressRegion")])) for a in addrs]
        yield dict(id=f"rd-{path.rstrip('/').rsplit('/', 1)[-1]}", title=title, locations=locs,
                   countries=[a.get("addressCountry") for a in addrs], url=base + path,
                   posted=iso(ld.get("datePosted")), desc=html_text(ld.get("description")))


def successfactors(c):
    """SAP SuccessFactors career sites (".../search/?q="), e.g. jobs.bostonscientific.com. slug: site root."""
    base = c["slug"].rstrip("/")
    seen = {}
    for q in c.get("queries", WORKDAY_QUERIES):
        for page in range(SITE_PAGES):
            try:  # quoted, or "machine learning" also matches "Machine Operator"
                s = fetch_html(f"{base}/search/?" + urllib.parse.urlencode({"q": f'"{q}"', "startrow": page * 25}))
            except Exception:
                break
            for m in re.finditer(r'<a[^>]*?(?:href="(/job/[^"]+)"[^>]*class="jobTitle-link"|class="jobTitle-link"[^>]*href="(/job/[^"]+)")'
                                 r'[^>]*>([^<]+)</a>', s):
                seen.setdefault(m.group(1) or m.group(2), html.unescape(m.group(3)).strip())
            total = re.search(r'Results <b>[^<]*</b> of <b>(\d+)', s)
            if not total or (page + 1) * 25 >= int(total.group(1)):
                break
    for path, title in seen.items():
        if not keep_title(title, c):
            continue
        try:
            d = fetch_html(base + path)
        except Exception:
            continue
        loc = re.search(r'class="jobGeoLocation"[^>]*>([^<]+)', d)
        posted = re.search(r'itemprop="datePosted"[^>]*content="([^"]+)"', d)
        try:
            posted = datetime.strptime(posted.group(1), "%a %b %d %H:%M:%S UTC %Y").strftime("%Y-%m-%d") if posted else None
        except ValueError:
            posted = None
        i = d.find('itemprop="description"')
        yield dict(id=f"sf-{path.rstrip('/').rsplit('/', 1)[-1]}", title=title,
                   locations=[" ".join(loc.group(1).split()) if loc else ""], countries=[], url=base + path,
                   posted=posted, desc=html_text(d[i:i + 15000]) if i >= 0 else "")


BIGTECH_QUERIES = ["health", "medical", "healthcare machine learning", "biology", "life sciences",
                   "drug discovery", "genomics", "clinical", "medical imaging"]
BIGTECH_PAGES = 10


def _slug(t):
    return re.sub(r"[^a-z0-9]+", "-", t.lower()).strip("-")


def google(c):
    """google.com/about/careers: results are embedded in the page as AF_initDataCallback 'ds:1'."""
    base = "https://www.google.com/about/careers/applications/jobs/results/"
    seen = set()
    for q in c.get("queries", BIGTECH_QUERIES):
        dry = 0
        for page in range(1, BIGTECH_PAGES + 1):
            try:
                h = fetch_html(base + "?" + urllib.parse.urlencode({"q": q, "location": "United States", "page": page}))
                i = h.index("AF_initDataCallback({key: 'ds:1'")
                data = json.JSONDecoder().raw_decode(h[h.index("data:", i) + 5:])[0]
            except Exception:
                break
            jobs, total = data[0] or [], data[2] if len(data) > 2 else 0
            hits = 0
            for x in jobs:
                if x[0] in seen or not keep_title(x[1], c):
                    continue
                seen.add(x[0])
                hits += 1
                places = x[9] or []
                text = lambda k: (x[k][1] if len(x) > k and isinstance(x[k], list) and len(x[k]) > 1 else "") or ""
                yield dict(id=f"gg-{x[0]}", title=x[1], locations=[pl[0] for pl in places],
                           countries=[pl[5] for pl in places if len(pl) > 5],
                           url=f"{base}{x[0]}-{_slug(x[1])}",
                           posted=iso(x[12][0] * 1000) if len(x) > 12 and x[12] else None,
                           desc=html_text(text(4) + "\n" + text(19) + "\n" + text(3)))
            dry = 0 if hits else dry + 1
            if page * 20 >= (total or 0) or dry >= 3:
                break


def amazon(c):
    """amazon.jobs public search JSON."""
    seen = set()
    for q in c.get("queries", BIGTECH_QUERIES):
        dry = 0
        for page in range(BIGTECH_PAGES):
            try:
                d = json.loads(fetch_html("https://www.amazon.jobs/en/search.json?" + urllib.parse.urlencode(
                    {"base_query": q, "country": "USA", "result_limit": 100, "offset": page * 100})))
            except Exception:
                break
            jobs = d.get("jobs") or []
            hits = 0
            for j in jobs:
                if j["id_icims"] in seen or not keep_title(j["title"], c):
                    continue
                seen.add(j["id_icims"])
                hits += 1
                try:
                    posted = datetime.strptime(j.get("posted_date", ""), "%B %d, %Y").strftime("%Y-%m-%d")
                except ValueError:
                    posted = None
                yield dict(id=f"az-{j['id_icims']}", title=j["title"],
                           locations=[j.get("normalized_location") or j.get("location", "")],
                           countries=[j.get("country_code")], url="https://www.amazon.jobs" + j["job_path"], posted=posted,
                           desc="\n".join(filter(None, [j.get("basic_qualifications"), j.get("description")])))
            dry = 0 if hits else dry + 1
            if len(jobs) < 100 or dry >= 3:
                break


def apple(c):
    """jobs.apple.com: results are double-encoded JSON in __staticRouterHydrationData. Its keyword ranking is weak,
    so we narrow by team (slug "team=...") and walk the pages."""
    seen = set()
    for q in c.get("queries", ["health", "medical", "biology"]):
        for page in range(1, c.get("max_pages", 20) + 1):
            try:
                h = fetch_html("https://jobs.apple.com/en-us/search?" + urllib.parse.urlencode(
                    {"search": q, "location": "united-states-USA", "team": c["slug"], "page": page}))
                k = h.index('__staticRouterHydrationData = JSON.parse(') + len('__staticRouterHydrationData = JSON.parse(')
                d = json.loads(json.JSONDecoder().raw_decode(h[k:])[0])["loaderData"]["search"]
            except Exception:
                break
            for r in d.get("searchResults") or []:
                if r["positionId"] in seen or not keep_title(r["postingTitle"], c):
                    continue
                seen.add(r["positionId"])
                locs = r.get("locations") or []
                yield dict(id=f"ap-{r['positionId']}", title=r["postingTitle"],
                           locations=[", ".join(filter(None, [l.get("city"), l.get("stateProvince")])) or l.get("countryName", "")
                                      for l in locs],
                           countries=[l.get("countryName") for l in locs],
                           url=f"https://jobs.apple.com/en-us/details/{r['positionId']}/{r.get('transformedPostingTitle', '')}",
                           posted=iso(r.get("postDateInGMT")), desc=r.get("jobSummary", ""))
            if page * 20 >= (d.get("totalRecords") or 0):
                break


ADAPTERS = {"greenhouse": greenhouse, "lever": lever, "ashby": ashby, "workday": workday,
            "phenom": phenom, "radancy": radancy, "successfactors": successfactors,
            "google": google, "amazon": amazon, "apple": apple}


def keep_title(title, c):
    if EXCLUDE_TITLE.search(title):
        return False
    # Hospitals post many generic "AI" IT/admin roles; "title_require" narrows them to research/imaging work.
    if c.get("title_require") and not re.search(c["title_require"], title, re.I):
        return False
    if not (AI_TITLE.search(title) or AI_TITLE_CS.search(title) or POSTDOC_TITLE.search(title)
            or (IMAGING_WORD.search(title) and IMAGING_COMPUTE.search(title))
            or (c.get("ai_company") and (TECH_TITLE.search(title) or (
                c.get("title_must_match_domain") == "strict" and TECH_TITLE_BROAD.search(title))))):
        return False
    domain = c.get("title_must_match_domain")
    if domain and not (HEALTH_BIO_TITLE if domain == "strict" else DOMAIN_TITLE).search(title):
        return False
    if domain == "strict" and NOT_HEALTH_TITLE.search(title):
        return False
    return True


DEFERRED = "deferred"


def company_key(c):
    return f"{c['name']}|{c['slug']}"


def to_record(c, j):
    """Apply the title, postdoc, US-location and experience rules to one raw job; None if it doesn't qualify."""
    title = re.sub(r"^Job Posting Title\s*", "", " ".join(j["title"].split()))  # Workday template leak
    if not keep_title(title, c):
        return None
    if POSTDOC_TITLE.search(title) and not (AI_TITLE.search(title) or AI_TITLE_CS.search(title)
                                             or (IMAGING_WORD.search(title) and IMAGING_COMPUTE.search(title))):
        desc = j.get("desc", "")
        hits = j["ai_hits"] if "ai_hits" in j else len(AI_DESC.findall(desc)) + len(AI_TITLE_CS.findall(desc))
        if hits < AI_DESC_MIN_HITS:
            return None
    locs = [l for l in j["locations"] if l]
    if not is_us(locs, j["countries"], c.get("us_default", False)):
        return None
    tags = []
    if IMAGING_TITLE.search(title) or "Imaging" in c["domain"] or "Pathology" in c["domain"]:
        tags.append("Imaging")
    if INTERN_TITLE.search(title):
        tags.append("Intern")
    if POSTDOC_TITLE.search(title):
        tags.append("Postdoc")
    if any(re.search(r"remote", l, re.I) for l in locs):
        tags.append("Remote")
    exp_years, exp_text = j["exp"] if "exp" in j else experience(j.get("desc", ""))
    rec = dict(id=j["id"], title=title, company=c["name"], domain=c["domain"],
               location=" · ".join(dict.fromkeys(locs)) or "United States",
               url=j["url"], posted=j["posted"], tags=tags,
               exp_years=exp_years, exp_text=exp_text)
    if exp_years is None and j.get("exp_est"):
        add_estimate(rec, j["exp_est"])
    return rec


def add_estimate(rec, level):
    """Fall back to the job feed's AI estimate ("0-2", "2-5", "5-10", "10+") when the posting states no years
    we can read. The page shows it as an estimate, never as a stated requirement."""
    m = re.match(r"(\d+)\s*(?:-\s*(\d+)|\+)", level or "")
    if not m:
        return
    rec["exp_years"] = int(m.group(1))
    rec["exp_range"] = f"{m.group(1)}–{m.group(2)}" if m.group(2) else f"{m.group(1)}+"
    rec["exp_est"] = True
    rec["exp_text"] = (f"Estimated by the job feed: {rec['exp_range']} years. "
                       "The posting doesn't state years of experience in a sentence we could read.")


def scrape_company(c):
    out = []
    _local.deadline = time.monotonic() + COMPANY_MINUTES * 60
    _local.requests = 0
    try:
        for j in ADAPTERS[c["ats"]](c):
            rec = to_record(c, j)
            if rec:
                out.append(rec)
        return c["name"], out, c.get("_partial")
    except Deadline:
        if not _local.requests:
            return c["name"], out, DEFERRED  # no request got through: not an error, it goes first next run
        return c["name"], out, f"ran out of time after {len(out)} jobs"
    except Exception as e:
        return c["name"], out, f"{type(e).__name__}: {e}"


# --- Apify: Fantastic.jobs career-site feed -------------------------------------
# Workday blocks this scraper's requests from GitHub, so for companies with "domains" in companies.json the
# jobs come from the Fantastic.jobs "Career Site Job Listing API" Actor on Apify instead (it collects postings
# from company career sites, Workday and Phenom included). Billing is per job returned ($0.012 on Apify's
# free plan, plus $0.01 per run), so each run asks only for new postings, filtered to AI/imaging titles and
# research/tech job categories, with a hard cap. Needs the APIFY_TOKEN environment variable (a GitHub secret);
# without it these companies fall back to direct Workday scraping.
APIFY_RUN = "https://api.apify.com/v2/acts/fantastic-jobs~career-site-job-listing-api/run-sync-get-dataset-items"
APIFY_STATE = ROOT / "data" / "apify_state.json"
APIFY_DAILY_LIMIT = int(os.environ.get("APIFY_LIMIT", "80"))
APIFY_QUIET_DAYS = 14  # a company with no feed results this long is listed on the manual-check page
APIFY_BACKFILL_LIMIT = 150
# The feed only reports new postings, so a job stays listed while it was posted within APIFY_KEEP_DAYS or first
# seen here within APIFY_KEEP_SEEN_DAYS (a long-open job found by a backfill would otherwise vanish at once).
APIFY_KEEP_DAYS = 90
APIFY_KEEP_SEEN_DAYS = 60
APIFY_TITLES = ["Machine Learning", "Deep Learning", "Artificial Intelligence", "AI", "Computer Vision",
                "Data Scientist", "Data Science", "Computational", "Bioinformatic:*", "Algorithm:*", "Imaging",
                "Image:*", "Pathology", "Radiology", "Postdoc:*", "Postdoctoral", "Generative", "LLM:*",
                "Foundation Model:*", "Microscopy", "Ultrasound", "MRI", "Reconstruction"]
APIFY_IMAGING_TITLES = ["Imaging", "Image:*", "Computer Vision", "Pathology", "Radiology", "Microscopy",
                        "Ultrasound", "MRI", "Reconstruction", "Foundation AI"]
APIFY_EXCLUDE_TITLES = ["Sales", "Service", "Technologist", "Technician", "Account:*", "Field", "Marketing",
                        "Installation:*", "Project Manager", "Counsel", "Recruit:*"]
APIFY_CATEGORIES = ["Science & Research", "Technology", "Engineering", "Software", "Data & Analytics"]
APIFY_HEALTH_TITLES = ["Health:*", "Healthcare", "Medical", "Clinical", "Biology", "Biomedical", "Life Science:*", "Drug",
                       "Protein:*", "Genomic:*", "Pathology", "Radiology", "BioNeMo", "Clara"]
APIFY_HEALTH_LIMIT = 30


def _apify_call(token, inp):
    """One Actor run. No automatic retries: every run is billed, so a failure is reported, not repeated."""
    req = urllib.request.Request(f"{APIFY_RUN}?timeout=540", data=json.dumps(inp).encode(),
                                 headers={"Content-Type": "application/json", "Authorization": f"Bearer {token}"})
    with urllib.request.urlopen(req, timeout=600) as r:
        items = json.load(r)
    if not isinstance(items, list):
        raise RuntimeError(f"unexpected Apify response: {str(items)[:200]}")
    return items


def apify_jobs(companies, token, state, today, backfill=None):
    """Returns ({company name: [records]}, error or None). Updates `state` on success.
    backfill: a time range ("7d", "6m") to re-fetch AI/imaging postings once, e.g. to refill descriptions;
    it leaves the daily schedule alone."""
    order = {id(c): i for i, c in enumerate(companies)}
    by_domain = {}
    for c in companies:
        for d in c["domains"]:
            by_domain.setdefault(d.lower(), c)
    # Big tech ("feed_query": "health") posts hundreds of AI jobs, almost none in health, and every job returned
    # is billed: search them by health/life-science titles instead, in a separate smaller run.
    health = {d for d, c in by_domain.items() if c.get("feed_query") == "health"}
    main_doms = sorted(set(by_domain) - health)
    common = {"locationSearch": ["United States"], "titleExclusionSearch": APIFY_EXCLUDE_TITLES,
              "aiTaxonomiesPrimaryFilter": APIFY_CATEGORIES, "descriptionType": "text"}
    last = state.get("last_run")
    gap = (datetime.strptime(today, "%Y-%m-%d") - datetime.strptime(last, "%Y-%m-%d")).days if last else 99
    tr = backfill or ("24h" if gap <= 1 else "7d")
    big = int(os.environ.get("APIFY_LIMIT", "250")) if backfill else None
    runs = []  # (kind, input)
    if main_doms:
        runs.append(("main", dict(common, domainFilter=main_doms, titleSearch=APIFY_TITLES, timeRange=tr,
                                  limit=big or APIFY_DAILY_LIMIT)))
    if health:
        runs.append(("health", dict(common, domainFilter=sorted(health), titleSearch=APIFY_HEALTH_TITLES, timeRange=tr,
                                    limit=big or APIFY_HEALTH_LIMIT)))
    if not backfill and main_doms and not state.get("imaging_backfill") and os.environ.get("APIFY_BACKFILL", "1") == "1":
        runs.append(("imaging", dict(common, domainFilter=main_doms, titleSearch=APIFY_IMAGING_TITLES, timeRange="6m",
                                     limit=APIFY_BACKFILL_LIMIT)))
    out, seen, err = {}, {}, None
    for kind, inp in runs:
        try:
            items = _apify_call(token, inp)
        except Exception as e:
            err = f"Apify run failed: {type(e).__name__}: {e}"
            break
        print(f"Apify {kind} run {inp['timeRange']}: {len(items)} jobs (cap {inp['limit']})", file=sys.stderr)
        if kind == "imaging":
            state["imaging_backfill"] = today
        elif not backfill and len(items) >= inp["limit"]:  # some postings were cut off: raise the cap if this recurs
            print(f"WARNING: Apify {kind} run hit its cap", file=sys.stderr)
            state["cap_hits"] = (state.get("cap_hits", []) + [today])[-30:]
        state.setdefault("tracking_since", today)
        seen_domains = state.setdefault("domain_seen", {})
        for it in items:
            dom = (it.get("domain_derived") or "").lower()
            c = by_domain.get(dom)
            if not c:
                continue
            seen_domains[dom] = today
            j = dict(id=f"fj-{it['id']}", title=it.get("title") or "", url=it.get("url") or "",
                     locations=it.get("locations_derived") or [], countries=it.get("countries_derived") or [],
                     posted=(it.get("date_posted") or "")[:10] or None, desc=it.get("description_text") or "",
                     exp_est=it.get("ai_experience_level"))
            rec = to_record(c, j)
            if not rec:
                continue
            # The same posting often appears twice (Workday board and the company's Phenom site, or under both
            # gene.com and roche.com): keep one, preferring the Workday copy, then the company listed first.
            key = (c.get("dedupe_group") or c["name"], norm_title(rec["title"]), req_id(rec["url"]))
            rank = (it.get("source") != "workday", order[id(c)])
            if key in seen and seen[key][1] <= rank:
                continue
            seen[key] = (rec, rank)
    for rec, _ in seen.values():
        out.setdefault(rec["company"], []).append(rec)
    if err is None and not backfill:
        state["last_run"] = today
    return out, err


def norm_title(t):
    return re.sub(r"[^a-z0-9]+", " ", t.lower()).strip()


# Requisition number in a posting URL: Workday "..._4965295-2" / "..._R-113768" / "..._202612-131352-1", Phenom
# ".../job/202610-127660/..." or ".../job/R4047419/...". The same number appears in a company's Workday and Phenom
# copies of one posting, while two openings that merely share a title have different numbers.
_REQ = re.compile(r"(R-?\d{4,}|\d{6}-\d{6}|\d{5,})", re.I)


def req_id(url):
    m = _REQ.findall(url or "")
    return m[-1].upper().replace("R-", "R") if m else None


def job_key(job, group):
    """Stable key for a posting across reposts: company (or dedupe group) + requisition number, else the job id."""
    r = req_id(job["url"])
    return f"{group.get(job['company'], job['company'])}|{r}" if r else job["id"]


def apply_req_history(jobs, hist, group, today):
    """Tag reposts and keep each requisition's original first-seen date. Updates hist in place."""
    for j in jobs:
        key = job_key(j, group)
        j["key"] = key
        if "|" not in key:
            continue
        h = hist.get(key)
        if h:
            first_posted = h.get("first_posted")
            # Old Workday records (wd-) are no longer refreshed and their dates were sometimes estimated from
            # "Posted 30+ Days Ago", so they can't show a repost.
            if not j["id"].startswith("wd-") and j.get("posted") and first_posted and (
                    datetime.strptime(j["posted"], "%Y-%m-%d") - datetime.strptime(first_posted, "%Y-%m-%d")).days >= REPOST_DAYS:
                j["reposted_from"] = h["first_seen"]
            j["first_seen"] = min(j["first_seen"], h["first_seen"])
        else:
            h = hist[key] = {"first_seen": j["first_seen"], "first_posted": j.get("posted")}
        if j.get("posted"):
            h["first_posted"] = min(filter(None, [h.get("first_posted"), j["posted"]]))
            h["last_posted"] = max(filter(None, [h.get("last_posted"), j["posted"]]))
        h["first_seen"] = min(h["first_seen"], j["first_seen"])
        h["last_seen"] = today
        h["title"] = j["title"]


def same_posting(a, b):
    """Same company group and title, and the requisition numbers agree (or one is unknown)."""
    ra, rb = req_id(a["url"]), req_id(b["url"])
    return ra is None or rb is None or ra == rb


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--only", nargs="+", metavar="COMPANY", help="scrape just these companies (for testing)")
    ap.add_argument("--out", type=Path, default=OUT, help="where to write jobs.json")
    ap.add_argument("--feed-backfill", metavar="RANGE", help="one-off: re-fetch the Apify feed for this time range "
                    "(e.g. 7d) and merge it in, keeping every other company's jobs as they are")
    args = ap.parse_args()

    companies = json.loads(COMPANIES.read_text())["companies"]
    if args.only:
        companies = [c for c in companies if c["name"] in args.only]
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    prev_jobs = []
    if OUT.exists():
        try:
            prev = json.loads(OUT.read_text())
            prev_jobs = prev.get("jobs", [])
            for j in prev_jobs:  # files written before last_seen existed
                j.setdefault("last_seen", prev.get("updated", today)[:10])
        except Exception:
            pass
    previous = {j["id"]: j for j in prev_jobs}
    if WD_CACHE.exists():
        try:
            WD_DETAILS.update(json.loads(WD_CACHE.read_text()))
        except Exception:
            pass

    state = {}
    if STATE.exists():
        try:
            state = json.loads(STATE.read_text())
        except Exception:
            pass

    # Companies with "domains" come from the Apify feed when a token is set (see apify_jobs).
    token = os.environ.get("APIFY_TOKEN", "").strip()
    feed = [c for c in companies if c.get("domains")] if token else []
    feed_ids = {id(c) for c in feed}
    apify_state = {}
    if APIFY_STATE.exists():
        try:
            apify_state = json.loads(APIFY_STATE.read_text())
        except Exception:
            pass

    jobs, errors, deferred = [], {}, set()

    def collect(c, result):
        name, found, err = result
        print(f"{name:32s} {len(found):4d}" + (f"  {err.upper() if err == DEFERRED else 'ERROR ' + err}" if err else ""),
              file=sys.stderr)
        if err == DEFERRED:
            deferred.add(name)
        elif err and not err.startswith("partial"):
            errors[name] = err
        else:
            if err:
                errors[name] = err
            state[company_key(c)] = today
        jobs.extend(found)

    # Workday companies share one slow gate, so run them two at a time, least recently scraped first,
    # alongside the other sites.
    direct = [c for c in companies if id(c) not in feed_ids and c["ats"] != "feed"]  # "feed": Apify only
    if args.feed_backfill:
        if not feed:
            sys.exit("--feed-backfill needs APIFY_TOKEN")
        direct = []
    wd = sorted((c for c in direct if c["ats"] == "workday"), key=lambda c: state.get(company_key(c), ""))
    rest = [c for c in direct if c["ats"] != "workday"]
    feed_jobs = []
    with cf.ThreadPoolExecutor(12) as ex_rest, cf.ThreadPoolExecutor(2) as ex_wd:
        feed_fut = ex_rest.submit(apify_jobs, feed, token, apify_state, today, args.feed_backfill) if feed else None
        futs = [(c, ex_rest.submit(scrape_company, c)) for c in rest] + [(c, ex_wd.submit(scrape_company, c)) for c in wd]
        for c, f in futs:
            collect(c, f.result())
        if feed_fut:
            by_co, err = feed_fut.result()
            for c in feed:
                if c["name"] in by_co:  # companies listed twice (Lilly, Agilent) share one domain
                    print(f"{c['name']:32s} {len(by_co[c['name']]):4d}  (Apify)", file=sys.stderr)
                    feed_jobs += by_co.pop(c["name"])
                if err:
                    errors[c["name"]] = err

    uniq = {}
    for j in jobs:
        j["first_seen"] = (previous.get(j["id"]) or {}).get("first_seen") or today
        j["last_seen"] = today
        uniq[j["id"]] = j
    # A company that was unreachable (or only partly reachable) today keeps its recently seen jobs,
    # so one bad run doesn't wipe it from the site.
    cutoff = datetime.fromtimestamp(time.time() - CARRY_DAYS * 86400, tz=timezone.utc).strftime("%Y-%m-%d")
    feed_names = {c["name"] for c in feed}
    carried = 0
    for j in prev_jobs:
        if j["company"] in feed_names:
            continue  # handled below
        if args.feed_backfill and j["id"] not in uniq:  # backfill touches feed companies only
            uniq[j["id"]] = j
            continue
        if (j["company"] in errors or j["company"] in deferred) and j["id"] not in uniq and j["last_seen"] >= cutoff:
            uniq[j["id"]] = j
            carried += 1

    # Apify feed companies: the feed only reports new postings, so earlier jobs (including ones scraped from
    # Workday before) stay for APIFY_KEEP_DAYS after they were posted. A new feed job that matches an earlier
    # listing by title replaces it but keeps its first_seen date.
    group = {c["name"]: c.get("dedupe_group") or c["name"] for c in companies}
    prev_by_title = {}
    for j in prev_jobs:
        if j["company"] in feed_names:
            prev_by_title.setdefault((group.get(j["company"], j["company"]), norm_title(j["title"])), []).append(j)
    replaced = set()
    for j in feed_jobs:
        olds = [o for o in prev_by_title.get((group[j["company"]], norm_title(j["title"])), []) if same_posting(o, j)]
        j["first_seen"] = min([o["first_seen"] for o in olds] + [(previous.get(j["id"]) or {}).get("first_seen") or today])
        j["last_seen"] = today
        replaced |= {o["id"] for o in olds}
        uniq[j["id"]] = j
    keep_after = datetime.fromtimestamp(time.time() - APIFY_KEEP_DAYS * 86400, tz=timezone.utc).strftime("%Y-%m-%d")
    seen_after = datetime.fromtimestamp(time.time() - APIFY_KEEP_SEEN_DAYS * 86400, tz=timezone.utc).strftime("%Y-%m-%d")
    for j in prev_jobs:
        if (j["company"] in feed_names and j["id"] not in uniq and j["id"] not in replaced
                and ((j["posted"] or j["first_seen"]) >= keep_after or j["first_seen"] >= seen_after)):
            uniq[j["id"]] = j
            carried += 1
    # Companies in one dedupe group (Genentech/Roche) list the same posting once: keep the copy seen first.
    best = {}
    for j in sorted(uniq.values(), key=lambda j: (j["first_seen"], j["id"])):
        g = group.get(j["company"], j["company"])
        if g == j["company"]:
            continue
        k = (g, norm_title(j["title"]))
        if any(same_posting(b, j) for b in best.get(k, [])):
            del uniq[j["id"]]
        else:
            best.setdefault(k, []).append(j)
    jobs = sorted(uniq.values(), key=lambda j: (j["posted"] or j["first_seen"], j["first_seen"]), reverse=True)
    req_hist = {}
    if REQ_HISTORY.exists():
        try:
            req_hist = json.loads(REQ_HISTORY.read_text())
        except Exception:
            pass
    apply_req_history(jobs, req_hist, group, today)

    # Coverage report for the manual-check page: feed companies with no results lately (maybe a wrong domain,
    # or just no AI openings), and days the daily run hit its cap.
    feed_report = None
    if feed:
        quiet_cut = datetime.fromtimestamp(time.time() - APIFY_QUIET_DAYS * 86400, tz=timezone.utc).strftime("%Y-%m-%d")
        seen_d, quiet, names = apify_state.get("domain_seen", {}), [], set()
        for c in feed:
            if c["name"] in names:
                continue
            names.add(c["name"])
            last = max((seen_d.get(d.lower(), "") for d in c["domains"]), default="")
            if last < quiet_cut:
                if c.get("careers"):
                    url = c["careers"]
                elif c["ats"] == "workday":
                    t, dc, site = c["slug"].split("/")
                    url = f"https://{t}.{dc}.myworkdayjobs.com/{site}"
                else:
                    url = ""
                quiet.append(dict(company=c["name"], sector=c["domain"], careers=url, last=last or None))
        since = apify_state.get("tracking_since")
        feed_report = dict(since=since, ready=bool(since and since <= quiet_cut), quiet=quiet,
                           cap_hits=[d for d in apify_state.get("cap_hits", []) if d >= quiet_cut])

    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps({
        "updated": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%MZ"),
        "count": len(jobs),
        "companies": sorted({c["name"] for c in companies}),
        "errors": errors,
        "feed": feed_report,
        "jobs": jobs,
    }, indent=1, ensure_ascii=False))
    print(f"\nWrote {len(jobs)} jobs ({carried} kept from earlier runs) to {args.out}; "
          f"{len(deferred)} Workday companies deferred to the next run", file=sys.stderr)
    if not args.only:
        STATE.parent.mkdir(parents=True, exist_ok=True)
        STATE.write_text(json.dumps(dict(sorted(state.items())), indent=0))
        if feed:
            APIFY_STATE.write_text(json.dumps(apify_state, indent=1))
        REQ_HISTORY.write_text(json.dumps(dict(sorted(req_hist.items())), indent=0, ensure_ascii=False))

    # Forget cached Workday postings that haven't shown up in a month (closed or renamed).
    month_ago = datetime.fromtimestamp(time.time() - 30 * 86400, tz=timezone.utc).strftime("%Y-%m-%d")
    WD_CACHE.parent.mkdir(parents=True, exist_ok=True)
    WD_CACHE.write_text(json.dumps({k: v for k, v in sorted(WD_DETAILS.items()) if v.get("seen", today) >= month_ago},
                                   indent=0, ensure_ascii=False))


if __name__ == "__main__":
    main()

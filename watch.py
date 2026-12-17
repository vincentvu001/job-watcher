#!/usr/bin/env python3
"""
Job watcher.

Checks each company's job board, finds postings it hasn't seen before,
keeps the ones that match your title and location filters, and pushes each
one to your phone through ntfy. Tapping the notification opens the posting.

Usage:
  python watch.py            normal run (alerts + saves state)
  python watch.py --test     check every board, print what it sees, no alerts, no state change
  python watch.py --only NVIDIA --test
"""
from __future__ import annotations

import argparse
import datetime as dt
import html
import json
import os
import re
import sys
import time
import traceback
import unicodedata
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.parse import quote

import requests
import yaml

ROOT = Path(__file__).resolve().parent
CONFIG_PATH = ROOT / "config.yaml"
STATE_PATH = ROOT / "state" / "seen.json"

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")
TIMEOUT = 25
KEEP_SEEN_DAYS = 180          # forget IDs older than this
FAILS_BEFORE_WARNING = 3      # consecutive failed runs before a "can't reach" alert


# --------------------------------------------------------------------------
# Helpers
# --------------------------------------------------------------------------
def new_session() -> requests.Session:
    s = requests.Session()
    s.headers.update({"User-Agent": UA, "Accept-Language": "en-US,en;q=0.9"})
    return s


def job(id_, title, location, url) -> dict:
    return {
        "id": str(id_),
        "title": " ".join(str(title or "").split()),
        "location": " ".join(str(location or "").split()),
        "url": url,
    }


def get_json(s, url, **kw):
    r = s.get(url, timeout=TIMEOUT, **kw)
    r.raise_for_status()
    return r.json()


def slugify(text: str) -> str:
    return re.sub(r"[^A-Za-z0-9]+", "-", text).strip("-")


class SkipSource(Exception):
    """A source that is deliberately switched off (not an error)."""


# --------------------------------------------------------------------------
# Job-board fetchers. Each returns a list of job dicts.
# --------------------------------------------------------------------------
def fetch_greenhouse(c, terms):
    s = new_session()
    data = get_json(s, f"https://boards-api.greenhouse.io/v1/boards/{c['board']}/jobs")
    return [job(j["id"], j["title"], (j.get("location") or {}).get("name"), j["absolute_url"])
            for j in data.get("jobs", [])]


def fetch_lever(c, terms):
    s = new_session()
    data = get_json(s, f"https://api.lever.co/v0/postings/{c['board']}?mode=json")
    out = []
    for j in data:
        cat = j.get("categories") or {}
        locs = [cat.get("location") or ""] + list(cat.get("allLocations") or [])
        out.append(job(j["id"], j["text"], " / ".join(dict.fromkeys(l for l in locs if l)), j["hostedUrl"]))
    return out


def fetch_ashby(c, terms):
    s = new_session()
    data = get_json(s, f"https://api.ashbyhq.com/posting-api/job-board/{c['board']}")
    out = []
    for j in data.get("jobs", []):
        locs = [j.get("location") or ""]
        for sl in j.get("secondaryLocations") or []:
            locs.append(sl.get("location") if isinstance(sl, dict) else str(sl))
        if j.get("isRemote"):
            locs.append("Remote")
        out.append(job(j["id"], j["title"], " / ".join(l for l in locs if l), j["jobUrl"]))
    return out


def post_with_retry(s, url, tries=3, **kw):
    """POST that waits and retries briefly when a site answers 429 Too Many Requests."""
    for attempt in range(tries):
        r = s.post(url, timeout=TIMEOUT, **kw)
        if r.status_code != 429 or attempt == tries - 1:
            r.raise_for_status()
            return r
        wait = r.headers.get("Retry-After")
        time.sleep(min(float(wait), 10) if wait and wait.isdigit() else 3 * (attempt + 1))
    return r


def fetch_workday(c, terms, pages=3):
    """Workday lists newest postings first when no search text is given."""
    s = new_session()
    host, tenant, site = c["host"], c["tenant"], c["site"]
    # Load the careers page first, like a browser, to pick up Workday's session cookies.
    s.get(f"https://{host}/{site}", timeout=TIMEOUT)
    headers = {"Accept": "application/json", "Content-Type": "application/json",
               "Origin": f"https://{host}", "Referer": f"https://{host}/{site}"}
    csrf = s.cookies.get("CALYPSO_CSRF_TOKEN")
    if csrf:
        headers["X-CALYPSO-CSRF-TOKEN"] = csrf
    api = f"https://{host}/wday/cxs/{tenant}/{site}/jobs"
    out = []
    for page in range(pages):
        r = post_with_retry(s, api, headers=headers,
                            json={"appliedFacets": {}, "limit": 20, "offset": page * 20, "searchText": ""})
        posts = r.json().get("jobPostings") or []
        for p in posts:
            path = p.get("externalPath") or ""
            # The URL path carries the primary location (e.g. /job/US-CA-Santa-Clara/...),
            # which helps when locationsText just says "2 Locations".
            loc = f"{p.get('locationsText', '')} {path.split('/')[2] if path.count('/') >= 2 else ''}"
            out.append(job(path, p.get("title"), loc, f"https://{host}/en-US/{site}{path}"))
        if len(posts) < 20:
            break
        time.sleep(1)
    return out


def fetch_eightfold(c, terms, per_term_pages=3):
    s = new_session()
    host, domain = c["host"], c["domain"]
    s.get(f"https://{host}/careers", timeout=TIMEOUT)  # picks up session cookies
    out = []
    for term in terms:
        for start in range(0, per_term_pages * 10, 10):
            url = (f"https://{host}/api/pcsx/search?domain={domain}&query={quote(term)}"
                   f"&location={quote(c.get('location', ''))}&start={start}&sort_by=timestamp")
            data = get_json(s, url, headers={"Accept": "application/json"})
            positions = (data.get("data") or {}).get("positions") or []
            for p in positions:
                out.append(job(p["id"], p.get("name"), " / ".join(p.get("locations") or []),
                               f"https://{host}{p.get('positionUrl') or '/careers/job/' + str(p['id'])}"))
            if len(positions) < 10:
                break
    return out


def fetch_jibe(c, terms):
    s = new_session()
    host = c["host"]
    data = get_json(s, f"https://{host}/api/jobs?page=1&limit=100&sortBy=posted_date&descending=true&internal=false",
                    headers={"Accept": "application/json"})
    out = []
    for item in data.get("jobs", []):
        d = item.get("data") or {}
        loc = d.get("full_location") or ", ".join(x for x in [d.get("city"), d.get("state"), d.get("country")] if x)
        out.append(job(d.get("req_id") or d.get("slug"), d.get("title"), loc,
                       f"https://{host}/careers-home/jobs/{d.get('slug') or d.get('req_id')}?lang=en-us"))
    return out


def fetch_oracle(c, terms, pages=4):
    s = new_session()
    host, site, public = c["host"], c["site"], c.get("public_host", c["host"])
    out = []
    for page in range(pages):
        url = (f"https://{host}/hcmRestApi/resources/latest/recruitingCEJobRequisitions?onlyData=true"
               f"&expand=requisitionList.secondaryLocations"
               f"&finder=findReqs;siteNumber={site},limit=25,offset={page * 25},sortBy=POSTING_DATES_DESC")
        data = get_json(s, url, headers={"Accept": "application/json"})
        reqs = ((data.get("items") or [{}])[0]).get("requisitionList") or []
        for x in reqs:
            locs = [x.get("PrimaryLocation") or ""]
            for sl in x.get("secondaryLocations") or []:
                locs.append(sl.get("Name") or sl.get("LocationName") or "")
            out.append(job(x["Id"], x.get("Title"), " / ".join(l for l in locs if l),
                           f"https://{public}/en/sites/{site}/job/{x['Id']}"))
        if len(reqs) < 25:
            break
    return out


def fetch_brassring(c, terms, pages=2):
    s = new_session()
    out = []
    for site in c["sites"]:
        home = f"https://sjobs.brassring.com/TGNewUI/Search/Home/Home?partnerid={c['partner']}&siteid={site}"
        page_html = s.get(home, timeout=TIMEOUT).text
        m = re.search(r'name="__RequestVerificationToken"[^>]*value="([^"]+)"', page_html) or \
            re.search(r'value="([^"]+)"[^>]*name="__RequestVerificationToken"', page_html)
        if not m:
            raise RuntimeError(f"BrassRing token not found (site {site})")
        token = m.group(1)
        for term in terms:
            for page in range(1, pages + 1):
                body = {"partnerId": c["partner"], "siteId": site, "keyword": term, "location": "",
                        "keywordCustomSolrFields": "JobTitle,FORMTEXT2", "locationCustomSolrFields": "",
                        "linkId": "", "Latitude": 0, "Longitude": 0,
                        "facetfilterfields": {"Facet": []}, "powersearchoptions": {"PowerSearchOption": []},
                        "SortType": "LastUpdated", "pageNumber": page, "encryptedSessionValue": None}
                r = s.post("https://sjobs.brassring.com/TgNewUI/Search/Ajax/MatchedJobs", json=body,
                           headers={"RFT": token, "Accept": "application/json"}, timeout=TIMEOUT)
                r.raise_for_status()
                jobs = ((r.json().get("Jobs") or {}).get("Job")) or []
                for jb in jobs:
                    q = {x.get("QuestionName"): x.get("Value") for x in jb.get("Questions") or []}
                    loc = ", ".join(str(v).strip() for v in [q.get("formtext5"), q.get("formtext4")] if v)
                    out.append(job(q.get("reqid") or q.get("autoreq"), q.get("jobtitle"), loc, jb.get("Link")))
                if len(jobs) == 0:
                    break
    return out


def fetch_phenom(c, terms, size=50):
    s = new_session()
    host = c["host"]
    s.get(f"https://{host}/global/en/search-results", timeout=TIMEOUT)  # session cookies
    out = []
    for selected in c["searches"]:
        for page in range(int(c.get("pages", 2))):
            body = {"lang": "en_global", "deviceType": "desktop", "country": "global",
                    "pageName": "search-results", "ddoKey": "refineSearch", "sortBy": "Most recent",
                    "subsearch": "", "from": page * size, "jobs": True, "counts": False, "all_fields": [],
                    "size": size, "clearAll": False, "jdsource": "facets", "isSliderEnable": False,
                    "pageId": "page15", "siteType": "external", "keywords": "", "global": True,
                    "selected_fields": selected, "locationData": {}}
            r = s.post(f"https://{host}/widgets", json=body, headers={"Accept": "application/json"},
                       timeout=TIMEOUT)
            r.raise_for_status()
            jobs = ((r.json().get("refineSearch") or {}).get("data") or {}).get("jobs") or []
            for j in jobs:
                loc = j.get("cityStateCountry") or j.get("location") or j.get("cityState") or ""
                out.append(job(j["jobId"], j.get("title"), loc,
                               f"https://{host}/global/en/job/{j['jobId']}/{slugify(j.get('title') or '')}"))
            if len(jobs) < size:
                break
    return out


def fetch_pinpoint(c, terms):
    s = new_session()
    data = get_json(s, f"https://{c['board']}.pinpointhq.com/postings.json", headers={"Accept": "application/json"})
    return [job(j["id"], j.get("title"), (j.get("location") or {}).get("name"), j.get("url"))
            for j in data.get("data", [])]


def fetch_snap(c, terms):
    s = new_session()
    data = get_json(s, "https://careers.snap.com/api/jobs", headers={"Accept": "application/json"})
    out = []
    for item in data.get("body", []):
        j = item.get("_source") or {}
        locs = [o.get("location", "") for o in j.get("offices") or []] or [j.get("primary_location", "")]
        out.append(job(j.get("id") or item.get("_id"), j.get("title"), " / ".join(l for l in locs if l),
                       j.get("absolute_url")))
    return out


def fetch_usajobs(c, terms):
    """Official USAJOBS API. Needs a free key: https://developer.usajobs.gov/apirequest/"""
    key, email = os.environ.get("USAJOBS_API_KEY", ""), os.environ.get("USAJOBS_EMAIL", "")
    if not key or not email:
        raise SkipSource("skipped: add USAJOBS_API_KEY and USAJOBS_EMAIL secrets to turn on")
    s = new_session()
    s.headers.update({"Host": "data.usajobs.gov", "User-Agent": email, "Authorization-Key": key})
    out = []
    for term in c.get("keywords") or terms:
        url = (f"https://data.usajobs.gov/api/search?Keyword={quote(term)}"
               f"&LocationName={quote(c.get('location', 'California'))}&DatePosted=3&ResultsPerPage=250")
        data = get_json(s, url)
        for item in (data.get("SearchResult") or {}).get("SearchResultItems") or []:
            d = item.get("MatchedObjectDescriptor") or {}
            org = d.get("OrganizationName") or "USAJOBS"
            out.append(job(item.get("MatchedObjectId") or d.get("PositionID"),
                           f"{d.get('PositionTitle', '')} ({org})", d.get("PositionLocationDisplay"),
                           d.get("PositionURI")))
    return out


def fetch_amazon(c, terms):
    s = new_session()
    out = []
    for term in terms:
        url = (f"https://www.amazon.jobs/en/search.json?base_query={quote(term)}&loc_query=California"
               f"&sort=recent&result_limit=100&offset=0")
        data = get_json(s, url, headers={"Accept": "application/json"})
        for j in data.get("jobs", []):
            out.append(job(j.get("id_icims") or j.get("id"), j.get("title"),
                           j.get("normalized_location") or j.get("location"),
                           "https://www.amazon.jobs" + (j.get("job_path") or "")))
    return out


APPLE_HYDRATION = re.compile(r'window\.__staticRouterHydrationData\s*=\s*JSON\.parse\((".*?")\);', re.S)


def parse_apple(page_html: str):
    m = APPLE_HYDRATION.search(page_html)
    if not m:
        raise RuntimeError("Apple page layout changed (hydration data not found)")
    data = json.loads(json.loads(m.group(1)))
    results = (data.get("loaderData", {}).get("search") or {}).get("searchResults") or []
    out = []
    for r in results:
        locs = " / ".join(l.get("name", "") for l in r.get("locations") or [])
        slug = r.get("transformedPostingTitle") or slugify(r.get("postingTitle", "")).lower()
        out.append(job(r["id"], r.get("postingTitle"), locs,
                       f"https://jobs.apple.com/en-us/details/{r['id']}/{slug}"))
    return out


def fetch_apple(c, terms, pages=3):
    s = new_session()
    out = []
    for term in terms:
        for page in range(1, pages + 1):
            url = (f"https://jobs.apple.com/en-us/search?search={quote(term)}&sort=newest"
                   f"&location=united-states-USA&page={page}")
            r = s.get(url, timeout=TIMEOUT)
            r.raise_for_status()
            out.extend(parse_apple(r.text))
    return out


GOOGLE_ROW = re.compile(r'\["(\d{10,20})","((?:[^"\\]|\\.)*)","https://www\.google\.com/about/careers/applications/signin')
GOOGLE_SLUG = re.compile(r'jobs/results/(\d+)-([a-z0-9-]+)')
GOOGLE_LOC = re.compile(r'"([^"\\]{2,60}?, [A-Z]{2}, USA)"')


def parse_google(page_html: str):
    start = page_html.find("AF_initDataCallback({key: 'ds:1'")
    if start < 0:
        raise RuntimeError("Google page layout changed (ds:1 data not found)")
    seg = page_html[start:start + 2_000_000]
    slugs = dict(GOOGLE_SLUG.findall(page_html))
    rows = list(GOOGLE_ROW.finditer(seg))
    out = []
    for i, m in enumerate(rows):
        jid = m.group(1)
        title = json.loads('"' + m.group(2) + '"')
        chunk = seg[m.end(): rows[i + 1].start() if i + 1 < len(rows) else m.end() + 20000]
        locs = list(dict.fromkeys(GOOGLE_LOC.findall(chunk)))
        url = f"https://www.google.com/about/careers/applications/jobs/results/{jid}"
        if jid in slugs:
            url += "-" + slugs[jid]
        out.append(job(jid, title, " / ".join(locs), url))
    return out


def fetch_google(c, terms, pages=2):
    s = new_session()
    out = []
    for term in terms:
        for page in range(1, pages + 1):
            url = (f"https://www.google.com/about/careers/applications/jobs/results?q={quote(term)}"
                   f"&location=California%2C%20USA&sort_by=date&page={page}")
            r = s.get(url, timeout=TIMEOUT)
            r.raise_for_status()
            out.extend(parse_google(r.text))
    return out


META_ID = re.compile(r"/profile/job_details/(\d+)")
META_TITLE = re.compile(r'<meta property="og:title" content="([^"]*)"')
META_LDJSON = re.compile(r'<script type="application/ld\+json"[^>]*>(.*?)</script>', re.S)


def parse_meta_job(page_html: str):
    """Return (title, location) from a Meta job page's JSON-LD block."""
    title, locs = "", []
    m = META_LDJSON.search(page_html)
    if m:
        try:
            d = json.loads(m.group(1))
            title = d.get("title") or ""
            places = d.get("jobLocation") or []
            if isinstance(places, dict):
                places = [places]
            for p in places:
                addr = p.get("address") or {}
                locs.append(p.get("name") or ", ".join(
                    x for x in [addr.get("addressLocality"), addr.get("addressRegion")] if x))
        except (ValueError, AttributeError):
            pass
    if not title:
        t = META_TITLE.search(page_html)
        title = html.unescape(t.group(1)) if t else ""
    return title, " / ".join(l for l in locs if l)


def fetch_meta(c, terms, known_ids=None, max_detail=40):
    """
    Meta publishes a sitemap of every open job but no titles. On a normal run,
    only IDs not seen before are opened to read their title and location.
    known_ids=None means this is the first run: just record the IDs.
    """
    s = new_session()
    s.headers.update({"Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                      "Sec-Fetch-Dest": "document", "Sec-Fetch-Mode": "navigate", "Sec-Fetch-Site": "none",
                      "Upgrade-Insecure-Requests": "1"})
    r = s.get("https://www.metacareers.com/jobs/sitemap.xml", timeout=TIMEOUT)
    if r.status_code >= 400:  # some networks get a 400 on the sitemap; the jobs page links work as a fallback
        r = s.get("https://www.metacareers.com/jobsearch/?sort_by_new=true", timeout=TIMEOUT)
    r.raise_for_status()
    ids = list(dict.fromkeys(META_ID.findall(r.text)))
    seeding = known_ids is None
    out, looked_up = [], 0
    for jid in ids:
        url = f"https://www.metacareers.com/profile/job_details/{jid}/"
        if seeding or jid in known_ids:
            out.append(job(jid, "", "", url))
            continue
        if looked_up >= max_detail:
            continue  # leave unseen; picked up next run
        looked_up += 1
        try:
            title, loc = parse_meta_job(s.get(url, timeout=TIMEOUT).text)
            out.append(job(jid, title, loc, url))
        except requests.RequestException:
            continue  # retry next run
    return out


FETCHERS = {
    "greenhouse": fetch_greenhouse, "lever": fetch_lever, "ashby": fetch_ashby,
    "workday": fetch_workday, "eightfold": fetch_eightfold, "jibe": fetch_jibe,
    "oracle": fetch_oracle, "brassring": fetch_brassring, "phenom": fetch_phenom,
    "amazon": fetch_amazon, "apple": fetch_apple, "google": fetch_google, "meta": fetch_meta,
    "pinpoint": fetch_pinpoint, "snap": fetch_snap, "usajobs": fetch_usajobs,
}


# --------------------------------------------------------------------------
# Filtering
# --------------------------------------------------------------------------
CA_CITIES = [
    "Cupertino", "Mountain View", "Sunnyvale", "San Jose", "Santa Clara", "Palo Alto", "Menlo Park",
    "Fremont", "Milpitas", "San Francisco", "Redwood City", "Burlingame", "San Mateo", "South San Francisco",
    "Hawthorne", "El Segundo", "Long Beach", "Irvine", "Costa Mesa", "San Diego", "Poway", "Carlsbad",
    "Torrance", "Redondo Beach", "Santa Barbara", "Goleta", "Los Angeles", "Culver City", "Burbank",
    "Glendale", "Pasadena", "Anaheim", "Palmdale", "Lancaster", "Mojave", "Vandenberg", "Folsom",
    "Sacramento", "Livermore", "Oakland", "Emeryville", "Newark", "Hayward", "San Ramon", "Pleasanton",
    "Gardena", "Carson", "Huntington Beach", "Santa Ana", "Tustin", "Lake Forest", "Foothill Ranch",
    "Rancho Bernardino", "Rancho Bernardo", "Sorrento Valley", "La Jolla", "Oceanside", "Camarillo",
    "Thousand Oaks", "Oxnard", "Van Nuys", "Northridge", "Chatsworth", "Woodland Hills", "Canoga Park",
    "Santa Monica", "Playa Vista", "Seal Beach", "Mission Viejo", "Rancho Cucamonga", "Corona",
    "Riverside", "Chula Vista", "Adelanto", "Moffett Field", "Scotts Valley", "Santa Cruz",
]
CA_CITY_RE = r"\b(?:" + "|".join(re.escape(c) for c in CA_CITIES) + r")\b"
CA_PATTERN = re.compile(r"\bCalifornia\b|\bCA\b|" + CA_CITY_RE, re.IGNORECASE)
CA_STRONG = re.compile(r"\bCalifornia\b|" + CA_CITY_RE, re.IGNORECASE)
# Plain "CA" next to these is Canada, not California.
CANADA_PATTERN = re.compile(r"\bCanada\b|Toronto|Vancouver|Montreal|Ottawa|Waterloo|Calgary|Ontario",
                            re.IGNORECASE)
MULTI_LOC = re.compile(r"\b\d+\s+Locations\b|Multiple Locations", re.IGNORECASE)
REMOTE = re.compile(r"\bremote\b", re.IGNORECASE)


def term_regex(terms):
    parts = [r"(?<![A-Za-z])" + re.escape(t.strip()) + r"(?![A-Za-z])" for t in terms if str(t).strip()]
    return re.compile("|".join(parts), re.IGNORECASE) if parts else None


class Filter:
    def __init__(self, cfg):
        f = cfg.get("filters", {})
        self.inc = term_regex(f.get("title_include", []))
        self.exc = term_regex(f.get("title_exclude", []))
        self.ca_only = f.get("california_only", True)
        self.unknown_ok = f.get("include_unknown_location", True)
        self.remote_ok = f.get("include_remote", True)

    def title_ok(self, title: str) -> bool:
        if not title:
            return False
        if self.inc and not self.inc.search(title):
            return False
        if self.exc and self.exc.search(title):
            return False
        return True

    def location_ok(self, loc: str) -> bool:
        if not self.ca_only:
            return True
        loc = (loc or "").strip()
        if not loc or loc.lower() == "unknown":
            return self.unknown_ok
        if CA_PATTERN.search(loc):
            if CANADA_PATTERN.search(loc) and not CA_STRONG.search(loc):
                return False
            return True
        if MULTI_LOC.search(loc):
            return self.unknown_ok
        if self.remote_ok and REMOTE.search(loc) and re.search(r"\bUS\b|United States|USA", loc):
            return True
        return False

    def __call__(self, j, company=None) -> bool:
        company = company or {}
        if company.get("title_filter") == "exclude_only":
            title_ok = bool(j["title"]) and not (self.exc and self.exc.search(j["title"]))
        else:
            title_ok = self.title_ok(j["title"])
        return title_ok and self.location_ok(j["location"])


# --------------------------------------------------------------------------
# Notifications (ntfy)
# --------------------------------------------------------------------------
def ascii_header(text: str) -> str:
    text = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode()
    return text[:200]


def notify(title: str, body: str, click: str | None = None, priority: str = "high", tags: str = "briefcase"):
    topic = os.environ.get("NTFY_TOPIC", "").strip()
    server = os.environ.get("NTFY_SERVER", "https://ntfy.sh").rstrip("/")
    if not topic:
        print(f"  [no NTFY_TOPIC set; would notify] {title} :: {body} :: {click}")
        return
    headers = {"Title": ascii_header(title), "Priority": priority, "Tags": tags}
    if click:
        headers["Click"] = click
        headers["Actions"] = f"view, Open posting, {click}, clear=true"
    try:
        r = requests.post(f"{server}/{topic}", data=body.encode("utf-8"), headers=headers, timeout=15)
        print(f"  ntfy: {r.status_code} {'delivered' if r.ok else r.text[:200]}")
    except requests.RequestException as e:
        print(f"  ntfy failed: {e}")


# --------------------------------------------------------------------------
# State
# --------------------------------------------------------------------------
def load_state():
    if STATE_PATH.exists():
        return json.loads(STATE_PATH.read_text(encoding="utf-8"))
    return {"companies": {}}


def save_state(state):
    STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    cutoff = (dt.date.today() - dt.timedelta(days=KEEP_SEEN_DAYS)).isoformat()
    for comp in state["companies"].values():
        comp["seen"] = {k: v for k, v in comp.get("seen", {}).items() if v >= cutoff}
    STATE_PATH.write_text(json.dumps(state, indent=0, sort_keys=True), encoding="utf-8")


# --------------------------------------------------------------------------
# Main
# --------------------------------------------------------------------------
def run_company(c, terms, state):
    kind = c["type"]
    if kind == "manual":
        return c, None, "skipped (no automated feed)"
    fn = FETCHERS[kind]
    if kind == "workday" and os.environ.get("GITHUB_ACTIONS") == "true" and not c.get("try_on_github"):
        return {**c, "type": "manual"}, None, "skipped on GitHub (Workday blocks GitHub's servers); runs on your PC"
    try:
        if kind == "meta":
            comp = state["companies"].get(c["name"], {})
            known = set(comp.get("seen", {})) if comp.get("seeded") else None
            jobs = fn(c, terms, known_ids=known)
        else:
            jobs = fn(c, terms)
        uniq = {}
        for j in jobs:
            if j["id"] and j["id"] not in uniq:
                uniq[j["id"]] = j
        return c, list(uniq.values()), None
    except SkipSource as e:
        return {**c, "type": "manual"}, None, str(e)
    except Exception as e:  # noqa: BLE001 - one broken board must not stop the rest
        return c, None, f"{type(e).__name__}: {e}"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--test", action="store_true", help="check boards, print results, no alerts, no saving")
    ap.add_argument("--only", help="run a single company (name, case-insensitive)")
    ap.add_argument("--types", help="comma-separated board types to run, e.g. workday")
    ap.add_argument("--send-test", metavar='"Company | Title | Location | URL"',
                    help="push one job to your phone exactly like a real alert (checks filters first)")
    args = ap.parse_args()

    cfg = yaml.safe_load(CONFIG_PATH.read_text(encoding="utf-8"))
    flt = Filter(cfg)

    if args.send_test:
        parts = [x.strip() for x in args.send_test.split("|")]
        if len(parts) != 4:
            sys.exit('--send-test needs "Company | Title | Location | URL"')
        company, title, loc, url = parts
        j = job("test", title, loc, url)
        print(f"Title filter:    {'pass' if flt.title_ok(title) else 'FAIL'}  ({title})")
        print(f"Location filter: {'pass' if flt.location_ok(loc) else 'FAIL'}  ({loc})")
        print(f"Would alert:     {'yes' if flt(j) else 'no'}")
        print(f"Phone topic set: {'yes' if os.environ.get('NTFY_TOPIC', '').strip() else 'NO - add the NTFY_TOPIC secret'}")
        notify(f"{company}: {title}", f"{loc}\nTap to open the posting.\n(test alert)", click=url)
        return
    terms = cfg.get("search_terms") or ["mechanical engineer"]
    companies = cfg["companies"]
    if args.only:
        companies = [c for c in companies if c["name"].lower().startswith(args.only.lower())]
        if not companies:
            sys.exit(f"No company named {args.only!r} in config.yaml")

    if args.types:
        wanted = {t.strip() for t in args.types.split(",")}
        companies = [c for c in companies if c["type"] in wanted]

    state = load_state()
    alerts_ready = bool(os.environ.get("NTFY_TOPIC", "").strip())
    today = dt.date.today().isoformat()
    now = dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")

    # Workday rate-limits bursts, so its boards go through their own one-at-a-time
    # queue while everything else runs in parallel.
    def run_workday_queue(group):
        out = []
        for c in group:
            out.append(run_company(c, terms, state))
            time.sleep(1.5)
        return out

    workday = [c for c in companies if c["type"] == "workday"]
    others = [c for c in companies if c["type"] != "workday"]
    with ThreadPoolExecutor(max_workers=9) as pool:
        wd_future = pool.submit(run_workday_queue, workday)
        other_results = list(pool.map(lambda c: run_company(c, terms, state), others))
        by_name = {c["name"]: r for c, r in zip(others, other_results)}
        for r in wd_future.result():
            by_name[r[0]["name"]] = r
    results = [by_name[c["name"]] for c in companies]

    alerts, report = [], []
    for c, jobs, err in results:
        name = c["name"]
        comp = state["companies"].setdefault(name, {"seen": {}, "seeded": False, "fails": 0})
        if jobs is None:
            if c["type"] == "manual":
                report.append((name, "-", "-", err))
                continue
            comp["fails"] = comp.get("fails", 0) + 1
            report.append((name, "ERR", "-", err))
            if not args.test and comp["fails"] == FAILS_BEFORE_WARNING:
                notify(f"Job watcher can't reach {name}",
                       f"{name}'s job board has failed {FAILS_BEFORE_WARNING} checks in a row.\n{err[:300]}",
                       priority="default", tags="warning")
            continue

        if comp.get("fails", 0) >= FAILS_BEFORE_WARNING and not args.test:
            notify(f"Job watcher: {name} is back", f"{name}'s job board is reachable again.",
                   priority="low", tags="white_check_mark")
        comp["fails"] = 0
        comp["last_ok"] = now

        seen = comp.setdefault("seen", {})
        new = [j for j in jobs if j["id"] not in seen]
        matches = [j for j in jobs if flt(j, c)]

        if args.test:
            report.append((name, len(jobs), len(matches), "; ".join(
                f"{j['title']} [{j['location'][:40]}]" for j in matches[:3])))
            continue

        if not comp.get("seeded"):
            # First successful run for this company: remember everything, alert nothing.
            for j in jobs:
                seen[j["id"]] = today
            comp["seeded"] = True
            report.append((name, len(jobs), 0, "first run: existing jobs recorded, no alerts"))
            continue

        new_matches = [j for j in new if flt(j, c)]
        match_ids = {j["id"] for j in new_matches}
        for j in new:
            # With no phone topic set yet, keep matches unseen so they alert once it is.
            if j["id"] in match_ids and not alerts_ready:
                continue
            seen[j["id"]] = today
        for j in new_matches:
            alerts.append((name, j))
        report.append((name, len(jobs), len(new_matches), f"{len(new)} new posting(s)"))

    # Send alerts
    limit = int(cfg.get("max_alerts_per_run", 15))
    for name, j in alerts[:limit]:
        notify(f"{name}: {j['title']}", f"{j['location'] or 'Location not listed'}\nTap to open the posting.",
               click=j["url"])
    if len(alerts) > limit:
        extra = alerts[limit:]
        notify(f"{len(extra)} more new jobs",
               "\n".join(f"{n}: {j['title']} - {j['url']}" for n, j in extra[:25]),
               priority="default")

    # Print a report for the GitHub Actions log
    print(f"\nJob watcher run {now}  ({'TEST' if args.test else 'live'})")
    print(f"{'Company':38} {'Jobs':>6} {'Match':>6}  Notes")
    for name, n, m, note in report:
        print(f"{name[:38]:38} {str(n):>6} {str(m):>6}  {note or ''}")
    print(f"\nAlerts sent: {0 if args.test else len(alerts)}")

    if not args.test:
        save_state(state)


if __name__ == "__main__":
    try:
        main()
    except Exception:
        traceback.print_exc()
        sys.exit(1)

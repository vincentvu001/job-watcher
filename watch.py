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
FAILS_BEFORE_WARNING = 6      # consecutive failed checks (about 1 hour) before a "site is down" alert


# --------------------------------------------------------------------------
# Helpers
# --------------------------------------------------------------------------
def new_session() -> requests.Session:
    s = requests.Session()
    s.headers.update({"User-Agent": UA, "Accept-Language": "en-US,en;q=0.9"})
    return s


def job(id_, title, location, url, desc=None) -> dict:
    d = {
        "id": str(id_),
        "title": " ".join(str(title or "").split()),
        "location": " ".join(str(location or "").split()),
        "url": url,
    }
    if desc:
        d["desc"] = desc
    return d


def get_json(s, url, **kw):
    r = s.get(url, timeout=TIMEOUT, **kw)
    r.raise_for_status()
    return r.json()


def slugify(text: str) -> str:
    return re.sub(r"[^A-Za-z0-9]+", "-", text).strip("-")


def plain_reason(err: str) -> str:
    """Turn a Python error string into a short, plain-English reason."""
    e = err or ""
    if "Timeout" in e or "timed out" in e:
        return "not responding (timed out), most likely an outage on their end"
    if "ConnectionError" in e or "Max retries" in e or "NameResolution" in e:
        return "can't be reached, most likely an outage on their end"
    m = re.search(r"\b(\d{3}) (?:Client|Server) Error", e)
    if m:
        code = int(m.group(1))
        if code == 429:
            return "rate-limiting automated checks (429)"
        if code in (401, 403):
            return f"blocking automated checks ({code})"
        if code == 404:
            return "job feed moved or was removed (404)"
        if code >= 500:
            return f"having server errors ({code}), most likely an outage on their end"
        return f"returned an error ({code})"
    return "returned something the watcher couldn't read (the site may have changed)"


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
        desc = " ".join([j.get("descriptionPlain") or ""] + [x.get("content", "") for x in j.get("lists") or []]
                        + [j.get("additionalPlain") or ""])
        out.append(job(j["id"], j["text"], " / ".join(dict.fromkeys(l for l in locs if l)), j["hostedUrl"], desc))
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
        out.append(job(j["id"], j["title"], " / ".join(l for l in locs if l), j["jobUrl"],
                       j.get("descriptionPlain") or j.get("descriptionHtml")))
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
                       f"https://{host}/careers-home/jobs/{d.get('slug') or d.get('req_id')}?lang=en-us",
                       " ".join(str(d.get(k) or "") for k in ("qualifications", "description", "responsibilities"))))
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
            low = ((d.get("UserArea") or {}).get("Details") or {}).get("LowGrade")
            out.append(job(item.get("MatchedObjectId") or d.get("PositionID"),
                           f"{d.get('PositionTitle', '')} ({org})", d.get("PositionLocationDisplay"),
                           d.get("PositionURI"), f"GS_LOW_GRADE={low} " + (d.get("QualificationSummary") or "")))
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
                           "https://www.amazon.jobs" + (j.get("job_path") or ""),
                           " ".join(str(j.get(k) or "") for k in ("basic_qualifications", "description"))))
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
            page = s.get(url, timeout=TIMEOUT).text
            title, loc = parse_meta_job(page)
            out.append(job(jid, title, loc, url, page))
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
# Fit check: read the description of each new match and drop roles you're
# realistically ruled out of (too many years, active clearance, PhD).
# --------------------------------------------------------------------------
YEARS_RE = re.compile(r"(?<![\d.])(\d{1,2})\s*\+?\s*(?:(?:-|–|to)\s*\d{1,2}\s*\+?\s*)?(?:years?|yrs?)\b(?=([^.;]{0,90}))",
                      re.IGNORECASE)
ACTIVE_CLEARANCE_RE = re.compile(
    r"(?:active|current|existing)\s+(?:dod\s+|u\.?s\.?\s+(?:government\s+)?)?(?:secret|top\s*secret|ts\s*/\s*sci|ts)\b"
    r"[^.]{0,60}?clearance"
    r"|must\s+(?:currently\s+)?(?:hold|have|possess)\s+(?:an?\s+)?(?:active|current)\s+[^.]{0,40}?clearance"
    r"|clearance\s+(?:is\s+)?required\s+(?:at|prior to)\s+(?:time\s+of\s+)?(?:hire|start)",
    re.IGNORECASE)
PHD_REQUIRED_RE = re.compile(r"ph\.?\s?d\.?\s+(?:degree\s+)?(?:is\s+)?required|requires?\s+an?\s+ph\.?\s?d"
                             r"|ph\.?\s?d\.?\s+in\s+[^.]{0,60}required", re.IGNORECASE)
EARLY_CAREER_RE = re.compile(r"\b(intern|internship|co-?op|new\s+grad|new\s+college|university|early\s+career|"
                             r"entry[\s-]level|graduate|associate|apprentice|rotation(?:al)?)\b", re.IGNORECASE)
ME_SKILLS_RE = re.compile(
    r"\bmechanical\b|\bCAD\b|solidworks|\bcreo\b|\bsiemens nx\b|\bNX\b|catia|onshape|inventor|"
    r"GD\s*&\s*T|geometric dimensioning|toleranc|\bDFM\b|\bDFA\b|\bDFMA?\b|design for (?:manufactur|assembl)|"
    r"\bFEA\b|finite element|ansys|abaqus|injection[- ]mold|sheet metal|machining|mechanism|enclosure|"
    r"plastics|castings?|fixtures?|structural analysis|thermal design", re.IGNORECASE)
APPLE_HYDRATION_DETAIL = re.compile(r'window\.__staticRouterHydrationData\s*=\s*JSON\.parse\((".*?")\);', re.S)


def clean_text(text: str) -> str:
    text = re.sub(r"\\u([0-9a-fA-F]{4})", lambda m: chr(int(m.group(1), 16)), text or "")
    text = text.replace("\\n", " ").replace("\\/", "/")
    text = re.sub(r"<script[\s\S]*?</script>|<style[\s\S]*?</style>", " ", text, flags=re.IGNORECASE)
    text = html.unescape(re.sub(r"<[^>]+>", " ", html.unescape(text)))
    return re.sub(r"\s+", " ", text)


def min_years_required(text: str):
    """Smallest 'N years ... experience' the posting asks for, or None if it never says."""
    found = []
    for m in YEARS_RE.finditer(text):
        before = text[max(0, m.start() - 70):m.start()]
        if re.search(r"experience|exp\b", m.group(2), re.IGNORECASE) or re.search(r"experience", before, re.I):
            n = int(m.group(1))
            if n <= 25:
                found.append(n)
    return min(found) if found else None


def needs_active_clearance(text: str) -> bool:
    for m in ACTIVE_CLEARANCE_RE.finditer(text):
        before = text[max(0, m.start() - 70):m.start()]
        after = text[m.end():m.end() + 70]
        if re.search(r"obtain|eligib|able to|ability to|willing", before, re.IGNORECASE):
            continue
        if re.search(r"^[^.]{0,50}(preferred|a plus|desired|nice to have|bonus|or the ability|or ability)",
                     after, re.IGNORECASE):
            continue
        return True
    return False


def fetch_description(c, j) -> str:
    """Full posting text for one job. Uses the board's API where there is one, else the job page."""
    if j.get("desc"):
        return clean_text(j["desc"])
    kind, s = c["type"], new_session()
    try:
        if kind == "greenhouse":
            d = get_json(s, f"https://boards-api.greenhouse.io/v1/boards/{c['board']}/jobs/{j['id']}")
            return clean_text(d.get("content", ""))
        if kind == "workday":
            r = s.get(f"https://{c['host']}/wday/cxs/{c['tenant']}/{c['site']}{j['id']}",
                      headers={"Accept": "application/json"}, timeout=TIMEOUT)
            return clean_text((r.json().get("jobPostingInfo") or {}).get("jobDescription", ""))
        if kind == "oracle":
            url = (f"https://{c['host']}/hcmRestApi/resources/latest/recruitingCEJobRequisitionDetails"
                   f"?expand=all&onlyData=true&finder=ById;Id=%22{j['id']}%22,siteNumber={c['site']}")
            it = (get_json(s, url, headers={"Accept": "application/json"}).get("items") or [{}])[0]
            return clean_text(" ".join(str(it.get(k) or "") for k in
                                       ("ExternalQualificationsStr", "ExternalDescriptionStr",
                                        "ExternalResponsibilitiesStr")))
        page = s.get(j["url"], timeout=TIMEOUT).text
        if kind == "apple":
            m = APPLE_HYDRATION_DETAIL.search(page)
            if m:
                jd = (json.loads(json.loads(m.group(1))).get("loaderData", {}).get("jobDetails") or {}).get(
                    "jobsData") or {}
                return clean_text(" ".join(str(jd.get(k) or "") for k in
                                           ("minimumQualifications", "preferredQualifications",
                                            "description", "jobSummary")))
        return clean_text(page)
    except Exception:  # noqa: BLE001 - a missing description must not block the alert
        return ""


class Fit:
    def __init__(self, cfg):
        f = cfg.get("fit") or {}
        self.enabled = f.get("enabled", True)
        self.max_years = int(f.get("max_years_required", 2))
        self.has_clearance = bool(f.get("has_security_clearance", False))
        self.skip_phd = f.get("skip_phd_required", True)
        self.max_gs = int(f.get("max_federal_starting_grade", 9))
        self.need_me_skills = f.get("require_mechanical_skills", True)

    def check(self, title: str, text: str):
        """Return (ok, note). note explains the verdict in a few words."""
        if not self.enabled:
            return True, ""
        early = bool(EARLY_CAREER_RE.search(title or ""))
        if not text:
            return True, "new-grad/intern role" if early else "couldn't read the description"
        gs = re.search(r"GS_LOW_GRADE=(\d+)", text)
        if gs:
            low = int(gs.group(1))
            if low > self.max_gs:
                return False, f"starts at GS-{low}"
            return True, f"starts at GS-{low} (entry level)"
        if not self.has_clearance and needs_active_clearance(text):
            return False, "needs an active security clearance"
        if self.skip_phd and PHD_REQUIRED_RE.search(text):
            return False, "requires a PhD"
        if self.need_me_skills and len(text) > 300 and not ME_SKILLS_RE.search(text):
            return False, "no mechanical skills in the description"
        yrs = min_years_required(text)
        if yrs is not None and yrs > self.max_years and not early:
            return False, f"asks {yrs}+ yrs experience"
        if early:
            return True, "new-grad/intern role"
        if yrs is None:
            return True, "no years of experience listed"
        return True, f"asks {yrs}+ yrs" if yrs else "asks 0 yrs"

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
    if not STATE_PATH.exists():
        return {"companies": {}, "version": 2}
    state = json.loads(STATE_PATH.read_text(encoding="utf-8"))
    if state.get("version", 1) < 2:
        # One-time upgrade: sites that already triggered an alert under the old
        # 3-failure rule shouldn't alert a second time.
        for comp in state.get("companies", {}).values():
            if comp.get("fails", 0) >= 3:
                comp["down_alerted"] = True
        state["version"] = 2
    return state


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
    fit = Fit(cfg)

    if args.send_test:
        parts = [x.strip() for x in args.send_test.split("|")]
        if len(parts) != 4:
            sys.exit('--send-test needs "Company | Title | Location | URL"')
        company, title, loc, url = parts
        j = job("test", title, loc, url)
        kind = "apple" if "jobs.apple.com" in url else "page"
        ok_fit, note = Fit(cfg).check(title, fetch_description({"type": kind}, j))
        print(f"Title filter:    {'pass' if flt.title_ok(title) else 'FAIL'}  ({title})")
        print(f"Location filter: {'pass' if flt.location_ok(loc) else 'FAIL'}  ({loc})")
        print(f"Fit check:       {'pass' if ok_fit else 'FAIL'}  ({note})")
        print(f"Would alert:     {'yes' if flt(j) and ok_fit else 'no'}")
        print(f"Phone topic set: {'yes' if os.environ.get('NTFY_TOPIC', '').strip() else 'NO - add the NTFY_TOPIC secret'}")
        notify(f"{company}: {title}", f"{loc}\nFit: {note}\nTap to open the posting.\n(test alert)", click=url)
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

    alerts, report, candidates, samples = [], [], [], []
    went_down, came_back = [], []
    stats = {}  # company name -> counters for the report
    for c, jobs, err in results:
        name = c["name"]
        comp = state["companies"].setdefault(name, {"seen": {}, "seeded": False, "fails": 0})
        if jobs is None:
            if c["type"] == "manual":
                report.append((name, "-", "-", err))
                continue
            comp["fails"] = comp.get("fails", 0) + 1
            report.append((name, "ERR", "-", err))
            if not args.test and comp["fails"] >= FAILS_BEFORE_WARNING and not comp.get("down_alerted"):
                comp["down_alerted"] = True
                went_down.append((name, plain_reason(err)))
            continue

        if comp.pop("down_alerted", False) and not args.test:
            came_back.append(name)
        comp["fails"] = 0
        comp["last_ok"] = now

        seen = comp.setdefault("seen", {})
        new = [j for j in jobs if j["id"] not in seen]
        matches = [j for j in jobs if flt(j, c)]

        if args.test:
            report.append((name, len(jobs), len(matches), "; ".join(
                f"{j['title']} [{j['location'][:40]}]" for j in matches[:3])))
            samples.extend((c, j) for j in matches[:2])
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
            if j["id"] not in match_ids:
                seen[j["id"]] = today          # not a title/location match: done with it
        candidates.extend((c, comp, j) for j in new_matches)
        stats[name] = {"jobs": len(jobs), "new": len(new), "alert": 0, "skipped": {}, "later": 0}

    # Read each new match's description and keep only realistic ones.
    max_checks = int((cfg.get("fit") or {}).get("max_checks_per_run", 60))
    to_check, deferred = candidates[:max_checks], candidates[max_checks:]
    with ThreadPoolExecutor(max_workers=8) as pool:
        verdicts = list(pool.map(lambda t: fit.check(t[2]["title"], fetch_description(t[0], t[2])), to_check))
    for (c, comp, j), (ok, note) in zip(to_check, verdicts):
        st = stats[c["name"]]
        if not ok:
            comp["seen"][j["id"]] = today       # not realistic: never alert on it
            st["skipped"][note] = st["skipped"].get(note, 0) + 1
            continue
        if not alerts_ready:
            st["later"] += 1                    # held until the phone topic is set
            continue
        comp["seen"][j["id"]] = today
        alerts.append((c["name"], {**j, "fit": note}))
        st["alert"] += 1
    for c, comp, j in deferred:
        stats[c["name"]]["later"] += 1          # checked on the next run

    for name, st in stats.items():
        bits = [f"{st['new']} new"]
        if st["skipped"]:
            bits.append("skipped " + ", ".join(f"{n} ({why})" for why, n in st["skipped"].items()))
        if st["later"]:
            bits.append(f"{st['later']} held for next run")
        report.append((name, st["jobs"], st["alert"], "; ".join(bits)))

    # One combined message for sites that went down or came back this run.
    if went_down:
        names = ", ".join(n for n, _ in went_down)
        lines = [f"- {n}: {why}" for n, why in went_down]
        notify(f"Job watcher: {len(went_down)} site{'s' if len(went_down) > 1 else ''} down ({names})"[:180],
               "\n".join(lines) + "\n\nYour watcher is fine and still checking every 10 minutes. "
               "All other companies are unaffected. You'll get one more message when "
               f"{'they come' if len(went_down) > 1 else 'it comes'} back.",
               priority="default", tags="warning")
    if came_back:
        notify(f"Job watcher: back online ({', '.join(came_back)})"[:180],
               "These job sites are reachable again and are being watched as normal.",
               priority="low", tags="white_check_mark")

    # Send alerts
    limit = int(cfg.get("max_alerts_per_run", 15))
    for name, j in alerts[:limit]:
        notify(f"{name}: {j['title']}",
               f"{j['location'] or 'Location not listed'}\nFit: {j.get('fit') or 'n/a'}\nTap to open the posting.",
               click=j["url"])
    if len(alerts) > limit:
        extra = alerts[limit:]
        notify(f"{len(extra)} more new jobs",
               "\n".join(f"{n}: {j['title']} - {j['url']}" for n, j in extra[:25]),
               priority="default")

    if args.test and samples:
        with ThreadPoolExecutor(max_workers=8) as pool:
            sv = list(pool.map(lambda t: fit.check(t[1]["title"], fetch_description(t[0], t[1])), samples))
        print("\nFit check on sample matches (would these alert?)")
        for (c, j), (ok, note) in zip(samples, sv):
            print(f"  {'ALERT' if ok else 'skip '}  {c['name'][:22]:22} {j['title'][:55]:55} {note}")

    # Print a report for the GitHub Actions log
    print(f"\nJob watcher run {now}  ({'TEST' if args.test else 'live'})")
    print(f"{'Company':38} {'Jobs':>6} {'Alert' if not args.test else 'Match':>6}  Notes")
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

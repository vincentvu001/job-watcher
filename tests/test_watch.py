"""Offline tests: fake every job board with responses shaped like the live ones."""
import json
import sys
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import watch  # noqa: E402
import yaml  # noqa: E402

watch.time.sleep = lambda *_a, **_k: None  # no real waiting in tests
CFG = yaml.safe_load((Path(watch.__file__).parent / "config.yaml").read_text())
FLT = watch.Filter(CFG)

ROUND = {"n": 0}  # 0 = first run (seed), 1 = later run with one new posting per board


def gh_jobs():
    jobs = [{"id": 1, "title": "Accountant", "location": {"name": "Hawthorne, CA"}, "absolute_url": "https://gh/1"}]
    if ROUND["n"]:
        jobs.append({"id": 2, "title": "Mechanical Design Engineer", "location": {"name": "Hawthorne, CA"},
                     "absolute_url": "https://gh/2"})
        jobs.append({"id": 3, "title": "Senior Mechanical Engineer", "location": {"name": "Hawthorne, CA"},
                     "absolute_url": "https://gh/3"})
        jobs.append({"id": 4, "title": "Mechanical Engineer", "location": {"name": "Austin, TX"},
                     "absolute_url": "https://gh/4"})
    return {"jobs": jobs}


APPLE_RESULTS = [{"id": "200700596-0836", "postingTitle": "Product Design Engineer",
                  "transformedPostingTitle": "product-design-engineer", "locations": [{"name": "Cupertino"}]}]
APPLE_HTML = ('<script>window.__staticRouterHydrationData = JSON.parse('
              + json.dumps(json.dumps({"loaderData": {"search": {"searchResults": APPLE_RESULTS}}}))
              + ');</script>')
GOOGLE_HTML = ("xx jobs/results/110306035847045830-mechanical-engineer-devices yy "
               "AF_initDataCallback({key: 'ds:1', hash: '2', data:[[[\"110306035847045830\","
               "\"Mechanical Engineer, Devices\",\"https://www.google.com/about/careers/applications/signin?x\","
               "[null,\"desc\"],[[\"Mountain View, CA, USA\",[]]]]]]});")
META_PAGE = ('<script type="application/ld+json" nonce="x">' + json.dumps({
    "@type": "JobPosting", "title": "Mechanical Engineer, Reality Labs",
    "jobLocation": [{"@type": "Place", "name": "Menlo Park, CA"}]}) + "</script>")


class Resp:
    def __init__(self, data=None, text=None, status=200):
        self._data, self.text, self.status_code = data, text if text is not None else json.dumps(data), status

    def json(self):
        return self._data if self._data is not None else json.loads(self.text)

    def raise_for_status(self):
        if self.status_code >= 400:
            raise watch.requests.HTTPError(str(self.status_code))


def fake_get(self, url, **kw):
    new = ROUND["n"]
    if "greenhouse.io" in url:
        return Resp(gh_jobs())
    if "api.lever.co" in url:
        d = [{"id": "a", "text": "Recruiter", "categories": {"location": "El Segundo, California"}, "hostedUrl": "u"}]
        if new:
            d.append({"id": "b", "text": "Mechanical Engineer I", "categories": {"location": "El Segundo, California"},
                      "hostedUrl": "https://lever/b"})
        return Resp(d)
    if "ashbyhq.com" in url:
        d = [{"id": "x", "title": "Program Director", "location": "Irvine, CA", "jobUrl": "u"}]
        if new:
            d.append({"id": "y", "title": "Mechanisms Engineer", "location": "Irvine, CA", "jobUrl": "https://ashby/y"})
        return Resp({"jobs": d})
    if "/api/pcsx/search" in url:
        d = [{"id": 1, "name": "Mechanical Engineer", "locations": ["San Diego, CA"], "positionUrl": "/careers/job/1"}]
        if new:
            d.append({"id": 2, "name": "Product Design Engineer", "locations": ["United States, California, Mountain View"],
                      "positionUrl": "/careers/job/2"})
        return Resp({"data": {"positions": d}})
    if "/api/jobs?" in url:  # jibe
        d = [{"data": {"req_id": "1", "slug": "1", "title": "Technician", "full_location": "Irvine, California"}}]
        if new:
            d.append({"data": {"req_id": "2", "slug": "2", "title": "Mechanical Engineer II",
                               "full_location": "Irvine, California"}})
        return Resp({"jobs": d})
    if "recruitingCEJobRequisitions" in url:
        reqs = [{"Id": "1", "Title": "Data Scientist", "PrimaryLocation": "Chennai, India"}]
        if new:
            reqs.append({"Id": "2", "Title": "Mechanical Design Engineer", "PrimaryLocation": "Long Beach, CA, United States"})
        return Resp({"items": [{"requisitionList": reqs}]})
    if "brassring.com" in url:
        return Resp(text='<input name="__RequestVerificationToken" type="hidden" value="TOKEN123" />')
    if "amazon.jobs" in url:
        d = [{"id_icims": "1", "title": "SDE", "normalized_location": "Seattle, Washington, USA", "job_path": "/en/jobs/1"}]
        if new:
            d.append({"id_icims": "2", "title": "Mechanical Engineer, Amazon Robotics",
                      "normalized_location": "Sunnyvale, California, USA", "job_path": "/en/jobs/2"})
        return Resp({"jobs": d})
    if "jobs.apple.com" in url:
        return Resp(text=APPLE_HTML if new else APPLE_HTML.replace("200700596-0836", "OLD").replace(
            "Product Design Engineer", "Old Role"))
    if "google.com/about/careers" in url:
        return Resp(text=GOOGLE_HTML if new else "AF_initDataCallback({key: 'ds:1', data:[]});")
    if "metacareers.com/jobs/sitemap.xml" in url:
        ids = ["111"] + (["222"] if new else [])
        return Resp(text="".join(f"<loc>https://www.metacareers.com/profile/job_details/{i}/</loc>" for i in ids))
    if "metacareers.com/profile/job_details/222" in url:
        return Resp(text=META_PAGE)
    if "pinpointhq.com" in url:
        d = [{"id": "1", "title": "Lead Simulation Engineer", "location": {"name": "Hawthorne, California"}, "url": "u"}]
        if new:
            d.append({"id": "2", "title": "Mechanical Design Engineer", "location": {"name": "Redondo Beach, California"},
                      "url": "https://pinpoint/2"})
        return Resp({"data": d})
    if "careers.snap.com/api/jobs" in url:
        d = [{"_id": "R1", "_source": {"id": "R1", "title": "Intern", "offices": [{"location": "Los Angeles, California"}],
                                       "absolute_url": "u"}}]
        if new:
            d.append({"_id": "R2", "_source": {"id": "R2", "title": "Hardware Engineer, Spectacles",
                                               "offices": [{"location": "Los Angeles, California"}],
                                               "absolute_url": "https://snap/R2"}})
        return Resp({"body": d})
    if "data.usajobs.gov" in url:
        items = [{"MatchedObjectId": "1", "MatchedObjectDescriptor": {
            "PositionTitle": "General Engineer", "OrganizationName": "Navy",
            "PositionLocationDisplay": "Port Hueneme, California", "PositionURI": "https://usajobs/1"}}]
        if new:
            items.append({"MatchedObjectId": "2", "MatchedObjectDescriptor": {
                "PositionTitle": "General Engineer", "OrganizationName": "Air Force",
                "PositionLocationDisplay": "Edwards AFB, California", "PositionURI": "https://usajobs/2"}})
        return Resp({"SearchResult": {"SearchResultItems": items}})
    # cookie warm-up pages
    return Resp(text="<html></html>")


def fake_post(self, url, json=None, **kw):
    new = ROUND["n"]
    if "/wday/cxs/" in url:
        if json["offset"] > 0:
            return Resp({"jobPostings": []})
        posts = [{"title": "Accountant", "externalPath": "/job/US-CA-Santa-Clara/Accountant_JR1", "locationsText": "Santa Clara, CA"}]
        if new:
            posts.append({"title": "Thermal Mechanical Engineer", "externalPath": "/job/US-CA-Santa-Clara/TME_JR2",
                          "locationsText": "2 Locations"})
            posts.append({"title": "ASIC Design Engineer", "externalPath": "/job/US-CA-Santa-Clara/ASIC_JR3",
                          "locationsText": "Santa Clara, CA"})
        return Resp({"jobPostings": posts})
    if "MatchedJobs" in url:
        if json["pageNumber"] > 1:
            return Resp({"Jobs": {"Job": []}})
        jobs = [{"Link": "u1", "Questions": [{"QuestionName": "reqid", "Value": "1"},
                                             {"QuestionName": "jobtitle", "Value": "Technician III"},
                                             {"QuestionName": "formtext5", "Value": "Poway"},
                                             {"QuestionName": "formtext4", "Value": "California"}]}]
        if new:
            jobs.append({"Link": "https://ga/2", "Questions": [{"QuestionName": "reqid", "Value": "2"},
                                                               {"QuestionName": "jobtitle", "Value": "Mechanical Design Engineer"},
                                                               {"QuestionName": "formtext5", "Value": "Poway"},
                                                               {"QuestionName": "formtext4", "Value": "California"}]})
        return Resp({"Jobs": {"Job": jobs}})
    if url.endswith("/widgets"):
        if json["from"] > 0:
            return Resp({"refineSearch": {"data": {"jobs": []}}})
        jobs = [{"jobId": "10", "title": "Casting Director", "cityStateCountry": "Glendale, California, United States"}]
        if new:
            jobs.append({"jobId": "11", "title": "Mechanical Engineer, Ride Systems",
                         "cityStateCountry": "Glendale, California, United States"})
        return Resp({"refineSearch": {"data": {"jobs": jobs}}})
    raise AssertionError("unexpected POST " + url)


def test_filters():
    ok = lambda t, l: FLT({"title": t, "location": l})  # noqa: E731
    assert ok("Mechanical Engineer", "Hawthorne, CA")
    assert ok("Product Design Engineer", "Cupertino")
    assert ok("Mechanical Engineering Intern", "Irvine, California")
    assert not ok("Senior Mechanical Engineer", "Hawthorne, CA")
    assert not ok("Sr. Mechanical Engineer", "Hawthorne, CA")
    assert not ok("Mechanical Engineer", "Austin, TX")
    assert not ok("ASIC Design Engineer", "Santa Clara, CA")
    assert not ok("Physical Design Engineer", "Sunnyvale, CA")
    assert not ok("Mechanical Technician", "Irvine, CA")
    assert not ok("Mechanical Engineer", "Toronto, ON, CA")
    assert ok("Mechanical Engineer", "2 Locations US-CA-Santa-Clara")
    assert ok("Mechanical Engineer", "Remote - United States")
    assert ok("Mechanical Engineer", "")                    # unknown location is kept
    assert ok("Mechanical Engineer", "Bellevue, WA / Menlo Park, CA")
    assert not ok("Software Engineer", "Menlo Park, CA")
    # federal titles pass with exclude_only
    assert FLT({"title": "General Engineer (Navy)", "location": "California"}, {"title_filter": "exclude_only"})
    assert not FLT({"title": "Supervisory Engineer, Senior", "location": "California"}, {"title_filter": "exclude_only"})


def test_parsers():
    a = watch.parse_apple(APPLE_HTML)
    assert a[0]["title"] == "Product Design Engineer" and a[0]["location"] == "Cupertino"
    assert a[0]["url"].endswith("/details/200700596-0836/product-design-engineer")
    g = watch.parse_google(GOOGLE_HTML)
    assert g[0]["title"] == "Mechanical Engineer, Devices"
    assert g[0]["location"] == "Mountain View, CA, USA"
    assert g[0]["url"].endswith("110306035847045830-mechanical-engineer-devices")
    t, l = watch.parse_meta_job(META_PAGE)
    assert t == "Mechanical Engineer, Reality Labs" and l == "Menlo Park, CA"


def test_end_to_end(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(watch, "STATE_PATH", tmp_path / "seen.json")
    big = dict(CFG, max_alerts_per_run=500)
    (tmp_path / "config.yaml").write_text(yaml.safe_dump(big))
    monkeypatch.setattr(watch, "CONFIG_PATH", tmp_path / "config.yaml")
    monkeypatch.setenv("USAJOBS_API_KEY", "k")
    monkeypatch.setenv("USAJOBS_EMAIL", "me@example.com")
    monkeypatch.setenv("NTFY_TOPIC", "test-topic")
    sent = []
    monkeypatch.setattr(watch, "notify", lambda title, body, click=None, **k: sent.append((title, click)))
    monkeypatch.setattr(sys, "argv", ["watch.py"])
    with mock.patch.object(watch.requests.Session, "get", fake_get), \
         mock.patch.object(watch.requests.Session, "post", fake_post):
        ROUND["n"] = 0
        watch.main()
        assert sent == [], f"first run must not alert, got {sent}"
        state = json.loads((tmp_path / "seen.json").read_text())
        auto = [c for c in CFG["companies"] if c["type"] != "manual"]
        for c in auto:
            assert state["companies"][c["name"]]["seeded"], c["name"]

        ROUND["n"] = 1
        watch.main()

    titles = [t for t, _ in sent]
    out = capsys.readouterr().out
    print(out)
    # one alert per automated company, except where the new posting is filtered
    assert any("Mechanical Design Engineer" in t for t in titles)
    assert not any("Senior Mechanical" in t for t in titles)
    assert not any("ASIC" in t for t in titles)
    assert any(t.startswith("Meta Reality Labs: Mechanical Engineer, Reality Labs") for t in titles)
    assert any(t.startswith("Apple: Product Design Engineer") for t in titles)
    assert any(t.startswith("Google: Mechanical Engineer, Devices") for t in titles)
    assert any(t.startswith("USAJOBS (federal): General Engineer") for t in titles)
    assert any(t.startswith("Walt Disney Imagineering: Mechanical Engineer, Ride Systems") for t in titles)
    assert all(click and click.startswith("http") for _, click in sent if not _ is None)
    auto = [c for c in CFG["companies"] if c["type"] != "manual"]
    assert len(sent) == len(auto), (len(sent), len(auto))   # exactly one new match per board

    # third run with nothing new -> no alerts
    sent.clear()
    with mock.patch.object(watch.requests.Session, "get", fake_get), \
         mock.patch.object(watch.requests.Session, "post", fake_post):
        watch.main()
    assert sent == []


def test_failure_warning(tmp_path, monkeypatch):
    monkeypatch.setattr(watch, "STATE_PATH", tmp_path / "seen.json")
    sent = []
    monkeypatch.setattr(watch, "notify", lambda title, body, click=None, **k: sent.append((title, body)))
    monkeypatch.setattr(sys, "argv", ["watch.py", "--only", "SpaceX"])

    def boom(self, url, **kw):
        raise watch.requests.exceptions.ConnectTimeout("Connection to host timed out")
    with mock.patch.object(watch.requests.Session, "get", boom):
        for _ in range(watch.FAILS_BEFORE_WARNING + 3):
            watch.main()
    assert [t for t, _ in sent] == ["Job watcher: 1 site down (SpaceX)"]   # exactly once
    assert "not responding (timed out)" in sent[0][1] and "watcher is fine" in sent[0][1]

    # comes back -> one "back online" message
    sent.clear()
    with mock.patch.object(watch.requests.Session, "get", fake_get):
        watch.main()
        watch.main()
    assert [t for t, _ in sent] == ["Job watcher: back online (SpaceX)"]


def test_outage_is_one_grouped_message(tmp_path, monkeypatch):
    monkeypatch.setattr(watch, "STATE_PATH", tmp_path / "seen.json")
    sent = []
    monkeypatch.setattr(watch, "notify", lambda title, body, click=None, **k: sent.append((title, body)))
    monkeypatch.setattr(sys, "argv", ["watch.py", "--types", "jibe"])

    def boom(self, url, **kw):
        raise watch.requests.exceptions.ConnectTimeout("timed out")
    with mock.patch.object(watch.requests.Session, "get", boom):
        for _ in range(watch.FAILS_BEFORE_WARNING):
            watch.main()
    assert len(sent) == 1
    assert sent[0][0] == "Job watcher: 3 sites down (AMD, Rivian, Panasonic Avionics)"


def test_old_alerts_not_repeated(tmp_path, monkeypatch):
    # state written under the old rule: already alerted at 3 failures
    (tmp_path / "seen.json").write_text(json.dumps({"companies": {"SpaceX": {"seen": {}, "seeded": True, "fails": 4}}}))
    monkeypatch.setattr(watch, "STATE_PATH", tmp_path / "seen.json")
    sent = []
    monkeypatch.setattr(watch, "notify", lambda title, body, click=None, **k: sent.append(title))
    monkeypatch.setattr(sys, "argv", ["watch.py", "--only", "SpaceX"])

    def boom(self, url, **kw):
        raise watch.requests.exceptions.ConnectTimeout("timed out")
    with mock.patch.object(watch.requests.Session, "get", boom):
        for _ in range(5):
            watch.main()
    assert sent == []


def test_plain_reasons():
    assert "outage" in watch.plain_reason("ConnectTimeoutError: timed out")
    assert "429" in watch.plain_reason("HTTPError: 429 Client Error: Too Many Requests for url")
    assert "blocking" in watch.plain_reason("HTTPError: 403 Client Error: Forbidden")
    assert "server errors (502)" in watch.plain_reason("HTTPError: 502 Server Error: Bad Gateway")


def test_alert_cap(tmp_path, monkeypatch):
    monkeypatch.setattr(watch, "STATE_PATH", tmp_path / "seen.json")
    monkeypatch.setenv("NTFY_TOPIC", "t")
    monkeypatch.setenv("USAJOBS_API_KEY", "k"); monkeypatch.setenv("USAJOBS_EMAIL", "e")
    sent = []
    monkeypatch.setattr(watch, "notify", lambda title, body, click=None, **k: sent.append((title, body)))
    monkeypatch.setattr(sys, "argv", ["watch.py"])
    with mock.patch.object(watch.requests.Session, "get", fake_get), \
         mock.patch.object(watch.requests.Session, "post", fake_post):
        ROUND["n"] = 0; watch.main()
        ROUND["n"] = 1; watch.main()
    cap = CFG["max_alerts_per_run"]
    assert len(sent) == cap + 1
    assert sent[-1][0].endswith("more new jobs") and "http" in sent[-1][1]


def test_matches_held_until_topic_set(tmp_path, monkeypatch):
    monkeypatch.setattr(watch, "STATE_PATH", tmp_path / "seen.json")
    monkeypatch.delenv("NTFY_TOPIC", raising=False)
    sent = []
    monkeypatch.setattr(watch, "notify", lambda title, body, click=None, **k: sent.append(title))
    monkeypatch.setattr(sys, "argv", ["watch.py", "--only", "SpaceX"])
    with mock.patch.object(watch.requests.Session, "get", fake_get):
        ROUND["n"] = 0; watch.main()
        ROUND["n"] = 1; watch.main()          # no topic: match is not marked seen
        monkeypatch.setenv("NTFY_TOPIC", "t")
        sent.clear(); watch.main()            # topic added: the held match alerts now
    assert sent == ["SpaceX: Mechanical Design Engineer"]


FIT = watch.Fit(CFG)


def test_fit_rules():
    ok = lambda title, text: FIT.check(title, watch.clean_text(text))  # noqa: E731
    assert ok("Mechanical Engineer", "BS in ME and 1+ years of experience with CAD.")[0]
    assert ok("Mechanical Engineer", "Requires 2 years of relevant experience.")[0]
    v = ok("Mechanical Engineer", "Bachelor's degree and 5+ years of hardware design experience.")
    assert v == (False, "asks 5+ yrs experience")
    # lowest path wins: BS+5 or MS+2
    assert ok("Mechanical Engineer", "BS with 5+ years of experience, or MS with 2+ years of experience.")[0]
    # intern / new grad titles pass regardless of years text
    assert ok("Mechanical Engineering Intern", "Ideal candidates have 3+ years of experience.")[0]
    assert ok("New Grad Mechanical Engineer", "")[1] == "new-grad/intern role"
    # no years stated -> pass
    assert ok("Product Design Engineer", "Hands-on CNC experience.")[1] == "no years of experience listed"
    # clearance
    assert ok("Mechanical Engineer", "Active Secret clearance required.") == (False, "needs an active security clearance")
    assert ok("Mechanical Engineer", "Must currently hold an active TS/SCI clearance.")[0] is False
    assert ok("Mechanical Engineer", "Ability to obtain and maintain an active Secret clearance.")[0]
    assert ok("Mechanical Engineer", "An active Secret clearance is preferred.")[0]
    # PhD
    assert ok("Mechanical Engineer", "PhD required in mechanics.")[0] is False
    # not fooled by company age or dates
    assert ok("Mechanical Engineer", "For 20 years we have built rockets. Posted 2026.")[0]
    # federal grades
    assert FIT.check("General Engineer", "GS_LOW_GRADE=7 one year")[0]
    assert FIT.check("General Engineer", "GS_LOW_GRADE=12 one year") == (False, "starts at GS-12")
    # html / json-escaped text is cleaned
    assert ok("Mechanical Engineer", "<li>3\\u002B years of experience</li>")[0] is False


def test_too_senior_new_job_is_skipped(tmp_path, monkeypatch):
    monkeypatch.setattr(watch, "STATE_PATH", tmp_path / "seen.json")
    monkeypatch.setenv("NTFY_TOPIC", "t")
    sent = []
    monkeypatch.setattr(watch, "notify", lambda title, body, click=None, **k: sent.append((title, body)))
    monkeypatch.setattr(sys, "argv", ["watch.py", "--only", "Amazon"])

    def get(self, url, **kw):
        if "amazon.jobs" in url:
            d = [{"id_icims": "1", "title": "SDE", "normalized_location": "Seattle", "job_path": "/1"}]
            if ROUND["n"]:
                d += [{"id_icims": "2", "title": "Mechanical Engineer", "normalized_location": "Sunnyvale, CA",
                       "job_path": "/2", "basic_qualifications": "- 3+ years of hardware design experience"},
                      {"id_icims": "3", "title": "Mechanical Engineer, Robotics", "normalized_location": "Sunnyvale, CA",
                       "job_path": "/3", "basic_qualifications": "- 1+ years of mechanical design experience"}]
            return Resp({"jobs": d})
        return Resp(text="")
    with mock.patch.object(watch.requests.Session, "get", get):
        ROUND["n"] = 0; watch.main()
        ROUND["n"] = 1; watch.main()
    assert [t for t, _ in sent] == ["Amazon / Amazon Robotics: Mechanical Engineer, Robotics"]
    assert "Fit: asks 1+ yrs" in sent[0][1]
    state = json.loads((tmp_path / "seen.json").read_text())
    assert "2" in state["companies"]["Amazon / Amazon Robotics"]["seen"]   # skipped job won't come back


def test_mechanical_skills_rule():
    ee = ("We are looking for a Baseband Hardware Design Engineer to design RF front ends, schematic capture, "
          "PCB layout reviews, signal integrity, power integrity and board bring-up for modem products. " * 2)
    me = ("Design plastic and sheet metal enclosures in Creo, apply GD&T and tolerance stack-ups, run FEA, "
          "and work with suppliers on injection molding DFM for consumer products. " * 2)
    assert FIT.check("Hardware Design Engineer", ee) == (False, "no mechanical skills in the description")
    assert FIT.check("Product Design Engineer", me)[0]
    assert FIT.check("Product Design Engineer", "Short text")[0]   # too little text to judge -> pass
    assert watch.ME_SKILLS_RE.search(watch.clean_text("Experience with GD&amp;T"))

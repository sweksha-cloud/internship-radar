import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from radar.categories import ORDER, role_category
from radar.filters import Matcher, load_settings, us_verdict, detect_season
from radar.model import Posting, job_key, parse_board, role_key, terms_of, same_term
from radar.page import merge_repeats
from radar.sources import ats, hackernews, yc
from radar.state import State

ROOT = Path(__file__).resolve().parent.parent
FIX = Path(__file__).parent / "fixtures"


def settings(**overrides):
    s = load_settings(FIX / "settings.toml")
    for k, v in overrides.items():
        setattr(s, k, v)
    return s


class TitleFilters(unittest.TestCase):
    """Uses tests/fixtures/settings.toml, a fixed copy, so editing your real settings never breaks tests."""
    def setUp(self):
        self.m = Matcher(settings())

    def test_accepts_software_internships_of_any_kind(self):
        for t in ["Software Engineer Intern", "SWE Intern - Summer 2027", "Machine Learning Co-op (Spring 2027)",
                  "Backend Engineering Internship", "Data Science Intern", "Winter 2027 Software Co-Op",
                  "AI Research Intern", "Software Development Engineer in Test Intern"]:
            self.assertTrue(self.m.title_ok(t), t)

    def test_real_settings_accept_fde_titles(self):
        m = Matcher(load_settings(Path(__file__).resolve().parent.parent / "settings.toml"))
        for t in ["Forward Deployed Engineer Intern", "Forward Deployed Software Engineer Intern",
                  "FDE Intern", "Deployment Engineer Intern", "Implementation Engineer Intern",
                  "Customer Success Engineer Intern", "Integration Engineer Intern"]:
            self.assertTrue(m.title_ok(t), t)

    def test_rejects_non_internships_and_excluded(self):
        for t in ["Senior Software Engineer", "Internal Tools Engineer", "PhD Research Intern",
                  "Civil Engineering Intern", "Finance Reporting & Analytics Intern", "Hardware Engineering Intern",
                  "Marketing Intern", "Sales Intern", "Software Engineering Manager"]:
            self.assertFalse(self.m.title_ok(t), t)

    def test_short_keywords_need_whole_words(self):
        self.assertFalse(self.m.title_ok("HTML Email Intern"))      # 'ml' must not match inside 'html'
        self.assertTrue(self.m.title_ok("ML Intern"))

    def test_list_category_counts_as_a_role(self):
        self.assertTrue(self.m.title_ok("Intern - Team Alpha", category="Software"))
        self.assertFalse(self.m.title_ok("Intern - Team Alpha", category="Product"))

    def test_empty_role_list_accepts_every_internship(self):
        m = Matcher(settings(role_keywords=[]))
        self.assertTrue(m.title_ok("Biology Lab Intern"))

    def test_seasons(self):
        m = Matcher(settings(seasons=["Summer 2027"]))
        self.assertTrue(m.season_ok("Summer 2027"))
        self.assertFalse(m.season_ok("Fall 2026"))
        self.assertTrue(m.season_ok(None, "Software Intern"))   # unknown season is kept
        from datetime import date
        from radar.filters import season_is_past
        nov26 = date(2026, 11, 5)
        self.assertTrue(season_is_past("Summer 2026", nov26))
        self.assertTrue(season_is_past("Winter 2026", nov26))
        self.assertFalse(season_is_past("Fall 2026", nov26))
        self.assertFalse(season_is_past("Summer 2026, Summer 2027", nov26))
        self.assertFalse(season_is_past("Summer", nov26))
        self.assertFalse(season_is_past("Winter 2026, Spring", nov26))  # a season with no year: keep
        self.assertEqual(detect_season("SWE Intern - Summer '27"), "Summer 2027")
        self.assertEqual(detect_season("x", ["N/A"]), None)
        self.assertEqual(detect_season("x", ["Fall 2026", "Winter 2027"]), "Fall 2026, Winter 2027")


class Locations(unittest.TestCase):
    def test_us(self):
        for locs in [["San Jose, CA"], ["New York, NY"], ["US-MI-Detroit"], ["United States"], ["Remote - US"],
                     ["Seattle"], ["Austin, Texas"], ["London, ON", "Boston, MA"], ["Remote in USA"]]:
            self.assertEqual(us_verdict(locs), "us", locs)

    def test_remote_and_unknown(self):
        self.assertEqual(us_verdict(["Remote"]), "remote")
        self.assertEqual(us_verdict([]), "unknown")
        self.assertEqual(us_verdict([], remote_flag=True), "remote")

    def test_shorthand_and_provinces(self):
        self.assertEqual(us_verdict(["SF"]), "us")
        self.assertEqual(us_verdict(["South SF"]), "us")
        self.assertEqual(us_verdict(["Georgia"]), "us")
        self.assertEqual(us_verdict(["Mississauga, ON"]), "non_us")

    def test_non_us(self):
        for locs in [["Toronto, ON"], ["London, United Kingdom"], ["Bengaluru, India"], ["Remote - Canada"],
                     ["Berlin"], ["Vancouver, BC"]]:
            self.assertEqual(us_verdict(locs), "non_us", locs)

    def test_include_and_exclude_places(self):
        m = Matcher(settings(include_places=["CA", "WA", "Remote"]))
        self.assertTrue(m.location_ok(["San Jose, CA"])[0])
        self.assertTrue(m.location_ok(["SF"])[0])                  # shorthand city counts as CA
        self.assertTrue(m.location_ok(["Austin, TX", "Seattle, WA"])[0])  # any one location is enough
        self.assertTrue(m.location_ok(["Remote - US"])[0])
        self.assertFalse(m.location_ok(["Mequon, WI"])[0])
        self.assertFalse(m.location_ok(["Washington, DC"])[0])     # DC is not WA
        m = Matcher(settings(exclude_places=["WI", "Texas"]))
        self.assertFalse(m.location_ok(["Mequon, WI"])[0])
        self.assertFalse(m.location_ok(["Austin, Texas"])[0])
        self.assertTrue(m.location_ok(["Austin, TX", "New York, NY"])[0])  # NY location still OK
        self.assertTrue(m.location_ok(["Palo Alto, CA"])[0])

    def test_settings_switches(self):
        m = Matcher(settings(allow_remote=False))
        self.assertEqual(m.location_ok(["Remote"]), (False, "Remote"))
        self.assertEqual(m.location_ok(["Palo Alto, CA"]), (True, "US"))


class UrlIdentity(unittest.TestCase):
    def test_boards(self):
        self.assertEqual(parse_board("https://job-boards.greenhouse.io/axon/jobs/7245404003"), ("greenhouse", "axon"))
        self.assertEqual(parse_board("https://boards.greenhouse.io/embed/job_app?for=Stripe&token=1"), ("greenhouse", "stripe"))
        self.assertEqual(parse_board("https://jobs.lever.co/palantir/abc-123"), ("lever", "palantir"))
        self.assertEqual(parse_board("https://jobs.ashbyhq.com/ramp/abc"), ("ashby", "ramp"))
        self.assertEqual(parse_board("https://pae.wd1.myworkdayjobs.com/en-US/amentum_careers/job/US-MI/Intern_R1"),
                         ("workday", "pae.wd1/amentum_careers"))
        self.assertEqual(parse_board("https://wd5.myworkdaysite.com/recruiting/acme/External/job/X/Intern_R9"),
                         ("workday", "site:wd5/acme/External"))
        self.assertEqual(parse_board("https://intel.wd1.myworkdayjobs.com/en-us/External/job/X/Intern_JR1"),
                         ("workday", "intel.wd1/External"))  # lowercase language code is not the board
        self.assertIsNone(parse_board("https://www.metacareers.com/jobs/1"))

    def test_same_job_same_key_across_sources(self):
        self.assertEqual(job_key("https://job-boards.greenhouse.io/stripe/jobs/123?utm_source=Simplify"),
                         job_key("https://stripe.com/jobs/search?gh_jid=123"))
        self.assertEqual(job_key("https://copart.wd12.myworkdayjobs.com/copart/job/Dallas-TX/SWE-Intern_JR1"),
                         job_key("https://copart.wd12.myworkdayjobs.com/en-US/copart/job/Dallas-TX/SWE-Intern_JR1/apply"))

    def test_workday_server_grouping(self):
        self.assertEqual(ats._wd_server("nvidia.wd5/NVIDIAExternalCareerSite"), "wd5")
        self.assertEqual(ats._wd_server("site:wd3/acme/External"), "wd3")
        self.assertIs(ats._wd_slot("a.wd5/X"), ats._wd_slot("b.wd5/Y"))

    def test_workday_api_urls(self):
        self.assertEqual(ats.workday_urls("nvidia.wd5/NVIDIAExternalCareerSite")[0],
                         "https://nvidia.wd5.myworkdayjobs.com/wday/cxs/nvidia/NVIDIAExternalCareerSite/jobs")
        self.assertEqual(ats.workday_urls("site:wd5/acme/External")[0],
                         "https://wd5.myworkdaysite.com/wday/cxs/acme/External/jobs")


class Parsers(unittest.TestCase):
    def load(self, name):
        return json.loads((FIX / name).read_text())

    def test_greenhouse(self):
        ps = ats.parse_greenhouse("acme", self.load("greenhouse.json"))
        self.assertEqual(len(ps), 2)
        self.assertEqual(ps[0].title, "Software Engineer Intern, Summer 2027")
        self.assertEqual(ps[0].locations, ["San Francisco, CA", "New York, NY"])
        self.assertTrue(ps[0].posted_at.startswith("2026-11-04"))
        self.assertIn("gh_jid=4001", ps[1].url)  # company-domain URL keeps the job id

    def test_lever(self):
        ps = ats.parse_lever("acme", self.load("lever.json"))
        self.assertEqual(ps[0].title, "Backend Intern")
        self.assertTrue(ps[0].remote)
        self.assertEqual(ps[0].locations, ["Remote - US"])

    def test_ashby(self):
        ps = ats.parse_ashby("acme", self.load("ashby.json"))
        self.assertEqual(len(ps), 1)  # unlisted job dropped
        self.assertIn("United States", ps[0].locations)

    def test_workday(self):
        ps = ats.parse_workday("acme.wd5/External", self.load("workday.json"), "https://acme.wd5.myworkdayjobs.com/External")
        self.assertEqual(ps[0].url, "https://acme.wd5.myworkdayjobs.com/External/job/Austin-TX/Software-Intern_R100")
        self.assertIsNotNone(ps[0].posted_at)
        age = datetime.now(timezone.utc) - datetime.fromisoformat(ps[2].posted_at)
        self.assertGreaterEqual(age.days, 29)  # "Posted 30+ Days Ago" is old, so it never alerts

    def test_hn_comment(self):
        p = hackernews.parse_comment({"id": 5, "time": 1793800000,
            "text": "Acme Robotics | Software Engineering Intern | Boston, MA | Onsite<p>We build robots..."})
        self.assertEqual(p.company, "Acme Robotics")
        self.assertEqual(p.title, "Software Engineering Intern")
        self.assertEqual(p.locations, ["Boston, MA", "Onsite"])
        self.assertIsNone(hackernews.parse_comment({"id": 6, "text": "Acme | Senior Engineer | Remote"}))

    def test_yc_links_and_json(self):
        page = '<a href="/companies/acme/jobs/AbC1-software-engineer-intern">Software Engineer Intern</a>'
        ps = yc.parse_yc_html(page)
        self.assertEqual(ps[0].company, "Acme")
        blob = json.dumps({"props": {"jobs": [{"id": 9, "title": "ML Intern", "companyName": "Beta",
                                               "url": "/companies/beta/jobs/9-ml-intern", "location": "Remote"}]}})
        import html as h
        ps = yc.parse_yc_html(f'<div data-page="{h.escape(blob)}"></div>')
        self.assertEqual((ps[0].company, ps[0].title), ("Beta", "ML Intern"))

    def test_yc_internships_page(self):
        """ycombinator.com/internships: listings and season come in the page's data-page JSON."""
        import html as h
        jobs = [{"id": 80505, "title": "Intern", "type": "Internship", "companyName": "Aravolta",
                 "url": "/companies/aravolta/jobs/xNqAuCd-intern", "location": "San Francisco, CA, US / Remote (US)"},
                {"id": 80430, "title": "Software Engineer Intern (Fall 2025/Summer 2026)", "type": "Internship",
                 "companyName": "Reacher", "url": "/companies/reacher/jobs/HxPjZJm-software-engineer-intern",
                 "location": "San Francisco, CA, US / Los Angeles, CA, US"},
                {"id": 1, "title": "Founding Engineer", "type": "Full-time", "companyName": "Gamma",
                 "url": "/companies/gamma/jobs/1-founding-engineer", "location": "New York, NY, US"}]
        data = json.dumps({"component": "InternshipsPage", "props": {"season": "Summer 2027", "jobPostings": jobs}})
        ps = yc.parse_yc_html(f'<div id="app" data-page="{h.escape(data)}"></div>')
        self.assertEqual([p.company for p in ps], ["Aravolta", "Reacher", "Gamma"])
        self.assertEqual(ps[0].title, "Intern")
        self.assertEqual(ps[0].url, "https://www.ycombinator.com/companies/aravolta/jobs/xNqAuCd-intern")
        self.assertEqual(ps[0].locations, ["San Francisco, CA, US", "Remote (US)"])
        self.assertTrue(ps[0].remote)
        self.assertEqual(ps[1].season, "Summer 2027")      # YC lists it for Summer 2027 whatever the old title says
        self.assertIsNone(ps[2].season)                    # full-time roles get no season (and the scanner skips them)

    def test_yc_internships_page_is_read_first(self):
        self.assertEqual(yc.PAGES[0], "https://www.ycombinator.com/internships")


class YCLabels(unittest.TestCase):
    def setUp(self):
        from radar.sources.yc_directory import build_index
        self.idx = build_index([
            {"name": "Stripe", "slug": "stripe", "website": "https://stripe.com", "batch": "Summer 2009", "team_size": 7000, "status": "Public"},
            {"name": "Voyager", "slug": "voyager-2", "website": "https://voyager.dev", "batch": "Fall 2026", "team_size": 6, "status": "Active"},
            {"name": "Exa", "slug": "exa", "website": "https://exa.ai", "batch": "Summer 2021", "team_size": 75, "status": "Active"},
            {"name": "Rarebird", "former_names": ["Revel"], "slug": "rarebird", "batch": "Summer 2020", "team_size": 5, "status": "Active"},
            {"name": "Gone", "slug": "gone", "batch": "Winter 2010", "team_size": 1, "status": "Inactive"},
        ])

    def test_labels(self):
        from radar.sources.yc_directory import lookup, short_batch
        self.assertEqual(short_batch("Spring 2025"), "X25")
        self.assertEqual(lookup(self.idx, "Stripe")["b"], "S09")                   # big: name is enough
        self.assertEqual(lookup(self.idx, "Exa", "ashby:exa")["b"], "S21")         # small: board confirms
        self.assertIsNone(lookup(self.idx, "Voyager Technologies", "greenhouse:voyagertechnologiesinc"))
        self.assertIsNone(lookup(self.idx, "Exa", "greenhouse:exaconsulting"))   # same name, other company
        self.assertIsNone(lookup(self.idx, "Exa"))                                # nothing to confirm with
        self.assertIsNone(lookup(self.idx, "Revel", "ashby:revel"))               # former names don't count
        self.assertIsNone(lookup(self.idx, "Gone", "ashby:gone"))                 # inactive companies skipped
        self.assertEqual(lookup(self.idx, "Exa", url="https://jobs.ashbyhq.com/exa/123")["b"], "S21")


class YCBoardFinder(unittest.TestCase):
    def test_candidates_and_probe(self):
        from radar.sources.yc_directory import board_candidates, probe_company
        c = {"n": "Exa Labs", "s": "exa-labs", "w": "exa"}
        self.assertEqual(board_candidates(c), ["exa-labs", "exalabs", "exa"])
        calls = []

        def ashby(board, **kw):
            calls.append(("ashby", board))
            if board == "exa":
                return ["job"]
            raise OSError("404")

        def empty(board, **kw):
            calls.append(("other", board))
            return []   # a board with no open jobs doesn't count

        boards, n = probe_company(c, {"ashby": ashby, "greenhouse": empty, "lever": empty})
        self.assertEqual(boards, ["ashby:exa"])
        self.assertEqual(n, len(calls))


class WorkdayLocations(unittest.TestCase):
    def test_vague_locations_replaced_once(self):
        from radar.state import _vague
        self.assertTrue(_vague(["2 Locations"]))
        self.assertFalse(_vague(["Austin, TX"]))
        with tempfile.TemporaryDirectory() as d:
            s = State(d)
            p = Posting(company="Acme", title="Software Intern", url="https://acme.wd5.myworkdayjobs.com/X/job/Y/SWE_R1",
                        source="workday", locations=["2 Locations"])
            k, _ = s.upsert(p, "workday:acme.wd5/X", "t1", False)
            p.locations = ["Austin, TX", "Remote"]
            s.upsert(p, "workday:acme.wd5/X", "t2", False)
            self.assertEqual(s.records[k]["locations"], ["Austin, TX", "Remote"])

    def test_detail_url(self):
        from unittest import mock
        seen = {}

        def fake(url, **kw):
            seen["url"] = url
            return {"jobPostingInfo": {"location": "Milwaukee, WI", "additionalLocations": ["Mayfield Heights, OH"],
                                       "country": {"descriptor": "United States of America"}}}
        with mock.patch.object(ats, "fetch_json", side_effect=fake):
            locs = ats.workday_detail_locations("rok.wd1/External", "https://rok.wd1.myworkdayjobs.com/External/job/X/Firmware-Intern_R1")
        self.assertEqual(seen["url"], "https://rok.wd1.myworkdayjobs.com/wday/cxs/rok/External/job/X/Firmware-Intern_R1")
        self.assertEqual(locs, ["Milwaukee, WI", "Mayfield Heights, OH", "United States of America"])


class StateBehavior(unittest.TestCase):
    def p(self, url="https://job-boards.greenhouse.io/acme/jobs/1", title="Software Intern", source="greenhouse"):
        return Posting(company="Acme", title=title, url=url, source=source, locations=["Austin, TX"])

    def test_dedupes_list_and_direct_board(self):
        with tempfile.TemporaryDirectory() as d:
            s = State(d)
            k1, new1 = s.upsert(self.p(url="https://job-boards.greenhouse.io/acme/jobs/1?utm_source=Simplify",
                                       source="list:Simplify"), "list:Simplify", "2026-11-05T00:00:00+00:00", False)
            k2, new2 = s.upsert(self.p(), "greenhouse:acme", "2026-11-05T03:00:00+00:00", False)
            self.assertTrue(new1)
            self.assertFalse(new2)
            self.assertEqual(k1, k2)
            r = s.records[k1]
            self.assertEqual(r["url"], "https://job-boards.greenhouse.io/acme/jobs/1")   # direct link preferred
            self.assertEqual(set(r["first_seen_by"]), {"list:Simplify", "greenhouse:acme"})

    def test_dedupes_by_company_and_title_when_urls_differ(self):
        with tempfile.TemporaryDirectory() as d:
            s = State(d)
            s.upsert(self.p(url="https://go.vansh.nyc/abc", source="list:vanshb03"), "list:vanshb03", "t1", False)
            _, new = s.upsert(self.p(), "greenhouse:acme", "t2", False)
            self.assertFalse(new)

    def test_closed_when_every_source_drops_it(self):
        with tempfile.TemporaryDirectory() as d:
            s = State(d)
            k, _ = s.upsert(self.p(), "greenhouse:acme", "t1", False)
            s.mark_closed({"greenhouse:acme"}, "t2")
            self.assertTrue(s.records[k]["closed"])

    def test_not_closed_if_a_source_was_not_checked(self):
        with tempfile.TemporaryDirectory() as d:
            s = State(d)
            k, _ = s.upsert(self.p(), "greenhouse:acme", "t1", False)
            s.mark_closed(set(), "t2")
            self.assertFalse(s.records[k]["closed"])

    def test_save_and_reload(self):
        with tempfile.TemporaryDirectory() as d:
            s = State(d)
            s.upsert(self.p(), "greenhouse:acme", "t1", False)
            s.meta["runs"] = 1
            s.save()
            s2 = State(d)
            self.assertEqual(len(s2.records), 1)
            self.assertFalse(s2.first_run)


class Repeats(unittest.TestCase):
    """The same role worded differently should be one posting; different terms stay separate."""
    def test_role_key_ignores_wording(self):
        same = [("Software Engineer Intern - Backend", "Software Engineering Intern, Backend"),
                ("Security Engineering Intern", "Security Engineering Intern (Summer 2027)"),
                ("GNC Software Engineer Intern", "Software Engineering Intern, GNC"),
                ("Backend Engineer Intern", "Backend Engineer Intern - Backend Engineering"),
                ("SWE Intern", "Software Engineer Internship")]
        for a, b in same:
            self.assertEqual(role_key("Acme", a), role_key("Acme", b), (a, b))
        for a, b in [("Software Engineer Intern - Backend", "Software Engineer Intern - Frontend"),
                     ("Software Engineer Intern", "Software Engineer Co-op"),
                     ("Data Science Intern", "Data Engineer Intern")]:
            self.assertNotEqual(role_key("Acme", a), role_key("Acme", b), (a, b))
        self.assertNotEqual(role_key("Acme", "SWE Intern"), role_key("Other", "SWE Intern"))

    def test_terms(self):
        self.assertEqual(terms_of(None, "SWE Intern (Summer 2027)"), ["Summer"])
        self.assertEqual(terms_of("Fall 2026, Spring 2027", "Intern"), ["Spring", "Fall"])
        self.assertEqual(terms_of(None, "Software Co-Op, Autumn"), ["Fall", "Co-op"])
        self.assertEqual(terms_of(None, "Software Engineer Intern"), [])
        self.assertTrue(same_term(["Summer"], []))
        self.assertTrue(same_term(["Summer", "Fall"], ["Fall"]))
        self.assertFalse(same_term(["Summer"], ["Winter"]))

    def p(self, title, url, source="greenhouse"):
        return Posting(company="Acme", title=title, url=url, source=source, locations=["Austin, TX"])

    def test_reworded_repeat_is_not_new(self):
        with tempfile.TemporaryDirectory() as d:
            s = State(d)
            k1, _ = s.upsert(self.p("Software Engineer Intern - Backend", "https://go.vansh.nyc/a", "list:vanshb03"), "list:vanshb03", "t1", False)
            k2, new = s.upsert(self.p("Software Engineering Intern, Backend (Summer 2027)",
                                      "https://job-boards.greenhouse.io/acme/jobs/9"), "greenhouse:acme", "t2", False)
            self.assertFalse(new)
            self.assertEqual(k1, k2)
            self.assertEqual(s.records[k1]["url"], "https://job-boards.greenhouse.io/acme/jobs/9")

    def test_summer_and_winter_stay_separate(self):
        with tempfile.TemporaryDirectory() as d:
            s = State(d)
            s.upsert(self.p("Flight Software Intern (Summer 2027)", "https://job-boards.greenhouse.io/acme/jobs/1"), "greenhouse:acme", "t1", False)
            _, new = s.upsert(self.p("Flight Software Intern (Winter 2027)", "https://job-boards.greenhouse.io/acme/jobs/2"), "greenhouse:acme", "t1", False)
            self.assertTrue(new)

    def test_page_merges_repeats_already_stored(self):
        def row(k, t, f, tm, src):
            return {"k": k, "c": "Acme", "t": t, "u": "u" + k, "l": "Austin, TX", "f": f, "tm": tm, "src": [src],
                    "rk": role_key("Acme", t), "yc": "", "ycu": "", "p": "", "st": False}
        rows = merge_repeats([row("b", "Software Engineering Intern, Backend", "2", ["Not stated"], "Greenhouse"),
                              row("a", "Software Engineer Intern - Backend", "1", ["Summer"], "Simplify"),
                              row("c", "Software Engineer Intern - Backend", "3", ["Winter"], "Greenhouse")])
        self.assertEqual([r["k"] for r in rows], ["a", "c"])
        self.assertEqual(rows[0]["dk"], ["b"])
        self.assertEqual(rows[0]["src"], ["Greenhouse", "Simplify"])


class YCCompanyPages(unittest.TestCase):
    def page(self, jobs):
        import html as h
        data = json.dumps({"component": "WaasShowJobsPage", "props": {"jobPostings": jobs}})
        return f'<div id="app" data-page="{h.escape(data)}"></div>'

    def test_keeps_internships_only(self):
        jobs = [{"title": "Software Engineering Intern (Summer 2027)", "type": "Internship", "companyName": "Acme",
                 "url": "/companies/acme/jobs/abc-swe-intern", "location": "San Francisco, CA, US / Remote (US)"},
                {"title": "Account Executive", "type": "Full-time", "companyName": "Acme",
                 "url": "/companies/acme/jobs/def-ae", "location": "New York, NY, US"},
                {"title": "Software Engineer", "type": "Internship", "companyName": "Acme",
                 "url": "/companies/acme/jobs/ghi-swe", "location": ""}]
        ps = yc.parse_company_jobs(self.page(jobs), "Acme")
        self.assertEqual([p.title for p in ps], ["Software Engineering Intern (Summer 2027)", "Software Engineer (Internship)"])
        self.assertEqual(ps[0].url, "https://www.ycombinator.com/companies/acme/jobs/abc-swe-intern")
        self.assertEqual(ps[0].locations, ["San Francisco, CA, US", "Remote (US)"])
        self.assertTrue(ps[0].remote)

    def test_changed_page_is_an_error_not_silence(self):
        with self.assertRaises(Exception):
            yc.parse_company_jobs("<html>nothing here</html>", "Acme")


class YCThrottling(unittest.TestCase):
    def test_stops_reading_pages_after_429s(self):
        from unittest import mock
        from radar import main as rmain
        from radar.http import FetchError
        with tempfile.TemporaryDirectory() as d:
            hiring = [{"s": f"co{i}", "n": f"Co {i}"} for i in range(60)]
            Path(d, "yc_hiring.json").write_text(json.dumps(hiring))
            state = State(d)
            calls = []

            def throttled(slug, company):
                calls.append(slug)
                raise FetchError("HTTP 429")

            with mock.patch.object(rmain.yc, "fetch_company_jobs", side_effect=throttled):
                res = rmain.check_yc_pages(state, lambda postings, sid: 0, workers=1)
        self.assertEqual(len(calls), rmain.YC_PAGE_STOP_AFTER_429)
        self.assertEqual(res["pages_read"], 0)
        self.assertIn("throttling", res["note"])


class RoleCategories(unittest.TestCase):
    """The page's role buttons: each posting gets exactly one type, checked in a fixed order."""
    def test_each_type(self):
        cases = {
            "Software Engineer Intern": "SWE",
            "Fullstack Engineer, Applications Engineering": "SWE",
            "Site Reliability Engineer Intern": "DevOps/SRE",
            "Backend Engineer, Infrastructure Engineering": "DevOps/SRE",
            "Platform Engineering Intern": "DevOps/SRE",
            "System Development Engineer Intern/Co-op, ROBOTICS": "DevOps/SRE",
            "Machine Learning Engineer Intern": "AI/ML",
            "SDE Intern, Machine Learning/Automated Reasoning": "AI/ML",
            "Solutions Architect Intern, AWSI": "Solutions",
            "Forward Deployed Engineer Intern": "FDE",
            "Forward Deployed AI Engineer Intern": "FDE",
            "FDE Intern (Summer 2027)": "FDE",
            "Deployment Engineer Intern": "FDE",
            "Implementation Engineer Intern": "FDE",
            "Security Engineer Internship": "Security",
            "Data Engineer Internship": "Data",
            "Software Engineer, Data Platforms": "Data",
            "Product Manager Intern": "PM",
            "Associate Product Manager Intern": "PM",
            "Technical Program Manager Intern": "PM",
            "AI Product Manager Intern": "PM",
            "AI Intern": "AI/ML",
        }
        for title, want in cases.items():
            self.assertEqual(role_category(title), want, title)

    def test_order_wins_when_two_fit(self):
        self.assertEqual(role_category("Security Engineer, Cloud Platform"), "Security")
        self.assertEqual(role_category("ML Platform Engineer Intern"), "AI/ML")
        self.assertEqual(role_category("Data Infrastructure Intern"), "Data")

    def test_short_words_need_whole_words(self):
        # "ai" inside "maintain" or "ml" inside "html" must not count
        self.assertEqual(role_category("HTML Email Developer Intern"), "SWE")
        self.assertEqual(role_category("Maintainability Tools Intern"), "SWE")

    def test_every_type_has_a_button(self):
        self.assertEqual(sorted(ORDER), sorted({"SWE", "FDE", "DevOps/SRE", "AI/ML", "PM", "Solutions", "Security", "Data"}))


class YourSettingsFile(unittest.TestCase):
    def test_settings_file_is_valid(self):
        s = load_settings(ROOT / "settings.toml")
        self.assertTrue(s.internship_keywords, "internship_keywords can't be empty")
        Matcher(s).title_ok("Software Engineer Intern")


class EndToEnd(unittest.TestCase):
    """Runs a full scan with fake sources: the first scan must stay quiet, the second must alert."""

    def test_first_scan_quiet_then_alerts_on_new(self):
        from unittest import mock
        from radar import main as radar_main
        from radar.sources import lists

        now = datetime.now(timezone.utc)
        gh = {"jobs": [{"id": 1, "title": "Software Engineer Intern", "absolute_url": "https://job-boards.greenhouse.io/acme/jobs/1",
                        "location": {"name": "Austin, TX"}, "first_published": (now - timedelta(days=10)).isoformat()}]}
        sent = []

        def offline(board, **kw):
            raise OSError("offline in tests")

        with tempfile.TemporaryDirectory() as d, \
             mock.patch.object(lists, "fetch_list", return_value=([], None)), \
             mock.patch.dict(radar_main.FETCHERS, {"greenhouse": lambda b, **kw: ats.parse_greenhouse(b, gh) if b == "acme" else [],
                                                  "lever": offline, "ashby": offline, "workday": offline}), \
             mock.patch.object(radar_main, "send_alerts", side_effect=lambda new, url, mx: sent.append(list(new)) or len(new)), \
             mock.patch.object(radar_main.yc, "fetch_yc", return_value=[]), \
             mock.patch.object(radar_main.hackernews, "latest_thread_id", return_value=None), \
             mock.patch.object(radar_main.yc_directory, "fetch_directory", return_value=({}, None)), \
             mock.patch.object(radar_main.yc_directory, "fetch_hiring", return_value=([], None)):
            cfg = Path(d) / "settings.toml"
            cfg.write_text((FIX / "settings.toml").read_text().replace('always_check = [', 'always_check = ["greenhouse:acme", ').replace(
                '"greenhouse:stripe"', '"greenhouse:acme2"'))
            args = ["--state", f"{d}/state", "--site", f"{d}/site", "--settings", str(cfg)]
            radar_main.main(args)
            self.assertEqual(sent, [[]])  # first scan: everything already open, no alerts
            gh["jobs"].append({"id": 2, "title": "ML Intern", "absolute_url": "https://job-boards.greenhouse.io/acme/jobs/2",
                               "location": {"name": "Remote - US"}, "first_published": now.isoformat()})
            gh["jobs"].append({"id": 3, "title": "Marketing Intern", "absolute_url": "https://job-boards.greenhouse.io/acme/jobs/3",
                               "location": {"name": "Austin, TX"}, "first_published": now.isoformat()})
            radar_main.main(args)
            self.assertEqual([r["title"] for r in sent[1]], ["ML Intern"])  # marketing filtered out by settings
            page = (Path(d) / "site" / "index.html").read_text()
            self.assertIn("ML Intern", page)
            self.assertNotIn("Marketing Intern", page)
            for text in ('data-v="done"', 'data-v="dismissed"', 'data-a="dismiss"', "radarDismissed"):
                self.assertIn(text, page)  # Done / Dismissed tabs and the Dismiss button



class BoardTimeBudget(unittest.TestCase):
    """Out of time: boards are skipped (not counted as failures) and the scan still saves."""

    def test_skips_boards_when_out_of_time(self):
        from unittest import mock
        from radar import main as radar_main
        from radar.sources import lists
        called = []

        def fetcher(board, **kw):
            called.append(board)
            return []

        with tempfile.TemporaryDirectory() as d, \
             mock.patch.object(radar_main, "BOARD_PHASE_MINUTES", 0), \
             mock.patch.object(lists, "fetch_list", return_value=([], None)), \
             mock.patch.dict(radar_main.FETCHERS, {k: fetcher for k in radar_main.FETCHERS}), \
             mock.patch.object(radar_main, "send_alerts", return_value=0), \
             mock.patch.object(radar_main.yc, "fetch_yc", return_value=[]), \
             mock.patch.object(radar_main.hackernews, "latest_thread_id", return_value=None), \
             mock.patch.object(radar_main.yc_directory, "fetch_directory", return_value=({}, None)), \
             mock.patch.object(radar_main.yc_directory, "fetch_hiring", return_value=([], None)):
            radar_main.main(["--state", f"{d}/state", "--site", f"{d}/site", "--settings", str(FIX / "settings.toml")])
            health = json.loads(Path(d, "state", "health.json").read_text())
            meta = json.loads(Path(d, "state", "meta.json").read_text())
        self.assertEqual(called, [])
        self.assertTrue(any(s.get("skipped") for s in health["sources"].values()))
        self.assertEqual(meta["fail_counts"], {})

    def test_stops_a_server_that_keeps_failing(self):
        from unittest import mock
        from radar import main as radar_main
        from radar.sources import lists
        called = []

        def down(board, **kw):
            called.append(board)
            raise OSError("timed out")

        boards = {f"lever:co{i}": f"Co {i}" for i in range(60)}
        with tempfile.TemporaryDirectory() as d, \
             mock.patch.object(lists, "fetch_list", return_value=([], None)), \
             mock.patch.object(lists, "discover_boards", return_value=boards), \
             mock.patch.dict(radar_main.FETCHERS, {k: (down if k == "lever" else (lambda b, **kw: [])) for k in radar_main.FETCHERS}), \
             mock.patch.object(radar_main, "send_alerts", return_value=0), \
             mock.patch.object(radar_main.yc, "fetch_yc", return_value=[]), \
             mock.patch.object(radar_main.hackernews, "latest_thread_id", return_value=None), \
             mock.patch.object(radar_main.yc_directory, "fetch_directory", return_value=({}, None)), \
             mock.patch.object(radar_main.yc_directory, "fetch_hiring", return_value=([], None)):
            radar_main.main(["--state", f"{d}/state", "--site", f"{d}/site", "--settings", str(FIX / "settings.toml"),
                             "--workers", "1"])
            health = json.loads(Path(d, "state", "health.json").read_text())
        self.assertEqual(len(called), radar_main.SERVER_STOP_AFTER_FAILS)
        self.assertIn("kept failing", health["sources"]["lever"]["note"])


class TestCleanup(unittest.TestCase):
    def test_started_seasons(self):
        from datetime import date
        from radar.filters import season_has_started
        today = date(2026, 11, 27)
        self.assertTrue(season_has_started("Fall 2026", today))
        self.assertFalse(season_has_started("Summer 2027", today))
        self.assertFalse(season_has_started("Fall 2026, Winter 2027", today))
        self.assertFalse(season_has_started("Summer", today))  # no year: can't tell

    def test_sent_away(self):
        from radar.linkcheck import _sent_away
        self.assertTrue(_sent_away("https://x.breezy.hr/p/abc-intern", "https://x.breezy.hr/"))
        self.assertTrue(_sent_away("https://job-boards.greenhouse.io/a/jobs/1",
                                   "https://job-boards.greenhouse.io/a?error=true"))
        self.assertFalse(_sent_away("https://careers.x.com/jobs/33748?icims=1",
                                    "https://careers.x.com/careers-home/jobs/33748?icims=1"))
        self.assertFalse(_sent_away("https://go.vansh.nyc/1aL", "https://www.tesla.com/careers/search/job/1"))

    def test_link_hidden_after_two_dead_scans(self):
        from radar.linkcheck import check_links
        recs = {
            "a": {"url": "https://a/1", "seen_by": {"list:Simplify": "t"}},
            "b": {"url": "https://b/1", "seen_by": {"greenhouse:b": "t1"}},  # its board lists it in every scan: never checked
            "c": {"url": "https://c/1", "seen_by": {"list:Simplify": "t"}},
        }
        status = {"https://a/1": "dead", "https://c/1": "unknown"}
        check_links(recs, "t1", status_fn=lambda u: status[u])
        self.assertFalse(recs["a"].get("dead_link"))
        recs["b"]["seen_by"]["greenhouse:b"] = "t2"
        check_links(recs, "t2", status_fn=lambda u: status[u])
        self.assertTrue(recs["a"]["dead_link"])
        self.assertNotIn("link_checked", recs["b"])
        self.assertFalse(recs["c"].get("dead_link"))


class OldPostingsTest(unittest.TestCase):
    def test_title_naming_a_past_season_is_old_whatever_the_source_says(self):
        from datetime import date
        from radar.filters import title_is_past
        jan27 = date(2027, 1, 2)
        for title, past in [("Full Stack Engineer, Intern Summer 2026", True), ("Software Engineer Intern (Fall 2025/Summer 2026)", True),
                            ("Software Intern Summer '26", True), ("Intern, Summer 2026 or Summer 2027", False),
                            ("Intern Summer 2027", False), ("Software Intern", False), ("Spring Boot Intern", False)]:
            self.assertEqual(title_is_past(title, jan27), past, title)

    def test_workday_links_are_asked_where_the_page_gets_its_text(self):
        from radar.linkcheck import workday_api
        want = "https://acme.wd1.myworkdayjobs.com/wday/cxs/acme/Careers/job/Austin/Intern_R1"
        self.assertEqual(workday_api("https://acme.wd1.myworkdayjobs.com/en-US/Careers/job/Austin/Intern_R1/apply"), want)
        self.assertEqual(workday_api("https://acme.wd1.myworkdayjobs.com/Careers/job/Austin/Intern_R1?x=1"), want)
        self.assertIsNone(workday_api("https://acme.wd1.myworkdayjobs.com/Careers"))
        self.assertIsNone(workday_api("https://jobs.lever.co/acme/job/1"))

    def test_only_clear_workday_answers_count_as_closed(self):
        import io
        import urllib.error
        from unittest import mock
        from radar.linkcheck import workday_status
        for code, body, want in [(403, b'{"errorCode":"S22"}', "dead"), (403, b"blocked", "unknown"), (404, b"", "dead"),
                                 (429, b"", "unknown"), (500, b"", "unknown")]:
            err = urllib.error.HTTPError("u", code, "", {}, io.BytesIO(body))
            with mock.patch("urllib.request.urlopen", side_effect=err):
                self.assertEqual(workday_status("https://x"), want, code)

    def test_a_job_its_board_dropped_is_checked_even_if_a_list_keeps_it(self):
        from radar.linkcheck import needs_check
        r = {"url": "https://x/1", "seen_by": {"workday:acme": "t1", "list:simplify": "t2"}}
        self.assertTrue(needs_check(r, "t2"))
        self.assertFalse(needs_check({**r, "seen_by": {"workday:acme": "t2"}}, "t2"))


if __name__ == "__main__":
    unittest.main()

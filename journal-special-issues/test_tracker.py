import importlib.util
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parent
SPEC = importlib.util.spec_from_file_location("tracker", ROOT / "check-sources.py")
tracker = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = tracker
SPEC.loader.exec_module(tracker)
TODAY = "2026-12-10"
HTML = (ROOT / "index.html").read_text(encoding="utf-8")


def table(title, journal="MIS Quarterly", deadline="1 Jul 2027<br>First full submission<br>1 Feb 2027: extended abstract (required)"):
    return f"""<table><tr><td>{deadline}</td><td>{journal}</td>
        <td><a href="https://misq.umn.edu/pages/new-call">{title}</a></td><td>Guest Editor</td></tr></table>"""


def fixture(markup):
    def fetch(url):
        if url == tracker.AOM:
            return tracker.Document(markup).root, None
        return None, 403
    return fetch


class DiscoveryTests(unittest.TestCase):
    def test_fallback_discovers_and_updates_one_record_after_publisher_403(self):
        title = "New directions for information systems"
        original, report = tracker.run(HTML, TODAY, fixture(table(title)))
        added = next(c for c in tracker.records(original, "CALLS") if c["title"] == title)
        self.assertEqual(added["sourceUrl"], tracker.AOM)
        self.assertEqual(added["close"], "2027-07-01")
        self.assertEqual(added["step"]["date"], "2027-02-01")
        self.assertEqual(report["sources"][added["url"]]["error"], 403)
        revised = table(title, deadline="1 Aug 2027<br>First full submission<br>1 Feb 2027: extended abstract")
        updated, _ = tracker.run(original, TODAY, fixture(revised))
        matches = [c for c in tracker.records(updated, "CALLS") if c["title"] == title]
        self.assertEqual([(c["id"], c["close"]) for c in matches], [(added["id"], "2027-08-01")])
        unchanged, _ = tracker.run(updated, TODAY, fixture(revised))
        self.assertEqual(unchanged, updated)

    def test_existing_record_ids_conference_data_and_curated_dates_survive(self):
        updated, report = tracker.run(HTML, TODAY, fixture(table("Indigenous Theory Development", deadline="1 Aug 2027")))
        self.assertEqual(tracker.records(updated, "CONFS"), tracker.records(HTML, "CONFS"))
        self.assertEqual(tracker.records(updated, "CALLS"), tracker.records(HTML, "CALLS"))
        row = next(r for r in report["records"] if r["title"] == "Indigenous Theory Development")
        self.assertEqual(row["status"], "curated date needs review")

    def test_conflicts_tracks_unranked_journals_and_closures_stay_out(self):
        markup = (table("Conflicting call", deadline="1 Jul 2027") +
                  table("Conflicting call", deadline="2 Jul 2027") +
                  table("Track-specific call", deadline="1 Jul 2027<br>Track A<br>2 Jul 2027: Track B") +
                  table("Expired call", deadline="1 Jul 2026") +
                  table("Unknown journal call", journal="Unknown Journal of Business"))
        updated, report = tracker.run(HTML, TODAY, fixture(markup))
        self.assertEqual(tracker.records(updated, "CALLS"), tracker.records(HTML, "CALLS"))
        statuses = {r["title"]: r["status"] for r in report["records"]}
        self.assertEqual(statuses["Conflicting call"], "conflicting dates")
        self.assertEqual(statuses["Expired call"], "closed")
        self.assertEqual(statuses["Track-specific call"], "no explicit submission deadline")

    def test_official_hub_and_association_adapters(self):
        pages = {
            tracker.JOM: """<h2>Special Issues Actively Collecting Submissions</h2>
                <p><a href="/engagement/a-call">Fictitious operations pedagogy evidence</a></p>
                <p>(Submissions open March 1, 2027; Deadline for Full Papers June 2, 2027)</p>
                <h2>SIs in Review</h2><p><a href="/archive">Old call</a></p>""",
            tracker.AMA: """<div class="elmar-archive-listing-intro">
                <h3><a href="/listings/branding/">Marketing futures</a></h3>
                <p class="elmar-archive-listing-excerpt">Special issue of the Journal of Business Research;
                Deadline Feb 15, 2027</p></div>""",
            tracker.POMS: """<div class="poms-special-issues"><span class="views-field-title">Supply networks</span>
                <div>DEADLINE: April 1, 2027</div><a href="/journal/networks">See more</a></div>""",
        }
        def load(url):
            return (tracker.Document(pages[url]).root, None) if url in pages else (None, 403)
        updated, _ = tracker.run(HTML, TODAY, load)
        found = {c["title"]: c["close"] for c in tracker.records(updated, "CALLS") if c.get("discovered")}
        self.assertEqual(found | {"Fictitious operations pedagogy evidence": "2027-06-02", "Marketing futures": "2027-02-15",
                                  "Supply networks": "2027-04-01"}, found)
        self.assertNotIn("Old call", found)

    def test_shortened_titles_and_same_day_aliases_do_not_create_duplicate_events(self):
        markup = table("Indigenous Theory Development: an information systems agenda") + table("Indigenous research")
        updated, report = tracker.run(HTML, TODAY, fixture(markup))
        self.assertEqual(tracker.records(updated, "CALLS"), tracker.records(HTML, "CALLS"))
        self.assertIn("verified", {r["status"] for r in report["records"]})
        self.assertIn("possible duplicate", {r["status"] for r in report["records"]})

    def test_total_outage_preserves_catalogue(self):
        updated, report = tracker.run(HTML, TODAY, lambda _: (None, 403))
        self.assertEqual(updated, HTML)
        self.assertFalse(report["discovery_available"])

    def test_deadline_labels_and_invalid_dates(self):
        self.assertEqual(tracker.explicit_deadlines("Review deadline: 15 March 2027; full paper deadline: 1 July 2027; "
                                                    "Abstract deadline Feb 30, 2027; optional abstract deadline February 1, 2027"),
                         (("full", "2027-07-01"),))

    def test_generated_script_data_escapes_html(self):
        self.assertNotIn("</script>", tracker.encoded({"title": "</script><script>"}))


class SiteRegressionTests(unittest.TestCase):
    def test_catalogue_schema_and_misq_milestones(self):
        for group in ("CALLS", "CONFS"):
            calls = tracker.records(HTML, group)
            self.assertEqual(len(calls), len({c["id"] for c in calls}))
            for call in calls:
                self.assertTrue(tracker.web_url("", call["url"]), call["id"])
                if call.get("sourceUrl"):
                    self.assertTrue(tracker.web_url("", call["sourceUrl"]), call["id"])
        misq = next(c for c in tracker.records(HTML, "CALLS") if c["id"] == "misq-indigenous-theory-development")
        self.assertEqual((misq["close"], misq["step"]["date"]), ("2027-07-01", "2027-02-01"))
        self.assertEqual(misq["sourceUrl"], tracker.AOM)

    def test_browser_script_syntax_and_calendar_feeds(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp) / ROOT.name
            directory.mkdir()
            legacy = Path(tmp) / "cfp-planner"
            legacy.mkdir()
            for name in ("index.html", "build-ics.js"):
                shutil.copy(ROOT / name, directory)
            self.assertEqual(subprocess.run(["node", "--check", ROOT / "sw.js"], check=True).returncode, 0)
            for index, script in enumerate(re.findall(r"<script>(.*?)</script>", HTML, re.S)):
                js = directory / f"page-{index}.js"
                js.write_text(script, encoding="utf-8")
                subprocess.run(["node", "--check", js], check=True)
            for _ in range(2):
                subprocess.run(["node", directory / "build-ics.js"], check=True, capture_output=True,
                               env={**os.environ, "CFP_AS_OF": TODAY})
                data = (directory / "deadlines.ics").read_bytes()
                self.assertEqual(data, (legacy / "deadlines.ics").read_bytes())
                self.assertTrue(all(len(line) <= 75 for line in data.split(b"\r\n")))
                calendar = data.decode().replace("\r\n ", "")
                events = calendar.split("BEGIN:VEVENT\r\n")[1:]
                uids = [event.split("\r\n")[0] for event in events]
                self.assertEqual(len(uids), len(set(uids)))
                for suffix, date in [("step", "20270201"), ("close", "20270701")]:
                    event = next(e for e in events if e.startswith(f"UID:si-misq-indigenous-theory-development-{suffix}@"))
                    self.assertIn(f"DTSTART;VALUE=DATE:{date}", event)
                    self.assertIn("Deadline source:", event)
                    self.assertIn("BEGIN:VALARM", event)
                if _ == 0:
                    first = data
                else:
                    self.assertEqual(first, data)


if __name__ == "__main__":
    unittest.main()

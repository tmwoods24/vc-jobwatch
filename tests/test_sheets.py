"""Tracker logic against an in-memory fake of the Google Sheet."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from jobwatch import sheets  # noqa: E402
from jobwatch.models import Job  # noqa: E402
from jobwatch.sheets import A, J  # noqa: E402


class FakeWS:
    def __init__(self, title, sid):
        self.title, self.id, self.rows = title, sid, []


class FakeGSheet(sheets.GSheet):
    """Implements the GSheet surface with lists. Cells come back as strings, like the real API."""

    def __init__(self):
        self.tabs, self.requests = {}, []

    def ws(self, title, rows=1000, cols=20):
        if title not in self.tabs:
            self.tabs[title] = FakeWS(title, len(self.tabs) + 1)
        return self.tabs[title]

    pad_checkboxes = 0  # set > 0 to mimic Google: blank rows under the data read back as unchecked boxes

    def values(self, title):
        rows = [[("TRUE" if v is True else "FALSE" if v is False else str(v)) for v in r] for r in self.ws(title).rows]
        if title == "Jobs" and self.pad_checkboxes and rows:
            blank = [""] * J["Applied"] + ["FALSE"]
            rows = rows + [list(blank) for _ in range(self.pad_checkboxes)]
        return rows

    def insert_top(self, title, rows):
        ws = self.ws(title)
        ws.rows[1:1] = [list(r) for r in rows]

    def append(self, title, rows):
        self.ws(title).rows.extend(list(r) for r in rows)

    def write(self, title, a1, rows):
        ws = self.ws(title)
        if a1 == "A1":
            for i, r in enumerate(rows):
                while len(ws.rows) <= i:
                    ws.rows.append([])
                ws.rows[i] = list(r) + ws.rows[i][len(r):]

    def batch(self, requests):
        self.requests.extend(requests)

    def write_cells(self, title, cells):
        import re as _re
        ws = self.ws(title)
        for a1, v in cells:
            m = _re.match(r"([A-Z]+)(\d+)", a1)
            c = 0
            for ch in m.group(1):
                c = c * 26 + ord(ch) - 64
            r, c = int(m.group(2)) - 1, c - 1
            row = ws.rows[r]
            while len(row) <= c:
                row.append("")
            row[c] = v


def job(i, title="Chief of Staff", company="Acme", score=8):
    return Job(source="FirstMark", group="vc", external_id=str(i), title=title, company=company,
               url=f"https://ats/{i}", locations=["New York, NY"], score=score, reason="Strategic CoS")


def set_cell(gs, tab, row_idx, col_idx, value):
    r = gs.tabs[tab].rows[row_idx]
    while len(r) <= col_idx:
        r.append("")
    r[col_idx] = value


def test_setup_and_add_jobs_newest_on_top():
    gs = FakeGSheet()
    sheets.setup(gs)
    assert gs.values("Jobs")[0] == sheets.JOBS_HEADERS
    assert gs.values("Applications")[0] == sheets.APPS_HEADERS
    assert any("setDataValidation" in r for r in gs.requests)
    assert gs.values("Dashboard")[1][0] == "Total applications"

    assert sheets.add_jobs(gs, [job(1, score=6), job(2, "Strategic Finance Lead", score=9)], "2026-10-27") == 2
    assert sheets.add_jobs(gs, [job(1), job(3, "Venture Associate")], "2026-11-02") == 1   # job 1 not duplicated
    titles = [r[J["Title"]] for r in gs.values("Jobs")[1:]]
    assert titles == ["Venture Associate", "Strategic Finance Lead", "Chief of Staff"]


def test_applied_tick_copies_once_and_manual_rows_survive():
    gs = FakeGSheet()
    sheets.setup(gs)
    sheets.add_jobs(gs, [job(1), job(2, "Head of Strategy", "Beta")], "2026-10-27")
    gs.append("Applications", [["Gamma", "Chief of Staff", "https://gamma/jobs/1", "Referral", "2026-10-20",
                                "Interviewing", "Final with CEO", "2026-11-04", "Jane", "Met at Booth event", ""]])
    set_cell(gs, "Jobs", 2, J["Applied"], True)          # tick the Acme job (row 2: inserted first, lower score order)
    set_cell(gs, "Jobs", 2, J["My note"], "Applied via referral")
    assert sheets.sync_applied(gs, "2026-10-28") == 1
    assert sheets.sync_applied(gs, "2026-10-29") == 0     # idempotent
    apps = gs.values("Applications")[1:]
    assert [a[A["Company"]] for a in apps] == ["Gamma", gs.values("Jobs")[2][J["Company"]]]
    new = apps[1]
    assert new[A["Status"]] == "Applied" and new[A["Applied on"]] == "2026-10-28"
    assert new[A["Notes"]] == "Applied via referral" and new[A["Source"]] == "FirstMark"


def test_feedback_reads_ratings_notes_and_manual_applications():
    gs = FakeGSheet()
    sheets.setup(gs)
    sheets.add_jobs(gs, [job(1, "Chief of Staff", "Kinstead"), job(2, "FP&A Analyst", "Horizon3", 3),
                         job(3, "Strategy & Ops Lead", "Alchemi", 7)], "2026-10-27")
    rows = gs.values("Jobs")
    idx = {r[J["Company"]]: i for i, r in enumerate(rows)}
    set_cell(gs, "Jobs", idx["Kinstead"], J["My fit"], sheets.FIT_GOOD)
    set_cell(gs, "Jobs", idx["Horizon3"], J["My fit"], sheets.FIT_BAD)
    set_cell(gs, "Jobs", idx["Horizon3"], J["My note"], "too junior")
    set_cell(gs, "Jobs", idx["Alchemi"], J["Applied"], True)
    gs.append("Applications", [["Lowercarbon", "Investment Associate", "", "Network", "2026-10-15", "Applied",
                                "", "", "", "Dream fund", ""]])
    fb = sheets.read_feedback(gs)
    assert sheets.feedback_counts(fb) == {"good": 2, "maybe": 0, "bad": 1, "applied_manual": 1}
    text = sheets.feedback_prompt(fb)
    assert "Kinstead" in text and "too junior" in text and "I applied" in text and "Dream fund" in text
    assert sheets.feedback_prompt({"good": [], "bad": []}) == ""


def test_formula_injection_is_escaped():
    row = sheets.job_row(job(9, "=IMPORTXML(\"x\")", "+Plus Co"), "2026-10-27")
    assert row[J["Title"]].startswith("'=") and row[J["Company"]].startswith("'+")


def test_backfill_honors_first_run_since(tmp_path, monkeypatch):
    import json
    import jobwatch.__main__ as m
    (tmp_path / "reports").mkdir()
    old = job(1, "Chief of Staff", "Old Co").to_dict() | {"posted": "2026-09-20"}
    new = job(2, "Strategic Finance Lead", "New Co").to_dict() | {"posted": "2026-10-05", "score": None}
    (tmp_path / "reports" / "2026-10-27.json").write_text(json.dumps([old, new]))
    monkeypatch.setattr(m, "ROOT", tmp_path)
    scored = []
    monkeypatch.setattr(m, "score_jobs", lambda jobs, cfg, prof, fb="": scored.extend(j.company for j in jobs))
    gs = FakeGSheet()
    sheets.setup(gs)
    m.backfill_sheet(gs, {"first_run_since": "2026-10-01", "scoring": {"enabled": True}})
    assert [r[J["Company"]] for r in gs.values("Jobs")[1:]] == ["New Co"]
    assert scored == ["New Co"]                      # unscored job got scored during backfill
    m.backfill_sheet(gs, {"first_run_since": "2026-10-01"})   # no-op once the tab has rows
    assert len(gs.values("Jobs")) == 2


def test_backfill_with_checkbox_padding_merges_reports(tmp_path, monkeypatch):
    """Regression: Google returns FALSE for every empty checkbox row, which made the tab look non-empty."""
    import json
    import jobwatch.__main__ as m
    (tmp_path / "reports").mkdir()
    a = job(1, "Chief of Staff", "Kinstead", score=None).to_dict() | {"posted": "2026-10-05"}
    b = job(2, "Strategic Finance Lead", "Reflection").to_dict() | {"posted": "2026-10-10"}
    (tmp_path / "reports" / "2026-10-27.json").write_text(json.dumps([a, b]))
    a2 = dict(a, score=8, reason="Strategic CoS")              # scored in the later report
    c = job(3, "Venture Associate", "Lux").to_dict() | {"posted": "2026-10-20"}
    (tmp_path / "reports" / "2026-10-28.json").write_text(json.dumps([a2, b, c]))
    monkeypatch.setattr(m, "ROOT", tmp_path)
    monkeypatch.setattr(m, "score_jobs", lambda *a, **k: None)
    gs = FakeGSheet()
    gs.pad_checkboxes = 4999
    sheets.setup(gs)
    assert sheets.job_count(gs) == 0
    m.backfill_sheet(gs, {"first_run_since": "2026-10-01", "scoring": {"enabled": True}})
    rows = [r for r in gs.values("Jobs")[1:] if r[J["Title"]]]
    assert sorted(r[J["Company"]] for r in rows) == ["Kinstead", "Lux", "Reflection"]   # each job once
    kin = [r for r in rows if r[J["Company"]] == "Kinstead"][0]
    assert kin[J["Score"]] == "8" and kin[J["Added"]] == "2026-10-27"   # scored copy, first-seen date
    m.backfill_sheet(gs, {})                                            # no-op once jobs exist
    assert sheets.job_count(gs) == 3



def test_blank_scores_get_filled_in(monkeypatch):
    """Rows added while scoring was broken (blank Score) are scored on the next run/sync."""
    import jobwatch.__main__ as m
    gs = FakeGSheet()
    gs.pad_checkboxes = 50
    sheets.setup(gs)
    sheets.add_jobs(gs, [job(1, "Chief of Staff", "Kinstead", score=None), job(2, "VC Associate", "Lux", score=7)],
                    "2026-11-30")
    pending = sheets.unscored_jobs(gs)
    assert [j.company for _, j in pending] == ["Kinstead"]

    def fake_score(jobs, cfg, profile, feedback=""):
        for j in jobs:
            j.score, j.reason = 8, "Strategic CoS"
        return {"scored": len(jobs), "attempted": len(jobs), "error": ""}
    monkeypatch.setattr(m, "score_jobs", fake_score)
    assert m.rescore_sheet(gs, {"scoring": {"enabled": True}}) == 1
    kin = [r for r in gs.values("Jobs")[1:] if r[J["Company"]] == "Kinstead"][0]
    assert kin[J["Score"]] == "8" and kin[J["Why it might fit"]] == "Strategic CoS"
    assert sheets.unscored_jobs(gs) == []


def test_bad_api_key_is_reported_not_silent(monkeypatch):
    import requests
    from jobwatch import scoring
    from jobwatch.report import build_html
    calls = []

    class R:
        status_code = 401

        def raise_for_status(self):
            raise requests.HTTPError("401 Client Error: Unauthorized for url: https://api.anthropic.com/v1/messages")

    monkeypatch.setenv("ANTHROPIC_API_KEY", "bad")
    monkeypatch.setattr(scoring.requests, "post", lambda *a, **k: calls.append(1) or R())
    jobs = [job(i, score=None) for i in range(45)]
    res = scoring.score_jobs(jobs, {"scoring": {"batch_size": 20}}, "profile")
    assert res["scored"] == 0 and "rejected (401)" in res["error"]
    assert len(calls) == 1                          # stops after the first rejected batch
    html = build_html(jobs, [], {}, "2026-11-30", warning="Fit scoring failed: " + res["error"])
    assert "Not ranked this week" in html

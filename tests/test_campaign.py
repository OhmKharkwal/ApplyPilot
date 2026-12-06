"""Cloud campaign: deterministic filter, dedupe, window/caps, state store, answers."""
import json
import subprocess
from datetime import date, datetime, timedelta, timezone

import pytest

from applypilot.campaign import answers, filters, settings as S

CFG = S.load_settings()


def _job(**kw):
    base = {"url": "https://x/1", "title": "Software Engineer Intern", "location": "Bengaluru, India",
            "description": "We use Python, Django and SQL. Freshers welcome.",
            "discovered_at": datetime.now(timezone.utc).isoformat(), "strategy": "lever_api"}
    base.update(kw)
    return base


# ── filters ─────────────────────────────────────────────────────────────────

def test_pass_and_rank_fresh_direct_ats():
    verdict, rank = filters.evaluate(_job(), CFG)
    assert verdict == "pass" and rank >= 50


@pytest.mark.parametrize("title", ["Senior Software Engineer", "Staff Backend Engineer", "Engineering Manager",
                                   "Sales Development Representative", "Software Engineer III"])
def test_title_rejections(title):
    assert filters.evaluate(_job(title=title), CFG)[0].startswith("reject:")


@pytest.mark.parametrize("text,yrs", [("Requires 3+ years of experience in Python", 3),
                                      ("2-4 years of professional experience", 2),
                                      ("0-1 years experience. Python", 0),
                                      ("Company founded 15 years ago. Python.", None)])
def test_required_years(text, yrs):
    assert filters.required_years(text) == yrs


def test_experience_over_limit_rejected():
    v, _ = filters.evaluate(_job(description="Minimum 4 years of hands-on experience with Python"), CFG)
    assert v == "reject:needs_4y_experience"


@pytest.mark.parametrize("loc,ok", [("Remote", True), ("Remote - India", True), ("Gurugram, Haryana", True),
                                    ("Remote, US only", False), ("San Francisco, CA", False),
                                    ("Remote (EMEA)", False), ("Noida", True)])
def test_location(loc, ok):
    assert filters.location_ok(loc, CFG)[0] is ok


def test_too_old_and_expired():
    old = (datetime.now(timezone.utc) - timedelta(days=20)).isoformat()
    assert filters.evaluate(_job(posted_at=old), CFG)[0] == "reject:too_old"
    assert filters.evaluate(_job(description="This job is closed."), CFG)[0] == "reject:expired"


def test_norm_key_ignores_location_suffix():
    assert filters.norm_key("CRED", "SDE Intern (Bangalore)") == filters.norm_key("cred", "SDE Intern - Remote")


# ── window + caps ───────────────────────────────────────────────────────────

def test_window():
    cfg = {"campaign": {"start_date": "2026-12-08", "days": 7}}
    assert not S.campaign_window(cfg, date(2026, 12, 7)).active
    w = S.campaign_window(cfg, date(2026, 12, 8))
    assert w.active and w.day == 1
    assert S.campaign_window(cfg, date(2026, 12, 14)).day == 7
    end = S.campaign_window(cfg, date(2026, 12, 15))
    assert end.ended and not end.active
    assert not S.campaign_window({"campaign": {"start_date": None}}).configured


def test_ist_day_bounds():
    lo, hi = S.ist_day_bounds_utc(date(2026, 12, 8))
    assert lo.startswith("2026-12-07T18:30") and hi.startswith("2026-12-08T18:30")


def _seed(conn, url, **cols):
    conn.execute("INSERT INTO jobs (url, title, site, discovered_at) VALUES (?, 'SDE Intern', 'x', ?)",
                 (url, datetime.now(timezone.utc).isoformat()))
    for k, v in cols.items():
        conn.execute(f"UPDATE jobs SET {k}=? WHERE url=?", (v, url))
    conn.commit()


def test_filter_dedupes_and_skips_applied(tmp_db, monkeypatch):
    from applypilot.campaign import runner
    tmp_db()
    conn = runner._conn()
    desc = "Python Django SQL internship for freshers."
    _seed(conn, "https://jobs.lever.co/cred/1", company="CRED", strategy="lever_api", description=desc,
          location="Bengaluru")
    _seed(conn, "https://linkedin.com/jobs/1", company="CRED", strategy="jobspy", description=desc,
          location="Bengaluru, India")
    _seed(conn, "https://jobs.lever.co/zeta/2", company="Zeta", strategy="lever_api", description=desc,
          location="Remote", apply_status="applied", campaign_key=filters.norm_key("Zeta", "SDE Intern"))
    _seed(conn, "https://jobs.lever.co/zeta/3", company="Zeta", strategy="lever_api", description=desc,
          location="Remote")
    counts = runner.run_filter(conn, CFG)
    v = dict(conn.execute("SELECT url, campaign_filter FROM jobs").fetchall())
    assert v["https://jobs.lever.co/cred/1"] == "pass"          # direct ATS copy kept
    assert v["https://linkedin.com/jobs/1"] == "reject:duplicate"
    assert v["https://jobs.lever.co/zeta/3"] == "reject:duplicate"  # already applied to same opening
    assert counts["pass"] == 1
    # idempotent: a second pass evaluates nothing new
    assert runner.run_filter(conn, CFG) == {}


def test_live_apply_blocked_outside_window(tmp_db, monkeypatch, tmp_path):
    from applypilot.campaign import runner
    tmp_db()
    (tmp_path / "profile.json").write_text("{}")
    monkeypatch.setattr(runner.config, "PROFILE_PATH", tmp_path / "profile.json")
    cfg = json.loads(json.dumps(CFG, default=str))
    cfg["campaign"].update(start_date="2020-01-01", live=True)
    monkeypatch.setattr(S, "load_settings", lambda *a: cfg)
    r = runner.apply(dry_run=False)
    assert "blocked" in r["error"]


def test_daily_cap(tmp_db, monkeypatch, tmp_path):
    from applypilot.campaign import runner
    tmp_db()
    conn = runner._conn()
    now = datetime.now(timezone.utc).isoformat()
    for i in range(15):
        _seed(conn, f"https://jobs.lever.co/c{i}/1", apply_status="applied", applied_at=now, campaign_resume="r.pdf")
    assert runner.applied_today(conn) == 15
    (tmp_path / "profile.json").write_text("{}")
    monkeypatch.setattr(runner.config, "PROFILE_PATH", tmp_path / "profile.json")
    cfg = json.loads(json.dumps(CFG, default=str))
    cfg["campaign"].update(start_date=str(S.now_ist().date()), live=True)
    monkeypatch.setattr(S, "load_settings", lambda *a: cfg)
    assert runner.apply(dry_run=False)["skipped"] == "daily cap reached"


# ── answers never invent ────────────────────────────────────────────────────

PROFILE = {"personal": {"full_name": "Ohm Kharkwal", "email": "a@b.c", "phone": "+91 1", "city": "Delhi"},
           "work_authorization": {"legally_authorized_to_work": "Yes", "require_sponsorship": "No"},
           "experience": {"years_of_experience_total": "0"}}


@pytest.mark.parametrize("q,a", [("First Name*", "Ohm"), ("Last name", "Kharkwal"), ("Email address", "a@b.c"),
                                 ("Are you legally authorized to work in India?", "Yes"),
                                 ("Will you require visa sponsorship?", "No"),
                                 ("Total years of experience", "0")])
def test_answers_from_profile(q, a):
    assert answers.resolve(q, PROFILE) == a


@pytest.mark.parametrize("q", ["Describe a time you led a team", "What is your favourite data structure and why?",
                               "Notice period", "Gender", "Do you have a disability?"])
def test_unknown_or_sensitive_is_none(q):
    assert answers.resolve(q, PROFILE) is None


def test_sensitive_picks_only_explicit_decline():
    assert answers.resolve("Gender", PROFILE, options=["Male", "Female", "Decline to self-identify"]) \
        == "Decline to self-identify"
    assert answers.resolve("Gender", PROFILE, options=["Male", "Female"]) is None


# ── fresher resumes pass validation ─────────────────────────────────────────

def test_validator_allows_empty_experience_for_fresher():
    from applypilot.scoring.validator import validate_json_fields
    data = {"title": "SDE Intern", "summary": "Python developer.", "skills": {"Languages": "Python"},
            "experience": [], "projects": [{"header": "X", "bullets": ["Built X"]}],
            "education": [{"institution": "Ramjas College"}]}
    assert validate_json_fields(data, {"resume_facts": {}})["passed"]
    assert not validate_json_fields(data, {"resume_facts": {"preserved_companies": ["Acme"]}})["passed"]


# ── encrypted state round-trip through a real git remote ────────────────────

def test_state_roundtrip(tmp_path, monkeypatch):
    from cryptography.fernet import Fernet
    from applypilot import config
    from applypilot.campaign import state_store
    remote = tmp_path / "remote.git"
    work = tmp_path / "work"
    subprocess.run(["git", "init", "--bare", "-q", str(remote)], check=True)
    subprocess.run(["git", "init", "-q", str(work)], check=True)
    subprocess.run(["git", "-C", str(work), "remote", "add", "origin", str(remote)], check=True)
    monkeypatch.setattr(S, "REPO_ROOT", work)
    app = tmp_path / "app"
    app.mkdir()
    monkeypatch.setattr(config, "APP_DIR", app)
    monkeypatch.setenv("CAMPAIGN_STATE_KEY", Fernet.generate_key().decode())
    (app / "profile.json").write_text('{"secret": "x"}')
    (app / "tailored_resumes").mkdir()
    (app / "tailored_resumes" / "a.pdf").write_bytes(b"%PDF")
    import sqlite3
    c = sqlite3.connect(app / "applypilot.db")
    c.execute("CREATE TABLE t (v)")
    c.execute("INSERT INTO t VALUES (42)")
    c.commit()
    c.close()

    assert state_store.pull("claude/campaign-state") == {"found": False}
    state_store.push("claude/campaign-state", {"label": "run1"})
    # plaintext never reaches git
    blob = subprocess.run(["git", "-C", str(remote), "show", "claude/campaign-state:state.enc"],
                          capture_output=True).stdout
    assert b"secret" not in blob and len(blob) > 50

    # simulate a brand-new cloud session: wipe local state, pull again
    for p in app.rglob("*"):
        if p.is_file():
            p.unlink()
    r = state_store.pull("claude/campaign-state")
    assert r["found"] and r["meta"]["label"] == "run1"
    assert json.loads((app / "profile.json").read_text())["secret"] == "x"
    assert (app / "tailored_resumes" / "a.pdf").read_bytes() == b"%PDF"
    assert sqlite3.connect(app / "applypilot.db").execute("SELECT v FROM t").fetchone()[0] == 42
    # second push appends history
    state_store.push("claude/campaign-state", {"label": "run2"})
    log = subprocess.run(["git", "-C", str(remote), "log", "--oneline", "claude/campaign-state"],
                         capture_output=True, text=True).stdout
    assert len(log.strip().splitlines()) == 2


@pytest.mark.parametrize("title,ok", [("Talent Acquisition Intern", False), ("Customer Support Associate I", False),
                                      ("Trainee - Recruitment Coordinator", False), ("SDE Intern", True),
                                      ("Associate Software Engineer", True), ("Data Science Intern", True),
                                      ("Research Intern, Robotics (PhD)", False)])
def test_level_words_need_tech_word(title, ok):
    assert filters.title_ok(title, CFG)[0] is ok


def test_region_in_title_rejected():
    v, _ = filters.evaluate(_job(title="Software Engineer, Logging (Japan, Singapore)", location="Remote, APAC"), CFG)
    assert v == "reject:title_region_restricted"


def test_address_and_former_employer_rules():
    assert answers.resolve("Home Address*", PROFILE) is None  # no street address on record -> ask user
    assert answers.resolve("Do you currently work for, or have you previously worked for Zscaler?", PROFILE) == "No"
    with_job = {**PROFILE, "resume_facts": {"preserved_companies": ["Zscaler"]}}
    assert answers.resolve("Have you previously worked for Zscaler?", with_job) is None


def test_gh_jid_canonicalized(tmp_db):
    from applypilot.campaign import runner
    tmp_db()
    conn = runner._conn()
    _seed(conn, "https://www.rubrik.com/x?gh_jid=8405589", site="Rubrik", strategy="greenhouse_api")
    assert runner.apply_url(conn, "https://www.rubrik.com/x?gh_jid=8405589") == \
        "https://job-boards.greenhouse.io/rubrik/jobs/8405589"


def test_source_boost_prefers_naukri_linkedin():
    cfg = dict(CFG, source_boost={"naukri": 25, "linkedin": 25, "lever_api": 15, "indeed": 5})
    base = _job()
    _, ats = filters.evaluate(base, cfg)
    _, nk = filters.evaluate(dict(base, strategy="jobspy", site="naukri"), cfg)
    _, ind = filters.evaluate(dict(base, strategy="jobspy", site="indeed"), cfg)
    assert nk > ats > ind

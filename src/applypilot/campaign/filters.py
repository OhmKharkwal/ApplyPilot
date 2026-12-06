"""Deterministic job filtering and pre-ranking (zero AI tokens).

Every check here is a pure function of the job row + campaign config so it
can be unit-tested and run on every execution for free. Only jobs that pass
reach the AI scorer.
"""
from __future__ import annotations

import re
from datetime import datetime, timezone

_EXP_RANGE = re.compile(
    r"(\d{1,2})\s*(?:\+|plus)?\s*(?:-|–|—|to)\s*(\d{1,2})\s*\+?\s*(?:years?|yrs?)", re.I)
_EXP_MIN = re.compile(
    r"(?:minimum|min\.?|at\s+least|over)?\s*(\d{1,2})\s*\+?\s*(?:plus\s*)?(?:years?|yrs?)", re.I)
_EXPERIENCE_CTX = re.compile(r"experience|exp\b|industry|professional|hands[- ]on|working", re.I)
_EXPIRED = re.compile(
    r"no longer (?:accepting|available)|position (?:has been )?filled|job (?:has )?expired|"
    r"this job is closed|applications? (?:are )?closed", re.I)
_REMOTE = ("remote", "work from home", "wfh", "anywhere")


def _lower(s: str | None) -> str:
    return (s or "").lower()


def required_years(text: str | None) -> int | None:
    """Smallest minimum-years-of-experience requirement stated in the JD.

    Only counts numbers that sit near an experience-ish word, so "founded
    10 years ago" doesn't disqualify a job. Returns None when unspecified.
    """
    if not text:
        return None
    found: list[int] = []
    for m in _EXP_RANGE.finditer(text):
        ctx = text[m.start(): m.end() + 60]
        if _EXPERIENCE_CTX.search(ctx):
            found.append(int(m.group(1)))
    for m in _EXP_MIN.finditer(text):
        ctx = text[max(0, m.start() - 20): m.end() + 60]
        if _EXPERIENCE_CTX.search(ctx):
            n = int(m.group(1))
            if n <= 25:
                found.append(n)
    return min(found) if found else None


def title_ok(title: str | None, cfg: dict) -> tuple[bool, str]:
    t = f" {_lower(title)} "
    for bad in cfg.get("title_exclude", []):
        if bad.lower() in t:
            return False, f"title_excluded:{bad.strip()}"
    if any(k.lower() in t for k in cfg.get("title_include", [])):
        return True, ""
    # "Intern"/"Associate" alone isn't enough: "Talent Acquisition Intern" must not pass.
    return False, "title_not_target"


def location_ok(location: str | None, cfg: dict) -> tuple[bool, str]:
    loc = f" {_lower(location)} "
    if not location:
        return True, ""  # unknown — the AI scorer sees the JD
    india = any(a in loc for a in cfg.get("locations_accept", []))
    if india:
        return True, ""
    if any(r in loc for r in _REMOTE):
        if any(r in loc for r in cfg.get("remote_reject_regions", [])):
            return False, "remote_region_restricted"
        return True, ""
    return False, "location_outside_targets"


def _parse_ts(s: str | None) -> datetime | None:
    if not s:
        return None
    try:
        dt = datetime.fromisoformat(str(s).replace("Z", "+00:00"))
    except ValueError:
        try:
            dt = datetime.strptime(str(s)[:10], "%Y-%m-%d")
        except ValueError:
            return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def job_age_hours(job: dict, now: datetime | None = None) -> float | None:
    now = now or datetime.now(timezone.utc)
    ts = _parse_ts(job.get("posted_at")) or _parse_ts(job.get("discovered_at"))
    return (now - ts).total_seconds() / 3600 if ts else None


def norm_key(company: str | None, title: str | None) -> str:
    """Duplicate key: same employer + same normalized title = same opening."""
    c = re.sub(r"[^a-z0-9]", "", _lower(company))
    t = re.sub(r"\(.*?\)|\[.*?\]", "", _lower(title))
    t = re.sub(r"[^a-z0-9 ]", " ", t)
    t = " ".join(w for w in t.split() if w not in {"remote", "india", "hybrid", "onsite", "bangalore",
                                                      "bengaluru", "hyderabad", "pune", "noida",
                                                      "gurugram", "gurgaon", "delhi"})
    return f"{c}|{t}"


def _source_boost(job: dict, cfg: dict) -> int:
    """Rank boost per source from `source_boost` in campaign.yaml (jobspy jobs keyed by site,
    direct ATS jobs by strategy). Default: direct ATS +15, everything else 0."""
    boosts = cfg.get("source_boost") or {}
    strategy = (job.get("strategy") or "").lower()
    key = strategy if strategy.endswith("_api") else (job.get("site") or "").lower()
    default = 15 if strategy.endswith("_api") else 0
    return int(boosts.get(key, default))


def evaluate(job: dict, cfg: dict, now: datetime | None = None) -> tuple[str, int]:
    """Return (verdict, rank). verdict is 'pass' or 'reject:<reason>'.

    rank (0-100) is a cheap heuristic used to decide which jobs reach the AI
    scorer first: skill overlap + recency + direct-ATS bonus.
    """
    c = cfg.get("campaign", {})
    ok, why = title_ok(job.get("title"), cfg)
    if not ok:
        return f"reject:{why}", 0
    ok, why = location_ok(job.get("location"), cfg)
    if not ok:
        return f"reject:{why}", 0
    t_low = f" {_lower(job.get('title'))} "
    if any(r in t_low for r in cfg.get("remote_reject_regions", [])):
        return "reject:title_region_restricted", 0
    text = job.get("full_description") or job.get("description") or ""
    if _EXPIRED.search(text) or _EXPIRED.search(job.get("detail_error") or ""):
        return "reject:expired", 0
    yrs = required_years(text)
    if yrs is not None and yrs > int(c.get("max_years_experience", 2)):
        return f"reject:needs_{yrs}y_experience", 0
    age = job_age_hours(job, now)
    if age is not None and age > 24 * int(c.get("max_age_days", 7)):
        return "reject:too_old", 0
    if not text.strip():
        return "reject:no_description", 0

    low = text.lower() + " " + _lower(job.get("title"))
    skill = sum(w for k, w in (cfg.get("skill_keywords") or {}).items() if k in low)
    rank = min(skill, 50)
    if age is not None and age <= int(c.get("fresh_hours", 48)):
        rank += 25
    elif age is not None and age <= 96:
        rank += 10
    rank += _source_boost(job, cfg)
    t = _lower(job.get("title"))
    if any(k in t for k in ("intern", "fresher", "graduate", "entry", "junior", "trainee")):
        rank += 10
    return "pass", min(rank, 100)

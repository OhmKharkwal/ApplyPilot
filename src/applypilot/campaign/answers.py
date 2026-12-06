"""Answer screening/form questions ONLY from facts on record.

Resolution order: (1) qa_knowledge rows the user (or an earlier run, from
profile facts) stored, (2) deterministic profile rules below. Anything else
returns None and the application is queued for the user. Nothing is invented.
"""
from __future__ import annotations

import re
from typing import Callable

SENSITIVE = re.compile(
    r"gender|race|ethnic|veteran|disabilit|hispanic|latino|sexual orientation|transgender|"
    r"religion|caste|marital|criminal|convict|background check|date of birth|\bdob\b|"
    r"aadhaar|aadhar|\bpan\b|passport|social security|national id", re.I)
DECLINE = re.compile(r"decline|prefer not|don.?t wish|do not wish|not to (say|disclose|answer)|rather not", re.I)


def _p(profile: dict, *path: str, default: str | None = None) -> str | None:
    cur = profile
    for k in path:
        if not isinstance(cur, dict):
            return default
        cur = cur.get(k)
    if cur in (None, "", []):
        return default
    return str(cur)


def _name(profile: dict, part: str) -> str | None:
    full = _p(profile, "personal", "full_name") or ""
    bits = full.split()
    if not bits:
        return None
    return {"first": bits[0], "last": bits[-1] if len(bits) > 1 else None, "full": full}[part]


Rule = tuple[re.Pattern, Callable[[dict], str | None]]


def _r(pat: str, fn: Callable[[dict], str | None]) -> Rule:
    return re.compile(pat, re.I), fn


# Order matters: first match wins.
RULES: list[Rule] = [
    _r(r"first name|given name", lambda p: _name(p, "first")),
    _r(r"last name|surname|family name", lambda p: _name(p, "last")),
    _r(r"preferred (first )?name", lambda p: _p(p, "personal", "preferred_name") or _name(p, "first")),
    _r(r"^(full |legal )?name\b|your (full )?name", lambda p: _name(p, "full")),
    _r(r"e-?mail", lambda p: _p(p, "personal", "email")),
    _r(r"phone|mobile|contact number|whatsapp", lambda p: _p(p, "personal", "phone")),
    _r(r"linkedin", lambda p: _p(p, "personal", "linkedin_url")),
    _r(r"github", lambda p: _p(p, "personal", "github_url")),
    _r(r"portfolio|personal (web)?site|website", lambda p: _p(p, "personal", "portfolio_url")
       or _p(p, "personal", "github_url")),
    _r(r"current (company|employer|organi[sz]ation)|^org(ani[sz]ation)?$",
       lambda p: _p(p, "experience", "current_company", default="Student")),
    _r(r"current (job )?(title|role|designation)",
       lambda p: _p(p, "experience", "current_job_title", default="Student")),
    _r(r"notice period", lambda p: _p(p, "availability", "notice_period")),
    _r(r"expected (ctc|salary|compensation|pay)|salary expectation|desired (salary|compensation)",
       lambda p: _p(p, "compensation", "salary_expectation")),
    _r(r"current (ctc|salary|compensation)", lambda p: _p(p, "compensation", "current_ctc")),
    _r(r"years of (relevant |professional |work |total )?experience|total experience|how many years",
       lambda p: _p(p, "experience", "years_of_experience_total")),
    _r(r"authori[sz]ed to work|work authori[sz]ation|eligible to work|right to work|legally (allowed|permitted)",
       lambda p: _p(p, "work_authorization", "legally_authorized_to_work")),
    _r(r"sponsor", lambda p: _p(p, "work_authorization", "require_sponsorship")),
    _r(r"relocat", lambda p: _p(p, "availability", "willing_to_relocate")),
    _r(r"hybrid|on-?site|in[- ]office|work from (the )?office|commute",
       lambda p: _p(p, "availability", "willing_onsite")),
    _r(r"start date|earliest|when can you (start|join)|available to (start|join)|joining",
       lambda p: _p(p, "availability", "earliest_start_date")),
    _r(r"graduat\w* (year|date)|year of (graduation|passing)|passing year",
       lambda p: _p(p, "experience", "graduation_year")),
    _r(r"highest (level of )?(education|qualification)|degree", lambda p: _p(p, "experience", "education_level")),
    _r(r"universit|college|institut|school", lambda p: _p(p, "resume_facts", "preserved_school")),
    _r(r"\bcgpa\b|\bgpa\b|percentage|grade", lambda p: _p(p, "experience", "cgpa")),
    _r(r"(home |street |postal |mailing )?address", lambda p: _p(p, "personal", "address")),
    _r(r"(currently|previously|ever|now) (work|worked|been employed|employed)\w* (for|at|by)",
       lambda p: None if p.get("resume_facts", {}).get("preserved_companies") else "No"),
    _r(r"(current |present )?(city|location)|where are you (located|based)|primary residence",
       lambda p: _p(p, "personal", "city")),
    _r(r"country", lambda p: _p(p, "personal", "country")),
    _r(r"how did you (hear|find|learn|come across)|referral source|^source",
       lambda p: _p(p, "campaign_answers", "how_did_you_hear", default="Company careers page")),
]


def resolve(question: str, profile: dict, conn=None, options: list[str] | None = None) -> str | None:
    """Return an answer string, or None if it must go to the user."""
    q = " ".join((question or "").replace("*", " ").split())
    if not q:
        return None
    if conn is not None:
        from applypilot.database import lookup_qa
        for row in lookup_qa(q, conn=conn):
            if row.get("outcome") != "rejected" and row.get("answer_source") in ("user", "human", "profile"):
                return row["answer_text"]
    if SENSITIVE.search(q):
        # Voluntary self-ID: only pick an explicit "decline" option, never guess.
        if options:
            for o in options:
                if DECLINE.search(o):
                    return o
        return None
    for pat, fn in RULES:
        if pat.search(q):
            return fn(profile)
    return None

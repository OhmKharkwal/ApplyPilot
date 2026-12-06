"""Scripted, headless form filling for public ATS forms (no login, no AI).

Replaces the Tier-3 nested `claude` subprocess for the cloud campaign:
Greenhouse / Lever / Ashby application forms are filled deterministically from
profile facts (see answers.py). Anything the script can't answer from facts,
any CAPTCHA, login wall, or sensitive declaration => the job is queued for the
user and NOT submitted.

Page content is treated as untrusted data: we only read labels/options to
match them against our own answer rules; nothing on the page is executed as
an instruction.
"""
from __future__ import annotations

import hashlib
import logging
import re
from pathlib import Path
from urllib.parse import urlparse

from applypilot.campaign import answers

log = logging.getLogger(__name__)

CONFIRM = re.compile(
    r"thank you for (applying|your application|your interest)|application (has been )?(submitted|received)|"
    r"we('ve| have) received your application|successfully (submitted|applied)", re.I)
GONE = re.compile(r"no longer (accepting|available|open)|job (not found|has been closed|is closed)|"
                  r"page (you.re looking for )?(could not be|can.t be|not) found|this position has been filled", re.I)
CONSENT = re.compile(r"privacy|consent|agree|acknowledg|terms|gdpr|data processing", re.I)

_EXTRACT_JS = r"""
() => {
  const out = []; let i = 0;
  const vis = el => { const r = el.getBoundingClientRect(); const s = getComputedStyle(el);
    return (r.width > 0 || r.height > 0) && s.visibility !== 'hidden' && s.display !== 'none'; };
  const txt = n => (n ? (n.innerText || n.textContent || '') : '').trim().replace(/\s+/g, ' ');
  const CONT = ['.application-question', '.ashby-application-form-field-entry', '.field', '.form-group', 'li',
                '[role=group]', '[role=radiogroup]'].join(', ');
  const labelOf = el => {
    let t = '';
    if (el.id) { const l = document.querySelector(`label[for="${CSS.escape(el.id)}"]`); if (l) t = txt(l); }
    if (!t && el.getAttribute('aria-labelledby')) t = el.getAttribute('aria-labelledby').split(' ')
        .map(id => txt(document.getElementById(id))).join(' ').trim();
    if (!t && el.getAttribute('aria-label')) t = el.getAttribute('aria-label');
    if (!t && el.type !== 'radio' && el.type !== 'checkbox') { const l = el.closest('label'); if (l) t = txt(l); }
    if (!t) { const fs = el.closest('fieldset'); if (fs) t = txt(fs.querySelector('legend')); }
    if (!t) { const c = el.closest(CONT); if (c) t = txt(c.querySelector('label, .application-label, legend, .text')); }
    return (t || el.placeholder || el.name || '').slice(0, 300);
  };
  for (const el of document.querySelectorAll('input, textarea, select')) {
    const type = (el.type || el.tagName).toLowerCase();
    if (['hidden', 'submit', 'button', 'image', 'reset', 'search'].includes(type)) continue;
    if (type !== 'file' && !vis(el)) continue;
    const id = 'ap' + (i++); el.setAttribute('data-ap-id', id);
    let label = labelOf(el), group = null, optionLabel = null, groupLabel = null;
    if (type === 'radio' || type === 'checkbox') {
      group = el.name || null;
      const l = el.id && document.querySelector(`label[for="${CSS.escape(el.id)}"]`);
      optionLabel = txt(l) || txt(el.closest('label')) || el.value || '';
      const fs = el.closest('fieldset');
      groupLabel = fs ? txt(fs.querySelector('legend')) : '';
      if (!groupLabel) {
        const c = el.closest(CONT);
        groupLabel = c ? txt(c.querySelector('label, .application-label, .text')) : '';
      }
      if (groupLabel === optionLabel) groupLabel = '';
    }
    const req = el.required || el.getAttribute('aria-required') === 'true'
      || /\*/.test(label.slice(-4)) || /\*/.test((groupLabel || '').slice(-4));
    const options = type.startsWith('select') ? [...el.options].map(o => o.text.trim()).filter(Boolean) : null;
    out.push({id, type, label, required: !!req, options, group, optionLabel, groupLabel,
              role: el.getAttribute('role'), name: el.name || '', accept: el.accept || ''});
  }
  return out;
}
"""

_CAPTCHA_JS = r"""
() => {
  const f = [...document.querySelectorAll('iframe')].filter(x => {
    const r = x.getBoundingClientRect(); return r.width > 30 && r.height > 30;
  }).map(x => x.src || '');
  return f.some(s => /recaptcha\/(api2|enterprise)\/anchor|hcaptcha\.com\/captcha|challenges\.cloudflare\.com/.test(s)
                  && !/size=invisible/.test(s));
}
"""


def detect_ats(url: str) -> str | None:
    host = urlparse(url or "").netloc.lower()
    if "greenhouse.io" in host:
        return "greenhouse"
    if "lever.co" in host:
        return "lever"
    if "ashbyhq.com" in host:
        return "ashby"
    return None


def form_url(url: str) -> str:
    ats = detect_ats(url)
    u = url.split("#")[0].rstrip("/")
    if ats == "lever" and not u.endswith("/apply"):
        return u + "/apply"
    if ats == "ashby" and not u.endswith("/application"):
        return u + "/application"
    return u


def _best_option(answer: str, options: list[str]) -> str | None:
    a = answer.strip().lower()
    opts = [o for o in options if o and not re.match(r"^(select|choose|--|please select)", o, re.I)]
    for o in opts:
        if o.strip().lower() == a:
            return o
    for o in opts:
        if o.strip().lower().startswith(a) or a.startswith(o.strip().lower()):
            return o
    for o in opts:
        if a in o.lower():
            return o
    return None


def _job_hash(url: str) -> str:
    return hashlib.md5(url.encode()).hexdigest()[:10]


def apply_one(job: dict, profile: dict, resume_pdf: str, *, cover_text: str | None = None,
              dry_run: bool = True, out_dir: Path, conn=None, accept_consent: bool = False,
              timeout_ms: int = 45000) -> dict:
    """Fill (and if not dry_run, submit) one application. Never raises."""
    from patchright.sync_api import sync_playwright

    url = job.get("application_url") or job["url"]
    ats = detect_ats(url)
    res: dict = {"url": job["url"], "ats": ats, "status": "unsupported", "filled": [], "unknown": [],
                 "error": None, "screenshot": None}
    if not ats:
        res["error"] = "not a supported public ATS form"
        return res
    out_dir.mkdir(parents=True, exist_ok=True)
    shot = out_dir / f"{_job_hash(job['url'])}_{'dry' if dry_run else 'live'}.png"

    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            page = browser.new_page(viewport={"width": 1280, "height": 1800})
            page.set_default_timeout(timeout_ms)
            resp = page.goto(form_url(url), wait_until="domcontentloaded")
            page.wait_for_timeout(2500)
            body = page.inner_text("body")[:20000]
            if (resp and resp.status >= 400) or GONE.search(body):
                res["status"], res["error"] = "expired", f"HTTP {resp.status if resp else '?'} / closed"
                browser.close()
                return res
            if ats == "greenhouse":
                btn = page.locator("button:has-text('Apply'), a:has-text('Apply for this job')").first
                if btn.count() and not page.locator("input[type=file]").count():
                    btn.click()
                    page.wait_for_timeout(1500)

            try:  # SPA forms (Ashby, new Greenhouse) render after hydration
                page.wait_for_selector("input[type=file]", state="attached", timeout=15000)
            except Exception:
                pass
            fields = page.evaluate(_EXTRACT_JS)
            if not any(f["type"] == "file" for f in fields):
                res["status"], res["error"] = "unsupported", "no resume upload field (login wall or custom flow)"
                browser.close()
                return res

            # Pick the real resume field: label says resume/CV and it is not an
            # "autofill from resume" helper (Ashby/Greenhouse parse-and-prefill widgets).
            files = [f for f in fields if f["type"] == "file"]
            def _flab(f):  # noqa: E306
                return f"{f['label']} {f['name']}".lower()
            real = [f for f in files if "autofill" not in _flab(f) and "cover" not in _flab(f)]
            resume_field = next((f for f in real if re.search(r"resume|cv", _flab(f))), real[0] if real else None)
            resume_done = False
            handled_groups: set[str] = set()
            for f in fields:
                sel = f"[data-ap-id='{f['id']}']"
                el = page.locator(sel)
                label = f["label"] or f["name"]
                if not f["label"].strip() and f["type"] not in ("file", "radio", "checkbox"):
                    continue  # unlabeled mirror inputs of custom widgets; submit validation catches real gaps
                try:
                    if f["type"] == "file":
                        lab = f"{label} {f['name']}".lower()
                        if "cover" in lab:
                            if cover_text:
                                cl = out_dir / f"{_job_hash(job['url'])}_cover.txt"
                                cl.write_text(cover_text, encoding="utf-8")
                                el.set_input_files(str(cl))
                                res["filled"].append("cover_letter(file)")
                            elif f["required"]:
                                res["unknown"].append("Cover letter (required)")
                            continue
                        if "autofill" in lab:
                            continue
                        if not resume_done and resume_field is not None and f["id"] == resume_field["id"]:
                            el.set_input_files(resume_pdf)
                            resume_done = True
                            res["filled"].append("resume")
                            page.wait_for_timeout(1500)
                        continue

                    if f["type"] in ("radio", "checkbox"):
                        key = f["group"] or f["id"]
                        if key in handled_groups:
                            continue
                        members = [g for g in fields if (g["group"] or g["id"]) == key]
                        question = f["groupLabel"] or (label if f["type"] == "radio" else "")
                        if f["type"] == "checkbox" and len(members) == 1:
                            handled_groups.add(key)
                            text = f["optionLabel"] or label
                            if not f["required"]:
                                continue
                            if CONSENT.search(text) and accept_consent:
                                el.check()
                                res["filled"].append(f"consent: {text[:60]}")
                            else:
                                res["unknown"].append(text[:200])
                            continue
                        handled_groups.add(key)
                        opts = [m["optionLabel"] for m in members]
                        ans = answers.resolve(question, profile, conn, options=opts)
                        pick = _best_option(ans, opts) if ans else None
                        if pick:
                            target = next(m for m in members if m["optionLabel"] == pick)
                            page.locator(f"[data-ap-id='{target['id']}']").check(force=True)
                            res["filled"].append(f"{question[:60]} -> {pick}")
                        elif any(m["required"] for m in members):
                            res["unknown"].append(question[:200] or "(unlabelled choice)")
                        continue

                    ans = answers.resolve(label, profile, conn, options=f["options"])
                    if "cover letter" in label.lower() and f["type"] == "textarea":
                        ans = cover_text
                    if ans is None:
                        if f["required"]:
                            res["unknown"].append(label[:200])
                        continue
                    if f["type"].startswith("select"):
                        pick = _best_option(ans, f["options"] or [])
                        if not pick:
                            if f["required"]:
                                res["unknown"].append(f"{label[:150]} (no option matches '{ans}')")
                            continue
                        el.select_option(label=pick)
                        res["filled"].append(f"{label[:60]} -> {pick}")
                    elif f["role"] == "combobox":
                        el.fill(ans)
                        page.wait_for_timeout(900)
                        el.press("ArrowDown")
                        el.press("Enter")
                        res["filled"].append(f"{label[:60]} ~> {ans}")
                    else:
                        el.fill(ans)
                        res["filled"].append(label[:60])
                except Exception as e:  # one bad field shouldn't kill the run
                    if f["required"]:
                        res["unknown"].append(f"{label[:150]} (fill error: {type(e).__name__})")

            if not resume_done:
                res["unknown"].append("resume upload")
            if page.evaluate(_CAPTCHA_JS):
                res["status"] = "captcha"
            elif res["unknown"]:
                res["status"] = "needs_human"
            elif dry_run:
                res["status"] = "dry_run_ok"
            else:
                submit = page.locator(
                    "button[type=submit], input[type=submit], button:has-text('Submit application'), "
                    "button:has-text('Submit Application'), button:has-text('Submit')").first
                submit.click()
                try:
                    page.wait_for_load_state("networkidle", timeout=20000)
                except Exception:
                    pass
                page.wait_for_timeout(3000)
                after = page.inner_text("body")[:20000]
                if CONFIRM.search(after) or "confirmation" in page.url:
                    res["status"] = "applied"
                elif page.evaluate(_CAPTCHA_JS):
                    res["status"] = "captcha"
                else:
                    errs = page.locator("[aria-invalid=true], .error, .field-error, [class*=error]").all_inner_texts()
                    res["status"] = "failed"
                    res["error"] = ("; ".join(e.strip() for e in errs if e.strip())[:400]
                                    or "no confirmation detected after submit")
            page.screenshot(path=str(shot), full_page=True)
            res["screenshot"] = str(shot)
            browser.close()
    except Exception as e:
        res["status"], res["error"] = "failed", f"{type(e).__name__}: {str(e)[:300]}"
    return res

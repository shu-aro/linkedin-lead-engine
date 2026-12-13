#!/usr/bin/env python3
"""Sales Navigator Lead Search enrichment — gentle, read-only.

For each company in lead_urls.csv:
  1. Open Sales Nav Lead Search
  2. Type company name into the "Current company" filter
  3. Click the matching autocomplete suggestion (Include)
  4. Read top results from the results list (no profile clicks)
  5. Post-filter for titles matching ICP keywords (Founder/CEO/Growth/GTM/...)
  6. Save top 3-5 matches per company

Safety:
  - 90–150s random pause between companies (configurable lower bound)
  - Max 25 companies per session, then forced exit with "wait 30+ min" message
  - ABORT immediately on any anomaly:
      - captcha / 'unusual activity' / 'verify your account'
      - login redirect
      - unexpected URL (not /sales/search/*)
  - NEVER clicks profile, NEVER sends messages, NEVER saves leads
  - State file: enrichment_state.json — resumable across sessions

Usage:
  python sales_nav_enrich.py            # full run, up to session cap
  python sales_nav_enrich.py --limit 3  # test mode, just 3 companies
  python sales_nav_enrich.py --status   # show state, do nothing
"""
from __future__ import annotations

import argparse
import csv
import html as html_lib
import json
import random
import re
import signal
import sys
import time
from dataclasses import dataclass, field, asdict
from datetime import datetime, timezone
from pathlib import Path

from playwright.sync_api import (
    Page,
    TimeoutError as PWTimeout,
    sync_playwright,
)

HERE = Path(__file__).resolve().parent
LEAD_URLS_CSV = HERE / "lead_urls.csv"
STATE_FILE = HERE / "enrichment_state.json"
OUT_CSV = HERE / "enrichment.csv"
LOG_FILE = HERE / "enrichment.log"

SESSION_LIMIT = 25                       # companies per session, then stop
MIN_REST_SEC = 90                        # min pause between companies
MAX_REST_SEC = 150                       # max pause between companies
SESSION_COOLDOWN_HOURS = 0.5             # advisory only — script just exits

# --- Validation: positive ICP titles --------------------------------------
#
# The buyer here is the GTM engineer themselves (the hands-on practitioner),
# not their manager and not the CTO. Edit these patterns for your own product.
#
# Order matters only for the label written to the CSV. Each entry is a
# (label, pattern, score_weight). Higher weight = better fit.
ICP_TITLE_PATTERNS: list[tuple[str, re.Pattern, int]] = [
    # PRIMARY: GTM engineering practitioners — the people who would use the product.
    ("gtm-engineer",       re.compile(r"\bgtm\s+(engineer(ing)?|knowledge\s+engineer)\b|\bgo.to.market\s+engineer\b", re.IGNORECASE),     10),
    ("growth-engineer",    re.compile(r"\bgrowth\s+(engineer(ing)?|architects?)\b", re.IGNORECASE),                                        9),
    ("solutions-engineer", re.compile(r"\bsolutions?\s+(engineer(ing)?|architects?)\b", re.IGNORECASE),                                    9),
    ("sales-engineer",     re.compile(r"\bsales\s+engineer(ing)?\b", re.IGNORECASE),                                                        9),
    ("presales-engineer",  re.compile(r"\bpre[\- ]?sales\s+engineer(ing)?\b", re.IGNORECASE),                                               9),
    ("field-engineer",     re.compile(r"\bfield\s+(engineer(ing)?|solutions?\s+engineer)\b", re.IGNORECASE),                                7),
    ("partner-engineer",   re.compile(r"\bpartner\s+(engineer(ing)?|solutions?\s+engineer)\b", re.IGNORECASE),                              7),
    ("customer-engineer",  re.compile(r"\bcustomer\s+(engineer(ing)?|success\s+engineer)\b", re.IGNORECASE),                                7),
    ("integration-eng",    re.compile(r"\b(integration|implementation|onboarding)\s+engineer\b", re.IGNORECASE),                            6),
    ("revops-engineer",    re.compile(r"\brev[\- ]?ops?\s+engineer\b|\brevenue\s+(operations\s+)?engineer\b", re.IGNORECASE),               7),
    ("marketing-engineer", re.compile(r"\b(marketing|lifecycle)\s+engineer\b", re.IGNORECASE),                                              6),
    # "Founding [optional region/qualifier] (gtm|growth|...)" — covers "Founding EMEA GTM", "Founding GTM Operator", etc.
    ("founding-gtm",       re.compile(r"\bfounding\s+([a-z]+\s+)?(gtm|growth|sales|solutions?|customer|partner|field|revenue|marketing)\b", re.IGNORECASE), 10),
    # SECONDARY: GTM/Growth leadership at scale-ups (mostly growth people).
    ("head-of-growth",     re.compile(r"\bhead\s+of\s+growth\b", re.IGNORECASE),                                                            7),
    ("growth-lead",        re.compile(r"\bgrowth\s+(lead|manager|director|operator|strategist)\b", re.IGNORECASE),                          6),
    ("growth-marketing",   re.compile(r"\bgrowth\s+marketing\s+(lead|manager|director|head|engineer)\b", re.IGNORECASE),                    6),
    ("product-growth",     re.compile(r"\bproduct\s+growth\b|\bgrowth\s+product\b", re.IGNORECASE),                                         6),
    ("head-of-gtm",        re.compile(r"\bhead\s+of\s+(go.to.market|gtm|gtm engineering|revenue operations|sales engineering|solutions? engineering)\b", re.IGNORECASE), 7),
    ("gtm-lead",           re.compile(r"\bgtm\s+(lead|manager|director|head|architect|operator|strategist)\b", re.IGNORECASE),              7),
    ("gtm-ops",            re.compile(r"\bgtm\s+(strategy|ops|operations)(\s+[&,]?\s*(ops|operations|manager|lead))?\b|\bgtm\s+strategy\s+&\s+ops\b", re.IGNORECASE), 7),
    # Bare "GTM" as a title (e.g., Jocelyn Brockland | "GTM" at Anrok)
    ("gtm-bare",           re.compile(r"^\s*gtm(\s+(at|@|\-|–))?\s*[a-z0-9 \-&]*$", re.IGNORECASE),                                          6),
    ("revops-lead",        re.compile(r"\b(head|director|vp|lead)\s+(of\s+)?(rev[\- ]?ops?|revenue\s+operations)\b", re.IGNORECASE),        6),
    # Partnerships function — GTM-side, often buys tooling for integrations.
    ("partnerships-lead",  re.compile(r"\b(head|director|vp|lead|sr\.?\s*director)\s+(of\s+)?(partnerships?|strategic\s+partnerships?|alliances?)\b", re.IGNORECASE), 6),
    ("partnerships-mgr",   re.compile(r"\b(strategic|technology|technical|gtm)\s+partner(ship)?\s+manager\b|\bpartner\s+lead\b", re.IGNORECASE),              5),
    # RARE: Founder/CEO — only useful at very small startups where the founder
    # personally does the GTM-engineering work. Low score so they rank below
    # real practitioners if both exist.
    ("founder",            re.compile(r"\b(co[\-\s]?)?founder\b|\bfounding\s+(team|member)\b", re.IGNORECASE),                              3),
    ("ceo",                re.compile(r"\b(chief executive officer|ceo)\b", re.IGNORECASE),                                                 3),
]

# --- Validation: rejection blocklist --------------------------------------
#
# Rejected even if they match a positive pattern — these are wrong-persona
# (engineering/product leadership, external roles, generic ICs).
NEGATIVE_TITLE_PATTERNS: list[tuple[str, re.Pattern]] = [
    # Engineering / Product leadership (NOT GTM)
    ("cto",            re.compile(r"\b(chief\s+technology\s+officer|cto)\b", re.IGNORECASE)),
    ("cpo",            re.compile(r"\b(chief\s+product\s+officer|cpo)\b", re.IGNORECASE)),
    ("ciso",           re.compile(r"\b(chief\s+information\s+security\s+officer|ciso)\b", re.IGNORECASE)),
    ("vp-eng",         re.compile(r"\bvp[,\s]+(of\s+)?(engineering|product|security|data|infrastructure|platform)\b|\bvice president,?\s+(engineering|product|security|data)\b", re.IGNORECASE)),
    ("head-of-eng",    re.compile(r"\bhead\s+of\s+(engineering|product|security|data|infrastructure|platform|design|research)\b", re.IGNORECASE)),
    ("director-eng",   re.compile(r"\bdirector,?\s*(of\s+)?(engineering|product|security|data|infrastructure|platform|qa|design|research)\b|\b(security|product|engineering|qa|data|platform)\s+engineering\s+director\b", re.IGNORECASE)),
    ("eng-manager",    re.compile(r"\b(engineering|software\s+engineering|product\s+engineering)\s+manager\b", re.IGNORECASE)),
    ("product-lead",   re.compile(r"\bproduct\s+(lead|manager|director|head|owner)\b", re.IGNORECASE)),
    # Generic ICs (not GTM-engineering specialized)
    ("ic-engineer",    re.compile(r"\b(software|application(\s+security)?|data|machine learning|ml|backend|frontend|full[\- ]?stack|systems?|platform|infrastructure|cloud|reliability|security|performance|inference|research|robotics|mechatronics|hardware|firmware|kubernetes|devops|sre|qa|test)\s+engineer\b", re.IGNORECASE)),
    ("ai-engineer-generic", re.compile(r"\b(senior\s+)?ai\s+engineer\b(?!\s*[,\-]\s*(gtm|growth|solutions?|sales|revenue|marketing))", re.IGNORECASE)),
    # External / non-employee roles. NOTE: 'evangelist' and 'advocate' alone
    # are typically internal DevRel — keep only 'ambassador' (which is almost
    # always an external brand-rep role on LinkedIn).
    ("ambassador",     re.compile(r"\bambassador\b", re.IGNORECASE)),
    ("intern",         re.compile(r"\bintern(ship)?\b", re.IGNORECASE)),
    ("contractor",     re.compile(r"\b(contractor|freelance(r)?|self.?employed|consultant)\b", re.IGNORECASE)),
    ("former",         re.compile(r"\b(former|ex[\-\s]|previously|retired)\b", re.IGNORECASE)),
    ("advisor",        re.compile(r"\b(advisor|board\s+member|board\s+of\s+directors)\b", re.IGNORECASE)),
    ("student",        re.compile(r"\b(student|candidate|aspiring|open\s+to\s+work|seeking)\b", re.IGNORECASE)),
    ("assistant",      re.compile(r"\b(assistant|associate)\b(?!\s+(?:director|vp|partner))", re.IGNORECASE)),
    # Generic sales/marketing roles that don't pick tooling
    ("account-exec",   re.compile(r"\b(account\s+executive|sdr|bdr|business\s+development\s+representative|sales\s+development)\b", re.IGNORECASE)),
    ("recruiter",      re.compile(r"\b(recruiter|talent\s+acquisition|talent\s+partner)\b", re.IGNORECASE)),
]

# Anomaly text fragments — case-insensitive whole-page text match aborts.
ANOMALY_FRAGMENTS = [
    "unusual activity",
    "temporarily restricted",
    "we noticed some unusual",
    "verify you are human",
    "please verify your account",
    "captcha",
    "sign in to linkedin",   # login redirect
    "join now to see",       # logged-out marker
]


@dataclass
class State:
    done_companies: list[str] = field(default_factory=list)
    last_run_utc: str = ""
    last_session_count: int = 0
    aborted_with_anomaly: bool = False
    notes: list[str] = field(default_factory=list)


def now_utc() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def load_state() -> State:
    if STATE_FILE.exists():
        d = json.loads(STATE_FILE.read_text(encoding="utf-8"))
        return State(**d)
    return State()


def save_state(s: State) -> None:
    STATE_FILE.write_text(json.dumps(asdict(s), indent=2), encoding="utf-8")


def log(msg: str) -> None:
    line = f"{now_utc()}  {msg}"
    print(line, flush=True)
    with LOG_FILE.open("a", encoding="utf-8") as f:
        f.write(line + "\n")


def detect_anomaly(page: Page) -> str | None:
    try:
        url = page.url
        if not url.startswith("https://www.linkedin.com/sales/"):
            return f"unexpected-url:{url}"
        txt = (page.evaluate("() => (document.body.innerText || '').toLowerCase()") or "")[:8000]
    except Exception as exc:
        return f"eval-error:{exc}"
    for frag in ANOMALY_FRAGMENTS:
        if frag in txt:
            return f"text-fragment:{frag!r}"
    return None


def human_rest(min_s: int = MIN_REST_SEC, max_s: int = MAX_REST_SEC) -> None:
    rest = random.uniform(min_s, max_s)
    log(f"  ⏸  resting {rest:.0f}s before next company")
    # Sleep in 5s chunks so Ctrl-C is responsive
    end = time.time() + rest
    while time.time() < end:
        time.sleep(min(5, end - time.time()))


def goto_search(page: Page) -> bool:
    page.goto("https://www.linkedin.com/sales/search/people", wait_until="domcontentloaded")
    time.sleep(random.uniform(5, 8))
    if a := detect_anomaly(page):
        log(f"!! anomaly after goto: {a}")
        return False
    return True


def set_session_keyword(page: Page, query: str) -> bool:
    """Type keyword into the Search-keywords box and submit. Runs once per session."""
    log(f"  · setting session keyword: {query!r}")
    try:
        kw = page.locator("input[placeholder='Search keywords']").first
        kw.wait_for(state="visible", timeout=5000)
        kw.click()
        time.sleep(random.uniform(0.4, 0.8))
        kw.fill("")
        time.sleep(random.uniform(0.3, 0.6))
        for ch in query:
            kw.type(ch, delay=random.randint(40, 100))
        time.sleep(random.uniform(0.6, 1.2))
        kw.press("Enter")
        time.sleep(random.uniform(3.5, 5.5))
        return True
    except Exception as exc:
        log(f"  ! couldn't set keyword: {exc}")
        return False


def clear_existing_company_pill(page: Page) -> bool:
    """If a Current Company pill is already applied, click its Remove button."""
    try:
        remove_btn = page.locator("button[aria-label*='Remove' i][aria-label*='Current company' i]").first
        if remove_btn.count() > 0:
            label = remove_btn.get_attribute("aria-label") or ""
            log(f"  · removing prior pill: {label[:80]}")
            remove_btn.click(timeout=3000)
            time.sleep(random.uniform(1.5, 2.5))
        return True
    except Exception as exc:
        log(f"  · pill-remove note: {exc}")
        return True  # best-effort; not fatal


def apply_company_filter(page: Page, company: str) -> bool:
    """Type company into the Current Company filter, pick best autocomplete match."""
    # Check whether the input is already visible (filter already expanded from a prior session)
    inp = page.locator("input[placeholder*='Add current companies' i]").first
    input_visible = False
    try:
        inp.wait_for(state="visible", timeout=1500)
        input_visible = True
    except PWTimeout:
        pass

    if not input_visible:
        # Expand the filter. The probe found this works:
        #   page.locator("button:has-text('Current company')")
        try:
            btn = page.locator("button:has-text('Current company')").first
            btn.click(timeout=5000)
            time.sleep(random.uniform(1.5, 2.5))
        except Exception as exc:
            # Dump available button labels for debugging
            try:
                buttons = page.evaluate(
                    "() => Array.from(document.querySelectorAll('button')).map(b => "
                    "({al:b.getAttribute('aria-label'), txt:(b.innerText||'').slice(0,80)})).filter(o => "
                    "/company|filter|expand/i.test((o.txt||'')+(o.al||''))).slice(0,12)"
                )
                log(f"  ! couldn't click filter expander: {exc}")
                log(f"    debug buttons: {json.dumps(buttons, ensure_ascii=False)[:400]}")
            except Exception:
                log(f"  ! couldn't click filter expander: {exc}")
            return False

        # After expand, re-check input
        try:
            inp.wait_for(state="visible", timeout=4000)
        except PWTimeout:
            log("  ! company filter input not visible after expand")
            return False

    # Clear any prior text + type slowly. Strip parenthetical suffixes like
    # "(YC F24)" or "(frontier talent)" before typing — Sales Nav's typeahead
    # only knows the bare company name, so "Candle (YC F24)" finds nothing
    # but "Candle" finds the right entity.
    typed_name = re.sub(r"\s*\([^)]*\)\s*", "", company).strip() or company
    if typed_name != company:
        log(f"  · typing bare name {typed_name!r} (stripped from {company!r})")
    inp.click()
    time.sleep(random.uniform(0.3, 0.7))
    inp.fill("")
    time.sleep(random.uniform(0.3, 0.7))
    for ch in typed_name:
        inp.type(ch, delay=random.randint(70, 170))
    time.sleep(random.uniform(2.0, 3.5))

    # Pick best autocomplete suggestion — prefer exact case-insensitive name match
    candidates_raw = page.evaluate(
        """() => {
            const lis = Array.from(document.querySelectorAll('li[role="option"][aria-label*="Include" i]'));
            return lis.slice(0, 10).map((li, idx) => {
                // The aria-label is `Include "<NAME>" in Current company filter`
                const al = (li.getAttribute('aria-label') || '');
                const m = al.match(/Include\\s+["“]([^"”]+)["”]/i);
                return {idx, name: m ? m[1] : ''};
            });
        }"""
    )
    if not candidates_raw:
        log("  ! no autocomplete suggestions returned")
        return False

    target_norm = html_lib.unescape(company).strip().lower()
    # Strip parenthetical suffixes like "(YC F24)" — Sales Nav doesn't tokenize
    # them, so we compare against the bare name.
    target_bare = re.sub(r"\s*\([^)]*\)\s*$", "", target_norm).strip()
    candidates = []
    for c in candidates_raw:
        name_norm = html_lib.unescape(c["name"] or "").strip().lower()
        name_bare = re.sub(r"\s*\([^)]*\)\s*$", "", name_norm).strip()
        # Accept as "exact" if either the full or the bare normalized form matches.
        is_exact = (name_norm == target_norm) or (name_bare == target_bare and bool(name_bare))
        candidates.append({**c, "name_norm": name_norm, "exact": is_exact})

    pick = next((c for c in candidates if c["exact"]), None)
    if pick is None:
        # No exact match — Sales Nav doesn't know this company. Skip rather
        # than pick a wrong-company match (e.g., Candle -> Cognizant).
        first = candidates[0]
        log(f"  ! no exact match for {company!r}; top suggestion was {first['name']!r}. Skipping.")
        return False
    log(f"  · picking suggestion[{pick['idx']}]: {pick['name']!r} (exact=True)")

    # Click it
    try:
        page.locator("li[role='option'][aria-label*='Include' i]").nth(pick["idx"]).click(timeout=5000)
    except Exception as exc:
        log(f"  ! couldn't click suggestion: {exc}")
        return False

    # Filter auto-applies; wait for results to refresh.
    time.sleep(random.uniform(4.0, 6.5))
    if a := detect_anomaly(page):
        log(f"  !! anomaly after applying filter: {a}")
        return False
    return True


def extract_results(page: Page, target_company: str, top_n: int = 25) -> list[dict]:
    """Read top N result rows without clicking into any profile.

    Sales Nav virtualizes the results list inside #search-results-container
    (an overflow-y:auto element). We must scroll WITHIN that element to load
    more rows; window scrolling does nothing because the page itself doesn't
    scroll.
    """
    SCROLL_JS = """
    () => {
      const el = document.querySelector('#search-results-container');
      if (!el) return {ok: false, reason: 'no-container'};
      const before = el.scrollTop;
      el.scrollTop = Math.min(el.scrollTop + 900, el.scrollHeight);
      return {ok: true, before, after: el.scrollTop, sh: el.scrollHeight, ch: el.clientHeight};
    }
    """
    last_count = 0
    stable = 0
    max_steps = 25  # 25 * 900px = 22500px scrolled; enough to load 25+ rows for any company
    for step in range(max_steps):
        count = page.locator('[data-x-search-result="LEAD"]').count()
        if count == last_count and count > 0:
            stable += 1
            if count >= top_n and stable >= 2:
                break
            if stable >= 4:  # no growth for a while; likely all rows loaded
                break
        else:
            stable = 0
        last_count = count
        try:
            page.evaluate(SCROLL_JS)
        except Exception:
            pass
        time.sleep(random.uniform(0.7, 1.2))
    log(f"  · loaded {last_count} result rows after scrolling (target {top_n})")
    try:
        rows = page.evaluate(
            """(n) => {
                const els = Array.from(document.querySelectorAll('[data-x-search-result="LEAD"]')).slice(0, n);
                return els.map(el => {
                    const a = el.querySelector('a[href*="/sales/lead/"]');
                    const href = a ? a.href.split('?')[0] : '';
                    const text = (el.innerText || '').trim();
                    const name = (el.querySelector('[data-anonymize="person-name"]')?.innerText || '').trim();
                    const subtitle = (el.querySelector('[data-anonymize="title"]')?.innerText || '').trim();
                    const company = (el.querySelector('[data-anonymize="company-name"]')?.innerText || '').trim();
                    const location = (el.querySelector('[data-anonymize="location"]')?.innerText || '').trim();
                    // Tenure (Sales Nav labels this element 'job-title' but the value is tenure)
                    const tenure = (el.querySelector('[data-anonymize="job-title"]')?.innerText || '').trim();
                    // Activity / posts signal from row text
                    const m = text.match(/(\\d+)\\s+recent posts?/i);
                    const recentPosts = m ? parseInt(m[1], 10) : 0;
                    const connDegMatch = text.match(/·\\s*(\\d+)(st|nd|rd|th)/i);
                    const connectionDegree = connDegMatch ? parseInt(connDegMatch[1], 10) : null;
                    return {name, subtitle, company, location, tenure, recentPosts, connectionDegree, text, href};
                });
            }""",
            top_n,
        )
    except Exception as exc:
        log(f"  ! extract error: {exc}")
        return []

    parsed: list[dict] = []
    target_lc = target_company.lower().strip()
    for r in rows or []:
        title = (r["subtitle"] or "").strip()
        company = (r["company"] or "").strip()
        company_lc = company.lower()
        company_match = bool(company) and (target_lc in company_lc or company_lc in target_lc)
        parsed.append({
            **r,
            "title": title,
            "company_matches_target": company_match,
        })
    return parsed


# Bay-Area / SF location signals (case-insensitive)
SF_LOCATION_RE = re.compile(
    r"\b(san\s+francisco|sf bay|bay\s+area|oakland|berkeley|palo\s+alto|"
    r"mountain\s+view|sunnyvale|san\s+mateo|san\s+jose|redwood\s+city|"
    r"menlo\s+park|emeryville|santa\s+clara|fremont|hayward|alameda|"
    r"daly\s+city|south\s+san\s+francisco|burlingame|millbrae)\b",
    re.IGNORECASE,
)
US_RE = re.compile(r"\bunited\s+states\b|\bUSA\b|, ?CA\b|California\b", re.IGNORECASE)


def parse_tenure_years(tenure: str) -> float:
    """Convert '2 years 6 months in role' style strings to fractional years."""
    if not tenure:
        return 0.0
    m_years = re.search(r"(\d+)\s+year", tenure, re.IGNORECASE)
    m_months = re.search(r"(\d+)\s+month", tenure, re.IGNORECASE)
    y = int(m_years.group(1)) if m_years else 0
    mo = int(m_months.group(1)) if m_months else 0
    return y + mo / 12.0


def validate_lead(row: dict) -> dict:
    """Return {ok, score, label, rejected_by, signals}.

    Score = positive title weight + bonuses for SF location, tenure, recent activity.
    """
    title = (row.get("title") or row.get("subtitle") or "").strip()

    # Negative blocklist (overrides positives)
    for label, rx in NEGATIVE_TITLE_PATTERNS:
        if rx.search(title):
            return {"ok": False, "score": 0, "label": "", "rejected_by": label, "signals": ""}

    hits = [(label, weight) for label, rx, weight in ICP_TITLE_PATTERNS if rx.search(title)]
    if not hits:
        return {"ok": False, "score": 0, "label": "", "rejected_by": "no-icp-title", "signals": ""}

    hits.sort(key=lambda t: -t[1])
    score = float(hits[0][1] + min(len(hits) - 1, 2))

    signals = []
    location = (row.get("location") or "").strip()
    if SF_LOCATION_RE.search(location):
        score += 3
        signals.append("sf")
    elif US_RE.search(location):
        score += 1
        signals.append("us")

    tenure_years = parse_tenure_years(row.get("tenure") or "")
    if tenure_years >= 2:
        score += 1.5
        signals.append(f"tenure>{tenure_years:.1f}y")
    elif tenure_years >= 1:
        score += 0.5
        signals.append(f"tenure={tenure_years:.1f}y")

    posts = int(row.get("recentPosts") or 0)
    if posts >= 3:
        score += 1.5
        signals.append(f"posts={posts}")
    elif posts >= 1:
        score += 0.5
        signals.append(f"posts={posts}")

    conn = row.get("connectionDegree")
    if conn in (1, 2):
        score += 0.5
        signals.append(f"deg{conn}")

    if row.get("company_matches_target"):
        score += 0.5

    return {
        "ok": True,
        "score": round(score, 1),
        "label": ",".join(h[0] for h in hits),
        "rejected_by": "",
        "signals": ",".join(signals),
    }


def process_leads_for_company(rows: list[dict], company: str, max_keep: int = 3) -> tuple[list[dict], int, int]:
    """Validate ALL rows, log accept/reject for each, then RANK accepted by
    score and return the top max_keep.

    SMALL-COMPANY PERMISSIVE MODE: if Sales Nav returned ≤10 total rows
    (typical of YC startups + early-stage cos with limited LinkedIn presence),
    drop the positive-ICP-title requirement — accept anyone who isn't on the
    hard blocklist (interns, contractors, ambassadors, etc.). At a 5-person
    startup, the person with "Growth" or "Founding Engineer" IS the GTM team.

    Returns (top_picks, n_rejected, n_validated_but_below_cutoff).
    """
    small_co = len(rows) <= 10
    if small_co and rows:
        log(f"    · small-company mode (≤10 rows): relaxing positive-title requirement")

    accepted: list[dict] = []
    n_rejected = 0
    for i, r in enumerate(rows):
        v = validate_lead(r)
        title = (r.get("title") or r.get("subtitle") or "")[:60]
        name = (r.get("name") or "")[:30]
        loc = (r.get("location") or "")[:30]

        # Small-co rescue: if rejected ONLY for lacking a positive ICP title
        # (not for being on the hard blocklist), keep with a baseline score.
        if (not v["ok"]) and small_co and v["rejected_by"] == "no-icp-title":
            v = {**v, "ok": True, "score": 3.0, "label": "small-co-rescue", "rejected_by": ""}

        if v["ok"]:
            log(f"    ✓ [{i:2d}] {name:30s} | {title:55s} | {loc:30s} | score={v['score']:5.1f} | {v['label']} | {v['signals']}")
            accepted.append({**r, **v})
        else:
            log(f"    ✗ [{i:2d}] {name:30s} | {title:55s} | reject:{v['rejected_by']}")
            n_rejected += 1
    # Rank by score (descending), then by original position as tiebreaker.
    accepted.sort(key=lambda x: -x.get("score", 0))
    top = accepted[:max_keep]
    if top:
        log(f"    → TOP {len(top)} by score:")
        for p in top:
            log(f"        · {p['name']} | {p['title'][:50]} | score={p['score']} | signals={p['signals']}")
    return top, n_rejected, max(0, len(accepted) - max_keep)


def append_enrichment(company: str, picks: list[dict]) -> None:
    new_file = not OUT_CSV.exists()
    fields = ["search_company", "rank", "person_name", "person_title", "person_company",
              "person_location", "tenure", "connection_degree", "recent_posts",
              "icp_labels", "signals", "quality_score",
              "company_matches_target", "sales_nav_url"]
    with OUT_CSV.open("a", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=fields)
        if new_file:
            w.writeheader()
        for i, p in enumerate(picks, 1):
            w.writerow({
                "search_company": company,
                "rank": i,
                "person_name": p.get("name", ""),
                "person_title": p.get("title") or p.get("subtitle", ""),
                "person_company": p.get("company", ""),
                "person_location": p.get("location", ""),
                "tenure": p.get("tenure", ""),
                "connection_degree": p.get("connectionDegree", ""),
                "recent_posts": p.get("recentPosts", 0),
                "icp_labels": p.get("label", ""),
                "signals": p.get("signals", ""),
                "quality_score": p.get("score", 0),
                "company_matches_target": p.get("company_matches_target", False),
                "sales_nav_url": p.get("href", ""),
            })


def load_companies() -> list[str]:
    if not LEAD_URLS_CSV.exists():
        raise SystemExit(f"Missing {LEAD_URLS_CSV} — run generate_lead_urls.py first.")
    rows = list(csv.DictReader(LEAD_URLS_CSV.open(encoding="utf-8")))
    # Already sorted by n_open_roles desc in generator
    return [r["company"] for r in rows]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--cdp-url", default="http://localhost:9222")
    parser.add_argument("--limit", type=int, default=SESSION_LIMIT, help=f"Max companies this session (default {SESSION_LIMIT})")
    parser.add_argument("--min-rest", type=int, default=MIN_REST_SEC)
    parser.add_argument("--max-rest", type=int, default=MAX_REST_SEC)
    parser.add_argument("--status", action="store_true", help="Show state and exit")
    parser.add_argument(
        "--keyword",
        default='GTM OR Growth OR Solutions OR "Sales Engineer" OR RevOps',
        help="Sales Nav keyword applied once at session start. Stays applied across company swaps.",
    )
    args = parser.parse_args()

    state = load_state()
    if args.status:
        all_companies = load_companies()
        done = set(state.done_companies)
        print(f"Total target companies: {len(all_companies)}")
        print(f"  Done in prior sessions: {len(done)}")
        print(f"  Remaining:              {len(all_companies) - len(done)}")
        print(f"Last run: {state.last_run_utc or '(never)'}")
        print(f"Last session count: {state.last_session_count}")
        print(f"Aborted with anomaly: {state.aborted_with_anomaly}")
        return 0

    all_companies = load_companies()
    done_set = set(state.done_companies)
    queue = [c for c in all_companies if c not in done_set]
    log(f"== Session start: {len(queue)} companies remaining, will process up to {args.limit}")

    aborted = False
    processed_this_session = 0

    def handle_sigint(sig, frame):
        log("!! Ctrl-C — saving state and exiting cleanly")
        state.last_session_count = processed_this_session
        state.last_run_utc = now_utc()
        save_state(state)
        sys.exit(130)

    signal.signal(signal.SIGINT, handle_sigint)

    with sync_playwright() as p:
        b = p.chromium.connect_over_cdp(args.cdp_url)
        ctx = b.contexts[0]
        page = ctx.pages[0] if ctx.pages else ctx.new_page()
        page.set_default_timeout(15000)

        # Set keyword once at session start; stays applied across company swaps.
        if not goto_search(page):
            log("!! couldn't reach Sales Nav, aborting")
            return 1
        if not set_session_keyword(page, args.keyword):
            log("!! couldn't apply keyword, aborting")
            return 1
        log(f"== session keyword set; results filtered by: {args.keyword}")

        for i, company in enumerate(queue):
            if processed_this_session >= args.limit:
                log(f"== Hit session limit ({args.limit}). Stopping cleanly.")
                break

            log(f"\n[{processed_this_session + 1}/{args.limit}] Company: {company!r}")

            # Health check: is the filter rail visible? If Sales Nav rendered
            # an empty-state page (after a 0-result company) the filter UI
            # disappears and subsequent expansions fail. Reset if needed.
            filter_btn_visible = False
            try:
                filter_btn_visible = page.locator("button:has-text('Current company')").count() > 0
            except Exception:
                pass
            if not filter_btn_visible:
                log("  · filter rail not visible — resetting (goto + keyword)")
                if not goto_search(page):
                    aborted = True
                    break
                if not set_session_keyword(page, args.keyword):
                    aborted = True
                    break

            # Don't re-goto — that would clear the keyword. Just clear the
            # previous company pill (if any) and add the new one.
            clear_existing_company_pill(page)

            if not apply_company_filter(page, company):
                log("  · skipping company — couldn't apply filter")
                # Mark as done to avoid retrying forever; user can re-add manually
                state.done_companies.append(company)
                state.notes.append(f"{company}: filter-not-applied")
                processed_this_session += 1
                save_state(state)
                human_rest(args.min_rest, args.max_rest)
                continue

            rows = extract_results(page, company, top_n=50)
            if a := detect_anomaly(page):
                log(f"  !! anomaly during extract: {a}")
                aborted = True
                break

            log(f"  → validating {len(rows)} candidates lead-by-lead:")
            picks, n_rej, n_below = process_leads_for_company(rows, company, max_keep=3)
            log(f"  ✓ kept top-{len(picks)}, rejected {n_rej}, below-cutoff {n_below}")

            # If zero valid leads, use the wait time to scroll deeper and re-extract.
            if not picks:
                log("  · no valid lead in first 50 — scrolling for more rows")
                try:
                    for _ in range(3):
                        page.mouse.wheel(0, 1500)
                        time.sleep(random.uniform(1.5, 2.5))
                    rows2 = extract_results(page, company, top_n=100)
                    log(f"  · re-extracted {len(rows2)} candidates after scroll")
                    # Only validate rows beyond what we already checked
                    new_rows = rows2[len(rows):] if len(rows2) > len(rows) else []
                    if new_rows:
                        log(f"  → validating {len(new_rows)} new candidates:")
                        picks, n_rej2, _ = process_leads_for_company(new_rows, company, max_keep=5)
                        log(f"  ✓ deep-pass accepted {len(picks)}, rejected {n_rej2}")
                except Exception as exc:
                    log(f"  ! deep-pass error: {exc}")

            if picks:
                append_enrichment(company, picks)
            else:
                log("  ⚠ no valid lead for this company — skipping (manual review needed)")
            state.done_companies.append(company)
            processed_this_session += 1
            state.last_session_count = processed_this_session
            state.last_run_utc = now_utc()
            save_state(state)

            human_rest(args.min_rest, args.max_rest)

        state.aborted_with_anomaly = aborted
        state.last_run_utc = now_utc()
        state.last_session_count = processed_this_session
        save_state(state)

    log(f"\n== Session end. Processed {processed_this_session} companies this session. "
        f"Aborted: {aborted}. Wait ≥ {SESSION_COOLDOWN_HOURS:.0f}h before resuming.")
    return 1 if aborted else 0


if __name__ == "__main__":
    sys.exit(main())

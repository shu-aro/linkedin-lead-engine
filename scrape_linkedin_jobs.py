#!/usr/bin/env python3
"""
LinkedIn jobs scraper using Playwright with a persistent browser profile.

First run: a Chromium window opens. Log into LinkedIn manually, then press
Enter in the terminal. The session is saved to ./user_data so subsequent runs
skip the login step.

Usage:
    python scrape_linkedin_jobs.py \
        --keywords "GTM Engineer" \
        --max-pages 40 \
        --out jobs.csv

You can also paste the full LinkedIn search URL with --url and the script will
paginate from there.
"""

from __future__ import annotations

import argparse
import csv
import json
import random
import re
import sys
import time
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlparse, urlunparse

from playwright.sync_api import Page, TimeoutError as PWTimeout, sync_playwright

HERE = Path(__file__).resolve().parent
USER_DATA_DIR = HERE / "user_data"
DEFAULT_OUT = HERE / "jobs.csv"

JOB_CARD_SELECTOR = "li[data-occludable-job-id], div[data-job-id].job-card-container"
LIST_CONTAINER_SELECTOR = (
    "div.jobs-search-results-list, "
    "ul.scaffold-layout__list-container, "
    "div.scaffold-layout__list, "
    "main"
)


def slow_sleep(a: float = 0.6, b: float = 1.4) -> None:
    time.sleep(random.uniform(a, b))


def build_url(base_url: str | None, keywords: str | None, start: int) -> str:
    """Return the search URL for the given page offset (`start`).

    Always uses /jobs/search/ (older design) because the new
    /jobs/search-results/ page uses opaque hashed class names and only
    renders the active card.
    """
    if base_url:
        parsed = urlparse(base_url)
        qs = parse_qs(parsed.query, keep_blank_values=True)
        qs["start"] = [str(start)]
        # Drop currentJobId so we don't keep re-opening the same detail pane.
        qs.pop("currentJobId", None)
        new_q = urlencode({k: v[0] for k, v in qs.items()})
        # Force the older /jobs/search/ endpoint regardless of input.
        path = "/jobs/search/"
        return urlunparse(parsed._replace(path=path, query=new_q))

    params = {
        "keywords": keywords or "",
        "start": str(start),
    }
    return f"https://www.linkedin.com/jobs/search/?{urlencode(params)}"


def is_logged_out(url: str) -> bool:
    return any(s in url for s in ("/login", "/checkpoint", "/uas/login", "/authwall"))


def wait_for_login(page: Page, timeout_minutes: int = 15) -> None:
    """Block until the user has logged in (auto-detected from URL/cookies)."""
    page.goto("https://www.linkedin.com/feed/", wait_until="domcontentloaded")
    slow_sleep()
    if not is_logged_out(page.url):
        print(">>> Already logged in.")
        return

    print(
        "\n>>> A LinkedIn login page is open in the Chromium window.\n"
        ">>> Sign in (and complete any 2FA/captcha). I'll auto-detect login\n"
        f">>> and continue — no need to come back here. Timeout: {timeout_minutes} min.\n"
    )
    deadline = time.time() + timeout_minutes * 60
    while time.time() < deadline:
        try:
            current = page.url
        except Exception:
            current = ""
        if current and not is_logged_out(current) and "linkedin.com" in current:
            # Double-check we have an authenticated cookie.
            cookies = page.context.cookies("https://www.linkedin.com")
            if any(c["name"] == "li_at" for c in cookies):
                print(">>> Login detected, continuing.")
                slow_sleep(1.0, 2.0)
                return
        time.sleep(2)
    raise RuntimeError("Login timed out — did not detect a logged-in LinkedIn session.")


FIND_SCROLLER_JS = r"""
() => {
  const card = document.querySelector('li[data-occludable-job-id]');
  if (!card) return null;
  let el = card.parentElement;
  while (el && el !== document.body) {
    const cs = getComputedStyle(el);
    const oy = cs.overflowY;
    if ((oy === 'auto' || oy === 'scroll') && el.scrollHeight > el.clientHeight + 10) {
      return {height: el.scrollHeight, client: el.clientHeight};
    }
    el = el.parentElement;
  }
  return null;
}
"""

SCROLL_STEP_JS = r"""
(stepPx) => {
  const card = document.querySelector('li[data-occludable-job-id]');
  if (!card) return {ok: false, reason: 'no-card'};
  let el = card.parentElement;
  while (el && el !== document.body) {
    const cs = getComputedStyle(el);
    const oy = cs.overflowY;
    if ((oy === 'auto' || oy === 'scroll') && el.scrollHeight > el.clientHeight + 10) {
      el.scrollBy(0, stepPx);
      return {ok: true, top: el.scrollTop, height: el.scrollHeight, client: el.clientHeight};
    }
    el = el.parentElement;
  }
  window.scrollBy(0, stepPx);
  return {ok: true, fallback: true};
}
"""

MATERIALIZE_JS = r"""
async () => {
  // For each card, scroll into view in a center-aligned way and pause briefly
  // so Ember/React can render its inner content (the 'occludable' pattern keeps
  // off-screen rows as empty placeholders until they become visible).
  const sleep = (ms) => new Promise(r => setTimeout(r, ms));
  const cards = Array.from(document.querySelectorAll('li[data-occludable-job-id]'));
  let materialized = 0;
  for (let i = 0; i < cards.length; i++) {
    const c = cards[i];
    c.scrollIntoView({block: 'center', inline: 'nearest'});
    await sleep(110);
    // Has title rendered?
    const t = c.querySelector('a.job-card-list__title, a.job-card-container__link, a[href*="/jobs/view/"]');
    const hasTxt = t && ((t.getAttribute('aria-label') || t.innerText || '').trim().length > 0);
    if (hasTxt) materialized++;
  }
  return {total: cards.length, materialized};
}
"""


def scroll_job_list(page: Page) -> None:
    """Force LinkedIn's virtualized job list to materialize every card.

    Pass 1 — scroll the list container until the LI count stops growing
    (this triggers LinkedIn's lazy-load API for additional rows). Up to
    25 per page; we bail when stable.

    Pass 2 — scrollIntoView each card (centered) with a small wait, so
    Ember renders the inner title/company/location for cards that scrolled
    out of view (the 'occludable' pattern leaves them as empty placeholders
    otherwise).
    """
    last_count = 0
    stable = 0
    for _ in range(60):  # hard cap
        count = page.locator(JOB_CARD_SELECTOR).count()
        if count == last_count and count > 0:
            stable += 1
            # 25 is the expected page size — bail early once we hit it stable.
            if count >= 25 and stable >= 2:
                break
            # Otherwise, give it a few rounds before concluding we're stuck.
            if stable >= 6:
                break
        else:
            stable = 0
        last_count = count
        try:
            page.evaluate(SCROLL_STEP_JS, 700)
        except Exception:
            page.mouse.wheel(0, 700)
        time.sleep(0.45)

    try:
        result = page.evaluate(MATERIALIZE_JS)
        if result:
            print(
                f"  · materialized {result.get('materialized')}/{result.get('total')} cards",
                flush=True,
            )
    except Exception as exc:
        print(f"  ! materialize error: {exc}", file=sys.stderr, flush=True)


def text_or_empty(locator) -> str:
    try:
        if locator.count() == 0:
            return ""
        return (locator.first.inner_text() or "").strip()
    except Exception:
        return ""


def attr_or_empty(locator, name: str) -> str:
    try:
        if locator.count() == 0:
            return ""
        return (locator.first.get_attribute(name) or "").strip()
    except Exception:
        return ""


def extract_job_id(href: str) -> str:
    if not href:
        return ""
    m = re.search(r"/jobs/view/(\d+)", href)
    if m:
        return m.group(1)
    m = re.search(r"currentJobId=(\d+)", href)
    if m:
        return m.group(1)
    return ""


EXTRACT_JS = r"""
() => {
  const cards = document.querySelectorAll('li[data-occludable-job-id]');
  const stripBeforeColon = (s) => {
    // LinkedIn duplicates titles in visually-hidden spans; drop after first newline.
    // Also strip the trailing " with verification" badge text and "Apply Promoted" cruft.
    let v = (s || '').split('\n')[0].trim();
    v = v.replace(/\s*with verification\s*$/i, '');
    return v.trim();
  };
  const text = (el, sel) => {
    if (!el) return '';
    const n = el.querySelector(sel);
    return n ? (n.innerText || '').trim() : '';
  };
  const out = [];
  cards.forEach((li) => {
    const jobId = li.getAttribute('data-occludable-job-id') || '';
    const inner = li.querySelector('div[data-job-id]') || li;

    // Title + URL
    const titleAnchor =
      inner.querySelector('a.job-card-list__title') ||
      inner.querySelector('a.job-card-container__link') ||
      inner.querySelector('a[href*="/jobs/view/"]');
    let title = '';
    let url = '';
    if (titleAnchor) {
      title = stripBeforeColon((titleAnchor.getAttribute('aria-label') || titleAnchor.innerText || ''));
      url = titleAnchor.href || '';
    }
    if (!url && jobId) {
      url = `https://www.linkedin.com/jobs/view/${jobId}/`;
    }

    // Company
    let company =
      text(inner, '.artdeco-entity-lockup__subtitle') ||
      text(inner, '.job-card-container__primary-description') ||
      text(inner, 'a.job-card-container__company-name');
    company = stripBeforeColon(company);

    // Location
    let location =
      text(inner, '.job-card-container__metadata-wrapper li') ||
      text(inner, '.artdeco-entity-lockup__caption') ||
      text(inner, '.job-card-container__metadata-item');
    location = stripBeforeColon(location);

    // Insights / footer (e.g. "Easy Apply", "Promoted", "Be among the first 25 applicants")
    const insightNodes = inner.querySelectorAll(
      '.job-card-container__job-insight-text, ' +
      '.job-card-container__footer-item, ' +
      '.job-card-list__footer-wrapper li'
    );
    const insights = Array.from(insightNodes)
      .map((n) => (n.innerText || '').trim())
      .filter(Boolean)
      .filter((v, i, arr) => arr.indexOf(v) === i)
      .join(' | ');

    // Posted timestamp
    const timeEl = inner.querySelector('time');
    const posted = timeEl ? (timeEl.getAttribute('datetime') || timeEl.innerText || '').trim() : '';

    if (!(title || url)) return;
    out.push({job_id: jobId, title, company, location, posted, insights, url});
  });
  return out;
}
"""


def extract_cards(page: Page) -> list[dict]:
    try:
        rows = page.evaluate(EXTRACT_JS)
    except Exception as exc:
        print(f"  ! extract_cards JS error: {exc}", file=sys.stderr)
        return []
    return rows or []


def deduplicate(rows: list[dict]) -> list[dict]:
    seen: set[str] = set()
    unique: list[dict] = []
    for r in rows:
        key = r.get("job_id") or r.get("url") or (r.get("title", "") + "|" + r.get("company", ""))
        if key in seen:
            continue
        seen.add(key)
        unique.append(r)
    return unique


def write_csv(rows: list[dict], path: Path) -> None:
    if not rows:
        print("No rows to write.", file=sys.stderr)
        return
    fields = ["job_id", "title", "company", "location", "posted", "insights", "url"]
    with path.open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=fields)
        w.writeheader()
        for r in rows:
            w.writerow({k: r.get(k, "") for k in fields})
    print(f"Wrote {len(rows)} rows -> {path}")


def write_jsonl(rows: list[dict], path: Path) -> None:
    with path.open("w", encoding="utf-8") as f:
        for r in rows:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")
    print(f"Wrote {len(rows)} rows -> {path}")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--url", help="Full LinkedIn search-results URL to start from")
    parser.add_argument("--keywords", default="GTM Engineer", help="Search keywords (used if --url is not given)")
    parser.add_argument("--max-pages", type=int, default=40, help="Max pages to scrape (LinkedIn caps results around page 40)")
    parser.add_argument("--page-size", type=int, default=25, help="Job-results page size (LinkedIn default = 25)")
    parser.add_argument("--out", default=str(DEFAULT_OUT), help="CSV output path")
    parser.add_argument("--jsonl", default="", help="Optional JSONL output path")
    parser.add_argument("--headless", action="store_true", help="Run headless (only after you've logged in once)")
    parser.add_argument(
        "--cdp-url",
        default="",
        help="Attach to an already-running Chrome via CDP, e.g. http://localhost:9222. "
        "When set, the script reuses your existing browser/profile and skips the persistent-profile flow.",
    )
    parser.add_argument(
        "--reuse-tab",
        action="store_true",
        help="With --cdp-url, drive an existing LinkedIn tab instead of opening a new one.",
    )
    parser.add_argument(
        "--location-filter",
        default="",
        help="Regex (case-insensitive). If set, rows whose 'location' field doesn't match are discarded. "
        "Example: 'San Francisco|Bay Area|SF, CA'",
    )
    args = parser.parse_args()

    out_csv = Path(args.out).expanduser().resolve()
    out_jsonl = Path(args.jsonl).expanduser().resolve() if args.jsonl else None
    USER_DATA_DIR.mkdir(parents=True, exist_ok=True)

    loc_re = re.compile(args.location_filter, re.IGNORECASE) if args.location_filter else None

    # Force unbuffered stdout/stderr regardless of how we're launched.
    sys.stdout.reconfigure(line_buffering=True)
    sys.stderr.reconfigure(line_buffering=True)

    all_rows: list[dict] = []
    with sync_playwright() as p:
        if args.cdp_url:
            print(f"Attaching to Chrome via CDP: {args.cdp_url}", flush=True)
            browser = p.chromium.connect_over_cdp(args.cdp_url)
            print(f"  connected. contexts={len(browser.contexts)}", flush=True)
            # connect_over_cdp returns the live browser; the first context is the real one.
            context = browser.contexts[0] if browser.contexts else browser.new_context()
            page = None
            if args.reuse_tab:
                for pg in context.pages:
                    if "linkedin.com" in (pg.url or ""):
                        page = pg
                        print(f">>> Reusing existing tab: {pg.url}")
                        break
            if page is None:
                page = context.new_page()
            page.set_default_timeout(15000)

            # We're using the user's real session — assume cookies already valid,
            # but still confirm li_at exists.
            cookies = context.cookies("https://www.linkedin.com")
            if not any(c["name"] == "li_at" for c in cookies):
                print(
                    "!! No li_at cookie on this Chrome profile. Make sure you're "
                    "logged into LinkedIn in this Chrome window before continuing."
                )
        else:
            context = p.chromium.launch_persistent_context(
                user_data_dir=str(USER_DATA_DIR),
                headless=args.headless,
                viewport={"width": 1400, "height": 900},
                args=["--disable-blink-features=AutomationControlled"],
            )
            page = context.new_page()
            page.set_default_timeout(15000)

            wait_for_login(page)

        empty_streak = 0
        for i in range(args.max_pages):
            start = i * args.page_size
            url = build_url(args.url, args.keywords, start)
            print(f"\n[page {i + 1}/{args.max_pages}] start={start}  {url}")
            try:
                page.goto(url, wait_until="domcontentloaded")
            except PWTimeout:
                print("  ! navigation timeout, continuing")
            slow_sleep(1.2, 2.2)

            # Wait for at least one job card to render, retrying once with a
            # longer wait if the first attempt comes up empty (transient blips
            # caused us to mis-detect "end of results" on a prior run).
            cards_appeared = False
            for attempt in (1, 2):
                try:
                    page.wait_for_selector(JOB_CARD_SELECTOR, timeout=12000)
                    cards_appeared = True
                    break
                except PWTimeout:
                    # Check for LinkedIn's explicit "no matching jobs" banner —
                    # if present, this really is the end, no point retrying.
                    try:
                        has_banner = page.evaluate(
                            "() => (document.body.innerText || '').toLowerCase().includes('jobs you may be interested in') "
                            "|| (document.body.innerText || '').toLowerCase().includes('no matching jobs')"
                        )
                    except Exception:
                        has_banner = False
                    if has_banner:
                        print("  ! 'no matching jobs' banner detected — end of results")
                        break
                    if attempt == 1:
                        print("  · cards not visible yet, reloading and waiting longer")
                        try:
                            page.reload(wait_until="domcontentloaded")
                        except Exception:
                            pass
                        time.sleep(5)
            if not cards_appeared:
                print("  ! no job cards found on this page, treating as empty")
                empty_streak += 1
                if empty_streak >= 2:
                    break
                continue

            scroll_job_list(page)
            rows = extract_cards(page)
            raw_count = len(rows)
            if loc_re:
                rows = [r for r in rows if loc_re.search(r.get("location") or "")]
                print(
                    f"  + extracted {raw_count} cards, {len(rows)} match location filter",
                    flush=True,
                )
            else:
                print(f"  + extracted {raw_count} cards", flush=True)

            if not rows:
                empty_streak += 1
                if empty_streak >= 2:
                    print("  ! two empty pages in a row — stopping")
                    break
            else:
                empty_streak = 0
                all_rows.extend(rows)

            # Save progress every page so a crash doesn't lose work.
            dedup = deduplicate(all_rows)
            write_csv(dedup, out_csv)
            if out_jsonl:
                write_jsonl(dedup, out_jsonl)

            slow_sleep(1.5, 3.0)

        # When attached via CDP we DON'T close — that would close the user's Chrome.
        if not args.cdp_url:
            context.close()

    dedup = deduplicate(all_rows)
    write_csv(dedup, out_csv)
    if out_jsonl:
        write_jsonl(dedup, out_jsonl)
    print(f"\nDone. {len(dedup)} unique jobs.")
    return 0


if __name__ == "__main__":
    sys.exit(main())

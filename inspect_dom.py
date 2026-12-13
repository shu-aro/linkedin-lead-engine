"""Probe both /jobs/search/ and /jobs/search-results/ for selectable structures."""
from playwright.sync_api import sync_playwright
import json

URLS = [
    "https://www.linkedin.com/jobs/search/?keywords=GTM%20Engineer&start=0",
    "https://www.linkedin.com/jobs/search-results/?keywords=GTM%20Engineer&start=0",
]

PROBE = r"""
() => {
  // Wider net: anything that looks like a job card
  const probes = [
    'a[href*="/jobs/view/"]',
    '[data-job-id]',
    '[data-occludable-job-id]',
    '[data-entity-urn*="jobPosting"]',
    'li[data-row]',
    'ul[role="list"]',
    'ul li a[href*="/jobs/view/"]',
    'main ul',
    'main ol',
    'main li',
    '[componentkey]',
    '[componentname]',
    '[data-tracking-control-name*="job"]',
  ];
  const out = {};
  out.url = location.href;
  out.probes = probes.map(s => ({s, c: document.querySelectorAll(s).length}));

  // Inspect anchors going to /jobs/view/
  const anchors = Array.from(document.querySelectorAll('a[href*="/jobs/view/"]')).slice(0, 3);
  out.anchors = anchors.map(a => ({
    href: a.href,
    text: (a.innerText || '').slice(0, 120),
    parentTag: a.parentElement && a.parentElement.tagName,
    parentClasses: a.parentElement && a.parentElement.className.toString().slice(0, 120),
    grandTag: a.parentElement && a.parentElement.parentElement && a.parentElement.parentElement.tagName,
    grandClasses: a.parentElement && a.parentElement.parentElement && a.parentElement.parentElement.className.toString().slice(0, 120),
  }));

  // Look at any <li> inside main
  const mainLis = Array.from(document.querySelectorAll('main li')).slice(0, 3);
  out.mainLi = mainLis.map(li => ({
    classes: li.className.toString().slice(0, 200),
    data: Object.fromEntries(Object.entries(li.dataset)),
    componentkey: li.getAttribute('componentkey'),
    componentname: li.getAttribute('componentname'),
    htmlHead: li.outerHTML.slice(0, 600),
    text: (li.innerText || '').slice(0, 200),
  }));

  // Look at anything with componentname='*card*' or '*job*'
  const cks = Array.from(document.querySelectorAll('[componentname]')).slice(0, 30);
  out.componentnames = [...new Set(cks.map(e => e.getAttribute('componentname')))];

  return out;
}
"""

with sync_playwright() as p:
    b = p.chromium.connect_over_cdp("http://localhost:9222")
    ctx = b.contexts[0]
    page = None
    for pg in ctx.pages:
        if "linkedin.com" in (pg.url or ""):
            page = pg
            break
    if not page:
        page = ctx.new_page()

    for url in URLS:
        print(f"\n=========== {url} ===========")
        page.goto(url, wait_until="domcontentloaded")
        page.wait_for_timeout(2500)
        # Try to scroll within main to trigger lazy load
        page.evaluate("window.scrollTo(0, 600); document.querySelectorAll('main, [role=\"main\"]').forEach(e => e.scrollBy(0, 1500))")
        page.wait_for_timeout(2000)
        info = page.evaluate(PROBE)
        print(json.dumps(info, indent=2, ensure_ascii=False))

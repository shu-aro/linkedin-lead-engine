#!/usr/bin/env python3
"""Generate Sales Nav + LinkedIn lead-search URLs for each hiring company.

ZERO automation. Output is a clickable list — open at your own pace.
For each company in jobs.relevant.csv that we don't already have a connection
at (per matches.csv), emit a row with:
  - company name
  - n_open_roles (in our relevant set)
  - sample_roles (top 3)
  - sales_nav_search_url    (Sales Nav Lead Search, keyword-style)
  - linkedin_search_url     (regular LinkedIn people search, fallback)

Output:
  - lead_urls.csv      (machine-friendly)
  - lead_urls.md       (human-friendly, grouped + sorted, clickable)
"""
from __future__ import annotations

import csv
from collections import defaultdict
from pathlib import Path
from urllib.parse import quote, urlencode

HERE = Path(__file__).resolve().parent
JOBS_CSV = HERE / "jobs.relevant.csv"
MATCHES_CSV = HERE / "matches.csv"
OUT_CSV = HERE / "lead_urls.csv"
OUT_MD = HERE / "lead_urls.md"

# Title keywords to search for at each company. Bucket by company size when we
# later build size detection; for now use a broad union that covers both
# small-co founders and bigger-co GTM leads.
# Drop obvious LinkedIn aggregator pages / placeholder "companies" — these
# aren't real entities so no point chasing leads there.
PLACEHOLDER_COMPANIES = {
    "ChatGPT Jobs", "AI Jobs", "Tech Jobs", "Remote Jobs",
    "Stealth Startup", "Stealth Mode", "Stealth",
    "Self-employed", "Freelance", "Independent", "Independent Consultant",
    "Building", "TBD",
}


TITLE_KEYWORDS = [
    "Founder",
    "CEO",
    "Co-Founder",
    "Head of GTM",
    "Head of Growth",
    "Head of Sales",
    "VP Sales",
    "VP Growth",
    "GTM Lead",
    "Growth Lead",
    "Strategy Lead",
    "RevOps",
    "Revenue Operations",
]


def sales_nav_url(company: str) -> str:
    """Sales Nav Lead Search via the `keywords` param — no URN needed.

    Sales Nav's keyword field searches across name/title/company simultaneously,
    so `keywords="OpenAI" Founder OR CEO OR Growth` returns founders/CEOs/growth
    leads at OpenAI (plus some noise). Good enough for manual review.
    """
    title_or = " OR ".join(f'"{t}"' for t in TITLE_KEYWORDS)
    keywords = f'"{company}" ({title_or})'
    qs = urlencode({"keywords": keywords})
    return f"https://www.linkedin.com/sales/search/people?{qs}"


def linkedin_people_url(company: str) -> str:
    """Regular LinkedIn people search — works without Sales Nav."""
    title_or = " OR ".join(TITLE_KEYWORDS)
    keywords = f'{company} {title_or}'
    qs = urlencode({"keywords": keywords, "origin": "GLOBAL_SEARCH_HEADER"})
    return f"https://www.linkedin.com/search/results/people/?{qs}"


def linkedin_company_employees_url(company: str) -> str:
    """LinkedIn company-page people URL — best when the company's vanity URL
    is unknown, falls back to keyword. Just provides a third entry point.
    """
    return f"https://www.linkedin.com/search/results/all/?{urlencode({'keywords': company})}"


def main() -> int:
    jobs = list(csv.DictReader(JOBS_CSV.open(encoding="utf-8")))
    print(f"Read {len(jobs)} relevant jobs from {JOBS_CSV.name}")

    # Companies we already have warm connections at — skip them.
    connected_companies: set[str] = set()
    if MATCHES_CSV.exists():
        for r in csv.DictReader(MATCHES_CSV.open(encoding="utf-8")):
            c = (r.get("matched_company") or "").strip().lower()
            if c:
                connected_companies.add(c)
    print(f"Companies with existing warm connections (skipped): {len(connected_companies)}")

    # Group jobs by company.
    by_company: dict[str, list[dict]] = defaultdict(list)
    for j in jobs:
        c = (j.get("company") or "").strip()
        if c:
            by_company[c].append(j)

    placeholder_norms = {c.lower() for c in PLACEHOLDER_COMPANIES}

    rows = []
    for company, postings in by_company.items():
        if company.lower() in connected_companies:
            continue
        if company.lower() in placeholder_norms:
            continue
        titles = [p.get("title", "") for p in postings]
        rows.append({
            "company": company,
            "n_open_roles": len(postings),
            "sample_roles": " | ".join(titles[:3]),
            "sales_nav_search_url": sales_nav_url(company),
            "linkedin_search_url": linkedin_people_url(company),
            "linkedin_company_search_url": linkedin_company_employees_url(company),
        })

    # Sort: companies with the most open roles first (highest signal of GTM investment).
    rows.sort(key=lambda r: (-r["n_open_roles"], r["company"].lower()))

    # CSV
    fields = ["company", "n_open_roles", "sample_roles",
              "sales_nav_search_url", "linkedin_search_url", "linkedin_company_search_url"]
    with OUT_CSV.open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=fields)
        w.writeheader()
        w.writerows(rows)
    print(f"\nWrote {len(rows)} companies -> {OUT_CSV}")

    # Markdown — grouped by role count, clickable links
    md = [
        "# Lead-search URLs for unenriched hiring companies",
        "",
        f"_{len(rows)} companies to manually look up. Click the Sales Nav link first; if it yields nothing, fall back to the plain LinkedIn link._",
        "",
        f"Already-warm companies (in matches.md, skipped here): {len(connected_companies)}",
        "",
        "---",
        "",
    ]

    for r in rows:
        md.append(f"## {r['company']} ({r['n_open_roles']} open)")
        md.append("")
        md.append(f"_Sample roles:_ {r['sample_roles']}")
        md.append("")
        md.append(f"- [Sales Nav lead search]({r['sales_nav_search_url']})")
        md.append(f"- [LinkedIn people search]({r['linkedin_search_url']})")
        md.append(f"- [LinkedIn company-name search]({r['linkedin_company_search_url']})")
        md.append("")

    OUT_MD.write_text("\n".join(md), encoding="utf-8")
    print(f"Wrote markdown view -> {OUT_MD}")
    print(f"\nTop 10 by role count (highest GTM investment signal):")
    for r in rows[:10]:
        print(f"  {r['n_open_roles']:3d}  {r['company']}")
    return 0


if __name__ == "__main__":
    import sys
    sys.exit(main())

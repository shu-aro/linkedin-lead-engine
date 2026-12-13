#!/usr/bin/env python3
"""Find connections who work at any company in jobs.csv.

Reads:
  - jobs.csv (hiring companies, from scrape_linkedin_jobs.py)
  - Connections.csv (your LinkedIn data export; set CONNECTIONS_CSV to its path)

Writes:
  - matches.csv : one row per (connection, hiring-job) pair
  - matches.md  : human-readable grouped-by-company summary
"""
from __future__ import annotations

import csv
import os
import re
import sys
from collections import defaultdict
from pathlib import Path

# Prefer the cleaned/relevant jobs file when present; fall back to raw.
_relevant = Path(__file__).resolve().parent / "jobs.relevant.csv"
_raw = Path(__file__).resolve().parent / "jobs.csv"
JOBS_CSV = _relevant if _relevant.exists() else _raw
CONN_CSV = Path(os.environ.get("CONNECTIONS_CSV", "~/Downloads/LinkedIn/Connections.csv")).expanduser()
OUT_CSV = Path(__file__).resolve().parent / "matches.csv"
OUT_MD = Path(__file__).resolve().parent / "matches.md"


# Strip only unambiguous corporate suffixes. Avoid stripping "ai", "io",
# "labs", "technologies", etc. — those are often part of the actual brand
# (e.g. "Simple AI" is a real company, not a generic "Simple").
SUFFIX_RE = re.compile(
    r"\b(inc\.?|incorporated|llc|l\.?l\.?c\.?|ltd\.?|limited|corp\.?|corporation|"
    r"gmbh|plc|s\.?a\.?|pvt\.?|private limited|holdings?)\b",
    re.IGNORECASE,
)

# Generic placeholders that are NOT real companies — match against any of them
# produces spurious matches across unrelated entities.
PLACEHOLDER_COMPANY_NAMES = [
    "Stealth Startup", "Stealth Mode", "Stealth", "Self-employed",
    "Freelance", "Independent Consultant", "Independent",
    "Building something new", "Building", "TBD",
]
PUNCT_RE = re.compile(r"[^\w\s]")
WS_RE = re.compile(r"\s+")


def norm(name: str) -> str:
    if not name:
        return ""
    s = name.lower().strip()
    s = SUFFIX_RE.sub("", s)
    s = PUNCT_RE.sub(" ", s)
    s = WS_RE.sub(" ", s).strip()
    return s


def load_connections(path: Path) -> list[dict]:
    """LinkedIn's export has a 3-line preamble before the actual CSV header."""
    with path.open(encoding="utf-8") as f:
        lines = f.readlines()
    # Find the real header row
    header_idx = next(
        (i for i, line in enumerate(lines) if line.startswith("First Name,")),
        None,
    )
    if header_idx is None:
        raise ValueError("Couldn't find 'First Name,...' header in connections file")
    rows = list(csv.DictReader(lines[header_idx:]))
    return rows


def main() -> int:
    placeholder_norms = {norm(s) for s in PLACEHOLDER_COMPANY_NAMES}

    jobs = list(csv.DictReader(JOBS_CSV.open(encoding="utf-8")))
    conns = load_connections(CONN_CSV)
    print(f"Jobs: {len(jobs)}  Connections: {len(conns)}")

    # Build hiring-company index: normalized company -> list of jobs
    jobs_by_company: dict[str, list[dict]] = defaultdict(list)
    for j in jobs:
        c = j.get("company") or ""
        if c:
            jobs_by_company[norm(c)].append(j)
    print(f"Unique hiring companies (normalized): {len(jobs_by_company)}")

    # Match connections to hiring companies.
    # Use exact normalized match first; then substring match in both directions
    # (e.g. "OpenAI" connection can match "OpenAI, Inc" job, and vice versa).
    matches: list[dict] = []
    norm_companies = list(jobs_by_company.keys())

    for c in conns:
        person_company = c.get("Company") or ""
        if not person_company:
            continue
        person_norm = norm(person_company)
        if not person_norm:
            continue

        matched_companies: set[str] = set()
        if person_norm in jobs_by_company and person_norm not in placeholder_norms:
            matched_companies.add(person_norm)

        for hc in matched_companies:
            for job in jobs_by_company[hc]:
                matches.append({
                    "person_name": f"{c.get('First Name','')} {c.get('Last Name','')}".strip(),
                    "person_company": person_company,
                    "person_position": c.get("Position", ""),
                    "person_url": c.get("URL", ""),
                    "person_email": c.get("Email Address", ""),
                    "connected_on": c.get("Connected On", ""),
                    "matched_company": job.get("company", ""),
                    "job_title": job.get("title", ""),
                    "job_location": job.get("location", ""),
                    "job_url": job.get("url", ""),
                })

    # De-duplicate (same person could match same job multiple times via substring rules)
    seen = set()
    deduped = []
    for m in matches:
        key = (m["person_url"] or m["person_name"], m["job_url"] or m["job_title"])
        if key in seen:
            continue
        seen.add(key)
        deduped.append(m)

    deduped.sort(key=lambda m: (m["matched_company"].lower(), m["person_name"].lower()))

    # Write CSV
    if deduped:
        fields = list(deduped[0].keys())
        with OUT_CSV.open("w", newline="", encoding="utf-8") as f:
            w = csv.DictWriter(f, fieldnames=fields)
            w.writeheader()
            w.writerows(deduped)
        print(f"\nWrote {len(deduped)} matches -> {OUT_CSV}")
    else:
        print("\nNo matches found.")
        return 0

    # Group by company for markdown output
    by_company: dict[str, list[dict]] = defaultdict(list)
    for m in deduped:
        by_company[m["matched_company"]].append(m)

    md_lines = ["# Connections at hiring companies\n"]
    md_lines.append(
        f"_{len({m['person_name'] for m in deduped})} unique connections at "
        f"{len(by_company)} companies, {len({m['job_url'] for m in deduped})} job postings_\n"
    )

    for company in sorted(by_company.keys(), key=lambda x: x.lower()):
        people = by_company[company]
        unique_people = {}
        for p in people:
            unique_people.setdefault(p["person_name"], p)
        job_urls = sorted({(p["job_title"], p["job_url"], p["job_location"]) for p in people})

        md_lines.append(f"\n## {company}")
        md_lines.append("\n**Open roles:**")
        for title, url, loc in job_urls:
            md_lines.append(f"- [{title}]({url}) — _{loc}_")
        md_lines.append("\n**Your connections there:**")
        for name, info in sorted(unique_people.items(), key=lambda kv: kv[0].lower()):
            line = f"- **{name}** — {info['person_position']}"
            if info["person_url"]:
                line += f"  [profile]({info['person_url']})"
            if info["person_email"]:
                line += f"  ✉ {info['person_email']}"
            md_lines.append(line)

    OUT_MD.write_text("\n".join(md_lines), encoding="utf-8")
    print(f"Wrote markdown summary -> {OUT_MD}")

    print(f"\nSummary:")
    print(f"  Unique connections matched: {len({m['person_name'] for m in deduped})}")
    print(f"  Hiring companies with connections: {len(by_company)}")
    print(f"\nTop companies by connection count:")
    for co, ps in sorted(by_company.items(), key=lambda kv: -len({p['person_name'] for p in kv[1]}))[:15]:
        n = len({p["person_name"] for p in ps})
        print(f"  {n:3d}  {co}")

    return 0


if __name__ == "__main__":
    sys.exit(main())

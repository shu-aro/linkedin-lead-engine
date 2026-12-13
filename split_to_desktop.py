#!/usr/bin/env python3
"""Split leads_final.csv into warm + cold sheets with company descriptions.

Writes:
  ~/Desktop/warm_leads.csv  — your 1st-degree connections, grouped by company
  ~/Desktop/cold_leads.csv  — Sales Nav enrichment, ranked, with descriptions
  ~/Desktop/companies.csv   — one row per company w/ description + open roles
"""
from __future__ import annotations

import csv
from collections import defaultdict
from pathlib import Path

from company_descriptions import describe

HERE = Path(__file__).resolve().parent
SRC = HERE / "leads_final.csv"
JOBS_REL = HERE / "jobs.relevant.csv"
DESKTOP = Path.home() / "Desktop"
DESKTOP.mkdir(parents=True, exist_ok=True)

OUT_WARM = DESKTOP / "warm_leads.csv"
OUT_COLD = DESKTOP / "cold_leads.csv"
OUT_COMPANIES = DESKTOP / "companies.csv"


def main() -> int:
    rows = list(csv.DictReader(SRC.open(encoding="utf-8")))
    print(f"Read {len(rows)} rows from {SRC.name}")

    # Index per-company job postings: [(title, url), ...]
    jobs_by_co: dict[str, list[tuple[str, str]]] = defaultdict(list)
    for j in csv.DictReader(JOBS_REL.open(encoding="utf-8")):
        # Strip the long tracking query string off the LinkedIn job URL so it stays readable in a spreadsheet.
        clean_url = (j.get("url") or "").split("?")[0]
        jobs_by_co[j["company"]].append((j["title"], clean_url))

    warm = [r for r in rows if r.get("tier") == "warm"]
    cold = [r for r in rows if r.get("tier") == "cold"]

    def join_titles(co: str) -> str:
        return " | ".join(t for t, _ in jobs_by_co.get(co, []))

    def join_urls(co: str) -> str:
        return " | ".join(u for _, u in jobs_by_co.get(co, []))

    # --- WARM SHEET ---
    warm_fields = [
        "company", "company_description",
        "person_name", "person_title", "person_url", "person_email",
        "icp_labels",  # "1st-degree connection · ICP fit" or "intro path"
        "n_open_roles", "open_roles", "job_urls",
    ]
    with OUT_WARM.open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=warm_fields)
        w.writeheader()
        for r in warm:
            w.writerow({
                "company": r["company"],
                "company_description": describe(r["company"]),
                "person_name": r["person_name"],
                "person_title": r["person_title"],
                "person_url": r["person_url"],
                "person_email": r.get("person_email", ""),
                "icp_labels": r["icp_labels"],
                "n_open_roles": r["n_open_roles"],
                "open_roles": join_titles(r["company"]),
                "job_urls": join_urls(r["company"]),
            })

    # Count warm connections per company so each cold-lead row can show
    # "this company has X warm contacts in the warm sheet."
    warm_count_by_co: dict[str, int] = defaultdict(int)
    for r in warm:
        warm_count_by_co[r["company"]] += 1

    # --- COLD SHEET (cold leads only, with company-level context merged in) ---
    cold_fields = [
        "company", "company_description", "n_open_roles", "open_roles", "job_urls",
        "n_warm_connections_at_company",
        "rank", "person_name", "person_title", "person_location",
        "icp_labels", "signals", "quality_score",
        "person_url",
    ]
    with OUT_COLD.open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=cold_fields)
        w.writeheader()
        for r in cold:
            w.writerow({
                "company": r["company"],
                "company_description": describe(r["company"]),
                "n_open_roles": r["n_open_roles"],
                "open_roles": join_titles(r["company"]),
                "job_urls": join_urls(r["company"]),
                "n_warm_connections_at_company": warm_count_by_co.get(r["company"], 0),
                "rank": r["rank"],
                "person_name": r["person_name"],
                "person_title": r["person_title"],
                "person_location": r["person_location"],
                "icp_labels": r["icp_labels"],
                "signals": r["signals"],
                "quality_score": r["quality_score"],
                "person_url": r["person_url"],
            })

    # Companies sheet removed — its info is merged into every cold-lead row.
    if OUT_COMPANIES.exists():
        OUT_COMPANIES.unlink()
    print(f"\n✓ {OUT_WARM.name}      — {len(warm)} warm rows")
    print(f"✓ {OUT_COLD.name}      — {len(cold)} cold rows with company description + n_open_roles + n_warm_at_company merged in")
    print(f"  (deleted: companies.csv — its data is now columns on every cold row)")
    return 0


if __name__ == "__main__":
    import sys
    sys.exit(main())

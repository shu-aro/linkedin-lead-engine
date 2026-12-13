#!/usr/bin/env python3
"""Build the outreach brief.

Combines:
  - matches.csv      — warm connections at hiring companies (your network)
  - enrichment.csv   — cold targets discovered via Sales Nav

Writes:
  - leads_final.csv  — all leads, one row each, tagged warm vs cold
  - leads_final.md   — grouped by company, sorted by best signal, ready to act on
"""
from __future__ import annotations

import csv
import re
from collections import defaultdict
from pathlib import Path

# Same ICP signal as the Sales Nav enrichment — used to rank/filter warm
# connections too. A connection at Google who's a Solutions Engineer is more
# valuable than one who's a generic SWE; a Director of Sales is even better.
GTM_TITLE_RE = re.compile(
    r"\b("
    r"founder|ceo|cmo|cro|cso|founding\s+(gtm|growth|sales|solutions?|customer|partner)|"
    r"head\s+of\s+(gtm|growth|sales|revenue|marketing|partner|customer|strategy)|"
    r"vp\s+of\s+(gtm|growth|sales|revenue|marketing|strategy)|"
    r"director\s+of\s+(gtm|growth|sales|revenue|marketing|strategy|partner|customer)|"
    r"(gtm|growth|solutions?|sales|pre[\- ]?sales|partner|customer|field|integration|"
    r"implementation|onboarding|revops?|marketing|lifecycle|revenue)\s+(engineer|architect)|"
    r"(gtm|growth|sales|revenue|marketing)\s+(lead|manager|director|head)|"
    r"\bgtm\b|chief\s+(strategy|revenue|marketing)\s+officer|"
    r"head\s+of\s+(go.to.market|sales\s+engineering|solutions?\s+engineering)|"
    r"strategic\s+partner|partnerships"
    r")\b",
    re.IGNORECASE,
)


def is_gtm_fit(title: str) -> bool:
    return bool(GTM_TITLE_RE.search(title or ""))

HERE = Path(__file__).resolve().parent
MATCHES_CSV = HERE / "matches.csv"
ENRICH_CSV = HERE / "enrichment.csv"
JOBS_REL_CSV = HERE / "jobs.relevant.csv"
OUT_CSV = HERE / "leads_final.csv"
OUT_MD = HERE / "leads_final.md"


def main() -> int:
    # Map of company -> list of roles they're hiring
    jobs_by_co: dict[str, list[dict]] = defaultdict(list)
    for r in csv.DictReader(JOBS_REL_CSV.open(encoding="utf-8")):
        jobs_by_co[r["company"]].append(r)

    # WARM leads (existing connections), split by ICP fit
    warm_fit_by_co: dict[str, list[dict]] = defaultdict(list)
    warm_intro_by_co: dict[str, list[dict]] = defaultdict(list)
    seen_warm: set[tuple[str, str]] = set()
    if MATCHES_CSV.exists():
        for r in csv.DictReader(MATCHES_CSV.open(encoding="utf-8")):
            co = r.get("matched_company") or ""
            key = (co, r.get("person_url") or r.get("person_name"))
            if not co or key in seen_warm:
                continue
            seen_warm.add(key)
            title = r.get("person_position", "")
            entry = {
                "tier": "warm",
                "name": r.get("person_name", ""),
                "title": title,
                "company": co,
                "location": "",
                "url": r.get("person_url", ""),
                "email": r.get("person_email", ""),
                "icp_labels": "1st-degree connection" + (" · ICP fit" if is_gtm_fit(title) else " · intro path"),
                "signals": "",
                "score": 100 if is_gtm_fit(title) else 50,
                "rank": 0,
            }
            if is_gtm_fit(title):
                warm_fit_by_co[co].append(entry)
            else:
                warm_intro_by_co[co].append(entry)

    # Combined warm dict for company-sort key only (any warm connection counts)
    warm_by_co: dict[str, list[dict]] = defaultdict(list)
    for co in set(warm_fit_by_co) | set(warm_intro_by_co):
        warm_by_co[co] = warm_fit_by_co.get(co, []) + warm_intro_by_co.get(co, [])

    # COLD leads (Sales Nav enrichment)
    cold_by_co: dict[str, list[dict]] = defaultdict(list)
    for r in csv.DictReader(ENRICH_CSV.open(encoding="utf-8")):
        co = r.get("search_company") or ""
        if not co:
            continue
        cold_by_co[co].append({
            "tier": "cold",
            "name": r.get("person_name", ""),
            "title": r.get("person_title", ""),
            "company": r.get("person_company") or co,
            "location": r.get("person_location", ""),
            "url": r.get("sales_nav_url", ""),
            "email": "",
            "icp_labels": r.get("icp_labels", ""),
            "signals": r.get("signals", ""),
            "score": float(r.get("quality_score") or 0),
            "rank": int(r.get("rank") or 9),
            "tenure": r.get("tenure", ""),
            "connection_degree": r.get("connection_degree", ""),
            "recent_posts": r.get("recent_posts", ""),
        })

    all_companies = set(jobs_by_co.keys())
    # Tier 0: warm-fit connection present (best — direct intro target)
    # Tier 1: cold-enriched only (no warm), sort by open roles
    # Tier 2: only warm intro paths (no GTM-fit warm, no cold) — rare
    def co_sort_key(co):
        has_fit = bool(warm_fit_by_co.get(co))
        has_cold = bool(cold_by_co.get(co))
        has_intro_only = bool(warm_intro_by_co.get(co)) and not has_fit
        if has_fit:
            tier = 0
        elif has_cold:
            tier = 1
        elif has_intro_only:
            tier = 2
        else:
            tier = 3
        n_roles = len(jobs_by_co.get(co, []))
        return (tier, -n_roles, co.lower())

    sorted_companies = sorted(all_companies, key=co_sort_key)

    # --- CSV ---
    fields = ["company", "tier", "rank", "person_name", "person_title", "person_location",
              "icp_labels", "signals", "quality_score", "person_url", "person_email",
              "n_open_roles", "sample_role"]
    with OUT_CSV.open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=fields)
        w.writeheader()
        for co in sorted_companies:
            postings = jobs_by_co.get(co, [])
            sample_role = postings[0]["title"] if postings else ""
            rows = warm_by_co.get(co, []) + sorted(cold_by_co.get(co, []), key=lambda r: r["rank"])
            for r in rows:
                w.writerow({
                    "company": co,
                    "tier": r["tier"],
                    "rank": r.get("rank", ""),
                    "person_name": r["name"],
                    "person_title": r["title"],
                    "person_location": r["location"],
                    "icp_labels": r["icp_labels"],
                    "signals": r["signals"],
                    "quality_score": r["score"] if r["tier"] == "cold" else "",
                    "person_url": r["url"],
                    "person_email": r["email"],
                    "n_open_roles": len(postings),
                    "sample_role": sample_role,
                })

    # --- Markdown ---
    n_warm_people = sum(len(v) for v in warm_by_co.values())
    n_cold_people = sum(len(v) for v in cold_by_co.values())
    md = [
        "# Outbound lead brief",
        "",
        f"_{len(all_companies)} hiring companies · "
        f"**{n_warm_people} warm 1st-degree connections** + "
        f"**{n_cold_people} cold-enriched Sales-Nav leads** = "
        f"{n_warm_people + n_cold_people} total people to consider._",
        "",
        "Order: companies where you already have a 1st-degree connection come first, then "
        "by number of open roles. Within each company, warm contacts before cold; cold "
        "ranked by Sales-Nav signal score (SF / tenure / posts / 2nd-degree / title fit).",
        "",
        "---",
        "",
    ]

    for co in sorted_companies:
        postings = jobs_by_co.get(co, [])
        cold = sorted(cold_by_co.get(co, []), key=lambda r: r["rank"])
        has_warm_fit = bool(warm_fit_by_co.get(co))
        has_warm_intro = bool(warm_intro_by_co.get(co))
        if not has_warm_fit and not has_warm_intro and not cold:
            continue
        warm_badge = "🎯 WARM FIT" if has_warm_fit else ("🤝 INTRO PATH" if has_warm_intro else "")
        md.append(f"## {co}  {warm_badge}".rstrip())
        md.append(f"_{len(postings)} open role{'s' if len(postings) != 1 else ''}: "
                  f"{', '.join(p['title'][:60] for p in postings[:3])}_")
        md.append("")

        warm_fit = warm_fit_by_co.get(co, [])
        warm_intro = warm_intro_by_co.get(co, [])
        if warm_fit:
            md.append("**🎯 Warm connections in GTM-fit roles (DM directly):**")
            for w in warm_fit:
                line = f"- **{w['name']}** — {w['title']}"
                if w["url"]:
                    line += f"  ·  [profile]({w['url']})"
                if w["email"]:
                    line += f"  ·  ✉ {w['email']}"
                md.append(line)
            md.append("")
        if warm_intro:
            shown = warm_intro[:5]
            hidden = len(warm_intro) - len(shown)
            md.append(f"**🤝 Warm connections in other roles (intro path) — showing {len(shown)} of {len(warm_intro)}:**")
            for w in shown:
                line = f"- {w['name']} — {w['title']}"
                if w["url"]:
                    line += f"  ·  [profile]({w['url']})"
                md.append(line)
            if hidden:
                md.append(f"- _… +{hidden} more in `matches.csv` (filter by `matched_company == {co!r}`)_")
            md.append("")

        if cold:
            md.append("**Sales-Nav enriched targets:**")
            for c in cold:
                signals = c["signals"] or "-"
                line = (f"- _#{c['rank']}_ **{c['name']}** — {c['title']}  "
                        f"·  📍 {c['location'] or '?'}  "
                        f"·  score {c['score']}  ·  signals: `{signals}`  "
                        f"·  labels: `{c['icp_labels']}`")
                if c["url"]:
                    line += f"  ·  [sales-nav]({c['url']})"
                md.append(line)
            md.append("")
        md.append("---")
        md.append("")

    OUT_MD.write_text("\n".join(md), encoding="utf-8")
    print(f"Wrote {len(sorted_companies)} companies to {OUT_CSV}")
    print(f"Wrote markdown brief to {OUT_MD}")
    print()
    print(f"Total companies in brief: {sum(1 for co in sorted_companies if warm_by_co.get(co) or cold_by_co.get(co))}")
    print(f"  Warm-connection companies: {len(warm_by_co)}")
    print(f"  Cold-enriched companies:   {len(cold_by_co)}")
    print(f"Total people: {n_warm_people + n_cold_people}  ({n_warm_people} warm + {n_cold_people} cold)")
    return 0


if __name__ == "__main__":
    import sys
    sys.exit(main())

#!/usr/bin/env python3
"""Rule-based job-title classifier for the product's ICP.

Reads:  jobs.csv
Writes: jobs.relevant.csv (in-scope), jobs.dropped.csv (rejected with reason)

In-scope roles for selling to GTM teams:
  - GTM / Growth / RevOps engineering
  - Solutions / Sales / Pre-Sales / Field / Partner engineering
  - Customer / Implementation / Deployment / Onboarding engineering
  - Developer Relations / Marketing / Lifecycle engineering

Hard reject (even if a positive keyword also matches):
  - Forward Deployed Engineer (a different ICP)
"""
from __future__ import annotations

import csv
import re
import sys
from collections import Counter
from pathlib import Path

HERE = Path(__file__).resolve().parent
IN_CSV = HERE / "jobs.csv"
OUT_KEEP = HERE / "jobs.relevant.csv"
OUT_DROP = HERE / "jobs.dropped.csv"


# Each rule: (label, regex). Title is matched case-insensitively. Order matters
# only for the "matched_rule" label written to the kept CSV.
POSITIVE_RULES: list[tuple[str, re.Pattern]] = [
    ("gtm",                   re.compile(r"\bgtm\b", re.IGNORECASE)),
    ("go-to-market",          re.compile(r"\bgo[\- ]?to[\- ]?market\b", re.IGNORECASE)),
    ("growth-engineer",       re.compile(r"\bgrowth\s+(engineer|engineering|architect|lead)\b", re.IGNORECASE)),
    ("solutions-engineer",    re.compile(r"\bsolutions?\s+(engineer|engineering|architect)\b", re.IGNORECASE)),
    ("sales-engineer",        re.compile(r"\bsales\s+engineer\b", re.IGNORECASE)),
    ("presales-engineer",     re.compile(r"\bpre[\- ]?sales\s+engineer\b", re.IGNORECASE)),
    ("technical-sales",       re.compile(r"\btechnical\s+sales\b", re.IGNORECASE)),
    ("field-engineer",        re.compile(r"\bfield\s+(engineer|engineering|solutions?\s+engineer)\b", re.IGNORECASE)),
    ("partner-engineer",      re.compile(r"\bpartner\s+(engineer|engineering|solutions?\s+engineer)\b", re.IGNORECASE)),
    ("customer-engineer",     re.compile(r"\bcustomer\s+(engineer|engineering)\b", re.IGNORECASE)),
    ("customer-success-eng",  re.compile(r"\bcustomer\s+success\s+(engineer|engineering)\b", re.IGNORECASE)),
    ("deployment-engineer",   re.compile(r"\bdeployment\s+engineer\b", re.IGNORECASE)),
    ("implementation-eng",    re.compile(r"\bimplementation\s+engineer\b", re.IGNORECASE)),
    ("onboarding-engineer",   re.compile(r"\bonboarding\s+engineer\b", re.IGNORECASE)),
    ("integration-engineer",  re.compile(r"\bintegration\s+engineer\b", re.IGNORECASE)),
    ("revops-engineer",       re.compile(r"\brev[\- ]?ops?\b|\brevenue\s+operations?\b|\brevenue\s+engineer\b", re.IGNORECASE)),
    ("developer-relations",   re.compile(r"\bdeveloper\s+(advocate|relations)\b|\bdevrel\b", re.IGNORECASE)),
    ("marketing-engineer",    re.compile(r"\bmarketing\s+engineer\b", re.IGNORECASE)),
    ("lifecycle-engineer",    re.compile(r"\blifecycle\s+engineer\b", re.IGNORECASE)),
    ("demand-gen",            re.compile(r"\bdemand\s+gen(eration)?\b", re.IGNORECASE)),
    # Added after first-pass audit:
    ("enablement-engineer",   re.compile(r"\b(sales\s+)?enablement\s+(engineer|architect|lead)\b|\bai\s+enablement\b", re.IGNORECASE)),
    ("deployment-lead",       re.compile(r"\b(field|technical|customer|product|solutions?)\s+deployment\s+(lead|manager|architect)\b|\bdeployment\s+lead\b", re.IGNORECASE)),
    ("ecosystem-engineer",    re.compile(r"\becosystem\s+(engineer|engineering|architect|lead)\b", re.IGNORECASE)),
    ("growth-marketing-eng",  re.compile(r"\bgrowth\s+marketing\s+engineer\b", re.IGNORECASE)),
    # Added after second-pass audit on jobs.dropped.csv:
    # Engineer-titled roles with "Growth" as a modifier (post-comma or via "&"):
    # e.g. "Product Engineer, Growth & AI Learning", "Software Engineer, Growth"
    ("growth-mod-engineer",   re.compile(r"\b(product|software|staff|principal|senior)\s+engineer[,\s]+.*\bgrowth\b", re.IGNORECASE)),
    # "Founding Growth Partner" and similar non-Engineer Founding-Growth combos
    ("founding-growth-partner", re.compile(r"\bfounding\s+(growth|gtm|sales|solutions?|customer|revenue|marketing)\s+(partner|lead|hire)\b", re.IGNORECASE)),
    # Customer-Success Engineer when "Customer" is missing (e.g. "AI Success Engineer")
    ("success-engineer",      re.compile(r"\b(ai\s+|customer\s+)?success\s+engineer\b", re.IGNORECASE)),
    # Developer Evangelist (internal DevRel — the negative-list "ambassador" rule
    # in sales_nav_enrich uses just "ambassador", so this is symmetric).
    ("devrel-evangelist",     re.compile(r"\bdeveloper\s+evangelist\b|\bdev\s*rel\b", re.IGNORECASE)),
    # Pre-Sales as a *suffix*-style modifier: "Staff Applied AI Engineer - Pre-Sales"
    ("presales-modifier",     re.compile(r"\bengineer\b.*\bpre[\- ]?sales\b|\bpre[\- ]?sales\b.*\bengineer\b", re.IGNORECASE)),
]

# Hard reject — overrides any positive match.
HARD_REJECT: list[tuple[str, re.Pattern]] = [
    ("forward-deployed",      re.compile(r"\bforward[\- ]?deployed\b|\bfde\b", re.IGNORECASE)),
    # Hardware / aerospace "integration" roles slip past integration-engineer
    # without these. The ICP is software GTM teams, not embedded.
    ("system-integration",    re.compile(r"\b(system|mission|hardware|embedded|firmware)\s+integration\b", re.IGNORECASE)),
]


def classify(title: str) -> tuple[bool, str]:
    """Return (kept, reason_or_label)."""
    for label, rx in HARD_REJECT:
        if rx.search(title):
            return False, f"reject:{label}"
    matched = [label for label, rx in POSITIVE_RULES if rx.search(title)]
    if matched:
        return True, ",".join(matched)
    return False, "no-positive-match"


def main() -> int:
    rows = list(csv.DictReader(IN_CSV.open(encoding="utf-8")))
    print(f"Read {len(rows)} rows from {IN_CSV}")

    kept: list[dict] = []
    dropped: list[dict] = []
    for r in rows:
        ok, label = classify(r.get("title", ""))
        copy = dict(r)
        copy["match_label"] = label
        (kept if ok else dropped).append(copy)

    fields_keep = list(kept[0].keys()) if kept else ["job_id", "title", "company", "location", "match_label", "url"]
    fields_drop = list(dropped[0].keys()) if dropped else fields_keep

    with OUT_KEEP.open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=fields_keep)
        w.writeheader()
        w.writerows(kept)
    with OUT_DROP.open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=fields_drop)
        w.writeheader()
        w.writerows(dropped)

    print(f"\nKept:    {len(kept):4d}  -> {OUT_KEEP.name}")
    print(f"Dropped: {len(dropped):4d}  -> {OUT_DROP.name}")
    print(f"  (Unique hiring companies kept: {len({r['company'] for r in kept})})")

    print("\nKept by rule:")
    for label, n in Counter(r["match_label"] for r in kept).most_common():
        print(f"  {n:4d}  {label}")

    print("\nDropped reasons:")
    for label, n in Counter(r["match_label"] for r in dropped).most_common():
        print(f"  {n:4d}  {label}")

    print("\nSample of DROPPED titles (audit these — flag any I shouldn't have dropped):")
    for r in dropped[:30]:
        print(f"  - {r['title'][:70]:70s}  @ {r['company'][:30]:30s}  [{r['match_label']}]")

    return 0


if __name__ == "__main__":
    sys.exit(main())

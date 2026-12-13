"""One-line descriptions of hiring companies, shown next to each lead in the brief.

Fill DESCRIPTIONS with the companies you target. Unknown companies get a dash."""

DESCRIPTIONS: dict[str, str] = {
    # "Example Co": "What they do, in one line.",
}


def describe(company: str) -> str:
    """Return the description if known; otherwise a generic note."""
    if not company:
        return ""
    if company in DESCRIPTIONS:
        return DESCRIPTIONS[company]
    # Fuzzy: try without trailing punctuation/suffix
    bare = company.split(",")[0].split("(")[0].strip()
    if bare in DESCRIPTIONS:
        return DESCRIPTIONS[bare]
    return "—"

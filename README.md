# LinkedIn Lead Engine

Finds companies that are hiring for the role your product serves, then finds the right people there: warm contacts from your own network first, then cold leads, ranked and ready to act on.

The idea: a company hiring GTM engineers right now has the problem a GTM tool solves, and a budget for it. Job posts are the buying signal.

On its first run it turned LinkedIn job posts into 213 relevant roles at 171 companies, then 431 people to contact: 69 warm first-degree connections and 362 ranked cold leads.

## The pipeline

| Step | Script | What it does |
|---|---|---|
| 1 | `scrape_linkedin_jobs.py` | Pages through a LinkedIn job search and saves every post (`jobs.csv`) |
| 2 | `clean_jobs.py` | Rule-based title filter: keeps the roles that fit the ICP, logs why the rest were dropped |
| 3 | `match_connections.py` | Matches hiring companies against your LinkedIn connections export (warm leads) |
| 4 | `generate_lead_urls.py` | Builds Sales Navigator and LinkedIn people-search links for companies with no warm contact |
| 5 | `sales_nav_enrich.py` | Reads the top results for each company (read-only, slow on purpose, capped per session) and scores titles against the ICP |
| 6 | `build_leads_brief.py` | Merges warm and cold into one ranked brief (`leads_final.csv` and `.md`) |
| 7 | `split_to_desktop.py` | Splits the brief into warm and cold sheets with company notes (`company_descriptions.py`) |

`inspect_dom.py` is a debugging helper for when LinkedIn changes its page structure.

To aim it at your own product, edit the title rules in `clean_jobs.py` and `ICP_TITLE_PATTERNS` in `sales_nav_enrich.py`.

## Setup

```bash
pip install playwright
python -m playwright install chromium
```

## Step 1: scrape job posts

```bash
python scrape_linkedin_jobs.py \
  --url "https://www.linkedin.com/jobs/search-results/?keywords=GTM%20Engineer" \
  --max-pages 40 \
  --out jobs.csv
```

A Chromium window opens. Sign in to LinkedIn, complete any 2FA or captcha, then press Enter in the terminal. The session is saved to `./user_data` (git-ignored) for later runs, which can use `--headless`.

For step 3, download your connections from LinkedIn (Settings > Data privacy > Get a copy of your data) and set `CONNECTIONS_CSV` to the file's path.

## Notes

- LinkedIn paginates 25 results per page and caps total search results around
  page 40 (~1000 jobs). The script stops automatically after two empty pages.
- The script saves progress after every page, so an interruption only loses
  the in-flight page.
- LinkedIn does not love scrapers. The script throttles with small random
  sleeps; if you see captchas or unusual-activity warnings, slow it down
  further or run without `--headless` and click through them.
- The `currentJobId` parameter from the source URL is dropped when paginating
  so the right-hand detail pane doesn't keep snapping back to the same job.

## Output columns

`job_id, title, company, location, posted, insights, url`

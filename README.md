# AI × Life Science Jobs (US)

A GitHub Pages site listing AI/ML job openings at US drug-discovery, genomics, pathology,
medical-imaging, and pharma companies. A GitHub Action re-scrapes every day at 10am Eastern.

- `scraper/companies.json` lists the companies that get scraped. Edit it to add or remove companies.
- `scraper/scrape.py` pulls from public Greenhouse, Lever, Ashby, and Workday APIs. It keeps
  AI/ML titles in US locations and writes `docs/jobs.json`. It only uses the Python standard library.
- `docs/index.html` is the site, with search, sector/company filters, date range, and
  Imaging, Internship, Remote, and New tags. Filter state lives in the URL, so filtered views can be shared.
  The **Required experience** filter reads phrases like "PhD + 0–2 years or MS + 4 years" from each
  description and keeps the most lenient path. Hover a job's badge to see the sentence it came from.

## Deploy

1. Create a new GitHub repo, e.g. `ai-lifesci-jobs`, and push this folder:
   ```bash
   git init && git add . && git commit -m "Initial commit"
   git branch -M main
   git remote add origin https://github.com/YOUR_USERNAME/ai-lifesci-jobs.git
   git push -u origin main
   ```
2. In the repo, go to **Settings → Pages → Source: Deploy from a branch → `main` / `/docs`**.
3. Go to **Settings → Actions → General → Workflow permissions** and choose **Read and write**.
4. (Optional) Open **Actions → Scrape jobs → Run workflow** to refresh right away.

The site will be at `https://YOUR_USERNAME.github.io/ai-lifesci-jobs/`.

## Run locally

```bash
python3 scraper/scrape.py          # 10-30 min (Workday is paced to avoid rate limits), rewrites docs/jobs.json
python3 scraper/scrape.py --only "GE HealthCare" --out /tmp/test.json   # try one company
python3 -m http.server -d docs     # open http://localhost:8000
```

## Adding a company

Find the company's careers page:

| URL looks like | Entry |
|---|---|
| `boards.greenhouse.io/<slug>` or `?gh_jid=` | `"ats": "greenhouse", "slug": "<slug>"` |
| `jobs.lever.co/<slug>` | `"ats": "lever", "slug": "<slug>"` |
| `jobs.ashbyhq.com/<slug>` | `"ats": "ashby", "slug": "<slug>"` |
| `<tenant>.wd5.myworkdayjobs.com/<Site>` | `"ats": "workday", "slug": "<tenant>/wd5/<Site>"` |
| Search page has `phApp.ddo` in its source (Phenom) | `"ats": "phenom", "slug": "https://careers.example.com/global/en"` |
| `/search-jobs/<keywords>` URLs (Radancy / TalentBrew) | `"ats": "radancy", "slug": "https://jobs.example.com"` |
| `/search/?q=` with `/job/.../<id>/` URLs (SuccessFactors) | `"ats": "successfactors", "slug": "https://jobs.example.com"` |

Tip: Phenom sites often link "Apply" to Workday. If so, use the Workday entry instead (that's how Lilly works).

Options:
- `us_default: true` counts vague locations like "Remote" as US. Use it for US-based startups.
- `title_must_match_domain: true` keeps only titles that mention bio, health, or imaging. Use it for general tech companies.
- `queries: [...]` replaces the default Workday search terms.
- `title_require: "regex"` keeps only titles matching the regex. Hospitals use it to skip generic IT "AI" roles.

### Big companies: the Apify feed

Workday blocks this scraper's requests from GitHub, so the ~50 companies with a `"domains"` list in
`companies.json` come from the [Fantastic.jobs Career Site Job Listing API](https://apify.com/fantastic-jobs/career-site-job-listing-api)
on Apify instead. It collects postings from company career sites (Workday and Phenom included).

- Needs the `APIFY_TOKEN` repo secret (Apify Console → Settings → Integrations). Without it, those companies
  fall back to direct Workday scraping.
- Billing is per job returned: $0.012 on Apify's free plan, plus $0.01 per run, from the free plan's $5/month.
  Each daily run asks only for the last 24 hours of postings with AI/imaging titles in research/tech job
  categories, capped at 40 jobs. The first run also backfills active imaging jobs from the last 6 months
  (capped at 150). If the monthly credit runs out, runs fail until it renews and the site keeps its jobs.
- The feed only reports new postings, so those jobs stay listed while they were posted in the last 90 days or
  first seen here in the last 60 days. There is no check that a posting has closed, so some linger.
- To add a company: add its website domain(s) to `"domains"`, e.g. `"domains": ["pfizer.com"]`.
  Companies with no other scraper use `"ats": "feed"` with a `"careers"` link (shown on the manual-check page if
  the feed goes quiet).
- Big tech (`"feed_query": "health"`: Microsoft, NVIDIA) gets its own small run that searches health and
  life-science titles (cap 30), since their AI postings are mostly not health-related and every job is billed.
- Reposts: `data/req_history.json` remembers every requisition (company + requisition number from the job URL).
  A repost of the same requisition keeps its original first-seen date and shows a "Reposted · first seen …" tag.
- "Applied" checkboxes on the site are saved in your browser only (localStorage), keyed by company + requisition, so a
  repost of a job you applied to shows as applied. "Hide applied" filters them out.
- When a posting states no years of experience, the feed's own estimate is used and shown as "~0–2 yrs (est.)".

### Direct Workday scraping

Workday rate-limits each IP across all of its companies and keeps refusing for a while once tripped, so
the scraper sends Workday requests at a gentle shared pace (pausing 30s on HTTP 429) and caches each
posting's details in `data/workday_cache.json`. That pace can't cover every Workday company in one run,
so they're scraped least-recently-scraped first (`data/scrape_state.json`) until the run's 40 minutes are
up; the rest go first next run. Any company not scraped or not reachable keeps its jobs seen in the last
14 days.

Title and location filters are regexes at the top of `scrape.py`.

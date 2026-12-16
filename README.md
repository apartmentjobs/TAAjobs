# TAA member jobs (preview)

Job board for members of the Triangle Apartment Association: apartment/management companies and vendors, shown equally.
Page: https://apartmentjobs.github.io/TAAjobs/

Preview for the TAA Community Outreach Committee. Not an official TAA page until TAA approves it.

- `employers.csv`: one row per TAA member with a careers page. `side` is `multifamily` or `vendor`. `enabled=yes` means jobs are
  read automatically from `source_url`; `no` means the page only links to their `careers_page`.
- `scrape.py`: reads each company's own hiring system and keeps Triangle jobs (Wake, Durham, Orange, Chatham, Johnston, Franklin,
  Granville, Harnett, Lee and Person counties, plus Mebane, Wilson and Rocky Mount). Writes `data/jobs.json` and `data/report.json`.
- `.github/workflows/scrape.yml`: runs it twice a day.
- `index.html`: the page (English and Spanish).

**Add or remove a company:** edit its row in `employers.csv`.
**Weekly check:** look in `data/report.json` for companies showing an error.
**When TAA approves:** remove the `preview` line and the `noindex` line near the top of `index.html`.
